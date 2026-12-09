"""Manage individual port attachments using the saved sandbox profile."""

from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError

from ...telemetry import event, span
from .sharing import PortSharing, sharing, visible_ports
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
    ingressClass: str | None = None
    sharing: PortSharing | None = None
    port: Port


def read(backend, native, record):
    store = backend.store
    platform = policy(store)
    allowed = platform.ports(options(record))
    entries = store.metadata.exposed_port_entries(record.id)
    active = {
        key: entry for key, entry in entries.items() if entry["desired"]["enabled"]
    }
    routes = {key: platform.selected(entry) for key, entry in active.items()}
    eligible = {
        key: entry
        for key, entry in active.items()
        if routes[key] and int(key) in allowed
    }
    statuses = (
        KubernetesIngress().statuses(store.settings, record, platform, eligible)
        if eligible
        else {}
    )
    unrestricted = isinstance(allowed, range)
    return {
        "any_port": unrestricted,
        "ingress_classes": [
            {
                "name": choice.className,
                "label": choice.label or choice.className,
                "url_template": f"https://{hostname(record, choice, '{port}')}/",
            }
            for choice in platform.routes.values()
        ],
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
                "ingress_class": active[key]["desired"].get(
                    "ingressClass", platform.ingress.className
                ),
                **statuses.get(
                    key,
                    {
                        "status": "Ingress class no longer offered"
                        if platform.enabled and routes[key] is None
                        else "Disabled by policy",
                        "ready": False,
                    },
                ),
                "url": f"https://{hostname(record, routes[key], key)}/"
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
    try:
        change = Change.model_validate(update.configuration)
    except ValidationError:
        raise HTTPException(
            422, "Choose an application port to add or remove"
        ) from None
    with span(
        "exposed_port_change",
        category="audit",
        actor=actor,
        sandbox_owner=sandbox.owner,
        sandbox_id=str(sandbox.record.id),
        port=change.port,
        port_action=change.action,
    ):
        return _apply(backend.store, sandbox, update, actor, change)


def _apply(store, sandbox, update, actor, change):
    record = sandbox.record
    if change.action == "share" and change.sharing is None:
        raise HTTPException(422, "Choose who can open this port")
    if change.action == "remove" and change.sharing is not None:
        raise HTTPException(422, "Sharing cannot be set when removing a port")
    platform = policy(store)
    if change.ingressClass is not None and (
        change.action != "add" or change.ingressClass not in platform.routes
    ):
        raise HTTPException(
            422, "Choose an offered Ingress class when exposing a new port"
        )
    previous = next((p for p in saved_ports(record) if p["port"] == change.port), None)
    desired = {"enabled": change.action != "remove"}
    if change.action == "share":
        if previous is None:
            raise HTTPException(409, "Expose this port before sharing it")
        desired.update(previous, sharing=change.sharing.model_dump())
    if change.action == "add":
        if change.port not in platform.ports(options(record)):
            raise HTTPException(422, "Port is outside the profile or platform policy")
        desired["ingressClass"] = change.ingressClass or platform.ingress.className
        if change.sharing is not None:
            desired["sharing"] = change.sharing.model_dump()
        if previous is not None:
            raise HTTPException(
                409, "Remove this exposure before choosing a new Ingress class"
            )
        if sandbox.state != "Running" or not record.binding or record.operation:
            raise HTTPException(409, "Expose a port after the sandbox is running")
    elif change.action == "remove" and update.native_revision == "none":
        raise HTTPException(409, "Port is already removed")
    store.metadata.save_exposed_port(
        record.id,
        change.port,
        update.native_revision,
        desired,
        update.revision,
    )
    event(
        "exposed_port_update",
        category="audit",
        outcome="accepted",
        actor=actor,
        sandbox_owner=record.owner,
        sandbox_id=str(record.id),
        action=change.action,
        port=change.port,
        previous_ingress_class=previous.get("ingressClass") if previous else None,
        previous_sharing_mode=sharing({"desired": previous}).mode if previous else None,
        ingress_class=desired.get("ingressClass"),
        sharing_mode=sharing({"desired": desired}).mode if desired["enabled"] else None,
    )
    return store.get(str(record.id), record.owner)


def for_viewer(result, owner, viewer):
    if viewer == owner:
        return result
    visible = visible_ports(result["exposures"], owner, viewer)
    return {**result, "exposures": visible, "available": [], "can_edit": False}


def saved_ports(record):
    return record.manifest.get("integrations", {}).get("exposedPorts", {}).get("ports", [])


def badges(store, sandboxes, actor, *, admin=False):
    platform = policy(store)
    if not platform.enabled and not admin:
        return {}
    result = {}
    for sandbox in sandboxes:
        record = sandbox.record
        if not admin and not supports_sandbox(record):
            continue
        allowed = platform.ports(options(record))
        for port in saved_ports(record):
            entry = {"desired": port}
            access = sharing(entry)
            if admin or (
                port["port"] in allowed
                and platform.selected(entry)
                and access.allows(actor, sandbox.owner)
            ):
                result.setdefault(str(record.id), []).append(
                    {"port": port["port"], "mode": access.mode}
                )
    return result
