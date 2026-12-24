import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class WalletTests(unittest.TestCase):
    def test_send_uses_fixed_helper_without_inheriting_global_agent_keys(self):
        from wolfie.wallet import EvalancheWallet
        response = SimpleNamespace(returncode=0, stdout='{"ok":true,"tx_hash":"0x' +
                                   'a' * 64 + '","block_number":1}')
        os.environ['AGENT_PRIVATE_KEY'] = 'must-not-be-inherited'
        self.addCleanup(os.environ.pop, 'AGENT_PRIVATE_KEY', None)
        with patch('wolfie.wallet.subprocess.run', return_value=response) as run:
            result = EvalancheWallet(ROOT, node_path='/bin/sh').send(
                '0x' + '1' * 40, '0.1', window_ends='2099-01-01T00:00:00+00:00')
        self.assertEqual(result['block_number'], 1)
        args, kwargs = run.call_args
        self.assertEqual(args[0][0], '/bin/sh')
        self.assertNotIn('AGENT_PRIVATE_KEY', kwargs['env'])
        self.assertNotIn('must-not-be-inherited', str(args[0]))
        self.assertEqual(json.loads(kwargs['input'])['window_ends'], '2099-01-01T00:00:00+00:00')

    def test_invalid_address_is_rejected_before_starting_helper(self):
        from wolfie.wallet import EvalancheWallet, WalletError
        with (patch('wolfie.wallet.subprocess.run') as run,
              self.assertRaises(WalletError) as raised):
            EvalancheWallet(ROOT, node_path='/bin/sh').send('bad', '0.1', window_ends='2099-01-01T00:00:00Z')
        self.assertEqual(raised.exception.code, 'invalid_address')
        run.assert_not_called()

    def test_unclassified_send_failure_is_uncertain(self):
        from wolfie.wallet import EvalancheWallet, WalletError
        response = SimpleNamespace(returncode=1,
                                   stdout='{"ok":false,"error":"transaction_uncertain"}')
        with (patch('wolfie.wallet.subprocess.run', return_value=response),
              self.assertRaises(WalletError) as raised):
            EvalancheWallet(ROOT, node_path='/bin/sh').send(
                '0x' + '1' * 40, '0.1', window_ends='2099-01-01T00:00:00Z')
        self.assertTrue(raised.exception.uncertain)

    def test_expired_window_is_known_not_broadcast(self):
        from wolfie.wallet import EvalancheWallet, WalletError
        response = SimpleNamespace(returncode=1, stdout='{"ok":false,"error":"window_closed"}')
        with (patch('wolfie.wallet.subprocess.run', return_value=response),
              self.assertRaises(WalletError) as raised):
            EvalancheWallet(ROOT, node_path='/bin/sh').send(
                '0x' + '1' * 40, '0.1', window_ends='2020-01-01T00:00:00Z')
        self.assertFalse(raised.exception.uncertain)

    def test_helper_environment_is_an_allowlist(self):
        from wolfie.wallet import EvalancheWallet
        secrets = ('TELEGRAM_BOT_TOKEN', 'EXPLABS_API_KEY', 'WOLFIE_LLM_API_KEY', 'AGENT_PRIVATE_KEY',
                   'AGENT_MNEMONIC', 'NODE_OPTIONS', 'SOME_UNLISTED_SECRET')
        allowed = {'HOME': '/home/w', 'USER': 'w', 'PATH': '/usr/bin',
                   'WOLFIE_WALLET_KEY_FILE': '/run/secrets/wolfie_wallet_key'}
        response = SimpleNamespace(returncode=0, stdout='{"ok":true,"address":"0x' + '1' * 40 + '"}')
        with (patch.dict(os.environ, {**allowed, **dict.fromkeys(secrets, 'sentinel')}, clear=True),
              patch('wolfie.wallet.subprocess.run', return_value=response) as run):
            EvalancheWallet(ROOT, node_path='/bin/sh').address()
        self.assertEqual(run.call_args.kwargs['env'], allowed)
        self.assertEqual(run.call_args.args[0][-1], 'address')


if __name__ == '__main__':
    unittest.main()
