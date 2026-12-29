"""NF-2026-01054: a validation-only replay's clean security reviewer sees its lens.

A request created by ``recover_blocked_rework(validation_only_replay=true)`` has
no sealed review packet of its own. Before this fix the hub measured its clean
(empty-findings) security reviewer against NO changed paths, classed it blind,
and the gate refused ``reviewer_could_not_inspect:security`` with a supplemental
plan of ``packet_evidence_missing`` -- after ~17 minutes of accept validation.

The replayed SOURCE request's packet now stands in, but only on equal candidate
bytes and a verified digest; any mismatch fails closed exactly as before.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as par
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer as qr
from aiworkhub import review_orchestrator
from aiworkhub import reviewer_hub_inspection as hub

HASHES = {"src/pkg/a.py": "a" * 64, "tests/test_a.py": "b" * 64}
OTHER_HASHES = {"src/pkg/a.py": "c" * 64, "tests/test_a.py": "b" * 64}


def _packet(
    hashes: dict[str, str] = HASHES, *, lens: str = "security"
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "schema_id": qr.PACKET_SCHEMA_ID,
        "target": {"request_id": "SRC", "task_id": "T-1", "claim_epoch": 1},
        "candidate": {
            "changed_paths": [
                {"path": path, "sha256": digest} for path, digest in hashes.items()
            ],
            "scoped_audits": {lens: {}},
        },
    }
    return {**body, "packet_sha256": qr._canonical_digest(body)}


def _events(lens: str = "security") -> list[dict[str, Any]]:
    return [
        {
            "metadata_path": "reviewer-metadata.json",
            "quality_review_receipt": {
                "packet_sha256": "d" * 64,
                "report": {"lens": lens, "findings": []},
            },
        }
    ]


@pytest.fixture
def hub_measures_replay_blind(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The hub's own answer for a replay reviewer: no own packet, so blind."""
    seen: dict[str, Any] = {}
    monkeypatch.setattr(hub, "overlay_unreachable", lambda events, rid="": True)
    monkeypatch.setattr(
        hub, "_read_metadata",
        lambda events: {"task_id": "QR-S", "runner": "r", "topic": "quality_review"},
    )
    monkeypatch.setattr(hub, "_candidate_changed_path_hashes", lambda md, rc: {})
    monkeypatch.setattr(
        hub, "_verification",
        lambda md, rid: {"ok": True, "candidate_overlay_read_successes": 2},
    )

    def _reads(metadata: Any, rid: str, verification: Any, paths: Any) -> bool:
        seen["paths"] = sorted(paths)
        return True

    monkeypatch.setattr(hub, "_changed_path_reads_measured", _reads)
    return seen


# ---- the pure resolver ------------------------------------------------------


def test_resolver_admits_the_source_packet_on_equal_candidate_bytes() -> None:
    packet = _packet()
    resolved, reason = qr.resolve_replay_lens_packet(
        lens="security", source_packet=packet, candidate_path_hashes=dict(HASHES)
    )
    assert reason == ""
    assert resolved == packet
    assert qr.packet_candidate_path_hashes(resolved) == HASHES


def test_resolver_fails_closed_when_the_replay_candidate_differs() -> None:
    resolved, reason = qr.resolve_replay_lens_packet(
        lens="security", source_packet=_packet(), candidate_path_hashes=OTHER_HASHES
    )
    assert resolved is None
    assert reason == "replay_candidate_digest_mismatch"
    assert qr.resolve_replay_lens_packet(
        lens="security", source_packet=_packet(), candidate_path_hashes={}
    ) == (None, "replay_candidate_digest_mismatch")


def test_resolver_names_every_other_missing_fact() -> None:
    tampered = {**_packet(), "target": {"request_id": "OTHER"}}
    assert qr.resolve_replay_lens_packet(
        lens="security", source_packet=tampered, candidate_path_hashes=HASHES
    ) == (None, "packet_digest_mismatch")
    assert qr.resolve_replay_lens_packet(
        lens="security", source_packet=None, candidate_path_hashes=HASHES
    ) == (None, "packet_evidence_missing")
    assert qr.resolve_replay_lens_packet(
        lens="security",
        source_packet=_packet(lens="correctness"),
        candidate_path_hashes=HASHES,
    ) == (None, "review_scope_lens_missing")
    assert qr.resolve_replay_lens_packet(
        lens="nonsense", source_packet=_packet(), candidate_path_hashes=HASHES
    ) == (None, "reviewer_lens_invalid")


