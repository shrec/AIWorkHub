"""NF-2026-02539: the automatic lens chain reviews a sealed validation_failed candidate.

Measured on needfix-NF-2026-02505: the product code was sound, one declared
validation failed only on a wall-clock bound, and the manager's prepared
``manager_correction`` was refused with ``required_reviewer_missing`` for both
lenses -- the chain was only ever seeded on the review_ready path, so both
reviewers had to be launched by hand.

These tests pin the fix:

* ONE predicate (``review_orchestrator.reviewable_validation_failed``) decides
  which validation_failed candidates qualify, and every failing gate names a
  refusal;
* the orchestrator's readiness checks and ``recover_review_ready_targets``
  accept exactly that predicate; the tier's required lenses launch once each
  and a second recovery pass launches nothing new;
* the NF-2026-01845 reviewer-launch gate admits an automatic launch only for a
  matching target, and a manual launch reuses a live reviewer;
* the candidate is never auto-accepted: accept without a correction is refused
  exactly as before, and with the lenses reported a correction lands without a
  manual reviewer launch.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_manager_correction_validation_failed_nf01845 as _nf01845  # noqa: E402
import test_review_orchestrator as _tro  # noqa: E402

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_accept_review,
    quality_evidence,
    review_orchestrator,
    task_store,
    validation_auto_rework,
)

OUTPUT = "src/aiworkhub/service.py"
HIGH_TIER_LENSES = ["correctness", "security"]


def _high_tier_gate() -> dict:
    return {
        "schema_id": "aiworkhub.completion_quality_gate.v1",
        "applicable": True,
        "passed": True,
        "blocking_checks": [],
        "review_risk_profile": {
            "effective_tier": "high",
            "required_reviewer_lenses": list(HIGH_TIER_LENSES),
        },
    }


def _present_record(path: str, pattern: str | None = None) -> dict:
    """A satisfied ``validate_required_outputs`` record: the file was read."""
    return {
        "pattern": pattern if pattern is not None else path,
        "path": path,
        "bytes": 12,
        "sha256": "e" * 64,
        "unchanged_allowed": False,
    }


def _reviewable_card(**card_overrides: object) -> dict:
    """A validation_failed card in the shape the finalizer seals.

    No ``attempt_artifact_manifest`` in the evidence: on the validation_failed
    path that lives on the finalization event only.
    """
    evidence = {
        "request_id": "target-request",
        "request_identity": {
            "request_id": "target-request",
            "task_id": "TARGET",
            "claim_epoch": "1",
        },
        "changed_paths": [OUTPUT],
        "changed_path_hashes": _tro._sealed_changed_path_hashes(),
        "rework_delta": {
            "schema_id": "aiworkhub.rework_delta_descriptor.v1",
            "sealed": True,
            "artifact_sha256": "d" * 64,
        },
        "required_outputs": [_present_record(OUTPUT)],
        "validation": [{"command": "python -m pytest -q tests/test_x.py", "returncode": 1}],
        "worker_mcp_gate": {"gated": True, "satisfied": True},
        "quality_gate": _high_tier_gate(),
        "validation_auto_rework": {"decision": "manager"},
        "workspace": {
            "request_id": "target-request",
            "path": "/candidate/worktree",
            "base_oid": "base-oid",
        },
        "source_graph_partition_readiness": {"target": True},
    }
    card = {
        "task_id": "TARGET",
        "topic": "task_mcp",
        "runner": "grok_4.6",
        "status": "review",
        "worker_status": "review",
        "terminal_substatus": "validation_failed",
        "claim_epoch": "1",
        "required_outputs": [OUTPUT],
        "terminal_review": {"substatus": "validation_failed", "evidence": evidence},
        "evidence": {"source_graph_partition_readiness": {"target": True}},
    }
    card.update(card_overrides)
    return card


def _evidence(card: dict) -> dict:
    return card["terminal_review"]["evidence"]


def _registration(card: dict) -> dict:
    return review_orchestrator.candidate_registration(
        metadata={"task_id": "TARGET", "request_id": "target-request", "claim_epoch": 1},
        artifact_receipt={"manifest_sha256": "a" * 64},
        changed_path_hashes=_evidence(card)["changed_path_hashes"],
        quality_gate=_evidence(card)["quality_gate"],
    )


def _status(card: dict) -> dict:
    """``ProcessManager.status`` for the target: the finalize event is latest."""
    return {
        "ok": True,
        "state": "validation_failed",
        "task_card": card,
        "latest_event": {
            "request_id": "target-request",
            "state": "validation_failed",
            "review_automation": {
                "state": "seeded",
                "registration": _registration(card),
            },
        },
    }


# --- the one predicate -----------------------------------------------------


def test_sealed_green_validation_failed_candidate_matches_the_predicate() -> None:
    card = _reviewable_card()
    assert review_orchestrator.validation_failed_review_refusal(card) == ""
    assert review_orchestrator.reviewable_validation_failed(card) is True


def _mutate(path: tuple[str, ...], value: object):
    def apply(card: dict) -> None:
        target = card
        for key in path[:-1]:
            target = target[key]
        if value is _DROP:
            target.pop(path[-1], None)
        else:
            target[path[-1]] = value
    return apply


_DROP = object()
_EV = ("terminal_review", "evidence")


@pytest.mark.parametrize(
    "mutation, reason",
    [
        (_mutate(("terminal_substatus",), "review_ready"), "not_validation_failed_review"),
        (_mutate(("worker_status",), "running"), "not_validation_failed_review"),
        (_mutate(("work_kind",), "blind_shard"), review_orchestrator.BLIND_CARD_SKIP_REASON),
        (_mutate((*_EV, "quality_gate", "passed"), False), "quality_gate_not_passed"),
        (_mutate((*_EV, "quality_gate"), _DROP), "quality_gate_not_passed"),
        (_mutate((*_EV, "worker_mcp_gate", "satisfied"), False), "worker_mcp_gate_not_passed"),
        (_mutate((*_EV, "worker_mcp_gate"), _DROP), "worker_mcp_gate_not_passed"),
        (_mutate((*_EV, "required_outputs"), []), "required_outputs_missing"),
        (_mutate((*_EV, "required_outputs"), _DROP), "required_outputs_unreadable"),
        (_mutate(("required_outputs",), "not-a-list"), "required_outputs_unreadable"),
        (_mutate((*_EV, "changed_path_hashes"), {}), "candidate_hashes_unsealed"),
        (
            _mutate((*_EV, "rework_delta"), {"sealed": False, "reason": "rework_delta_seal_failed:x"}),
            "rework_delta_unsealed",
        ),
        (_mutate((*_EV, "rework_delta"), _DROP), "rework_delta_unsealed"),
        (
            _mutate((*_EV, "validation_auto_rework"),
                    {"decision": validation_auto_rework.DECISION_AUTO_RETURN}),
            "validation_auto_rework_scheduled",
        ),
        (_mutate((*_EV, "validation_auto_rework"), _DROP), "validation_auto_rework_unreadable"),
        (_mutate(("terminal_review",), _DROP), "terminal_evidence_unreadable"),
    ],
)
def test_every_failing_gate_names_a_refusal(mutation, reason: str) -> None:
    card = _reviewable_card()
    mutation(card)
    assert review_orchestrator.validation_failed_review_refusal(card) == reason
    assert review_orchestrator.reviewable_validation_failed(card) is False


def test_unreadable_card_is_refused() -> None:
    assert review_orchestrator.validation_failed_review_refusal(None) == "card_unreadable"
    assert review_orchestrator.reviewable_validation_failed("garbage") is False


def test_glob_declared_output_is_covered_by_its_record_pattern() -> None:
    card = _reviewable_card(required_outputs=["tests/test_*.py"])
    _evidence(card)["required_outputs"] = [
        _present_record("tests/test_widget.py", pattern="tests/test_*.py"),
    ]
    assert review_orchestrator.validation_failed_review_refusal(card) == ""

    _evidence(card)["required_outputs"] = [
        _present_record("docs/notes.md", pattern="docs/*.md"),
    ]
    assert review_orchestrator.validation_failed_review_refusal(card) == (
        "required_outputs_missing"
    )


@pytest.mark.parametrize(
    "mcp_gate",
    [
        {"satisfied": True},                       # gated absent: unknown
        {"gated": None, "satisfied": True},        # gated not a bool
        {"gated": "true", "satisfied": True},      # gated not a bool
        {"gated": 1, "satisfied": True},           # an int is not a bool
        {"gated": True},                           # gated, satisfied absent
        {"gated": True, "satisfied": "yes"},       # gated, satisfied not True
    ],
)
def test_worker_mcp_gate_without_a_bool_gated_or_satisfied_is_refused(mcp_gate) -> None:
    """Finding 2: ``gated`` must be a bool; when True, ``satisfied`` must be True."""
    card = _reviewable_card()
    _evidence(card)["worker_mcp_gate"] = mcp_gate
    assert review_orchestrator.validation_failed_review_refusal(card) == (
        "worker_mcp_gate_not_passed"
    )


def test_ungated_worker_mcp_gate_still_qualifies() -> None:
    card = _reviewable_card()
    _evidence(card)["worker_mcp_gate"] = {"gated": False, "satisfied": True}
    assert review_orchestrator.validation_failed_review_refusal(card) == ""


@pytest.mark.parametrize(
    "decision",
    [validation_auto_rework.DECISION_STALE_PLAN, "retry_later", "MANAGER", "x" * 300],
)
def test_unrecognised_validation_auto_rework_decision_is_refused(decision: str) -> None:
    """Finding 3: only the decisions that leave the call to the manager qualify."""
    card = _reviewable_card()
    _evidence(card)["validation_auto_rework"] = {"decision": decision}
    reason = review_orchestrator.validation_failed_review_refusal(card)
    assert reason == "validation_auto_rework_unrecognised:" + decision[:80]
    assert review_orchestrator.reviewable_validation_failed(card) is False

    _evidence(card)["validation_auto_rework"] = {
        "decision": validation_auto_rework.DECISION_MANAGER,
    }
    assert review_orchestrator.validation_failed_review_refusal(card) == ""


@pytest.mark.parametrize(
    "record",
    [
        {"path": OUTPUT},                                            # names only
        {"pattern": OUTPUT, "path": OUTPUT},                         # names only
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": "", "bytes": 3},
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": None, "bytes": 3},
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": "e" * 64},     # no byte count
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": "e" * 64, "bytes": True},
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": "e" * 64, "bytes": -1},
        {"pattern": OUTPUT, "path": OUTPUT, "sha256": "e" * 64, "bytes": "3"},
    ],
)
def test_required_output_record_that_does_not_show_presence_is_not_coverage(
    record: dict,
) -> None:
    """Finding 4: a record that only names the path is not evidence it exists."""
    card = _reviewable_card()
    _evidence(card)["required_outputs"] = [record]
    assert review_orchestrator.validation_failed_review_refusal(card) == (
        "required_outputs_missing"
    )
    # The satisfied writer shape (a zero-byte allow_empty output included) covers it.
    _evidence(card)["required_outputs"] = [{**_present_record(OUTPUT), "bytes": 0}]
    assert review_orchestrator.validation_failed_review_refusal(card) == ""


# --- the orchestrator's readiness gates use it ------------------------------


def test_readiness_gates_accept_exactly_the_predicate() -> None:
    good = _status(_reviewable_card())
    assert review_orchestrator._status_review_ready(good) is True
    assert review_orchestrator._target_status_review_ready(good) is True

    bad_card = _reviewable_card()
    _evidence(bad_card)["quality_gate"]["passed"] = False
    bad = _status(bad_card)
    assert review_orchestrator._status_review_ready(bad) is False
    assert review_orchestrator._target_status_review_ready(bad) is False

    # The registration on the event is the identity source a manifest-less
    # validation_failed card resolves to.
    resolved = review_orchestrator.resolve_target_identity(good)
    assert resolved["conflict"] == ""
    assert resolved["identity_source"] == "review_automation_registration"
    assert resolved["identity"]["candidate_sha256"] == _tro._SEALED_CANDIDATE_SHA256


def _driver_env(monkeypatch, tmp_path: Path, card: dict):
    _tro._stub_archive(monkeypatch)
    _tro._patch_queue(monkeypatch, [copy.deepcopy(card)])
    manager = _tro._Manager(tmp_path)
    manager.target_status = _status(card)
    db = tmp_path / "nf02539.sqlite"
    driver = review_orchestrator.ReviewOrchestrator(
        manager, db_path=db, route_selector=_tro._route,
    )
    return manager, driver, db


def test_recovery_launches_the_tier_lenses_once_for_a_reviewable_candidate(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, db = _driver_env(monkeypatch, tmp_path, _reviewable_card())

    first = review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    assert first["review_recovery_scanned"] == 1
    assert first["review_recovery_ensured"] == 1
    assert first["review_recovery_failed"] == 0
    for lens in HIGH_TIER_LENSES:
        manager.status_results["review-request-" + lens] = _tro._review_status(
            lens, candidate_sha256=_tro._SEALED_CANDIDATE_SHA256
        )
    for _ in range(12):
        assert driver.drain(max_actions=1, now=_tro.NOW).failed == 0
        if sorted(row["lens"] for row in manager.launches) == HIGH_TIER_LENSES:
            break
    assert sorted(row["lens"] for row in manager.launches) == HIGH_TIER_LENSES
    # Automatic launches never carry the manager-only flag.
    assert all(not row.get("refuse_live_lens") for row in manager.launches)

    second = review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    driver.drain(now=_tro.NOW)
    assert second["review_recovery_failed"] == 0
    # The second pass may re-ensure the (idempotent) chain, as it does for a
    # review_ready target; what it must never do is buy a second reviewer.
    assert sorted(row["lens"] for row in manager.launches) == HIGH_TIER_LENSES
    # The target is never auto-accepted (reviewer children's own accepts are
    # the orchestrator's normal handling of their reports).
    assert ("target-request", "TARGET") not in manager.accepts
    assert review_orchestrator.AUTOMATIC_TARGET_ACCEPT_ENABLED is False


def _drain_recovered(monkeypatch, tmp_path: Path, card: dict):
    manager, driver, db = _driver_env(monkeypatch, tmp_path, card)
    recovered = review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    assert recovered["review_recovery_ensured"] == 1
    for lens in HIGH_TIER_LENSES:
        manager.status_results["review-request-" + lens] = _tro._review_status(
            lens, candidate_sha256=_tro._SEALED_CANDIDATE_SHA256
        )
    for _ in range(12):
        driver.drain(max_actions=1, now=_tro.NOW)
    return manager


def test_validation_failure_count_alone_is_excused_for_a_reviewable_candidate(
    monkeypatch, tmp_path: Path,
) -> None:
    """Finding 1, the excused side: the in-epoch measured validation failure the
    candidate is known for does not turn into a mechanical rejection."""
    assert review_orchestrator.VALIDATION_FAILURE_COUNT_FIELD in (
        review_orchestrator.MECHANICAL_FAILURE_COUNT_FIELDS
    )
    card = _reviewable_card(deterministic_verification=_tro._verdict(failed=1, missing=0))
    assert review_orchestrator.mechanical_failure_reason(card, "1").startswith(
        "mechanically_failing_candidate:"
    )
    assert review_orchestrator.reviewable_validation_failed(card) is True

    manager = _drain_recovered(monkeypatch, tmp_path, card)

    assert sorted(row["lens"] for row in manager.launches) == HIGH_TIER_LENSES
    assert not any(
        event.get("event_type") == "review_orchestrator_mechanical_rework"
        for event in manager.events
    )


@pytest.mark.parametrize("failed", [0, 1])
def test_reviewable_candidate_with_another_mechanical_failure_is_still_returned(
    monkeypatch, tmp_path: Path, failed: int,
) -> None:
    """Finding 1: only the validation-failure count is excused. A reviewable
    validation_failed card that ALSO carries a different measured mechanical
    failure (a missing required output) still gets ``mechanical_rework``."""
    card = _reviewable_card(
        deterministic_verification=_tro._verdict(failed=failed, missing=1)
    )
    assert review_orchestrator.reviewable_validation_failed(card) is True

    manager = _drain_recovered(monkeypatch, tmp_path, card)

    assert manager.launches == []
    event = next(
        event for event in reversed(manager.events)
        if event.get("event_type") == "review_orchestrator_mechanical_rework"
    )
    assert event["review_automation"]["state"] == "mechanical_rework"
    assert "missing_required_output_count=1" in event["review_automation"]["reason"]


@pytest.mark.parametrize(
    "mutation",
    [
        _mutate((*_EV, "quality_gate", "passed"), False),
        _mutate((*_EV, "worker_mcp_gate", "satisfied"), False),
        _mutate((*_EV, "required_outputs"), []),
        _mutate((*_EV, "rework_delta"), {"sealed": False, "reason": "refused"}),
        _mutate((*_EV, "validation_auto_rework"),
                {"decision": validation_auto_rework.DECISION_AUTO_RETURN}),
    ],
)
def test_non_matching_validation_failed_candidate_gets_no_automatic_reviewer(
    monkeypatch, tmp_path: Path, mutation,
) -> None:
    card = _reviewable_card()
    mutation(card)
    manager, driver, db = _driver_env(monkeypatch, tmp_path, card)

    result = review_orchestrator.recover_review_ready_targets(manager, db_path=db)
    assert result["review_recovery_ensured"] == 0
    assert result["review_recovery_reasons"] == {"non_review": 1}

    # Even a chain registered some other way never launches on it.
    driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256=_tro._SEALED_CANDIDATE_SHA256,
        now=_tro.NOW,
    )
    for _ in range(6):
        driver.drain(max_actions=12, now=_tro.NOW)
    assert manager.launches == []
    assert manager.accepts == []


def test_automatic_launch_is_refused_once_the_target_stops_matching(
    monkeypatch, tmp_path: Path,
) -> None:
    card = _reviewable_card()
    manager, driver, _db = _driver_env(monkeypatch, tmp_path, card)
    identity = review_orchestrator.resolve_target_identity(manager.target_status)["identity"]
    assert driver._target_not_review_ready(identity) == ""

    _evidence(card)["quality_gate"]["passed"] = False
    manager.target_status = _status(card)
    assert driver._target_not_review_ready(identity).startswith("target_not_review_ready:")


# --- finalize registration is the shared seed step -------------------------


def test_seed_review_automation_seeds_or_stays_pending_with_the_preimage(
    monkeypatch, tmp_path: Path,
) -> None:
    card = _reviewable_card()
    metadata = {"task_id": "TARGET", "request_id": "target-request", "claim_epoch": 1}
    kwargs = dict(
        metadata=metadata,
        artifact_receipt={"manifest_sha256": "a" * 64},
        changed_path_hashes=_evidence(card)["changed_path_hashes"],
        quality_gate=_evidence(card)["quality_gate"],
    )
    manager = _tro._Manager(tmp_path)

    monkeypatch.setattr(review_orchestrator, "canonical_review_db", lambda _m: None)
    pending = review_orchestrator.seed_review_automation(manager, **kwargs)
    assert pending["state"] == "pending"
    assert pending["error"].startswith("RuntimeError:review_lifecycle_store_not_ready")
    assert pending["registration"] == _registration(card)
    assert pending["registration"]["required_reviewer_lenses"] == HIGH_TIER_LENSES

    db = tmp_path / "seed.sqlite"
    monkeypatch.setattr(review_orchestrator, "canonical_review_db", lambda _m: db)
    calls: list[str] = []

    def _call(phase, fn, *args, **kw):
        calls.append(phase)
        return fn(*args, **kw)

    seeded = review_orchestrator.seed_review_automation(manager, call=_call, **kwargs)
    assert seeded["state"] == "seeded"
    assert seeded["registration"] == pending["registration"]
    assert seeded["chain_identity_sha256"]
    assert calls == ["review_registration"]

    # The pending preimage is exactly what the reconcile retry replays.
    replay = review_orchestrator.retry_pending_registrations(
        manager, db_path=db,
        events={"target-request": {"request_id": "target-request",
                                   "review_automation": pending}},
    )
    assert replay["automation_seeded"] == 1
    assert manager.events[-1]["review_automation"]["state"] == "seeded"


# --- the NF-2026-01845 reviewer-launch gate -------------------------------


_SENTINEL = {"ok": False, "error": "past_the_target_gate"}


def _launch(card: dict, *, explicit: bool, live: dict | None = None) -> dict:
    stub = SimpleNamespace(
        _show_task=lambda task_id: {"returncode": 0, "stdout": json.dumps(card)},
        _live_reviewer_receipt=lambda *a, **k: (dict(live) if live else None),
        _ensure_quality_reviewer_card_bound=lambda **k: {"ok": True},
        _exact_quality_review_target_refusal=lambda *a, **k: dict(_SENTINEL),
    )
    return process_launcher.ProcessManager.launch_quality_reviewer(
        stub,
        target_request_id="target-request",
        target_task_id="TARGET",
        reviewer_task_id="QR_NF02539",
        runner="claude_opus-5",
        adapter_id="claude_cli",
        lens=quality_evidence.LENS_CORRECTNESS,
        refuse_live_lens=explicit,
    )


def test_automatic_reviewer_launch_passes_the_gate_only_for_the_predicate() -> None:
    past_gate = {**_SENTINEL, "request_created": False}
    assert _launch(_reviewable_card(), explicit=False) == past_gate

    refused_card = _reviewable_card()
    _evidence(refused_card)["validation_auto_rework"] = {
        "decision": validation_auto_rework.DECISION_AUTO_RETURN,
    }
    refused = _launch(refused_card, explicit=False)
    assert refused["ok"] is False
    assert refused["error"] == "quality_review_target_not_review_ready"
    assert refused["fails_at_launch"] is True
    # The explicit manager launch is unchanged for that same target.
    assert _launch(refused_card, explicit=True) == past_gate


def test_manual_launch_for_the_same_lens_reuses_the_live_reviewer() -> None:
    live = {"ok": True, "request_id": "review-request-correctness",
            "task_id": "QR_NF02539", "state": "running"}
    assert _launch(_reviewable_card(), explicit=True, live=live) == live
    assert _launch(_reviewable_card(), explicit=False, live=live) == live


# --- never auto-accepted; the correction needs no manual reviewer ----------


def _matching_accept_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    manager = _nf01845._validation_failed_env(tmp_path, monkeypatch)
    card = manager.cards[_nf01845.TASK_ID]
    card["status"] = "review"
    card["worker_status"] = "review"
    card["terminal_substatus"] = "validation_failed"
    card.pop("required_outputs", None)
    evidence = card["terminal_review"]["evidence"]
    evidence["quality_gate"] = {**(evidence.get("quality_gate") or {}), "passed": True}
    evidence["worker_mcp_gate"] = {"gated": True, "satisfied": True}
    evidence.setdefault("required_outputs", [])
    evidence["rework_delta"] = {"sealed": True, "artifact_sha256": "d" * 64}
    evidence["validation_auto_rework"] = {"decision": "manager"}
    _nf01845._persist_target_card(manager)
    assert review_orchestrator.reviewable_validation_failed(card), (
        review_orchestrator.validation_failed_review_refusal(card)
    )
    return manager


def test_matching_candidate_is_still_refused_without_a_correction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _matching_accept_env(tmp_path, monkeypatch)

    result = process_launcher_accept_review.accept_review(
        manager, _nf01845.REQUEST_ID, _nf01845.TASK_ID,
    )

    assert result["ok"] is False
    assert result["error"].startswith("terminal_substatus_not_review_ready")
    assert manager.promoted == []
    assert task_store.get_task(manager.repo, _nf01845.TASK_ID)["status"] == "review"


def test_correction_lands_once_the_required_lens_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The NF-2026-01436 harness keeps the lens census real: the correctness
    lens is required and its reviewer report is the one bound to this
    candidate, as an automatic chain files it. With that report present the
    manager_correction lands; the bar itself is untouched."""
    manager = _matching_accept_env(tmp_path, monkeypatch)

    result = process_launcher_accept_review.accept_review(
        manager, _nf01845.REQUEST_ID, _nf01845.TASK_ID,
        manager_correction=_nf01845._correction(),
    )

    assert result["ok"] is True, result.get("error")
    assert result["accepted_outcome_receipt"]["manager_correction"]["finding_ids"] == [
        _nf01845.FAILED_ROW
    ]


