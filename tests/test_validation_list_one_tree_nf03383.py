"""NF-2026-03383: a validation list that needs one tree runs whole in one tree.

``cmake --preset x`` writes a build folder that ``cmake --build`` and ``ctest``
read.  A finalizer that dies after row 0 left row 0 in the signed row store, and
the retry ran rows 1..n in a new, never configured tree.  Partial reuse is now
allowed only when EVERY declared command is self-contained (pytest, ruff, mypy,
compile checks, ``node --test``/``--check``); any other command, an unknown one
included, makes the list stateful and the whole list runs again from row 0.
Full reuse (every row stored green) is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests
from aiworkhub import host_validation_stage as hvs
from aiworkhub import process_launcher_validation as validation
from aiworkhub.worker_workspace import ValidationRunError, WorkerWorkspace, WorkspaceError

_CONFIGURE = "cmake --preset x"
_BUILD = "cmake --build build"
_PYTEST = "python -m pytest -q tests/test_alpha.py"
_RUFF = "python -m ruff check src/aiworkhub/alpha.py"
_IDENTITY = "a" * 64
_SNAPSHOT_BASE = "1" * 40
_CANDIDATE = ["pkg/feature.py"]


# ------------------------------------------------------------------ the predicate


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q tests/test_a.py",
        "python -m pytest -q tests/test_a.py",
        "PYTHONPATH=src python -m pytest -q tests/test_a.py",
        "python3.12 -m pytest tests",
        "python -m ruff check src",
        "ruff check src",
        "python -m mypy src/aiworkhub/a.py",
        "mypy src/aiworkhub/a.py",
        "python -m py_compile src/aiworkhub/a.py",
        "python -m compileall -q src",
        "node --test tests/a.test.js",
        "node --check src/a.js",
        ["python", "-m", "pytest", "-q", "tests/test_a.py"],
        ("python", "-m", "ruff", "check", "src"),
    ],
)
def test_self_contained_commands_may_come_from_the_store(command: Any) -> None:
    assert validation.validation_row_is_self_contained(command) is True
    assert validation.validation_list_is_stateful([command]) is False


@pytest.mark.parametrize(
    "command",
    [
        _CONFIGURE,
        _BUILD,
        "ctest --test-dir build",
        "ninja -C build",
        "make test",
        "cargo test",
        "dotnet test",
        "npm run build",
        "node scripts/build.js",
        "python scripts/prepare.py",
        'python -c "print(1)"',
        "./run_checks.sh",
        "some-unknown-tool --flag",
        "cd build && pytest -q tests/test_a.py",
        "pytest -q tests/test_a.py; make",
        "",
        "   ",
        None,
        [],
        ["cmake", "--build", "build"],
    ],
)
def test_any_other_or_unknown_command_makes_the_list_stateful(command: Any) -> None:
    assert validation.validation_row_is_self_contained(command) is False
    # Unknown means stateful, even beside rows that are self-contained.
    assert validation.validation_list_is_stateful([_PYTEST, command]) is True


def test_a_list_is_stateful_unless_every_row_is_self_contained() -> None:
    assert validation.validation_list_is_stateful([_PYTEST, _RUFF]) is False
    assert validation.validation_list_is_stateful([_CONFIGURE, _BUILD]) is True
    assert validation.validation_list_is_stateful([_PYTEST, _BUILD]) is True


# ------------------------------------------------------------------ finalizer


@dataclass
class _Env:
    ws: WorkerWorkspace
    meta: dict[str, Any]
    root: Path
    trees: list[Path]


@pytest.fixture()
def env(tmp_path: Path, monkeypatch) -> _Env:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    path = tmp_path / "worktree"
    (path / "pkg").mkdir(parents=True)
    (path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    key_path = tmp_path / "server" / "audit.key"
    key_path.parent.mkdir()
    key_path.write_bytes(b"k" * 32)
    ws = WorkerWorkspace(
        request_id="finalize-request",
        repo=repo,
        path=path,
        home=tmp_path / "home",
        allowed_writes=("pkg/feature.py",),
        parent_baseline={},
        workspace_baseline={},
        base_oid="0" * 40,
    )
    monkeypatch.setattr(validation, "combined_tree_identity", lambda *_a, **_k: _IDENTITY)
    monkeypatch.setattr(accept_neighbour_tests, "run_finalization_neighbours", lambda *_a, **_k: None)
    meta = {"worker_mcp": {"audit_hmac_key_path": str(key_path)}}
    return _Env(ws=ws, meta=meta, root=tmp_path, trees=[])


class _Runner:
    """A fake executor over REAL tree folders: ``cmake --build`` reads what configure wrote."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []
        self.die_at: str | None = None

    def run_validations(self, workspace, commands, on_row=None, **_route_kwargs):
        commands = list(commands)
        self.batches.append(commands)
        tree = Path(workspace.path)
        rows: list[dict[str, Any]] = []
        for position, command in enumerate(commands):
            if command == self.die_at:
                raise RuntimeError("finalizer killed")
            red = False
            if command == _CONFIGURE:
                (tree / "build").mkdir(exist_ok=True)
                (tree / "build" / "CMakeCache.txt").write_text("configured\n", encoding="utf-8")
            elif command == _BUILD:
                red = not (tree / "build" / "CMakeCache.txt").is_file()
            rows.append({"command": command, "returncode": 1 if red else 0, "timed_out": False})
            if on_row is not None:
                on_row(position, rows[-1])
        if any(row["returncode"] for row in rows):
            raise ValidationRunError("validation_failed:red", rows)
        return rows


