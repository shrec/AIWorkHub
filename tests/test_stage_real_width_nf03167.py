"""NF-2026-03167: a stage declares the cores its commands really use, not the full bound."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from aiworkhub import parallelism, platform_io, validation_runner
from aiworkhub import host_validation_stage as hvs
from aiworkhub import hub_resource_queue as hrq

CPU = hrq.CPU_HEAVY
BOUND = 12
PYTEST = ("python", "-m", "pytest")


def _alive(_pid: int) -> bool:
    return True


@pytest.fixture()
def host(monkeypatch: pytest.MonkeyPatch):
    """16 cores (bound 12, spare bound 9) and free RAM of 16 xdist-worker budgets."""
    worker = validation_runner.XDIST_WORKER_MEMORY_BUDGET_BYTES
    monkeypatch.delenv(validation_runner.XDIST_WORKER_MEMORY_ENV, raising=False)
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: 16)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *_a: 16 * worker)
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: 16 * worker)
    return worker


@pytest.fixture()
def lane(monkeypatch: pytest.MonkeyPatch):
    """The lane's own ``-n auto`` / explicit-N bound equals the stage bound under test."""

    def bounded(requested=None, *_args, **_kwargs) -> int:
        return BOUND if requested is None else max(1, min(int(requested), BOUND))

    monkeypatch.setattr(validation_runner, "bounded_xdist_workers", bounded)


def _tree(base: Path, addopts: str | None, name: str = "tree") -> Path:
    """A tree with a ``tests`` directory and, unless *addopts* is ``None``, a pytest config."""
    root = base / name
    (root / "tests").mkdir(parents=True)
    if addopts is not None:
        (root / "pyproject.toml").write_text(
            f'[tool.pytest.ini_options]\naddopts = "{addopts}"\n', encoding="utf-8"
        )
    return root


def _spec(commands=(), tests=(), processes=0) -> hvs.HostStageSpec:
    return hvs.HostStageSpec(tuple(tuple(c) for c in commands), tuple(tests), processes)


# --- command_width -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "width"),
    [
        (("pytest", "tests/a.py"), 1),
        (("py.test", "tests/a.py"), BOUND),  # a spelling the shared reader does not know
        ((*PYTEST, "tests/a.py"), 1),
        (("python", "-P", "-m", "pytest", "-q"), 1),
        (("C:\\Python312\\python.exe", "-m", "pytest", "tests/a.py"), 1),
        (("/usr/bin/python3.12", "-m", "pytest", "tests/a.py"), 1),
        ((*PYTEST, "-n", "4"), 4),
        ((*PYTEST, "-n4"), 4),
        ((*PYTEST, "--numprocesses=4"), 4),
        ((*PYTEST, "--numprocesses", "4"), 4),
        ((*PYTEST, "--numproc=3"), BOUND),  # an abbreviation is not read: never guesses low
        (("pytest", "-n", "0"), 1),
        (("pytest", "--numprocesses=0"), 1),
        (("pytest", "-n", "auto"), BOUND),
        (("pytest", "-nauto"), BOUND),
        (("pytest", "-n", "logical"), BOUND),
        (("pytest", "--numprocesses=auto"), BOUND),
        (("pytest", "-n", "4", "-n", "0"), 1),  # a later option wins, as in pytest
        (("pytest", "-n", "auto", "-n", "2"), 2),
        (("pytest", "-n", "2", "-n", "auto"), BOUND),
        (("pytest", "-n", "64"), BOUND),  # an explicit N is clamped to the bound
        (("pytest", "--", "-n", "auto"), BOUND),  # the shared reader keeps reading: over-counts
        (("pytest", "-n"), BOUND),  # unreadable never guesses low
        (("pytest", "-n", "many"), BOUND),
        (("pytest", "-qn4"), 4),
        (("pytest", "-xn", "4"), BOUND),  # a cluster with a spaced value is not read
        (("git", "status"), 1),
        (("ruff", "check", "src"), 1),
        (("python", "-m", "ruff", "check"), 1),
        ((".venv/Scripts/python.exe", "-m", "ruff", "check"), 1),
        (("node", "--test", "tests/one.js"), 1),
        (("node", "--test", "--test-reporter=tap", "tests/one.mjs"), 1),
        (("node", "--test", "tests/a.js", "tests/b.js"), BOUND),
        (("node", "--test", "tests"), BOUND),
        (("node", "--test"), BOUND),
        (("node", "tools/run.js", "--flag"), 1),
        (("node", "-e", "1"), BOUND),
        (("python", "-m", "py_compile", "a.py"), 1),
        (("python", "-m", "compileall", "src"), 1),
        (("python", "-m", "compileall", "-j", "0", "src"), BOUND),
        (("python", "-m", "compileall", "-j4", "src"), BOUND),
        (("python", "-m", "compileall", "-qj4", "src"), BOUND),
        (("cmake", "--build", "build"), BOUND),
        (("ctest", "-R", "x"), BOUND),
        (("ninja",), BOUND),
        (("make", "test"), BOUND),
        (("npm", "test"), BOUND),
        (("npx", "vitest"), BOUND),
        (("cargo", "test"), BOUND),
        (("dotnet", "test"), BOUND),
        (("python", "scripts/check.py"), BOUND),
        (("python", "-m", "somemodule"), BOUND),
        (("python", "-c", "print(1)"), BOUND),
        (("sh", "-c", "git status"), BOUND),
        (("some-unknown-tool",), BOUND),
        (("QT_QPA_PLATFORM=offscreen", "pytest", "tests/a.py"), BOUND),
        ((), BOUND),
    ],
)
def test_command_width_follows_the_command(argv, width, tmp_path, lane):
    # The tree's config sets no ``-n``: a pytest row's own options decide.
    assert hvs.command_width(argv, BOUND, _tree(tmp_path, "-q")) == width


