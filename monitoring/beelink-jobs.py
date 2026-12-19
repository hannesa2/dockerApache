#!/usr/bin/env python3
"""Run mount-guarded beelink backups, mirror jobs and availability checks."""

import argparse
import datetime as dt
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shlex
import socket
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parent
RUNTIME = Path("/daten/beelink-runtime")
STATE = Path("/var/lib/beelink-jobs")
INSTALLED = Path("/usr/local/libexec/beelink-jobs")
JOBS = {
    "postgresql": ("19:15:00", "PostgreSQL backups"),
    "gitlab-update-check": ("02:50:00", "GitLab update check"),
    "apache": ("03:05:00", "Apache mirror sync"),
    "gitlab": ("03:15:00", "GitLab standby backup"),
    "owncloud": ("04:00:00", "ownCloud mirror sync"),
    "mxserver": ("04:30:00", "MXServer mirror sync"),
    "matomo": ("04:45:00", "Matomo mirror sync"),
    "monitor": ("*:00:00", "Systems health monitor"),
}
SSH_OPTIONS = [
    "-i", "/home/hannes/.ssh/id_rsa", "-o", "IdentitiesOnly=yes",
    "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
    "-o", "HostKeyAlias=mac2016", "-o", "ConnectTimeout=15",
    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
    "-o", "UserKnownHostsFile=/home/hannes/.ssh/known_hosts",
]
MIRROR = "hannes@192.168.178.70"
GENEALOGY_MIRROR_ENABLED = STATE / "genealogie-mirror-enabled"
GENEALOGY_PRIMARY_MONITOR_ENABLED = STATE / "genealogie-primary-monitor-enabled"
GENEALOGY_MIRROR_MONITOR_ENABLED = STATE / "genealogie-mirror-monitor-enabled"
GENEALOGY_LEGACY_MONITOR_ENABLED = STATE / "genealogie-monitor-enabled"
SLEEP_REQUEST = STATE / "mac2016-sleep-requested.json"
LIFECYCLE_LOCK = Path("/run/lock/beelink-staging-control.lock")
NIGHT_JOBS = ("gitlab-update-check", "apache", "gitlab", "owncloud", "mxserver", "matomo")
PG = ("beelink-databases-mxserver-1", "beelink-databases-owncloud-1",
      "camera-postgres-db-1")
MAIL_HELPERS = (
    Path(__file__).with_name("send-health-mail.py"),
    INSTALLED / "send-health-mail.py",
    Path("/Users/hannes/bin/send-health-mail.py"),
)
GENEALOGY_PROBE = ROOT / "genealogie-auth-probe.py"
MONITOR_REMOTE_TIMEOUT = 300


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def remote(script, **kwargs):
    return run("ssh", *SSH_OPTIONS, MIRROR, "/bin/bash -euo pipefail -c " + shlex.quote(
        "export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin; " + script), **kwargs)


def send_status_mail(subject, body):
    for helper in MAIL_HELPERS:
        if helper.is_file():
            run("python3", str(helper), subject, "hannes.software@gmx.at",
                input=body, text=True)
            return
    raise RuntimeError("Mail helper is unavailable: send-health-mail.py")


def guard(require_production=True, require_storage=True):
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    if require_storage:
        os.listdir("/daten")
        if capture("findmnt", "-rn", "-M", "/daten", "-t", "ext4", "-o", "UUID") != \
                "c0c42461-ae4c-4edb-a993-bba94a05ed6c":
            raise RuntimeError("Expected encrypted T7 is not mounted")
        if RUNTIME.is_symlink() or RUNTIME.stat().st_uid != 0 or RUNTIME.stat().st_mode & 0o077:
            raise RuntimeError("Expected private root-owned runtime")
    if require_production:
        run("systemctl", "is-active", "--quiet", "beelink-production.service")


def environment():
    return {**os.environ, "BEELINK_PRODUCTION": "1", "HOME": "/root",
            "LC_ALL": "C", "LANG": "C",
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "POSTGRES_BACKUP_ROOT": "/daten/beelink-backups/postgresql",
            "POSTGRES_OWNCLOUD_CONTAINER": PG[1], "POSTGRES_OWNCLOUD_USER": "beelink_restore",
            "MATOMO_SOURCE_DIR": str(RUNTIME / "matomo/www/piwik")}


