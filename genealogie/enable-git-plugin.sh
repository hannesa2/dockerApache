#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

source_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
checkout=/home/hannes/git/genealogie-develop
compose=/usr/local/libexec/beelink-genealogie-stack/docker-compose.yml
saved=/usr/local/libexec/beelink-genealogie-stack/docker-compose.before-git.yml
service=beelink-genealogie.service
fail() { echo "Genealogie Git setup: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c ]] ||
    fail "Expected data filesystem is not mounted."
[[ -d "$checkout" && ! -L "$checkout" && "$(realpath "$checkout")" == "$checkout" &&
   "$(stat -c '%u:%a' "$checkout")" == 1000:755 &&
   -r "$checkout/genealogical-tree.php" && -r "$checkout/vendor/autoload.php" ]] ||
    fail "Development checkout is missing or unsafe."
[[ -f "$compose" && ! -L "$compose" && "$(stat -c '%u:%a' "$compose")" == 0:600 &&
   "$(sha256sum "$compose" | cut -d ' ' -f 1)" == 84e1447b254f75c9e2e4c6d0245e6a128959de11c086c7bf50b30150a80a59ce ]] ||
    fail "Installed Compose configuration is unexpected."
[[ ! -e "$saved" && ! -L "$saved" ]] || fail "Saved Compose configuration already exists."
[[ -f "$source_dir/docker-compose.yml" && ! -L "$source_dir/docker-compose.yml" ]] ||
    fail "New Compose configuration is missing."
systemctl is-active --quiet "$service" || fail "Dedicated service is not active."
exec 7>/run/lock/beelink-genealogie-git-setup.lock
flock -w 300 7 || fail "Another Git setup is running."
cp -p -- "$compose" "$saved"
finished=false
stopped=false
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if [[ "$finished" == false && "$stopped" == true ]]; then
        if ! cp -p -- "$saved" "$compose" || ! systemctl start "$service"; then
            echo "Genealogie Git setup: rollback failed; inspect the dedicated service." >&2
            status=1
        fi
        echo "Genealogie Git setup failed; original Compose configuration retained." >&2
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
stopped=true
systemctl stop "$service"
install -o root -g root -m 0600 "$source_dir/docker-compose.yml" "$compose"
systemctl start "$service"
[[ "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/www/html/genealogie/wordpress/wp-content/plugins/genealogical-tree-develop"}}{{.Source}} {{.RW}}{{end}}{{end}}' beelink-genealogie-apache-1)" == "$checkout false" ]] ||
    fail "Development checkout is not mounted read-only."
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
finished=true
echo "Development Git checkout is mounted read-only into the separate WordPress."
