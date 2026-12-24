"""Earned autonomy for the auto-accept lane (NF-2026-02751).

A class is ``(runner, work_kind, effective risk tier)``. Its history is read
from data the hub already stores, never from a new table:

* accepted outcomes -- ``accept_review`` task events (the manager's accepts and
  the lane's, which runs the same accept path);
* which of those the lane accepted -- the ``auto_accepted`` task event with the
  same ``request_id``, whose ``eligibility_facts.effective_tier`` is the tier;
* reverts -- a ``reject_review`` on a task AFTER one of its accepted outcomes
  (the manager took the accepted outcome back);
* manager rejects after review -- every other ``reject_review`` in the class;
* caused defects -- NeedFix rows whose ``caused_by_json`` names an accepted
  outcome's exact ``task_id`` and ``request_id``.

:func:`decide` is pure over that history:

* Narrowing (always on): a low/medium class whose recent auto-accepts were
  reverted or caused defects above :data:`NARROW_MAX_BAD_FRACTION` is
  ``demoted`` -- the lane then hands the candidate to manager review with
  ``auto_accept_lane.REASON_EARNED_AUTONOMY_DEMOTED``.
* Widening (opt-in, NF-2026-03128): only when the repository's own
  ``.aiworkhub/config/auto_accept.json`` sets ``widen_high: true``
  (``auto_accept_lane.load_config``; missing means off). A high class is then
  ``widened`` with at least :data:`HIGH_MIN_CLEAN_SAMPLES` accepted outcomes
  in its last :data:`HIGH_WINDOW` and reverted-or-defect accepts at or below
  :data:`NARROW_MAX_BAD_FRACTION` of them -- the same rule that demotes
  low/medium. A manager reject is the review working, not a bad accept: it is
  counted and reported in the verdict but never refuses widening. A high
  class's samples are its accepted outcomes, whoever accepted them.
  ``critical`` is never widened.

Unknown is never clean: an unreadable card, store or class yields
``unavailable``, under which low/medium keep today's rule and nothing widens.
:func:`packet_verdict` never raises; ``auto_accept_lane.build_review_packet``
carries its verdict in the packet so ``eligibility`` stays pure.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA_ID = "aiworkhub.auto_accept_earned_autonomy.v1"

NARROWABLE_TIERS = ("low", "medium")
WIDENABLE_TIER = "high"

# The most recent accepted outcomes whose auto-accepts a low/medium class is judged on.
NARROW_WINDOW = 20
# Demoted when reverted-or-defect auto-accepts exceed this fraction of the window's autos.
NARROW_MAX_BAD_FRACTION = 0.10
# The most recent accepted outcomes a high class is judged on, and how many it needs.
HIGH_WINDOW = 50
HIGH_MIN_CLEAN_SAMPLES = 10
# Bounds on the history read (rows, newest first) and the NeedFix lookup chunk.
HISTORY_ROW_LIMIT = 2000
_NEEDFIX_CHUNK = 200

STATE_UNCHANGED = "unchanged"
STATE_DEMOTED = "demoted"
STATE_WIDENED = "widened"
STATE_UNAVAILABLE = "unavailable"

EVENT_ACCEPT = "accept_review"
EVENT_AUTO_ACCEPTED = "auto_accepted"
EVENT_REJECT = "reject_review"


def _text(value: Any) -> str:
    return str(value or "").strip()


def _tier(value: Any) -> str:
    return _text(value).lower()


def _over_bad_fraction(bad: int, samples: int) -> bool:
    """The one bad-fraction rule: demotes low/medium and refuses to widen high."""
    return bool(bad) and bad > NARROW_MAX_BAD_FRACTION * samples


def unavailable(reason: str, cls: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {
        "schema_id": SCHEMA_ID,
        "state": STATE_UNAVAILABLE,
        "reason": str(reason)[:200],
        "class": dict(cls or {}),
    }


def decide(
    cls: Mapping[str, Any], history: Mapping[str, Any], *, widen_high: bool
) -> dict[str, Any]:
    """The class verdict over one history; no I/O, no clock, no environment.

    ``history`` is :func:`load_class_history`'s shape: ``accepted`` (oldest
    first, each ``{"auto", "reverted", "caused_defect"}``) and ``rejected``
    (manager rejects that were not reverts). Anything else is unavailable.
    """
    tier = _tier(cls.get("tier"))
    accepted = history.get("accepted") if isinstance(history, Mapping) else None
    rejected = history.get("rejected") if isinstance(history, Mapping) else None
    if (
        not isinstance(accepted, list)
        or not all(isinstance(row, Mapping) for row in accepted)
        or not isinstance(rejected, int)
        or isinstance(rejected, bool)
        or rejected < 0
    ):
        return unavailable("history_malformed", cls)

    def bad(row: Mapping[str, Any]) -> bool:
        # Only an explicit False is clean; a missing flag is unknown.
        return row.get("reverted") is not False or row.get("caused_defect") is not False

    # The window is the class's recent accepted outcomes, whoever accepted them,
    # so clean manager accepts age a bad auto-accept out of a demoted class.
    autos = [row for row in accepted[-NARROW_WINDOW:] if row.get("auto") is True]
    recent = accepted[-HIGH_WINDOW:]
    verdict: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "class": dict(cls),
        "widen_high_opt_in": bool(widen_high),
        # Every measured count carries the sample count that qualifies it.
        "auto_accept_samples": len(autos),
        "auto_accept_bad": sum(1 for row in autos if bad(row)),
        "accepted_samples": len(recent),
        "accepted_bad": sum(1 for row in recent if bad(row)),
        "manager_rejects": rejected,
    }
    if tier in NARROWABLE_TIERS:
        count, worst = verdict["auto_accept_samples"], verdict["auto_accept_bad"]
        if _over_bad_fraction(worst, count):
            return {
                **verdict,
                "state": STATE_DEMOTED,
                "reason": f"bad_auto_accepts_{worst}_of_{count}",
            }
        return {**verdict, "state": STATE_UNCHANGED, "reason": "within_threshold"}
    if tier != WIDENABLE_TIER:
        # critical and unknown tiers are never widened.
        detail = f"tier_not_widenable:{tier or 'unknown'}"
        return {**verdict, "state": STATE_UNCHANGED, "reason": detail}
    if not widen_high:
        return {**verdict, "state": STATE_UNCHANGED, "reason": "widen_high_not_opted_in"}
    if verdict["accepted_samples"] < HIGH_MIN_CLEAN_SAMPLES:
        return {
            **verdict,
            "state": STATE_UNCHANGED,
            "reason": f"too_few_samples_{verdict['accepted_samples']}_of_{HIGH_MIN_CLEAN_SAMPLES}",
        }
    # The same bad-fraction rule that demotes low/medium; a manager reject is the
    # review working, not a bad accept, so it is reported above but never refuses.
    count, worst = verdict["accepted_samples"], verdict["accepted_bad"]
    if _over_bad_fraction(worst, count):
        return {**verdict, "state": STATE_UNCHANGED, "reason": f"bad_accepts_{worst}_of_{count}"}
    return {**verdict, "state": STATE_WIDENED, "reason": "clean_high_class"}


def widened_for(tier: Any, verdict: Any) -> bool:
    """True only for a high tier whose own verdict widened it under the opt-in."""
    if _tier(tier) != WIDENABLE_TIER or not isinstance(verdict, Mapping):
        return False
    cls = verdict.get("class")
    return (
        verdict.get("state") == STATE_WIDENED
        and verdict.get("widen_high_opt_in") is True
        and isinstance(cls, Mapping)
        and _tier(cls.get("tier")) == WIDENABLE_TIER
    )


def demoted_reason(tier: Any, verdict: Any) -> str:
    """The demotion detail for a low/medium tier, ``""`` when the class is not demoted."""
    if _tier(tier) not in NARROWABLE_TIERS or not isinstance(verdict, Mapping):
        return ""
    if verdict.get("state") != STATE_DEMOTED:
        return ""
    return _text(verdict.get("reason")) or "unnamed"


# ---------------------------------------------------------------------------
# History (read-only I/O)
# ---------------------------------------------------------------------------


def _payload(raw: Any) -> dict[str, Any]:
    try:
        value = json.loads(str(raw or "{}"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _card_tier(card: Mapping[str, Any]) -> str:
    for key in ("risk_tier", "effective_tier", "risk"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            return _tier(value)
    return ""


# NF-2026-02872: ``json_valid`` is what lets the planner use task_store's partial
# (runner, work_kind) index, so tasks drive and events are reached by task_id.
CLASS_ROWS_SQL = (
    "SELECT e.task_id, e.event, e.payload_json, t.card_json FROM task_events e "
    "JOIN tasks t ON t.task_id = e.task_id "
    "WHERE e.event IN (?, ?, ?) "
    "AND json_valid(t.card_json) "
    "AND json_extract(t.card_json, '$.runner') = ? "
    "AND json_extract(t.card_json, '$.work_kind') = ? "
    "ORDER BY e.rowid DESC LIMIT ?"
)
# A decided task whose card cannot be read may belong to this class (and hide a
# reject), so it makes the history unavailable instead of being filtered out.
# CROSS JOIN keeps tasks outer: only the normally empty invalid-card index is read.
UNREADABLE_CARD_SQL = (
    "SELECT 1 FROM tasks t CROSS JOIN task_events e ON e.task_id = t.task_id "
    "WHERE NOT json_valid(t.card_json) AND e.event IN (?, ?, ?) LIMIT 1"
)


def _class_rows(repo: str | Path, runner: str, work_kind: str) -> list[Any]:
    from . import task_store

    db = task_store.storage_readiness(repo, integrity_check=False).canonical_db
    if not db or not Path(str(db)).is_file():
        raise FileNotFoundError("canonical_db_missing")
    events = (EVENT_ACCEPT, EVENT_AUTO_ACCEPTED, EVENT_REJECT)
    # The store's own opener; a read-only open stays ungated beside WAL writers.
    with contextlib.closing(task_store._connect(Path(str(db)), readonly=True)) as conn:
        if conn.execute(UNREADABLE_CARD_SQL, events).fetchone() is not None:
            raise ValueError("canonical_card_json_malformed")
        rows = conn.execute(
            CLASS_ROWS_SQL, (*events, runner, work_kind, HISTORY_ROW_LIMIT)
        ).fetchall()
    rows.reverse()
    return rows


def _caused_defects(repo: str | Path, task_ids: Sequence[str]) -> set[tuple[str, str]]:
    """``(task_id, request_id)`` pairs a NeedFix's ``caused_by`` names."""
    from . import needfix_store

    wanted = sorted({task for task in task_ids if task})
    path = needfix_store._db_path(repo)
    if not wanted or not path.is_file():
        # Same rule as needfix_store.open_needfix_ids_by_task: no store, no NeedFix.
        return set()
    found: set[tuple[str, str]] = set()
    with contextlib.closing(needfix_store._connect(repo)) as conn:
        for start in range(0, len(wanted), _NEEDFIX_CHUNK):
            chunk = wanted[start:start + _NEEDFIX_CHUNK]
            marks = ", ".join("?" for _ in chunk)
            for (raw,) in conn.execute(
                "SELECT caused_by_json FROM needfix WHERE caused_by_json IS NOT NULL "
                f"AND json_extract(caused_by_json, '$.task_id') IN ({marks})",
                chunk,
            ).fetchall():
                caused = _payload(raw)
                found.add((_text(caused.get("task_id")), _text(caused.get("request_id"))))
    return found