def sleep_requested_today(now=None):
    now = now or dt.datetime.now().astimezone()
    try:
        request = json.loads(SLEEP_REQUEST.read_text())
        return dt.datetime.fromisoformat(request["requested_at"]).astimezone().date() == now.date()
    except (OSError, KeyError, TypeError, ValueError):
        return False


def mac2016_sleep_expected(now=None):
    now = now or dt.datetime.now().astimezone()
    return now.time() < dt.time(2, 44) or sleep_requested_today(now)


def systemd_succeeded_today(unit, today):
    result = capture("systemctl", "show", unit, "-p", "Result", "--value")
    finished = capture("systemctl", "show", unit, "-p", "ExecMainExitTimestamp", "--value")
    return result == "success" and len(finished.split()) >= 2 \
        and finished.split()[1] == today.isoformat()


def sleep_readiness(now=None):
    now = now or dt.datetime.now().astimezone()
    today = now.date()
    reasons = []
    for job in NIGHT_JOBS:
        path = STATE / (job + ".json")
        try:
            report = json.loads(path.read_text())
            finished = dt.datetime.fromisoformat(report["finished"]).astimezone()
            if report["result"] != "SUCCESS" or finished.date() != today:
                reasons.append(job + " has not succeeded today")
        except (OSError, KeyError, TypeError, ValueError):
            reasons.append(job + " has no valid success report for today")
    if not systemd_succeeded_today("beelink-certificates.service", today):
        reasons.append("certificate renewal has not succeeded today")
    if today.weekday() == 6 and not systemd_succeeded_today(
            "beelink-config-backup.service", today):
        reasons.append("weekly encrypted configuration backup has not succeeded today")
    for unit in (
            *(f"beelink-job-{job}.service" for job in NIGHT_JOBS),
            "beelink-certificates.service", "beelink-config-backup.service"):
        if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0:
            reasons.append(unit + " is still running")
    try:
        remote("/usr/bin/python3 /Users/hannes/bin/mac2016-night-wake.py --check-standby")
    except subprocess.CalledProcessError:
        reasons.append("today's Home Assistant standby snapshot is not verified")
    return reasons


def sleep_check():
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    guard()
    if sleep_requested_today():
        print("mac2016 sleep was already requested today.", flush=True)
        return
    with LIFECYCLE_LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Keeping mac2016 awake; a lifecycle operation holds the lock.", flush=True)
            return
        reasons = sleep_readiness()
        if reasons:
            print("Keeping mac2016 awake; " + "; ".join(reasons), flush=True)
            return
        remote("/usr/bin/python3 /Users/hannes/bin/mac2016-night-wake.py --sleep")
        report = {"requested_at": dt.datetime.now().astimezone().isoformat(),
                  "reason": "all scheduled mirror, certificate, backup and snapshot checks passed"}
        temporary = SLEEP_REQUEST.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(report, indent=2) + "\n")
        temporary.chmod(0o644)
        temporary.replace(SLEEP_REQUEST)
    print("mac2016 sleep requested after all scheduled jobs succeeded.", flush=True)


def genealogy_marker_enabled(marker, label):
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError(
            "Genealogy " + label + " monitor marker must be root-owned and not group/world writable")
    return True


def genealogy_monitor_enabled():
    return genealogy_marker_enabled(GENEALOGY_LEGACY_MONITOR_ENABLED, "legacy")


def genealogy_primary_monitor_enabled():
    return (genealogy_monitor_enabled()
            or genealogy_marker_enabled(GENEALOGY_PRIMARY_MONITOR_ENABLED, "primary"))


def genealogy_mirror_monitor_enabled():
    return (genealogy_monitor_enabled()
            or genealogy_marker_enabled(GENEALOGY_MIRROR_MONITOR_ENABLED, "mirror"))


def genealogy_mirror_enabled():
    try:
        info = GENEALOGY_MIRROR_ENABLED.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError(
            "Genealogy mirror marker must be a root-owned regular file not writable by group or others")
    return True


