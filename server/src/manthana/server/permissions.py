"""Project authorization and its transaction-scoped audit.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from sqlmodel import Session

from .auth import (
    AuthError,
    ExpiredProjectCredential,
    authenticate_credential,
    matches_project_generation,
    user_session_claims,
)
from .config import ServerConfig
from .directory import foundation_phase
from .store import OrgNotFoundError, ServerStore
from .tables import OrgRow, ProjectAuditRow, ProjectMembershipRow, UserRow

_MEMBER = frozenset({"wiki.read", "wiki.teach", "room.read", "thread.write"})
_FOUNDER = _MEMBER | {"oversight.read", "members.manage", "mine.start", "room.manage"}
_AUDIT_ACTIONS = _FOUNDER | {"operator.maintain", "operator.purge"}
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
    _generation: str | None = field(default=None, repr=False)


class DeniedCredential(HTTPException):
    """Carry the signed identity across rollback for the denial audit."""

    def __init__(self, principal: Principal, reason: str):
        super().__init__(401, reason)
        self.principal = principal


def resolve_principal(
    store: ServerStore, config: ServerConfig, *, credential: str, ingress: str,
    db: Session | None = None,
) -> Principal:
    """Authenticate one raw credential and tag it with the ingress chosen by the handler."""
    try:
        claims = authenticate_credential(config.jwt_secret, config.admin_token, credential)
    except ExpiredProjectCredential as exc:
        claims = exc.claims
        expired = True
    except AuthError as exc:
        raise HTTPException(401, "Invalid or ambiguous credential") from exc
    else:
        expired = False
    fingerprint = store.token_fingerprint(credential)
    if claims is None:
        return Principal("operator", None, None, None, ingress, fingerprint)
    org = claims["org"]
    scope = claims["scope"]
    key = store.revocation_key(credential)
    generation = claims.get("generation")
    with nullcontext(db) if db is not None else store.transaction() as session:
        phase = foundation_phase(session)
        try:
            if scope == "user":
                named = user_session_claims(claims)
                if phase != "active":
                    raise HTTPException(401, "Named sign-in unavailable")
                member = named.current_membership(session, lock_account=False)
                # The account is authenticated even after removal. Retain the UID for
                # a denial audit, and let the locked membership decide each action.
                principal = Principal("named", org, named.user_id, member.role if member else None,
                                      ingress, fingerprint, named.expires_at, key,
                                      named.incarnation, generation)
            else:
                if not matches_project_generation(session, org, generation):
                    raise AuthError("Project credential expired")
                principal = Principal("agent" if scope == "agent" else "legacy", org, None, scope,
                                      ingress, fingerprint, claims["exp"], key,
                                      _generation=generation)
        except AuthError:
            raise HTTPException(401, "Credential is no longer valid") from None
        if expired:
            raise DeniedCredential(principal, "Credential expired")
        if store.is_grant_revoked(session, key, fingerprint):
            raise DeniedCredential(principal, "Credential revoked")
        return principal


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
    if not matches_project_generation(db, org_id, p._generation):
        raise HTTPException(401, "Project credential expired")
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
        if action == "wiki.read" or (p.role == "founder" and action == "oversight.read"):
            return
        if not active and (action == "wiki.teach" or
                           (p.role == "founder" and action in {"mine.start", "members.manage"})):
            return
    raise HTTPException(404 if action in _NESTED else 403, "Project action unavailable")


def can_attribute_denial(db: Session, p: Principal, org_id: str) -> bool:
    """Recheck the signed identities after rollback and hold them through audit insertion."""
    if db.get(OrgRow, org_id, with_for_update={"read": True}) is None:
        return False
    if p.kind == "operator":
        return True
    if org_id != p.org_id or not matches_project_generation(db, org_id, p._generation):
        return False
    if p.kind == "named":
        user = db.get(UserRow, p.user_id, with_for_update={"read": True})
        return user is not None and user.incarnation == p._incarnation
    return True


def record_audit(db: Session, p: Principal, *, org_id: str, action: str, resource: str,
                 outcome: Literal["allow", "deny"]) -> None:
    """Flush only. The caller owns commit, including a fresh transaction for a denial."""
    if foundation_phase(db) != "active":
        raise HTTPException(403, "Project audit unavailable before activation")
    if action not in _AUDIT_ACTIONS or outcome not in ("allow", "deny"):
        raise ValueError("Unknown audit action or outcome")
    db.add(ProjectAuditRow(id=uuid4().hex, created_at=datetime.now(UTC).isoformat(),
                           org_id=org_id, user_id=p.user_id, kind=p.kind, ingress=p.source,
                           action=action, resource=hashlib.sha256(resource.encode()).hexdigest(),
                           outcome=outcome, grant_ref=p.grant_ref))
    db.flush()


@contextmanager
def console_management(
    config: ServerConfig, store: ServerStore, cookie: str, requested_org: str | None, *,
    resource: str, action: str = "members.manage", audit: bool = True,
    promotes_member: bool = False,
) -> Iterator[tuple[Session, str, Principal]]:
    """Hold the grant and project locks through the mutation and its audit."""
    principal = None
    org_id = ""
    try:
        with store.transaction() as db:
            legacy = foundation_phase(db) == "legacy"
            principal = resolve_principal(store, config, credential=cookie,
                                          ingress="console", db=db)
            org_id = principal.org_id or requested_org or ""
            if legacy and promotes_member:
                # Legacy signup and purge acquire the identity lock before the project.
                store.lock_legacy_signup(db)
            # Only the pre-activation console allows its operator to select a project.
            if legacy and principal.kind == "operator" and org_id:
                if db.get(OrgRow, org_id, with_for_update=True) is None:
                    raise HTTPException(404, "Project unavailable")
            else:
                require_project(db, principal, org_id, action=action)
            yield db, org_id, principal
            if audit and not legacy:
                record_audit(db, principal, org_id=org_id, action=action,
                             resource=resource, outcome="allow")
    except HTTPException as exc:
        if isinstance(exc, DeniedCredential):
            principal = exc.principal
            org_id = principal.org_id or ""
        if principal is not None and org_id:
            with store.transaction() as db:
                if foundation_phase(db) == "active" and can_attribute_denial(db, principal, org_id):
                    record_audit(db, principal, org_id=org_id, action=action,
                                 resource=resource, outcome="deny")
        raise


class FounderAccessError(HTTPException):
    """An authorized retrieval must stop if its access transaction fails."""


@dataclass(frozen=True)
class FounderAccess:
    store: ServerStore
    config: ServerConfig = field(repr=False)
    credential: str = field(repr=False)
    ingress: str
    route: str
    admin_header: bool = False

    @contextmanager
    def transaction(
        self, requested_org: str | None, *, action: str = "oversight.read",
        resource: str | None = None, audit: bool = True,
    ) -> Iterator[tuple[Session, Principal]]:
        """Lock current authority with the write or the release of a read result."""
        principal = None
        org = requested_org
        target = resource if resource is not None else self.route
        try:
            with self.store.transaction() as db:
                principal = resolve_principal(self.store, self.config, credential=self.credential,
                                              ingress=self.ingress, db=db)
                if org is None:  # MCP derives its tenant solely from the verified grant.
                    org = principal.org_id
                if self.admin_header != (principal.kind == "operator") or not org:
                    raise HTTPException(401, "Invalid founder credential")
                if principal.kind == "agent" or (
                    principal.kind == "legacy" and principal.role != "founder"
                ):
                    raise HTTPException(401, "Founder credential required")
                if self.admin_header:
                    phase = foundation_phase(db)
                    if action != "oversight.read" and not (
                        phase == "legacy" and action == "members.manage"
                    ):
                        raise HTTPException(403, "Project action unavailable")
                    lock = {"read": action != "members.manage"}
                    if db.get(OrgRow, org, with_for_update=lock) is None:
                        raise HTTPException(404, "Project unavailable")
                else:
                    require_project(db, principal, org, action=action)
                yield db, principal
                if audit and foundation_phase(db) == "active":
                    record_audit(db, principal, org_id=org, action=action,
                                 resource=target, outcome="allow")
        except HTTPException as exc:
            if isinstance(exc, DeniedCredential):
                principal = exc.principal
            if principal is not None:
                # Attribute a foreign-project attempt only to the authenticated project.
                own_org = principal.org_id or org
                with self.store.transaction() as db:
                    if (own_org and foundation_phase(db) == "active"
                            and can_attribute_denial(db, principal, own_org)):
                        record_audit(db, principal, org_id=own_org, action=action,
                                     resource=target, outcome="deny")
            raise FounderAccessError(exc.status_code, exc.detail, headers=exc.headers) from exc

    @contextmanager
    def read_session(self, org_id: str) -> Iterator[Session]:
        """Hold current authority through one database read, releasing it before external I/O."""
        with self.transaction(org_id, audit=False) as (db, _):
            db.expire_on_commit = False  # callers use detached actor and usage rows
            yield db

    def admit(self, org_id: str) -> None:
        """Commit the authorization decision before retrieval or external work can fail."""
        with self.transaction(org_id):
            pass

    def start_retrieval(self, org_id: str) -> ServerStore:
        self.admit(org_id)
        return self.store.with_read_session(partial(self.read_session, org_id))

    def check(self, org_id: str | None, *, resource: str | None = None) -> str:
        with self.transaction(org_id, resource=resource, audit=False) as (_, principal):
            org = org_id if org_id is not None else principal.org_id
            assert org is not None  # transaction verified the project
            return org


@dataclass(frozen=True)
class OperatorAction:
    store: ServerStore
    principal: Principal
    action: str
    route: str

    def allow(self, db: Session, org_id: str, resource: str | None = None) -> None:
        if foundation_phase(db) == "active":
            if db.get(OrgRow, org_id, with_for_update={"read": True, "key_share": True}) is None:
                raise OrgNotFoundError(f"Unknown project {org_id!r}")
            record_audit(db, self.principal, org_id=org_id, action=self.action,
                         resource=resource if resource is not None else self.route, outcome="allow")

    @contextmanager
    def transaction(self, org_id: str, resource: str | None = None) -> Iterator[Session]:
        with self.store.transaction() as db:
            # Lock the project before child rows, in the same order as tenant deletion.
            self.allow(db, org_id, resource)
            yield db

    def admit(self, org_id: str) -> None:
        with self.store.transaction() as db:
            self.allow(db, org_id)

    def start_maintenance(self, org_id: str) -> ServerStore:
        # Record admission even for an empty batch and before any external I/O.
        # Each subsequent commit (metering, publication, etc.) gets its own row.
        self.admit(org_id)
        return self.store.with_write_audit(lambda db: self.allow(db, org_id))


def authorize_operator(store: ServerStore, config: ServerConfig, credential: str, *,
                       action: str, route: str) -> OperatorAction:
    principal = None
    try:
        with store.transaction() as db:
            principal = resolve_principal(store, config, credential=credential, ingress="admin",
                                          db=db)
            if principal.kind != "operator":
                raise HTTPException(403, "Operator credential required")
    except HTTPException as exc:
        if isinstance(exc, DeniedCredential):
            principal = exc.principal
        if principal is not None and principal.org_id:
            with store.transaction() as db:
                if foundation_phase(db) == "active" and can_attribute_denial(
                    db, principal, principal.org_id
                ):
                    record_audit(db, principal, org_id=principal.org_id, action=action,
                                 resource=route, outcome="deny")
        raise
    return OperatorAction(store, principal, action, route)
