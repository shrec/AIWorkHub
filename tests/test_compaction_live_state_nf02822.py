"""NF-2026-02822: the compaction brief carries live manager state.

Three contracts: the SessionStart(compact) brief names in-flight accept jobs,
cards in review and pending callbacks without a manager identity and without
writing; Context Graph counts a range/related call that follows a search; and
the canonical ledger takes no row from a test provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_job,
    callback_store,
    compact_rehydrate,
    context_graph,
    core,
    feature_settings,
    manager_ai_tools,
    manager_loop,
    manager_route_probe,
    storage_registry,
    task_store,
)
from aiworkhub.tool_guard_hook import TASK_QUEUE_DB_PARTS  # noqa: E402

JOB_ID = "aj-0123456789abcdef01234567"
JOB_TASK = "task-in-flight-0001"
JOB_REQUEST = "request-in-flight-0001"
REVIEW_CARD = "review-card-0001"
SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"
MAX_BYTES = 8192


@pytest.fixture(autouse=True)
def _no_claude_ancestry(monkeypatch: pytest.MonkeyPatch) -> None:
    # The suite may run under Claude Code; the Codex route refuses that ancestry.
    monkeypatch.setattr(manager_route_probe, "claude_ancestry_present", lambda: False)


def _insert_card(repo: Path, task_id: str, status: str) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-12-12T00:00:00+00:00"
    card = {"task_id": task_id, "runner": "codex_worker_b891", "topic": "task_mcp"}
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, started_at) "
            "VALUES (?, ?, 'task_mcp', ?, 'unclaimed', '', '', ?, ?, ?, '', '', '')",
            (task_id, "codex_worker_b891", status, json.dumps(card), now, now),
        )
        conn.commit()


def _write_job(
    repo: Path,
    name: str,
    *,
    with_result: bool,
    live: bool = True,
    extra: dict[str, object] | None = None,
) -> Path:
    directory = repo / accept_job.JOB_ROOT / name
    directory.mkdir(parents=True)
    record = {
        "schema_id": accept_job.JOB_SCHEMA_ID,
        "accept_job_id": JOB_ID if not with_result else "aj-finished",
        "request_id": JOB_REQUEST,
        "task_id": JOB_TASK if not with_result else "task-finished-0002",
        "started_at": "2026-12-12T01:02:03+00:00",
        **(extra or {}),
    }
    (directory / accept_job.JOB_FILE).write_text(json.dumps(record), encoding="utf-8")
    if with_result:
        (directory / accept_job.hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    elif live:
        # A running marker naming this very process: its runner is alive.
        (directory / accept_job.hvs.RUNNING_FILE).write_text(
            json.dumps({"pid": os.getpid()}), encoding="utf-8"
        )
    return directory


def _seed_pending_callback(repo: Path) -> None:
    db_path = repo.joinpath(*TASK_QUEUE_DB_PARTS)
    now = "2026-12-12T00:00:00+00:00"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        callback_store._ensure_callback_outbox_table(conn)
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
            "state, created_at, updated_at) VALUES (?, 'claude', 'thread-1', 'review_ready', "
            "'pending', ?, ?)",
            (REVIEW_CARD, now, now),
        )
        conn.commit()


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"] is True
    return repo


def _snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_size,
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest(),
        )
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _seeded(tmp_path: Path) -> Path:
    repo = _repo(tmp_path)
    _insert_card(repo, REVIEW_CARD, "review")
    _write_job(repo, "job-in-flight", with_result=False)
    _write_job(repo, "job-finished", with_result=True)
    _seed_pending_callback(repo)
    # The precondition the brief relies on: the card is in review for the store itself.
    assert [row["task_id"] for row in task_store.list_tasks(repo, status="review")] == [REVIEW_CARD]
    return repo


def _brief(repo: Path) -> str:
    return compact_rehydrate.build_brief(repo, max_bytes=MAX_BYTES)


def _state_section(brief: str) -> str:
    return brief.split("## state\n", 1)[1].split("\n## ", 1)[0]


# --- the live state in the brief ---


def test_brief_state_names_the_job_the_review_card_and_the_pending_callback(tmp_path: Path) -> None:
    repo = _seeded(tmp_path)
    before = _snapshot(repo)

    brief = _brief(repo)

    state = _state_section(brief)
    assert "in-flight accept jobs: 1" in state
    assert JOB_ID in state and JOB_TASK in state and JOB_REQUEST in state
    assert f"state={accept_job.STATE_VALIDATING}" in state
    assert "aj-finished" not in state
    assert f"review cards waiting: 1\n- {REVIEW_CARD}" in state
    assert "pending callbacks: 1" in state
    assert state.rstrip().endswith("aiworkhub_manager_session_current_state")
    assert manager_loop.COMPACTION_STATE_NOTE not in brief
    assert manager_loop.COMPACTION_CONTEXT_NOTE in brief
    # Read-only: nothing under the repository changed (the seeded rows stay as written).
    assert _snapshot(repo) == before


def test_a_failing_source_renders_unavailable_and_the_brief_still_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _seeded(tmp_path)

    def broken(root: Path) -> tuple[str, list[str]]:
        raise OSError("review source down")

    monkeypatch.setattr(compact_rehydrate, "_review_cards", broken)

    brief = _brief(repo)

    state = _state_section(brief)
    assert "review cards waiting: unavailable: OSError: review source down" in state
    assert "in-flight accept jobs: 1" in state
    assert "pending callbacks: 1" in state
    assert "## context" in brief and "## rules" in brief


def test_state_lines_are_bounded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(compact_rehydrate.MAX_STATE_ITEMS + 5):
        _insert_card(repo, f"review-card-{index:04d}", "review")

    state = compact_rehydrate.live_state(repo)

    assert f"review cards waiting: {compact_rehydrate.MAX_STATE_ITEMS + 5}" in state
    assert "- (+5 more)" in state
    assert all(len(line) <= compact_rehydrate.MAX_STATE_LINE_CHARS for line in state.splitlines())


# --- Context Graph follow-up telemetry ---


def _route(root: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "role": "manager",
        "provider": "codex",
        "repo": str(root),
        "manager_route": {"provider": "codex", "session_id": SESSION_ID, "thread_id": SESSION_ID},
    }


def _manager_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = _repo(tmp_path)
    feature_settings.update(repo, changes={"context_graph": True}, expected_revision=0)
    monkeypatch.setattr(core, "manager_bootstrap", lambda: _route(repo))
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    return repo


def _append(repo: Path, suffix: str, content: str) -> dict[str, Any]:
    return context_graph.append_event(
        repo,
        thread_id="thread-1",
        session_id="session-1",
        provider="codex",
        role="assistant",
        event_type="message",
        content=content,
        source_ref=f"test:{suffix}",
        idempotency_key=f"nf02822-followup-{suffix}",
    )


def _followed(repo: Path) -> int:
    return context_graph.status(repo)["query_telemetry"]["by_operation"]["search"]["followed"]


def test_a_range_on_a_returned_event_counts_as_followed_and_another_id_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    returned = _append(repo, "1", "followup needle decision")
    other = _append(repo, "2", "unrelated chatter")

    found = manager_ai_tools.context_graph_search(query="needle")
    assert [item["event_id"] for item in found["results"]] == [returned["event_id"]]
    assert _followed(repo) == 0

    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=other["event_id"])
    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=9999)
    assert _followed(repo) == 0

    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=returned["event_id"])
    assert _followed(repo) == 1
    telemetry = context_graph.status(repo)["query_telemetry"]
    assert telemetry["followed"] == 1
    assert telemetry["by_operation"]["range"]["calls"] == 3

    # A related call on the returned event's node is a follow too; on another node it is not.
    other_uid = context_graph.search(repo, "unrelated")["results"][0]["event_uid"]
    manager_ai_tools.context_graph_related(node_id=f"event:{other_uid}")
    assert _followed(repo) == 1
    manager_ai_tools.context_graph_related(node_id=f"event:{found['results'][0]['event_uid']}")
    assert _followed(repo) == 2


def test_a_new_search_replaces_the_followable_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    first = _append(repo, "1", "alpha topic")
    second = _append(repo, "2", "beta topic")

    manager_ai_tools.context_graph_search(query="alpha")
    manager_ai_tools.context_graph_search(query="beta")
    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=first["event_id"])
    assert _followed(repo) == 0
    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=second["event_id"])
    assert _followed(repo) == 1


def test_a_telemetry_table_without_followed_count_is_migrated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    event = _append(repo, "1", "legacy needle")
    registry = storage_registry.load_storage_registry(repo)
    db = storage_registry.resolve_database_path(registry, "transcript")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE context_query_telemetry")
        conn.execute(
            "CREATE TABLE context_query_telemetry(operation TEXT PRIMARY KEY,"
            "call_count INTEGER NOT NULL,hit_count INTEGER NOT NULL,"
            "returned_bytes INTEGER NOT NULL,last_called_at TEXT NOT NULL)"
        )
        conn.commit()
    # A read-only status of the old shape reads zero follows and does not alter it.
    assert context_graph.status(repo)["query_telemetry"]["followed"] == 0

    manager_ai_tools.context_graph_search(query="needle")
    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=event["event_id"])

    assert _followed(repo) == 1


# --- the test-provider guard ---


@pytest.mark.parametrize(
    "provider", ["fake", "test", "mock", "stub", "fake_codex", "test_x", "TEST", " Fake "]
)
def test_a_test_provider_writes_no_row(
    provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    context_graph.ensure_schema(repo)

    result = manager_ai_tools.context_graph_event_write(
        role="manager",
        event_type="checkpoint",
        content="must not be written",
        source_ref="test:refused",
        idempotency_key="nf02822-refused-0001",
        provider=provider,
    )

    assert result["ok"] is False
    assert result["error"] == f"context_graph_test_provider_refused:{provider.strip()}"
    assert context_graph.status(repo)["events"] == 0


def test_a_real_provider_still_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)

    result = manager_ai_tools.context_graph_event_write(
        role="manager",
        event_type="checkpoint",
        content="real write",
        source_ref="test:real",
        idempotency_key="nf02822-real-0001",
        provider="claude",
    )

    assert result["ok"] is True
    assert context_graph.status(repo)["events"] == 1


# --- review rework: liveness, count cap, unusable job files, follow-up hygiene ---


def test_a_job_without_a_live_runner_renders_stale_not_validating(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write_job(repo, "job-dead", with_result=False, live=False)

    state = compact_rehydrate.live_state(repo)

    assert "in-flight accept jobs: 1" in state
    assert "state=stale" in state
    assert f"state={accept_job.STATE_VALIDATING}" not in state


def test_a_job_with_a_live_runner_renders_validating_with_its_phase(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _write_job(repo, "job-live", with_result=False, extra={"phase": "host_validation"})

    state = compact_rehydrate.live_state(repo)

    assert f"state={accept_job.STATE_VALIDATING} phase=host_validation" in state
    assert "stale" not in state


def test_review_count_at_the_cap_renders_a_plus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(compact_rehydrate, "MAX_REVIEW_CARDS", 3)
    for index in range(2):
        _insert_card(repo, f"review-card-{index:04d}", "review")
    assert "review cards waiting: 2\n" in compact_rehydrate.live_state(repo) + "\n"

    _insert_card(repo, "review-card-0002", "review")

    assert "review cards waiting: 3+" in compact_rehydrate.live_state(repo)


def test_an_oversized_or_non_object_job_file_renders_unavailable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    jobs = repo / accept_job.JOB_ROOT
    big = jobs / "job-big"
    big.mkdir(parents=True)
    (big / accept_job.JOB_FILE).write_text(
        json.dumps({"pad": "x" * compact_rehydrate.MAX_JOB_FILE_BYTES}), encoding="utf-8"
    )
    listed = jobs / "job-list"
    listed.mkdir()
    (listed / accept_job.JOB_FILE).write_text("[1, 2]", encoding="utf-8")

    state = compact_rehydrate.live_state(repo)

    assert "job-big unavailable: ValueError: job_file_too_large" in state
    assert "job-list unavailable: ValueError: job_record_not_object" in state
    assert f"state={accept_job.STATE_VALIDATING}" not in state


def _spy_followup(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    original = context_graph.record_followup

    def spy(repo: Path, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return original(repo, **kwargs)

    monkeypatch.setattr(context_graph, "record_followup", spy)
    return calls


def test_related_records_the_stripped_node_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    _append(repo, "1", "padded needle")
    found = manager_ai_tools.context_graph_search(query="needle")
    node = f"event:{found['results'][0]['event_uid']}"
    calls = _spy_followup(monkeypatch)

    manager_ai_tools.context_graph_related(node_id=f"  {node}\n")

    assert calls == [{"node_id": node}]


def test_range_and_related_record_no_followup_when_the_result_is_not_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _manager_repo(tmp_path, monkeypatch)
    context_graph.ensure_schema(repo)
    monkeypatch.setattr(context_graph, "get_range", lambda *a, **k: {"ok": False, "error": "nope"})
    monkeypatch.setattr(context_graph, "related", lambda *a, **k: {"ok": False, "error": "nope"})
    calls = _spy_followup(monkeypatch)

    manager_ai_tools.context_graph_range(thread_id="thread-1", around_event_id=1)
    manager_ai_tools.context_graph_related(node_id="event:missing")

    assert calls == []
