#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C

[[ "$(id -u)" == 0 && "$(hostname -s)" == beelink && -t 0 ]] || {
    echo "Run as root interactively on beelink." >&2; exit 1;
}
command -v bpftrace >/dev/null
root="$(cd -- "$(dirname -- "$0")" && pwd -P)"
for file in /usr/local/libexec/beelink-backup-disk-trace.py \
            /etc/systemd/system/beelink-backup-disk-trace.service; do
    [[ ! -e "$file" && ! -L "$file" ]] || {
        echo "Refusing to overwrite existing file: $file" >&2; exit 1;
    }
done
install -o root -g root -m 0755 "$root/beelink-backup-disk-trace.py" /usr/local/libexec/beelink-backup-disk-trace.py
install -o root -g root -m 0644 "$root/beelink-backup-disk-trace.service" /etc/systemd/system/beelink-backup-disk-trace.service
systemd-analyze verify /etc/systemd/system/beelink-backup-disk-trace.service
systemctl daemon-reload
systemctl enable --now beelink-backup-disk-trace.service
sleep 3
systemctl is-active --quiet beelink-backup-disk-trace.service
systemctl status beelink-backup-disk-trace.service --no-pager -n 10
