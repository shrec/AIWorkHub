from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

from aiworkhub.worker_workspace import (
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_combined_tree_contains_current_canonical_delta_and_candidate(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    (repo / "shared.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    worktree_root = tmp_path / "worktrees"
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(worktree_root))
    card = {
        "allowed_writes": ["shared.txt", "feature.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_request", card, "validation")
    try:
        (candidate.path / "shared.txt").write_text("candidate\n", encoding="utf-8")
        (candidate.path / "feature.txt").write_text("new\n", encoding="utf-8")
        (repo / "base.txt").write_text("concurrent canonical\n", encoding="utf-8")

        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["shared.txt", "feature.txt"],
        )
        try:
            assert (combined.path / "base.txt").read_text(encoding="utf-8") == (
                "concurrent canonical\n"
            )
            assert (combined.path / "shared.txt").read_text(encoding="utf-8") == (
                "candidate\n"
            )
            assert (combined.path / "feature.txt").read_text(encoding="utf-8") == "new\n"
            # NF-2026-02952: the tree's provisioning record; absent config is full.
            tree_record = evidence.pop("validation_tree")
            assert tree_record["validation_checkout"] == "full"
            assert tree_record["files"] >= 2 and tree_record["bytes"] > 0
            assert evidence == {
                "schema_id": "aiworkhub.combined_tree.v1",
                "candidate_paths": ["feature.txt", "shared.txt"],
                "canonical_delta_paths": ["base.txt"],
                "observed_candidate_paths": ["feature.txt", "shared.txt"],
                "candidate_paths_already_in_canonical": [],
                "merged_paths": {},
                "workspace_prepare": {
                    "schema_id": "aiworkhub.workspace_prepare.v1",
                    "status": "not_configured",
                },
            }
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_combined_tree_accepts_candidate_bytes_already_in_canonical(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "shared.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["shared.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_duplicate_request", card, "validation")
    try:
        (candidate.path / "shared.txt").write_text("same fix\n", encoding="utf-8")
        (repo / "shared.txt").write_text("same fix\n", encoding="utf-8")
        os.chmod(candidate.path / "shared.txt", 0o600)
        os.chmod(repo / "shared.txt", 0o664)

        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["shared.txt"],
        )
        try:
            assert (combined.path / "shared.txt").read_text(encoding="utf-8") == (
                "same fix\n"
            )
            assert evidence["observed_candidate_paths"] == []
            assert evidence["candidate_paths_already_in_canonical"] == ["shared.txt"]
            assert evidence["canonical_delta_paths"] == ["shared.txt"]
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_combined_tree_imports_unchanged_tracked_module_outside_sparse_card(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    pkg = repo / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    # Unchanged tracked helper module that no card input references.  It is
    # outside the sparse candidate/import closure, so before the full-union fix
    # it was absent from the combined worktree and ``import`` failed with
    # "No module named ..." exactly as the NF554 acceptance reported.
    (pkg / "declared_invariants.py").write_text(
        "VALUE = 'union'\n", encoding="utf-8"
    )
    (pkg / "feature.py").write_text("old = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["pkg/feature.py"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
        "checkout": "sparse",
    }
    candidate = create_workspace(repo, "candidate_union_request", card, "validation")
    try:
        (candidate.path / "pkg" / "feature.py").write_text(
            "old = 2\n", encoding="utf-8"
        )
        # The unchanged helper is genuinely absent from the sparse candidate
        # tree; the combined workspace must materialize it from the union.
        assert not (candidate.path / "pkg" / "declared_invariants.py").exists()

        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["pkg/feature.py"],
        )
        try:
            assert (combined.path / "pkg" / "declared_invariants.py").is_file()
            # The unchanged helper is not misreported as a candidate change.
            assert evidence["observed_candidate_paths"] == ["pkg/feature.py"]
            # Real subprocess import from the union, mirroring the canonical
            # ``python -m`` acceptance check that a mock would bypass.
            env = dict(os.environ)
            env["PYTHONPATH"] = str(combined.path)
            proc = subprocess.run(
                [sys.executable, "-c", "import pkg.declared_invariants"],
                cwd=combined.path,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert proc.returncode == 0, proc.stderr
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_combined_tree_preserves_current_canonical_deletion(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "removed.txt").write_text("remove me\n", encoding="utf-8")
    (repo / "candidate.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["candidate.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_delete_request", card, "validation")
    try:
        (candidate.path / "candidate.txt").write_text("new\n", encoding="utf-8")
        (repo / "removed.txt").unlink()
        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["candidate.txt"],
        )
        try:
            assert not (combined.path / "removed.txt").exists()
            assert evidence["canonical_delta_paths"] == ["removed.txt"]
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_combined_tree_skips_untracked_nested_worktree(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "candidate.txt").write_text("old\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    # NF-2026-01391: an unrelated untracked nested worktree (a Claude Code agent
    # worktree) is one ``dir/`` row of git's untracked listing.
    _git(repo, "worktree", "add", "--detach", ".claude/worktrees/agent-x")
    (repo / "loose.txt").write_text("loose\n", encoding="utf-8")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["candidate.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    candidate = create_workspace(repo, "candidate_nested_request", card, "validation")
    try:
        (candidate.path / "candidate.txt").write_text("new\n", encoding="utf-8")
        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["candidate.txt"],
        )
        try:
            assert evidence["canonical_delta_paths"] == ["loose.txt"]
            assert (combined.path / "loose.txt").read_text(encoding="utf-8") == "loose\n"
            assert not (combined.path / ".claude").exists()
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)


def test_combined_tree_never_rematerializes_rework_predecessor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    # NF-2026-01735: the predecessor changed P and Q; the rework restored P to
    # canonical and kept Q.  The combined tree must not re-inherit P.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    (repo / "P.txt").write_text("canonical p\n", encoding="utf-8")
    (repo / "Q.txt").write_text("canonical q\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    base_card = {
        "allowed_writes": ["P.txt", "Q.txt"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
    }
    predecessor = create_workspace(repo, "predecessor", base_card, "validation")
    successor = None
    try:
        (predecessor.path / "P.txt").write_text("predecessor p\n", encoding="utf-8")
        (predecessor.path / "Q.txt").write_text("predecessor q\n", encoding="utf-8")
        card = {
            **base_card,
            "rework_predecessor": {
                "schema_id": "aiworkhub.rework_predecessor.v1",
                "request_id": "predecessor",
                "workspace": predecessor.as_metadata(),
                "changed_path_hashes": {
                    relative: hashlib.sha256(
                        (predecessor.path / relative).read_bytes()
                    ).hexdigest()
                    for relative in ("P.txt", "Q.txt")
                },
            },
        }
        successor = create_workspace(repo, "successor", card, "validation")
        assert (successor.path / "P.txt").read_text(encoding="utf-8") == (
            "predecessor p\n"
        )
        (successor.path / "P.txt").write_text("canonical p\n", encoding="utf-8")

        combined, evidence = create_combined_validation_workspace(
            successor,
            card,
            ["Q.txt"],
        )
        try:
            assert evidence["observed_candidate_paths"] == ["Q.txt"]
            assert (combined.path / "P.txt").read_text(encoding="utf-8") == (
                "canonical p\n"
            )
            assert (combined.path / "Q.txt").read_text(encoding="utf-8") == (
                "predecessor q\n"
            )
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        if successor is not None:
            cleanup_workspace(successor.repo, successor.path, successor.home)
        cleanup_workspace(predecessor.repo, predecessor.path, predecessor.home)
