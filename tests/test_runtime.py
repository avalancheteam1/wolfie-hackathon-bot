import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RuntimeTests(unittest.TestCase):
    def test_minimal_group_admin_works_without_globally_disabling_privacy(self):
        from types import SimpleNamespace

        from wolfie.__main__ import check_group_access
        tg = SimpleNamespace(member=lambda chat, user: {'status': 'administrator'})
        self.assertTrue(check_group_access(tg, {'id': 8720675494, 'can_read_all_group_messages': False}, {-100}))

    def test_regular_member_starts_with_limited_privacy_status(self):
        from types import SimpleNamespace

        from wolfie.__main__ import check_group_access
        tg = SimpleNamespace(member=lambda chat, user: {'status': 'member'})
        self.assertFalse(check_group_access(tg, {'id': 8720675494}, {-100}))

    def test_missing_group_membership_blocks_startup(self):
        from types import SimpleNamespace

        from wolfie.__main__ import check_group_access
        tg = SimpleNamespace(member=lambda chat, user: {'status': 'left'})
        with self.assertRaises(ValueError):
            check_group_access(tg, {'id': 8720675494}, {-100})

    def test_doctor_reports_missing_credentials_without_exposing_values(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run([sys.executable, '-m', 'wolfie', '--home', folder, 'doctor'],
                                    cwd=ROOT, capture_output=True, text=True, check=False,
                                    env={k: v for k, v in os.environ.items()
                                         if not k.startswith(('EXPLABS_', 'TELEGRAM_', 'WOLFIE_'))})
            self.assertEqual(result.returncode, 0)
            self.assertIn('"explabs_key_present": false', result.stdout)
            self.assertIn('"telegram_token_present": false', result.stdout)

    def test_env_loader_does_not_execute_shell_and_preserves_existing_environment(self):
        from wolfie.__main__ import load_env
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env.local'
            marker = Path(folder) / 'owned'
            path.write_text(f'WOLFIE_TEST_ONLY="$(touch {marker})"\nWOLFIE_EXISTING=changed\n')
            os.environ['WOLFIE_EXISTING'] = 'original'
            self.addCleanup(os.environ.pop, 'WOLFIE_EXISTING', None)
            self.addCleanup(os.environ.pop, 'WOLFIE_TEST_ONLY', None)
            load_env(path)
            self.assertFalse(marker.exists())
            self.assertEqual(os.environ['WOLFIE_EXISTING'], 'original')

    def test_second_process_cannot_hold_poller_lock(self):
        from wolfie.__main__ import process_lock
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'poller.lock'
            with process_lock(path):
                code = ('from pathlib import Path; from wolfie.__main__ import process_lock; '
                        f'lock=process_lock(Path({str(path)!r})); lock.__enter__()')
                result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, check=False)
                self.assertNotEqual(result.returncode, 0)

    def test_invalid_id_configuration_does_not_echo_its_value(self):
        from wolfie.__main__ import ids
        os.environ['WOLFIE_TEST_IDS'] = 'not-a-number-secret'
        self.addCleanup(os.environ.pop, 'WOLFIE_TEST_IDS', None)
        with self.assertRaises(ValueError) as raised:
            ids('WOLFIE_TEST_IDS')
        self.assertNotIn('not-a-number-secret', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
