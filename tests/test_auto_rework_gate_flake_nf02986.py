"""NF-2026-02986: a gate failure in a test file the candidate did not touch is replayed, not returned.

A red blocking quality-gate check (``extension-regression`` runs run-all.js, which
names the first failing file) used to auto-return a correct candidate to its
worker. Now the failing file is read off the gate check: when the candidate did
not change it AND canonical changed it since the candidate's base (or it passes
alone on the candidate tree), the card takes the provider-free validation-only
replay as ``base_red_or_flake``; anything else keeps today's auto-return.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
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
    validation_failed_packet as vfp,
    validation_replay_policy as policy,
)
from aiworkhub.worker_workspace import ValidationEnvironmentBlocked, ValidationRunError  # noqa: E402

_TASK = "TASK_NF02986"
_REQ = "req-nf02986-0001"
_CMD = "python -m pytest -q tests/test_activity_journal.py"
_NAME = "stable-mcp-launcher-hot-swap.test.js"
_FILE = f"vscode-extension/test/{_NAME}"
_OWN = "src/aiworkhub/activity_journal.py"
_BASE = "0123456789abcdef0123456789abcdef01234567"
_GATE_CMD = ["npm", "--prefix", "vscode-extension", "test"]
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
             "model": "claude-opus-5-5"}
_EVENT = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ}


def _summary(name: str = _NAME) -> str:
    return (
        f"[run-all] start a-first.test.js\n[run-all] done a-first.test.js 120ms\n"
        f"[run-all] start {name}\nAssertionError: generation did not move\n"
        f"[run-all] done {name} 4100ms\n{name} failed with exit code 1\n"
    )


def _gate(summary: str | None = None, command: Any = None) -> dict[str, Any]:
    return {
        "passed": False,
        "blocking_checks": ["extension-regression"],
        "checks": [{
            "check_id": "extension-regression",
            "status": "failed",
            "command": list(_GATE_CMD) if command is None else command,
            "summary": _summary() if summary is None else summary,
        }],
    }


def _evidence(root: Path, *, changed: dict[str, str] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "validation": [{"declared_command": _CMD, "returncode": 0, "stdout_tail": "5 passed"}],
        "quality_gate": _gate(),
        "changed_path_hashes": {_OWN: "a" * 64} if changed is None else changed,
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
def probes(monkeypatch: pytest.MonkeyPatch, card: dict, history: list) -> dict[str, Any]:
    """The two new judgements, recorded; a replay entry exists as in a server process."""
    state: dict[str, Any] = {"canonical": True, "isolated": None, "canonical_calls": [], "isolated_calls": []}

    def canonical(repo: Any, base_oid: str, path: str) -> bool | None:
        state["canonical_calls"].append((base_oid, path))
        return state["canonical"]

    def isolated(card_: Any, metadata: Any, evidence: Any, path: str) -> bool | None:
        state["isolated_calls"].append(path)
        return state["isolated"]

    monkeypatch.setattr(vbt, "canonical_changed_since", canonical)
    monkeypatch.setattr(vbt, "isolated_file_rerun", isolated)
    # The base is unknown here (never a git run in these tests); the NF-2026-03160 tests below set it.
    monkeypatch.setattr(vbt, "gate_file_red_on_base", lambda *args: None)
    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {"succeeded": True})
    return state


def _plan(root: Path, evidence: dict[str, Any], **metadata: Any) -> dict[str, Any]:
    return auto.plan(root, {**_METADATA, **metadata}, "validation_failed", "validation_failed:x", evidence)


def _today(monkeypatch: pytest.MonkeyPatch, root: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    """Today's record: the same plan with the gate-flake step switched off."""
    with monkeypatch.context() as patch:
        patch.setattr(auto, "_with_gate_flake", lambda repo, meta, ev, record, events: record)
        return _plan(root, evidence)


def _assert_today(
    monkeypatch: pytest.MonkeyPatch, root: Path, evidence: dict[str, Any], *, judged: bool = False
) -> dict[str, Any]:
    """The decision is today's. ``judged`` (a gate file was judged and found unproven) allows exactly
    the new ``gate_flake`` key and a ``reason`` that only gained a tail; every other field is compared."""
    keys = _plan(root, evidence)
    today = _today(monkeypatch, root, evidence)
    record = dict(keys["validation_auto_rework"])
    expected = dict(today["validation_auto_rework"])
    if judged:
        assert record.pop("gate_flake")["verdicts"]
        assert record.pop("reason").startswith(expected.pop("reason"))
    else:
        assert "gate_flake" not in record
    assert json.dumps({**keys, "validation_auto_rework": record}, sort_keys=True) == json.dumps(
        {**today, "validation_auto_rework": expected}, sort_keys=True
    )
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN
    return keys["validation_auto_rework"]


