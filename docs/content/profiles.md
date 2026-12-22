---
title: Profiles
---

A profile is an operator-managed starting configuration for a sandbox: its
image, startup command, environment, persistent mounts, terminal and optional
helper scripts. Engineers select a profile when creating a micro VM.

**Profile defaults + permitted user choices + platform controls = effective sandbox configuration.**

The portal validates those inputs, saves the selected profile and resolved
configuration in its metadata database, and asks the selected backend to create
the workload. Browse [profile fields](profile-fields.mdx),
[Helm chart values](helm-values.mdx), [environment variables](environment-variables.mdx)
and [saved state and IDs](saved-state.mdx) for the full reference, or follow the
[worked example](configuration-example.mdx) to see how resource choices map to
native fields.

See [How to add an integration](contribute-integration.md) for the code behind
providers, panels and badges.

## Manage the catalog

Define `profiles` and `defaultProfile` in the chart's values. Profiles are managed
through deployment configuration or GitOps; the portal lets engineers select
them and lets administrators inspect their definitions. It does not provide a
live profile editor.

Each profile needs a unique `id`, a `title`, and **exactly one** provider under
`integrations`. The available providers are `agentSandbox` and `openShell`.
`defaultProfile` must reference an entry in the catalog. The chart and portal
reject unknown profile fields and provider keys.

| Profile field                    | What it configures                                                            | Who reads it                                                   |
| -------------------------------- | ----------------------------------------------------------------------------- | -------------------------------------------------------------- |
| `id`, `title`, `description`     | Catalog identity and labels displayed in the portal.                          | Portal API and UI.                                             |
| `integrations.agentSandbox.spec` | Native Agent Sandbox spec, including image, command, mounts and Pod settings. | Portal renderer, then Agent Sandbox controller and Kubernetes. |
| `integrations.openShell.spec`    | Native OpenShell `SandboxSpec`, including image, command and starting policy. | OpenShell integration, gateway and sandbox runtime.            |
| `terminal.command`               | Command to execute when opening a terminal.                                   | Portal terminal connection.                                    |
| `helpers`                        | Buttons with a title, icon, shell script and optional status probe.           | Portal helper execution and status checks.                     |
| `admin.resources`                | Default, minimum and maximum CPU, memory and storage choices.                 | Portal forms **and API validation**.                           |
| `admin.custom_editable_fields` | Allowlisted JSON Pointer paths and their JSON Schema constraints. | Create and edit forms, API validation and the profile sync planner. |
| `admin.exposedPorts` | Enables or narrows port exposure within deployment limits. | Port API, MCP tools and route reconciliation. |

Gateway addresses, gateway credentials, namespace rules, storage class and
approved runtime classes belong to **deployment values**, not individual
profiles. For example, namespace configuration is the chart's top-level
`namespace` section; it is not a supported profile key. See
[packaging](packaging.md) for the installation settings.

### Convert an existing values file

The chart and portal also accept legacy profiles with `agentSandbox` or
`openShell` beside `id` and `title`. A catalog can mix layouts across profiles.
Each profile declares its provider once. Move the entire provider block,
including its `spec`, underneath `integrations` at the profile level. For an
OpenShell profile, the corresponding key is `integrations.openShell`.
The same converter moves `ui.resources` to `admin.resources` and
`integrations.exposedPorts` to `admin.exposedPorts`. Declare each setting
once. An equivalent layout change preserves the applied revision.

```yaml
profiles:
  - id: engineering
    title: Engineering terminal
    integrations:
      agentSandbox:
        spec:
          podTemplate:
            spec:
              containers:
                - name: host
                  image: python:3.12-slim@sha256:cb33f7f771ecec2ef1225cf39b159591a040391bd73e4c01f00fdfc4c47611d2
                  command: ["sleep", "infinity"]
                  volumeMounts:
                    - name: home
                      mountPath: /home/sandbox
    terminal:
      command: ["/bin/sh", "-i"]
```

From `apps/portal` in the repository checkout, pass your values file to the
converter. Save its output to a separate file, review the diff, and render
the chart with your usual deployment overlays before updating the deployment.

