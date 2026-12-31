import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from wolfie.event_calendar import CalendarUnavailable, EventWindow


class TelegramFixture:
    """Only external Telegram operations are replaced; routing/storage remain real."""
    def __init__(self):
        self.sent = []
        self.edited = []
        self.visible = {}
        self.next_id = 1000
        self.members = {1: {'status': 'administrator'}, 2: {'status': 'member'}}

    def member(self, chat, user):
        return self.members.get(user, {'status': 'left'})

    def send(self, chat, text, **kwargs):
        self.sent.append({'chat': chat, 'text': text, **kwargs})

    def call(self, method, payload):
        if method == 'sendMessage':
            self.next_id += 1
            message = {'message_id': self.next_id, 'chat': {'id': payload['chat_id']},
                       'message_thread_id': payload.get('message_thread_id'), 'text': payload['text']}
            self.visible[self.next_id] = message
            self.sent.append({'chat': payload['chat_id'], 'text': payload['text'],
                              'topic': payload.get('message_thread_id'), 'buttons': payload.get('reply_markup')})
            return message
        if method == 'editMessageText':
            message = self.visible[payload['message_id']]
            message['text'] = payload['text']
            self.edited.append(dict(message))
            return message
        return True


class WalletFixture:
    def __init__(self):
        self.sent = []

    def send(self, address, amount_avax, *, window_ends):
        self.sent.append((address, amount_avax))
        self.window_ends = window_ends
        return {'tx_hash': '0x' + 'a' * 64, 'block_number': 123}


