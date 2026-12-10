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

    def draft(self, record, actor, port):
        domain = self.platform.sharedRouting.domain
        if (
            not domain
            or not profile.supports_sandbox(record)
            or port not in self.platform.ports(profile.options(record))
        ):
            raise HTTPException(422, "Shared route is unavailable for this port")
        host = fresh_hostname(domain)
        token = self.signer.dumps(["draft", str(record.id), actor, port, host])
        return {"url": f"https://{host}/", "token": token}

    def draft_hostname(self, token, record, actor, port):
        try:
            kind, sandbox, owner, number, host = self.signer.loads(token, max_age=900)
            if [kind, sandbox, owner, number] != [
                "draft",
                str(record.id),
                actor,
                port,
            ] or host.partition(".")[2] != self.platform.sharedRouting.domain:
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
                404 if host and host.startswith("app-") else 403,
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
            or record.operation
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

    def target(self, store, token, host):
        sandbox_id, port = self.route(host, store)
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
        return target, port, entry["revision"]

    def route(self, host, store=None):
        label, _, domain = host.partition(".")
        if (
            self.platform.enabled
            and domain == self.platform.sharedRouting.domain
            and re.fullmatch(r"app-[a-z2-7]{26}", label)
        ):
            target = store.metadata.lookup_app_route(host) if store else None
            if target:
                return target
            raise HTTPException(404, "App unavailable")
        match = re.fullmatch(r"s-([a-f0-9]{32})-p([1-9][0-9]{0,4})", label)
        if (
            not match
            or domain not in {route.domain for route in self.platform.routes.values()}
            or int(match[2]) > 65535
        ):
            raise HTTPException(404, "Preview unavailable")
        return UUID(hex=match[1]), int(match[2])
