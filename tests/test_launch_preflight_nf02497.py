"""NF-2026-02497: the launch preflight refuses an unwinnable card with the finalizer's code.

Before this, a card whose launch-fixed inputs already doomed it (a missing
declared input, an unaccepted dependency, a required output outside
``allowed_writes``) burned a full provider run before finalization refused it.
The preflight runs in the isolated launch path after the existing identity,
admission and backend refusals and before any reservation, claim, workspace or
provider, by CALLING the finalizer's own functions -- so every refusal below is
compared with the string the finalizer itself raises for the same card.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    launch_preflight,
    process_launcher,
    task_engine,
    worker_workspace,
)

RUNNER = "runner_x"
TOPIC = "topic_x"
ALLOWED = ("out/B.txt",)
REACHED = "reached_after_preflight"


@pytest.fixture(autouse=True)
def _ample_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """NF-2026-02726: these cases judge card inputs, never the host's free space."""
    ample = SimpleNamespace(total=1 << 40, used=0, free=1 << 40)
    monkeypatch.setattr(launch_preflight.shutil, "disk_usage", lambda _path: ample)


def _card(task_id: str = "B", **extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "pending",
        "worker_status": "unclaimed",
        "allowed_writes": list(ALLOWED) if task_id == "B" else [f"out/{task_id}.txt"],
        "required_outputs": list(ALLOWED) if task_id == "B" else [f"out/{task_id}.txt"],
    }
    card.update(extra)
    return card


def _write(root: Path, *relatives: str) -> None:
    for relative in relatives:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x\n")


class _Store:
    def __init__(self, cards: dict[str, dict[str, Any]]) -> None:
        self.cards = cards

    def __call__(self, task_id: str) -> dict[str, Any]:
        card = self.cards.get(task_id)
        if card is None:
            return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}


class _Spend:
    """Records every step after the preflight and every spend-side call."""

    def __init__(self) -> None:
        self.reached: list[str] = []
        self.claims: list[str] = []
        self.workspaces: list[str] = []
        self.blockers: list[str] = []


