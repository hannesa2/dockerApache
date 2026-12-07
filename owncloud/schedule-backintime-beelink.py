#!/usr/bin/env python3
"""Schedule guarded online/final ownCloud snapshots and verified retention."""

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
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent
TREE_SPEC = importlib.util.spec_from_file_location(
    "genealogie_snapshot_tree", ROOT / "genealogie-snapshot-tree.py")
TREE = importlib.util.module_from_spec(TREE_SPEC)
TREE_SPEC.loader.exec_module(TREE)
INSTALL = Path("/usr/local/libexec/owncloud-backintime")
STATE = Path("/var/lib/owncloud-backintime")
HISTORY = Path("/datenBackup/owncloud-root/backintime/beelink/root/1")
STAGE = Path("/daten/beelink-backups/backintime-owncloud")
DEV_SITE = Path("/daten/beelink-runtime/wordpress/www/dev.mxtracks")
DEV_STAGE = Path("/daten/beelink-backups/backintime-dev-wordpress")
DEV_HISTORY = Path("/datenBackup/dev-wordpress-root/backintime/beelink/root/1")
GENEALOGY_SITE = Path("/daten/beelink-runtime/wordpress/www/genealogie")
GENEALOGY_ISOLATED_SITE = Path("/daten/beelink-runtime/wordpress/genealogie-isolated/site")
GENEALOGY_STAGE = Path("/daten/beelink-backups/backintime-genealogie")
GENEALOGY_HISTORY = Path("/datenBackup/genealogie-wordpress-root/backintime/beelink/root/1")
GENEALOGY_ENABLED = Path("/daten/beelink-runtime/wordpress/genealogie-backup-enabled")
GENEALOGY_BLOCKED_ENABLED = Path(
    "/daten/beelink-runtime/wordpress/genealogie-blocked-backup-enabled")
GENEALOGY_ISOLATED_ENABLED = Path(
    "/daten/beelink-runtime/wordpress/genealogie-isolated-backup-enabled")
GENEALOGY_ISOLATED_BLOCKED_ENABLED = Path(
    "/daten/beelink-runtime/wordpress/genealogie-isolated-blocked-backup-enabled")
BACKUP_LOCK = Path("/run/lock/owncloud-backintime-online.lock")
GENEALOGY_LIFECYCLE_LOCK = Path("/run/lock/beelink-staging-control.lock")
GENEALOGY_PRIVATE_UNIT = "beelink-genealogie-private-blocked.service"
GENEALOGY_PRIVATE_UNIT_PATH = Path("/etc/systemd/system") / GENEALOGY_PRIVATE_UNIT
GENEALOGY_PRIVATE_UNIT_SOURCE = (
    Path("/usr/local/libexec/beelink-genealogie-private/monitoring") / GENEALOGY_PRIVATE_UNIT)
GENEALOGY_PRIVATE_STATE = Path("/run/beelink-genealogie-blocked.json")
GENEALOGY_PRIVATE_CONTAINER = "beelink-genealogie-apache-1"
SOURCES = (
    Path("/daten/beelink-runtime/rootfs/daten/owncloud/data"),
    Path("/daten/beelink-runtime/apps/owncloud/volume/apps"),
    Path("/daten/beelink-runtime/apps/owncloud/volume/config"),
    STAGE,
)
SID = re.compile(r"^\d{8}-\d{6}-\d{3}$")
RESERVE = 100 * 1024**3
PINNED = "20261126-063812-580"
RECIPIENT = "hannes.software@gmx.at"
MAIL_HELPERS = (
    Path(__file__).with_name("send-health-mail.py"),
    INSTALL / "send-health-mail.py",
    Path("/usr/local/libexec/beelink-jobs/send-health-mail.py"),
)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def send_status_mail(subject, body):
    for helper in MAIL_HELPERS:
        if helper.is_file():
            run("python3", str(helper), subject, RECIPIENT, input=body, text=True)
            return
    raise RuntimeError("Mail helper is unavailable: send-health-mail.py")


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def mounts():
    for path, uuid in (
        ("/daten", "c0c42461-ae4c-4edb-a993-bba94a05ed6c"),
        ("/datenBackup", "fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1"),
    ):
        os.listdir(path)
        if capture("findmnt", "-rn", "-M", path, "-t", "ext4", "-o", "UUID") != uuid:
            raise RuntimeError("Unexpected or missing encrypted filesystem: " + path)
    destination = HISTORY.parents[3]
    if destination.is_symlink() or destination.stat().st_uid != 0 or \
            destination.stat().st_mode & 0o077:
        raise RuntimeError("Backup destination is not root-private")


def snapshots():
    return sorted(path.name for path in HISTORY.iterdir()
                  if SID.fullmatch(path.name) and not path.is_symlink()
                  and path.is_dir() and not (path / "failed").exists())


