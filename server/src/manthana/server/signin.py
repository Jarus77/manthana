"""OIDC provider verification and transactional, one-use sign-in proofs.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any

import httpx
import jwt
from sqlalchemy import delete, select, update
from sqlmodel import Session, col

from .auth import AuthError, sign_auth_reference, verify_auth_reference
from .config import ServerConfig
from .directory import foundation_phase
from .identity import GOOGLE_ISSUER, ROLES, IdentityKey
from .tables import AuthStateRow

_SLACK = "https://slack.com"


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


@dataclass(frozen=True)
class VerifiedIdentity:
    key: IdentityKey
    email: str
    name: str | None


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
            raise AuthError("Verified email required")
        issuer = endpoints.issuers[0]
        if provider == "slack":
            issuer += "/" + _required_text(claims.get(f"{_SLACK}/team_id"))
        return VerifiedIdentity(
            IdentityKey(provider, issuer, _required_text(claims["sub"])),
            _required_text(claims.get("email")),
            _required_text(claims["name"]) if claims.get("name") else None,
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


def consume_pending(
    db: Session,
    config: ServerConfig,
    token: str,
    browser_cookie: str,
) -> VerifiedIdentity:
    details = _consume(
        db, config, "signin_pending", token, _binding(_required_text(browser_cookie))
    )
    return VerifiedIdentity(IdentityKey(**details["key"]), details["email"], details["name"])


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
