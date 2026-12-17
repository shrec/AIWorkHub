"""NF-2026-02748: an idle server must not re-read every rotated archive.

Measured on a hosted Linux project (0.13.35/0.13.36): with 42 rotated
archives (~2.1 GB) an idle MCP server opened every archive at once and read it
from byte 0 about every 10 s (fds 66 -> 12 -> 66), and review calls paid the
same pass (16-47 minutes). Only ``iter_events``' spill heap merge opens every
segment at once, and one spill segment -- spills are never removed -- turned
every incremental reader off: archive checkpoints, key indexes, the state and
request projections and the warm append replay all refused it.

Pinned here on a ledger of N archives with spill rows that land inside an
archive and inside the active file: after the first (cold) call, a second
identical call, an idle tick after an append, and a cold restart with every
in-memory cache dropped open no rotated archive, and every answer equals the
full ``iter_events`` replay.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_event_ledger as pel

ARCHIVES = 5
ROWS = 12
STATES = (
    "starting",
    "running",
    "needfix_closure_pending",
    "needfix_closure_reconciled",
    "finished",
)
FOLDS: dict[str, dict[str, Any]] = {
    "merge": {
        "key_field": "request_id",
        "skip_event_kinds": (),
        "replace": False,
        "drop_fields": (),
    },
    # The launcher's request projection: on the hosted ledger it never fits
    # the in-memory bound, so every read of it is a cold rebuild.
    "launcher": {
        "key_field": "request_id",
        "skip_event_kinds": ("runtime_notice",),
        "replace": True,
        "drop_fields": ("packet",),
    },
    "keep": {
        "key_field": "request_id",
        "skip_event_kinds": (),
        "replace": False,
        "drop_fields": (),
        "keep_fields": ("request_id", "seal"),
    },
}
REQUESTS = [f"req-{number}" for number in range(4)] + ["req-spill", "absent"]
# The canonical replay, captured before any test forbids it for the readers.
_ITER_EVENTS = pel.iter_events


def _reset_all() -> None:
    pel.reset_latest_event_cache()
    pel.reset_state_event_cache()
    pel.reset_request_event_cache()
    pel.reset_merge_plan_cache()


@pytest.fixture(autouse=True)
def _cold(monkeypatch: pytest.MonkeyPatch):
    _reset_all()
    # No projection is retained in memory, exactly like the hosted launcher
    # projection: every latest-events read is a cold rebuild.
    monkeypatch.setattr(pel, "_LATEST_EVENT_CACHE_MAX_BYTES", 1)
    yield
    _reset_all()


class _CountingHandle:
    """One opened file whose reads (bytes, or characters in text mode) are
    added to ``sink[name]``."""

    def __init__(self, handle: Any, sink: dict[str, int], name: str) -> None:
        self._handle = handle
        self._sink = sink
        self._name = name
        sink.setdefault(name, 0)

    def _count(self, data: Any) -> Any:
        self._sink[self._name] += len(data)
        return data

    def __enter__(self) -> _CountingHandle:
        self._handle.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._handle.__exit__(*exc)

    def __iter__(self) -> _CountingHandle:
        return self

    def __next__(self) -> Any:
        return self._count(next(self._handle))

    def read(self, *args: Any) -> Any:
        return self._count(self._handle.read(*args))

    def readline(self, *args: Any) -> Any:
        return self._count(self._handle.readline(*args))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)


@pytest.fixture
def archive_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Bytes read per rotated archive while the mapping is live."""

    reads: dict[str, int] = {}
    real_open = Path.open

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        handle = real_open(self, *args, **kwargs)
        if self.name.startswith("process_events.2026") and self.name.endswith(".jsonl"):
            return _CountingHandle(handle, reads, self.name)
        return handle

    monkeypatch.setattr(Path, "open", counting_open)
    return reads


def _stamp(minute: int, second: float) -> str:
    return f"2026-01-01T00:{minute:02d}:{second:09.6f}Z"


def _row(minute: int, index: int, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        # Every third row belongs to a request nobody asks for, so a keyed
        # lookup through the key index reads well under a whole archive.
        "request_id": f"req-{index % 4}" if index % 3 else f"other-{minute}-{index}",
        "state": STATES[index % len(STATES)],
        "seq": f"{minute}-{index}",
        "packet": "p" * 32,
        "timestamp": _stamp(minute, index),
    }
    if index % 5 == 0:
        row["seal"] = {"minute": minute}
    if index % 7 == 3:
        row["event_kind"] = "runtime_notice"
    row.update(extra)
    return row


def _line(row: dict[str, Any]) -> bytes:
    return (json.dumps(row, sort_keys=True) + "\n").encode("utf-8")


