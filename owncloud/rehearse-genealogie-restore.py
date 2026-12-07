#!/usr/bin/env python3
"""Rehearse a staged genealogy snapshot using disposable, isolated containers."""

import argparse
import datetime as dt
import fcntl
import gzip
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RESTORE = load("genealogy_restore", ROOT / "owncloud/prepare-genealogie-restore.py")
SEED = load("genealogy_seed", ROOT / "monitoring/prepare-genealogie-seed.py")

VERIFY_ADMIN_UPGRADE = r"""
if (DB_NAME !== 'wordpress_genealogie' || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()) {
    WP_CLI::error('Unexpected target WordPress configuration');
}
$admins = get_users(['role' => 'administrator', 'number' => 1, 'fields' => 'ID']);
if (!$admins) {
    WP_CLI::error('No administrator available to exercise the plugin upgrade');
}
wp_set_current_user((int) $admins[0]);
if (!current_user_can('manage_options')) {
    WP_CLI::error('Selected administrator lacks manage_options');
}
if (!defined('GENEALOGICAL_TREE_VERSION')) {
    WP_CLI::error('Plugin version is unavailable');
}
do_action('admin_init');
if (get_option('genealogical_tree_db_version', '') !== GENEALOGICAL_TREE_VERSION) {
    WP_CLI::error('Plugin administrative version upgrade did not complete');
}
"""

RECOUNT_GENEALOGY_GROUPS = r"""
global $wpdb;
if (DB_NAME !== 'wordpress_genealogie' || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()
    || !taxonomy_exists('gt-family-group')) {
    WP_CLI::error('Unexpected target WordPress configuration');
}
$ids = $wpdb->get_col($wpdb->prepare(
    "SELECT term_taxonomy_id FROM {$wpdb->term_taxonomy} WHERE taxonomy = %s",
    'gt-family-group'
));
if ($wpdb->last_error) {
    WP_CLI::error('Could not read family groups: ' . $wpdb->last_error);
}
if ($ids && !wp_update_term_count_now(array_map('intval', $ids), 'gt-family-group')) {
    WP_CLI::error('Could not recount family groups');
}
if ($wpdb->last_error) {
    WP_CLI::error('Family group recount failed: ' . $wpdb->last_error);
}
"""

RECOUNT_ALL_TAXONOMIES = r"""
global $wpdb;
if (DB_NAME !== 'wordpress_genealogie' || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()) {
    WP_CLI::error('Unexpected target WordPress configuration');
}
$rows = $wpdb->get_results("SELECT taxonomy, term_taxonomy_id FROM {$wpdb->term_taxonomy}", ARRAY_A);
if ($wpdb->last_error || !is_array($rows)) {
    WP_CLI::error('Could not read taxonomies');
}
$groups = [];
foreach ($rows as $row) {
    if (!taxonomy_exists($row['taxonomy'])) {
        WP_CLI::error('Cannot recount unregistered taxonomy: ' . $row['taxonomy']);
    }
    $groups[$row['taxonomy']][] = (int) $row['term_taxonomy_id'];
}
foreach ($groups as $taxonomy => $ids) {
    if (!wp_update_term_count_now($ids, $taxonomy) || $wpdb->last_error) {
        WP_CLI::error('Taxonomy recount failed: ' . $taxonomy);
    }
}
"""