class _Manager:
    def __init__(self, root: Path) -> None:
        self.repo = root
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch, history: list, probes: dict) -> dict[str, Any]:
    calls: dict[str, Any] = {"rejects": [], "replays": [], "events": [], "wakes": [], "triage": []}

    def reject(manager: Any, task_id: str, reason: str, request_id: str, *, failure_category: str = "") -> Any:
        calls["rejects"].append((task_id, request_id, failure_category))
        history.append({"reason": reason, "to": "pending", "failure_category": failure_category})
        return {"ok": True}

    def replay(task_id: str, category: str) -> dict[str, Any]:
        calls["replays"].append((task_id, category))
        return {"succeeded": True, "request_id": "req-replay"}

    monkeypatch.setattr(auto, "_reject_pinned", reject)
    monkeypatch.setattr(auto, "load_flake_replay_entry", replay)
    monkeypatch.setattr(auto, "_record_event", lambda repo, task_id, payload: calls["events"].append(payload))
    monkeypatch.setattr(auto, "_wake_manager", lambda *a: calls["wakes"].append("review") or False)
    monkeypatch.setattr(auto, "_wake_relaunch_failed", lambda *a: calls["wakes"].append("pending") or True)
    monkeypatch.setattr(auto, "_base_triage", lambda *a: calls["triage"].append(a) or ({}, {}))
    return calls


def _finalize(card: dict[str, Any], root: Path, evidence: dict[str, Any], **metadata: Any) -> Any:
    evidence.update(_plan(root, evidence, **metadata))
    card.update(worker_status="review", terminal_substatus="validation_failed",
                terminal_review={"evidence": evidence})
    manager = _Manager(root)
    receipt = auto.after_finalize(manager, _EVENT)
    assert manager.launches == []  # never a worker relaunch
    return receipt


# --- acceptance 1: untouched file changed in canonical -> validation-only replay ---


def test_an_untouched_file_changed_in_canonical_is_base_red_or_flake(
    probes: dict, tmp_path: Path
) -> None:
    keys = _plan(tmp_path, _evidence(tmp_path))
    record = keys["validation_auto_rework"]
    assert record["decision"] == record["cause"] == record["classification"] == "base_red_or_flake"
    assert record["failure_category"] == "validation_environment"
    assert record["held_cause"] == auto.REASON_CODE
    assert record["gate_flake"]["files"] == [_FILE]
    assert record["gate_flake"]["verdicts"][0]["reason"] == policy.GATE_FLAKE_CANONICAL_CHANGED
    assert probes["canonical_calls"] == [(_BASE, _FILE)]
    assert probes["isolated_calls"] == []  # the canonical change alone decides
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}
    # The replay is recorded the load-flake way: spent, and never manager feedback.
    assert auto.auto_return_signatures([{"reason": record["reason"]}]) == []
    assert auto._manager_feedback([{"reason": record["reason"]}]) == ""


def test_the_replay_rejects_as_environment_and_never_relaunches(
    card: dict, execution: dict, tmp_path: Path
) -> None:
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "load_flake_replay_started"
    assert receipt["classification"] == "base_red_or_flake"
    assert execution["rejects"] == [(_TASK, _REQ, "validation_environment")]
    assert execution["replays"] == [(_TASK, "validation_environment")]
    assert execution["triage"] == [] and execution["wakes"] == []
    assert auto.LOAD_FLAKE_REJECT_CATEGORY in policy.CAPPED_CATEGORIES


# --- acceptance 2: no canonical change, but green alone -> the same replay ---


@pytest.mark.parametrize("canonical", [False, None])
def test_an_untouched_file_green_alone_takes_the_replay(
    probes: dict, tmp_path: Path, canonical: bool | None
) -> None:
    probes.update(canonical=canonical, isolated=True)
    record = _plan(tmp_path, _evidence(tmp_path))["validation_auto_rework"]
    assert record["decision"] == "base_red_or_flake"
    assert record["gate_flake"]["verdicts"][0]["reason"] == policy.GATE_FLAKE_ISOLATED_PASSED
    assert probes["isolated_calls"] == [_FILE]


