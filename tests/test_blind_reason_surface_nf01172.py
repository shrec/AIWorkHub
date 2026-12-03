"""NF-2026-01172: a blind lens names WHY, and each per_lens row keeps its own state.

Hosted GeoAI report: a required lens ended ``reviewer_could_not_inspect`` with no
stated reason, and after a second reviewer arrived the unchanged blind haiku
report's per_lens row showed ``state=accepted``. The shape reproduced here:

* R1 (claude-haiku-5-5) copied the packet's candidate hashes into
  ``inspected_files``, filed 0 findings and 0 observations with non-zero usage,
  while the hub measured ``overlay_unreachable`` for its request;
* the blocker must carry the classifier's reasons and the reason_detail
  ``inspected_files_listed_without_measured_read``;
* a sighted R2 for the same lens clears the lens blocker (the lens rule is
  unchanged), R2's row is usable, and R1's row still says could_not_inspect
  with its blind_reasons.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as plar
from aiworkhub import quality_evidence as qe
from aiworkhub import reviewer_hub_inspection as rhi

LENS = qe.LENS_CORRECTNESS
HASHES = {"src/geo/tiles.py": "a" * 64, "src/geo/raster.py": "b" * 64}
OVERLAY_REASON = (
    f"{qe.REVIEWER_BLIND_COULD_NOT_INSPECT}:{qe.BLIND_BRANCH_OVERLAY_UNREACHABLE}"
)
DETAIL = "inspected_files_listed_without_measured_read"


def _report(*, provider: str, model: str, inspected: bool = True) -> dict[str, Any]:
    report: dict[str, Any] = {
        "lens": LENS,
        "provider": provider,
        "model": model,
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [],
        "usage": {"usage_observed": True, "input_tokens": 18234, "output_tokens": 412},
    }
    if inspected:
        report[qe.REVIEWER_INSPECTED_FILES_KEY] = [
            {"path": path, "sha256": digest} for path, digest in HASHES.items()
        ]
    return report


def _row(
    request_id: str,
    report: dict[str, Any],
    *,
    state: str = "review_ready",
    usable: bool = True,
    overlay_unreachable: bool = False,
) -> dict[str, Any]:
    return {
        "lens": LENS,
        "task_id": f"QUALITY_REVIEW_{request_id}",
        "request_id": request_id,
        "state": state,
        "usable": usable,
        "running": False,
        "receipt": {"report": dict(report)},
        **({"overlay_unreachable": True} if overlay_unreachable else {}),
    }


def _r1(**overrides: Any) -> dict[str, Any]:
    inspected = overrides.pop("inspected", True)
    return _row(
        "req-R1",
        _report(provider="claude_cli", model="claude-haiku-5-5", inspected=inspected),
        overlay_unreachable=True,
        **overrides,
    )


def _r2() -> dict[str, Any]:
    return _row("req-R2", _report(provider="codex_cli", model="gpt-5.5"))


def _verdict(
    tmp_path: Path, rows: list[dict[str, Any]], named: list[str] | None
) -> dict[str, Any]:
    return plar.accept_reviewer_verdict(
        SimpleNamespace(repo=tmp_path),
        task_id="GEOAI_TARGET",
        request_id="geoai-target-request",
        reviewers=rows,
        reviewer_request_ids=named,
        risk_profile={"required_reviewer_lenses": [LENS]},
        terminal_substatus="review_ready",
        candidate_changed_path_hashes=HASHES,
    )


def _could_not_inspect(verdict: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        blocker
        for blocker in verdict["blockers"]
        if blocker["kind"] == "reviewer_could_not_inspect"
    ]


def test_geoai_blind_lens_blocker_names_its_reasons_and_detail(tmp_path: Path) -> None:
    rows = [_r1(state="accepted")]
    verdict = _verdict(tmp_path, rows, ["req-R1"])

    (blocker,) = _could_not_inspect(verdict)
    assert blocker["error"] == f"reviewer_could_not_inspect:{LENS}"
    assert OVERLAY_REASON in blocker["reasons"]
    assert qe.REVIEWER_BLIND_COULD_NOT_INSPECT in blocker["reasons"]
    assert blocker["reason_detail"] == DETAIL
    # The reasons are the classifier's own tuple for this lens, computed with
    # the same inputs as the lens set -- no second blindness rule.
    reports, unreachable = rhi.blind_inputs(rows)
    expected = qe.blind_reviewer_lens_reasons(
        reports,
        overlay_unreachable_reviewers=unreachable,
        candidate_changed_path_hashes=HASHES,
    )
    assert blocker["reasons"] == list(expected[LENS])
    assert set(expected) == qe.blind_reviewer_lenses(
        reports,
        overlay_unreachable_reviewers=unreachable,
        candidate_changed_path_hashes=HASHES,
    )

    (row,) = verdict["per_lens"]
    assert row["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert row["usable"] is False
    assert OVERLAY_REASON in row["blind_reasons"]


def test_overlay_blind_without_matching_hashes_has_no_reason_detail(
    tmp_path: Path,
) -> None:
    verdict = _verdict(tmp_path, [_r1(inspected=False)], ["req-R1"])

    (blocker,) = _could_not_inspect(verdict)
    assert OVERLAY_REASON in blocker["reasons"]
    assert "reason_detail" not in blocker


def test_sighted_r2_clears_the_lens_but_r1_row_stays_blind(tmp_path: Path) -> None:
    verdict = _verdict(
        tmp_path, [_r1(state="accepted"), _r2()], ["req-R1", "req-R2"]
    )

    # The lens-level rule is unchanged: one sighted report clears the lens.
    assert _could_not_inspect(verdict) == []
    rows = {row["request_id"]: row for row in verdict["per_lens"]}
    assert rows["req-R2"]["usable"] is True
    assert rows["req-R2"]["state"] == "review_ready"
    assert "blind_reasons" not in rows["req-R2"]
    assert "missing_paths" not in rows["req-R2"]
    # R1's row is judged from R1's own report alone: never "accepted".
    assert rows["req-R1"]["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert rows["req-R1"]["usable"] is False
    assert OVERLAY_REASON in rows["req-R1"]["blind_reasons"]


@pytest.mark.parametrize("state", ["failed", "running"])
def test_non_usable_row_with_a_receipt_is_still_blind_checked(
    tmp_path: Path, state: str
) -> None:
    verdict = _verdict(
        tmp_path, [_r1(state=state, usable=False), _r2()], ["req-R2"]
    )

    assert _could_not_inspect(verdict) == []
    rows = {row["request_id"]: row for row in verdict["per_lens"]}
    assert rows["req-R1"]["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert rows["req-R1"]["usable"] is False
    assert OVERLAY_REASON in rows["req-R1"]["blind_reasons"]
    assert rows["req-R2"]["usable"] is True


def test_non_usable_sighted_row_keeps_its_own_state(tmp_path: Path) -> None:
    sighted = _row(
        "req-R3",
        _report(provider="codex_cli", model="gpt-5.5"),
        state="failed",
        usable=False,
    )
    verdict = _verdict(tmp_path, [sighted, _r2()], ["req-R2"])

    rows = {row["request_id"]: row for row in verdict["per_lens"]}
    assert rows["req-R3"]["state"] == "failed"
    assert rows["req-R3"]["usable"] is False
    assert "blind_reasons" not in rows["req-R3"]


def test_missing_paths_helper_shares_the_one_computation() -> None:
    rows = [_r1()]
    evidence = plar.blind_reviewer_lens_evidence(rows, None, HASHES, None)
    assert plar.blind_reviewer_lens_missing_paths(rows, None, HASHES, None) == {
        lens: entry["missing_paths"] for lens, entry in evidence.items()
    }
    assert set(evidence) == plar._blind_reviewer_lenses(
        rows, candidate_changed_path_hashes=HASHES
    )


# --- the real row path: a later attempt never lends its state to R1's report --


class _Launcher:
    """ProcessManager-shaped fake: one haiku reviewer task, two attempts."""

    def __init__(self, repo: Path, attempts: dict[str, dict[str, Any]]) -> None:
        self.repo = repo
        self._attempts = attempts

    def _latest_by_request(self) -> dict[str, dict[str, Any]]:
        return {request_id: dict(event) for request_id, event in self._attempts.items()}

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        return [dict(self._attempts[request_id])]


def test_row_state_comes_from_the_attempt_that_sealed_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = "QUALITY_REVIEW_HAIKU"
    receipt = {
        "target": {"task_id": "GEOAI_TARGET", "request_id": "geoai-target-request"},
        "reviewer": {"request_id": "req-R1a", "task_id": task_id},
        "report": _report(provider="claude_cli", model="claude-haiku-5-5"),
    }
    monkeypatch.setattr(
        plar,
        "bound_reviewer_rows",
        lambda *_args, **_kwargs: [
            {
                "task_id": task_id,
                "lens": LENS,
                "packet_sha256": "",
                "terminal_substatus": "review_ready",
                "receipt": receipt,
            }
        ],
    )
    # The hub measured ONLY the sealing request blind.
    monkeypatch.setattr(
        rhi, "overlay_unreachable", lambda _events, request_id: request_id == "req-R1a"
    )
    launcher = _Launcher(
        tmp_path,
        {
            "req-R1a": {
                "task_id": task_id,
                "state": "review_ready",
                "finished_at": "2026-12-01T00:00:00+00:00",
            },
            "req-R1b": {
                "task_id": task_id,
                "state": "accepted",
                "finished_at": "2026-12-02T00:00:00+00:00",
            },
        },
    )

    (row,) = plar.reviewer_evidence(launcher, "GEOAI_TARGET", "geoai-target-request")
    assert row["request_id"] == "req-R1a"
    assert row["state"] == "review_ready"
    assert row["overlay_unreachable"] is True

    verdict = _verdict(tmp_path, [row], ["req-R1a"])
    (blocker,) = _could_not_inspect(verdict)
    assert OVERLAY_REASON in blocker["reasons"]
    assert blocker["reason_detail"] == DETAIL
    (lens_row,) = verdict["per_lens"]
    assert lens_row["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert lens_row["usable"] is False
