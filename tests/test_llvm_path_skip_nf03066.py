"""NF-2026-03066: an unstartable compiler only first on PATH is skipped; one rung.

Measured on Windows 11: the LLVM refusal named the ``gcc.exe`` of a per-user
llvm-mingw first on PATH (the container cannot list its directory) although
CMake would have picked ``C:/Program Files/LLVM/bin/clang++.exe``, and that
build passed in the AppContainer once the refusal was off.  Now a compiler the
container cannot start that only CMake's default PATH lookup reaches leaves
the row's PATH; an explicit one, or a PATH with no startable one left, is still
refused by name before spawn.  The restricted-token fallback rung is gone, so a
refused row answers with its own named refusal and is never launched twice.

The PATH tests use real files and ``shutil.which``, which resolves a bare
``.exe`` through PATHEXT only on Windows; the container's listability is faked
(``llvm_unlistable_parent``), so no ACL, chmod or container is needed.  The
lane and module tests fake the launch and run on every OS.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import aiworkhub.repository_state as repository_state
import aiworkhub.windows_appcontainer as wac
import aiworkhub.windows_build_env as wbe
import aiworkhub.worker_workspace as worker_workspace

_WINDOWS_WHICH = pytest.mark.skipif(
    sys.platform != "win32",
    reason="shutil.which resolves a bare .exe through PATHEXT only on Windows",
)
_REASON = wbe.LLVM_LONG_PATH_APPCONTAINER


def _exe(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_bytes(b"")


def _key(path: str | Path) -> str:
    return wbe._path_key(os.path.realpath(str(path)))


def _entries(env) -> list[str]:
    return [wbe._path_key(entry) for entry in wbe._split_path(wbe._env_text(env, "PATH"))]


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A per-user llvm-mingw the container cannot start, then a startable LLVM.

    ``bad`` holds llvm-mingw's ``gcc``/``g++`` wrappers beside the versioned
    ``clang-22.exe`` they run (so :func:`is_llvm_driver` names them); ``good``
    holds ``clang``/``clang++``.  Every tool under ``unstartable`` roots is
    one the container cannot list its way to.
    """
    monkeypatch.setattr(wbe, "is_windows", lambda *_a, **_k: True)
    bad = tmp_path / "Users" / "llvm-mingw" / "bin"
    good = tmp_path / "ProgramFiles" / "LLVM" / "bin"
    _exe(bad, "gcc.exe", "g++.exe", "clang-22.exe")
    _exe(good, "clang.exe", "clang++.exe")
    unstartable = [bad]

    def _unlistable(tool: str, _trees) -> tuple[str, str] | None:
        key = _key(tool)
        for root in unstartable:
            if key.startswith(_key(root) + "\\"):
                return str(root.parent), root.name
        return None

    monkeypatch.setattr(wbe, "llvm_unlistable_parent", _unlistable)
    row = tmp_path / "row"
    (row / "src").mkdir(parents=True)
    return SimpleNamespace(
        bad=bad,
        good=good,
        unstartable=unstartable,
        row=row,
        argv=["cmake", "-S", str(row / "src"), "-B", str(row / "build")],
        env={"PATH": os.pathsep.join([str(bad), str(good)])},
    )


def _lane(host: SimpleNamespace, argv, env):
    seen: list[dict[str, str]] = []

    def _listable(row_env):
        seen.append(dict(row_env))
        return []

    result = wbe.appcontainer_llvm_path_lane(argv, env, host.row, listable=_listable)
    return result, seen


def _refusal(host: SimpleNamespace, argv, env) -> str | None:
    return wbe.appcontainer_llvm_refusal(argv, env, host.row, listable=lambda: [])


# ---------------------------------------------------------------------------
# reached only by default PATH lookup: skipped, recorded, not refused
# ---------------------------------------------------------------------------


@_WINDOWS_WHICH
def test_an_unstartable_compiler_first_on_path_is_skipped_for_a_startable_one(host):
    refused = _refusal(host, host.argv, host.env)
    assert refused is not None and refused.startswith(f"{_REASON}: ")
    assert "gcc" in refused.casefold()

    (env, removed), seen = _lane(host, host.argv, host.env)

    assert [_key(entry) for entry in removed] == [_key(host.bad)]
    assert _entries(env) == [wbe._path_key(str(host.good))]
    assert seen, "listability is asked once an LLVM driver is found"
    assert _refusal(host, host.argv, env) is None
    tools = {_key(tool) for tool in wbe.native_toolchain_tools(host.argv, env, host.row)}
    assert _key(host.good / "clang.exe") in tools
    assert _key(host.good / "clang++.exe") in tools
    assert not any(tool.startswith(_key(host.bad)) for tool in tools)
    assert host.env["PATH"] == os.pathsep.join([str(host.bad), str(host.good)])  # not mutated


