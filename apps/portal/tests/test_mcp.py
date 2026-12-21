"""Real MCP wire/auth tests and live subprocess sessions through a fake provider."""

import asyncio
import json
import logging
import os
import selectors
import subprocess
import sys
import time
from copy import deepcopy
from dataclasses import replace
from uuid import UUID

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client

from portal.app import create_app
from portal.execution import ExecutionTarget
from portal.mcp.auth import MCPPolicy
from portal.sandboxes import Store
from portal.namespaces import UserNamespaces
from portal.storage import MCPConfiguration
from test_portal import HEADERS, OWNER, OTHER, SETTINGS, Kubernetes, Omnigent

URL = "http://localhost/agent-sandbox-portal/api/mcp"
ISSUER = "http://localhost/issuer"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC = {
    **jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True),
    "kid": "test",
    "use": "sig",
}


def access(email=OWNER, **changes):
    claims = {
        "iss": ISSUER,
        "aud": URL,
        "sub": email,
        "email": email,
        "email_verified": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
        "scope": "sandbox:mcp",
        **changes,
    }
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "test"})


class LocalExecution:
    """Exec adapter for tests only; launches no network, SSH or tunnel server."""

    def __init__(self, command, **kwargs):
        self.process = subprocess.Popen(
            [sys.executable, *command[1:]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.selector = selectors.DefaultSelector()
        self.buffers = {"stdout": bytearray(), "stderr": bytearray()}
        for name in self.buffers:
            stream = getattr(self.process, name)
            os.set_blocking(stream.fileno(), False)
            self.selector.register(stream, selectors.EVENT_READ, name)

    def write_stdin(self, data):
        self.process.stdin.write(data.encode())
        self.process.stdin.flush()

    def is_open(self):
        return self.process.poll() is None

    def update(self, timeout=0):
        for key, _ in self.selector.select(timeout):
            data = os.read(key.fd, 65536)
            if data:
                self.buffers[key.data].extend(data)
            else:
                self.selector.unregister(key.fileobj)

    def read_stdout(self, timeout=0):
        self.update(0)
        data = bytes(self.buffers["stdout"])
        self.buffers["stdout"].clear()
        return data.decode(errors="replace")

    def read_stderr(self, timeout=0):
        self.update(0)
        data = bytes(self.buffers["stderr"])
        self.buffers["stderr"].clear()
        return data.decode(errors="replace")

    @property
    def returncode(self):
        return self.process.poll()

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.selector.close()
        self.process.stdout.close()
        self.process.stderr.close()


def fixture_app(*, browser_mode=None, settings_overrides=None, **changes):
    policy = {
        "enabled": True,
        "resource_url": URL,
        "issuer": ISSUER,
        "jwks_url": "http://localhost/jwks",
        "foreground_wait_seconds": 1,
        **changes,
    }
    settings = replace(
        SETTINGS,
        origin="http://localhost",
        session_secret="test-session-secret-" * 3,
        mcp_policy=json.dumps(policy),
        reconcile_interval_seconds=0,
    )
    if browser_mode:
        settings = replace(
            settings,
            auth_mode=browser_mode,
            origin="https://sandbox.example.com",
            oidc_policy=json.dumps({"issuer": "https://login.example.com", "client_id": "portal", "default_role": "user"}),
            oidc_client_secret="test-oidc-client-secret",
            caipe_verification_key="test-hosted-app-key-" * 3,
        )
    settings = replace(settings, **(settings_overrides or {}))
    kube = Kubernetes()
    store = Store(
        settings,
        custom=kube,
        core=kube,
        namespaces=UserNamespaces(settings, kube, kube, kube),
        metadata=kube.metadata,
    )
    sandbox = store.create(OWNER)
    identity = str(sandbox.record.id)
    store.configure_mcp(identity, OWNER, MCPConfiguration(enabled=True), sandbox.record.revision)
    created = []

    def execution(sandbox, **kwargs):
        def connector(command, **options):
            stream = LocalExecution(command, **options)
            if command[-2]=="start":
                created.append(stream)
            return stream

        return ExecutionTarget(("test", identity), sandbox.scope, sandbox.uid, connector)

    store.integrations.execution = execution
    app = create_app(settings, store, Omnigent())
    original = app.state.mcp.verifier
    original.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"keys": [PUBLIC]})))
    return app, store, kube, identity, created


