"""NF-2026-02673: a failed rework attempt keeps the previous candidate reviewable.

Hosted report (Linux/WSL): a rework attempt ended ``worker_failed`` and the
previous candidate tree was gone, so the manager could neither re-review nor
accept it.  The design under test seals a pinned rework predecessor into a
verified delta before its worktree is released (``test_janitor_rework_seal``);
this end-to-end reproduction drives the canonical transitions in order --
claim -> ``mark_terminal_review`` -> ``core.reject_review`` -> rework claim ->
``mark_terminal_failure`` (``worker_failed`` and, separately,
``finalize_failed``) -> two GC passes -- and proves the predecessor candidate
is still recoverable byte-for-byte through the recovery verifier, while the
failed rework attempt's own worktree (an open lineage) is never evicted.

Two retention lineages are covered:

* ``janitor_seal``: the review evidence carries no delta, so the janitor seals
  the pinned predecessor at GC time (``_seal_pinned_rework_predecessor``).
* ``finalizer_sealed``: the review evidence already carries a really sealed
  delta descriptor, so GC releases the worktree on ``sealed_rework_delta``
  alone; recovery must then still authenticate and materialize those bytes.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    process_launcher,
    task_engine,
    task_store,
    worker_workspace,
)
from aiworkhub.rework_delta_artifact import (  # noqa: E402
    has_verified_rework_delta,
    materialize_rework_delta_artifact,
    seal_rework_delta_artifact,
    verify_rework_delta_artifact,
)

# The janitor seal suite owns the ProcessManager harness and the sandbox chmod
# bridge; import them (the autouse fixture applies here too) instead of copying.
from test_janitor_rework_seal import (  # noqa: E402,F401
    _bridge_chmod_sandbox_restriction,
    _manager,
)

TASK_ID = "needfix-NF-2026-02673-repro"
RUNNER = "claude_worker_nf02673"
TOPIC = "failed_rework_predecessor"
SCOPE = ["out/result.json"]
BASE_OID = "b" * 40
PREDECESSOR = "a" * 32
REWORK = "c" * 32
BASELINE = b"canonical baseline\n"
CANDIDATE = b"reviewed predecessor candidate\n"
PARTIAL = b"half-written rework output\n"
REJECT_REASON = "candidate needs a follow-up change"
RECOVERY_REASON = "rework attempt failed; recover the reviewed predecessor"
FAILURE_PIDS = {"worker_failed": 2_147_483_201, "finalize_failed": 2_147_483_202}
CLEANUP_HOLD = "cleanup_failed:workspace_cleanup_live_candidate_retained:"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token_path = tmp_path / "coordinator.token"
    token_path.write_text("coordinator-token\n", encoding="utf-8")
    if hasattr(os, "geteuid"):
        os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token_path))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coordinator-token")
    baseline = root / "out" / "result.json"
    baseline.parent.mkdir(parents=True, exist_ok=True)
    baseline.write_bytes(BASELINE)
    # The synthetic repository is not a git worktree; every byte-level hash
    # check against the retained worktree still runs unchanged.
    monkeypatch.setattr(
        worker_workspace, "changed_paths", lambda _workspace, **_kwargs: list(SCOPE)
    )
    return root


def _insert_pending(repo: Path) -> None:
    now = "2026-12-23T00:00:00+00:00"
    objective = "reproduce NF-2026-02673"
    card = {
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "objective": objective,
        "status": "pending",
        "worker_status": "unclaimed",
        "claimed_by": None,
        "allowed_writes": list(SCOPE),
        "required_outputs": list(SCOPE),
        "forbidden": ["do not widen scope"],
        "validation": ["python -m pytest tests/test_janitor_rework_seal.py"],
    }
    conn = sqlite3.connect(str(task_store.canonical_db_path(repo)))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (TASK_ID, RUNNER, TOPIC, "solo", "pending", "unclaimed", "normal",
             objective, json.dumps(card, sort_keys=True), now, now, None),
        )
        conn.commit()
    finally:
        conn.close()


def _workspace(repo: Path, request_id: str, content: bytes) -> dict:
    root = worker_workspace.configured_worktree_root(repo) / request_id
    worktree, home = root / "worktree", root / "home"
    (worktree / "out").mkdir(parents=True, exist_ok=True)
    (worktree / "out" / "result.json").write_bytes(content)
    home.mkdir(parents=True, exist_ok=True)
    return {
        "request_id": request_id,
        "repo": str(repo),
        "path": str(worktree),
        "home": str(home),
        "allowed_writes": list(SCOPE),
        "parent_baseline": {
            "out/result.json": "file:664:" + hashlib.sha256(BASELINE).hexdigest()
        },
        "workspace_baseline": {},
        "base_oid": BASE_OID,
    }


def _finalizer_sealed_descriptor(repo: Path) -> dict:
    sealed = seal_rework_delta_artifact(
        repo, TASK_ID, PREDECESSOR, 1, [("out/result.json", CANDIDATE)],
        worker_workspace.configured_runtime_root(repo) / "rework_deltas",
    )
    return {
        "schema_id": "aiworkhub.rework_delta_descriptor.v1",
        "sealed": True,
        "authority_repo": str(repo.resolve()),
        "task_id": TASK_ID,
        "request_id": PREDECESSOR,
        "claim_epoch": 1,
        "artifact_path": sealed["path"],
        "artifact_sha256": sealed["digest"],
    }


def _review_evidence(repo: Path, workspace: dict, *, finalizer_sealed: bool) -> dict:
    digest = hashlib.sha256(CANDIDATE).hexdigest()
    evidence = {
        "request_id": PREDECESSOR,
        "changed_paths": list(SCOPE),
        "changed_path_hashes": {"out/result.json": digest},
        "required_outputs": [{"path": "out/result.json", "sha256": "file:664:" + digest}],
        "request_identity": {
            "request_id": PREDECESSOR,
            "task_id": TASK_ID,
            "runner": RUNNER,
            "topic": TOPIC,
            "repo": str(repo),
            "claim_epoch": 1,
            "allowed_writes": list(SCOPE),
            "parent_baseline": dict(workspace["parent_baseline"]),
            "base_oid": BASE_OID,
        },
        "workspace": workspace,
        "python_candidate_authority": {
            "schema_id": "aiworkhub.python_candidate_authority.v1",
            "sources": [
                {"path": "out/result.json", "state": "modified", "bytes_sha256": digest}
            ],
        },
    }
    if finalizer_sealed:
        evidence["rework_delta"] = _finalizer_sealed_descriptor(repo)
    return evidence


def _seed_retained_attempt(
    manager: process_launcher.ProcessManager,
    tmp_path: Path,
    workspace: dict,
    *,
    state: str,
    pid: int,
) -> None:
    """Record one retained, proven-dead attempt exactly as the launcher does."""
    request_id = workspace["request_id"]
    process_dir = tmp_path / "processes"
    process_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = process_dir / f"{request_id}.request.json"
    worker_workspace.write_json_0600(metadata_path, {
        "request_id": request_id,
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": "claude_cli",
        "metadata_path": str(metadata_path),
        "workspace": workspace,
    })
    manager._append_event({
        "request_id": request_id,
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": "claude_cli",
        "state": state,
        "pid": pid,
        "pid_start_ticks": 999_999_000,
        "metadata_path": str(metadata_path),
        "workspace_retained": True,
    })


def _recoverable_candidate(repo: Path, tmp_path: Path, predecessor: dict) -> bytes:
    """Return the predecessor bytes a manager can still recover, or fail.

    Every surviving copy is checked: a retained worktree must still hold the
    hash-pinned bytes, and a claimed seal must pass the very verifier
    blocked-rework recovery authenticates with and materialize those bytes.
    Neither copy surviving is exactly the reported loss.
    """
    hashes = predecessor["changed_path_hashes"]
    copies: list[bytes] = []
    workspace = predecessor.get("workspace")
    raw_path = str(workspace.get("path") or "") if isinstance(workspace, dict) else ""
    retained = Path(raw_path) / "out" / "result.json" if raw_path else None
    if retained is not None and retained.is_file():
        content = retained.read_bytes()
        assert hashlib.sha256(content).hexdigest() == hashes["out/result.json"]
        copies.append(content)
    if predecessor.get("rework_delta") is not None or predecessor.get("delta_artifact") is not None:
        assert has_verified_rework_delta(predecessor, authority_repo=repo)
        plan = verify_rework_delta_artifact(
            predecessor["delta_artifact"], repo, PREDECESSOR, TASK_ID,
            predecessor["claim_epoch"], hashes, tuple(SCOPE),
        )
        assert [relative for relative, _ in plan] == ["out/result.json"]
        recovered = tmp_path / "recovered"
        recovered.mkdir(parents=True)
        assert materialize_rework_delta_artifact(
            predecessor["delta_artifact"], repo, PREDECESSOR, TASK_ID,
            predecessor["claim_epoch"], recovered, hashes, tuple(SCOPE),
        ) == ["out/result.json"]
        copies.append((recovered / "out" / "result.json").read_bytes())
    assert copies, "predecessor lost: no retained worktree and no sealed delta"
    assert len(set(copies)) == 1, "retained worktree and sealed delta disagree"
    return copies[0]


@pytest.mark.parametrize("seal_intact", [True, False], ids=["recover", "seal_lost_refuses"])
@pytest.mark.parametrize("lineage", ["janitor_seal", "finalizer_sealed"])
@pytest.mark.parametrize("failure", ["worker_failed", "finalize_failed"])
def test_failed_rework_keeps_the_rejected_predecessor_recoverable_through_gc(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    failure: str, lineage: str, seal_intact: bool,
) -> None:
    assert "review_ready" in process_launcher.GC_CANDIDATE_PROCESS_STATES
    assert failure in process_launcher.GC_CANDIDATE_PROCESS_STATES
    _insert_pending(repo)

    # 1. A review_ready candidate, rejected to rework by the manager.
    claim = task_engine.claim_start_exact(repo, TASK_ID, RUNNER, TOPIC, request_id=PREDECESSOR)
    assert claim["ok"] is True, claim
    predecessor_ws = _workspace(repo, PREDECESSOR, CANDIDATE)
    evidence = _review_evidence(
        repo, predecessor_ws, finalizer_sealed=lineage == "finalizer_sealed"
    )
    assert task_store.mark_terminal_review(
        repo, TASK_ID, runner=RUNNER, substatus="review_ready", evidence=evidence
    ) == (True, "review")
    rejected = core.reject_review(TASK_ID, REJECT_REASON, to="pending")
    assert rejected["ok"] is True, rejected
    pinned = task_store.get_task(repo, TASK_ID)["rework_predecessor"]
    assert pinned["request_id"] == PREDECESSOR
    assert pinned["claim_epoch"] == 1

    # 2. The rework attempt claims, writes partial bytes, and fails.
    claim = task_engine.claim_start_exact(repo, TASK_ID, RUNNER, TOPIC, request_id=REWORK)
    assert claim["ok"] is True, claim
    rework_ws = _workspace(repo, REWORK, PARTIAL)
    assert task_store.mark_terminal_failure(
        repo, TASK_ID, runner=RUNNER, substatus=failure,
        evidence={"error": f"rework attempt ended {failure}"}, request_id=REWORK,
    ) == (True, "blocked")
    card = task_store.get_task(repo, TASK_ID)
    assert task_store.canonical_status(card) == "blocked"
    assert card["rework_predecessor"]["request_id"] == PREDECESSOR

    # 3. Both attempts are retained and proven dead; the janitor runs twice.
    manager = _manager(tmp_path, repo)
    _seed_retained_attempt(
        manager, tmp_path, predecessor_ws, state="review_ready", pid=2_147_483_200,
    )
    _seed_retained_attempt(
        manager, tmp_path, rework_ws, state=failure, pid=FAILURE_PIDS[failure],
    )
    first = manager._gc_finalized_workspaces()
    second = manager._gc_finalized_workspaces()
    for refusal in [*first.get("failures", []), *second.get("failures", [])]:
        # A reported refusal keeps the worktree (fail closed) and may concern
        # only the pinned predecessor -- the cleanup hold for a blocked card
        # that still names it outside ``rework_predecessor``.
        assert refusal["request_id"] == PREDECESSOR, (first, second)
        assert str(refusal["reason"]).startswith(CLEANUP_HOLD), (first, second)
        assert Path(predecessor_ws["path"], "out", "result.json").read_bytes() == CANDIDATE

    # 4. The failed rework attempt is an open lineage: never evicted.
    assert Path(rework_ws["path"], "out", "result.json").read_bytes() == PARTIAL
    rework_reasons = [
        event.get("workspace_gc_reason") for event in manager._request_events(REWORK)
    ]
    assert not any(event.get("workspace_gc") for event in manager._request_events(REWORK)), (
        rework_reasons
    )

    # 5. The predecessor candidate is still pinned and recoverable byte-for-byte.
    card = task_store.get_task(repo, TASK_ID)
    assert task_store.canonical_status(card) == "blocked"
    predecessor = card["rework_predecessor"]
    assert predecessor["request_id"] == PREDECESSOR
    # Both lineages end sealed: the janitor attached a delta at GC time, or the
    # finalizer's delta was projected by ``reject_review``.
    assert has_verified_rework_delta(predecessor, authority_repo=repo)
    assert _recoverable_candidate(repo, tmp_path / "gc", predecessor) == CANDIDATE
    if Path(predecessor_ws["path"]).exists():
        # ``has_verified_rework_delta`` is the retention fence every janitor
        # shares, so any pass may now release the tree (the reported loss).
        # Release it here: the sealed delta must stand in for it on its own.
        shutil.rmtree(predecessor_ws["path"])
        shutil.rmtree(predecessor_ws["home"])
    else:
        latest = manager._request_events(PREDECESSOR)[-1]
        assert latest["workspace_gc"] is True
        assert latest["workspace_gc_reason"] == "sealed_rework_delta"
    assert _recoverable_candidate(repo, tmp_path / "delta_only", predecessor) == CANDIDATE

    # 6. The manager recovers the card back into the rework flow, and the
    # manager-facing predecessor verifier (the reroute / relaunch receipt)
    # authenticates the candidate from the sealed delta alone.
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    if not seal_intact:
        # Negative control: tree and artifact both gone -> the verifier must
        # refuse, proving step 6 actually reads the sealed bytes.
        Path(predecessor["delta_artifact"]["path"]).unlink()
    ok, state = task_store.recover_blocked_rework(
        repo, TASK_ID, actor="coordinator", feedback_reason=RECOVERY_REASON,
    )
    assert (ok, state) == (True, "recovered"), (ok, state)
    recovered = task_store.get_task(repo, TASK_ID)
    assert task_store.canonical_status(recovered) == "pending"
    assert recovered["rework_predecessor"]["request_id"] == PREDECESSOR
    receipt, error = core._verified_retained_predecessor_receipt(recovered, task_id=TASK_ID)
    if not seal_intact:
        assert error is not None and receipt is None, (receipt, error)
        return
    assert error is None, error
    assert receipt is not None and receipt["retained_candidate_preserved"] is True
    assert receipt["retained_predecessor_request_id"] == PREDECESSOR
    assert _recoverable_candidate(
        repo, tmp_path / "after_recovery", recovered["rework_predecessor"]
    ) == CANDIDATE
