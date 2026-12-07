"""Check Agent Sandbox port forwarding against the disposable kind control plane."""

import http.client
import subprocess
from pathlib import Path
from types import SimpleNamespace

import yaml
from kubernetes import client, config
from portal.integrations.agent_sandbox.preview import target

config.load_kube_config(context="kind-preview-test")
profile = (
    Path(__file__).resolve().parents[3]
    / "apps/portal/examples/exposed-ports.values.yaml"
)
pod = yaml.safe_load(profile.read_text())["profiles"][0]["integrations"][
    "agentSandbox"
]["spec"]["podTemplate"]
container = pod["spec"]["containers"][0]
container.update(
    command=["python", "-m", "http.server", "8080", "--bind", "127.0.0.1"],
    workingDir="/tmp",
    volumeMounts=[],
)
container["readinessProbe"] = {
    "exec": {
        "command": [
            "python",
            "-c",
            "import socket; socket.create_connection(('127.0.0.1', 8080), 2).close()",
        ]
    }
}
namespace, name = "preview-test", "agent-preview"
api = client.CustomObjectsApi()
args = ("agents.x-k8s.io", "v1beta1", namespace, "sandboxes")
api.create_namespaced_custom_object(
    *args,
    {
        "apiVersion": "agents.x-k8s.io/v1beta1",
        "kind": "Sandbox",
        "metadata": {"name": name},
        "spec": {"podTemplate": pod},
    },
)
subprocess.run(
    [
        "kubectl",
        "--context",
        "kind-preview-test",
        "-n",
        namespace,
        "wait",
        "--for=condition=Ready",
        "--timeout=120s",
        f"sandboxes.agents.x-k8s.io/{name}",
    ],
    check=True,
)
record = api.get_namespaced_custom_object(*args, name)
backend = SimpleNamespace(catalog=SimpleNamespace(core=client.CoreV1Api()))
workload = target(
    backend, SimpleNamespace(reference=record, uid=record["metadata"]["uid"])
)
with workload.open_socket(8080) as sock:
    sock.settimeout(8)
    conn = http.client.HTTPConnection("localhost", 8080)
    conn.auto_open = False
    conn.sock = sock
    conn.request("GET", "/")
    response = conn.getresponse()
    assert response.status == 200 and b"Directory listing" in response.read()
