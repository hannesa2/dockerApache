#!/usr/bin/env python3
"""Import verified private genealogy lineages into active Certbot renewal state."""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat


ROOT = Path(__file__).resolve().parent
STAGE_SPEC = importlib.util.spec_from_file_location(
    "genealogy_certificate_stage", ROOT / "stage-genealogie-certificates.py")
STAGE = importlib.util.module_from_spec(STAGE_SPEC)
STAGE_SPEC.loader.exec_module(STAGE)
CERTS = STAGE.CERTS
PREPARE = STAGE.PREPARE
CANDIDATE = STAGE.CANDIDATE
CONFIG = CERTS.CONFIG
STATE = CERTS.STATE / "genealogy-import"
JOURNAL = STATE / "import-journal.json"


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(root):
    for directory, dirs, files in os.walk(root, topdown=False, followlinks=False):
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        sync_directory(Path(directory))


def path_digest(path):
    if path.is_symlink():
        raise RuntimeError("Unexpected symlink in certificate import: " + str(path))
    digest = hashlib.sha256()
    if path.is_dir():
        allowed_root = STATE / "incoming"
        if not path.is_relative_to(allowed_root):
            allowed_root = CONFIG
        allowed_root = allowed_root.resolve(strict=True)
        paths = sorted(path.rglob("*"), key=lambda item: item.relative_to(path).as_posix())
        for item in paths:
            relative = item.relative_to(path).as_posix().encode()
            info = item.lstat()
            if stat.S_ISDIR(info.st_mode):
                kind, value = b"D", b""
            elif stat.S_ISLNK(info.st_mode):
                kind, value = b"L", os.readlink(item).encode()
                try:
                    target = item.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise RuntimeError("Invalid imported certificate symlink: " + str(item)) from error
                if not target.is_file() or not target.is_relative_to(allowed_root):
                    raise RuntimeError("Imported certificate symlink escapes its state tree: "
                                       + str(item))
            elif stat.S_ISREG(info.st_mode):
                kind = b"F"
                file_digest = hashlib.sha256()
                fd = os.open(item, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    before = os.fstat(fd)
                    if (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino):
                        raise RuntimeError("Imported certificate changed while hashing: " + str(item))
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            file_digest.update(block)
                finally:
                    os.close(fd)
                value = file_digest.digest()
            else:
                raise RuntimeError("Unsupported imported certificate entry: " + str(item))
            for field in (relative, kind, str(stat.S_IMODE(info.st_mode)).encode(), value):
                digest.update(len(field).to_bytes(8, "big"))
                digest.update(field)
    elif path.is_file():
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    else:
        raise RuntimeError("Missing or unsupported imported certificate path: " + str(path))
    return digest.hexdigest()


def ensure_plain_directory(path):
    if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path:
        raise RuntimeError("Missing or unsafe certificate directory: " + str(path))


def existing_names():
    renewal = CONFIG / "renewal"
    if renewal.is_symlink() or not renewal.is_dir():
        raise RuntimeError("Active Certbot renewal directory is missing or unsafe")
    files = list(renewal.iterdir())
    if any(path.is_symlink() or not path.is_file() or path.suffix != ".conf" for path in files):
        raise RuntimeError("Unexpected entry in active Certbot renewal directory")
    return {path.stem for path in files}


def stage_import():
    if JOURNAL.exists() or JOURNAL.is_symlink():
        raise RuntimeError("Previous certificate import requires recovery first")
    STAGE.verify_staged()
    ensure_plain_directory(CONFIG)
    if STATE.exists() or STATE.is_symlink():
        raise RuntimeError("Certificate import staging already exists; inspect before retrying")
    expected = STAGE.expected_lineages()
    new_names = set(PREPARE.DOMAINS)
    if existing_names() != set(CERTS.LINEAGES) | set(CERTS.MIRRORS):
        raise RuntimeError("Active certificate lineage set changed; inspect before importing")
    source = CANDIDATE / "etc"
    account_names = STAGE.account_ids(PREPARE.BOOTSTRAP / "etc")
    candidate_accounts = source / "accounts/acme-v02.api.letsencrypt.org/directory"
    active_accounts = STAGE.account_directory(CONFIG)
    ensure_plain_directory(active_accounts)
    for account in account_names:
        if (active_accounts / account).exists() or (active_accounts / account).is_symlink():
            raise RuntimeError("ACME account collision in active state: " + account)

    STATE.mkdir(mode=0o700)
    incoming = STATE / "incoming"
    incoming.mkdir(mode=0o700)
    for account in sorted(account_names):
        source_account = candidate_accounts / account
        STAGE.copy_tree(source_account, incoming / "accounts" / account)
    for name in sorted(new_names):
        shutil.copytree(source / "archive" / name, incoming / "archive" / name,
                        symlinks=True)
        shutil.copytree(source / "live" / name, incoming / "live" / name,
                        symlinks=True)
        renewal = incoming / "renewal" / (name + ".conf")
        renewal.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / "renewal" / (name + ".conf"), renewal)
        STAGE.relocate_renewal(renewal, source, CONFIG)

    STAGE.check_tree(incoming)
    for name in new_names:
        CERTS.validate_certificate(incoming, name, expected[name])
    report = {
        "status": "verified-import-staged",
        "active_sha256": STAGE.tree_digest(CONFIG),
        "candidate_sha256": STAGE.tree_digest(source),
        "lineages": sorted(expected),
        "accounts": sorted(account_names),
        "incoming_sha256": STAGE.tree_digest(incoming),
        "imported": False,
    }
    with (STATE / "report.json").open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    print("Certificate lineages staged for import; active Certbot state is unchanged.")


