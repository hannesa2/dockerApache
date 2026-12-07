#!/usr/bin/env python3
"""Publish verified private genealogy seed files to the blocked web root."""

import argparse
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat


ROOT = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SEED = load("genealogy_seed", ROOT / "prepare-genealogie-seed.py")
VHOST_INSTALL = load("genealogy_vhost_install", ROOT / "install-genealogie-vhosts.py")
JOBS = VHOST_INSTALL.JOBS

WORK = SEED.WORK
STAGE = SEED.STAGE
PRIVATE_SITE = STAGE / "site/wordpress"
REPORT = STAGE / "seed-report.json"
TARGET = SEED.TARGET / "wordpress"
PUBLISH_STAGE = WORK / "genealogie-publish-stage"
WWW = WORK / "www"
WEB = "beelink-wordpress-apache-1"
LOCK = Path("/run/lock/beelink-staging-control.lock")


def check_prerequisites():
    JOBS.guard()
    VHOST_INSTALL.check_certificates()
    VHOST_INSTALL.check_install_targets()
    for path, _ in VHOST_INSTALL.FILES:
        if not path.is_file() or path.is_symlink():
            raise RuntimeError("Genealogy vhost is not installed: " + str(path))
    for path in (WWW, STAGE, PRIVATE_SITE):
        if (path.is_symlink() or not path.is_dir()
                or path.resolve(strict=True) != path):
            raise RuntimeError("Unexpected genealogy publication path: " + str(path))
    for container in (WEB, SEED.DATABASE):
        if SEED.capture("docker", "inspect", "-f", "{{.State.Running}}", container) != "true":
            raise RuntimeError("Required WordPress container is not running: " + container)
    VHOST_INSTALL.verify_blocked()
    for container in (VHOST_INSTALL.BACKEND_CONTAINER, VHOST_INSTALL.FRONTEND_CONTAINER):
        SEED.run("docker", "exec", container, "apache2ctl", "configtest")
    if TARGET.parent != WWW / "genealogie":
        raise RuntimeError("Unexpected genealogy web root")
    if TARGET.parent.is_symlink():
        raise RuntimeError("Genealogy web root must not be a symlink")
    if PUBLISH_STAGE.exists() or PUBLISH_STAGE.is_symlink():
        raise RuntimeError("Incomplete publication staging exists; inspect before retrying")
    if WORK.stat().st_dev != WWW.stat().st_dev:
        raise RuntimeError("Publication staging and web root must be on the same filesystem")


def read_report():
    if REPORT.is_symlink() or not REPORT.is_file():
        raise RuntimeError("Private seed has no completed report")
    try:
        report = json.loads(REPORT.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Private seed report is invalid") from error
    expected = {
        "status": "private-seed-only",
        "database": SEED.SQL.SCHEMA,
        "site": str(PRIVATE_SITE),
        "public_rollout_ready": False,
    }
    if (not isinstance(report, dict)
            or any(report.get(key) != value for key, value in expected.items())
            or not isinstance(report.get("site_sha256"), str)
            or not isinstance(report.get("database_user"), str)):
        raise RuntimeError("Private seed report does not match the expected site")
    return report


def verify_wordpress(report, container):
    command = [
        "docker", "exec", "--user", "www-data", container, "wp",
        "--skip-plugins", "--skip-themes", "--skip-packages",
        "--path=/var/www/html/genealogie/wordpress",
    ]
    SEED.run(*command, "core", "is-installed")
    SEED.run(*command, "plugin", "is-active", "genealogical-tree-develop")
    SEED.run(*command, "eval", f"""
global $wpdb;
if (DB_NAME !== '{SEED.SQL.SCHEMA}' || DB_USER !== '{report["database_user"]}'
    || DB_HOST !== '{SEED.DATABASE}' || $wpdb->prefix !== '{report["table_prefix"]}'
    || WP_HOME !== 'https://genealogie.mxtracks.info/wordpress'
    || WP_SITEURL !== WP_HOME || !defined('GENEALOGICAL_TREE_DEVELOP')
    || GENEALOGICAL_TREE_DEVELOP !== true || is_multisite()
    || realpath(ABSPATH) !== '/var/www/html/genealogie/wordpress'
    || realpath(wp_upload_dir()['basedir']) !==
        '/var/www/html/genealogie/wordpress/wp-content/uploads') {{
    WP_CLI::error('Unexpected installed genealogy WordPress configuration');
}}
""")
    SEED.run(*command, "eval",
             (ROOT / "genealogie-domain-audit.php").read_text().removeprefix("<?php\n"))


def verify_installed_site(report):
    verify_wordpress(report, WEB)
    digest = SEED.TREE.tree_digest(TARGET)
    if digest != report["site_sha256"]:
        raise RuntimeError("Published WordPress files differ from the verified private seed")
    SEED.check_tree_permissions(TARGET, TARGET / "wp-content/uploads")


def verify_target_parent_permissions():
    info = TARGET.parent.stat()
    if info.st_uid != 0 or info.st_gid != 33 or stat.S_IMODE(info.st_mode) != 0o750:
        raise RuntimeError("Existing genealogy web root has unsafe permissions")


def verify_target_files(report):
    if (TARGET.parent.is_symlink() or not TARGET.parent.is_dir()
            or TARGET.parent.resolve(strict=True) != TARGET.parent
            or sorted(path.name for path in TARGET.parent.iterdir()) != ["wordpress"]
            or TARGET.is_symlink() or not TARGET.is_dir()
            or TARGET.resolve(strict=True) != TARGET
            or not (TARGET / ".maintenance").is_file()
            or (TARGET / ".maintenance").is_symlink()):
        raise RuntimeError("Existing genealogy web root is incomplete or unsafe")
    verify_target_parent_permissions()
    if SEED.TREE.tree_digest(TARGET) != report["site_sha256"]:
        raise RuntimeError("Existing genealogy web root differs from the verified private seed")
    SEED.check_tree_permissions(TARGET, TARGET / "wp-content/uploads")


def install_files():
    report = read_report()
    target_exists = TARGET.parent.exists() or TARGET.parent.is_symlink()
    if target_exists:
        verify_target_files(report)
    SEED.verify_private_seed(allow_existing_target=target_exists)
    if SEED.TREE.tree_digest(PRIVATE_SITE) != report["site_sha256"]:
        raise RuntimeError("Private seed changed after verification")
    if target_exists:
        verify_target_files(report)
    else:
        PUBLISH_STAGE.mkdir(mode=0o700)
        candidate_root = PUBLISH_STAGE / "site"
        candidate_site = candidate_root / "wordpress"
        candidate_root.mkdir(mode=0o700)
        SEED.COPY.copy_tree(PRIVATE_SITE, candidate_site)
        SEED.secure_tree(candidate_site, candidate_site / "wp-content/uploads")
        os.chown(candidate_root, 0, 33)
        os.chmod(candidate_root, 0o750)
        if SEED.TREE.tree_digest(candidate_site) != report["site_sha256"]:
            raise RuntimeError("Staged web copy differs from the verified private seed")
        if TARGET.parent.exists() or TARGET.parent.is_symlink():
            raise RuntimeError("Genealogy web root appeared during publication")
        os.rename(candidate_root, TARGET.parent)
        PUBLISH_STAGE.rmdir()
    verify_installed_site(report)
    verify_target_files(report)
    SEED.run("bash", str(ROOT.parent / "owncloud/backup-genealogie-beelink.sh"),
             "--backup-before-publish")
    print("Verified genealogy seed and pre-publication backup; Apache readiness markers remain absent.",
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", required=True)
    parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_prerequisites()
        install_files()


if __name__ == "__main__":
    main()