def _finalize(env: _Env, runner: _Runner, commands: list[str]):
    card = {
        "allowed_writes": ["pkg/feature.py"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
        "validation": list(commands),
    }

    def create_snapshot(*_args):
        # Every finalization builds a NEW union tree, as in production.
        tree = env.root / f"snapshot{len(env.trees)}"
        tree.mkdir()
        env.trees.append(tree)
        return (
            SimpleNamespace(path=tree, repo=env.ws.repo, home=env.root / "snaphome", base_oid=_SNAPSHOT_BASE),
            {"merged_paths": {}},
        )

    def no_baseline(*_args, **_kwargs):
        raise WorkspaceError("baseline_unavailable")

    return validation.run_full_snapshot_validations(
        env.ws,
        card,
        env.meta,
        _CANDIDATE,
        create_snapshot=create_snapshot,
        cleanup_workspace=lambda *_a, **_k: None,
        run_validations=runner.run_validations,
        route_resolver=lambda metadata: {"backend": metadata.get("backend")},
        baseline_comparer=no_baseline,
    )


def _killed_after_row_zero(env: _Env, runner: _Runner, commands: list[str]) -> None:
    runner.die_at = commands[1]
    with pytest.raises(RuntimeError, match="finalizer killed"):
        _finalize(env, runner, commands)
    runner.die_at = None
    assert runner.batches == [commands]


def test_a_stateful_list_retries_every_row_in_one_new_tree(env: _Env) -> None:
    commands = [_CONFIGURE, _BUILD]
    runner = _Runner()
    _killed_after_row_zero(env, runner, commands)

    rows, record = _finalize(env, runner, commands)

    # Row 0 is NOT taken from the store: both rows run, in the one retry tree.
    assert runner.batches[-1] == commands
    assert [row["command"] for row in rows] == commands
    assert not any(row.get("reused") for row in rows)
    assert record["validations_all_passed"] is True
    assert (env.trees[-1] / "build" / "CMakeCache.txt").is_file()


def test_a_stateful_list_that_is_stored_green_in_full_is_still_reused(env: _Env) -> None:
    commands = [_CONFIGURE, _BUILD]
    runner = _Runner()
    _finalize(env, runner, commands)
    before = len(runner.batches)

    rows, _record = _finalize(env, runner, commands)

    assert len(runner.batches) == before
    assert all(row.get("reused") is True for row in rows)


def test_a_self_contained_list_still_reuses_its_stored_rows(env: _Env) -> None:
    commands = [_PYTEST, _RUFF]
    runner = _Runner()
    _killed_after_row_zero(env, runner, commands)

    rows, _record = _finalize(env, runner, commands)

    assert runner.batches[-1] == [_RUFF]
    assert [row.get("reused", False) for row in rows] == [True, False]


def test_an_unknown_command_makes_the_list_stateful(env: _Env) -> None:
    commands = [_PYTEST, "some-unknown-tool --flag"]
    runner = _Runner()
    _killed_after_row_zero(env, runner, commands)

    rows, _record = _finalize(env, runner, commands)

    assert runner.batches[-1] == commands
    assert not any(row.get("reused") for row in rows)


# ------------------------------------------------------------------ host stage

_REQUEST = "req_nf03383_0123456789"
_TASK = "TASK_NF03383"
_CHANGED = "src/aiworkhub/changed.py"
_HOST_CONFIGURE = ("cmake", "--preset", "x")
_HOST_BUILD = ("cmake", "--build", "build")
_HOST_PYTEST_A = ("python", "-m", "pytest", "-q", "tests/test_alpha.py")
_HOST_PYTEST_B = ("python", "-m", "pytest", "-q", "tests/test_beta.py")
_GREEN = "..\n2 passed in 0.10s\n"


class _Harness:
    """The real stage; every build of the candidate tree is a NEW folder."""

    def __init__(self, root: Path, commands: tuple[tuple[str, ...], ...]) -> None:
        self.root = root
        self.candidate = root / "candidate"
        self.db = root / "runtime" / "hub.sqlite"
        self.spec = hvs.HostStageSpec(commands=commands, sweep_tests=(), sweep_processes=1)
        self.ran: list[tuple[str, ...]] = []
        self.trees: list[Path] = []
        self.failing: set[tuple[str, ...]] = set()
        (self.candidate / "src" / "aiworkhub").mkdir(parents=True, exist_ok=True)
        (self.candidate / _CHANGED).write_text("VALUE = 1\n", encoding="utf-8")

    def build_candidate(self) -> hvs.TreeHandle:
        tree = self.root / f"cand_tree{len(self.trees)}"
        tree.mkdir()
        self.trees.append(tree)
        return hvs.TreeHandle(path=tree, record={}, changed=lambda: [], cleanup=lambda: None)

    def runner(self, argv, cwd):  # noqa: ANN001
        key = tuple(argv)
        self.ran.append(key)
        red = key in self.failing
        if key == _HOST_CONFIGURE:
            (Path(cwd) / "build").mkdir(exist_ok=True)
            (Path(cwd) / "build" / "CMakeCache.txt").write_text("configured\n", encoding="utf-8")
        elif key == _HOST_BUILD:
            red = red or not (Path(cwd) / "build" / "CMakeCache.txt").is_file()
        return {
            "argv": list(argv),
            "returncode": 1 if red else 0,
            "timed_out": False,
            "duration_seconds": 1.0,
            "stdout_tail": "F\n1 failed in 0.10s\n" if red else _GREEN,
            "stderr_tail": "",
        }

    def run(self) -> dict[str, Any]:
        self.ran = []

        def build_base() -> hvs.TreeHandle:
            raise AssertionError("no sweep, so no base tree")

        return hvs.run_host_stage(
            repo_root=self.root,
            request_id=_REQUEST,
            task_id=_TASK,
            spec=self.spec,
            tree_ops=hvs.TreeOps(
                build_candidate=self.build_candidate, build_base=build_base, candidate_paths=(_CHANGED,)
            ),
            base_oid="b" * 40,
            candidate_root=self.candidate,
            allowed_writes=(_CHANGED,),
            db_path=self.db,
            runner=self.runner,
            python="python",
            cpu_capacity=8,
            resource_kwargs={"is_alive": lambda _pid: True, "poll_seconds": 0.01},
        )


def _reused(result: dict[str, Any]) -> list[bool]:
    return [hvs.ROW_REUSED_FIELD in row for row in result["host_commands"]]


def _harness(tmp_path: Path, commands: tuple[tuple[str, ...], ...]) -> _Harness:
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    for test in ("tests/test_alpha.py", "tests/test_beta.py"):
        (tmp_path / test).write_text("def test_ok():\n    pass\n", encoding="utf-8")
    return _Harness(tmp_path, commands)


def test_the_host_stage_runs_a_stateful_list_whole_in_one_tree(tmp_path: Path) -> None:
    harness = _harness(tmp_path, (_HOST_CONFIGURE, _HOST_BUILD))
    harness.failing = {_HOST_BUILD}
    first = harness.run()
    assert first["state"] == "failed" and harness.ran == [_HOST_CONFIGURE, _HOST_BUILD]

    harness.failing = set()
    second = harness.run()

    # Row 0 was stored green, yet the retry runs it again in the new tree.
    assert harness.ran == [_HOST_CONFIGURE, _HOST_BUILD]
    assert second["state"] == "passed" and _reused(second) == [False, False]
    assert (harness.trees[-1] / "build" / "CMakeCache.txt").is_file()


def test_the_host_stage_reuses_a_stateful_list_stored_green_in_full(tmp_path: Path) -> None:
    harness = _harness(tmp_path, (_HOST_CONFIGURE, _HOST_BUILD))
    assert harness.run()["state"] == "passed"

    second = harness.run()

    assert harness.ran == [] and _reused(second) == [True, True]


def test_the_host_stage_still_reuses_single_rows_of_a_self_contained_list(tmp_path: Path) -> None:
    harness = _harness(tmp_path, (_HOST_PYTEST_A, _HOST_PYTEST_B))
    harness.failing = {_HOST_PYTEST_B}
    assert harness.run()["state"] == "failed"

    harness.failing = set()
    second = harness.run()

    assert harness.ran == [_HOST_PYTEST_B]
    assert second["state"] == "passed" and _reused(second) == [True, False]


def test_the_host_stage_and_the_finalizer_share_one_predicate(monkeypatch, tmp_path: Path) -> None:
    seen: list[Any] = []

    def stateful(commands):
        seen.append(list(commands))
        return True

    monkeypatch.setattr(validation, "validation_list_is_stateful", stateful)
    harness = _harness(tmp_path, (_HOST_PYTEST_A, _HOST_PYTEST_B))
    harness.failing = {_HOST_PYTEST_B}
    harness.run()
    harness.failing = set()
    harness.run()

    assert seen and seen[-1] == [_HOST_PYTEST_A, _HOST_PYTEST_B]
    assert harness.ran == [_HOST_PYTEST_A, _HOST_PYTEST_B]
