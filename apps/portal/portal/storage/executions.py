"""Reservation, monotonic outcomes and bounded discovery for MCP execution receipts."""

import sqlalchemy as sa

from .schema import executions as rows


class ExecutionRecords:
    def __init__(self, transaction, clock):
        self.transaction = transaction
        self.clock = clock

    def reserve(self, fields, limit, timeout):
        with self.transaction(write=True) as db:
            if db.dialect.name == "postgresql":
                # Serialize admission only for the launching replica's slots.
                db.execute(
                    sa.text(
                        "SELECT pg_advisory_xact_lock(1196248387, hashtext(:origin))"
                    ),
                    {"origin": fields["origin"]},
                )
            used = set(
                db.execute(
                    sa.select(rows.c.slot).where(
                        rows.c.origin == fields["origin"], rows.c.slot.is_not(None)
                    )
                ).scalars()
            )
            slot = next((i for i in range(limit) if i not in used), None)
            if slot is None:
                return None
            now = int(self.clock(db).timestamp())
            row = dict(
                **fields,
                slot=slot,
                started=now,
                deadline=now + timeout,
                due=now + 2,
                expires_at=None,
                state="starting",
                cancel_requested=False,
                exit_code=None,
            )
            db.execute(rows.insert().values(**row))
            return row

    def discard_reservation(self, key):
        with self.transaction(write=True) as db:
            db.execute(
                rows.delete().where(rows.c.id == key, rows.c.state == "starting")
            )

    def get(self, key):
        with self.transaction() as db:
            return (
                db.execute(sa.select(rows).where(rows.c.id == key)).mappings().first()
            )

    def cancel(self, key):
        with self.transaction(write=True) as db:
            db.execute(
                rows.update()
                .where(rows.c.id == key, rows.c.slot.is_not(None))
                .values(cancel_requested=True)
            )

    def observe(self, key, state, code, retention):
        terminal = state in {"unknown", "completed"}
        with self.transaction(write=True) as db:
            values = {"state": state}
            if terminal:
                expires = int(self.clock(db).timestamp()) + retention
                values.update(
                    exit_code=code, slot=None, due=expires, expires_at=expires
                )
            result = db.execute(
                rows.update()
                .where(rows.c.id == key, rows.c.slot.is_not(None))
                .values(**values)
            )
            return result.rowcount == 1

    def claim(self, limit):
        with self.transaction(write=True) as db:
            now = int(self.clock(db).timestamp())
            items = (
                db.execute(
                    sa.select(rows)
                    .where(rows.c.due <= now)
                    .order_by(rows.c.due, rows.c.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
                .mappings()
                .all()
            )
            if items:
                db.execute(
                    rows.update()
                    .where(rows.c.id.in_([r["id"] for r in items]))
                    .values(due=now + 20)
                )
            return items

    def reschedule(self, key):
        with self.transaction(write=True) as db:
            db.execute(
                rows.update()
                .where(rows.c.id == key, rows.c.slot.is_not(None))
                .values(due=int(self.clock(db).timestamp()) + 2)
            )

    def forget(self, key):
        with self.transaction(write=True) as db:
            db.execute(rows.delete().where(rows.c.id == key, rows.c.slot.is_(None)))
