"""NF-2026-02751: earned autonomy for the auto-accept lane.

The class ``(runner, work_kind, effective tier)`` verdict is computed outside
``eligibility`` and carried in the packet: a clean class is unchanged, a
low/medium class with reverted or defect-causing auto-accepts is demoted to the
manager with a named reason, a high class at or below the bad fraction is
eligible only under the repository's ``widen_high`` opt-in (NF-2026-03128),
critical never is, and unreadable history keeps today's rule.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    auto_accept_earned_autonomy as earned,
    auto_accept_lane,
    completion_inbox,
    needfix_store,
    task_store,
)

LANE = auto_accept_lane


def _packet(tier: str = "low", verdict: Any = None) -> dict[str, Any]:
    packet: dict[str, Any] = {
        "ok": True,
        "risk": {"effective_tier": tier, "required_reviewer_lenses": ["correctness"]},
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {
                "present": True,
                "gated": True,
                "satisfied": True,
                "receipt_conformance_blocking": False,
            },
            "destructive_diff_checks": [],
        },
        "review": {
            "lenses": [
                {
                    "lens": "correctness",
                    "usable": True,
                    "required": True,
                    "selected": True,
                    "finding_count": 0,
                    "observation_count": 0,
                }
            ],
            "findings": [],
            "refine_required": False,
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "truncation": {"dropped_sections": []},
        "diff": {"changed_path_count": 1},
        LANE.PACKET_AUTO_SCOPE_TESTS: [],
    }
    if verdict is not None:
        packet[LANE.PACKET_EARNED_AUTONOMY] = verdict
    return packet


def _cls(tier: str) -> dict[str, str]:
    return {"runner": "claude_opus-5", "work_kind": "code", "tier": tier}


def _sample(*, auto: bool = True, reverted: bool = False, defect: bool = False) -> dict[str, Any]:
    return {"auto": auto, "reverted": reverted, "caused_defect": defect}


def _history(samples: list[dict[str, Any]], rejected: int = 0) -> dict[str, Any]:
    return {"accepted": samples, "rejected": rejected}


# ---------------------------------------------------------------------------
# Narrowing (default on)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier", ["low", "medium"])
def test_clean_class_is_unchanged_and_stays_eligible(tier: str) -> None:
    verdict = earned.decide(_cls(tier), _history([_sample()] * 12), widen_high=False)
    assert verdict["state"] == earned.STATE_UNCHANGED
    assert verdict["auto_accept_samples"] == 12 and verdict["auto_accept_bad"] == 0
    assert LANE.eligibility(_packet(tier, verdict)) == (True, [])
    # No history at all is not a demotion: today's rule.
    empty = earned.decide(_cls(tier), _history([]), widen_high=False)
    assert empty["state"] == earned.STATE_UNCHANGED
    assert LANE.eligibility(_packet(tier, empty)) == (True, [])


@pytest.mark.parametrize(
    "bad_sample",
    [_sample(reverted=True), _sample(defect=True)],
    ids=["reverted", "caused_defect"],
)
def test_class_with_bad_auto_accepts_is_demoted_to_manager_review(bad_sample) -> None:
    samples = [_sample()] * 4 + [bad_sample]
    verdict = earned.decide(_cls("medium"), _history(samples), widen_high=True)
    assert verdict["state"] == earned.STATE_DEMOTED
    assert verdict["auto_accept_bad"] == 1 and verdict["auto_accept_samples"] == 5
    eligible, reasons = LANE.eligibility(_packet("medium", verdict))
    assert eligible is False
    assert reasons == [f"{LANE.REASON_EARNED_AUTONOMY_DEMOTED}:bad_auto_accepts_1_of_5"]
    assert all(reason.split(":", 1)[0] in LANE.ELIGIBILITY_REASONS for reason in reasons)


def test_bad_fraction_at_or_below_threshold_is_not_demoted() -> None:
    window = earned.NARROW_WINDOW
    allowed = int(earned.NARROW_MAX_BAD_FRACTION * window)
    samples = [_sample(reverted=True)] * allowed + [_sample()] * (window - allowed)
    verdict = earned.decide(_cls("low"), _history(samples), widen_high=False)
    assert verdict["state"] == earned.STATE_UNCHANGED
    worse = [_sample(reverted=True)] + samples[:-1]
    assert earned.decide(_cls("low"), _history(worse), widen_high=False)["state"] == (
        earned.STATE_DEMOTED
    )


def test_manager_accepts_do_not_count_toward_narrowing() -> None:
    samples = [_sample(auto=False, reverted=True)] + [_sample()] * 3
    verdict = earned.decide(_cls("low"), _history(samples), widen_high=False)
    assert verdict["state"] == earned.STATE_UNCHANGED
    assert verdict["auto_accept_samples"] == 3


def test_demotion_lifts_once_clean_accepts_age_the_bad_one_out() -> None:
    bad = [_sample(reverted=True)]
    demoted = earned.decide(_cls("low"), _history(bad), widen_high=False)
    assert demoted["state"] == earned.STATE_DEMOTED
    # A demoted class gets manager accepts only; enough clean ones lift it.
    recovered = bad + [_sample(auto=False)] * earned.NARROW_WINDOW
    verdict = earned.decide(_cls("low"), _history(recovered), widen_high=False)
    assert verdict["state"] == earned.STATE_UNCHANGED
    assert LANE.eligibility(_packet("low", verdict)) == (True, [])


# ---------------------------------------------------------------------------
# Widening to high (opt-in only)
# ---------------------------------------------------------------------------


def _clean_high(count: int = earned.HIGH_MIN_CLEAN_SAMPLES) -> dict[str, Any]:
    return _history([_sample(auto=False)] * count)


def test_high_with_opt_in_and_enough_clean_samples_is_eligible() -> None:
    verdict = earned.decide(_cls("high"), _clean_high(), widen_high=True)
    assert verdict["state"] == earned.STATE_WIDENED
    assert verdict["accepted_samples"] == earned.HIGH_MIN_CLEAN_SAMPLES
    assert LANE.eligibility(_packet("high", verdict)) == (True, [])


def test_high_without_opt_in_is_not_eligible() -> None:
    verdict = earned.decide(_cls("high"), _clean_high(), widen_high=False)
    assert verdict["state"] == earned.STATE_UNCHANGED
    assert verdict["reason"] == "widen_high_not_opted_in"
    eligible, reasons = LANE.eligibility(_packet("high", verdict))
    assert eligible is False
    assert reasons == [f"{LANE.REASON_RISK_TIER}:high"]
    # A verdict that claims widened without the recorded opt-in never widens.
    forged = {**verdict, "state": earned.STATE_WIDENED}
    assert LANE.eligibility(_packet("high", forged))[0] is False


@pytest.mark.parametrize(
    "history,reason",
    [
        (_clean_high(earned.HIGH_MIN_CLEAN_SAMPLES - 1), "too_few_samples_9_of_10"),
        # NF-2026-03128: refused only above the 10% bad fraction (2 of 12 > 1.2).
        (
            _history([_sample(auto=False)] * 10 + [_sample(auto=False, reverted=True)] * 2),
            "bad_accepts_2_of_12",
        ),
        (
            _history([_sample(auto=False)] * 10 + [_sample(auto=False, defect=True)] * 2),
            "bad_accepts_2_of_12",
        ),
    ],
    ids=["too_few", "reverted", "defect"],
)
def test_high_with_opt_in_but_not_clean_is_not_eligible(history, reason) -> None:
    verdict = earned.decide(_cls("high"), history, widen_high=True)
    assert verdict["state"] == earned.STATE_UNCHANGED
    assert verdict["reason"] == reason
    assert LANE.eligibility(_packet("high", verdict)) == (False, [f"{LANE.REASON_RISK_TIER}:high"])


def test_manager_reject_alone_no_longer_refuses_widening() -> None:
    history = _history([_sample(auto=False)] * 12, rejected=1)
    verdict = earned.decide(_cls("high"), history, widen_high=True)
    assert verdict["state"] == earned.STATE_WIDENED
    assert verdict["manager_rejects"] == 1
    assert LANE.eligibility(_packet("high", verdict)) == (True, [])


def test_critical_is_never_eligible() -> None:
    verdict = earned.decide(_cls("critical"), _clean_high(40), widen_high=True)
    assert verdict["state"] == earned.STATE_UNCHANGED
    eligible, reasons = LANE.eligibility(_packet("critical", verdict))
    assert eligible is False and reasons == [f"{LANE.REASON_RISK_TIER}:critical"]
    # Even a high class's widened verdict never carries a critical packet.
    widened = earned.decide(_cls("high"), _clean_high(), widen_high=True)
    assert LANE.eligibility(_packet("critical", widened))[0] is False


def test_declared_high_card_uses_the_high_class_verdict_not_the_measured_one() -> None:
    # NF-2026-03042: a medium-measured, high-declared card is looked up as high.
    packet = _packet("medium", earned.decide(_cls("medium"), _history([]), widen_high=True))
    packet["risk"]["card_declared_risk_tier"] = "high"
    assert LANE.eligibility(packet) == (False, [f"{LANE.REASON_RISK_TIER}:high"])
    widened = earned.decide(_cls("high"), _clean_high(), widen_high=True)
    packet[LANE.PACKET_EARNED_AUTONOMY] = widened
    assert LANE.eligibility(packet) == (True, [])


# ---------------------------------------------------------------------------
# Unknown or unreadable history fails closed: today's rule
# ---------------------------------------------------------------------------


class _Mgr:
    repo = "unused-repo"


def _card(monkeypatch, card: Any) -> None:
    monkeypatch.setattr(task_store, "get_task", lambda repo, task_id: card)


def _raise(*_args, **_kwargs):
    raise sqlite3.OperationalError("database is locked")


def test_unreadable_history_keeps_todays_rule(monkeypatch) -> None:
    _card(monkeypatch, {"runner": "claude_opus-5", "work_kind": "code"})
    for tier in ("low", "medium", "high"):
        verdict = earned.packet_verdict(
            _Mgr(), task_id="T1", tier=tier, widen_high=True, history_fn=_raise
        )
        assert verdict["state"] == earned.STATE_UNAVAILABLE
        assert verdict["reason"] == "history_unreadable:OperationalError"
        expected = tier != "high"
        assert LANE.eligibility(_packet(tier, verdict))[0] is expected
    # A malformed history is unknown, never clean.
    malformed = earned.decide(_cls("high"), {"accepted": None}, widen_high=True)
    assert malformed["state"] == earned.STATE_UNAVAILABLE
    # An absent verdict (older packets) is today's rule as well.
    assert LANE.eligibility(_packet("low"))[0] is True
    assert LANE.eligibility(_packet("high"))[0] is False


@pytest.mark.parametrize(
    "card", [None, {"runner": "claude_opus-5"}, {"work_kind": "code"}], ids=str
)
def test_unknown_class_is_unavailable(monkeypatch, card) -> None:
    _card(monkeypatch, card)
    verdict = earned.packet_verdict(
        _Mgr(), task_id="T1", tier="high", widen_high=True,
        history_fn=lambda repo, cls: _clean_high(),
    )
    assert verdict["state"] == earned.STATE_UNAVAILABLE
    assert LANE.eligibility(_packet("high", verdict))[0] is False


def test_manager_without_repo_is_unavailable() -> None:
    verdict = earned.packet_verdict(object(), task_id="T1", tier="low")
    assert verdict["state"] == earned.STATE_UNAVAILABLE


def test_build_review_packet_carries_the_verdict(monkeypatch) -> None:
    _card(monkeypatch, {"runner": "claude_opus-5", "work_kind": "code"})
    monkeypatch.setattr(task_store, "storage_readiness", _raise)
    monkeypatch.setattr(
        completion_inbox,
        "review_packet",
        lambda request_id, **kwargs: {"ok": True, "risk": {"effective_tier": "low"}},
    )
    manager = types.SimpleNamespace(repo="unused-repo", accept_preview=lambda r, t: None)
    packet = LANE.build_review_packet(manager, request_id="R1", task_id="T1")
    verdict = packet[LANE.PACKET_EARNED_AUTONOMY]
    assert verdict["state"] == earned.STATE_UNAVAILABLE
    assert verdict["reason"] == "history_unreadable:OperationalError"


# ---------------------------------------------------------------------------
# The history loader over the stored task events and NeedFix attribution
# ---------------------------------------------------------------------------


def _event(conn, task_id: str, event: str, payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
        "VALUES (?, ?, 'system', ?, '2026-12-17T00:00:00')",
        (task_id, event, json.dumps(payload)),
    )


def _auto(conn, task_id: str, request_id: str, tier: str = "low") -> None:
    _event(conn, task_id, "accept_review", {"request_id": request_id})
    _event(
        conn, task_id, "auto_accepted",
        {"request_id": request_id, "eligibility_facts": {"effective_tier": tier}},
    )


def test_loader_reads_reverts_defects_and_rejects(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "tasks.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, card_json TEXT)")
    conn.execute(
        "CREATE TABLE task_events (task_id TEXT, event TEXT, runner TEXT, "
        "payload_json TEXT, created_at TEXT)"
    )
    mine = json.dumps({"runner": "r1", "work_kind": "code", "risk": "low"})
    other = json.dumps({"runner": "r2", "work_kind": "code", "risk": "low"})
    for task_id, card in (("A", mine), ("B", mine), ("C", mine), ("D", mine), ("X", other)):
        conn.execute("INSERT INTO tasks VALUES (?, ?)", (task_id, card))
    _auto(conn, "A", "a1")
    _auto(conn, "B", "b1")
    _event(conn, "B", "reject_review", {"request_id": "b2"})  # reverted after accept
    _auto(conn, "C", "c1")
    _event(conn, "D", "reject_review", {"request_id": "d1"})  # a manager reject
    _auto(conn, "X", "x1")  # another runner's class
    conn.commit()
    conn.close()

    nf_db = tmp_path / "needfix.db"
    nf = sqlite3.connect(nf_db)
    nf.execute("CREATE TABLE needfix (id TEXT, caused_by_json TEXT)")
    nf.execute(
        "INSERT INTO needfix VALUES ('NF-1', ?)",
        (json.dumps({"task_id": "C", "request_id": "c1"}),),
    )
    nf.commit()
    nf.close()

    monkeypatch.setattr(
        task_store, "storage_readiness",
        lambda repo, **kwargs: types.SimpleNamespace(canonical_db=str(db)),
    )
    monkeypatch.setattr(needfix_store, "_db_path", lambda repo: nf_db)

    cls = {"runner": "r1", "work_kind": "code", "tier": "low"}
    history = earned.load_class_history(tmp_path, cls)
    flags = {
        row["task_id"]: (row["auto"], row["reverted"], row["caused_defect"])
        for row in history["accepted"]
    }
    assert flags == {
        "A": (True, False, False),
        "B": (True, True, False),
        "C": (True, False, True),
    }
    assert history["rejected"] == 1
    verdict = earned.decide(cls, history, widen_high=False)
    assert verdict["state"] == earned.STATE_DEMOTED
    assert verdict["auto_accept_bad"] == 2 and verdict["auto_accept_samples"] == 3

    # A missing canonical store raises, which packet_verdict reports as unavailable.
    monkeypatch.setattr(
        task_store, "storage_readiness",
        lambda repo, **kwargs: types.SimpleNamespace(canonical_db=str(tmp_path / "absent.db")),
    )
    with pytest.raises(FileNotFoundError):
        earned.load_class_history(tmp_path, cls)


def test_loader_ages_old_rejects_out_of_the_high_window(monkeypatch) -> None:
    card = json.dumps({"runner": "r1", "work_kind": "code", "risk": "high"})
    rows = [("OLD", "reject_review", "{}", card)] + [
        (f"T{i}", "accept_review", json.dumps({"request_id": f"r{i}"}), card)
        for i in range(earned.HIGH_WINDOW + 1)
    ]
    monkeypatch.setattr(earned, "_class_rows", lambda repo, runner, work_kind: list(rows))
    monkeypatch.setattr(earned, "_caused_defects", lambda repo, task_ids: set())
    cls = {"runner": "r1", "work_kind": "code", "tier": "high"}
    assert earned.load_class_history(".", cls)["rejected"] == 0
    rows.append(("NEW", "reject_review", "{}", card))
    assert earned.load_class_history(".", cls)["rejected"] == 1


# ---------------------------------------------------------------------------
# NF-2026-03128: the repository opt-in (auto_accept.json ``widen_high``)
# ---------------------------------------------------------------------------


def _write_config(repo: Path, data: Any) -> None:
    path = LANE.config_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _config(enabled: bool, widen_high: bool, reason: str) -> dict[str, Any]:
    return {"enabled": enabled, "widen_high": widen_high, "reason": reason}


_NOT_BOOLEAN = "config_widen_high_not_boolean"


@pytest.mark.parametrize(
    "data,expected",
    [
        ({"enabled": True}, _config(True, False, "config_enabled")),
        ({"enabled": True, "widen_high": False}, _config(True, False, "config_enabled")),
        ({"enabled": True, "widen_high": True}, _config(True, True, "config_enabled")),
        # A disabled config never widens.
        ({"enabled": False, "widen_high": True}, _config(False, False, "config_disabled")),
        # Present but not a boolean disables the whole config with a named reason.
        ({"enabled": True, "widen_high": "yes"}, _config(False, False, _NOT_BOOLEAN)),
        ({"enabled": True, "widen_high": None}, _config(False, False, _NOT_BOOLEAN)),
        ({"enabled": True, "widen_high": 1}, _config(False, False, _NOT_BOOLEAN)),
    ],
    ids=["missing", "false", "true", "disabled", "string", "null", "int"],
)
def test_widen_high_is_read_from_the_repository_config(tmp_path: Path, data, expected) -> None:
    _write_config(tmp_path, data)
    assert LANE.load_config(tmp_path) == expected


def test_the_opt_in_is_the_config_not_the_process_environment() -> None:
    import inspect

    # No environment switch survives: no env-named constant, no env parameter.
    assert not [name for name in vars(earned) if "ENV" in name.upper().split("_")]
    params = inspect.signature(earned.packet_verdict).parameters
    assert "env" not in params and params["widen_high"].default is False


@pytest.mark.parametrize(
    "bad,count", [(1, 12), (5, earned.HIGH_WINDOW)], ids=["one_of_twelve", "five_of_fifty"]
)
def test_high_class_at_or_below_the_bad_fraction_is_widened(bad: int, count: int) -> None:
    samples = [_sample(auto=False, reverted=True)] * bad + [_sample(auto=False)] * (count - bad)
    verdict = earned.decide(_cls("high"), _history(samples, rejected=3), widen_high=True)
    assert verdict["state"] == earned.STATE_WIDENED
    # Manager rejects stay visible in the verdict but no longer refuse.
    assert verdict["manager_rejects"] == 3
    assert LANE.eligibility(_packet("high", verdict)) == (True, [])


def _widened_packet() -> dict[str, Any]:
    return _packet("high", earned.decide(_cls("high"), _clean_high(), widen_high=True))


def _finding(packet: dict[str, Any]) -> None:
    packet["review"]["lenses"][0]["finding_count"] = 1
    packet["review"]["findings"].append({"lens": "correctness", "severity": "major"})


def _destructive(packet: dict[str, Any]) -> None:
    from aiworkhub import quality_evidence

    packet["gates"]["destructive_diff_checks"].append(
        {"check_id": "deleted_tests", "status": quality_evidence.STATUS_FAILED}
    )


def _unusable(packet: dict[str, Any]) -> None:
    packet["review"]["lenses"][0]["usable"] = False


def _preview_blocker(packet: dict[str, Any]) -> None:
    packet["accept_preview"].update(
        blocked=True, blockers=[{"kind": "explicit_human_approval_missing"}]
    )


@pytest.mark.parametrize(
    "mutate,prefix",
    [
        (_finding, LANE.REASON_DEFECTS),
        (_destructive, LANE.REASON_DESTRUCTIVE),
        (_unusable, LANE.REASON_LENS_NOT_USABLE),
        (_preview_blocker, LANE.REASON_PREVIEW_BLOCKED),
    ],
    ids=["finding", "destructive", "unusable_lens", "preview_blocker"],
)
def test_widened_high_still_refuses_any_finding_or_blocker(mutate, prefix) -> None:
    packet = _widened_packet()
    assert LANE.eligibility(packet) == (True, [])
    mutate(packet)
    eligible, reasons = LANE.eligibility(packet)
    assert eligible is False
    assert any(reason.split(":", 1)[0] == prefix for reason in reasons), reasons
    # The class admitted the tier; the refusal is the finding or blocker alone.
    assert not any(reason.startswith(LANE.REASON_RISK_TIER) for reason in reasons)


class _PreviewMgr:
    """A manager whose preview records the keywords it was called with."""

    def __init__(self, repo: Path) -> None:
        self.repo = str(repo)
        self.preview_kwargs: list[dict[str, Any]] = []

    def accept_preview(self, request_id, task_id, **kwargs):
        self.preview_kwargs.append(dict(kwargs))
        return None


def _high_rows(count: int, *, rejects: int = 0) -> list[tuple[str, str, str, str]]:
    card = json.dumps({"runner": "claude_opus-5", "work_kind": "code", "risk": "high"})
    rows = [
        (f"H{i}", "accept_review", json.dumps({"request_id": f"h{i}"}), card)
        for i in range(count)
    ]
    rows += [(f"J{i}", "reject_review", "{}", card) for i in range(rejects)]
    return rows


def _e2e_packet(monkeypatch, tmp_path: Path, *, config: Any, rows: list[Any]) -> tuple[Any, Any]:
    """build_review_packet end to end for a declared-high, measured-medium card."""
    if config is not None:
        _write_config(tmp_path, config)
    _card(monkeypatch, {"runner": "claude_opus-5", "work_kind": "code"})
    # packet_verdict's history_fn default is bound at import; patch what it reads.
    monkeypatch.setattr(earned, "_class_rows", lambda repo, runner, work_kind: list(rows))
    monkeypatch.setattr(earned, "_caused_defects", lambda repo, task_ids: set())
    monkeypatch.setattr(
        LANE, "auto_scope_packet_facts", lambda manager, task_id, *_a: {LANE.PACKET_AUTO_SCOPE_TESTS: []}
    )
    built = _packet("medium")
    built["risk"]["card_declared_risk_tier"] = "high"
    monkeypatch.setattr(
        completion_inbox, "review_packet", lambda request_id, **kwargs: json.loads(json.dumps(built))
    )
    manager = _PreviewMgr(tmp_path)
    return manager, LANE.build_review_packet(manager, request_id="R1", task_id="T1")


def _accepted(seen: dict[str, Any]):
    def accept_fn(manager, **kwargs):
        seen.update(kwargs)
        return {"ok": True, "commit": {"state": LANE.COMMIT_STATE_COMMITTED, "sha": "a" * 40}}

    return accept_fn


def test_declared_high_measured_medium_widens_end_to_end(monkeypatch, tmp_path: Path) -> None:
    manager, packet = _e2e_packet(
        monkeypatch, tmp_path,
        config={"enabled": True, "widen_high": True},
        rows=_high_rows(earned.HIGH_MIN_CLEAN_SAMPLES + 2, rejects=1),
    )
    assert manager.preview_kwargs == [{"confirm_high_risk": True}]
    verdict = packet[LANE.PACKET_EARNED_AUTONOMY]
    assert verdict["class"]["tier"] == "high"
    assert verdict["state"] == earned.STATE_WIDENED
    assert verdict["manager_rejects"] == 1
    assert LANE.eligibility(packet) == (True, [])
    seen: dict[str, Any] = {}
    outcome = LANE.run_attempt(
        manager, repo=tmp_path, task_id="T1", request_id="R1",
        packet_fn=lambda *_a, **_k: packet, accept_fn=_accepted(seen),
    )
    assert outcome["state"] == LANE.STATE_ACCEPTED
    assert seen["confirm_high_risk"] is True


@pytest.mark.parametrize(
    "config,rows,preview_kwargs",
    [
        (None, _high_rows(12), {}),
        ({"enabled": True}, _high_rows(12), {}),
        ({"enabled": True, "widen_high": False}, _high_rows(12), {}),
        # Confirmed at preview, but the class is not widened: still refused by tier.
        ({"enabled": True, "widen_high": True}, _high_rows(5), {"confirm_high_risk": True}),
        (
            {"enabled": True, "widen_high": True},
            _high_rows(10) + [
                ("BAD1", "accept_review", json.dumps({"request_id": "b1"}), _high_rows(1)[0][3]),
                ("BAD1", "reject_review", "{}", _high_rows(1)[0][3]),
                ("BAD2", "accept_review", json.dumps({"request_id": "b2"}), _high_rows(1)[0][3]),
                ("BAD2", "reject_review", "{}", _high_rows(1)[0][3]),
            ],
            {"confirm_high_risk": True},
        ),
    ],
    ids=["no_config", "missing", "false", "too_few", "over_fraction"],
)
def test_high_without_a_widened_class_is_refused_end_to_end(
    monkeypatch, tmp_path: Path, config, rows, preview_kwargs
) -> None:
    manager, packet = _e2e_packet(monkeypatch, tmp_path, config=config, rows=rows)
    # Without the opt-in the preview call carries no keyword at all.
    assert manager.preview_kwargs == [preview_kwargs]
    assert packet[LANE.PACKET_EARNED_AUTONOMY]["state"] == earned.STATE_UNCHANGED
    assert LANE.eligibility(packet) == (False, [f"{LANE.REASON_RISK_TIER}:high"])
    seen: dict[str, Any] = {}
    outcome = LANE.run_attempt(
        manager, repo=tmp_path, task_id="T1", request_id="R1",
        packet_fn=lambda *_a, **_k: packet, accept_fn=_accepted(seen),
    )
    assert outcome["state"] == LANE.STATE_REFUSED and seen == {}


def test_unreadable_history_never_widens_end_to_end(monkeypatch, tmp_path: Path) -> None:
    _write_config(tmp_path, {"enabled": True, "widen_high": True})
    _card(monkeypatch, {"runner": "claude_opus-5", "work_kind": "code"})
    monkeypatch.setattr(earned, "_class_rows", _raise)
    verdict = earned.packet_verdict(
        _PreviewMgr(tmp_path), task_id="T1", tier="high", widen_high=True
    )
    assert verdict["state"] == earned.STATE_UNAVAILABLE
    assert LANE.eligibility(_packet("high", verdict))[0] is False


def test_low_candidate_accept_carries_no_confirmation(monkeypatch, tmp_path: Path) -> None:
    seen: dict[str, Any] = {}
    outcome = LANE.run_attempt(
        object(), repo=tmp_path, task_id="T1", request_id="R1",
        packet_fn=lambda *_a, **_k: _packet("low"), accept_fn=_accepted(seen),
    )
    assert outcome["state"] == LANE.STATE_ACCEPTED
    assert seen == {"repo": tmp_path, "task_id": "T1", "request_id": "R1"}
