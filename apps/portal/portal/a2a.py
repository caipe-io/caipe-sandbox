"""Forward an authenticated unary A2A request to an approved sandbox listener."""

import asyncio
import base64
import json
import time
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import OIDCPolicy
from .execution import connect
from .mcp.auth import TokenVerifier, principal
from .telemetry import bind, event


REQUEST_LIMIT = 256 * 1024
RESPONSE_LIMIT = 2 * 1024 * 1024
FRAME_LIMIT = 4 * ((RESPONSE_LIMIT + 2) // 3) + 128

# Only a port from operator configuration is passed on argv. The request is
# framed separately on stdin so callers cannot change the command or its target.
RELAY = r"""
import base64
import http.client
import json
import signal
import sys

port, timeout, request_limit, response_limit = map(int, sys.argv[1:])
signal.alarm(timeout)
encoded = sys.stdin.buffer.readline(4 * ((request_limit + 2) // 3) + 2)
if not encoded.endswith(b"\n"):
    sys.exit(1)
body = base64.b64decode(encoded.rstrip(b"\n"), validate=True)
if len(body) > request_limit:
    sys.exit(1)
connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
try:
    connection.request("POST", "/", body=body, headers={
        "Content-Type": "application/json", "Accept": "application/json",
    })
    response = connection.getresponse()
    result = response.read(response_limit + 1)
    if len(result) > response_limit:
        sys.exit(1)
    print(json.dumps([response.status, base64.b64encode(result).decode()]), flush=True)
finally:
    connection.close()
"""


class A2APolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(default=False, strict=True)
    resource_url: str = ""
    issuer: str = ""
    jwks_url: str = ""
    algorithms: tuple[str, ...] = ("RS256",)
    identity: OIDCPolicy = Field(default_factory=lambda: OIDCPolicy(default_role="user"))
    allowed_profiles: list[str] = Field(default_factory=list)
    listeners: dict[str, int] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=120, ge=1, le=300)
    max_inflight: int = Field(default=8, ge=1, le=32)

    @model_validator(mode="after")
    def validate_policy(self):
        if not self.enabled:
            return self
        for value in (self.resource_url, self.issuer, self.jwks_url):
            url = urlsplit(value)
            if (
                not url.hostname or url.username is not None or url.query or url.fragment
                or any(c.isspace() for c in value) or url.port == 0
                or (url.scheme != "https" and not (
                    url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
                ))
            ):
                raise ValueError("A2A URLs must use HTTPS or loopback HTTP")
        if not self.algorithms or set(self.algorithms) - {"RS256", "ES256", "EdDSA"}:
            raise ValueError("A2A requires an allowed asymmetric JWT signature algorithm")
        if not self.allowed_profiles or not self.listeners or any(
            not 1024 <= port <= 65535 for port in self.listeners.values()
        ):
            raise ValueError("A2A requires approved profiles and listener ports (1024–65535)")
        return self

    def validate_settings(self, settings):
        if self.enabled and urlsplit(self.resource_url).path != settings.base_path + "/api/a2a":
            raise ValueError("A2A resource_url path must match base_path + /api/a2a")


def forward(target, port, body, timeout):
    deadline = time.monotonic() + timeout
    command = [
        "python3", "-c", RELAY, str(port), str(timeout),
        str(REQUEST_LIMIT), str(RESPONSE_LIMIT),
    ]
    execution = connect(
        target, command, timeout=min(15, timeout),
    )
    try:
        execution.write_stdin(base64.b64encode(body).decode() + "\n")
        frame = ""
        while "\n" not in frame:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HTTPException(504, "Sandbox A2A listener timed out")
            execution.update(timeout=min(remaining, 0.25))
            frame += execution.read_stdout(timeout=0)
            execution.read_stderr(timeout=0)
            if len(frame) > FRAME_LIMIT or ("\n" not in frame and not execution.is_open()):
                raise HTTPException(502, "Sandbox A2A listener returned no usable response")
        status, payload = json.loads(frame.split("\n", 1)[0])
        result = base64.b64decode(payload, validate=True)
        if type(status) is not int or not 200 <= status <= 599 or len(result) > RESPONSE_LIMIT:
            raise ValueError("Invalid sandbox A2A response")
        json.loads(result)
        return status, result
    except (ValueError, TypeError, OSError, RecursionError):
        raise HTTPException(502, "Invalid response from the sandbox A2A listener") from None
    finally:
        execution.close()


class A2ARelay:
    def __init__(self, policy):
        self.policy = policy
        self.verifier = TokenVerifier(policy)
        self.capacity = asyncio.Semaphore(policy.max_inflight)

    async def close(self):
        await self.verifier.close()

    async def delegate(self, request: Request, sandbox_id: UUID, listener: str):
        authorization = request.headers.get("authorization", "").split()
        token = None
        if len(authorization) == 2 and authorization[0].lower() == "bearer":
            token = await self.verifier.verify_token(authorization[1])
        if token is None:
            raise HTTPException(
                401, "A2A access token required", headers={"WWW-Authenticate": "Bearer"}
            )
        if "sandbox:a2a" not in token.scopes:
            raise HTTPException(403, "Missing sandbox:a2a scope")
        actor = principal(token)
        actor.require_user()
        bind(actor=actor.owner, actor_role=actor.role, client_id=token.client_id)
        request.state.actor = actor.owner
        request.app.state.drain.require_accepting()
        port = self.policy.listeners.get(listener)
        if port is None:
            raise HTTPException(404, "A2A listener not found")
        content_type = request.headers.get("content-type", "").partition(";")[0]
        if content_type.strip().lower() != "application/json":
            raise HTTPException(415, "A2A requires JSON-RPC over application/json")

        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > REQUEST_LIMIT:
                raise HTTPException(413, "A2A request is too large")
            body.extend(part)
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            message = None
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or message.get("method") != "SendMessage"
        ):
            raise HTTPException(400, "Expected one A2A JSON-RPC SendMessage request")

        if self.capacity.locked():
            raise HTTPException(429, "A2A relay is at capacity")
        async with self.capacity:
            target = await asyncio.to_thread(
                request.app.state.store.a2a_execution,
                str(sandbox_id), actor.owner, self.policy.allowed_profiles,
            )
            event("a2a_delegate", category="audit", sandbox_id=str(sandbox_id), listener=listener)
            work = asyncio.create_task(asyncio.to_thread(
                forward, target, port, bytes(body), self.policy.timeout_seconds,
            ))
            try:
                status, result = await asyncio.shield(work)
            except asyncio.CancelledError:
                await asyncio.gather(work, return_exceptions=True)
                raise
        return Response(
            result, status, media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )
