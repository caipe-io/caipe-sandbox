---
title: Expose ports and apps
description: Give each selected HTTP port on Agent Sandbox or OpenShell a private or shared HTTPS address.
---

An owner can expose several applications from a running Agent Sandbox or OpenShell sandbox. Each
exposed port has an HTTPS hostname, its own sharing policy and an independent
browser session. Operators can offer per-port Kubernetes Ingresses, a shared app endpoint, or both. Applications can listen on loopback.

| Who | Where | Example |
| --- | --- | --- |
| Platform engineer | Helm `settings.exposedPorts` | Select the IngressClass, DNS zone and TLS Secret. Allow ports 3000, 8000 and 8080. |
| Profile author | `profiles[].admin.exposedPorts.allowedPorts` | Offer 3000 and 8080 on the web-app profile. Set `enabled: false` to disable previews for a profile. |
| Sandbox owner | **Actions → Expose ports and apps** | Add either or both offered ports, open each app, change its sharing settings, or remove it independently. |

## Configure a deployment and profile

Use a dedicated DNS site for workload content, separate from the portal and any
domain carrying organization-wide cookies. Point wildcard DNS at an installed
ingress controller that preserves the original Host and supports WebSocket
upgrades. Provision a matching wildcard TLS Secret in the portal namespace.
The portal uses its CAIPE or OIDC session Secret to sign preview credentials.
Run the metadata schema upgrade before enabling previews.

```yaml
settings:
  exposedPorts:
    enabled: true
    domain: preview.example.net
    ingress:
      className: internal
      tlsSecret: preview-wildcard-tls
    allowedPorts: [3000, 8000, 8080]
```

### Shared app routing with an ALB

Set `settings.exposedPorts.sharedRouting.domain` to offer a shared route. An empty
domain (the default) disables it. The optional label is shown in the port editor.
In a shared-only installation omit the Ingress settings. When both routes are
configured, Ingress remains the default. The route choice is fixed on exposure.

```yaml
settings:
  exposedPorts:
    enabled: true
    sharedRouting:
      domain: apps.example.net
      label: Public apps
```

The chart creates a ClusterIP Service named `<release>-apps` on port 8001.
Point wildcard DNS and a matching certificate at the dedicated app ALB.
Forward HTTPS traffic with the original Host to an HTTP/1.1 IP target group.
Bind that group to the Service with the platform's AWS Load Balancer Controller
TargetGroupBinding. Allow the ALB to reach the app port. Set an HTTP health check
on `/readyz` using the target IP Host and a fixed 404 default listener action.
Keep the control-plane Service on its separate ALB. The portal checks per-port
sharing on HTTP and WebSocket requests. An ALB-wide sign-in rule would prevent
anonymous sharing. Configure edge logging and retention with the understanding
that app hostnames can grant anonymous access.

Exposing a port records an opaque hostname in the shared metadata database.
One transaction saves the manifest and claims the name. The shared route needs
no per-port Kubernetes objects, DNS entries or certificates. Every portal replica
must use the same database and signing secret. Use the chart's PostgreSQL
deployment configuration for multiple replicas.

![Shared app route in the port editor](/img/shared-app-route.png)

Selecting **Anyone with the link** shows a URL that becomes active on **Save**.
Switching back to **Only me** or **Specific people** retires the anonymous URL
permanently. New requests to it return 404, including after the port is shared
again. Open streams must renew authorization within five seconds, including lookup time.
Removing the port also retires its name. Rebooting the sandbox preserves its URL.
Route readiness confirms registration. To verify the edge, open the exact HTTPS
URL and check an HTTP response and a WebSocket upgrade from the intended network.

### Move existing NGINX exposures to shared routing

