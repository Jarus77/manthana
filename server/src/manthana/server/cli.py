"""Manthana org-server CLI (``manthana-server``).

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from manthana.schemas import encode_invite
from sqlalchemy.engine import make_url
from sqlmodel import Session

from . import signin
from .auth import AuthError, issue_team_token, issue_user_session
from .collaboration import grant_operator_room
from .config import (
    HOSTED_MONTHLY_CAP_USD,
    OPENAI_COMPATIBLE,
    ProcessRoleError,
    ServerConfig,
    persisted_secrets,
)
from .db import MEMORY_URLS, create_db_engine
from .db_transfer import TransferError, copy_sqlite_to_postgres
from .directory import activate_foundation as activate_store
from .directory import foundation_phase
from .identity import IdentityKey, InvalidLegacyIdentities, provision_named_seat
from .migrations.runner import SchemaMismatch, require_head_connection
from .migrations.runner import migrate as migrate_engine
from .store import ServerStore
from .tables import ProjectIdRow

app = typer.Typer(help="Manthana org server.", no_args_is_help=True, add_completion=False)

_DEFAULT_DATA_DIR = Path.home() / ".manthana-server"
KAnonOption = Annotated[
    int | None, typer.Option("--k-anon", help="k-anonymity floor (default: env or 4)")
]


def _has_env_secrets() -> bool:
    return bool(os.environ.get("MANTHANA_SERVER_JWT_SECRET")
                and os.environ.get("MANTHANA_SERVER_ADMIN_TOKEN"))


def _configured_db_url(data_dir: Path) -> str:
    if url := os.environ.get("MANTHANA_SERVER_DB_URL"):
        return url
    if _has_env_secrets():
        return ServerConfig.db_url
    return f"sqlite:///{data_dir / 'manthana-server.db'}"


def _resolve_config(data: str = "", *, existing_secrets_only: bool = False) -> ServerConfig:
    """Config for the admin CLI. Prod (env secrets set) → ``from_env``. Otherwise the
    zero-infra quickstart path: persisted secrets + a data-dir SQLite DB, so `quickstart`,
    `enroll`, and `invites` all share one server + DB with no env wiring."""
    data_dir = Path(data).expanduser() if data else _DEFAULT_DATA_DIR
    if _has_env_secrets():
        return ServerConfig.from_env()
    if existing_secrets_only and (os.getenv("MANTHANA_SERVER_JWT_SECRET")
                                  or os.getenv("MANTHANA_SERVER_ADMIN_TOKEN")):
        raise typer.BadParameter("Set both server secrets or use the server's data directory")
    try:
        jwt, admin = persisted_secrets(data_dir, existing_only=existing_secrets_only)
    except (OSError, ValueError, TypeError):
        if existing_secrets_only:
            raise typer.BadParameter("Existing server secrets required in --data") from None
        raise
    db_url = _configured_db_url(data_dir)
    settings = dict(os.environ)
    settings.update(
        MANTHANA_SERVER_JWT_SECRET=jwt,
        MANTHANA_SERVER_ADMIN_TOKEN=admin,
        MANTHANA_SERVER_DB_URL=db_url,
    )
    if db_url.startswith("sqlite") and db_url not in MEMORY_URLS:
        settings.setdefault("MANTHANA_SERVER_OBJECT_STORE", "filesystem")
    settings.setdefault("MANTHANA_SERVER_RAW_DIR", str(data_dir.resolve() / "raw"))
    return ServerConfig.from_env(settings)


def _migrate_database(config: ServerConfig) -> str:
    engine = create_db_engine(config.db_url)
    try:
        return migrate_engine(engine)
    finally:
        engine.dispose()


@app.command()
def migrate(data: str = "") -> None:
    """Upgrade the configured server database to the packaged revision."""
    config = _resolve_config(data)
    try:
        revision = _migrate_database(config)
    except SchemaMismatch as exc:
        typer.echo(f"Migration refused: {exc}", err=True)
        raise typer.Exit(code=1) from None
    except Exception:
        typer.echo("Migration failed. Check the database configuration and connectivity.", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Database revision: {revision}")


def _foundation_command(data: str, *, activate: bool) -> None:
    # Reading status or refusing an unmigrated DB must not generate pilot secrets.
    data_dir = Path(data).expanduser() if data else _DEFAULT_DATA_DIR
    try:
        engine = create_db_engine(_configured_db_url(data_dir), existing_only=True)
        try:
            if activate:
                activate_store(ServerStore(engine))
                phase = "active"
            else:
                with Session(engine) as db:
                    require_head_connection(db.connection())
                    phase = foundation_phase(db, read_only=True)
        finally:
            engine.dispose()
    except InvalidLegacyIdentities as exc:
        typer.echo(f"Foundation activation failed. {exc}", err=True)
        raise typer.Exit(code=1) from None
    except Exception:
        typer.echo("Foundation command failed. Check connectivity and migrate to head.", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Foundation phase: {phase}")


@app.command()
def foundation_status(data: str = "") -> None:
    """Show the current database phase."""
    _foundation_command(data, activate=False)


@app.command()
def activate_foundation(data: str = "") -> None:
    """Reconcile and activate the foundation after legacy writers have drained."""
    _foundation_command(data, activate=True)


@app.command()
def migrate_db(
    source: Annotated[str, typer.Option("--from", help="the stopped server's sqlite:/// URL")],
    to_env: Annotated[str, typer.Option(
        "--to-env", help="name of the environment variable holding the Postgres URL")] = "",
    to: Annotated[str, typer.Option(
        "--to", help="a Postgres URL without a password, e.g. a local socket")] = "",
) -> None:
    """Copy a stopped SQLite installation into an empty PostgreSQL database."""
    if bool(to_env) == bool(to):
        raise typer.BadParameter("Pass exactly one of --to-env or --to")
    if to and make_url(to).password:
        raise typer.BadParameter("Keep passwords off the command line; use --to-env")
    destination = os.environ.get(to_env, "") if to_env else to
    if not destination:
        raise typer.BadParameter(f"Set {to_env} to the destination URL")
    try:
        copied = copy_sqlite_to_postgres(source, destination)
    except TransferError as exc:
        typer.echo(f"Transfer stopped: {exc}. The destination was left unchanged.", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"Copied {sum(copied.values())} rows across {len(copied)} tables and verified "
               "every one. Point the API and worker at the new database.")


def _open_server_store(config: ServerConfig) -> ServerStore:
    try:
        return ServerStore.open(config.db_url)
    except Exception:
        # Driver errors and URLs can contain credentials, even in query parameters.
        typer.echo(
            "Cannot open database at the packaged revision. Check the database configuration "
            "and run manthana-server migrate with the same settings.", err=True,
        )
        raise typer.Exit(code=1) from None


@contextmanager
def _operator_database(data: str) -> Iterator[tuple[ServerConfig, Session]]:
    config = _resolve_config(data, existing_secrets_only=True)
    store = _open_server_store(config)
    try:
        with store.transaction() as db:
            yield config, db
    except (AuthError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from None
    finally:
        store.engine.dispose()


@app.command()
def approve_founder(
    org: Annotated[str, typer.Option("--org")],
    provider: Annotated[str, typer.Option("--provider")],
    issuer: Annotated[str, typer.Option("--issuer")],
    subject: Annotated[str, typer.Option("--subject")],
    data: Annotated[str, typer.Option("--data")] = "",
    claim_id: Annotated[str | None, typer.Option("--claim-id")] = None,
) -> None:
    """Approve an independently verified pending founder request for 15 minutes."""
    with _operator_database(data) as (config, db):
        result = signin.approve_founder(db, config, org, IdentityKey(provider, issuer, subject),
                                        claim_id)
    typer.echo(result)


@app.command()
def user_token(
    org: Annotated[str, typer.Option("--org")],
    user_id: Annotated[str, typer.Option("--user-id")],
    role: Annotated[str, typer.Option("--role")],
    data: Annotated[str, typer.Option("--data")] = "",
    room: Annotated[list[str] | None, typer.Option("--room", help="existing room to join")] = None,
) -> None:
    """Provision a named project seat and print its login credential."""
    with _operator_database(data) as (config, db):
        user = provision_named_seat(db, org, user_id, role)
        for room_id in room or []:
            grant_operator_room(db, org, room_id, user_id)
        token = issue_user_session(config.jwt_secret, user_id=user_id, org_id=org, role=role,
                                   expires_days=config.session_days, incarnation=user.incarnation,
                                   generation=db.get_one(ProjectIdRow, org).generation)
    typer.echo(token)


def _tailscale_public_url(port: int) -> str | None:
    """This machine's tailnet HTTPS URL (from `tailscale status --json`), or None."""
    import json
    import subprocess

    try:
        out = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, check=True, timeout=10,
        ).stdout
        dns = str(json.loads(out).get("Self", {}).get("DNSName", "")).rstrip(".")
        return f"https://{dns}" if dns else None
    except Exception:  # noqa: BLE001 - tailscale missing/erroring → no URL, caller falls back
        return None


