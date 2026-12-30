"""NF-2026-03403: a release cut goes on by itself after a crashed test worker, and keeps the
passed nodes over a test-only fix.

Two gaps cost whole suite runs (43 815 nodes, about two hours each). A crashed xdist worker
ended the run without a verdict and a person had to start the cut again: the host step now
carries what the record holds as passed, leaves the crashed node out of one more xdist run by
EXACT node id through the progress plugin (``inputs["excluded"]``; ``pytest --deselect``
matches by prefix) and runs it, with the failed nodes, in its serial rerun. And a map older
than the recorded commit refused every carry with impact_map_stale_dependency even when only
test modules changed since then; those now select their own files, what the selector picked
for them and the test modules that name them.

The step tests drive ``ReleaseCut._run_step`` through a runner that streams each run's shape
into the record the step started, as tests/test_release_cut_worker_crash_nf01147.py does; the
plugin's exactness runs a real ``pytest --collect-only``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Sequence

import pytest

import aiworkhub.release_node_progress as progress

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "scripts" / "release_cut.py"

VERSION = "0.13.0"
SCRATCH = f".scratch/release/{VERSION}"
CRASH_PHASE = "???"
SUMMARY_HEADER = "=========================== short test summary info ============================"
WORK = "tests/test_work.py"
ONE = f"{WORK}::test_one"
TWO = f"{WORK}::test_two"
CRASHED = f"{WORK}::test_crashed"
LEFT = f"{WORK}::test_left"
RAN = [("passed", "setup"), ("passed", "call"), ("passed", "teardown")]
CRASH = [("failed", CRASH_PHASE)]
FIRST_OUTPUT = f"..F\n{SUMMARY_HEADER}\nFAILED {CRASHED}\n1 failed, 2 passed in 1.00s\n"
SECOND_OUTPUT = "1 passed in 1.00s\n"
SECOND_CRASH_OUTPUT = f"F\n{SUMMARY_HEADER}\nFAILED {LEFT}\n1 failed in 1.00s\n"
HEAD = "a" * 40

Shape = Callable[[Path], None]


@pytest.fixture(scope="module")
def cut() -> ModuleType:
    """scripts/release_cut.py loaded by path, as every release cut test loads it."""

    spec = importlib.util.spec_from_file_location("aiworkhub_release_cut_nf03403", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _stream(path: Path, collected: int | None, nodes: dict[str, list[tuple[str, str]]]) -> None:
    """Drive the plugin's hooks as the reporting process does."""

    plugin = progress.NodeProgress(path, reports=True)
    if collected is not None:
        plugin.pytest_collection_finish(SimpleNamespace(items=[None] * collected))
    for node, phases in nodes.items():
        plugin.pytest_runtest_logstart(node)
        for outcome, when in phases:
            plugin.pytest_runtest_logreport(SimpleNamespace(nodeid=node, outcome=outcome, when=when))
    plugin.close()
    assert plugin.stopped == ""


def _first_crash(path: Path) -> None:
    """Of four nodes collected two passed, CRASHED's worker crashed, LEFT was never handed out."""

    _stream(path, 4, {ONE: RAN, TWO: RAN, CRASHED: CRASH})


def _rest_passes(path: Path) -> None:
    """The second run collected only LEFT, which passed."""

    _stream(path, 1, {LEFT: RAN})


def _rest_crashes(path: Path) -> None:
    _stream(path, 1, {LEFT: CRASH})


def _rest_uncounted(path: Path) -> None:
    _stream(path, None, {LEFT: RAN})


