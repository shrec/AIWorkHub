"""NF-2026-01189: a manager correction clears ONLY the blind reason its own gate check caused.

A reviewer whose every finding is a ``process_limit`` one citing a gate check
(``builtin:syntax:<path>``) is blind because of that check. When a validated
correction repairs the path and the fold measures the check green, that reason
is dropped; every other blind reason, and every report the check does not
fully explain, keeps the lens blind (fail closed).
"""

from __future__ import annotations

from typing import Any

from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer

PATH = "src/a.py"
CHECK = f"builtin:syntax:{PATH}"
HASH = "a" * 64
HASHES = {PATH: HASH}
LENS = qe.LENS_CORRECTNESS
BLIND = f"reviewer_could_not_inspect:{LENS}"


def _finding(finding_id: str = "limit-1", *, check_id: str | None = CHECK) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "id": finding_id,
        "severity": "low",
        "disposition": qe.FINDING_DISPOSITION_PROCESS_LIMIT,
        "summary": "could not read the packet",
        "evidence": f"{check_id or 'nothing'} was red",
    }
    if check_id is not None:
        finding["evidence_reference"] = {"kind": "check", "check_id": check_id}
    return finding


def _report(findings: list[dict[str, Any]] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "lens": LENS,
        "provider": "provider-a",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [_finding()] if findings is None else findings,
        **extra,
    }


def _bound(report: dict[str, Any]) -> dict[str, Any]:
    return {**report, "inspected_files": [{"path": PATH, "sha256": HASH}]}


def _check(status: str, check_id: str = CHECK) -> qe.EvidenceCheck:
    return qe.EvidenceCheck(
        check_id=check_id,
        kind="static_analysis",
        status=status,
        affected_paths=(PATH,),
        summary="syntax",
        provenance="builtin:diff_scoped_syntax",
    )


def _profile() -> dict[str, Any]:
    return {
        **qe.resolve_risk_profile(),
        "required_reviewer_lenses": [LENS],
        "combined_tree_required": False,
        "cross_provider_required": False,
        "explicit_human_approval_required": False,
    }


def _fold(
    report: dict[str, Any],
    checks: list[qe.EvidenceCheck],
    corrected: frozenset[str] | None = frozenset({CHECK}),
    **extra: Any,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "risk_profile": _profile(),
        "reviewer_reports": [report],
        "candidate_changed_path_hashes": HASHES,
        **extra,
    }
    if corrected is not None:
        kwargs["corrected_gate_check_ids"] = corrected
    return qe.fold_quality_verdict(checks, **kwargs)


def _row(verdict: dict[str, Any]) -> dict[str, Any]:
    return next(row for row in verdict["lenses"] if row["lens"] == LENS)


def test_uncorrected_report_stays_blind_baseline() -> None:
    verdict = _fold(_bound(_report()), [_check(qe.STATUS_PASSED)], corrected=None)
    assert BLIND in verdict["blocking_evidence"]


def test_correction_clears_blind_reason_when_check_is_green_now() -> None:
    verdict = _fold(_bound(_report()), [_check(qe.STATUS_PASSED)])
    assert BLIND not in verdict["blocking_evidence"]
    assert _row(verdict)["correction_cleared_gate_checks"] == [CHECK]
    assert _row(verdict)["status"] != qe.STATUS_REVIEWER_COULD_NOT_INSPECT


def test_unbound_report_without_inspected_files_stays_blind() -> None:
    verdict = _fold(_report(), [_check(qe.STATUS_PASSED)])
    assert BLIND in verdict["blocking_evidence"]
    assert "correction_cleared_gate_checks" not in _row(verdict)


def test_check_still_failing_keeps_lens_blind_and_check_blocks() -> None:
    verdict = _fold(_bound(_report()), [_check(qe.STATUS_FAILED)])
    assert BLIND in verdict["blocking_evidence"]
    assert CHECK in verdict["blocking_evidence"]


def test_check_absent_from_this_run_is_not_green() -> None:
    verdict = _fold(_bound(_report()), [])
    assert BLIND in verdict["blocking_evidence"]


def test_a_finding_the_check_does_not_explain_keeps_lens_blind() -> None:
    mixed = _bound(_report([_finding("a"), _finding("b", check_id=None)]))
    assert BLIND in _fold(mixed, [_check(qe.STATUS_PASSED)])["blocking_evidence"]
    other = _bound(_report([_finding("a"), _finding("b", check_id="builtin:syntax:other.py")]))
    assert BLIND in _fold(other, [_check(qe.STATUS_PASSED)])["blocking_evidence"]


