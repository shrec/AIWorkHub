r"""NF-2026-03087: node, npm and npx rows run a LOCAL-pipe copy of node.

libuv names every pipe it creates from the one string ``\\?\pipe\uv\%llu-%lu``
in node.exe; an AppContainer may only create ``\\.\pipe\LOCAL\*`` names and
libuv retries the ACCESS_DENIED forever.  The lane now runs a node, npm or npx
row with a copy of that node in which the string is a same-length NUL-padded
LOCAL name, plus a ``--require``-d preload that lets realpath fall back where a
container refuses it.  These tests pin the copy (content-addressed under
``.aiworkhub/runtime/node-local-pipe``, written once and atomically, the source
never modified, remembered per process), the lane composition (copy first on
PATH and as the node that runs, NODE_OPTIONS kept and extended, one grant,
non-node rows untouched), node's own test isolation when the copy is used, the
preload on real node, and a live AppContainer ``node --test`` row whose files
start piped children.  The live test skips by name off Windows, inside an
AppContainer, or without node.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import test_appcontainer_native_build_canary_nf02670 as canary
from conftest import wall_clock_scale
from test_appcontainer_native_build_canary_nf02670 import short_root  # noqa: F401  (fixture)

from aiworkhub import windows_appcontainer as wac, windows_build_env as wbe
from aiworkhub import worker_workspace_appcontainer_node as wwan

OLD = rb"\\?\pipe\uv\%llu-%lu"
NEW = rb"\\.\pipe\LOCAL\%llx"
PRESERVE = ("--preserve-symlinks", "--preserve-symlinks-main")


def _fake_node(directory: Path, body: bytes = OLD, name: str = "node.exe") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_bytes(b"MZ\x90\x00" + b"\x00" * 60 + body + b"\x00node-tail\x00")
    return path


def _copy_dir(repo: Path, source: Path) -> Path:
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    return repo.resolve() / ".aiworkhub" / "runtime" / "node-local-pipe" / digest


def _no_partials(directory: Path) -> bool:
    return not any(path.name.endswith(".partial") for path in directory.iterdir())


@pytest.fixture(autouse=True)
def _fresh_copy_cache() -> Any:
    wbe._NODE_COPY_CACHE.clear()
    yield
    wbe._NODE_COPY_CACHE.clear()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """A synthetic node.exe cannot answer ``--version``: the gate is stubbed to pass."""
    monkeypatch.setattr(wbe, "_node_copy_answers", lambda source, copy: True)


# ---------------------------------------------------------------------------
# the copy (windows_build_env.local_pipe_node)
# ---------------------------------------------------------------------------


def test_the_measured_strings_are_the_module_constants() -> None:
    assert wbe.NODE_GLOBAL_PIPE_FORMAT == OLD
    assert wbe.NODE_LOCAL_PIPE_FORMAT == NEW
    assert len(NEW) < len(OLD)
    assert wbe._MAX_NODE_BYTES == 256 << 20


def test_a_patchable_node_is_copied_under_runtime_keyed_by_its_digest(
    tmp_path: Path, repo: Path
) -> None:
    source = _fake_node(tmp_path / "tools")
    original = source.read_bytes()
    copy = wbe.local_pipe_node(source, repo)
    directory = _copy_dir(repo, source)
    assert copy == directory / "node.exe"
    assert directory.parent == wbe.node_local_copy_root(repo)
    data = copy.read_bytes()
    assert len(data) == len(original)
    assert data == original.replace(OLD, NEW.ljust(len(OLD), b"\0"))
    assert OLD not in data and data.count(NEW) == 1
    assert source.read_bytes() == original  # the installed node is only read
    assert sorted(path.name for path in directory.iterdir()) == ["node.exe"]


def test_an_existing_copy_is_reused_untouched(tmp_path: Path, repo: Path) -> None:
    source = _fake_node(tmp_path / "tools")
    first = wbe.local_pipe_node(source, repo)
    assert first is not None
    before = os.stat(first)
    wbe._NODE_COPY_CACHE.clear()  # the on-disk check, not the process cache
    assert wbe.local_pipe_node(source, repo) == first
    after = os.stat(first)
    assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
        before.st_ino, before.st_mtime_ns, before.st_size
    )
    assert _no_partials(first.parent)


def test_a_repeated_row_does_not_read_the_source_again(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _fake_node(tmp_path / "tools")
    first = wbe.local_pipe_node(source, repo)
    assert first is not None
    reads: list[Path] = []
    real = wbe._bounded_bytes

    def counting(path: Any, limit: int | None = None) -> bytes | None:
        reads.append(Path(path))
        return real(path, limit)

    monkeypatch.setattr(wbe, "_bounded_bytes", counting)
    hits = wbe.node_local_copy_cache_info()["hits"]
    assert wbe.local_pipe_node(source, repo) == first
    assert reads == []
    info = wbe.node_local_copy_cache_info()
    assert info["hits"] == hits + 1 and 1 <= info["entries"] <= wbe._NODE_COPY_CACHE_MAX_ENTRIES


def test_a_wrong_copy_is_replaced_atomically_from_a_temp_in_the_same_dir(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _fake_node(tmp_path / "tools")
    copy = wbe.local_pipe_node(source, repo)
    assert copy is not None
    good = copy.read_bytes()
    copy.write_bytes(b"truncated")  # size changed: the remembered copy is stale
    real_replace = os.replace
    moves: list[tuple[Path, Path]] = []

    def recording_replace(src: Any, dst: Any) -> None:
        moves.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(wbe.os, "replace", recording_replace)
    assert wbe.local_pipe_node(source, repo) == copy
    monkeypatch.undo()
    assert copy.read_bytes() == good
    assert len(moves) == 1
    temp, target = moves[0]
    assert target == copy and temp.parent == copy.parent
    assert temp.name.endswith(".partial") and not temp.exists()
    assert _no_partials(copy.parent)


@pytest.mark.parametrize("body", [b"no pipe here", OLD + b"\x00" + OLD])
def test_a_format_not_found_exactly_once_yields_nothing(
    tmp_path: Path, repo: Path, body: bytes
) -> None:
    source = _fake_node(tmp_path / "tools", body)
    assert wbe.local_pipe_node(source, repo) is None
    assert not wbe.node_local_copy_root(repo).exists()


def test_an_unpatchable_node_is_not_read_again_by_a_repeated_row(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Item 5 keeps today's path for such a node, so it must stay cheap per row."""
    source = _fake_node(tmp_path / "tools", b"no pipe here")
    assert wbe.local_pipe_node(source, repo) is None
    reads: list[Path] = []
    real = wbe._bounded_bytes

    def counting(path: Any, limit: int | None = None) -> bytes | None:
        reads.append(Path(path))
        return real(path, limit)

    monkeypatch.setattr(wbe, "_bounded_bytes", counting)
    assert wbe.local_pipe_node(source, repo) is None
    assert reads == []
    assert not wbe.node_local_copy_root(repo).exists()


