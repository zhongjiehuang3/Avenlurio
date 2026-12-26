#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

case "${1:-}" in
    uk) peer=8.211.120.109; entry=2; browser_high=1000M; browser_max=1100M; browser_cpu=125% ;;
    de) peer=13.42.147.134; entry=1; browser_high=850M; browser_max=950M; browser_cpu=155% ;;
    *) printf 'Usage: bash web/install.sh uk|de deps|viewer|app|chrome|auth|http|https|direct-http|direct-https\n' >&2; exit 2 ;;
esac
node=$1

prefix=/usr/local/lib/avenlurio-web
config=/etc/avenlurio-web
acme=/var/lib/avenlurio-web-acme
direct_host="ave$entry.zhongjiehuang.com"

install_group() {
    getent group "$1" >/dev/null || groupadd --system "$1"
}

install_user() {
    id -u "$1" >/dev/null 2>&1 || useradd --system --gid "$2" --no-create-home \
        --home-dir /nonexistent --shell /usr/sbin/nologin "$1"
}

install_viewer() (
    local stage digest rfb_source
    stage=$(mktemp -d)
    trap 'find "$stage" -depth -delete' EXIT
    curl --proto '=https' -fsS --max-time 60 --retry 2 -o "$stage/esbuild.tgz" \
        https://registry.npmjs.org/@esbuild/linux-x64/-/linux-x64-0.25.12.tgz
    printf '%s  %s\n' 'baa64c4cbaffcd1fde7788c81a7c122e468798f8ce8c9be79ba4d5562b406b4f122d2f59d1533cc08471ee059b241e7f279e18b883089c3aae5b262f40b66483' "$stage/esbuild.tgz" |
        sha512sum --check --status
    tar -xzf "$stage/esbuild.tgz" --no-same-owner -C "$stage" package/bin/esbuild
    cp -a "$prefix/noVNC-1.7.0/." "$stage/noVNC"
    rfb_source="$stage/noVNC/core/rfb.js"
    python3 - "$rfb_source" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
source = path.read_text(encoding="utf-8")
option = "        this._resizeSession = false;"
request = """        const size = this._screenSize();

        // Do we actually change anything?"""
bounded_request = """        const viewport = this._screenSize();
        if (viewport.w <= 0 || viewport.h <= 0) {
            return;
        }
        const width = Math.max(viewport.w, this._minRemoteWidth);
        const height = viewport.h * width / viewport.w;
        const scale = Math.min(1, Math.sqrt(this._maxRemotePixels / (width * height)));
        const size = {
            w: Math.max(1, Math.floor(width * scale)),
            h: Math.max(1, Math.floor(height * scale)),
        };

        // Do we actually change anything?"""
if source.count(option) != 1 or source.count(request) != 1:
    raise SystemExit("Unexpected noVNC resize implementation")
source = source.replace(option, option + "\n        const limit = options.maxRemotePixels;\n"
                        "        this._maxRemotePixels = Number.isFinite(limit) && limit > 0 ? limit : Infinity;\n"
                        "        this._requestOnly = options.requestOnly === true;\n"
                        "        this._videoMode = options.videoMode === true;\n"
                        "        const minWidth = options.minRemoteWidth;\n"
                        "        this._minRemoteWidth = Number.isFinite(minWidth) && minWidth > 0 ? minWidth : 0;")
source = source.replace(request, bounded_request)

def replace_once(before, after):
    global source
    if source.count(before) != 1:
        raise SystemExit(f"Unexpected noVNC implementation at {before}")
    source = source.replace(before, after)

# On a congested link use noVNC's incremental requests. Never skip bytes from
# the RFB stream, since later rectangles can depend on previously sent pixels.
replace_once("        encs.push(encodings.pseudoEncodingContinuousUpdates);",
             "        if (!this._requestOnly) encs.push(encodings.pseudoEncodingContinuousUpdates);")
replace_once("        if (!this._enabledContinuousUpdates) { return; }",
             "        if (this._reading || this._requestOnly || !this._enabledContinuousUpdates) { return; }")
replace_once("if (ret && !this._enabledContinuousUpdates)",
             "if (ret && !this._reading && !this._enabledContinuousUpdates)")
replace_once("first = !this._supportsContinuousUpdates;",
             "first = !this._supportsContinuousUpdates || this._enabledContinuousUpdates;")
replace_once("                if (first) {\n                    this._enabledContinuousUpdates = true;",
             """                if (this._reading) return true;
                if (this._requestOnly) {
                    RFB.messages.fbUpdateRequest(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);
                } else if (first) {
                    this._enabledContinuousUpdates = true;""")

# Coalesce hover positions on slow links. Keep noVNC's drag cadence and its
# immediate flush of the final location on button and wheel events.
move = "            const timeSinceLastMove = Date.now() - this._mouseLastMoveTime;"
replace_once(move, move + """
            const moveDelay = (this._requestOnly || this._videoMode) && !this._mouseButtonMask ? 50 : MOUSE_MOVE_DELAY;""")
replace_once("timeSinceLastMove > MOUSE_MOVE_DELAY", "timeSinceLastMove > moveDelay")
replace_once("}, MOUSE_MOVE_DELAY - timeSinceLastMove);", "}, moveDelay - timeSinceLastMove);")

# While a slow frame is in flight, a click should not have to wait for the
# entire round trip before asking for its result. Exclude move and wheel events.
button = "        this._mouseButtonMask = bmask;\n        this._sendMouse(x, y, this._mouseButtonMask);"
replace_once(button, """        const released = this._mouseButtonMask & ~bmask & 7;
""" + button + """
        if (released) this._requestInputUpdate();""")
key = "            RFB.messages.keyEvent(this._sock, keysym, down ? 1 : 0);\n        }"
replace_once(key, key + "\n        if (down) this._requestInputUpdate();")
disconnect = "    _disconnect() {"
replace_once(disconnect, disconnect + "\n        clearTimeout(this._inputUpdate);")
replace_once("        this._sock.close();", """        this._sock.close();
        this._decoders[encodings.encodingH264].close();
        this._decoders = {};
        this._display.release();""")

# Measure the very same WebSocket used for the keyboard and framebuffer.
# Leave the server's own congestion-control fences and unmatched replies alone.
handler = "    _handleServerFenceMsg() {"
replace_once(handler, """    get videoSupported() { return supportsWebCodecsH264Decode; }

    // Pause at the RFB protocol boundary. Drain in-flight rectangles and
    // keep the exclusive viewer, compression state and framebuffer alive.
    setReading(value) {
        if (this._videoMode || this._rfbConnectionState !== 'connected' ||
            !!this._reading === value) return;
        this._reading = value;
        this.viewOnly = value;
        if (value) {
            clearTimeout(this._inputUpdate);
            this._inputUpdate = undefined;
            if (this._enabledContinuousUpdates) {
                RFB.messages.enableContinuousUpdates(this._sock, false, 0, 0, 0, 0);
            }
        } else {
            if (!this._requestOnly && this._supportsContinuousUpdates) {
                this._enabledContinuousUpdates = true;
                this._updateContinuousUpdates();
            }
            RFB.messages.fbUpdateRequest(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);
        }
    }

    _requestInputUpdate() {
        if (this._reading || !this._requestOnly || this._inputUpdate || performance.now() < this._nextInputUpdate) return;
        this._inputUpdate = setTimeout(() => {
            this._inputUpdate = undefined;
            if (this._rfbConnectionState !== 'connected') return;
            this._nextInputUpdate = performance.now() + 350;
            RFB.messages.fbUpdateRequest(this._sock, true, 0, 0, this._fbWidth, this._fbHeight);
        }, 50);
    }

    probeDisplay() {
        if (this._reading || !this._supportsFence || this._rfbConnectionState !== 'connected' ||
            this._probeSent !== undefined) return;
        this._probeSent = performance.now();
        RFB.messages.clientFence(this._sock, 0x80000001, 'ave-rtt');
    }

    limitDisplay(pixels) {
        if (this._requestOnly || this._rfbConnectionState !== 'connected') return;
        this._requestOnly = true;
        if (this._enabledContinuousUpdates) {
            RFB.messages.enableContinuousUpdates(this._sock, false, 0, 0, 0, 0);
        }
        this._maxRemotePixels = pixels;
        this.qualityLevel = 0;
        this._requestRemoteResize();
    }

""" + handler)
unexpected = '            return this._fail("Unexpected fence response");'
replace_once(unexpected, """            if (payload === 'ave-rtt' && this._probeSent !== undefined) {
                const elapsed = performance.now() - this._probeSent;
                this._probeSent = undefined;
                this.dispatchEvent(new CustomEvent('displaylatency', { detail: elapsed }));
                return true;
            }
""" + unexpected)
flip = "        this._display.flip();"
replace_once(flip, flip + """
        if (this._videoMode) {
            this._display.flush().then(() => {
                if (this._rfbConnectionState === 'connected') {
                    this.dispatchEvent(new CustomEvent('videoframe'));
                }
            });
        }""")
path.write_text(source, encoding="utf-8")

# Most messages are at most 64 KiB. Preserve noVNC's compaction, automatic
# growth and hard limit for large updates and slow client-side decoders.
target = path.parent / "websock.js"
source = target.read_text(encoding="utf-8")
replace_once("this._rQbufferSize = 1024 * 1024 * 4; // Receive queue buffer size (4 MiB)",
             "this._rQbufferSize = 256 * 1024;")
replace_once("(this._rQlen - this._rQi + minFit) * 8;", "(this._rQlen - this._rQi + minFit) * 2;")
replace_once("            this._websocket.onmessage = () => {};",
             """            this._websocket.onmessage = () => {};
            this._rQi = this._rQlen = 0;
            this._rQ = new Uint8Array(0);""")
target.write_text(source, encoding="utf-8")

# Tight, TightPNG, Zlib and ZRLE create ten inflators per connection. Each
# output buffer already grows to the requested decompressed size on demand.
target = path.parent / "inflator.js"
source = target.read_text(encoding="utf-8")
replace_once("this.chunkSize = 1024 * 10 * 10;", "this.chunkSize = 4096;")
target.write_text(source, encoding="utf-8")

# Switching modes creates a new viewer. Release both canvases and queued
# frames immediately, even if the old WebSocket is still closing.
target = path.parent / "display.js"
source = target.read_text(encoding="utf-8")
replace_once("    flush() {", """    release() {
        for (const action of this._renderQ) {
            if (action.type === 'frame') action.frame.frame?.close();
            if (action.type === 'img') action.img.removeEventListener('load', this._resumeRenderQ);
        }
        this._renderQ.length = 0;
        this._target.width = this._backbuffer.width = 0;
    }

    flush() {""")
target.write_text(source, encoding="utf-8")

# Match the actual low-resolution stream in noVNC's real-frame decoder test.
# Prefer software for these small frames so machines without GPU decoding
# can still use video. Never let a failed probe block normal desktop access.
for filename in ("util/browser.js", "decoders/h264.js"):
    target = path.parent / filename
    source = target.read_text(encoding="utf-8")
    replace_once("optimizeForLatency: true,", "optimizeForLatency: true, hardwareAcceleration: 'prefer-software',")
    if filename == "util/browser.js":
        replace_once("""    decoder.configure(config);
    decoder.decode(chunk);
    try {
        await decoder.flush();""", """    const closeProbe = () => {
        if (decoder.state !== 'closed') decoder.close();
    };
    const probeTimeout = setTimeout(closeProbe, 2000);
    try {
        decoder.configure(config);
        decoder.decode(chunk);
        await decoder.flush();""")
        replace_once("        error = e;\n    }", """        error = e;
    } finally {
        clearTimeout(probeTimeout);
        closeProbe();
    }""")
        replace_once("codec: 'avc1.42401f'", "codec: 'avc1.42c01e'")
        replace_once("codedWidth: 1920", "codedWidth: 512")
        replace_once("codedHeight: 1080", "codedHeight: 288")
        replace_once("await _checkWebCodecsH264DecodeSupport();", """await Promise.race([
    _checkWebCodecsH264DecodeSupport().catch(() => false),
    new Promise(resolve => setTimeout(() => resolve(false), 2000))
]);""")
    else:
        replace_once("    _contextId(x, y, width, height) {", """    close() {
        for (const context of Object.values(this._contexts)) {
            const decoder = context._decoder;
            if (decoder && decoder.state !== 'closed') decoder.close();
        }
        this._contexts = {};
    }

    _contextId(x, y, width, height) {""")
    target.write_text(source, encoding="utf-8")
PY
    "$stage/package/bin/esbuild" "$rfb_source" \
        --bundle --minify --format=esm --target=es2022 --legal-comments=eof \
        --outfile="$stage/rfb.js" --log-level=warning
    digest=$(sha256sum "$stage/rfb.js" | cut -c1-20)
    gzip -9 -n -c "$stage/rfb.js" > "$stage/rfb.js.gz"
    install -d -m 0755 "$prefix/static"
    install -m 0644 "$stage/rfb.js" "$prefix/static/rfb.$digest.js"
    install -m 0644 "$stage/rfb.js.gz" "$prefix/static/rfb.$digest.js.gz"
    printf '%s\n' "$digest" > "$stage/viewer-version"
    install -m 0644 "$stage/viewer-version" "$prefix/viewer-version"
)