def _launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cards: dict[str, dict[str, Any]],
    *,
    stub_preflight_card: bool = True,
) -> tuple[dict[str, Any], _Spend]:
    spend = _Spend()
    store = _Store(cards)
    mgr = process_launcher.ProcessManager(
        repo=tmp_path, process_dir=tmp_path / "proc", show_task=store, isolation_enabled=True
    )
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *a, **k: None)
    # The refusals that precede the preflight keep their order; here they pass.
    monkeypatch.setattr(
        process_launcher,
        "validate_workforce_identity",
        lambda runner, adapter_id, model, risk_tier=None, repo=None: model,
    )
    monkeypatch.setattr(process_launcher, "_memory_launch_admission", lambda: {"admit": True})
    monkeypatch.setattr(process_launcher, "_task_authority_repo", lambda repo, card: repo)
    monkeypatch.setattr(process_launcher, "_launch_project_context", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "_sandbox_backend_for_adapter", lambda _a: "fake_backend")
    monkeypatch.setattr(mgr, "_resolve_provider_env", lambda _a, model: ({}, model), raising=False)

    def first_step_after_preflight(payload: dict[str, Any]) -> None:
        # The launch reservation is the first spend-side step after the preflight.
        spend.reached.append(str(payload["runner"]))
        raise process_launcher.LaunchRejected(REACHED)

    def no_workspace(*_a: Any, **_k: Any) -> None:
        spend.workspaces.append("create_workspace")
        raise AssertionError("workspace must not be created")

    def no_claim(_repo: Any, task_id: str, *_a: Any, **_k: Any) -> dict[str, Any]:
        spend.claims.append(task_id)
        raise AssertionError("card must not be claimed")

    def record_blocker(_repo: Any, task_id: str, *_a: Any, reason: str = "", **_k: Any) -> dict[str, Any]:
        spend.blockers.append(reason)
        return {"ok": True}

    monkeypatch.setattr(mgr, "_launch_reservation", first_step_after_preflight, raising=False)
    monkeypatch.setattr(process_launcher, "create_workspace", no_workspace)
    monkeypatch.setattr(task_engine, "claim_start_exact", no_claim)
    monkeypatch.setattr(task_engine, "record_launch_blocker", record_blocker)
    monkeypatch.setattr(mgr, "_admission_deferral", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(mgr, "_append_event", lambda event: dict(event), raising=False)
    monkeypatch.setattr(
        mgr, "_popen", lambda *a, **k: pytest.fail("provider spawned"), raising=False
    )
    if stub_preflight_card:
        monkeypatch.setattr(mgr, "_preflight_card", lambda *a, **k: dict(cards["B"]))
    result = mgr._launch_isolated(
        task_id="B",
        runner=RUNNER,
        topic=TOPIC,
        adapter_id="adapter_x",
        model=None,
        owner_prompt="",
        timeout_seconds=600,
    )
    return result, spend


def _assert_refused_before_spend(result: dict[str, Any], spend: _Spend, card: dict[str, Any]) -> None:
    assert result["ok"] is False
    assert result["state"] == "blocked"
    assert spend.reached == []  # the launch stopped at the preflight
    assert spend.workspaces == [] and spend.claims == []  # no workspace, no claim, no process
    # The refusal went through the pre-claim branch: ``_admission_deferral``
    # returns None for a non-capacity reason, and ``task_engine.record_launch_blocker``
    # records the blocker while the card "remains pending/unclaimed" (its contract).
    assert spend.blockers == [result["blocked_reason"]]
    assert card["status"] == "pending" and card["worker_status"] == "unclaimed"


def test_missing_immutable_input_is_refused_with_the_finalizers_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _card(immutable_inputs=["src/absent.py"])
    result, spend = _launch(tmp_path, monkeypatch, {"B": card})

    expected = "workspace_required_input_missing:field=immutable_inputs:index=0:path=src/absent.py"
    assert result["blocked_reason"] == expected
    _assert_refused_before_spend(result, spend, card)
    # The finalizer's own seed closure raises exactly the same string.
    with pytest.raises(worker_workspace.WorkspaceError) as finalizer:
        worker_workspace._declared_workspace_seed_closure(tmp_path.resolve(), card, ALLOWED)
    assert str(finalizer.value) == expected


def test_missing_read_first_is_refused_with_the_finalizers_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _card(read_first=["src/gone.py:1-9"])
    result, spend = _launch(tmp_path, monkeypatch, {"B": card})

    assert result["blocked_reason"] == (
        "workspace_required_input_missing:field=read_first:index=0:path=src/gone.py"
    )
    _assert_refused_before_spend(result, spend, card)


def test_unaccepted_dependency_is_refused_with_dependency_not_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _card("A", status="processing", worker_status="claimed")
    b = _card(depends_on=["A"])
    result, spend = _launch(tmp_path, monkeypatch, {"A": a, "B": b}, stub_preflight_card=False)

    assert result["blocked_reason"] == "dependency_not_done:A"
    _assert_refused_before_spend(result, spend, b)


def test_required_output_outside_allowed_writes_is_refused_with_the_finalizers_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _card(required_outputs=["src/elsewhere.py"])
    result, spend = _launch(tmp_path, monkeypatch, {"B": card})

    reason = result["blocked_reason"]
    assert reason.startswith("required_output_mismatch:")
    diagnostics = json.loads(reason.partition(":")[2])
    assert diagnostics["legacy_error_codes"] == ["required_output_not_allowed:src/elsewhere.py"]
    assert diagnostics["scope_violations"] == [
        {"path": "src/elsewhere.py", "reason": "required_output_not_allowed"}
    ]
    _assert_refused_before_spend(result, spend, card)
    # The finalizer's validate_required_outputs raises exactly the same string.
    workspace = SimpleNamespace(
        path=tmp_path / "ws", repo=tmp_path, allowed_writes=ALLOWED, inherited_rework_paths=()
    )
    with pytest.raises(worker_workspace.WorkspaceError) as finalizer:
        worker_workspace.validate_required_outputs(workspace, ["src/elsewhere.py"])
    assert str(finalizer.value) == reason


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"read_first": ["src/a.py:1-5"], "immutable_inputs": ["src/b.py"]},
        {"required_outputs": ["out/*.txt"], "allowed_writes": ["out/*.txt"]},
        # A dependency-derived input the predecessor has not produced yet is exempt.
        {"immutable_inputs": ["dep/out.txt"], "dependency_materialized_inputs": ["dep/out.txt"]},
    ],
)
def test_well_formed_card_launches_exactly_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, Any]
) -> None:
    _write(tmp_path, "src/a.py", "src/b.py")
    card = _card(**extra)
    result, spend = _launch(tmp_path, monkeypatch, {"B": card})

    assert result["blocked_reason"] == REACHED  # the next launch step ran
    assert spend.reached == [RUNNER]
    assert launch_preflight.launch_refusal(tmp_path, card) is None


