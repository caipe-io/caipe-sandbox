"""Owner-approved profile replacements. Reconcile one durable phase under the sandbox lease."""

import re
import time
from uuid import uuid5

from fastapi import HTTPException
from openshell._proto import openshell_pb2 as pb

from ...storage import OPENSHELL_UPDATE, Conflict
from ...telemetry import event
from ...workspace import Workspace
from ..kubernetes.metadata import native_errors
from . import replacement
from .resize_preflight import inspect_bound_source
from .service import admitted, main_process_result

RETRY_DELAYS = (10, 30, 90)
WINDOW = 15 * 60


def active(record):
    return bool(record.operation and record.operation.parameters.get("method") == OPENSHELL_UPDATE)


def retry(store, record, operation_id, *, admin=False):
    from ...coordination import claim

    with claim(store.metadata, f"sandbox/{record.id}", seconds=store.settings.operation_lease_seconds) as guard:
        current = store.metadata.get_sandbox(record.id)
        op = current.operation
        if (
            not active(current) or op.request_id != operation_id
            or op.state != "needs_attention" or current.binding != record.binding
        ):
            raise Conflict("Update changed. Refresh the sandbox")
        if not admin and not op.parameters.get("retryable"):
            raise HTTPException(409, "An administrator must verify this update")
        store._check_operation_access(current)
        params = {**op.parameters, "attempts": 0, "deadline": time.time() + WINDOW}
        params.pop("retry_at", None)
        params.pop("retryable", None)
        guard.check()
        return store.metadata.checkpoint_update(
            current.id, params, expected_revision=current.revision,
            lease=guard.lease, operation_id=op.request_id,
        )


def stop_services(backend, cr, check):
    """Only request Supervisor stops. Never execute a user-supplied shutdown command."""
    deadline = time.monotonic() + 10
    workspace = Workspace()
    target = backend.execution(cr)

    def call(body):
        if time.monotonic() >= deadline:
            raise HTTPException(504, "Service shutdown timed out")
        check()
        return workspace.run(target, body, deadline=deadline)

    for _ in range(10):
        services = call({"action": "inspect"}).get("services")
        if not isinstance(services, list):
            raise HTTPException(502, "Cannot inspect services")
        waiting = False
        for service in services:
            if not isinstance(service, dict):
                continue
            state, name = service.get("statename"), service.get("name")
            if state == "STOPPING":
                waiting = True
            if state in ("RUNNING", "STARTING") and isinstance(name, str) and re.fullmatch(
                r"[a-z0-9][a-z0-9._-]{0,63}", name
            ):
                call({"action": "stop", "service": name})
                waiting = True
        if not waiting:
            return
        time.sleep(0.5)
    raise HTTPException(504, "Services still stopping")


def source_stopped(backend, record, check, save):
    replacement.verify_review(record)
    params = record.operation.parameters
    source = params["source"]
    cr = backend.bound_resource(record.binding)
    phase = backend.native(cr).status.phase
    if not params.get("shutdown_started") and phase != pb.SANDBOX_PHASE_READY:
        raise replacement.ReviewRequired("Power state changed. Review the update again")
    if phase == pb.SANDBOX_PHASE_READY:
        target = params["target_profile"]
        latest = backend.store.profiles.items.get(target["id"])
        if not latest or latest.revision != target["revision"]:
            raise replacement.ReviewRequired("Profile changed. Review the update again")
        observed = inspect_bound_source(backend, record, running=True)
        if observed["native_generation"] != source["native_generation"]:
            raise replacement.ReviewRequired("Sandbox changed. Review the update again")
        replacement.check_configuration(backend, record, record.provider_manifest)
        replacement.verify_image(cr, record.provider_manifest["spec"]["template"]["image"])
        replacement.workspace(backend, record)
        check()
        if not params.get("shutdown_started"):
            save({**params, "shutdown_started": True})
        try:
            stop_services(backend, cr, check)
        except (HTTPException, OSError):
            event("service_shutdown", outcome="unconfirmed", sandbox_id=str(record.id))
        check()
        cr = backend.mode(
            cr, "Suspended", gateway_request_id=uuid5(record.operation.request_id, "stop-source")
        )
        phase = backend.native(cr).status.phase
    if phase == pb.SANDBOX_PHASE_STOPPING:
        return None
    if phase != pb.SANDBOX_PHASE_STOPPED:
        raise HTTPException(409, "Cannot confirm source shutdown")
    if cr["spec"].get("operatingMode") != "Suspended" or next(
        backend.volumes.workspace_pods(cr), None
    ) is not None:
        return None
    stopped = inspect_bound_source(backend, record)
    if any(stopped[k] != source[k] for k in (
        "native_uid", "workspace_uid", "workspace_claim", "persistent_volume", "home"
    )):
        raise HTTPException(409, "Original workspace changed during shutdown")
    return stopped


