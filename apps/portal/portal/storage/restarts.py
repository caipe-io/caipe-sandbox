"""Reserve all reviewed IDs or none. Move the batch and sandbox checkpoint together."""

from uuid import uuid4

import sqlalchemy as sa

from . import Conflict, PendingOperation
from .schema import restart_batches as batches

ACTIVE = ("running", "stopping")
DONE = ("completed", "skipped", "failed")


class RestartRecords:
    def __init__(self, store):
        self.store = store

    def get(self, request_id):
        with self.store._transaction() as db:
            return db.execute(sa.select(batches).where(batches.c.id == str(request_id))).mappings().first()

    def recent(self, *, active=False):
        query = sa.select(batches)
        if active:
            query = query.where(batches.c.state.in_(ACTIVE)).order_by(batches.c.created)
        else:
            query = query.where(batches.c.admin).order_by(
                batches.c.state.in_(ACTIVE).desc(), batches.c.slot.is_not(None).desc(), batches.c.created.desc()
            ).limit(5)
        with self.store._transaction() as db:
            return db.execute(query).mappings().all()

    def reserve(self, request_id, actor, admin, targets):
        with self.store._transaction(write=True) as db:
            now = int(self.store._database_time(db).timestamp())
            db.execute(batches.delete().where(
                batches.c.created < now - 7 * 86400,
                batches.c.state.in_(("completed", "cancelled")),
            ))
            db.execute(batches.insert().values(
                id=str(request_id), actor=actor, admin=admin, created=now,
                targets=targets, state="running", slot="bulk" if len(targets) > 1 else None,
            ))
            for target in sorted(targets, key=lambda t: t["id"]):
                record = self.store._record(db, target["id"])
                if not record or record.deleted_at or record.operation or record.revision != target["revision"]:
                    raise Conflict("Selection changed. Review the restart again.")
                operation = PendingOperation(
                    kind="restart", actor=actor, request_id=uuid4(),
                    parameters={"batch": str(request_id), "phase": "queued", "action": target.get("action", "restart")},
                )
                self.store._revise(db, record.id, record.revision, operation=operation.model_dump(mode="json"))

    @staticmethod
    def _lock(db, request_id):
        batch = db.execute(sa.select(batches).where(
            batches.c.id == str(request_id)
        ).with_for_update()).mappings().first()
        if not batch:
            raise Conflict("Restart request no longer exists")
        return batch

    def _release_queue(self, db, batch):
        for target in batch["targets"]:
            if target["phase"] != "queued":
                continue
            record = self.store._record(db, target["id"])
            if record.operation and record.operation.parameters.get("batch") == batch["id"]:
                self.store._revise(db, record.id, record.revision, operation=None)
            target["phase"] = "skipped"

    def cancel(self, request_id):
        with self.store._transaction(write=True) as db:
            batch = self._lock(db, request_id)
            if not batch["admin"] or batch["state"] not in ACTIVE:
                raise Conflict("No pending admin restart")
            self._release_queue(db, batch)
            busy = any(t["phase"] not in DONE for t in batch["targets"])
            db.execute(batches.update().where(batches.c.id == batch["id"]).values(
                targets=batch["targets"], state="stopping" if busy else "cancelled",
                slot=batch["slot"] if busy else None,
            ))

    def advance(self, record, lease, phase, *, error=None, retain=False,
                snapshot=None, replacement=None, power=None, quota=None, live=None):
        op = record.operation
        with self.store._transaction(write=True) as db:
            batch = self._lock(db, op.parameters["batch"])
            target = next(t for t in batch["targets"] if t["id"] == str(record.id))
            if target["phase"] != op.parameters["phase"]:
                raise Conflict("Restart phase changed")
            revision = self.store._operation_revision(db, record.id, record.revision, lease, op.request_id)
            if revision != record.revision:
                raise Conflict("Sandbox changed during restart")
            now = int(self.store._database_time(db).timestamp())
            target["phase"] = phase
            values = {}
            if quota:
                self.store._check_quota(
                    db, record.owner, record.resource_usage, quota["quota"], quota["retained_usage"], record.id
                )
            if power:
                manifest, mode = power
                values.update(
                    manifest=self.store._with_saved_integrations(db, record.id, revision, manifest),
                    requested_mode=mode.lower(),
                )
            if snapshot:
                values.update(profile_snapshot=snapshot, scheduled_update=None)
            if op.parameters["phase"] in ("queued", "failed") and phase not in DONE:
                target["started"] = now
            if replacement:
                target["handoff"] = str(op.request_id)
                values.update(scheduled_update=None, operation=PendingOperation(
                    kind="configure", actor=op.actor, request_id=op.request_id, parameters=replacement,
                ).model_dump(mode="json"))
            elif phase in DONE and not retain:
                values["operation"] = None
                schedule = record.scheduled_update
                if (not snapshot and schedule and target.get("started")
                        and (schedule.scheduled_for <= now or schedule.running != (record.requested_mode == "running"))):
                    values["scheduled_update"] = {**schedule.model_dump(mode="json"), "review_required": True}
            else:
                params = {"batch": batch["id"], "phase": phase, "action": target["action"]}
                if live:
                    params["live"] = live
                if error:
                    params["_error"] = error
                values["operation"] = {
                    **op.model_dump(mode="json"), "parameters": params,
                    "state": "needs_attention" if error else "pending",
                }
            self.store._revise(db, record.id, revision, **values)
            self._progress(db, batch, phase, recovering=op.parameters["phase"] == "failed")

    def finish_replacement(self, batch_id, sandbox_id, record, phase):
        # The provider owns the sandbox through cutover. This writes only the batch result.
        with self.store._transaction(write=True) as db:
            batch = self._lock(db, batch_id)
            target = next(t for t in batch["targets"] if t["id"] == sandbox_id)
            if target["phase"] != "updating" or self.store._record(db, sandbox_id) != record:
                raise Conflict("Profile update changed")
            target["phase"] = phase
            self._progress(db, batch, phase)

    def _progress(self, db, batch, phase, *, recovering=False):
        state = "running" if recovering else batch["state"]
        if phase == "failed":
            self._release_queue(db, batch)
            state = "stopping" if any(t["phase"] not in DONE for t in batch["targets"]) else "failed"
        elif all(t["phase"] in DONE for t in batch["targets"]):
            phases = {t["phase"] for t in batch["targets"]}
            state = "failed" if "failed" in phases else "cancelled" if "skipped" in phases else "completed"
        db.execute(batches.update().where(batches.c.id == batch["id"]).values(
            targets=batch["targets"], state=state,
            slot=batch["slot"] if state in ACTIVE else None,
        ))
