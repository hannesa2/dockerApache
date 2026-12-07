#!/usr/bin/env python3
"""Prepare an unpublished genealogy WordPress copy on beelink.

This is not a public rollout. It creates a new database and private staging
files and intentionally leaves them in place if any step fails.
"""

import argparse
import datetime as dt
import fcntl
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
import zipfile


ROOT = Path(__file__).resolve().parent
RUNTIME = Path("/daten/beelink-runtime")
WORK = RUNTIME / "wordpress"
SOURCE = WORK / "www/dev.mxtracks/wordpress"
STAGE = WORK / "genealogie-private-seed"
TARGET = WORK / "www/genealogie"
DATABASE = "beelink-databases-native-mysql-1"
DB_NETWORK = "beelink-databases_isolated"
WEB = "beelink-wordpress-apache-1"
LOCK = Path("/run/lock/beelink-staging-control.lock")
UUID = "c0c42461-ae4c-4edb-a993-bba94a05ed6c"
SANITIZE = r"""
global $wpdb;
if (DB_NAME !== 'wordpress_genealogie' || !GENEALOGICAL_TREE_DEVELOP || is_multisite()) {
    WP_CLI::error('Unexpected target WordPress configuration');
}
$updated = $wpdb->update($wpdb->options, ['option_value' => serialize([])],
    ['option_name' => 'active_plugins'], ['%s'], ['%s']);
if ($updated === false || $wpdb->get_var("SELECT option_value FROM {$wpdb->options} WHERE option_name = 'active_plugins'") !== serialize([])) {
    WP_CLI::error('Could not disable copied plugins');
}
foreach (['template', 'stylesheet'] as $name) {
    update_option($name, 'twentytwentyfive');
    if (get_option($name) !== 'twentytwentyfive') {
        WP_CLI::error('Could not set safe theme: ' . $name);
    }
}
foreach (['upload_path', 'upload_url_path'] as $name) {
    update_option($name, '');
    if (get_option($name, '') !== '') {
        WP_CLI::error('Could not clear copied upload setting: ' . $name);
    }
}
delete_option('fs_accounts');
if ($wpdb->get_var("SELECT COUNT(*) FROM {$wpdb->options} WHERE option_name = 'fs_accounts'") !== '0') {
    WP_CLI::error('Could not remove copied Freemius account state');
}
foreach (['home', 'siteurl'] as $name) {
    $value = $wpdb->get_var($wpdb->prepare("SELECT option_value FROM {$wpdb->options} WHERE option_name = %s", $name));
    if (!is_string($value) || rtrim($value, '/') !== 'https://genealogie.mxtracks.info/wordpress') {
        WP_CLI::error('Copied WordPress URL was not rewritten: ' . $name);
    }
}
"""
VERIFY_PLUGIN = r"""
if (DB_NAME !== 'wordpress_genealogie' || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()) {
    WP_CLI::error('Unexpected target WordPress configuration');
}
if (!extension_loaded('zip') || !class_exists('Zqe\\Genealogical_Tree')
    || !post_type_exists('gt-member') || !post_type_exists('gt-family')
    || !post_type_exists('gt-tree') || !taxonomy_exists('gt-family-group')) {
    WP_CLI::error('Development plugin did not initialize its required functionality');
}
$uploads = wp_upload_dir();
if (!empty($uploads['error']) || realpath($uploads['basedir']) !== '/site/wp-content/uploads'
    || !is_writable($uploads['basedir'])) {
    WP_CLI::error('Development uploads directory is incorrect or not writable');
}
"""


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COPY = load("genealogie_copy", "genealogie-copy-files.py")
CONFIG = load("genealogie_config", "genealogie-wordpress-config.py")
SQL = load("genealogie_sql", "genealogie-seed-sql.py")
BUILD = load("genealogie_build", "build-genealogie-plugin.py")
TREE = load("genealogie_snapshot_tree", "../owncloud/genealogie-snapshot-tree.py")


def run(*command, **kwargs):
    return subprocess.run(command, check=True, **kwargs)