async def call_client(app, bearer, fn):
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        headers={"Authorization": "Bearer " + bearer},
    ) as http:
        async with streamable_http_client(URL, http_client=http) as (read, write):
            async with ClientSession(read, write) as client:
                return await fn(client)


def test_standard_client_foreground_background_output_and_cancel(caplog):
    caplog.set_level(logging.INFO)

    async def scenario():
        app, store, kube, identity, created = fixture_app()
        async with app.router.lifespan_context(app):

            async def workflow(client):
                await client.initialize()
                tools = await client.list_tools()
                assert {t.name for t in tools.tools} == {
                    "list_sandboxes",
                    "get_sandbox",
                    "get_sandbox_update",
                    "check_app_health",
                    "run_command",
                    "read_execution",
                    "inspect_workspace", "read_workspace_file", "save_workspace_file",
                    "preview_service_changes", "apply_service_changes",
                    "cancel_execution",
                }
                listing = await client.call_tool("list_sandboxes", {})
                assert (
                    listing.structured_content["sandboxes"][0]["sandbox_id"] == identity
                )
                done = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "printf 'hello'; printf 'problem' >&2; exit 7",
                    },
                )
                assert not done.is_error
                result = done.structured_content
                session = result["session_id"]
                stdout, stderr = result["stdout"], result["stderr"]
                async with asyncio.timeout(30):
                    while result["state"] in {"starting", "running"}:
                        read = await client.call_tool(
                            "read_execution",
                            {
                                "sandbox_id": identity,
                                "session_id": session,
                                "cursor": result["next_cursor"],
                                "wait_ms": 500,
                            },
                        )
                        assert not read.is_error
                        result = read.structured_content
                        assert result["session_id"] == session
                        stdout += result["stdout"]
                        stderr += result["stderr"]
                assert (
                    result["sandbox_id"],
                    result["state"],
                    stdout,
                    stderr,
                    result["exit_code"],
                ) == (identity, "completed", "hello", "problem", 7)
                started = await client.call_tool(
                    "run_command",
                    {
                        "sandbox_id": identity,
                        "command": "printf 'started'; sleep 30",
                        "run_in_background": True,
                    },
                )
                s = started.structured_content
                assert s["sandbox_id"] == identity and s["session_id"]
                read = await client.call_tool(
                    "read_execution",
                    {"sandbox_id": identity, "session_id": s["session_id"]},
                )
                assert read.structured_content["sandbox_id"] == identity
                cancelled = await client.call_tool(
                    "cancel_execution",
                    {"sandbox_id": identity, "session_id": s["session_id"]},
                )
                assert cancelled.structured_content["cancel_requested"]
                for _ in range(60):
                    end = await client.call_tool(
                        "read_execution",
                        {
                            "sandbox_id": identity,
                            "session_id": s["session_id"],
                            "cursor": read.structured_content["next_cursor"],
                            "wait_ms": 100,
                        },
                    )
                    if end.structured_content["state"] == "completed":
                        break
                    read = end
                assert end.structured_content["state"] == "completed"
                assert end.structured_content["exit_code"] != 0
                assert len(created) == 2

            await call_client(app, access(), workflow)

    asyncio.run(scenario())
    events = [
        getattr(record, "event_fields", {})
        for record in caplog.records
        if record.message == "mcp_execution"
    ]
    assert events and all(
        event["sandbox_id"] and event["session_id"] for event in events
    )
    assert all(
        event["actor"] == OWNER and event["client_id"] == OWNER for event in events
    )
    assert any(
        event["outcome"] == "completed" and event["duration_ms"] >= 0
        for event in events
    )
    assert "printf 'hello'" not in caplog.text and "printf 'started'" not in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": "https://another.example/mcp"},
        {"iss": "https://wrong.example"},
        {"exp": 1},
        {"email_verified": False},
        {"sub": ""},
        {"scope": "unrelated"},
    ],
)
def test_invalid_tokens_fail_closed_without_browser_fallback(changes):
    app, *_ = fixture_app()
    with TestClient(app) as browser:
        response = browser.post(
            URL,
            headers={
                "Authorization": "Bearer " + access(**changes),
                "Cookie": "session=alice",
            },
            json={},
        )
        assert response.status_code in {401, 403}
        assert "resource_metadata" in response.headers["www-authenticate"]


