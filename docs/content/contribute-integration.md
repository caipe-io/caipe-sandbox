---
title: How to add an integration
description: Choose a Python or browser integration point, decide who owns each setting, and follow OpenShell from profile to running sandbox.
---

CAIPE Sandbox integrations are shipped with the portal. Python owns
validation, native operations and status. Browser modules own forms,
interaction and presentation. Operators configure deployment settings and
select which profiles to offer.

## Choose the integration point

| What you are adding                                                         | Where to start                                                                                                           | In-tree example                                                                  |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------- |
| A provider that provisions and runs the sandbox                             | Implement the provider adapter and register it in Python. Own its typed profile block.                                   | Agent Sandbox and OpenShell                                                      |
| A create panel, a post-create action or a section in **Network & security** | Register a Python panel controller and its JavaScript UI with the same panel ID.                                         | OpenShell creation settings and policy editing, Kubernetes namespace policy      |
| A sandbox state during a pending operation | Implement the optional Python provider hook `operation_status(record)`. | OpenShell workspace replacement reports **Resizing**. |
| An inventory badge                                                          | Return an `IntegrationStatus` from provider status or register an independent status source.                             | OpenShell admission status, Kata runtime configuration, Omnigent startup service |
| A tool, login helper or service inside an existing sandbox                  | Use the workload image, native startup command, `helpers` or the guest's service configuration.                          | Omnigent host startup and profile helpers                                        |
| An optional setting shared by multiple providers                            | Register a typed model in `PROFILE_OPTIONS` and add its Helm schema. Consumers read the setting from the parsed profile. | Legacy `integrations.exposedPorts` profiles use this hook. New profiles declare port policy in `admin.exposedPorts`.        |
| A controller that repairs namespace drift                                   | Register the controller in `SCOPE_RECONCILERS` and implement eligibility and reconciliation.                             | Kubernetes NetworkPolicy                                                         |
| A hosting or protocol integration                                           | Work at the portal authentication, navigation or protocol boundary.                                                      | CAIPE embedding and MCP                                                          |

Use the smallest integration point that owns the behavior. A namespace policy
panel can work with an existing provider. Kata's runtime and operator wiring
select the isolation layer, and its status source reports the configured
RuntimeClass. Omnigent's in-tree badge reports a configured startup service.

## Add a recipient directory

A recipient directory supplies email suggestions to **Share sandbox** and **Expose ports and apps → Sharing**. Its JavaScript contract is a single function:

```ts
type SearchPeople = (
  query: string,
  signal: AbortSignal,
) => Promise<Array<{ email: string; name?: string }>>;
```

1. Implement the function in `apps/portal/web/integrations/<provider>/people.js`. Translate the directory’s records to email and optional display name. Forward the abort signal. The shared picker handles debouncing, duplicate recipients, selection and manual entry. The email should match the authenticated email Sandbox uses for authorization.
2. Register the function under a stable ID in `apps/portal/web/integrations/recipient-directories.js`. The built-in `caipe/people.js` adapter calls the host’s authenticated user search with the current browser session.
3. Set Helm `settings.recipientDirectory` (or `PORTAL_RECIPIENT_DIRECTORY`) to that ID. `auto` uses CAIPE in hosted mode and manual entry elsewhere. `none` disables suggestions. A portal bundle without the selected adapter also supports manual entry.

For an IdP that requires a service credential, implement its lookup behind an authenticated portal endpoint and let the adapter call it on the portal origin. Keep the provider credential server-side and scope its directory access to the intended audience. An OIDC login alone does not provide a directory search API.

The picker supplies suggestions only. Both entry points use the dialog in `apps/portal/web/sharing-dialog.js`. The namespace and port callers supply their own save operations, and only the namespace caller assigns roles. Adding a directory requires no sandbox-provider hook, database migration or changes to either dialog.


## Buttons in integration panels

Use the portal button styles when adding controls. Default buttons have a 36 px minimum height. Use `.button-compact` for repeated row actions (32 px) and `.icon-button` for a square icon action at either size. Use `.icon-button.close-button` with the portal close icon and an accessible name in a dialog header. Text buttons grow with their labels. All four combinations use the same corner radius.

## Decide who controls each setting