class BotTests(unittest.TestCase):
    def setUp(self):
        from wolfie.bot import Bot
        from wolfie.clients import ModelClient
        from wolfie.core import Catalog, Store
        from wolfie.knowledge import Knowledge
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(self.store.close)
        self.tg = TelegramFixture()
        self.model = ModelClient('test-key')
        self.prompts = []
        def complete(payload):
            self.prompts.append(payload)
            return {'text': 'Try the Fuji network.', 'cost_micro': 50}
        self.model.complete = complete
        self.kb = Knowledge([{'url': 'https://build.avax.network/docs/primary-network',
            'title': 'Fuji', 'text': 'Fuji uses chain ID 43113.', 'fetched_at': '2026-09-10'}])
        self.addCleanup(self.kb.close)
        self.bot = Bot(self.store, Catalog(Path(__file__).resolve().parents[1] / 'events'),
                       self.kb, self.tg, self.model, {-100}, {1}, 'wolfie_test_bot')
        self.ethrome = EventWindow('73a939b1-6d35-4847-9388-320024638249', 'ETHRome 2026',
                                   datetime(2026, 1, 1, tzinfo=UTC),
                                   datetime(2099, 1, 1, tzinfo=UTC))
        self.bot.calendar = Mock()
        self.bot.calendar.active_windows.return_value = [self.ethrome]
        self.counter = 0

    def message(self, text, user=1, chat=-100, topic=23, title='ETHRome 2026'):
        self.counter += 1
        message = {'message_id': self.counter, 'from': {'id': user, 'is_bot': False},
                   'chat': {'id': chat, 'type': 'private' if chat > 0 else 'supergroup',
                            'title': title, 'is_forum': chat < 0}, 'text': text}
        if topic is not None:
            message['message_thread_id'] = topic
        return {'update_id': self.counter, 'message': message}

    def activate(self):
        self.bot.handle(self.message('/setup'))
        self.tg.sent.clear()

    def dm(self, user=2):
        token = self.store.binding(-100)['token']
        self.bot.handle(self.message('/start ' + token, user=user, chat=user, topic=None))
        self.tg.sent.clear()

    def run_poll(self, *batches):
        from wolfie.dispatch import Dispatcher, Stop, poll
        stop = Stop()
        steps = iter(batches)
        offsets = []

        def receive(method, payload, timeout):
            offsets.append(payload['offset'])
            batch = next(steps, None)
            if batch is None:
                stop()
            return batch

        dispatcher = Dispatcher(self.bot.handle)
        try:
            poll(Mock(call=receive), self.store, dispatcher, stop,
                 username=self.bot.username, allowed_chats=self.bot.allowed_chats)
        finally:
            self.assertEqual(dispatcher.close(5), 0)
        return offsets

    def test_rejected_claim_retries_forget_without_restart(self):
        self.activate()
        self.dm()
        self.store.remember('scope', 2, 'user', 'private')
        forget = self.message('/forget', user=2, chat=2, topic=None)
        attempts = []
        self.store.db.create_function('reject_once', 0, lambda: attempts.append(3) or len(attempts) == 1)
        self.store.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON updates
            WHEN NEW.id=3 AND reject_once() BEGIN SELECT RAISE(ABORT,'reject'); END""")
        self.assertEqual(self.run_poll([forget]), [3, 4])
        self.assertEqual(self.store.history('scope'), [])
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(len(attempts), 2)

    def test_restart_recovers_waiting_update_below_claimed_id(self):
        from wolfie.core import Store
        from wolfie.dispatch import Stop, poll
        self.store.claim(40)
        self.counter = 40
        waiting = self.message('/forget', user=2, chat=2, topic=None)
        later = self.message('/forget', user=3, chat=3, topic=None)
        stop = Stop()
        dispatcher = Mock(room=lambda timeout: 2)
        dispatcher.submit.side_effect = lambda u: self.bot.handle(u) if u['update_id'] == 42 else None
        batches = iter([[waiting, later]])
        poll(Mock(call=lambda *args: next(batches, None) or stop()),
             self.store, dispatcher, stop)
        self.assertEqual([m['chat'] for m in self.tg.sent], [3])
        self.store.close()
        self.store = Store(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(self.store.close)
        self.bot.store = self.store
        self.assertEqual(self.run_poll(), [43])
        self.assertEqual([m['chat'] for m in self.tg.sent], [3, 2])

    def test_ignored_inserts_are_not_treated_as_duplicates(self):
        item = self.message('/forget', user=1, chat=1)
        for table in ('inbox', 'updates'):
            self.store.db.execute(f"""CREATE TRIGGER ignore_{table} BEFORE INSERT ON {table}
                BEGIN SELECT RAISE(IGNORE); END""")
        with patch('wolfie.dispatch.time.sleep'):
            self.assertEqual(self.run_poll([item]), [0, 0])
            self.store.db.execute('DROP TRIGGER ignore_inbox')
            self.assertEqual(self.run_poll([item]), [0, 2])
        self.assertEqual(self.tg.sent, [])
        self.store.db.execute('DROP TRIGGER ignore_updates')
        self.run_poll()
        self.assertEqual(len(self.tg.sent), 1)

    def test_inbox_write_failure_repolls_only_unsaved_suffix(self):
        first = self.message('/forget', user=1, chat=1)
        second = self.message('/forget', user=2, chat=2)
        attempts = []
        self.store.db.create_function('reject_once', 0, lambda: attempts.append(2) or len(attempts) == 1)
        self.store.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON inbox
            WHEN NEW.id=2 AND reject_once() BEGIN SELECT RAISE(ABORT,'reject'); END""")
        with patch('wolfie.dispatch.time.sleep') as wait:
            self.assertEqual(self.run_poll([first, second], [second]), [0, 2, 3])
        wait.assert_called_once_with(2)
        self.assertCountEqual([m['chat'] for m in self.tg.sent], [1, 2])
        self.assertEqual(self.store.waiting(-1, 10), [])

    def test_failed_claim_holds_only_that_sender_until_restart(self):
        import io
        from contextlib import redirect_stdout

        self.store.db.execute("""CREATE TRIGGER reject BEFORE DELETE ON inbox
            WHEN OLD.id=1 BEGIN SELECT RAISE(ABORT,'private failure'); END""")
        batch = [self.message('/forget', user=1, chat=1), self.message('/privacy', user=1, chat=1),
                 self.message('/forget', user=2, chat=2)]
        with patch('wolfie.dispatch.time.sleep') as wait, redirect_stdout(io.StringIO()) as logs:
            self.run_poll(batch)
        self.assertEqual([c.args[0] for c in wait.call_args_list], [0.25, 1])
        self.assertIn('claim_held', logs.getvalue())
        self.assertNotIn('private failure', logs.getvalue())
        self.assertNotIn('/forget', logs.getvalue())
        self.assertEqual([m['chat'] for m in self.tg.sent], [2])
        self.assertEqual([u['update_id'] for u in self.store.waiting(-1, 10)], [1, 2])
        self.store.db.execute('DROP TRIGGER reject')
        self.run_poll([self.message('/forget', user=1, chat=1)])
        self.assertEqual([m['chat'] for m in self.tg.sent], [2, 1, 1, 1])
        self.assertIn('deleted', self.tg.sent[1]['text'])
        self.assertEqual(self.tg.sent[2]['text'], self.bot.privacy_text())
        self.assertEqual(self.store.waiting(-1, 10), [])

    def check_parked_recovery(self, new_messages):
        import io
        import threading
        from contextlib import redirect_stdout

        from wolfie import dispatch

        self.store.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON updates
            WHEN NEW.id=1 BEGIN SELECT RAISE(ABORT,'outage'); END""")
        stop = dispatch.Stop()
        dispatcher = dispatch.Dispatcher(self.bot.handle, workers=1)
        self.addCleanup(dispatcher.close, 1)
        first = [self.message('/forget', chat=1), self.message('/privacy', chat=1)]
        later = [self.message('/forget', chat=1), self.message('/forget', user=2, chat=2)]
        sent = threading.Event()
        send = self.tg.send

        def record(*args, **kwargs):
            send(*args, **kwargs)
            if len(self.tg.sent) == (4 if new_messages else 2):
                sent.set()

        def restored():
            with dispatcher.changed:
                self.assertTrue(dispatcher.changed.wait_for(lambda: 1 in dispatcher.held, 2))
            self.store.db.execute('DROP TRIGGER reject')
            return later if new_messages else []

        def idle():
            self.assertTrue(sent.wait(2), 'sender did not recover during the long poll')
            stop()

        self.tg.send = record
        steps = iter([lambda: first, restored, idle])
        with (patch.object(dispatch, 'RETRY_SECONDS', 30 if new_messages else 0.05),
              patch('wolfie.dispatch.time.sleep'), redirect_stdout(io.StringIO()) as logs):
            dispatch.poll(Mock(call=lambda *args: next(steps)()), self.store, dispatcher, stop)
            self.assertEqual(dispatcher.close(2), 0)
        self.assertIn('claim_recovered', logs.getvalue())
        self.assertEqual([m['reply_to'] for m in self.tg.sent if m['chat'] == 1],
                         [1, 2, 3] if new_messages else [1, 2])
        self.assertEqual(self.store.waiting(-1, 10), [])

    def test_parked_sender_recovers_during_idle_poll(self):
        self.check_parked_recovery(False)

    def test_parked_sender_recovers_on_new_traffic(self):
        self.check_parked_recovery(True)

    def test_second_failure_while_replaying_stays_bounded_under_traffic(self):
        from wolfie import dispatch

        attempts = []
        self.store.db.create_function('reject', 1, lambda n: attempts.append(n) or n == 2 or len(attempts) <= 3)
        self.store.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON updates
            WHEN NEW.id<=2 AND reject(NEW.id) BEGIN SELECT RAISE(ABORT,'outage'); END""")
        dispatcher = dispatch.Dispatcher(self.bot.handle, workers=1)
        self.addCleanup(dispatcher.close, 1)

        def submit(user):
            item = self.message('/forget', user=user, chat=user)
            self.store.enqueue(item, user)
            dispatcher.submit(item)

        with patch('wolfie.dispatch.time.sleep'):
            with dispatcher.changed:
                submit(1)
                submit(1)
                self.assertTrue(dispatcher.changed.wait_for(lambda: 1 in dispatcher.held, 2))
            submit(2)
            with dispatcher.changed:
                self.assertTrue(dispatcher.changed.wait_for(lambda: not dispatcher.pending and 2 in attempts, 2))
                self.assertGreater(dispatcher.held[1].due, dispatch.time.monotonic())
            for _ in range(5):
                submit(2)
            self.assertEqual(dispatcher.close(2), 0)
        self.assertEqual(attempts, [1, 1, 1, 1, 2])
        self.assertEqual([m['chat'] for m in self.tg.sent].count(2), 6)
        self.assertEqual([u['update_id'] for u in self.store.waiting(-1, 10)], [2])

    def test_malformed_updates_keep_only_id_and_do_not_interrupt_polling(self):
        import io
        from contextlib import redirect_stdout

        malformed = self.message(None, chat=1, title='private words')
        original = self.message('private words', chat=1)['message']
        original['reply_markup'] = {'inline_keyboard': [[{'callback_data': 'fb:up:1'}]]}
        button = {'update_id': 2, 'callback_query': {'from': {'id': 1}, 'id': '123',
                  'message': original, 'data': '/events'}}
        good = self.message('/forget', chat=1)
        with (patch.object(self.store, 'enqueue', wraps=self.store.enqueue) as save,
              redirect_stdout(io.StringIO()) as logs):
            self.assertEqual(self.run_poll([malformed, button, good]), [0, 4])
        self.assertEqual([c.args[0] for c in save.call_args_list[:2]], [{'update_id': 1}, {'update_id': 2}])
        self.assertNotIn('private words', logs.getvalue())
        self.assertEqual([(row['update_id'], row['error_type'])
                          for row in map(json.loads, logs.getvalue().splitlines())],
                         [(1, 'AttributeError'), (2, 'KeyError')])
        self.assertEqual([m['reply_to'] for m in self.tg.sent], [3])

    def test_unknown_wallet_result_is_not_replayed(self):
        from wolfie.wallet import WalletError

        self.activate()
        self.enable_wallet_faucet()
        self.wallet.send = Mock(side_effect=WalletError('timeout', uncertain=True))
        drop = self.message('/faucet 0x' + '1' * 40, user=2)
        self.run_poll([drop, drop])
        self.run_poll([drop])
        self.wallet.send.assert_called_once()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn('will not retry', self.tg.sent[0]['text'])

    def test_pending_secrets_never_reach_sqlite_or_wal(self):
        phrase = 'abandon ' * 11 + 'about'
        secret = self.message(phrase, chat=1)
        other = self.message('/privacy', chat=1)
        other['message'].update(caption=phrase, photo=[{'file_id': phrase}],
                                reply_to_message={'from': {'is_bot': True, 'username': self.bot.username},
                                                  'text': phrase})
        button = {'update_id': 3, 'callback_query': {'from': {'id': 1}, 'id': '123',
                  'message': other['message'], 'data': phrase}}
        keyboard = {'update_id': 4, 'callback_query': {'from': {'id': 1}, 'id': '124',
                    'message': other['message'], 'data': '/events'}}
        other['message']['reply_markup'] = {'inline_keyboard': [[{'text': phrase, 'callback_data': 'fb:up:1'}]]}
        self.store.db.execute("""CREATE TRIGGER reject BEFORE INSERT ON updates
            BEGIN SELECT RAISE(ABORT,'reject'); END""")
        with patch('wolfie.dispatch.time.sleep'):
            self.run_poll([secret, other, button, keyboard])
        self.assertEqual(len(self.store.waiting(-1, 10)), 4)
        self.store.db.execute('PRAGMA wal_checkpoint(PASSIVE)')
        files = list(Path(self.tmp.name).glob('state.sqlite*'))
        self.assertTrue(any(f.name.endswith('-wal') for f in files))
        for file in files:
            self.assertNotIn(phrase.encode(), file.read_bytes())
        self.store.db.execute('DROP TRIGGER reject')
        self.run_poll()
        self.assertIn('did not send it', self.tg.sent[0]['text'])
        self.assertEqual(self.prompts, [])

    def test_expiry_and_forget_clear_only_matching_pending_payloads(self):
        for number, user in enumerate((1, 2, 1), 1):
            self.store.enqueue({'update_id': number, 'message': {'text': 'private'}}, user)
        self.store.forget(1, through=1)
        self.assertEqual([u['update_id'] for u in self.store.waiting(-1, 10)], [2, 3])
        self.store.db.execute('UPDATE inbox SET created=0 WHERE id=3')
        self.store.prune()
        self.assertEqual([u['update_id'] for u in self.store.waiting(-1, 10)], [2])
        self.assertEqual(self.store.offset(), 4)

    def test_older_admin_lookup_finishing_last_cannot_replace_new_setup(self):
        import threading

        from wolfie.dispatch import Dispatcher
        started, release = threading.Event(), threading.Event()

        def member(chat, user):
            if user == 1:
                started.set()
                release.wait(5)
            return {'status': 'administrator'}

        self.tg.member = member
        send = self.tg.send

        def sent(*args, **kwargs):
            send(*args, **kwargs)
            release.set()

        self.tg.send = sent
        dispatcher = Dispatcher(self.bot.handle)
        dispatcher.submit(self.message('/setup', user=1, topic=23))
        self.assertTrue(started.wait(5))
        dispatcher.submit(self.message('/setup', user=2, topic=24))
        self.assertEqual(dispatcher.close(5), 0)
        self.assertEqual(self.store.binding(-100)['topic'], 24)
        self.assertEqual([m['topic'] for m in self.tg.sent], [24])

    def test_admin_setup_records_dynamic_topic_without_pinning_an_event(self):
        self.bot.handle(self.message('/setup'))
        self.assertEqual(self.store.binding(-100)['event'], 'dynamic')
        self.assertEqual(self.store.binding(-100)['topic'], 23)
        self.assertIn('@wolfie_test_bot', self.tg.sent[-1]['text'])

    def test_secret_saved_before_the_filter_is_not_replayed_to_the_model(self):
        self.activate()
        self.dm()
        key = '0x' + 'ab12' * 16
        self.store.remember(f'{self.ethrome.id}:-100:2:private', 2, 'user', 'forge create --private-key ' + key)
        self.bot.handle(self.message('Why did my deployment fail?', user=2, chat=2, topic=None))
        self.assertEqual(len(self.prompts), 1)
        self.assertNotIn(key, json.dumps(self.prompts))

    def test_github_tokens_are_screened(self):
        from wolfie.secret_filter import contains_secret
        self.assertTrue(contains_secret('git clone with ghp_' + 'aB3x' * 9))
        self.assertTrue(contains_secret('github_pat_' + 'aB3x_' * 9))

    def test_group_help_explains_tag_requirement(self):
        self.activate()
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('@wolfie_test_bot', self.tg.sent[-1]['text'])

    def test_credit_block_explains_organizer_action_and_keeps_commands_available(self):
        from wolfie.clients import ServiceError
        self.activate()
        self.dm()
        def blocked(_):
            raise ServiceError('Service HTTP 429', code='insufficient_quota')
        self.model.complete = blocked
        update = self.message('Help me debug this function', user=2, chat=2, topic=None)
        self.bot.handle(update)
        self.assertIn('organizer', self.tg.sent[-1]['text'])
        self.assertNotIn('try again shortly', self.tg.sent[-1]['text'])
        count = len(self.tg.sent)
        self.bot.handle(update)
        self.assertEqual(len(self.tg.sent), count)
        self.bot.handle(self.message('/faucet', user=2, chat=2, topic=None))
        self.assertIn('avalanche-academy', self.tg.sent[-1]['text'])
        self.assertGreater(self.store.budget()['reserved_micro'], 0)

    def test_untrusted_group_and_nonadmin_cannot_activate(self):
        for kwargs in [{'chat': -200}, {'user': 2}]:
            self.bot.handle(self.message('/setup', **kwargs))
        self.assertIsNone(self.store.binding(-100))
        self.assertIsNone(self.store.binding(-200))

    def test_other_topics_are_silent_even_for_mentions(self):
        self.activate()
        self.bot.handle(self.message('@wolfie_test_bot help me', topic=24))
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_tagged_topic_question_uses_deepseek_and_sources(self):
        self.activate()
        self.bot.handle(self.message('@wolfie_test_bot What is Fuji?', user=2))
        self.assertEqual(self.prompts[0]['model'], 'deepseek-v4-flash')
        self.assertEqual(self.tg.sent[-1]['topic'], 23)
        self.assertIn('https://build.avax.network/docs/primary-network', self.tg.sent[-1]['text'])
        event_data = json.loads(self.prompts[0]['instructions'].split('EVENT_DATA:\n')[1].split('\nSOURCE_EXCERPTS:')[0])
        self.assertNotIn('draft', event_data)
        self.assertIn('[1] https://build.avax.network/docs/primary-network', self.tg.sent[-1]['text'])

    def test_untagged_topic_question_is_silent(self):
        self.activate()
        self.bot.handle(self.message('What is Fuji?', user=2))
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_dm_requires_membership_and_uses_deepseek(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('Debug my contract', user=2, chat=2, topic=None))
        self.assertEqual(self.prompts[-1]['model'], 'deepseek-v4-flash')
        self.assertIsNone(self.tg.sent[-1]['topic'])
        self.tg.members[2] = {'status': 'left'}
        self.bot.handle(self.message('Another debug task', user=2, chat=2, topic=None))
        self.assertEqual(len(self.prompts), 1)

    def test_stranger_cannot_use_shared_dm_link(self):
        self.activate()
        self.dm(user=99)
        self.assertIsNone(self.store.dm_binding(99))

    def test_dm_history_is_not_used_in_group_or_other_users(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('PrivateProjectAlpha details', user=2, chat=2, topic=None))
        self.bot.handle(self.message('@wolfie_test_bot What is Fuji?', user=1))
        self.assertNotIn('PrivateProjectAlpha', str(self.prompts[-1]))
        self.bot.handle(self.message('@wolfie_test_bot What is Fuji?', user=2))
        self.assertNotIn('PrivateProjectAlpha', str(self.prompts[-1]))

    def test_tagged_debugging_in_group_directs_to_dm_without_spend(self):
        self.activate()
        self.bot.handle(self.message('@wolfie_test_bot ```solidity\ncontract Test {}\n```', user=2))
        self.assertEqual(self.prompts, [])
        self.assertIn('t.me/wolfie_test_bot?start=', str(self.tg.sent[-1]['buttons']))

    def test_duplicate_update_does_not_repeat_model_or_reply(self):
        self.activate()
        update = self.message('@wolfie_test_bot What is Fuji?', user=2)
        self.bot.handle(update)
        self.bot.handle(update)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(len(self.tg.sent), 1)

    def test_budget_exhaustion_keeps_faucet_working(self):
        self.activate()
        self.store.reserve('spent', 'ethrome-2026', 99, 50_000_000, user_cap=50_000_000)
        self.bot.handle(self.message('@wolfie_test_bot Explain Fuji', user=2))
        self.assertEqual(self.prompts, [])
        self.bot.handle(self.message('/faucet', user=2))
        self.assertIn('avalanche-academy', self.tg.sent[-1]['text'])

    def enable_wallet_faucet(self):
        self.wallet = WalletFixture()
        self.bot.wallet = self.wallet
        self.window = EventWindow('3f8d455d-1eb5-425b-b859-4261a0ff8ad6', 'Live builder event',
                                  datetime(2026, 1, 1, tzinfo=UTC),
                                  datetime(2099, 1, 1, tzinfo=UTC))
        self.bot.calendar = Mock()
        self.bot.calendar.active_windows.return_value = [self.window]
        event = self.bot.catalog.events['ethrome-2026']
        event['public']['faucet'] = {
            'enabled': True,
            'drop_avax': '0.1',
            'event_cap_avax': '5',
        }

    def test_faucet_address_sends_one_bounded_fuji_drop_with_receipt(self):
        self.activate()
        self.enable_wallet_faucet()
        address = '0x' + '1' * 40
        self.bot.handle(self.message('/faucet ' + address, user=2))
        self.assertEqual(self.wallet.sent, [(address, '0.1')])
        self.assertIn('0.1 Fuji AVAX', self.tg.sent[-1]['text'])
        self.assertIn('0x' + 'a' * 64, self.tg.sent[-1]['text'])
        row = self.store.db.execute('SELECT * FROM faucet_drops').fetchone()
        self.assertEqual(row['status'], 'confirmed')
        self.assertEqual(row['address'], address)
        self.assertEqual(row['event'], self.window.id)
        self.assertEqual(self.wallet.window_ends, self.window.ends.isoformat())
        self.assertIn(self.window.url, self.tg.sent[-1]['text'])

    def test_faucet_allows_only_one_drop_per_user_and_address(self):
        self.activate()
        self.enable_wallet_faucet()
        first = '0x' + '1' * 40
        second = '0x' + '2' * 40
        self.bot.handle(self.message('/faucet ' + first, user=2))
        self.bot.handle(self.message('/faucet ' + second, user=2))
        self.bot.handle(self.message('/faucet ' + first, user=3))
        self.assertEqual(self.wallet.sent, [(first, '0.1')])
        self.assertIn('already recorded', self.tg.sent[-1]['text'])

    def test_faucet_address_limit_is_case_insensitive(self):
        self.activate()
        self.enable_wallet_faucet()
        address = '0x' + 'ab' * 20
        self.bot.handle(self.message('/faucet ' + address, user=2))
        self.bot.handle(self.message('/faucet ' + address.upper().replace('0X', '0x'), user=3))
        self.assertEqual(self.wallet.sent, [(address, '0.1')])
        self.assertIn('already recorded', self.tg.sent[-1]['text'])

    def test_faucet_rejects_invalid_address_without_calling_wallet(self):
        self.activate()
        self.enable_wallet_faucet()
        self.bot.handle(self.message('/faucet not-an-address', user=2))
        self.assertEqual(self.wallet.sent, [])
        self.assertIn('valid 0x address', self.tg.sent[-1]['text'])

    def test_faucet_does_not_send_outside_event_window(self):
        self.activate()
        self.enable_wallet_faucet()
        self.bot.calendar.active_windows.return_value = []
        self.bot.handle(self.message('/faucet ' + '0x' + '1' * 40, user=2))
        self.assertEqual(self.wallet.sent, [])
        self.assertIn('distribution window is closed', self.tg.sent[-1]['text'])

    def test_faucet_calendar_failure_never_reserves_or_sends(self):
        self.activate()
        self.enable_wallet_faucet()
        self.bot.calendar.active_windows.side_effect = CalendarUnavailable()
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertEqual(self.wallet.sent, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM faucet_drops').fetchone()[0], 0)
        self.assertIn('could not verify', self.tg.sent[-1]['text'])

    def test_faucet_closed_calendar_does_not_fall_back_to_local_dates(self):
        self.activate()
        self.enable_wallet_faucet()
        self.bot.catalog.events['ethrome-2026']['ends'] = '2099-01-01T00:00:00+00:00'
        self.bot.calendar.active_windows.return_value = []
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertEqual(self.wallet.sent, [])

    def test_faucet_dm_membership_is_checked_before_calendar_or_send(self):
        self.activate()
        self.dm()
        self.enable_wallet_faucet()
        self.tg.members[2] = {'status': 'left'}
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2, chat=2, topic=None))
        self.bot.calendar.active_windows.assert_not_called()
        self.assertEqual(self.wallet.sent, [])

    def test_faucet_window_expiring_at_signer_releases_unsent_reservation(self):
        from wolfie.wallet import WalletError
        self.activate()
        self.enable_wallet_faucet()
        self.bot.wallet = Mock()
        self.bot.wallet.send.side_effect = WalletError('window_closed', uncertain=False)
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM faucet_drops').fetchone()[0], 0)
        self.assertIn('just closed', self.tg.sent[-1]['text'])

    def test_faucet_exhausted_event_does_not_close_another_events_pool(self):
        self.activate()
        self.enable_wallet_faucet()
        self.store.reserve_faucet('old-event', 'old', 99, '0x' + '9' * 40, 5 * 10**18, 5 * 10**18)
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertEqual(self.wallet.sent, [('0x' + '1' * 40, '0.1')])
        self.assertIn('Tx: https://explorer-test.avax.network/c-chain/tx/0x' + 'a' * 64,
                      self.tg.sent[-1]['text'])
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertIn('https://explorer-test.avax.network/c-chain/tx/0x' + 'a' * 64,
                      self.tg.sent[-1]['text'])
        self.assertEqual(len(self.wallet.sent), 1)

    def test_faucet_exhausted_current_event_sends_nothing(self):
        self.activate()
        self.enable_wallet_faucet()
        self.store.reserve_faucet('full', self.window.id, 99, '0x' + '9' * 40, 5 * 10**18, 5 * 10**18)
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertEqual(self.wallet.sent, [])
        self.assertIn('This event’s test-AVAX pool', self.tg.sent[-1]['text'])

    def test_faucet_policy_accepts_old_cap_name_and_keeps_hard_ceilings(self):
        self.activate()
        self.enable_wallet_faucet()
        cases = [({'global_cap_avax': '5'}, True), ({'event_cap_avax': '5'}, True),
                 ({'event_cap_avax': '5.1'}, False), ({'global_cap_avax': '6'}, False),
                 ({'event_cap_avax': '5', 'drop_avax': '0.2'}, False), ({}, False)]
        for number, (policy, allowed) in enumerate(cases, 2):
            event = {'faucet': {'enabled': True, 'drop_avax': '0.1', **policy}}
            before = len(self.wallet.sent)
            with patch.object(self.bot.catalog, 'for_window',
                              return_value={**self.bot.catalog.for_window(self.window), **event}):
                self.bot.handle(self.message(f'/faucet 0x{number:040x}', user=number))
            self.assertEqual(len(self.wallet.sent) - before, int(allowed), policy)

    def test_model_failure_retains_reservation(self):
        from wolfie.clients import ServiceError
        self.activate()
        def failure(payload):
            raise ServiceError('timeout')
        self.model.complete = failure
        self.bot.handle(self.message('@wolfie_test_bot Explain Fuji', user=2))
        self.assertGreater(self.store.budget()['reserved_micro'], 0)
        self.assertIn('unavailable', self.tg.sent[-1]['text'])

    def test_forget_erases_history_without_new_model_call(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('My project', user=2, chat=2, topic=None))
        self.bot.handle(self.message('/forget', user=2, chat=2, topic=None))
        self.assertIsNone(self.store.dm_binding(2))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history WHERE user=2').fetchone()[0], 0)
        self.assertEqual(len(self.prompts), 1)

    def test_apparent_secrets_never_go_to_model_or_history(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('PRIVATE_KEY=0x' + '1' * 64, user=2, chat=2, topic=None))
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_secret_never_reaches_model_search_or_history_on_any_path(self):
        self.activate()
        self.dm()
        self.kb.search = Mock(return_value=[])
        key = '0x' + 'ab12' * 16
        words = 'apple banana cherry garden window pencil rocket silver meadow candle forest bridge'
        vector = 'abandon ' * 11 + 'about'
        secrets = [vector, f'/resources {vector}', f'forge create --private-key {key}', f'my private key is {key}',
                   f'seed phrase: {words}', f'/resources {key}', f'/resources\n{key}',
                   f'/start {key}', f'/faucet {key}', 'long ' * 4000 + key]
        surfaces = [{'user': 2, 'chat': 2, 'topic': None}, {'user': 2}]
        for surface in surfaces:
            for secret in secrets:
                if 'topic' not in surface and not secret.startswith('/'):
                    secret = '@wolfie_test_bot ' + secret
                with self.subTest(surface=surface, secret=secret[:30]):
                    self.tg.sent.clear()
                    self.bot.handle(self.message(secret, **surface))
                    self.assertEqual(len(self.tg.sent), 1)
                    reply = self.tg.sent[0]['text']
                    self.assertIn('did not send it to the AI or save it', reply)
                    self.assertIn('stop using it', reply)
                    self.assertIn('cast wallet import fuji-dev --interactive', reply)
                    self.assertIn('--account fuji-dev', reply)
                    self.assertNotIn(key, reply)
                    self.assertNotIn(words, reply)
                    self.assertNotIn(vector, reply)
        self.kb.search.assert_not_called()
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_secret_in_private_chat_without_linked_group_is_still_flagged(self):
        self.bot.handle(self.message('PRIVATE_KEY=0x' + 'ab12' * 16, user=2, chat=2, topic=None))
        self.assertIn('did not send it', self.tg.sent[-1]['text'])

    def test_untagged_group_secret_is_ignored(self):
        self.activate()
        self.bot.handle(self.message('PRIVATE_KEY=0x' + 'ab12' * 16, user=2))
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.prompts, [])

    def test_labelled_transaction_hash_still_gets_help(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('why did tx 0x' + 'ab12' * 16 + ' revert?', user=2, chat=2, topic=None))
        self.assertEqual(len(self.prompts), 1)

    def test_unlabelled_experiential_key_is_not_sent_or_stored(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('xpl_' + 'testonly' * 8, user=2, chat=2, topic=None))
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_plain_compiler_debugging_does_not_pull_in_unrelated_avalanche_docs(self):
        self.activate()
        self.dm()
        self.kb.db.execute('INSERT INTO docs VALUES(?,?,?,?)', ('Counter precompile',
            'Custom precompile contract Counter with a counter increment method.',
            'https://build.avax.network/academy/precompile', '2026-09-10'))
        self.bot.handle(self.message('DeclarationError: contract Counter { uint count; function inc() public { counter += 1; } }', user=2, chat=2, topic=None))
        excerpts = self.prompts[-1]['instructions'].split('SOURCE_EXCERPTS:\n')[1]
        self.assertEqual(json.loads(excerpts), [])

    def test_event_question_uses_published_rules_not_generic_ecosystem_hits(self):
        self.activate()
        self.kb.db.execute('INSERT INTO docs VALUES(?,?,?,?)', ('Team1 tracks',
            'Team1 ecosystem projects and prizes.', 'https://cascade.team1.network/faq', '2026-09-10'))
        self.bot.handle(self.message('@wolfie_test_bot What are our Team1 tracks and prizes?', user=2))
        self.assertIn('https://www.ethrome.org/hackermanual/prizes.html', self.tg.sent[-1]['text'])
        self.assertNotIn('https://cascade.team1.network/faq', self.tg.sent[-1]['text'])

    def test_resources_work_without_ai_credentials_or_budget(self):
        self.activate()
        self.model.key = ''
        self.bot.handle(self.message('/resources Fuji', user=2))
        self.assertIn('43113', self.tg.sent[-1]['text'])
        self.assertIn('https://build.avax.network/docs/primary-network', self.tg.sent[-1]['text'])
        self.assertEqual(self.prompts, [])

    def test_workshop_coaching_reaches_private_help_without_internal_planning(self):
        self.activate()
        self.dm()
        self.bot.catalog.events['ethrome-2026']['draft']['staffing'] = 'PRIVATE_STAFFING_SENTINEL'
        self.bot.handle(self.message('Help me with the workshop token transfer and my demo.',
                                     user=2, chat=2, topic=None))
        instructions = self.prompts[-1]['instructions']
        event = json.loads(instructions.split('EVENT_DATA:\n')[1].split('\nSOURCE_EXCERPTS:')[0])
        self.assertIn('06-deploy-erc20', event['workshop']['lesson_url'])
        self.assertIn('43113', event['workshop']['common_blockers']['wrong_network'])
        self.assertIn('does not satisfy either bounty', event['workshop']['limits'])
        self.assertIn('three minutes', event['project_coaching']['demo_timing_note'])
        self.assertNotIn('PRIVATE_STAFFING_SENTINEL', instructions)
        self.assertEqual(self.tg.sent[-1]['chat'], 2)

    def test_ai_resource_question_includes_current_offer_and_own_account_boundary(self):
        self.activate()
        self.bot.handle(self.message('@wolfie_test_bot Can I get free DeepSeek tokens for my Avalanche project?', user=2))
        instructions = self.prompts[-1]['instructions']
        event = json.loads(instructions.split('EVENT_DATA:\n')[1].split('\nSOURCE_EXCERPTS:')[0])
        resource = event['ai_builder_resource']
        self.assertIn('deepseek-v4-flash', resource['offer_status'])
        self.assertIn('promotion', resource['offer_status'])
        self.assertIn('not a permanent guarantee', resource['offer_status'])
        self.assertIn('paid Experiential credits route', resource['v41_status'])
        self.assertIn('their own account', resource['billing_note'])
        self.assertIn('https://api.experientiallabs.ai/v1', resource['setup'])

    def test_published_tracks_render_names_requirements_and_prizes(self):
        self.activate()
        event = self.bot.catalog.events['ethrome-2026']
        event['public']['tracks'] = [{'name': 'Example confirmed track', 'pool_usd': 600,
            'requirements': 'Show a working payment.', 'prizes_usd': [400, 200]}]
        self.bot.handle(self.message('/tracks', user=2))
        self.assertIn('Example confirmed track', self.tg.sent[-1]['text'])
        self.assertIn('$600', self.tg.sent[-1]['text'])
        self.assertIn('Show a working payment.', self.tg.sent[-1]['text'])
        self.assertNotIn('"pool_usd"', self.tg.sent[-1]['text'])

    def test_submission_guidance_uses_confirmed_deadline_and_signup_requirement(self):
        self.activate()
        self.bot.handle(self.message('/submit', user=2))
        content = self.tg.sent[-1]['text']
        self.assertIn('/events/73a939b1-6d35-4847-9388-320024638249', content)
        self.assertIn('Final Submit', content)
        self.assertIn('10:00', content)
        self.assertNotIn('16:00', content)
        self.assertIn('Sign up', content)
        self.assertNotIn('conflict', content)
        self.assertNotIn('Both form URLs are still unpublished', content)

    def test_judging_card_uses_builder_hub_scores_without_old_weights(self):
        self.activate()
        self.bot.handle(self.message('/tracks', user=2))
        text = self.tg.sent[-1]['text']
        for criterion in ('quality', 'innovation', 'impact', 'final score', 'verdict'):
            self.assertIn(criterion, text)
        self.assertIn('1–5', text)
        self.assertIn('Top / Strong / Maybe / Weak / Reject', text)
        self.assertNotIn('%', text)

    def test_updated_track_page_edits_existing_card_instead_of_posting_again(self):
        self.activate()
        self.bot.handle(self.message('/tracks', user=2))
        original = self.store.card(-100, 23, '/tracks:' + self.ethrome.id)['message_id']
        self.tg.sent.clear()
        self.bot.catalog.events['ethrome-2026']['public']['track_submission_note'] = 'UPDATED_SUBMISSION_NOTE'
        self.bot.handle(self.message('/tracks', user=2))
        self.assertEqual(self.tg.edited[-1]['message_id'], original)
        self.assertIn('UPDATED_SUBMISSION_NOTE', self.tg.edited[-1]['text'])
        self.assertEqual(len(self.tg.sent), 1)  # Only the short link to the existing card.
        self.assertIn('Open the existing details:', self.tg.sent[0]['text'])

    def test_commands_for_other_bots_are_ignored(self):
        self.activate()
        self.bot.handle(self.message('/faucet@different_bot', user=2))
        self.assertEqual(self.tg.sent, [])

    def test_bot_and_anonymous_sender_messages_are_ignored(self):
        self.activate()
        update = self.message('Fuji')
        update['message']['from']['is_bot'] = True
        self.bot.handle(update)
        update = self.message('Fuji')
        update['message']['sender_chat'] = {'id': -100}
        self.bot.handle(update)
        self.assertEqual(self.prompts, [])

    def test_callbacks_use_clicking_participant_identity(self):
        self.activate()
        message = self.message('button')['message']
        self.bot.handle({'update_id': 999, 'callback_query': {'id': 'cb1', 'from': {'id': 2},
                         'data': '/faucet', 'message': message}})
        self.assertIn('avalanche-academy', self.tg.sent[-1]['text'])
        self.assertEqual(self.tg.sent[-1]['topic'], 23)

    def click_card(self, command, user=2):
        original = self.message('button')['message']
        self.bot.handle({'update_id': self.counter, 'callback_query': {'id': str(self.counter),
            'from': {'id': user}, 'data': command, 'message': original}})

    def test_repeated_button_taps_from_different_users_publish_only_one_card(self):
        self.activate()
        self.click_card('/tracks', user=1)
        self.click_card('/tracks', user=2)
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(len(self.tg.visible), 1)

    def test_repeated_faucet_button_also_reuses_its_card(self):
        self.activate()
        self.click_card('/faucet')
        self.click_card('/faucet')
        self.assertEqual(len(self.tg.sent), 1)

    def test_button_resolves_participant_choice_instead_of_linking_stale_card(self):
        self.activate()
        self.click_card('/tracks')
        button = self.bot.buttons(self.store.binding(-100))[0][0]
        self.assertNotIn('url', button)
        self.assertEqual(button['callback_data'], '/tracks')

    def test_restart_does_not_reset_card_deduplication(self):
        self.activate()
        self.click_card('/tracks')
        replacement = type(self.store)(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(replacement.close)
        self.bot.store = replacement
        self.click_card('/tracks')
        self.assertEqual(len(self.tg.sent), 1)

    def test_changed_bounties_edit_existing_card_without_another_post(self):
        self.activate()
        self.click_card('/tracks')
        self.bot.catalog.events['ethrome-2026']['public']['tracks'][0]['requirements'] = 'Updated confirmed requirement'
        self.click_card('/tracks')
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(len(self.tg.edited), 1)
        self.assertIn('Updated confirmed requirement', next(iter(self.tg.visible.values()))['text'])

    def test_unknown_first_send_outcome_is_not_replayed(self):
        from wolfie.clients import ServiceError
        self.activate()
        actual_call = self.tg.call
        def uncertain(method, payload):
            result = actual_call(method, payload)
            if method == 'sendMessage':
                raise ServiceError('Response lost after Telegram accepted the message')
            return result
        self.tg.call = uncertain
        with self.assertRaises(ServiceError):
            self.click_card('/tracks')
        self.tg.call = actual_call
        self.click_card('/tracks')
        self.assertEqual(len(self.tg.sent), 1)

    def test_repeated_typed_command_returns_link_not_another_bounty_copy(self):
        self.activate()
        self.bot.handle(self.message('/tracks', user=1))
        self.bot.handle(self.message('/tracks', user=2))
        self.assertEqual(sum('Stablecoins That Do Real Work' in m['text'] for m in self.tg.sent), 1)
        self.assertIn('https://t.me/c/', self.tg.sent[-1]['text'])

    def test_private_track_requests_remain_private(self):
        self.activate()
        self.dm()
        self.bot.handle(self.message('/tracks', user=2, chat=2, topic=None))
        self.assertEqual(self.tg.sent[-1]['chat'], 2)

    def test_failed_edit_never_falls_back_to_posting_another_card(self):
        from wolfie.clients import ServiceError
        self.activate()
        self.click_card('/tracks')
        self.bot.catalog.events['ethrome-2026']['public']['tracks'][0]['requirements'] = 'New requirement'
        original = self.tg.call
        def fail_edit(method, payload):
            if method == 'editMessageText':
                raise ServiceError('Edit unavailable')
            return original(method, payload)
        self.tg.call = fail_edit
        for _ in range(2):
            with self.assertRaises(ServiceError):
                self.click_card('/tracks')
        self.assertEqual(len(self.tg.sent), 1)

    def test_long_shared_card_is_one_message_not_split_duplicate_posts(self):
        self.activate()
        self.bot.catalog.events['ethrome-2026']['public']['tracks'][0]['requirements'] = 'x' * 2100
        self.click_card('/tracks')
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn('x' * 2100, self.tg.sent[0]['text'])

    def test_oversize_card_is_rejected_before_publishing(self):
        self.activate()
        self.bot.catalog.events['ethrome-2026']['public']['tracks'][0]['requirements'] = '😀' * 2100
        with self.assertRaises(ValueError):
            self.click_card('/tracks')
        self.assertEqual(self.tg.sent, [])

    def test_operator_status_reports_health_without_exposing_keys(self):
        self.activate()
        self.bot.handle(self.message('/status', user=1))
        payload = json.loads(self.tg.sent[-1]['text'])
        self.assertIn('budget', payload)
        self.assertIn('event_budget', payload)
        self.assertIn('llm', payload)
        self.assertIn('calendar', payload)
        self.assertIn('mcp', payload)
        self.assertIn('faucet', payload)
        self.assertNotIn('test-key', self.tg.sent[-1]['text'])
        self.tg.sent.clear()
        self.bot.handle(self.message('/status', user=2))
        self.assertEqual(self.tg.sent, [])

    def test_event_budget_cap_blocks_only_that_event_and_suggests_fallbacks(self):
        from wolfie.core import Store
        event_store = Store(Path(self.tmp.name) / 'event-cap.sqlite', event_cap_micro=100)
        self.addCleanup(event_store.close)
        self.bot.store = event_store
        self.activate()
        event_store.reserve('prev', self.ethrome.id, 99, 100)
        self.bot.handle(self.message('@wolfie_test_bot Explain Fuji', user=2))
        self.assertEqual(self.prompts, [])
        self.assertIn('/resources', self.tg.sent[-1]['text'])
        self.assertIn('/mentor', self.tg.sent[-1]['text'])

    def test_privacy_mentions_configured_custom_provider(self):
        from wolfie.clients import ModelClient
        self.bot.model = ModelClient('k', base='https://inference.example/v1',
                                     model='xava-dev', api_format='chat_completions',
                                     input_price_per_m=0.1, output_price_per_m=0.2,
                                     provider_name='Xava Inference')
        self.activate()
        self.bot.handle(self.message('/privacy', user=2))
        self.assertIn('Xava Inference', self.tg.sent[-1]['text'])
        self.assertIn('xava-dev', self.tg.sent[-1]['text'])
        self.assertNotIn('Experiential Labs', self.tg.sent[-1]['text'])

    def test_starter_command_works_without_and_with_fuji_mcp_url(self):
        self.activate()
        self.bot.handle(self.message('/starter', user=2))
        text = self.tg.sent[-1]['text']
        self.assertIn('43113', text)
        self.assertIn('/faucet 0xYourFujiAddress', text)
        self.assertNotIn('Fuji MCP pilot', text)
        self.dm()
        self.bot.fuji_mcp_url = 'https://docs.example/fuji-mcp'
        self.bot.handle(self.message('/starter', user=2, chat=2, topic=None))
        dm_text = self.tg.sent[-1]['text']
        self.assertIn('https://docs.example/fuji-mcp', dm_text)
        self.assertIn('browser wallet', dm_text)

    def test_starter_rejects_unsafe_handoff_urls(self):
        from wolfie.bot import validate_https_url
        for bad in ('http://insecure.example/mcp', 'https://user:pass@example.com/mcp',
                    'https://example.com/mcp?token=secret', 'https://example.com/mcp#frag'):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                validate_https_url(bad)
        self.assertIsNone(validate_https_url(''))
        self.assertEqual(validate_https_url('https://docs.example/fuji-mcp'),
                         'https://docs.example/fuji-mcp')


if __name__ == '__main__':
    unittest.main()
