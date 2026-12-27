"""NF-2026-02471: the full finalization-neighbour record survives in the attempt artifact.

Measured on needfix-NF-2026-02451/-02449/-02591: a no-verdict neighbour run ended
``finalize_failed`` with a ``finalization_neighbour_tests_unrunnable:`` blocker the
store cuts at ~500 chars, and the attempt bundle's ``validation.json`` had empty
``checks`` and no neighbour record -- the cause was unrecoverable. These tests drive
the real ``run_full_snapshot_validations`` to the refusal, hand it to the finalizer's
own catch-site helper and ``ProcessManager._persist_attempt_artifacts``, then read
the sealed bundle back from disk.
"""

from __future__ import annotations

import ast
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import attempt_artifacts
from aiworkhub import process_launcher
from aiworkhub import process_launcher_validation as validation
from aiworkhub.worker_workspace import (
    ValidationEnvironmentBlocked,
    ValidationRunError,
    WorkspaceError,
)

_DECLARED = "python -m pytest tests/test_declared.py -q"
_AUTHORITY = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": [_DECLARED]}
_CANDIDATE = ["src/aiworkhub/engine.py"]
_PATHS = tuple(
    f"tests/test_a_rather_long_module_name_for_neighbour_{i:03d}_checks.py" for i in range(40)
)
_SELECTION = neighbours.NeighbourSelection(
    tests=_PATHS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=len(_PATHS),
)
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "2 passed"}
_CAUSE_LINE = "ModuleNotFoundError: No module named 'aiworkhub.not_there'"
_TRACEBACK = "\n".join(f'File "x{i}.py", line {i}, in f' for i in range(40)) + "\n" + _CAUSE_LINE
_NO_VERDICT = {"returncode": 4, "timed_out": False, "stdout_tail": _TRACEBACK, "stderr_tail": ""}
_NODE = _PATHS[0] + "::test_one"
_RED = {
    "returncode": 1,
    "timed_out": False,
    "stdout_tail": f"FAILED {_NODE} - AssertionError: differs",
    "pytest_failure_digest": {
        "failures": [{"test": _NODE, "kind": "failed", "message": "differs"}],
        "omitted": 0,
    },
}
_STORE_CUT = 500


@contextlib.contextmanager
def _no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
    raise WorkspaceError("neighbour_canonical_head_unavailable")
    yield  # pragma: no cover


@pytest.fixture(autouse=True)
def _selection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *a, **k: _SELECTION)
    monkeypatch.setattr(neighbours, "base_commit_workspace", _no_base)


def _refusal(tmp_path: Path, neighbour_row: dict[str, Any], *, relay_missing: bool = False) -> Any:
    """Drive the real finalizer snapshot runner until the neighbour refusal is raised."""
    workspace = SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="b" * 40,
        path=tmp_path / "ws", home=tmp_path / "home",
    )
    snapshot = SimpleNamespace(
        request_id="req-1", repo=tmp_path / "repo", base_oid="s" * 40,
        path=tmp_path / "snap", home=tmp_path / "snap-home",
    )
    if relay_missing:  # a candidate package without the validation relay module
        package = snapshot.path / "src" / "aiworkhub"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")

    def run_validations(_ws: Any, commands: list[str], **_route: Any) -> Any:
        if commands == [_DECLARED]:
            return [{"command": _DECLARED, **_GREEN}]
        return [{"command": commands[0], **neighbour_row}]

    with pytest.raises(WorkspaceError) as caught:
        validation.run_full_snapshot_validations(
            workspace, _AUTHORITY, {}, _CANDIDATE,
            create_snapshot=lambda *_a: (snapshot, {"merged_paths": {}}),
            cleanup_workspace=lambda *_a, **_k: None,
            run_validations=run_validations,
            route_resolver=lambda _metadata: {},
            baseline_comparer=lambda *_a, **_k: [],
        )
    return caught.value, snapshot


def _persist_as_finalizer(tmp_path: Path, exc: WorkspaceError) -> dict[str, Any]:
    """The finalizer's ``except WorkspaceError`` branch, then its terminal persist."""
    validations: list[dict[str, Any]] = []
    if isinstance(exc, ValidationRunError):
        validations = [dict(row) for row in exc.results]
    rows, record = validation.refusal_attempt_evidence(exc)
    stdout = tmp_path / "stdout.log"
    stdout.write_text("", encoding="utf-8")
    manager = SimpleNamespace(process_dir=tmp_path / "processes")
    receipt = process_launcher.ProcessManager._persist_attempt_artifacts(
        manager,  # type: ignore[arg-type]
        "req-1",
        {"task_id": "T-1", "runner": "r", "topic": "t", "stdout_path": str(stdout)},
        SimpleNamespace(as_metadata=lambda: {"path": str(tmp_path / "ws")}),  # type: ignore[arg-type]
        target_state=validation.terminal_state_for_workspace_error(exc),
        changed_paths=list(_CANDIDATE),
        validations=validations or rows,
        error=str(exc)[:_STORE_CUT],
        neighbour_record=record,
    )
    bundle = Path(receipt["manifest_path"]).parent
    assert attempt_artifacts.verify_json_bundle(bundle)["verified"] is True
    name = attempt_artifacts.ROLE_FILENAMES["validation"]
    return json.loads((bundle / name).read_text(encoding="utf-8"))


