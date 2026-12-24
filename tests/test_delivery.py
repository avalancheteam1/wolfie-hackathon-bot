"""The "typing…" indicator and Telegram rate limits."""

import json
import threading
import time
import unittest
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import test_bot

from wolfie.clients import MODEL, ModelClient, ServiceError, Telegram, post_json


class TypingTests(unittest.TestCase):
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm

    def setUp(self):
        test_bot.BotTests.setUp(self)
        self.events, self.actions = [], []
        self.enough = threading.Event()
        self.fail_typing = False
        call, send = self.tg.call, self.tg.send

        def record_call(method, payload):
            if method != 'sendChatAction':
                return call(method, payload)
            self.actions.append(payload)
            self.events.append('typing')
            if len(self.actions) >= 3:
                self.enough.set()
            if self.fail_typing:
                raise ServiceError('Service HTTP 429', retry_after=9)
            return True

        def record_send(chat, text, **kwargs):
            self.events.append('send')
            send(chat, text, **kwargs)
        self.tg.call, self.tg.send = record_call, record_send
        patcher = patch('wolfie.bot.TYPING_SECONDS', 0.005)
        patcher.start()
        self.addCleanup(patcher.stop)

        def slow(payload):
            self.assertTrue(self.enough.wait(2))
            return {'text': 'Answer.', 'cost_micro': 1}
        self.model.complete = slow

    def test_repeats_while_the_model_works_and_stops_before_the_answer(self):
        self.activate()
        self.dm()
        self.events.clear()
        self.bot.handle(self.message('Why does my deploy fail?', user=2, chat=2, topic=None))
        self.assertGreaterEqual(len(self.actions), 3)
        self.assertEqual(self.actions[0], {'chat_id': 2, 'action': 'typing'})
        self.assertEqual(self.events.index('send'), len(self.events) - 1)
        time.sleep(0.03)
        self.assertEqual(self.events[-1], 'send')

    def test_group_typing_goes_to_the_topic_and_its_failure_is_ignored(self):
        self.activate()
        self.fail_typing = True
        self.bot.handle(self.message('@wolfie_test_bot how do I use Fuji?', user=2))
        self.assertEqual(self.actions[0], {'chat_id': -100, 'action': 'typing', 'message_thread_id': 23})
        self.assertIn('Answer.', self.tg.sent[-1]['text'])

    def test_commands_and_rejected_messages_show_nothing(self):
        self.activate()
        self.dm()
        for text in ('/help', '/resources Fuji', '/tracks', 'x' * 20001,
                     'PRIVATE_KEY=0x' + 'ab12' * 16):
            self.bot.handle(self.message(text, user=2, chat=2, topic=None))
        self.bot.handle(self.message('untagged chatter', user=2))
        self.assertEqual(self.actions, [])


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.replies = []  # (status, body); the last one repeats.
        self.delay = 0
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.calls.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                time.sleep(owner.delay)
                status, body = owner.replies.pop(0) if len(owner.replies) > 1 else owner.replies[0]
                self.send_response(status)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def log_message(self, *_):
                pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'
        self.tg = Telegram('test-only-token', base=self.url)
        # The client's clock only: the test server's own delays stay real.
        patcher = patch('wolfie.clients.time')
        self.sleep = patcher.start().sleep
        self.addCleanup(patcher.stop)

    @staticmethod
    def limited(seconds):
        return 429, {'ok': False, 'description': 'test-only-token', 'parameters': {'retry_after': seconds}}

    def test_waits_and_retries_the_same_call(self):
        self.replies = [self.limited(30), (200, {'ok': True, 'result': 7})]
        self.assertEqual(self.tg.call('sendMessage', {'chat_id': 1}), 7)
        self.assertEqual(len(self.calls), 2)
        self.sleep.assert_called_once_with(30)

    def test_gives_up_after_two_retries(self):
        self.replies = [self.limited(1)]
        with self.assertRaises(ServiceError) as raised:
            self.tg.call('sendMessage', {})
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn('test-only-token', str(raised.exception))
        self.assertEqual(raised.exception.status, 429)

    def test_long_or_unusable_waits_and_other_failures_are_not_retried(self):
        for reply, wait in [(self.limited(31), 31), (self.limited('5'), None),
                            (self.limited(True), None), ((429, {'ok': False}), None),
                            ((500, {'parameters': {'retry_after': 1}}), None),
                            ((502, {}), None), ((200, {'ok': False}), None)]:
            self.calls, self.replies = [], [reply]
            with self.subTest(reply=reply), self.assertRaises(ServiceError) as raised:
                self.tg.call('sendMessage', {})
            self.assertEqual((len(self.calls), raised.exception.retry_after), (1, wait))
        self.sleep.assert_not_called()

    def test_a_truncated_response_is_a_service_error(self):
        class Truncated:
            def open(self, *_args, **_kwargs):
                raise IncompleteRead(b'{')
        with patch('urllib.request.build_opener', return_value=Truncated()), \
                self.assertRaises(ServiceError):
            post_json('http://127.0.0.1/x', {})

    def test_timeout_is_not_retried(self):
        self.replies, self.delay = [(200, {'ok': True})], 0.2
        with self.assertRaises(ServiceError):
            self.tg.call('sendMessage', {}, timeout=0.02)
        self.assertEqual(len(self.calls), 1)

    def test_typing_never_waits(self):
        self.replies = [self.limited(1)]
        with self.assertRaises(ServiceError):
            self.tg.call('sendChatAction', {})
        self.assertEqual(len(self.calls), 1)
        self.sleep.assert_not_called()

    def test_the_ai_provider_is_never_retried(self):
        self.replies = [self.limited(1)]
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError):
            model.complete(model.payload(MODEL, '', [], 1000))
        self.assertEqual(len(self.calls), 1)


if __name__ == '__main__':
    unittest.main()
