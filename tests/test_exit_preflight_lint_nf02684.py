"""exit_preflight rehearses ruff and ``git diff --check`` (NF-2026-02684).

The lint module runs both checks through ``worker_ai_tools_mcp._run_one_validation``
(the runner ``validation_run`` uses).  These tests replace that one runner with a
recorder so they pin the module's own behaviour -- which files it lints, how it
parses and bounds what it reads, and that an unavailable tool is reported rather
than raised -- without depending on the host's ruff or git.
"""

from __future__ import annotations

import dataclasses
import json
import os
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

REQUEST_ID = "req-nf02684"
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
        task_id="TASK_NF02684", runner="claude_worker", topic="task_mcp",
        request_id=REQUEST_ID, repo=worktree, authority_repo=tmp_path,
        source_graph_targets=(), session_topic="task_mcp",
        audit_ledger_path=None, audit_hmac_key_path=None, contract_packet_path=packet,
    )


def _install_runner(
    monkeypatch: pytest.MonkeyPatch, reply: Callable[[str], Reply | None]
) -> list[str]:
    """Replace the validation runner; ``reply`` maps a command to (rc, output)."""

    commands: list[str] = []

    def _fake(ctx: Any, *, workspace: Any, command: str, index: int, run_dir: Path,
              **_rest: Any) -> dict[str, Any]:
        commands.append(command)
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
    return commands


def _ruff_json(root: Path, rows: list[tuple[str, int, str, str]]) -> str:
    return json.dumps([
        {"filename": str(root / name), "location": {"row": row, "column": 1},
         "code": code, "message": message}
        for name, row, code, message in rows
    ])


def _clean(command: str) -> Reply | None:
    if "ls-files" in command:
        return 0, ""
    return (0, "[]") if "ruff" in command else (0, "")


def test_ruff_f821_in_a_changed_file_is_a_lint_ruff_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    root = ctx.repo
    (root / "src" / "a.py").write_text("print(x)\n", encoding="utf-8")

    def _reply(command: str) -> Reply | None:
        if "ruff" in command:
            text = _ruff_json(root, [("src/a.py", 1, "F821", "Undefined name `x`")])
            return 1, "warning: preview\n" + text
        return _clean(command)

    commands = _install_runner(monkeypatch, _reply)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    [finding] = findings
    assert finding["failure_class"] == "lint_ruff"
    assert finding["path"] == "src/a.py"
    assert finding["line"] == 1
    assert finding["code"] == "F821"
    assert "Undefined name" in finding["message"]
    assert meta["checked"] is True
    ruff_command = next(c for c in commands if "ruff" in c)
    assert "-m ruff check" in ruff_command
    assert ruff_command.endswith("src/a.py")


@pytest.mark.parametrize("untracked", [True, False], ids=["untracked", "tracked"])
def test_trailing_whitespace_is_a_lint_diff_check_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, untracked: bool
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "b.py").write_text("x = 1\ny = 2 \n", encoding="utf-8")
    problem = "src/b.py:2: trailing whitespace.\n+y = 2 \n"

    def _reply(command: str) -> Reply | None:
        if "ls-files" in command:
            return 0, ("src/b.py\n" if untracked else "")
        if "git diff --check" in command:
            # Real git: --no-index implies --exit-code, so a dirty new file exits 3.
            return (3 if untracked else 2), problem
        return _clean(command)

    commands = _install_runner(monkeypatch, _reply)

    findings, meta = lint.lint_findings(ctx, ["src/b.py"])

    [finding] = findings
    assert finding["failure_class"] == "lint_diff_check"
    assert finding["path"] == "src/b.py"
    assert finding["line"] == 2
    assert "trailing whitespace" in finding["message"]
    assert meta["checked"] is True
    check = next(c for c in commands if "git diff --check" in c)
    assert ("--no-index" in check) is untracked
    assert ("HEAD" in check) is (not untracked)


def test_an_unsafe_path_name_is_named_not_silently_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a b.py").write_text("x = 1\n", encoding="utf-8")
    _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/a b.py"])

    assert findings == []
    assert meta["unsafe_paths"] == ["src/a b.py"]
    assert meta["checked"] is False


def test_an_unchanged_dirty_file_is_not_linted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "changed.py").write_text("x = 1\n", encoding="utf-8")
    (ctx.repo / "src" / "dirty.py").write_text("print(undefined) \n", encoding="utf-8")
    commands = _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/changed.py", "src/gone.py"])

    assert findings == []
    assert meta["checked"] is True
    assert meta["changed_files"] == 1  # the deleted path has no bytes to lint
    assert commands
    assert not any("dirty.py" in command or "gone.py" in command for command in commands)


