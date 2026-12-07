#!/usr/bin/env python3
"""Enable the isolated genealogy sync inside the existing 03:05 Apache job."""

import ast
import fcntl
import importlib.util
import os
from pathlib import Path
import socket
import stat
import tempfile


CONTROLLER = Path("/usr/local/libexec/beelink-jobs/beelink-jobs.py")
STATUS = Path("/usr/local/bin/beelink-job-status")
FUNCTION = '''def genealogy_mirror():
    import stat
    marker = STATE / "genealogie-mirror-enabled"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Unsafe genealogy mirror enable marker")
    remote("/usr/bin/python3 /Users/hannes/bin/sync-genealogie-mirror.py")
'''


def migrated(text):
    tree = ast.parse(text)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    execute = functions["execute"]
    branch = next(node for node in ast.walk(execute)
                  if isinstance(node, ast.If) and ast.unparse(node.test) == "job == 'apache'")
    body = [ast.unparse(node) for node in branch.body]
    allowed = [["wordpress()"], ["wordpress()", "genealogy_mirror()"],
               ["wordpress()", "if genealogy_mirror_enabled():\n    genealogy_mirror()"]]
    if body not in allowed:
        raise RuntimeError("Unexpected Apache job body; refusing to change other jobs")
    lines = text.splitlines(keepends=True)
    if body == ["wordpress()"]:
        lines.insert(branch.body[0].end_lineno, "        genealogy_mirror()\n")
    updated = "".join(lines)
    tree = ast.parse(updated)
    previous = next((node for node in tree.body
                     if isinstance(node, ast.FunctionDef) and node.name == "genealogy_mirror"), None)
    lines = updated.splitlines(keepends=True)
    if previous is None:
        execute = next(node for node in tree.body
                       if isinstance(node, ast.FunctionDef) and node.name == "execute")
        lines.insert(execute.lineno - 1, FUNCTION + "\n\n")
    else:
        lines[previous.lineno - 1:previous.end_lineno] = [FUNCTION]
    updated = "".join(lines)
    compile(updated, "<updated-beelink-jobs>", "exec")
    return updated


def checked(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Unsafe installed controller: " + str(path))
    return path.read_text(), stat.S_IMODE(info.st_mode)


def replace(path, text, mode):
    fd, filename = tempfile.mkstemp(prefix=".genealogie-sync-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def enable():
    original, mode = checked(CONTROLLER)
    status_original, status_mode = checked(STATUS)
    updated = migrated(original)
    status_updated = migrated(status_original)
    spec = importlib.util.spec_from_file_location("installed_beelink_jobs", CONTROLLER)
    jobs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(jobs)
    jobs.guard()
    with jobs.LIFECYCLE_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if checked(CONTROLLER)[0] != original or checked(STATUS)[0] != status_original:
            raise RuntimeError("Controllers changed during activation")
        jobs.run("systemctl", "is-active", "--quiet", "beelink-job-apache.timer")
        marker = jobs.STATE / "genealogie-mirror-enabled"
        if marker.exists() or marker.is_symlink():
            checked(marker)
        jobs.remote("/usr/bin/python3 /Users/hannes/bin/sync-genealogie-mirror.py")
        for path, text in ((CONTROLLER, original), (STATUS, status_original)):
            backup = path.with_name(path.name + ".before-genealogie-sync")
            if not backup.exists():
                fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(text)
        try:
            replace(CONTROLLER, updated, mode)
            replace(STATUS, status_updated, status_mode)
            if not marker.exists():
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
                os.fchmod(fd, 0o644)
                os.fsync(fd)
                os.close(fd)
        except BaseException:
            replace(CONTROLLER, original, mode)
            replace(STATUS, status_original, status_mode)
            raise
        jobs.run("systemctl", "list-timers", "beelink-job-apache.timer", "--no-pager")
    print("Genealogy standby refreshed and enabled in the daily 03:05 Apache mirror job.")


if __name__ == "__main__":
    os.umask(0o077)
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    enable()
