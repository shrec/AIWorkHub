"""NF-2026-02902: the truth gate compares hub-reported state with the canonical store.

Three seeded drift kinds -- a workforce row reporting observed=0 for a runner
with accepted cards, a stale accept job, a blocked reviewer whose subject is
terminal -- each yield exactly one drift row and one deduplicated NeedFix; a
second run on unchanged inputs reuses the cache; a clean store resolves what
was filed; nothing the gate reads is mutated.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_job, compact_rehydrate, needfix_store, task_store, truth_gate
from aiworkhub import workforce_catalog

LIVE_JOBS: set[str] = set()


@pytest.fixture(autouse=True)
def _liveness(monkeypatch: pytest.MonkeyPatch):
    """Accept-job liveness is the marker test; here it is a named set of live jobs."""

    LIVE_JOBS.clear()
    monkeypatch.setattr(accept_job.hvs, "running_marker_live", lambda d: Path(d).name in LIVE_JOBS)
    yield
    LIVE_JOBS.clear()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"] is True
    needfix_store.initialize_repository(root)
    return root


def _card(
    root: Path,
    task_id: str,
    *,
    runner: str = "codex_worker_b891",
    topic: str = "task_mcp",
    status: str = "pending",
    worker_status: str = "unclaimed",
    extra: dict[str, Any] | None = None,
) -> None:
    _readiness, db_path = task_store._require_ready(root)
    now = datetime.now(timezone.utc).isoformat()
    card = {"task_id": task_id, "runner": runner, "topic": topic, **(extra or {})}
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, started_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '', '', '')",
            (task_id, runner, topic, status, worker_status, json.dumps(card), now, now),
        )
        conn.commit()


def _job(root: Path, name: str, *, age: timedelta | None, landed: bool = False) -> Path:
    directory = root / accept_job.JOB_ROOT / name
    directory.mkdir(parents=True)
    record: dict[str, Any] = {"accept_job_id": name, "task_id": "t", "request_id": "r"}
    if age is not None:
        record["started_at"] = (datetime.now(timezone.utc) - age).isoformat()
    (directory / accept_job.JOB_FILE).write_text(json.dumps(record), encoding="utf-8")
    if landed:
        (directory / accept_job.hvs.RESULT_FILE).write_text("{}", encoding="utf-8")
    return directory


def _worker(worker_id: str, observed: int) -> dict[str, Any]:
    return {"worker_id": worker_id, "adapter_id": "claude_cli", "outcomes": {"sample_count": observed}}


WORKERS = [_worker("opus-5", 0), _worker("sonnet-5", 4), _worker("idle-5", 0)]


def _seed_drifts(root: Path) -> None:
    # (1) workforce: opus-5 reports observed=0 but its runner has an accepted card.
    _card(root, "accepted-1", runner=workforce_catalog.execution_runner("opus-5", "claude_cli"),
          status="finished", worker_status="done")
    _card(root, "accepted-2", runner=workforce_catalog.execution_runner("sonnet-5", "claude_cli"),
          status="finished", worker_status="done")
    # (3) reviewers: only the blocked one whose subject is terminal is an orphan.
    _card(root, "subject-done", status="finished", worker_status="done")
    _card(root, "subject-open", status="pending")
    review = {"quality_review": {"target_task_id": "subject-done"}}
    _card(root, "qr-orphan", topic="quality_review", status="blocked", worker_status="blocked",
          extra=review)
    _card(root, "qr-waiting", topic="quality_review", status="blocked", worker_status="blocked",
          extra={"quality_review": {"target_task_id": "subject-open"}})
    _card(root, "qr-pending", topic="quality_review", status="pending", extra=review)
    # (2) accept jobs: only the old one with no live runner is stale.
    _job(root, "job-stale", age=timedelta(hours=3))
    _job(root, "job-fresh", age=timedelta(minutes=5))
    _job(root, "job-live", age=timedelta(hours=3))
    _job(root, "job-landed", age=timedelta(hours=3), landed=True)
    LIVE_JOBS.add("job-live")


def _truth_gate_needfixes(root: Path) -> list[tuple[str, str]]:
    with closing(sqlite3.connect(needfix_store._db_path(root))) as conn:
        return conn.execute(
            "SELECT title, status FROM needfix WHERE title LIKE 'truth_gate:%' ORDER BY title"
        ).fetchall()


def _drifts(result: dict[str, Any]) -> dict[str, tuple[int, list[str]]]:
    return {row["invariant"]: (row["count"], row["sample_ids"]) for row in result["drifts"]}


def test_each_seeded_drift_kind_is_one_row_and_one_deduplicated_needfix(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: WORKERS)

    first = truth_gate.run(root)

    assert first["cache"] == "miss"
    assert first["errors"] == []
    assert len(first["drifts"]) == 3
    assert _drifts(first) == {
        truth_gate.WORKFORCE_ATTRIBUTION: (1, ["opus-5"]),
        truth_gate.STALE_ACCEPT_JOBS: (1, ["job-stale"]),
        truth_gate.ORPHAN_REVIEWER_CARDS: (1, ["qr-orphan"]),
    }
    for invariant, needfix_id in first["needfix_ids"].items():
        row = needfix_store.get_needfix(root, needfix_id)
        assert row["title"] == f"truth_gate:{invariant}"
        assert row["description"] == truth_gate.INVARIANTS[invariant]
    assert set(first["needfix_ids"]) == set(truth_gate.INVARIANTS)

    # A forced full run (cache gone) files nothing new: the titles deduplicate.
    truth_gate._cache_path(root).unlink()
    second = truth_gate.run(root)

    assert second["cache"] == "miss"
    assert second["needfix_ids"] == first["needfix_ids"]
    assert [title for title, _status in _truth_gate_needfixes(root)] == sorted(
        f"truth_gate:{invariant}" for invariant in truth_gate.INVARIANTS
    )


def test_unchanged_inputs_reuse_the_cached_result_without_reading_the_store(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: WORKERS)
    first = truth_gate.run(root)
    assert truth_gate._cache_path(root).is_file()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a cache hit must not evaluate invariants or write NeedFixes")

    # The workforce rows are a digest input, read on every run like the store marker.
    with monkeypatch.context() as m:
        for name in ("_evaluate", "_orphan_reviewer_cards", "_workforce_attribution"):
            m.setattr(truth_gate, name, forbidden)
        m.setattr(needfix_store, "add_needfix", forbidden)
        m.setattr(needfix_store, "resolve_cleared_signal", forbidden)
        again = truth_gate.run(root)

    assert again["cache"] == "hit"
    assert again["digest"] == first["digest"]
    assert again["drifts"] == first["drifts"]
    assert again["cache_stats"] == {"hits": 1, "full_runs": 1}

    # A changed input is a full run again.
    _card(root, "late-card")
    changed = truth_gate.run(root)
    assert changed["cache"] == "miss"
    assert changed["digest"] != first["digest"]


def test_a_workforce_change_with_an_unchanged_store_is_a_full_run(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: WORKERS)
    first = truth_gate.run(root)
    assert truth_gate.WORKFORCE_ATTRIBUTION in _drifts(first)

    # Same tasks table, same accept jobs: only the catalog's observed count moved.
    attributed = [_worker("opus-5", 2), _worker("sonnet-5", 4), _worker("idle-5", 0)]
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: attributed)
    after = truth_gate.run(root)

    assert after["cache"] == "miss"
    assert after["digest"] != first["digest"]
    assert truth_gate.WORKFORCE_ATTRIBUTION not in _drifts(after)
    assert after["resolved_needfix_ids"] == [first["needfix_ids"][truth_gate.WORKFORCE_ATTRIBUTION]]


def test_an_accept_job_losing_its_runner_changes_the_digest(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: WORKERS)
    first = truth_gate.run(root)

    LIVE_JOBS.discard("job-live")
    after = truth_gate.run(root)

    assert after["cache"] == "miss"
    assert _drifts(after)[truth_gate.STALE_ACCEPT_JOBS] == (2, ["job-live", "job-stale"])
    assert after["needfix_ids"][truth_gate.STALE_ACCEPT_JOBS] == (
        first["needfix_ids"][truth_gate.STALE_ACCEPT_JOBS]
    )


@pytest.mark.parametrize("cache_bytes", [b"{not json", b"[]", b'{"schema_id": "other"}'])
def test_a_corrupt_cache_fails_closed_to_a_full_run(tmp_path, monkeypatch, cache_bytes):
    root = _repo(tmp_path)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: [])
    truth_gate.run(root)
    truth_gate._cache_path(root).write_bytes(cache_bytes)

    again = truth_gate.run(root)

    assert again["cache"] == "miss"
    assert again["drifts"] == []


def test_an_unknown_digest_input_is_always_a_full_run_and_never_cached(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: [])

    def unreadable(_root):
        raise OSError("store marker unreadable")

    monkeypatch.setattr(truth_gate, "_store_marker", unreadable)

    first = truth_gate.run(root)
    second = truth_gate.run(root)

    assert first["cache"] == second["cache"] == "miss"
    assert first["digest"] == ""
    assert not truth_gate._cache_path(root).exists()


def test_a_clean_store_reports_no_drift_and_resolves_filed_truth_gate_needfixes(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    filed = {
        invariant: needfix_store.add_needfix(
            root,
            title=f"truth_gate:{invariant}",
            description=description,
            scope=truth_gate.NEEDFIX_SCOPE,
        )["id"]
        for invariant, description in truth_gate.INVARIANTS.items()
    }
    _card(root, "plain-card")
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: [_worker("idle-5", 0)])

    result = truth_gate.run(root)

    assert result["drifts"] == []
    assert result["errors"] == []
    assert sorted(result["resolved_needfix_ids"]) == sorted(filed.values())
    for needfix_id in filed.values():
        assert needfix_store.get_needfix(root, needfix_id)["status"] == "resolved"


def test_a_drift_that_clears_resolves_its_needfix(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: WORKERS)
    first = truth_gate.run(root)

    LIVE_JOBS.add("job-stale")
    cleared = truth_gate.run(root)

    stale_id = first["needfix_ids"][truth_gate.STALE_ACCEPT_JOBS]
    assert truth_gate.STALE_ACCEPT_JOBS not in _drifts(cleared)
    assert cleared["resolved_needfix_ids"] == [stale_id]
    assert needfix_store.get_needfix(root, stale_id)["status"] == "resolved"


def test_an_unreadable_workforce_catalog_is_an_error_never_a_clean_pass(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    filed = needfix_store.add_needfix(
        root,
        title=f"truth_gate:{truth_gate.WORKFORCE_ATTRIBUTION}",
        description=truth_gate.INVARIANTS[truth_gate.WORKFORCE_ATTRIBUTION],
        scope=truth_gate.NEEDFIX_SCOPE,
    )

    def broken(_root):
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(truth_gate, "_workforce_rows", broken)

    result = truth_gate.run(root)

    assert [error["invariant"] for error in result["errors"]] == [truth_gate.WORKFORCE_ATTRIBUTION]
    assert "catalog unavailable" in result["errors"][0]["reason"]
    assert needfix_store.get_needfix(root, filed["id"])["status"] == "captured"
    assert not truth_gate._cache_path(root).exists()


def test_a_job_without_a_live_runner_and_no_readable_start_is_stale(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _job(root, "job-no-start", age=None)
    _job(root, "job-live-no-start", age=None)
    LIVE_JOBS.add("job-live-no-start")
    bad = root / accept_job.JOB_ROOT / "job-garbled"
    bad.mkdir(parents=True)
    (bad / accept_job.JOB_FILE).write_text("not json", encoding="utf-8")

    rows = truth_gate._accept_job_rows(root, datetime.now(timezone.utc))

    assert rows == [
        ["job-garbled", False, True],
        ["job-live-no-start", True, False],
        ["job-no-start", False, True],
    ]


def test_the_gate_never_mutates_cards_accept_jobs_or_workforce_rows(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seed_drifts(root)
    workers = copy.deepcopy(WORKERS)
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: workers)
    _readiness, db_path = task_store._require_ready(root)

    def cards() -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(db_path)) as conn:
            return conn.execute("SELECT * FROM tasks ORDER BY task_id").fetchall()

    def job_files() -> dict[str, str]:
        jobs = root / accept_job.JOB_ROOT
        return {
            path.relative_to(jobs).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(jobs.rglob("*"))
            if path.is_file()
        }

    before_cards, before_jobs = cards(), job_files()

    truth_gate.run(root)
    truth_gate.run(root)

    assert cards() == before_cards
    assert job_files() == before_jobs
    assert workers == WORKERS


def test_the_gate_reuses_the_brief_accept_job_walk():
    assert truth_gate.compact_rehydrate.pending_accept_jobs is compact_rehydrate.pending_accept_jobs
    assert truth_gate._STATUS_SQL is task_store._CANONICAL_STATUS_CASE_SQL


def test_schedule_reads_no_gate_input_on_the_callers_thread(tmp_path, monkeypatch):
    from aiworkhub import core

    root = _repo(tmp_path)
    readers: list[int] = []

    def rows(_root):
        readers.append(threading.get_ident())
        return []

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(truth_gate, "_workforce_rows", rows)
    truth_gate.run(root)
    readers.clear()

    reply = truth_gate.schedule(root)
    truth_gate._GATE_WORKERS[str(root.resolve())].join(timeout=60)

    assert reply["state"] == "scheduled"
    assert reply["drifts"] == 0
    assert readers and threading.get_ident() not in readers
    assert truth_gate._read_cache(root)["stats"] == {"hits": 1, "full_runs": 1}

    monkeypatch.setattr(core, "writes_allowed", lambda: False)
    assert truth_gate.schedule(root)["state"] == "skipped_read_only"


def test_schedule_names_what_the_last_background_run_could_not_evaluate(tmp_path, monkeypatch):
    from aiworkhub import core

    root = _repo(tmp_path)

    def broken(_root):
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(truth_gate, "_workforce_rows", broken)
    truth_gate._run_in_background(root.resolve())
    monkeypatch.setattr(core, "writes_allowed", lambda: False)

    assert "catalog unavailable" in truth_gate.schedule(root)["last_error"]

    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: [])
    truth_gate._run_in_background(root.resolve())
    assert "last_error" not in truth_gate.schedule(root)


def test_reviewer_subject_is_read_from_either_card_path_and_never_dropped(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _card(root, "subject-done", status="finished", worker_status="done")
    _card(root, "qr-terminal-path", topic="quality_review", status="blocked", worker_status="blocked",
          extra={"terminal_review": {"evidence": {"quality_review": {"target_task_id": "subject-done"}}}})
    _card(root, "qr-no-subject", topic="quality_review", status="blocked", worker_status="blocked")
    _card(root, "qr-missing-subject", topic="quality_review", status="blocked",
          worker_status="blocked", extra={"quality_review": {"target_task_id": "never-created"}})
    monkeypatch.setattr(truth_gate, "_workforce_rows", lambda _root: [])

    result = truth_gate.run(root)

    assert _drifts(result) == {
        truth_gate.ORPHAN_REVIEWER_CARDS: (2, ["qr-no-subject", "qr-terminal-path"]),
    }
