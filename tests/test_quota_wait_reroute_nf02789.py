"""NF-2026-02789: a card parked in quota_wait is rerouted in place.

While one provider is rate-limited, ``reroute_launch_identity`` refused a
quota-parked card with ``reroute_requires_terminal_retry_provenance``: a quota
wait is not a terminal retry, and the automatic quota-circuit move covers only
the system's own reroute.  Superseding into a new task id lost the retained
partial work and the per-task retry accounting.  The quota-wait receipt is
derived from the card's durable quota-wait history, so it cannot be forged by
writing the card, and it stops being true once the runner changes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiworkhub import core, task_store


RUNNER = "claude_sonnet-4.6"
PARKED_ADAPTER = "claude_cli"
REQUEST_ID = "a" * 32
TOPIC = "terminal_retry"
OTHER_LANE = {
    "to_runner": "codex_gpt-5.5",
    "to_adapter_id": "codex_cli",
    "to_model": "gpt-5.5",
}
SAME_ADAPTER_LANE = {
    "to_runner": "claude_sonnet-5",
    "to_adapter_id": PARKED_ADAPTER,
    "to_model": "sonnet",
}


@pytest.fixture
def coordinator_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token_path = tmp_path / "coordinator.token"
    token_path.write_text("coordinator-token\n", encoding="utf-8")
    os.chmod(token_path, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token_path))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coordinator-token")
    return repo


def _retained(task_id: str) -> dict:
    """The partial work a quota-refused attempt left behind, bound to the card."""
    return {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "task_id": task_id,
        "request_id": REQUEST_ID,
        "claim_epoch": 1,
        "changed_path_hashes": {"out/result.json": "0" * 64},
        "rework_delta": {"schema_id": "aiworkhub.rework_delta.v1"},
        "workspace": {
            "request_id": REQUEST_ID,
            "path": f".aiworkhub/runtime/worktrees/{REQUEST_ID}/worktree",
        },
    }


def _insert(
    repo: Path,
    task_id: str,
    *,
    status: str,
    worker_status: str,
    claimed_by: str | None,
    extra: dict | None = None,
) -> None:
    now = "2026-12-01T00:00:00+00:00"
    card = {
        "task_id": task_id,
        "runner": RUNNER,
        "adapter": PARKED_ADAPTER,
        "topic": TOPIC,
        "mode": "solo",
        "objective": "finish the partial work on another lane",
        "status": status,
        "worker_status": worker_status,
        "claimed_by": claimed_by,
        "claim_epoch": 1,
        "transient_retry_attempts": 1,
        "allowed_writes": ["out/result.json"],
        "required_outputs": ["out/result.json"],
        "validation": ["python -m pytest tests/test_process_launcher.py"],
        **(extra or {}),
    }
    conn = sqlite3.connect(task_store.storage_readiness(repo).canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks "
            "(task_id,runner,topic,mode,status,worker_status,priority,objective,"
            "card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id, RUNNER, TOPIC, "solo", status, worker_status, "normal",
                card["objective"], json.dumps(card, ensure_ascii=False, sort_keys=True),
                now, now, claimed_by,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_the_recorded_launch_adapter_alone_decides_the_blocked_lane(
    coordinator_repo: Path,
) -> None:
    """Parked on vscode_lm: the runner's claude_cli preference is not blocked."""
    blocked = _park_in_quota_wait(coordinator_repo, "QUOTA_PARKED_VSCODE", adapter="vscode_lm")
    refused = _reroute(
        blocked["task_id"],
        {"to_runner": "claude_sonnet-5", "to_adapter_id": "vscode_lm", "to_model": "claude-sonnet-5"},
    )
    assert refused["ok"] is False
    assert "reroute_quota_wait_same_adapter:adapter=vscode_lm" in refused["stderr"]

    result = _reroute(blocked["task_id"], SAME_ADAPTER_LANE)

    assert result["ok"] is True, result
    stored = task_store.get_task(coordinator_repo, blocked["task_id"])
    assert stored is not None
    assert stored["runner"] == SAME_ADAPTER_LANE["to_runner"]
    receipt = stored["identity_reroute"]["quota_wait_authorization"]
    assert receipt["from_adapter_ids"] == ["vscode_lm"]
    assert receipt["to_adapter_id"] == PARKED_ADAPTER
    assert "transient_retry" not in stored


