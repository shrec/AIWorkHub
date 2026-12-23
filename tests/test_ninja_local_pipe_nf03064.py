r"""NF-2026-03064: CMake/Ninja rows run inside the Windows AppContainer.

ninja.exe names its subprocess pipe ``\\.\pipe\ninja_pid%lu_sp%p``; an
AppContainer may only create ``\\.\pipe\LOCAL\*``.  The lane now runs a Ninja
row with a byte-for-byte copy of the row's PATH ninja in which that one format
string is replaced by a same-length NUL-padded LOCAL name (measured by hand on
ninja 1.12.1 and 1.13.2).  These tests pin the copy (content-addressed under
``.aiworkhub/runtime``, written once and atomically, the source never
modified), the lane composition (PATH first, one read_execute grant, argv
untouched, non-Ninja rows unchanged) and the refusal that remains when the
ninja a row would really run is not a LOCAL-pipe one.  The live test skips by
name off Windows, inside an AppContainer, or without cmake, ninja or cl.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
import test_appcontainer_native_build_canary_nf02670 as canary
from test_appcontainer_native_build_canary_nf02670 import short_root  # noqa: F401  (fixture)

from aiworkhub import windows_appcontainer as wac, windows_build_env as wbe

OLD = rb"\\.\pipe\ninja_pid%lu_sp%p"
NEW = rb"\\.\pipe\LOCAL\nj%lu_%p"
_REASON = "ninja_named_pipe_appcontainer:"


def _fake_ninja(directory: Path, body: bytes = OLD, name: str = "ninja.exe") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"MZ\x90\x00" + b"\x00" * 60 + body + b"\x00ninja-tail\x00")
    return path


def _copy_dir(repo: Path, source: Path) -> Path:
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    return repo.resolve() / ".aiworkhub" / "runtime" / "ninja-local-pipe" / digest


def _no_partials(directory: Path) -> bool:
    return not any(path.name.endswith(".partial") for path in directory.iterdir())


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# the copy
# ---------------------------------------------------------------------------


def test_the_measured_strings_are_the_module_constants() -> None:
    assert wbe.NINJA_GLOBAL_PIPE_FORMAT == OLD
    assert wbe.NINJA_LOCAL_PIPE_FORMAT == NEW
    assert len(NEW) < len(OLD)


def test_a_patchable_ninja_is_copied_under_runtime_keyed_by_its_digest(
    tmp_path: Path, repo: Path
) -> None:
    source = _fake_ninja(tmp_path / "tools")
    original = source.read_bytes()
    copy = wbe.local_pipe_ninja(source, repo)
    directory = _copy_dir(repo, source)
    assert copy == directory / "ninja.exe"
    assert directory.parent == wbe.ninja_local_copy_root(repo)
    data = copy.read_bytes()
    assert len(data) == len(original)
    assert data == original.replace(OLD, NEW.ljust(len(OLD), b"\0"))
    assert OLD not in data and data.count(NEW) == 1
    assert source.read_bytes() == original  # the installed ninja is only read
    assert sorted(path.name for path in directory.iterdir()) == ["ninja.exe"]
    assert wbe.ninja_pipe_state(data) == (wbe.NINJA_PIPE_LOCAL, 0)


def test_an_existing_copy_is_reused_untouched(tmp_path: Path, repo: Path) -> None:
    source = _fake_ninja(tmp_path / "tools")
    first = wbe.local_pipe_ninja(source, repo)
    assert first is not None
    before = os.stat(first)
    assert wbe.local_pipe_ninja(source, repo) == first
    after = os.stat(first)
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
        before.st_ino, before.st_mtime_ns, before.st_size
    )
    assert _no_partials(first.parent)


def test_a_wrong_copy_is_replaced_atomically_from_a_temp_in_the_same_dir(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _fake_ninja(tmp_path / "tools")
    copy = wbe.local_pipe_ninja(source, repo)
    assert copy is not None
    good = copy.read_bytes()
    copy.write_bytes(b"truncated")
    real_replace = os.replace
    moves: list[tuple[Path, Path]] = []

    def recording_replace(src: Any, dst: Any) -> None:
        moves.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(wbe.os, "replace", recording_replace)
    assert wbe.local_pipe_ninja(source, repo) == copy
    monkeypatch.undo()
    assert copy.read_bytes() == good
    assert len(moves) == 1
    temp, target = moves[0]
    assert target == copy and temp.parent == copy.parent
    assert temp.name.endswith(".partial") and not temp.exists()
    assert _no_partials(copy.parent)


def test_a_concurrent_writer_that_placed_the_copy_first_is_accepted(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``os.replace`` onto a ninja.exe another row is running fails on Windows."""
    source = _fake_ninja(tmp_path / "tools")
    expected = source.read_bytes().replace(OLD, NEW.ljust(len(OLD), b"\0"))

    def busy_replace(src: Any, dst: Any) -> None:
        Path(dst).write_bytes(expected)  # the other row won the race
        raise PermissionError(13, "in use", str(dst))

    monkeypatch.setattr(wbe.os, "replace", busy_replace)
    copy = wbe.local_pipe_ninja(source, repo)
    monkeypatch.undo()
    assert copy == _copy_dir(repo, source) / "ninja.exe"
    assert copy.read_bytes() == expected
    assert _no_partials(copy.parent)


