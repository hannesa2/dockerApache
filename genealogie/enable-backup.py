#!/usr/bin/env python3
"""Verify an isolated archive restore before enabling the dedicated daily backup."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile


INSTALLED = Path("/usr/local/libexec/beelink-genealogie-backup")
DESTINATION = Path("/datenBackup/genealogie-wordpress-root/dedicated")
STATE = Path("/var/lib/beelink-jobs/genealogie-backup.json")
UNIT = "beelink-genealogie-backup"
RESTORE_HEALTHCHECK = [
    "CMD-SHELL", 'MYSQL_PWD="$(cat /run/secrets/mysql-root-password)" '
    'mysql --protocol=socket -uroot -e "SELECT 1" >/dev/null']
SERVICE = f"""[Unit]
Description=Dedicated genealogy archive backup
After=docker.service beelink-production.service

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 {INSTALLED}/enable-backup.py --run
TimeoutStartSec=2h
"""
TIMER = f"""[Unit]
Description=Daily dedicated genealogy archive backup

[Timer]
OnCalendar=*-*-* 22:30:00
Persistent=false
Unit={UNIT}.service

[Install]
WantedBy=timers.target
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def backup():
    started = dt.datetime.now().astimezone().isoformat()
    try:
        run("bash", str(INSTALLED / "backup.sh"))
    except BaseException as error:
        record = {"result": "FAILED", "started": started,
                  "finished": dt.datetime.now().astimezone().isoformat(), "error": str(error)}
        save_status(record)
        run("python3", "/usr/local/libexec/beelink-jobs/send-health-mail.py",
            "[beelink] FAILED: Genealogy backup", "hannes.software@gmx.at",
            input=json.dumps(record) + "\nInspect journalctl -u " + UNIT + ".service\n",
            text=True)
        raise
    completed = latest()
    save_status({"result": "SUCCESS", "started": started,
                 "finished": dt.datetime.now().astimezone().isoformat(),
                 "archive": str(completed)})
    return completed


def save_status(record):
    temporary = STATE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n")
    temporary.chmod(0o644)
    temporary.replace(STATE)


def latest():
    candidates = sorted(path for path in DESTINATION.iterdir()
                        if re.fullmatch(r"\d{8}T\d{6}Z-[A-Za-z0-9]+", path.name)
                        and not path.is_symlink() and path.is_dir())
    if not candidates:
        raise RuntimeError("No completed dedicated genealogy backup")
    return candidates[-1]


def restored_config(text):
    updated, count = re.subn(
        r"define\('DB_HOST', 'genealogie-dedicated-mysql'\);",
        "define('DB_HOST', 'database');", text)
    if count != 1 or "define('DISABLE_WP_CRON', true);" not in updated \
            or "define('WP_HTTP_BLOCK_EXTERNAL', true);" not in updated:
        raise RuntimeError("Unexpected archived WordPress configuration")
    return updated


