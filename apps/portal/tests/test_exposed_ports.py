"""Owner-only previews through the ordinary profile, panel and browser APIs."""

import json
import socket
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from kubernetes.client import ApiException
from portal.app import create_app
from portal.integrations.agent_sandbox import preview
from portal.integrations.exposed_ports import kubernetes_ingress, panel, reconcile
from portal.integrations.exposed_ports.access import COOKIE
from portal.integrations.exposed_ports.profile import ExposedPortsProfile, Platform
from pydantic import ValidationError
from test_caipe import CAIPE, headers
from test_portal import OTHER, OWNER, Omnigent
from test_profiles import store_for

PLATFORM = {
    "enabled": True,
    "domain": "sandbox-preview.example.net",
    "ingress": {"className": "internal", "tlsSecret": "sandbox-preview-tls"},
    "allowedPorts": [3000, 8000, 8080],
}
ALTERNATE = {
    "className": "external",
    "label": "Internet-facing",
    "domain": "apps.example.net",
    "tlsSecret": "external-tls",
}
MULTI_CLASS = {
    **PLATFORM,
    "ingress": {**PLATFORM["ingress"], "alternatives": [ALTERNATE]},
}
API = CAIPE.base_path + "/api"


@pytest.fixture
def setup(monkeypatch, request):
    profiles = json.loads(CAIPE.profiles)
    offered = next(p for p in profiles if p["id"] == CAIPE.default_profile)
    offered["integrations"] = {
        "agentSandbox": offered.pop("agentSandbox"),
        "exposedPorts": {"allowedPorts": [3000, 8080, 9999]},
    }
    platform = (
        MULTI_CLASS if getattr(request, "param", None) == "classes" else PLATFORM.copy()
    )
    if getattr(request, "param", None) == "single-slot":
        platform["maxConcurrentRequestsPerSandbox"] = 1
    if getattr(request, "param", None) == "unrestricted":
        del offered["integrations"]["exposedPorts"]
        platform["allowedPorts"] = []
    if getattr(request, "param", None) in {"shared", "mixed"}:
        platform["sharedRouting"] = {"domain": "apps.example.test"}
    if getattr(request, "param", None) == "shared-only":
        platform = {"enabled": True, "sharedRouting": {"domain": "apps.example.test"}}
    if getattr(request, "param", None) == "mixed":
        platform["ingress"] = {**platform["ingress"], "className": "nginx"}
    if getattr(request, "param", None) == "custom":
        platform["sharedRouting"] = {"domain": platform["domain"]}
        platform["customNames"] = {"enabled": True, "reserved": ["www"], "deniedPatterns": ["^admin($|-)"]}
    settings = replace(
        CAIPE, profiles=json.dumps(profiles), exposed_ports=json.dumps(platform),
        admin_emails=json.dumps(["operator@example.test"]),
    )
    store, kube = store_for(settings)
    sandbox = store.create(OWNER)
    cr = kube.items[(sandbox.scope, sandbox.name)]
    cr["status"] = {
        "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}]
    }
    pod = SimpleNamespace(
        status=SimpleNamespace(phase="Running"),
        spec=SimpleNamespace(host_network=False, runtime_class_name=None),
        metadata=SimpleNamespace(
            uid="pod-one",
            deletion_timestamp=None,
            owner_references=[
                SimpleNamespace(uid=sandbox.uid, kind="Sandbox", controller=True)
            ],
        ),
    )
    monkeypatch.setattr(
        kube, "read_namespaced_pod", lambda *args, **kwargs: pod, raising=False
    )

    api = Mock()
    api.list_namespaced_ingress.return_value.items = []
    api.read_namespaced_ingress.side_effect = ApiException(404)
    api.create_namespaced_ingress.return_value.metadata.uid = "ingress-one"
    monkeypatch.setattr(kubernetes_ingress.client, "NetworkingV1Api", lambda: api)

    async def no_periodic_work(*args):
        return

    monkeypatch.setattr(reconcile, "maintain", no_periodic_work)
    with TestClient(
        create_app(settings, store, Omnigent()), base_url=CAIPE.origin
    ) as browser:
        yield browser, store, api, pod, sandbox


def edit(
    browser,
    path,
    port,
    *,
    revision=None,
    action="add",
    sharing=None,
    ingress_class=None,
    custom_name=None,
    draft=None,
):
    form = browser.get(path, headers=headers()).json()
    current = next(
        (
            item["revision"]
            for item in form["available"] + form["exposures"]
            if item["port"] == port
        ),
        "none",
    )
    return browser.put(
        path,
        headers=headers(),
        json={
            "uid": form["uid"],
            "revision": form["revision"],
            "native_revision": revision or current,
            "configuration": {
                "action": action,
                "port": port,
                **({"draft": draft} if draft else {}),
                **({"customName": custom_name} if custom_name is not None else {}),
                **(
                    {"ingressClass": ingress_class} if ingress_class is not None else {}
                ),
                **({"sharing": sharing} if sharing is not None else {}),
            },
        },
    )


@pytest.mark.parametrize("setup", ["unrestricted"], indirect=True)
def test_unrestricted_ports_are_private_and_can_be_reopened(setup):
    browser, _, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    panel = browser.get(path, headers=headers()).json()
    assert panel["any_port"] and panel["available"] == []
    assert edit(browser, path, 5173).status_code == 200
    assert edit(browser, path, 8080).status_code == 200
    assert edit(browser, path, 5173, action="remove").status_code == 200
    panel = browser.get(path, headers=headers()).json()
    assert [entry["port"] for entry in panel["exposures"]] == [8080]
    assert panel["available"][0]["revision"] != "none"
    assert edit(browser, path, 5173).status_code == 200
    assert all(
        entry["sharing"]["mode"] == "private"
        for entry in browser.get(path, headers=headers()).json()["exposures"]
    )


@pytest.mark.parametrize("setup", ["classes"], indirect=True)
def test_create_with_sharing_uses_previewed_url_and_saves_once(setup):
    browser, store, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    panel = browser.get(path, headers=headers()).json()
    route = next(c for c in panel["ingress_classes"] if c["name"] == "external")
    assert edit(browser, path, 8080, sharing={"mode": "people"}).status_code == 422
    assert browser.get(path, headers=headers()).json()["exposures"] == []
    before = store.metadata.get_sandbox(sandbox.record.id).revision
    assert edit(browser, path, 8080, ingress_class="external", sharing={"mode": "link"}).is_success
    entry, = browser.get(path, headers=headers()).json()["exposures"]
    assert entry["url"] == route["url_template"].format(port=8080)
    assert entry["sharing"] == {"mode": "link", "people": []}
    assert store.metadata.get_sandbox(sandbox.record.id).revision == before + 1
    assert edit(browser, path, 8080, action="remove", sharing={"mode": "link"}).status_code == 422


