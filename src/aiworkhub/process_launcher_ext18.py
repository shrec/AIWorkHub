"""Idle-CPU seams of the persisted-request watcher (NF-2026-02455).

Measured 2026-12-23 (0.13.46, py-spy 30 s, one repo, 8 workers):
``ProcessManager._watch_persisted_request`` was 20% of the read-only dashboard
reader and 15% of an MCP server. Two causes, two seams:

* The watcher polled every 0.2 s for as long as the worker lived. A worker
  runs for minutes to hours, so a healthy MATCH verdict was re-proven five
  times a second per worker. :func:`persisted_watch_delay` keeps the 0.2 s
  cadence for the first :data:`PERSISTED_WATCH_MATCH_GRACE_POLLS` MATCH polls
  (so a short-lived worker is finalized exactly as promptly as before), then
  doubles it per consecutive MATCH up to :data:`PERSISTED_WATCH_MAX_SECONDS`.
  Any non-MATCH verdict resets it: UNKNOWN keeps its 0.2 s retry cadence and
  its bounded streak, MISMATCH still finalizes immediately. The verdicts and
  what each one does are unchanged; only a long-lived MATCH is asked less
  often. 60 s of a live worker cost 300 identity probes; it now costs 31.
* The read-only dashboard reader (``dashboard_reader``) owns no worker, yet a
  ``ProcessManager`` built inside it adopted and watched every live persisted
  request with one polling thread each. :func:`disable_persisted_watch` is
  called once by ``dashboard_reader.main`` before any view module is loaded;
  :func:`persisted_watch_disabled` then makes
  ``ProcessManager._reconcile_persisted_requests`` a no-op in that process, so
  it neither adopts, watches, escalates nor finalizes a persisted request --
  the MCP server that owns the workers still does all of that.

The flag is process-wide and defaults to off: every server, CLI and test
process keeps the watcher exactly as before unless it opts out explicitly.
"""

from __future__ import annotations

import threading

# The pre-NF-2026-02455 cadence; UNKNOWN retries and the grace window keep it.
PERSISTED_WATCH_BASE_SECONDS = 0.2
# MATCH polls served at the base cadence before backing off: 2 s of a live
# worker, longer than every in-repo watcher test and every short-lived launch.
PERSISTED_WATCH_MATCH_GRACE_POLLS = 10
# Ceiling on one MATCH poll interval: the longest a worker's exit can go
# unnoticed by this watcher (the supervisor's own terminal status, the
# reconciler scan and the finalizer are unaffected).
PERSISTED_WATCH_MAX_SECONDS = 3.2
# Bound on the doubling exponent, so the arithmetic stays constant-size no
# matter how long a worker lives.
_MAX_BACKOFF_EXPONENT = 16

_ROLE_LOCK = threading.Lock()
_PERSISTED_WATCH_DISABLED_REASON: str | None = None


def persisted_watch_delay(match_streak: int) -> float:
    """Seconds to sleep after a verdict, given the consecutive MATCH count.

    ``match_streak`` is 0 after any non-MATCH verdict (base cadence), and the
    number of consecutive MATCH verdicts otherwise.
    """
    streak = int(match_streak)
    if streak <= PERSISTED_WATCH_MATCH_GRACE_POLLS:
        return PERSISTED_WATCH_BASE_SECONDS
    exponent = min(streak - PERSISTED_WATCH_MATCH_GRACE_POLLS, _MAX_BACKOFF_EXPONENT)
    return min(PERSISTED_WATCH_MAX_SECONDS, PERSISTED_WATCH_BASE_SECONDS * (2 ** exponent))


def disable_persisted_watch(reason: str) -> None:
    """Mark this process as one that never adopts or watches persisted requests.

    ``reason`` names the owner that opted out (e.g. ``dashboard_reader``) so a
    diagnostic can say why reconciliation is absent. An empty reason is refused:
    an unnamed opt-out would silently disable worker finalization.
    """
    text = str(reason or "").strip()
    if not text:
        raise ValueError("persisted_watch_disable_reason_required")
    global _PERSISTED_WATCH_DISABLED_REASON
    with _ROLE_LOCK:
        _PERSISTED_WATCH_DISABLED_REASON = text


def persisted_watch_disabled() -> str | None:
    """The opt-out reason when this process must not watch, else ``None``."""
    with _ROLE_LOCK:
        return _PERSISTED_WATCH_DISABLED_REASON


def enable_persisted_watch() -> None:
    """Restore the default (watching) role; for tests that opted out in-process."""
    global _PERSISTED_WATCH_DISABLED_REASON
    with _ROLE_LOCK:
        _PERSISTED_WATCH_DISABLED_REASON = None
