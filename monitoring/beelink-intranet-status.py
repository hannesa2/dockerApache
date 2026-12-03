#!/usr/bin/env python3
"""Collect and install the LAN intranet's periodically refreshed endpoint status."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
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
}
MAC = "192.168.178.70"
BEELINK = "192.168.178.142"
SERVICE = """[Unit]
Description=Collect beelink intranet endpoint status
After=network-online.target

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 /usr/local/libexec/beelink-intranet-status/beelink-intranet-status.py --collect
TimeoutStartSec=45s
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


def timed_probe(check):
    result = probe(check)
    result["url"] = check[2]
    result["checked_at"] = timestamp()
    return result


def collect():
    check_mount()
    previous = previous_successes(DIRECTORY / "status.json")
    with ThreadPoolExecutor(max_workers=16) as executor:
        checks = list(executor.map(timed_probe, CHECKS))
    for check in checks:
        check["last_success"] = (check["checked_at"] if check["ok"]
                                 else previous.get((check["host"], check["name"])))
    report = {"checked_at": timestamp(), "checks": checks}
    check_mount()
    atomic_write(DIRECTORY / "status.json", json.dumps(report, ensure_ascii=False) + "\n")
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
    if Path(__file__).resolve() != helper.resolve():
        shutil.copyfile(Path(__file__), helper)
    helper.chmod(0o700)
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