install_vhost() {
    local phase=$1 temp target backup nginx_unit nginx_config
    if systemctl is-active --quiet nginx.service; then
        nginx_unit=nginx.service
        nginx_config=/etc/nginx/nginx.conf
    else
        nginx_unit=codex-lab-nginx.service
        nginx_config="/var/lib/four-project-entry-node$entry/private/nginx.conf"
    fi
    temp=$(mktemp /etc/portfolio-apex/.ave-install.XXXXXXXX)
    backup=$(mktemp /etc/portfolio-apex/.ave-backup.XXXXXXXX)
    target="/etc/portfolio-apex/avenlurio-$phase.conf"
    if [ -f "$target" ]; then cp -p "$target" "$backup"; fi
    if [ "$phase" = direct-https ]; then
        sed -e "/^    # PEER_RELAY$/r ingress-relay-$node.inc" -e '/^    # PEER_RELAY$/d' "ingress-$phase.conf"
    else
        cat "ingress-$phase.conf"
    fi | sed -e "s/PEER_IPV4/$peer/g" -e "s/DIRECT_HOST/$direct_host/g" > "$temp"
    chmod 0644 "$temp"
    mv "$temp" "$target"
    if nginx -t -c "$nginx_config" && systemctl reload "$nginx_unit"; then
        rm -f "$backup"
        return
    fi
    if [ -s "$backup" ]; then mv "$backup" "$target"; else rm -f "$target" "$backup"; fi
    return 1
}

