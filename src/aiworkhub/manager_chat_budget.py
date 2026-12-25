"""NF-2026-03154: what manager chat turns, sessions and days cost, and the chat settings.

The files and helpers below only measure (NF-2026-03155 enforces: the loop rotates at the
session limit, refuses turns at the day limit, caps one Claude turn).  Two files:

* ``.aiworkhub/config/manager_chat.json`` -- the owner's settings (``session_limit_usd``,
  ``day_limit_usd``, ``rotate_at_tokens``), read like ``timeouts.json``: one bounded
  read, an invalid or missing value reads as "not set", one invalid key never drops
  the others, and nothing here raises.
* ``spend.json`` in the manager loop store root -- ``{"days": {"YYYY-MM-DD": {"usd",
  "unpriced_turns"}}}`` for the LOCAL date, newest 400 days kept.  It sits beside the
  ``sessions/`` directory, never inside it, so session listing and pruning ignore it.

A turn the provider did not price is counted in ``unpriced_turns``; it never adds 0.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

SETTING_SCHEMA_ID = "aiworkhub.manager_chat_settings.v1"
SETTING_PATH: tuple[str, ...] = (".aiworkhub", "config", "manager_chat.json")
SETTING_MAX_BYTES = 4096
LIMIT_KEYS = ("session_limit_usd", "day_limit_usd")
ROTATE_KEY = "rotate_at_tokens"
MIN_LIMIT_USD = 1
MAX_LIMIT_USD = 100_000
MIN_ROTATE_AT_TOKENS = 20_000
MAX_ROTATE_AT_TOKENS = 1_000_000

SPEND_FILENAME = "spend.json"
SPEND_MAX_BYTES = 256 * 1024
SPEND_KEEP_DAYS = 400
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")

BUDGET_KEYS = (
    "session_usd", "session_unpriced_turns", "last_turn_usd", "day", "day_usd",
    "day_unpriced_turns", "month_usd", "session_limit_usd", "day_limit_usd",
    "rotate_at_tokens", "state",
)


def valid_cost(value: Any) -> float | None:
    """A reported cost: a finite int/float >= 0 (never a bool), else ``None`` (not reported)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value < float("inf") else None  # NaN and inf fail the comparison


def _valid_limit(value: Any) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and MIN_LIMIT_USD <= value <= MAX_LIMIT_USD
    )


def valid_rotate_at_tokens(value: Any) -> bool:
    """``0`` (off) or an int in 20000..1000000; never a bool."""
    return (
        isinstance(value, int) and not isinstance(value, bool)
        and (value == 0 or MIN_ROTATE_AT_TOKENS <= value <= MAX_ROTATE_AT_TOKENS)
    )


def _read_json(path: Path, max_bytes: int) -> Any:
    """One bounded read of a JSON file; anything unreadable or oversized is ``None``."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return json.loads(raw.decode("utf-8"))
    except (OSError, RecursionError, TypeError, ValueError):
        return None


def read_settings(root: str | os.PathLike[str] | None) -> dict[str, Any]:
    """The valid settings of ``root``'s ``manager_chat.json``; every other key is ``None``.

    ``rotate_at_tokens`` is ``0`` (rotation by tokens off), an int in
    20000..1000000, or ``None`` (not set: the caller keeps its env/default value).
    """
    settings: dict[str, Any] = {key: None for key in (*LIMIT_KEYS, ROTATE_KEY)}
    if root is None:
        return settings
    try:
        payload = _read_json(Path(root).joinpath(*SETTING_PATH), SETTING_MAX_BYTES)
    except (OSError, TypeError, ValueError):
        return settings
    if not isinstance(payload, dict) or payload.get("schema_id") != SETTING_SCHEMA_ID:
        return settings
    for key in LIMIT_KEYS:
        if _valid_limit(payload.get(key)):
            settings[key] = payload[key]
    if valid_rotate_at_tokens(payload.get(ROTATE_KEY)):
        settings[ROTATE_KEY] = payload[ROTATE_KEY]
    return settings


def local_today() -> str:
    """Today's LOCAL date as ``YYYY-MM-DD``."""
    return datetime.now().date().isoformat()