def test_discovery_and_missing_bearer():
    app, *_ = fixture_app()
    with TestClient(app) as browser:
        metadata = browser.get("http://localhost/.well-known/oauth-protected-resource/agent-sandbox-portal/api/mcp")
        assert metadata.status_code == 200 and metadata.json()["resource"] == URL
        assert metadata.json()["scopes_supported"] == ["sandbox:mcp"]
        assert browser.post(URL, headers={"Cookie": "session=alice"}, json={}).status_code == 401


@pytest.mark.parametrize("portal_url", ["", "https://portal.example.com/host/apps/sandbox"])
def test_management_context_is_available_without_guessing_a_portal_url(portal_url):
    async def scenario():
        app, store, _, identity, created = fixture_app(portal_url=portal_url)
        async with app.router.lifespan_context(app):

            async def workflow(client):
                initialized = await client.initialize()
                assert initialized.server_info.name == "caipe-sandboxes"
                listing = await client.call_tool("list_sandboxes", {})
                context = listing.structured_content["management"]
                assert context["portal_url"] == (portal_url or None)
                assert context["message"] in initialized.instructions
                assert "sharing" in context["message"] and "MCP access" in context["message"]
                if portal_url:
                    assert portal_url in context["message"]
                else:
                    assert "not configured" in context["message"]
                    assert "Do not guess" in context["message"]
                    assert "http" not in context["message"]
                details = await client.call_tool("get_sandbox", {"sandbox_id": identity})
                assert details.structured_content["management"] == context
                assert details.structured_content["sandbox_id"] == identity
                record = store.metadata.get_sandbox(UUID(identity))
                store.configure_mcp(identity, OWNER, MCPConfiguration(enabled=False), record.revision)
                empty = await client.call_tool("list_sandboxes", {})
                assert empty.structured_content["sandboxes"] == []
                assert empty.structured_content["management"] == context
                denied = await client.call_tool("get_sandbox", {"sandbox_id": identity})
                assert denied.is_error
                assert denied.structured_content["management"] == context
                assert denied.structured_content["sandbox_id"] == identity

            await call_client(app, access(), workflow)
            assert created == []

    asyncio.run(scenario())


def test_sharing_opt_in_immutable_ids_and_role_checks():
    async def scenario():
        app, store, kube, identity, created = fixture_app()
        async with app.router.lifespan_context(app):
            record = store.metadata.get_sandbox(UUID(identity))
            store.metadata.set_scope_grants(
                record.id, {OTHER: "view"}, expected_revision=record.revision
            )

            async def denied(client):
                await client.initialize()
                launches = len(created)
                response = await client.call_tool(
                    "run_command", {"sandbox_id": identity, "command": "echo forbidden"}
                )
                assert (
                    response.is_error
                    and response.structured_content["sandbox_id"] == identity
                )
                probe = await client.call_tool(
                    "check_app_health", {"sandbox_id": identity, "port": 8080}
                )
                assert probe.is_error and len(created) == launches
                assert response.structured_content["next_action"]

            await call_client(app, access(OTHER), denied)
            record = store.metadata.get_sandbox(UUID(identity))
            store.metadata.set_scope_grants(
                record.id, {OTHER: "shell"}, expected_revision=record.revision
            )

            async def allowed(client):
                await client.initialize()
                response = await client.call_tool(
                    "run_command", {"sandbox_id": identity, "command": "printf shared"}
                )
                assert response.structured_content["stdout"] == "shared"

            await call_client(app, access(OTHER), allowed)
            record = store.metadata.get_sandbox(UUID(identity))
            store.configure_mcp(
                identity, OWNER, MCPConfiguration(enabled=False), record.revision
            )
            await call_client(app, access(OWNER), denied)
            assert len(created) == 1

    asyncio.run(scenario())


