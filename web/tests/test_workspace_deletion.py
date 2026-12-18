import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import COOKIE, ORIGIN, Gateway, SessionTicket, workspace_cookie
from browser import Desktop, Slot, Viewer, Workspace, write_json
from browser_options import BrowserOptions
from history import BrowsingHistory


class WorkspaceDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state = Path(temporary.name)
        self.sid = "a" * 32
        self.device = "b" * 32
        slot = self.slot = Slot.__new__(Slot)
        slot.state = state / "state"
        slot.runtime = state / "runtime"
        slot.cache = state / "cache"
        for area in (slot.state, slot.runtime, slot.cache):
            (area / self.sid).mkdir(parents=True)
        slot.history = BrowsingHistory(slot.state / "history.sqlite3")
        slot.workspace_file = slot.state / "workspace.json"
        slot.save(Workspace(self.sid, BrowserOptions()))
        slot.lock = asyncio.Lock()
        desktop = self.desktop = slot.desktop = Desktop(
            slot.runtime / self.sid,
            slot.state / self.sid,
            ":81",
            slot.history,
            slot.workspace.options,
        )
        self.history_url = "https://example.org/saved"
        slot.history.record(self.history_url)
        desktop.viewer = Viewer(self.device)
        desktop.healthy = Mock(return_value=True)
        desktop.stop = AsyncMock()
        self.first, self.second = "1" * 32, "2" * 32
        for file_id in (self.first, self.second):
            file = desktop.data / file_id
            file.write_bytes(b"download")
            desktop.files[file_id] = {
                "id": file_id,
                "name": f"{file_id[0]}.txt",
                "size": file.stat().st_size,
            }
        write_json(desktop.data / "files.json", desktop.files)
        (desktop.data / "profile").mkdir()
        (desktop.data / "profile" / "Preferences").write_text("{}", encoding="utf-8")

        worker = web.Application()
        worker.router.add_route("*", "/{sid}/{action}", slot.request)
        upstream = TestClient(TestServer(worker))
        await upstream.start_server()
        self.addAsyncCleanup(upstream.close)
        gateway = self.gateway = Gateway(
            "de",
            {"session_key": "1" * 64, "salt": "2" * 32, "digest": "3" * 64, "peer_token": "4" * 32},
            state=state,
        )
        gateway.destination = lambda sid, node, slot, action, device: (
            upstream.session,
            upstream.make_url(f"/{sid}/{action}"),
            {"X-Ave-Device": device},
        )
        public = web.Application()
        public.router.add_post("/api/clear-workspace", gateway.clear_workspace)
        public.router.add_route("*", "/api/session/{action}", gateway.public)
        self.client = TestClient(TestServer(public))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post(self, path, data, *, device=None, origin=ORIGIN, cookie=True):
        ticket = self.gateway.issue_ticket(
            SessionTicket(self.sid, "de", "1", device or self.device), 120
        )
        async with self.client.post(
            path, json=data, headers={"Origin": origin}, cookies={COOKIE: ticket} if cookie else {}
        ) as response:
            return response.status, response.cookies

    async def test_downloads_removes_data_and_updates_file_index(self):
        path = "/api/session/delete-downloads"
        status, _ = await self.post(path, {"server": 1, "id": "invalid"})
        self.assertEqual(status, 400)

        for file_id, expected in (
            (self.first, {self.second}),
            (self.first, {self.second}),
            (None, set()),
        ):
            status, _ = await self.post(path, {"server": 1, "id": file_id})
            self.assertEqual(status, 204)
            self.assertEqual(set(self.desktop.files), expected)
            index = self.desktop.data / "files.json"
            self.assertEqual(set(json.loads(index.read_text())), expected)
            for stored_id in (self.first, self.second):
                self.assertEqual((self.desktop.data / stored_id).exists(), stored_id in expected)
        self.assertEqual(self.slot.history.entries(None)["entries"][0]["url"], self.history_url)
        self.assertTrue((self.desktop.data / "profile").is_dir())

    async def test_file_index_write_failure_can_be_retried(self):
        path = "/api/session/delete-downloads"
        data = {"server": 1, "id": self.first}
        with patch("browser.write_json", side_effect=OSError("index unavailable")):
            status, _ = await self.post(path, data)
        self.assertEqual(status, 422)
        self.assertFalse((self.desktop.data / self.first).exists())
        self.assertNotIn(self.first, self.desktop.files)
        status, _ = await self.post(path, data)
        self.assertEqual(status, 204)
        index = self.desktop.data / "files.json"
        self.assertEqual(set(json.loads(index.read_text())), {self.second})

    async def test_delete_requires_same_server_and_controlling_session(self):
        paths = (
            "/api/clear-workspace",
            "/api/session/delete-downloads",
            "/api/session/delete-history",
        )
        for path in paths:
            for changes, expected in (
                ({"cookie": False}, 401),
                ({"origin": "https://example.org"}, 403),
                ({"device": "c" * 32}, 409),
            ):
                status, _ = await self.post(path, {"server": 1, "id": None}, **changes)
                self.assertEqual(status, expected)
            status, _ = await self.post(path, {"server": 2, "id": None})
            self.assertEqual(status, 409)
        self.gateway.revoke_devices([self.device])
        status, _ = await self.post("/api/clear-workspace", {"server": 1})
        self.assertEqual(status, 401)
        self.assertEqual(self.slot.history.entries(None)["entries"][0]["url"], self.history_url)
        self.assertTrue((self.desktop.data / self.first).is_file())
        self.desktop.stop.assert_not_awaited()

    async def test_full_deletion_compacts_history_and_stale_retries_preserve_new_workspace(self):
        slot = self.slot
        other = slot.state / ("c" * 32)
        other.mkdir()
        for number in range(250):
            slot.history.record(f"https://example.org/{number}/" + "x" * 130)
        size = slot.history.path.stat().st_size
        status, cookies = await self.post("/api/clear-workspace", {"server": 1})
        self.assertEqual(status, 204)
        self.assertEqual(cookies[COOKIE]["max-age"], "0")
        self.assertEqual(cookies[workspace_cookie("de")]["max-age"], "0")
        self.assertNotIn(workspace_cookie("uk"), cookies)
        self.desktop.stop.assert_awaited_once()
        for area in (slot.state, slot.runtime, slot.cache):
            self.assertFalse((area / self.sid).exists())
        self.assertFalse(slot.workspace_file.exists())
        self.assertEqual(slot.history.entries(None)["entries"], [])
        self.assertLess(slot.history.path.stat().st_size, size)
        self.assertTrue(other.is_dir())

        slot.save(Workspace(other.name, BrowserOptions()))
        slot.history.record(self.history_url)
        status, _ = await self.post("/api/clear-workspace", {"server": 1})
        self.assertEqual(status, 204)
        self.assertEqual(slot.workspace.sid, other.name)
        self.assertEqual(slot.history.entries(None)["entries"][0]["url"], self.history_url)
