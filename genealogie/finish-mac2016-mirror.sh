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
for path in "$frontend" "$password_file" "$certificate" "$private_key"; do
    [[ ! -e "$path" && ! -L "$path" ]] || fail "Target already exists: $path"
done
for path in "$root/compose.yml" "$root/database.env" "$root/database.sql.gz" \
            "$root/site/wordpress/wp-config.php" "$root/probe.curl"; do
    [[ -f "$path" && ! -L "$path" ]] || fail "Missing or unsafe staged file: $path"
done
[[ -d "$root" && ! -L "$root" && "$(cd "$root" && pwd -P)" == "$root" ]] ||
    fail "Unsafe staged directory."
cmp "$root/compose.yml" "$source_dir/mac2016-compose.yml" ||
    fail "The staged compose file differs from the current installer."
gzip -t "$root/database.sql.gz"
dc=(docker compose --project-directory "$root" -f "$root/compose.yml")
"${dc[@]}" up -d --wait database
table_count="$("${dc[@]}" exec -T database sh -c \
    'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -h127.0.0.1 -uroot -N -B -e "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = '\''wordpress_genealogie'\''"')"
[[ "$table_count" == 0 ]] || fail "The mirror database is not empty; inspect before importing."
gzip -dc "$root/database.sql.gz" |
    "${dc[@]}" exec -T database sh -c 'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql -h127.0.0.1 -uroot wordpress_genealogie'
"${dc[@]}" up -d --wait wordpress
wp=("${dc[@]}" exec -T --user www-data wordpress wp --path=/var/www/html/wordpress --skip-plugins --skip-themes --skip-packages)
"${wp[@]}" core is-installed
for scheme in http https; do
    "${wp[@]}" search-replace "$scheme://genealogie.mxtracks.info/" \
        "https://genealogie16.mxtracks.info:8443/" --all-tables-with-prefix
done
"${wp[@]}" core is-installed

ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=3 beelink \
    'docker exec beelink-frontend-frontend-1 cat /etc/apache2/sites-enabled/.genealogie-htpasswd' \
    > "$password_file"
[[ -s "$password_file" ]] || fail "Primary authentication file is empty."
python3 - "$root/probe.curl" <<'PY' |
import re
import sys
text = open(sys.argv[1], encoding="utf-8").read()
match = re.fullmatch(r'user = "genealogie-mirror-probe:([a-f0-9]{64})"\n', text)
if not match:
    raise SystemExit("Invalid mirror probe credentials")
print(match.group(1))
PY
    docker exec -i apache-apache-1 htpasswd -niB genealogie-mirror-probe >> "$password_file"
chmod 644 "$password_file"
openssl req -x509 -newkey rsa:2048 -nodes -days 90 \
    -keyout "$private_key" -out "$certificate" \
    -subj '/CN=genealogie16.mxtracks.info' \
    -addext 'subjectAltName=DNS:genealogie16.mxtracks.info' >/dev/null 2>&1
chmod 600 "$private_key"
chmod 644 "$certificate"
cp "$source_dir/mac2016-frontend.conf" "$frontend"
chmod 644 "$frontend"
if ! docker exec apache-apache-1 apache2ctl -t; then
    mv "$frontend" "$root/frontend-rejected.conf"
    fail "Genealogy frontend configuration is invalid and was not loaded."
fi
docker exec apache-apache-1 apache2ctl -k graceful
code="$(curl -ksS --noproxy '*' --resolve genealogie16.mxtracks.info:8443:127.0.0.1 \
    -o /dev/null -w '%{http_code}' https://genealogie16.mxtracks.info:8443/wordpress/)"
[[ "$code" == 401 ]] || fail "Unauthenticated mirror returned HTTP $code instead of 401."
code="$(curl -ksS --noproxy '*' --config "$root/probe.curl" \
    --resolve genealogie16.mxtracks.info:8443:127.0.0.1 \
    -o /dev/null -w '%{http_code}' https://genealogie16.mxtracks.info:8443/wordpress/)"
[[ "$code" == 200 || "$code" == 301 || "$code" == 302 ]] ||
    fail "Authenticated mirror returned HTTP $code."
echo "Genealogie standby is running at https://genealogie16.mxtracks.info:8443/wordpress/"
echo "The TLS certificate is self-signed; source files and database were copied online at different times."
echo "No recurring sync or automatic retention has been enabled."
