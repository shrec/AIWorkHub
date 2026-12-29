"""NF-2026-02455: idle AIWorkHub processes burned CPU on four hot paths.

Measured 2026-12-23 (0.13.46, py-spy 30 s, one repo, 8 workers):
dashboard_reader 86% CPU, MCP servers 171% and 43%. Each test below pins one
fix with a deterministic before/after count on a simulated clock (no real
sleeps, no wall-clock dependence):

1. reader watchers -- the read-only dashboard reader starts 0 persisted-request
   watcher threads (before: one per live worker);
2. watcher polls -- 60 s of a live (MATCH) worker costs 31 identity probes
   (before: 300 at a fixed 0.2 s), with the first 2 s and every non-MATCH
   verdict still at 0.2 s; kernel32 is loaded once per ctypes loader;
3. history series -- a store whose mark moves on every 2 s poll recomputes a
   5 s aggregate 6 times in 600 s (before: 17 under the fixed 30 s floor), and
   every served memo carries its age;
4. retention janitor -- 20 sweeps over an unchanged task store run the card
   lineage scan once (before: 20); a changed mark, an expired TTL, unverified
   lineage or an unreadable mark always rescan.
"""

from __future__ import annotations

import contextlib
import io
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    dashboard_reader,
    history_series,
    process_identity,
    process_launcher,
    process_launcher_ext18,
    storage_retention,
)

MATCH = process_launcher.PidIdentityVerdict.MATCH
MISMATCH = process_launcher.PidIdentityVerdict.MISMATCH
UNKNOWN = process_launcher.PidIdentityVerdict.UNKNOWN


def _evidence(verdict: Any) -> Any:
    return process_launcher.PidIdentityEvidence(
        verdict=verdict,
        pid=123,
        expected_start_ticks=456,
        observed_start_ticks=456 if verdict is MATCH else None,
        attempts=1,
        operation="test",
    )


@pytest.fixture(autouse=True)
def _default_watch_role():
    process_launcher_ext18.enable_persisted_watch()
    yield
    process_launcher_ext18.enable_persisted_watch()


# --------------------------------------------------------------------------
# (2) the persisted-request watcher backs off while the verdict stays MATCH
# --------------------------------------------------------------------------


def _probes_during_live_window(monkeypatch, window_seconds: float) -> tuple[int, list[float]]:
    """Run the real watcher against a worker alive for ``window_seconds``."""
    # Integer milliseconds: summing 0.2 s three hundred times in floating point
    # could land either side of the window edge.
    window_ms = round(window_seconds * 1000)
    clock = {"ms": 0}
    probes: list[int] = []
    sleeps: list[float] = []

    def identity(_pid, _ticks):
        probes.append(clock["ms"])
        return _evidence(MATCH if clock["ms"] < window_ms else MISMATCH)

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock["ms"] += round(seconds * 1000)

    monkeypatch.setattr(process_launcher, "_pid_identity_evidence", identity)
    monkeypatch.setattr(process_launcher.time, "sleep", fake_sleep)
    monkeypatch.setattr(
        process_launcher, "_adopt_persisted_supervisor", lambda *_args: None, raising=False
    )
    finalized: list[str] = []
    manager = SimpleNamespace(
        _lock=contextlib.nullcontext(),
        _watching={"request-live"},
        _finalize_after_process_exit=lambda request_id: finalized.append(request_id),
        _remove_live_if_current=lambda _adopted: None,
    )
    process_launcher.ProcessManager._watch_persisted_request(manager, "request-live", 123, 456)
    assert finalized == ["request-live"]
    assert manager._watching == set()
    live_probes = sum(1 for moment in probes if moment < window_ms)
    return live_probes, sleeps


def test_live_worker_watch_probes_drop_from_300_to_31_per_minute(monkeypatch):
    with monkeypatch.context() as before:
        before.setattr(
            process_launcher_ext18, "persisted_watch_delay", lambda _streak: 0.2
        )
        baseline, _ = _probes_during_live_window(before, 60.0)
    after, sleeps = _probes_during_live_window(monkeypatch, 60.0)

    assert baseline == 300
    assert after == 31
    grace = process_launcher_ext18.PERSISTED_WATCH_MATCH_GRACE_POLLS
    assert sleeps[:grace] == [0.2] * grace
    assert max(sleeps) == process_launcher_ext18.PERSISTED_WATCH_MAX_SECONDS


