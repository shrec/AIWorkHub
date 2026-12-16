"""NF-2026-02737: dashboard history series must not re-scan on unrelated writes.

``build_history_series`` keyed its persisted payload on the task DB and
``-wal`` file stamps. Workers write the task DB constantly, so the key missed
on nearly every snapshot and all seven aggregates re-scanned a 1 GB store
(55% of a dashboard_reader's py-spy samples, terabytes of ReadTransferCount).

These tests seed a real canonical store and assert that:

* N unrelated writes -- other event kinds, other tables -- move the old file
  stamp key yet do NOT recompute the series;
* a write to an aggregated row DOES recompute it, and the result equals a
  full uncached recompute of the same store (parity);
* recomputation is bounded: stale-while-revalidate inside the floor, and a
  caller that finds a computation in flight serves the previous payload;
* the per-refresh mark query and ``cost_ledger_marks`` are index seeks, not
  table scans, and the mark's VM work does not grow with the event count.
"""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import cost_ledger, dashboard, history_series, sqlite_readonly, task_store


_DAY = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
_STAMP = f"{_DAY}T00:00:00+00:00"


def _db(repo: Path) -> Path:
    return Path(task_store.canonical_db_path(repo))


def _seeded_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    task_store.reset_storage_readiness_cache()
    assert task_store.storage_readiness(repo).ready
    conn = sqlite3.connect(str(_db(repo)))
    try:
        cards = [
            ("W-1", "task_mcp", [("terminal_review", {"substatus": "review_ready"}),
                                  ("accept_review", {}),
                                  ("usage_record", {"total_tokens": 10, "role": "worker"})]),
            ("W-2", "task_mcp", [("terminal_failure", {"substatus": "timed_out"}),
                                  ("reject_review", {}),
                                  ("usage_record", {"total_tokens": 7, "cost_observed": True,
                                                    "cost_usd": 0.5})]),
            ("R-1", "quality_review", [("accept_review", {})]),
        ]
        for task_id, topic, events in cards:
            _insert_task(conn, task_id, topic)
            for event, payload in events:
                _insert_event(conn, task_id, event, payload)
        conn.commit()
    finally:
        conn.close()
    return repo


def _insert_task(conn: sqlite3.Connection, task_id: str, topic: str) -> None:
    conn.execute(
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
        "objective, card_json, created_at, updated_at, started_at, completed_at) "
        "VALUES (?, 'codex_worker', ?, 'finished', 'done', '', '', ?, ?, ?, ?, ?)",
        (
            task_id,
            topic,
            json.dumps({"task_id": task_id, "topic": topic, "risk_tier": "low"}),
            _STAMP,
            _STAMP,
            f"{_DAY}T00:01:00+00:00",
            f"{_DAY}T00:04:00+00:00",
        ),
    )


def _insert_event(
    conn: sqlite3.Connection, task_id: str, event: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, ?, 'codex', ?, ?)",
        (task_id, event, json.dumps(payload), _STAMP),
    )


