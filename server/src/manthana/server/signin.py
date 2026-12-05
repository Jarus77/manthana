"""OIDC provider verification and transactional, one-use sign-in proofs.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import json
import secrets
import smtplib
import ssl
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from email.errors import MessageError
from email.headerregistry import Address
from email.message import EmailMessage
from typing import Any
from uuid import uuid4

import httpx
import jwt
from jwt.utils import base64url_encode
from sqlalchemy import delete, select, update
from sqlmodel import Session, col

from .auth import (
    ActiveSession,
    AuthError,
    UserSessionClaims,
    google_controls_mailbox,
    sign_auth_reference,
    verify_auth_reference,
    verify_founder_token,
    verify_user_session,
)
from .config import ServerConfig
from .directory import foundation_phase
from .identity import (
    GOOGLE_ISSUER,
    ROLES,
    IdentityKey,
    attach_identity,
    find_user,
    lock_identity,
    set_membership,
)
from .store import ServerStore
from .tables import AuthStateRow, OrgRow, ProjectMembershipRow, UserRow

_SLACK = "https://slack.com"
# Match the lifetime of a browser sign-in challenge. Check again at grant time.
_MAILBOX_PROOF_SECONDS = 600


@dataclass(frozen=True)
class _Provider:
    issuers: tuple[str, ...]
    token_url: str
    jwks_url: str


_PROVIDERS = {
    "google": _Provider(
        (GOOGLE_ISSUER, "accounts.google.com"),
        "https://oauth2.googleapis.com/token",
        "https://www.googleapis.com/oauth2/v3/certs",
    ),
    "slack": _Provider(
        (_SLACK,), f"{_SLACK}/api/openid.connect.token", f"{_SLACK}/openid/connect/keys"
    ),
}


class UnverifiedEmail(AuthError):
    """The provider did not verify the email on this sign-in."""


@dataclass(frozen=True)
class VerifiedIdentity:
    key: IdentityKey
    email: str
    name: str | None
    hosted_domain: str | None = None
    slack_email_verified_at: int | None = None
    mailbox_checked_at: int | None = None
    verified_at: int = field(default_factory=lambda: int(time.time()), compare=False)

    @property
    def mailbox_verified(self) -> bool:
        if (self.mailbox_checked_at is not None
                and 0 <= time.time() - self.mailbox_checked_at <= _MAILBOX_PROOF_SECONDS):
            return True
        if self.key.provider == "google":
            return google_controls_mailbox(self.email, self.hosted_domain)
        verified_at = self.slack_email_verified_at
        return (self.key.provider == "slack" and verified_at is not None
                and 0 <= time.time() - verified_at <= _MAILBOX_PROOF_SECONDS)


def _redirect_uri(config: ServerConfig, provider: str) -> str:
    if provider not in config.signin_providers:
        raise AuthError("Sign-in provider disabled")
    return f"{config.public_url.rstrip('/')}/ui/auth/{provider}/callback"


def _required_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AuthError("Missing sign-in proof field")
    return value


def _signing_key(token: str, jwks: dict) -> jwt.PyJWK:
    header = jwt.get_unverified_header(token)
    kid = _required_text(header.get("kid"))
    if header.get("alg") != "RS256":
        raise AuthError("Invalid signing algorithm")
    keys = [
        k
        for k in jwks["keys"]
        if k.get("kid") == kid
        and k.get("kty") == "RSA"
        and k.get("alg", "RS256") == "RS256"
        and k.get("use", "sig") == "sig"
        and "verify" in k.get("key_ops", ["verify"])
    ]
    if len(keys) != 1:
        raise AuthError("Unknown or ambiguous signing key")
    return jwt.PyJWK.from_dict(keys[0], algorithm="RS256")


def exchange_profile(
    config: ServerConfig,
    provider: str,
    code: str,
    redirect_uri: str,
    nonce: str,
) -> VerifiedIdentity:
    if _redirect_uri(config, provider) != redirect_uri or not code or not nonce:
        raise AuthError("Invalid sign-in request")
    endpoints = _PROVIDERS[provider]
    if provider == "google":
        client_id, secret = config.google_client_id, config.google_client_secret
    else:
        client_id, secret = config.slack_client_id, config.slack_client_secret
    try:
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            response = client.post(
                endpoints.token_url,
                data={
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": client_id,
                    "client_secret": secret,
                    "grant_type": "authorization_code",
                },
            )
            response.raise_for_status()
            body = response.json()
            if "error" in body or body.get("ok", True) is not True:
                raise AuthError("Provider refused sign-in")
            token = _required_text(body["id_token"])
            response = client.get(endpoints.jwks_url)
            response.raise_for_status()
            key = _signing_key(token, response.json())

        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=client_id,
            options={"require": ["iss", "aud", "sub", "iat", "exp", "nonce"]},
        )
        # Check exact issuer membership, including the two documented Google forms.
        if claims["iss"] not in endpoints.issuers or claims["nonce"] != nonce:
            raise AuthError("Invalid provider proof")
        # Only this deployment's configured client is trusted as an audience.
        if isinstance(claims["aud"], list) and claims["aud"] != [client_id]:
            raise AuthError("Invalid provider audience")
        if claims.get("azp", client_id) != client_id:
            raise AuthError("Invalid authorized party")
        email_verified = claims.get("email_verified")
        if email_verified is not True and not (provider == "google" and email_verified == "true"):
            raise UnverifiedEmail("Verified email required")
        issuer = endpoints.issuers[0]
        verified_at = None
        if provider == "slack":
            timestamp = claims.get("date_email_verified")
            if type(timestamp) is int and 0 < timestamp <= time.time():
                verified_at = timestamp
            issuer += "/" + _required_text(claims.get(f"{_SLACK}/team_id"))
        return VerifiedIdentity(
            IdentityKey(provider, issuer, _required_text(claims["sub"])),
            _required_text(claims.get("email")),
            _required_text(claims["name"]) if claims.get("name") else None,
            claims.get("hd") if provider == "google" else None,
            slack_email_verified_at=verified_at,
        )
    except (
        httpx.HTTPError,
        jwt.PyJWTError,
        KeyError,
        AttributeError,
        ValueError,
        TypeError,
        OverflowError,
    ):
        # Provider responses and decoder/transport exceptions can contain personal data.
        raise AuthError("Invalid provider proof") from None


@dataclass(frozen=True)
class BrowserStart:
    token: str
    browser_cookie: str
    nonce: str
    redirect_uri: str


@dataclass(frozen=True)
class CallbackState:
    nonce: str
    redirect_uri: str
    invite: str | None


def _binding(*parts: str | None) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _active(db: Session) -> None:
    if foundation_phase(db) != "active":
        raise AuthError("Sign-in proof requires active foundation")


def _issue(
    db: Session,
    config: ServerConfig,
    purpose: str,
    ttl: int,
    binding: str,
    details: dict[str, Any],
    *,
    org_id: str | None = None,
) -> str:
    _active(db)
    now = int(time.time())
    db.execute(delete(AuthStateRow).where(col(AuthStateRow.expires_at) <= now))
    record = AuthStateRow(
        id=secrets.token_urlsafe(32),
        expires_at=now + ttl,
        consumed=False,
        binding=binding,
        details=details,
        org_id=org_id,
    )
    db.add(record)
    db.flush()
    return sign_auth_reference(config.jwt_secret, purpose, record.id, record.expires_at)


def _consume(
    db: Session,
    config: ServerConfig,
    purpose: str,
    token: str,
    binding: str,
) -> dict[str, Any]:
    _active(db)
    record_id = verify_auth_reference(config.jwt_secret, purpose, token)
    conn = db.connection()
    result = conn.execute(
        update(AuthStateRow)
        .where(
            col(AuthStateRow.id) == record_id,
            col(AuthStateRow.binding) == binding,
            col(AuthStateRow.consumed).is_(False),
            col(AuthStateRow.expires_at) > int(time.time()),
        )
        .values(consumed=True)
    )
    if result.rowcount != 1:
        raise AuthError("Invalid or spent sign-in proof")
    return conn.execute(
        select(col(AuthStateRow.details)).where(col(AuthStateRow.id) == record_id)
    ).scalar_one()


def issue_state(
    db: Session,
    config: ServerConfig,
    provider: str,
    operation: str,
    *,
    intended_uid: str | None = None,
    invite: str | None = None,
) -> BrowserStart:
    uri = _redirect_uri(config, provider)
    if not operation or (operation == "link") != bool(intended_uid):
        raise AuthError("Invalid sign-in operation or intended user")
    browser, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    token = _issue(
        db,
        config,
        "signin_state",
        600,
        _binding(browser, provider, uri, operation, intended_uid),
        {"nonce": nonce, "invite": invite},
    )
    return BrowserStart(token, browser, nonce, uri)


def consume_state(
    db: Session,
    config: ServerConfig,
    token: str,
    *,
    browser_cookie: str,
    provider: str,
    operation: str,
    intended_uid: str | None = None,
) -> CallbackState:
    uri = _redirect_uri(config, provider)
    details = _consume(
        db,
        config,
        "signin_state",
        token,
        _binding(browser_cookie, provider, uri, operation, intended_uid),
    )
    return CallbackState(details["nonce"], uri, details["invite"])


def issue_pending(
    db: Session,
    config: ServerConfig,
    profile: VerifiedIdentity,
    browser_cookie: str,
) -> str:
    return _issue(
        db,
        config,
        "signin_pending",
        1800,
        _binding(_required_text(browser_cookie)),
        asdict(profile),
    )


def read_pending(
    db: Session, config: ServerConfig, token: str, browser_cookie: str, *, consume: bool = False,
) -> VerifiedIdentity:
    binding = _binding(_required_text(browser_cookie))
    if consume:
        details = _consume(db, config, "signin_pending", token, binding)
    else:
        _active(db)
        record_id = verify_auth_reference(config.jwt_secret, "signin_pending", token)
        record = db.get(AuthStateRow, record_id)
        if (record is None or record.consumed or record.expires_at <= time.time()
                or record.binding != binding):
            raise AuthError("Invalid or spent sign-in proof")
        details = record.details
    return _stored_profile(details)


def _stored_profile(details: dict[str, Any]) -> VerifiedIdentity:
    return VerifiedIdentity(
        IdentityKey(**details["key"]), details["email"], details["name"],
        hosted_domain=details.get("hosted_domain"),
        slack_email_verified_at=details.get("slack_email_verified_at"),
        mailbox_checked_at=details.get("mailbox_checked_at"),
        verified_at=details.get("verified_at", 0),
    )


def consume_pending(
    db: Session, config: ServerConfig, token: str, browser_cookie: str,
) -> VerifiedIdentity:
    return read_pending(db, config, token, browser_cookie, consume=True)


@dataclass(frozen=True)
class PendingSignup:
    profile: VerifiedIdentity


@dataclass(frozen=True)
class VerifyInviteMailbox:
    org_id: str


@dataclass(frozen=True)
class MailboxChallenge:
    token: str
    code: str


def issue_mailbox_challenge(
    db: Session, config: ServerConfig, profile: VerifiedIdentity, browser: str, *,
    invite: str | None = None, org_id: str | None = None, pending: str | None = None,
) -> MailboxChallenge:
    code = secrets.token_urlsafe(16)
    token = _issue(db, config, "signup_mailbox", _MAILBOX_PROOF_SECONDS,
                   _binding(_required_text(browser), code),
                   {"profile": asdict(profile), "invite": invite, "pending": pending},
                   org_id=org_id)
    return MailboxChallenge(token, code)


def consume_mailbox_challenge(
    db: Session, config: ServerConfig, token: str, browser: str, code: str,
) -> tuple[VerifiedIdentity, str | None]:
    details = _consume(db, config, "signup_mailbox", token, _binding(browser, code))
    if pending := details["pending"]:
        consume_pending(db, config, pending, browser)
    profile = replace(_stored_profile(details["profile"]), mailbox_checked_at=int(time.time()))
    return profile, details["invite"]


class MailDeliveryError(Exception):
    pass


def send_mailbox_code(config: ServerConfig, email: str, code: str) -> None:
    if not config.smtp_host or not config.smtp_from:
        raise MailDeliveryError("Mailbox delivery unavailable")
    message = EmailMessage()
    try:
        recipient = Address(addr_spec=email)
        if not recipient.username or not recipient.domain or recipient.addr_spec != email:
            raise ValueError("Expected one mailbox address")
        message["To"] = recipient
        message["From"] = Address(addr_spec=config.smtp_from)
        message["Subject"] = "Verify your email for Manthana"
        message.set_content(f"Enter this code in your sign-in browser within 10 minutes:\n{code}")
        with smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, timeout=10,
                              context=ssl.create_default_context()) as relay:
            if config.smtp_username:
                relay.login(config.smtp_username, config.smtp_password)
            relay.send_message(message, to_addrs=[recipient.addr_spec])
    except (OSError, ValueError, MessageError):
        # SMTP errors can contain the recipient address.
        raise MailDeliveryError("Mailbox delivery unavailable") from None


def project_choices(db: Session, user_id: str) -> list[dict[str, str]]:
    stmt = (select(col(OrgRow.id), col(OrgRow.name), col(ProjectMembershipRow.role))
            .join(ProjectMembershipRow, col(ProjectMembershipRow.org_id) == col(OrgRow.id))
            .where(col(ProjectMembershipRow.user_id) == user_id).order_by(col(OrgRow.id)))
    return [{"org_id": org, "name": name, "role": role} for org, name, role in db.execute(stmt)]


def _profile_user(db: Session, profile: VerifiedIdentity, *, create: bool) -> UserRow | None:
    """Serialize first registrations even when there is no user row yet to lock."""
    lock_identity(db, profile.key)
    uid = find_user(db, profile.key, for_update=True)
    user = db.get(UserRow, uid) if uid else None
    if user is None:
        if not create:
            return None
        user = UserRow(
            id=str(uuid4()), email=profile.email, created_at=datetime.now(UTC).isoformat(),
        )
        db.add(user)
        db.flush()
        attach_identity(db, user.id, profile.key)
    user.email = profile.email.strip().lower()
    user.display_name = profile.name
    return user


def grant_pending(db: Session, profile: VerifiedIdentity, org_id: str, role: str) -> ActiveSession:
    """Two independent chooser flows for the same newcomer cannot provision two orgs."""
    _active(db)
    user = _profile_user(db, profile, create=True)
    assert user is not None
    if project_choices(db, user.id):
        raise AuthError("Signup already completed")
    set_membership(db, org_id, user.id, role)
    return ActiveSession(user.id, org_id, role)


def finish_signin(
    db: Session, profile: VerifiedIdentity, *, invite: str | None,
    selection: UserSessionClaims | None = None,
) -> PendingSignup | ActiveSession | VerifyInviteMailbox:
    _active(db)
    if invite:
        # Purge locks the parent org before its users. Hold the invite until commit.
        row = ServerStore.locked_invite(db, invite, for_join=True)
        if row is None:
            raise AuthError("Invalid invitation")
        if row.actor is not None:
            if row.actor.strip().lower() != profile.email.strip().lower():
                raise AuthError("Invalid invitation")
            if not profile.mailbox_verified:
                if not ServerStore.invite_available(row, datetime.now(UTC)):
                    raise AuthError("Invalid invitation")
                return VerifyInviteMailbox(row.org_id)
        user = _profile_user(db, profile, create=True)
        assert user is not None
        member = db.get(ProjectMembershipRow, (row.org_id, user.id), with_for_update=True)
        if member:
            return ActiveSession(user.id, row.org_id, member.role)
        now = datetime.now(UTC)
        if not ServerStore.invite_available(row, now):
            raise AuthError("Invalid invitation")
        ServerStore.consume_invite_use(row, now)
        set_membership(db, row.org_id, user.id, "engineer")
        return ActiveSession(user.id, row.org_id, "engineer")

    user = _profile_user(db, profile, create=False)
    if user is None or not (choices := project_choices(db, user.id)):
        return PendingSignup(profile)
    choice = choices[0]
    if selection and selection.user_id == user.id and selection.incarnation == user.incarnation:
        choice = next((p for p in choices if p["org_id"] == selection.org_id), choice)
    return ActiveSession(user.id, choice["org_id"], choice["role"])


def issue_legacy_claim(
    db: Session,
    config: ServerConfig,
    org_id: str,
    key: IdentityKey,
    role: str,
) -> str:
    if role not in ROLES:
        raise AuthError("Invalid project role")
    return _issue(
        db,
        config,
        "legacy_claim",
        900,
        _binding(org_id, key.provider, key.issuer, key.subject),
        {"role": role},
        org_id=org_id,
    )


def consume_legacy_claim(
    db: Session,
    config: ServerConfig,
    token: str,
    org_id: str,
    key: IdentityKey,
) -> str:
    details = _consume(
        db, config, "legacy_claim", token, _binding(org_id, key.provider, key.issuer, key.subject)
    )
    return details["role"]


class LinkConflict(AuthError):
    """A provider binding or legacy credential already has an owner."""


@dataclass(frozen=True)
class LinkActor:
    org_id: str
    binding: str
    uid: str | None = None
    credential_expiry: int = 0


def link_actor(
    db: Session, store: ServerStore, config: ServerConfig, token: str, recent_proof: str,
) -> LinkActor:
    """Re-resolve the original credential before both the provider hop and the write."""
    _active(db)
    store.lock_credential(db, token)
    if not token or store.is_token_revoked(token, db=db):
        raise AuthError("Sign-in required")
    try:
        session = verify_user_session(config.jwt_secret, token)
    except AuthError:
        session = None
    if session is None:
        founder = verify_founder_token(config.jwt_secret, token, store=store, db=db)
        # PyJWT has verified the signed bytes. Only accept the serialized signature
        # our issuer uses, so a credential always has a single blocklist/receipt hash.
        verified = jwt.decode_complete(token, options={"verify_signature": False})
        signature = base64url_encode(verified["signature"]).decode("ascii")
        if signature != token.rpartition(".")[2] or verified["payload"].get("sub") != "founder":
            raise AuthError("Original founder credential required")
        if db.get(OrgRow, founder.org_id, with_for_update=True) is None:
            raise AuthError("Unknown project")
        fingerprint = store.token_fingerprint(token)
        if db.get(AuthStateRow, "founder:" + fingerprint) is not None:
            raise LinkConflict("Founder credential already claimed")
        return LinkActor(founder.org_id, fingerprint, credential_expiry=verified["payload"]["exp"])

    sid = verify_auth_reference(config.jwt_secret, "recent_provider", recent_proof)
    if sid != session.session_id:
        raise AuthError("Recent provider sign-in required")
    if db.get(OrgRow, session.org_id, with_for_update=True) is None:
        raise AuthError("Unknown project")
    # The project lock fences removal of its member. Taking a user lock here
    # would invert the provider-key/user lock order when attaching the identity.
    session.require_current_account(db, lock=False)
    if db.get(ProjectMembershipRow, (session.org_id, session.user_id),
              with_for_update=True) is None:
        raise AuthError("Current membership required")
    binding = _binding(session.user_id, session.org_id, sid)
    return LinkActor(session.org_id, binding, session.user_id)


def _request_binding(org: str, key: IdentityKey) -> str:
    return _binding("founder request", org, key.provider, key.issuer, key.subject)


def approve_founder(db: Session, config: ServerConfig, org: str, key: IdentityKey,
                    claim_id: str | None) -> str:
    _active(db)
    if db.get(OrgRow, org, with_for_update=True) is None:
        raise AuthError("Unknown project")
    stmt = select(AuthStateRow).where(
        col(AuthStateRow.org_id) == org, col(AuthStateRow.binding) == _request_binding(org, key),
        col(AuthStateRow.expires_at) > int(time.time()), col(AuthStateRow.consumed).is_(False),
    )
    if claim_id:
        stmt = stmt.where(col(AuthStateRow.id) == claim_id)
    pending = db.execute(stmt.limit(2)).scalars().all()
    if len(pending) != 1:
        raise AuthError("Select one live request with its claim ID and exact provider key")
    row = pending[0]
    if row.details.get("approval"):
        raise AuthError("Request already approved")
    approval = issue_legacy_claim(db, config, org, key, "founder")
    row.details = {**row.details, "approval": approval}
    row.expires_at = int(time.time()) + 900
    return row.id


@dataclass(frozen=True)
class PendingFounder:
    claim_id: str


def finish_link(
    db: Session, config: ServerConfig, actor: LinkActor, profile: VerifiedIdentity,
) -> ActiveSession | PendingFounder:
    key = profile.key
    if actor.uid is not None:
        try:
            attach_identity(db, actor.uid, key)
        except ValueError as exc:
            raise LinkConflict("Provider identity already linked") from exc
        membership = db.get_one(ProjectMembershipRow, (actor.org_id, actor.uid))
        return ActiveSession(actor.uid, actor.org_id, membership.role)

    uid = find_user(db, key, for_update=True)
    member = (db.get(ProjectMembershipRow, (actor.org_id, uid), with_for_update=True)
              if uid else None)
    now = int(time.time())
    binding = _request_binding(actor.org_id, key)
    # The org row is locked by link_actor. Keep separate requests for distinct credentials.
    request = db.execute(select(AuthStateRow).where(
        col(AuthStateRow.org_id) == actor.org_id, col(AuthStateRow.binding) == binding,
        col(AuthStateRow.consumed).is_(False), col(AuthStateRow.expires_at) > now,
        col(AuthStateRow.details)["fingerprint"].as_string() == actor.binding,
    )).scalar_one_or_none()
    approval = request.details.get("approval") if request else None
    if approval:
        if consume_legacy_claim(db, config, approval, actor.org_id, key) != "founder":
            raise AuthError("Founder approval required")
    elif member is None or member.role != "founder":
        if request is None:
            request_id = _issue(db, config, "founder_request", 900, binding,
                                {"fingerprint": actor.binding}, org_id=actor.org_id)
            return PendingFounder(verify_auth_reference(config.jwt_secret, "founder_request",
                                                        request_id))
        return PendingFounder(request.id)
    if request:
        request.consumed = True
    if uid is None:
        user = _profile_user(db, profile, create=True)
        assert user is not None
        uid = user.id
    if member is None or member.role != "founder":
        set_membership(db, actor.org_id, uid, "founder")
    # Keep the spent fingerprint until expiry, including after project deletion.
    db.add(AuthStateRow(id="founder:" + actor.binding, binding=actor.binding, consumed=True,
                        expires_at=actor.credential_expiry, details={}))
    return ActiveSession(uid, actor.org_id, "founder")
