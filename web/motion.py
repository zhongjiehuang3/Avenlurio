"""Video mode for an already-authorized, local Ave display WebSocket.

Keep keyboard/pointer events on the existing viewer. Only this gateway talks
raw RFB to the worker, and only H.264 rectangles cross the public connection.
"""

import asyncio
import contextlib
import logging
import os
import struct
import time

from aiohttp import WSMsgType

PROTOCOL = "ave-video-v1"
VERSION = b"RFB 003.008\n"
RGB0 = struct.pack(">4B3H3B3x", 32, 24, 0, 1, 255, 255, 255, 0, 8, 16)
# Only the gateway on the larger Japan host opts into this profile.
ENHANCED = os.environ.get("AVENLURIO_VIDEO_PROFILE") == "jp"
FPS = 20 if ENHANCED else 12
WINDOW = 7 if ENHANCED else 4
MAX_PIXELS = 1280 * 720


class StreamError(Exception):
    pass


class Reader:
    """Local Xvnc output can be split across arbitrary WebSocket boundaries."""

    def __init__(self, socket):
        self.socket = socket
        self.data = memoryview(b"")

    async def read_into(self, target):
        """Copy directly from each WebSocket message into its final location."""
        while target:
            if not self.data:
                msg = await self.socket.receive()
                if msg.type != WSMsgType.BINARY or not msg.data:
                    raise StreamError("desktop disconnected")
                self.data = memoryview(msg.data)
            n = min(len(self.data), len(target))
            target[:n] = self.data[:n]
            self.data = self.data[n:]
            target = target[n:]

    async def take(self, n):
        chunk = bytearray(n)
        await self.read_into(memoryview(chunk))
        return chunk