def test_portal_owner_confirmation_api_revision_and_no_native_mutation():
    app, store, kube, identity, _ = fixture_app()
    before = deepcopy(kube.items)
    with TestClient(app) as browser:
        record = store.metadata.get_sandbox(UUID(identity))
        url = SETTINGS.base_path + "/api/sandboxes/" + identity + "/mcp"
        response = browser.put(
            url,
            headers={**HEADERS, "Origin": "http://localhost"},
            json={"revision": record.revision, "mcp": {"enabled": False}},
        )
        assert response.status_code == 200 and response.json()["mcp"] == {
            "enabled": False
        }
        stale = browser.put(
            url,
            headers={**HEADERS, "Origin": "http://localhost"},
            json={"revision": record.revision, "mcp": {"enabled": True}},
        )
        assert stale.status_code == 409
        forbidden = browser.put(
            url,
            headers={"Cookie": "session=bob", "Origin": "http://localhost"},
            json={"revision": record.revision + 1, "mcp": {"enabled": True}},
        )
        assert forbidden.status_code == 404
    assert kube.items == before


@pytest.mark.parametrize(
    "change",
    [
        {"algorithms": ["HS256"]},
        {"resource_url": "http://remote.example/mcp"},
        {"issuer": "https://user:pass@idp.example"},
        {"execute_scope": 'bad"scope'},
        {"portal_url": "http://portal.example/manage"},
        {"portal_url": "javascript:alert(1)"},
        {"portal_url": "https://:password@portal.example/manage"},
        {"portal_url": "https://portal.example/manage?token=credential"},
    ],
)
def test_operator_configuration_is_strict(change):
    with pytest.raises(ValueError):
        MCPPolicy.model_validate(
            {
                "enabled": True,
                "resource_url": URL,
                "issuer": ISSUER,
                "jwks_url": "http://localhost/jwks",
                **change,
            }
        )


@pytest.mark.parametrize("browser_mode", ["oidc", "caipe"])
def test_mcp_uses_its_own_issuer_in_both_browser_login_modes(browser_mode):
    async def scenario():
        app, _, _, identity, _ = fixture_app(browser_mode=browser_mode)
        async with app.router.lifespan_context(app):

            async def commands(client):
                await client.initialize()
                result = await client.call_tool(
                    "run_command",
                    {"sandbox_id": identity, "command": "printf independent"},
                )
                assert result.structured_content["stdout"] == "independent"

            await call_client(app, access(), commands)

    asyncio.run(scenario())


def test_explicit_distinct_scopes_remain_supported():
    async def scenario():
        app, *_ = fixture_app(read_scope="custom:read", execute_scope="custom:exec")
        async with app.router.lifespan_context(app):

            async def listing(client):
                await client.initialize()
                assert (await client.call_tool("list_sandboxes", {})).is_error is False

            await call_client(app, access(scope="custom:read custom:exec"), listing)

    asyncio.run(scenario())


