#!/usr/bin/env python3
"""Install the gated genealogy admin link on the existing beelink WordPress site."""

import argparse
import fcntl
import importlib.util
import os
from pathlib import Path
import secrets
import socket
import stat
import subprocess


ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("beelink_jobs", ROOT / "beelink-jobs.py")
JOBS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOBS)
WEB = "beelink-wordpress-apache-1"
ISOLATED_WEB = "beelink-genealogie-apache-1"
WWW = Path("/daten/beelink-runtime/wordpress/www")
SITE = WWW / "dev.mxtracks/wordpress"
MU = SITE / "wp-content/mu-plugins"
TARGET = MU / "genealogie-admin-link.php"
MARKER = Path("/daten/beelink-runtime/wordpress/vhosts/.genealogie-admin-link-ready")
SHARED_READY = MARKER.parent / ".genealogie-ready"
ISOLATED_SITE = Path("/daten/beelink-runtime/wordpress/genealogie-isolated/site")
ISOLATED_READY = ISOLATED_SITE.parent / "vhosts/.genealogie-ready"
FRONTEND_READY = Path("/daten/beelink-runtime/frontend/vhosts/.genealogie-ready")
SOURCE = ROOT / "genealogie-admin-link.php"
LOCK = Path("/run/lock/beelink-staging-control.lock")
WEB_UID = 33
WEB_GID = 33
ADMIN_OWNER = 0


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def check_ready(marker):
    if marker.is_symlink() or not marker.is_file() or marker.resolve(strict=True) != marker:
        raise RuntimeError("Genealogy readiness marker is missing or unsafe: " + str(marker))
    info = marker.stat()
    if info.st_uid != ADMIN_OWNER or info.st_mode & 0o022:
        raise RuntimeError("Readiness marker must be root-owned and not group/world writable")