def _write(repo: Path, statement: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(str(_db(repo)))
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


def _unrelated_write(repo: Path, index: int) -> None:
    """A write the history never aggregates: a non-aggregated event kind and a
    table no history query reads. Both move the DB/WAL file stamps."""
    _write(
        repo,
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES ('W-1', 'heartbeat', 'codex', ?, ?)",
        (json.dumps({"n": index}), _STAMP),
    )
    _write(repo, "CREATE TABLE IF NOT EXISTS nf02737_probe(x INTEGER)")
    _write(repo, "INSERT INTO nf02737_probe(x) VALUES (?)", (index,))


def _old_file_stamp_key(repo: Path) -> list[Any]:
    """The pre-fix persisted key terms: the DB and ``-wal`` file stamps."""
    db_path = _db(repo)
    return [
        cost_ledger.persisted_stamp(db_path),
        cost_ledger.persisted_stamp(f"{db_path}-wal"),
    ]


def _comparable(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop only the per-build fields: wall-clock time and query timings."""
    value = copy.deepcopy(payload)
    value.pop("generated_at", None)
    value.pop("query_cost", None)
    return value


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count aggregate runs: each opens exactly one read-only connection."""
    calls = {"aggregate_runs": 0}
    original = sqlite_readonly.connect_readonly

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls["aggregate_runs"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(history_series.sqlite_readonly, "connect_readonly", counting)
    history_series.reset_history_series_cache()
    yield calls
    history_series.reset_history_series_cache()


# ------------------------------------------------------------ unrelated writes


def test_unrelated_writes_do_not_recompute_history_series(
    tmp_path: Path, counted: dict[str, int]
) -> None:
    repo = _seeded_repo(tmp_path)
    cold = history_series.build_history_series(repo, persist=True)
    assert cold["measured"] is True
    assert cold["query_cost"]["cache"] == "miss"
    assert counted["aggregate_runs"] == 1

    for index in range(8):
        before = _old_file_stamp_key(repo)
        _unrelated_write(repo, index)
        assert _old_file_stamp_key(repo) != before, "the old key would have missed"
        warm = history_series.build_history_series(repo, persist=True)
        assert warm["query_cost"]["cache"] == "hit"
        assert _comparable(warm) == _comparable(cold)

    assert counted["aggregate_runs"] == 1, "no unrelated write recomputed"
    assert history_series.CACHE_STATS["recomputes"] == 1
    assert history_series.CACHE_STATS["hits"] == 8

    # A fresh dashboard reader process: the mark-keyed persisted payload is
    # served without running the aggregates either.
    history_series._cache.clear()  # noqa: SLF001
    provider = dashboard.DashboardProvider(repo_root=repo).get_history_series()
    assert counted["aggregate_runs"] == 1
    assert _comparable(provider) == _comparable(cold)
    assert history_series.CACHE_STATS["persisted_hits"] == 1


# ------------------------------------------------------- aggregated row writes


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            lambda repo: _write(
                repo,
                "INSERT INTO task_events(task_id, event, runner, payload_json, "
                "created_at) VALUES ('W-1', 'usage_record', 'codex', ?, ?)",
                (json.dumps({"total_tokens": 99, "role": "worker"}), _STAMP),
            ),
            id="new_usage_record",
        ),
        pytest.param(
            lambda repo: _write(
                repo,
                "INSERT INTO task_events(task_id, event, runner, payload_json, "
                "created_at) VALUES ('W-2', 'accept_review', 'codex', '{}', ?)",
                (_STAMP,),
            ),
            id="new_decision",
        ),
        pytest.param(
            lambda repo: _write(
                repo,
                "UPDATE tasks SET completed_at = ?, updated_at = ? WHERE task_id = 'W-1'",
                (f"{_DAY}T00:09:00+00:00", f"{_DAY}T00:09:00+00:00"),
            ),
            id="updated_task_row",
        ),
        pytest.param(
            lambda repo: _write(repo, "DELETE FROM tasks WHERE task_id = 'R-1'"),
            id="deleted_task_row",
        ),
    ],
)
def test_aggregated_write_recomputes_with_full_recompute_parity(
    tmp_path: Path, counted: dict[str, int], change: Any
) -> None:
    repo = _seeded_repo(tmp_path)
    first = history_series.build_history_series(repo, persist=True)
    assert counted["aggregate_runs"] == 1

    change(repo)
    second = history_series.build_history_series(repo, persist=True)
    assert second["query_cost"]["cache"] == "miss"
    assert counted["aggregate_runs"] == 2
    assert _comparable(second) != _comparable(first)

    # Parity: the cached path equals today's full, uncached recompute.
    full = history_series.build_history_series(repo, use_cache=False)
    assert _comparable(second) == _comparable(full)
    again = history_series.build_history_series(repo, persist=True)
    assert again["query_cost"]["cache"] == "hit"
    assert _comparable(again) == _comparable(full)


