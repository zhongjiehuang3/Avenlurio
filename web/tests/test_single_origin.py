"""Every browser channel must follow the workspace picked at the website ingress."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import COOKIE, HOST, IP_SOURCES, ORIGIN, SERVER_IDS, STREAMS, Gateway, secure_response


class SingleOriginTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_channels_stay_on_the_selected_server(self):
        for node in SERVER_IDS:
            with self.subTest(node=node), tempfile.TemporaryDirectory() as state:
                gateway = Gateway(
                    node,
                    {
                        "session_key": "1" * 64,
                        "salt": "2" * 32,
                        "digest": "3" * 64,
                        "peer_token": "4" * 64,
                    },
                    state=Path(state),
                )
                sid, device = "a" * 32, "b" * 32
                session = gateway.session_response(sid, node, "1", None, device=device)
                self.assertEqual(json.loads(session.body), {"node": node})
                cookie = session.cookies[COOKIE]
                self.assertTrue(cookie["secure"] and cookie["httponly"])
                self.assertFalse(cookie["domain"])
                headers = {"Origin": ORIGIN, "Host": HOST, "Cookie": f"{COOKIE}={cookie.value}"}
                gateway.forward = AsyncMock(side_effect=lambda *args: web.Response(status=204))
                public = web.Application()
                public.on_response_prepare.append(secure_response)
                public.router.add_route("*", "/api/session/{action}", gateway.public)
                async with TestClient(TestServer(public)) as client:
                    for action in STREAMS:
                        url = f"/api/session/{action}?node={node}"
                        response = await client.get(url, headers=headers)
                        self.assertEqual(response.status, 204)
                        self.assertEqual(
                            gateway.forward.await_args.args[1:], (sid, node, "1", action, device)
                        )
                        self.assertIn(
                            f"connect-src 'self' wss://{HOST} {IP_SOURCES};",
                            response.headers["Content-Security-Policy"],
                        )
                        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
                        for change, status in (
                            ({"Host": "other.example.org"}, 404),
                            ({"Origin": "https://other.example.org"}, 403),
                            ({"Cookie": ""}, 401),
                        ):
                            self.assertEqual(
                                (await client.get(url, headers=headers | change)).status, status
                            )
                        other = next(n for n in SERVER_IDS if n != node)
                        response = await client.get(
                            f"/api/session/{action}?node={other}", headers=headers
                        )
                        self.assertEqual(response.status, 401)
                    self.assertEqual(gateway.forward.await_count, len(STREAMS))
