"""NF-2026-03356: the auto-accept lane validates side by side and locks the canonical tree only to promote and commit.

The lane used to hold the canonical-tree lock for its whole accept, so clean cards
validated one after another and a manual accept waited behind them. These tests pin
the narrow contract: validation runs outside the section, and from the gate through
the commit exactly one accept, lane or tool, holds the section.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import (
    accept_commit,
    accept_overlap_steer,
    auto_accept_lane,
    core,
    host_job,
    learning_commit_store,
    parallelism,
    process_launcher,
    process_launcher_accept_review as accept_module,
    process_launcher_ext17,
    server,
    task_store,
)

WAIT = 10.0


class _Snapshot:
    def __init__(self, inside: list[str]) -> None:
        # The canonical-tree sections held when the snapshot was taken.
        self.inside = inside


class _Lane:
    """A manager whose validation the test drives; promotion goes through the bound hook."""

    def __init__(self, events: list[tuple[str, str]], validate: Any) -> None:
        self.events = events
        self.validate = validate

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        self.validate(task_id)
        refusal = accept_module.promotion_section_enter()
        if refusal is not None:
            return {**refusal, "request_id": request_id, "task_id": task_id}
        self.events.append(("enter", task_id))
        return {
            "ok": True,
            "request_id": request_id,
            "task_id": task_id,
            "promoted_paths": [f"src/{task_id.lower()}.py"],
        }


class _Refusing:
    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "error": "accept_busy"}


def _run_lane(manager: Any, repo: Path, task_id: str) -> dict[str, Any]:
    return auto_accept_lane.run_accept(
        manager, repo=repo, task_id=task_id, request_id=f"R-{task_id}"
    )


def _section_free() -> bool:
    """Whether another thread can take the canonical-tree section right now."""
    got: list[bool] = []

    def probe() -> None:
        if server._TASK_ACCEPT_LOCK.acquire(timeout=WAIT):
            got.append(True)
            server._TASK_ACCEPT_LOCK.release()

    other = threading.Thread(target=probe)
    other.start()
    other.join()
    return got == [True]


@pytest.fixture
def events(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    log: list[tuple[str, str]] = []

    def snapshot(_root: Any, auto_commit: bool) -> _Snapshot:
        with server._ACCEPT_REGISTRY_LOCK:
            return _Snapshot(sorted(server._CANONICAL_SECTION_SINCE))

    def commit_promoted(
        snap: _Snapshot, receipt: dict[str, Any], _card: Any, *, task_id: str, **_kw: Any
    ) -> dict[str, Any]:
        log.append(("commit", task_id))
        return {
            "state": "committed",
            "sha": "0" * 40,
            "paths": list(receipt["promoted_paths"]),
            "inside": list(snap.inside),
        }

    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "settle_callbacks_after_decision", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        core, "schedule_posix_replay_after_accept", lambda *_a, **_kw: {"scheduled": False}
    )
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(host_job, "host_check_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_job, "gate_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        task_store, "get_task", lambda _root, task_id: {"task_id": task_id, "status": "done"}
    )
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", snapshot)
    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
    monkeypatch.setattr(
        learning_commit_store, "record_disposition", lambda *_a, **_kw: {"ok": True}
    )
    monkeypatch.setattr(accept_overlap_steer, "steer_after_accept", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        process_launcher_ext17, "start_dependents_after_accept", lambda *_a, **_kw: {}
    )
    yield log
    assert server._ACCEPTING_TASK_IDS == {} and server._ACCEPT_SCOPE_SINCE == {}
    assert server._CANONICAL_SECTION_SINCE == {} and server._TASK_ACCEPT_CARD_LOCKS == {}


def test_lane_cards_validate_side_by_side_and_a_tool_accept_promotes_meanwhile(
    events: list[tuple[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each lane card waits inside validation for the other one: under one lock
    # across the whole accept the second card never starts and the wait fails.
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.1)
    validating = {"T-A": threading.Event(), "T-B": threading.Event()}
    partner = {"T-A": "T-B", "T-B": "T-A"}
    release = threading.Event()

    def validate(task_id: str) -> None:
        if task_id in validating:
            validating[task_id].set()
            assert validating[partner[task_id]].wait(WAIT), f"{task_id} validated alone"
            assert release.wait(WAIT)

    manager = _Lane(events, validate)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    pool = ThreadPoolExecutor(max_workers=2)
    lanes: list[Any] = []
    try:
        lanes = [pool.submit(_run_lane, manager, tmp_path, task) for task in ("T-A", "T-B")]
        assert validating["T-A"].wait(WAIT) and validating["T-B"].wait(WAIT)
        # A third card, accepted by the tool, promotes while both lane cards validate.
        tool = server.aiworkhub_agent_accept_review(request_id="R-T-C", task_id="T-C")
    finally:
        release.set()
        replies = [future.result(timeout=WAIT) for future in lanes]
        pool.shutdown()
    assert tool["ok"] is True, tool
    assert tool["commit"]["state"] == "committed", tool["commit"]
    assert [reply["ok"] for reply in replies] == [True, True], replies
    first_lane_enter = min(events.index(("enter", task)) for task in ("T-A", "T-B"))
    assert events.index(("commit", "T-C")) < first_lane_enter, events


def test_a_lane_promotion_and_its_commit_are_one_exclusive_unit(
    events: list[tuple[str, str]], tmp_path: Path
) -> None:
    manager = _Lane(events, lambda _task_id: None)
    tasks = ["T-A", "T-B"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda task: _run_lane(manager, tmp_path, task), tasks))
    assert [reply["ok"] for reply in replies] == [True, True], replies
    for task, reply in zip(tasks, replies):
        # Nothing of another card sits between this card's promotion and its commit.
        at = events.index(("enter", task))
        assert events[at + 1] == ("commit", task), events
        # The commit was judged against the snapshot taken inside the section.
        assert reply["commit"]["inside"] == [task], reply["commit"]
    assert _section_free()


def test_a_gate_started_during_validation_still_stops_the_promotion(
    events: list[tuple[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = {"started": False}

    def gate_refusal(task_id: str, request_id: str = "", **_kw: Any) -> dict[str, Any] | None:
        if not gate["started"]:
            return None
        return {
            "ok": False,
            "error": "host_check_pending",
            "detail": "gate_started_during_validation",
            "task_id": task_id,
            "request_id": request_id,
        }

    monkeypatch.setattr(host_job, "gate_refusal", gate_refusal)

    def validate(_task_id: str) -> None:
        gate["started"] = True

    reply = _run_lane(_Lane(events, validate), tmp_path, "T-G")
    assert reply["ok"] is False and reply["error"] == "host_check_pending", reply
    assert events == [], events
    assert server._CANONICAL_SECTION_SINCE == {}
    assert _section_free()


def test_host_check_refused_at_entry_holds_nothing(
    events: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    refusal = {"ok": False, "error": "host_check_pending", "detail": "gate_running"}
    monkeypatch.setattr(host_job, "host_check_refusal", lambda *_a, **_kw: dict(refusal))
    with pytest.raises(server.HostCheckRefused, match="host_check_pending"):
        with server._TaskAcceptScope("T-H"):
            raise AssertionError("the lane must not validate")
    assert server._ACCEPTING_TASK_IDS == {} and server._ACCEPT_SCOPE_SINCE == {}
    assert server._CANONICAL_SECTION_SINCE == {} and server._TASK_ACCEPT_CARD_LOCKS == {}
    assert _section_free()


@pytest.mark.parametrize("where", ["review", "hook", "commit"])
def test_a_raise_releases_the_section_the_registration_and_the_card_lock(
    events: list[tuple[str, str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    boom = RuntimeError(f"boom-{where}")

    def validate(_task_id: str) -> None:
        if where == "review":
            raise boom

    if where == "hook":

        def gate_refusal(*_a: Any, **_kw: Any) -> None:
            raise boom

        monkeypatch.setattr(host_job, "gate_refusal", gate_refusal)
    if where == "commit":

        def commit_promoted(*_a: Any, **_kw: Any) -> None:
            raise boom

        monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)

    with pytest.raises(RuntimeError, match=f"boom-{where}"):
        _run_lane(_Lane(events, validate), tmp_path, "T-R")
    assert server._ACCEPTING_TASK_IDS == {} and server._ACCEPT_SCOPE_SINCE == {}
    assert server._CANONICAL_SECTION_SINCE == {} and server._TASK_ACCEPT_CARD_LOCKS == {}
    assert _section_free()


@pytest.mark.parametrize(("cores", "width"), [(1, 1), (4, 1), (8, 2), (12, 3), (64, 3)])
def test_pool_width_is_derived_from_the_observed_cores(
    monkeypatch: pytest.MonkeyPatch, cores: int, width: int
) -> None:
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: cores)
    assert auto_accept_lane._pool_width() == width


def test_the_runner_pool_opens_that_width(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = auto_accept_lane.AutoAcceptRunner()
    pool = runner._pool()
    try:
        assert 1 <= pool._max_workers <= 3
        assert pool._max_workers == auto_accept_lane._pool_width()
    finally:
        pool.shutdown(wait=True)


def test_accepted_and_refused_replies_carry_accept_phase_seconds(
    events: list[tuple[str, str]], tmp_path: Path
) -> None:
    def validate(_task_id: str) -> None:
        with accept_module.accept_phase("fake_validation"):
            pass

    accepted = _run_lane(_Lane(events, validate), tmp_path, "T-P")
    assert accepted["ok"] is True, accepted
    phases = accepted[accept_module.ACCEPT_PHASE_SECONDS_KEY]
    assert "fake_validation" in phases and accept_module.ACCEPT_UNATTRIBUTED_KEY in phases

    refused = _run_lane(_Refusing(), tmp_path, "T-Q")
    assert refused["ok"] is False, refused
    assert accept_module.ACCEPT_UNATTRIBUTED_KEY in refused[accept_module.ACCEPT_PHASE_SECONDS_KEY]


def test_run_attempt_outcomes_record_the_accept_phases(
    events: list[tuple[str, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(auto_accept_lane, "eligibility", lambda _packet: (True, []))
    monkeypatch.setattr(auto_accept_lane, "eligibility_facts", lambda _packet: {})
    monkeypatch.setattr(auto_accept_lane, "widened_high", lambda _packet: False)
    attempt = {
        "repo": tmp_path,
        "request_id": "R-O",
        "packet_fn": lambda *_a, **_kw: {},
        "sleep_fn": lambda _seconds: None,
    }
    accepted = auto_accept_lane.run_attempt(
        _Lane(events, lambda _task_id: None), task_id="T-O", **attempt
    )
    assert accepted["state"] == auto_accept_lane.STATE_ACCEPTED, accepted
    assert accept_module.ACCEPT_PHASE_SECONDS_KEY in accepted

    refused = auto_accept_lane.run_attempt(_Refusing(), task_id="T-Q", **attempt)
    assert refused["state"] == auto_accept_lane.STATE_FAILED, refused
    assert accept_module.ACCEPT_PHASE_SECONDS_KEY in refused
