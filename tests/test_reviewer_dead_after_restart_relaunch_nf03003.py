"""NF-2026-03003: a required reviewer that died with the MCP server is relaunched once.

An MCP server restart kills a running required reviewer with it. Its route
attempt still read ``launched`` and its status still read running, so lens
settlement (NF-2026-02107/02676) saw a reviewer, relaunched nothing, and the
target's accept refused with ``required_reviewer_missing`` indefinitely.

A reviewer whose death is PROVEN by process identity, with no sealed report,
now counts as absent: settlement retires its attempt and spends the lens's one
relaunch on the same chain binding. A second proven loss records the lens
blocker the manager sees. A live reviewer, and one whose identity cannot be
decided, is never touched.

Fakes only: no provider CLI is started and no real process is probed.
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_review_orchestrator as base  # noqa: E402
from aiworkhub import process_identity  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import review_orchestrator  # noqa: E402
from aiworkhub import task_reconciler  # noqa: E402

NOW = base.NOW
LENSES = ("correctness", "security")
DEAD_PID = 987_654
ALIVE_PID = 123_456
UNKNOWN_PID = "not-a-pid"
LATER = NOW + timedelta(seconds=10 * review_orchestrator._LENS_SETTLE_WINDOW_SECONDS)
BINDING_KEYS = ("target_task_id", "target_request_id", "target_claim_epoch", "lens")


class _LedgerManager(base._FailoverManager):
    """The failover fake plus the request ledger restart recovery's proof reads."""

    # The real merge, so the proof sees exactly the identity a live manager has.
    _event_identity = staticmethod(process_launcher.ProcessManager._event_identity)

    def __init__(self, repo: Path) -> None:
        super().__init__(repo)
        self.ledger: dict[str, list[dict]] = {}

    def _request_events(self, request_id: str) -> list[dict]:
        return [dict(event) for event in self.ledger.get(request_id, [])]


def _pin_liveness(monkeypatch) -> None:
    """Only ``ALIVE_PID`` is a live process; nothing real is probed."""
    monkeypatch.setattr(process_identity, "_pid_alive", lambda pid: pid == ALIVE_PID)


def _chain(tmp_path: Path, monkeypatch):
    _pin_liveness(monkeypatch)
    manager = _LedgerManager(tmp_path)
    driver = review_orchestrator.ReviewOrchestrator(
        manager,
        db_path=tmp_path / "nf03003.sqlite",
        route_selector=base._unlimited_route_selector(),
    )
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
        **base._lens_plan(LENSES),
    )
    for _ in range(8):
        driver.drain(max_actions=1, now=NOW)
    for lens in LENSES:
        assert _last(driver, chain, lens)["state"] == "launched", lens
    assert len(manager.provider_launches) == 2
    return manager, driver, chain


def _last(driver, chain, lens: str) -> dict:
    return driver._route_attempts(chain.chain_id, lens)[-1]


def _running(manager, attempt: dict, pid) -> str:
    """The attempt's reviewer still reads running, with ``pid`` on its ledger row."""
    request_id = str(attempt["reviewer_request_id"])
    identity = {
        "request_id": request_id,
        "task_id": str(attempt["reviewer_task_id"]),
        **{key: str(attempt[key]) for key in base.ROUTE},
    }
    manager.status_results[request_id] = {"ok": True, "state": "running", **identity}
    manager.ledger[request_id] = [
        {**identity, "topic": "quality_review", "state": "running", "pid": pid},
    ]
    return request_id


def _launches_for(manager, lens: str) -> list[dict]:
    return [call for call in manager.provider_launches if call["lens"] == lens]


def _binding(call: dict) -> dict:
    return {key: call.get(key) for key in BINDING_KEYS}


def _settle(driver) -> dict:
    return driver.settle_required_lenses(max_relaunches=4, now=LATER)


