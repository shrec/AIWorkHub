"""NF-2026-02682: a base-green neighbour test outside allowed_writes is auto-amended, not held."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_neighbour_tests as neighbours,
    auto_accept_lane,
    launch_replay_guard,
    process_launcher,
    task_store,
    validation_auto_rework as auto,
)

_TASK = "TASK_AUTO_SCOPE"
_REQ = "req-auto-scope-0001"
_CMD = "python -m pytest -q tests/test_release_cut_nf01147.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_ALLOWED = ["src/aiworkhub/release_cut.py", "tests/test_release_cut_nf01147.py"]
_NEIGHBOUR = "tests/test_release_cut_incremental_nf00976.py"


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current: dict[str, Any] = {"task_id": _TASK, "runner": "claude", "topic": "t",
                               "validation_roles": ["reproduction"], "allowed_writes": list(_ALLOWED)}
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


def _row(command: str, nodeids: list[str], *, returncode: int = 1, **extra: Any) -> dict[str, Any]:
    tail = "".join(f"FAILED {nodeid} - AssertionError\n" for nodeid in nodeids)
    tail += f"{len(nodeids)} failed, 4 passed in 2.10s\n" if nodeids else "exit 1\n"
    return {"declared_command": command, "command": command, "returncode": returncode,
            "stdout_tail": tail, "stderr_tail": "", **extra}


def _neighbour_refusal(
    paths: list[str] | None = None, base_red_refused: str | None = "base_green:checked",
    *, declared_nodeids: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Declared row (green unless ``declared_nodeids``), neighbour row and recorded run red."""
    paths = list(paths or [_NEIGHBOUR])
    nodeids = [f"{path}::test_a" for path in paths]
    detail: dict[str, Any] = {"tests": paths, "failed": nodeids, "failed_count": len(nodeids),
                              "failure_kind": neighbours.FAILURE_KIND_TEST}
    if base_red_refused is not None:
        detail["base_red_refused"] = base_red_refused
    error = "validation_failed:" + neighbours.FINALIZATION_FAILURE_PREFIX + json.dumps(detail)
    declared = _row(_CMD, declared_nodeids or [], returncode=1 if declared_nodeids else 0)
    evidence = {
        "request_id": _REQ,
        "validation": [declared, _row("python -m pytest -q " + " ".join(paths), nodeids, finalization_neighbour=True)],
        "quality_gate": {"full_validation_snapshot": {"neighbour_tests": {
            "passed": False, "selected": paths, "failed": nodeids,
            "error": neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail),
            "failure_kind": neighbours.FAILURE_KIND_TEST}}},
    }
    return evidence, error


def _plan(evidence: dict[str, Any], error: str) -> dict[str, Any]:
    return auto.plan(Path("."), _METADATA, "validation_failed", error, evidence)


def _assert_held(keys: dict[str, Any], condition: str) -> dict[str, Any]:
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["auto_scope_refused"] == condition
    assert condition in auto.AUTO_SCOPE_CONDITIONS
    assert "auto_amend_allowed_writes" not in record
    assert "manager_callback_deferred" not in keys
    return record


# --- _decide: eligible ------------------------------------------------------


def test_eligible_case_auto_returns_with_the_amendment(card: dict) -> None:
    keys = _plan(*_neighbour_refusal())
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["auto_amend_allowed_writes"] == [_NEIGHBOUR]
    assert record["base_comparison"] == [
        {"source": "finalization_neighbour", "verdict": "base_green", "detail": "base_green:checked"}
    ]
    assert "auto_scope_refused" not in record
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}
    reason = record["reason"]
    assert "green on the base commit" in reason and "made them red" in reason
    assert "regression in the production code" in reason
    assert "only if the card objective deliberately changes" in reason
    assert _NEIGHBOUR in reason
    # The header stays first, so the auto-return count still reads off the row.
    assert auto.auto_return_signatures([{"reason": reason}]) == [record["signature"]]


