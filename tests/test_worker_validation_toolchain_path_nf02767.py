"""NF-2026-02767: the worker's validation_run applies the registered toolchain PATH.

The coordinator lane launches a registered compiler with
``toolchain_for_launch(head).launch_env(env)`` (worker_workspace's AppContainer
lane), so the entry's ``path_prepend`` directories lead PATH.  The worker's
in-sandbox ``validation_run`` must build its subprocess env from the SAME
helpers, read from the launch-bound canonical registry (the worker process has
no canonical-root binding, NF-2026-02554), or a package-manager compiler earlier
on the ambient PATH wins in the worker while the same row passes at finalization.
Fakes only: the declared head is an empty file and ``subprocess.run`` is captured.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import toolchain_registry, worker_ai_tools_mcp, worker_workspace

TOOL = "nf02767-cc"


def _path_key(env: dict[str, str]) -> str:
    return next((key for key in env if key.upper() == "PATH"), "PATH")


def _path_parts(env: dict[str, str]) -> list[str]:
    return env.get(_path_key(env), "").split(os.pathsep)


def _write_registry(lane: SimpleNamespace, document: Any = None) -> None:
    path = lane.canonical / toolchain_registry.REGISTRY_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    if document is None:
        document = {
            "schema_id": toolchain_registry.REGISTRY_SCHEMA_ID,
            "toolchains": {
                "nf02767": {
                    "executables": [TOOL],
                    "roots": [str(lane.tools)],
                    "path_prepend": [str(lane.bin_dir), str(lane.extra_dir)],
                }
            },
        }
    text = document if isinstance(document, str) else json.dumps(document)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    canonical = (tmp_path / "canonical").resolve()
    canonical.mkdir()
    worktree = (tmp_path / "runtime" / "worktrees" / "req-nf02767" / "worktree").resolve()
    (worktree / ".aiworkhub").mkdir(parents=True)
    (worktree / ".aiworkhub" / "project.json").write_text("{}", encoding="utf-8")
    home = worktree.parent / "home"
    home.mkdir()
    tools = (tmp_path / "tools").resolve()
    bin_dir = tools / "bin"
    extra_dir = tools / "libexec"
    bin_dir.mkdir(parents=True)
    extra_dir.mkdir()
    head = bin_dir / TOOL
    head.write_text("", encoding="utf-8")
    ambient = (tmp_path / "ambient-bin").resolve()  # where a package-manager cc would sit
    ambient.mkdir()
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    # The worker MCP env as the launcher writes it: no canonical-root binding.
    for name in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
        monkeypatch.delenv(name, raising=False)
    core = sys.modules.get("aiworkhub.core")
    if core is not None:
        monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", None, raising=False)
        monkeypatch.setattr(core, "_implicit_codex_repository_root", lambda: None, raising=False)
    # The ambient (canonical-root) registry is a different, empty directory, so
    # a worker that fell back to it would visibly miss the registered toolchain.
    ambient_root = (tmp_path / "ambient-root").resolve()
    ambient_root.mkdir()
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: ambient_root)
    monkeypatch.setenv("PATH", str(ambient))
    monkeypatch.chdir(worktree)
    # The lane under test is the one finalization runs through launch_env (the
    # AppContainer lane); the gate itself is pinned by its own tests below.
    monkeypatch.setattr(
        worker_ai_tools_mcp, "_coordinator_lane_applies_toolchain_env", lambda: True
    )
    workspace = worker_workspace.WorkerWorkspace(
        request_id="req-nf02767",
        repo=canonical,
        path=worktree,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    ctx = worker_ai_tools_mcp.load_context_from_env(
        {
            worker_ai_tools_mcp.ENV_TASK_ID: "needfix-NF-2026-02767",
            worker_ai_tools_mcp.ENV_RUNNER: "claude",
            worker_ai_tools_mcp.ENV_TOPIC: "needfix_conversion",
            worker_ai_tools_mcp.ENV_REQUEST_ID: "req-nf02767",
            worker_ai_tools_mcp.ENV_REPO: str(worktree),
            worker_ai_tools_mcp.ENV_AUTHORITY_REPO: str(canonical),
        }
    )
    return SimpleNamespace(
        canonical=canonical,
        worktree=worktree,
        tools=tools,
        bin_dir=bin_dir,
        extra_dir=extra_dir,
        head=head,
        ambient=ambient,
        ambient_root=ambient_root,
        run_dir=run_dir,
        workspace=workspace,
        ctx=ctx,
    )


def _resolution(argv: list[str], overlay: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "argv": list(argv),
        "declared_head": Path(argv[0]).name,
        "pythonpath_components": (),
        "cd_relative": None,
        "interpreter_authority": None,
        "is_pytest": False,
        "row_env": {},
        "row_env_overlay": overlay,
    }


def _run(
    lane: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    overlay: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """One worker validation_run row; returns its reply and each captured subprocess env."""

    resolution = _resolution(argv, overlay)
    monkeypatch.setattr(
        worker_workspace,
        "resolve_worker_validation_argv",
        lambda _workspace, _command, **_kwargs: dict(resolution),
    )
    captured: list[dict[str, str]] = []
    real_run = subprocess.run

    def fake_run(command: Any, *args: Any, **kwargs: Any) -> Any:
        if list(command)[:1] == argv[:1]:
            captured.append(dict(kwargs["env"]))
            return subprocess.CompletedProcess(list(command), 0)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(worker_ai_tools_mcp.subprocess, "run", fake_run)
    reply = worker_ai_tools_mcp._run_one_validation(
        lane.ctx,
        workspace=lane.workspace,
        command=" ".join([TOOL, *argv[1:]]),
        index=0,
        candidate_digest="0" * 64,
        run_dir=lane.run_dir,
        force=True,
        timeout_seconds=30,
    )
    return reply, captured


def test_registered_path_prepend_leads_the_worker_env_like_the_coordinator_lane(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv = [str(lane.head), "--version"]
    _reply, unregistered = _run(lane, monkeypatch, argv)
    assert len(unregistered) == 1
    base = unregistered[0]

    _write_registry(lane)
    # Measured cause: the worker process's ambient registry is not the canonical one.
    assert toolchain_registry.load_registry().toolchains == ()
    reply, captured = _run(lane, monkeypatch, argv)

    assert len(captured) == 1, reply
    assert reply.get("returncode") == 0, reply
    env = captured[0]
    parts = _path_parts(env)
    prepend = [os.path.normpath(str(lane.bin_dir)), os.path.normpath(str(lane.extra_dir))]
    assert parts[:2] == prepend
    assert parts[2:] == _path_parts(base)

    # The coordinator lane's own call for the same row (worker_workspace's
    # AppContainer launch): toolchain_for_launch(head) on the canonical root,
    # then launch_env over the lane env.  The worker env is identical to it.
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: lane.canonical)
    coordinator_toolchain = toolchain_registry.toolchain_for_launch(str(lane.head))
    assert coordinator_toolchain is not None
    assert env == coordinator_toolchain.launch_env(base)


def test_worker_lane_goes_through_the_shared_launch_env(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_registry(lane)
    calls: list[str] = []
    original = toolchain_registry.Toolchain.launch_env

    def spy(self: toolchain_registry.Toolchain, env: Any) -> dict[str, str]:
        calls.append(self.id)
        return original(self, env)

    monkeypatch.setattr(toolchain_registry.Toolchain, "launch_env", spy)
    _reply, captured = _run(lane, monkeypatch, [str(lane.head)])

    assert calls == ["nf02767"]
    assert _path_parts(captured[0])[0] == os.path.normpath(str(lane.bin_dir))


def test_toolchain_dirs_lead_the_row_path_overlay_in_coordinator_order(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_registry(lane)
    row_dir = str(lane.worktree / "row-bin")
    overlay = {"assignments": {"NF02767_ROW": "1"}, "path_dirs": [row_dir]}
    _reply, captured = _run(lane, monkeypatch, [str(lane.head)], overlay)

    env = captured[0]
    assert env["NF02767_ROW"] == "1"
    assert _path_parts(env)[:4] == [
        os.path.normpath(str(lane.bin_dir)),
        os.path.normpath(str(lane.extra_dir)),
        row_dir,
        str(lane.ambient),
    ]


def test_without_a_registry_the_worker_env_is_unchanged(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert toolchain_registry.load_registry(lane.canonical).toolchains == ()
    _reply, captured = _run(lane, monkeypatch, [str(lane.head), "--version"])

    assert len(captured) == 1
    assert _path_parts(captured[0]) == [str(lane.ambient)]


def test_an_unregistered_head_keeps_the_ambient_path(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_registry(lane)
    other = lane.tools / "elsewhere" / "cc"
    other.parent.mkdir()
    other.write_text("", encoding="utf-8")
    _reply, captured = _run(lane, monkeypatch, [str(other)])

    assert _path_parts(captured[0]) == [str(lane.ambient)]


def test_malformed_registry_is_a_named_refusal_never_no_toolchain(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_registry(lane, "{not json")
    reply, captured = _run(lane, monkeypatch, [str(lane.head)])

    assert captured == []
    assert reply["failure_class"] == "tool_unavailable"
    assert "toolchain_registry_invalid:not_json" in reply["reason"]


def test_a_lane_finalization_runs_without_launch_env_keeps_the_ambient_path(
    lane: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The Linux coordinator lane binds no toolchain env yet, so the worker must
    # not prepend there either: a worker-only green row would fail at finalization.
    monkeypatch.setattr(
        worker_ai_tools_mcp, "_coordinator_lane_applies_toolchain_env", lambda: False
    )
    _write_registry(lane)
    _reply, captured = _run(lane, monkeypatch, [str(lane.head)])

    assert _path_parts(captured[0]) == [str(lane.ambient)]


@pytest.mark.parametrize("windows", [True, False])
def test_the_gate_is_the_coordinator_appcontainer_platform(
    monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    from aiworkhub import platform_io

    monkeypatch.setattr(platform_io, "is_windows", lambda: windows)
    assert worker_ai_tools_mcp._coordinator_lane_applies_toolchain_env() is windows