def dump_hash(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def verify(sid, current=False):
    if not SID.fullmatch(sid):
        raise RuntimeError("Invalid snapshot ID")
    snapshot = HISTORY / sid
    if snapshot.is_symlink() or not snapshot.is_dir() or (snapshot / "failed").exists():
        raise RuntimeError("Invalid/failed snapshot: " + sid)
    backup = snapshot / "backup"
    for source in SOURCES:
        if not (backup / source.relative_to("/")).is_dir():
            raise RuntimeError("Snapshot missing source: " + str(source))
    for relative in (
        SOURCES[0] / ".ocdata", SOURCES[2] / "config.php",
        STAGE / "containers.json", STAGE / "images.json",
    ):
        if not (backup / relative.relative_to("/")).is_file():
            raise RuntimeError("Snapshot missing required file: " + str(relative))
    saved = backup / STAGE.relative_to("/")
    expected = (saved / "owncloud.dump.sha256").read_text().split()[0]
    if dump_hash(saved / "owncloud.dump") != expected:
        raise RuntimeError("Snapshot database checksum mismatch")
    if current and (
        (saved / "captured-at").read_bytes() != (STAGE / "captured-at").read_bytes()
        or dump_hash(STAGE / "owncloud.dump") != expected
    ):
        raise RuntimeError("Snapshot does not contain this run's database capture")
    return {"snapshot": sid, "captured": (saved / "captured-at").read_text().strip(),
            "verified": dt.datetime.now().astimezone().isoformat(),
            "dump_sha256": expected}


def capacity(baseline):
    """Conservative full-file delta estimate, not the existing hardlinked tree."""
    transferred = 0
    for source in SOURCES:
        previous = HISTORY / baseline / "backup" / source.relative_to("/")
        output = capture("rsync", "-an", "--stats", "--out-format=",
                         str(source) + "/", str(previous) + "/")
        match = re.search(r"Total transferred file size:\s*([\d,]+) bytes", output)
        if not match:
            raise RuntimeError("Cannot parse rsync space estimate")
        transferred += int(match[1].replace(",", ""))
    free = shutil.disk_usage(HISTORY).free
    needed = RESERVE + transferred * 3 // 2 + 1024**3
    print(f"Space: {free / 1024**3:.1f} GiB free; "
          f"{transferred / 1024**3:.1f} GiB estimated changed files; "
          "100 GiB safety reserve.", flush=True)
    if free < needed:
        raise RuntimeError("Insufficient free space; no maintenance or automatic emergency deletion")
    return transferred


def retained(ids):
    """Union of newest snapshots on 7 dates, 4 ISO weeks and 3 months."""
    keep = set()
    for limit, period in (
        (7, lambda day: day.date()),
        (4, lambda day: day.isocalendar()[:2]),
        (3, lambda day: (day.year, day.month)),
    ):
        seen = set()
        for sid in sorted(ids, reverse=True):
            day = dt.datetime.strptime(sid[:15], "%Y%m%d-%H%M%S")
            bucket = period(day)
            if bucket not in seen and len(seen) < limit:
                seen.add(bucket)
                keep.add(sid)
    return keep


def prune_locked():
    # Never remove a snapshot potentially being read by a restore rehearsal.
    if active("owncloud-full-restore-test.service"):
        print("Retention deferred: full restore rehearsal is active.", flush=True)
        return
    records = STATE / "verified"
    ids = [path.stem for path in records.glob("*.json")
           if SID.fullmatch(path.stem) and (HISTORY / path.stem).is_dir()]
    keep = retained(ids) | {PINNED}
    if not ids:
        raise RuntimeError("No verified consistent snapshots; refusing retention")
    newest = max(ids)
    verify(newest)
    obsolete = set(ids) - keep
    preliminary = STATE / "preliminary"
    obsolete.update(path.stem for path in preliminary.glob("*.json")
                    if SID.fullmatch(path.stem) and path.stem < newest
                    and path.stem not in keep)
    config = HISTORY / newest / "config"
    if not config.is_file():
        raise RuntimeError("Saved profile missing; retention refused")
    for sid in sorted(obsolete):
        path = HISTORY / sid
        if path.is_symlink():
            raise RuntimeError("Refusing symlink during retention")
        if path.exists():
            print("Removing managed obsolete snapshot: " + sid, flush=True)
            run("backintime", "--config", str(config), "--profile", "1",
                "remove", "--skip-confirmation", sid)
            if path.exists():
                raise RuntimeError("Back In Time did not remove snapshot: " + sid)
        for directory in (records, preliminary):
            (directory / (sid + ".json")).unlink(missing_ok=True)


def prune():
    with BACKUP_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prune_locked()


def run_phase(name, script, argument, seconds):
    run("systemd-run", "--wait", "--collect", "--unit=owncloud-backintime-" + name,
        "--property=RuntimeMaxSec=" + str(seconds), "--property=TimeoutStopSec=180s",
        "--property=KillMode=control-group", "--property=Nice=15",
        "--property=IOSchedulingClass=idle", str(INSTALL / script), argument)


def backup_dev():
    """Keep independently verified, online-only WordPress snapshots."""
    run_phase("dev-online-auto", "backup-dev-wordpress-beelink.sh", "--backup", 3600)
    last = DEV_HISTORY / "last_snapshot"
    if not last.is_symlink():
        raise RuntimeError("Dev WordPress last snapshot link missing")
    sid = os.readlink(last)
    if not SID.fullmatch(sid):
        raise RuntimeError("Invalid dev WordPress snapshot link")
    snapshot = DEV_HISTORY / sid
    saved = snapshot / "backup" / DEV_STAGE.relative_to("/")
    if snapshot.is_symlink() or not snapshot.is_dir() or (snapshot / "failed").exists() \
            or not (snapshot / "backup" / DEV_SITE.relative_to("/") /
                    "wordpress/wp-config.php").is_file():
        raise RuntimeError("Dev WordPress snapshot incomplete")
    expected = (saved / "wordpress.sql.gz.sha256").read_text().split()[0]
    if dump_hash(saved / "wordpress.sql.gz") != expected or \
            dump_hash(DEV_STAGE / "wordpress.sql.gz") != expected or \
            (saved / "captured-at").read_bytes() != (DEV_STAGE / "captured-at").read_bytes():
        raise RuntimeError("Dev WordPress snapshot database capture mismatch")
    records = STATE / "dev-verified"
    records.mkdir(mode=0o700, exist_ok=True)
    write_json(records / (sid + ".json"),
               {"snapshot": sid, "captured": (saved / "captured-at").read_text().strip(),
                "dump_sha256": expected, "consistency": "online-files-and-db-may-differ"})
    write_json(STATE / "dev-last-success.json",
               {"snapshot": sid, "captured": (saved / "captured-at").read_text().strip()})
    ids = [path.stem for path in records.glob("*.json")
           if SID.fullmatch(path.stem) and (DEV_HISTORY / path.stem).is_dir()]
    keep = retained(ids) | {sid}
    config = snapshot / "config"
    if not config.is_file():
        raise RuntimeError("Dev WordPress saved profile missing; retention refused")
    with BACKUP_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for old in sorted(set(ids) - keep):
            path = DEV_HISTORY / old
            if path.is_symlink():
                raise RuntimeError("Refusing symlink during dev retention")
            run("backintime", "--config", str(config), "--profile", "1",
                "remove", "--skip-confirmation", old)
            if path.exists():
                raise RuntimeError("Back In Time did not remove dev snapshot: " + old)
            (records / (old + ".json")).unlink()
    print("Dev WordPress online snapshot verified: " + sid, flush=True)


def genealogy_marker_enabled(marker):
    if marker.is_symlink():
        raise RuntimeError("Genealogy backup marker must not be a symlink")
    if not marker.exists():
        return False
    stat = marker.stat()
    if not marker.is_file() or stat.st_uid != 0 or stat.st_mode & 0o022:
        raise RuntimeError("Genealogy backup marker must be a root-owned, non-writable regular file")
    return True


def genealogy_backup_mode():
    markers = (
        (GENEALOGY_ENABLED, "--backup"),
        (GENEALOGY_BLOCKED_ENABLED, "--backup-before-publish"),
        (GENEALOGY_ISOLATED_ENABLED, "--backup-isolated"),
        (GENEALOGY_ISOLATED_BLOCKED_ENABLED, "--backup-isolated-before-publish"),
    )
    enabled = [mode for marker, mode in markers if genealogy_marker_enabled(marker)]
    if len(enabled) > 1:
        raise RuntimeError("Conflicting genealogy backup markers")
    return enabled[0] if enabled else None


def genealogy_enabled():
    return genealogy_backup_mode() is not None


def checked_genealogy_path(snapshot, relative, directory=False):
    path = snapshot
    for part in relative.parts:
        path /= part
        if path.is_symlink():
            raise RuntimeError("Symlink in genealogy snapshot: " + str(path))
    if not (path.is_dir() if directory else path.is_file()):
        raise RuntimeError("Genealogy snapshot content missing: " + str(path))
    return path


def verify_genealogy_snapshot(sid, current=False, current_site=None):
    if not SID.fullmatch(sid):
        raise RuntimeError("Invalid genealogy WordPress snapshot ID")
    snapshot = GENEALOGY_HISTORY / sid
    if (snapshot.is_symlink() or not snapshot.is_dir() or (snapshot / "failed").exists()
            or (snapshot / "failed").is_symlink()):
        raise RuntimeError("Genealogy WordPress snapshot incomplete")
    site = TREE.snapshot_site_path(snapshot, (
        Path("backup") / GENEALOGY_SITE.relative_to("/") / "wordpress",
        Path("backup") / GENEALOGY_ISOLATED_SITE.relative_to("/") / "wordpress",
    ))
    expected_site = GENEALOGY_SITE if current_site is None else current_site
    if current and site != Path("backup") / expected_site.relative_to("/") / "wordpress":
        raise RuntimeError("Current genealogy snapshot uses an unexpected site path")
    saved = Path("backup") / GENEALOGY_STAGE.relative_to("/")
    checked_genealogy_path(snapshot, site / "wp-config.php")
    checked_genealogy_path(snapshot, site / "wp-content/uploads", directory=True)
    site_digest = TREE.tree_digest(snapshot / site)
    dump = checked_genealogy_path(snapshot, saved / "wordpress_genealogie.sql.gz")
    checksum = checked_genealogy_path(
        snapshot, saved / "wordpress_genealogie.sql.gz.sha256").read_text().split()
    captured_file = checked_genealogy_path(snapshot, saved / "captured-at")
    if not checksum or not re.fullmatch(r"[a-f0-9]{64}", checksum[0]):
        raise RuntimeError("Invalid genealogy WordPress checksum")
    expected = checksum[0]
    if dump_hash(dump) != expected or (current and (
            dump_hash(GENEALOGY_STAGE / "wordpress_genealogie.sql.gz") != expected
            or captured_file.read_bytes() != (GENEALOGY_STAGE / "captured-at").read_bytes())):
        raise RuntimeError("Genealogy WordPress snapshot database capture mismatch")
    with gzip.open(dump, "rb") as stream:
        while stream.read(1024 * 1024):
            pass
    captured = captured_file.read_text().strip()
    timestamp = dt.datetime.fromisoformat(captured)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise RuntimeError("Genealogy backup capture time has no timezone")
    return {"snapshot": sid, "captured": captured, "dump_sha256": expected,
            "site_sha256": site_digest,
            "consistency": "online-files-and-db-may-differ"}


def prune_genealogy(records, latest, site=None):
    if site is None:
        site = GENEALOGY_SITE
    if site not in (GENEALOGY_SITE, GENEALOGY_ISOLATED_SITE):
        raise ValueError("Invalid genealogy retention source")
    ids = []
    saved_records = {}
    layouts = tuple(Path("backup") / root.relative_to("/") / "wordpress"
                    for root in (GENEALOGY_SITE, GENEALOGY_ISOLATED_SITE))
    selected_layout = Path("backup") / site.relative_to("/") / "wordpress"
    for record in records.glob("*.json"):
        sid = record.stem
        if not SID.fullmatch(sid):
            continue
        snapshot = GENEALOGY_HISTORY / sid
        if record.is_symlink() or snapshot.is_symlink():
            raise RuntimeError("Symlink in genealogy retention records")
        if snapshot.is_dir():
            saved = json.loads(record.read_text())
            if (not isinstance(saved, dict) or set(saved) != {
                    "snapshot", "captured", "dump_sha256", "site_sha256", "consistency"}
                    or saved["snapshot"] != sid
                    or not isinstance(saved["captured"], str)
                    or not isinstance(saved["dump_sha256"], str)
                    or not re.fullmatch(r"[a-f0-9]{64}", saved["dump_sha256"])
                    or not isinstance(saved["site_sha256"], str)
                    or not re.fullmatch(r"[a-f0-9]{64}", saved["site_sha256"])
                    or saved["consistency"] != "online-files-and-db-may-differ"
                    or (snapshot / "failed").exists() or (snapshot / "failed").is_symlink()):
                raise RuntimeError("Invalid genealogy retention record or snapshot: " + sid)
            saved_records[sid] = saved
            layout = TREE.snapshot_site_path(snapshot, layouts)
            if layout == selected_layout:
                ids.append(sid)
    if latest not in ids:
        raise RuntimeError("Latest genealogy snapshot has no verification record for the current source")
    if len(ids) < 3:
        print("Genealogy retention deferred: fewer than three verified snapshots for the current source.",
              flush=True)
        return
    keep = retained(ids) | set(sorted(ids)[-3:]) | {latest}
    for sid in keep:
        if verify_genealogy_snapshot(sid) != saved_records[sid]:
            raise RuntimeError("Genealogy retention record differs from snapshot: " + sid)
    obsolete = sorted(set(ids) - keep)
    if not obsolete:
        return
    destination = GENEALOGY_HISTORY.parents[3]
    if (destination.is_symlink() or destination.resolve(strict=True) != destination
            or GENEALOGY_HISTORY.resolve(strict=True) != GENEALOGY_HISTORY
            or destination.stat().st_uid != os.getuid() or destination.stat().st_mode & 0o077):
        raise RuntimeError("Genealogy backup destination is not root-private")
    config = (
        "profiles.version=1\nprofile1.name=genealogie-WordPress-online\n"
        "profile1.snapshots.mode=local\n"
        f"profile1.snapshots.path={destination}\n"
        "profile1.snapshots.path.host=beelink\n"
        "profile1.snapshots.path.user=root\nprofile1.snapshots.path.profile=1\n"
        "profile1.snapshots.include.size=2\n"
        f"profile1.snapshots.include.1.type=0\nprofile1.snapshots.include.1.value={site}\n"
        f"profile1.snapshots.include.2.type=0\nprofile1.snapshots.include.2.value={GENEALOGY_STAGE}\n"
        "profile1.snapshots.exclude.size=0\n"
    )
    with tempfile.NamedTemporaryFile(mode="w", prefix="genealogie-retention-", dir="/run") as temp:
        temp.write(config)
        temp.flush()
        for sid in obsolete:
            path = GENEALOGY_HISTORY / sid
            if path.is_symlink() or not path.is_dir():
                raise RuntimeError("Unsafe genealogy snapshot during retention: " + sid)
            print("Removing managed obsolete genealogy snapshot: " + sid, flush=True)
            run("backintime", "--config", temp.name, "--profile", "1",
                "remove", "--skip-confirmation", sid)
            if path.exists() or path.is_symlink():
                raise RuntimeError("Back In Time did not remove genealogy snapshot: " + sid)
            (records / (sid + ".json")).unlink()


def backup_genealogy(mode="--backup", *, rehearsal=False):
    if mode not in ("--backup", "--backup-before-publish",
                    "--backup-isolated", "--backup-isolated-before-publish"):
        raise ValueError("Invalid genealogy backup mode")
    run_phase("genealogie-online-auto", "backup-genealogie-beelink.sh", mode, 3600)
    with BACKUP_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        last = GENEALOGY_HISTORY / "last_snapshot"
        if not last.is_symlink():
            raise RuntimeError("Genealogy WordPress last snapshot link missing")
        sid = os.readlink(last)
        site = GENEALOGY_ISOLATED_SITE if mode.startswith("--backup-isolated") else GENEALOGY_SITE
        record = verify_genealogy_snapshot(sid, current=True, current_site=site)
        records = STATE / "genealogy-verified"
        if records.is_symlink():
            raise RuntimeError("Genealogy retention records must not be a symlink")
        records.mkdir(mode=0o700, exist_ok=True)
        if (not records.is_dir() or records.stat().st_uid != os.getuid()
                or records.stat().st_mode & 0o077):
            raise RuntimeError("Genealogy retention records must be private")
        record_path = records / (sid + ".json")
        if record_path.is_symlink():
            raise RuntimeError("Genealogy verification record must not be a symlink")
        if record_path.exists() and json.loads(record_path.read_text()) != record:
            raise RuntimeError("Existing genealogy verification record differs from snapshot")
        write_json(record_path, record)
        if not rehearsal:
            write_json(STATE / "genealogy-last-success.json", record)
            prune_genealogy(records, sid, site=site)
    print("Genealogy WordPress online snapshot verified: " + sid, flush=True)
    return record


def check_genealogy_private_unit():
    endpoint = capture("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if (endpoint != "unix:///var/run/docker.sock"
            or os.environ.get("DOCKER_HOST", endpoint) != endpoint):
        raise RuntimeError("Private genealogy backup requires beelink's local Docker socket")
    for path in (GENEALOGY_PRIVATE_UNIT_SOURCE, GENEALOGY_PRIVATE_UNIT_PATH):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o644):
            raise RuntimeError("Unsafe blocked genealogy service unit: " + str(path))
    if GENEALOGY_PRIVATE_UNIT_SOURCE.read_bytes() != GENEALOGY_PRIVATE_UNIT_PATH.read_bytes():
        raise RuntimeError("Blocked genealogy service unit differs from installed bundle")
    for prop, expected in (("LoadState", "loaded"), ("FragmentPath", str(GENEALOGY_PRIVATE_UNIT_PATH)),
                           ("DropInPaths", ""), ("UnitFileState", "static"),
                           ("ActiveState", "inactive")):
        if capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
                   "--property=" + prop, "--value") != expected:
            raise RuntimeError("Unexpected blocked genealogy service state: " + prop)


