"""One reviewed restart path for owners, administrators and ordered selections."""

import hashlib
import json
import time
from uuid import UUID, uuid5

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .coordination import claim
from .storage import Conflict, StorageError
from .storage.restarts import DONE
from .telemetry import event

# A deadline only limits new disruptions. In-flight recovery has its own timeout.
START_WINDOW = 3600
RECOVERY_TIMEOUT = 900
MESSAGES = {
    "queued": "Restart queued",
    "stopping": "Stopping the sandbox and preserving the workspace",
    "starting": "Starting with the saved configuration",
    "verifying": "Checking readiness and the original workspace",
    "failed": "Restart interrupted. Check the workspace and retry recovery.",
}


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: UUID
    uid: str = Field(min_length=1, max_length=512)
    revision: int = Field(ge=1, strict=True)


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(min_length=1, max_length=50)


class Confirm(Review):
    request_id: UUID
    proofs: list[str] = Field(min_length=1, max_length=50)
    deadline: int


def audit(batch, outcome, sandbox_id=None, *, actor=None):
    event("sandbox_restart", category="audit", action="restart", outcome=outcome,
          actor=actor or batch["actor"], operation_id=batch["id"], sandbox_id=sandbox_id)


def summary(batch):
    return {
        "id": batch["id"], "state": batch["state"], "actor": batch["actor"],
        "created": batch["created"],
        "targets": [{k: t[k] for k in ("id", "title", "phase")} for t in batch["targets"]],
    }


def workspace(backend, reference):
    inspect = getattr(backend, "restart_workspace", None)
    if not inspect:
        raise HTTPException(409, "Provider cannot verify the workspace for restart")
    return hashlib.sha256(json.dumps(inspect(reference)).encode()).hexdigest()


def inspect_target(store, target, actor, admin):
    record = store._record(str(target.id), owner=None if admin else actor)
    if (not record.binding or record.binding.key != target.uid or record.revision != target.revision
            or record.requested_mode != "running" or record.operation):
        raise Conflict("Sandbox changed or is busy. Review the restart again.")
    sandbox = store.check_access(store._observe(record))
    if store.profile_update_blocker(sandbox):
        raise Conflict("Wait for a stable running sandbox before restarting")
    backend = store._backend(record)
    proof = workspace(backend, sandbox.reference)
    if not backend.restart_ready(sandbox.reference):
        raise Conflict("Wait for the sandbox workload to be ready")
    return {**target.model_dump(mode="json"), "title": record.title, "proof": proof, "phase": "queued"}


def review(store, body, actor, admin):
    if not store.settings.reconcile_interval_seconds:
        raise Conflict("Restart requires automatic reconciliation")
    if len({t.id for t in body.targets}) != len(body.targets):
        raise Conflict("Select each sandbox only once")
    if not admin and len(body.targets) != 1:
        raise HTTPException(403, "Only administrators can restart a selection")
    return list(store.observers.map(lambda t: inspect_target(store, t, actor, admin), body.targets))


def submit(store, body, actor, admin):
    records = store.metadata.restarts
    previous = records.get(body.request_id)
    if previous:
        targets = [{k: t[k] for k in ("id", "uid", "revision")} for t in previous["targets"]]
        if (previous["actor"] != actor or previous["admin"] != admin
                or targets != body.model_dump(mode="json")["targets"]
                or [t["proof"] for t in previous["targets"]] != body.proofs
                or previous["targets"][0]["deadline"] != body.deadline):
            raise Conflict("Restart request ID already used")
        return summary(previous)
    targets = review(store, body, actor, admin)
    if [t["proof"] for t in targets] != body.proofs or not time.time() < body.deadline <= time.time() + START_WINDOW:
        raise Conflict("Restart review expired or the workspace changed. Review again.")
    for target in targets:
        target["deadline"] = body.deadline
    records.reserve(body.request_id, actor, admin, targets)
    batch = records.get(body.request_id)
    for target in targets:
        audit(batch, "approved", target["id"])
    return summary(batch)


def release_disabled(store, record):
    """Allow restriction enforcement even for a queued or interrupted restart."""
    with claim(store.metadata, f"sandbox/{record.id}",
               seconds=store.settings.operation_lease_seconds, required=False) as guard:
        if not guard:
            return
        try:
            store._check_operation_access(record)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            store.metadata.restarts.advance(record, guard.lease, "failed")


