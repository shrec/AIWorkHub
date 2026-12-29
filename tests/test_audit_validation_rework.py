"""AUDIT_VALIDATION_REWORK_20261229: proven defects in the red-validation return path.

Files audited: validation_auto_rework.py, validation_base_triage.py, validation_replay_policy.py.
Every ``xfail`` below is strict, names ``AssertionError`` and asserts the CORRECT behaviour through
a function production calls. Each has a plain passing control with the same setup and a
neighbouring input that already works, so the setup itself is shown to be right.
Production code is unchanged.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    host_validation_stage,
    launch_replay_guard,
    task_store,
    validation_auto_rework as auto,
    validation_base_triage as vbt,
    validation_failed_packet as vfp,
)

_TASK = "TASK_AUDIT_REWORK"
_REQ = "req-audit-rework-0001"
_CMD = "python -m pytest -q tests/test_x.py"
_RED_TAIL = "FAILED tests/test_x.py::test_a - assert 1 == 2\n1 failed in 0.1s\n"
_BUILD_ARGV = ["cmake", "--build", "build"]
_SIG = "a" * 64
_OWN = "src/aiworkhub/x.py"
_METADATA = {
    "task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
    "model": "claude-opus-5-5",
}
_CARD = {
    "task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"],
    "allowed_writes": ["tests/test_x.py", _OWN],
}
_EVENT = {
    "state": "validation_failed", "task_id": _TASK, "request_id": _REQ, "runner": "claude",
    "topic": "t",
}
_GATE_NAME = "hot-swap.test.js"
_GATE_FILE = f"vscode-extension/test/{_GATE_NAME}"
_GATE_SUMMARY = (
    f"[run-all] start {_GATE_NAME}\nAssertionError: generation did not move\n"
    f"[run-all] done {_GATE_NAME} 4100ms\n{_GATE_NAME} failed with exit code 1\n"
)
_RED_ROW = {
    "command": f"node {_GATE_FILE}", "returncode": 1,
    "stdout_tail": "AssertionError: generation did not move",
}


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, timeout=120, check=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def claim_and_head(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo with the card's claim commit and a later canonical HEAD (main moved)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "ci")
    marker = repo / "marker.txt"
    marker.write_text("claim\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "claim")
    claim = _git(repo, "rev-parse", "HEAD")
    marker.write_text("head\n", encoding="utf-8")
    _git(repo, "add", "marker.txt")
    _git(repo, "commit", "-q", "-m", "main moved")
    return repo, claim, _git(repo, "rev-parse", "HEAD")


def _gate_evidence(base_oid: str, validated_oid: str | None = None) -> dict[str, Any]:
    """Every declared row green; one blocking gate check failed in a test file the candidate left alone."""
    evidence: dict[str, Any] = {
        "request_id": _REQ,
        "validation": [{"declared_command": _CMD, "returncode": 0, "stdout_tail": "5 passed"}],
        "quality_gate": {
            "passed": False,
            "blocking_checks": ["extension-regression"],
            "checks": [{
                "check_id": "extension-regression", "status": "failed",
                "command": ["npm", "--prefix", "vscode-extension", "test"], "summary": _GATE_SUMMARY,
            }],
        },
        "changed_path_hashes": {_OWN: "b" * 64},
        "workspace": {"base_oid": base_oid},
        "rework_delta": {"sealed": True},
        "worker_mcp_gate": {"gated": True, "satisfied": True, "verification": {"ok": True}},
    }
    if validated_oid is not None:
        evidence[vbt.VALIDATED_OID_FIELD] = validated_oid
    return evidence


def _gate_record() -> dict[str, Any]:
    return {
        "schema_id": auto.SCHEMA_ID, "decision": auto.DECISION_AUTO_RETURN, "cause": auto.REASON_CODE,
        "prior_auto_returns": 0, "signature": _SIG, "reason": "header\nbody",
        "quality_gate_blockers": ["extension-regression"],
    }


@pytest.fixture
def gate_probes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The gate judgements stubbed at their seams; the real planning code runs around them."""
    seen: dict[str, Any] = {"red_on_base": [], "get_task": 0, "canonical": False}

    def get_task(repo: Any, task_id: str) -> dict[str, Any]:
        seen["get_task"] += 1
        return dict(_CARD)

    def red_on_base(repo: Any, card: Any, base_oid: str, adapter_id: str, path: str, row: Any) -> bool:
        seen["red_on_base"].append(base_oid)
        return True

    monkeypatch.setattr(task_store, "get_task", get_task)
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda events, identity: [])
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: [])
    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {"succeeded": True})
    monkeypatch.setattr(vbt, "canonical_changed_since", lambda repo, base_oid, path: seen["canonical"])
    monkeypatch.setattr(vbt, "isolated_file_row", lambda card, metadata, evidence, path: dict(_RED_ROW))
    monkeypatch.setattr(vbt, "gate_file_red_on_base", red_on_base)
    return seen