def capture(*command, **kwargs):
    return subprocess.check_output(command, text=True, **kwargs).strip()


def mysql(sql, database=None):
    command = ["docker", "exec", "-i", DATABASE, "mysql",
               "--defaults-extra-file=/run/restore-client.cnf",
               "--batch", "--skip-column-names"]
    if database:
        command.append(database)
    return capture(*command, input=sql)


def check_database_grants(username):
    if not re.fullmatch(r"genealogy_[0-9a-f]{8}", username):
        raise ValueError("Unexpected genealogy database username")
    grants = capture("docker", "exec", "-i", DATABASE, "mysql",
                     "--defaults-extra-file=/run/restore-client.cnf",
                     "--batch", "--raw", "--skip-column-names",
                     input=f"SHOW GRANTS FOR '{username}'@'%';\n")
    SQL.check_grants(username, grants)


def guard(verify_existing=False, allow_existing_target=False):
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    if capture("findmnt", "-rn", "-M", "/daten", "-t", "ext4", "-o", "UUID") != UUID:
        raise RuntimeError("Expected encrypted data filesystem is not mounted")
    for path in (RUNTIME, WORK, WORK / "www", SOURCE):
        if path.is_symlink() or path.resolve(strict=True) != path:
            raise RuntimeError("Unexpected or symlinked runtime path: " + str(path))
    if RUNTIME.stat().st_uid != 0 or RUNTIME.stat().st_mode & 0o077:
        raise RuntimeError("Runtime must be private and root-owned")
    if TARGET.is_symlink() or (TARGET.exists() and not allow_existing_target):
        raise RuntimeError("A genealogy site or incomplete preparation already exists: " + str(TARGET))
    if allow_existing_target and not verify_existing:
        raise ValueError("An existing target is allowed only when verifying a private seed")
    if verify_existing:
        if (STAGE.is_symlink() or not STAGE.is_dir() or STAGE.resolve(strict=True) != STAGE
                or STAGE.stat().st_uid != 0 or STAGE.stat().st_mode & 0o077):
            raise RuntimeError("Private seed directory is missing or unsafe")
    elif STAGE.exists() or STAGE.is_symlink():
        raise RuntimeError("A genealogy site or incomplete preparation already exists: " + str(STAGE))
    if shutil.disk_usage(WORK).free < 20 * 1024**3:
        raise RuntimeError("At least 20 GiB of free space is required")
    for container in (WEB, DATABASE):
        if capture("docker", "inspect", "-f", "{{.State.Running}}", container) != "true":
            raise RuntimeError("Required container is not running: " + container)
    mount = capture("docker", "inspect", "-f",
                    '{{range .Mounts}}{{if eq .Destination "/var/www/html"}}'
                    '{{.Source}}{{end}}{{end}}', WEB)
    if mount != str(WORK / "www"):
        raise RuntimeError("WordPress document root mount differs")
    if capture("docker", "network", "inspect", DB_NETWORK,
               "--format", "{{.Internal}}") != "true":
        raise RuntimeError("Expected the internal database network")


def verify_release(path):
    path = Path(path)
    if path.is_symlink():
        raise RuntimeError("Release directory must not be a symlink")
    path = path.resolve(strict=True)
    if path.is_relative_to(WORK / "www"):
        raise RuntimeError("Release must be outside the web root")
    manifest_path = path / "manifest.json"
    plugin = path / "plugin"
    if manifest_path.is_symlink() or plugin.is_symlink():
        raise RuntimeError("Release manifest and plugin must not be symlinks")
    record = json.loads(manifest_path.read_text())
    commit = record.get("commit")
    if (record.get("branch") != BUILD.BRANCH or not isinstance(commit, str)
            or not re.fullmatch(r"[a-f0-9]{40,64}", commit)):
        raise RuntimeError("Invalid development release manifest")
    if BUILD.manifest(plugin, commit) != record:
        raise RuntimeError("Plugin release differs from its manifest")
    if not (plugin / "genealogical-tree.php").is_file() or not (
            plugin / "vendor/autoload.php").is_file():
        raise RuntimeError("Plugin or Composer autoloader missing")
    return path, commit