def test_cold_payload_matches_full_recompute(tmp_path: Path, counted: dict[str, int]) -> None:
    repo = _seeded_repo(tmp_path)
    cached = history_series.build_history_series(repo, persist=True)
    full = history_series.build_history_series(repo, use_cache=False)
    assert _comparable(cached) == _comparable(full)
    totals = full["daily_decisions"]["totals"]
    assert totals["work_card"]["accepted"] == 1
    assert totals["work_card"]["rejected"] == 1
    assert totals["reviewer_child"]["accepted"] == 1


# --------------------------------------------------------- bounded recompute


def test_recompute_floor_serves_stale_then_revalidates(
    tmp_path: Path, counted: dict[str, int]
) -> None:
    repo = _seeded_repo(tmp_path)
    first = history_series.build_history_series(repo, min_recompute_seconds=3600)
    _insert_usage(repo)

    stale = history_series.build_history_series(repo, min_recompute_seconds=3600)
    assert stale["query_cost"]["cache"] == "stale"
    assert _comparable(stale) == _comparable(first)
    assert counted["aggregate_runs"] == 1
    assert history_series.CACHE_STATS["stale_serves"] == 1

    fresh = history_series.build_history_series(repo, min_recompute_seconds=0)
    assert fresh["query_cost"]["cache"] == "miss"
    assert counted["aggregate_runs"] == 2
    assert _comparable(fresh) == _comparable(
        history_series.build_history_series(repo, use_cache=False)
    )


def test_a_computation_in_flight_is_not_duplicated(
    tmp_path: Path, counted: dict[str, int]
) -> None:
    repo = _seeded_repo(tmp_path)
    first = history_series.build_history_series(repo)
    _insert_usage(repo)

    # Another thread holds the single-flight lock: this caller must not start
    # a second computation; it serves the previous payload at once.
    assert history_series._compute_lock.acquire(blocking=False)  # noqa: SLF001
    try:
        served = history_series.build_history_series(repo)
    finally:
        history_series._compute_lock.release()  # noqa: SLF001
    assert served["query_cost"]["cache"] == "stale"
    assert _comparable(served) == _comparable(first)
    assert counted["aggregate_runs"] == 1