def stop_owned_genealogy_private(invocation):
    if (not invocation or not active(GENEALOGY_PRIVATE_UNIT)
            or capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
                       "--property=InvocationID", "--value") != invocation):
        raise RuntimeError("Genealogy backend invocation cannot be confirmed; inspect before stopping")
    run("systemctl", "stop", GENEALOGY_PRIVATE_UNIT, timeout=180)
    if capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
               "--property=ActiveState", "--value") != "inactive":
        raise RuntimeError("Blocked genealogy backend did not stop after backup")
    if capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
               "--property=Result", "--value") != "success":
        raise RuntimeError("Blocked genealogy backend stop failed; inspect before continuing")
    if (GENEALOGY_PRIVATE_STATE.exists() or GENEALOGY_PRIVATE_STATE.is_symlink()
            or capture("docker", "ps", "-aq", "--no-trunc", "--filter",
                       "name=^/" + GENEALOGY_PRIVATE_CONTAINER + "$")):
        raise RuntimeError("Blocked genealogy backend state or container remains; inspect before continuing")


def backup_blocked_genealogy_private(*, rehearsal=False):
    """Run the blocked isolated-source backup while the caller holds cycle.lock."""
    mode = "--backup-isolated-before-publish"
    selected_mode = "--backup-before-publish" if rehearsal else mode
    if genealogy_backup_mode() != selected_mode:
        raise RuntimeError("Unexpected scheduled genealogy backup mode")
    check_genealogy_private_unit()
    invocation = None
    try:
        run("systemctl", "start", GENEALOGY_PRIVATE_UNIT, timeout=1020)
        candidate = capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
                            "--property=InvocationID", "--value")
        if not re.fullmatch(r"[a-f0-9]{32}", candidate):
            raise RuntimeError("Invalid genealogy backend invocation identity")
        invocation = candidate
        with GENEALOGY_LIFECYCLE_LOCK.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if genealogy_backup_mode() != selected_mode:
                raise RuntimeError("Genealogy backup mode changed during startup")
            if not active(GENEALOGY_PRIVATE_UNIT):
                raise RuntimeError("Blocked genealogy backend is not active")
            record = backup_genealogy(mode, rehearsal=True)
            if (not active(GENEALOGY_PRIVATE_UNIT)
                    or capture("systemctl", "show", GENEALOGY_PRIVATE_UNIT,
                               "--property=InvocationID", "--value") != invocation
                    or genealogy_backup_mode() != selected_mode):
                raise RuntimeError("Genealogy backend identity or backup mode changed during backup")
    except BaseException as error:
        try:
            stop_owned_genealogy_private(invocation)
        except Exception as cleanup_error:
            raise RuntimeError(f"Genealogy backup failed ({error}); "
                               f"backend cleanup requires inspection ({cleanup_error})") from error
        raise
    stop_owned_genealogy_private(invocation)
    with BACKUP_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if genealogy_backup_mode() != selected_mode:
            raise RuntimeError("Genealogy backup mode changed before recording success")
        sid = record["snapshot"]
        records = STATE / "genealogy-verified"
        saved = records / (sid + ".json")
        if (saved.is_symlink() or not saved.is_file()
                or json.loads(saved.read_text()) != record
                or verify_genealogy_snapshot(sid, current=True,
                                             current_site=GENEALOGY_ISOLATED_SITE) != record):
            raise RuntimeError("Genealogy backup changed before recording success")
        if not rehearsal:
            write_json(STATE / "genealogy-last-success.json", record)
            prune_genealogy(records, sid, site=GENEALOGY_ISOLATED_SITE)
    if rehearsal:
        print("Isolated-source backup rehearsal passed; scheduled source and success record unchanged.")