```sh
uv run --locked python -m portal.profile_migration --dry-run /path/to/values.yaml
uv run --locked python -m portal.profile_migration /path/to/values.yaml > /path/to/values.converted.yaml
diff -u /path/to/values.yaml /path/to/values.converted.yaml
```

The converter is idempotent and relocates legacy provider blocks, renames `ui` to `admin`, and moves preview port limits to `admin.exposedPorts`. It writes converted YAML to stdout. A conversion can reformat YAML
and remove comments, so review any operator notes in the diff. Define the
`profiles` list explicitly and expand YAML merge keys that supply its provider
blocks before conversion.

Deploy a chart and portal that support both layouts before updating the catalog
to use `integrations`. Keep the old values file handy when rolling back to a
chart or portal that only understands legacy profile inputs. Profile revisions,
saved snapshots and VM configuration survive the conversion. The portal
continues to write legacy-shaped snapshots and show the same profile details
during the transition. No database migration or VM recreation is required.

## What engineers can change

| Setting                            | Portal behavior                                                                                                                                                                                                          |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Display name and profile           | Chosen during creation; the default profile is preselected.                                                                                                                                                              |
| CPU and memory requests and limits | Chosen within profile and platform bounds. Direct Agent Sandbox supports later changes only when fully suspended and its Pod has stopped. OpenShell supports stopped replacement for eligible PVC-backed sandboxes with a portal-managed workspace.            |
| Persistent storage size            | Chosen at creation for direct Agent Sandbox and OpenShell's `persistentVolumeClaim` storage mode. OpenShell's default `gateway` mode uses the fixed `settings.openShell.storageGiB`, matching the gateway configuration. |
| Namespace                          | The platform decides whether engineers can reuse an accessible namespace. Namespace sharing applies to every sandbox in that namespace.                                                                                  |
| OpenShell policy                   | Creation controls allow supported filesystem/process settings. The owner or an administrator can edit supported network policy through **Network & security**; those saved edits override the starting profile policy.   |
| Kubernetes NetworkPolicy           | Read-only for engineers in **Network & security**; editing is restricted to platform administrators.                                                                                                                     |

The UI only offers capabilities supported by that backend. Selecting a profile
does not grant arbitrary image, runtime, mount or security overrides through
the API.

### Outbound TLS passthrough in OpenShell

For a client that needs end-to-end TLS negotiation, such as a gRPC client, open
**Network & security → Internet & network connectivity**, expand the rule and
choose a TCP destination with a DNS hostname or wildcard. Select **TLS passthrough**,
review the changes and apply the policy. The setting is off by default. It affects
every matching hostname on every listed port. Prefer an exact hostname when
only one service needs passthrough.

OpenShell relays the TLS connection without inspecting requests or injecting
credentials. Check which binaries the rule allows. The portal leaves credential
permissions unchanged. The equivalent endpoint in the JSON editor is

```json
{
  "host": "rpc.dev.example.com",
  "port": 443,
  "protocol": "tcp",
  "tls": "NETWORK_TLS_MODE_SKIP"
}
```

An exact name cannot override a wildcard with a different TLS mode on the same
port. For example, `**.example.com` covers `rpc.dev.example.com`, while
`*.example.com` covers one label only. Narrow the overlapping rule or use the
same TLS mode for the whole wildcard.

To pass through HTTPS for every matching subdomain while keeping port 80
unchanged, replace the combined destination in **Edit JSON** with two entries
in the same rule's `endpoints` list.

```json
[
  {"host": "**.example.com", "port": 80, "protocol": "tcp"},
  {"host": "**.example.com", "port": 443, "protocol": "tcp", "tls": "NETWORK_TLS_MODE_SKIP"}
]
```

Check attached provider rules if OpenShell still reports an overlap.
The editor keeps a rejected draft open for correction. If the gateway
times out, use **Check application** to verify the result before resubmitting.

## Resource defaults and bounds

`admin.resources` uses Kubernetes quantities: for example `500m` CPU, `1Gi` memory
and `20Gi` storage. When supplied, it must contain all three sections:
`default`, `minimum` and `maximum`. Each section contains `requests`, `limits`
and `storage`; requests and limits each contain `cpu` and `memory`.

