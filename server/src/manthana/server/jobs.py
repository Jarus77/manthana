"""SQL job queue. All times are Unix seconds from the database clock.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, Insert, literal_column, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import Session, col, select

from .directory import foundation_phase
from .store import ServerStore
from .tables import JobReceiptRow, JobRow, OrgRow, ScheduleCursorRow

_ACTIVE = ("queued", "running")
_LEASE_SECONDS = 60
_MAX_ATTEMPTS = 5
# Aggregate counts returned by the enrichment, consolidation and overview passes.
_SYSTEM_COUNTERS = frozenset({
    "enriched", "waiting", "rationale", "failed", "abandoned", "quota_blocked",
    "consolidated", "new_notes", "supported", "disputed", "refined",
    "written", "skipped_unchanged", "skipped_human", "insufficient",
})


@dataclass(frozen=True)
class JobLease:
    id: str
    org_id: str | None
    kind: str
    payload: dict[str, Any]
    token: str
    attempt: int


class FoundationInactive(RuntimeError):
    """Durable work is dormant until activation."""


class LeaseLost(RuntimeError):
    """The claimant no longer owns this job."""


def _db_clock(db: Session) -> float:
    sql = (
        "SELECT extract(epoch FROM pg_catalog.clock_timestamp())"
        if db.get_bind().dialect.name == "postgresql"
        else "SELECT (julianday('now') - 2440587.5) * 86400"
    )
    return float(db.execute(text(sql)).scalar_one())


def _insert(db: Session, model):
    return pg_insert(model) if db.get_bind().dialect.name == "postgresql" else sqlite_insert(model)


def _applied(db: Session, stmt: Insert) -> bool:
    # Each upsert affects zero or one row. SQLite before 3.35 cannot use RETURNING.
    if db.get_bind().dialect.name == "sqlite":
        return db.exec(stmt.inline()).rowcount == 1
    return db.execute(stmt.returning(literal_column("1"))).scalar_one_or_none() is not None


def _require_active(db: Session) -> None:
    if foundation_phase(db) != "active":
        raise FoundationInactive("The durable job queue requires an active foundation")


def _lock_job_org(db: Session, org_id: str | None) -> None:
    # Match delete_org's parent-first lock order before locking a tenant job or cursor.
    if org_id is not None and db.get_bind().dialect.name == "postgresql":
        db.exec(
            select(OrgRow.id).where(OrgRow.id == org_id).with_for_update(read=True, key_share=True)
        ).first()


def _scope(org_id: str | None) -> str:
    return "system" if org_id is None else f"org:{org_id}"


def lookup_active_mine(db: Session, org_id: str) -> JobRow | None:
    if foundation_phase(db, read_only=True) != "active":
        return None
    return db.exec(
        select(JobRow).where(
            JobRow.org_id == org_id, JobRow.kind == "mine", col(JobRow.state).in_(_ACTIVE)
        )
    ).one_or_none()


def latest_mine(db: Session, org_id: str) -> JobRow | None:
    if foundation_phase(db, read_only=True) != "active":
        return None
    # SQLite's clock can assign the same millisecond to successive mines.
    tie = literal_column("rowid") if db.get_bind().dialect.name == "sqlite" else col(JobRow.id)
    return db.exec(
        select(JobRow)
        .where(JobRow.org_id == org_id, JobRow.kind == "mine")
        .order_by(col(JobRow.created_at).desc(), tie.desc())
        .limit(1)
    ).first()


class JobQueue:
    def __init__(self, engine: Engine, clock: Callable[[Session], float]) -> None:
        self._store = ServerStore(engine)
        self._now = clock

    def enqueue(
        self,
        org_id: str | None,
        kind: str,
        key: str,
        payload: dict[str, Any],
        *,
        db: Session | None = None,
        initiating_uid: str | None = None,
        grant_fingerprint: str | None = None,
        grant_revocation_key: str | None = None,
        grant_expires_at: int | None = None,
    ) -> str:
        """Enqueue once per scope/kind/key. Global jobs carry only scheduling metadata."""
        if org_id is None and (payload or kind == "mine" or initiating_uid is not None):
            raise ValueError("Global jobs cannot carry tenant data")
        delegation = (initiating_uid, grant_fingerprint, grant_revocation_key, grant_expires_at)
        if any(v is not None for v in delegation) and (
            not initiating_uid
            or grant_expires_at is None
            or not all(re.fullmatch(r"[0-9a-f]{64}", v or "")
                       for v in (grant_fingerprint, grant_revocation_key))
        ):
            raise ValueError(
                "Delegated jobs require a UID, credential fingerprint, revocation key and expiry"
            )
        with nullcontext(db) if db is not None else self._store.transaction() as session:
            _require_active(session)
            scope = _scope(org_id)
            jid = uuid4().hex
            now = self._now(session)
            stmt = (
                _insert(session, JobRow)
                .values(
                    id=jid,
                    org_id=org_id,
                    scope=scope,
                    kind=kind,
                    key=key,
                    payload=payload,
                    state="queued",
                    created_at=now,
                    available_at=now,
                    attempts=0,
                    initiating_uid=initiating_uid,
                    grant_fingerprint=grant_fingerprint,
                    grant_revocation_key=grant_revocation_key,
                    grant_expires_at=grant_expires_at,
                )
                .on_conflict_do_nothing()
            )
            if _applied(session, stmt):
                return jid
            row = session.exec(
                select(JobRow).where(JobRow.scope == scope, JobRow.kind == kind, JobRow.key == key)
            ).one_or_none()
            if row is None:
                raise ValueError("Another mine is active for this project")
            if (
                json.dumps(row.payload, sort_keys=True) != json.dumps(payload, sort_keys=True)
                or (row.initiating_uid, row.grant_fingerprint, row.grant_revocation_key,
                    row.grant_expires_at) != delegation
            ):
                raise ValueError("Conflicting payload or delegation for this job key")
            return row.id

    def get(self, job_id: str) -> JobRow | None:
        with Session(self._store.engine) as db:
            if foundation_phase(db, read_only=True) != "active":
                return None
            return db.get(JobRow, job_id)

    def claim(self, worker: str) -> JobLease | None:
        # Commit each exhausted lease separately so cleanup never holds a backlog of row locks.
        while True:
            with self._store.transaction() as db:
                if foundation_phase(db) != "active":
                    return None
                now = self._now(db)
                row = db.exec(
                    select(JobRow)
                    .where(
                        col(JobRow.state).in_(_ACTIVE),
                        JobRow.available_at <= now,
                    )
                    .order_by(col(JobRow.available_at), col(JobRow.created_at), col(JobRow.id))
                    .limit(1)
                    .with_for_update(skip_locked=True)
                ).first()
                if row is None:
                    return None
                if row.attempts == _MAX_ATTEMPTS:
                    row.state, row.error = "dead", "lease expired"
                    row.token = row.worker = None
                    continue
                row.attempts += 1
                row.state, row.worker, row.token = "running", worker, secrets.token_hex(32)
                row.available_at = now + _LEASE_SECONDS
                return JobLease(row.id, row.org_id, row.kind, row.payload, row.token, row.attempts)

    def _owned(self, db: Session, lease: JobLease) -> tuple[JobRow, float]:
        _require_active(db)
        _lock_job_org(db, lease.org_id)
        row = db.exec(
            select(JobRow)
            .where(JobRow.id == lease.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        # Read time after acquiring the lock, including when a publisher held it past expiry.
        now = self._now(db)
        if (
            row is None
            or row.state != "running"
            or row.token != lease.token
            or row.attempts != lease.attempt
            or row.org_id != lease.org_id
            or row.kind != lease.kind
            or row.available_at <= now
        ):
            raise LeaseLost("Job lease expired or superseded")
        return row, now

    def guard(self, db: Session, lease: JobLease) -> None:
        """Fence an effect in the transaction that publishes it."""
        self._owned(db, lease)

    def renew(self, lease: JobLease) -> bool:
        with self._store.transaction() as db:
            try:
                row, now = self._owned(db, lease)
            except LeaseLost:
                return False
            row.available_at = now + _LEASE_SECONDS
            return True

    def finish(self, lease: JobLease, result: dict[str, Any], *, db: Session | None = None) -> bool:
        with nullcontext(db) if db is not None else self._store.transaction() as session:
            try:
                row, _ = self._owned(session, lease)
            except LeaseLost:
                return False
            if row.org_id is None and any(
                key not in _SYSTEM_COUNTERS or type(value) is not int or value < 0
                for key, value in result.items()
            ):
                raise ValueError("System job results require named, nonnegative integer counters")
            row.state, row.result, row.error = "done", result, None
            row.token = row.worker = None
            session.flush()
            return True

    def release(self, lease: JobLease) -> bool:
        """Hand back a claim whose handler never started, without spending an attempt."""
        with self._store.transaction() as db:
            try:
                row, now = self._owned(db, lease)
            except LeaseLost:
                return False
            row.attempts -= 1
            row.state, row.available_at = "queued", now
            row.worker = row.token = None
            return True

    def fail(self, lease: JobLease, reason: str) -> bool:
        with self._store.transaction() as db:
            try:
                row, now = self._owned(db, lease)
            except LeaseLost:
                return False
            # Provider exceptions may contain raw customer text or credentials.
            row.error = reason if reason in ("timeout", "cancelled", "unauthorized") else "failed"
            row.worker = row.token = None
            if row.attempts == _MAX_ATTEMPTS:
                row.state = "dead"
            else:
                row.state = "queued"
                row.available_at = now + 5 * 2 ** (row.attempts - 1)
            return True

    def record_receipt(
        self, db: Session, lease: JobLease, item_key: str, *, org_id: str | None = None
    ) -> bool:
        """Apply the effect in this transaction only if its org's receipt is new."""
        self.guard(db, lease)
        if org_id is None:
            org_id = lease.org_id
        if org_id is None or (lease.org_id is not None and lease.org_id != org_id):
            raise ValueError("Receipt owner must be the affected org and match any tenant lease")
        stmt = _insert(db, JobReceiptRow).values(job_id=lease.id, org_id=org_id, item_key=item_key)
        return _applied(db, stmt.on_conflict_do_nothing())

    def schedule_due(
        self,
        org_id: str | None,
        kind: str,
        interval_seconds: int,
        payload: dict[str, Any],
        *,
        now: float | None = None,
        coalesce_outstanding: bool = False,
        db: Session | None = None,
    ) -> str | None:
        """Coalesce missed ticks into one job and advance the cursor in the same transaction."""
        if interval_seconds <= 0:
            raise ValueError("Schedule interval must be positive")
        with nullcontext(db) if db is not None else self._store.transaction() as session:
            _require_active(session)
            now = self._now(session) if now is None else now
            due = now + interval_seconds
            stmt = (
                _insert(session, ScheduleCursorRow)
                .values(
                    scope=_scope(org_id),
                    kind=kind,
                    org_id=org_id,
                    next_due=due,
                )
                .on_conflict_do_update(
                    index_elements=["scope", "kind"],
                    set_={"next_due": due},
                    where=col(ScheduleCursorRow.next_due) <= now,
                )
            )
            with session.begin_nested():
                _lock_job_org(session, org_id)
                if not _applied(session, stmt):
                    return None
                # The winning upsert holds the cursor lock through the pending check and enqueue.
                if coalesce_outstanding:
                    outstanding = session.exec(select(JobRow.id).where(
                        JobRow.scope == _scope(org_id), JobRow.kind == kind,
                        col(JobRow.key).startswith("schedule:"), col(JobRow.state).in_(_ACTIVE),
                    ).limit(1)).first()
                    if outstanding is not None:
                        return None
                return self.enqueue(org_id, kind, f"schedule:{now}", payload, db=session)

    @contextmanager
    def worker_slot(self) -> Iterator[None]:
        engine = self._store.engine
        if engine.dialect.name != "sqlite":
            yield
            return
        import fcntl

        # SQLite resolves URI options and symlinks; lock the actual main file.
        with engine.connect() as conn:
            filename = next(
                row.file
                for row in conn.exec_driver_sql("PRAGMA database_list")
                if row.name == "main"
            )
        if not filename:
            raise ValueError("A durable SQLite worker needs a file database")
        lock_path = Path(str(Path(filename).resolve()) + ".worker.lock")
        # Keep the inode across launches. Unlinking it would allow two independent locks.
        with lock_path.open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another worker holds the SQLite worker slot") from exc
            yield


def open_queue(engine: Engine, *, clock: Callable[[Session], float] = _db_clock) -> JobQueue:
    return JobQueue(engine, clock)
