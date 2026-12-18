"""NF-2026-02849: manager-ready publish authenticates one chain, off the lease."""

from __future__ import annotations

import inspect
import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import db_writer  # noqa: E402
from aiworkhub import review_lifecycle  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402
from aiworkhub import task_store  # noqa: E402
from test_task_store import (  # noqa: E402
    _complete_authenticated_chain,
    _seed_review_ready_episode,
)

CONFLICT = (False, "manager_ready_receipt_conflict", False)


def _store(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db_path = task_store._require_ready(repo)
    return repo, db_path


def _chain(db_path: Path, index: int, *, task_id: str, epoch: str) -> dict[str, Any]:
    return _complete_authenticated_chain(
        db_path,
        target_task_id=task_id,
        target_request_id=f"req-{index}",
        claim_epoch=epoch,
        packet_sha256=f"{2 * index + 1:064x}",
        candidate_sha256=f"{2 * index + 2:064x}",
    )


def _count_hydrations(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    hydrated: list[int] = []
    real = review_lifecycle._hydrate_chain

    def counting(conn: sqlite3.Connection, row: sqlite3.Row) -> Any:
        hydrated.append(int(row["chain_id"]))
        return real(conn, row)

    monkeypatch.setattr(review_lifecycle, "_hydrate_chain", counting)
    return hydrated


def _set_stored_receipt(db_path: Path, task_id: str, receipt: dict[str, Any]) -> None:
    conn = sqlite3.connect(db_path)
    try:
        card = json.loads(
            conn.execute(
                "SELECT card_json FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()[0]
        )
        card["manager_ready_receipt"] = receipt
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id)
        )
        conn.commit()
    finally:
        conn.close()


def _publish(repo: Path, index: int, epoch: str) -> tuple[bool, str, bool]:
    return task_store.publish_manager_ready(
        repo, task_id="TASK", request_id=f"req-{index}", claim_epoch=epoch
    )


def test_target_lookup_hydrates_exactly_one_chain(tmp_path, monkeypatch) -> None:
    _repo, db_path = _store(tmp_path)
    receipts = [_chain(db_path, i, task_id=f"TASK-{i}", epoch="1") for i in range(5)]
    assert review_lifecycle.completed_manager_ready_receipts(db_path) == tuple(receipts)
    hydrated = _count_hydrations(monkeypatch)

    found = review_lifecycle.manager_ready_receipt_for_target(
        db_path, target_task_id="TASK-3", target_request_id="req-3", claim_epoch=1
    )

    assert found == receipts[3]
    assert hydrated == [receipts[3]["manager_ready"]["chain_id"]]


def test_target_lookup_without_a_completed_action_is_absent(tmp_path, monkeypatch) -> None:
    _repo, db_path = _store(tmp_path)
    review_lifecycle.create_or_replay_chain(
        db_path,
        target_task_id="TASK",
        target_request_id="req-open",
        claim_epoch="1",
        packet_sha256="a" * 64,
        candidate_sha256="b" * 64,
    )
    hydrated = _count_hydrations(monkeypatch)

    for request_id in ("req-open", "req-unknown"):
        assert (
            review_lifecycle.manager_ready_receipt_for_target(
                db_path,
                target_task_id="TASK",
                target_request_id=request_id,
                claim_epoch="1",
            )
            is None
        )
    assert hydrated == []


def test_target_lookup_still_refuses_a_tampered_chain(tmp_path) -> None:
    _repo, db_path = _store(tmp_path)
    receipt = _chain(db_path, 0, task_id="TASK", epoch="1")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "UPDATE review_chains SET candidate_sha256=? WHERE chain_id=?",
            ("f" * 64, receipt["manager_ready"]["chain_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(review_lifecycle.ReviewLifecycleError, match="chain_identity_conflict"):
        review_lifecycle.manager_ready_receipt_for_target(
            db_path, target_task_id="TASK", target_request_id="req-0", claim_epoch="1"
        )


@pytest.mark.parametrize("prior_stored", [False, True])
def test_publish_never_calls_review_lifecycle_under_the_write_lease(
    tmp_path, monkeypatch, prior_stored
) -> None:
    repo, db_path = _store(tmp_path)
    stale = _chain(db_path, 0, task_id="TASK", epoch="1")
    current = _chain(db_path, 1, task_id="TASK", epoch="2")
    _seed_review_ready_episode(
        repo,
        "TASK",
        request_id="req-1",
        claim_epoch="2",
        manager_ready_receipt=stale if prior_stored else None,
    )

    held = {"depth": 0, "acquired": 0}
    calls: list[tuple[str, int]] = []
    real_lease = db_writer.write_lease

    @contextmanager
    def flagged_lease(*args: Any, **kwargs: Any):
        with real_lease(*args, **kwargs) as receipt:
            held["depth"] += 1
            held["acquired"] += 1
            try:
                yield receipt
            finally:
                held["depth"] -= 1

    def recording(name: str, real: Any) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, held["depth"]))
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(db_writer, "write_lease", flagged_lease)
    for name, value in list(vars(review_lifecycle).items()):
        if inspect.isfunction(value) and value.__module__ == review_lifecycle.__name__:
            monkeypatch.setattr(review_lifecycle, name, recording(name, value))

    ok, status, _enqueued = _publish(repo, 1, "2")

    assert (ok, status) == (True, "review")
    assert held["acquired"] > 0
    assert [call for call in calls if call[1]] == []
    lookups = [name for name, _ in calls if name == "manager_ready_receipt_for_target"]
    assert len(lookups) == (2 if prior_stored else 1)
    monkeypatch.undo()
    assert task_store.manager_ready_marker(task_store.get_task(repo, "TASK") or {}) == current


@pytest.mark.parametrize("stored_before", [False, True])
def test_receipt_changed_after_authentication_is_a_conflict(
    tmp_path, monkeypatch, stored_before
) -> None:
    """Even a receipt that would authenticate is refused once it was swapped in."""
    repo, db_path = _store(tmp_path)
    first = _chain(db_path, 0, task_id="TASK", epoch="1")
    swapped = _chain(db_path, 1, task_id="TASK", epoch="2")
    _chain(db_path, 2, task_id="TASK", epoch="3")
    _seed_review_ready_episode(
        repo,
        "TASK",
        request_id="req-2",
        claim_epoch="3",
        manager_ready_receipt=first if stored_before else None,
    )
    real_write_connection = task_store._write_connection

    @contextmanager
    def racing_write_connection(path: Path, **kwargs: Any):
        _set_stored_receipt(db_path, "TASK", swapped)
        with real_write_connection(path, **kwargs) as conn:
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(task_store, "_write_connection", racing_write_connection)
        assert _publish(repo, 2, "3") == CONFLICT

    stored = task_store.get_task(repo, "TASK") or {}
    assert stored["manager_ready_receipt"] == swapped
    # The refusal is retryable: the next pass authenticates the new stored bytes.
    assert _publish(repo, 2, "3")[0] is True


def test_drain_projection_never_hydrates_projected_chains(tmp_path, monkeypatch) -> None:
    repo, db_path = _store(tmp_path)
    receipts = [_chain(db_path, i, task_id=f"TASK-{i}", epoch="1") for i in range(5)]
    for index in range(5):
        _seed_review_ready_episode(
            repo, f"TASK-{index}", request_id=f"req-{index}", claim_epoch="1"
        )
    chain_ids = [receipt["manager_ready"]["chain_id"] for receipt in receipts]
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            f"CREATE TABLE {review_lifecycle.MANAGER_READY_PROJECTION_TABLE} "
            "(chain_id INTEGER PRIMARY KEY, projected_at TEXT NOT NULL)"
        )
        conn.executemany(
            f"INSERT INTO {review_lifecycle.MANAGER_READY_PROJECTION_TABLE} VALUES (?, 'x')",
            [(chain_id,) for chain_id in chain_ids[:3]],
        )
        conn.commit()
    finally:
        conn.close()
    orchestrator = review_orchestrator.ReviewOrchestrator(
        SimpleNamespace(repo=repo), db_path=db_path
    )
    hydrated = _count_hydrations(monkeypatch)

    assert orchestrator._publish_completed_manager_ready() == 2
    assert set(hydrated) == set(chain_ids[3:])
    for index in (3, 4):
        card = task_store.get_task(repo, f"TASK-{index}") or {}
        assert card["manager_ready_receipt"] == receipts[index]

    hydrated.clear()
    assert orchestrator._publish_completed_manager_ready() == 0
    assert hydrated == []
