"""NF-2026-01065: a manager correction keeps the reviewer bound to the sealed candidate.

Measured 2026-11-30: a sighted security reviewer with one confirmed low finding
became ``reviewer_could_not_inspect`` after accept applied a manager_correction
naming that finding, and supplemental inspection reported
``packet_evidence_missing``. These pin:

* the reviewer binding is the SEALED pre-correction candidate, never the
  corrected bytes (``sealed_reviewer_binding_hashes``), and a correction on a
  confirmed finding never turns a sighted lens blind -- in the accept fold
  (the one ``accept_preview`` returns too) and in ``fold_quality_verdict``;
* a report that did NOT inspect the sealed candidate is still blind;
* an accepted reviewer's sealed packet is recovered, so the supplemental plan
  is not ``packet_evidence_missing`` while the packet exists;
* blindness decidable from sealed evidence is refused before the combined tree
  and neighbour tests, and the corrected bytes leave the accept tree before a
  supplemental round is launched against it.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiworkhub import process_launcher_accept_review as plar
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer

LENS = qe.LENS_SECURITY
SEALED = {"src/app.py": "a" * 64, "src/util.py": "b" * 64}
CORRECTED = {"src/app.py": "d" * 64}
FINDING = "f-low"
FINDING_ID = f"reviewer:{LENS}:{FINDING}"
REVIEWER_REQUEST = "req-sec"


def _finding() -> dict[str, str]:
    return {
        "id": FINDING,
        "severity": qe.SEVERITY_LOW,
        "disposition": qe.FINDING_DISPOSITION_DEFECT,
        "summary": "a missing bound check on the header length",
        "evidence": "src/app.py:12 reads past the declared length",
    }


def _report(inspected: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "lens": LENS,
        "provider": "claude_cli",
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [_finding()],
        qe.REVIEWER_INSPECTED_FILES_KEY: [
            {"path": path, "sha256": digest}
            for path, digest in (SEALED if inspected is None else inspected).items()
        ],
    }


def _row(report: dict[str, Any], request_id: str = REVIEWER_REQUEST) -> dict[str, Any]:
    return {
        "lens": LENS,
        "task_id": f"QUALITY_REVIEW_{request_id}",
        "request_id": request_id,
        "state": "review_ready",
        "usable": True,
        "running": False,
        "receipt": {"report": dict(report)},
    }


DISPOSITIONS = [
    {
        "reviewer_request_id": REVIEWER_REQUEST,
        "finding_id": FINDING_ID,
        "disposition": "confirmed",
        "receipt_sha256": "e" * 64,
    }
]
CORRECTION = {
    "finding_ids": [FINDING_ID],
    "paths": ["src/app.py"],
    "candidate_path_hashes": {"src/app.py": SEALED["src/app.py"]},
    "corrected_path_hashes": dict(CORRECTED),
}


def _accept_fold(
    tmp_path: Path,
    report: dict[str, Any],
    *,
    hashes: dict[str, str] | None,
    correction: dict[str, Any] | None,
) -> dict[str, Any]:
    return plar.accept_reviewer_verdict(
        SimpleNamespace(repo=tmp_path),
        task_id="TARGET",
        request_id="target-request",
        reviewers=[_row(report)],
        reviewer_request_ids=None,
        risk_profile={"required_reviewer_lenses": [LENS]},
        terminal_substatus="review_ready",
        candidate_changed_path_hashes=hashes,
        finding_dispositions=DISPOSITIONS,
        **({"manager_correction": correction} if correction is not None else {}),
    )


def _could_not_inspect(blockers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [b for b in blockers if b["kind"] == "reviewer_could_not_inspect"]


def _corrected_stored_hashes() -> dict[str, str]:
    """What ``accepted_path_hashes`` becomes once the correction is written."""
    return {**SEALED, **CORRECTED}


# --- 1. the binding is the sealed candidate ----------------------------------


def test_binding_hashes_are_the_sealed_candidate_never_the_correction() -> None:
    stored = dict(SEALED)

    binding = plar.sealed_reviewer_binding_hashes(stored)

    assert binding == SEALED
    # A copy taken before the correction: rewriting the accepted hashes later
    # cannot move the binding.
    stored.update(CORRECTED)
    assert binding == SEALED
    assert plar.sealed_reviewer_binding_hashes({}) is None
    assert plar.sealed_reviewer_binding_hashes(None) is None


def test_correction_on_a_confirmed_finding_keeps_the_accept_fold_sighted(
    tmp_path: Path,
) -> None:
    binding = plar.sealed_reviewer_binding_hashes(SEALED)

    corrected = _accept_fold(tmp_path, _report(), hashes=binding, correction=CORRECTION)

    assert _could_not_inspect(corrected["blockers"]) == []
    # The confirmed finding the correction repaired is lifted, nothing else.
    assert corrected["blockers"] == []
    rows = {row["request_id"]: row for row in corrected["per_lens"]}
    assert rows[REVIEWER_REQUEST]["usable"] is True
    assert rows[REVIEWER_REQUEST]["state"] != qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    # Why the binding must never follow the corrected bytes: bound to them the
    # same sighted report is blind on every path the correction touched.
    drifted = _accept_fold(
        tmp_path, _report(), hashes=_corrected_stored_hashes(), correction=CORRECTION
    )
    assert [b["lens"] for b in _could_not_inspect(drifted["blockers"])] == [LENS]


def test_correction_never_turns_a_sighted_lens_blind_in_the_gate() -> None:
    binding = plar.sealed_reviewer_binding_hashes(SEALED)
    common: dict[str, Any] = {
        "risk_profile": qe.resolve_risk_profile(qe.RISK_MEDIUM),
        "reviewer_reports": [_report()],
        "combined_tree_checks": [
            qe.EvidenceCheck(
                check_id="union-tests", kind="test", status=qe.STATUS_PASSED, summary=""
            )
        ],
        "candidate_changed_path_hashes": binding,
    }

    before = qe.fold_quality_verdict([], **common)
    after = qe.fold_quality_verdict([], corrected_finding_ids=[FINDING_ID], **common)

    for verdict in (before, after):
        assert f"reviewer_could_not_inspect:{LENS}" not in verdict["blocking_evidence"]
        (row,) = [row for row in verdict["lenses"] if row["lens"] == LENS]
        assert row["status"] != qe.STATUS_REVIEWER_COULD_NOT_INSPECT
        assert "blind_reasons" not in row
    # The correction lifts exactly the confirmed finding's refinement blocker.
    assert f"refinement_required:{FINDING_ID}" in before["blocking_evidence"]
    assert f"refinement_required:{FINDING_ID}" not in after["blocking_evidence"]


def test_preview_and_accept_agree_on_reviewer_blockers_for_the_corrected_case(
    tmp_path: Path,
) -> None:
    binding = plar.sealed_reviewer_binding_hashes(SEALED)

    preview = _accept_fold(tmp_path, _report(), hashes=binding, correction=None)
    accept = _accept_fold(tmp_path, _report(), hashes=binding, correction=CORRECTION)

    assert _could_not_inspect(preview["blockers"]) == _could_not_inspect(
        accept["blockers"]
    ) == []
    assert preview["per_lens"] == accept["per_lens"]
    assert plar.sealed_binding_blind_lenses(
        qe, [_row(_report())], None, DISPOSITIONS, binding
    ) == []


# --- 2. the unbound rule is not weakened -------------------------------------


def test_a_report_that_did_not_inspect_the_sealed_candidate_stays_blind(
    tmp_path: Path,
) -> None:
    binding = plar.sealed_reviewer_binding_hashes(SEALED)
    for inspected in ({"src/app.py": SEALED["src/app.py"]}, dict(CORRECTED), {}):
        report = _report(inspected)

        verdict = _accept_fold(tmp_path, report, hashes=binding, correction=CORRECTION)

        assert [b["lens"] for b in _could_not_inspect(verdict["blockers"])] == [LENS]
        assert qe.reviewer_report_blind_reasons(
            report, candidate_changed_path_hashes=binding
        ) == (qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE,)
        # Decidable from the sealed report alone: accept refuses it early.
        assert plar.sealed_binding_blind_lenses(
            qe, [_row(report)], None, DISPOSITIONS, binding
        ) == [LENS]


def test_sealed_binding_blindness_leaves_a_process_limit_lens_to_the_gate() -> None:
    process_limit = {
        **_report(),
        "findings": [
            {**_finding(), "disposition": qe.FINDING_DISPOSITION_PROCESS_LIMIT}
        ],
    }

    assert qe.blind_reviewer_lenses(
        [process_limit], candidate_changed_path_hashes=SEALED
    ) == {LENS}
    # The supplemental round may still answer it, so it is not refused early.
    assert plar.sealed_binding_blind_lenses(
        qe, [_row(process_limit)], None, None, SEALED
    ) == []
    # A gate module without the classifier decides nothing early.
    assert plar.sealed_binding_blind_lenses(
        SimpleNamespace(), [_row(_report({}))], None, None, SEALED
    ) == []
    assert plar.sealed_binding_blind_lenses(qe, [_row(_report({}))], None, None, {}) == []


# --- 3. the sealed packet of an accepted reviewer is recovered ---------------


def _sealed_packet(home: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    packet = quality_reviewer.build_review_packet(
        request_id="target-request",
        task_id="TARGET",
        claim_epoch=1,
        worker_provider="adapter-a",
        changed_path_hashes=dict(SEALED),
    )
    path = home / "quality_review_packet.json"
    path.write_text(json.dumps(packet), encoding="utf-8")
    evidence = {
        "quality_review": {"lens": LENS, "packet_path": str(path)},
        "workspace": {"home": str(home)},
    }
    return packet, evidence


def test_accepted_reviewer_keeps_its_sealed_packet_and_candidate_key(
    tmp_path: Path,
) -> None:
    packet, evidence = _sealed_packet(tmp_path)
    receipt = {
        "packet_sha256": packet["packet_sha256"],
        "target": {"task_id": "TARGET", "request_id": "target-request"},
        "report": _report(),
    }

    recovered, key = plar.accepted_reviewer_sealed_inputs(evidence, receipt)

    assert recovered == packet
    assert key == "TARGET:target-request"
    plan = quality_reviewer.plan_supplemental_inspection(lens=LENS, packet=recovered)
    assert plan["reason"] != "packet_evidence_missing"
    assert plan["packet_sha256"] == packet["packet_sha256"]
    # A packet that is not the receipt's stays absent: missing stays missing.
    stale = {**receipt, "packet_sha256": "f" * 64}
    assert plar.accepted_reviewer_sealed_inputs(evidence, stale)[0] is None
    assert plar.accepted_reviewer_sealed_inputs(None, receipt) == (
        None,
        "TARGET:target-request",
    )


# --- 4. accept ordering ------------------------------------------------------


def test_accept_refuses_sealed_blindness_before_the_tree_and_neighbour_tests() -> None:
    source = inspect.getsource(plar.accept_review)

    early = source.index("sealed_binding_blind_lenses(")
    assert early < source.index("target_path.write_bytes(")
    assert early < source.index("_validate_combined_tree()")
    assert early < source.index("accept_neighbour_tests.run_neighbour_tests(")
    # Every reviewer fold of one accept reads the one sealed binding.
    # NF-2026-02665: the cross-candidate digest read binds it too (4th use).
    assert source.count("candidate_changed_path_hashes=reviewer_binding_hashes") == 4
    assert "candidate_changed_path_hashes=dict(stored_hashes)" not in source
    binding = source.index("reviewer_binding_hashes = sealed_reviewer_binding_hashes(")
    assert binding < source.index("validate_manager_correction(")


def test_corrected_bytes_are_restored_before_a_supplemental_round_launches() -> None:
    source = inspect.getsource(plar.accept_review)

    launch = source.index("supplemental = create_supplemental_inspection_rounds(")
    gate_failed = source.rindex('if not quality_gate.get("passed"):', 0, launch)
    restore = source.index("_restore_correction_originals(", gate_failed)

    assert gate_failed < restore < launch
    assert "accepted_reviewer_sealed_inputs(" in source
