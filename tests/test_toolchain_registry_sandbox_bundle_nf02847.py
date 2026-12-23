"""NF-2026-02847: the worker sandbox reads the toolchain registry sealed at launch.

Inside the Windows AppContainer the canonical ``toolchains.json`` is invisible,
which used to read as an EMPTY registry: no registered root reached PATH and the
spawn diagnosis blamed a missing registration.  The coordinator now seals the
bytes with their digest into the worker contract packet.  These tests seal a
real packet, take the canonical file away, and rebuild the worker's view from
that packet.  Fakes only: every tool is an empty file in a tmp dir.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    card_read_roots,
    toolchain_registry,
    validation_runner,
    windows_build_env,
    worker_ai_tools_mcp,
    worker_workspace,
)
from aiworkhub.toolchain_registry import REGISTRY_UNAVAILABLE_IN_SANDBOX
from aiworkhub.validation_spawn_diagnosis import diagnose_validation_spawn_failure

REQUEST_ID = "req-nf02847"


def _exe(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def _key(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _tool(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _exe(name)
    path.write_text("", encoding="utf-8")
    return path


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path.resolve()
    canonical = root / "canonical"
    canonical.mkdir()
    worktree = root / "runtime" / "worktrees" / REQUEST_ID / "worktree"
    (worktree / ".aiworkhub").mkdir(parents=True)
    (worktree / ".aiworkhub" / "project.json").write_text("{}", encoding="utf-8")
    home = worktree.parent / "home"
    home.mkdir()
    run_dir = root / "run"
    run_dir.mkdir()
    empty_cwd = root / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)  # Windows ``which`` looks in the cwd first
    monkeypatch.setattr(os, "access", lambda *_a, **_k: True)
    ambient = _tool(root / "ambient-bin", "gcc")  # a per-user package copy
    monkeypatch.setenv("PATH", str(ambient.parent))
    # The basetemp can sit inside the hub's own .aiworkhub tree (NF-2026-03105).
    monkeypatch.setattr(card_read_roots, "_FORBIDDEN_COMPONENTS", frozenset())
    monkeypatch.setattr(
        validation_runner, "validation_child_env", lambda: {"PATH": str(ambient.parent)}
    )
    ns = SimpleNamespace(
        canonical=canonical,
        registry=canonical / toolchain_registry.REGISTRY_RELATIVE_PATH,
        worktree=worktree,
        home=home,
        run_dir=run_dir,
        ambient=ambient,
        cmake=_tool(root / "cmake" / "bin", "cmake"),
        gcc=_tool(root / "compiler" / "bin", "gcc"),
    )
    ns.registry.parent.mkdir(parents=True)
    ns.registry.write_text(
        json.dumps(
            {
                "schema_id": toolchain_registry.REGISTRY_SCHEMA_ID,
                "toolchains": {
                    "cmake": {"executables": ["cmake"], "roots": [str(root / "cmake")]},
                    "compiler": {"executables": ["gcc"], "roots": [str(root / "compiler")]},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: canonical)
    return ns


def _enter_sandbox(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, **bundle_overrides: Any
) -> tuple[Any, Any]:
    """Seal the real packet, hide the canonical file, return the worker's (ctx, workspace)."""
    sealed = worker_workspace.seal_worker_contract_packet(
        worker_workspace.WorkerWorkspace(
            request_id=REQUEST_ID,
            repo=lane.canonical,
            path=lane.worktree,
            home=lane.home,
            allowed_writes=(),
            parent_baseline={},
            workspace_baseline={},
        ),
        {"validation": ["cmake --version"]},
    )
    assert sealed is not None
    if bundle_overrides:
        payload = json.loads(sealed.read_text(encoding="utf-8"))
        payload[toolchain_registry.REGISTRY_BUNDLE_PACKET_KEY].update(bundle_overrides)
        sealed.write_text(json.dumps(payload), encoding="utf-8")
    lane.registry.unlink(missing_ok=True)
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: None)
    ctx = worker_ai_tools_mcp.load_context_from_env(
        {
            worker_ai_tools_mcp.ENV_TASK_ID: "needfix-NF-2026-02847",
            worker_ai_tools_mcp.ENV_RUNNER: "claude",
            worker_ai_tools_mcp.ENV_TOPIC: "sandbox_toolchain_registry_bundle",
            worker_ai_tools_mcp.ENV_REQUEST_ID: REQUEST_ID,
            worker_ai_tools_mcp.ENV_REPO: str(lane.worktree),
            worker_ai_tools_mcp.ENV_AUTHORITY_REPO: str(lane.canonical),
            worker_ai_tools_mcp.ENV_CONTRACT_PACKET_PATH: str(sealed),
        }
    )
    packet = worker_ai_tools_mcp._contract_packet(ctx)
    return ctx, worker_ai_tools_mcp._packet_workspace(ctx, packet)


def _child_path(lane: SimpleNamespace, workspace: Any) -> str:
    env = worker_ai_tools_mcp._validation_child_env(
        workspace, {"argv": [str(lane.cmake)]}, lane.run_dir
    )
    return env["PATH"]


