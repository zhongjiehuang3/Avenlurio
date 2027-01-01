"""Private, persistent upload storage for one server's shared browser."""

import asyncio
import contextlib
import json
import os
import re
import secrets
import shutil
import stat
import unicodedata
from pathlib import Path

from aiohttp import WSMsgType, web

TOTAL = 2 * 1024**3
CHUNK = 256 * 1024
ID = re.compile(r"[a-f0-9]{32}")


def valid_name(name):
    # Keep extensions and Unicode (including emoji). No paths or bidi overrides.
    return (
        bool(name)
        and name not in (".", "..")
        and len(name.encode()) <= 255
        and not any(
            c in "/\\"
            or unicodedata.category(c) == "Cc"
            or (unicodedata.category(c) == "Cf" and c not in "\u200c\u200d")
            for c in name
        )
    )


def file_info(payload):
    if len(payload) > 2048:
        raise ValueError
    data = json.loads(payload)
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        raise ValueError
    name = unicodedata.normalize("NFC", data["name"]).strip()
    size = data.get("size")
    if type(size) is not int or not 0 <= size <= TOTAL or not valid_name(name):
        raise ValueError
    return name, size


async def disk_call(fn, *args):
    """Finish any outstanding file operation before its descriptor is closed."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(OSError):
            await task
        raise


class Uploads:
    """A single writer per host. Only committed directories count as saved files."""

    def __init__(self, state):
        self.directory = state / "Uploads"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.directory.is_symlink() or state.is_symlink():
            raise RuntimeError("Unsafe storage directory")
        self.identities = {}
        self.files = {}
        self.pending = None
        self.task = None
        self.used = 0
        self._recover()

    def _recover(self):
        # A complete object is atomically renamed into a directory with an opaque ID.
        # Never treat abandoned chunks or links as downloadable attachments.
        for folder in self.directory.iterdir():
            if re.fullmatch(r"\.upload-[a-f0-9]{32}", folder.name) and not folder.is_dir():
                folder.unlink(missing_ok=True)
                continue
            if not ID.fullmatch(folder.name) or not stat.S_ISDIR(folder.lstat().st_mode):
                continue
            entries = list(folder.iterdir())
            if not entries:
                folder.rmdir()
                continue
            for path in entries:
                info = path.lstat()
                if stat.S_ISREG(info.st_mode):
                    self.used += info.st_size
                    if (
                        len(entries) == 1
                        and info.st_nlink == 1
                        and valid_name(path.name)
                    ):
                        self._register(folder.name, path.name, info)

    def _register(self, key, name, info):
        self.identities[key] = (info.st_dev, info.st_ino)
        self.files[key] = {
            "id": key,
            "name": name,
            "size": info.st_size,
            "saved": info.st_mtime_ns // 1000000,
        }

    def items(self):
        return sorted(self.files.values(), key=lambda item: item["saved"])

    def _path(self, key):
        folder = self.directory / key
        if (
            folder.is_symlink()
            or self.directory.is_symlink()
            or self.directory.parent.is_symlink()
        ):
            raise OSError("Unsafe object directory")
        return folder / self.files[key]["name"]

    def selection(self, ids, multiple):
        """An empty list cancels, None rejects a stale or invalid selection."""
        if not isinstance(ids, list) or (not multiple and len(ids) > 1):
            return None
        uris = []
        for key in ids:
            if not isinstance(key, str) or key not in self.files:
                return None
            try:
                path = self._path(key)
                info = path.lstat()
            except OSError:
                return None
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size != self.files[key]["size"]
                or (info.st_dev, info.st_ino) != self.identities[key]
            ):
                return None
            uris.append(path.as_uri())
        if len(set(uris)) == len(uris):
            return uris
        return None

    def delete(self, key):
        if self.task:
            raise web.HTTPConflict()
        if key is not None and (not isinstance(key, str) or key not in self.files):
            raise web.HTTPNotFound()
        # Snapshot the IDs before removing entries from the index.
        selected_ids = list(self.files) if key is None else [key]
        for upload_id in selected_ids:
            path = self._path(upload_id)
            path.unlink(missing_ok=True)
            self.used -= self.files.pop(upload_id)["size"]
            del self.identities[upload_id]
            with contextlib.suppress(FileNotFoundError):
                path.parent.rmdir()

    def _unique_name(self, name):
        names = {item["name"] for item in self.files.values()}
        source = Path(name)
        label, index = name, 0
        while label in names:
            index += 1
            suffix = f" ({index}){source.suffix}"
            budget = 255 - len(suffix.encode())
            if budget < 1:
                raise ValueError
            stem = source.stem.encode()[:budget].decode(errors="ignore")
            label = stem + suffix
        return label

    async def receive(self, request):
        if self.task:
            raise web.HTTPConflict()
        # Idle transfers expire. A progressing upload may take much longer than five minutes.
        ws = web.WebSocketResponse(
            protocols=("binary",), receive_timeout=60, max_msg_size=CHUNK + 1, compress=False
        )
        self.task = asyncio.current_task()
        try:
            await ws.prepare(request)
            await self._copy(ws)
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
        if self.used + size > TOTAL:
            await ws.send_bytes(b"full")
            return
        if size > shutil.disk_usage(self.directory).free:
            await ws.send_bytes(b"disk")
            return
        stored_name = self._unique_name(name)
        upload_id = secrets.token_hex(16)
        partial = self.directory / (".upload-" + upload_id)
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
                if await disk_call(out.write, message.data) != len(message.data):
                    raise OSError
                remaining -= len(message.data)
                if remaining:
                    await ws.send_bytes(b"next")
            await disk_call(os.fsync, out.fileno())
            info = os.fstat(out.fileno())
            if info.st_size != size:
                raise OSError("Incomplete upload")
        # Deleting and replacing a namesake must never revive an old browser file URL.
        folder = self.directory / upload_id
        folder.mkdir(mode=0o700)
        try:
            partial.rename(folder / stored_name)
        except OSError:
            folder.rmdir()
            raise
        self.pending = None
        self._register(upload_id, stored_name, info)
        self.used += size
        await ws.send_bytes(b"done")
