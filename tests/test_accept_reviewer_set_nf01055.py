"""NF-2026-01055: accept folds exactly the reviewer set accept_preview cleared.

Measured on a hosted project (0.13.19): accept_preview was clear, then accept
refused after 19 minutes because the gate folded the reviewers manager_ready had
pinned instead of the verified reviewers the manager named through
``reviewer_request_ids``. Preview, the cheap fold and the accept verification
loop now select through ONE function, :func:`select_accept_reviewer_set`, and
every named reviewer is still verified, lens-bound and candidate-bound.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence as qe


def _row(
    request_id: str,
    lens: str,
    *,
    blind: bool = False,
    usable: bool = True,
    report_lens: str | None = None,
    packet: str = "",
    receipt_packet: str | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "report": {"lens": report_lens or lens, "findings": []},
    }
    if receipt_packet is not None or packet:
        receipt["packet_sha256"] = packet if receipt_packet is None else receipt_packet
    row: dict[str, Any] = {
        "task_id": f"QR-{request_id}", "lens": lens, "request_id": request_id,
        "state": "review_ready" if usable else "failed", "usable": usable,
        "receipt": receipt,
    }
    if packet:
        row["packet_sha256"] = packet
    if blind:
        row["overlay_unreachable"] = True
    return row


def _reviewers() -> list[dict[str, Any]]:
    # The first reporters manager_ready pinned (blind), plus the verified
    # reviewers the manager chose instead.
    return [
        _row("rq-pinned-c", "correctness", blind=True),
        _row("rq-pinned-s", "security", blind=True),
        _row("rq-named-c", "correctness"),
        _row("rq-named-s", "security"),
    ]


def _fold(reviewers: list[dict[str, Any]], ids: list[str] | None) -> dict[str, Any]:
    return par.fold_accept_blockers(
        reviewers=reviewers,
        reviewer_request_ids=ids,
        risk_profile=qe.resolve_risk_profile(qe.RISK_HIGH),
        terminal_substatus="review_ready",
        confirm_high_risk=True,
    )


def _reviewer_blockers(fold: dict[str, Any]) -> list[str]:
    return [
        row["error"] for row in fold["blockers"]
        if row["kind"] != "explicit_human_approval_missing"
    ]


def test_the_manager_named_set_is_the_set_that_is_folded() -> None:
    named = ["rq-named-c", "rq-named-s"]
    fold = _fold(_reviewers(), named)

    assert fold["reviewer_request_ids"] == named
    assert fold["reviewer_request_id_source"] == "manager_named"
    assert _reviewer_blockers(fold) == []
    selected = {row["request_id"] for row in fold["per_lens"] if row["selected"]}
    assert selected == set(named)


def test_the_pinned_set_still_refuses_when_it_is_the_one_named() -> None:
    fold = _fold(_reviewers(), ["rq-pinned-c", "rq-pinned-s"])
    assert _reviewer_blockers(fold) == [
        "reviewer_could_not_inspect:correctness",
        "reviewer_could_not_inspect:security",
    ]


def test_one_function_selects_for_preview_fold_correction_and_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    real = par.select_accept_reviewer_set

    def _spy(reviewers: Any, ids: Any) -> dict[str, Any]:
        calls.append(None if ids is None else list(ids))
        return real(reviewers, ids)

    monkeypatch.setattr(par, "select_accept_reviewer_set", _spy)
    named = ["rq-named-c", "rq-named-s"]
    fold = _fold(_reviewers(), named)
    rows, _unresolved, source = par._selected_reviewer_rows(_reviewers(), named)

    assert calls == [named, named]
    assert [row["request_id"] for row in rows] == named
    assert source == "manager_named"
    assert fold["reviewer_request_ids"] == real(_reviewers(), named)[
        "reviewer_request_ids"
    ]
    # accept_review verifies exactly the ids the fold selected -- not a second
    # rule that re-reads the raw parameter -- and preview folds the same rows.
    accept_source = inspect.getsource(par.accept_review)
    assert 'reviewer_ids = list(accept_fold["reviewer_request_ids"])' in accept_source
    assert "else list(reviewer_request_ids)" not in accept_source
    # NF-2026-01068: both preview and accept fold through the ONE verdict
    # helper, and that helper is what calls the fold.
    assert "accept_reviewer_verdict(" in inspect.getsource(par.accept_preview)
    assert "fold_accept_blockers(" in inspect.getsource(par.accept_reviewer_verdict)


def test_a_preview_clear_selection_is_accept_clear() -> None:
    named = ["rq-named-c", "rq-named-s"]
    preview = _fold(_reviewers(), named)
    accept = _fold(_reviewers(), list(preview["reviewer_request_ids"]))
    assert _reviewer_blockers(preview) == _reviewer_blockers(accept) == []
    assert accept["reviewer_request_ids"] == preview["reviewer_request_ids"]


def test_the_default_still_folds_every_usable_bound_reviewer() -> None:
    fold = _fold(_reviewers(), None)
    assert fold["reviewer_request_id_source"] == "server_bound_reviewer_children"
    assert sorted(fold["reviewer_request_ids"]) == sorted(
        row["request_id"] for row in _reviewers()
    )


def test_an_unverified_named_reviewer_is_still_refused() -> None:
    reviewers = [*_reviewers(), _row("rq-failed-s", "security", usable=False)]
    fold = _fold(reviewers, ["rq-named-c", "rq-failed-s"])
    errors = _reviewer_blockers(fold)
    assert "quality_reviewer_not_review_ready:rq-failed-s" in errors


def test_a_wrong_lens_named_reviewer_is_refused_and_is_no_evidence() -> None:
    reviewers = [
        *_reviewers(),
        _row("rq-wrong-s", "security", report_lens="correctness"),
    ]
    selection = par.select_accept_reviewer_set(reviewers, ["rq-named-c", "rq-wrong-s"])
    assert [row["request_id"] for row in selection["rows"]] == ["rq-named-c"]
    assert selection["refused"] == [
        {
            "request_id": "rq-wrong-s",
            "lens": "security",
            "reason": "quality_reviewer_lens_mismatch",
        }
    ]
    errors = _reviewer_blockers(_fold(reviewers, ["rq-named-c", "rq-wrong-s"]))
    assert "quality_reviewer_lens_mismatch:rq-wrong-s" in errors
    assert "required_reviewer_missing:security" in errors


def test_a_candidate_unbound_named_reviewer_is_refused() -> None:
    reviewers = [
        *_reviewers(),
        _row("rq-stale-s", "security", packet="1" * 64, receipt_packet="2" * 64),
    ]
    errors = _reviewer_blockers(_fold(reviewers, ["rq-named-c", "rq-stale-s"]))
    assert "quality_reviewer_candidate_unbound:rq-stale-s" in errors
    # A bound packet the receipt agrees with is admitted.
    bound = [*_reviewers(), _row("rq-bound-s", "security", packet="1" * 64)]
    assert _reviewer_blockers(_fold(bound, ["rq-named-c", "rq-bound-s"])) == []


def test_new_blocker_kinds_are_in_the_closed_set() -> None:
    assert "quality_reviewer_lens_mismatch" in par.ACCEPT_BLOCKER_KINDS
    assert "quality_reviewer_candidate_unbound" in par.ACCEPT_BLOCKER_KINDS