# --- 1. a gate file red on the validated HEAD is judged on the stale claim base ---------------------


def test_control_gate_red_on_base_runs_on_the_claim_base_when_no_head_is_recorded(
    gate_probes: dict[str, Any], claim_and_head: tuple[Path, str, str]
) -> None:
    repo, claim, head = claim_and_head
    record = auto._with_gate_flake(repo, _METADATA, _gate_evidence(claim), _gate_record(), [])
    assert record["cause"] == auto.GATE_RED_ON_BASE_HOLD
    assert gate_probes["red_on_base"] == [claim]
    # The one resolver every other base replay uses answers the recorded HEAD (setup is right).
    assert auto._replay_base_oid(repo, _gate_evidence(claim, head)) == head
    assert auto._replay_base_oid(repo, _gate_evidence(claim)) == claim


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_auto_rework.py:1281 _gate_flake_record asks "
        "gate_file_red_on_base (:1297) about the launcher's claim base (_evidence_base_oid) instead of "
        "_replay_base_oid (:1648, NF-2026-03240: one resolver for every base replay; :1698 and "
        "accept_failure_cause.py:212 use it): a gate test file already red on the HEAD the rows were "
        "validated on is judged green on the old base, so the worker is paid to repair main. "
        "Caller: process_launcher.py:10995 plan -> _with_gate_flake :1403."
    ),
)
def test_gate_red_on_base_runs_on_the_head_the_rows_were_validated_on(
    gate_probes: dict[str, Any], claim_and_head: tuple[Path, str, str]
) -> None:
    repo, claim, head = claim_and_head
    auto._with_gate_flake(repo, _METADATA, _gate_evidence(claim, head), _gate_record(), [])
    assert gate_probes["red_on_base"] == [head]


# --- 2. a crash after the committed reject wakes nobody ---------------------------------------------


