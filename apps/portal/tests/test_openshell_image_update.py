"""Profile comparison may describe a replacement but cannot perform one."""

import json
from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi import HTTPException
from portal.app import ProfileChange
from portal.profiles import Profiles
from test_openshell import runtime_class as runtime_class, setup_store
from test_openshell_volumes import storage_store
from test_portal import OWNER


TARGET = "example.invalid/host@sha256:" + "a" * 64


def catalog(store, image, *, extra=False):
    profiles = json.loads(store.settings.profiles)
    spec = profiles[0]["openShell"]["spec"]
    spec["template"]["image"] = image
    if extra:
        spec["command"] = ["different-command"]
    store.profiles = Profiles(replace(store.settings, profiles=json.dumps(profiles)))


@pytest.mark.parametrize(
    "case", ["pinned", "tag", "old-tag", "mixed", "gateway", "bad-digest"]
)
def test_image_diff_never_authorizes_sync(case):
    _, store, kube, native = setup_store() if case == "gateway" else storage_store()
    if case == "old-tag":
        catalog(store, "example.invalid/host:old")
    vm = store.create(OWNER)
    stopped = store.mode(vm.name, OWNER, "Suspended")
    before = deepcopy((stopped.record, kube.pvcs))
    target = {"tag": "example.invalid/host:next", "bad-digest": TARGET[:-1]}.get(
        case, TARGET
    )
    catalog(store, target, extra=case == "mixed")
    changes = store.configuration(stopped)["profile_changes"]
    assert changes["updated"] and changes["blocked"]
    if case in ("pinned", "mixed"):
        assert changes["requires_replacement"]
        assert changes["image_update"] == {
            "source": stopped.record.provider_manifest["spec"]["template"]["image"],
            "target": TARGET,
        }
        assert "it will restart" in changes["blocked"]
    else:
        assert "image_update" not in changes
        if case in {"tag", "old-tag", "bad-digest"}:
            assert "digest" in changes["blocked"]
        elif case == "gateway":
            assert "portal-managed" in changes["blocked"]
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
    assert (store.metadata.get_sandbox(vm.record.id), kube.pvcs) == before
    assert native.create_calls == 1
