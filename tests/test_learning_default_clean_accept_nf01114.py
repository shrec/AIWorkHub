"""NF-2026-01114: a CLEAN accept that names neither a lesson nor a reason defaults one disposition.

Clean means no manager correction, no reviewer finding of any severity among
the verified reports and no rework predecessor. Anything else, every reject and
every explicit lesson or reason behaves exactly as the manager supplied it.
"""

from __future__ import annotations

from typing import Any

import pytest

from test_learning_disposition_wiring_nf01672 import (  # noqa: F401 -- ``decisions`` is a fixture
    LESSON,
    REASON,
    REQUEST_ID,
    SESSION_ID,
    TASK_ID,
    _assert_nothing_recorded,
    _rows,
    _stored,
    decisions,
)
from aiworkhub import core, learning_commit_store, process_launcher, server
from aiworkhub import process_launcher_accept_review as accept_review_module

KEY = accept_review_module.LEARNING_CLEAN_ACCEPT_KEY
PROVENANCE = accept_review_module.LEARNING_DEFAULT_CLEAN_ACCEPT_PROVENANCE
DEFAULTED_ACTOR = f"{PROVENANCE}:{SESSION_ID}"


class _Engine:
    """The accept engine of the wiring harness, reporting a chosen clean-accept fact."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.fact: Any = True

    def accept_review(self, request_id: str, task_id: str, **kwargs: Any) -> dict[str, Any]:
        result = self.inner.accept_review(request_id, task_id, **kwargs)
        if result.get("ok") and self.fact is not _ABSENT:
            result[KEY] = self.fact
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


_ABSENT = object()


@pytest.fixture
def engine(decisions, monkeypatch) -> _Engine:  # noqa: F811 -- the imported fixture
    wrapped = _Engine(decisions)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: wrapped)
    return wrapped


def _accept(**learning: Any) -> dict[str, Any]:
    return server.aiworkhub_agent_accept_review(
        request_id=REQUEST_ID, task_id=TASK_ID, **learning
    )


# --------------------------------------------------------------------------- #
# The default: a clean accept with neither argument records one disposition.
# --------------------------------------------------------------------------- #


def test_a_clean_accept_with_neither_argument_records_the_defaulted_disposition(engine):
    root = engine.inner.root

    receipt = _accept()

    assert receipt["ok"] is True, receipt
    recorded = receipt["learning_disposition"]
    assert recorded["ok"] is True, recorded
    assert recorded["disposition"] == "no_new_lesson"
    assert recorded["reason"] == "no_generalizable_cause"
    assert recorded["provenance"] == "defaulted_clean_accept"
    assert recorded["recorded_by"] == DEFAULTED_ACTOR
    assert (recorded["task_id"], recorded["request_id"]) == (TASK_ID, REQUEST_ID)
    assert recorded["idempotent"] is False
    assert "learning_commit" not in receipt
    assert receipt["learning_commit_owed"]["owed"] is True
    stored = _stored(root)
    assert (stored["disposition"], stored["reason"]) == (
        "no_new_lesson",
        "no_generalizable_cause",
    )
    assert stored["recorded_by"] == DEFAULTED_ACTOR
    assert _rows(root, "learning_commits") == []
    measured = learning_commit_store.coverage(root)
    assert measured["cards_with_disposition"] == 1
    assert measured["cards_with_lesson"] == 0


@pytest.mark.parametrize(
    "learning",
    [
        pytest.param({"lesson_candidate": ""}, id="empty-lesson"),
        pytest.param({"lesson_candidate": "  "}, id="blank-lesson"),
        pytest.param({"no_new_lesson_reason": ""}, id="empty-reason"),
        pytest.param({"no_new_lesson_reason": "  "}, id="blank-reason"),
        pytest.param({"extra_evidence_ids": ["file:x"]}, id="evidence-only"),
    ],
)
def test_blank_learning_arguments_count_as_not_supplied(engine, learning):
    receipt = _accept(**learning)

    assert receipt["learning_disposition"]["provenance"] == PROVENANCE
    assert _stored(engine.inner.root)["reason"] == "no_generalizable_cause"


def test_replaying_a_defaulted_accept_is_idempotent(engine):
    first = _accept()
    second = _accept()

    assert first["learning_disposition"]["idempotent"] is False
    assert second["learning_disposition"]["idempotent"] is True
    assert len(_rows(engine.inner.root, "learning_dispositions")) == 1


def test_a_defaulted_closeout_that_cannot_run_never_undoes_the_accept(engine, monkeypatch):
    monkeypatch.setattr(core, "writes_allowed", lambda: False)

    receipt = _accept()

    assert receipt["ok"] is True, receipt
    assert receipt["learning_disposition"]["ok"] is False
    assert receipt["learning_disposition"]["error"] == "write_gate_closed"
    assert receipt["learning_commit_owed"]["owed"] is True
    _assert_nothing_recorded(engine.inner.root)


# --------------------------------------------------------------------------- #
# Not clean (or not reported clean): nothing is recorded, exactly as before.
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "fact",
    [
        pytest.param(False, id="reported-not-clean"),
        pytest.param(None, id="none"),
        pytest.param(1, id="truthy-int"),
        pytest.param("true", id="truthy-string"),
        pytest.param(_ABSENT, id="engine-reported-nothing"),
    ],
)
def test_an_accept_not_reported_clean_records_nothing_and_returns_no_disposition(
    engine, fact
):
    engine.fact = fact

    receipt = _accept()

    assert receipt["ok"] is True, receipt
    assert "learning_disposition" not in receipt and "learning_commit" not in receipt
    assert receipt["learning_commit_owed"]["owed"] is True
    _assert_nothing_recorded(engine.inner.root)


def test_a_refused_accept_records_nothing_even_when_clean(engine):
    engine.inner.accept_ok = False

    reply = _accept()

    assert reply["ok"] is False
    _assert_nothing_recorded(engine.inner.root)


@pytest.mark.parametrize("fact", [True, False, _ABSENT])
def test_a_reject_is_never_defaulted(decisions, monkeypatch, fact):
    def rejected(**kwargs: Any) -> dict[str, Any]:
        result = decisions.reject_review(**kwargs)
        return result if fact is _ABSENT else {**result, KEY: fact}

    monkeypatch.setattr(core, "reject_review", rejected)

    receipt = server.aiworkhub_task_reject_review(task_id=TASK_ID, reason=REASON)

    assert receipt["ok"] is True, receipt
    assert "learning_disposition" not in receipt and "learning_commit" not in receipt
    _assert_nothing_recorded(decisions.root)


# --------------------------------------------------------------------------- #
# An explicit lesson or reason always wins over the default.
# --------------------------------------------------------------------------- #


def test_an_explicit_reason_wins_over_the_default(engine):
    receipt = _accept(no_new_lesson_reason="mechanical_change_only")

    recorded = receipt["learning_disposition"]
    assert recorded["reason"] == "mechanical_change_only"
    assert recorded["recorded_by"] == SESSION_ID
    assert "provenance" not in recorded
    stored = _stored(engine.inner.root)
    assert (stored["reason"], stored["recorded_by"]) == ("mechanical_change_only", SESSION_ID)


def test_an_explicit_reason_that_is_the_default_token_is_not_marked_defaulted(engine):
    receipt = _accept(no_new_lesson_reason="no_generalizable_cause")

    recorded = receipt["learning_disposition"]
    assert recorded["reason"] == "no_generalizable_cause"
    assert recorded["recorded_by"] == SESSION_ID
    assert "provenance" not in recorded


def test_an_explicit_lesson_wins_over_the_default(engine):
    receipt = _accept(lesson_candidate=LESSON)

    assert receipt["learning_commit"]["ok"] is True, receipt["learning_commit"]
    assert "learning_disposition" not in receipt
    stored = _stored(engine.inner.root)
    assert stored["disposition"] == "lesson_committed"
    assert stored["recorded_by"] == SESSION_ID
    assert len(_rows(engine.inner.root, "learning_dispositions")) == 1


# --------------------------------------------------------------------------- #
# The predicate behind the receipt's fact, judged fail-closed.
# --------------------------------------------------------------------------- #

REWORKED = {"rework_predecessor": {"request_id": "request-before-0001"}}


def _clean(**overrides: Any) -> bool:
    arguments: dict[str, Any] = {
        "card": {"task_id": TASK_ID},
        "correction_record": None,
        "reviewer_reports": [{"findings": []}],
    }
    arguments.update(overrides)
    return accept_review_module.is_clean_accept_for_learning(**arguments)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="empty-findings"),
        pytest.param({"reviewer_reports": []}, id="no-reviewers"),
        pytest.param({"reviewer_reports": ({"findings": ()},)}, id="tuples"),
        pytest.param({"card": {"rework_predecessor": None}}, id="null-predecessor"),
        pytest.param({"card": {"rework_predecessor": {}}}, id="empty-predecessor"),
    ],
)
def test_the_predicate_accepts_a_clean_accept(overrides):
    assert _clean(**overrides) is True


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"correction_record": {"patch_sha256": "abc"}}, id="correction"),
        pytest.param({"correction_record": {}}, id="empty-correction-record"),
        pytest.param({"card": {**REWORKED}}, id="rework-predecessor"),
        pytest.param(
            {"reviewer_reports": [{"findings": [{"severity": "high"}]}]}, id="high-finding"
        ),
        pytest.param(
            {"reviewer_reports": [{"findings": [{"severity": "info"}]}]}, id="info-finding"
        ),
        pytest.param(
            {"reviewer_reports": [{"findings": []}, {"findings": [{"id": "x"}]}]},
            id="finding-in-second-report",
        ),
        pytest.param({"reviewer_reports": ["report"]}, id="report-not-a-mapping"),
        pytest.param({"reviewer_reports": [{"findings": "none"}]}, id="findings-not-a-list"),
        pytest.param({"reviewer_reports": [{}]}, id="report-without-findings-key"),
        pytest.param({"reviewer_reports": [{"findings": None}]}, id="null-findings"),
        pytest.param({"reviewer_reports": None}, id="reports-unreadable"),
        pytest.param({"reviewer_reports": {"findings": []}}, id="reports-not-a-list"),
        pytest.param({"card": None}, id="no-card"),
        pytest.param({"card": "card"}, id="card-not-a-mapping"),
    ],
)
def test_the_predicate_refuses_anything_not_provably_clean(overrides):
    assert _clean(**overrides) is False