def test_an_oversized_node_yields_nothing(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _fake_node(tmp_path / "tools")
    monkeypatch.setattr(wbe, "_MAX_NODE_BYTES", source.stat().st_size - 1)
    assert wbe.local_pipe_node(source, repo) is None
    assert not wbe.node_local_copy_root(repo).exists()


def test_an_unreadable_node_yields_nothing(tmp_path: Path, repo: Path) -> None:
    assert wbe.local_pipe_node(tmp_path / "missing" / "node.exe", repo) is None
    assert not wbe.node_local_copy_root(repo).exists()


# ---------------------------------------------------------------------------
# the lane composition (windows_build_env.appcontainer_node_lane)
# ---------------------------------------------------------------------------


def _expected_options(existing: str, preload: Path) -> str:
    return " ".join(
        part for part in (existing, f'--require "{preload.as_posix()}"', *PRESERVE) if part
    )


@pytest.mark.usefixtures("answers")
def test_a_node_row_runs_the_copy_first_on_path_with_the_preload(
    tmp_path: Path, repo: Path
) -> None:
    tools = tmp_path / "tools"
    source = _fake_node(tools)
    env = {
        "Path": f"{tools}{os.pathsep}{tmp_path / 'other'}",
        "NODE_OPTIONS": "--max-old-space-size=4096",
        "KEEP": "1",
    }
    argv = ["node", "--test", "a.mjs"]
    frozen = list(argv)
    lane_env, launched, directory = wbe.appcontainer_node_lane(argv, env, tmp_path, repo=repo)
    copy_dir = _copy_dir(repo, source)
    assert directory == str(copy_dir)
    assert launched == [str(copy_dir / "node.exe"), "--test", "a.mjs"]
    assert argv == frozen
    assert set(lane_env) == {"Path", "NODE_OPTIONS", "KEEP"}
    assert lane_env["Path"] == f"{directory}{os.pathsep}{env['Path']}"
    preload = copy_dir / "realpath.cjs"
    assert preload.read_text(encoding="utf-8") == wbe._NODE_REALPATH_PRELOAD
    assert lane_env["NODE_OPTIONS"] == _expected_options("--max-old-space-size=4096", preload)
    assert sorted(path.name for path in copy_dir.iterdir()) == ["node.exe", "realpath.cjs"]
    # Again on its own output: one --require, the same dir, argv[0] stays the copy's.
    again_env, again_argv, same = wbe.appcontainer_node_lane(
        ["node", "--test", "a.mjs"], lane_env, tmp_path, repo=repo
    )
    assert same == directory and again_argv == launched
    assert again_env["NODE_OPTIONS"] == lane_env["NODE_OPTIONS"]
    assert again_env["Path"] == lane_env["Path"]


@pytest.mark.usefixtures("answers")
def test_a_node_head_by_path_is_replaced_by_its_copy(tmp_path: Path, repo: Path) -> None:
    source = _fake_node(tmp_path / "install")
    _lane_env, launched, directory = wbe.appcontainer_node_lane(
        [str(source), "-e", "1"], {"PATH": ""}, tmp_path, repo=repo
    )
    assert directory == str(_copy_dir(repo, source))
    assert launched == [str(Path(directory) / "node.exe"), "-e", "1"]


def _npm_install(directory: Path) -> Path:
    node = _fake_node(directory)
    bin_dir = directory / "node_modules" / "npm" / "bin"
    bin_dir.mkdir(parents=True)
    for kind in ("npm", "npx"):
        (directory / f"{kind}.cmd").write_text("@echo off\n", encoding="utf-8")
        (bin_dir / f"{kind}-cli.js").write_text("// cli\n", encoding="utf-8")
    return node


@pytest.mark.usefixtures("answers")
@pytest.mark.parametrize("head", ["npm", "npx", "npm.cmd"])
def test_an_npm_or_npx_row_runs_its_cli_with_the_copy_of_the_adjacent_node(
    tmp_path: Path, repo: Path, head: str
) -> None:
    install = tmp_path / "nodejs"
    node = _npm_install(install)
    _fake_node(tmp_path / "elsewhere")  # a different node later on PATH is not the one npm runs
    env = {"PATH": f"{install}{os.pathsep}{tmp_path / 'elsewhere'}"}
    lane_env, launched, directory = wbe.appcontainer_node_lane(
        [head, "test"], env, tmp_path, repo=repo
    )
    kind = head.split(".")[0]
    cli = Path(os.path.realpath(install)) / "node_modules" / "npm" / "bin" / f"{kind}-cli.js"
    assert directory == str(_copy_dir(repo, node))
    assert launched == [str(Path(directory) / "node.exe"), str(cli), "test"]
    assert lane_env["PATH"].split(os.pathsep)[0] == directory
    assert '--require "' in lane_env["NODE_OPTIONS"]


@pytest.mark.usefixtures("answers")
@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-m", "pytest", "-k", "node"],
        ["cmake", "-S", "s", "-B", "b", "-G", "Ninja"],
        ["ninja", "-C", "b"],
        ["node-gyp", "rebuild"],
        [],
    ],
)
def test_rows_that_are_not_node_keep_their_env_and_argv_and_get_no_grant(
    tmp_path: Path, repo: Path, argv: list[str]
) -> None:
    tools = tmp_path / "tools"
    _fake_node(tools)
    env = {"PATH": str(tools), "NODE_OPTIONS": "--x", "CMAKE_GENERATOR": "Ninja"}
    frozen = dict(env)
    lane_env, launched, directory = wbe.appcontainer_node_lane(argv, env, tmp_path, repo=repo)
    assert lane_env is env and env == frozen
    assert launched == argv and directory is None
    assert not wbe.node_local_copy_root(repo).exists()


