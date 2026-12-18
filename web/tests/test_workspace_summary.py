import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import COOKIE, Gateway, SessionTicket
from browser import Slot, Workspace
from browser_options import BrowserOptions


class WorkspaceSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.sid = "a" * 32
        self.device = "b" * 32
        self.slot = Slot.__new__(Slot)
        self.slot.workspace = Workspace(self.sid, BrowserOptions())
        self.slot.lock = asyncio.Lock()
        self.slot.desktop = SimpleNamespace(
            viewer=None,
            stopping=False,
            healthy=Mock(return_value=True),
            tab_count=2,
            idle_since=42,
            current_page_url=AsyncMock(
                return_value="https://example.org/news?login=secret#account"
            ),
        )
        worker = web.Application()
        worker.router.add_get("/{sid}/{action}", self.slot.request)
        upstream = TestClient(TestServer(worker))
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)
        gateway = self.gateway = Gateway(
            "uk",
            {"session_key": "1" * 64, "salt": "2" * 32, "digest": "3" * 64, "peer_token": "4" * 64},
            state=Path(temporary.name),
        )
        gateway.destination = lambda sid, node, slot, action, device: (
            upstream.session,
            upstream.make_url(f"/{sid}/{action}"),
            {"X-Ave-Device": device},
        )
        public = web.Application()
        public.router.add_get("/api/session/{action}", gateway.public)
        self.client = TestClient(TestServer(public))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.ticket = gateway.issue_ticket(SessionTicket(self.sid, "uk", "1", self.device), 120)

    async def summary(self, node="uk"):
        return await self.client.get(
            "/api/session/summary", params={"node": node}, cookies={COOKIE: self.ticket}
        )

    async def test_authentication_and_requested_node_are_required(self):
        async with await self.client.get("/api/session/summary?node=uk") as response:
            self.assertEqual(response.status, 401)
        async with await self.summary("de") as response:
            self.assertEqual(response.status, 401)
        self.gateway.revoke_devices([self.device])
        async with await self.summary() as response:
            self.assertEqual(response.status, 401)
        self.slot.desktop.current_page_url.assert_not_awaited()

    async def test_idle_summary_keeps_session_idle_and_omits_query_and_fragment(self):
        async with await self.summary() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(
                await response.json(),
                {
                    "state": "idle",
                    "tabs": 2,
                    "page": "https://example.org/news",
                },
            )
        self.assertEqual(self.slot.desktop.idle_since, 42)
        self.assertIsNone(self.slot.desktop.viewer)

    async def test_busy_and_sleeping_workspaces_are_not_read_or_awakened(self):
        desktop = self.slot.desktop
        desktop.viewer = SimpleNamespace(device="c" * 32)
        async with await self.summary() as response:
            self.assertEqual(await response.json(), {"state": "busy"})
        desktop.current_page_url.assert_not_awaited()
        self.slot.desktop = None
        async with await self.summary() as response:
            self.assertEqual(await response.json(), {"state": "sleeping"})
        self.assertIsNone(self.slot.desktop)

    async def test_viewer_that_opens_during_read_prevents_metadata_delivery(self):
        async def open_viewer():
            self.slot.desktop.viewer = SimpleNamespace(device=self.device)
            return "https://example.org/private"

        self.slot.desktop.current_page_url.side_effect = open_viewer
        async with await self.summary() as response:
            self.assertEqual(await response.json(), {"state": "busy"})

    async def test_replaced_or_expired_workspace_is_not_read(self):
        self.slot.workspace = Workspace(self.sid, BrowserOptions(), claim_by=time.time() - 5)
        async with await self.summary() as response:
            self.assertEqual(response.status, 404)
        self.slot.desktop.current_page_url.assert_not_awaited()
