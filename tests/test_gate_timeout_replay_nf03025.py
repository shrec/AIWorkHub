"""NF-2026-03025: a gate that only ran out of time is replayed, never relaunched to a paid worker.

A blocking quality-gate check that timed out (``timed_out`` is the boolean
``True``) says nothing about the candidate's code. A gate-only failure made
solely of such checks takes the provider-free ``base_red_or_flake`` validation
replay; a second timeout of the same candidate and signature is held for the
manager; one real red check, or a ``timed_out`` that cannot be read, keeps the
auto-return.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    launch_replay_guard,
    task_store,
    validation_auto_rework as auto,
    validation_base_triage as vbt,
    validation_replay_policy as policy,
)

_TASK = "TASK_NF03025"
_REQ = "req-nf03025-0001"
_CMD = "python -m pytest -q tests/test_activity_journal.py"
_OWN = "src/aiworkhub/activity_journal.py"
_BASE = "0123456789abcdef0123456789abcdef01234567"
_GATE_CMD = ["npm", "--prefix", "vscode-extension", "test"]
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
             "model": "claude-opus-5-5"}
_EVENT = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ}
_TIMEOUT_SUMMARY = "quality check exceeded its 300s limit (301.6s)\n"


def _row(check_id: str, **extra: Any) -> dict[str, Any]:
    return {"check_id": check_id, "status": "failed", "command": list(_GATE_CMD),
            "summary": _TIMEOUT_SUMMARY, **extra}


def _gate(*rows: dict[str, Any]) -> dict[str, Any]:
    return {"passed": False, "blocking_checks": [row["check_id"] for row in rows], "checks": list(rows)}


def _evidence(root: Path, *rows: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "validation": [{"declared_command": _CMD, "returncode": 0, "stdout_tail": "5 passed"}],
        "quality_gate": _gate(*(rows or (_row("extension-regression", timed_out=True),))),
        "changed_path_hashes": {_OWN: "a" * 64},
        "workspace": {"request_id": _REQ, "repo": str(root), "path": str(root / "wt"),
                      "home": str(root / "home"), "allowed_writes": [_OWN],
                      "parent_baseline": {}, "base_oid": _BASE},
        "rework_delta": {"sealed": True},
        "worker_mcp_gate": {"gated": True, "satisfied": True, "verification": {"ok": True}},
        **extra,
    }


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current: dict[str, Any] = {"task_id": _TASK, "runner": "claude", "topic": "t",
                               "validation_roles": ["reproduction"], "allowed_writes": [_OWN]}
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: list(events))
    return events


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch, card: dict, history: list) -> dict[str, list]:
    """No file is judged for a timeout: any git or isolated-rerun probe is recorded."""
    calls: dict[str, list] = {"probed": []}
    monkeypatch.setattr(vbt, "canonical_changed_since", lambda *a: calls["probed"].append(a) or True)
    monkeypatch.setattr(vbt, "isolated_file_rerun", lambda *a: calls["probed"].append(a) or True)
    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {"succeeded": True})
    return calls


class _Manager:
    def __init__(self, root: Path) -> None:
        self.repo = root
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch, history: list, probes: dict) -> dict[str, Any]:
    calls: dict[str, Any] = {"rejects": [], "replays": [], "wakes": []}

    def reject(manager: Any, task_id: str, reason: str, request_id: str, *, failure_category: str = "") -> Any:
        calls["rejects"].append((task_id, request_id, failure_category))
        history.append({"reason": reason, "to": "pending", "failure_category": failure_category})
        return {"ok": True}

    def replay(task_id: str, category: str) -> dict[str, Any]:
        calls["replays"].append((task_id, category))
        return {"succeeded": True, "request_id": "req-replay"}

    monkeypatch.setattr(auto, "_reject_pinned", reject)
    monkeypatch.setattr(auto, "load_flake_replay_entry", replay)
    monkeypatch.setattr(auto, "_record_event", lambda repo, task_id, payload: None)
    monkeypatch.setattr(auto, "_wake_manager", lambda *a: calls["wakes"].append("review") or False)
    monkeypatch.setattr(auto, "_wake_relaunch_failed", lambda *a: calls["wakes"].append("pending") or True)
    monkeypatch.setattr(auto, "_base_triage", lambda *a: ({}, {}))
    return calls


def _plan(root: Path, evidence: dict[str, Any], **metadata: Any) -> dict[str, Any]:
    return auto.plan(root, {**_METADATA, **metadata}, "validation_failed", "validation_failed:x", evidence)


def _finalize(card: dict[str, Any], root: Path, evidence: dict[str, Any]) -> Any:
    evidence.update(_plan(root, evidence))
    card.update(worker_status="review", terminal_substatus="validation_failed",
                terminal_review={"evidence": evidence})
    manager = _Manager(root)
    receipt = auto.after_finalize(manager, _EVENT)
    assert manager.launches == []  # never a worker relaunch
    return receipt


# --- acceptance 1: every blocker timed out -> provider-free validation replay ---


def test_an_all_timeout_gate_takes_the_validation_replay(probes: dict, tmp_path: Path) -> None:
    keys = _plan(tmp_path, _evidence(tmp_path))
    record = keys["validation_auto_rework"]
    assert record["decision"] == record["cause"] == record["classification"] == "base_red_or_flake"
    assert record["failure_category"] == "validation_environment"
    assert record["held_cause"] == auto.REASON_CODE
    assert record["gate_flake"]["timed_out_checks"] == ["extension-regression"]
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}
    assert probes["probed"] == []
    # Recorded the load-flake way: spent, and never manager feedback.
    assert auto.auto_return_signatures([{"reason": record["reason"]}]) == []
    assert auto._manager_feedback([{"reason": record["reason"]}]) == ""


def test_several_timed_out_blockers_all_count(probes: dict, tmp_path: Path) -> None:
    evidence = _evidence(tmp_path, _row("extension-regression", timed_out=True), _row("slow", timed_out=True))
    record = _plan(tmp_path, evidence)["validation_auto_rework"]
    assert record["decision"] == "base_red_or_flake"
    assert record["gate_flake"]["timed_out_checks"] == ["extension-regression", "slow"]


def test_the_replay_rejects_as_environment_and_never_relaunches(
    card: dict, execution: dict, tmp_path: Path
) -> None:
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "load_flake_replay_started"
    assert receipt["classification"] == "base_red_or_flake"
    assert execution["rejects"] == [(_TASK, _REQ, "validation_environment")]
    assert execution["replays"] == [(_TASK, "validation_environment")]
    assert execution["wakes"] == []


# --- acceptance 2: a second timeout of the same candidate and signature is held ---


def test_a_spent_replay_for_the_same_candidate_is_held(
    card: dict, execution: dict, tmp_path: Path
) -> None:
    _finalize(card, tmp_path, _evidence(tmp_path))
    again = _evidence(tmp_path)
    assert _finalize(card, tmp_path, again) is None
    record = again["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_FLAKE_REPLAY_RED_HOLD)
    assert len(execution["replays"]) == 1


def test_a_timeout_in_a_validation_only_replay_is_held(probes: dict, tmp_path: Path) -> None:
    keys = _plan(tmp_path, _evidence(tmp_path), execution_mode="validation_only_replay")
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_FLAKE_REPLAY_RED_HOLD)
    assert "manager_callback_deferred" not in keys


# --- acceptance 3: a real red check keeps today's auto-return ---


def test_a_timeout_mixed_with_a_real_red_check_keeps_the_auto_return(probes: dict, tmp_path: Path) -> None:
    evidence = _evidence(
        tmp_path,
        _row("extension-regression", timed_out=True),
        _row("lint:ruff", timed_out=False, summary="E501 line too long"),
    )
    record = _plan(tmp_path, evidence)["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert probes["probed"] == []


# --- acceptance 4: an unreadable timeout state is never a timeout ---


@pytest.mark.parametrize("extra", [{}, {"timed_out": None}, {"timed_out": "true"}, {"timed_out": 1}, {"timed_out": False}])
def test_an_unreadable_timeout_state_keeps_the_auto_return(
    probes: dict, tmp_path: Path, extra: dict[str, Any]
) -> None:
    record = _plan(tmp_path, _evidence(tmp_path, _row("extension-regression", **extra)))["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN


def test_a_blocker_without_a_row_is_never_a_timeout(probes: dict, tmp_path: Path) -> None:
    gate = _gate(_row("extension-regression", timed_out=True))
    gate["blocking_checks"].append("ghost")
    record = _plan(tmp_path, {**_evidence(tmp_path), "quality_gate": gate})["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN


# --- the policy predicate ---


def test_gate_timeout_verdict_is_true_only_when_every_blocker_timed_out() -> None:
    rows = {"a": {"timed_out": True}, "b": {"timed_out": True}, "c": {"timed_out": False}, "d": "x", "e": {}}
    assert policy.gate_timeout_verdict(["a"], rows) is True
    assert policy.gate_timeout_verdict(["a", "b"], rows) is True
    for blockers in (["a", "c"], ["a", "d"], ["a", "e"], ["a", "missing"], [], None, "a"):
        assert policy.gate_timeout_verdict(blockers, rows) is False
    assert policy.gate_timeout_verdict(["a"], None) is False
    assert policy.gate_timeout_verdict(["a"], {}) is False
