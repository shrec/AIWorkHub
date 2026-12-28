"""NF-2026-03289: a gitignored input a failed row names is hydrated once and remembered."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from aiworkhub import process_launcher_validation as validation
from aiworkhub import validation_inputs
from aiworkhub.worker_workspace import (
    WorkspaceError,
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


def _repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / ".gitignore").write_text(
        "data/lex.jsonl\ndata/other.jsonl\n.env\n.aiworkhub/runtime/\n",
        encoding="utf-8",
    )
    (repo / "pkg").mkdir()
    (repo / "pkg" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    (repo / "data").mkdir()
    (repo / "data" / "lex.jsonl").write_text('{"w": 1}\n', encoding="utf-8")
    (repo / "data" / "other.jsonl").write_text('{"w": 2}\n', encoding="utf-8")
    (repo / "untracked.txt").write_text("not ignored\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    return repo


def _row(text: str, **extra) -> dict:
    row = {
        "command": "python -m pytest -q",
        "returncode": 1,
        "timed_out": False,
        "stdout_tail": text,
        "stderr_tail": "",
    }
    row.update(extra)
    return row


@pytest.fixture()
def trees(tmp_path: Path):
    repo = _repo(tmp_path)
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    return repo, tree


def _names(repo: Path, tree: Path, text: str, **extra) -> list[str]:
    return validation_inputs.missing_ignored_inputs(repo, tree, [_row(text, **extra)])


def test_absolute_path_under_tree_is_hydrated(trees) -> None:
    repo, tree = trees
    text = f"error: cannot open '{tree / 'data' / 'lex.jsonl'}'"
    assert _names(repo, tree, text) == ["data/lex.jsonl"]


def test_relative_and_doubled_backslash_forms(trees) -> None:
    repo, tree = trees
    assert _names(repo, tree, "cannot open data/lex.jsonl") == ["data/lex.jsonl"]
    assert _names(repo, tree, "see data\\\\other.jsonl: 12") == ["data/other.jsonl"]
    assert _names(repo, tree, "no wording at all 'data/lex.jsonl'") == ["data/lex.jsonl"]


def test_union2_path_on_another_drive_maps_onto_the_tree(trees) -> None:
    repo, tree = trees
    text = "cannot open D:/x/union2_ab_cd/worktree/data/lex.jsonl"
    assert _names(repo, tree, text) == ["data/lex.jsonl"]
    text = "cannot open D:\\\\x\\\\union2_ab_cd\\\\worktree\\\\data\\\\lex.jsonl"
    assert _names(repo, tree, text) == ["data/lex.jsonl"]


def test_refusals(trees, tmp_path: Path) -> None:
    repo, tree = trees
    outside = tmp_path / "elsewhere" / "data" / "lex.jsonl"
    assert _names(repo, tree, "cannot open tracked.txt") == []  # tracked and in the tree
    (tree / "tracked.txt").unlink()
    assert _names(repo, tree, "cannot open tracked.txt") == []  # tracked, not ignored
    assert _names(repo, tree, "cannot open untracked.txt") == []  # untracked, not ignored
    assert _names(repo, tree, "cannot open .env") == []  # secret name
    assert _names(repo, tree, f"cannot open '{outside}'") == []  # outside the tree
    assert _names(repo, tree, "cannot open ../data/lex.jsonl") == []
    assert _names(repo, tree, "cannot open data/missing.jsonl") == []  # not in the repo
    (tree / "data").mkdir()
    (tree / "data" / "lex.jsonl").write_text("x", encoding="utf-8")
    assert _names(repo, tree, "cannot open data/lex.jsonl") == []  # already in the tree
    (tree / "data" / "lex.jsonl").unlink()
    assert _names(repo, tree, "cannot open data/lex.jsonl", timed_out=True) == []
    assert _names(repo, tree, "cannot open data/lex.jsonl", returncode=0) == []
    assert _names(repo, tree, "cannot open data/lex.jsonl", launch_error="x") == []


def test_symlink_is_refused(trees) -> None:
    repo, tree = trees
    link = repo / "data" / "link.jsonl"
    try:
        link.symlink_to(repo / "data" / "lex.jsonl")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    (repo / ".gitignore").write_text("data/*.jsonl\n", encoding="utf-8")
    assert _names(repo, tree, "cannot open data/link.jsonl") == []


@pytest.mark.parametrize(
    ("built", "marker", "text"),
    [
        ("out/build/default/app.exe", None, ""),
        ("Build/app.exe", None, ""),
        ("svc/bin/Debug/net8.0/svc.dll", None, ""),
        ("cmake-dev/app.exe", "cmake-dev/CMakeCache.txt", "CMAKE_GENERATOR:INTERNAL=Ninja\n"),
        ("cmake-dev/sub/app.exe", "cmake-dev/CTestTestfile.cmake", "subdirs(sub)\n"),
        ("cargo-dev/app.exe", "cargo-dev/CACHEDIR.TAG", "Signature: 8a477f597d28d172789f06886806bc55\n"),
    ],
)
def test_a_build_output_is_never_an_input(trees, built, marker, text) -> None:
    """A learned program is rebuilt by every card and then costs the build tree its grant."""
    repo, tree = trees
    (repo / ".gitignore").write_text(f"{built}\n.aiworkhub/runtime/\n", encoding="utf-8")
    (repo / built).parent.mkdir(parents=True)
    (repo / built).write_bytes(b"MZ")
    if marker is not None:
        (repo / marker).write_text(text, encoding="utf-8")
    assert _names(repo, tree, f"Could not find executable {tree / built}") == []
    baseline = validation_inputs.repo_validation_input_paths(repo)
    validation_inputs.remember_inputs(repo, [built])  # learned by an earlier version
    assert validation_inputs.repo_validation_input_paths(repo) == baseline


def test_caps_return_nothing(trees, monkeypatch) -> None:
    repo, tree = trees
    text = "cannot open data/lex.jsonl and data/other.jsonl"
    assert _names(repo, tree, text) == ["data/lex.jsonl", "data/other.jsonl"]
    monkeypatch.setattr(validation_inputs, "MAX_HYDRATED_FILES", 1)
    assert _names(repo, tree, text) == []
    monkeypatch.setattr(validation_inputs, "MAX_HYDRATED_FILES", 32)
    monkeypatch.setattr(validation_inputs, "MAX_HYDRATED_BYTES", 10)
    assert _names(repo, tree, text) == []


def test_learned_path_is_listed_while_the_file_exists(trees) -> None:
    repo, _tree = trees
    baseline = validation_inputs.repo_validation_input_paths(repo)
    assert "data/lex.jsonl" not in baseline
    validation_inputs.remember_inputs(repo, ["data/lex.jsonl"])
    stored = json.loads(
        (repo / validation_inputs.LEARNED_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert stored["schema_id"] == "aiworkhub.validation_inputs_learned.v1"
    assert stored["paths"] == ["data/lex.jsonl"]
    assert "data/lex.jsonl" in validation_inputs.repo_validation_input_paths(repo)
    (repo / "data" / "lex.jsonl").unlink()
    assert validation_inputs.repo_validation_input_paths(repo) == baseline


def test_learned_file_keeps_newest_256_sorted_and_refuses_private(trees) -> None:
    repo, _tree = trees
    validation_inputs.remember_inputs(repo, [f"d/f{index:04d}.bin" for index in range(300)])
    validation_inputs.remember_inputs(repo, ["d/zzz.bin"])
    stored = json.loads(
        (repo / validation_inputs.LEARNED_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert len(stored["paths"]) == 256
    assert stored["paths"] == sorted(stored["paths"])
    assert "d/zzz.bin" in stored["paths"] and "d/f0000.bin" not in stored["paths"]
    with pytest.raises(WorkspaceError):
        validation_inputs.remember_inputs(repo, [".env"])


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"schema_id": "other", "paths": ["data/lex.jsonl"]}',
        '{"schema_id": "aiworkhub.validation_inputs_learned.v1", "paths": [1]}',
    ],
)
def test_malformed_learned_file_adds_nothing(trees, content: str) -> None:
    repo, _tree = trees
    baseline = validation_inputs.repo_validation_input_paths(repo)
    target = repo / validation_inputs.LEARNED_RELATIVE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    assert validation_inputs.repo_validation_input_paths(repo) == baseline


def test_malformed_declared_config_still_raises(trees) -> None:
    repo, _tree = trees
    config = repo / validation_inputs.CONFIG_RELATIVE_PATH
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{broken", encoding="utf-8")
    with pytest.raises(WorkspaceError):
        validation_inputs.repo_validation_input_paths(repo)


_CARD = {
    "allowed_writes": ["pkg/feature.py"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
    "checkout": "sparse",
    "validation": ["python -c \"print('probe')\""],
}


def _run_snapshot(tmp_path: Path, monkeypatch, run_validations):
    repo = _repo(tmp_path)
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    candidate = create_workspace(repo, "nf03289", _CARD, "validation")
    (candidate.path / "pkg" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    try:
        rows, receipt = validation.run_full_snapshot_validations(
            candidate,
            _CARD,
            {"adapter_id": "claude_cli"},
            ["pkg/feature.py"],
            create_snapshot=create_combined_validation_workspace,
            cleanup_workspace=cleanup_workspace,
            run_validations=run_validations,
            route_resolver=lambda _metadata: {},
            baseline_comparer=lambda *args, **kwargs: args[3],
        )
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)
    return repo, rows, receipt


def _runner(calls: list[Path], *, always_fail: bool):
    def run(workspace, commands, **_route):
        calls.append(Path(workspace.path))
        target = Path(workspace.path) / "data" / "lex.jsonl"
        if target.exists() and not always_fail:
            return [{"command": commands[0], "returncode": 0, "timed_out": False}]
        return [_row(f"cannot open '{target}'", command=commands[0])]

    return run


def test_run_hydrates_reruns_once_and_remembers(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    repo, rows, receipt = _run_snapshot(tmp_path, monkeypatch, _runner(calls, always_fail=False))
    assert [row["returncode"] for row in rows] == [0]
    assert len(calls) == 2
    assert receipt["validation_inputs_hydrated"] == ["data/lex.jsonl"]
    assert "data/lex.jsonl" in validation_inputs.repo_validation_input_paths(repo)


def test_second_failure_is_returned_without_a_third_run(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []
    _repo_path, rows, receipt = _run_snapshot(
        tmp_path, monkeypatch, _runner(calls, always_fail=True)
    )
    assert [row["returncode"] for row in rows] == [1]
    assert len(calls) == 2
    assert receipt["validation_inputs_hydrated"] == ["data/lex.jsonl"]


def test_nothing_to_hydrate_runs_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[Path] = []

    def run(workspace, commands, **_route):
        calls.append(Path(workspace.path))
        return [_row("cannot open '/nowhere/data/lex.jsonl'", command=commands[0])]

    _repo_path, rows, receipt = _run_snapshot(tmp_path, monkeypatch, run)
    assert [row["returncode"] for row in rows] == [1]
    assert len(calls) == 1
    assert "validation_inputs_hydrated" not in receipt
