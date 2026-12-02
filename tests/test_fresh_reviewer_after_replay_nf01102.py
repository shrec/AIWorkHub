"""NF-2026-01102: a reviewer the manager launches evaluates; it never inherits a report.

Hosted report 2026-12-02: after ``validation_only_replay`` a NEW reviewer
(bfbf56eb...) came back with the same ``report_sha256`` (a7f3e672...) as the
earlier reviewer d3394966... -- a carried report, not a fresh evaluation.

Reproduction (``test_reproduction_*`` below). The hosted ledger was not
available, so this records the in-tree path that hands an OLD report back for
a NEW launch and the key it matches on:

* code path: ``aiworkhub_quality_reviewer_launch`` ->
  ``ProcessManager.launch_quality_reviewer(refuse_live_lens=True)`` ->
  ``_reserve_quality_reviewer_attempt`` ->
  ``reviewer_reservation_recovery._prefetch_quality_reviewer_reuse`` ->
  ``ProcessManager.existing_lens_reviewer`` ->
  ``review_orchestrator.existing_lens_reviewer`` (sealed branch), whose answer
  the reservation returned as ``reused_existing_reviewer`` with the OLD
  reviewer's request id -- the old report, not a new evaluation.
* key it matched on: ``(target_task_id, target_request_id, target_claim_epoch,
  lens)`` from the reviewer attempt's sealed ``quality_review_attempt`` plus the
  card's verified lens report. Neither the launch origin (manager vs
  automatic) nor the candidate digest (sealed changed-path hashes) was part of
  the key; the new launch's own request id never is.
* limit: a replay commits a fresh claim epoch (``claim_start_exact`` /
  ``next_claim_epoch``), and a launch at that post-replay epoch does not match
  this key, so the hosted ``report_sha256`` collision is not proven to come
  from this path; a launch naming the commissioning epoch does match it.
  Pre-fix evidence for the explicit-launch half on the same fixture is
  ``test_quality_reviewer_launch_reservation``'s
  ``test_nf1131_accepted_reviewer_with_this_claims_sealed_report_is_reused``
  (``refuse=True``), which reserves directly and so keeps today's default.

Fix: an explicit manager launch never reuses a sealed reviewer; automatic
scheduling reuses one only when the reviewer's sealed candidate digest is
byte-identical to the target's, and every reused receipt says
``carried_from=<reviewer task id>``. NF-2026-02293 carry is unchanged.

No provider CLI, no git; the real ProcessManager reservation and ledger.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review
from aiworkhub import review_orchestrator

from test_quality_reviewer_launch_reservation import (  # noqa: F401
    ADAPTER,
    RUNNER,
    TOPIC,
    _manager,
    _nf1131_cards,
    _nf1131_sealed_card,
    _starting,
    _starting_count,
)

TARGET_TASK = "TARGET_TASK"
TARGET_REQUEST = "target-req"
LENS = "correctness"
EPOCH = "2"
HASHES = {"src/a.py": "c" * 64, "tests/test_a.py": "d" * 64}
DIGEST = review_orchestrator.candidate_digest(HASHES)
OTHER_DIGEST = review_orchestrator.candidate_digest({**HASHES, "src/a.py": "e" * 64})
OLD_TASK = "REVIEWER_OLD"
OLD_REQUEST = "done-old"


def _sealed_old_reviewer(
    manager: process_launcher.ProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    *,
    digest: str | None = DIGEST,
    card: dict[str, Any] | None = None,
) -> None:
    """Lens L already reviewed: one accepted reviewer with a verified report."""
    attempt: dict[str, Any] = {
        "target_request_id": TARGET_REQUEST, "target_task_id": TARGET_TASK,
        "lens": LENS, "target_claim_epoch": EPOCH,
    }
    if digest is not None:
        attempt["target_candidate_sha256"] = digest
    manager._append_event(_starting(
        request_id=OLD_REQUEST, task_id=OLD_TASK, expires_at=time.time() + 120.0,
        quality_review_attempt=attempt,
    ))
    manager._append_event({
        "request_id": OLD_REQUEST, "task_id": OLD_TASK, "runner": RUNNER,
        "topic": TOPIC, "adapter_id": ADAPTER, "state": "accepted",
    })
    _nf1131_cards(monkeypatch, {
        OLD_TASK: card if card is not None else _nf1131_sealed_card(OLD_TASK, OLD_REQUEST),
    })


def _replayed_target(hashes: dict[str, str] | None = HASHES) -> dict[str, Any]:
    """The target after validation_only_replay re-presented its candidate."""
    evidence: dict[str, Any] = {
        "request_identity": {
            "request_id": TARGET_REQUEST, "task_id": TARGET_TASK, "claim_epoch": 2,
        },
    }
    if hashes is not None:
        evidence["changed_path_hashes"] = dict(hashes)
    return {
        "task_id": TARGET_TASK, "request_id": TARGET_REQUEST, "claim_epoch": 2,
        "terminal_substatus": "review_ready",
        "terminal_review": {"evidence": evidence},
    }


def _launch(
    manager: process_launcher.ProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    reviewer_task_id: str,
    *,
    explicit: bool,
    target_card: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Drive the real launch to its reservation; never start a provider."""
    card = target_card if target_card is not None else _replayed_target()
    # The replayed target request is an exact ledger request of the target task.
    manager._append_event({
        "request_id": TARGET_REQUEST, "task_id": TARGET_TASK, "runner": RUNNER,
        "topic": "code", "adapter_id": ADAPTER, "state": "review_ready",
    })
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _task_id: card)
    monkeypatch.setattr(manager, "_show_task", lambda _task_id: "{}")
    monkeypatch.setattr(
        process_launcher.quality_review, "assess_reviewer_launch_target",
        lambda **_kwargs: {"can_launch": True},
    )
    monkeypatch.setattr(manager, "_live_reviewer_receipt", lambda *_a, **_k: None)
    real_reserve = manager._reserve_quality_reviewer_attempt
    reserved: list[dict[str, Any]] = []

    def _reserve_then_stop(**kwargs: Any) -> dict[str, Any]:
        receipt = real_reserve(**kwargs)
        reserved.append(receipt)
        if receipt.get("reused_existing_reviewer"):
            return receipt
        return {"ok": False, "error": "stopped_after_reservation"}

    monkeypatch.setattr(manager, "_reserve_quality_reviewer_attempt", _reserve_then_stop)
    result = manager.launch_quality_reviewer(
        target_request_id=TARGET_REQUEST,
        target_task_id=TARGET_TASK,
        reviewer_task_id=reviewer_task_id,
        runner=RUNNER,
        adapter_id=ADAPTER,
        lens=LENS,
        refuse_live_lens=explicit,
        target_claim_epoch=EPOCH,
    )
    return result, reserved


