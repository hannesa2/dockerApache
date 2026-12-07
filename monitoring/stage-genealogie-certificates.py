#!/usr/bin/env python3
"""Stage a private merged Certbot state; never activate or publish it."""

import argparse
import configparser
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess


SPEC = importlib.util.spec_from_file_location(
    "genealogy_certificate_preparation",
    Path(__file__).with_name("prepare-genealogie-certificates.py"))
PREPARE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PREPARE)
CERTS = PREPARE.CERTS
CANDIDATE = PREPARE.BOOTSTRAP / "merged-candidate"
KEYS = ("archive_dir", "cert", "privkey", "chain", "fullchain")
ACCOUNT_ALIAS = Path("accounts/acme-v02.api.letsencrypt.org/directory")
ACCOUNT_TARGET = Path("accounts/acme-v01.api.letsencrypt.org/directory")
ACCOUNT_ALIASES = {
    ACCOUNT_ALIAS: (ACCOUNT_TARGET, "../acme-v01.api.letsencrypt.org/directory"),
    Path("accounts/acme-staging-v02.api.letsencrypt.org/directory"): (
        Path("accounts/acme-staging.api.letsencrypt.org/directory"),
        "../acme-staging.api.letsencrypt.org/directory"),
}


def account_directory(config, alias=ACCOUNT_ALIAS):
    target_relative, link_value = ACCOUNT_ALIASES[alias]
    path = config / alias
    if path.is_symlink():
        target = config / target_relative
        if (os.readlink(path) != link_value
                or target.is_symlink() or not target.is_dir()
                or target.resolve(strict=True) != target
                or path.resolve(strict=True) != target):
            raise RuntimeError("Unsafe Certbot account directory alias")
        return target
    if path.resolve(strict=True) != path or not path.is_dir():
        raise RuntimeError("Unsafe Certbot account directory")
    return path


def check_tree(root):
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("Missing or unsafe certificate tree: " + str(root))
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode):
                if name in dirs:
                    relative = path.relative_to(root)
                    if relative not in ACCOUNT_ALIASES:
                        raise RuntimeError("Directory symlinks are not supported: " + str(path))
                    account_directory(root, relative)
                    continue
                try:
                    target = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise RuntimeError("Invalid certificate symlink: " + str(path)) from error
                if not target.is_file() or not target.is_relative_to(root.resolve()):
                    raise RuntimeError("Certificate symlink escapes its source tree: " + str(path))
            elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise RuntimeError("Unexpected certificate tree entry: " + str(path))


def copy_tree(source, target):
    check_tree(source)
    shutil.copytree(source, target, symlinks=True)
    for directory, dirs, files in os.walk(source, followlinks=False):
        for name in dirs + files:
            path = Path(directory) / name
            if path.is_symlink():
                copied = target / path.relative_to(source)
                destination = target / path.resolve(strict=True).relative_to(source.resolve())
                copied.unlink()
                copied.symlink_to(os.path.relpath(destination, copied.parent))
    check_tree(target)


def parse_renewal(path):
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string("[lineage]\n" + path.read_text())
    except (OSError, configparser.Error) as error:
        raise RuntimeError("Cannot parse renewal configuration: " + str(path)) from error
    return parser


def relocate_renewal(path, old, new):
    parser = parse_renewal(path)
    text = path.read_text()
    for key in KEYS:
        try:
            value = Path(parser["lineage"][key])
        except KeyError as error:
            raise RuntimeError("Missing renewal path: " + key) from error
        if not value.is_absolute() or ".." in value.parts or not value.is_relative_to(old):
            raise RuntimeError("Renewal path is outside source config: " + str(value))
        replacement = str(new / value.relative_to(old))
        pattern = rf"(?m)^({re.escape(key)}\s*=\s*).*$"
        text, count = re.subn(pattern, lambda match: match.group(1) + replacement, text)
        if count != 1:
            raise RuntimeError("Ambiguous renewal path: " + key)
    path.write_text(text)


def account_ids(config):
    accounts = set()
    for domain in PREPARE.DOMAINS:
        parser = parse_renewal(config / "renewal" / (domain + ".conf"))
        accounts.add(parser["renewalparams"]["account"])
    return accounts


def inspect_candidate(config, expected):
    result = subprocess.run(
        ["certbot", "certificates", "--non-interactive", "--config", "/dev/null",
         "--no-directory-hooks", "--config-dir", str(config),
         "--work-dir", str(CANDIDATE / "work"),
         "--logs-dir", str(CANDIDATE / "logs")],
        check=True, capture_output=True, text=True)
    names = re.findall(r"(?m)^\s*Certificate Name: (\S+)\s*$", result.stdout)
    if len(names) != len(expected) or set(names) != expected:
        raise RuntimeError("Certbot could not enumerate the complete candidate lineage set")


def tree_digest(root):
    check_tree(root)
    digest = hashlib.sha256()
    paths = sorted(root.rglob("*"), key=lambda path: path.relative_to(root).as_posix())
    for path in [root, *paths]:
        mode = path.lstat().st_mode
        name = path.relative_to(root).as_posix().encode()
        if stat.S_ISLNK(mode):
            kind = b"L"
            value = os.readlink(path).encode()
        elif stat.S_ISDIR(mode):
            kind = b"D"
            value = b""
        else:
            kind = b"F"
            file_hash = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    file_hash.update(block)
            value = file_hash.digest()
        for field in (name, kind, str(stat.S_IMODE(mode)).encode(), value):
            digest.update(len(field).to_bytes(8, "big"))
            digest.update(field)
    return digest.hexdigest()