def genealogy_protected_check(kind):
    spec = importlib.util.spec_from_file_location("genealogy_auth_probe", GENEALOGY_PROBE)
    if spec is None or spec.loader is None:
        raise RuntimeError("Genealogy authentication probe is unavailable")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    probe.verify(kind, probe.credentials())


def genealogy_primary_health(failures):
    try:
        enabled = genealogy_primary_monitor_enabled()
    except (OSError, RuntimeError) as error:
        failures.append("Genealogy monitor configuration: " + str(error))
        return
    if not enabled:
        return
    try:
        genealogy_protected_check("primary")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        failures.append("Protected genealogy primary check failed: " + str(error))


def genealogy_mirror_health(failures):
    try:
        enabled = genealogy_mirror_monitor_enabled()
    except (OSError, RuntimeError) as error:
        failures.append("Genealogy monitor configuration: " + str(error))
        return
    if not enabled:
        return
    domain = "genealogie16.mxtracks.info"
    try:
        genealogy_protected_check("mirror")
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        if mac2016_sleep_expected():
            try:
                remote("true", timeout=MONITOR_REMOTE_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return
        failures.append("Protected genealogy mirror check failed: " + domain + ":8443 (" + str(error) + ")")


def local_health():
    failures = []
    if not os.access(STATE, os.R_OK | os.X_OK):
        failures.append("Job status directory is missing or unreadable: " + str(STATE))
    try:
        if capture("findmnt", "-rn", "-M", "/daten", "-t", "ext4", "-o", "UUID") != \
                "c0c42461-ae4c-4edb-a993-bba94a05ed6c":
            failures.append("Expected encrypted T7 is not mounted")
    except Exception as error:
        failures.append(str(error))
    for container in (
            *PG, "beelink-databases-native-mysql-1", "beelink-databases-apache-mysql-1",
            "beelink-apps-owncloud-app-1", "beelink-apps-redis-1",
            "beelink-apps-gitlab-1", "beelink-wordpress-apache-1",
            "beelink-java-web-glassfish-1", "beelink-java-web-wildfly-1",
            "beelink-matomo-matomo-1", "beelink-artifacts-artifacts-1",
            "beelink-dns-dns-1", "beelink-frontend-frontend-1", "homeassistant"):
        try:
            status = json.loads(capture("docker", "inspect", container))[0]["State"]
            if not status["Running"] or status.get("Health", {}).get("Status", "healthy") != "healthy":
                failures.append("Unhealthy container: " + container)
        except subprocess.CalledProcessError:
            failures.append("Missing container: " + container)
    if os.statvfs("/daten").f_bavail * os.statvfs("/daten").f_frsize < 50 * 1024**3:
        failures.append("Less than 50 GiB free on /daten")
    for domain, path, allowed in (
            ("www.mxtracks.info", "/wordpress/", {"200"}),
            ("dev.mxtracks.info", "/wordpress/", {"200"}),
            ("www.mxtracks.info", "/owncloud/status.php", {"200"}),
            ("www.mxtracks.info", "/backend/MXServer/rest/version", {"401"}),
            ("git.mxtracks.info", "/users/sign_in", {"200"}),
            ("homeassistant.mxtracks.info", "/", {"200"})):
        try:
            code = capture("curl", "--noproxy", "*", "--silent", "--show-error",
                           "--max-time", "35", "--resolve", f"{domain}:443:127.0.0.1",
                           "--output", "/dev/null", "--write-out", "%{http_code}",
                           f"https://{domain}{path}")
            if code not in allowed:
                failures.append(f"{domain}{path}: HTTP {code}")
        except subprocess.CalledProcessError:
            failures.append("TLS/HTTP failed: " + domain + path)
    genealogy_primary_health(failures)
    now = dt.datetime.now().astimezone()
    for name in JOBS:
        if name == "monitor":
            continue
        path = STATE / (name + ".json")
        if not path.exists():
            installed = STATE / "installed-at"
            if installed.exists() and now.timestamp() - float(installed.read_text()) > 30 * 3600:
                failures.append("No completed run recorded: " + name)
            continue
        report = json.loads(path.read_text())
        if report["result"] != "SUCCESS":
            failures.append(name + ": " + report["result"])
        elif now.timestamp() - dt.datetime.fromisoformat(report["finished"]).timestamp() > 30 * 3600:
            failures.append("Last successful run over 30 hours ago: " + name)
    for unit in ("beelink-production.service", "beelink-certificates.timer", "beelink-public-web-80.socket",
                 "beelink-public-web-443.socket"):
        if subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode:
            failures.append("Inactive unit: " + unit)
    return failures


def preflight():
    guard()
    for command in ("rsync", "ssh", "docker", "python3", "sendmail"):
        run("/usr/bin/which", command)
    for container, database in ((PG[0], "MXServer"), (PG[1], "owncloud_stage")):
        run("docker", "exec", container, "pg_isready", "-U", "beelink_restore", "-d", database)
    for name in ("camDoor", "camHinten", "camPi3"):
        run("docker", "exec", PG[2], "pg_isready", "-U", "postgres", "-d", name)
    for path in (
            "rootfs/daten/owncloud/data/.ocdata", "apps/owncloud/volume/config/config.php",
            "java-web/glassfish/glassfish/domains/domain1/config/keyfile",
            "matomo/www/piwik/config/config.ini.php",
            "wordpress/www/dev.mxtracks/wordpress/wp-config.php",
            "wordpress/www/mxdocs/wordpress/wp-config.php"):
        if not (RUNTIME / path).is_file():
            raise RuntimeError("Missing production input: " + path)
    remote("""
test "$(hostname -s)" = mac2016
/sbin/mount | awk '$3 == "/Volumes/SamsungT5_1T" { ok=1 } END { exit !ok }'
test -f /Volumes/SamsungT5_1T/ownCloudBackup/owncloud/.owncloud-mirror-managed
test -f /Volumes/SamsungT5_1T/MXServerMirror/.mxserver-mirror-managed
test -x /usr/local/bin/rsync
for c in apache-apache-1 apache-db-1 apache-owncloud-db-1 apache-mxserver-db-1 gitlab16; do
    test "$(docker inspect -f '{{.State.Running}}' "$c")" = true
done
""")
    source_version = capture("docker", "exec", "beelink-apps-gitlab-1", "cat",
                             "/opt/gitlab/embedded/service/gitlab-rails/VERSION")
    mirror_version = remote(
        "docker exec gitlab16 cat /opt/gitlab/embedded/service/gitlab-rails/VERSION",
        stdout=subprocess.PIPE, text=True).stdout.strip()
    if source_version != mirror_version:
        raise RuntimeError("GitLab source/mirror versions differ")
    key = Path("/home/hannes/.ssh/gitlab-mac-backup")
    if not key.is_file():
        raise RuntimeError("Restricted GitLab backup key missing")
    print("Source data, DB readiness, mirror storage, SSH and GitLab versions checked.", flush=True)


def gitlab():
    container = "beelink-apps-gitlab-1"
    pending = STATE / "gitlab-pending-id"
    version = capture("docker", "exec", container, "cat",
                      "/opt/gitlab/embedded/service/gitlab-rails/VERSION")
    import re
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise RuntimeError("Unexpected GitLab version")
    expected_image = shlex.quote("gitlab/gitlab-ce:" + version + "-ce.0")
    expected_version = shlex.quote(version)
    remote(
        'mirror_running="$(docker inspect --format \'{{.State.Running}}\' gitlab16)"\n'
        'if [ "$mirror_running" != true ]; then\n'
        '  echo "GitLab standby container gitlab16 is not running" >&2\n'
        "  exit 1\n"
        "fi\n"
        'mirror_version="$(docker exec gitlab16 cat '
        '/opt/gitlab/embedded/service/gitlab-rails/VERSION)"\n'
        'mirror_image="$(docker inspect --format \'{{.Config.Image}}\' gitlab16)"\n'
        f'if [ "$mirror_version" != {expected_version} ] || '
        f'[ "$mirror_image" != {expected_image} ]; then\n'
        '  echo "GitLab standby must match production version and pinned CE image" >&2\n'
        "  exit 1\n"
        "fi\n")
    backup_id = pending.read_text().strip() if pending.exists() else (
        "git16dr_" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + version)
    if not re.fullmatch(r"git16dr_\d{8}T\d{6}Z_" + re.escape(version), backup_id):
        raise RuntimeError("Invalid pending GitLab backup ID")
    pending.write_text(backup_id)
    filename = backup_id + "_gitlab_backup.tar"
    exists = subprocess.run(["docker", "exec", container, "test", "-s",
                             "/var/opt/gitlab/backups/" + filename]).returncode == 0
    if not exists:
        run("docker", "exec", container, "gitlab-backup", "create", "BACKUP=" + backup_id)
    run("docker", "exec", container, "tar", "-tf", "/var/opt/gitlab/backups/" + filename,
        stdout=subprocess.DEVNULL)
    command = ["ssh", *SSH_OPTIONS, MIRROR, "backup " + backup_id]
    command[command.index("/home/hannes/.ssh/id_rsa")] = "/home/hannes/.ssh/gitlab-mac-backup"
    sender = subprocess.Popen(
        ["docker", "exec", container, "tar", "-cf", "-", "-C", "/var/opt/gitlab/backups",
         filename, "-C", "/etc/gitlab", "gitlab.rb", "gitlab-secrets.json"],
        stdout=subprocess.PIPE)
    try:
        run(*command, stdin=sender.stdout)
    finally:
        sender.stdout.close()
        if sender.wait() != 0:
            raise RuntimeError("GitLab snapshot stream failed; pending backup retained")
    run("docker", "exec", container, "rm", "-f", "/var/opt/gitlab/backups/" + filename)
    pending.unlink()
    print("GitLab standby backup completed: " + backup_id, flush=True)


def verify_wordpress_mirror(domain):
    remote(
        "curl --noproxy '*' -fsS --retry 5 --retry-delay 5 --retry-max-time 60 "
        f"--max-time 40 --resolve {domain}:8443:127.0.0.1 "
        f"https://{domain}:8443/wordpress/ >/dev/null")


def wordpress():
    for subdir, schema, domain in (
            ("dev.mxtracks", "wordpress", "dev16.mxtracks.info"),
            ("mxdocs", "wordpress_mxtracks", "www16.mxtracks.info")):
        source = RUNTIME / "wordpress/www" / subdir
        target = "/Users/hannes/server/apache/www/" + subdir
        # Preserve the mirror-only database credentials and HTTPS configuration.
        remote(f"test -f {target}/wordpress/wp-config.php")
        stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
        backup = f"/Users/hannes/.local/state/beelink-wordpress/{stamp}-{schema}"
        remote(f"umask 077; mkdir -p {backup}; "
               "docker exec apache-db-1 sh -c " + shlex.quote(
                   'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot '
                   f'--single-transaction --no-tablespaces {schema}') +
               f" > {backup}/database.sql; "
               f"cp {target}/wordpress/wp-config.php {backup}/wp-config.php")
        with tempfile.TemporaryFile() as dump:
            run("docker", "exec", "beelink-databases-native-mysql-1", "mysqldump",
                "--defaults-extra-file=/run/restore-client.cnf",
                "--single-transaction", "--no-tablespaces", "--hex-blob", schema, stdout=dump)
            remote(f"printf '%s\\n' '<?php $upgrading = time();' > {target}/wordpress/.maintenance")
            run("rsync", "-rltp", "--delete", "--partial", "--rsync-path=/usr/local/bin/rsync",
                "--exclude=wp-config.php", "--exclude=/piwik/", "--exclude=.maintenance",
                "--exclude=.git/", "--exclude=*/cache/", "--exclude=*/tmp/",
                "-e", shlex.join(["ssh", *SSH_OPTIONS]),
                str(source) + "/", f"{MIRROR}:{target}/")
            dump.seek(0)
            remote("docker exec -i apache-db-1 sh -c " + shlex.quote(
                'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -e '
                f'"DROP DATABASE {schema}; CREATE DATABASE {schema} '
                'CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;" && '
                f'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot {schema}'), stdin=dump)
        original_domain = "dev.mxtracks.info" if schema == "wordpress" else "www.mxtracks.info"
        remote("docker exec apache-apache-1 wp --allow-root --skip-plugins --skip-themes "
               f"--path=/var/www/html/{subdir}/wordpress search-replace "
               f"https://{original_domain} https://{domain}:8443 "
               "--all-tables --skip-columns=guid; "
               "docker exec apache-apache-1 wp --allow-root --skip-plugins --skip-themes "
               f"--path=/var/www/html/{subdir}/wordpress search-replace "
               f"http://{original_domain} https://{domain}:8443 "
               "--all-tables --skip-columns=guid")
        remote("docker exec apache-apache-1 wp --allow-root --skip-plugins --skip-themes "
               f"--path=/var/www/html/{subdir}/wordpress option update home "
               f"https://{domain}:8443/wordpress; "
               "docker exec apache-apache-1 wp --allow-root --skip-plugins --skip-themes "
               f"--path=/var/www/html/{subdir}/wordpress option update siteurl "
               f"https://{domain}:8443/wordpress; "
               "docker exec apache-apache-1 wp --allow-root --skip-plugins --skip-themes "
               f"--path=/var/www/html/{subdir}/wordpress core update-db; "
               f"rm {target}/wordpress/.maintenance")
        verify_wordpress_mirror(domain)
        print("Verified WordPress mirror: " + domain, flush=True)


def genealogy_mirror():
    remote("/usr/bin/python3 /Users/hannes/bin/sync-genealogie-mirror.py")


def execute(job):
    if job == "postgresql":
        run("bash", str(ROOT / "postgresql-backup.sh"), env=environment())
    elif job == "owncloud":
        run("bash", str(ROOT / "owncloud/sync-beelink.sh"), env=environment())
    elif job == "mxserver":
        run("bash", str(ROOT / "mxserver/sync-beelink.sh"), env=environment())
    elif job == "matomo":
        run("python3", str(ROOT / "sync-matomo.py"), "--apply", env=environment())
    elif job == "gitlab":
        gitlab()
    elif job == "gitlab-update-check":
        run("python3", str(INSTALLED / "suggest-beelink-gitlab-versions.py"))
    elif job == "apache":
        wordpress()
        if genealogy_mirror_enabled():
            genealogy_mirror()
    elif job == "monitor":
        failures = local_health()
        try:
            remote("docker info >/dev/null; "
                   "for c in apache-apache-1 apache-db-1 apache-owncloud-1 "
                   "apache-owncloud-db-1 apache-mxserver-1 apache-mxserver-db-1 gitlab16; do "
                   'test "$(docker inspect -f \'{{.State.Running}}\' "$c")" = true; done',
                   timeout=MONITOR_REMOTE_TIMEOUT)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            if mac2016_sleep_expected():
                try:
                    remote("true", timeout=MONITOR_REMOTE_TIMEOUT)
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    print("mac2016 is unreachable during its expected sleep period.", flush=True)
                else:
                    failures.append("mac2016 is reachable but its Docker standby services are unavailable")
            else:
                failures.append("mac2016 SSH/Docker/standby application unavailable")
        genealogy_mirror_health(failures)
        if failures:
            raise RuntimeError("\n".join(failures))
        print("beelink and mac2016 services, TLS and job freshness checked.", flush=True)


def format_duration(seconds):
    seconds = max(0, int(round(float(seconds))))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def notified_run(job):
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    STATE.chmod(0o755)
    started = dt.datetime.now().astimezone().isoformat()
    status_path = STATE / (job + ".json")
    previous = json.loads(status_path.read_text()) if status_path.exists() else {}
    success, error = False, None
    with tempfile.TemporaryFile(mode="w+") as output:
        try:
            with (STATE / (job + ".lock")).open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                command = ["python3", "-u", str(Path(__file__).resolve()), "--execute", job]
                with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      text=True, errors="replace", bufsize=1) as process:
                    for line in process.stdout:
                        print(line, end="", flush=True)
                        output.write(line)
                    returncode = process.wait()
                success = returncode == 0
                if not success:
                    error = "Job exited with status " + str(returncode)
        except Exception as failure:
            error = str(failure)
        finished = dt.datetime.now().astimezone().isoformat()
        duration_seconds = max(0, round(
            (dt.datetime.fromisoformat(finished) - dt.datetime.fromisoformat(started)).total_seconds()))
        last_success = (finished if success else
                        previous.get("last_success") or
                        (previous.get("finished") if previous.get("result") == "SUCCESS" else None))
        last_success_duration_seconds = (duration_seconds if success else
                                         previous.get("last_success_duration_seconds") or
                                         (previous.get("duration_seconds")
                                          if previous.get("result") == "SUCCESS" else None))
        report = dict(job=job, result="SUCCESS" if success else "FAILED",
                      started=started, finished=finished, duration_seconds=duration_seconds,
                      last_success=last_success,
                      last_success_duration_seconds=last_success_duration_seconds, error=error)
        output.seek(0)
        text = output.read()
        temporary = status_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(report, indent=2) + "\n")
        temporary.chmod(0o644)
        temporary.replace(status_path)
        update_recommended = "Update recommended: yes" in text
        should_notify = (
            job != "monitor" and
            (job != "gitlab-update-check" or not success or update_recommended)
        ) or (job == "monitor" and previous.get("result") != report["result"])
        if should_notify:
            subject = f"[beelink] {report['result']}: {JOBS[job][1]}"
            if success:
                subject += f" [{format_duration(duration_seconds)}]"
            if job == "gitlab-update-check" and success and update_recommended:
                subject = f"[beelink] Update recommended: GitLab [{format_duration(duration_seconds)}]"
            send_status_mail(
                subject,
                json.dumps(report, indent=2) + "\n\n" + text[-20000:],
            )
        if not success:
            raise RuntimeError(error)


