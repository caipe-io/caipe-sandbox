---
title: Deployment checks
description: Prepare an installation, verify access and isolation, and diagnose operational failures.
---

Use the [operator quickstart](getting-started.md) for a first installation and
[Install and upgrade](packaging.md) for packaging and release changes. This page
covers the decisions and checks needed before engineers use the service.

Configure identity using [Authentication & SSO](authentication.md); its provider guides cover
Keycloak and Okta, with separate setup for external MCP agents.

## Platform prerequisites

Both current backends need an Agent Sandbox controller and CRDs. OpenShell
profiles also need the compatible gateway, its client credentials and native
runtime/network prerequisites. Enable the relevant optional subcharts or reuse
existing installations; the portal does not discover and install missing services.

The [requirements table](getting-started.md#requirements-and-optional-components)
separates chart components from operator-provided storage, nodes, identity and
network enforcement. Ordinary containers are useful for development; select and
verify Kata when the deployment requires a separate guest kernel.

## Keep deployment configuration separate

| Scope    | Configuration                                                                         |
| -------- | ------------------------------------------------------------------------------------- |
| Portal   | Origin/base path, OIDC, roles, metadata database and replica settings.                |
| Profile  | Workload image, native runtime configuration, startup, helpers and resource choices.  |
| Platform | Nodes, RuntimeClasses, storage, CNI, namespace policy, admission and secret delivery. |
| Tool     | Its server URL, native login flow and persistent credential path.                     |

For a dedicated hostname, set `settings.basePath: ""`, the correct HTTPS
`settings.origin`, and the exact `/auth/callback` redirect at the identity
provider. A subpath deployment includes that base path in its callback. Configure
the ingress for WebSocket upgrades and connection timeouts suitable for terminals.

Use deployment-owned Secrets for authentication and database/gateway credentials.
Keep a unique namespace prefix and independent database for each installation.
Replicas of one installation share the database and session-signing Secret.

## Acceptance before opening access

| Check                 | Expected result                                                                                                                                                  |
| --------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Sign-in               | An allowed engineer can enter; an identity outside the configured admission policy cannot. Admin access is limited to the intended emails.                       |
| Creation              | A disposable sandbox reaches native readiness using the intended image, runtime, namespace and resource limits.                                                  |
| Terminal and tools    | A shell works through the real ingress. Tool sign-in and helper status work independently of portal sign-in.                                                     |
| Persistence           | A file in a persistent mount survives suspend/resume. A file outside those mounts has no such guarantee.                                                         |
| Ownership and sharing | A second identity cannot use an unshared sandbox. Namespace sharing grants the intended access without transferring VM lifecycle ownership.                      |
| Enforcement           | Disallowed network destinations, direct egress bypasses and prohibited workload settings fail at the expected layer. Badges alone do not prove this.             |
| Limits                | A creator at the configured sandbox count/resource limit cannot exceed it, including through concurrent requests.                                                |
| Recovery              | A controlled portal replacement warns connected users and reconnects ordinary shells without replaying commands. A backup restores into an isolated test target. |
| Cleanup               | Deleting the disposable sandbox retires its native resources and follows the intended volume/namespace retention policy.                                         |

Run these checks separately for each offered backend/runtime combination. Record
the chart/image versions and results; a successful Helm rollout is only part of
acceptance. See [Security](security.md), [Capacity and scaling](scaling.md) and
[Database and persistence](metadata.md) for the relevant boundaries.

## Health and troubleshooting

For the quickstart release `sandbox` in `sandbox-system`:

```sh
kubectl -n sandbox-system get deployments,pods,pvc,ingress
kubectl -n sandbox-system rollout status deployment/sandbox --timeout=10m
kubectl -n sandbox-system logs deployment/sandbox -c metadata-schema --tail=100
kubectl -n sandbox-system logs deployment/sandbox -c portal --tail=100
```

Replace the release and namespace names for your installation. `/healthz` checks
that the portal responds. `/readyz` also rejects draining replicas and checks the
metadata schema and controls. Neither endpoint proves a native gateway, controller,
tool login or workload is healthy.

| Symptom                               | First checks                                                                                                                                                                       |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Schema init fails                     | Inspect `metadata-schema` logs, Secret access and the expected schema. A required schema change needs a reviewed Recreate upgrade; do not clear tables to bypass the check.        |
| Creation remains pending              | Inspect the card's error details, native Sandbox/Pod events, image pulls, runtime/node compatibility and storage binding. For OpenShell, also inspect gateway and supervisor logs. |
| A timeout leaves an unfinished action | Refresh native status and inspect the saved operation before retrying. A timeout is not proof that creation or deletion failed. Use the supported Retry/recovery path.             |
| Terminal or helper fails              | Copy the diagnostic ID; check ingress WebSockets, portal logs, access/session validity and the selected backend's exec path.                                                       |
| Configuration drift appears           | Review View/Edit configuration and the native resource identity. Only supported fields/backends can be synced; do not blindly adopt a replaced object.                             |

## Logs and tracing

The portal emits JSON logs to container output. Ship them through the platform's
existing collector and retain audit events according to your organization's policy.
Use `request_id` for one HTTP/terminal connection and `operation_id` for a saved
lifecycle action; `sandbox_id`, namespace, provider and actor connect related
events where available. A retry may have a new request ID for the same operation.

Tracing is optional: set `observability.tracing.endpoint` to your OTLP/HTTP
collector base endpoint and choose `sampleRatio`. Trace/span IDs join logs when
tracing is active. Configure native Agent Sandbox/OpenShell trace export separately
through their chart values; a portal endpoint does not enable every integration.

The included Agent Sandbox controller defaults to INFO/JSON logging with Sandbox
events enabled. The OpenShell gateway defaults to INFO. Collect controller,
gateway and supervisor output as well as portal logs. Keep command transcripts,
tokens and credential files out of routine audit collection; control-plane events
are not a recording of every action inside a shell.

### Resize an OpenShell sandbox with a recoverable workspace

A platform administrator can enable stopped CPU and memory replacement for
portal-managed PVCs. Install a CSI driver and its snapshot controller, then
choose a `VolumeSnapshotClass` for that driver with `deletionPolicy: Retain`.
Verify restoration on the deployment's storage class before enabling it for users.

```yaml
settings:
  openShell:
    storageMode: persistentVolumeClaim
    resizeSnapshotClass: workspace-retain
```

With the default empty snapshot class, OpenShell sizing remains a creation-time
choice. The portal service account gets namespaced snapshot create/get access
and read access to the named class. The snapshot controller owns the backup.
Retained backups consume storage after a resize or sandbox deletion. Assign a
platform retention period and owner for cleanup.

1. Stop the sandbox, then open **View/Edit configuration → Edit Resources**.
   Review the new size and the persistent HOME path. OpenShell can briefly run
   the startup command while provisioning the replacement. Data outside the
   workspace mount can be lost. Preview and shell access are blocked during resize.
2. The portal verifies that the original disk is bound and unmounted. Before
   deleting the source, it waits for the CSI snapshot to become ready and saves
   its UID and bound content name in the pending database operation. It removes
   the old VM's ownership of the original PVC and reads back the result.
3. The replacement reuses the same PVC. The portal stops the new VM and verifies
   its identity, HOME mount, requested resources and saved configuration before
   committing its new native binding. The portal sandbox ID, port URLs and sharing
   grants remain attached to the same logical sandbox. Start it when ready.
4. The configuration reconciler resumes pending work at its regular interval.
   When reconciliation is disabled, use **Retry operation**. An ownership
   conflict or failed snapshot requires investigation before retrying.
   An extra persistent disk, native provider or service attachment, or custom
   native settings may require operator-assisted migration.

#### Recover a workspace manually

Use **Sandbox configuration** to get the portal UUID and namespace. Look up
the recovery snapshot by that UUID and match its operation label and disk UID
with the saved operation or the `resize_backup_confirmed` audit event.

```shell
kubectl -n "$namespace" get volumesnapshot -l "sandbox.caipe.io/sandbox-id=$sandbox_id" \
  -o custom-columns='SNAPSHOT:.metadata.name,READY:.status.readyToUse,CONTENT:.status.boundVolumeSnapshotContentName'
```

Leave the original claim and snapshot in place. For recovery, create a **new**
PVC in the same namespace with a compatible storage class and capacity at least
the snapshot restore size. Use this data source in its spec:

```yaml
dataSource:
  apiGroup: snapshot.storage.k8s.io
  kind: VolumeSnapshot
  name: <verified-snapshot-name>
```

Mount the restored claim read-only in a recovery pod and check expected file
contents, ownership and permissions with the sandbox owner. Keep writes paused
until the operator and owner confirm which copy to use. The snapshot represents
the stopped workspace at resize time. Later writes belong to the live claim.
If the namespace was deleted, the storage administrator can use the retained
`VolumeSnapshotContent` and the CSI driver's documented recovery procedure.

#### Inspect the stopped source

An operator can inspect an existing PVC-backed sandbox from the portal container
using the deployment's normal configuration and credentials:

```shell
python -m portal.integrations.openshell.resize_preflight <sandbox-uuid>
```

The check reads the saved binding, gateway phase, native Sandbox, PVC and pod
mounts. It prints the observed identities and HOME path as JSON, or exits with
an error if the source cannot be verified. Use the immutable ID from **Sandbox
configuration**. This command only inspects the source. It neither resizes the
VM nor establishes a storage snapshot or exclusive lock. A replacement must
revalidate these observations under its operation lease before modifying storage.

#### Verify the provider replacement in a disposable cluster

The provider integration workflow creates a synthetic workspace on kind and
uses the pinned OpenShell gateway to request 250m CPU and 256 MiB, then 500m
and 384 MiB, then the original size. It checks the pod's requests and limits,
the persistent claim UID, and a file's SHA-256 digest, ownership and mode in
HOME. The gateway workload needs a Linux kernel with Landlock ABI v3 or newer.

To run the same check, follow the cluster and chart setup in
[the provider integration workflow](https://github.com/caipe-io/caipe-sandbox/blob/main/.github/workflows/openshell-preview.yml)
on a disposable Linux host. With its `preview-test` gateway forwarded to
localhost port 18451, run from `apps/portal`:

```shell
uv sync --locked --no-install-project --no-build
PYTHONPATH=. uv run --locked --no-sync python ../../scripts/integrations/openshell/check-resize.py --preview-ci
```

The check creates test workloads and a PVC in the fixture namespace. Delete
the disposable kind cluster when finished.

For a separate restore rehearsal, use a disposable kind cluster named
`caipe-workspace-restore` with the CSI hostpath test driver, its
`csi-hostpath-sc` storage class and a running v1 snapshot controller.
From `apps/portal`, run:

```shell
PYTHONPATH=. uv run --locked --no-sync python ../../scripts/integrations/openshell/check-workspace-restore.py
```

The check writes a synthetic file, snapshots it through the replacement code,
changes the original file, and restores the snapshot into a different PVC.
It verifies the digest, mode, owner and group. Remove the disposable kind cluster
to clean up the fixture and its retained snapshot.
