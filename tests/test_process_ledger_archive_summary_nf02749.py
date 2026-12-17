"""NF-2026-02749: rotated archives whose requests are all terminal are summarized.

Field evidence: 42 archives / ~2.1 GB on a hosted project and 26 archives /
1.2 GB plus 430 MB of checkpoints in the self-hosting repo, because NF-2026-02443
retention only ever dropped timestamp-only duplicates. These tests pin the
contract: terminal-only archives beyond the budget shrink to a summary every
reader answers identically from, an archive holding a non-terminal request is
never touched, and a crash between publish and retire leaves readers exact.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

import pytest

from aiworkhub import process_event_ledger as ledger


ACTIVE = 8192
# Rows are at most ~320 bytes, so every archive is over ACTIVE - 320 bytes:
# the newest three always fit the budget and four never do, leaving at least
# BUDGET - 3 * ACTIVE (~6 KB) for the summaries of everything older.
BUDGET = 31_000
UNBOUNDED = 10**12
LIVE_REQUEST = "live-00"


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


@pytest.fixture
def summarize() -> Iterator[Callable[[Path], list[Mapping[str, frozenset[str]]]]]:
    """Register a task-store stand-in for a ledger; unregistered afterwards."""

    registered: list[Path] = []

    def register(path: Path) -> list[Mapping[str, frozenset[str]]]:
        calls: list[Mapping[str, frozenset[str]]] = []

        def oracle(requests: Mapping[str, frozenset[str]]) -> frozenset[str]:
            calls.append(dict(requests))
            return frozenset(
                request
                for request, tasks in requests.items()
                if tasks and all(task.startswith("NF-DONE-") for task in tasks)
            )

        ledger.register_archive_summary(path, oracle, min_age_seconds=0)
        registered.append(path)
        return calls

    yield register
    for path in registered:
        ledger.unregister_archive_summary(path)


def _stamp(counter: int) -> str:
    return f"2026-12-01T00:00:00.{counter:06d}+00:00"


def _history(*, live: bool) -> list[dict[str, Any]]:
    """Distinct rows only (compaction alone removes nothing): each finished
    request runs, sometimes notices, repeats a sparse error or records a
    closure, then finishes; one never-finished request is interleaved."""

    events: list[dict[str, Any]] = []
    counter = 0

    def add(row: dict[str, Any]) -> None:
        nonlocal counter
        counter += 1
        events.append({**row, "timestamp": _stamp(counter)})

    for index in range(6):
        request = f"done-{index:02d}"
        identity = {"request_id": request, "task_id": f"NF-DONE-{index}", "runner": "codex"}
        # ``metadata_path`` is carried by this row only: the merge fold keeps
        # it, so a summary must keep this row.
        add({**identity, "state": "starting", "pid": 1, "metadata_path": f"/m/{request}"})
        for step in range(40):
            add({**identity, "state": "running", "pid": 1, "progress": step, "pad": "p" * 150})
            if live and index == 1 and step % 2 == 0:
                add({"request_id": LIVE_REQUEST, "task_id": "NF-LIVE", "state": "running",
                     "progress": step, "pad": "l" * 150})
        if index == 1:
            add({"request_id": request, "event_kind": "runtime_notice", "notice": f"n{index}"})
            # A repeated sparse error: the launcher's lineage fold reads the
            # repeat as ``retention_error``, so both rows always stay.
            add({"request_id": request, "error": "gc_failed"})
            add({"request_id": request, "error": "gc_failed"})
        if index == 3:
            add({**identity, "state": "needfix_closure_pending", "needfix_id": "NF-X"})
        add({**identity, "state": "finished", "pid": 1, "progress": 40, "pad": "", "exit_code": 0})
    return events


def _build(path: Path, *, live: bool, budget: int) -> None:
    for row in _history(live=live):
        ledger.append_event(path, row, max_active_bytes=ACTIVE, max_archive_bytes=budget)


def _drain(path: Path, *, budget: int) -> None:
    calls = 0
    while ledger._apply_archive_retention(
        path, max_archive_bytes=budget, merge_bytes=ACTIVE
    ):
        calls += 1
        assert calls < 1000


def _archives(path: Path) -> list[Path]:
    return [item for item in ledger.ledger_paths(path) if item != path]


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


def _requests(*, live: bool) -> list[str]:
    return sorted({row["request_id"] for row in _history(live=live)})


def _tasks(*, live: bool) -> list[str]:
    return sorted({row["task_id"] for row in _history(live=live) if "task_id" in row})


def _closure_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("state") in ledger.CLOSURE_EVENT_STATES]


def _assert_readers_match(bounded: Path, full: Path, *, live: bool) -> None:
    requests = _requests(live=live)
    tasks = _tasks(live=live)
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
        assert _closure_rows(kept[request]) == _closure_rows(original[request]), request
        assert ledger.persisted_row_count(kept[request]) == len(original[request]), request
    assert ledger.closure_events(bounded) == ledger.closure_events(full)


def test_terminal_archives_are_summarized_and_readers_are_unchanged(
    tmp_path: Path, summarize: Callable[[Path], list[Mapping[str, frozenset[str]]]]
) -> None:
    full = tmp_path / "full" / "process_events.jsonl"
    bounded = tmp_path / "bounded" / "process_events.jsonl"
    _build(full, live=True, budget=UNBOUNDED)
    calls = summarize(bounded)
    before = ledger.ledger_retention_stats()
    _build(bounded, live=True, budget=BUDGET)
    _drain(bounded, budget=BUDGET)
    stats = ledger.ledger_retention_stats()

    # (a) terminal-only archives beyond the budget are summarized; the held
    # ones are then folded too (NF-2026-02791), so all history fits the budget.
    assert stats["summarized"] > before["summarized"]
    assert stats["summary_held"] > before["summary_held"]
    assert any(LIVE_REQUEST in call for call in calls)
    archives = _archives(bounded)
    full_total = sum(item.stat().st_size for item in _archives(full))
    assert sum(item.stat().st_size for item in archives) <= BUDGET < full_total
    assert len(archives) < len(_archives(full))

    # (c) NF-2026-02791: a held archive is no longer kept verbatim forever (that
    # was the unbounded growth); the readers below still answer exactly.

    # (b) every reader answers exactly as from the unsummarized history.
    _assert_readers_match(bounded, full, live=True)
    # The old requests now exist only as summaries.
    full_rows = ledger.events_for_requests(full, ["done-00"])["done-00"]
    kept_rows = ledger.events_for_requests(bounded, ["done-00"])["done-00"]
    assert len(kept_rows) < len(full_rows)

    # The launcher's status (event_count included) is unchanged too.
    manager_full = _manager(tmp_path / "full", full)
    manager_kept = _manager(tmp_path / "bounded", bounded)
    for request in _requests(live=True):
        assert manager_kept.status(request) == manager_full.status(request), request


def test_all_terminal_history_drops_under_budget(
    tmp_path: Path, summarize: Callable[[Path], list[Mapping[str, frozenset[str]]]]
) -> None:
    full = tmp_path / "full" / "process_events.jsonl"
    bounded = tmp_path / "bounded" / "process_events.jsonl"
    _build(full, live=False, budget=UNBOUNDED)
    summarize(bounded)
    _build(bounded, live=False, budget=BUDGET)
    _drain(bounded, budget=BUDGET)
    assert sum(item.stat().st_size for item in _archives(full)) > 2 * BUDGET
    assert sum(item.stat().st_size for item in _archives(bounded)) <= BUDGET
    _assert_readers_match(bounded, full, live=False)

    # Idempotent: a further pass reads and rewrites nothing.
    marks = [(item.name, item.stat().st_mtime_ns) for item in _archives(bounded)]
    assert not ledger._apply_archive_retention(
        bounded, max_archive_bytes=BUDGET, merge_bytes=ACTIVE
    )
    assert [(item.name, item.stat().st_mtime_ns) for item in _archives(bounded)] == marks


def test_without_an_oracle_or_with_a_failing_one_nothing_is_summarized(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "plain" / "process_events.jsonl"
    failing = tmp_path / "failing" / "process_events.jsonl"

    def broken(_requests: Mapping[str, frozenset[str]]) -> frozenset[str]:
        raise RuntimeError("task store unavailable")

    before = ledger.ledger_retention_stats()["summarized"]
    _build(plain, live=False, budget=BUDGET)
    ledger.register_archive_summary(failing, broken, min_age_seconds=0)
    try:
        _build(failing, live=False, budget=BUDGET)
        _drain(failing, budget=BUDGET)
    finally:
        ledger.unregister_archive_summary(failing)
    _drain(plain, budget=BUDGET)
    assert ledger.ledger_retention_stats()["summarized"] == before
    expected = len([row for row in _history(live=False) if row["request_id"] == "done-00"])
    for path in (plain, failing):
        rows = ledger.events_for_requests(path, ["done-00"])["done-00"]
        assert ledger.persisted_row_count(rows) == expected
        # NF-2026-02791: the forced fold (no oracle verdict) bounds history now.
        assert sum(item.stat().st_size for item in _archives(path)) <= BUDGET


def test_young_archives_are_never_summarized(tmp_path: Path) -> None:
    path = tmp_path / "process_events.jsonl"
    ledger.register_archive_summary(
        path, lambda requests: frozenset(requests), min_age_seconds=3600
    )
    before = ledger.ledger_retention_stats()["summarized"]
    try:
        _build(path, live=False, budget=BUDGET)
    finally:
        ledger.unregister_archive_summary(path)
    assert ledger.ledger_retention_stats()["summarized"] == before
    for name in (item.name for item in _archives(path)):
        assert ledger._archive_rotated_at(name) is not None
    rows = ledger.events_for_requests(path, ["done-00"])["done-00"]
    # Counted, not listed: the age-free forced fold (NF-2026-02791) may fold them.
    assert ledger.persisted_row_count(rows) == len(
        [row for row in _history(live=False) if row["request_id"] == "done-00"]
    )
    assert ledger._archive_rotated_at("process_events.not-a-stamp.jsonl") is None


def test_crash_between_publish_and_retire_keeps_readers_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    summarize: Callable[[Path], list[Mapping[str, frozenset[str]]]],
) -> None:
    full = tmp_path / "full" / "process_events.jsonl"
    bounded = tmp_path / "bounded" / "process_events.jsonl"
    _build(full, live=True, budget=UNBOUNDED)
    summarize(bounded)

    # The merge target is published, then retiring its older members fails
    # (as if the process died between publish and unlink).
    monkeypatch.setattr(ledger, "_retire_member", lambda _member: False)
    _build(bounded, live=True, budget=BUDGET)
    _drain(bounded, budget=BUDGET)
    pending = ledger._load_retention_manifest(bounded)["pending"]
    assert pending is not None
    stranded = [bounded.with_name(name) for name in pending["members"]]
    assert all(item.exists() for item in stranded)
    listed = {item.name for item in ledger.ledger_paths(bounded)}
    assert not listed & set(pending["members"])
    _assert_readers_match(bounded, full, live=True)

    # The next rotation finishes the retire; the members, and every key
    # index or checkpoint naming a retired archive, are gone.
    monkeypatch.undo()
    _drain(bounded, budget=BUDGET)
    assert ledger._load_retention_manifest(bounded)["pending"] is None
    assert not any(item.exists() for item in stranded)
    # The crash-state reads persisted key indexes and checkpoints over the
    # archives of that moment; none that names a retired archive survives.
    present = {item.name for item in ledger.ledger_paths(bounded)}
    directory = ledger.checkpoint_dir(bounded)
    for item in directory.iterdir():
        if item.name.endswith(".keyidx"):
            assert item.name.rsplit(".", 2)[0] in present, item.name
        elif ledger._CHECKPOINT_FILE_NAME.fullmatch(item.name):
            header = json.loads(item.read_bytes().split(b"\n", 1)[0])
            assert {entry[0] for entry in header["covers"]} <= present, item.name
    ledger.reset_latest_event_cache()
    ledger.reset_request_event_cache()
    ledger.reset_state_event_cache()
    _assert_readers_match(bounded, full, live=True)


def test_summary_retires_the_indexes_naming_a_rewritten_archive(
    tmp_path: Path, summarize: Callable[[Path], list[Mapping[str, frozenset[str]]]]
) -> None:
    path = tmp_path / "process_events.jsonl"
    # History first, with no policy: nothing beyond pure duplicates changes.
    _build(path, live=False, budget=BUDGET)
    # Readers persist a key index per archive and a checkpoint per fold.
    ledger.latest_event(path, "done-00")
    ledger.latest_events(path)
    directory = ledger.checkpoint_dir(path)
    indexed = {
        item.name.rsplit(".", 2)[0]
        for item in directory.iterdir()
        if item.name.endswith(".keyidx")
    }
    assert indexed
    summarize(path)
    _drain(path, budget=BUDGET)
    present = {
        item.name: [item.stat().st_size, item.stat().st_mtime_ns]
        for item in _archives(path)
    }
    for item in directory.iterdir():
        if item.name.endswith(".keyidx"):
            # Only indexes of archives the summary never rewrote survive.
            assert item.name.rsplit(".", 2)[0] in present, item.name
    manifest = ledger._load_retention_manifest(path)
    assert manifest["summarized"]
    for name in manifest["summarized"]:
        assert not any(
            item.name.startswith(f"{name}.") and item.name.endswith(".keyidx")
            for item in directory.iterdir()
        ), name


def test_janitor_pass_drains_a_backlog_without_a_rotation(
    tmp_path: Path, summarize: Callable[[Path], list[Mapping[str, frozenset[str]]]]
) -> None:
    full = tmp_path / "full" / "process_events.jsonl"
    bounded = tmp_path / "bounded" / "process_events.jsonl"
    _build(full, live=False, budget=UNBOUNDED)
    # A legacy backlog: written before any policy existed.
    _build(bounded, live=False, budget=UNBOUNDED)
    assert not ledger.enforce_archive_retention(tmp_path / "absent" / "process_events.jsonl")
    summarize(bounded)
    passes = 0
    while ledger.enforce_archive_retention(
        bounded, max_archive_bytes=BUDGET, merge_bytes=ACTIVE
    ):
        passes += 1
        assert passes < 1000
    assert passes
    assert sum(item.stat().st_size for item in _archives(bounded)) <= BUDGET
    _assert_readers_match(bounded, full, live=False)


def _manager(tmp_path: Path, log: Path) -> Any:
    from aiworkhub.process_launcher import ProcessManager

    def show_task(task_id: str) -> dict[str, Any]:
        raise RuntimeError(f"no task store in this test: {task_id}")

    return ProcessManager(
        repo=tmp_path,
        process_log_path=log,
        process_dir=tmp_path / f"{log.stem}-processes",
        show_task=show_task,
        isolation_enabled=False,
    )
