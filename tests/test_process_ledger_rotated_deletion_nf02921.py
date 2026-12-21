"""NF-2026-02921 / NF-2026-02926: rotated history is deleted, never replayed.

Field evidence: 28 rotated ``process_events.*.jsonl`` segments (940 MB, the
oldest from 2026-09) against ``ARCHIVE_LEDGER_MAX_BYTES`` = 384 MiB, because
retention only compacted, summarized and merged segments; a 950 MB history
on another install blocked launch and status for minutes. On that install a
weeks-old terminal ``review_ready`` snapshot was also re-appended to the live
log every few minutes.
"""

from __future__ import annotations

import json
import os
import pathlib
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_event_ledger as ledger

UNBOUNDED = 10**12


@pytest.fixture(autouse=True)
def _clean_caches():
    ledger.reset_append_digest_cache()
    ledger.reset_request_event_cache()
    ledger.reset_latest_event_cache()
    yield
    ledger.reset_append_digest_cache()
    ledger.reset_request_event_cache()
    ledger.reset_latest_event_cache()


def _stamp(index: int) -> str:
    return f"2026-12-01T00:{index // 60:02d}:{index % 60:02d}.000000+00:00"


def _build(path: Path, count: int) -> None:
    for index in range(count):
        ledger.append_event(
            path,
            {
                "request_id": f"r-{index % 3}",
                "state": f"s-{index}",
                "pad": "x" * 300,
                "timestamp": _stamp(index),
            },
            max_active_bytes=2048,
            max_archive_bytes=UNBOUNDED,
        )


def _archives(path: Path) -> list[Path]:
    return [
        item
        for item in ledger.ledger_paths(path)
        if item != path and not ledger._is_spill(path, item)
    ]


def _active_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def _manager(tmp_path: Path, log: Path):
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


# --- byte budget and age ------------------------------------------------------