def test_owner_exposes_opens_and_removes(setup, monkeypatch):
    browser, _store, _api, pod, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert browser.get(path, headers=headers()).json()["available"] == [
        {"port": 3000, "revision": "none"},
        {"port": 8080, "revision": "none"},
    ]
    assert edit(browser, path, 9999).status_code == 422
    assert edit(browser, path, 8000).status_code == 422
    assert edit(browser, path, True).status_code == 422
    assert edit(browser, path, 8080).status_code == 200
    assert edit(browser, path, 8080, revision="none").status_code == 409
    assert browser.post(
        path + "/ports/8080/launch", headers=headers(email=OTHER)
    ).status_code in {403, 404}
    info = browser.get(path, headers=headers()).json()
    url = info["exposures"][0]["url"]
    assert info["exposures"][0]["status"] == "Waiting for Ingress"
    assert info["exposures"][0]["ready"] is False
    assert browser.get(url).status_code == 403
    assert (
        browser.get(url + "apps/sandbox/api/profiles", headers=headers()).status_code
        == 403
    )
    launch = browser.post(path + "/ports/8080/launch", headers=headers()).json()
    action, data = launch["action"], {"ticket": launch["ticket"]}
    assert (
        browser.post(
            action, data=data, headers={"Origin": "https://another.example"}
        ).status_code
        == 403
    )
    response = browser.post(
        action, data=data, headers={"Origin": CAIPE.origin}, follow_redirects=False
    )
    assert response.status_code == 303
    assert COOKIE in response.cookies and "HttpOnly" in response.headers["set-cookie"]
    assert (
        browser.post(action, data=data, headers={"Origin": CAIPE.origin}).status_code
        == 403
    )

    received = []

    def open_socket(*_):
        a, b = socket.socketpair()

        def app():
            with b:
                received.append(b.recv(4096))
                b.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nSet-Cookie: nope=secret\r\nContent-Length: 5\r\n\r\nhello"
                )

        threading.Thread(target=app, daemon=True).start()
        return a

    monkeypatch.setattr(preview, "connect", open_socket)
    result = browser.get(
        url + "hello?q=1",
        headers={"Authorization": "Bearer private", "X-Caipe-Identity": "private"},
    )
    assert result.status_code == 200 and result.text == "hello"
    browser.portal.call(browser.app.state.activity.flush)
    activity = browser.get(f"{API}/sandboxes/{sandbox.record.id}/activity", headers=headers()).json()
    assert activity["requests"] == 1
    assert activity["ports"] == [{"port": 8080, "mode": "private", "requests": 1, "errors": 0}]
    assert "set-cookie" not in result.headers
    assert (
        b"/hello?q=1" in received[0]
        and b"private" not in received[0]
        and COOKIE.encode() not in received[0]
    )
    assert (
        browser.post(url, headers={"origin": "https://other.example"}).status_code
        == 403
    )
    pod.metadata.uid = "replacement"
    assert browser.get(url).status_code == 403
    assert edit(browser, path, 8080, action="remove").status_code == 200
    assert browser.get(url).status_code == 403


def test_reconcile_creates_and_deletes_only_bound_ingress(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).status_code == 200
    reconcile.sync(
        kubernetes_ingress.KubernetesIngress(), store, str(sandbox.record.id), "8080"
    )
    ns, desired = api.create_namespaced_ingress.call_args.args
    assert desired["spec"]["tls"] == [
        {
            "hosts": [f"s-{sandbox.record.id.hex}-p8080.{PLATFORM['domain']}"],
            "secretName": PLATFORM["ingress"]["tlsSecret"],
        }
    ]
    assert ns == store.settings.portal_namespace
    assert (
        desired["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]["name"]
        == store.settings.portal_service_account
    )
    live = api.read_namespaced_ingress.return_value
    live.metadata.name = desired["metadata"]["name"]
    live.metadata.labels = desired["metadata"]["labels"]
    live.metadata.uid = "ingress-one"
    live.metadata.deletion_timestamp = None
    api.list_namespaced_ingress.return_value.items = [live]
    api.api_client.sanitize_for_serialization.return_value = desired["spec"]

    def route():
        return browser.get(path, headers=headers()).json()["exposures"][0]

    assert route()["ready"] is True
    live.metadata.deletion_timestamp = "2026-01-01T00:00:00Z"
    assert route()["ready"] is False
    live.metadata.deletion_timestamp = None
    api.api_client.sanitize_for_serialization.return_value = {}
    assert route()["ready"] is False
    assert edit(browser, path, 8080, action="remove").status_code == 200
    api.read_namespaced_ingress.side_effect = None
    live = api.read_namespaced_ingress.return_value
    live.metadata.labels = desired["metadata"]["labels"]
    live.metadata.uid = "different-object"
    reconcile.sync(
        kubernetes_ingress.KubernetesIngress(), store, str(sandbox.record.id), "8080"
    )
    api.delete_namespaced_ingress.assert_not_called()
    live.metadata.uid = "ingress-one"
    live.metadata.resource_version = "17"
    reconcile.sync(
        kubernetes_ingress.KubernetesIngress(), store, str(sandbox.record.id), "8080"
    )
    assert api.delete_namespaced_ingress.call_args.kwargs["body"]["preconditions"] == {
        "uid": "ingress-one",
        "resourceVersion": "17",
    }


def test_platform_policy_and_workload_eligibility():
    with pytest.raises(ValidationError):
        Platform(enabled=True)
    with pytest.raises(ValidationError):
        Platform(**{**PLATFORM, "domain": "*.example.net"})
    assert not Platform().ports(ExposedPortsProfile(allowedPorts=[8080]))
    assert panel.supports_sandbox(
        SimpleNamespace(
            provider="openShell",
            profile_snapshot={
                "definition": {
                    "integrations": {
                        "openShell": {},
                        "exposedPorts": {"allowedPorts": [8080]},
                    }
                }
            },
        )
    )
    assert panel.supports_sandbox(
        SimpleNamespace(
            provider="agentSandbox",
            profile_snapshot={"definition": {"agentSandbox": {}}},
        )
    )


def test_websocket_revoked_while_open(setup, monkeypatch):
    from urllib.parse import urlsplit

    from fastapi import FastAPI, WebSocket
    from portal.integrations.exposed_ports import proxy
    from starlette.websockets import WebSocketDisconnect
    from test_caipe_transport import running

    browser, _, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).status_code == 200
    launch = browser.post(path + "/ports/8080/launch", headers=headers()).json()
    response = browser.post(
        launch["action"],
        data={"ticket": launch["ticket"]},
        headers={"Origin": CAIPE.origin},
        follow_redirects=False,
    )
    assert response.status_code == 303
    origin = "https://" + urlsplit(launch["action"]).netloc
    app = FastAPI()

    @app.websocket("/echo")
    async def echo(ws: WebSocket):
        assert "cookie" not in ws.headers and "authorization" not in ws.headers
        await ws.accept(subprotocol="echo")
        try:
            while True:
                await ws.send_text(await ws.receive_text())
        except WebSocketDisconnect:
            pass

    with running(app) as url:
        monkeypatch.setattr(proxy, "RECHECK_SECONDS", 0.1)
        monkeypatch.setattr(
            preview,
            "connect",
            lambda *_: socket.create_connection(
                ("127.0.0.1", urlsplit(url).port), timeout=2
            ),
        )
        with browser.websocket_connect(
            origin.replace("https:", "wss:") + "/echo",
            headers={
                "origin": origin,
                "cookie": f"{COOKIE}={response.cookies[COOKIE]}",
            },
            subprotocols=["echo"],
        ) as ws:
            assert ws.accepted_subprotocol == "echo"
            ws.send_text("hello")
            assert ws.receive_text() == "hello"
            assert edit(browser, path, 8080, action="remove").status_code == 200
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_text()
            assert closed.value.code == 1008


