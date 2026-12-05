"""FastAPI application: admin bootstrap, ingestion, raw release, founder query.

Agent endpoints require a team JWT. Founder routes check project authority. The
operator uses X-Admin-Token for administration and existing oversight reads. Sync
endpoints run in FastAPI's threadpool over the sync ServerStore (the decisions
doc's async note is satisfied at the FastAPI layer; the DB layer mirrors the
local store for testability — can move to asyncpg later).

NOTE: this module intentionally does NOT use ``from __future__ import
annotations`` — FastAPI must resolve the ``Depends``/``Header`` dependencies in
the route annotations at runtime, which stringized annotations would break for
the closure-scoped dependency functions. Inline ``Annotated[...]`` keeps it
pyright-clean and avoids ruff B008 (no function call in a default value).

SPDX-License-Identifier: AGPL-3.0-or-later
"""

import asyncio
import json
import logging
import secrets
from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from manthana.schemas import CompactionAdapter, NoteKind
from pydantic import BaseModel, ValidationError

from .analyzer import analyze_counterfactual_costs
from .ask import ask
from .auth import (
    AuthError,
    ExpiredProjectCredential,
    TeamClaims,
    issue_engineer_token,
    issue_founder_token,
    issue_team_token,
    matches_project_generation,
    user_session_claims,
    verify_project_token,
    verify_team_token,
)
from .config import ServerConfig
from .console_api import mount_console_api, mount_console_write_api
from .console_retired import mount_retired_console
from .consolidate import consolidate_org, consolidate_provider_for, run_consolidation_pass
from .digest import build_weekly_digest
from .directory import foundation_phase
from .enrich import (
    MAX_ITEMS,
    compare_enrichment,
    enrich_org,
    enrich_provider_for,
    run_enrichment_pass,
    summarize,
)
from .founder import run_query, team_topics, thread
from .hardening import install_hardening
from .llm import LLMProvider, make_consolidate_provider, make_enrich_provider, make_provider
from .metering import MeteredProvider, QuotaExceededError, month_key
from .migrations.runner import SchemaMismatch, require_head
from .mining import FAILED, QUOTA, MineRunRegistry, run_mining
from .overview import overview_provider_for, refresh_org_overviews, run_overview_pass
from .permissions import FounderAccess, OperatorAction, authorize_operator
from .purge import PurgeSelector, purge
from .purge import delete_org as delete_org_tenant
from .signup import mount_signup
from .signup_api import mount_project_api, mount_signup_api
from .storage import ObjectStore, make_object_store
from .store import OrgNotFoundError, RetiredProjectIdError, ServerStore
from .ui import mount_ui
from .wiki_api import mount_wiki_api
from .wiki_ui import mount_retired_wiki, mount_wiki_ui


