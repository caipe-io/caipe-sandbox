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
from . import guest_forward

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
    return meta["namespace"], name, pod.metadata.uid, pod.spec.runtime_class_name


def target(backend, sandbox):
    identity = pod_identity(backend, sandbox)
    return PreviewTarget(
        identity[2], lambda port: connect(backend, sandbox, identity, port)
    )


def open_stream(config, namespace, name, subresource, params):
    # The Kubernetes stream helper drops _request_timeout on WebSocket upgrades.
    path = f"/api/v1/namespaces/{quote(namespace, safe='')}/pods/{quote(name, safe='')}/{subresource}"
    url = get_websocket_url(config.host.rstrip("/") + path, params)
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
            raise HTTPException(502, "Kubernetes stream upgrade failed")
        ws.settimeout(None)
        return ws
    except (OSError, WebSocketException):
        ws.shutdown()
        raise HTTPException(502, "Kubernetes stream unavailable") from None
    except BaseException:
        ws.shutdown()
        raise


def connect(backend, sandbox, identity, port):
    namespace, name, _, runtime = identity
    config = backend.catalog.core.api_client.configuration
    handler = backend.catalog.kata.handler(runtime) if runtime else None
    if handler and handler.startswith("kata"):
        ws = open_stream(config, namespace, name, "exec", guest_forward.params(port))
        try:
            if pod_identity(backend, sandbox) != identity:
                raise HTTPException(409, "The workload changed while connecting")
            return guest_forward.bridge(ws)
        except BaseException:
            ws.shutdown()
            raise

    ws = open_stream(config, namespace, name, "portforward", [("ports", str(port))])
    tunnel = PortForward(ws, [port])
    try:
        if pod_identity(backend, sandbox) != identity:
            raise HTTPException(409, "The workload changed while connecting")
        return tunnel.socket(port).dup()
    finally:
        tunnel.close()
