#!/usr/bin/env python3
"""Verify and stage a genealogy snapshot without modifying a running site."""

import argparse
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "genealogie_copy", ROOT / "monitoring/genealogie-copy-files.py")
COPY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(COPY)
TREE_SPEC = importlib.util.spec_from_file_location(
    "genealogie_snapshot_tree", Path(__file__).with_name("genealogie-snapshot-tree.py"))
TREE = importlib.util.module_from_spec(TREE_SPEC)
TREE_SPEC.loader.exec_module(TREE)
tree_manifest = TREE.tree_manifest
HISTORY = Path("/datenBackup/genealogie-wordpress-root/backintime/beelink/root/1")
RESTORES = Path("/daten/beelink-runtime/wordpress/genealogie-restore-private")
RECORDS = Path("/var/lib/owncloud-backintime/genealogy-verified")
SITE_PATH = Path("backup/daten/beelink-runtime/wordpress/www/genealogie/wordpress")
ISOLATED_SITE_PATH = Path(
    "backup/daten/beelink-runtime/wordpress/genealogie-isolated/site/wordpress")
DUMP_PATH = Path("backup/daten/beelink-backups/backintime-genealogie")
LOCK = Path("/run/lock/owncloud-backintime-online.lock")
SID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{3}")
UUIDS = {
    "/daten": "c0c42461-ae4c-4edb-a993-bba94a05ed6c",
    "/datenBackup": "fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1",
}


def guard():
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    for mount, uuid in UUIDS.items():
        actual = subprocess.check_output(
            ["findmnt", "-rn", "-M", mount, "-t", "ext4", "-o", "UUID"],
            text=True).strip()
        if actual != uuid:
            raise RuntimeError("Unexpected or missing filesystem: " + mount)
    for path in (HISTORY, RESTORES.parent):
        if path.is_symlink() or path.resolve(strict=True) != path:
            raise RuntimeError("Unexpected or symlinked path: " + str(path))
    runtime = Path("/daten/beelink-runtime")
    if runtime.is_symlink() or runtime.stat().st_uid != 0 or runtime.stat().st_mode & 0o077:
        raise RuntimeError("Runtime must be private and root-owned")


def checked_path(snapshot, relative, directory=False):
    current = snapshot
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise RuntimeError("Symlink in snapshot path: " + str(current))
    if not (current.is_dir() if directory else current.is_file()):
        raise RuntimeError("Snapshot content missing: " + str(current))
    return current


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_managed_record(snapshot_id, site, digest, captured, *, required=False):
    if RECORDS.is_symlink():
        raise RuntimeError("Genealogy verification records directory is a symlink")
    if not RECORDS.exists():
        if required:
            raise RuntimeError("Snapshot has no managed site fingerprint")
        print("WARNING: Snapshot has no managed site fingerprint; file integrity since capture "
              "cannot be checked.", file=sys.stderr)
        return
    info = RECORDS.stat()
    if not RECORDS.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError("Genealogy verification records directory is not private")
    path = RECORDS / (snapshot_id + ".json")
    if path.is_symlink():
        raise RuntimeError("Genealogy verification record is a symlink")
    if not path.exists():
        if required:
            raise RuntimeError("Snapshot has no managed site fingerprint")
        print("WARNING: Snapshot has no managed site fingerprint; file integrity since capture "
              "cannot be checked.", file=sys.stderr)
        return
    if not path.is_file():
        raise RuntimeError("Genealogy verification record is not a regular file")
    try:
        record = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Invalid genealogy verification record") from error
    expected = {"snapshot": snapshot_id, "captured": captured, "dump_sha256": digest,
                "site_sha256": TREE.tree_digest(site),
                "consistency": "online-files-and-db-may-differ"}
    if record != expected:
        raise RuntimeError("Genealogy snapshot differs from its managed verification record")


def verify(snapshot_id, *, require_managed=False):
    if not SID.fullmatch(snapshot_id):
        raise ValueError("Invalid snapshot ID")
    snapshot = HISTORY / snapshot_id
    if (snapshot.is_symlink() or not snapshot.is_dir()
            or (snapshot / "failed").exists() or (snapshot / "failed").is_symlink()):
        raise RuntimeError("Snapshot missing, unsafe or incomplete")
    site_path = TREE.snapshot_site_path(snapshot, (SITE_PATH, ISOLATED_SITE_PATH))
    site = checked_path(snapshot, site_path, directory=True)
    checked_path(snapshot, site_path / "wp-config.php")
    checked_path(snapshot, site_path / "wp-content/uploads", directory=True)
    dump = checked_path(snapshot, DUMP_PATH / "wordpress_genealogie.sql.gz")
    digest_file = checked_path(snapshot, DUMP_PATH / "wordpress_genealogie.sql.gz.sha256")
    timestamp = checked_path(snapshot, DUMP_PATH / "captured-at").read_text().strip()
    captured = dt.datetime.fromisoformat(timestamp)
    if captured.tzinfo is None or captured.utcoffset() is None:
        raise RuntimeError("Snapshot capture time has no timezone")
    fields = digest_file.read_text().split()
    if not fields or not re.fullmatch(r"[a-f0-9]{64}", fields[0]):
        raise RuntimeError("Invalid database checksum")
    actual = checksum(dump)
    if actual != fields[0]:
        raise RuntimeError("Database checksum mismatch")
    with gzip.open(dump, "rb") as stream:
        while stream.read(1024 * 1024):
            pass
    check_managed_record(snapshot_id, site, actual, timestamp, required=require_managed)
    return snapshot, site, dump, actual, timestamp


