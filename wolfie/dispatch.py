"""Polling and workers: users run in parallel, one user's updates in arrival order."""

import json
import re
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass

from .clients import ServiceError
from .core import Store
from .inbox import prepare

WORKERS = 8
MAX_PENDING = 100
DRAIN_SECONDS = 90
RETRY_SECONDS = 30


class ClaimFailed(Exception):
    """Only raised before a handler can have external effects."""

    def __init__(self, store: Store):
        self.store = store


@dataclass
class Parked:
    store: Store
    through: int  # Only replay IDs already submitted by the poller.
    due: float
    delay: float
    early: bool = True

    def defer(self):
        # A fresh failure while draining starts a new backoff.
        self.delay = min(300, self.delay * 2) if self.delay else RETRY_SECONDS
        self.due = time.monotonic() + self.delay
        self.early = False  # A busy chat must not keep waking a bad claim.


class Interrupted(BaseException):
    """Stop request during a wait. Not an Exception, so no handler swallows it."""


class Stop:
    """Signal handler that only ever interrupts calls made through `interruptibly`."""

    def __init__(self):
        self.requested = False
        self.armed = False

    def __call__(self, *_):
        self.requested = True
        if self.armed:
            self.armed = False
            raise Interrupted

    def interruptibly(self, function, *args):
        try:
            self.armed = True
            if self.requested:
                raise Interrupted
            return function(*args)
        finally:
            self.armed = False


def sender(update: dict):
    try:
        return (update.get('callback_query') or update['message'])['from']['id']
    except (KeyError, TypeError):
        return None  # No sender: the handler ignores these anyway.


def is_drop(update: dict):
    """A faucet request with an address. The wallet sends one at a time, so only one may run."""
    message = update.get('message')
    text = message.get('text') if isinstance(message, dict) else None
    return isinstance(text, str) and re.match(r'\s*/faucet(@\w+)?\s+\S', text) is not None


class Dispatcher:
    def __init__(self, handle, workers: int = WORKERS, limit: int = MAX_PENDING):
        self.handle, self.limit = handle, limit
        self.queues: dict = {}  # sender -> waiting updates; present while that sender has work
        self.ready: deque = deque()  # senders with work and no worker on them
        self.held: dict[int | None, Parked] = {}
        self.pending = 0  # accepted and not finished
        self.dropping = False  # a faucet request is running
        self.closed = False
        self.changed = threading.Condition()
        for _ in range(workers):
            # Daemon: a handler that outlives the drain limit must not block the exit.
            threading.Thread(target=self._work, daemon=True).start()

    def submit(self, update: dict):
        key = sender(update)
        with self.changed:
            # A replay can take a slot while getUpdates is in flight.
            self.changed.wait_for(lambda: self.pending < self.limit or key in self.held)
            self._wake_parked()
            if key in self.held:
                self.held[key].through = update['update_id']
                self.changed.notify_all()
                return
            if key not in self.queues:
                self.queues[key] = deque()
                self.ready.append(key)
            self.queues[key].append(update)
            self.pending += 1
            self.changed.notify_all()

    def room(self, timeout: float = 0):
        """How many more updates fit, waiting up to `timeout` for the first place."""
        with self.changed:
            self.changed.wait_for(lambda: self.pending < self.limit, timeout)
            return self.limit - self.pending

    def close(self, timeout: float = DRAIN_SECONDS):
        """Finish accepted updates. Returns how many are unfinished when time runs out."""
        with self.changed:
            self.changed.wait_for(lambda: not self.pending, timeout)
            self.closed = True
            self.changed.notify_all()
            return self.pending

    def _runnable(self):
        """Senders who can run now. Drops waiting for the wallet must not hold workers."""
        return [key for key in self.ready if not (self.dropping and is_drop(self.queues[key][0]))]

    def _wake_parked(self):
        """One early probe on evidence of a working database, then respect backoff."""
        for parked in self.held.values():
            if parked.early:
                parked.due = 0
                parked.early = False

    def _resume(self):
        """Called under changed. Load at most one head per sender, never a queued ID."""
        if self.pending >= self.limit:
            return None
        now = time.monotonic()
        timeout = None
        for key, parked in list(self.held.items()):
            if key in self.queues:
                continue
            if parked.due <= now:
                try:
                    update = parked.store.waiting_for(key, parked.through)
                except sqlite3.Error as exc:
                    print(json.dumps({'status': 'replay_error', 'error_type': type(exc).__name__}), flush=True)
                    parked.defer()
                else:
                    if update is None:
                        del self.held[key]  # Pruned or forgotten.
                        continue
                    self.queues[key] = deque([update])
                    self.ready.append(key)
                    self.pending += 1
                    if self.pending >= self.limit:
                        break
                    continue
            wait = parked.due - now
            timeout = wait if timeout is None else min(timeout, wait)
        return timeout

    def _work(self):
        while True:
            with self.changed:
                while not self.closed:
                    timeout = self._resume()
                    if self._runnable():
                        break
                    self.changed.wait(timeout)
                if self.closed:
                    return
                key = self._runnable()[0]
                self.ready.remove(key)
                update = self.queues[key].popleft()
                drop = is_drop(update)
                self.dropping = self.dropping or drop
                parked = self.held.get(key)
            failure = None
            try:
                for delay in ((None,) if parked else (0.25, 1, None)):
                    try:
                        self.handle(update)
                        break
                    except ClaimFailed as exc:
                        if delay is None:
                            failure = exc.store
                        print(json.dumps({'status': 'claim_held' if failure else 'claim_retry',
                                          'update_id': update['update_id']}), flush=True)
                        if delay is not None:
                            time.sleep(delay)
            except Exception as exc:  # noqa: BLE001 - a worker must survive anything
                # Claims and unknown reservations remain durable; never retry blind.
                # One write per line, so parallel workers cannot interleave output.
                print(json.dumps({'update_id': update.get('update_id'),
                                  'error_type': type(exc).__name__}) + '\n', end='', flush=True)
            finally:
                with self.changed:
                    self.pending -= 1
                    if drop:
                        self.dropping = False
                    if failure:
                        queue = self.queues.pop(key)
                        self.pending -= len(queue)
                        if parked:
                            parked.defer()
                        else:
                            last = queue[-1] if queue else update
                            self.held[key] = Parked(failure, last['update_id'],
                                                    time.monotonic() + RETRY_SECONDS, RETRY_SECONDS)
                    elif parked:
                        del self.queues[key]
                        if parked.delay:
                            print(json.dumps({'status': 'claim_recovered', 'update_id': update['update_id']}),
                                  flush=True)
                        if update['update_id'] >= parked.through:
                            del self.held[key]
                        else:
                            parked.due = parked.delay = 0
                    elif self.queues[key]:
                        self.ready.append(key)  # Back of the line, behind other users.
                    else:
                        del self.queues[key]
                    if not failure:
                        self._wake_parked()
                    self.changed.notify_all()


