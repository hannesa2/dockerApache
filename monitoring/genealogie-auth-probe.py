#!/usr/bin/env python3
"""Verify a protected genealogy endpoint without exposing credentials in argv."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


SECRET = Path("/daten/beelink-runtime/wordpress/genealogie-monitor-credentials.json")
ENDPOINTS = {
    "primary": ("genealogie.mxtracks.info", 443, "127.0.0.1"),
    "mirror": ("genealogie16.mxtracks.info", 8443, "192.168.178.70"),
}
TEST_PATHS = (
    "/wordpress/",
    "/wordpress/wp-includes/js/jquery/jquery.min.js",
    "/wordpress/wp-content/uploads/genealogie-access-probe.txt",
)
UPLOAD_PROBE_CONTENT = b"genealogy-access-probe-v1\n"


def credentials(path=SECRET):
    parent = path.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or parent.resolve(strict=True) != parent):
        raise RuntimeError("Monitor credential directory is unsafe")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise RuntimeError("Monitor credentials must be a root-owned 0600 regular file")
        data = stream.read(1025)
    if len(data) > 1024:
        raise RuntimeError("Monitor credentials are too large")
    try:
        secret = json.loads(data)
    except (ValueError, TypeError) as error:
        raise RuntimeError("Invalid monitor credentials") from error
    if (not isinstance(secret, dict) or set(secret) != {"username", "password"}
            or secret["username"] != "genealogie-monitor"
            or not isinstance(secret["password"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", secret["password"])):
        raise RuntimeError("Unexpected monitor credential format")
    return secret["username"], secret["password"]


def request(endpoint, path, secret=None, expected_body=None):
    domain, port, address = endpoint
    command = [
        "curl", "-q", "--noproxy", "*", "--silent", "--show-error",
        "--connect-timeout", "3", "--max-time", "4",
        "--resolve", f"{domain}:{port}:{address}", "--dump-header", "-",
        "--output", "/dev/null", "--write-out", "\n%{http_code}",
    ]
    config = ""
    if secret is not None:
        username, password = secret
        if username != "genealogie-monitor" or not re.fullmatch(r"[a-f0-9]{64}", password):
            raise ValueError("Unexpected monitor credential format")
        command.extend(["--config", "-"])
        config = f'user = "{username}:{password}"\n'
    if expected_body is not None:
        with tempfile.TemporaryDirectory(prefix="genealogy-probe-") as directory:
            output = Path(directory) / "response"
            command[command.index("--output") + 1] = str(output)
            command.extend(["--max-filesize", "1024", f"https://{domain}:{port}{path}"])
            result = subprocess.run(command, input=config, text=True, capture_output=True,
                                    timeout=6, check=True)
            body = output.read_bytes() if output.is_file() and output.stat().st_size <= 1024 else None
    else:
        command.append(f"https://{domain}:{port}{path}")
        result = subprocess.run(command, input=config, text=True, capture_output=True,
                                timeout=6, check=True)
    headers, separator, code = result.stdout.rpartition("\n")
    if not separator or not re.fullmatch(r"[0-9]{3}", code):
        raise RuntimeError("Invalid response from genealogy endpoint")
    if expected_body is not None and code == "200" and body != expected_body:
        raise RuntimeError("Genealogy upload probe content differs")
    return int(code), headers


def verify(kind, secret):
    endpoint = ENDPOINTS[kind]
    for path in TEST_PATHS:
        status, headers = request(endpoint, path)
        if status != 401 or not re.search(
                r"(?im)^www-authenticate:\s*basic(?:\s|$)", headers):
            raise RuntimeError("Genealogy endpoint did not require Basic authentication: " + path)
        if path == TEST_PATHS[2]:
            status, _ = request(endpoint, path, secret, expected_body=UPLOAD_PROBE_CONTENT)
        else:
            status, _ = request(endpoint, path, secret)
        allowed = {200, 301, 302} if path == TEST_PATHS[0] else {200}
        if status not in allowed:
            raise RuntimeError(f"Authenticated genealogy endpoint returned HTTP {status}: {path}")
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", choices=ENDPOINTS, required=True)
    args = parser.parse_args()
    if os.getuid() != 0:
        raise RuntimeError("Run as root directly on beelink")
    verify(args.endpoint, credentials())
    print(f"Protected {args.endpoint} genealogy endpoint verified.")


if __name__ == "__main__":
    main()
