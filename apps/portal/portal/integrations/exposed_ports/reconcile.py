"""Reconcile saved port attachments, including cleanup after VM deletion."""

import asyncio
import logging

from fastapi import HTTPException

from ...coordination import claim
from ...storage import StorageError
from . import kubernetes_ingress, profile

RETRYABLE_ERRORS = (StorageError, *kubernetes_ingress.API_ERRORS)


def sync(routing, store, sandbox_id, slot):
    with claim(
        store.metadata, f"exposedPorts/{sandbox_id}/{slot}", required=False
    ) as lease:
        if not lease:
            return
        record = store.metadata.get_sandbox(sandbox_id)
        entry = store.metadata.exposed_port_entries(sandbox_id, slot).get(str(slot))
        if not record or not entry or not entry["reconcile_ingress"]:
            return
        platform = profile.policy(store)
        enabled = (
            entry["desired"].get("route") != "shared"
            and not record.deleted_at
            and profile.supports_sandbox(record)
            and platform.selected(entry) is not None
            and entry["desired"]["enabled"]
            and int(slot) in platform.ports(profile.options(record))
        )

        def bind_uid(previous, current):
            store.metadata.bind_attachment_object(
                sandbox_id, "exposedPorts", slot, previous, current
            )

        absent = routing.reconcile(
            store.settings,
            record,
            platform,
            entry,
            enabled=enabled,
            check_lease=lease.check,
            bind_uid=bind_uid,
            activate_hostname=lambda: store.metadata.activate_ingress_hostname(record.id, entry, record.revision),
        )
        if absent and not enabled:
            store.metadata.defer_attachment_check(
                sandbox_id,
                "exposedPorts",
                slot,
                entry["revision"],
                by_policy=entry["desired"]["enabled"]
                and entry["desired"].get("route") != "shared"
                and not record.deleted_at,
            )


def reconcile(store, stopping):
    routing = kubernetes_ingress.KubernetesIngress()
    platform = profile.policy(store)
    allowed_ports = (platform.allowedPorts or None) if platform.enabled else []
    after = None
    while not stopping():
        ids = store.metadata.exposed_port_ids(allowed_ports, after=after)
        if not ids:
            return
        for sandbox_id, slot in ids:
            if stopping():
                return
            try:
                sync(routing, store, sandbox_id, slot)
            except RETRYABLE_ERRORS:
                logging.getLogger(__name__).warning(
                    "exposed_port_sync_failed sandbox=%s port=%s", sandbox_id, slot
                )
        after = ids[-1]


def service_allowed(store, record):
    try:
        sandbox = store.check_access(store.get(str(record.id), record.owner))
    except HTTPException as error:
        if error.status_code == 403:
            return False
        raise
    if sandbox.state != "Running" or sandbox.record.revision != record.revision:
        raise HTTPException(409, "OpenShell workload is not ready")
    return True


def sync_service(store, platform, sandbox_id, slot):
    from ..openshell import app_services

    db = store.metadata
    slot = str(slot)
    with claim(db, f"app-service/{sandbox_id}/{slot}", required=False) as owner:
        if not owner:
            return
        record = db.get_sandbox(sandbox_id)
        entry = db.exposed_port_entries(sandbox_id, slot, include_service=True).get(slot)
        if not record or record.provider != "openShell" or not entry:
            return
        receipt = entry["app_service"]
        route = platform.selected(entry)
        enabled = (
            platform.openShellServiceDomain
            and entry["desired"]["enabled"]
            and not record.deleted_at and record.binding
            and record.requested_mode == "running"
            and (not record.operation or record.restart_queued)
            and route and profile.hostname(record, route, slot, entry)
            and int(slot) in platform.ports(profile.options(record))
        )
        if not (enabled or receipt):
            return

        def save(value):
            db.save_app_service(record, entry, owner.lease, value)
            entry["app_service"] = value

        try:
            if enabled:
                enabled = service_allowed(store, record)
            app_services.reconcile(
                store._backend(record), record, entry,
                platform.openShellServiceDomain if enabled else "", save, owner.check,
            )
        except (HTTPException, *RETRYABLE_ERRORS):
            if receipt and receipt["state"] == "declared" and entry["app_service"] is receipt:
                save({**receipt, "state": "unverified"})
            raise


def reconcile_services(store, stopping):
    platform = profile.policy(store)
    after = None
    while not stopping():
        ids = store.metadata.app_service_slots(
            "openShell", bool(platform.openShellServiceDomain), after=after
        )
        if not ids:
            return
        for sandbox_id, slot in ids:
            if stopping():
                return
            try:
                sync_service(store, platform, sandbox_id, slot)
            except (HTTPException, *RETRYABLE_ERRORS):
                logging.getLogger(__name__).warning(
                    "app_service_sync_failed sandbox=%s port=%s", sandbox_id, slot
                )
        after = ids[-1]


async def maintain(store, stop, worker=reconcile):
    while not stop.is_set():
        try:
            work = asyncio.create_task(asyncio.to_thread(worker, store, stop.is_set))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                await work
                raise
        except StorageError:
            logging.getLogger(__name__).warning("preview_attachment_store_unavailable")
        await asyncio.sleep(10)