def test_reconcile_after_lost_create_response(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).status_code == 200
    api.create_namespaced_ingress.side_effect = ApiException(504)
    with pytest.raises(ApiException):
        reconcile.sync(
            kubernetes_ingress.KubernetesIngress(), store, sandbox.record.id, "8080"
        )
    assert edit(browser, path, 8080, action="remove").status_code == 200
    api.read_namespaced_ingress.side_effect = None
    live = api.read_namespaced_ingress.return_value
    live.metadata.labels = api.create_namespaced_ingress.call_args.args[1]["metadata"][
        "labels"
    ]
    live.metadata.deletion_timestamp = None
    live.metadata.uid = "late-object"
    live.metadata.resource_version = "2"
    reconcile.sync(
        kubernetes_ingress.KubernetesIngress(), store, sandbox.record.id, "8080"
    )
    assert (
        api.delete_namespaced_ingress.call_args.kwargs["body"]["preconditions"]["uid"]
        == "late-object"
    )


def test_multiple_ports_are_independent(setup):
    browser, store, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"

    def credentials(port):
        grant = browser.post(path + f"/ports/{port}/launch", headers=headers()).json()
        response = browser.post(
            grant["action"],
            data={"ticket": grant["ticket"]},
            headers={"origin": CAIPE.origin},
            follow_redirects=False,
        )
        assert response.status_code == 303
        return grant["action"].split("/")[2], response.cookies[COOKIE]

    assert edit(browser, path, 3000).status_code == 200
    assert edit(browser, path, 8080).status_code == 200
    active = browser.get(path, headers=headers()).json()["exposures"]
    assert [entry["port"] for entry in active] == [3000, 8080]
    host1, cookie1 = credentials(3000)
    host2, cookie2 = credentials(8080)
    from portal.integrations.exposed_ports.access import Access

    access = Access(store.settings)
    assert host1 != host2
    with pytest.raises(HTTPException):
        access.target(store, cookie1, host2)
    assert edit(browser, path, 3000, action="remove").status_code == 200
    assert access.target(store, cookie2, host2)[1] == 8080
    assert edit(browser, path, 3000).status_code == 200
    with pytest.raises(HTTPException):
        access.target(store, cookie1, host1)


def test_ingress_update_preserves_controller_metadata(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).is_success
    key = sandbox.record.id
    routing = kubernetes_ingress.KubernetesIngress()
    reconcile.sync(routing, store, key, "8080")
    _, desired = api.create_namespaced_ingress.call_args.args

    from kubernetes import client

    live = client.V1Ingress(
        metadata=client.V1ObjectMeta(
            **desired["metadata"],
            uid="ingress-one",
            resource_version="18",
            annotations={"example.net/managed": "true"},
            finalizers=["example.net/cleanup"],
        ),
        spec=desired["spec"],
    )
    live.metadata.labels["example.net/owner"] = "controller"
    live.spec["tls"][0]["secretName"] = "previous-secret"
    api.api_client.sanitize_for_serialization.side_effect = (
        client.ApiClient().sanitize_for_serialization
    )
    api.read_namespaced_ingress.side_effect = None
    api.read_namespaced_ingress.return_value = live
    reconcile.sync(routing, store, key, "8080")

    updated = api.api_client.sanitize_for_serialization(
        api.replace_namespaced_ingress.call_args.args[2]
    )
    assert updated["spec"]["tls"][0]["secretName"] == PLATFORM["ingress"]["tlsSecret"]
    assert updated["metadata"]["uid"] == "ingress-one"
    assert updated["metadata"]["resourceVersion"] == "18"
    assert updated["metadata"]["annotations"] == {"example.net/managed": "true"}
    assert updated["metadata"]["finalizers"] == ["example.net/cleanup"]
    assert updated["metadata"]["labels"]["example.net/owner"] == "controller"


def test_unlabelled_ingress_name_conflict_is_visible_and_left_alone(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).is_success
    api.read_namespaced_ingress.side_effect = None
    api.read_namespaced_ingress.return_value.metadata.labels = {}
    (exposure,) = browser.get(path, headers=headers()).json()["exposures"]
    assert exposure["status"] == "Ingress name conflict"
    assert exposure["ready"] is False
    reconcile.reconcile(store, lambda: False)
    api.create_namespaced_ingress.assert_not_called()
    api.replace_namespaced_ingress.assert_not_called()
    api.delete_namespaced_ingress.assert_not_called()


@pytest.mark.parametrize("restricted", [{"enabled": False}, {"allowedPorts": [3000]}])
def test_policy_defers_absent_route_and_wakes_it_on_restore(
    setup, monkeypatch, restricted
):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).is_success
    original = store.settings
    monkeypatch.setattr(
        store,
        "settings",
        replace(original, exposed_ports=json.dumps(PLATFORM | restricted)),
    )
    reconcile.reconcile(store, lambda: False)
    api.read_namespaced_ingress.reset_mock()
    reconcile.reconcile(store, lambda: False)
    api.read_namespaced_ingress.assert_not_called()
    monkeypatch.setattr(store, "settings", original)
    reconcile.reconcile(store, lambda: False)
    api.create_namespaced_ingress.assert_called_once()