def test_preflight_and_finalizer_share_the_required_input_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def sentinel(root: Path, card: Any, allowed: Any, **_k: Any) -> tuple[str, ...]:
        calls.append(str(root))
        raise worker_workspace.WorkspaceError("sentinel_required_inputs")

    monkeypatch.setattr(worker_workspace, "_exact_required_card_inputs", sentinel)
    card = _card()

    assert launch_preflight.launch_refusal(tmp_path, card) == "sentinel_required_inputs"
    with pytest.raises(worker_workspace.WorkspaceError, match="sentinel_required_inputs"):
        worker_workspace._declared_workspace_seed_closure(tmp_path.resolve(), card, ALLOWED)
    assert len(calls) == 2


def test_preflight_and_finalizer_share_the_required_output_scope_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def sentinel(pattern: str, _allowed: Any) -> tuple[dict[str, str], str]:
        seen.append(pattern)
        return {"path": pattern, "reason": "sentinel_scope"}, f"sentinel_scope:{pattern}"

    monkeypatch.setattr(launch_preflight, "required_output_scope_violation", sentinel)
    card = _card()

    reason = launch_preflight.launch_refusal(tmp_path, card)
    assert reason is not None and "sentinel_scope:out/B.txt" in reason
    workspace = SimpleNamespace(
        path=tmp_path / "ws", repo=tmp_path, allowed_writes=ALLOWED, inherited_rework_paths=()
    )
    with pytest.raises(worker_workspace.WorkspaceError) as finalizer:
        worker_workspace.validate_required_outputs(workspace, list(ALLOWED))
    assert str(finalizer.value) == reason
    assert seen == ["out/B.txt", "out/B.txt"]


def test_refusal_uses_the_callers_reject_type(tmp_path: Path) -> None:
    card = _card(immutable_inputs=["src/absent.py"])
    with pytest.raises(RuntimeError, match="workspace_required_input_missing:field=immutable_inputs"):
        launch_preflight.refuse_unwinnable_launch(tmp_path, card, RuntimeError)
    launch_preflight.refuse_unwinnable_launch(tmp_path, _card(), RuntimeError)  # no refusal


def test_absent_allowed_writes_is_left_to_create_workspaces_own_refusal(
    tmp_path: Path,
) -> None:
    card = _card(immutable_inputs=["src/absent.py"])
    del card["allowed_writes"]
    # The preflight defers to the single owner of this refusal ...
    assert launch_preflight.launch_refusal(tmp_path, card) is None
    # ... which still refuses the card before any claim or provider.
    with pytest.raises(worker_workspace.WorkspaceError, match="^allowed_writes_missing$"):
        worker_workspace.create_workspace(tmp_path, "a" * 32, card, "adapter_x")


@pytest.mark.parametrize(("entry", "path"), [("out/", "out"), ("out", "out")])
def test_directory_required_output_is_refused_before_any_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, path: str
) -> None:
    """NF-2026-00432: an already-stored card naming a directory never spawns a worker."""
    (tmp_path / "out").mkdir()
    card = _card(required_outputs=[entry], allowed_writes=["out/**"])
    result, spend = _launch(tmp_path, monkeypatch, {"B": card})

    assert result["blocked_reason"] == f"required_output_is_directory:{path}"
    _assert_refused_before_spend(result, spend, card)
