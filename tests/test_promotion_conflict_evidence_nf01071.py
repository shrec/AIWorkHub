"""promotion_conflict keeps candidate C's sealed hashes and rework delta (NF-2026-01071).

The finalizer's ``WorkspaceError`` handler used to seal the retained candidate
only for ``validation_failed``/``worker_failed``/``finalize_failed``, so a
``promotion_merge_*`` error -- which maps to ``promotion_conflict`` -- wrote a
terminal with ``changed_paths`` but no ``changed_path_hashes``,
``python_candidate_authority`` or ``rework_delta``.  Every consumer downstream
then refused it by name.  These tests drive the REAL finalizer
(``ProcessManager._finalize_isolated_request``) into that conflict the way
``test_promotion_conflict_detail_nf01960`` raises it, using the error text
``promotion_merge`` mints, and check what the terminal and its consumers see.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    process_launcher as pl,
    process_launcher_evidence as ple,
    process_launcher_validation as plv,
    promotion_conflict_detail as pcd,
    task_store,
    worker_workspace as ww,
)
from test_blocked_rework_recovery import nf1112_coord  # noqa: E402,F401  (fixture used by name)

TASK_ID = "NF01071_PROMOTION_CONFLICT"
RUNNER = "claude_coding"
TOPIC = "coding"
REQUEST_ID = "10710000" * 4
CLAIM_EPOCH = 2
REL = "nf01071.txt"
CANDIDATE = b"candidate C bytes\n"
CANONICAL = b"canonical moved on\n"
BASE_OID = "b" * 40


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _conflict_error() -> str:
    # The exact shape promotion_merge.promote_merged raises (NF-2026-01960).
    return (
        f"promotion_merge_conflict:{REL}:conflicts=1"
        + pcd.conflict_detail(None, _sha(CANONICAL), _sha(CANDIDATE))
    )


def _chmod_blocked_by_sandbox() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as name:
        try:
            os.chmod(name, 0o700)
        except PermissionError:
            return True
    return False


@pytest.fixture(autouse=True)
def _bridge_chmod_sandbox_restriction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neutralize chmod only where this exact sandbox rejects the bare syscall."""
    if _chmod_blocked_by_sandbox():
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None, raising=False)


def _workspace_payload(repo: Path) -> dict[str, Any]:
    root = repo / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID
    return {
        "request_id": REQUEST_ID,
        "repo": str(repo),
        "path": str(root / "worktree"),
        "home": str(root / "home"),
        "allowed_writes": [REL],
        # REL is new relative to the launch base: an "added" candidate path.
        "parent_baseline": {REL: None},
        "workspace_baseline": {},
        "base_oid": BASE_OID,
    }


def _card(**extra: Any) -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "blocked",
        "worker_status": "blocked",
        "claim_epoch": CLAIM_EPOCH,
        "launch_request_id": REQUEST_ID,
        "allowed_writes": [REL],
        "required_outputs": [REL],
        **extra,
    }


def _insert(repo: Path, card: dict[str, Any]) -> None:
    now = "2026-12-10T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (TASK_ID, RUNNER, TOPIC, "solo", card["status"], card["worker_status"],
             "normal", "obj", json.dumps(card), now, now, RUNNER),
        )