@pytest.mark.parametrize(
    "versions",
    [{"source": "v22.16.0", "copy": "v22.15.0"}, {"source": "", "copy": ""},
     {"source": "v22.16.0", "copy": ""}],
)
def test_a_copy_that_does_not_answer_the_sources_version_changes_nothing(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, versions: dict[str, str]
) -> None:
    tools = tmp_path / "tools"
    source = _fake_node(tools)
    copy_exe = str(_copy_dir(repo, source) / "node.exe")

    def probe(executable: str) -> str:
        return versions["copy"] if executable == copy_exe else versions["source"]

    monkeypatch.setattr(wbe, "_appcontainer_node_version", probe)
    env = {"PATH": str(tools)}
    lane_env, launched, directory = wbe.appcontainer_node_lane(
        ["node", "x.js"], env, tmp_path, repo=repo
    )
    assert lane_env is env and launched == ["node", "x.js"] and directory is None


def test_a_copy_answering_the_same_version_is_used(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = tmp_path / "tools"
    _fake_node(tools)
    monkeypatch.setattr(wbe, "_appcontainer_node_version", lambda executable: "v24.1.0")
    _env, launched, directory = wbe.appcontainer_node_lane(
        ["node", "x.js"], {"PATH": str(tools)}, tmp_path, repo=repo
    )
    assert directory is not None and launched[0] == str(Path(directory) / "node.exe")


@pytest.mark.usefixtures("answers")
def test_an_unpatchable_node_changes_nothing(tmp_path: Path, repo: Path) -> None:
    tools = tmp_path / "tools"
    _fake_node(tools, b"no pipe here")
    env = {"PATH": str(tools)}
    lane_env, launched, directory = wbe.appcontainer_node_lane(
        ["node", "--test", "a.mjs", "b.mjs"], env, tmp_path, repo=repo
    )
    assert lane_env is env and launched == ["node", "--test", "a.mjs", "b.mjs"]
    assert directory is None


# ---------------------------------------------------------------------------
# the production lane (worker_workspace._run_appcontainer_validation)
# ---------------------------------------------------------------------------


class _Captured(Exception):
    def __init__(self, request: Any) -> None:
        super().__init__("captured")
        self.request = request


def _path_of(environment: dict[str, str]) -> str:
    return next((value for key, value in environment.items() if key.upper() == "PATH"), "")


def _captured_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], body: bytes = OLD
) -> tuple[Any, Any]:
    if os.name != "nt":
        pytest.skip("not_windows: the AppContainer validation lane composes only on Windows")
    from aiworkhub import worker_workspace

    def capture(request: Any) -> Any:
        raise _Captured(request)

    monkeypatch.setattr(wac, "launch_appcontainer", capture)
    request = canary._request(tmp_path)
    tools = tmp_path / "tools"
    _fake_node(tools, body)
    key = next((name for name in request.env if name.upper() == "PATH"), "PATH")
    request.env[key] = f"{tools}{os.pathsep}{request.env.get(key, '')}"
    with pytest.raises(_Captured) as excinfo:
        worker_workspace._run_appcontainer_validation(
            list(argv), workspace=request.workspace, adapter_id="claude_cli",
            cwd=request.worktree, env=dict(request.env), timeout_seconds=60,
        )
    return request, excinfo.value.request