def source_prefix():
    code = r"""
global $wpdb;
if (DB_NAME !== 'wordpress' || is_multisite()
    || realpath(ABSPATH) !== '/var/www/html/dev.mxtracks/wordpress'
    || realpath(wp_upload_dir()['basedir']) !== '/var/www/html/dev.mxtracks/wordpress/wp-content/uploads') {
    WP_CLI::error('Unexpected source site configuration');
}
echo $wpdb->prefix;
"""
    prefix = capture("docker", "exec", WEB, "wp", "--allow-root", "--skip-plugins",
                     "--skip-themes", "--skip-packages",
                     "--path=/var/www/html/dev.mxtracks/wordpress", "eval", code)
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix):
        raise RuntimeError("Invalid source WordPress table prefix")
    engines = mysql(
        "SELECT COUNT(*), SUM(engine <> 'InnoDB') FROM information_schema.tables "
        "WHERE table_schema='wordpress' AND table_type='BASE TABLE';\n")
    if not re.fullmatch(r"[1-9][0-9]*\s+0", engines):
        raise RuntimeError("Source database is empty or contains non-InnoDB tables")
    check_special_objects("wordpress")
    check_rewrite_tables("wordpress", prefix)
    return prefix


def check_rewrite_tables(schema, prefix, query=None):
    if schema not in ("wordpress", SQL.SCHEMA) or not re.fullmatch(
            r"[a-zA-Z0-9_]{1,40}", prefix):
        raise ValueError("Unexpected schema or table prefix")
    if query is None:
        query = mysql
    result = query(
        "SELECT COUNT(*) FROM information_schema.tables t "
        "LEFT JOIN information_schema.table_constraints c ON "
        "c.table_schema=t.table_schema AND c.table_name=t.table_name "
        "AND c.constraint_type='PRIMARY KEY' "
        f"WHERE t.table_schema='{schema}' AND t.table_type='BASE TABLE' "
        f"AND (BINARY LEFT(t.table_name, {len(prefix)}) <> BINARY '{prefix}' "
        "OR c.table_name IS NULL);\n")
    if result != "0":
        raise RuntimeError(schema + " has tables without the WordPress prefix or a primary key; "
                           "WP-CLI would not rewrite all copied data")


def check_special_objects(schema):
    if schema not in ("wordpress", SQL.SCHEMA):
        raise ValueError("Unexpected schema")
    special = mysql(
        "SELECT "
        f"(SELECT COUNT(*) FROM information_schema.views WHERE table_schema='{schema}'),"
        f"(SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema='{schema}'),"
        f"(SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema='{schema}'),"
        f"(SELECT COUNT(*) FROM information_schema.events WHERE event_schema='{schema}'),"
        "(SELECT COUNT(*) FROM information_schema.key_column_usage "
        f"WHERE table_schema='{schema}' AND referenced_table_schema IS NOT NULL "
        f"AND referenced_table_schema <> '{schema}');\n")
    if special != "0\t0\t0\t0\t0":
        raise RuntimeError(schema + " contains views, routines, triggers, events or cross-schema keys")


