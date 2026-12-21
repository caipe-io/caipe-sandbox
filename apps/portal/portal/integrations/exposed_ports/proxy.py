"""Preview virtual hosts are isolated from all portal HTTP and WebSocket routes."""

import asyncio
import http.client
import re
import socket
from uuid import uuid4
from urllib.parse import parse_qs, urlencode

from fastapi import HTTPException
from kubernetes.client import ApiException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.websockets import WebSocket, WebSocketDisconnect
from urllib3.exceptions import HTTPError
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import WebSocketException

from ...storage import StorageError
from ...telemetry import event
from .access import COOKIE, LAUNCH_PATH, SignInRequired, destination

HOST = re.compile(r"s-[a-f0-9]{32}-p[0-9]+\.")
REQUEST_HEADERS = {
    "accept",
    "accept-language",
    "content-type",
    "range",
    "if-none-match",
}
RESPONSE_HEADERS = {
    "content-type",
    "content-encoding",
    "location",
    "content-range",
    "etag",
    "last-modified",
}
LIMIT = 8 * 1024 * 1024
MAX_CONNECTIONS = 16
RECHECK_SECONDS = 5
WS_LIMIT = 1024 * 1024
ERRORS = (
    OSError,
    HTTPError,
    http.client.HTTPException,
    ApiException,
    StorageError,
    WebSocketException,
)


async def body(request, limit):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Preview request is too large")
        data.extend(chunk)
    return bytes(data)


def target_path(scope):
    path = scope["raw_path"]
    if scope["query_string"]:
        path += b"?" + scope["query_string"]
    if not path.startswith(b"/") or path.startswith(b"//"):
        raise HTTPException(400, "Invalid preview path")
    try:
        return path.decode("ascii")
    except UnicodeError:
        raise HTTPException(400, "Invalid preview path") from None


def request_app(sock, port, method, path, headers, payload):
    connection = http.client.HTTPConnection("localhost", port)
    connection.auto_open = False
    connection.sock = sock
    sock.settimeout(10)
    connection.request(method, path, body=payload or None, headers=headers)
    result = connection.getresponse()
    if result.status < 200:
        raise HTTPException(502, "Unsupported application response")
    content = result.read(LIMIT + 1)
    if len(content) > LIMIT:
        raise HTTPException(502, "Preview response is too large")
    headers = {
        k.lower(): v
        for k, v in result.getheaders()
        if k.lower() in RESPONSE_HEADERS
        and all(ord(c) >= 32 and ord(c) != 127 for c in v)
    }
    headers.update(
        {
            "cache-control": "no-store",
            "referrer-policy": "no-referrer",
            "cross-origin-opener-policy": "same-origin",
            "strict-transport-security": "max-age=31536000",
            "x-content-type-options": "nosniff",
            "content-security-policy": "frame-ancestors 'none'; worker-src 'none'",
        }
    )
    return Response(content, status_code=result.status, headers=headers)


async def relay_websocket(ws, sock, port, path):
    async with websocket_connect(
        f"ws://localhost:{port}{path}",
        sock=sock.dup(),
        proxy=None,
        subprotocols=ws.scope["subprotocols"] or None,
        max_size=WS_LIMIT,
        compression=None,
        open_timeout=5,
    ) as upstream:
        await ws.accept(subprotocol=upstream.subprotocol)

        async def send():
            while True:
                message = await ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                data = (
                    message["bytes"]
                    if message.get("bytes") is not None
                    else message["text"]
                )
                if len(data.encode() if isinstance(data, str) else data) > WS_LIMIT:
                    raise HTTPException(413, "Preview message is too large")
                await upstream.send(data)

        async def receive():
            async for message in upstream:
                if isinstance(message, str):
                    await ws.send_text(message)
                else:
                    await ws.send_bytes(message)

        tasks = [asyncio.create_task(fn()) for fn in (send, receive)]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def close_unused_socket(task):
    if not task.cancelled() and task.exception() is None:
        task.result().close()


