"""NF-2026-02736: ledger readers read O(appended bytes), not O(file size).

Live workers append to ``process_events.jsonl`` continuously. The cold
latest-event rebuild cached its projection only when the ledger signature was
identical before and after the fold, so under appends nothing was cached and
every scan replayed the whole ledger; the cost ledger's process-event index
scanned the whole active file per refresh. These tests wrap ``Path.open`` and
count the bytes each call is handed from the active ledger file.
"""

from __future__ import annotations

import json
import os
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import cost_ledger
from aiworkhub import process_event_ledger as pel


_PADDING = "p" * 400
LAUNCHER = {
    "key_field": "request_id",
    "skip_event_kinds": ("runtime_notice",),
    "replace": True,
    "drop_fields": ("packet",),
}
KEEP_STATE = {
    "key_field": "request_id",
    "skip_event_kinds": (),
    "replace": False,
    "drop_fields": (),
    "keep_fields": ("state",),
}


class _CountingHandle:
    """Delegates to a real file handle and counts every byte it returns."""

    def __init__(self, handle: Any, counter: dict[str, int]) -> None:
        self._handle = handle
        self._counter = counter

    def _count(self, data: Any) -> Any:
        self._counter["bytes"] += len(data)
        return data

    def read(self, *args: Any) -> Any:
        return self._count(self._handle.read(*args))

    def readline(self, *args: Any) -> Any:
        return self._count(self._handle.readline(*args))

    def __iter__(self) -> "_CountingHandle":
        return self

    def __next__(self) -> Any:
        return self._count(next(self._handle))

    def __enter__(self) -> "_CountingHandle":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self._handle.close()
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


