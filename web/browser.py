import asyncio
import contextlib
import grp
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from enum import IntEnum
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import WSMsgType, web

from browser_options import BrowserOptions, start_options
from chrome_session import CHROME, ChromeSession
from desktop import DesktopServices, stop_process, wait_for_socket
from file_picker import FilePicker
from history import MAX_VISIT_ID, BrowsingHistory
from uploads import Uploads


SESSION_ID = re.compile(r"[0-9a-f]{32}")
START_COMMANDS = (
    "xauth",
    "Xtigervnc",
    "openbox",
    "dbus-daemon",
    "pulseaudio",
    "pactl",
    "/usr/bin/prlimit",
)
CLAIM_TIME = 5 * 60
IDLE_SLEEP_AFTER = 5 * 60
PRESSURE_SLEEP_AFTER = 90
MIN_AVAILABLE_KIB = 128 * 1024
MEMORY_STALL_PERCENT = 5
SEVERE_MEMORY_STALL_PERCENT = 20
RECLAIM_AT_PERCENT = 85
MEMORY_CHECK_INTERVAL = 15
STALLED_MEMORY_CHECKS = 3
RECOVERY_COOLDOWN = 5 * 60
CGROUP_ROOT = Path("/sys/fs/cgroup")
FILE_LIMIT = 32 * 1024 * 1024
PAGE_URL_LIMIT = 4096


def reader_snapshot(value):
    """Only pass bounded, plain text from the browser to the active viewer."""
    if (
        not isinstance(value, dict)
        or set(value) != {"host", "title", "blocks", "truncated"}
        or not isinstance(value["host"], str)
        or not re.fullmatch(r"[a-zA-Z0-9.:\[\]_-]{1,300}", value["host"])
        or not isinstance(value["title"], str)
        or len(value["title"]) > 256
        or type(value["truncated"]) is not bool
        or not isinstance(value["blocks"], list)
        or not 1 <= len(value["blocks"]) <= 480
    ):
        return None
    for block in value["blocks"]:
        if (
            not isinstance(block, dict)
            or set(block) != {"kind", "text"}
            or block["kind"] not in ("heading", "paragraph", "code", "item", "quote")
            or not isinstance(block["text"], str)
            or not block["text"]
        ):
            return None
    try:
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    except UnicodeEncodeError:
        return None
    if len(data) <= 56 * 1024:
        return data
    return None


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


class MemoryPressure(IntEnum):
    NORMAL = 0
    HIGH = 1
    STALLED = 2


def memory_stall(path):
    with contextlib.suppress(OSError, ValueError):
        samples = {}
        for line in path.read_text().splitlines():
            scope, *fields = line.split()
            samples[scope] = dict(field.split("=", 1) for field in fields)
        if float(samples.get("full", {}).get("avg10", 0)) >= SEVERE_MEMORY_STALL_PERCENT:
            return MemoryPressure.STALLED
        if float(samples.get("some", {}).get("avg60", 0)) >= MEMORY_STALL_PERCENT:
            return MemoryPressure.HIGH
    return MemoryPressure.NORMAL


