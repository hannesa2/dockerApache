#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
export GENEALOGIE_DATABASE_DIR=/daten/beelink-runtime/genealogie-database
export GENEALOGIE_WORK_DIR=/daten/beelink-runtime/wordpress/genealogie-isolated
umask 077

config=/etc/beelink-genealogie.env
compose=/usr/local/libexec/beelink-genealogie-stack/docker-compose.yml
network=beelink_genealogie_dedicated_private
frontend=beelink-frontend-frontend-1

fail() { echo "Genealogie: $*" >&2; exit 1; }
[[ $# == 1 && ( "$1" == start || "$1" == stop ) && "$(id -u)" == 0 ]] ||
    fail "Run as root with start or stop."
[[ -f "$config" && ! -L "$config" && "$(stat -c '%u:%a' "$config")" == 0:600 ]] ||
    fail "Missing or unsafe $config."
[[ -f "$compose" && ! -L "$compose" && "$(stat -c '%u:%a' "$compose")" == 0:600 ]] ||
    fail "Missing or unsafe $compose."

dc=(docker compose --env-file "$config" -f "$compose")
exec 9>/run/lock/beelink-staging-control.lock
flock -w 300 9 || fail "Another genealogy operation holds the lifecycle lock."

if [[ "$1" == start ]]; then
    [[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c ]] ||
        fail "The encrypted /daten filesystem is not mounted."
    for path in "$GENEALOGIE_DATABASE_DIR" "$GENEALOGIE_WORK_DIR"; do
        [[ -d "$path" && ! -L "$path" && "$(realpath "$path")" == "$path" &&
           "$(stat -c '%u:%a' "$path")" == 0:700 ]] ||
            fail "The dedicated directory is missing or unsafe: $path"
    done
    [[ -f "$GENEALOGIE_WORK_DIR/dedicated-wp-config.php" &&
       ! -L "$GENEALOGIE_WORK_DIR/dedicated-wp-config.php" &&
       "$(stat -c '%u:%g:%a' "$GENEALOGIE_WORK_DIR/dedicated-wp-config.php")" == 0:33:640 ]] ||
        fail "The dedicated WordPress configuration is missing or unsafe."
    systemctl is-active --quiet beelink-production.service ||
        fail "The production frontend is not ready."
    [[ "$(docker inspect -f '{{.State.Running}}' "$frontend")" == true ]] ||
        fail "The production frontend is not running."
    if docker network inspect "$network" >/dev/null 2>&1; then
        [[ "$(docker network inspect -f '{{.Internal}} {{index .Labels "com.docker.compose.project"}}' "$network")" == \
            "true beelink-genealogie" ]] ||
            fail "The dedicated network already exists but is not the expected Compose network."
    fi
    started=false
    cleanup_failed_start() {
        local status=$?
        trap - EXIT
        if [[ "$started" == false ]]; then
            echo "Genealogie: startup failed; stopping the dedicated containers." >&2
            if ! "${dc[@]}" stop --timeout 60 apache; then
                echo "Genealogie: could not stop the dedicated Apache container." >&2
            fi
            if ! "${dc[@]}" stop --timeout 60 database; then
                echo "Genealogie: could not stop the dedicated database container." >&2
            fi
        fi
        exit "$status"
    }
    trap cleanup_failed_start EXIT
    "${dc[@]}" up -d --wait --wait-timeout 180
    [[ "$(docker network inspect -f '{{.Internal}} {{index .Labels "com.docker.compose.project"}}' "$network")" == \
        "true beelink-genealogie" ]] || fail "The dedicated network is not internal."
    docker network inspect "$network" --format '{{json .Containers}}' | python3 -c '
import json, sys
members = json.load(sys.stdin)
allowed = {"beelink-frontend-frontend-1", "beelink-genealogie-apache-1",
           "beelink-genealogie-database-1"}
if not isinstance(members, dict) or any(
        not isinstance(value, dict) or value.get("Name") not in allowed
        for value in members.values()):
    raise SystemExit("Unexpected container on the dedicated genealogy network")
'
    frontend_id="$(docker inspect -f '{{.Id}}' "$frontend")"
    [[ "$frontend_id" =~ ^[a-f0-9]{64}$ ]] || fail "Unexpected frontend container ID."
    attached="$(docker inspect -f "{{if index .NetworkSettings.Networks \"$network\"}}yes{{else}}no{{end}}" "$frontend_id")"
    if [[ "$attached" == no ]]; then
        docker network connect "$network" "$frontend_id"
    elif [[ "$attached" != yes ]]; then
        fail "Unexpected frontend network state."
    fi
    [[ "$(docker inspect -f "{{if index .NetworkSettings.Networks \"$network\"}}yes{{else}}no{{end}}" "$frontend_id")" == yes ]] ||
        fail "Could not attach the frontend to the dedicated network."
    started=true
    echo "Dedicated genealogy containers started. Publication is controlled separately."
else
    "${dc[@]}" stop --timeout 60 apache
    "${dc[@]}" stop --timeout 60 database
    echo "Dedicated genealogy containers stopped."
fi
