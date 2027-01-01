# Avenlurio

[English](README.md) · [简体中文](README.zh-CN.md)

Avenlurio (Ave) lets you control a remote Chrome workspace from a browser. Each server keeps an independent workspace that you can resume from another device.

Open [Ave](https://avenlurio.zhongjiehuang.com/) in Chrome. The sign-in form starts in English (UK). Choose **简体中文** to use Chinese for the controls and the remote browser. The tab remembers the choice for the session. Switching the interface leaves the active Chrome profile and its contents intact.

For development, start with the [local checks](#local-checks). The [installation guide](#installation-and-maintenance) covers the Linux services needed for a full remote desktop.

## Using a workspace

Enter the shared password and select a server or leave **Automatic** selected. Enter a URL or search term and choose **Go**, or choose a site from **Quick links**. The site runs in Chrome on the selected server. Click, scroll and type in the remote display.

### Connecting and switching servers

- Servers 1, 2 and 4 each have one shared workspace. Only one device can control a workspace at a time. A workspace marked **Available** may still contain tabs and signed-in accounts.
- **Reconnect** retries the current session after an interruption. Closing the page releases control. The same browser can resume the session while its cookie remains valid.
- To continue on another device, disconnect the first device and sign in on the same server. If the workspace is in use, wait for the other device to disconnect.
- To switch, open the server menu and choose a server or **Automatic**. The page reloads. Each server keeps its own tabs and accounts.
- The server menu shows display round-trip time, including network and queuing delays. The website may need additional time to respond. On Servers 1 and 2, a slow connection activates low-bandwidth mode until the next connection.

### Browsing and audio

- A new workspace starts with an empty tab. **Restore window** shows the number of open tabs and brings back a minimised window. Opening a URL also restores it.
- In a loaded article, choose **Read** (under **Tools** on phones). Reading pauses display updates and audio and turns off the microphone. The workspace stays connected. Adjust the text size or switch to dark paper. **Back** or `Esc` restores the remote page at its original position. Enable the microphone again if needed.
- Reading mode uses a snapshot of visible text. It omits media, links as actions, form controls and embedded frames. Very long pages show a partial article notice. Return to the browser for the rest, for interactive sites or to refresh a changing article.
- **Video mode** sends a lower-resolution H.264 stream on compatible browsers. Exit video before selecting **Read**. If decoding stalls, Ave returns to standard browsing.
- Focus a remote field, then use **Type text** with the keyboard and input methods on your device.
- Interacting with a page starts remote audio. Control sound from the toolbar. If YouTube requests verification, sign in on the YouTube page. On phones, the entire window fits the screen and the tools menu groups typing, sound and data management.
- Grant microphone access in your local browser and, when asked, on the remote site. A temporary loss of the display connection pauses the microphone. It can resume on reconnection. Switching servers or signing out turns it off.
- For speakerphone calls, Ave asks the local browser to cancel speaker echo. Support depends on the device and browser. During playback, open the server selector to check how much audio is ready to play and how often playback has stalled on this connection. The buffer value only measures sound already queued in the browser.
- With the microphone on, the same panel shows the time from sending an audio packet to receiving Ave’s acknowledgement, the local send queue and the duration discarded locally since connecting. The round trip excludes transcription and reply generation. You can speak while audio plays. The remote site decides when to interrupt a reply.

### Files and workspace data

- In **Files & data**, choose or drop files into **Server storage**. Each host has a separate 2 GB (2,147,483,648 byte) allowance. A single file can use all remaining space. Files can have any extension or none. Use the remote website’s upload button, select saved files or add new ones and choose **Attach**. The site may apply its own limits.
- Files stay in `/var/local/avenlurio-browser-1/Uploads/` through disconnection, sign-out, a restart, a server switch or clearing the browser workspace. Ave removes incomplete transfers. Anyone signed in and controlling that server can access its saved files. Use **Delete** or **Delete all** to free space. Copies sent to a website remain with that site.
- **Files & data** lets you view, reopen or delete history entries and save or delete downloads. Each workspace holds up to four downloads of 32 MiB each. The next person on that server can see retained history and downloads.

| Action | Effect on the selected server |
| --- | --- |
| **Clear downloads** | Removes the workspace’s saved downloads. |
| **Clear history** | Removes entries from Ave’s browsing history. |
| **Sign out** | Ends this device’s session and leaves the workspace intact. |
| **Clear browser workspace** | After confirmation, Ave deletes history, downloads, tabs, website sessions and caches, then signs you out. Files in **Server storage** remain. |

## How it works

**Reading mode** uses a separate, signed Chrome extension. Its HTTP and HTTPS access allows a single isolated script to run in the active top-level document on demand. The session connector retains its original permissions. The gateway requires the requesting origin, signed session, selected node and controlling viewer. The browser worker rechecks the viewer before releasing a result. A snapshot contains the hostname, title, text blocks and a truncation flag. It is rendered as text and never stored by Ave. The budget is 480 blocks or about 48 KB before compression. The remote tab still runs, so changes on the site may continue to use server memory and network bandwidth.

For upgrades, rebuild the viewer, install the updated app and run the Chrome integration installer with `--integration-only` before restarting the idle browser worker and gateway. Keep both extension signing keys in the protected configuration directory. The original connector and the reader have independent native messaging channels.

`avenlurio.zhongjiehuang.com` has three A records for Frankfurt (1), London (2) and Tokyo (4). DNS picks the initial entry. Nginx honours the site-specific `__Host-zh-node` cookie. In automatic mode it estimates the closest node from the visitor’s public IP and defaults to the entry if geolocation fails. A different entry forwards requests to the selected node over HTTPS and preserves WebSocket upgrades.

Each node runs an aiohttp gateway and one isolated desktop. A new workspace that never connects to a display expires after five minutes. Chrome profiles, downloads and workspace records live in `/var/local/avenlurio-browser-1/`. The display client is distributed as one compressed, reusable file. After a brief interruption, Ave reconnects the session and resumes audio.

The desktop sleeps roughly five minutes after disconnection, or after about 90 seconds under memory pressure. A connected display can stay idle. Active, partial or unconfirmed downloads postpone sleep. Chrome restores tabs when you reconnect. Save your work first because unsaved page state and some logins can be lost.

Chrome disables preloading, spare renderers and the back/forward cache. Under memory pressure, Ave can discard eligible background tabs by ID. Chrome reloads them on demand. Downloads, an outdated extension or a lack of suitable tabs prevent reclamation. Sustained pressure and an unresponsive browser can trigger a workspace restart if there are no partial downloads.

Each desktop runs Chrome and PulseAudio. TigerVNC listens on a private Unix socket. Sign-in, files and normal control requests stay on the main hostname. With a manual lock, the noVNC display, audio, microphone and tab updates try a secure WebSocket to the selected public IPv4 address on port 443. **Switch server** shows the actual path for each open channel. Automatic mode and failed direct connections use the original hostname under `/api/session/` and retain the same workspace.

The gateway issues one-use tickets for a specific device, workspace, server and channel. They expire after 60 seconds. The IP endpoint accepts only the Avenlurio origin and the four paths under `/ave-stream/`. The browser sends the ticket in the WebSocket protocol offer. Passwords and long-lived session cookies stay on the main hostname.

On Server 4, open **Switch server** during normal browsing to choose **Adaptive**, **Sharp text**, or **Smoother scrolling**. These use a pixel budget of 1280 × 720, 1280 × 720 and 960 × 540 respectively, fitted to the viewport. The tab keeps this choice until closed. Adaptive adjusts JPEG quality after three sustained latency increases and restores it after three stable samples, without turning off continuous updates. High round-trip time alone does not indicate low throughput.

For the Japan gateway, set `AVENLURIO_VIDEO_PROFILE=jp` in the service environment. Video mode targets 20 fps and 1.4 Mbps at up to an 854 × 480 pixel budget with seven outstanding frames at most. The setting affects the local video encoder only.

On Servers 1 and 2 the display allows up to 60 updates per second with light compression and a viewport budget of 854 × 480 pixels. Foreground connections sample the round trip every three seconds. Two round trips of at least 200 ms or one of at least 1.2 seconds trigger incremental requests. Clicks and keystrokes request a frame sooner. Low-bandwidth mode targets 540 × 300 pixels with room for narrow windows. Pointer moves are coalesced every 50 ms. Keys and wheel events are immediate and dragging keeps its usual frequency. Update both `viewer` and `app` together.

Voice playback uses 48 kHz Opus at a target of 96 kb/s, with 20 ms frames and a 40 ms WebM cluster limit. Both PulseAudio null sinks use `norewinds=1` to keep startup latency low. The player adds a margin while the microphone is on and adjusts playback speed gradually after network delays. It keeps late speech in order. Long outages can still interrupt playback.

Microphone audio stays at 16 kHz mono PCM. Ave starts with 20 ms packets and switches to 10 ms after a numbered acknowledgement from the server. The server acknowledges packets after writing them to the virtual microphone pipe. Only the browser stores recent send times in memory. A high-pass filter reduces low rumble and a soft expander lowers steady background noise between phrases. The microphone keeps streaming through pauses. A congested client discards stale frames to avoid replaying delayed speech.

## Local checks

Use Python 3, Node.js and GCC on Linux. Install the [gateway requirements](web/requirements.txt) from the repository root.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r web/requirements.txt
```

### Gateway, viewer and native host

Run these checks from the repository root with the virtual environment active. The suites use temporary directories, loopback connections and simulated browser APIs. They run without a remote desktop or a live Chrome session.

```sh
(
  cd web
  python3 -m unittest discover -s tests
  node --test tests/*.mjs tests/*.cjs
  gcc -Wall -Wextra -pthread -fsyntax-only chrome_host.c
)
```

The Python suite covers [automatic placement](web/tests/test_load_choice.py) and [server availability](web/tests/test_availability.py). The [channel tests](web/tests/test_routes.mjs) simulate direct connections, fallback and late replies.

### File chooser

The separate [file chooser check](web/tests/chooser_smoke.py) needs Chromium, `xvfb-run`, `dbus-run-session`, `xdotool` and `/usr/bin/prlimit` on Linux. Run it from `web/` with the same virtual environment active.

```sh
PYTHONPATH=. xvfb-run -a dbus-run-session -- python3 tests/chooser_smoke.py
```

The check starts a temporary browser profile and sends a sample JavaScript file only to a loopback page. On upgrade install the updated requirements (including `dbus-next`), the worker and managed policy together. Restart the browser slot when idle. Repeat this check with `CHROME` set to the managed binary before changing Chrome versions.

## Installation and maintenance

Run [`web/install.sh`](web/install.sh) from the repository root. Use `uk` for London and `de` for Frankfurt. These examples use London.

1. Install dependencies and bundle the viewer with `sudo bash web/install.sh uk deps`. Install the app and systemd units with `sudo bash web/install.sh uk app`. Install Chrome and the extension with `sudo bash web/install.sh uk chrome`. The `viewer` step rebuilds just the client.
2. Generate the shared authentication configuration interactively with `python3 web/auth.py`. Feed the same configuration to `sudo bash web/install.sh uk auth` and the equivalent `de auth` through standard input. Protect any temporary file with mode `0600` and remove it after distribution. It contains a scrypt verifier and node authentication keys.
3. Run `sudo bash web/install.sh uk http` and the equivalent `de http`. Obtain a certificate on each host. Replace `ave.example.com` with the configured site hostname.

   ```sh
   sudo certbot certonly --webroot --webroot-path /var/lib/avenlurio-web-acme \
     --non-interactive -d ave.example.com
   ```

4. Install the TLS virtual host and renewal hook with `sudo bash web/install.sh uk https`. Start the service with `sudo systemctl enable --now avenlurio-web.service`. Repeat for Frankfurt with its node code.
5. Enable the shared routing configuration and the main TLS hostname at all three entries. Verify selection, sign-in, display and audio, then publish the three A records for `avenlurio` pointing to Servers 1, 2 and 4.
6. For the managed deployment, finish the single-hostname baseline before restoring the `Avenlurio_IP_20261229` package from the private recovery directory. `web/ip-streams/` contains the live templates. Replace `@IP@` with the local address. Each server obtains its own short-lived IP certificate using HTTP-01. The public default TLS listener must present that certificate for clients without SNI. Retain every named site certificate and reject unknown hosts. Check `avenlurio-ip-renew.timer` and the certificate presented after renewal. The timer checks every six hours with up to 20 minutes of jitter.

The examples above cover the two European nodes. For production recovery, use the shared routing configuration and Japan installation steps in the recovery bundle. Stage static files on all three nodes before restarting each `avenlurio-web.service` in turn. Leave the desktop workers running.

For a two-slot upgrade, run `app` on both hosts. The installer stops the second slot. Its users must sign in again. Restart each gateway after both installations. For shared-workspace or history upgrades, also restart `avenlurio-browser@1.service`. Existing profiles are reused. History persists in `/var/local/avenlurio-browser-1/history.sqlite3` across sign-outs and restarts.

For desktop sleep and the native messaging bridge, run `app` and `chrome --integration-only`, then restart the browser service. Build with `gcc` and `libc6-dev` or supply `--native-host FILE` for the correct architecture and libc. Load staged extension updates when the desktop is idle.

To rotate the password, regenerate and distribute the authentication configuration, then restart both services on both nodes to revoke previous credentials. Install Python dependencies with `deps` and restart both services.

## Release and recovery

Keep the web service and browser extension under stable download names. Record the Git commit, UTC deployment time and file digest when publishing. The packaging scripts generate Chrome’s required numeric fields in UTC and register exactly the build they pack. Keep dated copies of configuration outside the serving hosts.