def test_watch_delay_schedule_is_bounded_and_resets():
    delay = process_launcher_ext18.persisted_watch_delay
    grace = process_launcher_ext18.PERSISTED_WATCH_MATCH_GRACE_POLLS
    assert delay(0) == 0.2
    assert [delay(streak) for streak in range(1, grace + 1)] == [0.2] * grace
    assert [delay(grace + n) for n in (1, 2, 3, 4, 5)] == [0.4, 0.8, 1.6, 3.2, 3.2]
    assert delay(10**9) == process_launcher_ext18.PERSISTED_WATCH_MAX_SECONDS


def test_non_match_verdict_resets_to_base_cadence(monkeypatch):
    grace = process_launcher_ext18.PERSISTED_WATCH_MATCH_GRACE_POLLS
    verdicts = iter([MATCH] * (grace + 3) + [UNKNOWN, MATCH, MISMATCH])
    sleeps: list[float] = []
    monkeypatch.setattr(
        process_launcher, "_pid_identity_evidence", lambda _p, _t: _evidence(next(verdicts))
    )
    monkeypatch.setattr(process_launcher.time, "sleep", sleeps.append)
    monkeypatch.setattr(
        process_launcher, "_adopt_persisted_supervisor", lambda *_args: None, raising=False
    )
    manager = SimpleNamespace(
        _lock=contextlib.nullcontext(),
        _watching={"request-reset"},
        _finalize_after_process_exit=lambda _request_id: None,
        _remove_live_if_current=lambda _adopted: None,
    )

    process_launcher.ProcessManager._watch_persisted_request(manager, "request-reset", 1, 2)

    assert sleeps[grace : grace + 3] == [0.4, 0.8, 1.6]
    # UNKNOWN resets the cadence; the next MATCH starts a new grace window.
    assert sleeps[grace + 3 :] == [0.2, 0.2]


class _Fn:
    """A ctypes function stand-in that accepts prototype assignment."""


def test_kernel32_is_loaded_once_per_loader(monkeypatch):
    loads: list[str] = []

    def loader(name, use_last_error=True):
        loads.append(name)
        return SimpleNamespace(
            OpenProcess=_Fn(), CloseHandle=_Fn(), GetExitCodeProcess=_Fn()
        )

    monkeypatch.setattr(process_identity, "_KERNEL32_CACHE", {})
    monkeypatch.setattr(process_identity.ctypes, "WinDLL", loader, raising=False)
    first = process_identity._kernel32()
    for _ in range(9):
        assert process_identity._kernel32() is first
    assert loads == ["kernel32"]  # before: one load per probe (10)

    replacement = lambda name, use_last_error=True: loader(name)  # noqa: E731
    monkeypatch.setattr(process_identity.ctypes, "WinDLL", replacement, raising=False)
    assert process_identity._kernel32() is not first
    assert loads == ["kernel32", "kernel32"]


# --------------------------------------------------------------------------
# (1) the read-only dashboard reader never adopts or watches
# --------------------------------------------------------------------------


def _reconcile_with_live_candidate(monkeypatch) -> tuple[dict[str, int], list[Any], list[str]]:
    candidate = {
        "state": "running",
        "pid": 123,
        "pid_start_ticks": 456,
        "metadata_path": "metadata.json",
    }
    identity_calls: list[int] = []

    def identity(pid, _ticks):
        identity_calls.append(pid)
        return _evidence(MATCH)

    monkeypatch.setattr(process_launcher, "_pid_identity_evidence", identity)
    threads: list[Any] = []

    class FakeThread:
        def __init__(self, *, target, args, name, daemon):
            self.target, self.args, self.name, self.daemon = target, args, name, daemon

        def start(self):
            threads.append(self)

    monkeypatch.setattr(process_launcher.threading, "Thread", FakeThread)
    finalized: list[str] = []
    manager = SimpleNamespace(
        _lock=contextlib.nullcontext(),
        _watching=set(),
        _live={},
        _latest_by_request=lambda: {f"request-{n}": dict(candidate, pid=100 + n) for n in range(8)},
        _watch_persisted_request=lambda *_args: None,
        _finalize_after_process_exit=lambda request_id, **_kw: finalized.append(request_id),
    )
    result = process_launcher.ProcessManager._reconcile_persisted_requests(manager)
    return result, threads, finalized + [str(pid) for pid in identity_calls]


