"""One reviewed restart path for owners, administrators and ordered selections."""

import hashlib
import json
import time
from typing import Literal
from uuid import UUID, uuid5

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import scheduled_updates
from .coordination import claim
from .storage import Conflict, StorageError
from .storage.restarts import DONE
from .telemetry import event

# A deadline only limits new disruptions. In-flight recovery has its own timeout.
START_WINDOW = 3600
RECOVERY_TIMEOUT = 900
LABELS = {"restart": "Restart", "update": "Update", "suspend": "Suspend", "resume": "Resume"}
MESSAGES = {
    "queued": "Restart queued",
    "applying": "Applying settings before restart",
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
    action: Literal["restart", "update", "suspend", "resume"] = "restart"
    targets: list[Target] = Field(min_length=1, max_length=50)


class Confirm(Review):
    request_id: UUID
    proofs: list[str] = Field(min_length=1, max_length=50)
    deadline: int


def audit(batch, outcome, sandbox_id=None, *, actor=None):
    target = next((t for t in batch["targets"] if t["id"] == sandbox_id), {})
    event("sandbox_restart", category="audit", action=batch["targets"][0]["action"], outcome=outcome,
          approved_revision=target.get("revision"), schedule_version=target.get("schedule_version"),
          actor=actor or batch["actor"], operation_id=batch["id"], sandbox_id=sandbox_id)


def progress(target):
    phase, action = target["phase"], target["action"]
    power = target["power"]
    final = {"suspend": "suspended", "resume": "running"}.get(action, power)
    result = {k: target[k] for k in ("id", "title", "phase")}
    result.update(power=power, final=final)
    if phase == "completed" and target.get("handoff"):
        result["image_verification"] = "verified" if final == "running" else "pending"
    return result


def summary(batch):
    return {
        "id": batch["id"], "state": batch["state"], "actor": batch["actor"],
        "created": batch["created"], "action": batch["targets"][0]["action"],
        "targets": [progress(t) for t in batch["targets"]],
    }


def workspace(backend, reference):
    inspect = getattr(backend, "restart_workspace", None)
    if not inspect:
        raise HTTPException(409, "Provider cannot verify the workspace for restart")
    return hashlib.sha256(json.dumps(inspect(reference)).encode()).hexdigest()


class UpdateUnavailable(HTTPException):
    """An incompatible update can be excluded before an administrator approves a batch."""


def update_plan(store, sandbox):
    details = scheduled_updates.review(store, sandbox, owner=True)
    if not details["can_schedule"]:
        raise UpdateUnavailable(409, details.get("blocked") or "No update available")
    request = scheduled_updates.Review(**details["review"])
    parameters, source = scheduled_updates.plan(store, sandbox, request)
    schedule = sandbox.record.scheduled_update
    if schedule and (schedule.owner != sandbox.owner or schedule.source != source
                     or schedule.profile_revision != request.profile_revision
                     or schedule.requires_replacement != request.requires_replacement):
        raise HTTPException(409, "Resolve the conflicting owner schedule before updating")
    return {
        "profile_revision": request.profile_revision, "replacement": request.requires_replacement,
        "source": source, "summary": details["summary"],
    }, parameters, request


def stable(store, sandbox, action):
    record = sandbox.record
    if store.profile_update_blocker(sandbox):
        raise HTTPException(409, "Wait for a stable sandbox before proceeding")
    if record.requested_mode == "running":
        if action == "resume" or not store._backend(record).restart_ready(sandbox.reference):
            raise HTTPException(409, "Check the running sandbox and its readiness")
    elif action in {"update", "resume"} and record.requested_mode == "suspended":
        store.require_stopped(sandbox)
    else:
        raise HTTPException(409, "This action requires a running sandbox")


def inspect_target(store, target, actor, admin, action, details):
    record = store._record(str(target.id), owner=None if admin else actor)
    if (not record.binding or record.binding.key != target.uid or record.revision != target.revision
            or record.operation):
        raise Conflict("Sandbox changed or is busy. Review the action again.")
    sandbox = store.check_access(store._observe(record))
    stable(store, sandbox, action)
    item = {
        **target.model_dump(mode="json"), "title": record.title, "phase": "queued",
        "workspace": workspace(store._backend(record), sandbox.reference),
        "action": action, "power": record.requested_mode,
        "schedule_version": str(record.scheduled_update.version) if record.scheduled_update else None,
    }
    if action == "update":
        item["update"], _, _ = update_plan(store, sandbox)
    item["proof"] = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
    if action == "update" and details:
        changes, _, _ = store._profile_sync_plan(sandbox)
        item["changes"] = {key: changes.get(key) for key in ("current", "latest", "defaults_changed", "policy_changed", "workload_changes", "image_update")}
    return item


def review(store, body, actor, admin):
    if not store.settings.reconcile_interval_seconds:
        raise Conflict("Restart requires automatic reconciliation")
    if len({t.id for t in body.targets}) != len(body.targets):
        raise Conflict("Select each sandbox only once")
    if not admin and len(body.targets) != 1:
        raise HTTPException(403, "Only administrators can restart a selection")
    if not admin and body.action in {"suspend", "resume"}:
        raise HTTPException(403, "Bulk power controls require an administrator")
    details = len(body.targets) == 1 and not isinstance(body, Confirm)

    def inspect(t):
        try:
            item = inspect_target(store, t, actor, admin, body.action, details)
        except UpdateUnavailable as exc:
            if not admin or isinstance(body, Confirm):
                raise
            return {"id": str(t.id), "skip": exc.detail}
        return item

    targets = list(store.observers.map(inspect, body.targets))
    if not isinstance(body, Confirm):
        for t in targets:
            event("sandbox_restart", category="audit", action=body.action, actor=actor,
                  sandbox_id=t["id"], approved_revision=t.get("revision"),
                  outcome="skipped" if "skip" in t else "reviewed")
    return targets


def submit(store, body, actor, admin):
    records = store.metadata.restarts
    previous = records.get(body.request_id)
    if previous:
        targets = [{k: t[k] for k in ("id", "uid", "revision")} for t in previous["targets"]]
        if (previous["actor"] != actor or previous["admin"] != admin
                or previous["targets"][0]["action"] != body.action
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
    # Recover service without repeating a restart stop.
    if record.operation.state != "needs_attention":
        raise Conflict("Restart already in progress")
    guard.check()
    store._check_operation_access(record)
    phase = "stopping" if record.operation.parameters["action"] == "suspend" else "starting"
    store.metadata.restarts.advance(record, guard.lease, phase)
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


def replacement_result(store, record, target):
    op = record.operation
    if op:
        if str(op.request_id) == target["handoff"] and op.state != "needs_attention":
            return None
        return "failed"
    if (not record.binding or record.binding.key == target["uid"]
            or record.requested_mode != target["power"]
            or (record.profile_snapshot or {}).get("revision") != target["update"]["profile_revision"]):
        return "failed"
    try:
        sandbox = store.check_access(store._observe(record))
        backend = store._backend(record)
        if not sandbox.reference or workspace(backend, sandbox.reference) != target["workspace"]:
            return "failed"
        if record.requested_mode == "running" and not backend.restart_ready(sandbox.reference):
            return None if time.time() < target["started"] + RECOVERY_TIMEOUT else "failed"
        stable(store, sandbox, "update")
        return "completed"
    except HTTPException:
        return "failed"


def step(store, batch, target, guard, admins):
    record = store.metadata.get_sandbox(UUID(target["id"]))
    op = record.operation if record else None
    phase = target["phase"]
    action = target["action"]
    if phase == "updating":
        result = replacement_result(store, record, target) if record else "failed"
        if result:
            guard.check()
            store.metadata.restarts.finish_replacement(batch["id"], target["id"], record, result)
            audit(batch, result, target["id"])
        return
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
        # Plan under the reservation without treating our own operation as a conflict.
        view = record.model_copy(update={"operation": None}) if phase == "queued" else record
        sandbox = store._observe(view)
        if not sandbox.reference or sandbox.deleting or sandbox.uid != target["uid"]:
            raise HTTPException(409, "Cannot verify sandbox identity")
        ref = sandbox.reference
        if workspace(backend, ref) != target["workspace"]:
            raise HTTPException(409, "Original workspace identity changed")
        state = store._provider_status(sandbox, sandbox.view())["state"]
        if phase == "queued":
            stable(store, sandbox, action)
            if action == "update":
                plan, parameters, request = update_plan(store, sandbox)
                if plan != target["update"]:
                    raise HTTPException(409, "Update changed since review")
                if parameters:
                    advance("updating", replacement=parameters, quota=store._quota(record.owner))
                else:
                    snapshot, live = store.plan_profile_snapshot(sandbox, request, sync=True, scheduled=True)
                    if live:
                        advance("applying", live={**live, "target_profile": snapshot})
                    else:
                        advance("stopping" if state == "Running" else "completed", snapshot=snapshot)
            elif action in {"suspend", "resume"}:
                intent = "Suspended" if action == "suspend" else "Running"
                power = backend.plan_mode(record.provider_manifest, intent), intent
                advance("stopping" if action == "suspend" else "starting", power=power,
                        quota=store._quota(record.owner) if action == "resume" else None)
            else:
                advance("stopping")
            return

        def mode(value):
            check()
            key = uuid5(op.request_id, value)
            getattr(backend, "restart_mode", backend.mode)(ref, value, request_id=key)

        if phase == "applying":
            live = op.parameters["live"]
            if batch["admin"] and batch["actor"].lower() not in admins:
                raise HTTPException(403, "Administrator access changed")
            _, controller = store._panel_backend(sandbox, live["integration"])
            check()
            if controller.apply(backend, ref, live["manifest"], live["configuration"], op.request_id):
                advance("stopping", snapshot=live["target_profile"], power=(live["manifest"], "Running"))
            return
        if phase == "stopping":
            if state == "Running":
                if ((action != "suspend" and backend.drift(record.provider_manifest, ref)) or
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
                advance("completed" if action == "suspend" else "starting")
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
    except Conflict:
        if phase != "queued":
            raise
        advance("failed")
    except HTTPException as exc:
        if exc.status_code >= 500 and phase != "queued":
            return
        if phase == "applying":
            advance("failed")
            return
        # Never resume a restricted VM. Release its reservation so controls can suspend it.
        advance("failed", error=LABELS[action] + " interrupted. Check the workspace and retry recovery.",
                retain=phase != "queued" and exc.status_code != 403)