def _run(lane: SimpleNamespace, ctx: Any, workspace: Any) -> dict[str, Any]:
    return worker_ai_tools_mcp._run_one_validation(
        ctx,
        workspace=workspace,
        command="cmake --version",
        index=0,
        candidate_digest="0" * 64,
        run_dir=lane.run_dir,
        force=True,
        timeout_seconds=30,
    )


def _diagnose(lane: SimpleNamespace, workspace: Any) -> dict[str, Any]:
    return diagnose_validation_spawn_failure(
        str(lane.gcc),
        "[WinError 5] Access is denied",
        path="",
        pathext=".EXE",
        registry_root=toolchain_registry.workspace_registry(workspace),
    )


@pytest.mark.parametrize("denied", [False, True])
def test_bundled_registry_gives_the_worker_the_coordinator_path(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, denied: bool
) -> None:
    base = {"PATH": str(lane.ambient.parent)}
    coordinator = toolchain_registry.toolchain_row_env(
        toolchain_registry.toolchain_for_launch(str(lane.cmake)), base
    )
    assert coordinator["PATH"].split(os.pathsep) == [
        str(lane.cmake.parent),
        str(lane.gcc.parent),
        str(lane.ambient.parent),
    ]

    _ctx, workspace = _enter_sandbox(lane, monkeypatch)
    if denied:  # the other way the container hides the file

        def _denied(_root: Path) -> bytes | None:
            raise worker_workspace.WorkspaceError("toolchain_registry_unreadable:PermissionError")

        monkeypatch.setattr(toolchain_registry, "_read_registry_bytes", _denied)

    assert _child_path(lane, workspace) == coordinator["PATH"]
    assert _diagnose(lane, workspace)["reason"] == "toolchain_registered_launch_failed"


