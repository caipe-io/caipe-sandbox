"""Owner-approved schedules. Claim work through the existing sandbox revision fence."""

import hashlib
import json
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .controls import creation_blocked
from .integrations.panels import SyncConfiguration
from .storage import OPENSHELL_UPDATE, ScheduledUpdate
from .telemetry import event


class Review(SyncConfiguration):
    max_delay_hours: int = Field(ge=1, le=8760)

    profile_revision: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    target_image: str | None = Field(default=None, min_length=1, max_length=1024)
    schedule_version: UUID | None = None


class Request(Review):
    scheduled_for: AwareDatetime


class Cancel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schedule_version: UUID


def limits(store):
    if not store.settings.reconcile_interval_seconds:
        return None
    return {
        "max_hours_in_advance": store.settings.scheduled_updates_max_hours_in_advance,
        "max_delay_hours": store.settings.scheduled_updates_max_delay_hours,
    }


def iso(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def latest_start(store, schedule):
    return min(schedule.latest_start, schedule.scheduled_for + store.settings.scheduled_updates_max_delay_hours * 3600)


def available(store, record):
    snapshot = record.profile_snapshot
    latest = store.profiles.items.get(snapshot.get("id")) if snapshot else None
    if latest and latest.revision != snapshot.get("revision"):
        return latest.revision
    return None


def mcp_enabled(store, record):
    return record.mcp.enabled and json.loads(store.settings.mcp_policy).get("enabled") is True


def status(store, record):
    schedule = record.scheduled_update
    if not schedule:
        return None
    end = latest_start(store, schedule)
    now = time.time()
    state = "pending" if now >= schedule.scheduled_for else "scheduled"
    if (
        schedule.review_required or end <= now or schedule.owner != record.owner
        or available(store, record) != schedule.profile_revision
        or schedule.running != (record.requested_mode == "running")
        or (schedule.via_mcp and not mcp_enabled(store, record))
    ):
        state = "review_required"
    return {
        "status": state, "scheduled_for": iso(schedule.scheduled_for),
        "latest_start": iso(end), "schedule_version": str(schedule.version),
        "restart": schedule.running and schedule.target_image is not None,
    }


def blocker(store, sandbox, changes):
    record = sandbox.record
    if record.operation:
        return "Wait for the current operation to finish."
    if not changes.get("updated"):
        return "No update is available."
    image = changes.get("image_update")
    reason = changes.get("update_blocked" if image else "blocked")
    if reason:
        return reason
    if not limits(store):
        return "Automatic reconciliation is required for scheduling."
    if not image and (reason := store.profile_update_blocker(sandbox)):
        return reason
    if sandbox.configuration_drift or sandbox.deleting or not sandbox.reference:
        return "Refresh the configuration and wait for a stable power state."
    policy, _ = store.controls.read()
    if creation_blocked(record.owner, policy) or not store.namespace_access.allowed(
        record.owner, record.provider, record.provider_instance, record.scope, record.scope_owner, policy
    ):
        return "Platform or namespace policy prevents this update."
    return None


def in_progress(record):
    operation = record.operation
    return bool(operation and (
        operation.parameters.get("method") == OPENSHELL_UPDATE
        or operation.live_profile_update
        or (operation.kind == "restart" and "live" in operation.parameters)
    ))


def review(store, sandbox, *, owner):
    """Only share safe summaries. Never send profile definitions or manifests to MCP."""
    record = sandbox.record
    active = in_progress(record)
    result = {
        "available": bool(not active and available(store, record)),
        "scheduled_update": status(store, record),
        "in_progress": bool(active),
        "can_schedule": False,
    }
    if not owner or active or not result["available"]:
        return result
    changes, _, _ = store._profile_sync_plan(sandbox)
    reason = blocker(store, sandbox, changes)
    image = changes.get("image_update")
    summary = []
    if image:
        summary.append("Container image update")
    if changes.get("live_update"):
        summary.append("Network access rules changed")
    if changes.get("defaults_changed"):
        summary.append("Default resources changed. Current allocation retained.")
    if changes.get("policy_changed"):
        summary.append("Profile limits or editable fields changed")
    if record.requested_mode == "suspended":
        impact = "The sandbox stays suspended."
    elif image:
        impact = "Restarts the sandbox. Terminals disconnect and apps may need restarting."
    else:
        impact = "The sandbox keeps running. No restart is required."
    result.update(
        can_schedule=not reason, blocked=reason, limits=limits(store),
        summary=summary or ["Profile revision changed"], impact=impact,
    )
    if image:
        result["workspace_home"] = changes["workspace_home"]
        result["warning"] = "Save work in the workspace. Other files may be lost and startup tasks may repeat."
    if not reason:
        result["review"] = Review(
            uid=sandbox.uid, revision=record.revision, profile_revision=changes["latest_revision"],
            max_delay_hours=store.settings.scheduled_updates_max_delay_hours,
            target_image=image["target"] if image else None,
            schedule_version=record.scheduled_update.version if record.scheduled_update else None,
        ).model_dump(mode="json")
    return result


def plan(store, sandbox, request):
    store.check_access(sandbox)
    record = sandbox.record
    changes, _, _ = store._profile_sync_plan(sandbox)
    reason = blocker(store, sandbox, changes)
    if reason:
        raise HTTPException(409, reason)
    if (request.uid != sandbox.uid or request.revision != record.revision
            or request.profile_revision != changes["latest_revision"]
            or request.target_image != (changes.get("image_update") or {}).get("target")):
        raise HTTPException(409, "Sandbox or profile changed. Review the update again.")
    parameters = None
    source = {}
    if request.target_image:
        parameters = store.plan_image_update(
            sandbox, record.id, record.owner, uid=request.uid, revision=request.revision,
            profile_revision=request.profile_revision, target_image=request.target_image,
        )
        source = dict(parameters["source"])
        source.pop("sandbox_revision", None)
    elif record.requested_mode == "suspended":
        store.require_stopped(sandbox)
    # Bind approval to the original workload and disk, independent of ports and MCP settings.
    values = [str(record.id), sandbox.uid, record.profile_snapshot, record.provider_manifest,
              record.requested_mode, record.provider_instance, record.scope, source]
    fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    return parameters, fingerprint


def audit(record, outcome):
    event("sandbox_schedule", category="audit", sandbox_id=str(record.id),
          actor=record.owner, outcome=outcome)


def schedule(store, sandbox_id, owner, request, *, via_mcp=False):
    sandbox = store.get(str(sandbox_id), owner)
    record = sandbox.record
    current = record.scheduled_update
    if request.schedule_version != (current.version if current else None):
        raise HTTPException(409, "Schedule changed. Review the update again.")
    if via_mcp and not mcp_enabled(store, record):
        raise HTTPException(403, "MCP access is disabled")
    if request.max_delay_hours != store.settings.scheduled_updates_max_delay_hours:
        raise HTTPException(409, "Scheduling limits changed. Review the latest start again.")
    due = request.scheduled_for.timestamp()
    now = time.time()
    if not now < due <= now + store.settings.scheduled_updates_max_hours_in_advance * 3600:
        raise HTTPException(422, "Choose a future start inside the scheduling window.")
    _, source = plan(store, sandbox, request)
    if due <= time.time():
        raise HTTPException(409, "Start time passed during verification. Choose a new time.")
    approval = ScheduledUpdate(
        owner=owner, version=uuid4(), scheduled_for=due,
        latest_start=due + store.settings.scheduled_updates_max_delay_hours * 3600,
        running=record.requested_mode == "running", source=source,
        profile_revision=request.profile_revision, target_image=request.target_image, via_mcp=via_mcp,
    )
    saved = store.metadata.save_schedule(record.id, approval, expected_revision=record.revision)
    audit(record, "rescheduled" if current else "scheduled")
    return status(store, saved)


def cancel(store, sandbox_id, owner, request, *, via_mcp=False):
    record = store._record(str(sandbox_id), owner=owner)
    if via_mcp and not mcp_enabled(store, record):
        raise HTTPException(403, "MCP access is disabled")
    if not record.scheduled_update or record.scheduled_update.version != request.schedule_version:
        raise HTTPException(409, "Schedule changed or work started. Refresh before retrying.")
    store.metadata.save_schedule(record.id, None, expected_revision=record.revision)
    audit(record, "cancelled")
    return {"status": "cancelled"}


def reconcile(store, record):
    schedule = record.scheduled_update
    if schedule.review_required:
        return False
    state = status(store, record)["status"]
    if state == "scheduled":
        return False
    if state == "pending":
        sandbox = store._observe(record)
        if sandbox.state == "Unknown":
            # Retry a missing observation in the next cycle, only within the approved window.
            return True
        request = Review(uid=sandbox.uid, revision=record.revision,
                         max_delay_hours=store.settings.scheduled_updates_max_delay_hours,
                         profile_revision=schedule.profile_revision, target_image=schedule.target_image)
        try:
            parameters, source = plan(store, sandbox, request)
            if source == schedule.source and time.time() < latest_start(store, schedule):
                # The CAS consumes the schedule and starts the operation in one transaction.
                if parameters:
                    store.start_image_update(sandbox, parameters)
                else:
                    store.save_profile(sandbox, request, sync=True, scheduled=True)
                audit(record, "started")
                return True
        except HTTPException as exc:
            if exc.status_code >= 500 or exc.status_code == 429:
                raise
    store.metadata.save_schedule(
        record.id, schedule.model_copy(update={"review_required": True}),
        expected_revision=record.revision,
    )
    audit(record, "review_required")
    return True
