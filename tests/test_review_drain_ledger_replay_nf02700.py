"""NF-2026-02700: a review drain replays ledger appends, never the whole ledger.

Field evidence: the idle reconciler owner spent ~50% CPU in
``ReviewOrchestrator.drain -> _reconcile_launched_attempt ->
ProcessManager.status -> events_for_requests -> _rebuild_request_events``,
55.5% of busy samples inside ``_rows_containing`` -- a full-ledger rescan on
nearly every scan. These tests drive the drain's exact read shape (one
``status`` per launched attempt, appends between drains) through the real
``ProcessManager`` ledger path and count full-ledger passes with the ledger's
own ``request_event_cache_stats`` counters.

Measured cause (c): one ledger replayed appends fine ([24, 0, 0, 0] passes per
drain), but one owner drains every hosted project and each project ledger is
its own projection; with 10 ledgers the 8-entry cap evicted them round-robin,
so every drain was 10 cold projections rebuilt one key per status call
([240, 240, 240, 240]: 960 calls, 960 full passes, 40 cold). With the cap
fixed, the byte budget stays the memory bound and later drains cost nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_event_ledger as ledger
from aiworkhub import process_launcher

ATTEMPTS = 24
DRAINS = 4


@pytest.fixture(autouse=True)
def _clean_cache():
    ledger.reset_request_event_cache()
    yield
    ledger.reset_request_event_cache()


class _LedgerReader:
    """``ProcessManager``'s own request-history read path, without a host."""

    _request_events = process_launcher.ProcessManager._request_events
    _request_events_batch = process_launcher.ProcessManager._request_events_batch

    def __init__(self, path: Path) -> None:
        self.process_log_path = path


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _attempt_ids(project: int) -> list[str]:
    return [f"p{project:02d}-reviewer-{index:02d}" for index in range(ATTEMPTS)]


def _seed(path: Path, project: int) -> list[str]:
    ids = _attempt_ids(project)
    rows: list[dict[str, Any]] = []
    for index, request_id in enumerate(ids):
        rows.append({"request_id": request_id, "state": "starting", "seq": 0, "packet": "p" * 512})
        rows.append({"request_id": request_id, "state": "launched", "seq": 1, "pid": 1000 + index})
        # Unrelated history the drain never asks about: what makes a rescan
        # cost the whole ledger rather than the attempts' own rows.
        for noise in range(8):
            rows.append({"request_id": f"p{project:02d}-done-{index:02d}-{noise}", "state": "done"})
    rows.append({"request_id": ids[0], "state": "launch_failed", "seq": 2, "error": "boom"})
    _write(path, rows)
    return ids


def _append_between_drains(path: Path, ids: list[str], drain: int) -> None:
    rows: list[dict[str, Any]] = [
        {"request_id": f"other-{drain}-{index}", "state": "running"} for index in range(5)
    ]
    rows.extend(
        {"request_id": request_id, "event_kind": "runtime_notice", "seq": 10 + drain}
        for request_id in ids[::3]
    )
    _write(path, rows)


def _drive(paths: list[Path]) -> tuple[list[int], dict[str, int], dict[Path, dict[str, Any]]]:
    """K drains over every project's M launched attempts, one status each."""

    ids = {path: _seed(path, project) for project, path in enumerate(paths)}
    readers = {path: _LedgerReader(path) for path in paths}
    per_drain: list[int] = []
    answers: dict[Path, dict[str, Any]] = {}
    for drain in range(DRAINS):
        if drain:
            for path in paths:
                _append_between_drains(path, ids[path], drain)
        before = ledger.request_event_cache_stats().get("full_scan", 0)
        for path in paths:
            answers[path] = {
                request_id: readers[path]._request_events(request_id)
                for request_id in ids[path]
            }
        per_drain.append(ledger.request_event_cache_stats().get("full_scan", 0) - before)
    return per_drain, ledger.request_event_cache_stats(), answers


