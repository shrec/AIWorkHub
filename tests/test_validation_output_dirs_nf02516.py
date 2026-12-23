"""NF-2026-02516: the validation lane's CMake build-dir grant and its preflight.

Measured twice on a hosted C++ project: ``cmake --workflow`` died inside the
Windows AppContainer re-creating ``<tree>/out/gnu/.../pkgRedirects`` although
``allowed_writes`` had ``out/**`` -- the lane grants the worktree read-only and
nothing told the manager.  These cases pin the resolver, every typed refusal,
the grant list the lane hands ``launch_appcontainer`` (no Windows needed: the
launch is faked), that the granted dir never reaches the candidate manifest,
and the preflight blocker.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import aiworkhub.repository_state as repository_state
import aiworkhub.windows_appcontainer as windows_appcontainer
import aiworkhub.windows_build_env as windows_build_env
import aiworkhub.worker_workspace as worker_workspace
import aiworkhub.worker_workspace_appcontainer_cmake as cmake_lane
from aiworkhub.recipes import preflight_card_winnability

SRC = Path(__file__).resolve().parents[1] / "src"
WORKFLOW_ROW = "cmake --workflow --preset gnu"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _presets(root: Path, payload: dict[str, Any], name: str = "CMakePresets.json") -> None:
    _write(root / name, json.dumps(payload))


def _workflow_presets(root: Path, binary_dir: str = "${sourceDir}/out/${presetName}") -> None:
    """The hosted shape: a workflow whose configure preset inherits binaryDir."""
    _presets(
        root,
        {
            "version": 6,
            "configurePresets": [
                {"name": "base", "hidden": True, "binaryDir": binary_dir},
                {"name": "gnu", "inherits": "base", "generator": "Ninja"},
            ],
            "buildPresets": [{"name": "gnu", "configurePreset": "gnu"}],
            "workflowPresets": [
                {
                    "name": "gnu",
                    "steps": [
                        {"type": "configure", "name": "gnu"},
                        {"type": "build", "name": "gnu"},
                    ],
                }
            ],
        },
    )


def _git() -> str:
    git = shutil.which("git")
    if not git:
        pytest.skip("git is not available on this host")
    return git


def _git_tree(root: Path, ignore: str = "out/\n") -> Path:
    """A git work tree whose .gitignore says ``ignore``; skip if git cannot answer.

    ``git init`` exits 128 inside the AppContainer validation lane, so a
    minimal hand-made ``.git`` (HEAD, objects, refs) stands in when it fails:
    ``check-ignore`` needs a repository, not history.
    """
    git = _git()
    root.mkdir(parents=True, exist_ok=True)
    init = subprocess.run([git, "init", "-q"], cwd=root, check=False, capture_output=True)
    if init.returncode != 0:
        shutil.rmtree(root / ".git", ignore_errors=True)
        _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
        _write(root / ".git" / "config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
        (root / ".git" / "objects").mkdir()
        (root / ".git" / "refs" / "heads").mkdir(parents=True)
    _write(root / ".gitignore", ignore)
    if cmake_lane.gitignored(root, "probe-dir") is None:
        detail = init.stderr.decode("utf-8", "replace").strip()[:200]
        pytest.skip(
            "validation_unsupported_in_sandbox: host git cannot answer check-ignore "
            f"here (git init: {init.returncode} {detail})"
        )
    return root


def _resolve(argv: str, cwd: Path) -> Path | None:
    return cmake_lane.resolve_build_output_dir(argv.split(), cwd=cwd)


# ---------------------------------------------------------------------------
# the resolver
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "relative"),
    [
        ("cmake -S . -B build", "build"),
        ("cmake -Bbuild/dbg -G Ninja", "build/dbg"),
        ("cmake --build out/x --target all", "out/x"),
        ("cmake.exe --build out/x", "out/x"),
        ("ninja -C out/n all", "out/n"),
        ("ninja -C out -C n", "n"),  # ninja chdirs once, to the LAST -C
        ("ninja -Cout -C ../n", "../n"),
    ],
)
def test_explicit_build_dirs_resolve_against_cwd(tmp_path: Path, argv: str, relative: str) -> None:
    cwd = tmp_path / "wt"
    assert _resolve(argv, cwd) == Path(os.path.normpath(cwd / relative))


@pytest.mark.parametrize(
    "argv",
    ["cmake -E echo hi", "cmake -P script.cmake", "cmake --version", "ninja all",
     "cmake --list-presets", "pytest -q", "cmake"],
)
def test_rows_that_write_no_build_tree_are_not_build_rows(tmp_path: Path, argv: str) -> None:
    tokens = argv.split()
    assert cmake_lane.is_build_output_row(tokens) is False
    assert cmake_lane.validation_output_dir_decision(
        tokens, root=tmp_path, cwd=tmp_path, allowed_writes=["**"]
    ) is None


@pytest.mark.parametrize(
    "argv",
    ["cmake --workflow --preset gnu", "cmake --workflow gnu", "cmake --workflow --preset=gnu",
     "cmake --preset gnu", "cmake --build --preset gnu"],
)
def test_presets_follow_inherits_and_expand_source_dir_and_preset_name(
    tmp_path: Path, argv: str
) -> None:
    _workflow_presets(tmp_path)
    assert _resolve(argv, tmp_path) == Path(os.path.normpath(tmp_path / "out" / "gnu"))


def test_an_explicit_b_wins_over_the_preset(tmp_path: Path) -> None:
    _workflow_presets(tmp_path)
    assert _resolve("cmake --preset gnu -B mine", tmp_path) == tmp_path / "mine"


def test_a_relative_binary_dir_is_relative_to_the_source_dir(tmp_path: Path) -> None:
    _workflow_presets(tmp_path / "src", binary_dir="../out/${presetName}")
    assert _resolve("cmake -S src --preset gnu", tmp_path) == Path(
        os.path.normpath(tmp_path / "out" / "gnu")
    )


def test_user_presets_and_includes_are_read(tmp_path: Path) -> None:
    _presets(
        tmp_path,
        {"version": 6, "include": ["cmake/base.json"],
         "configurePresets": [{"name": "dev", "inherits": ["none", "base"]}]},
        name="CMakeUserPresets.json",
    )
    _presets(
        tmp_path / "cmake",
        {"version": 6, "configurePresets": [
            {"name": "none", "hidden": True},
            {"name": "base", "hidden": True, "binaryDir": "${sourceDir}/out/${presetName}"},
        ]},
        name="base.json",
    )
    assert _resolve("cmake --preset dev", tmp_path) == Path(
        os.path.normpath(tmp_path / "out" / "dev")
    )


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        json.dumps({"configurePresets": [{"name": "gnu", "binaryDir": "$env{OUT}/gnu"}]}),
        json.dumps({"configurePresets": [{"name": "gnu", "binaryDir": "${sourceParentDir}/b"}]}),
        json.dumps({"configurePresets": [{"name": "gnu"}]}),
        json.dumps({"configurePresets": [{"name": "gnu", "inherits": "gnu"}]}),
        json.dumps({"configurePresets": [{"name": "other", "binaryDir": "b"}]}),
        json.dumps({"configurePresets": [{"name": "gnu", "binaryDir": "b"},
                                         {"name": "gnu", "binaryDir": "c"}]}),
        json.dumps({"include": ["missing.json"],
                    "configurePresets": [{"name": "gnu", "binaryDir": "b"}]}),
        json.dumps({"configurePresets": "gnu"}),
    ],
)
def test_anything_unresolvable_is_none(tmp_path: Path, payload: str) -> None:
    _write(tmp_path / "CMakePresets.json", payload)
    assert _resolve("cmake --preset gnu", tmp_path) is None
    decision = cmake_lane.validation_output_dir_decision(
        ["cmake", "--preset", "gnu"], root=tmp_path, cwd=tmp_path, allowed_writes=["**"]
    )
    assert decision is not None and decision.reason == cmake_lane.REASON_UNRESOLVED
    assert decision.blocker() == "validation_output_denied:unresolved"


def test_no_preset_file_and_an_in_source_configure_are_unresolved(tmp_path: Path) -> None:
    assert _resolve("cmake --workflow --preset gnu", tmp_path) is None
    assert _resolve("cmake -DX=1 .", tmp_path) is None
    assert _resolve("cmake --build", tmp_path) is None


# ---------------------------------------------------------------------------
# grant eligibility: every typed refusal
# ---------------------------------------------------------------------------


def _reason(root: Path, argv: str, allowed: list[str]) -> str | None:
    decision = cmake_lane.validation_output_dir_decision(
        argv.split(), root=root, cwd=root, allowed_writes=allowed
    )
    assert decision is not None
    return decision.reason


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        ("cmake -B ../elsewhere", cmake_lane.REASON_OUTSIDE),
        ("cmake -B .", cmake_lane.REASON_ROOT),
        ("cmake -B .git/build", cmake_lane.REASON_GIT_METADATA),
        ("cmake -B out/../../x", cmake_lane.REASON_OUTSIDE),
    ],
)
def test_paths_not_strictly_inside_the_tree_are_refused(
    tmp_path: Path, argv: str, reason: str
) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    assert _reason(root, argv, ["**"]) == reason


def test_an_absolute_dir_outside_the_tree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    argv = ["cmake", "-B", str(tmp_path / "other")]
    decision = cmake_lane.validation_output_dir_decision(
        argv, root=root, cwd=root, allowed_writes=["**"]
    )
    assert decision is not None and decision.reason == cmake_lane.REASON_OUTSIDE


@pytest.mark.parametrize("allowed", [[], ["src/**"], ["out/gnu"], ["out/gnu/*"], ["out"]])
def test_a_dir_no_glob_covers_beneath_is_refused(tmp_path: Path, allowed: list[str]) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    assert _reason(root, "cmake -B out/gnu", allowed) == cmake_lane.REASON_NOT_ALLOWED


def test_a_dir_git_cannot_vouch_for_is_refused(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    monkeypatch.setattr(cmake_lane.shutil, "which", lambda _name: None)
    assert _reason(root, "cmake -B out/gnu", ["out/**"]) == cmake_lane.REASON_IGNORE_UNVERIFIABLE


def test_a_dir_that_is_not_gitignored_is_refused(tmp_path: Path) -> None:
    root = _git_tree(tmp_path / "wt", ignore="build/\n")
    assert _reason(root, "cmake -B out/gnu", ["out/**"]) == cmake_lane.REASON_NOT_IGNORED


def test_an_allowed_gitignored_dir_inside_the_tree_is_grantable(tmp_path: Path) -> None:
    root = _git_tree(tmp_path / "wt")
    assert _reason(root, "cmake -B out/gnu", ["out/**"]) is None


def _link_dir(target: Path, link: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        except OSError:
            pass
    pytest.skip("this host can create neither a symlink nor a junction")


def test_a_link_component_is_refused_whatever_else_holds(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    _link_dir(tmp_path / "elsewhere", root / "out")
    assert _reason(root, "cmake -B out/gnu", ["out/**"]) == cmake_lane.REASON_LINK


@pytest.mark.parametrize(
    "build_dir",
    [".git./b", ".git /b", ".GIT/b", "x/.Git/b", ".git::$INDEX_ALLOCATION/b", "GIT~1/b"],
)
def test_every_win32_alias_of_dot_git_is_refused(tmp_path: Path, build_dir: str) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    decision = cmake_lane.validation_output_dir_decision(
        ["cmake", "-B", build_dir], root=root, cwd=root, allowed_writes=["**"]
    )
    assert decision is not None and decision.reason == cmake_lane.REASON_GIT_METADATA
    assert decision.blocker() == "validation_output_denied:git_metadata"


def test_a_build_dir_holding_tracked_files_is_refused(tmp_path: Path) -> None:
    git = _git()
    root = _git_tree(tmp_path / "wt")
    _write(root / "out" / "gnu" / "keep.txt", "tracked\n")
    added = subprocess.run(
        [git, "add", "-f", "out/gnu/keep.txt"], cwd=root, check=False, capture_output=True
    )
    if added.returncode != 0:
        pytest.skip(
            f"validation_unsupported_in_sandbox: host git cannot add here ({added.returncode})"
        )

    assert _reason(root, "cmake -B out/gnu", ["out/**"]) == cmake_lane.REASON_TRACKED
    assert _reason(root, "cmake -B out", ["out/**"]) == cmake_lane.REASON_TRACKED
    assert _reason(root, "cmake -B out/other", ["out/**"]) is None  # untracked sibling
    assert cmake_lane.tracked_files(root, "out/gnu") is True
    assert cmake_lane.tracked_files(root, "out/gn") is False  # a prefix is not a parent


@pytest.mark.parametrize(
    ("ls_files", "reason"),
    [
        ((0, b"out/gnu/keep.txt\0"), cmake_lane.REASON_TRACKED),
        ((0, b""), None),
        ((128, b""), cmake_lane.REASON_IGNORE_UNVERIFIABLE),
    ],
)
def test_tracked_files_refuse_an_ignored_dir_without_host_git(
    tmp_path: Path, monkeypatch, ls_files: tuple[int, bytes], reason: str | None
) -> None:
    """Item 4 in every lane: git is faked, so this runs where git cannot start.

    Also pins what the host git sees: a literal, case-folded pathspec, and no
    inherited ``GIT_*`` (``GIT_LITERAL_PATHSPECS`` would make the magic a
    literal name that matches nothing, i.e. "nothing tracked")."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def _run(argv, **kwargs):
        calls.append((list(argv), dict(kwargs["env"])))
        if "check-ignore" in argv:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        code, out = ls_files
        return subprocess.CompletedProcess(argv, code, out, b"")

    monkeypatch.setattr(cmake_lane.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(cmake_lane.subprocess, "run", _run)
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "other-index"))

    assert cmake_lane.git_ignore_reason(tmp_path, "out/gnu") == reason

    [(ignore_argv, _), (ls_argv, ls_env)] = calls
    assert ignore_argv[-1] == f"out/gnu/{cmake_lane._PROBE}"
    assert ls_argv[ls_argv.index("ls-files"):] == ["ls-files", "-z", "--", ":(literal,icase)out/gnu"]
    for env in (env for _argv, env in calls):
        inherited = {key.upper() for key in env} - {
            "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT"
        }
        assert not [key for key in inherited if key.startswith("GIT_")]
    assert ls_env["GIT_CONFIG_NOSYSTEM"] == "1"