def verify_core(site):
    version_file = site / "wp-includes/version.php"
    content = version_file.read_text(encoding="utf-8")
    matches = re.findall(r"(?m)^\s*\$wp_version\s*=\s*'([0-9]+(?:\.[0-9]+){1,2})';\s*$", content)
    if len(matches) != 1:
        raise RuntimeError("Cannot determine an unambiguous stable WordPress version")
    version = matches[0]
    response = capture("curl", "--fail", "--silent", "--show-error", "--max-time", "30",
                       "--proto", "=https",
                       "https://api.wordpress.org/core/checksums/1.0/?version=" +
                       version + "&locale=en_US")
    checksums = json.loads(response).get("checksums")
    if not isinstance(checksums, dict) or not checksums:
        raise RuntimeError("Official WordPress core checksums unavailable")
    expected = {}
    for name, digest in checksums.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise RuntimeError("Invalid WordPress checksum record")
        if name.startswith(("wp-admin/", "wp-includes/")) or COPY.ROOT_FILES.fullmatch(name):
            if (name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/"))
                    or not re.fullmatch(r"[a-f0-9]{32}", digest)):
                raise RuntimeError("Invalid WordPress checksum entry: " + name)
            expected[name] = digest
    if not {"wp-includes/version.php", "wp-admin/index.php", "index.php"} <= expected.keys():
        raise RuntimeError("Incomplete official WordPress checksum manifest")
    actual = {}
    for directory in ("wp-admin", "wp-includes"):
        root = site / directory
        for path in root.rglob("*"):
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise RuntimeError("Unsupported core entry: " + str(path))
            if path.is_file():
                actual[path.relative_to(site).as_posix()] = path
    for path in site.iterdir():
        if COPY.ROOT_FILES.fullmatch(path.name):
            if path.is_symlink() or not path.is_file():
                raise RuntimeError("Unsupported core entry: " + str(path))
            actual[path.name] = path
    if actual.keys() != expected.keys():
        missing = sorted(expected.keys() - actual.keys())
        extra = sorted(actual.keys() - expected.keys())
        raise RuntimeError(f"WordPress core files differ from upstream: missing={missing}, extra={extra}")
    for name, path in actual.items():
        digest = hashlib.md5(usedforsecurity=False)
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != expected[name]:
            raise RuntimeError("WordPress core checksum mismatch: " + name)
    return version


def verify_theme(theme, archive):
    style = (theme / "style.css").read_text(encoding="utf-8")
    versions = re.findall(r"(?m)^\s*Version:\s*([0-9]+(?:\.[0-9]+){1,2})\s*$", style)
    if len(versions) != 1:
        raise RuntimeError("Cannot determine an unambiguous theme version")
    version = versions[0]
    run("curl", "--fail", "--silent", "--show-error", "--max-time", "120",
        "--max-filesize", "50000000", "--proto", "=https", "--output", str(archive),
        "https://downloads.wordpress.org/theme/twentytwentyfive." + version + ".zip")
    if archive.stat().st_size > 50_000_000:
        raise RuntimeError("Theme archive is too large")
    actual = {}
    for path in theme.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise RuntimeError("Unsupported theme entry: " + str(path))
        if path.is_file():
            actual[path.relative_to(theme).as_posix()] = path
    expected = {}
    total = 0
    with zipfile.ZipFile(archive) as source:
        for item in source.infolist():
            name = item.filename
            parts = name.rstrip("/").split("/")
            mode = (item.external_attr >> 16) & 0xFFFF
            kind = stat.S_IFMT(mode)
            if (not name.startswith("twentytwentyfive/") or "\\" in name
                    or any(part in ("", ".", "..") for part in parts)
                    or kind not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)):
                raise RuntimeError("Unsupported theme archive entry: " + name)
            if item.is_dir():
                continue
            relative = "/".join(parts[1:])
            if not relative or relative in expected:
                raise RuntimeError("Duplicate or invalid theme archive entry: " + name)
            total += item.file_size
            if item.file_size > 20_000_000 or total > 200_000_000:
                raise RuntimeError("Unpacked theme archive is too large")
            expected[relative] = item
        if not {"style.css", "functions.php"} <= expected.keys():
            raise RuntimeError("Incomplete official theme archive")
        if actual.keys() != expected.keys():
            missing = sorted(expected.keys() - actual.keys())
            extra = sorted(actual.keys() - expected.keys())
            raise RuntimeError(f"Theme files differ from upstream: missing={missing}, extra={extra}")
        for name, path in actual.items():
            official_hash = hashlib.sha256()
            local_hash = hashlib.sha256()
            with source.open(expected[name]) as official, path.open("rb") as local:
                for block in iter(lambda: official.read(1024 * 1024), b""):
                    official_hash.update(block)
                for block in iter(lambda: local.read(1024 * 1024), b""):
                    local_hash.update(block)
            if official_hash.digest() != local_hash.digest():
                raise RuntimeError("Theme checksum mismatch: " + name)
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return version, digest.hexdigest()


