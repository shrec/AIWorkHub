"""NF-2026-01814: accept runs the changed modules' neighbour tests on the combined tree.

The selector drops the tests the card's validation already names and keeps a
deterministic order; no changed module or no related test yields no selection and a
named reason; a red neighbour run refuses with ``neighbour_tests_failed:``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import process_launcher_accept_review
from aiworkhub.toolchain_authority import RECEIPT_CARD_KEY
from aiworkhub.validation_skip_audit import env_skip_row_fields
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

ENGINE = "src/tinypkg/engine.py"


def _tests_on_disk(root: Path, *paths: str, text: str = "") -> None:
    for relative in paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text + "def test_ok():\n    assert True\n", encoding="utf-8")


def _importers_on_disk(root: Path, *paths: str) -> None:
    """Test files that directly import the changed ``tinypkg.engine``."""
    _tests_on_disk(root, *paths, text="import tinypkg.engine\n\n\n")


# --- the selector ---------------------------------------------------------------------


def test_tests_the_declared_validation_names_are_not_selected_twice(tmp_path: Path) -> None:
    _importers_on_disk(tmp_path, "tests/test_a.py", "tests/test_b.py", "tests/sub/test_s.py")
    selection = neighbours.select_neighbour_tests(
        tmp_path,
        [ENGINE],
        ["python -m pytest tests/test_a.py -q", "python -m pytest tests/sub -q"],
    )
    assert selection.tests == ("tests/test_b.py",)


def test_a_single_declared_node_excuses_nothing(tmp_path: Path) -> None:
    _importers_on_disk(tmp_path, "tests/test_a.py")
    selection = neighbours.select_neighbour_tests(
        tmp_path, [ENGINE], ["python -m pytest tests/test_a.py::test_ok -q"]
    )
    assert "tests/test_a.py" in selection.tests


def test_the_ceiling_is_twelve_and_limit_zero_disables_the_selection(tmp_path: Path) -> None:
    _importers_on_disk(tmp_path, "tests/test_a.py")
    assert neighbours.MAX_NEIGHBOUR_TESTS == 12
    assert neighbours.DEFAULT_NEIGHBOUR_LIMIT <= neighbours.MAX_NEIGHBOUR_TESTS
    disabled = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [], limit=0)
    assert disabled.tests == () and disabled.reason == "neighbour_limit_zero"


def test_selection_is_deterministic(tmp_path: Path) -> None:
    paths = ["tests/test_z.py", "tests/test_m.py", "tests/test_a.py"]
    _importers_on_disk(tmp_path, *paths)
    first = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert first.tests == ("tests/test_a.py", "tests/test_m.py", "tests/test_z.py")
    assert first.reason == ""
    assert first.production_paths == (ENGINE,)
    assert neighbours.select_neighbour_tests(tmp_path, [ENGINE], []) == first


def test_selection_keeps_only_files_pytest_collects_by_default(tmp_path: Path) -> None:
    _importers_on_disk(
        tmp_path,
        "tests/runner_x_smoke.py",
        "tests/helper_x.py",
        "tests/test_kept.py",
        "tests/kept_test.py",
    )
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert selection.tests == ("tests/kept_test.py", "tests/test_kept.py")


def test_no_production_change_or_no_related_test_is_a_reason(tmp_path: Path) -> None:
    none = neighbours.select_neighbour_tests(tmp_path, ["tests/test_a.py", "README.md"], [])
    assert none.tests == () and none.reason == "no_changed_production_python"

    unrelated = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert unrelated.tests == () and unrelated.reason == "no_related_tests"


def test_selector_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise TypeError("unexpected")

    monkeypatch.setattr(neighbours, "_production_paths", boom)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert selection.tests == ()
    assert selection.reason == "neighbour_selection_failed:TypeError"


RATCHET = "tests/test_module_size_ratchet.py"


def test_invariant_test_is_selected_when_nothing_else_is(tmp_path: Path) -> None:
    _tests_on_disk(tmp_path, RATCHET)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [])
    assert selection.tests == (RATCHET,)
    assert selection.reason == ""
    assert selection.evidence()["invariant"] == [RATCHET]
    assert selection.evidence()["selected"] == [RATCHET]


def test_invariant_test_is_not_selected_without_changed_src_python(tmp_path: Path) -> None:
    _tests_on_disk(tmp_path, RATCHET)
    selection = neighbours.select_neighbour_tests(tmp_path, ["tests/test_a.py", "README.md"], [])
    assert selection.tests == () and selection.reason == "no_changed_production_python"


def test_invariant_test_named_by_the_declared_validation_is_not_duplicated(
    tmp_path: Path,
) -> None:
    _tests_on_disk(tmp_path, RATCHET)
    selection = neighbours.select_neighbour_tests(
        tmp_path, [ENGINE], [f"python -m pytest {RATCHET} -q"]
    )
    assert selection.tests == ()
    assert "invariant" not in selection.evidence()


def test_invariant_test_does_not_consume_the_neighbour_limit(tmp_path: Path) -> None:
    paths = [f"tests/test_n{index:02d}.py" for index in range(5)]
    _tests_on_disk(tmp_path, RATCHET)
    _importers_on_disk(tmp_path, *paths)
    selection = neighbours.select_neighbour_tests(tmp_path, [ENGINE], [], limit=3)
    assert selection.tests == (RATCHET, *paths)
    assert selection.deferred_tests == ()
    assert selection.evidence()["omitted"] == 0


# --- the run --------------------------------------------------------------------------


_CARD = {
    "allowed_writes": [ENGINE],
    "validation": ["python -m pytest tests/test_engine.py -q"],
    "validation_roles": ["generic"],
    "work_kind": "generic",
    RECEIPT_CARD_KEY: {"digest": "a"},
}
_SELECTION = neighbours.NeighbourSelection(
    tests=("tests/test_b.py", "tests/test_a.py"), reason="", limit=12,
    production_paths=(ENGINE,), related_count=2,
)
# NF-2026-02069: the width is explicit; 16 cores leave 12, so two files run -n 2.
# NF-2026-01001: rootdir and config are pinned to the tree the command runs in.
_COMMAND = (
    "python -m pytest -n 2 -rfEs --rootdir=. --config-file=pyproject.toml "
    "tests/test_b.py tests/test_a.py -q"
)


@pytest.fixture(autouse=True)
def _sixteen_cores(monkeypatch: pytest.MonkeyPatch) -> None:
    from aiworkhub import parallelism, platform_io

    monkeypatch.setattr(neighbours.os, "cpu_count", lambda: 16)
    # NF-2026-02434: pin the host facts the memory bound reads.
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: 16)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *a, **k: 1 << 40)


class _Runner:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, workspace: Any, authority: Any, route_metadata: Any) -> Any:
        self.calls.append((workspace, dict(authority), route_metadata))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _clock() -> Any:
    # A red run with parseable node ids re-runs them once (NF-2026-02070): two more ticks.
    ticks = iter([10.0, 12.5, 13.0, 14.0])
    return lambda: next(ticks)


def _run(runner: _Runner, selection: Any = _SELECTION) -> dict[str, Any]:
    return neighbours.run_neighbour_tests(
        selection, _CARD, run=runner, workspace="union", route_metadata={"r": 1},
        clock=_clock(),
    )


def test_passing_neighbours_record_the_selection_command_and_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib

    # The duration is the fake clock's; a real host-slot wait (parallel workers on
    # one host) would be added to it, so the slot is not taken here.
    monkeypatch.setattr(
        neighbours.host_heavy_slots, "hold",
        lambda *_args, **_kwargs: contextlib.nullcontext(None),
    )
    rows = [{"command": _COMMAND, "returncode": 0, "timed_out": False}]
    runner = _Runner(rows)
    evidence = _run(runner)
    assert evidence["selected"] == ["tests/test_b.py", "tests/test_a.py"]
    assert evidence["command"] == _COMMAND
    assert evidence["duration_seconds"] == 2.5
    assert evidence["validation"] == rows
    assert "reason" not in evidence
    [(workspace, authority, route)] = runner.calls
    assert workspace == "union" and route == {"r": 1}
    assert authority["validation"] == [_COMMAND]
    assert authority["allowed_writes"] == [ENGINE]
    for key in ("validation_roles", "work_kind", RECEIPT_CARD_KEY):
        assert key not in authority


def _refusal(runner: _Runner) -> dict[str, Any]:
    with pytest.raises(WorkspaceError) as excinfo:
        _run(runner)
    message = str(excinfo.value)
    assert message.startswith(neighbours.NEIGHBOUR_FAILURE_PREFIX)
    assert len(message) <= len(neighbours.NEIGHBOUR_FAILURE_PREFIX) + 4000
    return json.loads(message[len(neighbours.NEIGHBOUR_FAILURE_PREFIX):])


def test_failing_neighbour_refuses_naming_the_failed_test() -> None:
    row = {
        "command": _COMMAND,
        "returncode": 1,
        "stdout_tail": (
            "..F\nFAILED tests/test_a.py::test_contract - AssertionError: drift\n"
            "FAILED tests/test_a.py::test_contract - AssertionError: drift\n"
            "ERROR tests/test_b.py - ImportError\n1 failed, 2 passed\n"
        ),
    }
    detail = _refusal(_Runner(ValidationRunError("validation_failed:x", [row])))
    assert detail == {
        "tests": ["tests/test_b.py", "tests/test_a.py"],
        "failed": ["tests/test_a.py::test_contract", "tests/test_b.py"],
        # NF-2026-01001: the count of red nodes and how many were not listed.
        "failed_count": 2,
        "failed_omitted": 0,
        "first_failure": "FAILED tests/test_a.py::test_contract - AssertionError: drift",
        # NF-2026-02101: the still-red nodes were tried on canonical HEAD; a
        # workspace without a repository HEAD cannot excuse them, and says so.
        "base_red": False,
        "base_red_refused": (
            "base_unavailable:WorkspaceError:neighbour_canonical_head_unavailable"
        ),
        # NF-2026-02558: each reported node's own first error line.
        "failure_reasons": {
            "tests/test_a.py::test_contract": "AssertionError: drift",
            "tests/test_b.py": "ImportError",
        },
    }


def test_red_rows_or_no_rows_refuse_even_without_an_exception() -> None:
    detail = _refusal(_Runner([{"command": _COMMAND, "returncode": 0, "timed_out": True}]))
    assert detail["failed"] == [] and detail["first_failure"]
    assert _refusal(_Runner([]))["first_failure"] == "neighbour_validation_returned_no_rows"


def test_environment_refusal_is_not_a_pass() -> None:
    detail = _refusal(_Runner(WorkspaceError("validation_environment_blocked:x")))
    assert detail["first_failure"] == "validation_environment_blocked:x"


def test_empty_selection_runs_nothing_and_records_the_reason() -> None:
    runner = _Runner([])
    empty = neighbours.NeighbourSelection(tests=(), reason="index_missing", limit=12)
    evidence = _run(runner, empty)
    assert runner.calls == []
    assert evidence["selected"] == [] and evidence["reason"] == "index_missing"


# --- the accept_review lane -----------------------------------------------------------


def _accept_review_node() -> ast.FunctionDef:
    tree = ast.parse(
        Path(process_launcher_accept_review.__file__).read_text(encoding="utf-8")
    )
    return next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )


def _ancestors(root: ast.AST, target: ast.AST) -> list[ast.AST]:
    parents = {id(child): node for node in ast.walk(root) for child in ast.iter_child_nodes(node)}
    chain: list[ast.AST] = []
    node = target
    while id(node) in parents:
        node = parents[id(node)]
        chain.append(node)
    return chain


def _call_named(fn: ast.FunctionDef, name: str) -> ast.Call:
    return next(
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == name
    )


def test_accept_review_imports_the_lane_inside_the_function() -> None:
    fn = _accept_review_node()
    assert any(
        isinstance(node, ast.ImportFrom)
        and any(alias.name == "accept_neighbour_tests" for alias in node.names)
        for node in ast.walk(fn)
    )


def test_a_selection_forces_the_combined_tree_and_a_failure_refuses_the_accept() -> None:
    fn = _accept_review_node()
    run_call = _call_named(fn, "run_neighbour_tests")
    chain = _ancestors(fn, run_call)
    # run_neighbour_tests now lives in the nested _validate_combined_tree ...
    assert any(
        isinstance(node, ast.FunctionDef) and node.name == "_validate_combined_tree"
        for node in chain
    )
    # ... and the gate moved into the nested _combined_tree_required.
    gate = next(
        node for node in ast.walk(fn)
        if isinstance(node, ast.FunctionDef) and node.name == "_combined_tree_required"
    )
    gate_source = ast.unparse(gate)
    assert "combined_tree_required" in gate_source
    assert "neighbour_selection.tests" in gate_source
    lane = next(
        node for node in ast.walk(fn)
        if isinstance(node, ast.IfExp)
        and ast.unparse(node.test) == "_combined_tree_required()"
        and ast.unparse(node.body) == "_validate_combined_tree()"
    )
    # The run uses the accept's own runner on the union workspace ...
    keywords = {kw.arg: ast.unparse(kw.value) for kw in run_call.keywords}
    assert keywords["run"] == "_run_declared_validations"
    assert keywords["workspace"] == "union_workspace"
    # ... and its WorkspaceError lands in the handler that keeps the card in review.
    assert any(
        isinstance(node, ast.Try)
        and any(
            handler.type is not None and ast.unparse(handler.type) == "WorkspaceError"
            for handler in node.handlers
        )
        for node in _ancestors(fn, lane)
    )
    select_call = _call_named(fn, "select_neighbour_tests")
    assert select_call.lineno < lane.lineno


def test_accept_review_records_neighbour_evidence_on_the_combined_tree_and_gate() -> None:
    source = ast.unparse(_accept_review_node())
    assert "combined_tree['neighbour_tests'] = neighbour_tests" in source
    assert "quality_gate['neighbour_tests'] = neighbour_tests" in source


# --- NF-2026-02319: an env-skipped green neighbour row is evidence, not a refusal --------

_ENV_SKIP_ITEM = {
    "location": "tests/test_lifecycle_canary_golden_path.py:236",
    "count": 1,
    "reason": "APPCONTAINER_SKIP",
}


def _env_skip_row(**extra: Any) -> dict[str, Any]:
    # The skip audit's rewrite of a green pytest row (pytest itself exited 0).
    row: dict[str, Any] = {"command": _COMMAND, "returncode": 0, "timed_out": False, "stdout": ""}
    row.update(env_skip_row_fields([dict(_ENV_SKIP_ITEM)]))
    row.update(extra)
    return row


def test_env_skip_only_red_run_raised_as_validation_run_error_is_not_a_refusal() -> None:
    row = _env_skip_row()
    runner = _Runner(ValidationRunError("validation_failed:rc=None", [row]))
    evidence = _run(runner)
    assert evidence["env_skipped"] == [_ENV_SKIP_ITEM]
    assert evidence["validation"] == [row]
    assert "neighbour_rerun" not in evidence and "neighbour_flaky_rerun" not in evidence
    assert len(runner.calls) == 1


def test_env_skip_only_red_run_returned_as_rows_is_not_a_refusal() -> None:
    row = _env_skip_row()
    runner = _Runner([row])
    evidence = _run(runner)
    assert evidence["env_skipped"] == [_ENV_SKIP_ITEM]
    assert evidence["validation"] == [row]
    assert len(runner.calls) == 1


def test_env_skip_row_beside_a_real_failure_still_refuses_with_neighbour_tests_failed() -> None:
    failed = {"command": _COMMAND, "returncode": 1, "timed_out": False, "stdout": ""}
    runner = _Runner([_env_skip_row(), failed])
    with pytest.raises(WorkspaceError, match="neighbour_tests_failed:"):
        _run(runner)


def test_env_skip_shaped_row_with_a_nonzero_pytest_returncode_still_refuses() -> None:
    runner = _Runner([_env_skip_row(pytest_returncode=1)])
    with pytest.raises(WorkspaceError, match="neighbour_tests_failed:"):
        _run(runner)


def test_env_skip_row_that_timed_out_still_refuses() -> None:
    runner = _Runner([_env_skip_row(timed_out=True)])
    with pytest.raises(WorkspaceError, match="neighbour_tests_failed:"):
        _run(runner)