def test_command_width_is_never_below_one_or_above_the_bound():
    assert hvs.command_width(("cmake",), 0) == 1
    assert hvs.command_width(("git", "status"), 0) == 1
    assert hvs.command_width((*PYTEST, "-n", "4"), 2) == 2
    assert hvs.command_width((*PYTEST, "-n", "auto"), 3) == 3


def test_command_width_reads_the_elements_never_a_shell_string():
    assert hvs.command_width(("git status",), BOUND) == BOUND  # one unknown executable token
    assert hvs.command_width(("pytest -n 4",), BOUND) == BOUND


# --- stage_resources -----------------------------------------------------------------


def test_a_stage_of_one_process_commands_declares_one_worker(host, lane, tmp_path):
    root = _tree(tmp_path, "-q")
    for command in (
        ("git", "status"),
        ("ruff", "check", "src"),
        ("python", "-m", "ruff", "check", "src"),
        ("node", "--test", "tests/one.js"),
        (*PYTEST, "tests/a.py"),
        (*PYTEST, "-n", "0", "tests/a.py"),
    ):
        workers, declared = hvs.stage_resources(_spec(commands=[command]), root=root)
        assert workers == 1, command
        assert declared == {"ram_gb": host / hrq.GIB, "cores": 1, "gpu": 0}, command
    # Without the tree's config the pytest row's width is unknown: the full bound.
    assert hvs.stage_resources(_spec(commands=[(*PYTEST, "tests/a.py")]))[0] == 9


def test_an_explicit_width_declares_that_width(host):
    for argv in ((*PYTEST, "-n", "4"), (*PYTEST, "-n4"), (*PYTEST, "--numprocesses=4")):
        workers, declared = hvs.stage_resources(_spec(commands=[argv]))
        assert (workers, declared["cores"]) == (4, 4), argv
        assert declared["ram_gb"] == 4 * host / hrq.GIB
    assert hvs.stage_resources(_spec(commands=[(*PYTEST, "-n", "0")]))[0] == 1


@pytest.mark.parametrize(
    "command",
    [
        (*PYTEST, "-n", "auto"),
        ("pytest", "-n", "logical"),
        ("cmake", "--build", "build"),
        ("ctest",),
        ("npm", "test"),
        ("python", "scripts/check.py"),
        ("some-unknown-tool",),
    ],
)
def test_a_wide_or_unknown_command_declares_the_full_bound(host, command):
    bound = hvs.stage_worker_bound(spare=True)
    assert bound == 9
    workers, declared = hvs.stage_resources(_spec(commands=[command]))
    assert (workers, declared["cores"]) == (bound, bound)


def test_an_explicit_width_above_the_bound_is_clamped_to_it(host):
    assert hvs.stage_resources(_spec(commands=[(*PYTEST, "-n", "64")]))[0] == 9


def test_a_mixed_stage_declares_its_widest_command(host):
    mixed = _spec(commands=[("git", "status"), (*PYTEST, "-n", "3"), ("ruff", "check")])
    assert hvs.stage_resources(mixed)[0] == 3
    mixed = _spec(commands=[("git", "status"), (*PYTEST, "-n", "auto")])
    assert hvs.stage_resources(mixed)[0] == 9
    mixed = _spec(commands=[(*PYTEST, "-n", "2"), ("cmake", "--build", "b")])
    assert hvs.stage_resources(mixed)[0] == 9