case "${2:-}" in
    deps)
        env NEEDRESTART_MODE=l DEBIAN_FRONTEND=noninteractive apt-get -y --no-upgrade \
            --no-install-recommends install python3-venv tigervnc-standalone-server \
            xauth openbox fonts-liberation fonts-noto-cjk fonts-noto-color-emoji libgbm1 libgtk-3-0 \
            libatk-bridge2.0-0 libatspi2.0-0 libnss3 libnspr4 libdbus-1-3 libcups2 \
            libasound2 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libxkbcommon0 \
            libdrm2 libatomic1 unzip dbus \
            xclip xdotool pulseaudio pulseaudio-utils ffmpeg gcc libc6-dev
        install -d -m 0755 "$prefix"
        python3 -m venv "$prefix/venv"
        env -u PIP_EXTRA_INDEX_URL -u PIP_TRUSTED_HOST PIP_CONFIG_FILE=/dev/null \
            "$prefix/venv/bin/pip" --disable-pip-version-check install --no-cache-dir \
            --index-url https://pypi.org/simple -r requirements.txt
        curl --proto '=https' -fsS --retry 2 https://codeload.github.com/novnc/noVNC/tar.gz/refs/tags/v1.7.0 |
            tar -xz --no-same-owner -C "$prefix" noVNC-1.7.0/core noVNC-1.7.0/vendor noVNC-1.7.0/LICENSE.txt
        install_viewer
        ;;
    viewer)
        install_viewer
        ;;
    chrome)
        bash install-chrome.sh "${@:3}"
        ;;
    app)
        install_group ave-web
        install_group ave-browser-egress
        install_group ave-ipc1
        install_user ave-web ave-web
        install_user ave-browser1 ave-browser-egress
        install -d -m 0700 -o ave-browser1 -g ave-browser-egress /var/local/avenlurio-browser-1
        install -d -m 0750 -o root -g ave-web "$config"
        printf '%s\n' "$1" > "$config/node"
        install -d -m 0755 "$prefix/static" "$prefix/chrome-policies"
        install -m 0644 app.py motion.py auth.py browser.py browser_options.py chrome_session.py \
            desktop.py history.py uploads.py file_picker.py openbox.xml "$prefix/"
        install -m 0644 policies/ave.json chrome-policies/ave-chrome.json "$prefix/chrome-policies/"
        install -m 0644 static/index.html static/language.js static/ave.css static/ave.js static/stream.js static/audio.js \
            static/reader.js static/microphone.js static/microphone-worklet.js "$prefix/static/"
        install -m 0640 egress.nft "$config/"
        nft -c -f "$config/egress.nft"
        install -m 0644 avenlurio-web.service avenlurio-web-egress.service \
            avenlurio-browser@.service /etc/systemd/system/
        budget=$(mktemp /etc/systemd/system/.avenlurio-browser.XXXXXXXX)
        trap 'rm -f "$budget"' EXIT
        sed -e "s/^CPUQuota=.*/CPUQuota=$browser_cpu/" \
            -e "s/^MemoryHigh=.*/MemoryHigh=$browser_high/" \
            -e "s/^MemoryMax=.*/MemoryMax=$browser_max/" avenlurio-browser.slice > "$budget"
        chmod 0644 "$budget"
        mv "$budget" /etc/systemd/system/avenlurio-browser.slice
        systemctl daemon-reload
        if getent passwd ave-browser2 >/dev/null; then
            systemctl stop avenlurio-browser@2.service
        fi
        ;;
    auth)
        umask 077
        temp=$(mktemp "$config/.auth.XXXXXXXX")
        trap 'rm -f "$temp"' EXIT
        cat > "$temp"
        python3 - "$temp" <<'PY'
import json
import re
import sys
from pathlib import Path

auth = json.loads(Path(sys.argv[1]).read_text())
sizes = {"salt": 32, "digest": 64, "session_key": 64, "peer_token": 64}
if not isinstance(auth, dict) or set(auth) != set(sizes):
    raise SystemExit("Invalid auth configuration")
for field, size in sizes.items():
    value = auth[field]
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{" + str(size) + "}", value):
        raise SystemExit("Invalid auth configuration")
PY
        chgrp ave-web "$temp"
        chmod 0640 "$temp"
        mv "$temp" "$config/auth.json"
        ;;
    http|direct-http)
        install -d -m 0755 "$acme/.well-known/acme-challenge"
        install_vhost "$2"
        ;;
    https|direct-https)
        install_vhost "$2"
        install -m 0755 certbot-deploy /etc/letsencrypt/renewal-hooks/deploy/avenlurio-web-reload
        ;;
    *) printf 'Usage: bash web/install.sh uk|de deps|viewer|app|chrome|auth|http|https|direct-http|direct-https\n' >&2; exit 2 ;;
esac
