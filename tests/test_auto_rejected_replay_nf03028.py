"""NF-2026-03028: an auto-rejected sealed candidate replays with no provider run.

The review orchestrator returns a measured red candidate to ``pending`` with
``mechanical_failure_reason`` as the reject reason.  That rejection pins
neither an infrastructure category nor ``validation_only``, so before this fix
the only way to re-validate the same bytes after a gate fix was a paid
relaunch.  ``recover_blocked_rework(validation_only_replay=True)`` now takes
such a card through the existing infra-reject replay admission: the same
hash checks, the same lineage, and the once-per-failure-signature cap.

Every test drives the real ``core.reject_review`` -> ``recover_blocked_rework``
path against a real task store and retained candidate bytes on disk, reusing
the NF-1112 store fixture and the NF-02189 helpers.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_failure_cause,
    core,
    launch_replay_guard,
    review_orchestrator,
    server,
    task_store,
    validation_replay_policy,
)
from aiworkhub.learning_commit import FailureCategory  # noqa: E402
from test_blocked_rework_recovery import (  # noqa: E402,F401  (the fixture is used by name)
    _NF1112_PATH as _PATH,
    _NF1112_REQUEST as _REQUEST,
    _nf1112_sealed_review,
    nf1112_coord,
)
from test_infra_reject_auto_replay_nf02189 import (  # noqa: E402,F401  (fixture used by name)
    _Manager,
    _card,
    _connect,
    _events,
    _insert_event,
    _patch_card,
    _row,
    manager,
)


@pytest.fixture
def coord(nf1112_coord: Path) -> Path:
    return nf1112_coord


_RED_VERDICT: dict[str, Any] = {
    "applicable": True,
    "pass": False,
    "claim_epoch": 1,
    "evidence_verdict": {
        "nothing_measured": False,
        "failed_validation_count": 2,
        "missing_required_output_count": 0,
    },
}
_GREEN_VERDICT: dict[str, Any] = {
    "applicable": True,
    "pass": True,
    "claim_epoch": 1,
    "evidence_verdict": {
        "nothing_measured": False,
        "failed_validation_count": 0,
        "missing_required_output_count": 0,
    },
}
# What a manager would have to type to imitate the automatic return.
_TYPED_MECHANICAL_REASON = (
    "mechanically_failing_candidate:failed_validation_count=2,"
    "missing_required_output_count=0"
)


@pytest.fixture
def candidate_code_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    # The automatic return's pinned category is the terminal classification;
    # pin it to candidate code so no infrastructure arm can admit the card.
    monkeypatch.setattr(
        core, "classify_terminal_disposition", lambda *_a, **_k: FailureCategory.CANDIDATE_CODE
    )


def _candidate_file(repo: Path) -> Path:
    return (
        repo / ".aiworkhub" / "runtime" / "worktrees" / _REQUEST / "worktree"
    ).joinpath(*_PATH.split("/"))


def _sealed_review_with_verdict(repo: Path, task_id: str, verdict: dict[str, Any]) -> None:
    """The NF-1112 sealed review with a measured verdict, its bytes and terminal row."""
    _nf1112_sealed_review(repo, task_id)
    candidate = _candidate_file(repo)
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(b"candidate\n")
    terminal = {**_card(repo, task_id)["terminal_review"], "deterministic_verification": verdict}
    _patch_card(repo, task_id, terminal_review=terminal, deterministic_verification=verdict)
    _insert_event(repo, task_id, "terminal_review", {**terminal, "task_id": task_id})


def _auto_rejected(repo: Path, task_id: str) -> dict[str, Any]:
    """Return the card for rework exactly as the review orchestrator does."""
    _sealed_review_with_verdict(repo, task_id, _RED_VERDICT)
    reason = review_orchestrator.mechanical_failure_reason(_card(repo, task_id), "1")
    assert reason == _TYPED_MECHANICAL_REASON
    # ``_return_target_for_rework``: reject(target_task, reason, to="pending").
    assert core.reject_review(task_id, reason, to="pending")["ok"] is True
    pinned = _card(repo, task_id)["rejection_disposition"]
    assert pinned["to"] == "pending"
    assert pinned["failure_category"] not in accept_failure_cause.INFRA_REJECT_REPLAY_CATEGORIES
    assert "validation_only" not in pinned
    assert _row(repo, task_id)["status"] == "pending"
    return pinned


def _newest_terminal(repo: Path, task_id: str) -> dict[str, Any]:
    conn = _connect(repo)
    try:
        row = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? "
            "AND event IN ('terminal_review', 'terminal_failure') ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row["payload_json"])


def _replay(task_id: str) -> dict[str, Any]:
    return core.recover_blocked_rework(
        task_id, feedback_reason="gate defect fixed", validation_only_replay=True
    )


def test_auto_rejected_sealed_candidate_gets_a_provider_free_replay(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_AUTO_REJECTED_REPLAY"
    pinned = _auto_rejected(coord, task_id)

    result = _replay(task_id)

    assert result["ok"] is True, result
    card = _card(coord, task_id)
    assert _row(coord, task_id)["status"] == "pending"
    grant = launch_replay_guard.validation_only_replay_authorization(card, task_id)
    assert grant is not None
    assert grant["predecessor_request_id"] == _REQUEST
    assert card["validation_only_replay_lineage"]["changed_path_hashes"] == {
        _PATH: hashlib.sha256(b"candidate\n").hexdigest()
    }
    (recovery,) = _events(coord, task_id, "blocked_rework_recovery")
    assert recovery["transition"] == "pending->pending"
    assert recovery["validation_only_replay"] is True
    assert recovery["infra_reject_replay"] is True
    key = recovery["automatic_replay_key"]
    assert key["failure_category"] == pinned["failure_category"]
    assert key["predecessor_request_id"] == _REQUEST
    # Recovery itself never starts a provider; the launch is the manager's.
    assert manager.launch_calls == []


def test_the_manager_tool_reaches_the_same_replay(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_AUTO_REJECTED_TOOL"
    _auto_rejected(coord, task_id)

    reply = server.aiworkhub_task_recover_blocked_rework(
        task_id=task_id, validation_only_replay=True
    )

    assert reply["ok"] is True, reply
    card = _card(coord, task_id)
    assert launch_replay_guard.validation_only_replay_authorization(card, task_id) is not None


def test_a_manager_prose_reject_keeps_the_refusal(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_PROSE_REJECT"
    _sealed_review_with_verdict(coord, task_id, _RED_VERDICT)
    assert core.reject_review(task_id, "real defect", to="pending")["ok"] is True
    before = _row(coord, task_id)

    ordinary = _replay(task_id)
    infra_lane = core.recover_blocked_rework(
        task_id, feedback_reason="replay", validation_only_replay=True,
        infra_reject_preimage_out={},
    )

    assert ordinary["ok"] is False, ordinary
    assert infra_lane["ok"] is False, infra_lane
    assert "infra_reject_replay_rejection_not_infrastructure" in infra_lane["stderr"]
    assert _row(coord, task_id) == before
    assert "validation_only_replay_authorization" not in _card(coord, task_id)


def test_typed_mechanical_text_without_a_measured_failure_is_refused(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    # The proof is the retained terminal measurement, never the reason text.
    task_id = "NF03028_TYPED_TEXT_GREEN_TERMINAL"
    _sealed_review_with_verdict(coord, task_id, _GREEN_VERDICT)
    assert core.reject_review(task_id, _TYPED_MECHANICAL_REASON, to="pending")["ok"] is True
    before = _row(coord, task_id)

    result = core.recover_blocked_rework(
        task_id, feedback_reason="replay", validation_only_replay=True,
        infra_reject_preimage_out={},
    )

    assert result["ok"] is False, result
    assert "infra_reject_replay_rejection_not_infrastructure" in result["stderr"]
    assert _row(coord, task_id) == before


def test_tampered_candidate_bytes_fail_closed(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_TAMPERED"
    _auto_rejected(coord, task_id)
    _candidate_file(coord).write_bytes(b"tampered\n")
    before = _row(coord, task_id)

    result = _replay(task_id)

    assert result["ok"] is False, result
    assert _row(coord, task_id) == before
    assert "validation_only_replay_authorization" not in _card(coord, task_id)
    assert _events(coord, task_id, "blocked_rework_recovery") == []


def _record_prior_replay(repo: Path, task_id: str, *, failure_signature: str | None) -> None:
    card = _card(repo, task_id)
    key = validation_replay_policy.replay_key(
        task_id,
        card["rework_predecessor"],
        _newest_terminal(repo, task_id),
        card["rejection_disposition"]["failure_category"],
    )
    if failure_signature is not None:
        key["failure_signature"] = failure_signature
    _insert_event(
        repo,
        task_id,
        "blocked_rework_recovery",
        {"infra_reject_replay": True, "validation_only_replay": True, "automatic_replay_key": key},
    )


def test_same_candidate_same_failure_signature_is_replayed_once(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_REPEATED"
    _auto_rejected(coord, task_id)
    _record_prior_replay(coord, task_id, failure_signature=None)
    before = _row(coord, task_id)

    result = _replay(task_id)

    assert result["ok"] is False, result
    assert validation_replay_policy.REPEATED_REFUSAL in result["stderr"]
    assert _row(coord, task_id) == before


def test_a_different_failure_signature_earns_its_own_replay(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    task_id = "NF03028_NEW_SIGNATURE"
    _auto_rejected(coord, task_id)
    _record_prior_replay(coord, task_id, failure_signature="0" * 64)

    result = _replay(task_id)

    assert result["ok"] is True, result


def test_the_store_precheck_reads_the_same_proof(
    coord: Path, manager: _Manager, candidate_code_terminal: None
) -> None:
    auto_id = "NF03028_PRECHECK_AUTO"
    _auto_rejected(coord, auto_id)
    prose_id = "NF03028_PRECHECK_PROSE"
    _sealed_review_with_verdict(coord, prose_id, _RED_VERDICT)
    assert core.reject_review(prose_id, "real defect", to="pending")["ok"] is True

    assert task_store.auto_mechanical_rejection_pending(
        coord, auto_id, _card(coord, auto_id)
    ) is True
    assert task_store.auto_mechanical_rejection_pending(
        coord, prose_id, _card(coord, prose_id)
    ) is False
