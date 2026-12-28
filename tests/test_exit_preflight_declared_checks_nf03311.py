"""exit_preflight rehearses the repo's declared lint/typecheck checks (NF-2026-03311).

The declared step reuses the lint lane's single runner (``_run``), so these tests
replace the same runner entry points the NF-2026-02684 and NF-2026-02782 tests do.
They pin which entries run, the finding shape, the timeout bound and that an
unavailable, timed-out or malformed check is reported as unchecked, never a finding.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import exit_preflight_lint as lint  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub.task_templates import COMMAND_PYTHON  # noqa: E402

REQUEST_ID = "req-nf03311"
_PACKET: dict[str, Any] = {
    "schema_id": worker_workspace.WORKER_CONTRACT_PACKET_SCHEMA,
    "request_id": REQUEST_ID,
    "allowed_writes": [],
    "required_outputs": [],
    "allow_empty_required_outputs": [],
    "allow_unchanged_required_outputs": [],
    "validation": [],
    "validation_roles": [],
    "read_only": False,
    "parent_baseline": {},
    "workspace_baseline": {},
    "inherited_rework_paths": [],
    "residual_contract_manifest": [],
}
Reply = tuple[int, str]
_VIOLATION = json.dumps({"violations": [{
    "invariant": "no_os_import", "path": "src/a.py", "line": 3,
    "members": ["os"], "detail": "direct import",
}]})
_INVARIANTS = "tools/check_invariants.py"


@pytest.fixture(autouse=True)
def _mute_chmod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
    if hasattr(os, "fchmod"):
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


def _ctx(tmp_path: Path) -> w.WorkerToolContext:
    worktree = tmp_path / "worktree"
    (worktree / "src").mkdir(parents=True, exist_ok=True)
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    packet = worker_workspace.worker_contract_packet_path(home)
    packet.write_text(json.dumps(_PACKET), encoding="utf-8")
    return w.WorkerToolContext(
        task_id="TASK_NF03311", runner="claude_worker", topic="task_mcp",
        request_id=REQUEST_ID, repo=worktree, authority_repo=tmp_path,
        source_graph_targets=(), session_topic="task_mcp",
        audit_ledger_path=None, audit_hmac_key_path=None, contract_packet_path=packet,
    )


def _write_config(root: Path, checks: list[dict[str, Any]]) -> None:
    (root / ".aiworkhub").mkdir(parents=True, exist_ok=True)
    (root / ".aiworkhub" / "quality.json").write_text(
        json.dumps({"checks": checks}), encoding="utf-8"
    )


def _clean(command: str) -> Reply:
    if "ls-files" in command:
        return 0, ""
    return (0, "[]") if "ruff" in command else (0, "")


def _install_runner(
    monkeypatch: pytest.MonkeyPatch, reply: Callable[[str], Reply | None]
) -> tuple[list[str], list[int]]:
    """Replace the validation runner; return the recorded commands and timeouts."""

    commands: list[str] = []
    timeouts: list[int] = []

    def _fake(ctx: Any, *, workspace: Any, command: str, index: int, run_dir: Path,
              timeout_seconds: int, **_rest: Any) -> dict[str, Any]:
        commands.append(command)
        timeouts.append(timeout_seconds)
        answer = reply(command)
        if answer is None:
            return {"index": index, "command": command, "returncode": None,
                    "failure_class": "tool_unavailable", "reason": "not installed"}
        returncode, output = answer
        out = run_dir / f"fake_{index}_{len(commands)}.log"
        out.write_text(output, encoding="utf-8")
        return {"index": index, "command": command, "returncode": returncode,
                "failure_class": "passed" if returncode == 0 else "failed",
                "timed_out": False, "full_output_path": str(out)}

    monkeypatch.setattr(w, "_run_one_validation", _fake)
    return commands, timeouts


def _declared_commands(commands: list[str]) -> list[str]:
    return [c for c in commands if _INVARIANTS in c or "mypy" in c or "pytest" in c]


def _lint_changed(ctx: w.WorkerToolContext, paths: list[str] | None = None) -> None:
    (ctx.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")


def test_no_config_runs_no_declared_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    commands, _ = _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert meta["declared"] == {"checked": True, "reason": "no_applicable_declared_checks"}
    assert _declared_commands(commands) == []
    assert not any(f["failure_class"] == lint.LINT_DECLARED_CLASS for f in findings)


def test_a_red_declared_invariant_is_a_lint_declared_check_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "invariants", "kind": "lint",
        "command": ["{python}", _INVARIANTS],
    }])

    def _reply(command: str) -> Reply | None:
        if _INVARIANTS in command:
            return 1, _VIOLATION
        return _clean(command)

    commands, _ = _install_runner(monkeypatch, _reply)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    declared = [f for f in findings if f["failure_class"] == lint.LINT_DECLARED_CLASS]
    [finding] = declared
    assert finding["check_id"] == "invariants"
    assert "no_os_import src/a.py:3 members=os: direct import" in finding["message"]
    assert "invariants" in finding["action"]
    assert meta["declared"]["checked"] is True
    assert meta["declared"]["checks"] == ["invariants"]
    [command] = _declared_commands(commands)
    assert command.startswith(shlex.quote(COMMAND_PYTHON)) or command.startswith(COMMAND_PYTHON)
    assert command.endswith(_INVARIANTS)


def test_a_failing_check_with_no_output_is_still_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"],
    }])
    _install_runner(
        monkeypatch,
        lambda command: (2, "") if "mypy" in command else _clean(command),
    )

    findings, _meta = lint.lint_findings(ctx, ["src/a.py"])

    [finding] = [f for f in findings if f["failure_class"] == lint.LINT_DECLARED_CLASS]
    assert finding["check_id"] == "typed"
    assert finding["message"] == "exit 2"


def test_ruff_entries_test_and_build_kinds_are_never_run_here(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [
        {"id": "ruff", "kind": "lint", "command": ["{python}", "-m", "ruff", "check", "src"]},
        {"id": "unit", "kind": "test", "command": ["{python}", "-m", "pytest"]},
        {"id": "build", "kind": "build", "command": ["{python}", "tools/build.py"]},
        {"id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"]},
    ])
    commands, _ = _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert sum("ruff" in c for c in commands) == 1  # the ruff step's own run only
    assert sum("mypy" in c for c in commands) == 1
    assert not any("pytest" in c or "build.py" in c for c in commands)
    assert meta["declared"]["checks"] == ["typed"]
    assert findings == []


def test_timeout_is_the_entry_value_capped_at_300_else_the_lane_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [
        {"id": "slow", "kind": "lint", "command": ["{python}", _INVARIANTS],
         "timeout_seconds": 900},
        {"id": "plain", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"]},
    ])
    commands, timeouts = _install_runner(monkeypatch, _clean)

    lint.lint_findings(ctx, ["src/a.py"])

    by_command = dict(zip(commands, timeouts))
    slow = next(c for c in commands if _INVARIANTS in c)
    plain = next(c for c in commands if "mypy" in c)
    assert by_command[slow] == lint.LINT_DECLARED_TIMEOUT_CAP_SECONDS == 300
    assert by_command[plain] == lint.LINT_TIMEOUT_SECONDS


def test_an_unavailable_declared_tool_is_unchecked_never_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"],
    }])
    _install_runner(
        monkeypatch,
        lambda command: None if "mypy" in command else _clean(command),
    )

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert not any(f["failure_class"] == lint.LINT_DECLARED_CLASS for f in findings)
    assert meta["declared"]["checked"] is False
    assert meta["declared"]["reason"] == "typed:tool_unavailable"
    assert meta["checked"] is False
    assert "declared:typed:tool_unavailable" in meta["reason"]


def test_a_timed_out_declared_check_is_unchecked_never_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"],
    }])

    def _fake(ctx_: Any, *, workspace: Any, command: str, index: int, run_dir: Path,
              **_rest: Any) -> dict[str, Any]:
        if "mypy" in command:
            return {"index": index, "command": command, "returncode": 124,
                    "failure_class": "failed", "timed_out": True}
        return {"index": index, "command": command, "returncode": 0,
                "failure_class": "passed", "timed_out": False,
                "full_output_path": str(_write(run_dir, index, command))}

    monkeypatch.setattr(w, "_run_one_validation", _fake)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert not any(f["failure_class"] == lint.LINT_DECLARED_CLASS for f in findings)
    assert meta["declared"]["checked"] is False
    assert meta["declared"]["reason"] == "typed:timeout"


def _write(run_dir: Path, index: int, command: str) -> Path:
    out = run_dir / f"clean_{index}_{len(command)}.log"
    out.write_text("[]" if "ruff" in command else "", encoding="utf-8")
    return out


def test_a_malformed_config_is_unchecked_with_its_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    (tmp_path / ".aiworkhub").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".aiworkhub" / "quality.json").write_text("{not json", encoding="utf-8")
    commands, _ = _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert meta["declared"]["checked"] is False
    assert meta["declared"]["reason"].startswith("malformed_config:")
    assert _declared_commands(commands) == []
    assert not any(f["failure_class"] == lint.LINT_DECLARED_CLASS for f in findings)


def test_a_policy_change_in_the_candidate_takes_the_worktree_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(ctx.repo, [{
        "id": "invariants", "kind": "lint", "command": ["{python}", _INVARIANTS],
    }])

    def _reply(command: str) -> Reply | None:
        if _INVARIANTS in command:
            return 1, _VIOLATION
        return _clean(command)

    _install_runner(monkeypatch, _reply)

    findings, _meta = lint.lint_findings(
        ctx, ["src/a.py", ".aiworkhub/quality.json"]
    )

    [finding] = [f for f in findings if f["failure_class"] == lint.LINT_DECLARED_CLASS]
    assert finding["check_id"] == "invariants"


def test_a_contained_worker_runs_the_declared_command_through_the_one_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = dataclasses.replace(
        _ctx(tmp_path),
        contained_worker=worker_workspace.WINDOWS_APPCONTAINER_BACKEND,
        contained_worker_adapter="adapter-nf03311",
    )
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "invariants", "kind": "lint", "command": ["{python}", _INVARIANTS],
    }])
    calls: list[dict[str, Any]] = []

    def _lane(ctx_: Any, *, workspace: Any, commands: Any, selected: Any,
              candidate_digest: str, run_dir: Path, force: bool,
              timeout_seconds: int) -> list[dict[str, Any]]:
        command = commands[selected[0]]
        calls.append({"command": command, "timeout_seconds": timeout_seconds})
        text, returncode = (_VIOLATION, 1) if _INVARIANTS in command else (
            ("[]" if "ruff" in command else ""), 0)
        out = run_dir / f"contained_{len(calls)}.log"
        out.write_text(text, encoding="utf-8")
        return [{"index": selected[0], "command": command, "returncode": returncode,
                 "timed_out": False, "full_output_path": str(out)}]

    def _never(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("_run_one_validation must not run for a contained worker")

    monkeypatch.setattr(w, "_run_contained_validations", _lane)
    monkeypatch.setattr(w, "_run_one_validation", _never)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    declared_calls = [c for c in calls if _INVARIANTS in c["command"]]
    [call] = declared_calls
    assert call["timeout_seconds"] == lint.LINT_TIMEOUT_SECONDS
    [finding] = [f for f in findings if f["failure_class"] == lint.LINT_DECLARED_CLASS]
    assert finding["check_id"] == "invariants"
    assert meta["declared"]["checked"] is True


def test_declared_check_runs_without_force_and_ruff_keeps_force(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    _lint_changed(ctx)
    _write_config(tmp_path, [{
        "id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"],
    }])
    seen: list[tuple[str, bool]] = []

    def _fake(ctx_: Any, *, workspace: Any, command: str, index: int, run_dir: Path,
              force: bool, **_rest: Any) -> dict[str, Any]:
        seen.append((command, force))
        return {"index": index, "command": command, "returncode": 0,
                "failure_class": "passed", "timed_out": False,
                "full_output_path": str(_write(run_dir, index, command))}

    monkeypatch.setattr(w, "_run_one_validation", _fake)

    lint.lint_findings(ctx, ["src/a.py"])

    declared_forces = [force for command, force in seen if "mypy" in command]
    assert declared_forces == [False]
    ruff_forces = [force for command, force in seen if "ruff" in command]
    assert ruff_forces and all(force is True for force in ruff_forces)


def test_no_changed_paths_is_no_applicable_changed_files_without_loading_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import aiworkhub.quality_evidence as qe

    ctx = _ctx(tmp_path)
    _write_config(tmp_path, [{
        "id": "typed", "kind": "typecheck", "command": ["{python}", "-m", "mypy", "src"],
    }])
    commands, _ = _install_runner(monkeypatch, _clean)

    def _never_loaded(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("the repo config must not load without changed paths")

    monkeypatch.setattr(qe, "load_repo_config", _never_loaded)

    _findings, meta = lint.lint_findings(ctx, [])

    assert meta["declared"] == {"checked": True, "reason": "no_applicable_changed_files"}
    assert _declared_commands(commands) == []
