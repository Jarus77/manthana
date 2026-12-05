"""Founder MCP gateway — navigable, read-only tools over ONE org's sessions.

Server-side analogue of the agent's ``mcp_server.py``: a founder connects their own
Claude Code (Version A — their harness does the reasoning) and drives
retrieval/drill-down through these tools instead of us pre-baking answers. The tools
mirror local-disk exploration (list / search / grep / read / drill) so the agent
navigates the full corpus exactly as it would local files — no accuracy drop, only
per-call latency (spec: manthana-founder-mcp.md).

The bodies here are pure + org-scoped + unit-testable. The thin ``build_*`` layer adds
the MCP/HTTP transport, founder-token auth (token → org), and audit — it degrades to
an install hint until the ``mcp`` extra is present.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import contextvars
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial, wraps
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from fastapi import HTTPException
from manthana.skills.embed import Embedder, default_embedder
from starlette.concurrency import run_in_threadpool

from .founder import _index_and_rank
from .founder import thread as _thread
from .permissions import FounderAccess

if TYPE_CHECKING:
    from .config import ServerConfig
    from .storage import ObjectStore
    from .store import ServerStore

# The authenticated org for the in-flight MCP request, set by the auth wrapper at the
# transport edge and read by the tools. Defense-in-depth: a tool with no org in context
# fails closed rather than reading anything.
_current_org: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "manthana_mcp_org", default=None
)


_current_access: contextvars.ContextVar[FounderAccess | None] = contextvars.ContextVar(
    "manthana_mcp_access", default=None
)


@dataclass(frozen=True)
class _ToolAccess:
    org: str
    store: ServerStore
    check: Callable[[], str]


@contextmanager
def _require_org(store: ServerStore, tool: str, detail: str = "") -> Iterator[_ToolAccess]:
    org = _current_org.get()
    access = _current_access.get()
    if not org or access is None:
        raise RuntimeError("no authenticated org in MCP request context")
    # SDK dispatch may run after admission. Check again before retrieval and at
    # publication, without holding locks across object storage or embedding calls.
    access = replace(access, route=tool)
    with access.transaction(org) as (db, _):
        access.store.record_founder_query(org_id=org, query=f"[mcp] {tool} {detail}"[:500],
                                          insufficient=False, citations=[], db=db)
    scoped = store.with_read_session(partial(access.read_session, org))
    check = partial(access.check, org)
    yield _ToolAccess(org, scoped, check)
    check()


INSTALL_HINT = "MCP SDK not installed — run: uv sync --extra mcp"
TOOLS = [
    "list_sessions", "search", "grep", "read_session",
    "read_raw", "thread", "list_projects", "list_engineers",
]

# Bound the grep sweep so one call can't scan an unbounded corpus (each session is
# an object-store fetch). Surfaced in the result so truncation is never silent.
_GREP_MAX_SESSIONS = 500
_GREP_MAX_HITS = 50


def unavailable_reason() -> str:
    """Why the gateway cannot be built, in words an operator can act on. '' when it can.

    Two DIFFERENT failures used to collapse into one message. A bare
    ``except Exception`` around the import meant "package absent" and "package
    present but incompatible" both reported as the extra being missing — so when
    mcp 2.0.0 dropped ``mcp.server.fastmcp``, a production container refused to
    start telling the operator to install something that was already installed.
    Distinguishing them is the whole point of this function.
    """
    try:
        import mcp  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return "the 'mcp' extra is not installed — install: uv sync --extra mcp"
    try:
        import mcp.server.fastmcp  # type: ignore[import-not-found]  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - any breakage here is a version mismatch
        return (
            f"the installed mcp package cannot provide mcp.server.fastmcp ({exc}). "
            "This gateway targets mcp 1.x; 2.0 removed that module. "
            "Pin mcp<2, or port the gateway to the 2.x API."
        )
    return ""


def available() -> bool:
    return not unavailable_reason()


def _brief(c: Any) -> dict[str, Any]:
    """A one-line session summary (the 'ls' row) — enough to decide whether to drill."""
    return {
        "id": c.id,
        "session_id": c.session_id,
        "engineer": c.actor,
        "project": c.project,
        "outcome": str(c.outcome),
        "started_at": str(c.started_at),
        "intent": c.task_intent,
    }


# ── tool bodies (pure, org-scoped, testable) ────────────────────────────────
def tool_list_sessions(
    store: ServerStore,
    org_id: str,
    *,
    project: str | None = None,
    engineer: str | None = None,
    outcome: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Browse the org's sessions (newest first), optionally filtered — the 'ls/glob'."""
    comps = store.query_compactions(
        org_id=org_id, project=project, actor=engineer, outcome=outcome,
        since=since, until=until, limit=limit,
    )
    return [_brief(c) for c in comps]


def tool_read_session(store: ServerStore, org_id: str, compaction_id: str) -> dict[str, Any] | None:
    """The full structured digest of one session — 'read the summary'."""
    c = store.get_compaction(compaction_id, org_id)
    return c.model_dump(mode="json") if c is not None else None


