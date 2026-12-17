"""NF-2026-02809: a relative argv[0] resolves against the step cwd inside the job tree.

Windows CreateProcess resolves a relative executable against the PARENT's cwd,
not Popen's ``cwd=``; ``_run_step`` therefore hands Popen an absolute path
beneath the job tree. Popen is replaced by a spy that records the argv and then
raises OSError, so no process is ever spawned and the assertions are identical
on Windows and POSIX.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_job  # noqa: E402


@pytest.fixture
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def spy(args, *_rest, **_kwargs):
        calls.append(list(args))
        raise OSError("spawn stubbed by test")

    monkeypatch.setattr(host_job.subprocess, "Popen", spy)
    return calls


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    tree.mkdir()
    return tree


def _put(base: Path, relative: str) -> Path:
    target = base / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("print('x')\n", encoding="utf-8")
    return target


def _run(tmp_path: Path, tree: Path, argv: list[str], **extra) -> dict:
    step = {"name": "s", "kind": "run", "argv": argv, **extra}
    return host_job._run_step(step, tree, tmp_path / "logs" / "s.log", {}, tmp_path / "rec.json")


def test_relative_argv0_only_in_tree_spawns_the_tree_file(
    tmp_path: Path, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    expected = str(_put(tree, "bin/tool.py").resolve())
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    row = _run(tmp_path, tree, ["bin/tool.py", "--flag"])

    assert spawned == [[expected, "--flag"]]
    assert Path(expected).is_absolute()
    assert row["argv"] == [expected, "--flag"]
    assert row["rc"] is None and row["spawn_error"].startswith("OSError:")


def test_tree_copy_wins_over_a_decoy_under_the_process_cwd(
    tmp_path: Path, spawned: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = _tree(tmp_path)
    expected = str(_put(tree, "bin/tool.py").resolve())
    decoy_root = tmp_path / "decoy"
    decoy = str(_put(decoy_root, "bin/tool.py").resolve())
    monkeypatch.chdir(decoy_root)

    row = _run(tmp_path, tree, ["bin/tool.py"])

    assert spawned == [[expected]]
    assert spawned[0][0] != decoy
    assert not Path(spawned[0][0]).is_relative_to(decoy_root.resolve())
    assert row["argv"][0] == expected


def test_relative_argv0_resolves_against_the_step_cwd(
    tmp_path: Path, spawned: list[list[str]]
) -> None:
    tree = _tree(tmp_path)
    root_copy = str(_put(tree, "bin/tool.py").resolve())
    expected = str(_put(tree, "sub/bin/tool.py").resolve())

    row = _run(tmp_path, tree, ["bin/tool.py"], cwd="sub")

    assert spawned == [[expected]] and expected != root_copy
    assert row["argv"][0] == expected
    assert row["cwd"] == str((tree / "sub").resolve())

    # ``..`` that stays inside the tree is still resolved from the step cwd.
    spawned.clear()
    _run(tmp_path, tree, ["../bin/tool.py"], cwd="sub")
    assert spawned == [[root_copy]]


@pytest.mark.parametrize(
    ("argv0", "cwd"),
    [("../outside/tool.py", None), ("../../outside/tool.py", "sub"), ("./../tool.py", None)],
)
def test_relative_argv0_escaping_the_tree_is_refused_without_spawn(
    tmp_path: Path, spawned: list[list[str]], argv0: str, cwd: str | None
) -> None:
    tree = _tree(tmp_path)
    (tree / "sub").mkdir()
    _put(tmp_path, "outside/tool.py")
    extra = {"cwd": cwd} if cwd else {}

    with pytest.raises(host_job.HostJobError) as caught:
        _run(tmp_path, tree, [argv0], **extra)

    assert caught.value.reason == "host_job_argv0_outside_tree"
    assert str(caught.value) == f"host_job_argv0_outside_tree:{argv0}"
    assert spawned == []
    assert not (tmp_path / "logs" / "s.log").exists()


def test_escaping_argv0_is_a_failed_row_through_the_step_executor(
    tmp_path: Path, spawned: list[list[str]]
) -> None:
    tree = _tree(tmp_path)
    path = tmp_path / "job" / "record.json"
    path.parent.mkdir()
    record: dict = {"attempt": 1}
    step = {"name": "s", "kind": "run", "argv": ["../outside/tool.py"]}

    row = host_job._execute(step, record, path, tmp_path, tree, "step")

    assert row["rc"] == 1
    assert row["error"] == "host_job_argv0_outside_tree:../outside/tool.py"
    assert spawned == []
    assert record["rows"][-1]["error"] == row["error"]


@pytest.mark.parametrize("argv0", ["python", "tool.exe"])
def test_bare_program_name_is_passed_unchanged(
    tmp_path: Path, spawned: list[list[str]], argv0: str
) -> None:
    tree = _tree(tmp_path)
    _put(tree, argv0)  # even a same-named file in the tree never replaces PATH lookup

    row = _run(tmp_path, tree, [argv0, "-V"])

    assert spawned == [[argv0, "-V"]]
    assert row["argv"] == [argv0, "-V"]


def test_absolute_argv0_is_passed_unchanged(tmp_path: Path, spawned: list[list[str]]) -> None:
    tree = _tree(tmp_path)

    _run(tmp_path, tree, [sys.executable, "-V"])

    assert spawned == [[sys.executable, "-V"]]
