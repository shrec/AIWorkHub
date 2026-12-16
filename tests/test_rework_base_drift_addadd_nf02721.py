"""NF-2026-02721: a regular-file add/add base drift goes to the conflict notice."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_workspace  # noqa: E402

ADDED = "src/x.py"
NOTICE_NAME = "rework_base_drift_conflict.json"
PREDECESSOR_BYTES = b"def predecessor():\n    return 'predecessor'\n"
MAIN_BYTES = b"def canonical():\n    return 'canonical'\n"
_REPLAY_CARD = {"validation_only_replay_authorization": {"granted": True}}


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        shell=False,
    )


def _commit(repo: Path, files: dict[str, bytes], message: str) -> None:
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        assert _git(repo, "add", relative).returncode == 0
    assert _git(repo, "commit", "-q", "-m", message).returncode == 0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    root = tmp_path / "parent"
    root.mkdir(parents=True)
    assert _git(root, "init", "-q").returncode == 0
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Rework AddAdd Tests").returncode == 0
    assert _git(root, "config", "core.autocrlf", "false").returncode == 0
    # The predecessor base does NOT contain src/x.py.
    _commit(root, {"README.md": b"base\n"}, "base")
    return root


def _seed(
    repo: Path, main_bytes: bytes, extra_card: dict | None = None
) -> worker_workspace.WorkerWorkspace:
    """Predecessor adds src/x.py; canonical main then adds its own src/x.py."""
    scope = {"allowed_writes": [ADDED]}
    predecessor = worker_workspace.create_workspace(
        repo, "addadd-predecessor", scope, "validation"
    )
    try:
        added = predecessor.path / ADDED
        added.parent.mkdir(parents=True, exist_ok=True)
        added.write_bytes(PREDECESSOR_BYTES)
        rework: dict[str, object] = {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": "addadd-predecessor",
            "task_id": "task-1",
            "claim_epoch": 1,
            "workspace": predecessor.as_metadata(),
            "changed_path_hashes": {ADDED: hashlib.sha256(PREDECESSOR_BYTES).hexdigest()},
        }
        _commit(repo, {ADDED: main_bytes}, "canonical adds the same path")
        return worker_workspace.create_workspace(
            repo,
            "addadd-successor",
            {**scope, "rework_predecessor": rework, **(extra_card or {})},
            "validation",
        )
    finally:
        worker_workspace.cleanup_workspace(repo, predecessor.path, predecessor.home)


def _notice_path(successor: worker_workspace.WorkerWorkspace) -> Path:
    return successor.home / "task_mcp_worker_runtime" / NOTICE_NAME


def test_add_add_provisions_main_bytes_and_notice_with_added_file_diff(
    tmp_path: Path, repo: Path
) -> None:
    successor = _seed(repo, MAIN_BYTES)
    try:
        assert (successor.path / ADDED).read_bytes() == MAIN_BYTES
        notice = json.loads(_notice_path(successor).read_text(encoding="utf-8"))
        assert notice["notice"] == f"rework_base_drift_conflict:{ADDED}"
        assert notice["paths"] == [ADDED]
        (entry,) = notice["conflicts"]
        assert entry["path"] == ADDED
        diff = entry["predecessor_diff"]
        assert f"--- a/{ADDED}" in diff and f"+++ b/{ADDED}" in diff
        assert "@@ -0,0 +1,2 @@" in diff  # an added-file diff from empty
        for line in PREDECESSOR_BYTES.decode("utf-8").splitlines():
            assert f"+{line}" in diff
        assert "canonical" not in diff
        assert not [p for p in successor.path.rglob("*") if p.name == NOTICE_NAME]
        assert set(worker_workspace.enforce_scope(successor)) <= {ADDED}
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    assert (repo / ADDED).read_bytes() == MAIN_BYTES


def test_add_add_without_notice_home_still_refuses(tmp_path: Path, repo: Path) -> None:
    with pytest.raises(
        worker_workspace.WorkspaceError, match=f"^rework_base_drift:{ADDED}$"
    ):
        _seed(repo, MAIN_BYTES, extra_card=_REPLAY_CARD)
    assert not list(tmp_path.rglob(NOTICE_NAME))


def test_identical_add_add_is_a_clean_merge_without_notice(
    tmp_path: Path, repo: Path
) -> None:
    successor = _seed(repo, PREDECESSOR_BYTES)
    try:
        assert (successor.path / ADDED).read_bytes() == PREDECESSOR_BYTES
        assert not _notice_path(successor).exists()
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
