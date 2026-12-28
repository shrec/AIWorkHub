"""A finished review survives one low finding it cannot bind (NF-2026-03191)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from aiworkhub import quality_reviewer
from aiworkhub.quality_reviewer import ReviewerEvidenceError

_BINDING = Path(__file__).with_name("test_reviewer_overbuild_binding_nf01867.py")
_SPEC = importlib.util.spec_from_file_location("_nf01867_helpers_03191", _BINDING)
assert _SPEC is not None and _SPEC.loader is not None
helpers = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(helpers)

PATH = helpers.PATH
OTHER = "src/unchanged.py"


def _low_duplicate(replacement: str = "no.such.Symbol") -> dict:
    return {
        "severity": "low",
        "category": "duplicate_existing_symbol",
        "summary": "Re-implements an existing helper",
        "evidence": f"Source Graph and diff show {PATH}:12",
        "replacement": replacement,
    }


def _low_surface(surface: str = "ConfigWrapper") -> dict:
    return {**helpers._overbuild(surface), "severity": "low"}


def _observation(**extra) -> dict:
    return {
        "severity": "low",
        "disposition": "observation",
        "summary": "Related code in an unchanged file",
        "evidence": f"{OTHER}:5 keeps the old shape",
        **extra,
    }


def _digest(findings: list[dict]) -> str:
    return quality_reviewer._canonical_digest({"findings": findings})


def _assert_stable(findings: list[dict]) -> None:
    again = helpers._normalize(findings)
    assert again == findings
    assert _digest(again) == _digest(findings)


@pytest.mark.parametrize(
    "finding, field, value",
    [
        (_low_duplicate(), "replacement", "no.such.Symbol"),
        (_low_surface(), "removable_surface", "ConfigWrapper"),
        (_low_surface("src/module.py:20-30"), "removable_surface", "src/module.py:20-30"),
    ],
)
def test_low_unbound_overbuild_is_recorded_as_observation(finding, field, value):
    result = helpers._normalize([finding])
    assert len(result) == 1
    row = result[0]
    assert row["disposition"] == "observation"
    assert row["category"] == "general"
    assert row["actionable"] is False
    assert row["severity"] == "low"
    assert "replacement" not in row and "removable_surface" not in row
    assert row["evidence_reference"]["path"] == PATH
    assert row["evidence_reference"]["line_start"] == 12
    assert row["evidence"].startswith(finding["evidence"])
    assert field in row["evidence"] and repr(value) in row["evidence"]
    assert "could not be bound" in row["evidence"]
    _assert_stable(result)


@pytest.mark.parametrize(
    "finding, reason",
    [
        (
            {**_low_duplicate(), "severity": "medium"},
            "review_finding_0_overbuild_replacement_unbound",
        ),
        (
            {**helpers._overbuild("ConfigWrapper"), "severity": "medium"},
            "review_finding_0_overbuild_removable_surface_unbound",
        ),
    ],
)
def test_medium_unbound_overbuild_is_still_refused(finding, reason):
    with pytest.raises(ReviewerEvidenceError) as caught:
        helpers._normalize([finding])
    assert str(caught.value).startswith(reason)


@pytest.mark.parametrize(
    "finding",
    [
        {**_low_surface(), "removable_surface": ""},
        {**_low_surface("src/module.py:12"), "replacement": "x"},
        {**_low_surface(), "disposition": "observation"},
        {**_low_surface(), "evidence": f"{PATH}:20 something"},
        {**_low_duplicate(""), "replacement": ""},
    ],
)
def test_other_low_overbuild_refusals_are_kept(finding):
    with pytest.raises(ReviewerEvidenceError) as caught:
        helpers._normalize([finding])
    assert "_overbuild_" in str(caught.value) or "evidence_reference" in str(
        caught.value
    ) or "exact_evidence" in str(caught.value)


@pytest.mark.parametrize(
    "extra",
    [
        {"path": OTHER, "line_start": 5, "line_end": 7},
        {"evidence_reference": {
            "kind": "source", "path": OTHER, "line_start": 5, "line_end": 7,
        }},
    ],
)
def test_non_defect_citing_unchanged_file_is_kept_without_reference(extra):
    result = helpers._normalize([_observation(**extra)])
    row = result[0]
    assert "evidence_reference" not in row
    assert row["evidence_level"] == "observation"
    assert row["actionable"] is False
    assert f"{OTHER}:5-7" in row["evidence"]
    _assert_stable(result)


def test_out_of_scope_note_stable_when_evidence_cites_a_permitted_path():
    finding = _observation(
        path=OTHER,
        line_start=5,
        evidence=f"{PATH}:12 differs from {OTHER}:5",
    )
    result = helpers._normalize([finding])
    assert "evidence_reference" not in result[0]
    assert f"{OTHER}:5" in result[0]["evidence"]
    _assert_stable(result)


def test_long_evidence_with_note_stays_bounded_and_stable():
    finding = _observation(path=OTHER, line_start=5, evidence="x " * 2500)
    result = helpers._normalize([finding])
    assert len(result[0]["evidence"]) <= quality_reviewer.MAX_TEXT_CHARS
    assert result[0]["evidence"].endswith(f"{OTHER}:5.")
    _assert_stable(result)


@pytest.mark.parametrize(
    "extra",
    [
        {"path": OTHER, "line_start": 5, "line_end": 7},
        {"evidence_reference": {
            "kind": "source", "path": OTHER, "line_start": 5, "line_end": 7,
        }},
    ],
)
def test_defect_citing_unchanged_file_is_still_refused(extra):
    finding = {**_observation(**extra), "disposition": "defect"}
    with pytest.raises(ReviewerEvidenceError) as caught:
        helpers._normalize([finding])
    assert str(caught.value) == "review_finding_0_path_out_of_scope"


def test_unbound_observations_never_count_as_defects():
    rows = helpers._normalize(
        [_low_duplicate(), _low_surface(), _observation(path=OTHER, line_start=5)]
    )
    assert len(rows) == 3
    assert [row["actionable"] for row in rows] == [False, False, False]
    assert sum(1 for row in rows if row["disposition"] == "defect") == 0


def test_unbound_ack_names_each_recorded_finding():
    rows = helpers._normalize(
        [_low_duplicate(), _low_surface(), _observation(path=OTHER, line_start=5)]
    )
    ack = quality_reviewer.unbound_ack(rows, [])
    assert ack == {
        "recorded_unbound": [
            {
                "index": 0,
                "reason": "overbuild_replacement_unbound",
                "note": "recorded_unbound_observation",
            },
            {
                "index": 1,
                "reason": "overbuild_removable_surface_unbound",
                "note": "recorded_unbound_observation",
            },
            {
                "index": 2,
                "reason": "path_out_of_scope",
                "note": "recorded_unbound_observation",
            },
        ]
    }
    dropped = [{"index": 3, "dropped": "x", "note": "dropped_unbound_overbuild"}]
    assert quality_reviewer.unbound_ack([], dropped) == {
        "dropped_unbound_overbuild": dropped
    }


def test_submit_seals_the_review_and_names_what_was_recorded_unbound(tmp_path):
    packet = helpers._packet()
    ctx = helpers._ctx(tmp_path, packet)
    reply = helpers._submit(ctx, packet, [_low_duplicate()])
    assert reply["ok"] is True, reply
    assert reply["finding_count"] == 1
    assert reply["recorded_unbound"] == [
        {
            "index": 0,
            "reason": "overbuild_replacement_unbound",
            "note": "recorded_unbound_observation",
        }
    ]
    assert "dropped_unbound_overbuild" not in reply
