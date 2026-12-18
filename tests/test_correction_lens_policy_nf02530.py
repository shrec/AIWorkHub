"""NF-2026-02530: one lens/severity policy table decides which confirmed
finding a ``manager_correction`` may lift.

``quality_evidence.MANAGER_CORRECTABLE_LENS_SEVERITIES`` is that table:
correctness low/medium/high; security low/medium, and high only with
``confirm_high_risk``; code_quality low/medium; critical and every other lens
never. ``validate_manager_correction`` is its only enforcer, every refusal
names lens, severity and the policy, ``preview_manager_correction`` receives
the caller's ``confirm_high_risk``, and both the accept_review docstring and
the review packet's ``decision`` render the same table.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import completion_inbox, process_launcher, review_orchestrator, server  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402

REVIEWER_REQUEST_ID = "review-req-1"
POLICY = qe.MANAGER_CORRECTABLE_LENS_SEVERITIES_ID
_PATH = "src/widget.py"
_PATCH = (
    f"--- a/{_PATH}\n"
    f"+++ b/{_PATH}\n"
    "@@ -1,1 +1,1 @@\n"
    "-value = 1\n"
    "+value = 2\n"
)
_UNSET = object()


def _finding_id(lens: str, raw_id: str = "finding-1") -> str:
    return f"reviewer:{lens}:{raw_id}"


def _reviewer_row(lens: str, finding: dict) -> dict:
    return {
        "task_id": "QUALITY_REVIEW_TARGET",
        "request_id": REVIEWER_REQUEST_ID,
        "lens": lens,
        "state": "accepted",
        "usable": True,
        "receipt": {"report": {"lens": lens, "findings": [finding]}},
    }


def _confirmed_row(finding_id: str) -> dict:
    return {
        "finding_id": finding_id,
        "reviewer_request_id": REVIEWER_REQUEST_ID,
        "disposition": "confirmed",
        "receipt_sha256": "f" * 64,
    }


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    target = workspace / _PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"value = 1\n")
    return workspace


def _validate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lens: str,
    severity: str,
    confirm_high_risk: Any = _UNSET,
    confirmed: bool = True,
    raw_id: str = "finding-1",
) -> tuple[dict | None, dict, str]:
    """Run the REAL validator on one finding at ``lens``/``severity``."""
    workspace = _workspace(tmp_path)
    monkeypatch.setattr(
        accept_review, "_verified_manager_identity", lambda *_a, **_k: ("manager", "")
    )
    finding_id = _finding_id(lens, raw_id)
    extra = {} if confirm_high_risk is _UNSET else {"confirm_high_risk": confirm_high_risk}
    return accept_review.validate_manager_correction(
        SimpleNamespace(repo=tmp_path),
        {"patch": _PATCH, "finding_ids": [finding_id], "reason": "manager fix"},
        card={"allowed_writes": [_PATH]},
        workspace=SimpleNamespace(path=workspace),
        changed=[_PATH],
        reviewers=[
            _reviewer_row(
                lens, {"id": raw_id, "severity": severity, "disposition": "defect"}
            )
        ],
        reviewer_request_ids=[REVIEWER_REQUEST_ID],
        finding_dispositions=[_confirmed_row(finding_id)] if confirmed else [],
        core=None,
        path_cls=Path,
        **extra,
    )


def _refusal(lens: str, severity: str, requires: str = "", raw_id: str = "finding-1") -> str:
    reason = (
        f"finding_lens_not_correctable:{_finding_id(lens, raw_id)}"
        f":lens={lens}:severity={severity}:policy={POLICY}"
    )
    return reason + (f":requires={requires}" if requires else "")


# --------------------------------------------------------------------------
# the table
# --------------------------------------------------------------------------
def test_the_policy_table_states_exactly_the_contracted_pairs() -> None:
    table = {
        lens: dict(severities)
        for lens, severities in qe.MANAGER_CORRECTABLE_LENS_SEVERITIES.items()
    }
    assert table == {
        qe.LENS_CORRECTNESS: {
            qe.SEVERITY_LOW: qe.CORRECTION_REQUIRES_NOTHING,
            qe.SEVERITY_MEDIUM: qe.CORRECTION_REQUIRES_NOTHING,
            qe.SEVERITY_HIGH: qe.CORRECTION_REQUIRES_NOTHING,
        },
        qe.LENS_SECURITY: {
            qe.SEVERITY_LOW: qe.CORRECTION_REQUIRES_NOTHING,
            qe.SEVERITY_MEDIUM: qe.CORRECTION_REQUIRES_NOTHING,
            qe.SEVERITY_HIGH: qe.CORRECTION_REQUIRES_CONFIRM_HIGH_RISK,
        },
        qe.LENS_CODE_QUALITY: {
            qe.SEVERITY_LOW: qe.CORRECTION_REQUIRES_NOTHING,
            qe.SEVERITY_MEDIUM: qe.CORRECTION_REQUIRES_NOTHING,
        },
    }
    assert qe.CORRECTION_REQUIRES_CONFIRM_HIGH_RISK == "confirm_high_risk"
    for severities in qe.MANAGER_CORRECTABLE_LENS_SEVERITIES.values():
        assert not set(severities) & qe.NON_DISMISSABLE_SEVERITIES


def test_the_policy_table_is_immutable() -> None:
    with pytest.raises(TypeError):
        qe.MANAGER_CORRECTABLE_LENS_SEVERITIES["bogus"] = {}  # type: ignore[index]
    with pytest.raises(TypeError):
        qe.MANAGER_CORRECTABLE_LENS_SEVERITIES[qe.LENS_CODE_QUALITY][  # type: ignore[index]
            qe.SEVERITY_HIGH
        ] = ""


# --------------------------------------------------------------------------
# validate_manager_correction: admitted pairs
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("lens", "severity", "confirm"),
    [
        (qe.LENS_CORRECTNESS, qe.SEVERITY_LOW, _UNSET),
        (qe.LENS_CORRECTNESS, qe.SEVERITY_MEDIUM, _UNSET),
        (qe.LENS_CORRECTNESS, qe.SEVERITY_HIGH, _UNSET),
        (qe.LENS_SECURITY, qe.SEVERITY_LOW, _UNSET),
        (qe.LENS_SECURITY, qe.SEVERITY_MEDIUM, _UNSET),
        (qe.LENS_SECURITY, qe.SEVERITY_HIGH, True),
        (qe.LENS_CODE_QUALITY, qe.SEVERITY_LOW, _UNSET),
        (qe.LENS_CODE_QUALITY, qe.SEVERITY_MEDIUM, _UNSET),
    ],
)
def test_a_policy_pair_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lens: str, severity: str, confirm: Any
) -> None:
    record, corrected, reason = _validate(
        tmp_path, monkeypatch, lens=lens, severity=severity, confirm_high_risk=confirm
    )

    assert reason == ""
    assert record is not None
    assert record["finding_ids"] == [_finding_id(lens)]
    assert corrected == {_PATH: "value = 2\n"}


def test_confirmed_low_code_quality_finding_is_bound_as_corrected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, _corrected, reason = _validate(
        tmp_path, monkeypatch, lens=qe.LENS_CODE_QUALITY, severity=qe.SEVERITY_LOW
    )
    assert reason == "" and record is not None

    captured: list[list[dict]] = []

    class _Orchestrator:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def record_accept_system_dispositions(self, **kwargs: Any) -> dict:
            captured.append(list(kwargs["findings"]))
            return {"ok": True}

    monkeypatch.setattr(
        review_orchestrator, "canonical_review_db", lambda _m: tmp_path / "review.db"
    )
    monkeypatch.setattr(review_orchestrator, "ReviewOrchestrator", _Orchestrator)
    monkeypatch.setattr(
        accept_review, "_disposition_candidate_sha256", lambda *_a, **_k: "c" * 64
    )
    result = accept_review.record_accept_finding_dispositions(
        SimpleNamespace(repo=tmp_path),
        task_id="TARGET",
        request_id="target-request",
        card={},
        reviewer_ids=[REVIEWER_REQUEST_ID],
        reviewer_reports=[
            {
                "lens": qe.LENS_CODE_QUALITY,
                "findings": [
                    {"id": "finding-1", "severity": qe.SEVERITY_LOW, "disposition": "defect"}
                ],
            }
        ],
        reviewer_tasks=[("QUALITY_REVIEW_TARGET", None, True)],
        receipt_sha256_by_reviewer={REVIEWER_REQUEST_ID: "e" * 64},
        correction_record=record,
        accepted_outcome_receipt={"receipt_id": "sha256:" + "a" * 64},
    )

    assert result == {"ok": True}
    assert [(row["finding_id"], row["corrected"]) for row in captured[0]] == [
        (_finding_id(qe.LENS_CODE_QUALITY), True)
    ]


# --------------------------------------------------------------------------
# validate_manager_correction: refusals
# --------------------------------------------------------------------------
def test_confirmed_high_code_quality_finding_is_refused_naming_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for confirm in (_UNSET, True):
        assert _validate(
            tmp_path,
            monkeypatch,
            lens=qe.LENS_CODE_QUALITY,
            severity=qe.SEVERITY_HIGH,
            confirm_high_risk=confirm,
        ) == (None, {}, _refusal(qe.LENS_CODE_QUALITY, qe.SEVERITY_HIGH))


@pytest.mark.parametrize("confirm", [_UNSET, False, 1, "true"])
def test_high_security_without_confirm_high_risk_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirm: Any
) -> None:
    assert _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_SECURITY,
        severity=qe.SEVERITY_HIGH,
        confirm_high_risk=confirm,
    ) == (
        None,
        {},
        _refusal(qe.LENS_SECURITY, qe.SEVERITY_HIGH, requires="confirm_high_risk"),
    )


@pytest.mark.parametrize(
    "lens", [qe.LENS_CORRECTNESS, qe.LENS_SECURITY, qe.LENS_CODE_QUALITY, "bogus"]
)
def test_critical_keeps_finding_blocking_severity_even_when_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lens: str
) -> None:
    assert _validate(
        tmp_path,
        monkeypatch,
        lens=lens,
        severity=qe.SEVERITY_CRITICAL,
        confirm_high_risk=True,
    ) == (None, {}, f"finding_blocking_severity:{_finding_id(lens)}")


@pytest.mark.parametrize(
    "lens",
    [qe.LENS_DOES_IT_RUN, qe.LENS_TEST_ADEQUACY, qe.LENS_REQUIREMENTS_SCOPE, "bogus"],
)
def test_a_lens_outside_the_table_is_never_correctable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lens: str
) -> None:
    assert _validate(
        tmp_path, monkeypatch, lens=lens, severity=qe.SEVERITY_LOW, confirm_high_risk=True
    ) == (None, {}, _refusal(lens, qe.SEVERITY_LOW))


@pytest.mark.parametrize("severity", ["", "urgent", "HIGH"])
def test_an_unknown_severity_is_never_correctable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, severity: str
) -> None:
    assert _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_CORRECTNESS,
        severity=severity,
        confirm_high_risk=True,
    ) == (None, {}, _refusal(qe.LENS_CORRECTNESS, severity))


def test_an_undisposed_correctable_finding_is_implicitly_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, corrected, reason = _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_CODE_QUALITY,
        severity=qe.SEVERITY_LOW,
        confirmed=False,
    )

    assert reason == "" and record is not None
    assert record["implicitly_confirmed_finding_ids"] == [_finding_id(qe.LENS_CODE_QUALITY)]
    assert corrected == {_PATH: "value = 2\n"}


def test_an_undisposed_finding_outside_the_policy_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_SECURITY,
        severity=qe.SEVERITY_HIGH,
        confirmed=False,
    ) == (
        None,
        {},
        _refusal(qe.LENS_SECURITY, qe.SEVERITY_HIGH, requires="confirm_high_risk"),
    )
    assert _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_CORRECTNESS,
        severity=qe.SEVERITY_CRITICAL,
        confirmed=False,
    ) == (None, {}, f"finding_blocking_severity:{_finding_id(qe.LENS_CORRECTNESS)}")


def test_a_long_finding_id_never_truncates_the_policy_out_of_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_id = "x" * 180
    _record, _corrected, reason = _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_SECURITY,
        severity=qe.SEVERITY_HIGH,
        raw_id=raw_id,
    )

    assert len(reason) <= 200
    assert reason.startswith("finding_lens_not_correctable:reviewer:security:x")
    assert reason.endswith(
        f":lens=security:severity=high:policy={POLICY}:requires=confirm_high_risk"
    )


def test_validate_reads_only_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        qe,
        "MANAGER_CORRECTABLE_LENS_SEVERITIES",
        MappingProxyType(
            {qe.LENS_DOES_IT_RUN: MappingProxyType({qe.SEVERITY_LOW: ""})}
        ),
    )

    assert _validate(
        tmp_path, monkeypatch, lens=qe.LENS_CODE_QUALITY, severity=qe.SEVERITY_LOW
    ) == (None, {}, _refusal(qe.LENS_CODE_QUALITY, qe.SEVERITY_LOW))
    record, _corrected, reason = _validate(
        tmp_path, monkeypatch, lens=qe.LENS_DOES_IT_RUN, severity=qe.SEVERITY_LOW
    )
    assert reason == "" and record is not None


def test_an_unknown_requirement_value_is_never_satisfied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        qe,
        "MANAGER_CORRECTABLE_LENS_SEVERITIES",
        MappingProxyType(
            {qe.LENS_CORRECTNESS: MappingProxyType({qe.SEVERITY_LOW: "owner_signoff"})}
        ),
    )

    assert _validate(
        tmp_path,
        monkeypatch,
        lens=qe.LENS_CORRECTNESS,
        severity=qe.SEVERITY_LOW,
        confirm_high_risk=True,
    ) == (
        None,
        {},
        _refusal(qe.LENS_CORRECTNESS, qe.SEVERITY_LOW, requires="owner_signoff"),
    )


# --------------------------------------------------------------------------
# preview_manager_correction receives confirm_high_risk from its caller
# --------------------------------------------------------------------------
def _preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[dict, dict | None]:
    workspace = _workspace(tmp_path)
    monkeypatch.setattr(
        process_launcher,
        "WorkerWorkspace",
        SimpleNamespace(
            from_metadata=lambda _meta: SimpleNamespace(
                repo=tmp_path, request_id="R-1", path=workspace
            )
        ),
    )
    monkeypatch.setattr(
        accept_review, "_verified_manager_identity", lambda *_a, **_k: ("manager", "")
    )
    finding_id = _finding_id(qe.LENS_SECURITY)
    return accept_review.preview_manager_correction(
        SimpleNamespace(repo=tmp_path),
        {"patch": _PATCH, "finding_ids": [finding_id], "reason": "manager fix"},
        card={"allowed_writes": [_PATH]},
        request_id="R-1",
        evidence={"workspace": {}},
        changed=[_PATH],
        reviewers=[
            _reviewer_row(
                qe.LENS_SECURITY,
                {"id": "finding-1", "severity": qe.SEVERITY_HIGH, "disposition": "defect"},
            )
        ],
        reviewer_request_ids=[REVIEWER_REQUEST_ID],
        finding_dispositions=[_confirmed_row(finding_id)],
        **kwargs,
    )


def test_preview_hands_confirm_high_risk_to_the_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def _recorder(*_a: Any, **kwargs: Any) -> tuple[None, dict, str]:
        seen.append(kwargs.get("confirm_high_risk"))
        return None, {}, "recorded"

    monkeypatch.setattr(accept_review, "validate_manager_correction", _recorder)
    _preview(tmp_path, monkeypatch)
    _preview(tmp_path, monkeypatch, confirm_high_risk=True)

    assert seen == [False, True]


def test_preview_refuses_and_admits_high_security_exactly_as_accept_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused, refused_record = _preview(tmp_path, monkeypatch)
    expected = _refusal(qe.LENS_SECURITY, qe.SEVERITY_HIGH, requires="confirm_high_risk")
    assert refused_record is None
    assert refused["ok"] is False
    assert refused["reason"] == expected
    assert refused["error"] == accept_review.manager_correction_refusal_error(expected)

    admitted, admitted_record = _preview(tmp_path, monkeypatch, confirm_high_risk=True)
    assert admitted["ok"] is True, admitted
    assert admitted_record is not None
    assert admitted_record["finding_ids"] == [_finding_id(qe.LENS_SECURITY)]


# --------------------------------------------------------------------------
# the policy is rendered, not restated: docstring and review_packet.decision
# --------------------------------------------------------------------------
def test_policy_text_and_rows_are_rendered_from_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = qe.manager_correction_policy_rows()
    assert rows == [
        {
            "lens": lens,
            "severities": list(severities),
            "requires": {
                severity: requirement
                for severity, requirement in severities.items()
                if requirement
            },
        }
        for lens, severities in qe.MANAGER_CORRECTABLE_LENS_SEVERITIES.items()
    ]
    text = qe.manager_correction_policy_text()
    assert "security: low, medium, high (only with confirm_high_risk=true)" in text
    assert "code_quality: low, medium" in text
    assert POLICY in text

    monkeypatch.setattr(
        qe,
        "MANAGER_CORRECTABLE_LENS_SEVERITIES",
        MappingProxyType({"bogus_lens": MappingProxyType({qe.SEVERITY_LOW: ""})}),
    )
    assert qe.manager_correction_policy_rows() == [
        {"lens": "bogus_lens", "severities": [qe.SEVERITY_LOW], "requires": {}}
    ]
    assert qe.manager_correction_policy_text().startswith("bogus_lens: low;")


def test_accept_review_docstring_states_the_rendered_policy() -> None:
    doc = server.aiworkhub_agent_accept_review.__doc__ or ""

    assert "@@MANAGER_CORRECTION_LENS_POLICY@@" not in doc
    assert qe.manager_correction_policy_text() in doc
    assert "finding_lens_not_correctable" in doc


def test_review_packet_decision_states_the_rendered_policy() -> None:
    # The decision NAMES the policy (its rows live in the accept_review
    # docstring and every refusal), and only when the packet carries findings,
    # so a findings-free packet stays byte-identical within its bound.
    finding = {"id": "F-1", "lenses": [qe.LENS_CODE_QUALITY], "severity": qe.SEVERITY_LOW}
    with_findings = {
        "request_id": "R-1", "task_id": "T-1", "review": {"findings": [finding]},
    }
    decision = completion_inbox._packet_decision(with_findings, {})
    assert decision["dispose_calls"]
    assert decision["manager_correction_policy"] == POLICY
    assert isinstance(decision["manager_correction_policy"], str)

    for without in (
        {"request_id": "R-1", "task_id": "T-1"},
        {"request_id": "R-1", "task_id": "T-1", "review": {"findings": []}},
    ):
        decision = completion_inbox._packet_decision(without, {})
        assert decision["dispose_calls"] == []
        assert "manager_correction_policy" not in decision


def test_the_policy_id_fits_the_small_packet_bound() -> None:
    # The never-dropped decision carries the id in every findings-bearing
    # packet; the 38-row/5500-byte fixture (NF-2026-02386) had 53 bytes of
    # slack and the key costs 31 + len(id), so a longer id breaks that bound.
    assert POLICY and len(POLICY) <= 22