def test_a_non_process_limit_finding_is_never_cleared() -> None:
    defect = _finding()
    defect["disposition"] = qe.FINDING_DISPOSITION_DEFECT
    verdict = _fold(_bound(_report([defect])), [_check(qe.STATUS_PASSED)])
    assert BLIND not in verdict["blocking_evidence"] or defect["id"] in verdict["blocking_evidence"]
    assert "correction_cleared_gate_checks" not in _row(verdict)


def test_other_blind_reasons_stay() -> None:
    passed = [_check(qe.STATUS_PASSED)]
    # The hub measured this reviewer as never having read the candidate.
    unreachable = _bound(_report(reviewer_request_id="req-1"))
    verdict = _fold(unreachable, passed, overlay_unreachable_reviewers=frozenset({"req-1"}))
    assert BLIND in verdict["blocking_evidence"]
    # A contradicting inspected_files list is still unbound to the candidate.
    contradicting = {**_report(), "inspected_files": [{"path": PATH, "sha256": "b" * 64}]}
    assert BLIND in _fold(contradicting, passed)["blocking_evidence"]
    # Zero telemetry with nothing bound still blinds the report.
    silent = _report(usage={"usage_observed": False, "input_tokens": 0, "output_tokens": 0})
    assert BLIND in _fold(silent, passed)["blocking_evidence"]
    # Observations still need a candidate-bound inspected_files list.
    observed = _report(observations=["looked at it"])
    assert BLIND in _fold(observed, passed)["blocking_evidence"]


def test_empty_or_absent_set_changes_nothing() -> None:
    report = _bound(_report())
    checks = [_check(qe.STATUS_PASSED)]
    assert _fold(report, checks, corrected=None) == _fold(report, checks, corrected=frozenset())
    assert qe.blind_reviewer_lens_reasons([report], candidate_changed_path_hashes=HASHES) == (
        qe.blind_reviewer_lens_reasons(
            [report],
            candidate_changed_path_hashes=HASHES,
            corrected_gate_check_ids=frozenset(),
        )
    )


def test_classifier_clears_only_for_the_named_check() -> None:
    report = _bound(_report())
    blind = qe.blind_reviewer_lens_reasons([report], candidate_changed_path_hashes=HASHES)
    assert LENS in blind
    cleared = qe.blind_reviewer_lens_reasons(
        [report],
        candidate_changed_path_hashes=HASHES,
        corrected_gate_check_ids=frozenset({CHECK}),
    )
    assert LENS not in cleared
    wrong = qe.blind_reviewer_lens_reasons(
        [report],
        candidate_changed_path_hashes=HASHES,
        corrected_gate_check_ids=frozenset({"builtin:syntax:other.py"}),
    )
    assert wrong == blind


def test_correction_gate_check_ids_needs_a_sealed_failure_on_a_corrected_path() -> None:
    gate = {
        "checks": [
            {"check_id": CHECK, "status": qe.STATUS_FAILED},
            {"check_id": "builtin:syntax:untouched.py", "status": qe.STATUS_FAILED},
            {"check_id": "builtin:syntax:ok.py", "status": qe.STATUS_PASSED},
            {"check_id": "builtin:known_bug_patterns", "status": qe.STATUS_FAILED},
            "not-a-row",
        ]
    }
    paths = [PATH, "ok.py"]
    assert qe.correction_gate_check_ids(gate, paths) == frozenset({CHECK})
    assert qe.correction_gate_check_ids(gate, []) == frozenset()
    assert qe.correction_gate_check_ids(None, paths) == frozenset()
    assert qe.correction_gate_check_ids({"checks": "x"}, paths) == frozenset()


def test_neighbour_skip_is_never_certain_for_a_lens_the_correction_may_clear() -> None:
    bound = quality_reviewer.MAX_SUPPLEMENTAL_INSPECTION_ROUNDS
    reviewers = [{"lens": LENS} for _ in range(bound + 1)]
    blockers = [{"kind": "reviewer_could_not_inspect", "lens": LENS, "error": BLIND}]
    assert accept_review.certain_blind_refusal(blockers, reviewers) == BLIND
    assert (
        accept_review.certain_blind_refusal(
            blockers, reviewers, exempt_lenses=frozenset({LENS})
        )
        == ""
    )
    assert accept_review.correction_clearable_blind_lenses([], None, frozenset()) == frozenset()
