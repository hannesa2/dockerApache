#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

service=beelink-genealogie.service
runtime=/daten/beelink-runtime
destination=/datenBackup/genealogie-wordpress-root/dedicated
plugin=/home/hannes/git/genealogie-develop
fail() { echo "Genealogie backup: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c &&
   "$(findmnt -rn -M /datenBackup -t ext4 -o UUID)" == fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1 ]] ||
    fail "Expected data and backup filesystems are not mounted."
for path in "$runtime/genealogie-database" "$runtime/wordpress/genealogie-isolated" "$destination"; do
    [[ -d "$path" && ! -L "$path" && "$(realpath "$path")" == "$path" &&
       "$(stat -c '%u:%a' "$path")" == 0:700 ]] || fail "Unsafe directory: $path"
done
command -v git >/dev/null || fail "Missing command: git"
[[ -d "$plugin" && ! -L "$plugin" && "$(realpath "$plugin")" == "$plugin" ]] ||
    fail "The dedicated plugin checkout is missing or unsafe."
plugin_commit="$(git -c safe.directory="$plugin" -C "$plugin" rev-parse --verify HEAD)" ||
    fail "Could not identify the dedicated plugin checkout."
[[ "$plugin_commit" =~ ^[a-f0-9]{40}$ ]] ||
    fail "The dedicated plugin checkout has an invalid commit."
[[ -f "$runtime/wordpress/genealogie-isolated/dedicated-wp-config.php" &&
   ! -L "$runtime/wordpress/genealogie-isolated/dedicated-wp-config.php" ]] ||
    fail "Dedicated WordPress configuration is missing."

exec 7>/run/lock/beelink-genealogie-backup.lock
flock -w 300 7 || fail "Another dedicated genealogy backup is running."

restart=false
locked=false
backup_locked=false
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [[ "$backup_locked" == true ]]; then
        if ! flock -u 8; then
            echo "Genealogie backup: could not release backup lock." >&2
            status=1
        fi
        exec 8>&-
    fi
    if [[ "$locked" == true ]]; then
        if ! flock -u 9; then
            echo "Genealogie backup: could not release lifecycle lock." >&2
            status=1
        fi
        exec 9>&-
    fi
    if [[ "$restart" == true ]] && ! systemctl start "$service"; then
        echo "Genealogie backup: could not restart $service; inspect immediately." >&2
        status=1
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
service_active() {
    local status
    if systemctl is-active --quiet "$service"; then
        return 0
    else
        status=$?
        [[ "$status" == 3 ]] || fail "Could not determine whether $service is active."
        return 1
    fi
}
plugin_mount="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/www/html/genealogie/wordpress/wp-content/plugins/genealogical-tree-develop"}}{{.Source}}{{end}}{{end}}' beelink-genealogie-apache-1)" ||
    fail "Could not inspect the dedicated plugin mount."
[[ "$plugin_mount" == "$plugin" ]] ||
    fail "The dedicated plugin mount does not match the checkout included in this backup."
if service_active; then
    restart=true
    systemctl stop "$service"
fi
exec 9>/run/lock/beelink-staging-control.lock
flock -w 300 9 || fail "Another genealogy operation holds the lifecycle lock."
locked=true
exec 8>/run/lock/owncloud-backintime-online.lock
flock -w 300 8 || fail "Another backup operation is running."
backup_locked=true
if service_active; then
    fail "The genealogy service started during backup preparation."
fi
for container in beelink-genealogie-apache-1 beelink-genealogie-database-1; do
    [[ "$(docker inspect -f '{{.State.Running}} {{.State.ExitCode}}' "$container")" == "false 0" ]] ||
        fail "The dedicated container is missing, running or did not stop cleanly: $container"
done
docker ps -q --no-trunc | python3 -c '
import json, os, pathlib, subprocess, sys
protected = [pathlib.Path("/daten/beelink-runtime/genealogie-database"),
             pathlib.Path("/daten/beelink-runtime/wordpress/genealogie-isolated")]
for ident in sys.stdin.read().split():
    mounts = json.loads(subprocess.check_output(
        ["docker", "inspect", ident, "--format", "{{json .Mounts}}"], text=True, timeout=30))
    for mount in mounts:
        source = mount.get("Source")
        if not isinstance(source, str) or not source.startswith("/"):
            raise SystemExit("Unexpected Docker mount")
        source = pathlib.Path(os.path.realpath(source))
        if any(source == item or source in item.parents or item in source.parents for item in protected):
            raise SystemExit("Running container can access genealogy data: " + ident)
'
python3 - "$runtime/genealogie-database" "$runtime/wordpress/genealogie-isolated/site" "$plugin" <<'PY'
import pathlib, re, sys
sources = [pathlib.Path(p) for p in sys.argv[1:]]
for path in [sources[2], *sources[2].rglob("*")]:
    if path.is_symlink() or not (path.is_dir() or path.is_file()):
        raise SystemExit("Unsupported entry in genealogy plugin checkout: " + str(path))
with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
    for line in mounts:
        fields = line.split()
        if len(fields) < 6:
            raise SystemExit("Invalid mount information")
        mount = pathlib.Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[4]))
        if any(mount.is_relative_to(source) for source in sources):
            raise SystemExit("Unexpected mount inside genealogy backup source: " + str(mount))
PY

size="$(du -sb "$runtime/genealogie-database" "$runtime/wordpress/genealogie-isolated/site" "$plugin" |
    awk '{total += $1} END {printf "%.0f", total}')"
free="$(df -B1 --output=avail "$destination" | tail -n 1 | tr -d ' ')"
[[ "$size" =~ ^[0-9]+$ && "$free" =~ ^[0-9]+$ &&
   "$free" -ge $((size + 101 * 1024 * 1024 * 1024)) ]] ||
    fail "Not enough backup space; 100 GiB must remain free."
partial="$(mktemp -d "$destination/.incomplete-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXXXX")"
archive="$partial/genealogie.tar.gz"
tar --create --gzip --file "$archive" --numeric-owner --acls --xattrs \
    -C "$runtime" genealogie-database wordpress/genealogie-isolated/site \
    wordpress/genealogie-isolated/dedicated-wp-config.php \
    -C "$(dirname "$plugin")" "$(basename "$plugin")"
gzip -t "$archive"
tar --list --gzip --file "$archive" >/dev/null
tar --list --gzip --file "$archive" | grep '^genealogie-develop/' >/dev/null ||
    fail "Backup archive does not contain the dedicated plugin checkout."
[[ "$(git -c safe.directory="$plugin" -C "$plugin" rev-parse --verify HEAD)" == "$plugin_commit" ]] ||
    fail "The dedicated plugin checkout changed while it was being backed up."
(cd "$partial" && sha256sum genealogie.tar.gz > SHA256SUMS && sha256sum -c SHA256SUMS)
python3 - "$partial" <<'PY'
import os, sys
directory = sys.argv[1]
for name in ("genealogie.tar.gz", "SHA256SUMS"):
    with open(os.path.join(directory, name), "rb") as stream:
        os.fsync(stream.fileno())
fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PY
complete="$destination/${partial##*/.incomplete-}"
[[ ! -e "$complete" && ! -L "$complete" ]] || fail "Backup destination already exists."
mv -- "$partial" "$complete"
python3 - "$destination" <<'PY'
import os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try:
    os.fsync(fd)
finally:
    os.close(fd)
PY
echo "Genealogie backup saved: $complete"
echo "Included dedicated plugin checkout at commit $plugin_commit."
echo "The source seed was originally copied online; privileged host writers are not blocked."
