"""The /ready checks against local fake GitHub and Fuji servers."""

import json
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from wolfie.readiness import (
    DELEGATED,
    MISSING,
    OK,
    UNKNOWN,
    Readiness,
    analyze_readme,
    deadline_of,
    parse_project,
    parse_repo,
    report,
    time_line,
)
from wolfie.secret_filter import contains_secret

CONTRACT = '0x' + 'ab' * 20
README = '# Pay\n\n## Run it\n\n```sh\nnpm install\nnpm run dev\n```\n\nDemo: https://pay.vercel.app\n'


class Site:
    """One fake host. routes: path -> (status, body[, headers]); anything else is 404."""

    def __init__(self, test):
        self.routes: dict = {}
        self.requests: list = []
        self.delay = 0.0
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def answer(self):
                body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
                site.requests.append((self.command, self.path, dict(self.headers), body))
                time.sleep(site.delay)
                route = site.routes.get(self.path, (404, b''))
                if callable(route):
                    route = route(body)
                status, content, *headers = route
                if isinstance(content, (dict, list)):
                    content = json.dumps(content).encode()
                elif isinstance(content, str):
                    content = content.encode()
                try:
                    self.send_response(status)
                    for name, value in (headers[0] if headers else {}).items():
                        self.send_header(name, value)
                    if not headers or 'Content-Length' not in headers[0]:
                        self.send_header('Content-Length', str(len(content)))
                    self.end_headers()
                    if self.command != 'HEAD':
                        self.wfile.write(content)
                except OSError:
                    pass

            do_GET = do_HEAD = do_POST = answer

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        test.addCleanup(server.server_close)
        test.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'

    @property
    def paths(self):
        return [request[1] for request in self.requests]


class Sites:
    """The four fixed hosts, serving one healthy project at team/pay."""

    def __init__(self, test):
        self.api, self.raw, self.web, self.rpc = (Site(test) for _ in range(4))
        self.api.routes['/repos/team/pay'] = (200, {'private': False, 'full_name': 'team/pay', 'homepage': ''})
        self.api.routes['/repos/team/pay/contents'] = (200, [{'name': 'package.json', 'type': 'file'},
                                                             {'name': 'src', 'type': 'dir'}])
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, README)
        self.web.routes['/team/pay'] = (200, b'page')
        self.chain, self.code = '0xa869', '0x6001'
        self.rpc.routes['/'] = self.answer_rpc

    def answer_rpc(self, body):
        method = json.loads(body)['method']
        return 200, {'jsonrpc': '2.0', 'id': 1, 'result': self.chain if method == 'eth_chainId' else self.code}

    def readiness(self, token='', **kwargs):
        return Readiness(token, api=self.api.url, raw=self.raw.url, web=self.web.url,
                         rpc=self.rpc.url + '/', **{'timeout': 2, **kwargs})


class ParsingTests(unittest.TestCase):
    def test_accepted_addresses_reduce_to_owner_and_repo(self):
        for text in ('https://github.com/team/pay', 'github.com/team/pay', 'https://GitHub.com/team/pay/',
                     'https://github.com/team/pay.git', 'github.com/team/pay/tree/main/src',
                     'https://github.com/team/pay?tab=readme-ov-file#run'):
            self.assertEqual(parse_repo(text), 'team/pay', text)
        self.assertEqual(parse_repo('github.com/a-b/.github'), 'a-b/.github')

    def test_hostile_and_other_inputs_are_refused(self):
        for text in ('https://gitlab.com/team/pay', 'http://github.com/team/pay', 'https://github.com/team',
                     'https://github.com@evil.example/team/pay', 'https://evil@github.com/team/pay',
                     'https://github.com.evil.example/team/pay', 'https://github.com:444/team/pay',
                     'https://evil.example/github.com/team/pay', 'https://github.com/../pay',
                     'https://github.com/team/..', 'https://github.com/team/.git',
                     'https://github.com/team/pay/../../x', 'https://github.com/team%2Fpay/x',
                     'https://github.com/team/pay%00', 'https://github.com/team\\pay',
                     'https://gіthub.com/team/pay', 'https://github.com/teаm/pay', 'team/pay',
                     'https://github.com/team/pay\n', 'https://github.com/-team/pay',
                     'https://github.com/team/' + 'a' * 101, 'file:///etc/passwd'):
            self.assertIsNone(parse_repo(text), text)

    def test_project_arguments(self):
        self.assertEqual(parse_project(''), (None, None))
        self.assertEqual(parse_project('github.com/team/pay 0x' + 'AB' * 20), ('team/pay', CONTRACT))
        self.assertEqual(parse_project(CONTRACT), (None, CONTRACT))
        for text in ('hello', CONTRACT + ' ' + CONTRACT, '0x1234', 'github.com/a/b github.com/c/d'):
            self.assertIsNone(parse_project(text), text)

    def test_repo_addresses_and_contracts_are_not_taken_for_secrets(self):
        for text in ('/ready https://github.com/team/pay ' + CONTRACT, '/ready ' + CONTRACT,
                     '/ready github.com/seed-labs/mnemonic-phrase-words',
                     '/ready https://github.com/acme/private-key-manager ' + CONTRACT):
            self.assertFalse(contains_secret(text), text)