def tool_search(
    store: ServerStore, org_id: str, query: str, *, k: int = 20, embedder: Embedder | None = None
) -> dict[str, Any]:
    """Semantic + keyword ranking across the org's sessions — 'grep by meaning'. A
    starting point for drill-down, never the final answer (coverage is reported so the
    agent knows how much of the corpus it has seen)."""
    comps = store.query_compactions(org_id=org_id, limit=100_000)
    top, coverage = _index_and_rank(store, org_id, query, comps, embedder or default_embedder(), k)
    return {
        "results": [_brief(c) for c in top],
        "coverage": coverage.note() if coverage else None,
    }


def _raw_blob(
    store: ServerStore, object_store: ObjectStore, org_id: str, compaction_id: str,
    before_fetch: Callable[[], object] | None,
) -> bytes | None:
    key = store.get_raw_key(compaction_id, org_id)
    if not key:
        return None
    if before_fetch is not None:
        before_fetch()
    return object_store.get(key)


def tool_read_raw(
    store: ServerStore,
    object_store: ObjectStore,
    org_id: str,
    compaction_id: str,
    *,
    start: int = 0,
    end: int | None = None,
    before_fetch: Callable[[], object] | None = None,
) -> list[dict[str, Any]]:
    """The redacted raw turns behind a session (paginated) — 'read the file'. Ground
    truth the agent drills to when a summary is thin. Empty if no raw was synced."""
    blob = _raw_blob(store, object_store, org_id, compaction_id, before_fetch)
    if not blob:
        return []
    turns: list[dict[str, Any]] = []
    for line in blob.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            turns.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # tolerate a malformed line rather than fail the whole drill
    return turns[start:end]


def tool_grep(
    store: ServerStore,
    object_store: ObjectStore,
    org_id: str,
    pattern: str,
    *,
    max_hits: int = _GREP_MAX_HITS,
    max_sessions: int = _GREP_MAX_SESSIONS,
    before_fetch: Callable[[], object] | None = None,
) -> dict[str, Any]:
    """Literal/regex search across the org's raw turns — the 'grep' for when semantic
    search isn't precise enough. Bounded sweep; ``truncated`` flags a hit/scan cap so
    a partial result is never mistaken for 'no more matches'."""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        return {"error": f"invalid pattern: {exc}", "hits": [], "truncated": False}
    hits: list[dict[str, Any]] = []
    comps = store.query_compactions(org_id=org_id, limit=max_sessions)
    scanned = 0
    for c in comps:
        blob = _raw_blob(store, object_store, org_id, c.id, before_fetch)
        if not blob:
            continue
        scanned += 1
        for line_no, line in enumerate(blob.decode("utf-8", "replace").splitlines()):
            if rx.search(line):
                hits.append({
                    "compaction_id": c.id, "session_id": c.session_id,
                    "engineer": c.actor, "line_no": line_no, "text": line[:500],
                })
                if len(hits) >= max_hits:
                    return {"hits": hits, "truncated": True, "scanned_sessions": scanned}
    return {
        "hits": hits,
        "truncated": len(comps) >= max_sessions,
        "scanned_sessions": scanned,
    }


def tool_thread(store: ServerStore, org_id: str, session_id: str) -> list[dict[str, Any]]:
    """The arc of one transcript across its resumed slices — 'follow the thread'."""
    return [_brief(c) for c in _thread(store, org_id, session_id)]


def tool_list_projects(store: ServerStore, org_id: str) -> list[str]:
    """The org's project slugs — orientation before a targeted query."""
    return store.list_projects(org_id)


def tool_list_engineers(store: ServerStore, org_id: str) -> list[dict[str, Any]]:
    """The org's contributors (id + display name) — who to filter/ask about."""
    return [
        {"id": a.id, "name": a.display_name or a.id.split("@")[0]}
        for a in store.list_actors(org_id)
    ]


_P = ParamSpec("_P")
_R = TypeVar("_R")


def _worker_tool(fn: Callable[_P, _R]) -> Callable[_P, Awaitable[_R]]:
    """FastMCP runs sync tools inline. Offload the whole call with its request context."""
    @wraps(fn)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        return await run_in_threadpool(fn, *args, **kwargs)

    return run


