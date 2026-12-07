#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/Users/hannes
export PATH=/Applications/OrbStack.app/Contents/MacOS/xbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
umask 077

fail() { echo "Genealogie mirror: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -un)" == hannes && "$(hostname -s)" == mac2016 ]] ||
    fail "Run directly as hannes on mac2016."
source_dir="$(cd "$(dirname "$0")" && pwd -P)"
root="$HOME/server/genealogie-mirror"
vhosts="$HOME/server/apache/vhosts"
certs="$HOME/server/apache/certs"
frontend="$vhosts/genealogie16.mxtracks.info.conf"
password_file="$vhosts/.genealogie-htpasswd"
certificate="$certs/genealogie16.mxtracks.info-fullchain.pem"
private_key="$certs/genealogie16.mxtracks.info-privkey.pem"
for path in "$root" "$frontend" "$password_file" "$certificate" "$private_key"; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "Target already exists: $path"
done
for path in "$HOME/server" "$vhosts" "$certs"; do
    [[ -d "$path" && ! -L "$path" && "$(cd "$path" && pwd -P)" == "$path" ]] ||
        fail "Unsafe target directory: $path"
done
for path in mac2016-compose.yml mac2016-backend.conf mac2016-frontend.conf finish-mac2016-mirror.sh; do
    [[ -f "$source_dir/$path" && ! -L "$source_dir/$path" ]] ||
        fail "Missing deployment file: $path"
done
docker info >/dev/null
[[ "$(docker inspect -f '{{.State.Running}}' apache-apache-1)" == true ]] ||
    fail "The existing Apache frontend is not running."
[[ "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/apache2/sites-enabled"}}{{.Source}}{{end}}{{end}}' apache-apache-1)" == "$vhosts" &&
   "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/apache2/certs"}}{{.Source}}{{end}}{{end}}' apache-apache-1)" == "$certs" ]] ||
    fail "Unexpected Apache frontend mounts."
docker image inspect apache-apache:latest mysql:8.4 >/dev/null
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
ssh "${ssh_opts[@]}" beelink \
    'test "$(hostname -s)" = beelink && test "$(docker inspect -f "{{.State.Running}}" beelink-genealogie-apache-1)" = true && test "$(docker inspect -f "{{.State.Running}}" beelink-genealogie-database-1)" = true'
prefix="$(ssh "${ssh_opts[@]}" beelink \
    'docker exec --user www-data beelink-genealogie-apache-1 wp --path=/var/www/html/genealogie/wordpress --skip-plugins --skip-themes --skip-packages db prefix')"
[[ "$prefix" == wp_ ]] || fail "Unexpected production WordPress table prefix."
schema_check="$(ssh "${ssh_opts[@]}" beelink \
    'docker exec -i beelink-genealogie-database-1 sh -c '\''export MYSQL_PWD="$(cat /run/secrets/mysql-root-password)"; exec mysql -uroot --batch --skip-column-names'\''' <<'SQL'
SELECT (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='wordpress_genealogie' AND table_type='BASE TABLE'),
       (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='wordpress_genealogie' AND table_type='BASE TABLE' AND (engine IS NULL OR engine <> 'InnoDB')),
       (SELECT COUNT(*) FROM information_schema.views WHERE table_schema='wordpress_genealogie'),
       (SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema='wordpress_genealogie'),
       (SELECT COUNT(*) FROM information_schema.routines WHERE routine_schema='wordpress_genealogie'),
       (SELECT COUNT(*) FROM information_schema.events WHERE event_schema='wordpress_genealogie'),
       (SELECT COUNT(*) FROM information_schema.key_column_usage WHERE table_schema='wordpress_genealogie' AND referenced_table_schema IS NOT NULL AND referenced_table_schema <> 'wordpress_genealogie');
SQL
)"
[[ "$schema_check" =~ ^[1-9][0-9]*[[:space:]]+0[[:space:]]+0[[:space:]]+0[[:space:]]+0[[:space:]]+0[[:space:]]+0$ ]] ||
    fail "Dedicated database is empty or contains unsupported non-InnoDB tables or objects."

