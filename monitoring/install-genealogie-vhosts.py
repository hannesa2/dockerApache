#!/usr/bin/env python3
"""Install isolated genealogy Apache vhosts in a blocked, unready state."""

import argparse
import fcntl
import importlib.util
import os
from pathlib import Path
import socket
import stat


ROOT = Path(__file__).resolve().parent
VHOST_SPEC = importlib.util.spec_from_file_location(
    "genealogie_vhosts", ROOT / "genealogie-vhosts.py")
VHOSTS = importlib.util.module_from_spec(VHOST_SPEC)
VHOST_SPEC.loader.exec_module(VHOSTS)
JOBS_SPEC = importlib.util.spec_from_file_location(
    "beelink_jobs", ROOT / "beelink-jobs.py")
JOBS = importlib.util.module_from_spec(JOBS_SPEC)
JOBS_SPEC.loader.exec_module(JOBS)
RENEW_SPEC = importlib.util.spec_from_file_location(
    "beelink_certificate_renewal", ROOT / "renew-beelink-certificates.py")
RENEW = importlib.util.module_from_spec(RENEW_SPEC)
RENEW_SPEC.loader.exec_module(RENEW)

FRONTEND = Path("/daten/beelink-runtime/frontend/vhosts")
BACKEND = Path("/daten/beelink-runtime/wordpress/vhosts")
SERVED = Path("/daten/beelink-runtime/host-configuration/etc/letsencrypt")
FRONTEND_CONTAINER = "beelink-frontend-frontend-1"
BACKEND_CONTAINER = "beelink-wordpress-apache-1"
LOCK = Path("/run/lock/beelink-staging-control.lock")
WEB_GROUP = 33
FILES = (
    (BACKEND / "genealogie.conf", VHOSTS.primary_backend()),
    (FRONTEND / "genealogie.mxtracks.info.conf", VHOSTS.primary_frontend()),
)


def run(*args, **kwargs):
    return JOBS.run(*args, **kwargs)


def capture(*args):
    return JOBS.capture(*args)


def check_certificates():
    directory = SERVED / "live" / VHOSTS.PRIMARY
    archive_path = SERVED / "archive"
    if (directory.is_symlink() or not directory.is_dir()
            or archive_path.is_symlink() or not archive_path.is_dir()):
        raise RuntimeError("Served genealogy certificate directories are unsafe")
    archive = archive_path.resolve(strict=True)
    for name in ("cert.pem", "chain.pem", "fullchain.pem", "privkey.pem"):
        path = directory / name
        if path.is_symlink():
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(archive):
                raise RuntimeError("Served certificate link escapes its archive: " + str(path))
        elif not path.is_file():
            raise RuntimeError("Missing served certificate file: " + str(path))
    cert = directory / "cert.pem"
    key = directory / "privkey.pem"
    run("openssl", "x509", "-in", str(cert), "-noout", "-checkend", "604800")
    run("openssl", "verify", "-purpose", "sslserver", "-verify_hostname",
        VHOSTS.PRIMARY, "-untrusted", str(directory / "chain.pem"), str(cert))
    if capture("openssl", "x509", "-in", str(cert), "-pubkey", "-noout") != capture(
            "openssl", "pkey", "-in", str(key), "-pubout"):
        raise RuntimeError("Served genealogy certificate and private key differ")
    if (directory / "fullchain.pem").read_bytes() != (
            cert.read_bytes() + (directory / "chain.pem").read_bytes()):
        raise RuntimeError("Served genealogy full chain is inconsistent")


