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
                    parameters={"batch": str(request_id), "phase": "queued"},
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

    def advance(self, record, lease, phase, *, error=None, retain=False):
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
            if phase == "stopping" or op.parameters["phase"] == "failed":
                target["started"] = now
            if phase in DONE and not retain:
                values["operation"] = None
                schedule = record.scheduled_update
                if schedule and target.get("started") and schedule.scheduled_for <= now:
                    values["scheduled_update"] = {**schedule.model_dump(mode="json"), "review_required": True}
            else:
                params = {"batch": batch["id"], "phase": phase}
                if error:
                    params["_error"] = error
                values["operation"] = {
                    **op.model_dump(mode="json"), "parameters": params,
                    "state": "needs_attention" if error else "pending",
                }
            self.store._revise(db, record.id, revision, **values)
            state = "running" if op.parameters["phase"] == "failed" else batch["state"]
            if phase == "failed":
                self._release_queue(db, batch)
                state = "failed"
            elif all(t["phase"] in DONE for t in batch["targets"]):
                state = "cancelled" if any(t["phase"] == "skipped" for t in batch["targets"]) else "completed"
            db.execute(batches.update().where(batches.c.id == batch["id"]).values(
                targets=batch["targets"], state=state,
                slot=batch["slot"] if state in ACTIVE else None,
            ))
