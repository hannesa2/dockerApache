import gzip
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location(
    "genealogie_rehearsal", Path(__file__).resolve().parents[1] /
    "owncloud/rehearse-genealogie-restore.py")
REHEARSE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REHEARSE)


class RestoreRehearsalTest(unittest.TestCase):
    def test_managed_record_loss_after_rehearsal_prevents_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged",
                                 side_effect=[None, None, RuntimeError("managed record missing")]) as verify, \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run",
                                 side_effect=lambda *args, **kwargs: commands.append(args)):
                with self.assertRaisesRegex(RuntimeError, "managed record missing"):
                    REHEARSE.rehearse(staged.name, require_managed=True)
            self.assertEqual(verify.call_count, 3)
            for args in verify.call_args_list:
                self.assertTrue(args.kwargs["require_managed"])
            self.assertFalse((staged / "rehearsal-report.json").exists())
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_snapshot_mutation_during_rehearsal_never_produces_success(self):
        for mutate_at in ("before-import", "import", "cleanup", "manifest"):
            with self.subTest(mutate_at=mutate_at), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                staged = root / "20261206-120000-001"
                (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
                (staged / "wordpress/wp-config.php").write_text("fixture")
                dump = staged / "wordpress_genealogie.sql.gz"
                dump.write_bytes(gzip.compress(b"database"))
                manifest = staged / "site-manifest.json"
                manifest.write_text(json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
                commands = []

                def import_dump(*args):
                    if mutate_at == "import":
                        dump.write_bytes(gzip.compress(b"different"))

                def run(*args, **kwargs):
                    commands.append(args)
                    if mutate_at == "before-import" and args[:2] == ("docker", "start"):
                        manifest.write_text("[]")
                    if args[:3] == ("docker", "network", "rm"):
                        if mutate_at == "cleanup":
                            dump.write_bytes(gzip.compress(b"different"))
                        elif mutate_at == "manifest":
                            manifest.write_text("[]")

                with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                        patch.object(REHEARSE.RESTORE, "verify_staged"), \
                        patch.object(REHEARSE, "check_docker_endpoint"), \
                        patch.object(REHEARSE, "check_space"), \
                        patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                        patch.object(REHEARSE, "wait_mysql"), \
                        patch.object(REHEARSE, "import_dump", side_effect=import_dump), \
                        patch.object(REHEARSE.SEED, "secure_tree"), \
                        patch.object(REHEARSE.subprocess, "check_output",
                                     return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                        patch.object(REHEARSE, "run", side_effect=run):
                    with self.assertRaisesRegex(RuntimeError, "changed during"):
                        REHEARSE.rehearse(staged.name)
                self.assertFalse((staged / "rehearsal-report.json").exists())
                self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
                self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_upgrade_inputs_changed_after_use_do_not_produce_report(self):
        for changed in ("plugin", "manifest", "composer"):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                staged = root / "20261206-120000-001"
                plugin = staged / "wordpress/wp-content/plugins/genealogical-tree-develop"
                plugin.mkdir(parents=True)
                (plugin / "genealogical-tree.php").write_text("old")
                (staged / "wordpress/wp-content/uploads").mkdir()
                (staged / "wordpress/wp-config.php").write_text("fixture")
                (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
                (staged / "site-manifest.json").write_text(
                    json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
                release = root / "release"
                (release / "plugin/vendor").mkdir(parents=True)
                (release / "plugin/genealogical-tree.php").write_text("new")
                (release / "plugin/vendor/autoload.php").write_text("autoload")
                commit = "a" * 40
                (release / "manifest.json").write_text(
                    json.dumps(REHEARSE.SEED.BUILD.manifest(release / "plugin", commit)))
                composer = root / "composer.phar"
                composer.write_text("composer")
                digest = REHEARSE.RESTORE.checksum(composer)
                commands = []

                def run(*args, **kwargs):
                    commands.append(args)
                    if args[:3] == ("docker", "network", "rm"):
                        target = {"plugin": release / "plugin/genealogical-tree.php",
                                  "manifest": release / "manifest.json",
                                  "composer": composer}[changed]
                        target.write_text(target.read_text() + " ")

                with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                        patch.object(REHEARSE.RESTORE, "verify_staged"), \
                        patch.object(REHEARSE, "check_docker_endpoint"), \
                        patch.object(REHEARSE, "check_space"), \
                        patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                        patch.object(REHEARSE, "wait_mysql"), \
                        patch.object(REHEARSE, "import_dump"), \
                        patch.object(REHEARSE.SEED, "secure_tree"), \
                        patch.object(REHEARSE.subprocess, "check_output",
                                     return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                        patch.object(REHEARSE, "run", side_effect=run):
                    with self.assertRaises(RuntimeError):
                        REHEARSE.rehearse(staged.name, release, composer_phar=composer,
                                          composer_sha256=digest)
                self.assertFalse((staged / ("upgrade-rehearsal-" + commit + ".json")).exists())
                self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
                self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_mirror_rewrites_both_origins_in_disposable_site_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("original config")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.SEED, "check_rewrite_tables") as rewrite_tables, \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run",
                                 side_effect=lambda *args, **kwargs: commands.append(args)):
                REHEARSE.rehearse(staged.name, mirror=True)
            self.assertEqual(rewrite_tables.call_args.args[:2], ("wordpress_genealogie", "wp_"))
            replacements = [command for command in commands if "search-replace" in command]
            self.assertEqual(len(replacements), 3)
            for scheme, command in zip(("http", "https"), replacements[:2]):
                self.assertIn(scheme + "://genealogie.mxtracks.info/", command)
                self.assertIn("https://genealogie16.mxtracks.info:8443/", command)
                self.assertIn("--all-tables-with-prefix", command)
                self.assertNotIn("--skip-columns=guid", command)
            self.assertIn("--include-columns=post_content", replacements[2])
            self.assertIn("--regex", replacements[2])
            self.assertTrue(any("information_schema.COLUMNS" in command[-1]
                                for command in commands if command[-2:-1] == ("eval",)))
            self.assertTrue(any(command[-2:] == ("eval", REHEARSE.VERIFY_MIRROR_URLS)
                                for command in commands))
            self.assertEqual((staged / "wordpress/wp-config.php").read_text(), "original config")
            report = json.loads((staged / "mirror-rehearsal.json").read_text())
            self.assertEqual(report["result"], "disposable-mirror-rewrite-verified")

    def test_rehearsal_modes_are_mutually_exclusive(self):
        with patch.object(REHEARSE.RESTORE, "verify_staged") as verify:
            for arguments in ({"reset": True, "mirror": True},
                              {"release": Path("/release"), "mirror": True},
                              {"reset_groups": True, "reset": True},
                              {"http": True, "mirror": True}):
                with self.assertRaisesRegex(RuntimeError, "separately"):
                    REHEARSE.rehearse("ignored", **arguments)
            verify.assert_not_called()

    def test_http_rehearsal_uses_private_copy_and_writes_its_own_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("original")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            helper = unittest.mock.Mock()
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run"), \
                    patch.object(REHEARSE, "load", return_value=helper):
                REHEARSE.rehearse(staged.name, http=True)
            site, parent, image, network = helper.rehearse.call_args.args
            self.assertEqual(site, parent / "site")
            self.assertEqual(image, "sha256:" + "a" * 64)
            self.assertRegex(network, r"^genealogy-restore-[a-f0-9]{16}$")
            self.assertEqual(json.loads((staged / "http-rehearsal.json").read_text())["result"],
                             "disposable-http-wordpress-verified")
            self.assertEqual((staged / "wordpress/wp-config.php").read_text(), "original")

    def test_mirror_domain_audit_failure_cannot_create_success_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []

            def execute(*args, **kwargs):
                commands.append(args)
                if args[-2:-1] == ("eval",) and "information_schema.COLUMNS" in args[-1]:
                    raise RuntimeError("mirror references primary")

            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.SEED, "check_rewrite_tables"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run", side_effect=execute):
                with self.assertRaisesRegex(RuntimeError, "mirror references primary"):
                    REHEARSE.rehearse(staged.name, mirror=True)
            self.assertFalse((staged / "mirror-rehearsal.json").exists())
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))
            self.assertFalse(any(command[-2:] == ("eval", REHEARSE.VERIFY_MIRROR_URLS)
                                 for command in commands))

    def test_reset_refuses_non_disposable_database_and_invalid_prefix(self):
        for database, prefix in (("beelink-databases-native-mysql-1", "wp_"),
                                 ("genealogy-restore-db-" + "a" * 16, "wp_;DROP")):
            with self.subTest(database=database, prefix=prefix), \
                    patch.object(REHEARSE.subprocess, "check_output") as command:
                with self.assertRaises(RuntimeError):
                    REHEARSE.reset_disposable(database, prefix)
                command.assert_not_called()

    def test_reset_refuses_unsafe_schema_or_unrelated_children(self):
        database = "genealogy-restore-db-" + "a" * 16
        for replies in (["4\t0\t0"], ["7\t1\t0"], ["7\t0\t1"], ["7\t0\t0", "1"]):
            with self.subTest(replies=replies), \
                    patch.object(REHEARSE.subprocess, "check_output", side_effect=replies) as command:
                with self.assertRaises(RuntimeError):
                    REHEARSE.reset_disposable(database, "wp_")
                self.assertEqual(command.call_count, len(replies))

    def test_reset_targets_only_genealogy_posts_and_related_rows(self):
        database = "genealogy-restore-db-" + "a" * 16
        with patch.object(REHEARSE.subprocess, "check_output",
                          side_effect=["7\t0\t0", "0", "3\n0\n"]) as command:
            self.assertEqual(REHEARSE.reset_disposable(database, "wp_"), 3)
            sql = command.call_args.kwargs["input"]
            self.assertIn("START TRANSACTION", sql)
            self.assertIn("WHERE post_type IN ('gt-member','gt-family','gt-tree')", sql)
            self.assertIn("p.post_type='attachment'", sql)
            self.assertIn("DELETE m FROM `wp_commentmeta`", sql)
            self.assertIn("DELETE m FROM `wp_termmeta`", sql)
            self.assertIn("m.meta_key='tree_page'", sql)
            self.assertIn("t.taxonomy='gt-family-group'", sql)
            self.assertIn("COMMIT", sql)
            self.assertNotIn("DELETE FROM `wp_options`", sql)
            self.assertNotIn("DELETE FROM `wp_users`", sql)

    def test_reset_requires_zero_posts_after_delete(self):
        database = "genealogy-restore-db-" + "a" * 16
        with patch.object(REHEARSE.subprocess, "check_output",
                          side_effect=["7\t0\t0", "0", "3\n1\n"]):
            with self.assertRaisesRegex(RuntimeError, "Unexpected disposable reset"):
                REHEARSE.reset_disposable(database, "wp_")

    def test_group_reset_refuses_production_and_unsafe_relationships(self):
        database = "genealogy-restore-db-" + "a" * 16
        with patch.object(REHEARSE.subprocess, "check_output") as command:
            with self.assertRaisesRegex(RuntimeError, "disposable"):
                REHEARSE.reset_groups_disposable("beelink-databases-native-mysql-1", "wp_")
            command.assert_not_called()
        for result in ("8\t0\t0\t0\t0\t0", "9\t1\t0\t0\t0\t0",
                       "9\t0\t1\t0\t0\t0", "9\t0\t0\t1\t0\t0",
                       "9\t0\t0\t0\t1\t0", "9\t0\t0\t0\t0\t1"):
            with self.subTest(result=result), \
                    patch.object(REHEARSE.subprocess, "check_output", return_value=result) as command:
                with self.assertRaisesRegex(RuntimeError, "refused"):
                    REHEARSE.reset_groups_disposable(database, "wp_")
                command.assert_called_once()

    def test_group_reset_deletes_only_target_records_and_preserves_media(self):
        database = "genealogy-restore-db-" + "a" * 16
        with patch.object(REHEARSE.subprocess, "check_output",
                          side_effect=["9\t0\t0\t0\t0\t0", "3\n2\n0\n0\n"]) as command:
            self.assertEqual(REHEARSE.reset_groups_disposable(database, "wp_"), (3, 2))
            query = command.call_args.kwargs["input"]
            self.assertIn("START TRANSACTION", query)
            self.assertIn("p.post_type='attachment'", query)
            self.assertIn("child.post_type='revision'", query)
            self.assertIn("DELETE term FROM `wp_terms`", query)
            self.assertIn("genealogical_tree_last_imported_group", query)
            self.assertNotIn("DELETE FROM `wp_users`", query)
            self.assertIn("COMMIT", query)

    def test_group_reset_rejects_nonempty_result(self):
        database = "genealogy-restore-db-" + "a" * 16
        with patch.object(REHEARSE.subprocess, "check_output",
                          side_effect=["9\t0\t0\t0\t0\t0", "3\n2\n0\n1\n"]):
            with self.assertRaisesRegex(RuntimeError, "Unexpected"):
                REHEARSE.reset_groups_disposable(database, "wp_")

    def test_group_reset_rehearsal_recounts_and_records_limitations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE, "reset_groups_disposable", return_value=(3, 2)), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run",
                                 side_effect=lambda *args, **kwargs: commands.append(args)):
                REHEARSE.rehearse(staged.name, reset_groups=True)
            self.assertTrue(any(cmd[-2:] == ("eval", REHEARSE.RECOUNT_ALL_TAXONOMIES)
                                for cmd in commands))
            report = json.loads((staged / "group-reset-rehearsal.json").read_text())
            self.assertEqual(report["result"], "disposable-group-reset-verified")
            self.assertEqual(report["deleted_genealogy_posts_and_revisions"], 3)
            self.assertEqual(report["deleted_family_groups"], 2)
            self.assertIn("not a live reset", report["limitations"])
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))

    def test_taxonomy_recount_php_is_valid(self):
        result = subprocess.run(["php", "-l"], input="<?php\n" + REHEARSE.RECOUNT_ALL_TAXONOMIES,
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_upgrade_is_tested_on_disposable_copy_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            original = staged / "wordpress/wp-content/plugins/genealogical-tree-develop"
            original.mkdir(parents=True)
            (original / "genealogical-tree.php").write_text("old")
            (staged / "wordpress/wp-content/uploads").mkdir()
            (staged / "wordpress/wp-config.php").write_text("old config")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            release = root / "release"
            (release / "plugin/vendor").mkdir(parents=True)
            (release / "plugin/genealogical-tree.php").write_text("new")
            (release / "plugin/vendor/autoload.php").write_text("autoload")
            commit = "a" * 40
            record = REHEARSE.SEED.BUILD.manifest(release / "plugin", commit)
            (release / "manifest.json").write_text(json.dumps(record))
            composer = root / "composer.phar"
            composer.write_text("test composer")
            composer_hash = REHEARSE.RESTORE.checksum(composer)
            commands = []
            versions = []

            def execute(*args, **kwargs):
                commands.append(args)
                if args[-2:] == ("eval", REHEARSE.SEED.VERIFY_PLUGIN):
                    mounted = next(arg for arg in args if arg.startswith("type=bind,src="))
                    site = Path(mounted.split(",")[1].removeprefix("src="))
                    versions.append((site / "wp-content/plugins/genealogical-tree-develop/"
                                     "genealogical-tree.php").read_text())

            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run", side_effect=execute):
                REHEARSE.rehearse(staged.name, release, composer_phar=composer,
                                  composer_sha256=composer_hash)
            report = json.loads((staged / ("upgrade-rehearsal-" + commit + ".json")).read_text())
            self.assertEqual(report["result"], "disposable-upgrade-verified")
            self.assertEqual(report["release_commit"], commit)
            self.assertEqual(report["composer_sha256"], composer_hash)
            self.assertEqual((original / "genealogical-tree.php").read_text(), "old")
            self.assertEqual(versions, ["old", "new", "new"])
            self.assertEqual(sum(cmd[-2:] == ("eval", REHEARSE.SEED.VERIFY_PLUGIN)
                                 for cmd in commands), 3)
            self.assertTrue(any(cmd[-3:] == ("plugin", "is-active", "genealogical-tree-develop")
                                for cmd in commands))
            self.assertTrue(any(cmd[-2:] == ("eval", REHEARSE.VERIFY_ADMIN_UPGRADE)
                                for cmd in commands))
            self.assertTrue(any("--network" in cmd and "none" in cmd
                                and "check-platform-reqs" in cmd and "--no-dev" in cmd
                                and "--no-plugins" in cmd and "--no-scripts" in cmd
                                for cmd in commands))
            self.assertTrue(any(cmd[:3] == ("docker", "rm", "-fv") for cmd in commands))
            self.assertTrue(any(cmd[:3] == ("docker", "network", "rm") for cmd in commands))

    def test_upgrade_rejects_modified_release_before_replacing_plugin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            plugin = root / "site/wp-content/plugins/genealogical-tree-develop"
            plugin.mkdir(parents=True)
            (plugin / "genealogical-tree.php").write_text("old")
            release = root / "release"
            (release / "plugin").mkdir(parents=True)
            (release / "plugin/genealogical-tree.php").write_text("new")
            with self.assertRaisesRegex(RuntimeError, "differs from its manifest"):
                REHEARSE.prepare_upgrade(root / "site", root, release, "a" * 40, {})
            self.assertEqual((root / "original-plugin/genealogical-tree.php").read_text(), "old")

    def test_failed_upgrade_leaves_no_report_and_cleans_disposable_resources(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            release = root / "release"
            (release / "plugin").mkdir(parents=True)
            (release / "manifest.json").write_text("{}")
            composer = root / "composer.phar"
            composer.write_text("test composer")
            composer_hash = REHEARSE.RESTORE.checksum(composer)
            commit = "b" * 40
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE.SEED, "verify_release", return_value=(release, commit)), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "prepare_upgrade", side_effect=RuntimeError("bad release")), \
                    patch.object(REHEARSE, "run", side_effect=lambda *args, **kwargs: commands.append(args)):
                with self.assertRaisesRegex(RuntimeError, "bad release"):
                    REHEARSE.rehearse(staged.name, release, composer_phar=composer,
                                      composer_sha256=composer_hash)
            self.assertFalse((staged / ("upgrade-rehearsal-" + commit + ".json")).exists())
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_composer_integrity_is_required_before_upgrade(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            composer = root / "composer.phar"
            composer.write_bytes(b"fixture")
            digest = REHEARSE.RESTORE.checksum(composer)
            self.assertEqual(REHEARSE.verify_composer_phar(composer, digest), composer.resolve())
            with self.assertRaisesRegex(RuntimeError, "trusted SHA-256"):
                REHEARSE.verify_composer_phar(composer, None)
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                REHEARSE.verify_composer_phar(composer, "0" * 64)
            link = root / "link"
            link.symlink_to(composer)
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                REHEARSE.verify_composer_phar(link, digest)

    def test_platform_failure_propagates_before_upgrade_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            composer = root / "composer.phar"
            composer.write_bytes(b"fixture")
            digest = REHEARSE.RESTORE.checksum(composer)
            (root / "copy").mkdir()
            with patch.object(REHEARSE, "run", side_effect=RuntimeError("platform incompatible")):
                with self.assertRaisesRegex(RuntimeError, "platform incompatible"):
                    REHEARSE.check_upgrade_platform(root, root / "copy", "image", composer, digest)

    def test_platform_failure_prevents_rehearsal_report_and_cleans_containers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            release = root / "release"
            (release / "plugin").mkdir(parents=True)
            (release / "manifest.json").write_text("{}")
            composer = root / "composer"
            composer.write_text("test composer")
            digest = REHEARSE.RESTORE.checksum(composer)
            commit = "b" * 40
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE.SEED, "verify_release", return_value=(release, commit)), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "prepare_upgrade"), \
                    patch.object(REHEARSE, "check_upgrade_platform",
                                 side_effect=RuntimeError("incompatible platform")), \
                    patch.object(REHEARSE, "run", side_effect=lambda *args, **kwargs: commands.append(args)):
                with self.assertRaisesRegex(RuntimeError, "incompatible platform"):
                    REHEARSE.rehearse(staged.name, release, composer_phar=composer,
                                      composer_sha256=digest)
            self.assertFalse((staged / ("upgrade-rehearsal-" + commit + ".json")).exists())
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_failed_group_recount_cleans_resources_without_success_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []

            def execute(*args, **kwargs):
                commands.append(args)
                if args[-2:] == ("eval", REHEARSE.RECOUNT_GENEALOGY_GROUPS):
                    raise RuntimeError("recount failed")

            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump"), \
                    patch.object(REHEARSE.SEED, "secure_tree"), \
                    patch.object(REHEARSE, "reset_disposable", return_value=3), \
                    patch.object(REHEARSE.subprocess, "check_output",
                                 return_value="wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), \
                    patch.object(REHEARSE, "run", side_effect=execute):
                with self.assertRaisesRegex(RuntimeError, "recount failed"):
                    REHEARSE.rehearse(staged.name, reset=True)
            self.assertFalse((staged / "reset-rehearsal.json").exists())
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))

    def test_prefix_requires_one_complete_wordpress_table_set(self):
        self.assertEqual(REHEARSE.table_prefix("wp_options\nwp_posts\nwp_users\nwp_usermeta\n"), "wp_")
        for tables in ("", "wp_options\nwp_posts\n",
                       "wp_options\nwp_posts\nwp_users\nwp_usermeta\n"
                       "other_options\nother_posts\nother_users\nother_usermeta\n",
                       "../options\n../posts\n../users\n../usermeta\n"):
            with self.subTest(tables=tables), self.assertRaises(RuntimeError):
                REHEARSE.table_prefix(tables)

    def test_import_streams_real_gzip_and_reports_mysql_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "dump.gz"
            path.write_bytes(gzip.compress(b"synthetic sql"))
            with patch.object(REHEARSE.subprocess, "Popen") as popen:
                process = popen.return_value
                process.wait.return_value = 0
                REHEARSE.import_dump("temporary-db", path)
                process.stdin.write.assert_called_once_with(b"synthetic sql")
                self.assertEqual(popen.call_args.args[0][-1], "wordpress_genealogie")
                process.wait.return_value = 1
                with self.assertRaises(subprocess.CalledProcessError):
                    REHEARSE.import_dump("temporary-db", path)

    def test_failed_import_removes_disposable_container_and_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress/wp-content/uploads").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text(
                json.dumps(REHEARSE.RESTORE.tree_manifest(staged / "wordpress")))
            commands = []
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "wait_mysql"), \
                    patch.object(REHEARSE, "import_dump", side_effect=RuntimeError("bad dump")), \
                    patch.object(REHEARSE, "run", side_effect=lambda *args, **kwargs: commands.append(args)):
                with self.assertRaisesRegex(RuntimeError, "bad dump"):
                    REHEARSE.rehearse(staged.name)
            self.assertTrue(any(command[:3] == ("docker", "rm", "-fv") for command in commands))
            self.assertTrue(any(command[:3] == ("docker", "network", "rm") for command in commands))
            self.assertFalse((staged / "rehearsal-report.json").exists())

    def test_refuses_changed_rehearsal_copy_before_network_creation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            staged = root / "20261206-120000-001"
            (staged / "wordpress").mkdir(parents=True)
            (staged / "wordpress/wp-config.php").write_text("fixture")
            (staged / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            (staged / "site-manifest.json").write_text("[]")
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "check_docker_endpoint"), \
                    patch.object(REHEARSE, "check_space"), \
                    patch.object(REHEARSE, "image_id", return_value="sha256:" + "a" * 64), \
                    patch.object(REHEARSE, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "copy differs"):
                    REHEARSE.rehearse(staged.name)
                run.assert_not_called()

    def test_storage_check_rejects_insufficient_shared_disk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "site-manifest.json").write_text(json.dumps([
                {"path": "file", "type": "file", "size": 20, "sha256": "fixture"}]))
            (root / "wordpress_genealogie.sql.gz").write_bytes(gzip.compress(b"database"))
            usage = type("Usage", (), {"free": 1024})()
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.subprocess, "check_output", return_value=str(root)), \
                    patch.object(REHEARSE.shutil, "disk_usage", return_value=usage):
                with self.assertRaisesRegex(RuntimeError, "Insufficient shared storage"):
                    REHEARSE.check_space(root)

    def test_requires_local_docker_endpoint_even_if_environment_overrides_context(self):
        with patch.object(REHEARSE.subprocess, "check_output",
                          return_value="unix:///var/run/docker.sock\n"), \
                patch.dict(REHEARSE.os.environ, {"DOCKER_HOST": "ssh://other"}):
            with self.assertRaisesRegex(RuntimeError, "local Docker socket"):
                REHEARSE.check_docker_endpoint()
        with patch.object(REHEARSE.subprocess, "check_output",
                          return_value="tcp://other:2376\n"), \
                patch.dict(REHEARSE.os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "local Docker socket"):
                REHEARSE.check_docker_endpoint()
        with patch.object(REHEARSE.subprocess, "check_output",
                          return_value="unix:///var/run/docker.sock\n"), \
                patch.dict(REHEARSE.os.environ, {}, clear=True):
            REHEARSE.check_docker_endpoint()

    def test_rejects_existing_report_before_creating_containers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "20261206-120000-001"
            staged.mkdir()
            (staged / "rehearsal-report.json").write_text("{}")
            with patch.object(REHEARSE.RESTORE, "RESTORES", root), \
                    patch.object(REHEARSE.RESTORE, "verify_staged"), \
                    patch.object(REHEARSE, "run") as run:
                with self.assertRaisesRegex(RuntimeError, "already exists"):
                    REHEARSE.rehearse(staged.name)
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