@pytest.mark.parametrize("isolated", [False, None])
def test_unproven_untouched_file_keeps_todays_auto_return(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path, isolated: bool | None
) -> None:
    probes.update(canonical=False, isolated=isolated)
    _assert_today(monkeypatch, tmp_path, _evidence(tmp_path), judged=True)
    assert probes["isolated_calls"]  # it was asked, and unknown/red is no flake


# --- acceptance 3: the candidate's own file, or no file named -> exactly today ---


@pytest.mark.parametrize("evidence_change", [
    {"changed_path_hashes": {_OWN: "a" * 64, _FILE: "b" * 64}},
    {"changed_path_hashes": {}},
    {"changed_path_hashes": None},
    {"quality_gate": _gate(summary="npm ERR! Test failed. See above for more details.\n")},
    {"quality_gate": _gate(summary="[run-all] start x.test.js\n")},
    {"quality_gate": _gate(command=["npm", "test"])},
    {"quality_gate": _gate(command=["npm", "--prefix", "../outside", "test"])},
])
def test_own_file_or_unnamed_file_auto_returns_as_today(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path, evidence_change: dict
) -> None:
    evidence = {**_evidence(tmp_path), **evidence_change}
    _assert_today(monkeypatch, tmp_path, evidence)
    assert probes["canonical_calls"] == [] and probes["isolated_calls"] == []


