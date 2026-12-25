"""Authenticated sandbox management over provider-owned inventory and execution."""

import asyncio
import json
import logging
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

import httpx
import httpx2
from authlib.integrations.base_client.errors import OAuthError
from fastapi import (
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from joserfc.errors import JoseError
from kubernetes.client import ApiException
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from starlette.middleware.sessions import SessionMiddleware
from websocket import WebSocketException

from .activity import Activity
from .auth import COOKIE, Authentication
from .config import Settings, header_links
from .controls import (
    GlobalUpdate,
    NamespaceControl,
    NamespaceUpdate,
    SandboxUpdate,
    creation_blocked,
    disabled,
)
from .drain import Drain, TrackRequests, duration_label
from .execution import connect as connect_execution
from .integrations import creation_ui, profile_backend, registered
from .integrations.panels import IntegrationUpdate, SyncConfiguration, UpdateReview
from .namespaces import namespace_config
from . import profile_fields
from .profiles import Helper, Identifier, Profiles, applied
from .profiles import helper as applied_helper
from .resources import Allocation, policy
from .sandboxes import Store, shares, view
from .storage.inventory import Page
from .storage import Conflict, StorageError
from .storage import MCPConfiguration
from .storage.database import DatabaseSettings
from .telemetry import RequestTelemetry, Tracing, bind, event, span
from . import restarts, scheduled_updates
from .terminal_activity import TerminalActivity
from .terminal import TerminalDrain, TerminalIO, attach_exec, warn_restart
from .tools import ToolStatus
from .workspace import (
    Workspace, WorkspaceFilename, WorkspaceFileRead, WorkspaceKind, WorkspaceRequest,
    workspace_target as resolve_workspace_target,
)

STATIC = Path(__file__).parent / "static"
AUTH_RECHECK_SECONDS = 30
TERMINAL_CONNECT_SECONDS = 10


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[UUID] = Field(min_length=1, max_length=50)


class ProfileChange(SyncConfiguration):
    profile_revision: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    overrides: dict[str, JsonValue] = Field(default_factory=dict, max_length=32)


class ConfirmProfileUpdate(UpdateReview):
    confirm: Literal[True]


class CreateSandbox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Identifier | None = None
    profile_revision: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    title: str = Field(default="My sandbox", min_length=1, max_length=80)
    request_id: UUID = Field(default_factory=uuid4)
    resources: Allocation | None = None
    namespace_strategy: Literal["perUser", "perSandbox"] | None = None
    namespace: str | None = Field(default=None, min_length=1, max_length=512)
    profile_overrides: dict[str, JsonValue] = Field(default_factory=dict, max_length=32)
    integrations: dict[Identifier, dict[str, JsonValue]] = Field(
        default_factory=dict, max_length=16
    )

    @field_validator("title")
    @classmethod
    def title_is_printable(cls, value):
        value = value.strip()
        if not value or not value.isprintable():
            raise ValueError("Enter a sandbox name")
        return value


class Sharing(BaseModel):
    revision: int | None = Field(default=None, ge=1)
    members: dict[str, Literal["view", "shell"]] = Field(
        default_factory=dict, max_length=50
    )

    @field_validator("members")
    @classmethod
    def valid_emails(cls, members):
        import re

        if any(
            len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)
            for email in members
        ):
            raise ValueError("Enter valid collaborator email addresses")
        normalized = {email.lower(): role for email, role in members.items()}
        if len(normalized) != len(members):
            raise ValueError("Collaborator emails must be unique")
        return normalized


class MCPUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    mcp: MCPConfiguration


class MCPPeerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sandbox_id: UUID
    session_id: str = Field(min_length=1, max_length=4096)
    cursor: int = Field(default=0, ge=0)
    wait_ms: int = Field(default=1000, ge=0, le=20000)


