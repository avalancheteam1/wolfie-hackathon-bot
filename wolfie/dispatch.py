"""Polling and workers: users run in parallel, one user's updates in arrival order."""

import json
import re
import threading
import time
from collections import deque

from .clients import ServiceError

WORKERS = 8
MAX_PENDING = 100
DRAIN_SECONDS = 90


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

    def _work(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closed or self._runnable())
                if self.closed:
                    return
                key = self._runnable()[0]
                self.ready.remove(key)
                update = self.queues[key].popleft()
                drop = is_drop(update)
                self.dropping = self.dropping or drop
            try:
                self.handle(update)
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
                    if self.queues[key]:
                        self.ready.append(key)  # Back of the line, behind other users.
                    else:
                        del self.queues[key]
                    self.changed.notify_all()


def poll(telegram, store, dispatcher: Dispatcher, stop: Stop):
    """Long-poll until stopped. Accepting an update is what acknowledges it, at the next poll."""
    # Workers claim out of order, so the stored offset is read only once, at start.
    offset = store.offset()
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
                    offset = update['update_id'] + 1
                    dispatcher.submit(update)
                failures = 0
                store.prune()
            except ServiceError as exc:
                failures += 1
                print(json.dumps({'status': 'poll_error', 'attempt': failures}) + '\n', end='', flush=True)
                delay = max(min(2 ** min(failures, 5), 30), min(exc.retry_after or 0, 3600))
                stop.interruptibly(time.sleep, delay)
    except Interrupted:
        pass  # Nothing returned by an interrupted poll was accepted or acknowledged.
