#!/usr/bin/env python3
"""Rehearse the private genealogy site in an offline, read-only container."""

import argparse
import base64
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote


ROOT = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STAGING = load("genealogy_isolation_stage", ROOT / "stage-genealogie-isolated-site.py")
VHOST = load("genealogy_protected_candidate", ROOT / "genealogie-protected-vhosts.py")
INSTALL = STAGING.INSTALL
LOCK = STAGING.LOCK
AUTH_STAGE = Path("/daten/beelink-runtime/wordpress/genealogie-auth-private")
PHP_PROBE = r"""
$headers = "Host: " . $argv[1] . "\r\n";
$token = trim(stream_get_contents(STDIN));
if ($token !== "") { $headers .= "Authorization: Basic " . $token . "\r\n"; }
$context = stream_context_create(["http" => [
    "header" => $headers, "ignore_errors" => true, "timeout" => 5, "follow_location" => 0
]]);
@file_get_contents("http://127.0.0.1" . $argv[2], false, $context);
if (empty($http_response_header) ||
    !preg_match('/^HTTP\/[0-9.]+ ([0-9]{3})/', $http_response_header[0], $match)) {
    exit(1);
}
echo $match[1];
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def request(container, host, path, token=""):
    result = run("docker", "exec", "-i", container, "php", "-r", PHP_PROBE, "--", host,
                 path, input=token, capture_output=True, text=True, timeout=15)
    if not re.fullmatch(r"[0-9]{3}", result.stdout):
        raise RuntimeError("Invalid response from isolated rehearsal")
    return int(result.stdout)


def upload_path(site):
    return upload_path_for_wordpress(site / "wordpress")


def upload_path_for_wordpress(wordpress):
    uploads = wordpress / "wp-content/uploads"
    for root, dirs, files in os.walk(uploads, followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = Path(root) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError("Unexpected upload file during isolated rehearsal")
            if (re.search(r"\.(?:jpg|jpeg|png|gif)$", name, re.IGNORECASE)
                    and not re.search(r"\.(?:php[0-9]*|phtml|pht|phar|phps)(?:\.|$)",
                                      name, re.IGNORECASE)):
                return "/wordpress/wp-content/uploads/" + quote(
                    path.relative_to(uploads).as_posix(), safe="/")
    raise RuntimeError("No copied image is available for the isolated rehearsal")


def prepared_credentials():
    info = AUTH_STAGE.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o700
            or AUTH_STAGE.resolve(strict=True) != AUTH_STAGE):
        raise RuntimeError("Private credential staging is unsafe")

    def read_private(name):
        descriptor = os.open(AUTH_STAGE / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise RuntimeError("Private credential file is unsafe: " + name)
            data = stream.read(4097)
        if len(data) > 4096:
            raise RuntimeError("Private credential file is too large: " + name)
        return data

    if read_private("complete") != "genealogy-auth-preparation-v1\n":
        raise RuntimeError("Private credential staging is incomplete")
    hashes = read_private("htpasswd")
    if not re.fullmatch(
            r"genealogie-user:\$2[aby]\$12\$[./A-Za-z0-9]{53}\n"
            r"genealogie-monitor:\$2[aby]\$12\$[./A-Za-z0-9]{53}\n", hashes):
        raise RuntimeError("Unexpected private authentication hashes")
    try:
        secret = json.loads(read_private("monitor.json"))
    except (ValueError, TypeError) as error:
        raise RuntimeError("Invalid private monitor credentials") from error
    if (not isinstance(secret, dict) or set(secret) != {"username", "password"}
            or secret["username"] != "genealogie-monitor"
            or not isinstance(secret["password"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", secret["password"])):
        raise RuntimeError("Unexpected private monitor credentials")
    token = base64.b64encode(
        (secret["username"] + ":" + secret["password"]).encode("ascii")).decode("ascii")
    return hashes, token


def rehearse(use_prepared_credentials=False):
    INSTALL.check_prerequisites()
    report = INSTALL.read_report()
    INSTALL.verify_target_files(report)
    STAGING.verify_stage(report)
    site = STAGING.STAGE / "site"
    image = INSTALL.SEED.capture("docker", "inspect", "-f", "{{.Image}}",
                                 INSTALL.WEB)
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise RuntimeError("Unexpected WordPress container image")
    sample = upload_path(site)
    if use_prepared_credentials:
        hashes, token = prepared_credentials()
    else:
        password = secrets.token_hex(24)
        token = base64.b64encode(("rehearsal:" + password).encode()).decode()
        hash_line = run("docker", "run", "--rm", "-i", "--network", "none", image,
                        "htpasswd", "-niB", "-C", "10", "rehearsal",
                        input=password + "\n", text=True, capture_output=True).stdout.strip()
        if not re.fullmatch(r"rehearsal:\$2[aby]\$10\$[./A-Za-z0-9]{53}", hash_line):
            raise RuntimeError("Unexpected disposable authentication hash")
        hashes = hash_line + "\n"
    with tempfile.TemporaryDirectory(prefix="genealogie-isolation-", dir="/run") as temp:
        directory = Path(temp)
        directory.chmod(0o755)
        vhosts = directory / "vhosts"
        vhosts.mkdir(mode=0o755)
        vhosts.chmod(0o755)
        (vhosts / "000-default.conf").write_text(
            'ServerName localhost\n<VirtualHost *:80>\nServerName localhost\n'
            '<Location />\nRequire all denied\n</Location>\n</VirtualHost>\n')
        (vhosts / "genealogie.conf").write_text(VHOST.primary_backend())
        password_file = vhosts / ".genealogie-htpasswd"
        password_file.write_text(hashes)
        os.chown(password_file, 0, 33)
        password_file.chmod(0o640)
        (vhosts / "000-default.conf").chmod(0o644)
        (vhosts / "genealogie.conf").chmod(0o644)
        result = run("docker", "run", "--detach", "--rm", "--network", "none",
                     "--mount", f"type=bind,src={site},dst=/var/www/html/genealogie,readonly",
                     "--mount", f"type=bind,src={vhosts},dst=/etc/apache2/sites-enabled,readonly",
                     image, capture_output=True, text=True)
        container = result.stdout.strip()
        if not re.fullmatch(r"[a-f0-9]{64}", container):
            raise RuntimeError("Unexpected disposable container ID")
        try:
            for attempt in range(50):
                try:
                    code = request(container, VHOST.VHOST.PRIMARY, sample)
                    if code == 503:
                        break
                except subprocess.CalledProcessError:
                    if attempt == 49:
                        raise
                time.sleep(0.1)
            else:
                raise RuntimeError("Offline rehearsal did not reach blocked status")
            (vhosts / ".genealogie-ready").touch(mode=0o644)
            (vhosts / ".genealogie-ready").chmod(0o644)
            checks = (
                (VHOST.VHOST.PRIMARY, sample, "", 401),
                (VHOST.VHOST.PRIMARY, sample, token, 200),
                (VHOST.VHOST.PRIMARY, "/wordpress/wp-includes/js/jquery/jquery.min.js", "", 401),
                (VHOST.VHOST.PRIMARY, "/wordpress/wp-includes/js/jquery/jquery.min.js", token, 200),
                (VHOST.VHOST.PRIMARY, "/wordpress/wp-content/uploads/unsafe.php.jpg", token, 403),
                ("other.example", "/genealogie" + sample, "", 403),
            )
            for host, path, auth, expected in checks:
                actual = request(container, host, path, auth)
                if actual != expected:
                    raise RuntimeError(f"Offline isolation check failed: HTTP {actual}, expected {expected}")
            (vhosts / ".genealogie-ready").unlink()
            if request(container, VHOST.VHOST.PRIMARY, sample, token) != 503:
                raise RuntimeError("Offline readiness removal did not block the endpoint")
        finally:
            run("docker", "rm", "--force", container, stdout=subprocess.DEVNULL)
    STAGING.verify_stage(report)
    INSTALL.verify_target_files(report)
    print("Offline container checked a copied image and static files; the site remains unpublished.")
    if use_prepared_credentials:
        print("Prepared monitoring credentials authenticated successfully.")
    print("No database was connected; this is not a WordPress or plugin functional test.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rehearse", action="store_true", required=True)
    parser.add_argument("--use-prepared-credentials", action="store_true")
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rehearse(args.use_prepared_credentials)


if __name__ == "__main__":
    main()
