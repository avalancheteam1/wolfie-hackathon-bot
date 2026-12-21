"""Calendar parsing and admission boundaries; fixtures contain no live network calls."""

import io
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from wolfie.event_calendar import BuilderHubCalendar, CalendarUnavailable, parse_windows

EVENT_ID = '3f8d455d-1eb5-425b-b859-4261a0ff8ad6'


def event(**changes):
    return {'id': EVENT_ID, 'title': 'Test builder event', 'status': 'ONGOING',
            'event': 'hackathon', 'is_public': True,
            'start_date': '$D2026-09-21T03:30:00.000Z',
            'end_date': '$D2026-09-21T04:30:00.000Z', **changes}


def page(events, upcoming=None, text=''):
    props = {'initialOngoingEvents': events, 'initialUpcomingEvents': upcoming or []}
    # Real Flight framing: optional hints and length-prefixed text, then nested props.
    stream = ':HL["styles.css","style"]\n'
    if text:
        stream += f'1:T{len(text.encode()):x},' + text
    stream += '2:' + json.dumps(['$', 'main', None, {'children': ['$', 'Calendar', None, props]}]) + '\n'
    # Split mid-record to exercise chunk reassembly.
    half = len(stream) // 2
    return ''.join('<script>self.__next_f.push(' + json.dumps([1, part]) + ')</script>'
                   for part in (stream[:half], stream[half:]))


