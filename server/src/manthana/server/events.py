"""Ordered, replayable thread events.

Each append is authorized against live room membership, numbered under the thread
lock (so sequence order is commit order and a reader's cursor never skips an
event), deduplicated per poster and request, and audited, all in one transaction.
Provenance is derived from the verified grant; a caller cannot supply it.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlmodel import Session, col, select

from .collaboration import lock_thread_for_append, require_thread
from .evidence import live_evidence
from .permissions import Principal, record_audit
from .tables import EventSourceRow, ProjectMembershipRow, RoomMembershipRow, ThreadEventRow

MAX_TEXT = 20_000
MAX_REQUEST_ID = 128
MAX_PAGE = 100
PURGED_NOTICE = "Source no longer available."


class EventConflict(ValueError):
    """The same poster reused a request ID for different text."""


@dataclass(frozen=True)
class EventView:
    id: str
    seq: int
    actor: str
    source: str
    grant_used: str
    text: str
    created_at: str


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def _validate(request_id: str, body: str) -> None:
    if not request_id or len(request_id) > MAX_REQUEST_ID:
        raise ValueError(f"A request ID needs 1 to {MAX_REQUEST_ID} characters")
    if not body.strip() or len(body) > MAX_TEXT:
        raise ValueError(f"A message needs 1 to {MAX_TEXT} characters")


def _view(row: ThreadEventRow) -> EventView:
    body = PURGED_NOTICE if row.purged or row.text is None else row.text
    return EventView(row.id, row.seq, row.actor_user_id, row.source, row.grant_used, body,
                     row.created_at)


def _grant_used(db: Session, org_id: str, room_id: str, user_id: str) -> str:
    """Opaque, and different for every incarnation of the membership and room grant."""
    member = db.get_one(ProjectMembershipRow, (org_id, user_id))
    seat = db.get_one(RoomMembershipRow, (org_id, room_id, user_id))
    return "membership:" + _digest(org_id, room_id, user_id, member.created_at,
                                   seat.created_at)[:24]


def _append(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str, *,
    request_id: str, body: str, kind: str,
) -> tuple[ThreadEventRow, bool]:
    _validate(request_id, body)
    thread = lock_thread_for_append(db, p, org_id, room_id, thread_id)
    assert p.user_id is not None  # only named members pass thread.write
    existing = db.exec(select(ThreadEventRow).where(
        col(ThreadEventRow.org_id) == org_id, col(ThreadEventRow.room_id) == room_id,
        col(ThreadEventRow.thread_id) == thread_id,
        col(ThreadEventRow.actor_user_id) == p.user_id,
        col(ThreadEventRow.request_id) == request_id,
    )).first()
    text_hash = _digest(body)
    if existing is not None:
        if existing.text_hash != text_hash:
            raise EventConflict("This request ID was already used for a different message")
        return existing, False
    row = ThreadEventRow(
        org_id=org_id, room_id=room_id, thread_id=thread_id, id=uuid4().hex,
        seq=thread.next_seq, actor_user_id=p.user_id,
        source=f"{kind}:" + _digest(p.grant_ref)[:16],
        grant_used=_grant_used(db, org_id, room_id, p.user_id),
        request_id=request_id, text_hash=text_hash, text=body,
        created_at=datetime.now(UTC).isoformat(),
    )
    thread.next_seq += 1
    db.add(thread)
    db.add(row)
    db.flush()
    record_audit(db, p, org_id=org_id, action="thread.write",
                 resource=f"thread:{room_id}:{thread_id}", outcome="allow")
    return row, True


def append_event(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str, *,
    request_id: str, text: str,
) -> EventView:
    """A native message, attributed to the verified poster and their ingress."""
    row, _ = _append(db, p, org_id, room_id, thread_id, request_id=request_id, body=text,
                     kind=p.source)
    return _view(row)


def append_derived_event(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str, *,
    request_id: str, text: str, evidence: list[str],
) -> EventView:
    """A copy built from compactions, posted for ``p``. Purging any source clears it."""
    if not evidence:
        raise ValueError("A derived message cites at least one source")
    row, created = _append(db, p, org_id, room_id, thread_id, request_id=request_id,
                           body=text, kind="derived")
    if created:
        if live_evidence(db, org_id, evidence) != set(evidence):
            raise ValueError("A source is no longer available")
        for compaction_id in sorted(set(evidence)):
            db.add(EventSourceRow(org_id=org_id, room_id=room_id, thread_id=thread_id,
                                  event_id=row.id, compaction_id=compaction_id))
        db.flush()
    return _view(row)


def read_events(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str, *,
    after: int = 0, limit: int = 50,
) -> list[EventView]:
    """Events with ``seq > after``, oldest first."""
    if after < 0 or not 1 <= limit <= MAX_PAGE:
        raise ValueError(f"Read after a sequence of 0 or more, 1 to {MAX_PAGE} at a time")
    require_thread(db, p, org_id, room_id, thread_id)
    rows = db.exec(select(ThreadEventRow).where(
        col(ThreadEventRow.org_id) == org_id, col(ThreadEventRow.room_id) == room_id,
        col(ThreadEventRow.thread_id) == thread_id, col(ThreadEventRow.seq) > after,
    ).order_by(col(ThreadEventRow.seq)).limit(limit).execution_options(populate_existing=True))
    return [_view(r) for r in rows]
