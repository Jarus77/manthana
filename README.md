# Manthana

**Your team already solved it. Manthana knows where.**

Website: **[latentspaces.in](https://latentspaces.in)** · Docs: **[docs.latentspaces.in](https://docs.latentspaces.in)** · Hosted pilot: **[api.latentspaces.in](https://api.latentspaces.in)** · Contributing: **[CONTRIBUTING.md](CONTRIBUTING.md)**

## Where the project is

**Live today (v0.7.9):** a team wiki written from your engineers' Claude Code and Codex sessions, with answers that cite the session behind them.

**Being built:** an open-source AI coworker for teams. People work with it in shared Slack and web threads. It answers with sources, using only what the person asking is allowed to see, and when someone corrects it, the correction becomes a reviewed wiki edit the whole team benefits from.

| Version | What it adds | Status |
|---|---|---|
| v0.8 | Accounts and sign-in, permissions and audit, background worker, rooms and threads, staging | In progress (`v0.8-foundation`) |
| v0.9 | `@Manthana` in Slack, live threads on the web, daily digests | Planned; web UI started (`v0.9-ui`) |
| v0.10 | Corrections become reviewed wiki edits; Talk and History tabs, follow, notifications | Planned |
| v0.11–v1.0 | Agent that runs code, connectors, bots and rooms, schedules, Teams/desktop/mobile, SDKs, enterprise | Roadmap |

Full roadmap: [`docs/superpowers/roadmap.md`](docs/superpowers/roadmap.md). Design: [`docs/superpowers/specs/`](docs/superpowers/specs/). Task plans: [`docs/superpowers/plans/`](docs/superpowers/plans/).

## How it works today

Manthana captures the sessions your engineers are already having with Claude Code
and Codex, distills each finished one into a typed, cited digest, and grows a
small living article per project on top of them. Nobody writes documentation.
Nobody is surveilled.

Everything starts on the laptop: capture is local, compaction is local and
deterministic (it spends no tokens), and nothing syncs until the engineer
releases it. Personal-mode sessions never leave the machine at all. Free text is
redacted on the way out, and the founder's raw drill-down is audited every time
it's used.

**→ [Documentation](https://docs.latentspaces.in)** · [in this repo](docs/README.md)

| You are… | Start here |
|---|---|
| A **founder or admin** setting this up for a team | [docs/founders/](docs/founders/index.md) |
| An **engineer** who was sent an invite | [docs/engineers/](docs/engineers/index.md) |
| **On your own** — no server, no API key | [docs/solo/](docs/solo/index.md) |
| **Self-hosting** the server | [docs/self-hosting/](docs/self-hosting/index.md) |

Reference: [CLI](docs/reference/cli.md) ·
[Environment variables](docs/reference/environment.md) ·
[How it works](docs/reference/architecture.md) ·
[Privacy & security](docs/reference/privacy.md) ·
[Troubleshooting](docs/troubleshooting.md)

---

## Start

Pick the one that describes you. Each is the whole setup, not a first step.

### 1. Founder — use the hosted server, install nothing

Sign in at **<https://api.latentspaces.in>** with Google. You get an organization
and a one-line invite to send your engineers. About a minute, no card, no call.

That is the entire setup. Skip to step 2 and send your engineers the line the
welcome page prints.

### 2. Engineer — you were sent an invite

```bash
curl -LsSf https://github.com/Jarus77/manthana/releases/latest/download/install.sh | sh
manthana setup mia_…        # the one-liner you were sent
```

Two lines, and you are done. Nothing to configure, no account to create. Your
finished sessions start appearing in the team wiki after you release them.

### 3. Self-hosting — your own server

Tailscale is the shortest path: a secure team server with no domain and no
certificates.

```bash
curl -LsSf https://github.com/Jarus77/manthana/releases/latest/download/install.sh | sh -s server
manthana-server serve --tailscale
manthana-server enroll acme platform --open --server-url https://<machine>.<tailnet>.ts.net
```

Send the printed `manthana setup …` line to each engineer. Other deploy paths —
your own domain behind Caddy, the full Docker stack, Kubernetes — are in
[docs/self-hosting/](docs/self-hosting/index.md).

### 4. Just looking

Run the whole flow locally, no infrastructure and no permanent changes:

```bash
./scripts/quickstart_demo.sh      # the capture → digest → wiki loop, end to end
./scripts/preview_wiki.sh         # the web UI against a seeded throwaway database
```

---

## Two things to know before you judge the output

**A self-hosted server does no LLM work until you turn it on.** Enrichment,
consolidation, and project overviews all default to off, because each is a
background loop that spends real money — so out of the box you get faithful
digests and no wiki articles. The hosted server at `api.latentspaces.in` has them
on, which is why articles appear there without you doing anything. See
[privacy & budgets](docs/founders/privacy-and-budgets.md).

**What an engineer TELLS the AI is captured too, not just what the AI did.**
When a session shows someone working something out — a constraint they already
knew, a correction with a reason — that judgment becomes a cited note in their
name. It is the one thing in a session that cannot be re-derived by running the
work again. Same rules as everything else: personal sessions never sync, nothing
leaves unreleased, free text is redacted on the way out. Say this out loud when
you roll Manthana out; "we keep what the AI did" and "we keep what you told it"
are different sentences and your team will notice which one is true.

**Cross-engineer features need ≥4 contributors.** The k-anonymity floor withholds
aggregates that could re-identify someone, so with three people most org-wide
output is empty by design. Onboard the team, not one person.

---

## Repository layout

```
schemas/      manthana-schemas     (Apache-2.0)  Pydantic models + JSON Schema mirror
collectors/   manthana-collectors  (Apache-2.0)  per-surface transcript adapters
skills/       manthana-skills      (Apache-2.0)  skill miner (shared by agent + server)
agent/        manthana             (Apache-2.0)  local agent + `manthana` CLI
server/       manthana-server      (AGPL-3.0)    org server + founder console
web/          Next.js wiki client  (Apache-2.0)  the browser UI engineers read
site/         marketing site       (Apache-2.0)  latentspaces.in (static Astro)
docs-site/    documentation site   (Apache-2.0)  docs.latentspaces.in (Astro Starlight, built from docs/)
deploy/       Caddyfile + k8s manifests
docs/         user documentation
  superpowers/  roadmap, approved design, version plans, build progress
  research/     reference product inventory, current architecture, OSS building blocks
  brand/        brand book, bot character, design tokens
spec/         internal design log   ·  tests/  cross-package tests
```

AWS infrastructure (Terraform) lives in a separate private repository, `Jarus77/manthana-infra`.

All Python packages share the PEP 420 namespace `manthana` but are separately
distributable, so the AGPL (server) / Apache (everything the engineer runs) split
is real.

## Development

Requires [`uv`](https://docs.astral.sh/uv/) (Python 3.11+), Node 22 (22.23+ for `site/` and `docs-site/`), and optionally PostgreSQL for the database half of the tests (`MANTHANA_TEST_POSTGRES_URL`, see [CONTRIBUTING.md](CONTRIBUTING.md)).

```bash
uv sync --all-packages                                     # install all members editable
uv run ruff check . && uv run pyright && uv run pytest     # the gate
uv sync --extra embeddings                                 # optional: bge-large embeddings
cd web && npm install && npm run build                     # the client (also type-checks)
```

`uv sync` without `--all-packages` prunes the workspace members and leaves the
test suite unable to import them — the failure looks like broken code and is not.

To see a change in a browser, `./scripts/preview_wiki.sh` starts the server and
the client against a seeded throwaway database and prints the URL.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) first. In short: pick a task from a version plan, branch from the version branch (currently `v0.8-foundation`), write the test first, keep the gate green, and never commit real data or secrets.

## Licensing

Dual-licensed by component — see [`LICENSE`](LICENSE). The server is
**AGPL-3.0-or-later**; all client tooling is **Apache-2.0**. Portions derive from
[ECC](https://github.com/affaan-m/ecc) (MIT, © 2026 Affaan Mustafa); see
[`NOTICE`](NOTICE).
