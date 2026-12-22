"""Verify binary HTTP forwarding through a disposable OpenShell gateway and supervisor."""

import argparse
import base64
import http.client
import time
from pathlib import Path

import grpc
import yaml
from google.protobuf.json_format import ParseDict
from kubernetes import client, config
from openshell._proto import (
    datamodel_pb2 as dm,
    openshell_pb2 as pb,
    openshell_pb2_grpc as rpc,
)

from portal.integrations.openshell.preview import forward

NAMESPACE = "preview-test"
WORKSPACE = "default"
NAME = "preview-ports"
PROFILE = (
    Path(__file__).resolve().parents[3] / "apps/portal/examples/exposed-ports.values.yaml"
)


def create_sandbox(stub, selector):
    image = yaml.safe_load(PROFILE.read_text())["profiles"][0]["integrations"][
        "agentSandbox"
    ]["spec"]["podTemplate"]["spec"]["containers"][0]["image"]
    command = "python -m http.server 3000 --bind 127.0.0.1 --directory /usr & exec python -m http.server 8080 --bind 127.0.0.1 --directory /tmp"
    spec = ParseDict(
        {"template": {"image": image}, "command": ["/bin/sh", "-c", command]},
        pb.SandboxSpec(),
    )
    stub.CreateSandbox(
        pb.CreateSandboxRequest(workspace_scope=selector, name=NAME, spec=spec),
        timeout=30,
    )


def check_gateway(stub, *, existing):
    selector = dm.WorkspaceSelector(workspace=WORKSPACE)
    if not existing:
        create_sandbox(stub, selector)
    query = pb.GetSandboxRequest(workspace_scope=selector, name=NAME)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        status = stub.GetSandbox(query, timeout=10).sandbox.status
        if status.phase == pb.SANDBOX_PHASE_READY:
            break
        if status.phase in {pb.SANDBOX_PHASE_ERROR, pb.SANDBOX_PHASE_COMPLETED}:
            raise RuntimeError(
                f"OpenShell workload entered {pb.SandboxPhase.Name(status.phase)}"
            )
        time.sleep(2)
    else:
        raise TimeoutError("OpenShell workload did not become ready")

    for port in (3000, 8080):
        status, body = wait_for_http(stub, port)
        assert status == 200 and b"Directory listing" in body
        assert (b'href="bin/"' in body) == (port == 3000)
        print(f"Verified the distinct application on port {port}", flush=True)


def wait_for_http(stub, port):
    # The supervisor can become ready before the application starts listening.
    deadline = time.monotonic() + 30
    while True:
        try:
            with forward(stub, WORKSPACE, NAME, port) as sock:
                sock.settimeout(8)
                conn = http.client.HTTPConnection("localhost", port)
                conn.auto_open = False
                conn.sock = sock
                conn.request("GET", "/")
                with conn.getresponse() as response:
                    return response.status, response.read()
        except (ConnectionError, TimeoutError) as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Application on port {port} did not serve HTTP") from exc
            time.sleep(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--existing", action="store_true", help="Reuse the pre-upgrade sandbox")
    args = parser.parse_args()
    config.load_kube_config(context="kind-preview-test")
    secret = (
        client.CoreV1Api()
        .read_namespaced_secret("openshell-client-tls", NAMESPACE)
        .data
    )
    credentials = grpc.ssl_channel_credentials(
        *(base64.b64decode(secret[k]) for k in ("ca.crt", "tls.key", "tls.crt"))
    )
    with grpc.secure_channel("localhost:18451", credentials) as channel:
        grpc.channel_ready_future(channel).result(timeout=15)
        check_gateway(rpc.OpenShellStub(channel), existing=args.existing)
