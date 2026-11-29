"""NF-2026-01039: an empty-findings report with no inspection evidence is blind.

Measured in a hosted project: a quality reviewer's report held only
``findings: []``, byte-identical across two different cards, yet both lenses
counted as verified.  The receipt binds the report to its target, but nothing
proved the reviewer read the candidate.  The hub measurement every caller
shares (``reviewer_hub_inspection.overlay_unreachable``) now classes such a
reviewer blind unless the reviewer's own authenticated audit ledger measured a
successful candidate-overlay read of one of the sealed CHANGED paths.  The
report's ``inspected_files`` may only corroborate that read (the packet hands
the reviewer those exact hashes).  The changed paths come from the packet only
when its digest, recomputed from the bytes read, equals the receipt's.
Reports with findings are unchanged.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_review
from aiworkhub import review_orchestrator
from aiworkhub import reviewer_hub_inspection as rhi
from aiworkhub import worker_ai_tools_mcp as mcp

TASK_ID = "REVIEWER_TASK"
RUNNER = "reviewer-runner"
TOPIC = "quality_review"
REQUEST_ID = "rq-empty"
UNAVAILABLE = "quality_review_candidate_source_graph_unavailable"
KEY = b"k" * 32
HASH_A = "a" * 64
HASH_B = "b" * 64
CHANGED = {"src/mod.py": HASH_A, "tests/test_mod.py": HASH_B}
PACKET_BODY: dict[str, Any] = {
    "candidate": {
        "changed_paths": [
            {"path": path, "sha256": digest} for path, digest in sorted(CHANGED.items())
        ]
    }
}
PACKET_SHA = hashlib.sha256(quality_review._canonical_bytes(PACKET_BODY)).hexdigest()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Fixtures: a real authenticated ledger, a sealed packet and a sealed receipt.
# ---------------------------------------------------------------------------
def _entry(
    *,
    ok: bool,
    violation: str = "",
    authority_source: str = "candidate_overlay",
    mode: str = "file",
    target: str | None = "src/mod.py",
    query: str = "1-40",
    with_target_sha: bool = True,
) -> dict[str, Any]:
    state = (
        "quality_review_readonly"
        if authority_source == "candidate_overlay"
        else "canonical_active"
    )
    entry: dict[str, Any] = {
        "schema_id": mcp.AUDIT_ENTRY_SCHEMA_ID,
        "timestamp": "2026-11-29T00:00:00+00:00",
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "request_id": REQUEST_ID,
        "tool": "source_graph",
        "ok": ok,
        "cache_hit": False,
        "hit_count": 1 if ok else 0,
        "bytes_returned": 10,
        "violation": violation,
        "authority_source": authority_source if ok else "",
        "authority_state": state if ok else "",
        "authority_repo": "/repo",
    }
    if ok:
        payload: dict[str, Any] = {"mode": mode, "query_sha256": _sha(query)}
        if with_target_sha:
            payload["target_sha256"] = mcp.audit_target_sha256(target)
        entry["payload"] = payload
    return entry


def _candidate_read(path: str = "src/mod.py") -> dict[str, Any]:
    # The documented honest read: mode="file", target=<path>, query=<line range>.
    return _entry(ok=True, target=path)


def _canonical_read() -> dict[str, Any]:
    return _entry(ok=True, authority_source="canonical")


def _failed() -> dict[str, Any]:
    return _entry(ok=False, violation=UNAVAILABLE)


def _metadata(
    tmp_path: Path,
    rows: list[dict[str, Any]] | None,
    *,
    packet_sha: str | None = PACKET_SHA,
    extra_ledger_text: str = "",
) -> Path:
    """Write the reviewer request metadata (ledger + packet) and return its path."""
    metadata: dict[str, Any] = {
        "task_id": TASK_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "request_id": REQUEST_ID,
    }
    if rows is not None:
        key_path = tmp_path / "audit_hmac.key"
        ledger_path = tmp_path / "audit_ledger.jsonl"
        key_path.write_bytes(KEY)
        lines = [
            json.dumps({**row, "hmac_sha256": mcp._hmac_entry(row, KEY)}, sort_keys=True)
            for row in rows
        ]
        ledger_path.write_text(
            "".join(f"{line}\n" for line in lines) + extra_ledger_text, encoding="utf-8"
        )
        metadata["worker_mcp"] = {
            "audit_ledger_path": str(ledger_path),
            "audit_hmac_key_path": str(key_path),
        }
    packet: dict[str, Any] = dict(PACKET_BODY)
    if packet_sha is not None:
        packet["packet_sha256"] = packet_sha
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    metadata["quality_review"] = {"packet_path": str(packet_path), "lens": "correctness"}
    path = tmp_path / f"{REQUEST_ID}.json"
    path.write_text(json.dumps(metadata), encoding="utf-8")
    return path


def _finding() -> dict[str, str]:
    return {
        "id": "f-1",
        "severity": qe.SEVERITY_LOW,
        "disposition": "observation",
        "summary": "an ordinary observation",
        "evidence": "src/mod.py",
    }


def _report(*, findings: list[Any] | None = None, **extra: object) -> dict[str, Any]:
    return {
        "lens": qe.LENS_CORRECTNESS,
        "provider": "reviewer-b",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [] if findings is None else findings,
        **extra,
    }


def _events(
    metadata_path: Path | None,
    report: dict[str, Any],
    *,
    receipt_sha: str | None = PACKET_SHA,
) -> list[dict[str, Any]]:
    receipt: dict[str, Any] = {"report": report}
    if receipt_sha is not None:
        receipt["packet_sha256"] = receipt_sha
    ready: dict[str, Any] = {
        "request_id": REQUEST_ID,
        "state": "review_ready",
        "quality_review_receipt": receipt,
    }
    if metadata_path is not None:
        ready["metadata_path"] = str(metadata_path)
    return [{"request_id": REQUEST_ID, "state": "running"}, ready]


def _measure(
    metadata_path: Path | None,
    report: dict[str, Any],
    *,
    receipt_sha: str | None = PACKET_SHA,
) -> bool:
    return rhi.overlay_unreachable(
        _events(metadata_path, report, receipt_sha=receipt_sha), REQUEST_ID
    )


def _inspected(changed: dict[str, str]) -> list[dict[str, str]]:
    return [{"path": path, "sha256": digest} for path, digest in changed.items()]


# ---------------------------------------------------------------------------
# The required matrix.
# ---------------------------------------------------------------------------
def test_empty_findings_no_ledger_reads_no_hashes_is_blind(tmp_path: Path) -> None:
    assert _measure(_metadata(tmp_path, []), _report()) is True
    # Reading only canonical docs is not reading the candidate.
    assert _measure(_metadata(tmp_path, [_canonical_read()]), _report()) is True


def test_empty_findings_with_no_ledger_at_all_is_blind(tmp_path: Path) -> None:
    # Absent evidence is not a pass: no ledger, or no metadata at all.
    assert _measure(_metadata(tmp_path, None), _report()) is True
    assert _measure(None, _report()) is True


@pytest.mark.parametrize("path", sorted(CHANGED))
def test_empty_findings_with_a_changed_path_read_is_sighted(
    tmp_path: Path, path: str
) -> None:
    assert _measure(_metadata(tmp_path, [_candidate_read(path)]), _report()) is False


def test_an_overlay_read_of_an_unchanged_file_stays_blind(tmp_path: Path) -> None:
    rows = [_candidate_read("src/unchanged.py"), _canonical_read()]
    assert _measure(_metadata(tmp_path, rows), _report()) is True


def test_a_file_mode_line_range_read_of_a_changed_target_counts(tmp_path: Path) -> None:
    row = _entry(ok=True, mode="file", target="src/mod.py", query="10-80")
    assert _measure(_metadata(tmp_path, [row]), _report()) is False
    # The target is normalized like the audit payload: backslashes, whitespace.
    row = _entry(ok=True, mode="file", target=" src\\mod.py ", query="1-5")
    assert _measure(_metadata(tmp_path, [row]), _report()) is False


@pytest.mark.parametrize("target", ["src/unchanged.py", "", None])
def test_a_query_spelling_a_changed_path_without_that_target_does_not_count(
    tmp_path: Path, target: str | None
) -> None:
    rows = [
        _entry(ok=True, mode="body", target=target, query="src/mod.py"),
        _entry(ok=True, mode="file", target=target, query="tests/test_mod.py"),
    ]
    assert _measure(_metadata(tmp_path, rows), _report()) is True


def test_a_row_without_target_sha256_counts_nothing(tmp_path: Path) -> None:
    # Old ledgers carry only query_sha256: fail closed.
    row = _entry(ok=True, target="src/mod.py", query="src/mod.py", with_target_sha=False)
    assert _measure(_metadata(tmp_path, [row]), _report()) is True


def test_audit_target_sha256_is_the_single_normalization() -> None:
    assert mcp.audit_target_sha256(None) == ""
    assert mcp.audit_target_sha256("  ") == ""
    assert mcp.audit_target_sha256("src\\mod.py ") == _sha("src/mod.py")
    assert rhi._path_sha256("src/mod.py") == mcp.audit_target_sha256("src/mod.py")


def test_matching_inspected_hashes_corroborate_a_changed_path_read(
    tmp_path: Path,
) -> None:
    report = _report(inspected_files=_inspected(CHANGED))
    assert _measure(_metadata(tmp_path, [_candidate_read()]), report) is False


def test_inspected_hashes_copied_from_the_packet_without_a_read_stay_blind(
    tmp_path: Path,
) -> None:
    report = _report(inspected_files=_inspected(CHANGED))
    assert _measure(_metadata(tmp_path, []), report) is True
    assert _measure(_metadata(tmp_path, None), report) is True
    report = _report(inspected_files=_inspected({"src/mod.py": HASH_A}))
    rows = [_candidate_read("src/unchanged.py")]
    assert _measure(_metadata(tmp_path, rows), report) is True


@pytest.mark.parametrize(
    "inspected",
    [
        {"src/mod.py": HASH_B},  # wrong hash
        {"src/other.py": HASH_A},  # not a changed path
        {"src/mod.py": HASH_A, "tests/test_mod.py": HASH_A},  # one mismatch
    ],
)
def test_empty_findings_with_mismatching_hashes_is_blind(
    tmp_path: Path, inspected: dict[str, str]
) -> None:
    report = _report(inspected_files=_inspected(inspected))
    assert _measure(_metadata(tmp_path, []), report) is True
    # A contradicting list is blind even next to a changed-path read.
    assert _measure(_metadata(tmp_path, [_candidate_read()]), report) is True


@pytest.mark.parametrize(
    "bad",
    [[], "src/mod.py", [{"path": "src/mod.py"}], [7], {"src/mod.py": HASH_A}],
)
def test_malformed_inspected_files_are_no_evidence(tmp_path: Path, bad: Any) -> None:
    assert _measure(_metadata(tmp_path, []), _report(inspected_files=bad)) is True
    assert (
        _measure(_metadata(tmp_path, [_candidate_read()]), _report(inspected_files=bad))
        is True
    )


# ---------------------------------------------------------------------------
# Packet-to-receipt binding fails closed (no binding -> no changed paths).
# ---------------------------------------------------------------------------
def test_a_packet_whose_declared_hash_differs_from_the_receipt_is_no_evidence(
    tmp_path: Path,
) -> None:
    path = _metadata(tmp_path, [_candidate_read()], packet_sha="d" * 64)
    assert _measure(path, _report()) is True


def test_a_missing_receipt_hash_is_no_evidence(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read()])
    assert _measure(path, _report(), receipt_sha=None) is True
    assert _measure(path, _report(), receipt_sha="") is True


def test_a_missing_packet_file_hash_is_no_evidence(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read()], packet_sha=None)
    assert _measure(path, _report()) is True


def test_a_tampered_packet_byte_is_no_evidence(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read()])
    packet_path = tmp_path / "packet.json"
    raw = packet_path.read_bytes()
    assert HASH_A.encode() in raw
    packet_path.write_bytes(raw.replace(HASH_A.encode(), ("e" * 64).encode(), 1))
    # The stored packet_sha256 still equals the receipt's, but the digest is
    # recomputed from the bytes read, never taken from the file.
    assert _measure(path, _report()) is True


def test_the_untampered_binding_is_what_makes_the_read_count(tmp_path: Path) -> None:
    assert _measure(_metadata(tmp_path, [_candidate_read()]), _report()) is False


# ---------------------------------------------------------------------------
# Ledger verification is an allowlist.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "verification",
    [
        {
            "ok": False,
            "reason": "some_unknown_failure",
            "candidate_overlay_read_successes": 3,
        },
        {
            "ok": False,
            "reason": "audit_ledger_malformed_lines:1",
            "candidate_overlay_read_successes": 3,
        },
        {"ok": "true", "candidate_overlay_read_successes": 3},
        {"ok": True, "candidate_overlay_read_successes": 0},
        {"ok": True, "candidate_overlay_read_successes": "many"},
        None,
    ],
)
def test_only_an_ok_verification_contributes_reads(
    tmp_path: Path, verification: Any
) -> None:
    metadata = json.loads(
        _metadata(tmp_path, [_candidate_read()]).read_text(encoding="utf-8")
    )
    assert (
        rhi._changed_path_reads_measured(metadata, REQUEST_ID, verification, CHANGED)
        is False
    )
    ok = {"ok": True, "candidate_overlay_read_successes": 1}
    assert rhi._changed_path_reads_measured(metadata, REQUEST_ID, ok, CHANGED) is True


def test_a_malformed_ledger_line_voids_the_read(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read()], extra_ledger_text="not json\n")
    assert _measure(path, _report()) is True


def test_a_forged_ledger_row_is_not_a_read(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read("src/unchanged.py")])
    ledger_path = tmp_path / "audit_ledger.jsonl"
    forged = {**_candidate_read(), "hmac_sha256": "0" * 64}
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged, sort_keys=True) + "\n")
    assert _measure(path, _report()) is True


# ---------------------------------------------------------------------------
# Any iterable of events is accepted.
# ---------------------------------------------------------------------------
def test_metadata_path_and_measurement_accept_any_iterable(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [_candidate_read()])
    events = _events(path, _report())
    assert rhi._metadata_path(iter(events)) == str(path)
    assert rhi._metadata_path(events[-1]) == str(path)
    assert rhi.overlay_unreachable(iter(events), REQUEST_ID) is False
    assert rhi.overlay_unreachable((event for event in events), REQUEST_ID) is False
    blind = _events(_metadata(tmp_path, []), _report())
    assert rhi.overlay_unreachable(iter(blind), REQUEST_ID) is True


# ---------------------------------------------------------------------------
# Unchanged rules.
# ---------------------------------------------------------------------------
def test_non_empty_findings_keep_the_unchanged_rule(tmp_path: Path) -> None:
    report = _report(findings=[_finding()])
    # No reads, no hashes: sighted exactly as before.
    assert _measure(_metadata(tmp_path, []), report) is False
    assert _measure(None, report) is False
    # Measured unreachable overlay: blind exactly as before (NF-2026-02308).
    assert _measure(_metadata(tmp_path, [_failed()]), report) is True


def test_events_without_a_receipt_keep_the_unchanged_rule(tmp_path: Path) -> None:
    path = _metadata(tmp_path, [])
    assert rhi.overlay_unreachable([{"metadata_path": str(path)}], REQUEST_ID) is False
    assert rhi.overlay_unreachable([], REQUEST_ID) is False


def test_a_raising_events_lookup_is_still_unknown() -> None:
    def boom() -> list[dict[str, Any]]:
        raise RuntimeError("lookup failed")

    assert rhi.overlay_unreachable(boom, REQUEST_ID) is False


# ---------------------------------------------------------------------------
# The I/O-free predicate in quality_evidence.
# ---------------------------------------------------------------------------
def test_predicate_matrix() -> None:
    unbound = qe.empty_findings_report_unbound
    assert unbound(_report()) is True
    assert unbound(_report(), candidate_reads_measured=True) is False
    # inspected_files alone never bind, even when they match.
    assert (
        unbound(_report(inspected_files=_inspected(CHANGED)), changed_path_hashes=CHANGED)
        is True
    )
    # ...they corroborate a measured read when they match,
    assert (
        unbound(
            _report(inspected_files=_inspected(CHANGED)),
            candidate_reads_measured=True,
            changed_path_hashes=CHANGED,
        )
        is False
    )
    # ...and contradict it when they do not.
    assert (
        unbound(
            _report(inspected_files=_inspected({"src/mod.py": HASH_B})),
            candidate_reads_measured=True,
            changed_path_hashes=CHANGED,
        )
        is True
    )
    # A truthy non-bool is not a measurement.
    assert unbound(_report(), candidate_reads_measured=1) is True  # type: ignore[arg-type]
    # Reports with findings, or with no findings list, are not judged here.
    assert unbound(_report(findings=[_finding()])) is False
    assert unbound({"lens": qe.LENS_CORRECTNESS}) is False


# ---------------------------------------------------------------------------
# accept, accept_preview and reuse agree, through the functions they call.
# ---------------------------------------------------------------------------
def _verdict(reports: list[dict[str, Any]], **kwargs: object) -> dict[str, Any]:
    return qe.fold_quality_verdict(
        [],
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        reviewer_reports=reports,
        combined_tree_checks=[
            qe.EvidenceCheck(
                check_id="union-tests", kind="test", status=qe.STATUS_PASSED, summary=""
            )
        ],
        **kwargs,
    )


def _row(unreachable: bool, report: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {
        "task_id": f"T-{REQUEST_ID}",
        "lens": qe.LENS_CORRECTNESS,
        "packet_sha256": PACKET_SHA,
        "terminal_substatus": "review_ready",
        "receipt": {"report": report},
        "request_id": REQUEST_ID,
        "state": "review_ready",
        "usable": True,
        "attempt_count": 1,
        "running": False,
        "running_request_id": "",
        "state_unknown": False,
        "state_unknown_cause": "",
    }
    if unreachable:
        row["overlay_unreachable"] = True
    return row


@pytest.mark.parametrize("sighted", [False, True])
def test_accept_and_preview_agree(tmp_path: Path, sighted: bool) -> None:
    report = _report()
    rows = [_candidate_read()] if sighted else [_candidate_read("src/unchanged.py")]
    measured = _measure(_metadata(tmp_path, rows), report)
    assert measured is (not sighted)

    # accept: the stamped report plus the measured set reach the fold.
    stamped = rhi.stamp_report(report, REQUEST_ID, measured)
    fold = _verdict(
        [stamped],
        **(
            {"overlay_unreachable_reviewers": frozenset({REQUEST_ID})}
            if measured
            else {}
        ),
    )
    # accept_preview: the row carries the same measurement.
    preview = par._blind_reviewer_lenses([_row(measured, report)])

    blind = "reviewer_could_not_inspect:correctness" in fold["blocking_evidence"]
    assert blind is (not sighted)
    assert preview == (set() if sighted else {qe.LENS_CORRECTNESS})


_ATTEMPT = {
    "target_request_id": "target-req",
    "target_task_id": "TARGET_TASK",
    "lens": "correctness",
    "target_claim_epoch": "2",
}


def _sealed_card(task_id: str, report: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "terminal_review": {
            "evidence": {
                "quality_review": {
                    "lens": "correctness",
                    "packet_sha256": PACKET_SHA,
                    "target_request_id": "target-req",
                    "target_task_id": "TARGET_TASK",
                    "target_claim_epoch": "2",
                },
                "quality_review_receipt": {
                    "packet_sha256": PACKET_SHA,
                    "target": {
                        "request_id": "target-req",
                        "task_id": "TARGET_TASK",
                        "claim_epoch": "2",
                    },
                    "reviewer": {"request_id": REQUEST_ID, "task_id": task_id},
                    "report": report,
                    "authority": {
                        "process_identity_verified": True,
                        "audit_verified": True,
                        "terminal_state": "review_ready",
                    },
                    "submission_id": "d" * 64,
                    "physical_submission_count": 1,
                    "logical_submission_count": 1,
                },
            },
        },
    }


@pytest.mark.parametrize("sighted", [False, True])
def test_reuse_refuses_an_unbound_empty_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sighted: bool
) -> None:
    card = _sealed_card("QR_EMPTY", _report())
    monkeypatch.setattr(
        review_orchestrator.task_store, "get_task", lambda repo, task_id: card
    )
    metadata_path = _metadata(tmp_path, [_candidate_read()] if sighted else [])
    event: dict[str, Any] = {
        "topic": "quality_review",
        "task_id": "QR_EMPTY",
        "state": "review_ready",
        "runner": "r",
        "adapter_id": "a",
        "quality_review_attempt": dict(_ATTEMPT),
        "metadata_path": str(metadata_path),
        "quality_review_receipt": card["terminal_review"]["evidence"][
            "quality_review_receipt"
        ],
    }
    found = review_orchestrator.existing_lens_reviewer(
        tmp_path,
        target_task_id="TARGET_TASK",
        target_request_id="target-req",
        claim_epoch="2",
        lens="correctness",
        attempts=[(REQUEST_ID, event, False)],
    )
    if sighted:
        assert found is not None and found["state"] == "sealed"
    else:
        assert found is None
