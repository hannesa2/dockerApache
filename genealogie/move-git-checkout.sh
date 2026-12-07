#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

old=/home/hannes/.local/share/genealogie-develop
new=/home/hannes/git/genealogie-develop
compose=/usr/local/libexec/beelink-genealogie-stack/docker-compose.yml
updater=/home/hannes/.local/bin/genealogie-update
service=beelink-genealogie.service
target=/var/www/html/genealogie/wordpress/wp-content/plugins/genealogical-tree-develop
fail() { echo "Genealogie relocation: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c ]] ||
    fail "Expected data filesystem is not mounted."
exec 7>/run/lock/beelink-genealogie-git-setup.lock
flock -w 300 7 || fail "Another Git setup is running."
[[ -d "$old" && ! -L "$old" && "$(realpath "$old")" == "$old" &&
   "$(stat -c '%u:%a' "$old")" == 1000:755 && -d "$old/.git" &&
   ! -L "$old/.git" && -r "$old/vendor/autoload.php" ]] ||
    fail "Existing Git checkout is missing or unsafe."
[[ -d "${new%/*}" && ! -L "${new%/*}" && "$(realpath "${new%/*}")" == "${new%/*}" &&
   "$(stat -c '%u' "${new%/*}")" == 1000 &&
   "$(stat -c '%d' "$old")" == "$(stat -c '%d' "${new%/*}")" ]] ||
    fail "Destination parent is unsafe or on a different filesystem."
[[ ! -e "$new" && ! -L "$new" ]] || fail "Destination already exists: $new"
[[ -f "$compose" && ! -L "$compose" && "$(stat -c '%u:%a' "$compose")" == 0:600 ]] ||
    fail "Installed Compose configuration is missing or unsafe."
[[ "$(grep -Fc "source: $old" "$compose")" == 1 ]] ||
    fail "Installed Compose configuration does not contain the expected Git mount."
[[ -f "$updater" && ! -L "$updater" && "$(stat -c '%u:%a' "$updater")" == 1000:755 &&
   "$(sha256sum "$updater" | cut -d ' ' -f 1)" == 719dbe830c836034870fe93f7ffcb8cdd0648f2e527946bcb4c8e7d080ce7f54 ]] ||
    fail "Existing update command differs; do not overwrite it."
systemctl is-active --quiet "$service" || fail "Dedicated service is not active."
[[ "$(docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$target\"}}{{.Source}} {{.RW}}{{end}}{{end}}" beelink-genealogie-apache-1)" == "$old false" ]] ||
    fail "Unexpected active plugin mount."

saved="$(mktemp "${compose}.before-move.XXXXXXXX")"
candidate="$(mktemp "${compose}.moving.XXXXXXXX")"
update_candidate="$(mktemp "${updater}.moving.XXXXXXXX")"
cp -p -- "$compose" "$saved"
sed "s|source: $old|source: $new|" "$compose" > "$candidate"
chmod 0600 "$candidate"
sed "s|^checkout=$old$|checkout=$new|" "$updater" > "$update_candidate"
chown 1000:1000 "$update_candidate"
chmod 0755 "$update_candidate"
[[ "$(grep -Fxc "checkout=$new" "$update_candidate")" == 1 ]] ||
    fail "Could not update the existing update command."

finished=false
stopped=false
moved=false
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [[ "$finished" == false && "$stopped" == true ]]; then
        if ! systemctl stop "$service"; then
            echo "Genealogie relocation: could not stop service for rollback." >&2
            status=1
        elif [[ "$moved" == true ]] &&
             { ! mv -nT -- "$new" "$old" || [[ -e "$new" || -L "$new" ]]; }; then
            echo "Genealogie relocation: could not restore checkout; service remains stopped." >&2
            status=1
        elif ! cp -p -- "$saved" "$compose" || ! systemctl start "$service"; then
            echo "Genealogie relocation: could not restore original service." >&2
            status=1
        else
            echo "Genealogie relocation failed; original checkout and service restored." >&2
        fi
    fi
    rm -f -- "$candidate" "$update_candidate"
    if [[ "$finished" == true ]]; then
        rm -f -- "$saved"
    else
        echo "Genealogie relocation: original Compose copy retained at $saved" >&2
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stopped=true
systemctl stop "$service"
mv -nT -- "$old" "$new"
[[ ! -e "$old" && ! -L "$old" ]] || fail "Destination appeared during the move."
moved=true
mv -f -- "$candidate" "$compose"
systemctl start "$service"
[[ "$(docker inspect -f "{{range .Mounts}}{{if eq .Destination \"$target\"}}{{.Source}} {{.RW}}{{end}}{{end}}" beelink-genealogie-apache-1)" == "$new false" ]] ||
    fail "New checkout is not mounted read-only."
docker exec --user www-data beelink-genealogie-apache-1 sh -c \
    'test -r /var/www/html/genealogie/wordpress/wp-content/plugins/genealogical-tree-develop/genealogical-tree.php && test -r /var/www/html/genealogie/wordpress/wp-content/plugins/genealogical-tree-develop/vendor/autoload.php'
docker exec --user www-data beelink-genealogie-apache-1 wp \
    --skip-plugins --skip-themes --skip-packages \
    --path=/var/www/html/genealogie/wordpress eval '
global $wpdb;
if (DB_NAME !== "wordpress_genealogie" || DB_HOST !== "genealogie-dedicated-mysql"
    || $wpdb->get_var("SELECT 1") !== "1") {
    WP_CLI::error("Unexpected dedicated WordPress or database");
}'
[[ "$(curl -q --noproxy '*' -sS --connect-timeout 5 --max-time 10 \
    --resolve genealogie.mxtracks.info:443:127.0.0.1 -o /dev/null -w '%{http_code}' \
    https://genealogie.mxtracks.info/wordpress/)" == 401 ]] ||
    fail "Protected frontend did not return HTTP 401."
mv -f -- "$update_candidate" "$updater"
finished=true
echo "Development checkout moved to $new and mounted read-only."
