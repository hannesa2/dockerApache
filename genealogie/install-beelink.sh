#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

source_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
work=/daten/beelink-runtime/wordpress/genealogie-isolated
database=/daten/beelink-runtime/genealogie-database
backup=/datenBackup/genealogie-wordpress-root/dedicated/20261208T210637Z-cd4f2740f649e985
install_dir=/usr/local/libexec/beelink-genealogie-stack
config=/etc/beelink-genealogie.env
unit=/etc/systemd/system/beelink-genealogie.service

fail() { echo "Genealogie: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c &&
   "$(findmnt -rn -M /datenBackup -t ext4 -o UUID)" == fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1 ]] ||
    fail "Expected data and backup filesystems are not mounted."
for path in "$work" "$database" "$backup"; do
    [[ -d "$path" && ! -L "$path" && "$(realpath "$path")" == "$path" &&
       "$(stat -c '%u:%a' "$path")" == 0:700 ]] || fail "Unsafe directory: $path"
done
[[ -f "$backup/complete.json" && ! -L "$backup/complete.json" &&
   -f "$backup/credentials/dedicated-wp-config.php" ]] || fail "Stopped candidate backup is missing."
candidate="$work/dedicated-db-config-candidate/wp-config.php"
[[ -f "$candidate" && ! -L "$candidate" && "$(stat -c '%u:%a' "$candidate")" == 0:600 ]] ||
    fail "Staged dedicated configuration is missing or unsafe."
cmp -s "$candidate" "$backup/credentials/dedicated-wp-config.php" ||
    fail "Staged configuration does not match the saved backup."
for path in "$install_dir" "$config" "$unit" "$work/dedicated-wp-config.php"; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "Already exists; inspect before retry: $path"
done
for marker in "$work/vhosts/.genealogie-ready" \
              /daten/beelink-runtime/frontend/vhosts/.genealogie-ready; do
    [[ ! -e "$marker" && ! -L "$marker" ]] || fail "Site is not blocked: $marker"
done
for name in beelink-genealogie-apache-1 beelink-genealogie-database-1; do
    [[ -z "$(docker ps -aq --no-trunc --filter "name=^/$name$")" ]] ||
        fail "Dedicated container already exists: $name"
done
if docker network inspect beelink_genealogie_dedicated_private >/dev/null 2>&1; then
    fail "Dedicated network already exists; inspect before retry."
fi
docker ps -aq --no-trunc | python3 -c '
import json, os, pathlib, subprocess, sys
protected = [pathlib.Path("/daten/beelink-runtime/genealogie-database"),
             pathlib.Path("/daten/beelink-runtime/wordpress/genealogie-isolated")]
ids = sys.stdin.read().split()
if not ids:
    raise SystemExit("No Docker containers found")
for ident in ids:
    mounts = json.loads(subprocess.check_output(
        ["docker", "inspect", ident, "--format", "{{json .Mounts}}"], text=True, timeout=30))
    for mount in mounts:
        source = mount.get("Source")
        if not isinstance(source, str) or not source.startswith("/"):
            raise SystemExit("Unexpected Docker mount")
        source = pathlib.Path(os.path.realpath(source))
        if any(source == item or source in item.parents or item in source.parents for item in protected):
            raise SystemExit("Another container can access isolated genealogy data: " + ident)
'
apache_image="$(docker inspect -f '{{.Image}}' beelink-wordpress-apache-1)"
mysql_image="$(docker inspect -f '{{.Image}}' beelink-databases-native-mysql-1)"
[[ "$apache_image" =~ ^sha256:[a-f0-9]{64}$ && "$mysql_image" =~ ^sha256:[a-f0-9]{64}$ ]] ||
    fail "Could not identify the existing images."
[[ "$(docker image inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$mysql_image" | grep -c '^MYSQL_MAJOR=8.0$')" == 1 ]] ||
    fail "The dedicated database requires the current MySQL 8.0 image."
python3 - "$database/initialization-complete.json" "$mysql_image" <<'PY'
import json, os, stat, sys
path, image = sys.argv[1:]
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
with os.fdopen(fd, "r", encoding="utf-8") as stream:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
        raise SystemExit("Unsafe dedicated database initialization record")
    record = json.load(stream)
if record.get("state") != "stopped-initialized-candidate" or record.get("mysql_image") != image:
    raise SystemExit("Dedicated database was initialized with a different MySQL image")
PY

install -d -o root -g root -m 0700 "$install_dir"
install -o root -g root -m 0600 "$source_dir/docker-compose.yml" "$install_dir/docker-compose.yml"
install -o root -g root -m 0700 "$source_dir/genealogie.sh" "$install_dir/genealogie.sh"
install -o root -g root -m 0644 "$source_dir/beelink-genealogie.service" "$unit"
install -o root -g 33 -m 0640 "$candidate" "$work/dedicated-wp-config.php"
printf 'GENEALOGIE_APACHE_IMAGE=%s\nGENEALOGIE_MYSQL_IMAGE=%s\n' \
    "$apache_image" "$mysql_image" > "$config"
chmod 0600 "$config"

finished=false
cleanup_failed_install() {
    local status=$?
    trap - EXIT
    if [[ "$finished" == false ]]; then
        echo "Genealogie: installation failed; stopping and disabling the new service." >&2
        if ! systemctl disable --now beelink-genealogie.service; then
            echo "Genealogie: could not stop the service; inspect it immediately." >&2
        fi
        echo "Genealogie: installed files are retained for inspection; the site remains blocked." >&2
    fi
    exit "$status"
}
trap cleanup_failed_install EXIT
systemctl daemon-reload
systemctl enable --now beelink-genealogie.service
docker exec --user www-data beelink-genealogie-apache-1 wp \
    --skip-plugins --skip-themes --skip-packages \
    --path=/var/www/html/genealogie/wordpress eval '
if (DB_NAME !== "wordpress_genealogie" || DB_HOST !== "genealogie-dedicated-mysql"
    || !defined("GENEALOGICAL_TREE_DEVELOP") || GENEALOGICAL_TREE_DEVELOP !== true
    || WP_HOME !== "https://genealogie.mxtracks.info/wordpress"
    || realpath(wp_upload_dir()["basedir"]) !==
       "/var/www/html/genealogie/wordpress/wp-content/uploads") {
    WP_CLI::error("Unexpected dedicated development configuration");
}
global $wpdb;
if (!$wpdb->get_var("SELECT 1")) {
    WP_CLI::error("Dedicated database is unavailable");
}
'
status="$(curl --noproxy '*' -ksS --connect-timeout 5 --max-time 10 \
    --resolve genealogie.mxtracks.info:443:127.0.0.1 -o /dev/null -w '%{http_code}' \
    https://genealogie.mxtracks.info/wordpress/)"
[[ "$status" == 503 ]] || fail "Expected blocked frontend; got HTTP $status."
finished=true
echo "Dedicated WordPress and database started and enabled; the site remains blocked."
echo "No backup schedule, public routing, mirror or existing WordPress was changed."