class CalendarTests(unittest.TestCase):
    def test_parses_real_flight_dates_and_ignores_text_record_instructions(self):
        windows = parse_windows(page([event()], text='Résumé 🐺\n2:{"initialOngoingEvents":[]}'))
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].starts, datetime(2026, 9, 21, 3, 30, tzinfo=timezone.utc))
        self.assertEqual(windows[0].url, 'https://build.avax.network/events/' + EVENT_ID)

    def test_empty_calendar_is_valid_but_missing_schema_is_unavailable(self):
        self.assertEqual(parse_windows(page([])), [])
        with self.assertRaises(CalendarUnavailable):
            parse_windows('<html>temporarily unavailable</html>')

    def test_only_public_hackathons_are_candidates(self):
        for changes in ({'event': 'workshop'}, {'event': 'bootcamp'}, {'is_public': False}):
            self.assertEqual(parse_windows(page([event(**changes)])), [])

    def test_public_context_resolves_text_without_exposing_admin_fields(self):
        window = parse_windows(page([event(content={'tracks_text': '$1'},
            cohosts=['private@example.com'])], text='Build something useful 🐺'))[0]
        self.assertEqual(window.details['tracks_text'], 'Build something useful 🐺')
        self.assertNotIn('private@example.com', str(window.details))

    def test_multiple_active_windows_are_all_returned_without_auto_choice(self):
        calendar = BuilderHubCalendar()
        other = event(id='ffffffff-ffff-ffff-ffff-ffffffffffff')
        with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
              patch('wolfie.event_calendar.datetime') as clock):
            opener.return_value.open.return_value = io.BytesIO(page([event(), other]).encode())
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.now.return_value = datetime(2026, 9, 21, 4, tzinfo=timezone.utc)
            self.assertEqual(len(calendar.active_windows()), 2)
            self.assertIsNone(calendar.active())

    def test_invalid_dates_ids_and_reversed_windows_fail_closed(self):
        for changes in ({'start_date': '2026-09-21T03:30:00'}, {'end_date': 'bad'},
                        {'end_date': '$D2026-09-20T00:00:00Z'}, {'id': '../admin'},
                        {'start_date': None}):
            with self.subTest(changes=changes), self.assertRaises(CalendarUnavailable):
                parse_windows(page([event(**changes)]))

    def test_cancelled_or_ended_events_cannot_open_faucet(self):
        for status in ('CANCELLED', 'ENDED', 'DRAFT', None):
            with self.subTest(status=status):
                self.assertEqual(parse_windows(page([event(status=status)])), [])

    def test_duplicate_ids_and_ambiguous_sources_fail_closed(self):
        with self.assertRaises(CalendarUnavailable):
            parse_windows(page([event(), event()]))
        with self.assertRaises(CalendarUnavailable):
            parse_windows(page([event()]) + page([event()]))

    def test_boundary_start_inclusive_end_exclusive_even_with_cached_page(self):
        calendar = BuilderHubCalendar()
        with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
              patch('wolfie.event_calendar.datetime') as clock,
              patch('wolfie.event_calendar.time.monotonic', return_value=1)):
            opener.return_value.open.return_value = io.BytesIO(page([event()]).encode())
            clock.fromisoformat.side_effect = datetime.fromisoformat
            for instant, allowed in ((datetime(2026, 9, 21, 3, 29, 59, tzinfo=timezone.utc), False),
                                     (datetime(2026, 9, 21, 3, 30, tzinfo=timezone.utc), True),
                                     (datetime(2026, 9, 21, 4, 30, tzinfo=timezone.utc), False)):
                clock.now.return_value = instant
                self.assertEqual(calendar.active() is not None, allowed)
            self.assertEqual(opener.return_value.open.call_count, 1)

    def test_timezone_offsets_and_upcoming_window_becomes_active(self):
        calendar = BuilderHubCalendar()
        html = page([], [event(status='UPCOMING', start_date='2026-09-21T09:00:00+05:30')])
        with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
              patch('wolfie.event_calendar.datetime') as clock):
            opener.return_value.open.return_value = io.BytesIO(html.encode())
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.now.return_value = datetime(2026, 9, 21, 3, 30, tzinfo=timezone.utc)
            self.assertIsNotNone(calendar.active())

    def test_refresh_failure_discards_old_windows_and_throttles_retry(self):
        calendar = BuilderHubCalendar()
        with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
              patch('wolfie.event_calendar.datetime') as clock,
              patch('wolfie.event_calendar.time.monotonic') as monotonic):
            opener.return_value.open.side_effect = [io.BytesIO(page([event()]).encode()), OSError()]
            clock.fromisoformat.side_effect = datetime.fromisoformat
            clock.now.return_value = datetime(2026, 9, 21, 4, tzinfo=timezone.utc)
            monotonic.return_value = 1
            self.assertIsNotNone(calendar.active())
            monotonic.return_value = 61
            with self.assertRaises(CalendarUnavailable):
                calendar.active()
            with self.assertRaises(CalendarUnavailable):
                calendar.active()
            self.assertEqual(calendar.windows, [])
            self.assertEqual(opener.return_value.open.call_count, 2)
            monotonic.return_value = 122
            opener.return_value.open.side_effect = None
            opener.return_value.open.return_value = io.BytesIO(page([]).encode())
            self.assertIsNone(calendar.active())

    def test_oversized_page_is_rejected(self):
        calendar = BuilderHubCalendar()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'x' * 4_000_001
        with patch('wolfie.event_calendar.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = response
            with self.assertRaises(CalendarUnavailable):
                calendar.active()

    def test_overlapping_events_have_stable_choice(self):
        windows = parse_windows(page([event(id='ffffffff-ffff-ffff-ffff-ffffffffffff'), event()]))
        self.assertEqual(windows[0].id, EVENT_ID)

    def test_fallback_manifest_activates_only_when_live_calendar_fails_and_unexpired(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / 'fallback.json'
            manifest.write_text(json.dumps({
                'expires_at': '2026-09-22T00:00:00+00:00',
                'events': [{
                    'id': EVENT_ID,
                    'title': 'Fallback Hackathon',
                    'starts': '2026-09-21T03:00:00+00:00',
                    'ends': '2026-09-21T05:00:00+00:00',
                }],
            }))
            calendar = BuilderHubCalendar(fallback_path=manifest)
            with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
                  patch('wolfie.event_calendar.datetime') as clock):
                opener.return_value.open.side_effect = OSError('offline')
                clock.fromisoformat.side_effect = datetime.fromisoformat
                clock.now.return_value = datetime(2026, 9, 21, 4, tzinfo=timezone.utc)
                windows = calendar.active_windows()
            self.assertEqual(len(windows), 1)
            self.assertEqual(windows[0].title, 'Fallback Hackathon')
            self.assertEqual(calendar.status()['source_mode'], 'fallback')

    def test_expired_fallback_manifest_fails_closed(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / 'expired.json'
            manifest.write_text(json.dumps({
                'expires_at': '2026-09-21T03:59:59+00:00',
                'events': [{
                    'id': EVENT_ID,
                    'title': 'Expired Fallback',
                    'starts': '2026-09-21T03:00:00+00:00',
                    'ends': '2026-09-21T05:00:00+00:00',
                }],
            }))
            calendar = BuilderHubCalendar(fallback_path=manifest)
            with (patch('wolfie.event_calendar.urllib.request.build_opener') as opener,
                  patch('wolfie.event_calendar.datetime') as clock):
                opener.return_value.open.side_effect = OSError('offline')
                clock.fromisoformat.side_effect = datetime.fromisoformat
                clock.now.return_value = datetime(2026, 9, 21, 4, tzinfo=timezone.utc)
                with self.assertRaises(CalendarUnavailable):
                    calendar.active_windows()
            self.assertEqual(calendar.status()['source_mode'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
