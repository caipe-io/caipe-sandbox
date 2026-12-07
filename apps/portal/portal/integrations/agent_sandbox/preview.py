"""Forward only to a currently bound, running Agent Sandbox Pod."""

import socket
import ssl
import threading
from contextlib import suppress
from urllib.parse import quote

import certifi
from fastapi import HTTPException
from kubernetes.stream.ws_client import (
    PortForward,
    get_websocket_url,
    websocket_proxycare,
)
from websocket import WebSocket, WebSocketException

from ..preview_target import PreviewTarget

OPEN_TIMEOUT = 5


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


def open_tunnel(config, namespace, name, port):
    # The Kubernetes stream helper drops _request_timeout on WebSocket upgrades.
    path = f"/api/v1/namespaces/{quote(namespace, safe='')}/pods/{quote(name, safe='')}/portforward"
    url = get_websocket_url(config.host.rstrip("/") + path, [("ports", str(port))])
    token = config.get_api_key_with_prefix("authorization")
    headers = {"sec-websocket-protocol": "v4.channel.k8s.io"}
    if token:
        headers["authorization"] = token
    tls = {
        "cert_reqs": ssl.CERT_REQUIRED if config.verify_ssl else ssl.CERT_NONE,
        "ca_certs": config.ssl_ca_cert or certifi.where(),
        "certfile": config.cert_file,
        "keyfile": config.key_file,
    }
    if config.assert_hostname is not None:
        tls["check_hostname"] = config.assert_hostname
    if config.tls_server_name:
        tls["server_hostname"] = config.tls_server_name
    ws = WebSocket(sslopt=tls)

    def interrupt_upgrade():
        # A partial response must not extend the socket's per-read timeout indefinitely.
        sock = ws.sock
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    deadline = threading.Timer(OPEN_TIMEOUT, interrupt_upgrade)
    deadline.start()
    try:
        try:
            ws.connect(
                url,
                header=headers,
                timeout=OPEN_TIMEOUT,
                redirect_limit=0,
                **websocket_proxycare({}, config, url, headers),
            )
        finally:
            deadline.cancel()
            deadline.join()
        if ws.status != 101:
            raise HTTPException(502, "Kubernetes port-forward upgrade failed")
        ws.settimeout(None)
        return PortForward(ws, [port])
    except (OSError, WebSocketException):
        ws.shutdown()
        raise HTTPException(502, "Kubernetes port-forward unavailable") from None
    except BaseException:
        ws.shutdown()
        raise


def connect(backend, sandbox, identity, port):
    namespace, name, _ = identity
    tunnel = open_tunnel(
        backend.catalog.core.api_client.configuration, namespace, name, port
    )
    try:
        if pod_identity(backend, sandbox) != identity:
            raise HTTPException(409, "The workload changed while connecting")
        return tunnel.socket(port).dup()
    finally:
        tunnel.close()
