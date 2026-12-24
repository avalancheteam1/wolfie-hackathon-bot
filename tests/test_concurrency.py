"""Shared state under many workers. Events and barriers, not timing."""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_bot import TelegramFixture

ROOT = Path(__file__).resolve().parents[1]


class SharedStateTests(unittest.TestCase):
    def setUp(self):
        from wolfie.core import Store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'state.sqlite', cap_micro=50)
        self.addCleanup(self.store.close)

    def together(self, function, count=16):
        barrier = threading.Barrier(count, timeout=5)

        def run(n):
            barrier.wait()
            return function(n)
        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(run, range(count)))

    def test_budget_cap_holds_on_one_shared_connection(self):
        from wolfie.core import BudgetExceeded

        def spend(n):
            self.assertTrue(self.store.claim(n))
            self.store.remember(f's{n}', n, 'user', 'q')
            try:
                reserved = self.store.reserve(str(n), 'e', n, 10)
            except BudgetExceeded:
                return False
            self.store.settle(str(n), 10)
            self.assertEqual(len(self.store.history(f's{n}')), 1)
            return reserved
        self.assertEqual(sum(self.together(spend)), 5)
        self.assertEqual(self.store.budget()['committed_micro'], 50)
        self.assertFalse(self.store.budget()['stopped'])
        self.assertEqual(self.store.offset(), 16)

    def test_faucet_stays_one_per_user_and_address_within_the_pool(self):
        from wolfie.core import FaucetLimit

        def drop(n):
            try:
                # Pairs share a user; the pool fits three drops.
                address = '0x' + f'{n // 4}' * 40
                return self.store.reserve_faucet(f'r{n}', 'e', n // 2, address, 10, 30)['action']
            except FaucetLimit:
                return 'full'
        self.assertEqual(self.together(drop).count('send'), 3)
        self.assertEqual(self.store.faucet_summary('e')['committed_wei'], 30)

    def test_knowledge_is_searchable_from_other_threads(self):
        from wolfie.knowledge import Knowledge
        kb = Knowledge([{'url': 'https://build.avax.network/docs/x', 'title': 'Fuji',
                         'text': 'Fuji uses chain ID 43113.', 'fetched_at': '2026-09-10'}])
        self.addCleanup(kb.close)
        self.assertTrue(all(self.together(lambda _: kb.search('Fuji chain'))))

    def test_simultaneous_calendar_requests_fetch_the_page_once(self):
        from wolfie.event_calendar import BuilderHubCalendar
        fetches, release = [], threading.Event()

        def open_page(*_, **__):
            fetches.append(1)
            release.wait(0.2)  # Stay in flight while the others arrive.
            raise OSError('offline')
        calendar = BuilderHubCalendar()

        def ask(_):
            from wolfie.event_calendar import CalendarUnavailable
            try:
                calendar.active_windows()
            except CalendarUnavailable:
                return True
        with patch('wolfie.event_calendar.urllib.request.build_opener',
                   return_value=SimpleNamespace(open=open_page)):
            self.assertTrue(all(self.together(ask)))
        self.assertEqual(len(fetches), 1)

    def test_slow_documentation_lookups_overlap(self):
        from wolfie.mcp import BuilderHubMCP
        inside = threading.Barrier(2, timeout=5)
        client = BuilderHubMCP()

        def call(name, arguments):
            inside.wait()  # Passes only if neither lookup holds the lock.
            return ''
        client.call = call
        queries = ['Fuji RPC', 'Foundry deploy']
        self.assertEqual(self.together(lambda n: client.search(queries[n]), count=2), [[], []])
        self.assertEqual(len(client.cache), 2)


class WalletTurnTests(unittest.TestCase):
    def test_sends_take_turns_and_a_late_one_still_reports_window_closed(self):
        from wolfie.wallet import EvalancheWallet, WalletError
        first_running, finish_first = threading.Event(), threading.Event()
        running, overlaps, seen = [], [], []

        def helper(action, payload):
            overlaps.extend(running)
            running.append(1)
            seen.append(payload['window_ends'])
            if len(seen) == 1:
                first_running.set()
                finish_first.wait(5)
            running.pop()
            if finish_first.is_set() and len(seen) > 1:
                raise WalletError('window_closed', uncertain=False)
            return {'tx_hash': 'first'}
        wallet = EvalancheWallet(ROOT, node_path=os.devnull)
        wallet._call = helper

        def send(ends):
            try:
                return wallet.send('0x' + '1' * 40, '0.1', window_ends=ends)['tx_hash']
            except WalletError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(send, 'a')
            self.assertTrue(first_running.wait(5))
            second = pool.submit(send, 'b')
            self.assertFalse(second.done())
            self.assertEqual(seen, ['a'])
            finish_first.set()
            self.assertEqual([first.result(), second.result()], ['first', 'window_closed'])
        self.assertEqual(overlaps, [])


class SharedCardTests(unittest.TestCase):
    def test_simultaneous_requests_publish_one_card_and_link_the_rest(self):
        from wolfie.bot import Bot
        from wolfie.core import Store
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / 'state.sqlite')
        self.addCleanup(store.close)
        publishing, release = threading.Event(), threading.Event()

        class Slow(TelegramFixture):
            def call(self, method, payload):
                if method == 'sendMessage':
                    publishing.set()
                    release.wait(5)
                return super().call(method, payload)
        tg = Slow()
        bot = Bot(store, None, None, tg, None, {-100123}, set(), 'wolfie_test_bot', calendar=object())
        binding = {'chat': -100123, 'topic': 23, 'event': 'e', 'token': 't'}

        def press():
            bot.shared_card({'message_id': 1}, binding, '/tracks', 'Tracks')
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(press)
            self.assertTrue(publishing.wait(5))
            second = pool.submit(press)
            self.assertFalse(second.done())
            release.set()
            first.result()
            second.result()
        texts = [m['text'] for m in tg.sent]
        self.assertEqual(texts, ['Tracks', 'Open the existing details: https://t.me/c/123/1001'])


if __name__ == '__main__':
    unittest.main()
