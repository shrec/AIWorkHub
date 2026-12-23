"""NF-2026-00783: a required-output refusal still records the declared validations.

The finalizer called ``validate_required_outputs`` before
``_run_finalization_validations``; a missing or unchanged required output raised
first, so a candidate that ALSO broke another changed file (a SyntaxError) was
recorded only as ``required_output_unchanged`` with ``validation=[]`` and the
more actionable defect stayed hidden for a whole extra rework round.

What is locked here:

* a required-output refusal runs the finalizer's own validation runner on the
  paths the attempt really changed, and the failing rows it carries are
  returned for the terminal evidence;
* the refusal object and its error text are untouched (the finalizer re-raises
  it bare), so the terminal state stays ``validation_failed`` and a validation
  pass never turns the refusal green;
* nothing runs when the attempt changed nothing, for a validation-only replay,
  or for any refusal that is not a required-output mismatch;
* a crash inside the extra pass yields no rows and keeps the refusal; a
  finalization cancellation is a fence and propagates;
* the finalizer wires the pass around its single ``validate_required_outputs``
  call, assigns ``validations`` from it and re-raises the original refusal.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import launch_preflight  # noqa: E402
from aiworkhub import process_launcher as pl  # noqa: E402
from aiworkhub import process_launcher_ext16 as ext16  # noqa: E402
from aiworkhub.finalize_retry_dispatch import FinalizationCancelled  # noqa: E402
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError  # noqa: E402

REQUIRED = "src/aiworkhub/alpha.py"
BROKEN = "src/aiworkhub/beta.py"
SYNTAX_ROW = {
    "command": "pytest -q tests/test_beta.py",
    "returncode": 2,
    "ok": False,
    "stdout_tail": f"E   File \"{BROKEN}\", line 3\nE     def beta(:\nE   SyntaxError: invalid syntax",
}


def _unchanged_refusal() -> WorkspaceError:
    """The exact error the finalizer's required-output gate mints."""
    return launch_preflight.required_output_mismatch_error(
        [],
        [REQUIRED],
        [],
        [],
        [f"required_output_unchanged:{REQUIRED}"],
    )


class _Runner:
    def __init__(self, outcome):
        self.outcome = outcome
        self.calls: list[list[str]] = []

    def __call__(self, paths: list[str]) -> list[dict]:
        self.calls.append(list(paths))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def test_refusal_records_the_failing_validation_rows_and_keeps_the_refusal():
    refusal = _unchanged_refusal()
    before = str(refusal)
    runner = _Runner(ValidationRunError("validation_failed:pytest", [SYNTAX_ROW]))

    rows = ext16.refusal_validation_rows(refusal, [BROKEN], runner)

    assert runner.calls == [[BROKEN]]
    assert rows == [SYNTAX_ROW]
    assert "SyntaxError" in rows[0]["stdout_tail"]
    # The refusal itself is untouched and still classifies as before.
    assert str(refusal) == before
    assert f"required_output_unchanged:{REQUIRED}" in before
    assert pl._terminal_state_for_workspace_error(refusal) == "validation_failed"


def test_passing_validations_are_recorded_but_never_turn_the_refusal_green():
    refusal = _unchanged_refusal()
    green = [{"command": "pytest -q", "returncode": 0, "ok": True}]
    runner = _Runner(green)

    rows = ext16.refusal_validation_rows(refusal, [BROKEN, BROKEN], runner)

    assert runner.calls == [[BROKEN]]
    assert rows == green
    assert pl._terminal_state_for_workspace_error(refusal) == "validation_failed"


def test_no_validation_runs_when_the_attempt_changed_nothing():
    runner = _Runner([{"ok": True}])
    assert ext16.refusal_validation_rows(_unchanged_refusal(), [], runner) == []
    assert ext16.refusal_validation_rows(_unchanged_refusal(), [""], runner) == []
    assert runner.calls == []


