#!/bin/bash
# Build only the local, declarative Japan extension. No live profile is opened.
set -euo pipefail
umask 077
test "$(id -u)" = 0 && test "$(cat /etc/avenlurio-web/node)" = jp || exit 2
src="$(cd "$(dirname "$0")" && pwd)"
root=/usr/local/lib/avenlurio-web
key=/etc/avenlurio-web/chrome-japan.pem
out=$1
test -d "$out"
test ! -e "$out/japan.crx"
test -x "$root/chrome-stable/chrome"
test ! -L "$key"
stage=$(mktemp -d "$root/.jp-build.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
if [ ! -e "$key" ]; then
    openssl genrsa -out "$stage/signing.pem" 2048
    install -o root -g root -m 0600 "$stage/signing.pem" "$key"
fi
test "$(stat -c %u:%a "$key")" = 0:600
chmod 0711 "$stage"
install -o nobody -g nogroup -m 0700 -d "$stage/build" "$stage/build/extension"
install -o nobody -g nogroup -m 0600 "$key" "$stage/build/local.pem"
python3 "$src/../build_manifest.py" "$src/extension/manifest.json" > "$stage/manifest.json"
install -m 0644 "$stage/manifest.json" "$src/extension/region.json" "$stage/build/extension/"
(
    cd "$stage/build"
    ulimit -c 0
    runuser -u nobody -- env HOME="$PWD" XDG_CONFIG_HOME="$PWD/config" XDG_CACHE_HOME="$PWD/cache" \
        "$root/chrome-stable/chrome" --headless --user-data-dir="$PWD/profile" \
        --pack-extension="$PWD/extension" --pack-extension-key="$PWD/local.pem"
)
test -s "$stage/build/extension.crx"
install -m 0644 "$stage/build/extension.crx" "$out/japan.crx"
openssl pkey -in "$key" -pubout -outform DER | python3 -c '
import hashlib,sys
print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest()[:32].translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop")))' >"$out/extension-id"
python3 - "$stage/build" "$out" "$root" <<'PY'
from pathlib import Path
import sys,json
src,out,root=map(Path,sys.argv[1:])
manifest=json.loads((src/'extension/manifest.json').read_text())
p={'external_crx':str(root/'chrome-integration/japan.crx'),'external_version':manifest['version']}
(out/'registration.json').write_text(json.dumps(p)+'\n')
PY
chmod 0644 "$out/registration.json"
