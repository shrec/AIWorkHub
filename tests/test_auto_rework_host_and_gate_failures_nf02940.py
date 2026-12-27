"""NF-2026-02940: host-stage build failures and quality-gate-only failures are auto-reworked.

A failed host-stage build step becomes a failing packet entry carrying the
command, exit code and compiler output; a gate-only failure (every declared row
green, gate blockers present) is auto-returned with the blockers in the reason;
a failure with neither still holds with ``no_failing_declared_command``.
"""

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
    host_validation_stage,
    launch_replay_guard,
    load_flake_rerun,
    quality_evidence,
    task_store,
    validation_auto_rework as auto,
    validation_base_triage,
    validation_failed_packet as vfp,
)

_TASK = "TASK_NF02940"
_REQ = "req-nf02940-0001"
_CMD = "python -m pytest -q tests/test_x.py"
_BUILD_ARGV = ["cmake", "--build", "build"]
_COMPILER = "src/native/foo.cpp:12:5: error: 'bar' was not declared in this scope"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction", "lint"]}


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: list(events))
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: dict(_CARD))
    return events


def _green_rows() -> list[dict[str, Any]]:
    return [
        {"declared_command": _CMD, "returncode": 0, "stdout_tail": "3 passed", "stderr_tail": ""},
        {"declared_command": "ruff check", "returncode": 0, "stdout_tail": "ok"},
    ]


def _failed_host_command_result() -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "state": "failed",
        "host_commands": [
            {
                "argv": ["/abs/" + _BUILD_ARGV[0], *_BUILD_ARGV[1:]],
                "declared_argv": list(_BUILD_ARGV),
                "returncode": 2,
                "timed_out": False,
                "duration_seconds": 4.5,
                "stdout_tail": "[1/3] Building CXX object foo.o\n",
                "stderr_tail": _COMPILER + "\nninja: build stopped: subcommand failed.\n",
                "output_tail": "",
            }
        ],
    }


def _failed_step_result() -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "state": "error",
        "error": "HostStageError:combined_tree_workspace_prepare_failed",
        "failed_step": {
            "step": "tree_build",
            "error_code": "combined_tree_workspace_prepare_failed",
            "error": "HostStageError:combined_tree_workspace_prepare_failed:exit=2",
            "returncode": 2,
            "argv0": "cmake",
            "argc": 3,
            "output_tail": "CMake Error: generator Ninja missing\n",
        },
    }


def _gate(*blockers: tuple[str, str], passed: bool = False) -> dict[str, Any]:
    return {
        "passed": passed,
        "blocking_checks": [check_id for check_id, _ in blockers],
        "checks": [
            {"check_id": check_id, "status": "failed", "summary": summary} for check_id, summary in blockers
        ],
    }


def _plan(evidence: dict[str, Any], *, error: str = "validation_failed:x") -> dict[str, Any]:
    return auto.plan(Path("."), _METADATA, "validation_failed", error, evidence)["validation_auto_rework"]


# --- (1) a failed host-stage build step is a failing packet entry with its output ---


def test_failed_host_command_becomes_a_failing_entry_with_the_compiler_tail() -> None:
    evidence = {"validation": _green_rows(), vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_command_result()}
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    (entry,) = packet["failing"]
    assert entry["command"] == " ".join(_BUILD_ARGV)
    assert entry["exit_code"] == 2 and entry["timed_out"] is False
    assert _COMPILER in entry["tail"]
    assert "Building CXX object" in entry["tail"]
    assert entry["tail"].index(_COMPILER) < entry["tail"].index("Building CXX object")
    assert len(entry["tail"].encode("utf-8")) <= vfp._TAIL_MAX_BYTES
    # Only declared rows count as passing; the host entry is no declared row.
    assert packet["passing_count"] == 2


