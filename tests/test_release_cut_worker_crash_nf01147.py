"""NF-2026-01147: a crashed xdist worker ends the release suite, and such a run is never green.

Release 0.13.26 run 2: a heap census test sat 11 min in gc.collect() inside a long-lived xdist
worker until faulthandler_exit_on_timeout ended that worker, as it does by design
(NF-2026-01097). xdist replaced the worker, and the replacement produced nothing for 20 min,
until the stall guard ended the run at 1200 s. Every suite run now passes
--max-worker-restart=0 (release_cut.XDIST_NO_RESTART_OPTION) right after -n, so the crash ends
the run instead. pytest then exits 1, as after a test that merely failed, with the crashed node
failed in phase ``???``, or 0 when the worker crashed between two nodes and no node failed, and
what xdist had not handed out never runs, so no line of the record names it. So a suite step
reaches a verdict only when the record its run streamed to counts the nodes the run collected
and holds each as finished: none started and not finished, none a crashed worker's and none
never started. The serial rerun of the failed nodes never vouches for nodes that never ran,
and neither does a resume record entry.

The first two tests run a real pytest with the progress plugin, under xdist and under -n 0, to
show what such a run exits with and leaves in its record, the count of what it collected
among it; the others drive the cut's two suite steps through a runner that streams that shape
into the record the step started, as tests/test_release_cut_node_progress_resume_nf01131.py
does for a killed run.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Sequence

import pytest

import aiworkhub.release_node_progress as progress

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "scripts" / "release_cut.py"

VERSION = "0.13.0"
SCRATCH = f".scratch/release/{VERSION}"
# What the fake wslpath answers: the repository root as WSL mounts it.
LINUX_ROOT = "/mnt/z/repo"
# The option every suite run passes right after -n, and the phase of the failed report xdist
# makes up for the node a crashed worker was running, which the real run below pins.
NO_RESTART = "--max-worker-restart=0"
CRASH_PHASE = "???"
SUMMARY_HEADER = "=========================== short test summary info ============================"
WORK = "tests/test_work.py"
PASSED = f"{WORK}::test_passed"
FAILED = f"{WORK}::test_failed"
STARTED = f"{WORK}::test_started"
CRASHED = f"{WORK}::test_crashed"
# Two more nodes that pass, so a run can pass three of the five it collected.
MORE_PASSED = (f"{WORK}::test_passed_two", f"{WORK}::test_passed_three")
# The phases one node reports, (outcome, when), as the reporting process sees them.
RAN = [("passed", "setup"), ("passed", "call"), ("passed", "teardown")]
FAILED_CALL = [("passed", "setup"), ("failed", "call"), ("passed", "teardown")]
# Where a hang, a kill or a shutdown leaves a node: started, and no finish line.
SETUP_ONLY = [("passed", "setup")]
# The one report xdist makes up once the node's worker crashed.
CRASH = [("failed", CRASH_PHASE)]
# What a whole-suite run prints: one failed node, the crashed worker's one, or none.
ONE_FAILED = f"..F\n{SUMMARY_HEADER}\nFAILED {FAILED} - assert 0\n1 failed, 2 passed in 1.00s\n"
CRASH_FAILED = f".F\n{SUMMARY_HEADER}\nFAILED {CRASHED}\n1 failed, 1 passed in 1.00s\n"
ALL_PASSED = "..\n2 passed in 1.00s\n"
THREE_PASSED = "...\n3 passed in 1.00s\n"
# 61 nodes; the first ends its worker the way faulthandler_exit_on_timeout does.
CRASH_SUITE = """\
import os
import time

import pytest


def test_crash():
    os._exit(9)


@pytest.mark.parametrize("index", range(60))
def test_after(index):
    time.sleep(0.05)
