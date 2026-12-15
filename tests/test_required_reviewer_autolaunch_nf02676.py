"""NF-2026-02676: required reviewer lenses launch and retry without the manager.

Measured 2026-12-15: four review_ready cards sat with reviewer_request_ids=[]
and six hand-launched reviewers that died on ENOTFOUND at 13:01 UTC
(retry_not_before 13:02) were still pending at 13:21 UTC, until a manager
relaunched all six by hand.

(1) Launch. Lens settlement (NF-2026-02107) ran only at the end of a drain, on
what was left of that drain's action bound; the periodic scan sizes the drain
to the reservable backlog, so a backlog spent the whole bound and a pass with
no backlog never drained -- and never settled -- at all.

(2) Retry. A reviewer started by aiworkhub_quality_reviewer_launch and returned
to pending by transient_retry had no owner: the transient scan skipped every
reviewer card, and the orchestrator retries only its own route attempts.

Fakes only: no provider CLI is started.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_review_orchestrator as base  # noqa: E402
from aiworkhub import dependency_autolaunch as autolaunch  # noqa: E402
from aiworkhub import process_event_ledger  # noqa: E402
from aiworkhub import review_lifecycle  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402
from aiworkhub import task_reconciler  # noqa: E402
from aiworkhub import task_store  # noqa: E402

NOW = base.NOW
OWNED = "quality_review_owned_by_review_orchestrator"
RUNNER = "runner_qr"
REVIEWER = "QUALITY_REVIEW_MANUAL_SECURITY"
FAILED_REQUEST = "failed-reviewer-request"
SEAL = {
    "target_request_id": "target-request",
    "target_task_id": "TARGET",
    "lens": "security",
    "target_claim_epoch": "3",
}


# --- (1) a required lens with no reviewer is launched by the periodic pass ---


def _first_route(*_args) -> dict[str, str]:
    return dict(base.FIRST_ROUTE)


class _FirstLensFailsClosedManager(base._FailoverManager):
    """The correctness launch acknowledges no request, so that lens fails closed."""

    def launch_quality_reviewer(self, **kwargs):
        if kwargs["lens"] == "correctness":
            self.launches.append(kwargs)
            return {"ok": True, "request_id": "", "task_id": kwargs["reviewer_task_id"]}
        return super().launch_quality_reviewer(**kwargs)


class _RoutedOrchestrator(review_orchestrator.ReviewOrchestrator):
    """The canonical orchestrator, pinned to the one fake route."""

    def __init__(self, manager, *, db_path, **_kwargs) -> None:
        super().__init__(manager, db_path=db_path, route_selector=_first_route)


def _stranded_chain(tmp_path: Path, monkeypatch):
    """A review_ready target whose security and code_quality lenses have no reviewer
    and no outbox action left that would ever launch one."""
    manager = _FirstLensFailsClosedManager(tmp_path)
    driver = _RoutedOrchestrator(manager, db_path=tmp_path / "nf02676.sqlite")
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
    )
    assert driver.drain(max_actions=1, now=NOW).failed == 1
    # The failed first lens retires the rows behind it, as a sequentially
    # gated build wrote them: nothing in the outbox will launch those lenses.
    with monkeypatch.context() as legacy:
        legacy.setattr(review_lifecycle, "_action_gates_on", lambda _phase, _prior: True)
        review_lifecycle.reconcile_dead_chains(driver.db_path, now=NOW)
    assert manager.provider_launches == []
    return manager, driver, chain


def _launched_lenses(manager) -> list[str]:
    return sorted(call["lens"] for call in manager.provider_launches)


def _install_periodic_pass(monkeypatch, driver) -> None:
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "canonical_review_db",
        lambda _manager: driver.db_path,
    )
    # The chain already exists, so recovery ensures nothing new this pass.
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "recover_review_ready_targets",
        lambda _manager, *, db_path: {
            "state": "ok",
            "review_recovery_scanned": 1,
            "review_recovery_ensured": 0,
            "review_recovery_skipped": 1,
            "review_recovery_failed": 0,
            "review_recovery_reasons": {"already_present": 1},
            "review_recovery_failures": [],
        },
    )
    monkeypatch.setattr(
        task_reconciler.review_orchestrator, "ReviewOrchestrator", _RoutedOrchestrator,
    )


def test_periodic_pass_launches_an_absent_required_lens_with_no_backlog(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _stranded_chain(tmp_path, monkeypatch)
    _install_periodic_pass(monkeypatch, driver)

    result = task_reconciler._scan_review_ready_recovery_unlocked(manager)

    # No backlog, so no drain ran -- and the lenses are launched anyway.
    assert result["review_recovery_drain"]["reason"] == "no_work"
    assert _launched_lenses(manager) == ["code_quality", "security"]
    settlement = result["review_recovery_settlement"]
    assert settlement["state"] == "ok"
    assert settlement["completed"] == 2
    for lens in ("security", "code_quality"):
        assert driver._route_attempts(chain.chain_id, lens)[-1]["state"] == "launched"

    # A later pass finds a reviewer on each lens and launches nothing more.
    task_reconciler._scan_review_ready_recovery_unlocked(manager)
    assert len(manager.provider_launches) == 2


def test_settlement_keeps_its_own_relaunch_bound(tmp_path: Path, monkeypatch) -> None:
    manager, driver, _chain = _stranded_chain(tmp_path, monkeypatch)
    later = NOW + 10 * review_lifecycle_window()

    first = driver.settle_required_lenses(max_relaunches=1, now=later)
    assert first == {"attempted": 1, "completed": 1, "failed": 0}
    assert len(manager.provider_launches) == 1

    driver.settle_required_lenses(max_relaunches=1, now=later)
    assert _launched_lenses(manager) == ["code_quality", "security"]

    assert driver.settle_required_lenses(max_relaunches=4, now=later)["attempted"] == 0
    assert len(manager.provider_launches) == 2, "relaunched once, not once per pass"


def test_settlement_with_no_relaunch_budget_launches_nothing(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, _chain = _stranded_chain(tmp_path, monkeypatch)
    later = NOW + 10 * review_lifecycle_window()

    assert driver.settle_required_lenses(max_relaunches=0, now=later)["attempted"] == 0
    assert manager.provider_launches == []


def review_lifecycle_window():
    from datetime import timedelta

    return timedelta(seconds=review_orchestrator._LENS_SETTLE_WINDOW_SECONDS)


# --- (2) a hand-launched reviewer that died transiently is relaunched --------


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _db(root: Path) -> Path:
    return task_store.storage_readiness(root).canonical_db


def _retry_reviewer(root: Path, task_id: str = REVIEWER, *, due: bool = True) -> None:
    """A reviewer card a transient provider error returned to pending."""
    now = "2026-12-15T13:00:00+00:00"
    card = {
        "task_id": task_id, "runner": RUNNER, "topic": "quality_review",
        "status": "processing", "worker_status": "claimed",
        "origin_thread_id": "thread_reviewer", "coordinator_provider": "codex",
    }
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, "
            "claimed_by, card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, RUNNER, "quality_review", "processing", "claimed", RUNNER,
             json.dumps(card), now, now),
        )
        conn.commit()
    finally:
        conn.close()
    ok, state = task_store.mark_transient_retry(
        root, task_id, runner=RUNNER, reason="connection_failed:ENOTFOUND",
    )
    assert (ok, state) == (True, "pending")
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        card = json.loads(row[0])
        # The failed attempt's own request, as the finalizer records it.
        card["transient_retry"]["request_id"] = FAILED_REQUEST
        card["retry_not_before"] = (
            "2000-01-01T00:00:00+00:00" if due else "2999-01-01T00:00:00+00:00"
        )
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?", (json.dumps(card), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _own_as_orchestrator(root: Path, task_id: str) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(review_orchestrator.ROUTE_ATTEMPT_TABLE)
        conn.execute(
            "INSERT INTO review_orchestrator_route_attempts (chain_id, lens, "
            "attempt_index, reviewer_task_id, runner, adapter_id, model, state) "
            "VALUES (1, 'security', 1, ?, ?, 'claude_cli', '', 'launched')",
            (task_id, RUNNER),
        )
        conn.commit()
    finally:
        conn.close()


def _recorder(calls: list):
    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict:
        calls.append((task_id, runner, topic))
        return {"ok": True}

    return launch


def test_due_manual_reviewer_is_relaunched_through_the_bound_reviewer_path(
    tmp_path: Path,
) -> None:
    root = _init_repo(tmp_path)
    _retry_reviewer(root)
    plain: list = []
    reviewer: list = []

    outcome = autolaunch.reconcile_transient_due(
        root, launch=_recorder(plain), reviewer_launch=_recorder(reviewer),
    )

    assert plain == [], "a reviewer card never goes through the worker launch"
    assert reviewer == [(REVIEWER, RUNNER, "quality_review")]
    assert [row["task_id"] for row in outcome["launched"]] == [REVIEWER]


def test_reviewer_not_yet_due_waits(tmp_path: Path) -> None:
    root = _init_repo(tmp_path)
    _retry_reviewer(root, due=False)
    reviewer: list = []

    outcome = autolaunch.reconcile_transient_due(
        root, launch=_recorder([]), reviewer_launch=_recorder(reviewer),
    )

    assert reviewer == []
    assert [row["reason"] for row in outcome["delayed"]] == ["transient_retry_not_due"]


def test_orchestrator_owned_reviewer_is_left_to_the_orchestrator(tmp_path: Path) -> None:
    root = _init_repo(tmp_path)
    _retry_reviewer(root)
    _own_as_orchestrator(root, REVIEWER)
    reviewer: list = []

    outcome = autolaunch.reconcile_transient_due(
        root, launch=_recorder([]), reviewer_launch=_recorder(reviewer),
    )

    assert reviewer == [], "never a second live reviewer beside the orchestrator's retry"
    assert [row["reason"] for row in outcome["skipped"]] == [OWNED]


class _ReviewerManager:
    """ProcessManager-shaped: the dead attempt's record and the bound launcher."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.process_log_path = repo / "process-events.jsonl"
        self.launches: list[dict] = []
        self.reviewer_launches: list[dict] = []

    def status(self, request_id: str) -> dict:
        return {
            "ok": True, "request_id": request_id, "task_id": REVIEWER,
            "state": "worker_failed", "runner": RUNNER, "adapter_id": "claude_cli",
            "model": "", "latest_event": {},
        }

    def launch(self, **kwargs) -> dict:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "worker-request"}

    def launch_quality_reviewer(self, **kwargs) -> dict:
        self.reviewer_launches.append(kwargs)
        return {"ok": True, "request_id": "relaunched-reviewer", "task_id": REVIEWER}