def test_failed_host_tail_is_bounded_like_a_row_tail() -> None:
    result = _failed_host_command_result()
    result["host_commands"][0]["stderr_tail"] = "x" * 5000 + "\n" + _COMPILER
    evidence = {"validation": _green_rows(), vfp.HOST_STAGE_EVIDENCE_KEY: result}
    (entry,) = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)["failing"]
    assert len(entry["tail"].encode("utf-8")) <= vfp._TAIL_MAX_BYTES
    assert entry["tail"].endswith("[1/3] Building CXX object foo.o\n")


def test_failed_stage_step_process_becomes_a_failing_entry() -> None:
    evidence = {"validation": _green_rows(), vfp.HOST_STAGE_EVIDENCE_KEY: _failed_step_result()}
    (entry,) = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)["failing"]
    assert entry["command"] == "host_stage:tree_build cmake"
    assert entry["exit_code"] == 2
    assert "Ninja missing" in entry["tail"]


def test_persisted_stage_result_is_read_when_the_evidence_has_none(tmp_path: Path) -> None:
    directory = host_validation_stage.stage_dir(tmp_path, _REQ)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / host_validation_stage.RESULT_FILE).write_text(
        json.dumps(_failed_host_command_result()), encoding="utf-8"
    )
    evidence = {"validation": _green_rows()}
    packet = vfp.packet_from_evidence(
        task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None, repo_root=tmp_path
    )
    (entry,) = packet["failing"]
    assert _COMPILER in entry["tail"]


def test_another_requests_stage_result_adds_nothing() -> None:
    result = {**_failed_host_command_result(), "request_id": "req-other"}
    evidence = {"validation": _green_rows(), vfp.HOST_STAGE_EVIDENCE_KEY: result}
    assert vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)["failing"] == []


def test_passed_stage_resource_kill_and_receiptless_step_add_nothing() -> None:
    from aiworkhub.hub_resource_queue import RESOURCE_EXHAUSTED

    passed = {**_failed_host_command_result(), "state": "passed"}
    killed = _failed_host_command_result()
    killed["state"] = "error"
    killed["host_commands"][0].update(returncode=-9, failure_class=RESOURCE_EXHAUSTED)
    receiptless = {"request_id": _REQ, "state": "error", "failed_step": {"step": "resource_wait", "error": "boom"}}
    for result in (passed, killed, receiptless):
        assert vfp.host_stage_failing(result) == []


def test_host_row_already_in_the_validation_rows_is_listed_once() -> None:
    row = {
        "command": "cmake --build build",
        "declared_command": "cmake --build build",
        "argv": list(_BUILD_ARGV),
        "returncode": 2,
        "stdout_tail": "",
        "stderr_tail": _COMPILER,
        "lane": "host_env_skip_run",
    }
    evidence = {"validation": [*_green_rows(), row], vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_command_result()}
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    assert len(packet["failing"]) == 1 and packet["passing_count"] == 2


def test_host_build_failure_is_auto_returned_with_the_compiler_output(history: list) -> None:
    evidence = {
        "request_id": _REQ,
        "validation": _green_rows(),
        vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_command_result(),
    }
    record = _plan(evidence)
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    reason = record["reason"]
    assert f"failing command: {' '.join(_BUILD_ARGV)}" in reason
    assert "exit_code: 2" in reason
    assert _COMPILER in reason


# --- (2) a quality-gate-only failure is auto-returned with its blockers ---


def test_gate_only_failure_is_auto_returned_with_blocker_ids_and_messages(history: list) -> None:
    evidence = {
        "request_id": _REQ,
        "validation": _green_rows(),
        "quality_gate": _gate(("lint:ruff", "E501 line too long (121 > 110)"), ("hidden_unicode", "")),
    }
    record = _plan(evidence)
    assert (record["decision"], record["cause"]) == (auto.DECISION_AUTO_RETURN, auto.REASON_CODE)
    assert record["quality_gate_blockers"] == ["lint:ruff", "hidden_unicode"]
    reason = record["reason"]
    assert reason.startswith(f"validation_auto_rework signature={record['signature']} auto_return=1")
    assert "quality gate blocked this candidate" in reason
    # NF-2026-02985: each blocker is a failing entry rendered as a gate check, listed once.
    assert "- quality gate check lint:ruff failed" in reason
    assert "E501 line too long (121 > 110)" in reason
    assert "- quality gate check hidden_unicode failed" in reason
    assert "quality gate blocker:" not in reason
    assert "failing command" not in reason
    assert "declared validation failed" not in reason
    assert record["signature"] == auto.gate_signature(auto.quality_gate_blockers(evidence))
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES


