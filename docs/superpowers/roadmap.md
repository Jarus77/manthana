# Manthana coworker — roadmap and what's left

Living document (design §8). Updated 2026-12-05 23:00 IST. Status detail: `progress.md`.

## Done

- Prod back up (v0.7.9 on `api.latentspaces.in`).
- Design approved. PromptQL parity research done (inventory, current state, OSS building blocks).
- Brand: direction "Marginalia", the bot character, tokens.
- Main site live: `latentspaces.in`, "The Churning". The company page moved to `labs.latentspaces.in`. Docs live at `docs.latentspaces.in`.
- v0.8 plans written (app: 32 tasks; infra: 19 steps). v0.9 plan written (21 tasks).

## What's left, by version

Estimates assume one sequential runner. A task takes roughly 25–40 minutes including review. These numbers are rough.

| Version | What it delivers | Status | Rough size |
|---|---|---|---|
| **v0.8 Foundation** | Real DB migrations, tenant-safe IDs, accounts with Google/Slack sign-in, permissions and audit, wiki edit-conflict guard, background worker and job queue, rooms/threads/events, SQLite→Postgres, staging and prod deploy pipeline, migration rehearsal | App tasks 1–6 of 32 done. Infra steps 1–4 prepared (5–6 running) | ~13–15 h of app work left, plus owner applies |
| **v0.9 Slack + live threads** | `@Manthana` in Slack answers with citations as the asker. The same thread lives in the web app. Daily digests, prior-work nudges, mutes | Plan ready (21 tasks) | ~10–12 h + owner's Slack app |
| **v0.10 Wants to learn + wiki upgrade** | Corrections become learn cards, then reviewed wiki edits. Talk/History tabs, follow, notifications, scoped pages | Not planned yet | ~1–1.5 days |
| **v0.11 Agent, sandbox, artifacts** | The bot plans, runs code in a sandbox, and makes versioned tables/charts/dashboards. Model picker per thread | Not planned | ~1.5 days |
| **v0.12 Connectors + approvals** | Guided setup for GitHub, Postgres, Linear, Jira, Notion, Drive, Slack history, Snowflake/BigQuery. Per-user grants. Writes need approval | Not planned | ~2 days |
| **v0.13 Bots, rooms, room TV, apps** | Persistent bots with their own computer. Rooms, a shared TV, internal apps | Not planned | ~1.5–2 days |
| **v0.14 Background work** | Schedules, alerts, webhooks, inbound email. Metering and budgets | Not planned | ~1 day |
| **v0.15 Surfaces** | Teams, desktop app, mobile app, cross-surface continuity | Not planned | ~2 days |
| **v0.16 Developer platform** | Project MCP server, TS/Python SDKs, embeddable chat, API docs | Not planned | ~1 day |
| **v0.17 Enterprise** | SSO/SAML, SCIM, roles, audit export, self-host packaging (Helm/Terraform) | Not planned | ~1.5 days |
| **v1.0 Parity** | Every confirmed PromptQL behaviour shipped or explicitly deferred. Launch | — | audit + fixes |

Total to v1.0: roughly 2–3 weeks of continuous autonomous running if nothing big goes wrong. Each version is re-planned when the previous one ships.

## How we go faster (parallel lanes)

1. **Lane A — v0.8 app** (sequential: the migration chain and shared files make parallel work conflict). Runner: `run_tasks3.sh`.
2. **Lane B — v0.8 infra**, prepare-only. Steps 5–8B as Terraform + runbook. The owner applies, or explicitly asks Claude to.
3. **Lane C — v0.9 web thread UI ahead of time** (v0.9 tasks 13–14 front-end only). Branch `v0.9-ui`, against the wire formats in the v0.9 plan header, with a mocked API. Merges when the backend lands.
4. **Lane D — docs site rebrand**: docs.latentspaces.in gets the latentspaces.in look, with humanised copy.
5. **Lane E — plan ahead**: draft and critique the v0.10 plan (learn loop + wiki upgrade) now, so v0.10 starts the moment v0.9 ships.

## Needs the owner

1. **Staging AWS applies**: `manthana-infra/docs/plans/v0.8-pending-applies.md`. Run them, or tell Claude explicitly to apply them.
2. **Google OAuth client for staging**: callback `https://staging.latentspaces.in/ui/auth/google/callback`.
3. **Slack app** in a test workspace, for v0.9 (manifest will be generated). Plus its bot token/signing secret.
4. **Occasional `aws login`** when the session expires.
