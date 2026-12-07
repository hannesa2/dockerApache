import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_mirror_preflight", Path(__file__).resolve().parents[1] /
    "monitoring/preflight-genealogie-mirror.py")
PREFLIGHT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREFLIGHT)


class MirrorPreflightTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.base = self.root / "apache"
        for directory in ("www", "vhosts", "certs"):
            (self.base / directory).mkdir(parents=True)
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "hostname").write_text("#!/bin/sh\necho mac2016\n")
        (bin_dir / "docker").write_text("""#!/bin/sh
case "$1" in
    inspect)
        case "$3" in
            *State.Running*) echo true ;;
            *www/html*) echo "$TEST_BASE/www" ;;
            *apache2/certs*) echo "$TEST_BASE/certs" ;;
            *sites-enabled*) echo "$TEST_BASE/vhosts" ;;
            *) exit 1 ;;
        esac ;;
    exec)
        case "$2" in
            apache-apache-1) exit 0 ;;
            apache-db-1)
                test "${FAIL_DB:-0}" != 1 || exit 1
                echo "${SCHEMA_COUNT:-0}" ;;
            *) exit 1 ;;
        esac ;;
    *) exit 1 ;;
esac
""")
        for path in bin_dir.iterdir():
            path.chmod(0o755)
        self.env = {**os.environ, "PATH": str(bin_dir) + ":/usr/bin:/bin",
                    "TEST_BASE": str(self.base)}
        self.script = PREFLIGHT.REMOTE.replace("/Users/hannes/server/apache", str(self.base))
        self.script = self.script.replace("test -x /usr/local/bin/rsync", "test -x /usr/bin/true")

    def run_remote(self):
        return subprocess.run(["bash", "-euo", "pipefail", "-c", self.script],
                              env=self.env, text=True, capture_output=True)

    def test_absent_targets_pass_without_creating_anything(self):
        before = sorted(path.relative_to(self.base) for path in self.base.rglob("*"))
        result = self.run_remote()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, sorted(path.relative_to(self.base) for path in self.base.rglob("*")))

    def test_existing_or_symlinked_target_refuses_before_database_access(self):
        for path in (self.base / "www/genealogie", self.base / "vhosts/genealogie.conf",
                     self.base / "vhosts/genealogie16.mxtracks.info.conf",
                     self.base / "certs/genealogie16.mxtracks.info-privkey.pem"):
            with self.subTest(path=path):
                path.symlink_to("/nonexistent")
                result = self.run_remote()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("already exists", result.stderr)
                path.unlink()

    def test_existing_schema_refused(self):
        self.env["SCHEMA_COUNT"] = "1"
        result = self.run_remote()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("database already exists", result.stderr)

    def test_fails_when_database_query_cannot_be_executed(self):
        self.env["FAIL_DB"] = "1"
        result = self.run_remote()
        self.assertNotEqual(result.returncode, 0)

    def test_requires_local_docker_endpoint_after_root_guard(self):
        with patch("sys.argv", ["preflight", "--check-initial"]), \
                patch.object(PREFLIGHT.JOBS, "guard") as guard, \
                patch.object(PREFLIGHT.JOBS, "remote") as remote, \
                patch.object(PREFLIGHT.subprocess, "check_output",
                             return_value="tcp://other-host:2375\n"):
            with self.assertRaisesRegex(RuntimeError, "local Docker socket"):
                PREFLIGHT.main()
            guard.assert_called_once()
            remote.assert_not_called()


if __name__ == "__main__":
    unittest.main()
