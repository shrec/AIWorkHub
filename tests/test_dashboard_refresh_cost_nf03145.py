"""NF-2026-03145: a warm dashboard refresh stops re-reading unchanged rows.

PART 1: ``list_tasks`` / ``list_task_cards`` answer a status filter from the
covering index and walk the newest-first index, with identical rows and order.
PART 2: the two decision-count methods memoize their last result against the
change mark of the rows they read.
"""

from __future__ import annotations

import contextlib
import copy
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest

from aiworkhub import dashboard, sqlite_readonly, task_store

_STATUSES = ("archived", "finished", "blocked", "review", "processing", "superseded", "pending")
_DROPPABLE_INDEXES = (
    "idx_task_store_tasks_status_counts",
    "idx_task_store_tasks_updated_at_order",
)
# (status, worker_status, archived_at) per canonical status.
_ROW_SHAPES = {
    "archived": ("finished", "done", "2026-02-01T00:00:00+00:00"),
    "finished": ("finished", "done", ""),
    "blocked": ("blocked_on_input", "unclaimed", ""),
    "review": ("review", "unclaimed", ""),
    "processing": ("processing", "claimed", ""),
    "superseded": ("superseded", "unclaimed", ""),
    "pending": ("pending", "unclaimed", ""),
}


@pytest.fixture(autouse=True)
def _fresh_memos() -> Iterator[None]:
    def clear() -> None:
        task_store.reset_additive_index_memo()
        task_store.reset_storage_readiness_cache()
        with dashboard._DECISION_MEMO_LOCK:
            dashboard._DECISION_MEMO.clear()

    clear()
    yield
    clear()


def _ready_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, Path]:
    repo = tmp_path / name
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db = task_store._require_ready(repo)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        for number in range(28):
            status, worker_status, archived_at = _ROW_SHAPES[_STATUSES[number % len(_STATUSES)]]
            stamp = f"2026-03-{number + 1:02d}T00:00:00+00:00"
            conn.execute(
                "INSERT INTO tasks(task_id, status, worker_status, archived_at, card_json, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, '{}', ?, ?)",
                (f"T{(number * 5) % 28:02d}", status, worker_status, archived_at, stamp, stamp),
            )
        conn.commit()
    return repo, Path(db)


def _write(db: Path, sql: str, params: tuple[Any, ...] = ()) -> None:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute(sql, params)
        conn.commit()


def _event(db: Path, event: str, task_id: str = "T00", payload: str = "{}") -> None:
    _write(
        db,
        "INSERT INTO task_events(task_id, event, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (task_id, event, payload, "2026-03-30T00:00:00+00:00"),
    )


def _plan_details(db: Path, sql: str) -> str:
    with contextlib.closing(sqlite_readonly.connect_readonly(db)) as conn:
        rows = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    return " | ".join(str(row[3]) for row in rows)


def _assert_status_filter_matches_post_filter(repo: Path) -> None:
    every = task_store.list_tasks(repo)
    every_cards = task_store.list_task_cards(repo)
    assert {item["status"] for item in every} == set(_STATUSES)
    for status in _STATUSES:
        assert task_store.list_tasks(repo, status=status) == [
            item for item in every if item["status"] == status
        ]
        assert task_store.list_task_cards(repo, status=status) == [
            item for item in every_cards if item["status"] == status
        ]


def test_status_filter_returns_the_post_filtered_rows_in_order(tmp_path: Path) -> None:
    repo, _db = _ready_repo(tmp_path)
    _assert_status_filter_matches_post_filter(repo)


def test_status_filter_plan_uses_covering_index_and_no_sorter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db = _ready_repo(tmp_path)
    seen: list[str] = []
    real_connect = task_store._connect

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(task_store, "_connect", traced)
    task_store.list_tasks(repo, status="review")
    executed = [sql for sql in seen if sql.lstrip().startswith("SELECT task_id, runner")]
    assert len(executed) == 1, seen
    details = _plan_details(db, executed[0])
    assert "USING COVERING INDEX idx_task_store_tasks_status_counts" in details, details
    assert "idx_task_store_tasks_updated_at_order" in details, details
    assert "USE TEMP B-TREE FOR ORDER BY" not in details, details


def test_status_filter_answers_without_the_new_indexes(tmp_path: Path) -> None:
    repo, db = _ready_repo(tmp_path)
    expected = {status: task_store.list_tasks(repo, status=status) for status in _STATUSES}
    expected_cards = {status: task_store.list_task_cards(repo, status=status) for status in _STATUSES}
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("".join(f"DROP INDEX IF EXISTS {name};" for name in _DROPPABLE_INDEXES))
    task_store.reset_additive_index_memo()
    task_store.reset_storage_readiness_cache()
    _assert_status_filter_matches_post_filter(repo)
    for status in _STATUSES:
        assert task_store.list_tasks(repo, status=status) == expected[status]
        assert task_store.list_task_cards(repo, status=status) == expected_cards[status]


class _Counter:
    """Counts calls of a wrapped function without changing its result."""

    def __init__(self) -> None:
        self.calls = 0