@pytest.mark.parametrize("custom_names", [False, True])
def test_owner_manages_allowed_ports_through_mcp(monkeypatch, custom_names):
    from portal.integrations.exposed_ports import kubernetes_ingress, reconcile
    from test_exposed_ports import MULTI_CLASS

    profiles = json.loads(SETTINGS.profiles)
    offered = next(p for p in profiles if p["id"] == SETTINGS.default_profile)
    offered["integrations"] = {
        "agentSandbox": offered.pop("agentSandbox"),
        "exposedPorts": {"allowedPorts": [3000, 8080, 9999]},
    }
    app, store, kube, identity, _ = fixture_app(
        browser_mode="oidc",
        settings_overrides={
            "profiles": json.dumps(profiles),
            "exposed_ports": json.dumps({**MULTI_CLASS, "customNames": {"enabled":custom_names, "reserved":["sso"]}}),
        },
    )
    (cr,) = kube.items.values()
    cr["status"] = {
        "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}]
    }

    async def no_periodic_work(*_):
        return

    monkeypatch.setattr(reconcile, "maintain", no_periodic_work)
    monkeypatch.setattr(
        kubernetes_ingress.KubernetesIngress,
        "statuses",
        lambda self, settings, record, platform, entries: {
            key: {"ready": True, "status": "Route observed"} for key in entries
        },
    )
    target = {"sandbox_id": identity}

    async def owner(client):
        setup = await client.initialize()
        assert "list_exposed_ports" in setup.instructions
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert tools["list_exposed_ports"].annotations.read_only_hint
        assert tools["expose_port"].annotations.idempotent_hint
        assert "save_workspace_file" in tools["expose_port"].description
        assert "remove_exposed_port" in tools["expose_port"].description
        assert "default_route" in tools["list_exposed_ports"].description
        assert tools["remove_exposed_port"].annotations.destructive_hint
        details = await client.call_tool("get_sandbox", target)
        assert details.structured_content["exposed_ports"] == {
            "allowed_ports": [3000, 8080],
            "custom_names": custom_names,
            "can_manage": True,
        }
        listing = await client.call_tool("list_exposed_ports", target)
        await app.state.activity.flush()
        record = store.metadata.get_sandbox(identity)
        activity = app.state.activity.summaries([record])[str(identity)]
        assert activity["calls"] == 2 and activity["mcp"]["actor"] == record.owner
        assert listing.structured_content["custom_names"] is custom_names
        assert "request the user" in tools["expose_port"].description
        assert listing.structured_content["available_ports"] == [3000, 8080]
        assert listing.structured_content["default_route"] == "internal"
        for port in (9999, 8000, True):
            assert (
                await client.call_tool("expose_port", {**target, "port": port})
            ).is_error
        assert [c["name"] for c in listing.structured_content["ingress_classes"]] == ["internal", "external"]
        named = {**target, "port": 8080, "ingress_class": "external", "custom_name": "xyz"}
        if custom_names:
            denied = await client.call_tool("expose_port", {**named, "custom_name": "sso"})
            assert denied.is_error
            assert denied.structured_content["code"] == "CUSTOM_NAME_DENIED"
            assert "reserved by your platform" in denied.structured_content["message"]
            assert "omit custom_name" in denied.structured_content["next_action"]
            assert denied.structured_content["retryable"] is False
            assert not store.metadata.exposed_port_entries(identity)
        result = await client.call_tool("expose_port", named)
        assert result.is_error is (not custom_names)
        for port in (3000, 8080):
            assert not (
                await client.call_tool("expose_port", {**target, "port": port, "ingress_class": "external" if port == 8080 else "internal"})
            ).is_error
        original = store.metadata.exposed_port_entries(identity)
        conflict = await client.call_tool("expose_port", {**target, "port": 3000, "ingress_class": "external"})
        assert conflict.is_error
        assert not (
            await client.call_tool("expose_port", {**target, "port": 3000})
        ).is_error
        assert store.metadata.exposed_port_entries(identity) == original
        for _ in range(2):
            removed = await client.call_tool(
                "remove_exposed_port", {**target, "port": 3000}
            )
            assert not removed.is_error
            assert removed.structured_content["available_ports"] == [3000]
            (exposed,) = removed.structured_content["exposures"]
            assert exposed == {
                "port": 8080,
                "ingress_class": "external",
                "ready": True,
                "status": "Route observed",
                "sharing": "private",
                "url": "https://xyz.apps.example.net/" if custom_names else f"https://s-{UUID(identity).hex}-p8080.apps.example.net/",
            }
        assert (
            store.metadata.exposed_port_entries(identity)["8080"]
            == original["8080"]
        )

        if custom_names:
            # Browser sharing is owner-managed. MCP must preserve the exact audience.
            entry = original["8080"]
            record = store.metadata.get_sandbox(UUID(identity))
            people = {"mode": "people", "people": [OTHER]}
            store.metadata.save_exposed_port(record.id, 8080, entry["revision"],
                                            {**entry["desired"], "sharing": people}, record.revision)
            updated = {**target, "port": 8080, "custom_name": "new-name"}
            for _ in range(2):
                response = await client.call_tool("expose_port", updated)
                assert not response.is_error, response.structured_content
                item, = response.structured_content["exposures"]
                assert item["ingress_class"] == "external" and item["sharing"] == "people"
                assert item["pending_url"] == "https://new-name.apps.example.net/"
            assert store.metadata.exposed_port_entries(identity)["8080"]["desired"]["sharing"] == people
            conflict = await client.call_tool("expose_port", {**updated, "custom_name": "xyz"})
            assert conflict.structured_content["code"] == "EXPOSURE_CONFLICT"

    async def denied(client):
        await client.initialize()
        for tool, args in [
            ("list_exposed_ports", target),
            ("expose_port", {**target, "port": 3000}),
            ("remove_exposed_port", {**target, "port": 8080}),
        ]:
            response = await client.call_tool(tool, args)
            assert (
                response.is_error
                and response.structured_content["sandbox_id"] == identity
            )

    async def scenario():
        async with app.router.lifespan_context(app):
            await call_client(app, access(), owner)
            record = store.metadata.get_sandbox(UUID(identity))
            record = store.metadata.set_scope_grants(
                record.id, {OTHER: "shell"}, expected_revision=record.revision
            )
            await call_client(app, access(OTHER), denied)
            store.configure_mcp(
                identity, OWNER, MCPConfiguration(enabled=False), record.revision
            )
            await call_client(app, access(), denied)
            assert store.metadata.exposed_port_entries(identity)["8080"][
                "desired"
            ]["enabled"]

    asyncio.run(scenario())


