"""Cross-replica activity. Bucket zero contains only the latest actor per channel."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite

from ..activity import BUCKET, WINDOW
from .schema import attachments, sandboxes, usage

u = usage.c
a = attachments.c


def save_activity(conn, rows):
    insert = postgresql.insert if conn.dialect.name == "postgresql" else sqlite.insert
    statement = insert(usage)
    latest = statement.excluded
    # Writers send absolute totals, so replay after an ambiguous commit is safe.
    upsert = statement.on_conflict_do_update(
        index_elements=list(usage.primary_key),
        set_={k: latest[k] for k in ("observed", "actor", "total", "errors")},
        where=latest.observed >= u.observed,
    )
    values = []
    for row in rows:
        values.append({**row, "actor": None})
        if row["actor"]:
            values.append({**row, "bucket": 0, "writer": "", "total": 0, "errors": 0})
    conn.execute(upsert, values)
    cutoff = max(r["bucket"] for r in rows) - WINDOW + BUCKET
    conn.execute(
        usage.delete().where(
            sa.or_(
                sa.and_(u.bucket > 0, u.bucket < cutoff),
                u.sandbox_id.in_(
                    sa.select(sandboxes.c.id).where(sandboxes.c.deleted_at.is_not(None))
                ),
            )
        )
    )


def current_activity(now):
    current_port = sa.exists().where(
        a.sandbox_id == u.sandbox_id,
        a.integration == "exposedPorts",
        a.revision == u.exposure,
    )
    return sa.and_(
        sa.or_(u.bucket == 0, u.bucket > now - WINDOW),
        sa.or_(u.channel != "app", current_port),
    )


def activity_order(key, now):
    if key in {"calls", "opens", "traffic"}:
        channel = {"calls": "mcp", "opens": "terminal", "traffic": "app"}[key]
        expr = sa.cast(sa.func.sum(u.total), sa.BigInteger)
        condition = sa.and_(u.channel == channel, current_activity(now))
    else:
        expr = sa.func.max(u.observed)
        condition = u.bucket == 0
        if key != "last":
            condition = sa.and_(condition, u.channel == key)
    return (
        sa.select(expr)
        .where(u.sandbox_id == sandboxes.c.id, condition)
        .correlate(sandboxes)
        .scalar_subquery()
    )


def activity_summaries(conn, ids, now):
    result = {
        key: dict(
            observed_at=now,
            terminal=None,
            mcp=None,
            last=None,
            opens=0,
            calls=0,
            requests=0,
            errors=0,
            ports={},
        )
        for key in ids
    }
    if not ids:
        return result
    ports = conn.execute(
        sa.select(a.sandbox_id, a.slot, a.revision).where(
            a.sandbox_id.in_(ids), a.integration == "exposedPorts"
        )
    )
    revisions = {}
    for key, slot, revision in ports:
        revisions[key, revision] = slot
        result[key]["ports"][slot] = {"requests": 0, "errors": 0}
    query = (
        sa.select(
            u.sandbox_id,
            u.channel,
            u.exposure,
            u.actor,
            sa.func.max(u.observed),
            sa.func.sum(u.total),
            sa.func.sum(u.errors),
        )
        .where(u.sandbox_id.in_(ids), sa.or_(u.bucket == 0, u.bucket > now - WINDOW))
        .group_by(u.sandbox_id, u.channel, u.exposure, u.actor)
    )
    for key, channel, exposure, actor, observed, total, errors in conn.execute(query):
        data = result[key]
        if actor:
            event = dict(channel=channel, actor=actor, at=observed / 1000)
            data[channel] = event
            if not data["last"] or event["at"] > data["last"]["at"]:
                data["last"] = event
        elif channel == "app":
            slot = revisions.get((key, exposure))
            if slot is not None:
                data["ports"][slot] = dict(requests=int(total), errors=int(errors))
                data["requests"] += int(total)
                data["errors"] += int(errors)
        else:
            data["opens" if channel == "terminal" else "calls"] += int(total)
    return result