def test_commands_and_a_sweep_declare_the_larger_of_both(host):
    tests = ["tests/a.py", "tests/b.py", "tests/c.py", "tests/d.py"]
    assert hvs.stage_resources(_spec([("git", "status")], tests, 4))[0] == 4
    assert hvs.stage_resources(_spec([("git", "status")], tests, 8))[0] == 4  # one shard a test
    assert hvs.stage_resources(_spec([(*PYTEST, "-n", "6")], tests, 2))[0] == 6
    assert hvs.stage_resources(_spec([(*PYTEST, "-n", "2")], tests, 3))[0] == 3
    assert hvs.stage_resources(_spec([("cmake", "x")], tests, 2))[0] == 9
    assert hvs.stage_resources(_spec([("git", "status")], tests, 64))[0] == 4


def test_the_declaration_is_never_below_one_nor_above_the_spare_bound(host):
    assert hvs.stage_resources(_spec([("git", "status")], ["tests/a.py"], 0))[0] == 1
    assert hvs.stage_resources(_spec([("git", "status")], [], 5))[0] == 1
    many = [f"tests/t{index}.py" for index in range(40)]
    assert hvs.stage_resources(_spec([("git", "status")], many, 40))[0] == 9
    assert hvs.stage_resources(_spec([("cmake",)], many, 40))[0] == 9


def test_a_spec_without_commands_declares_what_it_did_before(host):
    bound = hvs.stage_worker_bound(spare=True)
    for tests, processes in (
        ([], 0),
        (["tests/a.py"], 8),
        (["tests/a.py", "tests/b.py", "tests/c.py"], 8),
        (["tests/a.py", "tests/b.py", "tests/c.py"], 2),
        ([f"tests/t{index}.py" for index in range(40)], 40),
        (["tests/a.py"], 0),
    ):
        expected = max(1, min(bound, processes, len(tests)))
        workers, declared = hvs.stage_resources(_spec(tests=tests, processes=processes))
        assert workers == expected and declared["cores"] == expected, (tests, processes)
        assert declared["ram_gb"] == expected * host / hrq.GIB


def test_an_unmeasured_host_keeps_the_full_bound_for_an_unknown_command(monkeypatch, host):
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *_a: None)
    monkeypatch.setattr(platform_io, "total_memory_bytes", lambda *_a: None)
    assert hvs.stage_resources(_spec(commands=[("cmake",)]))[0] == 12
    assert hvs.stage_resources(_spec(commands=[("git", "status")]))[0] == 1


# --- admission -----------------------------------------------------------------------