def _assert_rows(persisted: dict[str, Any]) -> None:
    checks = persisted["checks"]
    assert checks, "validation.json checks must not be empty after a neighbour refusal"
    assert checks[0]["command"] == _DECLARED
    neighbour_rows = [row for row in checks if row.get("finalization_neighbour") is True]
    assert neighbour_rows
    record_rows = persisted["finalization_neighbour"].get("validation") or []
    assert [row["command"] for row in neighbour_rows] == [row["command"] for row in record_rows]


def test_no_verdict_record_is_persisted_uncut(tmp_path: Path) -> None:
    exc, snapshot = _refusal(tmp_path, _NO_VERDICT)
    assert type(exc) is WorkspaceError
    assert str(exc).startswith(neighbours.FINALIZATION_UNRUNNABLE_PREFIX)
    full_command = neighbours.neighbour_command(_PATHS, tree=snapshot.path)
    assert len(full_command) > _STORE_CUT
    assert full_command not in str(exc)[:_STORE_CUT]  # the store copy cannot hold it

    persisted = _persist_as_finalizer(tmp_path, exc)

    record = persisted["finalization_neighbour"]
    assert record["failure_kind"] == neighbours.FAILURE_KIND_UNRUNNABLE
    assert record["passed"] is False
    assert record["command"] == full_command
    assert record["exit_code"] == 4
    assert record["output_tail"] and record["output_tail"].endswith(_CAUSE_LINE)
    assert record["selected"] == list(_PATHS)
    assert record["validation"][0]["stdout_tail"] == _TRACEBACK
    assert record == exc.neighbour_record  # type: ignore[attr-defined]
    _assert_rows(persisted)


def test_named_cause_is_persisted(tmp_path: Path) -> None:
    exc, snapshot = _refusal(tmp_path, _NO_VERDICT, relay_missing=True)
    assert type(exc) is WorkspaceError

    persisted = _persist_as_finalizer(tmp_path, exc)

    record = persisted["finalization_neighbour"]
    assert record["cause"] == neighbours.VALIDATION_RELAY_MISSING
    assert record["command"] == neighbours.neighbour_command(_PATHS, tree=snapshot.path)
    assert persisted["checks"] and persisted["checks"][0]["command"] == _DECLARED


def test_test_failure_record_and_rows_are_persisted(tmp_path: Path) -> None:
    exc, snapshot = _refusal(tmp_path, _RED)
    assert isinstance(exc, ValidationRunError)
    assert not isinstance(exc, ValidationEnvironmentBlocked)

    persisted = _persist_as_finalizer(tmp_path, exc)

    record = persisted["finalization_neighbour"]
    assert record["failure_kind"] == neighbours.FAILURE_KIND_TEST
    assert record["failed"] == [_NODE]
    assert record["command"] == neighbours.neighbour_command(_PATHS, tree=snapshot.path)
    _assert_rows(persisted)


def test_environment_blocked_record_and_rows_are_persisted(tmp_path: Path) -> None:
    recorded = {
        "selected": list(_PATHS), "passed": False, "error": "x",
        "command": neighbours.neighbour_command(_PATHS, tree=tmp_path),
        "failed": [], "first_failure": "spawn denied",
        "failure_kind": neighbours.FAILURE_KIND_ENVIRONMENT, "restriction": "spawn_denied",
        "validation": [{"command": "n", "returncode": None, "timed_out": False}],
    }
    exc = neighbours.finalization_neighbour_refusal(recorded, [{"command": _DECLARED}])
    assert isinstance(exc, ValidationEnvironmentBlocked)

    persisted = _persist_as_finalizer(tmp_path, exc)

    assert persisted["finalization_neighbour"] == recorded
    _assert_rows(persisted)


def test_refusal_evidence_ignores_unrelated_errors() -> None:
    assert validation.refusal_attempt_evidence(WorkspaceError("x")) == ([], None)
    odd = WorkspaceError("y")
    odd.results = "not-rows"  # type: ignore[attr-defined]
    odd.neighbour_record = ["not", "a", "mapping"]  # type: ignore[attr-defined]
    assert validation.refusal_attempt_evidence(odd) == ([], None)


# --- the finalizer itself wires the helper and the record into its terminal persist ----


def _finalizer_tree() -> ast.Module:
    return ast.parse(Path(process_launcher.__file__).read_text(encoding="utf-8"))


def test_finalizer_catch_site_reads_the_refusal_evidence() -> None:
    bindings = [
        [target.id for target in node.targets[0].elts]
        for handler in ast.walk(_finalizer_tree())
        if isinstance(handler, ast.ExceptHandler)
        and handler.type is not None and ast.unparse(handler.type) == "WorkspaceError"
        for node in ast.walk(handler)
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func).endswith("refusal_attempt_evidence")
        and [ast.unparse(arg) for arg in node.value.args] == [handler.name]
        and isinstance(node.targets[0], ast.Tuple)
    ]
    # The names the terminal persist below reads -- a rebinding would pass None.
    assert bindings == [["attempt_refusal_rows", "finalization_neighbour_record"]]


def test_finalizer_terminal_persist_carries_rows_and_record() -> None:
    calls = [
        node for node in ast.walk(_finalizer_tree())
        if isinstance(node, ast.Call)
        and any(ast.unparse(arg) == "self._persist_attempt_artifacts" for arg in node.args)
        and any(
            kw.arg == "target_state" and ast.unparse(kw.value) == "terminal_state"
            for kw in node.keywords
        )
    ]
    assert len(calls) == 1
    keywords = {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords}
    assert keywords["validations"] == "validations or attempt_refusal_rows"
    assert keywords["neighbour_record"] == "finalization_neighbour_record"
