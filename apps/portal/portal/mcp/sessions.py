"""MCP command receipts backed by shared metadata and sandbox-local output."""

import asyncio
import hashlib
import ipaddress
import logging
import time
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException
from itsdangerous import BadData, URLSafeTimedSerializer

from ..storage import Conflict
from ..telemetry import event
from . import transport


class ToolFailure(Exception):
    def __init__(self, code, message, next_action, **fields):
        self.result = {
            "code": code,
            "message": message,
            "next_action": next_action,
            "retryable": False,
            **fields,
        }


class Sessions:
    def __init__(self, settings, policy, store, drain):
        self.policy, self.store, self.drain = policy, store, drain
        self.records = store.metadata.executions
        self.instance = settings.pod_uid or str(uuid4())
        self.signer = URLSafeTimedSerializer(
            settings.session_secret,
            salt="sandbox-mcp-execution-v1",
            signer_kwargs={"digest_method": hashlib.sha256},
        )
        self.stopping = asyncio.Event()
        self.io = asyncio.Semaphore(policy.max_sessions)
        self.worker = asyncio.create_task(self.watch())

    def decode(self, handle):
        try:
            record = self.signer.loads(
                handle,
                max_age=self.policy.max_timeout_seconds
                + self.policy.retention_seconds
                + 30,
            )
            if isinstance(record, dict) and set(record) == {"execution"}:
                if str(UUID(record["execution"])) != record["execution"]:
                    raise ValueError()
                return record
            if set(record) != {"instance", "address", "key"} or any(
                not isinstance(v, str) for v in record.values()
            ):
                raise ValueError()
            if record["address"]:
                ipaddress.ip_address(record["address"])
            return record
        except (BadData, ValueError, TypeError, KeyError):
            raise ToolFailure(
                "SESSION_UNAVAILABLE",
                "This execution session is invalid or expired.",
                "Check the same sandbox before starting another command; a lost session does not prove the command stopped.",
            ) from None

    async def forward(self, record, handle, sandbox_id, action, body, token):
        if not record["address"]:
            raise ToolFailure(
                "SESSION_LOST",
                "This execution belongs to another unavailable portal process.",
                "Inspect the same sandbox before rerunning anything.",
                execution_state="unknown",
            )
        address = ipaddress.ip_address(record["address"])
        host = f"[{address}]" if address.version == 6 else str(address)
        # Only a server-signed handle can choose the peer; callers cannot supply URLs.
        url = f"http://{host}:8000{body.pop('_path')}/api/mcp-session/{action}"
        try:
            async with httpx.AsyncClient(
                timeout=30, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.post(
                    url,
                    headers={"Authorization": "Bearer " + token},
                    json={"sandbox_id": sandbox_id, "session_id": handle, **body},
                )
            response.raise_for_status()
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise ToolFailure(
                "SESSION_UNREACHABLE",
                "The replica holding this live session could not be reached.",
                "Retry reading the same session. Do not launch the command again; its outcome is unconfirmed.",
                retryable=True,
                execution_state="unknown",
            ) from None

    def bound_target(self, row):
        target = self.store.mcp_control_target(row["sandbox_id"])
        if target.sandbox_uid != row["native_uid"] or list(target.key) != row["target"]:
            raise WrongWorkload
        return target

    def audit(self, row, outcome, code=None):
        event(
            "mcp_execution",
            category="audit",
            actor=row["actor"],
            sandbox_id=row["sandbox_id"],
            session_id=row["id"],
            client_id=row["client_id"],
            action="run_command",
            outcome=outcome,
            exit_code=code,
            duration_ms=max(0, round((time.time() - row["started"]) * 1000)),
        )

    def observed(self, row, reply, *, workload_replaced=False):
        if (
            reply.state == "unknown"
            and not workload_replaced
            and row["state"] == "starting"
            and time.time() < row["deadline"] + 20
        ):
            # A committed reservation can precede guest launch or its acknowledgement.
            return
        if row["state"] != reply.state and self.records.observe(
            row["id"], reply.state, reply.exit_code, self.policy.retention_seconds
        ):
            if reply.state != "running":
                self.audit(row, reply.state, reply.exit_code)

    def reconcile(self, row):
        expired = row["slot"] is None
        cleaned = False
        try:
            if expired:
                transport.request(self.bound_target(row), "forget", row["id"])
                cleaned = True
                return
            try:
                self.store.mcp_sandbox(row["sandbox_id"], row["actor"], shell=True)
            except HTTPException as exc:
                if exc.status_code not in (403, 404):
                    raise
                self.records.cancel(row["id"])
            current = self.records.get(row["id"])
            if current is None or current["slot"] is None:
                return
            action = (
                "cancel"
                if current["cancel_requested"] or time.time() > current["deadline"] + 3
                else "status"
            )
            reply = transport.request(self.bound_target(current), action, row["id"])
            if reply.state == "running" and time.time() > current["deadline"] + 30:
                reply = transport.Reply(state="unknown")
            self.observed(current, reply)
        except WrongWorkload:
            cleaned = True
            if not expired:
                self.observed(
                    row, transport.Reply(state="unknown"), workload_replaced=True
                )
        except Exception:
            if not expired and time.time() > row["deadline"] + 30:
                self.observed(row, transport.Reply(state="unknown"))
            logging.getLogger(__name__).warning(
                "mcp_execution_check_unavailable execution_id=%s", row["id"]
            )
        finally:
            if expired:
                if cleaned or time.time() > row["expires_at"] + 86400:
                    self.records.forget(row["id"])
            else:
                self.records.reschedule(row["id"])

    async def watch(self):
        while not self.stopping.is_set():
            try:
                rows = await asyncio.to_thread(
                    self.records.claim, min(self.policy.max_sessions, 4)
                )
                if rows:
                    await asyncio.gather(
                        *(asyncio.to_thread(self.reconcile, row) for row in rows)
                    )
                    continue
            except Exception:
                logging.getLogger(__name__).warning(
                    "mcp_execution_discovery_unavailable"
                )
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=0.5)
            except TimeoutError:
                pass

    async def start(
        self,
        actor,
        subject,
        sandbox_id,
        command,
        cwd,
        stdin,
        timeout_seconds,
        *,
        client_id="",
    ):
        self.drain.require_accepting()
        sandbox = await asyncio.to_thread(
            self.store.mcp_sandbox, sandbox_id, actor, shell=True
        )
        target = await asyncio.to_thread(
            self.store.execution, sandbox_id, actor, sandbox.owner
        )
        key = str(uuid4())
        fields = dict(
            id=key,
            sandbox_id=sandbox_id,
            actor=actor,
            subject=subject,
            client_id=client_id,
            title=sandbox.title,
            native_uid=target.sandbox_uid,
            target=list(target.key),
            origin=self.instance,
        )
        try:
            row = await asyncio.to_thread(
                self.records.reserve, fields, self.policy.max_sessions, timeout_seconds
            )
        except Conflict:
            row = None
        if row is None:
            raise ToolFailure(
                "CAPACITY_EXCEEDED",
                "MCP session capacity is full; this command did not start.",
                "Wait for another command to finish.",
                execution_state="not_started",
                retryable=True,
            )
        self.audit(row, "starting")
        async with self.io:
            try:
                await asyncio.to_thread(
                    self.store.mcp_sandbox, sandbox_id, actor, shell=True
                )
                target = await asyncio.to_thread(self.bound_target, row)
                current = await asyncio.to_thread(self.records.get, key)
                deadline = row["deadline"] + 1  # Stored deadlines have whole-second precision.
                remaining = min(timeout_seconds, deadline - time.time())
                if current is None or current["cancel_requested"] or remaining <= 0:
                    raise ToolFailure(
                        "EXECUTION_NOT_STARTED",
                        "Authorization or deadline changed before dispatch.",
                        "Check the sandbox and current shell permissions.",
                        execution_state="not_started",
                    )
            except Exception:
                # The launch has not reached the provider yet and is safe to discard.
                await asyncio.to_thread(self.records.discard_reservation, key)
                raise
            try:
                reply = await asyncio.to_thread(
                    transport.request,
                    target,
                    "start",
                    key,
                    dict(
                        command=dict(
                            command=command,
                            cwd=cwd,
                            stdin=stdin or "",
                            timeout_seconds=remaining,
                        ),
                        limit=self.policy.output_bytes,
                        deadline=deadline,
                        retention=self.policy.retention_seconds,
                        source=transport.GUEST,
                        runner=transport.RUNNER,
                    ),
                )
                await asyncio.to_thread(self.observed, row, reply)
            except Exception:
                # The request may have reached the sandbox. Never replay the dispatch.
                raise ToolFailure(
                    "EXECUTION_UNCONFIRMED",
                    "Launch acknowledgement unavailable.",
                    "Read this session and inspect the sandbox before repeating the command.",
                    session_id=self.handle(row),
                    execution_state="unknown",
                ) from None
        return row

    def handle(self, row):
        return self.signer.dumps({"execution": row["id"]})

    def authorized(self, row):
        self.store.mcp_sandbox(row["sandbox_id"], row["actor"], shell=True)

    def lookup(self, key, actor, subject, sandbox_id):
        row = self.records.get(key)
        if (
            row is None
            or (row["expires_at"] is not None and time.time() >= row["expires_at"])
            or (row["actor"], row["subject"], row["sandbox_id"])
            != (actor, subject, sandbox_id)
        ):
            raise ToolFailure(
                "SESSION_UNAVAILABLE",
                "This execution is unavailable or expired.",
                "Use the IDs returned by your own run_command call.",
            )
        return row

    def inspect(self, row, handle, action, cursor):
        self.authorized(row)
        current = self.records.get(row["id"])
        if current is None or (
            current["expires_at"] is not None and time.time() >= current["expires_at"]
        ):
            raise ToolFailure(
                "SESSION_EXPIRED",
                "The execution record expired.",
                "Inspect the sandbox before repeating any command.",
            )
        if action == "cancel" and current["slot"] is not None:
            self.records.cancel(row["id"])
        try:
            target = self.bound_target(row)
            reply = transport.request(target, action, row["id"], {"cursor": cursor})
        except WrongWorkload:
            reply = transport.Reply(state="unknown", output_available=False)
        except (HTTPException, OSError, ValueError):
            if current["slot"] is not None:
                raise ToolFailure(
                    "SESSION_UNREACHABLE",
                    "The sandbox execution could not be reached.",
                    "Retry the same session.",
                    retryable=True,
                )
            reply = transport.Reply(state="unknown", output_available=False)
        self.authorized(row)
        if reply.invalid_cursor:
            raise ToolFailure(
                "INVALID_CURSOR",
                "Output cursor is ahead of this session.",
                "Use next_cursor from the previous result.",
            )
        if current["slot"] is not None:
            self.observed(current, reply)
        latest = self.records.get(row["id"])
        if latest is None:
            raise ToolFailure(
                "SESSION_EXPIRED",
                "The execution record expired.",
                "Inspect the sandbox before repeating the command.",
            )
        state = latest["state"]
        if reply.state == "unknown" and state == "starting":
            state = "unknown"
        return dict(
            sandbox_id=row["sandbox_id"],
            display_name=row["title"],
            session_id=handle,
            state=state,
            stdout=reply.stdout,
            stderr=reply.stderr,
            exit_code=latest["exit_code"],
            next_cursor=reply.next_cursor
            if reply.output_available and action == "read"
            else cursor,
            has_more=reply.has_more,
            truncated=reply.truncated,
            cancel_requested=latest["cancel_requested"],
            output_available=reply.output_available,
            output_retention_seconds=self.policy.retention_seconds,
            next_action=(
                "Execution state unknown. Check the sandbox and validate the result before running this command again."
                if state == "unknown"
                else "Output unavailable. Inspect the sandbox for the command result."
                if not reply.output_available
                else "The command exited. Check exit_code and output."
                if state == "completed"
                else "Read this session with next_cursor. Do not rerun the command."
            ),
        )

    async def follow(self, row, handle, action, cursor=0, wait=0, *, foreground=False):
        deadline = time.monotonic() + wait
        while True:
            async with self.io:
                data = await asyncio.to_thread(
                    self.inspect, row, handle, action, cursor
                )
            if (
                action == "cancel"
                or data["state"] not in {"running", "starting"}
                or time.monotonic() >= deadline
                or (not foreground and data["next_cursor"] > cursor)
            ):
                return data
            await asyncio.sleep(0.15)

    async def close(self):
        self.stopping.set()
        await self.worker


class WrongWorkload(Exception):
    """The provider now resolves this sandbox to a different workload incarnation."""
