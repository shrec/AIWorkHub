"""NF-2026-03413: a release cut never starts its host suite over an old basetemp, the prune
starts only once the host suite passed, and a process still collecting past its bound names
its stacks beside the progress record, which the stall line names.

Tests 1, 2 and 4 fail on the code before NF-2026-03413. Test 3 runs pytest in a child process
whose bound is the plugin module's STACK_SECONDS, set by the child's bootstrap, not an option.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OWNER = ROOT / "tests" / "test_release_cut.py"
PROGRESS_RECORD = "host_progress.jsonl"
# Long enough that a busy machine reaches the module's import before the stacks are dumped.
CHILD_STACK_SECONDS = 1.0


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# The release cut's own test module: its driver, fake runner and repository builder.
owner = _load("aiworkhub_release_cut_owner_nf03413", OWNER)
cut = owner.release_cut
VERSION = owner.VERSION


def test_the_second_host_suite_start_finds_no_basetemp_the_first_start_left(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / ".scratch" / "release" / VERSION
    # A crashed first run left its basetemp full of test directories (NF-2026-03403).
    owner._write(scratch / "b" / "popen-gw0" / "test_one0" / "out.txt", "a crashed first run")
    starts: list[tuple[bool, str]] = []

    class Stub:
        """The attributes _host_suite reads, so its own ordering is what is measured."""

        def __init__(self) -> None:
            self.basetemp_prune = cut.BasetempPrune(tmp_path, VERSION)

        def _start_record(self, *_args: Any) -> None:
            return None

        def _host_test_argv(self, nodes: Any = ()) -> list[str]:
            return ["pytest", f"--basetemp={scratch / 'b'}"]

        def _run(self, argv: list[str]) -> Any:
            starts.append((os.path.lexists(scratch / "b"), argv[-1]))
            # The run fills the basetemp it names, as the first run did before it crashed.
            owner._write(scratch / "b" / "popen-gw0" / "test_two0" / "out.txt", "this run")
            return cut.Completed(0, "")

    stub = Stub()
    cut.ReleaseCut._host_suite(stub)  # the first run
    cut.ReleaseCut._host_suite(stub)  # the continuation after a crash (_continue_after_crash)

    assert [present for present, _ in starts] == [False, False]
    assert [argv for _, argv in starts] == [f"--basetemp={scratch / 'b'}"] * 2
    assert (scratch / "bx-1" / "popen-gw0" / "test_one0" / "out.txt").is_file()
    assert (scratch / "bx-2" / "popen-gw0" / "test_two0" / "out.txt").is_file()


def test_a_cut_renames_its_basetemps_before_host_tests_and_deletes_them_after_it_passed(
    tmp_path: Path,
) -> None:
    root = owner._repo(tmp_path)
    scratch = root / ".scratch" / "release" / VERSION
    owner._write(scratch / "b" / "kept.txt", "an earlier attempt's basetemp")
    events: list[str] = []
    seen: list[tuple[bool, bool]] = []

    def host_suite(_call: Any) -> None:
        events.append("pytest")
        seen.append(((scratch / "b").exists(), (scratch / "bx-1").is_dir()))
        return None  # the passing default

    def rmtree(path: str, *, onexc: Any) -> None:
        events.append("rmtree")
        shutil.rmtree(path, onexc=onexc)

    runner = owner.FakeRunner(root, {"pytest": host_suite})
    code, summary, _lines, _ = owner._cut(root, "--push", runner=runner, rmtree=rmtree)

    assert code == 0, summary["reason"]
    assert seen == [(False, True)]
    assert events[0] == "pytest" and set(events[1:]) == {"rmtree"}
    assert f".scratch/release/{VERSION}/bx-1" in summary["pruned_basetemps"]["removed"]


def test_a_failing_host_suite_deletes_nothing_and_leaves_its_renamed_basetemps_to_the_next_cut(
    tmp_path: Path,
) -> None:
    root = owner._repo(tmp_path)
    scratch = root / ".scratch" / "release" / VERSION
    owner._write(scratch / "b" / "kept.txt", "an earlier attempt's basetemp")
    rmtrees: list[str] = []

    def rmtree(path: str, *, onexc: Any) -> None:
        rmtrees.append(str(path))
        shutil.rmtree(path, onexc=onexc)

    runner = owner.FakeRunner(
        root, {"pytest": cut.Completed(2, "error: the suite was interrupted\n")}
    )
    code, summary, _lines, _ = owner._cut(root, "--push", runner=runner, rmtree=rmtree)

    assert code != 0
    assert rmtrees == []
    assert summary["pruned_basetemps"] == {
        "state": "not_run",
        "removed": [],
        "count": 0,
        "errors": [],
    }
    assert (scratch / "bx-1" / "kept.txt").is_file()


# Its import lasts until the stacks were dumped, so a slow machine only makes it longer.
SLOW_IMPORT = f"""\
import time
from pathlib import Path