def cycle():
    mounts()
    if active("owncloud-full-restore-test.service"):
        raise RuntimeError("Backup deferred while full restore rehearsal reads backup HDD")
    # No offline work after 02:40, before the existing 03:05+ night jobs.
    now = dt.datetime.now().astimezone()
    deadline = now.replace(hour=2, minute=40, second=0, microsecond=0)
    if now.hour >= 23:
        deadline += dt.timedelta(days=1)
    if not (now.hour >= 23 or now < deadline):
        raise RuntimeError("Outside backup window 23:00-02:40; ownCloud remains online")
    before = snapshots()
    if not before:
        raise RuntimeError("No existing baseline; refusing unattended initial full backup")
    # Delete only already-obsolete managed snapshots, never to force an oversized delta.
    prune()
    baseline = snapshots()[-1]
    capacity(baseline)
    now = dt.datetime.now().astimezone()
    seconds = min(3 * 3600, int((deadline - now).total_seconds()) - 60)
    if seconds < 60:
        raise RuntimeError("Insufficient time left for online preliminary copy")
    try:
        run_phase("preliminary-auto", "backintime-online-beelink.sh", "--scheduled", seconds)
    finally:
        # Record new completed online snapshots even if BIT reported a nonzero exit.
        # They must never be treated as consistent.
        for sid in set(snapshots()) - set(before):
            write_json(STATE / "preliminary" / (sid + ".json"), {"snapshot": sid})
    preliminary = snapshots()[-1]
    if preliminary in before:
        raise RuntimeError("Online phase did not create a new usable snapshot")
    if dt.datetime.now().astimezone() >= deadline:
        raise RuntimeError("Online copy exceeded window; no maintenance enabled")
    if capacity(preliminary) > 1024**3:
        raise RuntimeError("More than 1 GiB changed after online phase; offline pass deferred")
    if dt.datetime.now().astimezone() >= deadline:
        raise RuntimeError("Capacity check exceeded window; no maintenance enabled")
    # The final script waits briefly for the lifecycle lock and rechecks the deadline.
    run_phase("final-auto", "backintime-beelink.sh", "--scheduled", 15 * 60)
    if dt.datetime.now().astimezone() >= deadline + dt.timedelta(minutes=18):
        raise RuntimeError("Final phase exceeded its permitted runtime")
    final = snapshots()[-1]
    if final == preliminary:
        raise RuntimeError("Final phase did not create a new snapshot")
    record = verify(final, current=True)
    write_json(STATE / "verified" / (final + ".json"), record)
    write_json(STATE / "last-success.json", record)
    prune()
    backup_dev()
    genealogy_mode = genealogy_backup_mode()
    if genealogy_mode == "--backup-isolated-before-publish":
        backup_blocked_genealogy_private()
    elif genealogy_mode:
        backup_genealogy(genealogy_mode)


