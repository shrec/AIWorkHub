"""NF-2026-02770: ``ctest --preset <name>`` gets the build-dir grant a cmake row gets.

``row_build_dir`` resolved a ctest row's tree only from ``--test-dir`` or cwd,
so ``ctest --preset gnu`` had no grant in the AppContainer lane (rc 8) while
``cmake --build --preset gnu`` did.  The test preset's ``configurePreset``
(through ``inherits``) now leads to the same ``binaryDir``; anything that does
not resolve grants nothing, and ``--test-dir`` / plain ctest are unchanged.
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


@pytest.mark.parametrize(
    "row",
    [
        "ctest",
        "ctest -j4",
        "ctest --test-dir build",
        "ctest --test-dir=build",
        "ctest --preset",  # no value: nothing to resolve
    ],
)
def test_plain_and_test_dir_ctest_rows_are_unchanged(tmp_path: Path, row: str) -> None:
    root = _standard(tmp_path)
    assert not cmake_lane.is_build_output_row(_tokens(row))
    assert (
        cmake_lane.validation_output_dir_decision(
            _tokens(row), root=root, cwd=root, allowed_writes=ALLOWED
        )
        is None
    )
    assert cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    ) == (None, None)
    expected = root / "build" if "--test-dir" in row else root
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == expected


@pytest.mark.parametrize(
    "row",
    [
        "ctest --test-dir other --preset gnu-test",
        "ctest --preset gnu-test --test-dir other",
        "ctest --preset=gnu-test --test-dir=other",
    ],
)
def test_test_dir_keeps_precedence_over_preset(tmp_path: Path, row: str) -> None:
    root = _standard(tmp_path)
    assert cmake_lane.row_build_dir(_tokens(row), cwd=root) == root / "other"
    assert cmake_lane.resolve_build_output_dir(_tokens(row), cwd=root) is None
    assert cmake_lane.appcontainer_output_dir_grant(
        _tokens(row), worktree=root, cwd=root, allowed_writes=ALLOWED
    ) == (None, None)


def test_cmake_and_ninja_rows_are_unchanged(tmp_path: Path) -> None:
    root = _standard(tmp_path)
    assert cmake_lane.resolve_build_output_dir(_tokens(CMAKE_ROW), cwd=root) == root / "out" / "gnu"
    assert cmake_lane.resolve_build_output_dir(_tokens("ninja -C out/gnu"), cwd=root) == (
        root / "out" / "gnu"
    )
    assert cmake_lane.resolve_build_output_dir(_tokens("cmake -B b -S ."), cwd=root) == root / "b"
    assert not cmake_lane.is_build_output_row(_tokens("cmake --version"))