def retry(store, record, guard):
    # A retry may recover service, but never issue another stop.
    if record.operation.state != "needs_attention":
        raise Conflict("Restart already in progress")
    guard.check()
    store._check_operation_access(record)
    store.metadata.restarts.advance(record, guard.lease, "starting")
    return store._observe(store.metadata.get_sandbox(record.id))


def reconcile(store, *, admins, stopping=lambda: False):
    for batch in store.metadata.restarts.recent(active=True):
        if stopping():
            break
        target = next(t for t in batch["targets"] if t["phase"] not in DONE)
        try:
            with claim(store.metadata, "sandbox/" + target["id"],
                       seconds=store.settings.operation_lease_seconds, required=False) as guard:
                if guard:
                    step(store, batch, target, guard, admins)
        except StorageError:
            # A different replica, cancellation or a control write may have won.
            audit(batch, "checkpoint_conflict", target["id"])


def step(store, batch, target, guard, admins):
    record = store.metadata.get_sandbox(UUID(target["id"]))
    op = record.operation if record else None
    phase = target["phase"]
    if (not op or op.kind != "restart" or op.parameters["batch"] != batch["id"]
            or op.parameters["phase"] != phase):
        return

    def advance(next_phase, **kwargs):
        guard.check()
        store.metadata.restarts.advance(record, guard.lease, next_phase, **kwargs)
        audit(batch, next_phase, target["id"])

    def check():
        guard.check()
        store._check_operation_access(record)

    try:
        check()
        if phase == "queued":
            if (time.time() >= target["deadline"] or record.revision != target["revision"] + 1
                    or (batch["admin"] and batch["actor"].lower() not in admins)):
                raise HTTPException(409, "Restart approval changed")
        elif time.time() >= target["started"] + RECOVERY_TIMEOUT:
            raise HTTPException(409, "Timed out waiting for the sandbox")
        backend = store._backend(record)
        sandbox = store._observe(record)
        if not sandbox.reference or sandbox.deleting or sandbox.uid != target["uid"]:
            raise HTTPException(409, "Cannot verify sandbox identity")
        ref = sandbox.reference
        if workspace(backend, ref) != target["proof"]:
            raise HTTPException(409, "Original workspace identity changed")
        state = store._provider_status(sandbox, sandbox.view())["state"]
        if phase == "queued":
            if state != "Running" or not backend.restart_ready(ref) or backend.drift(record.provider_manifest, ref):
                raise HTTPException(409, "Sandbox changed since review")
            advance("stopping")
            return

        def mode(value):
            check()
            key = uuid5(op.request_id, value)
            getattr(backend, "restart_mode", backend.mode)(ref, value, request_id=key)

        if phase == "stopping":
            if state == "Running":
                if (backend.drift(record.provider_manifest, ref) or
                        (batch["admin"] and batch["actor"].lower() not in admins)):
                    raise HTTPException(409, "Restart approval changed")
                mode("Suspended")
            elif state == "Suspended":
                try:
                    store.require_stopped(sandbox)
                except HTTPException as exc:
                    if exc.status_code == 409:
                        return
                    raise
                advance("starting")
            elif state != "Suspending":
                raise HTTPException(409, "Cannot confirm safe suspension")
        elif phase == "starting":
            if state == "Suspended":
                store.require_stopped(sandbox)
                if verify := getattr(backend, "verify_resume", None):
                    verify(ref, record.profile_snapshot)
                mode("Running")
            advance("verifying")
        elif state == "Running":
            if not backend.restart_ready(ref):
                return
            if backend.drift(record.provider_manifest, ref):
                raise HTTPException(409, "Configuration changed during restart")
            if verify := getattr(backend, "verify_resume", None):
                verify(ref, record.profile_snapshot)
            advance("completed")
        elif state in {"Error", "Deleted", "Deleting"}:
            raise HTTPException(409, "Sandbox failed to start")
    except HTTPException as exc:
        if exc.status_code >= 500 and phase != "queued":
            return
        # Never resume a restricted VM. Release its reservation so controls can suspend it.
        advance("failed", error=MESSAGES["failed"], retain=phase != "queued" and exc.status_code != 403)
