"""Server SQLModel tables (multi-tenant: Org > Team > Actor; Project is a tag).

Distinct ``__tablename__``s (``released_compaction`` etc.) avoid any clash with
the local-agent tables on the shared SQLModel metadata. Same document-store
pattern as the local store: typed index columns + an authoritative ``data`` JSON.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlmodel import Field, SQLModel


class OrgRow(SQLModel, table=True):
    __tablename__ = "org"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    name: str
    created_at: str


class ProjectIdRow(SQLModel, table=True):
    """Permanent allocation. Deleting the org clears live_id and leaves the ID reserved."""

    __tablename__ = "project_id_registry"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    generation: str | None = None
    live_id: str | None = Field(default=None, foreign_key="org.id", ondelete="SET NULL",
                                unique=True)


class TeamRow(SQLModel, table=True):
    __tablename__ = "team"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    name: str


class ActorRow(SQLModel, table=True):
    __tablename__ = "actor"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org email
    org_id: str = Field(index=True)
    team_id: str = Field(index=True)
    display_name: str | None = Field(default=None)


class ProjectTeamRow(SQLModel, table=True):
    __tablename__ = "project_team"  # type: ignore[assignment]
    __table_args__ = (
        Index(
            "uq_project_team_onboarding_default", "org_id", unique=True,
            postgresql_where=text("onboarding_default"), sqlite_where=text("onboarding_default"),
        ),
    )
    org_id: str = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    id: str = Field(primary_key=True)
    name: str
    onboarding_default: bool = Field(
        default=False, sa_column_kwargs={"server_default": text("FALSE")}
    )


class ProjectActorRow(SQLModel, table=True):
    __tablename__ = "project_actor"  # type: ignore[assignment]
    org_id: str = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    id: str = Field(primary_key=True)
    team_id: str
    display_name: str | None = None


class DirectoryJournalRow(SQLModel, table=True):
    """Last observed legacy tuple, including a tombstone for a real DELETE."""

    __tablename__ = "directory_journal"  # type: ignore[assignment]
    org_id: str = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    kind: str = Field(primary_key=True)
    id: str = Field(primary_key=True)
    team_id: str | None = None
    label: str | None = None
    deleted: bool


class FoundationStateRow(SQLModel, table=True):
    __tablename__ = "foundation_state"  # type: ignore[assignment]
    id: int = Field(primary_key=True)
    phase: str
    orphan_count: int


class ReleasedCompactionRow(SQLModel, table=True):
    __tablename__ = "released_compaction"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    team_id: str = Field(index=True)
    actor: str = Field(index=True)
    project: str = Field(index=True)
    surface: str = Field(index=True)
    outcome: str = Field(index=True)
    started_at: str = Field(index=True)  # UTC ISO-8601
    kind: str = Field(index=True)
    released: bool = Field(default=False, index=True)
    tier_used: str | None = Field(default=None)
    est_cost_usd: float | None = Field(default=None)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class RawTranscriptRow(SQLModel, table=True):
    __tablename__ = "raw_transcript"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    compaction_id: str = Field(index=True)
    org_id: str = Field(index=True)
    object_key: str
    uploaded_at: str


class RawUploadIntentRow(SQLModel, table=True):
    """A key purge must erase even if publication never commits."""

    __tablename__ = "raw_upload_intent"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    compaction_id: str = Field(index=True)
    object_key: str


class ActionQueueRow(SQLModel, table=True):
    """Pending org action awaiting human approval (seam; empty in v1)."""

    __tablename__ = "action_queue"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    action_id: str = Field(index=True)
    org_id: str = Field(index=True)
    team_id: str | None = Field(default=None, index=True)
    status: str = Field(index=True)
    created_at: str
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class OrgConsentRow(SQLModel, table=True):
    """Org/admin-level consent registry (seam)."""

    __tablename__ = "org_consent"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    subject: str = Field(index=True)
    action_category: str = Field(index=True)
    state: str = Field(index=True)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class ReleasedCompactionVectorRow(SQLModel, table=True):
    """Cached embedding for a released compaction (semantic retrieval). Org-scoped;
    derived/regenerable. Only released compactions are ever embedded — the index can
    never contain unreleased/personal content."""

    __tablename__ = "released_compaction_vector"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::compaction_id
    org_id: str = Field(index=True)
    compaction_id: str = Field(index=True)
    dim: int
    text_hash: str = Field(index=True)
    vec: list[float] = Field(sa_column=Column(JSON, nullable=False))


class InviteRow(SQLModel, table=True):
    """Onboarding invite: an engineer redeems ``code`` at ``POST /v1/enroll`` for a team
    token — so the token itself never travels over Slack. ``actor`` bound = per-engineer
    (single-use); ``actor`` null = open team invite (the engineer supplies their email).
    ``uses_left`` bounds redemptions; ``expires_at`` bounds time."""

    __tablename__ = "invite"  # type: ignore[assignment]
    code: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    team_id: str = Field(index=True)
    actor: str | None = Field(default=None)  # bound identity, or None for an open invite
    uses_left: int = Field(default=1)
    expires_at: str  # UTC ISO-8601
    created_at: str
    redeemed_at: str | None = Field(default=None)


class FounderQueryAuditRow(SQLModel, table=True):
    """Audit trail of founder queries — who looked at what, and whether the
    answer was grounded/k-anon-met. Governance + after-the-fact investigation."""

    __tablename__ = "founder_query_audit"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    query: str  # the NL question (truncated)
    insufficient: bool = Field(index=True)  # withheld (k-anon/grounding) vs answered
    citation_count: int
    created_at: str = Field(index=True)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))  # cited ids, etc.


class LlmUsageRow(SQLModel, table=True):
    """Month-to-date server-side LLM usage per org (hosted quota accounting).

    One row per (org, month); counters are incremented atomically in SQL.
    New TABLE (not new columns on ``org``) so ``create_all`` upgrades existing DBs.
    """

    __tablename__ = "llm_usage"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::YYYY-MM
    org_id: str = Field(index=True)
    month: str = Field(index=True)  # UTC YYYY-MM
    calls: int = Field(default=0)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    est_cost_usd: float = Field(default=0.0)


class LlmUsagePurposeRow(SQLModel, table=True):
    """Month-to-date LLM spend per (org, purpose) — which PASS spent the money.

    Exists because the org-month bucket alone could not answer the only question
    that matters when a $25 cap stalls a whole org: which of enrich /
    consolidate / overview / founder / ask consumed it. The cap check stays on
    the whole-org bucket; this table is attribution, not enforcement.

    A NEW TABLE rather than a column on ``llm_usage`` because the server
    upgrades by ``create_all`` only — a new column would silently not exist in
    deployed databases.
    """

    __tablename__ = "llm_usage_purpose"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org::YYYY-MM::purpose
    org_id: str = Field(index=True)
    month: str = Field(index=True)
    purpose: str = Field(index=True)
    calls: int = Field(default=0)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    est_cost_usd: float = Field(default=0.0)


class OrgPrivacyRow(SQLModel, table=True):
    """Per-org privacy posture. ``open`` = consenting org: the founder sees named,
    per-individual results. ``k_anon`` = the original contract:
    de-identified, floor-gated aggregates. New TABLE so ``create_all`` upgrades
    existing DBs; absent row → the server default."""

    __tablename__ = "org_privacy"  # type: ignore[assignment]
    org_id: str = Field(primary_key=True)
    mode: str = Field(default="k_anon")


class OrgQuotaRow(SQLModel, table=True):
    """Per-org monthly LLM budget override (None/absent → server default cap)."""

    __tablename__ = "org_quota"  # type: ignore[assignment]
    org_id: str = Field(primary_key=True)
    monthly_cap_usd: float | None = Field(default=None)


class EnrichmentStateRow(SQLModel, table=True):
    """Per-compaction bookkeeping for the server-side enrichment pass.

    A digest arrives ``source="pending"`` with only its deterministic fields; the
    enrichment pass fills the qualitative ones. Metadata and raw upload are
    SEPARATE requests, so a pending digest may have neither a ``native_summary``
    nor a raw transcript yet — it must WAIT rather than burn a model call on
    nothing. This row is that waiting state, made observable:

      ``attempts``  — bounded by config.enrich_max_attempts
      ``state``     — "waiting" (no input yet) | "failed" (call/parse failed)
                      | "abandoned" (attempts or age exhausted — never retried)
      ``detail``    — last reason, for the admin enrichment view
      ``first_seen_at`` — age-out clock (config.enrich_max_age_days)

    Rows exist only for digests that did NOT enrich on the first try; a
    successfully enriched digest leaves no row (its ``source`` is the record).
    New TABLE so ``create_all`` upgrades existing DBs.
    """

    __tablename__ = "enrichment_state"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::compaction_id
    org_id: str = Field(index=True)
    compaction_id: str = Field(index=True)
    attempts: int = Field(default=0)
    state: str = Field(default="waiting", index=True)
    detail: str = Field(default="")
    first_seen_at: str
    updated_at: str


class PurgeAuditRow(SQLModel, table=True):
    """Audit trail of admin purges — what predicate ran, how much it matched, and
    how much it actually deleted. A dry run is audited too (``dry_run=True``,
    ``deleted=0``): knowing someone probed for deletable rows is itself of
    governance interest, and it makes the confirm step traceable to its preview."""

    __tablename__ = "purge_audit"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    org_id: str = Field(index=True)
    dry_run: bool = Field(index=True)
    matched: int = Field(default=0)
    deleted: int = Field(default=0)
    created_at: str = Field(index=True)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))  # selector + sample ids


class KnowledgeNoteRow(SQLModel, table=True):
    """One version of an org-wiki KnowledgeNote (append-only; versions are rows).

    Same document-store pattern as ``released_compaction``: typed index columns
    for page projections + the authoritative ``data`` JSON. ``project`` is the
    denormalized first ``entities.projects`` slug ("" = org-wide) — the
    Project-page index. New TABLE so ``create_all`` upgrades existing DBs.
    """

    __tablename__ = "knowledge_note"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::kn-xxxx
    org_id: str = Field(index=True)
    note_id: str = Field(index=True)
    kind: str = Field(index=True)
    scope: str = Field(index=True)  # "org" | "project:<slug>"
    project: str = Field(default="", index=True)
    status: str = Field(index=True)
    source: str = Field(index=True)
    updated_at: str = Field(index=True)  # UTC ISO — drives the "this week" feed
    created_at: str
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class ProjectOverviewStateRow(SQLModel, table=True):
    """Per-project bookkeeping for the project-overview generation pass.

    CONSOLIDATION shape (a positive ``done`` marker), not the enrichment shape
    (delete-on-success): there is no field on a project that flips to record
    "described", because a project is not a row anywhere — it is a string.

    ``contributors_hash`` is the entire cost control. It digests the exact set of
    compaction ids the current overview was written from, so the pass regenerates
    when the WORK changed rather than when the clock moved. Keyed on time
    instead, ten projects on an hourly loop would be ~87,000 model calls a year.

    ``state="human_held"`` records that a human has edited this overview: the
    pass then re-hashes for free and never calls a model for that project again.

    New TABLE, so ``create_all`` upgrades existing DBs without a migration.
    """

    __tablename__ = "project_overview_state"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::project
    org_id: str = Field(index=True)
    project: str = Field(index=True)
    contributors_hash: str = Field(default="", index=True)
    note_id: str = Field(default="")  # current overview note ("" = none written)
    state: str = Field(default="done", index=True)
    # done | failed | abandoned | human_held | insufficient
    attempts: int = Field(default=0)
    detail: str = Field(default="")
    updated_at: str


class KnowledgeEdgeRow(SQLModel, table=True):
    """A typed, evidenced relationship between two wiki objects.

    Exists because consolidation was already computing this and throwing it
    away: every adjudication builds a semantic neighbourhood and asks the model
    to label each candidate ``supports|contradicts|refines|unrelated``, and the
    old code turned each label into a note mutation and dropped the label. A
    "supports" became an evidence append indistinguishable from any other, and
    "unrelated" — the cheapest signal to keep and the most expensive to recompute
    — was simply ``continue``.

    ``evidence_id`` is not optional in spirit: it names the compaction or note
    that justifies the edge. An edge nobody can check is a claim the wiki cannot
    defend, and every connection surface in the UI already promises a "via".

    Same document-store shape as the rest: typed index columns for traversal,
    which is what makes a neighbourhood two indexed lookups instead of the
    Python scans ``graph.py`` does today. New TABLE, so ``create_all`` upgrades
    existing DBs without a migration.
    """

    __tablename__ = "knowledge_edge"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org::src::rel::dst — idempotent upsert key
    org_id: str = Field(index=True)
    src_type: str = Field(index=True)  # "note" | "session"
    src_id: str = Field(index=True)
    dst_type: str = Field(index=True)
    dst_id: str = Field(index=True)
    relation: str = Field(index=True)
    weight: float = Field(default=1.0)
    evidence_id: str = Field(default="")  # what justifies this edge
    created_at: str


class KnowledgeNoteVectorRow(SQLModel, table=True):
    """Cached embedding for a KnowledgeNote (mirror of the compaction vector
    cache). Derived/regenerable; keyed on (dim, text_hash) for staleness."""

    __tablename__ = "knowledge_note_vector"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::note_id
    org_id: str = Field(index=True)
    note_id: str = Field(index=True)
    dim: int
    text_hash: str = Field(index=True)
    vec: list[float] = Field(sa_column=Column(JSON, nullable=False))


class ConsolidationStateRow(SQLModel, table=True):
    """Per-compaction bookkeeping for the knowledge-consolidation pass.

    INVERTED vs enrichment_state: consolidation writes a ``done`` row for every
    successfully processed compaction — that row is how the pass finds
    unprocessed work (enriched AND no done-row), since ``source`` flips to
    "full"/"claude_summary" on enrichment and can't double as the consolidation
    marker. ``failed`` rows carry bounded ``attempts``; ``abandoned`` is
    terminal. New TABLE so ``create_all`` upgrades existing DBs.
    """

    __tablename__ = "consolidation_state"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # org-namespaced: org::compaction_id
    org_id: str = Field(index=True)
    compaction_id: str = Field(index=True)
    state: str = Field(default="done", index=True)  # done | failed | abandoned
    attempts: int = Field(default=0)
    detail: str = Field(default="")
    updated_at: str


class RevokedTokenRow(SQLModel, table=True):
    """A single revoked JWT, keyed by a hash of the token — never the token itself.

    The whole token model is stateless (signature + expiry, no jti), so the only
    way to kill ONE token without rotating the shared secret and logging out every
    engineer, agent, and founder is to remember it. We store sha256(token): enough
    to recognise the exact token on presentation, useless to anyone who reads the
    table. The decoded actor/org/scope are kept only for the operator's audit view
    and are best-effort (an already-expired token may not decode).

    New TABLE so ``create_all`` upgrades existing DBs without a migration.
    """

    __tablename__ = "revoked_token"  # type: ignore[assignment]
    token_hash: str = Field(primary_key=True)  # sha256 hex of the raw token
    revoked_at: str
    reason: str = Field(default="")
    revoked_by: str = Field(default="")  # who ran the revoke (admin/founder id)
    # Best-effort provenance, decoded when the token still parses — audit only.
    actor: str | None = Field(default=None)
    org_id: str | None = Field(default=None, index=True)
    scope: str | None = Field(default=None)
    expires_at: str | None = Field(default=None)


class IdentityRow(SQLModel, table=True):
    """A human who signs in through an identity provider (today: Google).

    This is the HUMAN half of the credential model, and it is deliberately not
    the same thing as an ``ActorRow``. An actor is a sync identity that the
    laptop daemon attributes captures to; an identity is a browser login with a
    role attached. One person usually has both, keyed by the same email, but a
    founder who never installs the CLI has only this row.

    ``id`` is provider-namespaced (``google:<sub>``) rather than the email,
    because Google's ``sub`` is the stable identifier — an email can be renamed
    or reassigned inside a Workspace, and we must not hand a new employee the
    previous holder's org on a rename.

    ``role`` is ``founder`` (full console for the org) or ``engineer`` (wiki
    only). Somebody joining an existing org always lands as ``engineer``:
    controlling a domain is not the same as being authorised to read everyone's
    costs and audit trail. A founder promotes them from the console.

    New TABLE so ``create_all`` upgrades existing DBs without a migration.
    """

    __tablename__ = "identity"  # type: ignore[assignment]
    id: str = Field(primary_key=True)  # "google:<sub>"
    email: str = Field(index=True)
    org_id: str = Field(index=True)
    role: str = Field(default="engineer", index=True)  # founder | engineer
    display_name: str | None = Field(default=None)
    created_at: str


class UserRow(SQLModel, table=True):
    __tablename__ = "users"  # type: ignore[assignment]
    incarnation: str | None = None
    id: str = Field(primary_key=True)
    email: str
    display_name: str | None = None
    created_at: str


class LinkedIdentityRow(SQLModel, table=True):
    __tablename__ = "linked_identities"  # type: ignore[assignment]
    __table_args__ = (CheckConstraint("provider IN ('google','slack','microsoft')"),)
    provider: str = Field(primary_key=True)
    issuer: str = Field(primary_key=True)
    subject: str = Field(primary_key=True)
    user_id: str = Field(foreign_key="users.id", ondelete="CASCADE", index=True)


class ProjectMembershipRow(SQLModel, table=True):
    __tablename__ = "project_memberships"  # type: ignore[assignment]
    __table_args__ = (
        CheckConstraint("role IN ('founder','engineer')"),
        ForeignKeyConstraint(
            ["org_id", "capture_actor_id"], ["project_actor.org_id", "project_actor.id"]
        ),
    )
    org_id: str = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE")
    user_id: str = Field(primary_key=True, foreign_key="users.id", ondelete="CASCADE", index=True)
    role: str
    created_at: str
    capture_actor_id: str | None = None


class RoomMembershipRow(SQLModel, table=True):
    __tablename__ = "room_memberships"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "room_id"], ["project_team.org_id", "project_team.id"],
                             ondelete="CASCADE"),
        ForeignKeyConstraint(
            ["org_id", "user_id"],
            ["project_memberships.org_id", "project_memberships.user_id"], ondelete="CASCADE",
        ),
        Index("ix_room_memberships_member", "org_id", "user_id"),
    )
    org_id: str = Field(primary_key=True)
    room_id: str = Field(primary_key=True)
    user_id: str = Field(primary_key=True)
    created_at: str


class ThreadRow(SQLModel, table=True):
    """``owner_user_id`` is immutable provenance, not an entitlement or a user FK."""

    __tablename__ = "threads"  # type: ignore[assignment]
    __table_args__ = (
        CheckConstraint("visibility IN ('private','shared')"),
        ForeignKeyConstraint(["org_id", "room_id"], ["project_team.org_id", "project_team.id"],
                             ondelete="CASCADE"),
    )
    org_id: str = Field(primary_key=True)
    room_id: str = Field(primary_key=True)
    id: str = Field(primary_key=True)
    owner_user_id: str
    visibility: str
    title: str
    next_seq: int = 1
    created_at: str


_FALSE = text("FALSE")  # the ``text`` column below shadows the function in the class body


class ThreadEventRow(SQLModel, table=True):
    """``text`` is cleared, and ``purged`` set, when a derived copy loses its source."""

    __tablename__ = "thread_events"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(["org_id", "room_id", "thread_id"],
                             ["threads.org_id", "threads.room_id", "threads.id"],
                             ondelete="CASCADE"),
        UniqueConstraint("org_id", "room_id", "thread_id", "seq"),
        UniqueConstraint("org_id", "room_id", "thread_id", "actor_user_id", "request_id"),
    )
    org_id: str = Field(primary_key=True)
    room_id: str = Field(primary_key=True)
    thread_id: str = Field(primary_key=True)
    id: str = Field(primary_key=True)
    seq: int
    actor_user_id: str
    source: str
    grant_used: str
    request_id: str
    text_hash: str
    text: str | None = None
    purged: bool = Field(default=False, sa_column_kwargs={"server_default": _FALSE})
    created_at: str


class EventSourceRow(SQLModel, table=True):
    """Which compactions a derived event was built from, inside one project."""

    __tablename__ = "event_sources"  # type: ignore[assignment]
    __table_args__ = (
        ForeignKeyConstraint(
            ["org_id", "room_id", "thread_id", "event_id"],
            ["thread_events.org_id", "thread_events.room_id", "thread_events.thread_id",
             "thread_events.id"], ondelete="CASCADE",
        ),
        Index("ix_event_sources_compaction", "org_id", "compaction_id"),
    )
    org_id: str = Field(primary_key=True)
    room_id: str = Field(primary_key=True)
    thread_id: str = Field(primary_key=True)
    event_id: str = Field(primary_key=True)
    compaction_id: str = Field(primary_key=True)


class ProjectAuditRow(SQLModel, table=True):
    __tablename__ = "project_audit"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    created_at: str
    org_id: str = Field(foreign_key="org.id", ondelete="CASCADE", index=True)
    user_id: str | None = None
    kind: str
    ingress: str
    action: str
    resource: str
    outcome: str
    grant_ref: str


_ACTIVE_MINE = text("kind = 'mine' AND state IN ('queued','running')")
_SCOPE_CHECK = (
    "(org_id IS NULL AND scope = 'system') OR (org_id IS NOT NULL AND scope = 'org:' || org_id)"
)


class JobRow(SQLModel, table=True):
    __tablename__ = "jobs"  # type: ignore[assignment]
    __table_args__ = (
        UniqueConstraint("scope", "kind", "key"),
        CheckConstraint(_SCOPE_CHECK),
        CheckConstraint("state IN ('queued','running','done','dead')"),
        Index("uq_active_mine", "org_id", unique=True,
              sqlite_where=_ACTIVE_MINE, postgresql_where=_ACTIVE_MINE),
        Index("ix_jobs_due", "state", "available_at"),
    )
    id: str = Field(primary_key=True)
    org_id: str | None = Field(foreign_key="org.id", ondelete="CASCADE", index=True)
    scope: str
    kind: str
    key: str
    payload: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    state: str
    created_at: float
    available_at: float  # next retry or expiration of the current lease, in Unix seconds
    attempts: int
    token: str | None = None
    worker: str | None = None
    error: str | None = None
    initiating_uid: str | None = None
    grant_fingerprint: str | None = None  # SHA-256 of the exact credential used at enqueue
    grant_revocation_key: str | None = None  # session-wide blocklist key for named grants
    grant_expires_at: int | None = None


class JobReceiptRow(SQLModel, table=True):
    __tablename__ = "job_receipts"  # type: ignore[assignment]
    job_id: str = Field(primary_key=True, foreign_key="jobs.id", ondelete="CASCADE")
    org_id: str = Field(primary_key=True, foreign_key="org.id", ondelete="CASCADE", index=True)
    item_key: str = Field(primary_key=True)


class ScheduleCursorRow(SQLModel, table=True):
    __tablename__ = "schedule_cursors"  # type: ignore[assignment]
    __table_args__ = (CheckConstraint(_SCOPE_CHECK),)
    scope: str = Field(primary_key=True)
    kind: str = Field(primary_key=True)
    org_id: str | None = Field(foreign_key="org.id", ondelete="CASCADE", index=True)
    next_due: float


class AuthStateRow(SQLModel, table=True):
    """One-use browser or claim record. Only project-specific claims have an org."""

    __tablename__ = "auth_state"  # type: ignore[assignment]
    id: str = Field(primary_key=True)
    binding: str
    expires_at: int = Field(index=True)
    consumed: bool
    details: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    org_id: str | None = Field(default=None, foreign_key="org.id", ondelete="CASCADE", index=True)


class OrgDomainRow(SQLModel, table=True):
    """Maps a work email domain to the org that claimed it first, so the
    second person from ``@acme.com`` is offered "join Acme" instead of silently
    creating a second, parallel org for the same company.

    Historical rows and claims written by old replicas default to unverified.
    Domain joins also require current proof of the applicant's mailbox.
    """

    __tablename__ = "org_domain"  # type: ignore[assignment]
    verified: bool = Field(default=False, sa_column_kwargs={"server_default": text("false")})
    domain: str = Field(primary_key=True)  # lowercased, no "@"
    org_id: str = Field(index=True)
    created_at: str


SERVER_TABLES = [
    OrgRow,
    ProjectIdRow,
    TeamRow,
    ActorRow,
    EventSourceRow,  # children of events, threads, rooms and memberships
    ThreadEventRow,
    RoomMembershipRow,
    ThreadRow,
    ProjectTeamRow,
    ProjectMembershipRow,
    AuthStateRow,
    ProjectAuditRow,
    JobReceiptRow,  # delete children before jobs
    JobRow,
    ScheduleCursorRow,
    UserRow,
    LinkedIdentityRow,
    ProjectActorRow,
    DirectoryJournalRow,
    FoundationStateRow,
    IdentityRow,
    OrgDomainRow,
    ReleasedCompactionRow,
    RawTranscriptRow,
    RawUploadIntentRow,
    ActionQueueRow,
    OrgConsentRow,
    FounderQueryAuditRow,
    ReleasedCompactionVectorRow,
    InviteRow,
    LlmUsageRow,
    LlmUsagePurposeRow,
    OrgQuotaRow,
    OrgPrivacyRow,
    EnrichmentStateRow,
    PurgeAuditRow,
    KnowledgeNoteRow,
    KnowledgeNoteVectorRow,
    KnowledgeEdgeRow,
    ConsolidationStateRow,
    ProjectOverviewStateRow,
    RevokedTokenRow,
]

__all__ = [
    "OrgRow",
    "ProjectIdRow",
    "TeamRow",
    "ActorRow",
    "ProjectTeamRow",
    "RoomMembershipRow",
    "ThreadRow",
    "ThreadEventRow",
    "EventSourceRow",
    "UserRow",
    "LinkedIdentityRow",
    "ProjectMembershipRow",
    "AuthStateRow",
    "ProjectAuditRow",
    "JobReceiptRow",
    "JobRow",
    "ScheduleCursorRow",
    "ProjectActorRow",
    "DirectoryJournalRow",
    "FoundationStateRow",
    "IdentityRow",
    "OrgDomainRow",
    "ReleasedCompactionRow",
    "RawTranscriptRow",
    "RawUploadIntentRow",
    "ActionQueueRow",
    "OrgConsentRow",
    "FounderQueryAuditRow",
    "ReleasedCompactionVectorRow",
    "InviteRow",
    "LlmUsageRow",
    "LlmUsagePurposeRow",
    "OrgQuotaRow",
    "OrgPrivacyRow",
    "EnrichmentStateRow",
    "PurgeAuditRow",
    "KnowledgeNoteRow",
    "KnowledgeNoteVectorRow",
    "ConsolidationStateRow",
    "KnowledgeEdgeRow",
    "ProjectOverviewStateRow",
    "RevokedTokenRow",
    "SERVER_TABLES",
]