class _Engine:
    """The after_finalize seams, faked: card store, reject, relaunch, events and wakes."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.card: dict[str, Any] = {}
        self.in_flight = False
        self.gates: Any = lambda: True
        self.reject_raises = False
        self.launch_result: dict[str, Any] = {"ok": True, "request_id": "req-next"}
        self.rejects: list[tuple[str, str]] = []
        self.events: list[dict[str, Any]] = []
        self.wakes: list[tuple[str, str]] = []
        self.launches: list[dict[str, Any]] = []

    def arm(self, decision: str) -> None:
        record = {
            "schema_id": auto.SCHEMA_ID, "decision": decision, "cause": auto.REASON_CODE,
            "classification": "load_flake", "prior_auto_returns": 0, "signature": _SIG,
            "adapter_id": "claude_cli", "model": "claude-opus-5-5", "manager_feedback_carried": False,
            "reason": f"validation_auto_rework signature={_SIG} auto_return=1\nfix it",
        }
        self.card = {
            "task_id": _TASK, "runner": "claude", "topic": "t", "worker_status": "review",
            "terminal_substatus": "validation_failed",
            "terminal_review": {"evidence": {"request_id": _REQ, "validation_auto_rework": record}},
        }

    def manager(self) -> Any:
        def launch(**kwargs: Any) -> dict[str, Any]:
            self.launches.append(kwargs)
            return dict(self.launch_result)

        return SimpleNamespace(repo=self.repo, launch=launch)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Engine:
    state = _Engine(tmp_path)

    def reject(
        manager: Any, task_id: str, reason: str, request_id: str, *, failure_category: str = ""
    ) -> dict[str, Any]:
        if state.reject_raises:
            raise RuntimeError("reject crashed")
        state.rejects.append((request_id, failure_category))
        state.card.update(worker_status="unclaimed", terminal_substatus="", terminal_review=None)
        return {"ok": True}

    def enqueue(repo: Any, task_id: str, card: Any, substatus: str, request_id: str) -> bool:
        state.wakes.append((substatus, request_id))
        return True

    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: state.card)
    monkeypatch.setattr(auto, "_manager_accept_in_flight", lambda repo, request_id, task_id: state.in_flight)
    monkeypatch.setattr(auto, "_reject_pinned", reject)
    monkeypatch.setattr(auto, "_enqueue_wake", enqueue)
    monkeypatch.setattr(auto, "_launch_gates_open", lambda: state.gates())
    monkeypatch.setattr(auto, "record_decline", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        auto, "_record_event", lambda repo, task_id, payload, event=auto.EVENT: state.events.append(dict(payload))
    )
    monkeypatch.setattr(
        auto, "_base_triage", lambda repo, card, record: (auto._unrunnable_triage("audit"), {"failing": []})
    )
    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {"succeeded": True})
    return state


def test_control_a_returned_launch_failure_wakes_the_pending_card(engine: _Engine) -> None:
    engine.arm(auto.DECISION_AUTO_RETURN)
    engine.launch_result = {"ok": False, "blocked_reason": "no_slot"}
    receipt = auto.after_finalize(engine.manager(), _EVENT)
    assert receipt is not None and receipt["state"] == "relaunch_failed"
    assert engine.wakes == [("launch_failed", _REQ)]


def test_control_a_crash_before_the_reject_wakes_the_review_card(engine: _Engine) -> None:
    engine.arm(auto.DECISION_AUTO_RETURN)
    engine.reject_raises = True
    receipt = auto.after_finalize(engine.manager(), _EVENT)
    assert receipt is not None and receipt["state"] == "failed"
    assert engine.wakes == [("validation_failed", _REQ)]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_auto_rework.py:2528 _record_failed_return wakes only through "
        "_wake_manager, which fires for a card still in review (:1495); after_finalize (:2556) also lands "
        "there when _return_to_worker crashed after the reject committed (:2419-2440), where the card is "
        "pending and only _wake_relaunch_failed (:1520) can wake it, as _wake_amend_failed (:1893) already "
        "combines. The card stays pending: no relaunch, no owed marker, no wake. "
        "Callers: after_finalize :2555 (finalizer) and drain_planned_return :2704."
    ),
)
def test_a_crash_after_the_committed_reject_wakes_the_pending_card(engine: _Engine) -> None:
    engine.arm(auto.DECISION_AUTO_RETURN)

    def broken_gate_probe() -> bool:
        raise OSError("launch gate registry unreadable")

    engine.gates = broken_gate_probe
    receipt = auto.after_finalize(engine.manager(), _EVENT)
    assert engine.rejects == [(_REQ, "")]  # the reject committed: the card is pending now
    assert receipt is not None and receipt["state"] == "failed"
    assert ("launch_failed", _REQ) in engine.wakes


# --- 3. the replay branch skips the in-flight manager accept guard ----------------------------------


def test_control_b_auto_return_defers_to_an_in_flight_accept(engine: _Engine) -> None:
    engine.arm(auto.DECISION_AUTO_RETURN)
    engine.in_flight = True
    receipt = auto._execute(engine.manager(), _EVENT)
    assert receipt is not None and receipt["state"] == auto.DEFERRED_MANAGER_ACCEPT_IN_FLIGHT
    assert engine.rejects == []


def test_control_b_replay_starts_when_no_accept_is_in_flight(engine: _Engine) -> None:
    engine.arm(auto.DECISION_LOAD_FLAKE_REPLAY)
    receipt = auto._execute(engine.manager(), _EVENT)
    assert receipt is not None and receipt["state"] == "load_flake_replay_started"
    assert engine.rejects == [(_REQ, auto.LOAD_FLAKE_REJECT_CATEGORY)]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_auto_rework.py:2370 _execute sends load-flake and "
        "base_red_or_flake replays to _replay_load_flake (:1955) before the NF-2026-02944 in-flight-accept "
        "check that only _return_to_worker makes (:2414): the pinned reject and the replay start are "
        "attempted while the manager's accept of the same request runs, so the manager's decision no longer "
        "wins (a core refusal there is reported as reject_failed plus a manager wake, not as the deferred "
        "receipt). Caller: after_finalize :2555."
    ),
)
def test_a_replay_defers_to_an_in_flight_manager_accept(engine: _Engine) -> None:
    engine.arm(auto.DECISION_LOAD_FLAKE_REPLAY)
    engine.in_flight = True
    receipt = auto._execute(engine.manager(), _EVENT)
    assert receipt is not None and receipt["state"] == auto.DEFERRED_MANAGER_ACCEPT_IN_FLIGHT
    assert engine.rejects == []


# --- 4. the base-triage packet misses the persisted host-stage step ---------------------------------


def _failed_host_result() -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "state": "failed",
        "host_commands": [{
            "argv": ["/abs/" + _BUILD_ARGV[0], *_BUILD_ARGV[1:]],
            "declared_argv": list(_BUILD_ARGV),
            "returncode": 2, "timed_out": False, "duration_seconds": 4.5,
            "stdout_tail": "[1/3] Building CXX object foo.o\n",
            "stderr_tail": "src/native/foo.cpp:12:5: error: 'bar' was not declared\n",
            "output_tail": "",
        }],
    }


def _red_row_evidence() -> dict[str, Any]:
    row = {"declared_command": _CMD, "command": _CMD, "returncode": 1, "stdout_tail": _RED_TAIL, "stderr_tail": ""}
    return {"request_id": _REQ, "validation": [row]}


@pytest.fixture
def host_stage_on_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stage result exists only as the request's persisted file, as when the finalizer did not copy it."""
    monkeypatch.setattr(host_validation_stage, "read_result", lambda repo_root, request_id: _failed_host_result())
    monkeypatch.setattr(
        vbt, "triage",
        lambda repo, **kwargs: {"outcome": vbt.BASE_UNRUNNABLE, "reason": "audit", "commands": []},
    )


