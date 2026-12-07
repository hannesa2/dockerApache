#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
umask 077

fail() { echo "ERROR: $*" >&2; exit 1; }
[[ $# == 1 && ( "$1" == --backup || "$1" == --backup-before-publish ||
                 "$1" == --backup-isolated || "$1" == --backup-isolated-before-publish ) &&
   "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run as root directly on beelink with a supported backup mode."
before_publish=false
isolated=false
[[ "$1" != --backup-before-publish && "$1" != --backup-isolated-before-publish ]] || before_publish=true
[[ "$1" != --backup-isolated && "$1" != --backup-isolated-before-publish ]] || isolated=true
for cmd in backintime docker findmnt flock gzip sha256sum python3 curl cmp realpath; do
    command -v "$cmd" >/dev/null || fail "Missing command: $cmd"
done

site=/daten/beelink-runtime/wordpress/www/genealogie
stage=/daten/beelink-backups/backintime-genealogie
destination=/datenBackup/genealogie-wordpress-root
history="$destination/backintime/beelink/root/1"
web=beelink-wordpress-apache-1
db=beelink-databases-native-mysql-1
mount_destination=/var/www/html
mount_source=/daten/beelink-runtime/wordpress/www
if [[ "$isolated" == true ]]; then
    site=/daten/beelink-runtime/wordpress/genealogie-isolated/site
    web=beelink-genealogie-apache-1
    mount_destination=/var/www/html/genealogie
    mount_source="$site"
fi
config=""
temp=""
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    [[ -z "$temp" ]] || rm -f -- "$temp"
    [[ -z "$config" ]] || rm -f -- "$config"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
exec 9>/run/lock/owncloud-backintime-online.lock
flock -n 9 || fail "Another Back In Time operation is running."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c &&
   "$(findmnt -rn -M /datenBackup -t ext4 -o UUID)" == fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1 ]] ||
    fail "Expected data and backup filesystems are not mounted."
[[ ! -L "$site" && -f "$site/wordpress/wp-config.php" &&
   -d "$site/wordpress/wp-content/uploads" && ! -L "$site/wordpress/wp-content/uploads" ]] ||
    fail "Expected isolated genealogy site or uploads directory missing."
[[ "$(realpath "$site")" == "$site" &&
   "$(realpath "$site/wordpress/wp-content/uploads")" == "$site/wordpress/wp-content/uploads" ]] ||
    fail "Genealogy site or uploads resolves through a symlink."