def test_exit_preflight_uses_the_existing_changed_path_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("print(x)\n", encoding="utf-8")
    (ctx.repo / "src" / "dirty.py").write_text("print(y)\n", encoding="utf-8")
    monkeypatch.setattr(worker_workspace, "changed_paths", lambda workspace: ["src/a.py"])

    def _reply(command: str) -> Reply | None:
        if "ruff" in command:
            text = _ruff_json(ctx.repo, [("src/a.py", 1, "F821", "Undefined name `x`")])
            return 1, text
        return _clean(command)

    commands = _install_runner(monkeypatch, _reply)

    result = w.exit_preflight(ctx)

    assert {"lint_ruff", "lint_diff_check"} <= set(result["failure_classes"])
    assert result["read_only"] is True
    assert result["satisfies_nothing"] is True
    assert result["lint"]["checked"] is True
    [finding] = [f for f in result["findings"] if f["failure_class"] == "lint_ruff"]
    assert (finding["path"], finding["line"]) == ("src/a.py", 1)
    assert result["finding_count"] == len(result["findings"])
    assert not any("dirty.py" in command for command in commands)


@pytest.mark.parametrize("tool", ["ruff", "git"])
def test_an_unavailable_tool_is_reported_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tool: str
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    def _reply(command: str) -> Reply | None:
        if ("ruff" in command) is (tool == "ruff"):
            return None
        return _clean(command)

    _install_runner(monkeypatch, _reply)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert findings == []
    assert meta["checked"] is False
    assert "tool_unavailable" in meta["reason"]
    unavailable, available = ("ruff", "diff_check") if tool == "ruff" else (
        "diff_check", "ruff")
    assert meta[unavailable] == {"checked": False, "reason": "tool_unavailable"}
    assert meta[available]["checked"] is True


def test_a_runner_that_raises_or_unparseable_output_never_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    _install_runner(monkeypatch, lambda command: (1, "not json at all"))
    findings, meta = lint.lint_findings(ctx, ["src/a.py"])
    assert findings == []
    assert meta["checked"] is False
    assert meta["ruff"] == {"checked": False, "reason": "ruff_output_unparseable"}

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("runner exploded")

    monkeypatch.setattr(w, "_run_one_validation", _boom)
    findings, meta = lint.lint_findings(ctx, ["src/a.py"])
    assert findings == []
    assert meta == {"checked": False, "reason": "lint_error:RuntimeError"}


@pytest.mark.parametrize(
    ("backend", "adapter"),
    [("some_other_backend", "adapter-1"), ("windows_appcontainer", "")],
    ids=["other_backend", "no_adapter_bound"],
)
def test_a_contained_worker_without_a_lane_has_no_host_lint_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str, adapter: str
) -> None:
    ctx = dataclasses.replace(
        _ctx(tmp_path), contained_worker=backend, contained_worker_adapter=adapter
    )
    commands = _install_runner(monkeypatch, _clean)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert findings == []
    assert meta == {"checked": False, "reason": "contained_worker_has_no_lint_lane"}
    assert commands == []


def test_findings_are_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    rows = [("src/a.py", line, "F821", "m" * 500) for line in range(1, 31)]

    def _reply(command: str) -> Reply | None:
        if "ruff" in command:
            return 1, _ruff_json(ctx.repo, rows)
        return _clean(command)

    _install_runner(monkeypatch, _reply)

    findings, meta = lint.lint_findings(ctx, ["src/a.py"])

    assert len(findings) == lint.MAX_LINT_FINDINGS == 20
    assert all(len(f["message"]) <= lint.MAX_LINT_MESSAGE_CHARS == 200 for f in findings)
    assert meta["findings_total"] == 30
    assert meta["truncated"] is True
    assert [f["line"] for f in findings] == list(range(1, 21))


def test_exit_preflight_failure_classes_carry_the_lint_vocabulary() -> None:
    # worker_ai_tools_mcp imports the lint module lazily (the minimal-package
    # import must not need it), so its class tuple holds literals; pin them here.
    assert set(lint.LINT_FAILURE_CLASSES) <= set(w.EXIT_PREFLIGHT_FAILURE_CLASSES)
    assert not hasattr(w, "exit_preflight_lint")
