"""Run with PYTHONPATH=. xvfb-run -a dbus-run-session -- python3 tests/chooser_smoke.py.

Use a new profile, a private bus and loopback only. CHROME may point to the managed binary.
"""

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from browser import Desktop, Viewer, tab_counts
from desktop import stop_process
from uploads import CHUNK, Uploads


NAME = "测试 bounce.js"
PAYLOAD = b"const sample = 1;\n" * 144
SIZE = 70 * 1024**2 + 13 if os.environ.get("AVE_LARGE_CHECK") == "1" else len(PAYLOAD)
BLOCK = (PAYLOAD * (CHUNK // len(PAYLOAD) + 1))[:CHUNK]
PAGE = """<!doctype html><meta charset="utf-8"><title>AveAttachmentCheck</title>
<input id="file" type="file" multiple autofocus>
<script>
document.querySelector("input").onchange = async e => {
  const [file] = e.target.files;
  await fetch("/received", {method:"POST", headers:{"X-Name":encodeURIComponent(file.name)}, body:file});
};
</script>"""


async def check(directory):
    from urllib.parse import unquote

    desk = Desktop(directory, directory, os.environ["DISPLAY"], None, None)
    desk.viewer = Viewer("test", uploads=Uploads(directory))
    await desk.picker.start(os.environ["DBUS_SESSION_BUS_ADDRESS"])
    received = asyncio.get_running_loop().create_future()
    ready = asyncio.Event()

    async def page(request):
        ready.set()
        return web.Response(text=PAGE, content_type="text/html")

    async def capture(request):
        digest = hashlib.sha256()
        async for chunk in request.content.iter_chunked(CHUNK):
            digest.update(chunk)
        received.set_result((unquote(request.headers["X-Name"]), digest.digest()))
        return web.Response()

    async def control(request):
        return await tab_counts(request, desk, desk.viewer)

    app = web.Application()
    app.router.add_get("/", page)
    app.router.add_get("/tabs", control)
    app.router.add_get("/upload", desk.viewer.uploads.receive)
    app.router.add_post("/received", capture)
    async with TestClient(TestServer(app)) as client:
        async with client.ws_connect("/upload", protocols=("binary",)) as ws:
            await ws.send_bytes(json.dumps({"name": NAME, "size": SIZE}).encode())
            assert await ws.receive_bytes() == b"ready"
            digest = hashlib.sha256()
            for at in range(0, SIZE, CHUNK):
                chunk = BLOCK[: SIZE - at]
                digest.update(chunk)
                await ws.send_bytes(chunk)
                assert await ws.receive_bytes() == (b"done" if at + len(chunk) == SIZE else b"next")
        # A fresh storage index simulates a worker restart before opening the website.
        desk.viewer = Viewer("reconnected", uploads=Uploads(directory))
        assert desk.viewer.uploads.used == SIZE
        chrome = await asyncio.create_subprocess_exec(
            "/usr/bin/prlimit",
            "--fsize=67108864:67108864",
            "--",
            os.environ.get("CHROME", "chromium"),
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            f"--user-data-dir={directory / 'profile'}",
            str(client.make_url("/")),
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(ready.wait(), 15)
            async with client.ws_connect("/tabs", protocols=("binary",)) as ws:
                assert await ws.receive_bytes() == b"0"
                await asyncio.sleep(1)
                key = await asyncio.create_subprocess_exec("xdotool", "key", "Return")
                assert await key.wait() == 0
                prompt = json.loads(await ws.receive_bytes(timeout=5))["picker"]
                assert prompt["multiple"] and not received.done()
                await ws.send_bytes(
                    json.dumps(
                        {
                            "id": prompt["id"],
                            "files": list(desk.viewer.uploads.files),
                        }
                    ).encode()
                )
                assert json.loads(await ws.receive_bytes(timeout=5)) == {"picker": None}
                assert await asyncio.wait_for(received, 20) == (NAME, digest.digest())
        finally:
            desk.picker.stop()
            await stop_process(chrome)
        assert len(desk.viewer.uploads.items()) == 1
        desk.viewer.uploads.delete(None)
        assert not Uploads(directory).items()
        print(
            f"Chrome attachment verified, {SIZE} bytes and Unicode filename. Persisted across restart, deleted manually."
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        asyncio.run(check(Path(root)))
