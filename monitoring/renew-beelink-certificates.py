#!/usr/bin/env python3
"""Renew the five migrated beelink certificates and deploy to Apache/CoreDNS."""

import argparse
import configparser
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time


RUNTIME = Path("/daten/beelink-runtime")
STATE = RUNTIME / "certificates"
CONFIG = STATE / "etc/letsencrypt"
SERVED = RUNTIME / "host-configuration/etc/letsencrypt"
UUID = "c0c42461-ae4c-4edb-a993-bba94a05ed6c"
FRONTEND = "beelink-frontend-frontend-1"
DNS = "beelink-dns-dns-1"
LINEAGES = {
    "www.mxtracks.info": "www.mxtracks.info",
    "dev.mxtracks.info-0002": "dev.mxtracks.info",
    "git.mxtracks.info-0001": "git.mxtracks.info",
    "homeassistant.mxtracks.info": "homeassistant.mxtracks.info",
    "nextcloud.mxtracks.info-0002": "nextcloud.mxtracks.info",
}
MIRRORS = ("dev16.mxtracks.info", "www16.mxtracks.info", "git16.mxtracks.info")
GENEALOGY = "genealogie.mxtracks.info"
GENEALOGY_MIRROR = "genealogie16.mxtracks.info"
FILES = ("cert.pem", "chain.pem", "fullchain.pem", "privkey.pem")
PAUSED = Path("/run/beelink-certificate-http-paused")
INSTALLED = Path("/usr/local/libexec/renew-beelink-certificates.py")
UNITS = Path("/etc/systemd/system")
NAME = "beelink-certificates"
LOCK = Path("/run/lock/beelink-staging-control.lock")
IMPORT_HELPERS = Path("/usr/local/libexec/beelink-genealogy-certificates")
MAIL_HELPERS = (
    Path(__file__).with_name("send-health-mail.py"),
    Path("/usr/local/libexec/beelink-jobs/send-health-mail.py"),
)


def log(message):
    print(time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + message, flush=True)


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def send_status_mail(subject, body):
    for helper in MAIL_HELPERS:
        if helper.is_file():
            run("python3", str(helper), subject, "hannes.software@gmx.at",
                input=body, text=True)
            return
    raise RuntimeError("Mail helper is unavailable: send-health-mail.py")


def guard():
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.listdir("/daten")
    if capture("findmnt", "-rn", "-M", "/daten", "-t", "ext4", "-o", "UUID") != UUID:
        raise RuntimeError("Expected encrypted T7 is not mounted")
    if RUNTIME.is_symlink() or RUNTIME.stat().st_uid != 0 or RUNTIME.stat().st_mode & 0o077:
        raise RuntimeError("Expected private root-owned runtime")
    if not active("beelink-production.service"):
        raise RuntimeError("Managed application stacks are not active")


def genealogy_enabled():
    renewals = CONFIG / "renewal"
    return all((renewals / (name + ".conf")).is_file()
               for name in (GENEALOGY, GENEALOGY_MIRROR))


def genealogy_deploy_enabled(kind):
    marker = STATE / ("genealogy-" + kind + "-deploy-enabled")
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Unsafe genealogy certificate deployment marker: " + str(marker))
    if not genealogy_enabled():
        raise RuntimeError("Genealogy certificate deployment enabled without both lineages")
    return True


def primary_lineages():
    return {**LINEAGES, **({GENEALOGY: GENEALOGY}
                            if genealogy_deploy_enabled("primary") else {})}


def mirror_lineages():
    return MIRRORS + ((GENEALOGY_MIRROR,)
                      if genealogy_deploy_enabled("mirror") else ())


def recover_certificate_import():
    journal = STATE / "genealogy-import/import-journal.json"
    if not journal.exists() and not journal.is_symlink():
        return
    names = ("renew-beelink-certificates.py", "prepare-genealogie-certificates.py",
             "stage-genealogie-certificates.py", "import-genealogie-certificates.py")
    for path in (IMPORT_HELPERS, *(IMPORT_HELPERS / name for name in names)):
        info = path.lstat()
        expected = stat.S_ISDIR(info.st_mode) if path == IMPORT_HELPERS else stat.S_ISREG(info.st_mode)
        if not expected or info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Unsafe certificate recovery helper: " + str(path))
    spec = importlib.util.spec_from_file_location(
        "genealogy_certificate_recovery", IMPORT_HELPERS / names[-1])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.recover_import()


