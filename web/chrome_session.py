import asyncio
import contextlib
import json
import math
import os
import signal
import struct
from pathlib import Path

from desktop import stop_process


CHROME = Path(__file__).with_name("chrome-stable") / "chrome"
MOBILE_WINDOW_SCALE = 0.625
HEADER = struct.Struct("=I")
MESSAGE_LIMIT = 64 * 1024


def configure_languages(prefs, language, region):
    # Keep the UI language selected in Ave. The region is local to the worker.
    intl = prefs.setdefault("intl", {})
    base = language.split("-")[0]
    default = f"{language},{base}"
    if region == "JP":
        if base == "zh":
            regional = "zh-Hans-JP"
        else:
            regional = f"{base}-JP"
        existing = intl.get("selected_languages") or intl.get("accept_languages") or default
        order = [regional, *existing.split(","), language, base, "ja-JP", "ja"]
        preferred = ",".join(dict.fromkeys(item.strip() for item in order if item.strip()))
        intl.update(accept_languages=preferred, selected_languages=preferred)
    else:
        intl.setdefault("accept_languages", default)


class ChromeSession:
    def __init__(self, runtime, cache, env, options, on_event):
        self.socket = runtime / "chrome.sock"
        self.cache = cache
        self.env = env
        self.options = options
        self.on_event = on_event
        self.ready = asyncio.Event()
        self.server = self.process = self.connection = None
        self.reader_connection = None
        self.pending = {}
        self.serial = 0

    @property
    def healthy(self):
        return self.process is not None and self.process.returncode is None

    async def start(self):
        profile = self.cache / "profile"
        default = profile / "Default"
        default.mkdir(mode=0o700, parents=True, exist_ok=True)
        downloads = self.cache / "downloads"
        downloads.mkdir(mode=0o700, exist_ok=True)
        preferences = default / "Preferences"
        fresh = not preferences.is_file()
        if fresh:
            prefs = {}
        else:
            prefs = json.loads(preferences.read_text(encoding="utf-8"))
        language = self.options.language
        configure_languages(prefs, language, self.env.get("AVENLURIO_REGION"))
        prefs.setdefault("session", {})["restore_on_startup"] = 1
        prefs.get("selectfile", {}).pop("last_directory", None)
        prefs.setdefault("download", {}).update(
            default_directory=str(downloads), prompt_for_download=False
        )
        args = [
            "--start-maximized",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            # Release the previous document on navigation and skip speculative renderers.
            "--disable-features=BackForwardCache,SpareRendererForSitePerProcess",
        ]
        if self.options.mobile:
            args.append(f"--force-device-scale-factor={MOBILE_WINDOW_SCALE}")
            # Chrome's default storage partition is keyed by "x". Restore page
            # text to the device's CSS pixel size after scaling the window chrome.
            if fresh:
                prefs["partition"] = {
                    "default_zoom_level": {"x": math.log(1 / MOBILE_WINDOW_SCALE, 1.2)}
                }
        temp = preferences.with_suffix(".tmp")
        temp.write_text(json.dumps(prefs), encoding="utf-8")
        temp.replace(preferences)
        if fresh:
            args.append("about:blank")
        self.server = await asyncio.start_unix_server(self.receive, path=self.socket)
        self.process = await asyncio.create_subprocess_exec(
            # Only the upload worker needs to write large files. Chrome can read
            # the saved attachments while retaining its original 64 MiB write ceiling.
            "/usr/bin/prlimit",
            "--fsize=67108864:67108864",
            "--",
            str(CHROME),
            f"--user-data-dir={profile}",
            *args,
            env={
                **self.env,
                "HOME": str(self.cache),
                "LANGUAGE": language.replace("-", "_"),
                "AVENLURIO_CHROME_SOCKET": str(self.socket),
            },
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        exited = asyncio.create_task(self.process.wait())
        connected = asyncio.create_task(self.ready.wait())
        try:
            await asyncio.wait((exited, connected), timeout=12, return_when=asyncio.FIRST_COMPLETED)
            if not self.ready.is_set() or not self.healthy:
                raise RuntimeError("Chrome could not connect to Ave")
        finally:
            for task in (exited, connected):
                task.cancel()
            await asyncio.gather(exited, connected, return_exceptions=True)

    async def receive(self, reader, writer):
        async def message():
            (size,) = HEADER.unpack(await reader.readexactly(HEADER.size))
            if not 0 < size <= MESSAGE_LIMIT:
                raise ValueError("Invalid Chrome message size")
            data = json.loads(await reader.readexactly(size))
            if not isinstance(data, dict):
                raise ValueError("Invalid Chrome message")
            return data

        try:
            hello = await asyncio.wait_for(message(), 3)
            # The optional reader can reconnect independently. It never
            # receives navigation commands or supplies browser events.
            if hello == {"event": "reader-ready"} and self.reader_connection is None:
                self.reader_connection = writer
            elif hello == {"event": "ready"} and self.connection is None:
                self.connection = writer
                self.ready.set()
            else:
                return
            while True:
                data = await message()
                reply_id = data.get("id")
                if type(reply_id) is int:
                    pending = self.pending.get(reply_id)
                    if pending and pending[0] is writer and not pending[1].done():
                        pending[1].set_result(data)
                elif self.connection is writer and "event" in data:
                    self.on_event(data)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, ValueError):
            pass
        finally:
            if self.connection is writer:
                self.connection = None
            if self.reader_connection is writer:
                self.reader_connection = None
            for owner, reply in self.pending.values():
                if owner is writer and not reply.done():
                    reply.set_result(None)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def command(self, action, **data):
        if action == "reader":
            writer = self.reader_connection
        else:
            writer = self.connection
        if writer is None:
            return None
        self.serial += 1
        serial = self.serial
        reply = asyncio.get_running_loop().create_future()
        self.pending[serial] = writer, reply
        try:
            body = json.dumps({"id": serial, "action": action, **data}).encode()
            writer.write(HEADER.pack(len(body)) + body)
            await asyncio.wait_for(writer.drain(), 1)
            response = await asyncio.wait_for(reply, 2)
            if response is None or response.get("ok") is not True:
                return None
            result = response.get("result")
            # Chrome can keep the previous extension active during an upgrade.
            # Its null reply to an unknown command still proves it is responsive.
            if action == "reclaim-background-tab" and result is None:
                return False
            return result
        except (OSError, asyncio.TimeoutError):
            return None
        finally:
            self.pending.pop(serial, None)

    async def stop(self):
        if self.process is not None:
            if self.healthy and self.connection is not None:
                # Chrome's regular Exit flushes pending cookies before shutting down.
                with contextlib.suppress(OSError, asyncio.TimeoutError):
                    await self.command("restore-window")
                    keys = await asyncio.create_subprocess_exec(
                        "xdotool",
                        "key",
                        "--clearmodifiers",
                        "--delay",
                        "150",
                        "alt+f",
                        "x",
                        env=self.env,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    try:
                        await asyncio.wait_for(keys.wait(), 2)
                    finally:
                        await stop_process(keys)
                    await asyncio.wait_for(self.process.wait(), 4)
            await stop_process(self.process, timeout=6)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        if self.connection is not None:
            self.connection.close()
        if self.reader_connection is not None:
            self.reader_connection.close()
