"""Manage individual port attachments using the saved sandbox profile."""

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from .profile import (
    Port,
    hostname,
    options,
    policy,
    supports_sandbox as supports_sandbox,
)
from .kubernetes_ingress import KubernetesIngress

descriptor = {"id": "exposedPorts", "title": "Exposed ports", "icon": "network"}
requires_native = False


def supports_profile(profile):
    return False


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove"]
    port: Port


def read(backend, native, record):
    store = backend.store
    platform = policy(store)
    allowed = platform.ports(options(record))
    entries = store.metadata.attachments(record.id, "exposedPorts")
    active = {
        key: entry for key, entry in entries.items() if entry["desired"]["enabled"]
    }
    eligible = {key: entry for key, entry in active.items() if int(key) in allowed}
    statuses = (
        KubernetesIngress().statuses(store.settings, record, platform, eligible)
        if eligible
        else {}
    )
    return {
        "available": [
            {
                "port": port,
                "revision": entries.get(str(port), {}).get("revision", "none"),
            }
            for port in allowed
            if str(port) not in active
        ],
        "exposures": [
            {
                "port": int(key),
                "revision": active[key]["revision"],
                **statuses.get(key, {"status": "Disabled by policy", "ready": False}),
                "url": f"https://{hostname(record, platform, key)}/"
                if key in eligible
                else None,
            }
            for key in sorted(active, key=int)
        ],
        "editable": bool(allowed or active),
        "reason": None
        if allowed
        else "The platform and this profile have no enabled ports in common.",
    }


def update(backend, sandbox, update, actor):
    store, record = backend.store, sandbox.record
    try:
        change = Change.model_validate(update.configuration)
    except ValidationError:
        raise HTTPException(
            422, "Choose an application port to add or remove"
        ) from None
    enabled = change.action == "add"
    if enabled:
        if change.port not in policy(store).ports(options(record)):
            raise HTTPException(422, "Port is outside the profile or platform policy")
        if sandbox.state != "Running" or not record.binding or record.operation:
            raise HTTPException(409, "Expose a port after the sandbox is running")
    elif update.native_revision == "none":
        raise HTTPException(409, "Port is already removed")
    store.metadata.save_attachment(
        record.id,
        "exposedPorts",
        change.port,
        update.native_revision,
        {"enabled": enabled},
        update.revision,
    )
    return sandbox
