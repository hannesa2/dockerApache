import fcntl
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "genealogie/backup.sh"


@unittest.skipUnless(os.uname().sysname == "Linux", "requires GNU tar and Linux utilities")
class DedicatedBackupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.work = self.runtime / "wordpress/genealogie-isolated"
        self.database = self.runtime / "genealogie-database"
        self.plugin = self.root / "genealogie-develop"
        self.destination = self.root / "backups"
        for path in (self.database / "data", self.work / "site", self.destination,
                     self.plugin / ".git", self.root / "bin", self.root / "locks"):
            path.mkdir(parents=True, mode=0o700)
        self.database.chmod(0o700)
        self.work.chmod(0o700)
        self.destination.chmod(0o700)
        (self.database / "data/table").write_text("database")
        (self.database / "data/mysql.sock").symlink_to("/var/run/mysqld/mysqld.sock")
        (self.work / "site/upload.jpg").write_text("image")
        (self.work / "dedicated-wp-config.php").write_text("configuration")
        (self.plugin / "plugin.php").write_text("<?php\n")
        self.active = self.root / "active"
        self.active.touch()
        fake = self.root / "bin/fake"
        fake.write_text("""#!/usr/bin/env python3
import fcntl, json, os, pathlib, sys
root = pathlib.Path(os.environ["TEST_ROOT"])
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "id":
    print("0")
elif name == "hostname":
    print("beelink")
elif name == "findmnt":
    print("c0c42461-ae4c-4edb-a993-bba94a05ed6c" if "/daten" in args
          else "fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1")
elif name == "systemctl":
    with (root / "events").open("a") as out:
        out.write(" ".join(args) + "\\n")
    if args[0] == "is-active":
        if os.environ.get("TEST_SERVICE_UNKNOWN"):
            sys.exit(4)
        sys.exit(0 if (root / "active").exists() else 3)
    if args[0] == "stop":
        (root / "active").unlink(missing_ok=True)
    if args[0] == "start":
        if os.environ.get("TEST_START_FAIL"):
            sys.exit(1)
        for path in (root / "locks/backup", root / "locks/lifecycle"):
            with path.open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    sys.exit(1)
        (root / "active").touch()
elif name == "docker":
    if args[0] == "ps":
        if os.environ.get("TEST_FOREIGN"):
            print("foreign")
    elif args[0] == "inspect" and args[1] == "foreign":
        print(json.dumps([{"Source": os.environ["TEST_FOREIGN"]}]))
    elif args[0] == "inspect" and "Mounts" in args[2]:
        print(os.environ["TEST_PLUGIN_MOUNT"])
    elif args[0] == "inspect":
        print("false 0")
    else:
        sys.exit(1)
elif name == "git":
    if "rev-parse" in args and args[-2:] == ["--verify", "HEAD"]:
        print("0123456789abcdef0123456789abcdef01234567")
    else:
        sys.exit(1)
elif name == "tar":
    if os.environ.get("TEST_TAR_FAIL") and "--create" in args:
        sys.exit(1)
    os.execv("/usr/bin/tar", ["/usr/bin/tar", *args])
""")
        fake.chmod(0o755)
        for command in ("id", "hostname", "findmnt", "systemctl", "docker", "git", "tar"):
            (self.root / "bin" / command).symlink_to(fake)
        source = SCRIPT.read_text()
        replacements = {
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin":
                f"PATH={self.root}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/daten/beelink-runtime": str(self.runtime),
            "/home/hannes/git/genealogie-develop": str(self.plugin),
            "/datenBackup/genealogie-wordpress-root/dedicated": str(self.destination),
            "/run/lock/beelink-staging-control.lock": str(self.root / "locks/lifecycle"),
            "/run/lock/owncloud-backintime-online.lock": str(self.root / "locks/backup"),
            "/run/lock/beelink-genealogie-backup.lock": str(self.root / "locks/dedicated"),
            '== 0:700': f'== {os.getuid()}:700',
            "size + 101 * 1024 * 1024 * 1024": "size",
        }
        for old, new in replacements.items():
            self.assertIn(old, source)
            source = source.replace(old, new)
        self.script = self.root / "backup.sh"
        self.script.write_text(source)

    def run_backup(self, **env):
        return subprocess.run(
            ["bash", str(self.script)], text=True, capture_output=True,
            env={**os.environ, "TEST_ROOT": str(self.root),
                 "TEST_PLUGIN_MOUNT": str(self.plugin), **env}, timeout=30)

    def events(self):
        path = self.root / "events"
        return path.read_text() if path.exists() else ""

    def test_backup_contains_separate_data_and_preserves_socket_link(self):
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.active.exists())
        self.assertIn("stop beelink-genealogie.service", self.events())
        self.assertIn("start beelink-genealogie.service", self.events())
        backups = list(self.destination.iterdir())
        self.assertEqual(len(backups), 1)
        self.assertFalse(backups[0].name.startswith(".incomplete-"))
        with tarfile.open(backups[0] / "genealogie.tar.gz") as archive:
            socket = archive.getmember("genealogie-database/data/mysql.sock")
            self.assertTrue(socket.issym())
            self.assertEqual(socket.linkname, "/var/run/mysqld/mysqld.sock")
            self.assertEqual(archive.extractfile("genealogie-database/data/table").read(), b"database")
            self.assertEqual(archive.extractfile(
                "wordpress/genealogie-isolated/site/upload.jpg").read(), b"image")
            self.assertEqual(archive.extractfile(
                "wordpress/genealogie-isolated/dedicated-wp-config.php").read(), b"configuration")
            self.assertEqual(archive.extractfile(
                "genealogie-develop/plugin.php").read(), b"<?php\n")
        subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=backups[0], check=True,
                       capture_output=True)

    def test_failed_archive_restarts_service_without_publishing_backup(self):
        result = self.run_backup(TEST_TAR_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.active.exists())
        self.assertIn("start beelink-genealogie.service", self.events())
        self.assertTrue(all(path.name.startswith(".incomplete-")
                            for path in self.destination.iterdir()))

    def test_previously_stopped_service_stays_stopped(self):
        self.active.unlink()
        result = self.run_backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.active.exists())
        self.assertNotIn("start beelink-genealogie.service", self.events())

    def test_foreign_container_mount_prevents_backup_and_restarts(self):
        result = self.run_backup(TEST_FOREIGN=str(self.database))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Running container can access genealogy data", result.stderr)
        self.assertTrue(self.active.exists())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_restart_failure_is_reported(self):
        result = self.run_backup(TEST_START_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not restart", result.stderr)

    def test_unknown_service_state_is_not_treated_as_stopped(self):
        result = self.run_backup(TEST_SERVICE_UNKNOWN="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not determine", result.stderr)
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_concurrent_backup_does_not_stop_service(self):
        source = self.script.read_text().replace("flock -w 300 7", "flock -w 1 7")
        self.script.write_text(source)
        with (self.root / "locks/dedicated").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_backup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Another dedicated genealogy backup is running", result.stderr)
        self.assertTrue(self.active.exists())
        self.assertNotIn("stop beelink-genealogie.service", self.events())
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_unexpected_git_mount_is_rejected(self):
        result = self.run_backup(TEST_PLUGIN_MOUNT="/home/hannes/plugin")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match the checkout included", result.stderr)
        self.assertTrue(self.active.exists())
        self.assertNotIn("stop beelink-genealogie.service", self.events())

    def test_plugin_symlink_is_rejected_without_publishing_a_backup(self):
        (self.plugin / "linked.php").symlink_to(self.plugin / "plugin.php")
        result = self.run_backup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unsupported entry in genealogy plugin checkout", result.stderr)
        self.assertTrue(self.active.exists())
        self.assertEqual(list(self.destination.iterdir()), [])

    @unittest.skipUnless(os.environ.get("TEST_MYSQL_IMAGE"), "requires a local MySQL image")
    def test_mysql_restores_from_stopped_archive(self):
        image = os.environ["TEST_MYSQL_IMAGE"]
        names = ["genealogie-backup-test-" + self.root.name + suffix
                 for suffix in ("-source", "-restore")]
        data = self.database / "data"
        (data / "table").unlink()
        (data / "mysql.sock").unlink()

        def docker(*args, check=True):
            return subprocess.run(["docker", *args], check=check, text=True,
                                  capture_output=True, timeout=90)

        def start(name, directory):
            docker("run", "-d", "--name", name, "--network", "none",
                   "--user", f"{os.getuid()}:{os.getgid()}",
                   "--env", "MYSQL_ROOT_PASSWORD=test-only-password",
                   "--mount", f"type=bind,src={directory},dst=/var/lib/mysql",
                   image, "--socket=/var/lib/mysql/test.sock",
                   "--pid-file=/var/lib/mysql/mysql.pid")
            for _ in range(90):
                result = docker("exec", name, "mysql",
                                "--socket=/var/lib/mysql/test.sock", "-uroot",
                                "--password=test-only-password", "-e", "SELECT 1",
                                check=False)
                if result.returncode == 0:
                    return
                if docker("inspect", "-f", "{{.State.Running}}", name).stdout.strip() != "true":
                    break
                time.sleep(1)
            self.fail("MySQL did not start: " + docker("logs", name, check=False).stderr)

        def sql(name, statement):
            return docker("exec", name, "mysql", "--socket=/var/lib/mysql/test.sock",
                          "-uroot", "--password=test-only-password", "--batch",
                          "--skip-column-names", "-e", statement).stdout.strip()

        try:
            start(names[0], data)
            sql(names[0], "CREATE DATABASE genealogy_test; "
                "CREATE TABLE genealogy_test.items (value INT); "
                "INSERT INTO genealogy_test.items VALUES (42)")
            docker("stop", "--time", "60", names[0])
            self.assertEqual(docker("inspect", "-f", "{{.State.ExitCode}}", names[0]).stdout.strip(), "0")
            socket_link = data / "mysql.sock"
            if socket_link.is_symlink():
                socket_link.unlink()
            socket_link.symlink_to("/var/run/mysqld/mysqld.sock")
            result = self.run_backup()
            self.assertEqual(result.returncode, 0, result.stderr)
            backup = next(self.destination.iterdir())
            restored = self.root / "restored"
            restored.mkdir()
            subprocess.run(["tar", "--extract", "--gzip", "--file",
                            str(backup / "genealogie.tar.gz"), "--directory", str(restored)],
                           check=True, capture_output=True)
            restored_data = restored / "genealogie-database/data"
            start(names[1], restored_data)
            self.assertEqual(sql(names[1], "SELECT value FROM genealogy_test.items"), "42")
            sql(names[1], "UPDATE genealogy_test.items SET value = 99")
            self.assertEqual(sql(names[1], "SELECT value FROM genealogy_test.items"), "99")
            docker("stop", "--time", "60", names[1])
        finally:
            for name in names:
                exists = docker("container", "inspect", name, check=False)
                if exists.returncode == 0:
                    docker("rm", "-f", name)


if __name__ == "__main__":
    unittest.main()