def _drive_conflict(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
    """Run the real finalizer until candidate C's promotion raises the merge conflict.

    Returns the finalizer's terminal event, the evidence it handed to the
    review terminal and, if it took that route, the failure-terminal evidence.
    """
    payload = _workspace_payload(repo)
    worktree = Path(payload["path"])
    worktree.mkdir(parents=True)
    Path(payload["home"]).mkdir(parents=True)
    (worktree / REL).write_bytes(CANDIDATE)

    process_dir = tmp_path / "processes"
    process_dir.mkdir(exist_ok=True)
    stdout_path = process_dir / f"{REQUEST_ID}.stdout.log"
    stderr_path = process_dir / f"{REQUEST_ID}.stderr.log"
    metadata_path = process_dir / f"{REQUEST_ID}.request.json"
    status_path = process_dir / f"{REQUEST_ID}.supervisor-status.json"
    stdout_path.write_text("worker done\n", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")
    # read_supervisor_status fails closed on group/other-readable bits and
    # chmod may be denied here: an owner-only umask satisfies it at creation.
    previous_umask = os.umask(0o077)
    try:
        status_path.write_text(
            json.dumps({"state": "exited", "exit_code": 0, "error": ""}),
            encoding="utf-8",
        )
    finally:
        os.umask(previous_umask)
    metadata = {
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "adapter_id": "deepseek_vscode_lm",
        "model": "deepseek-v4-pro",
        "claim_epoch": CLAIM_EPOCH,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "required_outputs": [REL],
        "workspace": payload,
    }
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

    manager = pl.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
        show_task=lambda _task_id: {
            "returncode": 0, "stdout": json.dumps(_card()), "stderr": "",
        },
    )
    manager._append_event(  # noqa: SLF001 - exact finalizer-lineage regression
        {
            "request_id": REQUEST_ID,
            "task_id": TASK_ID,
            "runner": RUNNER,
            "topic": TOPIC,
            "adapter_id": "deepseek_vscode_lm",
            "model": "deepseek-v4-pro",
            "state": "running",
            "pid": 999999999,
            "pid_start_ticks": 1,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "metadata_path": str(metadata_path),
            "supervisor_status_path": str(status_path),
        }
    )

    # Everything before the promotion of the combined tree is neutralized:
    # the scope is exactly [REL], the gates pass, and materializing the
    # combined tree onto the moved canonical raises the merge conflict.
    monkeypatch.setattr(pl, "_requires_bridge_cancellation", lambda _metadata: False)
    monkeypatch.setattr(pl.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(
        pl.ProcessManager, "_consume_terminal_authority_grant", lambda self, *a, **k: True
    )
    monkeypatch.setattr(pl.ProcessManager, "_exact_claim_state", lambda self, *_a: "claimed")
    monkeypatch.setattr(pl, "enforce_scope", lambda *_a, **_k: [REL])
    monkeypatch.setattr(pl, "validate_residual_contract", lambda *_a, **_k: [])
    monkeypatch.setattr(pl, "validate_required_outputs", lambda *_a, **_k: [])
    monkeypatch.setattr(pl, "_worker_mcp_live_call_gate", lambda *_a, **_k: {"gated": False})

    def conflicting_promotion(*_a: Any, **_k: Any) -> Any:
        raise ww.WorkspaceError(_conflict_error())

    monkeypatch.setattr(pl, "_run_full_snapshot_validations", conflicting_promotion)
    monkeypatch.setattr(pl.validation_auto_rework, "plan", lambda *_a, **_k: {})
    recorded: dict[str, Any] = {}

    def review_terminal(self: Any, _metadata: Any, state: str, **kwargs: Any) -> dict[str, Any]:
        recorded["review"] = (state, kwargs.get("evidence"))
        return {"ok": True}

    def failure_terminal(self: Any, _metadata: Any, state: str, **kwargs: Any) -> dict[str, Any]:
        recorded["failure"] = (state, kwargs.get("evidence"))
        return {"ok": True}

    monkeypatch.setattr(pl.ProcessManager, "_review_terminal_exact", review_terminal)
    monkeypatch.setattr(pl.ProcessManager, "_terminal_failure_exact", failure_terminal)
    monkeypatch.setattr(
        pl.ProcessManager, "_record_usage",
        lambda self, *_a, **_k: ({}, False, "usage_not_under_test"),
    )
    monkeypatch.setattr(
        pl.ProcessManager, "_persist_attempt_artifacts", lambda self, *_a, **_k: None
    )

    event = manager._finalize_isolated_request(REQUEST_ID)  # noqa: SLF001
    assert event is not None
    # A promotion conflict lands as a REVIEW terminal (terminal_review), never
    # the blocked failure terminal: the task-store half models that event.
    assert "review" in recorded and "failure" not in recorded, recorded
    state, evidence = recorded["review"]
    assert state == "promotion_conflict"
    return str(event.get("state")), dict(evidence or {}), recorded.get("failure")


def _replace_card(repo: Path, card: dict[str, Any]) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE tasks SET card_json=?, status=?, worker_status=? WHERE task_id=?",
            (json.dumps(card), card["status"], card["worker_status"], TASK_ID),
        )


def _refusal_text(result: dict[str, Any]) -> str:
    """The named refusal a recover reply carries: its reason, else its stderr."""
    return f"{result.get('reason') or ''}|{result.get('stderr') or ''}"


def _terminal_card(evidence: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return _card(
        terminal_review={
            "substatus": "promotion_conflict",
            "request_id": REQUEST_ID,
            "claim_epoch": CLAIM_EPOCH,
            "runner": RUNNER,
            "evidence": evidence,
        },
        **extra,
    )


def test_promotion_conflict_is_a_delta_retaining_terminal() -> None:
    assert "promotion_conflict" in ple.DELTA_RETAINING_TERMINAL_STATES
    for state in ("validation_failed", "timed_out", "worker_failed"):
        assert state in ple.DELTA_RETAINING_TERMINAL_STATES
    # One definition: the launcher re-exports the evidence module's set.
    assert pl.DELTA_RETAINING_TERMINAL_STATES is ple.DELTA_RETAINING_TERMINAL_STATES
    assert plv.terminal_state_for_workspace_error(
        ww.WorkspaceError(_conflict_error())
    ) == "promotion_conflict"


def test_finalizer_seals_candidate_c_on_promotion_conflict(
    nf1112_coord: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = nf1112_coord
    state, evidence, _failure = _drive_conflict(repo, tmp_path, monkeypatch)

    assert state == "promotion_conflict"
    assert evidence["changed_paths"] == [REL]
    hashes = evidence["changed_path_hashes"]
    assert len(hashes) > 0
    # Every changed path maps to the sha256 of candidate C's bytes.
    assert hashes == {REL: _sha(CANDIDATE)}
    authority = evidence["python_candidate_authority"]
    assert authority["sources"] == [
        {"path": REL, "state": "added", "bytes_sha256": _sha(CANDIDATE)}
    ]
    assert evidence["workspace"]["python_candidate_authority"] == authority
    delta = evidence["rework_delta"]
    assert delta["sealed"] is True, delta
    assert delta["request_id"] == REQUEST_ID
    assert delta["claim_epoch"] == CLAIM_EPOCH
    artifact = Path(delta["artifact_path"])
    assert _sha(artifact.read_bytes()) == delta["artifact_sha256"]

    # The retained candidate authenticates as a rework predecessor.
    card = _terminal_card(evidence)
    descriptor, reason = task_store.retained_terminal_rework_predecessor(
        repo,
        TASK_ID,
        card,
        terminal_event="terminal_review",
        terminal_review=card["terminal_review"],
        terminal_runner=RUNNER,
        committed_drift_proof={},
    )
    assert descriptor is not None, reason
    assert descriptor["request_id"] == REQUEST_ID
    assert descriptor["changed_path_hashes"] == hashes

    # An infrastructure (base_drift) reject pinning C replays it, unrefused.
    rejection = {
        "to": "blocked",
        "failure_category": "base_drift",
        "request_id": REQUEST_ID,
    }
    replay_card = _terminal_card(
        evidence, rework_predecessor=descriptor, rejection_disposition=rejection,
    )
    assert task_store._infra_reject_replay_refusal(replay_card, "blocked") is None

    _insert(repo, replay_card)
    # The launch-side predecessor gate has its own suite (NF-2026-01112);
    # this asserts only that C's evidence is no longer missing.
    monkeypatch.setattr(core, "_validation_replay_predecessor_gate_missing", lambda *_a, **_k: False)

    # Negative control: the same card WITHOUT C's hashes -- what the
    # promotion_conflict terminal used to carry -- reaches and trips the
    # refusal, so the positive check below cannot pass vacuously.
    _replace_card(repo, dict(replay_card, rework_predecessor=dict(descriptor, changed_path_hashes={})))
    refused = core.recover_blocked_rework(
        TASK_ID, validation_only_replay=True, infra_reject_preimage_out={},
    )
    assert refused.get("ok") is False, refused
    assert "validation_only_replay_missing_evidence" in _refusal_text(refused), refused

    _replace_card(repo, replay_card)
    result = core.recover_blocked_rework(
        TASK_ID, validation_only_replay=True, infra_reject_preimage_out={},
    )
    assert "validation_only_replay_missing_evidence" not in _refusal_text(result), result
    stored = task_store.get_task(repo, TASK_ID)
    assert stored is not None
    predecessor = stored.get("rework_predecessor")
    assert isinstance(predecessor, dict)
    assert predecessor["request_id"] == REQUEST_ID
    assert predecessor["changed_path_hashes"] == hashes


def test_failed_seal_capture_keeps_a_truthful_conflict_without_hashes(
    nf1112_coord: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = nf1112_coord

    def refused_capture(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise ww.WorkspaceError("rework_delta_capture_failed:injected")

    monkeypatch.setattr(pl, "_retained_candidate_seal_evidence", refused_capture)
    state, evidence, _failure = _drive_conflict(repo, tmp_path, monkeypatch)

    assert state == "promotion_conflict"
    assert evidence["changed_paths"] == [REL]
    # Nothing is fabricated: no hashes, no authority, no delta.
    assert "changed_path_hashes" not in evidence
    assert "python_candidate_authority" not in evidence
    assert "rework_delta" not in evidence

    # The downstream refusals are unchanged and still name the missing hashes.
    card = _terminal_card(evidence)
    descriptor, reason = task_store.retained_terminal_rework_predecessor(
        repo,
        TASK_ID,
        card,
        terminal_event="terminal_review",
        terminal_review=card["terminal_review"],
        terminal_runner=RUNNER,
        committed_drift_proof={},
    )
    assert descriptor is None
    assert reason == "retained_terminal_candidate_identity_invalid:changed_path_hashes"
