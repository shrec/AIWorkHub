"""NF-2026-01140: fresh reviewers whose inspected hashes match are not blind.

Field report (needfix-NF-2026-01137-r1): reviewer requests 26c100dd and
7a176f87 carried inspected-file hashes equal to the candidate's, yet were
classed could_not_inspect by the overlay-unreachable stamp or by zero usage
telemetry. A report that proves it read the sealed bytes must clear the
zero-telemetry branch only. The overlay-unreachable stamp is the hub's own
audit-ledger measurement, and hashes copied from the review packet never clear
it. Missing, partial or mismatching hashes must keep every branch.
"""

from __future__ import annotations

from typing import Any

from aiworkhub import quality_evidence as qe

HASH_A = "a" * 64
HASH_B = "b" * 64
CANDIDATE = {"src/a.py": HASH_A, "src/b.py": HASH_B}
REQUEST_ID = "rq-nf01140"
UNREACHABLE = frozenset({REQUEST_ID})
ZERO_USAGE = {"usage_observed": False, "input_tokens": 0, "output_tokens": 0}


def _report(
    *,
    inspected: list[dict[str, str]] | None = None,
    stamped: bool = False,
    usage: dict[str, Any] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    report: dict[str, Any] = {"lens": qe.LENS_CORRECTNESS, "findings": findings or []}
    if inspected is not None:
        report[qe.REVIEWER_INSPECTED_FILES_KEY] = inspected
    if stamped:
        report["reviewer_request_id"] = REQUEST_ID
    if usage is not None:
        report["usage"] = usage
    return report


def _full(hashes: dict[str, str] | None = None) -> list[dict[str, str]]:
    source = CANDIDATE if hashes is None else hashes
    return [{"path": path, "sha256": digest} for path, digest in sorted(source.items())]


def _branch(report: dict[str, Any]) -> str | None:
    return qe.reviewer_report_blind_branch(
        report,
        overlay_unreachable_reviewers=UNREACHABLE,
        candidate_changed_path_hashes=CANDIDATE,
    )


def test_matching_hashes_do_not_clear_overlay_unreachable_stamp() -> None:
    report = _report(inspected=_full(), stamped=True)
    assert _branch(report) == qe.BLIND_BRANCH_OVERLAY_UNREACHABLE
    assert qe.reviewer_report_could_not_inspect(
        report,
        overlay_unreachable_reviewers=UNREACHABLE,
        candidate_changed_path_hashes=CANDIDATE,
    )


def test_matching_hashes_clear_zero_telemetry() -> None:
    report = _report(inspected=_full(), usage=dict(ZERO_USAGE))
    assert _branch(report) is None


def test_matching_hashes_make_lens_sighted_in_blind_lens_rule() -> None:
    report = _report(inspected=_full(), usage=dict(ZERO_USAGE))
    blind = qe.blind_reviewer_lenses(
        [report],
        overlay_unreachable_reviewers=UNREACHABLE,
        candidate_changed_path_hashes=CANDIDATE,
    )
    assert qe.LENS_CORRECTNESS not in blind


def test_stamped_without_hashes_stays_overlay_unreachable() -> None:
    report = _report(stamped=True)
    assert _branch(report) == qe.BLIND_BRANCH_OVERLAY_UNREACHABLE


def test_zero_telemetry_with_mismatching_hash_stays_blind() -> None:
    wrong = dict(CANDIDATE)
    wrong["src/a.py"] = "c" * 64
    report = _report(inspected=_full(wrong), usage=dict(ZERO_USAGE))
    assert _branch(report) == qe.BLIND_BRANCH_ZERO_TELEMETRY


def test_zero_telemetry_with_partial_list_stays_blind() -> None:
    partial = [{"path": "src/a.py", "sha256": HASH_A}]
    report = _report(inspected=partial, usage=dict(ZERO_USAGE))
    assert _branch(report) == qe.BLIND_BRANCH_ZERO_TELEMETRY


def test_stamped_with_absent_hash_fields_stays_overlay_unreachable() -> None:
    report = _report(
        inspected=[{"path": "src/a.py"}, {"path": "src/b.py"}], stamped=True
    )
    assert _branch(report) == qe.BLIND_BRANCH_OVERLAY_UNREACHABLE


def test_process_limit_still_blinds_with_matching_hashes() -> None:
    finding = {
        "id": "f1",
        "severity": "low",
        "disposition": qe.FINDING_DISPOSITION_PROCESS_LIMIT,
    }
    report = _report(inspected=_full(), findings=[finding], usage=dict(ZERO_USAGE))
    assert _branch(report) == qe.BLIND_BRANCH_PROCESS_LIMIT


def test_no_hashes_supplied_keeps_pre_override_behaviour() -> None:
    report = _report(inspected=_full(), stamped=True)
    assert (
        qe.reviewer_report_blind_branch(
            report, overlay_unreachable_reviewers=UNREACHABLE
        )
        == qe.BLIND_BRANCH_OVERLAY_UNREACHABLE
    )


def test_stamped_matching_hashes_zero_telemetry_stays_blind_lens() -> None:
    report = _report(inspected=_full(), stamped=True, usage=dict(ZERO_USAGE))
    blind = qe.blind_reviewer_lenses(
        [report],
        overlay_unreachable_reviewers=UNREACHABLE,
        candidate_changed_path_hashes=CANDIDATE,
    )
    assert qe.LENS_CORRECTNESS in blind


def test_zero_telemetry_blind_reason_names_its_branch() -> None:
    reasons = qe.reviewer_report_blind_reasons(_report(usage=dict(ZERO_USAGE)))
    assert "reviewer_could_not_inspect" in reasons
    assert "reviewer_could_not_inspect:zero_telemetry" in reasons
