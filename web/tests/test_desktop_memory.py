import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from desktop import DesktopServices, stop_process


class ProcessCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_pipe_error_even_when_process_already_exited(self):
        stdin = SimpleNamespace(close=Mock(), wait_closed=AsyncMock(side_effect=BrokenPipeError))
        await stop_process(SimpleNamespace(returncode=1, stdin=stdin))
        stdin.close.assert_called_once()
        stdin.wait_closed.assert_awaited_once()


class InputMethodTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.services = DesktopServices(root, root, {})
        self.services.spawn = AsyncMock(return_value=SimpleNamespace(returncode=None))
        self.services.command = AsyncMock()

    async def test_status_queries_do_not_start_fcitx(self):
        self.assertFalse(await self.services.input_method(False))
        self.services.spawn.assert_not_awaited()
        self.services.command.assert_not_awaited()

    async def test_toggle_waits_for_readiness_and_releases_the_process(self):
        self.services.command.side_effect = [b"0", b"1", b"", b"2", b"2", b"2", b""]
        with patch("desktop.stop_process", new_callable=AsyncMock) as stop:
            self.assertTrue(await self.services.input_method(True))
            self.assertTrue(await self.services.input_method(False))
            self.assertFalse(await self.services.input_method(True))
            self.assertFalse(await self.services.input_method(False))
            stop.assert_awaited_once_with(self.services.spawn.return_value)
        self.services.spawn.assert_awaited_once()
        self.assertIn(call("fcitx5-remote", "-o"), self.services.command.await_args_list)
        self.assertIn(call("fcitx5-remote", "-c"), self.services.command.await_args_list)

    async def test_failed_launch_can_be_retried(self):
        first = SimpleNamespace(returncode=1, stdin=None)
        second = SimpleNamespace(returncode=None)
        self.services.spawn.side_effect = [first, second]
        self.services.command.return_value = b"2"
        with self.assertRaises(RuntimeError):
            await self.services.input_method(True)
        toggled, queried = await asyncio.gather(
            self.services.input_method(True),
            self.services.input_method(False),
        )
        self.assertTrue(toggled and queried)
        self.assertEqual(self.services.spawn.await_count, 2)