def load_class_history(repo: str | Path, cls: Mapping[str, Any]) -> dict[str, Any]:
    """The class's accepted outcomes (oldest first) and manager rejects.

    Raises on any unreadable store; :func:`packet_verdict` turns that into
    ``unavailable``. Accepted outcomes of the class's runner and work kind are
    kept only when their tier is known and equals the class tier.
    """
    tier = _tier(cls.get("tier"))
    rows = _class_rows(repo, _text(cls.get("runner")), _text(cls.get("work_kind")))
    auto_tiers: dict[tuple[str, str], str] = {}
    for task_id, event, raw, _card in rows:
        if event == EVENT_AUTO_ACCEPTED:
            payload = _payload(raw)
            facts = payload.get("eligibility_facts")
            facts = facts if isinstance(facts, Mapping) else {}
            key = (_text(task_id), _text(payload.get("request_id")))
            auto_tiers[key] = _tier(facts.get("effective_tier"))
    accepted: list[dict[str, Any]] = []
    latest: dict[str, dict[str, Any]] = {}
    reject_marks: list[int] = []
    for task_id, event, raw, card_raw in rows:
        task = _text(task_id)
        if event == EVENT_ACCEPT:
            payload = _payload(raw)
            key = (task, _text(payload.get("request_id")))
            auto = key in auto_tiers
            sample_tier = auto_tiers[key] if auto else (
                _tier(payload.get("effective_tier")) or _card_tier(_payload(card_raw))
            )
            sample = {
                "task_id": task, "request_id": key[1], "auto": auto,
                "reverted": False, "caused_defect": False,
            }
            latest[task] = sample
            if sample_tier and sample_tier == tier:
                accepted.append(sample)
        elif event == EVENT_REJECT:
            prior = latest.get(task)
            if prior is not None and prior["reverted"] is False:
                prior["reverted"] = True
            elif _card_tier(_payload(card_raw)) in ("", tier):
                # A reject of unknown tier counts against the class: unknown is not clean.
                reject_marks.append(len(accepted))
    defects = _caused_defects(repo, [row["task_id"] for row in accepted])
    for row in accepted:
        row["caused_defect"] = (row["task_id"], row["request_id"]) in defects
    # A reject ages out with the HIGH_WINDOW samples it precedes, so one old reject cannot
    # block widening forever; a reject at the window's edge still counts (fail closed).
    start = max(0, len(accepted) - HIGH_WINDOW)
    return {"accepted": accepted, "rejected": sum(1 for mark in reject_marks if mark >= start)}


def packet_verdict(
    manager: Any,
    *,
    task_id: str,
    tier: Any,
    widen_high: bool = False,
    history_fn: Callable[[str | Path, Mapping[str, Any]], Mapping[str, Any]] = load_class_history,
) -> dict[str, Any]:
    """The class verdict for one candidate; never raises (unknown is ``unavailable``).

    ``widen_high`` is the repository's opt-in, ``auto_accept_lane.load_config``'s
    ``widen_high``; only a literal True widens.
    """
    from . import task_store

    try:
        repo = manager.repo
        card = task_store.get_task(repo, task_id)
        if not isinstance(card, Mapping):
            return unavailable("card_unavailable")
        cls = {
            "runner": _text(card.get("runner"))[:80],
            "work_kind": _text(card.get("work_kind"))[:80],
            "tier": _tier(tier)[:20],
        }
        if not all(cls.values()):
            return unavailable("class_unknown", cls)
        history = history_fn(repo, cls)
        return decide(cls, history, widen_high=widen_high is True)
    except Exception as exc:  # noqa: BLE001 -- unreadable history keeps today's rule
        return unavailable(f"history_unreadable:{type(exc).__name__}")
