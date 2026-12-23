"""Contract checks shared by HTTP, WebSockets and both app listeners."""

import asyncio
import json
import socket
import threading
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from portal.integrations.exposed_ports import proxy
from portal.integrations.exposed_ports.profile import Platform
from portal.integrations.preview_target import PreviewTarget


CASES = json.loads(Path(__file__).with_name("app_request_cases.json").read_text())


@pytest.fixture
def app():
    drain = SimpleNamespace(track=nullcontext, require_accepting=Mock())
    state = SimpleNamespace(store=Mock(), activity=Mock(), drain=drain)
    platform = Platform(
        enabled=True, domain="example.test",
        ingress={"className": "test", "tlsSecret": "test"},
        sharedRouting={"domain": "example.test"},
        maxConcurrentRequests=3, maxConcurrentRequestsPerSandbox=1,
    )
    access = Mock(platform=platform)
    access.route.side_effect = lambda host, *_args, **_kw: (
        host.split("-")[0].split(".")[0], 3000 if "-alt" in host else 8080
    )
    peers = []
    def connect(_port):
        front, back = socket.socketpair()
        peers.append(back)
        back.settimeout(1)
        back.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        return front

    access.target.side_effect = lambda *a, expected, **kw: (
        PreviewTarget("pod", connect), expected[1], "grant", None
    )
    handler = proxy.PreviewHosts(Mock(), portal=SimpleNamespace(state=state),
                                 access=access, app_port=8001)
    handler.peers = peers
    yield handler
    for peer in peers:
        peer.close()


async def request(app, host="app.example.test", *, headers=None, ws=False,
                  listener=8001, receive=None, path="/", method="POST"):
    if headers is None:
        headers = [("origin", "https://" + host)]
    events = []
    async def send(message):
        events.append(message)

    async def empty():
        return {"type": "http.request", "body": b""}

    scope = {
        "type": "websocket" if ws else "http", "method": method,
        "headers": [(k.encode(), v.encode()) for k, v in [("host", host), *headers]],
        "scheme": "wss" if ws else "https", "server": ("127.0.0.1", listener),
        "raw_path": path.encode(), "path": path, "query_string": b"", "subprotocols": [],
    }
    await app(scope, receive or empty, send)
    return events[0]["code" if ws else "status"]


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("listener", [8000, 8001])
def test_headers_before_lookup(app, case, listener):
    status = asyncio.run(request(app, headers=case["headers"], listener=listener))
    assert status == case["status"]
    if status == 400:
        app.access.route.assert_not_called()
    if status != 200:
        assert not app.peers


def test_reject_duplicate_origins_before_launch_and_websocket(app):
    for ws, path in [(False, "/.caipe/launch"), (True, "/")]:
        result = asyncio.run(request(app, ws=ws, path=path, headers=CASES[0]["headers"]))
        assert result == (1008 if ws else 400)
    app.access.route.assert_not_called()
    app.access.redeem.assert_not_called()


def test_active_upload_reserves_all_ports_but_leaves_other_apps_available(app):
    async def exercise():
        gate = asyncio.Event()
        async def hold():
            gate.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(request(app, receive=hold))
        await asyncio.wait_for(gate.wait(), 2)
        try:
            assert await request(app, "app-alt.example.test", listener=8000) == 429
            assert await request(app, ws=True) == 1008
            assert await request(app, "other.example.test") == 200
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not app.capacity.active
        assert await request(app) == 200

    asyncio.run(exercise())


@pytest.mark.parametrize("ws", [False, True])
@pytest.mark.parametrize("changed", ["permission", "workload", "revision"])
def test_verify_before_any_application_bytes(app, ws, changed):
    client, guest = socket.socketpair()
    with guest:
        first = (PreviewTarget("pod", lambda port: client), 8080, "grant", None)
        second = {
            "permission": HTTPException(403, "withdrawn"),
            "workload": (PreviewTarget("replacement", None), 8080, "grant", None),
            "revision": (first[0], 8080, "changed", None),
        }[changed]
        app.access.target.side_effect = [first, second]
        assert asyncio.run(request(app, ws=ws)) == (1008 if ws else 403)
        guest.settimeout(1)
        assert guest.recv(1) == b""


def test_cancelled_handshake_keeps_capacity_until_worker_exits(app):
    started, release = threading.Event(), threading.Event()
    client, guest = socket.socketpair()

    def connect(_):
        started.set()
        assert release.wait(5)
        return client

    app.access.target.side_effect = None
    app.access.target.return_value = (PreviewTarget("pod", connect), 8080, "grant", None)

    async def exercise():
        task = asyncio.create_task(request(app))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await request(app) == 429
        release.set()
        async with asyncio.timeout(2):
            while app.capacity.active:
                await asyncio.sleep(0.01)
        assert client.fileno() == -1

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        guest.close()
        client.close()


def test_stalled_renewal_closes_both_directions_on_deadline(app, monkeypatch):
    client, guest = socket.socketpair()
    stalled, release = threading.Event(), threading.Event()
    monkeypatch.setattr(proxy, "RECHECK_SECONDS", 0.05)
    monkeypatch.setattr(proxy, "GRANT_SECONDS", 0.3)

    def verify(*args, **kwargs):
        if app.access.target.call_count > 2:
            stalled.set()
            assert release.wait(5)
        return PreviewTarget("pod", lambda port: client), 8080, "grant", None

    app.access.target.side_effect = verify

    async def exercise():
        assert await asyncio.wait_for(request(app), 2) == 504
        assert stalled.is_set()
        assert guest.recv(4096).startswith(b"POST ")
        assert guest.recv(1) == b""
        assert await request(app) == 429
        release.set()
        async with asyncio.timeout(2):
            while app.capacity.active:
                await asyncio.sleep(0.01)

    try:
        guest.settimeout(1)
        asyncio.run(exercise())
    finally:
        release.set()
        guest.close()
        client.close()


def test_full_replica_rejects_before_lookup_and_preserves_readiness(app):
    async def exercise():
        with app.capacity.admit("a"), app.capacity.admit("b"), app.capacity.admit("c"):
            assert await request(app) == 503
            assert await request(app, ws=True) == 1008
            app.access.route.assert_not_called()
            assert await request(app, "127.0.0.1:8001", path="/readyz", method="GET") == 200
        assert await request(app) == 200

    asyncio.run(exercise())


def test_expired_session_cannot_forward_after_setup(app):
    client, guest = socket.socketpair()
    with client, guest:
        app.access.target.side_effect = None
        app.access.target.return_value = (PreviewTarget("pod", lambda port: client), 8080, "rev", 1)
        assert asyncio.run(request(app)) == 504
        guest.settimeout(1)
        assert guest.recv(1) == b""
