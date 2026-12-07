#!/usr/bin/env python3
"""Test a disposable restored WordPress site through an isolated Apache container."""

import base64
import importlib.util
import os
from pathlib import Path
import re
import secrets
import subprocess
import time


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


OFFLINE = load("genealogy_offline_http", ROOT / "monitoring/rehearse-genealogie-isolated-site.py")
VHOST = OFFLINE.VHOST
PHP_PROBE = r"""
$headers = "Host: " . $argv[1] . "\r\n";
$token = trim(stream_get_contents(STDIN));
if ($token !== "") { $headers .= "Authorization: Basic " . $token . "\r\n"; }
$context = stream_context_create(["http" => [
    "header" => $headers, "ignore_errors" => true, "timeout" => 10, "follow_location" => 0
]]);
$body = @file_get_contents("http://127.0.0.1" . $argv[2], false, $context);
if (empty($http_response_header) ||
    !preg_match('/^HTTP\/[0-9.]+ ([0-9]{3})/', $http_response_header[0], $match)) {
    exit(1);
}
echo $match[1], " ", (is_string($body) && strpos($body, 'id="loginform"') !== false ? "login" : "other");
"""


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def request(container, host, path, token=""):
    result = run("docker", "exec", "-i", container, "php", "-r", PHP_PROBE, "--", host,
                 path, input=token, capture_output=True, text=True, timeout=20)
    if not re.fullmatch(r"[0-9]{3} (?:login|other)", result.stdout):
        raise RuntimeError("Invalid disposable WordPress HTTP response")
    status, content = result.stdout.split()
    return int(status), content


def rehearse(site, temporary, image, network):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("Expected a pinned WordPress image ID")
    if not re.fullmatch(r"genealogy-restore-[a-f0-9]{16}", network):
        raise ValueError("Expected a disposable genealogy network")
    site, temporary = Path(site), Path(temporary)
    if site != temporary / "site" or site.is_symlink() or not site.is_dir():
        raise RuntimeError("Unexpected disposable site")
    sample = OFFLINE.upload_path_for_wordpress(site)
    password = secrets.token_hex(24)
    token = base64.b64encode(("rehearsal:" + password).encode("ascii")).decode("ascii")
    hashed = run("docker", "run", "--rm", "-i", "--network", "none", image,
                 "htpasswd", "-niB", "-C", "10", "rehearsal",
                 input=password + "\n", text=True, capture_output=True, timeout=30).stdout.strip()
    if not re.fullmatch(r"rehearsal:\$2[aby]\$10\$[./A-Za-z0-9]{53}", hashed):
        raise RuntimeError("Unexpected disposable authentication hash")
    vhosts = temporary / "http-vhosts"
    vhosts.mkdir(mode=0o755)
    vhosts.chmod(0o755)
    (vhosts / "000-default.conf").write_text(
        'ServerName localhost\n<VirtualHost *:80>\nServerName localhost\n'
        '<Location />\nRequire all denied\n</Location>\n</VirtualHost>\n')
    (vhosts / "genealogie.conf").write_text(VHOST.primary_backend())
    password_file = vhosts / ".genealogie-htpasswd"
    password_file.write_text(hashed + "\n")
    os.chown(password_file, 0, 33)
    password_file.chmod(0o640)
    for name in ("000-default.conf", "genealogie.conf"):
        (vhosts / name).chmod(0o644)
    result = run("docker", "run", "--detach", "--rm", "--network", network,
                 "--mount", f"type=bind,src={site},dst=/var/www/html/genealogie/wordpress",
                 "--mount", f"type=bind,src={vhosts},dst=/etc/apache2/sites-enabled,readonly",
                 image, capture_output=True, text=True, timeout=60)
    container = result.stdout.strip()
    if not re.fullmatch(r"[a-f0-9]{64}", container):
        raise RuntimeError("Invalid disposable WordPress container ID")
    try:
        for attempt in range(50):
            try:
                status, _ = request(container, VHOST.VHOST.PRIMARY, "/wordpress/wp-login.php")
                if status == 503:
                    break
            except subprocess.CalledProcessError:
                if attempt == 49:
                    raise
            time.sleep(0.1)
        else:
            raise RuntimeError("Disposable WordPress container did not reach blocked status")
        marker = vhosts / ".genealogie-ready"
        marker.touch(mode=0o644)
        marker.chmod(0o644)
        checks = (
            (VHOST.VHOST.PRIMARY, "/wordpress/wp-login.php", "", 401, None),
            (VHOST.VHOST.PRIMARY, "/wordpress/wp-login.php", token, 200, "login"),
            (VHOST.VHOST.PRIMARY, sample, "", 401, None),
            (VHOST.VHOST.PRIMARY, sample, token, 200, None),
            (VHOST.VHOST.PRIMARY, "/wordpress/wp-content/uploads/unsafe.php.jpg", token, 403, None),
            ("other.example", "/genealogie" + sample, "", 403, None),
        )
        for host, path, credential, expected, content in checks:
            status, actual_content = request(container, host, path, credential)
            if status != expected or (content is not None and actual_content != content):
                raise RuntimeError(f"Disposable WordPress HTTP check failed for {path}: "
                                   f"HTTP {status}, expected {expected}")
        marker.unlink()
        if request(container, VHOST.VHOST.PRIMARY, sample, token)[0] != 503:
            raise RuntimeError("Disposable readiness removal did not block the endpoint")
    finally:
        run("docker", "rm", "--force", container, stdout=subprocess.DEVNULL, timeout=60)