The default must fit the profile bounds, and the bounds must fit the deployment's
`resourcePolicy` envelope. The portal checks these when loading the catalog and
validates engineers' choices again on the API. If `admin.resources` is omitted,
supported native resource values and platform defaults supply the starting size;
platform validation still applies.

For direct Agent Sandbox, the current renderer requires one workload container
named `host` and one persistent claim named `home`. Initialization containers are
supported within the selected allocation; additional workload containers and
sidecar-style init containers are not supported. When using `admin.resources`, do
not also put CPU/memory defaults or claim storage sizing in `integrations.agentSandbox.spec`:
the renderer rejects that duplication and writes the selected values itself.

OpenShell maps CPU and memory to `integrations.openShell.spec.template.resources`. Disk
choices depend on the deployment's storage mode. For existing VMs, see the [stopped resize procedure](./deployment.md#resize-a-stopped-openshell-sandbox).

### OpenShell disk choices

To let engineers choose disk size at creation, configure:

```yaml
settings:
  storageClass: your-storage-class
  openShell:
    storageMode: persistentVolumeClaim
openShell:
  server:
    drivers:
      kubernetes:
        allowDriverConfig: true
        resourceAdmission:
          enabled: true
```

For an external gateway, configure the equivalent native settings there. Set
`admin.resources.default.storage`, `minimum.storage` and `maximum.storage` on each
profile, for example **20Gi**, **5Gi** and **100Gi**. CPU and memory sections
remain required. Platform resource bounds and quotas also apply; changing only
the form does not grant extra capacity.

The portal creates a `ReadWriteOnce` filesystem PVC in the sandbox's namespace,
then uses OpenShell's native `driver_config.kubernetes` attachment to mount it at
the profile's `integrations.openShell.spec.environment.HOME`. OpenShell reserves `/sandbox`
itself, so set `HOME` to a normalized child such as `/sandbox/home`. Configure
the terminal to start there, for example `["bash", "-lc", "cd \"$HOME\"; exec bash -i"]`.
The portal generates this attachment; arbitrary profile-supplied
`driver_config` remains rejected. The PVC is bound to the native Sandbox UID so
it survives suspend/resume and is garbage-collected when that Sandbox is deleted.
Uncertain creations retain their disk until recovery verifies the runtime outcome.

An explicit workspace mount replaces OpenShell's automatic workspace and its
image-copy initialization. The image's startup must initialize an empty writable
home directory; use `sandbox-start --seed-dir /path/in/image` when supplying initial
startup files. Do not depend on image files hidden underneath the mount.

The default `gateway` mode preserves the existing fixed-size behavior. Keep its
profile storage default equal to `settings.openShell.storageGiB` and the gateway's
workspace size. Changing mode or profile defaults affects new creations only:
existing sandboxes keep their disk attachment and size. Neither mode currently
offers disk expansion through the portal.

To see the requested disk size, open **View/Edit configuration → More details**
and read **Storage (GiB)**.

## What actually enforces the configuration?

| Layer                            | Responsibility                                                                                                                                 | Boundary                                                                                                                             |
| -------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Portal API                       | Validates the catalog, access, allowed choices and supported native fields.                                                                    | Controls requests made through the portal; a UI restriction alone is not enforcement.                                                |
| Kubernetes and platform controls | Apply resource limits, service accounts, Pod security, admission and installed network controls. An approved RuntimeClass selects the runtime. | These settings live outside the guest. Kata supplies a VM isolation boundary only when installed and selected.                       |
| OpenShell, when selected         | Applies its supported filesystem, process and network policy.                                                                                  | Policy enforcement comes from the OpenShell runtime, not from the presence of a profile key. Kubernetes network controls also apply. |
| Programs inside the sandbox      | Run startup commands, terminal commands, services and helpers.                                                                                 | Users and agents can change files they have permission to write. A startup script is setup, not an immutable security policy.        |

For direct Agent Sandbox, the renderer also enforces a non-root security baseline,
disables automatic service-account token mounting and rejects unsupported host
access. Cluster admission and network enforcement must still be installed and
configured by the operator. A profile does not make ordinary Pods into micro VMs.

## Saved configuration and changes

Existing sandboxes retain their profile snapshot and saved effective configuration.
Editing or removing a catalog entry does not silently change their image,
startup commands or permissions. New allocations use the current catalog.

