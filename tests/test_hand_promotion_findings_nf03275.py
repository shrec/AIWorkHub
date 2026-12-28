"""NF-2026-03275: a hand commit can confirm the reviewer finding it already fixed.

``accept_review(hand_promotion={commit_sha, reason})`` refused with
``refinement_required`` while a reviewer finding was disposed ``confirmed``,
although the hand commit had fixed it, so managers labelled a correct finding
``dismissed``. The optional ``finding_ids`` key names the findings the commit
fixed. These tests drive the real ``accept_review_hand_promotion`` over
NF-2026-02524's environment (a real git repository, imported not restated):

* a confirmed medium correctness finding named in ``finding_ids`` whose path
  the commit touched no longer blocks, and the ids are recorded; not naming it
  keeps ``refinement_required``;
* a finding on a path the commit does not touch, an unknown id, a critical
  finding, a dismissed one and a lens/severity pair the correction policy
  refuses are each refused by name, leaving card, request and canonical alone;
* ``hand_promotion`` without ``finding_ids`` behaves exactly as before.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    process_launcher_accept_review,
    process_launcher_acceptance,
    quality_evidence,
    task_store,
)

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_hand_promotion_accept_nf02524 as _nf02524  # noqa: E402

TARGET = _nf02524.TARGET
TASK_ID = _nf02524.TASK_ID
REASON = _nf02524.REASON
LANDED = _nf02524.LANDED
RAW_ID = "dup-test-def"
FINDING_ID = f"reviewer:{quality_evidence.LENS_CORRECTNESS}:{RAW_ID}"
UNTOUCHED = "src/demo/not_in_the_commit.py"


def _finding(*, severity: str = "medium", path: str | None = TARGET) -> dict:
    row = {
        "id": RAW_ID,
        "lens": quality_evidence.LENS_CORRECTNESS,
        "severity": severity,
        "disposition": "defect",
        "title": "duplicate test def shadows the first",
        "detail": "test_widget is defined twice; the first body never runs.",
    }
    # The shape quality_reviewer seals: a finding never carries a top-level ``path``.
    row["evidence_reference"] = (
        {"kind": "check", "check_id": "pytest"}
        if path is None
        else {"kind": "source", "path": path, "line_start": 1, "line_end": 1}
    )
    return row


def _env(tmp_path, monkeypatch, *, disposition: str | None = "confirmed", **finding_kwargs):
    rows = [] if disposition is None else [_nf01436._disposition(FINDING_ID, disposition=disposition)]
    unread_card = _nf01436._reviewer_card

    def _read_card(findings: list[dict]) -> dict:
        # A report with findings is blind unless it lists the candidate bytes it read.
        card = unread_card(findings)
        report = card["terminal_review"]["evidence"]["quality_review_receipt"]["report"]
        report[quality_evidence.REVIEWER_INSPECTED_FILES_KEY] = [
            {"path": TARGET, "sha256": _nf01436.CANDIDATE_DIGEST}
        ]
        return card

    monkeypatch.setattr(_nf01436, "_reviewer_card", _read_card)
    return _nf02524._make_env(
        tmp_path, monkeypatch, findings=[_finding(**finding_kwargs)], dispositions=rows
    )


def _hand_commit(env) -> str:
    return _nf02524._commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")


def _payload(sha: str, **extra) -> dict:
    return {"commit_sha": sha, "reason": REASON, **extra}


def _assert_refused_by_name(env, before: tuple, result: dict, prefix: str) -> None:
    assert result["ok"] is False
    assert result["error"].startswith(prefix), result["error"]
    assert _nf02524._observed(env) == before
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("review", "review")
    assert "accept_evidence" not in card
    assert env.manager.retention_events == []


def test_confirmed_finding_named_in_finding_ids_no_longer_blocks(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch)
    sha = _hand_commit(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    assert result["ok"] is True, result
    assert result["hand_promotion"]["finding_ids"] == [FINDING_ID]
    payload, _disposition = env.manager.retention_events[-1]
    assert payload["hand_promotion"]["finding_ids"] == [FINDING_ID]
    # The receipt keeps the four fields ``task_engine`` pins for ``hand_promotion``.
    receipt = result["accepted_outcome_receipt"]
    assert set(receipt["hand_promotion"]) == {"commit_sha", "reason", "actor", "commit_paths"}
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")


def test_not_naming_the_confirmed_finding_keeps_refinement_required(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch)
    sha = _hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha))

    _assert_refused_by_name(env, before, result, "refinement_required")


def test_undisposed_finding_named_is_confirmed_like_a_correction(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch, disposition=None)
    sha = _hand_commit(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    assert result["ok"] is True, result
    assert result["hand_promotion"]["finding_ids"] == [FINDING_ID]


def test_finding_on_a_path_the_commit_does_not_touch_is_refused(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch, path=UNTOUCHED)
    sha = _hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    _assert_refused_by_name(
        env, before, result, f"hand_promotion_finding_path_not_touched:{FINDING_ID}"
    )


def test_finding_citing_no_path_is_refused(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch, path=None)
    sha = _hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    _assert_refused_by_name(
        env, before, result, f"hand_promotion_finding_path_not_touched:{FINDING_ID}"
    )


def test_unknown_finding_id_is_refused(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch)
    sha = _hand_commit(env)
    before = _nf02524._observed(env)
    unknown = f"reviewer:{quality_evidence.LENS_CORRECTNESS}:no-such-finding"

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[unknown]))

    _assert_refused_by_name(env, before, result, f"finding_not_found:{unknown}")


def test_critical_finding_is_refused(tmp_path, monkeypatch) -> None:
    assert "critical" in quality_evidence.NON_DISMISSABLE_SEVERITIES
    env = _env(tmp_path, monkeypatch, severity="critical")
    sha = _hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    _assert_refused_by_name(env, before, result, f"finding_blocking_severity:{FINDING_ID}")


def _policy_refusal(lens: str, severity: str, *, confirm_high_risk: bool) -> tuple[str, bool]:
    """The ONE correctability policy over one confirmed finding of ``lens``/``severity``."""
    finding_id = f"reviewer:{lens}:{RAW_ID}"
    findings = {
        finding_id: {
            "lens": lens,
            "severity": severity,
            "reviewer_request_id": "r",
            "carried": False,
        }
    }
    return process_launcher_accept_review._correctable_finding_refusal(
        finding_id,
        findings,
        {finding_id: 1},
        {("r", finding_id): "confirmed"},
        confirm_high_risk=confirm_high_risk,
    )


def test_lens_severity_pair_the_policy_refuses_is_refused_by_name() -> None:
    # correctness/HIGH is correctable by policy (NF-2026-01105), so the pairs that
    # stay refused are the ones the shared table withholds: security/HIGH without
    # confirm_high_risk and code_quality/HIGH always.
    assert "high" not in quality_evidence.NON_DISMISSABLE_SEVERITIES
    refusal, implicit = _policy_refusal(
        quality_evidence.LENS_SECURITY, "high", confirm_high_risk=False
    )
    assert refusal.startswith("finding_lens_not_correctable:") and implicit is False
    refusal, _implicit = _policy_refusal(
        quality_evidence.LENS_CODE_QUALITY, "high", confirm_high_risk=True
    )
    assert refusal.startswith("finding_lens_not_correctable:")
    assert _policy_refusal(
        quality_evidence.LENS_SECURITY, "high", confirm_high_risk=True
    ) == ("", False)
    assert _policy_refusal(
        quality_evidence.LENS_CORRECTNESS, "high", confirm_high_risk=False
    ) == ("", False)


def test_dismissed_finding_is_refused(tmp_path, monkeypatch) -> None:
    env = _env(tmp_path, monkeypatch, disposition="dismissed")
    sha = _hand_commit(env)
    before = _nf02524._observed(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha, finding_ids=[FINDING_ID]))

    _assert_refused_by_name(env, before, result, f"finding_dismissed:{FINDING_ID}")


def test_hand_promotion_without_finding_ids_behaves_as_before(tmp_path, monkeypatch) -> None:
    # No reviewer finding at all: the accept finishes and records no finding_ids.
    env = _nf02524._make_env(tmp_path, monkeypatch)
    sha = _hand_commit(env)

    result = _nf02524._accept(env, hand_promotion=_payload(sha))

    assert result["ok"] is True, result
    assert set(result["hand_promotion"]) == {"commit_sha", "reason", "actor", "commit_paths"}


@pytest.mark.parametrize(
    "finding_ids",
    [[], "reviewer:correctness:x", [""], [7], ["a"] * 51, ["x" * 301], None],
)
def test_malformed_finding_ids_are_refused_before_any_read(finding_ids: object) -> None:
    refusal = process_launcher_acceptance.hand_promotion_payload_refusal(
        {"commit_sha": "a" * 40, "reason": REASON, "finding_ids": finding_ids}, None
    )

    assert refusal == "hand_promotion_invalid:finding_ids"


def test_well_formed_finding_ids_pass_the_payload_check() -> None:
    assert "finding_ids" in process_launcher_acceptance.HAND_PROMOTION_KEYS
    assert (
        process_launcher_acceptance.hand_promotion_payload_refusal(
            {"commit_sha": "a" * 40, "reason": REASON, "finding_ids": [FINDING_ID]}, None
        )
        == ""
    )
    assert (
        process_launcher_acceptance.hand_promotion_payload_refusal(
            {"commit_sha": "a" * 40, "reason": REASON}, None
        )
        == ""
    )


def test_policy_is_the_corrections_one_definition() -> None:
    findings = {
        FINDING_ID: {
            "lens": quality_evidence.LENS_CORRECTNESS,
            "severity": "critical",
            "reviewer_request_id": "r",
            "carried": False,
        }
    }
    refusal, implicit = process_launcher_accept_review._correctable_finding_refusal(
        FINDING_ID, findings, {FINDING_ID: 1}, {}, confirm_high_risk=True
    )
    assert refusal.startswith("finding_blocking_severity:") and implicit is False
