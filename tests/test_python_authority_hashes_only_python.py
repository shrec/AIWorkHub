"""The per-row Python authority hashes the recorded ``.py`` files and nothing else.

Every declared validation row asks for this authority, so hashing the whole tree
(images, databases, build output) each time was disk work whose answer nobody read.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402


def test_only_recorded_python_files_are_hashed_and_every_state_is_kept(tmp_path, monkeypatch) -> None:
    files = ("pkg/same.py", "pkg/edited.py", "pkg/gone.py", "pkg/carried.py", "data/big.bin", "notes.md")
    for relative in files:
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_bytes(b"one\n")
    baseline = worker_workspace._worktree_manifest(tmp_path)
    assert set(baseline) == set(files)
    (tmp_path / "pkg/edited.py").write_bytes(b"two\n")
    (tmp_path / "pkg/gone.py").unlink()
    (tmp_path / "pkg/fresh.py").write_bytes(b"new\n")
    (tmp_path / "data/big.bin").write_bytes(b"rewritten\n")
    (tmp_path / "data/fresh.bin").write_bytes(b"new\n")
    workspace = SimpleNamespace(
        path=tmp_path,
        tree_baseline=baseline,
        # Retained predecessor bytes: equal to the tree baseline, not to the parent.
        parent_baseline={"pkg/carried.py": "file:644:other"},
        inherited_rework_paths=("pkg/carried.py",),
    )
    hashed: list[str] = []
    real = worker_workspace._hash_path
    monkeypatch.setattr(
        worker_workspace, "_hash_path",
        lambda path: hashed.append(path.relative_to(tmp_path).as_posix()) or real(path),
    )

    rows = worker_workspace._python_candidate_authority_rows(workspace)

    assert {row["path"]: row["state"] for row in rows} == {
        "pkg/carried.py": "modified",
        "pkg/edited.py": "modified",
        "pkg/fresh.py": "added",
        "pkg/gone.py": "deleted",
    }
    assert sorted(hashed) == ["pkg/carried.py", "pkg/edited.py", "pkg/same.py"]
