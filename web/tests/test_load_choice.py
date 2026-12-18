"""Automatic placement checks without opening a real browser."""

import json
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import app


class LoadChoiceTests(unittest.IsolatedAsyncioTestCase):
    def choose(self, de, uk, age=0):
        sample = {"at": time.time() - age, "node": 2, "scores": {"1": de, "2": uk}}
        path = Mock()
        path.read_bytes.return_value = json.dumps(sample).encode()
        return app.automatic_server("uk", path)

    def test_choose(self):
        self.assertEqual(self.choose(21, 50), "de")
        self.assertEqual(self.choose(44, 40), "de")
        self.assertEqual(self.choose(62, 40), "uk")
        self.assertEqual(self.choose(100, 56), "uk")

    def test_bad_or_expired(self):
        self.assertEqual(self.choose(None, 60), "uk")
        self.assertEqual(self.choose(20, 60, 27), "uk")
        self.assertEqual(self.choose(20, 60, -10), "uk")
        path = Mock()
        path.read_bytes.side_effect = FileNotFoundError()
        self.assertEqual(app.automatic_server("de", path), "de")

    async def test_overflow(self):
        for first in (409, 503):
            gateway = app.Gateway.__new__(app.Gateway)
            gateway.node, gateway.peer, gateway.next_node = "uk", "de", "uk"
            gateway.start_on = AsyncMock(side_effect=[(first, {}), (200, {"node": "uk"})])
            with patch("app.automatic_server", return_value="de"):
                result = await gateway.coordinate("a" * 32)
            self.assertEqual(result, (200, {"node": "uk"}))
            self.assertEqual([c.args[0] for c in gateway.start_on.await_args_list], ["de", "uk"])
