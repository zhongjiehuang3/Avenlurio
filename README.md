# Avenlurio

[English](README.md) · [简体中文](README.zh-CN.md)

Avenlurio (Ave) lets you control a remote Chrome workspace from a browser. Each server keeps an independent workspace that you can resume from another device.

Open [Ave](https://avenlurio.zhongjiehuang.com/) in Chrome. The sign-in form starts in English (UK). Choose **简体中文** to use Chinese for the controls and the remote browser. The tab remembers the choice for the session. Switching the interface leaves the active Chrome profile and its contents intact.

## Using a workspace

Enter the shared password and select a server or leave **Automatic** selected. Enter a URL or search term and choose **Open**, or choose a site from **Quick links**. The site runs in Chrome on the selected server. Click, scroll and type in the remote display.

- Each server has one shared workspace. Only one device can control it at a time. To continue on another device, disconnect the first device and sign in on the same server. An available workspace may still contain tabs and signed-in accounts.
- Check availability on the sign-in screen or in the server menu. Moving to a server with an existing workspace resumes it. When creating a new workspace, Ave tries to open the current page.
- The server menu shows display round-trip time, including network and queuing delays. The website may need additional time to respond. A slow connection activates low-bandwidth mode until the next connection.
- New sessions start with an empty tab. The restore control shows the number of open tabs and brings back a minimised window. Opening a URL also restores it.
- In a loaded article, choose **Read** (under **Tools** on phones). Adjust the text size or switch to dark paper. **Back** or Esc restores the remote page at its original position. This pauses display updates and audio while keeping the workspace connected. The microphone switches off and needs a new click to resume.
- Reading mode uses a snapshot of visible text. It omits media, links as actions, form controls and embedded frames. Very long pages show a partial article notice. Return to the browser for the rest, for interactive sites or to refresh a changing article.
- **Video mode** sends a lower-resolution H.264 stream on compatible browsers. Exit video before selecting **Read**. If decoding stalls, Ave returns to standard browsing.
- Focus a remote field, then use **Type text** with the keyboard and input methods on your device.
- Interacting with a page starts remote audio. Control sound from the toolbar. If YouTube requests verification, sign in on the YouTube page. On phones, the entire window fits the screen and the tools menu groups typing, sound and data management.
- Grant microphone access in your local browser and, when asked, on the remote site. Disconnecting or switching servers turns the microphone off.
- For speakerphone calls, Ave asks the local browser to cancel speaker echo. Support depends on the device and browser. During playback, open the server selector to check how much audio is ready to play and how often playback has stalled on this connection. The buffer value only measures sound already queued in the browser.
- With the microphone on, the same panel shows the time from sending an audio packet to receiving Ave’s acknowledgement, the local send queue and the duration discarded locally since connecting. The round trip excludes transcription and reply generation. You can speak while audio plays. The remote site decides when to interrupt a reply.
- In **Files & data**, choose or drop files into **Server storage**. Each host has a separate 2 GB (2,147,483,648 byte) allowance. A single file can use all remaining space. Files can have any extension or none. Use the remote website’s upload button, select saved files or add new ones and choose **Attach**. The site may apply its own limits.
- Files stay in /var/local/avenlurio-browser-1/Uploads/ through disconnection, sign-out, a restart, a server switch or clearing the browser workspace. Ave removes incomplete transfers. Anyone signed in and controlling that server can access its saved files. Use **Delete** or **Delete all** to free space. Copies sent to a website remain with that site.
- **Files & data** lets you view, reopen or delete history entries and save or delete downloads. Each workspace holds up to four downloads of 32 MiB each. The next person on that server can see retained history and downloads.
- Clearing the browser workspace deletes history, downloads, tabs, website sessions and caches on the selected server, then signs you out. Signing out alone leaves the workspace intact. Closing the page releases control and a valid cookie lets the same browser reconnect.

## How it works

**Reading mode** uses a separate, signed Chrome extension. Its HTTP and HTTPS access allows a single isolated script to run in the active top-level document on demand. The session connector retains its original permissions. The gateway requires the requesting origin, signed session, selected node and controlling viewer. The browser worker rechecks the viewer before releasing a result. A snapshot contains the hostname, title, text blocks and a truncation flag. It is rendered as text and never stored by Ave. The budget is 480 blocks or about 48 KB before compression. The remote tab still runs, so changes on the site may continue to use server memory and network bandwidth.

For upgrades, rebuild the viewer, install the updated app and run the Chrome integration installer with `--integration-only` before restarting the idle browser worker and gateway. Keep both extension signing keys in the protected configuration directory. The original connector and the reader have independent native messaging channels.

The domain has two IPv4 addresses, one for Lightsail in London and one for ECS in Frankfurt. Nginx terminates TLS on port 443. Automatic selection tries the previous workspace first. For a new workspace, the London gateway compares load and favours Frankfurt when scores are close to leave headroom for MySQL. Missing readings or readings older than 25 seconds trigger round-robin selection. A full or unavailable server sends the request to the other node. Manual selection pins the session. If both servers are unavailable, the reachable gateway reports the outage.

Each node runs an aiohttp gateway and one isolated desktop. A new workspace that never connects to a display expires after five minutes. Chrome profiles, downloads and workspace records live in `/var/local/avenlurio-browser-1/`. The display client is distributed as one compressed, reusable file. After a brief interruption, Ave reconnects the session and resumes audio.

The desktop sleeps roughly five minutes after disconnection, or after about 90 seconds under memory pressure. A connected display can stay idle. Active, partial or unconfirmed downloads postpone sleep. Chrome restores tabs when you reconnect. Save your work first because unsaved page state and some logins can be lost.

Chrome disables preloading, spare renderers and the back/forward cache. Under memory pressure, Ave can discard eligible background tabs by ID. Chrome reloads them on demand. Downloads, an outdated extension or a lack of suitable tabs prevent reclamation. Sustained pressure and an unresponsive browser can trigger a workspace restart if there are no partial downloads.

Each desktop runs Chrome, PulseAudio and TigerVNC on a private Unix socket. noVNC uses encrypted WebSockets. Server 1 uses `ave1.zhongjiehuang.com` and server 2 uses `ave2.zhongjiehuang.com`. A small probe compares direct access to London with a route via Frankfurt. The client uses Frankfurt if the direct route is slow and the alternative is substantially faster. The main gateway issues short-lived credentials and provides a fallback route to the same workspace. Chrome reaches public IPv4 and IPv6 targets and DNS resolvers only.

The display allows up to 60 updates per second with light compression and a viewport budget of 854 × 480 pixels. Foreground connections sample the round trip every three seconds. A route probe of 1.5 seconds, two round trips of at least 200 ms, or one of at least 1.2 seconds triggers incremental requests. Clicks and keystrokes request a frame sooner. Low-bandwidth mode targets 540 × 300 pixels with room for narrow windows. Pointer moves are coalesced every 50 ms. Keys and wheel events are immediate and dragging keeps its usual frequency. Update both `viewer` and `app` together.

Voice playback uses 48 kHz Opus at a target of 96 kb/s, with 20 ms frames and a 40 ms WebM cluster limit. Both PulseAudio null sinks use `norewinds=1` to keep startup latency low. The player adds a margin while the microphone is on and adjusts playback speed gradually after network delays. It keeps late speech in order. Long outages can still interrupt playback.

Microphone audio stays at 16 kHz mono PCM. Ave starts with 20 ms packets and switches to 10 ms after a numbered acknowledgement from the server. The server acknowledges packets after writing them to the virtual microphone pipe. Only the browser stores recent send times in memory. A high-pass filter reduces low rumble and a soft expander lowers steady background noise between phrases. The microphone keeps streaming through pauses. A congested client discards stale frames to avoid replaying delayed speech.

## Local checks

Use Python 3, Node.js and GCC on Linux. From the repository root, create a virtual environment, install the gateway dependencies and run the tests.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r web/requirements.txt
(
  cd web
  python3 -m unittest discover -s tests
  node --test tests/*.mjs tests/*.cjs
  gcc -Wall -Wextra -pthread -fsyntax-only chrome_host.c
)
```

These checks exercise the gateway, workspace and browser logic. A full remote desktop also needs the system services described below.

Run `PYTHONPATH=. xvfb-run -a dbus-run-session -- python3 tests/chooser_smoke.py` from `web` with Chromium and xdotool installed. This starts a temporary profile and sends a small JavaScript file only to a loopback page. On upgrade install the updated requirements (including `dbus-next`), the worker and managed policy together. Restart the browser slot when idle. Repeat this check with `CHROME` set to the managed binary before changing Chrome versions.

## Installation and maintenance

Run `web/install.sh` from the repository root. Use `uk` for London and `de` for Frankfurt. These examples use London.

1. Install dependencies and bundle the viewer with `sudo bash web/install.sh uk deps`. Install the app and systemd units with `sudo bash web/install.sh uk app`. Install Chrome and the extension with `sudo bash web/install.sh uk chrome`. The `viewer` step rebuilds just the client.
2. Generate the shared authentication configuration interactively with `python3 web/auth.py`. Feed the same configuration to `sudo bash web/install.sh uk auth` and the equivalent `de auth` through standard input. Protect any temporary file with mode `0600` and remove it after distribution. It contains a scrypt verifier and node authentication keys.
3. Run `sudo bash web/install.sh uk http` and the equivalent `de http`. Obtain a certificate on each host.

   ```sh
   sudo certbot certonly --webroot --webroot-path /var/lib/avenlurio-web-acme \
     --non-interactive -d avenlurio.zhongjiehuang.com
   ```

4. Install the TLS virtual host and renewal hook with `sudo bash web/install.sh uk https`. Start the service with `sudo systemctl enable --now avenlurio-web.service`. Repeat for Frankfurt with its node code.
5. Point the A records for `ave1.zhongjiehuang.com` and `ave2.zhongjiehuang.com` at Frankfurt and London respectively. Run `direct-http` on each node, issue the direct certificate with the same ACME webroot, then run `direct-https`. These hosts carry live workspace connections only.

Updating the gateway and assets requires restarting `avenlurio-web.service`. The client can then reconnect to Chrome. A browser service restart disconnects active users.

For a two-slot upgrade, run `app` on both hosts. The installer stops the second slot. Its users must sign in again. Restart each gateway after both installations. For shared-workspace or history upgrades, also restart `avenlurio-browser@1.service`. Existing profiles are reused. History persists in `/var/local/avenlurio-browser-1/history.sqlite3` across sign-outs and restarts.

For desktop sleep and the native messaging bridge, run `app` and `chrome --integration-only`, then restart the browser service. Build with `gcc` and `libc6-dev` or supply `--native-host FILE` for the correct architecture and libc. Load staged extension updates when the desktop is idle.

To rotate the password, regenerate and distribute the authentication configuration, then restart both services on both nodes to revoke previous credentials. Install Python dependencies with `deps` and restart both services.
