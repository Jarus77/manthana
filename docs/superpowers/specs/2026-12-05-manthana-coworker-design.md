# Manthana Coworker — design

Status: approved by owner · 2026-12-05 · Owner: Suraj Prasad
Research inputs: `docs/research/promptql-inventory.md` (parity checklist),
`docs/research/manthana-current-state.md`, `docs/research/oss-building-blocks.md`.

## 1. Intent

Users like Manthana. It shows them what teammates worked on, but it is
**passive**: "good to have, and after one day everyone forgets about it." It
waits to be read.

Manthana becomes an **open-source equivalent of PromptQL** ("the AI for
teamwork"). PromptQL's founders asked for this. It is not a new product.
Manthana grows into it, and the Wikipedia-style wiki stays at the centre. The
product shows up where the team already works, starting with Slack. It does
real work with the permissions of whoever asked. Every correction becomes a
reviewed, cited wiki edit, so the knowledge grows from daily use instead of
decaying.

Success means the full product at PromptQL parity, delivered as numbered
versions the owner presents to the founder. A demo is not enough. Parity is
measured against the inventory, not by feel.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1 Shared AI threads that several people and the bot work in: Slack first,
  then Manthana's own web app, then every other PromptQL surface.
- G2 An agent that does real work: it plans, runs code in a sandbox, uses
  connectors, and produces versioned artifacts and apps. It always acts as the
  asking person.
- G3 The "wants to learn" loop. A correction in a thread becomes a proposed wiki
  edit that a person reviews. Once accepted, it is used in every later
  authorized answer.
- G4 Keep and extend the **Wikipedia-style wiki**: articles with inline
  citations, Article / Talk / History tabs, revision history and revert,
  following and change notifications, scoped visibility. It stays the team's
  shared brain and the main destination for "View in Manthana" links.
- G5 Active, not noisy. Scheduled digests, alerts, prior-work nudges and
  answers in the flow give people a reason to come back every day.
- G6 Fully open source and self-hostable without any vendor account. A hosted
  instance runs on our AWS.

**Non-goals**
- Copying PromptQL's brand, name, logo or visual identity. Manthana keeps its
  own identity and encyclopedia design language.
- Compatibility with PromptQL's historical DDN / Program API / Playground
  contracts.
- WhatsApp and Discord until after v1.0. PromptQL's availability for these is
  unverified.

**Anti-goals** (failure even if it "works")
- A shared bot that leaks data across permissions, including in Slack unfurls,
  notifications, citations or cached replies.
- A bot that spams channels. Proactive behaviour is opt-in, rate-limited and
  useful.
- Breaking the live hosted instance or its existing customer org (LSIITB).
  Every migration keeps working on existing data.
- An "open-source" core that only works with a paid third-party service.

## 3. Constraints

- Licensing stays as today: server AGPL-3.0-or-later; agent, schemas and web
  client Apache-2.0. New Slack and worker code that imports server internals is
  AGPL. Anything shipped as a separate client talks HTTP.
- Stack stays as today: Python 3.12 uv workspace with a FastAPI server;
  Next.js 15 / React 19 web; Postgres (RDS) in hosted mode.
- Hosted infrastructure: AWS account 086561632645, us-east-1, ECS Fargate
  ARM64, Terraform in `Jarus77/manthana-infra`. Credits cover cost.
- Existing debts this design must pay early (from the current-state report):
  - The server has no real migrations (`metadata.create_all`).
  - Team and actor primary keys are global strings.
  - Background loops run inside every API process.
  - Wiki supersede has no base-version check.
- Work split: Codex writes, tests and reviews most of the code. Claude plans,
  briefs, checks against this design, and decides. The owner approves designs
  and version releases.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A** | **Extend Manthana natively, with plug-in points (chosen)** | Keeps the working wiki and teaching loop. Permissions and the learn loop are designed in. We own connectors, the permission broker, run recovery and sandbox ops. |
| B | Fork Onyx CE | Fast connectors, chat and Slack, but source-permission sync is enterprise-licensed. The core PromptQL promise would still be ours to build, inside a large foreign codebase with a second wiki to merge. |
| C | Hybrid with managed services | Breadth fast, but adds vendor custody, cost and an OSS core that leans on vendors. |

**Owner picked A on 2026-12-05.** Plug-in points from C are kept as interfaces
so we can reach PromptQL's 79 connectors and hosted sandboxes later without
making the open-source core depend on a vendor.

## 5. Architecture

```
 Slack / Teams / web / desktop / mobile / MCP / SDK / embeds
                         │  (all ingress authenticates a human principal)
                         ▼
   FastAPI server (API + SSE)  ──►  Postgres: threads, events, runs, wiki,
         │                         grants, artifacts, outbox, audit
         │ enqueue                       ▲
         ▼                               │
   Worker service(s): agent runs (LangGraph, checkpointed), schedules,
   alerts, consolidation, notification outbox delivery
         │                 │                     │
   Sandbox driver     Connector broker       Model router
   (E2B cloud |       (first-party adapters  (Anthropic, OpenAI-compat,
    local Docker)      | Nango/Composio       OpenRouter, local;
                       plug-in; per-user      LiteLLM optional)
                       encrypted grants)
```

**Core concepts** (separately addressable, tenant-scoped):
- org/project
- user (one stable human identity, linked to Slack, Google and Microsoft accounts)
- room and membership
- bot
- thread and event (ordered, replayable)
- run and checkpoint
- artifact and version
- wiki page, revision, citation and proposal
- connector, grant and approval
- schedule and trigger
- notification, through an outbox
- audit record

**Permission rule** (from the research):
- Authorize every retrieval and tool call as the asker, before the model sees
  any data.
- Separately check who may *see* a posted result. For restricted results, the
  shared Slack thread gets a neutral link, and opening it re-checks the reader.
- Writes need an approval bound to the exact payload, actor and expiry.
- A correction may only be published to an audience that can see its evidence.

**Plug-in interfaces**, each with an OSS default and an optional managed driver:
- `SandboxDriver`: local Docker for dev and self-host; E2B cloud for hosted. E2B
  self-host needs KVM, which Fargate lacks.
- `ConnectorAdapter`: first-party adapters; optional Nango or Composio driver.
- `ModelProvider`: extend the existing provider contract with streaming and tool
  calls.

**Existing Manthana pieces kept:**
- Laptop capture and compaction become one context source.
- The wiki and its teaching operations (edit, confirm, revert).
- Ask with citations.
- The founder MCP gateway, which becomes the project MCP server.
- Metering and per-org caps.
- The encyclopedia web design.

## 6. Environments and release flow

- **Staging**: `staging.latentspaces.in`. A separate ECS service on the same ALB
  (host rule) and VPC, with its own database on the existing RDS instance, its
  own secrets and its own Slack app. Every merge to `main` deploys here
  automatically. The owner can click through it at any time.
- **Production**: `api.latentspaces.in`. Deployed only from a version tag
  (`v0.8.0` …) after that version passes on staging. Prod Terraform changes are
  announced to the owner before apply.
- Each version ends with: all tests green, Codex review clean, a staging deploy,
  a Claude walkthrough in Chrome of the version's user flows, a parity-checklist
  update, and a short founder demo script.

## 7. Versions

Each version is a working, deployable product increment. The order follows the
inventory's dependency order, adjusted to get the "active" value to users
early. Exact contents are re-planned at each version boundary (§8).

| Version | Theme | Done when (observable on staging) |
|---|---|---|
| **v0.8** | Foundation | Staging live with auto-deploy. Real migrations (Alembic) running on a prod data copy. Tenant-scoped IDs. Worker service with a durable job queue; API processes run no background loops. Unified user identity with Slack + Google sign-in. Rooms, threads and events schema. Permission primitives with audit records. |
| **v0.9** | Slack Tag + web threads | @Manthana in a Slack channel answers in-thread from the wiki, with citations and a "View in Manthana" link. The same thread is live in the web app (SSE). Teammates @mention each other, the bot keeps context, and each turn runs as its asker. First active behaviour: opt-in daily digest and "someone already solved this" prior-work nudges. |
| **v0.10** | Wants to learn + wiki upgrade | A correction in a thread produces a "Manthana wants to learn" card with editable bullets → proposal → named reviewer accepts, edits or rejects with a base-version check → the next authorized answer uses it. Wiki gains Talk and History tabs, follow, change notifications (Slack + in-app inbox) and scoped pages. |
| **v0.11** | Agent runtime, sandbox, artifacts | The bot plans, runs code in a sandbox, shows its steps and assumptions, and returns tables, charts and HTML dashboards as named, versioned artifacts that can be reopened, rerun and referenced from other threads. Model choice per thread. |
| **v0.12** | Connectors + approvals | Guided connector setup: the agent reads the docs, walks through auth, then tests and verifies the connection. First set: GitHub, Postgres, Linear, Jira, Notion, Google Drive, Slack history, Snowflake/BigQuery. Per-user encrypted grants. Writes wait for approval and leave receipts. Two users asking the same question see only their own permitted data. |
| **v0.13** | Bots, rooms, room TV, apps | Persistent bots with their own computer (files, browser, terminal). Rooms group people, bots and context. The room TV shows cast apps and dashboards. The bot can build and publish small internal apps with built-in auth. |
| **v0.14** | Background work | Schedules, alerts/conditions, webhooks and inbound email wake runs while every client is closed. A run posts one actionable result to its thread. Metering, per-user budgets, and hand-off of coding tasks. |
| **v0.15** | Surfaces | Microsoft Teams Tag. Desktop app for macOS/Windows (wraps the web app). Mobile app (iOS/Android). Continuity: the same thread, artifact and identity on every surface, with notifications and external-guest boundaries. |
| **v0.16** | Developer platform | Project MCP server for Claude Code, Cursor and Codex. TypeScript and Python SDKs (threads, context, artifacts). Embeddable React chat with secure credentials. Public API docs. |
| **v0.17** | Enterprise | SSO/SAML and SCIM, an org role matrix, audit export, BYOC/self-host packaging (Helm + Terraform modules), revocation drills. |
| **v1.0** | Parity | Every CONFIRMED item in the inventory is either implemented or explicitly deferred with the owner's sign-off. Docs site and launch. |

## 8. The build loop (how we execute and stay on course)

For each version:
1. **Plan**: Claude writes the version plan (tasks, acceptance tests, parity
   items covered). Codex critiques it against this design and the inventory.
2. **Build**: Codex implements task by task on a branch, test-first, with small
   commits. Claude reviews diffs and summaries against the plan.
3. **Review**: Codex runs a separate review pass (`codex exec review`) for
   correctness, security and permission leaks. Findings are fixed before merge.
4. **Verify**: merge → staging deploy → Claude walks the user flows in Chrome →
   the owner can look too.
5. **Critique and re-plan**: a Codex critic compares what shipped with the
   inventory and this design and lists any drift. Claude updates the roadmap
   (`docs/superpowers/roadmap.md`, a living document) and re-plans the next
   version from top to bottom if needed.
6. **Release**: tag → prod deploy → founder demo script.

The loop repeats until v1.0's parity condition holds.

## 9. Decisions made for the builder

- Python worker with LangGraph for agent runs. Slack Bolt for Python. SSE for
  live threads. Alembic for migrations. A Postgres-backed job queue to begin
  with; no new queue service until load demands one.
- Hosted sandbox via E2B cloud behind `SandboxDriver`; local Docker driver for
  dev and self-host.
- The visual design extends Manthana's existing encyclopedia design system.
  PromptQL's UI is used only as an interaction reference (thread layout,
  learn cards, inline decisions, source pills).