def _server_version() -> str:
    """The deployed manthana-server version, advertised on /healthz.

    Resolved once per call rather than at import so a hot-reloaded dev server does
    not serve a stale number; falls back to the not-installed sentinel the agent
    already knows to ignore (running from a source checkout, e.g. under pytest).
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as pkg_version

    try:
        return pkg_version("manthana-server")
    except PackageNotFoundError:
        return "0+unknown"


class CreateOrg(BaseModel):
    org_id: str
    name: str


class CreateTeam(BaseModel):
    team_id: str
    org_id: str
    name: str


class MintToken(BaseModel):
    org_id: str
    team_id: str
    actor: str


class CreateInvite(BaseModel):
    org_id: str
    team_id: str
    actor: str | None = None  # bound identity, or None for an open team invite
    expires_minutes: int = 20_160  # 14 days
    uses: int = 1


class RedeemInvite(BaseModel):
    code: str
    actor: str | None = None  # required only for an open (unbound) invite


class IngestBody(BaseModel):
    compactions: list[dict[str, Any]]


class RawBody(BaseModel):
    content: str


class FounderQueryBody(BaseModel):
    org_id: str
    query: str
    source: str | None = None  # None=all (default), "full", or "claude_summary"


class AskBody(BaseModel):
    org_id: str
    query: str


class MineSkillsBody(BaseModel):
    org_id: str


class CompareEnrichmentBody(BaseModel):
    org_id: str
    model: str  # candidate model id, e.g. "google/gemini-2.5-flash-lite"
    # None = the server's configured provider. Set it to compare a model that
    # lives somewhere else entirely (e.g. "openrouter" while prod is anthropic).
    provider: str | None = None
    limit: int = 5
    # Specific digests instead of the newest enriched ones — for re-checking the
    # sessions a previous run disagreed on.
    ids: list[str] | None = None


class RevokeTokenBody(BaseModel):
    token: str  # the exact JWT to kill; stored only as a hash, never in the clear
    reason: str = ""


class SetQuotaBody(BaseModel):
    monthly_cap_usd: float | None = None  # None clears the override → server default


class SetPrivacyBody(BaseModel):
    mode: str  # "open" | "k_anon"


class FounderTokenBody(BaseModel):
    org_id: str
    expires_days: int = 365


class EngineerTokenBody(BaseModel):
    org_id: str
    actor: str  # the engineer's org email — becomes their note-authorship identity
    expires_days: int = 365


class FounderInviteBody(BaseModel):
    org_id: str
    # Omit when the org has exactly one team — the common case after onboard-org,
    # which creates a single "core" team. Required only when there's a choice.
    team_id: str | None = None
    actor: str | None = None  # bound single-use invite, or None for an open one
    expires_minutes: int = 20_160  # 14 days
    uses: int = 1


class FounderRevokeInviteBody(BaseModel):
    org_id: str
    code: str


class FounderThreadBody(BaseModel):
    org_id: str
    session_id: str


class FounderDrillBody(BaseModel):
    org_id: str
    compaction_id: str


class PurgeBody(BaseModel):
    org_id: str
    # At least one selector is required — an unfiltered purge is refused.
    source: str | None = None  # "pending" | "full" | "claude_summary"
    contains: str | None = None  # substring of the digest's own text
    self_generated: bool = False  # Manthana's own compaction sessions
    # Sessions that ARE a compaction call rather than work ABOUT one: no files
    # touched, no real project, abandoned, and compaction-shaped text.
    structural_junk: bool = False
    # Dry run by DEFAULT. Deleting requires saying so explicitly.
    confirm: bool = False


class DeleteOrgBody(BaseModel):
    """Delete an ENTIRE tenant. No selector, because the org id IS the selector —
    which is exactly why ``confirm`` defaults to false and the operator is meant
    to read a dry run first."""

    org_id: str
    confirm: bool = False


_log = logging.getLogger(__name__)


def create_app(
    config: ServerConfig,
    store: ServerStore,
    object_store: ObjectStore,
    provider: LLMProvider,
) -> FastAPI:
    require_head(store.engine)
    return _create_app(config, store, object_store, provider)


def _create_app(
    config: ServerConfig,
    store: ServerStore,
    object_store: ObjectStore,
    provider: LLMProvider,
) -> FastAPI:
    # Founder MCP gateway (spec: manthana-founder-mcp) — OFF by default. When enabled,
    # its streamable-HTTP session manager needs its lifespan run by the parent app, and
    # the token-auth wrapper becomes the tenant boundary. Built before FastAPI() so the
    # session-manager lifespan can be attached.
    mcp_asgi: Any = None
    _mcp_server: Any = None
    if config.enable_founder_mcp:
        from .founder_mcp import build_founder_mcp, founder_mcp_asgi, unavailable_reason

        reason = unavailable_reason()
        if reason:
            raise RuntimeError(f"MANTHANA_SERVER_ENABLE_FOUNDER_MCP is set but {reason}")
        _mcp_server = build_founder_mcp(store, object_store, config)
        mcp_asgi = founder_mcp_asgi(_mcp_server, config, store)

    # Server-side enrichment: a batched BACKGROUND pass, never inline on ingest
    # (ingest must stay fast). Runs on its own cheap-model provider, metered per
    # org so it counts against the same monthly cap as the founder pipeline.
    enrich_provider = make_enrich_provider(config) if config.enable_enrichment else None

    # Knowledge consolidation: same posture — a batched background pass turning
    # enriched digests into org-wiki notes, on its own cheap-model provider.
    consolidate_provider = (
        make_consolidate_provider(config) if config.enable_consolidation else None
    )

    # Writes one project_overview note per project. Its own provider so a
    # description backlog cannot delay the passes that feed it.
    overview_provider = (
        make_consolidate_provider(config) if config.enable_project_overview else None
    )

    lifespan: Any = None
    if (
        _mcp_server is not None
        or enrich_provider is not None
        or consolidate_provider is not None
        or overview_provider is not None
    ):
        # Compose the lifespans with an AsyncExitStack so enabling one background
        # feature can never disturb another — each is entered only when its own
        # feature is on, and all unwind in order on shutdown.
        from contextlib import AsyncExitStack, asynccontextmanager

        @asynccontextmanager
        async def _lifespan(_app: FastAPI):  # noqa: ANN202 - FastAPI lifespan
            async with AsyncExitStack() as stack:
                if _mcp_server is not None:
                    await stack.enter_async_context(_mcp_server.session_manager.run())
                if enrich_provider is not None:
                    task = asyncio.create_task(_enrichment_loop(enrich_provider))
                    stack.callback(task.cancel)
                if consolidate_provider is not None:
                    ctask = asyncio.create_task(_consolidation_loop(consolidate_provider))
                    stack.callback(ctask.cancel)
                if overview_provider is not None:
                    otask = asyncio.create_task(_overview_loop(overview_provider))
                    stack.callback(otask.cancel)
                yield

        lifespan = _lifespan

    async def _enrichment_loop(inner: LLMProvider) -> None:
        """Periodic background pass. Runs the synchronous store/provider work in a
        worker thread so it never blocks the event loop, and swallows per-pass
        errors so a transient failure can't kill the loop for the process lifetime.
        """
        provider_for = enrich_provider_for(store, config, inner)
        while True:
            try:
                await asyncio.sleep(config.enrich_interval_seconds)
                stats = await asyncio.to_thread(
                    run_enrichment_pass, store, object_store, config, provider_for
                )
                if stats.enriched or stats.failed:
                    _log.info("enrichment pass: %s", stats.as_dict())
            except asyncio.CancelledError:  # shutdown
                raise
            except Exception:  # noqa: BLE001 - a bad pass must not kill the loop
                _log.exception("enrichment pass failed; will retry next interval")

    async def _consolidation_loop(inner: LLMProvider) -> None:
        """Sibling of ``_enrichment_loop``: periodic, off-thread, error-swallowing.
        Runs on its own interval so a consolidation backlog can't delay enrichment
        (which feeds it) or vice-versa."""
        provider_for = consolidate_provider_for(store, config, inner)
        while True:
            try:
                await asyncio.sleep(config.consolidate_interval_seconds)
                stats = await asyncio.to_thread(
                    run_consolidation_pass, store, config, provider_for
                )
                if stats.consolidated or stats.failed:
                    _log.info("consolidation pass: %s", stats.as_dict())
            except asyncio.CancelledError:  # shutdown
                raise
            except Exception:  # noqa: BLE001 - a bad pass must not kill the loop
                _log.exception("consolidation pass failed; will retry next interval")

    async def _overview_loop(inner: LLMProvider) -> None:
        """Sibling of the other two: periodic, off-thread, error-swallowing.

        Runs on a much longer interval because what a project IS changes on the
        scale of weeks, and because the pass is a no-op whenever no new work has
        landed — the contributors hash, not the clock, decides whether anything
        is spent.
        """
        provider_for = overview_provider_for(store, config, inner)
        while True:
            try:
                await asyncio.sleep(config.overview_interval_seconds)
                stats = await asyncio.to_thread(
                    run_overview_pass, store, config, provider_for
                )
                if stats.written or stats.failed:
                    _log.info("project overview pass: %s", stats.as_dict())
            except asyncio.CancelledError:  # shutdown
                raise
            except Exception:  # noqa: BLE001 - a bad pass must not kill the loop
                _log.exception("overview pass failed; will retry next interval")

    app = FastAPI(title="Manthana Server", lifespan=lifespan)
    install_hardening(app, config)

    def org_provider(
        org_id: str, usage_store: ServerStore = store, *, access: FounderAccess | None = None,
    ) -> LLMProvider:
        # Per-org metered view of the shared provider: the org's cap override, or
        # the server default. Cheap per-request construction; enforcement raises
        # QuotaExceededError → the 429 handler below.
        cap = usage_store.get_org_quota(org_id)
        if cap is None:
            cap = config.llm_monthly_cap_usd
        return MeteredProvider(provider, usage_store, org_id, cap, purpose="founder",
                               before_call=partial(access.check, org_id) if access else None)

    def privacy_open(org_id: str, read_store: ServerStore) -> bool:
        """True when this org waived anonymization (named, per-individual
        results). Per-org override wins over the server default."""
        return (read_store.get_org_privacy(org_id) or config.privacy_mode) == "open"

    @app.exception_handler(RetiredProjectIdError)
    def retired_project(_request: Request, exc: RetiredProjectIdError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(OrgNotFoundError)
    def org_not_found(_request: Request, exc: OrgNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(QuotaExceededError)
    def quota_exceeded(_request: Request, exc: QuotaExceededError) -> JSONResponse:
        return JSONResponse(status_code=429, content={"detail": str(exc)})

    def operator_access(action: str):
        def authenticate(
            request: Request, x_admin_token: Annotated[str, Header()] = "",
        ) -> OperatorAction:
            if len(request.headers.getlist("X-Admin-Token")) > 1:
                raise HTTPException(401, "Ambiguous admin credential")
            return authorize_operator(store, config, x_admin_token, action=action,
                                      route=request.scope["route"].name)
        return authenticate

    provision = operator_access("members.manage")
    maintain = operator_access("operator.maintain")
    purge_access = operator_access("operator.purge")
    inspect = operator_access("oversight.read")
    mine = operator_access("mine.start")

    founder_bearer = HTTPBearer(scheme_name="FounderBearer", auto_error=False)
    operator_header = APIKeyHeader(name="X-Admin-Token", scheme_name="OperatorToken",
                                   auto_error=False)

    def founder_access(
        request: Request,
        bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(founder_bearer)],
    ) -> FounderAccess:
        admin = request.headers.getlist("X-Admin-Token")
        auth = request.headers.getlist("Authorization")
        if len(admin) + len(auth) != 1:
            raise HTTPException(401, "One founder credential required")
        if admin:
            credential = admin[0]
        elif bearer is not None:
            credential = bearer.credentials
        else:
            raise HTTPException(401, "Bearer token required")
        return FounderAccess(store, config, credential, "rest", request.scope["route"].name,
                             admin_header=bool(admin))

    def founder_read_access(
        access: Annotated[FounderAccess, Depends(founder_access)],
        _operator: Annotated[str | None, Depends(operator_header)],
    ) -> FounderAccess:
        """Oversight reads also accept the operator header checked by founder_access."""
        return access

    def require_team(authorization: Annotated[str, Header()] = "") -> TeamClaims:
        if not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="missing bearer token")
        bearer = authorization.removeprefix("Bearer ")
        if store.is_token_revoked(bearer):
            raise HTTPException(status_code=401, detail="token revoked")
        try:
            return verify_team_token(config.jwt_secret, bearer, store=store)
        except AuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/ui/api/config")
    def public_config() -> dict[str, Any]:
        """What the sign-in page needs to know before anyone has signed in.

        Deliberately unauthenticated and deliberately tiny: it says only whether a
        control should be drawn, never anything about a tenant. Without it the
        client cannot tell a deployment with Google sign-in from one without, and a
        self-hosted server would render a button that 404s.
        """
        return {"signup_enabled": config.enable_self_serve_signup}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        # Also the agent's "what version should I be on?" channel. The agent and the
        # server ship in lockstep, so the deployed server's version IS the version an
        # engineer's agent should converge on — better than the newest public tag,
        # which their org may not have rolled out (and which is unreachable anywhere
        # GitHub egress is blocked). Piggybacking on /healthz rather than adding an
        # endpoint is safe and free: this route has no response_model, and every
        # agent caller (doctor, login, setup, sync --check) only reads the status
        # code, so old agents ignore the extra keys and new agents get the number
        # from a request they were already making.
        version = _server_version()
        return {"status": "ok", "server_version": version, "latest_agent_version": version}

    @app.get("/readyz")
    def readyz(response: Response) -> dict[str, str]:
        # Readiness (vs healthz liveness): DB reachable? Used by the compose/k8s probe.
        if store.ping():
            return {"status": "ready"}
        response.status_code = 503
        return {"status": "not ready"}

    @app.post("/v1/admin/orgs")
    def create_org(
        body: CreateOrg, op: Annotated[OperatorAction, Depends(provision)],
    ) -> dict[str, str]:
        with store.transaction() as db:
            store.create_org(body.org_id, body.name, db=db)
            op.allow(db, body.org_id)
        return {"created": body.org_id}

    @app.post("/v1/admin/teams")
    def create_team(
        body: CreateTeam, op: Annotated[OperatorAction, Depends(provision)],
    ) -> dict[str, str]:
        with op.transaction(body.org_id, body.team_id) as db:
            store.create_team(body.team_id, body.org_id, body.name, db=db)
        return {"created": body.team_id}

    @app.post("/v1/admin/tokens")
    def mint_token(
        body: MintToken, op: Annotated[OperatorAction, Depends(provision)],
    ) -> dict[str, str]:
        with store.transaction() as db:
            token = issue_team_token(
                config.jwt_secret, org_id=body.org_id, team_id=body.team_id, actor=body.actor,
                generation=store.project_generation(body.org_id, db=db),
            )
            op.allow(db, body.org_id, token)
        return {"token": token}

    @app.post("/v1/admin/invites")
    def create_invite(
        body: CreateInvite, op: Annotated[OperatorAction, Depends(provision)],
    ) -> dict[str, Any]:
        """Mint an onboarding invite the engineer redeems for a team token (so the token
        never travels in Slack). ``actor`` bound = single-engineer; ``actor`` null = open
        team invite (engineer supplies their email at redemption)."""
        code = secrets.token_urlsafe(8)
        expires = datetime.now(UTC) + timedelta(minutes=max(1, body.expires_minutes))
        with op.transaction(body.org_id, code) as db:
            store.create_invite(
                code, org_id=body.org_id, team_id=body.team_id, actor=body.actor,
                uses=max(1, body.uses), expires_at=expires, db=db,
            )
        return {"code": code, "expires_at": expires.isoformat(), "actor": body.actor}

    @app.post("/v1/enroll")
    def enroll(body: RedeemInvite) -> dict[str, str]:
        """Redeem an invite for a team token. UNAUTHENTICATED by design — the code IS the
        credential (validity + single-use bound). The engineer's `manthana setup` calls this."""
        invite = store.get_invite(body.code)
        if invite is None:
            raise HTTPException(status_code=400, detail="unknown invite code")
        actor = invite.actor or body.actor
        if not actor:
            raise HTTPException(status_code=400, detail="this invite needs your identity (actor)")
        # Atomic validity + single-use consume (guards expiry/exhaustion + races).
        if store.redeem_invite(body.code) is None:
            raise HTTPException(status_code=400, detail="invite expired or already used")
        token = issue_team_token(
            config.jwt_secret, org_id=invite.org_id, team_id=invite.team_id, actor=actor,
            generation=store.project_generation(invite.org_id),
        )
        return {"token": token, "actor": actor}

    @app.post("/v1/compactions")
    def ingest(
        body: IngestBody, claims: Annotated[TeamClaims, Depends(require_team)]
    ) -> dict[str, int]:
        # Validate (and require released) the WHOLE batch before persisting any,
        # so a bad item never leaves a partial commit.
        compactions = []
        for raw in body.compactions:
            try:
                compaction = CompactionAdapter.validate_python(raw)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=f"invalid compaction: {exc}") from exc
            if not compaction.released:
                raise HTTPException(
                    status_code=422, detail=f"compaction {compaction.id} is not released"
                )
            # The contributor identity is the AUTHENTICATED token, never the (untrusted)
            # payload — otherwise one engineer could submit compactions under several
            # forged actors and fake their way past the k-anonymity floor. Binding to
            # claims.actor makes the count reflect real distinct people.
            compaction.actor = claims.actor
            compactions.append(compaction)
        for compaction in compactions:
            store.ingest_compaction(compaction, org_id=claims.org_id, team_id=claims.team_id)
        return {"ingested": len(compactions)}

    @app.post("/v1/compactions/{compaction_id}/raw")
    def upload_raw(
        compaction_id: str, body: RawBody, claims: Annotated[TeamClaims, Depends(require_team)]
    ) -> dict[str, str]:
        # Tenant-scoped + released-only lookup; 404 (not 403) so cross-tenant
        # existence is not disclosed.
        if store.get_owned_compaction(compaction_id, claims.org_id, claims.team_id) is None:
            raise HTTPException(status_code=404, detail="unknown compaction")
        encoded = body.content.encode("utf-8")
        if len(encoded) > config.max_raw_bytes:
            raise HTTPException(status_code=413, detail="raw transcript too large")
        # Validate JSONL on the way in so the object store never holds un-parseable raw
        # (the founder drill path then never trips on a malformed line).
        for line in body.content.splitlines():
            if not line.strip():
                continue
            try:
                if not isinstance(json.loads(line), dict):
                    raise ValueError("each raw line must be a JSON object")
            except (json.JSONDecodeError, ValueError) as exc:
                raise HTTPException(status_code=422, detail=f"raw must be JSONL: {exc}") from exc
        key = f"{claims.org_id}/{claims.team_id}/{compaction_id}.jsonl"
        object_store.put(key, encoded)
        store.record_raw(compaction_id, claims.org_id, key)
        return {"object_key": key}

    @app.post("/v1/founder/query")
    def founder_query(
        body: FounderQueryBody,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        read_store = access.start_retrieval(body.org_id)
        allow_individual = privacy_open(body.org_id, read_store)
        result = run_query(
            read_store, config, org_id=body.org_id, query=body.query,
            provider=org_provider(body.org_id, read_store, access=access), source=body.source,
            allow_individual=allow_individual,
        )
        # ``individual`` is driven by allow_individual itself: whenever the query
        # could resolve to a named person, the audit row says so.
        with access.transaction(body.org_id, audit=False) as (db, _):
            store.record_founder_query(
                db=db,
                org_id=body.org_id,
                query=body.query,
                insufficient=result.insufficient_data,
                citations=result.citations,
                individual=allow_individual,
            )
        return {
            "filter": result.filter.model_dump(),
            "rollup": result.rollup.__dict__ if result.rollup else None,
            "narrative": result.narrative,
            "citations": result.citations,
            "insufficient_data": result.insufficient_data,
            "coverage": result.coverage.__dict__ if result.coverage else None,
        }

    @app.post("/v1/founder/ask")
    def founder_ask(
        body: AskBody,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        """Ask the org wiki. Answers from consolidated notes first, drilling into
        session digests only when the notes don't cover the question. No k-anon
        gate on this path (see ask.py / pages.py)."""
        read_store = access.start_retrieval(body.org_id)
        result = ask(
            read_store, config, org_id=body.org_id, query=body.query,
            provider=org_provider(body.org_id, read_store, access=access),
        )
        with access.transaction(body.org_id, audit=False) as (db, _):
            store.record_founder_query(
                db=db,
                org_id=body.org_id,
                query=body.query,
                insufficient=result.insufficient_data,
                citations=result.citations,
                individual=True,  # the wiki path can always name people
            )
        return {
            "filter": result.filter.model_dump(),
            "narrative": result.narrative,
            "note_citations": result.note_citations,
            "compaction_citations": result.compaction_citations,
            "insufficient_data": result.insufficient_data,
            "coverage": result.coverage_note(),
            "drilled": result.drilled,
        }

    @app.get("/v1/founder/topics")
    def founder_topics(
        org_id: str,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        read_store = access.start_retrieval(org_id)
        # Emergent topic clusters across the team. De-identified (>= floor
        # contributors, names dropped) unless the org waived anonymization.
        named = privacy_open(org_id, read_store)
        tops, cov = team_topics(read_store, config, org_id, named=named)
        with access.transaction(org_id, audit=False) as (db, _):
            store.record_founder_query(
                db=db,
                org_id=org_id, query="[topics]", insufficient=False, citations=[],
                individual=named,
            )
        return {
            "topics": [
                {
                    **t.deidentified(),
                    **(
                        {"contributors": sorted(t.contributors), "members": t.members}
                        if named
                        else {}
                    ),
                }
                for t in tops
            ],
            "coverage": {"matched": cov.matched, "used": cov.used, "truncated": cov.truncated},
        }

    @app.post("/v1/founder/thread")
    def founder_thread(
        body: FounderThreadBody,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        """The arc of one session across its released slices. Org-scoped: a founder
        token for another org gets 403. Named-ness follows the org's privacy mode."""
        read_store = access.start_retrieval(body.org_id)
        named = privacy_open(body.org_id, read_store)
        comps = thread(read_store, body.org_id, body.session_id)
        with access.transaction(body.org_id, audit=False) as (db, _):
            store.record_founder_query(
                db=db,
                org_id=body.org_id,
                query=f"[thread] {body.session_id}",
                insufficient=not comps,
                citations=[c.id for c in comps],
                individual=named,
            )
        return {
            "session_id": body.session_id,
            "arc": [
                {"id": c.id, "actor": c.actor if named else None, "project": c.project,
                 "intent": c.task_intent, "outcome": str(c.outcome)}
                for c in comps
            ],
        }

    @app.post("/v1/founder/drill")
    def founder_drill(
        body: FounderDrillBody,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        # Tier-2 raw drill-down, org-scoped + audited. Returns the released raw
        # transcript, which was already redacted at sync (redact_turn per turn).
        read_store = access.start_retrieval(body.org_id)
        key = read_store.get_raw_key(body.compaction_id, body.org_id)
        turns: list[Any] = []
        if key:
            access.check(body.org_id)
            blob = object_store.get(key)
            if blob:
                for line in blob.decode("utf-8", "replace").splitlines():
                    if not line.strip():
                        continue
                    try:  # tolerate a malformed line rather than 500 the caller
                        turns.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        named = privacy_open(body.org_id, read_store)
        with access.transaction(body.org_id, audit=False) as (db, _):
            store.record_founder_query(
                db=db,
                org_id=body.org_id,
                query=f"[drill] {body.compaction_id}",
                insufficient=not turns,
                citations=[body.compaction_id] if turns else [],
                individual=named,
            )
        return {"compaction_id": body.compaction_id, "turns": turns}

    @app.get("/v1/admin/audit")
    def audit(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        op.admit(org_id)
        rows = store.list_founder_audit(org_id)
        return {
            "entries": [
                {
                    "id": r.id,
                    "query": r.query,
                    "insufficient": r.insufficient,
                    "citation_count": r.citation_count,
                    "created_at": r.created_at,
                    "individual": bool(r.data.get("individual")),
                }
                for r in rows
            ]
        }

    @app.post("/v1/admin/founder-tokens")
    def mint_founder_token(
        body: FounderTokenBody, op: Annotated[OperatorAction, Depends(provision)]
    ) -> dict[str, str]:
        """Mint an org-scoped founder token (hosted onboarding: one per customer org).
        Grants that org's console/query/digest view — and only that org's."""
        with store.transaction() as db:
            token = issue_founder_token(
                config.jwt_secret, org_id=body.org_id,
                expires_days=max(1, body.expires_days),
                generation=store.project_generation(body.org_id, db=db),
            )
            op.allow(db, body.org_id, token)
        return {"token": token, "org_id": body.org_id}

    @app.post("/v1/engineer-tokens")
    def mint_engineer_token(
        body: EngineerTokenBody,
        access: Annotated[FounderAccess, Depends(founder_access)],
    ) -> dict[str, str]:
        """Mint a project engineer login. After activation a named founder must authorize it."""
        actor = body.actor.strip()
        if not actor:
            raise HTTPException(status_code=422, detail="actor is required")
        with access.transaction(body.org_id, action="members.manage", resource=actor) as (db, _):
            token = issue_engineer_token(
                config.jwt_secret, org_id=body.org_id, actor=actor,
                expires_days=max(1, body.expires_days),
                generation=store.project_generation(body.org_id, db=db),
            )
        return {"token": token, "org_id": body.org_id, "actor": actor}

    @app.post("/v1/founder/invites")
    def founder_create_invite(
        body: FounderInviteBody,
        access: Annotated[FounderAccess, Depends(founder_access)],
    ) -> dict[str, Any]:
        """Create a redeemable onboarding invite for this project.

        After activation this requires a named founder bearer. Operators create
        invites with X-Admin-Token at POST /v1/admin/invites.
        """
        team_id = (body.team_id or "").strip() or "core"
        code = secrets.token_urlsafe(8)
        expires = datetime.now(UTC) + timedelta(minutes=max(1, body.expires_minutes))
        with access.transaction(body.org_id, action="members.manage", resource=code) as (db, _):
            store.create_invite(
                code, org_id=body.org_id, team_id=team_id, actor=body.actor,
                uses=max(1, body.uses), expires_at=expires, db=db,
            )
        return {
            "code": code,
            "team_id": team_id,
            "actor": body.actor,
            "expires_at": expires.isoformat(),
        }

    @app.get("/v1/founder/invites")
    def founder_list_invites(
        org_id: str,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        """List the founder's own org's invites and their remaining uses/expiry."""
        access.admit(org_id)
        with access.transaction(org_id, audit=False) as (db, principal):
            hide_codes = principal.kind == "legacy" and foundation_phase(db) == "active"
            return {
                "invites": [
                    {
                        **({} if hide_codes else {"code": inv.code}),
                        "team_id": inv.team_id,
                        "actor": inv.actor,
                        "uses_left": inv.uses_left,
                        "expires_at": inv.expires_at,
                        "redeemed_at": inv.redeemed_at,
                    }
                    for inv in store.list_invites(org_id, db=db)
                ]
            }

    @app.post("/v1/founder/invites/revoke")
    def founder_revoke_invite(
        body: FounderRevokeInviteBody,
        access: Annotated[FounderAccess, Depends(founder_access)],
    ) -> dict[str, Any]:
        """Revoke an invite for this project. After activation this requires a named
        founder bearer. Unknown and foreign invite codes return 404."""
        with access.transaction(
            body.org_id, action="members.manage", resource=body.code
        ) as (db, _):
            if not store.revoke_invite(body.code, org_id=body.org_id, db=db):
                raise HTTPException(status_code=404, detail="no such invite in this org")
        return {"revoked": body.code}

    @app.get("/v1/founder/digest")
    def founder_digest(
        org_id: str,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
        since: str = "",
        until: str = "",
    ) -> dict[str, Any]:
        """The weekly digest, reachable with an org-scoped founder token (the
        /v1/admin/digest route below stays admin-only for compatibility)."""
        read_store = access.start_retrieval(org_id)
        result = build_weekly_digest(
            read_store, config, org_id=org_id,
            provider=org_provider(org_id, read_store, access=access),
            since=since or None, until=until or None,
        ).as_dict()
        with access.transaction(org_id, audit=False):
            return result

    @app.get("/v1/founder/audit")
    def founder_audit(
        org_id: str,
        access: Annotated[FounderAccess, Depends(founder_read_access)],
    ) -> dict[str, Any]:
        """The org's founder-query audit trail (same shape as /v1/admin/audit) —
        a founder can see who queried THEIR org.

        ``individual`` is true when the lookup could resolve to a named person:
        it mirrors the ``allow_individual`` the query ran with, which is exactly
        the org's privacy mode ('open' = named, 'k_anon' = de-identified). So the
        flag stays truthful now that named access is the founder's own."""
        access.admit(org_id)
        with access.transaction(org_id, audit=False) as (db, _):
            rows = store.list_founder_audit(org_id, db=db)
            return {
                "entries": [
                    {
                        "id": r.id,
                        "query": r.query,
                        "insufficient": r.insufficient,
                        "citation_count": r.citation_count,
                        "created_at": r.created_at,
                        "individual": bool(r.data.get("individual")),
                    }
                    for r in rows
                ]
            }

    @app.get("/v1/admin/usage")
    def llm_usage(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """Month-by-month server-side LLM usage for an org, plus its effective cap."""
        op.admit(org_id)
        override = store.get_org_quota(org_id)
        cap = override if override is not None else config.llm_monthly_cap_usd
        # Read spend from the same row MeteredProvider gates on, so this endpoint
        # can never disagree with the thing actually blocking the pass.
        spent = store.get_llm_usage(org_id, month_key()).est_cost_usd
        return {
            "org_id": org_id,
            "month": month_key(),
            "monthly_cap_usd": cap,
            "cap_is_override": override is not None,
            "spent_usd": round(spent, 6),
            # The whole point of this endpoint. A hit cap doesn't error anywhere a
            # human looks — it just stops enrichment, and the wiki fills with
            # unsummarised sessions that read as a bug. Say it plainly, here.
            "quota_blocked": cap > 0 and spent >= cap,
            # Which pass spent it — the question a stalled org actually asks.
            "purposes": {
                r.purpose: {
                    "calls": r.calls,
                    "input_tokens": r.input_tokens,
                    "output_tokens": r.output_tokens,
                    "est_cost_usd": round(r.est_cost_usd, 6),
                }
                for r in store.list_llm_usage_purposes(org_id, month_key())
            },
            "months": [
                {
                    "month": r.month,
                    "calls": r.calls,
                    "input_tokens": r.input_tokens,
                    "output_tokens": r.output_tokens,
                    "est_cost_usd": round(r.est_cost_usd, 6),
                }
                for r in store.list_llm_usage(org_id)
            ],
        }

    @app.get("/v1/admin/enrichment")
    def enrichment_status(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """Enrichment backlog for an org, and the digests that are stuck.

        A pending digest with neither a ``native_summary`` nor an uploaded raw
        transcript WAITS rather than burning a model call — this endpoint is how
        that state is observable, including the ones that aged out ("abandoned")
        and will never be retried.
        """
        op.admit(org_id)
        rows = store.list_enrichment_state(org_id)
        return {
            "org_id": org_id,
            "enabled": config.enable_enrichment,
            "model": config.enrich_model,
            "pending": store.count_pending_for_enrichment(org_id),
            "stuck": [
                {
                    "compaction_id": r.compaction_id,
                    "state": r.state,
                    "attempts": r.attempts,
                    "detail": r.detail,
                    "first_seen_at": r.first_seen_at,
                    "updated_at": r.updated_at,
                }
                for r in rows
            ],
        }

    @app.post("/v1/admin/enrichment/run")
    def enrichment_run(
        org_id: str, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """Run one enrichment pass for a single org now, instead of waiting for the
        background interval. Same bounded batch and same metering."""
        work = op.start_maintenance(org_id)
        stats = enrich_org(
            work,
            object_store,
            org_provider(org_id, work) if enrich_provider is None
            else MeteredProvider(
                enrich_provider, work, org_id,
                work.get_org_quota(org_id) or config.llm_monthly_cap_usd,
                purpose="enrich",
            ),
            config,
            org_id=org_id,
            limit=config.enrich_batch_per_org,
        )
        return stats.as_dict()

    @app.post("/v1/admin/enrichment/retry")
    def enrichment_retry(
        org_id: str,
        op: Annotated[OperatorAction, Depends(maintain)],
        limit: int = 200,
        include_without_input: bool = False,
    ) -> dict[str, Any]:
        """Un-abandon enrichment for digests that gave up waiting for input.

        Recovery for the backlog stranded by the old waiting-counts-as-attempt
        semantics: their raw may exist NOW even though it was late then. By
        default only digests that could actually enrich (raw uploaded or a
        native summary present, still pending) are reset, so the retry queue is
        never refilled with the same nothing that abandoned them. Bounded —
        un-abandoning re-enters the metered queue, and a big backlog should
        drain in deliberate slices against the org's cap.
        """
        with op.transaction(org_id) as db:
            ids = store.reset_abandoned_enrichment(
                org_id, only_with_input=not include_without_input,
                limit=min(max(1, limit), 500), db=db
            )
        return {"reset": len(ids), "ids": ids}

    def _monthly_projection(org_id: str, cost_per_token: float) -> dict[str, Any] | None:
        """Extrapolate both models' monthly cost from THIS org's real enrichment
        token volume this month — never from an invented session count.

        The candidate side uses the blended $/token MEASURED on the compare run
        just made (the price table has never heard of most OpenRouter ids, and
        guessing would put a fabricated number in front of a spending decision).
        The baseline side is the spend already recorded for purpose="enrich".
        Both are scaled by the same month-fraction, so an early-in-the-month run
        does not read as a tenfold saving.

        Returns None when there is nothing real to extrapolate from.
        """
        import calendar

        rows = [
            r
            for r in store.list_llm_usage_purposes(org_id, month_key())
            if r.purpose == "enrich"
        ]
        if not rows or cost_per_token <= 0:
            return None
        tokens = sum(r.input_tokens + r.output_tokens for r in rows)
        spent = sum(r.est_cost_usd for r in rows)
        if tokens <= 0:
            return None
        now = datetime.now(UTC)
        days_in_month = calendar.monthrange(now.year, now.month)[1]
        scale = days_in_month / max(1, now.day)
        return {
            "month": month_key(),
            "basis": "purpose=enrich tokens month-to-date, scaled to a full month",
            "enrich_tokens_mtd": tokens,
            "baseline_spend_mtd_usd": round(spent, 6),
            "baseline_monthly_usd": round(spent * scale, 4),
            "candidate_monthly_usd": round(tokens * cost_per_token * scale, 4),
        }

    @app.post("/v1/admin/enrichment/compare")
    def enrichment_compare(
        body: CompareEnrichmentBody, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """DRY RUN a candidate enrichment model against the stored (production)
        output for the same real sessions. Writes NOTHING.

        The candidate provider is built from a COPY of the server config —
        mutating the live config to run an experiment would silently re-point the
        background enrichment loop at an unvetted model, which is exactly the
        accident this endpoint exists to prevent.

        It is metered like every other pass (purpose="compare"): these are real
        paid calls, so the org's monthly cap must be able to stop them —
        QuotaExceededError surfaces as the usual 429.
        """
        candidate_provider = body.provider or config.llm_provider
        try:
            candidate_config = dc_replace(
                config, llm_provider=candidate_provider, enrich_model=body.model
            )
        except ValueError as exc:  # unknown provider name → the caller's mistake
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        work = op.start_maintenance(body.org_id)
        cap = work.get_org_quota(body.org_id)
        items = compare_enrichment(
            work,
            object_store,
            config,
            body.org_id,
            provider=MeteredProvider(
                make_enrich_provider(candidate_config),
                work,
                body.org_id,
                cap if cap is not None else config.llm_monthly_cap_usd,
                purpose="compare",
            ),
            candidate_label=body.model,
            limit=body.limit,
            ids=body.ids,
        )
        summary = summarize(items)
        return {
            "org_id": body.org_id,
            "baseline_model": config.enrich_model,
            "baseline_provider": config.llm_provider,
            "candidate_model": body.model,
            "candidate_provider": candidate_provider,
            "max_items": MAX_ITEMS,
            "summary": summary,
            "monthly_projection": _monthly_projection(
                body.org_id, float(summary["cost_per_token"])
            ),
            "items": [i.as_dict() for i in items],
        }

    @app.get("/v1/admin/consolidation")
    def consolidation_status(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """Consolidation backlog for an org: what's waiting to become notes, what
        got stuck, and the current note counts by status."""
        op.admit(org_id)
        notes = store.query_notes(org_id, exclude_superseded=False)
        by_status: dict[str, int] = {}
        for n in notes:
            by_status[str(n.status)] = by_status.get(str(n.status), 0) + 1
        return {
            "org_id": org_id,
            "enabled": config.enable_consolidation,
            "model": config.consolidate_model,
            "unconsolidated": store.count_unconsolidated(org_id),
            "notes": by_status,
            "stuck": [
                {
                    "compaction_id": r.compaction_id,
                    "state": r.state,
                    "attempts": r.attempts,
                    "detail": r.detail,
                    "updated_at": r.updated_at,
                }
                for r in store.list_consolidation_state(org_id)
                if r.state != "done"
            ],
        }

    @app.post("/v1/admin/consolidation/run")
    def consolidation_run(
        org_id: str, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """Run one consolidation pass for a single org now, instead of waiting for
        the background interval. Same bounded batch and same metering."""
        work = op.start_maintenance(org_id)
        inner = consolidate_provider if consolidate_provider is not None else provider
        stats = consolidate_org(
            work,
            MeteredProvider(
                inner, work, org_id,
                work.get_org_quota(org_id) or config.llm_monthly_cap_usd,
                purpose="consolidate",
            ),
            config,
            org_id=org_id,
            limit=config.consolidate_batch_per_org,
        )
        return stats.as_dict()

    @app.get("/v1/admin/overview")
    def overview_status(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """Why each project does or does not have an article.

        The third of the three background passes to become observable, and the
        one that needed it most: enrichment and consolidation are keyed on rows
        that exist, so a backlog is countable. An overview is keyed on a project
        — a STRING with no row of its own — so "no article" and "never even
        looked at" are indistinguishable from outside. Answering it once cost an
        hour of reading `skipped_unchanged` counts out of CloudWatch.

        ``never_attempted`` is therefore a first-class state here rather than an
        absence: it is what a project looks like before its first pass, and it is
        also what a project looks like when the pass is silently skipping it.
        """
        op.admit(org_id)
        described = {
            n.scope.removeprefix("project:")
            for n in store.query_notes(
                org_id, kind=str(NoteKind.project_overview), exclude_superseded=True
            )
        }
        state = store.overview_state(org_id)
        projects = [
            {
                "project": p,
                "has_article": p in described,
                "state": state[p].state if p in state else "never_attempted",
                "attempts": state[p].attempts if p in state else 0,
                "detail": state[p].detail if p in state else "",
                "updated_at": state[p].updated_at if p in state else "",
            }
            for p in store.list_projects(org_id)
        ]
        return {
            "org_id": org_id,
            "enabled": config.enable_project_overview,
            "model": config.consolidate_model,  # the pass shares the bulk tier
            "interval_seconds": config.overview_interval_seconds,
            "min_sessions": config.overview_min_sessions,
            "projects": len(projects),
            "described": sum(1 for p in projects if p["has_article"]),
            # The question the endpoint exists to answer: these will NEVER get an
            # article until new sessions land or an operator calls /retry, and
            # nothing else in the system says so.
            "never_retried": [
                p["project"]
                for p in projects
                if p["state"] in ("insufficient", "abandoned")
            ],
            "detail": projects,
        }

    @app.post("/v1/admin/overview/run")
    def overview_run(
        org_id: str, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """Run one overview pass for a single org now, instead of waiting out the
        hour-long interval. Same bounds, same metering, same skip rules — so a
        project the background pass would skip is skipped here too."""
        work = op.start_maintenance(org_id)
        inner = overview_provider if overview_provider is not None else provider
        stats = refresh_org_overviews(
            work,
            MeteredProvider(
                inner, work, org_id,
                work.get_org_quota(org_id) or config.llm_monthly_cap_usd,
                purpose="overview",
            ),
            config,
            org_id=org_id,
            limit=config.overview_max_per_pass,
        )
        return stats.as_dict()

    @app.post("/v1/admin/overview/retry")
    def overview_retry(
        org_id: str, project: str, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """Put one project back in the queue by forgetting what the pass decided.

        The escape hatch for ``insufficient`` and ``abandoned``. Both record the
        contributors hash, so the pass skips the project until new sessions
        change it — correct when the verdict was about the work, useless when it
        was about a bad model call or a prompt that has since improved. Scoped to
        one project on purpose: clearing an org wholesale would re-price every
        description it already paid for.
        """
        with op.transaction(org_id, project) as db:
            cleared = store.clear_overview_state(org_id, project, db=db)
        return {
            "org_id": org_id,
            "project": project,
            "cleared": cleared,
        }

    @app.post("/v1/admin/purge")
    def purge_compactions(
        body: PurgeBody, op: Annotated[OperatorAction, Depends(purge_access)]
    ) -> dict[str, Any]:
        """Purge compactions for an org — DRY RUN unless ``confirm`` is true.

        Admin-only, always audited, and refuses an unfiltered request. The dry run
        returns the count plus a sample of what WOULD be deleted so the operator
        can eyeball it before committing; ``confirm=true`` then deletes the rows,
        their raw object-store blobs, and their cached embedding vectors together.
        """
        if body.source is not None and body.source not in ("pending", "full", "claude_summary"):
            raise HTTPException(
                status_code=422,
                detail="source must be 'pending', 'full', or 'claude_summary'",
            )
        selector = PurgeSelector(
            source=body.source,
            contains=body.contains,
            self_generated=body.self_generated,
            structural_junk=body.structural_junk,
        )
        # Reject an unfiltered request up front — it is a bad request (422), not a
        # downstream failure, and checking here keeps it distinguishable from the
        # blob-failure case below.
        if selector.is_empty():
            raise HTTPException(
                status_code=422,
                detail=(
                    "refusing an unfiltered purge — set source, contains, "
                    "self_generated, or structural_junk"
                ),
            )
        work = op.start_maintenance(body.org_id)
        report = purge(
            work, object_store, org_id=body.org_id, selector=selector,
            confirm=body.confirm, actor="admin",
        )
        if report.error:
            # Only reachable on an object-store failure, in which case NOTHING was
            # deleted — surface it rather than reporting a success the operator
            # cannot verify.
            raise HTTPException(status_code=502, detail=report.error)
        return report.as_dict()

    @app.post("/v1/admin/delete-org")
    def delete_org_endpoint(
        body: DeleteOrgBody, op: Annotated[OperatorAction, Depends(purge_access)]
    ) -> dict[str, Any]:
        """Delete an entire tenant — DRY RUN unless ``confirm`` is true.

        Admin-only and always audited. The dry run returns per-table row counts so
        the operator can see the size of what they are about to destroy; a repeat
        with ``confirm=true`` then removes the org, its people, sessions, notes,
        invites, identities, and raw blobs together.

        Deliberately not a DELETE verb on a resource path: this removes far more
        than the org row, and a POST that must carry ``confirm`` in a body is much
        harder to fire by accident than a URL someone can curl from history.
        """
        op.admit(body.org_id)
        report = delete_org_tenant(
            store, object_store, org_id=body.org_id, confirm=body.confirm, actor="admin",
            grant_ref=op.principal.grant_ref,
        )
        if not report.found:
            raise HTTPException(status_code=404, detail=report.error)
        if report.error:
            # Only reachable on an object-store failure, in which case NOTHING was
            # deleted — surface it rather than reporting a success that isn't one.
            raise HTTPException(status_code=502, detail=report.error)
        return report.as_dict()

    @app.get("/v1/admin/purge-audit")
    def purge_audit(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """The org's purge audit trail — dry runs and confirmed deletes alike."""
        with store.transaction() as db:
            if not store.is_project_retired(org_id, db=db):
                op.allow(db, org_id)
        return {
            "entries": [
                {
                    "id": r.id,
                    "dry_run": r.dry_run,
                    "matched": r.matched,
                    "deleted": r.deleted,
                    "created_at": r.created_at,
                    "selector": r.data.get("selector"),
                    "actor": r.data.get("actor"),
                    "error": r.data.get("error"),
                }
                for r in store.list_purge_audit(org_id)
            ]
        }

    @app.put("/v1/admin/orgs/{org_id}/privacy")
    def set_privacy(
        org_id: str, body: SetPrivacyBody, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, str]:
        """Set an org's privacy posture: 'open' (named, per-individual) or 'k_anon'."""
        if body.mode not in ("open", "k_anon"):
            raise HTTPException(status_code=422, detail="mode must be 'open' or 'k_anon'")
        with op.transaction(org_id) as db:
            store.set_org_privacy(org_id, body.mode, db=db)
        return {"org_id": org_id, "mode": body.mode}

    @app.put("/v1/admin/orgs/{org_id}/quota")
    def set_quota(
        org_id: str, body: SetQuotaBody, op: Annotated[OperatorAction, Depends(maintain)]
    ) -> dict[str, Any]:
        """Set (or clear, with null) the org's monthly LLM budget override."""
        if body.monthly_cap_usd is not None and body.monthly_cap_usd < 0:
            raise HTTPException(status_code=422, detail="monthly_cap_usd must be >= 0")
        with op.transaction(org_id) as db:
            store.set_org_quota(org_id, body.monthly_cap_usd, db=db)
        return {"org_id": org_id, "monthly_cap_usd": body.monthly_cap_usd}

    @app.post("/v1/admin/revoke-token")
    def revoke_token(
        body: RevokeTokenBody, op: Annotated[OperatorAction, Depends(provision)]
    ) -> dict[str, Any]:
        """Kill one JWT without rotating the shared secret (which would log out
        every engineer, agent, and founder at once). The token is stored ONLY as a
        hash; its claims are decoded for the audit record when it still parses, but
        revocation works even for a garbled or expired token. Idempotent.
        """
        token = body.token.strip()
        if not token:
            raise HTTPException(status_code=422, detail="token is required")
        # Expired grants retain their signed audit attribution, but revocation of
        # an expired session still targets only the exact credential supplied.
        expired = False
        try:
            payload = verify_project_token(config.jwt_secret, token)
        except ExpiredProjectCredential as exc:
            payload = exc.claims
            expired = True
        except AuthError:
            payload = {}
        scope = payload.get("scope")
        if scope == "user":
            try:
                user_session_claims(payload)
            except AuthError:
                scope = None
        org = payload.get("org") if scope else None
        actor = payload.get("sub") if scope in {"engineer", "agent", "user"} else None
        expires = None
        if "exp" in payload:
            try:
                expires = datetime.fromtimestamp(payload["exp"], tz=UTC).isoformat()
            except (OverflowError, OSError, ValueError):
                pass
        with store.transaction() as db:
            fp = store.revoke_token(
                token, reason=body.reason, revoked_by=f"admin:{op.principal.grant_ref}",
                actor=actor, org_id=org, scope=scope, expires_at=expires,
                exact_only=expired or scope is None, db=db,
            )
            # A malformed grant has only the global blocklist record. Never attach
            # a retired generation's revocation to its replacement project.
            if org and matches_project_generation(db, org, payload.get("generation")):
                op.allow(db, org, token)
        return {"revoked": True, "fingerprint": fp, "scope": scope, "org_id": org}

    @app.get("/v1/admin/revoked-tokens")
    def revoked_tokens(_: Annotated[OperatorAction, Depends(inspect)]) -> dict[str, Any]:
        """The revocation audit log — hashes and best-effort provenance, never tokens."""
        return {
            "revoked": [
                {
                    "fingerprint": r.token_hash,
                    "revoked_at": r.revoked_at,
                    "reason": r.reason,
                    "scope": r.scope,
                    "org_id": r.org_id,
                    "actor": r.actor,
                    "expires_at": r.expires_at,
                }
                for r in store.list_revoked_tokens()
            ]
        }

    @app.get("/v1/admin/router-analysis")
    def router_analysis(
        org_id: str, op: Annotated[OperatorAction, Depends(inspect)]
    ) -> dict[str, Any]:
        """Counterfactual cost: what released sessions would cost on cheaper tiers, with
        an estimated saving from routing the low-risk ones one tier down."""
        op.admit(org_id)
        return analyze_counterfactual_costs(store, org_id).as_dict()

    @app.get("/v1/admin/digest")
    def weekly_digest(
        org_id: str,
        op: Annotated[OperatorAction, Depends(inspect)],
        since: str = "",
        until: str = "",
    ) -> dict[str, Any]:
        """Founder weekly digest (last 7 days by default) composed from the founder-query
        pipeline; k-anon-insufficient sections are omitted."""
        work = op.start_maintenance(org_id)
        return build_weekly_digest(
            work, config, org_id=org_id, provider=org_provider(org_id, work),
            since=since or None, until=until or None,
        ).as_dict()

    @app.post("/v1/admin/mine-skills")
    def mine_skills(
        body: MineSkillsBody, op: Annotated[OperatorAction, Depends(mine)]
    ) -> dict[str, Any]:
        """Cross-engineer org mining over released compactions. k-anonymized
        (>=K_ANON_FLOOR distinct contributors; names dropped). Proposals are enqueued
        for human approval (the action-queue seam) rather than applied.

        BOUNDED: one run covers the last ``mine_window_days`` of released sessions,
        newest first, capped at ``mine_max_items`` — and the response reports that
        coverage so a capped run is never mistaken for a complete one. This endpoint
        stays synchronous (scripted callers want the result, and quota exhaustion must
        still surface as 429); the console's button runs the same work in the
        background, since a browser sits behind a gateway timeout."""
        work = op.start_maintenance(body.org_id)
        run = run_mining(work, config, body.org_id, provider=org_provider(body.org_id, work))
        if run.state == QUOTA:
            raise HTTPException(status_code=429, detail=run.detail)
        if run.state == FAILED:
            raise HTTPException(status_code=500, detail=run.detail)
        return {"proposals": run.proposals, "queued": run.queued, "coverage": run.as_dict()}

    # One mining registry for BOTH consoles. Two would mean a run started in one is
    # invisible to the other, so the don't-stack-runs guard would not span them and
    # a founder with both open could pay twice for the same corpus.
    mine_runs = MineRunRegistry()
    # Registered BEFORE mount_ui, deliberately: Starlette matches routes in order,
    # so these win for the paths they claim while everything else mount_ui provides
    # — the login redirect, logout, and the old write POSTs — keeps working. The
    # wiki could do a clean either/or because mount_wiki_ui is only pages; the
    # console's module is a mix, and this is how one surface stays live at a time
    # without splitting it.
    if config.retire_html_console:
        mount_retired_console(app)
    mount_ui(
        app, config, store, provider, object_store,
        provider_for=org_provider, mine_runs=mine_runs,
    )
    # The wiki console shares mount_ui's cookie session (path='/ui'), so it must
    # be mounted on the same app and under the same path prefix. Exactly one of
    # these is mounted: once the Next.js client is being served in front of this
    # process, the HTML wiki is retired to redirects (see config.retire_html_wiki
    # — off by default, because the client is a separate deployable).
    if config.retire_html_wiki:
        mount_retired_wiki(app)
    else:
        mount_wiki_ui(app, config, store, provider, provider_for=org_provider)
    # JSON twin of the wiki for the browser client. Same cookie, same /ui prefix
    # (the cookie is path-scoped there), same teach functions — a transport, not
    # a second product.
    mount_wiki_api(app, config, store, provider, provider_for=org_provider)
    # The console's read API. Free to call — every path here is a database
    # read, an embedding lookup, or arithmetic; nothing reaches a model.
    mount_console_api(app, config, store)
    # The writes and the three paths that spend money. Separate mount, same
    # module: the cost boundary is real, and it is what let the reads ship first.
    mount_console_write_api(
        app, config, store, provider, provider_for=org_provider, mine_runs=mine_runs
    )
    mount_project_api(app, config, store)
    # Self-serve onboarding. Mounted last and only when enabled, so a self-hosted
    # deploy exposes no signup surface at all and onboarding stays operator-driven.
    if config.enable_self_serve_signup:
        mount_signup(app, config, store)
        # JSON twin for the React pages. Same flag, same lifetime: the client
        # routes are useless without it and it is meaningless without them.
        mount_signup_api(app, config, store)
    if mcp_asgi is not None:
        app.mount("/mcp", mcp_asgi)
    return app


def build_default_app() -> FastAPI:
    """App wired from environment config (uvicorn entry point)."""
    config = ServerConfig.from_env()
    try:
        store = ServerStore.open(config.db_url)
    except SchemaMismatch:
        raise
    except Exception:
        # URL parsing and driver errors can both contain database credentials.
        raise RuntimeError(
            "Cannot open database. Check database configuration and connectivity."
        ) from None
    object_store = make_object_store(config)
    # Founder-narrative provider: mock by default; real Anthropic model when the
    # org sets MANTHANA_SERVER_LLM=anthropic + ANTHROPIC_API_KEY (arch §9).
    provider = make_provider(config)
    return _create_app(config, store, object_store, provider)


__all__ = ["create_app", "build_default_app"]