| Level             | Owner                                                                 | Example                                                                                                                                                                                                                                                                                                              |
| ----------------- | --------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Code              | Integration contributor                                               | Python defines accepted fields, eligibility, authorization checks and how to observe or change native state. JavaScript defines the form, its placement and its logo. These ship with the portal.                                                                                                                    |
| App configuration | Platform engineer at portal startup                                   | Process-wide `Settings` holds gateway connections and approved runtime classes. The profile catalog holds defaults for each offered workload. The portal reads the catalog from `PORTAL_PROFILES_FILE` or inline `PORTAL_PROFILES`.                                                                                  |
| Helm              | Platform engineer at install or upgrade                               | Chart values install optional controllers and wire RBAC, Secrets, environment variables and the profile ConfigMap. For example, `openShell.enabled` installs the gateway chart and `settings.openShell.endpoint` supplies the portal's `PORTAL_OPENSHELL_ENDPOINT`. An existing gateway can supply the same service. |
| Runtime           | Sandbox user or administrator, subject to the operation's permissions | A create request selects a profile and allowed overrides. A later edit uses the retained sandbox identity and revision. The portal stores the applied profile and intended manifest. The provider reports what it observes.                                                                                          |

Use a key under `profiles[].integrations` when two profiles should be able to
offer different defaults. Put a cluster-wide limit or connection in deployment
settings. Give a user a runtime input only when the integration can validate
and apply it. The field references show the actual [profile fields](profile-fields.mdx),
[Helm values](helm-values.mdx), [process settings](environment-variables.mdx)
and [saved state](saved-state.mdx).

## Integration matrix

