r"""NF-2026-03115: OpenCode and Kilo start inside a Windows AppContainer.

Bun lstat-walks every ancestor of the cwd from the drive root, which the
container refuses (EPERM lstat 'D:\'); config discovery stops only at ENOENT.
The host places a preload in the isolated home and names it in
BUN_INSPECT_PRELOAD (the compiled binary ignores BUN_OPTIONS).  The preload is
the shared node realpath preload (a refused absent path reports its ENOENT)
plus, for this family only, eight fs reads whose EPERM/EACCES on a path outside
the cwd and the home is reported as ENOENT.  The behaviour is proven on real
node with a stub that refuses, the launch environment on every backend, and the
installed OpenCode ``--version`` in a real AppContainer (skipped by name when it
cannot run).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import test_appcontainer_native_build_canary_nf02670 as canary
import test_node_local_pipe_nf03087 as nodepipe
from test_appcontainer_adapter_temp_nf02768 import _request_home
from test_appcontainer_native_build_canary_nf02670 import short_root  # noqa: F401  (fixture)

from aiworkhub import process_launcher, process_launcher_ext3, runtime_adapters
from aiworkhub import windows_build_env as wbe
from aiworkhub.worker_workspace import WorkspaceError

ENV = "BUN_INSPECT_PRELOAD"
FAMILY = (runtime_adapters.OPENCODE_CLI_ADAPTER, runtime_adapters.GROK_KILO_ADAPTER)
NAMES = ("access", "lstat", "stat", "open", "opendir", "readdir", "readFile", "readlink")
FLAVORS = ("sync", "callback", "promise")


# ---------------------------------------------------------------------------
# the text: one shared realpath part, one family block
# ---------------------------------------------------------------------------


def test_the_family_preload_is_the_shared_text_with_the_block_before_its_last_line() -> None:
    node, family = wbe._NODE_REALPATH_PRELOAD, wbe.OPENCODE_APPCONTAINER_PRELOAD
    tail = "require('module').syncBuiltinESMExports();\n"
    assert node.endswith(tail) and family.endswith(tail)
    assert family.startswith(node.removesuffix(tail))
    block = family[len(node) - len(tail) : -len(tail)]
    assert block.startswith("const os = require('os');")
    assert "function absent(" in block and "readlink" in block
    assert "absent(" not in node and "os.homedir" not in node  # node rows: realpath only
    assert "function fallback" not in node and "function settle(" in node


# ---------------------------------------------------------------------------
# the realpath part, both preloads, on real node
# ---------------------------------------------------------------------------


@pytest.fixture(params=["node", "family"])
def realpath_fixture(request: pytest.FixtureRequest, tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("toolchain_absent:node (the preload test runs real node)")
    text = (
        wbe._NODE_REALPATH_PRELOAD if request.param == "node" else wbe.OPENCODE_APPCONTAINER_PRELOAD
    )
    preload = wbe._place_host_file(tmp_path / "copy", "preload.cjs", text.encode("utf-8"), 1 << 16)
    assert preload is not None
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name, body in (
        ("stub.cjs", nodepipe._STUB), ("check.cjs", nodepipe._CHECK), ("main.mjs", nodepipe._ESM)
    ):
        (scripts / name).write_text(body, encoding="utf-8")
    existing = tmp_path / "nf03087-exists.txt"
    existing.write_text("x", encoding="utf-8")
    return {
        "node": node, "preload": preload, "scripts": scripts,
        "existing": str(existing), "missing": str(tmp_path / "nf03087-missing.txt"),
    }


def _realpath_results(fixture: dict[str, Any], code: str) -> dict[str, Any]:
    done = nodepipe._run_node(
        fixture, code, "check.cjs", fixture["existing"], fixture["missing"]
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("code", ["EPERM", "EACCES"])
def test_a_refused_realpath_answers_resolve_when_it_exists_and_enoent_when_absent(
    realpath_fixture: dict[str, Any], code: str
) -> None:
    results = _realpath_results(realpath_fixture, code)
    for name in nodepipe._FUNCTIONS:  # sync, native, callback, promise
        assert results[f"existing:{name}"] == {
            "ok": os.path.normpath(realpath_fixture["existing"])
        }, name
        assert results[f"missing:{name}"] == {"code": "ENOENT"}, name


@pytest.mark.parametrize("code", ["ENOENT", "EIO", "EBUSY"])
def test_any_other_realpath_error_is_unchanged(
    realpath_fixture: dict[str, Any], code: str
) -> None:
    results = _realpath_results(realpath_fixture, code)
    for name in nodepipe._FUNCTIONS:
        assert results[f"existing:{name}"] == {"code": code}, name
        assert results[f"missing:{name}"] == {"code": code}, name


def test_an_es_module_still_sees_the_realpath_answer(realpath_fixture: dict[str, Any]) -> None:
    done = nodepipe._run_node(realpath_fixture, "EPERM", "main.mjs", realpath_fixture["existing"])
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [os.path.normpath(realpath_fixture["existing"])] * 3


# ---------------------------------------------------------------------------
# the family block, on real node
# ---------------------------------------------------------------------------

# Fails the named functions (sync, callback, promise) with NF03115_CODE for a
# path whose basename starts with ``nf03115-``, before the preload wraps them.
_STUB = r"""'use strict';
const fs = require('fs');
const path = require('path');
const code = process.env.NF03115_CODE;
const hit = (p) => typeof p !== 'number' && path.basename(String(p)).startsWith('nf03115-');
const fail = (name, p) => Object.assign(new Error(code + ': stub'), { code, syscall: name, path: String(p) });
for (const name of JSON.parse(process.env.NF03115_NAMES)) {
  const sync = fs[name + 'Sync'];
  const callback = fs[name];
  const promise = fs.promises[name];
  fs[name + 'Sync'] = function (p, ...rest) {
    if (hit(p)) throw fail(name, p);
    return sync.call(this, p, ...rest);
  };
  fs[name] = function (p, ...rest) {
    const done = rest[rest.length - 1];
    if (hit(p) && typeof done === 'function') { process.nextTick(done, fail(name, p)); return; }
    return callback.call(this, p, ...rest);
  };
  fs.promises[name] = async function (p, ...rest) {
    if (hit(p)) throw fail(name, p);
    return promise.call(this, p, ...rest);
  };
}
"""

_CHECK = r"""'use strict';
const fs = require('fs');
const targets = JSON.parse(process.argv[2]);
const names = JSON.parse(process.argv[3]);
const call = {
  sync: (name, p) => fs[name + 'Sync'](p),
  callback: (name, p) => new Promise((res, rej) => fs[name](p, (e, v) => (e ? rej(e) : res(v)))),
  promise: (name, p) => fs.promises[name](p),
};
(async () => {
  const results = {};
  for (const [label, p] of Object.entries(targets)) {
    for (const name of names) {
      for (const flavor of Object.keys(call)) {
        const key = `${label}:${name}:${flavor}`;
        try {
          const value = await call[flavor](name, p);
          results[key] = { ok: typeof value === 'string' || Buffer.isBuffer(value) ? String(value) : true };
        } catch (e) {
          results[key] = { code: e.code, errno: e.errno, syscall: e.syscall, path: e.path };
        }
      }
    }
  }
  process.stdout.write(JSON.stringify(results));
})();
"""


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Any]:
    node = shutil.which("node")
    if not node:
        pytest.skip("toolchain_absent:node (the preload test runs real node)")
    real = Path(os.path.realpath(tmp_path))
    places = {
        name: real / name for name in ("root", "home", "outside", "root-sibling", "copy", "scripts")
    }
    for directory in places.values():
        directory.mkdir()
    preload = wbe.opencode_appcontainer_preload(places["copy"])
    assert preload is not None and preload.name == wbe.OPENCODE_APPCONTAINER_PRELOAD_NAME
    for name, body in (("stub.cjs", _STUB), ("check.cjs", _CHECK)):
        (places["scripts"] / name).write_text(body, encoding="utf-8")
    (places["outside"] / "plain.txt").write_text("x", encoding="utf-8")
    return {"node": node, "preload": preload, **places}


def _run(
    layout: dict[str, Any], code: str, targets: dict[str, str], names: tuple[str, ...] = NAMES,
    *, preload: bool = True,
) -> dict[str, Any]:
    requires = [*nodepipe.PRESERVE, "--require", str(layout["scripts"] / "stub.cjs")]
    if preload:
        requires += ["--require", str(layout["preload"])]
    drop = {"NODE_OPTIONS", "HOME", "USERPROFILE"}
    env = {key: value for key, value in os.environ.items() if key.upper() not in drop}
    env.update(
        HOME=str(layout["home"]), USERPROFILE=str(layout["home"]),
        NF03115_CODE=code, NF03115_NAMES=json.dumps(names),
    )
    done = subprocess.run(
        [layout["node"], *requires, str(layout["scripts"] / "check.cjs"),
         json.dumps(targets), json.dumps(names)],
        capture_output=True, text=True, timeout=60, check=False, env=env, cwd=layout["root"],
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _targets(layout: dict[str, Any]) -> dict[str, str]:
    root, home = layout["root"], layout["home"]
    return {
        "outside": str(layout["outside"] / "nf03115-a"),
        "sibling": str(layout["root-sibling"] / "nf03115-a"),  # shares the cwd's name prefix
        "cwd": str(root / "nf03115-a"),
        "cwd_upper": str(root).upper() + os.sep + "nf03115-a",  # the prefix is case-insensitive
        "home": str(home / "nf03115-a"),
        "home_upper": str(home).upper() + os.sep + "nf03115-a",
    }


@pytest.mark.parametrize("code", ["EPERM", "EACCES"])
def test_a_refused_path_outside_the_cwd_and_home_is_absent_inside_either_it_stays_refused(
    layout: dict[str, Any], code: str
) -> None:
    targets = _targets(layout)
    results = _run(layout, code, targets)
    for label, path in targets.items():
        absent = label in {"outside", "sibling"}
        for name in NAMES:
            for flavor in FLAVORS:
                got = results[f"{label}:{name}:{flavor}"]
                where = f"{label} {name} {flavor}"
                if absent:
                    assert got == {
                        "code": "ENOENT", "errno": -4058, "syscall": name, "path": path
                    }, where
                else:
                    assert got["code"] == code and got["syscall"] == name, where


def test_the_stub_really_refuses_without_the_preload(layout: dict[str, Any]) -> None:
    results = _run(layout, "EPERM", _targets(layout), preload=False)
    assert all(got["code"] == "EPERM" for got in results.values())


@pytest.mark.parametrize("code", ["ENOENT", "EIO", "EBUSY", "EINVAL"])
def test_any_other_error_is_unchanged_even_outside(layout: dict[str, Any], code: str) -> None:
    targets = {"outside": _targets(layout)["outside"]}
    results = _run(layout, code, targets)
    assert all(got["code"] == code and got.get("errno") is None for got in results.values())


def test_success_values_and_real_errors_pass_through(layout: dict[str, Any]) -> None:
    plain = layout["outside"] / "plain.txt"
    targets = {"file": str(plain), "folder": str(layout["outside"]), "gone": str(plain) + ".gone"}
    names = ("access", "lstat", "stat", "readFile", "readdir", "readlink")
    with_preload = _run(layout, "EPERM", targets, names)
    without = _run(layout, "EPERM", targets, names, preload=False)
    assert with_preload == without
    assert with_preload["file:readFile:sync"] == {"ok": "x"}
    assert with_preload["file:readFile:promise"] == {"ok": "x"}
    assert with_preload["folder:access:callback"] == {"ok": True}
    assert with_preload["gone:stat:sync"]["code"] == "ENOENT"


# ---------------------------------------------------------------------------
# the launch environment
# ---------------------------------------------------------------------------


def _launch_env(
    tmp_path: Path, adapter: str, backend: str | None, name: str
) -> tuple[dict[str, str], Path]:
    repo = tmp_path / f"repo-{name}"
    repo.mkdir()
    home, _worktree = _request_home(repo, f"req-{name}")
    env = process_launcher.worker_launch_env(
        adapter, repo=repo, request_id=f"req-{name}", home=home, sandbox_backend=backend
    )
    return env, home.resolve()


def _preload_files(home: Path) -> list[Path]:
    return [path for path in home.rglob(wbe.OPENCODE_APPCONTAINER_PRELOAD_NAME) if path.is_file()]


@pytest.mark.parametrize("adapter", FAMILY)
def test_the_family_gets_the_preload_beneath_the_isolated_home(
    tmp_path: Path, adapter: str
) -> None:
    env, home = _launch_env(tmp_path, adapter, "windows_appcontainer", "family")
    path = Path(env[ENV])
    assert "\\" not in env[ENV] and path.is_absolute()
    assert path.is_file() and home in path.resolve().parents
    assert path.read_text(encoding="utf-8") == wbe.OPENCODE_APPCONTAINER_PRELOAD
    assert path.name == wbe.OPENCODE_APPCONTAINER_PRELOAD_NAME
    assert "BUN_OPTIONS" not in env


@pytest.mark.parametrize(
    ("adapter", "backend"),
    [
        ("claude_cli", "windows_appcontainer"),
        (runtime_adapters.OPENCODE_CLI_ADAPTER, None),
        (runtime_adapters.OPENCODE_CLI_ADAPTER, "landlock"),
        (runtime_adapters.GROK_KILO_ADAPTER, "bubblewrap"),
    ],
)
def test_other_adapters_and_backends_have_no_variable_and_no_file(
    tmp_path: Path, adapter: str, backend: str | None
) -> None:
    env, home = _launch_env(tmp_path, adapter, backend, "other")
    assert ENV not in env
    assert _preload_files(home) == []


def test_the_placed_file_is_reused_and_a_file_that_cannot_be_placed_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    first = process_launcher_ext3.appcontainer_xdg_env(FAMILY[0], home)[ENV]
    before = os.stat(first)
    assert process_launcher_ext3.appcontainer_xdg_env(FAMILY[1], home)[ENV] == first
    after = os.stat(first)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    monkeypatch.setattr(wbe, "opencode_appcontainer_preload", lambda directory: None)
    with pytest.raises(WorkspaceError, match="appcontainer_bun_preload_not_placed"):
        process_launcher_ext3.appcontainer_xdg_env(FAMILY[0], home)


# ---------------------------------------------------------------------------
# live: the installed OpenCode starts inside a real AppContainer
# ---------------------------------------------------------------------------


def _native_opencode(found: str) -> str:
    """The compiled binary behind an npm shim when one is installed beside it, else ``found``."""
    shim = Path(found)
    if shim.suffix.lower() == ".exe":
        return found
    packaged = sorted(shim.parent.glob("node_modules/opencode-ai/**/opencode.exe"))
    return str(packaged[0]) if packaged else found


def test_live_opencode_version_starts_in_a_real_appcontainer(
    short_root: Path,  # noqa: F811  (the canary's fixture)
) -> None:
    from aiworkhub import windows_appcontainer, worker_workspace

    tools = canary._require_live("opencode")  # skips: not Windows, nested, or no opencode
    request = canary._request(short_root)
    adapter = runtime_adapters.OPENCODE_CLI_ADAPTER
    env = dict(request.env)
    env.update(
        process_launcher.worker_launch_env(
            adapter, repo=request.repo, request_id=canary._REQUEST_ID, home=request.home,
            sandbox_backend="windows_appcontainer",
        )
    )
    # Production hands the supervisor's own LOCALAPPDATA/APPDATA to the container right after
    # worker_launch_env (process_launcher_launch_isolated); without it the container's private
    # storage would be derived beneath the isolated home, which it cannot create.
    windows_appcontainer.supervisor_appdata_env(env)
    # A validation lane runs this test with its own USERPROFILE/LOCALAPPDATA already isolated
    # beneath a request home, so the values read above can be that home's (EPERM mkdir
    # <home>\AppData\Local\Packages).  The expanded Shell Folders registry values are the
    # user's real ones whatever the process environment says.
    import winreg

    shell_folders = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, shell_folders) as hive:
            for key, value_name in (("LOCALAPPDATA", "Local AppData"), ("APPDATA", "AppData")):
                env[key] = str(winreg.QueryValueEx(hive, value_name)[0])
    except OSError:
        pass  # the check below names an unresolved host profile
    local = os.path.normcase(os.path.normpath(env.get("LOCALAPPDATA", ""))) + os.sep
    if local == os.sep or local.startswith(os.path.normcase(os.path.normpath(request.home)) + os.sep):
        pytest.skip("host_appdata_unresolved: no LOCALAPPDATA outside the request home")
    assert Path(env[ENV]).is_file()
    # The binary lives under the user profile, which the container cannot execute from (the
    # trampoline's CreateProcess fails with WinError 5).  The production launch grants its
    # executable; this validation lane does not, so run a copy from the request home, which
    # the lane grants (the preload variable above already names a file beneath it).
    binary = Path(_native_opencode(tools["opencode"]))
    placed = Path(request.home) / "nf03115-bin"
    placed.mkdir(parents=True, exist_ok=True)
    runnable = placed / binary.name
    shutil.copy2(binary, runnable)
    completed = worker_workspace._run_appcontainer_validation(
        [str(runnable), "--version"],
        workspace=request.workspace, adapter_id=adapter, cwd=request.worktree,
        env=env, timeout_seconds=120,
    )
    evidence = (completed.returncode, completed.stdout[-2000:], completed.stderr[-2000:])
    assert completed.returncode == 0, evidence
