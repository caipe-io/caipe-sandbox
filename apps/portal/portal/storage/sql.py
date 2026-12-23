"""One metadata implementation for SQLite and PostgreSQL."""

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from pydantic import ValidationError

from . import (
    OPENSHELL_PROFILE_UPDATES,
    OPENSHELL_UPDATE,
    OPENSHELL_REPLACEMENTS,
    Conflict,
    Lease,
    ManifestUpdate,
    MCPConfiguration,
    NativeBinding,
    PendingOperation,
    PortalControls,
    SandboxIntent,
    SandboxRecord,
    SchemaMismatch,
    SchemaUpgradeRequired,
    StorageError,
)
from .activity import activity_summaries, save_activity
from .inventory import page_ids
from .database import DatabaseSettings
from .executions import ExecutionRecords
from .restarts import RestartRecords
from .schema import (
    app_routes,
    attachments,
    controls,
    executions,
    grants,
    leases,
    preview_launches,
    requests,
    sandboxes,
    terminal_activity,
)

# Transaction-scoped and shared by all migrators of this database.
MIGRATION_LOCK_ID = 0x706F7274616C6462
SCOPE_FIELDS = ("owner", "provider", "provider_instance", "scope")


def grant_scope(columns):
    return sa.and_(
        *(
            grants.c[field] == columns["scope_owner" if field == "owner" else field]
            for field in SCOPE_FIELDS
        )
    )


