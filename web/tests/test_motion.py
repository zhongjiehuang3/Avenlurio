import asyncio
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType

import motion


class Socket:
    def __init__(self, *messages):
        self.messages = iter(messages)
        self.send_bytes = AsyncMock()

    def __aiter__(self):
        return self

    async def __anext__(self):
        chunk = next(self.messages, None)
        if chunk is None:
            raise StopAsyncIteration
        return SimpleNamespace(type=WSMsgType.BINARY, data=chunk)

    receive = __anext__


class VideoTests(unittest.IsolatedAsyncioTestCase):
    def test_even_size_and_pointer_edges(self):
        for src in [(717, 321), (854, 480), (500, 795)]:
            dst = motion.size_for(*src)
            self.assertLessEqual(max(dst), 512)
            self.assertTrue(all(x % 2 == 0 for x in dst))
            event = struct.pack(">BBHH", 5, 1, dst[0] - 1, dst[1] - 1)
            self.assertEqual(
                motion.pointer(event, src, dst), struct.pack(">BBHH", 5, 1, src[0] - 1, src[1] - 1)
            )
        with self.assertRaises(motion.StreamError):
            motion.size_for(4096, 4096)

    def test_no_unbounded_capture_while_client_stalls(self):
        window = motion.Window()
        self.assertFalse(window.available.is_set())
        window.request()
        for _ in range(motion.WINDOW):
            self.assertTrue(window.available.is_set())
            window.sent()
        self.assertFalse(window.available.is_set())
        window.request()
        self.assertTrue(window.available.is_set())
        window.sent()
        self.assertFalse(window.available.is_set())

    async def test_handshake_and_split_update(self):
        init = struct.pack(">HH", 640, 360) + motion.RGB0 + struct.pack(">I", 3) + b"ave"
        upstream = Socket(motion.VERSION + b"\1\1" + bytes(4) + init)
        client = Socket(motion.VERSION, b"\1", b"\1")
        src, dst = await motion.negotiate(motion.Reader(upstream), client)
        self.assertEqual(src, (640, 360))
        self.assertEqual(dst, motion.size_for(*src))
        client.send_bytes.assert_called_with(struct.pack(">HH", *dst) + init[4:])
        pixels = b"abcd" * 32
        frame = struct.pack(">BBH4Hi", 0, 0, 1, 0, 0, 8, 4, 0) + pixels
        stream = motion.Reader(Socket(frame[:7], frame[7:19], frame[19:]))
        self.assertEqual(await motion.read_screen(stream, (8, 4)), pixels)

    async def test_reuse_frame_for_split_rows_and_consecutive_updates(self):
        first = (
            struct.pack(">BBH", 0, 0, 2)
            + struct.pack(">4Hi", 0, 0, 1, 2, 0)
            + b"aaaacccc"
            + struct.pack(">4Hi", 1, 0, 1, 2, 0)
            + b"bbbbdddd"
        )
        second = struct.pack(">BBH4Hi", 0, 0, 1, 0, 0, 2, 2, 0) + b"abcd" * 4
        data = first + second
        reader = motion.Reader(Socket(*(data[i : i + 7] for i in range(0, len(data), 7))))
        pixels = memoryview(bytearray(16))
        for expected in (b"aaaabbbbccccdddd", b"abcd" * 4):
            self.assertIs(await motion.read_screen(reader, (2, 2), pixels), pixels)
            self.assertEqual(pixels, expected)

    async def test_incomplete_frame_never_reaches_encoder(self):
        data = struct.pack(">BBH4Hi", 0, 0, 1, 0, 0, 2, 1, 0) + bytes(8)
        with self.assertRaises(motion.StreamError):
            await motion.read_screen(motion.Reader(Socket(data)), (2, 2), memoryview(bytearray(16)))

    async def test_encoder_writes_bounded_slices_of_one_buffer(self):
        chunks = []
        stream = SimpleNamespace(write=chunks.append, drain=AsyncMock())
        pixels = memoryview(bytearray(854 * 480 * 4))
        await motion.write_frame(stream, pixels)
        self.assertEqual(len(chunks), stream.drain.await_count)
        self.assertEqual(sum(map(len, chunks)), len(pixels))
        self.assertTrue(all(chunk.obj is pixels.obj and len(chunk) <= 65536 for chunk in chunks))

    async def test_no_unsupported_control_forwarded(self):
        for msg in (
            b"\3" + bytes(9),
            b"\2\0\0\1" + bytes(4),
            b"\6" + bytes(7),
            b"\5\xff" + bytes(4),
        ):
            upstream = Socket()
            with self.assertRaises(motion.StreamError):
                await motion.controls(
                    Socket(msg), upstream, motion.Window(), (640, 360), (480, 270)
                )
            upstream.send_bytes.assert_not_called()

    async def test_encoder_packet_boundaries(self):
        proc = SimpleNamespace(stdout=asyncio.StreamReader(), stderr=asyncio.StreamReader())
        proc.stderr.feed_data(b"#tb 0: 1/12\n0, 0, 0, 1, 4, 0xff\n0, 1, 1, 1, 999999, 0\n")
        proc.stdout.feed_data(b"abcd123")
        self.assertEqual(await motion.read_packet(proc), b"abcd")
        with self.assertRaises(motion.StreamError):
            await motion.read_packet(proc)