def create_app(settings=None, store=None, upstream=None, workspace=None, *, app_port=None):
    settings = settings or Settings.from_env()
    DatabaseSettings(
        url=settings.database_url, expected_backend=settings.database_backend
    ).parsed_url()
    auth = Authentication(settings)
    profiles = Profiles(settings)
    links = header_links(settings)
    placement = namespace_config(settings)
    drain = Drain(settings.drain_file)
    telemetry = Tracing()
    from .mcp.auth import MCPPolicy

    mcp_policy = MCPPolicy.model_validate_json(settings.mcp_policy)
    mcp_policy.validate_settings(settings)
    mcp_service = None

    def public_mcp():
        return {
            "enabled": mcp_policy.enabled,
            "resource_url": mcp_policy.resource_url,
            "docs_url": mcp_policy.docs_url,
        }

    def public_profile(profile):
        return {
            **profile.public(settings),
            "integrations": creation_ui(profile),
            "custom_fields": profile_fields.descriptors(profile),
            "resources": profiles.size(profile).model_dump(),
            "resource_bounds": profiles.bounds(profile),
            "provider": profile_backend(profile).key,
        }

    @asynccontextmanager
    async def lifespan(app):
        drain.reset()
        app.state.store = store or await asyncio.to_thread(Store, settings)
        try:
            if app.state.store.metadata is not None:
                await asyncio.to_thread(app.state.store.metadata.check_schema)
            await asyncio.to_thread(app.state.store.controls.read)
            app.state.terminal_io = TerminalIO(settings.terminal_io_workers)
        except (HTTPException, StorageError, ValueError) as exc:
            app.state.store.close()
            await asyncio.to_thread(telemetry.close)
            message = exc.detail if isinstance(exc, HTTPException) else str(exc)
            raise RuntimeError(message) from None
        app.state.tools = ToolStatus()
        app.state.workspace = workspace or Workspace()
        async with httpx.AsyncClient(
            base_url=settings.auth_omnigent_url or "http://127.0.0.1",
            timeout=15,
            follow_redirects=False,
        ) as client:
            app.state.upstream = upstream or client

            async def announce_drain():
                while drain.remaining() is None:
                    await asyncio.sleep(0.25)
                logging.getLogger("uvicorn.error").info(
                    "Allowing up to %s for active portal sessions to drain",
                    duration_label(settings.drain_seconds),
                )

                while drain.remaining() and not drain.confirm_idle():
                    await asyncio.sleep(0.25)

            activity = TerminalActivity(app.state.store, settings)
            app.state.terminal_activity = activity
            publisher = asyncio.create_task(activity.publish())
            metrics = app.state.activity = Activity(app.state.store.metadata)
            writer = asyncio.create_task(metrics.publish())
            tasks = [asyncio.create_task(announce_drain())]
            reconciliation_stop = threading.Event()

            async def maintenance(action, function, **kwargs):
                with span(action, tracer=telemetry.tracer, actor="system"):
                    return await asyncio.to_thread(function, **kwargs)

            if previews.platform.domain:
                tasks.append(
                    asyncio.create_task(
                        preview_reconciliation.maintain(
                            app.state.store, reconciliation_stop
                        )
                    )
                )

            # Keep gateway delays independent of per-host Ingress maintenance.
            if settings.openshell_endpoint:
                tasks.append(
                    asyncio.create_task(
                        preview_reconciliation.maintain(
                            app.state.store, reconciliation_stop,
                            preview_reconciliation.reconcile_services,
                        )
                    )
                )

            if settings.reconcile_interval_seconds:

                async def reconcile_resources():
                    while True:
                        await asyncio.sleep(settings.reconcile_interval_seconds)
                        if drain.remaining() is not None:
                            return
                        work = asyncio.create_task(
                            maintenance(
                                "configuration.reconcile",
                                app.state.store.reconcile_resources,
                                stopping=lambda: (
                                    reconciliation_stop.is_set()
                                    or drain.remaining() is not None
                                ),
                            )
                        )
                        try:
                            failures = await asyncio.shield(work)
                            if failures:
                                logging.getLogger("uvicorn.error").warning(
                                    "configuration_reconcile_failed count=%s",
                                    len(failures),
                                )
                        except asyncio.CancelledError:
                            await work
                            raise
                        except (HTTPException, StorageError):
                            logging.getLogger("uvicorn.error").warning(
                                "configuration_reconcile_unavailable"
                            )

                async def reconcile_restarts():
                    while True:
                        await asyncio.sleep(min(5, settings.reconcile_interval_seconds))
                        if drain.remaining() is not None:
                            return
                        work = asyncio.create_task(maintenance(
                            "restart.reconcile", restarts.reconcile,
                            store=app.state.store, admins=auth.admins,
                            stopping=lambda: reconciliation_stop.is_set() or drain.remaining() is not None,
                        ))
                        try:
                            await asyncio.shield(work)
                        except asyncio.CancelledError:
                            await work
                            raise
                        except (ApiException, HTTPException, StorageError):
                            logging.getLogger("uvicorn.error").warning("restart_reconcile_unavailable")

                tasks.append(asyncio.create_task(reconcile_restarts()))
                tasks.append(asyncio.create_task(reconcile_resources()))
            if auth.admins or json.loads(settings.namespace_policy).get(
                "deleteWhenEmpty"
            ):

                async def reconcile():
                    while True:
                        if drain.remaining() is not None:
                            return
                        try:
                            failures = (
                                await maintenance(
                                    "controls.reconcile",
                                    app.state.store.reconcile_controls,
                                )
                                if auth.admins
                                else []
                            )
                            await maintenance(
                                "namespace.cleanup", app.state.store.cleanup_namespaces
                            )
                            if failures:
                                logging.getLogger("uvicorn.error").warning(
                                    "admin_reconcile_failed count=%s", len(failures)
                                )
                        except (ApiException, HTTPException, StorageError):
                            logging.getLogger("uvicorn.error").warning(
                                "admin_reconcile_unavailable"
                            )
                        await asyncio.sleep(10)

                tasks.append(asyncio.create_task(reconcile()))
            try:
                async with AsyncExitStack() as services:
                    if mcp_service:
                        mcp_service.start()
                        await services.enter_async_context(
                            mcp_service.http_app.router.lifespan_context(
                                mcp_service.http_app
                            )
                        )
                    yield
            finally:
                if mcp_service:
                    await mcp_service.close()
                reconciliation_stop.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                activity.stopping.set()
                metrics.stopping.set()
                await asyncio.gather(publisher, writer)
                app.state.terminal_io.close()
                await asyncio.to_thread(app.state.store.close)
                await asyncio.to_thread(telemetry.close)

    app = FastAPI(
        title="CAIPE Sandbox", lifespan=lifespan, docs_url=None, redoc_url=None
    )
    prefix = settings.base_path
    app.add_middleware(RequestTelemetry, telemetry=telemetry)
    app.add_middleware(TrackRequests, drain=drain, prefix=prefix)

    app.state.auth = auth
    app.state.drain = drain
    if mcp_policy.enabled:
        from .mcp.server import MCPService

        mcp_service = MCPService(settings, app, drain)
    app.state.mcp = mcp_service
    if auth.oidc:
        app.add_middleware(
            SessionMiddleware,
            secret_key=settings.session_secret,
            session_cookie=COOKIE,
            max_age=auth.policy.session_seconds,
            path=prefix + "/",
            same_site="lax",
            https_only=True,
        )

    from .integrations.exposed_ports import reconcile as preview_reconciliation
    from .integrations.exposed_ports.access import Access, destination
    from .integrations.exposed_ports.browser import handoff_page
    from .integrations.exposed_ports import panel as port_panel
    from .integrations.exposed_ports.proxy import PreviewHosts

    previews = Access(settings)
    app.add_middleware(PreviewHosts, portal=app, access=previews, app_port=app_port)

    async def current_principal(connection):
        principal = await auth.principal(connection, app.state.upstream)
        bind(actor=principal.owner, actor_role=principal.role)
        connection.state.actor = principal.owner
        return principal

    async def identity(connection, write=False):
        principal = await current_principal(connection)
        if write:
            principal.require_user()
        return principal.owner

    def origin(connection, *, allow_cross_site=False):
        if connection.headers.get("origin") != settings.origin.rstrip("/"):
            raise HTTPException(403, "Request origin is not permitted")
        if (
            not allow_cross_site
            and connection.headers.get("sec-fetch-site") == "cross-site"
        ):
            raise HTTPException(403, "Cross-site requests are not permitted")

    async def mutate(request):
        origin(request)
        drain.require_accepting()
        return await identity(request, write=True)

    @app.exception_handler(ApiException)
    async def kubernetes_error(request, exc):
        # Kubernetes error bodies may contain manifests and Secret values.
        code = 422 if exc.status in {400, 422} else 409 if exc.status == 409 else 503
        message = (
            "Sandbox changed; refresh and retry"
            if code == 409
            else "Sandbox configuration was rejected by Kubernetes validation/admission; check the profile and platform policy"
            if code == 422
            else "Kubernetes operation failed; check portal service-account access and controller health"
        )
        return JSONResponse({"detail": message}, status_code=code)

    @app.exception_handler(httpx.HTTPError)
    @app.exception_handler(httpx2.HTTPError)
    async def upstream_error(request, exc):
        return JSONResponse(
            {"detail": "Omnigent is unavailable; try again"}, status_code=503
        )

    @app.exception_handler(StorageError)
    async def metadata_error(request, exc):
        return JSONResponse(
            {
                "detail": str(exc)
                if isinstance(exc, Conflict)
                else "Portal metadata is unavailable; try again"
            },
            status_code=409 if isinstance(exc, Conflict) else 503,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request, exc):
        request_id = getattr(request.state, "request_id", str(uuid4()))
        logging.getLogger(__name__).error(
            "unexpected_failure",
            exc_info=exc,
            extra={
                "event_fields": {
                    "request_id": request_id,
                    "trace_id": getattr(request.state, "trace_id", ""),
                    "actor": getattr(request.state, "actor", "anonymous"),
                }
            },
        )
        return JSONResponse(
            {"detail": f"An unexpected portal error occurred. Reference: {request_id}"},
            status_code=500,
            headers={"X-Request-ID": request_id},
        )

    @app.get(prefix + "/auth/config")
    def auth_config():
        directory = settings.recipient_directory
        if directory == "auto":
            directory = auth.hosted.recipient_directory if auth.hosted else "none"
        return {
            "recipient_directory": directory,
            "mode": settings.auth_mode,
            "login_url": auth.login_url,
            "header_links": links,
            **(
                {
                    "terminal_credentials": True,
                    "terminal_url": settings.terminal_url,
                    "embedded": True,
                    "login_message": auth.hosted.signin_message,
                }
                if auth.terminal_credentials
                else {}
            ),
        }

    @app.get(prefix + "/auth/login")
    async def login(request: Request, owner: str | None = None):
        if not auth.login_url:
            raise HTTPException(401, auth.hosted.signin_message)
        if not auth.oidc:
            return RedirectResponse(auth.login_url)
        return await start_oidc(request, owner=owner)

    async def start_oidc(request, *, owner=None, preview=None):
        request.session.clear()
        if preview:
            request.session["preview_return"] = preview
        if owner:
            try:
                normalized = Sharing.valid_emails({owner: "view"})
            except ValueError:
                raise HTTPException(422, "Enter a valid sharing owner email") from None
            request.session["sharing_owner"] = next(iter(normalized))
        try:
            metadata = await auth.client.load_server_metadata()
            if metadata.get("issuer") != auth.policy.issuer:
                raise HTTPException(
                    503, "OIDC discovery issuer does not match configuration"
                )
            return await auth.client.authorize_redirect(
                request, settings.origin.rstrip("/") + prefix + "/auth/callback"
            )
        except (httpx.HTTPError, httpx2.HTTPError, OAuthError, ValueError):
            raise HTTPException(503, "OIDC login is unavailable") from None

    @app.get(prefix + "/auth/callback")
    async def callback(request: Request):
        if not auth.oidc:
            raise HTTPException(404)
        try:
            token = await auth.client.authorize_access_token(
                request,
                claims_options={
                    "iss": {"essential": True, "value": auth.policy.issuer}
                },
                leeway=0,
            )
            if not token.get("id_token") or not token.get("userinfo"):
                raise HTTPException(401, "OIDC did not return a verified ID token")
            claims = dict(token["userinfo"])
            if auth.policy.use_userinfo:
                userinfo = await auth.client.userinfo(token=token)
                if userinfo.get("sub") != claims.get("sub"):
                    raise HTTPException(
                        401, "OIDC UserInfo subject does not match the ID token"
                    )
                for field in {
                    auth.policy.email_claim,
                    auth.policy.groups_claim,
                    "email_verified",
                }:
                    if field in userinfo:
                        claims[field] = userinfo[field]
            record = auth.session(claims)
        except HTTPException:
            request.session.clear()
            raise
        except (
            httpx.HTTPError,
            httpx2.HTTPError,
            OAuthError,
            JoseError,
            ValueError,
            KeyError,
            TypeError,
        ):
            request.session.clear()
            raise HTTPException(
                401, "OIDC sign-in could not be verified; start again"
            ) from None
        preview_return = request.session.get("preview_return")
        sharing_owner = request.session.get("sharing_owner")
        request.session.clear()
        request.session["identity"] = record
        event("sign_in", category="audit", actor=record["owner"], outcome="accepted")
        target = (
            prefix + "/" + ("?owner=" + quote(sharing_owner) if sharing_owner else "")
        )
        if preview_return:
            sandbox_id, port, path, *app_host = preview_return
            target = f"{prefix}/preview/{sandbox_id}/{port}?path={quote(path, safe='')}"
            if app_host:
                target += "&app_host=" + quote(app_host[0], safe="")
        return RedirectResponse(target, status_code=303)

    @app.post(prefix + "/auth/logout")
    async def logout(request: Request):
        origin(request)
        if not auth.oidc:
            raise HTTPException(404)
        event(
            "sign_out",
            category="audit",
            session_owner=request.session.get("identity", {}).get("owner", ""),
            outcome="accepted",
        )
        request.session.clear()
        return {"status": "signed-out"}

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/readyz")
    def ready():
        drain.require_accepting()
        if app.state.store.metadata is not None:
            app.state.store.metadata.check_schema()
        app.state.store.controls.read()
        return {"status": "ok"}

    @app.get(prefix + "/")
    def page():
        terminal_origin = urlsplit(settings.terminal_url)
        connect_source = (
            (" " + terminal_origin.scheme + "://" + terminal_origin.netloc)
            if terminal_origin.netloc
            else ""
        )
        return HTMLResponse(
            (STATIC / "index.html")
            .read_text(encoding="utf-8")
            .replace("__PORTAL_BASE_PATH__", quote(prefix, safe="/"))
            .replace(
                "__PORTAL_BODY_CLASS__", "embedded" if auth.terminal_credentials else ""
            ),
            headers={
                "Content-Security-Policy": f"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'{connect_source}; frame-ancestors 'self'; object-src 'none'; base-uri 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    if prefix:
        app.add_api_route(prefix, page, methods=["GET"], include_in_schema=False)

    @app.get(prefix + "/assets/{name}")
    def assets(name: str):
        if name not in {
            "portal.js",
            "terminal-runtime.js",
            "portal.css",
            "licenses.txt",
            "caipe-sandbox-logo.png",
        }:
            raise HTTPException(404)
        return FileResponse(
            STATIC / name, headers={"X-Content-Type-Options": "nosniff"}
        )

    @app.get(prefix + "/assets/integrations/{name}")
    def integration_image(name: str):
        import re

        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.(svg|png|webp|jpe?g)", name):
            raise HTTPException(404)
        path = STATIC / "integrations" / name
        if not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})

    @app.get(prefix + "/api/sandboxes")
    async def list_sandboxes(request: Request, owner: str | None = None):
        principal = await current_principal(request)
        actor = principal.owner
        owner = owner or actor
        items = await asyncio.to_thread(app.state.store.shared_list, actor, owner)
        control_policy, _ = await asyncio.to_thread(app.state.store.controls.read)
        observations = await asyncio.to_thread(app.state.store.status_views, items)
        badges = await asyncio.to_thread(
            port_panel.badges, app.state.store, items, principal.owner
        )
        rows = []
        for item, row in zip(items, observations, strict=True):
            row["exposed_ports"] = badges.get(str(item.record.id), [])
            row["disabled_reason"] = disabled(item, control_policy)
            row["disabled"] = bool(row["disabled_reason"])
            row["namespace_locked"] = control_policy.namespaces.get(
                row["namespace_key"], NamespaceControl()
            ).creation_disabled
            grants = shares(item)
            mine = item.owner == actor
            row["can_view_activity"] = mine and principal.role in {"user", "admin"}
            row["can_manage"] = (
                mine and principal.role in {"user", "admin"} and not row["disabled"]
            )
            row["can_shell"] = (
                principal.role in {"user", "admin"}
                and (
                    mine
                    or item.record.scope_owner == actor
                    or grants.get(actor) == "shell"
                )
                and not row["disabled"]
                and item.reference is not None
                and (not item.record.operation or item.record.restart_queued)
            )
            row["can_share"] = (
                item.record.scope_owner == actor
                and principal.role in {"user", "admin"}
                and not row["disabled"]
            )
            row["namespace_shared"] = bool(grants)
            row["sharing"] = grants if row["can_share"] else {}
            rows.append(row)
        namespaces = sorted({row["namespace"] for row in rows})
        return JSONResponse(
            {
                "user_id": actor,
                "role": principal.role,
                "can_manage": principal.role in {"user", "admin"} and owner == actor,
                "creation_disabled_reason": creation_blocked(actor, control_policy),
                "announcement": control_policy.announcement.model_dump()
                if control_policy.announcement
                else None,
                "namespace": namespaces[0]
                if len(namespaces) == 1
                else f"{len(namespaces)} namespaces",
                "namespace_strategy": placement.strategy,
                "namespace_choices": placement.choices,
                "profiles": [public_profile(p) for p in profiles.items.values()],
                "default_profile": settings.default_profile,
                "resource_policy": policy(settings).model_dump(),
                "sandboxes": rows,
                "mcp": public_mcp(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get(prefix + "/api/sandboxes/{sandbox_id}/activity")
    async def sandbox_activity(sandbox_id: UUID, request: Request):
        principal = await current_principal(request)
        principal.require_user()
        store = app.state.store
        record = await asyncio.to_thread(store.metadata.get_sandbox, sandbox_id)
        if not record or record.deleted_at or (
            principal.role != "admin" and record.owner != principal.owner
        ):
            raise HTTPException(404, "Sandbox not found")
        key = str(sandbox_id)
        by_id = await asyncio.to_thread(app.state.activity.summaries, [record])
        data = by_id[key]
        terminals, counts = await asyncio.to_thread(app.state.terminal_activity.summary)
        data["terminal_coverage"] = terminals["coverage"]
        data["active_terminals"] = counts.get(key, 0) if terminals["total"] is not None else None
        data["mcp_enabled"] = mcp_policy.enabled and record.mcp.enabled
        data["partial"] = app.state.activity.incomplete_until > time.time()
        data["ports"] = [
            {"port": p["port"], "mode": p.get("sharing", {}).get("mode", "private"),
             **data["ports"].get(str(p["port"]), {})}
            for p in port_panel.saved_ports(record)
        ]
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @app.get(prefix + "/api/admin/sandboxes")
    async def admin_sandboxes(request: Request, page: Page = Query()):
        principal = await current_principal(request)
        principal.require_admin()
        if not Page.model_fields.keys() & request.query_params.keys():
            items = await asyncio.to_thread(app.state.store.admin_list)
            summary = {}
        else:
            if page.after:
                try:
                    page.anchor()
                except ValueError as exc:
                    raise HTTPException(422, str(exc)) from None
            items, summary = await asyncio.to_thread(app.state.store.admin_page, page, mcp_policy.enabled)
        return await admin_inventory(principal, items, summary)

    @app.post(prefix + "/api/admin/sandboxes/selection")
    async def admin_selection(request: Request, body: Selection):
        origin(request)
        principal = await current_principal(request)
        principal.require_admin()
        ids = list(map(str, body.ids))
        if len(set(ids)) != len(ids):
            raise HTTPException(422, "Select each sandbox only once")
        items, _ = await asyncio.to_thread(app.state.store.admin_page, None, mcp_policy.enabled, ids)
        return await admin_inventory(principal, items, {}, ids)

    async def admin_inventory(principal, items, summary, ids=None):
        control_policy, version = await asyncio.to_thread(app.state.store.controls.read)
        observations = await asyncio.to_thread(app.state.store.status_views, items)
        badges = await asyncio.to_thread(
            port_panel.badges, app.state.store, items, principal.owner, admin=True
        )
        terminals, counts = await asyncio.to_thread(app.state.terminal_activity.summary)
        metrics = {}
        if summary:
            try:
                metrics = await asyncio.to_thread(
                    app.state.activity.summaries, [item.record for item in items]
                )
            except StorageError:
                logging.getLogger(__name__).warning("activity_read_failed")
        rows = []
        for sandbox, row in zip(items, observations, strict=True):
            row["exposed_ports"] = badges.get(str(sandbox.record.id), [])
            if row["exposed_ports"] and not any(
                panel["id"] == "exposedPorts" for panel in row["control_panels"]
            ):
                row["control_panels"].append(port_panel.descriptor)
            row["active_terminals"] = (
                counts.get(str(sandbox.record.id), 0) if terminals["total"] is not None else None
            )
            row["can_view_activity"] = True
            if summary:
                row["activity"] = metrics.get(str(sandbox.record.id))
                if row["activity"] is not None:
                    row["activity"].pop("ports")
                    row["activity"]["partial"] = app.state.activity.incomplete_until > time.time()
            row["provider"] = sandbox.provider
            row["disabled_reason"] = disabled(sandbox, control_policy)
            row["disabled"] = bool(row["disabled_reason"])
            row["namespace_locked"] = control_policy.namespaces.get(
                row["namespace_key"], NamespaceControl()
            ).creation_disabled
            rows.append(row)
        if ids is not None:
            indexed = {row["portal_id"]: row for row in rows}
            return JSONResponse(
                {"sandboxes": [indexed.get(key, {"portal_id": key, "missing": True}) for key in ids],
                 "terminal_activity": terminals},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            {
                **summary,
                "restarts": [restarts.summary(batch) for batch in
                             await asyncio.to_thread(app.state.store.metadata.restarts.recent)],
                "user_id": principal.owner,
                "role": principal.role,
                "can_manage": False,
                "controls": {
                    **control_policy.model_dump(),
                    "resource_version": version,
                },
                "mcp": public_mcp(),
                "announcement": control_policy.announcement.model_dump()
                if control_policy.announcement
                else None,
                "namespace": "All namespaces",
                "namespace_strategy": placement.strategy,
                "namespace_choices": placement.choices,
                "providers": [
                    {
                        "key": provider.key,
                        "title": getattr(provider, "title", provider.key),
                        "badge_id": getattr(provider, "badge_id", None),
                    }
                    for provider in registered()
                ],
                "profiles": [public_profile(p) for p in profiles.items.values()],
                "default_profile": settings.default_profile,
                "resource_policy": policy(settings).model_dump(),
                "sandboxes": rows,
                "terminal_activity": terminals,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def administrator(request):
        origin(request)
        principal = await current_principal(request)
        principal.require_admin()
        return principal.owner

    async def restart_actor(request, admin):
        drain.require_accepting()
        return await administrator(request) if admin else await mutate(request)

    @app.post(prefix + "/api/restarts/review")
    async def restart_review(request: Request, body: restarts.Review, admin: bool = False):
        actor = await restart_actor(request, admin)
        targets = await asyncio.to_thread(restarts.review, app.state.store, body, actor, admin)
        skipped = {t["id"]: t["skip"] for t in targets if "skip" in t}
        targets = [t for t in targets if "skip" not in t]
        terminals, counts = await asyncio.to_thread(app.state.terminal_activity.summary)
        return {
            **({"skipped": skipped} if skipped else {}),
            **({"updates": [{"summary": t["update"]["summary"], "changes": t.get("changes"),
                             "replacement": t["update"]["replacement"]} for t in targets]}
               if body.action == "update" else {}),
            "proofs": [t["proof"] for t in targets],
            "deadline": int(time.time()) + restarts.START_WINDOW,
            "active_terminals": sum(counts.get(t["id"], 0) for t in targets)
            if terminals["coverage"] == "complete" else None,
        }

    @app.post(prefix + "/api/restarts", status_code=202)
    async def restart(request: Request, body: restarts.Confirm, admin: bool = False):
        actor = await restart_actor(request, admin)
        return await asyncio.to_thread(restarts.submit, app.state.store, body, actor, admin)

    @app.post(prefix + "/api/admin/restarts/{request_id}/cancel")
    async def stop_restarts(request: Request, request_id: UUID):
        actor = await administrator(request)
        records = app.state.store.metadata.restarts
        await asyncio.to_thread(records.cancel, request_id)
        batch = await asyncio.to_thread(records.get, request_id)
        restarts.audit(batch, "stop_remaining", actor=actor)
        return restarts.summary(batch)

    @app.get(prefix + "/api/namespaces")
    async def namespace_choices(request: Request):
        actor = await identity(request, write=True)
        return JSONResponse(
            {
                "namespaces": await asyncio.to_thread(
                    app.state.store.namespace_access.list, actor
                )
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.put(prefix + "/api/admin/namespaces/{key}")
    async def namespace_lock(key: str, request: Request, body: NamespaceUpdate):
        actor = await administrator(request)
        version = await asyncio.to_thread(
            app.state.store.namespace_access.save, key, body, actor
        )
        event(
            "namespace_lock_changed",
            category="audit",
            namespace_key=key,
            locked=body.locked,
            outcome="saved",
        )
        return {"resource_version": version}

    @app.put(prefix + "/api/admin/controls")
    async def global_controls(request: Request, body: GlobalUpdate):
        actor = await administrator(request)

        def save():
            policy, version = app.state.store.controls.save(body, actor)
            event(
                "global_controls_changed",
                category="audit",
                creation_disabled=body.creation_disabled,
                sandboxes_disabled=body.sandboxes_disabled,
                user_controls_count=len(body.users),
                revision=version,
                outcome="saved",
            )
            try:
                failures = app.state.store.reconcile_controls()
            except (ApiException, HTTPException):
                raise HTTPException(
                    503,
                    "Restrictions were saved, but suspension could not be checked. The portal will retry; inspect controller health before assuming workloads have stopped.",
                ) from None
            return {
                "controls": {**policy.model_dump(), "resource_version": version},
                "suspension_failures": failures,
            }

        result = await asyncio.to_thread(save)
        return result

    @app.put(prefix + "/api/admin/sandboxes/{name}/control")
    async def sandbox_controls(
        name: str,
        request: Request,
        body: SandboxUpdate,
        namespace: str = Query(min_length=1),
        uid: str = Query(min_length=1),
    ):
        actor = await administrator(request)
        sandbox = await asyncio.to_thread(
            app.state.store.admin_control, name, namespace, uid, body, actor
        )
        event(
            "sandbox_control_changed",
            category="audit",
            sandbox_id=str(sandbox.record.id),
            namespace=namespace,
            provider=sandbox.record.provider,
            disabled=body.disabled,
            mode=body.operating_mode,
            notice_changed=body.notice is not None,
            outcome="saved",
        )
        return view(sandbox)

    async def user_target(request, name):
        actor = await mutate(request)
        sandbox = await asyncio.to_thread(app.state.store.get, name, actor)
        await asyncio.to_thread(app.state.store.check_access, sandbox)
        return actor

    @app.delete(prefix + "/api/admin/sandboxes/{name}", status_code=202)
    async def admin_delete(
        name: str,
        request: Request,
        namespace: str = Query(min_length=1),
        uid: str = Query(min_length=1),
        revision: str | None = None,
    ):
        origin(request)
        principal = await current_principal(request)
        principal.require_admin()
        result = await asyncio.to_thread(
            app.state.store.admin_delete, name, namespace, uid, revision
        )
        event(
            "sandbox_delete_requested",
            category="audit",
            namespace=namespace,
            native_id=uid,
            outcome="accepted",
        )
        return result

    async def terminal_target(connection, name, owner, namespace):
        principal = await current_principal(connection)
        principal.require_user()
        if connection.url.path.startswith(prefix + "/api/admin/"):
            principal.require_admin()
            if not namespace:
                raise HTTPException(422, "Sandbox namespace is required")
            target = await asyncio.to_thread(
                app.state.store.admin_execution, name, namespace
            )
        else:
            target = await asyncio.to_thread(
                app.state.store.execution, name, principal.owner, owner
            )
        return principal.owner, target

    def terminal_binding(connection, name, owner, namespace, helper, target):
        admin = connection.url.path.startswith(prefix + "/api/admin/")
        return {
            "name": name,
            "owner": None if admin else owner,
            "namespace": namespace,
            "helper": helper,
            "admin": admin,
            "scope": target.scope,
            "uid": target.sandbox_uid,
        }

    @app.post(prefix + "/api/admin/sandboxes/{name}/terminal-credentials")
    @app.post(prefix + "/api/sandboxes/{name}/terminal-credentials")
    async def terminal_credentials(
        request: Request,
        name: str,
        owner: str | None = None,
        namespace: str | None = None,
        helper: str | None = Query(
            default=None, max_length=40, pattern=r"^[a-z][a-z0-9-]*$"
        ),
    ):
        if not auth.terminal_credentials:
            raise HTTPException(404)
        origin(request)
        drain.require_accepting()
        _, target = await terminal_target(request, name, owner, namespace)
        binding = terminal_binding(request, name, owner, namespace, helper, target)
        return JSONResponse(
            auth.terminal_credentials.issue(request.state.terminal_identity, binding),
            headers={"Cache-Control": "no-store"},
        )

    @app.post(prefix + "/api/sandboxes", status_code=201)
    async def create_sandbox(request: Request, body: CreateSandbox | None = None):
        owner = await mutate(request)
        body = body or CreateSandbox()
        return view(
            await asyncio.to_thread(
                app.state.store.create,
                owner,
                body.title,
                body.request_id,
                body.resources,
                body.profile,
                body.profile_revision,
                body.namespace_strategy,
                body.namespace,
                body.integrations,
                body.profile_overrides,
            )
        )

    @app.get(prefix + "/api/profiles")
    async def list_profiles(request: Request):
        await identity(request)
        return JSONResponse(
            {
                "default": settings.default_profile,
                "profiles": [public_profile(p) for p in profiles.items.values()],
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get(prefix + "/api/admin/profiles")
    async def admin_profiles(request: Request):
        principal = await current_principal(request)
        principal.require_admin()
        items = await asyncio.to_thread(app.state.store.admin_list)
        return JSONResponse(
            {
                "source": "deployment/GitOps",
                "default": settings.default_profile,
                "namespace": placement.model_dump(),
                "profiles": [
                    {
                        **public_profile(p),
                        "definition": profile_fields.profile_document(p, include_admin=True),
                        "sandboxes": [
                            {
                                "id": sandbox.name,
                                "namespace": sandbox.scope,
                                "revision": snapshot["revision"],
                            }
                            for sandbox in items
                            if (snapshot := applied(sandbox)) and snapshot["id"] == p.id
                        ],
                    }
                    for p in profiles.items.values()
                ],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def change_profile(name, request, body, *, sync=False):
        owner = await mutate(request)
        sandbox = await asyncio.to_thread(app.state.store.get, name, owner)
        revision = await asyncio.to_thread(app.state.store.save_profile, sandbox, body, sync=sync)
        return {"revision": revision}

    @app.put(prefix + "/api/sandboxes/{name}/profile-options")
    async def save_profile_options(name: str, request: Request, body: ProfileChange):
        return await change_profile(name, request, body)

    @app.post(prefix + "/api/sandboxes/{name}/profile-sync")
    async def sync_profile(name: str, request: Request, body: ProfileChange):
        return await change_profile(name, request, body, sync=True)

    @app.post(prefix + "/api/sandboxes/{sandbox_id}/update", status_code=202)
    async def update_sandbox(sandbox_id: UUID, request: Request, body: ConfirmProfileUpdate):
        if not body.requires_replacement:
            change = ProfileChange(uid=body.uid, revision=body.revision, profile_revision=body.profile_revision)
            return await change_profile(str(sandbox_id), request, change, sync=True)
        actor = await mutate(request)
        sandbox = await asyncio.to_thread(
            app.state.store.replace_profile_workload, sandbox_id, actor, uid=body.uid,
            revision=body.revision, profile_revision=body.profile_revision,
            target_image=body.target_image, owner_update=True,
        )
        return view(sandbox)

    @app.put(prefix + "/api/sandboxes/{sandbox_id}/scheduled-update")
    async def schedule_update(sandbox_id: UUID, request: Request, body: scheduled_updates.Request):
        actor = await mutate(request)
        return await asyncio.to_thread(
            scheduled_updates.schedule, app.state.store, sandbox_id, actor, body
        )

    @app.delete(prefix + "/api/sandboxes/{sandbox_id}/scheduled-update")
    async def cancel_update(sandbox_id: UUID, request: Request, body: scheduled_updates.Cancel):
        actor = await mutate(request)
        return await asyncio.to_thread(
            scheduled_updates.cancel, app.state.store, sandbox_id, actor, body
        )

    @app.get(prefix + "/api/sandboxes/{name}/configuration")
    async def sandbox_configuration(
        name: str, request: Request, owner: str | None = None
    ):
        principal = await current_principal(request)
        actor = principal.owner
        sandbox = await asyncio.to_thread(
            app.state.store.shared_get, name, actor, owner or actor
        )
        data = await asyncio.to_thread(app.state.store.configuration, sandbox, principal.owner)
        data["can_edit_profile"] = actor == sandbox.owner and principal.role in {"user","admin"} and not sandbox.record.operation
        data["can_sync"] = (
            data["can_sync"]
            and actor == sandbox.owner
            and principal.role in {"user", "admin"}
        )
        return JSONResponse(
            data,
            headers={"Cache-Control": "no-store"},
        )

    @app.get(prefix + "/api/admin/sandboxes/{name}/configuration")
    async def admin_configuration(name: str, request: Request, namespace: str):
        principal = await current_principal(request)
        principal.require_admin()
        sandbox = await asyncio.to_thread(app.state.store.admin_get, name, namespace)
        return JSONResponse(
            await asyncio.to_thread(app.state.store.configuration, sandbox, principal.owner),
            headers={"Cache-Control": "no-store"},
        )

    async def inspect_admin_workspace(name, request, namespace, uid, kind, filename):
        principal = await current_principal(request)
        principal.require_admin()
        if (kind is None) != (filename is None):
            raise HTTPException(422, "Supply both kind and filename to inspect a file")
        body = {"action": "inspect"} if kind is None else {
            "action": "read", "kind": kind, "name": filename,
        }
        drain.require_accepting()
        store = app.state.store
        sandbox = await asyncio.to_thread(store.admin_get, name, namespace)
        with span("admin_workspace_inspection", category="audit", actor=principal.owner,
                  sandbox_id=str(sandbox.record.id), workspace_action=body["action"]):
            target = await asyncio.to_thread(
                resolve_workspace_target, store, sandbox, principal.owner, uid, admin=True
            )
            result = await asyncio.to_thread(app.state.workspace.run, target, body)
            event("admin_workspace_inspected", outcome="confirmed")
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.get(prefix + "/api/admin/sandboxes/{name}/workspace")
    async def admin_workspace(
        name: str, request: Request, namespace: str, uid: str = Query(min_length=1),
        kind: WorkspaceKind | None = None, filename: WorkspaceFilename | None = None,
    ):
        return await inspect_admin_workspace(name, request, namespace, uid, kind, filename)

    @app.post(prefix + "/api/admin/sandboxes/{name}/workspace/read")
    async def admin_workspace_file(name: str, request: Request, namespace: str,
                                   body: WorkspaceFileRead, uid: str = Query(min_length=1)):
        origin(request)
        return await inspect_admin_workspace(name, request, namespace, uid, body.kind, body.name)

    async def workspace_target(name, request, uid, owner, write=False):
        drain.require_accepting()
        actor = await mutate(request) if write else await identity(request, write=True)
        sandbox = await asyncio.to_thread(
            app.state.store.shared_get, name, actor, owner or actor, True
        )
        return await asyncio.to_thread(
            resolve_workspace_target, app.state.store, sandbox, actor, uid
        )

    @app.get(prefix + "/api/sandboxes/{name}/workspace")
    async def workspace_state(
        name: str,
        request: Request,
        uid: str = Query(min_length=1),
        owner: str | None = None,
    ):
        target = await workspace_target(name, request, uid, owner)
        result = await asyncio.to_thread(
            app.state.workspace.run, target, {"action": "inspect"}
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post(prefix + "/api/sandboxes/{name}/workspace")
    async def workspace_update(
        name: str,
        request: Request,
        body: WorkspaceRequest,
        uid: str = Query(min_length=1),
        owner: str | None = None,
    ):
        target = await workspace_target(name, request, uid, owner, True)
        result = await asyncio.to_thread(
            app.state.workspace.run, target, body.model_dump(exclude_none=True)
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.put(prefix + "/api/sandboxes/{name}/sharing")
    async def sharing(name: str, request: Request, body: Sharing):
        owner = await mutate(request)
        sandbox = await asyncio.to_thread(
            app.state.store.sharing, name, owner, body.members, body.revision
        )
        return {
            "members": shares(sandbox),
            "namespace": sandbox.scope,
            "scope": "namespace",
        }

    @app.put(prefix + "/api/sandboxes/{name}/resources")
    async def configure(name: str, request: Request, body: Allocation):
        owner = await user_target(request, name)
        return view(
            await asyncio.to_thread(app.state.store.configure, name, owner, body)
        )

    @app.get(prefix + "/preview/{sandbox_id}/{port}")
    async def open_preview(
        request: Request, sandbox_id: UUID, port: int, path: str = "/", app_host: str | None = None
    ):
        if not previews.platform.enabled or not 1 <= port <= 65535:
            raise HTTPException(404, "Preview unavailable")
        path = destination(path)
        if app_host is not None:
            current_route = await asyncio.to_thread(previews.route, app_host, app.state.store)
            if current_route != (sandbox_id, port):
                raise HTTPException(404, "App unavailable")
        try:
            principal = await current_principal(request)
        except HTTPException as exc:
            if not auth.oidc or exc.status_code != 401:
                raise
            return await start_oidc(request, preview=[sandbox_id.hex, port, path, *([app_host] if app_host else [])])
        expires = (
            request.state.terminal_identity
            if auth.hosted
            else request.session["identity"]
        )["expires"]
        grant = await asyncio.to_thread(
            previews.issue,
            app.state.store,
            str(sandbox_id),
            principal.owner,
            port,
            expires,
            path,
            host=app_host,
        )
        return handoff_page(grant)

    @app.post(
        prefix + "/api/sandboxes/{name}/integrations/exposedPorts/ports/{port}/launch"
    )
    async def launch_preview(name: str, port: int, request: Request):
        owner = await user_target(request, name)
        if not previews.platform.enabled:
            raise HTTPException(404, "Previews are disabled")
        identity = (
            request.state.terminal_identity
            if auth.hosted
            else request.session["identity"]
        )
        launch = await asyncio.to_thread(
            previews.issue, app.state.store, name, owner, port, identity["expires"]
        )
        return JSONResponse(launch, headers={"Cache-Control": "no-store"})

    @app.post(prefix + "/api/sandboxes/{name}/integrations/exposedPorts/ports/{port}/draft")
    async def draft_app_url(name: str, port: int, request: Request, namespace: str | None = None, custom_name: str | None = None, route: str = "@shared"):
        store = app.state.store
        if namespace is not None:
            actor = await administrator(request)
            sandbox = await asyncio.to_thread(store.admin_get, name, namespace)
        else:
            actor = await user_target(request, name)
            sandbox = await asyncio.to_thread(store.get, name, actor)
        candidate = await asyncio.to_thread(previews.draft, store.metadata, sandbox.record, actor, port, custom_name, route)
        return JSONResponse(candidate, headers={"Cache-Control": "no-store"})

    @app.get(prefix + "/api/sandboxes/{name}/integrations/{panel}")
    async def integration_panel(
        name: str, panel: str, request: Request, owner: str | None = None
    ):
        principal = await current_principal(request)
        sandbox = await asyncio.to_thread(
            app.state.store.shared_get, name, principal.owner, owner or principal.owner
        )
        result = await asyncio.to_thread(
            app.state.store.integration_panel, sandbox, panel
        )
        if panel == "exposedPorts":
            result = port_panel.for_viewer(result, sandbox.owner, principal.owner)
        result["can_edit"] = (
            principal.role == "admin" and sandbox.owner == principal.owner
            if result.get("admin_only")
            else principal.role in {"user", "admin"}
            and sandbox.owner == principal.owner
        )
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.put(prefix + "/api/sandboxes/{name}/integrations/{panel}")
    async def update_integration(
        name: str, panel: str, request: Request, body: IntegrationUpdate
    ):
        actor = await user_target(request, name)
        principal = await current_principal(request)
        sandbox = await asyncio.to_thread(app.state.store.get, name, actor)
        result = await asyncio.to_thread(
            app.state.store.update_integration,
            sandbox,
            panel,
            body,
            actor,
            admin=principal.role == "admin",
        )
        return view(result)

    @app.get(prefix + "/api/admin/sandboxes/{name}/integrations/{panel}")
    async def admin_integration_panel(
        name: str, panel: str, request: Request, namespace: str
    ):
        principal = await current_principal(request)
        principal.require_admin()
        sandbox = await asyncio.to_thread(app.state.store.admin_get, name, namespace)
        result = await asyncio.to_thread(
            app.state.store.integration_panel, sandbox, panel, admin=True
        )
        result["can_edit"] = True
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.put(prefix + "/api/admin/sandboxes/{name}/integrations/{panel}")
    async def admin_update_integration(
        name: str, panel: str, request: Request, body: IntegrationUpdate, namespace: str
    ):
        actor = await administrator(request)
        sandbox = await asyncio.to_thread(app.state.store.admin_get, name, namespace)
        result = await asyncio.to_thread(
            app.state.store.update_integration, sandbox, panel, body, actor, admin=True
        )
        return view(result)

    @app.post(prefix + "/api/sandboxes/{name}/suspend")
    async def suspend(name: str, request: Request):
        owner = await user_target(request, name)
        return view(
            await asyncio.to_thread(app.state.store.mode, name, owner, "Suspended")
        )

    @app.post(prefix + "/api/sandboxes/{name}/resume")
    async def resume(name: str, request: Request):
        owner = await user_target(request, name)
        return view(
            await asyncio.to_thread(app.state.store.mode, name, owner, "Running")
        )

    @app.post(prefix + "/api/sandboxes/{name}/retry")
    async def retry_operation(name: str, request: Request, operation_id: UUID | None = None):
        owner = await mutate(request)
        return view(await asyncio.to_thread(app.state.store.retry, name, owner, operation_id))

    @app.post(prefix + "/api/sandboxes/{name}/sync")
    async def sync_configuration(name: str, request: Request, body: SyncConfiguration):
        owner = await mutate(request)
        return view(
            await asyncio.to_thread(
                app.state.store.sync, name, owner, body.uid, body.revision
            )
        )

    @app.post(prefix + "/api/admin/sandboxes/{name}/sync")
    async def admin_sync_configuration(
        name: str, request: Request, body: SyncConfiguration, namespace: str
    ):
        await administrator(request)
        result = await asyncio.to_thread(
            app.state.store.admin_sync, name, namespace, body.uid, body.revision
        )
        event(
            "configuration_sync_requested",
            category="audit",
            sandbox_id=str(result.record.id),
            namespace=namespace,
            provider=result.record.provider,
            outcome="applied",
        )
        return view(result)

    @app.post(prefix + "/api/admin/sandboxes/{name}/retry")
    async def admin_retry_operation(
        name: str, request: Request, namespace: str, uid: str, operation_id: UUID | None = None
    ):
        await administrator(request)
        return view(
            await asyncio.to_thread(app.state.store.admin_retry, name, namespace, uid, operation_id)
        )

    @app.delete(prefix + "/api/sandboxes/{name}", status_code=202)
    async def delete(name: str, request: Request):
        owner = await user_target(request, name)
        return await asyncio.to_thread(app.state.store.delete, name, owner)

    @app.get(prefix + "/api/sandboxes/{name}/tools")
    async def tool_status(
        name: str, request: Request, owner: str | None = None, fresh: bool = False
    ):
        drain.require_accepting()
        actor = await identity(request, write=True)
        target = await asyncio.to_thread(app.state.store.execution, name, actor, owner)
        sandbox = await asyncio.to_thread(
            app.state.store.shared_get, name, actor, owner or actor, True
        )
        snapshot = applied(sandbox)
        probes = (
            [
                Helper.model_validate(h)
                for h in snapshot["definition"]["helpers"]
                if h.get("status")
            ]
            if snapshot
            else []
        )
        result = await asyncio.to_thread(
            app.state.tools.status,
            target,
            fresh=fresh,
            helpers=probes,
        )
        return JSONResponse({"tools": result}, headers={"Cache-Control": "no-store"})

    @app.websocket(prefix + "/api/admin/sandboxes/{name}/terminal")
    @app.websocket(prefix + "/api/sandboxes/{name}/terminal")
    async def terminal(
        ws: WebSocket,
        name: str,
        owner: str | None = None,
        namespace: str | None = None,
        helper: str | None = Query(
            default=None, max_length=40, pattern=r"^[a-z][a-z0-9-]*$"
        ),
    ):
        try:
            origin(ws, allow_cross_site=bool(auth.terminal_credentials))
        except HTTPException:
            event(
                "terminal_access_denied",
                category="audit",
                outcome="denied",
                code="origin",
            )
            await ws.close(code=1008)
            return
        await ws.accept()
        remaining = drain.remaining()
        if remaining is not None:
            await warn_restart(ws, remaining)
            await ws.close(code=1012)
            return
        request_id = getattr(ws.state, "request_id", str(uuid4()))
        connected_at = time.monotonic()
        stage = "authorization"
        conn = None
        session = TerminalDrain()
        watcher = asyncio.create_task(session.watch(drain, ws, asyncio.current_task()))
        logger = logging.getLogger("uvicorn.error")

        async def report(code, message):
            logger.warning(
                "terminal_error id=%s stage=%s code=%s sandbox=%s",
                request_id,
                stage,
                code,
                name,
                extra={
                    "event_fields": {
                        "request_id": request_id,
                        "stage": stage,
                        "code": code,
                        "sandbox": name,
                        "outcome": "error",
                        "category": "audit",
                    }
                },
            )
            try:
                await ws.send_bytes(
                    json.dumps(
                        {
                            "type": "error",
                            "code": code,
                            "stage": stage,
                            "message": message,
                            "request_id": request_id,
                        }
                    ).encode()
                )
            except (WebSocketDisconnect, RuntimeError, OSError):
                pass

        try:
            drain.require_accepting()
            if auth.terminal_credentials:
                await auth.terminal_credentials.accept(ws)
            actor, target = await asyncio.wait_for(
                terminal_target(ws, name, owner, namespace), TERMINAL_CONNECT_SECONDS
            )
            if auth.terminal_credentials:
                auth.terminal_credentials.check(
                    ws, terminal_binding(ws, name, owner, namespace, helper, target)
                )
            admin_terminal = ws.url.path.startswith(prefix + "/api/admin/")
            if admin_terminal:
                logger.info(
                    "admin_action=terminal actor=%s namespace=%s sandbox=%s",
                    actor,
                    target.scope,
                    name,
                )
            if admin_terminal:
                sandbox = await asyncio.to_thread(
                    app.state.store.admin_get, name, namespace
                )
            else:
                sandbox = await asyncio.to_thread(
                    app.state.store.shared_get, name, actor, owner or actor, True
                )
            entry = applied_helper(sandbox, helper) if helper else None
            snapshot = applied(sandbox)
            if entry:
                command = ["/bin/sh", "-c", entry.script]
            elif target.default_command and not snapshot:
                command = list(target.default_command)
            else:
                default_shell = ["/bin/sh", "-i"]
                if snapshot:
                    terminal = snapshot["definition"].get("terminal", {})
                    default_shell = snapshot.get("overrides", {}).get(
                        "/terminal/command", terminal.get("command", default_shell)
                    )
                command = ["env", "TERM=xterm-256color", "COLORTERM=truecolor", *default_shell]

            def attach():
                drain.require_accepting()
                return connect_execution(
                    target,
                    command,
                    stdin=True,
                    tty=True,
                    timeout=TERMINAL_CONNECT_SECONDS,
                )

            stage = "exec"
            with span(
                "terminal.attach",
                tracer=telemetry.tracer,
                request_id=request_id,
                sandbox_id=str(sandbox.record.id),
                namespace=target.scope,
                provider=sandbox.record.provider,
            ):
                conn = await attach_exec(
                    attach, TERMINAL_CONNECT_SECONDS, run=app.state.terminal_io.run
                )
                drain.require_accepting()
                await ws.send_bytes(b'{"type":"ready"}')
                session.active = True
                app.state.terminal_activity.attach(str(sandbox.record.id))
                app.state.activity.record(sandbox.record.id, "terminal", actor=actor)
                logger.info(
                    "terminal_ready id=%s namespace=%s sandbox=%s",
                    request_id,
                    target.scope,
                    name,
                    extra={
                        "event_fields": {
                            "request_id": request_id,
                            "sandbox_id": str(sandbox.record.id),
                            "namespace": target.scope,
                            "provider": sandbox.record.provider,
                            "category": "audit",
                            "outcome": "attached",
                        }
                    },
                )
            stage = "stream"

            def poll_output():
                conn.update(timeout=0.02)
                return conn.read_all()

            async def output():
                while conn.is_open():
                    text = await app.state.terminal_io.run(poll_output)
                    if text:
                        await ws.send_text(text)
                    await asyncio.sleep(0 if text else 0.01)

            async def input():
                while conn.is_open():
                    message = json.loads(await ws.receive_text())
                    if message.get("type") == "input" and isinstance(
                        message.get("data"), str
                    ):
                        await app.state.terminal_io.run(
                            conn.write_stdin, message["data"][:65536]
                        )
                    elif message.get("type") == "resize":
                        cols = max(10, min(500, int(message["cols"])))
                        rows = max(5, min(200, int(message["rows"])))
                        await app.state.terminal_io.run(
                            conn.write_channel,
                            4,
                            json.dumps({"Width": cols, "Height": rows}),
                        )

            async def revalidate():
                while conn.is_open():
                    await asyncio.sleep(min(AUTH_RECHECK_SECONDS, 5))
                    current_actor, _pod = await terminal_target(
                        ws, name, owner, namespace
                    )
                    if current_actor != actor:
                        raise HTTPException(403, "Terminal identity changed")
                    if auth.terminal_credentials:
                        auth.terminal_credentials.check(
                            ws,
                            terminal_binding(ws, name, owner, namespace, helper, _pod),
                        )

            tasks = [
                asyncio.create_task(output()),
                asyncio.create_task(input()),
                asyncio.create_task(revalidate()),
            ]
            try:
                _done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for task in pending:
                    task.cancel()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        raise result
                if entry and not conn.is_open():
                    await ws.send_bytes(
                        json.dumps(
                            {"type": "complete", "exit_code": conn.returncode}
                        ).encode()
                    )
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            if not session.restarting:
                raise
        except TimeoutError:
            await report(
                "server-timeout",
                f"Server timed out during {stage} after {TERMINAL_CONNECT_SECONDS} seconds.",
            )
        except HTTPException as exc:
            await report(f"http-{exc.status_code}", str(exc.detail))
        except StorageError:
            await report(
                "metadata-unavailable",
                "Portal metadata is unavailable; reconnect when access can be checked",
            )
        except ApiException as exc:
            await report(
                "kubernetes-api",
                f"Kubernetes API rejected terminal setup (HTTP {exc.status}). Check sandbox readiness and exec permissions.",
            )
        except WebSocketDisconnect:
            pass
        except (WebSocketException, OSError):
            await report(
                "exec-transport",
                "Connection to the sandbox execution transport failed. Check the runtime service and network connectivity.",
            )
        except (ValueError, KeyError, TypeError):
            await report(
                "terminal-protocol",
                "The terminal received an invalid message or connection state.",
            )
        finally:
            watcher.cancel()
            if session.active:
                app.state.terminal_activity.detach(str(sandbox.record.id))
                event(
                    "terminal_disconnected",
                    category="audit",
                    request_id=request_id,
                    sandbox_id=str(sandbox.record.id),
                    namespace=target.scope,
                    provider=sandbox.record.provider,
                    outcome="disconnected",
                    duration_ms=round((time.monotonic() - connected_at) * 1000, 2),
                    restarting=session.restarting,
                )
            if conn:
                # Close the socket even when WebSocket disconnect cancels this task.
                conn.close()
            try:
                await ws.close(
                    code=1012
                    if session.restarting or drain.remaining() is not None
                    else 1000
                )
            except (
                TimeoutError,
                RuntimeError,
                OSError,
                WebSocketDisconnect,
            ):
                pass

    @app.put(prefix + "/api/sandboxes/{sandbox_id}/mcp")
    async def configure_mcp(sandbox_id: UUID, body: MCPUpdate, request: Request):
        origin(request)
        drain.require_accepting()
        principal = await current_principal(request)
        principal.require_user()
        if body.mcp.enabled and not mcp_policy.enabled:
            raise HTTPException(409, "MCP is disabled by the platform operator")
        saved = await asyncio.to_thread(
            app.state.store.configure_mcp,
            str(sandbox_id),
            principal.owner,
            body.mcp,
            body.revision,
            admin=principal.role == "admin",
        )
        event(
            "sandbox_mcp_updated",
            category="audit",
            actor=principal.owner,
            sandbox_id=str(sandbox_id),
            enabled=body.mcp.enabled,
        )
        return JSONResponse(
            {**saved, "connection": public_mcp()}, headers={"Cache-Control": "no-store"}
        )

    if mcp_service:
        resource = urlsplit(mcp_policy.resource_url)

        @app.api_route(
            "/.well-known/oauth-protected-resource" + resource.path,
            methods=["GET", "HEAD"],
        )
        async def mcp_metadata():
            return JSONResponse(
                {
                    "resource": mcp_policy.resource_url,
                    "authorization_servers": [mcp_policy.issuer],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": mcp_policy.required_scopes,
                },
                headers={"Cache-Control": "public, max-age=300"},
            )

        @app.post(prefix + "/api/mcp-session/{action}")
        async def mcp_peer(
            action: Literal["read", "cancel"], body: MCPPeerRequest, request: Request
        ):
            from .mcp.auth import principal
            from .mcp.sessions import ToolFailure

            identity = {
                "sandbox_id": str(body.sandbox_id),
                "session_id": body.session_id,
            }
            header = request.headers.get("authorization", "").split()
            token = (
                await mcp_service.verifier.verify_token(header[1])
                if len(header) == 2 and header[0].lower() == "bearer"
                else None
            )
            resource = urlsplit(mcp_policy.resource_url)
            challenge = f'Bearer resource_metadata="{resource.scheme}://{resource.netloc}/.well-known/oauth-protected-resource{resource.path}"'
            if token is None:
                return JSONResponse(
                    {**identity, "code": "AUTH_REQUIRED"},
                    status_code=401,
                    headers={"WWW-Authenticate": challenge},
                )
            if not set(mcp_policy.required_scopes).issubset(token.scopes):
                return JSONResponse(
                    {**identity, "code": "INSUFFICIENT_SCOPE"},
                    status_code=403,
                    headers={
                        "WWW-Authenticate": challenge
                        + f', scope="{" ".join(mcp_policy.required_scopes)}"'
                    },
                )
            actor = principal(token)
            try:
                actor.require_user()
                await asyncio.to_thread(
                    app.state.store.mcp_sandbox,
                    str(body.sandbox_id),
                    actor.owner,
                    shell=True,
                )
                data = await mcp_service.follow(
                    actor,
                    token,
                    str(body.sandbox_id),
                    body.session_id,
                    action,
                    {"cursor": body.cursor, "wait_ms": body.wait_ms},
                    local_only=True,
                )
            except ToolFailure as exc:
                data = {**exc.result, **identity, "is_error": True}
            except HTTPException:
                data = {
                    **identity,
                    "code": "SANDBOX_UNAVAILABLE",
                    "message": "This sandbox/session is unavailable through MCP.",
                    "next_action": "Check your access and MCP enablement for this same sandbox.",
                    "is_error": True,
                }
            return JSONResponse(data, headers={"Cache-Control": "no-store"})

        app.mount("/", mcp_service.http_app)

    return app