class Runner:
    """Answers each command of the host step: ``runs`` are the xdist runs in turn, each a
    shape streamed into the record the step named, an exit code and the output; the serial
    rerun (-n 0) exits ``rerun_code``."""

    def __init__(
        self, cut: ModuleType, runs: list[tuple[Shape, int, str]], rerun_code: int = 0
    ) -> None:
        self.cut = cut
        self.runs = list(runs)
        self.rerun_code = rerun_code
        self.suites: list[list[str]] = []
        # The record each xdist run found when it started: the header the step wrote.
        self.headers: list[Any] = []

    def __call__(
        self, argv: Sequence[str], *, cwd: Path, env: Any = None, timeout: float | None = None
    ) -> Any:
        call = list(argv)
        completed = self.cut.Completed
        if call[:2] == ["git", "archive"]:
            return completed(0)
        if call == ["git", *self.cut.HEAD_COMMIT_ARGS]:
            return completed(0, f"{HEAD}\n")
        if "pytest" not in call:
            return completed(0)
        self.suites.append(call)
        if call[call.index("-n") + 1] == "0":
            return completed(self.rerun_code, ".\n1 passed in 0.10s\n")
        prefix = f"{progress.OPTION}="
        (value,) = [token[len(prefix) :] for token in call if token.startswith(prefix)]
        path = Path(value)
        record, why = progress.read_record(path)
        assert record is not None, why
        self.headers.append(record)
        shape, code, output = self.runs.pop(0)
        shape(path)
        return completed(code, output)


def _release(cut: ModuleType, root: Path, runner: Runner) -> Any:
    host = cut.Host(
        root=root,
        runner=runner,
        python="python",
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lambda _line: None,
    )
    return cut.ReleaseCut(cut.Options(VERSION, full_suite=True), host)


def _after_basetemp(argv: Sequence[str]) -> list[str]:
    index = next(i for i, token in enumerate(argv) if token.startswith("--basetemp="))
    return list(argv[index + 1 :])


def test_a_run_a_crashed_worker_ended_goes_on_once_without_the_passed_and_crashed_nodes(
    cut: ModuleType, tmp_path: Path
) -> None:
    runner = Runner(cut, [(_first_crash, 1, FIRST_OUTPUT), (_rest_passes, 0, SECOND_OUTPUT)])
    release = _release(cut, tmp_path, runner)

    result = release._run_step("host_tests")

    assert result.status == "ok", result.detail
    first, second, rerun = runner.suites
    assert first[first.index("-n") + 1] == second[second.index("-n") + 1] != "0"
    # The serial rerun runs the crashed node, which the second xdist run left out.
    assert _after_basetemp(rerun) == [CRASHED]
    # The first run's header carries nothing; the second's carries what the first passed and
    # leaves the crashed node out by exact id: neither carried nor passed.
    start, again = runner.headers
    assert (start.carried, start.excluded) == ((), ())
    assert again.carried == (ONE, TWO) and again.excluded == (CRASHED,)
    assert CRASHED not in again.carried
    # Both runs' passed nodes are the next cut's to carry; the crashed one is not.
    record, why = progress.read_record(tmp_path / SCRATCH / "host_tests_progress.jsonl")
    assert why == "" and record is not None
    assert record.passed == frozenset({ONE, TWO, LEFT})
    assert (tmp_path / SCRATCH / "host_tests_crashed.log").read_text(encoding="utf-8") == (
        FIRST_OUTPUT
    )
    assert "continued once: crashed" in result.detail and CRASHED in result.detail
    assert f"1 failed node(s) passed alone: {CRASHED}" in result.detail
    assert release.verdicts == {"host_tests": (None, (CRASHED,))}


def test_the_step_fails_when_the_serial_rerun_of_the_crashed_node_fails(
    cut: ModuleType, tmp_path: Path
) -> None:
    runs = [(_first_crash, 1, FIRST_OUTPUT), (_rest_passes, 0, SECOND_OUTPUT)]
    runner = Runner(cut, runs, rerun_code=1)

    result = _release(cut, tmp_path, runner)._run_step("host_tests")

    assert result.status == "failed"
    assert f"the serial rerun of 1 failed node(s) exited 1: {CRASHED}" in result.detail
    assert "continued once" in result.detail
    assert len(runner.suites) == 3


