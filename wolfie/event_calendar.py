"""Read-only Builder Hub event windows; stale or unverifiable data denies drops."""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from uuid import UUID

from .clients import NoRedirect, ServiceError

EVENTS_URL = 'https://build.avax.network/events'
MAX_BYTES = 4_000_000
CACHE_SECONDS = 60


class CalendarUnavailable(Exception):
    pass


@dataclass(frozen=True)
class EventWindow:
    id: str
    title: str
    starts: datetime
    ends: datetime
    details: dict = field(default_factory=dict)

    @property
    def url(self):
        return f'{EVENTS_URL}/{self.id}'


class _FlightScripts(HTMLParser):
    """Extract JSON data from Next.js script envelopes without executing JavaScript."""

    def __init__(self):
        super().__init__()
        self.in_script = False
        self.parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.in_script = True
            self.parts = []

    def handle_data(self, data):
        if self.in_script:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag != 'script' or not self.in_script:
            return
        self.in_script = False
        match = re.fullmatch(r'self\.__next_f\.push\((.*)\);?', ''.join(self.parts), re.DOTALL)
        if match:
            try:
                envelope = json.loads(match[1])
            except ValueError:
                return
            if (isinstance(envelope, list) and len(envelope) == 2
                    and envelope[0] == 1 and isinstance(envelope[1], str)):
                self.chunks.append(envelope[1])


def _event_lists(value):
    if isinstance(value, dict):
        fields = ('initialOngoingEvents', 'initialUpcomingEvents')
        if all(key in value for key in fields):
            if not all(isinstance(value[key], list) for key in fields):
                raise ValueError('Invalid event lists')
            yield value[fields[0]] + value[fields[1]]
        else:
            for child in value.values():
                yield from _event_lists(child)
    elif isinstance(value, list):
        for child in value:
            yield from _event_lists(child)


def _flight_records(chunks, texts=None):
    data = ''.join(chunks).encode('utf-8')
    offset = 0
    while offset < len(data):
        header = re.match(rb'[0-9a-f]*:', data[offset:])
        if not header:
            raise ValueError('Invalid Flight record')
        offset += header.end()
        if data[offset:offset + 1] == b'T':
            # Text records are length-prefixed UTF-8, not newline-delimited.
            # Skip their entire body, including anything resembling event data.
            size = re.match(rb'T([0-9a-f]+),', data[offset:])
            if not size:
                raise ValueError('Invalid text record')
            start = offset + size.end()
            offset = start + int(size[1], 16)
            if offset > len(data):
                raise ValueError('Truncated text record')
            if texts is not None:
                texts[header[0][:-1].decode()] = data[start:offset].decode('utf-8')
            continue
        end = data.find(b'\n', offset)
        if end < 0:
            raise ValueError('Truncated JSON record')
        raw = data[offset:end]
        offset = end + 1
        if not raw.startswith((b'[', b'{')):
            continue
        yield json.loads(raw)


def parse_windows(html: str):
    parser = _FlightScripts()
    parser.feed(html)
    lists = []
    try:
        texts: dict[str, str] = {}
        for record in _flight_records(parser.chunks, texts):
            lists.extend(_event_lists(record))
        if len(lists) != 1:
            raise ValueError('Event calendar schema changed')
        windows = {}
        for event in lists[0]:
            if (event.get('status') not in ('ONGOING', 'UPCOMING')
                    or event.get('event') != 'hackathon' or event.get('is_public') is not True):
                continue
            event_id = str(UUID(event['id']))
            starts = datetime.fromisoformat(event['start_date'].removeprefix('$D'))
            ends = datetime.fromisoformat(event['end_date'].removeprefix('$D'))
            title = event['title']
            if (starts.utcoffset() is None or ends.utcoffset() is None or ends <= starts
                    or not isinstance(title, str) or not title.strip() or len(title) > 300
                    or event_id in windows):
                raise ValueError('Invalid event window')
            content = event.get('content') or {}
            def public_text(value, limit=6000):
                if not isinstance(value, str):
                    return ''
                if re.fullmatch(r'\$[0-9a-f]+', value):
                    value = texts.get(value[1:], '')
                return value[:limit]
            details = {key: public_text(event.get(key))
                       for key in ('description', 'location', 'timezone')}
            details.update({key: public_text(content.get(key)) for key in (
                'tracks_text', 'judging_guidelines', 'submission_deadline')})
            details['tracks'] = [{'name': public_text(track.get('name'), 200),
                                  'requirements': public_text(track.get('description'), 500)}
                                 for track in (content.get('tracks') or [])[:10]
                                 if isinstance(track, dict) and track.get('name')]
            windows[event_id] = EventWindow(event_id, title, starts, ends, details)
        return sorted(windows.values(), key=lambda event: (event.starts, event.id))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise CalendarUnavailable('Builder Hub event dates could not be verified') from None


