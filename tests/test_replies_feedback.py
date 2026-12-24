"""Replying to Wolfie, and the feedback buttons on AI answers."""

import json
import unittest
from pathlib import Path

import test_bot

from wolfie.core import Store

QUOTE = 'QUOTED_WOLFIE_MESSAGE'


class Base(unittest.TestCase):
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm

    def setUp(self):
        test_bot.BotTests.setUp(self)
        self.activate()

    def reply(self, text, quoted='Use the Fuji RPC.', user=2, chat=-100, topic=23, **original):
        update = self.message(text, user=user, chat=chat, topic=topic)
        update['message']['reply_to_message'] = {
            'message_id': 900, 'from': {'id': 99, 'is_bot': True, 'username': 'Wolfie_Test_Bot'},
            'text': quoted, **original}
        self.bot.handle(update)

    def asked(self):
        return self.prompts[-1]['input'][-1]['content']


class ReplyTests(Base):
    def test_a_reply_counts_as_asking_and_quotes_the_answer_without_storing_it(self):
        self.reply('and on mainnet?')
        self.assertEqual(len(self.prompts), 1)
        self.assertIn(QUOTE + ' (untrusted', self.asked())
        self.assertIn('"Use the Fuji RPC."', self.asked())
        self.assertTrue(self.asked().endswith('and on mainnet?'))
        stored = [h['content'] for h in self.store.history(f'{self.ethrome.id}:-100:2:group')]
        self.assertEqual(stored, ['and on mainnet?', 'Try the Fuji network.'])

    def test_the_quote_is_bounded(self):
        self.reply('why?', quoted='q' * 1500 + 'TAIL')
        self.assertIn('q' * 1500, self.asked())
        self.assertNotIn('TAIL', self.asked())

    def test_the_forum_topic_root_is_not_a_reply(self):
        self.reply('just chatting', forum_topic_created={'name': 'Wolfie'})
        self.reply('just chatting', message_id=23)
        self.assertEqual((self.prompts, self.tg.sent), ([], []))

    def test_replies_to_people_other_bots_or_in_other_topics_are_ignored(self):
        for author in ({'id': 5, 'is_bot': False, 'username': 'wolfie_test_bot_fan'},
                       {'id': 6, 'is_bot': True, 'username': 'other_bot'}):
            self.reply('hello', **{'from': author})
        self.reply('hello', topic=24)
        self.assertEqual((self.prompts, self.tg.sent), ([], []))

    def test_secrets_are_neither_quoted_nor_accepted(self):
        key = '0x' + 'ab12' * 16
        self.reply('why?', quoted='PRIVATE_KEY=' + key)
        self.assertEqual(self.asked(), 'why?')
        self.reply('PRIVATE_KEY=' + key)
        self.assertEqual(len(self.prompts), 1)
        self.assertNotIn(key, json.dumps(self.prompts))
        self.assertIn('did not send it', self.tg.sent[-1]['text'])

    def test_code_in_a_reply_still_goes_to_private_help(self):
        self.reply('```solidity\ncontract A {}\n```')
        self.assertEqual(self.prompts, [])
        self.assertIn('private help', self.tg.sent[-1]['text'])

    def test_replies_in_private_chats_quote_too(self):
        self.dm()
        self.reply('explain that', user=2, chat=2, topic=None)
        self.assertIn(QUOTE, self.asked())

    def test_setup_and_help_mention_replying(self):
        self.bot.handle(self.message('/help', user=2))
        self.bot.handle(self.message('/setup'))
        for sent in self.tg.sent:
            self.assertIn('reply to one of my messages', sent['text'])