def test_one_pass_deletes_oldest_whole_segments_until_within_budget(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    _build(path, 40)
    archives = _archives(path)
    assert len(archives) >= 5
    kept = archives[-2:]
    budget = sum(item.stat().st_size for item in kept)
    assert sum(item.stat().st_size for item in archives) > budget
    kept_bytes = {item.name: item.read_bytes() for item in kept}
    active = path.read_bytes()
    before = ledger.ledger_retention_stats()["archives_deleted"]

    assert ledger.enforce_archive_retention(
        path, max_archive_bytes=UNBOUNDED, max_history_bytes=budget
    )

    remaining = _archives(path)
    assert {item.name: item.read_bytes() for item in remaining} == kept_bytes
    assert not any(item.exists() for item in archives[:-2])
    assert path.read_bytes() == active
    assert ledger.ledger_retention_stats()["archives_deleted"] - before == len(archives) - 2
    # Within budget now: the next pass deletes nothing.
    assert not ledger.enforce_archive_retention(
        path, max_archive_bytes=UNBOUNDED, max_history_bytes=budget
    )
    assert [item.name for item in _archives(path)] == list(kept_bytes)


def test_rotation_alone_never_deletes_a_segment(tmp_path: Path) -> None:
    """Rotations keep their status parity with the unbounded history: only an
    explicit janitor bound deletes."""

    path = tmp_path / "process_events.jsonl"
    for index in range(40):
        ledger.append_event(
            path,
            {"request_id": f"r-{index % 3}", "state": f"s-{index}", "pad": "x" * 300},
            max_active_bytes=2048,
            max_archive_bytes=2048,
        )
    rows = ledger.persisted_row_count(ledger.iter_events(path))
    assert rows == 40


def test_segment_older_than_logs_days_is_deleted_even_under_budget(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    path.parent.mkdir(parents=True)
    ancient = path.with_name("process_events.20000101T000000.000000Z.1.deadbeef.jsonl")
    ancient.write_bytes(
        (
            json.dumps(
                {
                    "request_id": "ancient",
                    "state": "review_ready",
                    "timestamp": "2000-01-01T00:00:00.000000+00:00",
                }
            )
            + "\n"
        ).encode()
    )
    _build(path, 20)
    archives = _archives(path)
    assert archives[0] == ancient
    newer = {item.name: item.read_bytes() for item in archives[1:]}
    assert newer
    active = path.read_bytes()

    assert ledger.enforce_archive_retention(
        path,
        max_archive_bytes=UNBOUNDED,
        max_history_bytes=UNBOUNDED,
        max_age_seconds=30 * 86400,
    )

    assert not ancient.exists()
    assert {item.name: item.read_bytes() for item in _archives(path)} == newer
    assert path.read_bytes() == active
    assert ledger.events_for_requests(path, ["ancient"])["ancient"] == []


@pytest.mark.parametrize(
    "bounds",
    [
        {"max_history_bytes": -1},
        {"max_history_bytes": True},
        {"max_age_seconds": 0},
        {"max_age_seconds": float("nan")},
    ],
)
def test_invalid_history_bound_is_refused_by_name(
    tmp_path: Path, bounds: dict[str, Any]
) -> None:
    path = tmp_path / "process_events.jsonl"
    _build(path, 12)
    names = [item.name for item in _archives(path)]
    with pytest.raises(ValueError, match="process_event_history_"):
        ledger.enforce_archive_retention(path, **bounds)
    assert [item.name for item in _archives(path)] == names


def test_hygiene_applies_the_archive_budget_and_logs_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import task_retention, terminal_log_retention

    bounds = task_retention.process_ledger_history_bounds(tmp_path)
    days = terminal_log_retention._logs_days(tmp_path)
    assert bounds == {
        "max_history_bytes": ledger.ARCHIVE_LEDGER_MAX_BYTES,
        "max_age_seconds": days * 86400.0 if days > 0 else None,
    }

    seen: dict[str, Any] = {}

    def fake_enforce(path: Path, **kwargs: Any) -> bool:
        seen.update(kwargs, path=path)
        return False

    def stop() -> dict[str, Any]:
        raise OSError("stop_after_ledger_retention")

    log = tmp_path / "process_events.jsonl"
    monkeypatch.setattr(ledger, "enforce_archive_retention", fake_enforce)
    monkeypatch.setattr(task_retention, "register_process_ledger_summary", lambda _root: log)
    monkeypatch.setattr(task_retention, "hygiene_config", stop)
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    task_retention.run_automatic_hygiene(tmp_path)
    assert seen == {"path": log, **bounds}


# --- crash safety -------------------------------------------------------------


@pytest.mark.parametrize("missing", ["target", "member"])
def test_pending_marker_naming_a_deleted_segment_recovers_without_replay(
    tmp_path: Path, missing: str
) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    _build(path, 40)
    archives = _archives(path)
    ghost = path.with_name("process_events.20000101T000000.000000Z.1.cafebabe.jsonl")
    manifest = ledger._load_retention_manifest(path)
    if missing == "target":
        manifest["pending"] = {
            "target": ghost.name,
            "mark": [1, 2],
            "members": [archives[0].name],
        }
    else:
        manifest["pending"] = {
            "target": archives[1].name,
            "mark": ledger._archive_mark(archives[1]),
            "members": [ghost.name],
        }
    manifest["summarized"][ghost.name] = [1, 2]
    manifest["held"][ghost.name] = [1, 2, 3]
    ledger._save_retention_manifest(path, manifest)
    expected = list(ledger.iter_events(path))
    active = path.read_bytes()
    kept = archives[-2:]
    budget = sum(item.stat().st_size for item in kept)

    ledger.enforce_archive_retention(
        path, max_archive_bytes=UNBOUNDED, max_history_bytes=budget
    )

    recovered = ledger._load_retention_manifest(path)
    assert recovered["pending"] is None
    assert ghost.name not in recovered["summarized"]
    assert ghost.name not in recovered["held"]
    assert path.read_bytes() == active
    assert [item.name for item in _archives(path)] == [item.name for item in kept]
    # What survives is exactly the newest part of the history, each row once.
    rows = list(ledger.iter_events(path))
    assert rows and rows == expected[len(expected) - len(rows):]


def test_no_segment_is_deleted_while_a_published_merge_is_unretired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    _build(path, 40)
    archives = _archives(path)
    expected = list(ledger.iter_events(path))
    temporary = ledger._write_compacted(path, archives[:2], set())
    manifest = ledger._load_retention_manifest(path)
    manifest["pending"] = {
        "target": archives[1].name,
        "mark": ledger._archive_mark(temporary),
        "members": [archives[0].name],
    }
    ledger._save_retention_manifest(path, manifest)
    ledger._publish_compacted(temporary, archives[1])
    active = path.read_bytes()

    monkeypatch.setattr(ledger, "_retire_member", lambda _member: False)
    assert not ledger.enforce_archive_retention(
        path, max_archive_bytes=UNBOUNDED, max_history_bytes=0
    )
    assert all(item.exists() for item in archives)
    assert list(ledger.iter_events(path)) == expected
    monkeypatch.undo()

    assert ledger.enforce_archive_retention(
        path, max_archive_bytes=UNBOUNDED, max_history_bytes=0
    )
    assert _archives(path) == []
    assert path.read_bytes() == active
    assert list(ledger.iter_events(path)) == _active_rows(path)


# --- nothing archived is ever re-appended (NF-2026-02926) ---------------------


def _assert_no_row_predates_the_active_file(path: Path, first: str) -> None:
    assert all(str(row.get("timestamp") or "") >= first for row in _active_rows(path))


def test_no_retention_step_appends_to_the_active_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    _build(path, 60)
    active = path.read_bytes()
    first = _active_rows(path)[0]["timestamp"]
    ledger.register_archive_summary(
        path, lambda requests: frozenset(requests), min_age_seconds=0
    )
    try:
        for _ in range(100):
            if not ledger.enforce_archive_retention(
                path, max_archive_bytes=1, merge_bytes=10**6, max_history_bytes=4 * 2048
            ):
                break
    finally:
        ledger.unregister_archive_summary(path)
    assert path.read_bytes() == active
    _assert_no_row_predates_the_active_file(path, first)
    assert sum(item.stat().st_size for item in _archives(path)) <= 4 * 2048


def test_archived_snapshot_is_not_reappended_after_retention_and_restart(
    tmp_path: Path,
) -> None:
    """The field loop: a reconciler re-records a weeks-old terminal snapshot
    with ``skip_unchanged``. Its row lives only in rotated history, and the
    append guard of a fresh process (or one whose followed inode retention
    rewrote) knows nothing about it, so it was written to the live log again."""

    path = tmp_path / "state" / "process_events.jsonl"
    stale = {
        "request_id": "a" * 32,
        "task_id": "NF-STALE",
        "state": "review_ready",
        "exit_code": 0,
        "timestamp": "2026-11-01T00:00:00.000000+00:00",
    }
    ledger.append_event(
        path, dict(stale), skip_unchanged=True, max_active_bytes=2048,
        max_archive_bytes=UNBOUNDED,
    )
    _build(path, 30)
    assert stale["request_id"] not in path.read_text(encoding="utf-8")
    ledger.enforce_archive_retention(
        path, max_archive_bytes=1, merge_bytes=10**6, max_history_bytes=UNBOUNDED
    )
    ledger.reset_append_digest_cache()  # a fresh MCP server / CLI process

    active = path.read_bytes()
    first = _active_rows(path)[0]["timestamp"]
    before = ledger.ledger_retention_stats()["replay_skipped"]
    for _ in range(3):
        ledger.append_event(
            path, dict(stale), skip_unchanged=True, max_active_bytes=2048,
            max_archive_bytes=UNBOUNDED,
        )
    assert path.read_bytes() == active
    _assert_no_row_predates_the_active_file(path, first)
    assert ledger.ledger_retention_stats()["replay_skipped"] - before == 3

    # The guard stays exact: a changed snapshot is evidence and is written.
    changed = {**stale, "state": "accepted"}
    ledger.append_event(path, dict(changed), skip_unchanged=True, max_active_bytes=2048)
    assert _active_rows(path)[-1] == changed


# --- launch / status stay off rotated history ---------------------------------


def _spy_opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []
    original_path_open = pathlib.Path.open
    original_os_open = os.open

    def path_open(self, *args, **kwargs):
        opened.append(Path(self).name)
        return original_path_open(self, *args, **kwargs)

    def os_open(file, *args, **kwargs):
        opened.append(Path(os.fsdecode(file)).name)
        return original_os_open(file, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", path_open)
    monkeypatch.setattr(os, "open", os_open)
    return opened


def test_lookups_of_an_active_request_open_no_rotated_segment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state" / "process_events.jsonl"
    _build(path, 40)
    live = "f" * 32
    identity = {
        "request_id": live,
        "task_id": "NF-LIVE",
        "runner": "codex",
        "topic": "t",
        "adapter_id": "claude_cli",
    }
    ledger.append_event(
        path, {**identity, "state": "running", "pid": 4242, "timestamp": _stamp(100)}
    )
    ledger.append_event(
        path, {**identity, "state": "review_ready", "exit_code": 0, "timestamp": _stamp(101)}
    )
    names = {item.name for item in _archives(path)}
    assert len(names) >= 5
    manager = _manager(tmp_path, path)
    expected_status = manager.status(live)  # also persists the archive key indexes
    expected_events = ledger.events_for_requests(path, [live])[live]
    expected_latest = ledger.latest_event(path, live, replace=True)
    assert expected_status["ok"] is True
    assert len(expected_events) == 2

    # The bounded projection answers without reading any segment.
    opened = _spy_opens(monkeypatch)
    assert ledger.events_for_requests(path, [live])[live] == expected_events
    assert manager.status(live) == expected_status
    monkeypatch.undo()
    assert not names & set(opened)

    # A fresh projection (restart, eviction): the persisted key indexes prove
    # the request has no archived row, so no rotated segment is opened.
    ledger.reset_request_event_cache()
    ledger.reset_latest_event_cache()
    opened = _spy_opens(monkeypatch)
    assert ledger.events_for_requests(path, [live])[live] == expected_events
    assert ledger.latest_event(path, live, replace=True) == expected_latest
    monkeypatch.undo()
    assert not names & set(opened)

    # Positive control: the same spy does see a full-history read open the
    # segments, so the two assertions above are not vacuous.
    opened = _spy_opens(monkeypatch)
    assert list(ledger.iter_events(path))
    monkeypatch.undo()
    assert names & set(opened)
