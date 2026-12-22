"""NF-2026-02972: a worker deletes a file inside allowed_writes, and only there.

A deletion-only refactor had no contained channel and ended with
``worker_blocker_reported:environment``. ``aiworkhub_worker_delete_file``
applies the semantic editor's own containment (repo-relative, no ``..`` or
drive, no ``.git``/``.aiworkhub`` component, ``allowed_writes``, no symlink or
junction, an existing regular file) and every refusal is named and deletes
nothing. The removal lands in the worktree, so the candidate delta, the
required-output check and ``promote`` carry it to canonical at accept.

Run: python -m pytest -q tests/test_worker_delete_file_nf02972.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from aiworkhub import agent_tool_instructions as instr  # noqa: E402
from aiworkhub import mcp_tool_metadata, runtime_adapters, stdio_fastmcp  # noqa: E402
from aiworkhub import worker_ai_tools_mcp as worker_tools  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

_DELETE = "aiworkhub_worker_delete_file"
_ALLOWED = ("src/*.py", "src/pkg/**", ".git/config", ".aiworkhub/x.json", "docs")


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "gone.py").write_bytes(b"x = 1\n")
    (root / "src" / "kept.py").write_bytes(b"y = 2\n")
    (root / "docs").mkdir()
    (root / "docs" / "readme.md").write_bytes(b"doc\n")
    return root


def _link_dir(link: Path, target: Path) -> None:
    """A directory symlink, or on Windows without the privilege a junction."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        if os.name != "nt":
            pytest.skip("directory symlinks are unavailable here")
    import _winapi

    try:
        _winapi.CreateJunction(str(target), str(link))
    except OSError:
        pytest.skip("neither a directory symlink nor a junction can be made here")


class _Worker:
    """The worker MCP tools reached the way a model reaches them."""

    def __init__(self, root: Path, tmp_path: Path, allowed: tuple[str, ...] = _ALLOWED) -> None:
        self.ledger = tmp_path / "ledger.jsonl"
        self.key = tmp_path / "ledger.key"
        self.key.write_bytes(b"k" * 32)
        self.server = stdio_fastmcp.FallbackFastMCP("delete")
        worker_tools.register_tools(
            self.server,
            worker_tools.WorkerToolContext(
                task_id="TASK", runner="runner", topic="topic", request_id="request",
                repo=root, authority_repo=root, source_graph_targets=("src/gone.py",),
                session_topic="topic", audit_ledger_path=self.ledger,
                audit_hmac_key_path=self.key, allowed_writes=allowed,
            ),
        )

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        reply = stdio_fastmcp._dispatch(
            self.server.name, self.server._tools, "tools/call",
            {"name": tool, "arguments": arguments},
        )
        assert "isError" not in reply, reply
        return json.loads(reply["content"][0]["text"])

    def verify(self) -> dict[str, Any]:
        return worker_tools.verify_audit_ledger(
            self.ledger, self.key,
            task_id="TASK", runner="runner", topic="topic", request_id="request",
        )


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    return completed.stdout


def _git_repo(tmp_path: Path, name: str) -> Path:
    """A committed repo, or a skip naming the missing capability.

    The worker sandbox (Windows AppContainer) cannot run ``git init``; the
    manifest-based delta test below proves the same delta without Git.
    """
    if shutil.which("git") is None:
        pytest.skip("git is unavailable here")
    root = _repo(tmp_path / name)
    try:
        _git(root, "init", "-q")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "base")
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"git cannot create a repository here: exit {exc.returncode}")
    return root


# -- the tool ---------------------------------------------------------------


def test_delete_removes_an_allowed_file_and_records_a_successful_call(tmp_path):
    root = _repo(tmp_path)
    worker = _Worker(root, tmp_path)

    reply = worker.call(_DELETE, file_path="src/gone.py")

    assert reply["ok"] is True, reply
    assert (reply["path"], reply["deleted"], reply["file_bytes"]) == ("src/gone.py", True, 6)
    assert reply["recorded"] is True
    assert not (root / "src" / "gone.py").exists()
    assert (root / "src" / "kept.py").read_bytes() == b"y = 2\n"
    assert (root / "src").is_dir(), "the parent directory is never removed"
    verification = worker.verify()
    assert verification["entries_tampered"] == 0
    assert verification["successful_call_count_by_tool"]["delete_file"] == 1


