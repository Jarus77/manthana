"""Browser OAuth routes and self-serve project provisioning.

Google retains the v0.7.9 wire format until foundation activation. Active
installations use one-use browser proofs and provider-bound human accounts.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import html
import logging
import re
import secrets
import urllib.parse
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import update
from sqlmodel import Session, col

from . import signin
from .auth import (
    ActiveSession,
    AuthError,
    PendingSignup,
    google_controls_mailbox,
    issue_engineer_token,
    issue_founder_token,
    issue_oauth_state,
    issue_pending_signup,
    issue_user_session,
    sign_auth_reference,
    verify_oauth_state,
    verify_pending_signup,
    verify_user_session,
)
from .config import ServerConfig
from .directory import foundation_phase
from .store import ServerStore
from .tables import OrgDomainRow, ProjectIdRow, UserRow
from .ui import COOKIE

_log = logging.getLogger(__name__)

#: Cookie holding the in-flight sign-in state (nonce + optional invite). Scoped to
#: the OAuth routes and deleted the moment the callback consumes it.
STATE_COOKIE = "manthana_oauth_state"
#: Cookie holding the verified Google profile between the callback and the
#: create-or-join choice, for the few seconds the human is deciding. It is a signed
#: token too, so nothing here is client-forgeable.
BROWSER_COOKIE = "manthana_signup_browser"
PENDING_COOKIE = "manthana_signup_pending"
MAILBOX_COOKIE = "manthana_signup_mailbox"
RECENT_COOKIE = "manthana_recent_provider"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"

#: Email providers where the domain says nothing about WHICH company you belong to.
#: Used ONLY to decide whether to offer "join the existing org for this domain" —
#: never to block a signup. Anyone may sign up with any address; personal-email
#: users simply always create their own org and join others via an invite link.
PUBLIC_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
        "msn.com", "yahoo.com", "yahoo.co.in", "ymail.com", "proton.me",
        "protonmail.com", "pm.me", "icloud.com", "me.com", "mac.com", "aol.com",
        "gmx.com", "gmx.de", "mail.com", "zoho.com", "yandex.com", "fastmail.com",
        "hey.com", "tutanota.com", "duck.com", "rediffmail.com",
    }
)

#: How long a self-serve org's shared engineer invite stays valid.
INVITE_DAYS = 14
#: Effectively "as many engineers as you like" — matches the operator's --open path.
INVITE_USES = 10_000

#: Client routes the server hands people back to. Kept together because they are the
#: seam between the two halves of the app: if a route is renamed in `web/`, every
#: redirect that has to follow it is here.
CLIENT_SIGNUP = "/signup"
CLIENT_CHOOSE = "/signup/choose"
CLIENT_CONFLICT = "/signup/conflict"
CLIENT_JOIN = "/join"
CLIENT_WELCOME = "/welcome"


def is_public_domain(domain: str) -> bool:
    return domain.strip().lower() in PUBLIC_EMAIL_DOMAINS


def expires_at(invite: Any) -> datetime:
    """An invite's expiry as a UTC-aware datetime. Stored values carry an offset,
    but a naive one is treated as UTC rather than raising when compared to now()."""
    dt = datetime.fromisoformat(invite.expires_at)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def slugify(value: str) -> str:
    """Org display name → a URL/id-safe org_id. Empty result falls back to 'org',
    because an org id is a primary key and must never be blank."""
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:40] or "org"


#: Distinct orgs we will try to name from one slug before giving up. Only a
#: pathological number of same-named signups reaches this; the bound exists so a
#: bug can never spin here forever.
_MAX_ORG_ID_ATTEMPTS = 200


def claim_org_id(
    store: ServerStore, base: str, name: str, *, db: Session | None = None
) -> str | None:
    """Create the org under the first free ``base``, ``base-2``, ``base-3``… and
    return the id that was actually taken, or None if the space is exhausted.

    The CREATE is what arbitrates, not a preceding read. Two unrelated companies
    really can both call themselves "acme", and checking `get_org` first and
    inserting after leaves a window in which two simultaneous signups both see the
    same id free and the second silently takes over the first's tenant. So each
    candidate is attempted as an insert that fails if the id exists.
    """
    for n in range(1, _MAX_ORG_ID_ATTEMPTS + 1):
        candidate = base if n == 1 else f"{base}-{n}"
        if store.create_org_if_absent(candidate, name, db=db):
            return candidate
    return None


def default_team_id(org_id: str) -> str:
    """Namespaced, and this is load-bearing rather than cosmetic: ``TeamRow.id`` is
    a GLOBAL primary key and ``create_team`` upserts on it, so giving every
    self-serve org a team literally called "core" would make each new signup
    overwrite the previous org's team row."""
    return f"{org_id}-core"