def test_validation_only_replay_runs_nothing():
    runner = _Runner([{"ok": True}])
    rows = ext16.refusal_validation_rows(
        _unchanged_refusal(), [BROKEN], runner, validation_only_replay=True
    )
    assert rows == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "message",
    [
        "claim_ownership_lost:other-request",
        "path_escapes_workspace:../x",
        "validation_required_aiworkhub_mcp_call_missing:none",
    ],
)
def test_other_refusals_run_nothing(message):
    runner = _Runner([{"ok": True}])
    assert ext16.refusal_validation_rows(WorkspaceError(message), [BROKEN], runner) == []
    assert runner.calls == []


def test_a_crash_in_the_extra_pass_keeps_the_original_refusal():
    refusal = _unchanged_refusal()
    before = str(refusal)
    for crash in (RuntimeError("boom"), WorkspaceError("validation_unsupported_in_sandbox:x"), OSError(13, "denied")):
        runner = _Runner(crash)
        assert ext16.refusal_validation_rows(refusal, [BROKEN], runner) == []
        assert runner.calls == [[BROKEN]]
    assert str(refusal) == before


def test_finalization_cancellation_propagates():
    runner = _Runner(FinalizationCancelled("fenced"))
    with pytest.raises(FinalizationCancelled):
        ext16.refusal_validation_rows(_unchanged_refusal(), [BROKEN], runner)


def _finalizer() -> ast.FunctionDef:
    tree = ast.parse(Path(pl.__file__).read_text(encoding="utf-8"), pl.__file__)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "ProcessManager":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "_finalize_isolated_request":
                    return item
    raise AssertionError("ProcessManager._finalize_isolated_request not found")


def _calls(node: ast.AST, name: str) -> list[ast.Call]:
    found = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if (isinstance(func, ast.Name) and func.id == name) or (
                isinstance(func, ast.Attribute) and func.attr == name
            ):
                found.append(sub)
    return found


def test_finalizer_wires_the_pass_around_its_single_required_output_gate():
    finalizer = _finalizer()
    assert len(_calls(finalizer, "validate_required_outputs")) == 1

    # The enclosing finalization try holds the gate incidentally; the one that
    # guards it is the try whose own body is the gate's assignment.
    guarded = [
        node
        for node in ast.walk(finalizer)
        if isinstance(node, ast.Try)
        and any(
            isinstance(stmt, ast.Assign) and _calls(stmt.value, "validate_required_outputs")
            for stmt in node.body
        )
    ]
    assert len(guarded) == 1, "validate_required_outputs must sit inside its own try"
    handlers = [
        handler
        for handler in guarded[0].handlers
        if isinstance(handler.type, ast.Name) and handler.type.id == "WorkspaceError"
    ]
    assert len(handlers) == 1
    handler = handlers[0]

    assigns = [
        stmt
        for stmt in handler.body
        if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "validations" for t in stmt.targets)
        and _calls(stmt.value, "refusal_validation_rows")
    ]
    assert len(assigns) == 1, "the handler must record the extra pass on ``validations``"
    call = _calls(assigns[0].value, "refusal_validation_rows")[0]
    assert isinstance(call.args[0], ast.Name) and call.args[0].id == handler.name
    assert isinstance(call.args[1], ast.Name) and call.args[1].id == "changed"
    assert isinstance(call.args[2], ast.Name) and call.args[2].id == "_run_finalization_validations"
    assert any(kw.arg == "validation_only_replay" for kw in call.keywords)

    # The original refusal is re-raised bare: its error text cannot drift.
    last = handler.body[-1]
    assert isinstance(last, ast.Raise) and last.exc is None

    # provider_no_effect still decides first: it is raised before the gate.
    gate_line = guarded[0].lineno
    no_effect = [
        node.lineno
        for node in ast.walk(finalizer)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and any(
            isinstance(arg, ast.Attribute) and arg.attr == "PROVIDER_NO_EFFECT"
            for arg in node.exc.args
        )
    ]
    assert no_effect and min(no_effect) < gate_line