def build_founder_mcp(
    store: ServerStore, object_store: ObjectStore, config: ServerConfig
) -> Any:  # pragma: no cover - SDK/ASGI transport wiring (verified via live MCP client)
    """A FastMCP server exposing the tools above, scoped per-request to the founder
    token's org. Returns the FastMCP instance; the caller mounts
    ``streamable_http_app()`` (wrapped by ``founder_mcp_asgi``) and runs its
    session-manager lifespan. Import-guarded — call only when ``available()``."""
    from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
    from mcp.server.transport_security import (  # type: ignore[import-not-found]
        TransportSecuritySettings,
    )

    # DNS-rebinding protection validates the Host header. Behind the ALB the public
    # host is the deploy's own domain; allow it (+ localhost for local runs/tests).
    # config.mcp_allowed_hosts is comma-separated; "*" disables the check.
    hosts = [h.strip() for h in (config.mcp_allowed_hosts or "").split(",") if h.strip()]
    security = (
        TransportSecuritySettings(enable_dns_rebinding_protection=False)
        if "*" in hosts
        else TransportSecuritySettings(
            allowed_hosts=hosts or ["localhost", "127.0.0.1", "testserver"],
            allowed_origins=["*"],
        )
    )
    # streamable_http_path="/" so, mounted at "/mcp", the endpoint is a clean
    # https://<host>/mcp (not /mcp/mcp). stateless_http: no server-side session state,
    # so any task can serve any request (fits horizontal ECS scaling).
    server = FastMCP(
        "manthana-founder", stateless_http=True, streamable_http_path="/",
        transport_security=security,
    )

    @server.tool()
    @_worker_tool
    def list_sessions(
        project: str | None = None, engineer: str | None = None, outcome: str | None = None,
        since: str | None = None, until: str | None = None, limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Browse this org's engineering sessions (newest first), optionally filtered by
        project / engineer / outcome / date. The 'ls' — start here to orient."""
        with _require_org(store, "list_sessions") as access:
            return tool_list_sessions(
                access.store, access.org, project=project, engineer=engineer, outcome=outcome,
                since=since, until=until, limit=limit,
            )

    @server.tool()
    @_worker_tool
    def search(query: str, k: int = 20) -> dict[str, Any]:
        """Rank this org's sessions by relevance to a question (meaning + keywords).
        A starting point for drill-down; check `coverage` to see how much was searched."""
        with _require_org(store, "search", query) as access:
            return tool_search(access.store, access.org, query, k=k)

    @server.tool()
    @_worker_tool
    def grep(pattern: str, max_hits: int = 50) -> dict[str, Any]:
        """Exact/regex search across the raw session turns — use when `search` isn't
        precise enough. Returns matching lines with their session; `truncated` flags a cap."""
        with _require_org(store, "grep", pattern) as access:
            return tool_grep(
                access.store, object_store, access.org, pattern,
                max_hits=max_hits, before_fetch=access.check,
            )

    @server.tool()
    @_worker_tool
    def read_session(compaction_id: str) -> dict[str, Any] | None:
        """The full structured digest of one session (intent, approach, outcome,
        friction, files, tokens). 'Read the summary.'"""
        with _require_org(store, "read_session", compaction_id) as access:
            return tool_read_session(access.store, access.org, compaction_id)

    @server.tool()
    @_worker_tool
    def read_raw(
        compaction_id: str, start: int = 0, end: int | None = None
    ) -> list[dict[str, Any]]:
        """The raw turns behind a session (paginated) — ground truth to drill into when
        the digest is thin. Secrets are already scrubbed."""
        with _require_org(store, "read_raw", compaction_id) as access:
            return tool_read_raw(
                access.store, object_store, access.org, compaction_id,
                start=start, end=end, before_fetch=access.check,
            )

    @server.tool()
    @_worker_tool
    def thread(session_id: str) -> list[dict[str, Any]]:
        """The arc of one session across its resumed slices."""
        with _require_org(store, "thread", session_id) as access:
            return tool_thread(access.store, access.org, session_id)

    @server.tool()
    @_worker_tool
    def list_projects() -> list[str]:
        """The org's project slugs — orientation before a targeted query."""
        with _require_org(store, "list_projects") as access:
            return tool_list_projects(access.store, access.org)

    @server.tool()
    @_worker_tool
    def list_engineers() -> list[dict[str, Any]]:
        """The org's engineers (id + name) — who to filter or ask about."""
        with _require_org(store, "list_engineers") as access:
            return tool_list_engineers(access.store, access.org)

    return server


def founder_mcp_asgi(
    server: Any, config: ServerConfig, store: ServerStore
) -> Any:
    """Authenticate every HTTP request independently on the stateless transport."""
    from starlette.datastructures import Headers
    from starlette.responses import JSONResponse

    inner = server.streamable_http_app()

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await inner(scope, receive, send)
            return
        headers = Headers(scope=scope)
        credentials = headers.getlist("authorization")
        try:
            if len(credentials) != 1 or "x-admin-token" in headers:
                raise HTTPException(401, "One founder bearer token required")
            scheme, _, token = credentials[0].partition(" ")
            if scheme.lower() != "bearer":
                raise HTTPException(401, "Founder bearer token required")
            access = FounderAccess(store, config, token.strip(), "mcp", "mcp")
            org = await run_in_threadpool(access.check, None)
        except HTTPException as exc:
            await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(
                scope, receive, send
            )
            return
        reset_org = _current_org.set(org)
        reset_access = _current_access.set(access)
        try:
            await inner(scope, receive, send)
        finally:
            _current_access.reset(reset_access)
            _current_org.reset(reset_org)

    return app


__all__ = [
    "available",
    "build_founder_mcp",
    "founder_mcp_asgi",
    "INSTALL_HINT",
    "TOOLS",
    "tool_list_sessions",
    "tool_read_session",
    "tool_search",
    "tool_read_raw",
    "tool_grep",
    "tool_thread",
    "tool_list_projects",
    "tool_list_engineers",
]