def size_for(width, height):
    if min(width, height) < 16 or width * height > MAX_PIXELS or max(width, height) > 4096:
        raise StreamError("unsupported desktop size")
    if ENHANCED:
        # Level 3.0 allows 1620 macroblocks/frame. Keep a bounded queue even on
        # wide or portrait desktops, and avoid rounding up chroma dimensions.
        scale = min(1, 960 / max(width, height), (854 * 480 / (width * height)) ** 0.5)
        while True:
            w, h = (max(2, int(x * scale) & ~1) for x in (width, height))
            if ((w + 15) // 16) * ((h + 15) // 16) <= 1620:
                return w, h
            scale *= 0.99
    scale = min(1, 512 / max(width, height), (480 * 270 / (width * height)) ** 0.5)
    return tuple(max(2, int(x * scale) & ~1) for x in (width, height))


def pointer(message, source, target):
    _, mask, x, y = struct.unpack(">BBHH", message)

    def convert(pos, src, dst):
        return min(src - 1, round(pos * (src - 1) / (dst - 1)))

    return struct.pack(
        ">BBHH", 5, mask, convert(x, source[0], target[0]), convert(y, source[1], target[1])
    )


async def negotiate(reader, client):
    # Pass through the local worker's standard RFB handshake. These bytes
    # cannot be reached until both gateway and worker accept the viewer.
    for expected, reply in ((VERSION, VERSION), (b"\x01\x01", b"\x01"), (bytes(4), b"\x01")):
        if await reader.take(len(expected)) != expected:
            raise StreamError("unexpected desktop handshake")
        await client.send_bytes(expected)
        msg = await client.receive()
        if msg.type != WSMsgType.BINARY or msg.data != reply:
            raise StreamError("unexpected viewer handshake")
        await reader.socket.send_bytes(reply)
    init = await reader.take(24)
    src = struct.unpack_from(">HH", init)
    dst = size_for(*src)
    length = struct.unpack_from(">I", init, 20)[0]
    if length > 4096:
        raise StreamError("invalid display name")
    name = await reader.take(length)
    await client.send_bytes(struct.pack(">HH", *dst) + init[4:] + name)
    await reader.socket.send_bytes(bytes(4) + RGB0)
    await reader.socket.send_bytes(struct.pack(">BBHi", 2, 0, 1, 0))
    return src, dst


async def read_screen(reader, src, pixels=None):
    width, height = src
    await reader.socket.send_bytes(struct.pack(">BB4H", 3, 0, 0, 0, width, height))
    header = await reader.take(4)
    count = struct.unpack_from(">H", header, 2)[0]
    if header[0] or not 1 <= count <= 1024:
        raise StreamError("unexpected framebuffer update")
    if pixels is None:
        pixels = memoryview(bytearray(4 * width * height))
    area = 0
    for _ in range(count):
        x, y, w, h, encoding = struct.unpack(">4Hi", await reader.take(12))
        area += w * h
        if encoding or not w or not h or x + w > width or y + h > height or area > width * height:
            raise StreamError("unexpected framebuffer bounds")
        if w == width:
            start = y * width * 4
            await reader.read_into(pixels[start : start + w * h * 4])
        else:
            for row in range(h):
                start = ((y + row) * width + x) * 4
                await reader.read_into(pixels[start : start + w * 4])
    if area != width * height:
        raise StreamError("incomplete desktop")
    return pixels


async def write_frame(stream, pixels):
    # A single write can leave a second full framebuffer in the pipe transport.
    for start in range(0, len(pixels), 65536):
        stream.write(pixels[start : start + 65536])
        await stream.drain()


async def encoder(src, dst):
    return await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "quiet",
        "-nostdin",
        "-f",
        "rawvideo",
        "-pixel_format",
        "rgb0",
        "-video_size",
        "%dx%d" % src,
        "-framerate",
        str(FPS),
        "-i",
        "pipe:0",
        "-an",
        "-filter_threads",
        "1",
        "-vf",
        "scale=%d:%d:flags=fast_bilinear,format=yuv420p" % dst,
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-preset",
        "superfast" if ENHANCED else "veryfast",
        "-tune",
        "zerolatency",
        "-profile:v",
        "baseline",
        "-level:v",
        "3.0",
        "-b:v",
        "1400k" if ENHANCED else "44k",
        "-maxrate",
        "1800k" if ENHANCED else "48k",
        "-bufsize",
        "320k" if ENHANCED else "24k",
        "-g",
        "40" if ENHANCED else "90",
        "-x264-params",
        "repeat-headers=1:scenecut=0",
        "-map",
        "0:v",
        "-f",
        "tee",
        "[f=h264:flush_packets=1]pipe:1|[f=framecrc:flush_packets=1]pipe:2",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


async def read_packet(proc):
    # framecrc on the second pipe gives us the encoded packet size immediately.
    # Waiting for the next H.264 delimiter would add an entire frame of latency.
    while True:
        line = await proc.stderr.readline()
        if line.startswith(b"#"):
            continue
        fields = line.split(b",")
        if len(fields) < 6 or not fields[4].strip().isdigit():
            raise StreamError("invalid encoder output")
        size = int(fields[4])
        if not 0 < size <= 65536:
            raise StreamError("invalid video packet size")
        return await proc.stdout.readexactly(size)


class Window:
    """Each incremental noVNC request acknowledges one received frame."""

    def __init__(self):
        self.available = asyncio.Event()
        self.started = False
        self.pending = 0

    def request(self):
        if not self.started:
            self.started = True
        elif self.pending:
            self.pending -= 1
        if self.pending < WINDOW:
            self.available.set()

    def sent(self):
        self.pending += 1
        if self.pending >= WINDOW:
            self.available.clear()


async def controls(client, upstream, window, src, dst):
    supported = False
    async for msg in client:
        if msg.type != WSMsgType.BINARY or not msg.data:
            break
        data = msg.data
        kind = data[0]
        if kind == 2 and 4 <= len(data) <= 1028:
            count = int.from_bytes(data[2:4], "big")
            if len(data) != 4 + 4 * count or 50 not in struct.unpack_from(f">{count}i", data, 4):
                raise StreamError("H.264 unavailable")
            supported = True
        elif kind == 3 and len(data) == 10 and supported:
            window.request()
        elif kind == 4 and len(data) == 8:
            await upstream.send_bytes(data)
        elif kind == 5 and len(data) == 6 and data[1] < 128:
            await upstream.send_bytes(pointer(data, src, dst))
        elif kind == 0 and len(data) == 20:
            continue
        else:
            raise StreamError("unexpected viewer message")


async def video(reader, client, window, src, dst):
    await asyncio.wait_for(window.available.wait(), 10)
    # The encoder consumes each frame before returning the corresponding packet.
    pixels = memoryview(bytearray(4 * src[0] * src[1]))
    proc = await encoder(src, dst)
    deadline = time.monotonic()
    try:
        while True:
            await asyncio.wait_for(window.available.wait(), 12)
            await asyncio.sleep(max(0, deadline - time.monotonic()))
            deadline = time.monotonic() + 1 / FPS
            await asyncio.wait_for(read_screen(reader, src, pixels), 4)
            await asyncio.wait_for(write_frame(proc.stdin, pixels), 4)
            payload = await asyncio.wait_for(read_packet(proc), 4)
            header = struct.pack(">BBH4HiII", 0, 0, 1, 0, 0, *dst, 50, len(payload), 0)
            window.sent()
            await asyncio.wait_for(client.send_bytes(header + payload), 4)
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await proc.communicate()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await proc.stdin.wait_closed()


async def serve(upstream, client):
    reader = Reader(upstream)
    tasks = []
    try:
        src, dst = await asyncio.wait_for(negotiate(reader, client), 12)
        window = Window()
        tasks = [
            asyncio.create_task(controls(client, upstream, window, src, dst)),
            asyncio.create_task(video(reader, client, window, src, dst)),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except (
        OSError,
        asyncio.TimeoutError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
        StreamError,
    ) as e:
        logging.warning(
            "Video stream ended (%s)", str(e) if isinstance(e, StreamError) else type(e).__name__
        )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close(drain=False)
    return client