def test_a_resolved_packet_leaves_no_packet_evidence_missing_plan() -> None:
    resolved, _ = qr.resolve_replay_lens_packet(
        lens="security", source_packet=_packet(), candidate_path_hashes=HASHES
    )
    plan = qr.plan_supplemental_inspection(lens="security", packet=resolved)
    assert plan["reason"] != "packet_evidence_missing"
    assert plan["packet_sha256"] == resolved["packet_sha256"]
    assert plan["target_request_id"] == "SRC"


# ---- the replay-aware hub measurement ---------------------------------------


def test_replay_measurement_binds_to_the_source_packets_changed_paths(
    hub_measures_replay_blind: dict[str, Any],
) -> None:
    unreachable = par.replay_overlay_unreachable(
        _events(), "rq-security", {"security": _packet()}
    )
    assert unreachable is False
    assert hub_measures_replay_blind["paths"] == sorted(HASHES)


def test_replay_measurement_without_an_admitted_packet_stays_blind(
    hub_measures_replay_blind: dict[str, Any],
) -> None:
    assert par.replay_overlay_unreachable(_events(), "rq-security", {}) is True
    # A packet for ANOTHER lens is no packet for this one.
    assert par.replay_overlay_unreachable(
        _events(), "rq-security", {"correctness": _packet(lens="correctness")}
    ) is True
    assert "paths" not in hub_measures_replay_blind


def test_replay_measurement_keeps_the_hubs_answer_for_an_own_packet(
    hub_measures_replay_blind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hub, "_candidate_changed_path_hashes", lambda md, rc: {"x.py": "e" * 64}
    )
    assert par.replay_overlay_unreachable(
        _events(), "rq-security", {"security": _packet()}
    ) is True


def test_replay_measurement_keeps_a_refused_overlay_blind(
    hub_measures_replay_blind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        hub, "_verification",
        lambda md, rid: {
            "ok": True,
            "candidate_overlay_unavailable_calls": 3,
            "candidate_overlay_read_successes": 0,
        },
    )
    assert par.replay_overlay_unreachable(
        _events(), "rq-security", {"security": _packet()}
    ) is True


def test_replay_measurement_with_no_ledger_read_stays_blind(
    hub_measures_replay_blind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub, "_changed_path_reads_measured", lambda *a: False)
    assert par.replay_overlay_unreachable(
        _events(), "rq-security", {"security": _packet()}
    ) is True


# ---- the source lookup -------------------------------------------------------


def _replay_card(hashes: dict[str, str] = HASHES) -> dict[str, Any]:
    return {
        "task_id": "T-1",
        "rework_predecessor": {"request_id": "SRC", "task_id": "T-1"},
        "terminal_review": {"evidence": {"changed_path_hashes": dict(hashes)}},
    }


@pytest.fixture
def source_reviewers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"admit": True, "packet": _packet()}

    def _rows(repo: Any, task_id: str, request_id: str, **kwargs: Any) -> list:
        assert request_id == "SRC"
        assert kwargs.get("with_sealed_packet") is True
        return [
            {
                "task_id": "QR-S", "lens": "security",
                "receipt": {"packet_sha256": state["packet"]["packet_sha256"]},
                "sealed_packet": state["packet"],
            }
        ]

    monkeypatch.setattr(par, "bound_reviewer_rows", _rows)
    monkeypatch.setattr(
        review_orchestrator, "sealed_reviewer_binding", lambda rc, pk: {"bound": 1}
    )
    monkeypatch.setattr(
        review_orchestrator,
        "identical_bytes_predecessor",
        lambda card, rid, binding: {"request_id": "SRC"} if state["admit"] else {},
    )
    return state


def test_source_lookup_returns_the_admitted_digest_checked_packet(
    source_reviewers: dict[str, Any],
) -> None:
    manager = SimpleNamespace(repo="repo")
    packets = par.replay_source_lens_packets(manager, _replay_card(), "T-1", "REPLAY")
    assert packets == {"security": source_reviewers["packet"]}


def test_source_lookup_fails_closed_on_a_candidate_digest_mismatch(
    source_reviewers: dict[str, Any],
) -> None:
    manager = SimpleNamespace(repo="repo")
    assert par.replay_source_lens_packets(
        manager, _replay_card(OTHER_HASHES), "T-1", "REPLAY"
    ) == {}
    source_reviewers["admit"] = False
    assert par.replay_source_lens_packets(
        manager, _replay_card(), "T-1", "REPLAY"
    ) == {}
    # A request that is its own predecessor is no replay.
    source_reviewers["admit"] = True
    assert par.replay_source_lens_packets(manager, _replay_card(), "T-1", "SRC") == {}


