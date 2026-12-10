"""Typed MCP operations over the same guest protocol as Startup & services."""

from typing import Annotated, Literal

from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field

from ..workspace import WorkspaceRequest, workspace_target

FileKind = Literal["startup", "service"]
Filename = Annotated[str, Field(max_length=70, pattern=r"^[a-z0-9][a-z0-9._-]*\.(sh|conf)$")]
Revision = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Content = Annotated[str, Field(max_length=65536)]

ACTIONS = {
    "inspect_workspace": "inspect",
    "read_workspace_file": "read",
    "save_workspace_file": "save",
    "preview_service_changes": "preview",
    "apply_service_changes": "apply",
}

INSTRUCTIONS = """Use inspect_workspace and read_workspace_file for Startup & services.
Save a new file without a revision. To edit, pass the revision returned by read_workspace_file.
For an app that should return after a reboot, get the user's permission to persist it. Use a supervised
service for the long-running server and startup scripts for short setup steps. Run as the sandbox user. Preview all pending service changes, including
collaborators' edits, before applying the exact reviewed preview_revision. Applying may restart
services. After an uncertain response inspect the workspace before retrying."""


def register(service):
    read = ToolAnnotations(readOnlyHint=True, idempotentHint=True)
    write = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)

    @service.server.tool(annotations=read)
    async def inspect_workspace(sandbox_id: str) -> CallToolResult:
        """List startup scripts, supervised services and workspace status in this sandbox."""
        return await service.tool("inspect_workspace", sandbox_id=sandbox_id)

    @service.server.tool(annotations=read)
    async def read_workspace_file(sandbox_id: str, kind: FileKind, name: Filename) -> CallToolResult:
        """Read a startup .sh or service .conf file and its current revision."""
        return await service.tool("read_workspace_file", sandbox_id=sandbox_id, kind=kind, name=name)

    @service.server.tool(annotations=write)
    async def save_workspace_file(
        sandbox_id: str, kind: FileKind, name: Filename, content: Content,
        revision: Revision | None = None,
    ) -> CallToolResult:
        """Create a file, or update it with its last read revision. Saving does not apply services.

        Example: with the user's permission, keep a static app in ~/app/public running after reboot.
        Save kind="service", name="web.conf" with the following content, then preview and apply
        the reviewed changes. Supervisor runs the server as the sandbox user.

        [program:web]
        command=python3 -m http.server 8080
        directory=%(ENV_HOME)s/app/public
        autostart=true
        autorestart=true

        Use kind="startup" for short setup on start or resume, such as creating a cache directory.
        """
        return await service.tool("save_workspace_file", sandbox_id=sandbox_id, kind=kind,
                                  name=name, content=content, revision=revision)

    @service.server.tool(annotations=read)
    async def preview_service_changes(sandbox_id: str) -> CallToolResult:
        """Review the complete pending service changes and their preview revision."""
        return await service.tool("preview_service_changes", sandbox_id=sandbox_id)

    @service.server.tool(annotations=write)
    async def apply_service_changes(sandbox_id: str, preview_revision: Revision) -> CallToolResult:
        """Apply every change in the reviewed service preview. Affected processes may restart."""
        return await service.tool("apply_service_changes", sandbox_id=sandbox_id,
                                  preview_revision=preview_revision)


def run(state, sandbox, actor, action, arguments):
    target = workspace_target(state.store, sandbox, actor, sandbox.uid)
    operation = ACTIONS[action]
    body = {"action": operation}
    if operation != "inspect":
        body = WorkspaceRequest(action=operation, **arguments).model_dump(exclude_none=True)
    return state.workspace.run(target, body)