class ReadmeTests(unittest.TestCase):
    def test_run_instructions(self):
        for text in ('## Installation\n\nDownload it and open it.', 'Getting started\n-----\nOpen the app.',
                     '# How to run\n\n### Frontend\n\nOpen it.', '```bash\n$ forge build\n```',
                     '~~~\ndocker compose up\n~~~', '## Run\nUse the script.'):
            self.assertTrue(analyze_readme(text)[0], text)
        for text in ('', '# Pay\n\nWe run payments on Avalanche and make it easy.',
                     '## Installation\n\n## License\nMIT', '## Setup\n\nTODO', 'npm install',
                     '```solidity\ncontract A {}\n```', '<!--\n## Installation\nsteps\n-->',
                     '## Runway\nWe have money.'):
            self.assertFalse(analyze_readme(text)[0], text)

    def test_demo_links(self):
        for text in ('https://youtu.be/abc123', 'See https://pay.vercel.app.', '[Live demo](https://pay.example-app.io)',
                     'Demo: https://pay.xyz', '## Demo\n\n[here](https://pay.xyz)',
                     '[![Live Demo](https://img.shields.io/badge/x.svg)](https://pay.xyz)',
                     '<a href="https://pay.xyz">Watch the video</a>',
                     'Demo video: https://github.com/user-attachments/assets/1234'):
            self.assertTrue(analyze_readme(text)[1], text)
        for text in ('', '![ci](https://github.com/team/pay/actions/workflows/ci.yml/badge.svg)',
                     '[![demo](https://img.shields.io/badge/demo-soon-red)](https://img.shields.io/x)',
                     '[Docs](https://docs.avax.network) and https://github.com/team/pay',
                     'Demo coming soon', '[Demo](https://github.com/team/pay)', 'Demo: http://localhost:3000',
                     'Built with [Next.js](https://nextjs.org).',
                     '![screenshot](https://pay.vercel.app/shot.png)', '<!-- Demo: https://youtu.be/x -->'):
            self.assertFalse(analyze_readme(text)[1], text)

    def test_hostile_readmes_stay_fast(self):
        start = time.monotonic()
        for text in ('<!--' * 25000, '[' * 100_000, '# ' * 50_000, 'http://' * 14000, '<a ' * 30000,
                     'demo ![' * 14000):
            analyze_readme(text)
        self.assertLess(time.monotonic() - start, 5)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.sites = Sites(self)
        self.api, self.raw, self.web = self.sites.api, self.sites.raw, self.sites.web
        self.checks = self.sites.readiness()

    def test_a_healthy_public_project(self):
        repo = self.checks.repo('team/pay')
        self.assertEqual((repo.status, repo.run, repo.demo, repo.secret), (OK, OK, OK, False))
        self.assertEqual(repo.readme, README)
        self.assertEqual(self.checks.root_files('team/pay'), ['package.json', 'src/'])
        self.assertEqual(self.web.requests, [])
        self.assertNotIn('Cookie', self.api.requests[0][2])

    def test_missing_or_private_repo_reads_nothing_else(self):
        self.assertEqual(self.checks.repo('team/nope').status, MISSING)
        self.api.routes['/repos/team/secret'] = (200, {'private': True, 'full_name': 'team/secret'})
        self.assertEqual(self.checks.repo('team/secret').status, MISSING)
        self.assertEqual((self.raw.requests, self.web.requests), ([], []))

    def test_no_readme_and_website_field(self):
        del self.raw.routes['/team/pay/HEAD/README.md']
        repo = self.checks.repo('team/pay')
        self.assertEqual((repo.run, repo.demo), (MISSING, MISSING))
        self.api.routes['/repos/team/pay'] = (200, {'private': False, 'homepage': 'https://pay.xyz'})
        self.assertEqual(self.sites.readiness().repo('team/pay').demo, OK)

    def test_other_readme_spellings_are_found(self):
        self.raw.routes = {'/team/pay/HEAD/readme.md': (200, README)}
        self.assertEqual(self.checks.repo('team/pay').run, OK)

    def test_rate_limits_and_failures_fall_back_to_web_and_raw(self):
        for status in (403, 429, 500, 401):
            self.api.routes['/repos/team/pay'] = (status, b'', {'x-ratelimit-remaining': '0'})
            repo = self.sites.readiness().repo('team/pay')
            self.assertEqual((repo.status, repo.run, repo.demo), (OK, OK, OK), status)
        self.assertEqual(self.web.requests[-1][:2], ('HEAD', '/team/pay'))
        self.assertEqual(self.sites.readiness().repo('team/gone').status, MISSING)  # API says 404.
        self.api.routes['/repos/team/gone'] = (429, b'')
        self.assertEqual(self.sites.readiness().repo('team/gone').status, MISSING)  # Web says 404.

    def test_oversized_api_answer_falls_back(self):
        self.api.routes['/repos/team/pay'] = (200, b'x' * 600_000)
        self.assertEqual(self.checks.repo('team/pay').status, OK)
        self.assertEqual(len(self.web.requests), 1)

    def test_fallback_cannot_call_the_website_field_missing(self):
        self.api.routes['/repos/team/pay'] = (403, b'')
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, '# Pay')
        repo = self.checks.repo('team/pay')
        self.assertEqual((repo.run, repo.demo), (MISSING, UNKNOWN))

    def test_timeouts_and_errors_are_unknown_not_missing(self):
        self.api.delay = self.web.delay = self.raw.delay = 1
        repo = self.sites.readiness(timeout=0.2).repo('team/pay')
        self.assertEqual((repo.status, repo.run, repo.demo), (UNKNOWN,) * 3)
        self.api.delay = self.web.delay = self.raw.delay = 0
        self.api.routes['/repos/team/pay'] = self.web.routes['/team/pay'] = (503, b'')
        self.raw.routes = {}
        repo = self.sites.readiness().repo('team/pay')
        self.assertEqual((repo.status, repo.run, repo.demo), (UNKNOWN,) * 3)

    def test_an_oversized_or_cut_off_readme_never_reports_something_missing(self):
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, 'x\n' * 60_000 + README)
        repo = self.checks.repo('team/pay')
        self.assertEqual((repo.run, repo.demo), (UNKNOWN, UNKNOWN))
        self.assertEqual(len(repo.readme), 100_000)
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, b'# Pay', {'Content-Length': '500'})
        self.assertEqual(self.sites.readiness().repo('team/pay').run, UNKNOWN)

    def test_a_symlinked_readme_never_reports_something_missing(self):
        self.sites.raw.routes['/team/pay/HEAD/README.md'] = (200, 'packages/pay/README.md')
        found = self.sites.readiness().repo('team/pay')
        self.assertEqual((found.run, found.demo), (UNKNOWN, UNKNOWN))

    def test_unlabelled_phrase_is_removed_from_readme(self):
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, README + 'abandon ' * 11 + 'about')
        repo = self.checks.repo('team/pay')
        self.assertTrue(repo.secret)
        self.assertIsNone(repo.readme)

    def test_a_readme_with_a_secret_is_dropped(self):
        key = '0x' + 'ab12' * 16
        self.raw.routes['/team/pay/HEAD/README.md'] = (200, README + 'PRIVATE_KEY=' + key)
        repo = self.checks.repo('team/pay')
        self.assertTrue(repo.secret)
        self.assertIsNone(repo.readme)
        text, _ = report(repo, None)
        self.assertIn('Treat it as exposed', text)
        self.assertNotIn(key, text)

    def test_renamed_repository_redirect_is_followed_on_the_same_host(self):
        self.api.routes['/repos/team/old'] = (301, b'', {'Location': self.api.url + '/repositories/7'})
        self.api.routes['/repositories/7'] = (200, {'private': False, 'full_name': 'team/pay'})
        repo = self.sites.readiness('ghp_token').repo('team/old')
        self.assertEqual((repo.status, repo.slug, repo.run), (OK, 'team/pay', OK))
        self.assertEqual(self.api.requests[-1][2]['Authorization'], 'Bearer ghp_token')
        self.api.routes['/repos/team/old'] = (429, b'')
        self.web.routes['/team/old'] = (301, b'', {'Location': '/team/pay'})
        self.assertEqual(self.sites.readiness().repo('team/old').status, OK)

    def test_other_redirects_are_refused_and_the_token_stays_home(self):
        other = Site(self)
        other.routes['/repositories/7'] = (200, {'private': False})
        for location in (other.url + '/repositories/7', self.api.url.replace('127.0.0.1', 'localhost') + '/repositories/7',
                         self.api.url + '/login?return_to=x', self.api.url + '/users/team', '//evil.example/repositories/7',
                         'file:///etc/passwd', 'http://[', self.api.url + '/repos/team/..'):
            self.api.routes['/repos/team/pay'] = (301, b'', {'Location': location})
            self.web.routes['/team/pay'] = (302, b'', {'Location': other.url + '/team/pay'})
            repo = self.sites.readiness('ghp_token').repo('team/pay')
            self.assertEqual(repo.status, UNKNOWN, location)
        self.assertEqual(other.requests, [])
        for site in (self.web, self.raw, self.sites.rpc):
            self.assertNotIn('ghp_token', str(site.requests))

    def test_redirect_loops_end(self):
        self.api.routes['/repos/team/pay'] = (301, b'', {'Location': '/repos/team/pay'})
        self.checks.repo('team/pay')
        self.assertEqual(len(self.api.requests), 3)

    def test_token_reaches_only_the_api(self):
        self.api.routes['/repos/team/pay/contents'] = (403, b'')
        checks = self.sites.readiness('ghp_token')
        checks.repo('team/pay')
        checks.contract(CONTRACT)
        self.assertIsNone(checks.root_files('team/pay'))
        self.assertIn('ghp_token', str(self.api.requests))
        for site in (self.web, self.raw, self.sites.rpc):
            self.assertNotIn('ghp_token', str(site.requests))
        with self.assertRaises(ValueError) as raised:
            Readiness('ghp_a\nb')
        self.assertNotIn('ghp_a', str(raised.exception))

    def test_cache_bypass_and_bound(self):
        now = [0.0]
        checks = self.sites.readiness(clock=lambda: now[0])

        def calls():
            return self.api.paths.count('/repos/team/pay')
        checks.repo('team/pay')
        now[0] = 19
        checks.repo('Team/Pay', fresh=True)
        self.assertEqual(calls(), 1)
        now[0] = 21
        checks.repo('team/pay')
        self.assertEqual(calls(), 1)
        checks.repo('team/pay', fresh=True)
        self.assertEqual(calls(), 2)
        now[0] = 142
        checks.repo('team/pay')
        self.assertEqual(calls(), 3)
        for n in range(80):
            checks.contract(f'0x{n:040x}')
        self.assertEqual(len(checks.cache), 64)

    def test_contract_states(self):
        for chain, code, expected in (('0xa869', '0x6001', OK), ('0xa869', '0x', MISSING),
                                      ('0xa869', '0xef0100' + 'ab' * 20, DELEGATED), ('0xa86a', '0x6001', UNKNOWN),
                                      ('0x1', '0x', UNKNOWN), ('0xa869', None, UNKNOWN), ('0xa869', 'junk', UNKNOWN),
                                      ('0x', '0x', UNKNOWN)):
            self.sites.chain, self.sites.code = chain, code
            self.assertEqual(self.sites.readiness().contract(CONTRACT), expected, (chain, code))
        for route in ((500, b''), (200, b'not json'), (200, []), (302, b'', {'Location': '/other'})):
            self.sites.rpc.routes['/'] = route
            self.assertEqual(self.sites.readiness().contract(CONTRACT), UNKNOWN, route)
        self.assertNotIn('/other', self.sites.rpc.paths)

    def test_slow_sites_do_not_hold_the_cache_lock(self):
        self.api.delay = 0.5
        slow = threading.Thread(target=self.checks.repo, args=('team/pay',))
        slow.start()
        start = time.monotonic()
        self.checks.contract(CONTRACT)
        self.assertLess(time.monotonic() - start, 0.4)
        slow.join()


