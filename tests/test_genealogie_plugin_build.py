import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "monitoring/build-genealogie-plugin.py"
SPEC = importlib.util.spec_from_file_location("genealogie_plugin_build", SCRIPT)
BUILD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILD)


class PluginBuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "--quiet")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("checkout", "-qb", "genealogical-develop")
        (self.repo / "genealogical-tree.php").write_text("<?php echo 'test';\n")
        (self.repo / "composer.json").write_text("{}\n")
        (self.repo / "composer.lock").write_text("{}\n")
        (self.repo / ".gitignore").write_text("vendor/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "test plugin")
        self.composer = self.root / "composer"
        self.composer.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = validate ]; then exit 0; fi\n"
            "mkdir -p vendor\n"
            "printf '<?php\\n' > vendor/autoload.php\n"
        )
        self.composer.chmod(0o755)
        self.output = self.root / "release"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def build(self):
        return BUILD.build(self.repo, self.output, composer=str(self.composer))

    def create_origin(self):
        origin = self.root / "origin.git"
        subprocess.run(["git", "clone", "--bare", "--quiet", str(self.repo), str(origin)],
                       check=True)
        self.git("remote", "add", "origin", str(origin))
        return origin

    def test_update_fetches_and_builds_fast_forwarded_branch(self):
        origin = self.create_origin()
        other = self.root / "other"
        subprocess.run(["git", "clone", "--quiet", str(origin), str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
        (other / "genealogical-tree.php").write_text("<?php echo 'new';\n")
        subprocess.run(["git", "-C", str(other), "add", "genealogical-tree.php"], check=True)
        subprocess.run(["git", "-C", str(other), "commit", "-qm", "new version"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "--quiet", "origin", BUILD.BRANCH], check=True)
        expected = subprocess.check_output(
            ["git", "-C", str(other), "rev-parse", "HEAD"], text=True).strip()
        result = BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
        self.assertEqual(result, expected)
        self.assertEqual(self.git("rev-parse", "HEAD"), expected)
        self.assertEqual((self.output / "plugin/genealogical-tree.php").read_text(),
                         "<?php echo 'new';\n")

    def test_update_rejects_local_only_commit_without_changing_checkout(self):
        self.create_origin()
        (self.repo / "genealogical-tree.php").write_text("<?php echo 'local';\n")
        self.git("add", "genealogical-tree.php")
        self.git("commit", "-qm", "local only")
        before = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(RuntimeError, "ahead of or diverged"):
            BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertFalse(self.output.exists())

    def test_update_failure_after_fast_forward_does_not_create_release(self):
        self.create_origin()
        self.composer.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(subprocess.CalledProcessError):
            BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
        self.assertFalse(self.output.exists())

    def test_update_initializes_submodule_at_new_pinned_commit(self):
        module_source = self.make_submodule(self.repo, "module")
        origin = self.create_origin()
        other = self.root / "other-with-module"
        subprocess.run(["git", "clone", "--quiet", str(origin), str(other)], check=True)
        git = lambda path, *args: subprocess.check_output(
            ["git", "-C", str(path), *args], text=True).strip()
        git(module_source, "config", "user.email", "test@example.invalid")
        (module_source / "module.php").write_text("<?php echo 'new submodule';\n")
        git(module_source, "add", "module.php")
        git(module_source, "commit", "-qm", "new submodule")
        target = git(module_source, "rev-parse", "HEAD")
        git(other, "config", "user.email", "test@example.invalid")
        git(other, "config", "user.name", "Test")
        git(other, "update-index", "--cacheinfo", "160000," + target + ",module")
        git(other, "commit", "-qm", "update pinned module")
        git(other, "push", "--quiet", "origin", BUILD.BRANCH)
        with patch.dict(os.environ, {"GIT_ALLOW_PROTOCOL": "file"}):
            BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
        self.assertEqual(git(self.repo / "module", "rev-parse", "HEAD"), target)
        self.assertEqual((self.output / "plugin/module/module.php").read_text(),
                         "<?php echo 'new submodule';\n")

    def test_update_rejects_diverged_history(self):
        origin = self.create_origin()
        other = self.root / "other"
        subprocess.run(["git", "clone", "--quiet", str(origin), str(other)], check=True)
        subprocess.run(["git", "-C", str(other), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(other), "config", "user.name", "Test"], check=True)
        (other / "new").write_text("remote")
        subprocess.run(["git", "-C", str(other), "add", "new"], check=True)
        subprocess.run(["git", "-C", str(other), "commit", "-qm", "remote"], check=True)
        subprocess.run(["git", "-C", str(other), "push", "--quiet", "origin", BUILD.BRANCH], check=True)
        (self.repo / "local").write_text("local")
        self.git("add", "local")
        self.git("commit", "-qm", "local")
        before = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(RuntimeError, "ahead of or diverged"):
            BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
        self.assertEqual(self.git("rev-parse", "HEAD"), before)
        self.assertFalse(self.output.exists())

    def test_dirty_checkout_is_rejected_before_fetch(self):
        (self.repo / "genealogical-tree.php").write_text("changed")
        with patch.object(BUILD, "update_checkout") as update:
            with self.assertRaisesRegex(RuntimeError, "uncommitted"):
                BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
            update.assert_not_called()

    def test_dirty_ignored_submodule_is_rejected_before_fetch(self):
        self.make_submodule(self.repo, "module")
        self.git("config", "submodule.module.ignore", "all")
        (self.repo / "module" / "module.php").write_text("local edits")
        with patch.object(BUILD, "update_checkout") as update:
            with self.assertRaisesRegex(RuntimeError, "uncommitted"):
                BUILD.build(self.repo, self.output, composer=str(self.composer), update=True)
            update.assert_not_called()
        self.assertEqual((self.repo / "module" / "module.php").read_text(), "local edits")

    def test_build_uses_committed_source_and_records_hashes(self):
        (self.repo / "vendor").mkdir()
        (self.repo / "vendor" / "ignored.php").write_text("<?php\n")
        commit = self.build()
        record = json.loads((self.output / "manifest.json").read_text())
        self.assertEqual(commit, self.git("rev-parse", "HEAD"))
        self.assertEqual(record["commit"], commit)
        self.assertEqual(record["branch"], "genealogical-develop")
        self.assertIn("vendor/autoload.php", record["files_sha256"])
        self.assertNotIn("vendor/ignored.php", record["files_sha256"])
        self.assertFalse((self.output / "plugin" / ".git").exists())

    def test_manifest_rejects_file_modified_after_hashing(self):
        plugin = self.root / "plugin"
        plugin.mkdir()
        changed = plugin / "file.php"
        changed.write_text("before")
        original_walk = BUILD.TREE.os.walk

        def mutate(*args, **kwargs):
            yield from original_walk(*args, **kwargs)
            changed.write_text("after")

        with patch.object(BUILD.TREE.os, "walk", side_effect=mutate), \
                self.assertRaisesRegex(RuntimeError, "File changed while hashing"):
            BUILD.manifest(plugin, "a" * 40)

    def test_manifest_rejects_symlinked_or_missing_release_root(self):
        plugin = self.root / "plugin"
        plugin.mkdir()
        link = self.root / "link"
        link.symlink_to(plugin, target_is_directory=True)
        for root in (link, self.root / "missing"):
            with self.subTest(root=root), self.assertRaises(RuntimeError):
                BUILD.manifest(root, "a" * 40)

    def test_build_rejects_file_changes_during_lint(self):
        real_run = subprocess.run

        def run(command, **kwargs):
            result = real_run(command, **kwargs)
            if command[:2] == ["php", "-l"] and command[-1].endswith("genealogical-tree.php"):
                Path(command[-1]).write_text("<?php echo 'lint changed';\n")
            return result

        with patch.object(BUILD.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "changed during PHP syntax checks"):
                self.build()
        self.assertFalse(self.output.exists())

    def test_rejects_dirty_source_and_does_not_create_output(self):
        (self.repo / "genealogical-tree.php").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "uncommitted"):
            self.build()
        self.assertFalse(self.output.exists())

    def test_wrong_branch_and_existing_output_are_rejected(self):
        self.git("checkout", "-qb", "other")
        with self.assertRaisesRegex(RuntimeError, "checkout must be on"):
            self.build()
        self.git("checkout", "-q", "genealogical-develop")
        self.output.mkdir()
        (self.output / "keep").write_text("keep")
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            self.build()
        self.assertEqual((self.output / "keep").read_text(), "keep")

    def test_composer_failure_leaves_no_release(self):
        self.composer.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.build()
        self.assertFalse(self.output.exists())

    def test_composer_install_failure_leaves_no_release(self):
        self.composer.write_text(
            "#!/bin/sh\nif [ \"$1\" = validate ]; then exit 0; fi\nexit 1\n"
        )
        with self.assertRaises(subprocess.CalledProcessError):
            self.build()
        self.assertFalse(self.output.exists())

    def test_invalid_php_leaves_no_release(self):
        (self.repo / "genealogical-tree.php").write_text("<?php function broken(\n")
        self.git("add", "genealogical-tree.php")
        self.git("commit", "-qm", "invalid PHP")
        with self.assertRaises(subprocess.CalledProcessError):
            self.build()
        self.assertFalse(self.output.exists())

    def test_refuses_release_in_web_root(self):
        with patch.object(BUILD, "WEB_ROOTS", (self.root,)):
            with self.assertRaisesRegex(RuntimeError, "outside managed"):
                self.build()
        self.assertFalse(self.output.exists())

    def test_isolated_deployments_are_excluded_from_release_output(self):
        self.assertIn(Path("/daten/beelink-runtime/wordpress/genealogie-isolated"),
                      BUILD.WEB_ROOTS)
        self.assertIn(Path("/Users/hannes/server/genealogie-isolated"), BUILD.WEB_ROOTS)
        isolated = self.root / "isolated"
        site = isolated / "site"
        site.mkdir(parents=True)
        link = self.root / "site-link"
        link.symlink_to(site, target_is_directory=True)
        with patch.object(BUILD, "WEB_ROOTS", (isolated,)):
            for output in (site / "release", link / "release", self.root / "parent-release"):
                with self.subTest(output=output):
                    roots = (isolated,) if output.name != "parent-release" else (output / "site",)
                    with patch.object(BUILD, "WEB_ROOTS", roots), \
                            self.assertRaisesRegex(RuntimeError, "outside managed"):
                        BUILD.build(self.repo, output, composer=str(self.composer))
                    self.assertFalse(output.exists())

    def test_refuses_git_symlinks(self):
        (self.repo / "outside").symlink_to("/etc/passwd")
        self.git("add", "outside")
        self.git("commit", "-qm", "symlink")
        with self.assertRaisesRegex(RuntimeError, "Unsafe Git archive entry"):
            self.build()
        self.assertFalse(self.output.exists())

    def make_submodule(self, parent, name, filename="module.php"):
        source = self.root / (name.replace("/", "-") + "-repository")
        source.mkdir()
        def git(path, *args):
            return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()
        git(source, "init", "--quiet")
        git(source, "config", "user.email", "test@example.invalid")
        git(source, "config", "user.name", "Test")
        (source / filename).write_text("<?php echo 'submodule';\n")
        git(source, "add", ".")
        git(source, "commit", "-qm", "module")
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add",
            "--quiet", str(source), name)
        git(parent, "add", ".gitmodules", name)
        git(parent, "commit", "-qm", "add submodule")
        return source

    def test_build_includes_pinned_nested_submodules(self):
        self.make_submodule(self.repo, "module")
        self.make_submodule(self.repo / "module", "nested")
        self.git("add", "module")
        self.git("commit", "-qm", "update module")
        self.build()
        self.assertEqual((self.output / "plugin/module/module.php").read_text(),
                         "<?php echo 'submodule';\n")
        self.assertEqual((self.output / "plugin/module/nested/module.php").read_text(),
                         "<?php echo 'submodule';\n")
        record = json.loads((self.output / "manifest.json").read_text())
        self.assertIn("module/nested/module.php", record["files_sha256"])
        self.assertFalse((self.output / "plugin/module/.git").exists())

    def test_extract_includes_pinned_nested_submodules(self):
        self.make_submodule(self.repo, "module")
        self.make_submodule(self.repo / "module", "nested")
        self.git("add", "module")
        self.git("commit", "-qm", "update module")
        target = self.root / "archive"
        target.mkdir()
        BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target)
        self.assertEqual((target / "module/nested/module.php").read_text(),
                         "<?php echo 'submodule';\n")
        self.assertFalse((target / "module/.git").exists())

    def test_missing_submodule_is_not_silently_omitted(self):
        commit = self.git("rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", "160000," + commit + ",module")
        self.git("commit", "-qm", "add submodule")
        target = self.root / "archive"
        target.mkdir()
        with self.assertRaisesRegex(RuntimeError, "not initialized safely"):
            BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target)
        self.assertFalse(self.output.exists())

    def test_submodule_must_match_pinned_commit_and_be_clean(self):
        self.make_submodule(self.repo, "module")
        module = self.repo / "module"
        (module / "module.php").write_text("modified\n")
        target = self.root / "archive"
        target.mkdir()
        with self.assertRaisesRegex(RuntimeError, "uncommitted changes"):
            BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target)
        subprocess.run(["git", "-C", str(module), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(module), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(module), "commit", "-qam", "changed"], check=True)
        target2 = self.root / "archive2"
        target2.mkdir()
        with self.assertRaisesRegex(RuntimeError, "pinned commit"):
            BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target2)

    def test_submodules_share_source_size_budget(self):
        self.make_submodule(self.repo, "module")
        target = self.root / "archive"
        target.mkdir()
        archive = subprocess.check_output(
            ["git", "-C", str(self.repo), "archive", "--format=tar", "HEAD"])
        with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
            root_size = sum(entry.size for entry in stream if entry.isfile())
        with patch.object(BUILD, "MAX_ARCHIVE_BYTES", root_size + 1), \
                self.assertRaisesRegex(RuntimeError, "archive size limit"):
            BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target)

    def test_submodule_count_and_depth_are_bounded(self):
        self.make_submodule(self.repo, "module")
        for field in ("MAX_SUBMODULES", "MAX_SUBMODULE_DEPTH"):
            target = self.root / field
            target.mkdir()
            with patch.object(BUILD, field, 0), self.assertRaisesRegex(RuntimeError, "exceeds limit"):
                BUILD.extract_archive(self.repo, self.git("rev-parse", "HEAD"), target)

    def test_container_build_uses_exact_image_and_checked_phar(self):
        composer = self.root / "composer.phar"
        composer.write_bytes(b"fixture")
        digest = BUILD.sha256_file(composer)
        image = "sha256:" + "a" * 64
        commands = []
        real_run = subprocess.run

        def run(command, **kwargs):
            if command[0] != "docker":
                return real_run(command, **kwargs)
            commands.append(command)
            if "install" in command:
                plugin_mount = next(arg for arg in command if arg.startswith("type=bind,src="))
                plugin = Path(plugin_mount.split(",")[1].removeprefix("src="))
                (plugin / "vendor").mkdir()
                (plugin / "vendor/autoload.php").write_text("<?php\n")

        with patch.object(BUILD.subprocess, "run", side_effect=run):
            commit = BUILD.build(self.repo, self.output, wordpress_image=image,
                                 composer_phar=composer, composer_sha256=digest)
        self.assertEqual(commit, self.git("rev-parse", "HEAD"))
        self.assertEqual(len(commands), 3)
        for command in commands:
            self.assertEqual(command[:3], ["docker", "run", "--rm"])
            self.assertIn(image, command)
            self.assertIn("--entrypoint", command)
            self.assertTrue(any("dst=/composer.phar,readonly" in arg for arg in command))
        for command in commands[:2]:
            self.assertIn("--no-scripts", command)
            self.assertIn("--no-plugins", command)
        self.assertIn("-r", commands[2])
        self.assertTrue((self.output / "plugin/vendor/autoload.php").is_file())

    def test_container_rejects_bad_image_and_untrusted_composer(self):
        composer = self.root / "composer.phar"
        composer.write_bytes(b"fixture")
        digest = BUILD.sha256_file(composer)
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(BUILD.subprocess, "run") as run:
            root = Path(temporary)
            for image, phar, checksum in (
                    ("wordpress:latest", composer, digest),
                    ("sha256:" + "a" * 64, composer, "0" * 64),
                    ("sha256:" + "a" * 64, None, digest)):
                with self.assertRaises(RuntimeError):
                    BUILD.build_container(root, root, image, phar, checksum)
            link = root / "link"
            link.symlink_to(composer)
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                BUILD.build_container(root, root, "sha256:" + "a" * 64, link, digest)
            run.assert_not_called()

    def test_container_build_rejects_file_changes_during_lint(self):
        plugin = self.root / "plugin"
        plugin.mkdir()
        php = plugin / "file.php"
        php.write_text("<?php\n")
        composer = self.root / "source.phar"
        composer.write_bytes(b"fixture")

        def run(command, **kwargs):
            if "-r" in command:
                php.write_text("<?php echo 'changed';\n")

        with patch.object(BUILD.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(RuntimeError, "changed during PHP syntax checks"):
            BUILD.build_container(plugin, self.root, "sha256:" + "a" * 64,
                                  composer, BUILD.sha256_file(composer))

    def test_container_failure_does_not_create_release(self):
        composer = self.root / "composer.phar"
        composer.write_bytes(b"fixture")
        with patch.object(BUILD, "build_container", side_effect=RuntimeError("lint failed")):
            with self.assertRaisesRegex(RuntimeError, "lint failed"):
                BUILD.build(self.repo, self.output, wordpress_image="sha256:" + "a" * 64,
                            composer_phar=composer, composer_sha256=BUILD.sha256_file(composer))
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