def exchange_code_for_profile(
    config: ServerConfig, code: str, redirect_uri: str
) -> dict[str, Any]:
    """Trade an authorization code for the caller's Google profile.

    Returns ``{"sub", "email", "email_verified", "name"}``.

    The ``id_token`` is decoded WITHOUT signature verification, deliberately: we
    received it ourselves, directly from Google's token endpoint, over TLS, in a
    server-to-server request. OpenID Connect §3.1.3.7 explicitly permits skipping
    verification in exactly this case, and doing so keeps us out of the business of
    fetching, caching, and rotating Google's JWKS. (This would NOT be safe for an
    id_token arriving from a browser — that one is attacker-supplied.)
    """
    import jwt

    resp = httpx.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": config.google_client_id,
            "client_secret": config.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=15.0,
    )
    if resp.status_code != 200:
        raise AuthError(f"google token exchange failed ({resp.status_code})")
    id_token = resp.json().get("id_token")
    if not id_token:
        raise AuthError("google response carried no id_token")
    claims = jwt.decode(id_token, options={"verify_signature": False, "verify_exp": True})
    if not claims.get("sub") or not claims.get("email"):
        raise AuthError("google profile is missing sub/email")
    return claims


# ── shared server-side logic ───────────────────────────────────────────────
# Module-level rather than closures so signup_api.py can call exactly the same
# code. Provisioning must not exist twice: a second implementation is how the
# create path and the join path drift apart on who becomes a founder.


def session_token(config: ServerConfig, *, org_id: str, role: str, actor: str,
                  generation: str | None = None) -> str:
    """A browser session for one member. Founders get the org-scoped console token;
    engineers get the wiki token that names them, so their edits stay attributable.
    Both expire in ``session_days``, not a year."""
    if role == "founder":
        return issue_founder_token(
            config.jwt_secret, org_id=org_id, expires_days=config.session_days,
            generation=generation,
        )
    return issue_engineer_token(
        config.jwt_secret, org_id=org_id, actor=actor, expires_days=config.session_days,
        generation=generation,
    )


def set_session_cookie(config: ServerConfig, resp: Response, token: str) -> Response:
    """Set the console session and discard any other account waiting in the chooser."""
    resp.delete_cookie(PENDING_COOKIE, path="/ui")
    resp.delete_cookie(BROWSER_COOKIE, path="/ui")
    resp.set_cookie(
        COOKIE, token, httponly=True, samesite="lax", path="/ui",
        secure=config.cookie_secure,
    )
    return resp


def signup_proof_cookies(
    config: ServerConfig, response: Response, browser: str, token: str, *, mailbox: bool = False,
) -> Response:
    response.delete_cookie(COOKIE, path="/ui")
    key = MAILBOX_COOKIE if mailbox else PENDING_COOKIE
    for name, value in ((key, token), (BROWSER_COOKIE, browser)):
        response.set_cookie(name, value, httponly=True, samesite="lax", path="/ui",
                            secure=config.cookie_secure, max_age=600 if mailbox else 1800)
    return response


def landing_path(role: str) -> str:
    """Where a RETURNING member goes. Founders get the console, not the welcome
    page: that page is onboarding, right exactly once. It stays reachable from the
    console for whenever they need the install lines again."""
    return "/ui" if role == "founder" else "/ui/home"