def _clean_day(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    usd = valid_cost(entry.get("usd"))
    unpriced = entry.get("unpriced_turns")
    if usd is None or isinstance(unpriced, bool) or not isinstance(unpriced, int) or unpriced < 0:
        return None
    return {"usd": usd, "unpriced_turns": unpriced}


def read_spend(store_root: str | os.PathLike[str] | None) -> dict[str, dict[str, Any]]:
    """The recorded days; an unreadable, oversized or foreign file and any bad day read as empty."""
    if store_root is None:
        return {}
    try:
        payload = _read_json(Path(store_root) / SPEND_FILENAME, SPEND_MAX_BYTES)
    except (OSError, TypeError, ValueError):
        return {}
    days = payload.get("days") if isinstance(payload, dict) else None
    if not isinstance(days, dict):
        return {}
    found = {
        day: clean for day, entry in days.items()
        if isinstance(day, str) and _DAY_RE.fullmatch(day) and (clean := _clean_day(entry)) is not None
    }
    return dict(sorted(found.items())[-SPEND_KEEP_DAYS:])


def add_spend(
    store_root: str | os.PathLike[str], day: str, usd: float, unpriced_turns: int
) -> None:
    """Add one charge to ``day`` and replace ``spend.json`` atomically; raises ``OSError`` on failure.

    ponytail: read-modify-write with no cross-process lock; one orchestrator holds the
    repository's active lock, so the ceiling is a second process charging the same
    store at once -- add a file lock if that ever happens.
    """
    from .manager_loop import _publish  # the loop's atomic writer; it imports this module

    days = read_spend(store_root)
    current = days.get(day) or {"usd": 0.0, "unpriced_turns": 0}
    days[day] = {
        "usd": current["usd"] + usd,
        "unpriced_turns": current["unpriced_turns"] + unpriced_turns,
    }
    kept = dict(sorted(days.items())[-SPEND_KEEP_DAYS:])
    _publish(Path(store_root) / SPEND_FILENAME, json.dumps({"days": kept}, sort_keys=True) + "\n")


def _level(used: float, limit: Any) -> int:
    """0 ok, 1 warn (from 80 % of ``limit``), 2 reached; an unset limit is always ok."""
    if limit is None:
        return 0
    if used >= limit:
        return 2
    return 1 if used * 5 >= limit * 4 else 0  # integer-safe 0.8 * limit


def budget_status(
    *,
    session_usd: float = 0.0,
    session_unpriced_turns: int = 0,
    last_turn_usd: float | None = None,
    store_root: str | os.PathLike[str] | None = None,
    settings: Mapping[str, Any] | None = None,
    rotate_at_tokens: int | None = None,
    today: str | None = None,
) -> dict[str, Any]:
    """The chat budget as the status panel shows it; never raises on unreadable files."""
    settings = settings or {}
    day = today or local_today()
    days = read_spend(store_root)
    today_entry = days.get(day) or {"usd": 0.0, "unpriced_turns": 0}
    month = day[:7]
    session_limit = settings.get("session_limit_usd")
    day_limit = settings.get("day_limit_usd")
    level = max(
        _level(session_usd, session_limit), _level(today_entry["usd"], day_limit)
    )
    return {
        "session_usd": session_usd,
        "session_unpriced_turns": session_unpriced_turns,
        "last_turn_usd": last_turn_usd,
        "day": day,
        "day_usd": today_entry["usd"],
        "day_unpriced_turns": today_entry["unpriced_turns"],
        "month_usd": sum(entry["usd"] for key, entry in days.items() if key[:7] == month),
        "session_limit_usd": session_limit,
        "day_limit_usd": day_limit,
        "rotate_at_tokens": rotate_at_tokens,
        "state": ("ok", "warn", "reached")[level],
    }


DAY_BUDGET_ERROR = "manager_day_budget_reached"
SESSION_TURN_FLOOR_SHARE = 0.2  # a turn may always spend this share of the session limit


def day_reached(status: Mapping[str, Any]) -> bool:
    """Whether today's spend reached ``day_limit_usd`` (never with no limit set)."""
    return _level(status.get("day_usd") or 0.0, status.get("day_limit_usd")) == 2


def session_reached(status: Mapping[str, Any]) -> bool:
    """Whether the session's cost reached ``session_limit_usd`` (never with no limit set)."""
    return _level(status.get("session_usd") or 0.0, status.get("session_limit_usd")) == 2


def turn_budget_usd(status: Mapping[str, Any], *, handoff: bool = False) -> float | None:
    """What one Claude turn may still spend: ``None`` when no limit is set.

    The smaller of the day remainder and ``max(session remainder, 20 % of the session
    limit)``; the handoff exchange that closes a session only answers to the day.
    """
    caps: list[float] = []
    day_limit = status.get("day_limit_usd")
    if day_limit is not None:
        caps.append(day_limit - (status.get("day_usd") or 0.0))
    session_limit = status.get("session_limit_usd")
    if session_limit is not None and not handoff:
        remainder = session_limit - (status.get("session_usd") or 0.0)
        caps.append(max(remainder, SESSION_TURN_FLOOR_SHARE * session_limit))
    return max(min(caps), 0.0) if caps else None
