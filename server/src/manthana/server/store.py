"""ServerStore — multi-tenant persistence for the org server.

Same document-store pattern as the local store (typed index columns +
authoritative ``data`` JSON; UTC-normalized timestamps for correct ordering).

Tenant isolation (defense-in-depth, post-review):
  * Stored primary keys are **org-namespaced** (``org::id``) so a compaction id
    from one org can never collide with / overwrite another org's row.
  * Reads are **org-scoped** (and ``get_owned_*`` also team-scoped).
  * The server is **fail-closed on release**: only ``released=True`` compactions
    are stored as released and only released rows are ever returned.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from copy import copy
from datetime import UTC, date, datetime, timedelta
from functools import partial
from typing import Any

import jwt
from manthana.schemas import BaseCompaction, CompactionAdapter, KnowledgeNote, NoteStatus
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, inspect, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session as DBSession
from sqlmodel import SQLModel, col, select

from .db import MEMORY_URLS, create_db_engine
from .directory import foundation_phase
from .evidence import sweep_purged
from .identity import GOOGLE_ISSUER, ROLES, find_user, google_key, register_google
from .migrations.runner import migrate, require_head, target_schema
from .raw_lock import raw_scope
from .storage import ObjectStore
from .tables import (
    SERVER_TABLES,
    ActionQueueRow,
    ActorRow,
    ConsolidationStateRow,
    DirectoryJournalRow,
    EnrichmentStateRow,
    FounderQueryAuditRow,
    IdentityRow,
    InviteRow,
    JobReceiptRow,
    JobRow,
    KnowledgeEdgeRow,
    KnowledgeNoteRow,
    KnowledgeNoteVectorRow,
    LlmUsagePurposeRow,
    LlmUsageRow,
    OrgConsentRow,
    OrgDomainRow,
    OrgPrivacyRow,
    OrgQuotaRow,
    OrgRow,
    ProjectActorRow,
    ProjectIdRow,
    ProjectOverviewStateRow,
    ProjectTeamRow,
    PurgeAuditRow,
    RawTranscriptRow,
    RawUploadIntentRow,
    ReleasedCompactionRow,
    ReleasedCompactionVectorRow,
    RevokedTokenRow,
    RoomMembershipRow,
    TeamRow,
)

#: Tables carrying ``org_id`` that ``delete_org`` deliberately does NOT sweep.
#:
#: ``revoked_token`` holds the kill-switch blocklist. Deleting an entry can only
#: ever RE-ENABLE a credential, which is the wrong direction for a security
#: control, and the rows hold sha256 hashes rather than anything belonging to the
#: tenant. They cost nothing to keep and are dangerous to drop.
_DELETE_ORG_KEEP = frozenset({"revoked_token"})


class NoteNotFoundError(ValueError):
    """There is no such note in the requested project."""


class StaleNoteError(ValueError):
    """The requested revision changed before the write could be published."""

    def __init__(self, head: KnowledgeNote | None) -> None:
        super().__init__("This note changed. Reload the current version.")
        self.head = head


class RetiredProjectIdError(ValueError):
    """A deleted project's ID cannot identify a new tenant."""


class OrgNotFoundError(ValueError):
    """The parent of a tenant-scoped write no longer exists."""


class NotReleasedError(ValueError):
    """Raised when an unreleased compaction is offered to the server."""


def _utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso(value: str) -> datetime:
    """Parse a stored ISO timestamp to a UTC-aware datetime (naive → assumed UTC)."""
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _pk(org_id: str, compaction_id: str) -> str:
    """Org-namespaced primary key (prevents cross-tenant id collisions)."""
    return f"{org_id}::{compaction_id}"


def _normalize_since(since: str | None) -> str | None:
    if since is None:
        return None
    if "T" not in since and len(since) == 10:
        return f"{since}T00:00:00+00:00"
    return since


def _until_bound(until: str | None) -> tuple[str, str] | None:
    """Return (operator, value) for the upper bound: half-open '<' for a
    date-only bound (so the whole boundary day is included), inclusive '<='
    for a full timestamp."""
    if until is None:
        return None
    if "T" not in until and len(until) == 10:
        try:
            nxt = date.fromisoformat(until) + timedelta(days=1)
            return ("<", f"{nxt.isoformat()}T00:00:00+00:00")
        except ValueError:
            return ("<=", until)
    return ("<=", until)


def _no_downgrade_merge(
    existing_data: dict[str, Any], incoming: BaseCompaction
) -> tuple[dict[str, Any], str]:
    """Merge a re-synced digest into a stored row without losing enrichment.

    The failure this prevents: agents re-compact resumed sessions under the SAME
    id and re-sync with ``source="pending"``. A blind overwrite threw away the
    server's paid-for summary (task_intent, approach, friction) and made the
    enrichment pass buy it again — every resume of a session cost a second model
    call and briefly regressed the wiki to "awaiting summary".

    Rules, returning (data, outcome):
      * incoming enriched (source != pending) → incoming wins wholesale — a
        re-released digest that already carries qualitative fields is
        authoritative, exactly as before;
      * incoming pending over a stored PENDING row → normal overwrite (nothing
        enriched exists to protect);
      * incoming pending over a stored ENRICHED row → keep the enriched data,
        backfill ``native_summary`` from the incoming payload if the stored one
        is empty (the one input a re-sync can add that future enrichment cares
        about), and keep the stored outcome (enrichment may have corrected it).
    """
    incoming_data = incoming.model_dump(mode="json")
    incoming_outcome = str(incoming.outcome)
    if incoming_data.get("source") != "pending":
        return incoming_data, incoming_outcome
    if existing_data.get("source") in (None, "", "pending"):
        return incoming_data, incoming_outcome
    merged = dict(existing_data)
    if not str(merged.get("native_summary") or "").strip():
        incoming_summary = str(incoming_data.get("native_summary") or "").strip()
        if incoming_summary:
            merged["native_summary"] = incoming_summary
    return merged, str(merged.get("outcome") or incoming_outcome)


_ReadSessionFactory = Callable[[], AbstractContextManager[DBSession]]


class ServerStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._read_session: _ReadSessionFactory = partial(DBSession, engine)
        self._audit_write: Callable[[DBSession], None] | None = None

    def with_read_session(self, read_session: _ReadSessionFactory) -> ServerStore:
        """Use the caller's authority transaction for founder retrievals on this request."""
        scoped = copy(self)
        scoped._read_session = read_session
        return scoped

    def with_write_audit(self, audit: Callable[[DBSession], None]) -> ServerStore:
        """Give a maintenance request its own audit hook, leaving other writers independent."""
        scoped = copy(self)
        scoped._audit_write = audit
        return scoped

    @classmethod
    def open(cls, db_url: str) -> ServerStore:
        memory = db_url in MEMORY_URLS
        engine = create_db_engine(db_url, existing_only=not memory)
        try:
            if memory:
                migrate(engine)
            else:
                require_head(engine)
            return cls(engine)
        except Exception:
            engine.dispose()
            raise

    @property
    def engine(self) -> Engine:
        return self._engine

    @contextmanager
    def transaction(self, bind: Connection | Engine | None = None) -> Iterator[DBSession]:
        """Commit the unit of work once, or roll it back on error."""
        with DBSession(bind if bind is not None else self.engine) as session, session.begin():
            if self.engine.dialect.name == "sqlite":
                conn = session.connection()
                driver = conn.connection.driver_connection
                assert isinstance(driver, sqlite3.Connection)
                # In legacy transaction mode sqlite3 can issue SAVEPOINT before BEGIN.
                if not driver.in_transaction:
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
            if self._audit_write is not None:
                self._audit_write(session)
            yield session

    @contextmanager
    def _read(self, db: DBSession | None) -> Iterator[DBSession]:
        """Read in the caller's transaction when given one, else in a short session."""
        if db is None:
            with self._read_session() as session:
                yield session
        else:
            yield db

    @contextmanager
    def _write(self, db: DBSession | None) -> Iterator[DBSession]:
        if db is None:
            with self.transaction() as session:
                yield session
        else:
            yield db
            db.flush()

    def ping(self) -> bool:
        """Lightweight DB connectivity check for the /readyz probe."""
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return True
        except Exception:  # noqa: BLE001 - any DB error means not-ready
            return False

    # ── tenancy ──────────────────────────────────────────────────────────
    def create_org(self, org_id: str, name: str, *, db: DBSession | None = None) -> None:
        with self._write(db) as db:
            foundation_phase(db)
            try:
                with db.begin_nested():
                    db.merge(OrgRow(id=org_id, name=name, created_at=_now_iso()))
            except IntegrityError:
                if self.is_project_retired(org_id, db=db):
                    raise RetiredProjectIdError(f"Project ID {org_id!r} is retired") from None
                raise

    def create_org_if_absent(
        self, org_id: str, name: str, *, db: DBSession | None = None
    ) -> bool:
        """Insert an org, or return False if that id is already taken.

        The difference from ``create_org`` is the whole point: that one upserts, so
        a caller racing another with the same id silently *takes over* the existing
        tenant. Self-serve signup picks its org id by reading first and inserting
        after, and two simultaneous signups can read the same free id — so the
        insert itself has to be the thing that arbitrates, not the read before it.
        """
        with self._write(db) as session:
            foundation_phase(session)
            try:
                with session.begin_nested():
                    result = session.connection().execute(text(
                        "INSERT INTO org (id,name,created_at) VALUES (:id,:name,:now) "
                        "ON CONFLICT (id) DO NOTHING"
                    ), {"id": org_id, "name": name, "now": _now_iso()})
            except IntegrityError:
                if self.is_project_retired(org_id, db=session):
                    return False
                raise
            return result.rowcount == 1

    def is_project_retired(self, org_id: str, *, db: DBSession | None = None) -> bool:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            return session.exec(select(ProjectIdRow.id).where(
                ProjectIdRow.id == org_id, col(ProjectIdRow.live_id).is_(None)
            )).first() is not None

    def project_generation(self, org_id: str, *, db: DBSession | None = None) -> str | None:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            allocation = session.get(ProjectIdRow, org_id)
            if allocation is None:
                raise OrgNotFoundError(f"Unknown project {org_id!r}")
            if allocation.live_id is None:
                raise RetiredProjectIdError(f"Project ID {org_id!r} is retired")
            return allocation.generation

    def create_team(
        self, team_id: str, org_id: str, name: str, *, db: DBSession | None = None
    ) -> None:
        with self._write(db) as db:
            if foundation_phase(db) == "legacy":
                db.merge(TeamRow(id=team_id, org_id=org_id, name=name))
                return
            # Serialize default selection for explicit registrations in this org.
            self._require_directory_org(db, org_id, registering=True)
            db.execute(text(
                "INSERT INTO project_team (org_id,id,name,onboarding_default) "
                "VALUES (:org,:id,:name, NOT EXISTS (SELECT 1 FROM project_team "
                "WHERE org_id=CAST(:org AS VARCHAR) AND onboarding_default)) "
                "ON CONFLICT (org_id,id) DO UPDATE SET name=excluded.name, "
                "onboarding_default=project_team.onboarding_default OR excluded.onboarding_default"
            ), {"org": org_id, "id": team_id, "name": name})

    @staticmethod
    def _require_directory_org(db: DBSession, org_id: str, *, registering: bool = False) -> None:
        # KEY SHARE protects the parent until commit. Explicit team registrations
        # take NO KEY UPDATE so only one can choose the first team.
        stmt = select(OrgRow.id).where(OrgRow.id == org_id).with_for_update(
            read=not registering, key_share=True
        )
        if db.exec(stmt).first() is None:
            raise OrgNotFoundError(f"unknown org: {org_id}")

    def _implicit_team(self, db: DBSession, org_id: str, team_id: str) -> None:
        self._require_directory_org(db, org_id)
        db.execute(text(
            "INSERT INTO project_team (org_id,id,name) VALUES (:org,:team,:team) "
            "ON CONFLICT (org_id,id) DO NOTHING"
        ), {"org": org_id, "team": team_id})

    def upsert_actor(
        self, actor_id: str, org_id: str, team_id: str, display_name: str | None = None,
        *, db: DBSession | None = None,
    ) -> None:
        with self._write(db) as db:
            if foundation_phase(db) == "legacy":
                db.merge(ActorRow(
                    id=actor_id, org_id=org_id, team_id=team_id, display_name=display_name
                ))
                return
            self._implicit_team(db, org_id, team_id)
            db.execute(text(
                "INSERT INTO project_actor (org_id,id,team_id,display_name) "
                "VALUES (:org,:actor,:team,:label) "
                "ON CONFLICT (org_id,id) DO UPDATE SET team_id=excluded.team_id, "
                "display_name=coalesce(excluded.display_name,project_actor.display_name)"
            ), {"org": org_id, "actor": actor_id, "team": team_id, "label": display_name})

    def get_org(self, org_id: str) -> OrgRow | None:
        with DBSession(self._engine) as db:
            return db.get(OrgRow, org_id)

    def list_orgs(self) -> list[OrgRow]:
        with DBSession(self._engine) as db:
            return list(db.exec(select(OrgRow)))

    def list_teams(
        self, org_id: str, *, db: DBSession | None = None
    ) -> list[TeamRow | ProjectTeamRow]:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            phase = foundation_phase(session, read_only=True)
            model = TeamRow if phase == "legacy" else ProjectTeamRow
            stmt = select(model).where(model.org_id == org_id)
            return list(session.exec(stmt.execution_options(populate_existing=True)))

    def onboarding_team(self, org_id: str, *, db: DBSession | None = None) -> str | None:
        """The registered team selected for automatic onboarding."""
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            if foundation_phase(session, read_only=True) == "legacy":
                stmt = select(TeamRow.id).where(TeamRow.org_id == org_id)
            else:
                stmt = select(ProjectTeamRow.id).where(
                    ProjectTeamRow.org_id == org_id, col(ProjectTeamRow.onboarding_default)
                )
            return session.exec(stmt.limit(1)).first()

    def list_actors(
        self, org_id: str, *, db: DBSession | None = None
    ) -> list[ActorRow | ProjectActorRow]:
        with nullcontext(db) if db is not None else self._read_session() as session:
            phase = foundation_phase(session, read_only=True)
            model = ActorRow if phase == "legacy" else ProjectActorRow
            stmt = select(model).where(model.org_id == org_id)
            return list(session.exec(stmt.execution_options(populate_existing=True)))

    # ── tenant deletion ──────────────────────────────────────────────────
    def org_scoped_tables(self, *, db: DBSession | None = None) -> list[type[SQLModel]]:
        """Every table ``delete_org`` sweeps, discovered from the schema.

        Discovered rather than listed, and that is the whole point: a hand-written
        list silently goes stale the moment someone adds a table, and the failure
        mode is a tenant's data surviving its own deletion. Anything carrying
        ``org_id`` is swept unless it is explicitly excused in ``_DELETE_ORG_KEEP``.
        """
        # Upgrade rehearsals can purge at a previous revision. Only its installed
        # tables participate, using the same schema and transaction as the sweep.
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            conn = session.connection()
            installed = set(inspect(conn).get_table_names(schema=target_schema(conn)))
        return [
            t
            for t in SERVER_TABLES
            if t.__tablename__ in installed and t.__tablename__ not in _DELETE_ORG_KEEP
            and "org_id" in t.__table__.columns  # type: ignore[attr-defined]
        ]

    @staticmethod
    def _tenant_target(db: DBSession, table: type[SQLModel], org_id: str):
        mapped_table = table.__table__  # type: ignore[attr-defined]
        if table is JobReceiptRow:
            conn = db.connection()
            columns = inspect(conn).get_columns("job_receipts", schema=target_schema(conn))
            if not any(c["name"] == "org_id" for c in columns):
                # At 0006_jobs every receipt belonged to its parent job's org.
                jobs = select(JobRow.id).where(JobRow.org_id == org_id)
                # Core DELETE avoids ORM synchronization against the newer composite key.
                return mapped_table, mapped_table.c.job_id.in_(jobs)
        return table, mapped_table.c.org_id == org_id

    @staticmethod
    def _final_accounts(
        db: DBSession, org_id: str, *, legacy: bool, delete: bool = False
    ) -> dict[str, int]:
        params = {"org": org_id}
        affected = "SELECT user_id FROM project_memberships WHERE org_id=:org"
        owners = "SELECT user_id, org_id FROM project_memberships"
        if legacy:
            # An old writer can move or remove a subject without updating its shadow.
            # Either representation can lead us to the UID, but only identity owns it.
            owners = """SELECT link.user_id, i.org_id FROM linked_identities link
                JOIN identity i ON i.id=('google:' || link.subject)
                WHERE link.provider='google' AND link.issuer=:issuer"""
            params["issuer"] = GOOGLE_ISSUER
            affected += f" UNION SELECT user_id FROM ({owners}) current_id WHERE org_id=:org"

        # Lock *all* affected accounts in UID order before deciding which are shared.
        # Concurrent purges of the last two memberships must agree who removes the user.
        if delete and db.connection().dialect.name == "postgresql":
            db.execute(text(
                f"SELECT id FROM users WHERE id IN ({affected}) ORDER BY id FOR UPDATE"
            ), params).all()
        final = f"""SELECT a.user_id FROM ({affected}) a WHERE NOT EXISTS (
            SELECT 1 FROM ({owners}) other WHERE other.user_id=a.user_id AND other.org_id<>:org)"""

        # Count children before deleting their parent. The FK cascades keep the ownership
        # evidence available until the single statement that removes all final users.
        counts = {}
        # The footprint's org sweep already counts local memberships. On delete the
        # cascade runs first, so the later sweep only sees rows belonging to shared users.
        membership_filter = "" if delete else " AND org_id<>:org"
        for table, extra_filter in (
            ("linked_identities", ""), ("project_memberships", membership_filter)
        ):
            count = db.execute(text(
                f"SELECT count(*) FROM {table} WHERE user_id IN ({final}){extra_filter}"
            ), params).scalar_one()
            if count:
                counts[table] = count
        operation = "DELETE FROM users" if delete else "SELECT count(*) FROM users"
        result = db.connection().execute(text(f"{operation} WHERE id IN ({final})"), params)
        users = result.rowcount if delete else result.scalar_one()
        if users:
            counts["users"] = users
        return counts

    def org_footprint(self, org_id: str) -> dict[str, int]:
        """Row counts per table for one org — what ``delete_org`` would remove.

        This is the dry run. Tables with nothing in them are omitted so the report
        reads as "here is what exists" rather than a wall of zeroes.
        """
        counts: dict[str, int] = {}
        with DBSession(self._engine) as db:
            legacy = foundation_phase(db, read_only=True) == "legacy"
            counts.update(self._final_accounts(db, org_id, legacy=legacy))
            if db.get(OrgRow, org_id) is not None:
                counts["org"] = 1
            for table in self.org_scoped_tables(db=db):
                if table is DirectoryJournalRow:
                    continue
                target, belongs_to_org = self._tenant_target(db, table, org_id)
                n = db.execute(
                    select(func.count()).select_from(target).where(belongs_to_org)
                ).scalar_one()
                if n:
                    name = str(table.__tablename__)
                    counts[name] = counts.get(name, 0) + int(n)
        return counts

    @staticmethod
    def _lock_org_for_delete(db: DBSession, org_id: str) -> bool:
        legacy = foundation_phase(db) == "legacy"
        if legacy and db.connection().dialect.name == "postgresql":
            # Stabilize v0.7.9 login moves before locking the org.
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("LOCK TABLE identity IN SHARE ROW EXCLUSIVE MODE"))
        db.exec(select(OrgRow.id).where(OrgRow.id == org_id).with_for_update()).first()
        return legacy

    def raw_scope(self, org_id: str):
        """Exclude competing raw writers across the snapshot, blob sweep and final commit."""
        return raw_scope(self.engine, org_id)

    @staticmethod
    def _raw_tables(db: DBSession):
        # Upgrade rehearsals run purges on earlier revisions with only published keys.
        conn = db.connection()
        if inspect(conn).has_table("raw_upload_intent", schema=target_schema(conn)):
            return (RawTranscriptRow, RawUploadIntentRow)
        return (RawTranscriptRow,)

    def raw_object_keys(
        self, org_id: str, *, compaction_ids: list[str] | None = None, db: DBSession | None = None
    ) -> list[str]:
        """Keys to erase, including uploads interrupted on either side of publication."""
        keys: set[str] = set()
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            for model in self._raw_tables(session):
                query = select(model.object_key).where(
                    model.org_id == org_id, model.object_key != ""
                )
                if compaction_ids is None:
                    keys.update(session.exec(query))
                    continue
                # Stay below SQLite's bind limit for bulk purges.
                for offset in range(0, len(compaction_ids), 500):
                    batch = compaction_ids[offset:offset + 500]
                    keys.update(session.exec(query.where(col(model.compaction_id).in_(batch))))
        return sorted(keys)

    def delete_org(self, org_id: str, *, db: DBSession | None = None) -> dict[str, int]:
        """Delete every row belonging to an org, in ONE transaction.

        Unlike ``delete_compactions`` — which removes SOME compactions and so has to
        carefully strip citations from the knowledge notes that survive — nothing
        here survives, so there is nothing left to orphan and no repair to do.

        Bulk DELETE per table rather than a row-by-row loop: a real tenant can hold
        tens of thousands of rows across compactions, vectors, and notes, and this
        runs inside one request.

        Returns per-table deleted counts. Object-store blobs are NOT removed here;
        the caller deletes those first and abandons this call if any fail, exactly
        as ``purge.purge`` does — committing first would strip the only pointers to
        those blobs and orphan them in S3 forever.
        """
        def rows_affected(result: object) -> int:
            """A DML execute returns a CursorResult carrying ``rowcount``; the
            declared return type is the general Result, which does not. Read it
            defensively rather than asserting a cast that would be a lie on a
            backend that did not report one."""
            return int(getattr(result, "rowcount", 0) or 0)

        deleted: dict[str, int] = {}
        with self._write(db) as db:
            legacy = self._lock_org_for_delete(db, org_id)
            scoped = self.org_scoped_tables(db=db)
            if RoomMembershipRow in scoped:
                # Removing final accounts cascades to their room grants. Count them first.
                stmt = sa_delete(RoomMembershipRow).where(col(RoomMembershipRow.org_id) == org_id)
                if n := rows_affected(db.execute(stmt)):
                    deleted["room_memberships"] = n
            deleted.update(self._final_accounts(db, org_id, legacy=legacy, delete=True))
            for table in scoped:
                target, belongs_to_org = self._tenant_target(db, table, org_id)
                n = rows_affected(db.execute(sa_delete(target).where(belongs_to_org)))
                if n and table is not DirectoryJournalRow:
                    name = str(table.__tablename__)
                    deleted[name] = deleted.get(name, 0) + n
            n = rows_affected(db.execute(sa_delete(OrgRow).where(col(OrgRow.id) == org_id)))
            if n:
                deleted["org"] = n
        return deleted

    # ── identities (browser sign-in) ─────────────────────────────────────
    @staticmethod
    def _user_id(db: DBSession, identity_id: str) -> str | None:
        if identity_id.startswith("google:"):
            if not identity_id.removeprefix("google:").strip():
                return None
            return find_user(db, google_key(identity_id))
        return identity_id

    def get_identity(
        self, identity_id: str, *, org_id: str | None = None, db: DBSession | None = None
    ) -> IdentityRow | None:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            if foundation_phase(session, read_only=True) == "legacy":
                row = session.get(IdentityRow, identity_id, populate_existing=True)
                return row if row and (org_id is None or row.org_id == org_id) else None
            uid = self._user_id(session, identity_id)
            # Existing single-project clients land in the earliest surviving membership.
            filter_org = "AND m.org_id=:org" if org_id is not None else ""
            row = session.execute(text(
                "SELECT u.id,u.email,u.display_name,m.org_id,m.role,m.created_at "
                "FROM users u JOIN project_memberships m ON m.user_id=u.id "
                f"WHERE u.id=:uid {filter_org} ORDER BY m.created_at,m.org_id LIMIT 1"
            ), {"uid": uid, "org": org_id}).mappings().first()
            return IdentityRow(**row) if row else None

    def upsert_identity(
        self, identity_id: str, *, email: str, org_id: str, role: str,
        display_name: str | None = None, db: DBSession | None = None,
    ) -> None:
        with self._write(db) as session:
            if foundation_phase(session) == "active":
                self._require_directory_org(session, org_id)
                register_google(session, identity_id, org_id, role, email, display_name)
            else:
                session.execute(text(
                    "INSERT INTO identity (id,email,org_id,role,display_name,created_at) "
                    "VALUES (:id,:email,:org,:role,:name,:now) ON CONFLICT (id) DO UPDATE "
                    "SET email=excluded.email,display_name=excluded.display_name"
                ), {"id": identity_id, "email": email, "org": org_id, "role": role,
                    "name": display_name, "now": _now_iso()})

    def refresh_identity(
        self, identity_id: str, *, email: str, display_name: str | None,
        db: DBSession | None = None,
    ) -> IdentityRow | None:
        """Refresh a returning login without recreating any deleted membership."""
        with self._write(db) as db:
            phase = foundation_phase(db)
            if phase == "active":
                uid = self._user_id(db, identity_id)
                db.execute(text("UPDATE users SET email=:email,display_name=:name WHERE id=:id"),
                           {"email": email, "name": display_name, "id": uid})
            else:
                db.execute(text("UPDATE identity SET email=:email,display_name=:name WHERE id=:id"),
                           {"email": email, "name": display_name, "id": identity_id})
            row = self.get_identity(identity_id, db=db)
            return row.model_copy() if row else None

    def list_identities(self, org_id: str, *, db: DBSession | None = None) -> list[IdentityRow]:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            if foundation_phase(session, read_only=True) == "legacy":
                stmt = select(IdentityRow).where(IdentityRow.org_id == org_id)
                return list(session.exec(stmt.execution_options(populate_existing=True)))
            rows = session.execute(text(
                "SELECT u.id,u.email,u.display_name,m.org_id,m.role,m.created_at "
                "FROM users u JOIN project_memberships m ON m.user_id=u.id WHERE m.org_id=:org"
            ), {"org": org_id}).mappings()
            return [IdentityRow(**row) for row in rows]

    def set_identity_role(
        self, identity_id: str, org_id: str, role: str, *, db: DBSession | None = None
    ) -> bool:
        with self._write(db) as session:
            if foundation_phase(session) == "active":
                if role not in ROLES:
                    raise ValueError("Unsupported project role")
                uid = self._user_id(session, identity_id)
                query = ("UPDATE project_memberships SET role=:role "
                         "WHERE user_id=:id AND org_id=:org")
            else:
                uid = identity_id
                query = "UPDATE identity SET role=:role WHERE id=:id AND org_id=:org"
            result = session.connection().execute(
                text(query), {"role": role, "id": uid, "org": org_id}
            )
            return result.rowcount == 1

    # ── work-domain → org claims ─────────────────────────────────────────
    @staticmethod
    def lock_legacy_signup(db: DBSession) -> None:
        # A new subject has no row to lock. Old replicas insert into identity
        # without taking advisory locks, so serialize against their table writes.
        if db.connection().dialect.name == "postgresql":
            db.execute(text("LOCK TABLE identity IN SHARE ROW EXCLUSIVE MODE"))

    @staticmethod
    def _lock_legacy_identity_for_join(db: DBSession, phase: str) -> None:
        # Purge locks the legacy identity table before the parent org and its join proof.
        if phase == "legacy" and db.connection().dialect.name == "postgresql":
            db.execute(text("LOCK TABLE identity IN ROW EXCLUSIVE MODE"))

    def get_org_by_domain(
        self, domain: str, *, verified_only: bool = False, db: DBSession | None = None,
    ) -> str | None:
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            stmt = select(OrgDomainRow.org_id).where(OrgDomainRow.domain == domain.strip().lower())
            if verified_only:
                stmt = stmt.where(col(OrgDomainRow.verified).is_(True))
            if db is not None:
                self._lock_legacy_identity_for_join(db, foundation_phase(db))
                parent = stmt.join(OrgRow, col(OrgRow.id) == col(OrgDomainRow.org_id))
                parent = parent.with_for_update(of=OrgRow, read=True, key_share=True)
                owner = db.exec(parent).first()
                if owner is None:
                    return None
                # Recheck ownership after acquiring the parent lock, then hold the claim too.
                stmt = stmt.where(OrgDomainRow.org_id == owner).with_for_update(read=True)
            return session.exec(stmt).first()

    def claim_domain(
        self, domain: str, org_id: str, *, verified: bool = False, db: DBSession | None = None,
    ) -> str:
        """The first org to claim a work domain keeps it."""
        key = domain.strip().lower()
        with self._write(db) as session:
            if foundation_phase(session) == "active":
                self._require_directory_org(session, org_id)
            insert = text(
                "INSERT INTO org_domain (domain,org_id,created_at,verified) "
                "VALUES (:key,:org,:now,:verified) "
                "ON CONFLICT (domain) DO NOTHING"
            )
            owner_query = select(OrgDomainRow.org_id).where(OrgDomainRow.domain == key)
            params = {"key": key, "org": org_id, "now": _now_iso(), "verified": verified}
            # Retry if a purge releases the competing claim between the insert and the read.
            while True:
                result = session.connection().execute(insert, params)
                if result.rowcount == 1:
                    return org_id
                owner = session.exec(owner_query).first()
                if owner is not None:
                    return owner

    # ── onboarding invites ───────────────────────────────────────────────
    def create_invite(
        self,
        code: str,
        *,
        org_id: str,
        team_id: str,
        actor: str | None = None,
        uses: int = 1,
        expires_at: datetime,
        db: DBSession | None = None,
    ) -> None:
        """Store an onboarding invite (redeemed at POST /v1/enroll for a team token)."""
        with self._write(db) as db:
            if foundation_phase(db) == "active":
                self._implicit_team(db, org_id, team_id)
            db.merge(
                InviteRow(
                    code=code, org_id=org_id, team_id=team_id, actor=actor,
                    uses_left=uses, expires_at=_utc_iso(expires_at), created_at=_now_iso(),
                )
            )

    def get_invite(self, code: str, *, db: DBSession | None = None) -> InviteRow | None:
        with nullcontext(db) if db is not None else DBSession(self.engine) as db:
            return db.get(InviteRow, code)

    @staticmethod
    def locked_invite(session: DBSession, code: str, *, for_join: bool) -> InviteRow | None:
        phase = foundation_phase(session)
        stmt = select(InviteRow).where(InviteRow.code == code).with_for_update()
        if for_join:
            # Match delete_org's lock order through the membership write.
            ServerStore._lock_legacy_identity_for_join(session, phase)
            owner = session.exec(
                select(OrgRow.id).join(InviteRow, col(InviteRow.org_id) == col(OrgRow.id))
                .where(InviteRow.code == code)
                .with_for_update(of=OrgRow, read=True, key_share=True)
            ).first()
            if owner is None:
                return None
            stmt = stmt.where(InviteRow.org_id == owner)
        return session.exec(stmt.execution_options(populate_existing=True)).first()

    def redeem_invite(
        self, code: str, *, now: datetime | None = None, db: DBSession | None = None,
        for_join: bool = False,
    ) -> InviteRow | None:
        """Consume one use, holding the invite lock until the enclosing operation commits."""
        with self._write(db) as session:
            row = self.locked_invite(session, code, for_join=for_join)
            now = now or datetime.now(UTC)
            if row is None or not self.invite_available(row, now):
                return None
            self.consume_invite_use(row, now)
            session.flush()
            return row.model_copy()

    @staticmethod
    def invite_available(row: InviteRow, now: datetime) -> bool:
        return row.uses_left > 0 and _parse_iso(row.expires_at) > now

    @staticmethod
    def consume_invite_use(row: InviteRow, now: datetime) -> None:
        """Called with the invite row locked and its expiry and use count checked."""
        row.uses_left -= 1
        if row.uses_left == 0:
            row.redeemed_at = _utc_iso(now)

    def list_invites(self, org_id: str, *, db: DBSession | None = None) -> list[InviteRow]:
        with nullcontext(db) if db is not None else DBSession(self.engine) as db:
            return list(db.exec(select(InviteRow).where(InviteRow.org_id == org_id)))

    # ── token revocation (stateless-JWT kill switch) ──────────────────────
    @staticmethod
    def token_fingerprint(token: str) -> str:
        """sha256 of the raw token. The stored identity of a revoked token — the
        token itself is never persisted, and the hash cannot be turned back into
        a working credential."""
        return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()

    @classmethod
    def revocation_key(cls, token: str) -> str:
        # This selects a blocklist key only. Authentication always verifies the JWT.
        # Direct store callers hold the same authority as the revocation endpoint.
        try:
            payload = jwt.decode(token.strip(), options={"verify_signature": False})
        except (jwt.PyJWTError, RecursionError):
            payload = {}
        sid = payload.get("sid")
        if payload.get("scope") == "user" and isinstance(sid, str) and sid.isascii() and sid:
            # Distinct from the digest of any UTF-8 credential.
            return hashlib.sha256(b"\xffuser-session:" + sid.encode("ascii")).hexdigest()
        return cls.token_fingerprint(token)

    @classmethod
    def lock_credential(cls, db: DBSession, token: str) -> None:
        """Order enrollment and revocation even when neither has a row yet."""
        if db.connection().dialect.name == "postgresql":
            cls.lock_grant(db, cls.revocation_key(token))

    @staticmethod
    def lock_grant(db: DBSession, key: str, *, shared: bool = False) -> None:
        """Fence use of a verified grant against revocation through commit."""
        if db.connection().dialect.name == "postgresql":
            lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
            db.execute(text(f"SELECT {lock}(5134, hashtext(:key))"), {"key": key})

    def revoke_token(
        self,
        token: str,
        *,
        reason: str = "",
        revoked_by: str = "",
        actor: str | None = None,
        org_id: str | None = None,
        scope: str | None = None,
        expires_at: str | None = None,
        exact_only: bool = False,
        db: DBSession | None = None,
    ) -> str:
        """Blocklist a named session or an individual credential. For unverified
        input from the admin API, revoke only the exact supplied bytes."""
        fp = self.token_fingerprint(token) if exact_only else self.revocation_key(token)
        with self._write(db) as db:
            self.lock_credential(db, token)
            db.merge(
                RevokedTokenRow(
                    token_hash=fp,
                    revoked_at=_now_iso(),
                    reason=reason,
                    revoked_by=revoked_by,
                    actor=actor,
                    org_id=org_id,
                    scope=scope,
                    expires_at=expires_at,
                )
            )
        return fp

    def is_token_revoked(self, token: str, *, db: DBSession | None = None) -> bool:
        """Check the named session or the exact legacy credential."""
        with nullcontext(db) if db is not None else DBSession(self.engine) as db:
            return self.is_grant_revoked(
                db, self.revocation_key(token), self.token_fingerprint(token)
            )

    @staticmethod
    def is_grant_revoked(db: DBSession, key: str, fingerprint: str) -> bool:
        return db.exec(select(RevokedTokenRow.token_hash).where(
            col(RevokedTokenRow.token_hash).in_({key, fingerprint})
        )).first() is not None

    def list_revoked_tokens(self, *, limit: int = 200) -> list[RevokedTokenRow]:
        with DBSession(self._engine) as db:
            return list(
                db.exec(
                    select(RevokedTokenRow)
                    .order_by(col(RevokedTokenRow.revoked_at).desc())
                    .limit(limit)
                )
            )

    def revoke_invite(self, code: str, *, org_id: str, db: DBSession | None = None) -> bool:
        """Delete an invite, but ONLY if it belongs to ``org_id``. Returns whether
        it did.

        The org guard is load-bearing, not defensive dressing: this is reachable
        by a startup's own founder token, so a match on code alone would let one
        tenant revoke another's pending invites (or probe which codes exist).
        Requiring org membership means a founder can only ever act on their own,
        and an unknown-or-other-org code is indistinguishable from a miss.
        """
        with self._write(db) as db:
            row = db.get(InviteRow, code)
            if row is None or row.org_id != org_id:
                return False
            db.delete(row)
            return True

    def list_projects(self, org_id: str) -> list[str]:
        """Distinct project slugs that have at least one released compaction in this org.
        Used by the founder pipeline to resolve a free-text project name to a real slug."""
        with self._read_session() as db:
            stmt = (
                select(ReleasedCompactionRow.project)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
                .distinct()
            )
            # Junk slugs (see projections.JUNK_PROJECTS) are the compactor's
            # fallback when a session had no repo context — they are an absence
            # of a project, not one, and listing them invites readers into a
            # bucket of unrelated work.
            from manthana.skills.projections import is_real_project

            return sorted({p for p in db.exec(stmt) if is_real_project(p)})

    # ── compaction vectors (semantic retrieval cache; released-only) ──────
    def vector_meta(self, org_id: str) -> dict[str, tuple[int, str]]:
        with self._read_session() as db:
            stmt = select(ReleasedCompactionVectorRow).where(
                ReleasedCompactionVectorRow.org_id == org_id
            )
            return {r.compaction_id: (r.dim, r.text_hash) for r in db.exec(stmt)}

    def upsert_vector(
        self, org_id: str, compaction_id: str, *, dim: int, text_hash: str, vec: list[float]
    ) -> None:
        with self.transaction() as db:
            db.merge(
                ReleasedCompactionVectorRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    dim=dim,
                    text_hash=text_hash,
                    vec=vec,
                )
            )

    def get_vectors(self, org_id: str, ids: list[str], *, dim: int) -> dict[str, list[float]]:
        """Cached vectors for the given org's compaction ids at the active dim. Filters
        in SQL (org + id IN + dim), chunked under SQLite's 999-variable limit."""
        wanted = list(dict.fromkeys(ids))
        out: dict[str, list[float]] = {}
        with self._read_session() as db:
            for i in range(0, len(wanted), 900):
                chunk = wanted[i : i + 900]
                stmt = (
                    select(ReleasedCompactionVectorRow)
                    .where(ReleasedCompactionVectorRow.org_id == org_id)
                    .where(col(ReleasedCompactionVectorRow.compaction_id).in_(chunk))
                    .where(ReleasedCompactionVectorRow.dim == dim)
                )
                for r in db.exec(stmt):
                    out[r.compaction_id] = r.vec
        return out

    def count_compactions(self, org_id: str, *, since: str | None = None) -> int:
        """Released-compaction count, optionally within a window. Selects the id column
        only — no JSON decode / Pydantic validation — so a caller that needs the honest
        total behind a capped page (org mining) can get it without materializing rows."""
        with DBSession(self._engine) as db:
            stmt = (
                select(ReleasedCompactionRow.id)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
            )
            since_norm = _normalize_since(since)
            if since_norm is not None:
                stmt = stmt.where(col(ReleasedCompactionRow.started_at) >= since_norm)
            return len(list(db.exec(stmt)))

    # ── ingestion (fail-closed on release; org-namespaced PK) ─────────────
    def ingest_compaction(
        self, compaction: BaseCompaction, *, org_id: str, team_id: str
    ) -> None:
        if not compaction.released:
            raise NotReleasedError(f"compaction {compaction.id} is not released")
        with self.transaction() as db:
            self.upsert_actor(compaction.actor, org_id, team_id, db=db)
            existing = db.get(ReleasedCompactionRow, _pk(org_id, compaction.id))
            data = compaction.model_dump(mode="json")
            outcome = str(compaction.outcome)
            if existing is not None:
                data, outcome = _no_downgrade_merge(existing.data, compaction)
            db.merge(
                ReleasedCompactionRow(
                    id=_pk(org_id, compaction.id),
                    org_id=org_id,
                    team_id=team_id,
                    actor=compaction.actor,
                    project=compaction.project,
                    surface=str(compaction.surface),
                    outcome=outcome,
                    started_at=_utc_iso(compaction.started_at),
                    kind=compaction.kind,
                    released=True,
                    tier_used=compaction.tier_used,
                    est_cost_usd=compaction.est_cost_usd,
                    data=data,
                )
            )

    def get_compaction(self, compaction_id: str, org_id: str) -> BaseCompaction | None:
        """Org-scoped fetch of a released compaction."""
        with DBSession(self._engine) as db:
            row = db.get(ReleasedCompactionRow, _pk(org_id, compaction_id))
            if row is None or not row.released:
                return None
            return CompactionAdapter.validate_python(row.data)

    def get_owned_compaction(
        self, compaction_id: str, org_id: str, team_id: str, *, db: DBSession | None = None
    ) -> BaseCompaction | None:
        """Fetch a released compaction only if it belongs to this org AND team."""
        with nullcontext(db) if db is not None else DBSession(self.engine) as session:
            row = session.get(ReleasedCompactionRow, _pk(org_id, compaction_id),
                              with_for_update=db is not None)
            if row is None or row.org_id != org_id or not row.released or row.team_id != team_id:
                return None
            return CompactionAdapter.validate_python(row.data)

    def query_compactions(
        self,
        *,
        org_id: str,
        team_id: str | None = None,
        project: str | None = None,
        outcome: str | None = None,
        actor: str | None = None,
        surface: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
        db: DBSession | None = None,
    ) -> list[BaseCompaction]:
        with self._read(db) as db:
            stmt = (
                select(ReleasedCompactionRow)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
            )
            if team_id is not None:
                stmt = stmt.where(ReleasedCompactionRow.team_id == team_id)
            # project / outcome / surface are matched case-INSENSITIVELY: the founder
            # NL parser emits human casing ("ASR", "BIRD", "Success") while the stored
            # slug is lower/enum-cased, so an exact `==` silently returns nothing — which
            # reads as "no data" rather than a filter miss. actor stays exact (it's a
            # resolved id on the named path; the k-anon path suppresses per-person).
            if project is not None:
                stmt = stmt.where(func.lower(ReleasedCompactionRow.project) == project.lower())
            if outcome is not None:
                stmt = stmt.where(func.lower(ReleasedCompactionRow.outcome) == outcome.lower())
            if actor is not None:
                stmt = stmt.where(ReleasedCompactionRow.actor == actor)
            if surface is not None:
                stmt = stmt.where(func.lower(ReleasedCompactionRow.surface) == surface.lower())
            since_norm = _normalize_since(since)
            if since_norm is not None:
                stmt = stmt.where(col(ReleasedCompactionRow.started_at) >= since_norm)
            bound = _until_bound(until)
            if bound is not None:
                op, value = bound
                column = col(ReleasedCompactionRow.started_at)
                stmt = stmt.where(column < value if op == "<" else column <= value)
            stmt = stmt.order_by(ReleasedCompactionRow.started_at.desc())  # type: ignore[attr-defined]
            if limit is not None:
                stmt = stmt.limit(limit)
            return [CompactionAdapter.validate_python(row.data) for row in db.exec(stmt)]

    # ── raw transcript release (org-namespaced; ownership enforced by caller) ─
    @staticmethod
    def _raw_pointer(db: DBSession, compaction_id: str, org_id: str) -> RawTranscriptRow | None:
        return db.exec(select(RawTranscriptRow).where(
            RawTranscriptRow.compaction_id == compaction_id, RawTranscriptRow.org_id == org_id
        )).first()

    def get_raw_key(self, compaction_id: str, org_id: str) -> str | None:
        """Object-store key for a compaction's released raw transcript (org-scoped)."""
        with self._read_session() as db:
            row = self._raw_pointer(db, compaction_id, org_id)
            return row.object_key if row else None

    def publish_raw(
        self, compaction_id: str, org_id: str, team_id: str, key: str, data: bytes,
        objects: ObjectStore,
    ) -> str | None:
        raw_id = f"raw::{org_id}::{compaction_id}"
        intent_id = uuid.uuid4().hex
        with self.raw_scope(org_id) as bind:
            with self.transaction(bind) as db:
                legacy = foundation_phase(db) == "legacy"
                if self.get_owned_compaction(compaction_id, org_id, team_id, db=db) is None:
                    return None
                if legacy:
                    # v0.7.9 selective purge reads exactly one pointer. Reserve it
                    # before the first put and keep using it if the team changes.
                    pointer = self._raw_pointer(db, compaction_id, org_id)
                    if pointer is None:
                        db.add(RawTranscriptRow(id=raw_id, org_id=org_id,
                                                compaction_id=compaction_id, object_key=key,
                                                uploaded_at=_now_iso()))
                    else:
                        key = pointer.object_key
                else:
                    db.add(RawUploadIntentRow(id=intent_id, org_id=org_id,
                                              compaction_id=compaction_id, object_key=key))

            if legacy:
                with self.transaction(bind) as db:
                    # A v0.7.9 purge can remove the reserved pointer between commits.
                    pointer = self._raw_pointer(db, compaction_id, org_id)
                    if pointer is None or pointer.object_key != key:
                        return None
                    return self._put_owned_raw(db, compaction_id, org_id, team_id, key,
                                               data, objects)

        # A purge followed by re-ingest cannot revive this upload's reservation.
        with self.raw_scope(org_id) as bind, self.transaction(bind) as db:
            intent = db.get(RawUploadIntentRow, intent_id)
            if intent is None:
                return None
            published = self._put_owned_raw(db, compaction_id, org_id, team_id, key, data, objects)
            db.delete(intent)
            return published

    def _put_owned_raw(
        self, db: DBSession, compaction_id: str, org_id: str, team_id: str, key: str,
        data: bytes, objects: ObjectStore,
    ) -> str | None:
        if self.get_owned_compaction(compaction_id, org_id, team_id, db=db) is None:
            return None
        objects.put(key, data)
        self.record_raw(compaction_id, org_id, key, db=db)
        return key

    def record_raw(
        self, compaction_id: str, org_id: str, object_key: str, *, db: DBSession | None = None
    ) -> None:
        """Record a raw transcript upload — and UN-STICK its digest.

        Raw arriving is the event a waiting digest was waiting FOR, and the
        event that invalidates an abandonment (the input it gave up on now
        exists). Deleting the state row resets both the attempt counter and the
        age clock, so the digest re-enters the pending queue cleanly on the next
        pass. ``failed`` rows are left alone — their attempts describe real
        model failures, not missing input.
        """
        with self._write(db) as db:
            previous = self._raw_pointer(db, compaction_id, org_id)
            if previous is not None and previous.object_key != object_key:
                # A team change can change the upload key. Keep the superseded
                # key purge-visible when replacing its published pointer.
                db.add(RawUploadIntentRow(id=uuid.uuid4().hex, org_id=org_id,
                                          compaction_id=compaction_id,
                                          object_key=previous.object_key))
            db.merge(
                RawTranscriptRow(
                    id=previous.id if previous else f"raw::{org_id}::{compaction_id}",
                    compaction_id=compaction_id,
                    org_id=org_id,
                    object_key=object_key,
                    uploaded_at=_now_iso(),
                )
            )
            state = db.get(EnrichmentStateRow, _pk(org_id, compaction_id))
            if state is not None and state.state in ("waiting", "abandoned"):
                db.delete(state)

    # ── server-side enrichment (pending digests → qualitative fields) ─────
    # ``source`` lives in the authoritative ``data`` JSON, not an index column —
    # adding a column would not reach existing DBs (``create_all`` only creates
    # whole tables), so the pending filter runs in Python over a BOUNDED scan of
    # the most recent rows. That cap is what keeps one org's backlog from turning
    # every pass into a full-table read.
    _ENRICH_SCAN_CAP = 2000

    def list_pending_for_enrichment(
        self, org_id: str, *, limit: int = 25, skip_ids: set[str] | None = None
    ) -> list[BaseCompaction]:
        """Released digests still awaiting enrichment (``source == "pending"``),
        newest first, excluding ``skip_ids`` (typically the aged-out/abandoned set).
        """
        skip = skip_ids or set()
        out: list[BaseCompaction] = []
        with DBSession(self._engine) as db:
            stmt = (
                select(ReleasedCompactionRow)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
                .order_by(ReleasedCompactionRow.started_at.desc())  # type: ignore[attr-defined]
                .limit(self._ENRICH_SCAN_CAP)
            )
            for row in db.exec(stmt):
                if row.data.get("source") != "pending":
                    continue
                compaction = CompactionAdapter.validate_python(row.data)
                if compaction.id in skip:
                    continue
                out.append(compaction)
                if len(out) >= limit:
                    break
        return out

    def count_pending_for_enrichment(self, org_id: str) -> int:
        """How many released digests in this org are still ``source="pending"``
        (bounded by the same scan cap). Powers the admin enrichment view."""
        with DBSession(self._engine) as db:
            stmt = (
                select(ReleasedCompactionRow)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
                .order_by(ReleasedCompactionRow.started_at.desc())  # type: ignore[attr-defined]
                .limit(self._ENRICH_SCAN_CAP)
            )
            return sum(1 for row in db.exec(stmt) if row.data.get("source") == "pending")

    def orgs_with_pending(self) -> list[str]:
        """Orgs that have at least one pending digest. The batch pass iterates
        these so a quiet org costs nothing."""
        return sorted(
            org.id for org in self.list_orgs() if self.count_pending_for_enrichment(org.id) > 0
        )

    def save_enriched(
        self,
        compaction: BaseCompaction,
        *,
        org_id: str,
        db: DBSession | None = None,
        expected: BaseCompaction | None = None,
    ) -> bool:
        """Persist an enriched digest over its existing row.

        Deliberately NOT ``ingest_compaction``: the row's tenancy (team_id) and
        released state are preserved from what is already stored — enrichment
        must never re-home a compaction or change who owns it. Returns False when
        the row vanished (purged mid-pass), so the caller writes nothing.
        """
        with self._write(db) as db:
            row = db.get(ReleasedCompactionRow, _pk(org_id, compaction.id))
            if row is None or not row.released:
                return False
            # The digest the model read must still be the one stored: a re-ingest or
            # purge during inference wins, and this result is dropped.
            if expected is not None and CompactionAdapter.validate_python(row.data) != expected:
                return False
            # Refresh only the index columns that enrichment can legitimately move
            # (outcome), plus the authoritative payload. actor/project/team/started_at
            # are deterministic and stay exactly as ingested.
            row.outcome = str(compaction.outcome)
            row.data = compaction.model_dump(mode="json")
            db.add(row)
        return True

    def get_enrichment_state(self, org_id: str, compaction_id: str) -> EnrichmentStateRow | None:
        with DBSession(self._engine) as db:
            return db.get(EnrichmentStateRow, _pk(org_id, compaction_id))

    def record_enrichment_attempt(
        self, org_id: str, compaction_id: str, *, state: str, detail: str = "",
        count_attempt: bool = True,
        db: DBSession | None = None,
    ) -> int:
        """Record why a digest could not be enriched. Returns the attempt count.

        ``count_attempt=False`` is for WAITING — a digest whose raw simply has
        not arrived yet. Waiting is not failure: counting it burned all five
        attempts in ~25 minutes at the 5-minute pass interval, permanently
        abandoning any session whose raw upload ran late. Attempts now measure
        only real failed model calls; waiting digests retire on wall age alone.
        The row is still created either way, so ``first_seen_at`` starts the
        age-out clock on first sight.
        """
        now = _now_iso()
        with self._write(db) as db:
            row = db.get(EnrichmentStateRow, _pk(org_id, compaction_id))
            if row is None:
                row = EnrichmentStateRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    attempts=0,
                    first_seen_at=now,
                    updated_at=now,
                )
            if count_attempt:
                row.attempts += 1
            row.state = state
            row.detail = detail[:500]
            row.updated_at = now
            db.add(row)
            return row.attempts

    def reset_abandoned_enrichment(
        self, org_id: str, *, only_with_input: bool = True, limit: int = 200,
        db: DBSession | None = None,
    ) -> list[str]:
        """Recovery for the abandoned backlog: forget the give-up markers so the
        next pass retries those digests.

        ``only_with_input`` (the default) resets only digests that could now
        actually enrich — a raw transcript exists, or a native summary does —
        so the retry queue is never refilled with the same nothing that
        abandoned them. Bounded, because un-abandoning re-enters the metered
        queue and a large backlog should drain in deliberate slices.
        """
        reset: list[str] = []
        with self._write(db) as db:
            stmt = (
                select(EnrichmentStateRow)
                .where(EnrichmentStateRow.org_id == org_id)
                .where(EnrichmentStateRow.state == "abandoned")
                .limit(max(1, limit))
            )
            for row in db.exec(stmt):
                if only_with_input:
                    has_raw = (
                        db.get(RawTranscriptRow, f"raw::{org_id}::{row.compaction_id}")
                        is not None
                    )
                    comp_row = db.get(
                        ReleasedCompactionRow, _pk(org_id, row.compaction_id)
                    )
                    has_summary = bool(
                        comp_row is not None
                        and str(comp_row.data.get("native_summary") or "").strip()
                    )
                    still_pending = bool(
                        comp_row is not None
                        and comp_row.data.get("source") == "pending"
                    )
                    if not still_pending or not (has_raw or has_summary):
                        continue
                db.delete(row)
                reset.append(row.compaction_id)
        return reset

    def mark_enrichment_abandoned(
        self, org_id: str, compaction_id: str, *, detail: str, db: DBSession | None = None
    ) -> None:
        """Terminal state: never picked up again. Set when attempts or age are
        exhausted (raw never arrived / permanently failed)."""
        now = _now_iso()
        with self._write(db) as db:
            row = db.get(EnrichmentStateRow, _pk(org_id, compaction_id))
            if row is None:
                row = EnrichmentStateRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    attempts=1,
                    first_seen_at=now,
                    updated_at=now,
                )
            row.state = "abandoned"
            row.detail = detail[:500]
            row.updated_at = now
            db.add(row)

    def clear_enrichment_state(
        self, org_id: str, compaction_id: str, *, db: DBSession | None = None
    ) -> None:
        """Drop the bookkeeping row once the digest enriched successfully — the
        digest's own ``source`` is the record from then on."""
        with self._write(db) as db:
            row = db.get(EnrichmentStateRow, _pk(org_id, compaction_id))
            if row is not None:
                db.delete(row)

    def list_enrichment_state(
        self, org_id: str, *, state: str | None = None, limit: int = 200
    ) -> list[EnrichmentStateRow]:
        with DBSession(self._engine) as db:
            stmt = select(EnrichmentStateRow).where(EnrichmentStateRow.org_id == org_id)
            if state is not None:
                stmt = stmt.where(EnrichmentStateRow.state == state)
            stmt = stmt.order_by(EnrichmentStateRow.updated_at.desc()).limit(limit)  # type: ignore[attr-defined]
            return list(db.exec(stmt))

    def abandoned_enrichment_ids(self, org_id: str) -> set[str]:
        """Compaction ids the pass must stop retrying."""
        return {r.compaction_id for r in self.list_enrichment_state(org_id, state="abandoned")}

    # ── knowledge notes (org wiki; versions are rows, never deleted) ──────
    @staticmethod
    def _note_project(note: KnowledgeNote) -> str:
        """Denormalized Project-page index: first entities slug, else the scope
        slug, else "" (org-wide)."""
        if note.entities.projects:
            return note.entities.projects[0]
        if note.scope.startswith("project:"):
            return note.scope.removeprefix("project:")
        return ""

    def _note_row(self, note: KnowledgeNote) -> KnowledgeNoteRow:
        return KnowledgeNoteRow(
            id=_pk(note.org_id, note.id),
            org_id=note.org_id,
            note_id=note.id,
            kind=str(note.kind),
            scope=note.scope,
            project=self._note_project(note),
            status=str(note.status),
            source=str(note.source),
            updated_at=_utc_iso(note.updated_at),
            created_at=_utc_iso(note.created_at),
            data=note.model_dump(mode="json"),
        )

    def lock_wiki_project(self, org_id: str, *, db: DBSession, exclusive: bool = False) -> None:
        """Take the parent lock before any notes, also serializing publication with purge.

        A first overview has no predecessor to lock. Its publisher takes the
        exclusive lock before checking for a concurrently created human article.
        """
        if db.get(OrgRow, org_id, with_for_update={"read": not exclusive,
                                                   "key_share": exclusive}) is None:
            raise OrgNotFoundError(f"Unknown project {org_id!r}")

    def wiki_sources_present(self, org_id: str, ids: list[str], *, db: DBSession) -> bool:
        """Under the project lock, verify the released model inputs survived purge."""
        keys = {_pk(org_id, cid) for cid in ids}
        found = db.exec(select(ReleasedCompactionRow.id).where(
            ReleasedCompactionRow.org_id == org_id, col(ReleasedCompactionRow.id).in_(keys),
            col(ReleasedCompactionRow.released).is_(True),
        )).all()
        return len(found) == len(keys)

    def insert_note(self, note: KnowledgeNote, *, db: DBSession) -> None:
        self.lock_wiki_project(note.org_id, db=db)
        db.add(self._note_row(note))
        db.flush()

    def upsert_note(self, note: KnowledgeNote, *, db: DBSession | None = None) -> None:
        with self._write(db) as db:
            db.merge(self._note_row(note))

    def get_note(
        self, note_id: str, org_id: str, *, db: DBSession | None = None
    ) -> KnowledgeNote | None:
        with nullcontext(db) if db is not None else self._read_session() as session:
            row = session.get(KnowledgeNoteRow, _pk(org_id, note_id))
            if row is None or row.org_id != org_id or row.note_id != note_id:
                return None
            return KnowledgeNote.model_validate(row.data)

    def lock_live_note(
        self, note_id: str, org_id: str, *, db: DBSession, base_version: int | None = None,
        expected: KnowledgeNote | None = None,
    ) -> KnowledgeNote:
        """Check both the index and the document under the predecessor's write lock.

        Model calls also supply the exact snapshot they adjudicated: a confirm
        or a purge can change evidence or standing without incrementing version.
        """
        self.lock_wiki_project(org_id, db=db)
        row = db.get(KnowledgeNoteRow, _pk(org_id, note_id),
                     with_for_update=True, populate_existing=True)
        if row is None or row.org_id != org_id or row.note_id != note_id:
            raise NoteNotFoundError(f"note {note_id} not found in org {org_id}")
        note = KnowledgeNote.model_validate(row.data)
        if note.id != note_id or note.org_id != org_id:
            raise NoteNotFoundError("Note identity does not match this project")
        if (row.status == note.status and note.status != NoteStatus.superseded
                and note.superseded_by is None
                and (base_version is None or base_version == note.version)
                and (expected is None or note == expected)):
            return note
        head = note
        seen = {note.id}
        while head.superseded_by:
            successor = self.get_note(head.superseded_by, org_id, db=db)
            if (successor is None or successor.id in seen or successor.org_id != org_id
                    or successor.supersedes != head.id):
                raise StaleNoteError(None)
            seen.add(successor.id)
            head = successor
        raise StaleNoteError(head if head.status != NoteStatus.superseded else None)

    def query_notes(
        self,
        org_id: str,
        *,
        kind: str | None = None,
        status: str | None = None,
        source: str | None = None,
        project: str | None = None,
        scope: str | None = None,
        since: str | None = None,
        until: str | None = None,
        exclude_superseded: bool = True,
        limit: int | None = None,
        db: DBSession | None = None,
    ) -> list[KnowledgeNote]:
        """Live notes for an org, newest-updated first. ``exclude_superseded``
        (the default) returns only current versions — history is fetched
        explicitly via ``note_history``.

        ``until`` bounds ``updated_at`` from above, mirroring
        ``query_compactions``: it is what makes all-time cursor pagination work
        on the wiki's browse-by-kind pages, where ``since``-windowing would hide
        everything older than the feed window."""
        with self._read(db) as db:
            stmt = select(KnowledgeNoteRow).where(KnowledgeNoteRow.org_id == org_id)
            if kind is not None:
                stmt = stmt.where(KnowledgeNoteRow.kind == kind)
            if status is not None:
                stmt = stmt.where(KnowledgeNoteRow.status == status)
            elif exclude_superseded:
                stmt = stmt.where(KnowledgeNoteRow.status != str(NoteStatus.superseded))
            if source is not None:
                stmt = stmt.where(KnowledgeNoteRow.source == source)
            if project is not None:
                stmt = stmt.where(func.lower(KnowledgeNoteRow.project) == project.lower())
            if scope is not None:
                stmt = stmt.where(KnowledgeNoteRow.scope == scope)
            since_norm = _normalize_since(since)
            if since_norm is not None:
                stmt = stmt.where(col(KnowledgeNoteRow.updated_at) >= since_norm)
            bound = _until_bound(until)
            if bound is not None:
                op, value = bound
                column = col(KnowledgeNoteRow.updated_at)
                stmt = stmt.where(column < value if op == "<" else column <= value)
            stmt = stmt.order_by(KnowledgeNoteRow.updated_at.desc())  # type: ignore[attr-defined]
            if limit is not None:
                stmt = stmt.limit(limit)
            return [KnowledgeNote.model_validate(row.data) for row in db.exec(stmt)]

    def supersede_note(
        self, old_id: str, new_note: KnowledgeNote, org_id: str, *,
        base_version: int | None = None, db: DBSession | None = None,
    ) -> None:
        """Append a new row and retire the locked predecessor in the same transaction."""
        with self._write(db) as db:
            old = self.lock_live_note(old_id, org_id, base_version=base_version, db=db)
            if (new_note.org_id != org_id or new_note.id == old_id
                    or new_note.version != old.version + 1 or new_note.superseded_by is not None
                    or new_note.status == NoteStatus.superseded):
                raise ValueError("Invalid successor for this wiki revision")
            new_note = new_note.model_copy(update={"supersedes": old_id})
            self.insert_note(new_note, db=db)
            retired = old.model_copy(update={"status": NoteStatus.superseded,
                                             "superseded_by": new_note.id})
            self.upsert_note(retired, db=db)

    # ── project-overview pass bookkeeping ────────────────────────────────
    def overview_state(self, org_id: str) -> dict[str, ProjectOverviewStateRow]:
        """Every project's overview state for an org, keyed by project."""
        with DBSession(self._engine) as db:
            stmt = select(ProjectOverviewStateRow).where(
                ProjectOverviewStateRow.org_id == org_id
            )
            return {row.project: row for row in db.exec(stmt)}

    def get_overview_state(self, org_id: str, project: str) -> ProjectOverviewStateRow | None:
        """One project's row. Separate from ``overview_state`` because a page
        render asks about a single project and should not load the org's whole
        table to answer."""
        with DBSession(self._engine) as db:
            return db.get(ProjectOverviewStateRow, _pk(org_id, project))

    def clear_overview_state(
        self, org_id: str, project: str, *, db: DBSession | None = None
    ) -> bool:
        """Forget everything the pass decided about one project, so the next pass
        treats it as new. Returns False when there was nothing to forget.

        This is the ONLY way out of ``insufficient`` and ``abandoned``: both
        record the contributors hash, and the pass then skips the project until
        new sessions change that hash. When the cause was transient — a bad model
        day, a provider outage, a prompt since improved — the work never changes,
        so nothing would ever retry it. Deleting the row rather than resetting a
        field keeps that recovery in one place: there is exactly one shape a
        never-attempted project has, and this restores it.
        """
        with self._write(db) as db:
            row = db.get(ProjectOverviewStateRow, _pk(org_id, project))
            if row is None:
                return False
            db.delete(row)
            return True

    def lock_overview_project(self, db: DBSession, org_id: str, project: str) -> None:
        """Serialize overview publication for one project, even before it has any
        state row. SQLite writers are already serialized by BEGIN IMMEDIATE."""
        if self.engine.dialect.name == "postgresql":
            db.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"overview:{_pk(org_id, project)}"},
            )

    def mark_overview_done(
        self,
        org_id: str,
        project: str,
        *,
        contributors_hash: str,
        note_id: str = "",
        state: str = "done",
        db: DBSession | None = None,
    ) -> None:
        with self._write(db) as db:
            db.merge(
                ProjectOverviewStateRow(
                    id=_pk(org_id, project),
                    org_id=org_id,
                    project=project,
                    contributors_hash=contributors_hash,
                    note_id=note_id,
                    state=state,
                    attempts=0,
                    detail="",
                    updated_at=_now_iso(),
                )
            )

    def record_overview_failure(
        self, org_id: str, project: str, *, detail: str, db: DBSession | None = None
    ) -> int:
        """Bump the attempt counter. Returns the new count so the caller can
        decide to abandon — bounded retries, same posture as enrichment."""
        with self._write(db) as db:
            row = db.get(ProjectOverviewStateRow, _pk(org_id, project))
            attempts = (row.attempts if row else 0) + 1
            db.merge(
                ProjectOverviewStateRow(
                    id=_pk(org_id, project),
                    org_id=org_id,
                    project=project,
                    contributors_hash=row.contributors_hash if row else "",
                    note_id=row.note_id if row else "",
                    state="failed",
                    attempts=attempts,
                    detail=detail[:500],
                    updated_at=_now_iso(),
                )
            )
            return attempts

    def mark_overview_abandoned(
        self, org_id: str, project: str, *, detail: str, db: DBSession | None = None
    ) -> None:
        with self._write(db) as db:
            row = db.get(ProjectOverviewStateRow, _pk(org_id, project))
            db.merge(
                ProjectOverviewStateRow(
                    id=_pk(org_id, project),
                    org_id=org_id,
                    project=project,
                    contributors_hash=row.contributors_hash if row else "",
                    note_id=row.note_id if row else "",
                    state="abandoned",
                    attempts=row.attempts if row else 0,
                    detail=detail[:500],
                    updated_at=_now_iso(),
                )
            )

    def list_overview_state(
        self, org_id: str, *, state: str | None = None, limit: int = 200
    ) -> list[ProjectOverviewStateRow]:
        with DBSession(self._engine) as db:
            stmt = select(ProjectOverviewStateRow).where(
                ProjectOverviewStateRow.org_id == org_id
            )
            if state is not None:
                stmt = stmt.where(ProjectOverviewStateRow.state == state)
            return list(db.exec(stmt.limit(limit)))

    # ── knowledge graph edges ────────────────────────────────────────────
    def add_edges(
        self, org_id: str, edges: list[dict[str, Any]], *, db: DBSession | None = None
    ) -> int:
        """Upsert typed edges. Idempotent on (org, src, relation, dst), so a
        re-consolidation of the same digest rewrites rather than duplicates."""
        if not edges:
            return 0
        now = _now_iso()
        with self._write(db) as db:
            for e in edges:
                key = f"{org_id}::{e['src_id']}::{e['relation']}::{e['dst_id']}"
                db.merge(
                    KnowledgeEdgeRow(
                        id=key,
                        org_id=org_id,
                        src_type=e["src_type"],
                        src_id=e["src_id"],
                        dst_type=e["dst_type"],
                        dst_id=e["dst_id"],
                        relation=e["relation"],
                        weight=float(e.get("weight", 1.0)),
                        evidence_id=str(e.get("evidence_id", "")),
                        created_at=now,
                    )
                )
        return len(edges)

    def edges_for(
        self, org_id: str, node_id: str, *, relations: list[str] | None = None
    ) -> list[KnowledgeEdgeRow]:
        """Every edge touching a node, in EITHER direction.

        Both directions on purpose: "what contradicts this note" and "what this
        note contradicts" are the same question to a reader, and an API that
        made them ask twice would be answering the storage layout rather than
        the question.
        """
        with DBSession(self._engine) as db:
            stmt = select(KnowledgeEdgeRow).where(KnowledgeEdgeRow.org_id == org_id)
            stmt = stmt.where(
                (col(KnowledgeEdgeRow.src_id) == node_id)
                | (col(KnowledgeEdgeRow.dst_id) == node_id)
            )
            if relations:
                stmt = stmt.where(col(KnowledgeEdgeRow.relation).in_(relations))
            return list(db.exec(stmt))

    _HISTORY_CAP = 50

    def note_history(
        self, note_id: str, org_id: str, *, db: DBSession | None = None
    ) -> list[KnowledgeNote]:
        """The version chain ending at ``note_id``, newest first (bounded walk)."""
        out: list[KnowledgeNote] = []
        current: str | None = note_id
        while current is not None and len(out) < self._HISTORY_CAP:
            note = self.get_note(current, org_id, db=db)
            if note is None:
                break
            out.append(note)
            current = note.supersedes
        return out

    # ── note vectors (semantic retrieval cache for the wiki/Q&A layer) ────
    def note_vector_meta(self, org_id: str) -> dict[str, tuple[int, str]]:
        with self._read_session() as db:
            stmt = select(KnowledgeNoteVectorRow).where(KnowledgeNoteVectorRow.org_id == org_id)
            return {r.note_id: (r.dim, r.text_hash) for r in db.exec(stmt)}

    def upsert_note_vector(
        self, org_id: str, note_id: str, *, dim: int, text_hash: str, vec: list[float]
    ) -> None:
        with self.transaction() as db:
            db.merge(
                KnowledgeNoteVectorRow(
                    id=_pk(org_id, note_id),
                    org_id=org_id,
                    note_id=note_id,
                    dim=dim,
                    text_hash=text_hash,
                    vec=vec,
                )
            )

    def get_note_vectors(self, org_id: str, ids: list[str], *, dim: int) -> dict[str, list[float]]:
        wanted = list(dict.fromkeys(ids))
        out: dict[str, list[float]] = {}
        with self._read_session() as db:
            for i in range(0, len(wanted), 900):
                chunk = wanted[i : i + 900]
                stmt = (
                    select(KnowledgeNoteVectorRow)
                    .where(KnowledgeNoteVectorRow.org_id == org_id)
                    .where(col(KnowledgeNoteVectorRow.note_id).in_(chunk))
                    .where(KnowledgeNoteVectorRow.dim == dim)
                )
                for r in db.exec(stmt):
                    out[r.note_id] = r.vec
        return out

    # ── consolidation bookkeeping (compactions → knowledge notes) ─────────
    # INVERTED vs enrichment: a ``done`` row marks each processed compaction,
    # because ``source`` flips on enrichment and can't double as this marker.
    def consolidation_meta(self, org_id: str) -> dict[str, ConsolidationStateRow]:
        with DBSession(self._engine) as db:
            stmt = select(ConsolidationStateRow).where(ConsolidationStateRow.org_id == org_id)
            return {r.compaction_id: r for r in db.exec(stmt)}

    def list_unconsolidated(
        self, org_id: str, *, limit: int = 25, skip_ids: set[str] | None = None
    ) -> list[BaseCompaction]:
        """Enriched, released compactions with no ``done``/``abandoned`` row,
        newest first. ``failed`` rows stay eligible — the pass bounds retries via
        the attempt counter. Bounded scan like enrichment."""
        skip = skip_ids or set()
        meta = self.consolidation_meta(org_id)
        out: list[BaseCompaction] = []
        with DBSession(self._engine) as db:
            stmt = (
                select(ReleasedCompactionRow)
                .where(ReleasedCompactionRow.org_id == org_id)
                .where(ReleasedCompactionRow.released == True)  # noqa: E712 - SQL boolean column
                .order_by(ReleasedCompactionRow.started_at.desc())  # type: ignore[attr-defined]
                .limit(self._ENRICH_SCAN_CAP)
            )
            for row in db.exec(stmt):
                if row.data.get("source") == "pending":
                    continue  # not enriched yet — nothing qualitative to consolidate
                compaction = CompactionAdapter.validate_python(row.data)
                state = meta.get(compaction.id)
                if state is not None and state.state in ("done", "abandoned"):
                    continue
                if compaction.id in skip:
                    continue
                out.append(compaction)
                if len(out) >= limit:
                    break
        return out

    def count_unconsolidated(self, org_id: str) -> int:
        """Bounded count behind the admin consolidation view."""
        return len(self.list_unconsolidated(org_id, limit=self._ENRICH_SCAN_CAP))

    def orgs_with_unconsolidated(self) -> list[str]:
        """Orgs with at least one enriched-but-unconsolidated digest — a quiet
        org costs the batch pass nothing."""
        return sorted(
            org.id
            for org in self.list_orgs()
            if self.list_unconsolidated(org.id, limit=1)
        )

    def consolidation_inputs_current(
        self, db: DBSession, org_id: str, compaction: BaseCompaction, notes: list[KnowledgeNote]
    ) -> bool:
        """True when what the model read still matches what is stored: the digest is
        unchanged, not yet consolidated, and every candidate note is unedited. Read
        inside the publishing transaction, so a human edit or purge always wins."""
        row = db.get(ReleasedCompactionRow, _pk(org_id, compaction.id))
        if row is None or not row.released:
            return False
        if CompactionAdapter.validate_python(row.data) != compaction:
            return False
        marker = db.get(ConsolidationStateRow, _pk(org_id, compaction.id))
        if marker is not None and marker.state in ("done", "abandoned"):
            return False
        for note in notes:
            current = db.get(KnowledgeNoteRow, _pk(org_id, note.id))
            if current is None or KnowledgeNote.model_validate(current.data) != note:
                return False
        return True

    def mark_consolidated(
        self, org_id: str, compaction_id: str, *, db: DBSession | None = None
    ) -> None:
        now = _now_iso()
        with self._write(db) as db:
            db.merge(
                ConsolidationStateRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    state="done",
                    updated_at=now,
                )
            )

    def record_consolidation_failure(
        self, org_id: str, compaction_id: str, *, detail: str = "", db: DBSession | None = None
    ) -> int:
        """Bump the attempt counter for a compaction that could NOT be
        consolidated. Returns the new count so the caller can abandon it."""
        now = _now_iso()
        with self._write(db) as db:
            row = db.get(ConsolidationStateRow, _pk(org_id, compaction_id))
            if row is None:
                row = ConsolidationStateRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    attempts=0,
                    updated_at=now,
                )
            row.attempts += 1
            row.state = "failed"
            row.detail = detail[:500]
            row.updated_at = now
            db.add(row)
            return row.attempts

    def mark_consolidation_abandoned(
        self, org_id: str, compaction_id: str, *, detail: str, db: DBSession | None = None
    ) -> None:
        """Terminal: never picked up again (attempts exhausted)."""
        now = _now_iso()
        with self._write(db) as db:
            row = db.get(ConsolidationStateRow, _pk(org_id, compaction_id))
            if row is None:
                row = ConsolidationStateRow(
                    id=_pk(org_id, compaction_id),
                    org_id=org_id,
                    compaction_id=compaction_id,
                    attempts=1,
                    updated_at=now,
                )
            row.state = "abandoned"
            row.detail = detail[:500]
            row.updated_at = now
            db.add(row)

    def list_consolidation_state(
        self, org_id: str, *, state: str | None = None, limit: int = 200
    ) -> list[ConsolidationStateRow]:
        with DBSession(self._engine) as db:
            stmt = select(ConsolidationStateRow).where(ConsolidationStateRow.org_id == org_id)
            if state is not None:
                stmt = stmt.where(ConsolidationStateRow.state == state)
            stmt = stmt.order_by(ConsolidationStateRow.updated_at.desc()).limit(limit)  # type: ignore[attr-defined]
            return list(db.exec(stmt))

    # ── purge (admin-only; see purge.py for the selection predicate) ──────
    def delete_compactions(
        self, org_id: str, ids: list[str], *, db: DBSession | None = None
    ) -> tuple[int, int]:
        """Delete compactions and everything DERIVED from them, in ONE transaction.

        Three tables move together — the released compaction row, its
        raw-transcript record, and its cached embedding vector — because leaving
        any one behind orphans it: a stale vector keeps the digest answering
        semantic search after it was purged, and a stale raw record points the
        founder drill path at a blob that no longer exists.

        Object-store blobs are NOT deleted here; the caller removes those first
        and abandons this call if any blob deletion fails (see ``purge.purge``).

        Returns ``(compactions_deleted, vectors_deleted)``.
        """
        removed = 0
        vectors = 0
        with self._write(db) as db:
            # Exclude wiki publishers until all successor evidence has been stripped.
            db.get(OrgRow, org_id, with_for_update={"key_share": True})
            raw_tables = self._raw_tables(db)
            for compaction_id in ids:
                pk = _pk(org_id, compaction_id)
                row = db.get(ReleasedCompactionRow, pk)
                if row is not None:
                    db.delete(row)
                    removed += 1
                vec = db.get(ReleasedCompactionVectorRow, pk)
                if vec is not None:
                    db.delete(vec)
                    vectors += 1
                for model in raw_tables:
                    db.execute(sa_delete(model).where(
                        col(model.compaction_id) == compaction_id, col(model.org_id) == org_id
                    ))
                # Enrichment bookkeeping is derived too — drop it so a purged id
                # can't resurface as a permanently "waiting" ghost.
                state = db.get(EnrichmentStateRow, pk)
                if state is not None:
                    db.delete(state)
                cstate = db.get(ConsolidationStateRow, pk)
                if cstate is not None:
                    db.delete(cstate)
            # Knowledge notes cite compactions as evidence; a purged id must not
            # keep grounding claims. Strip citations in the same transaction; an
            # AI note left with no evidence goes ``stale`` (human notes stand on
            # their author's authority, not their evidence).
            purged = set(ids)
            now = _now_iso()
            note_stmt = select(KnowledgeNoteRow).where(KnowledgeNoteRow.org_id == org_id)
            for note_row in db.exec(note_stmt):
                data = note_row.data
                evidence = [e for e in data.get("evidence", []) if e not in purged]
                disputed = [d for d in data.get("disputed_by", []) if d not in purged]
                if len(evidence) == len(data.get("evidence", [])) and len(disputed) == len(
                    data.get("disputed_by", [])
                ):
                    continue
                note = KnowledgeNote.model_validate(data)
                # A rationale note's BODY quotes what a person actually typed.
                # Going ``stale`` is enough for every other kind — the claim stops
                # being load-bearing but the model's prose about the work is
                # harmless to leave rendered. Here it is not: purging a session is
                # how someone removes what was said, and a stale badge over their
                # own sentence still leaves the sentence on the page. So the note
                # goes with the evidence.
                if not evidence and str(note.kind) == "rationale":
                    db.delete(note_row)
                    continue
                update: dict[str, Any] = {
                    "evidence": evidence,
                    "disputed_by": disputed,
                    "updated_at": _parse_iso(now),
                }
                if (
                    not evidence
                    and str(note.source) == "ai"
                    and str(note.status) not in ("superseded",)
                ):
                    update["status"] = NoteStatus.stale
                note = note.model_copy(update=update)
                note_row.status = str(note.status)
                note_row.updated_at = now
                note_row.data = note.model_dump(mode="json")
                db.add(note_row)
            # Thread copies, pending proposals and mining results built on these
            # sessions go in the same transaction.
            sweep_purged(db, org_id, ids)
        return removed, vectors

    def record_purge_audit(
        self,
        *,
        org_id: str,
        dry_run: bool,
        matched: int,
        deleted: int,
        selector: dict[str, Any],
        sample_ids: list[str],
        actor: str = "admin",
        error: str | None = None,
        grant_ref: str | None = None,
        db: DBSession | None = None,
    ) -> str:
        """Append an audit row for a purge. Dry runs are audited too — knowing
        someone probed for deletable rows is itself of governance interest, and it
        ties a later confirmed delete back to the preview it was based on."""
        audit_id = f"pg-{uuid.uuid4().hex[:12]}"
        with self._write(db) as db:
            db.merge(
                PurgeAuditRow(
                    id=audit_id,
                    org_id=org_id,
                    dry_run=dry_run,
                    matched=matched,
                    deleted=deleted,
                    created_at=_now_iso(),
                    data={
                        **({"grant_ref": grant_ref, "kind": "operator", "ingress": "admin",
                            "action": "operator.purge", "outcome": "allow"} if grant_ref else {}),
                        "selector": selector,
                        "sample_ids": sample_ids,
                        "actor": actor,
                        "error": error,
                    },
                )
            )
        return audit_id

    def list_purge_audit(self, org_id: str, *, limit: int = 100) -> list[PurgeAuditRow]:
        with DBSession(self._engine) as db:
            stmt = (
                select(PurgeAuditRow)
                .where(PurgeAuditRow.org_id == org_id)
                .order_by(PurgeAuditRow.created_at.desc())  # type: ignore[attr-defined]
                .limit(limit)
            )
            return list(db.exec(stmt))

    # ── action queue (seam) ──────────────────────────────────────────────
    def enqueue_action(
        self,
        *,
        action_id: str,
        org_id: str,
        payload: dict[str, Any],
        team_id: str | None = None,
        db: DBSession | None = None,
    ) -> str:
        """Enqueue a pending org action (e.g. an auto-drafted skill) for approval."""
        queue_id = f"queue-{uuid.uuid4().hex[:12]}"
        with self._write(db) as db:
            db.merge(
                ActionQueueRow(
                    id=queue_id,
                    action_id=action_id,
                    org_id=org_id,
                    team_id=team_id,
                    status="pending",
                    created_at=_now_iso(),
                    data=payload,
                )
            )
        return queue_id

    def list_queue(self, org_id: str, *, status: str = "pending") -> list[ActionQueueRow]:
        with DBSession(self._engine) as db:
            stmt = (
                select(ActionQueueRow)
                .where(ActionQueueRow.org_id == org_id)
                .where(ActionQueueRow.status == status)
            )
            return list(db.exec(stmt))

    # ── founder-query audit ──────────────────────────────────────────────
    def record_founder_query(
        self,
        *,
        org_id: str,
        query: str,
        insufficient: bool,
        citations: list[str],
        individual: bool = False,
        db: DBSession | None = None,
    ) -> str:
        """Append an audit row for a founder query (governance / transparency).

        ``individual=True`` marks a query that could name a person —
        the accountability record for the privacy escalation."""
        audit_id = f"fq-{uuid.uuid4().hex[:12]}"
        with self._write(db) as db:
            db.merge(
                FounderQueryAuditRow(
                    id=audit_id,
                    org_id=org_id,
                    query=query[:500],
                    insufficient=insufficient,
                    citation_count=len(citations),
                    created_at=_now_iso(),
                    data={"citations": citations, "individual": individual},
                )
            )
        return audit_id

    def list_founder_audit(
        self, org_id: str, *, limit: int = 100, db: DBSession | None = None
    ) -> list[FounderQueryAuditRow]:
        with nullcontext(db) if db is not None else DBSession(self.engine) as db:
            stmt = (
                select(FounderQueryAuditRow)
                .where(FounderQueryAuditRow.org_id == org_id)
                .order_by(FounderQueryAuditRow.created_at.desc())  # type: ignore[attr-defined]
                .limit(limit)
            )
            return list(db.exec(stmt))

    # ── LLM usage metering + org quotas (hosted multi-tenant) ────────────
    def add_llm_usage(
        self,
        org_id: str,
        month: str,
        *,
        input_tokens: int,
        output_tokens: int,
        est_cost_usd: float,
    ) -> None:
        """Atomically accumulate one LLM call into the org's monthly bucket.

        SQL-side increments (not read-modify-write): handlers run concurrently
        in FastAPI's threadpool, and lost updates would under-count spend.
        """
        with self.transaction() as db:
            db.execute(text("""
                INSERT INTO llm_usage
                    (id, org_id, month, calls, input_tokens, output_tokens, est_cost_usd)
                VALUES (:id, :org, :month, 1, :i, :o, :cost)
                ON CONFLICT (id) DO UPDATE SET calls = llm_usage.calls + 1,
                    input_tokens = llm_usage.input_tokens + excluded.input_tokens,
                    output_tokens = llm_usage.output_tokens + excluded.output_tokens,
                    est_cost_usd = llm_usage.est_cost_usd + excluded.est_cost_usd
            """), {"id": f"{org_id}::{month}", "org": org_id, "month": month,
                   "i": input_tokens, "o": output_tokens, "cost": est_cost_usd})

    def add_llm_usage_purpose(
        self,
        org_id: str,
        month: str,
        purpose: str,
        *,
        input_tokens: int,
        output_tokens: int,
        est_cost_usd: float,
    ) -> None:
        """Attribution twin of ``add_llm_usage`` — same race-safe SQL increment,
        keyed by (org, month, purpose). The cap check never reads this table;
        it exists so an exhausted cap can be traced to the pass that spent it."""
        with self.transaction() as db:
            db.execute(text("""
                INSERT INTO llm_usage_purpose
                    (id, org_id, month, purpose, calls, input_tokens, output_tokens, est_cost_usd)
                VALUES (:id, :org, :month, :purpose, 1, :i, :o, :cost)
                ON CONFLICT (id) DO UPDATE SET calls = llm_usage_purpose.calls + 1,
                    input_tokens = llm_usage_purpose.input_tokens + excluded.input_tokens,
                    output_tokens = llm_usage_purpose.output_tokens + excluded.output_tokens,
                    est_cost_usd = llm_usage_purpose.est_cost_usd + excluded.est_cost_usd
            """), {"id": f"{org_id}::{month}::{purpose}", "org": org_id,
                   "month": month, "purpose": purpose,
                   "i": input_tokens, "o": output_tokens, "cost": est_cost_usd})

    def list_llm_usage_purposes(self, org_id: str, month: str) -> list[LlmUsagePurposeRow]:
        with DBSession(self._engine) as db:
            stmt = (
                select(LlmUsagePurposeRow)
                .where(LlmUsagePurposeRow.org_id == org_id)
                .where(LlmUsagePurposeRow.month == month)
            )
            return list(db.exec(stmt))

    def get_llm_usage(self, org_id: str, month: str) -> LlmUsageRow:
        """The org's usage bucket for a month (a zeroed row when none exists yet)."""
        with self._read_session() as db:
            row = db.get(LlmUsageRow, f"{org_id}::{month}")
            return row or LlmUsageRow(
                id=f"{org_id}::{month}", org_id=org_id, month=month
            )

    def list_llm_usage(self, org_id: str, *, limit: int = 12) -> list[LlmUsageRow]:
        with DBSession(self._engine) as db:
            stmt = (
                select(LlmUsageRow)
                .where(LlmUsageRow.org_id == org_id)
                .order_by(LlmUsageRow.month.desc())  # type: ignore[attr-defined]
                .limit(limit)
            )
            return list(db.exec(stmt))

    def set_org_quota(
        self, org_id: str, monthly_cap_usd: float | None, *, db: DBSession | None = None
    ) -> None:
        with self._write(db) as db:
            db.merge(OrgQuotaRow(org_id=org_id, monthly_cap_usd=monthly_cap_usd))

    def set_org_privacy(
        self, org_id: str, mode: str, *, db: DBSession | None = None
    ) -> None:
        with self._write(db) as db:
            db.merge(OrgPrivacyRow(org_id=org_id, mode=mode))

    def get_org_privacy(self, org_id: str) -> str | None:
        """The org's privacy mode override ('open' | 'k_anon'), or None for default."""
        with self._read_session() as db:
            row = db.get(OrgPrivacyRow, org_id)
            return row.mode if row else None

    def get_org_quota(self, org_id: str) -> float | None:
        """The org's cap override, or None when the server default applies."""
        with self._read_session() as db:
            row = db.get(OrgQuotaRow, org_id)
            return row.monthly_cap_usd if row else None

    # ── consent registry (seam) ──────────────────────────────────────────
    def set_consent(
        self, *, org_id: str, subject: str, action_category: str, state: str
    ) -> None:
        with self.transaction() as db:
            db.merge(
                OrgConsentRow(
                    id=f"{org_id}:{subject}:{action_category}",
                    org_id=org_id,
                    subject=subject,
                    action_category=action_category,
                    state=state,
                    data={"state": state},
                )
            )


__all__ = ["ServerStore", "NotReleasedError"]
