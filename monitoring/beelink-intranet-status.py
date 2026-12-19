#!/usr/bin/env python3
"""Collect and install the LAN intranet's periodically refreshed endpoint status."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent
DIRECTORY = Path("/daten/beelink-runtime/frontend/vhosts/intranet")
LIBEXEC = Path("/usr/local/libexec/beelink-intranet-status")
UNIT_DIR = Path("/etc/systemd/system")
NAME = "beelink-intranet-status"
UUID = "c0c42461-ae4c-4edb-a993-bba94a05ed6c"
PREVIOUS_PAGE_SHA256 = {
    "12b4a2cccf3fe6be119820a92918527119061c233a7ee06f4d98faadba0e5148",
    "1d75948542605bcc819d02d80a2a38826eef2bd6d9d3fd964cca7dc2947ef130",
    "b68c6f3c7c6b3e8fc41414af6a3322bf73adcd014f98508a6cd406d6303cc46c",
    "2c3198d2b4f856713f8897cc8571c4fe1e799c39768872b91c64349807d502e3",
    "00afb6e4cdd1ed85ffe0d0fab724f0b8405691ef9672c1d12c955e0351556cc8",
    "eb5b88036aedf62a6c12784e92e947e06ca94fa3b3331c6f04a053877cf0da99",
    "936539d676073e2c706e4d2b919ce943496819b4fb7f10d84a5c20aadd8dd7b4",
    "de93e9c9196777392f7a7e0e2a788f8e408f517f2cfeb70838a70faa63e803aa",
    "b021585282d1f1baa079c2a541a9e3a6f72f9a710434fed3a66edd32704a8390",
}
MAC = "192.168.178.70"
BEELINK = "192.168.178.142"
GENEALOGY_MARKER = Path("/daten/beelink-runtime/wordpress/genealogie-monitor-enabled")
GENEALOGY_PRIMARY_MARKER = Path(
    "/daten/beelink-runtime/wordpress/genealogie-primary-monitor-enabled")
GENEALOGY_MIRROR_MARKER = Path(
    "/daten/beelink-runtime/wordpress/genealogie-mirror-monitor-enabled")
JOB_STATE = Path("/var/lib/beelink-jobs")
GENEALOGY_PROBE = ROOT / "genealogie-auth-probe.py"
MIRROR_JOBS = (
    ("apache", "WordPress"),
    ("gitlab", "GitLab Standby-Backup"),
    ("owncloud", "ownCloud"),
    ("mxserver", "MXServer"),
    ("matomo", "Matomo"),
)
SERVICE = """[Unit]
Description=Collect beelink intranet endpoint status
After=network-online.target

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 /usr/local/libexec/beelink-intranet-status/beelink-intranet-status.py --collect
TimeoutStartSec=90s
"""
TIMER = """[Unit]
Description=Refresh beelink intranet endpoint status

