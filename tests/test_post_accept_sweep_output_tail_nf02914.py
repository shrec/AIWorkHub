"""NF-2026-02914: the post-accept sweep keeps pytest's real output and stops holding forever.

Every sweep since at least 8 runs recorded ``red`` / ``failures_unparsed`` with
``failed=[]``: the attempt's tail was the runner's ``ValidationRunError`` reason, which
starts with the whole pytest argv (thousands of node ids) and is cut before any pytest
output, so no node was named and the auto-accept lane stayed held. These tests drive the
sweep with injected executors and runners (no pytest subprocess):

* a red whose reason echoes a long argv but whose rows carry the ``-rfEs`` summary names
  those nodes, with the tail and failure text taken from the rows;
* through the production executor, the owner's refusal (no rows, ``first_failure`` the
  argv-led reason) is named from the rows the executor captured;
* the sweep's pytest run passes its node ids through an argfile and its command is short;
* a red still unnamed after its rerun is narrowed per file: named nodes hold, nothing
  named is an environment outcome with the measured cause that never holds.
"""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

_HEAD = "e" * 40
_A = "tests/test_alpha.py"
_B = "tests/test_beta.py"
_NODE = f"{_B}::test_breaks"
_GREEN = {"passed": True, "sweep_head": _HEAD}
_MANY = [f"tests/test_m{index % 50:02d}.py::test_case_{index}" for index in range(5000)]
_SUMMARY = "\n".join([
    "collected 5000 items",
    "=================== FAILURES ===================",
    "_______________ test_breaks _______________",
    f"{_B}:12: in test_breaks",
    "E   AssertionError: boom",
    "=========== short test summary info ============",
    f"FAILED {_NODE} - AssertionError: boom",
    "======= 1 failed, 4999 passed in 81.20s =======",
])


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


def _enqueue(hub: Path, request_id: str, tests: list[str]) -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_HEAD,
        changed_paths=[f"src/{request_id}.py"], tests=tests, promoted_commit=_HEAD,
    )


def _long_reason(tests: list[str], stdout: str) -> str:
    """The shared runner reason shape: ``validation_failed:<argv>:rc=..:stdout=..:stderr=``."""
    argv = neighbours.neighbour_command(tests, tree=".")
    flat = stdout[-1000:].replace("\n", "\\n")
    return f"validation_failed:{argv}:rc=1:stdout={flat}:stderr="


