import asyncio
import json
import time
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from kubernetes.client import ApiException
from starlette.websockets import WebSocketDisconnect
from test_oidc import OIDC
from test_portal import BASE, HEADERS, OTHER, OWNER, SETTINGS, Omnigent
from test_provisioning import CleanupKubernetes

from portal.app import create_app
from portal.auth import Authentication
from portal.integrations.agent_sandbox import execution
from portal.namespaces import UserNamespaces
from portal.sandboxes import Store


class AdminKubernetes(CleanupKubernetes):
    def list_cluster_custom_object(self, group, version, plural, limit, _continue):
        assert limit == 200
        values = list(self.items.values())
        if _continue:
            return {"items": deepcopy(values[1:])}
        return {"items": deepcopy(values[:1]), "metadata": {"continue": "next-page"}}

    def read_namespaced_pod(self, name, namespace):
        cr = self.items.get((namespace, name))
        if cr is None:
            raise ApiException(404)
        return SimpleNamespace(
            metadata=SimpleNamespace(
                name=name,
                namespace=namespace,
                uid="pod-uid-" + name,
                owner_references=[SimpleNamespace(uid=cr["metadata"]["uid"])],
            ),
            spec=SimpleNamespace(containers=[SimpleNamespace(name="host")]),
            status=SimpleNamespace(
                phase="Running",
                container_statuses=[],
                init_container_statuses=[],
                conditions=[],
            ),
        )


def admin_store():
    settings = replace(
        SETTINGS,
        admin_emails=json.dumps([OWNER.upper()]),
        namespace_policy=json.dumps(
            {**json.loads(SETTINGS.namespace_policy), "deleteWhenEmpty": True}
        ),
    )
    kube = AdminKubernetes()
    store = Store(
        settings,
        custom=kube,
        core=kube,
        namespaces=UserNamespaces(settings, kube, kube, kube),
        metadata=kube.metadata,
    )
    return store, kube


@pytest.fixture
def admin_setup():
    store, kube = admin_store()
    with TestClient(create_app(store.settings, store, Omnigent())) as browser:
        yield browser, store, kube


def foreign(kube, namespace="external-workloads", name="external-sandbox"):
    cr = {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": namespace + "-uid",
            "resourceVersion": "1",
        },
        "spec": {"podTemplate": {"spec": {"containers": [{"name": "runner"}]}}},
        "status": {
            "conditions": [{"type": "Ready", "status": "True", "observedGeneration": 1}]
        },
    }
    kube.items[(namespace, name)] = cr
    return cr