def test_a_failed_placement_with_no_good_copy_answers_none(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _fake_ninja(tmp_path / "tools")

    def failing_replace(src: Any, dst: Any) -> None:
        raise PermissionError(13, "denied", str(dst))

    monkeypatch.setattr(wbe.os, "replace", failing_replace)
    assert wbe.local_pipe_ninja(source, repo) is None
    monkeypatch.undo()
    assert _no_partials(_copy_dir(repo, source))


@pytest.mark.parametrize("body", [b"no pipe here", OLD + b"\x00" + OLD])
def test_a_format_not_found_exactly_once_yields_nothing(
    tmp_path: Path, repo: Path, body: bytes
) -> None:
    source = _fake_ninja(tmp_path / "tools", body)
    assert wbe.local_pipe_ninja(source, repo) is None
    assert not wbe.ninja_local_copy_root(repo).exists()
    assert wbe.ninja_pipe_state(source.read_bytes())[0] == wbe.NINJA_PIPE_GLOBAL


def test_a_ninja_that_already_uses_a_local_pipe_is_accepted_as_is(
    tmp_path: Path, repo: Path
) -> None:
    source = _fake_ninja(tmp_path / "tools", NEW)
    assert wbe.local_pipe_ninja(source, repo) == Path(os.path.realpath(source))
    assert not wbe.ninja_local_copy_root(repo).exists()


def test_an_unreadable_ninja_yields_nothing(tmp_path: Path, repo: Path) -> None:
    assert wbe.local_pipe_ninja(tmp_path / "missing" / "ninja.exe", repo) is None


def test_a_linked_ninja_is_resolved_before_it_is_read(tmp_path: Path, repo: Path) -> None:
    source = _fake_ninja(tmp_path / "package")
    links = tmp_path / "Links"
    links.mkdir()
    link = links / "ninja.exe"
    try:
        os.symlink(source, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink_unavailable: this host cannot create a file symlink ({exc})")
    assert wbe.local_pipe_ninja(link, repo) == _copy_dir(repo, source) / "ninja.exe"
    assert link.is_symlink() and source.read_bytes().count(OLD) == 1


# ---------------------------------------------------------------------------
# the lane composition (windows_build_env.appcontainer_ninja_lane)
# ---------------------------------------------------------------------------


def test_the_lane_puts_the_copy_first_on_path_and_never_edits_argv(
    tmp_path: Path, repo: Path
) -> None:
    tools = tmp_path / "tools"
    source = _fake_ninja(tools)
    env = {"Path": f"{tools}{os.pathsep}{tmp_path / 'other'}", "KEEP": "1"}
    argv = ["cmake", "-S", "s", "-B", "b", "-G", "Ninja"]
    frozen = list(argv)
    lane_env, directory = wbe.appcontainer_ninja_lane(argv, env, tmp_path, repo=repo)
    assert directory == str(_copy_dir(repo, source))
    assert set(lane_env) == {"Path", "KEEP"}  # the existing key, whatever its case
    assert lane_env["Path"] == f"{directory}{os.pathsep}{env['Path']}"
    assert argv == frozen
    assert wbe.appcontainer_ninja_refusal(argv, lane_env, tmp_path) is None
    # Already first: the env comes back as is, and the same dir is granted.
    again, same = wbe.appcontainer_ninja_lane(argv, lane_env, tmp_path, repo=repo)
    assert again is lane_env and same == directory


@pytest.mark.parametrize(
    ("argv", "extra"),
    [
        (["cmake", "-S", "s", "-B", "b", "-G", "NMake Makefiles"], {}),
        (["cmake", "-S", "s", "-B", "b"], {"CMAKE_GENERATOR": "MinGW Makefiles"}),
        (["python", "-m", "pytest", "-k", "ninja"], {"CMAKE_GENERATOR": "Ninja"}),
        (["ctest", "--test-dir", "b"], {"CMAKE_GENERATOR": "Ninja"}),
        (["cmake", "-E", "echo", "Ninja"], {"CMAKE_GENERATOR": "Ninja"}),
        (["ninja", "--version"], {}),
    ],
)
def test_rows_that_do_not_use_ninja_keep_their_env_and_get_no_grant(
    tmp_path: Path, repo: Path, argv: list[str], extra: dict[str, str]
) -> None:
    tools = tmp_path / "tools"
    _fake_ninja(tools)
    env = {"PATH": str(tools), **extra}
    lane_env, directory = wbe.appcontainer_ninja_lane(argv, env, tmp_path, repo=repo)
    assert lane_env is env and directory is None
    assert not wbe.ninja_local_copy_root(repo).exists()


@pytest.mark.parametrize(
    ("origin", "remedy"),
    [
        ("define", "drop the -D"),
        ("preset", "drop it from the preset"),
        ("cmake_cache", "delete the build directory and configure again"),
        ("argv", "run bare 'ninja'"),
    ],
)
def test_a_row_naming_another_ninja_gets_no_copy_and_a_refusal_naming_that_cause(
    tmp_path: Path, repo: Path, origin: str, remedy: str
) -> None:
    """Composed as in production: the lane's env is what the launcher checks."""
    tools = tmp_path / "tools"
    stock = _fake_ninja(tools)
    if origin == "define":
        argv = ["cmake", "-S", "s", "-B", "b", "-G", "Ninja", f"-DCMAKE_MAKE_PROGRAM={stock}"]
    elif origin == "preset":
        (tmp_path / "CMakePresets.json").write_text(
            json.dumps({"version": 6, "configurePresets": [{
                "name": "p", "generator": "Ninja", "binaryDir": "${sourceDir}/out/p",
                "cacheVariables": {"CMAKE_MAKE_PROGRAM": str(stock)},
            }]}),
            encoding="utf-8",
        )
        argv = ["cmake", "--preset", "p"]
    elif origin == "cmake_cache":
        _cache(tmp_path / "stale", stock)  # forward slashes, as CMake writes them
        argv = ["cmake", "--build", "stale"]
    else:
        argv = [str(stock), "-C", "b"]
    env = {"PATH": str(tools)}
    lane_env, directory = wbe.appcontainer_ninja_lane(argv, env, tmp_path, repo=repo)
    assert lane_env is env and directory is None
    assert not wbe.ninja_local_copy_root(repo).exists()  # no copy for a row that won't run it
    _refused(wbe.appcontainer_ninja_refusal(argv, lane_env, tmp_path), origin, remedy)


# ---------------------------------------------------------------------------
# the refusal that remains (windows_build_env.appcontainer_ninja_refusal)
# ---------------------------------------------------------------------------


@pytest.fixture
def lane(tmp_path: Path, repo: Path) -> dict[str, Any]:
    """A stock ninja on PATH and the row env the lane makes from it."""
    tools = tmp_path / "tools"
    stock = _fake_ninja(tools)
    env, directory = wbe.appcontainer_ninja_lane(
        ["ninja", "-C", "b"], {"PATH": str(tools)}, tmp_path, repo=repo
    )
    assert directory is not None
    copy = Path(directory) / "ninja.exe"
    return {"stock": stock, "copy": copy, "env": env, "cwd": tmp_path}


def _cache(build: Path, make_program: Path) -> None:
    build.mkdir(parents=True, exist_ok=True)
    (build / "CMakeCache.txt").write_text(
        "# This is the CMakeCache file.\n"
        "CMAKE_GENERATOR:INTERNAL=Ninja\n"
        # CMake writes forward slashes.
        f"CMAKE_MAKE_PROGRAM:FILEPATH={str(make_program).replace(os.sep, '/')}\n",
        encoding="utf-8",
    )


def _refused(refusal: str | None, origin: str, *phrases: str) -> None:
    assert refusal is not None and refusal.startswith(_REASON), refusal
    assert f"ninja_from={origin}" in refusal, refusal
    assert "host_commands" in refusal and "MinGW Makefiles" in refusal, refusal
    for phrase in phrases:
        assert phrase in refusal, (phrase, refusal)


def test_the_copy_first_on_path_is_accepted_for_every_ninja_row(lane: dict[str, Any]) -> None:
    env, cwd, copy = lane["env"], lane["cwd"], lane["copy"]
    for argv in (
        ["cmake", "-S", "s", "-B", "b", "-G", "Ninja"],
        ["cmake", "-S", "s", "-B", "b"],
        ["ninja", "-C", "b"],
        ["ninja.exe"],
        [str(copy), "-C", "b"],
        ["cmake", "-S", "s", "-B", "b", "-G", "Ninja", f"-DCMAKE_MAKE_PROGRAM={copy}"],
    ):
        row_env = {**env, "CMAKE_GENERATOR": "Ninja"} if "-G" not in argv else env
        assert wbe.appcontainer_ninja_refusal(argv, row_env, cwd) is None, argv


def test_a_cache_naming_the_copy_builds_and_one_naming_another_is_refused(
    lane: dict[str, Any],
) -> None:
    env, cwd = lane["env"], lane["cwd"]
    _cache(cwd / "good", lane["copy"])
    assert wbe.appcontainer_ninja_refusal(["cmake", "--build", "good"], env, cwd) is None
    _cache(cwd / "stale", lane["stock"])
    refusal = wbe.appcontainer_ninja_refusal(["cmake", "--build", "stale"], env, cwd)
    _refused(refusal, "cmake_cache", "delete the build directory and configure again")
    # A reconfigure keeps the cached program unless -D overrides it.
    reconfigure = ["cmake", "-S", "s", "-B", "stale"]
    _refused(wbe.appcontainer_ninja_refusal(reconfigure, env, cwd), "cmake_cache")
    override = [*reconfigure, f"-DCMAKE_MAKE_PROGRAM={lane['copy']}"]
    assert wbe.appcontainer_ninja_refusal(override, env, cwd) is None


def test_a_define_naming_another_ninja_is_refused_with_its_remedy(lane: dict[str, Any]) -> None:
    argv = ["cmake", "-S", "s", "-B", "b", "-G", "Ninja", f"-DCMAKE_MAKE_PROGRAM={lane['stock']}"]
    refusal = wbe.appcontainer_ninja_refusal(argv, lane["env"], lane["cwd"])
    _refused(refusal, "define", "drop the -D", repr(str(lane["stock"])))


def test_a_preset_naming_another_ninja_is_refused_with_its_remedy(lane: dict[str, Any]) -> None:
    cwd: Path = lane["cwd"]
    (cwd / "CMakePresets.json").write_text(
        json.dumps(
            {
                "version": 6,
                "configurePresets": [
                    {"name": "base", "hidden": True, "binaryDir": "${sourceDir}/out/${presetName}",
                     "generator": "Ninja"},
                    {"name": "other", "inherits": "base",
                     "cacheVariables": {"CMAKE_MAKE_PROGRAM": str(lane["stock"])}},
                    {"name": "plain", "inherits": "base"},
                ],
            }
        ),
        encoding="utf-8",
    )
    refusal = wbe.appcontainer_ninja_refusal(["cmake", "--preset", "other"], lane["env"], cwd)
    _refused(refusal, "preset", "drop it from the preset")
    assert wbe.appcontainer_ninja_refusal(["cmake", "--preset", "plain"], lane["env"], cwd) is None


def test_a_ninja_head_by_path_that_is_not_the_copy_is_refused(lane: dict[str, Any]) -> None:
    refusal = wbe.appcontainer_ninja_refusal([str(lane["stock"]), "-C", "b"], lane["env"], lane["cwd"])
    _refused(refusal, "argv", "run bare 'ninja'")


@pytest.mark.parametrize(
    ("body", "phrase"),
    [(OLD, "found 1 time(s)"), (OLD + b"\x00" + OLD, "found 2 time(s)"), (b"none", "found 0")],
)
def test_a_stock_or_unpatchable_ninja_first_on_path_is_refused(
    tmp_path: Path, body: bytes, phrase: str
) -> None:
    tools = tmp_path / "tools"
    _fake_ninja(tools, body)
    for argv in (["ninja", "-C", "b"], ["cmake", "-S", "s", "-B", "b", "-G", "Ninja"]):
        refusal = wbe.appcontainer_ninja_refusal(argv, {"PATH": str(tools)}, tmp_path)
        _refused(refusal, "path", phrase, "put such a ninja first on PATH")


def test_no_ninja_on_path_is_refused_by_name(tmp_path: Path) -> None:
    refusal = wbe.appcontainer_ninja_refusal(["ninja", "-C", "b"], {"PATH": ""}, tmp_path)
    _refused(refusal, "path", "no ninja resolves on the row's PATH")


# ---------------------------------------------------------------------------
# the production lane (worker_workspace._run_appcontainer_validation)
# ---------------------------------------------------------------------------


class _Captured(Exception):
    def __init__(self, request: Any) -> None:
        super().__init__("captured")
        self.request = request


def _captured_launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> Any:
    if os.name != "nt":
        pytest.skip("not_windows: the AppContainer validation lane composes only on Windows")
    from aiworkhub import windows_appcontainer as wac
    from aiworkhub import worker_workspace

    def capture(request: Any) -> Any:
        raise _Captured(request)

    monkeypatch.setattr(wac, "launch_appcontainer", capture)
    request = canary._request(tmp_path)
    tools = tmp_path / "tools"
    _fake_ninja(tools)
    key = next((name for name in request.env if name.upper() == "PATH"), "PATH")
    request.env[key] = f"{tools}{os.pathsep}{request.env.get(key, '')}"
    with pytest.raises(_Captured) as excinfo:
        worker_workspace._run_appcontainer_validation(
            [*argv[:-1], argv[-1].replace("<home>", str(request.home))],
            workspace=request.workspace, adapter_id="claude_cli", cwd=request.worktree,
            env=dict(request.env), timeout_seconds=60,
        )
    return request, excinfo.value.request


def _path_of(environment: dict[str, str]) -> str:
    return next((value for key, value in environment.items() if key.upper() == "PATH"), "")


def test_the_lane_launches_a_ninja_row_with_the_copy_first_and_granted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = ["cmake", "-S", ".", "-G", "Ninja", "-B", "<home>"]
    request, launched = _captured_launch(tmp_path, monkeypatch, argv)
    root = wbe.ninja_local_copy_root(request.repo)
    first = _path_of(launched.environment).split(os.pathsep)[0]
    assert wbe._under(first, root), first
    copy = Path(first) / "ninja.exe"
    assert wbe.ninja_pipe_state(copy.read_bytes()) == (wbe.NINJA_PIPE_LOCAL, 0)
    grants = [(g.path, g.access, g.persistent) for g in launched.filesystem_grants]
    assert (first, "read_execute", True) in grants
    assert launched.argv[-len(argv):][:-1] == argv[:-1]  # argv untouched (trampoline ahead)


def test_the_lane_leaves_a_non_ninja_row_exactly_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = ["cmake", "-S", ".", "-G", "NMake Makefiles", "-B", "<home>"]
    request, launched = _captured_launch(tmp_path, monkeypatch, argv)
    root = wbe.ninja_local_copy_root(request.repo)
    assert not root.exists()
    assert not any(wbe._under(entry, root) for entry in _path_of(launched.environment).split(os.pathsep) if entry)
    assert not any(wbe._under(g.path, root) for g in launched.filesystem_grants)


# ---------------------------------------------------------------------------
# live: configure, cmake --build and a bare ninja inside the AppContainer
# ---------------------------------------------------------------------------

_SEES_SOURCE = (
    "import os, sys\n"
    "path = sys.argv[1]\n"
    "print('isdir', os.path.isdir(path))\n"
    "print('listdir', sorted(os.listdir(path)) if os.path.isdir(path) else None)\n"
)


def test_live_cmake_ninja_configure_build_and_bare_ninja_run_inside_the_appcontainer(
    short_root: Path,  # noqa: F811  (the canary's fixture)
) -> None:
    tools = canary._require_live("cmake", "ninja")
    installed = Path(tools["ninja"])
    data = installed.read_bytes()
    state, count = wbe.ninja_pipe_state(data)
    if state == wbe.NINJA_PIPE_GLOBAL:
        pytest.skip(f"ninja_pipe_format_not_unique: found {count} time(s) in {installed}")
    digest_before = hashlib.sha256(data).hexdigest()
    request = canary._request(short_root)
    # The host stage points LOCALAPPDATA below its own HOME; CreateProcess maps the
    # child's TEMP to %LOCALAPPDATA%\Packages\<moniker>\AC\Temp, which exists only in
    # the token's real profile, so cl.exe dies with D8050. Production never forwards it.
    request.env["LOCALAPPDATA"] = os.path.join(wac._token_profile_directory(), "AppData", "Local")
    row_env = {**request.env, **wbe.build_tool_env(request.env, appcontainer=True)}
    compiler = shutil.which("cl", path=_path_of(row_env))
    if not compiler:
        pytest.skip("toolchain_absent:cl (no startable compiler for the live Ninja build)")
    cl = os.path.realpath(compiler)
    # The project, exactly as the canary's _build_c_and_cxx makes it, before configure.
    source = request.worktree / "n"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(canary._CMAKE_LISTS, encoding="utf-8")
    (source / "main.c").write_text(canary._C_SOURCE, encoding="utf-8")
    (source / "main.cpp").write_text(canary._CXX_SOURCE, encoding="utf-8")
    assert (source / "CMakeLists.txt").is_file(), canary._evidence(request)
    # Never asserted: what the container itself sees of the source dir, so a
    # failed configure's evidence says whether the container can read it.
    canary._step(
        request,
        "probe_container_sees_source",
        [sys.executable, "-c", _SEES_SOURCE, str(source)],
        request.worktree,
    )
    # The output dir outside the worktree, under the request home (canary line 877);
    # cmake -B creates it.
    build = request.home / "o" / "n"
    configured = canary._step(
        request,
        "configure",
        [
            tools["cmake"], "-S", str(source), "-B", str(build), "-G", "Ninja",
            f"-DCMAKE_C_COMPILER={cl}", f"-DCMAKE_CXX_COMPILER={cl}",
        ],
        request.worktree,
    )
    _assert_container_ok(request, configured)
    assert (build / "CMakeCache.txt").is_file(), canary._evidence(request)
    built = canary._step(request, "build", [tools["cmake"], "--build", str(build)], request.worktree)
    _assert_container_ok(request, built)
    for name in ("c_probe.exe", "cxx_probe.exe"):
        assert (build / name).is_file(), canary._evidence(request)
    # A changed source makes the bare ninja run a real compile edge (its pipe).
    (source / "main.c").write_text(
        canary._C_SOURCE + "\n/* nf03064: rebuilt by a bare ninja */\n", encoding="utf-8"
    )
    # ``-C`` keeps it a build-output row (the lane grants a write only to such a
    # row's dir); cwd is the build dir itself.
    bare = canary._step(request, "bare_ninja", ["ninja", "-C", str(build)], build)
    _assert_container_ok(request, bare)
    copies = sorted(wbe.ninja_local_copy_root(request.repo).iterdir())
    if state == wbe.NINJA_PIPE_LOCAL:
        assert copies == [], canary._evidence(request)  # used as installed
    else:
        assert len(copies) == 1, canary._evidence(request)  # once, reused by every row
        assert sorted(p.name for p in copies[0].iterdir()) == ["ninja.exe"]
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == digest_before


def _assert_container_ok(request: Any, record: dict[str, Any]) -> None:
    assert record.get("returncode") == 0, canary._evidence(request)
    assert record.get("sandbox_rung") != "restricted_token", canary._evidence(request)
    output = f"{record.get('stdout_tail')}\n{record.get('stderr_tail')}".casefold()
    assert "createnamedpipe" not in output, canary._evidence(request)
