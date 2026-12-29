"""Audit of ``worker_workspace.create_workspace`` (AUDIT_WORKSPACE_CREATION_20261229).

Every ``xfail`` is a defect proven by a test that asserts the CORRECT behaviour
through ``create_workspace`` (the function ``process_launcher_launch_isolated``
calls at :1360 for every worker launch) and fails today with the exception named in
``raises``.  Each has a passing control with the same setup and a neighbouring input
that already works.  The tests build one small git repository under ``tmp_path``,
start no provider process and touch no real database.

Defects, most harmful first:

1. HIGH ``worker_workspace.py:3741-3744`` vs ``:3694`` (test
   ``test_live_edit_after_checkout_becomes_the_baseline_of_bytes_the_worker_never_got``):
   ``parent_baseline`` is hashed from the LIVE tree after git placed the HEAD bytes and
   after ``copy_seeds`` decided the file needed no copy.  An edit of the canonical file
   anywhere between the checkout (p50 about 15 s) and ``declared_baseline`` leaves a
   worker that holds the old bytes with a baseline that names the new ones;
   ``promotion_preflight`` (``worker_workspace.py:5697-5698``) then sees
   canonical == baseline and writes the worker's file over the owner's edit.  The two
   in-flight checks watch promotion markers only.  Fix: after ``:3770`` compare each
   non-None ``baseline`` row with ``workspace_baseline``/``tree_baseline`` of the worker
   file and raise ``WorkspaceError("worktree_seed_raced:<path>")`` inside the cleanup
   block (insert before ``:3784``).
2. MEDIUM ``worker_workspace.py:3807-3836``: ``record_base_blobs``, ``WorkerWorkspace``
   and ``seal_worker_contract_packet`` run after the last cleanup block.  An exception
   that ``record_base_blobs`` does not catch (its ``.encode("utf-8")`` at
   ``promotion_merge.py:120`` raises ``UnicodeEncodeError`` for a non-UTF-8 file name
   under an ``allowed_writes`` glob on POSIX) leaves the worktree, its git
   registration, the home folder and the queue database.  The launcher holds no
   ``workspace`` yet, so ``_release_launch_request_resources``
   (``process_launcher.py:3106``) cleans nothing; a retry with the same id is refused
   as ``workspace_exists`` (``:3599``).  Fix: widen the ``try`` of ``:3678`` to
   ``:3836`` (merge ``:3796-3806`` into it, keep ``except`` at ``:3793-3795``).
   Test: ``test_failure_after_the_last_cleanup_block_removes_the_workspace``.
3. MEDIUM ``worker_workspace.py:3600-3616``: ``path.parent.mkdir`` runs before the seed
   closure, which sits outside every ``try``.  A card whose ``read_first`` names a file
   missing from the live tree (``workspace_required_input_missing``, raised by
   ``worker_workspace_validation_authority.py:298``) leaves an empty ``<root>/<id>``
   folder; the same request id (a retained reviewer reservation,
   ``process_launcher_launch_isolated.py:936`` and ``:2606``) then crashes at
   ``mkdir(exist_ok=False)`` with ``FileExistsError`` instead of the named
   ``workspace_exists``.  Fix: move ``:3600`` to just before ``:3618``.
   Test: ``test_retry_after_a_seed_closure_failure_reuses_the_request_id``.
4. LOW ``worker_workspace.py:3810`` vs ``:3741``: ``record_base_blobs`` hashes the live
   tree again after ``_credential_home`` (measured outlier 38.6 s) and the queue database
   (20.8 s), so an edit in that window stores a blob that does not match
   ``parent_baseline``.  ``promotion_merge.py:584-585`` rejects such a blob, so the cost
   is a lost three-way merge (a ``parent_changed_since_launch`` refusal), not a lost
   edit.  Fix: move ``:3807-3811`` to right after ``:3765``.
   Test: ``test_blob_recorded_after_provisioning_matches_the_baseline_digest``.

What each step of ``create_workspace`` leaves behind when it raises:

=====================================  ==========================================================
step (lines)                           left behind
=====================================  ==========================================================
argument checks (3558-3578)            nothing
root mkdir, in-flight check (3585-93)  the shared root; nothing of this request
exists check (3598-3599)               nothing
``path.parent.mkdir`` (3600)           the empty ``<root>/<id>`` (retry: ``FileExistsError``)
seed closure (3607)                    the empty ``<root>/<id>``; no cleanup (defect 3)
``git worktree add`` (3623)            inside the try: discarded (3671, 3674)
pinned closure, sparse (3639-3654)     inside the try: discarded
copy, restat, dirty, hide (3694-3699)  inside the second try: discarded
inputs, placeholders, rework (3703-33) inside the second try: discarded
baseline, manifest (3741-3770)         inside the second try: discarded
``_credential_home`` (3775)            home and credential copy: discarded by 3794
queue database (3780)                  home content: discarded by 3794
second in-flight check (3792)          discarded by 3794
base oid (3798)                        every helper raises ``WorkspaceError``: discarded (3805)
``record_base_blobs`` (3810)           worktree, registration, home, queue db (defect 2)
``WorkerWorkspace(...)`` (3815)        same as above (no realistic raiser)
``seal_worker_contract_packet`` (3836) same as above for an exception outside
                                       ``OSError``/``TypeError``/``ValueError``
=====================================  ==========================================================

A cleanup that itself fails is logged and swallowed (``_discard_failed_workspace``,
NF-2026-03177), so the original error is reported; the remains are the janitor's.  I did
not prove that storage retention removes a bare ``<root>/<id>`` folder or a worktree no
launch record names.

Optimization candidates (counted from reading; not timed on this host):

* A declared file's bytes are read about five times: ``_already_placed`` (2 reads),
  ``declared_baseline`` (1), ``_worktree_manifest`` (1), ``record_base_blobs`` (1).
* ``_expand_declared`` walks the ``allowed_writes`` globs twice, in the live tree
  (``:3741``) and in the worktree (``:3769``).
* The reviewer (``create_quality_review_workspace``) seeds every ``canonical_delta`` path
  through ``create_workspace`` and then copies it again (``_overlay_regular_path``,
  ``:4847``), and hashes ``baseline_paths`` three times (``:3768``, ``:4859``, ``:4911``).

Read and found sound: ``_refuse_if_promotion_in_flight`` (unknown owner refuses),
``_isolated_worktree_base_oid`` and its helpers (only ``WorkspaceError``),
``_discard_failed_workspace``, ``cleanup_workspace`` (shape and parent checks),
``copy_seeds`` (size and mode check, git proof falls back to byte compare, containment),
``declared_baseline`` pruning, ``record_base_blobs`` (every failure returns ``{}``), the
reviewer workspace's own cleanup (``:4928``).  Not proven, so no test: the pinned path
(``pinned_base_oid``) and the reviewer workspace keep the guarantees of the ordinary
path except the sealed packet, which ``create_workspace`` writes for the seed card
(``allowed_writes`` = every seeded path, ``read_only`` false) before the reviewer
tree is made read-only; ``process_launcher_live_call_gate.py:840`` may amend it.

These tests need native git; the AppContainer validation lane skips them
(NF-2026-01044), so the host and CI decide them.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import promotion_merge, worker_workspace
from aiworkhub.worker_workspace import WorkspaceError

OUT = "out/result.txt"
READ = "read/input.txt"
OTHER = "docs/other.txt"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, check=False, shell=False
    )


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    for args in (
        ("init", "-q"),
        ("config", "user.email", "tests@example.invalid"),
        ("config", "user.name", "Audit Tests"),
        ("config", "core.autocrlf", "false"),
    ):
        assert _git(root, *args).returncode == 0
    for relative, data in (
        (READ, b"input-v1\n"),
        (OUT, b"result-v1\n"),
        (OTHER, b"other-v1\n"),
    ):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-qm", "fixture").returncode == 0
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    monkeypatch.setattr(worker_workspace, "chmod_path", lambda *_a, **_k: None)
    return root


def _card(**extra: Any) -> dict[str, Any]:
    return {"allowed_writes": [OUT], "read_first": [READ], **extra}


def _request_dir(repo: Path, request_id: str) -> Path:
    return worker_workspace.configured_worktree_root(repo) / request_id


def _registered(repo: Path, request_id: str) -> bool:
    listing = _git(repo, "worktree", "list", "--porcelain").stdout.decode("utf-8", "replace")
    return request_id in listing


def _discard(repo: Path, request_id: str) -> None:
    base = _request_dir(repo, request_id)
    if (base / "worktree").exists() or (base / "home").exists():
        worker_workspace.cleanup_workspace(repo, base / "worktree", base / "home")


def _create(repo: Path, request_id: str, card: dict[str, Any] | None = None) -> Any:
    return worker_workspace.create_workspace(
        repo, request_id, card if card is not None else _card(), "validation"
    )


def _raise_encode_error(*_args: object, **_kwargs: object) -> None:
    raise UnicodeEncodeError("utf-8", "\udc80", 0, 1, "surrogates not allowed")


# --- defect 3: the seed closure runs after the request folder exists ---------


def test_retry_after_a_failure_inside_the_cleanup_block_reuses_the_request_id(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "R-audit-retry-control"
    real = worker_workspace._prepare_sparse_worktree
    calls: list[int] = []

    def fail_once(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise WorkspaceError("workspace_sparse_checkout_failed:injected")
        real(*args, **kwargs)

    monkeypatch.setattr(worker_workspace, "_prepare_sparse_worktree", fail_once)
    with pytest.raises(WorkspaceError, match="workspace_sparse_checkout_failed"):
        _create(repo, request_id)
    assert not _request_dir(repo, request_id).exists()
    workspace = _create(repo, request_id)
    try:
        assert workspace.path.is_dir()
    finally:
        _discard(repo, request_id)


@pytest.mark.xfail(
    strict=True,
    raises=FileExistsError,
    reason=(
        "AUDIT medium worker_workspace.py:3600-3616 path.parent.mkdir runs before the seed "
        "closure, which has no cleanup: a card whose read_first file is missing leaves an "
        "empty <root>/<id> folder and a retry with the same request id (a retained "
        "reviewer reservation, process_launcher_launch_isolated.py:936 and :1360) crashes with "
        "FileExistsError instead of creating the workspace"
    ),
)
def test_retry_after_a_seed_closure_failure_reuses_the_request_id(repo: Path) -> None:
    request_id = "R-audit-retry-closure"
    broken = _card(read_first=["read/missing.txt"])
    with pytest.raises(WorkspaceError, match="workspace_required_input_missing"):
        _create(repo, request_id, broken)
    workspace = _create(repo, request_id)
    try:
        assert workspace.path.is_dir()
    finally:
        _discard(repo, request_id)


# --- defect 2: steps after the last cleanup block ---------------------------


def _leftovers(repo: Path, request_id: str) -> tuple[list[str], bool]:
    base = _request_dir(repo, request_id)
    names = [name for name in ("worktree", "home") if (base / name).exists()]
    return names, _registered(repo, request_id)


def test_failure_inside_the_cleanup_block_removes_the_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "R-audit-late-control"
    monkeypatch.setattr(worker_workspace, "provision_isolated_task_queue_db", _raise_encode_error)
    with pytest.raises(UnicodeEncodeError):
        _create(repo, request_id)
    assert _leftovers(repo, request_id) == ([], False)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT medium worker_workspace.py:3807-3836 record_base_blobs, WorkerWorkspace and "
        "seal_worker_contract_packet run after the last cleanup block: an exception from "
        "record_base_blobs (promotion_merge.py:120 UnicodeEncodeError for a non-UTF-8 file "
        "name) leaves the worktree, its git registration and the home folder, the launcher "
        "(process_launcher_launch_isolated.py:1360) has no workspace to clean, and a retry "
        "with the same request id is refused as workspace_exists"
    ),
)
def test_failure_after_the_last_cleanup_block_removes_the_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_id = "R-audit-late-leak"
    monkeypatch.setattr(promotion_merge, "record_base_blobs", _raise_encode_error)
    with pytest.raises(UnicodeEncodeError):
        _create(repo, request_id)
    left = _leftovers(repo, request_id)
    try:
        assert left == ([], False)
    finally:
        _discard(repo, request_id)


# --- defects 1 and 4: the live tree changes while the workspace is built ----


def _worker_digest(workspace: Any) -> str:
    return hashlib.sha256((workspace.path / OUT).read_bytes()).hexdigest()


def test_live_edit_before_creation_is_the_baseline_of_the_bytes_the_worker_got(
    repo: Path,
) -> None:
    (repo / OUT).write_bytes(b"result-v2-owner\n")
    workspace = _create(repo, "R-audit-baseline-control")
    try:
        assert (workspace.path / OUT).read_bytes() == b"result-v2-owner\n"
        assert promotion_merge._parent_digest(workspace, OUT) == _worker_digest(workspace)
    finally:
        _discard(repo, "R-audit-baseline-control")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT high worker_workspace.py:3741-3744 parent_baseline is hashed from the live "
        "tree after git placed the HEAD bytes: an owner edit between the checkout and "
        "declared_baseline leaves a worker holding old bytes with a baseline naming the "
        "new ones, so promotion_preflight (:5697) sees no drift and the worker's "
        "candidate overwrites the edit; reached from process_launcher_launch_isolated.py:1360"
    ),
)
def test_live_edit_after_checkout_becomes_the_baseline_of_bytes_the_worker_never_got(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = worker_workspace._materialize_rework_predecessor

    def edit_then_continue(*args: Any, **kwargs: Any) -> Any:
        (repo / OUT).write_bytes(b"result-v2-owner\n")
        return real(*args, **kwargs)

    monkeypatch.setattr(worker_workspace, "_materialize_rework_predecessor", edit_then_continue)
    try:
        workspace = _create(repo, "R-audit-baseline-race")
    except WorkspaceError:
        return  # refusing a raced seed is the other correct behaviour
    try:
        assert promotion_merge._parent_digest(workspace, OUT) == _worker_digest(workspace)
    finally:
        _discard(repo, "R-audit-baseline-race")


def _blob_digest(repo: Path, workspace: Any) -> str:
    oid = workspace.parent_baseline_blob.get(OUT)
    assert oid, "no blob recorded for the declared output"
    blob = _git(repo, "cat-file", "blob", oid)
    assert blob.returncode == 0, blob.stderr
    return hashlib.sha256(blob.stdout).hexdigest()


def test_blob_recorded_without_a_late_edit_matches_the_baseline_digest(repo: Path) -> None:
    workspace = _create(repo, "R-audit-blob-control")
    try:
        assert _blob_digest(repo, workspace) == promotion_merge._parent_digest(workspace, OUT)
    finally:
        _discard(repo, "R-audit-blob-control")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "AUDIT low worker_workspace.py:3810 record_base_blobs hashes the live tree again "
        "after the credential home and queue database steps (measured outliers 38.6 s and "
        "20.8 s): an edit in that window stores a blob that does not match parent_baseline, "
        "promotion_merge.py:584 drops it and the worker loses its three-way merge; reached "
        "from process_launcher_launch_isolated.py:1360"
    ),
)
def test_blob_recorded_after_provisioning_matches_the_baseline_digest(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = worker_workspace.provision_isolated_task_queue_db

    def provision_then_edit(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        (repo / OUT).write_bytes(b"result-v2-owner\n")
        return result

    monkeypatch.setattr(worker_workspace, "provision_isolated_task_queue_db", provision_then_edit)
    try:
        workspace = _create(repo, "R-audit-blob-race")
    except WorkspaceError:
        return
    try:
        assert _blob_digest(repo, workspace) == promotion_merge._parent_digest(workspace, OUT)
    finally:
        _discard(repo, "R-audit-blob-race")
