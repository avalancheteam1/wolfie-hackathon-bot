import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


class CoreTests(unittest.TestCase):
    def test_only_one_connection_can_claim_a_new_topic_card(self):
        def claim(_):
            from wolfie.core import Store
            store = Store(self.path)
            try:
                return store.claim_card(-100, 23, '/tracks', 'digest')['action']
            finally:
                store.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            actions = list(pool.map(claim, range(2)))
        self.assertCountEqual(actions, ['send', 'pending'])

    def test_topic_cards_are_scoped_to_group_and_topic(self):
        for chat, topic in [(-100, 23), (-100, 24), (-200, 23)]:
            self.assertEqual(self.store.claim_card(chat, topic, '/tracks', 'digest')['action'], 'send')

    def test_pending_card_survives_restart(self):
        self.store.claim_card(-100, 23, '/tracks', 'digest')
        other = type(self.store)(self.path)
        self.addCleanup(other.close)
        self.assertEqual(other.claim_card(-100, 23, '/tracks', 'digest')['action'], 'pending')

    def setUp(self):
        from wolfie.core import Catalog, Store
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.sqlite'
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.catalog = Catalog(Path(__file__).resolve().parents[1] / 'events')

    def test_title_match_is_edition_aware(self):
        self.assertEqual(self.catalog.match('Team1 @ ETHRome 2026 Builders')['id'], 'ethrome-2026')
        self.assertEqual(self.catalog.match('ETHRome 🇮🇹')['id'], 'ethrome-2026')
        self.assertIsNone(self.catalog.match('ETHRome 2025'))
        self.assertIsNone(self.catalog.match('NotETHRome 2026'))
        self.assertIsNone(self.catalog.match('ETHRome 2025 and 2026'))

    def test_draft_fields_do_not_enter_public_context(self):
        self.catalog.events['ethrome-2026']['draft']['private_note'] = 'internal staffing discussion'
        event = self.catalog.public('ethrome-2026')
        self.assertNotIn('internal staffing discussion', json.dumps(event))
        self.assertNotIn('payout', event)

    def test_binding_survives_restart(self):
        self.store.bind(-100, 23, 'ethrome-2026')
        another = type(self.store)(self.path)
        self.addCleanup(another.close)
        self.assertEqual(another.binding(-100)['topic'], 23)

    def test_budget_cannot_be_reserved_twice_or_exceed_cap(self):
        from wolfie.core import BudgetExceeded
        self.assertTrue(self.store.reserve('1', 'ethrome-2026', 4, 30_000_000, user_cap=50_000_000))
        self.assertFalse(self.store.reserve('1', 'ethrome-2026', 4, 30_000_000, user_cap=50_000_000))
        with self.assertRaises(BudgetExceeded):
            self.store.reserve('2', 'ethrome-2026', 5, 20_000_001, user_cap=50_000_000)
        self.assertTrue(self.store.reserve('3', 'ethrome-2026', 5, 20_000_000, user_cap=50_000_000))

    def test_concurrent_connections_cannot_overspend(self):
        def reserve(n):
            from wolfie.core import BudgetExceeded, Store
            db = Store(self.path)
            try:
                return db.reserve(str(n), 'ethrome-2026', n, 30_000_000, user_cap=50_000_000)
            except BudgetExceeded:
                return False
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, [1, 2]))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.store.budget()['committed_micro'], 30_000_000)

    def test_unknown_outcome_remains_reserved_after_restart(self):
        self.store.reserve('uncertain', 'ethrome-2026', 1, 1000)
        another = type(self.store)(self.path)
        self.addCleanup(another.close)
        self.assertEqual(another.budget()['reserved_micro'], 1000)

    def test_settlement_releases_difference_and_overrun_latches(self):
        from wolfie.core import BudgetExceeded
        self.store.reserve('1', 'ethrome-2026', 1, 1000)
        self.store.settle('1', 400)
        self.assertEqual(self.store.budget()['committed_micro'], 400)
        self.store.reserve('2', 'ethrome-2026', 1, 100)
        self.store.settle('2', 200)
        with self.assertRaises(BudgetExceeded):
            self.store.reserve('3', 'ethrome-2026', 1, 1)

    def test_user_cap_and_rate_limit_include_reserved_calls(self):
        from wolfie.core import BudgetExceeded
        self.store.reserve('a', 'ethrome-2026', 1, 2_900_000)
        with self.assertRaises(BudgetExceeded):
            self.store.reserve('b', 'ethrome-2026', 1, 100_001)
        for n in range(5):
            self.store.reserve(str(n), 'ethrome-2026', 2, 1)
        with self.assertRaises(BudgetExceeded):
            self.store.reserve('sixth', 'ethrome-2026', 2, 1)

    def test_history_isolated_and_forget_does_not_reset_budget(self):
        a = 'ethrome-2026:-100:1:private'
        b = 'ethrome-2026:-100:2:private'
        self.store.remember(a, 1, 'user', 'my secret project')
        self.store.remember(b, 2, 'user', 'other project')
        self.assertEqual(self.store.history(a)[0]['content'], 'my secret project')
        self.assertEqual(len(self.store.history(b)), 1)
        self.store.reserve('paid', 'ethrome-2026', 1, 100)
        self.store.forget(1)
        self.assertEqual(self.store.history(a), [])
        self.assertEqual(len(self.store.history(b)), 1)
        self.assertEqual(self.store.budget()['committed_micro'], 100)

    def test_update_claim_is_durable(self):
        self.assertTrue(self.store.claim(123))
        self.assertFalse(self.store.claim(123))
        self.assertEqual(self.store.offset(), 124)

    def test_settlement_keeps_receipt_without_conversation_content(self):
        self.store.reserve('receipt-test', 'ethrome-2026', 1, 1000)
        self.store.settle('receipt-test', 0, receipt={'response_id': 'resp_1',
            'model': 'deepseek-v4-flash', 'input_tokens': 100, 'output_tokens': 20,
            'text': 'Do not persist this private answer in receipts'})
        row = self.store.db.execute('SELECT data FROM receipts WHERE id=?', ('receipt-test',)).fetchone()
        data = json.loads(row['data'])
        self.assertEqual(data['response_id'], 'resp_1')
        self.assertNotIn('text', data)

    def test_faucet_reservation_is_unique_per_event_user_and_address(self):
        address = '0x' + 'ab' * 20
        claim = self.store.reserve_faucet('drop-1', 'ethrome-2026', 1, address,
                                          100_000_000_000_000_000,
                                          5_000_000_000_000_000_000)
        self.assertEqual(claim['action'], 'send')
        duplicate_user = self.store.reserve_faucet('drop-2', 'ethrome-2026', 1,
                                                    '0x' + '2' * 40,
                                                    100_000_000_000_000_000,
                                                    5_000_000_000_000_000_000)
        duplicate_address = self.store.reserve_faucet('drop-3', 'ethrome-2026', 2,
                                                       address.upper().replace('0X', '0x'),
                                                       100_000_000_000_000_000,
                                                       5_000_000_000_000_000_000)
        self.assertEqual(duplicate_user['action'], 'existing')
        self.assertEqual(duplicate_address['action'], 'existing')

    def test_faucet_cap_is_per_event_and_counts_all_committed_states(self):
        from wolfie.core import FaucetLimit
        for n, status in enumerate(('reserved', 'uncertain', 'confirmed'), 1):
            request = f'drop-{n}'
            self.store.reserve_faucet(request, 'event-a', n, '0x' + str(n) * 40, 10**18, 5 * 10**18)
            if status == 'uncertain':
                self.store.mark_faucet_uncertain(request)
            elif status == 'confirmed':
                self.store.confirm_faucet(request, '0x' + 'a' * 64)
        other = type(self.store)(self.path)
        self.addCleanup(other.close)
        other.reserve_faucet('boundary', 'event-a', 4, '0x' + '4' * 40, 2 * 10**18, 5 * 10**18)
        with self.assertRaises(FaucetLimit):
            other.reserve_faucet('over', 'event-a', 5, '0x' + '5' * 40, 1, 5 * 10**18)
        # A full pool in event A leaves event B's whole pool, for the same user and address.
        claim = other.reserve_faucet('event-b', 'event-b', 1, '0x' + '1' * 40, 5 * 10**18, 5 * 10**18)
        self.assertEqual(claim['action'], 'send')

    def test_faucet_cap_above_hard_ceiling_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.reserve_faucet('big', 'event-a', 1, '0x' + '1' * 40, 1, 5 * 10**18 + 1)

    def test_concurrent_reservations_cannot_overrun_an_event_pool(self):
        from wolfie.core import FaucetLimit, Store
        def reserve(n):
            db = Store(self.path)
            try:
                db.reserve_faucet(f'request-{n}', f'event-{n % 2}', n, f'0x{n:040x}', 10**18, 5 * 10**18)
                return n % 2
            except FaucetLimit:
                return None
            finally:
                db.close()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(16)))
        self.assertEqual((results.count(0), results.count(1)), (5, 5))

    def test_legacy_faucet_rows_keep_counting_for_their_own_event(self):
        import sqlite3

        from wolfie.core import FaucetLimit, Store
        path = self.path.with_name('legacy.sqlite')
        db = sqlite3.connect(path)
        # The faucet schema as it shipped under the lifetime cap.
        db.executescript('''
            CREATE TABLE faucet_drops(request_id TEXT PRIMARY KEY, event TEXT NOT NULL,
                user INTEGER NOT NULL, address TEXT NOT NULL, amount_wei INTEGER NOT NULL,
                tx_hash TEXT, status TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
            CREATE UNIQUE INDEX faucet_event_user ON faucet_drops(event,user);
            CREATE UNIQUE INDEX faucet_event_address ON faucet_drops(event,address);
        ''')
        for n, status in enumerate(('reserved', 'uncertain', 'confirmed'), 1):
            db.execute('INSERT INTO faucet_drops VALUES(?,?,?,?,?,NULL,?,0,0)',
                       (f'old-{n}', 'old-event', n, f'0x{n:040x}', 10**18, status))
        db.commit()
        db.close()
        store = Store(path)
        self.addCleanup(store.close)
        self.assertEqual(store.faucet_summary('old-event')['committed_wei'], 3 * 10**18)
        with self.assertRaises(FaucetLimit):
            store.reserve_faucet('more', 'old-event', 4, '0x' + '4' * 40, 3 * 10**18, 5 * 10**18)
        self.assertEqual(store.reserve_faucet('again', 'old-event', 2, '0x' + '5' * 40,
                                              10**17, 5 * 10**18)['status'], 'uncertain')
        self.assertEqual(store.reserve_faucet('new', 'new-event', 1, f'0x{1:040x}',
                                              5 * 10**18, 5 * 10**18)['action'], 'send')

    def test_uncertain_faucet_drop_survives_restart_and_blocks_replay(self):
        address = '0x' + '1' * 40
        self.store.reserve_faucet('drop-1', 'ethrome-2026', 1, address,
                                  100_000_000_000_000_000,
                                  5_000_000_000_000_000_000)
        self.store.mark_faucet_uncertain('drop-1')
        another = type(self.store)(self.path)
        self.addCleanup(another.close)
        claim = another.reserve_faucet('drop-2', 'ethrome-2026', 1, address,
                                       100_000_000_000_000_000,
                                       5_000_000_000_000_000_000)
        self.assertEqual(claim['action'], 'existing')
        self.assertEqual(claim['status'], 'uncertain')


if __name__ == '__main__':
    unittest.main()
