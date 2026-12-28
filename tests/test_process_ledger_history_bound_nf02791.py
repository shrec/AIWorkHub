"""NF-2026-02791: rotated history converges to ``max_archive_bytes``.

Field evidence: 27 archives / 1076 MiB here (2.7 GB on a hosted repository)
against a 384 MiB bound, because an archive naming one non-terminal or
orphaned request was kept verbatim forever, and every reader fallback streamed
all of it. These tests pin the contract: once retention drains, the rotated
history fits the bound whatever the request states are; every projection a
reader takes (latest event per key, the request-event fold, the state rows,
the launcher's status) is unchanged for terminal AND live requests; a second
pass over the converged set rewrites nothing and keeps its checkpoints valid.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import pytest

from aiworkhub import process_event_ledger as ledger


ACTIVE = 4096
BUDGET = 20_000
UNBOUNDED = 10**12
LIVE = "live-00"
ORPHAN = "orphan-00"


@pytest.fixture(autouse=True)
def _clean_caches() -> Iterator[None]:
    def reset() -> None:
        ledger.reset_append_digest_cache()
        ledger.reset_request_event_cache()
        ledger.reset_latest_event_cache()
        ledger.reset_state_event_cache()

    reset()
    yield
    reset()


def _stamp(counter: int) -> str:
    return f"2026-12-17T00:00:00.{counter:06d}+00:00"


def _history() -> list[dict[str, Any]]:
    """Distinct rows: an orphan stuck in ``starting`` that lives only in the
    oldest archive, finished requests (one whose pid changes), a live request
    spanning the whole history, a notice, a repeated sparse error and closure
    rows."""

    events: list[dict[str, Any]] = []
    counter = 0

    def add(row: dict[str, Any]) -> None:
        nonlocal counter
        counter += 1
        events.append({**row, "timestamp": _stamp(counter)})

    add({"request_id": ORPHAN, "task_id": "NF-ORPHAN", "runner": "codex",
         "state": "starting", "metadata_path": "/m/orphan"})
    for index in range(8):
        request = f"done-{index:02d}"
        identity = {"request_id": request, "task_id": f"NF-DONE-{index}", "runner": "codex"}
        add({**identity, "state": "starting", "metadata_path": f"/m/{request}"})
        for step in range(24):
            pid = 2 if index == 2 and step >= 12 else 1
            add({**identity, "state": "running", "pid": pid, "progress": step, "pad": "p" * 120})
            if step % 3 == 0:
                add({"request_id": LIVE, "task_id": "NF-LIVE", "runner": "codex",
                     "state": "running", "progress": index * 100 + step, "pad": "l" * 120})
        if index == 1:
            add({"request_id": request, "event_kind": "runtime_notice", "notice": "n1"})
            add({"request_id": request, "error": "gc_failed"})
            add({"request_id": request, "error": "gc_failed"})
        if index == 3:
            add({**identity, "state": "needfix_closure_pending", "needfix_id": "NF-X"})
        if index == 5:
            add({**identity, "state": "needfix_closure_reconciled", "needfix_id": "NF-Y"})
        add({**identity, "state": "finished", "pid": 2 if index == 2 else 1,
             "progress": 24, "pad": "", "exit_code": 0})
    return events


def _tail() -> list[dict[str, Any]]:
    """Rows appended after the fold: the live and the orphan request go on."""

    return [
        {"request_id": LIVE, "task_id": "NF-LIVE", "state": "running", "progress": 999,
         "timestamp": _stamp(900_000)},
        {"request_id": ORPHAN, "event_kind": "runtime_notice", "notice": "late",
         "timestamp": _stamp(900_001)},
        {"request_id": LIVE, "task_id": "NF-LIVE", "state": "review_ready", "exit_code": 0,
         "timestamp": _stamp(900_002)},
    ]


_FOLDS: list[dict[str, Any]] = [
    {},
    {"replace": True},
    {"replace": True, "skip_event_kinds": ("runtime_notice",)},
    {"skip_event_kinds": ("runtime_notice",)},
    {"keep_fields": ("request_id", "state", "error")},
    {"replace": True, "keep_fields": ("request_id", "metadata_path")},
    {"drop_fields": ("pad",)},
    {"key_field": "task_id"},
    {"key_field": "task_id", "replace": True},
]


def _requests() -> list[str]:
    return sorted({row["request_id"] for row in _history()})


def _tasks() -> list[str]:
    return sorted({row["task_id"] for row in _history() if "task_id" in row})


def _archives(path: Path) -> list[Path]:
    return [item for item in ledger.ledger_paths(path) if item != path]


def _archive_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in _archives(path))


def _marks(path: Path) -> list[tuple[str, int, int]]:
    return [
        (item.name, item.stat().st_size, item.stat().st_mtime_ns)
        for item in _archives(path)
    ]


def _request_fold(rows: list[dict[str, Any]], *, replace: bool) -> dict[str, Any]:
    """The canonical fold of one request's own history (retention bookkeeping
    is never event data)."""

    folded: dict[str, Any] = {}
    for row in rows:
        row = {k: v for k, v in row.items() if k != ledger.COLLAPSED_COUNT_FIELD}
        folded = dict(row) if replace else {**folded, **row}
    return folded


def _manager(root: Path, log: Path) -> Any:
    from aiworkhub.process_launcher import ProcessManager

    def show_task(task_id: str) -> dict[str, Any]:
        raise RuntimeError(f"no task store in this test: {task_id}")

    return ProcessManager(
        repo=root,
        process_log_path=log,
        process_dir=root / f"{log.stem}-processes",
        show_task=show_task,
        isolation_enabled=False,
    )


def _assert_parity(bounded: Path, full: Path) -> None:
    requests = _requests()
    tasks = _tasks()
    for options in _FOLDS:
        assert ledger.latest_events(bounded, **options) == ledger.latest_events(
            full, **options
        ), options
        keys = tasks if options.get("key_field") == "task_id" else requests
        for key in keys:
            assert ledger.latest_event(bounded, key, **options) == ledger.latest_event(
                full, key, **options
            ), (options, key)
    kept = ledger.events_for_requests(bounded, requests)
    original = ledger.events_for_requests(full, requests)
    for request in requests:
        for replace in (False, True):
            assert _request_fold(kept[request], replace=replace) == _request_fold(
                original[request], replace=replace
            ), (request, replace)
        assert ledger.persisted_row_count(kept[request]) == ledger.persisted_row_count(
            original[request]
        ), request
        assert [
            row for row in kept[request] if row.get("state") in ledger.CLOSURE_EVENT_STATES
        ] == [
            row for row in original[request] if row.get("state") in ledger.CLOSURE_EVENT_STATES
        ], request
    assert ledger.closure_events(bounded) == ledger.closure_events(full)


def _assert_status_parity(bounded: Path, full: Path) -> None:
    """The launcher's status of every request. Last: a status call finalizes
    the orphan, appending a wall-clock row to each ledger."""

    requests = _requests()
    manager_full = _manager(full.parent, full)
    manager_kept = _manager(bounded.parent, bounded)
    for request in requests:
        status_kept = _stable(manager_kept.status(request))
        status_full = _stable(manager_full.status(request))
        assert status_kept == status_full, (request, _diff(status_kept, status_full))


# Wall-clock fields a status call stamps when it finalizes the orphaned
# ``starting`` request on each ledger; never read from history.
_WALL_CLOCK_FIELDS = frozenset({"finished_at", "timestamp", "finalization_duration_ms"})


def _stable(status: Mapping[str, Any]) -> dict[str, Any]:
    latest = status.get("latest_event")
    if not isinstance(latest, Mapping) or "finalization_duration_ms" not in latest:
        return dict(status)
    return {
        **status,
        "latest_event": {
            key: value for key, value in latest.items() if key not in _WALL_CLOCK_FIELDS
        },
    }


def _diff(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """The differing items of two (nested) status mappings, for a readable failure."""

    differing: dict[str, Any] = {}
    for key in sorted(set(left) | set(right)):
        mine, theirs = left.get(key), right.get(key)
        if isinstance(mine, Mapping) and isinstance(theirs, Mapping):
            nested = _diff(mine, theirs)
            if nested:
                differing[key] = nested
        elif mine != theirs:
            differing[key] = (mine, theirs)
    return differing


def _go_cold(path: Path) -> None:
    """Drop every in-memory projection and every persisted checkpoint and key
    index (never the retention manifest), so readers take their fallbacks."""

    ledger.reset_latest_event_cache()
    ledger.reset_request_event_cache()
    ledger.reset_state_event_cache()
    directory = ledger.checkpoint_dir(path)
    for item in directory.iterdir():
        if item.name != "retention.json" and item.is_file():
            item.unlink()


def _nothing_terminal(_requests: Mapping[str, frozenset[str]]) -> frozenset[str]:
    return frozenset()


def _drain(path: Path) -> int:
    passes = 0
    while ledger.enforce_archive_retention(
        path, max_archive_bytes=BUDGET, merge_bytes=ACTIVE
    ):
        passes += 1
        assert passes < 2000
    return passes


@pytest.fixture(params=["no_oracle", "nothing_terminal"])
def policy(request: pytest.FixtureRequest) -> Iterator[Callable[[Path], None]]:
    """No oracle at all, or one that never calls any request terminal."""

    registered: list[Path] = []

    def install(path: Path) -> None:
        if request.param == "nothing_terminal":
            ledger.register_archive_summary(path, _nothing_terminal, min_age_seconds=0)
            registered.append(path)

    yield install
    for path in registered:
        ledger.unregister_archive_summary(path)


def _build(path: Path, *, budget: int) -> None:
    for row in _history():
        ledger.append_event(path, row, max_active_bytes=ACTIVE, max_archive_bytes=budget)


def test_history_fits_the_bound_whatever_the_request_states(
    tmp_path: Path, policy: Callable[[Path], None]
) -> None:
    full = tmp_path / "full" / "process_events.jsonl"
    bounded = tmp_path / "bounded" / "process_events.jsonl"
    _build(full, budget=UNBOUNDED)
    policy(bounded)
    before = ledger.ledger_retention_stats()
    _build(bounded, budget=BUDGET)
    _drain(bounded)
    stats = ledger.ledger_retention_stats()

    # The byte bound is real: no oracle ever called a request terminal.
    assert _archive_bytes(full) > 3 * BUDGET
    assert _archive_bytes(bounded) <= BUDGET
    assert len(_archives(bounded)) < len(_archives(full))
    assert stats["folded"] > before["folded"]
    assert stats["summarized"] == before["summarized"]
    # The orphan and the live request were in the folded history.
    oldest = _archives(bounded)[0].read_bytes()
    assert ORPHAN.encode() in oldest and LIVE.encode() in oldest

    # Projection parity, warm and then from every fallback path.
    _assert_parity(bounded, full)
    _go_cold(bounded)
    _go_cold(full)
    _assert_parity(bounded, full)

    # The live and orphaned requests go on after the fold.
    for target, budget in ((full, UNBOUNDED), (bounded, BUDGET)):
        for row in _tail():
            ledger.append_event(
                target, row, max_active_bytes=ACTIVE, max_archive_bytes=budget
            )
    _assert_parity(bounded, full)
    _go_cold(bounded)
    _assert_parity(bounded, full)
    _assert_status_parity(bounded, full)


def test_converged_history_is_never_rewritten_and_keeps_its_checkpoints(
    tmp_path: Path,
) -> None:
    path = tmp_path / "process_events.jsonl"
    # A legacy backlog, written before any bound held.
    _build(path, budget=UNBOUNDED)
    assert _drain(path)
    assert _archive_bytes(path) <= BUDGET
    marks = _marks(path)

    # A cold read persists a checkpoint over the converged archives.
    _go_cold(path)
    expected = ledger.latest_events(path)
    loaded = ledger.latest_event_checkpoint_stats()

    # Passes with and without a registered policy change nothing at all.
    reads: list[str] = []
    original = ledger._summary_keep

    def spy(archive: Path, policy: Any) -> Any:
        reads.append(archive.name)
        return original(archive, policy)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ledger, "_summary_keep", spy)
        for registered in (False, True, False):
            if registered:
                ledger.register_archive_summary(path, _nothing_terminal, min_age_seconds=0)
            try:
                assert not ledger.enforce_archive_retention(
                    path, max_archive_bytes=BUDGET, merge_bytes=ACTIVE
                )
            finally:
                ledger.unregister_archive_summary(path)
            assert _marks(path) == marks
    assert reads == []

    # The checkpoint written before those passes still serves the next read.
    ledger.reset_latest_event_cache()
    assert ledger.latest_events(path) == expected
    after = ledger.latest_event_checkpoint_stats()
    assert after["loaded"] > loaded["loaded"]
    assert after["rejected"] == loaded["rejected"]


def test_reader_fallbacks_read_at_most_the_bounded_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "process_events.jsonl"
    _build(path, budget=UNBOUNDED)
    _drain(path)
    archives = {str(item) for item in _archives(path)}

    streamed: list[Path] = []
    plain = ledger._iter_ledger_file
    containing = ledger._stream_rows_containing

    def spy_plain(segment: Path) -> Iterator[dict[str, Any]]:
        streamed.append(segment)
        return plain(segment)

    def spy_containing(
        ledgers: list[Path], tokens: list[bytes]
    ) -> Iterator[dict[str, Any]]:
        streamed.extend(ledgers)
        return containing(ledgers, tokens)

    monkeypatch.setattr(ledger, "_iter_ledger_file", spy_plain)
    monkeypatch.setattr(ledger, "_stream_rows_containing", spy_containing)
    assert list(ledger.iter_events(path))
    rows = ledger._iter_events_containing(path, [ledger._json_token(LIVE)])
    assert rows is not None
    assert list(rows)
    monkeypatch.undo()

    read_archives = [item for item in streamed if str(item) in archives]
    assert read_archives
    for scan in (read_archives[: len(archives)], read_archives[len(archives):]):
        assert sum(item.stat().st_size for item in scan) <= BUDGET


def test_fold_merge_never_grows_past_merge_bytes(tmp_path: Path) -> None:
    """When the folded history alone stays over the bound, a fold merge must
    not rewrite the whole history on every rotation: one merge stays within
    ``merge_bytes``."""

    path = tmp_path / "process_events.jsonl"
    _build(path, budget=UNBOUNDED)
    passes = 0
    while ledger.enforce_archive_retention(path, max_archive_bytes=1, merge_bytes=ACTIVE):
        passes += 1
        assert passes < 2000
    assert ledger.ledger_retention_stats()["folded"]
    assert _archive_bytes(path) > ACTIVE  # the folded history is still over the bound
    assert max(item.stat().st_size for item in _archives(path)) <= ACTIVE


def test_a_wall_clock_that_steps_back_keeps_the_archives_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter(range(10_000))

    class Backwards(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 12, 28, tzinfo=tz) - timedelta(seconds=next(ticks))

    path = tmp_path / "process_events.jsonl"
    monkeypatch.setattr(ledger, "datetime", Backwards)
    _build(path, budget=UNBOUNDED)
    archives = _archives(path)
    assert len(archives) > 3
    assert ledger.latest_event(path, "done-05", replace=True)["state"] == "finished"
    rows = [line for item in archives for line in item.read_bytes().splitlines()]
    stamps = [json.loads(line)["timestamp"] for line in rows]
    assert stamps == sorted(stamps)