def test_a_second_crash_fails_the_step_with_no_third_run_and_the_record_carries_the_passed(
    cut: ModuleType, tmp_path: Path
) -> None:
    runs = [(_first_crash, 1, FIRST_OUTPUT), (_rest_crashes, 1, SECOND_CRASH_OUTPUT)]
    runner = Runner(cut, runs)
    release = _release(cut, tmp_path, runner)

    result = release._run_step("host_tests")

    assert result.status == "failed"
    assert "(1 on a worker that crashed)" in result.detail and LEFT in result.detail
    # Two xdist runs and no serial rerun, nor a third run.
    assert len(runner.suites) == 2 and all("0" != s[s.index("-n") + 1] for s in runner.suites)
    assert release.verdicts == {}
    record, why = progress.read_record(tmp_path / SCRATCH / "host_tests_progress.jsonl")
    assert why == "" and record is not None
    # Neither crashed node is held as passed or carried; what both runs passed is.
    assert record.passed == frozenset({ONE, TWO})
    assert not {CRASHED, LEFT} & {*record.carried, *record.passed}
    # The next cut's digest check of that record holds, the excluded node named in it.
    inputs = record.inputs
    again = release._progress_inputs("host_tests", inputs["since"], record.carried, record.excluded)
    assert cut._resume_digest(again) == record.inputs_digest


def test_a_second_run_whose_record_lacks_its_collected_line_fails_the_step(
    cut: ModuleType, tmp_path: Path
) -> None:
    runs = [(_first_crash, 1, FIRST_OUTPUT), (_rest_uncounted, 0, SECOND_OUTPUT)]
    runner = Runner(cut, runs)

    result = _release(cut, tmp_path, runner)._run_step("host_tests")

    assert result.status == "failed" and "lacks the collected line" in result.detail
    assert len(runner.suites) == 2


# -- the plugin leaves out by exact node id -------------------------------------------------