def _archive_name(index: int) -> str:
    return f"process_events.20260101T0000{index:02d}.000000Z.1.{index:08x}.jsonl"


def _build(root: Path) -> Path:
    directory = root / "logs"
    directory.mkdir(parents=True)
    for archive in range(ARCHIVES):
        payload = b"".join(_line(_row(archive, index)) for index in range(ROWS))
        (directory / _archive_name(archive)).write_bytes(payload + b"{not json\n")
    path = directory / "process_events.jsonl"
    path.write_bytes(b"".join(_line(_row(30, index)) for index in range(ROWS)))
    return path


def _spill(path: Path, tag: str, row: dict[str, Any]) -> None:
    name = f"process_events.spill.20260101T000000.000000Z.1.{tag}.jsonl"
    path.with_name(name).write_bytes(_line(row))


def _append(path: Path, row: dict[str, Any]) -> None:
    with path.open("ab") as handle:
        handle.write(_line(row))


def _spilled_ledger(root: Path) -> Path:
    path = _build(root)
    # Lands inside archive 2 (before its row 6) and overlays req-1's seal.
    _spill(
        path,
        "a",
        _row(
            2,
            5,
            seq="spill-a",
            request_id="req-1",
            state="needfix_closure_pending",
            timestamp=_stamp(2, 5.5),
            seal={"spill": True},
        ),
    )
    # Lands inside the active file (before its row 4).
    _spill(
        path,
        "b",
        _row(
            30,
            3,
            seq="spill-b",
            request_id="req-spill",
            state="needfix_closure_reconciled",
            timestamp=_stamp(30, 3.5),
        ),
    )
    return path


def _reference_fold(rows: list[dict[str, Any]], options: dict[str, Any]) -> dict[str, Any]:
    keep = tuple(sorted(set(options.get("keep_fields", ()))))
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        pel._merge_latest_row(
            latest,
            row,
            options["key_field"],
            skip_event_kinds=options["skip_event_kinds"],
            replace=options["replace"],
            drop_fields=options["drop_fields"],
            keep_fields=keep,
        )
    return latest


def _expected(path: Path) -> dict[str, Any]:
    """Every answer derived from one canonical full replay (the reference)."""

    rows = list(_ITER_EVENTS(path))
    expected: dict[str, Any] = {
        name: _reference_fold(rows, options) for name, options in FOLDS.items()
    }
    expected["closure"] = [
        row for row in rows if row.get("state") in pel.CLOSURE_EVENT_STATES
    ]
    expected["requests"] = {
        key: [row for row in rows if row.get("request_id") == key] for key in REQUESTS
    }
    merge = expected["merge"]
    expected["single"] = {key: merge.get(key) for key in REQUESTS}
    return expected


def _folds(path: Path) -> dict[str, Any]:
    """What an idle reconciler tick reads: the latest-row folds (the launcher
    projection among them) and the closure rows."""

    answers: dict[str, Any] = {
        name: pel.latest_events(path, **options) for name, options in FOLDS.items()
    }
    answers["closure"] = pel.closure_events(path)
    return answers


def _keyed(path: Path) -> dict[str, Any]:
    """Per-request reads: the review path's request histories and lookups."""

    return {
        "requests": pel.events_for_requests(path, REQUESTS),
        "single": {key: pel.latest_event(path, key) for key in REQUESTS},
    }


def _answers(path: Path) -> dict[str, Any]:
    return {**_folds(path), **_keyed(path)}


def _subset(expected: dict[str, Any], names: Any) -> dict[str, Any]:
    return {name: expected[name] for name in names}


def _assert_keyed_reads_only_key_lines(
    path: Path, expected: dict[str, Any], reads: dict[str, int]
) -> None:
    """One batched request read touches only the asked keys' own lines (the
    persisted key index, NF-2026-00966), never an archive from byte 0 to its
    end; single-key lookups answer exactly."""

    reads.clear()
    assert pel.events_for_requests(path, REQUESTS) == expected["requests"]
    for name, count in reads.items():
        assert count < path.with_name(name).stat().st_size, name
    assert {key: pel.latest_event(path, key) for key in REQUESTS} == expected["single"]


def _forbid_full_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(_path: Path) -> Any:
        raise AssertionError("a settled spill ledger must not heap-merge every segment")

    monkeypatch.setattr(pel, "iter_events", forbidden)


def test_spills_really_reorder_the_history(tmp_path: Path) -> None:
    path = _spilled_ledger(tmp_path)
    order = [row["seq"] for row in _ITER_EVENTS(path)]
    assert order.index("2-5") < order.index("spill-a") < order.index("2-6")
    assert order.index("30-3") < order.index("spill-b") < order.index("30-4")


