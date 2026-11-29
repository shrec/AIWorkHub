"""NF-2026-01056: unbound or constant reviewer reports never clear a lens.

A hosted project measured one reviewer provider returning byte-identical
reports for different candidates; they satisfied the lenses. These pin:

* a report with findings/observations but no candidate-matching
  ``inspected_files`` is blind for lens satisfaction, while its blocking
  findings still block;
* a report whose canonical body digest equals a report the same provider sealed
  for a DIFFERENT candidate is blind (``reviewer_report_constant_across_candidates``);
* reviewer routing passes over a provider measured at 0.0 acceptance over >= 5
  samples while another eligible reviewer exists, and records why.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiworkhub import quality_evidence as qe
from aiworkhub import review_orchestrator

HASHES = {"src/app.py": "a" * 64, "src/util.py": "b" * 64}
OTHER_HASHES = {"src/other.py": "c" * 64}


def _finding(
    finding_id: str = "f-1",
    *,
    severity: str = qe.SEVERITY_HIGH,
    disposition: str = qe.FINDING_DISPOSITION_DEFECT,
) -> dict[str, str]:
    return {
        "id": finding_id,
        "severity": severity,
        "disposition": disposition,
        "summary": "an off-by-one in the loop bound",
        "evidence": "src/app.py:10 iterates one past the end",
    }


def _report(
    *,
    lens: str = qe.LENS_CORRECTNESS,
    provider: str = "deepseek_copilot_cli",
    findings: list[dict[str, str]] | None = None,
    inspected: dict[str, str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "lens": lens,
        "provider": provider,
        "read_only": True,
        "can_mutate_repo": False,
        "findings": list(findings or []),
        **extra,
    }
    if inspected is not None:
        report[qe.REVIEWER_INSPECTED_FILES_KEY] = [
            {"path": path, "sha256": digest} for path, digest in inspected.items()
        ]
    return report


def _fold(reports: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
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


def _row(verdict: dict[str, Any], lens: str) -> dict[str, Any]:
    return next(row for row in verdict["lenses"] if row["lens"] == lens)


# --- 1. inspected-file binding, regardless of findings ----------------------


def test_report_with_findings_but_no_inspected_files_is_blind() -> None:
    report = _report(findings=[_finding(severity=qe.SEVERITY_LOW)])

    assert qe.reviewer_report_blind_reasons(
        report, candidate_changed_path_hashes=HASHES
    ) == (qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE,)
    assert qe.blind_reviewer_lenses(
        [report], candidate_changed_path_hashes=HASHES
    ) == {qe.LENS_CORRECTNESS}


def test_report_with_mismatching_inspected_hashes_is_blind() -> None:
    report = _report(
        findings=[_finding(severity=qe.SEVERITY_LOW)], inspected=OTHER_HASHES
    )

    assert qe.blind_reviewer_lenses(
        [report], candidate_changed_path_hashes=HASHES
    ) == {qe.LENS_CORRECTNESS}


def test_report_bound_to_the_candidate_is_sighted() -> None:
    report = _report(findings=[_finding(severity=qe.SEVERITY_LOW)], inspected=HASHES)

    assert qe.reviewer_report_blind_reasons(
        report, candidate_changed_path_hashes=HASHES
    ) == ()
    assert qe.blind_reviewer_lenses([report], candidate_changed_path_hashes=HASHES) == set()


def test_unbound_report_cannot_clear_the_lens_but_its_blocking_finding_still_blocks() -> None:
    report = _report(findings=[_finding("f-high")])

    verdict = _fold([report], candidate_changed_path_hashes=HASHES)

    assert verdict["passed"] is False
    blockers = verdict["blocking_evidence"]
    assert "reviewer:correctness:f-high" in blockers
    assert "reviewer_could_not_inspect:correctness" in blockers
    row = _row(verdict, qe.LENS_CORRECTNESS)
    assert row["status"] == qe.STATUS_REVIEWER_COULD_NOT_INSPECT
    assert row["blind_reasons"] == [qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE]
    assert "reviewer:correctness:f-high" in row["finding_ids"]


def test_a_bound_report_clears_the_lens_an_unbound_one_could_not() -> None:
    unbound = _report(findings=[_finding("obs-1", severity=qe.SEVERITY_LOW)])
    bound = _report(provider="reviewer-b", inspected=HASHES)

    assert qe.blind_reviewer_lenses(
        [unbound, bound], candidate_changed_path_hashes=HASHES
    ) == set()


def test_without_candidate_hashes_the_rule_is_unchanged() -> None:
    report = _report(findings=[_finding(severity=qe.SEVERITY_LOW)])

    assert qe.blind_reviewer_lenses([report]) == set()


# --- 2. constant report across candidates -----------------------------------


def _sealed_card(task_id: str, request_id: str, report: dict[str, Any]) -> dict[str, Any]:
    return {
        "terminal_review": {
            "evidence": {
                "quality_review_receipt": {
                    "target": {"task_id": task_id, "request_id": request_id},
                    "report": report,
                }
            }
        }
    }


def test_report_identical_to_same_providers_other_candidate_report_is_blind() -> None:
    constant = _report(findings=[_finding("c-1", severity=qe.SEVERITY_LOW)])
    cards = [_sealed_card("OTHER_TASK", "other-request", dict(constant))]

    digests = qe.other_candidate_report_digests(
        cards, current_candidates={"THIS_TASK:this-request"}
    )
    # The hub's own stamp is not part of the reviewer-written body.
    stamped = {**constant, "reviewer_request_id": "req-2"}

    assert qe.reviewer_report_blind_reasons(
        stamped, other_candidate_digests=digests
    ) == (qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES,)
    assert qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES == (
        "reviewer_report_constant_across_candidates"
    )
    assert qe.blind_reviewer_lens_reasons(
        [stamped], other_candidate_digests=digests
    ) == {qe.LENS_CORRECTNESS: (qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES,)}

    verdict = _fold([stamped], other_candidate_digests=digests)
    assert "reviewer_could_not_inspect:correctness" in verdict["blocking_evidence"]
    assert _row(verdict, qe.LENS_CORRECTNESS)["blind_reasons"] == [
        qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES
    ]


def test_constant_report_needs_the_same_provider() -> None:
    constant = _report(findings=[_finding("c-1", severity=qe.SEVERITY_LOW)])
    digests = qe.other_candidate_report_digests(
        [_sealed_card("OTHER_TASK", "other-request", constant)],
        current_candidates={"THIS_TASK:this-request"},
    )
    elsewhere = {**constant, "provider": "reviewer-b"}

    assert qe.blind_reviewer_lenses([elsewhere], other_candidate_digests=digests) == set()


def test_same_candidate_reports_are_never_compared_against_themselves() -> None:
    report = _report(findings=[_finding("c-1", severity=qe.SEVERITY_LOW)])
    digests = qe.other_candidate_report_digests(
        [_sealed_card("THIS_TASK", "this-request", report)],
        current_candidates={"THIS_TASK:this-request"},
    )

    assert digests == {}
    assert qe.blind_reviewer_lenses([report], other_candidate_digests=digests) == set()


def test_a_different_report_from_the_same_provider_is_sighted() -> None:
    old = _report(findings=[_finding("c-1", severity=qe.SEVERITY_LOW)])
    new = _report(findings=[_finding("c-2", severity=qe.SEVERITY_LOW)])
    digests = qe.other_candidate_report_digests(
        [_sealed_card("OTHER_TASK", "other-request", old)],
        current_candidates={"THIS_TASK:this-request"},
    )

    assert qe.blind_reviewer_lenses([new], other_candidate_digests=digests) == set()


def test_body_digest_is_canonical_and_ignores_hub_stamps() -> None:
    report = _report(findings=[_finding()])
    reordered = dict(reversed(list(report.items())))

    assert qe.reviewer_report_body_digest(report) == qe.reviewer_report_body_digest(
        {**reordered, "reviewer_request_id": "x", "usage": {"input_tokens": 9}}
    )
    assert qe.reviewer_report_body_digest({"lens": object()}) == ""
    assert qe.reviewer_report_body_digest(None) == ""


# --- 3. reviewer routing demotes measured-zero-acceptance providers ---------

DEEPSEEK = {
    "runner": "deepseek_native-v4-pro",
    "adapter_id": "deepseek_copilot_cli",
    "model": "deepseek-v4-pro",
}
OPUS = {
    "runner": "copilot_claude-opus-5",
    "adapter_id": "vscode_lm",
    "model": "claude-opus-5",
}


def _candidate(route: dict[str, str], *, rate: Any, samples: Any) -> dict[str, Any]:
    return {
        **route,
        "execution_runner": route["runner"],
        "excluded": False,
        "score_components": {
            "outcome_evidence": {
                "accepted_rate": rate,
                "sample_count": samples,
                "accepted_rate_source": "measured_cost_per_accepted_outcome_partition",
            }
        },
    }


def _rank(monkeypatch, candidates: list[dict[str, Any]]) -> None:
    review_orchestrator.reset_routing_catalog_cache()
    monkeypatch.setattr(
        review_orchestrator.task_store,
        "storage_readiness",
        lambda _repo: SimpleNamespace(
            ready=True, reason="ready", repo_id="repo-test", canonical_db="queue.sqlite"
        ),
    )
    first = candidates[0]
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "rank_task",
        lambda *_args, **_kwargs: {
            "launch_contract": {
                "runner": first["runner"],
                "adapter_id": first["adapter_id"],
                "model": first["model"],
            },
            "candidates": candidates,
        },
    )
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "build_routing_catalog",
        lambda _repo: {"schema_id": "aiworkhub.workforce_catalog.v1", "workers": [{}]},
    )


def test_zero_acceptance_reviewer_is_passed_over_and_the_reason_recorded(
    monkeypatch, tmp_path: Path
) -> None:
    _rank(monkeypatch, [
        _candidate(DEEPSEEK, rate=0.0, samples=7),
        _candidate(OPUS, rate=0.6, samples=10),
    ])

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "QUALITY_REVIEW_NF01056", "correctness"
    )

    assert {key: route[key] for key in ("runner", "adapter_id", "model")} == OPUS
    assert "route_fallback" not in route
    assert route["route_demotions"] == [{
        **DEEPSEEK,
        "reason": review_orchestrator.ZERO_ACCEPTANCE_DEMOTION_REASON,
        "accepted_rate": 0.0,
        "sample_count": 7,
        "accepted_rate_source": "measured_cost_per_accepted_outcome_partition",
    }]


def test_zero_acceptance_reviewer_is_the_last_resort_when_alone(
    monkeypatch, tmp_path: Path
) -> None:
    _rank(monkeypatch, [_candidate(DEEPSEEK, rate=0.0, samples=5)])

    route = review_orchestrator.select_reviewer_route(
        tmp_path, "QUALITY_REVIEW_NF01056", "correctness"
    )

    assert {key: route[key] for key in ("runner", "adapter_id", "model")} == DEEPSEEK
    assert route["route_fallback"] == {"reason": "zero_acceptance_last_resort"}
    assert route["route_demotions"][0]["reason"] == (
        review_orchestrator.ZERO_ACCEPTANCE_DEMOTION_REASON
    )


def test_under_sampled_or_unmeasured_zero_rate_never_demotes(
    monkeypatch, tmp_path: Path
) -> None:
    for samples, rate in ((4, 0.0), (None, 0.0), (9, None), (9, 0.1)):
        _rank(monkeypatch, [
            _candidate(DEEPSEEK, rate=rate, samples=samples),
            _candidate(OPUS, rate=0.6, samples=10),
        ])

        route = review_orchestrator.select_reviewer_route(
            tmp_path, "QUALITY_REVIEW_NF01056", "correctness"
        )

        assert route == DEEPSEEK, (samples, rate)


# --- 4. production wiring: the completion gate threads both inputs -----------


def _gate(tmp_path: Path, reports: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    return qe.run_completion_quality_gate(
        tmp_path,
        changed_paths=["src/app.py"],
        requested_risk_tier=qe.RISK_MEDIUM,
        reviewer_reports=reports,
        combined_tree_checks=[
            qe.EvidenceCheck(
                check_id="union-tests", kind="test", status=qe.STATUS_PASSED, summary=""
            )
        ],
        **kwargs,
    )


def test_completion_gate_blinds_a_report_whose_inspected_hashes_mismatch(
    tmp_path: Path,
) -> None:
    report = _report(
        findings=[_finding("obs-1", severity=qe.SEVERITY_LOW)], inspected=OTHER_HASHES
    )

    gate = _gate(
        tmp_path,
        [report],
        candidate_changed_path_hashes=HASHES,
        other_candidate_digests={},
    )

    assert gate["passed"] is False
    assert "reviewer_could_not_inspect:correctness" in gate["blocking_checks"]
    row = _row(gate["quality_verdict"], qe.LENS_CORRECTNESS)
    assert row["status"] == qe.STATUS_REVIEWER_COULD_NOT_INSPECT
    assert row["blind_reasons"] == [qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE]
    # The same report through the same gate WITHOUT the binding is not blinded
    # by it: the refusal above comes from the threaded candidate hashes.
    unbound_gate = _gate(tmp_path, [report])
    assert qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE not in (
        _row(unbound_gate["quality_verdict"], qe.LENS_CORRECTNESS).get("blind_reasons")
        or []
    )


def test_completion_gate_blinds_a_constant_report(tmp_path: Path) -> None:
    report = _report(findings=[_finding("c-1", severity=qe.SEVERITY_LOW)], inspected=HASHES)
    digests = qe.other_candidate_report_digests(
        [("OTHER_TASK:other-request", dict(report))],
        current_candidates={"THIS_TASK:this-request"},
    )

    gate = _gate(
        tmp_path,
        [report],
        candidate_changed_path_hashes=HASHES,
        other_candidate_digests=digests,
    )

    assert "reviewer_could_not_inspect:correctness" in gate["blocking_checks"]
    assert _row(gate["quality_verdict"], qe.LENS_CORRECTNESS)["blind_reasons"] == [
        qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES
    ]


def test_prior_digest_cap_keeps_the_newest_reports(monkeypatch) -> None:
    monkeypatch.setattr(qe, "MAX_PRIOR_REVIEWER_REPORT_DIGESTS", 1)
    old = _report(findings=[_finding("old", severity=qe.SEVERITY_LOW)])
    new = _report(findings=[_finding("new", severity=qe.SEVERITY_LOW)])
    old_card = {
        **_sealed_card("OTHER_TASK", "old-request", old),
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
    }
    new_card = {
        **_sealed_card("OTHER_TASK", "new-request", new),
        "updated_at": "2026-11-01T00:00:00+00:00",
    }
    undated_card = _sealed_card("OTHER_TASK", "undated-request", old)

    # First-arrival order is oldest first; the cap must still keep the newest.
    digests = qe.other_candidate_report_digests(
        [undated_card, old_card, new_card],
        current_candidates={"THIS_TASK:this-request"},
    )
    assert digests == {
        "deepseek_copilot_cli": frozenset({qe.reviewer_report_body_digest(new)})
    }

    triples = qe.other_candidate_report_digests(
        [
            ("OTHER_TASK:a", old, "2026-01-01T00:00:00Z"),
            ("OTHER_TASK:b", new, "2026-11-01T00:00:00Z"),
        ],
        current_candidates=(),
    )
    assert triples["deepseek_copilot_cli"] == frozenset(
        {qe.reviewer_report_body_digest(new)}
    )


def test_store_digest_read_fails_closed_to_an_empty_mapping(tmp_path: Path) -> None:
    digests = qe.store_other_candidate_report_digests(
        tmp_path,
        current_candidates={"THIS_TASK:this-request"},
        providers=["deepseek_copilot_cli"],
    )

    assert digests == {}
    assert qe.store_other_candidate_report_digests(
        tmp_path, current_candidates=(), providers=()
    ) == {}


def test_receipt_candidate_key_names_the_sealed_target() -> None:
    receipt = _sealed_card("T", "R", _report())["terminal_review"]["evidence"][
        "quality_review_receipt"
    ]

    assert qe.receipt_candidate_key(receipt) == "T:R"
    assert qe.receipt_candidate_key({"target": {"task_id": "T"}}) == ""
    assert qe.receipt_candidate_key(None) == ""


# --- 5. the boundary with the hub-measured empty-report rule ----------------


def test_observations_without_inspected_files_are_unbound() -> None:
    report = _report(observations=["reviewed the loop bound in src/app.py"])

    assert qe.reviewer_report_unbound_to_candidate(report, HASHES) is True
    assert qe.blind_reviewer_lenses(
        [report], candidate_changed_path_hashes=HASHES
    ) == {qe.LENS_CORRECTNESS}


def test_a_report_without_a_findings_list_is_unbound() -> None:
    report = _report()
    del report["findings"]

    assert qe.reviewer_report_unbound_to_candidate(report, HASHES) is True
    assert qe.reviewer_report_unbound_to_candidate(None, HASHES) is True


def test_an_empty_report_defers_to_the_hub_measured_read() -> None:
    """An empty report with no list is judged by the hub, never twice here.

    NF-2026-01039 measures a candidate read in the hub's audit ledger and
    surfaces an unread empty report as ``overlay_unreachable_reviewers``; the
    candidate binding must not re-decide that case from report text.
    """

    empty = _report(reviewer_request_id="req-empty")

    assert qe.reviewer_report_unbound_to_candidate(empty, HASHES) is False
    assert qe.blind_reviewer_lenses([empty], candidate_changed_path_hashes=HASHES) == set()
    # The hub's measurement still blinds it, through its own single source.
    assert qe.blind_reviewer_lenses(
        [empty],
        candidate_changed_path_hashes=HASHES,
        overlay_unreachable_reviewers=frozenset({"req-empty"}),
    ) == {qe.LENS_CORRECTNESS}
    # A contradicting list is unbound even on an empty report.
    contradicting = _report(inspected=OTHER_HASHES)
    assert qe.reviewer_report_unbound_to_candidate(contradicting, HASHES) is True


def test_accept_binds_the_candidate_helpers_to_their_owner(monkeypatch) -> None:
    """A substituted ``quality_evidence`` (the gate under test) keeps the binding.

    Accept tests replace the module attribute with a namespace exposing only
    the gate; the candidate-key and digest helpers must not be looked up on it.
    """

    from aiworkhub import process_launcher_accept_review as accept

    monkeypatch.setattr(accept, "quality_evidence", SimpleNamespace())

    assert accept._receipt_candidate_key is qe.receipt_candidate_key
    assert (
        accept._store_other_candidate_report_digests
        is qe.store_other_candidate_report_digests
    )





def test_a_content_free_clean_report_is_never_judged_constant() -> None:

    """A clean report is byte-identical by construction; the measured read decides it."""



    clean = _report()

    digests = qe.other_candidate_report_digests(

        [_sealed_card("OTHER_TASK", "other-request", dict(clean))],

        current_candidates={"THIS_TASK:this-request"},

    )



    assert digests

    assert qe.reviewer_report_blind_reasons(clean, other_candidate_digests=digests) == ()

    assert qe.blind_reviewer_lenses([clean], other_candidate_digests=digests) == set()





def test_store_scan_over_the_provider_cap_keeps_every_provider(monkeypatch, tmp_path) -> None:

    import json

    import sqlite3



    from aiworkhub import task_store



    db = tmp_path / "tasks.sqlite"

    report = _report(provider="zz-last", findings=[_finding("c-1", severity=qe.SEVERITY_LOW)])

    with sqlite3.connect(db) as conn:

        conn.execute("CREATE TABLE tasks (topic TEXT, card_json TEXT)")

        conn.execute(

            "INSERT INTO tasks VALUES ('quality_review', ?)",

            (json.dumps(_sealed_card("OTHER_TASK", "other-request", report)),),

        )

    conn.close()

    monkeypatch.setattr(task_store, "_require_ready", lambda repo: (None, db))

    monkeypatch.setattr(task_store, "_connect", lambda path, readonly=True: sqlite3.connect(path))

    providers = [f"p{i:02d}" for i in range(qe.MAX_STORE_DIGEST_PROVIDERS)] + ["zz-last"]



    digests = qe.store_other_candidate_report_digests(

        None, current_candidates={"THIS_TASK:this-request"}, providers=providers

    )



    assert "zz-last" in digests

