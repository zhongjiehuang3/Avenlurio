"""Bounded file transfer for the device controlling one remote display."""

import asyncio
import contextlib
import json
import os
import secrets
import unicodedata
from pathlib import Path

from aiohttp import WSMsgType, web

TOTAL = 32 * 1024 * 1024
COUNT = 4
CHUNK = 256 * 1024


def file_info(payload):
    if len(payload) > 1024:
        raise ValueError
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        raise ValueError
    name = unicodedata.normalize("NFC", data["name"]).strip()
    size = data.get("size")
    if (
        type(size) is not int
        or not 0 <= size <= TOTAL
        or not name
        or name.startswith(".")
        or len(name.encode()) > 225
        or any(c in "/\\" or unicodedata.category(c) in ("Cc", "Cf") for c in name)
    ):
        raise ValueError
    return name, size


class Uploads:
    def __init__(self, runtime):
        self.directory = runtime / "Uploads"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink():
            raise RuntimeError("Unsafe upload directory")
        self.files = {}
        self.pending = None
        self.task = None

    def items(self):
        return list(self.files.values())

    def clear(self):
        if self.task:
            self.task.cancel()
        if self.pending:
            self.pending.unlink(missing_ok=True)
        for key in list(self.files):
            self.delete(key)

    def delete(self, key):
        if key is None:
            self.clear()
        elif not isinstance(key, str) or key not in self.files:
            raise web.HTTPNotFound()
        else:
            (self.directory / self.files[key]["name"]).unlink(missing_ok=True)
            del self.files[key]

    async def receive(self, request):
        if self.task:
            raise web.HTTPConflict()
        ws = web.WebSocketResponse(
            protocols=("binary",), receive_timeout=35, max_msg_size=CHUNK + 1, compress=False
        )
        self.task = asyncio.current_task()
        try:
            await ws.prepare(request)
            await asyncio.wait_for(self._copy(ws), timeout=300)
        except (ValueError, UnicodeError, RecursionError):
            if not ws.closed:
                await ws.send_bytes(b"invalid")
        except (OSError, asyncio.TimeoutError):
            if not ws.closed:
                with contextlib.suppress(OSError):
                    await ws.send_bytes(b"failed")
        finally:
            self.task = None
            if self.pending:
                self.pending.unlink(missing_ok=True)
                self.pending = None
        return ws

    async def _copy(self, ws):
        first = await ws.receive()
        if first.type != WSMsgType.BINARY:
            return
        name, size = file_info(first.data)
        if len(self.files) >= COUNT or size + sum(f["size"] for f in self.items()) > TOTAL:
            await ws.send_bytes(b"full")
            return
        key = secrets.token_hex(16)
        partial = self.directory.parent / (".upload-" + key)
        # Stage beside the chooser folder. A short or aborted stream is never selectable.
        with partial.open("xb", buffering=0) as out:
            self.pending = partial
            remaining = size
            await ws.send_bytes(b"ready")
            while remaining:
                message = await ws.receive()
                if message.type != WSMsgType.BINARY:
                    return
                if len(message.data) != min(CHUNK, remaining):
                    raise ValueError
                if out.write(message.data) != len(message.data):
                    raise OSError
                remaining -= len(message.data)
                if remaining:
                    await ws.send_bytes(b"next")
        # Hard linking publishes the complete file atomically without overwriting a namesake.
        for index in range(COUNT + 1):
            source = Path(name)
            label = name if not index else f"{source.stem} ({index}){source.suffix}"
            try:
                os.link(partial, self.directory / label)
            except FileExistsError:
                continue
            self.files[key] = {"id": key, "name": label, "size": size}
            await ws.send_bytes(b"done")
            return
        raise OSError
