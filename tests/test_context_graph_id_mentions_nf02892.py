"""NF-2026-02892: ids named in captured text become MENTIONS edges of the projection."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from aiworkhub import context_graph, feature_settings, storage_registry, task_store


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    result = feature_settings.update(
        repo,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    assert result["features"]["context_graph"] is True
    return repo


def _append(repo: Path, index: int, content: str, *, task_id: str = "") -> int:
    result = context_graph.append_event(
        repo,
        thread_id="thread-1",
        session_id="session-1",
        provider="codex",
        role="assistant",
        event_type="message",
        content=content,
        source_ref=f"test:{index}",
        idempotency_key=f"id-mentions-test-{index}",
        task_id=task_id,
        occurred_at=f"2026-12-21T00:00:{index:02d}+00:00",
    )
    assert result["ok"] is True and result["idempotent"] is False
    return int(result["event_id"])


def _db(repo: Path) -> sqlite3.Connection:
    registry = storage_registry.load_storage_registry(repo)
    return sqlite3.connect(storage_registry.resolve_database_path(registry, "transcript"))


def _targets(repo: Path, event_id: int, relation: str) -> list[str]:
    con = _db(repo)
    try:
        rows = con.execute(
            "SELECT dst_node_id FROM context_edges WHERE source_event_id=? AND relation=? "
            "ORDER BY dst_node_id",
            (event_id, relation),
        ).fetchall()
    finally:
        con.close()
    return [str(row[0]) for row in rows]


def _projection(repo: Path) -> tuple[list[tuple], list[tuple]]:
    con = _db(repo)
    try:
        nodes = con.execute("SELECT * FROM context_nodes ORDER BY node_id").fetchall()
        edges = con.execute("SELECT * FROM context_edges ORDER BY edge_id").fetchall()
    finally:
        con.close()
    return nodes, edges


def test_each_id_form_adds_one_mentions_edge_per_distinct_id(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    event_id = _append(
        repo, 1,
        "Fixing NF-2026-02892 for RM-2026-077 as needfix-NF-2026-02892; landed in "
        "commit 3f9a2b7c1d, see commit: `0A1B2C3D4E5F`. NF-2026-02892 again, and "
        "RM-2026-077 once more, commit 3F9A2B7C1D, under RM-2026-00082, "
        "https://example.invalid/repo/commit/abcdef1234567890.",
    )

    assert _targets(repo, event_id, "MENTIONS") == [
        "commit:0a1b2c3d4e5f",
        "commit:3f9a2b7c1d",
        "commit:abcdef1234567890",
        "needfix:NF-2026-02892",
        "roadmap:RM-2026-00082",
        "roadmap:RM-2026-077",
        "task:needfix-NF-2026-02892",
    ]


def test_plain_hex_words_and_version_numbers_add_no_edge(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    event_id = _append(
        repo, 1,
        "hash deadbeefcafe1234 and 3f9a2b7c1d; version 1.2.3, v2.10.0, release 2026.12.21; "
        "NF-2026-0289 NF-2026-028921 xNF-2026-02892 RM-2026-07 RM-2026-077777 "
        "NF-2026-02892-fix /commit/123456 "
        "commit 1234567, commit defaced, recommit abc1234, sha256 " + "ab12" * 16
        + ", commit " + "cd34" * 16,
    )

    assert _targets(repo, event_id, "MENTIONS") == []


def test_mentions_are_bounded_per_event(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    ids = [f"RM-2026-{number:03d}" for number in range(1, context_graph.MAX_MENTIONS_PER_EVENT + 5)]
    event_id = _append(repo, 1, " ".join(ids))

    assert _targets(repo, event_id, "MENTIONS") == sorted(
        f"roadmap:{value}" for value in ids[: context_graph.MAX_MENTIONS_PER_EVENT]
    )


def test_event_naming_one_task_is_projected_for_that_task(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    one = _append(repo, 1, "picking up needfix-NF-2026-00001 for NF-2026-00002 and RM-2026-001")
    two = _append(repo, 2, "needfix-NF-2026-00001 and needfix-NF-2026-00003 are related")
    own = _append(repo, 3, "needfix-NF-2026-00001 reviewed", task_id="TASK-9")

    assert _targets(repo, one, "FOR_TASK") == ["task:needfix-NF-2026-00001"]
    assert _targets(repo, two, "FOR_TASK") == []
    assert _targets(repo, own, "FOR_TASK") == ["task:TASK-9"]
    assert _targets(repo, own, "MENTIONS") == ["task:needfix-NF-2026-00001"]
    # The inference lives in the projection only: the ledger row keeps its own task id.
    con = _db(repo)
    try:
        ledger = dict(con.execute("SELECT event_id,task_id FROM conversation_events").fetchall())
    finally:
        con.close()
    assert ledger == {one: "", two: "", own: "TASK-9"}


def test_related_for_an_id_returns_the_events_that_mention_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _append(repo, 1, "NF-2026-02892 needs MENTIONS edges")
    _append(repo, 2, "nothing named here")
    third = _append(repo, 3, "NF-2026-02892 landed in commit 9e8d7c6b5a")

    related = context_graph.related(repo, node_id="needfix:NF-2026-02892")
    assert related["ok"] is True
    assert [(item["relation"], item["event_id"]) for item in related["relations"]] == [
        ("MENTIONS", third), ("MENTIONS", first),
    ]
    commit = context_graph.related(repo, node_id="commit:9e8d7c6b5a")
    assert [item["event_id"] for item in commit["relations"]] == [third]


def test_identity_node_keeps_the_first_event_that_named_it(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    first = _append(repo, 1, "RM-2026-005 opened")
    _append(repo, 2, "RM-2026-005 closed")

    con = _db(repo)
    try:
        sources = dict(con.execute(
            "SELECT node_id,source_event_id FROM context_nodes WHERE node_id IN "
            "('roadmap:RM-2026-005','thread:thread-1','session:session-1')"
        ).fetchall())
    finally:
        con.close()
    assert sources == {
        "roadmap:RM-2026-005": first, "thread:thread-1": first, "session:session-1": first,
    }


def test_rebuild_backfills_mentions_identically_to_incremental_projection(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _append(repo, 1, "needfix-NF-2026-00010 starts, see RM-2026-010")
    _append(repo, 2, "NF-2026-00010 fixed in commit a1b2c3d4", task_id="TASK-2")
    _append(repo, 3, "RM-2026-010 and needfix-NF-2026-00010 and needfix-NF-2026-00011")
    incremental = _projection(repo)

    # Events projected before ids were extracted carry no MENTIONS edge or id node.
    con = _db(repo)
    try:
        con.execute("DELETE FROM context_edges WHERE relation IN ('MENTIONS','FOR_TASK')")
        con.execute("DELETE FROM context_nodes WHERE node_type IN ('needfix','roadmap','commit')")
        con.commit()
    finally:
        con.close()
    assert context_graph.rebuild_projection(repo) == {
        "ok": True, "events_projected": 3, "last_event_id": 3,
    }
    assert _projection(repo) == incremental
    assert context_graph.rebuild_projection(repo)["ok"] is True
    assert _projection(repo) == incremental


def test_commit_keyword_glued_to_hex_names_no_commit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    glued = _append(repo, 1, "sha1a2b3c4d, commitabc1234 and shadeadbee1")
    spaced = _append(
        repo, 2,
        "sha:1a2b3c4d, commit 1a2b3c5, commit id 1a2b3c6, commit/1a2b3c4e, commit `1a2b3c7`",
    )

    assert _targets(repo, glued, "MENTIONS") == []
    assert _targets(repo, spaced, "MENTIONS") == [
        "commit:1a2b3c4d", "commit:1a2b3c4e", "commit:1a2b3c5", "commit:1a2b3c6", "commit:1a2b3c7",
    ]


_REPO_ID = "repo-nf02892"


def _session_repo(tmp_path: Path) -> Path:
    # Creates the schema once; every later step then runs on the incremental graph alone.
    repo = _repo(tmp_path)
    assert context_graph.rebuild_projection(repo)["ok"] is True
    return repo


def _session_db(repo: Path) -> sqlite3.Connection:
    # The in-transaction Session mirror reads rows by column name.
    con = _db(repo)
    con.row_factory = sqlite3.Row
    return con


def _session_document(con: sqlite3.Connection, document_id: int, content: str) -> tuple[int, str]:
    result = context_graph.append_session_document_in_transaction(
        con, repo_id=_REPO_ID, thread_id="thread-1", session_id="session-1", provider="codex",
        role="assistant", action="note", topic="nf02892", content=content,
        document_id=document_id, occurred_at=f"2026-12-21T00:00:{document_id:02d}+00:00",
    )
    con.commit()
    assert result["ok"] is True and result["idempotent"] is False
    return int(result["event_id"]), str(result["event_uid"])


def _graph(repo: Path) -> tuple[set[tuple], set[tuple]]:
    con = _db(repo)
    try:
        nodes = set(con.execute("SELECT node_id,source_event_id FROM context_nodes").fetchall())
        edges = set(con.execute(
            "SELECT edge_id,src_node_id,relation,dst_node_id,source_event_id FROM context_edges"
        ).fetchall())
    finally:
        con.close()
    return nodes, edges


def _matching_rebuild(repo: Path) -> tuple[dict[str, int], set[tuple]]:
    """The incremental graph, after asserting a fresh rebuild of the same events equals it."""
    incremental = _graph(repo)
    assert context_graph.rebuild_projection(repo)["ok"] is True
    assert _graph(repo) == incremental
    nodes, edges = incremental
    return dict(nodes), edges


def test_amend_moves_a_node_to_its_next_naming_event_or_drops_it(tmp_path: Path) -> None:
    repo = _session_repo(tmp_path)
    con = _session_db(repo)
    try:
        first, _uid = _session_document(con, 1, "NF-2026-00001 opened")
        second, _uid = _session_document(con, 2, "NF-2026-00001 still open")
    finally:
        con.close()
    assert _matching_rebuild(repo)[0]["needfix:NF-2026-00001"] == first

    for document_id, content in ((1, "nothing named any more"), (2, "still nothing")):
        con = _session_db(repo)
        try:
            assert context_graph.rewrite_session_document_in_transaction(
                con, repo_id=_REPO_ID, document_id=document_id, content=content,
                occurred_at=f"2026-12-21T00:01:{document_id:02d}+00:00",
            )["ok"] is True
            con.commit()
        finally:
            con.close()
        sources, _edges = _matching_rebuild(repo)
        if document_id == 1:
            assert sources["needfix:NF-2026-00001"] == second
        else:
            assert "needfix:NF-2026-00001" not in sources
        assert sources["thread:thread-1"] == first


def _redact(repo: Path, document_id: int) -> None:
    con = _session_db(repo)
    try:
        assert context_graph.remove_session_document_in_transaction(
            con, document_id=document_id,
        )["ok"] is True
        con.commit()
    finally:
        con.close()


def test_redacting_the_first_event_keeps_shared_nodes_for_the_next(tmp_path: Path) -> None:
    repo = _session_repo(tmp_path)
    con = _session_db(repo)
    try:
        _first, first_uid = _session_document(con, 1, "RM-2026-001 first in the thread")
        second, _uid = _session_document(con, 2, "second in the thread")
    finally:
        con.close()

    _redact(repo, 1)
    sources, _edges = _matching_rebuild(repo)
    assert sources["thread:thread-1"] == second
    assert sources["session:session-1"] == second
    assert sources[f"repo:{_REPO_ID}"] == second
    assert sources["actor:codex:assistant"] == second
    assert f"event:{first_uid}" not in sources
    assert "roadmap:RM-2026-001" not in sources


def test_redacting_a_middle_event_relinks_its_neighbours(tmp_path: Path) -> None:
    repo = _session_repo(tmp_path)
    con = _session_db(repo)
    try:
        first, first_uid = _session_document(con, 1, "first")
        _second, second_uid = _session_document(con, 2, "second")
        third, third_uid = _session_document(con, 3, "third")
    finally:
        con.close()

    _redact(repo, 2)
    sources, edges = _matching_rebuild(repo)
    precedes = {(src, dst, event) for _id, src, relation, dst, event in edges if relation == "PRECEDES"}
    assert precedes == {(f"event:{first_uid}", f"event:{third_uid}", third)}
    assert f"event:{second_uid}" not in sources
    assert sources["thread:thread-1"] == first