def restored(backend, record, check):
    if record.operation.parameters["target_id"] != record.binding.reference["sandbox_id"]:
        raise HTTPException(409, "Update target identity changed")
    cr = backend.bound_resource(record.binding)
    backend.verify_resume(cr, record.profile_snapshot)
    native = backend.native(cr)
    if native.status.phase == pb.SANDBOX_PHASE_STOPPED:
        check()
        cr = backend.mode(
            cr, "Running", gateway_request_id=uuid5(record.operation.request_id, "start-target")
        )
        native = backend.native(cr)
    if main_process_result(native.status) or native.status.phase == pb.SANDBOX_PHASE_ERROR:
        raise HTTPException(409, "Updated sandbox could not start")
    if not admitted(native, backend.config(native)):
        return False
    return backend.image_verification(cr, native.status, record.profile_snapshot) == "verified"


def reconcile(store, backend, record, check, fence):
    db = store.metadata
    op = record.operation
    params = op.parameters

    def save(values, error=None):
        return db.checkpoint_update(
            record.id, values, expected_revision=record.revision, error=error, **fence
        )

    @native_errors
    def advance():
        check()
        phase = params["phase"]
        if phase in {"stop", "restore"}:
            replacement.verify_namespace(backend, record)
        if phase == "stop":
            stopped = source_stopped(backend, record, check, save)
            if stopped:
                check()
                next_phase = {**params, "phase": "replace", "source": stopped}
                next_phase.pop("retry_at", None)
                next_phase.pop("attempts", None)
                return save(next_phase)
        elif phase == "restore":
            if restored(backend, record, check):
                check()
                return db.finish_operation(
                    record.id, resource_usage=record.resource_usage,
                    expected_revision=record.revision, **fence,
                )
        elif phase in {"replace", "verify"}:
            def remember(target_id):
                check()
                db.resume_replacement(
                    record.id, expected_revision=record.revision, target_id=target_id, **fence
                )

            binding = replacement.run(backend, record, check, remember)
            if binding:
                check()
                return db.finish_replacement(
                    record.id, binding, record.resource_usage,
                    expected_revision=record.revision, **fence,
                )
        else:
            raise Conflict("Unrecognized sandbox update phase")
        return db.get_sandbox(record.id)

    if params.get("retry_at", 0) > time.time():
        return record
    if time.time() >= params["deadline"]:
        return save(
            {**params, "retryable": False},
            "Update verification timed out. Contact an administrator.",
        )
    try:
        return advance()
    except replacement.ReviewRequired:
        event("sandbox_update_review_required", sandbox_id=str(record.id), outcome="stale")
        check()
        return db.finish_operation(
            record.id, resource_usage=record.resource_usage,
            expected_revision=record.revision, **fence,
        )
    except (HTTPException, OSError) as exc:
        # A gateway response may be lost after the target ID has been persisted.
        current = db.get_sandbox(record.id)
        if not current.operation or current.operation.request_id != op.request_id:
            return current
        params = current.operation.parameters
        transient = isinstance(exc, OSError) or exc.status_code in {429, 502, 503, 504}
        attempts = params.get("attempts", 0)
        if transient and attempts < len(RETRY_DELAYS):
            return save({
                **params, "attempts": attempts + 1,
                "retry_at": time.time() + RETRY_DELAYS[attempts],
            })
        message = (
            "Connection interrupted. Retry to check progress."
            if transient else "Cannot safely continue the update. Contact an administrator."
        )
        event(
            "sandbox_update_paused", sandbox_id=str(record.id), phase=params["phase"],
            status=getattr(exc, "status_code", None),
            outcome="interrupted" if transient else "blocked",
        )
        return save({**params, "retryable": transient}, message)