def _assert_fresh(manager, reserved, reviewer_task_id) -> dict[str, Any]:
    assert len(reserved) == 1, reserved
    receipt = reserved[0]
    assert receipt["ok"] is True, receipt
    assert receipt["already_reserved"] is False
    assert "reused_existing_reviewer" not in receipt
    assert "carried_from" not in receipt
    assert receipt["request_id"] != OLD_REQUEST
    assert _starting_count(manager, reviewer_task_id) == 1
    return receipt


# --- reproduction: the key the old report was handed back on ----------------


def test_reproduction_reuse_key_has_no_candidate_digest_or_launch_origin(
    tmp_path, monkeypatch,
):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch, digest=OTHER_DIGEST)
    attempts = manager._lens_reviewer_attempts(
        manager._latest_by_request(), TARGET_TASK, TARGET_REQUEST, LENS
    )
    key = {
        "target_task_id": TARGET_TASK, "target_request_id": TARGET_REQUEST,
        "claim_epoch": EPOCH, "lens": LENS,
    }
    # The legacy lookup (no candidate digest named) matches on the target
    # identity alone: the reviewer sealed to OTHER bytes is still "already bought".
    legacy = review_orchestrator.existing_lens_reviewer(
        manager.repo, attempts=attempts, **key
    )
    assert (legacy or {}).get("task_id") == OLD_TASK
    assert (legacy or {}).get("state") == "sealed"
    # Naming the candidate digest is what keeps it from matching other bytes.
    assert review_orchestrator.existing_lens_reviewer(
        manager.repo, attempts=attempts, candidate_sha256=DIGEST, **key
    ) is None