mkdir -m 700 "$root" "$root/site" "$root/mysql"
cp "$source_dir/mac2016-compose.yml" "$root/compose.yml"
cp "$source_dir/mac2016-backend.conf" "$root/backend.conf"
dc=(docker compose --project-directory "$root" -f "$root/compose.yml")
root_password="$(openssl rand -hex 32)"
app_password="$(openssl rand -hex 32)"
probe_password="$(openssl rand -hex 32)"
printf 'MYSQL_ROOT_PASSWORD=%s\nMYSQL_DATABASE=wordpress_genealogie\nMYSQL_USER=genealogy_app\nMYSQL_PASSWORD=%s\n' \
    "$root_password" "$app_password" > "$root/database.env"
printf 'user = "genealogie-mirror-probe:%s"\n' "$probe_password" > "$root/probe.curl"

echo "Copying the live WordPress files and mounted development plugin..."
ssh "${ssh_opts[@]}" beelink \
    "docker exec beelink-genealogie-apache-1 tar -C /var/www/html/genealogie --exclude=./wordpress/wp-config.php --exclude=./wordpress/.maintenance --exclude=./wordpress/wp-content/plugins/genealogical-tree-develop/.git -cf - ." |
    tar -xf - -C "$root/site"
[[ -f "$root/site/wordpress/wp-settings.php" &&
   -f "$root/site/wordpress/wp-content/plugins/genealogical-tree-develop/vendor/autoload.php" &&
   -d "$root/site/wordpress/wp-content/uploads" ]] || fail "The copied WordPress site is incomplete."
[[ ! -e "$root/site/wordpress/wp-config.php" && ! -L "$root/site/wordpress/wp-config.php" ]] ||
    fail "Unexpected WordPress configuration in source copy."
chmod 755 "$root/site"
echo "Capturing the dedicated MySQL database..."
ssh "${ssh_opts[@]}" beelink \
    'docker exec beelink-genealogie-database-1 sh -c '\''export MYSQL_PWD="$(cat /run/secrets/mysql-root-password)"; exec mysqldump -uroot --single-transaction --quick --no-tablespaces --skip-triggers --skip-add-locks --set-gtid-purged=OFF --hex-blob wordpress_genealogie'\''' |
    gzip > "$root/database.sql.gz"
[[ -s "$root/database.sql.gz" ]] && gzip -t "$root/database.sql.gz" ||
    fail "The database dump is empty or invalid."

python3 - "$root/site/wordpress/wp-config.php" "$root/database.env" <<'PY'
import secrets
import sys

path, env_path = sys.argv[1:]
with open(env_path, encoding="utf-8") as file:
    env = dict(line.rstrip("\n").split("=", 1) for line in file)
password = env["MYSQL_PASSWORD"]
values = {
    "DB_NAME": "wordpress_genealogie", "DB_USER": "genealogy_app",
    "DB_PASSWORD": password, "DB_HOST": "database", "DB_CHARSET": "utf8mb4",
    "DB_COLLATE": "", "WP_HOME": "https://genealogie16.mxtracks.info:8443/wordpress",
    "WP_SITEURL": "https://genealogie16.mxtracks.info:8443/wordpress",
    "WP_ENVIRONMENT_TYPE": "staging",
}
for key in ("AUTH_KEY", "SECURE_AUTH_KEY", "LOGGED_IN_KEY", "NONCE_KEY",
            "AUTH_SALT", "SECURE_AUTH_SALT", "LOGGED_IN_SALT", "NONCE_SALT"):
    values[key] = secrets.token_hex(32)
with open(path, "x", encoding="utf-8") as file:
    file.write("<?php\n")
    for key, value in values.items():
        file.write(f"define('{key}', '{value}');\n")
    file.write("""define('GENEALOGICAL_TREE_DEVELOP', true);
define('DISABLE_WP_CRON', true);
define('AUTOMATIC_UPDATER_DISABLED', true);
define('DISALLOW_FILE_MODS', true);
define('WP_HTTP_BLOCK_EXTERNAL', true);
$_SERVER['HTTPS'] = 'on';
if (defined('DOING_CRON') && DOING_CRON) {
    http_response_code(503);
    exit(1);
}
$table_prefix = 'wp_';
if (!defined('ABSPATH')) { define('ABSPATH', __DIR__ . '/'); }
require_once ABSPATH . 'wp-settings.php';
""")
PY
chmod 644 "$root/site/wordpress/wp-config.php"
bash "$source_dir/finish-mac2016-mirror.sh"
