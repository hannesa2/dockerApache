import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_backup_activation",
    Path(__file__).resolve().parents[1] / "genealogie/enable-backup.py")
ACTIVATION = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ACTIVATION)


class GenealogyBackupActivationTest(unittest.TestCase):
    def test_restore_healthcheck_uses_existing_socket_only_root_account(self):
        command = ACTIVATION.RESTORE_HEALTHCHECK[1]
        self.assertIn("--protocol=socket", command)
        self.assertIn("-uroot", command)
        self.assertIn('SELECT 1', command)
        self.assertNotIn("127.0.0.1", command)

    def test_restore_config_changes_only_database_host_and_requires_safety_flags(self):
        original = ("define('DB_HOST', 'genealogie-dedicated-mysql');\n"
                    "define('DISABLE_WP_CRON', true);\n"
                    "define('WP_HTTP_BLOCK_EXTERNAL', true);\n")
        self.assertEqual(ACTIVATION.restored_config(original),
                         original.replace("genealogie-dedicated-mysql", "database"))
        for text in (original.replace("genealogie-dedicated-mysql", "other"),
                     original.replace("define('DISABLE_WP_CRON', true);", "")):
            with self.assertRaisesRegex(RuntimeError, "Unexpected archived"):
                ACTIVATION.restored_config(text)

    def test_daily_backup_does_not_catch_up_or_change_existing_job(self):
        self.assertIn("OnCalendar=*-*-* 22:30:00", ACTIVATION.TIMER)
        self.assertIn("Persistent=false", ACTIVATION.TIMER)
        self.assertIn("--run", ACTIVATION.SERVICE)
        self.assertNotIn("beelink-job-apache", ACTIVATION.SERVICE)

    def test_latest_ignores_incomplete_and_symlink_archives(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "20261209T220000Z-abcd1234"
            archive.mkdir()
            (root / ".incomplete-20261209T230000Z-abcd1234").mkdir()
            (root / "20261210T220000Z-abcd1234").symlink_to(archive)
            with patch.object(ACTIVATION, "DESTINATION", root):
                self.assertEqual(ACTIVATION.latest(), archive)


if __name__ == "__main__":
    unittest.main()