def validate():
    if not (STATE / "prepared.json").is_file():
        raise RuntimeError("Import the private Certbot state first")
    for path in (STATE, CONFIG, SERVED):
        if path.is_symlink() or not path.resolve().is_relative_to(RUNTIME.resolve()):
            raise RuntimeError("Unexpected certificate directory")
    renewals = CONFIG / "renewal"
    names = {p.stem for p in renewals.glob("*.conf")}
    legacy = set(LINEAGES)
    with_mirrors = legacy | set(MIRRORS)
    if names not in (legacy, with_mirrors, with_mirrors | {GENEALOGY, GENEALOGY_MIRROR}):
        raise RuntimeError("Unexpected or incomplete certificate lineage set")
    for name in names:
        parser = configparser.ConfigParser(interpolation=None)
        # Certbot's top-level path keys precede its [renewalparams] section.
        parser.read_string("[lineage]\n" + (renewals / (name + ".conf")).read_text())
        params = parser["renewalparams"]
        if (params.get("authenticator") != "standalone"
                or params.get("server") != "https://acme-v02.api.letsencrypt.org/directory"):
            raise RuntimeError("Unexpected ACME server/authenticator: " + name)
        for section in parser.values():
            if any(key.endswith("_hook") or key == "installer" for key in section):
                raise RuntimeError("Inspect unexpected Certbot hook/installer: " + name)
        for key in ("cert", "privkey", "chain", "fullchain", "archive_dir"):
            path = Path(parser["lineage"][key])
            if not path.resolve().is_relative_to(CONFIG.resolve()) or not path.exists():
                raise RuntimeError("Escaping/missing Certbot lineage path: " + name)
    if (CONFIG / "cli.ini").exists() or any(
            p.is_file() for p in (CONFIG / "renewal-hooks").rglob("*")):
        raise RuntimeError("Unexpected shared Certbot configuration/hooks")
    for container in (FRONTEND, DNS):
        details = json.loads(capture("docker", "inspect", container))[0]
        mounts = [m for m in details["Mounts"] if m["Destination"] == "/etc/letsencrypt"]
        if (not details["State"]["Running"] or len(mounts) != 1
                or mounts[0]["Source"] != str(SERVED) or mounts[0]["RW"]):
            raise RuntimeError("Unexpected running certificate consumer: " + container)
    timer = subprocess.run(["systemctl", "is-enabled", "certbot.timer"],
                           text=True, stdout=subprocess.PIPE, check=False)
    if timer.stdout.strip() != "masked":
        raise RuntimeError("Keep the distro Certbot timer masked; use only the private timer")


def restore_http():
    if PAUSED.exists():
        guard()
        run("systemctl", "start", "beelink-public-web-80.socket")
        PAUSED.unlink()
        log("HTTP forwarding restored; HTTPS was not stopped.")


def renew(dry_run=False):
    if not active("beelink-public-web-80.socket"):
        raise RuntimeError("Expected public HTTP socket to be active")
    if PAUSED.exists():
        raise RuntimeError("Previous HTTP pause marker exists; run --restore-http first")
    command = [
        "certbot", "renew", "--non-interactive", "--no-random-sleep-on-renew",
        "--no-directory-hooks", "--config", "/dev/null",
        "--config-dir", str(CONFIG), "--work-dir", str(STATE / "work"),
        "--logs-dir", str(STATE / "logs"),
    ]
    if dry_run:
        command.append("--dry-run")
    PAUSED.touch(mode=0o600)
    try:
        run("systemctl", "stop", "beelink-public-web-80.socket",
            "beelink-public-web-80.service")
        log("HTTP temporarily reserved for standalone HTTP-01; HTTPS stays online.")
        run(*command)
    finally:
        restore_http()


def validate_certificate(config, name, domain):
    directory = config / "live" / name
    archive = config / "archive" / name
    if archive.is_symlink() or not archive.resolve().is_relative_to(config.resolve()):
        raise RuntimeError("Unexpected certificate archive: " + name)
    for filename in FILES:
        path = directory / filename
        if not path.is_file() or not path.resolve().is_relative_to(archive.resolve()):
            raise RuntimeError("Missing or escaping certificate: " + name)
    cert, key = directory / "cert.pem", directory / "privkey.pem"
    run("openssl", "x509", "-in", str(cert), "-noout", "-checkend", "604800")
    run("openssl", "verify", "-purpose", "sslserver", "-verify_hostname", domain,
        "-untrusted", str(directory / "chain.pem"), str(cert))
    if capture("openssl", "x509", "-in", str(cert), "-pubkey", "-noout") != capture(
            "openssl", "pkey", "-in", str(key), "-pubout"):
        raise RuntimeError("Certificate/private key mismatch: " + name)
    if (directory / "fullchain.pem").read_bytes() != (
            cert.read_bytes() + (directory / "chain.pem").read_bytes()):
        raise RuntimeError("Full chain differs from certificate and chain: " + name)
    der = subprocess.check_output(["openssl", "x509", "-in", str(cert), "-outform", "DER"])
    return der


