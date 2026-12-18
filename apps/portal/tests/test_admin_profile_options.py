import json
from copy import deepcopy
from dataclasses import replace
from uuid import uuid4

import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

from portal.app import ProfileChange, create_app
from portal.integrations.exposed_ports.profile import ExposedPortsProfile, Platform
from portal.profile_migration import convert_values
from portal.profiles import Profile, Profiles
from portal.storage import Conflict
from test_openshell import setup_store, runtime_class  # noqa: F401
from test_portal import HEADERS, BASE, OWNER, SETTINGS, Omnigent
from test_profiles import store_for


COMMAND = "/terminal/command"
LOG = "/integrations/openShell/spec/environment/LOG_LEVEL"
COMMAND_SCHEMA = {
    "type": "array",
    "items": {"type": "string"},
    "title": "Terminal command",
}


def test_converter_preserves_revision_and_all_port_cases():
    original = json.loads(SETTINGS.profiles)[0]
    original["integrations"] = {
        "agentSandbox": original.pop("agentSandbox"),
        "exposedPorts": {"allowedPorts": [8080]},
    }
    values, count = convert_values(yaml.safe_dump({"profiles": [original]}))
    converted = yaml.safe_load(values)["profiles"][0]
    assert count == 1
    assert "ui" not in converted
    assert converted["admin"]["exposedPorts"]["allowedPorts"] == [8080]
    assert (
        Profile.model_validate(original).revision
        == Profile.model_validate(converted).revision
    )
    assert convert_values(values) == (values, 0)
    platform = Platform(
        enabled=True,
        domain="example.test",
        ingress={"className": "internal", "tlsSecret": "cert"},
    )
    assert 65535 in platform.ports(ExposedPortsProfile())
    assert 5173 in platform.ports(ExposedPortsProfile(allowedPorts=[]))
    assert platform.ports(ExposedPortsProfile(enabled=False)) == []
    assert platform.ports(ExposedPortsProfile(allowedPorts=[8000])) == [8000]


def test_options_survive_retry_edit_reset_and_profile_sync():
    settings, _, _, _ = setup_store()
    raw = json.loads(settings.profiles)[0]
    raw["openShell"]["spec"]["environment"]["LOG_LEVEL"] = "info"
    raw["admin"] = raw.pop("ui") | {
        "custom_editable_fields": {
            COMMAND: COMMAND_SCHEMA,
            LOG: {"type": "string", "enum": ["info", "debug"]},
        }
    }
    settings, store, _, _ = setup_store(profiles=json.dumps([raw]))
    profile = store.profiles.get()
    request = dict(
        request_id=uuid4(),
        profile_revision=profile.revision,
        profile_overrides={LOG: "debug"},
    )
    sandbox = store.create(OWNER, **request)
    assert sandbox.record.manifest["spec"]["environment"]["LOG_LEVEL"] == "debug"
    assert (
        sandbox.profile_snapshot["definition"]["openShell"]["spec"]["environment"][
            "LOG_LEVEL"
        ]
        == "info"
    )

    def change(s, revision=profile.revision, **kw):
        return ProfileChange(
            uid=s.uid, revision=s.record.revision, profile_revision=revision, **kw
        )

    with pytest.raises(HTTPException, match="turn off"):
        store.save_profile(sandbox, change(sandbox, overrides={COMMAND: ["sh"]}))
    suspended = store.mode(sandbox.name, OWNER, "Suspended")
    with pytest.raises(HTTPException, match="cannot be edited"):
        store.save_profile(suspended, change(suspended, overrides={LOG: "info"}))
    edit = change(suspended, overrides={COMMAND: ["/bin/bash"]})
    store.save_profile(suspended, edit)
    with pytest.raises(Conflict):
        store.save_profile(suspended, edit)
    current = store.get(sandbox.name, OWNER)
    assert current.profile_snapshot["overrides"][COMMAND] == ["/bin/bash"]
    store.save_profile(current, change(current, overrides={COMMAND: None}))
    raw["terminal"] = {"command": ["/bin/sh", "-l"]}
    raw["admin"]["resources"]["default"]["limits"]["cpu"] = "1"
    raw["openShell"]["spec"]["template"]["resources"]["limits"]["cpu"] = "1"
    raw["openShell"]["spec"]["environment"]["LOG_LEVEL"] = "debug"
    store.profiles = Profiles(replace(settings, profiles=json.dumps([raw])))
    current = store.get(sandbox.name, OWNER)
    changes = store.configuration(current)["profile_changes"]
    assert changes["updated"] and changes["blocked"] is None
    assert changes["policy_changed"] is False
    assert changes["defaults_changed"] is True
    assert changes["current"] == changes["latest"]
    for document in (changes["current"], changes["latest"]):
        assert "resources" not in document
        assert "command" not in document["terminal"]
        assert "resources" not in document["integrations"]["openShell"]["spec"]["template"]
        assert (
            "LOG_LEVEL"
            not in document["integrations"]["openShell"]["spec"]["environment"]
        )
    raw["description"] = "Updated profile guidance"
    store.profiles = Profiles(replace(settings, profiles=json.dumps([raw])))
    changes = store.configuration(current)["profile_changes"]
    assert changes["latest"] == {
        **changes["current"],
        "description": raw["description"],
    }
    old_allocation = current.allocation
    old_manifest = deepcopy(current.record.manifest)
    store.save_profile(current, change(current, changes["latest_revision"]), sync=True)
    saved = store.get(sandbox.name, OWNER)
    assert saved.profile_snapshot["overrides"] == {
        LOG: "debug",
        COMMAND: profile.terminal.command,
    }
    assert saved.allocation == old_allocation and saved.record.manifest == old_manifest
    assert saved.profile_snapshot["definition"]["terminal"] == raw["terminal"]
    assert store.create(OWNER, **request).record.id == sandbox.record.id
    assert store.configuration(saved)["profile_changes"]["updated"] is False


