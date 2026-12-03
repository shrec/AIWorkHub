"""NF-2026-01161: a reviewer for a validation_failed target gets its packet.

A failed executed-validation row used to become ``OBSERVATION`` evidence that
``supports_blocker``; the lens requires ``STATIC_EVIDENCE``, so
``ScopedAuditPacket`` raised ``UngroundedBlockerError`` and every correctness
reviewer for a validation_failed candidate died in preparation.  A failed row
that carries its command, exit code and output tail is now static evidence; a
failed row without a tail stays an observation and no longer claims blocker
support.  The evidence-level gate itself is unchanged and still refuses an
observation that claims to ground a blocker.

A preparation that is still refused terminalizes the reviewer attempt with its
own non-retryable substatus, ``reviewer_preparation_refused``, carrying the
refusal text as the blocked reason -- never ``liveness_lost``, which made a
deterministic refusal look like a crash and invited a wasted relaunch.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    process_launcher,
    quality_review_scope,
    quality_reviewer,
    reviewer_reservation_recovery,
    scoped_audit,
    stale_recovery,
    task_fsm,
    task_store,
)
from aiworkhub import terminal_failure_classification as tfc  # noqa: E402
from aiworkhub.evidence_levels import EvidenceLevel  # noqa: E402

_MEASURED_REFUSAL = (
    "quality_review_target_invalid:evidence 'validation-bb2ad80f5fcebb3d3d60' "
    "supports a blocker but its evidence level observation is below the "
    "lens-required level static_evidence"
)


def _scopes(tmp_path: Path, rows: list[dict]) -> dict:
    authority = tmp_path / "authority"
    candidate = tmp_path / "candidate"
    authority.mkdir()
    candidate.mkdir()
    path = candidate / "notes.md"
    path.write_text("changed\n", encoding="utf-8")
    return quality_review_scope.build_scoped_audits(
        authority_repo=authority,
        candidate_repo=candidate,
        task_id="TASK_VF",
        packet_seed="request-vf",
        created_at="2026-12-03T00:00:00Z",
        changed_path_hashes={
            "notes.md": hashlib.sha256(path.read_bytes()).hexdigest()
        },
        source_evidence={"notes.md": {"segments": []}},
        validation=[["python3", "-m", "pytest", "-q", "tests/test_x.py"]],
        terminal_validation=rows,
        lenses=["correctness"],
    )


def _executed(packet: dict) -> list[dict]:
    return [
        row
        for row in packet["test_evidence"]
        if row["description"].startswith("Executed validation returned")
    ]


def test_validation_failed_target_with_one_failed_row_yields_a_packet(
    tmp_path: Path,
) -> None:
    scopes = _scopes(
        tmp_path,
        [
            {
                "declared_command": "python3 -m pytest -q tests/test_x.py",
                "returncode": 1,
                "stdout_tail": "FAILED tests/test_x.py::test_a\n1 failed in 0.20s\n",
            }
        ],
    )
    packet = scopes["correctness"]["packet"]
    assert packet["review_lens"]["required_evidence_level"] == "static_evidence"
    (row,) = _executed(packet)
    assert row["supports_blocker"] is True
    assert row["evidence_level"] == "static_evidence"
    assert "Executed validation returned 1" in row["description"]
    assert "last output line: 1 failed in 0.20s" in row["description"]


def test_failed_row_without_tail_is_an_observation_that_claims_no_blocker(
    tmp_path: Path,
) -> None:
    scopes = _scopes(
        tmp_path,
        [
            {"declared_command": "python3 -m pytest -q", "returncode": 2},
            {
                "declared_command": "ruff check .",
                "returncode": 1,
                "stderr_tail": "Found 3 errors.\n",
            },
        ],
    )
    rows = {row["description"].split(":", 1)[0]: row for row in _executed(
        scopes["correctness"]["packet"]
    )}
    quiet = rows["Executed validation returned 2"]
    assert quiet["evidence_level"] == "observation"
    assert quiet["supports_blocker"] is False
    loud = rows["Executed validation returned 1"]
    assert loud["evidence_level"] == "static_evidence"
    assert loud["supports_blocker"] is True


def test_passing_row_is_still_tested_and_supports_no_blocker(
    tmp_path: Path,
) -> None:
    scopes = _scopes(
        tmp_path,
        [
            {
                "declared_command": "python3 -m pytest -q",
                "returncode": 0,
                "stdout_tail": "3 passed\n",
            }
        ],
    )
    (row,) = _executed(scopes["correctness"]["packet"])
    assert row["evidence_level"] == "tested"
    assert row["supports_blocker"] is False


def test_evidence_level_gate_still_refuses_an_observation_blocker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The builder reads the owner's threshold, not a restated copy.
    assert (
        quality_review_scope.BLOCKER_MIN_EVIDENCE_LEVEL
        is scoped_audit.BLOCKER_MIN_EVIDENCE_LEVEL
    )
    # Lowering only the builder's view of the threshold lets a tail-less
    # failed row (an observation) claim blocker support again; the packet's
    # own lens gate must still refuse it with the measured message.
    monkeypatch.setattr(
        quality_review_scope, "BLOCKER_MIN_EVIDENCE_LEVEL", EvidenceLevel.OBSERVATION
    )
    with pytest.raises(
        (scoped_audit.ScopedAuditValidationError, quality_review_scope.ReviewScopeBuildError),
        match="below the lens-required level static_evidence",
    ):
        _scopes(tmp_path, [{"declared_command": "python3 -m pytest -q", "returncode": 1}])


def _forced_refusal_reason(monkeypatch: pytest.MonkeyPatch) -> str:
    """Drive the launcher's real preparation-refusal branch; return its reason."""

    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)
    manager._prepared_quality_review = (
        lambda target_request_id, target_task_id, progress=None: {
            "ok": False,
            "error": _MEASURED_REFUSAL,
        }
    )
    manager._reviewer_reservation_still_held = lambda request_id: True
    manager._publish_reviewer_progress = lambda *a, **k: None
    failures: list[tuple[str, str]] = []
    manager._terminalize_reviewer_attempt = (
        lambda request_id, task_id, runner, adapter_id, reason="": failures.append(
            (request_id, reason)
        )
    )
    started: list[str] = []
    monkeypatch.setattr(
        quality_reviewer,
        "build_lens_packet",
        lambda *a, **k: started.append("lens_packet") or {},
    )
    manager._launch_reserved_quality_reviewer(
        request_id="RQ-NF01161",
        target_request_id="R-VF",
        target_task_id="T-VF",
        reviewer_task_id="TR-VF",
        runner="claude_review",
        adapter_id="claude",
        lens="correctness",
        model=None,
        timeout_seconds=60,
    )
    assert started == []
    ((request_id, reason),) = failures
    assert request_id == "RQ-NF01161"
    return reason