def check_prerequisites():
    JOBS.guard()
    endpoint = capture("docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if endpoint != "unix:///var/run/docker.sock" or os.environ.get("DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("Installer requires beelink's local Docker socket")
    for container in (WEB, ISOLATED_WEB):
        if capture("docker", "inspect", "-f", "{{.State.Running}}", container) != "true":
            raise RuntimeError("WordPress container is not running: " + container)
    for destination, source in (
            ("/var/www/html", str(WWW)),
            ("/etc/apache2/sites-enabled", str(MARKER.parent))):
        template = ('{{range .Mounts}}{{if eq .Destination "' + destination
                    + '"}}{{.Source}}{{end}}{{end}}')
        if capture("docker", "inspect", "-f", template, WEB) != source:
            raise RuntimeError("Unexpected WordPress container mount: " + destination)
    for path in (WWW, SITE, SITE / "wp-content"):
        if path.is_symlink() or path.resolve(strict=True) != path or not path.is_dir():
            raise RuntimeError("Unexpected WordPress path: " + str(path))
    for destination, source in (
            ("/var/www/html/genealogie", ISOLATED_SITE),
            ("/etc/apache2/sites-enabled", ISOLATED_READY.parent)):
        template = ('{{range .Mounts}}{{if eq .Destination "' + destination
                    + '"}}{{.Source}}{{end}}{{end}}')
        if capture("docker", "inspect", "-f", template, ISOLATED_WEB) != str(source):
            raise RuntimeError("Unexpected isolated WordPress mount: " + destination)
    if SHARED_READY.exists() or SHARED_READY.is_symlink():
        raise RuntimeError("Shared WordPress genealogy readiness marker must remain absent")
    for marker in (MARKER, ISOLATED_READY, FRONTEND_READY):
        check_ready(marker)
    run("docker", "exec", "--user", "www-data", WEB, "sh", "-c",
        'test -f /etc/apache2/sites-enabled/.genealogie-admin-link-ready && '
        'test -r /etc/apache2/sites-enabled/.genealogie-admin-link-ready')
    run("python3", "/usr/local/libexec/beelink-jobs/genealogie-auth-probe.py",
        "--endpoint", "primary")
    target_code = r"""
if (DB_NAME !== 'wordpress_genealogie' || is_multisite()
    || !defined('GENEALOGICAL_TREE_DEVELOP') || GENEALOGICAL_TREE_DEVELOP !== true
    || !defined('WP_HOME') || WP_HOME !== 'https://genealogie.mxtracks.info/wordpress'
    || realpath(ABSPATH) !== '/var/www/html/genealogie/wordpress'
    || realpath(wp_upload_dir()['basedir']) !==
        '/var/www/html/genealogie/wordpress/wp-content/uploads') {
    WP_CLI::error('Unexpected genealogy development instance');
}
"""
    run("docker", "exec", "--user", "www-data", ISOLATED_WEB, "wp", "--skip-plugins",
        "--skip-themes", "--skip-packages", "--path=/var/www/html/genealogie/wordpress",
        "eval", target_code)
    code = r"""
if (DB_NAME !== 'wordpress' || is_multisite()
    || realpath(ABSPATH) !== '/var/www/html/dev.mxtracks/wordpress'
    || rtrim(home_url(), '/') !== 'https://dev.mxtracks.info/wordpress') {
    WP_CLI::error('Unexpected existing WordPress instance');
}
"""
    run("docker", "exec", WEB, "wp", "--allow-root", "--skip-plugins",
        "--skip-themes", "--skip-packages", "--path=/var/www/html/dev.mxtracks/wordpress",
        "eval", code)


def verify_installed():
    container_path = "/var/www/html/dev.mxtracks/wordpress/wp-content/mu-plugins/genealogie-admin-link.php"
    run("docker", "exec", WEB, "php", "-l", container_path)
    code = r"""
if (DB_NAME !== 'wordpress' || is_multisite()
    || realpath(ABSPATH) !== '/var/www/html/dev.mxtracks/wordpress'
    || !function_exists('genealogical_develop_target')
    || !function_exists('genealogical_develop_marker')
    || genealogical_develop_marker() !== '/etc/apache2/sites-enabled/.genealogie-admin-link-ready'
    || !genealogical_develop_ready('/etc/apache2/sites-enabled/.genealogie-admin-link-ready')
    || genealogical_develop_target(wp_parse_url(home_url(), PHP_URL_HOST), true)
        !== 'https://genealogie.mxtracks.info/wordpress/wp-admin/') {
    WP_CLI::error('Installed genealogy admin link did not initialize correctly');
}
"""
    run("docker", "exec", "--user", "www-data", WEB, "wp", "--skip-plugins",
        "--skip-themes", "--skip-packages", "--path=/var/www/html/dev.mxtracks/wordpress",
        "eval", code)


def install_file(content):
    parent = MU.parent
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    created_directory = False
    created_identity = None
    try:
        info = os.fstat(parent_fd)
        if info.st_uid != WEB_UID or info.st_gid != WEB_GID or info.st_mode & 0o022:
            raise RuntimeError("Unexpected ownership or writable permissions on wp-content")
        try:
            directory = os.open(MU.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=parent_fd)
        except FileNotFoundError:
            os.mkdir(MU.name, 0o700, dir_fd=parent_fd)
            created_directory = True
            directory = os.open(MU.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=parent_fd)
            info = os.fstat(directory)
            created_identity = (info.st_dev, info.st_ino)
            os.fchown(directory, ADMIN_OWNER, WEB_GID)
            os.fchmod(directory, 0o750)
        try:
            info = os.fstat(directory)
            if info.st_uid != ADMIN_OWNER or info.st_gid != WEB_GID or info.st_mode & 0o022:
                raise RuntimeError("Unexpected ownership or writable permissions on must-use plugins")

            def same_directory():
                current = MU.stat(follow_symlinks=False)
                return (stat.S_ISDIR(current.st_mode) and
                        (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino))

            if not same_directory():
                raise RuntimeError("Must-use plugin directory changed during installation")
            try:
                existing = os.open(TARGET.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   dir_fd=directory)
            except FileNotFoundError:
                existing = None
            except OSError as error:
                raise RuntimeError("Existing genealogy admin link differs or is unsafe") from error
            if existing is not None:
                with os.fdopen(existing, "rb") as stream:
                    file_info = os.fstat(stream.fileno())
                    if (not stat.S_ISREG(file_info.st_mode) or file_info.st_uid != ADMIN_OWNER
                            or file_info.st_mode & 0o022):
                        raise RuntimeError("Existing admin link is not root-owned and protected")
                    if stream.read(len(content) + 1) != content:
                        raise RuntimeError("Existing genealogy admin link differs; inspect it first")
                verify_installed()
                if not same_directory():
                    raise RuntimeError("Must-use plugin directory changed during verification")
                return

            name = ".genealogie-admin-link-" + secrets.token_hex(16)
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            installed_inode = None
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o644)
                    os.fsync(stream.fileno())
                os.link(name, TARGET.name, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
                installed_inode = os.stat(TARGET.name, dir_fd=directory, follow_symlinks=False).st_ino
                if not same_directory():
                    raise RuntimeError("Must-use plugin directory changed during installation")
                verify_installed()
                if not same_directory():
                    raise RuntimeError("Must-use plugin directory changed during verification")
            except BaseException:
                if installed_inode is not None:
                    current = os.stat(TARGET.name, dir_fd=directory, follow_symlinks=False)
                    if stat.S_ISREG(current.st_mode) and current.st_ino == installed_inode:
                        os.unlink(TARGET.name, dir_fd=directory)
                    else:
                        raise RuntimeError("Installed link changed during verification; inspect it manually")
                raise
            finally:
                os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)
    except BaseException:
        if created_directory:
            try:
                info = os.stat(MU.name, dir_fd=parent_fd, follow_symlinks=False)
                if (not stat.S_ISDIR(info.st_mode) or created_identity is None
                        or (info.st_dev, info.st_ino) != created_identity):
                    raise RuntimeError("New MU-plugin directory changed; inspect it manually")
                os.rmdir(MU.name, dir_fd=parent_fd)
            except OSError as error:
                raise RuntimeError("Could not remove newly created MU-plugin directory") from error
        raise
    finally:
        os.close(parent_fd)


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
        if SOURCE.is_symlink() or not SOURCE.is_file():
            raise RuntimeError("Admin link source is missing or unsafe")
        install_file(SOURCE.read_bytes())
    print("Gated genealogy admin link installed on the existing WordPress site.")


if __name__ == "__main__":
    main()
