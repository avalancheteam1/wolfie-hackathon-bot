"""Evalanche-backed Fuji wallet bridge. Secrets never enter Python or logs."""

import json
import os
import re
import shutil
import subprocess
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path

# The helper gets only these, never the bot's tokens or AI keys. HOME and USER are
# what /usr/bin/security needs to find the login Keychain.
HELPER_ENV = ('HOME', 'USER', 'LOGNAME', 'PATH', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE',
              'WOLFIE_WALLET_KEY_FILE')


def find_node(configured: str | None = None):
    return (configured or os.environ.get('WOLFIE_NODE_PATH') or shutil.which('node')
            or '/opt/homebrew/bin/node')


class WalletError(Exception):
    def __init__(self, code: str, *, uncertain: bool):
        super().__init__('Fuji wallet operation failed')
        self.code = code
        self.uncertain = uncertain


def valid_address(address: str):
    return bool(re.fullmatch(r'0x[0-9a-fA-F]{40}', address))


class EvalancheWallet:
    """Runs the small Node bridge that owns the signer: macOS Keychain or a key file."""

    def __init__(self, home: Path, node_path: str | None = None):
        self.home = home.resolve()
        self.node = find_node(node_path)
        self.helper = self.home / 'scripts/evalanche-wallet.mjs'
        # One signer means one nonce sequence: sends take turns.
        self.sending = threading.Lock()

    def _call(self, action: str, payload=None, timeout=75):
        if not Path(self.node).is_file() or not self.helper.is_file():
            raise WalletError('wallet_unavailable', uncertain=False)
        env = {name: os.environ[name] for name in HELPER_ENV if name in os.environ}
        try:
            result = subprocess.run(
                [self.node, str(self.helper), action], cwd=self.home,
                input=json.dumps(payload or {}), capture_output=True, text=True,
                timeout=timeout, check=False, env=env, process_group=0,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise WalletError('wallet_unavailable', uncertain=action == 'send') from None
        raw = result.stdout
        if len(raw.encode()) > 8192:
            raise WalletError('invalid_response', uncertain=action == 'send')
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            raise WalletError('invalid_response', uncertain=action == 'send') from None
        if result.returncode or data.get('ok') is not True:
            code = data.get('error') if isinstance(data.get('error'), str) else 'wallet_failure'
            safe_failures = {'invalid_address', 'invalid_amount', 'insufficient_funds',
                             'wallet_unavailable', 'wrong_network', 'window_closed'}
            raise WalletError(code, uncertain=action == 'send' and code not in safe_failures)
        return data

    def init(self):
        return self._call('init', timeout=30)

    def address(self):
        """Offline signer check: no RPC call."""
        return self._call('address', timeout=30)

    def info(self):
        return self._call('info', timeout=30)

    def send(self, address: str, amount_avax: str, *, window_ends: str):
        if not valid_address(address):
            raise WalletError('invalid_address', uncertain=False)
        try:
            amount = Decimal(amount_avax)
        except InvalidOperation:
            raise WalletError('invalid_amount', uncertain=False) from None
        if not amount.is_finite() or amount <= 0 or amount > Decimal('0.1'):
            raise WalletError('invalid_amount', uncertain=False)
        # The helper checks window_ends when it starts, so after any wait here.
        with self.sending:
            return self._call('send', {'address': address, 'amount_avax': str(amount),
                                       'window_ends': window_ends})
