"""Stable provider bindings and project-specific human roles.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Connection, text
from sqlmodel import Session, col, select

from .directory import foundation_phase
from .migrations.runner import SchemaMismatch, target_schema
from .tables import LinkedIdentityRow, OrgRow, UserRow

GOOGLE_ISSUER = "https://accounts.google.com"
ROLES = ("engineer", "founder")


@dataclass(frozen=True)
class IdentityKey:
    provider: str
    issuer: str
    subject: str

    def __post_init__(self) -> None:
        if (
            self.provider not in ("google", "slack", "microsoft")
            or not self.issuer.strip()
            or not self.subject.strip()
        ):
            raise ValueError("Invalid provider identity")


def google_key(legacy_id: str) -> IdentityKey:
    prefix, _, subject = legacy_id.partition(":")
    if prefix != "google":
        raise ValueError("Expected a Google subject")
    return IdentityKey("google", GOOGLE_ISSUER, subject)


def find_user(db: Session, key: IdentityKey, *, for_update: bool = False) -> str | None:
    foundation_phase(db, read_only=not for_update)
    stmt = select(LinkedIdentityRow.user_id).where(
        LinkedIdentityRow.provider == key.provider,
        LinkedIdentityRow.issuer == key.issuer,
        LinkedIdentityRow.subject == key.subject,
    )
    if for_update:
        # A final-project purge may already be deleting this user. Wait for its outcome
        # before deciding whether registration reuses the UID or creates a new account.
        stmt = stmt.join(UserRow, col(UserRow.id) == col(LinkedIdentityRow.user_id))
        stmt = stmt.with_for_update(of=UserRow)
    return db.exec(stmt).one_or_none()


def _require_active(db: Session) -> None:
    if foundation_phase(db) != "active":
        raise ValueError("Human account writes require active foundation")


def lock_identity(db: Session, key: IdentityKey) -> None:
    """Serialize binding changes and first sign-ins, including when the key is absent."""
    if db.connection().dialect.name == "postgresql":
        subject = key.subject if key.provider == "google" else json.dumps(asdict(key))
        db.execute(text("SELECT pg_catalog.pg_advisory_xact_lock(5133, hashtext(:key))"),
                   {"key": subject})


def attach_identity(db: Session, user_id: str, key: IdentityKey) -> None:
    _require_active(db)
    lock_identity(db, key)
    db.execute(
        text(
            "INSERT INTO linked_identities (provider,issuer,subject,user_id) "
            "VALUES (:provider,:issuer,:subject,:user_id) "
            "ON CONFLICT (provider,issuer,subject) DO NOTHING"
        ),
        asdict(key) | {"user_id": user_id},
    )
    if find_user(db, key) != user_id:
        raise ValueError("Provider identity already belongs to another user")


def _membership(db: Session, org_id: str, user_id: str, role: str, *, update_role: bool) -> None:
    if role not in ROLES:
        raise ValueError("Unsupported project role")
    conflict = "UPDATE SET role=excluded.role" if update_role else "NOTHING"
    db.execute(
        text(
            "INSERT INTO project_memberships (org_id,user_id,role,created_at) "
            "VALUES (:org,:uid,:role,:now) ON CONFLICT (org_id,user_id) DO " + conflict
        ),
        {"org": org_id, "uid": user_id, "role": role, "now": datetime.now(UTC).isoformat()},
    )


def set_membership(db: Session, org_id: str, user_id: str, role: str) -> None:
    _require_active(db)
    _membership(db, org_id, user_id, role, update_role=True)


def provision_named_seat(db: Session, org_id: str, uid: str, role: str) -> UserRow:
    """Only the local operator may assign a UID and role without provider proof."""
    _require_active(db)
    if not uid.strip() or uid != uid.strip() or role not in ROLES:
        raise ValueError("Provide a user ID and a founder or engineer role")
    if uid.startswith("google:"):
        raise ValueError("The google: prefix is reserved for Google subjects")
    if db.get(OrgRow, org_id, with_for_update=True) is None:
        raise ValueError("Unknown project")
    db.execute(text("INSERT INTO users (id,email,created_at,incarnation) "
                    "VALUES (:uid,'',:now,:key) "
                    "ON CONFLICT (id) DO NOTHING"),
               {"uid": uid, "now": datetime.now(UTC).isoformat(), "key": uuid4().hex})
    user = db.get_one(UserRow, uid, with_for_update=True)
    set_membership(db, org_id, uid, role)
    return user


def register_google(
    db: Session, identity_id: str, org_id: str, role: str, email: str, display_name: str | None
) -> None:
    """Create a binding only for a verified subject. Existing memberships retain their role."""
    key = google_key(identity_id)
    lock_identity(db, key)
    uid = find_user(db, key, for_update=True)
    if uid is None:
        uid = str(uuid4())
        db.execute(
            text(
                "INSERT INTO users (id,email,display_name,created_at) "
                "VALUES (:uid,:email,:name,:now)"
            ),
            {
                "uid": uid,
                "email": email,
                "name": display_name,
                "now": datetime.now(UTC).isoformat(),
            },
        )
        attach_identity(db, uid, key)
    else:
        db.execute(
            text("UPDATE users SET email=:email, display_name=:name WHERE id=:uid"),
            {"uid": uid, "email": email, "name": display_name},
        )
    _membership(db, org_id, uid, role, update_role=False)


class InvalidLegacyIdentities(SchemaMismatch):
    """Counts are safe for operator output, unlike records or driver exceptions."""


def backfill_identities(conn: Connection, *, strict: bool) -> None:
    """Build both the migration shadow and the final snapshot from legacy identities only.

    Under the cutover lock legacy rows are authoritative. Retain the UID of each surviving
    subject, including one whose membership disappeared in an old writer's cascading delete.
    """
    schema = conn.dialect.identifier_preparer.quote_schema(target_schema(conn))
    bindings = dict(
        conn.exec_driver_sql(
            f"SELECT subject,user_id FROM {schema}.linked_identities "
            "WHERE provider='google' AND issuer='https://accounts.google.com'"
        )
        .tuples()
        .all()
    )
    users = []
    links = []
    members = []
    unmappable = missing_org = unsupported_role = 0
    for row in conn.exec_driver_sql(
        f"SELECT i.*, o.id AS parent FROM {schema}.identity i "
        f"LEFT JOIN {schema}.org o ON o.id=i.org_id"
    ).mappings():
        subject = row["id"].removeprefix("google:")
        valid = row["id"].startswith("google:") and bool(subject.strip())
        unmappable += int(not valid)
        missing_org += int(row["parent"] is None)
        unsupported_role += int(row["role"] not in ROLES)
        if not valid or row["parent"] is None or row["role"] not in ROLES:
            continue
        uid = bindings.get(subject) or str(uuid4())
        users.append(
            dict(uid=uid, email=row["email"], name=row["display_name"], created=row["created_at"])
        )
        links.append(dict(uid=uid, subject=subject, issuer=GOOGLE_ISSUER))
        members.append(
            dict(uid=uid, org=row["org_id"], role=row["role"], created=row["created_at"])
        )
    if strict and (unmappable or missing_org or unsupported_role):
        raise InvalidLegacyIdentities(
            f"unmappable={unmappable}, missing_org={missing_org}, "
            f"unsupported_role={unsupported_role}"
        )

    # The user FK cascades to both child tables. No foundation-only writes are allowed yet.
    conn.exec_driver_sql(f"DELETE FROM {schema}.users")
    if users:
        conn.execute(
            text(
                f"INSERT INTO {schema}.users (id,email,display_name,created_at) "
                "VALUES (:uid,:email,:name,:created)"
            ),
            users,
        )
        conn.execute(
            text(
                f"INSERT INTO {schema}.linked_identities (provider,issuer,subject,user_id)"
                " VALUES ('google',:issuer,:subject,:uid)"
            ),
            links,
        )
        conn.execute(
            text(
                f"INSERT INTO {schema}.project_memberships (org_id,user_id,role,created_at)"
                " VALUES (:org,:uid,:role,:created)"
            ),
            members,
        )
    for table in ("users", "linked_identities", "project_memberships"):
        if conn.exec_driver_sql(f"SELECT count(*) FROM {schema}.{table}").scalar_one() != len(
            users
        ):
            raise SchemaMismatch("Human identity backfill count mismatch")


def reconcile_identities(db: Session) -> None:
    if foundation_phase(db) == "legacy":
        backfill_identities(db.connection(), strict=True)
