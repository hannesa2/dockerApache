import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_dev_wordpress_backup import FAKE


SCRIPT = Path(__file__).resolve().parents[1] / "owncloud/backup-genealogie-beelink.sh"


class GenealogieBackupTest(unittest.TestCase):
    def run_script(self, failure="", uploads=True, linked_media=False,
                   linked_plugin=False, special_file=False, mode="--backup",
                   readiness_marker=False, maintenance=True, blocked_http=None,
                   isolated_marker=False):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for path in ("site/wordpress", "stage", "destination", "bin", "run",
                         "backend-vhosts", "frontend-vhosts"):
                (root / path).mkdir(parents=True)
            (root / "site/wordpress/wp-config.php").write_text("private")
            if maintenance:
                (root / "site/wordpress/.maintenance").write_text("maintenance")
            if readiness_marker:
                (root / "backend-vhosts/.genealogie-ready").touch()
            if isolated_marker:
                (root / "isolated-vhosts").mkdir()
                (root / "isolated-vhosts/.genealogie-ready").touch()
            if uploads:
                (root / "site/wordpress/wp-content/uploads").mkdir(parents=True)
            if linked_media:
                (root / "site/wordpress/wp-content/uploads/shared").symlink_to(root / "stage")
            if linked_plugin:
                (root / "site/wordpress/plugin.php").symlink_to(root / "stage")
            if special_file:
                os.mkfifo(root / "site/wordpress/pipe")
            fake = root / "bin/fake"
            fake.write_text(
                FAKE.replace("wordpress.sql.gz", "wordpress_genealogie.sql.gz").replace(
                    'elif name == "docker":\n',
                    'elif name == "docker":\n'
                    '    if "inspect" in args and any(\'eq .Destination "/var/www/html/genealogie"\' in arg for arg in args):\n'
                    '        print("/wrong" if os.environ.get("TEST_FAIL") == "mount" else str(root / "site"))\n'
                    '        sys.exit(0)\n'
                    '    if "eval" in args and os.environ.get("TEST_FAIL") == "isolation":\n'
                    '        sys.exit(1)\n'
                    '    if "mysql" in args and any("information_schema.views" in arg for arg in args):\n'
                    '        print("0\\t1\\t0\\t0\\t0" if os.environ.get("TEST_FAIL") == "objects" else "0\\t0\\t0\\t0\\t0")\n'
                    '        sys.exit(0)\n').replace(
                    '        (history / "last_snapshot").symlink_to(snap.name)',
                    '        if os.environ.get("TEST_FAIL") == "snapshot_link":\n'
                    '            (snap / "backup" / str(root / "site/wordpress/link").lstrip("/")).symlink_to("/nonexistent")\n'
                    '        (history / "last_snapshot").symlink_to(snap.name)'))
            fake.chmod(0o755)
            for command in ("id", "hostname", "findmnt", "stat", "docker",
                            "curl", "backintime", "flock"):
                (root / "bin" / command).symlink_to(fake)
            source = SCRIPT.read_text().replace(
                "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                f'export PATH="{root}/bin:$PATH"')
            for old, new in (
                ("/daten/beelink-runtime/wordpress/www/genealogie", root / "site"),
                ("/daten/beelink-runtime/wordpress/genealogie-isolated/site", root / "site"),
                ("/daten/beelink-runtime/wordpress/genealogie-isolated/vhosts", root / "isolated-vhosts"),
                ("/daten/beelink-backups/backintime-genealogie", root / "stage"),
                ("/datenBackup/genealogie-wordpress-root", root / "destination"),
                ("/run/lock/owncloud-backintime-online.lock", root / "run/lock"),
                ("/run/genealogie-wordpress-backintime.XXXXXXXX", root / "run/config.XXXXXXXX"),
                ("/daten/beelink-runtime/wordpress/vhosts", root / "backend-vhosts"),
                ("/daten/beelink-runtime/frontend/vhosts", root / "frontend-vhosts"),
            ):
                source = source.replace(old, str(new))
            auth_probe = root / "auth-probe.py"
            auth_probe.write_text(
                'import os, sys\n'
                'from pathlib import Path\n'
                '(Path(os.environ["TEST_ROOT"]) / "events").open("a").write("auth-probe\\n")\n'
                'sys.exit(1 if os.environ.get("TEST_FAIL") == "auth" else 0)\n')
            source = source.replace(
                "/usr/local/libexec/beelink-jobs/genealogie-auth-probe.py", str(auth_probe))
            source = source.replace("100 * 1024**3 + size * 3 // 2 + 1024**3",
                                    "size * 3 // 2")
            script = root / "script.sh"
            script.write_text(source)
            result = subprocess.run(
                ["bash", str(script), mode], capture_output=True, text=True,
                env={**os.environ, "TEST_ROOT": str(root), "TEST_FAIL": failure,
                     "TEST_BLOCKED": "1" if (blocked_http if blocked_http is not None
                                              else mode.endswith("before-publish")) else "0"})
            events_path = root / "events"
            return result, events_path.read_text() if events_path.exists() else ""

    def test_backs_up_genealogy_schema_and_uploads(self):
        result, events = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified online genealogy snapshot", result.stdout)
        self.assertIn("wordpress_genealogie", events)
        self.assertIn("--skip-triggers", events)
        self.assertIn("--set-gtid-purged=OFF", events)
        self.assertNotIn("DROP DATABASE", events)
        self.assertNotIn("docker stop", events)

    def test_prepublication_backup_requires_and_accepts_a_blocked_endpoint(self):
        result, events = self.run_script(mode="--backup-before-publish")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Verified online genealogy snapshot", result.stdout)
        self.assertIn("--write-out %{http_code}", events)

    def test_prepublication_backup_refuses_a_published_site_or_missing_maintenance_file(self):
        for kwargs in ({"readiness_marker": True}, {"maintenance": False},
                       {"blocked_http": False}):
            with self.subTest(kwargs=kwargs):
                result, events = self.run_script(
                    mode="--backup-before-publish", **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("mysqldump", events)

    def test_isolated_prepublication_backup_uses_only_isolated_mount(self):
        result, events = self.run_script(mode="--backup-isolated-before-publish")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("beelink-genealogie-apache-1", events)
        self.assertIn('eq .Destination "/var/www/html/genealogie"', events)
        self.assertNotIn("auth-probe", events)

    def test_isolated_prepublication_rejects_marker_and_wrong_mount(self):
        for kwargs in ({"isolated_marker": True}, {"failure": "mount"}):
            with self.subTest(kwargs=kwargs):
                result, events = self.run_script(mode="--backup-isolated-before-publish", **kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("mysqldump", events)

    def test_isolated_published_backup_requires_protected_health(self):
        result, events = self.run_script(mode="--backup-isolated")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("auth-probe", events)
        result, events = self.run_script(mode="--backup-isolated", failure="auth")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("auth-probe", events)
        self.assertNotIn("mysqldump", events)

    def test_missing_uploads_fails_before_database_dump(self):
        result, events = self.run_script(uploads=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("mysqldump", events)

    def test_linked_media_fails_before_database_dump(self):
        result, events = self.run_script(linked_media=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symlink in genealogy site", result.stderr)
        self.assertNotIn("mysqldump", events)

    def test_links_outside_uploads_and_special_files_fail_before_database_dump(self):
        for kwargs in ({"linked_plugin": True}, {"special_file": True}):
            with self.subTest(kwargs=kwargs):
                result, events = self.run_script(**kwargs)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsupported", result.stderr)
                self.assertNotIn("mysqldump", events)

    def test_invalid_engine_or_dump_never_runs_snapshot(self):
        for failure in ("isolation", "engine", "objects", "dump"):
            with self.subTest(failure=failure):
                result, events = self.run_script(failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("backintime ", events)

    def test_missing_dump_in_snapshot_is_rejected(self):
        result, _ = self.run_script("snapshot")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing required content", result.stderr)

    def test_snapshot_with_unrestorable_entry_is_not_reported_as_verified(self):
        result, events = self.run_script("snapshot_link")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symlink in snapshot", result.stderr)
        self.assertNotIn("Verified online genealogy snapshot", result.stdout)
        self.assertIn("backintime ", events)


if __name__ == "__main__":
    unittest.main()