def alert(status, message):
    previous_path = STATE / "alert.json"
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
    if previous.get("status") != status or previous.get("message") != message:
        send_status_mail("[beelink] ownCloud Back In Time: " + status, message + "\n")
        write_json(previous_path, {"status": status, "message": message})


def check_genealogy_monitor_snapshot(saved, mode):
    if mode not in ("--backup", "--backup-before-publish",
                    "--backup-isolated", "--backup-isolated-before-publish"):
        raise ValueError("Invalid genealogy backup mode")
    if not isinstance(saved, dict):
        raise RuntimeError("Invalid genealogy backup success record")
    sid = saved.get("snapshot")
    if not isinstance(sid, str) or not SID.fullmatch(sid):
        raise RuntimeError("Invalid genealogy backup snapshot ID")
    snapshot = GENEALOGY_HISTORY / sid
    if (snapshot.is_symlink() or not snapshot.is_dir()
            or (snapshot / "failed").exists() or (snapshot / "failed").is_symlink()):
        raise RuntimeError("Last verified genealogy snapshot is missing or failed")
    record = STATE / "genealogy-verified" / (sid + ".json")
    if record.is_symlink() or not record.is_file() or json.loads(record.read_text()) != saved:
        raise RuntimeError("Last genealogy backup does not match its verification record")
    layouts = tuple(Path("backup") / root.relative_to("/") / "wordpress"
                    for root in (GENEALOGY_SITE, GENEALOGY_ISOLATED_SITE))
    expected = layouts[1 if mode.startswith("--backup-isolated") else 0]
    if TREE.snapshot_site_path(snapshot, layouts) != expected:
        raise RuntimeError("Last genealogy backup does not match the scheduled source")
    checked_genealogy_path(snapshot, expected / "wp-config.php")
    checked_genealogy_path(snapshot, expected / "wp-content/uploads", directory=True)
    saved_stage = Path("backup") / GENEALOGY_STAGE.relative_to("/")
    checked_genealogy_path(snapshot, saved_stage / "wordpress_genealogie.sql.gz")


