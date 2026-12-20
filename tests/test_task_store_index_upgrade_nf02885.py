"""NF-2026-02885: existing stores gain additive indexes without Initialize.

``_upgrade_compatible_schema`` ran only from ``initialize_repository``, so a
release that added only indexes left them dormant on every existing store.
These tests put a ready store back into the old shape (indexes dropped) and
assert that the first WRITABLE open installs them once per process, that
read-only opens never do, that a locked store defers instead of failing the
caller, and that the dashboard queries then plan the measured index paths.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest

from aiworkhub import sqlite_readonly, task_store

# Indexes added after many canonical stores were created.
_NEW_INDEXES = (
    "idx_task_store_tasks_updated_at_mark",
    "idx_task_store_tasks_archived_at_mark",
    "idx_task_store_callback_outbox_task",
    "idx_task_store_tasks_updated_at_order",
    "idx_task_store_tasks_status_counts",
)


@pytest.fixture(autouse=True)
def _fresh_memos() -> Iterator[None]:
    task_store.reset_additive_index_memo()
    task_store.reset_storage_readiness_cache()
    yield
    task_store.reset_additive_index_memo()
    task_store.reset_storage_readiness_cache()


def _ready_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    repo = tmp_path / name
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db = task_store._require_ready(repo)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        for number in range(12):
            stamp = f"2026-03-{number + 1:02d}T00:00:00+00:00"
            conn.execute(
                "INSERT INTO tasks(task_id, status, worker_status, card_json, created_at, updated_at) "
                "VALUES (?, ?, 'unclaimed', '{}', ?, ?)",
                (f"T{(number * 5) % 12:02d}", ("pending", "review", "finished")[number % 3], stamp, stamp),
            )
        conn.commit()
    return repo, Path(db)


def _old_shape_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    """A ready store whose additive indexes predate this release (dropped)."""
    repo, db = _ready_repo(tmp_path, name)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("".join(f"DROP INDEX IF EXISTS {name};" for name in _NEW_INDEXES))
    task_store.reset_additive_index_memo()
    task_store.reset_storage_readiness_cache()
    return repo, db


def _index_names(db: Path) -> set[str]:
    with contextlib.closing(sqlite_readonly.connect_readonly(db)) as conn:
        return {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND sql IS NOT NULL")
        }


def _plan(db: Path, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[int, int, str]]:
    with contextlib.closing(sqlite_readonly.connect_readonly(db)) as conn:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return [(int(row[0]), int(row[1]), str(row[3])) for row in rows]


def _details(db: Path, sql: str, params: tuple[Any, ...] = ()) -> str:
    return " | ".join(detail for _node, _parent, detail in _plan(db, sql, params))


def _writable_open(db: Path, **kwargs: Any) -> None:
    conn = task_store._connect(db, **kwargs)
    conn.close()


def _forbid_initialize(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the explicit Initialize/upgrade path must not run")

    monkeypatch.setattr(task_store, "initialize_repository", refused)
    monkeypatch.setattr(task_store, "_upgrade_compatible_schema", refused)


def test_old_shape_store_gains_indexes_on_first_writable_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, db = _old_shape_repo(tmp_path)
    assert not set(_NEW_INDEXES) & _index_names(db)
    _forbid_initialize(monkeypatch)
    calls: list[int] = []
    original = task_store.ensure_additive_indexes

    def counted(conn: sqlite3.Connection) -> bool:
        calls.append(1)
        return original(conn)

    monkeypatch.setattr(task_store, "ensure_additive_indexes", counted)

    _writable_open(db)
    assert set(_NEW_INDEXES) <= _index_names(db)
    assert len(calls) == 1
    assert task_store.ADDITIVE_INDEX_STATS["ensured"] == 1

    # Memoized: a second open runs no DDL, so an index dropped behind its back
    # is not recreated by this process.
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP INDEX idx_task_store_tasks_status_counts")
        conn.commit()
    _writable_open(db)
    assert len(calls) == 1
    assert task_store.ADDITIVE_INDEX_STATS["hits"] == 1
    assert "idx_task_store_tasks_status_counts" not in _index_names(db)


def test_read_only_paths_never_create_an_index(tmp_path: Path) -> None:
    repo, db = _old_shape_repo(tmp_path)
    assert task_store.storage_readiness(repo).ready
    task_store.exact_status_counts(repo)
    task_store.list_tasks(repo)
    task_store.list_task_cards(repo, limit=5)
    task_store.list_review_queue_cards(repo)
    task_store.aggregate_change_mark(repo, ("usage_record",))
    task_store.cost_ledger_marks(repo)
    task_store._connect(db, readonly=True).close()
    # The dashboard reader's scope never runs DDL, even on a writable open.
    with task_store.read_only_readiness():
        task_store._connect(db).close()

    assert not set(_NEW_INDEXES) & _index_names(db)
    assert task_store.ADDITIVE_INDEX_STATS == {"hits": 0, "ensured": 0, "deferred": 0}


def test_locked_store_defers_without_failing_the_caller(tmp_path: Path) -> None:
    _repo, db = _old_shape_repo(tmp_path)
    holder = sqlite3.connect(db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        conn = task_store._connect(db, busy_timeout_ms=50)
        try:
            # The caller still gets a usable connection with its own timeout.
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 12
            assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 50
        finally:
            conn.close()
        assert task_store.ADDITIVE_INDEX_STATS["deferred"] == 1
        assert task_store.ADDITIVE_INDEX_STATS["ensured"] == 0
    finally:
        holder.rollback()
        holder.close()
    assert not set(_NEW_INDEXES) & _index_names(db)

    # Not memoized: the next writable open retries and succeeds.
    _writable_open(db)
    assert set(_NEW_INDEXES) <= _index_names(db)
    assert task_store.ADDITIVE_INDEX_STATS["ensured"] == 1


def test_upgraded_old_shape_store_plans_the_measured_index_paths(tmp_path: Path) -> None:
    _repo, db = _old_shape_repo(tmp_path)
    list_sql = task_store.LIST_TASKS_SELECT_SQL + task_store.LIST_TASKS_ORDER_SQL
    before_counts = _details(db, task_store.EXACT_STATUS_COUNTS_SQL)
    assert "COVERING INDEX" not in before_counts, before_counts
    assert "USE TEMP B-TREE FOR ORDER BY" in _details(db, list_sql, (500,))

    _writable_open(db)

    counts_plan = _details(db, task_store.EXACT_STATUS_COUNTS_SQL)
    assert "USING COVERING INDEX" in counts_plan, counts_plan
    list_plan = _details(db, list_sql, (500,))
    assert "USE TEMP B-TREE FOR ORDER BY" not in list_plan, list_plan
    assert "idx_task_store_tasks_updated_at_order" in list_plan, list_plan

    mark_plan = _details(db, task_store.aggregate_change_mark_sql(1), ("usage_record",))
    assert "idx_task_store_tasks_updated_at_mark" in mark_plan, mark_plan
    tasks_mark_plan = _details(db, task_store.COST_LEDGER_TASKS_MARK_SQL)
    assert "idx_task_store_tasks_updated_at_mark" in tasks_mark_plan, tasks_mark_plan
    assert "idx_task_store_tasks_archived_at_mark" in tasks_mark_plan, tasks_mark_plan

    # The review queue keeps its MULTI-INDEX OR over the lower() indexes.
    values = task_store._REVIEW_STATUS_VALUES
    review_sql = task_store._REVIEW_QUEUE_SQL.format(placeholders=",".join("?" for _ in values))
    review_plan = _details(db, review_sql, (*values, *values, 500))
    assert "MULTI-INDEX OR" in review_plan, review_plan

    # list_task_cards keeps its rowid lookup under one nested tasks scan.
    cards_plan = _plan(db, task_store._LIST_TASK_CARDS_SQL, (10,))
    assert any(d.startswith("SEARCH") and "rowid=?" in d for _n, _p, d in cards_plan), cards_plan
    scans = [(node, parent) for node, parent, d in cards_plan if re.match(r"SCAN (TABLE )?tasks\b", d)]
    assert len(scans) == 1 and scans[0][1] != 0, cards_plan

    for sql in (
        "SELECT task_id FROM tasks WHERE status = 'review' ORDER BY updated_at DESC LIMIT 5",
        "SELECT task_id FROM tasks WHERE archived_at = '' AND status = 'review'",
        "SELECT task_id FROM tasks ORDER BY updated_at DESC LIMIT 5",
    ):
        assert "_mark" not in _details(db, sql), sql


def test_fresh_and_upgraded_stores_carry_the_same_indexes(tmp_path: Path) -> None:
    _fresh_repo, fresh_db = _ready_repo(tmp_path, "fresh")
    _old_repo, old_db = _old_shape_repo(tmp_path, "old")
    _writable_open(old_db)
    fresh = _index_names(fresh_db)
    assert set(_NEW_INDEXES) <= fresh
    assert fresh == _index_names(old_db)


def test_listing_indexes_are_idempotent_and_statless(tmp_path: Path) -> None:
    _repo, db = _old_shape_repo(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert task_store.ensure_task_listing_indexes(conn) is True
        assert task_store.ensure_task_listing_indexes(conn) is False
        assert task_store.ensure_additive_indexes(conn) is True  # mark/outbox still missing
        assert task_store.ensure_additive_indexes(conn) is False
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone() is None
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE tasks(task_id TEXT, updated_at TEXT)")
        # A legacy tasks table without the guarded columns is left alone.
        assert task_store.ensure_task_listing_indexes(conn) is False
