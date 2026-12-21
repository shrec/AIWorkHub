"""NF-2026-02915: the hot ``_latest_by_request`` projection stays under the cache bound.

Measured on a 29-segment ledger (11,391 requests): the projection weighed
93.8 MB against the 64 MiB ``_LATEST_EVENT_CACHE_MAX_BYTES``, so it was never
retained -- cache entries 0 after every call, the archive checkpoint decoded
again on every call (loads 1 -> 2 -> 3), ~4 s per call. Heavy per-row evidence
(``quality_review_receipt`` 44.5 % of the weight, ``worker_mcp_gate``,
``quality_gate``, ...) is now dropped from the cached rows, readers that need it
read the one request's full row by key, and every oversize refusal is counted.

The synthetic ledger carries heavy evidence at several times today's relative
weight (~18x the rest of the row against ~3x measured), spread over rotated
archives so the projection is served from a real checkpoint.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_event_ledger as ledger  # noqa: E402
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_ext10  # noqa: E402

# The drop list before this fix, spelled out so the test never derives the
# "old" weight from the code under test.
_PRE_FIX_DROP_FIELDS = ("accepted_outcome_receipt", "token_budget", "usage", "validation")
_SKIP_KINDS = process_launcher._LATEST_BY_REQUEST_SKIP_KINDS
_HEAVY = {
    "quality_review_receipt": lambda n: {"report": {"body": "r" * 12000}, "n": n},
    "worker_mcp_gate": lambda n: {"gated": True, "satisfied": True, "calls": "g" * 1500},
    "quality_gate": lambda n: {"passed": True, "checks": "q" * 1500},
    "acceptance_evidence_record": lambda n: {"reference": f"ref-{n}", "body": "a" * 1500},
    "learning_commit_owed": lambda n: {"owed": "l" * 800},
    "needfix_closure": lambda n: {"closed": "c" * 800},
    "project_context": lambda n: {"bundle_sha256": "0" * 64, "body": "p" * 500},
}
_ARCHIVES = 6
_REQUESTS_PER_SEGMENT = 20


@pytest.fixture(autouse=True)
def _cold_caches():
    ledger.reset_latest_event_cache()
    yield
    ledger.reset_latest_event_cache()


def _archive_name(index: int) -> str:
    return f"process_events.20260101T0000{index:02d}.000000Z.1.{index:08x}.jsonl"


def _segment_rows(segment: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number in range(_REQUESTS_PER_SEGMENT):
        request_id = f"req-{segment}-{number}"
        stamp = f"2026-01-01T00:{segment % 60:02d}:{number % 60:02d}Z"
        rows.append({
            "request_id": request_id,
            "task_id": f"task-{segment}-{number}",
            "state": "starting",
            "project_context": _HEAVY["project_context"](number),
            "timestamp": stamp,
        })
        rows.append({"request_id": request_id, "event_kind": "runtime_notice", "state": "noise"})
        rows.append({
            "request_id": request_id,
            "task_id": f"task-{segment}-{number}",
            "state": "review_ready",
            "summary": "s" * 600,
            "validation": [{"command": "pytest", "stdout": "v" * 200}],
            "timestamp": stamp,
            **{field: build(number) for field, build in _HEAVY.items()},
        })
    return rows


def _write(target: Path, rows: list[dict[str, Any]]) -> None:
    with target.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _build_ledger(root: Path) -> Path:
    directory = root / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(_ARCHIVES):
        _write(directory / _archive_name(index), _segment_rows(index))
    path = directory / "process_events.jsonl"
    _write(path, _segment_rows(99))
    return path


def _manager(path: Path) -> SimpleNamespace:
    return SimpleNamespace(process_log_path=path)


def _projection_bytes(path: Path, drop_fields: tuple[str, ...]) -> int:
    ledger.reset_latest_event_cache()
    ledger.latest_events(
        path, key_field="request_id", skip_event_kinds=_SKIP_KINDS, replace=True,
        drop_fields=drop_fields,
    )
    stats = ledger.latest_event_cache_stats()
    assert stats["entries"] == 1 and stats["refused_oversize"] == 0
    return stats["estimated_bytes"]


def _own_checkpoint_outcomes(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    outcomes: dict[str, int] = {}
    original = ledger._count_checkpoint
    own_thread = threading.get_ident()

    def counting(outcome: str) -> None:
        if threading.get_ident() == own_thread:
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        original(outcome)

    monkeypatch.setattr(ledger, "_count_checkpoint", counting)
    return outcomes


def test_heavy_evidence_dominates_the_synthetic_rows(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    hot = _projection_bytes(path, process_launcher._LATEST_BY_REQUEST_DROP_FIELDS)
    pre_fix = _projection_bytes(path, _PRE_FIX_DROP_FIELDS)
    # Today's heavy share is ~76 % (~3x the rest); this corpus carries several
    # times that relative weight.
    assert pre_fix > 10 * hot, (pre_fix, hot)
    assert set(_HEAVY) <= set(process_launcher._LATEST_BY_REQUEST_DROP_FIELDS)


def test_hot_projection_is_retained_and_checkpoint_not_decoded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _build_ledger(tmp_path)
    hot = _projection_bytes(path, process_launcher._LATEST_BY_REQUEST_DROP_FIELDS)
    pre_fix = _projection_bytes(path, _PRE_FIX_DROP_FIELDS)
    # The bound sits well under the pre-fix weight (as 64 MiB sat under the
    # measured 93.8 MB), so pre-fix code fails on retention, not on setup.
    bound = pre_fix // 4
    assert hot <= bound < pre_fix, (hot, bound, pre_fix)
    monkeypatch.setattr(ledger, "_LATEST_EVENT_CACHE_MAX_BYTES", bound)

    manager = _manager(path)
    # Publish the archive checkpoint for exactly the hot fold, then go cold.
    expected = process_launcher.ProcessManager._latest_by_request(manager)
    ledger.reset_latest_event_cache()

    outcomes = _own_checkpoint_outcomes(monkeypatch)
    rebuilds: list[int] = []
    real_rebuild = ledger._rebuild_latest_events
    monkeypatch.setattr(
        ledger,
        "_rebuild_latest_events",
        lambda *a, **k: rebuilds.append(1) or real_rebuild(*a, **k),
    )

    first = process_launcher.ProcessManager._latest_by_request(manager)
    assert first == expected
    assert rebuilds == [1]
    assert outcomes.get("loaded", 0) == 1, outcomes
    stats = ledger.latest_event_cache_stats()
    assert stats["entries"] == 1, stats
    assert stats["refused_oversize"] == 0, stats
    assert stats["estimated_bytes"] <= bound

    second = process_launcher.ProcessManager._latest_by_request(manager)
    assert second == expected
    assert rebuilds == [1], "second call must be a cache hit, not a rebuild"
    assert outcomes.get("loaded", 0) == 1, "checkpoint must not be decoded again"
    stats = ledger.latest_event_cache_stats()
    assert stats["entries"] == 1, stats
    assert stats["refused_oversize"] == 0, stats

    row = second["req-99-3"]
    assert row["state"] == "review_ready"
    assert not set(_HEAVY) & row.keys()


def test_oversize_refusal_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _build_ledger(tmp_path)
    hot = _projection_bytes(path, process_launcher._LATEST_BY_REQUEST_DROP_FIELDS)
    ledger.reset_latest_event_cache()
    monkeypatch.setattr(ledger, "_LATEST_EVENT_CACHE_MAX_BYTES", 2 * hot)

    for expected_refusals in (1, 2):
        ledger.latest_events(
            path, key_field="request_id", skip_event_kinds=_SKIP_KINDS, replace=True,
            drop_fields=_PRE_FIX_DROP_FIELDS,
        )
        stats = ledger.latest_event_cache_stats()
        assert stats["entries"] == 0, stats
        assert stats["refused_oversize"] == expected_refusals, stats

    ledger.reset_latest_event_cache()
    assert ledger.latest_event_cache_stats()["refused_oversize"] == 0


def test_dropped_fields_are_read_from_the_single_key_full_row(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    projected = process_launcher.ProcessManager._latest_by_request(_manager(path))
    row = projected["req-2-5"]
    assert not set(_HEAVY) & row.keys()

    full = ledger.latest_event(
        path, "req-2-5", skip_event_kinds=_SKIP_KINDS, replace=True
    )
    assert full is not None
    restored = process_launcher_ext10.with_heavy_fields(
        path, "req-2-5", row, skip_event_kinds=_SKIP_KINDS
    )
    for field, build in _HEAVY.items():
        assert full[field] == build(5)
        assert restored[field] == build(5)
    assert {k: v for k, v in restored.items() if k not in _HEAVY} == row

    # A row that is not the request's latest one never receives its evidence.
    stale = {**row, "timestamp": "2025-12-31T00:00:00Z"}
    assert process_launcher_ext10.with_heavy_fields(
        path, "req-2-5", stale, skip_event_kinds=_SKIP_KINDS
    ) == stale


def test_pending_review_automation_rows_keep_their_evidence(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    pending = {
        "request_id": "req-auto",
        "task_id": "task-auto",
        "state": "review_ready",
        "timestamp": "2026-01-02T00:00:00Z",
        "review_automation": {"state": "pending", "registration": {"chain": 1}},
        **{field: build(7) for field, build in _HEAVY.items()},
    }
    _write(path, [pending, {
        "request_id": "req-seeded", "state": "review_ready",
        "review_automation": {"state": "seeded"},
    }])
    latest = process_launcher.ProcessManager._latest_by_request(_manager(path))
    assert not set(_HEAVY) & latest["req-auto"].keys()

    rows = process_launcher_ext10.pending_review_automation_rows(
        path, latest, skip_event_kinds=_SKIP_KINDS
    )
    assert list(rows) == ["req-auto"]
    assert rows["req-auto"] == pending
