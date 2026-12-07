#!/usr/bin/env python3
"""Read-only preflight for an initial isolated genealogy mirror on mac2016."""

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess


SPEC = importlib.util.spec_from_file_location(
    "beelink_jobs", Path(__file__).with_name("beelink-jobs.py"))
JOBS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(JOBS)

REMOTE = r"""
test "$(hostname -s)" = mac2016
base=/Users/hannes/server/apache
for path in "$base" "$base/www" "$base/vhosts" "$base/certs"; do
    test -d "$path" && test ! -L "$path"
    test "$(cd "$path" && pwd -P)" = "$path"
done
for path in "$base/www/genealogie" "$base/vhosts/genealogie.conf" \
            "$base/vhosts/genealogie16.mxtracks.info.conf" \
            "$base/certs/genealogie16.mxtracks.info-fullchain.pem" \
            "$base/certs/genealogie16.mxtracks.info-privkey.pem"; do
    if test -e "$path" || test -L "$path"; then
        echo "Genealogy target already exists: $path" >&2
        exit 1
    fi
done
for container in apache-apache-1 apache-db-1; do
    test "$(docker inspect -f '{{.State.Running}}' "$container")" = true
done
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/www/html"}}{{.Source}}{{end}}{{end}}' apache-apache-1)" = "$base/www"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/apache2/certs"}}{{.Source}}{{end}}{{end}}' apache-apache-1)" = "$base/certs"
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/etc/apache2/sites-enabled"}}{{.Source}}{{end}}{{end}}' apache-apache-1)" = "$base/vhosts"
test -x /usr/local/bin/rsync
docker exec apache-apache-1 wp --allow-root --version >/dev/null
count="$(docker exec apache-db-1 sh -c \
  'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot --batch --skip-column-names -e "SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name = '\''wordpress_genealogie'\''"')"
if test "$count" != 0; then
    echo "Genealogy mirror database already exists or could not be checked" >&2
    exit 1
fi
echo "mac2016 initial genealogy mirror targets are absent and required containers are available."
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-initial", action="store_true", required=True)
    parser.parse_args()
    JOBS.guard()
    endpoint = subprocess.check_output(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        text=True).strip()
    if endpoint != "unix:///var/run/docker.sock" or os.environ.get("DOCKER_HOST", endpoint) != endpoint:
        raise RuntimeError("Preflight requires beelink's local Docker socket")
    JOBS.remote(REMOTE)
    print("Read-only initial preflight passed. No mirror was created or synchronized.")


if __name__ == "__main__":
    main()