def test_a_backslash_path_is_normalized_before_the_scope_check(tmp_path):
    root = _repo(tmp_path)
    reply = _Worker(root, tmp_path).call(_DELETE, file_path="src\\gone.py")
    assert (reply["ok"], reply["path"]) == (True, "src/gone.py")
    assert not (root / "src" / "gone.py").exists()


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("README.md", "semantic_edit_path_not_allowed:README.md"),
        ("../repo/src/gone.py", "semantic_edit_path_escape:../repo/src/gone.py"),
        ("src/../src/gone.py", "semantic_edit_path_escape:src/../src/gone.py"),
        ("C:/repo/src/gone.py", "semantic_edit_path_escape:C:/repo/src/gone.py"),
        ("/src/gone.py", "semantic_edit_path_escape:/src/gone.py"),
        ("", "semantic_edit_path_invalid"),
        (".git/config", "semantic_edit_path_escape:.git/config"),
        (".GIT/config", "worker_delete_private_path:.GIT/config"),
        ("src/pkg/.git/HEAD", "worker_delete_private_path:src/pkg/.git/HEAD"),
        (".aiworkhub/x.json", "worker_delete_private_path:.aiworkhub/x.json"),
        (".AIWorkHub/x.json", "worker_delete_private_path:.AIWorkHub/x.json"),
        ("docs", "semantic_edit_target_invalid:docs"),
        ("src/missing.py", "semantic_edit_target_missing:src/missing.py"),
    ],
)
def test_every_refusal_is_named_and_deletes_nothing(tmp_path, path, reason):
    root = _repo(tmp_path)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

    reply = _Worker(root, tmp_path).call(_DELETE, file_path=path)

    assert (reply["ok"], reply["reason"]) == (False, reason)
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*")) == before


def test_a_read_only_seat_with_no_allowed_writes_deletes_nothing(tmp_path):
    root = _repo(tmp_path)
    reply = _Worker(root, tmp_path, allowed=()).call(_DELETE, file_path="src/gone.py")
    assert (reply["ok"], reply["reason"]) == (False, "semantic_edit_path_not_allowed:src/gone.py")
    assert (root / "src" / "gone.py").exists()


def test_a_symlink_or_junction_parent_is_refused_and_its_target_kept(tmp_path):
    root = _repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim.py").write_bytes(b"keep\n")
    _link_dir(root / "src" / "pkg", outside)

    reply = _Worker(root, tmp_path).call(_DELETE, file_path="src/pkg/victim.py")

    assert (reply["ok"], reply["reason"]) == (
        False, "semantic_edit_symlink_forbidden:src/pkg/victim.py"
    )
    assert (outside / "victim.py").read_bytes() == b"keep\n"


def test_a_file_symlink_is_refused_and_its_target_kept(tmp_path):
    root = _repo(tmp_path)
    outside = tmp_path / "outside.py"
    outside.write_bytes(b"keep\n")
    try:
        (root / "src" / "link.py").symlink_to(outside)
    except OSError:
        pytest.skip("file symlinks are unavailable here")

    reply = _Worker(root, tmp_path).call(_DELETE, file_path="src/link.py")

    assert (reply["ok"], reply["reason"]) == (False, "semantic_edit_symlink_forbidden:src/link.py")
    assert outside.read_bytes() == b"keep\n"
    assert (root / "src" / "link.py").is_symlink()


# -- the delta, required outputs and accept ----------------------------------


def _workspace(repo: Path, path: Path, tmp_path: Path, **kwargs: Any) -> Any:
    return worker_workspace.WorkerWorkspace(
        request_id="req_nf02972", repo=repo, path=path, home=tmp_path / "ws_home",
        allowed_writes=("src/*.py",), workspace_baseline={}, **kwargs,
    )


def test_a_worker_delete_appears_in_the_manifest_candidate_delta(tmp_path):
    """The complete creation-time manifest delta (no Git) carries the delete."""
    root = _repo(tmp_path)
    workspace = _workspace(
        root, root, tmp_path, parent_baseline={},
        tree_baseline=worker_workspace._worktree_manifest(root),
    )
    assert _Worker(root, tmp_path).call(_DELETE, file_path="src/gone.py")["ok"] is True

    assert worker_workspace._manifest_changed_paths(
        workspace, git_phase="nf02972"
    ) == ["src/gone.py"]


