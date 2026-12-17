"""NF-2026-02772: the untracked canonical delta never seeds the import closure.

A hosted repository carrying a large untracked reference snapshot (one file of
which has an unresolvable import and one that does not even parse) must still
build the combined validation tree for a card that touched only C sources.  The
untracked delta is overlaid byte-for-byte; only the closure skips it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from aiworkhub import worker_workspace as ww
from aiworkhub.worker_workspace import (
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)

_UNTRACKED_COUNT = 60


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _untracked_snapshot(repo: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for index in range(_UNTRACKED_COUNT):
        relative = f"reference/snap_{index:03d}.py"
        files[relative] = f"VALUE_{index} = {index}\n".encode("utf-8")
    files["reference/snap_000.py"] = b"import nonexistent_module_nf02772\n"
    files["reference/snap_001.py"] = b"def broken(:\n"
    files["reference/snap_002.py"] = b"from . import snap_001\nfrom .missing import x\n"
    for relative, payload in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    return files


def test_untracked_canonical_delta_is_overlaid_but_never_seeds_import_closure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / "src").mkdir()
    (repo / "src" / "native.c").write_bytes(b"int native(void) { return 1; }\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_bytes(b"")
    (repo / "pkg" / "tracked.py").write_bytes(b"VALUE = 1\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_native.py").write_bytes(b"def test_ok():\n    assert True\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")

    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["src/native.c"],
        "read_first": [],
        "immutable_inputs": [],
        "required_outputs": [],
        "validation": ["python -m pytest tests/test_native.py -q"],
    }
    candidate = create_workspace(repo, "candidate_nf02772", card, "validation")
    try:
        (candidate.path / "src" / "native.c").write_bytes(
            b"int native(void) { return 2; }\n"
        )
        # Concurrent canonical state: one tracked edit plus a large untracked
        # reference snapshot nobody declared or imports.
        (repo / "pkg" / "tracked.py").write_bytes(b"VALUE = 2\n")
        untracked = _untracked_snapshot(repo)
        assert len(untracked) >= 50

        original = ww._resolve_local_python_imports
        seen_seeds: list[set[str]] = []

        def _spy(source_root, seeds, *args, **kwargs):
            seen_seeds.append({str(value) for value in seeds})
            return original(source_root, seeds, *args, **kwargs)

        monkeypatch.setattr(ww, "_resolve_local_python_imports", _spy)

        combined, evidence = create_combined_validation_workspace(
            candidate,
            card,
            ["src/native.c"],
        )
        try:
            # The closure ran (a vacuous pass is not evidence) and never saw
            # the untracked delta, while the tracked delta keeps today's seed.
            assert seen_seeds
            all_seeds = set().union(*seen_seeds)
            assert all_seeds.isdisjoint(untracked)
            assert "pkg/tracked.py" in all_seeds
            # Fail closed: every untracked delta file is overlaid byte-for-byte.
            for relative, payload in untracked.items():
                assert (combined.path / relative).read_bytes() == payload, relative
            assert (combined.path / "pkg" / "tracked.py").read_bytes() == b"VALUE = 2\n"
            assert (combined.path / "src" / "native.c").read_bytes() == (
                b"int native(void) { return 2; }\n"
            )
            assert set(untracked) <= set(evidence["canonical_delta_paths"])
            assert "pkg/tracked.py" in evidence["canonical_delta_paths"]
            assert evidence["observed_candidate_paths"] == ["src/native.c"]
            assert evidence["candidate_paths"] == ["src/native.c"]
            # The returned validation tree keeps the same union write scope.
            assert set(untracked) <= set(combined.allowed_writes)
        finally:
            cleanup_workspace(combined.repo, combined.path, combined.home)
    finally:
        cleanup_workspace(candidate.repo, candidate.path, candidate.home)
