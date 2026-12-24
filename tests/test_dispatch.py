"""Dispatcher and poll loop. Handlers block on events, so order is not left to timing."""

import io
import json
import signal
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from wolfie.clients import ServiceError
from wolfie.core import Store
from wolfie.dispatch import Dispatcher, Interrupted, Stop, poll


def update(number, user=1):
    return {'update_id': number, 'message': {'from': {'id': user}, 'text': 'private words'}}


class DispatcherTests(unittest.TestCase):
    def dispatcher(self, handle, **kwargs):
        dispatcher = Dispatcher(handle, **kwargs)
        self.addCleanup(dispatcher.close, 1)
        return dispatcher

    def test_different_users_run_in_parallel(self):
        together, done = threading.Barrier(3, timeout=5), []

        def handle(u):
            together.wait()  # Passes only if all three are running at once.
            done.append(u['update_id'])
        dispatcher = self.dispatcher(handle)
        for user in (1, 2, 3):
            dispatcher.submit(update(user, user))
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(sorted(done), [1, 2, 3])

    def test_one_user_stays_in_order_across_messages_and_buttons(self):
        seen: dict = {1: [], 2: []}
        running: set = set()
        overlapped = []

        def handle(u):
            user = (u.get('message') or u['callback_query'])['from']['id']
            if user in running:
                overlapped.append(u)
            running.add(user)
            threading.Event().wait(0.001)
            seen[user].append(u['update_id'])
            running.discard(user)
        dispatcher = self.dispatcher(handle)
        for n in range(40):
            user = 1 + n % 2
            dispatcher.submit(update(n, user) if n % 3 else
                              {'update_id': n, 'callback_query': {'from': {'id': user}}})
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(seen, {1: list(range(0, 40, 2)), 2: list(range(1, 40, 2))})
        self.assertEqual(overlapped, [])

    def test_waiting_faucet_drops_hold_only_one_worker(self):
        release, other, drops = threading.Event(), threading.Event(), []

        def handle(u):
            if u['message']['text'].startswith('/faucet'):
                drops.append(u['update_id'])
                release.wait(5)
            else:
                other.set()
        dispatcher = self.dispatcher(handle, workers=2)
        for n in range(1, 6):
            drop = update(n, n)
            drop['message']['text'] = '/faucet 0xabc'
            dispatcher.submit(drop)
        dispatcher.submit(update(9, 9))
        self.assertTrue(other.wait(5))
        self.assertEqual(drops, [1])
        release.set()
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(drops, [1, 2, 3, 4, 5])

    def test_a_slow_user_holds_only_one_worker(self):
        release, other = threading.Event(), threading.Event()

        def handle(u):
            if u['message']['from']['id'] == 1:
                release.wait(5)
            else:
                other.set()
        dispatcher = self.dispatcher(handle, workers=2)
        for n in range(5):
            dispatcher.submit(update(n, 1))
        dispatcher.submit(update(9, 2))
        self.assertTrue(other.wait(5))
        release.set()
        self.assertEqual(dispatcher.close(5), 0)

    def test_a_failing_update_is_logged_by_type_and_later_ones_still_run(self):
        done = []

        def handle(u):
            if u['update_id'] == 1:
                raise RuntimeError('private words')
            done.append(u['update_id'])
        output = io.StringIO()
        with redirect_stdout(output):
            dispatcher = self.dispatcher(handle, workers=1)
            dispatcher.submit(update(1))
            dispatcher.submit(update(2))
            dispatcher.submit({'update_id': 3})  # No sender at all.
            self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(sorted(done), [2, 3])
        self.assertEqual(json.loads(output.getvalue()), {'update_id': 1, 'error_type': 'RuntimeError'})

    def test_close_gives_up_after_the_limit_and_starts_nothing_new(self):
        started, release, done = threading.Event(), threading.Event(), []

        def handle(u):
            started.set()
            release.wait(5)
            done.append(u['update_id'])
        dispatcher = self.dispatcher(handle, workers=1)
        dispatcher.submit(update(1))
        dispatcher.submit(update(2))
        self.assertTrue(started.wait(5))
        self.assertEqual(dispatcher.close(0.01), 2)
        release.set()
        self.assertEqual(done[1:], [])


class PollTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / 'state.sqlite')
        self.addCleanup(self.store.close)
        self.stop = Stop()
        self.polls = []

    def telegram(self, *steps):
        """Each step answers one getUpdates; after the last, the bot is stopped."""
        owner, steps = self, list(steps)

        class Fake:
            def call(self, method, payload, timeout):
                owner.polls.append(payload)
                if not steps:
                    owner.stop()  # A signal during the long poll raises out of it.
                    raise AssertionError('the poll was not interrupted')
                step = steps.pop(0)
                return step() if callable(step) else step
        return Fake()

    def test_offset_follows_received_updates_not_claims_finished_out_of_order(self):
        self.store.claim(40)
        second_done, release = threading.Event(), threading.Event()

        def handle(u):
            if u['update_id'] == 41:
                release.wait(5)
            self.store.claim(u['update_id'])
            if u['update_id'] == 42:
                second_done.set()

        def after_second():
            self.assertTrue(second_done.wait(5))
            self.assertEqual(self.store.offset(), 43)  # 41 is still unclaimed.
            release.set()
            return []
        dispatcher = Dispatcher(handle)
        poll(self.telegram([update(41, 1), update(42, 2)], after_second), self.store, dispatcher, self.stop)
        self.assertEqual([p['offset'] for p in self.polls], [41, 43, 43])
        self.assertEqual(dispatcher.close(5), 0)
        self.assertFalse(self.store.claim(41))

    def test_a_full_queue_stops_polling_until_there_is_room(self):
        release, handled = threading.Event(), []

        def handle(u):
            release.wait(5)
            handled.append(u['update_id'])
        dispatcher = Dispatcher(handle, limit=3)
        real_room = dispatcher.room

        def room(timeout=0):
            if dispatcher.pending == 3 and not release.is_set():
                self.assertEqual(len(self.polls), 2)  # Nothing more was requested.
                release.set()
            return real_room(timeout)
        dispatcher.room = room
        poll(self.telegram([update(1, 1), update(2, 2)], [update(3, 3)]), self.store, dispatcher, self.stop)
        self.assertEqual([p['limit'] for p in self.polls[:2]], [3, 1])
        self.assertTrue(release.is_set())
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(sorted(handled), [1, 2, 3])

    def test_stopping_drains_what_was_accepted(self):
        release, handled = threading.Event(), []

        def handle(u):
            release.wait(5)
            handled.append(u['update_id'])
        dispatcher = Dispatcher(handle, workers=2)
        poll(self.telegram([update(n, n % 3) for n in range(9)]), self.store, dispatcher, self.stop)
        self.assertEqual(handled, [])
        release.set()
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(sorted(handled), list(range(9)))

    def test_a_signal_interrupts_only_the_wait(self):
        previous = signal.signal(signal.SIGTERM, self.stop)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)

        def long_poll():
            signal.raise_signal(signal.SIGTERM)
            self.fail('not interrupted')
        with self.assertRaises(Interrupted):
            self.stop.interruptibly(long_poll)
        signal.raise_signal(signal.SIGTERM)  # A second signal during the drain is harmless.
        self.assertTrue(self.stop.requested)
        with self.assertRaises(Interrupted):
            self.stop.interruptibly(self.fail, 'must not start after a stop')

    def test_a_rate_limited_poll_waits_as_long_as_telegram_asks(self):
        def limited():
            raise ServiceError('Service HTTP 429', retry_after=45)
        with patch('wolfie.dispatch.time.sleep') as sleep, redirect_stdout(io.StringIO()):
            poll(self.telegram(limited, []), self.store, Dispatcher(lambda u: None), self.stop)
        sleep.assert_called_once_with(45)


if __name__ == '__main__':
    unittest.main()