def test_dead_reviewer_is_relaunched_once_with_the_same_binding_and_a_live_one_is_not(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    dead = _last(driver, chain, "correctness")
    live = _last(driver, chain, "security")
    _running(manager, dead, DEAD_PID)
    _running(manager, live, ALIVE_PID)

    settled = _settle(driver)

    assert settled == {"attempted": 1, "completed": 1, "failed": 0}
    correctness = _launches_for(manager, "correctness")
    assert len(correctness) == 2, "one relaunch for the dead reviewer"
    assert _binding(correctness[0]) == {
        "target_task_id": "TARGET", "target_request_id": "target-request",
        "target_claim_epoch": "1", "lens": "correctness",
    }
    assert _binding(correctness[1]) == _binding(correctness[0])
    assert correctness[1]["reviewer_task_id"] != str(dead["reviewer_task_id"])
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert attempts[0]["state"] == "retired"
    assert attempts[0]["failure_reason"].startswith(review_orchestrator._REVIEWER_PROCESS_LOST)
    assert review_orchestrator.route_attempt_hold(attempts[0]["failure_reason"]) == ""
    assert attempts[1]["state"] == "launched"
    # The live reviewer is not touched: same attempt, same request, no launch.
    assert driver._route_attempts(chain.chain_id, "security") == [live]
    assert len(_launches_for(manager, "security")) == 1
    assert driver._lens_blocker_reasons(chain.chain_id).get("correctness") is None

    # A later pass finds the relaunched reviewer and buys nothing more.
    assert _settle(driver)["attempted"] == 0
    assert len(manager.provider_launches) == 3


def test_relaunched_reviewer_report_settles_the_lens(tmp_path: Path, monkeypatch) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    dead_request = _running(manager, _last(driver, chain, "correctness"), DEAD_PID)
    _running(manager, _last(driver, chain, "security"), ALIVE_PID)
    assert _settle(driver)["completed"] == 1
    relaunched = _last(driver, chain, "correctness")
    request_id = str(relaunched["reviewer_request_id"])
    task_id = str(relaunched["reviewer_task_id"])
    manager.status_results[request_id] = base._review_status(
        "correctness",
        reviewer_request=request_id,
        reviewer_task=task_id,
        route={key: str(relaunched[key]) for key in base.ROUTE},
    )

    for _ in range(8):
        driver.drain(max_actions=1, now=NOW)

    # The relaunched reviewer's sealed report is the lens's accepted report --
    # the receipt the accept fold binds -- so the lens is no longer missing.
    assert (request_id, task_id) in manager.accepts
    [accepted] = [
        receipt for receipt in driver._receipts(chain.chain_id)
        if receipt.get("action_type") == "accept" and receipt.get("lens") == "correctness"
    ]
    encoded = json.dumps(accepted, sort_keys=True, default=str)
    assert request_id in encoded and dead_request not in encoded
    states = driver._outbox_lens_states(chain.chain_id)
    assert states[("accept", "correctness")][0] == "completed"
    assert _settle(driver)["attempted"] == 0
    assert driver._lens_blocker_reasons(chain.chain_id).get("correctness") is None
    assert len(_launches_for(manager, "correctness")) == 2


def test_second_loss_records_the_lens_blocker_instead_of_relaunching(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    _running(manager, _last(driver, chain, "correctness"), DEAD_PID)
    _running(manager, _last(driver, chain, "security"), ALIVE_PID)
    assert _settle(driver)["completed"] == 1
    relaunched = _last(driver, chain, "correctness")
    _running(manager, relaunched, DEAD_PID)

    settled = _settle(driver)

    assert settled["attempted"] == 0
    assert len(_launches_for(manager, "correctness")) == 2, "never a second relaunch"
    reason = review_orchestrator._REVIEWER_PROCESS_LOST_AGAIN
    assert driver._lens_blocker_reasons(chain.chain_id)["correctness"] == reason
    blocked = [
        event for event in manager.events
        if reason in json.dumps(event, sort_keys=True, default=str)
    ]
    assert blocked, "the manager is told which lens is blocked and why"
    assert _last(driver, chain, "correctness") == relaunched

    # Said once: a later pass neither relaunches nor repeats the event.
    _settle(driver)
    assert len(_launches_for(manager, "correctness")) == 2
    assert len([
        event for event in manager.events
        if reason in json.dumps(event, sort_keys=True, default=str)
    ]) == len(blocked)


def test_unknown_or_unrecorded_identity_leaves_the_reviewer_alone(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    unknown = _last(driver, chain, "correctness")
    unrecorded = _last(driver, chain, "security")
    _running(manager, unknown, UNKNOWN_PID)
    _running(manager, unrecorded, None)

    assert _settle(driver)["attempted"] == 0
    assert len(manager.provider_launches) == 2
    assert driver._route_attempts(chain.chain_id, "correctness") == [unknown]
    assert driver._route_attempts(chain.chain_id, "security") == [unrecorded]
    assert driver._lens_blocker_reasons(chain.chain_id) == {}


def test_a_ledger_row_naming_another_reviewer_proves_nothing(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    attempt = _last(driver, chain, "correctness")
    request_id = _running(manager, attempt, DEAD_PID)
    manager.ledger[request_id][0]["task_id"] = "SOMEONE_ELSES_REVIEWER"
    _running(manager, _last(driver, chain, "security"), ALIVE_PID)

    assert _settle(driver)["attempted"] == 0
    assert driver._route_attempts(chain.chain_id, "correctness") == [attempt]


def test_a_manager_without_a_ledger_reader_never_proves_death(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    attempt = _last(driver, chain, "correctness")
    _running(manager, attempt, DEAD_PID)
    monkeypatch.setattr(
        manager, "_request_events",
        lambda _request_id: (_ for _ in ()).throw(OSError("ledger unreadable")),
    )

    assert driver._launched_reviewer_proven_lost(attempt) is False
    assert _settle(driver)["attempted"] == 0
    assert len(manager.provider_launches) == 2


def _failed(manager, attempt: dict, error: str) -> None:
    """The attempt's reviewer is terminal ``worker_failed`` with ``error``."""
    request_id = str(attempt["reviewer_request_id"])
    identity = {
        "request_id": request_id,
        "task_id": str(attempt["reviewer_task_id"]),
        **{key: str(attempt[key]) for key in base.ROUTE},
    }
    manager.status_results[request_id] = {
        "ok": True, "state": "worker_failed", "error": error, **identity,
    }
    manager.ledger[request_id] = [{
        **identity, "topic": "quality_review", "state": "worker_failed",
        "failure_kind": "worker_failed", "error": error,
    }]


def test_reviewer_settled_supervisor_incomplete_is_relaunched_once(
    tmp_path: Path, monkeypatch,
) -> None:
    """The reconciler already settled the vanished reviewer: that is the proof."""
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    dead = _last(driver, chain, "correctness")
    _failed(manager, dead, task_reconciler._SUPERVISOR_INCOMPLETE_MARKER + ":process_gone")
    _running(manager, _last(driver, chain, "security"), ALIVE_PID)

    assert _settle(driver)["completed"] == 1
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert review_orchestrator._reviewer_process_lost(attempts[0]["failure_reason"])
    assert attempts[1]["state"] == "launched"
    assert len(_launches_for(manager, "correctness")) == 2
    assert _settle(driver)["attempted"] == 0
    assert len(_launches_for(manager, "correctness")) == 2


def test_worker_failed_without_the_marker_stays_with_the_existing_path(
    tmp_path: Path, monkeypatch,
) -> None:
    manager, driver, chain = _chain(tmp_path, monkeypatch)
    attempt = _last(driver, chain, "correctness")
    _failed(manager, attempt, "provider_crashed")
    _running(manager, _last(driver, chain, "security"), ALIVE_PID)

    assert driver._launched_reviewer_proven_lost(attempt) is False
    _settle(driver)
    assert len(_launches_for(manager, "correctness")) == 1
    assert not any(
        review_orchestrator._reviewer_process_lost(row["failure_reason"])
        for row in driver._route_attempts(chain.chain_id, "correctness")
    )
