"""Exercise same-PVC resource and image replacements in a disposable local OpenShell cluster."""

import argparse
import base64
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4

import grpc
import yaml
from fastapi import HTTPException
from google.protobuf.json_format import ParseDict
from kubernetes import client, config
from kubernetes.utils.quantity import parse_quantity
from openshell._proto import (
    datamodel_pb2 as dm,
)
from openshell._proto import (
    openshell_pb2 as pb,
)
from openshell._proto import (
    openshell_pb2_grpc as rpc,
)
from portal.integrations.openshell.service import main_process_result
from portal.integrations.openshell.volumes import (
    verify_inactive_consumers,
    workspace_driver_config,
)
from portal.integrations.openshell.workspace_handoff import HANDOFF, WorkspaceHandoff

CONTEXT = "kind-caipe-resize-proof"
NAMESPACE = "resize-proof"
WORKSPACE = "default"
SELECTOR = dm.WorkspaceSelector(workspace=WORKSPACE)
PROFILE = (
    Path(__file__).resolve().parents[3]
    / "apps/portal/examples/exposed-ports.values.yaml"
)
HOME = "/sandbox/home"


def until(description, check, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(1)
    raise TimeoutError(description)


def agent_image(pods, owner_uid=None):
    # The gateway can report READY before Kubernetes publishes container status.
    if not pods:
        return None
    if len(pods) != 1:
        raise RuntimeError("Expected exactly one pod mounting the workspace")
    pod = pods[0]
    if owner_uid and not any(r.uid == owner_uid for r in pod.metadata.owner_references or []):
        raise RuntimeError("Unexpected owner of the resumed workspace pod")
    for status in pod.status.container_statuses or []:
        if status.name == "agent" and status.ready and status.image_id:
            return pod, status.image_id
    return None


def exec_python(stub, name, program, *args):
    events = stub.ExecSandbox(
        pb.ExecSandboxRequest(
            workspace_scope=SELECTOR,
            sandbox=name,
            command=["python3", "-c", program, *args],
            no_login_shell=True,
        ),
        timeout=30,
    )
    output = bytearray()
    diagnostic = bytearray()
    exit_code = None
    for event in events:
        kind = event.WhichOneof("payload")
        if kind == "stdout":
            if len(output) + len(event.stdout.data) > 4096:
                raise RuntimeError("Unexpected workspace probe output size")
            output.extend(event.stdout.data)
        if kind == "stderr":
            diagnostic.extend(event.stderr.data[: 4096 - len(diagnostic)])
        if kind == "exit":
            exit_code = event.exit.exit_code
    if exit_code != 0:
        detail = diagnostic.decode(errors="replace").strip()
        raise RuntimeError(f"Workspace check failed (exit {exit_code}): {detail}")
    return output.decode()


def proof(stub, core, custom):
    name = "resize-" + uuid4().hex[:8]
    claim = "portal-workspace-" + name
    image = yaml.safe_load(PROFILE.read_text())["profiles"][0]["integrations"][
        "agentSandbox"
    ]["spec"]["podTemplate"]["spec"]["containers"][0]["image"]
    pvc = core.create_namespaced_persistent_volume_claim(
        NAMESPACE,
        {
            "metadata": {
                "name": claim,
                "labels": {
                    "openshell.ai/sandbox-attachable": "true",
                    "openshell.ai/sandbox-attachable-workspace": WORKSPACE,
                },
            },
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "resources": {"requests": {"storage": "1Gi"}},
            },
        },
    )
    pvc_uid = pvc.metadata.uid
    boots = HOME + "/startup-count"
    startup = [
        "python3",
        "-c",
        "import os,sys; open(sys.argv[1],'ab').write(b'x'); os.execlp('sleep','sleep','infinity')",
        boots,
    ]

    def pods_using_claim():
        return [
            p
            for p in core.list_namespaced_pod(NAMESPACE).items
            if any(
                v.persistent_volume_claim
                and v.persistent_volume_claim.claim_name == claim
                for v in p.spec.volumes or []
            )
        ]

    def bind_initial(owner):
        live = core.read_namespaced_persistent_volume_claim(claim, NAMESPACE)
        if live.metadata.uid != pvc_uid or live.metadata.owner_references:
            raise RuntimeError("Unexpected initial workspace PVC ownership")
        core.patch_namespaced_persistent_volume_claim(
            claim,
            NAMESPACE,
            {
                "metadata": {
                    "uid": pvc_uid,
                    "resourceVersion": live.metadata.resource_version,
                    "ownerReferences": [owner],
                }
            },
        )

    def start(cpu, memory, handoff=None, *, command=None):
        resources = {
            "requests": {"cpu": cpu, "memory": memory},
            "limits": {"cpu": cpu, "memory": memory},
        }
        spec = ParseDict(
            {
                "template": {
                    "image": image,
                    "resources": resources,
                    "driver_config": workspace_driver_config(claim, HOME),
                },
                "policy": {
                    "version": 1,
                    "landlock": {"compatibility": "hard_requirement"},
                    "filesystem": {
                        "read_only": [
                            "/bin",
                            "/usr",
                            "/lib",
                            "/lib64",
                            "/etc",
                            "/proc",
                        ],
                        "read_write": [HOME, "/tmp", "/dev/null"],
                    },
                },
                "environment": {"HOME": HOME},
                "command": command or startup,
            },
            pb.SandboxSpec(),
        )
        allocation = stub.CreateSandbox(
            pb.CreateSandboxRequest(
                workspace_scope=SELECTOR, name=name, request_id=str(uuid4()), spec=spec
            ),
            timeout=90,
        ).sandbox
        query = pb.GetSandboxRequest(workspace_scope=SELECTOR, name=name)

        def ready():
            sandbox = stub.GetSandbox(query, timeout=10).sandbox
            if sandbox.metadata.id != allocation.metadata.id:
                raise RuntimeError("Gateway allocation changed")
            if sandbox.status.phase == pb.SANDBOX_PHASE_ERROR:
                raise RuntimeError("OpenShell provisioning failed")
            return sandbox.status.phase == pb.SANDBOX_PHASE_READY

        until("sandbox readiness", ready)
        pod, image_id = until(
            "agent image ID", lambda: agent_image(pods_using_claim())
        )
        agent = next(c for c in pod.spec.containers if c.name == "agent")
        print(f"Agent image requested {agent.image}, observed {image_id}", flush=True)
        for kind, requested in resources.items():
            actual = getattr(agent.resources, kind)
            if any(
                parse_quantity(actual[k]) != parse_quantity(v)
                for k, v in requested.items()
            ):
                raise RuntimeError(f"Pod {kind} differs from requested resources")
        sandbox_ref = next(
            r for r in pod.metadata.owner_references if r.kind == "Sandbox"
        )
        cr = custom.get_namespaced_custom_object(
            "agents.x-k8s.io", "v1beta1", NAMESPACE, "sandboxes", sandbox_ref.name
        )
        if (
            cr["metadata"]["uid"] != sandbox_ref.uid
            or cr["metadata"]["labels"]["openshell.ai/sandbox-id"]
            != allocation.metadata.id
        ):
            raise RuntimeError("Pod is owned by a different native sandbox")
        owner = {
            "apiVersion": cr["apiVersion"],
            "kind": cr["kind"],
            "name": sandbox_ref.name,
            "uid": sandbox_ref.uid,
        }
        if handoff and command is None:
            handoff.transfer(core, custom, replacement_uid=owner["uid"])
        elif handoff is None:
            bind_initial(owner)
        print(
            f"Verified new native allocation at {cpu} CPU, {memory} memory", flush=True
        )
        return owner

    query = pb.GetSandboxRequest(workspace_scope=SELECTOR, name=name)

    def restart():
        stub.StartSandbox(
            pb.StartSandboxRequest(workspace_scope=SELECTOR, name=name), timeout=90
        )
        until(
            "explicit restart",
            lambda: stub.GetSandbox(query, timeout=10).sandbox.status.phase
            == pb.SANDBOX_PHASE_READY,
        )

    def stop():
        stopped = stub.StopSandbox(
            pb.StopSandboxRequest(workspace_scope=SELECTOR, name=name), timeout=90
        )
        query = pb.GetSandboxRequest(workspace_scope=SELECTOR, name=name)
        until(
            "OpenShell STOPPED",
            lambda: (
                stub.GetSandbox(query, timeout=10).sandbox.status.phase
                == pb.SANDBOX_PHASE_STOPPED
            ),
        )
        until("source pod to release workspace", lambda: not pods_using_claim())
        return stopped

    def stop_and_retain(owner):
        stopped = stop()
        handoff = WorkspaceHandoff(
            NAMESPACE, claim, pvc_uid, owner["name"], owner["uid"], uuid4()
        )
        handoff.transfer(core, custom)
        deleted = stub.DeleteSandbox(
            pb.DeleteSandboxRequest(workspace_scope=SELECTOR, name=name), timeout=90
        )
        if deleted.sandbox_id != stopped.sandbox.metadata.id:
            raise RuntimeError("Unexpected deleted sandbox identity")

        def absent():
            try:
                stub.GetSandbox(query, timeout=10)
            except grpc.RpcError as error:
                if error.code() == grpc.StatusCode.NOT_FOUND:
                    return True
                raise
            return False

        until("gateway allocation removal", absent)

        def native_absent():
            try:
                custom.get_namespaced_custom_object(
                    "agents.x-k8s.io", "v1beta1", NAMESPACE, "sandboxes", owner["name"]
                )
            except client.ApiException as error:
                if error.status == 404:
                    return True
                raise
            return False

        until("native allocation removal", native_absent)
        live = core.read_namespaced_persistent_volume_claim(claim, NAMESPACE)
        if (
            live.metadata.uid != pvc_uid
            or live.metadata.deletion_timestamp
            or live.spec.volume_name != volume
        ):
            raise RuntimeError("Workspace did not survive native deletion")
        print("Verified stopped handoff and original PVC retention", flush=True)

        return handoff

    source = start("250m", "256Mi")
    volume = core.read_namespaced_persistent_volume_claim(claim, NAMESPACE).spec.volume_name
    assert volume
    token = uuid4().hex
    marker = HOME + "/resize-marker"
    exec_python(
        stub,
        name,
        "import os,sys; p=sys.argv[1]; open(p,'x').write(sys.argv[2]); os.chmod(p,0o640)",
        marker,
        token,
    )
    probe = "import hashlib,json,os,sys; p=sys.argv[1]; s=os.stat(p); print(json.dumps([hashlib.sha256(open(p,'rb').read()).hexdigest(),s.st_mode&0o777,s.st_uid,s.st_gid]))"
    expected = json.loads(exec_python(stub, name, probe, marker))
    assert expected[:2] == [hashlib.sha256(token.encode()).hexdigest(), 0o640]
    count = "import os,sys; print(os.stat(sys.argv[1]).st_size)"
    assert int(exec_python(stub, name, count, boots)) == 1
    for generation, (cpu, memory) in enumerate(
        (("500m", "384Mi"), ("250m", "256Mi")), start=2
    ):
        handoff = stop_and_retain(source)
        source = start(cpu, memory, handoff)
        assert source["name"] == handoff.sandbox_name
        assert json.loads(exec_python(stub, name, probe, marker)) == expected
        assert int(exec_python(stub, name, count, boots)) == generation
        print("Verified one startup per allocation, HOME checksum, mode and owner", flush=True)

    # OpenShell boots the new allocation even when the desired final mode is stopped.
    handoff = stop_and_retain(source)
    image = "python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7"
    source = start("250m", "256Mi", handoff, command=startup)
    assert int(exec_python(stub, name, count, boots)) == 4
    stop()
    handoff.transfer(core, custom, replacement_uid=source["uid"])
    live = core.read_namespaced_persistent_volume_claim(claim, NAMESPACE)
    assert live.metadata.uid == pvc_uid and live.spec.volume_name == volume
    assert [r.uid for r in live.metadata.owner_references] == [source["uid"]]
    restart()
    _, image_id = until(
        "resumed agent image ID", lambda: agent_image(pods_using_claim(), source["uid"])
    )
    print(f"Resumed agent image {image_id}", flush=True)
    assert image_id.rsplit("@", 1)[-1] == image.split("@")[1]
    assert exec_python(stub, name, "import sys; print(sys.version_info.minor)").strip() == "13"
    assert int(exec_python(stub, name, count, boots)) == 5
    assert json.loads(exec_python(stub, name, probe, marker)) == expected
    print("Verified stopped image replacement, explicit resume and original data", flush=True)

    # This generation exits on a marker; an explicit later Start runs it again.
    handoff = stop_and_retain(source)
    trigger = HOME + "/finish-command"
    command = [
        "python3",
        "-c",
        "import os,sys,time; p=sys.argv[1]\nwhile not os.path.exists(p): time.sleep(0.1)\nos.unlink(p)",
        trigger,
    ]
    owner = start("500m", "384Mi", handoff, command=command)
    query = pb.GetSandboxRequest(workspace_scope=SELECTOR, name=name)
    exec_python(
        stub, name, "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", trigger
    )
    until(
        "completed main process",
        lambda: main_process_result(stub.GetSandbox(query, timeout=10).sandbox.status),
    )
    stopped = stub.StopSandbox(
        pb.StopSandboxRequest(workspace_scope=SELECTOR, name=name), timeout=90
    )
    assert stopped.sandbox.status.phase == pb.SANDBOX_PHASE_COMPLETED
    cr = custom.get_namespaced_custom_object(
        "agents.x-k8s.io", "v1beta1", NAMESPACE, "sandboxes", owner["name"]
    )
    assert cr["metadata"]["uid"] == owner["uid"]

    pods = pods_using_claim()
    with client.ApiClient() as api:
        consumers = [api.sanitize_for_serialization(p) for p in pods]
    try:
        verify_inactive_consumers(cr, consumers)
    except HTTPException as error:
        # The gateway may retain a running Pod after the main process exits.
        assert error.status_code == 409 and len(pods) == 1
        pod = pods[0]
        assert pod.status.phase == "Running" and pod.metadata.name in error.detail
        assert any(ref.uid == owner["uid"] for ref in pod.metadata.owner_references)
        pvc = core.read_namespaced_persistent_volume_claim(claim, NAMESPACE)
        assert pvc.metadata.uid == pvc_uid and not pvc.metadata.owner_references
        assert pvc.metadata.annotations[HANDOFF] == handoff.marker
        print("Verified blocked handoff and original retained workspace", flush=True)
        restart()
        assert json.loads(exec_python(stub, name, probe, marker)) == expected
        stub.StopSandbox(
            pb.StopSandboxRequest(workspace_scope=SELECTOR, name=name), timeout=90
        )
        until(
            "operator stop",
            lambda: stub.GetSandbox(query, timeout=10).sandbox.status.phase
            == pb.SANDBOX_PHASE_STOPPED,
        )
        until("operator stop to release workspace", lambda: not pods_using_claim())
    handoff.transfer(core, custom, replacement_uid=owner["uid"])
    restart()
    assert json.loads(exec_python(stub, name, probe, marker)) == expected
    print("Verified recovery, explicit Start and original HOME data", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--preview-ci",
        action="store_true",
        help="Use the disposable preview CI cluster",
    )
    ci = parser.parse_args().preview_ci
    if ci:
        CONTEXT, NAMESPACE = "kind-preview-test", "preview-test"
    config.load_kube_config(context=CONTEXT)
    core = client.CoreV1Api()
    secret = core.read_namespaced_secret("openshell-client-tls", NAMESPACE).data
    credentials = grpc.ssl_channel_credentials(
        *(base64.b64decode(secret[k]) for k in ("ca.crt", "tls.key", "tls.crt"))
    )
    with grpc.secure_channel(
        "localhost:18451" if ci else "localhost:19451", credentials
    ) as channel:
        grpc.channel_ready_future(channel).result(timeout=15)
        proof(rpc.OpenShellStub(channel), core, client.CustomObjectsApi())
