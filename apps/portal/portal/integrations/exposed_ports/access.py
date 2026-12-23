"""Short-lived, single-use portal-to-preview authentication handoff."""

import base64
import hashlib
import re
import secrets
import time
from uuid import UUID

from fastapi import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer

from . import profile
from .sharing import sharing

COOKIE = "__Host-caipe-preview"
LAUNCH_PATH = "/.caipe/launch"


def fresh_hostname(domain):
    label = (
        base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=").lower()
    )
    return f"app-{label}.{domain}"


class SignInRequired(HTTPException):
    def __init__(self):
        super().__init__(403, "Open this preview from the sandbox portal")


def destination(path):
    if (
        len(path) > 1200
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or not path.isascii()
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
        or path.split("?", 1)[0] == LAUNCH_PATH
    ):
        raise HTTPException(400, "Invalid preview destination")
    return path


class Access:
    def __init__(self, settings):
        self.platform = profile.Platform.model_validate_json(settings.exposed_ports)
        self.platform.validate_origin(settings.origin)
        if self.platform.enabled and (
            len(settings.session_secret.encode()) < 32
            or settings.auth_mode not in {"caipe", "oidc"}
        ):
            raise ValueError(
                "Enabled exposedPorts require CAIPE or OIDC auth and a session Secret of 32 bytes or more"
            )
        self.signer = URLSafeTimedSerializer(
            settings.session_secret,
            salt="sandbox-preview-v1",
            signer_kwargs={"digest_method": hashlib.sha256},
        )

    def draft(self, metadata, record, actor, port, name=None, route=profile.SHARED):
        choice = (
            self.platform.sharedRouting
            if route == profile.SHARED
            else self.platform.routes.get(route)
        )
        domain = choice.domain if choice else ""
        if (
            not domain
            or not profile.supports_sandbox(record)
            or port not in self.platform.ports(profile.options(record))
        ):
            raise HTTPException(422, "Shared route is unavailable for this port")
        if name is None and (
            route == profile.SHARED or self.platform.customNames.enabled
        ):
            host = fresh_hostname(domain)
        elif name is not None:
            host = self.platform.customNames.hostname(name, domain)
            if metadata.app_hostname_claimed(host):
                raise HTTPException(409, "App URL already claimed or retired. Choose a new name or generate another link.")
        else:
            raise HTTPException(422, "Choose an available lowercase DNS label")

        token = self.signer.dumps(["draft", str(record.id), actor, port, host, route])
        return {"url": f"https://{host}/", "token": token}

    def draft_hostname(self, token, record, actor, port, route=profile.SHARED):
        try:
            claims = self.signer.loads(token, max_age=900)
            if not isinstance(claims, list):
                raise ValueError
            # Original drafts were issued exclusively for the shared route.
            if len(claims) == 5:
                claims.append(profile.SHARED)
            kind, sandbox, owner, number, host, selected = claims
            choice = (
                self.platform.sharedRouting
                if route == profile.SHARED
                else self.platform.routes.get(route)
            )
            label, _, domain = host.partition(".")
            if (
                [kind, sandbox, owner, number, selected]
                != ["draft", str(record.id), actor, port, route]
                or not choice
                or domain != choice.domain
                or not (
                    self.platform.customNames.permits(label)
                    or (
                        (route == profile.SHARED or self.platform.customNames.enabled)
                        and re.fullmatch(r"app-[a-z2-7]{26}", label)
                    )
                )
            ):
                raise ValueError
            return host
        except (BadData, TypeError, ValueError):
            raise HTTPException(
                409, "App URL draft expired or changed. Generate a new link."
            ) from None

    def resolve(self, store, sandbox_id, visitor, port, revision=None, *, host=None):
        try:
            sandbox_uuid = UUID(str(sandbox_id))
        except ValueError:
            record = store.metadata.find_sandbox(str(sandbox_id), owner=visitor)
        else:
            record = store.metadata.get_sandbox(sandbox_uuid)
        if not record or record.deleted_at:
            raise HTTPException(404, "Preview unavailable")
        entry = store.metadata.exposed_port_entries(record.id, port).get(str(port))
        if not entry or not entry["desired"]["enabled"]:
            raise HTTPException(403, "The port is no longer exposed")
        route = self.platform.selected(entry)
        if route is None or (
            host is not None and host != profile.hostname(record, route, port, entry)
        ):
            raise HTTPException(
                404 if host and not host.startswith("s-") else 403,
                "Preview route is unavailable",
            )
        if not sharing(entry).allows(visitor, record.owner):
            if visitor is None:
                raise SignInRequired()
            raise HTTPException(403, "You do not have access to this application")
        if revision is not None and revision != entry["revision"]:
            raise SignInRequired()
        sandbox = store.check_access(store.get(str(record.id), record.owner))
        if (
            not self.platform.enabled
            or not profile.supports_sandbox(record)
            or sandbox.state != "Running"
            or record.requested_mode != "running"
            or (record.operation and not record.restart_queued)
            or not sandbox.reference
            or port not in self.platform.ports(profile.options(record))
        ):
            raise HTTPException(403, "Preview access is unavailable")
        return sandbox, entry

    def issue(self, store, name, visitor, port, expires, path="/", host=None):
        sandbox, entry = self.resolve(store, name, visitor, port, host=host)
        record = sandbox.record
        host = profile.hostname(record, self.platform.selected(entry), port, entry)
        if not host:
            raise HTTPException(404, "App route unavailable")
        nonce = secrets.token_urlsafe(32)
        token = self.signer.dumps(
            {
                "kind": "launch",
                "port": port,
                "workload": store._backend(record).preview_target(sandbox).identity,
                "nonce": nonce,
                "id": str(record.id),
                "owner": visitor,
                "rev": entry["revision"],
                "host": host,
                "exp": min(expires, time.time() + self.platform.sessionSeconds),
                "path": destination(path),
            }
        )
        if not store.metadata.preview_launch(
            record.id, entry["revision"], self.digest(nonce)
        ):
            raise HTTPException(409, "Exposure changed")
        return {"action": f"https://{host}{LAUNCH_PATH}", "ticket": token}

    @staticmethod
    def digest(nonce):
        return hashlib.sha256(nonce.encode()).hexdigest()

    def claims(self, token, host, kind, store=None):
        try:
            c = self.signer.loads(
                token or "",
                max_age=30 if kind == "launch" else self.platform.sessionSeconds,
            )
            if (
                not self.platform.enabled
                or c["kind"] != kind
                or c["exp"] <= time.time()
                or c["host"] != host
                or self.route(host, store) != (UUID(c["id"]), c["port"])
            ):
                raise ValueError
            return c
        except (BadData, ValueError, KeyError, TypeError):
            raise SignInRequired() from None

    def redeem(self, store, token, host):
        claims = self.claims(token, host, "launch", store)
        self.resolve(
            store,
            claims["id"],
            claims["owner"],
            claims["port"],
            claims["rev"],
            host=host,
        )
        digest = self.digest(claims.pop("nonce"))
        if not store.metadata.preview_launch(
            claims["id"], claims["rev"], digest, redeem=True
        ):
            raise HTTPException(403, "Open a fresh preview from the sandbox portal")
        path = claims.pop("path", "/")
        return (
            self.signer.dumps({**claims, "kind": "session"}),
            path,
            max(0, int(claims["exp"] - time.time())),
        )

    def target(self, store, token, host, *, app_listener=None, expected=None):
        sandbox_id, port = self.route(host, store, app_listener=app_listener)
        if expected is not None and (sandbox_id, port) != expected:
            raise HTTPException(403, "Application route changed")
        try:
            claims = self.claims(token, host, "session", store)
            sandbox, entry = self.resolve(
                store, sandbox_id, claims["owner"], port, claims["rev"], host=host
            )
        except SignInRequired:
            claims = None
            sandbox, entry = self.resolve(store, sandbox_id, None, port, host=host)
        target = store._backend(sandbox.record).preview_target(sandbox)
        if claims and claims["workload"] != target.identity:
            raise SignInRequired()
        return target, port, entry["revision"], claims["exp"] if claims else None

    def route(self, host, store=None, *, app_listener=None):
        label, _, domain = host.partition(".")
        ingress_domains = {route.domain for route in self.platform.routes.values()}
        shared_domain = self.platform.sharedRouting.domain
        generated = re.fullmatch(r"app-[a-z2-7]{26}", label)
        if (
            self.platform.enabled
            and domain
            and len(host) <= 253
            and (generated or self.platform.customNames.permits(label))
        ):
            if (
                domain not in ingress_domains
                and domain != shared_domain
                or app_listener is True
                and domain != shared_domain
                or app_listener is False
                and domain not in ingress_domains
            ):
                raise HTTPException(404, "App unavailable")
            target = store.metadata.lookup_app_route(host) if store else None
            if target:
                if (
                    app_listener is not None
                    and domain == shared_domain
                    and domain in ingress_domains
                ):
                    entry = store.metadata.exposed_port_entries(*target).get(
                        str(target[1])
                    )
                    if not entry or app_listener != (
                        entry["desired"].get("route") == "shared"
                    ):
                        raise HTTPException(404, "App unavailable")
                return target
            raise HTTPException(404, "App unavailable")
        match = re.fullmatch(r"s-([a-f0-9]{32})-p([1-9][0-9]{0,4})", label)
        if (
            app_listener is True
            or not match
            or domain not in {route.domain for route in self.platform.routes.values()}
            or int(match[2]) > 65535
        ):
            raise HTTPException(404, "Preview unavailable")
        return UUID(hex=match[1]), int(match[2])