VERIFY_MIRROR_URLS = r"""
global $wpdb;
if (DB_NAME !== 'wordpress_genealogie' || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()
    || WP_HOME !== 'https://genealogie16.mxtracks.info:8443/wordpress'
    || WP_SITEURL !== WP_HOME) {
    WP_CLI::error('Unexpected mirror WordPress configuration');
}
foreach (['home', 'siteurl'] as $name) {
    $value = $wpdb->get_var($wpdb->prepare(
        "SELECT option_value FROM {$wpdb->options} WHERE option_name = %s", $name));
    if ($wpdb->last_error || !is_string($value) || rtrim($value, '/') !== WP_HOME) {
        WP_CLI::error('Mirror URL was not rewritten: ' . $name);
    }
}
$uploads = wp_upload_dir();
if (!empty($uploads['error']) || realpath($uploads['basedir']) !== '/site/wp-content/uploads'
    || strpos($uploads['baseurl'], WP_HOME . '/') !== 0) {
    WP_CLI::error('Mirror uploads directory or URL is not isolated');
}
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def image_id(container):
    image = subprocess.check_output(
        ["docker", "inspect", "-f", "{{.Image}}", container], text=True).strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise RuntimeError("Unexpected container image ID: " + container)
    return image


def check_docker_endpoint():
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        text=True).strip()
    if (endpoint != "unix:///var/run/docker.sock"
            or os.environ.get("DOCKER_HOST", endpoint) != endpoint):
        raise RuntimeError("Restore rehearsal requires beelink's local Docker socket")


def table_prefix(table_list):
    tables = set(table_list.splitlines())
    prefixes = {
        table[:-len("options")] for table in tables if table.endswith("options")
        and {table[:-len("options")] + suffix for suffix in ("posts", "options", "users", "usermeta")}
        <= tables
    }
    if len(prefixes) != 1:
        raise RuntimeError("Expected exactly one WordPress table prefix in the restored database")
    prefix = prefixes.pop()
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix):
        raise RuntimeError("Invalid restored WordPress table prefix")
    return prefix


def check_space(staged, release_size=0):
    docker_root = Path(subprocess.check_output(
        ["docker", "info", "--format", "{{.DockerRootDir}}"], text=True).strip())
    if not docker_root.is_absolute() or docker_root.is_symlink() or not docker_root.is_dir():
        raise RuntimeError("Docker data directory is missing or unsafe")
    docker_root = docker_root.resolve(strict=True)
    entries = json.loads((staged / "site-manifest.json").read_text())
    site_size = sum(entry["size"] for entry in entries if entry["type"] == "file")
    sql_size = 0
    with gzip.open(staged / "wordpress_genealogie.sql.gz", "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            sql_size += len(chunk)
    database_extra = 2 * sql_size + 1024**3
    filesystem_extra = site_size + release_size + 1024**3
    if docker_root.stat().st_dev == RESTORE.RESTORES.stat().st_dev:
        if shutil.disk_usage(docker_root).free < 50 * 1024**3 + database_extra + filesystem_extra:
            raise RuntimeError("Insufficient shared storage for isolated restore rehearsal")
    else:
        if shutil.disk_usage(docker_root).free < 50 * 1024**3 + database_extra:
            raise RuntimeError("Insufficient Docker storage for isolated restore rehearsal")
        if shutil.disk_usage(RESTORE.RESTORES).free < 20 * 1024**3 + filesystem_extra:
            raise RuntimeError("Insufficient staging storage for isolated restore rehearsal")


def import_dump(container, dump):
    command = ["docker", "exec", "-i", container, "mysql",
               "--defaults-extra-file=/run/genealogy-client.cnf", SEED.SQL.SCHEMA]
    with gzip.open(dump, "rb") as source:
        process = subprocess.Popen(command, stdin=subprocess.PIPE)
        try:
            shutil.copyfileobj(source, process.stdin, 1024 * 1024)
            process.stdin.close()
            status = process.wait()
        except BaseException:
            process.stdin.close()
            process.terminate()
            process.wait()
            raise
    if status:
        raise subprocess.CalledProcessError(status, command)


def wait_mysql(container):
    for _ in range(90):
        result = subprocess.run(
            ["docker", "exec", container, "mysql",
             "--defaults-extra-file=/run/genealogy-client.cnf",
             "--batch", "--skip-column-names", "-e", "SELECT 1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            return
        time.sleep(2)
    raise RuntimeError("Disposable MySQL did not become ready")


def prepare_upgrade(site, temporary, release, commit, record):
    plugin = site / "wp-content/plugins/genealogical-tree-develop"
    if plugin.is_symlink() or not plugin.is_dir():
        raise RuntimeError("Expected development plugin in restored site")
    plugin.rename(temporary / "original-plugin")
    SEED.COPY.copy_tree(release / "plugin", plugin)
    if SEED.BUILD.manifest(plugin, commit) != record:
        raise RuntimeError("Copied upgrade release differs from its manifest")
    SEED.secure_tree(plugin, site / "wp-content/uploads")


def verify_composer_phar(path, expected):
    if path is None or not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
        raise RuntimeError("Upgrade rehearsal requires a Composer PHAR and its trusted SHA-256")
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        raise RuntimeError("Composer PHAR is missing or unsafe")
    if RESTORE.checksum(path) != expected:
        raise RuntimeError("Composer PHAR checksum does not match the trusted SHA-256")
    return path.resolve(strict=True)


def check_upgrade_platform(site, temporary, wordpress_image, composer, digest):
    local_composer = temporary / "composer.phar"
    shutil.copyfile(composer, local_composer)
    if RESTORE.checksum(local_composer) != digest:
        raise RuntimeError("Composer PHAR changed while copying")
    local_composer.chmod(0o644)
    run("docker", "run", "--rm", "--network", "none", "--user", "33:33",
        "--env", "HOME=/tmp", "--env", "COMPOSER_HOME=/tmp/composer",
        "--mount", f"type=bind,src={site},dst=/site,readonly",
        "--mount", f"type=bind,src={local_composer},dst=/composer.phar,readonly",
        "--workdir", "/site/wp-content/plugins/genealogical-tree-develop",
        "--entrypoint", "php", wordpress_image, "/composer.phar",
        "check-platform-reqs", "--no-dev", "--no-interaction", "--no-plugins", "--no-scripts")


def reset_disposable(database, prefix):
    if not re.fullmatch(r"genealogy-restore-db-[a-f0-9]{16}", database):
        raise RuntimeError("Reset requires the uniquely named disposable database container")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix):
        raise RuntimeError("Invalid WordPress table prefix")
    tables = {name: "`" + prefix + name + "`" for name in (
        "posts", "postmeta", "comments", "commentmeta", "term_relationships",
        "term_taxonomy", "termmeta")}
    command = ["docker", "exec", "-i", database, "mysql",
               "--defaults-extra-file=/run/genealogy-client.cnf",
               "--batch", "--skip-column-names", SEED.SQL.SCHEMA]
    required = ",".join("'" + prefix + name + "'" for name in tables)
    objects = subprocess.check_output(
        command, input=(
            "SELECT "
            "(SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() "
            "AND table_name IN (" + required + ") AND engine='InnoDB'),"
            "(SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema=DATABASE()),"
            "(SELECT COUNT(*) FROM information_schema.key_column_usage "
            "WHERE table_schema=DATABASE() AND referenced_table_schema IS NOT NULL);"),
        text=True).strip()
    if objects != "7\t0\t0":
        raise RuntimeError("Disposable reset requires InnoDB tables without triggers or foreign keys")
    query = f"""