def _run_server(
    *, host: str, port: int, public_url: str, k_anon: int | None, data: str, tailscale: bool,
    initialize_pilot: bool = False,
) -> None:
    """Serve the org server. Secrets from MANTHANA_SERVER_* env if set, else auto-generated +
    persisted (zero-config pilot). ``--tailscale`` fronts loopback with tailnet HTTPS."""
    import shutil
    import subprocess

    import uvicorn

    from .app import create_app
    from .llm import make_provider
    from .storage import make_object_store

    if tailscale and not shutil.which("tailscale"):
        typer.echo("✗ tailscale not found — install it from https://tailscale.com/download")
        raise typer.Exit(code=1)

    config = _resolve_config(data)
    try:
        config.require_process_role("api")
    except ProcessRoleError as exc:
        raise typer.BadParameter(str(exc)) from None
    if k_anon is not None and k_anon >= 1:
        config = replace(config, k_anon_floor=k_anon)
    data_dir = Path(data).expanduser() if data else _DEFAULT_DATA_DIR
    if (
        initialize_pilot
        and not os.environ.get("MANTHANA_SERVER_DB_URL")
        and config.db_url.startswith("sqlite:///")
    ):
        # Both local defaults are SQLite files. Env-provided secrets select the cwd default.
        filename = make_url(config.db_url).database
        assert filename is not None
        # An exclusive create also protects empty, partial, or symlinked pilot files.
        try:
            Path(filename).touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
        else:
            _migrate_database(config)
    store = _open_server_store(config)
    if tailscale:
        public_url = _tailscale_public_url(port) or public_url
        host = "127.0.0.1"  # Tailscale fronts loopback with HTTPS

    url = (public_url or os.environ.get("MANTHANA_SERVER_PUBLIC_URL")
           or f"http://127.0.0.1:{port}").rstrip("/")
    config = replace(config, public_url=url)
    application = create_app(config, store, make_object_store(config), make_provider(config))
    if tailscale:
        subprocess.run(["tailscale", "serve", "--bg", f"http://127.0.0.1:{port}"], check=False)
    loopback = host in {"127.0.0.1", "localhost", "::1"}
    typer.echo(f"Manthana server (raw storage: {config.object_store}) → binding {host}:{port}")
    if not loopback and not url.startswith("https"):
        typer.echo("  ⚠ WARNING: binding to a NON-loopback address without HTTPS in front.")
        typer.echo("    Team tokens are bearer credentials — they would travel in PLAINTEXT.")
        typer.echo("    Put TLS ahead of it (Caddy or --tailscale) — see docs/deploy.md.")
    typer.echo(f"  data dir:    {data_dir}")
    if _has_env_secrets():
        typer.echo("  admin token: configured via MANTHANA_SERVER_ADMIN_TOKEN")
    else:
        typer.echo(f"  admin token: see {data_dir / 'server-secrets.toml'}")
    typer.echo(f"  console:     {url}/ui   (sign in with the admin token)")
    if config.k_anon_floor < 4:
        typer.echo(
            f"  ⚠ k-anon {config.k_anon_floor} < 4 — cross-engineer features need >=4 contributors"
        )
    typer.echo(f"  next → manthana-server enroll acme platform --open --server-url {url}")
    uvicorn.run(application, host=host, port=port)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="bind address; 0.0.0.0 to serve other machines"),
    port: int = 8000,
    public_url: str = typer.Option("", help="the https URL engineers use (when behind TLS)"),
    k_anon: KAnonOption = None,
    data: str = "",
    tailscale: bool = typer.Option(
        False, "--tailscale", help="expose over Tailscale (automatic HTTPS)"
    ),
) -> None:
    """Serve a migrated database. Use quickstart to initialize a new local pilot.
    --tailscale exposes the server on your tailnet with automatic HTTPS."""
    _run_server(
        host=host, port=port, public_url=public_url,
        k_anon=k_anon, data=data, tailscale=tailscale,
    )