- Desktop and mobile shells (Tauri / Electron, React Native / Expo) are chosen
  when v0.15 is planned.

## 10. Policies settled after the builder check

These are Claude's calls unless marked otherwise. Where PromptQL's documented
behaviour exists, we match it, because the owner asked for "exactly the
product".

1. **Existing customers.** Each existing org becomes one project, and its
   current wiki stays readable org-wide. Existing teams become rooms. One person
   can belong to several projects. Founder/manager tokens keep working
   read-only until that person signs in (Google or Slack) and is linked to a
   named user. Actions always need a named user.
2. **Who sees a posted answer (matches PromptQL).**
   - Everyone in a thread sees what the bot posts there, even if they couldn't
     run the query themselves.
   - The asker is warned before a shared thread receives results from sources
     the other members can't see. Private threads exist for sensitive work.
   - Anything that leaves the thread (unfurls, notifications, email, previews)
     carries a neutral link that re-checks the reader.
3. **Revocation and deletion.**
   - Accepted wiki statements stay, because they were reviewed for their
     audience.
   - A citation whose source was revoked or deleted shows "source no longer
     available" and is never re-fetched as another user.
   - Artifacts keep the version they had and are never silently rerun with
     someone else's grants.
   - A hard-delete request (purge) removes derived content too, using the
     existing purge path.
   - Provenance (source, actor, grant used) is recorded on every event from
     v0.8.
