import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.uname().sysname == "Linux", "requires Linux shell utilities")
class GenealogyGitSetupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.checkout = self.root / "checkout"
        self.installed = self.root / "installed"
        self.stage = self.root / "stage"
        for directory in (self.bin, self.checkout / "vendor", self.installed, self.stage):
            directory.mkdir(parents=True)
        (self.checkout / "genealogical-tree.php").write_text("plugin")
        (self.checkout / "vendor/autoload.php").write_text("autoload")
        (self.installed / "docker-compose.yml").write_text("original")
        (self.stage / "docker-compose.yml").write_text("with-git")
        fake = self.bin / "fake"
        fake.write_text("""#!/usr/bin/env python3
import os, pathlib, shutil, sys
root = pathlib.Path(os.environ["TEST_ROOT"])
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "id": print("0")
elif name == "hostname": print("beelink")
elif name == "findmnt": print("c0c42461-ae4c-4edb-a993-bba94a05ed6c")
elif name == "stat": print("1000:755" if args[-1].endswith("checkout") else "0:600")
elif name == "sha256sum":
    print("84e1447b254f75c9e2e4c6d0245e6a128959de11c086c7bf50b30150a80a59ce  file")
elif name == "systemctl":
    with (root / "events").open("a") as out: out.write(" ".join(args) + "\\n")
elif name == "install": shutil.copyfile(args[-2], args[-1])
elif name == "docker":
    if args[0] == "inspect":
        print("wrong false" if os.environ.get("TEST_BAD_MOUNT") else str(root / "checkout") + " false")
    elif os.environ.get("TEST_WP_FAIL") and "wp" in args:
        sys.exit(1)
else: sys.exit(1)
""")
        fake.chmod(0o755)
        for name in ("id", "hostname", "findmnt", "stat", "sha256sum",
                     "systemctl", "install", "docker"):
            (self.bin / name).symlink_to(fake)
        script = (ROOT / "genealogie/enable-git-plugin.sh").read_text()
        for old, new in {
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin":
                f"PATH={self.bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/home/hannes/git/genealogie-develop": str(self.checkout),
            "/usr/local/libexec/beelink-genealogie-stack": str(self.installed),
            "/run/lock/beelink-genealogie-git-setup.lock": str(self.root / "lock"),
        }.items():
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.script = self.stage / "enable-git-plugin.sh"
        self.script.write_text(script)

    def run_script(self, **env):
        return subprocess.run(["bash", str(self.script)], text=True, capture_output=True,
                              env={**os.environ, "TEST_ROOT": str(self.root), **env}, timeout=30)

    def test_installs_readonly_git_mount(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.installed / "docker-compose.yml").read_text(), "with-git")
        self.assertEqual((self.installed / "docker-compose.before-git.yml").read_text(), "original")

    def test_mount_failure_restores_original_and_restarts(self):
        result = self.run_script(TEST_BAD_MOUNT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.installed / "docker-compose.yml").read_text(), "original")
        events = (self.root / "events").read_text()
        self.assertEqual(events.count("start beelink-genealogie.service"), 2)

    def test_wordpress_failure_restores_original(self):
        result = self.run_script(TEST_WP_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.installed / "docker-compose.yml").read_text(), "original")


if __name__ == "__main__":
    unittest.main()