def test_reader_role_starts_no_watcher_for_eight_live_workers(monkeypatch):
    with monkeypatch.context() as before:
        baseline, baseline_threads, _ = _reconcile_with_live_candidate(before)
    assert baseline["watched"] == 8
    assert len(baseline_threads) == 8

    process_launcher_ext18.disable_persisted_watch("dashboard_reader")
    assert process_launcher_ext18.persisted_watch_disabled() == "dashboard_reader"
    result, threads, side_effects = _reconcile_with_live_candidate(monkeypatch)

    assert result == {"watched": 0, "finalized": 0}
    assert threads == []
    # No identity probe, no escalation, no adoption: the reader touches nothing.
    assert side_effects == []


def test_disable_requires_a_named_reason():
    with pytest.raises(ValueError, match="persisted_watch_disable_reason_required"):
        process_launcher_ext18.disable_persisted_watch("  ")
    assert process_launcher_ext18.persisted_watch_disabled() is None


def test_dashboard_reader_main_opts_out_before_loading_views(monkeypatch, tmp_path):
    observed: dict[str, Any] = {}
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("AIWORKHUB_REPO", str(tmp_path))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO()))
    monkeypatch.setattr(dashboard_reader, "install_single_thread_fence", lambda: None)

    def tools():
        observed["at_tools"] = process_launcher_ext18.persisted_watch_disabled()
        return {}

    def serve(_stdin, _stdout, _tools):
        observed["at_serve"] = process_launcher_ext18.persisted_watch_disabled()
        return 0

    monkeypatch.setattr(dashboard_reader, "dashboard_tools", tools)
    monkeypatch.setattr(dashboard_reader, "serve", serve)

    assert dashboard_reader.main(["--repo", str(tmp_path)]) == 0
    assert observed == {"at_tools": "dashboard_reader", "at_serve": "dashboard_reader"}


# --------------------------------------------------------------------------
# (3) history series is rate-limited while the store changes continuously
# --------------------------------------------------------------------------


def _history_poll(monkeypatch, tmp_path: Path, *, floor: float, polls: int) -> tuple[int, list[dict]]:
    clock = {"now": 0.0}
    marks = {"n": 0}
    recomputes = {"n": 0}
    compute_seconds = 5.0

    def change_mark(_repo_root):
        marks["n"] += 1  # every worker write moves the mark
        return ("db", marks["n"])

    def query_payload(_db_path, window_days, since):
        recomputes["n"] += 1
        clock["now"] += compute_seconds
        return {
            "schema_id": history_series.HISTORY_SERIES_SCHEMA_ID,
            "measured": True,
            "generation": recomputes["n"],
            "generated_at": f"2026-12-23T00:00:{recomputes['n']:02d}+00:00",
            "window": {"days": window_days, "since": since},
            "query_cost": {"measured": True, "total_ms": compute_seconds * 1000.0, "cache": "miss"},
        }

    monkeypatch.setattr(
        history_series.task_store, "storage_readiness", lambda _root: SimpleNamespace(ready=True)
    )
    monkeypatch.setattr(
        history_series.task_store, "canonical_db_path", lambda _root: tmp_path / "tasks.sqlite"
    )
    monkeypatch.setattr(history_series, "_change_mark", change_mark)
    monkeypatch.setattr(history_series, "_query_payload", query_payload)
    monkeypatch.setattr(history_series, "_clock", lambda: clock["now"])
    history_series._cache.clear()
    served: list[dict] = []
    fixed_now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    for index in range(polls):
        clock["now"] = max(clock["now"], index * 2.0)  # one dashboard poll every 2 s
        served.append(
            history_series.build_history_series(
                tmp_path, now=fixed_now, min_recompute_seconds=floor
            )
        )
    history_series._cache.clear()
    return recomputes["n"], served


