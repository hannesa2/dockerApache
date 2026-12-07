#!/usr/bin/env python3
"""Build a non-deployed plugin release from a clean genealogical-develop checkout."""

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile
import tempfile


BRANCH = "genealogical-develop"
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
MAX_SUBMODULES = 128
MAX_SUBMODULE_DEPTH = 16
WEB_ROOTS = (
    Path("/daten/beelink-runtime/wordpress/www"),
    Path("/daten/beelink-runtime/wordpress/genealogie-isolated"),
    Path("/Users/hannes/server/apache/www"),
    Path("/Users/hannes/server/genealogie-isolated"),
)
TREE_SPEC = importlib.util.spec_from_file_location(
    "genealogie_release_snapshot_tree",
    Path(__file__).resolve().parents[1] / "owncloud/genealogie-snapshot-tree.py")
TREE = importlib.util.module_from_spec(TREE_SPEC)
TREE_SPEC.loader.exec_module(TREE)


def git(checkout, *args):
    return subprocess.check_output(
        ["git", "-C", str(checkout), *args], text=True
    ).strip()


def extract_archive(checkout, commit, destination, *, budget=None, depth=0):
    if budget is None:
        budget = {"bytes": 0, "submodules": 0}
    if depth > MAX_SUBMODULE_DEPTH:
        raise RuntimeError("Plugin submodule nesting exceeds limit")
    entries = subprocess.check_output(
        ["git", "-C", str(checkout), "ls-tree", "-r", "-z", "--full-tree", commit])
    submodules = []
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, object_id = metadata.split(b" ", 2)
        if mode == b"160000":
            path = PurePosixPath(os.fsdecode(raw_path))
            if (kind != b"commit" or not re.fullmatch(rb"[a-f0-9]{40}|[a-f0-9]{64}", object_id)
                    or path.is_absolute() or not path.parts
                    or any(part in (".", "..") for part in os.fsdecode(raw_path).split("/"))):
                raise RuntimeError("Unsafe Git submodule entry")
            budget["submodules"] += 1
            if budget["submodules"] > MAX_SUBMODULES:
                raise RuntimeError("Plugin submodule count exceeds limit")
            submodules.append((path, object_id.decode("ascii")))
    with tempfile.TemporaryFile() as archive:
        subprocess.run(["git", "-C", str(checkout), "archive", "--format=tar", commit],
                       stdout=archive, check=True)
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as stream:
            for entry in stream:
                path = PurePosixPath(entry.name)
                if (path.is_absolute() or not path.parts
                        or any(part in (".", "..") for part in path.parts)
                        or not (entry.isfile() or entry.isdir())):
                    raise RuntimeError("Unsafe Git archive entry: " + entry.name)
                target = destination.joinpath(*path.parts)
                if entry.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                budget["bytes"] += entry.size
                if budget["bytes"] > MAX_ARCHIVE_BYTES:
                    raise RuntimeError("Plugin source exceeds archive size limit")
                target.parent.mkdir(parents=True, exist_ok=True)
                with stream.extractfile(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o755 if entry.mode & 0o111 else 0o644)
    for path, pinned in submodules:
        source = checkout.joinpath(*path.parts)
        for parent in (checkout.joinpath(*path.parts[:i]) for i in range(1, len(path.parts) + 1)):
            if parent.is_symlink() or not parent.is_dir():
                raise RuntimeError("Plugin submodule is not initialized safely: " + str(path))
        if (git(source, "rev-parse", "--show-toplevel") != str(source)
                or git(source, "rev-parse", "--verify", "HEAD^{commit}") != pinned):
            raise RuntimeError("Plugin submodule is not at its pinned commit: " + str(path))
        if git(source, "status", "--porcelain", "--untracked-files=all"):
            raise RuntimeError("Plugin submodule has uncommitted changes: " + str(path))
        target = destination.joinpath(*path.parts)
        if not target.is_dir() or target.is_symlink() or any(target.iterdir()):
            raise RuntimeError("Plugin submodule archive directory missing or not empty: " + str(path))
        extract_archive(source, pinned, target, budget=budget, depth=depth + 1)


def manifest(directory, commit):
    files = {entry["path"]: entry["sha256"]
             for entry in TREE.tree_manifest(directory) if entry["type"] == "file"}
    return {"branch": BRANCH, "commit": commit, "files_sha256": files}