def test_unreadable_mark_disables_the_cache(
    tmp_path: Path, counted: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: no mark means no cache and no persisted file, never stale."""
    repo = _seeded_repo(tmp_path)
    history_series.build_history_series(repo)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(task_store, "aggregate_change_mark", broken)
    payload = history_series.build_history_series(repo, persist=True)
    assert payload["query_cost"]["cache"] == "miss"
    assert counted["aggregate_runs"] == 2
    assert history_series.CACHE_STATS["mark_unavailable"] == 1
    assert not cost_ledger.persisted_payload_path(
        repo, history_series._PERSISTED_HISTORY_NAME  # noqa: SLF001
    ).exists()


def _insert_usage(repo: Path) -> None:
    _write(
        repo,
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES ('W-1', 'usage_record', 'codex', ?, ?)",
        (json.dumps({"total_tokens": 5, "role": "worker"}), _STAMP),
    )


# ------------------------------------------------------------ query plans


def _plan(repo: Path, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    conn = sqlite_readonly.connect_readonly(_db(repo))
    try:
        rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    finally:
        conn.close()
    return [str(row[-1]) for row in rows]


def _full_table_scans(plan: list[str]) -> list[str]:
    """Plan lines that read a whole ``tasks``/``task_events`` table.

    ``SCAN t USING COVERING INDEX`` reads only index pages (no ``card_json``
    or ``payload_json``) and is allowed; a bare ``SCAN t`` is not.
    """
    return [
        line
        for line in plan
        if re.match(r"SCAN (tasks|task_events)\b", line) and "COVERING INDEX" not in line
    ]


def test_change_mark_indexes_are_installed(tmp_path: Path) -> None:
    repo = _seeded_repo(tmp_path)
    conn = sqlite_readonly.connect_readonly(_db(repo))
    try:
        names = {str(row[1]) for row in conn.execute("PRAGMA index_list(tasks)")}
    finally:
        conn.close()
    assert {
        "idx_task_store_tasks_updated_at_mark",
        "idx_task_store_tasks_archived_at_mark",
    } <= names


def test_mark_queries_are_index_seeks_not_table_scans(tmp_path: Path) -> None:
    repo = _seeded_repo(tmp_path)
    events = history_series.AGGREGATED_EVENTS
    mark_plan = _plan(repo, task_store.aggregate_change_mark_sql(len(events)), events)
    assert _full_table_scans(mark_plan) == [], mark_plan
    assert any("idx_task_store_events_event_id" in line for line in mark_plan), mark_plan
    assert any("idx_task_store_tasks_updated_at_mark" in line for line in mark_plan), mark_plan

    tasks_plan = _plan(repo, task_store.COST_LEDGER_TASKS_MARK_SQL)
    assert _full_table_scans(tasks_plan) == [], tasks_plan
    assert any("idx_task_store_tasks_updated_at_mark" in line for line in tasks_plan), tasks_plan
    assert any("idx_task_store_tasks_archived_at_mark" in line for line in tasks_plan), tasks_plan

    usage_plan = _plan(repo, task_store.COST_LEDGER_USAGE_MARK_SQL)
    assert _full_table_scans(usage_plan) == [], usage_plan

    # The non-usage high-water is a reverse rowid walk that stops at the first
    # non-usage row from the tail (LIMIT 1): no sort, no temp structure. A
    # range MAX cannot seek ``event != ?``, so the walk is the cheaper plan;
    # its bounded cost is asserted in ``test_cost_ledger_other_mark_is_bounded``.
    other_plan = _plan(repo, task_store.COST_LEDGER_OTHER_MARK_SQL)
    assert not any("TEMP B-TREE" in line for line in other_plan), other_plan


def test_partial_mark_indexes_leave_existing_task_plans_alone(tmp_path: Path) -> None:
    """Existing ``ORDER BY updated_at`` / ``archived_at = ''`` queries over
    ``tasks`` must not switch to the mark indexes: they are partial on
    ``col > ''`` so only a query carrying that exact term can use them."""
    repo = _seeded_repo(tmp_path)
    queries = [
        "SELECT task_id FROM tasks WHERE lower(worker_status) = 'finalize_failed' "
        "ORDER BY updated_at DESC LIMIT 5",
        "SELECT task_id FROM tasks WHERE status = 'review' ORDER BY updated_at DESC LIMIT 5",
        "SELECT task_id FROM tasks WHERE archived_at = '' AND status = 'review'",
        "SELECT task_id FROM tasks ORDER BY updated_at DESC LIMIT 5",
    ]
    for sql in queries:
        plan = _plan(repo, sql)
        assert not any("_mark" in line for line in plan), (sql, plan)


def _vm_steps(repo: Path, sql: str, params: tuple[Any, ...] = ()) -> int:
    """SQLite VM instructions one statement executes (rows-touched proxy)."""
    conn = sqlite_readonly.connect_readonly(_db(repo))
    steps = {"n": 0}

    def tick() -> int:
        steps["n"] += 1
        return 0

    try:
        conn.set_progress_handler(tick, 1)
        conn.execute(sql, params).fetchall()
    finally:
        conn.set_progress_handler(None, 1)
        conn.close()
    return steps["n"]


def test_cost_ledger_other_mark_is_bounded(tmp_path: Path) -> None:
    """2000 older mixed events do not lengthen the tail walk."""
    repo = _seeded_repo(tmp_path)
    small = _vm_steps(repo, task_store.COST_LEDGER_OTHER_MARK_SQL)
    conn = sqlite3.connect(str(_db(repo)))
    try:
        for index in range(2000):
            _insert_event(conn, "W-1", "usage_record", {"n": index})
            _insert_event(conn, "W-1", "heartbeat", {"n": index})
        conn.commit()
    finally:
        conn.close()
    large = _vm_steps(repo, task_store.COST_LEDGER_OTHER_MARK_SQL)
    assert large <= small + 64, (small, large)


def test_cost_ledger_marks_shape_is_unchanged(tmp_path: Path) -> None:
    repo = _seeded_repo(tmp_path)
    marks = task_store.cost_ledger_marks(repo)
    assert marks["usage_count"] == 2
    fingerprint = marks["store_fingerprint"]
    assert fingerprint[0] == str(_db(repo))
    assert fingerprint[2] == 3
    assert fingerprint[3] == _STAMP
    assert fingerprint[4] == ""


def test_history_event_aggregates_use_the_event_index(tmp_path: Path) -> None:
    """The task_events side of every aggregate is an index search.

    ``card_population`` and ``card_dimensions`` still read ``tasks`` on a
    recompute; that now happens only when an aggregated row changed, never
    per refresh.
    """
    repo = _seeded_repo(tmp_path)
    since = "2000-01-01"
    topic = history_series.EXCLUDED_TOPICS[0]
    params = {
        "terminal_outcomes": (topic, since),
        "daily_decisions": (topic, since),
        "usage": (since,),
        "retry_tokens": (since,),
        "rejection_depth": (topic,),
        "model_outcomes": (topic,),
        "card_dimensions": (topic, since),
    }
    for name, sql in history_series.HISTORY_SERIES_QUERIES.items():
        plan = _plan(repo, sql, params[name])
        bare = [line for line in plan if re.match(r"SCAN task_events\b", line)
                and "INDEX" not in line]
        assert bare == [], (name, plan)


def test_mark_work_does_not_grow_with_the_event_count(tmp_path: Path) -> None:
    """Rows scanned per refresh are bounded: O(log n) seeks, not O(n) scans."""
    repo = _seeded_repo(tmp_path)
    events = history_series.AGGREGATED_EVENTS
    sql = task_store.aggregate_change_mark_sql(len(events))

    small = _vm_steps(repo, sql, events)
    conn = sqlite3.connect(str(_db(repo)))
    try:
        for index in range(2000):
            _insert_event(conn, "W-1", events[index % len(events)], {"n": index})
            _insert_event(conn, "W-1", "heartbeat", {"n": index})
        conn.commit()
    finally:
        conn.close()
    large = _vm_steps(repo, sql, events)
    assert large <= small + 64, (small, large)


def test_aggregated_events_cover_every_query_literal() -> None:
    """The mark watches exactly the event kinds the queries read."""
    literals: set[str] = set()
    for sql in history_series.HISTORY_SERIES_QUERIES.values():
        for single, group in re.findall(
            r"\bevent\s*(?:=\s*'([a-z_]+)'|IN\s*\(([^)]*)\))", sql
        ):
            if single:
                literals.add(single)
            literals.update(re.findall(r"'([a-z_]+)'", group))
    assert literals == set(history_series.AGGREGATED_EVENTS)


# ------------------------------------------------------------ age ceiling


def test_mark_equal_payload_expires_after_age_ceiling(
    tmp_path: Path, counted: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An UPDATE that leaves MAX(updated_at) alone does not move the mark,
    so a mark-equal payload (memo and persisted) is trusted only up to
    MAX_PAYLOAD_AGE_SECONDS."""
    repo = _seeded_repo(tmp_path)
    history_series.build_history_series(repo, persist=True)
    _write(repo, "UPDATE tasks SET topic='moved' WHERE task_id='W-1'")
    warm = history_series.build_history_series(repo, persist=True)
    assert warm["query_cost"]["cache"] == "hit"
    assert counted["aggregate_runs"] == 1

    monkeypatch.setattr(history_series, "MAX_PAYLOAD_AGE_SECONDS", 0.0)
    fresh = history_series.build_history_series(repo, persist=True)
    assert fresh["query_cost"]["cache"] == "miss"
    assert counted["aggregate_runs"] == 2
    assert history_series.CACHE_STATS["persisted_hits"] == 0
