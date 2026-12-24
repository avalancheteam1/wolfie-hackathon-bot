"""What /ready looks at: public GitHub pages and the Fuji RPC, read-only, on fixed hosts.

Everything fetched is untrusted. A check is 'ok', 'missing' or 'unknown' (could not check).
Error details are dropped on purpose: URLs and bodies never reach a log.
"""

import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from http.client import HTTPException
from urllib.parse import urljoin, urlsplit

from .secret_filter import contains_secret

OK, MISSING, UNKNOWN = 'ok', 'missing', 'unknown'
DELEGATED = 'delegated'  # An EIP-7702 wallet delegation, which is not a contract.
FUJI_CHAIN = 0xa869
TIMEOUT = 5
README_BYTES = 100_000
API_BYTES = 500_000
CACHE_SECONDS = 120
RECHECK_SECONDS = 20
CACHE_SIZE = 64
README_NAMES = ('README.md', 'readme.md', 'Readme.md', 'README.MD', 'README', 'README.rst',
                'README.markdown', 'README.txt', 'docs/README.md', '.github/README.md')
USAGE = ('Send your public repo like this:\n/ready https://github.com/owner/repo\n'
         'Add your Fuji contract if you have one:\n/ready https://github.com/owner/repo 0xContractAddress')

_OWNER = r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})'
_NAME = r'(?!\.{1,2}(?![A-Za-z0-9._-]))[A-Za-z0-9._-]{1,100}'
_SLUG = re.compile(f'{_OWNER}/{_NAME}')
_REPO_URL = re.compile(r'(?:https://)?(?i:github\.com)/([^/?#]+)/([^/?#]+)((?:/[^?#]*)?)(?:[?#].*)?')
_CONTRACT = re.compile(r'0x[0-9a-fA-F]{40}')


def parse_repo(text: str):
    """'owner/repo' from a github.com address, or None."""
    if len(text) > 300 or not text.isascii() or not text.isprintable() or '%' in text or '\\' in text:
        return None
    found = _REPO_URL.fullmatch(text)
    if not found or any(part in ('.', '..') for part in found[3].split('/')):
        return None
    slug = f'{found[1]}/{found[2].removesuffix(".git")}'
    return slug if _SLUG.fullmatch(slug) else None


def parse_project(arg: str):
    """(repo, contract), either may be None; or None when something is not understood."""
    repo = contract = None
    for word in arg.split():
        if _CONTRACT.fullmatch(word) and contract is None:
            contract = word.lower()
        elif repo is None and (repo := parse_repo(word)):
            continue
        else:
            return None
    return repo, contract


# README heuristics. Conservative and line based, so they stay linear on hostile input.
_RUN_HEADING = re.compile(
    r'\b(?:install(?:ation|ing)?|set[ -]?up|getting started|quick[ -]?start|how to (?:run|install)'
    r'|running|run (?:it|locally|the|this))\b|^\W*run\W*$', re.IGNORECASE)
_DEMO_HEADING = re.compile(r'\b(?:demo|video)\b', re.IGNORECASE)
_DEMO_LABEL = re.compile(
    r'\b(?:demo|video|live (?:app|site|version)|try it|deployed (?:app|at))\b', re.IGNORECASE)
_COMMAND = re.compile(
    r'(?:\$\s+)?(?:sudo\s+)?(?:(?:npm|pnpm|bun) (?:i|ci|install|run|start|dev|build|test)\b'
    r'|yarn(?: (?:install|run|start|dev|build|test)\b|$)|npx [a-z@]'
    r'|forge (?:install|build|test|script|create)\b|cargo (?:run|build|test|install)\b'
    r'|python3? (?:-m [\w.]+|[\w./-]+\.py\b)|pip3? install\b|uv (?:run|sync|pip)\b|poetry (?:install|run)\b'
    r'|docker(?:-compose| compose)? (?:up|run|build)\b|make(?: [\w-]+)?$|go (?:run|build)\b)')
