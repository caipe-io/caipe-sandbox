"""Manage individual port attachments using the saved sandbox profile."""

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from .sharing import PortSharing, sharing
from .profile import (
    Port,
    hostname,
    options,
    policy,
    supports_sandbox as supports_sandbox,
)
from .kubernetes_ingress import KubernetesIngress

descriptor = {"id": "exposedPorts", "title": "Expose ports and apps", "icon": "network"}
requires_native = False


def supports_profile(profile):
    return False


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove", "share"]
    sharing: PortSharing | None = None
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
    unrestricted = isinstance(allowed, range)
    return {
        "any_port": unrestricted,
        "available": [
            {
                "port": port,
                "revision": entries.get(str(port), {}).get("revision", "none"),
            }
            for port in (sorted(map(int, entries)) if unrestricted else allowed)
            if str(port) not in active
        ],
        "exposures": [
            {
                "port": int(key),
                "revision": active[key]["revision"],
                "sharing": sharing(active[key]).model_dump(),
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
    if actor != record.owner:
        raise HTTPException(403, "Only the owner can change a port")
    if (change.action == "share") != (change.sharing is not None):
        raise HTTPException(422, "Set sharing only when changing port access")
    desired = {"enabled": change.action != "remove"}
    if change.action == "share":
        entry = store.metadata.attachments(record.id, "exposedPorts", change.port).get(
            str(change.port)
        )
        if not entry or not entry["desired"]["enabled"]:
            raise HTTPException(409, "Expose this port before sharing it")
        desired = {**entry["desired"], "sharing": change.sharing.model_dump()}
    if change.action == "add":
        if change.port not in policy(store).ports(options(record)):
            raise HTTPException(422, "Port is outside the profile or platform policy")
        if sandbox.state != "Running" or not record.binding or record.operation:
            raise HTTPException(409, "Expose a port after the sandbox is running")
    elif change.action == "remove" and update.native_revision == "none":
        raise HTTPException(409, "Port is already removed")
    store.metadata.save_attachment(
        record.id,
        "exposedPorts",
        change.port,
        update.native_revision,
        desired,
        update.revision,
    )
    return sandbox


def for_viewer(result, owner, viewer):
    if viewer == owner:
        return result
    visible = []
    for item in result["exposures"]:
        access = PortSharing.model_validate(item["sharing"])
        if access.allows(viewer, owner):
            visible.append({**item, "sharing": {"mode": access.mode}})
    return {**result, "exposures": visible, "available": [], "can_edit": False}


def badges(store, sandboxes, actor):
    platform = policy(store)
    if not platform.enabled:
        return {}
    eligible = {
        str(s.record.id): (s.owner, platform.ports(options(s.record)))
        for s in sandboxes
        if supports_sandbox(s.record)
    }
    result = {}
    if eligible:
        for entry in store.metadata.attachment_summaries(
            list(eligible), "exposedPorts"
        ):
            key = entry["sandbox_id"]
            owner, allowed = eligible[key]
            port = int(entry["slot"])
            access = sharing(entry)
            if (
                entry["desired"]["enabled"]
                and port in allowed
                and access.allows(actor, owner)
            ):
                result.setdefault(key, []).append({"port": port, "mode": access.mode})
    return {
        key: sorted(items, key=lambda item: item["port"])
        for key, items in result.items()
    }