def test_admin_sees_database_owned_records_without_adopting_foreign_allocations(
    admin_setup,
):
    browser, store, kube = admin_setup
    store.create(OWNER).reference
    store.create(OTHER).reference
    external = foreign(kube)
    kube.read_namespaced_secret = Mock(
        side_effect=AssertionError("Admin inventory must not read Secrets")
    )
    response = browser.get(BASE + "/admin/sandboxes", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["role"] == "admin" and len(body["sandboxes"]) == 2
    assert {row["provider"] for row in body["sandboxes"]} == {"agentSandbox"}
    assert {"key": "openShell", "title": "OpenShell", "badge_id": "openshell"} in body["providers"]
    assert external["metadata"]["name"] not in {r["id"] for r in body["sandboxes"]}
    assert {r["owner"] for r in body["sandboxes"]} == {OWNER, OTHER}
    assert "podTemplate" not in response.text
    personal = browser.get(BASE + "/sandboxes", headers=HEADERS).json()
    assert "providers" not in personal
    assert personal["role"] == "admin" and personal["can_manage"]
    assert len(personal["sandboxes"]) == 1


@pytest.mark.parametrize(
    "headers,code",
    [
        ({"Cookie": "session=bob", "Origin": SETTINGS.origin}, 403),
        ({"Origin": SETTINGS.origin}, 401),
    ],
)
def test_unseeded_and_anonymous_cannot_list_delete_or_terminal(
    admin_setup, headers, code
):
    browser, store, kube = admin_setup
    cr = store.create(OTHER).reference
    kube.list_cluster_custom_object = Mock(
        side_effect=AssertionError("Unauthorized cluster read")
    )
    path = (
        BASE
        + "/admin/sandboxes/"
        + cr["metadata"]["name"]
        + "?namespace="
        + cr["metadata"]["namespace"]
        + "&uid="
        + cr["metadata"]["uid"]
    )
    assert (
        browser.get(BASE + "/admin/sandboxes?role=admin", headers=headers).status_code
        == code
    )
    assert browser.delete(path, headers=headers).status_code == code
    with browser.websocket_connect(
        path.split("?")[0] + "/terminal?namespace=" + cr["metadata"]["namespace"],
        headers=headers,
    ) as ws:
        assert ws.receive_json(mode="binary")["code"] == f"http-{code}"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert (cr["metadata"]["namespace"], cr["metadata"]["name"]) in kube.items


def test_admin_delete_exact_namespace_uid_and_managed_cleanup(admin_setup):
    browser, store, kube = admin_setup
    cr = store.create(OTHER).reference
    twin = foreign(kube, name=cr["metadata"]["name"])
    path = BASE + "/admin/sandboxes/" + cr["metadata"]["name"]
    query = (
        "?namespace=" + cr["metadata"]["namespace"] + "&uid=" + cr["metadata"]["uid"]
    )
    assert browser.delete(path, headers=HEADERS).status_code == 422
    assert (
        browser.delete(
            path + query.replace(cr["metadata"]["uid"], "stale"), headers=HEADERS
        ).status_code
        == 409
    )
    assert (
        browser.delete(
            path + query, headers={**HEADERS, "Origin": "https://attacker.test"}
        ).status_code
        == 403
    )
    result = browser.delete(path + query, headers=HEADERS)
    assert result.status_code == 202 and result.json()["status"] == "deleting"
    deadline = time.monotonic() + 2
    while (
        cr["metadata"]["namespace"] in kube.namespace_objects
        and time.monotonic() < deadline
    ):
        store.cleanup_namespaces()
        time.sleep(0.01)
    assert cr["metadata"]["namespace"] not in kube.namespace_objects
    assert (twin["metadata"]["namespace"], twin["metadata"]["name"]) in kube.items
    result = browser.delete(
        path + "?namespace=external-workloads&uid=" + twin["metadata"]["uid"],
        headers=HEADERS,
    )
    assert result.status_code == 404


def test_admin_terminal_requires_matching_sandbox_pod(admin_setup):
    _, store, kube = admin_setup
    cr = store.create(OTHER).reference
    target = store.admin_execution(cr["metadata"]["name"], cr["metadata"]["namespace"])
    assert target.scope == cr["metadata"]["namespace"]
    pod = kube.read_namespaced_pod(cr["metadata"]["name"], cr["metadata"]["namespace"])
    pod.metadata.owner_references[0].uid = "unrelated-pod"
    kube.read_namespaced_pod = Mock(return_value=pod)
    with pytest.raises(HTTPException) as error:
        store.admin_execution(cr["metadata"]["name"], cr["metadata"]["namespace"])
    assert error.value.status_code == 409


@pytest.mark.parametrize(
    "seed", ["{}", '["not-an-email"]', "[null]", '["alice@example.com\n"]']
)
def test_invalid_manual_seed_is_rejected(seed):
    with pytest.raises(ValueError):
        Authentication(replace(SETTINGS, admin_emails=seed))


def test_oidc_admin_seed_still_requires_groups_and_does_not_trust_session_role():
    auth = Authentication(replace(OIDC, admin_emails=json.dumps([OWNER])))
    claims = {
        "email": OWNER,
        "email_verified": True,
        "sub": "alice",
        "groups": [],
        "exp": time.time() + 100,
    }
    with pytest.raises(HTTPException) as error:
        auth.session(claims)
    assert error.value.status_code == 403


def test_admin_seed_revocation_and_untrusted_role():
    record = {
        "identity": {
            "owner": OWNER,
            "issuer": "https://idp.example.com",
            "client_id": "portal-client",
            "groups": ["developers"],
            "expires": time.time() + 100,
            "role": "admin",
        }
    }
    connection = SimpleNamespace(session=record)
    seeded = Authentication(replace(OIDC, admin_emails=json.dumps([OWNER])))
    assert asyncio.run(seeded.principal(connection, None)).role == "admin"
    assert asyncio.run(Authentication(OIDC).principal(connection, None)).role == "user"


def test_oidc_seeded_login_and_removal_reject_admin_api():
    import httpx2 as httpx
    from test_oidc import ORIGIN, Provider, login

    settings = replace(OIDC, admin_emails=json.dumps([OWNER]))
    kube, provider = AdminKubernetes(), Provider()
    store = Store(
        settings,
        custom=kube,
        core=kube,
        namespaces=UserNamespaces(settings, kube, kube, kube),
        metadata=kube.metadata,
    )
    app = create_app(settings, store, Omnigent())
    app.state.auth.client.client_kwargs["transport"] = httpx.MockTransport(
        provider.request
    )
    with TestClient(app, base_url=ORIGIN) as browser:
        login(browser, provider)
        assert browser.get(BASE + "/admin/sandboxes").json()["role"] == "admin"
        app.state.auth.admins.clear()
        assert browser.get(BASE + "/admin/sandboxes").status_code == 403


def test_admin_terminal_exec_target_and_revocation(admin_setup, monkeypatch):
    import portal.app as module

    browser, store, kube = admin_setup
    cr = store.create(OTHER).reference
    pod = kube.read_namespaced_pod(cr["metadata"]["name"], cr["metadata"]["namespace"])
    pod.spec.containers = [SimpleNamespace(name="runner")]
    kube.read_namespaced_pod = Mock(return_value=pod)

    class Exec:
        opened = True
        text = "admin terminal\r\n"

        def is_open(self):
            return self.opened

        def update(self, timeout):
            pass

        def read_all(self):
            result, self.text = self.text, ""
            return result

        def read_channel(self, channel):
            return ""

        def close(self):
            self.opened = False

    terminal = Exec()

    def attach(_method, name, namespace, **options):
        assert (
            name == cr["metadata"]["name"] and namespace == cr["metadata"]["namespace"]
        )
        assert options["container"] == "runner"
        return terminal

    monkeypatch.setattr(execution, "stream", attach)
    monkeypatch.setattr(module, "AUTH_RECHECK_SECONDS", 0.01)
    with browser.websocket_connect(
        BASE
        + f"/admin/sandboxes/{cr['metadata']['name']}/terminal?namespace={cr['metadata']['namespace']}",
        headers=HEADERS,
    ) as ws:
        assert ws.receive_json(mode="binary") == {"type": "ready"}
        assert ws.receive_text() == "admin terminal\r\n"
        browser.app.state.auth.admins.clear()
        assert ws.receive_json(mode="binary")["code"] == "http-403"
        with pytest.raises(WebSocketDisconnect):
            ws.receive_text()
    assert not terminal.opened


def test_terminal_inventory_combines_replicas_and_handles_missing_reports(admin_setup, monkeypatch):
    browser, store, kube = admin_setup
    activity = browser.app.state.terminal_activity
    activity.settings = replace(activity.settings, pod_uid="a", replica_selector="app=portal")
    first = str(store.create(OWNER).record.id)
    second = str(store.create(OTHER).record.id)
    for uid, counts in [("a", {first: 1}), ("b", {first: 1, second: 1}), ("retired", {first: 9})]:
        store.metadata.publish_terminal_counts(uid, counts, 20)

    def pod(uid, draining=False):
        return SimpleNamespace(metadata=SimpleNamespace(uid=uid, deletion_timestamp=draining or None),
                               status=SimpleNamespace(phase="Running"))

    roster = Mock(return_value=SimpleNamespace(items=[pod("a"), pod("b", draining=True)]))
    monkeypatch.setattr(kube, "list_namespaced_pod", roster)
    def inventory():
        response = browser.get(BASE + "/admin/sandboxes", headers=HEADERS)
        assert response.is_success
        data = response.json()
        return data["terminal_activity"], {s["portal_id"]: s["active_terminals"] for s in data["sandboxes"]}

    summary, rows = inventory()
    assert summary["coverage"] == "complete" and summary["total"] == 3 and summary["observed_at"]
    assert rows == {first: 2, second: 1}
    roster.assert_any_call(activity.settings.portal_namespace, label_selector="app=portal", _request_timeout=3)
    roster.return_value.items = [pod("a"), pod("replacement")]
    summary, rows = inventory()
    assert summary["coverage"] == "partial" and summary["total"] == 1
    assert rows == {first: 1, second: 0}
    roster.side_effect = ApiException(403)
    assert inventory()[0]["coverage"] == "partial"
    monkeypatch.setattr(store.metadata, "fresh_terminal_counts", Mock(side_effect=RuntimeError))
    summary, rows = inventory()
    assert summary == {"coverage": "unavailable", "total": None, "observed_at": None}
    assert list(rows.values()) == [None, None]


def test_two_portals_report_attached_user_and_admin_terminals(monkeypatch):
    from contextlib import ExitStack
    from portal import terminal_activity

    monkeypatch.setattr(terminal_activity, "HEARTBEAT_SECONDS", 0.05)
    kube = AdminKubernetes()
    roster = [
        SimpleNamespace(metadata=SimpleNamespace(uid=uid), status=SimpleNamespace(phase="Running"))
        for uid in ("replica-a", "replica-b")
    ]
    monkeypatch.setattr(kube, "list_namespaced_pod", Mock(return_value=SimpleNamespace(items=roster)))
    def attach(*args, **kwargs):
        stream = Mock()
        stream.is_open.return_value = True
        stream.update.side_effect = lambda **kwargs: time.sleep(0.005)
        stream.read_all.return_value = ""
        stream.read_channel.return_value = ""
        return stream
    monkeypatch.setattr(execution, "stream", attach)

    with ExitStack() as stack:
        clients = []
        for pod in roster:
            settings = replace(SETTINGS, admin_emails=json.dumps([OWNER]),
                               pod_uid=pod.metadata.uid, replica_selector="app=portal")
            store = Store(settings, custom=kube, core=kube,
                          namespaces=UserNamespaces(settings, kube, kube, kube), metadata=kube.metadata)
            clients.append(stack.enter_context(TestClient(create_app(settings, store, Omnigent()))))

        first, second = store.create(OWNER), store.create(OTHER)
        path = BASE + f"/sandboxes/{first.name}/terminal"
        admin_path = BASE + f"/admin/sandboxes/{second.name}/terminal?namespace={second.scope}"

        def expect_counts(one, two):
            until = time.monotonic() + 5
            while time.monotonic() < until:
                body = clients[0].get(BASE + "/admin/sandboxes", headers=HEADERS).json()
                summary = body["terminal_activity"]
                rows = {r["portal_id"]: r["active_terminals"] for r in body["sandboxes"]}
                if (summary["coverage"] == "complete" and summary["total"] == one + two
                    and rows == {str(first.record.id): one, str(second.record.id): two}):
                    return
                time.sleep(0.02)
            pytest.fail(f"Terminal counts did not converge: {summary}, {rows}")

        with ExitStack() as sessions:
            for browser, url in [(clients[0], path), (clients[1], path), (clients[1], admin_path)]:
                ws = sessions.enter_context(browser.websocket_connect(url, headers=HEADERS))
                assert ws.receive_json(mode="binary") == {"type": "ready"}
            expect_counts(2, 1)
        expect_counts(0, 0)
        for browser in clients:
            browser.portal.call(browser.app.state.activity.flush)
        for sandbox, count in [(first, 2), (second, 1)]:
            data = clients[0].get(BASE + f"/sandboxes/{sandbox.record.id}/activity", headers=HEADERS).json()
            assert data["opens"] == count and data["last"]["actor"] == OWNER


def test_admin_workspace_inspects_other_owner_without_granting_write_access(admin_setup):
    browser, store, _ = admin_setup
    sandbox = store.create(OTHER)
    workspace = browser.app.state.workspace.run = Mock(return_value={"ok": True})
    path = BASE + f"/admin/sandboxes/{sandbox.name}/workspace"
    params = {"namespace": sandbox.scope, "uid": sandbox.uid}
    ordinary = {**HEADERS, "Cookie": "session=bob"}
    assert browser.get(path, params=params).status_code == 401
    assert browser.get(path, params=params, headers=ordinary).status_code == 403
    for changes, expected in [
        ({"namespace": "other"}, 404), ({"uid": "stale"}, 409),
        ({"kind": "service"}, 422), ({"filename": "demo.conf"}, 422),
        ({"kind": "service", "filename": "../demo.conf"}, 422),
    ]:
        assert browser.get(path, params={**params, **changes}, headers=HEADERS).status_code == expected
    assert browser.post(path, params=params, json={"action": "apply"}, headers=HEADERS).status_code == 405
    workspace.assert_not_called()
    for query, operation in [
        ({}, {"action": "inspect"}),
        ({"kind": "service", "filename": "demo.conf"}, {"action": "read", "kind": "service", "name": "demo.conf"}),
        ({"kind": "startup", "filename": "init.sh"}, {"action": "read", "kind": "startup", "name": "init.sh"}),
    ]:
        response = browser.get(path, params={**params, **query}, headers=HEADERS)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        target, body = workspace.call_args.args
        assert target.sandbox_uid == sandbox.uid and body == operation
    read = path + "/read"
    for filename, kind in [("demo.conf", "service"), ("10-init.sh", "startup")]:
        body = {"kind": kind, "name": filename}
        response = browser.post(read, params=params, json=body, headers=HEADERS)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert workspace.call_args.args[1] == {"action": "read", **body}
    for hdr, query, payload, expected in [
        ({}, params, body, 403),
        ({**HEADERS, "Cookie": ""}, params, body, 401),
        (ordinary, params, body, 403),
        ({**HEADERS, "Origin": "https://other.example"}, params, body, 403),
        (HEADERS, {**params, "uid":"stale"}, body, 409),
        (HEADERS, {**params, "namespace":"other"}, body, 404),
        (HEADERS, params, {**body, "action":"save"}, 422),
        (HEADERS, params, {**body, "name":"../demo.conf"}, 422),
    ]:
        assert browser.post(read, params=query, json=payload, headers=hdr).status_code == expected
    store.mode(sandbox.name, OTHER, "Suspended")
    assert browser.get(path, params=params, headers=HEADERS).status_code == 409
    assert browser.post(read, params=params, json=body, headers=HEADERS).status_code == 409
    assert workspace.call_count == 5