@pytest.mark.parametrize("setup", ["single-slot"], indirect=True)
def test_agent_upgrade_timeout_releases_capacity_for_next_request(setup, monkeypatch):
    import asyncio

    from fastapi import FastAPI, WebSocket
    from kubernetes import client
    from test_caipe_transport import running

    browser, store, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).is_success
    launch = browser.post(path + "/ports/8080/launch", headers=headers()).json()
    response = browser.post(
        launch["action"],
        data={"ticket": launch["ticket"]},
        headers={"origin": CAIPE.origin},
        follow_redirects=False,
    )
    assert response.status_code == 303
    url = response.request.url.join(response.headers["location"])
    api = FastAPI()
    requests = []
    finish_stalled_upgrade = threading.Event()
    server_timed_out = threading.Event()

    @api.websocket("/api/v1/namespaces/{namespace}/pods/{name}/portforward")
    async def upgrade(ws: WebSocket, namespace: str, name: str):
        requests.append(
            (namespace, name, ws.query_params["ports"], ws.headers["authorization"])
        )
        if len(requests) == 1:
            # Keep the upgrade pending until the client deadline closes its socket.
            if not await asyncio.to_thread(finish_stalled_upgrade.wait, 3):
                server_timed_out.set()
            await ws.close()
            return
        await ws.accept(subprotocol="v4.channel.k8s.io")
        for channel in (0, 1):
            await ws.send_bytes(bytes([channel]) + (8080).to_bytes(2, "little"))
        message = await ws.receive_bytes()
        assert message.startswith(b"\x00GET / ")
        await ws.send_bytes(b"\x00HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await ws.close()

    with running(api) as origin:
        config = client.Configuration(host=origin)
        config.api_key["authorization"] = "Bearer test"
        core = store._backend(sandbox.record).catalog.core
        monkeypatch.setattr(
            core, "api_client", SimpleNamespace(configuration=config), raising=False
        )
        monkeypatch.setattr(preview, "OPEN_TIMEOUT", 0.3)
        try:
            assert browser.get(url).status_code == 502
            result = browser.get(url)
            assert result.status_code == 200 and result.text == "ok"
            assert not server_timed_out.is_set()
        finally:
            finish_stalled_upgrade.set()
        assert requests == [(sandbox.scope, sandbox.name, "8080", "Bearer test")] * 2


@pytest.mark.parametrize("setup", ["classes"], indirect=True)
def test_effective_manifest_owns_ports_and_mcp_and_respects_port_audiences(setup):
    from portal.storage import MCPConfiguration

    browser, store, _, _, sandbox = setup
    record = sandbox.record
    base = f"{API}/sandboxes/{sandbox.name}"
    panel_path = base + "/integrations/exposedPorts"
    store.configure_mcp(
        str(record.id), OWNER, MCPConfiguration(enabled=True), record.revision
    )
    assert edit(browser, panel_path, 3000).is_success
    assert edit(browser, panel_path, 8080, ingress_class="external").is_success
    assert edit(
        browser,
        panel_path,
        8080,
        action="share",
        sharing={"mode": "people", "people": [OTHER, "someone@example.org"]},
    ).is_success
    record = store.metadata.get_sandbox(record.id)
    store.metadata.set_scope_grants(
        record.id, {OTHER: "view"}, expected_revision=record.revision
    )
    config = browser.get(base + "/configuration", headers=headers()).json()
    assert config["desired"] == record.manifest
    assert config["desired"]["integrations"]["mcp"] == {"enabled": True}
    ports = config["desired"]["integrations"]["exposedPorts"]["ports"]
    assert [(p["port"], p["ingressClass"]) for p in ports] == [
        (3000, "internal"),
        (8080, "external"),
    ]
    assert "integrations" not in config["native_configuration"]
    assert "exposedPorts" not in config["profile_changes"]["current"].get(
        "integrations", {}
    )
    shared = browser.get(
        base + "/configuration", params={"owner": OWNER}, headers=headers(email=OTHER)
    ).json()
    assert shared["desired"]["integrations"]["exposedPorts"]["ports"] == [
        {"port": 8080, "ingressClass": "external", "sharing": {"mode": "people"}}
    ]
    assert edit(browser, panel_path, 8080, action="remove").is_success
    saved = store.metadata.get_sandbox(record.id)
    assert saved.manifest["integrations"] == {
        "mcp": {"enabled": True},
        "exposedPorts": {"ports": ports[:1]},
    }
    assert saved.provider_manifest == sandbox.record.provider_manifest


def test_per_port_sharing_and_browser_return(setup, monkeypatch):
    from html.parser import HTMLParser
    from portal.integrations.exposed_ports import proxy

    class LaunchTicket(HTMLParser):
        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "input" and values.get("name") == "ticket":
                self.ticket = values["value"]

    browser, store, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080).is_success
    assert edit(browser, path, 3000).is_success
    row = browser.get(path, headers=headers()).json()["exposures"][1]
    assert row["sharing"] == {"mode": "private", "people": []}
    url = row["url"]
    dest = url + "app/page?q=1"
    navigation = {"sec-fetch-dest": "document", "sec-fetch-mode": "navigate"}
    handoff = browser.get(dest, headers=navigation, follow_redirects=False)
    assert handoff.status_code == 303
    link = handoff.headers["location"]
    assert link.startswith(CAIPE.origin + CAIPE.base_path + "/preview/")
    assert browser.get(link, headers=headers(email=OTHER)).status_code == 403
    assert browser.head(url).status_code == 403
    assert browser.get(url, headers={"accept": "application/json"}).status_code == 403
    assert browser.post(url, headers=navigation).status_code == 403

    members = {"mode": "people", "people": [OTHER.upper()]}
    assert edit(browser, path, 8080, action="share", sharing=members).is_success
    assert (
        browser.get(
            CAIPE.base_path + "/api/sandboxes", headers=headers(email=OTHER)
        ).json()["sandboxes"]
        == []
    )
    assert browser.get(path, headers=headers(email=OTHER)).status_code in {403, 404}
    sandbox = store.get(str(sandbox.record.id), OWNER)
    assert [
        b["mode"] for b in panel.badges(store, [sandbox], OWNER)[str(sandbox.record.id)]
    ] == ["private", "people"]
    assert panel.badges(store, [sandbox], OTHER)[str(sandbox.record.id)] == [
        {"port": 8080, "mode": "people"}
    ]

    def ticket(actor):
        result = browser.get(link, headers=headers(email=actor))
        assert (
            result.status_code == 200 and result.headers["cache-control"] == "no-store"
        )
        parser = LaunchTicket()
        parser.feed(result.text)
        return parser.ticket

    def redeem(value):
        return browser.post(
            url + ".caipe/launch",
            data={"ticket": value},
            headers={"origin": CAIPE.origin},
            follow_redirects=False,
        )

    owner_ticket, visitor_ticket = ticket(OWNER), ticket(OTHER)
    owner_response = redeem(owner_ticket)
    visitor_response = redeem(visitor_ticket)
    for result in (owner_response, visitor_response):
        assert (
            result.status_code == 303 and result.headers["location"] == "/app/page?q=1"
        )
        assert (
            int(result.headers["set-cookie"].split("Max-Age=")[1].split(";")[0]) > 300
        )
    assert redeem(visitor_ticket).status_code == 403
    assert (
        browser.get(
            link.replace("path=", "path=//evil.example&unused="), headers=headers()
        ).status_code
        == 400
    )
    assert edit(
        browser, path, 8080, action="share", sharing={"mode": "private"}
    ).is_success
    assert browser.get(link, headers=headers(email=OTHER)).status_code == 403
    assert browser.get(dest).status_code == 403
    assert edit(
        browser, path, 8080, action="share", sharing={"mode": "link"}
    ).is_success
    browser.cookies.clear()
    socks = []

    def connect(*_):
        client, server = socket.socketpair()
        socks.append(server)
        return client

    monkeypatch.setattr(preview, "connect", connect)
    monkeypatch.setattr(
        proxy, "request_app", lambda *args: proxy.Response("shared page")
    )
    try:
        assert browser.get(dest).text == "shared page"
        assert browser.get(url.replace("-p8080", "-p3000")).status_code == 403
        assert edit(browser, path, 8080, action="remove").is_success
        assert browser.get(dest).status_code == 403
        assert edit(browser, path, 8080).is_success
        assert browser.get(dest).status_code == 403
    finally:
        for sock in socks:
            sock.close()