_EMPTY_LINE = re.compile(r'\W*(?:todo|tbd|coming soon|wip)?\W*', re.IGNORECASE)
_IMAGE = re.compile(r'!\[([^\[\]]{0,200})\]\([^()\s]{0,500}(?:\s+"[^"]{0,200}")?\)|<img\b[^<>]{0,500}>')
_LINK = re.compile(r'\[([^\[\]]{0,200})\]\(\s{0,5}<?(https?://[^\s()<>]{1,500})'
                   r'|<a\b[^<>]{0,200}?href=["\'](https?://[^\s"\'<>]{1,500})["\'][^<>]{0,200}>([^<]{0,200})')
_URL = re.compile(r'https?://[^\s()<>\[\]"\'`|]{1,500}')
_APP_HOSTS = ('.vercel.app', '.netlify.app', '.pages.dev', '.web.app', '.streamlit.app', '.fly.dev',
              '.onrender.com', '.herokuapp.com', '.up.railway.app', '.github.io')
_VIDEO = re.compile(r'https?://(?:www\.)?(?:youtube\.com/(?:watch\?|shorts/|live/)|youtu\.be/[\w-]'
                    r'|vimeo\.com/\d|loom\.com/share/|github\.com/user-attachments/assets/)')


def _without_comments(text: str):
    kept, start = [], 0
    while (opening := text.find('<!--', start)) >= 0:
        kept.append(text[start:opening])
        closing = text.find('-->', opening + 4)
        if closing < 0:
            return ''.join(kept)
        start = closing + 3
    return ''.join(kept) + text[start:]


def _host(url: str):
    try:
        return (urlsplit(url).hostname or '').lower()
    except ValueError:
        return ''


def _app_or_video(url: str):
    return bool(_VIDEO.match(url)) or _host(url).endswith(_APP_HOSTS)


def _may_be_demo(url: str):
    """Whether a link labelled as a demo can be one."""
    host = _host(url)
    if host in ('github.com', 'www.github.com'):
        return bool(_VIDEO.match(url))
    return ('.' in host and not host.endswith(('shields.io', 'badge.fury.io', 'example.com', 'example.org',
                                                  '.githubusercontent.com'))
            and host != '127.0.0.1')


def analyze_readme(text: str):
    """(has run instructions, has a demo link)."""
    lines = [line[:2000] for line in _without_comments(text).split('\n')]
    run = demo = demo_section = False
    fence = None
    wanted = 0  # Level of a run heading still waiting for content.
    for index, line in enumerate(lines):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = None
                continue
            run = run or bool(_COMMAND.match(stripped))
        elif stripped.startswith(('```', '~~~')):
            fence = stripped[:3]
            continue
        else:
            level = len(stripped) - len(stripped.lstrip('#'))
            following = lines[index + 1].strip() if index + 1 < len(lines) else ''
            if not level and stripped and following and not following.strip('=-~'):
                level = 1 if following[0] == '=' else 2
            if level:
                demo_section = bool(_DEMO_HEADING.search(stripped))
                if _RUN_HEADING.search(stripped):
                    wanted = level
                elif level <= wanted:
                    wanted = 0
                continue
        if wanted and not _EMPTY_LINE.fullmatch(stripped) and stripped.strip('=-~'):
            run = True
        if demo or 'http' not in line:
            continue
        plain = _IMAGE.sub(lambda found: found[1] or '', line)
        for found in _LINK.finditer(plain):
            url, label = found[2] or found[3], found[1] or found[4] or ''
            demo = demo or bool(_DEMO_LABEL.search(label)) and _may_be_demo(url)
        labelled = demo_section or bool(_DEMO_LABEL.search(_URL.sub('', _LINK.sub('', plain))))
        for found in _URL.findall(plain):
            url = found.rstrip('.,;:!?*_')  # Sentence punctuation is not part of the address.
            demo = demo or _app_or_video(url) or labelled and _may_be_demo(url)
    return run, demo