@pytest.mark.usefixtures("answers")
def test_with_the_copy_node_test_is_launched_once_with_node_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import worker_workspace

    probed: list[str] = []
    monkeypatch.setattr(
        worker_workspace, "_appcontainer_node_version",
        lambda executable: probed.append(executable) or "v24.1.0",
    )
    argv = ["node", "--test", "a.mjs", "b.mjs"]
    request, launched = _captured_launch(tmp_path, monkeypatch, argv)
    root = wbe.node_local_copy_root(request.repo)
    first = _path_of(launched.environment).split(os.pathsep)[0]
    assert wbe._under(first, root), first
    copy = str(Path(first) / "node.exe")
    expected = [copy, *PRESERVE, "--test", "a.mjs", "b.mjs"]
    assert list(launched.argv[-len(expected):]) == expected
    assert not any("isolation" in str(part) for part in launched.argv)
    assert probed == []  # no isolation decision is needed with the copy
    grants = [(g.path, g.access, g.persistent) for g in launched.filesystem_grants]
    assert grants.count((first, "read_execute", True)) == 1
    options = launched.environment["NODE_OPTIONS"]
    assert f'--require "{(Path(first) / "realpath.cjs").as_posix()}"' in options


def test_without_the_copy_the_argv_and_fan_out_are_todays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import worker_workspace

    version = "v24.1.0"
    monkeypatch.setattr(worker_workspace, "_appcontainer_node_version", lambda executable: version)
    argv = ["node", "--test", "a.mjs", "b.mjs"]
    request, launched = _captured_launch(tmp_path, monkeypatch, argv, body=b"no pipe here")
    per_file = wwan._appcontainer_node_per_file_argvs(argv, version)
    assert per_file is not None and len(per_file) == 2
    expected = wwan._appcontainer_node_validation_argv(per_file[0], version)
    assert "--test-isolation=none" in expected and expected[0] == "node"
    assert list(launched.argv[-len(expected):]) == expected  # the first of one launch per file
    root = wbe.node_local_copy_root(request.repo)
    assert not any(wbe._under(g.path, root) for g in launched.filesystem_grants)


