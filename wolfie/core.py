"""Event catalog and durable state. Monetary values are integer micro-USD."""

import json
import re
import secrets
import sqlite3
import threading
import time
from functools import wraps
from pathlib import Path

CAP_MICRO = 50_000_000
# Usage and history bucket while no hackathon is confirmed. Event IDs are UUIDs.
GENERAL_EVENT = 'general'
# An event cap ends with its event; general help never ends, so its cap rolls.
GENERAL_WINDOW_SECONDS = 30 * 86400


class BudgetExceeded(Exception):
    pass


class FaucetLimit(Exception):
    pass


def _locked(method):
    """Workers share one connection, so a whole method (with its transaction) runs alone."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return locked


class Catalog:
    def __init__(self, directory: Path):
        self.events: dict[str, dict] = {}
        for path in sorted(directory.glob('*.json')):
            event = json.loads(path.read_text())
            if not re.fullmatch(r'[a-z0-9-]{1,48}', event['id']):
                raise ValueError('Invalid event identifier')
            if event['id'] in self.events:
                raise ValueError('Duplicate event identifier')
            self.events[event['id']] = event

    def match(self, title: str):
        title = title.casefold()
        years = set(re.findall(r'\b20\d{2}\b', title))
        candidates = [e for e in self.events.values()
                      if (not years or years == {str(e['year'])}) and any(
                          re.search(r'(?<!\w)' + re.escape(a) + r'(?!\w)', title)
                          for a in e['aliases'])]
        return candidates[0] if len(candidates) == 1 else None

    def public(self, event_id: str):
        e = self.events[event_id]
        return {'id': e['id'], 'name': e['name'], 'timezone': e['timezone'],
                'starts': e['starts'], 'ends': e['ends'], **e['public']}

    def for_window(self, window):
        # A curated pack is usable only for the exact selected Builder Hub ID.
        match = next((e for e in self.events.values()
                      if e['public'].get('event_url') == window.url), None)
        if match:
            result = self.public(match['id'])
        else:
            info = window.details
            result = {
                'event_url': window.url, 'timezone': info.get('timezone', 'UTC'),
                'description': info.get('description', ''), 'venue': info.get('location', ''),
                'tracks': info.get('tracks', []),
                'tracks_status': (info.get('tracks_text') or info.get('description')
                                  or 'See the published tracks and requirements on the event page.')[:2800]
                                  + '\n' + window.url,
                'published_tracks': info.get('tracks_text', ''),
                'published_judging': info.get('judging_guidelines', ''),
                'submission': 'Submission instructions for ' + window.title + ':\n' + window.url
                              + ('\nPublished submission deadline: ' + info['submission_deadline']
                                 if info.get('submission_deadline') else '')
                              + '\nFollow this event’s submission instructions on Builder Hub.',
                'mentor': 'See the organizers and community links for ' + window.title + ':\n' + window.url,
            }
        return {**result, 'id': window.id, 'name': window.title,
                'starts': window.starts.isoformat(), 'ends': window.ends.isoformat(),
                'faucet': {'enabled': True, 'drop_avax': '0.1', 'event_cap_avax': '5'}}


class Store:
    def __init__(self, path: Path, *, cap_micro: int = CAP_MICRO,
                 event_cap_micro: int | None = None):
        if type(cap_micro) is not int or cap_micro <= 0:
            raise ValueError('Global AI budget cap must be positive integer micro-USD')
        if event_cap_micro is not None and (type(event_cap_micro) is not int or event_cap_micro <= 0):
            raise ValueError('Event AI budget cap must be positive integer micro-USD')
        self.cap_micro = cap_micro
        self.event_cap_micro = event_cap_micro
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS bindings(chat INTEGER PRIMARY KEY, topic INTEGER NOT NULL,
                event TEXT NOT NULL, token TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS dm(user INTEGER PRIMARY KEY, chat INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS event_choices(user INTEGER NOT NULL, chat INTEGER NOT NULL,
                event TEXT NOT NULL, explicit INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(user,chat));
            CREATE TABLE IF NOT EXISTS inbox(id INTEGER PRIMARY KEY, user INTEGER,
                payload TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS setup_order(chat INTEGER PRIMARY KEY, message INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS updates(id INTEGER PRIMARY KEY, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, scope TEXT NOT NULL,
                user INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created REAL NOT NULL);
            CREATE INDEX IF NOT EXISTS history_scope ON history(scope, id);
            CREATE TABLE IF NOT EXISTS usage(id TEXT PRIMARY KEY, event TEXT NOT NULL,
                user INTEGER NOT NULL, reserved INTEGER NOT NULL, actual INTEGER,
                created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS flags(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS receipts(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS info_cards(chat INTEGER NOT NULL, topic INTEGER NOT NULL,
                kind TEXT NOT NULL, message_id INTEGER, digest TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY(chat,topic,kind));
            CREATE TABLE IF NOT EXISTS faucet_drops(request_id TEXT PRIMARY KEY,
                event TEXT NOT NULL, user INTEGER NOT NULL, address TEXT NOT NULL,
                amount_wei INTEGER NOT NULL, tx_hash TEXT, status TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS feedback(answer TEXT NOT NULL, event TEXT NOT NULL,
                user INTEGER NOT NULL, vote TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(answer,user));
            CREATE TABLE IF NOT EXISTS projects(user INTEGER NOT NULL, event TEXT NOT NULL,
                repo TEXT NOT NULL, contract TEXT, track TEXT, updated REAL NOT NULL,
                PRIMARY KEY(user,event));
            CREATE UNIQUE INDEX IF NOT EXISTS faucet_event_user
                ON faucet_drops(event,user);
            CREATE UNIQUE INDEX IF NOT EXISTS faucet_event_address
                ON faucet_drops(event,address);
        ''')
        if 'explicit' not in {row['name'] for row in self.db.execute('PRAGMA table_info(event_choices)')}:
            self.db.execute('ALTER TABLE event_choices ADD COLUMN explicit INTEGER NOT NULL DEFAULT 0')

    @_locked
    def close(self):
        self.db.close()

    @_locked
    def card(self, chat: int, topic: int, kind: str):
        row = self.db.execute('SELECT * FROM info_cards WHERE chat=? AND topic=? AND kind=?',
                              (chat, topic, kind)).fetchone()
        return dict(row) if row else None

    @_locked
    def claim_card(self, chat: int, topic: int, kind: str, digest: str):
        """Reserve before sending. An uncertain first send must never be replayed."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.card(chat, topic, kind)
            if row is None:
                self.db.execute('INSERT INTO info_cards VALUES(?,?,?,NULL,?,?)',
                                (chat, topic, kind, digest, 'pending'))
                result = {'action': 'send', 'message_id': None}
            elif row['status'] != 'ready':
                result = {'action': 'pending', 'message_id': row['message_id']}
            elif row['digest'] == digest:
                result = {'action': 'existing', 'message_id': row['message_id']}
            else:
                self.db.execute("UPDATE info_cards SET status='editing' WHERE chat=? AND topic=? AND kind=?",
                                (chat, topic, kind))
                result = {'action': 'edit', 'message_id': row['message_id']}
            self.db.execute('COMMIT')
            return result
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    @_locked
    def finish_card(self, chat: int, topic: int, kind: str, message_id: int, digest: str):
        if type(message_id) is not int or message_id <= 0:
            raise ValueError('Invalid Telegram card message ID')
        cursor = self.db.execute("""UPDATE info_cards SET message_id=?,digest=?,status='ready'
            WHERE chat=? AND topic=? AND kind=? AND status IN ('pending','editing')""",
                                (message_id, digest, chat, topic, kind))
        if cursor.rowcount != 1:
            raise ValueError('No outstanding card publication')

    @_locked
    def release_card_edit(self, chat: int, topic: int, kind: str):
        # Editing is safe to retry on the same message; never turn it into a fresh send.
        self.db.execute("""UPDATE info_cards SET status='ready' WHERE chat=? AND topic=? AND kind=?
            AND status='editing' AND message_id IS NOT NULL""", (chat, topic, kind))

    @_locked
    def bind(self, chat: int, topic: int, event: str):
        self.db.execute('''INSERT INTO bindings VALUES(?,?,?,?) ON CONFLICT(chat)
            DO UPDATE SET topic=excluded.topic,event=excluded.event,token=excluded.token''',
                        (chat, topic, event, secrets.token_urlsafe(18)))

    @_locked
    def setup(self, chat: int, topic: int, message: int):
        """Telegram message IDs order authorized setup commands within a chat."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            changed = self.db.execute("""INSERT INTO setup_order VALUES(?,?) ON CONFLICT(chat)
                DO UPDATE SET message=excluded.message WHERE message < excluded.message""",
                                      (chat, message)).rowcount
            if changed:
                self.bind(chat, topic, 'dynamic')
            self.db.execute('COMMIT')
        except Exception:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise
        return self.binding(chat) if changed else None

    @_locked
    def binding(self, chat: int):
        row = self.db.execute('SELECT * FROM bindings WHERE chat=?', (chat,)).fetchone()
        return dict(row) if row else None

    @_locked
    def binding_token(self, token: str):
        row = self.db.execute('SELECT * FROM bindings WHERE token=?', (token,)).fetchone()
        return dict(row) if row else None

    @_locked
    def set_dm(self, user: int, chat: int):
        self.db.execute('INSERT OR REPLACE INTO dm VALUES(?,?)', (user, chat))

    @_locked
    def event_choice(self, user: int, chat: int):
        row = self.db.execute('SELECT event FROM event_choices WHERE user=? AND chat=?', (user, chat)).fetchone()
        return row['event'] if row else None

    @_locked
    def event_choice_is_explicit(self, user: int, chat: int):
        row = self.db.execute('SELECT explicit FROM event_choices WHERE user=? AND chat=?', (user, chat)).fetchone()
        return bool(row and row['explicit'])

    @_locked
    def choose_event(self, user: int, chat: int, event: str, *, explicit=True):
        self.db.execute('INSERT OR REPLACE INTO event_choices(user,chat,event,explicit) VALUES(?,?,?,?)',
                        (user, chat, event, int(explicit)))

    @_locked
    def clear_event_choice(self, user: int, chat: int):
        self.db.execute('DELETE FROM event_choices WHERE user=? AND chat=?', (user, chat))

    @_locked
    def dm_binding(self, user: int):
        row = self.db.execute('SELECT chat FROM dm WHERE user=?', (user,)).fetchone()
        return self.binding(row['chat']) if row else None

    @_locked
    def enqueue(self, update: dict, user: int | None):
        number = update['update_id']
        inserted = self.db.execute("""INSERT INTO inbox(id,user,payload,created)
            SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM updates WHERE id=?)
            ON CONFLICT(id) DO NOTHING""",
            (number, user, json.dumps(update), time.time(), number)).rowcount
        if not inserted and not self.db.execute("""SELECT 1 FROM updates WHERE id=?
                UNION ALL SELECT 1 FROM inbox WHERE id=?""", (number, number)).fetchone():
            raise sqlite3.IntegrityError('Inbox write ignored')
        return inserted == 1

    @_locked
    def waiting(self, after: int, limit: int):
        rows = self.db.execute("""SELECT payload FROM inbox WHERE id>? AND payload IS NOT NULL
            ORDER BY id LIMIT ?""", (after, limit))
        return [json.loads(row[0]) for row in rows]

    @_locked
    def waiting_for(self, user: int | None, through: int):
        row = self.db.execute("""SELECT payload FROM inbox
            WHERE user IS ? AND id<=? AND payload IS NOT NULL ORDER BY id LIMIT 1""", (user, through)).fetchone()
        return json.loads(row[0]) if row else None

    @_locked
    def claim(self, update: int):
        # The durable claim is the point of no return, before any external effect.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            cursor = self.db.execute('INSERT INTO updates VALUES(?,?) ON CONFLICT(id) DO NOTHING',
                                     (update, time.time()))
            if not cursor.rowcount and not self.db.execute('SELECT 1 FROM updates WHERE id=?', (update,)).fetchone():
                raise sqlite3.IntegrityError('Claim ignored')
            self.db.execute('DELETE FROM inbox WHERE id=?', (update,))
            self.db.execute('COMMIT')
            return cursor.rowcount == 1
        except Exception:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    @_locked
    def offset(self):
        return self.db.execute("""SELECT MAX(COALESCE((SELECT MAX(id)+1 FROM updates),0),
            COALESCE((SELECT MAX(id)+1 FROM inbox),0))""").fetchone()[0]

    @_locked
    def budget(self):
        row = self.db.execute('''SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) committed,
            COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END),0) reserved,
            COALESCE(SUM(actual),0) spent FROM usage''').fetchone()
        return {'cap_micro': self.cap_micro, 'event_cap_micro': self.event_cap_micro,
                'committed_micro': row['committed'],
                'reserved_micro': row['reserved'], 'spent_micro': row['spent'],
                'stopped': bool(self.db.execute("SELECT 1 FROM flags WHERE key='budget_stop'").fetchone())}

    @_locked
    def event_budget(self, event: str):
        since = time.time() - GENERAL_WINDOW_SECONDS if event == GENERAL_EVENT else 0
        row = self.db.execute('''SELECT COALESCE(SUM(COALESCE(actual,reserved)),0) committed,
            COALESCE(SUM(CASE WHEN actual IS NULL THEN reserved ELSE 0 END),0) reserved,
            COALESCE(SUM(actual),0) spent FROM usage WHERE event=? AND created>?''', (event, since)).fetchone()
        return {'event': event, 'cap_micro': self.event_cap_micro,
                'committed_micro': row['committed'],
                'reserved_micro': row['reserved'], 'spent_micro': row['spent']}

    @_locked
    def reserve_faucet(self, request_id: str, event: str, user: int, address: str,
                       amount_wei: int, event_cap_wei: int):
        if not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
            raise ValueError('Invalid faucet address')
        address = address.lower()
        if type(amount_wei) is not int or type(event_cap_wei) is not int:
            raise ValueError('Faucet amounts must be integer wei')
        if amount_wei <= 0 or event_cap_wei < amount_wei or event_cap_wei > 5 * 10 ** 18:
            raise ValueError('Invalid faucet limits')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            existing = self.db.execute('''SELECT * FROM faucet_drops
                WHERE event=? AND (user=? OR address=?) ORDER BY created LIMIT 1''',
                                       (event, user, address)).fetchone()
            if existing:
                self.db.execute('COMMIT')
                return {'action': 'existing', **dict(existing)}
            committed = self.db.execute('''SELECT COALESCE(SUM(amount_wei),0)
                FROM faucet_drops WHERE event=? AND status IN ('reserved','uncertain','confirmed')''',
                                        (event,)).fetchone()[0]
            if committed + amount_wei > event_cap_wei:
                raise FaucetLimit('This event’s test-AVAX pool has reached its configured limit.')
            now = time.time()
            self.db.execute('INSERT INTO faucet_drops VALUES(?,?,?,?,?,NULL,?,?,?)',
                            (request_id, event, user, address, amount_wei,
                             'reserved', now, now))
            self.db.execute('COMMIT')
            return {'action': 'send', 'request_id': request_id, 'event': event,
                    'user': user, 'address': address, 'amount_wei': amount_wei,
                    'tx_hash': None, 'status': 'reserved'}
        except BaseException:
            if self.db.in_transaction:
                self.db.execute('ROLLBACK')
            raise

    @_locked
    def confirm_faucet(self, request_id: str, tx_hash: str):
        if not re.fullmatch(r'0x[0-9a-fA-F]{64}', tx_hash):
            raise ValueError('Invalid faucet transaction hash')
        cursor = self.db.execute('''UPDATE faucet_drops SET tx_hash=?,status='confirmed',updated=?
            WHERE request_id=? AND status='reserved' ''', (tx_hash, time.time(), request_id))
        if cursor.rowcount != 1:
            raise ValueError('No reserved faucet request')

    @_locked
    def mark_faucet_uncertain(self, request_id: str):
        self.db.execute('''UPDATE faucet_drops SET status='uncertain',updated=?
            WHERE request_id=? AND status='reserved' ''', (time.time(), request_id))

    @_locked
    def release_faucet(self, request_id: str):
        self.db.execute("DELETE FROM faucet_drops WHERE request_id=? AND status='reserved'",
                        (request_id,))

    @_locked
    def faucet_summary(self, event: str):
        row = self.db.execute('''SELECT COUNT(*) count,COALESCE(SUM(amount_wei),0) committed_wei,
            SUM(CASE WHEN status='confirmed' THEN 1 ELSE 0 END) confirmed,
            SUM(CASE WHEN status='uncertain' THEN 1 ELSE 0 END) uncertain
            FROM faucet_drops WHERE event=? AND status IN ('reserved','uncertain','confirmed')''',
                              (event,)).fetchone()
        return dict(row)

    @_locked
    def reserve(self, usage_id: str, event: str, user: int, amount: int,
                user_cap: int = 3_000_000):
        if type(amount) is not int or amount <= 0:
            raise ValueError('Reservation must be positive integer micro-USD')
        hint = ('Use /resources or /starter.' if event == GENERAL_EVENT
                else 'Use /resources, /tracks, /submit, /faucet or /mentor.')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            if self.db.execute('SELECT 1 FROM usage WHERE id=?', (usage_id,)).fetchone():
                self.db.execute('COMMIT')
                return False
            budget = self.budget()
            now = time.time()
            daily = self.db.execute('''SELECT COALESCE(SUM(COALESCE(actual,reserved)),0)
                FROM usage WHERE user=? AND created>?''', (user, now - 86400)).fetchone()[0]
            recent = self.db.execute('SELECT COUNT(*) FROM usage WHERE user=? AND created>?',
                                     (user, now - 60)).fetchone()[0]
            if budget['stopped'] or budget['committed_micro'] + amount > self.cap_micro:
                raise BudgetExceeded('The AI budget is currently unavailable. ' + hint)
            if self.event_cap_micro is not None:
                ev_committed = self.event_budget(event)['committed_micro']
                if ev_committed + amount > self.event_cap_micro:
                    bucket = ('The AI budget for help outside hackathons' if event == GENERAL_EVENT
                              else 'This event’s AI budget')
                    raise BudgetExceeded(bucket + ' is reached. ' + hint)
            if daily + amount > user_cap:
                raise BudgetExceeded('You have reached your daily AI allowance. ' + hint)
            if recent >= 5:
                raise BudgetExceeded('Please wait a minute before another AI question.')
            self.db.execute('INSERT INTO usage VALUES(?,?,?,?,NULL,?)',
                            (usage_id, event, user, amount, now))
            self.db.execute('COMMIT')
            return True
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    @_locked
    def settle(self, usage_id: str, actual: int, receipt=None):
        if type(actual) is not int or actual < 0:
            raise ValueError('Invalid usage amount')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.db.execute('SELECT reserved,actual FROM usage WHERE id=?', (usage_id,)).fetchone()
            if not row:
                raise ValueError('No reservation')
            if row['actual'] is not None:
                raise ValueError('Usage already settled')
            self.db.execute('UPDATE usage SET actual=? WHERE id=?', (actual, usage_id))
            if receipt:
                safe = {k: receipt[k] for k in ('response_id', 'model', 'input_tokens', 'output_tokens') if k in receipt}
                self.db.execute('INSERT INTO receipts VALUES(?,?)', (usage_id, json.dumps(safe)))
            if actual > row['reserved'] or self.budget()['committed_micro'] > self.cap_micro:
                self.db.execute("INSERT OR REPLACE INTO flags VALUES('budget_stop','usage_overrun')")
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    @_locked
    def remember(self, scope: str, user: int, role: str, content: str):
        if role not in ('user', 'assistant'):
            raise ValueError('Invalid history role')
        self.db.execute('INSERT INTO history(scope,user,role,content,created) VALUES(?,?,?,?,?)',
                        (scope, user, role, content[:6000], time.time()))
        self.db.execute('''DELETE FROM history WHERE scope=? AND id NOT IN
            (SELECT id FROM history WHERE scope=? ORDER BY id DESC LIMIT 8)''', (scope, scope))
        self.prune()

    @_locked
    def prune(self):
        cutoff = time.time() - 7 * 86400
        self.db.execute('DELETE FROM history WHERE created<?', (cutoff,))
        expired = self.db.execute('''UPDATE inbox SET user=NULL,payload=NULL
            WHERE created<? AND payload IS NOT NULL''', (cutoff,)).rowcount
        if expired:
            print(json.dumps({'status': 'inbox_expired', 'count': expired}), flush=True)

    @_locked
    def history(self, scope: str):
        self.prune()
        rows = self.db.execute('SELECT role,content FROM history WHERE scope=? ORDER BY id', (scope,))
        return [dict(row) for row in rows]

    @_locked
    def answer(self, usage_id: str):
        """The event and asker of a completed AI answer, or None."""
        row = self.db.execute('SELECT event,user FROM usage WHERE id=? AND actual IS NOT NULL',
                              (usage_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def vote(self, answer: str, event: str, user: int, vote: str):
        """One current vote per user and answer."""
        self.db.execute('INSERT OR REPLACE INTO feedback VALUES(?,?,?,?,?)',
                        (answer, event, user, vote, time.time()))

    @_locked
    def claim_failure_reply(self, answer: str, user: int):
        """True once per user and answer, so pressing again or changing back posts nothing."""
        cursor = self.db.execute("INSERT OR IGNORE INTO flags VALUES(?,'1')", (f'failed:{user}:{answer}',))
        return cursor.rowcount == 1

    @_locked
    def feedback_totals(self, event: str):
        totals = {'up': 0, 'down': 0, 'failed': 0}
        totals.update(self.db.execute('SELECT vote,COUNT(*) FROM feedback WHERE event=? GROUP BY vote',
                                      (event,)).fetchall())
        return totals

    @_locked
    def project(self, user: int, event: str):
        row = self.db.execute('SELECT repo,contract,track FROM projects WHERE user=? AND event=?',
                              (user, event)).fetchone()
        return dict(row) if row else None

    @_locked
    def save_project(self, user: int, event: str, repo: str, contract: str | None, track: str | None):
        self.db.execute('INSERT OR REPLACE INTO projects VALUES(?,?,?,?,?,?)',
                        (user, event, repo, contract, track, time.time()))

    @_locked
    def forget(self, user: int, through: int | None = None):
        # Keep later commands already delivered in the same poll.
        self.db.execute("""UPDATE inbox SET user=NULL,payload=NULL
            WHERE user=? AND (? IS NULL OR id<=?)""", (user, through, through))
        self.db.execute('DELETE FROM projects WHERE user=?', (user,))
        self.db.execute('DELETE FROM history WHERE user=?', (user,))
        self.db.execute('DELETE FROM dm WHERE user=?', (user,))
        self.db.execute('DELETE FROM event_choices WHERE user=?', (user,))
        self.db.execute('DELETE FROM feedback WHERE user=?', (user,))
        self.db.execute('DELETE FROM flags WHERE key LIKE ?', (f'failed:{user}:%',))