def units():
    result = {}
    for job, (schedule, title) in JOBS.items():
        name = "beelink-job-" + job
        result[name + ".service"] = f"""[Unit]
Description={title} from beelink
After=network-online.target docker.service

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 {INSTALLED}/beelink-jobs.py --run {job}
TimeoutStartSec=8h
"""
        result[name + ".timer"] = f"""[Unit]
Description=Schedule {title} from beelink

[Timer]
OnCalendar=*-*-* {schedule}
Persistent=false
Unit={name}.service

[Install]
WantedBy=timers.target
"""
    checks = []
    for minute in range(4 * 60 + 50, 24 * 60, 5):
        checks.append(f"OnCalendar=*-*-* {minute // 60:02}:{minute % 60:02}:00")
    result["beelink-job-mac2016-sleep.service"] = f"""[Unit]
Description=Sleep mac2016 only after all nightly jobs succeed
After=network-online.target docker.service beelink-production.service

[Service]
Type=oneshot
UMask=0077
ExecStart=/usr/bin/python3 {INSTALLED}/beelink-jobs.py --sleep-check
TimeoutStartSec=2min
"""
    result["beelink-job-mac2016-sleep.timer"] = """[Unit]
Description=Check whether nightly mac2016 work is complete

[Timer]
""" + "\n".join(checks) + """
Persistent=false
Unit=beelink-job-mac2016-sleep.service

[Install]
WantedBy=timers.target
"""
    return result