def _count_manager(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    counter = _Counter()
    real = task_store.manager_decision_counts

    def counted(root: Any) -> Any:
        counter.calls += 1
        return real(root)

    monkeypatch.setattr(task_store, "manager_decision_counts", counted)
    return counter


def _count_work_card(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    counter = _Counter()
    real = dashboard.DashboardProvider._compute_work_card_decision_counts

    def counted(self: Any) -> Any:
        counter.calls += 1
        return real(self)

    monkeypatch.setattr(dashboard.DashboardProvider, "_compute_work_card_decision_counts", counted)
    return counter


def test_unchanged_store_serves_both_counts_from_the_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db = _ready_repo(tmp_path)
    _event(db, "accept_review")
    provider = dashboard.DashboardProvider(repo_root=repo)
    manager, work_card = _count_manager(monkeypatch), _count_work_card(monkeypatch)

    first_manager = provider.get_manager_decision_counts()
    first_work_card = provider.get_work_card_decision_counts()
    assert first_manager["accepted"] == 1
    assert first_work_card["measured"] is True
    assert (manager.calls, work_card.calls) == (1, 1)

    assert provider.get_manager_decision_counts() == first_manager
    assert provider.get_work_card_decision_counts() == first_work_card
    assert (manager.calls, work_card.calls) == (1, 1)

    pristine = copy.deepcopy(first_manager), copy.deepcopy(first_work_card)
    first_manager["accepted"] = 999
    first_manager["accepted_latency"]["count"] = 999
    first_work_card["work_cards"]["accepted"] = 999
    assert provider.get_manager_decision_counts() == pristine[0]
    assert provider.get_work_card_decision_counts() == pristine[1]
    assert (manager.calls, work_card.calls) == (1, 1)


@pytest.mark.parametrize(
    ("event", "payload", "accepted", "rejected"),
    [
        ("accept_review", "{}", 2, 0),
        ("reject_review", "{}", 1, 1),
        ("archived", '{"reason": "reject_review:x"}', 1, 1),
        ("superseded", '{"reason": "reject_review:x"}', 1, 1),
    ],
)
def test_a_new_decision_event_changes_both_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
    payload: str,
    accepted: int,
    rejected: int,
) -> None:
    repo, db = _ready_repo(tmp_path)
    _event(db, "accept_review")
    provider = dashboard.DashboardProvider(repo_root=repo)
    before_manager = provider.get_manager_decision_counts()
    before_work_card = provider.get_work_card_decision_counts()
    manager, work_card = _count_manager(monkeypatch), _count_work_card(monkeypatch)

    _event(db, event, task_id="T05", payload=payload)

    after_manager = provider.get_manager_decision_counts()
    after_work_card = provider.get_work_card_decision_counts()
    assert (manager.calls, work_card.calls) == (1, 1)
    assert (after_manager["accepted"], after_manager["rejected"]) == (accepted, rejected)
    assert after_manager != before_manager
    assert after_work_card != before_work_card


def test_unrelated_event_and_tasks_row_changes_recompute_only_what_they_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, db = _ready_repo(tmp_path)
    _event(db, "accept_review")
    provider = dashboard.DashboardProvider(repo_root=repo)
    provider.get_manager_decision_counts()
    provider.get_work_card_decision_counts()
    manager, work_card = _count_manager(monkeypatch), _count_work_card(monkeypatch)

    _event(db, "usage_record")
    provider.get_manager_decision_counts()
    provider.get_work_card_decision_counts()
    assert (manager.calls, work_card.calls) == (0, 0)

    _write(db, "UPDATE tasks SET updated_at = ? WHERE task_id = 'T00'", ("2026-04-01T00:00:00+00:00",))
    provider.get_manager_decision_counts()
    provider.get_work_card_decision_counts()
    assert (manager.calls, work_card.calls) == (0, 1)


def test_two_repositories_never_see_each_others_counts(tmp_path: Path) -> None:
    repo_a, db_a = _ready_repo(tmp_path, "a")
    repo_b, db_b = _ready_repo(tmp_path, "b")
    _event(db_a, "accept_review", task_id="T00")
    _event(db_b, "reject_review", task_id="T00")
    _event(db_b, "reject_review", task_id="T05")
    provider_a = dashboard.DashboardProvider(repo_root=repo_a)
    provider_b = dashboard.DashboardProvider(repo_root=repo_b)
    for _round in range(2):
        assert provider_a.get_manager_decision_counts()["accepted"] == 1
        assert provider_a.get_manager_decision_counts()["rejected"] == 0
        assert provider_b.get_manager_decision_counts()["accepted"] == 0
        assert provider_b.get_manager_decision_counts()["rejected"] == 2
        assert provider_a.get_work_card_decision_counts()["work_card_events"] == {
            "accepted": 1,
            "rejected": 0,
        }
        assert provider_b.get_work_card_decision_counts()["work_card_events"] == {
            "accepted": 0,
            "rejected": 2,
        }


def test_unready_store_answers_unmeasured_and_is_not_remembered(tmp_path: Path) -> None:
    repo = tmp_path / "unready"
    repo.mkdir()
    provider = dashboard.DashboardProvider(repo_root=repo)
    result = provider.get_work_card_decision_counts()
    assert result["measured"] is False
    with contextlib.suppress(Exception):
        provider.get_manager_decision_counts()
    assert dashboard._DECISION_MEMO == {}
    assert provider.get_work_card_decision_counts()["measured"] is False
    assert dashboard._DECISION_MEMO == {}