def test_the_declared_head_resolves_through_the_bundle(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = json.loads(lane.registry.read_text(encoding="utf-8"))
    document["toolchains"]["cmake"]["path_prepend"] = [str(lane.cmake.parent)]
    lane.registry.write_text(json.dumps(document), encoding="utf-8")
    _ctx, workspace = _enter_sandbox(lane, monkeypatch)
    # The ambient PATH has no cmake, so only the bundled entry can resolve it.
    resolution = worker_workspace.resolve_worker_validation_argv(workspace, "cmake --version")
    assert _key(resolution["argv"][0]) == _key(lane.cmake)


def test_tampered_bytes_are_refused_and_never_parsed(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = lane.registry.read_bytes().replace(b'"compiler"', b'"attacker"')
    parsed: list[bytes] = []
    original = toolchain_registry.parse_registry

    def spy(raw: bytes, repo: Path) -> Any:
        parsed.append(raw)
        return original(raw, repo)

    genuine = lane.registry.read_bytes()
    _ctx, workspace = _enter_sandbox(
        lane, monkeypatch, registry_b64=base64.b64encode(forged).decode("ascii")
    )
    monkeypatch.setattr(toolchain_registry, "parse_registry", spy)
    source = toolchain_registry.workspace_registry(workspace)

    with pytest.raises(
        worker_workspace.WorkspaceError,
        match=f"{REGISTRY_UNAVAILABLE_IN_SANDBOX}:bundle_digest_mismatch",
    ):
        toolchain_registry.load_registry(source)
    assert parsed == []

    # A readable canonical file still decides -- with its own bytes, not the forged ones.
    lane.registry.write_bytes(genuine)
    assert toolchain_registry.load_registry(source).get("compiler") is not None
    assert parsed == [genuine]


@pytest.mark.parametrize(
    ("override", "cause"),
    [
        ({"registry_b64": None}, "bundle_missing"),
        ({"registry_b64": "not base64!"}, "bundle_undecodable"),
        ({"registry_b64": None, "digest": "unreadable"}, "bundle_missing"),
        ({"digest": None}, "bundle_digest_mismatch"),
    ],
)
def test_an_unavailable_registry_fails_closed_by_name(
    lane: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    override: dict[str, Any],
    cause: str,
) -> None:
    ctx, workspace = _enter_sandbox(lane, monkeypatch, **override)

    with pytest.raises(worker_workspace.WorkspaceError, match=REGISTRY_UNAVAILABLE_IN_SANDBOX):
        _child_path(lane, workspace)

    reply = _run(lane, ctx, workspace)
    assert reply["returncode"] is None
    assert reply["failure_class"] == "tool_unavailable"
    assert reply["reason"].startswith(f"{REGISTRY_UNAVAILABLE_IN_SANDBOX}:{cause}")
    assert reply["refusal_code"].startswith(REGISTRY_UNAVAILABLE_IN_SANDBOX)
    assert reply["toolchain_registry"]["launch_bundle"] == cause
    assert "toolchain_not_registered" not in json.dumps(reply)

    diagnosis = _diagnose(lane, workspace)
    assert diagnosis["reason"] == REGISTRY_UNAVAILABLE_IN_SANDBOX
    assert "add to" not in diagnosis["remedy"]


def test_no_registry_at_launch_is_still_an_empty_registry(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane.registry.unlink()
    _ctx, workspace = _enter_sandbox(lane, monkeypatch)
    source = toolchain_registry.workspace_registry(workspace)
    assert toolchain_registry.load_registry(source).toolchains == ()
    assert toolchain_registry.registry_digest(source) == "absent"
    assert _child_path(lane, workspace) == str(lane.ambient.parent)


def test_memo_digest_follows_the_registry_the_row_reads(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    sealed_digest = hashlib.sha256(lane.registry.read_bytes()).hexdigest()
    assert toolchain_registry.registry_digest(lane.canonical) == sealed_digest
    _ctx, workspace = _enter_sandbox(lane, monkeypatch)
    source = toolchain_registry.workspace_registry(workspace)
    assert toolchain_registry.registry_digest(source) == sealed_digest

    _ctx, broken = _enter_sandbox(lane, monkeypatch, digest="f" * 64, registry_b64=None)
    unavailable = toolchain_registry.workspace_registry(broken)
    first = toolchain_registry.registry_digest(unavailable)
    assert first.startswith("unreadable:")
    assert toolchain_registry.registry_digest(unavailable) != first


def test_a_coordinator_workspace_never_carries_a_bundle(lane: SimpleNamespace) -> None:
    workspace = worker_workspace.WorkerWorkspace(
        request_id=REQUEST_ID,
        repo=lane.canonical,
        path=lane.worktree,
        home=lane.home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    assert "toolchain_registry_bundle" not in workspace.as_metadata()
    assert toolchain_registry.workspace_registry(workspace) == lane.canonical


# --- compilers named by the active CMake preset ------------------------------


def _preset_tools(
    lane: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    variables: dict[str, Any],
    *argv: str,
    child: dict[str, Any] | None = None,
) -> set[str]:
    (lane.worktree / "CMakePresets.json").write_text(
        json.dumps(
            {
                "version": 6,
                "configurePresets": [
                    {"name": "base", "hidden": True, "cacheVariables": variables},
                    {
                        "name": "gnu",
                        "inherits": "base",
                        "binaryDir": "${sourceDir}/out",
                        "cacheVariables": child or {},
                    },
                ],
                "buildPresets": [{"name": "gnu-build", "configurePreset": "gnu"}],
                "testPresets": [{"name": "gnu-test", "configurePreset": "gnu"}],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(windows_build_env, "is_windows", lambda: True)
    tools = windows_build_env.native_toolchain_tools(
        list(argv or ("cmake", "--preset", "gnu")),
        {"PATH": str(lane.ambient.parent)},
        lane.worktree,
    )
    return {_key(tool) for tool in tools}


@pytest.mark.parametrize(
    "argv",
    [
        ("cmake", "--preset", "gnu"),
        ("cmake", "--build", "--preset", "gnu-build"),
        ("ctest", "--preset", "gnu-test"),
    ],
)
def test_a_registered_preset_compiler_is_a_native_tool(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, argv: tuple[str, ...]
) -> None:
    tools = _preset_tools(
        lane,
        monkeypatch,
        {"CMAKE_C_COMPILER": {"type": "FILEPATH", "value": str(lane.gcc)}},
        *argv,
    )
    assert _key(lane.gcc) in tools
    assert _key(lane.ambient) not in tools  # the preset's compiler, not a PATH guess


def test_an_unregistered_preset_compiler_is_never_added(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    rogue = _tool(lane.worktree / "planted" / "bin", "gcc")
    tools = _preset_tools(lane, monkeypatch, {"CMAKE_C_COMPILER": str(rogue)})
    assert _key(rogue) not in tools
    assert _key(lane.ambient) in tools  # the existing default lookup is unchanged


def test_preset_tools_need_a_readable_registry(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    lane.registry.write_text("{not json", encoding="utf-8")
    tools = _preset_tools(lane, monkeypatch, {"CMAKE_C_COMPILER": str(lane.gcc)})
    assert _key(lane.gcc) not in tools


def test_command_line_and_null_override_the_preset_compiler(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    variables = {"CMAKE_C_COMPILER": str(lane.gcc)}
    defined = _preset_tools(
        lane, monkeypatch, variables,
        "cmake", "--preset", "gnu", f"-DCMAKE_C_COMPILER={lane.ambient}",
    )
    assert _key(lane.gcc) not in defined and _key(lane.ambient) in defined
    unset = _preset_tools(lane, monkeypatch, variables, child={"CMAKE_C_COMPILER": None})
    assert _key(lane.gcc) not in unset


@pytest.mark.parametrize("value", [r"\\remote-host\share\gcc.exe", "//remote-host/share/gcc.exe"])
def test_a_unc_preset_compiler_is_never_probed(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    probed: list[str] = []
    real_which = windows_build_env.shutil.which
    monkeypatch.setattr(
        windows_build_env.shutil,
        "which",
        lambda cmd, *a, **k: probed.append(str(cmd)) or real_which(cmd, *a, **k),
    )
    tools = _preset_tools(lane, monkeypatch, {"CMAKE_C_COMPILER": value})
    assert not any("remote-host" in seen for seen in probed)  # no SMB lookup is made
    assert _key(lane.ambient) in tools  # the existing default lookup is unchanged
