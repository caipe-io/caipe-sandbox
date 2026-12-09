"""Shared routing contracts exercised with a provider other than OpenShell."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict
from fastapi import HTTPException
from inventory_fakes import as_sandbox
from kubernetes.client import ApiException
from test_portal import OWNER
from test_profiles import store_for

from portal import execution, integrations
from portal.controls import SandboxUpdate
from portal.integrations.agent_sandbox import execution as native_execution
from portal.integrations.kubernetes.inventory import PREFIX, manifest
from portal.integrations.agent_sandbox.service import Integration as NativeIntegration
from portal.integrations.status import OperationStatus
from portal.namespaces import namespace_name
from portal.storage.schema import sandboxes


@pytest.fixture
def another_runtime(monkeypatch):
    class Backend(NativeIntegration):
        key = "anotherRuntime"

        def __init__(self, store, *, catalog=None):
            super().__init__(store, catalog=catalog)
            self.calls = []

        def status(self, cr, row):
            return {
                **row,
                "state": "Suspended",
                "integrations": [
                    {
                        "id": "another-runtime",
                        "title": "Another runtime",
                        "layer": "Runtime",
                        "state": "active",
                        "icon": "box",
                    }
                ],
            }

        def mode(self, cr, mode, **kwargs):
            self.calls.append(("mode", mode))
            return cr

        def configure(self, cr, size):
            self.calls.append(("configure", size))
            return cr

        def control(self, cr, control, mode):
            self.calls.append(("control", control, mode))
            return cr

        def delete(self, cr, **kwargs):
            self.calls.append(("delete",))
            return {"status": "deleting"}

        def usage(self, cr):
            return {"pods": 2}

        def execution(self, cr, *, admin=False):
            from execution_fakes import target

            return target(lambda command, **kwargs: ("native-stream", command))

        def recover(self, **kwargs):
            return []

        def retained_usage(self, owner, uids):
            return {}

        def cleanup(self):
            pass

        def close(self):
            self.calls.append(("close",))

    bootstrap = Mock()
    provider = SimpleNamespace(
        key="anotherRuntime",
        Integration=Backend,
        profile_model=integrations.agent_sandbox.profile_model,
        managed=lambda cr: (
            cr.get("metadata", {})
            .get("annotations", {})
            .get("sandbox.caipe.io/backend")
            == "anotherRuntime"
        ),
        reserved_prefixes=("another-runtime.example/",),
        namespace_name=lambda settings, owner, sandbox=None: (
            namespace_name(settings, owner, sandbox) + "-other"
        ),
        namespace_labels=lambda settings: {"another-runtime.example/managed": "true"},
        supports_namespace=lambda settings: True,
        sandbox_name=lambda request: "other-" + str(request).replace("-", "")[:10],
        bootstrap=bootstrap,
    )
    monkeypatch.setattr(integrations, "PROVIDERS", (*integrations.PROVIDERS, provider))
    return provider


def test_registered_provider_owns_its_profile_and_runtime(another_runtime):
    from portal import profiles

    class RuntimeProfile(BaseModel):
        image: str

    another_runtime.profile_model = RuntimeProfile
    another_runtime.profile = SimpleNamespace(
        capabilities=lambda settings: {"resize": False},
        render=lambda profile, size, settings: {"image": profile.anotherRuntime.image},
    )
    model = profiles.build_profile_model()
    store, _ = store_for()
    profile = model.model_validate({
        "id": "sample", "title": "Sample",
        "integrations": {"anotherRuntime": {"image": "example.invalid/sample"}},
    })
    snapshot = profile.snapshot_definition()
    assert snapshot["integrations"] == {"anotherRuntime": {"image": "example.invalid/sample"}}
    assert model.model_validate(snapshot).revision == profile.revision
    with pytest.raises(ValueError, match="under integrations"):
        model.model_validate({"id": "sample", "title": "Sample", **snapshot["integrations"]})
    assert isinstance(profile.anotherRuntime, RuntimeProfile)
    assert profile.public()["backend"] == "anotherRuntime"
    assert store.profiles.render(profile, None) == {"image": "example.invalid/sample"}
    assert store.integrations.for_profile(profile) is store.integrations.items["anotherRuntime"]


def test_registered_profile_option_coexists_with_provider_and_survives_reload(
    monkeypatch,
):
    from portal import profiles
    from portal.integrations.kubernetes.inventory import resolve

    class AuditOptions(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        enabled: bool

    option = SimpleNamespace(key="audit", profile_model=AuditOptions)
    monkeypatch.setattr(integrations, "PROFILE_OPTIONS", (option,))
    model = profiles.build_profile_model()
    store, _ = store_for()
    catalog = store.profiles
    legacy = catalog.get().snapshot_definition()
    definition = {
        **legacy,
        "integrations": {
            "agentSandbox": legacy["agentSandbox"],
            "audit": {"enabled": False},
        },
    }
    del definition["agentSandbox"]
    profile = model.model_validate(definition)
    assert integrations.profile_backend(profile) is integrations.agent_sandbox
    assert isinstance(profile.audit, AuditOptions)
    assert model.model_validate(legacy).snapshot_definition() == legacy
    _, snapshot = resolve(store.settings, OWNER, catalog=catalog, profile=profile)
    assert snapshot["schemaVersion"] == 2
    assert snapshot["definition"] == definition
    assert model.model_validate(snapshot["definition"]).revision == snapshot["revision"]
    assert snapshot["revision"] != model.model_validate(legacy).revision
    for blocks in (
        {"audit": {"enabled": True}},
        {**definition["integrations"], "audit": {"enabled": 1}},
    ):
        with pytest.raises(ValueError):
            model.model_validate({**definition, "integrations": blocks})


@pytest.mark.parametrize("key", ["openShell", "id", "integrations"])
def test_profile_key_requires_one_owner(key, monkeypatch):
    from portal.profiles import build_profile_model

    monkeypatch.setattr(
        integrations,
        "PROFILE_OPTIONS",
        (SimpleNamespace(key=key, profile_model=integrations.openshell.profile_model),),
    )
    with pytest.raises(
        ValueError,
        match="Duplicate profile integration key|conflicts with a core field",
    ):
        build_profile_model()


def bind_test_runtime(store, kube, cr):
    # Set up a saved allocation from the test provider; native tags cannot switch it.
    meta = cr["metadata"]
    kube.items[(meta["namespace"], meta["name"])]["metadata"]["annotations"][
        PREFIX + "backend"
    ] = "anotherRuntime"
    with store.metadata.engine.begin() as connection:
        connection.execute(
            sandboxes.update()
            .where(sandboxes.c.name == meta["name"])
            .values(provider="anotherRuntime", profile_snapshot=None)
        )


def test_new_backend_routes_shared_status_lifecycle_and_execution(another_runtime):
    store, kube = store_for()
    cr = store.create(OWNER).reference
    key = (cr["metadata"]["namespace"], cr["metadata"]["name"])
    bind_test_runtime(store, kube, cr)
    cr = kube.items[key]
    row = store.status_view(as_sandbox(store, cr))
    assert row["integrations"][0]["title"] == "Another runtime"
    backend = store.integrations.items["anotherRuntime"]
    store.mode(key[1], OWNER, "Suspended").reference
    assert backend.calls == [("mode", "Suspended")]
    store.integrations.catalog.core.read_namespaced_pod = Mock(
        side_effect=AssertionError("This provider has no Pod")
    )
    target = store.integrations.execution(as_sandbox(store, cr))
    assert execution.connect(target, ["sh"]) == ("native-stream", ["sh"])
    store.integrations.close()
    assert backend.calls[-1] == ("close",)


def test_registered_provider_reports_progress_from_saved_operation(another_runtime):
    store, kube = store_for()
    vm = store.create(OWNER)
    bind_test_runtime(store, kube, vm.reference)
    vm = store.get(vm.name, OWNER)
    record = store._begin(vm, "configure", vm.record.manifest, vm.requested_mode, OWNER)
    another_runtime.operation_status = lambda saved: (
        OperationStatus("Resizing", "Applying new limits")
        if saved.operation.kind == "configure" else None
    )

    def inventory():
        return store.status_view(store.get(vm.name, OWNER))

    row = inventory()
    assert (row["state"], row["message"]) == ("Resizing", "Applying new limits")
    store.metadata.operation_needs_attention(
        record.id, expected_revision=record.revision, error="Quota exceeded"
    )
    row = inventory()
    assert row["message"] == "Quota exceeded"
    assert row["operation"]["state"] == "needs_attention"
    another_runtime.operation_status = lambda saved: None
    assert inventory()["state"] == "Suspended"


def test_selected_backend_owns_native_mutations(another_runtime):
    store, kube = store_for()
    cr = store.create(OWNER).reference
    meta = cr["metadata"]
    bind_test_runtime(store, kube, cr)
    for operation in ("create", "patch", "delete"):
        setattr(
            kube,
            operation + "_namespaced_custom_object",
            Mock(
                side_effect=AssertionError(
                    "Native writes must use the selected integration"
                )
            ),
        )
    backend = store.integrations.items["anotherRuntime"]
    size = store.profiles.size(store.profiles.get())
    store.mode(meta["name"], OWNER, "Suspended").reference
    store.configure(meta["name"], OWNER, size).reference
    store.admin_control(
        meta["name"],
        meta["namespace"],
        meta["uid"],
        SandboxUpdate(
            resource_version=as_sandbox(store, cr).resource_version, disabled=True
        ),
        OWNER,
    ).reference
    assert store.admin_delete(meta["name"], meta["namespace"], meta["uid"]) == {
        "status": "deleting"
    }
    assert [call[0] for call in backend.calls] == [
        "mode",
        "configure",
        "mode",
        "delete",
    ]
    assert backend.calls[2] == ("mode", "Suspended")
    assert store.get(meta["name"], OWNER).record.control["disabled"] is True
    for operation in ("create", "patch", "delete"):
        getattr(kube, operation + "_namespaced_custom_object").assert_not_called()


@pytest.mark.parametrize("tamper", [None, "owner", "request-id", "application"])
def test_native_create_collision_does_not_reenter_portal_inventory(tamper):
    store, kube = store_for()
    cr = store.create(OWNER).reference
    meta = cr["metadata"]
    request_id = meta["annotations"][PREFIX + "request-id"]
    body = manifest(
        store.settings, OWNER, request_id=request_id, catalog=store.profiles
    )
    existing = kube.items[(meta["namespace"], meta["name"])]
    if tamper == "application":
        existing["metadata"]["labels"]["app.kubernetes.io/name"] = (
            "unrelated-controller"
        )
    elif tamper:
        existing["metadata"]["annotations"][PREFIX + tamper] = "unrelated-value"
    kube.create_namespaced_custom_object = Mock(side_effect=[body, ApiException(409)])
    store.get = Mock(
        side_effect=AssertionError("An integration must read its own native identity")
    )
    backend = store.integrations.items["agentSandbox"]
    if tamper:
        with pytest.raises(HTTPException) as error:
            backend.create(body, request_id)
        assert error.value.status_code == 409
    else:
        assert backend.create(body, request_id) == cr
    store.get.assert_not_called()


def test_new_backend_owns_namespace_details(another_runtime):
    store, _ = store_for()
    name = store.integrations.catalog.namespaces.ensure(OWNER, backend="anotherRuntime")
    assert name.endswith("-other")
    another_runtime.bootstrap.assert_called_once()
    ns = store.integrations.catalog.core.namespace_objects[name]
    assert ns["metadata"]["labels"]["sandbox.caipe.io/backend"] == "anotherRuntime"
    assert ns["metadata"]["labels"]["another-runtime.example/managed"] == "true"


@pytest.mark.parametrize(
    "metadata",
    [
        {"annotations": {"sandbox.caipe.io/backend": "unavailableRuntime"}},
        {
            "annotations": {"sandbox.caipe.io/backend": "agentSandbox"},
            "labels": {"sandbox.caipe.io/backend": "anotherRuntime"},
        },
        {
            "annotations": {"sandbox.caipe.io/backend": "agentSandbox"},
            "labels": {"openshell.ai/managed-by": "openshell"},
        },
    ],
)
def test_unknown_or_conflicting_backend_cannot_fall_back_to_direct_execution(metadata):
    store, _ = store_for()
    with pytest.raises(HTTPException) as error:
        store.integrations.catalog.backend_for({"metadata": metadata})
    assert error.value.status_code == 409


def test_raw_pod_never_falls_back_to_kubernetes(monkeypatch):
    api = Mock()
    monkeypatch.setattr(native_execution.client, "ApiClient", api)
    with pytest.raises(HTTPException, match="execution transport is unavailable"):
        execution.connect(
            SimpleNamespace(metadata=SimpleNamespace(name="pod", namespace="ns")),
            ["sh"],
        )
    api.assert_not_called()


def test_backend_defaults_still_obey_platform_resource_controls(monkeypatch):
    from portal import profiles

    store, _ = store_for()
    profile = store.profiles.get().model_copy(update={"ui": None})
    oversized = store.profiles.size(profile).model_copy(
        update={"cpu_request_millicores": 999999, "cpu_limit_millicores": 999999}
    )
    adapter = SimpleNamespace(
        profile=SimpleNamespace(
            size=lambda profile, settings: oversized,
            validate_size=lambda size, settings: None,
        )
    )
    monkeypatch.setattr(profiles, "profile_backend", lambda profile: adapter)
    with pytest.raises(HTTPException) as error:
        store.profiles.size(profile)
    assert error.value.status_code == 422


def test_future_runtime_control_panel_uses_common_routing_and_durable_operations(
    another_runtime,
    monkeypatch,
):
    store, kube = store_for()
    cr = store.create(OWNER).reference
    bind_test_runtime(store, kube, cr)
    sandbox = store.get(cr["metadata"]["name"], OWNER)
    backend = store.integrations.items["anotherRuntime"]
    descriptor = {
        "id": "another-runtime",
        "title": "Another runtime",
        "icon": "box",
    }
    controller = SimpleNamespace(
        descriptor=descriptor,
        supports_sandbox=lambda record: record.provider == "anotherRuntime",
    )
    controller.read = Mock(return_value={"settings": {"network": "private"}})
    controller.plan = Mock(
        return_value=(sandbox.record.manifest, {"native_revision": "v2"})
    )
    controller.apply = Mock()
    monkeypatch.setattr(
        integrations, "UI_INTEGRATIONS", (*integrations.UI_INTEGRATIONS, controller)
    )
    assert store.status_view(sandbox)["control_panels"] == [descriptor]
    current = store.integration_panel(sandbox, "another-runtime")
    assert current["settings"] == {"network": "private"}
    body = SimpleNamespace(
        uid=current["uid"],
        revision=current["revision"],
        native_revision="v2",
        configuration={"network": "private"},
    )
    updated = store.update_integration(sandbox, "another-runtime", body, OWNER)
    assert updated.record.operation is None
    assert controller.apply.call_args.args[0] is backend
    assert controller.apply.call_args.args[3] == {"native_revision": "v2"}
    with pytest.raises(HTTPException) as error:
        store.integration_panel(updated, "openshell")
    assert error.value.status_code == 404


def test_multiple_ui_integrations_share_one_backend_without_owning_its_lifecycle(
    monkeypatch,
):
    from copy import deepcopy

    controllers = []
    for key in ("first", "second"):

        def prepare(manifest, configuration, key=key):
            result = deepcopy(manifest)
            result["metadata"].setdefault("annotations", {})[f"example.org/{key}"] = (
                configuration["value"]
            )
            return result

        controllers.append(
            SimpleNamespace(
                descriptor={"id": key, "title": key, "icon": "box"},
                supports_profile=lambda profile: profile.agentSandbox is not None,
                supports_sandbox=lambda record: record.provider == "agentSandbox",
                creation_defaults=lambda profile: {"value": "profile-default"},
                prepare_creation=prepare,
                read=Mock(return_value={"available": True}),
            )
        )
    monkeypatch.setattr(integrations, "UI_INTEGRATIONS", tuple(controllers))
    store, _ = store_for()
    assert [item["id"] for item in integrations.creation_ui(store.profiles.get())] == [
        "first",
        "second",
    ]
    sandbox = store.create(
        OWNER,
        integration_configuration={
            "first": {"value": "one"},
            "second": {"value": "two"},
        },
    )
    assert sandbox.record.provider == "agentSandbox"
    assert (
        sandbox.record.manifest["metadata"]["annotations"]["example.org/first"] == "one"
    )
    assert (
        sandbox.record.manifest["metadata"]["annotations"]["example.org/second"]
        == "two"
    )
    assert [item["id"] for item in store.status_view(sandbox)["control_panels"]] == [
        "first",
        "second",
    ]
    for controller in controllers:
        assert store.integration_panel(sandbox, controller.descriptor["id"])[
            "available"
        ]
        assert (
            controller.read.call_args.args[0]
            is store.integrations.items["agentSandbox"]
        )
        with pytest.raises(HTTPException) as error:
            store.update_integration(
                sandbox,
                controller.descriptor["id"],
                SimpleNamespace(
                    uid=sandbox.uid,
                    revision=sandbox.record.revision,
                ),
                OWNER,
            )
        assert error.value.status_code == 405


def test_future_integration_reconciles_scope_controls_through_the_common_hook(
    another_runtime, monkeypatch
):
    store, kube = store_for()
    cr = store.create(OWNER).reference
    bind_test_runtime(store, kube, cr)
    sandbox = store.get(cr["metadata"]["name"], OWNER)
    ineligible = replace(
        sandbox, record=sandbox.record.model_copy(update={"title": "Skipped"})
    )
    controller = SimpleNamespace(
        supports_scope=lambda record: (
            record.provider == "anotherRuntime" and record.title != "Skipped"
        ),
        reconcile_scope=Mock(),
    )
    monkeypatch.setattr(store, "admin_list", lambda: [ineligible, sandbox, sandbox])
    monkeypatch.setattr(integrations, "UI_INTEGRATIONS", ())
    monkeypatch.setattr(integrations, "SCOPE_RECONCILERS", {"future-policy": controller})
    assert store.reconcile_controls() == []
    controller.reconcile_scope.assert_called_once_with(
        store.integrations.items["anotherRuntime"], sandbox.record
    )