@pytest.mark.parametrize("setup", ["classes"], indirect=True)
def test_move_one_port_between_controllers(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080, ingress_class="unlisted").status_code == 422
    assert edit(browser, path, 8080, ingress_class="external").is_success
    assert edit(browser, path, 3000).is_success
    audience = {"mode": "people", "people": [OTHER]}
    assert edit(browser, path, 8080, action="share", sharing=audience).is_success
    first, second = browser.get(path, headers=headers()).json()["exposures"]
    assert (
        first["ingress_class"] == "internal" and second["ingress_class"] == "external"
    )
    key = sandbox.record.id
    routing = kubernetes_ingress.KubernetesIngress()

    def sync():
        reconcile.sync(routing, store, key, "8080")

    sync()
    _, external = api.create_namespaced_ingress.call_args.args
    host = f"s-{key.hex}-p8080.{ALTERNATE['domain']}"
    assert second["url"] == f"https://{host}/"
    assert external["spec"]["ingressClassName"] == "external"
    assert external["spec"]["tls"] == [
        {"hosts": [host], "secretName": ALTERNATE["tlsSecret"]}
    ]
    ticket = browser.post(path + "/ports/8080/launch", headers=headers()).json()
    assert ticket["action"].startswith(second["url"])
    assert (
        browser.post(
            ticket["action"],
            data={"ticket": ticket["ticket"]},
            headers={"origin": CAIPE.origin},
            follow_redirects=False,
        ).status_code
        == 303
    )
    nav = {"sec-fetch-dest": "document", "sec-fetch-mode": "navigate"}
    internal_host = host.replace(ALTERNATE["domain"], PLATFORM["domain"])
    assert (
        browser.get(
            "https://" + internal_host, headers=nav, follow_redirects=False
        ).status_code
        == 403
    )
    assert (
        edit(browser, path, 8080, action="route", ingress_class="internal").status_code
        == 422
    )
    assert edit(browser, path, 8080, ingress_class="internal").status_code == 409
    assert (
        edit(
            browser,
            path,
            8080,
            action="share",
            ingress_class="internal",
            sharing=audience,
        ).status_code
        == 422
    )
    assert (
        edit(browser, path, 8080, action="remove", revision="stale").status_code == 409
    )
    assert edit(browser, path, 8080, action="remove").is_success
    assert edit(browser, path, 8080, ingress_class="internal").is_success
    first_again, changed = browser.get(path, headers=headers()).json()["exposures"]
    assert first_again == first
    assert (
        changed["sharing"] == {"mode": "private", "people": []}
        and changed["url"] == "https://" + internal_host + "/"
    )
    assert (
        browser.get(second["url"], headers=nav, follow_redirects=False).status_code
        == 403
    )

    live = api.read_namespaced_ingress.return_value
    live.metadata.labels = external["metadata"]["labels"]
    live.metadata.uid = "ingress-one"
    live.metadata.resource_version = "7"
    live.metadata.deletion_timestamp = None
    api.read_namespaced_ingress.side_effect = None
    api.api_client.sanitize_for_serialization.return_value = external["spec"]
    sync()
    assert api.delete_namespaced_ingress.call_args.kwargs["body"]["preconditions"] == {
        "uid": "ingress-one",
        "resourceVersion": "7",
    }
    api.replace_namespaced_ingress.assert_not_called()
    live.metadata.deletion_timestamp = "2026-01-01T00:00:00Z"
    sync()
    assert api.create_namespaced_ingress.call_count == 1
    api.read_namespaced_ingress.side_effect = ApiException(404)
    sync()
    assert (
        api.create_namespaced_ingress.call_args.args[1]["spec"]["ingressClassName"]
        == "internal"
    )


@pytest.mark.parametrize("setup", ["classes"], indirect=True)
def test_withdrawn_class_blocks_public_access_and_allows_owner_recovery(
    setup, monkeypatch
):
    from portal.integrations.exposed_ports.access import Access

    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 8080, ingress_class="external").is_success
    assert edit(
        browser, path, 8080, action="share", sharing={"mode": "link"}
    ).is_success
    monkeypatch.setattr(
        store, "settings", replace(store.settings, exposed_ports=json.dumps(PLATFORM))
    )
    (row,) = browser.get(path, headers=headers()).json()["exposures"]
    assert (
        row["ingress_class"] == "external" and row["url"] is None and not row["ready"]
    )
    access = Access(store.settings)
    with pytest.raises(HTTPException, match="route is unavailable"):
        access.target(
            store, None, f"s-{sandbox.record.id.hex}-p8080.{PLATFORM['domain']}"
        )
    reconcile.sync(
        kubernetes_ingress.KubernetesIngress(), store, sandbox.record.id, "8080"
    )
    api.create_namespaced_ingress.assert_not_called()
    assert edit(browser, path, 8080, action="remove").is_success
    assert edit(browser, path, 8080, ingress_class="internal").is_success


def test_ingress_class_policy_validates_operators_choices():
    platform = Platform.model_validate(MULTI_CLASS)
    assert platform.selected({"desired": {}}).className == "internal"
    labeled = Platform.model_validate({
        **MULTI_CLASS, "ingress": {**MULTI_CLASS["ingress"], "label": "Internal network"}
    })
    assert labeled.routes["internal"].label == "Internal network"
    assert labeled.selected({"desired": {}}).className == "internal"
    with pytest.raises(ValueError, match="separate"):
        platform.validate_origin("https://portal.apps.example.net")
    with pytest.raises(ValidationError, match="unique"):
        Platform.model_validate(
            {
                **MULTI_CLASS,
                "ingress": {
                    **PLATFORM["ingress"],
                    "alternatives": [{"className": "internal"}],
                },
            }
        )


def test_admin_manages_private_ports_without_granting_app_access(setup, caplog):
    import logging

    browser, store, _, _, sandbox = setup
    caplog.set_level(logging.INFO)
    operator = headers(email="operator@example.test")
    path = f"{API}/admin/sandboxes/{sandbox.name}/integrations/exposedPorts?namespace={sandbox.scope}"
    assert browser.get(path, headers=headers(email=OTHER)).status_code == 403

    def change(port, action, **extra):
        state = browser.get(path, headers=operator).json()
        current = next((p for p in state["exposures"] if p["port"] == port), {})
        return browser.put(path, headers=operator, json={
            "uid": state["uid"], "revision": state["revision"],
            "native_revision": current.get("revision", "none"),
            "configuration": {"port": port, "action": action, **extra},
        })

    assert change(8080, "add").is_success
    assert change(3000, "add").is_success
    assert change(9999, "add").status_code == 422
    listing = browser.get(f"{API}/admin/sandboxes", headers=operator).json()
    assert {p["port"] for p in listing["sandboxes"][0]["exposed_ports"]} == {3000, 8080}
    assert change(8080, "share", sharing={"mode":"link"}).is_success
    assert change(8080, "remove").is_success
    state = browser.get(path, headers=operator).json()
    assert [(p["port"], p["sharing"]["mode"]) for p in state["exposures"]] == [(3000, "private")]
    store.sharing(sandbox.name, OWNER, {OTHER: "view"})
    personal = browser.get(f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts",
                           params={"owner": OWNER}, headers=headers(email=OTHER)).json()
    assert personal["exposures"] == [] and not personal["can_edit"]
    audit = [r.event_fields for r in caplog.records if r.msg == "exposed_port_update"]
    assert [(r["actor"], r["sandbox_owner"], r["action"]) for r in audit] == [
        ("operator@example.test", OWNER, action) for action in ("add", "add", "share", "remove")
    ]
    assert [(r["previous_sharing_mode"], r["sharing_mode"]) for r in audit] == [
        (None, "private"), (None, "private"), ("private", "link"), ("link", None)
    ]
    assert audit[-1]["previous_ingress_class"] == "internal"


