"""Authentication: team-scoped JWTs for agents, org-scoped JWTs for founders and
engineers, and a static admin token for the operator.

v1 mechanism (decisions doc): JWT + team-scoped tokens; admin bootstraps tokens.

  * **agent** — carries org/team/actor; the laptop daemon's sync credential.
  * **founder** — carries only the org; grants that org's full console.
  * **engineer** — carries org AND actor; grants the org WIKI only (read + teach),
    not the founder's oversight surfaces. Separate from the agent scope on
    purpose: a sync credential sitting in a config file on a laptop should not
    also be a browser login, and the console needs a human identity to attribute
    edits to, which is what makes team teaching auditable.

The scopes are mutually exclusive — each ``verify_*`` rejects the others — so a
token can never be replayed against a surface it was not issued for. The
operator's admin token retains cross-org access.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import jwt
from jwt.utils import base64url_encode

from .tables import OrgRow, ProjectIdRow, ProjectMembershipRow, UserRow

if TYPE_CHECKING:
    from sqlmodel import Session

    from .store import ServerStore

ALGORITHM = "HS256"


@dataclass(frozen=True)
class TeamClaims:
    actor: str
    org_id: str
    team_id: str


@dataclass(frozen=True)
class FounderClaims:
    org_id: str


@dataclass(frozen=True)
class EngineerClaims:
    """A named human in one org, for the wiki console."""

    org_id: str
    actor: str


class AuthError(Exception):
    """Raised on invalid/expired tokens."""


class ExpiredProjectCredential(AuthError):
    """Signed claims may identify a denied request after checking their live tenant binding."""

    def __init__(self, claims: dict[str, Any]):
        super().__init__("Project credential expired")
        self.claims = claims


@dataclass(frozen=True)
class ActiveSession:
    user_id: str
    org_id: str
    role: str


@dataclass(frozen=True)
class UserSessionClaims(ActiveSession):
    expires_at: int
    session_id: str
    incarnation: str | None = None
    generation: str | None = None

    def require_current_account(self, db: Session, *, lock: bool = True) -> None:
        # Hold the account through the membership read or project-selection write.
        user = db.get(UserRow, self.user_id, populate_existing=True,
                      with_for_update={"read": True} if lock else None)
        if user is None or user.incarnation != self.incarnation:
            raise AuthError("Account session expired")

    def current_membership(
        self, db: Session, *, lock: bool = False, lock_account: bool = True
    ) -> ProjectMembershipRow | None:
        if lock:
            db.get(OrgRow, self.org_id, with_for_update=True)
        if not matches_project_generation(db, self.org_id, self.generation):
            raise AuthError("Project credential expired")
        self.require_current_account(db, lock=lock_account)
        return db.get(ProjectMembershipRow, (self.org_id, self.user_id),
                      populate_existing=True, with_for_update=lock)


def issue_user_session(
    secret: str, *, user_id: str, org_id: str, role: str, expires_days: int,
    expires_at: int | None = None, session_id: str | None = None, incarnation: str | None = None,
    generation: str | None = None, purpose: Literal["browser", "project_api"] = "browser",
) -> str:
    if not user_id or not org_id or role not in ("founder", "engineer"):
        raise ValueError("Invalid project membership")
    deadline = int((datetime.now(UTC) + timedelta(days=expires_days)).timestamp())
    return jwt.encode({
        "account": incarnation, "purpose": purpose,
        **({"generation": generation} if generation is not None else {}),
        "scope": "user", "sub": user_id, "uid": user_id, "org": org_id, "role": role,
        "exp": deadline if expires_at is None else min(deadline, expires_at),
        "jti": secrets.token_urlsafe(24), "sid": session_id or secrets.token_urlsafe(24),
    }, secret, algorithm=ALGORITHM)


def verify_project_token(secret: str, token: str) -> dict[str, Any]:
    """Verify a project credential before using its scope to select an authority."""
    try:
        decoded = jwt.PyJWT().decode_complete(
            token, secret, algorithms=[ALGORITHM],
            options={"require": ["exp", "org", "scope"], "verify_exp": False},
        )
        claims = decoded["payload"]
        # A blocklist fingerprint identifies the exact serialization issued by this server.
        if base64url_encode(decoded["signature"]).decode("ascii") != token.rpartition(".")[2]:
            raise AuthError("Invalid project credential")
        if (not isinstance(claims["org"], str) or not claims["org"]
                or not isinstance(claims["exp"], int)
                or claims["scope"] not in ("user", "founder", "engineer", "agent")
                or not isinstance(claims.get("generation", ""), str)):
            raise AuthError("Invalid project credential")
        if claims["scope"] in ("agent", "engineer") and not isinstance(claims.get("sub"), str):
            raise AuthError("Missing actor")
        if claims["scope"] == "agent" and not isinstance(claims.get("team"), str):
            raise AuthError("Missing team")
        # Check expiry last so only fully verified claims can accompany a denial.
        if time.time() >= claims["exp"]:
            raise ExpiredProjectCredential(claims)
        return claims
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
        raise AuthError("Invalid project credential") from None


def authenticate_credential(secret: str, admin_token: str, token: str) -> dict[str, Any] | None:
    """Return verified project claims, or None for an unambiguous static operator secret."""
    if not isinstance(token, str) or not token:
        raise AuthError("One credential required")
    operator = hmac.compare_digest(token.encode(), admin_token.encode())
    try:
        claims = verify_project_token(secret, token)
    except ExpiredProjectCredential:
        if operator:
            raise AuthError("Ambiguous credential") from None
        raise
    except AuthError:
        if operator:
            return None
        raise
    if operator:
        raise AuthError("Ambiguous credential")
    return claims


def user_session_claims(claims: dict[str, Any], *, browser_only: bool = False) -> UserSessionClaims:
    """Validate named-session fields in a signature-verified payload."""
    # Older grants did not distinguish browser and API use. Keep them project-scoped.
    if browser_only and claims.get("purpose") != "browser":
        raise AuthError("Browser session required")
    sid = claims.get("sid")
    if (claims["scope"] != "user" or claims.get("role") not in ("founder", "engineer")
            or not isinstance(sid, str) or not sid or not sid.isascii()
            or not isinstance(claims.get("uid"), str) or not claims["uid"]
            or claims["uid"] != claims.get("sub") or not isinstance(claims.get("jti"), str)
            or claims.get("account") is not None and not isinstance(claims["account"], str)):
        raise AuthError("Invalid user session")
    return UserSessionClaims(claims["uid"], claims["org"], claims["role"],
                             claims["exp"], sid, claims.get("account"), claims.get("generation"))


def verify_user_session(secret: str, token: str) -> UserSessionClaims:
    return user_session_claims(verify_project_token(secret, token), browser_only=True)


def issue_team_token(
    secret: str, *, org_id: str, team_id: str, actor: str, expires_days: int = 365,
    generation: str | None = None,
) -> str:
    payload = {
        "sub": actor,
        "org": org_id,
        "team": team_id,
        "scope": "agent",
        "exp": datetime.now(UTC) + timedelta(days=expires_days),
    }
    if generation is not None:
        payload["generation"] = generation
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def credential_org(org: str, generation: str | None, store: ServerStore | None,
                    db: Session | None) -> str:
    if store is not None:
        from .store import OrgNotFoundError, RetiredProjectIdError

        try:
            current = store.project_generation(org, db=db)
        except (RetiredProjectIdError, OrgNotFoundError) as exc:
            raise AuthError("Project ID is retired") from exc
        if generation != current:
            raise AuthError("Project credential expired")
    return org


def matches_project_generation(db: Session, org: str, generation: str | None) -> bool:
    project = db.get(ProjectIdRow, org, populate_existing=True)
    return project is not None and project.live_id == org and project.generation == generation


def verify_team_token(
    secret: str, token: str, *, store: ServerStore | None = None, db: Session | None = None,
) -> TeamClaims:
    payload = verify_project_token(secret, token)
    if payload.get("scope") != "agent":
        raise AuthError("not an agent token")
    org = credential_org(payload["org"], payload.get("generation"), store, db)
    return TeamClaims(actor=payload["sub"], org_id=org, team_id=payload["team"])


def issue_founder_token(
    secret: str, *, org_id: str, expires_days: int = 365, generation: str | None = None,
) -> str:
    payload = {
        "sub": "founder",
        "org": org_id,
        "scope": "founder",
        "exp": datetime.now(UTC) + timedelta(days=expires_days),
    }
    if generation is not None:
        payload["generation"] = generation
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def verify_founder_token(
    secret: str, token: str, *, store: ServerStore | None = None, db: Session | None = None,
) -> FounderClaims:
    payload = verify_project_token(secret, token)
    if payload.get("scope") != "founder":
        raise AuthError("not a founder token")
    org = credential_org(payload["org"], payload.get("generation"), store, db)
    return FounderClaims(org_id=org)


def issue_engineer_token(
    secret: str, *, org_id: str, actor: str, expires_days: int = 365, generation: str | None = None,
) -> str:
    """A named engineer's WIKI login. Carries the actor so every note they write
    is attributable to a person rather than to a shared role."""
    if not actor:
        raise ValueError("engineer token requires an actor")
    payload = {
        "sub": actor,
        "org": org_id,
        "scope": "engineer",
        "exp": datetime.now(UTC) + timedelta(days=expires_days),
    }
    if generation is not None:
        payload["generation"] = generation
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def verify_engineer_token(
    secret: str, token: str, *, store: ServerStore | None = None, db: Session | None = None,
) -> EngineerClaims:
    payload = verify_project_token(secret, token)
    if payload.get("scope") != "engineer":
        raise AuthError("not an engineer token")
    org = credential_org(payload["org"], payload.get("generation"), store, db)
    return EngineerClaims(org_id=org, actor=payload["sub"])


@dataclass(frozen=True)
class OAuthState:
    """The CSRF token for one in-flight Google sign-in.

    Carries the ``nonce`` (echoed in a cookie, so a callback forged by another
    site cannot match) and, when the user arrived through a join link, the
    ``invite`` code they should be enrolled against — the invite must survive the
    round trip to Google, and putting it in a signed state is what stops a
    stranger from swapping in someone else's code on the way back.

    Deliberately short-lived (minutes): it is a hop, not a session.
    """

    nonce: str
    invite: str = ""


def issue_oauth_state(
    secret: str, *, nonce: str, invite: str = "", expires_minutes: int = 10
) -> str:
    payload = {
        "nonce": nonce,
        "invite": invite,
        "scope": "oauth_state",
        "exp": datetime.now(UTC) + timedelta(minutes=expires_minutes),
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def verify_oauth_state(secret: str, token: str) -> OAuthState:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "nonce"], "verify_exp": True},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(str(exc)) from exc
    # The scope check is what keeps this out of session_for's reach: a state
    # token is signed with the same secret, so without it a forged state could
    # be presented as a login cookie.
    if payload.get("scope") != "oauth_state":
        raise AuthError("not an oauth state token")
    return OAuthState(nonce=payload["nonce"], invite=payload.get("invite", ""))


def google_controls_mailbox(email: str, hosted_domain: str | None) -> bool:
    """Third-party Google addresses can stay verified after the mailbox changes hands."""
    local, _, domain = email.strip().lower().rpartition("@")
    if not local or not domain:
        return False
    return domain == "gmail.com" or (
        isinstance(hosted_domain, str) and domain == hosted_domain.lower()
    )


@dataclass(frozen=True)
class PendingSignup:
    """A Google profile we have VERIFIED but not yet placed in an org — held for the
    few seconds between the callback and the human choosing create-or-join.

    It gets its own scope rather than reusing ``oauth_state``, and that separation
    is a security boundary, not tidiness: both are signed with the same secret, so
    if they shared a scope an attacker could start their own sign-in, take the
    resulting valid state token, and POST it as a pending cookie — handing
    themselves an arbitrary attacker-chosen email, and with it the power to claim
    another company's domain.
    """

    identity_id: str
    email: str
    display_name: str = ""
    hosted_domain: str | None = None
    hosted_domain_checked: bool = True

    @property
    def mailbox_verified(self) -> bool:
        return google_controls_mailbox(self.email, self.hosted_domain)


def issue_pending_signup(
    secret: str,
    *,
    identity_id: str,
    email: str,
    display_name: str = "",
    hosted_domain: str | None = None,
    expires_minutes: int = 30,
) -> str:
    payload = {
        "sub": identity_id,
        "email": email,
        "name": display_name,
        "hd": hosted_domain,
        "scope": "signup_pending",
        "exp": datetime.now(UTC) + timedelta(minutes=expires_minutes),
    }
    return jwt.encode(payload, secret, algorithm=ALGORITHM)


def verify_pending_signup(secret: str, token: str) -> PendingSignup:
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub", "email"], "verify_exp": True},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(str(exc)) from exc
    if payload.get("scope") != "signup_pending":
        raise AuthError("not a pending-signup token")
    return PendingSignup(
        identity_id=payload["sub"],
        email=payload["email"],
        display_name=payload.get("name", "") or "",
        hosted_domain=payload.get("hd"),
        hosted_domain_checked="hd" in payload,
    )


def _reference_key(secret: str, purpose: str) -> bytes:
    # A separate signing key per purpose also isolates these references from legacy cookies.
    return hmac.digest(secret.encode(), f"manthana:auth-state:{purpose}".encode(), "sha256")


def sign_auth_reference(secret: str, purpose: str, record_id: str, expires_at: int) -> str:
    return jwt.encode(
        {"jti": record_id, "scope": purpose, "exp": expires_at},
        _reference_key(secret, purpose), algorithm=ALGORITHM,
    )


def verify_auth_reference(secret: str, purpose: str, token: str) -> str:
    try:
        claims = jwt.decode(
            token, _reference_key(secret, purpose), algorithms=[ALGORITHM],
            options={"require": ["exp", "scope", "jti"]},
        )
    except jwt.PyJWTError:
        raise AuthError("Invalid or expired sign-in proof") from None
    if claims["scope"] != purpose or not isinstance(claims["jti"], str):
        raise AuthError("Invalid sign-in proof")
    return claims["jti"]


__all__ = [
    "ActiveSession",
    "authenticate_credential",
    "credential_org",
    "user_session_claims",
    "issue_user_session",
    "verify_user_session",
    "TeamClaims",
    "FounderClaims",
    "EngineerClaims",
    "OAuthState",
    "PendingSignup",
    "AuthError",
    "issue_team_token",
    "verify_team_token",
    "issue_founder_token",
    "verify_founder_token",
    "issue_engineer_token",
    "verify_engineer_token",
    "issue_oauth_state",
    "verify_oauth_state",
    "issue_pending_signup",
    "verify_pending_signup",
    "sign_auth_reference",
    "verify_auth_reference",
    "ALGORITHM",
]
