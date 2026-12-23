"""NF-2026-02770 / NF-2026-03065: ctest rows get the build-dir grant a cmake row gets.

``row_build_dir`` resolved a ctest row's tree only from ``--test-dir`` or cwd,
so ``ctest --preset gnu`` had no grant in the AppContainer lane (rc 8) while
``cmake --build --preset gnu`` did.  The test preset's ``configurePreset``
(through ``inherits``) now leads to the same ``binaryDir``; anything that does
not resolve grants nothing.  ``--test-dir <dir>`` (which wins over ``--preset``)
is granted ``<dir>`` under the conditions ``cmake --build <dir>`` meets, and a
plain ``ctest`` in a build tree below the worktree root is granted its cwd.
The preset names differ on purpose (``gnu-test`` -> ``gnu``) so a path that
confuses a test preset with a configure preset cannot pass.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import aiworkhub.worker_workspace_appcontainer_cmake as cmake_lane

ALLOWED = ["out/**"]
CMAKE_ROW = "cmake --build --preset gnu"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _presets(root: Path, test_presets: list[dict[str, Any]], **extra: Any) -> None:
    payload: dict[str, Any] = {
        "version": 6,
        "configurePresets": [
            {"name": "base", "hidden": True, "binaryDir": "${sourceDir}/out/${presetName}"},
            {"name": "gnu", "inherits": "base", "generator": "Ninja"},
        ],
        "buildPresets": [{"name": "gnu", "configurePreset": "gnu"}],
        "testPresets": test_presets,
    }
    payload.update(extra)
    _write(root / "CMakePresets.json", json.dumps(payload))


def _standard(root: Path) -> Path:
    _presets(
        root,
        [
            {"name": "gnu-test", "configurePreset": "gnu"},
            {"name": "base-test", "hidden": True, "configurePreset": "gnu"},
            {"name": "inh-test", "inherits": "base-test"},
        ],
    )
    return root


def _tokens(row: str) -> list[str]:
    return row.split()


def _git_tree(root: Path) -> Path:
    git = shutil.which("git")
    if not git:
        pytest.skip("git is not available on this host")
    init = subprocess.run([git, "init", "-q"], cwd=root, check=False, capture_output=True)
    if init.returncode != 0:
        shutil.rmtree(root / ".git", ignore_errors=True)
        _write(root / ".git" / "HEAD", "ref: refs/heads/main\n")
        _write(root / ".git" / "config", "[core]\n\trepositoryformatversion = 0\n\tbare = false\n")
        (root / ".git" / "objects").mkdir()
        (root / ".git" / "refs" / "heads").mkdir(parents=True)
    _write(root / ".gitignore", "out/\n")
    if cmake_lane.gitignored(root, "probe-dir") is None:
        pytest.skip("validation_unsupported_in_sandbox: host git cannot answer check-ignore here")
    return root


@pytest.mark.parametrize(
    "row",
    [
        "ctest --preset gnu-test",
        "ctest --preset=gnu-test",
        "ctest --preset inh-test",
        "ctest -j4 --preset gnu-test --output-on-failure",
    ],
)
def test_ctest_preset_resolves_to_the_cmake_row_build_dir(tmp_path: Path, row: str) -> None:
    root = _standard(tmp_path)
    expected = root / "out" / "gnu"
    assert cmake_lane.row_build_dir(_tokens(CMAKE_ROW), cwd=root) == expected
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == expected
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=root) == expected
    assert cmake_lane.is_build_output_row(_tokens(row))
    decision = cmake_lane.validation_output_dir_decision(
        _tokens(row), root=root, cwd=root, allowed_writes=ALLOWED
    )
    assert decision is not None
    assert decision.relative in (None, "out/gnu")


def test_ctest_preset_is_granted_like_the_cmake_row(tmp_path: Path) -> None:
    root = _git_tree(_standard(tmp_path))
    cmake_grant = cmake_lane.appcontainer_output_dir_grant(
        _tokens(CMAKE_ROW), worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    for row in ("ctest --preset gnu-test", "ctest --preset=inh-test"):
        grant = cmake_lane.appcontainer_output_dir_grant(
            _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
        )
        assert grant == cmake_grant
        target, receipt = grant
        assert target is not None and Path(target) == root / "out" / "gnu"
        assert receipt is not None and receipt["granted"] is True and receipt["path"] == "out/gnu"


def test_ctest_preset_outside_allowed_writes_is_refused(tmp_path: Path) -> None:
    root = _git_tree(_standard(tmp_path))
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        ["ctest", "--preset", "gnu-test"], worktree=root, cwd=root, allowed_writes=["src/**"]
    )
    assert target is None
    assert receipt is not None and receipt["granted"] is False
    assert receipt["reason"] == f"{cmake_lane.RECEIPT_REASON_PREFIX}:{cmake_lane.REASON_NOT_ALLOWED}"


def _case_configure_only(root: Path) -> None:
    _presets(root, [{"name": "gnu-test", "configurePreset": "gnu"}])


def _case_missing_configure_preset(root: Path) -> None:
    _presets(root, [{"name": "gnu-test"}])


def _case_dangling_configure_preset(root: Path) -> None:
    _presets(root, [{"name": "gnu-test", "configurePreset": "nope"}])


def _case_no_binary_dir(root: Path) -> None:
    _presets(
        root,
        [{"name": "gnu-test", "configurePreset": "gnu"}],
        configurePresets=[{"name": "gnu", "generator": "Ninja"}],
    )


def _case_env_macro(root: Path) -> None:
    _presets(
        root,
        [{"name": "gnu-test", "configurePreset": "gnu"}],
        configurePresets=[{"name": "gnu", "binaryDir": "$env{BUILD}/gnu"}],
    )


def _case_malformed(root: Path) -> None:
    _write(root / "CMakePresets.json", "{ not json")


def _case_no_files(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)


@pytest.mark.parametrize(
    ("build", "row"),
    [
        (_standard, "ctest --preset nope"),
        (_standard, "ctest --preset gnu"),  # a configure preset name is not a test preset
        (_case_configure_only, "ctest --preset gnu"),
        (_case_missing_configure_preset, "ctest --preset gnu-test"),
        (_case_dangling_configure_preset, "ctest --preset gnu-test"),
        (_case_no_binary_dir, "ctest --preset gnu-test"),
        (_case_env_macro, "ctest --preset gnu-test"),
        (_case_malformed, "ctest --preset gnu-test"),
        (_case_no_files, "ctest --preset gnu-test"),
    ],
)
def test_unresolvable_ctest_preset_grants_nothing(
    tmp_path: Path, build: Any, row: str
) -> None:
    root = tmp_path / "tree"
    build(root)
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) is None  # never the cwd guess
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=root) is None
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    assert target is None
    assert receipt is not None and receipt["granted"] is False
    assert receipt["reason"] == f"{cmake_lane.RECEIPT_REASON_PREFIX}:{cmake_lane.REASON_UNRESOLVED}"


def test_ctest_preset_include_outside_the_tree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    _write(tmp_path / "outside.json", json.dumps({"version": 6}))
    _write(root / "CMakePresets.json", json.dumps({"version": 6, "include": ["../outside.json"]}))
    decision = cmake_lane.validation_output_dir_decision(
        _tokens("ctest --preset gnu-test"), root=root, cwd=root, allowed_writes=ALLOWED
    )
    assert decision is not None and not decision.granted
    assert decision.reason == cmake_lane.REASON_INCLUDE_REFUSED
    assert cmake_lane.row_build_dir(_tokens("ctest --preset gnu-test"), cwd=root) is None


def test_ctest_script_option_is_not_a_preset_source_dir(tmp_path: Path) -> None:
    root = _standard(tmp_path)
    row = ["ctest", "-S", "elsewhere", "--preset", "gnu-test"]
    assert cmake_lane.row_build_dir(row, cwd=root) == root / "out" / "gnu"


class _Workspace:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.allowed_writes = ALLOWED
        self.home = None


@pytest.mark.parametrize(
    "row",
    [
        "ctest --preset",  # no value: nothing to resolve
        "ctest --test-dir",  # no value: nothing to resolve
        "ctest",  # plain, and cwd is the worktree root with no build tree
        "ctest -j4",
    ],
)
def test_ctest_rows_without_a_build_tree_are_unchanged(tmp_path: Path, row: str) -> None:
    root = _standard(tmp_path)
    assert not cmake_lane.is_build_output_row(_tokens(row))
    assert not cmake_lane.is_build_output_row(_tokens(row), cwd=root)
    assert (
        cmake_lane.validation_output_dir_decision(
            _tokens(row), root=root, cwd=root, allowed_writes=ALLOWED
        )
        is None
    )
    assert cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    ) == (None, None)
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == root


@pytest.mark.parametrize("row", ["ctest --test-dir out/gnu", "ctest --test-dir=out/gnu"])
def test_ctest_test_dir_resolves_and_is_granted_like_cmake_build(
    tmp_path: Path, row: str
) -> None:
    root = _git_tree(_standard(tmp_path))
    cmake_row = _tokens("cmake --build out/gnu")
    expected = root / "out" / "gnu"
    assert cmake_lane.is_build_output_row(_tokens(row))
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=root) == expected
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == expected
    grant = cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    assert grant == cmake_lane.appcontainer_output_dir_grant(
        cmake_row, worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    target, receipt = grant
    assert target is not None and Path(target) == expected
    assert receipt is not None and receipt["granted"] is True and receipt["path"] == "out/gnu"


@pytest.mark.parametrize(
    ("directory", "allowed"),
    [
        ("build", ALLOWED),  # not covered by allowed_writes (and not ignored)
        ("out", ["out/gnu"]),  # a bare directory entry covers nothing beneath it
        ("tracked", ["tracked/**"]),  # covered, but not gitignored
        ("../elsewhere", ALLOWED),  # outside the worktree
        (".git/x", ["**"]),  # git metadata
        (".", ["**"]),  # the worktree root
    ],
)
def test_ctest_test_dir_is_refused_under_the_same_conditions_as_cmake_build(
    tmp_path: Path, directory: str, allowed: list[str]
) -> None:
    root = _git_tree(_standard(tmp_path / "tree"))
    for row in (f"ctest --test-dir {directory}", f"ctest --test-dir={directory}"):
        ctest = cmake_lane.appcontainer_output_dir_grant(
            _tokens(row), worktree=root, cwd=root, allowed_writes=allowed
        )
        cmake = cmake_lane.appcontainer_output_dir_grant(
            ["cmake", "--build", directory], worktree=root, cwd=root, allowed_writes=allowed
        )
        assert ctest == cmake
        assert ctest[0] is None
        assert ctest[1] is not None and ctest[1]["granted"] is False


def test_ctest_test_dir_through_a_link_is_refused_like_cmake_build(tmp_path: Path) -> None:
    root = _git_tree(_standard(tmp_path / "tree"))
    real = tmp_path / "real"
    real.mkdir()
    link = root / "out" / "linked"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("validation_unsupported_in_sandbox: cannot create a symlink here")
    ctest = cmake_lane.appcontainer_output_dir_grant(
        ["ctest", "--test-dir", "out/linked"], worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    cmake = cmake_lane.appcontainer_output_dir_grant(
        ["cmake", "--build", "out/linked"], worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    assert ctest == cmake
    assert ctest[0] is None and ctest[1] is not None and ctest[1]["granted"] is False


@pytest.mark.parametrize("marker", ["CMakeCache.txt", "CTestTestfile.cmake"])
@pytest.mark.parametrize("row", ["ctest", "ctest -j4 --output-on-failure", "ctest -N"])
def test_plain_ctest_in_a_build_tree_below_the_root_is_granted_that_dir(
    tmp_path: Path, marker: str, row: str
) -> None:
    root = _git_tree(_standard(tmp_path))
    build = root / "out" / "gnu"
    _write(build / marker, "")
    assert cmake_lane.is_build_output_row(_tokens(row), cwd=build)
    assert not cmake_lane.is_build_output_row(_tokens(row))  # no cwd: nothing to look at
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=build) == build
    assert cmake_lane.row_build_dir(_tokens(row), cwd=build) == build
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=build, allowed_writes=ALLOWED
    )
    assert target is not None and Path(target) == build
    assert receipt is not None and receipt["granted"] is True and receipt["path"] == "out/gnu"


def test_plain_ctest_lane_carries_the_grant_and_receipt(tmp_path: Path) -> None:
    pytest.importorskip("aiworkhub.windows_appcontainer")
    root = _git_tree(_standard(tmp_path))
    build = root / "out" / "gnu"
    _write(build / "CMakeCache.txt", "")
    lane = cmake_lane.appcontainer_output_dir_lane(
        ["ctest"], workspace=_Workspace(root), cwd=build
    )
    assert len(lane.grants) == 1
    assert lane.receipt is not None and lane.receipt["granted"] is True


def test_plain_ctest_below_the_root_without_a_build_tree_is_unchanged(tmp_path: Path) -> None:
    root = _git_tree(_standard(tmp_path))
    plain = root / "out" / "plain"
    plain.mkdir(parents=True)
    assert not cmake_lane.is_build_output_row(["ctest"], cwd=plain)
    assert cmake_lane.appcontainer_output_dir_grant(
        ["ctest"], worktree=root, cwd=plain, allowed_writes=ALLOWED
    ) == (None, None)
    lane = cmake_lane.appcontainer_output_dir_lane(["ctest"], workspace=_Workspace(root), cwd=plain)
    assert lane.grants == () and lane.receipt is None


def test_plain_ctest_in_the_worktree_root_is_unchanged_even_with_a_build_tree(
    tmp_path: Path,
) -> None:
    root = _git_tree(_standard(tmp_path))
    _write(root / "CMakeCache.txt", "")
    _write(root / "CTestTestfile.cmake", "")
    assert (
        cmake_lane.validation_output_dir_decision(
            ["ctest"], root=root, cwd=root, allowed_writes=["**"]
        )
        is None
    )
    assert cmake_lane.appcontainer_output_dir_grant(
        ["ctest"], worktree=root, cwd=root, allowed_writes=["**"]
    ) == (None, None)
    lane = cmake_lane.appcontainer_output_dir_lane(["ctest"], workspace=_Workspace(root), cwd=root)
    assert lane.grants == () and lane.receipt is None


def test_plain_ctest_build_tree_outside_allowed_writes_is_refused(tmp_path: Path) -> None:
    root = _git_tree(_standard(tmp_path))
    build = root / "build"
    _write(build / "CMakeCache.txt", "")
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        ["ctest"], worktree=root, cwd=build, allowed_writes=ALLOWED
    )
    assert target is None
    assert receipt is not None and receipt["granted"] is False
    assert receipt["reason"] == f"{cmake_lane.RECEIPT_REASON_PREFIX}:{cmake_lane.REASON_NOT_ALLOWED}"


@pytest.mark.parametrize(
    "row",
    [
        "ctest --test-dir out/other --preset gnu-test",
        "ctest --preset gnu-test --test-dir out/other",
        "ctest --preset=gnu-test --test-dir=out/other",
    ],
)
def test_test_dir_keeps_precedence_over_preset(tmp_path: Path, row: str) -> None:
    root = _git_tree(_standard(tmp_path))
    expected = root / "out" / "other"
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == expected
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=root) == expected
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    assert target is not None and Path(target) == expected
    assert receipt is not None and receipt["granted"] is True and receipt["path"] == "out/other"


def test_test_dir_wins_even_when_the_preset_cannot_be_resolved(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    _write(root / "CMakePresets.json", "{ not json")
    _git_tree(root)
    row = _tokens("ctest --preset gnu-test --test-dir out/other")
    target, receipt = cmake_lane.appcontainer_output_dir_grant(
        row, worktree=root, cwd=root, allowed_writes=ALLOWED
    )
    assert target is not None and Path(target) == root / "out" / "other"
    assert receipt is not None and receipt["granted"] is True


def test_cmake_and_ninja_rows_are_unchanged(tmp_path: Path) -> None:
    root = _standard(tmp_path)
    assert cmake_lane.resolve_build_output_dir(_tokens(CMAKE_ROW), cwd=root) == root / "out" / "gnu"
    assert cmake_lane.resolve_build_output_dir(_tokens("ninja -C out/gnu"), cwd=root) == (
        root / "out" / "gnu"
    )
    assert cmake_lane.resolve_build_output_dir(_tokens("cmake -B b -S ."), cwd=root) == root / "b"
    assert not cmake_lane.is_build_output_row(_tokens("cmake --version"))
