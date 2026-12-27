"""NF-2026-03283: the janitor's card compaction runs at most once in 24 hours.

``storage_retention._janitor_task_store`` reuses ``terminal_log_retention``'s
daily-pass stamp.  Only a report that is ok with ``write_conflicts == 0``
writes the stamp; ``task_store_compaction`` itself is never throttled.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import storage_retention, task_store
from aiworkhub import task_store_compaction as compaction
from aiworkhub import terminal_log_retention

PASS_NAME = "task-store-compaction"


def _stamp(root: Path) -> Path:
    path = terminal_log_retention._daily_stamp_path(root, PASS_NAME)
    assert path is not None
    return path


def _install(monkeypatch: pytest.MonkeyPatch, reports: list[Any]) -> list[Path]:
    """Replace compact_finished_cards; each call pops the next report or raises it."""
    calls: list[Path] = []

    def fake(repo_root: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(Path(repo_root))
        outcome = reports.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(compaction, "compact_finished_cards", fake)
    return calls


def _ok(**extra: Any) -> dict[str, Any]:
    return {"ok": True, "cards_compacted": 0, "write_conflicts": 0, **extra}


def test_pass_name_is_the_stamp_name() -> None:
    assert storage_retention.TASK_STORE_COMPACTION_PASS_NAME == PASS_NAME


def test_second_sweep_within_24h_is_skipped_without_opening_the_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _install(monkeypatch, [_ok(), _ok()])
    first = storage_retention._janitor_task_store(tmp_path)
    second = storage_retention._janitor_task_store(tmp_path)
    assert first["ok"] is True and "skipped" not in first
    assert second == {"ok": True, "skipped": "ran_within_24h"}
    assert calls == [tmp_path]
    assert _stamp(tmp_path).is_file()


def test_skipped_pass_files_no_needfix_and_keeps_the_sweep_ok(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install(monkeypatch, [_ok()])
    filed: list[Any] = []
    monkeypatch.setattr(storage_retention, "_file_janitor_needfix", lambda *a, **k: filed.append((a, k)))
    result: dict[str, Any] = {}
    for _ in range(2):
        completed = storage_retention._janitor_step(
            tmp_path, "task_store", lambda: storage_retention._janitor_task_store(tmp_path), result
        )
        assert completed is True
    assert result["task_store"] == {"ok": True, "skipped": "ran_within_24h"}
    assert filed == []


def test_pass_runs_again_after_24h(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _install(monkeypatch, [_ok(), _ok()])
    storage_retention._janitor_task_store(tmp_path)
    real_now = terminal_log_retention.now_utc
    monkeypatch.setattr(
        terminal_log_retention, "now_utc", lambda: real_now() + terminal_log_retention.DAILY_PASS_INTERVAL + timedelta(minutes=1)
    )
    outcome = storage_retention._janitor_task_store(tmp_path)
    assert "skipped" not in outcome
    assert len(calls) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        task_store.StorageNotReadyError("not ready"),
        {"ok": False, "error": "vacuum_failed"},
        compaction.CompactionError("unfinished_card_unreadable:T1"),
        _ok(write_conflicts=1),
        {"ok": True, "cards_compacted": 0},  # no write_conflicts counter: unknown, never a pass
    ],
)
def test_unsuccessful_pass_writes_no_stamp_and_runs_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: Any
) -> None:
    calls = _install(monkeypatch, [outcome, _ok()])
    try:
        storage_retention._janitor_task_store(tmp_path)
    except compaction.CompactionError:
        pass  # a refusal is recorded by _janitor_step; only the missing stamp matters here
    assert not _stamp(tmp_path).exists()
    again = storage_retention._janitor_task_store(tmp_path)
    assert again.get("skipped") != "ran_within_24h"
    assert len(calls) == 2


def test_direct_compaction_calls_are_not_throttled(tmp_path: Path) -> None:
    terminal_log_retention.mark_daily_pass(tmp_path, PASS_NAME)
    assert not terminal_log_retention.daily_pass_due(tmp_path, PASS_NAME)
    with pytest.raises(task_store.StorageNotReadyError):
        compaction.compact_finished_cards(tmp_path, dry_run=True)  # runs, never "skipped"
