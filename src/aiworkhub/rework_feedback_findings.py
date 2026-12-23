"""NF-2026-00338: a rework worker sees the reviewer findings that blocked its predecessor.

``reject_review --to pending`` used to hand the reworking worker only the
manager's reason, the changed paths and the residual identities.  The reviewer
findings that refused acceptance stayed in the reviewer receipts, so the worker
had to guess.  This module projects a bounded list of those findings for one
exact predecessor request, leaving out any finding a manager disposed as
``dismissed``.  It reads through the SAME readers the accept fold uses:
``bound_reviewer_rows`` for the verified receipts and
``review_finding_dispositions`` for the stored manager dispositions.  It never
parses a log.

The result is a patch merged into ``review_feedback``:

* ``{}`` when there is nothing to say, so the existing shape is byte-identical;
* ``findings``, plus ``findings_truncated`` (the dropped count) when capped; or
* ``findings_unavailable`` with a short reason when the read failed.

It never raises, so a findings read can never block a reject.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Mapping

MAX_FINDINGS = 16
MAX_SUMMARY_BYTES = 600
MAX_FILE_CHARS = 512
MAX_ID_CHARS = 256
#: Total JSON budget of the list: about a quarter of ``MAX_REWORK_TASK_CONTRACT_BYTES``
#: (48 KiB), beside the 8,000-byte instruction, so the findings stay a bounded share.
MAX_FINDINGS_TOTAL_BYTES = 12 * 1024
MAX_UNAVAILABLE_REASON_CHARS = 120
#: Every key this module may add to ``review_feedback``; a successor copies exactly these.
FINDINGS_FEEDBACK_KEYS = ("findings", "findings_truncated", "findings_unavailable")
_DISMISSED = "dismissed"


def _bounded_text(value: Any, limit_bytes: int) -> str:
    return str(value or "").strip().encode("utf-8")[:limit_bytes].decode("utf-8", errors="ignore")


def _location(finding: Mapping[str, Any]) -> tuple[str, int]:
    """The cited ``(file, line)``: the structured ``evidence_reference`` first, then flat keys."""
    reference = finding.get("evidence_reference")
    source: Mapping[str, Any] = reference if isinstance(reference, Mapping) else finding
    path = source.get("path") or finding.get("file") or finding.get("path") or ""
    line = source.get("line_start")
    if line is None:
        line = finding.get("line", finding.get("line_start"))
    if not isinstance(line, int) or isinstance(line, bool) or line < 0:
        line = 0
    return str(path)[:MAX_FILE_CHARS], line


def _dismissed_keys(repo: Any, task_id: str, request_id: str) -> set[tuple[str, str]]:
    """``(reviewer_request_id, finding_id)`` of every stored ``dismissed`` disposition."""
    from . import process_launcher_accept_review as accept_review

    rows = accept_review.review_finding_dispositions(
        SimpleNamespace(repo=repo), task_id, request_id
    )
    stored = rows if isinstance(rows, list) else []
    return {
        (str(row.get("reviewer_request_id") or ""), str(row.get("finding_id") or ""))
        for row in stored
        if isinstance(row, Mapping) and str(row.get("disposition") or "") == _DISMISSED
    }


def _collect(repo: Any, task_id: str, request_id: str) -> list[dict[str, Any]]:
    from . import process_launcher_accept_review as accept_review
    from . import quality_evidence

    severity_rank = {
        quality_evidence.SEVERITY_CRITICAL: 0,
        quality_evidence.SEVERITY_HIGH: 1,
        quality_evidence.SEVERITY_MEDIUM: 2,
        quality_evidence.SEVERITY_LOW: 3,
    }
    candidates: list[tuple[str, dict[str, Any]]] = []
    for row in accept_review.bound_reviewer_rows(repo, task_id, request_id):
        receipt = row.get("receipt")
        report = receipt.get("report") if isinstance(receipt, Mapping) else None
        if not isinstance(report, Mapping):
            continue
        reviewer = receipt.get("reviewer")
        reviewer_request_id = str(
            (reviewer.get("request_id") if isinstance(reviewer, Mapping) else "") or ""
        )
        # The fold's own lens and id rule (``_refinement_blockers``).
        lens = str(report.get("lens") or row.get("lens") or "")
        findings = report.get("findings")
        for finding in findings if isinstance(findings, list) else ():
            # Only a ``defect`` blocks acceptance; observations never reach the worker.
            if not isinstance(finding, Mapping) or (
                finding.get("disposition") != quality_evidence.FINDING_DISPOSITION_DEFECT
            ):
                continue
            finding_id = f"reviewer:{lens}:{str(finding.get('id') or '')}"
            path, line = _location(finding)
            candidates.append((reviewer_request_id, {
                "id": finding_id,
                "lens": lens[:64],
                "severity": str(finding.get("severity") or "")[:32],
                "file": path,
                "line": line,
                "summary": _bounded_text(finding.get("summary"), MAX_SUMMARY_BYTES),
            }))
    if not candidates:
        return []
    dismissed = _dismissed_keys(repo, task_id, request_id)
    # Full ids are compared against the stored ones; only the projection is cut.
    kept = [
        {**entry, "id": entry["id"][:MAX_ID_CHARS]}
        for reviewer_request_id, entry in candidates
        if (reviewer_request_id, entry["id"]) not in dismissed
    ]
    # Most severe first, so a critical finding always survives the cap.
    return sorted(
        kept,
        key=lambda entry: (
            severity_rank.get(entry["severity"], len(severity_rank)),
            entry["id"], entry["file"], entry["line"],
        ),
    )


def _capped(findings: list[dict[str, Any]]) -> dict[str, Any]:
    import json

    kept: list[dict[str, Any]] = []
    used = 2
    for entry in findings[:MAX_FINDINGS]:
        size = len(json.dumps(entry, ensure_ascii=False, sort_keys=True).encode("utf-8")) + 1
        if used + size > MAX_FINDINGS_TOTAL_BYTES:
            break
        kept.append(entry)
        used += size
    patch: dict[str, Any] = {"findings": kept}
    if len(kept) < len(findings):
        patch["findings_truncated"] = len(findings) - len(kept)
    return patch


def rework_findings_feedback(repo: Any, task_id: str, request_id: str) -> dict[str, Any]:
    """The ``review_feedback`` patch for one rejected predecessor request; never raises."""
    request_id = str(request_id or "").strip()
    if not request_id or not str(task_id or "").strip():
        return {}
    try:
        findings = _collect(repo, str(task_id), request_id)
    except Exception as exc:  # noqa: BLE001 -- a findings read never blocks a reject
        # The class name only: exception text can carry host paths.
        return {
            "findings_unavailable": (
                f"read_failed:{type(exc).__name__}"[:MAX_UNAVAILABLE_REASON_CHARS]
            )
        }
    return _capped(findings) if findings else {}


def carried_findings(feedback: Any, request_id: str) -> dict[str, Any] | None:
    """The findings keys of ``feedback`` when it is about ``request_id``, else ``None``.

    A capped-continuation successor inherits the exact findings its predecessor
    card was handed.  Feedback about another request is not about this one, so
    the caller reads the findings afresh instead.
    """
    if not isinstance(feedback, Mapping):
        return None
    if str(feedback.get("predecessor_request_id") or "").strip() != str(request_id or "").strip():
        return None
    return {key: feedback[key] for key in FINDINGS_FEEDBACK_KEYS if key in feedback}
