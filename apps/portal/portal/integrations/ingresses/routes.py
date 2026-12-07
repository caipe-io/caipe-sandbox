"""Reconcile exact-host Kubernetes Ingresses in the portal namespace."""

import asyncio
import logging

from kubernetes import client
from kubernetes.client import ApiException
from urllib3.exceptions import HTTPError

from ...coordination import claim
from ...storage import StorageError
from . import profile

LABEL = "sandbox.caipe.io/preview-id"
INSTANCE = "sandbox.caipe.io/preview-instance"


def desired_route(record, platform, settings, entry):
    name = f"preview-{record.id.hex}-{entry['slot']}"
    host = profile.hostname(record, platform, entry["slot"])
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {
            "name": name,
            "namespace": settings.portal_namespace,
            "labels": {
                LABEL: str(record.id),
                "sandbox.caipe.io/preview-attachment": entry["ownership"],
                INSTANCE: settings.portal_service_account,
            },
        },
        "spec": {
            "ingressClassName": platform.className,
            "tls": [{"hosts": [host], "secretName": platform.tlsSecret}],
            "rules": [
                {
                    "host": host,
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "pathType": "Prefix",
                                "backend": {
                                    "service": {
                                        "name": settings.portal_service_account,
                                        "port": {"number": 8000},
                                    }
                                },
                            }
                        ]
                    },
                }
            ],
        },
    }


def route_statuses(store, record, platform, entries):
    api = client.NetworkingV1Api()
    try:
        # A saved profile permits at most 64 ports.
        found = api.list_namespaced_ingress(
            store.settings.portal_namespace,
            label_selector=f"{LABEL}={record.id}",
            limit=65,
            _request_timeout=5,
        )
        by_name = {item.metadata.name: item for item in found.items}
    except (ApiException, HTTPError):
        return {key: "Ingress status unavailable" for key in entries}
    result = {}
    for key, entry in entries.items():
        expected = desired_route(record, platform, store.settings, entry)
        live = by_name.get(expected["metadata"]["name"])
        result[key] = (
            compare_route(api, entry, live, expected) if live else "Waiting for Ingress"
        )
    return result


def compare_route(api, entry, live, expected):
    labels = live.metadata.labels or {}
    if entry["object_uid"] and entry["object_uid"] != live.metadata.uid:
        return "Ingress identity conflict"
    if any(labels.get(k) != v for k, v in expected["metadata"]["labels"].items()):
        return "Ingress name conflict"
    if api.api_client.sanitize_for_serialization(live.spec) != expected["spec"]:
        return "Updating Ingress"
    return "Ingress configured"


def sync(api, store, sandbox_id, slot):
    with claim(store.metadata, f"ingress/{sandbox_id}/{slot}", required=False) as lease:
        if not lease:
            return
        record = store.metadata.get_sandbox(sandbox_id)
        entry = store.metadata.attachments(sandbox_id, "ingresses", slot).get(str(slot))
        if not record or not entry:
            return
        platform = profile.policy(store)
        want = desired_route(record, platform, store.settings, entry)
        ns, name = want["metadata"]["namespace"], want["metadata"]["name"]
        enabled = (
            not record.deleted_at
            and profile.supports_sandbox(record)
            and entry["desired"]["enabled"]
            and int(slot) in platform.ports(profile.options(record))
        )
        try:
            live = api.read_namespaced_ingress(name, ns, _request_timeout=5)
        except ApiException as exc:
            if exc.status != 404:
                raise
            if entry["object_uid"]:
                lease.check()
                store.metadata.bind_attachment_object(
                    sandbox_id, "ingresses", slot, entry["object_uid"], None
                )
            if enabled:
                lease.check()
                created = api.create_namespaced_ingress(ns, want, _request_timeout=5)
                store.metadata.bind_attachment_object(
                    sandbox_id, "ingresses", slot, None, created.metadata.uid
                )
            elif record.deleted_at or not entry["desired"]["enabled"]:
                store.metadata.defer_attachment_check(
                    sandbox_id, "ingresses", slot, entry["revision"]
                )
            return
        meta = live.metadata
        if not all(
            (meta.labels or {}).get(k) == v
            for k, v in want["metadata"]["labels"].items()
        ):
            logging.getLogger(__name__).warning(
                "preview_ingress_name_conflict sandbox=%s", sandbox_id
            )
            return
        if entry["object_uid"] and entry["object_uid"] != meta.uid:
            return
        if entry["object_uid"] is None:
            lease.check()
            store.metadata.bind_attachment_object(
                sandbox_id, "ingresses", slot, None, meta.uid
            )
        if not enabled:
            lease.check()
            api.delete_namespaced_ingress(
                name,
                ns,
                body={
                    "preconditions": {
                        "uid": meta.uid,
                        "resourceVersion": meta.resource_version,
                    }
                },
                _request_timeout=5,
            )
        elif api.api_client.sanitize_for_serialization(live.spec) != want["spec"]:
            want["metadata"]["resourceVersion"] = meta.resource_version
            want["metadata"]["uid"] = meta.uid
            lease.check()
            api.replace_namespaced_ingress(name, ns, want, _request_timeout=5)


def reconcile(store, stopping):
    api = client.NetworkingV1Api()
    after = None
    while not stopping():
        ids = store.metadata.attachment_ids("ingresses", after=after)
        if not ids:
            return
        for sandbox_id, slot in ids:
            if stopping():
                return
            try:
                sync(api, store, sandbox_id, slot)
            except (ApiException, HTTPError, StorageError):
                logging.getLogger(__name__).warning(
                    "preview_ingress_sync_failed sandbox=%s", sandbox_id
                )
        after = ids[-1]


async def maintain(store, stop):
    while not stop.is_set():
        try:
            work = asyncio.create_task(asyncio.to_thread(reconcile, store, stop.is_set))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                await work
                raise
        except StorageError:
            logging.getLogger(__name__).warning("preview_attachment_store_unavailable")
        await asyncio.sleep(10)