1. Keep the existing `settings.exposedPorts.domain` and `ingress` settings, NGINX controller, wildcard DNS and TLS Secret in place. Add `settings.exposedPorts.sharedRouting.domain` in the same Helm release. Both routes can run indefinitely in this configuration. Existing links keep working and new exposures default to NGINX.
2. Check that the shared endpoint reports healthy targets on `/readyz`. Expose a test port using the shared route, then open its HTTPS URL and verify the app from the intended network. If the app uses WebSockets, verify a connection there too.
3. For each port moving to shared routing, record its audience, remove the exposure, then expose the port again with the shared route. Reapply the intended audience on Save and distribute the new URL. The old link stops working on removal. To give users an overlap, serve the app on a second port and verify its shared URL before removing the original exposure.
4. After the last NGINX exposure is removed, keep the old settings until CAIPE has deleted its per-port Ingresses. Set `PORTAL_NAMESPACE` and `PORTAL_SERVICE_ACCOUNT` to the release's portal namespace and ServiceAccount name, then check for remaining Ingresses.

   ```sh
   kubectl -n "$PORTAL_NAMESPACE" get ingress -l "sandbox.caipe.io/preview-instance=$PORTAL_SERVICE_ACCOUNT"
   ```

   When the list is empty, clear `settings.exposedPorts.domain`, `ingress.className`, `ingress.tlsSecret` and `ingress.alternatives` in the release values. Keep `enabled: true` and the shared domain. Removing the old domain earlier drops the reconciler and its Ingress permissions before cleanup finishes.

### Configure ports per profile

Supported profiles allow any application port by default when the platform enables previews. An omitted or empty `allowedPorts` list adds no restriction. To restrict one profile, configure its administrator policy.

```yaml
profiles:
  - id: web-app
    title: Web application
    integrations:
      agentSandbox:
        spec: # supply the native workload spec here
    admin:
      exposedPorts:
        allowedPorts: [3000, 8080]
```

