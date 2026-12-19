"""NF-2026-02834: a LOW finding disposed ``debt`` is filed, not blocked on.

``low_confirmed_is_debt`` in the CANONICAL ``.aiworkhub/quality.json`` (default
false) lets a manager keep a LOW defect as technical debt. Off, nothing changes
and the disposition is refused. On, only a LOW finding is lifted, by the verdict
fold and the accept preview alike, and the accept files one NeedFix for it.
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, needfix_store, process_launcher  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402
from aiworkhub import review_orchestrator, server  # noqa: E402

_BASE_SPEC = importlib.util.spec_from_file_location(
    "_nf01170_disposition_fixtures_nf02834",
    Path(__file__).with_name("test_review_finding_disposition_nf01170.py"),
)
assert _BASE_SPEC is not None and _BASE_SPEC.loader is not None
base = importlib.util.module_from_spec(_BASE_SPEC)
_BASE_SPEC.loader.exec_module(base)

FINDING_1 = base.FINDING_1
FINDING_2 = base.FINDING_2
ABOVE_LOW = [qe.SEVERITY_MEDIUM, qe.SEVERITY_HIGH, qe.SEVERITY_CRITICAL]
REFUSED = "debt_disposition_not_allowed:"


def _policy(root: Path, value: object) -> Path:
    config = root / qe.CONFIG_RELATIVE_PATH
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps({"checks": [], qe.LOW_DEBT_POLICY_KEY: value}), encoding="utf-8"
    )
    return root


def _debt_row(finding_id: str = FINDING_1) -> dict[str, str]:
    return {
        "reviewer_request_id": "review-req-1",
        "finding_id": finding_id,
        "disposition": "debt",
        "receipt_sha256": "e" * 64,
    }


def _preview(receipt: dict, rows: list[dict], **kwargs) -> dict:
    return accept_review.fold_accept_blockers(
        reviewers=[base._reviewer_row(receipt)],
        reviewer_request_ids=None,
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        terminal_substatus="review_ready",
        finding_dispositions=rows,
        **kwargs,
    )


def _dispose_debt(driver, receipt: dict, **overrides) -> dict:
    args = {"disposition": "debt", "counter_evidence": "", "debt_policy_refusal": ""}
    return base._dispose(driver, receipt, **{**args, **overrides})


# --------------------------------------------------------------------------
# the policy value
# --------------------------------------------------------------------------
def test_policy_is_off_unless_the_canonical_config_says_true(tmp_path: Path) -> None:
    assert qe.low_debt_policy_refusal(tmp_path) == "policy_off"
    assert qe.low_debt_policy_refusal(_policy(tmp_path, False)) == "policy_off"
    assert qe.low_debt_policy_refusal(_policy(tmp_path, True)) == ""


@pytest.mark.parametrize("value", ["true", 1, 0, None, [], {}])
def test_a_non_bool_policy_is_a_malformed_config(tmp_path: Path, value: object) -> None:
    _policy(tmp_path, value)

    with pytest.raises(qe.MalformedConfigError, match=qe.LOW_DEBT_POLICY_KEY):
        qe.load_repo_config(tmp_path)
    assert qe.low_debt_policy_refusal(tmp_path) == "quality_config_malformed"


# --------------------------------------------------------------------------
# the disposition
# --------------------------------------------------------------------------
def test_debt_is_refused_while_the_policy_is_off(tmp_path: Path) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1"))

    # The orchestrator's own default refuses: a caller must prove the policy.
    assert base._dispose(driver, receipt, disposition="debt") == {
        "ok": False,
        "error": REFUSED + "policy_off",
    }
    assert driver.review_finding_dispositions(
        task_id="TARGET", request_id="target-request"
    ) == []


def test_debt_is_recorded_for_a_low_finding_with_a_reason(tmp_path: Path) -> None:
    driver = base._driver(tmp_path)
    receipt = base._receipt(base._finding("finding-1"))

    assert _dispose_debt(driver, receipt, reason="  ")["error"] == REFUSED + "reason_required"
    stored = _dispose_debt(driver, receipt, reason="real, not worth a rework")

    assert stored["ok"] is True
    assert (stored["disposition"], stored["severity"]) == ("debt", qe.SEVERITY_LOW)
    assert _dispose_debt(driver, receipt, reason="real, not worth a rework")["idempotent"]


@pytest.mark.parametrize("severity", ABOVE_LOW)
def test_debt_is_refused_above_low(tmp_path: Path, severity: str) -> None:
    receipt = base._receipt(base._finding("finding-1", severity))

    assert _dispose_debt(base._driver(tmp_path), receipt) == {
        "ok": False,
        "error": REFUSED + "severity_not_low",
    }


def test_debt_is_refused_for_a_finding_that_is_not_a_defect(tmp_path: Path) -> None:
    receipt = base._receipt(base._finding("finding-1"))
    receipt["report"]["findings"][0]["disposition"] = qe.FINDING_DISPOSITION_PROCESS_LIMIT

    assert _dispose_debt(base._driver(tmp_path), receipt) == {
        "ok": False,
        "error": REFUSED + "finding_not_a_defect",
    }


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (False, REFUSED + "policy_off"),
        ("yes", REFUSED + "quality_config_malformed"),
        (True, ""),
    ],
)
def test_manager_surface_reads_the_canonical_policy(
    monkeypatch, tmp_path: Path, value: object, error: str
) -> None:
    repo = _policy(tmp_path.resolve(), value)
    receipt = base._receipt(base._finding("finding-1"))
    monkeypatch.setattr(
        process_launcher.core,
        "manager_bootstrap",
        lambda: {
            "role": "manager",
            "repo": str(repo),
            "manager_route": {"provider": "codex", "thread_id": "thread-exact"},
        },
    )
    monkeypatch.setattr(process_launcher.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(
        review_orchestrator, "canonical_review_db", lambda _m: repo / "review.sqlite3"
    )
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _tid: base._target_card())
    monkeypatch.setattr(
        accept_review,
        "reviewer_evidence",
        lambda _self, _task, _request: [
            {"request_id": "review-req-1", "usable": True, "receipt": receipt}
        ],
    )

    manager = SimpleNamespace(repo=repo, _show_task=lambda _task_id: "{}")
    manager.dispose_review_finding = partial(
        process_launcher.ProcessManager.dispose_review_finding, manager
    )
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    target = {
        "task_id": "TARGET",
        "request_id": "target-request",
        "reviewer_request_id": "review-req-1",
    }
    item = {
        "finding_id": FINDING_1,
        "disposition": "debt",
        "reason": "real, not worth a rework",
    }

    # The batch shape meets the same policy gate as the single one.
    batch = server.aiworkhub_manager_review_finding_dispose(**target, findings=[item])
    single = server.aiworkhub_manager_review_finding_dispose(**target, **item)

    assert batch["failed"] == (1 if error else 0)
    for result in (batch["results"][0], single):
        assert result["ok"] is (error == "")
        assert result.get("error", "") == error


def test_the_tool_offers_exactly_the_manager_dispositions() -> None:
    hint = get_type_hints(server.aiworkhub_manager_review_finding_dispose)["disposition"]

    # "" is the tool's own "not given", for a call that passes a batch instead.
    assert set(hint.__args__) - {""} == review_orchestrator.FINDING_DISPOSITIONS


# --------------------------------------------------------------------------
# the fold and its accept-preview twin
# --------------------------------------------------------------------------
def test_with_the_policy_off_a_debt_row_changes_no_verdict() -> None:
    reports = [base._report(base._finding("finding-1"))]
    receipt = base._receipt(base._finding("finding-1"))
    baseline = base._fold(reports)

    folded = base._fold(reports, finding_dispositions=[_debt_row()])

    assert f"refinement_required:{FINDING_1}" in baseline["blocking_evidence"]
    assert json.dumps(folded, sort_keys=True) == json.dumps(baseline, sort_keys=True)
    preview = _preview(receipt, [_debt_row()])
    assert base._preview_refinements(preview) == [FINDING_1]
    assert "lifted_by" not in preview["finding_dispositions"][0]


def test_with_the_policy_on_only_the_debt_finding_is_lifted() -> None:
    findings = [base._finding("finding-1"), base._finding("finding-2")]
    verdict = base._fold(
        [base._report(*findings)], finding_dispositions=[_debt_row()], debt_lifts_low=True
    )

    assert f"refinement_required:{FINDING_1}" not in verdict["blocking_evidence"]
    assert f"refinement_required:{FINDING_2}" in verdict["blocking_evidence"]
    assert verdict["manager_recorded_debt"] == [
        {
            "finding_id": FINDING_1,
            "lens": qe.LENS_CORRECTNESS,
            "severity": qe.SEVERITY_LOW,
            "disposition": "debt",
            "classification": "manager_recorded_debt",
            "receipt_sha256": "e" * 64,
        }
    ]
    preview = _preview(base._receipt(*findings), [_debt_row()], debt_lifts_low=True)
    assert base._preview_refinements(preview) == [FINDING_2]
    row = preview["finding_dispositions"][0]
    assert (row["blocker_lifted"], row["lifted_by"]) == (True, "manager_recorded_debt")


def test_debt_on_the_only_finding_passes_the_fold() -> None:
    verdict = base._fold(
        [base._report(base._finding("finding-1"))],
        finding_dispositions=[_debt_row()],
        debt_lifts_low=True,
    )

    assert verdict["blocking_evidence"] == []
    assert verdict["passed"] is True


@pytest.mark.parametrize("severity", ABOVE_LOW)
def test_a_debt_row_never_lifts_above_low(severity: str) -> None:
    finding = base._finding("finding-1", severity)
    verdict = base._fold(
        [base._report(finding)], finding_dispositions=[_debt_row()], debt_lifts_low=True
    )

    assert verdict["passed"] is False
    assert any(FINDING_1 in blocker for blocker in verdict["blocking_evidence"])
    assert "manager_recorded_debt" not in verdict
    preview = _preview(base._receipt(finding), [_debt_row()], debt_lifts_low=True)
    assert base._preview_refinements(preview) == [FINDING_1]


def test_a_finding_id_that_is_not_unique_is_never_lifted_as_debt() -> None:
    twice = [base._finding("finding-1"), base._finding("finding-1")]
    verdict = base._fold(
        [base._report(*twice)], finding_dispositions=[_debt_row()], debt_lifts_low=True
    )

    assert f"refinement_required:{FINDING_1}" in verdict["blocking_evidence"]
    preview = _preview(base._receipt(*twice), [_debt_row()], debt_lifts_low=True)
    assert base._preview_refinements(preview) == [FINDING_1, FINDING_1]


def test_a_candidate_tree_cannot_switch_the_policy_on(tmp_path: Path) -> None:
    candidate = _policy(tmp_path, True)

    def gate(**kwargs) -> dict:
        return qe.run_completion_quality_gate(
            candidate,
            changed_paths=[],
            reviewer_reports=[base._report(base._finding("finding-1"))],
            worker_provider="worker-a",
            finding_dispositions=[_debt_row()],
            **kwargs,
        )

    refused = gate()
    assert f"refinement_required:{FINDING_1}" in refused["blocking_checks"]
    assert "manager_recorded_debt" not in refused["quality_verdict"]
    # The value the accept passes from the canonical repository does reach it.
    lifted = gate(debt_lifts_low=True)
    assert f"refinement_required:{FINDING_1}" not in lifted["blocking_checks"]
    assert len(lifted["quality_verdict"]["manager_recorded_debt"]) == 1


# --------------------------------------------------------------------------
# the NeedFix an accept files
# --------------------------------------------------------------------------
def _record(tmp_path: Path, monkeypatch, recorded_debt: object) -> dict:
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        review_orchestrator, "canonical_review_db", lambda _m: tmp_path / "review.sqlite3"
    )
    located = {
        **base._finding("finding-1"), "evidence": "src/aiworkhub/example.py:12 drops the error"
    }
    receipt = base._receipt(located, base._finding("finding-2"))
    return accept_review.record_accept_finding_dispositions(
        SimpleNamespace(repo=tmp_path),
        task_id="TARGET",
        request_id="target-request",
        card=base._target_card(),
        reviewer_ids=["review-req-1"],
        reviewer_reports=[receipt["report"]],
        reviewer_tasks=[("QUALITY_REVIEW_TARGET", None, True)],
        receipt_sha256_by_reviewer={"review-req-1": accept_review._receipt_sha256(receipt)},
        correction_record=None,
        accepted_outcome_receipt={"receipt_id": "sha256:" + "a" * 64},
        recorded_debt=recorded_debt,
    )


def _recorded(*finding_ids: str) -> list[dict]:
    return [{**_debt_row(fid), "lens": qe.LENS_CORRECTNESS} for fid in finding_ids]


def test_accept_files_one_needfix_per_debt_finding_and_a_retry_adds_none(
    tmp_path: Path, monkeypatch
) -> None:
    first = _record(tmp_path, monkeypatch, _recorded(FINDING_1, FINDING_2))
    retry = _record(tmp_path, monkeypatch, _recorded(FINDING_1, FINDING_2))

    assert first["ok"] is True
    assert "debt_needfix_errors" not in first
    assert len(set(first["debt_needfix_ids"])) == 2
    assert retry["debt_needfix_ids"] == first["debt_needfix_ids"]
    row = needfix_store.get_needfix(tmp_path, first["debt_needfix_ids"][0])
    assert (row["kind"], row["severity"]) == ("technical_debt", "low")
    assert row["evidence"] == {
        "task_id": "TARGET",
        "request_id": "target-request",
        "finding_id": FINDING_1,
        "lens": qe.LENS_CORRECTNESS,
        "location": "src/aiworkhub/example.py:12",
        "disposition_receipt_sha256": "e" * 64,
    }


def test_an_accept_without_debt_files_nothing_and_keeps_its_receipt(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(core, "needfix_add", lambda **_kw: pytest.fail("filed a NeedFix"))

    for empty in (None, []):
        assert "debt_needfix_ids" not in _record(tmp_path, monkeypatch, empty)


def test_a_needfix_that_cannot_be_filed_is_named_and_never_raises(
    tmp_path: Path, monkeypatch
) -> None:
    def refuse(**_kwargs):
        raise needfix_store.NeedFixValidationError("refused")

    monkeypatch.setattr(core, "needfix_add", refuse)
    result = _record(tmp_path, monkeypatch, _recorded(FINDING_1))

    assert result["ok"] is True
    assert result["debt_needfix_ids"] == []
    assert result["debt_needfix_errors"] == [
        {"finding_id": FINDING_1, "error": "NeedFixValidationError: refused"}
    ]


def test_accept_and_preview_pass_the_canonical_policy_to_every_fold() -> None:
    read = "quality_evidence.low_debt_policy_refusal(self.repo)"
    passed = '**({"debt_lifts_low": True} if debt_lifts_low else {})'
    accept = inspect.getsource(accept_review.accept_review)
    preview = inspect.getsource(accept_review.accept_preview)

    # The early reviewer fold and the authoritative gate, from one read.
    assert (accept.count(read), accept.count(passed)) == (1, 2)
    assert accept.index(read) < accept.index("accept_fold = accept_reviewer_verdict(")
    # Before the promoted candidate lands (the last finalisation; the two earlier
    # ones accept no-change reviewer and research cards, which fold no findings).
    assert accept.index(read) < accept.rindex("task_engine.accept_review(")
    assert (preview.count(read), preview.count(passed)) == (1, 1)


def test_low_debt_on_a_lens_that_never_blocked_is_recorded_but_lifts_nothing() -> None:
    finding_id = f"reviewer:{qe.LENS_CODE_QUALITY}:finding-1"
    report = {**base._report(base._finding("finding-1")), "lens": qe.LENS_CODE_QUALITY}
    verdict = base._fold(
        [report], finding_dispositions=[_debt_row(finding_id)], debt_lifts_low=True
    )

    # Recorded, because the accept files a NeedFix for every debt finding.
    assert [row["finding_id"] for row in verdict["manager_recorded_debt"]] == [finding_id]
    receipt = base._receipt(base._finding("finding-1"))
    receipt["report"]["lens"] = qe.LENS_CODE_QUALITY
    preview = accept_review.fold_accept_blockers(
        reviewers=[{**base._reviewer_row(receipt), "lens": qe.LENS_CODE_QUALITY}],
        reviewer_request_ids=None,
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        terminal_substatus="review_ready",
        finding_dispositions=[_debt_row(finding_id)],
        debt_lifts_low=True,
    )
    assert base._preview_refinements(preview) == []
    assert preview["finding_dispositions"][0]["blocker_lifted"] is False
