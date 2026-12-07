#!/usr/bin/env bash
set -euo pipefail

directory="$(cd -- "$(dirname -- "$0")" && pwd -P)"
bash "$directory/enable-git-plugin.sh"
bash "$directory/publish-beelink.sh"
echo "Preview is available at https://genealogie.mxtracks.info/wordpress/"
echo "For subsequent development updates, run genealogie-update as hannes on beelink."
