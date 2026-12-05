"""Public-internet hardening: rate limits, request size cap, security headers.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import asyncio
import logging
import socket

import httpx
import uvicorn
from fastapi.testclient import TestClient
from manthana.server import ServerConfig, ServerStore, create_app
from manthana.server.hardening import RATE_LIMITS, SlidingWindowLimiter
from manthana.server.llm import ScriptedProvider
from manthana.server.storage import InMemoryObjectStore


def _make(**config_kwargs):
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm", **config_kwargs)
    store = ServerStore.open("sqlite://")
    client = TestClient(
        create_app(config, store, InMemoryObjectStore(), ScriptedProvider([]))
    )
    return client, config, store


def test_uvicorn_access_records_redact_query_strings(caplog):
    # Use a real HTTP connection so the record comes from Uvicorn itself.
    client, *_ = _make(enable_self_serve_signup=True, google_client_id="cid",
                       google_client_secret="sec")
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    paths = [
        "/ui/auth/google?invite=private-invite",
        "/ui/auth/google/callback?code=private-code&state=private-state",
        "/ui/api/signup/invite?code=private-invite",
        "/ui/join?code=private-invite",
    ]

    async def request_paths():
        server = uvicorn.Server(uvicorn.Config(client.app, log_config=None, lifespan="off"))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(10):
                    while not server.started:
                        await asyncio.sleep(0.01)
                    async with httpx.AsyncClient(trust_env=False) as http:
                        for path in paths:
                            await http.get(f"http://127.0.0.1:{sock.getsockname()[1]}{path}")
            finally:
                server.should_exit = True
                await task

    asyncio.run(request_paths())
    records = [r for r in caplog.records if r.name == "uvicorn.access"]
    assert [r.args[2] for r in records] == [path.partition("?")[0] for path in paths]
    assert all("private-" not in r.getMessage() for r in records)


# ── limiter unit ───────────────────────────────────────────────────────────
def test_every_rate_limited_path_actually_exists() -> None:
    """A limit is keyed on the EXACT path, so a route rename silently un-protects
    whatever it guarded — nothing fails, nothing logs, the ceiling is just gone.

    This caught exactly that: moving the signup pages into React changed
    /ui/signup/create to /ui/api/signup/create and left the limit behind on a dead
    route, removing the only guard on org creation at a time when there is no
    per-org budget cap either.
    """
    config = ServerConfig(
        jwt_secret="x" * 40,
        admin_token="adm",
        # Every optional surface on, so flag-gated routes are actually mounted.
        enable_self_serve_signup=True,
        google_client_id="cid",
        google_client_secret="sec",
        slack_client_id="slack",
        slack_client_secret="secret",
    )
    app = create_app(
        config, ServerStore.open("sqlite://"), InMemoryObjectStore(), ScriptedProvider([])
    )
    mounted = {
        (method, route.path)  # type: ignore[attr-defined]
        for route in app.routes
        for method in getattr(route, "methods", set())
    }
    for provider in ("google", "slack"):
        assert RATE_LIMITS["POST", f"/ui/api/identities/{provider}/link"] == 10
        for suffix in ("", "/callback"):
            assert RATE_LIMITS["GET", f"/ui/auth/{provider}{suffix}"] == 20
    missing = sorted(k for k in RATE_LIMITS if k not in mounted)
    assert not missing, f"rate limits point at routes that do not exist: {missing}"


def test_sliding_window_allows_then_blocks_then_recovers() -> None:
    lim = SlidingWindowLimiter(window=60.0)
    key = ("/v1/enroll", "1.2.3.4")
    assert all(lim.allow(key, 3, now=t) for t in (0.0, 1.0, 2.0))
    assert not lim.allow(key, 3, now=3.0)  # over the limit
    assert lim.allow(key, 3, now=61.0)  # oldest hit aged out
    # a different client IP has its own bucket
    assert lim.allow(("/v1/enroll", "5.6.7.8"), 3, now=3.0)


# ── enroll brute-force protection ──────────────────────────────────────────
def test_enroll_rate_limited_after_10_attempts() -> None:
    client, *_ = _make()
    statuses = [
        client.post("/v1/enroll", json={"code": f"guess-{i}"}).status_code
        for i in range(12)
    ]
    assert statuses[:10] == [400] * 10  # unknown code, but processed
    assert statuses[10] == statuses[11] == 429


def test_login_rate_limited() -> None:
    """POST /ui/api/wiki/login is now the only token login — /ui/login became a
    redirect to the client's page when the two sign-in surfaces were merged."""
    client, *_ = _make()
    statuses = [
        client.post("/ui/api/wiki/login", json={"token": "wrong"}).status_code
        for i in range(12)
    ]
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429


def test_unlimited_routes_not_throttled() -> None:
    client, *_ = _make()
    assert all(client.get("/healthz").status_code == 200 for _ in range(40))


# ── request size cap ───────────────────────────────────────────────────────
def test_oversized_request_rejected_413() -> None:
    client, *_ = _make(max_request_bytes=1000)
    resp = client.post(
        "/v1/enroll",
        content=b'{"code": "' + b"x" * 2000 + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 413


# ── security headers ───────────────────────────────────────────────────────
def test_security_headers_present() -> None:
    client, *_ = _make()
    resp = client.get("/healthz")
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert "Strict-Transport-Security" not in resp.headers  # dev/HTTP deploy


def test_hsts_present_on_tls_deploy() -> None:
    client, *_ = _make(cookie_secure=True)
    resp = client.get("/healthz")
    assert "max-age" in resp.headers["Strict-Transport-Security"]
