"""NF-2026-02688: a reject landing during the reviewer prewarm supersedes it.

The target identity is re-checked at launch entry and right before the prewarm
(NF-2026-02357), but the prewarm slot wait and the prewarm itself can take long
enough for the manager to reject the target in between.  The rejected round's
worktree is then gone, the prewarm fails ``candidate_path_missing`` and the
reviewer used to be reported as ``quality_review_source_graph_prewarm_failed``
instead of the stale-target refusal that finalizes it SUPERSEDED.  The launch
re-checks the target after the slot wait and again when the prewarm fails.

Fakes only: the real ``_launch_isolated`` runs, no provider is started.
"""

from __future__ import annotations

import json

from aiworkhub import process_launcher, reviewer_prewarm_capacity, worker_ai_tools_mcp

from test_process_launcher import _reviewer_launch_setup

CURRENT = "target-request-1"
NEXT_ROUND = "target-request-2"
SUPERSEDED = f"quality_review_target_superseded:{CURRENT}"
PREWARM_FAILED = (
    "quality_review_source_graph_prewarm_failed:quality_review_candidate_path_missing"
)


def _target_card(current_request_id: str) -> dict:
    return {
        "task_id": "TARGET_TASK_1",
        "status": "review",
        "worker_status": "review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"request_identity": {"request_id": current_request_id}},
        },
    }


def _launch(monkeypatch, tmp_path, *, prewarm, wait_for_slot=None):
    """Run the real reviewer launch; ``current`` is the target's live request."""
    manager, binding = _reviewer_launch_setup(tmp_path, monkeypatch)
    state = {"current": CURRENT}
    reviewer_show = manager._show_task

    def show(task_id: str):
        if task_id == "TARGET_TASK_1":
            return {
                "returncode": 0,
                "stdout": json.dumps(_target_card(state["current"])),
                "stderr": "",
            }
        return reviewer_show(task_id)

    monkeypatch.setattr(manager, "_show_task", show, raising=False)
    monkeypatch.setattr(
        worker_ai_tools_mcp, "verify_quality_review_prewarm_authority", lambda _repo: None
    )
    calls: list[str] = []

    def fake_prewarm(*_args, **_kwargs):
        calls.append("prewarm")
        return prewarm(state)

    monkeypatch.setattr(
        worker_ai_tools_mcp, "prewarm_quality_review_source_graph", fake_prewarm
    )
    if wait_for_slot is not None:
        monkeypatch.setattr(
            reviewer_prewarm_capacity,
            "wait_for_slot",
            lambda *_args, **_kwargs: wait_for_slot(state),
        )
    monkeypatch.setattr(
        process_launcher,
        "_provision_worker_mcp_runtime_for_authority",
        lambda *_a, **_k: (_ for _ in ()).throw(
            RuntimeError("registration must never run after a failed prewarm")
        ),
    )
    result = manager._launch_isolated(
        task_id="TASK_REVIEW_1",
        runner="claude_worker_reviewer",
        topic="quality_review",
        adapter_id="claude_cli",
        model=None,
        owner_prompt="",
        timeout_seconds=30,
        quality_review_binding=binding,
        prewarm_progress=lambda phase, detail=None: None,
    )
    return result, calls


def _missing_worktree(state: dict) -> None:
    raise worker_ai_tools_mcp.WorkerToolError("quality_review_candidate_path_missing")


def test_reject_during_prewarm_is_superseded_not_prewarm_failed(monkeypatch, tmp_path):
    def prewarm(state):
        # The reject lands mid-prewarm: round N+1 is current, round N's
        # worktree is gone.
        state["current"] = NEXT_ROUND
        _missing_worktree(state)

    result, calls = _launch(monkeypatch, tmp_path, prewarm=prewarm)

    assert calls == ["prewarm"]
    assert result.get("ok") is False
    reason = str(result.get("blocked_reason") or "")
    assert reason.startswith(SUPERSEDED)
    assert "quality_review_source_graph_prewarm_failed" not in reason


def test_prewarm_failure_on_a_current_target_keeps_the_prewarm_failed_reason(
    monkeypatch, tmp_path
):
    result, calls = _launch(monkeypatch, tmp_path, prewarm=_missing_worktree)

    assert calls == ["prewarm"]
    assert result.get("ok") is False
    reason = str(result.get("blocked_reason") or "")
    assert reason.startswith(PREWARM_FAILED)
    assert "quality_review_target_superseded" not in reason


def test_reject_during_the_slot_wait_supersedes_before_prewarm(monkeypatch, tmp_path):
    def wait_for_slot(state):
        # The slot wait is bounded by the preparation stall ceiling and can be
        # long; the reject lands inside it and the wait itself succeeds.
        state["current"] = NEXT_ROUND
        return None

    result, calls = _launch(
        monkeypatch,
        tmp_path,
        prewarm=lambda _state: {"ok": True, "built": True},
        wait_for_slot=wait_for_slot,
    )

    assert calls == []
    assert result.get("ok") is False
    assert str(result.get("blocked_reason") or "").startswith(SUPERSEDED)