STACKS = Path(__file__).with_name("{PROGRESS_RECORD}.main.stacks.txt")
DEADLINE = time.monotonic() + 30
while not STACKS.stat().st_size and time.monotonic() < DEADLINE:
    time.sleep(0.02)


def test_imported():
    pass
"""
TIMER_TEST = """\
import aiworkhub.release_node_progress as progress


def test_the_timer_was_cancelled():
    assert progress.timer_events == ["armed", "cancelled"]
"""
RECORDED_TIMER = """\
import types
progress.timer_events = []
progress.faulthandler = types.SimpleNamespace(
    dump_traceback_later=lambda *_a, **_k: progress.timer_events.append("armed"),
    cancel_dump_traceback_later=lambda: progress.timer_events.append("cancelled"),
)
"""


def _pytest_child(tmp_path: Path, module: str, setup: str) -> subprocess.CompletedProcess[str]:
    """Run pytest on ``module`` in a child process whose plugin module ``setup`` changed first."""

    (tmp_path / "test_under_test.py").write_text(module, encoding="utf-8")
    # An ini of its own, so the child never walks up to the repository's pyproject.toml.
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    bootstrap = (
        "import sys\n"
        "import aiworkhub.release_node_progress as progress\n"
        f"{setup}"
        "import pytest\n"
        "sys.exit(pytest.main(sys.argv[1:]))\n"
    )
    argv = [
        sys.executable,
        "-c",
        bootstrap,
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "aiworkhub.release_node_progress",
        f"--release-node-progress={tmp_path / PROGRESS_RECORD}",
        "-c",
        str(tmp_path / "pytest.ini"),
        "--rootdir",
        str(tmp_path),
        "test_under_test.py",
    ]
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return subprocess.run(
        argv,
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_process_still_collecting_after_the_bound_names_its_module_in_its_stack_file(
    tmp_path: Path,
) -> None:
    result = _pytest_child(tmp_path, SLOW_IMPORT, f"progress.STACK_SECONDS = {CHILD_STACK_SECONDS!r}\n")

    assert result.returncode == 0, result.stdout + result.stderr
    stacks = sorted(path.name for path in tmp_path.glob("*.stacks.txt"))
    assert stacks == [f"{PROGRESS_RECORD}.main.stacks.txt"]
    dumped = (tmp_path / stacks[0]).read_text(encoding="utf-8", errors="replace")
    assert "test_under_test.py" in dumped


def test_a_quick_collection_leaves_no_stack_file_and_no_timer_armed_for_the_tests(
    tmp_path: Path,
) -> None:
    # The child's own test sees the timer armed and cancelled before it runs, on any machine.
    result = _pytest_child(tmp_path, TIMER_TEST, RECORDED_TIMER)

    assert result.returncode == 0, result.stdout + result.stderr
    assert list(tmp_path.glob("*.stacks.txt")) == []


def test_the_stall_line_names_the_stack_files_after_today_s_line(tmp_path: Path) -> None:
    reach = "3 test(s) collected"
    today = cut._stall_line(1200.0, tmp_path, "b", reach)
    assert today == (
        f"stalled 1200 s (no new output, no new test directory), {reach}; "
        "last touched: nothing under the basetemp"
    )
    stack = f"{PROGRESS_RECORD}.main.stacks.txt"
    assert cut._stall_line(1200.0, tmp_path, "b", reach, (), (stack,)) == (
        f"{today}; stacks: {stack}"
    )

    # The stack file beside the record, which the caller's argv names, is what gets named.
    owner._write(tmp_path / stack, "Current thread 0x1 (most recent call first):\n")
    argv = ["python", "-m", "pytest", f"--release-node-progress={tmp_path / PROGRESS_RECORD}"]
    assert cut._stacks_of(argv, tmp_path) == (stack,)