def cgroup_memory_pressure(proc, cgroup_root):
    level = MemoryPressure.NORMAL
    with contextlib.suppress(OSError, StopIteration):
        path = next(
            line[3:]
            for line in (proc / "self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        group = cgroup_root / path.lstrip("/")
        for directory in (group, *group.parents):
            if directory == cgroup_root:
                break
            with contextlib.suppress(OSError, ValueError):
                high = (directory / "memory.high").read_text().strip()
                limit = (directory / "memory.max").read_text().strip()
                limits = [int(value) for value in (high, limit) if value != "max"]
                if not limits:
                    continue
                pressure = memory_stall(directory / "memory.pressure")
                usage = int((directory / "memory.current").read_text())
                stats = dict(
                    line.split() for line in (directory / "memory.stat").read_text().splitlines()
                )
                working_set = usage - int(stats.get("inactive_file", 0))
                if pressure == MemoryPressure.STALLED:
                    return pressure
                if (
                    pressure == MemoryPressure.HIGH
                    or working_set * 100 >= min(limits) * RECLAIM_AT_PERCENT
                ):
                    level = MemoryPressure.HIGH
    return level


def memory_pressure(proc=Path("/proc"), cgroup_root=CGROUP_ROOT):
    pressure = max(
        memory_stall(proc / "pressure/memory"), cgroup_memory_pressure(proc, cgroup_root)
    )
    if pressure == MemoryPressure.NORMAL:
        with contextlib.suppress(OSError, ValueError, StopIteration, IndexError):
            lines = (proc / "meminfo").read_text().splitlines()
            available = next(line.split()[1] for line in lines if line.startswith("MemAvailable:"))
            if int(available) < MIN_AVAILABLE_KIB:
                return MemoryPressure.HIGH
    return pressure


@dataclass(frozen=True)
class Workspace:
    sid: str
    options: BrowserOptions
    claim_by: int | None = None

    @classmethod
    def load(cls, path):
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if not SESSION_ID.fullmatch(data["sid"]):
            raise ValueError("Invalid saved workspace identifier")
        return cls(data["sid"], BrowserOptions(**data["options"]), data["claim_by"])

    def claim_expired(self):
        return self.claim_by is not None and self.claim_by <= time.time()


@dataclass
class Viewer:
    device: str
    streams: set = field(default_factory=set)
    uploads: Uploads | None = None


def http_url(value):
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and url.username is None
            and (url.port is None or 0 < url.port <= 65535)
            and not any(ch.isspace() or ord(ch) < 32 for ch in value)
        )
    except (ValueError, TypeError, AttributeError):
        return False


class Desktop:
    def __init__(self, runtime, data, display_name, history, options):
        self.runtime = runtime
        self.data = data
        self.display_name = display_name
        self.history = history
        self.options = options
        self.xvnc = self.window_manager = self.chrome = None
        self.services = None
        self.files = {}
        self.restore_lock = asyncio.Lock()
        self.page_restored = None
        self.viewer = None
        self.idle_since = time.monotonic()
        self.tab_changes = set()
        self.portal_watch = None
        self.picker = FilePicker(lambda: self.viewer, self.notify_tab_change)
        self.tab_count = 0
        self.stopping = False
        self.stalled_memory_checks = 0

    @property
    def socket(self):
        return self.runtime / "display.sock"

    async def start(self):
        self.runtime.mkdir(mode=0o700)
        self.data.mkdir(mode=0o700, exist_ok=True)
        index = self.data / "files.json"
        if index.is_file():
            self.files = {
                key: file
                for key, file in json.loads(index.read_text(encoding="utf-8")).items()
                if SESSION_ID.fullmatch(key) and (self.data / key).is_file()
            }
        authority = self.runtime / "Xauthority"
        authority.touch(mode=0o600)
        xauth = await asyncio.create_subprocess_exec(
            "xauth",
            "-q",
            "-f",
            str(authority),
            "source",
            "-",
            stdin=asyncio.subprocess.PIPE,
        )
        await xauth.communicate(f"add {self.display_name} . {secrets.token_hex(16)}\n".encode())
        if xauth.returncode != 0:
            raise RuntimeError("could not configure X authentication")
        env = {**os.environ, "DISPLAY": self.display_name, "XAUTHORITY": str(authority)}
        self.xvnc = await asyncio.create_subprocess_exec(
            "Xtigervnc",
            self.display_name,
            "-auth",
            str(authority),
            # Start within the viewer's normal pixel budget, even before it resizes.
            "-geometry",
            "854x480",
            "-depth",
            "24",
            "-FrameRate=60",
            "-nolisten",
            "tcp",
            "-rfbport",
            "-1",
            "-rfbunixpath",
            str(self.socket),
            "-SecurityTypes",
            "None",
            "-AcceptCutText=0",
            "-SendCutText=0",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await wait_for_socket(self.xvnc, self.socket)
        self.window_manager = await asyncio.create_subprocess_exec(
            "openbox",
            "--sm-disable",
            "--config-file",
            str(Path(__file__).with_name("openbox.xml")),
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.services = DesktopServices(self.runtime, self.data, env)
        await self.services.start()
        await self.picker.start(self.services.env["DBUS_SESSION_BUS_ADDRESS"])
        self.chrome = ChromeSession(
            self.runtime, self.data, self.services.env, self.options, self.chrome_event
        )
        await self.chrome.start()
        # Some Chrome versions only query the portal when the first file input opens.
        self.portal_watch = asyncio.create_task(self.monitor_portal())

    async def monitor_portal(self):
        try:
            await self.picker.bus.wait_for_disconnect()
        except (EOFError, OSError):
            pass
        if not self.stopping and self.chrome.healthy:
            # Never let a session fall back to a general-purpose desktop file dialog.
            with contextlib.suppress(ProcessLookupError):
                self.chrome.process.terminate()

    def notify_tab_change(self):
        for changed in self.tab_changes:
            changed.set()

    def record_visit(self, url):
        if isinstance(url, str) and http_url(url) and len(url.encode()) <= PAGE_URL_LIMIT:
            try:
                self.history.record(url)
            except sqlite3.Error as error:
                logging.error("Could not save browsing history: %s", error)

    def chrome_event(self, message):
        event = message["event"]
        if event == "visit":
            if not self.stopping:
                self.record_visit(message.get("url"))
        elif event == "download":
            self.collect_file(message.get("path"))
        elif event == "tabs":
            count = message.get("count")
            if type(count) is int and count >= 0:
                self.tab_count = count
                self.notify_tab_change()

    def collect_file(self, filename):
        if not isinstance(filename, str) or len(filename.encode()) > PAGE_URL_LIMIT:
            return
        path = Path(filename)
        if path.parent != self.data / "downloads" or path.name in ("", ".", ".."):
            return
        try:
            file = path.lstat()
            if not stat.S_ISREG(file.st_mode):
                return
            if len(self.files) >= 4 or file.st_size > FILE_LIMIT:
                path.unlink()
                return
            key = secrets.token_hex(16)
            saved = self.data / key
            path.replace(saved)
            files = {**self.files, key: {"id": key, "name": path.name[:180], "size": file.st_size}}
            try:
                write_json(self.data / "files.json", files)
            except OSError:
                saved.unlink(missing_ok=True)
                raise
            self.files = files
        except OSError:
            return

    def delete_downloads(self, file_id):
        if file_id is None:
            selected = tuple(self.files)
        else:
            selected = (file_id,)
        try:
            for key in selected:
                if key in self.files:
                    (self.data / key).unlink(missing_ok=True)
                    del self.files[key]
        finally:
            write_json(self.data / "files.json", self.files)

    async def current_page_url(self):
        url = await self.chrome.command("current-page")
        if isinstance(url, str) and http_url(url) and len(url.encode()) <= PAGE_URL_LIMIT:
            return url
        return None

    async def restore_window(self):
        return await self.chrome.command("restore-window") is True

    async def restore_page(self, url):
        async with self.restore_lock:
            if self.page_restored is None:
                self.page_restored = await self.chrome.command("restore-page", url=url) is True
            return self.page_restored

    async def navigate(self, url):
        return await self.chrome.command("navigate", url=url) is True

    def healthy(self):
        return self.xvnc.returncode is None and self.chrome.healthy and self.picker.bus.connected

    def idle_long_enough(self, pressure):
        if pressure == MemoryPressure.NORMAL:
            timeout = IDLE_SLEEP_AFTER
        else:
            timeout = PRESSURE_SLEEP_AFTER
        return self.viewer is None and time.monotonic() - self.idle_since >= timeout

    def partial_download(self):
        return any((self.data / "downloads").glob("*.crdownload"))

    def check_viewer(self, device, *, opening=False):
        if self.viewer and (opening or self.viewer.device != device):
            raise web.HTTPConflict()

    def require_viewer(self, device):
        view = self.viewer
        if not view or view.device != device:
            raise web.HTTPConflict()
        return view

    async def stop(self):
        self.stopping = True
        self.notify_tab_change()
        if self.chrome is not None:
            await self.chrome.stop()
        self.picker.stop()
        if self.portal_watch:
            await asyncio.gather(self.portal_watch, return_exceptions=True)
        if self.services:
            await self.services.stop()
        for process in (self.window_manager, self.xvnc):
            await stop_process(process)
        shutil.rmtree(self.runtime, ignore_errors=True)


async def display(request, desktop):
    reader, writer = await asyncio.open_unix_connection(desktop.socket)
    ws = web.WebSocketResponse(
        heartbeat=25,
        protocols=("binary",),
        max_msg_size=4 * 1024 * 1024,
        compress=False,
    )

    async def screen():
        while data := await reader.read(65536):
            await ws.send_bytes(data)

    async def input_events():
        async for message in ws:
            if message.type != WSMsgType.BINARY or desktop.stopping:
                break
            writer.write(message.data)
            await writer.drain()

    try:
        await ws.prepare(request)
        tasks = [asyncio.create_task(func()) for func in (screen, input_events)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        await ws.close()
    return ws


async def tab_counts(request, desktop, viewer):
    ws = web.WebSocketResponse(
        heartbeat=25, protocols=("binary",), max_msg_size=256 * 1024, compress=False
    )
    await ws.prepare(request)
    changed = asyncio.Event()
    desktop.tab_changes.add(changed)

    async def send_counts():
        last_count = last_prompt = None
        while not desktop.stopping and desktop.viewer is viewer:
            changed.clear()
            count = desktop.tab_count
            if count != last_count:
                await ws.send_bytes(str(count).encode("ascii"))
                last_count = count
            prompt = desktop.picker.prompt(viewer)
            if prompt != last_prompt:
                await ws.send_bytes(json.dumps({"picker": prompt}).encode())
                last_prompt = prompt
            await changed.wait()

    async def receive_choices():
        async for message in ws:
            if message.type != WSMsgType.BINARY or desktop.viewer is not viewer:
                break
            try:
                data = json.loads(message.data)
            except (ValueError, RecursionError):
                break
            if not isinstance(data, dict):
                break
            key = data.get("id")
            if not desktop.picker.select(viewer, key, data.get("files")):
                await ws.send_bytes(json.dumps({"pickerError": True}).encode())

    tasks = (asyncio.create_task(send_counts()), asyncio.create_task(receive_choices()))
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        desktop.tab_changes.discard(changed)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await ws.close()
    return ws


class Slot:
    def __init__(self, index):
        self.display_name = f":8{index}"
        self.runtime = Path(os.environ["RUNTIME_DIRECTORY"])
        self.cache = Path(os.environ["CACHE_DIRECTORY"])
        self.state = Path(os.environ["AVENLURIO_HISTORY_DIR"])
        self.uploads = Uploads(self.state)
        self.history = BrowsingHistory(self.state / "history.sqlite3")
        self.workspace_file = self.state / "workspace.json"
        self.workspace = Workspace.load(self.workspace_file)
        self.ipc_group = grp.getgrnam(f"ave-ipc{index}").gr_gid
        self.lock = asyncio.Lock()
        self.last_memory_recovery = float("-inf")
        self.start_failed = False
        self.desktop = None

    def save(self, workspace):
        write_json(self.workspace_file, asdict(workspace))
        self.workspace = workspace

    def has_saved_workspace(self, sid):
        if self.workspace:
            return self.workspace.sid == sid and not self.workspace.claim_expired()
        return any(
            (area / sid / "profile" / "Default").is_dir() for area in (self.state, self.cache)
        )

    async def start(self, sid, options, *, resume=False, reuse=False):
        async with self.lock:
            if self.workspace and self.workspace.claim_expired():
                await self.remove_workspace(self.workspace.sid)
            if reuse and self.workspace:
                sid = self.workspace.sid
            if resume and not self.has_saved_workspace(sid):
                raise web.HTTPNotFound()
            if self.workspace and self.workspace.sid != sid:
                raise web.HTTPConflict()
            if self.desktop and (self.desktop.stopping or not self.desktop.healthy()):
                await self.stop_desktop()
            if self.desktop:
                self.desktop.idle_since = time.monotonic()
                return sid, False
            data = self.state / sid
            fresh = not self.has_saved_workspace(sid)
            desktop = None
            try:
                if not self.workspace:
                    if not fresh and not data.exists():
                        shutil.move(self.cache / sid, data)
                    if fresh:
                        claim_by = int(time.time()) + CLAIM_TIME
                    else:
                        claim_by = None
                    self.save(Workspace(sid, options, claim_by))
                desktop = Desktop(
                    self.runtime / sid,
                    data,
                    self.display_name,
                    self.history,
                    self.workspace.options,
                )
                await desktop.start()
            except (OSError, RuntimeError, ValueError, asyncio.TimeoutError) as error:
                self.start_failed = True
                logging.error("Browser did not start: %.2400s", error)
                if desktop is not None:
                    await desktop.stop()
                if fresh and self.workspace:
                    await self.remove_workspace(sid)
                raise web.HTTPServiceUnavailable() from None
            desktop.idle_since = time.monotonic()
            self.desktop = desktop
            self.start_failed = False
            return sid, fresh

    async def stop_desktop(self):
        if self.desktop:
            await self.desktop.stop()
            self.desktop = None

    async def remove_workspace(self, sid, *, clear_history=False):
        current = self.workspace is not None and self.workspace.sid == sid
        if current:
            await self.stop_desktop()
            for area in (self.state, self.runtime):
                path = area / sid
                if path.is_dir():
                    shutil.rmtree(path)
        legacy = self.cache / sid
        if legacy.is_dir():
            shutil.rmtree(legacy)
        if current:
            if clear_history:
                self.history.delete(None)
            self.workspace_file.unlink(missing_ok=True)
            self.workspace = None

    async def check_workspace(self):
        async with self.lock:
            if self.workspace and self.workspace.claim_expired():
                await self.remove_workspace(self.workspace.sid)
                return
            desktop = self.desktop
            if desktop is None:
                return
            if desktop.stopping or not desktop.healthy():
                await self.stop_desktop()
                return
            pressure = memory_pressure()
            if desktop.idle_long_enough(pressure):
                downloads_active = await desktop.chrome.command("downloads-active")
                if downloads_active is True or desktop.partial_download():
                    desktop.stalled_memory_checks = 0
                    return
                if downloads_active is False and desktop.idle_long_enough(pressure):
                    await self.stop_desktop()
                    logging.info(
                        "Put the disconnected browser workspace to sleep (memory: %s)",
                        pressure.name,
                    )
                    return
            if pressure == MemoryPressure.NORMAL:
                desktop.stalled_memory_checks = 0
                return
            reclaimed = await desktop.chrome.command("reclaim-background-tab")
            if reclaimed is True:
                logging.info("Released a background Chrome tab under memory pressure")
            if reclaimed is not None or pressure != MemoryPressure.STALLED:
                desktop.stalled_memory_checks = 0
                return
            desktop.stalled_memory_checks += 1
            now = time.monotonic()
            if (
                desktop.stalled_memory_checks >= STALLED_MEMORY_CHECKS
                and now - self.last_memory_recovery >= RECOVERY_COOLDOWN
                and not desktop.partial_download()
            ):
                self.last_memory_recovery = now
                logging.warning(
                    "Recycling unresponsive Chrome workspace after sustained memory stalls"
                )
                await self.stop_desktop()

    async def maintain(self):
        while True:
            await asyncio.sleep(MEMORY_CHECK_INTERVAL)
            await self.check_workspace()

    async def request(self, request):
        sid, action = request.match_info["sid"], request.match_info["action"]
        device = request.headers.get("X-Ave-Device")
        if not SESSION_ID.fullmatch(sid):
            raise web.HTTPNotFound()
        if device is not None and not SESSION_ID.fullmatch(device):
            raise web.HTTPBadRequest()
        if (
            action in {"start", "start-chrome", "resume-chrome", "open-chrome"}
            and request.method == "POST"
        ):
            options = await start_options(request)
            reuse = action == "open-chrome"
            active_sid, created = await self.start(
                sid, options, resume=action == "resume-chrome", reuse=reuse
            )
            if reuse:
                return web.json_response({"sid": active_sid, "created": created})
            return web.Response(status=200)
        if action in {"stop", "clear-workspace"} and request.method == "POST":
            clear_history = action == "clear-workspace"
            if clear_history and not device:
                raise web.HTTPUnauthorized()
            async with self.lock:
                current = self.workspace is not None and self.workspace.sid == sid
                if clear_history and not current:
                    return web.Response(status=204)
                if current and self.desktop:
                    self.desktop.check_viewer(device)
                try:
                    await self.remove_workspace(sid, clear_history=clear_history)
                except (OSError, sqlite3.Error) as error:
                    logging.error("Could not remove browser workspace: %s", error)
                    raise web.HTTPServiceUnavailable() from None
            return web.Response(status=204)
        if not self.has_saved_workspace(sid):
            raise web.HTTPNotFound()
        desktop = self.desktop
        ready = desktop is not None and not desktop.stopping and desktop.healthy()
        if request.method == "GET" and action in {"status", "view-status"}:
            if ready and action == "view-status":
                desktop.check_viewer(device, opening=True)
                # Allow time for route selection and the display handshake on reconnect.
                if device:
                    desktop.idle_since = time.monotonic()
            return web.json_response({"active": ready}, status=200 if ready else 202)
        if request.method == "GET" and action == "summary":
            if not device:
                raise web.HTTPUnauthorized()
            return await self.workspace_summary(sid)
        if not ready:
            raise web.HTTPServiceUnavailable()
        if request.method == "GET" and action == "display":
            if not device:
                raise web.HTTPUnauthorized()
            async with self.lock:
                if self.desktop is not desktop or not self.has_saved_workspace(sid):
                    raise web.HTTPNotFound()
                if desktop.stopping or not desktop.healthy():
                    raise web.HTTPServiceUnavailable()
                desktop.check_viewer(device, opening=True)
                if self.workspace.claim_by is not None:
                    self.save(replace(self.workspace, claim_by=None))
                viewer = desktop.viewer = Viewer(device, uploads=self.uploads)
            try:
                return await display(request, desktop)
            finally:
                # End file grants and cancel streams. The host retains committed uploads.
                desktop.picker.cancel()
                desktop.viewer = None
                desktop.idle_since = time.monotonic()
                streams = tuple(viewer.streams)
                for stream in streams:
                    stream.cancel()
                await asyncio.gather(*streams, return_exceptions=True)
        if action in ("current-page", "restore-page"):
            desktop.check_viewer(device)
        else:
            viewer = desktop.require_viewer(device)
        if action == "reader" and request.method == "POST":
            if not device:
                raise web.HTTPForbidden()
            snapshot = reader_snapshot(await desktop.chrome.command("reader"))
            if self.desktop is not desktop or desktop.stopping or desktop.viewer is not viewer:
                raise web.HTTPConflict()
            if snapshot is None:
                return web.json_response(
                    {
                        "error": "No readable article found. Wait for the page to load or try another page."
                    },
                    status=422,
                )
            return web.Response(
                body=snapshot,
                content_type="application/json",
                headers={"Cache-Control": "no-store"},
            )
        if action in {"upload", "uploads", "delete-uploads"}:
            if viewer.uploads is None or not device:
                raise web.HTTPForbidden()
            if action == "uploads" and request.method == "GET":
                return web.json_response(viewer.uploads.items())
            if action == "delete-uploads" and request.method == "POST":
                try:
                    payload = await request.json()
                except ValueError:
                    raise web.HTTPBadRequest() from None
                if not isinstance(payload, dict) or "id" not in payload:
                    raise web.HTTPBadRequest()
                if desktop.require_viewer(device) is not viewer:
                    raise web.HTTPConflict()
                try:
                    viewer.uploads.delete(payload["id"])
                except OSError:
                    raise web.HTTPServiceUnavailable() from None
                return web.Response(status=204)
            if action != "upload" or request.method != "GET":
                raise web.HTTPMethodNotAllowed(request.method, ["GET"])
        if request.method == "GET" and action in {"tabs", "audio", "microphone", "upload"}:
            task = asyncio.current_task()
            viewer.streams.add(task)
            try:
                if action == "upload":
                    try:
                        return await viewer.uploads.receive(request)
                    finally:
                        desktop.picker.renew(viewer)
                if action == "tabs":
                    return await tab_counts(request, desktop, viewer)
                if action == "microphone":
                    return await desktop.services.microphone(request)
                return await desktop.services.audio(request)
            finally:
                viewer.streams.discard(task)
        if request.method == "GET":
            if action == "current-page":
                return web.json_response({"url": await desktop.current_page_url()})
            if action == "downloads":
                return web.json_response(list(desktop.files.values()))
            if (file := desktop.files.get(action)) is not None:
                name = quote(file["name"], safe="")
                return web.FileResponse(
                    desktop.data / action,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Disposition": f"attachment; filename*=UTF-8''{name}",
                    },
                )
        if request.method == "POST" and action == "restore-window":
            try:
                if await asyncio.wait_for(desktop.restore_window(), 4):
                    return web.Response(status=204)
            except asyncio.TimeoutError:
                pass
            return web.json_response(
                {"error": "Cannot restore the browser window right now."}, status=422
            )
        if request.method == "POST" and action in {
            "history",
            "delete-history",
            "delete-downloads",
            "navigate",
            "restore-page",
            "text",
        }:
            data = await request.json()
            if not isinstance(data, dict):
                raise web.HTTPBadRequest()
            if action == "restore-page":
                desktop.check_viewer(device)
            elif desktop.viewer is not viewer:
                raise web.HTTPConflict()
            if action in {"history", "delete-history", "delete-downloads"}:
                if self.desktop is not desktop or desktop.stopping:
                    raise web.HTTPNotFound()
            if action == "delete-downloads":
                file_id = data.get("id")
                if "id" not in data or (
                    file_id is not None
                    and (not isinstance(file_id, str) or not SESSION_ID.fullmatch(file_id))
                ):
                    raise web.HTTPBadRequest()
                try:
                    desktop.delete_downloads(file_id)
                    return web.Response(status=204)
                except OSError as error:
                    logging.error("Could not delete browser downloads: %s", error)
                    return web.json_response(
                        {"error": "Some downloads could not be deleted. Please try again."},
                        status=422,
                    )
            if action in {"history", "delete-history"}:
                if action == "history":
                    key = "before"
                else:
                    key = "id"
                visit_id = data.get(key)
                if key not in data or (
                    visit_id is not None
                    and (type(visit_id) is not int or not 0 < visit_id <= MAX_VISIT_ID)
                ):
                    raise web.HTTPBadRequest()
                try:
                    if action == "history":
                        return web.json_response(self.history.entries(visit_id))
                    self.history.delete(visit_id)
                    return web.Response(status=204)
                except sqlite3.Error as error:
                    logging.error("Could not access browsing history: %s", error)
                    return web.json_response(
                        {
                            "error": "Browsing history is temporarily unavailable. Please try again later."
                        },
                        status=422,
                    )
            if action == "text":
                try:
                    text = data.get("text")
                    if not isinstance(text, str) or not 1 <= len(text) <= 4096 or "\x00" in text:
                        raise web.HTTPBadRequest()
                    await desktop.services.paste(text, data.get("submit") is True)
                    return web.Response(status=204)
                except (OSError, RuntimeError, asyncio.TimeoutError):
                    return web.json_response(
                        {"error": "Chinese input is temporarily unavailable. Please try again."},
                        status=422,
                    )
            url = data.get("url")
            if not http_url(url):
                raise web.HTTPBadRequest()
            if action == "restore-page":
                opened = await desktop.restore_page(url)
            else:
                opened = await desktop.navigate(url)
            if not opened:
                return web.json_response(
                    {"error": "Page not loaded. Check the remote browser."}, status=422
                )
            return web.Response(status=204)
        raise web.HTTPNotFound()

    async def availability(self, _request):
        desktop = self.desktop
        if self.lock.locked() or (desktop and desktop.viewer is not None):
            state = "busy"
        elif desktop:
            if not desktop.stopping and desktop.healthy():
                state = "idle"
            else:
                state = "unavailable"
        elif (
            self.start_failed
            or not os.access(CHROME, os.X_OK)
            or not all(shutil.which(cmd) for cmd in START_COMMANDS)
        ):
            # A failed launch frees the slot, but only a successful retry proves it works.
            # Manual sign-in is never blocked by this advisory state.
            state = "unavailable"
        else:
            state = "idle"
        return web.json_response({"state": state})

    def summary_state(self):
        if self.lock.locked() or (
            self.workspace is not None and self.workspace.claim_by is not None
        ):
            return "busy"
        desktop = self.desktop
        if desktop is None:
            return "sleeping"
        if desktop.viewer is not None:
            return "busy"
        if not desktop.stopping and desktop.healthy():
            return "idle"
        return "unavailable"

    async def workspace_summary(self, sid):
        state = self.summary_state()
        if state != "idle":
            return web.json_response({"state": state})
        desktop = self.desktop
        idle_since = desktop.idle_since
        url = None
        with contextlib.suppress(asyncio.TimeoutError):
            url = await asyncio.wait_for(desktop.current_page_url(), timeout=1)
        if not self.has_saved_workspace(sid):
            raise web.HTTPNotFound()
        state = self.summary_state()
        # A viewer can connect and leave while Chrome is returning the URL.
        if (
            state != "idle"
            or self.desktop is not desktop
            or desktop.idle_since != idle_since
        ):
            return web.json_response({"state": state if state != "idle" else "busy"})
        # Query strings and fragments can contain account or login tokens.
        if url:
            page = urlsplit(url)._replace(query="", fragment="").geturl()
        else:
            page = None
        return web.json_response({"state": "idle", "tabs": desktop.tab_count, "page": page})

    async def serve(self):
        app = web.Application(client_max_size=12 * 1024)
        app.router.add_get("/availability", self.availability)
        app.router.add_route("*", "/{sid}/{action}", self.request)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        maintenance = None
        site = None
        shutdown = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, shutdown.set)
        try:
            socket = self.runtime / "worker.sock"
            site = web.UnixSite(runner, str(socket))
            await site.start()
            os.chown(socket, -1, self.ipc_group)
            socket.chmod(0o660)
            maintenance = asyncio.create_task(self.maintain())
            await shutdown.wait()
        finally:
            if maintenance is not None:
                maintenance.cancel()
                await asyncio.gather(maintenance, return_exceptions=True)
            if site is not None:
                await site.stop()
            async with self.lock:
                await self.stop_desktop()
            await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(Slot(sys.argv[1]).serve())