@_WINDOWS_WHICH
def test_a_startable_first_compiler_leaves_the_env_untouched(host):
    host.unstartable.clear()

    (env, removed), _seen = _lane(host, host.argv, host.env)

    assert env is host.env and removed == ()


@_WINDOWS_WHICH
def test_the_path_key_case_is_kept(host):
    env = {"Path": host.env["PATH"], "OTHER": "1"}

    (pruned, removed), _seen = _lane(host, host.argv, env)

    assert removed and set(pruned) == {"Path", "OTHER"}
    assert _entries(pruned) == [wbe._path_key(str(host.good))]


# ---------------------------------------------------------------------------
# chosen explicitly, or nothing startable left: refused by name, PATH unchanged
# ---------------------------------------------------------------------------


@_WINDOWS_WHICH
@pytest.mark.parametrize(
    "source", ["define", "env", "cmake_cache", "preset", "unresolved_preset"]
)
def test_an_explicitly_selected_unstartable_compiler_is_still_refused(host, source):
    argv, env = list(host.argv), dict(host.env)
    gcc, gxx = str(host.bad / "gcc.exe"), str(host.bad / "g++.exe")
    if source == "define":
        argv += [f"-DCMAKE_C_COMPILER={gcc}", f"-DCMAKE_CXX_COMPILER={gxx}"]
    elif source == "env":
        env.update(CC="gcc", CXX="g++")
    elif source == "cmake_cache":
        build = host.row / "build"
        build.mkdir()
        (build / "CMakeCache.txt").write_text(
            f"CMAKE_C_COMPILER:FILEPATH={gcc}\nCMAKE_CXX_COMPILER:FILEPATH={gxx}\n",
            encoding="utf-8",
        )
    elif source == "preset":
        # Under no registered root, so the grant planner ignores it -- CMake does not.
        (host.row / "src" / "CMakePresets.json").write_text(
            json.dumps(
                {
                    "version": 3,
                    "configurePresets": [
                        {"name": "p", "cacheVariables": {"CMAKE_C_COMPILER": gcc}}
                    ],
                }
            ),
            encoding="utf-8",
        )
        argv += ["--preset", "p"]
    else:
        argv += ["--preset", "missing"]  # no CMakePresets.json: cannot be pinned down

    (same, removed), _seen = _lane(host, argv, env)

    assert same is env and removed == ()
    refused = _refusal(host, argv, same)
    assert refused is not None and refused.startswith(f"{_REASON}: ")


@_WINDOWS_WHICH
def test_an_explicit_bare_name_is_never_redirected_by_a_skip(host):
    """``CC=gcc`` with no ``CXX``: removing the directory for the default ``g++``
    would leave ``gcc`` resolving nowhere, so nothing is removed."""
    env = {**host.env, "CC": "gcc"}

    (same, removed), _seen = _lane(host, host.argv, env)

    assert same is env and removed == ()
    assert (_refusal(host, host.argv, same) or "").startswith(f"{_REASON}: ")


@_WINDOWS_WHICH
def test_a_compiler_head_is_never_skipped(host):
    argv = [str(host.bad / "gcc.exe"), "-c", "main.c"]

    (same, removed), _seen = _lane(host, argv, host.env)

    assert same is host.env and removed == ()
    assert (_refusal(host, argv, same) or "").startswith(f"{_REASON}: ")


@_WINDOWS_WHICH
def test_no_startable_compiler_left_is_refused_with_path_unchanged(host):
    env = {"PATH": str(host.bad)}

    (same, removed), _seen = _lane(host, host.argv, env)

    assert same is env and removed == ()
    assert (_refusal(host, host.argv, same) or "").startswith(f"{_REASON}: ")


@_WINDOWS_WHICH
def test_every_later_compiler_unstartable_too_is_refused_with_path_unchanged(host):
    host.unstartable.append(host.good)

    (same, removed), _seen = _lane(host, host.argv, host.env)

    assert same is host.env and removed == ()
    assert (_refusal(host, host.argv, same) or "").startswith(f"{_REASON}: ")


@_WINDOWS_WHICH
@pytest.mark.parametrize("tool", ["cmake.exe", "ctest.exe", "ninja.exe"])
def test_a_directory_that_also_holds_a_row_tool_is_never_removed(host, tool):
    _exe(host.bad, tool)

    (same, removed), _seen = _lane(host, host.argv, host.env)

    assert same is host.env and removed == ()
    assert (_refusal(host, host.argv, same) or "").startswith(f"{_REASON}: ")


def test_off_windows_nothing_changes(monkeypatch):
    monkeypatch.setattr(wbe, "is_windows", lambda *_a, **_k: False)
    env = {"PATH": "a"}

    def _never(_env):
        raise AssertionError("off Windows nothing is resolved")

    assert wbe.appcontainer_llvm_path_lane(["cmake", "-B", "b"], env, ".", listable=_never) == (
        env,
        (),
    )


