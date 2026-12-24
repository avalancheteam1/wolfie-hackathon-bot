"""Help between hackathons and when the calendar cannot be verified."""

import json
import tempfile
import unittest
from pathlib import Path

import test_bot

from wolfie.clients import ServiceError
from wolfie.core import GENERAL_EVENT, BudgetExceeded, Store
from wolfie.event_calendar import CalendarUnavailable


class GeneralModeTests(unittest.TestCase):
    setUp = test_bot.BotTests.setUp
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm
    click_card = test_bot.BotTests.click_card

    def none_running(self):
        self.bot.calendar.active_windows.side_effect = None
        self.bot.calendar.active_windows.return_value = []

    def unverified(self):
        self.bot.calendar.active_windows.side_effect = CalendarUnavailable()

    def event_live(self):
        self.bot.calendar.active_windows.side_effect = None
        self.bot.calendar.active_windows.return_value = [self.ethrome]

    def modes(self):
        for name, enter, expected in (('none', self.none_running, 'No Builder Hub hackathon'),
                                      ('unverified', self.unverified, 'could not verify')):
            enter()
            with self.subTest(mode=name):
                self.tg.sent.clear()
                yield name, expected

    def say(self, text, *, private=False):
        self.tg.sent.clear()
        surface = {'chat': 2, 'topic': None} if private else {}
        self.bot.handle(self.message(text, user=2, **surface))
        return self.tg.sent[-1]['text']

    def data(self):
        instructions = self.prompts[-1]['instructions']
        return json.loads(instructions.split('EVENT_DATA:\n')[1].split('\nSOURCE_EXCERPTS:')[0])

    def test_general_cap_rolls_over_but_an_event_cap_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state.sqlite', event_cap_micro=100)
            self.addCleanup(store.close)
            for event in (GENERAL_EVENT, 'some-event'):
                store.reserve('old-' + event, event, 5, 80)
            with self.assertRaises(BudgetExceeded):
                store.reserve('now', GENERAL_EVENT, 6, 80)
            store.db.execute('UPDATE usage SET created=created-?', (31 * 86400,))
            self.assertTrue(store.reserve('later', GENERAL_EVENT, 6, 80))
            with self.assertRaises(BudgetExceeded):
                store.reserve('later-event', 'some-event', 6, 80)

    def test_ai_help_carries_no_event_facts_in_either_mode(self):
        self.activate()
        self.dm()
        for name, _ in self.modes():
            for private in (True, False):
                question = 'What is Fuji?' if private else '@wolfie_test_bot What is Fuji?'
                answer = self.say(question, private=private)
                self.assertIn('Try the Fuji network.', answer)
                data = self.data()
                self.assertEqual(set(data), {'confirmed_hackathon', 'calendar_status', 'note', 'event_calendar_url'})
                self.assertFalse(data['confirmed_hackathon'])
                self.assertEqual(data['calendar_status'], 'none_running' if name == 'none' else 'unverified')
                self.assertNotIn('ETHRome', self.prompts[-1]['instructions'])
                self.assertIn('never state or invent tracks', self.prompts[-1]['instructions'])

    def test_contract_questions_retrieve_docs_with_and_without_an_event(self):
        self.activate()
        self.dm()
        url = 'https://build.avax.network/academy/foundry'
        self.kb.db.execute('INSERT INTO docs VALUES(?,?,?,?)', (
            'Foundry', 'Deploy a smart contract with Foundry.', url, '2026-09-10'))
        for enter in (self.event_live, self.none_running):
            enter()
            answer = self.say('How do I deploy a smart contract with Foundry?', private=True)
            self.assertIn(url, answer)

    def test_event_question_without_event_adds_no_event_sources(self):
        self.activate()
        self.none_running()
        answer = self.say('@wolfie_test_bot What are the prizes?')
        self.assertNotIn('References consulted', answer)

    def test_help_start_resources_and_starter_work(self):
        self.activate()
        self.dm()
        for _, expected in self.modes():
            for command in ('/help', '/start'):
                text = self.say(command, private=True)
                self.assertIn(expected, text)
                self.assertIn('/resources', text)
                self.assertNotIn('ETHRome', text)
            self.assertIn('43113', self.say('/resources Fuji'))
            starter = self.say('/starter', private=True)
            self.assertIn('43113', starter)
            self.assertNotIn('/faucet 0x', starter)
            self.assertNotIn('ETHRome', starter)

    def test_deep_link_start_works_between_hackathons(self):
        self.activate()
        self.none_running()
        token = self.store.binding(-100)['token']
        self.assertIn('No Builder Hub hackathon', self.say('/start ' + token, private=True))
        self.assertIsNotNone(self.store.dm_binding(2))

    def test_event_commands_and_drops_are_closed(self):
        self.activate()
        self.bot.wallet = test_bot.WalletFixture()
        for _, expected in self.modes():
            for command in ('/tracks', '/submit', '/mentor', '/events', '/event ' + self.ethrome.id,
                            '/faucet 0x' + '1' * 40, '/faucet nonsense'):
                text = self.say(command)
                self.assertIn(expected, text, command)
                self.assertNotIn('ETHRome', text)
        self.assertEqual(self.bot.wallet.sent, [])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM faucet_drops').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM info_cards').fetchone()[0], 0)
        self.assertEqual(self.prompts, [])

    def test_bare_faucet_shows_manual_guide_without_promising_a_drop(self):
        self.activate()
        self.dm()
        for _, _expected in self.modes():
            text = self.say('/faucet', private=True)
            self.assertIn('avalanche-academy', text)
            self.assertNotIn('request one 0.1 AVAX', text)
            self.assertNotIn('/faucet 0x', text)

    def test_unverified_calendar_keeps_choice_but_verified_empty_clears_expired_one(self):
        self.activate()
        self.store.choose_event(2, -100, self.ethrome.id)
        self.unverified()
        self.say('/help')
        self.assertEqual(self.store.event_choice(2, -100), self.ethrome.id)
        self.none_running()
        self.say('/help')
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_usage_and_history_are_separate_from_events(self):
        self.activate()
        self.dm()
        self.say('EventOnlyProject', private=True)
        self.none_running()
        self.say('GeneralOnlyProject', private=True)
        self.assertNotIn('EventOnlyProject', str(self.prompts[-1]['input']))
        self.event_live()
        self.say('What next?', private=True)
        self.assertNotIn('GeneralOnlyProject', str(self.prompts[-1]['input']))
        events = [row['event'] for row in self.store.db.execute('SELECT event FROM usage ORDER BY created')]
        self.assertEqual(events, [self.ethrome.id, GENERAL_EVENT, self.ethrome.id])
        self.say('/forget', private=True)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)

    def test_general_usage_counts_against_global_user_and_event_caps(self):
        self.activate()
        self.none_running()
        for cap, kwargs, message in (('global', {'cap_micro': 1}, 'AI budget is currently unavailable'),
                                     ('event', {'event_cap_micro': 1}, 'outside hackathons is reached')):
            with self.subTest(cap=cap):
                store = Store(test_bot.Path(self.tmp.name) / f'{cap}.sqlite', **kwargs)
                self.addCleanup(store.close)
                store.bind(-100, 23, 'dynamic')
                self.bot.store = store
                text = self.say('@wolfie_test_bot What is Fuji?')
                self.assertIn(message, text)
                self.assertNotIn('/tracks', text)
        store = Store(test_bot.Path(self.tmp.name) / 'user.sqlite')
        self.addCleanup(store.close)
        store.bind(-100, 23, 'dynamic')
        store.reserve('earlier', self.ethrome.id, 2, 3_000_000)
        self.bot.store = store
        self.assertIn('daily AI allowance', self.say('@wolfie_test_bot What is Fuji?'))
        self.assertEqual(self.prompts, [])

    def test_provider_failure_does_not_offer_event_commands(self):
        self.activate()
        self.none_running()
        for code in (None, 'insufficient_quota'):
            def failure(_, code=code):
                raise ServiceError('down', code=code)
            self.model.complete = failure
            text = self.say('@wolfie_test_bot What is Fuji?')
            self.assertNotIn('/mentor', text)
            self.assertNotIn('/tracks', text)

    def test_general_cards_never_reuse_or_rewrite_event_cards(self):
        self.activate()
        markup = []
        original = self.tg.call
        def record(method, payload):
            if method == 'editMessageReplyMarkup':
                markup.append(payload)
            return original(method, payload)
        self.tg.call = record
        self.tg.sent.clear()
        self.say('/faucet')
        event_card = self.store.card(-100, 23, '/faucet:' + self.ethrome.id)['message_id']
        event_text = self.tg.visible[event_card]['text']
        self.none_running()
        self.tg.sent.clear()
        self.click_card('/faucet')
        self.click_card('/starter')
        self.unverified()
        self.click_card('/faucet')
        self.click_card('/starter')
        self.assertEqual(len(self.tg.sent), 2)  # One general card each, shared by both modes.
        self.assertEqual(self.tg.edited, [])
        self.assertEqual(markup, [])
        self.assertEqual(self.tg.visible[event_card]['text'], event_text)
        for card in self.tg.sent:
            self.assertNotIn('No Builder Hub hackathon', card['text'])
            self.assertNotIn('could not verify', card['text'])

    def test_general_buttons_offer_only_working_actions(self):
        self.activate()
        self.none_running()
        self.tg.sent.clear()
        self.bot.handle(self.message('/help', user=2))
        buttons = self.tg.sent[-1]['buttons']
        self.assertEqual([b['callback_data'] for b in buttons[0]], ['/faucet', '/starter', '/events'])
        self.assertIn('url', buttons[1][0])


if __name__ == '__main__':
    unittest.main()
