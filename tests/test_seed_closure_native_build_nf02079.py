"""NF-2026-02079: native build-driver cards seed the full tracked tree.

A card whose validation runs ``cmake``/``ctest``/... needs ``CMakePresets.json``,
the whole ``CMakeLists.txt`` tree, target sources no card names and
``third_party/``.  Those are seeded as immutable support from the git index;
a python-only card's closure stays exactly as sparse as before.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from aiworkhub import worker_workspace, worker_workspace_native_seed
from aiworkhub.worker_workspace_native_seed import (
    NATIVE_BUILD_DRIVERS,
    invokes_native_build_driver,
    native_build_driver,
    native_build_support,
)

_FILES = {
    "CMakePresets.json": '{"version": 3, "configurePresets": []}\n',
    "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\nadd_subdirectory(src)\n",
    "src/CMakeLists.txt": "add_executable(app app.cpp engine.cpp)\n",
    "src/app.cpp": "int main() { return 0; }\n",
    "src/engine.cpp": "int engine() { return 1; }\n",
    "third_party/lib/lib.c": "int lib(void) { return 2; }\n",
    "src/aiworkhub_free/__init__.py": "",
    "tests/test_example.py": "def test_x():\n    assert True\n",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, timeout=60
    )


def _repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git executable is required for the tracked-tree fixture")
    repo = tmp_path / "repo"
    for relative, text in _FILES.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "--", *_FILES)
    # Present on disk but untracked: must never reach the provider worktree.
    (repo / "build").mkdir()
    (repo / "build" / "CMakeCache.txt").write_text("private\n", encoding="utf-8")
    (repo / "notes.local").write_text("private\n", encoding="utf-8")
    return repo


def test_cmake_card_seeds_presets_lists_tree_unnamed_sources_and_third_party(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    card = {
        "allowed_writes": ["src/app.cpp"],
        "validation": ["cmake --preset ci", "cd src && ctest --preset ci"],
    }

    live, support, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, card, ("src/app.cpp",)
    )

    for relative in (
        "CMakePresets.json",
        "CMakeLists.txt",
        "src/CMakeLists.txt",
        "src/engine.cpp",
        "third_party/lib/lib.c",
    ):
        assert relative in support, relative
        assert relative in seeded, relative
    assert "src/app.cpp" in live
    assert "src/app.cpp" not in support
    assert "build/CMakeCache.txt" not in seeded
    assert "notes.local" not in seeded
    assert seeded == sorted(set(live) | set(support))


def test_pytest_only_card_seed_set_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    card = {
        "allowed_writes": ["tests/test_example.py"],
        "validation": ["python -m pytest -q tests/test_example.py"],
    }
    allowed = ("tests/test_example.py",)

    with_native = worker_workspace._declared_workspace_seed_closure(repo, card, allowed)

    def _no_git(*_args: object, **_kwargs: object) -> set[str]:
        raise AssertionError("a pytest-only card must not list the tracked tree")

    with monkeypatch.context() as patched:
        patched.setattr(worker_workspace, "_tracked_repository_paths", _no_git)
        assert native_build_support(repo, card["validation"]) == ()
    monkeypatch.setattr(
        worker_workspace_native_seed, "native_build_support", lambda *_a: ()
    )
    without_native = worker_workspace._declared_workspace_seed_closure(
        repo, card, allowed
    )

    assert with_native == without_native
    _live, _support, seeded = with_native
    for relative in ("CMakePresets.json", "src/engine.cpp", "third_party/lib/lib.c"):
        assert relative not in seeded


def test_native_card_without_a_tracked_listing_is_refused_by_name(
    tmp_path: Path,
) -> None:
    # NF-2026-03251: a repository that really tracks nothing under the root is
    # the by-name refusal; a failed listing (not a repository at all) is a
    # different, typed error and is pinned in test_tracked_listing_failure_nf03251.
    if shutil.which("git") is None:
        pytest.skip("git executable is required for the tracked-tree fixture")
    repo = tmp_path / "plain"
    repo.mkdir()
    (repo / "CMakeLists.txt").write_text("project(x)\n", encoding="utf-8")
    _git(repo, "init", "-q")
    with pytest.raises(worker_workspace.WorkspaceError) as caught:
        native_build_support(repo, ["cmake -S . -B build"])
    assert "validation_native_build_tree_unlisted" in str(caught.value)


@pytest.mark.parametrize("driver", sorted(NATIVE_BUILD_DRIVERS))
def test_detector_recognises_every_listed_driver(driver: str) -> None:
    assert NATIVE_BUILD_DRIVERS == {
        "cmake", "ctest", "ninja", "make", "nmake", "msbuild",
        "meson", "cargo", "go", "dotnet", "gradle", "mvn",
    }
    for spelling in (
        driver,
        driver.upper(),
        f"/usr/local/bin/{driver}",
        f"C:\\tools\\{driver}.exe",
        f"{driver}.cmd",
        f"{driver}.bat",
    ):
        assert native_build_driver(spelling) == driver, spelling
    assert invokes_native_build_driver([f"{driver} --version"])
    assert invokes_native_build_driver([f"cd sub && {driver} --version"])
    assert invokes_native_build_driver([f"PYTHONPATH=. {driver} --version"])


@pytest.mark.parametrize(
    "executable",
    ["mycmake", "cmake_helper", "cmake.py", "ctest2", "gopher", "makefile",
     "cargo-fuzz", "python", "pytest", "npm", "ruff", ""],
)
def test_detector_rejects_look_alikes(executable: str) -> None:
    assert native_build_driver(executable) is None


@pytest.mark.parametrize(
    "row",
    [
        "python -m cmake_helper",
        "mycmake --build build",
        "python -m pytest -q tests/test_example.py",
        "npm --prefix web test",
        "python tools/run.py cmake ctest",
    ],
)
def test_rows_that_only_mention_a_driver_are_not_native(row: str) -> None:
    assert not invokes_native_build_driver([row])


def test_tracked_path_under_a_symlinked_parent_is_not_seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.c").write_text("int s;\n", encoding="utf-8")
    (repo / "inside.c").write_text("int i;\n", encoding="utf-8")
    try:
        (repo / "vendor").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are not permitted on this host")
    monkeypatch.setattr(
        worker_workspace,
        "_tracked_repository_paths",
        lambda *_a, **_k: {"inside.c", "vendor/secret.c"},
    )

    assert native_build_support(repo, ["cmake --build build"]) == ("inside.c",)


# NF-2026-03206: ``native_exclude`` leaves tracked data folders out of the
# whole-tree native seed only.
_EVAL = (
    "eval/a.json",
    "eval/sub/b.json",
    "eval/sub/deep/c.json",
    "eval/keep.json",
    "eval/read.json",
)


def _repo_with_eval(tmp_path: Path) -> Path:
    repo = _repo(tmp_path)
    for relative in _EVAL:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "--", *_EVAL)
    return repo


def _write_native_config(repo: Path, **extra: object) -> None:
    path = repo / ".aiworkhub" / "validation_inputs.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_id": "aiworkhub.validation_inputs.v1", "include": [], **extra}
    path.write_text(json.dumps(payload), encoding="utf-8")


_CMAKE_CARD = {
    "allowed_writes": ["src/app.cpp"],
    "validation": ["cmake --preset ci"],
}


def test_native_exclude_drops_only_the_excluded_folder_from_the_closure(
    tmp_path: Path,
) -> None:
    repo = _repo_with_eval(tmp_path)
    allowed = ("src/app.cpp",)
    baseline = worker_workspace._declared_workspace_seed_closure(
        repo, _CMAKE_CARD, allowed
    )
    for relative in _EVAL:
        assert relative in baseline[2], relative

    _write_native_config(repo, native_exclude=["eval/**"])
    live, support, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, _CMAKE_CARD, allowed
    )

    assert not [relative for relative in seeded if relative.startswith("eval/")]
    assert set(seeded) == set(baseline[2]) - set(_EVAL)
    assert set(live) == set(baseline[0])
    assert set(support) == set(baseline[1]) - set(_EVAL)


def test_native_exclude_still_seeds_files_the_card_names(tmp_path: Path) -> None:
    repo = _repo_with_eval(tmp_path)
    _write_native_config(repo, native_exclude=["eval/**"])
    card = {
        "allowed_writes": ["src/app.cpp", "eval/keep.json"],
        "read_first": ["eval/read.json"],
        "validation": ["cmake --preset ci"],
    }

    _live, _support, seeded = worker_workspace._declared_workspace_seed_closure(
        repo, card, ("src/app.cpp", "eval/keep.json")
    )

    assert "eval/keep.json" in seeded
    assert "eval/read.json" in seeded
    for relative in ("eval/a.json", "eval/sub/b.json", "eval/sub/deep/c.json"):
        assert relative not in seeded, relative


@pytest.mark.parametrize("config", [None, {}, {"native_exclude": []}])
def test_native_support_without_patterns_is_unchanged(
    tmp_path: Path, config: dict[str, object] | None
) -> None:
    repo = _repo_with_eval(tmp_path)
    rows = ["cmake --preset ci"]
    baseline = native_build_support(repo, rows)
    if config is not None:
        _write_native_config(repo, **config)

    assert native_build_support(repo, rows) == baseline
    for relative in _EVAL:
        assert relative in baseline


def test_native_exclude_is_not_read_for_a_card_without_a_native_row(
    tmp_path: Path,
) -> None:
    repo = _repo_with_eval(tmp_path)
    _write_native_config(repo, native_exclude="not-a-list")

    assert native_build_support(repo, ["python -m pytest -q tests/x.py"]) == ()


def test_tree_over_the_limit_only_through_the_excluded_folder_is_seeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_eval(tmp_path)
    rows = ["cmake --preset ci"]
    monkeypatch.setattr(worker_workspace, "MAX_SEED_FILES", len(_FILES))

    with pytest.raises(worker_workspace.WorkspaceError, match="seed_file_limit") as caught:
        native_build_support(repo, rows)
    # NF-2026-03318: the refusal names what fills the seed and how to leave it out.
    assert f"eval:{len(_EVAL)}" in str(caught.value).split("largest=")[1]
    assert "native_exclude, .aiworkhub/validation_inputs.json" in str(caught.value)

    _write_native_config(repo, native_exclude=["eval/**"])
    seeded = native_build_support(repo, rows)

    assert len(seeded) == len(_FILES)
    assert not [relative for relative in seeded if relative.startswith("eval/")]
