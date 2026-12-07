#!/usr/bin/env python3
"""Obtain private genealogy certificates without changing the active Certbot state.

This is a preparation step only. It does not publish certificates or vhosts.
"""

import argparse
import configparser
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import time


SPEC = importlib.util.spec_from_file_location(
    "beelink_certificates", Path(__file__).with_name("renew-beelink-certificates.py"))
CERTS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CERTS)
BOOTSTRAP = CERTS.STATE / "genealogy-bootstrap"
DOMAINS = (CERTS.GENEALOGY, CERTS.GENEALOGY_MIRROR)


def verify_certificate(config, domain):
    CERTS.validate_certificate(config, domain, domain)


def validate_private_lineages(config):
    """Verify that both prepared lineages can be identified for a later import."""
    renewal = config / "renewal"
    if renewal.is_symlink() or not renewal.is_dir():
        raise RuntimeError("Missing or unsafe private renewal directory")
    if {path.name for path in renewal.iterdir()} != {name + ".conf" for name in DOMAINS}:
        raise RuntimeError("Private renewal state does not contain exactly both genealogy lineages")
    accounts = config / "accounts" / "acme-v02.api.letsencrypt.org" / "directory"
    for path in (config, config / "accounts",
                 config / "accounts" / "acme-v02.api.letsencrypt.org", accounts):
        if path.is_symlink() or not path.is_dir():
            raise RuntimeError("Missing or unsafe private ACME account directory")
    for domain in DOMAINS:
        path = renewal / (domain + ".conf")
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Unsafe private renewal file: " + domain)
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string("[lineage]\n" + path.read_text())
            params = parser["renewalparams"]
            if (params.get("authenticator") != "standalone"
                    or params.get("server") != "https://acme-v02.api.letsencrypt.org/directory"):
                raise RuntimeError("Unexpected private renewal server or authenticator: " + domain)
            for section in parser.values():
                if any(key.endswith("_hook") or key == "installer" for key in section):
                    raise RuntimeError("Unexpected private renewal hook or installer: " + domain)
            expected = {"archive_dir": config / "archive" / domain}
            expected.update({key: config / "live" / domain / filename for key, filename in (
                ("cert", "cert.pem"), ("chain", "chain.pem"),
                ("fullchain", "fullchain.pem"), ("privkey", "privkey.pem"))})
            if any(Path(parser["lineage"][key]) != value for key, value in expected.items()):
                raise RuntimeError("Unexpected private renewal paths: " + domain)
            account = params.get("account", "")
        except (configparser.Error, KeyError) as error:
            raise RuntimeError("Malformed private renewal configuration: " + domain) from error
        if not re.fullmatch(r"[a-f0-9]{32}", account):
            raise RuntimeError("Unexpected private ACME account identifier: " + domain)
        account_dir = accounts / account
        if (account_dir.is_symlink() or not account_dir.is_dir()
                or not account_dir.resolve().is_relative_to(config.resolve())):
            raise RuntimeError("Missing or unsafe private ACME account: " + domain)
        for name in ("meta.json", "private_key.json", "regr.json"):
            account_file = account_dir / name
            if account_file.is_symlink() or not account_file.is_file():
                raise RuntimeError("Missing or unsafe private ACME account file: " + domain)
            try:
                data = json.loads(account_file.read_text())
            except (OSError, ValueError) as error:
                raise RuntimeError("Invalid private ACME account file: " + domain) from error
            if not isinstance(data, dict) or not data:
                raise RuntimeError("Invalid private ACME account file: " + domain)
        verify_certificate(config, domain)
    cli = config / "cli.ini"
    hooks = config / "renewal-hooks"
    if cli.exists() or cli.is_symlink() or hooks.is_symlink() or any(
            path.is_file() or path.is_symlink() for path in hooks.rglob("*")):
        raise RuntimeError("Unexpected private Certbot configuration or hooks")


