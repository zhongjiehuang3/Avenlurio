#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

prefix=/usr/local/lib/avenlurio-web
config=/etc/avenlurio-web
integration_only=false
native_host=
if [ "${1:-}" = --integration-only ]; then
    integration_only=true
    shift
fi
if [ "${1:-}" = --native-host ] && [ "$#" -eq 2 ]; then
    native_host=$2
    shift 2
fi
if [ "$#" -ne 0 ]; then
    printf 'Usage: bash install-chrome.sh [--integration-only] [--native-host FILE]\n' >&2
    exit 2
fi
install -d -m 0755 "$prefix"
stage=$(mktemp -d "$prefix/.chrome-install.XXXXXXXX")
trap 'find "$stage" -depth -delete' EXIT
chmod 0711 "$stage"
if [ -n "$native_host" ]; then
    install -m 0755 "$native_host" "$stage/native-host"
else
    "${CC:-cc}" -std=c11 -Os -Wall -Wextra -Wpedantic -D_FORTIFY_SOURCE=2 \
        -fstack-protector-strong -pthread chrome_host.c -o "$stage/native-host"
fi
chrome="$prefix/chrome-stable"
if ! "$integration_only"; then
    install -d -m 0700 "$stage/gnupg"
    mkdir "$stage/lists" "$stage/archives"
    install -d -o _apt -m 0755 "$stage/download"
    curl --proto '=https' -fsS --max-time 25 --retry 2 \
        https://dl.google.com/linux/linux_signing_key.pub -o "$stage/google.asc"
    gpg --batch --homedir "$stage/gnupg" --import "$stage/google.asc"
    gpg --batch --homedir "$stage/gnupg" --export EB4C1BFD4F042F6DDDCCEC917721F63BD38B4796 > "$stage/google.gpg"
    test -s "$stage/google.gpg"
    printf 'deb [arch=amd64 signed-by=%s/google.gpg] https://dl.google.com/linux/chrome/deb/ stable main\n' \
        "$stage" > "$stage/google.list"
    options=(-o "Dir::Etc::sourcelist=$stage/google.list" -o Dir::Etc::sourceparts=- \
             -o "Dir::State::lists=$stage/lists" -o "Dir::Cache::archives=$stage/archives" \
             -o "Dir::Cache::pkgcache=$stage/pkgcache.bin" -o "Dir::Cache::srcpkgcache=$stage/srcpkgcache.bin")
    apt-get "${options[@]}" update
    (cd "$stage/download" && apt-get "${options[@]}" download google-chrome-stable)
    package=$(find "$stage/download" -maxdepth 1 -name 'google-chrome-stable_*_amd64.deb' -print -quit)
    test "$(dpkg-deb -f "$package" Package)" = google-chrome-stable
    install -d -m 0755 "$stage/pkg"
    dpkg-deb -x "$package" "$stage/pkg"
    chrome="$stage/pkg/opt/google/chrome"
    chmod 0755 "$stage/pkg" "$stage/pkg/opt" "$stage/pkg/opt/google" "$chrome"
    # The browser worker uses Linux namespaces and never runs setuid helpers.
    chmod 0755 "$chrome/chrome-sandbox"
fi
test -x "$chrome/chrome"
libraries=$(ldd "$chrome/chrome")
if [[ "$libraries" == *"not found"* ]]; then
    printf '%s\n' "$libraries" | awk '/not found/'
    exit 1
fi
install -d -m 0755 "$prefix/chrome-integration" "$prefix/chrome-external" "$prefix/chrome-native" "$prefix/chrome-policies"

# Keep the session connector’s permissions unchanged for existing profiles.
pack_extension() {
    local key="$config/chrome-$1.pem"
    if [ ! -s "$key" ]; then
        (umask 077 && openssl genrsa -out "$stage/key.pem" 2048)
        install -m 0600 "$stage/key.pem" "$key"
    fi
    local pack="$stage/$1-pack"
    install -d -o ave-browser1 -g ave-browser-egress -m 0700 "$pack" "$pack/extension" "$pack/config" "$pack/cache"
    install -o ave-browser1 -g ave-browser-egress -m 0600 "$key" "$pack/key.pem"
    python3 build_manifest.py "chrome-$1/manifest.json" > "$stage/manifest.json"
    install -m 0644 "$stage/manifest.json" "chrome-$1/background.js" "$pack/extension/"
    (cd "$pack" && ulimit -c 0 && runuser -u ave-browser1 -- env \
        XDG_CONFIG_HOME="$pack/config" XDG_CACHE_HOME="$pack/cache" \
        "$chrome/chrome" --headless --user-data-dir="$pack/profile" \
        --pack-extension="$pack/extension" --pack-extension-key="$pack/key.pem")
    test -s "$pack/extension.crx"
    openssl pkey -in "$key" -pubout -outform DER | python3 -c '
import hashlib, sys
print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:32].translate(
        str.maketrans("0123456789abcdef", "abcdefghijklmnop")))
' > "$stage/extension-id"
    python3 - "$prefix" "$stage" "$1" "$2" <<'PY'
import json
import sys
from pathlib import Path

prefix, stage = map(Path, sys.argv[1:3])
name, host = sys.argv[3:]
extension = (stage / "extension-id").read_text().strip()
manifest = json.loads((stage / f"{name}-pack/extension/manifest.json").read_text())
(stage / "external.json").write_text(json.dumps({
    "external_crx": str(prefix / f"chrome-integration/{name}.crx"),
    "external_version": manifest["version"],
}))
(stage / f"{host}.json").write_text(json.dumps({
    "name": host,
    "description": "Avenlurio session connector",
    "path": str(prefix / "chrome-integration/native-host"),
    "type": "stdio",
    "allowed_origins": [f"chrome-extension://{extension}/"],
}))
PY
    install -m 0644 "$pack/extension.crx" "$prefix/chrome-integration/$1.crx"
    install -m 0644 "$stage/external.json" "$prefix/chrome-external/$(cat "$stage/extension-id").json"
    install -m 0644 "$stage/$2.json" "$prefix/chrome-native/"
}

pack_extension extension com.avenlurio.browser
pack_extension reader com.avenlurio.reader
install -m 0644 policies/ave.json chrome-policies/ave-chrome.json "$prefix/chrome-policies/"
chmod 0755 "$stage/native-host"
mv "$stage/native-host" "$prefix/chrome-integration/native-host"
if ! "$integration_only"; then
    if [ -d "$prefix/chrome-stable" ]; then mv "$prefix/chrome-stable" "$stage/previous-chrome"; fi
    mv "$chrome" "$prefix/chrome-stable"
    dpkg-deb -f "$package" Version
fi
