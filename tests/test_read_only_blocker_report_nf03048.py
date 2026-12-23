"""NF-2026-03048: a read-only worker can file a blocker report, and it is honoured.

Measured 2026-12-23: 16 read-only verification cards could not read their
input.  ``aiworkhub_worker_blocker_report`` was denied ("don't-ask mode")
because the read-only tool list omitted it, and the finalizer ignored a report
for readonly research, so each card ended ``review_ready`` with an empty answer.

The report writes one authenticated row to the worker receipt ledger and never
touches the repository, so a read-only role may hold it; the write tools stay
withheld.
"""

from __future__ import annotations

import ast
from pathlib import Path

from aiworkhub import agent_tool_instructions as instr
from aiworkhub import process_launcher as pl
from aiworkhub import process_launcher_live_call_gate as gate
from aiworkhub import runtime_adapters as ra
from aiworkhub import terminal_failure_classification as tfc
from aiworkhub import worker_ai_tools_mcp as w

TOOL = "aiworkhub_worker_blocker_report"
QUALIFIED = f"{ra._WORKER}blocker_report"
PROCESS_LAUNCHER_LINE_LIMIT = 13_000


def test_a_read_only_worker_holds_the_blocker_report_tool() -> None:
    tools = set(ra.claude_allowed_tools(read_only=True))

    assert QUALIFIED in tools
    assert QUALIFIED in ra.claude_allowed_tools(
        read_only=True, shell=ra.CLAUDE_SHELL_POWERSHELL
    )
    assert QUALIFIED in ra.claude_allowed_tools(read_only=False)
    # The CLI's availability list never drops it either (MCP names ride ToolSearch).
    assert "ToolSearch" in ra.claude_builtin_tools(read_only=True)
    # The tool is never denied to either role: a denied grant is the defect.
    assert QUALIFIED not in ra.claude_disallowed_tools(read_only=True)
    assert QUALIFIED not in ra.claude_disallowed_tools(read_only=False)


def test_the_read_only_worker_still_holds_no_repository_write_tool() -> None:
    tools = set(ra.claude_allowed_tools(read_only=True))

    assert not (tools & set(ra.CLAUDE_WRITE_TOOLS)), sorted(
        tools & set(ra.CLAUDE_WRITE_TOOLS)
    )
    assert not ({"Write", "Edit"} & tools)
    for name in ("semantic_edit_prepare", "semantic_edit_apply", "delete_file"):
        assert f"{ra._WORKER}{name}" not in tools
    # One definition, held by both roles, owned by neither write set.
    assert QUALIFIED not in ra.CLAUDE_WRITE_TOOLS
    assert QUALIFIED in ra.CLAUDE_BLOCKER_TOOLS
    assert not (set(ra.CLAUDE_BLOCKER_TOOLS) & set(ra.CLAUDE_READ_TOOLS))
    assert not (set(ra.CLAUDE_BLOCKER_TOOLS) & set(ra.CLAUDE_REVIEW_TOOLS))


def test_every_other_adapter_with_a_tool_list_holds_it() -> None:
    assert TOOL in ra.OPENCODE_WORKER_MCP_TOOLS
    assert TOOL in w.MCP_TOOL_NAMES


def _ctx(tmp_path: Path):
    repo = tmp_path / "worktree"
    repo.mkdir(exist_ok=True)
    ledger = tmp_path / "audit.jsonl"
    key_path = tmp_path / "audit.key"
    key_path.write_bytes((b"audit.key" * 32)[:32])
    ctx = w.WorkerToolContext(
        task_id="TASK",
        runner="runner",
        topic="topic",
        request_id="request",
        repo=repo,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="topic",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key_path,
        allowed_writes=(),  # a read-only card owns no writable path
    )
    metadata = {
        "task_id": "TASK",
        "runner": "runner",
        "topic": "topic",
        "read_only": True,
        "worker_mcp": {
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key_path),
        },
    }
    return ctx, metadata


def test_a_report_filed_with_no_allowed_writes_is_read_back(tmp_path: Path) -> None:
    ctx, metadata = _ctx(tmp_path)

    result = w.worker_blocker_report(
        ctx, kind="missing_input", reason="the file under review is absent",
        paths=["docs/input.md"],
    )

    assert result["recorded"] is True
    report = gate.worker_blocker_report(metadata, "request")
    assert report is not None
    assert report["kind"] == "missing_input"
    exc = gate.WorkerBlockerReported(report)
    assert str(exc) == f"{tfc.WORKER_BLOCKER_REPORTED}:missing_input"
    assert pl._terminal_state_for_workspace_error(exc) == "worker_failed"


def _finalizer() -> ast.FunctionDef:
    tree = ast.parse(Path(pl.__file__).read_text(encoding="utf-8"))
    return next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_finalize_isolated_request"
    )


def test_the_finalizer_honours_a_report_for_readonly_research() -> None:
    assignments = [
        node
        for node in ast.walk(_finalizer())
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "blocker" for t in node.targets)
    ]

    assert len(assignments) == 1
    names = {n.id for n in ast.walk(assignments[0].value) if isinstance(n, ast.Name)}
    assert "_worker_blocker_report" in names
    # Only a validation-only replay (no worker ran) is exempt, never a seat kind.
    assert "validation_only_replay" in names
    assert "_metadata_is_readonly_research" not in names


def test_the_report_is_still_raised_before_required_outputs() -> None:
    source = ast.unparse(_finalizer())
    raised = source.index("raise _WorkerBlockerReported(blocker)")

    assert source.index("_worker_blocker_report(metadata, request_id)") < raised
    assert raised < source.index("validate_required_outputs(")


def test_the_read_only_seat_is_told_about_the_tool() -> None:
    read_only_seat = instr.render_worker_runtime_policy("claude_cli", read_only=True)
    write_seat = instr.render_worker_runtime_policy("claude_cli")

    assert TOOL in read_only_seat
    assert "run ends blocked and the manager reads your report" in read_only_seat
    assert f"mcp__{instr.WORKER_MCP_SERVER_NAME}__{TOOL}" in read_only_seat
    # The validation tool stays withheld from the read-only seat.
    assert f"mcp__{instr.WORKER_MCP_SERVER_NAME}__aiworkhub_worker_validation_run" not in (
        read_only_seat
    )
    assert TOOL in write_seat


def test_process_launcher_does_not_grow_past_its_ratchet() -> None:
    lines = Path(pl.__file__).read_text(encoding="utf-8").splitlines()

    assert len(lines) <= PROCESS_LAUNCHER_LINE_LIMIT
