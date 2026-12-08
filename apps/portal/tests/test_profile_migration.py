import json
import subprocess
import sys
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from test_openshell import runtime_class, setup_store  # noqa: F401
from test_portal import BASE, HEADERS, OWNER, SETTINGS, Omnigent
from test_profiles import store_for

from portal.app import create_app
from portal.integrations.openshell import policy
from portal.profile_migration import convert_values
from portal.profiles import Profile, Profiles
from portal.storage.schema import sandboxes


@pytest.mark.parametrize("provider", ["agentSandbox", "openShell"])
def test_catalog_conversion_preserves_api_and_creation_intent(provider, monkeypatch):
    if provider == "openShell":
        settings, store, _, native = setup_store()
    else:
        settings = SETTINGS
        store, _ = store_for(settings)

    profile = store.profiles.get()
    request = {
        "request_id": uuid4(),
        "profile_id": profile.id,
        "profile_revision": profile.revision,
    }
    sandbox = store.create(OWNER, **request)
    original = deepcopy(sandbox.record.profile_snapshot)
    catalog = json.loads(settings.profiles)
    definition = next(item for item in catalog if item["id"] == profile.id)
    definition["integrations"] = {provider: definition.pop(provider)}
    settings_after = replace(settings, profiles=json.dumps(catalog))

    with TestClient(create_app(settings, store, Omnigent())) as browser:
        path = BASE + "/profiles"
        before = browser.get(path, headers=HEADERS)
        assert before.status_code == 200
        store.profiles = Profiles(settings_after)
        assert browser.get(path, headers=HEADERS).json() == before.json()

    assert store.create(OWNER, **request).record.id == sandbox.record.id
    before_configuration = store.configuration(sandbox)
    expected_spec = original["definition"][provider]["spec"]
    assert before_configuration["profile_spec"] == expected_spec
    status = store.status_view(store.get(sandbox.name, OWNER))
    assert status["profile"]["revision"] == profile.revision

    # Model two replicas passing the initial lookup before either sees the reservation.
    with monkeypatch.context() as handling_race:
        handling_race.setattr(store, "creation_request", lambda *args: None)
        assert store.create(OWNER, **request).record.id == sandbox.record.id
    assert store.get(sandbox.name, OWNER).record.profile_snapshot == original
    new = store.create(OWNER, profile_id=profile.id, profile_revision=profile.revision)
    assert new.record.profile_snapshot["definition"] == original["definition"]
    assert new.record.profile_snapshot["schemaVersion"] == 1
    if provider == "openShell":
        assert native.create_calls == 2

    # A nested definition in a retained row still serves configuration and policy.
    nested = deepcopy(original)
    nested["definition"]["integrations"] = {provider: nested["definition"].pop(provider)}
    with store.metadata.engine.begin() as connection:
        connection.execute(
            sandboxes.update()
            .where(sandboxes.c.name == sandbox.name)
            .values(profile_snapshot=nested)
        )
    saved = store.get(sandbox.name, OWNER)
    assert store.status_view(saved)["resource_bounds"] == store.profiles.bounds(
        profile
    )
    configuration = store.configuration(saved)
    assert configuration["creation"]["revision"] == nested["revision"]
    assert (
        configuration["creation"]["definition"]["integrations"][provider]
        == nested["definition"]["integrations"][provider]
    )
    assert store.metadata.get_sandbox(saved.record.id).profile_snapshot == nested
    assert configuration["profile_spec"] == before_configuration["profile_spec"]
    if provider == "openShell":
        backend = store.integrations.for_sandbox(saved)
        assert policy.read(backend, saved.reference, saved.record)[
            "profile_policy"
        ] == configuration["profile_spec"]["policy"]


@pytest.mark.parametrize("provider", ["agentSandbox", "openShell"])
def test_pending_create_recovers_after_catalog_conversion(provider, monkeypatch):
    if provider == "openShell":
        settings, store, kube, _ = setup_store()
    else:
        settings = SETTINGS
        store, kube = store_for(settings)
    backend = store.integrations.items[provider]
    profile = store.profiles.get()
    request = {
        "request_id": uuid4(),
        "profile_id": profile.id,
        "profile_revision": profile.revision,
    }
    create = backend.create

    def lose_response(manifest, request_id):
        create(manifest, request_id)
        raise OSError("Lost provider response")

    monkeypatch.setattr(backend, "create", lose_response)
    with pytest.raises(OSError, match="Lost provider response"):
        store.create(OWNER, **request)
    pending = store.metadata.find_creation(OWNER, request["request_id"])
    assert pending.binding is None and pending.operation.kind == "create"

    values, count = convert_values(
        yaml.safe_dump({"profiles": json.loads(settings.profiles)})
    )
    assert count > 0
    catalog = json.dumps(yaml.safe_load(values)["profiles"])
    replica, _ = store_for(replace(settings, profiles=catalog), kube)
    retry_backend = replica.integrations.items[provider]
    if provider == "openShell":
        retry_backend.gateway = backend.gateway
    monkeypatch.setattr(
        retry_backend, "create", Mock(side_effect=AssertionError("Duplicate create"))
    )

    saved = replica.create(OWNER, **request).record
    assert saved.id == pending.id and saved.binding is not None
    assert saved.operation is None
    assert saved.manifest == pending.manifest
    assert saved.profile_snapshot == pending.profile_snapshot