# ---------------------------------------------------------------------------
# preset includes: confined to the source tree, acyclic, bounded
# ---------------------------------------------------------------------------


def _including(root: Path, include: str) -> None:
    _presets(
        root,
        {"version": 6, "include": [include],
         "configurePresets": [{"name": "gnu", "inherits": "base"}]},
    )


def _include_reason(root: Path) -> str | None:
    """The decision's reason; a refused include also leaves the resolver ``None``."""
    decision = cmake_lane.validation_output_dir_decision(
        ["cmake", "--preset", "gnu"], root=root, cwd=root, allowed_writes=["**"]
    )
    assert decision is not None
    if decision.reason == cmake_lane.REASON_INCLUDE_REFUSED:
        assert decision.relative is None
        assert _resolve("cmake --preset gnu", root) is None
    return decision.reason


_BASE = {"version": 6, "configurePresets": [
    {"name": "base", "hidden": True, "binaryDir": "${sourceDir}/out/${presetName}"}
]}


def test_an_include_outside_the_source_tree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    _presets(tmp_path, _BASE, name="outside.json")
    _including(root, "../outside.json")
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED
    decision = cmake_lane.validation_output_dir_decision(
        ["cmake", "--preset", "gnu"], root=root, cwd=root, allowed_writes=["**"]
    )
    assert decision is not None
    assert decision.blocker() == "validation_output_denied:preset_include_refused"