SELECT COUNT(*) FROM {tables['posts']} child
JOIN {tables['posts']} parent ON child.post_parent=parent.ID
WHERE parent.post_type IN ('gt-member','gt-family','gt-tree')
AND child.post_type NOT IN ('gt-member','gt-family','gt-tree','attachment');
"""
    children = subprocess.check_output(command, input=query, text=True).strip()
    if children != "0":
        raise RuntimeError("Non-genealogy posts depend on genealogy parents; reset refused")
    query = f"""
CREATE TEMPORARY TABLE genealogy_reset_ids (id BIGINT UNSIGNED PRIMARY KEY) ENGINE=InnoDB;
START TRANSACTION;
INSERT INTO genealogy_reset_ids SELECT ID FROM {tables['posts']}
WHERE post_type IN ('gt-member','gt-family','gt-tree');
SELECT COUNT(*) FROM genealogy_reset_ids;
UPDATE {tables['posts']} p JOIN genealogy_reset_ids g ON p.post_parent=g.id
SET p.post_parent=0 WHERE p.post_type='attachment';
DELETE m FROM {tables['commentmeta']} m
JOIN {tables['comments']} c ON c.comment_ID=m.comment_id
JOIN genealogy_reset_ids g ON c.comment_post_ID=g.id;
DELETE c FROM {tables['comments']} c JOIN genealogy_reset_ids g ON c.comment_post_ID=g.id;
DELETE m FROM {tables['postmeta']} m JOIN genealogy_reset_ids g ON m.post_id=g.id;
DELETE m FROM {tables['termmeta']} m
JOIN {tables['term_taxonomy']} t ON t.term_id=m.term_id AND t.taxonomy='gt-family-group'
JOIN genealogy_reset_ids g ON CAST(m.meta_value AS UNSIGNED)=g.id
WHERE m.meta_key='tree_page' AND m.meta_value REGEXP '^[0-9]+$';
DELETE r FROM {tables['term_relationships']} r JOIN genealogy_reset_ids g ON r.object_id=g.id;
DELETE p FROM {tables['posts']} p JOIN genealogy_reset_ids g ON p.ID=g.id;
SELECT COUNT(*) FROM {tables['posts']} WHERE post_type IN ('gt-member','gt-family','gt-tree');
COMMIT;
"""
    result = subprocess.check_output(command, input=query, text=True).split()
    if len(result) != 2 or not result[0].isdigit() or result[1] != "0":
        raise RuntimeError("Unexpected disposable reset result")
    return int(result[0])


def reset_groups_disposable(database, prefix):
    if not re.fullmatch(r"genealogy-restore-db-[a-f0-9]{16}", database):
        raise RuntimeError("Reset requires the uniquely named disposable database container")
    if not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", prefix):
        raise RuntimeError("Invalid WordPress table prefix")
    t = {name: "`" + prefix + name + "`" for name in (
        "posts", "postmeta", "comments", "commentmeta", "term_relationships",
        "term_taxonomy", "termmeta", "terms", "options")}
    command = ["docker", "exec", "-i", database, "mysql",
               "--defaults-extra-file=/run/genealogy-client.cnf",
               "--batch", "--skip-column-names", SEED.SQL.SCHEMA]
    required = ",".join("'" + prefix + name + "'" for name in t)
    checks = subprocess.check_output(command, input=f"""