[[ "$(docker inspect -f '{{.State.Running}}' "$web")" == true &&
   "$(docker inspect -f '{{.State.Running}}' "$db")" == true &&
   "$(docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$mount_destination\"}}{{.Source}}{{end}}{{end}}" "$web")" == "$mount_source" ]] ||
    fail "Unexpected WordPress containers or document root."
docker exec "$web" wp --allow-root --skip-plugins --skip-themes --skip-packages \
    --path=/var/www/html/genealogie/wordpress eval '
if (DB_NAME !== "wordpress_genealogie" ||
    !defined("GENEALOGICAL_TREE_DEVELOP") || GENEALOGICAL_TREE_DEVELOP !== true ||
    realpath(wp_upload_dir()["basedir"]) !== "/var/www/html/genealogie/wordpress/wp-content/uploads") {
    WP_CLI::error("Unexpected genealogy database, development flag or uploads path");
}
' || fail "Genealogy WordPress isolation check failed."
if [[ "$before_publish" == true ]]; then
    backend_marker=/daten/beelink-runtime/wordpress/vhosts/.genealogie-ready
    frontend_marker=/daten/beelink-runtime/frontend/vhosts/.genealogie-ready
    [[ -f "$site/wordpress/.maintenance" && ! -L "$site/wordpress/.maintenance" ]] ||
        fail "Pre-publication backup requires the WordPress maintenance file."
    for marker in "$backend_marker" "$frontend_marker"; do
        [[ ! -e "$marker" && ! -L "$marker" ]] ||
            fail "Pre-publication backup requires both Apache readiness markers to be absent."
    done
    if [[ "$isolated" == true ]]; then
        marker=/daten/beelink-runtime/wordpress/genealogie-isolated/vhosts/.genealogie-ready
        [[ ! -e "$marker" && ! -L "$marker" ]] ||
            fail "Pre-publication backup requires the isolated backend readiness marker to be absent."
    fi
    code="$(curl --noproxy '*' --silent --show-error --max-time 10 \
        --resolve genealogie.mxtracks.info:443:127.0.0.1 --output /dev/null \
        --write-out '%{http_code}' https://genealogie.mxtracks.info/wordpress/)" ||
        fail "Genealogy pre-publication endpoint could not be checked."
    [[ "$code" == 503 ]] || fail "Genealogy site is not safely blocked (HTTP $code)."
else
    if [[ "$isolated" == true ]]; then
        python3 /usr/local/libexec/beelink-jobs/genealogie-auth-probe.py --endpoint primary ||
            fail "Protected genealogy WordPress check failed."
    else
        curl --noproxy '*' -fsS --max-time 10 --resolve genealogie.mxtracks.info:443:127.0.0.1 \
            https://genealogie.mxtracks.info/wordpress/ >/dev/null ||
            fail "Genealogy WordPress is unavailable."
    fi
fi
for dir in "$stage" "$destination"; do
    [[ ! -L "$dir" ]] || fail "Refusing symlink: $dir"
    [[ -e "$dir" ]] || install -d -o root -g root -m 0700 "$dir"
    [[ -d "$dir" && "$(stat -c '%u:%a' "$dir")" == 0:700 ]] ||
        fail "Directory is not root-private: $dir"
    [[ "$(realpath "$dir")" == "$dir" ]] || fail "Directory resolves through a symlink: $dir"
done
python3 - "$site" "$destination" <<'PY'
import os
import shutil
import stat
import sys

def fail_walk(error):
    raise error

size = 0
for root, directories, files in os.walk(sys.argv[1], followlinks=False, onerror=fail_walk):
    for name in directories:
        path = os.path.join(root, name)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise SystemExit("ERROR: Unsupported directory or symlink in genealogy site: " + path)
    for name in files:
        path = os.path.join(root, name)
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            raise SystemExit("ERROR: Unsupported file or symlink in genealogy site: " + path)
        size += info.st_size
free = shutil.disk_usage(sys.argv[2]).free
needed = 100 * 1024**3 + size * 3 // 2 + 1024**3
print(f"Genealogy WordPress: {size / 1024**3:.2f} GiB; backup free: {free / 1024**3:.1f} GiB.")
if free < needed:
    raise SystemExit("ERROR: Insufficient backup space with 100 GiB safety reserve.")
PY
[[ ! -e "$history/new_snapshot" && ! -L "$history/new_snapshot" ]] ||
    fail "Incomplete genealogy snapshot exists; inspect before retrying."

engines="$(docker exec "$db" mysql --defaults-extra-file=/run/restore-client.cnf \
    --batch --skip-column-names -e \
    "SELECT COUNT(*), SUM(engine <> 'InnoDB') FROM information_schema.tables WHERE table_schema='wordpress_genealogie' AND table_type='BASE TABLE'")"
[[ "$engines" =~ ^[0-9]+[[:space:]]+0$ && "${engines%%[[:space:]]*}" != 0 ]] ||
    fail "Genealogy database is missing or has non-InnoDB tables."
objects="$(docker exec "$db" mysql --defaults-extra-file=/run/restore-client.cnf \
    --batch --skip-column-names -e \
    "SELECT (SELECT COUNT(*) FROM information_schema.views WHERE table_schema='wordpress_genealogie'), (SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema='wordpress_genealogie'), (SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema='wordpress_genealogie'), (SELECT COUNT(*) FROM information_schema.events WHERE event_schema='wordpress_genealogie'), (SELECT COUNT(*) FROM information_schema.key_column_usage WHERE table_schema='wordpress_genealogie' AND referenced_table_schema IS NOT NULL AND referenced_table_schema <> 'wordpress_genealogie')")"
[[ "$objects" =~ ^0[[:space:]]+0[[:space:]]+0[[:space:]]+0[[:space:]]+0$ ]] ||
    fail "Genealogy schema contains unsupported views, triggers, routines, events or cross-schema keys."
temp="$(mktemp "$stage/.wordpress_genealogie.sql.gz.XXXXXXXX")"
docker exec "$db" mysqldump --defaults-extra-file=/run/restore-client.cnf \
    --single-transaction --quick --no-tablespaces --skip-triggers --skip-add-locks \
    --set-gtid-purged=OFF --hex-blob wordpress_genealogie | gzip > "$temp"
[[ -s "$temp" ]] && gzip -t "$temp" || fail "MySQL dump is invalid."
mv -f -- "$temp" "$stage/wordpress_genealogie.sql.gz"
temp=""
python3 -c 'from datetime import datetime; print(datetime.now().astimezone().isoformat())' > "$stage/captured-at"
sha256sum "$stage/wordpress_genealogie.sql.gz" > "$stage/wordpress_genealogie.sql.gz.sha256"

config="$(mktemp /run/genealogie-wordpress-backintime.XXXXXXXX)"
cat > "$config" <<EOF
profiles.version=1
profile1.name=genealogie-WordPress-online
profile1.snapshots.mode=local
profile1.snapshots.path=$destination
profile1.snapshots.path.host=beelink
profile1.snapshots.path.user=root
profile1.snapshots.path.profile=1
profile1.snapshots.include.size=2
profile1.snapshots.include.1.type=0
profile1.snapshots.include.1.value=$site
profile1.snapshots.include.2.type=0
profile1.snapshots.include.2.value=$stage
profile1.snapshots.exclude.size=0
profile1.snapshots.continue_on_errors=false
profile1.snapshots.automatic_backup_mode=0
profile1.snapshots.remove_old_snapshots.enabled=false
profile1.snapshots.smart_remove=false
profile1.snapshots.min_free_space.enabled=false
profile1.snapshots.min_free_inodes.enabled=false
profile1.snapshots.take_snapshot_regardless_of_changes=true
profile1.snapshots.preserve_acl=true
profile1.snapshots.preserve_xattr=true
EOF
backintime --config "$config" --profile 1 check-config --no-crontab
previous=""
if [[ -L "$history/last_snapshot" ]]; then
    previous="$(backintime --config "$config" --profile 1 --quiet show --last --path)"
fi
echo "Backing up genealogy WordPress online; database and files may differ in time."
backintime --config "$config" --profile 1 backup
snapshot="$(backintime --config "$config" --profile 1 --quiet show --last --path)"
[[ "$snapshot" == "$history/"* && "$snapshot" != "$previous" && ! -L "$snapshot" &&
   -d "$snapshot" && ! -e "$snapshot/failed" &&
   -f "$snapshot/backup$site/wordpress/wp-config.php" &&
   -d "$snapshot/backup$site/wordpress/wp-content/uploads" &&
   -f "$snapshot/backup$stage/wordpress_genealogie.sql.gz" ]] ||
    fail "Completed genealogy snapshot is missing required content."
cmp "$stage/wordpress_genealogie.sql.gz" "$snapshot/backup$stage/wordpress_genealogie.sql.gz" ||
    fail "Snapshot MySQL dump differs from captured dump."
cmp "$stage/captured-at" "$snapshot/backup$stage/captured-at" ||
    fail "Snapshot does not contain this run's capture."
gzip -t "$snapshot/backup$stage/wordpress_genealogie.sql.gz"
python3 - "$snapshot/backup$site" <<'PY'
import os
import stat
import sys

def fail_walk(error):
    raise error

for root, directories, files in os.walk(sys.argv[1], followlinks=False, onerror=fail_walk):
    for name in directories:
        path = os.path.join(root, name)
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise SystemExit("ERROR: Unsupported directory or symlink in snapshot: " + path)
    for name in files:
        path = os.path.join(root, name)
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise SystemExit("ERROR: Unsupported file or symlink in snapshot: " + path)
PY
echo "Verified online genealogy snapshot: $snapshot"
echo "WARNING: Online WordPress files and database are not a point-in-time pair."
