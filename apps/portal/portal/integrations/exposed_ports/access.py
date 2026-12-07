"""Short-lived, single-use portal-to-preview authentication handoff."""

import hashlib
import secrets
import time
from uuid import UUID

from fastapi import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer

from . import profile

COOKIE = "__Host-caipe-preview"
LAUNCH_PATH = "/.caipe/launch"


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

    def resolve(self, store, sandbox_id, owner, port, revision=None):
        sandbox = store.check_access(store.get(str(sandbox_id), owner))
        record = sandbox.record
        if (
            not self.platform.enabled
            or not profile.supports_sandbox(record)
            or sandbox.state != "Running"
            or record.requested_mode != "running"
            or record.operation
            or not sandbox.reference
            or record.owner != owner
        ):
            raise HTTPException(403, "Preview access is unavailable")
        entry = store.metadata.attachments(record.id, "exposedPorts", port).get(
            str(port)
        )
        if (
            not entry
            or (revision and entry["revision"] != revision)
            or not entry["desired"]["enabled"]
            or port not in self.platform.ports(profile.options(record))
        ):
            raise HTTPException(403, "The port is no longer exposed")
        return sandbox, entry

    def issue(self, store, name, owner, port, expires):
        sandbox, entry = self.resolve(store, name, owner, port)
        record = sandbox.record
        host = profile.hostname(record, self.platform, port)
        nonce = secrets.token_urlsafe(32)
        token = self.signer.dumps(
            {
                "kind": "launch",
                "port": port,
                "workload": store._backend(record).preview_target(sandbox).identity,
                "nonce": nonce,
                "id": str(record.id),
                "owner": owner,
                "rev": entry["revision"],
                "host": host,
                "exp": min(expires, time.time() + 300),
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

    def claims(self, token, host, kind):
        try:
            c = self.signer.loads(token or "", max_age=30 if kind == "launch" else 300)
            if (
                not self.platform.enabled
                or c["kind"] != kind
                or c["exp"] <= time.time()
                or c["host"] != host
                or host != f"s-{UUID(c['id']).hex}-p{c['port']}.{self.platform.domain}"
            ):
                raise ValueError
            return c
        except (BadData, ValueError, KeyError, TypeError):
            raise HTTPException(
                403, "Open this preview from the sandbox portal"
            ) from None

    def redeem(self, store, token, host):
        claims = self.claims(token, host, "launch")
        self.resolve(
            store, claims["id"], claims["owner"], claims["port"], claims["rev"]
        )
        digest = self.digest(claims.pop("nonce"))
        if not store.metadata.preview_launch(
            claims["id"], claims["rev"], digest, redeem=True
        ):
            raise HTTPException(403, "Open a fresh preview from the sandbox portal")
        return self.signer.dumps({**claims, "kind": "session"})

    def target(self, store, token, host):
        claims = self.claims(token, host, "session")
        sandbox, _ = self.resolve(
            store, claims["id"], claims["owner"], claims["port"], claims["rev"]
        )
        backend = store._backend(sandbox.record)
        target = backend.preview_target(sandbox)
        if claims["workload"] != target.identity:
            raise HTTPException(403, "Workload replaced; open a fresh preview")
        return target, claims["port"]
