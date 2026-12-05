"""Project authorization and its transaction-scoped audit.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from sqlmodel import Session

from .auth import AuthError, authenticate_credential, credential_org, user_session_claims
from .config import ServerConfig
from .directory import foundation_phase
from .store import ServerStore
from .tables import OrgRow, ProjectAuditRow, ProjectIdRow, ProjectMembershipRow, UserRow

_MEMBER = frozenset({"wiki.read", "wiki.teach", "room.read", "thread.write"})
_FOUNDER = _MEMBER | {"oversight.read", "members.manage", "mine.start", "room.manage"}
_NESTED = {"room.read", "room.manage", "thread.write"}


@dataclass(frozen=True)
class Principal:
    kind: Literal["operator", "agent", "legacy", "named"]
    org_id: str | None
    user_id: str | None
    role: str | None
    source: str
    grant_ref: str
    # Verified evidence retained for checking the grant in a later transaction.
    _expires_at: int = field(default=0, repr=False)
    _revocation_key: str = field(default="", repr=False)
    _incarnation: str | None = field(default=None, repr=False)


class RevokedCredential(HTTPException):
    """Carry the signed identity across rollback for the denial audit."""

    def __init__(self, principal: Principal):
        super().__init__(401, "Credential revoked")
        self.principal = principal


def resolve_principal(
    store: ServerStore, config: ServerConfig, *, credential: str, ingress: str,
    db: Session | None = None,
) -> Principal:
    """Authenticate one raw credential and tag it with the ingress chosen by the handler."""
    try:
        claims = authenticate_credential(config.jwt_secret, config.admin_token, credential)
        named = user_session_claims(claims) if claims and claims["scope"] == "user" else None
    except AuthError as exc:
        raise HTTPException(401, "Invalid or ambiguous credential") from exc
    fingerprint = store.token_fingerprint(credential)
    if claims is None:
        return Principal("operator", None, None, None, ingress, fingerprint)
    org = claims["org"]
    scope = claims["scope"]
    key = store.revocation_key(credential)
    if named is not None:
        principal = Principal("named", org, named.user_id, None, ingress, fingerprint,
                              named.expires_at, key, named.incarnation)
    else:
        principal = Principal("agent" if scope == "agent" else "legacy", org, None, scope,
                              ingress, fingerprint, claims["exp"], key, claims.get("generation"))
    with nullcontext(db) if db is not None else store.transaction() as session:
        phase = foundation_phase(session)
        if store.is_grant_revoked(session, key, fingerprint):
            raise RevokedCredential(principal)
        try:
            if named is not None:
                if phase != "active":
                    raise HTTPException(401, "Named sign-in unavailable")
                member = named.current_membership(session, lock_account=False)
                # The account is authenticated even after removal. Retain the UID for
                # a denial audit, and let the locked membership decide each action.
                return replace(principal, role=member.role if member is not None else None)
            credential_org(org, claims.get("generation"), store, session)
            return principal
        except AuthError:
            raise HTTPException(401, "Credential is no longer valid") from None


def require_project(db: Session, p: Principal, org_id: str, *, action: str) -> None:
    """Check the project layer. Room/thread callers must also authorize the specific audience.

    Call inside the transaction that reads or changes the resource. The grant, project and
    named membership stay locked through commit, including publication and its audit.
    """
    active = foundation_phase(db) == "active"
    if p.kind != "operator":
        ServerStore.lock_grant(db, p._revocation_key, shared=True)
        if (time.time() >= p._expires_at
                or ServerStore.is_grant_revoked(db, p._revocation_key, p.grant_ref)):
            raise HTTPException(401, "Credential expired or revoked")
    if p.kind == "operator" or org_id != p.org_id or p.kind == "agent":
        raise HTTPException(404 if action in _NESTED else 403, "Project action unavailable")
    # Directory/purge writers lock the org first. Serialize two concurrent promotions
    # before either takes a shared lock on the member the other intends to update.
    if db.get(OrgRow, org_id, with_for_update={"read": action != "members.manage"}) is None:
        raise HTTPException(404, "Project unavailable")
    if p.kind == "named":
        if not active:
            raise HTTPException(403, "Named membership unavailable")
        user = db.get(UserRow, p.user_id, with_for_update={"read": True}, populate_existing=True)
        if user is None or user.incarnation != p._incarnation:
            raise HTTPException(401, "Account session expired")
        member = db.get(ProjectMembershipRow, (org_id, p.user_id),
                        with_for_update={"read": True}, populate_existing=True)
        if member is not None:
            if action in (_FOUNDER if member.role == "founder" else _MEMBER):
                return
            raise HTTPException(403, "Project role cannot perform this action")
    elif p.kind == "legacy":
        project = db.get(ProjectIdRow, org_id, populate_existing=True)
        if project is None or project.live_id is None or project.generation != p._incarnation:
            raise HTTPException(401, "Project credential expired")
        if action == "wiki.read" or (p.role == "founder" and action == "oversight.read"):
            return
        if not active and (action == "wiki.teach" or
                           (p.role == "founder" and action in {"mine.start", "members.manage"})):
            return
    raise HTTPException(404 if action in _NESTED else 403, "Project action unavailable")


def record_audit(db: Session, p: Principal, *, org_id: str, action: str, resource: str,
                 outcome: Literal["allow", "deny"]) -> None:
    """Flush only. The caller owns commit, including a fresh transaction for a denial."""
    if foundation_phase(db) != "active":
        raise HTTPException(403, "Project audit unavailable before activation")
    if action not in _FOUNDER or outcome not in ("allow", "deny"):
        raise ValueError("Unknown audit action or outcome")
    db.add(ProjectAuditRow(id=uuid4().hex, created_at=datetime.now(UTC).isoformat(),
                           org_id=org_id, user_id=p.user_id, kind=p.kind, ingress=p.source,
                           action=action, resource=hashlib.sha256(resource.encode()).hexdigest(),
                           outcome=outcome, grant_ref=p.grant_ref))
    db.flush()
