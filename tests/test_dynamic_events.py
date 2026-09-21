"""Per-participant event selection across group, DM, cards, history and faucet."""

import unittest
from dataclasses import replace
from pathlib import Path

import test_bot

from wolfie.event_calendar import CalendarUnavailable


class DynamicEventTests(unittest.TestCase):
    setUp = test_bot.BotTests.setUp
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm
    click_card = test_bot.BotTests.click_card

    def candidates(self):
        india = replace(self.ethrome, id='3f8d455d-1eb5-425b-b859-4261a0ff8ad6',
                        title='India Speedrun', details={'description': 'Build an India demo.'})
        china = replace(self.ethrome, id='093982ed-7037-4765-a066-56a5d3cff8cb',
                        title='China Launchpad', details={'description': 'Build a China demo.'})
        self.bot.calendar.active_windows.return_value = [india, china]
        return india, china

    def choose(self, event, user=2, owner=None):
        self.click_card(f'pick:{user if owner is None else owner}:{event.id}', user=user)

    def test_legacy_ethrome_binding_automatically_uses_sole_live_hackathon(self):
        self.store.bind(-100, 23, 'ethrome-2026')
        india, _ = self.candidates()
        self.bot.calendar.active_windows.return_value = [india]
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('India Speedrun', self.tg.sent[-1]['text'])
        self.assertNotIn('ETHRome', self.tg.sent[-1]['text'])
        self.assertEqual(self.store.event_choice(2, -100), india.id)
        self.bot.handle(self.message('@wolfie_test_bot What should I build?', user=2))
        self.assertIn('Build an India demo.', self.prompts[-1]['instructions'])
        self.assertNotIn('ETHRome', self.prompts[-1]['instructions'])
        self.assertNotIn('Stablecoins That Do Real Work', self.prompts[-1]['instructions'])

    def test_multiple_events_require_choice_before_model_or_wallet(self):
        self.activate()
        self.candidates()
        self.bot.wallet = test_bot.WalletFixture()
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertIn('Which hackathon', self.tg.sent[-1]['text'])
        self.assertEqual(len(self.tg.sent[-1]['buttons']), 2)
        self.assertEqual(self.bot.wallet.sent, [])
        self.assertEqual(self.prompts, [])
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_automatic_choice_requires_confirmation_when_second_hackathon_starts(self):
        self.activate()
        india, china = self.candidates()
        self.bot.calendar.active_windows.return_value = [india]
        self.bot.handle(self.message('/help', user=2))
        self.assertEqual(self.store.event_choice(2, -100), india.id)
        self.bot.calendar.active_windows.return_value = [india, china]
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('Which hackathon', self.tg.sent[-1]['text'])

    def test_explicit_choice_is_retained_through_single_event_interval(self):
        self.activate()
        india, china = self.candidates()
        self.choose(india)
        self.bot.calendar.active_windows.return_value = [india]
        self.bot.handle(self.message('/help', user=2))
        self.bot.calendar.active_windows.return_value = [india, china]
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('India Speedrun', self.tg.sent[-1]['text'])
        self.assertNotIn('Which hackathon', self.tg.sent[-1]['text'])

    def test_users_choose_independently_and_dm_reuses_group_choice(self):
        self.activate()
        self.dm()
        india, china = self.candidates()
        self.choose(india, user=1)
        self.choose(china, user=2)
        self.bot.handle(self.message('/help', user=2, chat=2, topic=None))
        self.assertIn('China Launchpad', self.tg.sent[-1]['text'])
        self.bot.handle(self.message('/help', user=1))
        self.assertIn('India Speedrun', self.tg.sent[-1]['text'])
        self.assertEqual(self.store.binding(-100)['event'], 'dynamic')

    def test_selected_event_drives_faucet_receipt_and_expiry(self):
        self.activate()
        _, china = self.candidates()
        self.choose(china)
        wallet = test_bot.WalletFixture()
        self.bot.wallet = wallet
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        row = self.store.db.execute('SELECT * FROM faucet_drops').fetchone()
        self.assertEqual(row['event'], china.id)
        self.assertEqual(wallet.window_ends, china.ends.isoformat())
        self.assertIn(china.url, self.tg.sent[-1]['text'])

    def test_event_switch_keeps_conversation_histories_separate(self):
        self.activate()
        self.dm()
        india, china = self.candidates()
        self.choose(india)
        self.bot.handle(self.message('ProjectOnlyInIndia', user=2, chat=2, topic=None))
        self.choose(china)
        self.bot.handle(self.message('Tell me about this event', user=2, chat=2, topic=None))
        self.assertNotIn('ProjectOnlyInIndia', str(self.prompts[-1]))
        self.assertIn('China Launchpad', self.prompts[-1]['instructions'])

    def test_choice_survives_restart_and_forget_clears_it(self):
        self.activate()
        india, _ = self.candidates()
        self.choose(india)
        replacement = type(self.store)(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(replacement.close)
        self.bot.store = replacement
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('India Speedrun', self.tg.sent[-1]['text'])
        self.bot.handle(self.message('/forget', user=2))
        self.assertIsNone(replacement.event_choice(2, -100))

    def test_expired_choice_is_cleared_and_multiple_remaining_events_prompt(self):
        self.activate()
        india, china = self.candidates()
        self.choose(india)
        third = replace(china, id='ffffffff-ffff-ffff-ffff-ffffffffffff', title='Third hackathon')
        self.bot.calendar.active_windows.return_value = [china, third]
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('Which hackathon', self.tg.sent[-1]['text'])
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_expired_choice_automatically_changes_when_one_event_remains(self):
        self.activate()
        india, china = self.candidates()
        self.choose(india)
        self.bot.calendar.active_windows.return_value = [china]
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('China Launchpad', self.tg.sent[-1]['text'])
        self.assertEqual(self.store.event_choice(2, -100), china.id)

    def test_stale_selection_button_cannot_select_expired_event(self):
        self.activate()
        india, china = self.candidates()
        self.bot.calendar.active_windows.return_value = [china]
        self.choose(india)
        self.assertIn('no longer active', self.tg.sent[-1]['text'])
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_another_users_selection_button_cannot_change_either_choice(self):
        self.activate()
        india, _ = self.candidates()
        self.choose(india, user=1, owner=2)
        self.assertIsNone(self.store.event_choice(1, -100))
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_events_command_allows_switching_existing_choice(self):
        self.activate()
        india, _ = self.candidates()
        self.choose(india)
        self.bot.handle(self.message('/events', user=2))
        self.assertIn('Which hackathon', self.tg.sent[-1]['text'])

    def test_cards_for_different_events_never_overwrite_each_other(self):
        self.activate()
        india, china = self.candidates()
        self.choose(india, user=1)
        self.choose(china, user=2)
        self.click_card('/tracks', user=1)
        self.click_card('/tracks', user=2)
        first = self.store.card(-100, 23, '/tracks:' + india.id)
        second = self.store.card(-100, 23, '/tracks:' + china.id)
        self.assertNotEqual(first['message_id'], second['message_id'])
        self.assertIn('India', self.tg.visible[first['message_id']]['text'])
        self.assertIn('China', self.tg.visible[second['message_id']]['text'])
        self.assertEqual(self.tg.edited, [])

    def test_untagged_chatter_does_not_read_calendar_or_send_selection_prompt(self):
        self.activate()
        self.candidates()
        self.bot.handle(self.message('what event are we in?', user=2))
        self.bot.calendar.active_windows.assert_not_called()
        self.assertEqual(self.tg.sent, [])

    def test_calendar_failure_does_not_reuse_saved_choice(self):
        self.activate()
        india, _ = self.candidates()
        self.choose(india)
        self.bot.calendar.active_windows.side_effect = CalendarUnavailable()
        self.bot.handle(self.message('/help', user=2))
        self.assertIn('could not verify', self.tg.sent[-1]['text'])
        self.assertNotIn('India', self.tg.sent[-1]['text'])

    def test_zero_events_clear_selection_and_close_faucet(self):
        self.activate()
        india, _ = self.candidates()
        self.choose(india)
        self.bot.calendar.active_windows.return_value = []
        self.bot.handle(self.message('/faucet 0x' + '1' * 40, user=2))
        self.assertIn('No Builder Hub hackathon', self.tg.sent[-1]['text'])
        self.assertIsNone(self.store.event_choice(2, -100))

    def test_selector_pages_all_active_events_and_callback_fits_telegram(self):
        self.activate()
        india, _ = self.candidates()
        self.bot.calendar.active_windows.return_value = [
            replace(india, id=f'{n:08x}-0000-0000-0000-000000000000', title=f'Hackathon {n}')
            for n in range(12)]
        self.bot.handle(self.message('/events', user=2))
        buttons = self.tg.sent[-1]['buttons']
        self.assertEqual(len(buttons), 11)
        self.click_card(buttons[-1][0]['callback_data'])
        self.assertEqual(self.tg.sent[-1]['buttons'][0][0]['text'], 'Hackathon 10')
        self.assertTrue(all(len(button['callback_data'].encode()) <= 64
                            for row in buttons for button in row))
