#!/usr/bin/env python3
"""Deploy the existing genealogy mirror certificate and enable its renewal."""

import fcntl
import importlib.util
import os
from pathlib import Path
import socket
import ssl
import stat
import tarfile
import tempfile


CONTROLLER = Path("/usr/local/libexec/renew-beelink-certificates.py")


def load_controller():
    info = CONTROLLER.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError("Unsafe certificate renewal controller")
    spec = importlib.util.spec_from_file_location("beelink_certificates", CONTROLLER)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load certificate renewal controller")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def deploy(certs):
    domain = certs.GENEALOGY_MIRROR
    expected = certs.validate_certificate(certs.CONFIG, domain, domain)
    directory = certs.CONFIG / "live" / domain
    with tempfile.TemporaryFile() as archive:
        with tarfile.open(fileobj=archive, mode="w") as stream:
            stream.dereference = True
            for name in ("fullchain.pem", "privkey.pem"):
                stream.add(directory / name, arcname=name, recursive=False)
        archive.seek(0)
        certs.run("ssh", "-i", "/home/hannes/.ssh/mac2016-cert-deploy",
                  "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                  "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=15",
                  "-o", "HostKeyAlias=mac2016", "-o",
                  "UserKnownHostsFile=/home/hannes/.ssh/known_hosts",
                  "hannes@192.168.178.70", domain, stdin=archive, timeout=120)
    with socket.create_connection(("192.168.178.70", 8443), timeout=10) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=domain) as tls:
            if tls.getpeercert(binary_form=True) != expected:
                raise RuntimeError("mac2016 served a different certificate")
            tls.sendall(f"GET /wordpress/ HTTP/1.1\r\nHost: {domain}:8443\r\n"
                        "Connection: close\r\n\r\n".encode("ascii"))
            response = tls.recv(4096)
            if not response.startswith((b"HTTP/1.1 401 ", b"HTTP/1.0 401 ")):
                raise RuntimeError("The genealogy mirror did not require authentication")


def enable(certs):
    certs.guard()
    with certs.LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        certs.recover_certificate_import()
        certs.validate()
        if not certs.genealogy_enabled():
            raise RuntimeError(
                "Both genealogy certificate lineages must first be imported into Certbot")
        marker = certs.STATE / "genealogy-mirror-deploy-enabled"
        if marker.exists() or marker.is_symlink():
            if not certs.genealogy_deploy_enabled("mirror"):
                raise RuntimeError("Unexpected mirror certificate deployment marker")
            already_enabled = True
        else:
            already_enabled = False
        deploy(certs)
        if not already_enabled:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
            try:
                os.fchmod(fd, 0o644)
                os.fsync(fd)
            finally:
                os.close(fd)
            directory = os.open(certs.STATE, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    print("Genealogy mirror certificate deployed and verified; daily renewal enabled.")


def main():
    os.umask(0o077)
    enable(load_controller())


if __name__ == "__main__":
    main()