@pytest.fixture
def read_counter(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Bytes returned from any active ``process_events.jsonl`` handle."""

    counter = {"bytes": 0}
    original = Path.open

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = original(self, *args, **kwargs)
        if self.name == "process_events.jsonl":
            return _CountingHandle(handle, counter)
        return handle

    monkeypatch.setattr(Path, "open", counting_open)
    return counter


def _row(n: int) -> dict[str, Any]:
    kind = "runtime_notice" if n % 17 == 0 else "lifecycle"
    return {
        "request_id": f"req-{n % 120}",
        "task_id": f"T-{n % 120}",
        "state": ("starting", "running", "succeeded")[n % 3],
        "event_kind": kind,
        "seq": n,
        "packet": _PADDING,
    }


def _append(path: Path, rows: list[dict[str, Any]]) -> int:
    payload = "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as handle:  # builtin open: never counted
        handle.write(payload)
    return len(payload)


def _full_fold(path: Path, options: dict[str, Any]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in pel.iter_events(path):
        pel._merge_latest_row(
            latest,
            row,
            options["key_field"],
            skip_event_kinds=tuple(options["skip_event_kinds"]),
            replace=options["replace"],
            drop_fields=tuple(options["drop_fields"]),
            keep_fields=tuple(sorted(options.get("keep_fields", ()))),
        )
    return latest


def _latest(path: Path, options: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return pel.latest_events(path, **options)


def _measured(
    counter: dict[str, int], path: Path, options: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], int]:
    """One ``latest_events`` call and the active-file bytes it alone read
    (the reference ``_full_fold`` reads the file too, so it runs outside)."""

    counter["bytes"] = 0
    result = _latest(path, options)
    return result, counter["bytes"]


def _cache_key(path: Path, options: dict[str, Any]) -> Any:
    return pel._projection_key(
        path,
        key_field=options["key_field"],
        skip_event_kinds=tuple(options["skip_event_kinds"]),
        replace=options["replace"],
        drop_fields=tuple(options["drop_fields"]),
        keep_fields=tuple(options.get("keep_fields", ())),
    )


@pytest.mark.parametrize("options", [LAUNCHER, KEEP_STATE], ids=["replace", "keep"])
def test_second_latest_view_reads_only_appended_bytes(
    tmp_path: Path, read_counter: dict[str, int], options: dict[str, Any]
) -> None:
    path = tmp_path / "process_events.jsonl"
    _append(path, [_row(n) for n in range(2000)])
    file_size = path.stat().st_size

    result, cold = _measured(read_counter, path, options)
    assert result == _full_fold(path, options)
    assert cold >= file_size  # the cold read pays once

    appended = _append(path, [_row(n) for n in range(2000, 2050)])
    result, warm = _measured(read_counter, path, options)
    assert result == _full_fold(path, options)
    assert 0 < warm <= appended
    assert warm * 20 < file_size

    result, unchanged = _measured(read_counter, path, options)
    assert result == _full_fold(path, options)
    assert unchanged == 0


def _arm_racing_append(
    monkeypatch: pytest.MonkeyPatch, path: Path, rows: list[dict[str, Any]]
) -> dict[str, int]:
    """Append ``rows`` to ``path`` in the middle of the next fold."""

    original = pel._parse_jsonl_lines
    state = {"armed": 1, "appended": 0}

    def racing(lines: Any) -> Any:
        for count, row in enumerate(original(lines)):
            if count == 5 and state["armed"]:
                state["armed"] = 0
                state["appended"] = _append(path, rows)
            yield row

    monkeypatch.setattr(pel, "_parse_jsonl_lines", racing)
    return state


def test_cold_rebuild_racing_appends_still_caches(
    tmp_path: Path, read_counter: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "process_events.jsonl"
    _append(path, [_row(n) for n in range(1500)])
    expected_before = _full_fold(path, LAUNCHER)
    file_size = path.stat().st_size

    race = _arm_racing_append(monkeypatch, path, [_row(n) for n in range(1500, 1540)])
    # The cold fold is the projection as of the size it observed at start.
    assert _latest(path, LAUNCHER) == expected_before
    assert race["appended"] > 0
    assert _cache_key(path, LAUNCHER) in pel._LATEST_EVENT_CACHE

    result, warm = _measured(read_counter, path, LAUNCHER)
    assert result == _full_fold(path, LAUNCHER)
    assert 0 < warm <= race["appended"]
    assert warm * 20 < file_size


def test_incremental_read_racing_appends_still_caches(
    tmp_path: Path, read_counter: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "process_events.jsonl"
    _append(path, [_row(n) for n in range(1500)])
    file_size = path.stat().st_size
    _latest(path, LAUNCHER)

    first = _append(path, [_row(n) for n in range(1500, 1530)])
    race = _arm_racing_append(monkeypatch, path, [_row(n) for n in range(1530, 1560)])
    _result, racing = _measured(read_counter, path, LAUNCHER)
    # The incremental fold never fell back to a cold replay of the file.
    assert 0 < racing <= first
    assert race["appended"] > 0

    result, warm = _measured(read_counter, path, LAUNCHER)
    assert result == _full_fold(path, LAUNCHER)
    assert 0 < warm <= race["appended"]
    assert warm * 20 < file_size


def test_rotation_still_rebuilds_with_parity(tmp_path: Path) -> None:
    path = tmp_path / "process_events.jsonl"
    _append(path, [_row(n) for n in range(300)])
    _latest(path, LAUNCHER)
    os.replace(path, tmp_path / "process_events.20260101T000000.000000Z.jsonl")
    _append(path, [_row(n) for n in range(300, 360)])
    assert _latest(path, LAUNCHER) == _full_fold(path, LAUNCHER)


# --- cost ledger process-event index -----------------------------------------


def _reference_index(repo_root: Path) -> dict[tuple[str, str, str], dict[str, Any]]:
    """The pre-NF-02736 index: a forward pass over the whole file."""

    path = repo_root / cost_ledger._PROCESS_EVENTS_PATH
    events: dict[tuple[str, str, str], dict[str, Any]] = {}
    with open(path, "rb") as handle:
        for raw in deque(handle, maxlen=cost_ledger._PROCESS_EVENT_LIMIT):
            if cost_ledger._PROCESS_EVENT_TASK_MARK not in raw or not any(
                mark in raw for mark in cost_ledger._PROCESS_EVENT_REQUEST_MARKS
            ):
                continue
            try:
                event = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            task_id = str(event.get("task_id") or "")
            request_id = cost_ledger._request_identity(event)
            repository = cost_ledger._repository_identity(event, repo_root)
            if task_id and request_id and repository:
                identity = (repository, task_id, request_id)
                projected = cost_ledger._project_process_event(event)
                previous = events.get(identity)
                events[identity] = (
                    cost_ledger._merge_process_events(previous, projected)
                    if previous is not None
                    else projected
                )
    return events


def _cost_row(n: int) -> dict[str, Any]:
    return {
        "task_id": f"T-{n % 40}",
        "request_id": f"R-{n % 40}",
        "state": ("running", "succeeded")[n % 2],
        "total_tokens": n,
        "usage_observed": bool(n % 3),
        "stdout": _PADDING,
    }


@pytest.fixture
def small_window(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(cost_ledger, "_PROCESS_EVENT_LIMIT", 50)
    cost_ledger.reset_cost_ledger_cache()
    yield 50
    cost_ledger.reset_cost_ledger_cache()


def test_cost_ledger_index_rereads_only_appended_bytes(
    tmp_path: Path, read_counter: dict[str, int], small_window: int
) -> None:
    path = tmp_path / cost_ledger._PROCESS_EVENTS_PATH
    _append(path, [_cost_row(n) for n in range(2000)])
    file_size = path.stat().st_size
    line_bytes = len(json.dumps(_cost_row(1999))) + 1
    window_bytes = small_window * line_bytes

    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)
    # Cold: found backwards from EOF, never a forward scan from offset 0.
    cold_bound = (
        2 * window_bytes
        + cost_ledger._PROCESS_EVENT_TAIL_BLOCK
        + cost_ledger._PROCESS_EVENT_ANCHOR_BYTES
    )
    assert read_counter["bytes"] <= cold_bound
    assert read_counter["bytes"] * 4 < file_size

    appended = _append(path, [_cost_row(n) for n in range(2000, 2030)])
    read_counter["bytes"] = 0
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)
    assert read_counter["bytes"] <= appended + 2 * cost_ledger._PROCESS_EVENT_ANCHOR_BYTES
    assert cost_ledger.PROCESS_EVENT_CURSOR_STATS["incremental_reads"] == 1

    read_counter["bytes"] = 0
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)
    assert read_counter["bytes"] <= 2 * cost_ledger._PROCESS_EVENT_ANCHOR_BYTES
    assert cost_ledger.PROCESS_EVENT_CURSOR_STATS["unchanged"] == 1


def test_cost_ledger_index_partial_line_and_replacement_parity(
    tmp_path: Path, small_window: int
) -> None:
    path = tmp_path / cost_ledger._PROCESS_EVENTS_PATH
    _append(path, [_cost_row(n) for n in range(200)])
    half = json.dumps(_cost_row(200)).encode("utf-8")
    with open(path, "ab") as handle:
        handle.write(half[:20])
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)

    with open(path, "ab") as handle:
        handle.write(half[20:] + b"\n")
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)

    # A new inode (rotation/replace) restarts from a cold tail scan.
    replacement = path.with_name("replacement.jsonl")
    _append(replacement, [_cost_row(n) for n in range(500, 530)])
    os.replace(replacement, path)
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)
    assert cost_ledger.PROCESS_EVENT_CURSOR_STATS["cold_scans"] == 2


def test_cost_ledger_index_returns_fresh_rows(tmp_path: Path, small_window: int) -> None:
    path = tmp_path / cost_ledger._PROCESS_EVENTS_PATH
    _append(path, [_cost_row(n) for n in range(10)])
    first = cost_ledger._process_event_index(tmp_path)
    for event in first.values():
        event["state"] = "mutated"
    assert cost_ledger._process_event_index(tmp_path) == _reference_index(tmp_path)