def poll(telegram, store, dispatcher: Dispatcher, stop: Stop, *, username='', allowed_chats=None):
    """Acknowledge only updates already durable in the inbox or claim ledger."""
    store.prune()
    offset = store.offset()
    after = -1
    while not stop.requested:
        room = dispatcher.room(timeout=0.2)
        if not room:
            continue
        batch = store.waiting(after, room)
        if not batch:
            break
        for update in batch:
            dispatcher.submit(update)
            after = update['update_id']

    failures = 0
    try:
        while not stop.requested:
            # A full queue stops the polling; Telegram holds the rest.
            room = dispatcher.room(timeout=0.2)
            if not room:
                continue
            try:
                updates = stop.interruptibly(telegram.call, 'getUpdates', {
                    'offset': offset, 'timeout': 25, 'limit': min(20, room),
                    'allowed_updates': ['message', 'callback_query']}, 35)
                for update in updates:
                    try:
                        saved = prepare(update, username, allowed_chats)
                    except Exception as exc:  # noqa: BLE001 - isolate all parser failures, never log input
                        saved = {'update_id': update['update_id']}
                        print(json.dumps({'status': 'prepare_error', 'update_id': saved['update_id'],
                                          'error_type': type(exc).__name__}), flush=True)
                    if store.enqueue(saved, sender(saved)):
                        dispatcher.submit(saved)
                    offset = update['update_id'] + 1
                store.prune()
                failures = 0
            except (ServiceError, sqlite3.Error) as exc:
                failures += 1
                status = 'poll_error' if isinstance(exc, ServiceError) else 'inbox_error'
                print(json.dumps({'status': status, 'attempt': failures}) + '\n', end='', flush=True)
                retry_after = exc.retry_after if isinstance(exc, ServiceError) else None
                delay = max(min(2 ** min(failures, 5), 30), min(retry_after or 0, 3600))
                stop.interruptibly(time.sleep, delay)
    except Interrupted:
        pass  # Nothing returned by an interrupted poll was accepted or acknowledged.