def check_restore_directory():
    if RESTORES.is_symlink():
        raise RuntimeError("Restore staging directory must not be a symlink")
    if (not RESTORES.is_dir() or RESTORES.resolve() != RESTORES or RESTORES.stat().st_uid != 0
            or RESTORES.stat().st_mode & 0o077):
        raise RuntimeError("Restore staging directory must be root-private")


def prepare_directory():
    if RESTORES.is_symlink():
        raise RuntimeError("Restore staging directory must not be a symlink")
    RESTORES.mkdir(mode=0o700, exist_ok=True)
    check_restore_directory()


def check_staged_directory(output):
    if (output.is_symlink() or not output.is_dir() or output.resolve() != output
            or output.stat().st_uid != 0 or output.stat().st_mode & 0o077):
        raise RuntimeError("Staged restore directory is missing or unsafe")


def stage(snapshot_id, *, require_managed=False):
    snapshot, site, dump, digest, captured = verify(snapshot_id, require_managed=require_managed)
    prepare_directory()
    output = RESTORES / snapshot_id
    output.mkdir(mode=0o700)
    COPY.copy_tree(site, output / "wordpress")
    staged_manifest = tree_manifest(output / "wordpress")
    if tree_manifest(site) != staged_manifest:
        raise RuntimeError("Staged site differs from the snapshot; inspect before retrying")
    check_managed_record(snapshot_id, site, digest, captured, required=require_managed)
    saved = output / "wordpress_genealogie.sql.gz"
    with dump.open("rb") as src, saved.open("xb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
    if checksum(saved) != digest:
        raise RuntimeError("Staged database dump differs from verified snapshot")
    if require_managed:
        check_managed_record(snapshot_id, site, digest, captured, required=True)
    (output / "site-manifest.json").write_text(
        json.dumps(staged_manifest, ensure_ascii=True, indent=2) + "\n")
    (output / "restore-report.json").write_text(json.dumps({
        "snapshot": str(snapshot),
        "captured": captured,
        "database_sha256": digest,
        "site_manifest": "site-manifest.json",
        "consistency": "online-files-and-db-may-differ",
        "status": "staged-only",
    }, indent=2) + "\n")
    print("Verified and staged snapshot at " + str(output))
    print("No files or databases were restored; snapshot was captured online.")


def verify_staged(snapshot_id, *, require_managed=False):
    snapshot, site, _, digest, captured = verify(snapshot_id, require_managed=require_managed)
    check_restore_directory()
    output = RESTORES / snapshot_id
    check_staged_directory(output)
    staged_site = checked_path(output, Path("wordpress"), directory=True)
    staged_dump = checked_path(output, Path("wordpress_genealogie.sql.gz"))
    report_file = checked_path(output, Path("restore-report.json"))
    manifest_file = checked_path(output, Path("site-manifest.json"))
    report = json.loads(report_file.read_text())
    if report != {
            "snapshot": str(snapshot),
            "captured": captured,
            "database_sha256": digest,
            "site_manifest": "site-manifest.json",
            "consistency": "online-files-and-db-may-differ",
            "status": "staged-only",
    }:
        raise RuntimeError("Staged restore report differs from the verified snapshot")
    if checksum(staged_dump) != digest:
        raise RuntimeError("Staged database dump differs from the snapshot")
    manifest = json.loads(manifest_file.read_text())
    if tree_manifest(staged_site) != manifest or tree_manifest(site) != manifest:
        raise RuntimeError("Staged site or manifest differs from the snapshot")
    check_managed_record(snapshot_id, site, digest, captured, required=require_managed)
    print("Staged site and database match the snapshot; no restore was performed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="Back In Time snapshot ID")
    parser.add_argument("--verify-staged", action="store_true",
                        help="Recheck an existing staged copy instead of creating one")
    parser.add_argument("--require-managed", action="store_true",
                        help="Reject snapshots without a managed site fingerprint")
    args = parser.parse_args()
    os.umask(0o077)
    guard()
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.verify_staged:
            verify_staged(args.snapshot, require_managed=args.require_managed)
        else:
            stage(args.snapshot, require_managed=args.require_managed)


if __name__ == "__main__":
    main()
