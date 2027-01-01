import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

from dbus_next import Message, Variant

from file_picker import CHOOSER, ROOT
from app import COOKIE, HOST, ORIGIN, Gateway, SessionTicket, workspace_cookie
from browser import Desktop, Slot, Viewer, Workspace, write_json
from browser_options import BrowserOptions
from history import BrowsingHistory
from uploads import CHUNK, TOTAL, Uploads, file_info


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
        slot.uploads = Uploads(slot.state)
        desktop.viewer = Viewer(self.device, uploads=slot.uploads)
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

    def upload_headers(self, device=None):
        ticket = self.gateway.issue_ticket(
            SessionTicket(self.sid, "de", "1", device or self.device), 120
        )
        return {"Host": HOST, "Origin": ORIGIN, "Cookie": f"{COOKIE}={ticket}"}

    async def transfer(self, name, content):
        async with self.client.ws_connect(
            "/api/session/upload?node=de", protocols=("binary",), headers=self.upload_headers()
        ) as ws:
            await ws.send_bytes(json.dumps({"name": name, "size": len(content)}).encode())
            status = await ws.receive_bytes()
            for start in range(0, len(content), CHUNK):
                if status not in (b"ready", b"next"):
                    return status
                await ws.send_bytes(content[start : start + CHUNK])
                status = await ws.receive_bytes()
            if status == b"ready":
                status = await ws.receive_bytes()
            return status

    def open_chooser(self, multiple=False, directory=False):
        picker = self.desktop.picker
        picker.bus = Mock(connected=True)
        picker.handle(
            Message(
                sender=":1.22",
                serial=42,
                path=ROOT,
                interface=CHOOSER,
                member="OpenFile",
                signature="ssa{sv}",
                body=[
                    "",
                    "",
                    {
                        "handle_token": Variant("s", "test"),
                        "multiple": Variant("b", multiple),
                        "directory": Variant("b", directory),
                    },
                ],
            )
        )
        return picker

    async def test_reading_requires_current_viewer_and_server(self):
        command = AsyncMock()
        self.desktop.chrome = Mock(command=command)
        path = "/api/session/reader?node=de"
        self.assertEqual((await self.post(path, {}, cookie=False))[0], 401)
        self.assertEqual((await self.post(path, {}, origin="https://example.org"))[0], 403)
        self.assertEqual((await self.post(path, {}, device="c" * 32))[0], 409)
        self.assertEqual((await self.post("/api/session/reader?node=uk", {}))[0], 401)
        self.assertEqual((await self.post("/api/session/reader", {}))[0], 409)
        command.assert_not_awaited()
        data = {
            "host": "example.org",
            "title": "A <b>title</b>",
            "truncated": False,
            "blocks": [{"kind": "paragraph", "text": "可见文字" * 100}],
        }
        command.return_value = data
        async with self.client.post(path, headers=self.upload_headers(), json={}) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), data)
            self.assertIn(response.headers["Content-Encoding"], {"gzip", "deflate"})
        command.assert_awaited_once_with("reader")
        for invalid in (
            None,
            {**data, "html": "<img>"},
            {**data, "host": "user@example.org"},
            {**data, "blocks": [{"kind": "script", "text": "1"}]},
            {**data, "blocks": [{"kind": "code", "text": "x" * 65536}]},
        ):
            command.return_value = invalid
            self.assertEqual((await self.post(path, {}))[0], 422)

        def reconnect(action):
            self.desktop.viewer = Viewer(self.device)
            return data

        command.side_effect = reconnect
        self.assertEqual((await self.post(path, {}))[0], 409)

    async def test_only_selected_attachments_reach_requesting_chrome(self):
        viewer = self.desktop.viewer
        files = self.slot.uploads
        for name in ("文档.js", "other.txt"):
            self.assertEqual(await self.transfer(name, b"hello"), b"done")
        ids = list(files.files)
        async with self.client.ws_connect(
            "/api/session/tabs?node=de", protocols=("binary",), headers=self.upload_headers()
        ) as ws:
            self.assertEqual(await ws.receive_bytes(timeout=2), b"0")
            picker = self.open_chooser(multiple=True)
            choice = json.loads(await ws.receive_bytes(timeout=2))["picker"]
            self.assertTrue(choice["multiple"])
            self.assertFalse(picker.select(Viewer(self.device), choice["id"], ids))
            self.assertFalse(picker.select(viewer, "stale", ids))
            for selection in (["../workspace.json"], ids * 2, [None], None):
                await ws.send_bytes(json.dumps({"id": choice["id"], "files": selection}).encode())
                self.assertTrue(json.loads(await ws.receive_bytes(timeout=2))["pickerError"])
            picker.bus.send.assert_not_called()
            await ws.send_bytes(json.dumps({"id": choice["id"], "files": ids}).encode())
            self.assertIsNone(json.loads(await ws.receive_bytes(timeout=2))["picker"])
            result = picker.bus.send.call_args.args[0]
            self.assertEqual(result.destination, ":1.22")
            self.assertEqual(
                result.body[1]["uris"].value,
                [(files.directory / item["id"] / item["name"]).as_uri() for item in files.items()],
            )
            self.assertFalse(picker.select(viewer, choice["id"], ids))

    async def test_chooser_cancel_directory_and_stale_files(self):
        viewer = self.desktop.viewer
        files = self.slot.uploads
        picker = self.open_chooser(directory=True)
        await asyncio.sleep(0)
        self.assertIsNone(picker.pending)
        self.assertEqual(picker.bus.send.call_args.args[0].body, [1, {}])
        for name in ("first", "second"):
            self.assertEqual(await self.transfer(name, b"hello"), b"done")
        ids = list(files.files)
        picker = self.open_chooser()
        key = picker.pending.id
        self.assertFalse(picker.select(viewer, key, ids))
        path = files.directory / ids[0] / "first"
        path.unlink()
        path.symlink_to(files.directory / ids[1] / "second")
        self.assertFalse(picker.select(viewer, key, ids[:1]))
        files.delete(None)
        self.assertFalse(picker.select(viewer, key, ids[:1]))
        self.assertTrue(picker.select(viewer, key, []))
        self.assertEqual(picker.bus.send.call_args.args[0].body, [1, {}])
        reconnect = Uploads(self.slot.state)
        self.assertEqual(files.directory, reconnect.directory)
        self.assertFalse(path.exists())
        self.assertEqual(reconnect.items(), [])

    async def test_host_quota_includes_prior_sessions_and_recovers_space(self):
        self.assertEqual(TOTAL, 2147483648)
        root = self.slot.uploads.directory
        folder = root / ("1" * 32)
        folder.mkdir()
        with (folder / "old.bin").open("wb") as file:
            file.truncate(TOTAL - 1)
        partial = root / (".upload-" + "a" * 32)
        partial.write_bytes(b"interrupted")
        files = self.slot.uploads = self.desktop.viewer.uploads = Uploads(self.slot.state)
        self.assertFalse(partial.exists())
        self.assertEqual(await self.transfer("📘.xyz", b"ab"), b"full")
        self.assertEqual(await self.transfer(".env", b"a"), b"done")
        self.assertEqual(files.used, TOTAL)
        self.assertEqual(await self.transfer("second", b"x"), b"full")
        files.delete("1" * 32)
        self.assertEqual(await self.transfer("second", b"x"), b"done")
        self.assertEqual(Uploads(self.slot.state).used, 2)
        self.assertEqual(Uploads(self.slot.cache).used, 0)

    async def test_upload_relay_duplicates_quota_and_clear(self):
        uploads = self.slot.uploads
        body = b"a" * (CHUNK + 300)
        self.assertEqual(await self.transfer("文档.txt", body), b"done")
        self.assertEqual(
            (uploads.directory / uploads.items()[0]["id"] / "文档.txt").read_bytes(), body
        )
        self.assertEqual(await self.transfer("文档.txt", b"second"), b"done")
        self.assertEqual(
            (uploads.directory / uploads.items()[1]["id"] / "文档 (1).txt").read_bytes(),
            b"second",
        )
        self.assertEqual(await self.transfer("empty", b""), b"done")
        self.assertEqual(await self.transfer("fourth", b"4"), b"done")
        self.assertEqual(await self.transfer("fifth", b"5"), b"done")

        async with self.client.get(
            "/api/session/uploads?node=de", headers=self.upload_headers()
        ) as response:
            stored = await response.json()
            self.assertEqual(stored, uploads.items())

        for upload_id, expected_count in [(stored[0]["id"], 4), (None, 0)]:
            status, _ = await self.post(
                "/api/session/delete-uploads?node=de", {"server": 1, "id": upload_id}
            )
            self.assertEqual(status, 204)
            self.assertEqual(len(list(uploads.directory.iterdir())), expected_count)
        # Clearing uploads leaves the browser's downloads intact.
        self.assertEqual(len(self.desktop.files), 2)

    async def test_upload_restrictions_and_abort(self):
        files = self.slot.uploads
        for name, size in (
            ("../../escape", 1),
            ("a\\b", 1),
            ("..", 1),
            ("a\n.txt", 1),
            ("ok", TOTAL + 1),
            ("a", True),
        ):
            with self.assertRaises(ValueError):
                file_info(json.dumps({"name": name, "size": size}).encode())

        for node, headers in [
            ("uk", self.upload_headers()),
            ("de", {**self.upload_headers(), "Origin": "https://example.org"}),
            ("de", self.upload_headers("e" * 32)),
            ("de", {"Origin": ORIGIN}),
        ]:
            with self.assertRaises(WSServerHandshakeError):
                await self.client.ws_connect(
                    "/api/session/upload?node=" + node, headers=headers, protocols=("binary",)
                )

        # Disconnect with one byte outstanding, before the upload can be published.
        async with self.client.ws_connect(
            "/api/session/upload?node=de", headers=self.upload_headers(), protocols=("binary",)
        ) as ws:
            await ws.send_bytes(json.dumps({"name": "cancel", "size": CHUNK + 1}).encode())
            self.assertEqual(await ws.receive_bytes(), b"ready")
            await ws.send_bytes(b"x" * CHUNK)
            self.assertEqual(await ws.receive_bytes(), b"next")
            self.assertEqual(files.items(), [])
            self.assertTrue(files.pending.is_file())

        for _ in range(50):
            if not files.pending:
                break
            await asyncio.sleep(0.01)
        self.assertFalse(list(files.directory.glob(".upload-*")))

    async def test_disconnect_revokes_access_but_preserves_storage_through_reset(self):
        self.desktop.viewer = None

        async def display(request, desktop):
            self.assertEqual(await self.transfer("private.txt", b"test"), b"done")
            return web.Response(status=204)

        with patch("browser.display", display):
            response = await self.slot.request(
                Mock(
                    match_info={"sid": self.sid, "action": "display"},
                    headers={"X-Ave-Device": self.device},
                    method="GET",
                )
            )
        self.assertEqual(response.status, 204)
        self.assertIsNone(self.desktop.viewer)
        self.assertFalse((self.desktop.runtime / "Uploads").exists())
        async with self.client.get(
            "/api/session/uploads?node=de", headers=self.upload_headers()
        ) as res:
            self.assertNotEqual(res.status, 200)
        await self.slot.remove_workspace(self.sid, clear_history=True)
        reopened = Uploads(self.slot.state)
        self.assertEqual(reopened.items(), self.slot.uploads.items())
        (entry,) = reopened.items()
        self.assertEqual((reopened.directory / entry["id"] / "private.txt").read_bytes(), b"test")
        self.assertEqual(len(reopened.selection([entry["id"]], False)), 1)

    async def test_downloads_removes_data_and_updates_file_index(self):
        path = "/api/session/delete-downloads"
        status, _ = await self.post(path, {"server": 1, "id": "invalid"})
        self.assertEqual(status, 400)

        for file_id, expected_ids in (
            (self.first, {self.second}),
            (self.first, {self.second}),
            (None, set()),
        ):
            status, _ = await self.post(path, {"server": 1, "id": file_id})
            self.assertEqual(status, 204)
            self.assertEqual(set(self.desktop.files), expected_ids)
            index = self.desktop.data / "files.json"
            self.assertEqual(set(json.loads(index.read_text())), expected_ids)
            for stored_id in (self.first, self.second):
                self.assertEqual((self.desktop.data / stored_id).exists(), stored_id in expected_ids)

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
