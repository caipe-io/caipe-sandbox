"""Private service rehearsal using real attachment storage and OpenShell messages."""

import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from openshell._proto import openshell_pb2 as pb
from test_openshell import setup_store
from test_portal import OWNER

from portal.coordination import claim
from portal.integrations.exposed_ports import profile, reconcile
from portal.storage import Conflict


@pytest.fixture
def lab(monkeypatch):
    platform = {
        "enabled": True,
        "openShellServiceDomain": "services.example.test",
        "sharedRouting": {"domain": "apps.example.test"},
        "domain": "ingress.example.test",
        "ingress": {"className": "internal", "tlsSecret": "tls"},
    }
    _, store, kube, native = setup_store(
        runtime_class="", allowed_runtime_classes='[""]',
        exposed_ports=json.dumps(platform),
    )
    sandbox = store.create(OWNER)
    key = sandbox.record.id
    backend = store._backend(sandbox.record)
    db = store.metadata
    pod = SimpleNamespace(
        spec=SimpleNamespace(host_network=False),
        metadata=SimpleNamespace(uid="pod-1", deletion_timestamp=None),
    )
    monkeypatch.setattr(backend, "workload", lambda cr: pod)
    disk = ["claim", "volume"]
    monkeypatch.setattr(backend, "restart_workspace", lambda cr: disk)
    services = {}

    def get(request, **kwargs):
        if request.name not in services:
            raise HTTPException(404, "absent")
        return services[request.name]

    def expose(request, **kwargs):
        assert request.name not in services
        assert request.domain and request.request_id
        endpoint = pb.ServiceEndpoint(
            metadata={"workspace": request.workspace_scope.workspace, "id": str(uuid4()),
                      "resource_version": 1},
            sandbox_id=sandbox.record.binding.reference["sandbox_id"],
            sandbox=request.sandbox, name=request.name, target_port=request.target_port,
            domain=True, authorization_mode=pb.SERVICE_AUTHORIZATION_MODE_STRIP,
            backend_http_version=pb.SERVICE_BACKEND_HTTP_VERSION_HTTP1,
        )
        services[request.name] = pb.ServiceEndpointResponse(
            endpoint=endpoint,
            application_url=f"https://{request.name[:16]}.services.example.test/",
        )
        return services[request.name]

    native.GetService = Mock(side_effect=get)
    native.ExposeService = Mock(side_effect=expose)
    native.DeleteService = Mock(side_effect=lambda request, **kw: services.pop(request.name))

    def entry(port=8080):
        return db.exposed_port_entries(key, port, include_service=True).get(str(port), {})

    def save(port=8080, enabled=True, shared=True):
        desired = {"enabled": enabled}
        if shared and enabled:
            desired["route"] = "shared"
        db.save_exposed_port(
            key, port, entry(port).get("revision", "none"), desired,
            db.get_sandbox(key).revision,
            new_hostname=f"app-{uuid4().hex}.apps.example.test" if shared and enabled else None,
        )

    def sync(port=8080, config=None):
        reconcile.sync_service(store, config or profile.policy(store), str(key), str(port))

    save()
    yield SimpleNamespace(
        key=key, store=store, native=native, pod=pod, disk=disk, services=services,
        entry=entry, save=save, sync=sync, expose=expose, backend=backend,
        sweep=lambda: reconcile.reconcile_services(store, lambda: False),
    )
    store.close()
    kube.metadata.close()


def test_mixed_routes_retries_and_cleanup(lab):
    lab.save(3000, shared=False)
    initial = lab.store.metadata.get_sandbox(lab.key)
    with claim(lab.store.metadata, f"app-service/{lab.key}/8080"):
        lab.sweep()
        assert lab.entry()["app_service"] is None
        assert lab.entry(3000)["app_service"]["state"] == "declared"
    lab.sweep()
    lab.sweep()
    assert lab.native.ExposeService.call_count == len(lab.services) == 2
    assert lab.store.metadata.get_sandbox(lab.key) == initial
    first = lab.entry()["app_service"]
    sibling = lab.entry(3000)["app_service"]
    assert first["name"] != sibling["name"]
    assert first["hostname"] != lab.entry()["hostname"]
    assert first["workload"]["disk"] == lab.disk
    lab.save(enabled=False)
    lab.sweep()
    assert lab.entry()["app_service"] is None
    assert list(lab.services) == [sibling["name"]]
    lab.save()
    lab.sweep()
    assert lab.entry()["app_service"]["name"] != first["name"]
    assert lab.entry(3000)["app_service"] == sibling


def test_removal_wins_over_delayed_reply(lab):
    def delayed(request, **kwargs):
        result = lab.expose(request)
        lab.save(enabled=False)
        return result

    lab.native.ExposeService.side_effect = delayed
    with pytest.raises(Conflict):
        lab.sync()
    assert lab.entry()["app_service"]["state"] == "pending"
    lab.sweep()
    assert not lab.services
    assert lab.entry()["app_service"] is None


