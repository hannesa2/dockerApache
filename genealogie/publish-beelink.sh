#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

work=/daten/beelink-runtime/wordpress/genealogie-isolated
front=/daten/beelink-runtime/frontend/vhosts
config="$front/genealogie.mxtracks.info.conf"
front_marker="$front/.genealogie-ready"
backend_marker="$work/vhosts/.genealogie-ready"
password_file="$front/.genealogie-htpasswd"
backend_password="$work/vhosts/.genealogie-htpasswd"
maintenance="$work/site/wordpress/.maintenance"
saved_maintenance="$work/.maintenance-before-publication"
saved_config="$work/frontend-before-publication.conf"
auth=/daten/beelink-runtime/wordpress/genealogie-auth-private/htpasswd
staged_monitor=/daten/beelink-runtime/wordpress/genealogie-auth-private/monitor.json
monitor_secret=/daten/beelink-runtime/wordpress/genealogie-monitor-credentials.json
monitor=/usr/local/libexec/beelink-jobs/genealogie-auth-probe.py
fail() { echo "Genealogie publication: $*" >&2; exit 1; }

[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c ]] ||
    fail "Expected data filesystem is not mounted."
exec 9>/run/lock/beelink-staging-control.lock
flock -w 300 9 || fail "Another genealogy operation holds the lifecycle lock."
systemctl is-active --quiet beelink-genealogie.service ||
    fail "Dedicated service is not active."
for path in "$front_marker" "$backend_marker" "$password_file" "$saved_maintenance" "$saved_config"; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "Already exists; inspect before retry: $path"
done
for path in "$config" "$work/vhosts/genealogie.conf" "$auth" "$backend_password" "$maintenance" "$monitor"; do
    [[ -f "$path" && ! -L "$path" ]] || fail "Required file missing or unsafe: $path"
done
cmp -s "$auth" "$backend_password" || fail "Backend credentials differ from prepared credentials."
[[ "$(stat -c '%u:%a' "$auth")" == 0:600 &&
   "$(stat -c '%u:%g:%a' "$backend_password")" == 0:33:640 &&
   "$(stat -c '%u:%g:%a' "$maintenance")" == 0:33:640 ]] ||
    fail "Unexpected ownership or permissions."
[[ "$(docker inspect -f '{{.State.Running}}' beelink-genealogie-apache-1)" == true &&
   "$(docker inspect -f '{{.State.Health.Status}}' beelink-genealogie-database-1)" == healthy ]] ||
    fail "Dedicated containers are not healthy."
docker exec --user www-data beelink-genealogie-apache-1 wp \
    --skip-plugins --skip-themes --skip-packages \
    --path=/var/www/html/genealogie/wordpress eval '
global $wpdb;
if (DB_NAME !== "wordpress_genealogie" || DB_HOST !== "genealogie-dedicated-mysql"
    || WP_HOME !== "https://genealogie.mxtracks.info/wordpress"
    || $wpdb->get_var("SELECT 1") !== "1") {
    WP_CLI::error("Unexpected dedicated WordPress or database");
}'
[[ "$(curl -q --noproxy '*' -ksS --connect-timeout 5 --max-time 10 \
    --resolve genealogie.mxtracks.info:443:127.0.0.1 -o /dev/null -w '%{http_code}' \
    https://genealogie.mxtracks.info/wordpress/)" == 503 ]] ||
    fail "Frontend is not blocked."

source_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
python3 - "$monitor" "$staged_monitor" "$monitor_secret" <<'PY'
import importlib.util
from pathlib import Path
import sys
spec = importlib.util.spec_from_file_location("genealogy_auth_probe", sys.argv[1])
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
prepared = probe.credentials(Path(sys.argv[2]))
if Path(sys.argv[3]).exists() or Path(sys.argv[3]).is_symlink():
    if probe.credentials(Path(sys.argv[3])) != prepared:
        raise SystemExit("Existing monitor credentials differ from prepared credentials")
PY
if [[ ! -e "$monitor_secret" && ! -L "$monitor_secret" ]]; then
    install -o root -g root -m 0600 "$staged_monitor" "$monitor_secret"
fi
candidate="$(mktemp "$front/.genealogie-conf.XXXXXXXX")"
finished=false
config_changed=false
password_installed=false
maintenance_moved=false
rollback() {
    local status=$?
    trap - EXIT INT TERM
    if [[ "$finished" == false ]]; then
        rm -f -- "$front_marker" "$backend_marker"
        if [[ "$maintenance_moved" == true ]]; then
            if [[ -e "$maintenance" || -L "$maintenance" ]] ||
               ! mv -- "$saved_maintenance" "$maintenance"; then
                echo "Genealogie publication: could not restore maintenance file; inspect immediately." >&2
                status=1
            fi
        fi
        if [[ "$config_changed" == true ]]; then
            if ! cp -p -- "$saved_config" "$config" ||
               ! docker exec beelink-frontend-frontend-1 apache2ctl configtest ||
               ! docker exec beelink-frontend-frontend-1 apache2ctl graceful; then
                echo "Genealogie publication: frontend rollback failed; inspect immediately." >&2
                status=1
            fi
        fi
        if [[ "$password_installed" == true ]]; then
            rm -f -- "$password_file"
        fi
        echo "Genealogie publication failed; readiness markers removed." >&2
    fi
    rm -f -- "$candidate"
    exit "$status"
}
trap rollback EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
python3 - "$source_dir" "$config" "$work/vhosts/genealogie.conf" "$candidate" <<'PY'
import importlib.util
from pathlib import Path
import sys
source, current, backend, target = map(Path, sys.argv[1:])
spec = importlib.util.spec_from_file_location("protected_vhosts", source / "genealogie-protected-vhosts.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
if current.read_text() != module.VHOST.primary_frontend():
    raise SystemExit("Existing frontend configuration differs; refusing to replace it")
if backend.read_text() != module.primary_backend():
    raise SystemExit("Isolated backend configuration differs; refusing publication")
target.write_text(module.isolated_primary_frontend())
PY
chown root:33 "$candidate"
chmod 0640 "$candidate"
cp -p -- "$config" "$saved_config"
install -o root -g 33 -m 0640 "$auth" "$password_file"
password_installed=true
mv -f -- "$candidate" "$config"
config_changed=true
docker exec beelink-frontend-frontend-1 apache2ctl configtest
docker exec beelink-genealogie-apache-1 apache2ctl configtest
docker exec beelink-frontend-frontend-1 apache2ctl graceful
mv -- "$maintenance" "$saved_maintenance"
maintenance_moved=true
install -o root -g 33 -m 0640 /dev/null "$backend_marker"
install -o root -g 33 -m 0640 /dev/null "$front_marker"
python3 "$monitor" --endpoint primary
finished=true
echo "Protected genealogy site is active; existing WordPress was not changed."
echo "Admin link, scheduled backups and mirror are not configured by this command."