def test_workspace_tools_recheck_access_and_forward_reviewed_revisions(caplog):
    from unittest.mock import Mock
    from fastapi import HTTPException

    caplog.set_level(logging.INFO)
    app, store, kube, identity, _ = fixture_app()
    target = {"sandbox_id": identity}
    file = {"kind": "startup", "name": "10-example.sh"}
    revision = "a" * 64
    marker = "workspace-private-example"
    bodies = []

    def workspace_run(target, body):
        bodies.append(body)
        if body.get("revision") == "b" * 64:
            raise HTTPException(409, "File changed; reload it before saving")
        return {"revision": revision, "checked": body["action"]}

    async def workflow(client):
        await client.initialize()
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert "[program:web]" in tools["save_workspace_file"].description
        for tool, args, expected in (
            ("inspect_workspace", {}, "inspect"),
            ("read_workspace_file", file, "read"),
            ("save_workspace_file", {**file, "content": marker, "revision":revision}, "save"),
            ("preview_service_changes", {}, "preview"),
            ("apply_service_changes", {"preview_revision":revision}, "apply"),
        ):
            response = await client.call_tool(tool, {**target, **args})
            assert not response.is_error, response.structured_content
            assert bodies[-1] == {"action": expected, **args}
        stale = await client.call_tool("save_workspace_file", {**target, **file, "content":marker,
                                                              "revision":"b" * 64})
        assert stale.structured_content["code"] == "WORKSPACE_CONFLICT"
        missing = await client.call_tool("apply_service_changes", target)
        assert missing.is_error
        before = len(bodies)
        record = store.metadata.get_sandbox(UUID(identity))
        store.configure_mcp(identity, OWNER, MCPConfiguration(enabled=False), record.revision)
        assert (await client.call_tool("inspect_workspace", target)).is_error
        assert len(bodies) == before

    async def denied(client):
        await client.initialize()
        assert (await client.call_tool("inspect_workspace", target)).is_error
        assert not bodies

    async def scenario():
        async with app.router.lifespan_context(app):
            app.state.workspace.run = Mock(side_effect=workspace_run)
            record = store.metadata.get_sandbox(UUID(identity))
            store.metadata.set_scope_grants(record.id, {OTHER:"view"}, expected_revision=record.revision)
            await call_client(app, access(OTHER), denied)
            await call_client(app, access(), workflow)
    asyncio.run(scenario())
    assert marker not in caplog.text


