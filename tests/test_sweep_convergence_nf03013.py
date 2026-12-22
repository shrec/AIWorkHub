"""NF-2026-03013: the post-accept neighbour sweep converges.

Measured (2026-12-22, 64 sweeps): 56 red, 37 ``failures_unparsed``; the re-checked union
grew 74 -> 7262 ids. The latest parallel argfile run printed ``bringing up nodes... no
tests ran in 2.34s`` on a 1971-file union, was recorded red, and its serial rerun of the
whole union took 6417 s, while the most-failing files pass alone.

Why the parallel run collected nothing: NOT reproduced. What the measurement proves:

* not the argfile form: :func:`test_argfile_reaches_pytest_with_and_without_xdist` runs
  the real ``python -m pytest -n 2 ... @.pytest_cache/aiworkhub-sweep-args/<f> -q`` in
  this sandbox (AppContainer) and it collects and passes every listed test, and in
  production the serial rerun of the same argfile collected the whole union;
* not stale node ids: pytest's "not found" check would have aborted the serial run too;
* the owner already measured the same glitch on parallel finalization runs
  (NF-2026-02637: a zero-collection ``-n N`` row, green on its serial retry), so it
  belongs to the parallel (xdist) launch in this lane, not to the sweep's argv.

Fixed as a latent defect (it cannot itself print ``no tests ran``): :func:`sweep._argfile_run`
and :func:`sweep._serial_run` matched the owner's command by exact string, but the owner
builds it after its host-slot wait with ``neighbour_width`` sampling idle cores again, so a
width drift silently skipped the argfile (inline argv) or ran the "serial" rerun under
xdist. Both now match the owner's command by its width-free shape.

So the sweep no longer depends on that path to judge anything: a zero-test run is an
infrastructure outcome, and an unnamed red (or a zero-test first run) is resolved by
per-file ``-n 0`` runs executed in parallel, holding only on names confirmed alone.

Existing sweep tests changed (each asserted a serial rerun of the whole union as attempt
2, which an unnamed or incompletely named red no longer gets -- it is narrowed per file):

* nf02643: ``test_red_then_named_red_keeps_the_hold_with_those_names``,
  ``test_a_capped_name_list_reruns_the_whole_union`` (renamed
  ``test_a_capped_name_list_is_narrowed_per_file``),
  ``test_lastfailed_and_environment_suspects_name_an_otherwise_unnamed_red``;
* nf02805: ``test_names_not_known_complete_are_never_isolated``,
  ``test_every_non_green_attempt_carries_failure_text_from_the_full_output``;
* nf02668: ``test_a_red_that_reproduces_on_the_rerun_is_narrowed_and_holds_what_it_names``;
* nf02914: ``test_an_unnamed_red_is_narrowed_per_file_and_holds_what_it_names``,
  ``test_nothing_named_after_narrowing_is_environment_and_releases_an_unnamed_hold``,
  ``test_narrowing_whose_runs_never_ran_is_unrunnable_and_holds``,
  ``test_every_narrowed_run_green_is_green``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub.worker_workspace import ValidationRunError, WorkspaceError

_HEAD = "c" * 40
_ACC = "a" * 40
_GREEN = {"passed": True, "sweep_head": _HEAD}
_ZERO_TAIL = "bringing up nodes...\n\nno tests ran in 2.34s\n"


@pytest.fixture()
def hub(tmp_path: Path) -> Path:
    root = tmp_path / "hub"
    root.mkdir()
    return root


@pytest.fixture(autouse=True)
def _canonical_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sweep, "_head_oid", lambda _repo: _HEAD)


def _enqueue(hub: Path, tests: list[str], request_id: str = "r1") -> None:
    sweep.enqueue(
        hub, request_id=request_id, task_id="t-" + request_id, canonical_head=_ACC,
        changed_paths=[f"src/{request_id}.py"], tests=tests, promoted_commit=_HEAD,
    )


def _record(hub: Path, result: dict[str, Any]) -> dict[str, Any]:
    return json.loads((hub / result["evidence_path"]).read_text(encoding="utf-8"))


def _zero_ran() -> ValidationRunError:
    """The measured run: pytest exit 5, ``no tests ran``, no node named."""
    return ValidationRunError("validation_failed:x", [{
        "command": "python -m pytest -n 8 @args -q", "returncode": 5,
        "stdout_tail": _ZERO_TAIL,
    }])


def _unnamed() -> WorkspaceError:
    detail = {"tests": [], "failed": [], "failed_count": 0, "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


def _named(*nodes: str) -> WorkspaceError:
    detail = {"tests": [], "failed": list(nodes), "failed_count": len(nodes), "failed_omitted": 0}
    return WorkspaceError(neighbours.NEIGHBOUR_FAILURE_PREFIX + json.dumps(detail))


class _Keyed:
    """An executor answering by the exact test tuple: safe to call from many threads."""

    def __init__(self, answers: dict[tuple[str, ...], Any], default: Any, workers: int) -> None:
        self.answers, self.default = answers, default
        self.lock = threading.Lock()
        self.calls: list[tuple[str, ...]] = []
        self.threads: set[str] = set()
        setattr(self, sweep.NARROW_WORKERS_ATTR, workers)

        def serial_variant(tests: tuple[str, ...]) -> Any:
            return self(tests)

        setattr(serial_variant, sweep.SERIAL_STATE_ATTR, {"serial": True, "reason": ""})
        setattr(self, sweep.SERIAL_VARIANT_ATTR, serial_variant)

    def __call__(self, tests: tuple[str, ...]) -> Any:
        with self.lock:
            self.calls.append(tests)
            self.threads.add(threading.current_thread().name)
        time.sleep(0.01)  # lets parallel calls overlap
        outcome = self.answers.get(tests, self.default)
        if callable(outcome) and not isinstance(outcome, dict):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def _without_durations(attempts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in row.items() if k != "duration_seconds"} for row in attempts]


# --- (1) a run that ran zero tests is neither red nor green -----------------------------


def test_a_zero_test_run_is_inconclusive_with_a_named_cause() -> None:
    tests = ("tests/test_a.py", "tests/test_b.py")

    def execute(_tests: tuple[str, ...]) -> Any:
        raise _zero_ran()

    status, failed, cause, _evidence, complete, _tail, _text, infra = sweep._execute_outcome(
        execute, tests
    )
    assert status == sweep.STATUS_INCONCLUSIVE
    assert status not in (sweep.STATUS_RED, sweep.STATUS_GREEN)
    assert cause == f"{sweep.CAUSE_INFRASTRUCTURE}:{sweep.CAUSE_NO_TESTS_RAN}"
    assert cause == "sweep_infrastructure:no_tests_ran"
    assert failed == [] and complete is False and infra == sweep.CAUSE_NO_TESTS_RAN


def test_an_ordinary_unnamed_red_is_still_red() -> None:
    # Exit 1 with no summary is not a zero-test run: unknown never becomes inconclusive.
    def execute(_tests: tuple[str, ...]) -> Any:
        raise ValidationRunError("validation_failed:x", [{
            "command": "python -m pytest", "returncode": 1, "stdout_tail": "boom",
        }])

    status, _failed, cause, *_rest = sweep._execute_outcome(execute, ("tests/test_a.py",))
    assert (status, cause) == (sweep.STATUS_RED, "failures_unparsed")


def test_a_zero_test_sweep_sets_no_hold_and_keeps_the_union_pending(hub: Path) -> None:
    files = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    _enqueue(hub, files)
    # The first run and every per-file run collect nothing.
    execute = _Keyed({}, _zero_ran, workers=1)
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_INCONCLUSIVE
    assert result["cause"] == f"{sweep.CAUSE_INFRASTRUCTURE}:{sweep.CAUSE_NO_TESTS_RAN}"
    assert result["hold"] is False and sweep.hold_state(hub) is None
    assert result["drained_count"] == 0
    assert [entry["request_id"] for entry in sweep.queued_entries(hub)] == ["r1"]
    record = _record(hub, result)
    assert "needfix" not in record
    assert {row["status"] for row in record["attempts"]} == {sweep.STATUS_INCONCLUSIVE}
    assert {row[sweep.INFRASTRUCTURE_KEY] for row in record["attempts"]} == {
        sweep.CAUSE_NO_TESTS_RAN
    }
    # Resolved per file, never by one serial rerun of the whole union.
    assert execute.calls == [tuple(files), *((name,) for name in files)]


def test_a_zero_test_first_run_resolved_green_per_file_drains(hub: Path) -> None:
    files = ["tests/test_a.py", "tests/test_b.py"]
    _enqueue(hub, files)
    execute = _Keyed({tuple(files): _zero_ran}, _GREEN, workers=2)
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_GREEN
    assert result["cause"] == sweep.CAUSE_NARROWED_GREEN
    record = _record(hub, result)
    assert record["attempts"][0]["status"] == sweep.STATUS_INCONCLUSIVE
    assert record[sweep.ISOLATED_GREEN_FILES_KEY] == files
    assert sweep.queued_entries(hub) == []


# --- (2) an unparsed red is narrowed per file, in parallel, deterministically -----------


def _sweep_with(hub: Path, workers: int) -> tuple[dict[str, Any], dict[str, Any], _Keyed]:
    files = [f"tests/test_f{index}.py" for index in range(6)]
    red_one, red_four = f"{files[1]}::test_x", f"{files[4]}::test_y"
    _enqueue(hub, files)
    execute = _Keyed(
        {tuple(files): _unnamed, (files[1],): _named(red_one), (files[4],): _named(red_four)},
        _GREEN, workers=workers,
    )
    result = sweep.run_sweep(hub, execute=execute)
    return result, _record(hub, result), execute


def test_parallel_narrowing_equals_the_sequential_order(tmp_path: Path) -> None:
    (tmp_path / "one").mkdir()
    (tmp_path / "four").mkdir()
    sequential, seq_record, seq_exec = _sweep_with(tmp_path / "one", 1)
    parallel, par_record, par_exec = _sweep_with(tmp_path / "four", 4)
    assert len(par_exec.threads) > 1  # the per-file runs really ran on several threads
    assert seq_exec.threads == {threading.current_thread().name}
    for key in ("status", "cause", "failed_count", "attempt_count", "hold"):
        assert sequential[key] == parallel[key]
    assert sequential["status"] == sweep.STATUS_RED and sequential["attempt_count"] == 7
    assert _without_durations(seq_record["attempts"]) == _without_durations(par_record["attempts"])
    assert seq_record[sweep.ISOLATED_GREEN_FILES_KEY] == par_record[sweep.ISOLATED_GREEN_FILES_KEY]
    assert seq_record["needfix"]["failing_tests"] == par_record["needfix"]["failing_tests"] == [
        "tests/test_f1.py::test_x", "tests/test_f4.py::test_y",
    ]


def test_narrow_workers_come_from_cores_with_headroom() -> None:
    assert sweep.core_narrow_workers(8) == 6
    assert sweep.core_narrow_workers(4) == 3
    assert sweep.core_narrow_workers(2) == 1 and sweep.core_narrow_workers(1) == 1
    cores = os.cpu_count() or 1
    assert sweep.core_narrow_workers() <= max(1, cores - 1)
    # Only an executor that declares itself thread-safe runs in parallel.
    assert sweep._narrow_workers(object()) == 1
    assert sweep._narrow_workers(SimpleNamespace(**{sweep.NARROW_WORKERS_ATTR: 3})) == 3
    assert sweep._narrow_workers(SimpleNamespace(**{sweep.NARROW_WORKERS_ATTR: lambda: 5})) == 5
    assert sweep._narrow_workers(SimpleNamespace(**{sweep.NARROW_WORKERS_ATTR: 0})) == 1


# --- (3) a hold names only tests confirmed red in isolation ------------------------------


def _many_files() -> list[str]:
    # More files than MAX_NARROW_RUNS: the first level merges them into groups.
    return [f"tests/test_g{index:02d}.py" for index in range(sweep.MAX_NARROW_RUNS + 4)]


def test_a_genuine_failure_is_confirmed_alone_and_still_holds(hub: Path) -> None:
    files = _many_files()
    node = f"{files[3]}::test_breaks"
    _enqueue(hub, files)
    groups = sweep._narrow_groups(tuple(files))
    red_group = next(group for group in groups if files[3] in group)
    assert len(red_group) > 1
    execute = _Keyed(
        {tuple(files): _unnamed, red_group: _named(node), (files[3],): _named(node)},
        _GREEN, workers=3,
    )
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED and result["hold"] is True
    assert sweep.hold_state(hub)["failing_tests"] == [node]
    # The group's complete names: only the named file ran alone.
    assert (files[3],) in execute.calls
    assert not any(call == (name,) for name in files if name != files[3] for call in execute.calls)
    record = _record(hub, result)
    green = record[sweep.ISOLATED_GREEN_FILES_KEY]
    assert files[3] not in green and set(green) == set(files) - {files[3]}
    # Isolated-green files leave the pending union: only the confirmed node is re-queued.
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [node]


def test_a_file_green_alone_never_holds(hub: Path) -> None:
    files = _many_files()
    node = f"{files[3]}::test_polluted"
    _enqueue(hub, files)
    red_group = next(group for group in sweep._narrow_groups(tuple(files)) if files[3] in group)
    execute = _Keyed({tuple(files): _unnamed, red_group: _named(node)}, _GREEN, workers=3)
    result = sweep.run_sweep(hub, execute=execute)
    # Red in its group, green alone: not confirmed, so no hold and the union drains.
    assert result["status"] == sweep.STATUS_GREEN and result["hold"] is False
    assert sweep.hold_state(hub) is None and sweep.queued_entries(hub) == []
    assert files[3] in _record(hub, result)[sweep.ISOLATED_GREEN_FILES_KEY]


def test_an_unnamed_red_group_is_split_into_every_file(hub: Path) -> None:
    files = _many_files()
    node = f"{files[5]}::test_breaks"
    _enqueue(hub, files)
    red_group = next(group for group in sweep._narrow_groups(tuple(files)) if files[5] in group)
    execute = _Keyed(
        {tuple(files): _unnamed, red_group: _unnamed, (files[5],): _named(node)},
        _GREEN, workers=2,
    )
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_RED
    assert sweep.hold_state(hub)["failing_tests"] == [node]
    for name in red_group:
        assert (name,) in execute.calls
    [recheck] = sweep.queued_entries(hub)
    assert recheck["tests"] == [node]


def test_files_past_the_isolation_cap_stay_pending_and_never_turn_green(
    hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sweep, "MAX_ISOLATED_RUNS", 1)
    files = _many_files()
    _enqueue(hub, files)
    execute = _Keyed({tuple(files): _unnamed}, _unnamed, workers=1)
    # Every group red and unnamed; only one file may run alone and it is green.
    first = sweep._narrow_groups(tuple(files))[0]
    execute.answers[(first[0],)] = _GREEN
    result = sweep.run_sweep(hub, execute=execute)
    assert result["status"] == sweep.STATUS_INCONCLUSIVE
    assert result["cause"] == f"{sweep.CAUSE_INFRASTRUCTURE}:isolation_capped"
    assert [entry["request_id"] for entry in sweep.queued_entries(hub)] == ["r1"]


# --- the argfile / serial command survive a width drift ---------------------------------


def test_argfile_and_serial_forms_survive_a_width_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests = ("tests/test_a.py", "tests/test_b.py")
    base = SimpleNamespace(path=tmp_path)
    seen: list[list[str]] = []

    def run(_workspace: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        seen.append(list(authority["validation"]))
        return []

    monkeypatch.setattr(neighbours, "neighbour_width", lambda _tests: 2)
    argfile_state: dict[str, Any] = {}
    serial_state: dict[str, Any] = {}
    runner = sweep._serial_run(
        sweep._argfile_run(run, tests, base, argfile_state), tests, base, serial_state
    )
    # The owner samples the width again after its slot wait: now 5.
    monkeypatch.setattr(neighbours, "neighbour_width", lambda _tests: 5)
    command = neighbours.neighbour_command(tests, tree=tmp_path)
    assert " -n 5 " in command
    runner(None, {"validation": [command]}, {})
    [[built]] = seen
    assert built.startswith("python -m pytest -n 0 ")
    assert f"@{sweep.ARGFILE_DIRECTORY.as_posix()}/" in built and built.endswith(" -q")
    assert tests[0] not in built
    assert serial_state["serial"] is True and argfile_state["used"] is True
    # A foreign command still runs unchanged.
    seen.clear()
    runner(None, {"validation": ["make check"]}, {})
    assert seen == [["make check"]]


# --- measured evidence: the argfile form itself collects under xdist --------------------


def _project(tmp_path: Path) -> str:
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = -n auto --dist loadfile\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    for name, test in (("one", "a"), ("two", "b"), ("three", "c")):
        (tmp_path / "tests" / f"test_{name}.py").write_text(
            f"def test_{test}():\n    assert True\n", encoding="utf-8"
        )
    relative = f"{sweep.ARGFILE_DIRECTORY.as_posix()}/probe.args"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(
        "tests/test_one.py::test_a\ntests/test_two.py::test_b\ntests/test_three.py::test_c\n",
        encoding="utf-8",
    )
    return relative


@pytest.mark.parametrize("width", ["0", "2"])
def test_argfile_reaches_pytest_with_and_without_xdist(tmp_path: Path, width: str) -> None:
    relative = _project(tmp_path)
    tests = ["tests/test_one.py::test_a", "tests/test_two.py::test_b", "tests/test_three.py::test_c"]
    command = neighbours.argfile_command(
        f"python -m pytest -n {width} -rfEs --rootdir=. --config-file=pytest.ini "
        + " ".join(tests) + " -q",
        tests, relative,
    )
    assert command is not None
    argv = [sys.executable, *command.split()[1:]]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_"))}
    proc = subprocess.run(
        argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300, check=False,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0 and "3 passed" in out, f"rc={proc.returncode}\n{out[-2000:]}"
