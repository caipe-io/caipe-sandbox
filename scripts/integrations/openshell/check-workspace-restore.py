"""Verify an independent file restore using the disposable CSI hostpath test cluster."""

import hashlib
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import yaml
from kubernetes import client, config
from portal.integrations.openshell.replacement import backup

config.load_kube_config(context="kind-caipe-workspace-restore")
core, custom = client.CoreV1Api(), client.CustomObjectsApi()
ns = "restore-" + uuid4().hex[:8]
core.create_namespace({"metadata": {"name": ns}})
sc = "csi-hostpath-sc"
snapshot_class = "retain-" + uuid4().hex[:8]
custom.create_cluster_custom_object(
    "snapshot.storage.k8s.io",
    "v1",
    "volumesnapshotclasses",
    {
        "apiVersion": "snapshot.storage.k8s.io/v1",
        "kind": "VolumeSnapshotClass",
        "metadata": {"name": snapshot_class},
        "driver": "hostpath.csi.k8s.io",
        "deletionPolicy": "Retain",
    },
)
image = yaml.safe_load(
    (
        Path(__file__).resolve().parents[3]
        / "apps/portal/examples/exposed-ports.values.yaml"
    ).read_text()
)["profiles"][0]["integrations"]["agentSandbox"]["spec"]["podTemplate"]["spec"][
    "containers"
][0]["image"]


def disk(name, extra=None):
    return core.create_namespaced_persistent_volume_claim(
        ns,
        {
            "metadata": {"name": name},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": sc,
                "resources": {"requests": {"storage": "1Gi"}},
                **(extra or {}),
            },
        },
    ).metadata.uid


def pod(name, claim, command):
    core.create_namespaced_pod(
        ns,
        {
            "metadata": {"name": name},
            "spec": {
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "app",
                        "image": image,
                        "command": ["python", "-c", command],
                        "volumeMounts": [
                            {"name": "home", "mountPath": "/sandbox/home"}
                        ],
                    }
                ],
                "volumes": [
                    {"name": "home", "persistentVolumeClaim": {"claimName": claim}}
                ],
            },
        },
    )
    subprocess.run(
        [
            "kubectl",
            "--context",
            "kind-caipe-workspace-restore",
            "-n",
            ns,
            "wait",
            "--for=jsonpath={.status.phase}=Succeeded",
            "pod/" + name,
            "--timeout=150s",
        ],
        check=True,
    )
    return subprocess.check_output(
        [
            "kubectl",
            "--context",
            "kind-caipe-workspace-restore",
            "-n",
            ns,
            "logs",
            name,
        ],
        text=True,
    ).strip()


def remove(name):
    core.delete_namespaced_pod(name, ns)
    subprocess.run(
        [
            "kubectl",
            "--context",
            "kind-caipe-workspace-restore",
            "-n",
            ns,
            "wait",
            "--for=delete",
            "pod/" + name,
            "--timeout=30s",
        ],
        check=True,
    )


source = disk("workspace")
payload = uuid4().hex
base = "import os,stat,hashlib,json; from pathlib import Path; p=Path('/sandbox/home/marker'); "
probe = "s=p.stat(); print(json.dumps([hashlib.sha256(p.read_bytes()).hexdigest(),stat.S_IMODE(s.st_mode),s.st_uid,s.st_gid]))"
expected = pod(
    "write",
    "workspace",
    base
    + f"p.write_text('{payload}'); os.chown(p,1234,5678); p.chmod(0o640); "
    + probe,
)
assert json.loads(expected) == [
    hashlib.sha256(payload.encode()).hexdigest(),
    0o640,
    1234,
    5678,
]
remove("write")
record = SimpleNamespace(
    id=uuid4(),
    scope=ns,
    operation=SimpleNamespace(
        request_id=uuid4(),
        parameters={
            "source": {"workspace_claim": "workspace", "workspace_uid": source},
            "snapshot_class": snapshot_class,
        },
    ),
)
backend = SimpleNamespace(catalog=SimpleNamespace(custom=custom))
receipt = None
for _ in range(90):
    receipt = backup(backend, record, create=True)
    if receipt:
        break
    time.sleep(1)
assert receipt
record.operation.parameters["backup"] = receipt
assert backup(backend, record, create=False) == receipt
assert (
    pod(
        "mutate",
        "workspace",
        base + "p.write_text('different after backup'); print('changed')",
    )
    == "changed"
)
remove("mutate")
restored = disk(
    "restored",
    {
        "dataSource": {
            "apiGroup": "snapshot.storage.k8s.io",
            "kind": "VolumeSnapshot",
            "name": receipt["name"],
        }
    },
)
assert source != restored and pod("verify", "restored", base + probe) == expected
print(
    "Verified independent CSI restore to a fresh PVC after source data changed. SHA-256, mode, numeric UID and GID match.",
    flush=True,
)