@pytest.mark.parametrize("head", ["node", "npm"])
@pytest.mark.parametrize("place", ["worktree", "home"])
def test_a_node_the_request_can_write_is_never_copied_or_run_on_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, place: str
) -> None:
    """The candidate's own node.exe starts only inside the container."""
    if os.name != "nt":
        pytest.skip("not_windows: the AppContainer validation lane composes only on Windows")
    from aiworkhub import worker_workspace

    probed: list[str] = []
    for module in (wbe, worker_workspace):
        monkeypatch.setattr(
            module, "_appcontainer_node_version",
            lambda executable: probed.append(executable) or "v24.1.0",
        )

    def capture(request: Any) -> Any:
        raise _Captured(request)

    monkeypatch.setattr(wac, "launch_appcontainer", capture)
    # The worktree root an operator may move out of <repo>/.aiworkhub.
    request = canary._request(tmp_path / "repo")
    moved = tmp_path / "moved" / "r"
    shutil.move(str(request.worktree.parent), str(moved))
    request.workspace.path, request.workspace.home = moved / "worktree", moved / "home"
    planted = _npm_install(moved / place / "tools")
    argv = [str(planted if head == "node" else planted.with_name("npm.cmd")), "--test", "a.mjs"]
    env = {k: v for k, v in request.env.items() if not v.startswith(str(request.home))}
    env.update(dict.fromkeys(("HOME", "USERPROFILE"), str(moved / "home")))
    env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(moved / "home" / "t")))
    with pytest.raises(_Captured) as excinfo:
        worker_workspace._run_appcontainer_validation(
            argv, workspace=request.workspace, adapter_id="claude_cli",
            cwd=request.workspace.path, env=env, timeout_seconds=60,
        )
    assert probed == []
    assert not wbe.node_local_copy_root(request.repo).exists()
    assert argv[0] in [str(part) for part in excinfo.value.request.argv]


def test_a_short_or_linked_name_of_a_request_path_is_still_the_requests(tmp_path: Path) -> None:
    owned = _fake_node(tmp_path / "repo" / ".aiworkhub" / "temp")
    assert wbe.request_owned_path(owned, tmp_path / "repo")
    assert wbe.request_owned_path(owned.parent / ".." / "temp" / "node.exe", tmp_path / "repo")
    assert not wbe.request_owned_path(_fake_node(tmp_path / "tools"), tmp_path / "repo")
    link = tmp_path / "tools" / "link"
    try:
        link.symlink_to(owned.parent, target_is_directory=True)
    except OSError:
        return  # no symlink privilege on this host: the lexical cases above stand
    assert wbe.request_owned_path(link / "node.exe", tmp_path / "repo")


# ---------------------------------------------------------------------------
# the realpath preload, on real node (any host)
# ---------------------------------------------------------------------------