4. **Unattended work (matches PromptQL).**
   - A schedule, alert or webhook run acts as its creator, and grants are
     re-checked each time it fires.
   - An admin may instead assign a named service bot with fixed permissions.
   - Remembered approvals ("always allow this action type in this room") are
     supported, listed, and revocable.
   - If the creator leaves, their schedules pause and the room is notified.
5. **Wiki editorial rules (matches PromptQL).**
   - Any project member with edit rights may accept a learn proposal, including
     the person who triggered it: a human reviewing the AI's suggestion is the
     review.
   - Editors can still edit and revert directly. Every change is a revision
     with author and evidence.
   - Admins can require second-person review for chosen page scopes.
   - Proposals and edits both check the base version, so concurrent edits never
     fork a page silently.
6. **SQLite self-hosters.** SQLite stays supported for single-node installs.
   The job queue is an interface with a Postgres backend (`SKIP LOCKED`, several
   workers) and a SQLite backend (one worker). A documented, tested SQLite → Postgres
   migration command ships in v0.8.
7. **Proactive triggers in v0.9.**
   - Digests are opt-in per channel.
   - Prior-work nudges fire only in channels where an admin turned on "listen
     mode" and the bot is a member, and only match the org's wiki and released
     work.
   - Reading a person's own Slack history needs that person's separate opt-in
     (as PromptQL does).
   - Every proactive message type is rate-limited and has a per-channel and
     per-user mute.
8. **Parity gate for v1.0.**
   - Counts: every CONFIRMED *current-product* behaviour in the inventory.
   - Each connector counts once it has guided setup plus a verified read, and
     the writes PromptQL documents for it.
   - Upstream row and column grants are always enforced. Manthana-defined
     row/column policies for warehouses arrive in v0.17.
   - Excluded: historical DDN / Program API contracts, and non-software
     commitments (SLAs, forward-deployed engineers).
9. **Staging data (owner decision, 2026-12-05).** The v0.8 migration
   rehearsal restores the latest production RDS snapshot into the staging
   database inside our AWS account. It is deleted after the rehearsal. The
   owner confirmed the LSIITB org is their own data. Day-to-day staging runs on
   synthetic demo orgs.

## 11. Left to the builder

Table and module names, API shapes, test layout, the exact first connector
order inside v0.12, and how each version's plan breaks into tasks.