def update_checkout(checkout):
    subprocess.run(
        ["git", "-C", str(checkout), "fetch", "--no-tags", "--no-recurse-submodules", "origin",
         f"refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}"],
        check=True,
    )
    upstream = f"refs/remotes/origin/{BRANCH}"
    target = git(checkout, "rev-parse", "--verify", upstream + "^{commit}")
    ancestry = subprocess.run(
        ["git", "-C", str(checkout), "merge-base", "--is-ancestor", "HEAD", target],
        check=False,
    )
    if ancestry.returncode == 1:
        raise RuntimeError("Local development branch is ahead of or diverged from origin")
    if ancestry.returncode != 0:
        raise subprocess.CalledProcessError(ancestry.returncode, ancestry.args)
    subprocess.run(["git", "-C", str(checkout), "merge", "--ff-only", target], check=True)
    if (git(checkout, "rev-parse", "HEAD") != target
            or git(checkout, "rev-parse", upstream) != target):
        raise RuntimeError("Development branch changed during update")
    subprocess.run(
        ["git", "-C", str(checkout), "submodule", "update", "--init", "--recursive", "--checkout"],
        check=True,
    )
    if (git(checkout, "rev-parse", "HEAD") != target
            or git(checkout, "rev-parse", upstream) != target):
        raise RuntimeError("Development branch changed during submodule update")


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def build_container(plugin, temporary, image, composer_phar, expected_hash):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image or ""):
        raise RuntimeError("WordPress image must be an immutable local image ID")
    if not re.fullmatch(r"[a-f0-9]{64}", expected_hash or ""):
        raise RuntimeError("A trusted Composer PHAR SHA-256 is required")
    if composer_phar is None:
        raise RuntimeError("A trusted Composer PHAR is required")
    source = Path(composer_phar)
    if source.is_symlink() or not source.is_file() or source.stat().st_size > 20 * 1024 * 1024:
        raise RuntimeError("Composer PHAR is missing or unsafe")
    if sha256_file(source) != expected_hash:
        raise RuntimeError("Composer PHAR checksum does not match the trusted SHA-256")
    phar = temporary / "composer.phar"
    shutil.copyfile(source, phar)
    if sha256_file(phar) != expected_hash:
        raise RuntimeError("Composer PHAR changed while copying")
    phar.chmod(0o644)
    base = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
            "--env", "HOME=/tmp", "--env", "COMPOSER_HOME=/tmp/composer",
            "--env", "COMPOSER_NO_INTERACTION=1", "--env", "COMPOSER_ALLOW_SUPERUSER=1",
            "--mount", f"type=bind,src={plugin},dst=/plugin",
            "--mount", f"type=bind,src={phar},dst=/composer.phar,readonly",
            "--workdir", "/plugin", "--entrypoint", "php", image]
    subprocess.run(base + ["/composer.phar", "validate", "--no-check-publish",
                           "--no-interaction", "--no-scripts", "--no-plugins"], check=True)
    subprocess.run(base + ["/composer.phar", "install", "--no-dev", "--no-interaction",
                           "--no-scripts", "--no-plugins", "--prefer-dist",
                           "--optimize-autoloader"], check=True)
    before_lint = manifest(plugin, "")
    lint = r"""
$iterator = new RecursiveIteratorIterator(new RecursiveDirectoryIterator(
    '/plugin', FilesystemIterator::SKIP_DOTS));
foreach ($iterator as $file) {
    if (!$file->isFile() || strtolower($file->getExtension()) !== 'php') {
        continue;
    }
    $process = proc_open([PHP_BINARY, '-l', $file->getPathname()],
        [0 => ['file', '/dev/null', 'r'], 1 => ['file', '/dev/null', 'w'],
         2 => ['file', 'php://stderr', 'w']], $pipes);
    if (!is_resource($process) || proc_close($process) !== 0) {
        fwrite(STDERR, "PHP syntax check failed: " . $file->getPathname() . "\n");
        exit(1);
    }
}
"""
    subprocess.run(base + ["-r", lint], check=True)
    if manifest(plugin, "") != before_lint:
        raise RuntimeError("Plugin files changed during PHP syntax checks")


