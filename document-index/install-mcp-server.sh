#!/usr/bin/env bash
set -euo pipefail

export LC_ALL=C
export LANG=C

DATABASE=/daten/beelink-runtime/rootfs/daten/document-index/hannes/documents.sqlite3
VENV=/daten/beelink-runtime/rootfs/daten/document-index/mcp-venv
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
RUNTIME=/daten/beelink-runtime
DOCUMENT_INDEX=/daten/beelink-runtime/rootfs/daten/document-index

if [[ ! -f "$DATABASE" ]]; then
    printf 'ERROR: Index-Datenbank fehlt: %s\n' "$DATABASE" >&2
    printf 'Zuerst document-index/index-documents.py ausführen.\n' >&2
    exit 1
fi

if ! command -v setfacl >/dev/null 2>&1; then
    printf 'ERROR: setfacl fehlt.\n' >&2
    printf 'Einmalig ausführen und danach dieses Script erneut starten:\n' >&2
    printf '  sudo apt install acl\n' >&2
    exit 1
fi

if [[ ! -x "$VENV/bin/python" ]]; then
    if ! python3 -m venv --copies "$VENV"; then
        printf 'ERROR: Python-venv konnte nicht angelegt werden.\n' >&2
        printf 'Einmalig ausführen und danach dieses Script erneut starten:\n' >&2
        printf '  sudo apt install python3-pip python3-venv\n' >&2
        exit 1
    fi
fi

if [[ ! -x "$VENV/bin/pip" ]]; then
    if ! command -v apt-get >/dev/null 2>&1; then
        printf 'ERROR: Das virtuelle Environment enthält kein pip und apt-get fehlt.\n' >&2
        exit 1
    fi
    printf 'ERROR: Python-pip fehlt auf dem System.\n' >&2
    printf 'Einmalig ausführen und danach dieses Script erneut starten:\n' >&2
    printf '  sudo apt install python3-pip python3-venv\n' >&2
    exit 1
fi

if ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
    printf 'ERROR: pip fehlt im virtuellen Environment: %s\n' "$VENV" >&2
    printf 'Virtuelles Environment löschen und Script erneut starten:\n' >&2
    printf '  sudo rm -rf -- %q\n' "$VENV" >&2
    exit 1
fi

"$VENV/bin/python" -m pip install --upgrade 'mcp<2'
chmod 700 "$VENV" "$SCRIPT_DIR/mcp-server.py"
chown -R "$RUN_USER:" "$(dirname -- "$DATABASE")" "$VENV"
setfacl -m "u:${RUN_USER}:--x" "$RUNTIME"
setfacl -m "u:${RUN_USER}:--x" "$RUNTIME/rootfs"
setfacl -m "u:${RUN_USER}:--x" "$RUNTIME/rootfs/daten"
setfacl -m "u:${RUN_USER}:--x" "$DOCUMENT_INDEX"
setfacl -R -m "u:${RUN_USER}:rX" "$DOCUMENT_INDEX"

printf '\nMCP-Server ist vorbereitet.\n'
printf 'Start lokal auf dem Beelink:\n'
printf '  %q %q --database %q\n' \
    "$VENV/bin/python" "$SCRIPT_DIR/mcp-server.py" "$DATABASE"
printf '\nFür Copilot CLI sollte der Server per SSH als stdio-Prozess gestartet werden.\n'
