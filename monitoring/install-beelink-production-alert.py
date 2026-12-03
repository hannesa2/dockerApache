#!/usr/bin/env python3
"""Install and send a systemd alert for failed beelink production starts."""

import argparse
import os
from pathlib import Path
import shutil
import socket
import subprocess


UNIT_DIR = Path("/etc/systemd/system")
LIBEXEC = Path("/usr/local/libexec/beelink-production-alert")
PRODUCTION = "beelink-production.service"
ALERT = "beelink-production-failure-alert.service"
RECIPIENT = "hannes.software@gmx.at"
DROP_IN = """[Unit]
OnFailure=beelink-production-failure-alert.service
"""
SERVICE = """[Unit]
Description=Email alert for a failed beelink production service
After=network-online.target

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 /usr/local/libexec/beelink-production-alert/install-beelink-production-alert.py --notify
TimeoutStartSec=2min
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def write_managed(path, content, mode):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise RuntimeError("Managed path is not a regular file: " + str(path))
    path.write_text(content)
    os.chown(path, 0, 0)
    path.chmod(mode)


def install():
    loaded = run("systemctl", "show", PRODUCTION, "--property=LoadState", "--value",
                 capture_output=True, text=True).stdout.strip()
    if loaded != "loaded":
        raise RuntimeError("Production unit is not loaded: " + loaded)
    drop_dir = UNIT_DIR / (PRODUCTION + ".d")
    for directory in (LIBEXEC, drop_dir):
        if directory.is_symlink():
            raise RuntimeError("Managed directory must not be a symlink: " + str(directory))
        directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    script = LIBEXEC / Path(__file__).name
    mail = LIBEXEC / "send-health-mail.py"
    for source, target in ((Path(__file__), script),
                           (Path(__file__).with_name("send-health-mail.py"), mail)):
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RuntimeError("Managed path is not a regular file: " + str(target))
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)
        os.chown(target, 0, 0)
        target.chmod(0o700)
    service = UNIT_DIR / ALERT
    write_managed(service, SERVICE, 0o644)
    run("systemd-analyze", "verify", str(service))
    write_managed(drop_dir / "failure-alert.conf", DROP_IN, 0o644)
    run("systemctl", "daemon-reload")
    configured = run("systemctl", "show", PRODUCTION, "--property=OnFailure", "--value",
                     capture_output=True, text=True).stdout.split()
    if ALERT not in configured:
        raise RuntimeError("Production OnFailure does not include " + ALERT)
    print("Production failure alert installed; no services were restarted.", flush=True)


def notify(test=False):
    if test:
        subject = "[beelink] Test: production failure alert"
        body = "Test of the beelink production failure alert; no failure is implied.\n"
    else:
        subject = "[beelink] FAILED: production service"
        status = run("systemctl", "show", PRODUCTION,
                     "--property=ActiveState,SubState,Result,ExecMainCode,ExecMainStatus",
                     capture_output=True, text=True).stdout
        journal = run("journalctl", "--unit", PRODUCTION, "-n", "80",
                      "--no-pager", "--output=short-iso",
                      capture_output=True, text=True).stdout
        body = f"{PRODUCTION} entered failed state.\n\n{status}\nRecent journal:\n{journal}"
    run("python3", str(LIBEXEC / "send-health-mail.py"), subject, RECIPIENT,
        input=body, text=True)
    print("Production failure alert submitted to sendmail.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true")
    group.add_argument("--notify", action="store_true")
    group.add_argument("--test", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    if args.install:
        install()
    else:
        notify(test=args.test)


if __name__ == "__main__":
    main()
