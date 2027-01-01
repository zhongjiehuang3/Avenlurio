import asyncio
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import time
from collections import Counter, deque
from dataclasses import asdict, dataclass
from pathlib import Path

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    TCPConnector,
    UnixConnector,
    WSServerHandshakeError,
    WSMsgType,
    web,
)
from aiohttp.abc import AbstractResolver

import motion
from auth import DeviceLogouts, password_digest
from browser_options import (
    BrowserOptions,
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    language_from,
    start_options,
)


HOST = "avenlurio.zhongjiehuang.com"
ORIGIN = f"https://{HOST}"
NODES = {"uk": "13.42.147.134", "de": "8.211.120.109", "jp": "85.92.155.89"}
SERVER_IDS = {"de": 1, "uk": 2, "jp": 4}
IP_SOURCES = " ".join(f"wss://{address}" for address in NODES.values())
GRANT_TTL = 60
GRANT_LIMIT = 512
SLOTS = ("1",)
ROOT = Path(__file__).resolve().parent
STATE = Path("/var/lib/avenlurio-web")
COOKIE = "__Host-ave"
PREFERENCE_COOKIE = "__Host-ave-server"
LANGUAGE_COOKIE = "__Host-ave-language"
PREFERENCE_AGE = 400 * 24 * 60 * 60
LIFETIME = 400 * 24 * 60 * 60
REVOCATION_BATCH = 128
AVAILABILITY_TTL = 2
AVAILABILITY_TIMEOUT = ClientTimeout(total=2.5, sock_connect=1)
ID = re.compile(r"[0-9a-f]{32}")
VIEWER_ASSET = re.compile(r"/static/rfb\.[0-9a-f]{20}\.js")
VIEWER_SOURCE = "/novnc/core/rfb.js"
SESSION = re.compile(
    r"([0-9a-f]{32})\.(uk|de|jp)\.([0-9])\.([0-9]{1,12})(?:\.chrome(?:\.([0-9a-f]{32}))?)?\.([0-9a-f]{64})",
)
STREAMS = {"display", "audio", "tabs", "microphone"}
ROUTES = {
    "status": "GET",
    "view-status": "GET",
    "resume-chrome": "POST",
    "current-page": "GET",
    "restore-page": "POST",
    "upload": "GET",
    "uploads": "GET",
    "delete-uploads": "POST",
    "downloads": "GET",
    "navigate": "POST",
    "reader": "POST",
    "text": "POST",
    "stop": "POST",
    "history": "POST",
    "delete-history": "POST",
    "restore-window": "POST",
    "summary": "GET",
    "delete-downloads": "POST",
    "clear-workspace": "POST",
    **dict.fromkeys(STREAMS, "GET"),
}
UNAVAILABLE = "All servers are unavailable"
BUSY = "No workspaces are free. Select a server manually."
TRANSPORT_ERRORS = (ClientError, OSError, asyncio.TimeoutError)


def preferred_server(request):
    node = request.cookies.get(PREFERENCE_COOKIE)
    if node in NODES:
        return node
    return None


def automatic_server(fallback, state=Path("/run/zh-app-balance/state.json")):
    """Only for new workspaces. Keep resume, direct choice and capacity checks intact."""
    try:
        sample = json.loads(state.read_bytes())
        if sample["node"] != 2:
            return fallback
        age_seconds = time.time() - sample["at"]
        if not -3 <= age_seconds < 25:
            return fallback

        de_score, uk_score = (float(sample["scores"][key]) for key in ("1", "2"))
        if not (0 <= de_score <= 100 and 0 <= uk_score <= 100):
            return fallback

        # Reserve some headroom for the database in London.
        if de_score < 85 and de_score <= uk_score + 5:
            return "de"
        if uk_score < de_score:
            return "uk"
        return fallback
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return fallback


def workspace_cookie(node):
    return f"{COOKIE}-{node}"


def session_options(request):
    language = request.cookies.get(LANGUAGE_COOKIE)
    return BrowserOptions.for_client(
        request, language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE
    )


def validate_server(node):
    if node is not None and (not isinstance(node, str) or node not in NODES):
        raise web.HTTPBadRequest()
    return node


@dataclass(frozen=True)
class SessionTicket:
    sid: str
    node: str
    slot: str
    device: str | None


