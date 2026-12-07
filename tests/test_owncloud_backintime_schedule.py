import datetime as dt
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "owncloud/schedule-backintime-beelink.py"
spec = importlib.util.spec_from_file_location("owncloud_schedule", SCRIPT)
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)


class ScheduleTest(unittest.TestCase):
    def test_genealogy_monitor_requires_snapshot_from_scheduled_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, history = root / "state", root / "history"
            legacy, isolated, stage = Path("/old/site"), Path("/new/site"), Path("/dump")
            sid = "20261207-120000-001"
            saved = {"snapshot": sid, "captured": "2026-12-07T12:00:00+01:00"}
            record = state / "genealogy-verified" / (sid + ".json")
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps(saved))
            snapshot = history / sid
            web = snapshot / "backup" / legacy.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").write_text("config")
            dump = snapshot / "backup" / stage.relative_to("/") / "wordpress_genealogie.sql.gz"
            dump.parent.mkdir(parents=True)
            dump.write_bytes(b"dump")
            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", legacy), \
                    patch.object(schedule, "GENEALOGY_ISOLATED_SITE", isolated):
                schedule.check_genealogy_monitor_snapshot(saved, "--backup-before-publish")
                with self.assertRaisesRegex(RuntimeError, "does not match the scheduled source"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup-isolated")
                new_web = snapshot / "backup" / isolated.relative_to("/") / "wordpress"
                new_web.parent.mkdir(parents=True)
                web.rename(new_web)
                for mode in ("--backup-isolated", "--backup-isolated-before-publish"):
                    schedule.check_genealogy_monitor_snapshot(saved, mode)
                with self.assertRaisesRegex(RuntimeError, "does not match the scheduled source"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup")
                (snapshot / "failed").touch()
                with self.assertRaisesRegex(RuntimeError, "missing or failed"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup-isolated")
                (snapshot / "failed").unlink()
                record.write_text("{}")
                with self.assertRaisesRegex(RuntimeError, "verification record"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup-isolated")
                record.write_text(json.dumps(saved))
                dump.unlink()
                with self.assertRaisesRegex(RuntimeError, "content missing"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup-isolated")

    def test_genealogy_monitor_refuses_malformed_ids_and_unsafe_layouts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, history = root / "state", root / "history"
            sid = "20261207-120000-001"
            saved = {"snapshot": sid}
            record = state / "genealogy-verified" / (sid + ".json")
            record.parent.mkdir(parents=True)
            record.write_text(json.dumps(saved))
            snapshot = history / sid
            snapshot.mkdir(parents=True)
            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_SITE", Path("/old/site")), \
                    patch.object(schedule, "GENEALOGY_ISOLATED_SITE", Path("/new/site")):
                for invalid in ("../other", 123, None):
                    with self.subTest(invalid=invalid):
                        with self.assertRaisesRegex(RuntimeError, "snapshot ID"):
                            schedule.check_genealogy_monitor_snapshot({"snapshot": invalid}, "--backup")
                with self.assertRaisesRegex(ValueError, "backup mode"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--invalid")
                (snapshot / "backup").symlink_to(root)
                with self.assertRaisesRegex(RuntimeError, "Symlink"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup")
                (snapshot / "backup").unlink()
                record.unlink()
                record.symlink_to(root / "absent")
                with self.assertRaisesRegex(RuntimeError, "verification record"):
                    schedule.check_genealogy_monitor_snapshot(saved, "--backup")

    def test_monitor_alerts_when_genealogy_snapshot_uses_previous_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, history, genealogy = root / "state", root / "history", root / "genealogy"
            state.mkdir()
            sid = "20261207-120000-001"
            (history / sid).mkdir(parents=True)
            saved = {"snapshot": sid, "captured": dt.datetime.now().astimezone().isoformat()}
            (state / "last-success.json").write_text(json.dumps(saved))
            (state / "genealogy-last-success.json").write_text(json.dumps(saved))
            record = state / "genealogy-verified" / (sid + ".json")
            record.parent.mkdir()
            record.write_text(json.dumps(saved))
            site = Path("/old/site")
            web = genealogy / sid / "backup" / site.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").touch()
            stage = Path("/dump")
            dump = genealogy / sid / "backup" / stage.relative_to("/") / "wordpress_genealogie.sql.gz"
            dump.parent.mkdir(parents=True)
            dump.touch()
            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_HISTORY", genealogy), \
                    patch.object(schedule, "GENEALOGY_SITE", site), \
                    patch.object(schedule, "GENEALOGY_ISOLATED_SITE", Path("/new/site")), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "mounts"), \
                    patch.object(schedule.shutil, "disk_usage",
                                 return_value=SimpleNamespace(free=schedule.RESERVE)), \
                    patch.object(schedule, "genealogy_backup_mode",
                                 return_value="--backup-isolated"), \
                    patch.object(schedule, "alert") as alert:
                with self.assertRaisesRegex(RuntimeError, "does not match the scheduled source"):
                    schedule.monitor()
                self.assertEqual(alert.call_args.args[0], "FAILED")
                self.assertIn("does not match the scheduled source", alert.call_args.args[1])
                (state / "genealogy-last-success.json").write_text('{"captured": 123}')
                with self.assertRaisesRegex(RuntimeError, "Invalid genealogy backup success record"):
                    schedule.monitor()
                self.assertEqual(alert.call_args.args[0], "FAILED")

    def test_verifies_legacy_and_isolated_snapshot_layouts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            history = root / "history"
            legacy = Path("/old/site")
            isolated = Path("/new/site")
            stage = Path("/dump")
            snapshot = history / "20261207-120000-001"
            web = snapshot / "backup" / legacy.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").write_text("config")
            saved = snapshot / "backup" / stage.relative_to("/")
            saved.mkdir(parents=True)
            dump = gzip.compress(b"database")
            (saved / "wordpress_genealogie.sql.gz").write_bytes(dump)
            (saved / "wordpress_genealogie.sql.gz.sha256").write_text(
                hashlib.sha256(dump).hexdigest())
            (saved / "captured-at").write_text("2026-12-07T12:00:00+01:00")
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", legacy), \
                    patch.object(schedule, "GENEALOGY_ISOLATED_SITE", isolated):
                old_record = schedule.verify_genealogy_snapshot(snapshot.name)
                new_web = snapshot / "backup" / isolated.relative_to("/") / "wordpress"
                new_web.parent.mkdir(parents=True)
                web.rename(new_web)
                self.assertEqual(schedule.verify_genealogy_snapshot(snapshot.name), old_record)
                with self.assertRaisesRegex(RuntimeError, "unexpected site path"):
                    schedule.verify_genealogy_snapshot(snapshot.name, current=True)
                with patch.object(schedule, "dump_hash", return_value=hashlib.sha256(dump).hexdigest()), \
                        patch.object(Path, "read_bytes", return_value=b"same"):
                    self.assertEqual(schedule.verify_genealogy_snapshot(
                        snapshot.name, current=True, current_site=isolated)["site_sha256"],
                        old_record["site_sha256"])
                web.mkdir()
                with self.assertRaisesRegex(RuntimeError, "exactly one"):
                    schedule.verify_genealogy_snapshot(snapshot.name)

    def test_genealogy_backup_is_verified_before_recording_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            state, history, stage = root / "state", root / "history", root / "stage"
            for path in (state, history, stage):
                path.mkdir()
            site = Path("/isolated/genealogie")
            sid = "20261127-230000-001"
            snapshot = history / sid
            web = snapshot / "backup" / site.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").touch()
            saved = snapshot / "backup" / stage.relative_to("/")
            saved.mkdir(parents=True)
            dump = gzip.compress(b"database")
            for dest in (stage, saved):
                (dest / "wordpress_genealogie.sql.gz").write_bytes(dump)
                (dest / "captured-at").write_text("2026-11-27T23:00:00+01:00")
            (saved / "wordpress_genealogie.sql.gz.sha256").write_text(
                hashlib.sha256(dump).hexdigest() + "  dump\n")
            (history / "last_snapshot").symlink_to(sid)
            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", site), \
                    patch.object(schedule, "BACKUP_LOCK", root / "lock"), \
                    patch.object(schedule, "run_phase") as phase:
                schedule.backup_genealogy()
                phase.assert_called_once_with("genealogie-online-auto",
                                              "backup-genealogie-beelink.sh",
                                              "--backup", 3600)
                self.assertTrue((state / "genealogy-last-success.json").is_file())
                phase.reset_mock()
                schedule.backup_genealogy("--backup-before-publish")
                phase.assert_called_once_with("genealogie-online-auto",
                                              "backup-genealogie-beelink.sh",
                                              "--backup-before-publish", 3600)
                (state / "genealogy-last-success.json").unlink()
                record_path = state / "genealogy-verified" / (sid + ".json")
                original_record = record_path.read_bytes()
                (web / "wp-config.php").write_text("unexpected modification")
                with self.assertRaisesRegex(RuntimeError, "record differs"):
                    schedule.backup_genealogy()
                self.assertEqual(record_path.read_bytes(), original_record)
                self.assertFalse((state / "genealogy-last-success.json").exists())
                (web / "wp-config.php").write_text("")
                (stage / "wordpress_genealogie.sql.gz").write_bytes(b"changed")
                with self.assertRaisesRegex(RuntimeError, "capture mismatch"):
                    schedule.backup_genealogy()
                self.assertFalse((state / "genealogy-last-success.json").exists())
                (stage / "wordpress_genealogie.sql.gz").write_bytes(dump)
                isolated = Path("/new-isolated/genealogie")
                with patch.object(schedule, "GENEALOGY_ISOLATED_SITE", isolated):
                    with self.assertRaisesRegex(RuntimeError, "unexpected site path"):
                        schedule.backup_genealogy("--backup-isolated-before-publish")
                    self.assertFalse((state / "genealogy-last-success.json").exists())
                    new_web = snapshot / "backup" / isolated.relative_to("/") / "wordpress"
                    new_web.parent.mkdir(parents=True)
                    web.rename(new_web)
                    phase.reset_mock()
                    schedule.backup_genealogy("--backup-isolated-before-publish")
                    phase.assert_called_once_with("genealogie-online-auto",
                                                  "backup-genealogie-beelink.sh",
                                                  "--backup-isolated-before-publish", 3600)
                    self.assertTrue((state / "genealogy-last-success.json").is_file())
                    last_success = (state / "genealogy-last-success.json").read_bytes()
                    with patch.object(schedule, "prune_genealogy") as prune:
                        schedule.backup_genealogy("--backup-isolated-before-publish", rehearsal=True)
                        prune.assert_not_called()
                    self.assertEqual((state / "genealogy-last-success.json").read_bytes(),
                                     last_success)

    def test_genealogy_snapshot_rejects_bad_gzip_and_symlinked_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            history = root / "history"
            stage = Path("/isolated/stage")
            site = Path("/isolated/genealogie")
            snapshot = history / "20261127-230000-001"
            web = snapshot / "backup" / site.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").touch()
            saved = snapshot / "backup" / stage.relative_to("/")
            saved.mkdir(parents=True)
            invalid = b"not-gzip"
            (saved / "wordpress_genealogie.sql.gz").write_bytes(invalid)
            (saved / "wordpress_genealogie.sql.gz.sha256").write_text(
                hashlib.sha256(invalid).hexdigest() + "  dump\n")
            (saved / "captured-at").write_text("2026-11-27T23:00:00+01:00")
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", site):
                with self.assertRaises(gzip.BadGzipFile):
                    schedule.verify_genealogy_snapshot(snapshot.name)
                (web / "wp-config.php").unlink()
                (web / "wp-config.php").symlink_to(root / "config")
                with self.assertRaisesRegex(RuntimeError, "Symlink"):
                    schedule.verify_genealogy_snapshot(snapshot.name)

    def test_genealogy_retention_verification_rejects_other_unrestorable_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            history = root / "history"
            stage = Path("/isolated/stage")
            site = Path("/isolated/genealogie")
            snapshot = history / "20261127-230000-001"
            web = snapshot / "backup" / site.relative_to("/") / "wordpress"
            (web / "wp-content/uploads").mkdir(parents=True)
            (web / "wp-config.php").touch()
            saved = snapshot / "backup" / stage.relative_to("/")
            saved.mkdir(parents=True)
            dump = gzip.compress(b"database")
            (saved / "wordpress_genealogie.sql.gz").write_bytes(dump)
            (saved / "wordpress_genealogie.sql.gz.sha256").write_text(hashlib.sha256(dump).hexdigest())
            (saved / "captured-at").write_text("2026-11-27T23:00:00+01:00")
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", site):
                schedule.verify_genealogy_snapshot(snapshot.name)
                link = web / "wp-content" / "plugin.php"
                link.symlink_to(root / "missing")
                with self.assertRaisesRegex(RuntimeError, "symlink"):
                    schedule.verify_genealogy_snapshot(snapshot.name)
                link.unlink()
                pipe = web / "wp-content" / "pipe"
                os.mkfifo(pipe)
                with self.assertRaisesRegex(RuntimeError, "Unsupported file"):
                    schedule.verify_genealogy_snapshot(snapshot.name)

    def test_genealogy_retention_preserves_unknown_and_verified_recent_snapshots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            destination = root / "destination"
            destination.mkdir(mode=0o700)
            history = destination / "backintime/beelink/root/1"
            history.mkdir(parents=True)
            records = root / "records"
            records.mkdir()
            ids = [f"202611{day:02}-230000-001" for day in range(1, 29)]
            unknown = "20200101-000000-001"
            for sid in ids + [unknown]:
                (history / sid).mkdir()
            for sid in ids:
                (records / (sid + ".json")).write_text(json.dumps({
                    "snapshot": sid, "captured": "2026-11-27T23:00:00+01:00",
                    "dump_sha256": "a" * 64, "site_sha256": "b" * 64,
                    "consistency": "online-files-and-db-may-differ"}))
            removed = []

            def remove(*args):
                sid = args[-1]
                self.assertNotEqual(sid, unknown)
                self.assertNotIn(sid, ids[-3:])
                config = Path(args[2]).read_text()
                self.assertIn(f"profile1.snapshots.path={destination}\n", config)
                self.assertIn("profile1.snapshots.include.size=2\n", config)
                self.assertIn(f"profile1.snapshots.include.1.value={schedule.GENEALOGY_ISOLATED_SITE}\n", config)
                self.assertIn(f"profile1.snapshots.include.2.value={schedule.GENEALOGY_STAGE}\n", config)
                removed.append(sid)
                (history / sid).rmdir()

            real_temp = tempfile.NamedTemporaryFile

            def temporary_config(**kwargs):
                kwargs["dir"] = root
                return real_temp(**kwargs)

            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule.TREE, "snapshot_site_path",
                                 return_value=Path("backup") /
                                 schedule.GENEALOGY_ISOLATED_SITE.relative_to("/") / "wordpress"), \
                    patch.object(schedule, "verify_genealogy_snapshot", side_effect=lambda sid:
                                 json.loads((records / (sid + ".json")).read_text())), \
                    patch.object(schedule.tempfile, "NamedTemporaryFile", side_effect=temporary_config), \
                    patch.object(schedule, "run", side_effect=remove):
                schedule.prune_genealogy(records, ids[-1], site=schedule.GENEALOGY_ISOLATED_SITE)
            self.assertTrue(removed)
            self.assertTrue((history / unknown).is_dir())
            self.assertTrue(all((history / sid).is_dir() for sid in ids[-3:]))
            self.assertTrue(all(not (records / (sid + ".json")).exists() for sid in removed))

    def test_genealogy_retention_refuses_invalid_retained_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history, records = root / "history", root / "records"
            history.mkdir()
            records.mkdir()
            ids = [f"202611{day:02}-230000-001" for day in range(1, 29)]
            for sid in ids:
                (history / sid).mkdir()
                (records / (sid + ".json")).write_text(json.dumps({
                    "snapshot": sid, "captured": "2026-11-27T23:00:00+01:00",
                    "dump_sha256": "a" * 64, "site_sha256": "b" * 64,
                    "consistency": "online-files-and-db-may-differ"}))
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule.TREE, "snapshot_site_path",
                                 return_value=Path("backup") /
                                 schedule.GENEALOGY_SITE.relative_to("/") / "wordpress"), \
                    patch.object(schedule, "verify_genealogy_snapshot", side_effect=RuntimeError("corrupt")), \
                    patch.object(schedule, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "corrupt"):
                    schedule.prune_genealogy(records, ids[-1])
                run.assert_not_called()

    def test_genealogy_retention_rechecks_saved_file_content_before_deleting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            history, records = root / "history", root / "records"
            history.mkdir()
            records.mkdir()
            site = Path("/isolated/genealogie")
            stage = Path("/isolated/stage")
            ids = ["20200101-000000-001", "20261125-230000-001",
                   "20261126-230000-001", "20261127-230000-001"]
            dump = gzip.compress(b"database")
            for sid in ids:
                snapshot = history / sid
                web = snapshot / "backup" / site.relative_to("/") / "wordpress"
                (web / "wp-content/uploads").mkdir(parents=True)
                (web / "wp-config.php").write_text("configuration")
                (web / "wp-content/uploads/image.jpg").write_bytes(b"original")
                saved = snapshot / "backup" / stage.relative_to("/")
                saved.mkdir(parents=True)
                (saved / "wordpress_genealogie.sql.gz").write_bytes(dump)
                (saved / "wordpress_genealogie.sql.gz.sha256").write_text(hashlib.sha256(dump).hexdigest())
                (saved / "captured-at").write_text("2026-11-27T23:00:00+01:00")
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "GENEALOGY_STAGE", stage), \
                    patch.object(schedule, "GENEALOGY_SITE", site), \
                    patch.object(schedule, "run") as run:
                for sid in ids:
                    (records / (sid + ".json")).write_text(
                        json.dumps(schedule.verify_genealogy_snapshot(sid)))
                image = (history / ids[-1] / "backup" / site.relative_to("/") /
                         "wordpress/wp-content/uploads/image.jpg")
                image.write_bytes(b"corrupted")
                with self.assertRaisesRegex(RuntimeError, "record differs"):
                    schedule.prune_genealogy(records, ids[-1])
                self.assertTrue((history / ids[0]).is_dir())
                run.assert_not_called()

    def test_genealogy_retention_does_not_prune_old_source_after_switch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            history = root / "history"
            records = root / "records"
            history.mkdir()
            records.mkdir()
            legacy = [f"202611{day:02}-230000-001" for day in range(1, 25)]
            current = ["20261201-230000-001", "20261202-230000-001"]
            for sid in legacy + current:
                layout = (schedule.GENEALOGY_SITE if sid in legacy
                          else schedule.GENEALOGY_ISOLATED_SITE)
                site = history / sid / "backup" / layout.relative_to("/") / "wordpress"
                site.mkdir(parents=True)
                (records / (sid + ".json")).write_text(json.dumps({
                    "snapshot": sid, "captured": "2026-11-27T23:00:00+01:00",
                    "dump_sha256": "a" * 64, "site_sha256": "b" * 64,
                    "consistency": "online-files-and-db-may-differ"}))
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "run") as run:
                schedule.prune_genealogy(records, current[-1], site=schedule.GENEALOGY_ISOLATED_SITE)
                run.assert_not_called()
                self.assertTrue(all((history / sid).is_dir() for sid in legacy + current))
                with self.assertRaisesRegex(RuntimeError, "current source"):
                    schedule.prune_genealogy(records, legacy[-1], site=schedule.GENEALOGY_ISOLATED_SITE)

    def test_genealogy_retention_prunes_only_selected_layout(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            destination = root / "destination"
            destination.mkdir(mode=0o700)
            history = destination / "backintime/beelink/root/1"
            history.mkdir(parents=True)
            records = root / "records"
            records.mkdir()
            old = ["20200102-230000-001", "20200103-230000-001"]
            current = ["20261125-100000-001", "20261124-230000-001", "20261125-230000-001",
                       "20261126-230000-001", "20261127-230000-001"]
            for sid in old + current:
                layout = schedule.GENEALOGY_SITE if sid in old else schedule.GENEALOGY_ISOLATED_SITE
                (history / sid / "backup" / layout.relative_to("/") / "wordpress").mkdir(parents=True)
                (records / (sid + ".json")).write_text(json.dumps({
                    "snapshot": sid, "captured": "2026-11-27T23:00:00+01:00",
                    "dump_sha256": "a" * 64, "site_sha256": "b" * 64,
                    "consistency": "online-files-and-db-may-differ"}))
            removed = []

            def remove(*args):
                sid = args[-1]
                removed.append(sid)
                shutil.rmtree(history / sid)

            real_temp = tempfile.NamedTemporaryFile

            def temporary_config(**kwargs):
                kwargs["dir"] = root
                return real_temp(**kwargs)

            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "verify_genealogy_snapshot", side_effect=lambda sid:
                                 json.loads((records / (sid + ".json")).read_text())), \
                    patch.object(schedule.tempfile, "NamedTemporaryFile", side_effect=temporary_config), \
                    patch.object(schedule, "run", side_effect=remove):
                schedule.prune_genealogy(records, current[-1], site=schedule.GENEALOGY_ISOLATED_SITE)
            self.assertEqual(removed, [current[0]])
            self.assertTrue(all((history / sid).is_dir() for sid in old + current[1:]))
            self.assertTrue(all((records / (sid + ".json")).exists() for sid in old))

    def test_genealogy_retention_refuses_bad_old_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            history, records = root / "history", root / "records"
            history.mkdir()
            records.mkdir()
            sid = "20261101-230000-001"
            (history / sid).mkdir()
            (records / (sid + ".json")).write_text("{}")
            with patch.object(schedule, "GENEALOGY_HISTORY", history), \
                    patch.object(schedule, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "Invalid genealogy retention"):
                    schedule.prune_genealogy(records, sid)
                run.assert_not_called()

    def test_genealogy_backup_is_explicitly_enabled(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "enabled"
            blocked = Path(temporary) / "blocked"
            with patch.object(schedule, "GENEALOGY_ENABLED", marker), \
                    patch.object(schedule, "GENEALOGY_BLOCKED_ENABLED", blocked):
                self.assertFalse(schedule.genealogy_enabled())
                marker.symlink_to("missing")
                with self.assertRaisesRegex(RuntimeError, "symlink"):
                    schedule.genealogy_enabled()

    def test_genealogy_backup_modes_reject_conflicts_and_unsafe_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker, blocked = Path(temporary) / "enabled", Path(temporary) / "blocked"
            with patch.object(schedule, "GENEALOGY_ENABLED", marker), \
                    patch.object(schedule, "GENEALOGY_BLOCKED_ENABLED", blocked):
                self.assertIsNone(schedule.genealogy_backup_mode())
                blocked.symlink_to("missing")
                with self.assertRaisesRegex(RuntimeError, "symlink"):
                    schedule.genealogy_backup_mode()
                blocked.unlink()
                with patch.object(schedule, "genealogy_marker_enabled",
                                  side_effect=lambda path: path == blocked):
                    self.assertEqual(schedule.genealogy_backup_mode(), "--backup-before-publish")
                with patch.object(schedule, "genealogy_marker_enabled", return_value=True):
                    with self.assertRaisesRegex(RuntimeError, "Conflicting"):
                        schedule.genealogy_backup_mode()

    def test_isolated_backup_modes_require_exclusive_marker(self):
        with patch.object(schedule, "genealogy_marker_enabled") as enabled:
            for marker, mode in (
                   (schedule.GENEALOGY_ISOLATED_ENABLED, "--backup-isolated"),
                   (schedule.GENEALOGY_ISOLATED_BLOCKED_ENABLED,
                    "--backup-isolated-before-publish")):
                with self.subTest(mode=mode):
                   enabled.side_effect = lambda candidate: candidate == marker
                   self.assertEqual(schedule.genealogy_backup_mode(), mode)
            enabled.side_effect = lambda candidate: candidate in (
                schedule.GENEALOGY_BLOCKED_ENABLED, schedule.GENEALOGY_ISOLATED_BLOCKED_ENABLED)
            with self.assertRaisesRegex(RuntimeError, "Conflicting"):
                schedule.genealogy_backup_mode()

    def test_dev_verification_and_retention_only_delete_managed_snapshots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            history = root / "history"
            stage = root / "stage"
            state.mkdir()
            history.mkdir()
            stage.mkdir()
            site = Path("/test/wordpress-site")
            latest = "20261127-230000-001"
            old = "20200101-000000-001"
            unknown = "20190101-000000-001"
            for sid in (latest, old, unknown):
                (history / sid).mkdir()
            (history / "last_snapshot").symlink_to(latest)
            snapshot = history / latest
            (snapshot / "config").touch()
            web = snapshot / "backup" / site.relative_to("/") / "wordpress"
            web.mkdir(parents=True)
            (web / "wp-config.php").touch()
            saved = snapshot / "backup" / stage.relative_to("/")
            saved.mkdir(parents=True)
            for dest in (stage, saved):
                (dest / "wordpress.sql.gz").write_bytes(b"database")
                (dest / "captured-at").write_text("2026-11-27T23:00:00+0100")
            (saved / "wordpress.sql.gz.sha256").write_text(
                hashlib.sha256(b"database").hexdigest() + "  dump\n")
            records = state / "dev-verified"
            records.mkdir()
            (records / (old + ".json")).touch()
            for day in range(1, 8):
                sid = f"202611{27 - day:02}-230000-001"
                (history / sid).mkdir()
                (records / (sid + ".json")).touch()
            for sid in ("20261027-230000-001", "20260927-230000-001"):
                (history / sid).mkdir()
                (records / (sid + ".json")).touch()

            def remove(*args):
                self.assertNotEqual(args[-1], latest)
                self.assertNotEqual(args[-1], unknown)
                (history / args[-1]).rmdir()

            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "DEV_HISTORY", history), \
                    patch.object(schedule, "DEV_STAGE", stage), \
                    patch.object(schedule, "DEV_SITE", site), \
                    patch.object(schedule, "BACKUP_LOCK", root / "lock"), \
                    patch.object(schedule, "run_phase"), \
                    patch.object(schedule, "run", side_effect=remove):
                schedule.backup_dev()
            self.assertTrue((records / (latest + ".json")).is_file())
            self.assertTrue((history / unknown).exists())
            self.assertFalse((history / old).exists())

    def test_cycle_promotes_only_successful_fresh_final(self):
        class Night(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 26, 23, 0).astimezone()

        baseline = "20261126-063812-580"
        preliminary = "20261126-230001-001"
        final = "20261126-230101-001"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            for name in ("verified", "preliminary"):
                (state / name).mkdir()
            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "mounts"), \
                    patch.object(schedule, "active", return_value=False), \
                    patch.object(schedule, "prune"), \
                    patch.object(schedule, "capacity", return_value=0), \
                    patch.object(schedule.dt, "datetime", Night), \
                    patch.object(schedule, "snapshots", side_effect=[
                        [baseline], [baseline], [baseline, preliminary],
                        [baseline, preliminary], [baseline, preliminary, final],
                    ]), \
                    patch.object(schedule, "run_phase") as phase, \
                    patch.object(schedule, "backup_dev") as dev, \
                    patch.object(schedule, "verify", return_value={"snapshot": final}) as verify:
                schedule.cycle()
                self.assertEqual(phase.call_count, 2)
                self.assertEqual(phase.call_args.args, (
                    "final-auto", "backintime-beelink.sh", "--scheduled", 900))
                verify.assert_called_once_with(final, current=True)
                dev.assert_called_once()
            self.assertTrue((state / "verified" / (final + ".json")).is_file())
            self.assertFalse((state / "verified" / (preliminary + ".json")).exists())

    def test_failed_online_phase_never_starts_offline(self):
        class Night(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 26, 23, 0).astimezone()

        baseline = "20261126-063812-580"
        with patch.object(schedule, "mounts"), \
                patch.object(schedule, "active", return_value=False), \
                patch.object(schedule, "prune"), \
                patch.object(schedule, "capacity", return_value=0), \
                patch.object(schedule.dt, "datetime", Night), \
                patch.object(schedule, "snapshots", return_value=[baseline]), \
                patch.object(schedule, "run_phase", side_effect=RuntimeError("online failed")) as phase:
            with self.assertRaisesRegex(RuntimeError, "online failed"):
                schedule.cycle()
            phase.assert_called_once()
            self.assertIn("online", phase.call_args.args[1])

    def test_retention_uses_union_of_daily_weekly_monthly_buckets(self):
        start = dt.datetime(2026, 6, 1, 23)
        ids = [(start + dt.timedelta(days=day)).strftime("%Y%m%d-%H%M%S-001")
               for day in range(179)]
        keep = schedule.retained(ids)
        self.assertTrue(set(ids[-7:]).issubset(keep))
        self.assertLessEqual(len(keep), 14)
        self.assertEqual({sid[:6] for sid in keep}, {"202609", "202610", "202611"})
        for sid in keep:
            day = dt.datetime.strptime(sid[:15], "%Y%m%d-%H%M%S")
            later_same_day = day.strftime("%Y%m%d") + "-235959-001"
            self.assertNotIn(sid, schedule.retained([sid, later_same_day]))

    def test_space_estimate_keeps_reserve_and_delta_headroom(self):
        with patch.object(schedule, "capture", return_value="Total transferred file size: 1,024 bytes"), \
                patch.object(schedule.shutil, "disk_usage") as usage:
            usage.return_value.free = schedule.RESERVE + 2 * 1024**3
            self.assertEqual(schedule.capacity("20261126-063812-580"), 4096)
            usage.return_value.free = schedule.RESERVE
            with self.assertRaisesRegex(RuntimeError, "Insufficient free"):
                schedule.capacity("20261126-063812-580")

    def test_unparseable_delta_is_not_treated_as_zero(self):
        with patch.object(schedule, "capture", return_value="unexpected output"):
            with self.assertRaisesRegex(RuntimeError, "Cannot parse"):
                schedule.capacity("20261126-063812-580")

    def test_restore_rehearsal_defers_all_pruning(self):
        with patch.object(schedule, "active", return_value=True), \
                patch.object(schedule, "run") as run:
            schedule.prune_locked()
            run.assert_not_called()

    def test_restore_rehearsal_refuses_cycle_before_copying(self):
        with patch.object(schedule, "mounts"), \
                patch.object(schedule, "active", return_value=True), \
                patch.object(schedule, "run_phase") as phase:
            with self.assertRaisesRegex(RuntimeError, "rehearsal"):
                schedule.cycle()
            phase.assert_not_called()

    def test_units_do_not_collide_with_legacy_offline_unit(self):
        units = schedule.units()
        self.assertNotIn("owncloud-backintime.service", units)
        self.assertIn("23:00:00", units["owncloud-backintime-cycle.timer"])
        self.assertIn("*:30:00", units["owncloud-backintime-monitor.timer"])
        self.assertTrue(all("Persistent=false" in value for name, value in units.items()
                            if name.endswith(".timer")))

    def test_pruning_preserves_pinned_and_unknown_snapshots(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state, history = root / "state", root / "history"
            for name in ("verified", "preliminary"):
                (state / name).mkdir(parents=True)
            unknown = "20200101-000000-001"
            newest = "20261126-230000-001"
            old_online = "20261125-230000-001"
            for sid in (schedule.PINNED, newest, old_online, unknown):
                (history / sid).mkdir(parents=True)
            (history / newest / "config").touch()
            for sid in (schedule.PINNED, newest):
                (state / "verified" / (sid + ".json")).write_text("{}")
            (state / "preliminary" / (old_online + ".json")).write_text("{}")

            def remove(*args):
                self.assertEqual(args[-1], old_online)
                self.assertIn("--skip-confirmation", args)
                (history / args[-1]).rmdir()

            with patch.object(schedule, "STATE", state), \
                    patch.object(schedule, "HISTORY", history), \
                    patch.object(schedule, "active", return_value=False), \
                    patch.object(schedule, "verify"), \
                    patch.object(schedule, "run", side_effect=remove):
                schedule.prune_locked()
            self.assertTrue((history / unknown).exists())
            self.assertTrue((history / schedule.PINNED).exists())


if __name__ == "__main__":
    unittest.main()