def prepare():
    if BOOTSTRAP.exists() or BOOTSTRAP.is_symlink():
        raise RuntimeError("Private certificate preparation already exists; inspect it before retrying")
    if not CERTS.active("beelink-public-web-80.socket"):
        raise RuntimeError("Expected public HTTP socket to be active")
    if CERTS.PAUSED.exists() or CERTS.PAUSED.is_symlink():
        raise RuntimeError("Previous HTTP pause marker exists; run --restore-http first")
    BOOTSTRAP.mkdir(mode=0o700)
    config = BOOTSTRAP / "etc"
    common = [
        "certbot", "certonly", "--standalone", "--non-interactive", "--agree-tos",
        "--email", "hannes.software@gmx.at",
        "--server", "https://acme-v02.api.letsencrypt.org/directory",
        "--no-directory-hooks", "--config", "/dev/null",
        "--config-dir", str(config), "--work-dir", str(BOOTSTRAP / "work"),
        "--logs-dir", str(BOOTSTRAP / "logs"),
    ]
    CERTS.PAUSED.touch(mode=0o600)
    try:
        CERTS.run("systemctl", "stop", "beelink-public-web-80.socket",
                  "beelink-public-web-80.service")
        for domain in DOMAINS:
            CERTS.run(*common, "--cert-name", domain, "-d", domain)
            verify_certificate(config, domain)
        validate_private_lineages(config)
    finally:
        CERTS.restore_http()
    report = {
        "status": "private-preparation-only",
        "domains": list(DOMAINS),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "config_dir": str(config),
        "deployed": False,
    }
    with (BOOTSTRAP / "report.json").open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print("Certificates prepared privately; active renewal, vhosts and served certificates were not changed.")


def verify_prepared():
    if BOOTSTRAP.is_symlink() or not BOOTSTRAP.is_dir():
        raise RuntimeError("Missing or unsafe private certificate preparation")
    report_path = BOOTSTRAP / "report.json"
    if report_path.is_symlink() or not report_path.is_file():
        raise RuntimeError("Private certificate preparation has no completed report")
    try:
        report = json.loads(report_path.read_text())
    except (OSError, ValueError) as error:
        raise RuntimeError("Invalid private certificate preparation report") from error
    config = BOOTSTRAP / "etc"
    if (not isinstance(report, dict)
            or report.get("status") != "private-preparation-only"
            or report.get("domains") != list(DOMAINS)
            or report.get("config_dir") != str(config)
            or report.get("deployed") is not False):
        raise RuntimeError("Unexpected private certificate preparation report")
    validate_private_lineages(config)
    print("Both private lineages and their ACME account files were rechecked; nothing was deployed.")


def test_renewal():
    verify_prepared()
    if not CERTS.active("beelink-public-web-80.socket"):
        raise RuntimeError("Expected public HTTP socket to be active")
    if CERTS.PAUSED.exists() or CERTS.PAUSED.is_symlink():
        raise RuntimeError("Previous HTTP pause marker exists; run --restore-http first")
    command = [
        "certbot", "renew", "--dry-run", "--force-renewal", "--non-interactive",
        "--no-random-sleep-on-renew", "--no-directory-hooks", "--config", "/dev/null",
        "--config-dir", str(BOOTSTRAP / "etc"),
        "--work-dir", str(BOOTSTRAP / "work"),
        "--logs-dir", str(BOOTSTRAP / "logs"),
    ]
    CERTS.PAUSED.touch(mode=0o600)
    try:
        CERTS.run("systemctl", "stop", "beelink-public-web-80.socket",
                  "beelink-public-web-80.service")
        CERTS.run(*command)
        validate_private_lineages(BOOTSTRAP / "etc")
    finally:
        CERTS.restore_http()
    print("Private staging-CA renewal rehearsal succeeded; no certificates were deployed.")


def interrupted(signum, frame):
    raise SystemExit("Certificate preparation interrupted: " + str(signum))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--confirm-private-issuance", action="store_true")
    action.add_argument("--verify-private-state", action="store_true")
    action.add_argument("--test-private-renewal", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, interrupted)
    CERTS.guard()
    with CERTS.LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        CERTS.validate()
        if args.verify_private_state:
            verify_prepared()
        elif args.test_private_renewal:
            test_renewal()
        else:
            prepare()


if __name__ == "__main__":
    main()