class PeerAddress(AbstractResolver):
    def __init__(self, ip):
        self.ip = ip

    async def resolve(self, host, port=0, family=socket.AF_INET):
        if host != HOST:
            raise OSError("unexpected peer hostname")
        return [
            {
                "hostname": host,
                "host": self.ip,
                "port": port,
                "family": socket.AF_INET,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
        ]

    async def close(self):
        pass


async def secure_response(request, response):
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; "
                f"connect-src 'self' wss://{HOST} {IP_SOURCES}; img-src 'self' data:; media-src blob:; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            ),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow",
        }
    )
    if VIEWER_ASSET.fullmatch(request.path) and response.status in (200, 206, 304):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers["Vary"] = "Accept-Encoding"


async def relay(request, client, url, headers, *, video=False, remote=False):
    if video:
        protocol = motion.PROTOCOL
    else:
        protocol = "binary"
    # Only the node hosting the desktop may request uncompressed pixels.
    if remote:
        upstream_protocol = protocol
    else:
        upstream_protocol = "binary"
    try:
        upstream = await asyncio.wait_for(
            client.ws_connect(
                url,
                headers=headers,
                heartbeat=25,
                protocols=(upstream_protocol,),
                max_msg_size=4 * 1024 * 1024,
            ),
            timeout=6,
        )
    except WSServerHandshakeError as error:
        logging.warning(
            "Ave %s stream handshake rejected by upstream (HTTP %d)",
            request.match_info.get("action", "websocket"),
            error.status,
        )
        raise web.HTTPGone() from None
    except TRANSPORT_ERRORS as error:
        logging.warning(
            "Ave %s stream could not reach upstream (%s)",
            request.match_info.get("action", "websocket"),
            type(error).__name__,
        )
        raise web.HTTPGone() from None
    async with upstream:
        if video and upstream.protocol != upstream_protocol:
            raise web.HTTPGone()
        downstream = web.WebSocketResponse(
            heartbeat=25,
            protocols=(protocol,),
            max_msg_size=2048 if video else 4 * 1024 * 1024,
            compress=False,
        )
        await downstream.prepare(request)
        if video and not remote:
            return await motion.serve(upstream, downstream)

        async def copy(source, destination):
            async for message in source:
                if message.type != WSMsgType.BINARY:
                    break
                await destination.send_bytes(message.data)

        tasks = [
            asyncio.create_task(copy(upstream, downstream)),
            asyncio.create_task(copy(downstream, upstream)),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await downstream.close()
        return downstream


class Gateway:
    def __init__(self, node, auth, state=STATE):
        self.node = node
        self.peer = next(other for other in NODES if other != node)
        self.key = bytes.fromhex(auth["session_key"])
        self.salt = bytes.fromhex(auth["salt"])
        self.digest = bytes.fromhex(auth["digest"])
        self.peer_token = auth["peer_token"]
        self.peer_headers = {"X-Ave-Node-Token": self.peer_token}
        self.failures = deque()
        self.checking = Counter()
        self.password_check = asyncio.Lock()
        self.next_node = "uk"
        self.allocation = asyncio.Lock()
        self.availability_lock = asyncio.Lock()
        self.availability_sample = {}
        self.availability_expires = 0.0
        self.logouts = DeviceLogouts(state / "device-logouts.sqlite3")
        self.logout_sync = asyncio.Lock()
        self.device_streams = {}
        # Single-use capabilities stay in this node's memory, never in a URL or a cookie.
        self.stream_grants = {}

    async def clients(self, _app):
        timeout = ClientTimeout(total=None, sock_connect=3, sock_read=75)
        self.peer_client = ClientSession(
            connector=TCPConnector(resolver=PeerAddress(NODES[self.peer])),
            timeout=timeout,
            auto_decompress=False,
            cookie_jar=None,
        )
        # Read-only public snapshots. Never relay workspace cookies or device credentials.
        self.status_clients = {
            node: ClientSession(
                connector=TCPConnector(resolver=PeerAddress(ip)), timeout=AVAILABILITY_TIMEOUT
            )
            for node, ip in NODES.items()
            if node != self.node
        }
        self.workers = {
            slot: ClientSession(
                connector=UnixConnector(path=f"/run/avenlurio-browser-{slot}/worker.sock"),
                timeout=timeout,
                auto_decompress=False,
            )
            for slot in SLOTS
        }
        sync = asyncio.create_task(self.retry_device_logouts())
        try:
            yield
        finally:
            sync.cancel()
            await asyncio.gather(sync, return_exceptions=True)
            await asyncio.gather(*(client.close() for client in self.status_clients.values()))
            await self.peer_client.close()
            await asyncio.gather(*(client.close() for client in self.workers.values()))

    def signature(self, value, purpose):
        if purpose:
            message = f"{purpose}:{value}"
        else:
            message = value
        return hmac.digest(self.key, message.encode(), "sha256").hex()

    def issue_ticket(self, session, lifetime, purpose=None):
        expiry = int(time.time()) + lifetime
        value = f"{session.sid}.{session.node}.{session.slot}.{expiry}.chrome.{session.device}"
        return f"{value}.{self.signature(value, purpose)}"

    def ticket(self, value, purpose=None):
        claims = SESSION.fullmatch(value)
        if claims:
            sid, node, slot, expiry, device, supplied = claims.groups()
            expected = self.signature(value.rsplit(".", 1)[0], purpose)
            if (
                slot in SLOTS
                and hmac.compare_digest(supplied, expected)
                and int(expiry) > time.time()
            ):
                return SessionTicket(sid, node, slot, device)
        return None

    def saved_session(self, request, node=None):
        if node:
            saved = self.ticket(request.cookies.get(workspace_cookie(node), ""))
            if saved and saved.node == node:
                return saved
        current = self.ticket(request.cookies.get(COOKIE, ""))
        if current and node in (None, current.node):
            return current
        return None

    def session(self, request):
        node = validate_server(request.query.get("node")) or self.node
        if node != self.node:
            raise web.HTTPUnauthorized()
        session = self.saved_session(request, node)
        if session:
            return session
        raise web.HTTPUnauthorized()

    def session_response(
        self,
        sid,
        node,
        slot,
        preferred,
        page_opened=None,
        *,
        language=DEFAULT_LANGUAGE,
        active=None,
        device=None,
        direct=False,
    ):
        self.check_device(device)
        session = SessionTicket(sid, node, slot, device or secrets.token_hex(16))
        value = self.issue_ticket(session, LIFETIME)
        data = {"node": node}
        if direct and session.node == self.node:
            data["streams"] = self.issue_stream_grants(session)
        if page_opened is not None:
            data["pageOpened"] = page_opened
        if active is not None:
            data["active"] = active
        response = web.json_response(data)
        for name in (COOKIE, workspace_cookie(node)):
            response.set_cookie(
                name,
                value,
                secure=True,
                httponly=True,
                samesite="Strict",
                path="/",
                max_age=LIFETIME,
            )
        response.set_cookie(
            LANGUAGE_COOKIE,
            language,
            secure=True,
            httponly=True,
            samesite="Strict",
            path="/",
            max_age=LIFETIME,
        )
        response.set_cookie(
            PREFERENCE_COOKIE,
            preferred or "",
            secure=True,
            samesite="Strict",
            path="/",
            max_age=PREFERENCE_AGE if preferred else 0,
        )
        return response

    def local_url(self, sid, action):
        return f"http://localhost/{sid}/{action}"

    def check_device(self, device):
        if device and self.logouts.contains(device):
            raise web.HTTPUnauthorized()

    def destination(self, sid, node, slot, action, device=None):
        if device:
            headers = {"X-Ave-Device": device}
        else:
            headers = {}
        if node == self.node:
            return self.workers[slot], self.local_url(sid, action), headers
        return (
            self.peer_client,
            f"{ORIGIN}/_ave/session/{sid}/{slot}/{action}",
            {**self.peer_headers, **headers},
        )

    async def read_availability(self, client, url, headers=None):
        # Only the Japan gateway's public peer status GETs cross continents.
        # Keep the local worker deadline and explicit unavailable states intact.
        is_japan_peer_check = (
            self.node == "jp" and url == f"{ORIGIN}/api/server-availability?scope=local"
        )
        deadline = time.monotonic() + 3.4
        for attempt in range(2 if is_japan_peer_check else 1):
            timeout = AVAILABILITY_TIMEOUT
            if is_japan_peer_check:
                remaining = deadline - time.monotonic()
                if remaining < 0.25:
                    break
                timeout = ClientTimeout(total=min(2.5, remaining), sock_connect=1.75)
            try:
                async with client.get(url, headers=headers, timeout=timeout) as response:
                    if response.status == 200:
                        data = await response.json()
                        if isinstance(data, dict) and data.get("state") in ("idle", "busy"):
                            return data["state"]
                    break
            except ValueError:
                break
            except TRANSPORT_ERRORS:
                if not is_japan_peer_check or attempt:
                    break
        return "unavailable"

    async def local_availability(self):
        states = await asyncio.gather(
            *(
                self.read_availability(client, "http://localhost/availability")
                for client in self.workers.values()
            )
        )
        for state in ("idle", "busy"):
            if state in states:
                return state
        return "unavailable"

    async def server_availability(self, request):
        # This branch terminates a server-to-server lookup without further fan-out.
        if request.query.get("scope") == "local":
            return web.json_response({"state": await self.local_availability()})
        async with self.availability_lock:
            if time.monotonic() >= self.availability_expires:
                states = await asyncio.gather(
                    self.local_availability(),
                    *(
                        self.read_availability(
                            client, f"{ORIGIN}/api/server-availability?scope=local"
                        )
                        for client in self.status_clients.values()
                    ),
                )
                self.availability_sample = dict(zip((self.node, *self.status_clients), states))
                self.availability_expires = time.monotonic() + AVAILABILITY_TTL
        return web.json_response({"servers": self.availability_sample})

    def revoke_devices(self, devices, *, notify_peer=False):
        self.logouts.add(devices, int(time.time()) + LIFETIME, notify_peer)
        self.stream_grants = {
            token: grant
            for token, grant in self.stream_grants.items()
            if grant[1].device not in devices
        }
        for device in devices:
            for stream in self.device_streams.get(device, ()):
                stream.cancel()

    async def send_device_logouts(self, devices=None):
        async with self.logout_sync:
            if devices is None:
                devices = self.logouts.pending(REVOCATION_BATCH)
            if not devices:
                return
            try:
                async with self.peer_client.post(
                    f"{ORIGIN}/_ave/logout-devices",
                    json={"devices": devices},
                    headers=self.peer_headers,
                    timeout=ClientTimeout(total=3),
                ) as response:
                    if response.status == 204:
                        self.logouts.sent(devices)
            except TRANSPORT_ERRORS:
                pass

    async def retry_device_logouts(self):
        while True:
            await asyncio.sleep(30)
            await self.send_device_logouts()

    async def local_start(self, sid, options=BrowserOptions(), *, reuse=False):
        if reuse:
            action = "open-chrome"
        else:
            action = "start-chrome"
        saw_busy = False
        async with self.allocation:
            for slot, client in self.workers.items():
                try:
                    async with client.post(
                        self.local_url(sid, action), json=asdict(options)
                    ) as response:
                        if response.status == 200:
                            if reuse:
                                result = await response.json()
                            else:
                                result = {}
                            if isinstance(result, dict):
                                return 200, {**result, "node": self.node, "slot": slot}
                        saw_busy |= response.status == 409
                except (ValueError, *TRANSPORT_ERRORS):
                    continue
        if saw_busy:
            return (409, {"error": BUSY})
        return (503, {"error": UNAVAILABLE})

    async def peer_start(self, route, sid, options=BrowserOptions()):
        url = f"{ORIGIN}/_ave/{route}-chrome/{sid}"
        try:
            async with self.peer_client.post(
                url, headers=self.peer_headers, json=asdict(options)
            ) as response:
                if response.status in (200, 409, 503):
                    result = await response.json()
                    if response.status != 200 or (
                        isinstance(result, dict)
                        and result.get("node") in NODES
                        and (route == "choose" or result["node"] == self.peer)
                        and result.get("slot") in SLOTS
                    ):
                        return response.status, result
        except (ValueError, *TRANSPORT_ERRORS):
            pass
        return 503, {"error": UNAVAILABLE}

    async def start_on(self, node, sid, options, *, reuse=False):
        if node == self.node:
            return await self.local_start(sid, options, reuse=reuse)
        return await self.peer_start("open" if reuse else "start", sid, options)

    async def coordinate(self, sid, options=BrowserOptions()):
        primary = automatic_server(self.next_node)
        if primary == self.node:
            backup = self.peer
        else:
            backup = self.node
        self.next_node = backup

        saw_busy = False
        for node in (primary, backup):
            status, result = await self.start_on(node, sid, options)
            if status == 200:
                return status, result
            saw_busy |= status == 409
        # One busy node is enough to distinguish capacity from a total outage.
        if saw_busy:
            return (409, {"error": BUSY})
        return (503, {"error": UNAVAILABLE})

    async def create(self, preferred, page_url=None, *, options, reuse=False):
        sid = secrets.token_hex(16)
        if preferred:
            status, result = await self.start_on(preferred, sid, options, reuse=reuse)
            if status != 200:
                return self.server_error(preferred, status)
            if reuse:
                sid = result.get("sid")
                if (
                    not isinstance(sid, str)
                    or not ID.fullmatch(sid)
                    or not isinstance(result.get("created"), bool)
                ):
                    return self.server_error(preferred)
        elif self.node == "uk":
            status, result = await self.coordinate(sid, options)
        else:
            status, result = await self.peer_start("choose", sid, options)
            if status == 503:
                status, result = await self.local_start(sid, options)
        if status != 200:
            return web.json_response(result, status=status)
        opened = None
        if page_url and result.get("created", True):
            opened = await self.restore_page(sid, result["node"], result["slot"], page_url)
        return self.session_response(
            sid, result["node"], result["slot"], preferred, opened, language=options.language
        )

    def server_error(self, node, status=503):
        label = f"Server {SERVER_IDS[node]}"
        message = (
            "is in use. Try again after the other device signs out or disconnects."
            if status == 409
            else "is temporarily unavailable."
        )
        return web.json_response({"error": f"{label} {message}"}, status=status)

    async def resume_workspace(
        self, session, preferred, options, *, state=None, view=False, direct=False
    ):
        sid, node, slot, device = session.sid, session.node, session.slot, session.device
        if state is None:
            state = await self.session_state(sid, node, slot, device, view=view)
        if state == 202:
            client, url, headers = self.destination(sid, node, slot, "resume-chrome", device)
            try:
                async with client.post(url, headers=headers, json=asdict(options)) as response:
                    state = response.status
            except TRANSPORT_ERRORS:
                state = 503
        if state in (401, 404):
            return None
        if state != 200:
            return self.server_error(node, 409 if state == 409 else 503)
        return self.session_response(
            sid, node, slot, preferred, language=options.language, device=device, direct=direct
        )

    def origin(self, request):
        if request.headers.get("Origin") != ORIGIN:
            raise web.HTTPForbidden()

    async def login(self, request):
        self.origin(request)
        try:
            data = await request.json()
            ip = ipaddress.ip_address(request.headers.get("X-Real-IP", ""))
            if ip.version == 6:
                ip = ipaddress.ip_network(f"{ip}/64", strict=False).network_address
        except ValueError:
            raise web.HTTPBadRequest() from None
        language = language_from(data)
        password = data.get("password")
        if not isinstance(password, str) or not 1 <= len(password.encode()) <= 512:
            raise web.HTTPBadRequest()
        # The HTTPS entry selected this host by IP or an explicit site preference.
        # Never pass sign-in or workspace traffic to a second scheduler.
        requested = validate_server(data.get("node"))
        if requested and requested != self.node:
            return self.server_changed()
        preferred = self.node
        now = time.monotonic()
        while self.failures and now - self.failures[0][1] >= 60:
            self.failures.popleft()
        pending = self.checking.total()
        source_attempts = self.checking[ip] + sum(source == ip for source, _ in self.failures)
        if pending >= 2 or len(self.failures) + pending >= 20 or source_attempts >= 5:
            return web.json_response(
                {"error": "Too many attempts. Wait and try again."},
                status=429,
                headers={"Retry-After": "60"},
            )
        self.checking[ip] += 1
        try:
            async with self.password_check:
                verified = hmac.compare_digest(
                    await asyncio.to_thread(password_digest, password, self.salt),
                    self.digest,
                )
        finally:
            self.checking[ip] -= 1
            if not self.checking[ip]:
                del self.checking[ip]
        if not verified:
            self.failures.append((ip, time.monotonic()))
            return web.json_response({"error": "Incorrect password"}, status=401)
        options = BrowserOptions.for_client(request, language)
        current = self.saved_session(request)
        if preferred:
            candidates = (preferred,)
        else:
            candidates = NODES
        if current and preferred is None:
            candidates = (current.node, *(node for node in NODES if node != current.node))
        for node in candidates:
            if session := self.saved_session(request, node):
                response = await self.resume_workspace(session, preferred, options)
                if response is not None:
                    return response
        return await self.create(preferred, options=options, reuse=preferred is not None)

    async def session_state(self, sid, node, slot, device=None, *, view=False):
        if device and self.logouts.contains(device):
            return 401
        client, url, headers = self.destination(
            sid, node, slot, "view-status" if view else "status", device
        )
        try:
            async with client.get(
                url, headers=headers, timeout=ClientTimeout(total=4, sock_connect=2)
            ) as response:
                return response.status
        except TRANSPORT_ERRORS:
            return 503

    async def current_page_url(self, sid, node, slot, device=None):
        client, url, headers = self.destination(sid, node, slot, "current-page", device)
        try:
            async with client.get(
                url, headers=headers, timeout=ClientTimeout(total=2, sock_connect=1)
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    if isinstance(data, dict) and isinstance(data.get("url"), str):
                        return data["url"]
        except (ValueError, *TRANSPORT_ERRORS):
            pass
        return None

    async def restore_page(self, sid, node, slot, page_url):
        client, url, headers = self.destination(sid, node, slot, "restore-page")
        try:
            async with client.post(
                url,
                headers=headers,
                json={"url": page_url},
                timeout=ClientTimeout(total=14, sock_connect=2),
            ) as response:
                return response.status == 204
        except TRANSPORT_ERRORS:
            return False

    async def status(self, request):
        session = self.session(request)
        sid, node, slot, device = session.sid, session.node, session.slot, session.device
        state = await self.session_state(sid, node, slot, device, view=True)
        if state in (401, 404):
            raise web.HTTPUnauthorized()
        if state not in (200, 202):
            return web.json_response({"node": node, "active": False})
        return self.session_response(
            sid,
            node,
            slot,
            preferred_server(request),
            language=session_options(request).language,
            active=state == 200,
            device=device,
            direct=state == 200 and request.cookies.get("__Host-zh-node") == str(SERVER_IDS[node]),
        )

    async def recover(self, request):
        self.origin(request)
        session = self.session(request)
        response = await self.resume_workspace(
            session,
            preferred_server(request),
            session_options(request),
            view=True,
            direct=request.cookies.get("__Host-zh-node") == str(SERVER_IDS[self.node]),
        )
        if response is None:
            raise web.HTTPUnauthorized()
        return response

    async def switch(self, request):
        self.origin(request)
        session = self.session(request)
        sid, node, slot, device = session.sid, session.node, session.slot, session.device
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if not isinstance(data, dict) or "node" not in data:
            raise web.HTTPBadRequest()
        preferred = validate_server(data["node"]) or self.node
        if preferred != self.node:
            return self.server_changed()
        options = session_options(request)
        state = await self.session_state(sid, node, slot, device)
        if state in (401, 404):
            raise web.HTTPUnauthorized()
        if preferred in (None, node):
            response = await self.resume_workspace(session, preferred, options, state=state)
            if response is None:
                raise web.HTTPUnauthorized()
            return response
        if target := self.saved_session(request, preferred):
            response = await self.resume_workspace(target, preferred, options)
            if response is not None:
                return response
        if state == 200:
            page_url = await self.current_page_url(sid, node, slot, device)
        else:
            page_url = None
        return await self.create(preferred, page_url, options=options, reuse=state in (200, 202))

    def forget_workspace(self, request, node):
        response = web.Response(status=204)
        current = self.saved_session(request)
        if node:
            names = [workspace_cookie(node)]
        else:
            names = []
        if not current or node in (None, current.node):
            names.extend((COOKIE, LANGUAGE_COOKIE))
        for name in names:
            response.set_cookie(
                name, "", secure=True, httponly=True, samesite="Strict", path="/", max_age=0
            )
        return response

    async def logout(self, request):
        self.origin(request)
        node = validate_server(request.query.get("node")) or self.node
        if node != self.node:
            raise web.HTTPUnauthorized()
        session = self.saved_session(request, node)
        if session and session.device:
            self.revoke_devices([session.device], notify_peer=True)
            await self.send_device_logouts([session.device])
        return self.forget_workspace(request, session.node if session else node)

    async def clear_workspace(self, request):
        self.origin(request)
        session = self.session(request)
        if not session.device:
            raise web.HTTPUnauthorized()
        if not await self.server_matches(request, session.node):
            return self.server_changed()
        self.check_device(session.device)
        client, url, headers = self.destination(
            session.sid, session.node, session.slot, "clear-workspace", session.device
        )
        try:
            async with client.post(
                url, headers=headers, timeout=ClientTimeout(total=45, sock_connect=3)
            ) as response:
                status = response.status
        except TRANSPORT_ERRORS:
            status = 503
        if status == 401:
            raise web.HTTPUnauthorized()
        if status != 204:
            return self.server_error(session.node, 409 if status == 409 else 503)
        return self.forget_workspace(request, session.node)

    async def server_matches(self, request, node):
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        return (
            isinstance(data, dict)
            and type(data.get("server")) is int
            and data["server"] == SERVER_IDS[node]
        )

    def server_changed(self):
        return web.json_response(
            {"error": "The server has changed. Reload before continuing."}, status=409
        )

    async def forward(self, request, sid, node, slot, action, device=None):
        method = ROUTES.get(action, "GET" if ID.fullmatch(action) else None)
        if request.method != method:
            raise web.HTTPNotFound()
        self.check_device(device)
        client, url, headers = self.destination(sid, node, slot, action, device)
        if action in STREAMS or action == "upload":
            task = asyncio.current_task()
            streams = self.device_streams.setdefault(device, set())
            streams.add(task)
            try:
                video = (
                    action == "display"
                    and request.headers.get("Sec-WebSocket-Protocol", "").split(",", 1)[0].strip()
                    == motion.PROTOCOL
                )
                return await relay(
                    request, client, url, headers, video=video, remote=node != self.node
                )
            finally:
                streams.discard(task)
                if not streams:
                    self.device_streams.pop(device, None)
        if request.method == "POST":
            headers = {**headers, "Content-Type": "application/json"}
        if request.method == "POST":
            data = await request.read()
        else:
            data = None
        try:
            upstream = await client.request(
                request.method, url, data=data, headers=headers, allow_redirects=False
            )
        except TRANSPORT_ERRORS:
            raise web.HTTPGone() from None
        async with upstream:
            if upstream.status >= 500:
                raise web.HTTPGone()
            headers = {
                name: upstream.headers[name]
                for name in ("Content-Type", "Content-Length", "Content-Disposition")
                if name in upstream.headers
            }
            response = web.StreamResponse(status=upstream.status, headers=headers)
            if action == "reader" and request.path == "/api/session/reader":
                response.enable_compression()
            await response.prepare(request)
            try:
                async for data in upstream.content.iter_chunked(65536):
                    await response.write(data)
            except TRANSPORT_ERRORS:
                response.force_close()
            return response

    def issue_stream_grants(self, session):
        self.check_device(session.device)
        if not session.device or session.node != self.node:
            raise web.HTTPUnauthorized()
        now = time.monotonic()
        while self.stream_grants:
            key = next(iter(self.stream_grants))
            if (
                self.stream_grants[key][0] > now
                and len(self.stream_grants) + len(STREAMS) <= GRANT_LIMIT
            ):
                break
            del self.stream_grants[key]
        tickets = {}
        for action in STREAMS:
            token = secrets.token_urlsafe(32)
            self.stream_grants[token] = (now + GRANT_TTL, session, action)
            tickets[action] = token
        return {"node": self.node, "tickets": tickets}

    async def stream_tickets(self, request):
        if request.host != HOST:
            raise web.HTTPNotFound()
        self.origin(request)
        session = self.session(request)
        if request.cookies.get("__Host-zh-node") != str(SERVER_IDS[self.node]):
            return self.server_changed()
        return web.json_response(self.issue_stream_grants(session))

    async def ip_stream(self, request):
        action = request.match_info["action"]
        if (
            request.host != NODES[self.node]
            or request.query_string
            or action not in STREAMS
            or request.headers.get("Upgrade", "").lower() != "websocket"
        ):
            raise web.HTTPNotFound()
        self.origin(request)
        values = request.headers.getall("Sec-WebSocket-Protocol", [])
        if len(values) == 1:
            options = [p.strip() for p in values[0].split(",")]
        else:
            options = []
        if action == "display":
            allowed = ("binary", motion.PROTOCOL)
        else:
            allowed = ("binary",)
        if (
            len(options) != 2
            or options[0] not in allowed
            or not re.fullmatch(r"ave-ticket[.][A-Za-z0-9_-]{43}", options[1])
        ):
            raise web.HTTPUnauthorized()
        token = options[1].split(".", 1)[1]
        grant = self.stream_grants.pop(token, None)
        if not grant or grant[0] <= time.monotonic() or grant[2] != action:
            raise web.HTTPUnauthorized()
        session = grant[1]
        if session.node != self.node or not session.device:
            raise web.HTTPUnauthorized()
        self.check_device(session.device)
        return await self.forward(
            request, session.sid, self.node, session.slot, action, session.device
        )

    async def public(self, request):
        action = request.match_info["action"]
        if action in STREAMS and request.host != HOST:
            raise web.HTTPNotFound()
        if action in {
            "start",
            "start-chrome",
            "open-chrome",
            "resume-chrome",
            "stop",
            "clear-workspace",
            "status",
            "view-status",
            "current-page",
            "restore-page",
        }:
            raise web.HTTPNotFound()
        if request.method == "POST" or action in STREAMS or action == "upload":
            self.origin(request)
        session = self.session(request)
        if not session.device:
            raise web.HTTPUnauthorized()
        if (
            action in {"upload", "uploads", "delete-uploads", "reader"}
            and request.query.get("node") != session.node
        ):
            return self.server_changed()
        if request.method == "POST" and action in {
            "history",
            "delete-history",
            "delete-downloads",
            "delete-uploads",
        }:
            if not await self.server_matches(request, session.node):
                return self.server_changed()
        return await self.forward(
            request, session.sid, session.node, session.slot, action, session.device
        )

    def require_peer(self, request):
        ip = request.headers.get("X-Real-IP")
        supplied = request.headers.get("X-Ave-Node-Token", "").encode()
        if ip != NODES[self.peer] or not hmac.compare_digest(supplied, self.peer_token.encode()):
            raise web.HTTPNotFound()

    async def internal_start(self, request):
        self.require_peer(request)
        sid, mode = request.match_info["sid"], request.match_info["mode"]
        if not ID.fullmatch(sid):
            raise web.HTTPNotFound()
        mode = mode.removesuffix("-chrome")
        options = await start_options(request)
        if mode == "choose" and self.node == "uk":
            status, result = await self.coordinate(sid, options)
        elif mode in {"start", "open"}:
            status, result = await self.local_start(sid, options, reuse=mode == "open")
        else:
            raise web.HTTPNotFound()
        return web.json_response(result, status=status)

    async def internal_session(self, request):
        self.require_peer(request)
        sid, slot, action = (request.match_info[k] for k in ("sid", "slot", "action"))
        if not ID.fullmatch(sid) or slot not in SLOTS:
            raise web.HTTPNotFound()
        device = request.headers.get("X-Ave-Device")
        if device is not None and not ID.fullmatch(device):
            raise web.HTTPBadRequest()
        return await self.forward(request, sid, self.node, slot, action, device)

    async def internal_availability(self, request):
        self.require_peer(request)
        return web.json_response({"state": await self.local_availability()})

    async def internal_device_logouts(self, request):
        self.require_peer(request)
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest() from None
        if isinstance(data, dict):
            devices = data.get("devices")
        else:
            devices = None
        if (
            not isinstance(devices, list)
            or not 1 <= len(devices) <= REVOCATION_BATCH
            or not all(isinstance(device, str) and ID.fullmatch(device) for device in devices)
        ):
            raise web.HTTPBadRequest()
        self.revoke_devices(devices)
        return web.Response(status=204)

    def app(self):
        app = web.Application(client_max_size=12 * 1024)
        app.cleanup_ctx.append(self.clients)
        app.on_response_prepare.append(secure_response)

        index_html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        version = ROOT / "viewer-version"
        if version.is_file():
            viewer_path = f"/static/rfb.{version.read_text().strip()}.js"
            if VIEWER_ASSET.fullmatch(viewer_path) and (ROOT / viewer_path[1:]).is_file():
                index_html = index_html.replace(VIEWER_SOURCE, viewer_path)

        async def index(_request):
            return web.Response(text=index_html, content_type="text/html")

        async def health(_request):
            return web.Response(text=self.node)

        app.router.add_get("/", index)
        app.router.add_get("/healthz", health)
        app.router.add_get("/api/server-availability", self.server_availability)
        app.router.add_post("/api/login", self.login)
        app.router.add_post("/api/logout", self.logout)
        app.router.add_post("/api/clear-workspace", self.clear_workspace)
        app.router.add_get("/api/status", self.status)
        app.router.add_post("/api/recover", self.recover)
        app.router.add_post("/api/stream-tickets", self.stream_tickets)
        app.router.add_get("/ave-stream/{action}", self.ip_stream, allow_head=False)
        app.router.add_post("/api/switch", self.switch)
        app.router.add_route("*", "/api/session/{action}", self.public)
        app.router.add_post(
            "/_ave/{mode:start|choose|start-chrome|choose-chrome|open-chrome}/{sid}",
            self.internal_start,
        )
        app.router.add_post("/_ave/logout-devices", self.internal_device_logouts)
        app.router.add_get("/_ave/availability", self.internal_availability)
        app.router.add_route("*", "/_ave/session/{sid}/{slot}/{action}", self.internal_session)
        app.router.add_static("/static/", ROOT / "static")
        app.router.add_static("/novnc/core/", ROOT / "noVNC-1.7.0" / "core")
        app.router.add_static("/novnc/vendor/", ROOT / "noVNC-1.7.0" / "vendor")
        return app


if __name__ == "__main__":
    config = Path("/etc/avenlurio-web")
    gateway = Gateway(
        (config / "node").read_text().strip(), json.loads((config / "auth.json").read_text())
    )
    web.run_app(
        gateway.app(), host="127.0.0.1", port=8765, access_log=None, print=None, handle_signals=True
    )
