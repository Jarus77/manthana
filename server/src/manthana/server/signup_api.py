"""JSON twin of the signup flow, for the React client.

Same split as ``wiki_api.py`` is to the wiki: ``signup.py`` owns what must run
server-side — the Google handshake, cookie setting, provisioning — and this module
exposes it to the browser. Neither renders HTML.

AUTHENTICATION works without anything new. The console cookie is scoped
``path='/ui'``, so a React page served from the domain root still sends it on calls
to ``/ui/api/signup/*``. That is exactly how the wiki client already talks to the
server, and it is why moving these pages into React needed no change to the auth
model at all.

CSRF is already handled: ``hardening.py`` rejects any write under ``/ui/api/`` that
does not arrive as ``application/json``, and an HTML form cannot send that content
type. Combined with the ``samesite=lax`` cookie, a cross-site page can neither
forge these calls nor read their replies.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from manthana.schemas import encode_invite
from pydantic import BaseModel
from sqlmodel import Session

from . import signin
from .auth import (
    ActiveSession,
    AuthError,
    PendingSignup,
    UserSessionClaims,
    issue_founder_token,
    issue_user_session,
    verify_user_session,
)
from .collaboration import grant_creator_room
from .config import ServerConfig
from .directory import foundation_phase
from .hardening import same_origin
from .permissions import console_management
from .signup import (
    BROWSER_COOKIE,
    INVITE_DAYS,
    MAILBOX_COOKIE,
    PENDING_COOKIE,
    create_project,
    default_team_id,
    domain_org_for,
    is_public_domain,
    join_domain_org,
    landing_path,
    live_invite,
    named_cookie,
    provision_org,
    read_pending,
    session_token,
    set_session_cookie,
    signup_proof_cookies,
    suggested_org_name,
)
from .store import ServerStore
from .tables import OrgRow, ProjectMembershipRow, UserRow
from .ui import COOKIE, session_for

_log = logging.getLogger(__name__)

API = "/ui/api/signup"

#: The install line an engineer runs. Lives here rather than in the client so the
#: release URL is owned by the thing that knows the release exists.
INSTALL_LINE = (
    "curl -LsSf https://github.com/Jarus77/manthana/releases/latest/download/"
    "install.sh | sh"
)


class VerifyMailboxBody(BaseModel):
    code: str


class CreateOrgBody(BaseModel):
    org_name: str = ""


class JoinOrgBody(BaseModel):
    org_id: str = ""


def mount_signup_api(app: FastAPI, config: ServerConfig, store: ServerStore) -> None:
    """Mount the signup JSON API. Guarded by the same flag as ``mount_signup``."""

    def _org_name(org_id: str) -> str:
        org = store.get_org(org_id)
        return org.name if org is not None else org_id

    def pending_profile(
        db: Session, request: Request, *, consume: bool,
    ) -> PendingSignup | signin.VerifiedIdentity:
        token = request.cookies.get(PENDING_COOKIE, "")
        if foundation_phase(db) == "legacy":
            p = read_pending(config, token)
            if p is not None:
                if consume:
                    store.lock_legacy_signup(db)
                    if store.get_identity(p.identity_id, db=db) is not None:
                        raise HTTPException(409, "Signup already completed")
                return p
        else:
            try:
                return signin.read_pending(
                    db, config, token, request.cookies.get(BROWSER_COOKIE, ""), consume=consume,
                )
            except AuthError:
                pass
        raise HTTPException(401, "sign-in expired")

    def needs_domain_refresh(profile: PendingSignup | signin.VerifiedIdentity) -> bool:
        # v0.7.9 omitted hd even for Workspace users. A newer cookie with hd=null
        # already records a Google response and must not start a refresh loop.
        return (isinstance(profile, PendingSignup) and not profile.hosted_domain_checked
                and not is_public_domain(profile.email.rpartition("@")[2]))

    @app.get(f"{API}/pending")
    def pending(request: Request) -> dict[str, Any]:
        with store.transaction() as db:
            p = pending_profile(db, request, consume=False)
            if needs_domain_refresh(p):
                raise HTTPException(401, detail={"reauth": "/ui/auth/google"})
            existing = domain_org_for(store, p, db=db)
            org = db.get(OrgRow, existing) if existing else None
            name = p.display_name if isinstance(p, PendingSignup) else p.name
            return {
                "email": p.email,
                "can_verify_mailbox": bool(isinstance(p, signin.VerifiedIdentity)
                                           and not p.mailbox_verified
                                           and config.smtp_host and config.smtp_from),
                "display_name": name or None,
                "suggested_org_name": suggested_org_name(p.email),
                "join_org_id": existing, "join_org_name": org.name if org else None,
            }

    @app.post(f"{API}/mailbox")
    def request_mailbox_code(request: Request) -> Response:
        browser = request.cookies.get(BROWSER_COOKIE, "")
        with store.transaction() as db:
            profile = pending_profile(db, request, consume=False)
            if not isinstance(profile, signin.VerifiedIdentity):
                raise HTTPException(400, "Sign in again")
            challenge = signin.issue_mailbox_challenge(
                db, config, profile, browser, pending=request.cookies[PENDING_COOKIE],
            )
        try:
            signin.send_mailbox_code(config, profile.email, challenge.code)
        except signin.MailDeliveryError:
            raise HTTPException(503, "Email delivery unavailable. Please try again.") from None
        return signup_proof_cookies(config, JSONResponse({"next": "/signup/verify"}), browser,
                                    challenge.token, mailbox=True)

    @app.post(f"{API}/verify")
    def verify_mailbox(request: Request, body: VerifyMailboxBody) -> Response:
        browser = request.cookies.get(BROWSER_COOKIE, "")
        try:
            with store.transaction() as db:
                profile, invite = signin.consume_mailbox_challenge(
                    db, config, request.cookies.get(MAILBOX_COOKIE, ""), browser, body.code.strip(),
                )
                if invite:
                    session = signin.finish_signin(db, profile, invite=invite)
                    if not isinstance(session, ActiveSession):
                        raise AuthError("Invalid invitation")
                    resp = JSONResponse({"next": landing_path(session.role)})
                    named_cookie(db, config, resp, session, verified_at=profile.verified_at)
                else:
                    token = signin.issue_pending(db, config, profile, browser)
                    resp = signup_proof_cookies(config, JSONResponse({"next": "/signup/choose"}),
                                                browser, token)
                resp.delete_cookie(MAILBOX_COOKIE, path="/ui")
                return resp
        except AuthError:
            raise HTTPException(401, "Check your code or sign in again for a new one.") from None

    def place(request: Request, body: CreateOrgBody | JoinOrgBody) -> Response:
        with store.transaction() as db:
            p = pending_profile(db, request, consume=True)
            if needs_domain_refresh(p):
                return JSONResponse({"next": "/ui/auth/google"})
            if isinstance(body, CreateOrgBody):
                role, target = "founder", "/welcome"
                if isinstance(p, PendingSignup):
                    org_id = provision_org(store, p, body.org_name, db=db)
                else:
                    org_id = create_project(store, db, p, body.org_name)
                if org_id is None:
                    raise HTTPException(409, "Please pick a different organization name.")
            else:
                role, target = "engineer", "/home"
                if isinstance(p, PendingSignup):
                    org_id = join_domain_org(store, p, body.org_id, db=db)
                else:
                    org_id = domain_org_for(store, p, db=db)
                if not org_id or org_id != body.org_id:
                    raise HTTPException(400, "That organization is not open to your email domain.")
            resp = JSONResponse({"org_id": org_id, "next": target})
            if isinstance(p, PendingSignup):
                token = session_token(config, org_id=org_id, role=role, actor=p.email,
                                      generation=store.project_generation(org_id, db=db))
                return set_session_cookie(config, resp, token)
            try:
                session = signin.grant_pending(db, p, org_id, role)
            except AuthError as exc:
                raise HTTPException(409, "Sign in again") from exc
            if isinstance(body, CreateOrgBody):
                grant_creator_room(db, org_id, default_team_id(org_id), session.user_id)
            return named_cookie(db, config, resp, session, verified_at=p.verified_at)

    @app.post(f"{API}/create")
    def create(body: CreateOrgBody, request: Request) -> Response:
        return place(request, body)

    @app.post(f"{API}/join")
    def join(body: JoinOrgBody, request: Request) -> Response:
        return place(request, body)

    # ── invite links ──────────────────────────────────────────────────────
    @app.get(f"{API}/invite")
    def invite(code: str = Query(default="")) -> dict[str, Any]:
        """Who is inviting you. UNAUTHENTICATED by design — the code is the
        credential, exactly as at ``/v1/enroll``. Only the org's display name is
        returned, and only for a code the caller already holds.

        The code is checked for SHAPE here and consumed later, atomically, once
        Google has confirmed who the person is.
        """
        row = store.get_invite(code) if code else None
        if row is None:
            raise HTTPException(status_code=404, detail="That invitation link is not valid.")
        return {"org_name": _org_name(row.org_id)}

    @app.get(f"{API}/conflict")
    def conflict(
        code: str = Query(default=""), manthana_admin: Annotated[str, Cookie()] = ""
    ) -> dict[str, Any]:
        """Why an invite could not be honoured: the reader already belongs to a
        different org, and one account belongs to one org.

        Both names are resolved server-side from the session and the invite rather
        than passed through the URL, so the page cannot be made to claim someone
        belongs somewhere they do not.
        """
        sess = session_for(config, manthana_admin, store)
        if sess is None or sess.org_id is None:
            raise HTTPException(status_code=401, detail="not signed in")
        row = store.get_invite(code) if code else None
        if row is None:
            raise HTTPException(status_code=404, detail="That invitation link is not valid.")
        return {
            "your_org_name": _org_name(sess.org_id),
            "invited_org_name": _org_name(row.org_id),
            "continue_to": landing_path(sess.role),
        }

    # ── the page that replaced the hand-written welcome email ─────────────
    def welcome_metadata(org_id: str, db: Session) -> dict[str, Any]:
        return {
            "org_id": org_id,
            "org_name": db.get_one(OrgRow, org_id).name,
            "install_line": INSTALL_LINE,
            "invite_days": INVITE_DAYS,
            "session_days": config.session_days,
        }

    @app.get(f"{API}/welcome")
    def welcome(manthana_admin: Annotated[str, Cookie()] = "") -> dict[str, Any]:
        with store.transaction() as db:
            sess = session_for(config, manthana_admin, store, db=db, lock_membership=True)
            if sess is None:
                raise HTTPException(401, "not signed in")
            if sess.is_engineer:
                raise HTTPException(403, "founders only")
            if sess.org_id is None:
                raise HTTPException(400, "admin session has no single org")
            if sess.read_only:
                raise HTTPException(403, "Named founder sign-in required")
            return welcome_metadata(sess.org_id, db)

    @app.post(f"{API}/welcome", dependencies=[Depends(same_origin(config))])
    def welcome_invite(manthana_admin: Annotated[str, Cookie()] = "") -> dict[str, Any]:
        with console_management(config, store, manthana_admin, None,
                                resource="welcome.invite") as (db, org_id, _):
            code = live_invite(store, org_id, db=db)
            return {
                **welcome_metadata(org_id, db),
                "setup_line": f"manthana setup {encode_invite(config.public_url, code)}",
                "join_url": f"{config.public_url}/ui/join?code={code}",
            }

    @app.post(f"{API}/api-token")
    def api_token(manthana_admin: Annotated[str, Cookie()] = "") -> dict[str, Any]:
        """Issue a separately revocable, year-long grant to the current founder."""
        try:
            with console_management(config, store, manthana_admin, None,
                                    resource="signup.api-token") as (db, org_id, principal):
                generation = store.project_generation(org_id, db=db)
                if principal.user_id is None:  # Pre-activation founder.
                    token = issue_founder_token(config.jwt_secret, org_id=org_id,
                                                expires_days=365, generation=generation)
                else:
                    # Only a browser sign-in can authorize a new, independent grant.
                    try:
                        verify_user_session(config.jwt_secret, manthana_admin)
                    except AuthError as exc:
                        raise HTTPException(401, "Browser sign-in required") from exc
                    token = issue_user_session(
                        config.jwt_secret, user_id=principal.user_id, org_id=org_id,
                        role="founder", expires_days=365, generation=generation,
                        purpose="project_api",
                        incarnation=db.get_one(UserRow, principal.user_id).incarnation,
                    )
        except HTTPException as exc:
            if exc.status_code == 403:
                raise HTTPException(401, "founder sign-in required") from exc
            raise
        _log.info("api token minted for org=%s", org_id)
        return {"token": token}


def mount_project_api(app: FastAPI, config: ServerConfig, store: ServerStore) -> None:
    def named_credentials(request: Request, db: Session) -> UserSessionClaims:
        token = request.cookies.get(COOKIE, "")
        if foundation_phase(db) != "active" or store.is_token_revoked(token, db=db):
            raise HTTPException(401, "Named sign-in required")
        try:
            claims = verify_user_session(config.jwt_secret, token)
            claims.require_current_account(db)
        except AuthError as exc:
            raise HTTPException(401, "Named sign-in required") from exc
        return claims

    @app.get("/ui/api/projects")
    def projects(request: Request) -> dict[str, Any]:
        with store.transaction() as db:
            claims = named_credentials(request, db)
            return {"items": signin.project_choices(db, claims.user_id)}

    @app.post("/ui/api/projects/{org_id}/select")
    def select_project(org_id: str, request: Request) -> Response:
        with store.transaction() as db:
            claims = named_credentials(request, db)
            member = db.get(ProjectMembershipRow, (org_id, claims.user_id), with_for_update=True)
            if member is None:
                raise HTTPException(403, "Project membership required")
            resp = JSONResponse({"org_id": org_id, "role": member.role})
            selected = ActiveSession(claims.user_id, org_id, member.role)
            return named_cookie(db, config, resp, selected,
                                expires_at=claims.expires_at, session_id=claims.session_id)


__all__ = ["mount_signup_api", "mount_project_api", "API", "INSTALL_LINE"]
