#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C HOME=/root
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 077

service=beelink-genealogie.service
runtime=/daten/beelink-runtime
site="$runtime/wordpress/genealogie-isolated/site"
private_work="$runtime/wordpress/genealogie-isolated"
uploads="$site/wordpress/wp-content/uploads"
destination=/datenBackup/genealogie-wordpress-root/dedicated
backup_id=20261212T213014Z-R35L2kdl
archive_dir="$destination/$backup_id"
archive="$archive_dir/genealogie.tar.gz"
archive_uploads=wordpress/genealogie-isolated/site/wordpress/wp-content/uploads
stage=""
rollback=""
missing_after=""
restart=false
rollback_saved=false
lifecycle_locked=false
online_locked=false
backup_locked=false

fail() { echo "Genealogie media restore: $*" >&2; exit 1; }

media_missing_count() {
    docker exec beelink-genealogie-apache-1 wp --allow-root --skip-plugins \
        --skip-themes --skip-packages --path=/var/www/html/genealogie/wordpress eval \
        ' $ids=get_posts(array("post_type"=>"attachment","post_status"=>"any","posts_per_page"=>-1,"fields"=>"ids")); $missing=0; foreach($ids as $id){$file=get_attached_file((int)$id); if(!$file||!is_file($file)){$missing++;}} echo $missing;'
}