def _intent_manager(tmp_path: Path) -> process_launcher.ProcessManager:
    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)
    manager.process_dir = tmp_path
    return manager


def _reviewer_event(task_id: str) -> dict:
    return {"task_id": task_id, "runner": "claude_review", "reviewer_claim_epoch": 3}


def test_forced_preparation_refusal_records_its_own_non_retryable_substatus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused preparation terminalizes as ``reviewer_preparation_refused``.

    The launcher's refusal reason goes through the real terminal-intent
    writer; the durable intent (which settlement hands to
    ``task_store.mark_terminal_failure``) names the new substatus and carries
    the refusal text, never ``liveness_lost``.
    """

    reason = _forced_refusal_reason(monkeypatch)
    assert reason == "quality_review_preparation_failed:" + _MEASURED_REFUSAL

    manager = _intent_manager(tmp_path)
    event = _reviewer_event("TR-VF")
    assert (
        manager._record_reviewer_terminal_intent("RQ-NF01161", event, reason)
        == "recorded"
    )
    intent = json.loads(
        manager._reviewer_terminal_intent_path("RQ-NF01161").read_text(encoding="utf-8")
    )
    assert intent["substatus"] == "reviewer_preparation_refused"
    assert intent["substatus"] != "liveness_lost"
    assert intent["blocked_reason"] == reason
    assert _MEASURED_REFUSAL in intent["blocked_reason"]

    # A replay of the same preparation intent is the same intent, not a
    # record failure (the replay check and the write agree on the substatus).
    assert (
        manager._record_reviewer_terminal_intent("RQ-NF01161", event, reason)
        == "already_recorded"
    )


def test_non_preparation_reason_still_records_liveness_lost(tmp_path: Path) -> None:
    manager = _intent_manager(tmp_path)
    assert (
        manager._record_reviewer_terminal_intent(
            "RQ-DEAD", _reviewer_event("TR-DEAD"), "reservation_expired"
        )
        == "recorded"
    )
    intent = json.loads(
        manager._reviewer_terminal_intent_path("RQ-DEAD").read_text(encoding="utf-8")
    )
    assert intent["substatus"] == "liveness_lost"
    assert intent["blocked_reason"] == "reservation_expired"


def test_preparation_refused_settles_blocked_and_is_never_relaunched() -> None:
    substatus = reviewer_reservation_recovery.REVIEWER_PREPARATION_REFUSED_SUBSTATUS
    assert substatus == "reviewer_preparation_refused"
    assert substatus in task_fsm.KNOWN_TERMINAL_SUBSTATUSES
    # Settlement validates the intent's substatus against this exact set.
    assert substatus in task_store.MARK_TERMINAL_FAILURE_SUBSTATUSES
    assert task_fsm.TERMINAL_SUBSTATUS_TO_CALLBACK_CLASS[substatus] == "blocked"
    assert substatus not in task_fsm.LAUNCHER_TERMINAL_SUBSTATUSES
    # Non-retryable: no relaunch set, no provider-runtime group, and a cause
    # whose action is a manager decision with no automatic retry.
    assert substatus not in stale_recovery.RELAUNCH_SUBSTATUSES
    assert substatus not in tfc.PROVIDER_RUNTIME_TERMINAL_SUBSTATUSES
    verdict = tfc.failure_disposition_from_substatus(terminal_substatus=substatus)
    assert verdict["retry_scope"] == tfc.RETRY_SCOPE_NONE
    assert verdict["provider_launched"] is False