The [complete example values file](https://github.com/caipe-io/caipe-sandbox/blob/main/apps/portal/examples/exposed-ports.values.yaml)
includes the workload specification. Merge its profile into your catalog to
retain existing entries. Helm passes the deployment settings through
`PORTAL_EXPOSED_PORTS`. New VMs and VMs explicitly synced to that profile revision use its policy. Changing
the platform allowlist applies to existing previews when the portal rolls out.

For an OpenShell profile, use the same `admin.exposedPorts` block. Keep the profile's existing native spec, policy
and gateway settings. The port manager and allowlist work the same way.

Owners who enable [MCP access](mcp.md#tools) can also ask their agent to list, expose or remove these ports.

## Offer a choice of Ingress classes

The existing `ingress.className` is the default. To offer another installed
class, add it to `ingress.alternatives`. Profiles continue to control port
eligibility. Only the operator configures controllers, DNS zones and TLS Secrets.

```yaml
settings:
  exposedPorts:
    enabled: true
    domain: preview.internal.example.net
    ingress:
      className: internal
      label: Internal network
      tlsSecret: internal-preview-tls
      alternatives:
        - className: external
          label: Internet-facing
          domain: apps.example.net
          tlsSecret: public-preview-tls
```

Choose **Expose ports and apps → Expose new port**. When the operator offers multiple
classes, the **Ingress class** dropdown appears next to **Application port**,
with the deployment default selected. The dropdown and port rows use each class’s
optional `label`, falling back to `className`. The manifest and Kubernetes Ingress
store the class name. The port row shows the selected class.
MCP's `expose_port` also accepts an optional `ingress_class` from
`list_exposed_ports.ingress_classes` when adding a port.

To use another class, **remove the exposure**, then **add the same port again**
and select the new class. The sandbox and its application keep running.
The editor defaults to **Only me** each time you expose a port.
If the classes use different zones, copy the new URL before sharing. CAIPE
reconciles the old Ingress before creating its replacement. Allow time for
controller, DNS and TLS updates.

An alternative inherits the default zone and TLS Secret unless it specifies
overrides. For distinct internal and external load balancers, point a wildcard
in each zone at the corresponding controller and provision a matching TLS Secret
in the portal namespace. When sharing a zone, arrange per-host DNS routing if
the controllers have different addresses. Reachability changes then depend on
the old controller removing its rule. CAIPE does not create IngressClass
resources, DNS zones or TLS Secrets.

New exposures save the effective class. Legacy port records with no saved class
use the deployment default. Withdrawing a saved class disables access and
schedules removal of its Ingress. Owners can remove those exposures and expose
them again with an offered class. Before downgrading to a portal version without
class selection, remove alternative-class exposures and verify their Ingress
rules have been removed.

## Open two applications

1. Create a sandbox using the example profile. In its terminal, run:

   ```sh
   python -m http.server 3000 --bind 127.0.0.1 --directory /usr &
   python -m http.server 8080 --bind 127.0.0.1 --directory /tmp
   ```

2. Choose **Actions → Expose ports and apps → Expose new port**. Select **3000**, choose
   **Save**, and repeat for **8080**. Port 8000 stays unavailable
   because the saved profile offers only 3000 and 8080.
3. When a row shows **Ingress configured**, choose **Open app**. Port 3000
   opens at `https://s-<sandbox-uuid-without-hyphens>-p3000.preview.example.net/`.
   Port 8080 gets the sibling hostname ending in `-p8080.preview.example.net`.
   The panel API reports `ready: true` once the observed Ingress matches the
   desired route. **Open app** uses that flag. Its accompanying `status` is
   display text. Opening the URL exercises DNS, TLS and the app listener.
   If a different Ingress already occupies the route name, the panel reports
   the conflict and leaves that object untouched.
4. Use **Remove port 3000** on its row. Reload both browser tabs. The 3000
   session loses access, while the 8080 app remains accessible.

## Share an application

The editor defaults to **Only me**. Choose an audience when exposing the port, or use **Edit** on its row to change sharing later. **Save** applies the port and its audience together. Ports created through MCP start private.

The editor keeps **Link preview** and **Copy link** visible for every audience. Once a valid URL is available, you can copy it before saving. Invalid, reserved, or claimed names show an inline warning. Copying leaves the port and its permissions unchanged. After saving a new port, allow time for the Ingress, DNS and TLS to become ready.

| Choice | Who can use the app |
| --- | --- |
| Only me | The owner after signing in. |
| Specific people | The owner and the signed-in email addresses on this port’s list. |
| Anyone with the link | Anyone who can reach the HTTPS hostname, including signed-out visitors and automated clients. Treat the URL as public. |

Under **Specific people**, enter an email, paste a comma-separated list or search by name. With the CAIPE directory selected, two characters bring up up to ten matches. Choose a suggestion with the mouse or the arrow keys and Enter. Use **Add person** to enter another recipient or **Remove** to revoke one. **Save** applies the list, including a valid email still in the input. **Cancel**, Escape or the header close button discards the draft. The portal also accepts manual email entry when directory search is unavailable. Operators can select an installed directory with `settings.recipientDirectory` or set it to `none` for manual entry.

**Actions → Share sandbox** uses the same dialog for namespace collaborators. Its audience choices are **No collaborators** and **Specific people**. Each collaborator receives a namespace role. [Namespace sharing and roles](security.md#access-sharing-and-the-trusted-control-plane).

Choose **Copy link** on the port row. Opening a private or named-person link in a browser takes the visitor through the portal’s sign-in and back to the requested app path. A signed-in visitor outside the list receives an access-denied response. Granting access to a port gives no inventory, shell, MCP, or port-management permissions. Changing sharing or removing the port revokes the previous authorization. Other ports keep their own settings.

Select a port badge such as **:8080** in the card’s MCP badge row to open **Expose ports and apps**. Each port shows **Sharing with:** followed by its current audience. A people icon inside the badge indicates a shared port. Its accessible label and tooltip distinguish **Specific people** from **Anyone with the link**.

## Verify a preview

Use the MCP tool `check_app_health` with the sandbox ID, port and expected path to confirm
the app responds inside the sandbox. Include `expected_text` to check for an application-specific marker. Once the panel reports **Ingress configured**, the owned
Ingress matches the requested host, backend and TLS Secret reference. The controller may still
be applying the route or loading the certificate, and DNS changes can take time to reach the
owner’s network.

The platform supplies the wildcard TLS Secret. Exposing a port references that Secret and does
not request a certificate per port. If the platform uses an external certificate issuer, initial
issuance or renewal and the controller’s subsequent reload have their own timing. If a browser
shows a DNS or certificate error, retry **Open app** after a short interval with normal certificate
verification. If it persists, have the operator check DNS from the owner’s network and the
certificate the ingress controller serves for that hostname. Recreating the exposure does not
speed up issuance.

### Check the external hostname from the sandbox

An agent can use MCP `run_command` with `timeout_seconds: 15` before asking the owner to open the app.
In the same tool call, set `preview_url` to the exact `url` for the port in `list_exposed_ports`. This checks the
external hostname from the sandbox network using its DNS resolver and trusted certificates.

```sh
python3 - "$preview_url" <<'PYTHON'
import http.client
import sys
from urllib.parse import urlsplit

url = urlsplit(sys.argv[1])
conn = http.client.HTTPSConnection(url.hostname, port=url.port, timeout=5)
try:
    conn.connect()
    print("DNS resolved and TLS verified for", url.hostname, flush=True)
    conn.request("HEAD", "/")
    print("Unauthenticated HTTP status:", conn.getresponse().status)
finally:
    conn.close()
PYTHON
```

A successful handshake verifies the hostname and certificate chain from this sandbox. The request
sends no portal credentials and follows no redirects. A `403` is expected at the private preview
gate. A `404` or `503` after the handshake still confirms DNS and TLS; report the HTTP status
separately. A resolver error or certificate verification error identifies the stage that failed.
A connection timeout can also reflect sandbox egress restrictions. Report that result as
inconclusive for the owner’s browser. For an end-to-end check, the owner uses **Open app** and
verifies the expected page in their authenticated session.

## Traffic, state and permissions

The exact-host Ingress routes to the preview handler on the portal Service.
Agent Sandbox verifies the running Pod’s owner and UID and rejects host-network Pods.
It normally uses Kubernetes Pod port-forward. For a Pod whose RuntimeClass handler is
Kata, it opens a binary Kubernetes exec stream to the workload’s `host` container.
The relay requires Python 3 in that container and connects to the exposed port on
`127.0.0.1` inside the guest. Apps can bind to loopback. The portal uses its existing
Pod exec permission and checks the Pod identity again before sending application data. Existing workload network policies stay in force. Helm
grants the portal `get` and `create` on `pods/portforward` in managed workload
namespaces and Ingress management permissions in the portal namespace.

For OpenShell, the portal uses its configured gateway client to open a
`ForwardTcp` stream to `127.0.0.1` inside the sandbox. The gateway authorizes
the workspace and routes the stream through the supervisor. The portal checks
gateway allocation identity, current workload UID and policy admission before
releasing the socket. Operators must allow the portal principal to forward in
managed workspaces. The bundled v0.1.14 gateway supports this path without
requiring OpenShell service routing.

For signed-in access the portal issues a 30-second, single-use launch ticket per visit.
The preview host sets a Secure, HttpOnly, host-only session cookie. Its lifetime is
the shorter of the remaining portal authorization and `settings.exposedPorts.sessionSeconds`
(default 3600, range 60–86400). Returning to the link starts sign-in again if needed.
The URL and its sharing settings persist independently of each visitor’s session.
An **Anyone with the link** port serves the application without a sign-in cookie.
The proxy forwards an allowlist of HTTP headers and strips browser cookies,
authorization headers and upstream Set-Cookie. Applications that require
browser cookies or service workers are outside this version. HTTP bodies
are limited to 8 MiB per request or response. Reject duplicate or combined
Origin headers at the edge if it would otherwise discard ambiguous values.
The portal rejects ambiguous headers before looking up an app.

### App capacity and revocation

Each replica shares one budget across shared and per-host routing. Set
`settings.exposedPorts.maxConcurrentRequests` (default 16, range 2–128)
and `maxConcurrentRequestsPerSandbox` (default 8, minimum 1, strictly below
the replica limit). All ports and hostnames for a sandbox count together.
The portal returns 429 when a sandbox is full or 503 when the replica or
lookup budget is full. WebSockets are rejected before upgrade. Uploads,
provider connects and cleanup occupy capacity until released. Several busy
sandboxes can still saturate a replica. Measure load before raising limits.

The portal checks access before buffering a request and again after opening
the provider connection, before sending HTTP data or a WebSocket handshake.
Active streams renew about every three seconds. A grant lasts at most five
seconds from the start of its check and ends earlier on session expiry.
A denied or stalled renewal stops forwarding. Data already sent cannot be
recalled. Reload the app after expiry or workload replacement.

**View/Edit configuration → Current sandbox configuration** shows the saved port
requests under `integrations.exposedPorts.ports`. Each entry records its port,
Ingress class and sharing settings. Owners see every entry. Other sandbox viewers
see only ports shared with them and the sharing mode. The **Expose ports and apps**
panel also shows the URL and reconciliation status.

CAIPE saves this intent in `sandboxes.manifest` alongside the provider workload.
Only the workload is sent to the provider. Profile sync, resize, and stop/start
preserve port intent. Each `object_attachments` row records the revision, ownership
marker, native Ingress UID and cleanup schedule. Removing a port revokes access
before the controller removes the owned Ingress. The next exposure defaults to **Only me**.

The schema upgrade to `0011_manifest_integrations` clears previous port exposures
and per-sandbox MCP opt-ins. Existing sandboxes and workspaces are preserved.
Run the upgrade with old portal replicas stopped. After rollout, owners can
expose their ports again and enable MCP. The controller uses the retained
ownership records to clean up old routes.

To retire previews, set `enabled: false` while keeping the domain configured
until the generated Ingresses are gone. This keeps cleanup permissions in place.
Once cleanup confirms a route is absent, it defers further checks. Restoring
a previously allowed port makes saved owner intent eligible on the next scan.
Both providers use operator-managed TLS.

See [How to add an integration](contribute-integration.md) for profile,
panel and provider registration.

## Admin inventory

In **All sandboxes**, the **Ports & MCP** column shows configured ports for each sandbox, including private ports. Select a port badge to inspect its current route status or edit its sharing. For a sandbox with no ports, use **Actions → Expose ports and apps**. Choose **Apps exposed → Anyone with link** to show sandboxes with an app shared with anyone who has the link. The link port count covers the fleet. Authenticated filters match owner-only ports or ports shared with specific users. A matching sandbox keeps all its port badges visible. An internal Ingress class can still limit network reachability.

Administrators can add, edit and remove ports using the same policy and revision checks as the owner. Opening an app still requires access under its own sharing policy. Port changes record the acting identity, sandbox owner and port in the audit log.

## Custom subdomains

Operators can enable optional names for both shared routing and per-port Kubernetes
Ingresses. The chosen route supplies the DNS suffix and TLS configuration. Its
domain should be dedicated to sandbox applications. Reserve labels already used
by platform services or explicit DNS records.

```yaml
settings:
  exposedPorts:
    customNames:
      enabled: true
      reserved: [www, login]
      deniedPatterns:
        - '^admin($|-)'
        - '-internal$'
```

Use `reserved` for exact labels. For example, reserving `sso` still allows
`team-sso-demo`. The port editor explains when a name is reserved. The MCP
`expose_port` tool returns `CUSTOM_NAME_DENIED` and suggests another approved
name or a generated URL.

Patterns search the lowercase DNS label before the first dot using Rust regex
syntax. Invalid patterns prevent configuration from loading. Generated route
prefixes and internationalized domain prefixes are reserved. Disabling custom
names stops new claims and the proxy rejects custom names while disabled.

In **Expose ports and apps**, choose **Expose new port** or **Edit**, then check
**Request custom domain**. Enter a label to preview the full HTTPS link. **Save**
claims the name. **Cancel** or closing the dialog discards the draft. Unchecking
**Request custom domain** restores the saved URL on an existing port or the
generated preview on a new one. Use **Generate another link** for a fresh draft
on a new managed route. Turning off public sharing still retires its managed
public URL on Save.

Renaming preserves the port, route and current audience unless you explicitly
change sharing. Distribute the replacement URL after saving. The old link is
retired without a redirect. A reserved, previously claimed or retired name, or
a stale edit, leaves the current exposure intact. On shared routing the switch
is atomic. For an Ingress rename with unchanged sharing, the old hostname stays
active until the reconciler observes both host rules and the wildcard TLS Secret
reference on the owned Ingress. The next reconciliation removes the old rule.
Ingress status describes Kubernetes configuration. Edge reloads can take longer.

All ports start owner-only unless the owner explicitly selects another audience.
Turning off anonymous sharing retires the public name immediately for new requests,
including while the Ingress controller updates. Removing the port also retires it.
Sharing again requires a fresh name. Revocation of open streams follows the
existing exposed-port access recheck interval.

MCP exposes `custom_names` in `list_exposed_ports`. An agent must ask the user to
approve the exact label (for example, `xyz`) before passing `custom_name` to
`expose_port`. Without permission it omits the argument. MCP creates a private
exposure and reports the URL. On an existing exposure, call the same tool with
the same port and the approved replacement label. Confirm that the old URL will
be retired. The controller preserves sharing, including the specific-person list.
If the response includes `pending_url`, poll `list_exposed_ports` until it
becomes the active `url`. Only a change of Ingress class requires removal and
re-exposure. The owner controls anonymous sharing in the portal.
