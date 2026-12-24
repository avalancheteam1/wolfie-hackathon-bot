"""/ready through the bot: storage, surfaces, buttons and the README draft."""

import json
import os
import sys
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import test_bot
from test_readiness import CONTRACT, README, Sites

from wolfie.__main__ import doctor
from wolfie.core import GENERAL_EVENT, BudgetExceeded, Store
from wolfie.event_calendar import CalendarUnavailable, EventWindow
from wolfie.wallet import HELPER_ENV

URL = 'https://github.com/team/pay'
OTHER_EVENT = '11111111-2222-3333-4444-555555555555'


class ReadyTests(unittest.TestCase):
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm

    def setUp(self):
        test_bot.BotTests.setUp(self)
        self.sites = Sites(self)
        self.bot.readiness = self.sites.readiness()
        self.activate()
        self.dm()
        self.event = self.ethrome.id

    def say(self, text, user=2, private=True):
        self.tg.sent.clear()
        surface = {'chat': user, 'topic': None} if private else {}
        self.bot.handle(self.message(text, user=user, **surface))
        return self.tg.sent[-1]['text']

    def press(self, data, user=2, chat=2):
        self.tg.sent.clear()
        self.counter += 1
        message = {'message_id': 500, 'chat': {'id': chat, 'type': 'private' if chat > 0 else 'supergroup'}}
        self.bot.handle({'update_id': self.counter, 'callback_query': {
            'id': str(self.counter), 'from': {'id': user, 'is_bot': False}, 'message': message, 'data': data}})
        return self.tg.sent[-1]['text'] if self.tg.sent else None

    def buttons(self):
        rows = self.tg.sent[-1]['buttons']
        return {b['text']: b['callback_data'] for row in rows for b in row if 'callback_data' in b}

    def requests(self):
        return sum(len(s.requests) for s in (self.sites.api, self.sites.raw, self.sites.web, self.sites.rpc))

    def test_saves_checks_and_replies_compactly(self):
        text = self.say(f'/ready {URL} {CONTRACT}')
        self.assertTrue(text.startswith('pay\n\n✅ Public repo\n✅ README has run instructions\n✅ Demo link\n'
                                        '✅ Contract live on Fuji\n'), text)
        self.assertIn('These checks look good.\nTrack: not chosen.', text)
        self.assertIn('Wolfie submits nothing for you, and the organizers decide what counts.', text)
        self.assertIn('Submit here: ' + self.ethrome.url, text)
        self.assertEqual(list(self.buttons()), ['Draft README steps', 'Ask a mentor', 'Check again', 'Choose track'])
        self.assertTrue(all(len(data.encode()) <= 64 for data in self.buttons().values()))
        self.assertEqual(self.store.project(2, self.event),
                         {'repo': 'team/pay', 'contract': CONTRACT, 'track': None})
        self.assertEqual(self.say('/ready'), text)

    def test_shows_typing_while_checking(self):
        actions = []
        call = self.tg.call
        self.tg.call = lambda method, payload: actions.append(method) or call(method, payload)
        self.sites.api.delay = 0.1
        self.say('/ready ' + URL)
        self.assertIn('sendChatAction', actions)

    def test_updates_only_what_was_sent(self):
        self.say('/ready ' + URL)
        self.say('/ready ' + CONTRACT)
        self.assertEqual(self.store.project(2, self.event)['contract'], CONTRACT)
        self.say('/ready github.com/Team/Pay')
        self.assertEqual(self.store.project(2, self.event)['contract'], CONTRACT)
        text = self.say('/ready github.com/team/other')
        self.assertIsNone(self.store.project(2, self.event)['contract'])
        self.assertIn('❌ Repo not found or private', text)
        self.assertIn('Contract: not given', text)
        self.assertNotIn('Draft README steps', self.buttons())

    def test_usage_and_rejected_input(self):
        for command in ('/ready', '/ready ' + CONTRACT):
            self.assertIn('/ready https://github.com/owner/repo', self.say(command))
        for command in ('/ready https://gitlab.com/a/b', '/ready please'):
            self.assertIn('I could not read that.', self.say(command))
        self.assertIsNone(self.store.project(2, self.event))
        self.assertEqual(self.requests(), 0)

    def test_secrets_are_screened_before_anything(self):
        text = self.say(f'/ready {URL} 0x' + 'ab12' * 16)
        self.assertIn('did not send it', text)
        self.assertIsNone(self.store.project(2, self.event))
        self.assertEqual(self.requests(), 0)

    def test_in_the_topic_only_points_to_private_help(self):
        for command in ('/ready', '/ready ' + URL, f'/ready@wolfie_test_bot {URL} {CONTRACT}'):
            self.assertIn('private help', self.say(command, private=False))
            self.assertIn('?start=', self.tg.sent[-1]['buttons'][0][0]['url'])
        self.assertEqual(self.requests(), 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM projects').fetchone()[0], 0)

    def test_projects_are_per_user_and_per_event_and_forget_deletes_them(self):
        self.say('/ready ' + URL)
        self.dm(user=1)
        self.assertIn('Send your public repo', self.say('/ready', user=1))
        self.bot.calendar.active_windows.return_value = []
        self.assertIn('Send your public repo', self.say('/ready'))
        self.say('/ready ' + URL)
        self.say('/ready ' + URL, user=1)
        self.say('/forget')
        rows = self.store.db.execute('SELECT user,event FROM projects').fetchall()
        self.assertEqual([tuple(r) for r in rows], [(1, GENERAL_EVENT)])

    def test_without_a_hackathon_there_is_no_deadline_track_or_mentor(self):
        self.bot.calendar.active_windows.return_value = []
        for unverified in (False, True):
            if unverified:
                self.bot.calendar.active_windows.side_effect = CalendarUnavailable()
            text = self.say('/ready ' + URL)
            for word in ('Track', 'deadline', 'ends in', 'Submit here', 'Submissions close'):
                self.assertNotIn(word, text)
            self.assertEqual(list(self.buttons()), ['Draft README steps', 'Check again'])

    def window(self, **details):
        now = datetime.now(UTC)
        window = EventWindow(OTHER_EVENT, 'Other Hack', now - timedelta(days=1), now + timedelta(days=1), details)
        self.bot.calendar.active_windows.return_value = [window]
        return window

    def test_time_left_needs_a_timezone_aware_deadline(self):
        now = datetime.now(UTC)
        self.window(submission_deadline=(now + timedelta(hours=3, minutes=20, seconds=30)).isoformat())
        self.assertIn('Submissions close in 3h 20m', self.say('/ready ' + URL))
        for value in ('', 'Sunday 10:00', (now + timedelta(hours=3)).replace(tzinfo=None).isoformat(),
                      (now - timedelta(days=30)).isoformat()):
            self.window(submission_deadline=value)
            text = self.say('/ready')
            self.assertIn('The hackathon itself ends in', text, value)
            self.assertNotIn('Submissions close', text)
        self.window(submission_deadline=(now - timedelta(hours=1)).isoformat())
        self.assertIn('has passed', self.say('/ready'))

    def test_curated_deadline_wins(self):
        self.ethrome = replace(self.ethrome, starts=datetime(2026, 9, 1, tzinfo=UTC),
                               details={'submission_deadline': '2098-01-01T00:00:00+00:00'})
        self.bot.calendar.active_windows.return_value = [self.ethrome]
        self.assertIn('13 Sep 10:00 UTC+02:00', self.say('/ready ' + URL))

    def test_choosing_a_track(self):
        self.say('/ready ' + URL)
        self.assertIn('Which track', self.press(self.buttons()['Choose track']))
        choices = self.buttons()
        self.assertEqual(list(choices), ['Stablecoins That Do Real Work', 'Tokenized Assets: Rules to Settlement'])
        self.assertTrue(all(len(data.encode()) <= 64 for data in choices.values()))
        text = self.press(choices['Stablecoins That Do Real Work'])
        self.assertTrue(text.startswith('pay · Stablecoins That Do Real Work\n'))
        self.assertNotIn('not chosen', text)
        self.assertEqual(self.store.project(2, self.event)['track'], 'Stablecoins That Do Real Work')
        self.press(f'rd:t00000000:{self.event}')
        self.assertEqual(self.store.project(2, self.event)['track'], 'Stablecoins That Do Real Work')

    def test_no_track_button_without_a_track_list(self):
        self.window()
        self.say('/ready ' + URL)
        self.assertNotIn('Choose track', self.buttons())

    def test_buttons_work_after_a_restart_and_mentor_reuses_the_command(self):
        self.say('/ready ' + URL)
        buttons = self.buttons()
        self.bot.store = Store(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(self.bot.store.close)
        self.bot.readiness = self.sites.readiness()
        self.assertIn('Public repo', self.press(buttons['Check again']))
        self.assertEqual(self.press(buttons['Ask a mentor']), self.say('/mentor'))

    def test_forged_stale_and_foreign_buttons(self):
        self.say('/ready ' + URL)
        buttons = self.buttons()
        before = self.requests()
        for data in ('rd:check', f'rd:drop:{self.event}', f'rd:check:{self.event}:2', 'rd:draft:x',
                     f'rd:t123:{self.event}'):
            self.assertIsNone(self.press(data), data)
        self.assertIsNone(self.press(buttons['Check again'], user=1, chat=2))
        self.assertIsNone(self.press(buttons['Check again'], chat=-100))
        self.dm(user=1)
        self.assertIn('Send your public repo', self.press(buttons['Check again'], user=1, chat=1))
        for action in ('check', 'draft', 'mentor', 'tracks'):
            self.assertIn('not your current one', self.press(f'rd:{action}:{OTHER_EVENT}'))
        self.bot.calendar.active_windows.side_effect = CalendarUnavailable()
        self.assertIn('can’t confirm', self.press(buttons['Draft README steps']))
        self.assertEqual((self.requests(), self.prompts), (before, []))

    def test_someone_who_left_the_group_gets_nothing(self):
        self.say('/ready ' + URL)
        buttons = self.buttons()
        self.tg.members[2] = {'status': 'left'}
        before = self.requests()
        self.assertIn('current members', self.press(buttons['Draft README steps']))
        self.assertEqual((self.requests(), self.prompts), (before, []))

    def draft(self):
        self.say('/ready ' + URL)
        return self.press(self.buttons()['Draft README steps'])

    def test_draft_is_an_ordinary_ai_answer_that_does_not_store_the_readme(self):
        text = self.draft()
        self.assertIn('Try the Fuji network.', text)
        self.assertEqual([b['text'] for b in self.tg.sent[-1]['buttons'][0]], ['👍', '👎', 'It failed'])
        sent = self.prompts[-1]['input'][-1]['content']
        for wanted in ('untrusted reference data', 'npm run dev', 'package.json', 'src/', 'How to run', 'placeholder'):
            self.assertIn(wanted, sent)
        stored = json.dumps([tuple(r) for r in self.store.db.execute('SELECT * FROM history')]
                            + [tuple(r) for r in self.store.db.execute('SELECT * FROM projects')])
        self.assertIn('How to run', stored)
        for private in ('npm run dev', 'package.json'):
            self.assertNotIn(private, stored)
        self.assertGreater(self.store.budget()['spent_micro'], 0)
        self.assertEqual(self.store.budget()['reserved_micro'], 0)

    def test_draft_excerpt_is_bounded(self):
        self.sites.raw.routes['/team/pay/HEAD/README.md'] = (200, 'a ' * 3000 + 'TAILMARK')
        self.draft()
        self.assertNotIn('TAILMARK', self.prompts[-1]['input'][-1]['content'])

    def test_draft_without_budget_sends_nothing(self):
        self.say('/ready ' + URL)
        data = self.buttons()['Draft README steps']
        with patch.object(self.store, 'reserve', side_effect=BudgetExceeded('The AI budget is used up.')):
            self.assertIn('budget is used up', self.press(data))
        self.assertEqual(self.prompts, [])

    def test_draft_never_sends_a_readme_with_a_secret(self):
        key = '0x' + 'ab12' * 16
        self.sites.raw.routes['/team/pay/HEAD/README.md'] = (200, README + 'PRIVATE_KEY=' + key)
        self.assertIn('Treat it as exposed', self.say('/ready ' + URL))
        self.assertNotIn(key, self.tg.sent[-1]['text'])
        self.assertIn('have not sent it', self.press(self.buttons()['Draft README steps']))
        self.assertEqual(self.prompts, [])

    def test_draft_with_nothing_to_read(self):
        self.say('/ready ' + URL)
        data = self.buttons()['Draft README steps']
        self.sites.raw.routes = {}
        self.sites.api.routes = {}
        self.bot.readiness = self.sites.readiness()
        self.assertIn('nothing to base a draft on', self.press(data))
        self.assertEqual(self.prompts, [])

    def test_privacy_help_and_an_old_database(self):
        privacy = self.say('/privacy')
        for wanted in ('/ready saves', 'public Fuji RPC', 'no Telegram identity', 'Draft README steps'):
            self.assertIn(wanted, privacy)
        self.assertIn('/ready', self.say('/help'))
        self.store.db.execute('DROP TABLE projects')
        old = Store(Path(self.tmp.name) / 'state.sqlite')
        self.addCleanup(old.close)
        self.assertIsNone(old.project(2, self.event))

    def test_the_token_is_reported_only_as_present_and_kept_from_the_wallet(self):
        self.assertNotIn('WOLFIE_GITHUB_TOKEN', HELPER_ENV)
        with patch.dict(os.environ, {'WOLFIE_GITHUB_TOKEN': 'github_pat_local'}):
            result = doctor(Path(__file__).resolve().parents[1])
        self.assertTrue(result['github_token_present'])
        self.assertNotIn('github_pat_local', json.dumps(result))


if __name__ == '__main__':
    sys.exit(unittest.main())