def build(checkout, output, composer="composer", php="php", update=False,
          wordpress_image=None, composer_phar=None, composer_sha256=None):
    checkout = Path(checkout).resolve(strict=True)
    output = Path(output).absolute()
    if output.name in ("", ".", "..") or output.exists() or output.is_symlink():
        raise RuntimeError("Release output already exists or is invalid")
    parent = output.parent.resolve(strict=True)
    output = parent / output.name
    if output.is_relative_to(checkout) or checkout.is_relative_to(output):
        raise RuntimeError("Release output must be outside the source checkout")
    if any(output.is_relative_to(root) or root.is_relative_to(output) for root in WEB_ROOTS):
        raise RuntimeError("Release output must be outside managed WordPress web roots")
    if git(checkout, "rev-parse", "--show-toplevel") != str(checkout):
        raise RuntimeError("Source must be the root of the plugin Git checkout")
    if git(checkout, "branch", "--show-current") != BRANCH:
        raise RuntimeError("Source checkout must be on " + BRANCH)
    if git(checkout, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
        raise RuntimeError("Source checkout has uncommitted changes")
    container_mode = wordpress_image is not None
    if not container_mode and (composer_phar is not None or composer_sha256 is not None):
        raise RuntimeError("Container image is required with Composer PHAR options")
    if not container_mode and (not shutil.which(composer) or not shutil.which(php)):
        raise RuntimeError("Composer and PHP executables are required")
    if update:
        update_checkout(checkout)
        if (git(checkout, "branch", "--show-current") != BRANCH
                or git(checkout, "status", "--porcelain", "--untracked-files=all",
                       "--ignore-submodules=none")):
            raise RuntimeError("Source checkout changed during update")
    commit = git(checkout, "rev-parse", "--verify", "HEAD^{commit}")

    with tempfile.TemporaryDirectory(prefix=".genealogie-build-", dir=parent) as temporary:
        plugin = Path(temporary) / "plugin"
        plugin.mkdir()
        extract_archive(checkout, commit, plugin)
        for name in ("genealogical-tree.php", "composer.json", "composer.lock"):
            if not (plugin / name).is_file():
                raise RuntimeError("Missing required plugin file: " + name)
        if container_mode:
            build_container(plugin, Path(temporary), wordpress_image, composer_phar, composer_sha256)
        else:
            env = dict(os.environ, COMPOSER_NO_INTERACTION="1")
            subprocess.run([composer, "validate", "--no-check-publish", "--no-interaction",
                            "--no-scripts", "--no-plugins"], cwd=plugin, env=env, check=True)
            subprocess.run([composer, "install", "--no-dev", "--no-interaction",
                            "--no-scripts", "--no-plugins", "--prefer-dist",
                            "--optimize-autoloader"], cwd=plugin, env=env, check=True)
        if not (plugin / "vendor/autoload.php").is_file():
            raise RuntimeError("Composer did not produce vendor/autoload.php")
        record = manifest(plugin, commit)
        if not container_mode:
            for path in sorted(plugin.rglob("*.php")):
                subprocess.run([php, "-l", str(path)], stdout=subprocess.DEVNULL, check=True)
            if manifest(plugin, commit) != record:
                raise RuntimeError("Plugin files changed during PHP syntax checks")
        output.mkdir(mode=0o700)
        plugin.rename(output / "plugin")
        (output / "manifest.json").write_text(json.dumps(record, indent=2) + "\n")
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True,
                        help="New directory outside the checkout; never an active plugin directory")
    parser.add_argument("--update-from-origin", action="store_true",
                        help="Fast-forward the clean development branch and update pinned submodules before building")
    parser.add_argument("--wordpress-image", help="Immutable Docker image ID of the target WordPress PHP image")
    parser.add_argument("--composer-phar", type=Path, help="Trusted Composer PHAR for containerized build")
    parser.add_argument("--composer-sha256", help="Independently verified SHA-256 of the Composer PHAR")
    args = parser.parse_args()
    if any((args.wordpress_image, args.composer_phar, args.composer_sha256)) and not all(
            (args.wordpress_image, args.composer_phar, args.composer_sha256)):
        parser.error("--wordpress-image, --composer-phar and --composer-sha256 must be supplied together")
    commit = build(args.checkout, args.output, update=args.update_from_origin,
                   wordpress_image=args.wordpress_image, composer_phar=args.composer_phar,
                   composer_sha256=args.composer_sha256)
    print("Prepared release for commit " + commit + " in " + str(args.output))
    print("Not deployed; retain the manifest and verify the release before installation.")


if __name__ == "__main__":
    main()