SELECT
 (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()
  AND table_name IN ({required}) AND engine='InnoDB'),
 (SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema=DATABASE()),
 (SELECT COUNT(*) FROM information_schema.key_column_usage
  WHERE table_schema=DATABASE() AND referenced_table_schema IS NOT NULL),
 (SELECT COUNT(*) FROM {t['posts']} c JOIN {t['posts']} p ON c.post_parent=p.ID
  LEFT JOIN {t['posts']} original ON original.ID=p.post_parent
  WHERE (p.post_type IN ('gt-member','gt-family','gt-tree')
   AND c.post_type NOT IN ('gt-member','gt-family','gt-tree','attachment','revision'))
   OR (p.post_type='revision' AND original.post_type IN ('gt-member','gt-family','gt-tree')
   AND c.post_type <> 'attachment')),
 (SELECT COUNT(*) FROM {t['term_taxonomy']} g
  JOIN {t['term_taxonomy']} other ON other.term_id=g.term_id
  AND other.term_taxonomy_id<>g.term_taxonomy_id WHERE g.taxonomy='gt-family-group'),
 (SELECT COUNT(*) FROM {t['term_taxonomy']} g JOIN {t['term_relationships']} r
  ON r.term_taxonomy_id=g.term_taxonomy_id LEFT JOIN {t['posts']} p ON p.ID=r.object_id
  WHERE g.taxonomy='gt-family-group' AND
  (p.ID IS NULL OR p.post_type NOT IN ('gt-member','gt-family','gt-tree')));