def test_app_health_probes_in_guest_before_exposure():
    async def scenario():
        paths = []

        async def serve(reader, writer):
            request = await reader.readuntil(b"\r\n\r\n")
            path = request.split()[1]
            paths.append(path)
            status = b"302 Found\r\nLocation: /ready" if path == b"/redirect" else b"200 OK"
            body = b"ready" + b"." * 8192 + b"late marker"
            writer.write(b"HTTP/1.1 " + status + b"\r\nConnection: close\r\n\r\n" + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        app, _, _, identity, created = fixture_app(foreground_wait_seconds=15)
        local = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = local.sockets[0].getsockname()[1]
        args = {"sandbox_id": identity, "port": port}
        async with local, app.router.lifespan_context(app):
            async def check(client):
                await client.initialize()
                for bad in ({"port": 0}, {"path": "//example.test"}, {"path": "https://example.test/"}):
                    rejected = await client.call_tool("check_app_health", {**args, **bad})
                    assert rejected.is_error and not created
                for path, marker, code, report in [
                    ("/ready", "ready", 0, {"http_status": 200, "text_matched": True}),
                    ("/", "late marker", 1, {"http_status": 200, "text_matched": False}),
                    ("/redirect", None, 1, {"http_status": 302}),
                ]:
                    inputs = {**args, "path": path}
                    if marker:
                        inputs["expected_text"] = marker
                    response = await client.call_tool("check_app_health", inputs)
                    data = response.structured_content
                    assert not response.is_error and data["exit_code"] == code
                    assert json.loads(data["stdout"]) == report
                assert paths == [b"/ready", b"/", b"/redirect"]
                local.close()
                await local.wait_closed()
                refused = (await client.call_tool("check_app_health", args)).structured_content
                assert refused["exit_code"] == 1
                assert json.loads(refused["stdout"]) == {"error": "ConnectionRefusedError"}

            await call_client(app, access(), check)

    asyncio.run(scenario())


def test_notices_appear_on_commands_in_an_existing_session_without_relisting():
    from portal.profiles import Profiles

    app, store, _, identity, _ = fixture_app()
    target = {"sandbox_id": identity}

    async def workflow(client):
        await client.initialize()
        result = await client.call_tool("get_sandbox", target)
        assert result.structured_content["metadata"] == {"notices": []}
        profiles = json.loads(store.settings.profiles)
        for profile in profiles:
            profile["title"] = "Updated " + profile["title"]
        store.profiles = Profiles(replace(store.settings, profiles=json.dumps(profiles)))
        result = await client.call_tool("run_command", {**target, "command":"printf test"})
        assert result.structured_content["stdout"] == "test"
        metadata = result.structured_content["metadata"]
        assert metadata["notices"][0]["tool"] == "get_sandbox_update"
        assert json.loads(result.content[0].text)["metadata"] == metadata
        listing = await client.call_tool("list_sandboxes", {})
        assert listing.structured_content["metadata"] == {"notices": []}
        assert listing.structured_content["sandboxes"][0]["metadata"] == metadata
        for args in [target, {}]:
            invalid = await client.call_tool("run_command", args)
            assert invalid.is_error and invalid.structured_content["metadata"] == {"notices": []}

    async def scenario():
        async with app.router.lifespan_context(app):
            await call_client(app, access(), workflow)

    asyncio.run(scenario())
