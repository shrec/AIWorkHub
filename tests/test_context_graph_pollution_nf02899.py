"""NF-2026-02899: only conversations with the manager reach the Context Graph.

Claude Code's own summarization sessions and rows tests wrote with provider
``fake`` are kept out at capture and removed once from the store; a session
Claude Code filed under a sibling project slug whose cwd lies inside the
repository is captured; and an unchanged transcript is never read again.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from aiworkhub import claude_capture_reconciler as reconciler
from aiworkhub import claude_stop_capture as capture
from aiworkhub import context_graph, feature_settings, task_store
from aiworkhub import tool_guard_hook as hook

PROMPT = (
    "Below is a conversation log from a Claude Code coding session. Create a concise "
    "summary of it.\n\n<log>user: fix the build</log>"
)
NORMAL = "0b7c1d2e-3f40-4a51-8b62-c7d8e9f0a1b2"
SUMMARY = "1c8d2e3f-4051-4b62-9c73-d8e9f0a1b2c3"
NEAR = "2d9e3f40-5162-4c73-8d84-e9f0a1b2c3d4"
FOREIGN = "3e0f4051-6273-4d84-9e95-f0a1b2c3d4e5"
BROKEN = "4f105162-7384-4e95-8fa6-a1b2c3d4e5f6"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    if not feature_settings.enabled(root, "context_graph"):
        revision = feature_settings.load(root)["revision"]
        feature_settings.update(root, changes={"context_graph": True}, expected_revision=revision)
    return root


def _slug(path: Path) -> str:
    return "".join(char if char.isascii() and char.isalnum() else "-" for char in str(path))


@pytest.fixture
def projects(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "claude-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    (config / "projects" / _slug(repo)).mkdir(parents=True)
    return config / "projects"


def _record(uuid: str, session: str, role: str, text: str, cwd: Path) -> dict:
    content: object = text if role == "user" else [{"type": "text", "text": text}]
    return {
        "type": role,
        "uuid": uuid,
        "sessionId": session,
        "cwd": str(cwd),
        "timestamp": "2026-12-20T00:00:00Z",
        "message": {"role": role, "content": content},
    }


def _append(directory: Path, session: str, records: list[dict]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session}.jsonl"
    with path.open("ab") as handle:
        for record in records:
            handle.write(json.dumps(record).encode("utf-8") + b"\n")
    return path


def _events(repo: Path) -> list[tuple]:
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        return [
            tuple(row)
            for row in con.execute(
                "SELECT thread_id,provider,role,content FROM conversation_events ORDER BY event_id"
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def _projection(repo: Path) -> tuple[list[tuple], list[tuple], int, int]:
    con, _repo_id = context_graph._connect(repo, read_only=True)
    try:
        nodes = sorted(
            tuple(row)
            for row in con.execute(
                "SELECT node_id,node_type,label,source_event_id FROM context_nodes"
            ).fetchall()
        )
        edges = sorted(
            tuple(row)
            for row in con.execute(
                "SELECT edge_id,src_node_id,relation,dst_node_id,source_event_id FROM context_edges"
            ).fetchall()
        )
        fts = int(con.execute("SELECT COUNT(*) FROM conversation_events_fts").fetchone()[0])
        events = int(con.execute("SELECT COUNT(*) FROM conversation_events").fetchone()[0])
    finally:
        con.close()
    return nodes, edges, fts, events


def _drain(repo: Path) -> dict:
    for _ in range(50):
        result = reconciler.reconcile(repo, clock=lambda: 0.0)
        if result["state"] != "time_bound" and not result["incomplete"]:
            return result
    raise AssertionError(result)


def _seed(repo: Path, key: str, thread: str, provider: str, role: str, content: str) -> None:
    result = context_graph.append_event(
        repo,
        thread_id=thread,
        session_id=thread,
        provider=provider,
        role=role,
        event_type="chat_message",
        content=content,
        source_ref=f"test:{key}",
        idempotency_key=f"nf02899-{key}",
    )
    assert result["ok"] and not result["idempotent"]


# --- capture -----------------------------------------------------------------------


def test_summarization_session_is_skipped_by_stop_and_reconciler_but_a_later_quote_is_not(
    repo: Path, projects: Path
) -> None:
    project = projects / _slug(repo)
    summary = _append(project, SUMMARY, [
        _record("s1", SUMMARY, "user", PROMPT, repo),
        _record("s2", SUMMARY, "assistant", "The session fixed the build.", repo),
    ])
    _append(project, NORMAL, [
        _record("n1", NORMAL, "user", "please look at the failing test", repo),
        _record("n2", NORMAL, "assistant", "It fails on the base.", repo),
        _record("n3", NORMAL, "user", f"Claude printed this: {PROMPT}", repo),
    ])

    stop = capture.capture_transcript(repo, str(summary), SUMMARY)
    assert stop["ok"] and stop["captured"] == 0 and stop["reason"] == "summarization_session"
    assert stop["complete"] is True

    result = _drain(repo)
    assert result["ok"] and result["failed"] == 0 and result["summarization"] == 1
    events = _events(repo)
    assert [row for row in events if row[0] == SUMMARY] == []
    assert [row[3] for row in events if row[0] == NORMAL] == [
        "please look at the failing test",
        "It fails on the base.",
        f"Claude printed this: {PROMPT}",
    ]

    # Coverage shows no gap for a session that is no conversation.
    report = reconciler.coverage_report(repo)
    assert report["summarization"] == 1 and report["missing"] == 0
    assert [row["session_id"] for row in report["sessions"]] == [NORMAL]


# --- one-time removal ---------------------------------------------------------------


def test_purge_removes_summarization_sessions_and_fake_rows_once_and_keeps_normal_ones(
    repo: Path,
) -> None:
    _seed(repo, "sum-1", SUMMARY, "claude", "user", PROMPT)
    _seed(repo, "norm-1", NORMAL, "claude", "user", "please look at NF-2026-02899")
    _seed(repo, "sum-2", SUMMARY, "claude", "assistant", "The session fixed the build.")
    _seed(repo, "fake-1", NORMAL, "fake", "user", "a stub row inside a real thread")
    _seed(repo, "norm-2", NORMAL, "claude", "assistant", "done")
    _seed(repo, "norm-3", NORMAL, "claude", "user", f"quoting: {PROMPT}")
    _seed(repo, "fake-2", "fake-thread-0001", "fake", "assistant", "stub reply")
    _seed(repo, "codex-1", "codex-thread-0001", "codex", "user", PROMPT)
    kept = [
        (NORMAL, "claude", "user", "please look at NF-2026-02899"),
        (NORMAL, "claude", "assistant", "done"),
        (NORMAL, "claude", "user", f"quoting: {PROMPT}"),
        ("codex-thread-0001", "codex", "user", PROMPT),
    ]

    first = context_graph.purge_non_conversation_events(repo)
    assert first["ok"] and first["state"] == "purged" and first["removed_events"] == 4
    recorded = first["recorded"]
    assert (
        recorded["summarization_sessions"], recorded["summarization_events"], recorded["fake_events"]
    ) == (1, 2, 2)
    assert _events(repo) == kept

    # Every projection row of a removed event is gone, exactly as a rebuild leaves it.
    after = _projection(repo)
    nodes, edges, fts, events = after
    assert fts == events == len(kept)
    node_ids = {node[0] for node in nodes}
    assert f"session:{SUMMARY}" not in node_ids and "actor:fake:user" not in node_ids
    assert "thread:fake-thread-0001" not in node_ids and "needfix:NF-2026-02899" in node_ids
    assert context_graph.rebuild_projection(repo)["ok"]
    assert _projection(repo) == after

    second = context_graph.purge_non_conversation_events(repo)
    assert second["state"] == "already_done" and second["removed_events"] == 0
    assert second["recorded"] == recorded
    # A row written after the removal is never touched by it again.
    _seed(repo, "fake-3", "fake-thread-0002", "fake", "user", "a later stub")
    assert context_graph.purge_non_conversation_events(repo)["removed_events"] == 0
    assert len(_events(repo)) == len(kept) + 1


def test_reconcile_runs_the_removal_once(repo: Path, projects: Path) -> None:
    _seed(repo, "fake-1", "fake-thread-0001", "fake", "user", "stub")
    _seed(repo, "norm-1", NORMAL, "claude", "user", "hello")
    first = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert first["purge"]["state"] == "purged" and first["purge"]["removed_events"] == 1
    assert _events(repo) == [(NORMAL, "claude", "user", "hello")]
    again = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert again["purge"]["state"] == "already_done" and again["purge"]["removed_events"] == 0


# --- sibling project slugs ----------------------------------------------------------


def test_sibling_slug_inside_the_repository_is_captured_and_a_foreign_or_unreadable_one_is_not(
    repo: Path, projects: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside = repo / "src"
    inside.mkdir()
    lookalike = tmp_path / "repo-old"  # its slug extends the repository's slug too
    lookalike.mkdir()
    _append(projects / _slug(inside), NEAR, [_record("i1", NEAR, "user", "from a subdirectory", inside)])
    _append(projects / _slug(lookalike), FOREIGN, [
        _record("f1", FOREIGN, "user", "another repository", lookalike),
    ])
    broken = _append(projects / _slug(repo / "docs"), BROKEN, [
        _record("b1", BROKEN, "user", "cannot be read", repo / "docs"),
    ])
    original = capture.transcript_cwd_inside

    def unreadable(root: Path, path: Path) -> bool:
        if Path(path).name == broken.name:
            raise PermissionError("denied")
        return original(root, path)

    monkeypatch.setattr(capture, "transcript_cwd_inside", unreadable)
    assert set(reconciler.transcript_directories(repo)) >= {
        projects / _slug(inside), projects / _slug(lookalike),
    }

    result = reconciler.reconcile(repo, clock=lambda: 0.0)
    assert result["foreign_cwd"] == 1 and result["refused"] == 0
    assert any(BROKEN in note for note in result["unreadable"]) and result["ok"] is False
    assert _events(repo) == [(NEAR, "claude", "user", "from a subdirectory")]
    # The foreign session is never judged here, so it leaves no refusal log behind.
    path = hook.claude_capture_refusal_path(repo, FOREIGN)
    assert path is None or not path.exists()


# --- bounded capture ----------------------------------------------------------------


def test_an_unchanged_transcript_is_not_read_again(
    repo: Path, projects: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = projects / _slug(repo)
    normal = _append(project, NORMAL, [_record("n1", NORMAL, "user", "first", repo)])
    _append(project, SUMMARY, [_record("s1", SUMMARY, "user", PROMPT, repo)])
    # Summary lines only: no uuid to resume from, still finished and stamped.
    quiet = "5a216273-8495-4fa6-9ab7-b2c3d4e5f6a7"
    _append(project, quiet, [{"type": "summary", "summary": "earlier work", "leafUuid": "x"}])
    inside = repo / "src"
    inside.mkdir()
    _append(projects / _slug(inside), NEAR, [_record("i1", NEAR, "user", "near", inside)])
    lookalike = tmp_path / "repo-old"
    lookalike.mkdir()
    _append(projects / _slug(lookalike), FOREIGN, [_record("f1", FOREIGN, "user", "x", lookalike)])
    assert _drain(repo)["complete"] == 4
    assert capture.capture_transcript(repo, str(normal), NORMAL)["captured"] == 0

    # Nothing is held in memory between passes: the next process (a SessionStart
    # hook child) reuses the recorded cursors and cwd verdicts and reads no byte.
    original = capture._lines
    with monkeypatch.context() as patch:
        patch.setattr(capture, "_lines", lambda *a, **k: pytest.fail("unchanged transcript read"))
        stop = capture.capture_transcript(repo, str(normal), NORMAL)
        assert stop["unchanged"] is True and stop["complete"] is True
        again = reconciler.reconcile(repo, clock=lambda: 0.0)
        assert again["ok"] and again["complete"] == 4 and again["captured"] == 0
        assert again["foreign_cwd"] == 1
        assert again["cwd_checks"]["hits"] == 2 and again["cwd_checks"]["misses"] == 0
    assert capture._lines is original

    # A changed transcript is read again from its cursor and its new message stored.
    _append(project, NORMAL, [_record("n2", NORMAL, "user", "second", repo)])
    assert _drain(repo)["captured"] == 1
    assert [row[3] for row in _events(repo) if row[0] == NORMAL] == ["first", "second"]