def test_history_recomputes_drop_from_17_to_6_in_ten_minutes(monkeypatch, tmp_path):
    floor = history_series.DASHBOARD_MIN_RECOMPUTE_SECONDS
    with monkeypatch.context() as before:
        before.setattr(history_series, "RECOMPUTE_DUTY_FACTOR", 0.0)
        baseline, _ = _history_poll(before, tmp_path, floor=floor, polls=300)
    after, served = _history_poll(monkeypatch, tmp_path, floor=floor, polls=300)

    assert baseline == 17
    assert after == 6
    stale = [payload for payload in served if payload["query_cost"].get("cache") == "stale"]
    assert len(stale) == 300 - 6
    for payload in stale:
        # The age is now - cache_generated_at; both markers are fixed for the
        # memo's lifetime, so repeated stale serves stay byte-identical and the
        # snapshot section digest does not churn on every poll.
        assert payload["query_cost"]["cache_generated_at"] == payload["generated_at"]
        assert payload["query_cost"]["cache_min_recompute_seconds"] == 100.0
    by_generation: dict[int, list[dict]] = {}
    for payload in stale:
        by_generation.setdefault(payload["generation"], []).append(payload)
    assert all(all(p == group[0] for p in group) for group in by_generation.values())
    # Identical content, only less often: a stale serve is a past payload.
    assert {payload["generation"] for payload in served} == set(range(1, 7))


def test_history_direct_callers_stay_exact_against_the_mark(monkeypatch, tmp_path):
    recomputes, served = _history_poll(monkeypatch, tmp_path, floor=0.0, polls=10)
    assert recomputes == 10
    assert all(payload["query_cost"]["cache"] == "miss" for payload in served)


def test_rate_limited_floor_is_capped_by_max_payload_age():
    history_series._cache.clear()
    try:
        assert history_series._rate_limited_floor(30.0) == 30.0
        assert history_series._rate_limited_floor(0.0) == 0.0
        history_series._cache["entry"] = {"compute_seconds": 1000.0}
        assert history_series._rate_limited_floor(30.0) == history_series.MAX_PAYLOAD_AGE_SECONDS
        assert history_series._rate_limited_floor(0.0) == 0.0
    finally:
        history_series._cache.clear()


# --------------------------------------------------------------------------
# (4) the retention janitor skips the lineage scan while the store is unchanged
# --------------------------------------------------------------------------


class _LineageFixture:
    def __init__(self, monkeypatch, *, verified: bool = True) -> None:
        self.scans = 0
        self.mark: Any = ("store", 1)
        self.now = 0.0
        self.verified = verified
        monkeypatch.setattr(storage_retention, "_LINEAGE_MEMO", {})
        monkeypatch.setattr(storage_retention, "_protected_attempt_ids", self.scan)
        monkeypatch.setattr(storage_retention, "_lineage_change_mark", self.read_mark)
        monkeypatch.setattr(storage_retention, "_lineage_clock", lambda: self.now)

    def scan(self, _repo_root):
        self.scans += 1
        return (
            {"req-live": "live_worker"},
            self.verified,
            {"req-pred": ["card-b", "card-c"]},
            {"card-done"},
            {"card-open"},
        )

    def read_mark(self, _repo_root):
        if isinstance(self.mark, Exception):
            raise self.mark
        return self.mark


def test_janitor_lineage_scan_runs_once_across_20_unchanged_sweeps(monkeypatch, tmp_path):
    fixture = _LineageFixture(monkeypatch)
    direct = fixture.scan(tmp_path)
    fixture.scans = 0

    results = [storage_retention._janitor_protected_attempt_ids(tmp_path) for _ in range(20)]

    assert fixture.scans == 1  # before: 20
    assert all(result == direct for result in results)


