"""NF-2026-01038: dirty-at-seed refuses before validation; a committed seed promotes.

(a) accept on a candidate that edits a dirty-at-seed path refuses with
    ``promotion_canonical_dirty_at_seed`` before any declared validation runs;
(b) the owner later commits exactly the seeded bytes -> promotion succeeds;
(c) the seeded bytes are still uncommitted -> still refused;
(d) HEAD holds different bytes than the seed -> still refused;
(e) a failed HEAD-blob probe keeps the refusal (fail closed).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import dirty_canonical_seed  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import process_launcher_validation  # noqa: E402
from aiworkhub import promotion_conflict_detail as pcd  # noqa: E402
from aiworkhub import worker_workspace  # noqa: E402

F = "include/shared.h"
INPUT = "read/input.txt"
COMMITTED = b"#define SHARED 1\n"
OWNER = b"#define SHARED 1\n#define OWNER_UNCOMMITTED 2\n"
WORKER = OWNER + b"#define WORKER 3\n"
CODE = dirty_canonical_seed.DIRTY_AT_SEED_CODE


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


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_git_cwd_or_skip: None) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "tests@example.invalid"),
        ("config", "user.name", "Task MCP Tests"),
        ("config", "core.autocrlf", "false"),
        ("config", "commit.gpgsign", "false"),
    ):
        assert _git(root, *args).returncode == 0
    for relative, data in ((F, COMMITTED), (INPUT, b"input-v1\n")):
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_bytes(data)
    assert _git(root, "add", F, INPUT).returncode == 0
    assert _git(root, "commit", "-qm", "fixture").returncode == 0
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    return root


def _commit(repo: Path, data: bytes) -> None:
    (repo / F).write_bytes(data)
    assert _git(repo, "add", F).returncode == 0
    step = _git(repo, "commit", "-qm", "owner commit")
    assert step.returncode == 0, step.stderr


def _dirty_workspace(repo: Path, request_id: str) -> Any:
    (repo / F).write_bytes(OWNER)
    card = {"allowed_writes": [F], "read_first": [INPUT]}
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")
    assert workspace.dirty_at_seed == (F,)
    (workspace.path / F).write_bytes(WORKER)
    assert worker_workspace.enforce_scope(workspace) == [F]
    return workspace


def _assert_dirty_refusal(workspace: Any) -> None:
    with pytest.raises(worker_workspace.WorkspaceError) as raised:
        worker_workspace.promote(workspace, [F])
    assert str(raised.value).startswith(f"{CODE}:{F}:")
    early = accept_review._dirty_at_seed_refusal(workspace, [F])
    assert early is not None and early["error_class"] == "promotion_conflict"
    assert early == pcd.promotion_conflict_reply(str(raised.value))


# ---- (a) accept refuses before any declared validation ----------------------


def _accept_harness() -> Any:
    path = Path(__file__).resolve().parent / "test_process_launcher_accept_review.py"
    spec = importlib.util.spec_from_file_location("_nf01038_accept_harness", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_accept_refuses_dirty_at_seed_before_any_validation_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _accept_harness()
    dirty = harness._SUPPLEMENTAL_CHANGED[0]
    # The target workspace recorded ``dirty`` as dirty at seed with a seeded
    # canonical hash that matches neither current canonical nor the candidate.
    monkeypatch.setattr(harness._StubWorkspace, "dirty_at_seed", (dirty,), raising=False)
    monkeypatch.setattr(
        harness._StubWorkspace, "parent_baseline", {dirty: "file:644:" + "0" * 64},
        raising=False,
    )
    manager, _packet = harness._supplemental_env(
        tmp_path, monkeypatch,
        [
            {"task_id": "QR-C", "request_id": "rq-c", "lens": "correctness",
             "findings": harness._BLIND_FINDINGS, "packet": "sealed"},
            {"task_id": "QR-C-SUPPLEMENTAL-1", "request_id": "rq-c-s1",
             "lens": "correctness", "findings": [], "packet": "sealed"},
        ],
    )
    calls: list[str] = []

    def recorder(name: str) -> Any:
        def run(*_args: Any, **_kwargs: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"validation ran before the dirty-at-seed refusal: {name}")

        return run

    for owner, name in (
        (process_launcher, "_run_declared_validations"),
        (process_launcher, "_run_full_snapshot_validations"),
        (process_launcher, "create_combined_validation_workspace"),
        (accept_review, "_union_validations_once"),
        (process_launcher_validation, "run_union_validations_once"),
        (process_launcher_validation, "run_full_snapshot_validations"),
    ):
        monkeypatch.setattr(owner, name, recorder(name), raising=False)

    result = harness._accept(manager)

    assert calls == []
    assert result["ok"] is False
    assert result["error"].startswith(f"{CODE}:{dirty}:")
    assert result["error_class"] == "promotion_conflict"
    assert [entry["path"] for entry in result["promotion_conflicts"]] == [dirty]
    assert result["promoted_paths"] == []
    assert (result["request_id"], result["task_id"]) == ("R-1", "T-1")


# ---- (b)-(e) committed-unchanged seed vs. fail-closed refusals --------------


def test_seed_the_owner_committed_unchanged_is_promoted(repo: Path) -> None:
    workspace = _dirty_workspace(repo, "req-nf01038-b")
    try:
        _commit(repo, OWNER)  # exactly the seeded bytes
        assert _git(repo, "status", "--porcelain", "--", F).stdout == ""
        assert accept_review._dirty_at_seed_refusal(workspace, [F]) is None
        assert worker_workspace.promote(workspace, [F]) == [F]
        assert (repo / F).read_bytes() == WORKER
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_seed_still_uncommitted_is_still_refused(repo: Path) -> None:
    workspace = _dirty_workspace(repo, "req-nf01038-c")
    try:
        _assert_dirty_refusal(workspace)
        assert (repo / F).read_bytes() == OWNER
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_seed_committed_with_different_bytes_is_still_refused(repo: Path) -> None:
    workspace = _dirty_workspace(repo, "req-nf01038-d")
    try:
        # HEAD now holds other bytes; the working tree still carries the seed.
        _commit(repo, b"#define SHARED 1\n#define SOMETHING_ELSE 9\n")
        (repo / F).write_bytes(OWNER)
        _assert_dirty_refusal(workspace)
        assert (repo / F).read_bytes() == OWNER
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)


def test_failed_head_blob_probe_keeps_the_refusal(repo: Path) -> None:
    workspace = _dirty_workspace(repo, "req-nf01038-e")
    try:
        _commit(repo, OWNER)

        class _Failed:
            returncode = 128
            stdout = b""
            stderr = b"fatal: probe"

        with pytest.raises(worker_workspace.WorkspaceError, match=f"^{CODE}:"):
            dirty_canonical_seed.refuse_dirty_at_seed(
                workspace, [F], run=lambda argv, **kw: _Failed()
            )
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)