def read_pending(config: ServerConfig, cookie: str) -> PendingSignup | None:
    """The verified Google profile from the pending-signup cookie, or None."""
    if not cookie:
        return None
    try:
        return verify_pending_signup(config.jwt_secret, cookie)
    except AuthError:
        return None


def live_invite(store: ServerStore, org_id: str, *, db: Session | None = None) -> str:
    """The org's shared open invite, minted on demand. Reused while it is still
    valid so the founder can reload the welcome page and hand out the same line."""
    now = datetime.now(UTC)
    for inv in store.list_invites(org_id, db=db):
        if inv.actor is None and inv.uses_left > 0 and expires_at(inv) > now:
            return inv.code
    code = secrets.token_urlsafe(8)
    team_id = store.onboarding_team(org_id, db=db) or default_team_id(org_id)
    store.create_invite(
        code, org_id=org_id, team_id=team_id, actor=None, uses=INVITE_USES,
        expires_at=now + timedelta(days=INVITE_DAYS), db=db,
    )
    return code


def suggested_org_name(email: str) -> str:
    """A first guess at what to call the org, for the create form's default. From
    the work domain where there is one, otherwise from the person's own name —
    'gmail' would be a poor thing to call a company."""
    domain = email.rpartition("@")[2]
    if not is_public_domain(domain):
        return domain.rpartition(".")[0].replace("-", " ").title()
    return email.partition("@")[0].replace(".", " ").title()


def _managed_domain(profile: PendingSignup | signin.VerifiedIdentity) -> str | None:
    domain = profile.email.strip().lower().rpartition("@")[2]
    if isinstance(profile, signin.VerifiedIdentity) and profile.key.provider != "google":
        return None
    if (isinstance(profile.hosted_domain, str) and profile.hosted_domain.lower() == domain
            and profile.mailbox_verified and not is_public_domain(domain)):
        return domain
    return None


def confirm_founder_domain(
    db: Session, profile: PendingSignup | signin.VerifiedIdentity, org_id: str,
) -> None:
    """Recheck an existing claim when its founder supplies Workspace domain evidence."""
    if domain := _managed_domain(profile):
        db.execute(update(OrgDomainRow).where(
            col(OrgDomainRow.domain) == domain, col(OrgDomainRow.org_id) == org_id,
            col(OrgDomainRow.verified).is_(False),
        ).values(verified=True))


def domain_org_for(
    store: ServerStore, profile: PendingSignup | signin.VerifiedIdentity, *,
    db: Session | None = None,
) -> str | None:
    if not profile.mailbox_verified:
        return None
    domain = profile.email.strip().lower().rpartition("@")[2]
    if not domain or is_public_domain(domain):
        return None
    return store.get_org_by_domain(domain, verified_only=True, db=db)


def create_project(
    store: ServerStore, db: Session, profile: PendingSignup | signin.VerifiedIdentity, org_name: str
) -> str | None:
    name = org_name.strip() or profile.email.partition("@")[0]
    org_id = claim_org_id(store, slugify(name), name, db=db)
    if org_id is not None:
        store.create_team(default_team_id(org_id), org_id, "core", db=db)
        if domain := _managed_domain(profile):
            store.claim_domain(domain, org_id, verified=True, db=db)
    return org_id


def provision_org(
    store: ServerStore, pending: PendingSignup, org_name: str, *, db: Session | None = None,
) -> str | None:
    email = pending.email
    with nullcontext(db) if db is not None else store.transaction() as db:
        org_id = create_project(store, db, pending, org_name)
        if org_id is None:
            return None
        team_id = default_team_id(org_id)
        who = pending.display_name or None
        store.upsert_actor(email, org_id, team_id, who, db=db)
        store.upsert_identity(
            pending.identity_id, email=email, org_id=org_id, role="founder", display_name=who, db=db
        )
    _log.info("self-serve org created: org=%s", org_id)
    return org_id


