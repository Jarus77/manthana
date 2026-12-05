"""Wiki publication races on independent connections in an active project.

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from auth_helpers import named_member_token
from fastapi.testclient import TestClient
from manthana.schemas import NoteStatus
from manthana.server import ServerConfig, create_app
from manthana.server.auth import issue_founder_token
from manthana.server.consolidate import consolidate_org
from manthana.server.llm import MockProvider
from manthana.server.storage import InMemoryObjectStore
from manthana.server.tables import KnowledgeEdgeRow, ProjectAuditRow
from manthana.server.teach import confirm, edit
from manthana.skills.embed import HashingEmbedder
from sqlalchemy import event
from sqlmodel import Session, select
from test_consolidate import _comp, _note


@pytest.fixture
def wiki(head_store):
    config = ServerConfig(jwt_secret="x" * 40, admin_token="adm")
    head_store.create_org("o1", "Project")
    head_store.upsert_note(_note())
    token = named_member_token(head_store, config.jwt_secret, "o1", "uid-123", "engineer")
    client = TestClient(create_app(config, head_store, InMemoryObjectStore(), MockProvider("{}")),
                        follow_redirects=False)
    client.cookies.set("manthana_admin", token)
    return client, head_store, config


def post(client, mount, verb, note_id="kn-1", **fields):
    if mount == "json":
        path = "/ui/api/wiki/notes"
        if verb != "new":
            path += f"/{note_id}/{verb}"
        return client.post(path, json={"org_id": "o1", **fields})
    return client.post(f"/ui/note/{verb}", data={"org_id": "o1", "note_id": note_id, **fields})


def test_edit_and_revert_compete_across_mounts(wiki):
    client, store, _ = wiki
    prior = edit(store, "o1", "kn-1", author="historical", title="v2", body="second")
    gate = Barrier(2, timeout=5)

    def submit(mount, verb, fields):
        gate.wait()
        return post(client, mount, verb, prior.id, **fields)

    with ThreadPoolExecutor(max_workers=2) as pool:
        editing = pool.submit(submit, "json", "edit", {"title": "v3", "body": "third"})
        reverting = pool.submit(submit, "html", "revert", {"to_version_id": "kn-1"})
        responses = [f.result(timeout=10) for f in (editing, reverting)]
    assert [r.status_code for r in responses] in ([200, 409], [409, 303])
    head, = store.query_notes("o1")
    assert head.id in next(r.text for r in responses if r.status_code == 409)
    assert head.supersedes == prior.id and head.version == 3
    assert head.author == "uid-123" and head.evidence == ["c0"]
    assert len(store.note_history(head.id, "o1")) == 3
    with Session(store.engine) as db:
        allowed = db.exec(select(ProjectAuditRow).where(ProjectAuditRow.outcome == "allow")).all()
        assert [(a.user_id, a.action) for a in allowed] == [("uid-123", "wiki.teach")]


@pytest.mark.parametrize("mount", ["html", "json"])
def test_conflicts_and_hidden_targets(wiki, mount):
    client, store, _ = wiki
    store.create_org("o2", "Other")
    store.upsert_note(_note("foreign").model_copy(update={"org_id": "o2"}))
    store.upsert_note(_note("sibling"))
    assert post(client, mount, "revert", to_version_id="sibling").status_code == 404
    for missing in ("unknown", "foreign"):
        assert post(client, mount, "confirm", missing).status_code == 404
    for verb, fields in [("confirm", {}), ("edit", {"title": "x", "body": "y"}),
                         ("revert", {"to_version_id": "kn-1"})]:
        wrong = post(client, mount, verb, base_version=7, **fields)
        assert wrong.status_code == 409 and "kn-1" in wrong.text
    first = edit(store, "o1", "kn-1", author="uid-abc", title="first", body="first")
    head = edit(store, "o1", first.id, author="uid-abc", title="current", body="current")
    stale = post(client, mount, "confirm")
    assert stale.status_code == 409 and head.id in stale.text
    assert store.get_note("kn-1", "o1").status == NoteStatus.superseded


@pytest.mark.parametrize("mount", ["html", "json"])
def test_shared_and_admin_writers_denied_and_audited(wiki, mount):
    client, store, config = wiki
    for token in ("adm", issue_founder_token(config.jwt_secret, org_id="o1")):
        client.cookies.set("manthana_admin", token)
        assert post(client, mount, "edit", title="x", body="y").status_code == 403
    with Session(store.engine) as db:
        assert {a.kind for a in db.exec(select(ProjectAuditRow)).all()
                if a.outcome == "deny" and a.action == "wiki.teach"} == {"operator", "legacy"}
    assert store.query_notes("o1") == [_note()]


def test_audit_failure_rolls_back_note_and_edges(wiki):
    client, store, _ = wiki

    def fail_audit(*args):
        raise RuntimeError("audit unavailable")

    event.listen(ProjectAuditRow, "before_insert", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="audit unavailable"):
            post(client, "json", "edit", title="uncommitted", body="uncommitted")
    finally:
        event.remove(ProjectAuditRow, "before_insert", fail_audit)
    assert store.query_notes("o1", exclude_superseded=False) == [_note()]
    with Session(store.engine) as db:
        assert not db.exec(select(KnowledgeEdgeRow)).all()


@pytest.mark.parametrize(("relation", "human_edit"), [("supports", True), ("contradicts", False)])
def test_delayed_verdict_cannot_undo_human_write(wiki, relation, human_edit):
    _, store, config = wiki
    store.ingest_compaction(_comp(), org_id="o1", team_id="t1")

    class DelayedProvider(MockProvider):
        def complete(self, prompt: str) -> str:
            assert "kn-1" in prompt
            if human_edit:
                edit(store, "o1", "kn-1", author="uid-123", title="correct", body="correct")
            else:
                confirm(store, "o1", "kn-1", author="uid-123")
            return super().complete(prompt)

    provider = DelayedProvider('{"verdicts":[{"note_id":"kn-1","relation":"' + relation + '"}]}')
    stats = consolidate_org(store, provider, config, org_id="o1", limit=1,
                            embedder=HashingEmbedder())
    head, = store.query_notes("o1")
    assert head.confirmed_by == "uid-123"
    assert stats.consolidated == 0 and store.count_unconsolidated("o1") == 1
    assert not store.edges_for("o1", "c1")


@pytest.mark.parametrize("change", ["teach", "purge"])
def test_overview_discards_obsolete_model_output(wiki, change):
    from manthana.schemas import NoteKind
    from manthana.server.teach import create
    from test_project_overview import _GOOD, _run
    from test_project_overview import _comp as overview_digest

    _, store, _ = wiki
    for cid in ("source-1", "source-2"):
        store.ingest_compaction(overview_digest(cid), org_id="o1", team_id="t1")

    class DelayedOverview(MockProvider):
        def complete(self, prompt: str) -> str:
            if change == "teach":
                create(store, "o1", kind=NoteKind.project_overview, project="scribe",
                       title="Human overview", body="Checked by hand", author="uid-123")
            else:
                store.delete_compactions("o1", ["source-1"])
            return super().complete(prompt)

    provider = DelayedOverview(_GOOD)
    stats = _run(store, provider)
    assert len(provider.calls) == 1
    assert stats.failed == 0 and stats.written == 0
    if change == "purge":
        assert store.get_compaction("source-1", "o1") is None
    notes = store.query_notes("o1", kind="project_overview")
    assert [n.author for n in notes] == (["uid-123"] if change == "teach" else [])


@pytest.mark.parametrize("mount", ["json", "html"])
def test_removed_member_cannot_submit_an_old_form(wiki, mount):
    from manthana.server.tables import ProjectMembershipRow

    client, store, _ = wiki
    with store.transaction() as db:
        db.delete(db.get_one(ProjectMembershipRow, ("o1", "uid-123")))
    assert post(client, mount, "confirm").status_code == 403
    with Session(store.engine) as db:
        audit, = db.exec(select(ProjectAuditRow)).all()
        assert (audit.user_id, audit.action, audit.outcome) == ("uid-123", "wiki.teach", "deny")
    assert store.query_notes("o1") == [_note()]
