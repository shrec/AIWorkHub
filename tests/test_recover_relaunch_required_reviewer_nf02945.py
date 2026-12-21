"""NF-2026-02945: a relaunch after recover_blocked_rework gets its required reviewer.

Seen on 0.13.44: a card recovered with an allowed_writes amendment was
relaunched, its new request reached review_ready, and 75 minutes later its
packet still read ``reviewer_request_ids []`` and
``required_reviewer_missing:correctness`` while normally launched cards got
their reviewer automatically.

``allowed_writes`` is not part of the review contract
(``CONTRACT_IDENTITY_FIELDS``), so a relaunch that re-presents the predecessor's
bytes matches the PRE-recovery chain's hash-keyed replay key. The new chain's
correctness launch then completed as a ``replay`` naming a reviewer bound to the
old request -- no reviewer for the current request was ever launched, and lens
settlement read the replay receipt as coverage, so nothing relaunched it.

Fakes only: no provider CLI is started.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_blocked_rework_recovery as recovery  # noqa: E402
import test_review_orchestrator as base  # noqa: E402
from aiworkhub import review_orchestrator, task_store  # noqa: E402

NOW = base.NOW
TASK = "TARGET"
AMENDED_PATH = "src/aiworkhub/service.py"
FEEDBACK = "NeedFix: the fix also has to touch src/aiworkhub/service.py"
PRE_RECOVERY_REQUEST = "pre-recovery-request"
PRE_RECOVERY_REVIEWER = "pre-recovery-correctness-reviewer"


def _recovered_card(tmp_path: Path) -> dict:
    """recover_blocked_rework with an allowed_writes amendment, for real."""
    repo = recovery._setup_repo(tmp_path)
    recovery._insert_blocked_task(repo, TASK, reject_review_reason=FEEDBACK)
    before = review_orchestrator.contract_identity_digest(task_store.get_task(repo, TASK))

    ok, state = task_store.recover_blocked_rework(
        repo, TASK, actor="coordinator", feedback_reason=FEEDBACK,
        allowed_writes_amendment=[AMENDED_PATH],
    )

    assert (ok, state) == (True, "recovered")
    card = task_store.get_task(repo, TASK)
    assert card["status"] == "pending"
    assert AMENDED_PATH in card["allowed_writes"]
    assert card["recovery_epoch"] == 1
    # The amendment widens the scope, not the review contract: identical
    # relaunch bytes carry the pre-recovery chain's replay key.
    assert review_orchestrator.contract_identity_digest(card) == before
    return card


def _relaunched_status(card: dict) -> dict:
    """The relaunched request at review_ready, on the recovered card."""
    status = base._sealed_target_status(
        evidence_overrides={"quality_gate": base._high_tier_gate()},
        claim_epoch=str(card["recovery_epoch"]),
    )
    carried = {
        key: card[key]
        for key in (
            *review_orchestrator.CONTRACT_IDENTITY_FIELDS,
            "allowed_writes", "recovery_epoch", "recovered_from_blocked_at",
        )
        if key in card
    }
    status["task_card"] = {**carried, **status["task_card"]}
    return status


def _queue_card(status: dict) -> dict:
    card = status["task_card"]
    return {
        "task_id": TASK,
        "topic": "task_mcp",
        "runner": "grok_4.6",
        "status": "review",
        "terminal_substatus": "review_ready",
        "terminal_review": card["terminal_review"],
        "claim_epoch": card["claim_epoch"],
    }


def _bind_pre_recovery_replay(monkeypatch, card: dict) -> None:
    """The pre-recovery chain already ingested a correctness report for these bytes."""
    source_epoch = str(int(card["recovery_epoch"]) - 1)

    def _sources(_db, *, target_task_id, candidate_sha256, contract_identity_sha256,
                 exclude_chain_id):
        assert target_task_id == TASK
        return {"correctness": {
            "source_chain_id": int(exclude_chain_id) + 1000,
            "source_target_request_id": PRE_RECOVERY_REQUEST,
            "source_claim_epoch": source_epoch,
            "source_packet_sha256": "a" * 64,
            "reviewer_request_id": PRE_RECOVERY_REVIEWER,
            "reviewer_task_id": "QUALITY_REVIEW_PRE_RECOVERY_CORRECTNESS",
            # The pre-recovery episode's own reviewer, on its own route.
            "reviewer_route": {
                "runner": "pre_recovery_runner",
                "adapter_id": "pre_recovery_adapter",
                "model": "pre-recovery-model",
            },
            "candidate_sha256": candidate_sha256,
            "contract_identity_sha256": contract_identity_sha256,
        }}

    monkeypatch.setattr(review_orchestrator.review_lifecycle, "replay_sources", _sources)
    monkeypatch.setattr(
        review_orchestrator.ReviewOrchestrator, "_replay_source_receipt_missing",
        lambda *_args, **_kwargs: False,
    )


def _driver(tmp_path: Path, monkeypatch, card: dict):
    base._stub_archive(monkeypatch)
    _bind_pre_recovery_replay(monkeypatch, card)
    status = _relaunched_status(card)
    base._patch_queue(monkeypatch, [_queue_card(status)])
    # The hub's own repo, apart from the store the recovery leg wrote: the
    # relaunched request is served by the fake manager's status alone.
    hub = tmp_path / "hub"
    hub.mkdir()
    manager = base._Manager(hub)
    manager.target_status = status
    db = tmp_path / "nf02945.sqlite"
    driver = review_orchestrator.ReviewOrchestrator(
        manager, db_path=db, route_selector=base._route,
    )
    return manager, driver, db


def _drain(manager, driver) -> None:
    for lens in review_orchestrator.LENSES:
        manager.status_results["review-request-" + lens] = base._review_status(
            lens, candidate_sha256=base._SEALED_CANDIDATE_SHA256,
        )
    for _ in range(12):
        driver.drain(max_actions=1, now=NOW)


def _launched(manager, lens: str) -> int:
    return sum(1 for row in manager.launches if row["lens"] == lens)


def _past_settle_window() -> datetime:
    return datetime.now(timezone.utc) + timedelta(
        seconds=10 * review_orchestrator._LENS_SETTLE_WINDOW_SECONDS
    )


def test_recover_relaunch_review_ready_launches_correctness_reviewer_once(
    tmp_path: Path, monkeypatch,
) -> None:
    card = _recovered_card(tmp_path)
    manager, driver, db = _driver(tmp_path, monkeypatch, card)

    first = review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    assert first["review_recovery_ensured"] == 1
    _drain(manager, driver)

    # Exactly like a normally launched card: a fresh reviewer for THIS request.
    assert _launched(manager, "correctness") == 1
    assert _launched(manager, "security") == 1

    # Later passes find the reviewer and buy no second one (NF-2026-02925).
    review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    driver.drain(now=NOW)
    driver.settle_required_lenses(max_relaunches=4, now=_past_settle_window())
    assert _launched(manager, "correctness") == 1
    assert _launched(manager, "security") == 1


def test_settlement_launches_a_replayed_lens_with_no_reviewer_for_this_request(
    tmp_path: Path, monkeypatch,
) -> None:
    card = _recovered_card(tmp_path)
    manager, driver, db = _driver(tmp_path, monkeypatch, card)
    # The stranded legacy shape: the pre-recovery replay was honoured, so the
    # correctness launch completed with no reviewer bound to this request.
    with monkeypatch.context() as legacy:
        legacy.setattr(
            review_orchestrator.ReviewOrchestrator, "_replay_voided_by_recovery",
            lambda *_args, **_kwargs: False,
        )
        review_orchestrator.recover_review_ready_targets(manager, db_path=db)
        _drain(manager, driver)
    assert _launched(manager, "correctness") == 0

    settled = driver.settle_required_lenses(max_relaunches=4, now=_past_settle_window())

    assert settled["completed"] == 1, settled
    assert _launched(manager, "correctness") == 1
    driver.settle_required_lenses(max_relaunches=4, now=_past_settle_window())
    assert _launched(manager, "correctness") == 1, "relaunched once, not once per pass"


def test_replay_from_before_recovery_is_void_only_without_a_carried_receipt() -> None:
    replay = {"source_claim_epoch": "0", "reviewer_request_id": PRE_RECOVERY_REVIEWER}
    recovered = {"recovery_epoch": 1}

    assert review_orchestrator.replay_predates_recovery(recovered, replay)
    # The accept fold carries this very reviewer: the replay stands.
    assert not review_orchestrator.replay_predates_recovery(
        recovered, replay, carried_reviewer_request_id=PRE_RECOVERY_REVIEWER,
    )
    # A replay sourced at or after the recovery, or a never-recovered card.
    assert not review_orchestrator.replay_predates_recovery(
        recovered, {**replay, "source_claim_epoch": "1"},
    )
    assert not review_orchestrator.replay_predates_recovery({}, replay)
    # An unreadable source epoch on a recovered card buys a fresh reviewer.
    assert review_orchestrator.replay_predates_recovery(
        recovered, {**replay, "source_claim_epoch": ""},
    )
