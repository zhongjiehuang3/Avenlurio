import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from desktop import DesktopServices, stop_process


class ProcessCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_pipe_error_even_when_process_already_exited(self):
        stdin = SimpleNamespace(close=Mock(), wait_closed=AsyncMock(side_effect=BrokenPipeError))
        await stop_process(SimpleNamespace(returncode=1, stdin=stdin))
        stdin.close.assert_called_once()
        stdin.wait_closed.assert_awaited_once()