def test_lost_create_response_and_unavailable_gateway(lab):
    def lost(request, **kwargs):
        lab.expose(request)
        raise HTTPException(504, "timeout")

    lab.native.ExposeService.side_effect = lost
    lab.sweep()
    pending = lab.entry()["app_service"]
    assert pending["state"] == "pending"
    lab.sweep()
    assert lab.entry()["app_service"]["name"] == pending["name"]
    assert lab.entry()["app_service"]["state"] == "declared"
    assert lab.native.ExposeService.call_count == 1
    lab.save(enabled=False)
    delete = lab.native.DeleteService.side_effect
    lab.native.DeleteService.side_effect = HTTPException(503, "gateway offline")
    lab.sweep()
    assert lab.entry()["app_service"]["state"] == "retiring"
    lab.native.DeleteService.side_effect = delete
    lab.sweep()
    assert not lab.services


def test_replacement_uses_new_name_and_preserves_public_route(lab):
    lab.sync()
    original = lab.entry()
    lab.pod.metadata.uid = "pod-2"
    lab.sync()
    assert not lab.services
    lab.sync()
    current = lab.entry()
    assert current["hostname"] == original["hostname"]
    assert current["app_service"]["name"] != original["app_service"]["name"]
    assert current["app_service"]["workload"]["pod_uid"] == "pod-2"
    lab.disk[0] = "unexpected"
    with pytest.raises(Conflict, match="workspace"):
        lab.sync()


def test_unexpected_service_is_never_overwritten_or_deleted(lab):
    lab.sync()
    reply = next(iter(lab.services.values()))
    reply.endpoint.metadata.id = "somebody-else"
    with pytest.raises(Conflict):
        lab.sync()
    lab.save(enabled=False)
    with pytest.raises(Conflict):
        lab.sync()
    lab.native.DeleteService.assert_not_called()
    assert lab.native.ExposeService.call_count == 1


def test_disabled_by_default_and_cleanup_on_opt_out(lab):
    off = profile.Platform(enabled=True, sharedRouting={"domain": "apps.example.test"})
    lab.sync(config=off)
    lab.native.GetService.assert_not_called()
    lab.sync()
    lab.sync(config=off)
    assert not lab.services


def test_unknown_outcome_is_cleaned_even_if_create_lands_after_removal(lab):
    lab.native.ExposeService.side_effect = HTTPException(504, "timeout")
    lab.sweep()
    request = lab.native.ExposeService.call_args.args[0]
    lab.save(enabled=False)
    lab.sync()
    assert lab.entry()["app_service"]["state"] == "retiring"
    lab.expose(request)
    lab.sync()
    assert lab.entry()["app_service"] is None
    assert not lab.services


def test_missing_service_and_external_revision_never_reuse_the_name(lab):
    lab.sync()
    original = lab.entry()["app_service"]
    lab.services.clear()
    lab.sync()
    lab.sync()
    assert lab.entry()["app_service"]["name"] != original["name"]
    next(iter(lab.services.values())).endpoint.metadata.resource_version += 1
    with pytest.raises(Conflict):
        lab.sync()
    assert lab.entry()["app_service"]["state"] == "unverified"
    lab.native.DeleteService.assert_not_called()


@pytest.mark.parametrize("bad", ["gateway_url", "application_url"])
def test_unexpected_routing_is_withdrawn(lab, bad):
    def misconfigured(request, **kwargs):
        response = lab.expose(request)
        setattr(response, bad, "https://wrong.example.test/")
        return response

    lab.native.ExposeService.side_effect = misconfigured
    with pytest.raises(Conflict):
        lab.sync()
    assert not lab.services
    assert lab.entry()["app_service"] is None


def test_retry_uses_the_same_request_and_service_name(lab):
    lab.native.ExposeService.side_effect = HTTPException(503, "gateway offline")
    lab.sweep()
    first = lab.native.ExposeService.call_args.args[0]
    lab.native.ExposeService.side_effect = lab.expose
    lab.sync()
    assert first == lab.native.ExposeService.call_args.args[0]
    assert lab.entry()["app_service"]["name"] == first.name


def test_replacement_during_create_is_not_adopted_on_retry(lab):
    def replaced(request, **kwargs):
        original = lab.expose(request)
        replacement = pb.ServiceEndpointResponse()
        replacement.CopyFrom(original)
        replacement.endpoint.metadata.id = "different-instance"
        lab.services[request.name] = replacement
        return original

    lab.native.ExposeService.side_effect = replaced
    for _ in range(2):
        with pytest.raises(Conflict, match="identity changed"):
            lab.sync()
    assert lab.entry()["app_service"]["state"] == "pending"
    assert lab.native.ExposeService.call_count == 1
    lab.native.DeleteService.assert_not_called()


def test_deletion_cleans_up_without_a_running_workload(lab):
    lab.sync()
    lab.store.delete(str(lab.key), OWNER)
    lab.sweep()
    assert not lab.services
    assert lab.entry()["app_service"] is None


def test_private_domain_cannot_be_a_public_app_domain():
    with pytest.raises(ValueError, match="separate private domain"):
        profile.Platform(
            enabled=True, sharedRouting={"domain": "apps.example.test"},
            openShellServiceDomain="apps.example.test",
        )