def test_a_worker_delete_appears_as_a_deleted_path_in_the_git_delta(tmp_path):
    root = _git_repo(tmp_path, "delta")
    assert _Worker(root, tmp_path).call(_DELETE, file_path="src/gone.py")["ok"] is True
    workspace = _workspace(root, root, tmp_path, parent_baseline={})

    assert worker_workspace.changed_paths(workspace) == ["src/gone.py"]
    assert "D\tsrc/gone.py" in _git(root, "diff", "--name-status", "HEAD")


def test_a_deleted_required_output_counts_as_changed(tmp_path):
    root = _repo(tmp_path)
    parent_hash = worker_workspace._hash_path(root / "src" / "gone.py")
    assert parent_hash is not None
    assert _Worker(root, tmp_path).call(_DELETE, file_path="src/gone.py")["ok"] is True
    workspace = _workspace(root, root, tmp_path, parent_baseline={"src/gone.py": parent_hash})

    records = worker_workspace.validate_required_outputs(workspace, ["src/gone.py"])

    assert records == [{
        "pattern": "src/gone.py", "path": "src/gone.py", "bytes": 0,
        "sha256": None, "unchanged_allowed": False, "deleted": True,
    }]


def test_a_required_output_that_never_existed_is_still_missing(tmp_path):
    root = _repo(tmp_path)
    workspace = _workspace(root, root, tmp_path, parent_baseline={})

    with pytest.raises(worker_workspace.WorkspaceError, match="src/never.py"):
        worker_workspace.validate_required_outputs(workspace, ["src/never.py"])


def test_accept_promotion_applies_the_deletion_to_canonical(tmp_path):
    # promote touches Git only for a path dirty at seed; none is here.
    canonical = _repo(tmp_path / "canonical")
    worktree = _repo(tmp_path / "worktree")
    parent_hash = worker_workspace._hash_path(canonical / "src" / "gone.py")
    assert _Worker(worktree, tmp_path).call(_DELETE, file_path="src/gone.py")["ok"] is True
    workspace = _workspace(
        canonical, worktree, tmp_path, parent_baseline={"src/gone.py": parent_hash},
    )

    promoted = worker_workspace.promote(workspace, ["src/gone.py"])

    assert promoted == ["src/gone.py"]
    assert not (canonical / "src" / "gone.py").exists()
    assert (canonical / "src" / "kept.py").read_bytes() == b"y = 2\n"


# -- exposure and instructions ----------------------------------------------


def test_the_tool_is_registered_everywhere_worker_tools_are_enumerated():
    assert _DELETE in worker_tools.MCP_TOOL_NAMES
    assert _DELETE in instr.WORKER_MCP_TOOL_NAMES
    assert mcp_tool_metadata.MCP_TOOL_PROFILES[_DELETE] == mcp_tool_metadata.MCP_TOOL_PROFILES[
        "aiworkhub_worker_semantic_edit_apply"
    ]
    assert _DELETE in runtime_adapters.OPENCODE_WORKER_MCP_TOOLS
    # A writer-only tool: Claude writers hold it, a read-only reviewer does not.
    claude_name = f"{runtime_adapters._WORKER}delete_file"
    assert claude_name in runtime_adapters.CLAUDE_WRITE_TOOLS
    assert claude_name not in runtime_adapters.CLAUDE_READ_TOOLS
    # Codex: part of the fail-closed code-worker contract and enabled by default.
    assert _DELETE in worker_tools.resolve_codex_enabled_tools(
        worker_tools.MCP_TOOL_NAMES, quality_review_bound=False
    )
    with pytest.raises(worker_tools.WorkerToolError, match="delete_file"):
        worker_tools.require_codex_code_worker_tool_contract(
            tuple(name for name in worker_tools.MCP_TOOL_NAMES if name != _DELETE)
        )


def test_the_tool_schema_takes_one_file_path_and_no_bare_path(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    listed = stdio_fastmcp._dispatch(worker.server.name, worker.server._tools, "tools/list", {})
    schema = {tool["name"]: tool for tool in listed["tools"]}[_DELETE]["inputSchema"]
    assert set(schema["properties"]) == {"file_path"}
    assert schema["required"] == ["file_path"]


def test_worker_guidance_names_the_delete_tool_for_every_adapter():
    for adapter in ("claude_cli", "codex_cli"):
        policy = instr.render_worker_runtime_policy(adapter)
        assert _DELETE in policy, adapter
        assert "deleting a file (rm, del, Remove-Item, git rm)" in policy, adapter