def _failing_commands_of_base_triage(tmp_path: Path, evidence: dict[str, Any]) -> list[str]:
    card = {"task_id": _TASK, "terminal_review": {"evidence": evidence}}
    _triage, packet = auto._base_triage(tmp_path, card, {"adapter_id": "claude_cli"})
    return [entry["command"] for entry in packet["failing"]]


def test_control_c_the_packet_lists_a_host_step_copied_into_the_evidence(
    host_stage_on_disk: None, tmp_path: Path
) -> None:
    evidence = {**_red_row_evidence(), vfp.HOST_STAGE_EVIDENCE_KEY: _failed_host_result()}
    assert _failing_commands_of_base_triage(tmp_path, evidence) == [_CMD, " ".join(_BUILD_ARGV)]


def test_control_c_the_plan_time_packet_reads_the_persisted_stage_result(
    host_stage_on_disk: None, tmp_path: Path
) -> None:
    packet = vfp.packet_from_evidence(
        task_id=_TASK, request_id=_REQ, evidence=_red_row_evidence(), roles=None, repo_root=tmp_path
    )
    assert [entry["command"] for entry in packet["failing"]] == [_CMD, " ".join(_BUILD_ARGV)]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium src/aiworkhub/validation_auto_rework.py:1675 _base_triage builds its packet without "
        "repo_root (_decide passes it at :897), so a failed host-stage step kept only in the request's "
        "persisted stage result is missing from receipt['failing_commands'] (:2380); "
        "replay_base_red_commands (:1746; callers core.py:6134, core.py:6753, process_launcher.py:5172) "
        "then reports all-base-red for a card whose build step the candidate broke. "
        "Caller: after_finalize -> _execute :2378."
    ),
)
def test_base_triage_packet_lists_a_host_step_kept_only_in_the_persisted_result(
    host_stage_on_disk: None, tmp_path: Path
) -> None:
    assert _failing_commands_of_base_triage(tmp_path, _red_row_evidence()) == [_CMD, " ".join(_BUILD_ARGV)]