# --- finalize: the validation_failed branch gates, then seeds the chain -----


_FINAL_OUTPUT = "changed.py"
_FINAL_COMMAND = "python -m pytest -q tests/test_x.py"


def _finalize_validation_failed(monkeypatch, tmp_path: Path, *, gate):
    """Drive ``_finalize_isolated_request`` down the ValidationRunError branch.

    Reuses ``test_process_launcher._finalize_retry_manager`` and stubs only
    module seams; every gate other than validation is green, so the new hunks
    (the quality gate on that branch and the review_automation seed read from
    the persisted card) are what decide the outcome.
    """
    import test_process_launcher as _tpl
    from aiworkhub import worker_workspace

    _tpl._open_gates(monkeypatch)

    manager, request_id, metadata_path, status_path = _tpl._finalize_retry_manager(
        tmp_path, retained_delta=True
    )
    worker_workspace.write_json_0600(status_path, {"state": "exited", "exit_code": 0})
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["required_outputs"] = [_FINAL_OUTPUT]
    metadata["validation"] = [_FINAL_COMMAND]
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    manager._append_event({
        "request_id": request_id, "task_id": "TASK_B1", "runner": "claude_worker_b1",
        "topic": "task_mcp", "adapter_id": "claude_cli", "state": "finalizing",
        "metadata_path": str(metadata_path), "supervisor_status_path": str(status_path),
        "pid": 999_999_999, "pid_start_ticks": 1,
    })

    sealed_hashes = _tro._sealed_changed_path_hashes()
    receipt = {"manifest_sha256": "a" * 64}
    persisted: dict = {}
    gate_calls: list[dict] = []
    review_calls: list[tuple[str, dict]] = []

    def show_task(task_id: str) -> dict:
        assert task_id == "TASK_B1"
        card = persisted.get("card") or {
            **_tpl._card(state="processing"), "worker_status": "claimed",
            "claimed_by": "claude_worker_b1", "required_outputs": [_FINAL_OUTPUT],
        }
        return {"returncode": 0, "stdout": json.dumps(card, default=str), "stderr": ""}

    def review_terminal_exact(_metadata, substatus, *, request_id, evidence=None, **_kw):
        review_calls.append((substatus, dict(evidence or {})))
        persisted["card"] = {
            **_tpl._card(state="review"),
            "terminal_substatus": substatus,
            "claim_epoch": "2",
            "required_outputs": [_FINAL_OUTPUT],
            "terminal_review": {"substatus": substatus, "evidence": dict(evidence or {})},
        }
        return {"ok": True, "returncode": 0, "stdout": "{}", "stderr": ""}

    def run_gate(*_a, **kwargs):
        gate_calls.append(dict(kwargs))
        return gate()

    def failing_validation(*_a, **_k):
        raise worker_workspace.ValidationRunError(
            "validation_failed:" + _FINAL_COMMAND,
            [{"command": _FINAL_COMMAND, "returncode": 1}],
        )

    monkeypatch.setattr(manager, "_show_task", show_task)
    monkeypatch.setattr(process_launcher, "enforce_scope", lambda *_a, **_k: [_FINAL_OUTPUT])
    monkeypatch.setattr(manager, "_exact_claim_state", lambda _metadata: "processing")
    monkeypatch.setattr(
        process_launcher, "validate_required_outputs",
        lambda *_a, **_k: [_present_record(_FINAL_OUTPUT)],
    )
    monkeypatch.setattr(
        process_launcher, "_worker_mcp_live_call_gate",
        lambda *_a, **_k: {"gated": True, "satisfied": True},
    )
    monkeypatch.setattr(process_launcher, "_run_full_snapshot_validations", failing_validation)
    monkeypatch.setattr(process_launcher, "_run_declared_validations", failing_validation)
    monkeypatch.setattr(
        process_launcher, "_retained_candidate_seal_evidence",
        lambda *_a, **_k: {
            "changed_path_hashes": dict(sealed_hashes),
            "rework_delta": {
                "schema_id": "aiworkhub.rework_delta_descriptor.v1",
                "sealed": True, "artifact_sha256": "d" * 64,
            },
        },
    )
    monkeypatch.setattr(manager, "_candidate_reachability_inputs", lambda *_a, **_k: {})
    monkeypatch.setattr(quality_evidence, "run_review_ready_quality_gate", run_gate)
    monkeypatch.setattr(
        validation_auto_rework, "plan",
        lambda *_a, **_k: {"validation_auto_rework": {
            "decision": validation_auto_rework.DECISION_MANAGER,
        }},
    )
    monkeypatch.setattr(manager, "_review_terminal_exact", review_terminal_exact)
    monkeypatch.setattr(
        manager, "_terminal_failure_exact",
        lambda *_a, **_k: pytest.fail("a validation_failed candidate goes to review"),
    )
    monkeypatch.setattr(manager, "_persist_attempt_artifacts", lambda *_a, **_k: dict(receipt))
    monkeypatch.setattr(manager, "_canonical_outcome_evidence", lambda *_a, **_k: {})
    # No lifecycle store: the seed stays ``pending`` with its full preimage.
    monkeypatch.setattr(review_orchestrator, "canonical_review_db", lambda _m: None)

    event = manager._finalize_isolated_request(request_id, 0)
    return SimpleNamespace(
        event=event, request_id=request_id, gate_calls=gate_calls,
        review_calls=review_calls, card=persisted.get("card"),
        sealed_hashes=sealed_hashes, receipt=receipt,
    )


