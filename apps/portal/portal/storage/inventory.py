"""Admin inventory queries operate on saved intent before provider observation."""

import base64
import hashlib
import json
import time
from datetime import datetime
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, Field

from . import OPENSHELL_UPDATE
from .activity import activity_order
from .schema import sandboxes

s = sandboxes.c
profile = s.profile_snapshot["id"].as_string()
revision = s.profile_snapshot["revision"].as_string()


class Page(BaseModel):
    limit: int = Field(default=25, ge=1, le=50)
    after: str = Field(default="", max_length=2048)
    q: str = Field(default="", max_length=256)
    profile: str = Field(default="", max_length=128)
    ports: Literal["", "private", "link", "people"] = ""
    update: list[Literal["scheduled", "available"]] = Field(
        default_factory=list, max_length=2
    )
    sort: Literal[
        "created",
        "name",
        "owner",
        "profile",
        "ports",
        "update",
        "last",
        "terminal",
        "mcp",
        "traffic",
        "opens",
        "calls",
    ] = "created"
    direction: Literal["asc", "desc"] = "desc"

    def signature(self):
        return hashlib.sha256(
            self.model_dump_json(exclude={"after"}).encode()
        ).hexdigest()[:16]

    def cursor(self, value, identity):
        raw = json.dumps(
            [self.signature(), value, identity], default=str, ensure_ascii=False
        )
        return base64.urlsafe_b64encode(raw.encode()).decode()

    def anchor(self):
        try:
            sig, value, identity = json.loads(
                base64.b64decode(self.after, altchars=b"-_", validate=True)
            )
            if sig != self.signature() or not isinstance(identity, str):
                raise ValueError
            if self.sort == "created":
                value = datetime.fromisoformat(value)
            elif self.sort in {"owner", "name", "profile"}:
                if not isinstance(value, str) or "\x00" in value:
                    raise ValueError
                value.encode("utf-8")
            elif type(value) is not int or not -(2**63) <= value < 2**63:
                raise ValueError
            return value, str(UUID(identity))
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise ValueError("Invalid inventory cursor") from None


def port_count(dialect, mode=""):
    ports = s.manifest["integrations"]["exposedPorts"]["ports"]
    expand = (
        sa.func.json_array_elements if dialect == "postgresql" else sa.func.json_each
    )
    elements = expand(ports).table_valued("value")
    query = (
        sa.select(sa.func.count())
        .select_from(elements)
        .where(elements.c.value.is_not(None))
        .correlate(sandboxes)
    )
    if mode:
        saved = sa.type_coerce(elements.c.value, sa.JSON)["sharing"]["mode"].as_string()
        query = query.where(sa.func.coalesce(saved, "private") == mode)
    return query.scalar_subquery()


def update_kind(revisions, max_delay, mcp, now):
    # Mirror scheduled_updates.status without fetching or rendering provider manifests.
    current = sa.case(revisions, value=profile, else_=None) if revisions else sa.null()
    method = s.operation["parameters"]["method"].as_string()
    available = sa.and_(
        current.is_not(None),
        sa.func.coalesce(revision, "") != current,
        sa.func.coalesce(method, "") != OPENSHELL_UPDATE,
    )
    plan = s.scheduled_update
    scheduled = sa.and_(
        available,
        plan["review_required"].as_boolean().is_(False),
        plan["owner"].as_string() == s.owner,
        plan["profile_revision"].as_string() == current,
        plan["running"].as_boolean() == (s.requested_mode == "running"),
        plan["latest_start"].as_float() > now,
        plan["scheduled_for"].as_float() + max_delay * 3600 > now,
        sa.or_(
            plan["via_mcp"].as_boolean().is_(False),
            sa.and_(
                mcp, s.manifest["integrations"]["mcp"]["enabled"].as_boolean().is_(True)
            ),
        ),
    )
    return sa.case((scheduled, 2), (available, 1), else_=0)


def page_ids(conn, page, revisions, max_delay, mcp):
    now = time.time()
    dialect = conn.dialect.name
    live = s.deleted_at.is_(None)
    links = port_count(dialect, "link")
    total, link_ports = conn.execute(
        sa.select(sa.func.count(), sa.func.coalesce(sa.func.sum(links), 0))
        .select_from(sandboxes)
        .where(live)
    ).one()
    query = sa.select(s.id).where(live)
    if page.q.strip():
        fields = [
            s.title,
            s.name,
            s.id,
            s.scope,
            s.owner,
            profile,
            revision,
            s.profile_snapshot["definition"]["title"].as_string(),
        ]
        query = query.where(
            sa.or_(
                *(
                    sa.func.lower(col).contains(page.q.strip().lower(), autoescape=True)
                    for col in fields
                )
            )
        )
    if page.profile:
        query = query.where(profile == page.profile)
    if page.ports:
        query = query.where(port_count(dialect, page.ports) > 0)
    if page.update or page.sort == "update":
        kind = update_kind(revisions, max_delay, mcp, now)
        if page.update:
            query = query.where(
                kind.in_([2 if u == "scheduled" else 1 for u in page.update])
            )
    matching = conn.scalar(sa.select(sa.func.count()).select_from(query.subquery()))
    sorts = {
        "created": s.created_at,
        "name": sa.func.lower(s.title),
        "owner": sa.func.lower(s.owner),
        "profile": sa.func.coalesce(profile, ""),
        "ports": port_count(dialect),
    }
    descending = page.direction == "desc"
    if page.sort == "update":
        key = kind
    elif page.sort in sorts:
        key = sorts[page.sort]
    else:
        metric = activity_order(page.sort, int(now))
        missing = (
            0
            if page.sort in {"opens", "calls", "traffic"}
            else (-1 if descending else 2**63 - 1)
        )
        key = sa.func.coalesce(metric, missing)
    ranked = query.add_columns(key.label("value")).subquery()
    value = ranked.c.value
    ordered = sa.select(ranked)
    if page.after:
        last, identity = page.anchor()
        ordered = ordered.where(
            sa.or_(
                value < last if descending else value > last,
                sa.and_(value == last, ranked.c.id > identity),
            )
        )
    rows = conn.execute(
        ordered.order_by(
            value.desc() if descending else value.asc(), ranked.c.id
        ).limit(page.limit + 1)
    ).all()
    cursor = None
    if len(rows) > page.limit:
        rows.pop()
        cursor = page.cursor(rows[-1].value, rows[-1].id)
    return [row.id for row in rows], dict(
        page=dict(matching=matching, next_after=cursor),
        fleet=dict(total=total, link_ports=int(link_ports)),
    )
