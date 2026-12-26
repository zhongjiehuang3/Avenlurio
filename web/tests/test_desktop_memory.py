import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from desktop import DesktopServices, stop_process


class ProcessCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_collects_pipe_error_even_when_process_already_exited(self):
        stdin = SimpleNamespace(close=Mock(), wait_closed=AsyncMock(side_effect=BrokenPipeError))
        await stop_process(SimpleNamespace(returncode=1, stdin=stdin))
        stdin.close.assert_called_once()
        stdin.wait_closed.assert_awaited_once()

    async def test_disconnecting_display_cannot_abandon_voice_cleanup(self):
        for slot in ("audio_task", "microphone_task"):
            with self.subTest(slot=slot):
                service = DesktopServices.__new__(DesktopServices)
                service.retiring = set()
                service.audio_task = service.microphone_task = None
                service.clipboard = service.sound = service.bus = None
                ws = SimpleNamespace(prepared=True, close=AsyncMock())
                child = object()
                draining, release = asyncio.Event(), asyncio.Event()

                async def drain(process):
                    if process is child:
                        draining.set()
                        await release.wait()

                with patch("desktop.stop_process", side_effect=drain):
                    handler = asyncio.create_task(service.finish_voice(slot, ws, child))
                    await asyncio.wait_for(draining.wait(), 1)
                    handler.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await handler
                    cleanup = getattr(service, slot)
                    self.assertFalse(cleanup.done())
                    shutdown = asyncio.create_task(service.stop())
                    await asyncio.sleep(0)
                    self.assertFalse(shutdown.done())
                    release.set()
                    await asyncio.wait_for(shutdown, 1)
                    self.assertFalse(cleanup.cancelled())
                    self.assertFalse(service.retiring)
                    ws.close.assert_awaited_once_with(drain=False)
