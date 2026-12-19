"""NF-2026-02875: a reviewer launch folds its runner like ``core.create_task``.

``workforce_rank`` lists the worker_id spelling (``glm-5.3``) while
``core.create_task`` stores the card under the folded registered spelling
(``glm_5.3``).  The launcher used to compare the raw argument against the stored
card and refused its own card as ``quality_review_card_identity_mismatch:runner``,
leaving a pending reviewer card.  The runner is now folded once, at the top of
``ensure_quality_reviewer_card_bound``, with ``core.resolve_create_time_runner``.

Only the task store, the claim and the provider-identity lookups are faked; the
real ``ensure_quality_reviewer_card_bound``, ``card_identity_mismatch``,
``_committed_claim_card`` and runner fold run.  No provider is spawned.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_quality_reviewer as plqr
from aiworkhub import reviewer_launch_refusal, workforce_catalog

REVIEWER_TASK_ID = "QR_NF02875_correctness"
TARGET_TASK_ID = "TARGET_NF02875"
REQUEST_ID = "a" * 32
WORKER_ID_RUNNER = "glm-5.3"
STORED_RUNNER = "glm_5.3"
OTHER_RUNNER = "claude_opus-5"


def _reviewer_card(task_id: str, runner: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "runner": runner,
        "topic": "quality_review",
        "read_only": True,
        "allowed_writes": [],
        "status": "pending",
        "worker_status": "unclaimed",
    }


class _TaskStore:
    """The canonical card store as the launcher sees it."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.created: list[tuple[str, str]] = []
        self.claims: list[str] = []

    def create_task(self, *, task_id: str, runner: str, **_kwargs: Any) -> dict[str, Any]:
        # Store the runner exactly the way core.create_task does.
        stored, _route_error = process_launcher.core.resolve_create_time_runner(
            str(runner or "").strip()
        )
        self.created.append((runner, stored))
        if task_id in self.cards:
            return {"ok": False, "reconciled": True, "task_id": task_id}
        self.cards[task_id] = _reviewer_card(task_id, stored)
        return {"ok": True, "task_id": task_id}

    def claim_start_exact(
        self, _repo: Path, task_id: str, runner: str, topic: str, *, request_id: str
    ) -> dict[str, Any]:
        self.claims.append(runner)
        card = self.cards[task_id]
        if card["runner"] != runner or card["topic"] != topic:
            return {"ok": False, "returncode": 2, "stderr": "claim_identity_mismatch"}
        card.update(
            {"launch_request_id": request_id, "claim_epoch": 1, "status": "in_progress"}
        )
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card)}


class _Manager:
    """The ``self`` seam ``ensure_quality_reviewer_card_bound`` reads."""

    def __init__(self, store: _TaskStore, repo: Path) -> None:
        self.store = store
        self.repo = repo
        self.bound: list[tuple[str, int]] = []
        self.terminalized: list[tuple[str, str, str, str]] = []

    def _show_task(self, task_id: str) -> dict[str, Any]:
        card = self.store.cards.get(task_id)
        if card is None:
            return {"returncode": 1, "stdout": "", "stderr": f"task_not_found:{task_id}"}
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    def _bind_reviewer_claim_epoch(self, request_id: str, claim_epoch: int) -> bool:
        self.bound.append((request_id, claim_epoch))
        return True

    def _terminalize_reviewer_attempt(
        self, request_id: str, task_id: str, runner: str, adapter_id: str, *, reason: str
    ) -> None:
        self.terminalized.append((request_id, task_id, runner, reason))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _TaskStore:
    task_store = _TaskStore()
    # The registered route set the fold reads: the catalog row is the
    # underscore spelling; the worker_id form differs only by separator.
    monkeypatch.setattr(
        process_launcher,
        "_CANONICAL_WORKFORCE",
        ((STORED_RUNNER, "glm_api"), (OTHER_RUNNER, "claude_cli")),
    )
    monkeypatch.setattr(workforce_catalog, "catalog_launch_identities", lambda _root: ())
    monkeypatch.setattr(process_launcher.core, "create_task", task_store.create_task)
    monkeypatch.setattr(
        process_launcher.task_engine, "claim_start_exact", task_store.claim_start_exact
    )
    monkeypatch.setattr(
        process_launcher.runtime_adapters, "provider_for_adapter", lambda _a: "provider"
    )
    monkeypatch.setattr(
        process_launcher.quality_review,
        "resolve_independence_rung",
        lambda **_kwargs: "cross_provider",
    )
    monkeypatch.setattr(
        process_launcher.quality_review,
        "independence_acceptance_line",
        lambda _rung: "Reviewer independence rung recorded",
    )
    return task_store