# Replaces the five functions with ones that fail with NF03087_CODE for a path
# whose basename starts with ``nf03087-``, before the preload wraps them; the
# ESM view is synced too, so an ES module sees the stub unless the preload runs.
_STUB = r"""'use strict';
const fs = require('fs');
const path = require('path');
const code = process.env.NF03087_CODE;
const hit = (p) => path.basename(String(p)).startsWith('nf03087-');
const fail = () => { const e = new Error(code + ': stub'); e.code = code; return e; };
const sync = (orig) => function (p, o) { if (hit(p)) throw fail(); return orig.call(this, p, o); };
const cb = (orig) => function (p, o, c) {
  if (typeof o === 'function') { c = o; o = undefined; }
  if (hit(p)) { process.nextTick(c, fail()); return; }
  return orig.call(this, p, o, c);
};
const s = sync(fs.realpathSync); s.native = sync(fs.realpathSync.native); fs.realpathSync = s;
const a = cb(fs.realpath); a.native = cb(fs.realpath.native); fs.realpath = a;
const pr = fs.promises.realpath;
fs.promises.realpath = async function (p, o) { if (hit(p)) throw fail(); return pr.call(this, p, o); };
require('module').syncBuiltinESMExports();
"""

_CHECK = r"""'use strict';
const fs = require('fs');
const [existing, missing] = process.argv.slice(2);
const results = {};
const attempt = async (name, fn) => {
  try { results[name] = { ok: await fn() }; } catch (e) { results[name] = { code: e.code }; }
};
const viaCallback = (f, p) => new Promise((res, rej) => f(p, (e, r) => (e ? rej(e) : res(r))));
(async () => {
  for (const [label, p] of [['existing', existing], ['missing', missing]]) {
    await attempt(label + ':realpathSync', () => fs.realpathSync(p));
    await attempt(label + ':realpathSync.native', () => fs.realpathSync.native(p));
    await attempt(label + ':realpath', () => viaCallback(fs.realpath, p));
    await attempt(label + ':realpath.native', () => viaCallback(fs.realpath.native, p));
    await attempt(label + ':promises.realpath', () => fs.promises.realpath(p));
  }
  process.stdout.write(JSON.stringify(results));
})();
"""

_ESM = r"""import { realpathSync } from 'node:fs';
import { realpath } from 'node:fs/promises';
const p = process.argv[2];
process.stdout.write(JSON.stringify([realpathSync(p), realpathSync.native(p), await realpath(p)]));
"""

_FUNCTIONS = (
    "realpathSync", "realpathSync.native", "realpath", "realpath.native", "promises.realpath",
)