def _anchor_reason(root: Path, *args: str) -> str | None:
    decision = cmake_lane.validation_output_dir_decision(
        ["cmake", *args], root=root, cwd=root, allowed_writes=["**"]
    )
    assert decision is not None
    return decision.reason


def test_a_source_dir_outside_the_worktree_is_never_read(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    # Read, the malformed file would answer ``unresolved``; it is never opened.
    _write(tmp_path / "outside" / "CMakePresets.json", "{not json")
    assert _anchor_reason(root, "-S", "../outside", "--preset", "gnu") == cmake_lane.REASON_OUTSIDE


def test_a_source_dir_that_is_a_link_out_of_the_worktree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    root.mkdir()
    outside = tmp_path / "outside"
    _write(outside / "CMakePresets.json", "{not json")
    link = root / "src"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if os.name != "nt":
            pytest.skip("this host cannot create a directory symlink")
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    assert _anchor_reason(root, "-S", "src", "--preset", "gnu") == cmake_lane.REASON_LINK


@pytest.mark.parametrize("anchored", ["absolute", "/etc/presets.json", "C:x.json",
                                      "C:/x.json", "\\\\server\\share\\x.json"])
def test_an_absolute_or_drive_qualified_include_is_refused(tmp_path: Path, anchored: str) -> None:
    root = tmp_path / "wt"
    inside = root / "cmake" / "base.json"
    _presets(inside.parent, _BASE, name="base.json")
    _including(root, str(inside) if anchored == "absolute" else anchored)
    # Refused even when the absolute path names a file inside the tree.
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED


def test_an_include_cycle_is_refused_not_skipped(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    _including(root, "cmake/a.json")
    _presets(root / "cmake", {"version": 6, "include": ["b.json"]}, name="a.json")
    _presets(
        root / "cmake",
        {"version": 6, "include": ["a.json"], "configurePresets": _BASE["configurePresets"]},
        name="b.json",
    )
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED


def test_a_preset_file_including_itself_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    _presets(root, {"version": 6, "include": ["CMakePresets.json"],
                    "configurePresets": _BASE["configurePresets"]})
    _presets(root, {"version": 6, "configurePresets": [{"name": "gnu", "inherits": "base"}]},
             name="CMakeUserPresets.json")
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED


def test_includes_nested_past_the_depth_cap_are_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    _including(root, "inc/0.json")
    depth = 12
    for level in range(depth):
        payload: dict[str, Any] = {"version": 6}
        if level + 1 < depth:
            payload["include"] = [f"{level + 1}.json"]
        else:
            payload["configurePresets"] = _BASE["configurePresets"]
        _presets(root / "inc", payload, name=f"{level}.json")
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED


def test_a_diamond_include_is_merged_once(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    _presets(root, {"version": 6, "include": ["cmake/a.json", "cmake/b.json"],
                    "configurePresets": [{"name": "gnu", "inherits": "base"}]})
    for name in ("a.json", "b.json"):
        _presets(root / "cmake", {"version": 6, "include": ["common.json"]}, name=name)
    _presets(root / "cmake", _BASE, name="common.json")
    assert _resolve("cmake --preset gnu", root) == Path(os.path.normpath(root / "out" / "gnu"))


def test_an_include_symlinked_outside_the_source_tree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "wt"
    outside = tmp_path / "outside.json"
    _presets(tmp_path, _BASE, name="outside.json")
    (root / "cmake").mkdir(parents=True)
    try:
        os.symlink(outside, root / "cmake" / "base.json")
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a file symlink")
    _including(root, "cmake/base.json")
    assert _include_reason(root) == cmake_lane.REASON_INCLUDE_REFUSED


# ---------------------------------------------------------------------------
# the lane: the grant list handed to launch_appcontainer
# ---------------------------------------------------------------------------


class _FakeLaunch:
    def __init__(self, request) -> None:
        self.request = request
        self.closed = False

    def wait(self, timeout_ms: int, **_kwargs):
        return windows_appcontainer.AppContainerLifecycleResult(
            windows_appcontainer.AppContainerLifecycleState.EXITED, exit_code=0
        )

    def terminate(self, exit_code: int = 1):
        self.closed = True

    def close(self) -> None:
        self.closed = True


def _run_lane(monkeypatch, tmp_path: Path, worktree: Path, argv: list[str], allowed):
    launches: list[_FakeLaunch] = []

    def _launch(request):
        launch = _FakeLaunch(request)
        launches.append(launch)
        return launch

    monkeypatch.setattr(windows_appcontainer, "launch_appcontainer", _launch)
    monkeypatch.setattr(windows_appcontainer, "native_handle", lambda fd: fd)
    monkeypatch.setattr(windows_build_env, "build_tool_env", lambda _env, **_k: {})
    monkeypatch.setattr(worker_workspace, "toolchain_for_launch", lambda _exe: None)
    monkeypatch.setattr(
        repository_state,
        "inspect_repository",
        lambda repo, **_k: SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_nf02516")),
    )
    workspace = SimpleNamespace(
        repo=tmp_path / "canonical", path=worktree, home=tmp_path / "home",
        allowed_writes=tuple(allowed),
    )
    result = worker_workspace._run_appcontainer_validation(
        argv, workspace=workspace, adapter_id="claude_cli", cwd=worktree,
        env={"PATH": "x"}, timeout_seconds=30,
    )
    return result, list(launches[0].request.filesystem_grants)


def _stub_ignored(monkeypatch, verdict: bool | None) -> list[tuple[Path, str]]:
    """Stand in for host git (its own cases are above); record what was asked.

    ``True`` is ignored-and-untracked, ``False`` not ignored, ``None`` git
    cannot answer.
    """
    asked: list[tuple[Path, str]] = []
    reasons = {
        True: None,
        False: cmake_lane.REASON_NOT_IGNORED,
        None: cmake_lane.REASON_IGNORE_UNVERIFIABLE,
    }

    def _git_ignore_reason(root: Path, relative: str) -> str | None:
        asked.append((Path(root), relative))
        return reasons[verdict]

    monkeypatch.setattr(cmake_lane, "git_ignore_reason", _git_ignore_reason)
    return asked


def _receipt(result) -> dict[str, Any]:
    return result.appcontainer_record_fields["validation_output_dir"]


def test_the_workflow_fixture_grants_exactly_its_gitignored_build_dir(
    tmp_path: Path, monkeypatch
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _workflow_presets(worktree)
    asked = _stub_ignored(monkeypatch, True)
    grant = windows_appcontainer.ContainerGrant
    build_dir = worktree / "out" / "gnu"

    result, grants = _run_lane(
        monkeypatch, tmp_path, worktree, WORKFLOW_ROW.split(), ["out/**", "src/**"]
    )

    assert asked == [(worktree, "out/gnu")]
    writable = [item for item in grants if item.access == "modify"]
    assert writable == [grant(str(build_dir), "modify")]
    assert not writable[0].persistent  # revoked with the launch
    root = grant(str(worktree), "read_execute")
    assert root in grants  # the root stays read-only
    assert grants.index(writable[0]) < grants.index(root)
    assert build_dir.is_dir()  # the host pre-created it
    assert _receipt(result) == {"path": "out/gnu", "granted": True, "reason": None}


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [(False, "not_gitignored"), (None, "gitignore_unverifiable")],
)
def test_the_workflow_fixture_grants_nothing_unless_git_says_ignored(
    tmp_path: Path, monkeypatch, verdict: bool | None, reason: str
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _workflow_presets(worktree)
    _stub_ignored(monkeypatch, verdict)

    result, grants = _run_lane(
        monkeypatch, tmp_path, worktree, WORKFLOW_ROW.split(), ["out/**", "src/**"]
    )

    assert [item for item in grants if item.access == "modify"] == []
    assert not (worktree / "out").exists()
    assert _receipt(result)["reason"] == f"validation_output_dir_not_granted:{reason}"


def test_the_workflow_fixture_without_out_in_allowed_writes_grants_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _workflow_presets(worktree)
    asked = _stub_ignored(monkeypatch, True)

    result, grants = _run_lane(monkeypatch, tmp_path, worktree, WORKFLOW_ROW.split(), ["src/**"])

    assert asked == []  # refused on scope before git is asked

    assert [item for item in grants if item.access == "modify"] == []
    assert windows_appcontainer.ContainerGrant(str(worktree), "read_execute") in grants
    assert not (worktree / "out").exists()
    assert _receipt(result) == {
        "path": "out/gnu",
        "granted": False,
        "reason": "validation_output_dir_not_granted:not_in_allowed_writes",
    }


def test_an_unresolvable_preset_grants_nothing_and_says_why(tmp_path: Path, monkeypatch) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()

    result, grants = _run_lane(monkeypatch, tmp_path, worktree, WORKFLOW_ROW.split(), ["**"])

    assert [item for item in grants if item.access == "modify"] == []
    assert _receipt(result)["reason"] == "validation_output_dir_not_granted:unresolved"


def test_a_non_cmake_row_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()

    result, grants = _run_lane(monkeypatch, tmp_path, worktree, ["pytest", "-q"], ["**"])

    assert [item for item in grants if item.access == "modify"] == []
    assert [item for item in grants if item.access == "read_execute"][0] == (
        windows_appcontainer.ContainerGrant(str(worktree), "read_execute")
    )
    # NF-2026-02930/03066: every AppContainer row records its sandbox rung, so the
    # fields exist on a non-build row too -- exactly the rung, no validation_output_dir.
    assert result.appcontainer_record_fields == {
        "sandbox_rung": windows_appcontainer.SANDBOX_RUNG_APPCONTAINER
    }
    assert windows_appcontainer.SANDBOX_RUNG_APPCONTAINER == "appcontainer"


def test_the_lane_receipt_merges_into_the_validation_record_shape() -> None:
    """``run_validations`` spreads ``appcontainer_record_fields`` into the row
    record; a process without it (every non-build row) contributes nothing."""
    lane = cmake_lane.AppContainerOutputDirLane(
        (), {"path": "out/gnu", "granted": False, "reason": "x"}
    )
    plain = subprocess.CompletedProcess(["cmake"], 0, "", "")
    attached = lane.attach(subprocess.CompletedProcess(["cmake"], 0, "", ""))
    assert {**getattr(plain, "appcontainer_record_fields", {})} == {}
    assert {**getattr(attached, "appcontainer_record_fields", {})} == {
        "validation_output_dir": {"path": "out/gnu", "granted": False, "reason": "x"}
    }
    assert cmake_lane.AppContainerOutputDirLane().attach(plain) is plain


# ---------------------------------------------------------------------------
# the granted dir never reaches the candidate manifest
# ---------------------------------------------------------------------------


def test_a_file_written_in_the_granted_dir_is_not_a_changed_path(tmp_path: Path) -> None:
    git = _git()
    repo = _git_tree(tmp_path / "repo")
    _workflow_presets(repo)
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for argv in (["add", ".gitignore", "CMakePresets.json"], ["commit", "-q", "-m", "base"]):
        done = subprocess.run([git, *ident, *argv], cwd=repo, check=False, capture_output=True)
        if done.returncode != 0:
            pytest.skip(
                "validation_unsupported_in_sandbox: host git cannot commit here "
                f"({argv[0]}: {done.returncode})"
            )
    build_dir = repo / "out" / "gnu"
    assert cmake_lane.validation_output_dir_decision(
        WORKFLOW_ROW.split(), root=repo, cwd=repo, allowed_writes=["out/**", "src/**"]
    ).granted
    _write(build_dir / "CMakeFiles" / "pkgRedirects" / "x.cmake", "generated\n")
    _write(build_dir / "CMakeCache.txt", "generated\n")
    _write(repo / "src" / "new.cpp", "int main() {}\n")
    workspace = worker_workspace.WorkerWorkspace(
        request_id="r-nf02516", repo=repo, path=repo, home=tmp_path / "home",
        allowed_writes=("out/**", "src/**"), parent_baseline={}, workspace_baseline={},
    )

    changed = worker_workspace.changed_paths(workspace)

    assert "src/new.cpp" in changed
    assert not [path for path in changed if path.startswith("out/")]


# ---------------------------------------------------------------------------
# preflight_card_winnability
# ---------------------------------------------------------------------------

_TASKS_DDL = """
CREATE TABLE tasks (
    task_id TEXT PRIMARY KEY, runner TEXT, topic TEXT, mode TEXT, status TEXT,
    worker_status TEXT, priority INTEGER, objective TEXT, card_json TEXT,
    created_at TEXT, updated_at TEXT, claimed_by TEXT, claimed_at TEXT,
    started_at TEXT, completed_at TEXT, origin_thread_id TEXT, archived_at TEXT
);
CREATE TABLE task_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, event TEXT,
    runner TEXT, payload_json TEXT, created_at TEXT
);
"""


def _queue(root: Path, cards: dict[str, dict[str, Any]]) -> None:
    db = root / ".aiworkhub" / "tasking" / "task_queue.sqlite"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    try:
        conn.executescript(_TASKS_DDL)
        for index, (task_id, card) in enumerate(cards.items()):
            conn.execute(
                "INSERT INTO tasks (task_id, runner, topic, mode, status, worker_status, "
                "priority, objective, card_json, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, "claude", "alpha", "work", "pending", "", 1, "fixture",
                 json.dumps(card), "2026-01-01T00:00:00", f"2026-01-01T00:00:{index:02d}"),
            )
        conn.commit()
    finally:
        conn.close()


def _snapshot(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def _preflight(root: Path, task_id: str) -> dict[str, Any]:
    """Spawned as the catalogue does, but with PATH so the recipe can reach git."""
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    before = _snapshot(root)
    done = subprocess.run(
        [sys.executable, "-m", "aiworkhub.recipes.preflight_card_winnability",
         "--task-id", task_id],
        cwd=str(root), env=env, capture_output=True, text=True, check=False, timeout=120,
    )
    assert _snapshot(root) == before, "preflight modified the fixture tree"
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["winnable"] is (not out["blockers"])
    return out


def _card(allowed: list[str], validation: list[str]) -> dict[str, Any]:
    return {"allowed_writes": allowed, "required_outputs": ["src/a.cpp"], "validation": validation}


def test_preflight_flags_a_workflow_build_dir_outside_allowed_writes(tmp_path: Path) -> None:
    root = _git_tree(tmp_path / "repo")
    _workflow_presets(root)
    _queue(
        root,
        {
            "denied": _card(["src/**"], [WORKFLOW_ROW]),
            "winnable": _card(["src/**", "out/**"], [WORKFLOW_ROW]),
            "ninja": _card(["src/**"], ["ninja -C build"]),
            "unresolved": _card(["src/**", "out/**"], ["cmake --preset missing"]),
        },
    )

    denied = _preflight(root, "denied")
    winnable = _preflight(root, "winnable")
    ninja = _preflight(root, "ninja")
    unresolved = _preflight(root, "unresolved")

    assert "validation_output_denied:out/gnu" in denied["blockers"]
    assert denied["winnable"] is False
    [item] = denied["validation_outputs_denied"]
    assert (item["path"], item["reason"]) == ("out/gnu", "not_in_allowed_writes")
    assert "docs/VALIDATION_LANE.md" in item["hint"] and "host_commands" in item["hint"]

    assert winnable["blockers"] == []
    assert winnable["validation_outputs_denied"] == []
    assert not (root / "out").exists()  # preflight never pre-creates

    assert "validation_output_denied:build" in ninja["blockers"]
    assert "validation_output_denied:unresolved" in unresolved["blockers"]


def test_preflight_flags_a_build_dir_that_is_not_gitignored(tmp_path: Path) -> None:
    root = _git_tree(tmp_path / "repo", ignore="build/\n")
    _workflow_presets(root)
    _queue(root, {"p": _card(["src/**", "out/**"], [WORKFLOW_ROW])})

    out = _preflight(root, "p")

    assert out["blockers"] == ["validation_output_denied:out/gnu"]
    assert out["validation_outputs_denied"][0]["reason"] == "not_gitignored"


def test_preflight_in_process_yields_the_fixture_verdicts_without_host_git(
    tmp_path: Path, monkeypatch
) -> None:
    """The acceptance fixture, in-process: host git stubbed (its own cases are
    above), so this runs in every lane, including one where git cannot start."""
    from aiworkhub.recipes import _common

    root = tmp_path / "repo"
    root.mkdir()
    _workflow_presets(root)
    _queue(
        root,
        {
            "denied": _card(["src/**"], [WORKFLOW_ROW]),
            "winnable": _card(["src/**", "out/**"], [WORKFLOW_ROW]),
        },
    )
    asked = _stub_ignored(monkeypatch, True)
    monkeypatch.setattr(_common, "REPO_ROOT", root)
    conn = sqlite3.connect(root / ".aiworkhub" / "tasking" / "task_queue.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        def run(task_id: str) -> dict[str, Any]:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return preflight_card_winnability.preflight(conn, row)

        denied, winnable = run("denied"), run("winnable")
    finally:
        conn.close()

    assert denied["blockers"] == ["validation_output_denied:out/gnu"]
    assert denied["winnable"] is False
    [item] = denied["validation_outputs_denied"]
    assert (item["path"], item["reason"]) == ("out/gnu", "not_in_allowed_writes")
    assert item["hint"] == cmake_lane.HINT
    assert winnable["blockers"] == [] and winnable["winnable"] is True
    assert winnable["validation_outputs_denied"] == []
    assert asked == [(root, "out/gnu")]  # only the in-scope row reaches git
    assert not (root / "out").exists()  # preflight never pre-creates


def test_the_blocker_is_documented_where_managers_read_it() -> None:
    doc = preflight_card_winnability.__doc__ or ""
    assert "validation_output_denied" in doc
    assert "validation_outputs_denied" in doc
    assert "docs/VALIDATION_LANE.md" in doc and "host_commands" in doc
    assert cmake_lane.BLOCKER_KIND == "validation_output_denied"
    assert "docs/VALIDATION_LANE.md" in cmake_lane.HINT and "host_commands" in cmake_lane.HINT
    page = Path(__file__).resolve().parents[1] / "docs" / "VALIDATION_LANE.md"
    if not page.is_file():
        pytest.skip("docs/ is not materialized in this sparse tree")
    text = page.read_text(encoding="utf-8")
    assert "allowed_writes` alone does\nnot grant validation-time writes" in text
    for reason in cmake_lane.DENIAL_REASONS:
        assert f"`{reason}`" in text