def restore_check(archive):
    run("sha256sum", "-c", "SHA256SUMS", cwd=archive)
    images = {service: capture("docker", "inspect", "-f", "{{.Image}}", container)
              for service, container in (
                  ("database", "beelink-genealogie-database-1"),
                  ("wordpress", "beelink-genealogie-apache-1"))}
    work = Path(tempfile.mkdtemp(prefix=".restore-check-", dir=DESTINATION))
    project = "genealogie-restore-" + work.name.rsplit("-", 1)[-1].lower()
    compose = work / "compose.json"
    dc = ["docker", "compose", "-p", project, "-f", str(compose)]
    verified = False
    try:
        run("tar", "--extract", "--gzip", "--file", str(archive / "genealogie.tar.gz"),
            "--directory", str(work), "--numeric-owner", "--acls", "--xattrs")
        site = work / "wordpress/genealogie-isolated/site"
        config = work / "wordpress/genealogie-isolated/dedicated-wp-config.php"
        config.write_text(restored_config(config.read_text()))
        database = work / "genealogie-database"
        plugin = work / "genealogie-develop"
        if not (site / "wordpress/wp-settings.php").is_file() \
                or not (plugin / "vendor/autoload.php").is_file():
            raise RuntimeError("Incomplete restored WordPress or plugin")
        vhost = work / "restore.conf"
        vhost.write_text("""<VirtualHost *:80>
    DocumentRoot /var/www/html
    <Directory /var/www/html>
        Options -Indexes +FollowSymLinks
        AllowOverride All
        Require all granted
    </Directory>
</VirtualHost>
""")

        def mount(source, target, readonly=False):
            return {"type": "bind", "source": str(source), "target": target,
                    "read_only": readonly, "bind": {"create_host_path": False}}

        compose.write_text(json.dumps({
            "services": {
                "database": {
                    "image": images["database"], "restart": "no",
                    "environment": {"MYSQL_ROOT_PASSWORD_FILE": "/run/secrets/mysql-root-password"},
                    "volumes": [mount(database / "data", "/var/lib/mysql"),
                                mount(database / "mysql-root-password",
                                      "/run/secrets/mysql-root-password", True)],
                    "healthcheck": {
                        "test": RESTORE_HEALTHCHECK,
                        "interval": "5s", "timeout": "5s", "retries": 36},
                    "networks": ["isolated"]},
                "wordpress": {
                    "image": images["wordpress"], "restart": "no",
                    "depends_on": {"database": {"condition": "service_healthy"}},
                    "volumes": [
                        mount(site, "/var/www/html"),
                        mount(config, "/var/www/html/wordpress/wp-config.php", True),
                        mount(plugin, "/var/www/html/wordpress/wp-content/plugins/"
                              "genealogical-tree-develop", True),
                        mount(vhost, "/etc/apache2/sites-enabled/restore.conf", True)],
                    "networks": ["isolated"]}},
            "networks": {"isolated": {"internal": True}}}, indent=2))
        try:
            run(*dc, "up", "-d", "--wait", "--wait-timeout", "240", "--pull", "never")
        except subprocess.CalledProcessError:
            for service in ("database", "wordpress"):
                run(*dc, "logs", "--no-color", "--tail", "60", service)
            raise
        wp = [*dc, "exec", "-T", "--user", "www-data", "wordpress", "wp",
              "--path=/var/www/html/wordpress", "--skip-plugins", "--skip-themes",
              "--skip-packages"]
        run(*wp, "core", "is-installed")
        run(*wp, "plugin", "is-active", "genealogical-tree-develop")
        run(*wp, "eval", "global $wpdb; "
            "if (!$wpdb->get_var('SELECT COUNT(*) FROM ' . $wpdb->posts) "
            "|| !is_dir(ABSPATH . 'wp-content/uploads')) { exit(1); }")
        code = capture(*dc, "exec", "-T", "wordpress", "curl", "-sS",
                       "--max-time", "30", "-o", "/dev/null", "-w", "%{http_code}",
                       "http://127.0.0.1/wordpress/wp-login.php")
        if code != "200":
            raise RuntimeError("Restored WordPress login returned HTTP " + code)
        (archive / "RESTORE-VERIFIED.json").write_text(json.dumps({
            "verified_at": dt.datetime.now().astimezone().isoformat(),
            "images": images, "checks": "Cold MySQL restore, WordPress DB, plugin, uploads, login HTTP 200",
            "network": "internal only, no published ports"}, indent=2) + "\n")
        print("Isolated real genealogy archive restore verified.", flush=True)
        verified = True
    finally:
        if compose.exists():
            run(*dc, "down", "--timeout", "60")
        if verified:
            shutil.rmtree(work)
        else:
            print("Failed restore-check files retained at " + str(work), flush=True)


def enable():
    source = Path(__file__).resolve().parent
    for name, text in ((UNIT + ".service", SERVICE), (UNIT + ".timer", TIMER)):
        path = Path("/etc/systemd/system") / name
        if path.is_symlink() or path.exists() and path.read_text() != text:
            raise RuntimeError("Existing backup unit differs: " + name)
    INSTALLED.mkdir(mode=0o700, exist_ok=True)
    for name in ("backup.sh", "enable-backup.py"):
        path = source / name
        target = INSTALLED / name
        if path != target:
            shutil.copyfile(path, target)
        target.chmod(0o700)
    STATE.parent.mkdir(mode=0o755, exist_ok=True)
    archive = backup()
    restore_check(archive)
    for name, text in ((UNIT + ".service", SERVICE), (UNIT + ".timer", TIMER)):
        path = Path("/etc/systemd/system") / name
        path.write_text(text)
        path.chmod(0o644)
    run("systemd-analyze", "verify", "/etc/systemd/system/" + UNIT + ".service",
        "/etc/systemd/system/" + UNIT + ".timer")
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", UNIT + ".timer")
    run("systemctl", "list-timers", UNIT + ".timer", "--no-pager")
    print("Dedicated genealogy backup and real restore verified; daily 22:30 backup enabled.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--enable", action="store_true")
    action.add_argument("--run", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.update(HOME="/root", LC_ALL="C", LANG="C",
                      PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                      DOCKER_HOST="unix:///var/run/docker.sock")
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    if args.enable:
        enable()
    else:
        backup()
