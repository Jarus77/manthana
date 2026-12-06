"""Derived copies of compaction evidence, and what a hard purge does to them.

A purge removes a session; anything built from it goes in the same transaction.
Thread events keep their place (``seq``) but lose their body. Pending skill
proposals that drew on the session are withdrawn, and finished mining results
forget them. Publishers recheck evidence under a row lock, so a draft built from a
session purged mid-run is never published.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sqlalchemy import bindparam, inspect, text
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import Session, col, select

from .migrations.runner import target_schema
from .tables import ActionQueueRow, JobRow

DONE_DETAIL = "{n} skill proposal(s) queued for approval"


def _pk(org_id: str, compaction_id: str) -> str:
    return f"{org_id}::{compaction_id}"


def live_evidence(db: Session, org_id: str, ids: Iterable[str]) -> set[str]:
    """The IDs still released in this project, share-locked until commit.

    A concurrent purge either finishes first (and the ID is missing here) or waits
    for this transaction, then sweeps whatever it published.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return set()
    keys = {_pk(org_id, cid): cid for cid in wanted}
    lock = " FOR SHARE" if db.connection().dialect.name == "postgresql" else ""
    rows = db.execute(text(
        "SELECT id FROM released_compaction WHERE org_id=:org AND id IN :keys ORDER BY id" + lock
    ).bindparams(bindparam("keys", expanding=True)), {"org": org_id, "keys": list(keys)}).scalars()
    return {keys[k] for k in rows}


def _installed(db: Session, table: str) -> bool:
    conn = db.connection()
    return inspect(conn).has_table(table, schema=target_schema(conn))


def tombstone_events(db: Session, org_id: str, purged: set[str]) -> int:
    """Clear derived event bodies in place, keeping their sequence and identity."""
    if not purged or not _installed(db, "event_sources"):
        return 0
    params = {"org": org_id, "ids": sorted(purged)}
    hit = (
        "SELECT room_id, thread_id, event_id FROM event_sources "
        "WHERE org_id=:org AND compaction_id IN :ids"
    )
    result = db.execute(text(
        "UPDATE thread_events SET text=NULL, purged=TRUE WHERE org_id=:org AND "
        f"(room_id, thread_id, id) IN ({hit})"
    ).bindparams(bindparam("ids", expanding=True)), params)
    # Every source of a tombstoned event goes: its remaining citations no longer
    # describe a body anyone can read.
    db.execute(text(
        "DELETE FROM event_sources WHERE org_id=:org AND "
        "(room_id, thread_id, event_id) IN (SELECT room_id, thread_id, id FROM thread_events "
        "WHERE org_id=:org AND purged)"
    ), {"org": org_id})
    return int(getattr(result, "rowcount", 0) or 0)


def _cites(payload: dict[str, Any], purged: set[str]) -> bool:
    return bool(purged.intersection(payload.get("evidence") or []))


def withdraw_proposals(db: Session, org_id: str, purged: set[str]) -> None:
    """Withdraw pending drafts built on purged sessions; later states forget the IDs."""
    stmt = select(ActionQueueRow).where(col(ActionQueueRow.org_id) == org_id)
    for row in db.exec(stmt):
        if not _cites(row.data, purged):
            continue
        if row.status == "pending":
            db.delete(row)
            continue
        row.data = {**row.data, "evidence": [e for e in row.data["evidence"] if e not in purged]}
        db.add(row)


def forget_mine_results(db: Session, org_id: str, purged: set[str]) -> None:
    stmt = select(JobRow).where(col(JobRow.org_id) == org_id, col(JobRow.kind) == "mine")
    for job in db.exec(stmt):
        result = job.result or {}
        proposals = result.get("proposals") or []
        kept = [p for p in proposals if not _cites(p, purged)]
        if len(kept) == len(proposals):
            continue
        update: dict[str, Any] = {**result, "proposals": kept, "queued": len(kept)}
        if result.get("state") == "done":
            update["detail"] = DONE_DETAIL.format(n=len(kept))
        job.result = update
        flag_modified(job, "result")
        db.add(job)


def sweep_purged(db: Session, org_id: str, ids: Iterable[str]) -> None:
    """Run inside the purge transaction, after the compaction rows are deleted."""
    purged = set(ids)
    if not purged:
        return
    tombstone_events(db, org_id, purged)
    withdraw_proposals(db, org_id, purged)
    forget_mine_results(db, org_id, purged)
