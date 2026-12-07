import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.uname().sysname == "Linux", "requires GNU utilities")
class MoveCheckoutTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.old = self.root / "old"
        self.new = self.root / "git/new"
        self.compose = self.root / "stack/docker-compose.yml"
        self.updater = self.root / "bin/genealogie-update"
        fake_bin = self.root / "fake"
        for directory in (self.old / ".git", self.old / "vendor", self.new.parent,
                          self.compose.parent, self.updater.parent, fake_bin):
            directory.mkdir(parents=True)
        (self.old / "vendor/autoload.php").write_text("autoload")
        (self.old / "local-change").write_text("keep")
        self.original = f"services:\n  apache:\n    source: {self.old}\n"
        self.compose.write_text(self.original)
        self.updater.write_text(f"#!/bin/bash\ncheckout={self.old}\n")
        fake = fake_bin / "fake"
        fake.write_text("""#!/usr/bin/env python3
import os, pathlib, sys
root = pathlib.Path(os.environ["TEST_ROOT"])
name, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
if name == "id": print("0")
elif name == "hostname": print("beelink")
elif name == "findmnt": print("c0c42461-ae4c-4edb-a993-bba94a05ed6c")
elif name == "stat":
    fmt, path = args[-2:]
    if fmt == "%d": print("1")
    elif fmt == "%u": print("1000")
    elif path.endswith("old"): print("1000:755")
    elif path.endswith("genealogie-update"): print("1000:755")
    else: print("0:600")
elif name == "sha256sum":
    print("719dbe830c836034870fe93f7ffcb8cdd0648f2e527946bcb4c8e7d080ce7f54  file")
elif name == "systemctl":
    with (root / "events").open("a") as out: out.write(" ".join(args) + "\\n")
elif name == "docker":
    if args[0] == "inspect":
        if (root / "git/new").exists():
            if os.environ.get("TEST_RECREATE_OLD"):
                (root / "old").mkdir(exist_ok=True)
                (root / "old/other").write_text("do not overwrite")
            print("wrong false" if os.environ.get("TEST_BAD_MOUNT") else str(root / "git/new") + " false")
        else: print(str(root / "old") + " false")
    elif "wp" in args and os.environ.get("TEST_WP_FAIL"): sys.exit(1)
elif name == "curl": print("401", end="")
elif name == "chown": pass
else: sys.exit(1)
""")
        fake.chmod(0o755)
        for name in ("id", "hostname", "findmnt", "stat", "sha256sum", "systemctl",
                     "docker", "curl", "chown"):
            (fake_bin / name).symlink_to(fake)
        script = (ROOT / "genealogie/move-git-checkout.sh").read_text()
        for old, new in {
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin":
                f"PATH={fake_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/home/hannes/.local/share/genealogie-develop": str(self.old),
            "/home/hannes/git/genealogie-develop": str(self.new),
            "/usr/local/libexec/beelink-genealogie-stack/docker-compose.yml": str(self.compose),
            "/home/hannes/.local/bin/genealogie-update": str(self.updater),
            "/run/lock/beelink-genealogie-git-setup.lock": str(self.root / "lock"),
        }.items():
            self.assertIn(old, script)
            script = script.replace(old, new)
        self.script = self.root / "move.sh"
        self.script.write_text(script)

    def run_script(self, **env):
        return subprocess.run(["bash", str(self.script)], text=True, capture_output=True,
                              env={**os.environ, "TEST_ROOT": str(self.root), **env}, timeout=30)

    def test_move_preserves_checkout_and_updates_paths(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.old.exists())
        self.assertEqual((self.new / "local-change").read_text(), "keep")
        self.assertIn(f"source: {self.new}", self.compose.read_text())
        self.assertIn(f"checkout={self.new}", self.updater.read_text())

    def test_failed_mount_restores_service_and_checkout(self):
        result = self.run_script(TEST_BAD_MOUNT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.old / "local-change").read_text(), "keep")
        self.assertFalse(self.new.exists())
        self.assertEqual(self.compose.read_text(), self.original)
        self.assertIn(f"checkout={self.old}", self.updater.read_text())

    def test_existing_destination_is_untouched(self):
        self.new.mkdir()
        (self.new / "keep").write_text("existing")
        result = self.run_script()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.new / "keep").read_text(), "existing")
        self.assertTrue(self.old.exists())

    def test_rollback_does_not_replace_recreated_old_path(self):
        result = self.run_script(TEST_BAD_MOUNT="1", TEST_RECREATE_OLD="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.old / "other").read_text(), "do not overwrite")
        self.assertEqual((self.new / "local-change").read_text(), "keep")
        self.assertEqual((self.root / "events").read_text().splitlines()[-1],
                         "stop beelink-genealogie.service")


if __name__ == "__main__":
    unittest.main()
