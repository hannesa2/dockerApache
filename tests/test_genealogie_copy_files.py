import importlib.util
import os
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "monitoring/genealogie-copy-files.py"
SPEC = importlib.util.spec_from_file_location("genealogie_copy_files", SCRIPT)
COPY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COPY)


class CopyFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "source"
        for name in ("wp-admin", "wp-includes", "wp-content/uploads/2026",
                     "wp-content/mu-plugins", "wp-content/plugins", "wp-content/themes"):
            (self.source / name).mkdir(parents=True)
        for name, value in {
            "wp-includes/version.php": "<?php\n", "wp-admin/index.php": "<?php\n",
            "wp-config.php": "SECRET", "index.php": "<?php\n",
            ".htaccess": "production rules", "wp-content/db.php": "DROPIN",
            "wp-content/mu-plugins/foo.php": "PLUGIN", "wp-content/uploads/2026/image.jpg": "image",
            "wp-content/uploads/.htaccess": "production rules",
            "wp-content/uploads/2026/.user.ini": "production PHP settings",
        }.items():
            (self.source / name).write_text(value)
        self.output = self.root / "output"

    def test_only_core_and_independent_uploads_are_copied(self):
        output = COPY.assemble(self.source, self.output)
        self.assertEqual((output / "wp-content/uploads/2026/image.jpg").read_text(), "image")
        self.assertNotEqual(os.stat(output / "wp-content/uploads/2026/image.jpg").st_ino,
                            os.stat(self.source / "wp-content/uploads/2026/image.jpg").st_ino)
        for name in ("wp-config.php", ".htaccess", "wp-content/db.php",
                     "wp-content/mu-plugins", "wp-content/plugins", "wp-content/themes",
                     "wp-content/uploads/.htaccess", "wp-content/uploads/2026/.user.ini"):
            self.assertFalse((output / name).exists())
        (output / "wp-content/uploads/2026/image.jpg").write_text("changed")
        self.assertEqual((self.source / "wp-content/uploads/2026/image.jpg").read_text(), "image")

    def test_symlinks_abort_without_publishing_a_copy(self):
        (self.source / "wp-content/uploads/link").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            COPY.assemble(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_existing_or_nested_output_rejected(self):
        self.output.mkdir()
        (self.output / "keep").touch()
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            COPY.assemble(self.source, self.output)
        self.assertTrue((self.output / "keep").is_file())
        with self.assertRaisesRegex(RuntimeError, "separate"):
            COPY.assemble(self.source, self.source / "nested")

    def test_core_symlink_is_rejected(self):
        (self.source / "wp-login.php").symlink_to("index.php")
        with self.assertRaisesRegex(RuntimeError, "core file"):
            COPY.assemble(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_excluded_upload_configuration_must_not_be_a_symlink(self):
        config = self.source / "wp-content/uploads/.htaccess"
        config.unlink()
        config.symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            COPY.assemble(self.source, self.output)
        self.assertFalse(self.output.exists())

    def test_source_root_symlink_is_rejected(self):
        link = self.root / "source-link"
        link.symlink_to(self.source)
        with self.assertRaisesRegex(RuntimeError, "Source must not be a symlink"):
            COPY.assemble(link, self.output)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
