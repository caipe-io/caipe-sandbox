---
title: Contribute an integration
description: Add a sandbox provider, a creation or edit panel, or an inventory status badge.
---

CAIPE Sandbox integrations are shipped with the portal. Python owns
validation, native operations and status. Browser modules own forms,
interaction and presentation. Operators configure deployment settings and
select which profiles to offer.

## Choose the integration point

| What you are adding                                                         | Where to start                                                                                  | In-tree example                                                                  |
| --------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| A provider that provisions and runs the sandbox                             | Implement the provider adapter and register it in Python. Own its typed profile block.          | Agent Sandbox and OpenShell                                                      |
| A create panel, a post-create action or a section in **Network & security** | Register a Python panel controller and its JavaScript UI with the same panel ID.                | OpenShell creation settings and policy editing, Kubernetes namespace policy      |
| An inventory badge                                                          | Return an `IntegrationStatus` from provider status or register an independent status source.    | OpenShell admission status, Kata runtime configuration, Omnigent startup service |
| A tool, login helper or service inside an existing sandbox                  | Use the workload image, native startup command, `helpers` or the guest's service configuration. | Omnigent host startup and profile helpers                                        |

Use the smallest integration point that owns the behavior. A namespace policy
panel can work with an existing provider. Kata's runtime and operator wiring
select the isolation layer, and its status source reports the configured
RuntimeClass. Omnigent's in-tree badge reports a configured startup service.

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

Register the controller under `UI_INTEGRATIONS` in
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

OpenShell provides a full example. The files `policy.py` and `profile.py`
own the native policy and provider configuration. The browser's
`creation.js` handles startup policy fields and `panel.js` handles live network
policy edits. The network panel reads both the active native revision and the
saved policy so it can distinguish applying, rejected and active changes.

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
