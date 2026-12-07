#!/usr/bin/env python3
"""Fingerprint genealogy snapshot trees without following symlinks."""

import hashlib
import json
import os
from pathlib import Path
import stat


def snapshot_site_path(snapshot, candidates):
    """Choose one known snapshot layout without accepting symlinked paths."""
    snapshot = Path(snapshot)
    found = []
    for candidate in candidates:
        candidate = Path(candidate)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise ValueError("Snapshot site paths must be relative")
        current = snapshot
        for part in candidate.parts:
            current /= part
            if current.is_symlink():
                raise RuntimeError("Symlink in genealogy snapshot: " + str(current))
            if not current.exists():
                break
            if not current.is_dir():
                raise RuntimeError("Non-directory in genealogy snapshot site path: " + str(current))
        else:
            found.append(candidate)
    if len(found) != 1:
        raise RuntimeError("Expected exactly one recognized genealogy snapshot site")
    return found[0]


def tree_manifest(root, *, allowed_root_symlink=None):
    root = Path(root)
    try:
        root_info = root.lstat()
    except FileNotFoundError as error:
        raise RuntimeError("Snapshot tree root is missing: " + str(root)) from error
    if not stat.S_ISDIR(root_info.st_mode):
        raise RuntimeError("Snapshot tree root must be a non-symlink directory: " + str(root))
    entries = []
    checked_directories = {}
    checked_files = {}
    checked_links = {}

    def directory_state(info):
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)

    def fail_walk(error):
        raise error

    for directory, directories, files in os.walk(root, followlinks=False, onerror=fail_walk):
        parent = Path(directory)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError("Directory changed while hashing: " + str(parent))
        if parent == root and directory_state(info) != directory_state(root_info):
            raise RuntimeError("Snapshot tree root changed while hashing: " + str(root))
        checked_directories[parent] = directory_state(info)
        directories.sort()
        files.sort()
        for name in directories:
            path = parent / name
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise RuntimeError("Unsupported directory or symlink: " + str(path))
            entries.append({"path": path.relative_to(root).as_posix(), "type": "directory"})
        for name in files:
            path = parent / name
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode) and parent == root
                    and allowed_root_symlink is not None
                    and name == allowed_root_symlink[0]
                    and os.readlink(path) == allowed_root_symlink[1]):
                checked_links[path] = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                entries.append({"path": name, "type": "symlink", "target": allowed_root_symlink[1]})
                continue
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("Unsupported file or symlink: " + str(path))
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or (before.st_dev, before.st_ino) != (
                        info.st_dev, info.st_ino):
                    raise RuntimeError("File changed before hashing: " + str(path))
                digest = hashlib.sha256()
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                after = os.fstat(fd)
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                        after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise RuntimeError("File changed while hashing: " + str(path))
            finally:
                os.close(fd)
            checked_files[path] = (after.st_dev, after.st_ino, after.st_size,
                                   after.st_mtime_ns, after.st_ctime_ns)
            entries.append({"path": path.relative_to(root).as_posix(), "type": "file",
                            "size": before.st_size, "sha256": digest.hexdigest()})
    for path, before in checked_files.items():
        try:
            after = path.lstat()
        except FileNotFoundError as error:
            raise RuntimeError("File disappeared while hashing: " + str(path)) from error
        if (not stat.S_ISREG(after.st_mode)
                or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                    after.st_ctime_ns) != before):
            raise RuntimeError("File changed while hashing: " + str(path))
    for path, before in checked_links.items():
        after = path.lstat()
        if (not stat.S_ISLNK(after.st_mode)
                or (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns) != before
                or os.readlink(path) != allowed_root_symlink[1]):
            raise RuntimeError("Symlink changed while hashing: " + str(path))
    for directory, before in checked_directories.items():
        try:
            after = directory.lstat()
        except FileNotFoundError as error:
            raise RuntimeError("Directory disappeared while hashing: " + str(directory)) from error
        if not stat.S_ISDIR(after.st_mode) or directory_state(after) != before:
            raise RuntimeError("Directory changed while hashing: " + str(directory))
    return sorted(entries, key=lambda entry: entry["path"])


def tree_digest(root):
    data = json.dumps(tree_manifest(root), ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")).encode("ascii")
    return hashlib.sha256(data).hexdigest()