@app.command()
def worker(data: str = "", once: bool = typer.Option(False, "--once")) -> None:
    """Schedule and dispatch durable jobs. With --once, handle at most one job."""
    from .worker import run_worker

    config = _resolve_config(data, existing_secrets_only=True)
    try:
        status = run_worker(config, once=once)
    except ProcessRoleError as exc:
        raise typer.BadParameter(str(exc)) from None
    except Exception:
        typer.echo("Worker failed. Check the database, storage and worker ownership.", err=True)
        raise typer.Exit(code=1) from None
    raise typer.Exit(code=status)


@app.command()
def create_org(org_id: str, name: str) -> None:
    """Create an org."""
    config = ServerConfig.from_env()
    ServerStore.open(config.db_url).create_org(org_id, name)
    typer.echo(f"created org {org_id}")


@app.command()
def create_team(team_id: str, org_id: str, name: str) -> None:
    """Create a team within an org."""
    config = ServerConfig.from_env()
    ServerStore.open(config.db_url).create_team(team_id, org_id, name)
    typer.echo(f"created team {team_id}")


@app.command()
def token(org_id: str, team_id: str, actor: str) -> None:
    """Mint a team-scoped agent token."""
    config = ServerConfig.from_env()
    store = ServerStore.open(config.db_url)
    typer.echo(issue_team_token(config.jwt_secret, org_id=org_id, team_id=team_id, actor=actor,
                                generation=store.project_generation(org_id)))


@app.command()
def onboard(org_id: str, org_name: str, team_id: str, team_name: str, actor: str) -> None:
    """Provision one engineer in a single step: ensure the org + team exist
    (idempotent) and mint their agent token. Hand the printed token to the
    employee's `manthana login`."""
    config = ServerConfig.from_env()
    store = ServerStore.open(config.db_url)
    store.create_org(org_id, org_name)
    store.create_team(team_id, org_id, team_name)
    tok = issue_team_token(config.jwt_secret, org_id=org_id, team_id=team_id, actor=actor,
                           generation=store.project_generation(org_id))
    typer.echo(f"provisioned org={org_id} team={team_id} actor={actor}")
    typer.echo(tok)


@app.command()
def router_analysis(org_id: str) -> None:
    """Estimate cost savings from routing low-risk sessions to cheaper model tiers."""
    from .analyzer import analyze_counterfactual_costs

    config = ServerConfig.from_env()
    report = analyze_counterfactual_costs(ServerStore.open(config.db_url), org_id)
    skip = ""
    if report.skipped_no_tokens:
        skip = f" (skipped {report.skipped_no_tokens} pre-breakdown)"
    typer.echo(f"org={report.org_id}  priced={report.priced}/{report.sessions} sessions{skip}")
    typer.echo(
        f"current ~${report.current_usd:.2f} → projected ~${report.projected_usd:.2f}  "
        f"= save ${report.savings_usd:.2f} ({report.savings_pct:.1f}%)  "
        f"downgrades: {report.by_target or '—'}"
    )
    for r in report.rows[:10]:
        if r.savings_usd > 0:
            typer.echo(
                f"  {r.tier}→{r.target_tier}  save ${r.savings_usd:.2f}  [{r.project}] {r.id}"
            )


