import ast
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


BASE = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, BASE / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SYNC = load("genealogy_sync", "genealogie/sync-mac2016-mirror.py")
ENABLE = load("genealogy_sync_enable", "monitoring/enable-genealogie-mirror-sync.py")


class GenealogySyncTest(unittest.TestCase):
    def test_mirror_mounts_the_local_plugin_checkout_readonly(self):
        compose = (BASE / "genealogie/mac2016-compose.yml").read_text()
        self.assertIn("source: /Users/hannes/git/genealogical-tree", compose)
        self.assertIn(
            "target: /var/www/html/wordpress/wp-content/plugins/"
            "genealogical-tree-develop",
            compose,
        )
        self.assertIn("        read_only: true", compose)
        self.assertIn("          create_host_path: false", compose)

    def test_activation_preserves_other_functions_and_is_idempotent(self):
        text = (BASE / "monitoring/beelink-jobs.py").read_text()
        updated = ENABLE.migrated(text)
        self.assertEqual(ENABLE.migrated(updated), updated)
        old = {n.name: ast.dump(n) for n in ast.parse(text).body
               if isinstance(n, ast.FunctionDef)}
        new = {n.name: ast.dump(n) for n in ast.parse(updated).body
               if isinstance(n, ast.FunctionDef)}
        for name in old.keys() - {"genealogy_mirror"}:
            self.assertEqual(old[name], new[name], name)

    def test_activation_upgrades_live_job_without_replacing_other_branches(self):
        text = """def execute(job):
    if job == "apache":
        wordpress()
    elif job == "owncloud":
        other()
"""
        updated = ENABLE.migrated(text)
        self.assertIn("        wordpress()\n        genealogy_mirror()\n", updated)
        self.assertIn('    elif job == "owncloud":\n        other()', updated)
        self.assertEqual(ENABLE.migrated(updated), updated)
        with self.assertRaisesRegex(RuntimeError, "Unexpected Apache"):
            ENABLE.migrated(text.replace("wordpress()", "unknown()"))

    def test_incomplete_recovery_refuses_another_sync(self):
        with tempfile.TemporaryDirectory() as directory:
            recovery = Path(directory) / "recovery.json"
            recovery.write_text("{}")
            with patch.object(SYNC, "RECOVERY", recovery), patch.object(SYNC, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "Unfinished sync"):
                    SYNC.sync()
                run.assert_not_called()

    def test_failed_import_restores_files_and_database(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            (work / "site").mkdir()
            (work / "site/new").touch()
            (root / "site").mkdir()
            (root / "site/old").touch()
            recovery = root / "recovery.json"

            def database(command, **kwargs):
                kwargs["stdout"].write(b"rollback database")

            with patch.object(SYNC, "ROOT", root), patch.object(SYNC, "RECOVERY", recovery), \
                    patch.object(SYNC, "run"), patch.object(SYNC, "database", side_effect=database), \
                    patch.object(SYNC, "import_database", side_effect=[
                        subprocess.CalledProcessError(1, "mysql"), None]) as restore, \
                    patch.object(SYNC, "verify") as verify:
                with self.assertRaises(subprocess.CalledProcessError):
                    SYNC.apply(work)
                self.assertTrue((root / "site/old").exists())
                self.assertFalse((root / "site/new").exists())
                self.assertEqual(restore.call_args.args[0], work / "previous.sql")
                self.assertFalse(recovery.exists())
                verify.assert_called_once()

    def test_failed_rollback_retains_recovery_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            (work / "site").mkdir()
            (root / "site").mkdir()
            recovery = root / "recovery.json"

            def database(command, **kwargs):
                kwargs["stdout"].write(b"rollback database")

            with patch.object(SYNC, "ROOT", root), patch.object(SYNC, "RECOVERY", recovery), \
                    patch.object(SYNC, "run"), patch.object(SYNC, "database", side_effect=database), \
                    patch.object(SYNC, "import_database",
                                 side_effect=RuntimeError("mysql unavailable")):
                with self.assertRaisesRegex(RuntimeError, "mysql unavailable"):
                    SYNC.apply(work)
                self.assertTrue(recovery.exists())
                self.assertTrue((work / "previous.sql").is_file())

    def test_success_records_verified_online_copy_and_recreates_only_wordpress(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = root / "work"
            work.mkdir()
            (work / "site").mkdir()
            (work / "site/new").touch()
            (root / "site").mkdir()
            recovery = root / "recovery.json"

            def database(command, **kwargs):
                kwargs["stdout"].write(b"rollback database")

            with patch.object(SYNC, "ROOT", root), patch.object(SYNC, "RECOVERY", recovery), \
                    patch.object(SYNC, "run") as run, \
                    patch.object(SYNC, "database", side_effect=database), \
                    patch.object(SYNC, "import_database"), patch.object(SYNC, "wp") as wp, \
                    patch.object(SYNC, "verify") as verify:
                SYNC.apply(work)
                verify.assert_called_once()
                self.assertEqual(wp.call_count, 3)
                self.assertTrue((root / "site/new").exists())
                self.assertTrue((root / "sync-status.json").exists())
                self.assertFalse(recovery.exists())
                self.assertEqual(run.call_args.args[-2:], ("--force-recreate", "wordpress"))


if __name__ == "__main__":
    unittest.main()