def _park_in_quota_wait(
    repo: Path,
    task_id: str,
    *,
    refusal_kind: str = "quota_exhausted",
    adapter: str = PARKED_ADAPTER,
) -> dict:
    """Claimed attempt on lane A refused by the provider, parked by the store."""
    _insert(
        repo, task_id, status="processing", worker_status="claimed", claimed_by=RUNNER,
        extra={
            "adapter": adapter,
            "launch_request_id": REQUEST_ID,
            "rework_predecessor": _retained(task_id),
        },
    )
    reset_at = (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat()
    ok, state = task_store.mark_transient_retry(
        repo,
        task_id,
        runner=RUNNER,
        reason="provider_429_usage_limit_reached",
        request_id=REQUEST_ID,
        refusal_kind=refusal_kind,
        reset_at=reset_at,
        provider="claude",
    )
    assert (ok, state) == (True, "pending")
    card = task_store.get_task(repo, task_id)
    assert card is not None
    return card


def _reroute(task_id: str, lane: dict) -> dict:
    return core.reroute_launch_identity(
        task_id,
        from_runner=RUNNER,
        reason="claude quota exhausted until reset; finish on another lane",
        **lane,
    )


def test_quota_parked_card_reroutes_in_place_to_another_adapter(
    coordinator_repo: Path,
) -> None:
    task_id = "QUOTA_PARKED_REROUTE"
    parked = _park_in_quota_wait(coordinator_repo, task_id)
    assert parked["transient_retry"]["kind"] == task_store.QUOTA_WAIT_KIND
    live = task_store.quota_wait_reroute_receipt(coordinator_repo, task_id)
    assert live is not None and live["runner"] == RUNNER

    result = _reroute(task_id, OTHER_LANE)

    assert result["ok"] is True, result
    stored = task_store.get_task(coordinator_repo, task_id)
    assert stored is not None
    # Same task id, moved in place.
    assert stored["task_id"] == task_id
    assert stored["runner"] == OTHER_LANE["to_runner"]
    assert stored["status"] == "pending" and stored["worker_status"] == "unclaimed"
    # The receipt names the quota_wait authority that allowed the move.
    receipt = stored["identity_reroute"]["quota_wait_authorization"]
    assert receipt["schema_id"] == task_store.QUOTA_WAIT_REROUTE_SCHEMA_ID
    assert receipt["authority"] == task_store.QUOTA_WAIT_KIND
    assert receipt["runner"] == RUNNER
    assert receipt["request_id"] == REQUEST_ID
    assert receipt["refusal_kind"] == "quota_exhausted"
    assert receipt["quota_event_id"] == parked["transient_retry"]["quota_event_id"]
    assert receipt["from_adapter_ids"] == [PARKED_ADAPTER]
    assert receipt["to_adapter_id"] == OTHER_LANE["to_adapter_id"]
    assert result["quota_wait_authorization"] == receipt
    # The retained partial work and the retry accounting stay with the card.
    assert stored["rework_predecessor"] == _retained(task_id)
    assert stored["transient_retry_attempts"] == parked["transient_retry_attempts"]
    # The parking is cleared, so the card no longer auto-resumes on lane A.
    assert "transient_retry" not in stored
    assert "retry_not_before" not in stored
    assert task_store.quota_wait_reroute_receipt(coordinator_repo, task_id) is None
    events = task_store.get_task_events(coordinator_repo, task_id)
    reroute_event = next(e for e in events if e["event"] == "reroute_launch_identity")
    assert json.loads(reroute_event["payload"])["quota_wait_authorization"] == receipt


def test_quota_parked_card_cannot_reroute_onto_the_blocked_adapter(
    coordinator_repo: Path,
) -> None:
    task_id = "QUOTA_PARKED_SAME_ADAPTER"
    parked = _park_in_quota_wait(coordinator_repo, task_id)

    result = _reroute(task_id, SAME_ADAPTER_LANE)

    assert result["ok"] is False
    assert "reroute_quota_wait_same_adapter" in result["stderr"]
    stored = task_store.get_task(coordinator_repo, task_id)
    assert stored is not None
    assert stored["runner"] == RUNNER
    assert stored["transient_retry"] == parked["transient_retry"]
    assert stored["retry_not_before"] == parked["retry_not_before"]
    assert task_store.quota_wait_reroute_receipt(coordinator_repo, task_id) is not None


def test_card_not_in_quota_wait_keeps_the_provenance_refusal(
    coordinator_repo: Path,
) -> None:
    task_id = "NOT_QUOTA_PARKED"
    _insert(
        coordinator_repo, task_id,
        status="pending", worker_status="unclaimed", claimed_by=None,
    )

    result = _reroute(task_id, OTHER_LANE)

    assert result["ok"] is False
    assert "reroute_requires_terminal_retry_provenance" in result["stderr"]
    assert task_store.quota_wait_reroute_receipt(coordinator_repo, task_id) is None


def test_count_budgeted_transient_retry_is_not_a_quota_wait(
    coordinator_repo: Path,
) -> None:
    task_id = "TRANSIENT_NOT_QUOTA"
    parked = _park_in_quota_wait(coordinator_repo, task_id, refusal_kind="")
    assert "kind" not in parked["transient_retry"]

    result = _reroute(task_id, OTHER_LANE)

    assert result["ok"] is False
    assert "reroute_requires_terminal_retry_provenance" in result["stderr"]


def test_forged_quota_wait_record_without_durable_history_is_refused(
    coordinator_repo: Path,
) -> None:
    task_id = "FORGED_QUOTA_WAIT"
    _insert(
        coordinator_repo, task_id,
        status="pending", worker_status="unclaimed", claimed_by=None,
        extra={
            "transient_retry": {
                "schema_id": "aiworkhub.transient_retry.v1",
                "kind": task_store.QUOTA_WAIT_KIND,
                "attempts": 1,
                "budget": 3,
                "request_id": REQUEST_ID,
                "refusal_kind": "quota_exhausted",
                "provider": "claude",
                "quota_event_id": 1,
                "resume_at": "2026-12-31T00:00:00+00:00",
            },
            "retry_not_before": "2026-12-31T00:00:00+00:00",
        },
    )
    assert task_store.quota_wait_reroute_receipt(coordinator_repo, task_id) is None

    result = _reroute(task_id, OTHER_LANE)

    assert result["ok"] is False
    assert "reroute_requires_terminal_retry_provenance" in result["stderr"]
    stored = task_store.get_task(coordinator_repo, task_id)
    assert stored is not None and stored["runner"] == RUNNER
