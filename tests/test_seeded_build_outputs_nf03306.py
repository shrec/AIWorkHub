"""NF-2026-03306: a seeded program the card's own build rewrote is not candidate delta."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from aiworkhub import validation_inputs, worker_workspace
from aiworkhub.worker_workspace import (
    changed_paths,
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)
from aiworkhub.worker_workspace_appcontainer_cmake import git_ignore_reason

EXE = "out/build/default/app.exe"
FEATURE = "pkg/feature.py"
CARD = {
    "allowed_writes": [FEATURE, "out/**"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
    "checkout": "sparse",
    "validation": ["python -c \"print('probe')\""],
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture()
def old_card(tmp_path: Path, monkeypatch):
    """``make(request_id, card)``: a workspace the way a version that seeded programs made it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / ".gitignore").write_text("out/\n.aiworkhub/runtime/\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / FEATURE).write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    (repo / EXE).parent.mkdir(parents=True)
    (repo / EXE).write_bytes(b"MZ canonical")
    validation_inputs.remember_inputs(repo, [EXE])
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    made = []

    def make(request_id: str, card: dict, *, seeds_programs: bool = True):
        with monkeypatch.context() as patch:
            if seeds_programs:
                patch.setattr(validation_inputs, "_in_build_output", lambda *_args: False)
            workspace = create_workspace(repo, request_id, card, "validation")
        made.append(workspace)
        return workspace

    yield make
    for workspace in made:
        cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def _work_and_build(workspace) -> None:
    (workspace.path / FEATURE).write_text("VALUE = 2\n", encoding="utf-8")
    (workspace.path / EXE).write_bytes(b"MZ rebuilt by the card")


def _assert_build_dir_is_grantable(workspace, card: dict) -> None:
    combined, _record = create_combined_validation_workspace(
        workspace, card, changed_paths(workspace)
    )
    try:
        assert git_ignore_reason(combined.path, "out/build/default") is None
    finally:
        cleanup_workspace(combined.repo, combined.path, combined.home)


def test_a_rebuilt_program_is_not_delta_and_the_build_dir_keeps_its_grant(old_card) -> None:
    workspace = old_card("nf03306", CARD)
    assert EXE in workspace.workspace_baseline
    _work_and_build(workspace)
    assert changed_paths(workspace) == [FEATURE]
    assert worker_workspace._manifest_changed_paths(workspace, git_phase="test") == [FEATURE]
    _assert_build_dir_is_grantable(workspace, CARD)


def test_a_rework_that_replays_a_saved_program_heals(old_card) -> None:
    first = old_card("nf03306a", CARD)
    _work_and_build(first)
    saved = {
        path: hashlib.sha256((first.path / path).read_bytes()).hexdigest()
        for path in (FEATURE, EXE)
    }
    card = {
        **CARD,
        "rework_predecessor": {
            "request_id": first.request_id,
            "workspace": first.as_metadata(),
            "changed_path_hashes": saved,
        },
    }
    rework = old_card("nf03306b", card, seeds_programs=False)
    assert EXE in rework.inherited_rework_paths
    assert changed_paths(rework) == [FEATURE]
    _assert_build_dir_is_grantable(rework, card)


@pytest.mark.parametrize("why", ["declared_exactly", "not_learned", "not_ignored"])
def test_a_deliberate_output_stays_delta(old_card, why: str) -> None:
    card = {**CARD, "allowed_writes": [FEATURE, EXE]} if why == "declared_exactly" else CARD
    workspace = old_card(f"nf03306_{why}", card)
    _work_and_build(workspace)
    if why == "not_learned":
        (workspace.repo / validation_inputs.LEARNED_RELATIVE_PATH).unlink()
    if why == "not_ignored":
        (workspace.path / ".gitignore").write_text(".aiworkhub/runtime/\n", encoding="utf-8")
    assert EXE in changed_paths(workspace)
