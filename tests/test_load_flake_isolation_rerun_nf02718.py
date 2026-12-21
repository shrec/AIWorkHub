"""NF-2026-02718: a red row whose failing tests pass alone is replayed once, not held."""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    launch_replay_guard,
    load_flake_rerun as flake,
    review_orchestrator,
    server,
    task_store,
    validation_auto_rework as auto,
    validation_base_triage as vbt,
    validation_failed_packet,
    validation_replay_policy,
)
from aiworkhub.finalize_retry_dispatch import FinalizationCancelled  # noqa: E402
from aiworkhub.worker_workspace import ValidationEnvironmentBlocked, ValidationRunError  # noqa: E402

_TASK = "TASK_FLAKE"
_REQ = "req-flake-0001"
_FILE = "tests/test_neighbour_module.py"
_NODES = [f"{_FILE}::test_a", f"{_FILE}::test_b[x-1]"]
_CMD = f"python -m pytest -q {_FILE}"
_METADATA = {"task_id": _TASK, "runner": "claude", "topic": "t", "adapter_id": "claude_cli",
             "model": "claude-opus-5-5"}
_EVENT = {"state": "validation_failed", "task_id": _TASK, "request_id": _REQ}


def _red_row(nodes: list[str], **extra: Any) -> dict[str, Any]:
    tail = "".join(f"FAILED {node} - AssertionError: slow\n" for node in nodes)
    tail += f"========== {len(nodes)} failed, 4 passed in 91.50s ==========\n"
    return {"declared_command": _CMD, "command": _CMD, "returncode": 1, "duration_seconds": 91.5,
            "stdout_tail": tail, "stderr_tail": "", **extra}


@dataclasses.dataclass(frozen=True)
class _Tree:
    repo: Path
    path: Path
    home: Path


class _Launcher:
    """The ``process_launcher`` names the isolated rerun uses, recorded."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.still_red: list[str] = []
        self.summary: str | None = None
        self.raises: BaseException | None = None
        self.trees: list[tuple] = []
        self.runs: list[tuple] = []
        self.cleanups: list[Path] = []

    def _validation_route_kwargs(self, metadata: Any) -> dict[str, Any]:
        return {"adapter_id": metadata["adapter_id"]}

    def create_combined_validation_workspace(self, source: Any, card: Any, paths: Any) -> Any:
        self.trees.append((source, dict(card), list(paths)))
        return _Tree(self.root, self.root / "combined", self.root / "combined_home"), {}

    def _run_validations_with_toolchain_receipt(
        self, target: Any, commands: Any, authority: Any, **kwargs: Any
    ) -> list[dict[str, Any]]:
        self.runs.append((target, list(commands), authority, kwargs))
        if self.raises is not None:
            raise self.raises
        if self.still_red:
            raise ValidationRunError("validation_failed", [_red_row(self.still_red)])
        return [{"command": commands[0], "returncode": 0, "stderr_tail": "",
                 "stdout_tail": self.summary or f"{len(_NODES)} passed in 0.40s\n"}]

    def cleanup_workspace(self, repo: Path, path: Path, home: Path) -> None:
        self.cleanups.append(path)


@pytest.fixture
def launcher(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Launcher:
    fake = _Launcher(tmp_path)
    monkeypatch.setattr(vbt, "_process_launcher", lambda: fake)
    return fake


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    current: dict[str, Any] = {"task_id": _TASK, "runner": "claude", "topic": "t",
                               "validation_roles": ["reproduction"], "allowed_writes": ["src/x.py"]}
    monkeypatch.setattr(launch_replay_guard, "counted_candidate_code_rejects", lambda evs, identity: [])
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: current)
    return current


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(auto, "_reject_history", lambda repo, task_id: list(events))
    return events


def _evidence(root: Path, *rows: dict[str, Any], digest: str = "a" * 64) -> dict[str, Any]:
    return {
        "request_id": _REQ,
        "validation": list(rows) or [_red_row(_NODES)],
        "changed_path_hashes": {"src/x.py": digest},
        "workspace": {"request_id": _REQ, "repo": str(root), "path": str(root / "wt"),
                      "home": str(root / "home"), "allowed_writes": ["src/x.py"],
                      "parent_baseline": {}},
        "rework_delta": {"sealed": True},
        "worker_mcp_gate": {"gated": True, "satisfied": True, "verification": {"ok": True}},
    }


def _plan(root: Path, evidence: dict[str, Any], **metadata: Any) -> dict[str, Any]:
    return auto.plan(root, {**_METADATA, **metadata}, "validation_failed", "validation_failed:x", evidence)


def _record(root: Path, evidence: dict[str, Any], **metadata: Any) -> dict[str, Any]:
    return _plan(root, evidence, **metadata)["validation_auto_rework"]


def _hold_without_rerun(monkeypatch: pytest.MonkeyPatch, root: Path, evidence: dict[str, Any]) -> dict[str, Any]:
    """Today's record: the same decision with the isolated rerun switched off."""
    with monkeypatch.context() as patch:
        patch.setattr(auto, "_with_isolated_rerun", lambda repo, meta, ev, record, events: record)
        return _record(root, evidence)