# --- 5. the same card is read again inside one plan -------------------------------------------------


def _declared_failure_evidence() -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "validation": [{"declared_command": _CMD, "returncode": 1, "stdout_tail": _RED_TAIL, "stderr_tail": ""}],
    }


def test_control_d_a_declared_failure_reads_the_card_once_and_a_gate_replay_is_planned(
    gate_probes: dict[str, Any], tmp_path: Path
) -> None:
    keys = auto.plan(tmp_path, _METADATA, "validation_failed", "validation_failed:x", _declared_failure_evidence())
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN
    assert gate_probes["get_task"] == 1
    # The gate setup reaches the replay decision, so the extra read below is the one the plan makes.
    gate_probes["canonical"] = True
    keys = auto.plan(tmp_path, _METADATA, "validation_failed", "validation_failed:x", _gate_evidence("c" * 40))
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_BASE_RED_OR_FLAKE


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/validation_auto_rework.py:1280 _gate_flake_record reads the card from the "
        "task store again (also :1154 in _with_isolated_rerun) although _decide already holds it (:889): "
        "one extra sqlite open and card JSON decode per gate-only plan, on the finalizer's critical path. "
        "Caller: process_launcher.py:10995 plan."
    ),
)
def test_a_gate_only_plan_reads_the_card_once(gate_probes: dict[str, Any], tmp_path: Path) -> None:
    gate_probes["canonical"] = True
    auto.plan(tmp_path, _METADATA, "validation_failed", "validation_failed:x", _gate_evidence("c" * 40))
    assert gate_probes["get_task"] == 1


# --- 6. the base-run cache is pruned once per entry -------------------------------------------------


def _install_base_run(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"prune": 0}
    real_prune = vbt._prune

    def counting_prune(directory: Path, now: float) -> None:
        counts["prune"] += 1
        real_prune(directory, now)

    def run_base(repo: Any, card: Any, adapter_id: str, base_oid: str, commands: Any) -> list[dict[str, Any]]:
        return [
            {"declared_command": command, "returncode": 1, "stdout_tail": "boom\n", "stderr_tail": ""}
            for command in commands
        ]

    monkeypatch.setattr(vbt, "_prune", counting_prune)
    monkeypatch.setattr(vbt, "base_tree", lambda repo, base_oid: "a" * 40)
    monkeypatch.setattr(vbt, "run_base", run_base)
    return counts


def _triage_commands(repo: Path, commands: list[str]) -> dict[str, Any]:
    return vbt.triage(
        repo, card={}, base_oid="b" * 40, adapter_id="claude_cli", commands=commands, candidate_rows={}
    )


def test_control_e_one_command_prunes_once_and_each_command_gets_its_cache_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    counts = _install_base_run(monkeypatch)
    _triage_commands(tmp_path, ["python -m pytest -q tests/test_a.py"])
    assert counts["prune"] == 1
    _triage_commands(tmp_path, ["python -m pytest -q tests/test_b.py", "python -m pytest -q tests/test_c.py"])
    assert len(list(vbt.cache_dir(tmp_path).glob("*.json"))) == 3


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low src/aiworkhub/validation_base_triage.py:184 _cache_write prunes (a glob plus a read of "
        "up to 256 entries) after every entry, and triage writes one entry per pending command "
        "(:516-527): k failing commands cost k full scans of the cache where one is enough. "
        "Caller: validation_auto_rework._base_triage :1695."
    ),
)
def test_triage_prunes_the_cache_once_per_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    counts = _install_base_run(monkeypatch)
    _triage_commands(tmp_path, [f"python -m pytest -q tests/test_{name}.py" for name in "abc"])
    assert counts["prune"] == 1
