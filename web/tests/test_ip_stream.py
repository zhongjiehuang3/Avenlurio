"""One-time IP connections cannot authenticate other channels or workspaces."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import (
    COOKIE,
    GRANT_LIMIT,
    HOST,
    NODES,
    ORIGIN,
    SERVER_IDS,
    STREAMS,
    Gateway,
    SessionTicket,
    secure_response,
)


class IPStreamTests(unittest.IsolatedAsyncioTestCase):
    async def setup_node(self, node):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        gateway = self.g = Gateway(
            node,
            {"session_key": "1" * 64, "salt": "2" * 32, "digest": "3" * 64, "peer_token": "4" * 64},
            state=Path(state.name),
        )
        self.ticket = SessionTicket("a" * 32, node, "1", "b" * 32)
        session = gateway.session_response("a" * 32, node, "1", None, device=self.ticket.device)
        self.headers = {
            "Host": HOST,
            "Origin": ORIGIN,
            "Cookie": f"{COOKIE}={session.cookies[COOKIE].value}; __Host-zh-node={SERVER_IDS[node]}",
        }
        self.url = f"/api/stream-tickets?node={node}"
        gateway.forward = AsyncMock(side_effect=lambda *args: web.Response(status=204))
        app = web.Application()
        app.on_response_prepare.append(secure_response)
        app.router.add_get("/ave-stream/{action}", gateway.ip_stream, allow_head=False)
        app.router.add_post("/api/stream-tickets", gateway.stream_tickets)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def use(self, action, token, proto="binary", **changes):
        headers = {
            "Origin": ORIGIN,
            "Host": NODES[self.g.node],
            "Upgrade": "websocket",
            "Sec-WebSocket-Protocol": f"{proto}, ave-ticket.{token}",
        } | changes
        return (await self.client.get(f"/ave-stream/{action}", headers=headers)).status

    async def test_all_channels_across_nodes_including_video_and_replay(self):
        for node in SERVER_IDS:
            await self.setup_node(node)
            response = await self.client.post(self.url, headers=self.headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            issued = await response.json()
            self.assertEqual(issued["node"], node)
            self.assertEqual(set(issued["tickets"]), STREAMS)
            for action, token in issued["tickets"].items():
                self.assertEqual(await self.use(action, token), 204)
                self.assertEqual(
                    self.g.forward.await_args.args[1:],
                    (self.ticket.sid, node, "1", action, self.ticket.device),
                )
                self.assertEqual(await self.use(action, token), 401)
            token = self.g.issue_stream_grants(self.ticket)["tickets"]["display"]
            self.assertEqual(await self.use("display", token, "ave-video-v1"), 204)

    async def test_issuance_requires_matching_pin_domain_origin_and_session(self):
        await self.setup_node("jp")
        for change, status in [
            ({"Host": NODES["jp"]}, 404),
            ({"Origin": "https://example.org"}, 403),
            ({"Cookie": "__Host-zh-node=4"}, 401),
            ({"Cookie": self.headers["Cookie"].split(";")[0]}, 409),
            ({"Cookie": self.headers["Cookie"][:-1] + "1"}, 409),
        ]:
            res = await self.client.post(self.url, headers=self.headers | change)
            self.assertEqual(res.status, status)
        self.assertFalse(self.g.stream_grants)

    async def test_reject_wrong_origin_host_path_protocol_and_channel(self):
        await self.setup_node("jp")
        token = self.g.issue_stream_grants(self.ticket)["tickets"]["tabs"]
        self.assertEqual(await self.use("tabs", token, Host=NODES["de"]), 404)
        self.assertEqual(await self.use("tabs", token, Host=HOST), 404)
        self.assertEqual(await self.use("tabs", token, Origin="https://example.com"), 403)
        self.assertEqual(await self.use("tabs", token, "ave-video-v1"), 401)
        self.assertEqual(await self.use("tabs?node=jp", token), 404)
        self.assertEqual(await self.use("upload", token), 404)
        self.assertEqual(await self.use("display", token), 401)
        self.assertEqual(await self.use("tabs", token), 401)
        self.g.forward.assert_not_called()

    async def test_expiration_revocation_and_bounded_storage(self):
        await self.setup_node("uk")
        for _ in range(GRANT_LIMIT):
            tokens = self.g.issue_stream_grants(self.ticket)["tickets"]
        self.assertLessEqual(len(self.g.stream_grants), GRANT_LIMIT)
        self.g.stream_grants[tokens["audio"]] = (0, self.ticket, "audio")
        self.assertEqual(await self.use("audio", tokens["audio"]), 401)
        self.g.revoke_devices([self.ticket.device])
        self.assertFalse(self.g.stream_grants)
        self.assertEqual(await self.use("display", tokens["display"]), 401)
        self.assertEqual((await self.client.post(self.url, headers=self.headers)).status, 401)
        self.g.forward.assert_not_called()