def _unnamed() -> WorkspaceError:
    detail = {"tests": [], "failed": [], "failed_count": 0, "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


def _named(*nodes: str) -> WorkspaceError:
    detail = {"tests": [], "failed": list(nodes), "failed_count": len(nodes), "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


class _Scripted:
    """Answers each call from ``outcomes``; the serial variant shares the script."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, ...]] = []
        self.serial_calls: list[tuple[str, ...]] = []

        def serial_variant(tests: tuple[str, ...]) -> Any:
            return self._answer(tests, self.serial_calls)

        setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
        setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def _answer(self, tests: tuple[str, ...], record: list[tuple[str, ...]]) -> Any:
        record.append(tests)
        if not self.outcomes:
            pytest.fail(f"unexpected extra run of {tests}")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def __call__(self, tests: tuple[str, ...]) -> Any:
        return self._answer(tests, self.calls)


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


# --- naming from the rows, never from the reason ---------------------------------------


def test_a_long_argv_reason_with_summary_rows_names_the_rows_failures() -> None:
    tests = [*_MANY[:1999], _NODE]
    rows = [{
        "command": neighbours.neighbour_command(tests, tree="."), "returncode": 1,
        "stdout_tail": _SUMMARY, "stderr_tail": "",
    }]
    error = ValidationRunError(_long_reason(tests, _SUMMARY), rows)
    assert str(error).startswith("validation_failed:python -m pytest")
    assert len(str(error)) > 50_000  # thousands of node ids before any output

    def execute(_tests: tuple[str, ...]) -> Any:
        raise error

    status, failed, cause, _evidence, _complete, tail, text = sweep._execute_detailed(
        execute, tuple(tests)
    )
    assert (status, failed, cause) == (sweep.STATUS_RED, [_NODE], "neighbour_tests_failed")
    assert f"FAILED {_NODE}" in tail and "validation_failed" not in tail
    assert "test_case_0 " not in tail and len(tail) <= sweep.MAX_OUTPUT_TAIL_CHARS
    assert text.splitlines() == ["_______________ test_breaks _______________",
                                 "E   AssertionError: boom"]


def test_a_refusal_whose_first_failure_echoes_the_argv_never_records_it() -> None:
    reason = _long_reason(_MANY, "")
    detail = {"tests": [], "failed": [], "failed_count": 0, "first_failure": reason[:500]}
    refusal = WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))

    def execute(_tests: tuple[str, ...]) -> Any:
        raise refusal

    status, failed, cause, _evidence, _complete, tail, text = sweep._execute_detailed(
        execute, tuple(_MANY)
    )
    assert (status, failed, cause) == (sweep.STATUS_RED, [], "failures_unparsed")
    assert tail == "" and text == ""


def test_traceback_headers_name_selected_nodes_only() -> None:
    output = "\n".join([
        "_____________ TestGroup.test_one[a.b] _____________",
        "src/aiworkhub/thing.py:3: in helper",
        f"{_A}:7: AssertionError",
        "_____________ ERROR collecting tests/test_gamma.py _____________",
        "_____________ test_elsewhere _____________",
        "tests/test_unselected.py:2: in test_elsewhere",
    ])
    named = sweep._output_failures(output, (_A, "tests/test_gamma.py"))
    assert named == [f"{_A}::TestGroup::test_one[a.b]", "tests/test_gamma.py"]


# --- the production executor: captured rows and the argfile -----------------------------


class _Owner:
    """Stand-ins: a checkout, and the owner's runner refusing the way the real one does.

    The real refusal carries no rows and its ``first_failure`` is the runner's reason.
    """

    def __init__(self, tree: Path, stdout: str) -> None:
        self.tree = tree
        self.stdout = stdout
        self.commands: list[str] = []
        self.argfiles: list[list[str]] = []

    @contextlib.contextmanager
    def base(self, _anchor: Any, _card: Any) -> Iterator[SimpleNamespace]:
        yield SimpleNamespace(path=self.tree, repo=self.tree, base_oid=_HEAD)

    def run(self, workspace: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        token = command.rsplit(" ", 2)[-2]
        if token.startswith("@"):
            text = (Path(workspace.path) / token[1:]).read_text(encoding="utf-8")
            self.argfiles.append(text.splitlines())
        rows = [{"command": command, "returncode": 1, "stdout_tail": self.stdout,
                 "stderr_tail": ""}]
        tests = list(self.argfiles[-1]) if self.argfiles else []
        raise ValidationRunError(_long_reason(tests or _MANY, self.stdout), rows)

    def run_neighbour_tests(self, selection: Any, card: Any, *, run: Any, workspace: Any,
                            route_metadata: Any, base_workspace: Any) -> dict[str, Any]:
        command = neighbours.neighbour_command(
            selection.tests, tree=neighbours._tree_root(workspace)
        )
        try:
            run(workspace, {"validation": [command]}, route_metadata)
        except ValidationRunError as exc:
            detail = {
                "tests": list(selection.tests)[:20], "failed": [], "failed_count": 0,
                "failed_omitted": 0, "first_failure": str(exc)[:500],
            }
            raise WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail)) from exc
        return selection.evidence()


def _production(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str
) -> tuple[Any, _Owner]:
    tree = tmp_path / "tree"
    tree.mkdir()
    owner = _Owner(tree, stdout)
    monkeypatch.setattr(neighbours, "base_commit_workspace", owner.base)
    monkeypatch.setattr(neighbours, "run_neighbour_tests", owner.run_neighbour_tests)
    monkeypatch.setattr(neighbours, "_tree_root", lambda workspace: str(workspace.path))
    monkeypatch.setattr(sweep, "_argfile_unsupported", lambda: "")
    return sweep.neighbour_executor(tree, {"validation": []}, owner.run, {}), owner


def test_production_refusal_is_named_from_the_captured_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests = (*_MANY[:99], _NODE)
    execute, owner = _production(monkeypatch, tmp_path, _SUMMARY)
    with pytest.raises(WorkspaceError) as caught:
        execute(tests)
    rows = getattr(caught.value, sweep.ROWS_ATTR)
    assert rows[-1]["stdout_tail"] == _SUMMARY
    status, failed, cause, _evidence, _complete, tail, text = sweep._execute_detailed(
        execute, tests
    )
    assert (status, failed, cause) == (sweep.STATUS_RED, [_NODE], "neighbour_tests_failed")
    assert f"FAILED {_NODE}" in tail and "validation_failed" not in tail
    assert "E   AssertionError: boom" in text
    assert len(owner.commands) == 2


def test_the_sweep_passes_its_node_ids_through_an_argfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    execute, owner = _production(monkeypatch, tmp_path, _SUMMARY)
    with pytest.raises(WorkspaceError):
        execute(tuple(_MANY))
    [command] = owner.commands
    inline = neighbours.neighbour_command(_MANY, tree=str(owner.tree))
    assert len(inline) > 100_000 and len(command) < 400
    token = command.rsplit(" ", 2)[-2]
    assert command == neighbours.argfile_command(inline, _MANY, token[1:])
    assert token.startswith("@" + sweep.ARGFILE_DIRECTORY.as_posix() + "/")
    assert owner.argfiles == [_MANY]
    # Request-scoped: the argfile is gone once its run returned.
    assert not list((owner.tree / sweep.ARGFILE_DIRECTORY).glob("*"))
    serial = getattr(execute, sweep.SERIAL_VARIANT_ATTR)
    with pytest.raises(WorkspaceError):
        serial(tuple(_MANY))
    serial_inline = neighbours.neighbour_command(_MANY, serial=True, tree=str(owner.tree))
    assert owner.commands[1] == neighbours.argfile_command(
        serial_inline, _MANY, owner.commands[1].rsplit(" ", 2)[-2][1:]
    )
    assert owner.argfiles[1] == _MANY


def test_argfile_command_refuses_foreign_shapes() -> None:
    tests = [_A, _B]
    command = neighbours.neighbour_command(tests, tree=".")
    assert neighbours.argfile_command(command, tests, "x/args.txt") == (
        command[: -len(f" {_A} {_B} -q")] + " @x/args.txt -q"
    )
    assert neighbours.argfile_command("make check", tests, "x/args.txt") is None
    assert neighbours.argfile_command(command, [], "x/args.txt") is None
    assert neighbours.argfile_command(command, tests, "../escape.txt") is None
    assert neighbours.argfile_command(command, tests, "has space.txt") is None


def test_an_old_pytest_keeps_the_argv_inline_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "8.1.2")
    assert sweep._argfile_unsupported() == "argfile_unsupported:pytest_8.1.2"
    state: dict[str, Any] = {}

    def run(*_args: Any) -> list[dict[str, Any]]:
        return []

    base = SimpleNamespace(path=tmp_path)
    assert sweep._argfile_run(run, (_A,), base, state) is run
    assert state == {"used": False, "reason": "argfile_unsupported:pytest_8.1.2"}


# --- narrowing a red that names nothing -------------------------------------------------


def test_an_unnamed_red_is_narrowed_per_file_and_holds_what_it_names(hub: Path) -> None:
    _enqueue(hub, "r1", [_A, _B])
    # NF-2026-03013: narrowed at once, without a serial rerun of the whole union first.
    execute = _Scripted(_unnamed(), _GREEN, _named(_NODE))
    result = sweep.run_sweep(hub, execute=execute)
    assert execute.serial_calls == [(_A,), (_B,)]
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "neighbour_tests_failed" and result["attempt_count"] == 3
    assert sweep.hold_state(hub)["failing_tests"] == [_NODE]
    record = _record(hub, result)
    assert [run["status"] for run in record[sweep.NARROWED_KEY]] == [
        sweep.STATUS_GREEN, sweep.STATUS_RED,
    ]
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [_NODE]


def _crashed() -> ValidationRunError:
    return ValidationRunError("validation_failed:x", [{
        "command": "python -m pytest", "returncode": 3, "stdout_tail": "INTERNALERROR> boom",
    }])


def test_nothing_named_after_narrowing_is_environment_and_releases_an_unnamed_hold(
    hub: Path,
) -> None:
    # The measured stuck state: a hold that names no test, waiting on its entry.
    _enqueue(hub, "r1", [_A, _B])
    assert sweep._write_hold(
        hub, sweep.STATUS_RED, "s0", "evidence/s0.json", [], [],
        clear_requires=["r1"], cause="failures_unparsed", unaccounted=[_A, _B],
    ) == ""
    execute = _Scripted(_unnamed(), _crashed(), RuntimeError("checkout vanished"))
    result = sweep.run_sweep(hub, execute=execute)
    assert len(execute.serial_calls) == 2  # NF-2026-03013: per file, no union rerun
    assert result["status"] == sweep.STATUS_ENVIRONMENT
    assert result["cause"] == f"{sweep.CAUSE_UNNAMED_AFTER_NARROWING}:failures_unparsed"
    assert result["hold"] is False and sweep.hold_state(hub) is None
    record = _record(hub, result)
    assert record["needfix"]["category"] == "environment"
    runs = record[sweep.NARROWED_KEY]
    assert [run["cause"] for run in runs] == [
        "failures_unparsed", "sweep_unrunnable:RuntimeError",
    ]
    assert runs[0]["last_output_line"] == "INTERNALERROR> boom"
    assert sweep.queued_entries(hub) == []


def test_an_unnamed_environment_outcome_never_clears_a_hold_naming_failures(hub: Path) -> None:
    # An earlier named red left a hold that requires its re-check entry to drain.
    _enqueue(hub, "r1", [_A, _B])
    sweep.run_sweep(hub, execute=_Scripted(_named(_NODE), _named(_NODE), _named(_NODE)))
    [recheck] = sweep.queued_entries(hub)
    _enqueue(hub, "r2", [_A, _B])
    execute = _Scripted(_unnamed(), _unnamed(), _crashed(), _crashed())
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_ENVIRONMENT
    # Nothing proved _NODE green: the hold and its re-check entry stay; r2 drains.
    assert result["hold"] is True and result["named_hold_kept"] is True
    hold = sweep.hold_state(hub)
    assert hold is not None and hold["failing_tests"] == [_NODE]
    assert [entry["request_id"] for entry in sweep.queued_entries(hub)] == [
        recheck["request_id"]
    ]


def test_an_unrunnable_rerun_of_an_unnamed_red_keeps_the_first_red(hub: Path) -> None:
    _enqueue(hub, "r1", [_A])
    result = sweep.run_sweep(hub, execute=_Scripted(_unnamed(), RuntimeError("gone")))
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "failures_unparsed" and result["attempt_count"] == 2


def test_narrowing_whose_runs_never_ran_is_unrunnable_and_holds(hub: Path) -> None:
    _enqueue(hub, "r1", [_A, _B])
    execute = _Scripted(_unnamed(), RuntimeError("gone"), RuntimeError("gone"))
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_UNRUNNABLE and result["hold"] is True
    assert result["cause"] == "narrowing_unrunnable:sweep_unrunnable:RuntimeError"
    assert [entry["request_id"] for entry in sweep.queued_entries(hub)] == ["r1"]


def test_every_narrowed_run_green_is_green(hub: Path) -> None:
    _enqueue(hub, "r1", [_A, _B])
    result = sweep.run_sweep(hub, execute=_Scripted(_unnamed(), _GREEN, _GREEN))
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_NARROWED_GREEN and result["hold"] is False


def test_narrowing_is_bounded() -> None:
    files = [f"tests/test_f{index:03d}.py" for index in range(5 * sweep.MAX_NARROW_RUNS + 3)]
    groups = sweep._narrow_groups(files)
    assert len(groups) <= sweep.MAX_NARROW_RUNS
    assert [test for group in groups for test in group] == files
    assert sweep._narrow_groups([f"{_A}::test_x", f"{_A}::test_y"]) == [
        (f"{_A}::test_x",), (f"{_A}::test_y",),
    ]


def test_an_environment_outcome_never_excuses_an_unreadable_entry(hub: Path) -> None:
    _enqueue(hub, "r1", [_A])
    broken = sweep.runtime_dir(hub) / "queue" / "zz-broken.json"
    broken.write_text("{not json", encoding="utf-8")
    result = sweep.run_sweep(hub, execute=_Scripted(_unnamed(), _unnamed()))
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert result["cause"] == "unreadable_queue_entry"
