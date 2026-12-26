"""NF-2026-02948: an inventory test naming only the candidate's own changed files is in scope."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import launch_replay_guard, task_store, validation_auto_rework as auto  # noqa: E402

_TASK = "TASK_INVENTORY"
_REQ = "req-inventory-0001"
_CMD = "python -m pytest -q tests/test_wall_clock_bounds_nf02548.py"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli", "model": "claude-opus-5-5"}
_INVENTORY = "tests/test_wall_clock_bounds_nf02548.py"
_OWN_SRC = "src/aiworkhub/release_cut.py"
_OWN_TEST = "tests/test_release_cut_nf01147.py"
_ALLOWED = [_OWN_SRC, _OWN_TEST]
_CHANGED = {_OWN_SRC: "a" * 64, _OWN_TEST: "b" * 64}


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"],
               "allowed_writes": list(_ALLOWED)}
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


def _record(stdout_tail: str, **extra: Any) -> dict[str, Any]:
    row = {"declared_command": _CMD, "command": _CMD, "returncode": 1,
           "stdout_tail": stdout_tail, "stderr_tail": ""}
    evidence: dict[str, Any] = {"request_id": _REQ, "validation": [row], **extra}
    return auto.plan(Path("."), _METADATA, "validation_failed", "validation_failed:x", evidence)["validation_auto_rework"]


def _plan(tail: str, *, changed: Any = None) -> dict[str, Any]:
    text = f"FAILED {_INVENTORY}::test_inventory - AssertionError\n{tail}\n1 failed in 1.00s\n"
    return _record(text, changed_path_hashes=_CHANGED if changed is None else changed)


def test_tail_naming_only_changed_in_scope_files_auto_returns(card: dict) -> None:
    record = _plan(f"E   offenders: {_OWN_SRC}:42, {_OWN_TEST}::test_case")
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "reason" in record


def test_windows_separators_and_the_test_file_itself_are_tolerated(card: dict) -> None:
    record = _plan(f"E   {_INVENTORY}:7 offenders: src\\aiworkhub\\release_cut.py:3")
    assert record["decision"] == auto.DECISION_AUTO_RETURN


@pytest.mark.parametrize(
    "tail",
    [
        "E   offenders: src/aiworkhub/untouched_module.py:9",  # canonical, unchanged file
        f"E   {_OWN_SRC}:1 and src/aiworkhub/untouched_module.py:9",  # one bad path taints the rest
        "E   offenders: /abs/elsewhere/module.py:9",
        "E   some offender, no path at all",
        "",
    ],
)
def test_other_or_no_named_path_keeps_the_refusal(card: dict, tail: str) -> None:
    record = _plan(tail)
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["proposed_allowed_writes_amendment"] == [_INVENTORY]


def test_changed_path_outside_allowed_writes_keeps_the_refusal(card: dict) -> None:
    other = "src/aiworkhub/other_changed.py"
    record = _plan(f"E   offenders: {other}:3", changed={**_CHANGED, other: "c" * 64})
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE


@pytest.mark.parametrize("changed", [None, {}, [_OWN_SRC]])
def test_missing_changed_paths_keep_the_refusal(card: dict, changed: Any) -> None:
    extra = {} if changed is None else {"changed_path_hashes": changed}
    record = _record(f"FAILED {_INVENTORY}::t - x\nE   {_OWN_SRC}:1\n", **extra)
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE


def test_a_shared_tail_naming_another_unchanged_failing_file_refuses_both(card: dict) -> None:
    other = "tests/test_other_module.py"
    record = _record(f"FAILED {_INVENTORY}::a - x\nE   {_OWN_SRC}:1\nFAILED {other}::b - x\n",
                     changed_path_hashes=_CHANGED)
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["proposed_allowed_writes_amendment"] == sorted([_INVENTORY, other])


def _pytest_shaped(verdict: str) -> str:
    """A tail shaped like a real pytest failure: echoed source, then the ``E   `` verdict."""
    return (
        '    assert {"tests/conftest.py", "tests/test_x.py"} <= set(scanned)\n'
        ">       assert not offenders, (\n"
        f"E       AssertionError: {verdict}\n"
    )


def test_echoed_test_source_naming_conftest_does_not_taint_an_own_file_offender(card: dict) -> None:
    # NF-2026-03201: only the E lines are the verdict; the echoed source names tests/conftest.py.
    record = _plan(_pytest_shaped(f"offenders: {_OWN_TEST}:12"))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "auto_amend_allowed_writes" not in record
    assert "base_comparison" not in record


def test_an_e_line_naming_an_unchanged_canonical_file_still_refuses(card: dict) -> None:
    record = _plan(_pytest_shaped("offenders: src/aiworkhub/untouched_module.py:9"))
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
    assert record["proposed_allowed_writes_amendment"] == [_INVENTORY]


def test_a_tail_without_e_lines_is_read_whole(card: dict) -> None:
    # No E line: nothing to separate the echo from the verdict, so a named canonical file refuses.
    record = _plan("    assert x in tests/conftest.py")
    assert record["cause"] == auto.OUT_OF_SCOPE_CAUSE