def test_kata_app_uses_verified_guest_exec_and_preserves_binary_data(setup, monkeypatch):
    from fastapi import FastAPI, WebSocket
    from kubernetes import client
    from test_caipe_transport import running

    _, store, _, pod, sandbox = setup
    pod.spec.runtime_class_name = "isolated"
    backend = store._backend(sandbox.record)
    monkeypatch.setattr(backend.catalog.kata, "handler", lambda name: "kata-qemu")
    server = FastAPI()
    payload = bytes(range(256))
    seen = []

    @server.websocket("/api/v1/namespaces/{namespace}/pods/{name}/exec")
    async def execute(ws: WebSocket, namespace: str, name: str):
        query = ws.query_params
        assert (namespace, name) == (sandbox.scope, sandbox.name)
        assert query["container"] == "host" and query["tty"] == "false"
        assert query.getlist("command")[-1] == "8080"
        await ws.accept(subprotocol="v4.channel.k8s.io")
        frame = await ws.receive_bytes()
        seen.append(frame)
        await ws.send_bytes(b"\x02diagnostic")
        await ws.send_bytes(b"\x01" + frame[1:])
        await ws.close()

    with running(server) as origin:
        monkeypatch.setattr(
            backend.catalog.core, "api_client",
            SimpleNamespace(configuration=client.Configuration(host=origin)), raising=False,
        )
        with backend.preview_target(sandbox).open_socket(8080) as sock:
            sock.settimeout(3)
            sock.sendall(payload)
            with sock.makefile("rb") as reader:
                assert reader.read() == payload
    assert seen == [b"\x00" + payload]


def test_kata_pod_replaced_during_upgrade_receives_no_app_bytes(setup, monkeypatch):
    _, store, _, pod, sandbox = setup
    pod.spec.runtime_class_name = "isolated"
    backend = store._backend(sandbox.record)
    monkeypatch.setattr(backend.catalog.kata, "handler", lambda name: "kata-qemu")
    monkeypatch.setattr(backend.catalog.core, "api_client", Mock(), raising=False)
    ws = Mock()

    def upgrade(*args):
        pod.metadata.uid = "replacement"
        return ws

    monkeypatch.setattr(preview, "open_stream", upgrade)
    with pytest.raises(HTTPException) as exc:
        backend.preview_target(sandbox).open_socket(8080)
    assert exc.value.status_code == 409
    ws.shutdown.assert_called_once()
    ws.send_binary.assert_not_called()


def test_kata_guest_relay_serves_a_loopback_only_application():
    import subprocess
    import sys
    from tempfile import TemporaryFile

    from portal.integrations.agent_sandbox import guest_forward

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(3)
        port = listener.getsockname()[1]
        args = dict(guest_forward.params(port))["command"]
        payload = bytes(range(256)) * 256

        def echo():
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as reader:
                conn.settimeout(3)
                conn.sendall(reader.read(len(payload)))

        server = threading.Thread(target=echo, daemon=True)
        server.start()
        with TemporaryFile() as output, subprocess.Popen(
            [sys.executable, *args[1:]], stdin=subprocess.PIPE, stdout=output,
        ) as child:
            try:
                child.stdin.write(payload)
                child.stdin.flush()
                assert child.wait(timeout=5) == 0
                output.seek(0)
                assert output.read() == payload
            finally:
                child.kill()
                server.join(timeout=3)


@pytest.mark.parametrize("setup", ["mixed"], indirect=True)
def test_nginx_and_shared_ports_on_the_same_sandbox(setup):
    browser, store, api, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(browser, path, 3000).is_success
    assert edit(browser, path, 8080, ingress_class="@shared").is_success
    routing = kubernetes_ingress.KubernetesIngress()
    reconcile.sync(routing, store, sandbox.record.id, "3000")
    api.create_namespaced_ingress.assert_called_once()
    spec = api.create_namespaced_ingress.call_args.args[1]["spec"]
    assert spec["ingressClassName"] == "nginx"
    nginx_host = f"s-{sandbox.record.id.hex}-p3000.{PLATFORM['domain']}"
    assert spec["rules"][0]["host"] == nginx_host

    rows = browser.get(path, headers=headers()).json()["exposures"]
    by_port = {row["port"]: row for row in rows}
    assert by_port[3000]["url"] == f"https://{nginx_host}/"
    assert by_port[8080]["ready"] and by_port[8080]["url"].startswith("https://app-")
    api.reset_mock()
    reconcile.sync(routing, store, sandbox.record.id, "8080")
    assert not api.mock_calls
    assert edit(browser, path, 8080, action="remove").is_success
    api.reset_mock()
    reconcile.sync(routing, store, sandbox.record.id, "8080")
    assert not api.mock_calls
    remaining, = browser.get(path, headers=headers()).json()["exposures"]
    assert remaining == by_port[3000]


@pytest.mark.parametrize("setup", ["shared"], indirect=True)
def test_proxy_bounds_concurrent_hostname_lookups(setup, monkeypatch):
    import asyncio
    import httpx
    from portal.integrations.exposed_ports import proxy
    from portal.integrations.exposed_ports.access import Access

    browser, store, _, _, _ = setup
    entered, release = threading.Event(), threading.Event()

    def hold_first_lookup(host):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return None

    lookup = Mock(side_effect=hold_first_lookup)
    monkeypatch.setattr(store.metadata, "lookup_app_route", lookup)
    app = proxy.PreviewHosts(browser.app, portal=browser.app, access=Access(store.settings), app_port=8001)
    app.capacity.limit = 1
    host = "app-" + "a" * 26 + ".apps.example.test"

    async def exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8001",
            headers={"host": host},
        ) as client:
            first = asyncio.create_task(client.get("/"))
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                assert browser.app.state.drain.active == 1
                second = await asyncio.wait_for(client.get("/"), 2)
                assert second.status_code == 503
                lookup.assert_called_once_with(host)
            finally:
                release.set()
                response = await first
            assert response.status_code == 404
            assert (await client.get("/")).status_code == 404
            assert lookup.call_count == 2
            assert browser.app.state.drain.active == 0
            browser.app.state.drain.begin(3)
            try:
                assert (await client.get("/")).status_code == 503
                assert lookup.call_count == 2
            finally:
                browser.app.state.drain.reset()

    asyncio.run(exercise())