"""


def _pytest(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A real pytest in ``cwd`` with xdist and the progress plugin loaded: ``cwd``'s own ini
    pins the rootdir, and with autoload off no other installed plugin joins."""

    (cwd / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SRC), os.environ.get("PYTHONPATH"))))
    argv = [sys.executable, "-m", "pytest", "-c", "pytest.ini", "-p", "no:cacheprovider"]
    return subprocess.run(
        [*argv, "-p", "xdist.plugin", "-p", progress.__name__, "-q", "-rfE", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )


def _collected_lines(path: Path) -> list[dict[str, Any]]:
    """The collected lines of the record at ``path``, which must be its first after the
    header: the count comes before any node starts."""

    lines = [json.loads(line) for line in path.read_bytes().split(b"\n")[1:-1]]
    counted = [line for line in lines if line["event"] == "collected"]
    assert lines[: len(counted)] == counted, lines[:3]
    return counted


def test_a_crashed_worker_ends_an_xdist_run_without_restarts_and_pytest_exits_1_all_the_same(
    tmp_path: Path,
) -> None:
    pytest.importorskip("xdist")
    (tmp_path / "test_suite.py").write_text(CRASH_SUITE, encoding="utf-8")
    record = tmp_path / "progress.jsonl"
    progress.write_header(record, {"passed": []}, "digest")

    done = _pytest(tmp_path, "-n", "2", NO_RESTART, f"{progress.OPTION}={record}", "test_suite.py")

    crashed = "test_suite.py::test_crash"
    # Exit 1 with the crashed node failed in the short summary (-rfE), as after a test that
    # merely failed: that alone would send it to the serial rerun, which passes it.
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"FAILED {crashed}" in done.stdout, done.stdout
    parsed, why = progress.read_record(record)
    assert why == "" and parsed is not None
    # The record holds that node's made-up report, in xdist's crash phase.
    assert parsed.outcomes[crashed] == ("failed", CRASH_PHASE)
    # The controller, which collects nothing itself, wrote one collected line before any node
    # started: what the first worker collected, every node of the suite.
    assert _collected_lines(record) == [{"event": "collected", "count": 61}]
    assert parsed.collected == 61
    # No worker replaced the crashed one, so nodes xdist had not handed out never started: no
    # line of the record names them, and only the count shows what the run left out.
    started = {*parsed.outcomes, *parsed.in_flight}
    assert crashed in started and len(started) < parsed.collected, sorted(started)
    # A serial rerun passes the option as well, under -n 0, where xdist starts no worker:
    # pytest accepts it there and runs the node in its own process.
    alone = _pytest(tmp_path, "-n", "0", NO_RESTART, "test_suite.py::test_after[0]")
    assert alone.returncode == 0, alone.stdout + alone.stderr


def test_a_serial_run_writes_one_collected_line_counting_what_its_header_does_not_carry(
    tmp_path: Path,
) -> None:
    pytest.importorskip("xdist")
    tests = "".join(f"def test_{index}():\n    pass\n\n\n" for index in range(4))
    (tmp_path / "test_suite.py").write_text(tests, encoding="utf-8")
    record = tmp_path / "progress.jsonl"
    progress.write_header(record, {"passed": ["test_suite.py::test_0"]}, "digest")

    # A serial rerun's shape: -n 0 with the no-restart option, so xdist starts no worker.
    done = _pytest(tmp_path, "-n", "0", NO_RESTART, f"{progress.OPTION}={record}", "test_suite.py")

    assert done.returncode == 0, done.stdout + done.stderr
    # The one process collected four nodes and deselected the one the header carries, then
    # wrote the count of the other three once, before any of them started.
    assert _collected_lines(record) == [{"event": "collected", "count": 3}]
    parsed, why = progress.read_record(record)
    assert why == "" and parsed is not None
    assert parsed.collected == 3 and len(parsed.outcomes) == 3 and parsed.in_flight == ()


# -- the suite steps --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cut() -> ModuleType:
    """scripts/release_cut.py loaded by path, as every release cut test loads it."""

    spec = importlib.util.spec_from_file_location("aiworkhub_release_cut_nf01147", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclasses resolve their string annotations through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _stream(path: Path, collected: int | None, nodes: dict[str, list[tuple[str, str]]]) -> None:
    """Drive the plugin's hooks as the reporting process does: the run collects ``collected``
    nodes, None writing no collected line, then each node starts and reports each phase."""

    plugin = progress.NodeProgress(path, reports=True)
    if collected is not None:
        plugin.pytest_collection_finish(SimpleNamespace(items=[None] * collected))
    for node, phases in nodes.items():
        plugin.pytest_runtest_logstart(node)
        for outcome, when in phases:
            report = SimpleNamespace(nodeid=node, outcome=outcome, when=when)
            plugin.pytest_runtest_logreport(report)
    plugin.close()
    assert plugin.stopped == ""


def _left_running(path: Path) -> None:
    """Of three nodes collected, one passed, one failed and one started with no finish line."""

    _stream(path, 3, {PASSED: RAN, FAILED: FAILED_CALL, STARTED: SETUP_ONLY})


def _crashed(path: Path) -> None:
    """What a crashed worker leaves: of four nodes collected one passed, its node failed in the
    crash phase, and the two xdist had not handed out have no line at all."""

    _stream(path, 4, {PASSED: RAN, CRASHED: CRASH})


def _passed_but_left_running(path: Path) -> None:
    """Of two nodes collected, the one that finished passed; one started with no finish line."""

    _stream(path, 2, {PASSED: RAN, STARTED: SETUP_ONLY})


def _never_started(path: Path) -> None:
    """A worker that crashed between two nodes: xdist made up no report, no node failed and
    none is left running, so pytest exits 0, but two of the five collected have no line."""

    _stream(path, 5, {node: RAN for node in (PASSED, *MORE_PASSED)})


def _uncounted(path: Path) -> None:
    """Each node a line names finished, but no line counts what the run collected."""

    _stream(path, None, {PASSED: RAN, FAILED: FAILED_CALL})


def _overcounted(path: Path) -> None:
    """A collected line counting fewer nodes than the record names."""

    _stream(path, 1, {PASSED: RAN, FAILED: FAILED_CALL})


def _unreadable(path: Path) -> None:
    """A complete line that is no record line: the record cannot be read whole."""

    _stream(path, 2, {PASSED: RAN, FAILED: FAILED_CALL})
    with path.open("ab") as handle:
        handle.write(b"not json\n")


def _finished(path: Path) -> None:
    """Each of the two nodes the run collected finished: one passed, one failed."""

    _stream(path, 2, {PASSED: RAN, FAILED: FAILED_CALL})


def _all_passed(path: Path) -> None:
    """Each of the two nodes the run collected passed."""

    _stream(path, 2, {PASSED: RAN, MORE_PASSED[0]: RAN})


class Runner:
    """Answers each command one suite step issues as a passing cut would.

    The step's suite run streams ``shape`` into the record it names and exits ``code`` printing
    ``output``; the serial rerun of nodes (-n 0) passes.
    """

    def __init__(
        self, cut: ModuleType, root: Path, shape: Callable[[Path], None], code: int, output: str
    ) -> None:
        self.cut = cut
        self.root = root
        self.shape = shape
        self.code = code
        self.output = output
        self.suites: list[list[str]] = []

    def __call__(
        self, argv: Sequence[str], *, cwd: Path, env: Any = None, timeout: float | None = None
    ) -> Any:
        call = list(argv)
        completed = self.cut.Completed
        if call[:3] == ["wsl", "-e", "wslpath"]:
            windows = Path(call[-1])
            return completed(0, f"{LINUX_ROOT}/{windows.relative_to(self.root).as_posix()}\n")
        if call[:2] == ["git", "archive"]:
            output = next(token for token in call if token.startswith("--output="))
            Path(output.split("=", 1)[1]).write_bytes(b"tar")
            return completed(0)
        if call == ["git", *self.cut.HEAD_COMMIT_ARGS]:
            # NF-2026-03054: the host suite reads the commit it is about to test first.
            return completed(0, f"{'a' * 40}\n")
        command = shlex.split(call[-1]) if call[0] == "wsl" else call
        if "pytest" not in command:
            return completed(0)
        self.suites.append(command)
        if command[command.index("-n") + 1] == "0":
            return completed(0, ".\n1 passed in 0.10s\n")
        self.shape(self._record(command))
        return completed(self.code, self.output)

    def _record(self, command: Sequence[str]) -> Path:
        """The record a suite command names, as a path on this host."""

        prefix = f"{progress.OPTION}="
        (value,) = [token[len(prefix) :] for token in command if token.startswith(prefix)]
        if value.startswith(f"{LINUX_ROOT}/"):
            return self.root / PurePosixPath(value).relative_to(LINUX_ROOT)
        return Path(value)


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
    # --full-suite: the host step runs the whole suite and asks git for no tag.
    return cut.ReleaseCut(cut.Options(VERSION, full_suite=True), host)


def test_every_suite_run_passes_no_worker_restart_right_after_its_worker_count(
    cut: ModuleType, tmp_path: Path
) -> None:
    assert cut.XDIST_NO_RESTART_OPTION == NO_RESTART
    assert cut.XDIST_CRASH_PHASE == CRASH_PHASE
    release = _release(cut, tmp_path, Runner(cut, tmp_path, _finished, 0, ALL_PASSED))
    release.wsl_scratch = PurePosixPath(f"{LINUX_ROOT}/{SCRATCH}")
    # The whole-suite run and the serial rerun of nodes, on the host and in WSL; under -n 0
    # no worker starts, so there the option changes nothing.
    for argv in (
        release._host_test_argv(),
        release._host_test_argv([FAILED]),
        release._wsl_test_command(),
        release._wsl_test_command([FAILED]),
    ):
        assert argv.count(NO_RESTART) == 1
        assert argv[argv.index("-n") + 2] == NO_RESTART
    # The plan names the same commands, and what a run a crashed worker ended means.
    host, wsl = release._plan("host_tests"), release._plan("wsl_tests")
    assert f" -n 12 {NO_RESTART} " in host and f" -n 12 {NO_RESTART} " in wsl
    assert f"{NO_RESTART} ends a run whose worker crashed" in host


@pytest.mark.parametrize("step", ["host_tests", "wsl_tests"])
@pytest.mark.parametrize(
    ("shape", "code", "output", "why"),
    [
        (
            _left_running,
            1,
            ONE_FAILED,
            "but 1 of the 3 node(s) the run collected have no finished outcome in {record} "
            f"(1 started and never finished); a rerun of this version runs them again: {STARTED}",
        ),
        (
            _crashed,
            1,
            CRASH_FAILED,
            "but 3 of the 4 node(s) the run collected have no finished outcome in {record} "
            "(1 on a worker that crashed, 2 never started); a rerun of this version runs them "
            f"again: {CRASHED}",
        ),
        (
            _passed_but_left_running,
            0,
            ALL_PASSED,
            "but 1 of the 2 node(s) the run collected have no finished outcome in {record} "
            f"(1 started and never finished); a rerun of this version runs them again: {STARTED}",
        ),
        (
            _never_started,
            0,
            THREE_PASSED,
            "but 2 of the 5 node(s) the run collected have no finished outcome in {record} "
            "(2 never started); a rerun of this version runs them again",
        ),
        (
            _uncounted,
            1,
            ONE_FAILED,
            "but its record {record} lacks the collected line, so how many nodes of the run "
            "never started is unknown",
        ),
        (
            _overcounted,
            1,
            ONE_FAILED,
            "but its record {record} names 2 node(s) of a run that collected 1, so which of "
            "them finished is unknown",
        ),
        (
            _unreadable,
            1,
            ONE_FAILED,
            "but its record {record} cannot be read (record_unreadable:line_7:invalid_json), "
            "so no node of the run is known to have finished",
        ),
    ],
    ids=[
        "started_not_finished",
        "crashed_worker",
        "exit_0",
        "never_started",
        "no_collected_line",
        "more_named_than_collected",
        "unreadable_record",
    ],
)
def test_a_run_whose_record_leaves_a_node_unfinished_fails_its_step_without_a_verdict(
    cut: ModuleType,
    tmp_path: Path,
    step: str,
    shape: Callable[[Path], None],
    code: int,
    output: str,
    why: str,
) -> None:
    runner = Runner(cut, tmp_path, shape, code, output)
    release = _release(cut, tmp_path, runner)

    result = release._run_step(step)

    assert result.status == "failed"
    pytest_ran = "WSL pytest" if step == "wsl_tests" else "pytest"
    last = output.strip().splitlines()[-1]
    exited = f"{pytest_ran} exited {code}: {last} (log {SCRATCH}/{step}.log)"
    record = f"{SCRATCH}/{step}_progress.jsonl"
    assert result.detail == f"{exited}, {why.format(record=record)}"
    # It failed before the serial rerun of the failed nodes, which would have passed them, and
    # before any verdict: no resume record entry vouches for what the run never finished, so a
    # rerun of the version runs it again. NF-2026-03403: a host run whose record reads whole
    # but names unfinished nodes was continued once, and this shape ends the second run alike.
    continued = step == "host_tests" and shape not in (_uncounted, _overcounted, _unreadable)
    assert len(runner.suites) == (2 if continued else 1)
    assert release.verdicts == {}


@pytest.mark.parametrize(
    ("step", "detail"),
    [
        (
            "host_tests",
            "1 failed, 2 passed in 1.00s with 12 worker(s) on 16 core(s); "
            f"1 failed node(s) passed alone: {FAILED}",
        ),
        (
            "wsl_tests",
            f"1 WSL failure(s) passed alone: {FAILED}; "
            "0 failure(s) in the baseline: 1 failed, 2 passed in 1.00s",
        ),
    ],
)
def test_a_run_whose_record_finished_each_node_it_collected_still_goes_to_its_serial_rerun(
    cut: ModuleType, tmp_path: Path, step: str, detail: str
) -> None:
    runner = Runner(cut, tmp_path, _finished, 1, ONE_FAILED)
    release = _release(cut, tmp_path, runner)

    result = release._run_step(step)

    assert (result.status, result.detail) == ("ok", detail)
    full, rerun = runner.suites
    assert full[full.index("-n") + 1] == "12" and rerun[-1] == FAILED
    assert release.verdicts == {step: (None, (FAILED,))}


@pytest.mark.parametrize(
    ("step", "detail"),
    [
        ("host_tests", "2 passed in 1.00s with 12 worker(s) on 16 core(s)"),
        ("wsl_tests", "WSL suite passed: 2 passed in 1.00s"),
    ],
)
def test_a_run_whose_record_finished_each_node_it_collected_passes_on_its_exit_0(
    cut: ModuleType, tmp_path: Path, step: str, detail: str
) -> None:
    runner = Runner(cut, tmp_path, _all_passed, 0, ALL_PASSED)
    release = _release(cut, tmp_path, runner)

    result = release._run_step(step)

    # The record counts two nodes collected and holds both as passed: a verdict, no rerun.
    assert (result.status, result.detail) == ("ok", detail)
    assert len(runner.suites) == 1
    assert release.verdicts == {step: (None, ())}
