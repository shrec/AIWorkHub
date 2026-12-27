"""NF-2026-03284: the whole-table accepted-receipt read runs once per pass.

Inside one ``band_report_per_pass`` scope ``_later_promoted_hashes`` reads the
task store once per repository, however many tasks ask; each task still gets
exactly the answer it gets outside a scope.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import sdlc_deploy_proof, sqlite_readonly, task_store
from aiworkhub.repository_state import bootstrap_repository

PATH = "src/feature.py"
SINCE = "2026-09-29T00:00:00Z"


def _digest(task_id: str) -> str:
    return hashlib.sha256(task_id.encode()).hexdigest()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="deploy-proof-memo")
    readiness = task_store.storage_readiness(root)
    if not readiness.ready:
        task_store.initialize_repository(root)
        readiness = task_store.storage_readiness(root)
    assert readiness.ready
    return SimpleNamespace(root=root, repo_id=readiness.repo_id)


def _insert(root: Path, task_id: str, accepted_at: str) -> None:
    card = {
        "task_id": task_id,
        "accepted_at": accepted_at,
        "accept_evidence": {"accepted_outcome_receipt": {
            "promoted_paths": [PATH], "changed_path_hashes": {PATH: _digest(task_id)},
        }},
    }
    conn = sqlite3.connect(str(task_store.canonical_db_path(root)))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, objective, "
            "card_json, created_at, updated_at, claimed_by, claimed_at, started_at) "
            "VALUES (?, 'codex_worker', 'deploy', 'finished', 'done', 'objective', "
            "?, ?, ?, ?, ?, ?)",
            (task_id, json.dumps(card), accepted_at, accepted_at, "codex_worker",
             accepted_at, accepted_at),
        )
        conn.commit()
    finally:
        conn.close()


def _later(repo, task_id: str, since: str = SINCE):
    return sdlc_deploy_proof._later_promoted_hashes(repo.root, repo.repo_id, task_id, since)


@pytest.fixture
def opens(monkeypatch):
    """Every store connection the proof opens, counted."""

    calls: list[object] = []
    real = sqlite_readonly.connect_readonly

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite_readonly, "connect_readonly", counting)
    return calls


def test_two_tasks_in_one_pass_read_the_store_once_and_match_the_unscoped_result(repo, opens):
    for index in range(3):
        _insert(repo.root, f"T-{index}", f"2026-09-29T1{index}:00:00Z")
    outside = {name: _later(repo, name) for name in ("T-0", "T-1")}
    assert len(opens) == 2

    del opens[:]
    with sdlc_deploy_proof.band_report_per_pass():
        inside = {name: _later(repo, name) for name in ("T-0", "T-1")}
    assert len(opens) == 1
    assert inside == outside
    assert inside["T-0"] == {PATH: {_digest("T-1"), _digest("T-2")}}


def test_a_task_never_sees_its_own_receipt_even_from_another_tasks_memo(repo):
    _insert(repo.root, "T-A", "2026-09-29T11:00:00Z")
    _insert(repo.root, "T-B", "2026-09-29T12:00:00Z")
    since = "2026-09-29T10:30:00Z"
    with sdlc_deploy_proof.band_report_per_pass():
        # T-B fills the memo; T-A then answers from it.
        assert _later(repo, "T-B", since) == {PATH: {_digest("T-A")}}
        assert _later(repo, "T-A", since) == {PATH: {_digest("T-B")}}


def test_the_receipt_cap_is_applied_after_the_own_row_is_dropped(repo, monkeypatch, opens):
    monkeypatch.setattr(sdlc_deploy_proof, "MAX_LATER_RECEIPTS", 2)
    names = [f"T-{index}" for index in range(1, 5)]
    for index, name in enumerate(names):
        _insert(repo.root, name, f"2026-09-29T{11 + index}:00:00Z")
    outside = {name: _later(repo, name) for name in names}
    # Newest two others only: T-4 sees T-3 and T-2, T-1 sees T-4 and T-3.
    assert outside["T-4"] == {PATH: {_digest("T-3"), _digest("T-2")}}
    assert outside["T-1"] == {PATH: {_digest("T-4"), _digest("T-3")}}

    del opens[:]
    with sdlc_deploy_proof.band_report_per_pass():
        # Ascending and descending, so every task meets a memo another task filled.
        inside = {name: _later(repo, name) for name in names}
        assert {name: _later(repo, name) for name in reversed(names)} == inside
    assert len(opens) == 1
    assert inside == outside


def test_outside_a_scope_and_in_a_new_scope_the_store_is_read_again(repo, opens):
    _insert(repo.root, "T-0", "2026-09-29T10:00:00Z")
    assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}
    assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}
    assert len(opens) == 2

    del opens[:]
    with sdlc_deploy_proof.band_report_per_pass():
        assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}
        _insert(repo.root, "T-1", "2026-09-29T11:00:00Z")
        # Inside the scope the memo answers: the card accepted in between is not seen yet.
        assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}
    assert len(opens) == 1

    with sdlc_deploy_proof.band_report_per_pass():
        assert _later(repo, "T-X") == {PATH: {_digest("T-0"), _digest("T-1")}}
    assert len(opens) == 2
    assert sdlc_deploy_proof._PASS_LATER_ROWS.get() is None


def test_a_failed_read_is_not_memoized(repo, monkeypatch):
    _insert(repo.root, "T-0", "2026-09-29T10:00:00Z")
    real = sqlite_readonly.connect_readonly
    failures = [sqlite3.OperationalError("locked")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(sqlite_readonly, "connect_readonly", flaky)
    with sdlc_deploy_proof.band_report_per_pass():
        assert _later(repo, "T-X") == "task_store_unreadable"
        assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}


def test_the_readiness_and_repository_checks_run_before_every_memoized_answer(repo):
    _insert(repo.root, "T-0", "2026-09-29T10:00:00Z")
    with sdlc_deploy_proof.band_report_per_pass():
        assert _later(repo, "T-X") == {PATH: {_digest("T-0")}}
        assert sdlc_deploy_proof._later_promoted_hashes(
            repo.root, "repo_someone_else", "T-X", SINCE
        ) == "cross_repository_evidence"