def monitor():
    problems = []
    try:
        mounts()
        free = shutil.disk_usage(HISTORY).free
        if free < RESERVE:
            problems.append("Less than 100 GiB free on the backup disk")
        latest = json.loads((STATE / "last-success.json").read_text())
        saved = dt.datetime.fromisoformat(latest["captured"])
        if (dt.datetime.now().astimezone() - saved).total_seconds() > 30 * 3600:
            problems.append("Last consistent backup is older than 30 hours")
        sid = latest["snapshot"]
        if not SID.fullmatch(sid) or not (HISTORY / sid).is_dir():
            problems.append("Last verified snapshot is missing")
        report_path = STATE / "run.json"
        if report_path.exists():
            report = json.loads(report_path.read_text())
            if report["result"] != "SUCCESS":
                problems.append(report["error"])
        genealogy_mode = genealogy_backup_mode()
        if genealogy_mode:
            saved = json.loads((STATE / "genealogy-last-success.json").read_text())
            if not isinstance(saved, dict) or not isinstance(saved.get("captured"), str):
                raise RuntimeError("Invalid genealogy backup success record")
            captured = dt.datetime.fromisoformat(saved["captured"])
            age = ((dt.datetime.now().astimezone() - captured).total_seconds()
                   if captured.tzinfo is not None else None)
            if age is None or not 0 <= age <= 30 * 3600:
                problems.append("Last genealogy backup has an invalid or stale timestamp")
            check_genealogy_monitor_snapshot(saved, genealogy_mode)
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        problems.append(str(error))
    alert("FAILED" if problems else "OK", "\n".join(problems) or "Consistent backup is current; disk reserve OK.")
    if problems:
        raise RuntimeError("; ".join(problems))


