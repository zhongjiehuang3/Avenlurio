import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from browser import Slot
from browser_options import BrowserOptions


class AvailabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.slot = slot = Slot.__new__(Slot)
        slot.state = slot.cache = slot.runtime = Path(tmp.name)
        slot.workspace_file = slot.state / "workspace.json"
        slot.history = slot.workspace = slot.desktop = None
        slot.display_name = ":94"
        slot.start_failed = False
        slot.lock = asyncio.Lock()

    async def state(self):
        return json.loads((await self.slot.availability(None)).text)["state"]

    @patch("browser.os.access", return_value=True)
    async def test_missing_audio_command(self, _access):
        with patch(
            "browser.shutil.which", side_effect=lambda cmd: None if cmd == "pulseaudio" else cmd
        ):
            self.assertEqual(await self.state(), "unavailable")

    async def test_lock_viewer_and_dead_desktop(self):
        async with self.slot.lock:
            self.assertEqual(await self.state(), "busy")
        desktop = self.slot.desktop = SimpleNamespace(
            viewer=object(), stopping=False, healthy=lambda: False
        )
        self.assertEqual(await self.state(), "busy")
        desktop.viewer = None
        self.assertEqual(await self.state(), "unavailable")

    @patch("browser.shutil.which", return_value="/bin/mock")
    @patch("browser.os.access", return_value=True)
    async def test_failed_launch_does_not_advertise_idle_until_retry_succeeds(
        self, _access, _which
    ):
        self.assertEqual(await self.state(), "idle")
        sid = "a" * 32
        with patch("browser.Desktop") as desktop:
            instance = desktop.return_value
            instance.viewer = None
            instance.stopping = False
            instance.healthy = Mock(return_value=True)
            instance.start = AsyncMock(side_effect=[RuntimeError("startup failed"), None])
            instance.stop = AsyncMock()
            with self.assertLogs(level="ERROR"), self.assertRaises(web.HTTPServiceUnavailable):
                await self.slot.start(sid, BrowserOptions())
            self.assertEqual(await self.state(), "unavailable")
            await self.slot.start(sid, BrowserOptions())
            self.assertEqual(await self.state(), "idle")
            await self.slot.stop_desktop()
            self.assertEqual(await self.state(), "idle")


class PeerAvailabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_japan_retries_peer_transport_error(self):
        from app import Gateway, ORIGIN

        peer_url = f"{ORIGIN}/api/server-availability?scope=local"
        client = Mock()
        context = AsyncMock()
        context.__aenter__.return_value = SimpleNamespace(
            status=200, json=AsyncMock(return_value={"state": "busy"})
        )
        client.get.side_effect = [asyncio.TimeoutError(), context]
        japan_gateway = SimpleNamespace(node="jp")
        self.assertEqual(
            await Gateway.read_availability(japan_gateway, client, peer_url), "busy"
        )
        self.assertEqual(client.get.call_count, 2)

        for node, target in [("uk", peer_url), ("jp", "http://localhost/availability")]:
            client.get.reset_mock()
            client.get.side_effect = asyncio.TimeoutError()
            state = await Gateway.read_availability(SimpleNamespace(node=node), client, target)
            self.assertEqual(state, "unavailable")
            client.get.assert_called_once()

    async def test_explicit_unavailable_response_is_never_retried_or_hidden(self):
        from app import Gateway, ORIGIN

        client = Mock()
        context = AsyncMock()
        context.__aenter__.return_value = SimpleNamespace(
            status=200, json=AsyncMock(return_value={"state": "unavailable"})
        )
        client.get.return_value = context
        result = await Gateway.read_availability(
            SimpleNamespace(node="jp"), client, f"{ORIGIN}/api/server-availability?scope=local"
        )
        self.assertEqual(result, "unavailable")
        client.get.assert_called_once()