def material():
    return {
        name: hashlib.sha256(validate_certificate(CONFIG, name, domain)).hexdigest()
        for name, domain in primary_lineages().items()
    }


def reload_consumers():
    run("docker", "exec", FRONTEND, "apache2ctl", "configtest")
    run("docker", "exec", FRONTEND, "apache2ctl", "graceful")
    # CoreDNS reads its TLS files at startup; Apache only needs a graceful reload.
    run("docker", "restart", DNS)


def verify_served(expected):
    details = json.loads(capture("docker", "inspect", DNS))[0]
    networks = details["NetworkSettings"]["Networks"]
    if set(networks) != {"beelink-dns_resolver"}:
        raise RuntimeError("Unexpected CoreDNS network")
    dns_ip = networks["beelink-dns_resolver"]["IPAddress"]
    for name, domain in primary_lineages().items():
        address = (dns_ip, 853) if domain == "nextcloud.mxtracks.info" else ("127.0.0.1", 443)
        for attempt in range(20):
            try:
                with socket.create_connection(address, timeout=5) as raw:
                    with ssl.create_default_context().wrap_socket(raw, server_hostname=domain) as tls:
                        digest = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
                if digest != expected[name]:
                    raise RuntimeError("Served certificate fingerprint differs: " + domain)
                break
            except (OSError, RuntimeError):
                if attempt == 19:
                    raise
                time.sleep(1)
        log("Verified served certificate: " + domain)


def deploy():
    expected = material()
    links = {}
    changed = False
    try:
        for name, digest in expected.items():
            source = CONFIG / "live" / name
            destination = SERVED / "archive" / ("beelink-" + digest)
            if not destination.exists():
                destination.mkdir(mode=0o700)
                for filename in FILES:
                    shutil.copyfile(source / filename, destination / filename)
                    (destination / filename).chmod(0o600)
            for filename in FILES:
                if (destination / filename).read_bytes() != (source / filename).read_bytes():
                    raise RuntimeError("Existing certificate generation differs: " + name)
                link = SERVED / "live" / name / filename
                if (not link.is_symlink()
                        or not link.resolve().is_relative_to((SERVED / "archive").resolve())):
                    raise RuntimeError("Unexpected served certificate path: " + str(link))
                links[link] = os.readlink(link)
                target = os.path.relpath(destination / filename, link.parent)
                if links[link] == target:
                    continue
                changed = True
                temporary = link.with_name(filename + ".beelink-new")
                temporary.symlink_to(target)
                temporary.replace(link)
        if changed:
            reload_consumers()
        verify_served(expected)
    except BaseException:
        log("ERROR: Certificate deployment failed; restoring previous served links.")
        for link, target in links.items():
            temporary = link.with_name(link.name + ".beelink-rollback")
            temporary.symlink_to(target)
            temporary.replace(link)
        if changed:
            reload_consumers()
        raise


def deploy_mirrors():
    if not (CONFIG / "renewal" / (MIRRORS[0] + ".conf")).exists():
        return
    certificates = {
        name: validate_certificate(CONFIG, name, name)
        for name in mirror_lineages()
    }
    for name, expected in certificates.items():
        directory = CONFIG / "live" / name
        with tempfile.TemporaryFile() as archive:
            with tarfile.open(fileobj=archive, mode="w") as stream:
                stream.dereference = True
                for filename in ("fullchain.pem", "privkey.pem"):
                    stream.add(directory / filename, arcname=filename, recursive=False)
            archive.seek(0)
            run("ssh", "-i", "/home/hannes/.ssh/mac2016-cert-deploy",
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15",
                "-o", "HostKeyAlias=mac2016",
                "-o", "UserKnownHostsFile=/home/hannes/.ssh/known_hosts",
                "hannes@192.168.178.70", name, stdin=archive, timeout=120)
        for attempt in range(20):
            try:
                port = 8443 if name == GENEALOGY_MIRROR else 443
                with socket.create_connection(("192.168.178.70", port), timeout=5) as raw:
                    with ssl.create_default_context().wrap_socket(raw, server_hostname=name) as tls:
                        if tls.getpeercert(binary_form=True) != expected:
                            raise RuntimeError("Mirror served certificate differs: " + name)
                break
            except (OSError, RuntimeError):
                if attempt == 19:
                    raise
                time.sleep(1)
        log("Deployed and verified mirror certificate: " + name)


