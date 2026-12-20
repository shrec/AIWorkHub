"""NF-2026-02886: the snapshot memo key ignores bookkeeping-only writes.

``_snapshot_generation_key`` was a file stamp of the task DB (+ ``-wal`` and
the ``-shm`` wal-index header), the process_logs directories and the
needfix/roadmap/skills files. Bookkeeping writers (callback_route_seen,
review reconciliation state, needfix_meta, a process_logs directory entry)
moved it ~8 times a minute on an idle store, and each move rebuilt the
snapshot for 1.7 s on the single-threaded reader. These tests seed real
stores and assert:

* bookkeeping writes leave the key unchanged and the next snapshot is a hit;
* a real change to a rendered input (task status, task event, needfix row)
  changes the key and forces a rebuild;
* an unreadable input still fails closed: no key, a rebuild every time.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    callback_store,
    core,
    dashboard,
    dashboard_mcp_app,
    needfix_store,
    task_store,
)

_STAMP = "2026-12-20T10:00:00.000000+00:00"
_LATER = "2026-12-20T10:00:01.000000+00:00"


def _built_snapshot() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "storage": {"ready": True, "reason": "ready"},
        "tasks": {"pending": [{"task_id": "T-NF02886"}]},
        "errors": [],
    }


class _CountingBuilder:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_kwargs: Any) -> dict[str, Any]:
        self.calls += 1
        return _built_snapshot()


def _commit(db: Path, statement: str, params: tuple[Any, ...] = ()) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(statement, params)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def repo(monkeypatch, tmp_path: Path) -> Path:
    """A real canonical queue and NeedFix store with one task and one record."""
    monkeypatch.delenv(dashboard_mcp_app.process_launcher.PROCESS_LOG_ENV, raising=False)
    monkeypatch.setattr(dashboard_mcp_app, "_SNAPSHOT_BUILD_CACHE", {})
    monkeypatch.setattr(
        dashboard_mcp_app, "_SNAPSHOT_BUILD_CACHE_STATS", {"hit": 0, "miss": 0, "key_error": 0}
    )
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    task_store.reset_storage_readiness_cache()
    needfix_store.initialize_repository(root)
    assert _queue(root).is_file()
    assert _needfix(root).is_file()
    _commit(
        _queue(root),
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
        "objective, card_json, created_at, updated_at) "
        "VALUES ('T-NF02886', 'codex_worker', 'dashboard', 'pending', '', '', '', '{}', ?, ?)",
        (_STAMP, _STAMP),
    )
    _commit(
        _needfix(root),
        "INSERT INTO needfix(id, dedupe_key, title, description, provenance_json, status, "
        "created_at, updated_at) VALUES ('NF-2026-90001', 'nf02886', 'memo key', 'idle', "
        "'{}', 'open', ?, ?)",
        (_STAMP, _STAMP),
    )
    return root


def _queue(root: Path) -> Path:
    return root.joinpath(*dashboard_mcp_app._TASK_QUEUE_DB_REL)  # noqa: SLF001


def _needfix(root: Path) -> Path:
    return root.joinpath(*needfix_store.NEEDFIX_DB_REL)


def _key(root: Path) -> tuple[Any, ...] | None:
    return dashboard_mcp_app._snapshot_generation_key(root)  # noqa: SLF001


def _bookkeeping_writes(root: Path) -> None:
    """Exactly the idle writers measured on 2026-12-20; none is rendered."""
    conn = sqlite3.connect(str(_queue(root)))
    try:
        callback_store._record_route_origin_seen(conn, "codex", "thread-nf02886")  # noqa: SLF001
        callback_store._record_route_origin_seen(conn, "codex", "thread-nf02886")  # noqa: SLF001
        # The reconciler owns this table's DDL; write one row in whatever
        # shape it has, so the test tracks the real schema, not a guess.
        conn.execute(
            "CREATE TABLE IF NOT EXISTS review_reconciliation_state("
            "key TEXT PRIMARY KEY, value TEXT)"
        )
        columns = [
            (str(row[1]), str(row[2] or "").upper())
            for row in conn.execute("PRAGMA table_info(review_reconciliation_state)")
        ]
        assert columns, "review_reconciliation_state has no columns"
        conn.execute(
            "INSERT OR REPLACE INTO review_reconciliation_state("
            f"{', '.join(name for name, _ in columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple(
                1 if "INT" in decl else 1.0 if "REAL" in decl else f"nf02886-{name}-{_LATER}"
                for name, decl in columns
            ),
        )
        conn.commit()
    finally:
        conn.close()
    _commit(
        _needfix(root),
        "INSERT OR REPLACE INTO needfix_meta(key, value) VALUES ('nf02886_probe', ?)",
        (_LATER,),
    )
    logs = root / ".aiworkhub" / "runtime" / "process_logs"
    for directory in (logs, logs / "processes"):
        directory.mkdir(parents=True, exist_ok=True)
        scratch = directory / "status.json.tmp"
        scratch.write_text("{}", encoding="utf-8")
        scratch.unlink()


def test_bookkeeping_writes_keep_the_key_and_the_memo_hit(monkeypatch, repo: Path):
    baseline = _key(repo)
    assert baseline is not None

    _bookkeeping_writes(repo)
    assert _key(repo) == baseline

    builder = _CountingBuilder()
    monkeypatch.setattr(dashboard, "build_snapshot", builder)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    first = dashboard_mcp_app._memoized_build_snapshot({"summary_only": False}, cacheable=True)  # noqa: SLF001
    _bookkeeping_writes(repo)
    second = dashboard_mcp_app._memoized_build_snapshot({"summary_only": False}, cacheable=True)  # noqa: SLF001

    assert builder.calls == 1
    assert second == first
    assert dashboard_mcp_app._snapshot_build_cache_stats() == {"hit": 1, "miss": 1, "key_error": 0}


@pytest.mark.parametrize(
    ("label", "store", "statement", "params"),
    [
        (
            "task_status",
            "queue",
            "UPDATE tasks SET status='processing', updated_at=? WHERE task_id='T-NF02886'",
            (_LATER,),
        ),
        (
            "task_event",
            "queue",
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES ('T-NF02886', 'claim', 'codex', '{}', ?)",
            (_LATER,),
        ),
        (
            "needfix_update",
            "needfix",
            "UPDATE needfix SET status='task_planned', updated_at=? WHERE id='NF-2026-90001'",
            (_LATER,),
        ),
        (
            "needfix_insert",
            "needfix",
            "INSERT INTO needfix(id, dedupe_key, title, description, provenance_json, status, "
            "created_at, updated_at) VALUES ('NF-2026-90002', 'nf02886-b', 't', 'd', '{}', "
            "'open', ?, ?)",
            (_STAMP, _STAMP),
        ),
    ],
)
def test_a_rendered_change_moves_the_key_and_rebuilds(
    monkeypatch, repo: Path, label: str, store: str, statement: str, params: tuple[Any, ...]
):
    builder = _CountingBuilder()
    monkeypatch.setattr(dashboard, "build_snapshot", builder)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    build = dashboard_mcp_app._memoized_build_snapshot  # noqa: SLF001
    baseline = _key(repo)
    build({"summary_only": False}, cacheable=True)
    build({"summary_only": False}, cacheable=True)
    assert builder.calls == 1, label

    _commit(_queue(repo) if store == "queue" else _needfix(repo), statement, params)

    assert _key(repo) != baseline, label
    build({"summary_only": False}, cacheable=True)
    assert builder.calls == 2, label
    build({"summary_only": False}, cacheable=True)
    assert builder.calls == 2, label


def test_an_unreadable_store_fails_closed_to_a_rebuild(monkeypatch, repo: Path):
    builder = _CountingBuilder()
    monkeypatch.setattr(dashboard, "build_snapshot", builder)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    build = dashboard_mcp_app._memoized_build_snapshot  # noqa: SLF001
    build({"summary_only": False}, cacheable=True)

    needfix = _needfix(repo)
    for sidecar in (Path(f"{needfix}-wal"), Path(f"{needfix}-shm")):
        sidecar.unlink(missing_ok=True)
    needfix.write_bytes(b"not a sqlite database " * 64)
    with pytest.raises(sqlite3.DatabaseError):
        _key(repo)

    build({"summary_only": False}, cacheable=True)
    build({"summary_only": False}, cacheable=True)
    assert builder.calls == 3
    assert dashboard_mcp_app._snapshot_build_cache_stats()["key_error"] == 2
    assert dashboard_mcp_app._snapshot_build_cache_stats()["hit"] == 0


def test_a_queue_missing_a_marked_table_fails_closed(repo: Path):
    _commit(_queue(repo), "DROP TABLE task_events")
    with pytest.raises(sqlite3.OperationalError):
        _key(repo)


def test_a_degraded_immutable_read_is_never_a_mark(monkeypatch, repo: Path):
    real_connect = dashboard_mcp_app.sqlite_readonly.connect_readonly

    def immutable(path, **kwargs):
        conn = real_connect(path, **kwargs)
        conn.readonly_fallback = dashboard_mcp_app.sqlite_readonly.FALLBACK_IMMUTABLE
        return conn

    monkeypatch.setattr(dashboard_mcp_app.sqlite_readonly, "connect_readonly", immutable)
    with pytest.raises(sqlite3.OperationalError, match="snapshot_key_degraded_read"):
        _key(repo)


def test_absent_auxiliary_stores_are_part_of_the_key(repo: Path):
    with_needfix = _key(repo)
    assert with_needfix is not None
    needfix = _needfix(repo)
    for path in (needfix, Path(f"{needfix}-wal"), Path(f"{needfix}-shm")):
        path.unlink(missing_ok=True)
    without = _key(repo)
    assert without is not None
    assert without != with_needfix