@dataclass(frozen=True)
class Repo:
    slug: str
    status: str
    name: str
    run: str = UNKNOWN
    demo: str = UNKNOWN
    secret: bool = False
    # None unless it was read and holds no secret, so a flagged README cannot be passed on.
    readme: str | None = None


class _NoFollow(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None  # Surfaces as an HTTPError, and _fetch decides.


class Readiness:
    def __init__(self, token: str = '', *, api='https://api.github.com',
                 raw='https://raw.githubusercontent.com', web='https://github.com',
                 rpc='https://api.avax-test.network/ext/bc/C/rpc', timeout=TIMEOUT,
                 clock=time.monotonic):
        if token and not re.fullmatch(r'[\x21-\x7e]{1,255}', token):
            raise ValueError('WOLFIE_GITHUB_TOKEN contains invalid characters')
        self.token, self.api, self.raw, self.web, self.rpc = token, api, raw, web, rpc
        self.timeout, self.clock = timeout, clock
        self.opener = urllib.request.build_opener(_NoFollow())
        self.cache: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def _redirect(self, base: str, current: str, location: str):
        """A renamed repository stays on the same host, with the same kind of path."""
        try:
            target = urljoin(current, location)
            old, new = urlsplit(current), urlsplit(target)
        except ValueError:
            return None
        if (new.scheme, new.netloc) != (old.scheme, old.netloc) or new.query or new.fragment:
            return None
        repo = f'{_OWNER}/{_NAME}'
        if base == self.api:
            shape = rf'/(?:repositories/\d+|repos/{repo})(?:/contents)?'
        elif base == self.raw:
            shape = f'/{repo}/' + re.escape('HEAD/' + old.path.partition('/HEAD/')[2])
        else:
            shape = f'/{repo}/?'
        return target if re.fullmatch(shape, new.path) else None

    def _fetch(self, base: str, path: str, *, limit: int = 0, method='GET', data=None):
        """(status or None, body, truncated). Bounded in time and size, without cookies."""
        url = base + path
        headers = {'User-Agent': 'Wolfie/1.0 (project check)'}
        if base == self.api:
            headers['Accept'] = 'application/vnd.github+json'
            if self.token:
                headers['Authorization'] = 'Bearer ' + self.token
        if data is not None:
            headers['Content-Type'] = 'application/json'
        deadline = time.monotonic() + self.timeout
        try:
            for _ in range(3):  # At most two redirects.
                request = urllib.request.Request(url, data=data, headers=headers, method=method)
                try:
                    with self.opener.open(request, timeout=self.timeout) as response:
                        body = b''
                        while limit and len(body) <= limit:
                            chunk = response.read1(65536)
                            if not chunk:
                                # A dropped connection must not read as a complete document.
                                if response.length:
                                    return None, b'', False
                                break
                            body += chunk
                            if time.monotonic() > deadline:
                                return None, b'', False
                        return response.status, body[:limit], len(body) > limit
                except urllib.error.HTTPError as exc:
                    status, location = exc.code, exc.headers.get('Location')
                    exc.close()
                    if status not in (301, 302, 307, 308):
                        return status, b'', False
                    target = self._redirect(base, url, location) if location and data is None else None
                    if not target:
                        break
                    url = target
        except (OSError, ValueError, HTTPException):
            pass
        return None, b'', False

    def _json(self, base: str, path: str, **kwargs):
        status, body, truncated = self._fetch(base, path, limit=API_BYTES, **kwargs)
        if status != 200 or truncated:
            return status, None
        try:
            return status, json.loads(body)
        except (ValueError, RecursionError):
            return status, None

    def _cached(self, key, fresh: bool, load):
        with self.lock:
            hit = self.cache.get(key)
            if hit:
                age = self.clock() - hit[0]
                if age < CACHE_SECONDS and not (fresh and age >= RECHECK_SECONDS):
                    return hit[1]
        value = load()  # Outside the lock: one slow site must not stall other teams.
        with self.lock:
            self.cache[key] = (self.clock(), value)
            self.cache.move_to_end(key)
            while len(self.cache) > CACHE_SIZE:
                self.cache.popitem(last=False)
        return value

    def repo(self, slug: str, fresh: bool = False) -> Repo:
        return self._cached(('repo', slug.lower()), fresh, lambda: self._repo(slug))

    def contract(self, address: str, fresh: bool = False) -> str:
        return self._cached(('contract', address), fresh, lambda: self._contract(address))

    def _repo(self, slug: str):
        name: str = slug.partition('/')[2]
        status, info = self._json(self.api, f'/repos/{slug}')
        homepage = None  # None means the field could not be read.
        if isinstance(info, dict) and isinstance(info.get('private'), bool):
            # A broad token could see a private repo; it is treated as not found.
            if info['private']:
                return Repo(slug, MISSING, name)
            full = info.get('full_name')
            if isinstance(full, str) and _SLUG.fullmatch(full):
                slug, name = full, full.split('/')[1]
            homepage = info.get('homepage') if isinstance(info.get('homepage'), str) else ''
            state = OK
        elif status == 404:
            return Repo(slug, MISSING, name)
        else:  # Rate limited or unavailable: the ordinary web page has its own limits.
            status = self._fetch(self.web, f'/{slug}', method='HEAD')[0]
            if status == 404:
                return Repo(slug, MISSING, name)
            state = OK if status == 200 else UNKNOWN

        text, truncated, none = None, False, False
        for filename in README_NAMES:
            status, body, truncated = self._fetch(self.raw, f'/{slug}/HEAD/{filename}', limit=README_BYTES)
            if status == 200:
                text = body.decode('utf-8', 'replace')
                if re.fullmatch(r'[\w./-]+\.\w+', text.strip()):
                    truncated = True  # A symlink: raw serves only the path it points to.
            if status != 404:
                break
        else:
            none = state == OK  # Without a confirmed repo, a 404 says nothing.

        has_run, has_demo = analyze_readme(text) if text is not None else (False, False)
        secret = text is not None and contains_secret(text)
        if homepage and re.match(r'https?://', homepage) and _may_be_demo(homepage):
            has_demo = True
        searched = none or (text is not None and not truncated)
        return Repo(slug, state, name,
                    run=OK if has_run else MISSING if searched else UNKNOWN,
                    demo=OK if has_demo else MISSING if searched and homepage is not None else UNKNOWN,
                    secret=secret, readme=None if secret else text)

    def root_files(self, slug: str):
        """Names at the top of a repo already known to be public, or None."""
        _, items = self._json(self.api, f'/repos/{slug}/contents')
        if not isinstance(items, list):
            return None
        names = [item['name'] + ('/' if item.get('type') == 'dir' else '') for item in items
                 if isinstance(item, dict) and isinstance(item.get('name'), str) and len(item['name']) <= 100]
        return [name for name in names[:100] if not contains_secret(name)]

    def _call(self, method: str, params: list):
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()
        _, reply = self._json(self.rpc, '', method='POST', data=request)
        result = reply.get('result') if isinstance(reply, dict) else None
        return result if isinstance(result, str) and re.fullmatch(r'0x[0-9a-fA-F]*', result) else None

    def _contract(self, address: str):
        chain = self._call('eth_chainId', [])
        if chain is None or len(chain) < 3 or int(chain, 16) != FUJI_CHAIN:
            return UNKNOWN
        code = self._call('eth_getCode', [address, 'latest'])
        if code is None:
            return UNKNOWN
        if code == '0x':
            return MISSING
        return DELEGATED if len(code) == 48 and code.lower().startswith('0xef0100') else OK


def deadline_of(*values):
    """The first timezone-aware ISO time among the published values, or None."""
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            parsed = datetime.fromisoformat(value.strip().removeprefix('$D'))
        except ValueError:
            continue
        if parsed.utcoffset() is not None:
            return parsed
    return None


def _when(moment: datetime):
    offset = moment.strftime('%z')
    zone = 'UTC' if offset == '+0000' else f'UTC{offset[:3]}:{offset[3:5]}'
    return f'{moment.day} {moment:%b %H:%M} {zone}'


def _left(moment: datetime, now: datetime):
    minutes = int((moment - now).total_seconds() // 60)
    if minutes < 1:
        return 'less than a minute'
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    return f'{days}d {hours}h' if days else f'{hours}h {minutes}m' if hours else f'{minutes}m'


def time_line(now: datetime, deadline: datetime | None, ends: datetime):
    """Only a published submission deadline is called one; otherwise the hackathon's own end."""
    if deadline is None:
        return f'The hackathon itself ends in {_left(ends, now)} ({_when(ends)}).' if ends > now else ''
    if deadline <= now:
        return (f'The published submission deadline ({_when(deadline)}) has passed. '
                'Ask the organizers what is still possible.')
    return f'Submissions close in {_left(deadline, now)} ({_when(deadline)}).'


def report(repo: Repo, contract: str | None, has_tracks: bool = False, track: str | None = None,
           timing: str = '', link: str = ''):
    """The one reply to /ready, as (text, spans)."""
    mark = {OK: '✅', MISSING: '❌', UNKNOWN: '❔'}
    checks = [(repo.status, {
        OK: 'Public repo',
        MISSING: 'Repo not found or private. Check the address and make it public.',
        UNKNOWN: 'I could not check whether the repo is public. Try “Check again” shortly.'}[repo.status])]
    if repo.status == MISSING:
        checks.append((UNKNOWN, 'README and demo link: I can only check these in a public repo.'))
    else:
        checks.append((repo.run, {
            OK: 'README has run instructions',
            MISSING: 'I did not find run instructions in a README. Add a “Run it” section with the '
                     'install and start commands.',
            UNKNOWN: 'I could not check the README for run instructions. Try “Check again” shortly.'}[repo.run]))
        checks.append((repo.demo, {
            OK: 'Demo link',
            MISSING: 'I did not find a demo link. Add “Demo: https://…” to the README, or set the '
                     'repo’s website field.',
            UNKNOWN: 'I could not fully check for a demo link. A “Demo: https://…” line in the README '
                     'makes it easy to find.'}[repo.demo]))
    if contract is None:
        checks.append((UNKNOWN, 'Contract: not given. If you have one, add it with /ready 0xContractAddress'))
    else:
        checks.append((MISSING if contract == DELEGATED else contract, {
            OK: 'Contract live on Fuji',
            MISSING: 'I found no contract code at that address on Fuji. Deploy there, or send the right '
                     'address with /ready 0x…',
            DELEGATED: 'That address is a wallet with a delegation, not a contract. Send the deployed '
                       'contract’s address with /ready 0x…',
            UNKNOWN: 'I could not check the contract on Fuji. Try “Check again” shortly.'}[contract]))
    fixes = sum(state == MISSING for state, _ in checks)
    unchecked = (repo.status == UNKNOWN or contract == UNKNOWN
                 or repo.status != MISSING and UNKNOWN in (repo.run, repo.demo))
    summary = (f'{fixes} thing{"s" if fixes > 1 else ""} to fix.' if fixes else
               'Some checks could not run.' if unchecked else 'These checks look good.')

    title = repo.name
    lines = [title + (f' · {track}' if track else '')]
    if repo.secret:
        lines.append('⚠️ Your README looks like it contains a private key, token or other secret. Treat it '
                     'as exposed: rotate it now, then remove it from the repo and its history. I have not '
                     'repeated it or sent it to the AI.')
    lines.append('\n'.join(f'{mark[state]} {text}' for state, text in checks))
    closing = [summary]
    if has_tracks and not track:
        closing.append('Track: not chosen.')
    if timing:
        closing.append(timing)
    lines.append('\n'.join(closing))
    lines.append('Wolfie submits nothing for you, and the organizers decide what counts.'
                 + (f'\nSubmit here: {link}' if link else ''))
    return '\n\n'.join(lines), [('bold', 0, len(title), None)]