def units():
    command = "/usr/bin/python3 " + str(INSTALL / Path(__file__).name)
    result = {}
    for suffix, calendar, option in (
        ("", "*-*-* 23:00:00", "--run"),
        ("-monitor", "*-*-* *:30:00", "--monitor"),
    ):
        name = "owncloud-backintime" + (suffix or "-cycle")
        result[name + ".service"] = f"""[Unit]
Description=Guarded ownCloud Back In Time{suffix}
After=docker.service

[Service]
Type=oneshot
ExecStart={command} {option}
Environment=HOME=/root LC_ALL=C LANG=C
UMask=0077
Nice=15
IOSchedulingClass=idle
CPUWeight=10
IOWeight=10
TimeoutStartSec={"120s" if suffix else "0"}
TimeoutStopSec=180s
"""
        result[name + ".timer"] = f"""[Unit]
Description=Schedule ownCloud Back In Time{suffix}

[Timer]
OnCalendar={calendar}
Persistent=false
AccuracySec=30s

[Install]
WantedBy=timers.target
"""
    return result


def install():
    mounts()
    for command in ("backintime", "docker", "rsync", "python3", "sendmail", "systemd-run",
                    "systemd-analyze", "curl"):
        if not shutil.which(command):
            raise RuntimeError("Missing command: " + command)
    INSTALL.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in (Path(__file__).name, "backintime-beelink.sh",
                 "backintime-online-beelink.sh", "backup-dev-wordpress-beelink.sh",
                 "backup-genealogie-beelink.sh", "genealogie-snapshot-tree.py"):
        source = ROOT / name
        if source.resolve() != (INSTALL / name).resolve():
            run("install", "-o", "root", "-g", "root", "-m", "0700",
                str(source), str(INSTALL / name))
    mail_source = ROOT.parent / "monitoring/send-health-mail.py"
    if mail_source.is_file() and mail_source.resolve() != (INSTALL / "send-health-mail.py").resolve():
        run("install", "-o", "root", "-g", "root", "-m", "0700",
            str(mail_source), str(INSTALL / "send-health-mail.py"))
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    for name in ("verified", "preliminary"):
        (STATE / name).mkdir(mode=0o700, exist_ok=True)
    if not (STATE / "last-success.json").exists():
        # This is the explicitly verified consistent baseline, not an arbitrary GUI backup.
        record = verify(PINNED)
        write_json(STATE / "verified" / (PINNED + ".json"), record)
        write_json(STATE / "last-success.json", record)
    latest = json.loads((STATE / "last-success.json").read_text())["snapshot"]
    verify(latest)
    capacity(latest)
    # Do not silently remove an unrelated user's cron profile.
    for user in ("hannes", "root"):
        cron = subprocess.run(["crontab", "-u", user, "-l"], capture_output=True, text=True)
        if cron.returncode not in (0, 1):
            raise RuntimeError("Cannot inspect crontab: " + user + ": " + cron.stderr)
        if cron.returncode == 0:
            lines = cron.stdout.splitlines(keepends=True)
            matching = [line for line in lines if not line.lstrip().startswith("#")
                        and re.search(r"\bbackintime\s+backup\s+--background\b", line)]
            if matching:
                (STATE / (user + "-crontab-before.txt")).write_text(cron.stdout)
                run("crontab", "-u", user, "-", input="".join(
                    "# Disabled: replaced by guarded owncloud-backintime-cycle.timer\n# " + line
                    if line in matching else line for line in lines), text=True)
    for name, content in units().items():
        path = Path("/etc/systemd/system") / name
        path.write_text(content)
        path.chmod(0o644)
    run("systemd-analyze", "verify", *(
        str(Path("/etc/systemd/system") / name) for name in units()))
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", "owncloud-backintime-cycle.timer",
        "owncloud-backintime-monitor.timer")
    run("systemctl", "start", "owncloud-backintime-monitor.service")
    run("systemctl", "list-timers", "owncloud-backintime*", "--no-pager")
    print("Installed. First scheduled run at 23:00; no backup started by installation.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    for option in ("install", "run", "monitor"):
        group.add_argument("--" + option, action="store_true")
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0] != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    os.environ.update(HOME="/root", LC_ALL="C", LANG="C",
                      PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    if args.install:
        install()
    elif args.monitor:
        monitor()
    else:
        with (STATE / "cycle.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                cycle()
            except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
                write_json(STATE / "run.json", {"result": "FAILED", "error": str(error)})
                alert("FAILED", str(error))
                raise
            write_json(STATE / "run.json", {"result": "SUCCESS"})
            monitor()


if __name__ == "__main__":
    main()