@pytest.mark.parametrize("locked", [True, False])
def test_conflicting_new_rule_blocks_sync_without_changing_the_sandbox(locked):
    settings, _, _, _ = setup_store()
    raw = json.loads(settings.profiles)[0]
    raw["admin"] = raw.pop("ui") | {"custom_editable_fields": {COMMAND: COMMAND_SCHEMA}}
    settings, store, _, _ = setup_store(profiles=json.dumps([raw]))
    sandbox = store.create(OWNER)
    stopped = store.mode(sandbox.name, OWNER, "Suspended")
    original = deepcopy(stopped.profile_snapshot)
    raw["terminal"] = {"command": ["new-shell"]}
    if locked:
        raw["admin"]["custom_editable_fields"] = {}
    else:
        raw["admin"]["custom_editable_fields"][COMMAND] = {
            **COMMAND_SCHEMA,
            "maxItems": 1,
        }
    store.profiles = Profiles(replace(settings, profiles=json.dumps([raw])))
    changes = store.configuration(stopped)["profile_changes"]
    assert changes["updated"] and changes["blocked"] and COMMAND in changes["blocked"]
    with pytest.raises(HTTPException) as error:
        store.save_profile(
            stopped,
            ProfileChange(
                uid=stopped.uid,
                revision=stopped.record.revision,
                profile_revision=changes["latest_revision"],
            ),
            sync=True,
        )
    assert error.value.status_code == 409
    assert store.get(sandbox.name, OWNER).profile_snapshot == original


def test_reject_undeclared_writes_before_provisioning():
    store, _ = store_for()
    with pytest.raises(HTTPException, match="Unknown profile override"):
        store.create(
            OWNER,
            profile_overrides={
                "/integrations/agentSandbox/spec/podTemplate/spec/hostNetwork": True
            },
        )
    raw = deepcopy(json.loads(SETTINGS.profiles)[0])
    raw["admin"] = raw.pop("ui", {}) | {
        "custom_editable_fields": {"/admin/exposedPorts/enabled": {"type": "boolean"}}
    }
    with pytest.raises(ValueError, match="Unsupported editable field"):
        Profile.model_validate(raw)
    with TestClient(create_app(SETTINGS, store, Omnigent())) as browser:
        assert browser.get(BASE + "/profiles", headers=HEADERS).status_code == 200


def test_integration_panels_are_owned_and_unique(monkeypatch):
    from types import SimpleNamespace
    from portal import integrations

    descriptor = {
        "id": "metrics",
        "profileKey": "telemetry",
        "placements": ["configuration"],
    }
    panel = SimpleNamespace(descriptor=descriptor, supports_sandbox=lambda record: True)
    owner = SimpleNamespace(key="telemetry", panels=(panel,))
    monkeypatch.setattr(integrations, "PROFILE_OPTIONS", (owner,))
    monkeypatch.setattr(integrations, "UI_INTEGRATIONS", ())
    record = SimpleNamespace(provider="agentSandbox", profile_snapshot={})
    assert "metrics" not in integrations.sandbox_ui(record)
    record.profile_snapshot = {"definition": {"integrations": {"telemetry": {}}}}
    assert integrations.sandbox_ui(record)["metrics"] is panel
    descriptor["profileKey"] = "someoneElse"
    with pytest.raises(ValueError, match="owning profileKey"):
        integrations.registered_panels()
    descriptor.update(profileKey="telemetry", id="resources")
    with pytest.raises(ValueError, match="built-in"):
        integrations.registered_panels()
    descriptor["id"] = "metrics"
    owner.panels = (panel, panel)
    with pytest.raises(ValueError, match="unique"):
        integrations.registered_panels()