[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
AccuracySec=1s
Unit=beelink-intranet-status.service

[Install]
WantedBy=timers.target
"""

# (system, label, URL, connect address, accepted HTTP statuses, insecure TLS)
CHECKS = (
    ("beelink", "WordPress www", "https://www.mxtracks.info/wordpress/", BEELINK, (200, 301, 302), False),
    ("beelink", "WordPress dev", "https://dev.mxtracks.info/wordpress/", BEELINK, (200, 301, 302), False),
    ("beelink", "Matomo", "https://www.mxtracks.info/piwik/", BEELINK, (200, 301, 302, 303), False),
    ("beelink", "ownCloud", "https://www.mxtracks.info/owncloud/status.php", BEELINK, (200,), False),
    ("beelink", "MXServer REST", "https://www.mxtracks.info/backend/MXServer/rest/version", BEELINK, (200, 401), False),
    ("beelink", "GitLab", "https://git.mxtracks.info/users/sign_in", BEELINK, (200, 301, 302), False),
    ("beelink", "GitHub-Artefakte", "https://www.mxtracks.info/github/", BEELINK, (200, 301, 302, 303, 401), False),
    ("beelink", "Home Assistant", "https://homeassistant.mxtracks.info/", BEELINK, (200, 301, 302, 401), False),
    ("beelink", "WildFly Anwendungen", f"http://{BEELINK}:8080/", BEELINK, (200, 301, 302), False),
    ("beelink", "WildFly Verwaltung", f"http://{BEELINK}:9990/console/", BEELINK, (200, 301, 302, 401), False),
    ("beelink", "GlassFish MXServer", f"http://{BEELINK}:8081/MXServer/", BEELINK, (200, 301, 302, 401), False),
    ("beelink", "GlassFish Verwaltung", f"https://{BEELINK}:4848/management/domain", BEELINK, (200, 401), True),
    ("mac2016", "WordPress www", "https://www16.mxtracks.info:8443/wordpress/", MAC, (200, 301, 302), False),
    ("mac2016", "WordPress dev", "https://dev16.mxtracks.info:8443/wordpress/", MAC, (200, 301, 302), False),
    ("mac2016", "Matomo", "https://www16.mxtracks.info:8443/piwik/", MAC, (200, 301, 302, 303), False),
    ("mac2016", "ownCloud", "https://www16.mxtracks.info:9443/owncloud/status.php", MAC, (200,), False),
    ("mac2016", "MXServer REST", "https://www16.mxtracks.info:9433/backend/MXServer/rest/version", MAC, (200, 401), False),
    ("mac2016", "GitLab", "https://git16.mxtracks.info/users/sign_in", MAC, (200, 301, 302), False),
    ("mac2016", "GitHub-Artefakte", "https://www16.mxtracks.info:8443/github/", MAC, (200, 301, 302, 303, 401), False),
    ("mac2016", "Home Assistant", f"http://{MAC}:8123/", MAC, (200, 301, 302, 401), False),
    ("mac2016", "Nextcloud", f"http://{MAC}:8082/status.php", MAC, (200,), False),
)
GENEALOGY_PRIMARY_CHECKS = (
    ("beelink", "Genealogie Entwicklung", "https://genealogie.mxtracks.info/wordpress/", BEELINK, (200, 301, 302, 401), False),
)
GENEALOGY_MIRROR_CHECKS = (
    ("mac2016", "Genealogie Entwicklung", "https://genealogie16.mxtracks.info:8443/wordpress/", MAC, (200, 301, 302, 401), False),
)
GENEALOGY_CHECKS = GENEALOGY_PRIMARY_CHECKS + GENEALOGY_MIRROR_CHECKS


def genealogy_marker_enabled(marker):
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Genealogy monitor marker must be a root-owned regular file not writable by group or others")
    return True


def genealogy_monitor_enabled():
    return (genealogy_primary_monitor_enabled() or genealogy_mirror_monitor_enabled())


def genealogy_primary_monitor_enabled():
    return (genealogy_marker_enabled(GENEALOGY_MARKER)
            or genealogy_marker_enabled(GENEALOGY_PRIMARY_MARKER))


def genealogy_mirror_monitor_enabled():
    return (genealogy_marker_enabled(GENEALOGY_MARKER)
            or genealogy_marker_enabled(GENEALOGY_MIRROR_MARKER))


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def check_mount():
    result = run("findmnt", "-rn", "-M", "/daten", "-t", "ext4", "-o", "UUID",
                 capture_output=True, text=True)
    if result.stdout.strip() != UUID:
        raise RuntimeError("Expected encrypted T7 is not mounted")
    if DIRECTORY.is_symlink() or not DIRECTORY.is_dir():
        raise RuntimeError("Expected existing intranet directory")


def probe(check):
    from urllib.parse import urlsplit
    host, name, url, address, allowed, insecure = check
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    command = ["curl", "--noproxy", "*", "--silent", "--show-error",
               "--connect-timeout", "3", "--max-time", "6", "--output", "/dev/null",
               "--write-out", "%{http_code}", "--resolve",
               f"{parsed.hostname}:{port}:{address}"]
    if insecure:
        command.append("--insecure")
    try:
        result = subprocess.run([*command, url], capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired:
        return {"host": host, "name": name, "ok": False, "detail": "Zeitüberschreitung"}
    code = result.stdout.strip()
    if result.returncode:
        return {"host": host, "name": name, "ok": False, "detail": f"Verbindungsfehler {result.returncode}"}
    if not code.isdigit():
        return {"host": host, "name": name, "ok": False, "detail": "Ungültige HTTP-Antwort"}
    return {"host": host, "name": name, "ok": int(code) in allowed, "detail": f"HTTP {code}"}


def protected_genealogy_probe(check):
    host, name = check[:2]
    kind = "primary" if host == "beelink" else "mirror"
    try:
        spec = importlib.util.spec_from_file_location("genealogy_intranet_auth_probe", GENEALOGY_PROBE)
        if spec is None or spec.loader is None:
            raise RuntimeError("Genealogy authentication probe is unavailable")
        probe_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(probe_module)
        probe_module.verify(kind, probe_module.credentials())
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Genealogy protected {kind} check failed: {error}", flush=True)
        return {"host": host, "name": name, "ok": False, "detail": "Geschützter Zugriff fehlgeschlagen"}
    return {"host": host, "name": name, "ok": True, "detail": "Geschützter Zugriff geprüft"}


def atomic_write(path, text):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError("Status path is not a regular file: " + str(path))
    fd, filename = tempfile.mkstemp(prefix=".status-", dir=path.parent)
    temporary = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(text)
        temporary.chmod(0o644)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def mirror_report(checked_at):
    jobs = []
    for job, name in MIRROR_JOBS:
        entry = {"name": name, "result": "UNKNOWN", "finished": None, "last_success": None,
                 "last_success_duration_seconds": None}
        try:
            path = JOB_STATE / (job + ".json")
            if path.is_symlink():
                raise ValueError("report is a symlink")
            report = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or report.get("job") != job:
                raise ValueError("invalid job identity")
            if report.get("result") not in ("SUCCESS", "FAILED"):
                raise ValueError("invalid result")
            finished = dt.datetime.fromisoformat(report["finished"])
            if finished.tzinfo is None or finished.utcoffset() is None:
                raise ValueError("timestamp has no timezone")
            last_success = report.get("last_success")
            if last_success is None and report["result"] == "SUCCESS":
                last_success = report["finished"]
            if last_success is not None:
                parsed_success = dt.datetime.fromisoformat(last_success)
                if parsed_success.tzinfo is None or parsed_success.utcoffset() is None:
                    raise ValueError("success timestamp has no timezone")
            duration = report.get("last_success_duration_seconds")
            if duration is None and report["result"] == "SUCCESS":
                duration = report.get("duration_seconds")
            if duration is None and report["result"] == "SUCCESS" and report.get("started") is not None:
                started = dt.datetime.fromisoformat(report["started"])
                if started.tzinfo is None or started.utcoffset() is None:
                    raise ValueError("start timestamp has no timezone")
                duration = max(0, round((finished - started).total_seconds()))
            if duration is not None and (not isinstance(duration, (int, float)) or duration < 0):
                raise ValueError("invalid success duration")
            entry.update(result=report["result"], finished=report["finished"],
                         last_success=last_success,
                         last_success_duration_seconds=duration)
        except (OSError, ValueError, TypeError, KeyError) as error:
            print(f"Mirror job status unavailable for {job}: {error}", flush=True)
        jobs.append(entry)
    genealogy = {"name": "Genealogie Entwicklung", "result": "UNKNOWN",
                 "finished": None, "last_success": None,
                 "last_success_duration_seconds": None}
    try:
        if genealogy_marker_enabled(JOB_STATE / "genealogie-mirror-enabled"):
            apache = next(job for job in jobs if job["name"] == "WordPress")
            genealogy.update(result=apache["result"], finished=apache["finished"],
                             last_success=apache["last_success"],
                             last_success_duration_seconds=apache["last_success_duration_seconds"])
    except (OSError, RuntimeError, StopIteration) as error:
        print(f"Genealogy mirror status unavailable: {error}", flush=True)
    jobs.append(genealogy)
    return {"checked_at": checked_at, "jobs": jobs}


def previous_successes(path):
    if path.is_symlink():
        raise RuntimeError("Status path must not be a symlink")
    try:
        with path.open(encoding="utf-8") as source:
            report = json.load(source)
    except FileNotFoundError:
        return {}
    if not isinstance(report, dict) or not isinstance(report.get("checks"), list):
        raise RuntimeError("Invalid previous status report")
    successes = {}
    for check in report["checks"]:
        if (not isinstance(check, dict) or not isinstance(check.get("host"), str)
                or not isinstance(check.get("name"), str)
                or not isinstance(check.get("ok"), bool)):
            raise RuntimeError("Invalid check in previous status report")
        key = (check["host"], check["name"])
        if key in successes:
            raise RuntimeError("Duplicate check in previous status report")
        last_success = check.get("last_success")
        if last_success is None and check["ok"]:
            last_success = check.get("checked_at", report.get("checked_at"))
        if last_success is not None:
            if not isinstance(last_success, str):
                raise RuntimeError("Invalid previous success timestamp")
            try:
                parsed = dt.datetime.fromisoformat(last_success)
            except ValueError as error:
                raise RuntimeError("Invalid previous success timestamp") from error
            if parsed.tzinfo is None:
                raise RuntimeError("Previous success timestamp has no timezone")
        successes[key] = last_success
    return successes


def timed_probe(check, protected=True):
    result = protected_genealogy_probe(check) if check in GENEALOGY_CHECKS and protected else probe(check)
    result["url"] = check[2]
    result["checked_at"] = timestamp()
    return result


def disk_report():
    now = dt.datetime.now(dt.timezone.utc)
    def service_state(unit):
        result = subprocess.run(
            ["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10,
        )
        if result.returncode not in (0, 3, 4):
            raise RuntimeError(f"Cannot determine {unit} state")
        return result.stdout.strip() or "unbekannt"

    trace_state = service_state("beelink-backup-disk-trace.service")
    idle_state = service_state("beelink-backup-disk-idle.service")
    journal = run(
        "journalctl", "--no-pager", "-o", "json", "--since",
        (now - dt.timedelta(hours=24)).isoformat(), "-n", "5001",
        "-u", "beelink-backup-disk-idle.service",
        "-u", "beelink-backup-disk-trace.service",
        capture_output=True, text=True, timeout=20,
    )
    lines = journal.stdout.splitlines()
    truncated = len(lines) > 5000
    events = []
    for line in lines[-5000:]:
        entry = json.loads(line)
        message = entry.get("MESSAGE")
        if not isinstance(message, str):
            continue
        kind = None
        if entry.get("_SYSTEMD_UNIT") == "beelink-backup-disk-idle.service":
            kind = {
                "Disk activity detected after standby request": "activity",
                "SCSI standby command accepted": "standby",
            }.get(message)
            if (message.startswith(("Monitoring verified backup HDD;",
                                    "Backup disk standby monitoring failed:",
                                    "Stopping beelink-backup-disk-idle.service",
                                    "Stopped beelink-backup-disk-idle.service",
                                    "beelink-backup-disk-idle.service: Main process exited",
                                    "beelink-backup-disk-idle.service: Deactivated successfully"))
                    or "beelink-backup-disk-idle.service: Failed" in message):
                kind = "unknown"
        trace_fields = message.split("\t")
        if (entry.get("_SYSTEMD_UNIT") == "beelink-backup-disk-trace.service"
                and len(trace_fields) == 5 and trace_fields[0] == "HDDIO"
                and trace_fields[1].isdigit() and trace_fields[2].isdigit()):
            kind = "io"
        if not kind:
            continue
        try:
            when = dt.datetime.fromtimestamp(
                int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000, dt.timezone.utc
            ).isoformat()
        except (KeyError, ValueError, TypeError, OverflowError) as error:
            raise RuntimeError("Invalid HDD journal timestamp") from error
        event = {"time": when, "kind": kind}
        if kind == "io":
            event.update(device=int(trace_fields[1]), pid=int(trace_fields[2]),
                         process=trace_fields[3], operation=trace_fields[4])
        events.append(event)
    return {"checked_at": now.isoformat(), "trace_state": trace_state, "idle_state": idle_state,
            "truncated": truncated, "events": events}


def collect():
    check_mount()
    previous = previous_successes(DIRECTORY / "status.json")
    try:
        primary_enabled = genealogy_primary_monitor_enabled()
        mirror_enabled = genealogy_mirror_monitor_enabled()
    except (OSError, RuntimeError) as error:
        primary_enabled = False
        mirror_enabled = False
        marker_error = str(error)
    else:
        marker_error = None
    active_checks = CHECKS + GENEALOGY_CHECKS
    protected_checks = set()
    if primary_enabled:
        protected_checks.update(GENEALOGY_PRIMARY_CHECKS)
    if mirror_enabled:
        protected_checks.update(GENEALOGY_MIRROR_CHECKS)
    with ThreadPoolExecutor(max_workers=16) as executor:
        checks = list(executor.map(
            lambda check: timed_probe(check, check in protected_checks), active_checks))
    if marker_error:
        checks.append({"host": "beelink", "name": "Genealogie Überwachung",
                       "ok": False, "detail": marker_error,
                       "url": "", "checked_at": timestamp()})
    for check in checks:
        check["last_success"] = (check["checked_at"] if check["ok"]
                                 else previous.get((check["host"], check["name"])))
    report = {"checked_at": timestamp(), "checks": checks}
    check_mount()
    atomic_write(DIRECTORY / "status.json", json.dumps(report, ensure_ascii=False) + "\n")
    mirror = mirror_report(report["checked_at"])
    atomic_write(DIRECTORY / "mirror-status.json", json.dumps(mirror, ensure_ascii=False) + "\n")
    try:
        disk = disk_report()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"HDD monitoring collection failed: {error}", flush=True)
        disk = {"checked_at": timestamp(), "error": str(error)}
    atomic_write(DIRECTORY / "disk-status.json", json.dumps(disk, ensure_ascii=False) + "\n")
    print(f"Published {len(checks)} endpoint checks.", flush=True)


def install():
    check_mount()
    source_page = ROOT / "beelink-intranet-status.html"
    page = DIRECTORY / "status.html"
    content = source_page.read_text(encoding="utf-8")
    if page.is_symlink():
        raise RuntimeError("Existing status page differs; inspect before replacing")
    if page.exists():
        old_page = page.read_bytes()
        if old_page != content.encode("utf-8") and hashlib.sha256(old_page).hexdigest() not in PREVIOUS_PAGE_SHA256:
            raise RuntimeError("Existing status page differs; inspect before replacing")
    if LIBEXEC.is_symlink():
        raise RuntimeError("Status helper directory must not be a symlink")
    LIBEXEC.mkdir(mode=0o755, parents=True, exist_ok=True)
    helper = LIBEXEC / Path(__file__).name
    if helper.is_symlink() or (helper.exists() and not helper.is_file()):
        raise RuntimeError("Status helper must be a regular file")
    for suffix, content_text in (("service", SERVICE), ("timer", TIMER)):
        unit = UNIT_DIR / f"{NAME}.{suffix}"
        if unit.is_symlink() or (unit.exists() and unit.read_text() != content_text):
            raise RuntimeError("Existing status unit differs: " + str(unit))
    timer = f"{NAME}.timer"
    was_active = subprocess.run(["systemctl", "is-active", "--quiet", timer]).returncode == 0
    if was_active:
        run("systemctl", "stop", timer)
    try:
        run("systemctl", "stop", f"{NAME}.service")
        install_files(helper, page, content)
    finally:
        if was_active:
            run("systemctl", "start", timer)


def install_files(helper, page, content):
    probe_source = ROOT / "genealogie-auth-probe.py"
    probe = LIBEXEC / probe_source.name
    if probe_source.is_symlink() or not probe_source.is_file() \
            or probe.is_symlink() or (probe.exists() and not probe.is_file()):
        raise RuntimeError("Genealogy authentication probe is missing or unsafe")
    if Path(__file__).resolve() != helper.resolve():
        shutil.copyfile(Path(__file__), helper)
    helper.chmod(0o700)
    shutil.copyfile(probe_source, probe)
    probe.chmod(0o700)
    for suffix, content_text in (("service", SERVICE), ("timer", TIMER)):
        unit = UNIT_DIR / f"{NAME}.{suffix}"
        atomic_write(unit, content_text)
    run("systemd-analyze", "verify", str(UNIT_DIR / f"{NAME}.service"),
        str(UNIT_DIR / f"{NAME}.timer"))
    collect()
    atomic_write(page, content)
    run("python3", str(ROOT / "install-beelink-intranet.py"), "--update")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", f"{NAME}.timer")
    run("systemctl", "is-active", "--quiet", f"{NAME}.timer")
    print("Intranet status page and 30-second timer installed.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true")
    group.add_argument("--collect", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    if args.install:
        install()
    else:
        collect()


if __name__ == "__main__":
    main()