def test_a_second_blocker_naming_no_file_fails_closed(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    gate = _gate()
    gate["blocking_checks"].append("lint:ruff")
    gate["checks"].append({"check_id": "lint:ruff", "status": "failed", "summary": "E501 line too long"})
    _assert_today(monkeypatch, tmp_path, {**_evidence(tmp_path), "quality_gate": gate})
    assert probes["canonical_calls"] == []


# --- several named files: each is judged by the same loops, one replay for all ---

_OTHER = "other.test.js"
_OTHER_FILE = f"vscode-extension/test/{_OTHER}"


def _named(root: Path, *names: str, **extra: Any) -> dict[str, Any]:
    summary = "".join(_summary(name) for name in names)
    return {**_evidence(root, **extra), "quality_gate": _gate(summary=summary)}


def test_two_untouched_files_both_green_alone_become_one_replay(probes: dict, tmp_path: Path) -> None:
    probes.update(canonical=False, isolated=True)
    record = _plan(tmp_path, _named(tmp_path, _NAME, _OTHER))["validation_auto_rework"]
    assert record["decision"] == "base_red_or_flake"
    assert record["gate_flake"]["files"] == [_OTHER_FILE, _FILE]  # sorted
    assert [entry["file"] for entry in record["gate_flake"]["verdicts"]] == [_OTHER_FILE, _FILE]
    assert probes["isolated_calls"] == [_OTHER_FILE, _FILE]


def test_two_untouched_files_changed_in_canonical_become_one_replay(probes: dict, tmp_path: Path) -> None:
    record = _plan(tmp_path, _named(tmp_path, _NAME, _OTHER))["validation_auto_rework"]
    assert record["decision"] == "base_red_or_flake"
    assert [entry["reason"] for entry in record["gate_flake"]["verdicts"]] == [policy.GATE_FLAKE_CANONICAL_CHANGED] * 2
    assert probes["isolated_calls"] == []


def test_one_of_two_files_being_the_candidates_own_keeps_the_auto_return(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    evidence = _named(tmp_path, _NAME, _OTHER, changed={_OWN: "a" * 64, _OTHER_FILE: "b" * 64})
    _assert_today(monkeypatch, tmp_path, evidence)
    assert probes["canonical_calls"] == [] and probes["isolated_calls"] == []


def test_one_of_two_files_staying_red_alone_keeps_the_auto_return(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    probes.update(canonical=False)
    monkeypatch.setattr(vbt, "isolated_file_rerun", lambda card_, metadata, evidence, path: path != _FILE)
    _assert_today(monkeypatch, tmp_path, _named(tmp_path, _NAME, _OTHER), judged=True)


def test_five_files_are_judged_and_six_keep_the_auto_return_without_any_rerun(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    names = [f"f{index}.test.js" for index in range(6)]
    probes.update(canonical=False, isolated=True)
    five = _plan(tmp_path, _named(tmp_path, *names[:5]))["validation_auto_rework"]
    assert five["decision"] == "base_red_or_flake"
    assert len(five["gate_flake"]["files"]) == auto.GATE_FLAKE_MAX_FILES == 5
    probes["canonical_calls"].clear()
    probes["isolated_calls"].clear()
    _assert_today(monkeypatch, tmp_path, _named(tmp_path, *names))
    assert probes["canonical_calls"] == [] and probes["isolated_calls"] == []


def test_a_candidate_whose_replay_could_not_start_keeps_the_auto_return(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    _assert_today(monkeypatch, tmp_path, {**_evidence(tmp_path), "rework_delta": {"sealed": False}})
    assert probes["canonical_calls"] == []


# --- the replay red again wakes the manager; no second replay, no relaunch ---


def test_a_red_replay_is_held_for_the_manager(probes: dict, tmp_path: Path) -> None:
    keys = _plan(tmp_path, _evidence(tmp_path), execution_mode="validation_only_replay")
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_FLAKE_REPLAY_RED_HOLD)
    assert "manager_callback_deferred" not in keys
    assert probes["canonical_calls"] == [] and probes["isolated_calls"] == []


def test_a_spent_replay_for_the_same_candidate_is_held(
    card: dict, execution: dict, history: list, tmp_path: Path
) -> None:
    _finalize(card, tmp_path, _evidence(tmp_path))
    again = _evidence(tmp_path)
    assert _finalize(card, tmp_path, again) is None
    assert again["validation_auto_rework"]["cause"] == auto.GATE_FLAKE_REPLAY_RED_HOLD
    assert len(execution["replays"]) == 1


def test_a_red_replay_of_the_candidates_own_file_still_auto_returns(
    monkeypatch: pytest.MonkeyPatch, probes: dict, tmp_path: Path
) -> None:
    evidence = _evidence(tmp_path, changed={_OWN: "a" * 64, _FILE: "b" * 64})
    keys = _plan(tmp_path, evidence, execution_mode="validation_only_replay")
    assert keys["validation_auto_rework"]["decision"] == auto.DECISION_AUTO_RETURN


# --- _base_triage never base-runs a whole quality-gate command ---


def test_base_triage_skips_gate_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    packet = {"failing": [
        {"command": _CMD},
        {"command": "npm --prefix vscode-extension test", "source": "quality_gate"},
        {"command": "quality_gate:extension-regression"},
        {"command": "cmake --build build", "source": vfp.HOST_STAGE_SOURCE},
    ]}
    monkeypatch.setattr(vfp, "packet_from_evidence", lambda **kwargs: packet)
    monkeypatch.setattr(vbt, "triage", lambda repo, **kw: seen.append(list(kw["commands"])) or {
        "outcome": vbt.BASE_UNRUNNABLE, "reason": "x"})
    auto._base_triage(Path("."), {"task_id": _TASK, "terminal_review": {"evidence": {}}}, {"adapter_id": "a"})
    assert seen == [[_CMD]]


# --- the helpers ---


@pytest.mark.parametrize(("summary", "expected"), [
    (_summary(), [_FILE]),
    # run-all repeats every failure line in one closing block: still one file.
    (_summary() + f"{_NAME} failed with exit code 1\n", [_FILE]),
    (f"{_NAME} timed out after 300000ms\n", [_FILE]),
    (f"{_NAME} could not run in isolation: EBUSY\n", [_FILE]),
    (f"Failed to start {_NAME}: spawn ENOENT\n", [_FILE]),
    (_summary("zeta.test.js") + _summary("alpha.test.js"),
     ["vscode-extension/test/alpha.test.js", "vscode-extension/test/zeta.test.js"]),
    ("../evil.test.js failed with exit code 1\n", []),
    ("sub/dir.test.js failed with exit code 1\n", []),
    ("", []),
])
def test_gate_failing_test_files_reads_run_all_fail_lines(summary: str, expected: list[str]) -> None:
    row = {"check_id": "extension-regression", "command": list(_GATE_CMD), "summary": summary}
    assert vbt.gate_failing_test_files(row) == expected
    assert vbt.gate_failing_test_files({**row, "command": "npm --prefix=vscode-extension test"}) == expected
    assert vbt.gate_failing_test_files("not a row") == []


@pytest.mark.parametrize("prefix", ["--require=x", "-x", "a.js b", "a;b", "a'b"])
def test_gate_failing_test_files_refuse_an_unsafe_prefix_dir(prefix: str) -> None:
    # The directory is spliced into `node <dir>/test/<file>`: never an option or a split token.
    row = {"check_id": "extension-regression", "command": ["npm", "--prefix", prefix, "test"], "summary": _summary()}
    assert vbt.gate_failing_test_files(row) == []


def test_gate_flake_verdict_never_treats_unknown_as_yes() -> None:
    assert policy.gate_flake_verdict(_FILE, [_OWN], None, None) == (False, policy.GATE_FLAKE_UNPROVEN)
    assert policy.gate_flake_verdict(_FILE, [_OWN], False, False)[0] is False
    assert policy.gate_flake_verdict(_FILE, [_OWN, _FILE], True, True)[1] == policy.GATE_FLAKE_FILE_CHANGED_BY_CANDIDATE
    assert policy.gate_flake_verdict("", [_OWN], True, True)[1] == policy.GATE_FLAKE_NO_FILE
    assert policy.gate_flake_verdict(_FILE, [], True, True)[1] == policy.GATE_FLAKE_CHANGED_PATHS_UNKNOWN
    assert policy.gate_flake_verdict(_FILE, [_OWN], True, None) == (True, policy.GATE_FLAKE_CANONICAL_CHANGED)
    assert policy.gate_flake_verdict(_FILE, [_OWN], None, True) == (True, policy.GATE_FLAKE_ISOLATED_PASSED)


@pytest.mark.parametrize(("outcome", "expected"), [
    (0, False),
    (1, True),
    (128, None),
    (subprocess.TimeoutExpired(["git"], 60), None),
    (OSError("git missing"), None),
])
def test_canonical_changed_since_reads_git_diff_quiet(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: Any, expected: bool | None
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append((list(argv), kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(argv, outcome, "", "")

    monkeypatch.setattr(vbt.subprocess, "run", fake_run)
    assert vbt.canonical_changed_since(tmp_path, _BASE, _FILE) is expected
    ((argv, kwargs),) = calls
    assert argv == ["git", "-C", str(tmp_path), "diff", "--quiet", _BASE, "HEAD", "--", _FILE]
    assert kwargs["timeout"] == vbt._GIT_TIMEOUT_SECONDS and kwargs["check"] is False


@pytest.mark.parametrize(("base_oid", "path"), [("not-an-oid!", _FILE), ("", _FILE), (_BASE, "")])
def test_canonical_changed_since_never_runs_git_on_bad_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_oid: str, path: str
) -> None:
    monkeypatch.setattr(vbt.subprocess, "run", lambda *a, **k: pytest.fail("git must not run"))
    assert vbt.canonical_changed_since(tmp_path, base_oid, path) is None


def test_a_real_gate_row_with_a_long_run_all_log_still_names_the_file() -> None:
    from aiworkhub import quality_evidence as qe

    lines = []
    for index in range(120):
        name = f"case-{index:03d}.test.js"
        lines += [f"[run-all] start {name}", f"ok {index} some assertion output", f"[run-all] done {name} 15ms"]
    log = "\n".join(lines) + "\n" + _summary("zz-" + _NAME)
    check = qe.EvidenceCheck(
        check_id="extension-regression", kind="test", status=qe.STATUS_FAILED,
        command=tuple(_GATE_CMD), summary=log,
    )
    row = check.to_dict()
    assert len(row["summary"]) < len(log)  # the stored summary really is cut
    assert vbt.gate_failing_test_files(row) == [f"vscode-extension/test/zz-{_NAME}"]


@dataclasses.dataclass(frozen=True)
class _Tree:
    repo: Path
    path: Path
    home: Path


class _Launcher:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.result: Any = [{"command": "x", "returncode": 0, "stdout_tail": "ok"}]
        self.runs: list[list[str]] = []
        self.cleanups: list[Path] = []

    def _validation_route_kwargs(self, metadata: Any) -> dict[str, Any]:
        return {"adapter_id": metadata["adapter_id"]}

    def create_combined_validation_workspace(self, source: Any, card: Any, paths: Any) -> Any:
        return _Tree(self.root, self.root / "combined", self.root / "home"), {}

    def _run_validations_with_toolchain_receipt(self, target: Any, commands: Any, authority: Any, **kw: Any) -> Any:
        self.runs.append(list(commands))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def cleanup_workspace(self, repo: Path, path: Path, home: Path, **_kwargs: object) -> None:
        self.cleanups.append(path)


@pytest.mark.parametrize(("result", "expected"), [
    ([{"command": "x", "returncode": 0, "stdout_tail": "ok"}], True),
    (ValidationRunError("validation_failed", [{"command": "x", "returncode": 1}]), False),
    (ValidationEnvironmentBlocked("blocked", [{"command": "x", "returncode": 1}], restriction="spawn"), None),
    ([{"command": "x", "returncode": 0, "timed_out": True}], None),
    (OSError("sandbox died"), None),
])
def test_isolated_file_rerun_runs_just_that_file_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, result: Any, expected: bool | None
) -> None:
    fake = _Launcher(tmp_path)
    fake.result = result
    monkeypatch.setattr(vbt, "_process_launcher", lambda: fake)
    evidence = _evidence(tmp_path)
    assert vbt.isolated_file_rerun({"task_id": _TASK}, _METADATA, evidence, _FILE) is expected
    assert fake.runs == [[f"node {_FILE}"]]
    assert fake.cleanups == [tmp_path / "combined"]


def test_isolated_file_rerun_needs_a_candidate_identity(tmp_path: Path) -> None:
    evidence = _evidence(tmp_path)
    evidence.pop("workspace")
    assert vbt.isolated_file_rerun({}, _METADATA, evidence, _FILE) is None
    assert vbt.isolated_file_rerun({}, _METADATA, _evidence(tmp_path), "tests/test_x.py") is None


# --- NF-2026-03160: a file red alone on the candidate AND red on the base is held, not returned ---

_RED_TEXT = "AssertionError: generation did not move"
_RED_ROW = {"command": f"node {_FILE}", "returncode": 1, "stdout_tail": _RED_TEXT}
_GREEN_ROW = {"command": f"node {_FILE}", "returncode": 0, "stdout_tail": "ok"}


@pytest.fixture
def base_probes(monkeypatch: pytest.MonkeyPatch, card: dict, history: list) -> dict[str, Any]:
    """Isolated rows and base verdicts per file, with every call recorded; the real rerun wrapper runs."""
    state: dict[str, Any] = {"rows": {}, "red": {}, "row_calls": [], "base_calls": []}

    def row(card_: Any, metadata: Any, evidence: Any, path: str) -> dict[str, Any] | None:
        state["row_calls"].append(path)
        return state["rows"].get(path)

    def red(repo: Any, card_: Any, base_oid: str, adapter_id: str, path: str, candidate_row: Any) -> bool | None:
        state["base_calls"].append((base_oid, adapter_id, path, candidate_row))
        return state["red"].get(path)

    monkeypatch.setattr(vbt, "canonical_changed_since", lambda repo, base_oid, path: False)
    monkeypatch.setattr(vbt, "isolated_file_row", row)
    monkeypatch.setattr(vbt, "gate_file_red_on_base", red)
    monkeypatch.setattr(auto, "load_flake_replay_entry", lambda task_id, category: {"succeeded": True})
    return state


def _verdict(record: dict[str, Any], path: str) -> dict[str, Any]:
    return next(entry for entry in record["gate_flake"]["verdicts"] if entry["file"] == path)


def test_a_file_red_alone_and_red_on_base_is_held_for_the_manager(base_probes: dict, tmp_path: Path) -> None:
    base_probes["rows"][_FILE] = _RED_ROW
    base_probes["red"][_FILE] = True
    keys = _plan(tmp_path, _evidence(tmp_path))
    record = keys["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_RED_ON_BASE_HOLD)
    assert auto.GATE_RED_ON_BASE_HOLD == "gate_red_on_base"
    assert "manager_callback_deferred" not in keys
    entry = _verdict(record, _FILE)
    assert entry["red_on_base"] is True and entry["isolated_passed"] is False
    assert _RED_TEXT in entry["tail"]
    assert base_probes["base_calls"] == [(_BASE, "claude_cli", _FILE, _RED_ROW)]


@pytest.mark.parametrize("on_base", [False, None])
def test_a_file_red_alone_but_green_or_unknown_on_base_keeps_the_auto_return(
    monkeypatch: pytest.MonkeyPatch, base_probes: dict, tmp_path: Path, on_base: bool | None
) -> None:
    base_probes["rows"][_FILE] = _RED_ROW
    base_probes["red"][_FILE] = on_base
    keys = _plan(tmp_path, _evidence(tmp_path))
    record = keys["validation_auto_rework"]
    today = _today(monkeypatch, tmp_path, _evidence(tmp_path))["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "manager_callback_deferred" in keys
    assert _verdict(record, _FILE)["red_on_base"] is on_base
    reason = record["reason"]
    assert reason.splitlines()[0] == today["reason"].splitlines()[0]
    appended = f"{_FILE} failed when run alone:\n{_RED_TEXT}"  # the file's own output tail, after today's text
    assert appended in reason and appended not in today["reason"]
    assert len(reason.encode("utf-8")) <= auto.REASON_MAX_BYTES
    assert auto.auto_return_signatures([{"reason": reason}]) == auto.auto_return_signatures([{"reason": today["reason"]}])


def test_one_flake_and_one_red_on_base_are_held(base_probes: dict, tmp_path: Path) -> None:
    base_probes["rows"].update({_FILE: _RED_ROW, _OTHER_FILE: _GREEN_ROW})
    base_probes["red"][_FILE] = True
    record = _plan(tmp_path, _named(tmp_path, _NAME, _OTHER))["validation_auto_rework"]
    assert (record["decision"], record["cause"]) == (auto.DECISION_MANAGER, auto.GATE_RED_ON_BASE_HOLD)
    assert _verdict(record, _OTHER_FILE)["isolated_passed"] is True
    assert [call[2] for call in base_probes["base_calls"]] == [_FILE]  # the green file never asks the base


def test_one_flake_and_one_really_broken_file_auto_return_with_both_verdicts(
    base_probes: dict, tmp_path: Path
) -> None:
    base_probes["rows"].update({_FILE: _RED_ROW, _OTHER_FILE: _GREEN_ROW})
    base_probes["red"][_FILE] = False
    record = _plan(tmp_path, _named(tmp_path, _NAME, _OTHER))["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert [entry["file"] for entry in record["gate_flake"]["verdicts"]] == [_OTHER_FILE, _FILE]
    assert "tail" not in _verdict(record, _OTHER_FILE) and _RED_TEXT in _verdict(record, _FILE)["tail"]


def test_the_base_is_asked_only_for_a_file_whose_isolated_rerun_said_false(
    monkeypatch: pytest.MonkeyPatch, base_probes: dict, tmp_path: Path
) -> None:
    # canonical changed: the isolated rerun and the base are never asked.
    monkeypatch.setattr(vbt, "canonical_changed_since", lambda repo, base_oid, path: True)
    record = _plan(tmp_path, _evidence(tmp_path))["validation_auto_rework"]
    assert record["decision"] == "base_red_or_flake"
    assert base_probes["row_calls"] == [] and base_probes["base_calls"] == []
    monkeypatch.setattr(vbt, "canonical_changed_since", lambda repo, base_oid, path: False)
    # isolated green, then isolated unknown (no row): the base is not asked either.
    base_probes["rows"][_FILE] = _GREEN_ROW
    _plan(tmp_path, _evidence(tmp_path))
    base_probes["rows"].clear()
    _plan(tmp_path, _evidence(tmp_path))
    assert base_probes["row_calls"] == [_FILE, _FILE]
    assert base_probes["base_calls"] == []


def test_gate_file_red_on_base_maps_the_triage_outcome(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    outcomes = {"outcome": vbt.BASE_FAILED}

    def fake_triage(repo: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return dict(outcomes)

    monkeypatch.setattr(vbt, "triage", fake_triage)
    assert vbt.gate_file_red_on_base(tmp_path, {}, _BASE, "claude_cli", _FILE, _RED_ROW) is True
    assert seen[0]["commands"] == [f"node {_FILE}"]
    assert seen[0]["candidate_rows"] == {f"node {_FILE}": _RED_ROW}
    assert (seen[0]["base_oid"], seen[0]["adapter_id"]) == (_BASE, "claude_cli")
    outcomes["outcome"] = vbt.BASE_PASSED
    assert vbt.gate_file_red_on_base(tmp_path, {}, _BASE, "claude_cli", _FILE, _RED_ROW) is False
    outcomes["outcome"] = vbt.BASE_UNRUNNABLE
    assert vbt.gate_file_red_on_base(tmp_path, {}, _BASE, "claude_cli", _FILE, _RED_ROW) is None
