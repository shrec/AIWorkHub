"""NF-2026-02811: every registered toolchain root precedes the ambient PATH in a row env.

A registry entry's roots resolved the row head (cmake) but never reached the
spawned row's PATH, so the compiler a CMake preset names by bare name was found
through the ambient PATH -- a per-user package copy the AppContainer lane then
refused.  ``toolchain_registry.toolchain_row_env`` puts the executable directory
of every registered root after the selected entry's ``path_prepend`` and ahead
of the ambient PATH, and both launch lanes build the row env through it.
Fakes only: tools are empty files in tmp dirs, ``os.access`` is patched like the
existing toolchain tests, and the cwd is an empty directory.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    card_read_roots,
    toolchain_registry,
    validation_runner,
    worker_ai_tools_mcp,
    worker_workspace,
)


def _exe(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _norm(path: str | Path) -> str:
    return os.path.normpath(str(path))


def _path_parts(env: dict[str, str]) -> list[str]:
    key = next((name for name in env if name.upper() == "PATH"), "PATH")
    return env.get(key, "").split(os.pathsep)


def _which_gcc(env: dict[str, str]) -> str:
    found = shutil.which("gcc", path=os.pathsep.join(_path_parts(env)))
    assert found, env
    return _key(found)


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    canonical = (tmp_path / "canonical").resolve()
    canonical.mkdir()
    compiler_root = (tmp_path / "compiler").resolve()
    (compiler_root / "bin").mkdir(parents=True)
    gcc = compiler_root / "bin" / _exe("gcc")
    gcc.write_text("", encoding="utf-8")
    cmake_root = (tmp_path / "cmake").resolve()
    (cmake_root / "bin").mkdir(parents=True)
    cmake = cmake_root / "bin" / _exe("cmake")
    cmake.write_text("", encoding="utf-8")
    shared_root = (tmp_path / "shared").resolve()  # a root without a bin directory
    shared_root.mkdir()
    extra = (tmp_path / "cmake-extra").resolve()
    extra.mkdir()
    ambient = (tmp_path / "ambient-bin").resolve()  # a per-user package copy of gcc
    ambient.mkdir()
    (ambient / _exe("gcc")).write_text("", encoding="utf-8")
    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)  # Windows ``which`` looks in the cwd first
    monkeypatch.setattr(os, "access", lambda *_a, **_k: True)
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: canonical)
    # NF-2026-03105: the test basetemp can sit inside the hub's own checkout
    # (``.aiworkhub``, a foreign ``.git``); real gap-filler refusals are pinned in
    # test_toolchain_every_row_nf03105.
    monkeypatch.setattr(card_read_roots, "_FORBIDDEN_COMPONENTS", frozenset())
    monkeypatch.setattr(card_read_roots, "_nearest_git_ancestor", lambda key: None)

    def write(toolchains: dict[str, Any]) -> None:
        path = canonical / toolchain_registry.REGISTRY_RELATIVE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {"schema_id": toolchain_registry.REGISTRY_SCHEMA_ID, "toolchains": toolchains}
        path.write_text(json.dumps(document), encoding="utf-8")

    def write_split(**cmake_overrides: Any) -> None:
        # cmake and the compiler as DIFFERENT entries; ids sort cmake first.
        cmake_entry: dict[str, Any] = {"executables": ["cmake"], "roots": [str(cmake_root)]}
        cmake_entry.update(cmake_overrides)
        write(
            {
                "cmake": cmake_entry,
                "compiler": {"executables": ["gcc"], "roots": [str(compiler_root)]},
            }
        )

    return SimpleNamespace(
        tmp=tmp_path,
        canonical=canonical,
        compiler_root=compiler_root,
        gcc=gcc,
        cmake_root=cmake_root,
        cmake=cmake,
        shared_root=shared_root,
        extra=extra,
        ambient=ambient,
        write=write,
        write_split=write_split,
    )


def test_compiler_of_another_entry_precedes_an_ambient_gcc(lane: SimpleNamespace) -> None:
    lane.write_split()
    base = {"PATH": str(lane.ambient), "KEEP": "1"}
    toolchain = toolchain_registry.toolchain_for_launch(str(lane.cmake))
    assert toolchain is not None and toolchain.id == "cmake"
    # Measured cause: the selected entry's launch_env alone keeps the ambient gcc.
    assert _which_gcc(toolchain.launch_env(base)) == _key(lane.ambient / _exe("gcc"))

    env = toolchain_registry.toolchain_row_env(toolchain, base)

    assert _which_gcc(env) == _key(lane.gcc)
    assert _path_parts(env) == [
        _norm(lane.cmake_root / "bin"),
        _norm(lane.compiler_root / "bin"),
        str(lane.ambient),
    ]
    assert env["KEEP"] == "1"
    assert base == {"PATH": str(lane.ambient), "KEEP": "1"}


def test_path_prepend_stays_first_and_roots_follow_deduplicated(lane: SimpleNamespace) -> None:
    lane.write(
        {
            "cmake": {
                "executables": ["cmake"],
                "roots": [str(lane.cmake_root), str(lane.shared_root)],
                "path_prepend": [str(lane.extra), str(lane.cmake_root / "bin")],
            },
            "compiler": {
                "executables": ["gcc"],
                "roots": [str(lane.compiler_root), str(lane.shared_root)],
            },
        }
    )
    toolchain = toolchain_registry.toolchain_for_launch(str(lane.cmake))
    assert toolchain is not None

    env = toolchain_registry.toolchain_row_env(toolchain, {"PATH": str(lane.ambient)})

    # path_prepend first (its cmake bin is not repeated), then each registered
    # root's executable dir once in registry order (a bin-less root as itself).
    assert _path_parts(env) == [
        _norm(lane.extra),
        _norm(lane.cmake_root / "bin"),
        _norm(lane.shared_root),
        _norm(lane.compiler_root / "bin"),
        str(lane.ambient),
    ]
    assert _which_gcc(env) == _key(lane.gcc)


def test_registered_root_dirs_take_bin_when_present_else_the_root(lane: SimpleNamespace) -> None:
    lane.write(
        {
            "a": {"executables": ["gcc"], "roots": [str(lane.compiler_root), str(lane.shared_root)]},
            "b": {"executables": ["cmake"], "roots": [str(lane.shared_root), str(lane.cmake_root)]},
        }
    )
    assert toolchain_registry.registered_root_dirs(toolchain_registry.load_registry()) == (
        _norm(lane.compiler_root / "bin"),
        _norm(lane.shared_root),
        _norm(lane.cmake_root / "bin"),
    )


def test_without_a_registry_the_row_path_is_byte_identical(lane: SimpleNamespace) -> None:
    base = {"PATH": str(lane.ambient), "KEEP": "1"}
    assert toolchain_registry.load_registry().toolchains == ()
    assert toolchain_registry.toolchain_for_launch(str(lane.cmake)) is None
    out = toolchain_registry.toolchain_row_env(None, base)
    assert out == base and out is not base
    assert toolchain_registry.registered_root_dirs(toolchain_registry.load_registry()) == ()


def test_a_registry_without_roots_leaves_the_row_path_byte_identical(lane: SimpleNamespace) -> None:
    lane.write({})
    assert toolchain_registry.toolchain_for_launch(str(lane.cmake)) is None
    base = {"PATH": str(lane.ambient)}
    assert toolchain_registry.toolchain_row_env(None, base) == base


def test_roots_already_prepended_keep_the_launch_env_path_exactly(lane: SimpleNamespace) -> None:
    lane.write(
        {
            "cmake": {
                "executables": ["cmake"],
                "roots": [str(lane.cmake_root)],
                "path_prepend": [str(lane.cmake_root / "bin")],
            }
        }
    )
    toolchain = toolchain_registry.toolchain_for_launch(str(lane.cmake))
    assert toolchain is not None
    base = {"PATH": os.pathsep.join([str(lane.ambient), str(lane.ambient)])}
    assert toolchain_registry.toolchain_row_env(toolchain, base) == toolchain.launch_env(base)


def test_nothing_outside_the_registry_reaches_the_row_path(lane: SimpleNamespace) -> None:
    lane.write_split()
    toolchain = toolchain_registry.toolchain_for_launch(str(lane.cmake))
    assert toolchain is not None
    env = toolchain_registry.toolchain_row_env(toolchain, {"PATH": str(lane.ambient)})
    registered = {
        _directory
        for _directory in (_norm(lane.cmake_root / "bin"), _norm(lane.compiler_root / "bin"))
    }
    assert set(_path_parts(env)[:-1]) == registered
    assert _path_parts(env)[-1] == str(lane.ambient)


def test_worker_lane_builds_the_row_env_through_the_shared_helper(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane.write_split()
    # The worker process has no canonical-root binding: only the launch-bound repo decides.
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: None)
    monkeypatch.setattr(
        validation_runner, "validation_child_env", lambda: {"PATH": str(lane.ambient)}
    )
    calls: list[tuple[str, Any]] = []
    original = toolchain_registry.row_toolchains

    def spy(toolchain: Any, env: Any, *, registry_root: Any = None) -> Any:
        calls.append((toolchain.id, registry_root))
        return original(toolchain, env, registry_root=registry_root)

    monkeypatch.setattr(toolchain_registry, "row_toolchains", spy)
    run_dir = lane.tmp / "run"
    run_dir.mkdir()

    env = worker_ai_tools_mcp._validation_child_env(
        SimpleNamespace(repo=lane.canonical), {"argv": [str(lane.cmake)]}, run_dir
    )

    assert calls == [("cmake", lane.canonical)]
    assert _which_gcc(env) == _key(lane.gcc)
    assert _path_parts(env)[-1] == str(lane.ambient)


def test_coordinator_lane_builds_the_row_env_through_the_same_helper() -> None:
    assert worker_workspace.launch_row_toolchains is toolchain_registry.launch_row_toolchains
    lane_code = inspect.unwrap(worker_workspace._run_appcontainer_validation).__code__
    assert "launch_row_toolchains" in set(lane_code.co_names)
