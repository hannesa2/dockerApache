#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C LANG=C
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export DOCKER_HOST=unix:///var/run/docker.sock
umask 022

checkout=/home/hannes/git/genealogie-develop
composer=/home/hannes/.local/state/genealogie-rollout/release-builder-20261208-1915/composer.phar
composer_sha=04f8b003da4e3a2459056591fbfebd02b4dc3e5adeb158616b90cf55a65113ec
image=sha256:c25e359ee9db4db5f1d8c8c969789d03c9342fee41e718b69c38ffa0db55cdfd
fail() { echo "Genealogie update: $*" >&2; exit 1; }
[[ $# == 0 && "$(id -un)" == hannes && "$(hostname -s)" == beelink ]] ||
    fail "Run directly on beelink as hannes."
[[ -d "$checkout" && ! -L "$checkout" && "$(realpath "$checkout")" == "$checkout" ]] ||
    fail "Git checkout is missing or unsafe."
[[ "$(git -C "$checkout" rev-parse --show-toplevel)" == "$checkout" &&
   "$(git -C "$checkout" branch --show-current)" == genealogical-develop &&
   "$(git -C "$checkout" remote get-url origin)" == git@github.com:hannesa2/genealogical-tree.git ]] ||
    fail "Unexpected Git checkout, branch or origin."
[[ -z "$(git -C "$checkout" status --porcelain --untracked-files=all --ignore-submodules=none)" ]] ||
    fail "Checkout or submodule has uncommitted changes."
[[ -f "$composer" && ! -L "$composer" &&
   "$(sha256sum "$composer" | cut -d ' ' -f 1)" == "$composer_sha" ]] ||
    fail "Composer PHAR is missing or has changed."
git -C "$checkout" pull --ff-only --no-recurse-submodules origin genealogical-develop
git -C "$checkout" submodule update --init --recursive --checkout
docker run --rm --user "$(id -u):$(id -g)" \
    --env HOME=/tmp --env COMPOSER_HOME=/tmp/composer --env COMPOSER_NO_INTERACTION=1 \
    --mount "type=bind,src=$checkout,dst=/plugin" \
    --mount "type=bind,src=$composer,dst=/composer.phar,readonly" \
    --workdir /plugin --entrypoint php "$image" /composer.phar install \
    --no-dev --no-interaction --no-scripts --no-plugins --prefer-dist --optimize-autoloader
[[ -r "$checkout/vendor/autoload.php" ]] || fail "Composer autoload is missing."
echo "Genealogie plugin updated to $(git -C "$checkout" rev-parse --short HEAD)."
echo "Changes are visible when this checkout is mounted into the development container."