def check_prerequisites():
    JOBS.guard()
    endpoint = capture("docker", "context", "inspect", "--format",
                       "{{.Endpoints.docker.Host}}")
    if endpoint != "unix:///var/run/docker.sock" or os.environ.get(
            "DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("Installer requires beelink's local Docker socket")
    check_certificates()
    for container, directory in ((FRONTEND_CONTAINER, FRONTEND),
                                 (BACKEND_CONTAINER, BACKEND)):
        if capture("docker", "inspect", "-f", "{{.State.Running}}", container) != "true":
            raise RuntimeError("Required Apache container is not running: " + container)
        template = ('{{range .Mounts}}{{if eq .Destination "/etc/apache2/sites-enabled"}}'
                    '{{.Source}}{{end}}{{end}}')
        if capture("docker", "inspect", "-f", template, container) != str(directory):
            raise RuntimeError("Unexpected Apache vhost mount: " + container)
    for directory in (FRONTEND, BACKEND):
        if (directory.is_symlink() or not directory.is_dir()
                or directory.resolve(strict=True) != directory):
            raise RuntimeError("Unexpected Apache vhost directory: " + str(directory))
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Vhost directory must be root-owned and not group/world writable")


def check_install_targets():
    for directory in (FRONTEND, BACKEND):
        marker = directory / ".genealogie-ready"
        if marker.exists() or marker.is_symlink():
            raise RuntimeError("Refusing to replace an already published genealogy vhost")
    for path, content in FILES:
        if path.is_symlink():
            raise RuntimeError("Refusing symlinked genealogy vhost: " + str(path))
        if path.exists():
            info = path.stat()
            if (not path.is_file() or info.st_uid != 0 or info.st_mode & 0o022
                    or path.read_text() != content):
                raise RuntimeError("Existing genealogy vhost differs or is unsafe: " + str(path))
    for path, _ in FILES:
        temporary = path.with_name(path.name + ".new")
        if temporary.exists() or temporary.is_symlink():
            raise RuntimeError("Incomplete vhost staging file requires inspection: "
                               + str(temporary))


def apache_reload():
    for container in (BACKEND_CONTAINER, FRONTEND_CONTAINER):
        run("docker", "exec", container, "apache2ctl", "configtest")
    for container in (BACKEND_CONTAINER, FRONTEND_CONTAINER):
        run("docker", "exec", container, "apache2ctl", "graceful")


def verify_blocked():
    code = capture("curl", "--noproxy", "*", "--silent", "--show-error", "--max-time",
                   "35", "--resolve", VHOSTS.PRIMARY + ":443:127.0.0.1",
                   "--output", "/dev/null", "--write-out", "%{http_code}",
                   "https://" + VHOSTS.PRIMARY + "/wordpress/")
    if code != "503":
        raise RuntimeError("New genealogy HTTPS vhost did not remain blocked: HTTP " + code)
    php = r"""
$context = stream_context_create(['http' => [
    'header' => "Host: genealogie.mxtracks.info\r\n",
    'ignore_errors' => true,
]]);
@file_get_contents('http://127.0.0.1/', false, $context);
if (empty($http_response_header) || !preg_match('/\s503\s/', $http_response_header[0])) {
    fwrite(STDERR, "Genealogy backend did not return HTTP 503.\n");
    exit(1);
}
"""
    run("docker", "exec", BACKEND_CONTAINER, "php", "-r", php)


def write_new_file(path, content):
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = path.name + ".new"
    created = False
    installed = False
    try:
        info = os.fstat(parent_fd)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise RuntimeError("Vhost directory changed while installing: " + str(path.parent))
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o640, dir_fd=parent_fd)
        created = True
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.fchown(stream.fileno(), 0, WEB_GROUP)
            os.fsync(stream.fileno())
        os.link(temporary, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd,
                follow_symlinks=False)
        installed = True
        os.unlink(temporary, dir_fd=parent_fd)
        created = False
    except BaseException:
        if installed:
            source = os.stat(temporary, dir_fd=parent_fd, follow_symlinks=False)
            target = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            if (source.st_dev, source.st_ino) == (target.st_dev, target.st_ino):
                os.unlink(path.name, dir_fd=parent_fd)
        if created:
            os.unlink(temporary, dir_fd=parent_fd)
        raise
    finally:
        os.close(parent_fd)


def install_files():
    check_install_targets()
    previous_modes = {}
    created = []
    try:
        for directory in (FRONTEND, BACKEND):
            info = directory.stat()
            previous_modes[directory] = (info.st_gid, stat.S_IMODE(info.st_mode))
            os.chown(directory, 0, WEB_GROUP)
            os.chmod(directory, 0o750)
        for path, content in FILES:
            if not path.exists():
                write_new_file(path, content)
                created.append(path)
        apache_reload()
        verify_blocked()
    except BaseException as error:
        for path in reversed(created):
            if path.is_file() and not path.is_symlink() and path.read_text() == dict(
                    (p, text) for p, text in FILES)[path]:
                path.unlink()
        try:
            apache_reload()
        except BaseException as rollback_error:
            raise RuntimeError(
                f"Vhost installation failed ({error}); Apache rollback reload failed "
                f"({rollback_error})") from error
        finally:
            for directory, (group, mode) in previous_modes.items():
                os.chown(directory, 0, group)
                os.chmod(directory, mode)
        raise
    print("Primary genealogy vhosts installed and verified as HTTP 503; no readiness marker was created.",
          flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true", required=True)
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0].lower() != "beelink":
        raise RuntimeError("Run as root directly on beelink")
    os.umask(0o077)
    check_prerequisites()
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check_prerequisites()
        install_files()


if __name__ == "__main__":
    main()