def test_finalize_validation_failed_runs_the_gate_and_seeds_review_automation(
    monkeypatch, tmp_path: Path,
) -> None:
    """Finding 5: the quality gate runs on the validation_failed branch, and the
    terminal event carries review_automation registered for this candidate."""
    run = _finalize_validation_failed(monkeypatch, tmp_path, gate=_high_tier_gate)

    assert run.event["state"] == "validation_failed", (
        run.event.get("error"), run.review_calls and run.review_calls[-1][0],
    )
    # The gate ran exactly once, on this candidate's changed paths.
    assert len(run.gate_calls) == 1
    assert run.gate_calls[0]["changed_paths"] == [_FINAL_OUTPUT]
    substatus, evidence = run.review_calls[-1]
    assert substatus == "validation_failed"
    assert evidence["quality_gate"]["passed"] is True
    assert evidence["rework_delta"]["sealed"] is True
    assert review_orchestrator.validation_failed_review_refusal(run.card) == ""

    automation = run.event["review_automation"]
    assert automation["state"] == "pending"
    assert automation["registration"] == review_orchestrator.candidate_registration(
        metadata={"task_id": "TASK_B1", "request_id": run.request_id, "claim_epoch": 2},
        artifact_receipt=run.receipt,
        changed_path_hashes=run.sealed_hashes,
        quality_gate=_high_tier_gate(),
    )
    assert automation["registration"]["required_reviewer_lenses"] == HIGH_TIER_LENSES


def test_finalize_validation_failed_with_a_failed_gate_seeds_nothing(
    monkeypatch, tmp_path: Path,
) -> None:
    """Fail closed: a gate that raises is recorded as failed and no chain is seeded."""

    def broken_gate() -> dict:
        raise RuntimeError("gate unavailable")

    run = _finalize_validation_failed(monkeypatch, tmp_path, gate=broken_gate)

    assert run.event["state"] == "validation_failed"
    assert len(run.gate_calls) == 1
    _substatus, evidence = run.review_calls[-1]
    assert evidence["quality_gate"]["passed"] is False
    assert evidence["quality_gate"]["reason"] == "quality_gate_unavailable:RuntimeError"
    assert review_orchestrator.validation_failed_review_refusal(run.card) == (
        "quality_gate_not_passed"
    )
    assert not run.event.get("review_automation")