def _peak_holders(db: Path, declarations, hold_seconds: float = 0.4) -> int:
    """Most stages that held ``cpu_heavy`` at once, under the observed host budget."""
    # The runtime DB exists before anyone queues, as in production.
    hrq.release(db, hrq.enqueue(db, CPU, "seed"))
    budget = hrq.host_observer(hrq.resource_request(declarations[0]))()
    lock, state = threading.Lock(), {"active": 0, "peak": 0}

    def hold(name: str, declared: dict) -> None:
        with hrq.held(
            db, CPU, name, max_wait_seconds=30, poll_seconds=0.01, is_alive=_alive,
            resources=declared, observe=lambda: budget,
        ):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(hold_seconds)
            with lock:
                state["active"] -= 1

    threads = [
        threading.Thread(target=hold, args=(f"stage{index}", declared))
        for index, declared in enumerate(declarations)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return state["peak"]


def test_two_width_one_stages_hold_cpu_heavy_together(tmp_path, host):
    db = tmp_path / "runtime" / "task_queue.sqlite"
    narrow = hvs.stage_resources(_spec(commands=[("git", "status")]))[1]
    other = hvs.stage_resources(_spec(commands=[("ruff", "check", "src")]))[1]
    assert narrow["cores"] == other["cores"] == 1
    assert _peak_holders(db, [narrow, other]) == 2


def test_an_auto_stage_still_excludes_other_stages(tmp_path, host):
    db = tmp_path / "runtime" / "task_queue.sqlite"
    wide = hvs.stage_resources(_spec(commands=[(*PYTEST, "-n", "auto")]))[1]
    assert wide["cores"] == 9
    assert _peak_holders(db, [wide, wide]) == 1


# --- the config of the tree sizes a pytest row without ``-n`` ------------------------

LOADFILE = "-n auto --dist loadfile"


def _width(argv, root, bound: int = BOUND) -> int:
    return hvs.command_width(argv, bound, root)


def test_one_file_under_loadfile_addopts_runs_one_process(tmp_path, lane):
    root = _tree(tmp_path, LOADFILE)
    assert _width(("pytest", "tests/a.py"), root) == 1
    assert _width((*PYTEST, "-q", "tests/a.py::test_x"), root) == 1


def test_files_under_loadfile_addopts_declare_their_count_up_to_the_bound(tmp_path, lane):
    root = _tree(tmp_path, LOADFILE)
    assert _width(("pytest", "tests/a.py", "tests/b.py", "tests/c.py"), root) == 3
    twenty = [f"tests/t{index}.py" for index in range(20)]
    assert _width(("pytest", *twenty), root) == BOUND


def test_a_directory_or_missing_target_under_auto_addopts_declares_the_bound(tmp_path, lane):
    root = _tree(tmp_path, LOADFILE)
    assert _width(("pytest", "tests"), root) == BOUND
    assert _width(("pytest",), root) == BOUND
    assert _width(("pytest", "tests/*.py"), root) == BOUND


def test_a_config_without_n_or_without_a_file_declares_one_worker(tmp_path, lane, monkeypatch):
    quiet = _tree(tmp_path, "-q -rs", "quiet")
    assert _width(("pytest", "tests/a.py", "tests/b.py"), quiet) == 1
    assert _width(("pytest", "tests"), quiet) == 1
    # No config anywhere: a temp directory inside this repository would find its pyproject.toml.
    monkeypatch.setattr(validation_runner, "_PYTEST_CONFIG_FILE_NAMES", ())
    bare = _tree(tmp_path, None, "bare")
    assert _width(("pytest", "tests/a.py"), bare) == 1


def test_an_unknown_config_never_guesses_low(tmp_path, lane):
    assert _width(("pytest", "tests/a.py"), None) == BOUND
    assert _width(("pytest", "tests/a.py"), _tree(tmp_path, "-c other.ini", "odd")) == BOUND
    (_tree(tmp_path, None, "broken") / "pyproject.toml").write_text("[[", encoding="utf-8")
    assert _width(("pytest", "tests/a.py"), tmp_path / "broken") == BOUND


def test_a_config_n_without_loadfile_is_its_own_width(tmp_path, lane):
    assert _width(("pytest", "tests/a.py"), _tree(tmp_path, "-n 3", "three")) == 3
    assert _width(("pytest", "tests/a.py"), _tree(tmp_path, "-n 0", "zero")) == 1


def test_an_argv_n_other_than_loadfile_is_not_capped_by_the_file_count(tmp_path, lane):
    root = _tree(tmp_path, LOADFILE)
    assert _width(("pytest", "-n", "8", "--dist=worksteal", "tests/a.py"), root) == 8
    assert _width(("pytest", "-n", "auto", "--dist=worksteal", "tests/a.py"), root) == BOUND
    assert _width(("pytest", "-n", "0", "tests/a.py", "tests/b.py"), root) == 1


def test_the_width_root_is_the_candidate_with_a_config_else_the_base(tmp_path):
    configured = _tree(tmp_path, "-q", "configured")
    bare, base = _tree(tmp_path, None, "bare"), _tree(tmp_path, None, "base")
    assert hvs._width_root(configured, base) == configured
    assert hvs._width_root(bare, base) == base
    assert hvs._width_root(bare, None) is None


def test_the_row_runs_with_the_argv_its_width_was_declared_from(tmp_path, lane, host):
    tree = _tree(tmp_path, LOADFILE, "tree")
    candidate = _tree(tmp_path, LOADFILE, "candidate")
    (tree / "tests" / "a.py").write_text("", encoding="utf-8")
    db = tmp_path / "runtime" / "task_queue.sqlite"
    hrq.release(db, hrq.enqueue(db, CPU, "seed"))
    seen: list[list[str]] = []

    def runner(argv, _cwd):
        seen.append(list(argv))
        return {"returncode": 0, "timed_out": False, "stdout_tail": "", "stderr_tail": ""}

    def build() -> hvs.TreeHandle:
        return hvs.TreeHandle(path=tree, record={}, changed=lambda: [], cleanup=lambda: None)

    spec = _spec(commands=[(*PYTEST, "tests/a.py")])
    result = hvs.run_host_stage(
        repo_root=tmp_path, request_id="req_03167", task_id="T", spec=spec,
        tree_ops=hvs.TreeOps(build_candidate=build, build_base=build), base_oid="b" * 40,
        candidate_root=candidate, allowed_writes=(), db_path=db, runner=runner,
        resource_wait_seconds=10, resource_kwargs={"is_alive": _alive, "poll_seconds": 0.01},
    )
    assert result["resource"]["resources"]["cores"] == 1  # one file: one process, not the bound
    assert len(seen) == 1
    assert seen[0][:4] == [*PYTEST, "tests/a.py"] and seen[0][-2:] == ["-n", "0"]
    assert spec.commands == ((*PYTEST, "tests/a.py"),)  # every key stays on the declared argv
