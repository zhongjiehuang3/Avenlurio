import asyncio
import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from browser import (
    Desktop,
    IDLE_SLEEP_AFTER,
    MemoryPressure,
    PRESSURE_SLEEP_AFTER,
    Slot,
    STALLED_MEMORY_CHECKS,
    Viewer,
    memory_pressure,
)
from chrome_session import ChromeSession, HEADER


class MemoryPressureTests(unittest.TestCase):
    def test_reads_parent_slice_and_excludes_reclaimable_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            (proc / "self").mkdir(parents=True)
            (proc / "self/cgroup").write_text("0::/ave.slice/worker.service\n")
            (proc / "meminfo").write_text("MemAvailable: 524288 kB\n")
            cgroup = root / "cgroup"
            parent = cgroup / "ave.slice"
            child = parent / "worker.service"
            child.mkdir(parents=True)
            (child / "memory.high").write_text("max\n")
            (child / "memory.max").write_text("max\n")
            (parent / "memory.high").write_text("1000000\n")
            (parent / "memory.max").write_text("1200000\n")
            (parent / "memory.current").write_text("950000\n")
            (parent / "memory.stat").write_text("inactive_file 300000\n")
            self.assertEqual(memory_pressure(proc, cgroup), MemoryPressure.NORMAL)
            (parent / "memory.stat").write_text("inactive_file 50000\n")
            self.assertEqual(memory_pressure(proc, cgroup), MemoryPressure.HIGH)
            (parent / "memory.pressure").write_text(
                "full avg10=43.00 avg60=30.00 avg300=12.00 total=123\n"
            )
            self.assertEqual(memory_pressure(proc, cgroup), MemoryPressure.STALLED)


class ReclaimProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_independent_reader_cannot_complete_browser_commands(self):
        session = ChromeSession(Path("."), None, {}, None, Mock())

        async def open_channel(event):
            local, remote = socket.socketpair()
            reader, writer = await asyncio.open_connection(sock=remote)
            receiver = asyncio.create_task(
                session.receive(*await asyncio.open_connection(sock=local))
            )
            self.addAsyncCleanup(asyncio.wait_for, receiver, 1)
            self.addAsyncCleanup(writer.wait_closed)
            self.addCleanup(writer.close)

            def send(data):
                body = json.dumps(data).encode()
                writer.write(HEADER.pack(len(body)) + body)

            async def request():
                (size,) = HEADER.unpack(await asyncio.wait_for(reader.readexactly(HEADER.size), 1))
                return json.loads(await reader.readexactly(size))

            send({"event": event})
            return send, request, writer

        send_reader, read_reader, writer = await open_channel("reader-ready")
        send_main, read_main, _ = await open_channel("ready")
        await asyncio.wait_for(session.ready.wait(), 1)
        reading = asyncio.create_task(session.command("reader"))
        active = asyncio.create_task(session.command("current-page"))
        snapshot, url = await asyncio.gather(read_reader(), read_main())
        self.assertEqual(snapshot["action"], "reader")
        self.assertEqual(url["action"], "current-page")
        send_reader({"event": "visit", "url": "https://unrelated.example/"})
        send_reader({"id": url["id"], "ok": True, "result": "wrong channel"})
        writer.close()
        self.assertIsNone(await reading)
        session.on_event.assert_not_called()
        send_main({"id": url["id"], "ok": True, "result": "https://example.org/"})
        self.assertEqual(await active, "https://example.org/")
        self.assertIsNone(await session.command("reader"))

    async def test_legacy_reply_is_responsive_but_disconnect_is_not(self):
        session = ChromeSession(Path("."), None, {}, None, Mock())
        local, remote = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=remote)
        connection = await asyncio.open_connection(sock=local)
        receiver = asyncio.create_task(session.receive(*connection))

        def send(data):
            body = json.dumps(data).encode()
            writer.write(HEADER.pack(len(body)) + body)

        async def command(action, response):
            task = asyncio.create_task(session.command(action))
            (size,) = HEADER.unpack(await asyncio.wait_for(reader.readexactly(HEADER.size), 1))
            request = json.loads(await reader.readexactly(size))
            self.assertEqual(request["action"], action)
            if response is None:
                writer.close()
            else:
                send({"id": request["id"], **response})
            return await task

        try:
            send({"event": "ready"})
            await asyncio.wait_for(session.ready.wait(), 1)
            reclaim = "reclaim-background-tab"
            legacy = {"ok": True, "result": None}
            self.assertIs(await command(reclaim, legacy), False)
            self.assertIsNone(await command("current-page", legacy))
            self.assertIs(await command(reclaim, {"ok": True, "result": True}), True)
            self.assertIsNone(await command(reclaim, {"ok": False}))
            self.assertIsNone(await command(reclaim, None))
        finally:
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(receiver, 1)


class WorkspaceRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.slot = Slot.__new__(Slot)
        self.slot.lock = asyncio.Lock()
        self.slot.workspace = None
        self.slot.last_memory_recovery = float("-inf")
        self.slot.stop_desktop = AsyncMock()
        self.slot.desktop = self.desktop = Desktop(None, Path(temporary.name), ":81", None, None)
        self.desktop.healthy = Mock(return_value=True)
        self.desktop.chrome = SimpleNamespace(command=AsyncMock(return_value=False))
        self.desktop.viewer = Viewer("a" * 32)
        self.desktop.idle_since = time.monotonic() - IDLE_SLEEP_AFTER - 1

    async def test_disconnected_workspace_sleeps_without_waiting_for_pressure(self):
        with patch("browser.memory_pressure", return_value=MemoryPressure.NORMAL):
            await self.slot.check_workspace()
            self.desktop.chrome.command.assert_not_awaited()
            self.slot.stop_desktop.assert_not_awaited()
            self.desktop.viewer = None
            await self.slot.check_workspace()
        self.desktop.chrome.command.assert_awaited_once_with("downloads-active")
        self.slot.stop_desktop.assert_awaited_once()

    async def test_reconnect_grace_and_faster_sleep_under_pressure(self):
        self.desktop.viewer = None
        self.desktop.idle_since = time.monotonic()
        with patch("browser.memory_pressure", return_value=MemoryPressure.HIGH):
            await self.slot.check_workspace()
        self.desktop.idle_since -= PRESSURE_SLEEP_AFTER + 1
        with patch("browser.memory_pressure", return_value=MemoryPressure.NORMAL):
            await self.slot.check_workspace()
        self.slot.stop_desktop.assert_not_awaited()
        with patch("browser.memory_pressure", return_value=MemoryPressure.HIGH):
            await self.slot.check_workspace()
        self.slot.stop_desktop.assert_awaited_once()

    async def test_sleep_requires_confirmed_idle_downloads_and_no_partial_file(self):
        self.desktop.viewer = None
        with patch("browser.memory_pressure", return_value=MemoryPressure.NORMAL):
            for reply in (None, True):
                self.desktop.chrome.command.return_value = reply
                await self.slot.check_workspace()
            downloads = self.desktop.data / "downloads"
            downloads.mkdir()
            (downloads / "test.crdownload").touch()
            self.desktop.chrome.command.return_value = False
            await self.slot.check_workspace()
        self.slot.stop_desktop.assert_not_awaited()

    async def test_activity_during_download_check_cancels_sleep(self):
        self.desktop.viewer = None
        self.slot.has_saved_workspace = Mock(return_value=True)

        async def activity(_action):
            request = SimpleNamespace(
                method="GET",
                headers={"X-Ave-Device": "a" * 32},
                match_info={"sid": "b" * 32, "action": "view-status"},
            )
            self.assertEqual((await self.slot.request(request)).status, 200)
            return False

        self.desktop.chrome.command.side_effect = activity
        with patch("browser.memory_pressure", return_value=MemoryPressure.NORMAL):
            await self.slot.check_workspace()
        self.slot.stop_desktop.assert_not_awaited()

    async def test_reclaims_background_memory_with_a_connected_viewer(self):
        with patch("browser.memory_pressure", return_value=MemoryPressure.HIGH):
            await self.slot.check_workspace()
        self.desktop.chrome.command.assert_awaited_once_with("reclaim-background-tab")
        self.slot.stop_desktop.assert_not_awaited()

    async def test_recycles_only_a_sustained_unresponsive_workspace_with_no_partial_download(self):
        self.desktop.chrome.command.return_value = None
        downloads = self.desktop.data / "downloads"
        downloads.mkdir()
        partial = downloads / "file.crdownload"
        partial.touch()
        with patch("browser.memory_pressure", return_value=MemoryPressure.STALLED):
            for _ in range(STALLED_MEMORY_CHECKS):
                await self.slot.check_workspace()
            self.slot.stop_desktop.assert_not_awaited()
            partial.unlink()
            await self.slot.check_workspace()
            await self.slot.check_workspace()
        self.slot.stop_desktop.assert_awaited_once()

    async def test_no_discardable_tab_is_a_valid_reply(self):
        with patch("browser.memory_pressure", return_value=MemoryPressure.STALLED):
            for _ in range(STALLED_MEMORY_CHECKS + 1):
                await self.slot.check_workspace()
        self.assertEqual(self.desktop.stalled_memory_checks, 0)
        self.slot.stop_desktop.assert_not_awaited()
