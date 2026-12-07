#!/usr/bin/env python3
"""Refresh only the isolated genealogy standby; roll back a failed import."""

import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import tempfile


ROOT = Path("/Users/hannes/server/genealogie-mirror")
SOURCE_APP = "beelink-genealogie-apache-1"
SOURCE_DB = "beelink-genealogie-database-1"
DOMAIN = "genealogie16.mxtracks.info"
DC = ["docker", "compose", "--project-directory", str(ROOT), "-f", str(ROOT / "compose.yml")]
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
       "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
       "-o", "ServerAliveCountMax=3", "beelink"]
RECOVERY = ROOT / "sync-recovery.json"


def log(message):
    print(dt.datetime.now().astimezone().isoformat() + " " + message, flush=True)


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def source(container, *args, **kwargs):
    return run(*SSH, shlex.join(["docker", "exec", container, *args]), **kwargs)


def database(command, **kwargs):
    return run(*DC, "exec", "-T", "database", "sh", "-c",
               'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec ' + command, **kwargs)


def import_database(path):
    database("mysql -h127.0.0.1 -uroot -e 'DROP DATABASE wordpress_genealogie; "
             "CREATE DATABASE wordpress_genealogie CHARACTER SET utf8mb4 "
             "COLLATE utf8mb4_unicode_ci'")
    with path.open("rb") as stream:
        database("mysql -h127.0.0.1 -uroot wordpress_genealogie", stdin=stream)


def wp(*args):
    run(*DC, "run", "--rm", "--no-deps", "-T", "--user", "www-data", "wordpress",
        "wp", "--path=/var/www/html/wordpress", "--skip-plugins", "--skip-themes",
        "--skip-packages", *args)


def verify():
    url = "https://" + DOMAIN + ":8443/wordpress/"
    curl = ["curl", "--silent", "--show-error", "--noproxy", "*",
            "--connect-timeout", "5", "--max-time", "40",
            "--resolve", DOMAIN + ":8443:127.0.0.1",
            "-o", "/dev/null", "-w", "%{http_code}"]
    if capture(*curl, url) != "401":
        raise RuntimeError("The mirror must require Basic authentication")
    if capture(*curl, "--config", str(ROOT / "probe.curl"), url) != "200":
        raise RuntimeError("The authenticated mirror did not return HTTP 200")
    if capture(*DC, "exec", "-T", "--user", "www-data", "wordpress", "wp",
               "--path=/var/www/html/wordpress", "--skip-plugins", "--skip-themes",
               "--skip-packages", "plugin", "is-active", "genealogical-tree-develop"):
        raise RuntimeError("Unexpected plugin verification output")


def prepare(work):
    site = work / "site"
    site.mkdir(mode=0o755)
    archive = work / "site.tar"
    log("Copying live source files and the mounted development plugin")
    with archive.open("wb") as stream:
        source(SOURCE_APP, "tar", "-C", "/var/www/html/genealogie",
               "--exclude=./wordpress/wp-config.php", "--exclude=./wordpress/.maintenance",
               "--exclude=./wordpress/wp-content/plugins/genealogical-tree-develop/.git",
               "-cf", "-", ".", stdout=stream)
    run("tar", "-xpf", str(archive), "-C", str(site))
    archive.unlink()
    for name in ("wp-settings.php",
                 "wp-content/plugins/genealogical-tree-develop/vendor/autoload.php"):
        if not (site / "wordpress" / name).is_file():
            raise RuntimeError("Incomplete source copy: " + name)
    config = site / "wordpress/wp-config.php"
    if config.exists() or config.is_symlink():
        raise RuntimeError("Source copy contains a WordPress configuration")
    shutil.copyfile(ROOT / "site/wordpress/wp-config.php", config)
    config.chmod(0o644)
    # The isolated config, not production credentials or salts, survives every sync.
    dump = work / "source.sql"
    log("Capturing the dedicated source database (online snapshot)")
    sql = ("SELECT (SELECT COUNT(*) FROM information_schema.tables "
           "WHERE table_schema='wordpress_genealogie' AND table_type='BASE TABLE'), "
           "(SELECT COUNT(*) FROM information_schema.tables "
           "WHERE table_schema='wordpress_genealogie' "
           "AND (table_type <> 'BASE TABLE' OR engine <> 'InnoDB')), "
           "(SELECT COUNT(*) FROM information_schema.triggers "
           "WHERE trigger_schema='wordpress_genealogie'), "
           "(SELECT COUNT(*) FROM information_schema.routines "
           "WHERE routine_schema='wordpress_genealogie'), "
           "(SELECT COUNT(*) FROM information_schema.events "
           "WHERE event_schema='wordpress_genealogie'), "
           "(SELECT COUNT(*) FROM information_schema.key_column_usage "
           "WHERE table_schema='wordpress_genealogie' AND referenced_table_schema "
           "IS NOT NULL AND referenced_table_schema <> 'wordpress_genealogie')")
    result = source(SOURCE_DB, "sh", "-c",
                    'export MYSQL_PWD="$(cat /run/secrets/mysql-root-password)"; '
                    "exec mysql -uroot -N -B -e " + shlex.quote(sql),
                    stdout=subprocess.PIPE, text=True).stdout.split()
    if len(result) != 6 or not result[0].isdigit() or int(result[0]) == 0 \
            or result[1:] != ["0"] * 5:
        raise RuntimeError("Unsupported or empty source database")
    with dump.open("wb") as stream:
        source(SOURCE_DB, "sh", "-c",
               'export MYSQL_PWD="$(cat /run/secrets/mysql-root-password)"; '
               "exec mysqldump -uroot --single-transaction --quick --no-tablespaces "
               "--skip-triggers --skip-add-locks --set-gtid-purged=OFF --hex-blob "
               "wordpress_genealogie", stdout=stream)
    if dump.stat().st_size == 0:
        raise RuntimeError("Empty source database dump")