| Integration and code contribution                                                      | Deployment and profile inputs                                                                                                                                                                                                               | What a user or admin can do or see                                                                                                                              |
| -------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Agent Sandbox** · Kubernetes provider, lifecycle, drift repair and execution         | `agentSandbox.enabled` optionally installs the controller. `integrations.agentSandbox.spec` selects the Pod workload. The deployment sets approved runtimes and resource limits, and `ui.resources` supplies per-profile bounds.            | Select a profile and size. A fully suspended sandbox can change CPU and memory. Admin inventory reports the VM lifecycle.                                       |
| **OpenShell** · gateway provider, create panel, live policy editor and admission badge | `settings.openShell` connects the portal to the gateway. `integrations.openShell.spec` sets the workload and initial policy.                                                                                                                | Set startup restrictions at creation, edit supported live network rules and inspect admission status. See the [worked example](#worked-example-with-openshell). |
| **Kubernetes NetworkPolicy** · namespace reconciler and security panel                 | `namespacePolicy` supplies the deployment baseline through `PORTAL_NAMESPACE_POLICY`. The controller works on managed namespaces.                                                                                                           | Inspect **Network & security**. Platform admins can edit supported namespace rules. An edit affects sandboxes sharing the namespace.                            |
| **Expose ports and apps** · port panel, owner preview and route reconciliation | Platform settings select the DNS zone, TLS Secret, IngressClass and allowed ports. The saved profile restricts those ports through `admin.exposedPorts.allowedPorts`. | Choose an allowed port, open the app or remove its exposure. See [Expose an application port](exposed-ports.md). |
| **Kata** · RuntimeClass status source                                                  | Operators install the runtime independently or with `kata.enabled`. They approve classes with `settings.allowedRuntimeClasses` and set a default with `settings.runtimeClass`. An Agent Sandbox profile can select a class in its Pod spec. | Select an offered profile. The badge reports **Configured** when the observed RuntimeClass selects a Kata handler.                                              |
| **Omnigent** · guest startup service and status source                                 | The provider profile selects a suitable image and the `sandbox-start --service omnigent` command. Profile helpers can supply sign-in. `omnigent.enabled` optionally installs the Omnigent service.                                          | Run the image's login and registration flow. The badge reports configured startup. Connection health is owned by the guest and the Omnigent service.            |
| **MCP** · portal protocol, authorization and per-VM opt-in                             | Helm's `mcp` values become `PORTAL_MCP_POLICY`, including deployment enablement and tool limits.                                                                                                                                            | Enable MCP for an eligible sandbox. Admin inventory shows the deployment setting and the number of opted-in sandboxes. See [MCP access](mcp.md).                |
| **CAIPE embedding** · hosted identity and browser navigation                           | `auth.mode`, `auth.caipe`, the portal origin and base path must agree with the host's catalog and routes.                                                                                                                                   | Launch the embedded portal and terminal using the verified host identity. See [CAIPE embedding](caipe-embedding.md).                                            |

The [exposedPorts feature](exposed-ports.md) reads the saved administrator port policy and contributes an existing-sandbox panel. Its `reconcile.py` worker owns the saved
per-port intent, operation leases and cleanup after VM deletion.
`kubernetes_ingress.py` owns the native Ingress spec, observation and changes.
The panel returns a boolean `ready` and a human-readable `status` for each port.

To support exposed ports in a sandbox provider, implement
`preview_target(sandbox)`. Return a `PreviewTarget` with a verified workload
identity and an `open_socket(port)` callable. Check that the same workload
still owns the connection before handing the socket to the portal. Agent
Sandbox uses Kubernetes Pod port-forward. OpenShell checks supervisor policy
admission and uses the gateway's mTLS `ForwardTcp` RPC. Both providers use
the same routing module, owner authorization and browser panel.

To check what the portal sees, open **All sandboxes → Integrations** as an
administrator. It summarizes registered providers, offered profiles, available
panels, sandbox badges and MCP settings from the latest inventory. For example,
**Panel available** means the sandbox supports a control, while OpenShell's
admission badge reflects the gateway's reported policy state.

## Add a sandbox provider in Python

1. Put the backend under `apps/portal/portal/integrations/<service>/`. Start with
   OpenShell's `__init__.py`, `profile.py` and `service.py`. Give the module a
   stable `key` and expose its Pydantic type as `profile_model`. Register the
   module in `PROVIDERS` and declare its key in the chart's provider alternatives.
   The portal builds the typed profile fields at startup. The key also identifies
   the provider of each saved allocation.
2. Own the native validation, manifest rendering, resource sizing and
   capabilities in the provider. Keep platform settings such as endpoints,
   Secret references and admission/RBAC in deployment values and the
   corresponding chart templates. Keep the image, startup command and
   provider-specific starting defaults in `profiles[].integrations.<provider>`.
3. Implement and verify the provider's runtime operations. Follow the existing
   adapters for `prepare`, `manifest`, `create`, `find_created`, `observe`,
   `status`, `mode`, `delete` and `execution`, including namespace placement,
   resource accounting and native identity binding. Use the original request
   ID to recover uncertain creates and verify the native allocation before
   binding it. `Store` owns the authorization and journal around those calls.
4. Compare the saved native manifest to current observations in `drift`.
   Implement `reconcile` only if you can safely reapply the provider-owned
   fields with ownership and revision checks. Agent Sandbox supports general
   configuration sync. OpenShell checks drift and operates its policy through
   the policy panel. The maintenance loop dispatches to providers that
   implement reconciliation.

For a long-running operation, the registered provider module can implement
`operation_status(record: SandboxRecord) -> OperationStatus | None`.
Read the saved operation and return an `OperationStatus` from
`portal.integrations.status`. For example, OpenShell returns
`OperationStatus("Resizing", "Resize requested")` for its workspace replacement.
This hook runs during inventory reads, including while a native allocation is
being replaced. Keep it free of network calls and side effects. Returning
`None` uses normal observation. A saved operation error takes precedence over
the progress message. The API and sandbox card already support this state.

The [profile field reference](profile-fields.mdx) documents the two current
provider blocks. Each profile selects one provider. The catalog accepts a
legacy provider block at the profile root and the current nested layout.
`profile_layout.py` normalizes them for validation and reading. Existing provider-only profiles
serialize version 1 definitions, preserving profile revisions and retry
fingerprints during rolling upgrades. Read saved provider specs through
`profile_spec()` when working with both definition layouts. Existing VMs use
their saved provider, profile snapshot and effective native intent.

## Own an optional profile key

A contribution that needs per-profile configuration can expose a `key` and a
Pydantic `profile_model` through `PROFILE_OPTIONS`. Add its schema under the profile item’s
`properties.integrations.properties` in the chart schema, alongside the provider
properties. The provider alternatives count only provider keys. The portal
rejects unregistered keys, duplicate owners and collisions with common profile fields.

The two existing providers keep version 1 snapshots and revisions for provider-only profiles.
A profile using a new provider or an optional key retains its complete nested definition in a version 2
snapshot. Upgrade all readers before offering such a profile. Its integration
must remain available to read allocations created with it. Both shipped
providers work without optional keys.

## Reconcile a namespace

Register a controller by ID in `SCOPE_RECONCILERS`. Its `supports_scope(record)`
selects eligible records. Each maintenance pass calls `reconcile_scope(backend, record)`
once per eligible provider, provider instance and namespace for that controller.
Multiple replicas can run maintenance, so the controller owns the lease and
native identity checks for its writes. The Kubernetes network policy controller
shows how to read saved intent, compare observed state and repair drift. A
controller can run without a UI panel.

## Add a create or edit panel

### Python controller

For a panel under an integration-owned key, export a `panels` tuple as described below. Register shared cross-provider controllers under `UI_INTEGRATIONS` in
`apps/portal/portal/integrations/__init__.py`. Define a `descriptor` with
`id`, `title` and `icon`. Use `supports_profile(profile)` for the create
context and `supports_sandbox(record)` for an existing VM. These predicates can
inspect the provider and its configuration. The profile field key and the UI
panel ID can differ. The OpenShell provider uses `openShell` and its panel uses
`openshell`.

- **Creation.** Provide `creation_defaults(profile)` to return safe editor
  defaults through `GET /api/profiles`. Validate the corresponding
  `integrations[panel_id]` from the create request in
  `prepare_creation(profile_manifest, configuration)`, whose returned manifest
  becomes effective creation intent. Validate native limits on the server.
  Keep the original profile snapshot separate from the user's saved overrides.
- **Existing VM.** Implement `read(backend, native, record)` to expose observed
  status, editability and an opaque native revision. For journaled changes,
  implement `plan` and `apply` like OpenShell. Use the sandbox UID, portal
  revision and native revision to detect stale edits. Carry the journal's
  request ID through native application so a retry can recover a lost
  response. The Kubernetes namespace policy controller is a separate example
  with its own `update` operation and namespace UID/version checks.

The shared sandbox and admin integration routes handle authentication and
authorization. A panel usually requires a native VM. Set
`requires_native = False` for a panel such as namespace policy that verifies
its own native scope. Use `admin_only` for mutations that require platform
administrators. The server verifies both permissions and supported changes.

### Browser UI

Create a definition in `apps/portal/web/integrations/<service>/index.js` and
register it in `apps/portal/web/integrations/index.js`. Match its `id` to the
server descriptor. The UI registry consumes descriptors from the profile and
inventory responses through the existing routes.

- Provide `mountCreation(root, defaults, changed)` for a panel in **New
  sandbox**. Return a controller with `read()` and, when needed, `dispose()`.
  Call `changed()` when edits invalidate the current creation request. Keep
  form validation close to the inputs and enforce the same rules in Python.
- Provide `openPanel(dialog, request, row)` for an entry in the VM's
  **Actions** menu. For **Network & security**, set the descriptor category
  to `security` and implement `securitySections` and `mountSecurity`.
  Use the supplied request function and the server's editability and
  revision values. Keep both loading and error states visible, and end
  polling when the panel closes.
- Use a built-in icon or add a bundled logo such as OpenShell's `logo.js`.
  Badge images use the `image` filename in `IntegrationStatus` and local
  assets served from `portal/static/integrations/`. Keep a fallback icon.

## Worked example with OpenShell

1. **Wire the gateway.** The platform engineer sets the endpoint, client TLS Secret, gateway identity, service accounts and storage under `settings.openShell`. The chart mounts the credentials. The gateway and runner must already be available when users provision a sandbox.
2. **Offer a profile.** The profile author sets the image, command and initial version 1 policy under `integrations.openShell.spec`. The provider's `profile.py` validates the native spec. The catalog excerpt below assumes the workload image and gateway have been supplied by the deployment.
3. **Collect create inputs.** `GET /api/profiles` returns the eligible panel and its defaults. The browser's `openshell/creation.js` collects filesystem, Landlock and process settings. The request uses the panel ID `openshell`. Python's `openshell/policy.py` validates the overrides and applies them to a copy of the manifest. The saved profile still identifies the original defaults.
4. **Edit and observe.** For an existing OpenShell VM, **Network & security → OpenShell** uses `GET /api/sandboxes/{name}/integrations/openshell`. The panel reads saved and observed policy. A `PUT` carries the sandbox UID, portal revision, native revision and the proposed policy. Only `network_policies` and `network_middlewares` can change live. The admission badge lets the user see whether the gateway accepted the change.

**Profile catalog excerpt**

```yaml
profiles:
  - id: protected-engineering
    title: Protected engineering
    integrations:
      openShell:
        spec:
          template:
            image: example.invalid/engineering-host:demo
          command: ["sandbox-start"]
          policy:
            version: 1
            process: { run_as_user: "sandbox", run_as_group: "sandbox" }
```

**Example body for `POST /api/sandboxes`**

```json
{
  "profile": "protected-engineering",
  "integrations": {
    "openshell": {
      "policy": {
        "process": { "run_as_user": "1000", "run_as_group": "1000" }
      }
    }
  }
}
```

The example overrides the process identity for one sandbox. To trace a similar
contribution, start with these files relative to the repository root.

| File or directory                                                         | Responsibility                                                                                                                                                                              |
| ------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `apps/portal/portal/integrations/openshell/{__init__,profile,service}.py` | Provider identity, profile parsing, native lifecycle and execution.                                                                                                                         |
| `apps/portal/portal/integrations/openshell/policy.py`                     | Panel descriptor, eligibility, defaults, validation, native reads and policy writes.                                                                                                        |
| `apps/portal/portal/integrations/__init__.py`                             | Python provider, profile option, controller and UI registration.                                                                                                                            |
| `apps/portal/web/integrations/openshell/`                                 | Browser registration in `index.js`, create form in `creation.js`, live editor in `panel.js`, logo and styles. Register the contribution in `web/integrations/index.js` under `apps/portal`. |
| `charts/caipe-sandbox/`                                                   | Chart values, profile schema and portal connection wiring under `templates/integrations/openshell/`.                                                                                        |
| `apps/portal/examples/openshell.values.yaml`                              | Complete deployment example using the supported legacy profile layout.                                                                                                                      |
| `apps/portal/tests/test_openshell_policy.py` and `apps/portal/web/tests/` | Server policy contracts and browser interaction tests.                                                                                                                                      |

## Report status and inspect the guest

Use `apps/portal/portal/integrations/status.py` for inventory badge data.
Define a stable `id`, human-readable `title`, `layer`, state, detail and icon.
An independent source implements `status(sandbox)` and joins
`Integrations.status_sources`. Provider-specific evidence can instead come
from the provider's `status` method. Keep independent checks bounded. Report
configuration as `configured` and reserve `active` for observed readiness
or admission. The browser's badge bar handles compact labels and overflow.

For guest actions, start from the existing authorized `Store.execution()`
path. It returns an `ExecutionTarget` with verified native identity and a
provider connector. See `tools.py` for bounded helper probes and
`workspace.py` for file, startup and service operations. Probe only where
shell access and runtime readiness permit it. Use guest startup and
supervised services for ongoing workload behavior.

## Verify the contribution

- Add a Helm values example and focused tests for profile validation, native
  behavior or status, and the relevant browser panel. Exercise the integration
  with its supported profile and with a profile that leaves it unavailable.
- For a mutating action, cover authorization, stale revisions, retries after
  a lost response and retained configuration after a catalog change. For a
  status source, verify the state that appears when evidence is unavailable.
- Run `make test` and `make docs`. Use `make preview` to check the create
  panel, edit panel and badges with the provided fake backends. Verify actual
  runtime behavior in a test deployment when your change depends on it.
- If you add profile or chart fields, regenerate the configuration reference.
  See [Contributing and releases](contributing.md#configuration-reference).

Follow the [profile and migration code map](/guide/code-map?component=profiles)
and [integration adapters code map](/guide/code-map?component=adapters) to find
the application entry points.

## Contribute a shared configuration panel

A profile integration may export a Python `panels` tuple. Each controller has
a globally unique `descriptor.id`, `descriptor.profileKey` equal to its owning
integration key, and the same `supports_profile`, `supports_sandbox`, `read` and
optional `update` hooks as existing panels. The server advertises the applicable
descriptors on each sandbox. Keep permission checks and revision checks in the
controller. An optional `placements` list selects `configuration`, `overflow`,
or both (the default). OpenShell exports `panels = (policy,)` from its integration package. Its policy controller declares `profileKey: "openShell"`. An optional integration’s panel is available only on sandboxes whose applied profile includes its key.

Register the matching frontend module in the integration registry, or export it
in the parent integration's `panels` array. Its `mountPanel({root, dialog,
current, row}, request)` renders into the supplied root. Use `request.read`
and `request.apply` for the owning panel, check `current()` after async work,
and return optional `canClose()` and `dispose()` callbacks. The same renderer runs
inside **Edit configuration** and as an **Actions** shortcut. The host retains
mounted sections while switching and disposes them when the dialog closes.

For a simple creation input, implement `supports_creation_field(parts)` on the
registered integration. The path is relative to that integration's profile key.
Accept only fields the integration validates and consumes. The administrator
then opts individual paths into the built-in form with JSON Schema constraints.
Use a dedicated panel for live provider mutations or multi-step workflows.


If the provider renders sandbox CPU, memory, or disk allocations into its own
spec, declare those locations as JSON Pointers in `profile.allocation_pointers`
(relative to the provider spec). The profile sync comparison omits these fields.
The controller validates the proposed profile against the existing allocation.