def _assert_hold_unchanged(
    monkeypatch: pytest.MonkeyPatch, root: Path, evidence: dict[str, Any], keys: dict[str, Any]
) -> dict[str, Any]:
    """The decision is today's, byte for byte, apart from ``isolated_rerun``."""
    record = dict(keys["validation_auto_rework"])
    rerun = record.pop("isolated_rerun")
    today = _hold_without_rerun(monkeypatch, root, evidence)
    assert json.dumps(record) == json.dumps(today)
    assert record["decision"] == auto.DECISION_MANAGER
    assert "manager_callback_deferred" not in keys
    return rerun


class _Manager:
    def __init__(self, root: Path) -> None:
        self.repo = root
        self.launches: list[dict[str, Any]] = []

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"ok": True, "request_id": "req-next"}


@pytest.fixture
def execution(monkeypatch: pytest.MonkeyPatch, history: list) -> dict[str, Any]:
    """Rejects (appended to the history, as the store does), replays, events and wakes."""
    calls: dict[str, Any] = {"rejects": [], "replays": [], "events": [], "wakes": [],
                             "reject": {"ok": True}, "replay": {"succeeded": True, "request_id": "req-replay"}}

    def reject(manager: Any, task_id: str, reason: str, request_id: str, *, failure_category: str = "") -> Any:
        calls["rejects"].append((task_id, request_id, failure_category))
        if calls["reject"]["ok"]:
            history.append({"reason": reason, "to": "pending", "failure_category": failure_category})
        return calls["reject"]

    def replay(task_id: str, category: str) -> dict[str, Any]:
        calls["replays"].append((task_id, category))
        if isinstance(calls["replay"], Exception):
            raise calls["replay"]
        return calls["replay"]

    monkeypatch.setattr(auto, "_reject_pinned", reject)
    monkeypatch.setattr(auto, "load_flake_replay_entry", replay)
    monkeypatch.setattr(auto, "_record_event", lambda repo, task_id, payload: calls["events"].append(payload))
    monkeypatch.setattr(auto, "_wake_manager", lambda *a: calls["wakes"].append("review") or False)
    monkeypatch.setattr(auto, "_wake_relaunch_failed", lambda *a: calls["wakes"].append("pending") or True)
    return calls


def _finalize(card: dict[str, Any], root: Path, evidence: dict[str, Any], **metadata: Any) -> Any:
    """One finalization: plan, store the terminal review, run the after-lock half."""
    evidence.update(_plan(root, evidence, **metadata))
    card.update(worker_status="review", terminal_substatus="validation_failed",
                terminal_review={"evidence": evidence})
    manager = _Manager(root)
    receipt = auto.after_finalize(manager, _EVENT)
    assert manager.launches == []  # never a provider relaunch
    return receipt