def test_janitor_lineage_memo_returns_independent_copies(monkeypatch, tmp_path):
    fixture = _LineageFixture(monkeypatch)
    first = storage_retention._janitor_protected_attempt_ids(tmp_path)
    first[0].clear()
    first[2]["req-pred"].append("mutated")
    first[4].add("mutated")

    second = storage_retention._janitor_protected_attempt_ids(tmp_path)

    assert fixture.scans == 1
    assert second[0] == {"req-live": "live_worker"}
    assert second[2] == {"req-pred": ["card-b", "card-c"]}
    assert second[4] == {"card-open"}


def test_janitor_lineage_rescans_on_mark_change_and_ttl(monkeypatch, tmp_path):
    fixture = _LineageFixture(monkeypatch)
    storage_retention._janitor_protected_attempt_ids(tmp_path)
    fixture.mark = ("store", 2)
    storage_retention._janitor_protected_attempt_ids(tmp_path)
    assert fixture.scans == 2
    fixture.now += storage_retention.LINEAGE_MEMO_TTL_SECONDS
    storage_retention._janitor_protected_attempt_ids(tmp_path)
    assert fixture.scans == 3
    storage_retention._janitor_protected_attempt_ids(tmp_path)
    assert fixture.scans == 3


def test_janitor_lineage_never_caches_unverified_or_unreadable(monkeypatch, tmp_path):
    fixture = _LineageFixture(monkeypatch, verified=False)
    for _ in range(3):
        assert storage_retention._janitor_protected_attempt_ids(tmp_path)[1] is False
    assert fixture.scans == 3

    fixture.verified = True
    fixture.mark = OSError("store unreadable")
    for _ in range(3):
        storage_retention._janitor_protected_attempt_ids(tmp_path)
    assert fixture.scans == 6
    assert storage_retention._LINEAGE_MEMO == {}


def test_janitor_lineage_memo_is_bounded(monkeypatch, tmp_path):
    fixture = _LineageFixture(monkeypatch)
    limit = storage_retention._LINEAGE_MEMO_MAX_REPOS
    for index in range(limit + 5):
        storage_retention._janitor_protected_attempt_ids(tmp_path / f"repo{index}")
    assert len(storage_retention._LINEAGE_MEMO) == limit
    assert fixture.scans == limit + 5


def test_only_the_janitor_reads_through_the_memo():
    import inspect

    source = inspect.getsource(storage_retention)
    # Two janitor sweeps use the memo (the shared liveness and the released worktrees);
    # preview, quarantine recheck and restore rescan.
    assert source.count("_janitor_protected_attempt_ids(root)") == 2
    assert source.count("_protected_attempt_ids(root)") >= 3


def test_janitor_sweeps_every_5s_for_10_minutes_scan_10_times_not_120(monkeypatch, tmp_path):
    """Hint-driven sweeps (one per worker event) over a store whose lineage
    rows do not change: the TTL, not the sweep rate, now sets the scan rate."""
    fixture = _LineageFixture(monkeypatch)
    sweeps = 0
    for second in range(0, 600, 5):
        fixture.now = float(second)
        storage_retention._janitor_protected_attempt_ids(tmp_path)
        sweeps += 1
    assert sweeps == 120  # before: 120 full card scans
    assert fixture.scans == 10


def test_lineage_mark_ignores_usage_appends(monkeypatch, tmp_path):
    marks = {
        "usage_high_water": 1,
        "usage_count": 1,
        "store_fingerprint": ("db", 7, 3, "2026-12-23T00:00:00", ""),
    }
    monkeypatch.setattr(
        storage_retention.task_store, "cost_ledger_marks", lambda _root: dict(marks)
    )
    first = storage_retention._lineage_change_mark(tmp_path)
    marks["usage_high_water"], marks["usage_count"] = 99, 99
    assert storage_retention._lineage_change_mark(tmp_path) == first
    marks["store_fingerprint"] = ("db", 8, 3, "2026-12-23T00:00:00", "")
    assert storage_retention._lineage_change_mark(tmp_path) != first
