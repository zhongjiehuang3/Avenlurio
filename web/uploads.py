"""Bounded file transfer for the device controlling one remote display."""

import asyncio
import contextlib
import json
import os
import secrets
import stat
import tempfile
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
        root = runtime / "Uploads"
        root.mkdir(mode=0o700, exist_ok=True)
        if root.is_symlink():
            raise RuntimeError("Unsafe upload directory")
        # Never reuse a file URL from a previous display connection.
        self.directory = Path(tempfile.mkdtemp(dir=root))
        self.identities = {}
        self.files = {}
        self.pending = None
        self.task = None

    def items(self):
        return list(self.files.values())

    def selection(self, ids, multiple):
        """Resolve a viewer selection. An empty list cancels, None rejects a stale choice."""
        if not isinstance(ids, list) or len(ids) > (COUNT if multiple else 1):
            return None
        uris = []
        for key in ids:
            if not isinstance(key, str) or key not in self.files:
                return None
            item = self.files[key]
            path = self.directory / key / item["name"]
            try:
                info = path.lstat()
            except OSError:
                return None
            if (
                not stat.S_ISREG(info.st_mode) or info.st_size != item["size"]
                or (info.st_dev, info.st_ino) != self.identities[key]
                or path.parent.is_symlink() or self.directory.is_symlink() or self.directory.parent.is_symlink()
            ):
                return None
            uris.append(path.as_uri())
        return uris if len(set(uris)) == len(uris) else None

    def close(self):
        self.clear()
        with contextlib.suppress(FileNotFoundError):
            self.directory.rmdir()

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
            folder = self.directory / key
            (folder / self.files[key]["name"]).unlink(missing_ok=True)
            with contextlib.suppress(FileNotFoundError):
                folder.rmdir()
            del self.files[key]
            del self.identities[key]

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
        info = partial.stat()
        # A file input can retain its URL after deletion. Never reuse that path.
        names = {item["name"] for item in self.files.values()}
        for index in range(COUNT + 1):
            source = Path(name)
            label = name if not index else f"{source.stem} ({index}){source.suffix}"
            if label in names:
                continue
            folder = self.directory / key
            folder.mkdir(mode=0o700)
            try:
                os.link(partial, folder / label)
            except OSError:
                folder.rmdir()
                raise
            self.identities[key] = (info.st_dev, info.st_ino)
            self.files[key] = {"id": key, "name": label, "size": size}
            await ws.send_bytes(b"done")
            return
        raise OSError
