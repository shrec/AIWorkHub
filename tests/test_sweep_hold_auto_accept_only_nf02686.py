"""NF-2026-02686: the post-accept sweep hold refuses only the auto-accept lane.

``accept_preview.blocked`` / ``blockers`` mean "refuses accept_review". The sweep
hold never refuses accept_review, so it is reported under ``auto_accept_hold``; the
auto-accept lane still refuses on it with the reason it always emitted.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    auto_accept_lane,
    completion_inbox,
)
from aiworkhub import post_accept_neighbour_sweep as sweep  # noqa: E402
from aiworkhub import process_launcher, quality_evidence  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402

HOLD_REASON = "post_accept_neighbour_sweep_red: cause=neighbour_tests_failed; failing=tests/t.py::t"
LANE_REASON = "accept_preview_blocked:post_accept_neighbour_sweep_hold"
HOLD = {"kind": sweep.HOLD_BLOCKER_KIND, "error": f"{sweep.HOLD_BLOCKER_KIND}:{HOLD_REASON}"}


def _packet() -> dict[str, Any]:
    """The clean low-risk packet of tests/test_auto_accept_lane_nf02103.py."""
    return {
        "ok": True,
        "risk": {"effective_tier": "low", "required_reviewer_lenses": ["correctness"]},
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {
                "present": True, "gated": True, "satisfied": True,
                "receipt_conformance_blocking": False,
            },
            "destructive_diff_checks": [{"check_id": "deleted_tests", "status": "passed"}],
        },
        "review": {
            "lenses": [{
                "lens": "correctness", "usable": True, "required": True, "selected": True,
                "finding_count": 0, "observation_count": 0,
            }],
            "findings": [],
            "observations": [],
            "refine_required": False,
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "truncation": {"dropped_sections": []},
        "diff": {"changed_path_count": 2},
        auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [],
    }


def test_lane_refuses_a_held_sweep_that_is_not_an_accept_blocker() -> None:
    packet = _packet()
    packet["accept_preview"]["auto_accept_hold"] = dict(HOLD)
    eligible, reasons = auto_accept_lane.eligibility(packet)
    assert eligible is False
    assert reasons == [LANE_REASON]
    assert reasons[0].split(":", 1)[0] in auto_accept_lane.ELIGIBILITY_REASONS


def test_lane_does_not_refuse_a_packet_without_the_hold() -> None:
    packet = _packet()
    packet["accept_preview"]["auto_accept_hold"] = None
    assert auto_accept_lane.eligibility(packet) == (True, [])
    assert auto_accept_lane.eligibility(_packet()) == (True, [])


def test_lane_refuses_a_malformed_hold() -> None:
    packet = _packet()
    packet["accept_preview"]["auto_accept_hold"] = "garbage"
    assert auto_accept_lane.eligibility(packet) == (
        False, ["accept_preview_blocked:auto_accept_hold"]
    )


def _inbox_card() -> dict[str, Any]:
    return {
        "task_id": "T-HOLD",
        "runner": "claude_worker_b1",
        "topic": "task_mcp",
        "status": "review",
        "risk_tier": "low",
        "claim_epoch": 1,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {
                    "request_id": "R-HOLD", "task_id": "T-HOLD",
                    "runner": "claude_worker_b1", "topic": "task_mcp",
                },
                "changed_paths": ["src/aiworkhub/service.py"],
                "validation": [],
            },
        },
    }


def test_packet_decision_does_not_list_the_hold_but_the_packet_keeps_it() -> None:
    preview = {
        "evaluated": True,
        "blocked": False,
        "blockers": [],
        "auto_accept_hold": {**HOLD, "detail": HOLD_REASON, "auto_accept_hold": {"held": True}},
        "reviewer_request_ids": [],
    }
    packet = completion_inbox.review_packet(
        "R-HOLD", card=_inbox_card(), task_id="T-HOLD", accept_preview=preview
    )
    assert packet["decision"]["blockers_after_dispositions"] == []
    assert packet["decision"]["blockers_after_dispositions_evaluated"] is True
    section = packet["accept_preview"]
    assert section["blocked"] is False and section["blockers"] == []
    assert section["auto_accept_hold"] == HOLD
    # Without a hold the section omits the key, so an unheld packet keeps its bytes.
    clear = completion_inbox.review_packet(
        "R-HOLD", card=_inbox_card(), task_id="T-HOLD",
        accept_preview={"evaluated": True, "blocked": False, "blockers": []},
    )
    assert "auto_accept_hold" not in clear["accept_preview"]


class _Manager:
    def __init__(self, repo: Path, card: dict[str, Any]) -> None:
        self.repo = repo
        self._card = card

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return self._card

    def _context_write_intent_snapshot(self, _request_id: str) -> dict[str, Any]:
        return {"ok": True, "counts": {"pending": 0}}


def _seam_preview(monkeypatch: pytest.MonkeyPatch, card: dict[str, Any]) -> None:
    """Stub only the collaborators that read the review ledger; the hold path is real.

    ``hold_state`` and ``accept_preview``'s own blocker assembly run unpatched: the
    stubs return the empty reviewer/disposition/gate evidence a clean candidate has.
    """
    module = accept_review
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _task: card)
    monkeypatch.setattr(module, "accept_in_flight", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "accept_reviewer_rows", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(module, "bound_finding_dispositions", lambda *_a, **_k: {})
    monkeypatch.setattr(module, "_disposition_candidate_sha256", lambda *_a, **_k: "")
    monkeypatch.setattr(module, "queued_reviewer_actions", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "accept_gate_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "module_size_ratchet_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "_base_ci_advisory", lambda _repo: {})
    monkeypatch.setattr(
        module, "accept_reviewer_verdict",
        lambda *_a, **_k: {"blockers": [], "lenses": [], "refine_required": False},
    )
    monkeypatch.setattr(
        quality_evidence, "repository_requires_explicit_human_approval", lambda _repo: False
    )


def _held_repo(tmp_path: Path) -> None:
    # The sweep's own writer: exactly the file a red sweep leaves behind.
    error = sweep._write_hold(
        tmp_path, sweep.STATUS_RED, "sweep-1", ".aiworkhub/runtime/e.json",
        ["tests/t.py::t"], [], clear_requires=["req-1"], cause="neighbour_tests_failed",
    )
    assert error == ""
    assert sweep.hold_state(tmp_path) is not None


def test_accept_preview_reports_the_hold_only_under_auto_accept_hold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    card = _inbox_card()
    _seam_preview(monkeypatch, card)
    manager = _Manager(tmp_path, card)

    clear = accept_review.accept_preview(manager, "R-HOLD", "T-HOLD")
    assert clear["evaluated"] is True
    assert clear["auto_accept_hold"] is None
    # NF-2026-02752: no workspace evidence is a named clobber note, never a blocker.
    assert clear["recent_accept_clobber"]["notes"] == [
        "clobber_check_unavailable:workspace_unavailable"
    ]
    clear_blocked, clear_blockers = clear["blocked"], copy.deepcopy(clear["blockers"])

    _held_repo(tmp_path)
    held = accept_review.accept_preview(manager, "R-HOLD", "T-HOLD")
    assert held["evaluated"] is True
    hold = held["auto_accept_hold"]
    assert hold["kind"] == sweep.HOLD_BLOCKER_KIND
    assert hold["error"].startswith(f"{sweep.HOLD_BLOCKER_KIND}:post_accept_neighbour_sweep_red")
    assert "tests/t.py::t" in hold["error"]
    # The hold changes neither what refuses accept_review nor what blocks it.
    assert held["blocked"] is False and held["blocked"] == clear_blocked
    assert held["blockers"] == clear_blockers == []
    assert all(row.get("kind") != sweep.HOLD_BLOCKER_KIND for row in held["blockers"])

    # The lane still refuses on the real preview shape, with its old reason string.
    packet = _packet()
    packet["accept_preview"] = completion_inbox.review_packet(
        "R-HOLD", card=card, task_id="T-HOLD", accept_preview=held
    )["accept_preview"]
    assert auto_accept_lane.eligibility(packet) == (False, [LANE_REASON])