@pytest.mark.skipif(sys.platform != "win32", reason="drive-letter entries split on ':' off Windows")
def test_only_the_named_path_entry_is_removed():
    env = {"PATH": os.pathsep.join(["C:\\A", '"c:/b/"', "C:\\C"]), "X": "1"}
    pruned = wbe._without_path_entry(env, "C:\\B")
    assert wbe._split_path(pruned["PATH"]) == ["C:\\A", "C:\\C"]
    assert pruned["X"] == "1" and env["PATH"].count(os.pathsep) == 2


# ---------------------------------------------------------------------------
# the validation lane: the pruned env is launched, recorded; a refusal is final
# ---------------------------------------------------------------------------


class _FakeLaunch:
    def __init__(self, request) -> None:
        self.request = request

    def wait(self, timeout_ms: int, **_kwargs):
        return wac.AppContainerLifecycleResult(wac.AppContainerLifecycleState.EXITED, exit_code=0)

    def terminate(self, exit_code: int = 1) -> None:
        pass

    def close(self) -> None:
        pass


def _run(monkeypatch, tmp_path: Path, launch, *, skipped=()):
    """``_run_appcontainer_validation`` of a ``cmake`` row with the launch faked."""
    launches: list = []

    def _launch(request):
        launches.append(request)
        return launch(request)

    def _path_lane(argv, env, cwd):
        return ({**env, "PATH": "pruned"} if skipped else env), tuple(skipped)

    monkeypatch.setattr(wac, "launch_appcontainer", _launch)
    monkeypatch.setattr(wac, "llvm_path_lane", _path_lane)
    monkeypatch.setattr(wac, "native_handle", lambda fd: fd)
    monkeypatch.setattr(wbe, "build_tool_env", lambda _env, **_k: {})
    monkeypatch.setattr(worker_workspace, "toolchain_for_launch", lambda _exe: None)
    monkeypatch.setattr(
        repository_state,
        "inspect_repository",
        lambda repo, **_k: SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_nf03066")),
    )
    worktree = tmp_path / "wt"
    worktree.mkdir()
    workspace = SimpleNamespace(
        repo=tmp_path / "canonical", path=worktree, home=tmp_path / "home", allowed_writes=()
    )
    try:
        result = worker_workspace._run_appcontainer_validation(
            ["cmake", "--version"], workspace=workspace, adapter_id="claude_cli",
            cwd=worktree, env={"PATH": "x"}, timeout_seconds=30,
        )
    except OSError as exc:
        return exc, launches
    return result, launches


def test_the_skipped_dirs_are_launched_without_and_named_in_the_row_result(
    tmp_path, monkeypatch
):
    skipped = ("C:\\Users\\u\\llvm-mingw\\bin",)

    result, launches = _run(monkeypatch, tmp_path, _FakeLaunch, skipped=skipped)

    assert isinstance(result, subprocess.CompletedProcess)
    assert len(launches) == 1 and launches[0].environment["PATH"] == "pruned"
    fields = result.appcontainer_record_fields
    assert fields["sandbox_rung"] == wac.SANDBOX_RUNG_APPCONTAINER == "appcontainer"
    assert fields[wbe.LLVM_PATH_SKIPPED_FIELD] == list(skipped)


def test_a_row_with_nothing_skipped_records_only_its_rung(tmp_path, monkeypatch):
    result, _launches = _run(monkeypatch, tmp_path, _FakeLaunch)

    assert result.appcontainer_record_fields == {"sandbox_rung": "appcontainer"}


@pytest.mark.parametrize(
    ("reason", "detail"),
    [
        (wac.AppContainerReason.LLVM_LONG_PATH_APPCONTAINER, "tool='gcc.exe' cannot list"),
        (wac.AppContainerReason.NINJA_NAMED_PIPE_APPCONTAINER, "selected_by=argv"),
        (wac.AppContainerReason.FLUTTER_DART_APPCONTAINER_UNSUPPORTED, "head 'flutter'"),
    ],
)
def test_a_refused_row_returns_its_named_refusal_without_a_second_launch(
    tmp_path, monkeypatch, reason, detail
):
    refusal = wac.AppContainerError(reason, detail=detail)

    def _refuse(_request):
        raise refusal

    error, launches = _run(monkeypatch, tmp_path, _refuse)

    assert isinstance(error, OSError)
    assert str(error) == f"windows_appcontainer_validation_launch_failed:{reason.value}: {detail}"
    assert error.__cause__ is refusal
    assert len(launches) == 1


# ---------------------------------------------------------------------------
# the fallback rung is gone
# ---------------------------------------------------------------------------

_GONE = "windows_" + "restricted_" + "token"


def test_the_fallback_module_is_gone_and_nothing_imports_it():
    assert importlib.util.find_spec(f"aiworkhub.{_GONE}") is None
    src = Path(worker_workspace.__file__).resolve().parent
    for name in ("worker_workspace.py", "windows_appcontainer.py", "windows_build_env.py"):
        assert _GONE not in (src / name).read_text(encoding="utf-8"), name