@pytest.mark.parametrize(
    "fields",
    [
        {"integrations": {}},
        {"integrations": ["openShell"]},
        {"integrations": {"openShell": None}},
        {"integrations": {"openShell": {"spec": []}}},
        {"integrations": {"unknown": {"spec": {}}}},
        {"integrations": {"agentSandbox": {"spec": {}}, "openShell": {"spec": {}}}},
        {"agentSandbox": {"spec": {}}, "integrations": {"agentSandbox": {"spec": {}}}},
        {"openShell": {"spec": {}}, "integrations": {"agentSandbox": {"spec": {}}}},
    ],
)
def test_reader_and_converter_reject_ambiguous_or_invalid_provider_fields(fields):
    definition = {"id": "test", "title": "Test", **fields}
    with pytest.raises(ValueError):
        Profile.model_validate(definition)
    with pytest.raises(ValueError, match=r"profiles\[0\]"):
        convert_values(yaml.safe_dump({"profiles": [definition]}))


def test_converter_preserves_helm_values_scalar_styles_and_anchors():
    source = """\
agentSandbox:
  enabled: true
settings:
  openShell: {storageGiB: 20}
profiles:
- id: first
  title: First
  agentSandbox:
    spec: &sandboxSpec {plain: 1e3, quoted: "1e3"}
  terminal: {command: [/bin/sh, -i]}
- id: second
  title: Second
  integrations:
    openShell: {spec: {imageTag: "2026-12-01"}}
- {id: third, title: Third, agentSandbox: {spec: *sandboxSpec}}
"""
    converted, count = convert_values(source)
    assert count == 2
    assert 'plain: 1e3, quoted: "1e3"' in converted
    old, new = yaml.safe_load(source), yaml.safe_load(converted)
    assert old["agentSandbox"] == new["agentSandbox"]
    assert old["settings"] == new["settings"]
    assert new["profiles"][0]["terminal"] == old["profiles"][0]["terminal"]
    assert new["profiles"][1] == old["profiles"][1]
    assert new["profiles"][0]["integrations"]["agentSandbox"]["spec"] is (
        new["profiles"][2]["integrations"]["agentSandbox"]["spec"]
    )
    for before, after in zip(old["profiles"], new["profiles"], strict=True):
        assert (
            Profile.model_validate(before).revision
            == Profile.model_validate(after).revision
        )
    assert convert_values(converted) == (converted, 0)
    assert convert_values("settings: {}  # overlay\n") == ("settings: {}  # overlay\n", 0)


def test_cli_dry_run_and_errors_leave_input_untouched(tmp_path):
    values = tmp_path / "values.yaml"
    source = "profiles: [{id: first, title: First, agentSandbox: {spec: {}}}]\n"
    values.write_text(source)
    command = [sys.executable, "-m", "portal.profile_migration", str(values)]
    preview = subprocess.run([*command, "--dry-run"], capture_output=True, text=True)
    assert preview.returncode == 0, preview.stderr
    assert preview.stdout == "Would convert 1 profile.\n"
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert yaml.safe_load(result.stdout)["profiles"][0]["integrations"] == {
        "agentSandbox": {"spec": {}}
    }
    assert values.read_text() == source
    invalid = (
        "profiles: [{id: first, title: First, integrations: {unavailable: {}}}]\n"
    )
    values.write_text(invalid)
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1
    assert not result.stdout
    assert "profiles[0]" in result.stderr
    assert values.read_text() == invalid


def test_converter_detects_provider_blocks_inherited_through_merges():
    source = """\
defaults: &defaults
  agentSandbox: {spec: {}}
profiles:
- id: test
  title: Test
  <<: *defaults
  agentSandbox: {spec: {option: retained}}
"""
    with pytest.raises(ValueError, match="expand YAML merges"):
        convert_values(source)


def test_converter_preserves_unquoted_dates_helm_uses_as_strings():
    converted, count = convert_values(
        "profiles: [{id: first, title: First, agentSandbox: "
        "{spec: {env: [{name: BUILD_DATE, value: 2026-02-31}]}}}]\n"
    )
    assert count == 1
    assert "integrations:" in converted
    assert "value: 2026-02-31" in converted
