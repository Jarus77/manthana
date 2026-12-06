"""Project overviews — one note per project saying what the project IS.

A project slug is only ever the git repo directory name (`collectors/project.py`),
so the wiki had no way to say what `scribe` is beyond "a project in the LSIITB
organisation". That is a fact about the org, not a description of the project.

The description lives in a ``project_overview`` KnowledgeNote rather than a new
column, which buys the whole editorial contract for free: versioning, the teach
verbs so a human can correct it, append-only supersede chains, and
human-outranks-AI. Correcting a description is the same gesture as correcting any
other claim in the wiki.

Two properties do the heavy lifting:

  * **``contributors_hash`` is the cost control.** It digests the exact set of
    contributing compaction ids, so a pass regenerates when the WORK changed, not
    when the clock moved. Keyed on time instead, ten projects on an hourly loop
    would be ~87,000 model calls a year; keyed on this it is roughly one per
    project per burst of new work.
  * **A human-written overview is never regenerated, and never even costed.**
    Stronger than ``consolidate``'s law (which downgrades a `refines` against a
    human note to `contradicts`) and deliberately so: there is nothing to
    *dispute* about a page's own description — the human's version simply wins —
    and skipping before the call also saves the money.

Structure mirrors ``consolidate.py``: bounded batches, per-org ``MeteredProvider``
sharing the monthly cap, quota defers the org cleanly, the pass never raises, and
``build_overview_note`` is pure so the write path is testable without a model.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from manthana.schemas import (
    BaseCompaction,
    KnowledgeNote,
    NoteEntities,
    NoteKind,
    NoteSource,
    NoteStatus,
    body_char_cap,
)
from manthana.skills.projections import is_real_project

from .enrich.coerce import extract_json, str_list
from .fencing import ALREADY_PUBLISHED, lease_fence, plain_fence
from .graph import entity_edges
from .metering import MeteredProvider, QuotaExceededError
from .pages import _readable
from .store import NoteNotFoundError, OrgNotFoundError, StaleNoteError
from .teach import _note_id

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlmodel import Session
    from sqlmodel import Session as DBSession

    from .config import ServerConfig
    from .fencing import Fence
    from .jobs import JobLease
    from .llm import LLMProvider
    from .storage import ObjectStore
    from .store import ServerStore

_log = logging.getLogger(__name__)

#: States that mean "nothing to do unless the work changes".
_SETTLED = ("done", "human_held", "insufficient")

#: What a reader should be told about a project that has no article yet. These
#: exist because "it appears on the next pass" is a PROMISE, and two of the
#: pass's own states break it: ``insufficient`` and ``abandoned`` both record the
#: contributors hash and are then skipped forever, so the sentence would be a
#: standing lie on exactly the pages whose readers most need the truth.
ARTICLE_COMING = "coming"  # the pass will write one
ARTICLE_NO_SESSIONS = "no_sessions"  # nothing readable to write from yet
ARTICLE_TOO_THIN = "too_thin"  # judged insufficient, and nothing has changed since
ARTICLE_FAILED = "failed"  # attempts exhausted, and nothing has changed since


def article_outlook(
    store: ServerStore, config: ServerConfig, org_id: str, project: str
) -> str:
    """Whether an article is actually coming for a project that has none.

    Deliberately lives beside the pass rather than in ``pages.py``: it answers a
    question only the pass's own rules can answer, and if the two ever disagree
    the page starts lying again. It mirrors ``refresh_org_overviews``'s skip
    checks IN THE SAME ORDER, which is what makes the two asymmetric states
    readable:

      * ``insufficient`` is recorded WITH the contributors hash, so new work
        changes the hash and the project is described after all;
      * ``abandoned`` is checked before the hash is even looked at, so no amount
        of new work revives it — only ``clear_overview_state`` does.

    That asymmetry is deliberate (a verdict about thin work should expire; a
    string of hard failures should not re-spend money by itself), and it is
    exactly the sort of thing a page must not paper over.
    """
    comps = contributing_compactions(
        store, org_id, project, limit=config.overview_session_limit
    )
    if len(comps) < config.overview_min_sessions:
        return ARTICLE_NO_SESSIONS
    st = store.get_overview_state(org_id, project)
    if st is None:
        return ARTICLE_COMING
    if st.state == "abandoned" or (
        st.state == "failed" and st.attempts >= config.overview_max_attempts
    ):
        return ARTICLE_FAILED
    if st.state == "insufficient" and st.contributors_hash == contributors_hash(comps):
        return ARTICLE_TOO_THIN
    return ARTICLE_COMING


@dataclass
class OverviewStats:
    """Outcome of one pass, per the states an operator cares about."""

    written: int = 0
    skipped_unchanged: int = 0
    skipped_human: int = 0
    insufficient: int = 0
    failed: int = 0
    abandoned: int = 0
    quota_blocked: int = 0
    orgs: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "written": self.written,
            "skipped_unchanged": self.skipped_unchanged,
            "skipped_human": self.skipped_human,
            "insufficient": self.insufficient,
            "failed": self.failed,
            "abandoned": self.abandoned,
            "quota_blocked": self.quota_blocked,
            "orgs": self.orgs,
        }


def contributing_compactions(
    store: ServerStore, org_id: str, project: str, *, limit: int,
    db: DBSession | None = None,
) -> list[BaseCompaction]:
    """The evidence an overview is written from.

    Reuses the wiki's own display filter so the description is grounded in
    exactly what a reader sees, and drops unenriched digests because their
    ``task_intent`` is the engineer's literal first prompt rather than a summary
    — feeding those to the model would describe the project in terms of whatever
    someone happened to paste.
    """
    comps = _readable(
        store.query_compactions(org_id=org_id, project=project, limit=limit, db=db)
    )
    return [c for c in comps if str(getattr(c, "source", "")) != "pending"]


def contributors_hash(comps: Sequence[BaseCompaction]) -> str:
    """Digest of the exact contributing session set.

    Sorted, so ordering churn cannot trigger a rewrite. Ids ONLY, so re-enriching
    a session in place does not count as the project changing — a reworded
    approach on the same session is not a change to what the project is. Nothing
    time-varying may enter this: a timestamp here would regenerate every project
    on every interval, which is the failure mode this exists to prevent.
    """
    return hashlib.sha256("\n".join(sorted(c.id for c in comps)).encode()).hexdigest()[:16]


def _top_files(comps: Sequence[BaseCompaction], n: int = 20) -> list[str]:
    counter: Counter[str] = Counter()
    for c in comps:
        counter.update(getattr(c, "files_touched", None) or [])
    return [path for path, _count in counter.most_common(n)]


def _distinct(comps: Sequence[BaseCompaction], attr: str, n: int = 12) -> list[str]:
    seen: list[str] = []
    for c in comps:
        for value in getattr(c, attr, None) or []:
            if value not in seen:
                seen.append(value)
    return seen[:n]


def build_overview_prompt(
    project: str,
    org_id: str,
    comps: Sequence[BaseCompaction],
    *,
    prior_body: str = "",
) -> str:
    """The article prompt. Session lines deliberately OMIT the actor field — the
    rule against naming people is then unbreakable rather than merely
    instructed. The PRIOR article rides along so "What this is" can be copied
    verbatim and "Current state" rewritten against it, which is the whole
    living-article discipline: the stable section stays stable, the volatile
    section never accumulates."""
    lines = [
        "You maintain the LIVING ARTICLE for ONE software project in a startup's",
        "engineering wiki. The article is small and dense: a fresh session should",
        "read it in ten seconds and be caught up.",
        "",
        f"PROJECT: {project}",
        f"ORGANISATION: {org_id}",
        "",
    ]
    if prior_body.strip():
        lines += ["THE CURRENT ARTICLE (your starting point):", prior_body.strip(), ""]
    lines += [
        f"RECENT WORK ({len(comps)} sessions, newest first):",
    ]
    for c in comps:
        files = ", ".join((getattr(c, "files_touched", None) or [])[:8])
        lines.append(f"  - intent: {c.task_intent}")
        lines.append(f"    approach: {c.approach}")
        if files:
            lines.append(f"    files: {files}")
    lines += [
        "",
        f"MOST-TOUCHED FILES: {', '.join(_top_files(comps)) or '(none)'}",
        f"LANGUAGES: {', '.join(_distinct(comps, 'languages')) or '(unknown)'}",
        f"FRAMEWORKS: {', '.join(_distinct(comps, 'frameworks')) or '(unknown)'}",
        "",
        "Return ONLY a JSON object:",
        '{"what_this_is": "<1-2 sentences: what the project IS. Copy the previous',
        "                  version's text VERBATIM unless the work shows it has",
        '                  become wrong — this section is meant to be stable.>",',
        ' "current_state": ["4-6 short bullets describing where the work stands',
        '                   NOW. REWRITE this section completely each time — never',
        '                   append to the old bullets; stale bullets must vanish."],',
        ' "open_questions": ["0-4 bullets: unresolved questions or obvious next',
        '                    steps the sessions point at"],',
        ' "change_summary": "<ONE line, past tense: what changed since the previous',
        '                    version. This becomes a changelog entry.>",',
        ' "concepts": ["..."], "libraries": ["..."]}',
        "",
        "Rules:",
        "- Describe the PROJECT, not the sessions. Never write 'engineers worked",
        "  on...', never name a person, never give dates, session counts, costs or",
        "  activity levels — those are computed live on the page and would go",
        "  stale the moment they were written into a note.",
        "- Claim only what the evidence supports. Do not guess at a purpose the",
        "  files and intents do not show.",
        "- If the work shown is too thin to say what the project is, return exactly",
        '  {"insufficient": true} and nothing else.',
        "- No decisions, conventions, gotchas, failure patterns or benchmark",
        "  results — those are separate note kinds written by a different pass.",
        "- Plain declarative prose. No marketing language.",
    ]
    return "\n".join(lines)


def _clip(body: str) -> str:
    cap = body_char_cap(NoteKind.project_overview)
    if len(body) <= cap:
        return body
    return body[: cap - 12].rstrip() + " …[truncated]"


def compose_article_body(data: dict[str, Any]) -> str:
    """The article markdown from the model's sections. Pure.

    Section discipline is enforced by SHAPE: "Current state" is whatever the
    model returned this time — there is no append path — and the changelog is
    not part of the body at all (it is the version chain's change_summary
    lines), so the body cannot grow without bound.
    """
    what = str(data.get("what_this_is") or "").strip()
    state = [str(b).strip() for b in data.get("current_state") or [] if str(b).strip()]
    questions = [str(b).strip() for b in data.get("open_questions") or [] if str(b).strip()]
    if not what or not state:
        return ""
    parts = ["## What this is", "", what, "", "## Current state", ""]
    parts += [f"- {b}" for b in state]
    if questions:
        parts += ["", "## Open questions / next steps", ""]
        parts += [f"- {b}" for b in questions]
    return "\n".join(parts)


def build_overview_note(
    data: dict[str, Any],
    *,
    prior: KnowledgeNote | None,
    comps: Sequence[BaseCompaction],
    org_id: str,
    project: str,
    now: datetime,
) -> KnowledgeNote | None:
    """Pure: model output → a note version. None when the payload is unusable."""
    body = compose_article_body(data)
    if not body:
        return None
    title = str(data.get("title") or project).strip()[:200] or project
    status = (
        NoteStatus.established
        if prior is not None and prior.status == NoteStatus.established
        else NoteStatus.candidate
    )
    return KnowledgeNote(
        id=_note_id(),
        org_id=org_id,
        kind=NoteKind.project_overview,
        title=title,
        body=_clip(body),
        scope=f"project:{project}",
        entities=NoteEntities(
            projects=[project],
            files=_top_files(comps, n=10),
            libraries=str_list(data.get("libraries")),
            concepts=str_list(data.get("concepts")),
        ),
        evidence=[c.id for c in comps],
        actors=sorted({c.actor for c in comps if c.actor}),
        source=NoteSource.ai,
        status=status,
        confidence=0.5,
        version=(prior.version + 1) if prior else 1,
        supersedes=prior.id if prior else None,
        change_summary=(
            str(data.get("change_summary") or "").strip()[:200]
            or ("article created" if prior is None else "updated")
        ),
        created_at=now,
        updated_at=now,
    )


def _current_overview(
    store: ServerStore, org_id: str, project: str, *, db: Session | None = None
) -> KnowledgeNote | None:
    notes = store.query_notes(
        org_id,
        kind=str(NoteKind.project_overview),
        scope=f"project:{project}",
        exclude_superseded=True, db=db,
    )
    return notes[0] if notes else None


_STALE = "stale"


def refresh_org_overviews(
    store: ServerStore,
    provider: LLMProvider,
    config: ServerConfig,
    *,
    org_id: str,
    limit: int,
    now: datetime | None = None,
    fence: Fence | None = None,
) -> OverviewStats:
    """Refresh up to ``limit`` project overviews for one org.

    Provider failures never raise; ``LeaseLost`` from a worker fence does. The note,
    its edges and the state row land together, under a per-project lock, and only if
    the contributor set and the prior article are still what the model read.
    """
    now = now or datetime.now(UTC)
    stats = OverviewStats(orgs=[org_id])
    publish = fence or plain_fence(store)
    state = store.overview_state(org_id)
    written = 0

    for project in store.list_projects(org_id):
        if written >= limit:
            break
        if not is_real_project(project):
            continue

        comps = contributing_compactions(
            store, org_id, project, limit=config.overview_session_limit
        )
        if len(comps) < config.overview_min_sessions:
            continue  # nothing to describe; no state write, no call

        digest = contributors_hash(comps)
        st = state.get(project)
        if st is not None:
            if st.state == "abandoned":
                continue
            if st.contributors_hash == digest and st.state in _SETTLED:
                stats.skipped_unchanged += 1
                continue  # the work has not changed — NO MODEL CALL
            if st.state == "failed" and st.attempts >= config.overview_max_attempts:
                publish(
                    org_id, f"overview:{project}:abandon",
                    lambda db, p=project: store.mark_overview_abandoned(
                        org_id, p, detail="attempts exhausted", db=db
                    ),
                )
                stats.abandoned += 1
                continue

        prior = _current_overview(store, org_id, project)
        if prior is not None and prior.source == NoteSource.human:
            # A human wrote this description. It wins, permanently — and
            # recording the hash means we never even price the call again.
            publish(
                org_id, f"overview:{project}:human",
                lambda db, p=project, h=digest, nid=prior.id: store.mark_overview_done(
                    org_id, p, contributors_hash=h, note_id=nid, state="human_held", db=db
                ),
            )
            stats.skipped_human += 1
            continue

        try:
            raw = provider.complete(
                build_overview_prompt(
                    project, org_id, comps,
                    prior_body=prior.body if prior is not None else "",
                )
            )
        except QuotaExceededError:
            stats.quota_blocked += 1
            return stats  # defer the whole org; retry next interval
        except Exception as exc:  # noqa: BLE001 - a bad call must not kill the pass
            _log.exception("overview: model call failed for %s/%s", org_id, project)
            failure = str(exc)
            publish(
                org_id, f"overview:{project}:failed",
                lambda db, p=project, why=failure: store.record_overview_failure(
                    org_id, p, detail=why, db=db
                ),
            )
            stats.failed += 1
            continue

        data = extract_json(raw)
        if not data:
            publish(
                org_id, f"overview:{project}:failed",
                lambda db, p=project: store.record_overview_failure(
                    org_id, p, detail="no JSON in response", db=db
                ),
            )
            stats.failed += 1
            continue

        def still_current(db: DBSession, p: str, h: str, read: KnowledgeNote | None) -> str:
            """Re-check under the project lock. Returns '' when the inputs still hold."""
            store.lock_overview_project(db, org_id, p)
            fresh = contributing_compactions(
                store, org_id, p, limit=config.overview_session_limit, db=db
            )
            if contributors_hash(fresh) != h:
                return _STALE
            head = _current_overview(store, org_id, p, db=db)
            if head is not None and head.source == NoteSource.human:
                store.mark_overview_done(
                    org_id, p, contributors_hash=h, note_id=head.id, state="human_held",
                    db=db,
                )
                return "human_held"
            if head != read:
                return _STALE  # another job or a person published first
            return ""

        if data.get("insufficient"):
            # Record the hash so this does not retry until new work lands.
            def settle_thin(db: DBSession, p=project, h=digest, read=prior) -> str:
                blocked = still_current(db, p, h, read)
                if blocked:
                    return blocked
                store.mark_overview_done(
                    org_id, p, contributors_hash=h,
                    note_id=read.id if read else "", state="insufficient", db=db,
                )
                return "insufficient"

            outcome = publish(org_id, f"overview:{project}:done", settle_thin)
            if outcome in ("insufficient", ALREADY_PUBLISHED):
                stats.insufficient += 1
            elif outcome == "human_held":
                stats.skipped_human += 1
            continue

        note = build_overview_note(
            data, prior=prior, comps=comps, org_id=org_id, project=project, now=now
        )
        if note is None:
            publish(
                org_id, f"overview:{project}:failed",
                lambda db, p=project: store.record_overview_failure(
                    org_id, p, detail="unusable payload", db=db
                ),
            )
            stats.failed += 1
            continue

        def land(
            db: DBSession, p=project, h=digest, read=prior, article=note
        ) -> str:
            store.lock_wiki_project(org_id, db=db, exclusive=read is None)
            blocked = still_current(db, p, h, read)
            if blocked:
                return blocked
            if not store.wiki_sources_present(org_id, article.evidence, db=db):
                return _STALE
            if read is None:
                store.insert_note(article, db=db)
            else:
                store.lock_live_note(read.id, org_id, expected=read, db=db)
                store.supersede_note(read.id, article, org_id, db=db)  # append-only chain
            store.add_edges(org_id, entity_edges(article), db=db)
            store.mark_overview_done(
                org_id, p, contributors_hash=h, note_id=article.id, db=db
            )
            return "written"

        try:
            outcome = publish(org_id, f"overview:{project}:done", land)
        except (StaleNoteError, NoteNotFoundError, OrgNotFoundError):
            continue  # rolled back: a later pass can reconsider the current article
        if outcome in ("written", ALREADY_PUBLISHED):
            stats.written += 1
            written += 1
        elif outcome == "human_held":
            stats.skipped_human += 1
        # _STALE: inputs moved during the call; the next pass re-reads and retries.

    return stats


def overview_provider_for(
    store: ServerStore, config: ServerConfig, inner: LLMProvider
) -> Callable[[str], LLMProvider]:
    """Per-org metered provider — shares the monthly cap with the other passes."""

    def _for(org_id: str) -> LLMProvider:
        cap = store.get_org_quota(org_id)
        if cap is None:
            cap = config.llm_monthly_cap_usd
        return MeteredProvider(inner, store, org_id, cap, purpose="overview")

    return _for


def run_overview_pass(
    store: ServerStore,
    config: ServerConfig,
    provider_for: Callable[[str], LLMProvider],
    *,
    now: datetime | None = None,
    fence: Fence | None = None,
) -> OverviewStats:
    """One whole-pass sweep across every org."""
    total = OverviewStats()
    remaining = config.overview_max_per_pass
    for org in store.list_orgs():
        if remaining <= 0:
            break
        stats = refresh_org_overviews(
            store, provider_for(org.id), config, org_id=org.id, limit=remaining, now=now,
            fence=fence,
        )
        total.written += stats.written
        total.skipped_unchanged += stats.skipped_unchanged
        total.skipped_human += stats.skipped_human
        total.insufficient += stats.insufficient
        total.failed += stats.failed
        total.abandoned += stats.abandoned
        total.quota_blocked += stats.quota_blocked
        if stats.written or stats.failed:
            total.orgs.append(org.id)
        remaining -= stats.written
    return total


def run_overview_job(
    lease: JobLease, store: ServerStore, config: ServerConfig, blobs: ObjectStore
) -> dict[str, int]:
    """Worker handler for ``overview``: the periodic sweep or one org's one-shot."""
    from .jobs import open_queue
    from .llm import make_consolidate_provider, make_provider

    inner = (
        make_consolidate_provider(config) if config.enable_project_overview
        else make_provider(config)
    )
    provider_for = overview_provider_for(store, config, inner)
    fence = lease_fence(store, open_queue(store.engine), lease)
    if lease.org_id is None:
        stats = run_overview_pass(store, config, provider_for, fence=fence)
    else:
        stats = refresh_org_overviews(
            store, provider_for(lease.org_id), config, org_id=lease.org_id,
            limit=max(1, config.overview_max_per_pass), fence=fence,
        )
    return {key: value for key, value in vars(stats).items() if isinstance(value, int)}


__all__ = [
    "ARTICLE_COMING",
    "ARTICLE_FAILED",
    "ARTICLE_NO_SESSIONS",
    "ARTICLE_TOO_THIN",
    "OverviewStats",
    "article_outlook",
    "build_overview_note",
    "build_overview_prompt",
    "contributing_compactions",
    "contributors_hash",
    "overview_provider_for",
    "refresh_org_overviews",
    "run_overview_job",
    "run_overview_pass",
]