def _seal(monkeypatch, seals: dict) -> None:
    monkeypatch.setattr(
        process_event_ledger, "sealed_request_field", lambda _path, _field: dict(seals),
    )
    monkeypatch.setattr(autolaunch, "network_reachable", lambda: True)


def test_scan_relaunches_on_the_same_lens_target_runner_and_adapter(
    tmp_path: Path, monkeypatch,
) -> None:
    root = _init_repo(tmp_path)
    _retry_reviewer(root)
    _seal(monkeypatch, {FAILED_REQUEST: dict(SEAL)})
    mgr = _ReviewerManager(root)

    outcome = task_reconciler._scan_transient_retry_relaunch(mgr)

    assert mgr.launches == []
    assert len(mgr.reviewer_launches) == 1
    call = mgr.reviewer_launches[0]
    assert {key: call[key] for key in (
        "target_request_id", "target_task_id", "reviewer_task_id", "runner",
        "adapter_id", "lens", "target_claim_epoch",
    )} == {
        "target_request_id": "target-request", "target_task_id": "TARGET",
        "reviewer_task_id": REVIEWER, "runner": RUNNER, "adapter_id": "claude_cli",
        "lens": "security", "target_claim_epoch": "3",
    }
    assert call["refuse_live_lens"] is True, "one live reviewer per target and lens"
    assert [row["task_id"] for row in outcome["launched"]] == [REVIEWER]


def test_scan_refuses_a_reviewer_whose_binding_is_unreadable(
    tmp_path: Path, monkeypatch,
) -> None:
    root = _init_repo(tmp_path)
    _retry_reviewer(root)
    _seal(monkeypatch, {})
    mgr = _ReviewerManager(root)

    outcome = task_reconciler._scan_transient_retry_relaunch(mgr)

    assert mgr.reviewer_launches == [] and mgr.launches == []
    [delayed] = [row for row in outcome["delayed"] if row["task_id"] == REVIEWER]
    assert delayed["reason"] == "launch_not_claimed"
    assert delayed["stderr"].startswith("quality_review_binding_unreadable:")
