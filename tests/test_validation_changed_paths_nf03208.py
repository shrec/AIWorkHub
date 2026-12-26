"""NF-2026-03208: a validation row is told which files the candidate changed.

Real git repositories for the delta, a faked child launch for the rows (the
file is read inside the fake because the scratch is torn down afterwards).
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import validation_changed_paths as vcp  # noqa: E402
from aiworkhub import validation_row_env, worker_workspace  # noqa: E402

VAR = vcp.CHANGED_PATHS_FILE_ENV


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603, S607 -- fixed argv, test repo only
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8",
    )
    return done.stdout.strip()


def _workspace(tmp_path: Path, **kwargs: Any) -> worker_workspace.WorkerWorkspace:
    root = tmp_path / "ws"
    tree = root / "worktree"
    for path in (root / "repo", tree, root / "home"):
        path.mkdir(parents=True)
    _git(tree, "init", "-q")
    for name, text in {"a.txt": "a\n", "b.txt": "b\n", "sub/c.txt": "c\n", ".gitignore": "*.log\n"}.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text, encoding="utf-8")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "base")
    fields: dict[str, Any] = {"base_oid": _git(tree, "rev-parse", "HEAD")}
    fields.update(kwargs)
    return worker_workspace.WorkerWorkspace(
        request_id="nf03208", repo=root / "repo", path=tree, home=root / "home",
        allowed_writes=(), parent_baseline={}, workspace_baseline={}, **fields,
    )


def _patch_launch(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Run ``run_validations`` for real up to the child launch; record each row's file."""
    seen: list[dict[str, Any]] = []
    for name in (
        worker_workspace.VALIDATION_EXEC_SCRATCH_ROOT_ENV,
        worker_workspace.runtime_temp.TEMP_ROOT_ENV,
        worker_workspace.VALIDATION_SHORT_TMP_ROOT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(worker_workspace, "_probe_exec_capable_dir", lambda _d: True)
    monkeypatch.setattr(worker_workspace, "_probe_metadata_capable_dir", lambda _d: True)
    monkeypatch.setattr(worker_workspace, "_LANDLOCK_SUN_PATH_BUDGET", 1 << 16)
    monkeypatch.setattr(worker_workspace, "sanitized_env", lambda *_a, **_k: {})
    monkeypatch.setattr(
        worker_workspace, "python_candidate_authority", lambda _ws: {"digest": "", "sources": []}
    )
    monkeypatch.setattr(
        worker_workspace, "_normalize_validation_interpreter_argv",
        lambda _ws, tokens, **_k: (tokens, None),
    )
    monkeypatch.setattr(
        worker_workspace, "_normalize_trusted_validation_executable_argv_with_authority",
        lambda tokens, _repo: (tokens, (), None),
    )
    monkeypatch.setattr(worker_workspace, "_validation_needs_semlock_dev_shm", lambda *_a: False)
    monkeypatch.setattr(
        worker_workspace, "sandbox_argv", lambda _ws, _adapter, argv, **_kw: list(argv)
    )

    def _run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        value = kwargs["env"].get(VAR)
        lines = None
        if value is not None and Path(value).is_file():
            lines = Path(value).read_bytes().decode("utf-8").split("\n")
        seen.append({"value": value, "lines": lines})
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(worker_workspace.subprocess, "run", _run)
    return seen


def _run_rows(workspace: Any, *rows: str) -> None:
    worker_workspace.run_validations(workspace, list(rows), backend="landlock")


def _listed(entry: dict[str, Any]) -> list[str]:
    assert entry["lines"] is not None and entry["lines"][-1] == ""
    return entry["lines"][:-1]


def _change_tree(tree: Path) -> None:
    (tree / "a.txt").write_text("changed\n", encoding="utf-8")
    (tree / "b.txt").unlink()
    (tree / "new.txt").write_text("new\n", encoding="utf-8")
    (tree / "noise.log").write_text("ignored\n", encoding="utf-8")


def test_row_gets_exactly_the_modified_added_deleted_and_untracked_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    seen = _patch_launch(monkeypatch)

    _run_rows(workspace, "tool --go")

    assert _listed(seen[0]) == ["a.txt", "b.txt", "new.txt"]


def test_rework_lists_inherited_predecessor_paths_and_dirty_seeded_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    tree = workspace.path
    (tree / "kept.txt").write_text("predecessor\n", encoding="utf-8")
    _git(tree, "add", "kept.txt")
    _git(tree, "commit", "-q", "-m", "predecessor work")  # HEAD moved; base_oid is pinned
    (tree / "sub" / "c.txt").write_text("dirty seed\n", encoding="utf-8")
    workspace = dataclasses.replace(
        workspace, inherited_rework_paths=("kept.txt",), dirty_at_seed=("sub/c.txt",)
    )
    seen = _patch_launch(monkeypatch)

    _run_rows(workspace, "tool --go")

    assert _listed(seen[0]) == ["kept.txt", "sub/c.txt"]


def test_delta_from_base_lists_every_difference_from_the_pinned_commit(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)

    assert vcp.delta_from_base(workspace) == ("a.txt", "b.txt", "new.txt")


def test_absent_when_nothing_differs_from_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    seen = _patch_launch(monkeypatch)

    _run_rows(workspace, "tool --go")

    assert seen[0]["value"] is None


@pytest.mark.parametrize(
    "case",
    ["no_base", "empty_base", "unknown_base", "git_error", "os_error", "empty_output",
     "lf_in_path", "cr_in_path"],
)
def test_delta_is_none_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    workspace = SimpleNamespace(base_oid="a" * 40, path=tmp_path)

    def _stdout(output: str):
        return lambda *_a, **_k: output

    def _raises(error: Exception):
        def _fail(*_a: Any, **_k: Any) -> str:
            raise error

        return _fail

    if case == "no_base":
        workspace.base_oid = None
    elif case == "empty_base":
        workspace.base_oid = ""
    elif case == "unknown_base":
        workspace = _workspace(tmp_path)
        workspace = dataclasses.replace(workspace, base_oid="0" * 40)
    elif case == "git_error":
        monkeypatch.setattr(vcp, "git_delta_stdout",
                            _raises(worker_workspace.WorkspaceError("git_diff_failed:x")))
    elif case == "os_error":
        monkeypatch.setattr(vcp, "git_delta_stdout", _raises(OSError("no git")))
    elif case == "empty_output":
        monkeypatch.setattr(vcp, "git_delta_stdout", _stdout(""))
    else:
        bad = {"lf_in_path": "a\nb", "cr_in_path": "a\rb"}[case]
        monkeypatch.setattr(vcp, "git_delta_stdout", _stdout(f"ok.txt\x00{bad}\x00"))

    assert vcp.delta_from_base(workspace) is None


def test_row_has_no_variable_when_the_delta_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    workspace = dataclasses.replace(workspace, base_oid=None)
    seen = _patch_launch(monkeypatch)

    _run_rows(workspace, "tool --go")

    assert seen[0]["value"] is None


def test_delta_is_sorted_and_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = SimpleNamespace(base_oid="a" * 40, path=tmp_path)
    monkeypatch.setattr(vcp, "git_delta_stdout", lambda *_a, **_k: "b\x00a\x00b\x00")

    assert vcp.delta_from_base(workspace) == ("a", "b")


def test_existing_file_is_neither_written_nor_trusted(tmp_path: Path) -> None:
    (tmp_path / "list.txt").write_text("planted\n", encoding="utf-8")

    env = vcp.changed_paths_env(
        ("a.txt",), host_dir=tmp_path, visible_dir=tmp_path, name="list.txt", declared=()
    )

    assert env == {}
    assert (tmp_path / "list.txt").read_text(encoding="utf-8") == "planted\n"


@pytest.mark.parametrize("dangling", [False, True])
def test_planted_symlink_is_not_followed(tmp_path: Path, dangling: bool) -> None:
    victim = tmp_path / "victim.txt"
    if not dangling:
        victim.write_text("keep\n", encoding="utf-8")
    try:
        os.symlink(victim, tmp_path / "list.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links cannot be created here")

    env = vcp.changed_paths_env(
        ("a.txt",), host_dir=tmp_path, visible_dir=tmp_path, name="list.txt", declared=()
    )

    assert env == {}
    assert victim.read_text(encoding="utf-8") == "keep\n" if not dangling else not victim.exists()


def test_file_format_is_utf8_lf_one_path_per_line(tmp_path: Path) -> None:
    env = vcp.changed_paths_env(
        ("dir/é.txt", "z.txt"), host_dir=tmp_path, visible_dir="/sandbox/scratch",
        name="changed-paths-3.txt", declared=(),
    )

    assert env == {VAR: str(Path("/sandbox/scratch") / "changed-paths-3.txt")}
    assert (tmp_path / "changed-paths-3.txt").read_bytes() == "dir/é.txt\nz.txt\n".encode()


def test_none_paths_and_unwritable_dir_give_no_variable(tmp_path: Path) -> None:
    kwargs = {"visible_dir": tmp_path, "name": "x.txt", "declared": ()}

    assert vcp.changed_paths_env(None, host_dir=tmp_path, **kwargs) == {}
    assert vcp.changed_paths_env(("a",), host_dir=tmp_path / "missing", **kwargs) == {}


def test_two_rows_get_two_files_and_git_is_asked_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    seen = _patch_launch(monkeypatch)
    asked: list[str] = []
    real = vcp.git_delta_stdout

    def counting(*args: Any, **kwargs: Any) -> str:
        asked.append("git")
        return real(*args, **kwargs)

    monkeypatch.setattr(vcp, "git_delta_stdout", counting)

    _run_rows(workspace, "tool --one", "tool --two")

    assert len(asked) == 1
    assert len(seen) == 2
    assert seen[0]["value"] != seen[1]["value"]
    assert _listed(seen[0]) == _listed(seen[1]) == ["a.txt", "b.txt", "new.txt"]


def test_value_declared_by_the_row_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    seen = _patch_launch(monkeypatch)
    monkeypatch.setattr(
        validation_row_env, "ALLOWED_NAME_PATTERNS", (*validation_row_env.ALLOWED_NAME_PATTERNS, VAR)
    )

    _run_rows(workspace, f"{VAR}=x tool --go")

    assert seen[0]["value"] == "x"


def test_declared_name_wins_in_the_helper(tmp_path: Path) -> None:
    env = vcp.changed_paths_env(
        ("a",), host_dir=tmp_path, visible_dir=tmp_path, name="x.txt", declared={VAR: "mine"}
    )

    assert env == {}
    assert not (tmp_path / "x.txt").exists()


def _child_env(workspace: Any, run_dir: Path, **resolution: Any) -> dict[str, str]:
    from aiworkhub import worker_ai_tools_mcp

    return worker_ai_tools_mcp._validation_child_env(workspace, resolution, run_dir)


def test_worker_lane_drops_an_inherited_value_and_writes_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv(VAR, str(tmp_path / "inherited.txt"))

    first = _child_env(workspace, run_dir)
    second = _child_env(workspace, run_dir)

    assert first[VAR] != str(tmp_path / "inherited.txt")
    assert first[VAR] != second[VAR]
    assert Path(first[VAR]).read_text(encoding="utf-8") == "a.txt\nb.txt\nnew.txt\n"


def test_worker_lane_never_forwards_an_inherited_value_without_a_delta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = dataclasses.replace(_workspace(tmp_path), base_oid=None)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv(VAR, "/inherited")

    assert VAR not in _child_env(workspace, run_dir)


def test_worker_lane_keeps_a_value_the_row_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv(VAR, "/inherited")

    env = _child_env(
        workspace, run_dir, row_env_overlay={"assignments": {VAR: "declared"}, "path_dirs": []}
    )

    assert env[VAR] == "declared"
    assert not list(run_dir.glob("changed-paths-*.txt"))


def test_worker_lane_gets_the_base_through_the_sealed_packet(tmp_path: Path) -> None:
    """The worker's own server rebuilds its workspace from the packet alone."""
    from aiworkhub import worker_ai_tools_mcp

    workspace = _workspace(tmp_path)
    _change_tree(workspace.path)
    packet_path = worker_workspace.seal_worker_contract_packet(workspace, {})
    assert packet_path is not None
    ctx = SimpleNamespace(
        contract_packet_path=packet_path, repo=workspace.path, authority_repo=workspace.repo,
        request_id="nf03208", allowed_writes=(),
    )
    rebuilt = worker_ai_tools_mcp._packet_workspace(
        ctx, json.loads(packet_path.read_text(encoding="utf-8"))
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    env = _child_env(rebuilt, run_dir)

    assert Path(env[VAR]).read_text(encoding="utf-8") == "a.txt\nb.txt\nnew.txt\n"