def _ensure(manager: _Manager, runner: str) -> dict[str, Any]:
    return plqr.ensure_quality_reviewer_card_bound(
        manager,
        request_id=REQUEST_ID,
        target_request_id="target-request-nf02875",
        target_task_id=TARGET_TASK_ID,
        reviewer_task_id=REVIEWER_TASK_ID,
        runner=runner,
        adapter_id="glm_api",
        lens="correctness",
        target_card={"adapter_id": "claude_cli"},
        terminalize_on_failure=True,
    )


def test_fold_is_the_create_task_fold(store: _TaskStore) -> None:
    folded, route_error = process_launcher.core.resolve_create_time_runner(WORKER_ID_RUNNER)
    assert (folded, route_error) == (STORED_RUNNER, None)


def test_worker_id_runner_creates_and_binds_its_own_card(
    store: _TaskStore, tmp_path: Path
) -> None:
    manager = _Manager(store, tmp_path)

    result = _ensure(manager, WORKER_ID_RUNNER)

    assert result.get("ok") is True, result
    assert result["runner"] == STORED_RUNNER
    assert result["launch_request_id"] == REQUEST_ID
    card = store.cards[REVIEWER_TASK_ID]
    assert card["runner"] == STORED_RUNNER
    assert card["launch_request_id"] == REQUEST_ID
    assert card["claim_epoch"] == 1
    assert store.claims == [STORED_RUNNER]
    assert manager.bound == [(REQUEST_ID, 1)]
    assert manager.terminalized == []


def test_worker_id_runner_rebinds_an_existing_folded_card(
    store: _TaskStore, tmp_path: Path
) -> None:
    store.cards[REVIEWER_TASK_ID] = _reviewer_card(REVIEWER_TASK_ID, STORED_RUNNER)
    manager = _Manager(store, tmp_path)

    result = _ensure(manager, WORKER_ID_RUNNER)

    assert result.get("ok") is True, result
    assert store.claims == [STORED_RUNNER]
    assert manager.terminalized == []


def test_genuinely_different_runner_still_refuses_identity_mismatch(
    store: _TaskStore, tmp_path: Path
) -> None:
    store.cards[REVIEWER_TASK_ID] = _reviewer_card(REVIEWER_TASK_ID, OTHER_RUNNER)
    manager = _Manager(store, tmp_path)

    result = _ensure(manager, WORKER_ID_RUNNER)

    assert result.get("ok") is False
    assert result["error"] == "quality_review_card_identity_mismatch:runner"
    assert result["task_id"] == REVIEWER_TASK_ID
    assert store.claims == []
    assert store.cards[REVIEWER_TASK_ID]["runner"] == OTHER_RUNNER
    assert [entry[2:] for entry in manager.terminalized] == [
        (STORED_RUNNER, "quality_review_card_identity_mismatch:runner")
    ]


def test_card_identity_mismatch_keeps_strict_runner_equality() -> None:
    card = _reviewer_card(REVIEWER_TASK_ID, STORED_RUNNER)

    assert (
        reviewer_launch_refusal.card_identity_mismatch(
            card, runner=WORKER_ID_RUNNER, request_id=REQUEST_ID,
            require_launch_request=False,
        )
        == "quality_review_card_identity_mismatch:runner"
    )
    assert (
        reviewer_launch_refusal.card_identity_mismatch(
            card, runner=STORED_RUNNER, request_id=REQUEST_ID,
            require_launch_request=False,
        )
        == ""
    )


def test_route_error_is_a_named_refusal_and_nothing_is_created(
    store: _TaskStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        process_launcher.core,
        "resolve_create_time_runner",
        lambda runner: (runner, {"ok": False, "stderr": "runner_route_refused"}),
    )
    manager = _Manager(store, tmp_path)

    result = _ensure(manager, WORKER_ID_RUNNER)

    assert result.get("ok") is False
    assert result["error"] == (
        f"{plqr.REVIEWER_RUNNER_ROUTE_REFUSED}:runner_route_refused"
    )
    assert result["task_id"] == REVIEWER_TASK_ID
    assert store.created == []
    assert store.claims == []
