"""Rooms and threads inside a project.

A room is a project team. Live room membership decides every room read, thread read
and thread post; a founder manages who is in a room but has no reading bypass. A
private thread is visible to its owner only, and only while they are still in the
room. The wiki stays project-wide and does not depend on any room grant.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import Connection, text
from sqlmodel import Session

from .directory import foundation_phase
from .migrations.runner import target_schema
from .permissions import Principal, record_audit, require_project
from .tables import InviteRow, ProjectMembershipRow, ProjectTeamRow, RoomMembershipRow, ThreadRow

VISIBILITIES = ("private", "shared")
MAX_TITLE = 200
_HIDDEN = "Room or thread unavailable"


def backfill_rooms(conn: Connection) -> int:
    """Grant rooms only from a persisted capture link. An email or team label alone grants none.

    Idempotent, so activation can repeat it after the migration.
    """
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    result = conn.exec_driver_sql(f"""
        INSERT INTO {schema}.room_memberships (org_id, room_id, user_id, created_at)
        SELECT m.org_id, a.team_id, m.user_id, m.created_at
        FROM {schema}.project_memberships m
        JOIN {schema}.project_actor a ON a.org_id=m.org_id AND a.id=m.capture_actor_id
        JOIN {schema}.project_team t ON t.org_id=a.org_id AND t.id=a.team_id
        WHERE NOT EXISTS (
            SELECT 1 FROM {schema}.room_memberships r
            WHERE r.org_id=m.org_id AND r.room_id=a.team_id AND r.user_id=m.user_id
        )
    """)
    return int(result.rowcount or 0)


def reconcile_rooms(db: Session) -> None:
    """Called under the activation lock, after identities are reconciled."""
    if foundation_phase(db) == "legacy":
        backfill_rooms(db.connection())


def _hidden() -> HTTPException:
    return HTTPException(404, _HIDDEN)


def _require_active(db: Session) -> None:
    if foundation_phase(db) != "active":
        raise ValueError("Rooms are unavailable before activation")


def _in_room(db: Session, org_id: str, room_id: str, user_id: str | None) -> bool:
    """Hold the grant through commit, so a concurrent removal waits for this use."""
    if user_id is None:
        return False
    row = db.get(RoomMembershipRow, (org_id, room_id, user_id),
                 with_for_update={"read": True}, populate_existing=True)
    return row is not None


def _grant(db: Session, org_id: str, room_id: str, user_id: str) -> bool:
    result = db.execute(text(
        "INSERT INTO room_memberships (org_id,room_id,user_id,created_at) "
        "VALUES (:org,:room,:uid,:now) ON CONFLICT (org_id,room_id,user_id) DO NOTHING"
    ), {"org": org_id, "room": room_id, "uid": user_id, "now": datetime.now(UTC).isoformat()})
    return bool(getattr(result, "rowcount", 0))


def _member(db: Session, org_id: str, user_id: str) -> ProjectMembershipRow | None:
    return db.get(ProjectMembershipRow, (org_id, user_id),
                  with_for_update={"read": True}, populate_existing=True)


def _room(db: Session, org_id: str, room_id: str) -> ProjectTeamRow | None:
    return db.get(ProjectTeamRow, (org_id, room_id), with_for_update={"read": True})


def set_room_member(
    db: Session, p: Principal, org_id: str, room_id: str, user_id: str, present: bool,
) -> bool:
    """A founder adds or removes a member of the same project. Returns whether it changed."""
    require_project(db, p, org_id, action="room.manage")
    if _room(db, org_id, room_id) is None:
        raise _hidden()
    if present:
        if _member(db, org_id, user_id) is None:
            raise HTTPException(404, "Not a member of this project")
        changed = _grant(db, org_id, room_id, user_id)
    else:
        result = db.execute(text(
            "DELETE FROM room_memberships WHERE org_id=:org AND room_id=:room AND user_id=:uid"
        ), {"org": org_id, "room": room_id, "uid": user_id})
        changed = bool(getattr(result, "rowcount", 0))
    record_audit(db, p, org_id=org_id, action="room.manage",
                 resource=f"room:{room_id}:{user_id}", outcome="allow")
    return changed


def require_room(db: Session, p: Principal, org_id: str, room_id: str) -> None:
    require_project(db, p, org_id, action="room.read")
    if not _in_room(db, org_id, room_id, p.user_id):
        raise _hidden()


def create_thread(
    db: Session, p: Principal, org_id: str, room_id: str, *, title: str,
    visibility: str = "private",
) -> str:
    clean = title.strip()
    if not clean or len(clean) > MAX_TITLE:
        raise ValueError(f"A thread title needs 1 to {MAX_TITLE} characters")
    if visibility not in VISIBILITIES:
        raise ValueError("A thread is private or shared")
    require_project(db, p, org_id, action="thread.write")
    if p.user_id is None or not _in_room(db, org_id, room_id, p.user_id):
        raise _hidden()
    thread_id = uuid4().hex
    db.add(ThreadRow(org_id=org_id, room_id=room_id, id=thread_id, owner_user_id=p.user_id,
                     visibility=visibility, title=clean,
                     created_at=datetime.now(UTC).isoformat()))
    db.flush()
    return thread_id


def _visible_thread(
    db: Session, org_id: str, room_id: str, thread_id: str, user_id: str | None, *,
    exclusive: bool = False,
) -> ThreadRow | None:
    if not _in_room(db, org_id, room_id, user_id):
        return None
    # An appender takes the exclusive lock directly; upgrading a shared one deadlocks.
    thread = db.get(ThreadRow, (org_id, room_id, thread_id),
                    with_for_update={"read": not exclusive}, populate_existing=True)
    if thread is None or (thread.visibility != "shared" and thread.owner_user_id != user_id):
        return None
    return thread


def require_thread(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str,
) -> ThreadRow:
    """The current reader's check. Shared needs live room membership; private also ownership."""
    require_project(db, p, org_id, action="room.read")
    thread = _visible_thread(db, org_id, room_id, thread_id, p.user_id)
    if thread is None:
        raise _hidden()
    return thread