def verify_staged_import():
    ensure_plain_directory(STATE)
    report_path = STATE / "report.json"
    if report_path.is_symlink() or not report_path.is_file():
        raise RuntimeError("Certificate import staging has no completed report")
    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Invalid certificate import report") from error
    expected = STAGE.expected_lineages()
    incoming = STATE / "incoming"
    if (report != {
            "status": "verified-import-staged",
            "active_sha256": STAGE.tree_digest(CONFIG),
            "candidate_sha256": STAGE.tree_digest(CANDIDATE / "etc"),
            "lineages": sorted(expected),
            "accounts": sorted(STAGE.account_ids(PREPARE.BOOTSTRAP / "etc")),
            "incoming_sha256": STAGE.tree_digest(incoming),
            "imported": False,
    } or existing_names() != set(CERTS.LINEAGES) | set(CERTS.MIRRORS)):
        raise RuntimeError("Certificate import staging or active baseline changed")
    STAGE.inspect_candidate(CANDIDATE / "etc", set(expected))


def recover_import():
    if not JOURNAL.exists() and not JOURNAL.is_symlink():
        return
    if JOURNAL.is_symlink() or not JOURNAL.is_file():
        raise RuntimeError("Certificate import journal is unsafe; recover manually")
    try:
        journal = json.loads(JOURNAL.read_text())
        report = json.loads((STATE / "report.json").read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Certificate import journal/report is invalid; recover manually") from error
    if (not isinstance(journal, dict) or journal.get("status") != "in-progress"
            or not isinstance(journal.get("entries"), list)
            or not isinstance(report, dict)):
        raise RuntimeError("Certificate import journal is malformed; recover manually")
    if report.get("status") == "imported-not-deployed" and report.get("imported") is True:
        if (STAGE.tree_digest(CONFIG) != report.get("active_sha256_after")
                or existing_names() != set(STAGE.expected_lineages())):
            raise RuntimeError("Imported certificate state changed; recover manually")
        CERTS.validate()
        STAGE.inspect_candidate(CONFIG, set(STAGE.expected_lineages()))
        JOURNAL.unlink()
        sync_directory(STATE)
        print("Recovered completed certificate import journal.")
        return
    incoming = STATE / "incoming"
    checked = []
    for entry in reversed(journal["entries"]):
        if (not isinstance(entry, dict)
                or set(entry) != {"staged", "destination", "sha256"}
                or not isinstance(entry["staged"], str)
                or not isinstance(entry["destination"], str)
                or not isinstance(entry["sha256"], str)):
            raise RuntimeError("Certificate import journal entry is invalid; recover manually")
        staged_relative = Path(entry["staged"])
        destination_relative = Path(entry["destination"])
        if (staged_relative.is_absolute() or destination_relative.is_absolute()
                or ".." in staged_relative.parts or ".." in destination_relative.parts):
            raise RuntimeError("Certificate import journal path is unsafe; recover manually")
        staged = incoming / staged_relative
        destination = CONFIG / destination_relative
        if destination.exists() or destination.is_symlink():
            if destination.is_symlink() or path_digest(destination) != entry["sha256"]:
                raise RuntimeError("Imported certificate differs from recovery journal: "
                                   + str(destination))
            if staged.exists() or staged.is_symlink():
                raise RuntimeError("Both staged and active certificate paths exist: "
                                   + str(destination))
            staged.parent.mkdir(parents=True, exist_ok=True)
            os.rename(destination, staged)
            sync_directory(destination.parent)
            sync_directory(staged.parent)
        checked.append((staged, entry["sha256"]))
    for staged, expected_digest in checked:
        if not staged.exists() or staged.is_symlink() or path_digest(staged) != expected_digest:
            raise RuntimeError("Certificate import path is missing or changed; recover manually")
    JOURNAL.unlink()
    sync_directory(STATE)
    print("Rolled back interrupted certificate import; active Certbot state is restored.")


def activate_import():
    recover_import()
    if JOURNAL.exists():
        return
    report_file = STATE / "report.json"
    if report_file.is_file() and not report_file.is_symlink():
        report = json.loads(report_file.read_text())
        if report.get("status") == "imported-not-deployed" and report.get("imported") is True:
            if (STAGE.tree_digest(CONFIG) != report.get("active_sha256_after")
                    or existing_names() != set(STAGE.expected_lineages())):
                raise RuntimeError("Previously imported certificate state changed")
            CERTS.validate()
            STAGE.inspect_candidate(CONFIG, set(STAGE.expected_lineages()))
            print("Genealogy certificates are already imported; nothing changed.")
            return
    verify_staged_import()
    incoming = STATE / "incoming"
    active_accounts = STAGE.account_directory(CONFIG)
    destinations = []
    for account in sorted(STAGE.account_ids(PREPARE.BOOTSTRAP / "etc")):
        destinations.append((incoming / "accounts" / account,
                             active_accounts / account))
    for name in sorted(PREPARE.DOMAINS):
        destinations.extend((
            (incoming / "archive" / name, CONFIG / "archive" / name),
            (incoming / "live" / name, CONFIG / "live" / name),
            (incoming / "renewal" / (name + ".conf"),
             CONFIG / "renewal" / (name + ".conf")),
        ))
    for source, destination in destinations:
        if destination.exists() or destination.is_symlink():
            raise RuntimeError("Certificate import destination already exists: " + str(destination))

    journal = {
        "status": "in-progress",
        "entries": [
            {"staged": str(source.relative_to(incoming)),
             "destination": str(destination.relative_to(CONFIG)),
             "sha256": path_digest(source)}
            for source, destination in destinations
        ],
    }
    sync_tree(incoming)
    journal_temporary = JOURNAL.with_suffix(".json.tmp")
    if journal_temporary.exists() or journal_temporary.is_symlink():
        if journal_temporary.is_symlink() or not journal_temporary.is_file():
            raise RuntimeError("Unsafe temporary certificate import journal")
        journal_temporary.unlink()
        sync_directory(STATE)
    with journal_temporary.open("x") as stream:
        json.dump(journal, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(journal_temporary, JOURNAL)
    sync_directory(STATE)
    try:
        for source, destination in destinations:
            os.rename(source, destination)
            sync_directory(source.parent)
            sync_directory(destination.parent)
        CERTS.validate()
        STAGE.inspect_candidate(CONFIG, set(STAGE.expected_lineages()))
        if {path.stem for path in (CONFIG / "renewal").glob("*.conf")} != set(
                STAGE.expected_lineages()):
            raise RuntimeError("Active Certbot lineage set differs after import")
    except BaseException:
        recover_import()
        raise

    report_path = STATE / "report.json"
    report = json.loads(report_path.read_text())
    report["status"] = "imported-not-deployed"
    report["imported"] = True
    report["active_sha256_after"] = STAGE.tree_digest(CONFIG)
    temporary = report_path.with_suffix(".json.tmp")
    if temporary.exists() or temporary.is_symlink():
        if temporary.is_symlink() or not temporary.is_file():
            raise RuntimeError("Unsafe temporary certificate import report")
        temporary.unlink()
        sync_directory(STATE)
    try:
        with temporary.open("x") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, report_path)
        sync_directory(STATE)
        JOURNAL.unlink()
        sync_directory(STATE)
    finally:
        temporary.unlink(missing_ok=True)
    print("Genealogy certificates imported into Certbot renewal state; no served "
          "certificates, vhosts, Apache or mac2016 were changed.")


def verify_recovery_controller():
    names = ("renew-beelink-certificates.py", "prepare-genealogie-certificates.py",
             "stage-genealogie-certificates.py", "import-genealogie-certificates.py")
    directory = CERTS.IMPORT_HELPERS
    for path in (directory, CERTS.INSTALLED, *(directory / name for name in names)):
        info = path.lstat()
        expected = stat.S_ISDIR(info.st_mode) if path == directory else stat.S_ISREG(info.st_mode)
        if not expected or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe installed certificate recovery component: " + str(path))
    for name in names:
        source = ROOT / name
        if source.is_symlink() or not source.is_file() or source.read_bytes() != (
                directory / name).read_bytes():
            raise RuntimeError("Certificate recovery helper differs from import: " + name)
    if CERTS.INSTALLED.read_bytes() != (directory / names[0]).read_bytes():
        raise RuntimeError("Installed renewal controller differs from recovery helpers")


def interrupted(signum, frame):
    raise SystemExit("Certificate import interrupted: " + str(signum))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--stage-import", action="store_true")
    action.add_argument("--import-verified", action="store_true")
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupted)
    CERTS.guard()
    with CERTS.LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.stage_import:
            stage_import()
        else:
            verify_recovery_controller()
            activate_import()


if __name__ == "__main__":
    main()
