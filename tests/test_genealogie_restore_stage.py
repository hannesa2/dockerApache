import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace


SPEC = importlib.util.spec_from_file_location(
    "genealogie_restore", Path(__file__).resolve().parents[1] /
    "owncloud/prepare-genealogie-restore.py")
RESTORE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RESTORE)
CHECK_STAGED_DIRECTORY = RESTORE.check_staged_directory


class RestoreStageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.history = self.root / "history"
        self.history.mkdir()
        self.restores = self.root / "private"
        self.sid = "20261206-120000-001"
        self.snapshot = self.history / self.sid
        self.site = self.snapshot / RESTORE.SITE_PATH
        self.saved = self.snapshot / RESTORE.DUMP_PATH
        (self.site / "wp-content/uploads").mkdir(parents=True)
        (self.site / "wp-config.php").write_text("private")
        (self.site / "wp-content/uploads/photo.jpg").write_bytes(b"photo")
        self.saved.mkdir(parents=True)
        self.dump = self.saved / "wordpress_genealogie.sql.gz"
        self.dump.write_bytes(gzip.compress(b"test database"))
        (self.saved / "wordpress_genealogie.sql.gz.sha256").write_text(
            hashlib.sha256(self.dump.read_bytes()).hexdigest() + "  dump\n")
        (self.saved / "captured-at").write_text("2026-12-06T12:00:00+01:00\n")
        self.patches = (
            patch.object(RESTORE, "HISTORY", self.history),
            patch.object(RESTORE, "RESTORES", self.restores),
            patch.object(RESTORE, "RECORDS", self.root / "records"),
            patch.object(RESTORE, "prepare_directory",
                         side_effect=lambda: self.restores.mkdir(mode=0o700, exist_ok=True)),
            patch.object(RESTORE, "check_restore_directory"),
            patch.object(RESTORE, "check_staged_directory"),
        )
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_stages_independent_files_and_dump(self):
        RESTORE.stage(self.sid)
        output = self.restores / self.sid
        self.assertEqual((output / "wordpress/wp-content/uploads/photo.jpg").read_bytes(), b"photo")
        self.assertEqual((output / "wordpress_genealogie.sql.gz").read_bytes(), self.dump.read_bytes())
        self.assertEqual(json.loads((output / "restore-report.json").read_text())["status"], "staged-only")
        manifest = json.loads((output / "site-manifest.json").read_text())
        photo = next(item for item in manifest if item["path"] == "wp-content/uploads/photo.jpg")
        self.assertEqual(photo["sha256"], hashlib.sha256(b"photo").hexdigest())
        self.assertEqual(manifest, RESTORE.tree_manifest(self.site))
        (output / "wordpress/wp-content/uploads/photo.jpg").write_bytes(b"changed")
        self.assertEqual((self.site / "wp-content/uploads/photo.jpg").read_bytes(), b"photo")
        with self.assertRaises(FileExistsError):
            RESTORE.stage(self.sid)

    def test_isolated_layout_stages_and_existing_layout_remains_supported(self):
        isolated = self.snapshot / RESTORE.ISOLATED_SITE_PATH
        isolated.parent.mkdir(parents=True)
        self.site.rename(isolated)
        RESTORE.stage(self.sid)
        self.assertEqual(
            (self.restores / self.sid / "wordpress/wp-content/uploads/photo.jpg").read_bytes(),
            b"photo")
        RESTORE.verify_staged(self.sid)

    def test_rejects_ambiguous_snapshot_layouts(self):
        isolated = self.snapshot / RESTORE.ISOLATED_SITE_PATH
        isolated.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            RESTORE.verify(self.sid)

    def test_rejects_symlink_in_other_snapshot_layout(self):
        isolated = self.snapshot / RESTORE.ISOLATED_SITE_PATH
        isolated.parent.mkdir(parents=True)
        isolated.symlink_to(self.site, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "Symlink"):
            RESTORE.verify(self.sid)

    def test_rejects_missing_snapshot_layout(self):
        self.site.rename(self.site.with_name("not-wordpress"))
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            RESTORE.verify(self.sid)

    def test_rejects_bad_snapshot_and_corrupt_dump(self):
        with self.assertRaises(ValueError):
            RESTORE.verify("../other")
        self.dump.write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            RESTORE.verify(self.sid)
        self.assertFalse(self.restores.exists())

    def test_rejects_corrupt_gzip_even_if_hash_matches(self):
        self.dump.write_bytes(b"not gzip")
        (self.saved / "wordpress_genealogie.sql.gz.sha256").write_text(
            hashlib.sha256(self.dump.read_bytes()).hexdigest() + "  dump\n")
        with self.assertRaises(gzip.BadGzipFile):
            RESTORE.verify(self.sid)

    def test_rejects_escaping_snapshot_paths(self):
        (self.site / "wp-config.php").unlink()
        (self.site / "wp-config.php").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "Symlink"):
            RESTORE.verify(self.sid)

    def test_invalid_timestamp_is_rejected(self):
        (self.saved / "captured-at").write_text("2026-12-06T12:00:00")
        with self.assertRaisesRegex(RuntimeError, "timezone"):
            RESTORE.verify(self.sid)

    def test_managed_record_prevents_staging_changed_snapshot_media(self):
        records = self.root / "records"
        records.mkdir(mode=0o700)
        record = records / (self.sid + ".json")
        record.write_text(json.dumps({
            "snapshot": self.sid, "captured": "2026-12-06T12:00:00+01:00",
            "dump_sha256": hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            "site_sha256": RESTORE.TREE.tree_digest(self.site),
            "consistency": "online-files-and-db-may-differ",
        }))
        RESTORE.verify(self.sid)
        (self.site / "wp-content/uploads/photo.jpg").write_bytes(b"corrupted")
        with self.assertRaisesRegex(RuntimeError, "differs from its managed"):
            RESTORE.stage(self.sid)
        self.assertFalse(self.restores.exists())

    def test_strict_staging_requires_managed_fingerprint(self):
        with self.assertRaisesRegex(RuntimeError, "no managed site fingerprint"):
            RESTORE.stage(self.sid, require_managed=True)
        self.assertFalse(self.restores.exists())
        records = self.root / "records"
        records.mkdir(mode=0o700)
        with self.assertRaisesRegex(RuntimeError, "no managed site fingerprint"):
            RESTORE.stage(self.sid, require_managed=True)
        (records / (self.sid + ".json")).write_text(json.dumps({
            "snapshot": self.sid, "captured": "2026-12-06T12:00:00+01:00",
            "dump_sha256": hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            "site_sha256": RESTORE.TREE.tree_digest(self.site),
            "consistency": "online-files-and-db-may-differ",
        }))
        RESTORE.stage(self.sid, require_managed=True)
        RESTORE.verify_staged(self.sid, require_managed=True)
        (records / (self.sid + ".json")).unlink()
        with self.assertRaisesRegex(RuntimeError, "no managed site fingerprint"):
            RESTORE.verify_staged(self.sid, require_managed=True)

    def test_strict_staging_refuses_record_removed_during_copy(self):
        records = self.root / "records"
        records.mkdir(mode=0o700)
        record = records / (self.sid + ".json")
        record.write_text(json.dumps({
            "snapshot": self.sid, "captured": "2026-12-06T12:00:00+01:00",
            "dump_sha256": hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            "site_sha256": RESTORE.TREE.tree_digest(self.site),
            "consistency": "online-files-and-db-may-differ",
        }))
        copy = RESTORE.COPY.copy_tree
        def remove_record(source, destination, *args):
            copy(source, destination, *args)
            if source == self.site:
                record.unlink()
        with patch.object(RESTORE.COPY, "copy_tree", side_effect=remove_record):
            with self.assertRaisesRegex(RuntimeError, "no managed site fingerprint"):
                RESTORE.stage(self.sid, require_managed=True)
        self.assertFalse((self.restores / self.sid / "restore-report.json").exists())

    def test_strict_staging_rechecks_record_after_database_copy(self):
        records = self.root / "records"
        records.mkdir(mode=0o700)
        record = records / (self.sid + ".json")
        record.write_text(json.dumps({
            "snapshot": self.sid, "captured": "2026-12-06T12:00:00+01:00",
            "dump_sha256": hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            "site_sha256": RESTORE.TREE.tree_digest(self.site),
            "consistency": "online-files-and-db-may-differ",
        }))
        checksum = RESTORE.checksum
        def remove_after_dump_copy(path):
            result = checksum(path)
            if Path(path).parent == self.restores / self.sid:
                record.unlink()
            return result
        with patch.object(RESTORE, "checksum", side_effect=remove_after_dump_copy):
            with self.assertRaisesRegex(RuntimeError, "no managed site fingerprint"):
                RESTORE.stage(self.sid, require_managed=True)
        self.assertFalse((self.restores / self.sid / "restore-report.json").exists())

    def test_symlinked_or_invalid_managed_record_is_rejected(self):
        records = self.root / "records"
        records.mkdir(mode=0o700)
        record = records / (self.sid + ".json")
        record.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(RuntimeError, "record is a symlink"):
            RESTORE.verify(self.sid)
        record.unlink()
        record.write_text("invalid json")
        with self.assertRaisesRegex(RuntimeError, "Invalid genealogy verification record"):
            RESTORE.verify(self.sid)

    def test_stage_rechecks_managed_record_after_copy(self):
        records = self.root / "records"
        records.mkdir(mode=0o700)
        (records / (self.sid + ".json")).write_text(json.dumps({
            "snapshot": self.sid, "captured": "2026-12-06T12:00:00+01:00",
            "dump_sha256": hashlib.sha256(self.dump.read_bytes()).hexdigest(),
            "site_sha256": RESTORE.TREE.tree_digest(self.site),
            "consistency": "online-files-and-db-may-differ",
        }))
        real_copy = RESTORE.COPY.copy_tree

        def altered_copy(source, destination, *args):
            real_copy(source, destination, *args)
            if source == self.site:
                relative = Path("wp-content/uploads/photo.jpg")
                (source / relative).write_bytes(b"corrupted")
                (destination / relative).write_bytes(b"corrupted")

        with patch.object(RESTORE.COPY, "copy_tree", side_effect=altered_copy):
            with self.assertRaisesRegex(RuntimeError, "differs from its managed"):
                RESTORE.stage(self.sid)
        self.assertFalse((self.restores / self.sid / "restore-report.json").exists())

    def test_detects_mismatching_staged_files_before_report(self):
        real_copy = RESTORE.COPY.copy_tree

        def altered_copy(source, destination, *args):
            real_copy(source, destination, *args)
            if source == self.site:
                (destination / "wp-content/uploads/photo.jpg").write_bytes(b"changed")

        with patch.object(RESTORE.COPY, "copy_tree", side_effect=altered_copy):
            with self.assertRaisesRegex(RuntimeError, "differs from the snapshot"):
                RESTORE.stage(self.sid)
        self.assertFalse((self.restores / self.sid / "restore-report.json").exists())

    def test_tree_manifest_rejects_symlink_and_includes_empty_directories(self):
        (self.site / "empty").mkdir()
        self.assertIn({"path": "empty", "type": "directory"}, RESTORE.tree_manifest(self.site))
        (self.site / "empty/link").symlink_to("/etc/passwd")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            RESTORE.tree_manifest(self.site)

    def test_tree_manifest_rejects_missing_file_and_symlink_roots(self):
        with self.assertRaisesRegex(RuntimeError, "root is missing"):
            RESTORE.tree_manifest(self.root / "missing")
        with self.assertRaisesRegex(RuntimeError, "non-symlink directory"):
            RESTORE.tree_manifest(self.site / "wp-config.php")
        link = self.root / "link"
        link.symlink_to(self.site, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "non-symlink directory"):
            RESTORE.tree_manifest(link)

    def test_tree_manifest_rejects_directories_changed_during_hashing(self):
        original_walk = RESTORE.TREE.os.walk

        def mutate_tree(*args, **kwargs):
            for entry in original_walk(*args, **kwargs):
                yield entry
            (self.site / "late-file").write_text("changed")

        with patch.object(RESTORE.TREE.os, "walk", side_effect=mutate_tree):
            with self.assertRaisesRegex(RuntimeError, "Directory changed"):
                RESTORE.tree_manifest(self.site)

    def test_tree_manifest_rejects_previously_hashed_file_changed_during_walk(self):
        original_walk = RESTORE.TREE.os.walk
        config = self.site / "wp-config.php"

        def mutate_file(*args, **kwargs):
            for entry in original_walk(*args, **kwargs):
                yield entry
            config.write_text("changed after hashing")

        with patch.object(RESTORE.TREE.os, "walk", side_effect=mutate_file):
            with self.assertRaisesRegex(RuntimeError, "File changed while hashing"):
                RESTORE.tree_manifest(self.site)

    def test_verify_staged_detects_site_dump_and_manifest_tampering(self):
        RESTORE.stage(self.sid)
        output = self.restores / self.sid
        RESTORE.verify_staged(self.sid)
        photo = output / "wordpress/wp-content/uploads/photo.jpg"
        photo.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "site or manifest differs"):
            RESTORE.verify_staged(self.sid)
        photo.write_bytes(b"photo")
        dump = output / "wordpress_genealogie.sql.gz"
        dump.write_bytes(b"changed")
        with self.assertRaisesRegex(RuntimeError, "database dump differs"):
            RESTORE.verify_staged(self.sid)
        dump.write_bytes(self.dump.read_bytes())
        (output / "site-manifest.json").write_text("[]")
        with self.assertRaisesRegex(RuntimeError, "site or manifest differs"):
            RESTORE.verify_staged(self.sid)

    def test_verify_staged_requires_complete_report_and_safe_directory(self):
        RESTORE.stage(self.sid)
        output = self.restores / self.sid
        (output / "restore-report.json").unlink()
        with self.assertRaisesRegex(RuntimeError, "missing"):
            RESTORE.verify_staged(self.sid)

    def test_staged_directory_requires_root_ownership_and_private_permissions(self):
        directory = Mock()
        directory.is_symlink.return_value = False
        directory.is_dir.return_value = True
        directory.resolve.return_value = directory
        directory.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o700)
        CHECK_STAGED_DIRECTORY(directory)
        directory.stat.return_value = SimpleNamespace(st_uid=1, st_mode=0o700)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            CHECK_STAGED_DIRECTORY(directory)
        directory.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o755)
        with self.assertRaisesRegex(RuntimeError, "unsafe"):
            CHECK_STAGED_DIRECTORY(directory)


if __name__ == "__main__":
    unittest.main()
