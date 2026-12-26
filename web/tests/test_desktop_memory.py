import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import WSCloseCode, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from desktop import DesktopServices, stop_process


class MicrophoneTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_receipt_tracks_pcm_writes_and_rejects_invalid_frame_sizes(self):
        service = DesktopServices.__new__(DesktopServices)
        service.retiring = set()
        service.microphone_task = None
        service.ensure_sound = AsyncMock()
        pipe = Mock()
        pipe.transport.get_extra_info.return_value = None
        pipe.drain = AsyncMock()
        pipe.wait_closed = AsyncMock()
        service.spawn = AsyncMock(return_value=SimpleNamespace(stdin=pipe, returncode=0))
        app = web.Application()
        app.router.add_get("/mic", service.microphone)
        async with TestClient(TestServer(app)) as client:
            async with client.ws_connect("/mic", protocols=("binary",)) as ws:
                await ws.send_bytes(bytes(640))
                self.assertEqual(await ws.receive_bytes(timeout=1), b"\x01")
                self.assertEqual(await ws.receive_bytes(timeout=1), b"\x02\x00\x00\x00\x01")
                await ws.send_bytes(bytes(320))
                await asyncio.sleep(0.55)
                await ws.send_bytes(bytes(320))
                self.assertEqual(await ws.receive_bytes(timeout=1), b"\x02\x00\x00\x00\x03")
                await ws.send_bytes(bytes(319))
                close = await ws.receive(timeout=1)
                self.assertEqual(close.type, WSMsgType.CLOSE)
                self.assertEqual(close.data, WSCloseCode.UNSUPPORTED_DATA)
        self.assertEqual([len(c.args[0]) for c in pipe.write.call_args_list], [640, 320, 320])
        self.assertEqual(pipe.drain.await_count, 3)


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