class TimeTests(unittest.TestCase):
    now = datetime(2026, 9, 13, 4, 40, tzinfo=UTC)
    ends = datetime(2026, 9, 13, 14, 0, tzinfo=UTC)

    def test_only_an_aware_deadline_counts(self):
        for value in (None, '', 'Sunday 10am', '2026-09-13', '2026-09-13T10:00:00', 5):
            self.assertIsNone(deadline_of(value), value)
        self.assertEqual(deadline_of('bad', '$D2026-09-13T08:00:00.000Z'), datetime(2026, 9, 13, 8, tzinfo=UTC))

    def test_time_lines(self):
        line = time_line(self.now, self.now + timedelta(hours=3, minutes=20, seconds=30), self.ends)
        self.assertEqual(line, 'Submissions close in 3h 20m (13 Sep 08:00 UTC).')
        line = time_line(self.now, deadline_of('2026-09-13T10:00:00+02:00'), self.ends)
        self.assertIn('3h 20m (13 Sep 10:00 UTC+02:00)', line)
        passed = time_line(self.now, self.now - timedelta(hours=1), self.ends)
        self.assertIn('has passed', passed)
        self.assertNotRegex(passed, r'-\d+[dhm]|close in')
        without = time_line(self.now, None, self.ends)
        self.assertIn('hackathon itself ends in 9h 20m', without)
        self.assertNotIn('ubmission', without)
        self.assertEqual(time_line(self.ends, None, self.ends), '')


if __name__ == '__main__':
    unittest.main()