def can_deliver_to_thread(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str,
) -> bool:
    """The publisher's check, at delivery time. A result must pass this and ``require_thread``."""
    try:
        require_project(db, p, org_id, action="thread.write")
    except HTTPException:
        return False
    return _visible_thread(db, org_id, room_id, thread_id, p.user_id) is not None


def lock_thread_for_append(
    db: Session, p: Principal, org_id: str, room_id: str, thread_id: str,
) -> ThreadRow:
    """Serialize appends on the thread after checking the poster can still write there."""
    require_project(db, p, org_id, action="thread.write")
    thread = _visible_thread(db, org_id, room_id, thread_id, p.user_id, exclusive=True)
    if thread is None:
        raise _hidden()
    return thread


def grant_creator_room(db: Session, org_id: str, room_id: str, user_id: str) -> None:
    """Named project creation: the first founder joins the room created with the project."""
    _require_active(db)
    member = _member(db, org_id, user_id)
    room = _room(db, org_id, room_id)
    if member is None or member.role != "founder" or room is None or not room.onboarding_default:
        raise ValueError("Only the provisioned room goes to the project's founder")
    others = db.execute(text(
        "SELECT count(*) FROM project_memberships WHERE org_id=:org AND user_id<>:uid"
    ), {"org": org_id, "uid": user_id}).scalar_one()
    if others:
        raise ValueError("A creation grant belongs to a project's first member")
    _grant(db, org_id, room_id, user_id)


def grant_invite_room(db: Session, invite: InviteRow, user_id: str) -> bool:
    """A verified invite grants exactly its own room, registering a legacy team if needed."""
    _require_active(db)
    if _member(db, invite.org_id, user_id) is None:
        raise ValueError("Join the project before its room")
    db.execute(text(
        "INSERT INTO project_team (org_id,id,name) VALUES (:org,:room,:room) "
        "ON CONFLICT (org_id,id) DO NOTHING"
    ), {"org": invite.org_id, "room": invite.team_id})
    return _grant(db, invite.org_id, invite.team_id, user_id)


def in_room(db: Session, org_id: str, room_id: str, user_id: str) -> bool:
    return _in_room(db, org_id, room_id, user_id)


def grant_operator_room(db: Session, org_id: str, room_id: str, user_id: str) -> bool:
    """The local operator seats a provisioned member in an existing room."""
    _require_active(db)
    if _room(db, org_id, room_id) is None:
        raise ValueError("Unknown room")
    if _member(db, org_id, user_id) is None:
        raise ValueError("Not a member of this project")
    return _grant(db, org_id, room_id, user_id)