def install():
    preflight()
    definitions = units()
    for name, text in definitions.items():
        path = Path("/etc/systemd/system") / name
        if path.is_symlink() or path.exists() and path.read_text() != text:
            raise RuntimeError("Existing job unit differs: " + name)
    INSTALLED.mkdir(mode=0o700, parents=True, exist_ok=True)
    import shutil
    for source, target in (
            (ROOT / "beelink-jobs.py", INSTALLED / "beelink-jobs.py"),
            (ROOT / "send-health-mail.py", INSTALLED / "send-health-mail.py"),
            (ROOT / "suggest-beelink-gitlab-versions.py",
             INSTALLED / "suggest-beelink-gitlab-versions.py"),
            (ROOT / "postgresql-backup.sh", INSTALLED / "postgresql-backup.sh"),
            (ROOT / "sync-matomo.py", INSTALLED / "sync-matomo.py"),
            (ROOT / "genealogie-domain-audit.php", INSTALLED / "genealogie-domain-audit.php"),
            (ROOT.parent / "owncloud/sync-beelink.sh", INSTALLED / "owncloud/sync-beelink.sh"),
            (ROOT.parent / "mxserver/sync-beelink.sh", INSTALLED / "mxserver/sync-beelink.sh")):
        target.parent.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o700)
    status_helper = Path("/usr/local/bin/beelink-job-status")
    shutil.copyfile(ROOT / "beelink-jobs.py", status_helper)
    status_helper.chmod(0o755)
    STATE.mkdir(mode=0o755, parents=True, exist_ok=True)
    STATE.chmod(0o755)
    if not (STATE / "installed-at").exists():
        (STATE / "installed-at").write_text(str(dt.datetime.now().timestamp()))
        (STATE / "installed-at").chmod(0o644)
    for name, text in definitions.items():
        path = Path("/etc/systemd/system") / name
        path.write_text(text)
        path.chmod(0o644)
    run("systemd-analyze", "verify", *[
        "/etc/systemd/system/" + name for name in definitions])
    run("systemctl", "daemon-reload")
    # First perform a real database-only backup and availability check.
    # No mirror snapshots/restores are repeated during installation.
    run("systemctl", "start", "beelink-job-postgresql.service", "beelink-job-monitor.service")
    remote("""
test -f /Users/hannes/git/dockerApache/monitoring/systems-health-check-mac.sh
bash -n /Users/hannes/git/dockerApache/monitoring/systems-health-check-mac.sh
mkdir -p /Users/hannes/.local/state/beelink-jobs
if test ! -f /Users/hannes/.local/state/beelink-jobs/mac-monitor-before-cutover.sh; then
    cp /Users/hannes/bin/systems-health-check-mac.sh \
        /Users/hannes/.local/state/beelink-jobs/mac-monitor-before-cutover.sh
fi
install -m 0755 /Users/hannes/git/dockerApache/monitoring/systems-health-check-mac.sh \
    /Users/hannes/bin/systems-health-check-mac.sh
install -m 0755 /Users/hannes/git/dockerApache/monitoring/send-health-mail.py \
    /Users/hannes/bin/send-health-mail.py
HOME=/Users/hannes PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin \
    /Users/hannes/bin/systems-health-check-mac.sh
""")
    run("systemctl", "enable", "--now", *[
        name for name in definitions if name.endswith(".timer")])
    run("systemctl", "list-timers", "beelink-job-*", "--no-pager")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true")
    action.add_argument("--preflight", action="store_true")
    action.add_argument("--run", choices=JOBS)
    action.add_argument("--execute", choices=JOBS)
    action.add_argument("--sleep-check", action="store_true")
    action.add_argument("--health-json", action="store_true")
    action.add_argument("--report", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.report:
        if not os.access(STATE, os.R_OK | os.X_OK):
            raise RuntimeError("Job status directory is missing or unreadable: " + str(STATE))
        for job, (schedule, title) in JOBS.items():
            path = STATE / (job + ".json")
            report = json.loads(path.read_text()) if path.exists() else {}
            print(f"{title} ({schedule}): {report.get('result', 'PENDING FIRST RUN')} "
                  f"{report.get('finished', '')}")
        return
    if args.health_json:
        failures = local_health()
        print(json.dumps({"host": socket.gethostname(), "failures": failures}))
        return
    if args.sleep_check:
        sleep_check()
        return
    if args.run:
        # Notification wrapper also runs when the mounted production disk is missing.
        if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
            raise RuntimeError("Run as root directly on beelink")
        notified_run(args.run)
        return
    monitoring = args.execute == "monitor"
    guard(require_production=not monitoring, require_storage=not monitoring)
    if args.install:
        install()
    elif args.preflight:
        preflight()
    else:
        with Path("/run/lock/beelink-staging-control.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            guard(require_production=not monitoring, require_storage=not monitoring)
            execute(args.execute)


if __name__ == "__main__":
    main()