def notify(success, error=None):
    result = "SUCCESS" if success else "FAILED"
    body = (f"Host: beelink\nResult: {result}\n"
            f"Finished: {time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
            "Job: TLS certificate renewal and deployment\n"
            "Production: www, dev, git, homeassistant, nextcloud (DoT)\n"
            f"Mirrors imported: {(CONFIG / 'renewal' / (MIRRORS[0] + '.conf')).is_file()}\n"
            f"Details: {error or 'Certbot completed; served certificates verified.'}\n"
            "Log: journalctl -u beelink-certificates.service\n")
    send_status_mail(f"[beelink] {result}: certificate renewal", body)
    log("Status email submitted to hannes.software@gmx.at: " + result)


def units():
    return {
        NAME + ".service": f"""[Unit]
Description=Renew private beelink TLS certificates
After=network-online.target docker.service beelink-production.service daten.mount
BindsTo=daten.mount
ConditionPathIsMountPoint=/daten

[Service]
Type=oneshot
UMask=0077
ExecCondition=/usr/bin/systemctl is-active --quiet beelink-production.service
ExecStart=/usr/bin/python3 {INSTALLED} --renew
ExecStopPost=/usr/bin/python3 {INSTALLED} --restore-http
TimeoutStartSec=30min
TimeoutStopSec=60
""",
        NAME + ".timer": f"""[Unit]
Description=Check beelink TLS renewal daily

[Timer]
OnCalendar=*-*-* 02:48:00
Persistent=true
Unit={NAME}.service

[Install]
WantedBy=timers.target
""",
    }


def install():
    for name, text in units().items():
        path = UNITS / name
        if path.is_symlink() or (path.exists() and path.read_text() != text):
            raise RuntimeError("Existing renewal unit differs: " + name)
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    if Path(__file__).resolve() != INSTALLED.resolve():
        shutil.copyfile(Path(__file__), INSTALLED)
        helper = Path(__file__).with_name("send-health-mail.py")
        if helper.is_file():
            target = INSTALLED.with_name("send-health-mail.py")
            shutil.copyfile(helper, target)
            target.chmod(0o700)
    INSTALLED.chmod(0o700)
    for name, text in units().items():
        (UNITS / name).write_text(text)
        (UNITS / name).chmod(0o644)
    run("systemd-analyze", "verify", str(UNITS / (NAME + ".service")),
        str(UNITS / (NAME + ".timer")),
        env={**os.environ, "SYSTEMD_UNIT_PATH":
             "/etc/systemd/system:/run/systemd/generator.early:"
             "/run/systemd/generator:/run/systemd/generator.late:"})
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", NAME + ".timer")
    if not active(NAME + ".timer"):
        raise RuntimeError("Renewal timer failed to start")


def interrupted(signum, frame):
    raise SystemExit("Certificate operation interrupted: " + str(signum))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--test-and-enable", action="store_true")
    action.add_argument("--renew", action="store_true")
    action.add_argument("--restore-http", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    if args.restore_http:
        guard()
        restore_http()
        return
    signal.signal(signal.SIGTERM, interrupted)
    try:
        guard()
        with LOCK.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover_certificate_import()
            validate()
            renew(dry_run=args.test_and_enable)
            deploy()
            deploy_mirrors()
            if args.test_and_enable:
                install()
            report = {"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                      "lineages": list(primary_lineages()),
                      "mirror_lineages": list(mirror_lineages()) if (
                          CONFIG / "renewal" / (MIRRORS[0] + ".conf")).exists() else [],
                      "dry_run": args.test_and_enable,
                      "renewal_owner": "beelink"}
            (STATE / "renewal-report.json").write_text(json.dumps(report, indent=2) + "\n")
            log("Beelink certificate renewal and mirror deployment complete.")
    except BaseException as error:
        try:
            notify(False, str(error))
        except Exception as mail_error:
            log("ERROR: Failure notification could not be submitted: " + str(mail_error))
        raise
    notify(True)


if __name__ == "__main__":
    main()