@pytest.mark.parametrize("setup", ["shared"], indirect=True)
def test_shared_hostname_retirement_across_replicas(setup, monkeypatch):
    from urllib.parse import urlsplit
    from portal.sandboxes import Store

    writer, store, ingress, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    catalog = store._backend(sandbox.record).catalog
    settings = replace(store.settings, database_url=str(store.metadata.engine.url))
    peer = Store(settings, custom=catalog.custom, core=catalog.core, namespaces=catalog.namespaces)
    assert peer.metadata.engine is not store.metadata.engine
    backend_calls = []

    def connect(*args):
        front, back = socket.socketpair()

        def respond():
            with back:
                backend_calls.append(back.recv(4096))
                back.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

        threading.Thread(target=respond, daemon=True).start()
        return front

    monkeypatch.setattr(preview, "connect", connect)
    with TestClient(create_app(settings, peer, Omnigent(), app_port=8001), base_url=CAIPE.origin) as reader:
        def get(host, path="/", **kwargs):
            return reader.get("http://127.0.0.1:8001" + path, headers={"host": host}, **kwargs)

        def active():
            return reader.get(path, headers=headers()).json()["exposures"][0]

        draft = writer.post(path + "/ports/8080/draft", headers=headers()).json()
        first = urlsplit(draft["url"]).hostname
        assert get(first).status_code == 404
        assert edit(writer, path, 8080, ingress_class="@shared", sharing={"mode": "link"}, draft=draft["token"]).is_success
        assert active()["ready"] and active()["url"] == draft["url"]
        assert get(first).text == "ok"
        assert get("127.0.0.1:8001", "/readyz").status_code == 200
        # Embedded serving shares portal drain even when the app is healthy.
        reader.app.state.drain.begin(3)
        try:
            assert get(first).status_code == 503
            assert get("127.0.0.1:8001", "/readyz").status_code == 503
        finally:
            reader.app.state.drain.reset()
        assert get(urlsplit(CAIPE.origin).hostname, API + "/profiles").status_code == 404
        assert reader.get(draft["url"]).status_code == 404  # Control-plane socket.
        assert edit(writer, path, 8080, action="share", sharing={"mode": "private"}).is_success
        second = urlsplit(active()["url"]).hostname
        assert get(first).status_code == 404 and get(second).status_code == 403
        launch = writer.post(path + "/ports/8080/launch", headers=headers()).json()
        assert urlsplit(launch["action"]).hostname == second
        redeemed = reader.post("https://127.0.0.1:8001/.caipe/launch",
                               headers={"host": second, "origin": CAIPE.origin},
                               data={"ticket": launch["ticket"]}, follow_redirects=False)
        assert redeemed.status_code == 303
        assert reader.get("https://127.0.0.1:8001/", headers={
            "host": second, "cookie": f"{COOKIE}={redeemed.cookies[COOKIE]}"
        }).text == "ok"
        late_login = writer.post(path + "/ports/8080/launch", headers=headers()).json()
        assert edit(writer, path, 8080, action="share", sharing={"mode": "link"}, draft=draft["token"]).status_code == 409
        assert urlsplit(active()["url"]).hostname == second
        assert edit(writer, path, 8080, action="share", sharing={"mode": "link"}).is_success
        third = urlsplit(active()["url"]).hostname
        assert len({first, second, third}) == 3
        assert get(first).status_code == get(second).status_code == 404
        stale = reader.post("https://127.0.0.1:8001/.caipe/launch",
                            headers={"host": second, "origin": CAIPE.origin},
                            data={"ticket": late_login["ticket"]}, follow_redirects=False)
        assert stale.status_code == 404
        assert get(third).text == "ok"

        # Keep a real upstream WebSocket open on B while A revokes the link.
        from fastapi import FastAPI, WebSocket
        from starlette.websockets import WebSocketDisconnect
        from portal.integrations.exposed_ports import proxy
        from test_caipe_transport import running

        app = FastAPI()

        @app.websocket("/echo")
        async def echo(ws: WebSocket):
            await ws.accept()
            await ws.send_text(await ws.receive_text())
            await ws.receive()

        with running(app) as upstream:
            monkeypatch.setattr(proxy, "RECHECK_SECONDS", 0.1)
            monkeypatch.setattr(preview, "connect", lambda *_: socket.create_connection(
                ("127.0.0.1", urlsplit(upstream).port), timeout=2
            ))
            with reader.websocket_connect("ws://127.0.0.1:8001/echo", headers={
                "host": third, "origin": f"https://{third}",
            }) as ws:
                ws.send_text("connected")
                assert ws.receive_text() == "connected"
                assert edit(writer, path, 8080, action="share", sharing={"mode": "private"}).is_success
                with pytest.raises(WebSocketDisconnect) as closed:
                    ws.receive_text()
                assert closed.value.code == 1008
        assert edit(writer, path, 8080, action="remove").is_success
        assert get(third).status_code == 404
        reconcile.sync(None, store, sandbox.record.id, "8080")
        assert not ingress.mock_calls
        assert len(backend_calls) == 3


@pytest.mark.parametrize("setup", ["shared"], indirect=True)
def test_portal_and_app_sockets_dispatch_by_local_port(setup):
    import time
    import httpx
    import uvicorn
    from portal.sandboxes import Store

    _, store, _, _, sandbox = setup
    catalog = store._backend(sandbox.record).catalog
    settings = replace(store.settings, database_url=str(store.metadata.engine.url))
    peer = Store(settings, custom=catalog.custom, core=catalog.core, namespaces=catalog.namespaces)
    with socket.create_server(("127.0.0.1", 0)) as portal, socket.create_server(("127.0.0.1", 0)) as apps:
        app_port = apps.getsockname()[1]
        app = create_app(settings, peer, Omnigent(), app_port=app_port)
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_config=None))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [portal, apps]}, daemon=True)
        worker.start()
        try:
            until = time.monotonic() + 10
            while not server.started:
                assert worker.is_alive() and time.monotonic() < until
                time.sleep(0.01)
            with httpx.Client(trust_env=False) as client:
                front = f"http://127.0.0.1:{portal.getsockname()[1]}"
                edge = f"http://127.0.0.1:{app_port}"
                assert client.get(front + "/healthz").status_code == 200
                assert client.get(edge + "/readyz").status_code == 200
                assert client.get(edge + "/healthz", headers={"Host": "portal.example.test"}).status_code == 404
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()

@pytest.mark.parametrize(("setup", "expected"), [("mixed", "nginx"), ("shared-only", "@shared")], indirect=["setup"])
def test_advertised_default_matches_new_exposure(setup, expected):
    browser, _, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    state = browser.get(path, headers=headers()).json()
    assert state["default_route"] == expected
    assert expected in {route["name"] for route in state["ingress_classes"]}
    assert edit(browser, path, 8080).is_success
    exposure, = browser.get(path, headers=headers()).json()["exposures"]
    assert exposure["ingress_class"] == expected

@pytest.mark.parametrize("setup", ["custom"], indirect=True)
@pytest.mark.parametrize("route", ["@shared", "internal"])
@pytest.mark.parametrize("sharing", [{"mode": "private"}, {"mode": "people", "people": ["dev@example.org"]}])
def test_new_restricted_exposure_keeps_generated_preview(setup, route, sharing):
    writer, _, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    draft = writer.post(path + "/ports/8080/draft", params={"route": route}, headers=headers()).json()
    assert edit(writer, path, 8080, ingress_class=route, sharing=sharing, draft=draft["token"]).is_success
    exposure, = writer.get(path, headers=headers()).json()["exposures"]
    assert exposure["url"] == draft["url"]
    assert exposure["sharing"]["mode"] == sharing["mode"]