@pytest.fixture
def node_preload(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("toolchain_absent:node (the preload test runs real node)")
    preload = wbe._node_realpath_preload(tmp_path / "copy")
    assert preload is not None and preload.name == "realpath.cjs"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name, text in (("stub.cjs", _STUB), ("check.cjs", _CHECK), ("main.mjs", _ESM)):
        (scripts / name).write_text(text, encoding="utf-8")
    existing = tmp_path / "nf03087-exists.txt"
    existing.write_text("x", encoding="utf-8")
    return {
        "node": node, "preload": preload, "scripts": scripts,
        "existing": str(existing), "missing": str(tmp_path / "nf03087-missing.txt"),
    }


def _run_node(fixture: dict[str, Any], code: str, script: str, *args: str,
              preload: bool = True) -> subprocess.CompletedProcess[str]:
    # The preserve-symlinks flags the lane always gives node: without them the
    # CJS loader realpaths every --require (EPERM lstat of the drive root when
    # this suite itself runs inside an AppContainer).
    requires = [*PRESERVE, "--require", str(fixture["scripts"] / "stub.cjs")]
    if preload:
        requires += ["--require", str(fixture["preload"])]
    env = {key: value for key, value in os.environ.items() if key.upper() != "NODE_OPTIONS"}
    env["NF03087_CODE"] = code
    return subprocess.run(
        [fixture["node"], *requires, str(fixture["scripts"] / script), *args],
        capture_output=True, text=True, timeout=60, check=False, env=env,
    )


@pytest.mark.parametrize("code", ["EPERM", "EACCES"])
def test_the_preload_answers_path_resolve_for_a_denied_existing_path(
    node_preload: dict[str, Any], code: str
) -> None:
    done = _run_node(node_preload, code, "check.cjs", node_preload["existing"],
                     node_preload["missing"])
    assert done.returncode == 0, done.stderr
    results = json.loads(done.stdout)
    for name in _FUNCTIONS:
        assert results[f"existing:{name}"] == {"ok": os.path.normpath(node_preload["existing"])}, name
        # NF-2026-03115: a refused path that is absent answers the ENOENT access reports.
        assert results[f"missing:{name}"] == {"code": "ENOENT"}, name


def test_the_preload_rethrows_enoent(node_preload: dict[str, Any]) -> None:
    done = _run_node(node_preload, "ENOENT", "check.cjs", node_preload["existing"],
                     node_preload["missing"])
    assert done.returncode == 0, done.stderr
    results = json.loads(done.stdout)
    for name in _FUNCTIONS:
        assert results[f"existing:{name}"] == {"code": "ENOENT"}, name


def test_the_stub_really_fails_without_the_preload(node_preload: dict[str, Any]) -> None:
    done = _run_node(node_preload, "EPERM", "check.cjs", node_preload["existing"],
                     node_preload["missing"], preload=False)
    assert done.returncode == 0, done.stderr
    results = json.loads(done.stdout)
    assert all(results[f"existing:{name}"] == {"code": "EPERM"} for name in _FUNCTIONS)


def test_the_preload_reaches_an_es_module_importing_realpath_sync(
    node_preload: dict[str, Any]
) -> None:
    done = _run_node(node_preload, "EPERM", "main.mjs", node_preload["existing"])
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [os.path.normpath(node_preload["existing"])] * 3
    without = _run_node(node_preload, "EPERM", "main.mjs", node_preload["existing"],
                        preload=False)
    assert without.returncode != 0 and "EPERM" in without.stderr


# ---------------------------------------------------------------------------
# live: node --test with piped children inside the AppContainer
# ---------------------------------------------------------------------------

_CHILD_TEST = """import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';

test('a child with piped output finishes', () => {
  const out = execFileSync(process.execPath, ['-e', 'process.stdout.write("child-ok")'], {
    stdio: ['ignore', 'pipe', 'pipe'],
    timeout: 30000,
  });
  assert.equal(String(out), 'child-ok');
});
"""


@pytest.mark.wall_clock_bound
def test_live_node_test_with_piped_children_passes_inside_the_appcontainer(
    short_root: Path,  # noqa: F811  (the canary's fixture)
) -> None:
    from aiworkhub import worker_workspace

    tools = canary._require_live("node")
    installed = Path(tools["node"])
    count = installed.read_bytes().count(wbe.NODE_GLOBAL_PIPE_FORMAT)
    if count != 1:
        pytest.skip(f"node_pipe_format_not_unique: found {count} time(s) in {installed}")
    digest_before = hashlib.sha256(installed.read_bytes()).hexdigest()
    request = canary._request(short_root)
    # node looks for the nearest package.json upward: one in the host's home is unreadable here.
    (request.worktree / "package.json").write_text("{}\n", encoding="utf-8")
    for name in ("a.test.mjs", "b.test.mjs"):
        (request.worktree / name).write_text(_CHILD_TEST, encoding="utf-8")
    started = time.monotonic()
    completed = worker_workspace._run_appcontainer_validation(
        [str(installed), "--test", "a.test.mjs", "b.test.mjs"],
        workspace=request.workspace, adapter_id="claude_cli", cwd=request.worktree,
        env=dict(request.env), timeout_seconds=60,
    )
    elapsed = time.monotonic() - started
    evidence = (completed.returncode, completed.stdout[-4000:], completed.stderr[-4000:])
    assert completed.returncode == 0, evidence
    assert elapsed < 60 * wall_clock_scale(), evidence
    copies = sorted(wbe.node_local_copy_root(request.repo).iterdir())
    assert len(copies) == 1, evidence  # the row really ran the copy
    assert sorted(p.name for p in copies[0].iterdir()) == ["node.exe", "realpath.cjs"]
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == digest_before
