"""Public-internet hardening: rate limits, size cap, security headers.

The hosted deployment exposes the server on a public HTTPS endpoint, so the
credential-accepting routes (invite redemption, console logins) and the
LLM-backed query routes get per-client-IP sliding-window rate limits, every
request gets a Content-Length ceiling (the raw endpoint's own 25 MB cap stays
the tighter bound on its path), and responses carry standard security headers.

In-process limiter by design: the pilot runs a single server task, so a shared
Redis would be pure overhead. Behind a load balancer the client IP is taken
from ``request.client`` — run uvicorn with ``--proxy-headers`` so that reflects
X-Forwarded-For (see server/Dockerfile), otherwise every request would share
the LB's address and rate-limit collectively.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict, deque
from typing import TYPE_CHECKING

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .config import ServerConfig

_WINDOW_SECONDS = 60.0

# (method, exact path, max requests per window per client IP). Tight limits on
# the unauthenticated credential routes (an invite/token can be brute-forced),
# looser ones on the authenticated LLM-backed query routes (cost control).
RATE_LIMITS: dict[tuple[str, str], int] = {
    ("POST", "/v1/enroll"): 10,
    # Self-serve signup. There is deliberately no per-org budget cap right now, so
    # these limits are the only thing standing between a scripted signup loop and
    # the operator's LLM bill — keep them tight.
    ("GET", "/ui/auth/google"): 20,
    ("GET", "/ui/auth/google/callback"): 20,
    ("GET", "/ui/auth/slack"): 20,
    ("GET", "/ui/auth/slack/callback"): 20,
    # These keys are matched against the EXACT path, so they had to follow the
    # signup pages when they moved into React. They previously read
    # /ui/signup/create, which no longer exists — a rename that leaves a limit
    # pointing at a dead route removes the protection in total silence.
    ("POST", "/ui/api/identities/google/link"): 10,
    ("POST", "/ui/api/identities/slack/link"): 10,
    ("POST", "/ui/api/signup/create"): 5,
    ("POST", "/ui/api/signup/join"): 5,
    ("POST", "/ui/api/signup/mailbox"): 5,
    ("POST", "/ui/api/signup/verify"): 10,
    ("POST", "/ui/api/signup/api-token"): 10,
    ("POST", "/v1/founder/query"): 30,
    ("POST", "/v1/founder/thread"): 30,
    ("POST", "/v1/founder/drill"): 30,
    ("POST", "/ui/query"): 30,
    # The console's spend paths, in the client API. Same ceilings as the HTML
    # routes they replace — and added WITH the routes, because a limit keyed on a
    # path that does not exist protects nothing and says nothing when it stops.
    ("POST", "/ui/api/console/query"): 30,
    ("GET", "/ui/api/console/digest"): 30,
    ("POST", "/ui/api/console/mine"): 10,
    ("POST", "/ui/api/wiki/login"): 10,
    ("POST", "/ui/api/wiki/ask"): 30,
}

#: Path prefix whose writes are authenticated by the console COOKIE rather than
#: a header credential, and so need CSRF protection (see ``_JSON_WRITE_PREFIX``
#: use below). The cookie is ``samesite=lax``, which already stops a cross-site
#: form from carrying it; requiring a JSON content type closes the remaining
#: "simple request" shape, since an HTML form can only ever send
#: form-urlencoded, multipart, or text/plain.
#:
#: This lives in the middleware rather than in a route dependency because
#: FastAPI validates the request body BEFORE dependencies run — a route-level
#: check would return a body-shaped 422 and never reach the content-type test.
_JSON_WRITE_PREFIX = "/ui/api/"


class SlidingWindowLimiter:
    """Per-key sliding-window counter (thread-safe enough: FastAPI middleware
    runs on the event loop, so calls are serialized)."""

    def __init__(self, window: float = _WINDOW_SECONDS) -> None:
        self._window = window
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def allow(self, key: tuple[str, str], limit: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits[key]
        while hits and hits[0] <= now - self._window:
            hits.popleft()
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True


def _redact_access_query(record: logging.LogRecord) -> bool:
    # Uvicorn's HTTP protocols log (client, method, request target, version, status).
    # Redact before handlers receive the record, including structured log handlers.
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        record.args = (*args[:2], args[2].partition("?")[0], *args[3:])
    return True


def same_origin(config: ServerConfig) -> Callable[[Request], None]:
    public = httpx.URL(config.public_url)
    origin = f"{public.scheme}://{public.netloc.decode('ascii')}"

    def check(request: Request) -> None:
        if request.headers.getlist("origin") != [origin]:
            raise HTTPException(403, "Same-origin request required")

    return check


def install_hardening(app: FastAPI, config: ServerConfig) -> None:
    # Shared by the CLI app and the container's Uvicorn factory.
    logging.getLogger("uvicorn.access").addFilter(_redact_access_query)
    limiter = SlidingWindowLimiter()

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > config.max_request_bytes:
            return JSONResponse(status_code=413, content={"detail": "request too large"})
        if (
            request.method in ("POST", "PUT", "PATCH", "DELETE")
            and request.url.path.startswith(_JSON_WRITE_PREFIX)
            and not request.headers.get("content-type", "").startswith("application/json")
        ):
            return JSONResponse(
                status_code=415,
                content={"detail": "writes require Content-Type: application/json"},
            )
        limit = RATE_LIMITS.get((request.method, request.url.path))
        if limit is not None:
            client_ip = request.client.host if request.client else "unknown"
            if not limiter.allow((request.url.path, client_ip), limit):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "rate limit exceeded — retry in a minute"},
                )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if config.cookie_secure:  # TLS deploy → also pin HTTPS in the browser
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
            )
        return response


__all__ = ["install_hardening", "SlidingWindowLimiter", "RATE_LIMITS"]