Choose **Update available** on the card or **Actions → View/Edit configuration →
Sandbox update available**. Both open the same review. Read the summary, expand
**View compact diff** for the profile-managed changes and choose **Update now**.
After scheduling, **Update Scheduled** and the orange time below the badges
both open the review to reschedule or cancel. In the last hour before a restart,
an orange countdown appears above any blue admin message. Select the admin
message to read it in full.

Cancel or close the review to leave the sandbox unchanged. When the rendered
workload stays identical, **Update now** and **Schedule** can apply the new
profile while the sandbox runs. Terminals and apps keep running. A suspended
sandbox stays suspended. Editing individual profile options still requires
suspension. For [OpenShell updates](#apply-an-openshell-update), the review
shows the impact of all changes together.

| If the latest profile changes… | What the owner sees and keeps |
| --- | --- |
| OpenShell network access rules alone | Apply while running with no interruption. A suspended sandbox with a managed workspace can finish suspended. |
| OpenShell startup command, environment, file access or base image | Review the changes together. A running sandbox restarts once and keeps its workspace. |
| A helper title | Both comparison modes show the text change. Update now adopts the new helper title. |
| The default CPU limit from 2 cores to 1 | A sandbox using 2 cores keeps 2. CPU, memory and disk allocations are omitted from both comparison modes. |
| A terminal command declared editable under `admin.custom_editable_fields` | The current command is omitted from the diff and retained, even if the owner originally accepted the default. If it differs from the new default, **Edit other options** shows it as overridden. |
| A new maximum of 1 core for a sandbox using 2 | Sync is blocked. The applied revision and the 2-core allocation stay in place. |

![Reviewing a sandbox update with the compact diff open](../../.github/screenshots/update-review-light.png)

**Refresh status** reads current state. **Reapply saved configuration** repairs
supported provider drift using the already-saved intent. For field-specific
behavior, select a field in the [profile explorer](profile-fields.mdx).

### Schedule an update

Choose **Schedule** in the update review, select a day and local time, and
check the UTC offset, impact and latest start. Approve the update and choose
**Confirm schedule**. Closing the dialog leaves the existing schedule unchanged.
Use the orange schedule on the card or in configuration to reschedule or cancel
before work starts. If the update will restart a running sandbox, the card
and open portal terminals show a reminder during the last hour. Save work
before that restart. An update that keeps the sandbox running has no restart countdown.

![Choose a day and local time and review the latest start](../../.github/screenshots/scheduled-update-light.png)

The controller checks for due work on its reconciliation interval. A missed
window, changed target, changed power mode or changed workspace requires another review. The
deadline limits when work may start. An active update can finish afterward.
The owner can also [schedule through MCP](mcp.md#sandbox-updates).

Operators configure two independent limits in Helm. Both default to 48 hours.

```yaml
settings:
  scheduledUpdates:
    maxHoursInAdvance: 48  # From submission to the chosen start
    maxDelayHours: 48      # From the chosen start to the latest permitted start
```

With those defaults, a request on Monday at noon can select Wednesday at
noon. The controller must start before Friday at noon. Increasing the delay
never extends an existing approval. Setting `settings.reconcileIntervalSeconds`
to zero disables scheduling and processing of due work.

## Images, helpers and credentials

Put reusable tools and the normal startup process in the workload image. A helper
defines a button and a command; it does not install the named tool or sign the
engineer in automatically. Status needs an explicit probe. Profiles can reference
image-provided startup tools and supported init containers; initialization should
tolerate retries.

Keep credentials out of profile text and helper scripts: profiles and saved
configuration are readable. Use tool-native login flows or platform-managed
Secret references. Mount persistent storage at the paths where tools actually
write their files and login state; setting a working directory alone does not
make that path persistent.

## Owner-editable profile fields

Use `admin.resources` for resource defaults and bounds. Port policy lives under
`admin.exposedPorts`. To offer simple owner inputs, put JSON Schema fragments
under `admin.custom_editable_fields`, keyed by JSON Pointer into the profile.
The default comes from the field's value. For example:

```yaml
terminal:
  command: ["/bin/sh", "-i"]
admin:
  custom_editable_fields:
    /terminal/command:
      title: Terminal command
      type: array
      items: {type: string}
      minItems: 1
```

The form supports strings, integers, numbers, booleans, scalar enums and lists of
strings. The server validates the values. **Use profile value** removes a saved
override. Changing a terminal command takes effect on the next terminal session.
OpenShell workload environment entries and supported Agent Sandbox application
container fields are creation-only.

**View/Edit configuration** shows the applied profile and the latest revision.
The **Edit configuration** dropdown includes **Edit Resources**, **Edit Network & Security**, and available integration panels. When the applied profile declares custom fields, the creation form groups them under **Other options** at the bottom. Expand that section to override a default, or select **Edit other options** on an existing sandbox.
CPU, memory, disk, and editable options retain their current values, including options
that inherited an earlier default. If a retained option differs from its new default,
it appears as an override in the editor. Incompatible bounds, a newly locked field
with a conflicting value, or a change the provider cannot apply safely blocks adoption. **Reapply saved configuration** repairs provider drift separately.

### Update OpenShell network access

If only network rules change, choose **Update now** or **Schedule** to keep a
running sandbox online. Existing apps and terminals stay open, although requests
to destinations that lose access may fail. **Update & Restart** explicitly
requests a restart after OpenShell activates the policy.

A suspended sandbox with a managed workspace can apply the change through the
replacement process below and finish suspended. With gateway-managed storage,
resume the sandbox first so OpenShell can apply the rules live.

![Reviewing a network update without restarting](../../.github/screenshots/network-update.png)

The portal compares the applied profile, the new profile and the saved policy.
For example, adding a new destination keeps your edits to unrelated hosts.
If you and the profile changed the same host differently, review the rule in
**Network & Security**. The portal also checks for conflicts between wildcard
rules and TLS passthrough. It records the new profile only after OpenShell
confirms the policy is active.

### Apply an OpenShell update

The review covers one profile revision. A new startup command, environment,
filesystem or Landlock policy, or base image can require a restart. For example,
publish a new startup command and a network destination together. With the
same image or a new one, the controller applies the reviewed settings in one
replacement using the original workspace. It never applies the network portion
separately before replacing the workload.

![Startup and network changes with the same image](../../.github/screenshots/startup-change.png)

Replacement requires a portal-managed workspace, automatic reconciliation
and images pinned by SHA-256 digest. Rebuilding an unchanged tag leaves the
profile revision unchanged. Finish upgrading portal replicas before publishing
the profile. Finish active updates before downgrading. A change of sandbox
user, a workspace move or loss of write access requires administrator review
before the sandbox can be updated safely.

The owner submits `POST /api/sandboxes/{portal_id}/update` with the reviewed
`uid`, `revision`, `profile_revision`, `requires_replacement` and `confirm: true`.
The controller checks the plan again. The optional `profile_changes.image_update`
describes an image difference for display. It does not determine the update method.
The card reports progress during a replacement.

1. Recheck access, the reviewed profile and workspace ownership. On a running
   sandbox request an orderly stop of managed services. This is best effort.
   Terminals disconnect and exposed applications may need a manual restart.
2. Confirm suspension and unmount before retaining the original claim. Replace
   the runtime and verify the stopped replacement and disk ownership. Commit the
   binding, workload, applied profile and remaining power check together.
3. Restore a previously running sandbox and check runtime admission, workspace
   identity and the agent image digest. Leave a suspended sandbox suspended.

Transient failures retry automatically on reconciliation, with minimum delays of
10, 30 and 90 seconds. **Retry update** continues the same operation after
exhaustion. A disk mismatch, missing target or failed startup requires operator
investigation. Never delete the claim or force another replacement as a retry.

Only files on the persistent mount (for example, `/sandbox/home`) survive
replacement. OpenShell can run the startup command once during creation and
again on explicit resume. Make startup tasks safe to repeat. For an updated
sandbox, `image_verification` in configuration is `pending` while suspended.
A running agent with the expected digest and original workspace reports
`verified`. Missing or different evidence reports `unverified`, and an exited
or failed process reports `failed`. This check does not test application health.

Legacy `ui.resources` inputs are supported through the 0.x series, with removal
targeted for 1.0. Convert profiles before upgrading to 1.0. Existing sandboxes
continue using their saved revision until their owner syncs.