def test_second_call_idle_tick_and_restart_read_no_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_reads: dict[str, int]
) -> None:
    path = _spilled_ledger(tmp_path)
    expected = _expected(path)
    _forbid_full_replay(monkeypatch)

    archive_reads.clear()
    assert _answers(path) == expected
    assert sum(archive_reads.values()) > 0, "the cold call builds per-archive state"
    assert pel.merge_plan_stats().get("planned", 0) > 0

    # A second identical call.
    archive_reads.clear()
    assert _answers(path) == expected
    assert sum(archive_reads.values()) == 0

    # An idle periodic tick after a worker appended to the active file.
    _append(path, _row(30, 20, state="needfix_closure_pending", request_id="req-2"))
    expected = _expected(path)
    archive_reads.clear()
    assert _answers(path) == expected
    assert sum(archive_reads.values()) == 0

    # A cold restart: every in-memory cache dropped, persisted state kept.
    _reset_all()
    archive_reads.clear()
    assert _folds(path) == _subset(expected, (*FOLDS, "closure"))
    assert sum(archive_reads.values()) == 0
    _assert_keyed_reads_only_key_lines(path, expected, archive_reads)


def test_spill_after_every_active_row_stays_exact_and_archive_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, archive_reads: dict[str, int]
) -> None:
    path = _spilled_ledger(tmp_path)
    _spill(
        path,
        "c",
        _row(59, 1, seq="spill-c", request_id="req-0", timestamp=_stamp(59, 0)),
    )
    expected = _expected(path)
    _forbid_full_replay(monkeypatch)
    assert _answers(path) == expected

    archive_reads.clear()
    assert _answers(path) == expected
    assert sum(archive_reads.values()) == 0

    # The next active row orders after the pending spill: the spill is placed
    # before it, and appended bytes are the whole delta again.
    _append(path, _row(59, 30, seq="after-c", request_id="req-0"))
    expected = _expected(path)
    order = [row["seq"] for row in expected["requests"]["req-0"]]
    assert order.index("spill-c") < order.index("after-c")
    archive_reads.clear()
    assert _folds(path) == _subset(expected, (*FOLDS, "closure"))
    assert sum(archive_reads.values()) == 0
    _assert_keyed_reads_only_key_lines(path, expected, archive_reads)

    archive_reads.clear()
    _append(path, _row(59, 40, seq="later", request_id="req-3"))
    assert _answers(path) == _expected_quiet(path, archive_reads)
    assert sum(archive_reads.values()) == 0


def _expected_quiet(path: Path, reads: dict[str, int]) -> dict[str, Any]:
    """The reference answer, without counting its own full replay."""

    before = dict(reads)
    expected = _expected(path)
    reads.clear()
    reads.update(before)
    return expected


def test_unordered_archives_keep_the_exact_full_replay(tmp_path: Path) -> None:
    path = _spilled_ledger(tmp_path)
    archive = path.with_name(_archive_name(1))
    # Archive 1 now holds a key above archive 2's head: the ledger streams'
    # merge is no concatenation, so no plan may claim one.
    with archive.open("ab") as handle:
        handle.write(_line(_row(1, 40, seq="late", timestamp=_stamp(3, 0))))
    expected = _expected(path)
    assert _answers(path) == expected
    assert _answers(path) == expected
    assert pel.merge_plan_stats().get("refused:unordered", 0) > 0


def test_spill_free_restart_reads_no_archive(
    tmp_path: Path, archive_reads: dict[str, int]
) -> None:
    path = _build(tmp_path)
    expected = _expected(path)
    assert _answers(path) == expected
    _reset_all()
    archive_reads.clear()
    assert _folds(path) == _subset(expected, (*FOLDS, "closure"))
    assert sum(archive_reads.values()) == 0
    _assert_keyed_reads_only_key_lines(path, expected, archive_reads)


def test_corrupt_sidecars_are_rebuilt_never_trusted(tmp_path: Path) -> None:
    path = _spilled_ledger(tmp_path)
    expected = _expected(path)
    assert _answers(path) == expected
    sidecars = [
        item
        for item in pel.checkpoint_dir(path).iterdir()
        if item.name.endswith((".mergekey", ".spillpos", ".staterows"))
    ]
    assert {item.suffix for item in sidecars} == {".mergekey", ".spillpos", ".staterows"}
    for item in sidecars:
        payload = bytearray(item.read_bytes())
        # Flip one payload byte (the header line is left intact).
        position = payload.index(b"\n") + 2
        payload[position] ^= 0x01
        item.write_bytes(bytes(payload))
    _reset_all()
    assert _answers(path) == expected


def test_cr_split_rule() -> None:
    assert not pel._splits_differently(b'{"a": 1}\n')
    assert not pel._splits_differently(b'{"a": 1}\r\n')
    assert pel._splits_differently(b'{"a": "x\ry"}\n')