# --- acceptance 1: all green alone -> classified, recorded, replayed exactly once ---


def test_all_green_alone_is_a_load_flake_with_both_timings(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    evidence = _evidence(tmp_path)
    keys = _plan(tmp_path, evidence)
    record = keys["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_LOAD_FLAKE_REPLAY
    assert record["classification"] == record["cause"] == "load_sensitive_flake"
    assert record["held_cause"] == auto.OUT_OF_SCOPE_CAUSE
    rerun = record["isolated_rerun"]
    assert rerun["nodeids"] == _NODES
    assert rerun["original"] == [
        {"command": _CMD, "duration_seconds": 91.5, "finalization_neighbour": False}
    ]
    assert isinstance(rerun["duration_seconds"], float) and rerun["cached"] is False
    assert keys["manager_callback_deferred"] == {"reason": auto.REASON_CODE}
    packet = validation_failed_packet.packet_from_evidence(
        task_id=_TASK, request_id=_REQ, evidence={**evidence, **keys}, roles=None)
    assert packet["auto_rework_decision"] == "load_sensitive_flake"


def test_a_neighbour_row_is_classified_too(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    green = {"declared_command": "python -m pytest -q tests/test_x.py", "returncode": 0, "stdout_tail": "ok"}
    evidence = _evidence(tmp_path, green, _red_row(_NODES, finalization_neighbour=True))
    record = _record(tmp_path, evidence)
    assert record["decision"] == auto.DECISION_LOAD_FLAKE_REPLAY
    assert [row["finalization_neighbour"] for row in record["isolated_rerun"]["original"]] == [True]


def test_the_flake_starts_exactly_one_validation_only_replay(
    launcher: _Launcher, card: dict, execution: dict, tmp_path: Path
) -> None:
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "load_flake_replay_started"
    assert receipt["classification"] == "load_sensitive_flake"
    assert execution["rejects"] == [(_TASK, _REQ, "validation_environment")]
    assert execution["replays"] == [(_TASK, "validation_environment")]
    assert execution["wakes"] == [] and execution["events"] == [receipt]
    # The category is one the store caps per failure (REPEATED_REFUSAL).
    assert auto.LOAD_FLAKE_REJECT_CATEGORY in validation_replay_policy.CAPPED_CATEGORIES


# --- acceptance 2: still red, or nothing proven -> today's record ---


def test_a_node_still_red_alone_keeps_todays_decision(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, execution: dict, tmp_path: Path
) -> None:
    launcher.still_red = [_NODES[1]]
    evidence = _evidence(tmp_path)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["outcome"] == flake.ISOLATED_FAILED
    assert _finalize(card, tmp_path, evidence) is None
    assert execution["rejects"] == [] and execution["replays"] == []


def test_an_auto_return_is_untouched_and_never_reruns(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    card["allowed_writes"] = ["src/x.py", _FILE]
    record = _record(tmp_path, _evidence(tmp_path))
    assert record["decision"] == auto.DECISION_AUTO_RETURN
    assert "isolated_rerun" not in record and launcher.runs == []


def test_an_isolated_run_that_skips_is_not_a_pass(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    launcher.summary = "1 passed, 1 skipped in 0.40s\n"
    evidence = _evidence(tmp_path)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert (rerun["outcome"], rerun["reason"]) == (flake.NOT_RUN, "nodes_not_all_passed")


@pytest.mark.parametrize("error", [
    OSError("sandbox died"),
    ValidationEnvironmentBlocked("blocked", [_red_row(_NODES)], restriction="spawn"),
])
def test_a_run_without_a_verdict_is_held_and_rechecked(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path,
    error: Exception,
) -> None:
    launcher.raises = error
    evidence = _evidence(tmp_path)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["reason"] == f"rerun_raised:{type(error).__name__}"
    assert launcher.cleanups == [tmp_path / "combined"]
    # An error state is never cached: the next finalization asks again.
    launcher.raises = None
    assert _record(tmp_path, evidence)["decision"] == auto.DECISION_LOAD_FLAKE_REPLAY


def test_a_fenced_finalizer_unwinds_and_writes_no_record(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    launcher.raises = FinalizationCancelled("hung")
    with pytest.raises(FinalizationCancelled):
        _plan(tmp_path, _evidence(tmp_path))
    assert launcher.cleanups == [tmp_path / "combined"]


# --- acceptance 3: digest key ---


@pytest.mark.parametrize("still_red", [[], [_NODES[0]]])
def test_the_same_candidate_nodes_and_command_never_rerun(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path, still_red: list[str]
) -> None:
    launcher.still_red = still_red
    first = _record(tmp_path, _evidence(tmp_path))
    second = _record(tmp_path, _evidence(tmp_path))
    assert len(launcher.runs) == len(launcher.trees) == 1
    assert second["decision"] == first["decision"]
    assert second["isolated_rerun"] == {**first["isolated_rerun"], "cached": True}
    # Another candidate is another key.
    _record(tmp_path, _evidence(tmp_path, digest="b" * 64))
    assert len(launcher.runs) == 2


def test_the_key_ignores_node_order_and_separates_its_parts() -> None:
    key = flake.rerun_key("c", ["n1", "n2"], ["cmd"])
    assert flake.rerun_key("c", ["n2", "n1"], ["cmd"]) == key
    others = [("d", ["n1", "n2"], ["cmd"]), ("c", ["n1"], ["cmd"]), ("c", ["n1", "n2"], ["cmd2"])]
    assert key not in {flake.rerun_key(*parts) for parts in others}


_UNPARSED = {**_red_row(_NODES), "stdout_tail": f"FAILED {_NODES[0]}\n========== 2 failed in 1s ==========\n"}


@pytest.mark.parametrize(("rows", "reason"), [
    ([_UNPARSED], "nodeids_unparsed"),
    # One unparsed failing row is enough, whatever the other rows prove.
    ([_red_row(_NODES), _UNPARSED], "nodeids_unparsed"),
    ([_red_row(_NODES, timed_out=True)], "failing_row_not_a_test_verdict"),
    # A collection error names the file: rerunning it would rerun the whole file.
    ([_red_row([_FILE])], "node_not_rerunnable:"),
    ([_red_row([f"{_FILE}::test_a[x;y]"])], "node_not_rerunnable:"),
    ([_red_row([f"tests/../{_FILE}::test_a"])], "node_not_rerunnable:"),
    ([_red_row([f"{_FILE}::test_{i}" for i in range(21)])], "over_max_nodes:21>20"),
])
def test_nodes_that_cannot_be_rerun_fail_closed(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path,
    rows: list[dict], reason: str,
) -> None:
    # A spent auto-return cap holds every case, whatever its files parse to.
    history.extend({"reason": f"validation_auto_rework signature={i:064x} auto_return={i + 1}"}
                   for i in range(auto.MAX_AUTO_RETURNS))
    evidence = _evidence(tmp_path, *rows)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["outcome"] == flake.NOT_RUN and rerun["reason"].startswith(reason)
    assert launcher.trees == [] and launcher.runs == []


@pytest.mark.parametrize(("missing", "reason"), [
    ("changed_path_hashes", "candidate_digest_missing"),
    ("workspace", "candidate_workspace_missing"),
])
def test_without_a_candidate_identity_nothing_runs(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path,
    missing: str, reason: str,
) -> None:
    evidence = _evidence(tmp_path)
    evidence.pop(missing)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["reason"] == reason and launcher.runs == []


# --- acceptance 4: one replay per candidate and signature ---


def test_a_second_red_with_the_same_signature_starts_no_second_replay(
    launcher: _Launcher, card: dict, execution: dict, tmp_path: Path
) -> None:
    _finalize(card, tmp_path, _evidence(tmp_path))
    again = _evidence(tmp_path)
    assert _finalize(card, tmp_path, again) is None
    record = again["validation_auto_rework"]
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["isolated_rerun"]["reason"] == "load_flake_replay_already_spent"
    assert len(execution["replays"]) == 1 and len(launcher.runs) == 1
    # A new candidate with the same failure has its own replay.
    _finalize(card, tmp_path, _evidence(tmp_path, digest="b" * 64))
    assert len(execution["replays"]) == 2


def test_a_red_replay_run_is_held_without_a_rerun(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    record = _record(tmp_path, _evidence(tmp_path), execution_mode="validation_only_replay")
    assert record["decision"] == auto.DECISION_MANAGER
    assert record["isolated_rerun"]["reason"] == "request_is_validation_only_replay"
    assert launcher.runs == []


@pytest.mark.parametrize("replay", [
    {"succeeded": False, "reason": "environment_failure_repeated:validation_environment"},
    RuntimeError("import"),
])
def test_a_replay_that_does_not_start_wakes_the_manager(
    launcher: _Launcher, card: dict, execution: dict, tmp_path: Path, replay: Any
) -> None:
    execution["replay"] = replay
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "load_flake_replay_failed"
    assert receipt["manager_woken"] is True and execution["wakes"] == ["review", "pending"]
    assert execution["events"] == [receipt]


def test_a_refused_reject_starts_no_replay(
    launcher: _Launcher, card: dict, execution: dict, tmp_path: Path
) -> None:
    execution["reject"] = {"ok": False, "error": "write_gate_closed"}
    receipt = _finalize(card, tmp_path, _evidence(tmp_path))
    assert receipt["state"] == "reject_failed" and execution["replays"] == []
    assert execution["wakes"] == ["review"]


def test_the_flake_reject_is_neither_manager_feedback_nor_an_auto_return(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    reason = _record(tmp_path, _evidence(tmp_path))["reason"]
    events = [{"reason": "manager wrote this"}, {"reason": reason}]
    assert auto._manager_feedback(events) == "manager wrote this"
    assert auto.auto_return_signatures(events) == []


@pytest.mark.parametrize(("changed", "reason"), [
    ({"rework_delta": None}, "rework_delta_unsealed"),
    ({"rework_delta": {"sealed": False}}, "rework_delta_unsealed"),
    ({"worker_mcp_gate": None}, "worker_mcp_gate_not_passed"),
    ({"worker_mcp_gate": {"gated": True, "satisfied": False, "verification": {"ok": True}}},
     "worker_mcp_gate_not_passed"),
    ({"worker_mcp_gate": {"gated": True, "satisfied": True, "verification": {"ok": False}}},
     "worker_mcp_gate_not_passed"),
])
def test_a_candidate_whose_replay_would_be_refused_keeps_its_hold(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path,
    changed: dict, reason: str,
) -> None:
    evidence = {**_evidence(tmp_path), **changed}
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["reason"] == reason and launcher.runs == []


def test_a_process_without_a_server_keeps_the_hold(
    monkeypatch: pytest.MonkeyPatch, launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    monkeypatch.setattr(auto, "load_flake_replay_entry", None)
    evidence = _evidence(tmp_path)
    rerun = _assert_hold_unchanged(monkeypatch, tmp_path, evidence, _plan(tmp_path, evidence))
    assert rerun["reason"] == "replay_entry_unavailable" and launcher.runs == []


def test_the_server_registers_its_entry_without_loading_the_launcher_stack() -> None:
    """NF-2026-01988: importing the server stays lazy; the assigned entry survives the load."""
    script = (
        "import sys\n"
        "import aiworkhub.server as server\n"
        "module = sys.modules['aiworkhub.validation_auto_rework']\n"
        "assert type(module).__name__ == '_DeferredModule', type(module)\n"
        "assert module.load_flake_replay_entry is server.load_flake_validation_replay\n"
        "assert module.DECISION_LOAD_FLAKE_REPLAY == 'load_flake_replay'\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=240, check=False,
        env={**os.environ, "PYTHONPATH": str(_SRC)},
    )
    assert completed.returncode == 0, completed.stderr[-2000:]


def test_the_pinned_reject_forwards_the_category_only_when_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "reject_review", lambda task_id, reason, **kw: seen.append(kw) or {"ok": True})
    auto._reject_pinned(_Manager(tmp_path), _TASK, "r", _REQ)
    auto._reject_pinned(_Manager(tmp_path), _TASK, "r", _REQ, failure_category="validation_environment")
    # NF-2026-02869: every pinned reject carries the hub's own write authority.
    authorities = [kw.pop("hub_authority", None) for kw in seen]
    assert all(isinstance(a, core.HubWriteAuthority) and a.holder == auto.ACTOR for a in authorities)
    pinned = {"to": "pending", "predecessor_request_id": _REQ}
    assert seen == [pinned, {**pinned, "failure_category": "validation_environment"}]


def test_the_server_entry_is_the_infrastructure_reject_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    live = {"task_id": _TASK, "rejection_disposition": {"to": "pending"}}
    seen: list[tuple] = []

    def replay(task_id: str, category: str, card: Any, *, feedback_reason: str) -> dict[str, Any]:
        seen.append((task_id, category, card))
        assert "load_sensitive_flake" in feedback_reason
        return {"succeeded": True}

    monkeypatch.setattr(server, "_automatic_validation_replay", replay)
    monkeypatch.setattr(core, "_live_card", lambda task_id: (live, None))
    assert server.load_flake_validation_replay(_TASK, "validation_environment") == {"succeeded": True}
    assert seen == [(_TASK, "validation_environment", live)]
    monkeypatch.setattr(core, "_live_card", lambda task_id: (None, {"ok": False}))
    assert server.load_flake_validation_replay(_TASK, "validation_environment")["succeeded"] is False
    assert len(seen) == 1


# --- acceptance 5: the decision allowlist ---


@pytest.mark.parametrize(("decision", "refusal"), [
    (auto.DECISION_MANAGER, ""),
    (auto.DECISION_LOAD_FLAKE_REPLAY, ""),
    ("forged", "validation_auto_rework_unrecognised:forged"),
])
def test_the_review_allowlist_accepts_the_new_decision(decision: str, refusal: str) -> None:
    sha = "a" * 64
    card = {
        "task_id": _TASK, "status": "review", "worker_status": "review",
        "terminal_substatus": "validation_failed", "required_outputs": ["src/x.py"],
        "terminal_review": {"evidence": {
            "request_id": _REQ,
            "quality_gate": {"passed": True},
            "worker_mcp_gate": {"gated": False},
            "required_outputs": [{"path": "src/x.py", "pattern": "src/x.py", "sha256": sha, "bytes": 3}],
            "changed_path_hashes": {"src/x.py": sha},
            "rework_delta": {"sealed": True},
            "validation_auto_rework": {"decision": decision},
        }},
    }
    assert review_orchestrator.validation_failed_review_refusal(card) == refusal


# --- acceptance 6: the isolated command ---


def test_the_rerun_is_serial_on_the_combined_candidate_and_names_only_the_nodes(
    launcher: _Launcher, card: dict, history: list, tmp_path: Path
) -> None:
    card["rework_predecessor"] = {"request_id": "old"}
    _record(tmp_path, _evidence(tmp_path))
    [(source, tree_card, paths)] = launcher.trees
    assert (source.path, paths) == ((tmp_path / "wt").resolve(), ["src/x.py"])
    assert "rework_predecessor" not in tree_card
    [(tree, commands, authority, route)] = launcher.runs
    assert tree.path == tmp_path / "combined"
    [command] = commands
    tokens = command.split()
    assert tokens[:5] == ["python", "-m", "pytest", "-n", "0"]
    assert [token for token in tokens if token.startswith("tests/")] == _NODES
    # The finalizer's own lane: the request metadata is the authority and the route.
    assert authority["adapter_id"] == "claude_cli" and route == {"adapter_id": "claude_cli"}
    assert launcher.cleanups == [tmp_path / "combined"]