def test_reproduction_explicit_manager_launch_after_replay_is_fresh(
    tmp_path, monkeypatch,
):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch)

    result, reserved = _launch(manager, monkeypatch, "REVIEWER_NEW", explicit=True)

    # The identity-only key would hand back done-old here (see the module
    # docstring's pre-fix evidence); an explicit launch now reserves afresh.
    assert result == {"ok": False, "error": "stopped_after_reservation"}
    receipt = _assert_fresh(manager, reserved, "REVIEWER_NEW")
    sealed = manager._latest_by_request()[receipt["request_id"]]["quality_review_attempt"]
    assert sealed["target_candidate_sha256"] == DIGEST
    assert sealed["target_claim_epoch"] == EPOCH


# --- automatic scheduling ----------------------------------------------------


def test_automatic_launch_with_identical_digest_carries_and_labels(
    tmp_path, monkeypatch,
):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch)

    result, _reserved = _launch(manager, monkeypatch, "REVIEWER_AUTO", explicit=False)

    assert result["ok"] is True
    assert result["reused_existing_reviewer"] is True
    assert result["request_id"] == OLD_REQUEST
    assert result["task_id"] == OLD_TASK
    assert result["carried_from"] == OLD_TASK
    assert _starting_count(manager, "REVIEWER_AUTO") == 0


def test_automatic_launch_with_changed_digest_is_fresh(tmp_path, monkeypatch):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch)
    changed = _replayed_target({**HASHES, "src/a.py": "e" * 64})

    _result, reserved = _launch(
        manager, monkeypatch, "REVIEWER_AUTO", explicit=False, target_card=changed
    )

    receipt = _assert_fresh(manager, reserved, "REVIEWER_AUTO")
    sealed = manager._latest_by_request()[receipt["request_id"]]["quality_review_attempt"]
    assert sealed["target_candidate_sha256"] == OTHER_DIGEST


@pytest.mark.parametrize(
    ("digest", "target_hashes"),
    [(None, HASHES), (DIGEST, None)],
    ids=["reviewer_sealed_no_digest", "target_digest_unknown"],
)
def test_automatic_launch_without_a_provable_digest_is_fresh(
    tmp_path, monkeypatch, digest, target_hashes,
):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch, digest=digest)

    _result, reserved = _launch(
        manager, monkeypatch, "REVIEWER_AUTO", explicit=False,
        target_card=_replayed_target(target_hashes),
    )

    _assert_fresh(manager, reserved, "REVIEWER_AUTO")


@pytest.mark.parametrize("explicit", [False, True], ids=["automatic", "manager"])
def test_no_digest_on_either_side_keeps_the_claim_epoch_identity_key(
    tmp_path, monkeypatch, explicit,
):
    # A pre-digest reservation looked up for a target whose card seals no
    # changed-path hashes: the claim-epoch identity is the only binding either
    # side recorded, so automatic scheduling decides as before (NF-2026-01158)
    # and still labels the carry -- while an explicit launch is fresh anyway.
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch, digest=None)

    result, reserved = _launch(
        manager, monkeypatch, "REVIEWER_NEW", explicit=explicit,
        target_card=_replayed_target(None),
    )

    if explicit:
        _assert_fresh(manager, reserved, "REVIEWER_NEW")
        return
    assert result["reused_existing_reviewer"] is True
    assert result["request_id"] == OLD_REQUEST
    assert result["carried_from"] == OLD_TASK
    assert _starting_count(manager, "REVIEWER_NEW") == 0


