"""NF-2026-02872: task-store index gaps and duplicate callback state indexes."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    auto_accept_earned_autonomy as earned,
    callback_store,
    fresh_task_store,
    task_store,
)

_EVENTS = (earned.EVENT_ACCEPT, earned.EVENT_AUTO_ACCEPTED, earned.EVENT_REJECT)
_OUTBOX_INDEX = "idx_task_store_callback_outbox_task"
_CLASS_INDEX = "idx_task_store_tasks_runner_work_kind"
_STATE_INDEXES = {
    "callback_outbox": "idx_task_store_callback_outbox_state",
    "callback_batches": "idx_task_store_callback_batches_state",
}
# callback_store.enqueue_callback's duplicate probe and callback_review_waiting's
# per-card read, restated because neither is a module constant.
_OUTBOX_QUERIES = (
    (
        "SELECT 1 FROM callback_outbox WHERE task_id=? AND provider=? AND origin_thread_id=? "
        "AND transition=? AND episode_id=? LIMIT 1",
        ("t", "p", "o", "review", "0"),
    ),
    (
        "SELECT origin_thread_id, state FROM callback_outbox "
        "WHERE task_id=? AND provider IN (?, ?) AND episode_id=?",
        ("t", "p", "q", "0"),
    ),
)


def _legacy_store(tmp_path: Path) -> tuple[Path, Path]:
    """A ready store put back into the pre-migration shape, both duplicates present."""
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db = task_store._require_ready(repo)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            f"DROP INDEX {_OUTBOX_INDEX};"
            f"DROP INDEX {_CLASS_INDEX};"
            "DROP INDEX idx_task_store_tasks_card_invalid;"
            "CREATE INDEX idx_callback_outbox_state ON callback_outbox(state);"
            "CREATE INDEX idx_callback_batches_state ON callback_batches(state);"
        )
    return repo, db


def _plan(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> str:
    return " | ".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


def _state_only_indexes(conn: sqlite3.Connection, table: str) -> list[str]:
    return [
        str(row[1])
        for row in conn.execute(f"PRAGMA index_list({table})").fetchall()
        if [str(info[2]) for info in conn.execute(f"PRAGMA index_info({row[1]})")] == ["state"]
    ]


def _add_task(conn: sqlite3.Connection, task_id: str, card_json: str) -> None:
    conn.execute(
        "INSERT INTO tasks(task_id, card_json, created_at, updated_at) VALUES (?, ?, 'now', 'now')",
        (task_id, card_json),
    )


def _add_event(conn: sqlite3.Connection, task_id: str, event: str) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, payload_json, created_at) VALUES (?, ?, '{}', 'now')",
        (task_id, event),
    )


def test_callback_outbox_lookups_search_by_task_id_after_migration(tmp_path: Path) -> None:
    _repo, db = _legacy_store(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        for sql, params in _OUTBOX_QUERIES:
            assert "SCAN callback_outbox" in _plan(conn, sql, params)

    assert task_store._upgrade_compatible_schema(db) is True

    with contextlib.closing(sqlite3.connect(db)) as conn:
        for sql, params in _OUTBOX_QUERIES:
            plan = _plan(conn, sql, params)
            assert f"SEARCH callback_outbox USING INDEX {_OUTBOX_INDEX}" in plan
            assert "SCAN callback_outbox" not in plan


def test_earned_autonomy_query_uses_class_index_with_identical_rows(tmp_path: Path) -> None:
    repo, db = _legacy_store(tmp_path)
    assert task_store._upgrade_compatible_schema(db) is True
    with contextlib.closing(sqlite3.connect(db)) as conn:
        cards = [
            {"runner": runner, "work_kind": work_kind}
            for runner in ("runner_a", "runner_b", "runner_c")
            for work_kind in ("code", "docs")
        ] + [{"runner": "runner_a"}, {}]
        for number, card in enumerate(cards):
            _add_task(conn, f"T{number}", json.dumps(card))
        for event in (*_EVENTS, "other", earned.EVENT_ACCEPT):
            for number in range(len(cards)):
                _add_event(conn, f"T{number}", event)
        conn.commit()

    params = (*_EVENTS, "runner_a", "code", earned.HISTORY_ROW_LIMIT)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        plan = _plan(conn, earned.CLASS_ROWS_SQL, params)
    assert f"SEARCH t USING INDEX {_CLASS_INDEX}" in plan
    assert "SEARCH e USING INDEX idx_task_store_events_task_event_id" in plan
    indexed = [tuple(row) for row in earned._class_rows(repo, "runner_a", "code")]

    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(f"DROP INDEX {_CLASS_INDEX}")
        conn.commit()
        assert _CLASS_INDEX not in _plan(conn, earned.CLASS_ROWS_SQL, params)
        unfiltered = conn.execute(
            earned.CLASS_ROWS_SQL.replace("AND json_valid(t.card_json) ", ""), params
        ).fetchall()
    unindexed = [tuple(row) for row in earned._class_rows(repo, "runner_a", "code")]

    assert [row[1] for row in indexed] == [*_EVENTS, earned.EVENT_ACCEPT]
    assert indexed == unindexed == list(reversed(unfiltered))


def test_malformed_card_does_not_block_index_and_still_refuses_history(tmp_path: Path) -> None:
    repo, db = _legacy_store(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        _add_task(conn, "BROKEN", "{not-json")
        conn.commit()

    assert task_store._upgrade_compatible_schema(db) is True
    assert earned._class_rows(repo, "runner_a", "code") == []

    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE tasks SET card_json='{still-not-json' WHERE task_id='BROKEN'")
        _add_event(conn, "BROKEN", earned.EVENT_REJECT)
        conn.commit()
        assert "idx_task_store_tasks_card_invalid" in _plan(conn, earned.UNREADABLE_CARD_SQL, _EVENTS)

    with pytest.raises(ValueError, match="canonical_card_json_malformed"):
        earned._class_rows(repo, "runner_a", "code")


def test_one_state_index_per_table_survives_every_schema_path(tmp_path: Path) -> None:
    _repo, db = _legacy_store(tmp_path)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        for table in _STATE_INDEXES:
            assert len(_state_only_indexes(conn, table)) == 2

    assert task_store._upgrade_compatible_schema(db) is True

    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        callback_store.init_db(conn)
        conn.executescript(fresh_task_store._FRESH_SCHEMA)
        for table, name in _STATE_INDEXES.items():
            assert _state_only_indexes(conn, table) == [name]


def test_fresh_schema_uses_the_owned_state_index_names() -> None:
    assert task_store.CALLBACK_OUTBOX_STATE_INDEX_SQL in fresh_task_store._FRESH_SCHEMA
    assert task_store.CALLBACK_BATCHES_STATE_INDEX_SQL in fresh_task_store._FRESH_SCHEMA
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(fresh_task_store._FRESH_SCHEMA)
        for table, name in _STATE_INDEXES.items():
            assert _state_only_indexes(conn, table) == [name]


def test_store_with_only_the_dropped_names_keeps_a_state_index() -> None:
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(
            "CREATE TABLE callback_outbox(state TEXT);"
            "CREATE TABLE callback_batches(state TEXT);"
            "CREATE INDEX idx_callback_outbox_state ON callback_outbox(state);"
            "CREATE INDEX idx_callback_batches_state ON callback_batches(state);"
        )
        assert task_store.ensure_callback_state_indexes(conn) is True
        for table, name in _STATE_INDEXES.items():
            assert _state_only_indexes(conn, table) == [name]
        assert task_store.ensure_callback_state_indexes(conn) is False
        # A legacy outbox without the lookup columns is left alone, not broken.
        assert task_store.ensure_callback_outbox_task_index(conn) is False


def test_migration_is_idempotent_and_stays_statless(tmp_path: Path) -> None:
    _repo, db = _legacy_store(tmp_path)

    assert task_store._upgrade_compatible_schema(db) is True
    assert task_store._upgrade_compatible_schema(db) is False

    with contextlib.closing(sqlite3.connect(db)) as conn:
        for ensure in (
            task_store.ensure_event_indexes,
            task_store.ensure_task_status_index,
            task_store.ensure_task_worker_status_index,
            task_store.ensure_task_change_mark_index,
            task_store.ensure_callback_outbox_task_index,
            task_store.ensure_task_class_index,
            task_store.ensure_callback_state_indexes,
        ):
            assert ensure(conn) is False, ensure.__name__
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone() is None
