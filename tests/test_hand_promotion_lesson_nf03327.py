"""NF-2026-03327: a hand promotion records the acceptance evidence its lesson needs.

``accept_hand_promotion`` handed ``task_engine.accept_review`` an evidence
mapping without ``acceptance_evidence_record``, so
``learning_commit_store._canonical_acceptance_reference`` refused every lesson
for such a card with ``learning_commit_acceptance_evidence_invalid``. These
tests drive the real hand-promotion entry over NF-2026-02524's environment
(imported, not restated) with the launcher's real
``_canonical_outcome_evidence``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import MethodType, SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    evidence_levels,
    learning_commit_store,
    process_launcher,
    process_launcher_acceptance,
    task_store,
)

import test_hand_promotion_accept_nf02524 as _nf02524  # noqa: E402

TARGET = _nf02524.TARGET
TASK_ID = _nf02524.TASK_ID
REQUEST_ID = _nf02524.REQUEST_ID
LANDED = _nf02524.LANDED
REASON = _nf02524.REASON


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    made = _nf02524._make_env(tmp_path, monkeypatch)
    # The accept environment stubs the evidence builders; the lesson gate
    # validates what the REAL ones produce, so bind those. The environment
    # also swaps ``process_launcher.evidence_levels`` for a namespace with no
    # ``EvidenceRecord``, which the real builder constructs: give that fake the
    # real record class (the fake's other members stay as the accept flow needs).
    monkeypatch.setattr(
        process_launcher.evidence_levels,
        "EvidenceRecord",
        evidence_levels.EvidenceRecord,
        raising=False,
    )
    for name in ("_attempt_evidence_reference", "_canonical_outcome_evidence"):
        monkeypatch.setattr(
            made.manager, name, MethodType(getattr(process_launcher.ProcessManager, name), made.manager)
        )
    return made


def _hand_accept(env: SimpleNamespace) -> dict:
    hand_sha = _nf02524._commit(
        env.repo, {TARGET: LANDED}, "manager lands the candidate by hand"
    )
    return _nf02524._accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})


def test_hand_promotion_records_a_fixed_and_verified_acceptance_record(env) -> None:
    result = _hand_accept(env)

    assert result["ok"] is True, result
    card = task_store.get_task(env.repo, TASK_ID)
    record = evidence_levels.validate_evidence_record(
        card["accept_evidence"]["acceptance_evidence_record"]
    )
    assert record.evidence_level == evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED
    assert record.reference
    assert record.verified_by == "claude:sess-nf01436"
    assert "by hand" in str(record.message)


def test_a_lesson_for_a_hand_promoted_card_resolves_its_acceptance_reference(env) -> None:
    assert _hand_accept(env)["ok"] is True
    card = task_store.get_task(env.repo, TASK_ID)

    # On the old code this raised learning_commit_acceptance_evidence_invalid.
    reference = learning_commit_store._canonical_acceptance_reference(card, REQUEST_ID)

    assert reference == card["accept_evidence"]["acceptance_evidence_record"]["reference"]


@pytest.mark.parametrize(
    "error", [ValueError("no_manifest"), TypeError("no_manifest"), AttributeError("no_manifest")]
)
def test_a_manifest_that_cannot_carry_a_record_still_accepts_without_one(
    env, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def cannot_build(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(env.manager, "_canonical_outcome_evidence", cannot_build)

    result = _hand_accept(env)

    assert result["ok"] is True, result
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")
    assert "acceptance_evidence_record" not in card["accept_evidence"]


def test_the_real_record_builder_yields_a_valid_record_for_the_sealed_manifest(
    tmp_path: Path,
) -> None:
    # Git-free: the record the hand accept stores is exactly what the real
    # launcher builder returns for the sealed manifest shape the accept sees.
    manager = SimpleNamespace(repo=tmp_path)
    manager._attempt_evidence_reference = MethodType(
        process_launcher.ProcessManager._attempt_evidence_reference, manager
    )
    raw = process_launcher.ProcessManager._canonical_outcome_evidence(
        manager,
        REQUEST_ID,
        _nf02524._nf01436._manifest(),
        level=evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED,
        verified_by="claude:sess-nf01436",
        message="The manager committed this candidate by hand and the commit was verified.",
    )

    record = evidence_levels.validate_evidence_record(raw)

    assert record.evidence_level == evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED
    assert record.reference


def _drive_accept_hand_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict, dict]:
    """Run the real ``accept_hand_promotion`` git-free; return (result, evidence).

    Only the git-bound collaborators are stubbed (the commit verification and
    the receipt builder); the evidence builders are the launcher's real ones.
    ``task_engine.accept_review`` is captured and refuses, so nothing after the
    evidence hand-off runs.
    """
    manager = SimpleNamespace(repo=tmp_path)
    for name in ("_attempt_evidence_reference", "_canonical_outcome_evidence"):
        setattr(
            manager, name, MethodType(getattr(process_launcher.ProcessManager, name), manager)
        )
    monkeypatch.setattr(
        process_launcher_acceptance,
        "verify_hand_promotion",
        lambda *_args, **_kwargs: (
            {
                "commit_sha": "a" * 40,
                "commit_paths": [TARGET],
                "changed_path_hashes": {TARGET: "0" * 64},
            },
            "",
        ),
    )
    monkeypatch.setattr(
        process_launcher_acceptance, "accepted_outcome_receipt", lambda *_a, **_k: {}
    )
    captured: dict = {}

    def capture(*_args, **kwargs) -> dict:
        captured.update(kwargs["evidence"])
        return {"ok": False, "stderr": "captured"}

    seams = SimpleNamespace(
        enter_promotion_lock=lambda: None,
        review_gate=lambda **_kwargs: None,
        task_engine=SimpleNamespace(accept_review=capture),
    )
    result = process_launcher_acceptance.accept_hand_promotion(
        manager,
        request_id=REQUEST_ID,
        task_id=TASK_ID,
        card={
            "allowed_writes": [TARGET],
            "claim_epoch": 1,
            "terminal_review": {"substatus": "review_ready"},
        },
        evidence={
            "workspace": {"base_oid": "b" * 40},
            "attempt_artifact_manifest": _nf02524._nf01436._manifest(),
        },
        latest={},
        runner="runner",
        topic="topic",
        hand_promotion={"commit_sha": "a" * 40, "reason": REASON},
        actor="claude:sess-nf01436",
        started_at="2026-01-01T00:00:00+00:00",
        seams=seams,
    )
    return result, captured


def test_accept_hand_promotion_hands_over_a_valid_acceptance_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, captured = _drive_accept_hand_promotion(tmp_path, monkeypatch)

    assert result["error"].startswith("hand_promotion_finalize_failed:captured"), result
    record = evidence_levels.validate_evidence_record(captured["acceptance_evidence_record"])
    assert record.evidence_level == evidence_levels.EvidenceLevel.FIXED_AND_VERIFIED
    assert record.reference
    assert record.verified_by == "claude:sess-nf01436"
    assert "by hand" in str(record.message)


def test_the_handed_over_record_resolves_as_the_lesson_acceptance_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _result, captured = _drive_accept_hand_promotion(tmp_path, monkeypatch)
    card = {
        "status": "finished",
        "worker_status": "done",
        "accepted_request_id": REQUEST_ID,
        "accept_evidence": captured,
    }

    reference = learning_commit_store._canonical_acceptance_reference(card, REQUEST_ID)

    assert reference == captured["acceptance_evidence_record"]["reference"]

    # The pre-change evidence mapping (no record) is what the lesson gate refused.
    without = {key: value for key, value in captured.items() if key != "acceptance_evidence_record"}
    with pytest.raises(
        learning_commit_store.LearningCommitStoreError,
        match="learning_commit_acceptance_evidence_invalid",
    ):
        learning_commit_store._canonical_acceptance_reference(
            {**card, "accept_evidence": without}, REQUEST_ID
        )
