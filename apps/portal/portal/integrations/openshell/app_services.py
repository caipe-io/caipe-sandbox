"""Prepare internal service declarations. Only discovery can confirm installation."""

import base64
import re
import time
from uuid import uuid4

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from openshell._proto import openshell_pb2 as pb

from ...storage import Conflict
from .client import scope
from .preview import admitted_workload


def workload(backend, record):
    cr = backend.bound_resource(record.binding)
    pod, native = admitted_workload(backend, cr)
    return {
        "workspace": native.metadata.workspace,
        "sandbox": native.metadata.name,
        "native_id": native.metadata.id,
        "pod_uid": pod,
        "instance": native.status.configuration_admission.instance_id,
        "disk": jsonable_encoder(backend.restart_workspace(cr)),
    }


def reserve(record, entry, identity, domain):
    request = uuid4()
    # OpenShell limits routable names to 19 characters. Never use a public alias.
    name = "c" + base64.b32encode(request.bytes).decode().lower()[:18]
    return {
        "name": name,
        "request": str(request),
        "provider": record.provider_instance,
        "revision": entry["revision"],
        "port": int(entry["slot"]),
        "domain": domain,
        "workload": identity,
        "state": "pending",
    }


def address(receipt):
    target = receipt["workload"]
    return dict(
        workspace_scope=scope(target["workspace"]),
        sandbox=target["sandbox"],
        name=receipt["name"],
    )


def lookup(client, receipt):
    try:
        response = client.call("GetService", pb.GetServiceRequest(**address(receipt)), timeout=5)
    except HTTPException as exc:
        if exc.status_code == 404:
            return None
        raise
    endpoint = response.endpoint
    target = receipt["workload"]
    if (
        endpoint.sandbox_id != target["native_id"]
        or endpoint.metadata.workspace != target["workspace"]
        or endpoint.sandbox != target["sandbox"]
        or endpoint.name != receipt["name"]
        or endpoint.target_port != receipt["port"]
        or not endpoint.metadata.id
        or endpoint.metadata.resource_version <= 0
        or endpoint.metadata.HasField("deletion_time")
        or endpoint.metadata.id != receipt.get("service_id", endpoint.metadata.id)
        or endpoint.metadata.resource_version != receipt.get(
            "declaration_revision", endpoint.metadata.resource_version
        )
    ):
        raise Conflict("OpenShell service identity changed")
    return response


def declaration(receipt, response):
    endpoint = response.endpoint
    match = re.fullmatch(
        r"https://([a-z2-7]{16}\." + re.escape(receipt["domain"]) + r")/",
        response.application_url,
    )
    if (
        not match or response.gateway_url or not endpoint.domain
        or endpoint.authorization_mode != pb.SERVICE_AUTHORIZATION_MODE_STRIP
        or endpoint.backend_http_version != pb.SERVICE_BACKEND_HTTP_VERSION_HTTP1
        or match[1] != receipt.get("hostname", match[1])
    ):
        raise Conflict("Unexpected OpenShell service routing configuration")
    return {
        **receipt,
        "state": "declared",
        "hostname": match[1],
        "service_id": endpoint.metadata.id,
        "declaration_revision": endpoint.metadata.resource_version,
    }


def retire(client, receipt, save, check):
    if receipt["state"] != "retiring":
        receipt = {**receipt, "state": "retiring"}
        save(receipt)
    if lookup(client, receipt) is None:
        # A timed-out create may still commit. Keep its name through the RPC grace period.
        if time.time() < receipt.get("settle_until", 0):
            return
    else:
        check()
        client.call(
            "DeleteService",
            pb.DeleteServiceRequest(**address(receipt), allow_missing=True),
            timeout=5,
        )
        if lookup(client, receipt) is not None:
            return
    save(None)


def reconcile(backend, record, entry, domain, save, check):
    receipt = entry["app_service"]
    if receipt and receipt["provider"] != backend.provider_instance:
        raise Conflict("OpenShell installation changed")
    if receipt and (
        not domain or receipt["state"] == "retiring"
        or receipt["revision"] != entry["revision"]
        or receipt["domain"] != domain
    ):
        return retire(backend.client, receipt, save, check)
    if not domain:
        return

    identity = workload(backend, record)
    if receipt and receipt["workload"]["disk"] != identity["disk"]:
        raise Conflict("OpenShell workspace identity changed")
    if receipt and receipt["workload"] != identity:
        return retire(backend.client, receipt, save, check)
    if not receipt:
        receipt = reserve(record, entry, identity, domain)
        # ExposeService is an upsert. Never write over an existing declaration.
        if lookup(backend.client, receipt) is not None:
            raise Conflict("OpenShell service name already in use")
        response = None
    else:
        response = lookup(backend.client, receipt)

    if response is None:
        if "service_id" in receipt:
            # Never recreate a disappeared service under its old name.
            save(None)
            return
        receipt = {**receipt, "settle_until": time.time() + 60}
        save(receipt)
        check()
        created = backend.client.call(
            "ExposeService",
            pb.ExposeServiceRequest(
                **address(receipt), target_port=receipt["port"], domain=True,
                request_id=receipt["request"], authorization_mode=pb.SERVICE_AUTHORIZATION_MODE_STRIP,
            ),
            timeout=5,
        )
        # Pin the mutation result before reading live state. Replay may return a
        # historical service that was replaced under the same name.
        receipt = {
            **receipt,
            "service_id": created.endpoint.metadata.id,
            "declaration_revision": created.endpoint.metadata.resource_version,
        }
        save(receipt)
        response = lookup(backend.client, receipt)
        if response is None:
            raise Conflict("OpenShell declaration not yet visible")

    receipt = {key: value for key, value in receipt.items() if key != "settle_until"}
    try:
        current = declaration(receipt, response)
    except Conflict:
        # A matching declaration with an unsafe routing configuration must not linger.
        retire(backend.client, receipt, save, check)
        raise
    if current != receipt:
        if workload(backend, record) != identity:
            raise Conflict("OpenShell workload changed while preparing service")
        save(current)