cleanup() {
    local status=$?
    local failed_uploads
    local containers_stopped=true
    local start_allowed=true
    local container
    trap - EXIT INT TERM
    if [[ "$lifecycle_locked" == true ]]; then
        flock -u 9 || status=1
        exec 9>&-
        lifecycle_locked=false
    fi
    if [[ "$status" != 0 ]]; then
        if [[ "$rollback_saved" == true ]]; then
            if systemctl is-active --quiet "$service"; then
                systemctl stop "$service" || status=1
            fi
            for container in beelink-genealogie-apache-1 beelink-genealogie-database-1; do
                if [[ "$(docker inspect -f '{{.State.Running}} {{.State.ExitCode}}' "$container" 2>/dev/null)" != "false 0" ]]; then
                    containers_stopped=false
                fi
            done
            if ! systemctl is-active --quiet "$service" && [[ "$containers_stopped" == true ]]; then
                failed_uploads="$private_work/uploads-failed-restore-$(date -u +%Y%m%dT%H%M%SZ)"
                if [[ -d "$uploads" && ! -e "$failed_uploads" && ! -L "$failed_uploads" ]] &&
                    mv -- "$uploads" "$failed_uploads"; then
                    echo "Failed restored uploads retained at $failed_uploads." >&2
                    if mv -- "$rollback" "$uploads"; then
                        rollback_saved=false
                    else
                        echo "Could not restore the previous uploads directory from $rollback." >&2
                        status=1
                    fi
                else
                    echo "Could not safely roll back uploads; previous files remain at $rollback." >&2
                    status=1
                fi
            else
                echo "Service or containers did not stop; previous uploads remain at $rollback." >&2
                start_allowed=false
                status=1
            fi
        fi
        if [[ "$restart" == true && "$start_allowed" == true ]] &&
            ! systemctl is-active --quiet "$service"; then
            systemctl start "$service" || {
                echo "Could not restart $service; inspect it immediately." >&2
                status=1
            }
        fi
    fi
    if [[ "$online_locked" == true ]]; then
        flock -u 8 || status=1
        exec 8>&-
    fi
    if [[ "$backup_locked" == true ]]; then
        flock -u 7 || status=1
        exec 7>&-
    fi
    if [[ -n "$stage" && "$stage" == /daten/.genealogie-uploads-restore-* &&
          -d "$stage" && ! -L "$stage" ]]; then
        rm -rf -- "$stage" || status=1
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

[[ $# == 0 && "$(id -u)" == 0 && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as root with no arguments."
[[ "$(findmnt -rn -M /daten -t ext4 -o UUID)" == c0c42461-ae4c-4edb-a993-bba94a05ed6c &&
   "$(findmnt -rn -M /datenBackup -t ext4 -o UUID)" == fe91ecb5-c1a4-4e6c-9edf-f3c9c75cffe1 ]] ||
    fail "Expected data and backup filesystems are not mounted."
for path in "$runtime" "$private_work" "$site" "$uploads" "$archive_dir"; do
    [[ -d "$path" && ! -L "$path" && "$(realpath "$path")" == "$path" ]] ||
        fail "Missing, symlinked or unexpected directory: $path"
done
[[ "$(stat -c '%u:%a' "$archive_dir")" == 0:700 &&
   "$(stat -c '%u:%a' "$private_work")" == 0:700 &&
   -f "$archive" && ! -L "$archive" &&
   -f "$archive_dir/SHA256SUMS" && ! -L "$archive_dir/SHA256SUMS" ]] ||
    fail "Selected archive is missing or unsafe."

(cd "$archive_dir" && sha256sum -c SHA256SUMS) || fail "Selected archive checksum failed."
tar -tzf "$archive" | grep -F "${archive_uploads}/" >/dev/null ||
    fail "Selected archive does not contain uploads."
missing_before="$(media_missing_count)"
[[ "$missing_before" =~ ^[0-9]+$ && "$missing_before" -gt 0 ]] ||
    fail "Could not confirm missing media files."
missing_after="$missing_before"

restore_size="$(python3 - "$archive" "$archive_uploads" <<'PY'
import sys
import tarfile

root = sys.argv[2]
total = 0
found = False
with tarfile.open(sys.argv[1], "r:gz") as archive:
    for member in archive.getmembers():
        name = member.name.rstrip("/")
        if name != root and not name.startswith(root + "/"):
            continue
        if name.startswith("/") or ".." in name.split("/"):
            raise SystemExit("Unsafe path in archived uploads")
        if not (member.isdir() or member.isfile()):
            raise SystemExit("Unsupported entry in archived uploads")
        found = True
        total += member.size
if not found or total == 0:
    raise SystemExit("Archived uploads are empty")
print(total)
PY
)" || fail "Could not inspect archived uploads."
free_space="$(df -B1 --output=avail /daten | tail -n 1 | tr -d ' ')"
[[ "$restore_size" =~ ^[0-9]+$ && "$free_space" =~ ^[0-9]+$ &&
   "$free_space" -ge $((restore_size + 1024 * 1024 * 1024)) ]] ||
    fail "Insufficient /daten space to stage uploads safely."

stage="$(mktemp -d /daten/.genealogie-uploads-restore-XXXXXXXX)"
tar --extract --gzip --file "$archive" --directory "$stage" --numeric-owner \
    --same-owner --acls --xattrs "$archive_uploads" ||
    fail "Could not extract archived uploads to staging."
staged_uploads="$stage/$archive_uploads"
[[ -d "$staged_uploads" && ! -L "$staged_uploads" ]] ||
    fail "Staged uploads directory is missing or unsafe."

exec 7>/run/lock/beelink-genealogie-backup.lock
flock -w 300 7 || fail "Another genealogy backup or restore is running."
backup_locked=true
if systemctl is-active --quiet "$service"; then
    restart=true
    systemctl stop "$service"
else
    status=$?
    [[ "$status" == 3 ]] || fail "Could not determine whether $service is active."
fi

exec 9>/run/lock/beelink-staging-control.lock
flock -w 300 9 || fail "Another genealogy operation holds the lifecycle lock."
lifecycle_locked=true
exec 8>/run/lock/owncloud-backintime-online.lock
flock -w 300 8 || fail "Another backup operation is running."
online_locked=true

for container in beelink-genealogie-apache-1 beelink-genealogie-database-1; do
    [[ "$(docker inspect -f '{{.State.Running}} {{.State.ExitCode}}' "$container")" == "false 0" ]] ||
        fail "Genealogy container did not stop cleanly: $container"
done

rollback="$private_work/uploads-pre-restore-$(date -u +%Y%m%dT%H%M%SZ)"
[[ ! -e "$rollback" && ! -L "$rollback" ]] || fail "Rollback path already exists: $rollback"
mv -- "$uploads" "$rollback"
rollback_saved=true
mv -- "$staged_uploads" "$uploads"
rm -rf -- "$stage"
stage=""

flock -u 9
exec 9>&-
lifecycle_locked=false
if [[ "$restart" == true ]]; then
    systemctl start "$service"
    [[ "$(docker inspect -f '{{.State.Health.Status}}' beelink-genealogie-database-1)" == healthy ]] ||
        fail "Restored database did not become healthy."
    [[ "$(docker inspect -f '{{.State.Running}}' beelink-genealogie-apache-1)" == true ]] ||
        fail "WordPress container did not start."
    docker exec beelink-genealogie-apache-1 wp --allow-root --skip-plugins \
        --skip-themes --skip-packages --path=/var/www/html/genealogie/wordpress \
        core is-installed
    missing_after="$(media_missing_count)"
    [[ "$missing_after" =~ ^[0-9]+$ && "$missing_after" -lt "$missing_before" ]] ||
        fail "Restored uploads did not reduce missing media files."
fi

echo "Uploads restored from $backup_id."
echo "Missing media files before: $missing_before; after: $missing_after."
echo "Previous uploads retained at $rollback."
