"""NF-2026-02554: in-worker validation resolves registered tools via the launch-bound registry.

Reproduces the worker MCP process context: the launcher binds the canonical
repository only as ``AIWORKHUB_WORKER_MCP_AUTHORITY_REPO`` (never
``AIWORKHUB_REPO_ROOT``), the process runs from the sparse worktree, and the
sandbox PATH does not expose the registered tool.  The canonical repo's
``.aiworkhub/config/toolchains.json`` must still decide; a toolchains.json inside
the worktree/candidate must never be honored.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from aiworkhub import toolchain_registry, worker_ai_tools_mcp, worker_workspace

REAL_GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(REAL_GIT is None, reason="git is not installed on this host")


def _git_dir() -> Path:
    assert REAL_GIT is not None
    return Path(REAL_GIT).resolve().parent


def _same(left: str | Path, right: str | Path) -> bool:
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
        str(Path(right).resolve())
    )


def _write_registry(root: Path, executable: str, roots: list[str]) -> Path:
    path = root / toolchain_registry.REGISTRY_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_id": toolchain_registry.REGISTRY_SCHEMA_ID,
        "toolchains": {executable: {"executables": [executable], "roots": roots}},
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.fixture
def worker_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    canonical = (tmp_path / "canonical").resolve()
    canonical.mkdir()
    worktree = (tmp_path / "runtime" / "worktrees" / "req-nf02554" / "worktree").resolve()
    (worktree / ".aiworkhub").mkdir(parents=True)
    (worktree / ".aiworkhub" / "project.json").write_text("{}", encoding="utf-8")
    home = worktree.parent / "home"
    home.mkdir()
    sandbox_path = tmp_path / "sandbox-path"
    sandbox_path.mkdir()
    # The worker MCP env as the launcher writes it: no canonical-root binding.
    for name in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
        monkeypatch.delenv(name, raising=False)
    core = sys.modules.get("aiworkhub.core")
    if core is not None:
        monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", None, raising=False)
        monkeypatch.setattr(core, "_implicit_codex_repository_root", lambda: None, raising=False)
    # A sandbox PATH that does not expose git (POSIX lane PATH included).
    monkeypatch.setenv("PATH", str(sandbox_path))
    monkeypatch.setattr(toolchain_registry, "VALIDATION_POSIX_PATH", str(sandbox_path))
    monkeypatch.chdir(worktree)
    workspace = worker_workspace.WorkerWorkspace(
        request_id="req-nf02554",
        repo=canonical,
        path=worktree,
        home=home,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    return canonical, worktree, workspace


def test_worker_resolution_uses_launch_bound_canonical_registry(worker_context) -> None:
    canonical, _worktree, workspace = worker_context
    _write_registry(canonical, "git", [str(_git_dir())])

    # Measured cause: the ambient canonical root of a worker process is not the
    # canonical repo, so the ambient registry is empty and git is refused.
    assert toolchain_registry.canonical_repo_root() != canonical
    assert toolchain_registry.load_registry().for_executable("git") is None
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_executable_unavailable:git"):
        worker_workspace._normalize_trusted_validation_executable_argv_with_authority(
            ["git", "diff", "--check"], canonical
        )

    resolution = worker_workspace.resolve_worker_validation_argv(workspace, "git diff --check")

    assert _same(resolution["argv"][0], str(REAL_GIT))
    assert resolution["argv"][1:] == ["diff", "--check"]


def test_worktree_only_registry_is_ignored(worker_context) -> None:
    canonical, worktree, workspace = worker_context
    _write_registry(worktree, "git", [str(_git_dir())])

    assert toolchain_registry.load_registry(canonical).toolchains == ()
    with pytest.raises(worker_workspace.WorkspaceError, match="validation_executable_unavailable:git"):
        worker_workspace.resolve_worker_validation_argv(workspace, "git diff --check")


def _worker_ctx(canonical: Path, worktree: Path) -> worker_ai_tools_mcp.WorkerToolContext:
    return worker_ai_tools_mcp.load_context_from_env(
        {
            worker_ai_tools_mcp.ENV_TASK_ID: "needfix-NF-2026-02554",
            worker_ai_tools_mcp.ENV_RUNNER: "claude",
            worker_ai_tools_mcp.ENV_TOPIC: "needfix_conversion",
            worker_ai_tools_mcp.ENV_REQUEST_ID: "req-nf02554",
            worker_ai_tools_mcp.ENV_REPO: str(worktree),
            worker_ai_tools_mcp.ENV_AUTHORITY_REPO: str(canonical),
        }
    )


@pytest.mark.parametrize("registered", [False, True])
def test_tool_unavailable_reply_names_refusal_code_and_registry(
    worker_context, tmp_path: Path, registered: bool
) -> None:
    canonical, worktree, workspace = worker_context
    if registered:
        empty_root = tmp_path / "registered-but-empty"
        empty_root.mkdir()
        _write_registry(canonical, "git", [str(empty_root)])
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    reply = worker_ai_tools_mcp._run_one_validation(
        _worker_ctx(canonical, worktree),
        workspace=workspace,
        command="git diff --check",
        index=0,
        candidate_digest="0" * 64,
        run_dir=run_dir,
        force=True,
        timeout_seconds=30,
    )

    assert reply["failure_class"] == "tool_unavailable"
    assert reply["refusal_code"] == "validation_executable_unavailable:git"
    consulted = reply["toolchain_registry"]
    assert _same(consulted["path"], canonical / toolchain_registry.REGISTRY_RELATIVE_PATH)
    assert consulted["found"] is registered
    assert "spawn_diagnosis" in reply


def test_coordinator_default_registry_root_is_unchanged(
    worker_context, monkeypatch: pytest.MonkeyPatch
) -> None:
    canonical, worktree, _workspace = worker_context
    _write_registry(canonical, "git", [str(_git_dir())])
    _write_registry(worktree, "git", ["/never-consulted"] if os.name != "nt" else ["C:\\never"])
    monkeypatch.setattr(toolchain_registry, "canonical_repo_root", lambda: canonical)

    assert toolchain_registry.load_registry().for_executable("git") is not None
    argv, _roots, _authority = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_authority(
            ["git", "diff", "--check"], canonical
        )
    )
    assert _same(argv[0], str(REAL_GIT))


def test_refusal_code_names_every_head_resolution_refusal() -> None:
    for code in (
        "validation_executable_unavailable:git",
        "validation_executable_repository_owned:/repo/bin/git",
        "validation_executable_outside_toolchain_roots:/elsewhere/git",
    ):
        assert toolchain_registry.validation_executable_refusal_code(code) == code
    assert toolchain_registry.validation_executable_refusal_code("other error") == ""