class PreviewHosts:
    def __init__(self, app, *, portal, access, app_port=None):
        self.app_port = app_port
        self.app, self.portal, self.access = app, portal, access
        self.slots = asyncio.Semaphore(MAX_CONNECTIONS)
        self.connecting = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        host = next(
            (v.decode("latin1").lower() for k, v in scope["headers"] if k == b"host"),
            "",
        )
        host = host.removesuffix(":443").rstrip(".")
        local_host, local_port = scope.get("server") or ("", 0)
        app_listener = self.app_port is not None and local_port == self.app_port
        if app_listener:
            if (
                scope["type"] == "http"
                and scope["method"] == "GET"
                and scope["path"] == "/readyz"
                and host in {local_host, f"{local_host}:{local_port}", f"[{local_host}]:{local_port}"}
            ):
                try:
                    self.portal.state.drain.require_accepting()
                    await asyncio.to_thread(
                        self.portal.state.store.metadata.check_schema
                    )
                    result = Response(status_code=200)
                except (StorageError, HTTPException):
                    result = Response(status_code=503)
                return await result(scope, receive, send)
        elif not HOST.match(host):
            domain = self.access.platform.sharedRouting.domain
            domains = {domain} if domain else set()
            domains.update(route.domain for route in self.access.platform.routes.values())
            if not any(host.endswith("." + suffix) for suffix in domains):
                return await self.app(scope, receive, send)
        with self.portal.state.drain.track():
            return await self.proxy(scope, receive, send, host, app_listener)

    async def proxy(self, scope, receive, send, host, app_listener):
        ws = WebSocket(scope, receive, send) if scope["type"] == "websocket" else None
        request = ws if ws is not None else Request(scope, receive)
        route = None
        request_id = str(uuid4())
        try:
            if sum(h == b"host" for h, _ in scope["headers"]) != 1:
                raise HTTPException(404, "App unavailable")
            self.portal.state.drain.require_accepting()

            if self.slots.locked():
                raise HTTPException(503, "Preview capacity reached")
            async with self.slots:
                route = await asyncio.to_thread(
                    self.access.route, host, self.portal.state.store, app_listener=app_listener
                )
                result = await self.serve(request, ws, host, route[0])
        except HTTPException as exc:
            event(
                "exposed_port_access",
                category="audit",
                outcome="denied",
                request_id=request_id,
                sandbox_id=str(route[0]) if route else None,
                port=route[1] if route else None,
                status=exc.status_code,
                protocol=scope["type"],
            )
            result = PlainTextResponse(exc.detail, status_code=exc.status_code)
        except ERRORS:
            result = PlainTextResponse("Application unavailable", status_code=502)
        except WebSocketDisconnect:
            return
        if ws is None:
            result.headers["X-Request-ID"] = request_id
            await result(scope, receive, send)
        elif ws.client_state.name != "DISCONNECTED":
            await ws.close(code=1008 if result is not None else 1000)

    async def serve(self, request, ws, host, sandbox_id):
        store = self.portal.state.store
        origin = request.headers.get("origin")
        if ws is None and request.url.path == LAUNCH_PATH:
            if request.method != "POST" or origin != store.settings.origin.rstrip("/"):
                raise HTTPException(403, "Open the preview from the portal")
            raw = await asyncio.wait_for(body(request, 4096), 5)
            ticket = parse_qs(raw.decode("ascii", errors="replace")).get(
                "ticket", [""]
            )[0]
            session, path, max_age = await asyncio.to_thread(
                self.access.redeem, store, ticket, host
            )
            result = RedirectResponse(
                path,
                303,
                headers={"cache-control": "no-store", "referrer-policy": "no-referrer"},
            )
            result.set_cookie(
                COOKIE,
                session,
                max_age=max_age,
                secure=True,
                httponly=True,
                samesite="lax",
            )
            return result
        if (
            ws is not None or request.method not in {"GET", "HEAD"}
        ) and origin != "https://" + host:
            raise HTTPException(403, "Preview origin mismatch")
        if ws is None and (
            request.method
            not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
            or request.headers.get("service-worker")
        ):
            raise HTTPException(405, "Unsupported preview request")
        token = request.cookies.get(COOKIE)
        args = (store, token, host)
        try:
            target, port, revision = await asyncio.to_thread(self.access.target, *args)
        except SignInRequired:
            if (
                ws is not None
                or request.method != "GET"
                or request.headers.get("sec-fetch-mode") != "navigate"
                or request.headers.get("sec-fetch-dest") != "document"
            ):
                raise
            sandbox, port_number = await asyncio.to_thread(
                self.access.route, host, store
            )
            settings = store.settings
            url = f"{settings.origin.rstrip('/')}{settings.base_path}/preview/{sandbox.hex}/{port_number}"
            params = {"path": destination(target_path(request.scope))}
            if not HOST.match(host):
                params["app_host"] = host
            query = urlencode(params)
            return RedirectResponse(
                f"{url}?{query}",
                303,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        payload = (
            await asyncio.wait_for(body(request, LIMIT), 10) if ws is None else None
        )
        path = target_path(request.scope)
        # A Kubernetes upgrade may outlive its caller. Bound outstanding handshakes
        # and close the returned socket if the browser has already gone away.
        if len(self.connecting) >= MAX_CONNECTIONS:
            raise HTTPException(503, "Preview forwarding is busy")
        opening = asyncio.create_task(asyncio.to_thread(target.open_socket, port))
        self.connecting.add(opening)
        opening.add_done_callback(self.connecting.discard)
        try:
            sock = await asyncio.wait_for(asyncio.shield(opening), 10)
        except (TimeoutError, asyncio.CancelledError):
            opening.add_done_callback(close_unused_socket)
            raise
        task = None
        try:
            if ws is not None:
                task = asyncio.create_task(relay_websocket(ws, sock, port, path))
            else:
                headers = {
                    k: v for k, v in request.headers.items() if k in REQUEST_HEADERS
                }
                task = asyncio.create_task(
                    asyncio.to_thread(
                        request_app, sock, port, request.method, path, headers, payload
                    )
                )
            deadline = asyncio.get_running_loop().time() + (
                self.access.platform.sessionSeconds if ws is not None else 15
            )
            while asyncio.get_running_loop().time() < deadline:
                done, _ = await asyncio.wait({task}, timeout=RECHECK_SECONDS)
                if done:
                    result = task.result()
                    if ws is None:
                        self.portal.state.activity.record(
                            sandbox_id, "app", exposure=revision, error=500 <= result.status_code < 600
                        )
                    return result
                current, current_port, current_revision = await asyncio.to_thread(
                    self.access.target, *args
                )
                if (current.identity, current_port, current_revision) != (
                    target.identity,
                    port,
                    revision,
                ):
                    raise HTTPException(403, "Preview workload changed")
            raise HTTPException(504, "Preview connection expired")
        finally:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