def apply(work):
    previous = work / "previous-site"
    backup = work / "previous.sql"
    RECOVERY.write_text(json.dumps({"work": str(work),
                                   "started": dt.datetime.now().astimezone().isoformat()}) + "\n")
    log("Pausing only the genealogy standby and saving its rollback state")
    run(*DC, "stop", "wordpress")
    try:
        with backup.open("wb") as stream:
            database("mysqldump -h127.0.0.1 -uroot --single-transaction "
                     "--quick --no-tablespaces --hex-blob wordpress_genealogie", stdout=stream)
        if backup.stat().st_size == 0:
            raise RuntimeError("Empty rollback database dump")
        (ROOT / "site").rename(previous)
        (work / "site").rename(ROOT / "site")
        import_database(work / "source.sql")
        for scheme in ("http", "https"):
            wp("search-replace", scheme + "://genealogie.mxtracks.info/",
               "https://" + DOMAIN + ":8443/", "--all-tables-with-prefix")
        wp("core", "is-installed")
        run(*DC, "up", "-d", "--wait", "--force-recreate", "wordpress")
        verify()
    except BaseException:
        log("ERROR: Sync failed; restoring the previous genealogy standby")
        run(*DC, "stop", "wordpress")
        if previous.exists():
            if (ROOT / "site").exists():
                (ROOT / "site").rename(work / "failed-site")
            previous.rename(ROOT / "site")
            import_database(backup)
        run(*DC, "up", "-d", "--wait", "--force-recreate", "wordpress")
        verify()
        RECOVERY.unlink()
        raise
    RECOVERY.unlink()
    report = {"finished": dt.datetime.now().astimezone().isoformat(),
              "result": "SUCCESS", "source": "beelink dedicated genealogy",
              "snapshot": "online file copy followed by transactional database dump"}
    temporary = ROOT / "sync-status.json.tmp"
    temporary.write_text(json.dumps(report, indent=2) + "\n")
    temporary.replace(ROOT / "sync-status.json")
    log("Verified genealogy standby refreshed; TLS and authentication preserved")


def sync():
    if RECOVERY.exists() or RECOVERY.is_symlink():
        raise RuntimeError("Unfinished sync: inspect " + str(RECOVERY) + " before retrying")
    for name in ("compose.yml", "database.env", "backend.conf", "probe.curl",
                 "site/wordpress/wp-config.php"):
        path = ROOT / name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Missing or unsafe mirror file: " + str(path))
    run(*DC, "ps", "--quiet", "database")
    verify()
    size = sum(path.stat().st_size for path in (ROOT / "site").rglob("*") if path.is_file())
    if shutil.disk_usage(ROOT).free < 3 * size + 1024 ** 3:
        raise RuntimeError("Insufficient mirror space for staging and rollback")
    work = Path(tempfile.mkdtemp(prefix=".sync-", dir=ROOT))
    try:
        prepare(work)
        apply(work)
    finally:
        if not RECOVERY.exists():
            shutil.rmtree(work)
        else:
            log("ERROR: Recovery state retained at " + str(work))


def main():
    os.umask(0o077)
    os.environ.update(HOME="/Users/hannes", LC_ALL="C", LANG="C",
                      PATH="/Applications/OrbStack.app/Contents/MacOS/xbin:"
                      "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    if os.getuid() == 0 or os.environ.get("USER") != "hannes" \
            or socket.gethostname().split(".")[0].lower() != "mac2016":
        raise RuntimeError("Run as hannes on mac2016")
    if ROOT.is_symlink() or ROOT.resolve() != ROOT or not ROOT.is_dir():
        raise RuntimeError("Unsafe mirror directory")
    with (ROOT / "sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        sync()


if __name__ == "__main__":
    main()
