import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.uname().sysname == "Linux", "requires Linux shell utilities")
class GenealogyPublicationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.root = root
        self.work = root / "work"
        self.front = root / "frontend"
        self.stage = root / "stage"
        self.bin = root / "bin"
        for directory in (self.work / "vhosts", self.work / "site/wordpress",
                          self.front, self.stage, self.bin):
            directory.mkdir(parents=True)
        for name in ("genealogie-protected-vhosts.py", "genealogie-vhosts.py",
                     "genealogie-isolated-compose.py"):
            shutil.copyfile(ROOT / "monitoring" / name, self.stage / name)
        import importlib.util
        spec = importlib.util.spec_from_file_location("test_vhost", self.stage / "genealogie-vhosts.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        protected_spec = importlib.util.spec_from_file_location(
            "test_protected_vhost", self.stage / "genealogie-protected-vhosts.py")
        protected = importlib.util.module_from_spec(protected_spec)
        protected_spec.loader.exec_module(protected)
        (self.work / "vhosts/genealogie.conf").write_text(protected.primary_backend())
        self.original = module.primary_frontend()
        self.config = self.front / "genealogie.mxtracks.info.conf"
        self.config.write_text(self.original)
        self.auth = root / "auth"
        self.auth.write_text("test-only-hash\n")
        (root / "monitor-secret-staged").write_text("test-only-secret")
        (self.work / "vhosts/.genealogie-htpasswd").write_text(self.auth.read_text())
        (self.work / "site/wordpress/.maintenance").write_text("maintenance")
        monitor = root / "monitor.py"
        monitor.write_text(
            'import os, sys\n'
            'def credentials(path=None): return ("test", "test")\n'
            'if __name__ == "__main__":\n'
            '    sys.exit(1 if os.environ.get("TEST_PROBE_FAIL") else 0)\n')
        fake = self.bin / "fake"
        fake.write_text("""#!/usr/bin/env python3
import os, pathlib, shutil, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "id": print("0")
elif name == "hostname": print("beelink")
elif name == "findmnt": print("c0c42461-ae4c-4edb-a993-bba94a05ed6c")
elif name == "stat":
    if args[-1].endswith("/auth"): print("0:600")
    else: print("0:33:640")
elif name == "curl": print("503", end="")
elif name == "docker":
    if args[0] == "inspect":
        print("healthy" if "Health" in args[2] else "true")
    elif "configtest" in args and os.environ.get("TEST_CONFIG_FAIL"):
        sys.exit(1)
elif name == "install":
    shutil.copyfile(args[-2], args[-1])
elif name in ("systemctl", "chown"): pass
else: sys.exit(1)
""")
        fake.chmod(0o755)
        for name in ("id", "hostname", "findmnt", "stat", "curl", "docker",
                     "install", "systemctl", "chown"):
            (self.bin / name).symlink_to(fake)
        source = (ROOT / "genealogie/publish-beelink.sh").read_text()
        replacements = {
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin":
                f"PATH={self.bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/daten/beelink-runtime/wordpress/genealogie-isolated": str(self.work),
            "/daten/beelink-runtime/frontend/vhosts": str(self.front),
            "/daten/beelink-runtime/wordpress/genealogie-auth-private/htpasswd": str(self.auth),
            "/daten/beelink-runtime/wordpress/genealogie-auth-private/monitor.json":
                str(root / "monitor-secret-staged"),
            "/daten/beelink-runtime/wordpress/genealogie-monitor-credentials.json":
                str(root / "monitor-secret"),
            "/usr/local/libexec/beelink-jobs/genealogie-auth-probe.py": str(monitor),
            "/run/lock/beelink-staging-control.lock": str(root / "lock"),
        }
        for old, new in replacements.items():
            self.assertIn(old, source)
            source = source.replace(old, new)
        self.script = self.stage / "publish-beelink.sh"
        self.script.write_text(source)

    def run_script(self, **env):
        return subprocess.run(["bash", str(self.script)], text=True, capture_output=True,
                              env={**os.environ, **env}, timeout=30)

    def test_success_installs_protected_route_and_enables_site(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        config = self.config.read_text()
        self.assertIn("Require valid-user", config)
        self.assertIn("http://genealogie-isolated-backend/", config)
        self.assertNotIn("beelink-wordpress-apache-1", config)
        self.assertTrue((self.front / ".genealogie-ready").exists())
        self.assertTrue((self.work / "vhosts/.genealogie-ready").exists())
        self.assertFalse((self.work / "site/wordpress/.maintenance").exists())

    def test_failed_probe_blocks_site_and_restores_configuration(self):
        result = self.run_script(TEST_PROBE_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertTrue((self.work / "site/wordpress/.maintenance").is_file())
        self.assertFalse((self.front / ".genealogie-ready").exists())
        self.assertFalse((self.work / "vhosts/.genealogie-ready").exists())
        self.assertFalse((self.front / ".genealogie-htpasswd").exists())

    def test_differing_config_is_not_overwritten(self):
        self.config.write_text("custom configuration")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.config.read_text(), "custom configuration")
        self.assertTrue((self.work / "site/wordpress/.maintenance").exists())

    def test_mismatched_backend_password_is_rejected(self):
        (self.work / "vhosts/.genealogie-htpasswd").write_text("different")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Backend credentials differ", result.stderr)
        self.assertEqual(self.config.read_text(), self.original)

    def test_unprotected_backend_is_rejected(self):
        (self.work / "vhosts/genealogie.conf").write_text("unprotected")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backend configuration differs", result.stderr)
        self.assertEqual(self.config.read_text(), self.original)
        self.assertFalse((self.front / ".genealogie-ready").exists())


if __name__ == "__main__":
    unittest.main()