def test_chain_adoption_digest_binding_on_the_real_manager(tmp_path, monkeypatch):
    # The chain reads the same single reuse decision: with no digest on either
    # side it adopts the sealed reviewer (NF-2026-01158 chain adoption), and a
    # chain that names its candidate digest never adopts one that sealed none.
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch, digest=None)
    chain = object.__new__(review_orchestrator.ReviewOrchestrator)
    chain.manager = manager
    identity: dict[str, Any] = {
        "target_task_id": TARGET_TASK, "target_request_id": TARGET_REQUEST,
        "claim_epoch": EPOCH,
    }
    action = SimpleNamespace(
        chain_id=1, lens=LENS, descriptor={"chain_identity": identity},
    )

    found = chain._existing_lens_reviewer(action)
    assert (found or {}).get("task_id") == OLD_TASK
    assert (found or {}).get("state") == "sealed"

    identity["candidate_sha256"] = DIGEST
    assert chain._existing_lens_reviewer(action) is None


def _empty_report_card() -> dict[str, Any]:
    card = _nf1131_sealed_card(OLD_TASK, OLD_REQUEST)
    card["terminal_review"]["evidence"]["quality_review_receipt"]["report"] = {}
    return card


@pytest.mark.parametrize(
    "card",
    [
        _empty_report_card(),
        _nf1131_sealed_card(
            OLD_TASK, OLD_REQUEST, status="pending", worker_status="worker_failed"
        ),
    ],
    ids=["empty_report", "terminal_failed"],
)
@pytest.mark.parametrize("explicit", [True, False], ids=["manager", "automatic"])
def test_unusable_prior_reviewer_always_gets_a_fresh_evaluation(
    tmp_path, monkeypatch, card, explicit,
):
    manager = _manager(tmp_path)
    _sealed_old_reviewer(manager, monkeypatch, card=card)

    _result, reserved = _launch(manager, monkeypatch, "REVIEWER_NEW", explicit=explicit)

    _assert_fresh(manager, reserved, "REVIEWER_NEW")


# --- the orchestrator's two reuse lookups -----------------------------------


def test_chain_adoption_names_its_candidate_digest():
    seen: list[dict[str, Any]] = []

    def finder(**kwargs: Any) -> None:
        seen.append(kwargs)
        return None

    action = SimpleNamespace(
        lens=LENS,
        descriptor={"chain_identity": {
            "target_task_id": TARGET_TASK, "target_request_id": TARGET_REQUEST,
            "claim_epoch": EPOCH, "candidate_sha256": DIGEST,
        }},
    )
    driver = SimpleNamespace(manager=SimpleNamespace(existing_lens_reviewer=finder))
    assert review_orchestrator.ReviewOrchestrator._existing_lens_reviewer(
        driver, action
    ) is None
    assert seen == [{
        "target_task_id": TARGET_TASK, "target_request_id": TARGET_REQUEST,
        "claim_epoch": EPOCH, "lens": LENS, "candidate_sha256": DIGEST,
    }]


def test_replay_carry_lookup_labels_carried_from(monkeypatch):
    rows = [{"lens": LENS, "task_id": OLD_TASK, "request_id": OLD_REQUEST}]
    monkeypatch.setattr(
        process_launcher_accept_review, "carried_reviewer_evidence",
        lambda *_a, **_k: [dict(row) for row in rows],
    )
    lookup = review_orchestrator._carried_lens_lookup(
        object(), {}, TARGET_TASK, TARGET_REQUEST
    )
    assert lookup is not None
    assert lookup(LENS) == {
        "task_id": OLD_TASK, "request_id": OLD_REQUEST, "state": "sealed",
        "carried_from": OLD_TASK,
    }
    assert review_orchestrator._lens_held_elsewhere(lookup, LENS, sealed_only=True)