def _cold(path: Path, request_ids: list[str]) -> str:
    ledger.reset_request_event_cache()
    try:
        return json.dumps(ledger.events_for_requests(path, request_ids), sort_keys=True)
    finally:
        ledger.reset_request_event_cache()


@pytest.mark.parametrize("projects", [1, 10], ids=["one_ledger", "hosted_projects"])
def test_review_drains_replay_appends_without_full_ledger_rescans(
    tmp_path: Path, projects: int
) -> None:
    paths = [tmp_path / f"project-{index}" / "process_events.jsonl" for index in range(projects)]

    per_drain, stats, answers = _drive(paths)

    # The first drain meets every attempt for the first time; every later
    # drain only folds the appended bytes.
    assert per_drain[0] == projects * ATTEMPTS, (per_drain, stats)
    assert per_drain[1:] == [0] * (DRAINS - 1), (per_drain, stats)
    assert stats.get("cold") == projects, stats
    assert stats.get("replay_hit", 0) >= projects * (DRAINS - 1), stats
    for reason in ("replay_refused", "keys_trimmed", "entry_evicted", "projection_dropped"):
        assert stats.get(reason, 0) == 0, (reason, stats)
    for project, path in enumerate(paths):
        ids = _attempt_ids(project)
        assert json.dumps(answers[path], sort_keys=True) == _cold(path, ids)


def test_byte_budget_eviction_costs_one_pass_per_ledger_not_one_per_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the shared byte budget cannot hold every hosted ledger, LRU
    round-robin must evict -- but re-collecting an evicted ledger costs one
    pass for all its remembered keys, never one pass per later status call
    (which would repeat drain 0's 240 passes on every drain)."""

    probe = tmp_path / "probe" / "process_events.jsonl"
    ledger.events_for_requests(probe, _seed(probe, 99))
    one_ledger = ledger.request_event_cache_stats()["estimated_bytes"]
    assert one_ledger > 0
    ledger.reset_request_event_cache()
    monkeypatch.setattr(ledger, "_REQUEST_EVENT_CACHE_MAX_BYTES", one_ledger * 5)

    projects = 10
    paths = [tmp_path / f"project-{index}" / "process_events.jsonl" for index in range(projects)]
    per_drain, stats, answers = _drive(paths)

    assert per_drain[0] == projects * ATTEMPTS, (per_drain, stats)
    assert per_drain[1:] == [projects] * (DRAINS - 1), (per_drain, stats)
    assert stats.get("entry_evicted", 0) > 0, stats
    assert stats.get("estimated_bytes", 0) <= one_ledger * 5, stats
    for project, path in enumerate(paths):
        ids = _attempt_ids(project)
        assert json.dumps(answers[path], sort_keys=True) == _cold(path, ids)


def test_status_batches_after_the_first_call_never_rescan(tmp_path: Path) -> None:
    """One ``ProcessManager`` batch per project, then K single-key drains with
    appends between them: zero full-ledger passes after that first call."""

    paths = [tmp_path / f"project-{index}" / "process_events.jsonl" for index in range(10)]
    ids = {path: _seed(path, project) for project, path in enumerate(paths)}
    readers = {path: _LedgerReader(path) for path in paths}
    for path in paths:
        readers[path]._request_events_batch(ids[path])
    primed = ledger.request_event_cache_stats()
    assert primed.get("full_scan") == len(paths), primed

    answers: dict[Path, dict[str, Any]] = {}
    for drain in range(1, DRAINS + 1):
        for path in paths:
            _append_between_drains(path, ids[path], drain)
        for path in paths:
            answers[path] = {
                request_id: readers[path]._request_events(request_id)
                for request_id in ids[path]
            }

    stats = ledger.request_event_cache_stats()
    assert stats.get("full_scan") == primed.get("full_scan"), stats
    assert stats.get("calls") == len(paths) * (1 + DRAINS * ATTEMPTS), stats
    for path in paths:
        assert json.dumps(answers[path], sort_keys=True) == _cold(path, ids[path])
