"""NF-2026-03105: every registered toolchain entry reaches every sandboxed row, on every OS.

A registered SDK reached a row only when the row's head was a registered
executable, and only on Windows.  ``toolchain_registry.launch_row_toolchains`` is
now the one call the AppContainer lane, the Linux lane and the worker's own test
lane make: the head's own entry stays strict and first; every other entry is best
effort, ahead of the ambient PATH when the head is registered (NF-2026-02811) and
after it when the head is not (python, pytest, npm, a system tool), and bubblewrap
binds every usable registered directory read-only at its own path.

Fakes only, except the AppContainer test, which runs a real registered tool and
is skipped where no AppContainer exists.  The test basetemp can sit inside the
hub's own checkout, so the fixture neutralises ``card_read_roots``' ``.aiworkhub``
component and foreign-git checks; every other refusal runs for real.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import card_read_roots, validation_runner, worker_ai_tools_mcp, worker_workspace
from aiworkhub import toolchain_registry as tr
from aiworkhub import validation_interpreter_binds as vib


def _exe(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _norm(path: str | Path) -> str:
    return os.path.normpath(str(path))


def _parts(env: dict[str, str]) -> list[str]:
    key = next((name for name in env if name.upper() == "PATH"), "PATH")
    return [part for part in env.get(key, "").split(os.pathsep) if part]


def _which(name: str, env: dict[str, str]) -> str:
    found = shutil.which(name, path=os.pathsep.join(_parts(env)))
    assert found, (name, env)
    return _key(found)


def _ro_binds(argv: list[str]) -> list[tuple[str, str]]:
    return [
        (argv[index + 1], argv[index + 2])
        for index, flag in enumerate(argv)
        if flag == "--ro-bind" and index + 2 < len(argv)
    ]


def _grants_module() -> Any:
    try:
        from aiworkhub import windows_appcontainer
    except Exception as exc:  # pragma: no cover - platform without the module
        pytest.skip(f"windows_appcontainer is not importable here: {exc}")
    return windows_appcontainer


@pytest.fixture
def reg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    canonical = (tmp_path / "canonical").resolve()
    canonical.mkdir()
    home = (tmp_path / "home").resolve()
    home.mkdir()
    ambient = (tmp_path / "ambient-bin").resolve()
    ambient.mkdir()
    row_temp = (tmp_path / "row-temp").resolve()
    row_temp.mkdir()
    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)  # Windows ``which`` looks in the cwd first
    monkeypatch.setattr(os, "access", lambda *_a, **_k: True)
    monkeypatch.setattr(tr, "canonical_repo_root", lambda: canonical)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(card_read_roots, "_FORBIDDEN_COMPONENTS", frozenset())
    monkeypatch.setattr(card_read_roots, "_nearest_git_ancestor", lambda key: None)

    def write(toolchains: dict[str, Any]) -> None:
        path = canonical / tr.REGISTRY_RELATIVE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {"schema_id": tr.REGISTRY_SCHEMA_ID, "toolchains": toolchains}
        path.write_text(json.dumps(document), encoding="utf-8")

    def sdk(name: str, *tools: str) -> Path:
        root = (tmp_path / name).resolve()
        (root / "bin").mkdir(parents=True)
        for tool in tools:
            (root / "bin" / _exe(tool)).write_text("", encoding="utf-8")
        return root

    return SimpleNamespace(
        tmp=tmp_path,
        canonical=canonical,
        home=home,
        ambient=ambient,
        row_temp=row_temp,
        write=write,
        sdk=sdk,
        base={"PATH": str(ambient), "TMPDIR": str(row_temp), "KEEP": "1"},
    )


# -- an empty registry changes nothing ------------------------------------------


@pytest.mark.parametrize("document", [None, {}])
def test_an_empty_registry_leaves_argv_env_grants_and_binds_unchanged(
    reg: SimpleNamespace, document: dict[str, Any] | None
) -> None:
    if document is not None:
        reg.write(document)
    rows = tr.launch_row_toolchains(sys.executable, reg.base)
    assert rows.env == reg.base and rows.env is not reg.base
    assert rows.evidence() == {}
    assert rows.directories == ()
    env, grants = rows.read_grants(rows.env, covered=[str(reg.row_temp)])
    assert env == reg.base and grants == []
    assert tr.toolchain_row_env(None, reg.base) == reg.base
    assert vib.registered_toolchain_binds([reg.row_temp]) == []
    assert vib.registered_toolchain_binds([reg.row_temp], ["--ro-bind", "/x", "/x"]) == []


# -- an unregistered head (python, pytest, a system tool) -------------------------


def test_an_unregistered_row_gets_every_entry_after_the_ambient_path(reg: SimpleNamespace) -> None:
    root = reg.sdk("sdk", "sdktool")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(root)], "env": {"SDK_HOME": str(root)}}})

    rows = tr.launch_row_toolchains(sys.executable, reg.base)

    assert _parts(rows.env) == [str(reg.ambient), _norm(root / "bin")]
    assert rows.env["SDK_HOME"] == str(root)
    assert rows.env["KEEP"] == "1"
    assert _which("sdktool", rows.env) == _key(root / "bin" / _exe("sdktool"))
    assert rows.directories == (("sdk", str(root)),)
    assert rows.evidence() == {}


def test_a_registered_python_or_git_never_changes_an_unregistered_rows_tools(
    reg: SimpleNamespace,
) -> None:
    root = reg.sdk("sdk", "sdktool", "python", "git")
    for tool in ("python", "git"):
        (reg.ambient / _exe(tool)).write_text("", encoding="utf-8")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(root)]}})

    rows = tr.launch_row_toolchains(sys.executable, reg.base)

    for tool in ("python", "git"):
        assert _which(tool, rows.env) == _key(reg.ambient / _exe(tool))
    assert _which("sdktool", rows.env) == _key(root / "bin" / _exe("sdktool"))


def test_an_unset_variable_is_filled_and_a_set_one_is_kept(reg: SimpleNamespace) -> None:
    root = reg.sdk("sdk", "sdktool")
    reg.write(
        {"sdk": {"executables": ["sdktool"], "roots": [str(root)], "env": {"KEEP": "x", "SDK_TMP": "{request_temp}/sdk"}}}
    )
    rows = tr.launch_row_toolchains(sys.executable, reg.base)
    assert rows.env["KEEP"] == "1"
    assert rows.env["SDK_TMP"] == f"{reg.row_temp}/sdk"  # {request_temp}: this row's temp


def test_a_gap_filler_request_temp_without_a_temp_is_named_not_fatal(reg: SimpleNamespace) -> None:
    root = reg.sdk("sdk", "sdktool")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(root)], "env": {"SDK_TMP": "{request_temp}"}}})
    rows = tr.launch_row_toolchains(sys.executable, {"PATH": str(reg.ambient)})
    assert "SDK_TMP" not in rows.env
    assert rows.skipped == [{"toolchain": "sdk", "variable": "SDK_TMP", "reason": "request_temp_unavailable"}]
    assert _parts(rows.env)[-1] == _norm(root / "bin")


# -- a registered head -------------------------------------------------------------


def test_a_registered_head_stays_first_and_its_second_tool_is_on_path_and_readable(
    reg: SimpleNamespace,
) -> None:
    cmake_root = reg.sdk("cmake", "cmake")
    compiler_root = reg.sdk("compiler", "gcc")
    reg.write(
        {
            "cmake": {"executables": ["cmake"], "roots": [str(cmake_root)]},
            "compiler": {"executables": ["gcc"], "roots": [str(compiler_root)]},
        }
    )
    # NF-2026-02811: an ambient copy of the compiler must not win over the registered one.
    (reg.ambient / _exe("gcc")).write_text("", encoding="utf-8")
    rows = tr.launch_row_toolchains(str(cmake_root / "bin" / _exe("cmake")), reg.base)
    assert rows.head is not None and rows.head.id == "cmake"
    assert _parts(rows.env) == [_norm(cmake_root / "bin"), _norm(compiler_root / "bin"), str(reg.ambient)]
    assert _which("gcc", rows.env) == _key(compiler_root / "bin" / _exe("gcc"))

    ac = _grants_module()
    env, grants = rows.read_grants(rows.env, covered=[str(reg.row_temp)])
    assert env == rows.env
    granted = {(_key(g.path), g.access, g.persistent) for g in grants}
    assert (_key(cmake_root), "read_execute", True) in granted
    assert (_key(compiler_root), "read_execute", True) in granted

    # A root an earlier grant already covers is not granted again (paid once).
    earlier = [ac.ContainerGrant(str(compiler_root), "read_execute", persistent=True)]
    _env, again = rows.read_grants(rows.env, covered=[str(reg.row_temp)], granted=earlier)
    assert _key(compiler_root) not in {_key(g.path) for g in again}


def test_a_registered_heads_own_entry_keeps_its_strict_refusal(reg: SimpleNamespace) -> None:
    cmake_root = reg.sdk("cmake", "cmake")
    reg.write({"cmake": {"executables": ["cmake"], "roots": [str(cmake_root)], "env": {"CM": "{request_temp}"}}})
    with pytest.raises(worker_workspace.WorkspaceError, match="toolchain_request_temp_unavailable:cmake"):
        tr.launch_row_toolchains(str(cmake_root / "bin" / _exe("cmake")), {"PATH": str(reg.ambient)})


# -- best effort: each left-out entry is named and the row still runs --------------


def _refused_root(reg: SimpleNamespace, case: str) -> tuple[Path, str]:
    if case == "missing":
        return (reg.tmp / "missing-sdk").resolve(), "not_an_existing_directory"
    if case == "container_writable":
        inside = reg.row_temp / "sdk"
        inside.mkdir()
        return inside, "container_writable"
    if case == "volume_root":
        anchor = Path(Path(reg.tmp).anchor)
        # card_read_roots._check_root's own existence check (os.path.isdir, not Path.is_dir).
        if not os.path.isdir(anchor) and _grants_module().current_process_is_appcontainer():
            # The validation lane's own AppContainer cannot see the volume root, so it
            # is refused there as missing; the coordinator host names it volume_root.
            pytest.skip("already inside an AppContainer: the volume root is not visible here")
        return anchor, "volume_root"
    if case == "home":
        return reg.home, "contains_home"
    secret = reg.home / ".ssh"
    secret.mkdir()
    return secret, "profile_secret"


@pytest.mark.parametrize("case", ["missing", "container_writable", "volume_root", "home", "secret"])
def test_a_refused_root_is_named_left_out_and_the_row_still_runs(
    reg: SimpleNamespace, case: str
) -> None:
    good = reg.sdk("good", "goodtool")
    bad, reason = _refused_root(reg, case)
    reg.write(
        {
            "bad": {"executables": ["badtool"], "roots": [str(bad)]},
            "good": {"executables": ["goodtool"], "roots": [str(good)]},
        }
    )
    # The row's own HOME/temp only: an ambient TEMP may hold this test's tmp_path.
    system = {k: os.environ[k] for k in ("SystemRoot", "COMSPEC", "PATHEXT") if k in os.environ}
    base = {**system, **reg.base}

    rows = tr.launch_row_toolchains(sys.executable, base)

    assert {"toolchain": "bad", "path": str(bad), "reason": reason} in rows.skipped
    assert rows.evidence()[tr.TOOLCHAIN_SKIPPED_FIELD] == rows.skipped
    assert all(_key(bad) != _key(part) for part in _parts(rows.env))
    assert ("bad", str(bad)) not in rows.directories
    assert _parts(rows.env)[-1] == _norm(good / "bin")
    assert str(bad) not in vib.registered_toolchain_binds([reg.row_temp])
    ran = subprocess.run(
        [sys.executable, "-c", "print('row ran')"], env=rows.env, capture_output=True, text=True, timeout=60
    )
    assert ran.returncode == 0 and "row ran" in ran.stdout


def test_an_sdk_that_is_its_own_git_checkout_is_used(
    reg: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = reg.sdk("sdk", "sdktool")  # Flutter, ESP-IDF and emsdk are installed with git clone
    (sdk / ".git").mkdir()
    monkeypatch.setattr(card_read_roots, "_nearest_git_ancestor", lambda key: _key(sdk))
    with pytest.raises(ValueError, match="foreign_git_repository"):  # a card read root still refuses it
        card_read_roots.validate_read_roots([str(sdk)], repo_root=reg.canonical)
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(sdk)]}})
    rows = tr.launch_row_toolchains(sys.executable, reg.base)
    assert rows.directories == (("sdk", str(sdk)),) and rows.skipped == []
    assert _which("sdktool", rows.env) == _key(sdk / "bin" / _exe("sdktool"))


def test_two_entries_disagreeing_on_a_variable_set_neither(reg: SimpleNamespace) -> None:
    one, two = reg.sdk("one", "onetool"), reg.sdk("two", "twotool")
    reg.write(
        {
            "one": {"executables": ["onetool"], "roots": [str(one)], "env": {"SDK_VAR": "a", "ONE": "1"}},
            "two": {"executables": ["twotool"], "roots": [str(two)], "env": {"SDK_VAR": "b"}},
        }
    )
    rows = tr.launch_row_toolchains(sys.executable, reg.base)
    assert "SDK_VAR" not in rows.env
    assert rows.env["ONE"] == "1"
    assert rows.skipped == [{"toolchain": "one,two", "variable": "SDK_VAR", "reason": "conflicting_values"}]
    assert _parts(rows.env)[1:] == [_norm(one / "bin"), _norm(two / "bin")]


def test_a_container_writable_gap_filler_is_never_granted(reg: SimpleNamespace) -> None:
    _grants_module()
    sdk = reg.sdk("sdk", "sdktool")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(sdk)]}})
    rows = tr.launch_row_toolchains(sys.executable, {"PATH": str(reg.ambient)})
    assert rows.directories == (("sdk", str(sdk)),)
    env, grants = rows.read_grants(rows.env, covered=[str(reg.tmp)])  # the container writes above it
    assert grants == []
    assert _parts(env) == [str(reg.ambient)]
    assert {"toolchain": "sdk", "path": str(sdk), "reason": "container_writable"} in rows.skipped


# -- Linux: bubblewrap identity binds ---------------------------------------------


def test_bubblewrap_binds_one_identity_read_only_bind_per_usable_root(reg: SimpleNamespace) -> None:
    one, two = reg.sdk("one", "onetool"), reg.sdk("two", "twotool")
    reg.write(
        {
            "one": {"executables": ["onetool"], "roots": [str(one)], "path_prepend": [str(one / "bin")]},
            "two": {"executables": ["twotool"], "roots": [str(two)]},
            "zbad": {"executables": ["badtool"], "roots": [str(reg.home)]},
        }
    )
    binds = vib.registered_toolchain_binds([reg.row_temp])
    assert _ro_binds(binds) == [(str(one), str(one)), (str(two), str(two))]
    # Already published identity roots are never bound twice.
    prior = ["--ro-bind", str(one), str(one)]
    assert _ro_binds(vib.registered_toolchain_binds([reg.row_temp], prior)) == [(str(two), str(two))]
    tree = (reg.tmp / "worktree").resolve()
    tree.mkdir()
    combined = vib.validation_tree_binds(reg.canonical, tree, home=reg.home)
    assert _ro_binds(combined) == [(str(one), str(one)), (str(two), str(two))]


def test_sandbox_argv_takes_the_registered_binds_for_every_adapter() -> None:
    code = inspect.unwrap(worker_workspace.sandbox_argv).__code__
    assert "validation_tree_binds" in code.co_names
    assert "dependency_tree_binds" not in code.co_names  # one call, not two lists


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="bubblewrap argv is Linux-only")
@pytest.mark.parametrize(("adapter_id", "argv"), [("claude_cli", ["claude"]), ("validation", ["/usr/bin/true"])])
def test_real_bubblewrap_argv_binds_registered_roots(
    reg: SimpleNamespace, adapter_id: str, argv: list[str]
) -> None:
    sdk = reg.sdk("sdk", "sdktool")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(sdk)]}})
    worktree = (reg.tmp / "ws" / "worktree").resolve()
    (worktree / ".git").mkdir(parents=True)
    home = (reg.tmp / "ws" / "home").resolve()
    home.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id="nf03105-bwrap", repo=reg.canonical, path=worktree, home=home,
        allowed_writes=(), parent_baseline={}, workspace_baseline={},
    )
    out = worker_workspace.sandbox_argv(workspace, adapter_id, list(argv), backend="bubblewrap")
    assert _ro_binds(out).count((str(sdk), str(sdk))) == 1


# -- the worker lane and the coordinator lanes build the same environment ----------


def test_the_worker_lane_and_the_coordinator_lanes_share_one_function(
    reg: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = reg.sdk("sdk", "sdktool")
    reg.write({"sdk": {"executables": ["sdktool"], "roots": [str(sdk)], "env": {"SDK_HOME": str(sdk)}}})
    monkeypatch.setattr(tr, "canonical_repo_root", lambda: None)  # the worker has no binding
    monkeypatch.setattr(validation_runner, "validation_child_env", lambda: {"PATH": str(reg.ambient)})
    seen: list[tuple[dict[str, str], dict[str, str]]] = []
    original = tr.launch_row_toolchains

    def spy(executable: str, env: Any, **kwargs: Any) -> Any:
        rows = original(executable, env, **kwargs)
        seen.append((dict(env), rows.env))
        return rows

    monkeypatch.setattr(tr, "launch_row_toolchains", spy)
    run_dir = reg.tmp / "run"
    run_dir.mkdir()

    env = worker_ai_tools_mcp._validation_child_env(
        SimpleNamespace(repo=reg.canonical), {"argv": [sys.executable, "-m", "pytest"]}, run_dir
    )

    ((before, after),) = seen
    assert env == after
    # The coordinator lane's own call on the same input gives the same env, on every OS.
    assert original(sys.executable, before, registry_root=reg.canonical).env == env
    assert env["SDK_HOME"] == str(sdk) and _parts(env)[-1] == _norm(sdk / "bin")
    assert not hasattr(worker_ai_tools_mcp, "_coordinator_lane_applies_toolchain_env")
    assert worker_workspace.launch_row_toolchains is original
    for lane in (worker_workspace._run_appcontainer_validation, worker_workspace.run_validations):
        assert "launch_row_toolchains" in inspect.unwrap(lane).__code__.co_names


# -- Windows: a real AppContainer row ---------------------------------------------


@pytest.mark.skipif(os.name != "nt", reason="AppContainer is Windows-only")
def test_a_real_appcontainer_python_row_runs_a_registered_tool_by_name(
    reg: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if _grants_module().current_process_is_appcontainer():
        # The validation lane itself runs in an AppContainer; a nested launch is refused there.
        pytest.skip("already inside an AppContainer: a nested AppContainer launch is not possible")
    report = worker_workspace.windows_confinement_report()
    if not report.get("available"):
        pytest.skip(f"no AppContainer here: {report.get('reason')}")
    source = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "hostname.exe"
    if not source.is_file():
        pytest.skip("no standalone System32 tool to register")
    monkeypatch.undo()  # real os.access, Path.home and cwd for a real launch
    monkeypatch.setattr(tr, "canonical_repo_root", lambda: reg.canonical)
    monkeypatch.setattr(card_read_roots, "_FORBIDDEN_COMPONENTS", frozenset())
    monkeypatch.setattr(card_read_roots, "_nearest_git_ancestor", lambda key: None)
    # The canonical fixture repo carries only the registry; the profile needs a repo id.
    manifest = SimpleNamespace(manifest=SimpleNamespace(repo_id="repo_nf03105_real"))
    from aiworkhub import repository_state

    monkeypatch.setattr(repository_state, "inspect_repository", lambda _repo, **_kw: manifest)
    code = (
        "import shutil, subprocess, sys; p = shutil.which('nf03105tool'); print(p); "
        "sys.exit(subprocess.call([p]) if p else 3)"
    )
    with tempfile.TemporaryDirectory(prefix="nf03105-sdk-", ignore_cleanup_errors=True) as raw:
        tool_root = Path(raw).resolve()  # a small registered directory outside the repository
        (tool_root / "bin").mkdir()
        shutil.copy2(source, tool_root / "bin" / "nf03105tool.exe")
        reg.write({"nf03105": {"executables": ["nf03105tool"], "roots": [str(tool_root)]}})
        root = (tmp_path / "req" / "nf03105-real").resolve()
        worktree, home = root / "worktree", root / "home"
        worktree.mkdir(parents=True)
        home.mkdir()
        workspace = worker_workspace.WorkerWorkspace(
            request_id="nf03105-real", repo=reg.canonical, path=worktree,
            home=home, allowed_writes=(), parent_baseline={}, workspace_baseline={},
        )
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "COMSPEC", "PATHEXT") if key in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(home), TEMP=str(home), TMP=str(home))
        result = worker_workspace._run_appcontainer_validation(
            [sys.executable, "-c", code], workspace=workspace, adapter_id="toolchain_probe",
            cwd=worktree, env=env, timeout_seconds=120,
        )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "nf03105tool" in result.stdout.lower()