def join_domain_org(
    store: ServerStore, pending: PendingSignup, org_id: str, *, db: Session | None = None,
) -> str | None:
    """Add a verified person to the org that owns their email domain, as an
    ENGINEER. Returns the org id joined, or None when their domain does not own the
    org they asked for.

    The org is re-derived from the verified email rather than trusted from the
    request: otherwise anyone could name an arbitrary org and join a tenant they
    have no relationship with.
    """
    with nullcontext(db) if db is not None else store.transaction() as db:
        owner = domain_org_for(store, pending, db=db)
        if owner is None or owner != org_id:
            return None
        team_id = store.onboarding_team(owner, db=db) or default_team_id(owner)
        who = pending.display_name or None
        store.upsert_actor(pending.email, owner, team_id, who, db=db)
        store.upsert_identity(
            pending.identity_id, email=pending.email, org_id=owner, role="engineer",
            display_name=who, db=db,
        )
    return owner


def redeem_invite_join(
    store: ServerStore, pending_email: str, identity_id: str, code: str,
    display_name: str | None, *, hosted_domain: str | None = None, db: Session | None = None,
) -> str | None:
    """Consume an invite and add the person to its org as an engineer. Returns the
    org id, or None when the invite is unknown, expired, or used up. Atomic, so a
    shared link cannot outlive its use count."""
    with nullcontext(db) if db is not None else store.transaction() as db:
        invite = store.locked_invite(db, code, for_join=True)
        now = datetime.now(UTC)
        if invite is None or not store.invite_available(invite, now):
            return None
        if invite.actor is not None and (
            not google_controls_mailbox(pending_email, hosted_domain)
            or invite.actor.strip().lower() != pending_email.strip().lower()
        ):
            return None
        store.consume_invite_use(invite, now)
        store.upsert_actor(pending_email, invite.org_id, invite.team_id, display_name, db=db)
        store.upsert_identity(
            identity_id, email=pending_email, org_id=invite.org_id, role="engineer",
            display_name=display_name, db=db,
        )
        return invite.org_id


def named_cookie(
    db: Session, config: ServerConfig, response: Response, session: ActiveSession, *,
    expires_at: int | None = None, session_id: str | None = None, verified_at: int | None = None,
) -> Response:
    session_id = session_id or secrets.token_urlsafe(24)
    if verified_at:
        expires = verified_at + 600
        proof = sign_auth_reference(config.jwt_secret, "recent_provider", session_id, expires)
        response.set_cookie(RECENT_COOKIE, proof, httponly=True, samesite="lax", path="/ui",
                            secure=config.cookie_secure, max_age=600)
    return set_session_cookie(config, response, issue_user_session(
        config.jwt_secret, user_id=session.user_id, org_id=session.org_id,
        role=session.role, expires_days=config.session_days, expires_at=expires_at,
        session_id=session_id, incarnation=db.get_one(UserRow, session.user_id).incarnation,
        generation=db.get_one(ProjectIdRow, session.org_id).generation,
    ))