def expected_lineages():
    return {**CERTS.LINEAGES, **{name: name for name in CERTS.MIRRORS},
            **{name: name for name in PREPARE.DOMAINS}}


def stage():
    if CANDIDATE.exists() or CANDIDATE.is_symlink():
        raise RuntimeError("Candidate already exists; inspect it before retrying")
    PREPARE.verify_prepared()
    expected = set(CERTS.LINEAGES) | set(CERTS.MIRRORS)
    renewals = CERTS.CONFIG / "renewal"
    if {path.stem for path in renewals.glob("*.conf")} != expected:
        raise RuntimeError("Active Certbot state must contain all existing mirror lineages only")
    for name in PREPARE.DOMAINS:
        for directory, suffix in (("renewal", ".conf"), ("live", ""), ("archive", "")):
            path = CERTS.CONFIG / directory / (name + suffix)
            if path.exists() or path.is_symlink():
                raise RuntimeError("Genealogy lineage already exists in active state: " + str(path))
    for name, domain in {**CERTS.LINEAGES, **{name: name for name in CERTS.MIRRORS}}.items():
        CERTS.validate_certificate(CERTS.CONFIG, name, domain)

    source = PREPARE.BOOTSTRAP / "etc"
    check_tree(source)
    active_digest = tree_digest(CERTS.CONFIG)
    CANDIDATE.mkdir(mode=0o700)
    candidate = CANDIDATE / "etc"
    copy_tree(CERTS.CONFIG, candidate)
    for path in (candidate / "renewal").glob("*.conf"):
        if path.is_symlink():
            raise RuntimeError("Symlinked renewal file: " + str(path))
        relocate_renewal(path, CERTS.CONFIG, candidate)
    for name in PREPARE.DOMAINS:
        copy_tree(source / "archive" / name, candidate / "archive" / name)
        live_source = source / "live" / name
        live_target = candidate / "live" / name
        if live_source.is_symlink() or not live_source.is_dir():
            raise RuntimeError("Unsafe private live lineage: " + name)
        live_target.mkdir(mode=0o700)
        for entry in live_source.iterdir():
            if entry.name in CERTS.FILES:
                if not entry.is_symlink():
                    raise RuntimeError("Expected private certificate symlink: " + str(entry))
                destination = candidate / entry.resolve(strict=True).relative_to(source.resolve())
                (live_target / entry.name).symlink_to(os.path.relpath(destination, live_target))
            elif entry.name == "README" and entry.is_file() and not entry.is_symlink():
                shutil.copy2(entry, live_target / entry.name)
            else:
                raise RuntimeError("Unexpected private live lineage entry: " + str(entry))
        renewal = candidate / "renewal" / (name + ".conf")
        shutil.copyfile(source / "renewal" / (name + ".conf"), renewal)
        relocate_renewal(renewal, source, candidate)
    source_accounts = source / "accounts/acme-v02.api.letsencrypt.org/directory"
    target_accounts = account_directory(candidate)
    for account in account_ids(source):
        source_account = source_accounts / account
        target_account = target_accounts / account
        if target_account.exists() or target_account.is_symlink():
            raise RuntimeError("ACME account collision requires manual inspection: " + account)
        copy_tree(source_account, target_account)
    check_tree(candidate)
    for name, domain in expected_lineages().items():
        CERTS.validate_certificate(candidate, name, domain)
    inspect_candidate(candidate, expected | set(PREPARE.DOMAINS))
    if tree_digest(CERTS.CONFIG) != active_digest:
        raise RuntimeError("Active Certbot state changed during staging")
    report = {"status": "private-merged-candidate-only",
              "lineages": sorted(expected | set(PREPARE.DOMAINS)),
              "config_dir": str(candidate), "deployed": False,
              "active_sha256": active_digest, "candidate_sha256": tree_digest(candidate)}
    with (CANDIDATE / "report.json").open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print("Private merged candidate staged and verified; active Certbot state was not modified.")


def verify_staged():
    if CANDIDATE.is_symlink() or not CANDIDATE.is_dir():
        raise RuntimeError("Missing or unsafe merged certificate candidate")
    report_file = CANDIDATE / "report.json"
    if report_file.is_symlink() or not report_file.is_file():
        raise RuntimeError("Merged certificate candidate has no completed report")
    try:
        report = json.loads(report_file.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Invalid merged certificate report") from error
    config = CANDIDATE / "etc"
    lineages = expected_lineages()
    if (not isinstance(report, dict)
            or report.get("status") != "private-merged-candidate-only"
            or report.get("lineages") != sorted(lineages)
            or report.get("config_dir") != str(config)
            or report.get("deployed") is not False):
        raise RuntimeError("Unexpected merged certificate report")
    if tree_digest(CERTS.CONFIG) != report.get("active_sha256"):
        raise RuntimeError("Active certificate state changed; merged candidate is stale")
    if tree_digest(config) != report.get("candidate_sha256"):
        raise RuntimeError("Merged certificate candidate changed since staging")
    for name, domain in lineages.items():
        CERTS.validate_certificate(config, name, domain)
    inspect_candidate(config, set(lineages))
    if tree_digest(CERTS.CONFIG) != report["active_sha256"]:
        raise RuntimeError("Active certificate state changed during verification")
    if tree_digest(config) != report["candidate_sha256"]:
        raise RuntimeError("Merged certificate candidate changed during verification")
    print("Private merged candidate is unchanged and matches the active baseline; nothing was deployed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--stage", action="store_true")
    action.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, PREPARE.interrupted)
    CERTS.guard()
    with CERTS.LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        CERTS.validate()
        if args.verify:
            verify_staged()
        else:
            stage()


if __name__ == "__main__":
    main()