""", text=True).strip()
    if checks != "9\t0\t0\t0\t0\t0":
        raise RuntimeError("Disposable group reset refused unsupported schema, shared groups or non-genealogy references")
    query = f"""
CREATE TEMPORARY TABLE genealogy_reset_ids (id BIGINT UNSIGNED PRIMARY KEY) ENGINE=InnoDB;
CREATE TEMPORARY TABLE genealogy_reset_groups
 (term_id BIGINT UNSIGNED PRIMARY KEY, taxonomy_id BIGINT UNSIGNED UNIQUE) ENGINE=InnoDB;
START TRANSACTION;
INSERT INTO genealogy_reset_ids SELECT ID FROM {t['posts']}
 WHERE post_type IN ('gt-member','gt-family','gt-tree');
INSERT INTO genealogy_reset_ids SELECT child.ID FROM {t['posts']} child
 JOIN {t['posts']} parent ON child.post_parent=parent.ID
 WHERE child.post_type='revision' AND parent.post_type IN ('gt-member','gt-family','gt-tree');
INSERT INTO genealogy_reset_groups SELECT term_id,term_taxonomy_id FROM {t['term_taxonomy']}
 WHERE taxonomy='gt-family-group';
SELECT COUNT(*) FROM genealogy_reset_ids;
SELECT COUNT(*) FROM genealogy_reset_groups;
UPDATE {t['posts']} p JOIN genealogy_reset_ids g ON p.post_parent=g.id
 SET p.post_parent=0 WHERE p.post_type='attachment';
DELETE m FROM {t['commentmeta']} m JOIN {t['comments']} c ON c.comment_ID=m.comment_id
 JOIN genealogy_reset_ids g ON c.comment_post_ID=g.id;
DELETE c FROM {t['comments']} c JOIN genealogy_reset_ids g ON c.comment_post_ID=g.id;
DELETE m FROM {t['postmeta']} m JOIN genealogy_reset_ids g ON m.post_id=g.id;
DELETE r FROM {t['term_relationships']} r JOIN genealogy_reset_ids g ON r.object_id=g.id;
DELETE p FROM {t['posts']} p JOIN genealogy_reset_ids g ON p.ID=g.id;
DELETE m FROM {t['termmeta']} m JOIN genealogy_reset_groups g ON m.term_id=g.term_id;
DELETE tax FROM {t['term_taxonomy']} tax JOIN genealogy_reset_groups g
 ON tax.term_taxonomy_id=g.taxonomy_id;
DELETE term FROM {t['terms']} term JOIN genealogy_reset_groups g ON term.term_id=g.term_id;
DELETE FROM {t['options']} WHERE option_name IN
 ('genealogical_tree_last_imported_group','genealogical_tree_last_exported_group');
