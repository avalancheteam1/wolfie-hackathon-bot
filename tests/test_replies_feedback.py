"""Replying to Wolfie, and the feedback buttons on AI answers."""

import json
import unittest

import test_bot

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


if __name__ == '__main__':
    unittest.main()