def secure_tree(path, uploads):
    def fail_walk(error):
        raise error

    for directory, dirs, files in os.walk(path, followlinks=False, onerror=fail_walk):
        root = Path(directory)
        if root.is_symlink():
            raise RuntimeError("Unexpected symlink in staging: " + str(root))
        owner = 33 if root == uploads or root.is_relative_to(uploads) else 0
        os.chown(root, owner, 33)
        os.chmod(root, 0o750)
        for name in dirs + files:
            entry = root / name
            if entry.is_symlink():
                raise RuntimeError("Unexpected symlink in staging: " + str(entry))
        for name in files:
            entry = root / name
            if not entry.is_file():
                raise RuntimeError("Unexpected special file in staging: " + str(entry))
            os.chown(entry, owner, 33)
            os.chmod(entry, 0o640)


def check_tree_permissions(path, uploads, system_owner=0, web_owner=33, group=33):
    def fail_walk(error):
        raise error

    for directory, dirs, files in os.walk(path, followlinks=False, onerror=fail_walk):
        root = Path(directory)
        owner = web_owner if root == uploads or root.is_relative_to(uploads) else system_owner
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_gid != group
                or stat.S_IMODE(info.st_mode) != 0o750):
            raise RuntimeError("Unexpected private seed directory permissions: " + str(root))
        for name in dirs + files:
            entry = root / name
            info = entry.lstat()
            if name in dirs:
                if not stat.S_ISDIR(info.st_mode):
                    raise RuntimeError("Unexpected private seed entry: " + str(entry))
            elif (not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_gid != group
                  or stat.S_IMODE(info.st_mode) != 0o640):
                raise RuntimeError("Unexpected private seed file permissions: " + str(entry))


def wp_command(site, skip_plugins=True):
    image = capture("docker", "inspect", "-f", "{{.Image}}", WEB)
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("Unexpected WordPress container image ID")
    wp = ["docker", "run", "--rm", "--network", DB_NETWORK,
          "--user", "33:33", "--env", "HOME=/tmp",
          "--mount", f"type=bind,src={site},dst=/site",
          "--entrypoint", "wp", image, "--path=/site",
          "--skip-themes", "--skip-packages"]
    if skip_plugins:
        wp.append("--skip-plugins")
    return wp


def sanitize_database(site, prefix):
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix):
        raise ValueError("Invalid WordPress table prefix")
    wp = wp_command(site)
    for scheme in ("http", "https"):
        run(*wp, "search-replace", scheme + "://dev.mxtracks.info/",
            "https://genealogie.mxtracks.info/", "--all-tables-with-prefix")
    run(*wp, "search-replace",
        r"(?<![@a-zA-Z0-9._-])dev[.]mxtracks[.]info(?![a-zA-Z0-9._-])",
        "genealogie.mxtracks.info", prefix + "posts", "--include-columns=post_content",
        "--regex", "--regex-flags=i")
    run(*wp, "eval", SANITIZE)
    run(*wp, "eval", (ROOT / "genealogie-domain-audit.php").read_text().removeprefix("<?php\n"))


def activate_plugin(site):
    checkpoint = STAGE / "before-plugin-activation.sql"
    with checkpoint.open("xb") as stream:
        run("docker", "exec", DATABASE, "mysqldump",
            "--defaults-extra-file=/run/restore-client.cnf",
            "--single-transaction", "--quick", "--no-tablespaces",
            "--skip-triggers", "--skip-add-locks", "--set-gtid-purged=OFF",
            "--hex-blob", SQL.SCHEMA, stdout=stream)
    if checkpoint.stat().st_size == 0:
        raise RuntimeError("Pre-activation database dump is empty")
    digest = hashlib.sha256()
    with checkpoint.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    (STAGE / "before-plugin-activation.sha256").write_text(digest.hexdigest() + "\n")
    run(*wp_command(site), "plugin", "activate", "genealogical-tree-develop")
    run(*wp_command(site, skip_plugins=False), "eval", VERIFY_PLUGIN)