def mount_signup(app: FastAPI, config: ServerConfig, store: ServerStore) -> None:
    """Mount the OAuth handshake and the redirects into the client. Called only when
    the feature flag is on, so a self-hosted deploy has no signup surface at all."""

    redirect_uri = f"{config.public_url}/ui/auth/google/callback"

    def _to(path: str) -> Response:
        return RedirectResponse(url=path, status_code=303)

    def _fail(reason: str) -> Response:
        """Hand the client a reason slug rather than an error page. The client owns
        the wording; this owns what went wrong."""
        return _to(f"{CLIENT_SIGNUP}?error={reason}")

    # ── legacy entry points ───────────────────────────────────────────────
    # These URLs are printed in welcome emails, pasted into Slack, and linked from
    # the console, so they keep working — they just hand off to the client now.
    @app.get("/ui/signup")
    def signup_page() -> Response:
        return _to(CLIENT_SIGNUP)

    @app.get("/ui/join")
    def join_page(code: str = Query(default="")) -> Response:
        return _to(f"{CLIENT_JOIN}?code={urllib.parse.quote(code)}" if code else CLIENT_JOIN)

    @app.get("/ui/welcome")
    def welcome_page() -> Response:
        return _to(CLIENT_WELCOME)

    def legacy_finish(db: Session, profile: dict[str, Any], invite: str) -> Response:
        email = str(profile["email"]).strip().lower()
        identity_id = f"google:{profile['sub']}"
        display_name = profile.get("name") or None

        # 1. Someone we already know — straight back to where they belong.
        store.lock_legacy_signup(db)
        known = store.refresh_identity(identity_id, email=email, display_name=display_name, db=db)
        if known is not None:
            if known.role == "founder":
                confirm_founder_domain(db, PendingSignup(identity_id, email,
                                                         hosted_domain=profile.get("hd")),
                                      known.org_id)
            token = session_token(
                config, org_id=known.org_id, role=known.role, actor=email,
                generation=store.project_generation(known.org_id, db=db),
            )
            # They followed an invite into a DIFFERENT org. One account belongs to
            # one org, so we cannot honour it — but silently landing them back in
            # their own org looks like the link was broken. Sign them in as
            # themselves and send them somewhere that explains it; the invite is
            # left untouched and still works for someone else.
            target = landing_path(known.role)
            if invite:
                other = store.get_invite(invite, db=db)
                if other is not None and other.org_id != known.org_id:
                    target = f"{CLIENT_CONFLICT}?code={urllib.parse.quote(invite)}"
            resp = _to(target)
            resp.delete_cookie(STATE_COOKIE, path="/ui")
            return set_session_cookie(config, resp, token)

        # 2. Arrived through a join link — consume the invite now that we know who
        #    they are.
        if invite:
            org_id = redeem_invite_join(
                store, email, identity_id, invite, display_name,
                hosted_domain=profile.get("hd"), db=db,
            )
            if org_id is None:
                return _fail("invite")
            resp = _to("/ui/home")
            resp.delete_cookie(STATE_COOKIE, path="/ui")
            return set_session_cookie(
                config, resp, session_token(config, org_id=org_id, role="engineer", actor=email,
                                            generation=store.project_generation(org_id, db=db))
            )

        # 3. New person. Hold the verified profile in a signed cookie while they
        #    choose, then hand them to the create-or-join screen.
        pending = issue_pending_signup(
            config.jwt_secret,
            identity_id=identity_id,
            email=email,
            display_name=display_name or "",
            hosted_domain=profile.get("hd"),
        )
        resp = _to(CLIENT_CHOOSE)
        resp.delete_cookie(COOKIE, path="/ui")
        resp.delete_cookie(STATE_COOKIE, path="/ui")
        resp.set_cookie(
            PENDING_COOKIE, pending, httponly=True, samesite="lax", path="/ui",
            secure=config.cookie_secure, max_age=1800,
        )
        return resp

    def link_screen(message: str = "") -> Response:
        buttons = "".join(
            f'<button data-provider="{p}">Continue with {p.title()}</button>'
            for p in config.signin_providers
        )
        return HTMLResponse(
            "<!doctype html><title>Link a sign-in provider</title>"
            "<h1>Link a sign-in provider</h1>" + message + buttons +
            """<p role="status"></p><script>
            document.querySelectorAll('button').forEach(button => {
              button.onclick = async () => {
                const provider = button.dataset.provider;
                const response = await fetch('/ui/api/identities/' + provider + '/link', {
                  method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
                });
                const result = await response.json();
                if (response.ok) location.assign(result.url);
                else document.querySelector('[role=status]').textContent = result.detail;
              };
            });
            </script>""", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/ui/identities")
    def identities() -> Response:
        return link_screen("<p>Sign in with your current account or original founder token, "
                           "then choose the provider to link.</p>")

    public = httpx.URL(config.public_url)
    public_origin = f"{public.scheme}://{public.netloc.decode('ascii')}"

    def register(provider: str) -> None:
        path = f"/ui/auth/{provider}"
        client_id = config.google_client_id if provider == "google" else config.slack_client_id
        auth_url = (GOOGLE_AUTH_URL if provider == "google"
                    else "https://slack.com/openid/connect/authorize")

        def authorization(token: str, browser: str, nonce: str, uri: str, *,
                          linking: bool = False) -> Response:
            params = {
                "client_id": client_id,
                "redirect_uri": uri, "response_type": "code", "scope": "openid email profile",
                "state": token, "nonce": nonce,
            }
            if provider == "google":
                params["prompt"] = "select_account"
            url = f"{auth_url}?{urllib.parse.urlencode(params)}"
            resp = JSONResponse({"url": url}) if linking else _to(url)
            resp.set_cookie(STATE_COOKIE, browser, httponly=True, samesite="lax", path="/ui",
                            secure=config.cookie_secure, max_age=600)
            return resp

        def current_actor(db: Session, request: Request) -> signin.LinkActor:
            try:
                return signin.link_actor(db, store, config, request.cookies.get(COOKIE, ""),
                                         request.cookies.get(RECENT_COOKIE, ""))
            except signin.LinkConflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except AuthError as exc:
                raise HTTPException(401, "Sign in again with your current provider or "
                                    "original founder credential.") from exc

        @app.post(f"/ui/api/identities/{provider}/link", name=f"{provider}_link")
        def link(request: Request) -> Response:
            if request.headers.get("origin") != public_origin:
                raise HTTPException(403, "Same-origin request required")
            with store.transaction() as db:
                actor = current_actor(db, request)
                proof = signin.issue_state(db, config, provider, "link", intended_uid=actor.binding)
            return authorization(proof.token, "link." + proof.browser_cookie, proof.nonce,
                                 proof.redirect_uri, linking=True)

        @app.get(path, name=f"{provider}_start")
        def start(invite: str = Query(default="")) -> Response:
            with store.transaction() as db:
                if foundation_phase(db) == "legacy":
                    if provider != "google":
                        raise HTTPException(404)
                    nonce = secrets.token_urlsafe(16)
                    token = issue_oauth_state(config.jwt_secret, nonce=nonce, invite=invite)
                    browser = token
                    uri = redirect_uri
                else:
                    proof = signin.issue_state(db, config, provider, "signin", invite=invite)
                    token, browser, nonce = proof.token, proof.browser_cookie, proof.nonce
                    uri = proof.redirect_uri
            return authorization(token, browser, nonce, uri)

        @app.get(f"{path}/callback", name=f"{provider}_callback")
        def callback(
            request: Request, code: str = "", state: str = "", error: str = "",
        ) -> Response:
            browser = request.cookies.get(STATE_COOKIE, "")
            linking = browser.startswith("link.")
            intended = None
            with store.transaction() as db:
                legacy = foundation_phase(db) == "legacy"
                if legacy and provider != "google":
                    raise HTTPException(404)
                if not browser or not state:
                    return _fail("state")
                try:
                    if legacy:
                        if browser != state:
                            return _fail("state")
                        invite = verify_oauth_state(config.jwt_secret, state).invite
                        nonce, uri = "", redirect_uri
                    else:
                        if linking:
                            intended = current_actor(db, request)
                        callback_state = signin.consume_state(
                            db, config, state, browser_cookie=browser.removeprefix("link."),
                            provider=provider, operation="link" if linking else "signin",
                            intended_uid=intended.binding if intended else None,
                        )
                        nonce, uri = callback_state.nonce, callback_state.redirect_uri
                        invite = callback_state.invite or ""
                except AuthError:
                    return _fail("expired")
            if error or not code:
                return _fail(provider if error else "incomplete")
            # Do not hold the phase lock or a database connection during provider I/O.
            try:
                if legacy:
                    raw = exchange_code_for_profile(config, code, uri)
                    if raw.get("email_verified") not in (True, "true"):
                        return _fail("unverified")
                    with store.transaction() as db:
                        if foundation_phase(db) != "legacy":
                            return _fail("expired")
                        return legacy_finish(db, raw, invite)
                profile = signin.exchange_profile(config, provider, code, uri, nonce)
            except signin.UnverifiedEmail:
                return _fail("unverified" if provider == "google" else provider)
            except AuthError:
                return _fail(provider)
            profile = replace(profile, email=profile.email.strip().lower())
            if intended is not None:
                with store.transaction() as db:
                    actor = current_actor(db, request)
                    if actor != intended or profile.key.provider != provider:
                        raise HTTPException(401, "Sign-in proof changed")
                    try:
                        outcome = signin.finish_link(db, config, actor, profile)
                    except signin.LinkConflict as exc:
                        raise HTTPException(409, str(exc)) from exc
                    except AuthError as exc:
                        raise HTTPException(401, "Claim expired") from exc
                    if isinstance(outcome, signin.PendingFounder):
                        key = profile.key
                        resp = link_screen(
                            "<h2>Founder approval pending</h2><p>Give your operator these "
                            "details through your usual verification channel.</p><dl>" +
                            "".join(f"<dt>{label}</dt><dd>{html.escape(value)}</dd>"
                                    for label, value in (("Project", actor.org_id),
                                      ("Provider", key.provider), ("Issuer", key.issuer),
                                      ("Subject", key.subject), ("Claim ID", outcome.claim_id))) +
                            "</dl><p>Once approved, continue with the same provider.</p>"
                        )
                    else:
                        resp = _to(landing_path(outcome.role))
                        if actor.uid is None:
                            named_cookie(db, config, resp, outcome, verified_at=profile.verified_at)
                    resp.delete_cookie(STATE_COOKIE, path="/ui")
                    return resp
            try:
                with store.transaction() as db:
                    cookie = request.cookies.get(COOKIE, "")
                    selection = None
                    if cookie and not store.is_token_revoked(cookie, db=db):
                        try:
                            selection = verify_user_session(config.jwt_secret, cookie)
                        except AuthError:
                            pass
                    result = signin.finish_signin(db, profile, invite=invite, selection=selection)
                    challenge = None
                    if isinstance(result, signin.VerifyInviteMailbox):
                        challenge = signin.issue_mailbox_challenge(
                            db, config, profile, browser, invite=invite, org_id=result.org_id,
                        )
                        resp = signup_proof_cookies(config, _to("/signup/verify"), browser,
                                                   challenge.token, mailbox=True)
                    elif isinstance(result, ActiveSession):
                        if result.role == "founder":
                            confirm_founder_domain(db, profile, result.org_id)
                        resp = named_cookie(db, config, _to(landing_path(result.role)), result,
                                            verified_at=profile.verified_at)
                    else:
                        pending = signin.issue_pending(db, config, result.profile, browser)
                        resp = signup_proof_cookies(config, _to(CLIENT_CHOOSE), browser, pending)
                if challenge is not None:
                    signin.send_mailbox_code(config, profile.email, challenge.code)
            except signin.MailDeliveryError:
                return _fail("mailbox")
            except AuthError:
                return _fail("invite" if invite else "expired")
            resp.delete_cookie(STATE_COOKIE, path="/ui")
            return resp

    for provider in config.signin_providers:
        register(provider)


__all__ = [
    "mount_signup",
    "is_public_domain",
    "slugify",
    "claim_org_id",
    "default_team_id",
    "exchange_code_for_profile",
    "session_token",
    "set_session_cookie",
    "landing_path",
    "read_pending",
    "live_invite",
    "suggested_org_name",
    "domain_org_for",
    "provision_org",
    "join_domain_org",
    "redeem_invite_join",
    "expires_at",
    "PUBLIC_EMAIL_DOMAINS",
    "STATE_COOKIE",
    "PENDING_COOKIE",
    "INVITE_DAYS",
    "CLIENT_SIGNUP",
    "CLIENT_CHOOSE",
    "CLIENT_CONFLICT",
    "CLIENT_JOIN",
    "CLIENT_WELCOME",
]
