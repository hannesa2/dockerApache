#!/usr/bin/env python3
"""Prepare an incomplete, non-deployable genealogy WordPress file copy."""

from pathlib import Path
import re
import shutil
import stat
import tempfile


ROOT_FILES = re.compile(r"(?:index|xmlrpc|wp-[a-z0-9-]+)\.php|license\.txt|readme\.html")


def copy_tree(source, destination, excluded_names=frozenset()):
    if source.is_symlink() or not source.is_dir():
        raise RuntimeError("Expected a non-symlink source directory: " + str(source))
    destination.mkdir()
    for entry in sorted(source.iterdir()):
        info = entry.lstat()
        target = destination / entry.name
        if entry.name in excluded_names:
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("Unsupported excluded file or symlink: " + str(entry))
            continue
        if stat.S_ISDIR(info.st_mode):
            copy_tree(entry, target, excluded_names)
        elif stat.S_ISREG(info.st_mode):
            with entry.open("rb") as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            shutil.copystat(entry, target)
        else:
            raise RuntimeError("Unsupported source file or symlink: " + str(entry))


def assemble(source, output):
    source = Path(source)
    if source.is_symlink():
        raise RuntimeError("Source must not be a symlink")
    source = source.resolve(strict=True)
    requested = Path(output).absolute()
    if requested.exists() or requested.is_symlink():
        raise RuntimeError("Output already exists")
    output = requested.parent.resolve(strict=True) / requested.name
    if source.is_relative_to(output) or output.is_relative_to(source):
        raise RuntimeError("Source and destination must be separate")
    if not (source / "wp-includes/version.php").is_file():
        raise RuntimeError("Source is not a WordPress installation")
    uploads = source / "wp-content/uploads"
    if (source / "wp-content").is_symlink():
        raise RuntimeError("Source wp-content must not be a symlink")
    with tempfile.TemporaryDirectory(prefix=".genealogie-copy-", dir=output.parent) as tmp:
        root = Path(tmp) / "wordpress"
        root.mkdir()
        for directory in ("wp-admin", "wp-includes"):
            copy_tree(source / directory, root / directory)
        for entry in sorted(source.iterdir()):
            if ROOT_FILES.fullmatch(entry.name) and entry.name != "wp-config.php":
                info = entry.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise RuntimeError("Unsupported WordPress core file: " + str(entry))
                with entry.open("rb") as src, (root / entry.name).open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                shutil.copystat(entry, root / entry.name)
        (root / "wp-content").mkdir()
        copy_tree(uploads, root / "wp-content/uploads", frozenset({".htaccess", ".user.ini"}))
        # Refuse to overwrite even an empty directory created by another process.
        output.mkdir(mode=0o700)
        root.rename(output / "wordpress")
    return output / "wordpress"
