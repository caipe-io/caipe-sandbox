"""Forward only to a currently bound, running Agent Sandbox Pod."""

from kubernetes import client
from kubernetes.stream import portforward
from fastapi import HTTPException

from ..preview_target import PreviewTarget


def pod_identity(backend, sandbox):
    native = sandbox.reference
    meta = native["metadata"]
    name = native.get("status", {}).get("podName") or meta["name"]
    pod = backend.catalog.core.read_namespaced_pod(
        name, meta["namespace"], _request_timeout=5
    )
    if (
        pod.status.phase != "Running"
        or pod.metadata.deletion_timestamp
        or pod.spec.host_network
        or not any(
            ref.uid == sandbox.uid and ref.kind == "Sandbox" and ref.controller
            for ref in pod.metadata.owner_references or []
        )
    ):
        raise HTTPException(409, "The workload is unavailable")
    return meta["namespace"], name, pod.metadata.uid


def target(backend, sandbox):
    identity = pod_identity(backend, sandbox)
    return PreviewTarget(
        identity[2], lambda port: connect(backend, sandbox, identity, port)
    )


def connect(backend, sandbox, identity, port):
    namespace, name, _ = identity
    with client.ApiClient() as api:
        tunnel = portforward(
            client.CoreV1Api(api).connect_get_namespaced_pod_portforward,
            name,
            namespace,
            ports=str(port),
            _request_timeout=5,
        )
    try:
        if pod_identity(backend, sandbox) != identity:
            raise HTTPException(409, "The workload changed while connecting")
        return tunnel.socket(port).dup()
    finally:
        tunnel.close()
