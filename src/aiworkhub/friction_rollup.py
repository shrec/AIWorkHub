"""Pure, measurement-first friction rollup over a bounded attempt window.

Replaces model self-reports about what slows workers down with a ranked list
built from objective per-attempt meters.  The module never touches the
filesystem, the clock or any ledger: ``rollup`` is deterministic and pure over
its inputs and returns *structured candidates only*; it never drafts NeedFix
prose.

Attempt contract (every field optional unless stated)::

    {
      "task_id": str, "adapter_id": str,
      "state": "accepted" | "review_ready" | ...,   # only "accepted" counts
      "allowed_writes": [repo-relative path, ...],  # area = top-level path
      "friction": {
        "verified": True,                  # required; anything else = unmeasured
        "signals": {name: {"count": n, "tokens": n|None,
                           "seconds": n|None, "bytes": n|None}},
        "read_events": [normalized read events],  # -> exact/overlap rereads
        "edits": [{"path", "start_line", "end_line", "tokens", "seconds"}],
        "final_diff": {path: [[start_line, end_line], ...]},  # with edits
      },
    }

Fail closed: an attempt whose friction telemetry is missing, unverified or
malformed is *unmeasured*.  It is excluded from the ranking and counted; when
fewer than half of the window is measured the rollup returns
``insufficient_evidence`` and no ranking at all.
"""

from __future__ import annotations

from collections import Counter
from itertools import islice
from typing import Any, Iterable, Mapping, Sequence

from .read_efficiency import (
    analyze_read_efficiency,
    canonical_path,
    friction_signals,
    is_number,
)

SCHEMA_ID = "aiworkhub.friction_rollup.v1"
STATUS_OK = "ok"
STATUS_INSUFFICIENT_EVIDENCE = "insufficient_evidence"
MIN_MEASURED_SHARE = 0.5
DEFAULT_MAX_ATTEMPTS = 500
MAX_CANDIDATES = 5
ACCEPTED_STATE = "accepted"
NOOP_EDIT_SIGNAL = "noop_edit"
UNKNOWN_GROUP = "unknown"
ROOT_AREA = "(root)"


def _clean(value: float | None) -> float | int | None:
    if value is None:
        return None
    rounded = round(float(value), 3)
    return int(rounded) if rounded == int(rounded) else rounded


def _optional_cost(value: Any) -> tuple[bool, float | None]:
    if value is None:
        return True, None
    if is_number(value) and value >= 0:
        return True, float(value)
    return False, None