def test_a_different_gate_failure_after_one_auto_return_is_not_a_repeat(history: list) -> None:
    first = _plan({"request_id": _REQ, "validation": _green_rows(), "quality_gate": _gate(("lint:ruff", "E501"))})
    history.append({"reason": first["reason"]})
    second = _plan({"request_id": _REQ, "validation": _green_rows(), "quality_gate": _gate(("mypy", "error: x"))})
    assert second["decision"] == auto.DECISION_AUTO_RETURN
    assert second["prior_auto_returns"] == 1 and second["signature"] != first["signature"]
    history.append({"reason": second["reason"]})
    again = _plan({"request_id": _REQ, "validation": _green_rows(), "quality_gate": _gate(("mypy", "error: x"))})
    assert (again["decision"], again["cause"]) == (auto.DECISION_MANAGER, auto.REPEAT_SIGNATURE_HOLD)


def _invariants_evidence(path: str) -> dict[str, Any]:
    """A declared-invariants failure whose report opens with many passing invariants."""
    report = {
        "invariants": [{"id": f"passing_invariant_{n}", "status": "passed"} for n in range(80)],
        "violations": [{"invariant": "no_dead_code", "path": path, "line": 7, "detail": "unused helper"}],
    }
    check = quality_evidence.EvidenceCheck(
        check_id="declared-invariants", kind="test", status=quality_evidence.STATUS_FAILED,
        command=("python", "x.py"), summary="stdout:\n" + json.dumps(report, indent=1) + "\nstderr:\n",
    )
    return {
        "request_id": _REQ,
        "validation": _green_rows(),
        "quality_gate": {
            "passed": False,
            "blocking_checks": ["declared-invariants"],
            "checks": [quality_evidence._gate_check_row(check, None)],
        },
    }


def test_an_invariant_return_names_the_broken_invariant_not_the_passing_ones(history: list) -> None:
    """NF-2026-03259: the head of the report holds only passing invariants."""
    first = _plan(_invariants_evidence("src/a.py"))
    assert first["decision"] == auto.DECISION_AUTO_RETURN
    assert "no_dead_code src/a.py:7: unused helper" in first["reason"]
    assert "passing_invariant_" not in first["reason"]
    history.append({"reason": first["reason"]})
    other = _plan(_invariants_evidence("src/b.py"))
    assert other["decision"] == auto.DECISION_AUTO_RETURN and other["signature"] != first["signature"]


def test_a_ratchet_gate_blocker_still_holds_for_scope(history: list) -> None:
    evidence = {
        "request_id": _REQ,
        "validation": _green_rows(),
        "quality_gate": _gate(("module_size_ratchet", "src/x.py exceeds the line cap")),
    }
    record = _plan(evidence)
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.SCOPE_CHANGE_HOLD)


def test_environmental_disposition_still_wins_over_gate_blockers(history: list) -> None:
    evidence = {
        "request_id": _REQ,
        "validation": _green_rows(),
        "quality_gate": _gate(("lint:ruff", "E501")),
        "validation_environment_disposition": {"kind": "environment"},
    }
    record = _plan(evidence)
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.ENVIRONMENTAL_HOLD)