# ---- end to end through the shared rows and the cheap fold ------------------


def _rows() -> list[dict[str, Any]]:
    return [
        {
            "task_id": "QR-C", "lens": "correctness", "request_id": "rq-correctness",
            "state": "review_ready", "usable": True,
            "receipt": {"report": {"lens": "correctness", "findings": []}},
        },
        {
            "task_id": "QR-S", "lens": "security", "request_id": "rq-security",
            "state": "review_ready", "usable": True, "overlay_unreachable": True,
            "receipt": {"report": {"lens": "security", "findings": []}},
        },
    ]


def _security_blind(fold: dict[str, Any]) -> list[str]:
    return [
        row["error"] for row in fold["blockers"]
        if row["kind"] == "reviewer_could_not_inspect"
    ]


def test_replay_security_lens_passes_and_a_mismatch_still_refuses(
    hub_measures_replay_blind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(par, "reviewer_evidence", lambda self, t, r, **k: _rows())
    monkeypatch.setattr(par, "carried_reviewer_evidence", lambda self, c, t, r, *_a: [])
    manager = SimpleNamespace(repo="repo", _request_events=lambda rid: _events())
    profile = qe.resolve_risk_profile(qe.RISK_HIGH)
    assert "security" in profile["required_reviewer_lenses"]

    def _fold(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return par.fold_accept_blockers(
            reviewers=rows, reviewer_request_ids=None, risk_profile=profile,
            terminal_substatus="review_ready", confirm_high_risk=True,
        )

    # Equal candidate bytes: the source packet is admitted, the clean security
    # reviewer re-measures sighted, and the lens is no longer blind.
    monkeypatch.setattr(
        par, "replay_source_lens_packets",
        lambda self, card, t, r, *_a: {"security": _packet()},
    )
    rows, packets = par.accept_reviewer_rows(manager, _replay_card(), "T-1", "REPLAY")
    assert set(packets) == {"security"}
    assert _security_blind(_fold(rows)) == []

    # A different candidate admits no packet: fails closed exactly as before.
    monkeypatch.setattr(par, "replay_source_lens_packets", lambda self, c, t, r, *_a: {})
    rows, packets = par.accept_reviewer_rows(manager, _replay_card(), "T-1", "REPLAY")
    assert packets == {}
    assert _security_blind(_fold(rows)) == ["reviewer_could_not_inspect:security"]


def test_a_model_supplied_pass_field_never_satisfies_the_lens() -> None:
    rows = _rows()
    rows[1]["receipt"]["report"]["passed"] = True
    rows[1]["receipt"]["report"]["verdict"] = "pass"
    fold = par.fold_accept_blockers(
        reviewers=rows, reviewer_request_ids=None,
        risk_profile=qe.resolve_risk_profile(qe.RISK_HIGH),
        terminal_substatus="review_ready", confirm_high_risk=True,
    )
    assert _security_blind(fold) == ["reviewer_could_not_inspect:security"]


def test_accept_and_preview_read_the_same_replay_rows() -> None:
    assert "accept_reviewer_rows(" in inspect.getsource(par.accept_preview)
    assert "accept_reviewer_rows(" in inspect.getsource(par.accept_review)
    assert "replay_overlay_unreachable(" in inspect.getsource(par.accept_review)


def test_a_failed_event_reread_keeps_a_measured_blind_row_blind(
    hub_measures_replay_blind: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the hub already measured blind stays blind when its re-read fails."""

    def _raising_events(rid: str = "") -> list[dict[str, Any]]:
        raise OSError("event ledger unreadable")

    assert par.replay_overlay_unreachable(
        _raising_events, "rq-security", {"security": _packet()}
    ) is True

    monkeypatch.setattr(par, "reviewer_evidence", lambda self, t, r, **k: _rows())
    monkeypatch.setattr(par, "carried_reviewer_evidence", lambda self, c, t, r, *_a: [])
    monkeypatch.setattr(
        par, "replay_source_lens_packets",
        lambda self, card, t, r, *_a: {"security": _packet()},
    )
    manager = SimpleNamespace(repo="repo", _request_events=_raising_events)
    rows, packets = par.accept_reviewer_rows(manager, _replay_card(), "T-1", "REPLAY")
    assert set(packets) == {"security"}
    security = [row for row in rows if row["lens"] == "security"]
    assert len(security) == 1
    assert security[0].get("overlay_unreachable") is True
    assert "paths" not in hub_measures_replay_blind
