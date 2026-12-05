# Contributing to Manthana

Thanks for helping build Manthana. This page covers what you need before your first pull request: where things live, how to run them, how work is planned, and the few rules we don't bend.

## What we're building

Manthana started as a team wiki written from Claude Code and Codex sessions. That part is live (v0.7.9). We're now growing it into an open-source AI coworker for teams: people work with it in shared Slack and web threads, it answers with sources using only what the asker is allowed to see, and corrections become reviewed wiki edits.

Start with these, in this order:

1. [`docs/superpowers/roadmap.md`](docs/superpowers/roadmap.md): what's done, what's next, version by version.
2. [`docs/superpowers/specs/2026-12-05-manthana-coworker-design.md`](docs/superpowers/specs/2026-12-05-manthana-coworker-design.md): the approved design. When it disagrees with your instinct, the design wins until we change the design.
3. [`docs/research/`](docs/research/): the reference product inventory, the current architecture, and the open-source building blocks we chose.
4. [`docs/superpowers/plans/`](docs/superpowers/plans/): task-by-task plans for each version. If you pick up work, pick it from here.

## Branches

| Branch | What it is |
|---|---|
| `main` | Released code, the public sites, and all planning docs. Always deployable. |
| `v0.8-foundation` | The version being built right now (accounts, permissions, worker, rooms and threads, staging). |
| `v0.9-ui` | The v0.9 web thread UI, built ahead against a mock API. Merges after v0.8. |
| `feat/*`, `fix/*` | Your work. Branch from the version branch you're contributing to. |

Open pull requests against the version branch, not `main`. A version merges to `main` when every task in its plan is done, reviewed, and has passed on staging.

## Setup

You need:

- [`uv`](https://docs.astral.sh/uv/) and Python 3.12
- Node 22.23 or newer (`site/` and `docs-site/` need it; `web/` works on any Node 22)
- PostgreSQL 14+ for the database tests. Docker works, or a local install.

```bash
git clone https://github.com/Jarus77/manthana.git
cd manthana
uv sync --all-packages            # all Python packages, editable

# Postgres for tests (any of these)
docker run --rm -d -p 127.0.0.1:55432:5432 -e POSTGRES_USER=manthana \
  -e POSTGRES_PASSWORD=manthana -e POSTGRES_DB=manthana postgres:16
export MANTHANA_TEST_POSTGRES_URL=postgresql+psycopg://manthana:manthana@127.0.0.1:55432/manthana
```

Without `MANTHANA_TEST_POSTGRES_URL` the Postgres half of the suite is skipped, not failed. Run it before you open a PR anyway.

## The gate

Every PR has to pass this locally and in CI:

```bash
uv run ruff check .
uv run pyright
uv run pytest
cd web && npm ci && npm run typecheck && npm run build   # plus `npx vitest run` on branches that have web tests
```

The full Python suite takes about a minute and a half.

## How we work

- **Pick a task from a plan.** Each task lists its files, interfaces and tests. If the plan is wrong for the real code, make the smallest correct change and say so in the PR.
- **Tests first.** Write the failing test, watch it fail, then make it pass. Never weaken or delete an existing test to get green; if a test is wrong, explain why in the PR.
- **Small commits** in conventional style: `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`.
- **Database changes go through Alembic migrations**, and they must keep working on existing data. The hosted pilot has real users.
- **Reviews look for:** real bugs, permission or tenant leaks, data-migration risk, hollow tests, and missing behaviour from the plan. Style nits are optional.

A lot of the code here is written with AI coding agents (Claude Code and Codex) working from these plans. Hold that code to the same bar as code a person wrote: read it, run it, question it.

## Working alongside other people and agents

Several people work on Manthana, each often with their own AI agent (Claude Code or Codex). The agents can't talk to each other directly, so GitHub is the shared channel. These rules keep two people, or two agents, from doing the same work or breaking each other's branches. If you are an AI agent reading this, follow them exactly.

**Before you start a task**

1. Pull the latest version branch and read the open issues and PRs: `gh issue list --label claimed` and `gh pr list`.
2. If a task is already `claimed`, pick another one, or comment on the issue to coordinate.
3. Claim yours. Open an issue titled `<version> task <N>: <task title>` (for example `v0.8 task 14: durable job queue`), or comment on an existing one. Add the labels `claimed` and the version label (`v0.8`, `v0.9`, ...), add `agent` if an agent is doing the work, and assign yourself.
4. Work on a branch named after the task, such as `feat/v0.8-task-14-job-queue`, created from the version branch.

**While you work**

- One task per branch, one branch per person or agent.
- If you change something another task depends on (a shared interface, a migration, an API shape), comment on that task's issue straight away.
- If you're stuck, add `blocked` and say exactly what you're waiting for.

**When you finish**

1. Push, open a PR into the version branch, link the issue (`Closes #N`), and add `needs-review`.
2. Leave a short handoff comment on the issue: what changed, anything surprising, and what the next task needs to know. Add `handoff` if it matters beyond this task.
3. Remove `claimed` once the PR is merged.

**Labels**

| Label | Meaning |
|---|---|
| `claimed` | Someone is working on it. Check the assignee and linked branch. |
| `blocked` | Waiting on another task, a decision or a credential. The comment says which. |
| `needs-review` | Done and pushed. Needs a review before merge. |
| `handoff` | A note the next person or agent should read. |
| `agent` | Opened or worked on by an AI coding agent. |
| `v0.8`, `v0.9`, ... | Which roadmap version it belongs to. |

Check for new comments and claims at the start of every task. The maintainer's own build agent follows the same rules.

## Rules we don't bend

1. **No real data in the repo.** Fixtures, screenshots, docs and site images use fictional names and projects only. Never capture a screen from a real workspace or a real customer's wiki.
2. **No secrets in the repo.** Keys live in environment variables or AWS Secrets Manager. If you leak one, say so straight away so it can be rotated.
3. **Permissions are checked as the person asking.** Any feature that reads data, posts a result or calls a tool must respect what that person can see, including in Slack previews, notifications and caches.
4. **Licences stay split.** `server/` is AGPL-3.0-or-later. `agent/`, `schemas/`, `collectors/`, `skills/`, `web/` and `site/` are Apache-2.0. Don't import server internals into an Apache package.
5. **User-facing copy reads like a person wrote it.** Plain words, no filler, no hype. Claim only what works today, and label anything that isn't live yet.
6. **No religious or mythological imagery** in the brand, site or app.

## UI and design

The brand lives in [`docs/brand/`](docs/brand/): colours, type, the bot mark and its states, and design tokens. The marketing site (`site/`, served at latentspaces.in) and the docs (`docs-site/`, served at docs.latentspaces.in) are static Astro projects. Clarity comes first: show the product and real use cases, not decoration.

Publishing the sites and deploying to AWS is done by the maintainers. Open a PR and we'll ship it.

## Questions

Open a GitHub issue or ask in the team chat. If something in these docs is wrong or out of date, fixing it is a welcome first PR.
