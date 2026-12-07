import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile


SPEC = importlib.util.spec_from_file_location(
    "prepare_genealogie_seed",
    Path(__file__).resolve().parents[1] / "monitoring/prepare-genealogie-seed.py",
)
SEED = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SEED)


class PrepareSeedTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.source = self.root / "source"
        self.stage = self.root / "staging"
        self.release = self.root / "release"
        for directory in ("wp-admin", "wp-includes", "wp-content/uploads",
                          "wp-content/themes/twentytwentyfive"):
            (self.source / directory).mkdir(parents=True)
        (self.source / "wp-includes/version.php").write_text("<?php\n")
        (self.source / "wp-admin/index.php").write_text("<?php\n")
        (self.source / "wp-content/uploads/image.jpg").write_bytes(b"image")
        (self.source / "wp-content/themes/twentytwentyfive/style.css").write_text("theme")
        (self.source / "wp-config.php").write_text("production config")
        (self.release / "plugin/vendor").mkdir(parents=True)
        (self.release / "plugin/genealogical-tree.php").write_text("<?php\n")
        (self.release / "plugin/vendor/autoload.php").write_text("<?php\n")
        self.commit = "a" * 40
        record = SEED.BUILD.manifest(self.release / "plugin", self.commit)
        (self.release / "manifest.json").write_text(json.dumps(record))

    def test_release_tampering_is_rejected(self):
        self.assertEqual(SEED.verify_release(self.release)[1], self.commit)
        (self.release / "plugin/genealogical-tree.php").write_text("altered")
        with self.assertRaisesRegex(RuntimeError, "differs"):
            SEED.verify_release(self.release)

    def test_core_checksum_verification_rejects_modified_missing_and_extra_files(self):
        site = self.root / "core"
        (site / "wp-includes").mkdir(parents=True)
        (site / "wp-admin").mkdir()
        (site / "wp-includes/version.php").write_text("<?php\n$wp_version = '7.1.5';\n")
        (site / "wp-admin/index.php").write_text("admin")
        (site / "index.php").write_text("index")
        names = ("wp-includes/version.php", "wp-admin/index.php", "index.php")
        checksums = {name: hashlib.md5((site / name).read_bytes()).hexdigest() for name in names}
        with patch.object(SEED, "capture", return_value=json.dumps({"checksums": checksums})) as capture:
            self.assertEqual(SEED.verify_core(site), "7.1.5")
            self.assertIn("version=7.1.5&locale=en_US", capture.call_args.args[-1])
            (site / "index.php").write_text("tampered")
            with self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
                SEED.verify_core(site)
            (site / "index.php").write_text("index")
            (site / "wp-admin/extra.php").write_text("extra")
            with self.assertRaisesRegex(RuntimeError, "extra="):
                SEED.verify_core(site)
            (site / "wp-admin/extra.php").unlink()
            (site / "index.php").unlink()
            with self.assertRaisesRegex(RuntimeError, "missing="):
                SEED.verify_core(site)

    def test_unverified_core_stops_before_database_creation(self):
        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "SOURCE", self.source), patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "mysql", return_value="0\t0") as mysql, \
                patch.object(SEED, "verify_core", side_effect=RuntimeError("bad core")):
            with self.assertRaisesRegex(RuntimeError, "bad core"):
                SEED.prepare(self.release)
            mysql.assert_called_once()
            self.assertFalse((self.stage / "seed-report.json").exists())

    def test_theme_matches_official_archive_and_rejects_changes(self):
        theme = self.source / "wp-content/themes/twentytwentyfive"
        (theme / "style.css").write_text("/*\nVersion: 1.4\n*/\n")
        (theme / "functions.php").write_text("<?php\n")
        archive = self.root / "theme.zip"

        def download(*args):
            with zipfile.ZipFile(archive, "w") as out:
                for name in ("style.css", "functions.php"):
                    out.writestr("twentytwentyfive/" + name, (theme / name).read_bytes())

        with patch.object(SEED, "run", side_effect=download):
            version, digest = SEED.verify_theme(theme, archive)
        self.assertEqual(version, "1.4")
        self.assertEqual(digest, hashlib.sha256(archive.read_bytes()).hexdigest())
        (theme / "functions.php").write_text("tampered")
        with patch.object(SEED, "run"), self.assertRaisesRegex(RuntimeError, "checksum mismatch"):
            SEED.verify_theme(theme, archive)
        (theme / "extra.php").write_text("extra")
        with patch.object(SEED, "run"), self.assertRaisesRegex(RuntimeError, "extra="):
            SEED.verify_theme(theme, archive)

    def test_theme_archive_traversal_is_rejected(self):
        theme = self.source / "wp-content/themes/twentytwentyfive"
        (theme / "style.css").write_text("Version: 1.4\n")
        archive = self.root / "theme.zip"
        with zipfile.ZipFile(archive, "w") as out:
            out.writestr("twentytwentyfive/../outside", "bad")
        with patch.object(SEED, "run"), self.assertRaisesRegex(RuntimeError, "Unsupported theme"):
            SEED.verify_theme(theme, archive)

    def test_unverified_theme_stops_before_database_creation(self):
        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "SOURCE", self.source), patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "mysql", return_value="0\t0") as mysql, \
                patch.object(SEED, "verify_core", return_value="7.1.5"), \
                patch.object(SEED, "verify_theme", side_effect=RuntimeError("bad theme")):
            with self.assertRaisesRegex(RuntimeError, "bad theme"):
                SEED.prepare(self.release)
            mysql.assert_called_once()
            self.assertFalse((self.stage / "seed-report.json").exists())

    def test_special_objects_fail_closed_for_both_schemas(self):
        with patch.object(SEED, "mysql", return_value="0\t1\t0\t0\t0"):
            for schema in ("wordpress", "wordpress_genealogie"):
                with self.subTest(schema=schema), self.assertRaisesRegex(RuntimeError, schema):
                    SEED.check_special_objects(schema)
        with self.assertRaises(ValueError):
            SEED.check_special_objects("other")

    def test_url_rewrite_requires_prefixed_tables_with_primary_keys(self):
        with patch.object(SEED, "mysql", return_value="1") as mysql:
            for schema in ("wordpress", "wordpress_genealogie"):
                with self.subTest(schema=schema), self.assertRaisesRegex(RuntimeError, "primary key"):
                    SEED.check_rewrite_tables(schema, "wp_")
            self.assertIn("LEFT(t.table_name, 3)", mysql.call_args.args[0])
            self.assertIn("PRIMARY KEY", mysql.call_args.args[0])
        for schema, prefix in (("other", "wp_"), ("wordpress", "wp_'")):
            with self.assertRaises(ValueError):
                SEED.check_rewrite_tables(schema, prefix)

    def test_seed_remains_private_and_creates_only_new_schema(self):
        commands = []
        queries = []

        def mysql(sql):
            queries.append(sql)
            return "0\t0" if sql.startswith("SELECT") else ""

        def run(*command, **kwargs):
            commands.append(command)
            if "mysqldump" in command:
                kwargs["stdout"].write(b"-- test dump\n")

        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "SOURCE", self.source), patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "mysql", side_effect=mysql), patch.object(SEED, "run", side_effect=run), \
                patch.object(SEED, "verify_core", return_value="7.1.5"), \
                patch.object(SEED, "verify_theme", return_value=("1.4", "a" * 64)), \
                patch.object(SEED, "secure_tree"), patch.object(SEED, "check_special_objects") as special, \
                patch.object(SEED, "check_database_grants") as grants, \
                patch.object(SEED, "check_rewrite_tables") as rewrite_tables, \
                patch.object(SEED, "sanitize_database") as sanitize, \
                patch.object(SEED, "activate_plugin") as activate, \
                patch.object(SEED, "import_database") as imported, \
                patch.object(SEED.os, "chown"), \
                patch.object(SEED.SQL, "new_credentials", return_value=("genealogy_12345678", "a" * 64)):
            SEED.prepare(self.release)
        site = self.stage / "site/wordpress"
        self.assertEqual((self.source / "wp-config.php").read_text(), "production config")
        self.assertEqual((site / "wp-content/uploads/image.jpg").read_bytes(), b"image")
        self.assertTrue((site / ".maintenance").exists())
        self.assertTrue((site / "wp-content/mu-plugins/genealogie-safety.php").exists())
        self.assertIn("define('DB_NAME', 'wordpress_genealogie')", (site / "wp-config.php").read_text())
        self.assertIn("CREATE DATABASE `wordpress_genealogie`", queries[1])
        self.assertNotIn("DROP", queries[1])
        self.assertIn("--skip-triggers", commands[0])
        self.assertIn("--set-gtid-purged=OFF", commands[0])
        self.assertIn("--skip-add-locks", commands[0])
        imported.assert_called_once_with(self.stage / "wordpress-source.sql",
                                         "genealogy_12345678", "a" * 64)
        special.assert_called_once_with("wordpress_genealogie")
        grants.assert_called_once_with("genealogy_12345678")
        rewrite_tables.assert_called_once_with("wordpress_genealogie", "wp_")
        sanitize.assert_called_once_with(site, "wp_")
        activate.assert_called_once_with(site)
        self.assertFalse(json.loads((self.stage / "seed-report.json").read_text())["public_rollout_ready"])

    def private_seed(self):
        site = self.stage / "site/wordpress"
        (site / "wp-content/uploads").mkdir(parents=True)
        (site / "wp-config.php").write_text("private configuration")
        report = {
            "status": "private-seed-only", "database": "wordpress_genealogie",
            "database_user": "genealogy_12345678", "table_prefix": "wp_",
            "site": str(site), "site_sha256": SEED.TREE.tree_digest(site),
            "plugin_activation": "verified in private WordPress CLI",
            "public_rollout_ready": False,
        }
        (self.stage / "seed-report.json").write_text(json.dumps(report))
        return site

    def test_private_seed_recheck_does_not_change_live_site_or_database(self):
        site = self.private_seed()
        with patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "guard") as guard, \
                patch.object(SEED, "check_special_objects") as special, \
                patch.object(SEED, "check_database_grants") as grants, \
                patch.object(SEED, "check_rewrite_tables") as tables, \
                patch.object(SEED, "check_tree_permissions") as permissions, \
                patch.object(SEED, "wp_command", return_value=["wp"]) as wp, \
                patch.object(SEED, "run") as run:
            SEED.verify_private_seed()
            guard.assert_called_once_with(verify_existing=True, allow_existing_target=False)
            special.assert_called_once_with("wordpress_genealogie")
            grants.assert_called_once_with("genealogy_12345678")
            tables.assert_called_once_with("wordpress_genealogie", "wp_")
            self.assertEqual(permissions.call_count, 2)
            wp.assert_any_call(site, skip_plugins=False)
            self.assertEqual(run.call_count, 5)
            self.assertIn("is-active", run.call_args_list[1].args)
            self.assertNotIn("search-replace", repr(run.call_args_list))

    def test_seed_grant_check_uses_raw_mysql_output_and_rejects_extra_privileges(self):
        user = "genealogy_12345678"
        account = f"`{user}`@`%`"
        grants = (f"GRANT USAGE ON *.* TO {account}\n"
                  f"GRANT ALL PRIVILEGES ON `wordpress\\_genealogie`.* TO {account}")
        with patch.object(SEED, "capture", return_value=grants) as capture:
            SEED.check_database_grants(user)
            self.assertIn("--raw", capture.call_args.args)
            self.assertIn(f"SHOW GRANTS FOR '{user}'@'%'", capture.call_args.kwargs["input"])
            capture.return_value += f"\nGRANT SELECT ON `wordpress`.* TO {account}"
            with self.assertRaisesRegex(RuntimeError, "unexpected grants"):
                SEED.check_database_grants(user)

    def test_private_seed_recheck_rejects_file_and_report_tampering(self):
        site = self.private_seed()
        with patch.object(SEED, "STAGE", self.stage), patch.object(SEED, "guard"), \
                patch.object(SEED, "run") as run:
            (site / "wp-config.php").write_text("changed")
            with self.assertRaisesRegex(RuntimeError, "files differ"):
                SEED.verify_private_seed()
            run.assert_not_called()
            report_file = self.stage / "seed-report.json"
            report = json.loads(report_file.read_text())
            report["database_user"] = "root"
            report_file.write_text(json.dumps(report))
            with self.assertRaisesRegex(RuntimeError, "Unexpected private seed report"):
                SEED.verify_private_seed()
            report_file.unlink()
            report_file.symlink_to(self.root / "missing")
            with self.assertRaisesRegex(RuntimeError, "no completed report"):
                SEED.verify_private_seed()

    def test_private_seed_recheck_detects_file_changes_during_wordpress_checks(self):
        site = self.private_seed()

        def mutate(*args):
            (site / "wp-config.php").write_text("changed")

        with patch.object(SEED, "STAGE", self.stage), patch.object(SEED, "guard"), \
                patch.object(SEED, "check_special_objects"), \
                patch.object(SEED, "check_database_grants"), \
                patch.object(SEED, "check_rewrite_tables"), \
                patch.object(SEED, "check_tree_permissions"), \
                patch.object(SEED, "wp_command", return_value=["wp"]), \
                patch.object(SEED, "run", side_effect=mutate):
            with self.assertRaisesRegex(RuntimeError, "changed during verification"):
                SEED.verify_private_seed()

    def test_seed_permissions_reject_writable_or_symlinked_entries(self):
        site = self.private_seed()
        uploads = site / "wp-content/uploads"
        for root, dirs, files in os.walk(site):
            os.chmod(root, 0o750)
            for name in files:
                os.chmod(Path(root) / name, 0o640)
        check = lambda: SEED.check_tree_permissions(
            site, uploads, system_owner=os.getuid(), web_owner=os.getuid(), group=os.getgid())
        check()
        (site / "wp-config.php").chmod(0o660)
        with self.assertRaisesRegex(RuntimeError, "file permissions"):
            check()
        (site / "wp-config.php").chmod(0o640)
        (uploads / "link").symlink_to(self.root)
        with self.assertRaisesRegex(RuntimeError, "entry"):
            check()

    def test_existing_database_stops_before_file_copy(self):
        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "STAGE", self.stage), patch.object(SEED, "mysql", return_value="1\t0"):
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                SEED.prepare(self.release)
        self.assertFalse(self.stage.exists())

    def test_dump_failure_keeps_private_stage_and_does_not_create_database(self):
        def fail(*args, **kwargs):
            raise RuntimeError("dump failed")

        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "SOURCE", self.source), patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "mysql", return_value="0\t0") as mysql, \
                patch.object(SEED, "verify_core", return_value="7.1.5"), \
                patch.object(SEED, "verify_theme", return_value=("1.4", "a" * 64)), \
                patch.object(SEED, "run", side_effect=fail), patch.object(SEED, "secure_tree"):
            with self.assertRaisesRegex(RuntimeError, "dump failed"):
                SEED.prepare(self.release)
            self.assertEqual(mysql.call_count, 1)
        self.assertTrue(self.stage.is_dir())
        self.assertFalse((self.stage / "seed-report.json").exists())

    def test_domain_audit_failure_never_activates_plugin(self):
        def mysql(sql):
            return "0\t0" if sql.startswith("SELECT") else ""

        def run(*command, **kwargs):
            if "mysqldump" in command:
                kwargs["stdout"].write(b"-- test dump\n")

        with patch.object(SEED, "guard"), patch.object(SEED, "source_prefix", return_value="wp_"), \
                patch.object(SEED, "SOURCE", self.source), patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "mysql", side_effect=mysql), patch.object(SEED, "run", side_effect=run), \
                patch.object(SEED, "verify_core", return_value="7.1.5"), \
                patch.object(SEED, "verify_theme", return_value=("1.4", "a" * 64)), \
                patch.object(SEED, "secure_tree"), patch.object(SEED, "check_special_objects"), \
                patch.object(SEED, "check_database_grants"), \
                patch.object(SEED, "check_rewrite_tables"), patch.object(SEED, "import_database"), \
                patch.object(SEED, "sanitize_database", side_effect=RuntimeError("source domain remains")), \
                patch.object(SEED, "activate_plugin") as activate:
            with self.assertRaisesRegex(RuntimeError, "source domain remains"):
                SEED.prepare(self.release)
            activate.assert_not_called()
            self.assertFalse((self.stage / "seed-report.json").exists())

    def test_sanitization_uses_isolated_container_and_development_url(self):
        image = "sha256:" + "a" * 64
        with patch.object(SEED, "capture", return_value=image), \
                patch.object(SEED, "run") as run:
            SEED.sanitize_database(self.root / "site", "wp_")
        self.assertEqual(run.call_count, 5)
        for call in run.call_args_list:
            self.assertIn("beelink-databases_isolated", call.args)
            self.assertIn("--skip-plugins", call.args)
            self.assertIn("--skip-themes", call.args)
            self.assertIn(image, call.args)
        self.assertIn("http://dev.mxtracks.info/", run.call_args_list[0].args)
        self.assertIn("https://genealogie.mxtracks.info/", run.call_args_list[1].args)
        self.assertNotIn("--skip-columns=guid", run.call_args_list[0].args)
        self.assertIn("--include-columns=post_content", run.call_args_list[2].args)
        self.assertIn("wp_posts", run.call_args_list[2].args)
        self.assertIn("--regex", run.call_args_list[2].args)
        self.assertIn("serialize([])", run.call_args_list[3].args[-1])
        self.assertIn("'upload_path', 'upload_url_path'", run.call_args_list[3].args[-1])
        self.assertIn("delete_option('fs_accounts')", run.call_args_list[3].args[-1])
        self.assertIn("information_schema.COLUMNS", run.call_args_list[4].args[-1])
        self.assertIn("dev.mxtracks.info", run.call_args_list[4].args[-1])
        with patch.object(SEED, "wp_command") as wp:
            with self.assertRaises(ValueError):
                SEED.sanitize_database(self.root / "site", "wp_;DROP")
            wp.assert_not_called()

    def test_sanitization_php_is_valid(self):
        source = self.root / "sanitize.php"
        source.write_text("<?php\n" + SEED.SANITIZE)
        subprocess.run(["php", "-l", str(source)], check=True, capture_output=True)
        source.write_text("<?php\n" + SEED.VERIFY_PLUGIN)
        subprocess.run(["php", "-l", str(source)], check=True, capture_output=True)

    def test_activation_takes_private_checkpoint_and_verifies_plugin(self):
        self.stage.mkdir()
        calls = []

        def run(*command, **kwargs):
            calls.append(command)
            if "mysqldump" in command:
                kwargs["stdout"].write(b"database dump")

        with patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "capture", return_value="sha256:" + "a" * 64), \
                patch.object(SEED, "run", side_effect=run):
            SEED.activate_plugin(self.root / "site")
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][-1], "wordpress_genealogie")
        self.assertIn("--skip-plugins", calls[1])
        self.assertEqual(calls[1][-3:], ("plugin", "activate", "genealogical-tree-develop"))
        self.assertNotIn("--skip-plugins", calls[2])
        self.assertEqual(calls[2][-1], SEED.VERIFY_PLUGIN)
        self.assertEqual((self.stage / "before-plugin-activation.sha256").read_text().strip(),
                         hashlib.sha256(b"database dump").hexdigest())

    def test_failed_checkpoint_does_not_activate_plugin(self):
        self.stage.mkdir()
        with patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "empty"):
                SEED.activate_plugin(self.root / "site")
            run.assert_called_once()

    def test_import_uses_only_restricted_user_and_internal_network(self):
        self.stage.mkdir()
        dump = self.stage / "dump.sql"
        dump.write_bytes(b"database")
        commands = []

        def run(*command, **kwargs):
            commands.append(command)
            self.assertEqual(kwargs["stdin"].read(), b"database")
            mount = next(arg for arg in command if arg.startswith("type=bind,"))
            client = Path(mount.split("src=", 1)[1].split(",dst=", 1)[0])
            self.assertEqual(client.stat().st_mode & 0o777, 0o600)
            self.assertIn("user=genealogy_12345678\n", client.read_text())
            self.assertIn("readonly", mount)

        with patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "capture", return_value="sha256:" + "a" * 64), \
                patch.object(SEED, "run", side_effect=run):
            SEED.import_database(dump, "genealogy_12345678", "b" * 64)
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertIn("beelink-databases_isolated", command)
        self.assertEqual(command[-1], "wordpress_genealogie")
        self.assertNotIn("b" * 64, " ".join(command))
        self.assertNotIn("--defaults-extra-file=/run/restore-client.cnf", command)
        self.assertEqual(list(self.stage.iterdir()), [dump])

    def test_failed_import_cleans_only_temporary_credentials(self):
        self.stage.mkdir()
        dump = self.stage / "dump.sql"
        dump.write_bytes(b"database")
        with patch.object(SEED, "STAGE", self.stage), \
                patch.object(SEED, "capture", return_value="sha256:" + "a" * 64), \
                patch.object(SEED, "run", side_effect=RuntimeError("import failed")):
            with self.assertRaisesRegex(RuntimeError, "import failed"):
                SEED.import_database(dump, "genealogy_12345678", "b" * 64)
        self.assertEqual(list(self.stage.iterdir()), [dump])


if __name__ == "__main__":
    unittest.main()