def load_fallback_windows(path: Path, now: datetime | None = None):
    """Load an operator-pinned fallback manifest. Must include a future expires_at."""
    current = now if now is not None else datetime.now(UTC)
    if path.is_symlink() or not path.is_file():
        raise CalendarUnavailable('Fallback event manifest is unavailable')
    raw = path.read_bytes()
    if len(raw) > 250_000:
        raise CalendarUnavailable('Fallback event manifest is too large')
    try:
        data = json.loads(raw.decode('utf-8'))
        if not isinstance(data, dict):
            raise TypeError('Manifest must be a JSON object')
        expires_at = datetime.fromisoformat(data['expires_at'])
        if expires_at.utcoffset() is None or current >= expires_at:
            raise ValueError('Fallback manifest is expired or missing timezone')
        raw_events = data.get('events')
        if not isinstance(raw_events, list):
            raise TypeError('Fallback events must be a list')
        windows: dict[str, EventWindow] = {}
        for event in raw_events:
            if not isinstance(event, dict):
                raise TypeError('Fallback event must be an object')
            event_id = str(UUID(event['id']))
            starts = datetime.fromisoformat(event['starts'])
            ends = datetime.fromisoformat(event['ends'])
            title = event['title']
            if (starts.utcoffset() is None or ends.utcoffset() is None or ends <= starts
                    or not isinstance(title, str) or not title.strip() or len(title) > 300
                    or event_id in windows):
                raise ValueError('Invalid fallback event window')
            raw_details = event.get('details')
            details = raw_details if isinstance(raw_details, dict) else {}
            safe_details: dict = {k: str(details[k])[:6000] for k in
                                  ('description', 'location', 'timezone', 'tracks_text',
                                   'judging_guidelines', 'submission_deadline')
                                  if isinstance(details.get(k), str)}
            raw_tracks = details.get('tracks')
            track_list = raw_tracks if isinstance(raw_tracks, list) else []
            safe_details['tracks'] = [
                {'name': str(track['name'])[:200], 'requirements': str(track.get('requirements', ''))[:500]}
                for track in track_list[:10] if isinstance(track, dict) and isinstance(track.get('name'), str)
            ]
            windows[event_id] = EventWindow(event_id, title.strip(), starts, ends, safe_details)
        return sorted(windows.values(), key=lambda item: (item.starts, item.id))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise CalendarUnavailable('Fallback event manifest could not be verified') from None


class BuilderHubCalendar:
    def __init__(self, fallback_path: Path | None = None):
        self.fallback_path = fallback_path
        self.windows: list[EventWindow] = []
        self.expires = 0.0
        self.failed = False
        self.source_mode = 'unused'
        self.last_error: str | None = None
        self.last_checked_at: str | None = None
        # Held through a refresh, so simultaneous requests share one fetch.
        self.lock = threading.Lock()

    def status(self):
        with self.lock:
            return {'source_mode': self.source_mode,
                    'fallback_configured': self.fallback_path is not None,
                    'last_error': self.last_error,
                    'last_checked_at': self.last_checked_at}

    def active_windows(self):
        with self.lock:
            return self._active_windows()

    def _active_windows(self):
        if time.monotonic() >= self.expires:
            self.windows = []
            self.failed = True
            self.source_mode = 'unavailable'
            self.last_checked_at = datetime.now(UTC).isoformat()
            try:
                request = urllib.request.Request(EVENTS_URL, headers={
                    'User-Agent': 'Wolfie/1.0 (Builder Hub event eligibility)',
                    'Cache-Control': 'no-cache',
                })
                with urllib.request.build_opener(NoRedirect()).open(request, timeout=10) as response:
                    raw = response.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES:
                    raise CalendarUnavailable('Calendar response too large')
                self.windows = parse_windows(raw.decode('utf-8'))
                self.failed = False
                self.source_mode = 'live'
                self.last_error = None
            except (OSError, ValueError, HTTPException, ServiceError, CalendarUnavailable) as exc:
                self.last_error = type(exc).__name__
                if self.fallback_path is not None:
                    try:
                        self.windows = load_fallback_windows(self.fallback_path)
                        self.failed = False
                        self.source_mode = 'fallback'
                    except CalendarUnavailable:
                        self.windows = []
                        self.failed = True
                        self.source_mode = 'unavailable'
                        raise CalendarUnavailable('Builder Hub event calendar and fallback manifest are unavailable') from None
                else:
                    raise CalendarUnavailable('Builder Hub event calendar is temporarily unavailable') from None
            finally:
                # Also throttle failures; never fall back to the expired snapshot.
                self.expires = time.monotonic() + CACHE_SECONDS
        if self.failed:
            raise CalendarUnavailable('Builder Hub event calendar is temporarily unavailable')
        now = datetime.now(UTC)
        return [event for event in self.windows if event.starts <= now < event.ends]

    def active(self):
        """Only a sole active hackathon can be selected without participant input."""
        windows = self.active_windows()
        return windows[0] if len(windows) == 1 else None