def test_a_failing_row_keeps_its_signature_when_gate_blockers_are_also_present(history: list) -> None:
    rows = _green_rows()
    rows[0].update(returncode=1, stdout_tail="FAILED tests/test_x.py::test_a - assert 1 == 2\n")
    plain = {"request_id": _REQ, "validation": rows}
    with_gate = {**plain, "quality_gate": _gate(("lint:ruff", "E501"))}
    first, second = _plan(plain), _plan(with_gate)
    assert first["decision"] == second["decision"] == auto.DECISION_AUTO_RETURN
    assert first["signature"] == second["signature"]
    # NF-2026-03201: the reason names the red gate beside the failing command; the record does not.
    assert "quality_gate_blockers" not in second
    assert "- failing command: python -m pytest -q tests/test_x.py" in second["reason"]
    assert "- quality gate blocker: lint:ruff" in second["reason"]
    assert "message: E501" in second["reason"]
    assert "quality gate blocker" not in first["reason"]


def test_a_not_available_gate_check_beside_a_failing_row_is_not_listed(history: list) -> None:
    rows = _green_rows()
    rows[0].update(returncode=1, stdout_tail="FAILED tests/test_x.py::test_a - assert 1 == 2\n")
    gate = {
        "passed": False,
        "blocking_checks": ["sandbox_check"],
        "checks": [{"check_id": "sandbox_check", "status": "not_available", "summary": "sandbox runtime missing"}],
    }
    record = _plan({"request_id": _REQ, "validation": rows, "quality_gate": gate})
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "sandbox_check" not in record["reason"] and "quality gate blocker" not in record["reason"]


# --- (3) neither a failing row, a failed host step nor a gate blocker: still held ---


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"quality_gate": {"passed": False, "blocking_checks": []}},
        {"quality_gate": {"passed": False, "blocking_checks": "lint:ruff"}},
        {"quality_gate": {"passed": False}},
        {"quality_gate": _gate(("lint:ruff", "E501"), passed=True)},
        {"quality_gate": "unreadable"},
        {vfp.HOST_STAGE_EVIDENCE_KEY: {"request_id": _REQ, "state": "passed", "host_commands": []}},
    ],
)
def test_no_failing_command_hold_still_applies(history: list, extra: dict[str, Any]) -> None:
    evidence = {"request_id": _REQ, "validation": _green_rows(), **extra}
    record = _plan(evidence, error="required_output_missing:x")
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.NO_FAILING_COMMAND_HOLD)


# --- the new paths leave the load-flake rerun, base triage and env-skip rows alone ---


@pytest.mark.parametrize(
    "extra",
    [
        {"quality_gate": _gate(("lint:ruff", "E501"))},
        {vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_command_result()},
    ],
)
def test_a_gate_or_host_only_hold_is_never_rerun_as_a_load_flake(
    monkeypatch: pytest.MonkeyPatch, history: list, extra: dict[str, Any]
) -> None:
    calls: list[Any] = []

    def fake_rerun(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"outcome": load_flake_rerun.ISOLATED_PASSED, "nodeids": []}

    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {})
    monkeypatch.setattr(load_flake_rerun, "isolated_rerun", fake_rerun)
    evidence = {
        "request_id": _REQ,
        "validation": _green_rows(),
        "rework_delta": {"sealed": True},
        "worker_mcp_gate": {"gated": False},
        **extra,
    }
    first = _plan(evidence)
    assert first["decision"] == auto.DECISION_AUTO_RETURN
    history.append({"reason": first["reason"]})
    again = _plan(evidence)
    assert (again["decision"], again["cause"]) == (auto.DECISION_MANAGER, auto.REPEAT_SIGNATURE_HOLD)
    assert "isolated_rerun" not in again and calls == []


