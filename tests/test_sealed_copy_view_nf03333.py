"""NF-2026-03333: a refused candidate names its kept sealed rework delta."""

from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage as hvs
from aiworkhub import rework_delta_artifact as rda
from aiworkhub import sealed_copy_view as scv
from aiworkhub import storage_retention
from aiworkhub import worker_workspace as ww

REQUEST = "req_nf03333_0001"
OTHER = "req_nf03333_0002"


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        [
            "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args,
        ],
        cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
    )
    return completed.stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _write(root / ".gitignore", "__pycache__/\n.aiworkhub/\n")
    _write(root / "src/pkg/mod.py", "def f():\n    return 1\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.setenv(ww.RUNTIME_ROOT_ENV, str(_runtime(root)))
    return root


def _runtime(root: Path) -> Path:
    return (root.parent / "rt").resolve()


def _seal(root: Path, request_id: str, epoch: int, entries: list) -> dict[str, str]:
    return rda.seal_rework_delta_artifact(
        root, "task_nf03333", request_id, epoch, entries, _runtime(root) / "rework_deltas"
    )


def _tree_state(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(item): (item.stat().st_mtime_ns, item.stat().st_size)
        for item in sorted(root.rglob("*"))
    }


def test_sealed_copy_named_with_highest_epoch(repo: Path) -> None:
    _seal(repo, REQUEST, 1, [("src/pkg/mod.py", b"v1")])
    newest = _seal(repo, REQUEST, 2, [("src/pkg/mod.py", b"v2"), ("src/pkg/gone.py", None)])

    view = hvs.manager_candidate_tree_view(repo, REQUEST)

    assert view["ok"] is False
    assert view["error"] == hvs.TREE_NOT_RETAINED
    sealed = view["sealed_copy"]
    assert sealed["path"] == newest["path"]
    assert sealed["sha256"] == newest["digest"]
    assert sealed["task_id"] == "task_nf03333"
    assert sealed["claim_epoch"] == 2
    assert sealed["files_total"] == 2
    assert sealed["how_to_read"] == scv.SEALED_COPY_HOW_TO_READ
    assert sealed["files"] == [
        {
            "path": "src/pkg/gone.py", "deleted": True, "sha256": None, "size": None,
        },
        {
            "path": "src/pkg/mod.py",
            "deleted": False,
            "sha256": hashlib.sha256(b"v2").hexdigest(),
            "size": 2,
        },
    ]
    sealed_at = datetime.fromisoformat(sealed["sealed_at"])
    kept = datetime.fromisoformat(sealed["kept_at_least_until"])
    assert (kept - sealed_at).total_seconds() == storage_retention.JANITOR_MIN_AGE_SECONDS


def test_other_request_gives_no_field(repo: Path) -> None:
    _seal(repo, OTHER, 1, [("src/pkg/mod.py", b"other")])

    view = hvs.manager_candidate_tree_view(repo, REQUEST)

    assert view["ok"] is False
    assert view["error"] == hvs.TREE_NOT_RETAINED
    assert "sealed_copy" not in view


def test_changed_bytes_give_no_field(repo: Path) -> None:
    sealed = _seal(repo, REQUEST, 1, [("src/pkg/mod.py", b"v1")])
    artifact = Path(sealed["path"])
    artifact.write_bytes(artifact.read_bytes() + b"\n")

    view = hvs.manager_candidate_tree_view(repo, REQUEST)

    assert view["error"] == hvs.TREE_NOT_RETAINED
    assert "sealed_copy" not in view


def test_missing_or_empty_directory_gives_no_field(repo: Path) -> None:
    assert "sealed_copy" not in hvs.manager_candidate_tree_view(repo, REQUEST)

    (_runtime(repo) / "rework_deltas").mkdir(parents=True)

    view = hvs.manager_candidate_tree_view(repo, REQUEST)
    assert view["error"] == hvs.TREE_NOT_RETAINED
    assert "sealed_copy" not in view


def test_invalid_request_id_gives_no_field(repo: Path) -> None:
    _seal(repo, REQUEST, 1, [("src/pkg/mod.py", b"v1")])

    view = hvs.manager_candidate_tree_view(repo, "../escape")

    assert "sealed_copy" not in view


def test_view_changes_no_file_or_time(repo: Path) -> None:
    _seal(repo, REQUEST, 1, [("src/pkg/mod.py", b"v1")])
    before = _tree_state(_runtime(repo))

    hvs.manager_candidate_tree_view(repo, REQUEST)

    assert _tree_state(_runtime(repo)) == before