def test_three_neighbours_are_still_eligible(card: dict) -> None:
    paths = [f"tests/test_release_cut_n{i}.py" for i in range(auto.AUTO_SCOPE_MAX_PATHS)]
    record = _plan(*_neighbour_refusal(paths))["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert record["auto_amend_allowed_writes"] == sorted(paths)


# --- _decide: each refusal condition keeps the manager record -----------------


def test_a_non_test_path_is_refused(card: dict) -> None:
    record = _assert_held(_plan(*_neighbour_refusal(["integration/test_release_cut_x.py"])),
                          auto.AUTO_SCOPE_NOT_TESTS_ONLY)
    assert record["proposed_allowed_writes_amendment"] == ["integration/test_release_cut_x.py"]


@pytest.mark.parametrize("verdict", ["base_unavailable:OSError", None])
def test_b_base_not_green_is_refused(card: dict, verdict: str | None) -> None:
    _assert_held(_plan(*_neighbour_refusal(base_red_refused=verdict)), auto.AUTO_SCOPE_NOT_BASE_GREEN)


def test_b_a_declared_validation_source_is_refused(card: dict) -> None:
    evidence, error = _neighbour_refusal(declared_nodeids=["tests/test_other_module.py::test_a"])
    record = _assert_held(_plan(evidence, error), auto.AUTO_SCOPE_NOT_BASE_GREEN)
    assert {"source": "declared_validation", "verdict": "not_compared"} in record["base_comparison"]


@pytest.mark.parametrize("path", [
    *sorted(auto.AUTO_SCOPE_DENY),
    "tests/test_size_Ratchet_nf9.py",
    "tests/test_import_boundary_nf9.py",
    "tests/test_card_invariants_nf9.py",
    "tests/test_lint_baseline_nf9.py",
    # A case variant of a deny-listed guard is the same file on a case-insensitive host.
    "tests/TEST_NO_HOST_PATHS_IN_TRACKED_FILES_NF01061.py",
    "tests/Test_Process_Launcher_Extraction_Seams_nf01729.py",
])
def test_c_guard_tests_are_refused(card: dict, path: str) -> None:
    # Checked on the predicate: a size-ratchet tail is already held earlier as
    # scope_change_needed (NF-2026-02306), before the out-of-scope branch.
    green = [{"source": "finalization_neighbour", "verdict": "base_green", "detail": ""}]
    assert auto.auto_scope_refusal(card, [path], green) == auto.AUTO_SCOPE_GUARD_TEST
    assert auto.auto_scope_refusal(card, [_NEIGHBOUR], green) == ""


def test_c_a_guard_neighbour_keeps_the_manager_record(card: dict) -> None:
    _assert_held(_plan(*_neighbour_refusal(["tests/test_import_boundary_nf9.py"])), auto.AUTO_SCOPE_GUARD_TEST)


def test_d_more_than_the_cap_is_refused(card: dict) -> None:
    paths = [f"tests/test_release_cut_n{i}.py" for i in range(auto.AUTO_SCOPE_MAX_PATHS + 1)]
    _assert_held(_plan(*_neighbour_refusal(paths)), auto.AUTO_SCOPE_TOO_MANY_PATHS)


def test_e_a_card_auto_amended_before_is_refused(card: dict) -> None:
    card["allowed_writes_amendments"] = [
        {"paths": ["tests/test_earlier.py"], "actor": auto.ACTOR, "request_id": "", "at": "x"}
    ]
    _assert_held(_plan(*_neighbour_refusal()), auto.AUTO_SCOPE_ALREADY_AMENDED)


def test_e_the_pending_amend_history_entry_also_counts(card: dict) -> None:
    card["history"] = [{"event": "card_amended_pending", "actor": auto.ACTOR, "fields": ["allowed_writes"]}]
    _assert_held(_plan(*_neighbour_refusal()), auto.AUTO_SCOPE_ALREADY_AMENDED)


def test_e_another_actors_amendment_does_not_count(card: dict) -> None:
    card["allowed_writes_amendments"] = [{"paths": ["tests/test_earlier.py"], "actor": "manager"}]
    record = _plan(*_neighbour_refusal())["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert auto.auto_amended_paths(card) == []


# --- _decide: existing holds still win ---------------------------------------


def test_no_progress_still_wins(card: dict) -> None:
    evidence, error = _neighbour_refusal()
    evidence["changed_path_hashes"] = {"src/aiworkhub/release_cut.py": "h1"}
    card["rework_predecessor"] = {"changed_path_hashes": {"src/aiworkhub/release_cut.py": "h1"}}
    record = _plan(evidence, error)["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_MANAGER and record["cause"] == "no_progress"
    assert "auto_amend_allowed_writes" not in record


def test_auto_return_cap_still_wins(card: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    events = [{"reason": f"validation_auto_rework signature={i:064x} auto_return={i + 1}"}
              for i in range(auto.MAX_AUTO_RETURNS)]
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: events)
    record = _plan(*_neighbour_refusal())["validation_auto_rework"]
    assert record["cause"] == "auto_return_cap"
    assert "auto_amend_allowed_writes" not in record


def test_repeat_signature_still_wins(card: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    first = _plan(*_neighbour_refusal())["validation_auto_rework"]
    events = [{"reason": first["reason"]}]
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: events)
    record = _plan(*_neighbour_refusal())["validation_auto_rework"]
    assert record["cause"] == "repeat_signature"


def test_rework_depth_cap_still_wins(card: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects",
                        lambda evs, identity: [{}] * launch_replay_guard.REJECT_DEPTH_CAP)
    record = _plan(*_neighbour_refusal())["validation_auto_rework"]
    assert record["cause"] == "rework_depth_cap"


# --- _execute ----------------------------------------------------------------


class _Manager:
    repo = Path(".")

    def __init__(self, calls: list[Any]) -> None:
        self.calls = calls
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append("launch")
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


@pytest.fixture
def execution(card: dict, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    evidence, error = _neighbour_refusal()
    evidence.update(_plan(evidence, error))
    card.update(worker_status="review", terminal_substatus="validation_failed",
                terminal_review={"substatus": "validation_failed", "evidence": evidence})
    state: dict[str, Any] = {"calls": [], "events": [], "amend": (True, "amended", {})}
    calls = state["calls"]

    def reject(manager: Any, task_id: str, reason: str, request_id: str) -> dict[str, Any]:
        calls.append("reject")
        card["worker_status"] = "pending"
        return {"ok": True}

    def amend(repo: Any, task_id: str, *, actor: str, allowed_writes: list[str]) -> Any:
        calls.append(("amend", actor, list(allowed_writes)))
        if isinstance(state["amend"], Exception):
            raise state["amend"]
        return state["amend"]

    monkeypatch.setattr(auto, "_reject_pinned", reject)
    monkeypatch.setattr(auto, "_base_triage", lambda repo, c, record: ({"outcome": "base_passed"}, {}))
    monkeypatch.setattr(task_store, "amend_pending_card", amend)
    monkeypatch.setattr(auto, "_record_event", lambda repo, task_id, payload: state["events"].append(dict(payload)))
    monkeypatch.setattr(auto, "_wake_manager", lambda *a: calls.append("wake_review") or False)
    monkeypatch.setattr(auto, "_wake_relaunch_failed", lambda *a: calls.append("wake_pending") or True)
    # NF-2026-02990: a direct relaunch happens only in a gate-open process; a
    # closed-gate process records an owed marker instead (covered there).
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    return state


def _after(manager: _Manager) -> dict[str, Any] | None:
    return auto.after_finalize(manager, {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ})


def test_eligible_case_amends_then_relaunches(execution: dict) -> None:
    manager = _Manager(execution["calls"])
    receipt = _after(manager)
    assert receipt is not None
    assert receipt["state"] == "relaunched"
    assert receipt["allowed_writes_auto_amended"] == [_NEIGHBOUR]
    assert execution["calls"] == ["reject", ("amend", auto.ACTOR, [_NEIGHBOUR]), "launch"]
    assert manager.launches[0]["adapter_id"] == "claude_cli"
    assert execution["events"][-1]["allowed_writes_auto_amended"] == [_NEIGHBOUR]


@pytest.mark.parametrize("amend_result", [(False, "task_not_pending", {}), RuntimeError("db"), None])
def test_amend_failure_does_not_launch_and_wakes_the_manager(execution: dict, amend_result: Any) -> None:
    execution["amend"] = amend_result
    manager = _Manager(execution["calls"])
    receipt = _after(manager)
    assert receipt is not None
    assert receipt["state"] == auto.AUTO_SCOPE_AMEND_FAILED
    assert manager.launches == [] and "launch" not in execution["calls"]
    assert receipt["manager_woken"] is True
    assert "wake_pending" in execution["calls"]
    assert "allowed_writes_auto_amended" not in receipt
    assert execution["events"][-1]["state"] == auto.AUTO_SCOPE_AMEND_FAILED
    assert receipt["error"]


def test_a_plan_without_the_amendment_never_amends(card: dict, execution: dict) -> None:
    record = card["terminal_review"]["evidence"]["validation_auto_rework"]
    record.pop("auto_amend_allowed_writes")
    receipt = _after(_Manager(execution["calls"]))
    assert receipt is not None and receipt["state"] == "relaunched"
    assert not any(isinstance(call, tuple) for call in execution["calls"])
    assert "allowed_writes_auto_amended" not in receipt


# --- auto_accept_lane --------------------------------------------------------


def _clean_packet(changed: list[str], amended: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    packet: dict[str, Any] = {
        "ok": True,
        "gates": {"quality_gate_passed": True, "worker_mcp_gate": {"present": True, "satisfied": True}},
        "review": {"lenses": [{"lens": "correctness", "selected": True, "usable": True, "finding_count": 0}],
                   "findings": []},
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "risk": {"effective_tier": "low"},
        "diff": {"changed_paths": list(changed), "changed_path_count": len(changed)},
        **extra,
    }
    if amended is not None:
        packet[auto_accept_lane.PACKET_AUTO_SCOPE_TESTS] = amended
    return packet


def test_lane_refuses_a_candidate_that_edited_an_auto_amended_test() -> None:
    packet = _clean_packet(["src/aiworkhub/release_cut.py", _NEIGHBOUR], [_NEIGHBOUR])
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert eligible is False
    assert reasons == [f"{auto_accept_lane.REASON_AUTO_SCOPE_TEST_EDITED}:{_NEIGHBOUR}"]
    assert auto_accept_lane.REASON_AUTO_SCOPE_TEST_EDITED in auto_accept_lane.ELIGIBILITY_REASONS


def test_lane_accepts_a_candidate_that_did_not_edit_it() -> None:
    packet = _clean_packet(["src/aiworkhub/release_cut.py"], [_NEIGHBOUR])
    assert auto_accept_lane.eligibility(packet) == (True, [])


def test_lane_refuses_when_the_history_or_diff_is_unknown() -> None:
    unavailable = _clean_packet(["src/aiworkhub/release_cut.py"],
                                **{auto_accept_lane.PACKET_AUTO_SCOPE_UNAVAILABLE: True})
    incomplete = _clean_packet(["src/aiworkhub/release_cut.py"], [_NEIGHBOUR])
    incomplete["diff"]["changed_path_count"] = 300
    for packet in (unavailable, incomplete):
        eligible, reasons = auto_accept_lane.eligibility(packet)
        assert eligible is False
        assert reasons[0].startswith(auto_accept_lane.REASON_AUTO_SCOPE_TEST_EDITED + ":")


def test_packet_facts_read_the_cards_amendment_history(card: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    card["allowed_writes_amendments"] = [
        {"paths": [".\\" + _NEIGHBOUR.replace("/", "\\")], "actor": auto.ACTOR},
        {"paths": ["tests/test_manager_added.py"], "actor": "manager"},
    ]
    manager = _Manager([])
    facts = auto_accept_lane.auto_scope_packet_facts(manager, _TASK)
    assert facts == {auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [_NEIGHBOUR]}
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: (_ for _ in ()).throw(OSError("db")))
    assert auto_accept_lane.auto_scope_packet_facts(manager, _TASK) == {
        auto_accept_lane.PACKET_AUTO_SCOPE_UNAVAILABLE: True
    }


# --- review rework: fail-closed path and history handling --------------------

_GREEN = [{"source": "finalization_neighbour", "verdict": "base_green", "detail": ""}]
_UNAVAILABLE = f"{auto_accept_lane.REASON_AUTO_SCOPE_TEST_EDITED}:amendment_history_unavailable"


@pytest.mark.parametrize("path", [
    "tests/../src/aiworkhub/x.py",
    "./tests/a.py",
    "tests//test_module_size_ratchet.py",
    "tests\\test_x.py",
    "/tests/test_x.py",
    "tests/./test_x.py",
    "tests/c:test_x.py",
])
def test_a_non_canonical_test_path_is_refused_as_not_tests_only(card: dict, path: str) -> None:
    assert auto.auto_scope_refusal(card, [path], _GREEN) == auto.AUTO_SCOPE_NOT_TESTS_ONLY
    assert auto.auto_scope_refusal(card, [_NEIGHBOUR, path], _GREEN) == auto.AUTO_SCOPE_NOT_TESTS_ONLY


def test_an_escaping_neighbour_path_is_never_amended(card: dict) -> None:
    record = _assert_held(_plan(*_neighbour_refusal(["tests/../src/aiworkhub/x.py"])),
                          auto.AUTO_SCOPE_NOT_TESTS_ONLY)
    assert "auto_amend_allowed_writes" not in record


def test_a_packet_without_the_amendment_key_is_not_clean() -> None:
    packet = _clean_packet(["src/aiworkhub/release_cut.py"])
    assert auto_accept_lane.PACKET_AUTO_SCOPE_TESTS not in packet
    assert auto_accept_lane.eligibility(packet) == (False, [_UNAVAILABLE])
    assert auto_accept_lane.eligibility(_clean_packet(["src/aiworkhub/release_cut.py"], [])) == (True, [])


def test_a_card_with_only_the_history_entry_is_unavailable(card: dict) -> None:
    card["history"] = [{"event": "card_amended_pending", "actor": auto.ACTOR, "fields": ["allowed_writes"]}]
    facts = auto_accept_lane.auto_scope_packet_facts(_Manager([]), _TASK)
    assert facts == {auto_accept_lane.PACKET_AUTO_SCOPE_UNAVAILABLE: True}
    packet = {**_clean_packet(["src/aiworkhub/release_cut.py"]), **facts}
    assert auto_accept_lane.eligibility(packet) == (False, [_UNAVAILABLE])


def test_the_reason_does_not_claim_the_amendment_already_happened(card: dict) -> None:
    reason = _plan(*_neighbour_refusal())["validation_auto_rework"]["reason"]
    assert "added to it automatically" not in reason
    assert "this auto-return amends them in" in reason
    assert "allowed_writes_auto_amended" in reason
    assert "if the amendment fails the manager is woken" in reason
