"""Owner-scoped MCP tools for the same exposed port intent as the web panel."""

from fastapi import HTTPException
from mcp.types import CallToolResult, ToolAnnotations

from ...storage import Conflict
from ..panels import IntegrationUpdate
from . import profile
from .profile import Port

INSTRUCTIONS = """When the user wants a website preview, check get_sandbox.exposed_ports and
list_exposed_ports for an allowed HTTP port. Start the app and use check_app_health with that sandbox_id, port,
and the expected health path or page. Supply expected_text to verify app-specific content.
Confirm exit_code 0 before reporting that the app responds locally.
list_exposed_ports returns ingress_classes with platform labels and a default_route name for new ports.
If custom_names is true, ask the user to approve the exact custom subdomain before passing
custom_name. Otherwise omit custom_name and use the generated URL. Never invent or claim a name
on the user's behalf. To rename an existing port, confirm the exact name and retirement of the old
link, then call expose_port on the same port with custom_name. Its route and audience are preserved.
Never remove the exposure to rename it. Choosing a name does not authorize public sharing.
Omit ingress_class to accept that default. An existing port keeps its route when the class is omitted.
To switch routes, confirm the interruption and reset of sharing with the owner before removing the
exposure and creating it again. The new exposure is private and its URL can change.
Call expose_port once. Poll list_exposed_ports with backoff and a bounded wait. ready=true means
the shared hostname is registered or the owned Ingress matches the requested configuration. DNS, ingress controller updates and TLS
certificate issuance or loading can take longer. Report a conflict or persistent error to the
owner and leave the exposure in place while waiting.
Before asking the owner to open the app, use run_command in the same sandbox to check the exact HTTPS
url returned for the port. Use Python http.client.HTTPSConnection(hostname, timeout=5) with default
certificate and hostname verification. Connect, then send HEAD / without credentials or redirects.
Set timeout_seconds=15 on the tool call. Report DNS/TLS success from the sandbox network and the HTTP
status separately. A verified 403 is expected for a private preview; it does not prove app health.
If DNS, certificate validation or the connection fails, report the observed error. Sandbox egress
may be restricted. Retry transient failures with bounded backoff; never bypass TLS verification.
The owner verifies the actual page via Actions → Expose ports and apps → Open app in their browser.
New ports start private. Report the sharing mode from list_exposed_ports.
Only the owner can change sharing in the port panel. Use remove_exposed_port to revoke just that port."""


def register(service):
    @service.server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True)
    )
    async def list_exposed_ports(sandbox_id: str) -> CallToolResult:
        """List allowed ports, offered route names and labels (ingress_classes), the default_route for new ports and each existing HTTPS route. ready does not probe the application, DNS or TLS."""
        return await service.tool("list_exposed_ports", sandbox_id=sandbox_id)

    @service.server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True
        )
    )
    async def expose_port(
        sandbox_id: str, port: Port, ingress_class: str | None = None, custom_name: str | None = None
    ) -> CallToolResult:
        """Expose an allowed HTTP port of your running sandbox at an HTTPS hostname. New ports are private and use list_exposed_ports.default_route unless you select another ingress_class by name. Repeating without a class preserves an existing exposure. To change its class, confirm with the owner, remove_exposed_port, then expose_port again. This interrupts access, resets sharing and can change the URL.

        When list_exposed_ports.custom_names is true, request the user's permission for the exact
        custom_name first. To replace a generated or custom hostname on an existing port, confirm retirement
        of the old link and call this tool with the same port and new custom_name. This preserves the route
        and sharing. A rejected name leaves the current link active. If pending_url is returned, poll
        list_exposed_ports until it becomes the active url. Without approval omit custom_name. A name
        never changes sharing. Turning off public sharing permanently retires the public name.

        Exposing a port only routes traffic. For example, to keep a web server running after
        reboot, get the user's permission, use save_workspace_file to configure a supervised
        service as the sandbox user, then preview and apply the changes. Verify the app locally
        before exposing its port.
        """
        return await service.tool(
            "expose_port", sandbox_id=sandbox_id, port=port, ingress_class=ingress_class, custom_name=custom_name
        )

    @service.server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=True, idempotentHint=True
        )
    )
    async def remove_exposed_port(sandbox_id: str, port: Port) -> CallToolResult:
        """Remove one port's HTTPS access, leaving the application and other ports running."""
        return await service.tool(
            "remove_exposed_port", sandbox_id=sandbox_id, port=port
        )


def capability(platform, sandbox, actor):
    if (
        not platform.enabled
        or sandbox.owner != actor.owner
        or not profile.supports_sandbox(sandbox.record)
    ):
        return {}
    allowed = platform.ports(profile.options(sandbox.record))
    return {
        "exposed_ports": {
            "custom_names": platform.customNames.enabled,
            "allowed_ports": [] if isinstance(allowed, range) else allowed,
            **({"any_port": True} if isinstance(allowed, range) else {}),
            "can_manage": actor.role in {"user", "admin"},
        }
    }


def port_panel(store, sandbox, actor):
    if sandbox.owner != actor:
        raise HTTPException(
            403, "Only the sandbox owner can manage exposed ports through MCP"
        )
    return store.integration_panel(sandbox, "exposedPorts")


def summary(state):
    return {
        "custom_names": state.get("custom_names", False),
        **({"any_port": True} if state.get("any_port") else {}),
        "ingress_classes": state["ingress_classes"],
        "default_route": state["default_route"],
        "available_ports": [entry["port"] for entry in state["available"]],
        "exposures": [
            {
                "port": entry["port"],
                "url": entry["url"],
                **({"pending_url": entry["pending_url"]} if entry.get("pending_url") else {}),
                "ingress_class": entry["ingress_class"],
                "ready": entry["ready"],
                "status": entry["status"],
                "sharing": entry["sharing"]["mode"],
            }
            for entry in state["exposures"]
        ],
    }


def list_ports(store, sandbox, actor):
    return summary(port_panel(store, sandbox, actor))


def set_port(store, sandbox, actor, port, *, enabled, ingress_class=None, custom_name=None):
    state = port_panel(store, sandbox, actor)
    active = next(
        (entry for entry in state["exposures"] if entry["port"] == port), None
    )
    rename = enabled and active and custom_name is not None and active.get("custom_name") != custom_name
    if enabled and active and not active["url"]:
        raise HTTPException(422, "Port is outside the profile or platform policy")
    if (
        enabled
        and active
        and ingress_class is not None
        and active["ingress_class"] != ingress_class
    ):
        raise HTTPException(
            409,
            "This port is already exposed with another Ingress class. Remove the exposure and expose the port again to choose a new class.",
        )
    if bool(active) == enabled and not rename:
        return summary(state)
    entry = active or next(
        (entry for entry in state["available"] if entry["port"] == port), None
    )
    if entry is None and enabled and state.get("any_port"):
        entry = {"revision": "none"}
    if entry is None:
        raise HTTPException(422, "Port is outside the profile or platform policy")
    update = IntegrationUpdate(
        uid=state["uid"],
        revision=state["revision"],
        native_revision=entry["revision"],
        configuration={
            "action": "edit" if rename else "add" if enabled else "remove",
            **({"customName": custom_name} if custom_name is not None else {}),
            "port": port,
            **({"ingressClass": ingress_class} if not active and ingress_class is not None else {}),
        },
    )
    try:
        sandbox = store.update_integration(sandbox, "exposedPorts", update, actor)
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from None
    return list_ports(store, sandbox, actor)
