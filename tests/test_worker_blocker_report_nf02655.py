"""NF-2026-02655: one structured call for "this card cannot be completed".

A worker that has already changed files and then finds its card unwinnable (a
test outside allowed_writes must change, an input is absent, two card rules
contradict, the environment lacks a tool) files ``aiworkhub_worker_blocker_report``.
The finalizer reads the authenticated ledger row back and ends the run blocked
(``worker_failed``) with the report as ``worker_final_text``. These tests run the
REAL HMAC ledger, because the whole safety argument is that only an
authenticated row for THIS request can change the outcome.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from aiworkhub import agent_tool_instructions as instr
from aiworkhub import process_launcher as pl
from aiworkhub import process_launcher_live_call_gate as gate
from aiworkhub import runtime_adapters as ra
from aiworkhub import terminal_failure_classification as tfc
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.worker_workspace import WorkspaceError

TOOL = "aiworkhub_worker_blocker_report"


def _ctx(tmp_path: Path, *, request_id: str = "request", key_name: str = "audit.key"):
    repo = tmp_path / "worktree"
    repo.mkdir(exist_ok=True)
    ledger = tmp_path / "audit.jsonl"
    key_path = tmp_path / key_name
    if not key_path.exists():
        key_path.write_bytes((key_name.encode("utf-8") * 32)[:32])
    ctx = w.WorkerToolContext(
        task_id="TASK",
        runner="runner",
        topic="topic",
        request_id=request_id,
        repo=repo,
        authority_repo=tmp_path,
        source_graph_targets=(),
        session_topic="topic",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key_path,
        allowed_writes=("src/*.py",),
    )
    return ctx, ledger, key_path


def _metadata(ledger: Path, key_path: Path) -> dict:
    return {
        "task_id": "TASK",
        "runner": "runner",
        "topic": "topic",
        "worker_mcp": {
            "audit_ledger_path": str(ledger),
            "audit_hmac_key_path": str(key_path),
        },
    }


def _verify(ledger: Path, key_path: Path) -> dict:
    return w.verify_audit_ledger(
        ledger, key_path, task_id="TASK", runner="runner", topic="topic",
        request_id="request",
    )


# --- the tool ----------------------------------------------------------------


def test_a_report_round_trips_through_the_authenticated_ledger(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)

    result = w.worker_blocker_report(
        ctx,
        kind="scope",
        reason="tests/test_x.py asserts the old contract and is outside allowed_writes",
        paths=["tests/test_x.py", "tests/test_x.py"],
    )

    assert result["ok"] is True
    assert result["recorded"] is True
    # Outside allowed_writes is legal: naming that file is the report's point.
    assert result["paths"] == ["tests/test_x.py"]
    verified = _verify(ledger, key_path)
    assert verified["ok"] is True
    assert verified["successful_call_count_by_tool"]["blocker_report"] == 1
    assert verified["blocker_reports"] == [{
        "kind": "scope",
        "reason": "tests/test_x.py asserts the old contract and is outside allowed_writes",
        "paths": ["tests/test_x.py"],
    }]
    assert gate.worker_blocker_report(_metadata(ledger, key_path), "request") == (
        verified["blocker_reports"][0]
    )


@pytest.mark.parametrize("kind", sorted(w.BLOCKER_REPORT_KINDS))
def test_every_closed_kind_is_accepted(tmp_path: Path, kind: str) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)

    assert w.worker_blocker_report(ctx, kind=kind, reason="r")["recorded"] is True
    assert _verify(ledger, key_path)["blocker_reports"][0]["kind"] == kind


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"kind": "i_was_in_a_hurry", "reason": "r"}, "blocker_report_unknown_kind"),
        ({"kind": "", "reason": "r"}, "blocker_report_unknown_kind"),
        ({"kind": "scope", "reason": ""}, "blocker_report_empty_reason"),
        ({"kind": "scope", "reason": "   \n"}, "blocker_report_empty_reason"),
        ({"kind": "scope", "reason": "r", "paths": ["../escape.py"]}, "blocker_report_bad_path"),
        ({"kind": "scope", "reason": "r", "paths": [""]}, "blocker_report_bad_path"),
        (
            {"kind": "scope", "reason": "r", "paths": [f"p{i}.py" for i in range(17)]},
            "blocker_report_too_many_paths",
        ),
    ],
)
def test_a_bad_report_is_refused_by_name_and_writes_no_row(
    tmp_path: Path, kwargs: dict, error: str
) -> None:
    ctx, ledger, _key = _ctx(tmp_path)

    result = w.worker_blocker_report(ctx, **kwargs)

    assert result["ok"] is False
    assert result["error"] == error
    assert result["recorded"] is False
    assert not ledger.exists()


def test_a_long_reason_is_kept_and_a_cut_is_named(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)

    whole = w.worker_blocker_report(ctx, kind="environment", reason="r" * 900)
    cut = w.worker_blocker_report(ctx, kind="environment", reason="ა" * 1200)

    assert len(whole["reason"]) == 900 and "reason_cut_at" not in whole
    assert len(cut["reason"]) == cut["reason_cut_at"] == 1000
    rows = _verify(ledger, key_path)["blocker_reports"]
    assert [len(row["reason"]) for row in rows] == [900, 1000]
    assert "ა" * 1000 in tfc.worker_blocker_report_text({**rows[1], "paths": ["a.py"]})


# --- only an authenticated row for THIS request counts -------------------------


def test_a_row_signed_with_another_key_has_no_effect(tmp_path: Path) -> None:
    ctx, ledger, _key = _ctx(tmp_path, key_name="forger.key")
    w.worker_blocker_report(ctx, kind="scope", reason="forged")
    _ctx_real, _ledger, real_key = _ctx(tmp_path, key_name="audit.key")

    assert gate.worker_blocker_report(_metadata(ledger, real_key), "request") is None


def test_a_row_from_another_request_has_no_effect(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path, request_id="other-request")
    w.worker_blocker_report(ctx, kind="scope", reason="someone else's run")

    assert gate.worker_blocker_report(_metadata(ledger, key_path), "request") is None


def test_an_unreadable_or_invalid_ledger_means_no_report(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)
    metadata = _metadata(ledger, key_path)
    # Missing ledger file.
    assert gate.worker_blocker_report(metadata, "request") is None
    # A ledger that does not verify as a whole (a malformed line) is ignored,
    # even though it also holds a valid report row.
    w.worker_blocker_report(ctx, kind="scope", reason="r")
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    assert gate.worker_blocker_report(metadata, "request") is None
    # No provisioned worker MCP, or no request id: no report.
    assert gate.worker_blocker_report({"task_id": "TASK"}, "request") is None
    assert gate.worker_blocker_report(metadata, "") is None


def test_a_ledger_without_a_report_takes_todays_path(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)
    w.semantic_edit_exception_declare(ctx, path="src/a.py", exception="new_file")

    assert _verify(ledger, key_path)["blocker_reports"] == []
    assert gate.worker_blocker_report(_metadata(ledger, key_path), "request") is None


# --- the finalizer outcome ------------------------------------------------------


def test_the_report_ends_in_blocked_with_the_text_for_the_manager() -> None:
    report = {"kind": "missing_input", "reason": "fixture absent", "paths": ["data/x.json"]}

    exc = gate.WorkerBlockerReported(report)

    assert isinstance(exc, WorkspaceError)
    assert str(exc) == f"{tfc.WORKER_BLOCKER_REPORTED}:missing_input"
    assert "fixture absent" not in str(exc)  # the error field never carries worker text
    assert "kind=missing_input" in exc.worker_final_text
    assert "reason: fixture absent" in exc.worker_final_text
    assert "paths: data/x.json" in exc.worker_final_text
    assert pl._terminal_state_for_workspace_error(exc) == "worker_failed"
    assert tfc.workspace_error_reason(str(exc)).render() == tfc.WORKER_BLOCKER_REPORTED


def test_the_reason_is_classified_and_never_relaunches_a_provider() -> None:
    disposition = tfc.failure_disposition_from_substatus(
        reason=f"{tfc.WORKER_BLOCKER_REPORTED}:scope", terminal_substatus="worker_failed"
    )

    assert disposition["cause"] == tfc.CAUSE_NOT_ESTABLISHED
    _owner, _action, retry_scope, provider_launched = tfc._ACTION_MATRIX[disposition["cause"]]
    assert provider_launched is False
    assert retry_scope == tfc.RETRY_SCOPE_NONE
    assert tfc.unclassified_reason_constants() == ()


def test_the_report_text_is_bounded_and_utf8_safe() -> None:
    text = tfc.worker_blocker_report_text(
        {"kind": "scope", "reason": "é" * 5000, "paths": []}
    )

    assert len(text.encode("utf-8")) <= tfc.WORKER_FINAL_TEXT_MAX_BYTES
    text.encode("utf-8")


def _finalizer_source() -> str:
    tree = ast.parse(Path(pl.__file__).read_text(encoding="utf-8"))
    finalizer = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_finalize_isolated_request"
    )
    return ast.unparse(finalizer)


def test_the_check_sits_after_the_no_change_gate_and_before_required_outputs() -> None:
    source = _finalizer_source()
    no_change = source.index(
        "raise WorkspaceError(terminal_failure_classification.PROVIDER_NO_EFFECT)"
    )
    report = source.index("_worker_blocker_report(metadata, request_id)")
    outputs = source.index("validate_required_outputs(", no_change)

    # A run that changed nothing still ends in blocked_with_finding first.
    assert no_change < report < outputs
    # Only a validation-only replay is never affected; NF-2026-03048 removed
    # the read-only exemption (see test_read_only_blocker_report_nf03048).
    assert "None if validation_only_replay else _worker_blocker_report" in source
    # The report text rides the existing worker_final_text evidence field.
    assert "getattr(exc, 'worker_final_text'" in source
    assert "'worker_final_text': worker_final_text" in source


def test_process_launcher_stays_within_its_own_limit() -> None:
    lines = Path(pl.__file__).read_text(encoding="utf-8").splitlines()

    assert len(lines) <= 13_273


# --- who holds the tool ---------------------------------------------------------


def test_every_worker_role_holds_the_tool_and_only_the_write_role_holds_write_tools() -> None:
    # NF-2026-03048: the report writes no repository file, so a read-only
    # worker holds it too; the write tools stay with the write role.
    assert f"{ra._WORKER}blocker_report" in ra.CLAUDE_BLOCKER_TOOLS
    assert f"{ra._WORKER}blocker_report" not in ra.CLAUDE_WRITE_TOOLS
    assert f"{ra._WORKER}blocker_report" in ra.claude_allowed_tools(read_only=False)
    assert f"{ra._WORKER}blocker_report" in ra.claude_allowed_tools(read_only=True)
    assert TOOL in ra.OPENCODE_WORKER_MCP_TOOLS


def test_the_tool_is_registered_on_the_worker_surface(tmp_path: Path) -> None:
    assert TOOL in w.MCP_TOOL_NAMES
    assert instr.WORKER_MCP_TOOL_NAMES == w.MCP_TOOL_NAMES
    registered: list[str] = []

    class _Recorder:
        def tool(self, *, name: str, **_kwargs):
            registered.append(name)
            return lambda func: func

    ctx, _ledger, _key = _ctx(tmp_path)
    w.register_tools(_Recorder(), ctx)

    assert TOOL in registered


def test_the_instruction_reaches_the_write_seat_and_the_read_only_seat() -> None:
    # NF-2026-03048 widened this from the write seat only.
    write_seat = instr.render_worker_runtime_policy("claude_cli")
    read_only_seat = instr.render_worker_runtime_policy("claude_cli", read_only=True)

    assert TOOL in write_seat
    assert "run ends blocked and the manager reads your report" in write_seat
    assert TOOL in read_only_seat


def test_the_last_of_many_reports_is_the_one_returned(tmp_path: Path) -> None:
    ctx, ledger, key_path = _ctx(tmp_path)
    for index in range(10):
        w.worker_blocker_report(ctx, kind="scope", reason=f"report {index}")

    assert len(_verify(ledger, key_path)["blocker_reports"]) == 8
    report = gate.worker_blocker_report(_metadata(ledger, key_path), "request")
    assert report is not None
    assert report["reason"] == "report 9"
