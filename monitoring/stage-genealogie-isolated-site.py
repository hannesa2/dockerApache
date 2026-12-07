#!/usr/bin/env python3
"""Stage an isolated genealogy filesystem candidate without deploying or moving the site."""

import argparse
import fcntl
import importlib.util
import os
from pathlib import Path
import socket
import stat


ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "genealogy_seed_install_for_isolation", ROOT / "install-genealogie-seed.py")
INSTALL = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(INSTALL)
SEED = INSTALL.SEED
STAGE = INSTALL.WORK / "genealogie-isolated-stage"
LOCK = Path("/run/lock/beelink-staging-control.lock")


def verify_stage(report):
    if (STAGE.is_symlink() or not STAGE.is_dir() or STAGE.resolve(strict=True) != STAGE
            or STAGE.stat().st_uid != 0 or stat.S_IMODE(STAGE.stat().st_mode) != 0o700
            or sorted(item.name for item in STAGE.iterdir()) != ["site"]):
        raise RuntimeError("Isolated stage is incomplete or unsafe")
    root = STAGE / "site"
    site = root / "wordpress"
    if (root.is_symlink() or not root.is_dir()
            or root.stat().st_uid != 0 or root.stat().st_gid != 33
            or stat.S_IMODE(root.stat().st_mode) != 0o750
            or sorted(item.name for item in root.iterdir()) != ["wordpress"]
            or site.is_symlink() or not site.is_dir()):
        raise RuntimeError("Isolated stage site is incomplete or unsafe")
    if SEED.TREE.tree_digest(site) != report["site_sha256"]:
        raise RuntimeError("Isolated stage differs from the verified seed")
    SEED.check_tree_permissions(site, site / "wp-content/uploads")


def stage():
    INSTALL.check_prerequisites()
    report = INSTALL.read_report()
    INSTALL.verify_target_files(report)
    if STAGE.exists() or STAGE.is_symlink():
        raise RuntimeError("Isolated staging already exists; inspect it before retry")
    if (INSTALL.WORK.is_symlink() or not INSTALL.WORK.is_dir()
            or INSTALL.WORK.resolve(strict=True) != INSTALL.WORK
            or INSTALL.WORK.stat().st_uid != 0 or INSTALL.WORK.stat().st_mode & 0o077):
        raise RuntimeError("Isolated staging parent is not root-private")
    STAGE.mkdir(mode=0o700)
    root = STAGE / "site"
    root.mkdir(mode=0o700)
    SEED.COPY.copy_tree(INSTALL.TARGET, root / "wordpress")
    SEED.secure_tree(root / "wordpress", root / "wordpress/wp-content/uploads")
    os.chown(root, 0, 33)
    os.chmod(root, 0o750)
    INSTALL.verify_target_files(report)
    verify_stage(report)
    print("Private isolated filesystem candidate verified; no site was moved or published.")
    print("Incomplete staging is retained for inspection; the database was not changed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", action="store_true", required=True)
    parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stage()


if __name__ == "__main__":
    main()
