"""exit_preflight lints an AppContainer worker through the contained lane (NF-2026-02782).

A contained worker's server runs on the host and never executes candidate code,
so ``exit_preflight_lint._run`` hands the rehearsal's one command to
``worker_ai_tools_mcp._run_contained_validations`` -- never to
``_run_one_validation``.  These tests replace that lane with a recorder.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import exit_preflight_lint as lint  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as w  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

REQUEST_ID = "req-nf02782"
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
    ctx = w.WorkerToolContext(
        task_id="TASK_NF02782", runner="claude_worker", topic="task_mcp",
        request_id=REQUEST_ID, repo=worktree, authority_repo=tmp_path,
        source_graph_targets=(), session_topic="task_mcp",
        audit_ledger_path=None, audit_hmac_key_path=None, contract_packet_path=packet,
    )
    return dataclasses.replace(
        ctx,
        contained_worker=worker_workspace.WINDOWS_APPCONTAINER_BACKEND,
        contained_worker_adapter="adapter-nf02782",
    )


def _install_lane(
    monkeypatch: pytest.MonkeyPatch, ruff_rows: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """Replace the contained lane; return the recorded calls."""

    calls: list[dict[str, Any]] = []

    def _lane(ctx: Any, *, workspace: Any, commands: Any, selected: Any,
              candidate_digest: str, run_dir: Path, force: bool,
              timeout_seconds: int) -> list[dict[str, Any]]:
        calls.append({
            "commands": list(commands), "selected": list(selected), "force": force,
            "timeout_seconds": timeout_seconds, "home": Path(workspace.home),
            "home_existed": Path(workspace.home).is_dir(),
        })
        command = commands[selected[0]]
        if ruff_rows is not None and "ruff" in command:
            text, returncode = json.dumps(ruff_rows), 1
        else:
            text, returncode = ("[]" if "ruff" in command else ""), 0
        out = run_dir / f"contained_{len(calls)}.log"
        out.write_text(text, encoding="utf-8")
        return [{"index": selected[0], "command": command, "returncode": returncode,
                 "timed_out": False, "full_output_path": str(out)}]

    def _never(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("_run_one_validation must not run for a contained worker")

    monkeypatch.setattr(w, "_run_contained_validations", _lane)
    monkeypatch.setattr(w, "_run_one_validation", _never)
    return calls


def test_an_appcontainer_worker_gets_a_ruff_f821_finding_from_the_contained_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("print(x)\n", encoding="utf-8")
    rows = [{"filename": str(ctx.repo / "src" / "a.py"), "location": {"row": 1, "column": 7},
             "code": "F821", "message": "Undefined name `x`"}]
    calls = _install_lane(monkeypatch, rows)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    [finding] = findings
    assert finding["failure_class"] == "lint_ruff"
    assert (finding["path"], finding["line"], finding["code"]) == ("src/a.py", 1, "F821")
    assert meta["checked"] is True
    ruff_calls = [call for call in calls if "ruff" in call["commands"][0]]
    [ruff_call] = ruff_calls
    assert "-m ruff check" in ruff_call["commands"][0]
    assert ruff_call["selected"] == [0]
    assert len(ruff_call["commands"]) == 1
    assert ruff_call["force"] is True
    assert ruff_call["timeout_seconds"] == lint.LINT_TIMEOUT_SECONDS
    assert ruff_call["home_existed"] is True
    assert not ruff_call["home"].exists()  # the re-homed validation HOME is removed again


def test_a_blocker_reports_the_check_unchecked_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("print(x)\n", encoding="utf-8")
    calls = _install_lane(monkeypatch, [])
    monkeypatch.setattr(
        w, "_contained_validation_blocker", lambda ctx, workspace: "HOME exposes\n" + "z" * 500
    )

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert findings == []
    assert calls == []
    assert meta["checked"] is False
    assert meta["ruff"]["checked"] is False
    assert meta["ruff"]["reason"].startswith("HOME exposes z")
    assert len(meta["ruff"]["reason"]) <= lint.MAX_LINT_MESSAGE_CHARS


def test_a_contained_lane_tool_unavailable_row_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _lane(ctx: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"index": 0, "returncode": None, "failure_class": "tool_unavailable"}]

    monkeypatch.setattr(w, "_run_contained_validations", _lane)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert findings == []
    assert meta["checked"] is False
    assert meta["ruff"] == {"checked": False, "reason": "tool_unavailable"}