def _parse_signal(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    count = entry.get("count")
    if not is_number(count) or count < 0:
        return None
    parsed: dict[str, Any] = {"count": float(count)}
    for field in ("tokens", "seconds", "bytes"):
        valid, value = _optional_cost(entry.get(field))
        if not valid:
            return None
        parsed[field] = value
    return parsed


def _parse_range(value: Any) -> tuple[float, float] | None:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return None
    if len(value) != 2:
        return None
    start, end = value
    if not is_number(start) or not is_number(end) or start < 0 or end < 0:
        return None
    return float(start), float(max(start, end))


def _unmeasured_meter() -> dict[str, Any]:
    return {
        "measured": False,
        "edits": 0,
        "landed_edits": 0,
        "noop_edits": 0,
        "noop_rate": None,
        "noop_edit_indices": [],
        "noop_tokens": None,
        "noop_seconds": None,
    }


def noop_edit_meter(edits: Any, final_diff: Any) -> dict[str, Any]:
    """Count semantic edits whose target lines are absent from the final diff.

    ``final_diff`` maps a path to the post-image line ranges that changed in
    the attempt's final diff.  An edit is a no-op when no changed range in its
    path overlaps its ``start_line``..``end_line`` (reverted, overwritten in
    the same attempt, or never landed).  Missing or malformed inputs yield an
    unmeasured meter, never a zero.
    """
    if not isinstance(edits, (list, tuple)) or not isinstance(final_diff, Mapping):
        return _unmeasured_meter()
    landed_ranges: dict[str, list[tuple[float, float]]] = {}
    for raw_path, raw_ranges in final_diff.items():
        path = canonical_path(raw_path)
        if path is None or isinstance(raw_ranges, (str, bytes)):
            return _unmeasured_meter()
        if not isinstance(raw_ranges, (list, tuple)):
            return _unmeasured_meter()
        parsed_ranges = [_parse_range(item) for item in raw_ranges]
        if any(item is None for item in parsed_ranges):
            return _unmeasured_meter()
        landed_ranges.setdefault(path, []).extend(
            item for item in parsed_ranges if item is not None
        )
    noop_indices: list[int] = []
    noop_tokens: float | None = None
    noop_seconds: float | None = None
    for index, edit in enumerate(edits):
        if not isinstance(edit, Mapping):
            return _unmeasured_meter()
        path = canonical_path(edit.get("path"))
        target = _parse_range([edit.get("start_line"), edit.get("end_line")])
        tokens_valid, tokens = _optional_cost(edit.get("tokens"))
        seconds_valid, seconds = _optional_cost(edit.get("seconds"))
        if path is None or target is None or not tokens_valid or not seconds_valid:
            return _unmeasured_meter()
        landed = any(
            target[0] <= end and start <= target[1]
            for start, end in landed_ranges.get(path, ())
        )
        if landed:
            continue
        noop_indices.append(index)
        if tokens is not None:
            noop_tokens = (noop_tokens or 0.0) + tokens
        if seconds is not None:
            noop_seconds = (noop_seconds or 0.0) + seconds
    total = len(edits)
    return {
        "measured": True,
        "edits": total,
        "landed_edits": total - len(noop_indices),
        "noop_edits": len(noop_indices),
        "noop_rate": round(len(noop_indices) / total, 4) if total else None,
        "noop_edit_indices": noop_indices,
        "noop_tokens": noop_tokens,
        "noop_seconds": noop_seconds,
    }


def _parse_friction(
    friction: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None] | None:
    """Return (signals, noop meter) for a measured attempt, else None."""
    if not isinstance(friction, Mapping) or friction.get("verified") is not True:
        return None
    raw_signals = friction.get("signals")
    has_events = "read_events" in friction
    has_edits = "edits" in friction
    if raw_signals is None and not has_events and not has_edits:
        return None
    signals: dict[str, dict[str, Any]] = {}
    if raw_signals is not None:
        if not isinstance(raw_signals, Mapping):
            return None
        for name, entry in raw_signals.items():
            parsed = _parse_signal(entry)
            if parsed is None or not str(name).strip():
                return None
            signals[str(name)] = parsed
    if has_events:
        events = friction.get("read_events")
        if not isinstance(events, (list, tuple)):
            return None
        if not all(isinstance(event, Mapping) for event in events):
            return None
        try:
            report = analyze_read_efficiency(events)
        except (TypeError, ValueError):
            return None
        for name, entry in friction_signals(report).items():
            parsed = _parse_signal(entry)
            if parsed is None or name in signals:
                return None
            signals[name] = parsed
    meter: dict[str, Any] | None = None
    if has_edits:
        meter = noop_edit_meter(friction.get("edits"), friction.get("final_diff"))
        if not meter["measured"] or NOOP_EDIT_SIGNAL in signals:
            return None
        signals[NOOP_EDIT_SIGNAL] = {
            "count": float(meter["noop_edits"]),
            "tokens": meter["noop_tokens"],
            "seconds": meter["noop_seconds"],
            "bytes": None,
        }
    return signals, meter


def _area(allowed_writes: Any) -> str:
    """Primary repo area: most frequent top-level path, ties alphabetical."""
    if isinstance(allowed_writes, (str, bytes)) or not isinstance(
        allowed_writes, (list, tuple)
    ):
        return UNKNOWN_GROUP
    areas: Counter[str] = Counter()
    for item in allowed_writes:
        path = canonical_path(item) if item else None
        if path is None:
            continue
        parts = path.split("/")
        areas[parts[0] if len(parts) > 1 and parts[0] != "." else ROOT_AREA] += 1
    if not areas:
        return UNKNOWN_GROUP
    return sorted(areas.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _new_bucket() -> dict[str, Any]:
    return {"accepted": 0, "attempts": 0, "signals": {}}


def _add_optional(total: float | None, value: float | None) -> float | None:
    if value is None:
        return total
    return (total or 0.0) + value


def _accumulate(
    bucket: dict[str, Any], accepted: bool, signals: Mapping[str, Mapping[str, Any]]
) -> None:
    bucket["attempts"] += 1
    bucket["accepted"] += 1 if accepted else 0
    for name, signal in signals.items():
        acc = bucket["signals"].setdefault(
            name,
            {
                "count": 0.0,
                "attempts_affected": 0,
                "tokens": None,
                "seconds": None,
                "bytes": None,
            },
        )
        acc["count"] += signal["count"]
        acc["attempts_affected"] += 1 if signal["count"] > 0 else 0
        for field in ("tokens", "seconds", "bytes"):
            acc[field] = _add_optional(acc[field], signal[field])


def _per_accepted(total: float | None, accepted: int) -> float | int | None:
    if total is None or accepted <= 0:
        return None
    return _clean(total / accepted)


def _rank_signals(bucket: Mapping[str, Any]) -> list[dict[str, Any]]:
    # The accepted denominator is common to every signal in one bucket, so
    # ordering by raw totals is identical to ordering by per-accepted cost.
    accepted = bucket["accepted"]
    ordered = sorted(
        (
            (name, acc)
            for name, acc in bucket["signals"].items()
            if acc["count"] > 0
        ),
        key=lambda item: (
            -(item[1]["tokens"] or 0.0),
            -(item[1]["seconds"] or 0.0),
            -(item[1]["bytes"] or 0.0),
            -item[1]["count"],
            item[0],
        ),
    )
    return [
        {
            "rank": rank,
            "signal": name,
            "count": _clean(acc["count"]),
            "attempts_affected": acc["attempts_affected"],
            "tokens": _clean(acc["tokens"]),
            "seconds": _clean(acc["seconds"]),
            "bytes": _clean(acc["bytes"]),
            "tokens_per_accepted": _per_accepted(acc["tokens"], accepted),
            "seconds_per_accepted": _per_accepted(acc["seconds"], accepted),
            "bytes_per_accepted": _per_accepted(acc["bytes"], accepted),
            "count_per_accepted": _per_accepted(acc["count"], accepted),
        }
        for rank, (name, acc) in enumerate(ordered, start=1)
    ]


def _group_rows(buckets: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    rows: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for key, bucket in buckets.items():
        tokens: float | None = None
        seconds: float | None = None
        for acc in bucket["signals"].values():
            tokens = _add_optional(tokens, acc["tokens"])
            seconds = _add_optional(seconds, acc["seconds"])
        accepted = bucket["accepted"]
        tokens_pa = _per_accepted(tokens, accepted)
        seconds_pa = _per_accepted(seconds, accepted)
        row = {
            "group": key,
            "accepted_outcomes": accepted,
            "measured_attempts": bucket["attempts"],
            "total_tokens_per_accepted": tokens_pa,
            "total_seconds_per_accepted": seconds_pa,
            "signals": _rank_signals(bucket),
        }
        rows.append(
            ((accepted == 0, -(tokens_pa or 0), -(seconds_pa or 0), key), row)
        )
    return [row for _, row in sorted(rows, key=lambda item: item[0])]


def _window_record(
    total: int, measured: int, truncated: bool, min_share: float
) -> dict[str, Any]:
    return {
        "attempts": total,
        "measured_attempts": measured,
        "unmeasured_attempts": total - measured,
        "measured_share": round(measured / total, 4) if total else 0.0,
        "min_measured_share": min_share,
        "truncated": truncated,
    }


def rollup(
    attempts: Iterable[Any],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    min_measured_share: float = MIN_MEASURED_SHARE,
) -> dict[str, Any]:
    """Rank measured friction per accepted outcome over a bounded window.

    Pure and deterministic: inputs are never mutated and no clock, random or
    I/O source is consulted.  The window is the first ``max_attempts`` items;
    surplus items are dropped and reported via ``window.truncated``.
    """
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool):
        raise ValueError("max_attempts must be a positive integer")
    if max_attempts <= 0:
        raise ValueError("max_attempts must be a positive integer")
    if not is_number(min_measured_share) or not 0 < min_measured_share <= 1:
        raise ValueError("min_measured_share must be within (0, 1]")

    window = list(islice(attempts, max_attempts + 1))
    truncated = len(window) > max_attempts
    window = window[:max_attempts]

    overall = _new_bucket()
    by_area: dict[str, dict[str, Any]] = {}
    by_adapter: dict[str, dict[str, Any]] = {}
    noop = {"attempts_with_edit_telemetry": 0, "edits": 0, "noop_edits": 0}
    measured = 0
    for attempt in window:
        if not isinstance(attempt, Mapping):
            continue
        parsed = _parse_friction(attempt.get("friction"))
        if parsed is None:
            continue
        signals, meter = parsed
        measured += 1
        accepted = str(attempt.get("state") or "") == ACCEPTED_STATE
        adapter = str(attempt.get("adapter_id") or UNKNOWN_GROUP)[:120]
        area = _area(attempt.get("allowed_writes"))
        _accumulate(overall, accepted, signals)
        _accumulate(by_area.setdefault(area, _new_bucket()), accepted, signals)
        _accumulate(by_adapter.setdefault(adapter, _new_bucket()), accepted, signals)
        if meter is not None:
            noop["attempts_with_edit_telemetry"] += 1
            noop["edits"] += meter["edits"]
            noop["noop_edits"] += meter["noop_edits"]

    total = len(window)
    result: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "status": STATUS_INSUFFICIENT_EVIDENCE,
        "reason": None,
        "window": _window_record(total, measured, truncated, min_measured_share),
        "accepted_outcomes": overall["accepted"],
        "ranking": [],
        "by_area": [],
        "by_adapter": [],
        "candidates": [],
        "noop_edit": None,
    }
    if total == 0:
        result["reason"] = "empty_window"
        return result
    if measured < min_measured_share * total:
        result["reason"] = "measured_share_below_minimum"
        return result
    if overall["accepted"] == 0:
        result["reason"] = "no_accepted_outcome_among_measured_attempts"
        return result

    ranking = _rank_signals(overall)
    result.update(
        {
            "status": STATUS_OK,
            "ranking": ranking,
            "by_area": _group_rows(by_area),
            "by_adapter": _group_rows(by_adapter),
            "candidates": [
                {
                    "kind": "friction_candidate",
                    "signal": row["signal"],
                    "rank": row["rank"],
                    "count": row["count"],
                    "tokens_per_accepted": row["tokens_per_accepted"],
                    "seconds_per_accepted": row["seconds_per_accepted"],
                    "measured_attempts": measured,
                    "accepted_outcomes": overall["accepted"],
                }
                for row in ranking[:MAX_CANDIDATES]
            ],
            "noop_edit": {
                **noop,
                "noop_rate": (
                    round(noop["noop_edits"] / noop["edits"], 4)
                    if noop["edits"]
                    else None
                ),
            },
        }
    )
    return result