@app.command()
def digest(org_id: str, since: str = "", until: str = "") -> None:
    """Print the founder weekly digest for an org (last 7 days by default)."""
    from .digest import build_weekly_digest
    from .llm import make_provider

    config = ServerConfig.from_env()
    d = build_weekly_digest(
        ServerStore.open(config.db_url), config, org_id=org_id,
        provider=make_provider(config), since=since or None, until=until or None,
    )
    typer.echo(f"# Weekly digest — {d.org_id} ({d.since} → {d.until})")
    for s in d.sections:
        typer.echo(f"\n## {s.title}\n{s.narrative}\nsources: {', '.join(s.citations)}")
    if d.omitted:
        typer.echo(f"\n(omitted (k-anon / no data): {', '.join(d.omitted)})")
    if not d.sections:
        typer.echo("\n(no sections cleared the k-anonymity floor for this window)")


@app.command()
def quickstart(
    port: int = 8000,
    host: str = typer.Option("127.0.0.1", help="bind address; 0.0.0.0 to serve other machines"),
    public_url: str = typer.Option("", help="the https URL engineers use (when behind TLS)"),
    k_anon: KAnonOption = None,
    data: str = "",
    tailscale: bool = typer.Option(
        False, "--tailscale", help="expose over Tailscale (automatic HTTPS)"
    ),
) -> None:
    """Run a local pilot, migrating its SQLite database on first creation.

    Pilots with generated credentials store new raw uploads under DATA/raw by default.
    After a restart, uploads held only in memory by older versions are unrecoverable.
    Their database references are retained.
    """
    _run_server(
        host=host, port=port, public_url=public_url, k_anon=k_anon, data=data, tailscale=tailscale,
        initialize_pilot=True,
    )