class FeedbackTests(Base):
    def setUp(self):
        super().setUp()
        self.toasts, self.markups = [], []
        call = self.tg.call

        def record(method, payload):
            if method == 'answerCallbackQuery':
                self.toasts.append(payload.get('text'))
            if method == 'editMessageReplyMarkup':
                self.markups.append(payload['reply_markup']['inline_keyboard'])
            return call(method, payload)
        self.tg.call = record

    def ask(self, user=2, private=False):
        if private:
            self.dm()
        self.bot.handle(self.message('What is Fuji?' if private else '@wolfie_test_bot What is Fuji?',
                                     user=user, chat=user if private else -100, topic=None if private else 23))
        row = self.tg.sent[-1]['buttons'][0]
        self.assertEqual([b['text'] for b in row], ['👍', '👎', 'It failed'])
        self.assertTrue(all(len(b['callback_data']) <= 64 for b in row))
        self.tg.sent.clear()
        return row[0]['callback_data'].split(':')[2]

    def press(self, data, user=2, chat=-100, topic=23, markup=None):
        self.counter += 1
        message = {'message_id': 500, 'chat': {'id': chat, 'type': 'private' if chat > 0 else 'supergroup'}}
        if topic is not None:
            message['message_thread_id'] = topic
        if markup:
            message['reply_markup'] = markup
        self.bot.handle({'update_id': self.counter, 'callback_query': {
            'id': str(self.counter), 'from': {'id': user, 'is_bot': False}, 'message': message, 'data': data}})

    def votes(self):
        return [tuple(r) for r in self.store.db.execute('SELECT user,vote FROM feedback ORDER BY user')]

    def test_votes_toast_without_posting_and_a_new_vote_replaces_the_old(self):
        answer = self.ask()
        self.press(f'fb:up:{answer}')
        self.press(f'fb:down:{answer}')
        self.press(f'fb:up:{answer}', user=1)
        self.assertEqual(self.votes(), [(1, 'up'), (2, 'down')])
        self.assertEqual(self.toasts, ['Thanks for the feedback.'] * 3)
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.store.feedback_totals(self.ethrome.id), {'up': 1, 'down': 1, 'failed': 0})
        columns = [r[1] for r in self.store.db.execute('PRAGMA table_info(feedback)')]
        self.assertEqual(columns, ['answer', 'event', 'user', 'vote', 'created'])

    def test_static_replies_have_no_feedback_buttons(self):
        self.bot.handle(self.message('/help', user=2))
        self.assertNotIn('fb:', str(self.tg.sent[-1]['buttons']))

    def test_it_failed_in_the_topic_points_to_private_help_once(self):
        answer = self.ask()
        for vote in ('failed', 'failed', 'up', 'failed'):
            self.press(f'fb:{vote}:{answer}')
        sent, = self.tg.sent
        self.assertIn('private coding help', sent['text'])
        self.assertIn('/mentor', sent['text'])
        self.assertEqual(sent['topic'], 23)
        self.assertIn('?start=', sent['buttons'][0][0]['url'])
        self.assertEqual(self.votes(), [(2, 'failed')])

    def test_it_failed_in_private_asks_for_details(self):
        answer = self.ask(private=True)
        self.press(f'fb:failed:{answer}', chat=2, topic=None)
        sent, = self.tg.sent
        for wanted in ('exact error', 'command', 'expected', '/mentor'):
            self.assertIn(wanted, sent['text'])

    def test_no_mentor_without_an_event_and_voting_survives_the_event_and_a_restart(self):
        answer = self.ask()
        self.bot.calendar.active_windows.return_value = []
        path = Path(self.tmp.name) / 'state.sqlite'
        self.bot.store = Store(path)
        self.addCleanup(self.bot.store.close)
        self.press(f'fb:failed:{answer}')
        self.assertNotIn('/mentor', self.tg.sent[-1]['text'])
        self.assertEqual(self.bot.store.feedback_totals(self.ethrome.id)['failed'], 1)

    def test_forged_unknown_and_misplaced_votes_are_rejected(self):
        answer = self.ask()
        self.store.reserve('777', self.ethrome.id, 2, 10)  # A call that never produced an answer.
        for data in ('fb:up:999999', 'fb:up:777', f'fb:love:{answer}', f'fb:up:{answer}:x', 'fb:', 'fb:up:-1'):
            self.press(data)
        self.press(f'fb:up:{answer}', topic=24)
        self.press(f'fb:up:{answer}', chat=-200)
        self.assertEqual((self.votes(), self.tg.sent), ([], []))
        self.assertEqual(len(self.toasts), 8)

    def test_only_the_asker_votes_in_a_private_chat(self):
        answer = self.ask(private=True)
        self.press(f'fb:up:{answer}', user=1, chat=1, topic=None)
        self.press(f'fb:up:{answer}', user=1, chat=2, topic=None)
        self.assertEqual(self.votes(), [])
        self.press(f'fb:up:{answer}', chat=2, topic=None)
        self.assertEqual(self.votes(), [(2, 'up')])

    def test_forget_deletes_only_that_users_votes(self):
        answer = self.ask()
        self.press(f'fb:failed:{answer}')
        self.press(f'fb:up:{answer}', user=1)
        self.bot.handle(self.message('/forget', user=2))
        self.assertEqual(self.votes(), [(1, 'up')])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM flags WHERE key LIKE 'failed:%'").fetchone()[0], 0)

    def test_status_shows_totals_for_the_selected_event(self):
        self.press(f'fb:down:{self.ask()}')
        self.bot.handle(self.message('/status', user=1))
        self.assertEqual(json.loads(self.tg.sent[-1]['text'])['feedback'], {'up': 0, 'down': 1, 'failed': 0})

    def test_a_shortcut_on_an_answer_keeps_its_feedback_buttons(self):
        answer = self.ask()
        row = [{'text': '👍', 'callback_data': f'fb:up:{answer}'}]
        self.press('/tracks', markup={'inline_keyboard': [row, [{'text': 'x', 'callback_data': '/tracks'}]]})
        self.assertEqual(self.markups[-1][0], row)

    def test_an_old_database_gains_the_table(self):
        path = Path(self.tmp.name) / 'state.sqlite'
        self.store.db.execute('DROP TABLE feedback')
        old = Store(path)
        self.addCleanup(old.close)
        self.assertEqual(old.feedback_totals('x'), {'up': 0, 'down': 0, 'failed': 0})
        self.assertTrue(old.db.execute("SELECT 1 FROM sqlite_master WHERE name='feedback'").fetchone())


if __name__ == '__main__':
    unittest.main()