def test_base_triage_never_reruns_a_host_stage_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_triage(repo: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(list(kwargs["commands"]))
        return {"outcome": validation_base_triage.BASE_UNRUNNABLE, "reason": "no_failing_command"}

    monkeypatch.setattr(validation_base_triage, "triage", fake_triage)
    rows = _green_rows()
    rows[0].update(returncode=1, stdout_tail="FAILED tests/test_x.py::test_a - assert 1 == 2\n")
    evidence = {"request_id": _REQ, "validation": rows, vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_command_result()}
    card = {"task_id": _TASK, "terminal_review": {"evidence": evidence}}
    _, packet = auto._base_triage(Path("."), card, {"adapter_id": "claude_cli"})
    assert [entry["command"] for entry in packet["failing"]] == [_CMD, " ".join(_BUILD_ARGV)]
    assert seen == [[_CMD]]


def test_env_skip_judged_host_rows_are_not_listed_again_but_a_failed_step_is() -> None:
    row = {
        "command": _CMD,
        "declared_command": _CMD,
        "argv": ["python", "-m", "pytest", "-q", "tests/test_x.py"],
        "returncode": 1,
        "stdout_tail": "FAILED tests/test_x.py::test_a - assert 1 == 2\n",
        "stderr_tail": "",
        "lane": host_validation_stage.ENV_SKIP_RUN_KEY,
    }
    result = {**_failed_host_command_result(), "failed_step": _failed_step_result()["failed_step"]}
    evidence = {"validation": [*_green_rows(), row], vfp.HOST_STAGE_EVIDENCE_KEY: result}
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    assert [entry["command"] for entry in packet["failing"]] == [_CMD, "host_stage:tree_build cmake"]


# --- NF-2026-02985: a blocking failed gate check is a failing packet entry ---


def _gate_packet(gate: Any) -> dict[str, Any]:
    evidence = {"validation": _green_rows(), "quality_gate": gate}
    return vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)


def test_blocking_failed_gate_check_is_one_failing_entry_with_its_summary() -> None:
    packet = _gate_packet(_gate(("lint:ruff", "E501 line too long (121 > 110)")))
    (entry,) = packet["failing"]
    assert entry["check_id"] == "lint:ruff" and entry["kind"] == "quality_gate"
    assert "E501 line too long" in entry["tail"]
    assert len(entry["tail"].encode("utf-8")) <= vfp._TAIL_MAX_BYTES
    assert packet["passing_count"] == 2


def test_gate_summary_tail_is_bounded() -> None:
    (entry,) = _gate_packet(_gate(("lint:ruff", "x" * 9000)))["failing"]
    assert 0 < len(entry["tail"].encode("utf-8")) <= vfp._TAIL_MAX_BYTES


def test_non_blocking_failed_and_passed_gate_checks_add_nothing() -> None:
    non_blocking = {
        "passed": False,
        "blocking_checks": [],
        "checks": [{"check_id": "style", "status": "failed", "summary": "meh"}],
    }
    passed = {"passed": True, "blocking_checks": [], "checks": [{"check_id": "ok", "status": "passed"}]}
    passed_but_listed = {
        "passed": False,
        "blocking_checks": ["ok"],
        "checks": [{"check_id": "ok", "status": "passed", "summary": "fine"}],
    }
    for gate in (non_blocking, passed, passed_but_listed, "unreadable"):
        assert _gate_packet(gate)["failing"] == []


def test_two_commandless_gate_blockers_are_both_listed() -> None:
    packet = _gate_packet(_gate(("lint:ruff", "E501"), ("hidden_unicode", "bad char")))
    assert [entry["check_id"] for entry in packet["failing"]] == ["lint:ruff", "hidden_unicode"]


def test_gate_check_with_a_command_is_deduplicated_by_command() -> None:
    gate = _gate(("a", "one"), ("b", "two"))
    for row in gate["checks"]:
        row["command"] = "ruff check"
    (entry,) = _gate_packet(gate)["failing"]
    assert entry["command"] == "ruff check" and entry["check_id"] == "a"


def test_gate_check_adds_nothing_when_a_row_already_names_the_failure() -> None:
    rows = _green_rows()
    rows[0].update(returncode=1, stdout_tail="FAILED tests/test_x.py::test_a - assert 1 == 2\n")
    evidence = {"validation": rows, "quality_gate": _gate(("lint:ruff", "E501"))}
    packet = vfp.packet_from_evidence(task_id=_TASK, request_id=_REQ, evidence=evidence, roles=None)
    assert [entry["command"] for entry in packet["failing"]] == [_CMD]