class SQLMetadataStore:
    def __init__(self, settings: DatabaseSettings):
        self.engine = settings.engine()
        self.executions = ExecutionRecords(self._transaction, self._database_time)
        self.restarts = RestartRecords(self)
        self.migration_lock_timeout_ms = settings.timeout_seconds * 1000

    def close(self):
        self.engine.dispose()

    def _database_time(self, connection):
        clock = (
            sa.func.clock_timestamp()
            if connection.dialect.name == "postgresql"
            else sa.func.current_timestamp()
        )
        value = connection.execute(sa.select(clock)).scalar_one()
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    def save_activity(self, rows):
        with self._transaction(write=True) as conn:
            save_activity(conn, rows)

    def activity_summaries(self, ids, now):
        with self._transaction() as conn:
            return activity_summaries(conn, ids, now)

    def admin_records(self, *, ids=None, **options):
        with self._transaction() as conn:
            summary = {}
            if ids is None:
                ids, summary = page_ids(conn, **options)
            query = sa.select(sandboxes).where(
                sandboxes.c.id.in_(ids), sandboxes.c.deleted_at.is_(None)
            )
            records = {str(r.id): r for r in self._records(conn, query)}
            return [records[i] for i in ids if i in records], summary

    def publish_terminal_counts(self, replica, counts, ttl):
        with self._transaction(write=True) as conn:
            now = int(self._database_time(conn).timestamp())
            conn.execute(terminal_activity.delete().where(terminal_activity.c.observed < now - ttl))
            # Each portal pod has one publisher, including while its sockets drain.
            changed = conn.execute(
                terminal_activity.update().where(terminal_activity.c.replica == replica)
                .values(observed=now, counts=counts)
            )
            if not changed.rowcount:
                conn.execute(terminal_activity.insert().values(replica=replica, observed=now, counts=counts))

    def fresh_terminal_counts(self, ttl):
        with self._transaction() as conn:
            now = int(self._database_time(conn).timestamp())
            return conn.execute(sa.select(terminal_activity).where(terminal_activity.c.observed >= now - ttl)).all()

    def acquire_lease(self, name, *, seconds):
        if not 1 <= seconds <= 3600:
            raise ValueError("Lease duration must be between 1 and 3600 seconds")
        try:
            with self._transaction(write=True) as connection:
                now = self._database_time(connection)
                lease = Lease(
                    name=name,
                    token=uuid4(),
                    expires_at=now + timedelta(seconds=seconds),
                )
                existing = (
                    connection.execute(sa.select(leases).where(leases.c.name == name))
                    .mappings()
                    .first()
                )
                if existing is None:
                    connection.execute(
                        leases.insert().values(
                            **lease.model_dump(exclude={"token"}),
                            token=str(lease.token),
                        )
                    )
                else:
                    updated = connection.execute(
                        leases.update()
                        .where(leases.c.name == name, leases.c.expires_at <= now)
                        .values(token=str(lease.token), expires_at=lease.expires_at)
                    )
                    if updated.rowcount != 1:
                        return None
                return lease
        except Conflict:
            return None

    def renew_lease(self, lease, *, seconds):
        if not 1 <= seconds <= 3600:
            raise ValueError("Lease duration must be between 1 and 3600 seconds")
        with self._transaction(write=True) as connection:
            now = self._database_time(connection)
            result = connection.execute(
                leases.update()
                .where(
                    leases.c.name == lease.name,
                    leases.c.token == str(lease.token),
                    leases.c.expires_at > now,
                )
                .values(expires_at=now + timedelta(seconds=seconds))
            )
            return result.rowcount == 1

    def release_lease(self, lease):
        with self._transaction(write=True) as connection:
            connection.execute(
                leases.delete().where(
                    leases.c.name == lease.name, leases.c.token == str(lease.token)
                )
            )

    def scope_has_sandboxes(self, provider, provider_instance, scope):
        with self._transaction() as connection:
            return connection.execute(
                sa.select(
                    sa.exists().where(
                        sandboxes.c.provider == provider,
                        sandboxes.c.provider_instance == provider_instance,
                        sandboxes.c.scope == scope,
                        sandboxes.c.deleted_at.is_(None),
                    )
                )
            ).scalar_one()

    def _check_lease(self, connection, lease):
        now = self._database_time(connection)
        query = (
            sa.select(leases.c.token)
            .where(
                leases.c.name == lease.name,
                leases.c.token == str(lease.token),
                leases.c.expires_at > now,
            )
            .with_for_update()
        )
        if connection.execute(query).scalar_one_or_none() is None:
            raise Conflict(
                "Operation ownership expired; refresh and confirm its outcome"
            )

    def _operation_revision(
        self, connection, sandbox_id, expected_revision, lease, operation_id
    ):
        if lease is None:
            return expected_revision
        if lease.name != f"sandbox/{sandbox_id}" or operation_id is None:
            raise Conflict("Operation claim does not match this sandbox")
        self._check_lease(connection, lease)
        connection.execute(
            sa.select(sandboxes.c.id)
            .where(sandboxes.c.id == str(sandbox_id))
            .with_for_update()
        )
        current = self._record(connection, sandbox_id)
        if (
            current is None
            or current.operation is None
            or current.operation.request_id != operation_id
        ):
            raise Conflict("Sandbox operation changed; refresh and retry")
        return current.revision

    def _migration_config(self, connection):
        config = Config()
        config.set_main_option(
            "script_location", str(Path(__file__).parent / "migrations")
        )
        config.attributes["connection"] = connection
        return config

    @contextmanager
    def _transaction(self, *, write=False):
        try:
            with self.engine.connect() as connection:
                connection = connection.execution_options(metadata_write=write)
                with connection.begin():
                    yield connection
        except sa.exc.IntegrityError:
            raise Conflict("Metadata identity or revision conflict") from None
        except sa.exc.SQLAlchemyError:
            raise StorageError("Metadata database is unavailable") from None

    def migrate(self):
        """Explicit operator action; normal store construction never changes the schema."""
        try:
            with self._transaction(write=True) as connection:
                if connection.dialect.name == "postgresql":
                    self._lock_migrations(connection)
                try:
                    self._check_schema(connection)
                except SchemaUpgradeRequired:
                    command.upgrade(self._migration_config(connection), "head")
        except CommandError:
            raise SchemaMismatch(
                "Metadata schema cannot be upgraded by this release"
            ) from None

    def _lock_migrations(self, connection):
        connection.execute(
            sa.text("SELECT set_config('lock_timeout', :timeout, true)"),
            {"timeout": f"{self.migration_lock_timeout_ms}ms"},
        )
        try:
            connection.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": MIGRATION_LOCK_ID},
            )
        except sa.exc.OperationalError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55P03":
                raise StorageError(
                    "Timed out waiting for another database migration; retry after it finishes"
                ) from None
            raise

    def _check_schema(self, connection):
        current = set(MigrationContext.configure(connection).get_current_heads())
        scripts = ScriptDirectory.from_config(self._migration_config(connection))
        expected = set(scripts.get_heads())
        if len(expected) != 1:
            raise SchemaMismatch(
                "Portal image must contain exactly one metadata migration head"
            )
        if current == expected:
            return
        known = {revision.revision for revision in scripts.walk_revisions()}
        if current <= known:
            raise SchemaUpgradeRequired(
                "Database schema upgrade required. Upgrade with strategy.type=Recreate "
                "so existing portal replicas stop before migrations run."
            )
        raise SchemaMismatch(
            "Database schema is newer or unknown to this portal image. "
            "Use a compatible image or restore a supported backup; Recreate cannot downgrade it."
        )

    def check_schema(self):
        with self._transaction() as connection:
            self._check_schema(connection)

    def _controls(self, connection):
        row = connection.execute(sa.select(controls)).mappings().first()
        if row is None:
            raise StorageError("Required portal controls are missing; restore metadata")
        try:
            return PortalControls(policy=row["policy"], revision=row["revision"])
        except ValidationError:
            raise StorageError("Portal administrative metadata is invalid") from None

    def get_controls(self):
        with self._transaction() as connection:
            return self._controls(connection)

    def save_controls(self, policy, *, expected_revision):
        candidate = PortalControls(policy=policy, revision=expected_revision + 1)
        with self._transaction(write=True) as connection:
            result = connection.execute(
                controls.update()
                .where(
                    controls.c.id == "global", controls.c.revision == expected_revision
                )
                .values(policy=candidate.policy, revision=candidate.revision)
            )
            if result.rowcount != 1:
                raise Conflict("Admin controls changed; refresh and retry")
            return self._controls(connection)

    def _record(self, connection, sandbox_id):
        records = self._records(
            connection, sa.select(sandboxes).where(sandboxes.c.id == str(sandbox_id))
        )
        return records[0] if records else None

    def _records(self, connection, query):
        # Read each revision and its grants in the same database snapshot.
        page = query.subquery()
        joined = (
            sa.select(
                page,
                grants.c.principal.label("grantee"),
                grants.c.role.label("grant_role"),
            )
            .outerjoin(grants, grant_scope(page.c))
            .order_by(page.c.id)
        )
        rows = {}
        for row in connection.execute(joined).mappings():
            values = dict(row)
            principal, role = values.pop("grantee"), values.pop("grant_role")
            values = rows.setdefault(values["id"], {**values, "grants": {}})
            if principal is not None:
                values["grants"][principal] = role
        records = []
        for values in rows.values():
            key, reference = values.pop("native_key"), values.pop("native_reference")
            values["binding"] = (
                NativeBinding(key=key, reference=reference) if key else None
            )
            for field in ("created_at", "updated_at", "deleted_at"):
                timestamp = values[field]
                if timestamp is None:
                    continue
                values[field] = (
                    timestamp.astimezone(UTC)
                    if timestamp.tzinfo
                    else timestamp.replace(tzinfo=UTC)
                )
            try:
                records.append(SandboxRecord.model_validate(values))
            except ValidationError:
                raise StorageError("Saved sandbox metadata is invalid") from None
        return records

    def exposed_port_entries(self, sandbox_id, slot=None, *, include_service=False):
        columns = attachments.c
        ports = sandboxes.c.manifest["integrations"]["exposedPorts"]["ports"]
        if slot is None:
            # Read intent and revisions in one snapshot, returning the manifest list only once.
            ports = sa.case((sa.func.row_number().over(order_by=columns.slot) == 1, ports))
        query = (
            sa.select(
                columns.slot,
                columns.revision,
                columns.ownership,
                columns.object_uid,
                columns.reconcile_ingress,
                app_routes.c.hostname,
                ports.label("ports"),
            )
            .select_from(attachments)
            .join(sandboxes, sandboxes.c.id == columns.sandbox_id)
            .outerjoin(app_routes, sa.and_(app_routes.c.sandbox_id == columns.sandbox_id, app_routes.c.slot == columns.slot))
            .where(
                columns.sandbox_id == str(sandbox_id),
                columns.integration == "exposedPorts",
            )
            .order_by(columns.slot)
        )
        if include_service:
            query = query.add_columns(columns.app_service)
        if slot is not None:
            query = query.where(columns.slot == str(slot))
        with self._transaction() as connection:
            rows = connection.execute(query).mappings().all()
        if not rows:
            return {}
        by_port = {str(item["port"]): item for item in rows[0]["ports"] or []}
        entries = {}
        for row in rows:
            entry = dict(row)
            del entry["ports"]
            port = by_port.get(row["slot"])
            entry["desired"] = (
                {"enabled": False} if port is None else {"enabled": True, **port}
            )
            if port and port.get("hostname") and port["hostname"] != row["hostname"]:
                entry["pending_hostname"] = port["hostname"]
            entries[row["slot"]] = entry
        return entries

    def exposed_port_ids(self, allowed_ports, *, after=None, limit=100):
        columns = attachments.c
        # A policy change can restore a desired port before its deferred check is due.
        restored = sa.and_(
            True if allowed_ports is None else columns.slot.in_([str(port) for port in allowed_ports]),
            columns.deferred_by_policy.is_(True),
            sa.exists().where(
                sandboxes.c.id == columns.sandbox_id, sandboxes.c.deleted_at.is_(None)
            ),
        )
        query = sa.select(columns.sandbox_id, columns.slot).where(
            columns.integration == "exposedPorts",
            columns.reconcile_ingress.is_(True),
            sa.or_(
                columns.next_check.is_(None),
                columns.next_check <= sa.func.now(),
                restored,
            ),
        )
        if after is not None:
            query = query.where(
                sa.tuple_(columns.sandbox_id, columns.slot) > tuple(after)
            )
        with self._transaction() as connection:
            return connection.execute(
                query.order_by(columns.sandbox_id, columns.slot).limit(limit)
            ).all()

    def app_service_slots(self, provider, prepare, *, after=None, limit=100):
        a, s = attachments.c, sandboxes.c
        # Shared routes have no Ingress work. Retired slots still need native cleanup.
        wanted = a.app_service.is_not(None)
        if prepare:
            wanted = sa.or_(wanted, sa.and_(
                s.deleted_at.is_(None), s.requested_mode == "running",
                sa.or_(a.next_check.is_(None), a.deferred_by_policy.is_(True)),
            ))
        query = (
            sa.select(a.sandbox_id, a.slot)
            .join_from(attachments, sandboxes, s.id == a.sandbox_id)
            .where(a.integration == "exposedPorts", s.provider == provider, wanted)
        )
        if after is not None:
            query = query.where(sa.tuple_(a.sandbox_id, a.slot) > tuple(after))
        with self._transaction() as connection:
            return connection.execute(query.order_by(a.sandbox_id, a.slot).limit(limit)).all()

    def save_app_service(self, record, entry, lease, receipt):
        slot = entry["slot"]
        if lease.name != f"app-service/{record.id}/{slot}":
            raise Conflict("Incorrect app service claim")
        with self._transaction(write=True) as connection:
            self._check_lease(connection, lease)
            revision = connection.execute(
                sa.select(sandboxes.c.revision)
                .where(sandboxes.c.id == str(record.id))
                .with_for_update()
            ).scalar_one_or_none()
            if revision != record.revision:
                raise Conflict("Sandbox changed while preparing app service")
            a = attachments.c
            changed = connection.execute(
                attachments.update().where(
                    a.sandbox_id == str(record.id), a.integration == "exposedPorts",
                    a.slot == slot, a.revision == entry["revision"],
                ).values(app_service=receipt)
            )
            if changed.rowcount != 1:
                raise Conflict("Exposure changed while preparing app service")

    def app_hostname_claimed(self, hostname):
        # Pending and retired names also occupy the unique hostname.
        query = sa.select(app_routes.c.hostname).where(app_routes.c.hostname == hostname)
        with self._transaction() as connection:
            return connection.execute(query).scalar_one_or_none() is not None

    def lookup_app_route(self, hostname):
        query = sa.select(app_routes.c.sandbox_id, app_routes.c.slot).where(
            app_routes.c.hostname == hostname, app_routes.c.slot.is_not(None)
        )
        with self._transaction() as connection:
            row = connection.execute(query).first()
            return (UUID(row.sandbox_id), int(row.slot)) if row else None

    def save_exposed_port(self, sandbox_id, slot, expected, desired, sandbox_revision, *, new_hostname=None, stage_ingress=False):
        with self._transaction(write=True) as connection:
            manifest = self._locked_manifest(connection, sandbox_id, sandbox_revision)
            integrations = manifest.setdefault("integrations", {})
            ports = {
                p["port"]: p
                for p in integrations.get("exposedPorts", {}).get("ports", [])
            }
            number = int(slot)
            shared = desired.get("route") == "shared"
            self._save_port_hostname(connection, sandbox_id, slot, ports.get(number, {}), desired,
                                     new_hostname, stage_ingress)
            if desired["enabled"]:
                ports[number] = {
                    "port": number,
                    "sharing": {"mode": "private", "people": []},
                    **{k: v for k, v in desired.items() if k != "enabled"},
                }
            else:
                ports.pop(number, None)
            integrations["exposedPorts"] = {
                "ports": [ports[key] for key in sorted(ports)]
            }
            self._revise(connection, sandbox_id, sandbox_revision, manifest=manifest)
            values = dict(revision=str(uuid4()), launch_hash=None, next_check=None, deferred_by_policy=False)
            if expected == "none":
                connection.execute(
                    attachments.insert().values(
                        sandbox_id=str(sandbox_id),
                        integration="exposedPorts",
                        slot=str(slot),
                        ownership=str(uuid4()),
                        reconcile_ingress=not shared,
                        **values,
                    )
                )
            elif (
                connection.execute(
                    attachments.update()
                    .where(
                        attachments.c.sandbox_id == str(sandbox_id),
                        attachments.c.integration == "exposedPorts",
                        attachments.c.slot == str(slot),
                        attachments.c.revision == expected,
                    )
                    .values(**values, **({"reconcile_ingress": True} if desired["enabled"] and not shared else {}))
                ).rowcount
                != 1
            ):
                raise Conflict("Exposure changed; refresh the panel")

    def _save_port_hostname(self, connection, sandbox_id, slot, previous, desired, new_hostname, stage_ingress):
        shared = desired.get("route") == "shared"
        old_requested = previous.get("hostname")
        reservation = app_routes.update().where(
            app_routes.c.hostname == old_requested,
            app_routes.c.sandbox_id == str(sandbox_id), app_routes.c.slot.is_(None),
        )
        if old_requested and (new_hostname or not desired["enabled"]):
            connection.execute(reservation.values(sandbox_id=None))
        # A reservation has a sandbox but no slot. Only active rows route traffic.
        if stage_ingress:
            # Legacy Ingresses derive their active hostname from the sandbox and port.
            active = connection.execute(sa.select(app_routes.c.hostname).where(
                app_routes.c.sandbox_id == str(sandbox_id), app_routes.c.slot == str(slot)
            )).scalar_one_or_none()
            if active is None:
                domain = new_hostname.partition(".")[2]
                active = f"s-{UUID(str(sandbox_id)).hex}-p{slot}.{domain}"
                connection.execute(app_routes.insert().values(
                    hostname=active, sandbox_id=str(sandbox_id), slot=str(slot)
                ))
        elif new_hostname or not ((shared or desired.get("hostname")) and desired["enabled"]):
            connection.execute(app_routes.update().where(
                app_routes.c.sandbox_id == str(sandbox_id), app_routes.c.slot == str(slot)
            ).values(sandbox_id=None, slot=None))
        if new_hostname:
            try:
                connection.execute(app_routes.insert().values(
                    hostname=new_hostname, sandbox_id=str(sandbox_id), slot=None if stage_ingress else str(slot)
                ))
            except sa.exc.IntegrityError:
                raise Conflict("App URL already claimed or retired. Choose a new name or generate another link.") from None
        elif old_requested and desired["enabled"] and previous.get("sharing") != desired.get("sharing"):
            # Never broaden access on a retiring hostname.
            pending = connection.execute(sa.select(app_routes.c.hostname).where(
                app_routes.c.hostname == old_requested, app_routes.c.sandbox_id == str(sandbox_id),
                app_routes.c.slot.is_(None),
            )).scalar_one_or_none()
            if pending:
                self._activate_ingress_hostname(connection, sandbox_id, slot, pending)

    @staticmethod
    def _activate_ingress_hostname(connection, sandbox_id, slot, hostname):
        routes = app_routes.c
        connection.execute(app_routes.update().where(
            routes.sandbox_id == str(sandbox_id), routes.slot == str(slot),
        ).values(sandbox_id=None, slot=None))
        activated = connection.execute(app_routes.update().where(
            routes.hostname == hostname, routes.sandbox_id == str(sandbox_id), routes.slot.is_(None),
        ).values(slot=str(slot)))
        if activated.rowcount != 1:
            raise Conflict("Replacement hostname is no longer reserved")

    def activate_ingress_hostname(self, sandbox_id, entry, sandbox_revision):
        with self._transaction(write=True) as connection:
            manifest = self._locked_manifest(connection, sandbox_id, sandbox_revision)
            port = next((p for p in manifest["integrations"]["exposedPorts"]["ports"]
                         if str(p["port"]) == entry["slot"]), None)
            if not port or port.get("hostname") != entry["pending_hostname"]:
                raise Conflict("Replacement hostname changed")
            self._activate_ingress_hostname(connection, sandbox_id, entry["slot"], entry["pending_hostname"])

    def bind_attachment_object(self, sandbox_id, integration, slot, previous, current):
        with self._transaction(write=True) as connection:
            changed = connection.execute(
                attachments.update()
                .where(
                    attachments.c.sandbox_id == str(sandbox_id),
                    attachments.c.integration == integration,
                    attachments.c.slot == str(slot),
                    attachments.c.object_uid == previous,
                )
                .values(object_uid=current)
            )
            if changed.rowcount != 1:
                raise Conflict("Attached object identity changed")

    def defer_attachment_check(self, sandbox_id, integration, slot, revision, *, by_policy=False):
        # Revisit confirmed deletions occasionally in case a delayed native create arrives.
        with self._transaction(write=True) as connection:
            connection.execute(
                attachments.update()
                .where(
                    attachments.c.sandbox_id == str(sandbox_id),
                    attachments.c.integration == integration,
                    attachments.c.slot == str(slot),
                    attachments.c.revision == revision,
                )
                .values(next_check=datetime.now(UTC) + timedelta(hours=1), deferred_by_policy=by_policy)
            )

    def preview_launch(self, sandbox_id, revision, digest, *, redeem=False):
        live = (
            sa.select(attachments.c.revision)
            .where(
                attachments.c.sandbox_id == str(sandbox_id),
                attachments.c.integration == "exposedPorts",
                attachments.c.revision == revision,
            )
            .with_for_update()
        )
        with self._transaction(write=True) as connection:
            if connection.execute(live).scalar_one_or_none() is None:
                return False
            now = datetime.now(UTC)
            if redeem:
                consumed = connection.execute(
                    preview_launches.delete().where(
                        preview_launches.c.digest == digest,
                        preview_launches.c.revision == revision,
                        preview_launches.c.expires > now,
                    )
                ).rowcount
                if consumed:
                    return True
                # A ticket issued by an older portal replica can still be in flight.
                return (
                    connection.execute(
                        attachments.update()
                        .where(
                            attachments.c.sandbox_id == str(sandbox_id),
                            attachments.c.revision == revision,
                            attachments.c.launch_hash == digest,
                        )
                        .values(launch_hash=None)
                    ).rowcount
                    == 1
                )
            connection.execute(
                preview_launches.delete().where(preview_launches.c.expires <= now)
            )
            connection.execute(
                preview_launches.insert().values(
                    digest=digest,
                    revision=revision,
                    expires=now + timedelta(seconds=30),
                )
            )
            return True

    def get_sandbox(self, sandbox_id):
        with self._transaction() as connection:
            return self._record(connection, sandbox_id)

    def find_creation(self, owner, request_id):
        with self._transaction() as connection:
            key = connection.execute(
                sa.select(requests.c.sandbox_id).where(
                    requests.c.owner == owner, requests.c.request_id == str(request_id)
                )
            ).scalar_one_or_none()
            return self._record(connection, key) if key else None

    def find_sandbox(self, name, *, owner=None, scope=None, scope_owner=None):
        query = sa.select(sandboxes).where(
            sandboxes.c.name == name, sandboxes.c.deleted_at.is_(None)
        )
        if owner is not None:
            query = query.where(sandboxes.c.owner == owner)
        if scope is not None:
            query = query.where(sandboxes.c.scope == scope)
        if scope_owner is not None:
            query = query.where(sandboxes.c.scope_owner == scope_owner)
        with self._transaction() as connection:
            records = self._records(connection, query.limit(2))
            if len(records) > 1:
                raise Conflict("Sandbox name is ambiguous; specify its owner and scope")
            return records[0] if records else None

    def _page(self, *, after, limit, include_deleted=False):
        if not 1 <= limit <= 200:
            raise ValueError("Page size must be between 1 and 200")
        query = sa.select(sandboxes)
        if not include_deleted:
            query = query.where(sandboxes.c.deleted_at.is_(None))
        if after is not None:
            query = query.where(sandboxes.c.id > str(after))
        return query.order_by(sandboxes.c.id).limit(limit)

    def list_sandboxes(
        self, *, after=None, limit=100, owner=None, include_deleted=False
    ):
        with self._transaction() as connection:
            query = self._page(
                after=after, limit=limit, include_deleted=include_deleted
            )
            if owner is not None:
                query = query.where(sandboxes.c.owner == owner)
            return self._records(connection, query)

    def list_scopes(self):
        columns = [
            sandboxes.c[field]
            for field in ("provider", "provider_instance", "scope", "scope_owner")
        ]
        with self._transaction() as connection:
            query = (
                sa.select(*columns, sa.func.count().label("count"))
                .where(sandboxes.c.deleted_at.is_(None))
                .group_by(*columns)
                .order_by(*columns)
            )
            return [dict(row) for row in connection.execute(query).mappings()]

    def clear_scope_grants(self, provider, provider_instance, scope):
        with self._transaction(write=True) as connection:
            connection.execute(
                grants.delete().where(
                    grants.c.provider == provider,
                    grants.c.provider_instance == provider_instance,
                    grants.c.scope == scope,
                )
            )

    def get_scope_grants(self, owner, provider, provider_instance, scope):
        with self._transaction() as connection:
            query = sa.select(grants.c.principal, grants.c.role).where(
                grants.c.owner == owner,
                grants.c.provider == provider,
                grants.c.provider_instance == provider_instance,
                grants.c.scope == scope,
            )
            return dict(connection.execute(query).all())

    def list_authorized_sandboxes(self, principal, *, after=None, limit=100):
        visible = sa.or_(
            sandboxes.c.owner == principal,
            sandboxes.c.scope_owner == principal,
            sa.exists().where(
                grant_scope(sandboxes.c), grants.c.principal == principal
            ),
        )
        query = self._page(after=after, limit=limit).where(visible)
        with self._transaction() as connection:
            return self._records(connection, query)

    def _check_quota(
        self, connection, owner, candidate, quota, retained, excluding=None
    ):
        if not quota:
            return
        if connection.dialect.name == "postgresql":
            connection.execute(
                sa.text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": f"{self.migration_lock_timeout_ms}ms"},
            )
            key = int.from_bytes(
                hashlib.sha256(("quota/" + owner).encode()).digest()[:8],
                "big",
                signed=True,
            )
            connection.execute(
                sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": key}
            )
        query = sa.select(sandboxes.c.resource_usage).where(
            sandboxes.c.owner == owner, sandboxes.c.deleted_at.is_(None)
        )
        if excluding:
            query = query.where(sandboxes.c.id != str(excluding))
        totals = {key: Decimal(value) for key, value in (retained or {}).items()}
        for usage in [candidate, *connection.execute(query).scalars()]:
            for key, value in usage.items():
                totals[key] = totals.get(key, Decimal(0)) + Decimal(value)
        for key, limit in quota.items():
            if totals.get(key, Decimal(0)) > Decimal(limit):
                if key == "count/sandboxes.agents.x-k8s.io":
                    raise Conflict(
                        f"You have reached your limit of {limit} micro VMs. "
                        "Suspended micro VMs and unfinished creations also count. "
                        "Delete a micro VM to free a slot."
                    )
                raise Conflict(f"Owner resource quota exceeded: {key}")

    def reserve_create(
        self, intent: SandboxIntent, request_id, *, quota=None, retained_usage=None
    ):
        request_id = UUID(str(request_id))
        payload = json.dumps(
            intent.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        request = sa.and_(
            requests.c.owner == intent.owner, requests.c.request_id == str(request_id)
        )
        try:
            with self._transaction(write=True) as connection:
                self._check_quota(
                    connection,
                    intent.owner,
                    intent.resource_usage,
                    quota,
                    retained_usage,
                )
                now = datetime.now(UTC)
                connection.execute(
                    sandboxes.insert().values(
                        **intent.model_dump(mode="json"),
                        operation=PendingOperation(
                            kind="create", request_id=request_id, actor=intent.owner
                        ).model_dump(mode="json"),
                        revision=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
                connection.execute(
                    requests.insert().values(
                        owner=intent.owner,
                        request_id=str(request_id),
                        fingerprint=fingerprint,
                        sandbox_id=str(intent.id),
                    )
                )
                return self._record(connection, intent.id)
        except Conflict:
            with self._transaction() as connection:
                saved = (
                    connection.execute(sa.select(requests).where(request))
                    .mappings()
                    .first()
                )
                if saved is None:
                    raise
                if saved["fingerprint"] != fingerprint:
                    raise Conflict(
                        "Creation request or sandbox name is already in use"
                    ) from None
                return self._record(connection, saved["sandbox_id"])

    def _locked_manifest(self, connection, sandbox_id, revision):
        row = connection.execute(
            sa.select(sandboxes.c.revision, sandboxes.c.manifest)
            .where(sandboxes.c.id == str(sandbox_id), sandboxes.c.deleted_at.is_(None))
            .with_for_update()
        ).one_or_none()
        if row is None or row.revision != revision:
            raise Conflict("Sandbox changed; refresh and retry")
        return row.manifest

    def _with_saved_integrations(
        self, connection, sandbox_id, revision, provider_manifest
    ):
        saved = self._locked_manifest(connection, sandbox_id, revision)
        manifest = {k: v for k, v in provider_manifest.items() if k != "integrations"}
        if "integrations" in saved:
            manifest["integrations"] = saved["integrations"]
        return manifest

    def _revise(self, connection, sandbox_id, expected_revision, **values):
        result = connection.execute(
            sandboxes.update()
            .where(
                sandboxes.c.id == str(sandbox_id),
                sandboxes.c.revision == expected_revision,
            )
            .values(
                **values, revision=expected_revision + 1, updated_at=datetime.now(UTC)
            )
        )
        if result.rowcount != 1:
            raise Conflict("Sandbox changed; refresh and retry")

    def confirm_binding(
        self,
        sandbox_id,
        binding: NativeBinding,
        *,
        expected_revision,
        lease=None,
        operation_id=None,
    ):
        with self._transaction(write=True) as connection:
            expected_revision = self._operation_revision(
                connection, sandbox_id, expected_revision, lease, operation_id
            )
            current = self._record(connection, sandbox_id)
            if current is not None and current.binding == binding:
                return current
            if current is not None and current.binding is not None:
                raise Conflict("Sandbox is already bound to another native identity")
            self._revise(
                connection,
                sandbox_id,
                expected_revision,
                native_key=binding.key,
                native_reference=binding.reference,
                operation=None,
            )
            return self._record(connection, sandbox_id)

    def _replacement(self, connection, sandbox_id, expected_revision, lease, operation_id):
        if not lease or not operation_id:
            raise Conflict("Replacement requires an active sandbox lease")
        revision = self._operation_revision(
            connection, sandbox_id, expected_revision, lease, operation_id
        )
        current = self._record(connection, sandbox_id)
        if (
            not current
            or not current.binding
            or current.deleted_at
            or current.provider != "openShell"
            or not current.operation
            or (
                current.requested_mode != "suspended"
                and current.operation.parameters.get("method") != OPENSHELL_UPDATE
            )
            or current.operation.kind != "configure"
            or current.operation.parameters.get("method") not in OPENSHELL_REPLACEMENTS
            or current.operation.parameters.get("source", {}).get("native_uid")
            != current.binding.key
        ):
            raise Conflict(
                "Sandbox is no longer bound to the planned replacement source"
            )
        return current, revision

    def checkpoint_update(
        self, sandbox_id, parameters, *, expected_revision, lease, operation_id, error=None
    ):
        with self._transaction(write=True) as connection:
            revision = self._operation_revision(
                connection, sandbox_id, expected_revision, lease, operation_id
            )
            current = self._record(connection, sandbox_id)
            saved = current.operation.parameters
            if (
                not lease or saved.get("method") != OPENSHELL_UPDATE
                or parameters.get("method") != OPENSHELL_UPDATE
                or saved.get("target_id") != parameters.get("target_id")
                or (
                    saved["phase"] != parameters["phase"]
                    and (saved["phase"], parameters["phase"]) != ("stop", "replace")
                )
            ):
                raise Conflict("Update phase changed. Refresh the sandbox")
            params = {**parameters, "_error": error}
            operation = current.operation.model_copy(update={
                "state": "needs_attention" if error else "pending", "parameters": params,
            })
            self._revise(
                connection, sandbox_id, revision, operation=operation.model_dump(mode="json")
            )
            return self._record(connection, sandbox_id)

    def resume_replacement(
        self, sandbox_id, *, expected_revision, lease, operation_id, target_id=None
    ):
        with self._transaction(write=True) as connection:
            current, revision = self._replacement(
                connection, sandbox_id, expected_revision, lease, operation_id
            )
            parameters = dict(current.operation.parameters)
            parameters.pop("_error", None)
            if target_id is not None:
                if (
                    parameters["method"] not in OPENSHELL_PROFILE_UPDATES
                    or parameters.get("target_id", target_id) != target_id
                    or not target_id
                ):
                    raise Conflict("Replacement target changed")
                parameters.update(phase="verify", target_id=target_id)
                parameters.pop("retry_at", None)
            operation = current.operation.model_copy(
                update={"state": "pending", "parameters": parameters}
            )
            self._revise(
                connection, sandbox_id, revision, operation=operation.model_dump(mode="json")
            )
            return self._record(connection, sandbox_id)

    def finish_replacement(
        self,
        sandbox_id,
        binding,
        resource_usage,
        *,
        expected_revision,
        lease,
        operation_id,
    ):
        with self._transaction(write=True) as connection:
            current, revision = self._replacement(
                connection, sandbox_id, expected_revision, lease, operation_id
            )
            if (
                binding.key == current.binding.key
                or binding.reference.get("uid") != binding.key
                or binding.reference.get("sandbox_id")
                == current.binding.reference.get("sandbox_id")
                or any(
                    binding.reference.get(k) != current.binding.reference.get(k)
                    for k in ("name", "namespace", "gateway_id")
                )
            ):
                raise Conflict("Invalid native identity for replacement")
            updates = {}
            params = current.operation.parameters
            pending = None
            if params["method"] in OPENSHELL_PROFILE_UPDATES:
                target = params["target_profile"]
                if binding.reference["sandbox_id"] != params.get("target_id"):
                    raise Conflict("Unverified replacement target")
                if current.profile_snapshot["revision"] != params["source_revision"]:
                    raise Conflict("Applied profile changed during replacement")
                # Merge against the locked row so concurrent integration edits survive.
                updates["manifest"] = {**current.manifest, "spec": target["spec"]}
                updates["profile_snapshot"] = target
                if current.requested_mode == "running":
                    # Persist the outstanding boot check in the same commit as the binding.
                    pending = current.operation.model_dump(mode="json")
                    pending["parameters"] = {
                        "method": OPENSHELL_UPDATE, "phase": "restore",
                        "target_id": params["target_id"], "deadline": params["deadline"],
                    }
            self._revise(
                connection,
                sandbox_id,
                revision,
                native_key=binding.key,
                native_reference=binding.reference,
                resource_usage=resource_usage,
                operation=pending,
                **updates,
            )
            return self._record(connection, sandbox_id)

    def revise_manifest(
        self, sandbox_id, manifest, *, expected_revision, requested_mode
    ):
        candidate = ManifestUpdate(manifest=manifest, requested_mode=requested_mode)
        with self._transaction(write=True) as connection:
            self._revise(
                connection,
                sandbox_id,
                expected_revision,
                manifest=self._with_saved_integrations(connection, sandbox_id, expected_revision, candidate.manifest),
                requested_mode=candidate.requested_mode,
            )
            return self._record(connection, sandbox_id)

    def set_scope_grants(self, sandbox_id, members, *, expected_revision):
        if any(
            not isinstance(p, str)
            or not 1 <= len(p) <= 254
            or role not in {"view", "shell"}
            for p, role in members.items()
        ):
            raise ValueError("Sharing grants require principals and view/shell roles")
        with self._transaction(write=True) as connection:
            current = self._record(connection, sandbox_id)
            if current is None or current.deleted_at:
                raise Conflict("Sandbox no longer exists")
            identity = {
                field: getattr(current, "scope_owner" if field == "owner" else field)
                for field in SCOPE_FIELDS
            }
            if connection.dialect.name == "postgresql":
                connection.execute(
                    sa.text("SELECT set_config('lock_timeout', :timeout, true)"),
                    {"timeout": f"{self.migration_lock_timeout_ms}ms"},
                )
                key = int.from_bytes(
                    hashlib.sha256(
                        json.dumps(identity, sort_keys=True).encode()
                    ).digest()[:8],
                    "big",
                    signed=True,
                )
                connection.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": key}
                )
            if current.scope_owner in members:
                raise ValueError("The owner already has access")
            self._revise(connection, sandbox_id, expected_revision)
            siblings = sa.and_(
                *(
                    sandboxes.c["scope_owner" if field == "owner" else field] == value
                    for field, value in identity.items()
                )
            )
            connection.execute(
                sandboxes.update()
                .where(
                    siblings,
                    sandboxes.c.id != str(sandbox_id),
                    sandboxes.c.deleted_at.is_(None),
                )
                .values(revision=sandboxes.c.revision + 1, updated_at=datetime.now(UTC))
            )
            connection.execute(
                grants.delete().where(
                    *(grants.c[field] == value for field, value in identity.items())
                )
            )
            if members:
                connection.execute(
                    grants.insert(),
                    [
                        {
                            **identity,
                            "principal": principal,
                            "role": role,
                        }
                        for principal, role in members.items()
                    ],
                )
            # Latch revocation even if access is granted again before the next worker sweep.
            removed = [
                actor for actor, role in current.grants.items()
                if role == "shell" and members.get(actor) != "shell"
            ]
            if removed:
                affected = sa.exists().where(
                    siblings,
                    sandboxes.c.id == executions.c.sandbox_id,
                    sandboxes.c.owner != executions.c.actor,
                    sandboxes.c.scope_owner != executions.c.actor,
                )
                connection.execute(
                    executions.update()
                    .where(executions.c.slot.is_not(None), executions.c.actor.in_(removed), affected)
                    .values(cancel_requested=True, due=0)
                )
            return self._record(connection, sandbox_id)

    def save_sandbox_control(self, sandbox_id, control, *, expected_revision):
        with self._transaction(write=True) as connection:
            self._revise(connection, sandbox_id, expected_revision, control=control)
            return self._record(connection, sandbox_id)

    def save_schedule(self, sandbox_id, schedule, *, expected_revision):
        with self._transaction(write=True) as connection:
            self._revise(
                connection, sandbox_id, expected_revision,
                scheduled_update=schedule.model_dump(mode="json") if schedule else None,
            )
            return self._record(connection, sandbox_id)

    def save_profile_snapshot(self, sandbox_id, snapshot, *, expected_revision, consume_schedule=False):
        with self._transaction(write=True) as connection:
            self._revise(
                connection, sandbox_id, expected_revision, profile_snapshot=snapshot,
                **({"scheduled_update": None} if consume_schedule else {}),
            )
            return self._record(connection, sandbox_id)

    def save_mcp(self, sandbox_id, configuration, *, expected_revision):
        value = MCPConfiguration.model_validate(configuration)
        with self._transaction(write=True) as connection:
            manifest = self._locked_manifest(connection, sandbox_id, expected_revision)
            manifest.setdefault("integrations", {})["mcp"] = value.model_dump()
            changes = {"manifest": manifest}
            if not value.enabled:
                schedule = self._record(connection, sandbox_id).scheduled_update
                if schedule and schedule.via_mcp:
                    changes["scheduled_update"] = {**schedule.model_dump(mode="json"), "review_required": True}
            self._revise(connection, sandbox_id, expected_revision, **changes)
            if not value.enabled:
                connection.execute(
                    executions.update()
                    .where(executions.c.sandbox_id == str(sandbox_id), executions.c.slot.is_not(None))
                    .values(cancel_requested=True, due=0)
                )
            return self._record(connection, sandbox_id)

    def begin_operation(
        self,
        sandbox_id,
        operation,
        *,
        expected_revision,
        manifest,
        requested_mode,
        resource_usage,
        quota=None,
        retained_usage=None,
        replace_operation_id=None,
    ):
        candidate = ManifestUpdate(manifest=manifest, requested_mode=requested_mode)
        with self._transaction(write=True) as connection:
            current = self._record(connection, sandbox_id)
            if current is None or current.deleted_at:
                raise Conflict(
                    "This micro VM has an unfinished action. Use its Retry button before starting another action."
                )
            if current.operation and not (
                current.operation.request_id == replace_operation_id
                and current.operation.kind == operation.kind == "integration"
                and current.operation.state == "needs_attention"
            ):
                raise Conflict(
                    "This micro VM has an unfinished action. Use its Retry button before starting another action."
                )
            self._check_quota(
                connection,
                current.owner,
                resource_usage,
                quota,
                retained_usage,
                sandbox_id,
            )
            self._revise(
                connection,
                sandbox_id,
                expected_revision,
                manifest=self._with_saved_integrations(connection, sandbox_id, expected_revision, candidate.manifest),
                requested_mode=candidate.requested_mode,
                resource_usage=resource_usage,
                operation=operation.model_dump(mode="json"),
                **({"scheduled_update": None} if operation.kind == "delete"
                   or operation.live_profile_update
                   or operation.parameters.get("method") in OPENSHELL_PROFILE_UPDATES else {}),
            )
            return self._record(connection, sandbox_id)

    def finish_operation(
        self,
        sandbox_id,
        *,
        expected_revision,
        resource_usage,
        restore_manifest=None,
        deleted=False,
        lease=None,
        operation_id=None,
    ):
        try:
            with self._transaction(write=True) as connection:
                expected_revision = self._operation_revision(
                    connection, sandbox_id, expected_revision, lease, operation_id
                )
                current = self._record(connection, sandbox_id)
                if current is None or current.deleted_at or current.operation is None:
                    raise Conflict("Sandbox operation changed; refresh and retry")
                cancelled_creation = (
                    lease is not None
                    and current.binding is None
                    and current.operation.kind == "create"
                    and current.operation.state == "needs_attention"
                    and current.operation.parameters.get("_creation_rejected") is True
                )
                if (
                    deleted
                    and current.operation.kind != "delete"
                    and not cancelled_creation
                ):
                    raise Conflict("Deletion has not been requested")
                restored = {}
                if restore_manifest is not None:
                    if current.operation.kind != "integration":
                        raise Conflict("Only an integration edit can be rolled back")
                    restored["manifest"] = self._with_saved_integrations(
                        connection, sandbox_id, expected_revision, restore_manifest
                    )
                elif current.operation.live_profile_update:
                    restored["profile_snapshot"] = current.operation.parameters["target_profile"]
                self._revise(
                    connection,
                    sandbox_id,
                    expected_revision,
                    **restored,
                    operation=None,
                    resource_usage=resource_usage,
                    deleted_at=datetime.now(UTC) if deleted else None,
                )
                if deleted:
                    connection.execute(app_routes.update().where(
                        app_routes.c.sandbox_id == str(sandbox_id)
                    ).values(sandbox_id=None, slot=None))
                return self._record(connection, sandbox_id)
        except Conflict:
            # Concurrent inventory reads can confirm the same completed deletion.
            current = self.get_sandbox(sandbox_id) if deleted else None
            if current is not None and current.deleted_at:
                return current
            raise

    def operation_needs_attention(
        self,
        sandbox_id,
        *,
        expected_revision,
        error=None,
        creation_rejected=False,
        lease=None,
        operation_id=None,
    ):
        with self._transaction(write=True) as connection:
            expected_revision = self._operation_revision(
                connection, sandbox_id, expected_revision, lease, operation_id
            )
            current = self._record(connection, sandbox_id)
            if current is None or current.operation is None:
                raise Conflict("Sandbox operation changed; refresh and retry")
            operation = current.operation.model_copy(
                update={
                    "state": "needs_attention",
                    "parameters": {
                        **current.operation.parameters,
                        "_error": error,
                        **(
                            {"_creation_rejected": True}
                            if creation_rejected and current.operation.kind == "create"
                            else {}
                        ),
                    },
                }
            )
            self._revise(
                connection,
                sandbox_id,
                expected_revision,
                operation=operation.model_dump(mode="json"),
            )
            return self._record(connection, sandbox_id)