def import_database(dump, username, password):
    SQL.validate_credentials(username, password)
    image = capture("docker", "inspect", "-f", "{{.Image}}", DATABASE)
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("Unexpected MySQL container image ID")
    with tempfile.TemporaryDirectory(prefix=".mysql-client-", dir=STAGE) as temporary:
        client = Path(temporary) / "client.cnf"
        with client.open("x") as stream:
            stream.write("[client]\nuser=" + username + "\npassword=" + password +
                         "\nhost=" + DATABASE + "\nprotocol=tcp\n")
        client.chmod(0o600)
        with dump.open("rb") as stream:
            run("docker", "run", "--rm", "-i", "--network", DB_NETWORK,
                "--mount", f"type=bind,src={client},dst=/run/genealogy-client.cnf,readonly",
                "--entrypoint", "mysql", image,
                "--defaults-extra-file=/run/genealogy-client.cnf",
                SQL.SCHEMA, stdin=stream)


def prepare(release):
    guard()
    release, commit = verify_release(release)
    prefix = source_prefix()
    username, password = SQL.new_credentials()
    if mysql(SQL.existence_query(username)) != "0\t0":
        raise RuntimeError("Genealogy schema or generated user already exists")
    STAGE.mkdir(mode=0o700)
    copy_started = dt.datetime.now(dt.timezone.utc).isoformat()
    site = COPY.assemble(SOURCE, STAGE / "site")
    copy_finished = dt.datetime.now(dt.timezone.utc).isoformat()
    core_version = verify_core(site)
    content = site / "wp-content"
    for directory in ("plugins", "mu-plugins", "themes"):
        (content / directory).mkdir()
    COPY.copy_tree(release / "plugin", content / "plugins/genealogical-tree-develop")
    if BUILD.manifest(content / "plugins/genealogical-tree-develop", commit) != json.loads(
            (release / "manifest.json").read_text()):
        raise RuntimeError("Copied plugin release failed manifest verification")
    COPY.copy_tree(SOURCE / "wp-content/themes/twentytwentyfive",
                   content / "themes/twentytwentyfive")
    theme_version, theme_archive_hash = verify_theme(
        content / "themes/twentytwentyfive", STAGE / "twentytwentyfive.zip")
    shutil.copyfile(ROOT / "genealogie-safety.php", content / "mu-plugins/genealogie-safety.php")
    (site / "wp-config.php").write_text(
        CONFIG.render("genealogie.mxtracks.info", DATABASE, username, password, prefix))
    secure_tree(site, content / "uploads")
    dump = STAGE / "wordpress-source.sql"
    dump_started = dt.datetime.now(dt.timezone.utc).isoformat()
    with dump.open("xb") as stream:
        run("docker", "exec", DATABASE, "mysqldump",
            "--defaults-extra-file=/run/restore-client.cnf",
            "--single-transaction", "--quick", "--no-tablespaces",
            "--skip-triggers", "--skip-add-locks", "--set-gtid-purged=OFF",
            "--hex-blob", "wordpress", stdout=stream)
    dump_finished = dt.datetime.now(dt.timezone.utc).isoformat()
    if dump.stat().st_size == 0:
        raise RuntimeError("Source database dump is empty")
    # Never overwrite an existing schema or account. Partial failures require inspection.
    mysql(SQL.create_database_sql(username, password))
    check_database_grants(username)
    import_database(dump, username, password)
    check_special_objects(SQL.SCHEMA)
    check_rewrite_tables(SQL.SCHEMA, prefix)
    sanitize_database(site, prefix)
    activate_plugin(site)
    maintenance = site / ".maintenance"
    maintenance.write_text("<?php $upgrading = time();\n")
    os.chown(maintenance, 0, 33)
    maintenance.chmod(0o640)
    report = {
        "status": "private-seed-only",
        "database": SQL.SCHEMA,
        "database_user": username,
        "table_prefix": prefix,
        "site": str(site),
        "site_sha256": TREE.tree_digest(site),
        "commit": commit,
        "wordpress_core_version": core_version,
        "wordpress_core_checksums": "wordpress.org en_US checksum manifest",
        "theme_version": theme_version,
        "theme_archive_sha256": theme_archive_hash,
        "plugin_activation": "verified in private WordPress CLI",
        "source_consistency": "online database dump and files may differ",
        "file_copy_started_utc": copy_started,
        "file_copy_finished_utc": copy_finished,
        "database_dump_started_utc": dump_started,
        "database_dump_finished_utc": dump_finished,
        "public_rollout_ready": False,
    }
    (STAGE / "seed-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print("Private seed created; no vhost, mirror, DNS or public rollout was configured.")
    print("The database and uploads are online copies and may differ in time.")


def verify_private_seed(allow_existing_target=False):
    guard(verify_existing=True, allow_existing_target=allow_existing_target)
    site_parent = STAGE / "site"
    site = site_parent / "wordpress"
    report_file = STAGE / "seed-report.json"
    for path in (site_parent, site):
        if path.is_symlink() or not path.is_dir() or path.resolve(strict=True) != path:
            raise RuntimeError("Private seed site path is missing or unsafe: " + str(path))
    if report_file.is_symlink() or not report_file.is_file():
        raise RuntimeError("Private seed has no completed report")
    try:
        report = json.loads(report_file.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Invalid private seed report") from error
    if not isinstance(report, dict):
        raise RuntimeError("Invalid private seed report")
    username, prefix, digest = (
        report.get("database_user"), report.get("table_prefix"), report.get("site_sha256"))
    if (report.get("status") != "private-seed-only" or report.get("database") != SQL.SCHEMA
            or report.get("site") != str(site) or report.get("public_rollout_ready") is not False
            or report.get("plugin_activation") != "verified in private WordPress CLI"
            or not isinstance(username, str) or not re.fullmatch(r"genealogy_[0-9a-f]{8}", username)
            or not isinstance(prefix, str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise RuntimeError("Unexpected private seed report")
    if TREE.tree_digest(site) != digest:
        raise RuntimeError("Private seed files differ from preparation report")
    check_tree_permissions(site, site / "wp-content/uploads")
    check_database_grants(username)
    check_special_objects(SQL.SCHEMA)
    check_rewrite_tables(SQL.SCHEMA, prefix)
    wp = wp_command(site, skip_plugins=False)
    run(*wp, "core", "is-installed")
    run(*wp, "plugin", "is-active", "genealogical-tree-develop")
    run(*wp, "eval", VERIFY_PLUGIN)
    run(*wp, "eval", f"""
global $wpdb;
if (DB_NAME !== 'wordpress_genealogie' || DB_USER !== '{username}'
    || DB_HOST !== '{DATABASE}' || $wpdb->prefix !== '{prefix}'
    || WP_HOME !== 'https://genealogie.mxtracks.info/wordpress'
    || WP_SITEURL !== WP_HOME) {{
    WP_CLI::error('Unexpected private seed configuration');
}}
""")
    run(*wp_command(site), "eval",
        (ROOT / "genealogie-domain-audit.php").read_text().removeprefix("<?php\n"))
    if TREE.tree_digest(site) != digest:
        raise RuntimeError("Private seed files changed during verification")
    check_tree_permissions(site, site / "wp-content/uploads")
    print("Private seed files, isolation configuration and plugin checks passed; no site was published.")
    print("The database contents and online source copy are not proven point-in-time consistent.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--confirm-create-isolated-seed", action="store_true")
    action.add_argument("--verify-private-seed", action="store_true")
    args = parser.parse_args()
    if args.confirm_create_isolated_seed and args.release is None:
        parser.error("--release is required when creating a private seed")
    if args.verify_private_seed and args.release is not None:
        parser.error("--release cannot be used when verifying a private seed")
    os.umask(0o077)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.verify_private_seed:
            verify_private_seed()
        else:
            prepare(args.release)


if __name__ == "__main__":
    main()
