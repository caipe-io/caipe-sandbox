"""Preview virtual hosts are isolated from all portal HTTP and WebSocket routes."""

import asyncio
import http.client
import re
import socket
import time
from contextlib import ExitStack
from functools import partial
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
from .capacity import Capacity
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
RECHECK_SECONDS = 3
GRANT_SECONDS = 5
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


def validate_headers(headers):
    for name in ("origin", "content-length", "transfer-encoding"):
        values = headers.getlist(name)
        if len(values) > 1 or (values and re.search(r"[,\s]", values[0])):
            raise HTTPException(400, "Ambiguous application headers")
    if (
        not headers.get("host")
        or ("content-length" in headers and "transfer-encoding" in headers)
        or ("content-length" in headers and not re.fullmatch(r"[0-9]+", headers["content-length"]))
        or ("transfer-encoding" in headers and headers["transfer-encoding"].lower() != "chunked")
    ):
        raise HTTPException(400, "Invalid application headers")


class PreviewHosts:
    def __init__(self, app, *, portal, access, app_port=None):
        self.app_port = app_port
        self.app, self.portal, self.access = app, portal, access
        self.capacity = Capacity(access.platform)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        hosts = [v for k, v in scope["headers"] if k == b"host"]
        if len(hosts) > 1 or (hosts and re.search(rb"[,\s]", hosts[0])):
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await PlainTextResponse("Invalid host", 400)(scope, receive, send)
        host = hosts[0].decode("latin1").lower() if hosts else ""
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
        with self.portal.state.drain.track(), ExitStack() as stack:
            return await self.proxy(scope, receive, send, host, app_listener, stack)

    async def proxy(self, scope, receive, send, host, app_listener, stack):
        ws = WebSocket(scope, receive, send) if scope["type"] == "websocket" else None
        request = ws if ws is not None else Request(scope, receive)
        route = None
        request_id = str(uuid4())
        try:
            validate_headers(request.headers)
            self.portal.state.drain.require_accepting()
            route = await self.capacity.resolve(
                self.access.route, host, self.portal.state.store, app_listener=app_listener
            )
            run = stack.enter_context(self.capacity.admit(route[0]))
            result = await self.serve(request, ws, host, route, app_listener, run)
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
        except TimeoutError:
            result = PlainTextResponse("Application timed out", status_code=504)
        except ERRORS:
            result = PlainTextResponse("Application unavailable", status_code=502)
        except WebSocketDisconnect:
            return
        if ws is None:
            result.headers["X-Request-ID"] = request_id
            await result(scope, receive, send)
        elif ws.client_state.name != "DISCONNECTED":
            await ws.close(code=1008 if result is not None else 1000)

    async def serve(self, request, ws, host, route, app_listener, run):
        store = self.portal.state.store
        origin = request.headers.get("origin")
        if ws is None and request.url.path == LAUNCH_PATH:
            if request.method != "POST" or origin != store.settings.origin.rstrip("/"):
                raise HTTPException(403, "Open the preview from the portal")
            raw = await asyncio.wait_for(body(request, 4096), 5)
            ticket = parse_qs(raw.decode("ascii", errors="replace")).get(
                "ticket", [""]
            )[0]
            async with asyncio.timeout(GRANT_SECONDS):
                session, path, max_age = await run(
                    self.capacity.policy, self.access.redeem, store, ticket, host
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
        check = partial(
            self.access.target, store, token, host, app_listener=app_listener, expected=route
        )
        try:
            async with asyncio.timeout(GRANT_SECONDS):
                target, port, revision, expires = await run(self.capacity.policy, check)
        except SignInRequired:
            if (
                ws is not None
                or request.method != "GET"
                or request.headers.get("sec-fetch-mode") != "navigate"
                or request.headers.get("sec-fetch-dest") != "document"
            ):
                raise
            sandbox, port_number = route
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
        async with asyncio.timeout(10):
            sock = await run(
                self.capacity.io, target.open_socket, port, cleanup=lambda late: late.close()
            )

        clock = asyncio.get_running_loop().time
        deadline = clock() + (self.access.platform.sessionSeconds if ws is not None else 15)
        if expires is not None:
            deadline = min(deadline, clock() + expires - time.time())

        async def renew(previous_deadline):
            started = clock()
            until = min(deadline, started + GRANT_SECONDS)
            async with asyncio.timeout_at(min(previous_deadline, until)):
                current, number, rev, _ = await run(self.capacity.policy, check)
            if clock() >= min(previous_deadline, until):
                raise HTTPException(504, "Application authorization expired")
            if (current.identity, number, rev) != (target.identity, port, revision):
                raise HTTPException(403, "Application binding changed")
            return started, until

        task = None
        try:
            # The upload and provider handshake can outlive the original grant.
            checked, until = await renew(deadline)
            if ws is not None:
                task = asyncio.create_task(relay_websocket(ws, sock, port, path))
            else:
                headers = {
                    k: v for k, v in request.headers.items() if k in REQUEST_HEADERS
                }
                task = asyncio.create_task(run(
                    self.capacity.io, request_app, sock, port, request.method, path, headers, payload
                ))
            while True:
                due = min(until, checked + RECHECK_SECONDS)
                done, _ = await asyncio.wait({task}, timeout=max(0, due - clock()))
                if clock() >= until:
                    raise HTTPException(504, "Application authorization expired")
                if done:
                    result = task.result()
                    if ws is None:
                        self.portal.state.activity.record(
                            route[0], "app", exposure=revision, error=500 <= result.status_code < 600
                        )
                    return result
                checked, until = await renew(until)
        finally:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