@app.command()
def enroll(
    org_id: str,
    team_id: str,
    server_url: str = typer.Option(..., "--server-url", help="public URL engineers redeem at"),
    emails: str = typer.Option("", help="file of engineer emails (one per line) → bound invites"),
    open_invite: bool = typer.Option(False, "--open", help="one shared multi-use team invite"),
    org_name: str = "",
    team_name: str = "",
    expires_days: int = 14,
    data: str = "",
) -> None:
    """Provision a team + emit `manthana setup <blob>` one-liners. `--open` = one shared invite
    to drop in Slack; `--emails <file>` = a single-use invite per engineer (identity bound)."""
    config = _resolve_config(data)
    store = ServerStore.open(config.db_url)
    store.create_org(org_id, org_name or org_id)
    store.create_team(team_id, org_id, team_name or team_id)
    exp = datetime.now(UTC) + timedelta(days=expires_days)
    if open_invite:
        code = secrets.token_urlsafe(8)
        store.create_invite(code, org_id=org_id, team_id=team_id, uses=10_000, expires_at=exp)
        typer.echo(f"open team invite (share in Slack; expires in {expires_days}d):")
        typer.echo(f"  manthana setup {encode_invite(server_url, code)}")
    elif emails:
        actors = [
            ln.strip()
            for ln in Path(emails).expanduser().read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        for actor in actors:
            store.upsert_actor(actor, org_id, team_id)
            code = secrets.token_urlsafe(8)
            store.create_invite(
                code, org_id=org_id, team_id=team_id, actor=actor, uses=1, expires_at=exp
            )
            typer.echo(f"{actor} → manthana setup {encode_invite(server_url, code)}")
        typer.echo(f"\nprovisioned {len(actors)} engineer(s); send each their line")
    else:
        typer.echo("pass --open (one shared invite) OR --emails <file> (one per engineer)")
        raise typer.Exit(code=1)


def _onboard_org_via_api(
    client,  # httpx.Client-compatible (base_url set); injectable for tests
    *,
    org_id: str,
    org_name: str,
    server_url: str,
    admin_token: str,
    teams: list[str],
    emails_path: str,
    open_invite: bool,
    quota_usd: float,
    expires_days: int,
) -> str:
    """Provision a customer org over the ADMIN HTTP API and return the
    paste-ready welcome block. HTTP (not direct-DB) on purpose: the hosted
    DB (RDS) is not reachable from the operator's laptop — the admin API is."""
    headers = {"X-Admin-Token": admin_token}

    def call(method: str, path: str, **kwargs):
        resp = client.request(method, path, headers=headers, **kwargs)
        if resp.status_code >= 300:
            raise RuntimeError(f"{method} {path} → {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    call("POST", "/v1/admin/orgs", json={"org_id": org_id, "name": org_name})
    for t in teams:
        call("POST", "/v1/admin/teams", json={"team_id": t, "org_id": org_id, "name": t})

    expires_minutes = max(1, expires_days) * 24 * 60
    setup_lines: list[str] = []
    if open_invite:
        for t in teams:
            inv = call(
                "POST", "/v1/admin/invites",
                json={
                    "org_id": org_id, "team_id": t,
                    "expires_minutes": expires_minutes, "uses": 10_000,
                },
            )
            setup_lines.append(
                f"  [team {t}] manthana setup {encode_invite(server_url, inv['code'])}"
            )
    elif emails_path:
        actors = [
            ln.strip()
            for ln in Path(emails_path).expanduser().read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        team = teams[0]  # bound invites land on the first team
        for actor in actors:
            inv = call(
                "POST", "/v1/admin/invites",
                json={
                    "org_id": org_id, "team_id": team, "actor": actor,
                    "expires_minutes": expires_minutes, "uses": 1,
                },
            )
            setup_lines.append(
                f"  {actor} → manthana setup {encode_invite(server_url, inv['code'])}"
            )
    else:
        raise RuntimeError("pass --open (one shared invite per team) OR --emails <file>")

    founder = call("POST", "/v1/admin/founder-tokens", json={"org_id": org_id})
    if quota_usd >= 0:
        call("PUT", f"/v1/admin/orgs/{org_id}/quota", json={"monthly_cap_usd": quota_usd})
    quota_line = (
        f"${quota_usd:.2f}/month" if quota_usd >= 0 else "server default"
    )

    url = server_url.rstrip("/")
    return (
        f"══ Welcome to Manthana — {org_name} ══\n"
        f"Server: {url}\n"
        "\n"
        f"Engineers — each runs ONE command (invites expire in {expires_days}d):\n"
        + "\n".join(setup_lines)
        + "\n\n"
        f"Founder console: {url}/ui\n"
        f"  sign-in token (founder-only, keep private): {founder['token']}\n"
        "\n"
        f"AI budget: {quota_line}\n"
    )


@app.command()
def onboard_org(
    org_id: str,
    org_name: str,
    server_url: str = typer.Option(..., "--server-url", help="the hosted server's https URL"),
    admin_token: str = typer.Option(
        "", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN",
        help="operator admin token (or env MANTHANA_SERVER_ADMIN_TOKEN)",
    ),
    teams: str = typer.Option("core", "--teams", help="comma-separated team id(s)"),
    emails: str = typer.Option("", help="file of engineer emails (one per line) → bound invites"),
    open_invite: bool = typer.Option(False, "--open", help="one shared invite per team"),
    quota_usd: float = typer.Option(
        HOSTED_MONTHLY_CAP_USD,
        "--quota-usd",
        help="monthly AI budget for this org (USD); 0 = unlimited, -1 = server default",
    ),
    expires_days: int = 14,
) -> None:
    """Onboard a customer org onto the HOSTED server in one command: org + team(s) +
    engineer invites + an org-scoped founder console token + AI budget — then prints a
    paste-ready welcome block to email the startup. Works over the admin HTTP API, so
    it runs from anywhere the server URL is reachable (no DB access needed).

    An individual engineer is just an org of one: onboard-org jane jane --emails <file>."""
    import httpx

    if not admin_token:
        typer.echo("✗ no admin token (pass --admin-token or set MANTHANA_SERVER_ADMIN_TOKEN)")
        raise typer.Exit(code=1)
    with httpx.Client(base_url=server_url.rstrip("/"), timeout=30.0) as client:
        try:
            block = _onboard_org_via_api(
                client,
                org_id=org_id, org_name=org_name, server_url=server_url,
                admin_token=admin_token,
                teams=[t.strip() for t in teams.split(",") if t.strip()] or ["core"],
                emails_path=emails,
                open_invite=open_invite, quota_usd=quota_usd, expires_days=expires_days,
            )
        except RuntimeError as exc:
            typer.echo(f"✗ {exc}")
            raise typer.Exit(code=1) from exc
    typer.echo(block)


@app.command()
def usage(
    org_id: str,
    server_url: str = typer.Option(..., "--server-url"),
    admin_token: str = typer.Option("", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN"),
) -> None:
    """Show an org's month-by-month server-side AI usage and its budget cap."""
    import httpx

    with httpx.Client(base_url=server_url.rstrip("/"), timeout=30.0) as client:
        resp = client.get(
            "/v1/admin/usage", params={"org_id": org_id},
            headers={"X-Admin-Token": admin_token},
        )
        if resp.status_code >= 300:
            typer.echo(f"✗ {resp.status_code}: {resp.text[:300]}")
            raise typer.Exit(code=1)
        data = resp.json()
    cap = data["monthly_cap_usd"]
    src = "org override" if data["cap_is_override"] else "server default"
    typer.echo(f"org={org_id}  cap=" + (f"${cap:.2f}/mo ({src})" if cap > 0 else "unlimited"))
    for m in data["months"]:
        typer.echo(
            f"  {m['month']}  ${m['est_cost_usd']:.4f}  ({m['calls']} calls, "
            f"{m['input_tokens']:,} in / {m['output_tokens']:,} out tokens)"
        )
    if not data["months"]:
        typer.echo("  (no usage recorded)")


@app.command()
def set_quota(
    org_id: str,
    monthly_cap_usd: float = typer.Argument(..., help="USD per month; 0 = unlimited"),
    server_url: str = typer.Option(..., "--server-url"),
    admin_token: str = typer.Option("", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN"),
) -> None:
    """Set an org's monthly AI budget."""
    import httpx

    with httpx.Client(base_url=server_url.rstrip("/"), timeout=30.0) as client:
        resp = client.put(
            f"/v1/admin/orgs/{org_id}/quota",
            json={"monthly_cap_usd": monthly_cap_usd},
            headers={"X-Admin-Token": admin_token},
        )
        if resp.status_code >= 300:
            typer.echo(f"✗ {resp.status_code}: {resp.text[:300]}")
            raise typer.Exit(code=1)
    typer.echo(f"org={org_id} monthly cap → ${monthly_cap_usd:.2f}")


@app.command()
def revoke_token(
    token: str = typer.Argument(..., help="the exact leaked JWT to kill"),
    reason: str = typer.Option("", "--reason", help="audit note"),
    server_url: str = typer.Option(..., "--server-url"),
    admin_token: str = typer.Option("", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN"),
) -> None:
    """Kill ONE leaked JWT without rotating the shared secret.

    The whole token model is stateless, so the alternative — rotating
    MANTHANA_SERVER_JWT_SECRET — would log out every engineer, agent, and founder
    at once. This blocklists just this one token. The token is sent once over TLS
    and stored only as a hash; it is never persisted in the clear. Run it on your
    own machine so the leaked token never travels anywhere else.
    """
    import httpx

    with httpx.Client(base_url=server_url.rstrip("/"), timeout=30.0) as client:
        resp = client.post(
            "/v1/admin/revoke-token",
            json={"token": token.strip(), "reason": reason},
            headers={"X-Admin-Token": admin_token},
        )
        if resp.status_code >= 300:
            typer.echo(f"✗ {resp.status_code}: {resp.text[:300]}")
            raise typer.Exit(code=1)
    body = resp.json()
    scope = body.get("scope") or "unknown-scope"
    org = body.get("org_id") or "—"
    typer.echo(f"✓ revoked ({scope}, org={org}) · fingerprint {body['fingerprint'][:16]}…")
    typer.echo("  It is dead on every path immediately. Re-issue a fresh one if the")
    typer.echo("  person still needs access (setup invite, or console 'Create wiki login').")


@app.command()
def delete_org(
    org_id: str = typer.Argument(..., help="the org to delete, e.g. trial-workspace"),
    server_url: str = typer.Option(..., "--server-url"),
    admin_token: str = typer.Option("", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN"),
    confirm: bool = typer.Option(
        False, "--confirm", help="actually delete (without this you get a dry run)"
    ),
) -> None:
    """Delete an ENTIRE tenant: org, teams, people, sessions, notes, invites,
    identities, and raw transcripts.

    Dry run unless you pass --confirm, and the dry run is the point — it prints
    the row count per table so you can see the size of what you are about to
    destroy before you destroy it. There is no undo.

    Use it for trial and abandoned orgs, and to offboard a customer who asks to
    be erased.
    """
    import httpx

    if not admin_token:
        typer.echo("✗ no admin token (pass --admin-token or set MANTHANA_SERVER_ADMIN_TOKEN)")
        raise typer.Exit(code=1)

    def call(do_it: bool) -> dict:
        with httpx.Client(base_url=server_url.rstrip("/"), timeout=60.0) as client:
            resp = client.post(
                "/v1/admin/delete-org",
                json={"org_id": org_id, "confirm": do_it},
                headers={"X-Admin-Token": admin_token},
            )
        if resp.status_code >= 300:
            detail = resp.json().get("detail", resp.text) if resp.content else resp.text
            typer.echo(f"✗ {resp.status_code}: {detail}")
            raise typer.Exit(code=1)
        return resp.json()

    # Always preview first, even when --confirm was passed: the operator should see
    # what went, and it makes the audit trail show a preview before every delete.
    preview = call(False)
    counts: dict[str, int] = preview["counts"]
    typer.echo(f"org {org_id!r} — {preview['total']} row(s) across {len(counts)} table(s):")
    for table, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        typer.echo(f"  {n:>8}  {table}")

    if not confirm:
        typer.echo("\ndry run — nothing deleted. Re-run with --confirm to delete it.")
        return

    report = call(True)
    typer.echo(
        f"\n✓ deleted {report['total']} row(s), {report['blobs_deleted']} raw blob(s) "
        f"· audit {report['audit_id']}"
    )
    typer.echo("  The project ID is permanently reserved. Use a new ID for a replacement.")


def _wrap(text: str, indent: str, width: int = 96) -> str:
    """Field text, wrapped for a terminal. Empty renders as an explicit marker —
    a blank line would read as "same as above" when it actually means the model
    returned nothing for that field, which is a finding."""
    import textwrap

    if not text:
        return f"{indent}(empty)"
    lines = textwrap.wrap(text, width=width - len(indent)) or [text]
    return "\n".join(f"{indent}{ln}" for ln in lines)


def _print_comparison(data: dict) -> None:
    """Render the compare report for a human.

    Deliberately prints only the fields that DIFFER, with the identical ones
    named on one line. Dumping all twelve fields per session buries the three
    that moved, and the three that moved are the entire decision.
    """
    summary = data["summary"]
    typer.echo(
        f"Enrichment model comparison - org={data['org_id']}\n"
        f"  baseline : {data['baseline_model']} via {data['baseline_provider']} "
        "(the stored output the wiki shows today)\n"
        f"  candidate: {data['candidate_model']} via {data['candidate_provider']}\n"
        "  DRY RUN - nothing was written."
    )
    total = len(data["items"])
    for n, item in enumerate(data["items"], start=1):
        head = (
            f"\n[{n}/{total}] {item['compaction_id']}  project={item['project'] or '-'}  "
            f"actor={item['actor'] or '-'}"
        )
        if item["skipped"]:
            typer.echo(f"{head}\n  SKIPPED - {item['skipped']}")
            continue
        cost = f"${item['cost_usd']:.6f}"
        meta = (
            f"  {item['latency_s']:.2f}s  {item['input_tokens']:,} in / "
            f"{item['output_tokens']:,} out  {cost}"
            + ("  [native-summary path]" if item["used_summary"] else "")
        )
        typer.echo(head + "\n" + meta)
        if item["error"]:
            typer.echo(f"  ERROR - {item['error']}")
            continue
        if item["parse_failure"]:
            # The disqualifying result, called out in as many words.
            typer.echo("  PARSE FAILURE - candidate output contained no JSON object")
            continue
        same = [f["name"] for f in item["fields"] if f["identical"]]
        diff = [f for f in item["fields"] if not f["identical"]]
        if same:
            typer.echo(f"  identical: {', '.join(same)}")
        if not diff:
            typer.echo("  (every compared field is identical)")
        for f in diff:
            typer.echo(f"  ~ {f['name']}")
            typer.echo("      baseline :")
            typer.echo(_wrap(f["baseline"], " " * 8))
            typer.echo("      candidate:")
            typer.echo(_wrap(f["candidate"], " " * 8))

    typer.echo(
        f"\nSummary\n"
        f"  items            : {summary['items']} "
        f"(compared {summary['compared']}, skipped {summary['skipped']})\n"
        f"  parse failures   : {summary['parse_failures']}\n"
        f"  provider errors  : {summary['errors']}\n"
        f"  fields differing : {summary['fields_differing']} "
        f"(identical {summary['fields_identical']})\n"
        f"  candidate cost   : ${summary['total_cost_usd']:.6f} for this run "
        f"({summary['input_tokens']:,} in / {summary['output_tokens']:,} out tokens)\n"
        f"  mean latency     : {summary['mean_latency_s']:.2f}s per call"
    )
    proj = data.get("monthly_projection")
    if proj:
        typer.echo(
            f"  monthly estimate ({proj['basis']}, {proj['enrich_tokens_mtd']:,} tokens so far "
            f"in {proj['month']}):\n"
            f"    baseline  ~ ${proj['baseline_monthly_usd']:.2f}/month\n"
            f"    candidate ~ ${proj['candidate_monthly_usd']:.2f}/month"
        )
    else:
        typer.echo(
            "  monthly estimate : not shown - this org has no recorded enrichment token "
            "volume this month to extrapolate from (per-call figures above are real)"
        )


@app.command()
def compare_enrichment(
    org_id: str,
    model: str = typer.Option(..., "--model", help="candidate model id to test"),
    provider: str = typer.Option(
        "", "--provider", help="provider for the candidate (e.g. openrouter); default: server's"
    ),
    limit: int = typer.Option(5, "--limit", help="sessions to compare (server caps this)"),
    server_url: str = typer.Option(..., "--server-url"),
    admin_token: str = typer.Option("", "--admin-token", envvar="MANTHANA_SERVER_ADMIN_TOKEN"),
) -> None:
    """DRY RUN a candidate enrichment model against production output.

    Re-enriches already-enriched sessions with --model, using the SAME prompt and
    the same coercion, and shows the stored (current) text beside the candidate's
    for every qualitative field. Nothing is written; the calls are real and are
    metered against the org's monthly AI budget.
    """
    import httpx

    if not admin_token:
        typer.echo("x no admin token (pass --admin-token or set MANTHANA_SERVER_ADMIN_TOKEN)")
        raise typer.Exit(code=1)
    body = {"org_id": org_id, "model": model, "limit": limit}
    if provider:
        body["provider"] = provider
    # Generous timeout: this is `limit` sequential model calls on real transcripts,
    # and a cheap model on a busy router is exactly the case worth waiting out.
    with httpx.Client(base_url=server_url.rstrip("/"), timeout=600.0) as client:
        resp = client.post(
            "/v1/admin/enrichment/compare", json=body, headers={"X-Admin-Token": admin_token}
        )
        if resp.status_code >= 300:
            typer.echo(f"x {resp.status_code}: {resp.text[:300]}")
            raise typer.Exit(code=1)
        data = resp.json()
    _print_comparison(data)


@app.command()
def invites(org_id: str, data: str = "") -> None:
    """List an org's onboarding invites and their state."""
    config = _resolve_config(data)
    rows = ServerStore.open(config.db_url).list_invites(org_id)
    if not rows:
        typer.echo("no invites")
        return
    for inv in rows:
        state = "redeemed" if inv.redeemed_at else f"{inv.uses_left} use(s) left"
        typer.echo(
            f"{inv.code}  team={inv.team_id}  who={inv.actor or '(open)'}  "
            f"{state}  expires={inv.expires_at}"
        )


@app.command()
def init(directory: str = typer.Argument(".", help="where to write the deploy files")) -> None:
    """Write the deploy templates (Caddyfile, docker-compose{,.tls}.yml, .env.example) into a
    directory — so you never have to clone the repo to stand up a Docker/TLS deployment."""
    from .deploy_templates import TEMPLATES

    target = Path(directory).expanduser()
    target.mkdir(parents=True, exist_ok=True)
    for name, content in TEMPLATES.items():
        (target / name).write_text(content)
        typer.echo(f"  wrote {target / name}")
    typer.echo(
        "next: fill `.env` (generate secrets — see its header), then `docker compose up -d`; "
        "or skip Docker with `manthana-server quickstart --tailscale`."
    )


@app.command()
def doctor(data: str = "") -> None:
    """Health check for the org server — exits non-zero if a critical check fails."""
    import os as _os

    from .storage import FileObjectStore, make_object_store

    failed = False

    def check(ok: bool, label: str, detail: str = "", *, critical: bool = True) -> None:
        nonlocal failed
        mark = "✓" if ok else ("✗" if critical else "•")
        typer.echo(f"  {mark} {label}" + (f" — {detail}" if detail else ""))
        if not ok and critical:
            failed = True

    typer.echo("Manthana server doctor")
    try:
        config = _resolve_config(data)  # constructs → validates secrets (refuses dev defaults)
    except Exception as exc:  # noqa: BLE001 - surface a bad config as a failed check, not a crash
        typer.echo(f"  ✗ config invalid: {exc}")
        raise typer.Exit(code=1) from exc
    check(True, "secrets configured")

    store = _open_server_store(config)
    check(store.ping(), "database reachable")
    try:
        objects = make_object_store(config)
        os_ok = True
        if isinstance(objects, FileObjectStore):
            probe = objects.put(f"doctor/{secrets.token_hex(32)}", b"doctor")
            os_ok = objects.delete(probe)
    except Exception:  # noqa: BLE001 - report initialization failure without exposing credentials
        os_ok = False
    check(os_ok, "object store", config.object_store)
    if config.llm_provider == "anthropic":
        check(
            bool(_os.environ.get("ANTHROPIC_API_KEY")),
            "LLM: anthropic key present", critical=False,
        )
    elif config.llm_provider == "claude_cli":
        # The failure mode this catches is nasty and silent: without the binary the
        # provider degrades to the mock, so every pass "succeeds" while writing
        # nothing. Say so here rather than leaving it to a server log nobody reads.
        import shutil as _shutil

        found = _shutil.which(config.claude_cli_binary)
        check(
            bool(found),
            f"LLM: claude_cli ({config.claude_cli_binary})",
            found or "not on PATH — every pass would silently degrade to the mock; "
            "this mode needs the CLI installed and logged in as the user running "
            "the server, so it cannot work inside the container images",
            critical=False,
        )
    elif config.llm_provider in OPENAI_COMPATIBLE:
        # Same silent failure as claude_cli, one step earlier: with no key the
        # provider degrades to the mock, every pass "succeeds", and nothing is
        # ever written. Report the endpoint too — with MANTHANA_SERVER_LLM_BASE_URL
        # set, "openai" may be a vLLM/Ollama box on the LAN rather than OpenAI, and
        # which one it is, is exactly what an operator wants confirmed here.
        default_url, key_env = OPENAI_COMPATIBLE[config.llm_provider]
        endpoint = config.llm_base_url or default_url
        has_key = bool(config.llm_api_key or _os.environ.get(key_env))
        check(
            has_key,
            f"LLM: {config.llm_provider} ({endpoint})",
            "key present" if has_key
            else f"no key — every pass would silently degrade to the mock; set {key_env} "
                 "(or MANTHANA_SERVER_LLM_API_KEY)",
            critical=False,
        )
        # The other way to get a silently-empty wiki: the model ids still hold their
        # Anthropic defaults, which this provider cannot serve. Cheap to check, and
        # it is the single most common mistake when switching providers.
        stale = [
            name
            for name, value in (
                ("MANTHANA_SERVER_LLM_MODEL", config.llm_model),
                ("MANTHANA_SERVER_ENRICH_MODEL", config.enrich_model),
                ("MANTHANA_SERVER_CONSOLIDATE_MODEL", config.consolidate_model),
            )
            if value.startswith("claude-")
        ]
        if stale:
            check(
                False,
                "LLM: model ids match the provider",
                f"{', '.join(stale)} still set to an Anthropic id — every call to "
                f"{config.llm_provider} would fail (OpenRouter wants a vendor prefix, "
                "e.g. anthropic/claude-3.5-sonnet)",
                critical=False,
            )
    else:
        check(True, "LLM: mock (set MANTHANA_SERVER_LLM=anthropic, claude_cli to use your "
                    "own logged-in Claude CLI, or openai/openrouter — the latter also "
                    "reaches a self-hosted endpoint via MANTHANA_SERVER_LLM_BASE_URL)",
              critical=False)
    check(config.k_anon_floor >= 4, f"k-anon floor = {config.k_anon_floor}",
          "cross-engineer features need >=4", critical=False)
    # Hosted-deploy sanity: a Postgres DB with the in-memory object store loses
    # every raw transcript on restart — almost certainly a misconfiguration.
    if config.db_url.startswith("postgres"):
        check(config.object_store in ("filesystem", "s3"), "object store persistent",
              f"backend: {config.object_store}",
              critical=False)
        check(config.cookie_secure, "secure cookies",
              "set MANTHANA_SERVER_COOKIE_SECURE=1 behind TLS", critical=False)
    cap = config.llm_monthly_cap_usd
    check(True, "AI budget default",
          f"${cap:.2f}/org/month" if cap > 0 else "unlimited (set "
          "MANTHANA_SERVER_LLM_MONTHLY_CAP_USD for hosted multi-tenant)", critical=False)

    orgs = store.list_orgs()
    actors = sum(len(store.list_actors(o.id)) for o in orgs)
    comps = sum(store.count_compactions(o.id) for o in orgs)
    invs = sum(len(store.list_invites(o.id)) for o in orgs)
    typer.echo(
        f"  • {len(orgs)} org(s) · {actors} actor(s) · {comps} released compaction(s) · "
        f"{invs} invite(s)"
    )
    if failed:
        raise typer.Exit(code=1)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
