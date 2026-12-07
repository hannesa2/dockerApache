import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogy_link_installer", Path(__file__).resolve().parents[1]
    / "monitoring/install-genealogie-admin-link.py")
INSTALL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALL)


class AdminLinkInstallTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.parent = Path(self.temporary.name).resolve() / "wp-content"
        self.parent.mkdir(mode=0o750)
        self.mu = self.parent / "mu-plugins"
        self.target = self.mu / "genealogie-admin-link.php"
        for name, value in (("MU", self.mu), ("TARGET", self.target),
                            ("WEB_UID", os.getuid()), ("WEB_GID", os.getgid()),
                            ("ADMIN_OWNER", os.getuid())):
            p = patch.object(INSTALL, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_create_and_verify_idempotently(self):
        with patch.object(INSTALL, "verify_installed") as verify:
            INSTALL.install_file(b"plugin")
            self.assertEqual(self.target.read_bytes(), b"plugin")
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o644)
            INSTALL.install_file(b"plugin")
            self.assertEqual(verify.call_count, 2)

    def test_failed_verification_removes_only_new_file(self):
        self.mu.mkdir(mode=0o750)
        other = self.mu / "existing.php"
        other.write_text("unchanged")
        with patch.object(INSTALL, "verify_installed", side_effect=RuntimeError("verification failed")):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                INSTALL.install_file(b"plugin")
        self.assertEqual(list(self.mu.iterdir()), [other])

    def test_failed_verification_removes_new_empty_directory(self):
        with patch.object(INSTALL, "verify_installed", side_effect=RuntimeError("verification failed")):
            with self.assertRaisesRegex(RuntimeError, "verification failed"):
                INSTALL.install_file(b"plugin")
        self.assertFalse(self.mu.exists())

    def test_refuses_unrecognized_or_symlinked_existing_file(self):
        self.mu.mkdir(mode=0o750)
        self.target.write_bytes(b"other")
        with self.assertRaisesRegex(RuntimeError, "differs"):
            INSTALL.install_file(b"plugin")
        self.assertEqual(self.target.read_bytes(), b"other")
        self.target.unlink()
        other = self.mu / "other.php"
        other.write_bytes(b"plugin")
        self.target.symlink_to(other)
        with self.assertRaisesRegex(RuntimeError, "differs"):
            INSTALL.install_file(b"plugin")
        self.assertTrue(self.target.is_symlink())

    def test_refuses_group_writable_must_use_directory(self):
        self.mu.mkdir(mode=0o777)
        self.mu.chmod(0o770)
        with self.assertRaisesRegex(RuntimeError, "permissions"):
            INSTALL.install_file(b"plugin")
        self.assertFalse(self.target.exists())

    def test_refuses_insecure_existing_file(self):
        self.mu.mkdir(mode=0o750)
        self.target.write_bytes(b"plugin")
        self.target.chmod(0o666)
        with self.assertRaisesRegex(RuntimeError, "protected"):
            INSTALL.install_file(b"plugin")
        self.assertTrue(self.target.exists())

    def test_rolls_back_in_original_directory_if_directory_is_replaced(self):
        self.mu.mkdir(mode=0o750)
        moved = self.parent / "moved"

        def replace_directory():
            self.mu.rename(moved)
            self.mu.mkdir(mode=0o750)

        with patch.object(INSTALL, "verify_installed", side_effect=replace_directory):
            with self.assertRaisesRegex(RuntimeError, "directory changed"):
                INSTALL.install_file(b"plugin")
        self.assertEqual(list(moved.iterdir()), [])
        self.assertEqual(list(self.mu.iterdir()), [])

    def test_isolated_prerequisites_use_protected_probe_and_separate_container(self):
        root = Path(self.temporary.name).resolve()
        www = root / "www"
        site = www / "dev.mxtracks/wordpress"
        (site / "wp-content").mkdir(parents=True)
        vhosts = root / "vhosts"
        vhosts.mkdir()
        marker = vhosts / ".genealogie-admin-link-ready"
        isolated = root / "isolated/site"
        isolated_ready = root / "isolated/vhosts/.genealogie-ready"
        frontend = root / "frontend/.genealogie-ready"
        shared = vhosts / ".genealogie-ready"

        def capture(*args):
            if args[:3] == ("docker", "context", "inspect"):
                return "unix:///var/run/docker.sock"
            template = args[3]
            container = args[4]
            if template == "{{.State.Running}}":
                return "true"
            if container == INSTALL.WEB:
                return str(www if '"/var/www/html"' in template else vhosts)
            return str(isolated if '"/var/www/html/genealogie"' in template
                       else isolated_ready.parent)

        with patch.object(INSTALL, "WWW", www), patch.object(INSTALL, "SITE", site), \
                patch.object(INSTALL, "MARKER", marker), patch.object(INSTALL, "SHARED_READY", shared), \
                patch.object(INSTALL, "ISOLATED_SITE", isolated), \
                patch.object(INSTALL, "ISOLATED_READY", isolated_ready), \
                patch.object(INSTALL, "FRONTEND_READY", frontend), \
                patch.object(INSTALL.JOBS, "guard"), \
                patch.object(INSTALL, "capture", side_effect=capture), \
                patch.object(INSTALL, "check_ready") as ready, \
                patch.object(INSTALL, "run") as run, \
                patch.dict(os.environ, {"DOCKER_HOST": "unix:///var/run/docker.sock"}):
            INSTALL.check_prerequisites()
            self.assertEqual([call.args[0] for call in ready.call_args_list],
                             [marker, isolated_ready, frontend])
            self.assertTrue(any(call.args[:2] == ("python3", "/usr/local/libexec/"
                                                  "beelink-jobs/genealogie-auth-probe.py")
                                for call in run.call_args_list))
            self.assertTrue(any(INSTALL.ISOLATED_WEB in call.args and "wp" in call.args
                                for call in run.call_args_list))
            shared.touch()
            with self.assertRaisesRegex(RuntimeError, "must remain absent"):
                INSTALL.check_prerequisites()

    def test_rejects_unsafe_link_readiness_marker(self):
        marker = self.parent / "marker"
        with patch.object(INSTALL, "ADMIN_OWNER", os.getuid()):
            marker.touch()
            marker.chmod(0o600)
            INSTALL.check_ready(marker)
            marker.chmod(0o666)
            with self.assertRaisesRegex(RuntimeError, "root-owned"):
                INSTALL.check_ready(marker)
            marker.unlink()
            marker.symlink_to(self.parent / "missing")
            with self.assertRaisesRegex(RuntimeError, "missing or unsafe"):
                INSTALL.check_ready(marker)


if __name__ == "__main__":
    unittest.main()
