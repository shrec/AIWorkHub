"""Tracked dot-paths are readable; only real private state is private (NF-2026-01120).

``worker_workspace._is_private_repository_path`` refuses every path with a
dot-prefixed component, so a CI card's reviewer could not read
``.github/workflows/*.yml`` through Source Graph.  READ authority now uses the
separate ``private_repository_paths.is_private_read_path`` (genuine private
state only) at its three read-side call sites in ``worker_ai_tools_mcp``;
materialization -- seeding, ``validation_inputs.json`` hydration and gate
seeding -- keeps the broad dot rule unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import private_repository_paths as prp
from aiworkhub import repository_state
from aiworkhub import source_graph
from aiworkhub import validation_inputs
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub import worker_workspace as ww
from aiworkhub import worker_workspace_gate_seed as gate_seed

_WORKFLOW = ".github/workflows/x.yml"
_WORKFLOW_BODY = b"name: ci_marker_nf01120\non: [push]\njobs: {}\n"

PRIVATE = [
    ".git",
    ".git/config",
    ".git/objects/ab/cdef",
    "sub/.git",
    ".aiworkhub/x",
    ".aiworkhub/project.json",
    ".aiworkhub/runtime/worktrees/x/worktree/a.py",
    ".scratch/notes.md",
    ".env",
    "src/.env",
    ".env.local",
    ".env.production",
    ".venv/x",
    ".venv/bin/python",
    ".venv311/lib/site.py",
    ".tox/py311/bin/python",
    ".git-credentials",
    ".netrc",
    "config/.pypirc",
    ".credentials.json",
    ".ssh/id_ed25519",
    "sub/.ssh/id_rsa",
    ".npmrc",
    ".aws/credentials",
    ".kube/config",
    ".docker/config.json",
    ".pgpass",
    ".htpasswd",
    ".dockercfg",
    ".git./config",
    ".aiworkhub /x",
    ".env.",
]

NOT_PRIVATE = [
    _WORKFLOW,
    ".github/workflows/ci.yml",
    ".github/CODEOWNERS",
    ".gitignore",
    ".gitattributes",
    ".gitmodules",
    ".editorconfig",
    ".pre-commit-config.yaml",
    ".vscode/settings.json",
    "src/aiworkhub/worker_workspace.py",
    "docs/env.md",
    "environment.yml",
    "venv_notes.md",
    "github/workflows/x.yml",
]


@pytest.fixture(autouse=True)
def _isolated_caches():
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()
    yield
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()


# ---------------------------------------------------------------------------
# The READ predicate.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", PRIVATE)
def test_genuine_private_state_is_private_to_read(path: str) -> None:
    assert prp.is_private_read_path(path) is True


@pytest.mark.parametrize("path", NOT_PRIVATE)
def test_tracked_project_paths_are_readable(path: str) -> None:
    assert prp.is_private_read_path(path) is False


@pytest.mark.parametrize(
    "path", [".GIT/config", ".AiWorkHub/x", ".ENV", ".Env.Local", ".VENV/x"],
)
def test_private_components_compare_casefolded(path: str) -> None:
    assert prp.is_private_read_path(path) is True


def test_materialization_keeps_the_broad_dot_rule() -> None:
    # Seeding, validation_inputs hydration and gate seeding are unchanged.
    assert ww._is_private_repository_path(".github/workflows/ci.yml") is True
    for path in PRIVATE + NOT_PRIVATE:
        if prp.is_private_read_path(path):
            assert ww._is_private_repository_path(path) is True, path
    assert ww._is_private_repository_path("src/aiworkhub/x.py") is False


# ---------------------------------------------------------------------------
# Source Graph read gate.
# ---------------------------------------------------------------------------

def _worker_ctx(tmp_path: Path) -> w.WorkerToolContext:
    authority = tmp_path / "authority"
    workspace = tmp_path / "workspace"
    files = {
        "src/existing.py": b"def existing_nf01120():\n    return 1\n",
        _WORKFLOW: _WORKFLOW_BODY,
    }
    for root in (authority, workspace):
        root.mkdir()
        for relative, data in files.items():
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_bytes(data)
    repository_state.bootstrap_repository(authority)
    repository_state.bootstrap_repository(workspace)
    source_graph.build_index(authority, incremental=False)
    return w.WorkerToolContext(
        task_id="nf01120-task",
        runner="runner",
        topic="task_mcp",
        request_id="nf01120-request",
        repo=workspace,
        authority_repo=authority,
        source_graph_targets=(),
        allowed_writes=("src/existing.py",),
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
    )


def test_worker_reads_a_tracked_github_workflow(tmp_path: Path) -> None:
    ctx = _worker_ctx(tmp_path)
    assert ctx.repository_read_authority is False
    assert w._source_graph_read_refusal(ctx, _WORKFLOW) is None
    served = w.source_graph_query(
        ctx, mode="file", query=_WORKFLOW, target=_WORKFLOW, budget=16,
    )
    assert served["ok"] is True, served
    assert served["hit_count"] + served.get("fallback_hit_count", 0) >= 1, served


@pytest.mark.parametrize(
    "path",
    [".git/config", ".aiworkhub/project.json", ".aiworkhub/runtime/x", ".env",
     ".env.local", ".venv/x", "sub/.ssh/id_rsa", ".scratch/notes.md",
     ".scratch/deep/x.py"],
)
def test_worker_private_state_is_still_refused(tmp_path: Path, path: str) -> None:
    ctx = _worker_ctx(tmp_path)
    assert w._source_graph_read_refusal(ctx, path) == "private_repository_path"
    refused = w.source_graph_query(ctx, mode="file", query=path, target=path)
    assert refused["ok"] is False
    assert refused["reason"] == "target_not_allowed"
    assert refused["excluded_reason"] == "private_repository_path"


@pytest.mark.parametrize(
    "path", [".github/workflows/ci.yml", ".gitignore", ".vscode/settings.json"],
)
def test_worker_read_gate_admits_tracked_dot_paths(tmp_path: Path, path: str) -> None:
    ctx = _worker_ctx(tmp_path)
    assert w._source_graph_read_refusal(ctx, path) is None


def test_windows_aliases_fold_onto_the_narrowed_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import platform_io

    ctx = _worker_ctx(tmp_path)
    monkeypatch.setattr(platform_io, "is_windows", lambda *_a, **_k: True)
    for path in (".GIT/config", ".git./config", ".AIWORKHUB/x", ".ENV", ".Scratch/a"):
        assert w._source_graph_read_refusal(ctx, path) == "private_repository_path", path
    assert w._source_graph_read_refusal(ctx, ".GITHUB/workflows/x.yml") is None


@pytest.mark.parametrize(
    "path",
    [".env::$DATA", ".env:x", ".git::$INDEX_ALLOCATION/config",
     ".aiworkhub:x/project.json", ".scratch:s/a"],
)
def test_ntfs_stream_suffix_folds_onto_private_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    from aiworkhub import platform_io

    ctx = _worker_ctx(tmp_path)
    monkeypatch.setattr(platform_io, "is_windows", lambda *_a, **_k: True)
    assert w._source_graph_read_refusal(ctx, path) == "private_repository_path"


def test_ntfs_stream_suffix_on_tracked_dot_path_stays_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ".github:x" opens a stream of ".github", which is tracked and readable,
    # so the stream-stripped component is not private and nothing else denies it.
    from aiworkhub import platform_io

    ctx = _worker_ctx(tmp_path)
    monkeypatch.setattr(platform_io, "is_windows", lambda *_a, **_k: True)
    assert w._source_graph_read_refusal(ctx, ".github:x/workflows/ci.yml") is None


# ---------------------------------------------------------------------------
# Materialization callers keep the broad rule.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", [".git/config", ".aiworkhub/project.json", ".env"])
def test_quality_gate_input_still_refuses_private_state(tmp_path: Path, raw: str) -> None:
    target = tmp_path / raw
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"secret\n")
    with pytest.raises(ww.WorkspaceError, match="quality_gate_input_missing"):
        gate_seed._validated_input(tmp_path, raw)


def test_validation_inputs_keep_refusing_dot_patterns(tmp_path: Path) -> None:
    config = tmp_path / validation_inputs.CONFIG_RELATIVE_PATH
    config.parent.mkdir(parents=True)
    config.write_text(
        json.dumps({
            "schema_id": validation_inputs.SCHEMA_ID,
            "include": [".github/fixtures/**"],
        }),
        encoding="utf-8",
    )
    with pytest.raises(ww.WorkspaceError, match="validation_inputs_private_pattern"):
        validation_inputs._declared_input_paths(tmp_path)
