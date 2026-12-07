"""Owner-scoped MCP tools for the same exposed port intent as the web panel."""

from fastapi import HTTPException
from mcp.types import CallToolResult, ToolAnnotations

from ...storage import Conflict
from ..panels import IntegrationUpdate
from . import profile
from .profile import Port

INSTRUCTIONS = """For a website in an opted-in sandbox you own, check get_sandbox.exposed_ports
and list_exposed_ports before selecting the HTTP listener port. Start the app on an allowed port,
then call expose_port. Poll list_exposed_ports until the route is ready. Tell the owner to use
Actions → Exposed ports → Open app in the portal to start their private browser session.
Use remove_exposed_port to revoke just that port."""


def register(service):
    @service.server.tool(
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True)
    )
    async def list_exposed_ports(sandbox_id: str) -> CallToolResult:
        """List the owner's available ports and current HTTPS routes, including readiness, for this sandbox."""
        return await service.tool("list_exposed_ports", sandbox_id=sandbox_id)

    @service.server.tool(
        annotations=ToolAnnotations(
            readOnlyHint=False, destructiveHint=False, idempotentHint=True
        )
    )
    async def expose_port(sandbox_id: str, port: Port) -> CallToolResult:
        """Expose an allowed HTTP port of your running sandbox at an owner-only HTTPS hostname. Repeating leaves it enabled."""
        return await service.tool("expose_port", sandbox_id=sandbox_id, port=port)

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
    return {
        "exposed_ports": {
            "allowed_ports": platform.ports(profile.options(sandbox.record)),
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
        "available_ports": [entry["port"] for entry in state["available"]],
        "exposures": [
            {k: entry[k] for k in ("port", "url", "ready", "status")}
            for entry in state["exposures"]
        ],
    }


def list_ports(store, sandbox, actor):
    return summary(port_panel(store, sandbox, actor))


def set_port(store, sandbox, actor, port, *, enabled):
    state = port_panel(store, sandbox, actor)
    active = next(
        (entry for entry in state["exposures"] if entry["port"] == port), None
    )
    if enabled and active and not active["url"]:
        raise HTTPException(422, "Port is outside the profile or platform policy")
    if bool(active) == enabled:
        return summary(state)
    entry = active or next(
        (entry for entry in state["available"] if entry["port"] == port), None
    )
    if entry is None:
        raise HTTPException(422, "Port is outside the profile or platform policy")
    update = IntegrationUpdate(
        uid=state["uid"],
        revision=state["revision"],
        native_revision=entry["revision"],
        configuration={"action": "add" if enabled else "remove", "port": port},
    )
    try:
        store.update_integration(sandbox, "exposedPorts", update, actor)
    except Conflict:
        raise HTTPException(
            409,
            "Exposure changed concurrently. Call list_exposed_ports before retrying.",
        ) from None
    return list_ports(store, sandbox, actor)