@pytest.mark.parametrize("setup", ["custom"], indirect=True)
@pytest.mark.parametrize("route", ["@shared", "internal"])
def test_custom_hostname_claim_and_permanent_retirement(setup, route):
    from portal.sandboxes import Store
    from portal.integrations.exposed_ports.access import Access
    from fastapi import HTTPException

    writer, store, ingress, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    draft_path = path + "/ports/8080/draft"
    settings = replace(store.settings, database_url=str(store.metadata.engine.url))
    catalog = store._backend(sandbox.record).catalog
    peer = Store(settings, custom=catalog.custom, core=catalog.core, namespaces=catalog.namespaces)
    access = Access(settings)
    for name in ("www", "admin", "admin-api", "app-reserved", "bad.label", "two/parts"):
        draft_error = writer.post(draft_path, params={"route": route, "custom_name": name}, headers=headers())
        save_error = edit(writer, path, 8080, ingress_class=route, custom_name=name)
        assert draft_error.status_code == save_error.status_code == 422
        assert draft_error.json()["detail"] == save_error.json()["detail"]
        if name in ("bad.label", "two/parts"):
            assert "valid lowercase DNS label" in draft_error.json()["detail"]
        else:
            assert "reserved by your platform" in draft_error.json()["detail"]
    params = {"route": route, "custom_name": "xyz"}
    draft = writer.post(draft_path, params=params, headers=headers()).json()
    host = "xyz." + PLATFORM["domain"]
    assert draft["url"] == f"https://{host}/"
    shared = route == "@shared"
    assert peer.metadata.lookup_app_route(host) is None
    assert edit(writer, path, 8080, ingress_class=route, sharing={"mode": "link"}, draft=draft["token"]).is_success
    assert writer.post(draft_path, params=params, headers=headers()).status_code == 409
    assert access.route(host, peer, app_listener=shared)[1] == 8080
    with pytest.raises(HTTPException) as denied:
        access.route(host, peer, app_listener=not shared)
    assert denied.value.status_code == 404
    if not shared:
        entry = store.metadata.exposed_port_entries(sandbox.record.id, 8080)["8080"]
        route_spec = kubernetes_ingress.desired_route(sandbox.record, access.platform, settings, entry)["spec"]
        assert route_spec["rules"][0]["host"] == host and route_spec["tls"][0]["hosts"] == [host]
    assert edit(writer, path, 8080, action="share", sharing={"mode":"private"}).is_success
    assert peer.metadata.lookup_app_route(host) is None
    assert writer.post(draft_path, params=params, headers=headers()).status_code == 409
    assert edit(writer, path, 8080, action="share", sharing={"mode":"link"}, draft=draft["token"]).status_code == 409
    assert edit(writer, path, 8080, action="share", sharing={"mode":"link"}).is_success
    with pytest.raises(HTTPException) as retired:
        access.route(host, peer, app_listener=shared)
    assert retired.value.status_code == 404


def test_custom_names_reject_invalid_policy():
    from portal.integrations.exposed_ports.profile import CustomNames
    with pytest.raises(ValueError, match="Invalid custom hostname deny pattern"):
        CustomNames(deniedPatterns=["("])


@pytest.mark.parametrize("setup", ["custom"], indirect=True)
@pytest.mark.parametrize("route", ["@shared", "internal"])
@pytest.mark.parametrize("audience", [{"mode": "private", "people": []}, {"mode": "link", "people": []},
                                      {"mode": "people", "people": [OTHER]}])
def test_rename_keeps_route_and_audience_and_rejects_stale_or_taken_names(setup, route, audience):
    from urllib.parse import urlsplit
    from portal.integrations.exposed_ports.access import Access
    from portal.sandboxes import Store

    writer, store, api, _, sandbox = setup
    record = sandbox.record
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    settings = replace(store.settings, database_url=str(store.metadata.engine.url))
    catalog = store._backend(record).catalog
    reader = Store(settings, custom=catalog.custom, core=catalog.core, namespaces=catalog.namespaces)
    access = Access(settings)
    assert edit(writer, path, 8080, ingress_class=route, sharing=audience).is_success
    assert edit(writer, path, 3000, ingress_class=route, custom_name="taken").is_success
    current = lambda: reader.metadata.exposed_port_entries(record.id, 8080)["8080"]
    original = current()
    old = original["hostname"]
    target = "my-app." + PLATFORM["domain"]
    draft = writer.post(path + "/ports/8080/draft", params={"route": route, "custom_name": "my-app"}, headers=headers()).json()
    assert urlsplit(draft["url"]).hostname == target
    assert reader.metadata.lookup_app_route(target) is None
    for name, revision, code in [("taken", None, 409), ("www", None, 422), ("my-app", "stale", 409)]:
        assert edit(writer, path, 8080, action="edit", custom_name=name, revision=revision).status_code == code
        assert current() == original
        assert access.route(old, reader) == (record.id, 8080)
    assert edit(writer, path, 8080, action="edit", custom_name="my-app").is_success
    if route != "@shared":
        assert access.route(old, reader) == (record.id, 8080)
        assert reader.metadata.lookup_app_route(target) is None
        routing = kubernetes_ingress.KubernetesIngress()
        reconcile.sync(routing, store, record.id, "8080")
        _, dual = api.create_namespaced_ingress.call_args.args
        assert dual["spec"]["tls"][0]["hosts"] == [old, target]
        assert [rule["host"] for rule in dual["spec"]["rules"]] == [old, target]
        assert reader.metadata.lookup_app_route(target) is None
        api.read_namespaced_ingress.side_effect = None
        live = api.read_namespaced_ingress.return_value
        live.metadata.labels = dual["metadata"]["labels"]
        live.metadata.uid = "ingress-one"
        live.metadata.deletion_timestamp = None
        api.api_client.sanitize_for_serialization.return_value = dual["spec"]
        reconcile.sync(routing, store, record.id, "8080")
        reconcile.sync(routing, store, record.id, "8080")
        assert live.spec["tls"][0]["hosts"] == [target]
    assert access.route(target, reader) == (record.id, 8080)
    assert reader.metadata.lookup_app_route(old) is None
    assert current()["desired"]["sharing"] == audience
    assert edit(writer, path, 8080, action="edit", custom_name="another").is_success
    assert edit(writer, path, 3000, action="edit", custom_name="my-app").status_code == 409


@pytest.mark.parametrize("setup", ["shared"], indirect=True)
@pytest.mark.parametrize("stage", ["upload", "connect"])
def test_other_replica_retires_link_before_first_app_byte(setup, stage, monkeypatch):
    import asyncio
    from urllib.parse import urlsplit

    import httpx
    from portal.sandboxes import Store

    writer, store, _, _, sandbox = setup
    path = f"{API}/sandboxes/{sandbox.name}/integrations/exposedPorts"
    assert edit(writer, path, 8080, ingress_class="@shared", sharing={"mode": "link"}).is_success
    old = writer.get(path, headers=headers()).json()["exposures"][0]["url"]
    catalog = store._backend(sandbox.record).catalog
    settings = replace(store.settings, database_url=str(store.metadata.engine.url))
    peer = Store(settings, custom=catalog.custom, core=catalog.core, namespaces=catalog.namespaces)
    client, guest = socket.socketpair()

    def retire():
        assert edit(writer, path, 8080, action="share", sharing={"mode": "private"}).is_success
        assert edit(writer, path, 8080, action="share", sharing={"mode": "link"}).is_success
        assert writer.get(path, headers=headers()).json()["exposures"][0]["url"] != old

    def connect(*_):
        if stage == "connect":
            retire()
        return client

    async def upload():
        yield b"start"
        if stage == "upload":
            await asyncio.to_thread(retire)
        yield b"finish"

    async def exercise(reader):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reader)) as browser:
            result = await browser.post(
                "http://127.0.0.1:8001/",
                headers={"host": urlsplit(old).hostname, "origin": old.rstrip("/")},
                content=upload(),
            )
            assert result.status_code == 404

    monkeypatch.setattr(preview, "connect", connect)
    with guest, client, TestClient(create_app(settings, peer, Omnigent(), app_port=8001)) as reader:
        asyncio.run(exercise(reader.app))
        assert client.fileno() == -1
        guest.settimeout(1)
        assert guest.recv(1) == b""