SELECT COUNT(*) FROM {t['posts']} WHERE post_type IN ('gt-member','gt-family','gt-tree');
SELECT COUNT(*) FROM {t['term_taxonomy']} WHERE taxonomy='gt-family-group';
COMMIT;
"""
    result = subprocess.check_output(command, input=query, text=True).split()
    if len(result) != 4 or not all(item.isdigit() for item in result) or result[2:] != ["0", "0"]:
        raise RuntimeError("Unexpected disposable group reset result")
    return int(result[0]), int(result[1])


def rehearse(snapshot_id, release=None, reset=False, mirror=False, reset_groups=False,
             composer_phar=None, composer_sha256=None, http=False, *, require_managed=False):
    if sum((release is not None, reset, mirror, reset_groups, http)) > 1:
        raise RuntimeError("Run upgrade, reset, mirror and HTTP rehearsals separately")
    RESTORE.verify_staged(snapshot_id, require_managed=require_managed)
    staged = RESTORE.RESTORES / snapshot_id
    commit = None
    record = None
    release_hash = None
    release_size = 0
    if release is not None:
        composer_phar = verify_composer_phar(composer_phar, composer_sha256)
        release, commit = SEED.verify_release(release)
        record = json.loads((release / "manifest.json").read_text())
        release_hash = RESTORE.checksum(release / "manifest.json")
        release_size = sum(path.stat().st_size for path in (release / "plugin").rglob("*")
                           if path.is_file())
    elif composer_phar is not None or composer_sha256 is not None:
        raise RuntimeError("Composer is only used for an upgrade rehearsal")
    report_name = ("http-rehearsal.json" if http else "mirror-rehearsal.json" if mirror else
                   "group-reset-rehearsal.json" if reset_groups else "reset-rehearsal.json" if reset else
                   "upgrade-rehearsal-" + commit + ".json" if commit else
                   "rehearsal-report.json")
    path = staged / report_name
    if path.is_symlink() or path.exists():
        raise RuntimeError("Rehearsal report already exists; preserve or remove it explicitly")
    dump_hash = RESTORE.checksum(staged / "wordpress_genealogie.sql.gz")
    site_manifest_hash = RESTORE.checksum(staged / "site-manifest.json")
    RESTORE.verify_staged(snapshot_id, require_managed=require_managed)
    check_docker_endpoint()
    check_space(staged, release_size)
    mysql_image = image_id(SEED.DATABASE)
    wordpress_image = image_id(SEED.WEB)
    token = secrets.token_hex(8)
    network = "genealogy-restore-" + token
    database = "genealogy-restore-db-" + token
    username, password = SEED.SQL.new_credentials()
    root_password = secrets.token_hex(32)
    created_network = False
    created_database = False
    with tempfile.TemporaryDirectory(prefix=".genealogy-rehearsal-", dir=RESTORE.RESTORES) as temp:
        temporary = Path(temp)
        site = temporary / "site"
        SEED.COPY.copy_tree(staged / "wordpress", site)
        if RESTORE.tree_manifest(site) != json.loads((staged / "site-manifest.json").read_text()):
            raise RuntimeError("Rehearsal site copy differs from the verified staged snapshot")
        client = temporary / "client.cnf"
        client.write_text(f"[client]\nuser={username}\npassword={password}\n"
                          "host=127.0.0.1\nprotocol=tcp\n")
        client.chmod(0o600)
        env = {**os.environ, "MYSQL_ROOT_PASSWORD": root_password,
               "MYSQL_DATABASE": SEED.SQL.SCHEMA, "MYSQL_USER": username,
               "MYSQL_PASSWORD": password}
        try:
            run("docker", "network", "create", "--internal", network, stdout=subprocess.DEVNULL)
            created_network = True
            run("docker", "create", "--name", database, "--network", network,
                "--env", "MYSQL_ROOT_PASSWORD", "--env", "MYSQL_DATABASE",
                "--env", "MYSQL_USER", "--env", "MYSQL_PASSWORD",
                "--mount", f"type=bind,src={client},dst=/run/genealogy-client.cnf,readonly",
                mysql_image, env=env, stdout=subprocess.DEVNULL)
            created_database = True
            run("docker", "start", database, stdout=subprocess.DEVNULL)
            wait_mysql(database)
            if (RESTORE.checksum(staged / "wordpress_genealogie.sql.gz") != dump_hash
                    or RESTORE.checksum(staged / "site-manifest.json") != site_manifest_hash):
                raise RuntimeError("Staged snapshot changed during rehearsal")
            import_dump(database, staged / "wordpress_genealogie.sql.gz")
            if RESTORE.checksum(staged / "wordpress_genealogie.sql.gz") != dump_hash:
                raise RuntimeError("Staged database dump changed during import")
            tables = subprocess.check_output(
                ["docker", "exec", database, "mysql",
                 "--defaults-extra-file=/run/genealogy-client.cnf",
                 "--batch", "--skip-column-names", SEED.SQL.SCHEMA, "-e", "SHOW TABLES"],
                text=True)
            prefix = table_prefix(tables)
            (site / "wp-config.php").write_text(
                SEED.CONFIG.render("genealogie16.mxtracks.info" if mirror else
                                   "genealogie.mxtracks.info", database, username, password, prefix))
            (site / ".maintenance").unlink(missing_ok=True)
            SEED.secure_tree(site, site / "wp-content/uploads")
            wp = ["docker", "run", "--rm", "--network", network, "--user", "33:33",
                  "--env", "HOME=/tmp", "--mount", f"type=bind,src={site},dst=/site",
                  "--entrypoint", "wp", wordpress_image, "--path=/site",
                  "--skip-themes", "--skip-packages"]
            if mirror:
                def query(sql):
                    return subprocess.check_output(
                        ["docker", "exec", "-i", database, "mysql",
                         "--defaults-extra-file=/run/genealogy-client.cnf",
                         "--batch", "--skip-column-names", SEED.SQL.SCHEMA],
                        input=sql, text=True).strip()

                SEED.check_rewrite_tables(SEED.SQL.SCHEMA, prefix, query)
                for scheme in ("http", "https"):
                    run(*wp, "--skip-plugins", "search-replace",
                        scheme + "://genealogie.mxtracks.info/",
                        "https://genealogie16.mxtracks.info:8443/", "--all-tables-with-prefix")
                run(*wp, "--skip-plugins", "search-replace",
                    r"(?<![@a-zA-Z0-9._-])genealogie[.]mxtracks[.]info(?![a-zA-Z0-9._-])",
                    "genealogie16.mxtracks.info:8443", prefix + "posts",
                    "--include-columns=post_content", "--regex", "--regex-flags=i")
                audit = (ROOT / "monitoring/genealogie-domain-audit.php").read_text().removeprefix("<?php\n")
                run(*wp, "--skip-plugins", "eval", audit)
                run(*wp, "--skip-plugins", "eval", VERIFY_MIRROR_URLS)
            run(*wp, "eval", SEED.VERIFY_PLUGIN)
            run(*wp, "core", "is-installed")
            if http:
                HTTP = load("genealogy_http_rehearsal", ROOT / "owncloud/rehearse-genealogie-http.py")
                HTTP.rehearse(site, temporary, wordpress_image, network)
            reset_count = None
            if reset:
                reset_count = reset_disposable(database, prefix)
                run(*wp, "eval", RECOUNT_GENEALOGY_GROUPS)
                run(*wp, "eval", SEED.VERIFY_PLUGIN)
                run(*wp, "core", "is-installed")
            group_count = None
            if reset_groups:
                reset_count, group_count = reset_groups_disposable(database, prefix)
                run(*wp, "eval", RECOUNT_ALL_TAXONOMIES)
                run(*wp, "eval", SEED.VERIFY_PLUGIN)
                run(*wp, "core", "is-installed")
            if release is not None:
                prepare_upgrade(site, temporary, release, commit, record)
                check_upgrade_platform(site, temporary, wordpress_image, composer_phar, composer_sha256)
                run(*wp, "plugin", "is-active", "genealogical-tree-develop")
                run(*wp, "eval", SEED.VERIFY_PLUGIN)
                run(*wp, "eval", VERIFY_ADMIN_UPGRADE)
                run(*wp, "eval", SEED.VERIFY_PLUGIN)
                run(*wp, "core", "is-installed")
                if RESTORE.checksum(release / "manifest.json") != release_hash:
                    raise RuntimeError("Upgrade release manifest changed during rehearsal")
        finally:
            try:
                if created_database:
                    run("docker", "rm", "-fv", database, stdout=subprocess.DEVNULL)
            finally:
                if created_network:
                    run("docker", "network", "rm", network, stdout=subprocess.DEVNULL)
    RESTORE.verify_staged(snapshot_id, require_managed=require_managed)
    if (RESTORE.checksum(staged / "wordpress_genealogie.sql.gz") != dump_hash
            or RESTORE.checksum(staged / "site-manifest.json") != site_manifest_hash):
        raise RuntimeError("Staged snapshot changed during rehearsal")
    if release is not None:
        verified_release, verified_commit = SEED.verify_release(release)
        if (verified_release != release or verified_commit != commit
                or RESTORE.checksum(release / "manifest.json") != release_hash):
            raise RuntimeError("Upgrade release changed during rehearsal")
        verify_composer_phar(composer_phar, composer_sha256)
    report = {
        "snapshot": snapshot_id,
        "database_sha256": dump_hash,
        "site_manifest_sha256": site_manifest_hash,
        "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mysql_image": mysql_image,
        "wordpress_image": wordpress_image,
        "result": ("disposable-http-wordpress-verified" if http else
                   "disposable-mirror-rewrite-verified" if mirror else
                   "disposable-group-reset-verified" if reset_groups else
                   "disposable-post-reset-verified" if reset else
                   "disposable-upgrade-verified" if commit else "disposable-restore-verified"),
        "consistency": "online-files-and-db-may-differ",
    }
    if commit:
        report["release_commit"] = commit
        report["release_manifest_sha256"] = release_hash
        report["composer_sha256"] = composer_sha256
    if reset:
        report["deleted_genealogy_posts"] = reset_count
        report["limitations"] = ("Media and family groups retained; references other than "
                                 "family-group tree_page and other taxonomies are not reconciled. "
                                 "Not a complete reset.")
    if reset_groups:
        report["deleted_genealogy_posts_and_revisions"] = reset_count
        report["deleted_family_groups"] = group_count
        report["limitations"] = ("All attachments retained; arbitrary references outside genealogy "
                                 "records and import/export scratch files are not reconciled. "
                                 "This is not a live reset.")
    with path.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print("Disposable " + ("WordPress HTTP" if http else "mirror rewrite" if mirror else "group reset" if reset_groups else "post reset" if reset
                           else "upgrade" if commit else "restoration") +
          " verified; no running site or database was changed.")


def interrupted(signum, frame):
    raise SystemExit("Restore rehearsal interrupted: " + str(signum))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, help="Staged Back In Time snapshot ID")
    parser.add_argument("--release", type=Path,
                        help="Also test a prepared release against the disposable restoration")
    parser.add_argument("--composer-phar", type=Path,
                        help="Trusted Composer PHAR for checking the target PHP platform")
    parser.add_argument("--composer-sha256",
                        help="Independently verified SHA-256 of the Composer PHAR")
    parser.add_argument("--rehearse-post-reset", action="store_true",
                        help="Remove genealogy posts in disposable restoration only; keep media and groups")
    parser.add_argument("--rehearse-mirror", action="store_true",
                        help="Rewrite primary URLs in a disposable mirror restoration")
    parser.add_argument("--rehearse-group-reset", action="store_true",
                        help="Remove genealogy posts and unshared family groups in disposable restoration")
    parser.add_argument("--rehearse-http", action="store_true",
                        help="Test protected WordPress login and media with a disposable database")
    args = parser.parse_args()
    if not (bool(args.release) == bool(args.composer_phar) == bool(args.composer_sha256)):
        parser.error("--release requires --composer-phar and --composer-sha256, and vice versa")
    os.umask(0o077)
    RESTORE.guard()
    signal.signal(signal.SIGTERM, interrupted)
    with RESTORE.LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rehearse(args.snapshot, args.release, args.rehearse_post_reset, args.rehearse_mirror,
                 args.rehearse_group_reset, args.composer_phar, args.composer_sha256,
                 args.rehearse_http)


if __name__ == "__main__":
    main()