def _pytest(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A real pytest in ``cwd`` loading the plugin and nothing else."""

    (cwd / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SRC), os.environ.get("PYTHONPATH"))))
    argv = [sys.executable, "-m", "pytest", "-c", "pytest.ini", "-p", "no:cacheprovider"]
    return subprocess.run(
        [*argv, "-p", progress.__name__, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_a_node_whose_id_starts_with_an_excluded_one_still_runs(tmp_path: Path) -> None:
    suite = (
        "import pytest\n\n\n"
        "def test_x():\n    pass\n\n\n"
        "def test_xy():\n    pass\n\n\n"
        "def test_z():\n    pass\n\n\n"
        '@pytest.mark.parametrize("value", [1, 10])\n'
        "def test_p(value):\n    pass\n"
    )
    (tmp_path / "test_suite.py").write_text(suite, encoding="utf-8")
    record = tmp_path / "progress.jsonl"
    inputs = {
        "passed": ["test_suite.py::test_z"],
        "excluded": ["test_suite.py::test_x", "test_suite.py::test_p[1]"],
    }
    progress.write_header(record, inputs, "digest")

    done = _pytest(tmp_path, "--collect-only", "-q", f"{progress.OPTION}={record}", "test_suite.py")

    assert done.returncode == 0, done.stdout + done.stderr
    nodes = sorted(line for line in done.stdout.splitlines() if "::" in line)
    # test_x is left out by its exact id, and test_z is carried; the longer ids still run.
    assert nodes == ["test_suite.py::test_p[10]", "test_suite.py::test_xy"]
    assert progress.skipped_nodes(record) == frozenset({*inputs["passed"], *inputs["excluded"]})
    parsed, why = progress.read_record(record)
    assert why == "" and parsed is not None and parsed.excluded == tuple(inputs["excluded"])


def test_a_header_whose_excluded_nodes_are_no_list_of_ids_is_refused(tmp_path: Path) -> None:
    record = tmp_path / "progress.jsonl"
    line = {"schema_id": progress.SCHEMA_ID, "inputs_digest": "d"}
    for excluded in ("test.py::t", [1], [""]):
        payload = {**line, "inputs": {"passed": [], "excluded": excluded}}
        record.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        assert progress.read_record(record) == (
            None,
            "record_unreadable:line_1:header_schema_mismatch",
        )
        assert progress.skipped_nodes(record) == frozenset()


# -- a map older than the recorded commit, a change of test modules only -----------------


CHANGED_TEST = "tests/test_changed.py"
REFERRING_TEST = "tests/test_refers.py"
DRIFTED = "src/aiworkhub/alpha.py"
OTHER_CHANGE = "src/aiworkhub/beta.py"


def _impact_cut(
    cut: ModuleType, root: Path, monkeypatch: pytest.MonkeyPatch, changed: tuple[str, ...]
) -> Any:
    """A cut whose map records DRIFTED as it was before an edit, and whose selector saw
    ``changed``: the map is older than the recorded commit."""

    neighbours, impact = cut._impact_modules()

    def unreadable(_root: Path, rev: str, _paths: Sequence[str]) -> dict[str, bytes | None]:
        raise impact.SelectionError(f"git_failed:cat-file:128:{rev}")

    monkeypatch.setattr(impact, "read_blobs", unreadable)
    files = {
        DRIFTED: "def alpha():\n    return 2\n",
        CHANGED_TEST: "def test_changed():\n    pass\n",
        REFERRING_TEST: (
            "# runs tests/test_changed.py and src/aiworkhub/beta.py\n"
            "import test_changed\nimport beta\n\n\ndef test_refers():\n    pass\n"
        ),
        **{test: "def test_alpha():\n    pass\n" for test in neighbours.INVARIANT_TESTS},
    }
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    digests = {DRIFTED: impact.content_digest(b"def alpha():\n    return 1\n")}
    payload = {"schema_id": impact.SCHEMA_ID, "digests": digests}
    map_file = impact.map_directory(root) / impact.MAP_FILE_NAME
    map_file.parent.mkdir(parents=True, exist_ok=True)
    map_file.write_text(json.dumps(payload), encoding="utf-8")
    selection = impact.Selection(False, (), {}, changed)
    host = cut.Host(
        root=root,
        runner=lambda *_args, **_kwargs: cut.Completed(0, ""),
        python="python",
        cpu_count=16,
        env={"PATH": "fake-bin"},
        is_windows=True,
        out=lambda _line: None,
        impact_selector=lambda _root, _base: selection,
    )
    return cut.ReleaseCut(cut.Options(VERSION), host)


def test_a_change_of_test_modules_alone_carries_over_an_older_map(
    cut: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _impact_cut(cut, tmp_path, monkeypatch, (CHANGED_TEST,))
    neighbours, _ = cut._impact_modules()

    tests, why = release._impact_targets("a" * 40, head_only=True)

    # The changed file whole, the test module that names it and the invariants.
    assert why == ""
    assert set(tests) == {CHANGED_TEST, REFERRING_TEST, *neighbours.INVARIANT_TESTS}
    # Every passed node outside those files is carried.
    passed = ["tests/test_other.py::test_o", f"{CHANGED_TEST}::test_changed"]
    assert cut._unselected(passed, tests) == ["tests/test_other.py::test_o"]


def test_the_older_map_still_refuses_head_less_and_non_test_changes(
    cut: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = _impact_cut(cut, tmp_path, monkeypatch, (CHANGED_TEST,))
    stale = f"impact_map_stale_dependency:{DRIFTED}"

    assert release._impact_targets("a" * 40, head_only=False) == ((), stale)

    release = _impact_cut(cut, tmp_path, monkeypatch, (CHANGED_TEST, OTHER_CHANGE))
    assert release._impact_targets("a" * 40, head_only=True) == ((), stale)
