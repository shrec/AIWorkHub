"""NF-2026-00734: Live Output follows the card's CURRENT launch_request_id."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import dashboard_mcp_app, process_launcher

TASK = "needfix-NF-2026-00734"
OLD = "req-old-attempt"
NEW = "req-new-attempt"


def _row(request_id: str, stdout: Path, timestamp: str, *, task_id: str = TASK, state: str = "running") -> dict:
    return {
        "task_id": task_id,
        "request_id": request_id,
        "state": state,
        "timestamp": timestamp,
        "stdout_path": str(stdout),
    }


def _write_ledger(path: Path, lines: list[dict | str]) -> None:
    text = "".join((line if isinstance(line, str) else json.dumps(line)) + "\n" for line in lines)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    log = tmp_path / "process_events.jsonl"
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(log))
    old_out = tmp_path / "old.out"
    new_out = tmp_path / "new.out"
    old_out.write_text("OLD-ATTEMPT-OUTPUT", encoding="utf-8")
    new_out.write_text("NEW-ATTEMPT-OUTPUT", encoding="utf-8")
    return {"log": log, "old": old_out, "new": new_out, "repo": tmp_path}


def _big_line(size: int) -> str:
    return json.dumps({"task_id": "other-task", "request_id": "other", "pad": "x" * size})


def test_current_request_wins_over_later_stamped_prior_attempt(ledger: dict[str, Path]) -> None:
    _write_ledger(
        ledger["log"],
        [
            _row(NEW, ledger["new"], "2026-01-01T00:00:01"),
            _big_line(2048),
            _row(OLD, ledger["old"], "2026-01-01T00:00:09", state="completed"),
        ],
    )
    # Legacy (no current request) picks the latest timestamp: the prior attempt.
    legacy = process_launcher._latest_process_row_for_task(TASK, ledger["repo"])
    assert legacy is not None and legacy["request_id"] == OLD
    row = process_launcher._latest_process_row_for_task(
        TASK, ledger["repo"], current_request_id=NEW
    )
    assert row is not None and row["request_id"] == NEW


def test_current_request_evicted_from_tail_is_unavailable_not_prior_attempt(
    ledger: dict[str, Path],
) -> None:
    _write_ledger(
        ledger["log"],
        [
            _row(NEW, ledger["new"], "2026-01-01T00:00:01"),
            _big_line(4096),
            _row(OLD, ledger["old"], "2026-01-01T00:00:09", state="completed"),
        ],
    )
    row = process_launcher._latest_process_row_for_task(
        TASK, ledger["repo"], max_scan_bytes=1024, current_request_id=NEW
    )
    assert row is None


def test_read_live_output_typed_unavailable_when_current_row_outside_tail(
    ledger: dict[str, Path],
) -> None:
    _write_ledger(
        ledger["log"],
        [
            _row(NEW, ledger["new"], "2026-01-01T00:00:01"),
            _big_line(9 * 1024 * 1024),
            _row(OLD, ledger["old"], "2026-01-01T00:00:09", state="completed"),
        ],
    )
    result = process_launcher.read_live_output_for_task(
        TASK, repo=ledger["repo"], current_request_id=NEW
    )
    assert result["ok"] is False
    assert result["error"] == "output_unavailable"
    assert result["reason"] == "current_request_row_unavailable"
    assert "OLD-ATTEMPT-OUTPUT" not in json.dumps(result)


def test_read_live_output_returns_current_attempt_output(ledger: dict[str, Path]) -> None:
    _write_ledger(
        ledger["log"],
        [
            _row(OLD, ledger["old"], "2026-01-01T00:00:09", state="completed"),
            _big_line(2048),
            _row(NEW, ledger["new"], "2026-01-01T00:00:01"),
        ],
    )
    result = process_launcher.read_live_output_for_task(
        TASK, repo=ledger["repo"], current_request_id=NEW
    )
    assert result["ok"] is True
    assert result["request_id"] == NEW
    assert "NEW-ATTEMPT-OUTPUT" in result["output"]


def test_single_attempt_without_current_request_behaves_as_before(ledger: dict[str, Path]) -> None:
    _write_ledger(ledger["log"], [_row(OLD, ledger["old"], "2026-01-01T00:00:09")])
    result = process_launcher.read_live_output_for_task(TASK, repo=ledger["repo"])
    assert result["ok"] is True
    assert result["request_id"] == OLD
    assert "OLD-ATTEMPT-OUTPUT" in result["output"]
    missing = process_launcher.read_live_output_for_task("needfix-NF-2026-99999", repo=ledger["repo"])
    assert missing["reason"] == "no_process_log_record_for_task"


def test_dashboard_view_joins_card_current_launch_request_id(
    ledger: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_ledger(
        ledger["log"],
        [
            _row(OLD, ledger["old"], "2026-01-01T00:00:09", state="completed"),
            _big_line(2048),
            _row(NEW, ledger["new"], "2026-01-01T00:00:01"),
        ],
    )
    monkeypatch.setattr(dashboard_mcp_app.dashboard, "_default_repo_root", lambda: ledger["repo"])
    monkeypatch.setattr(
        dashboard_mcp_app.task_store,
        "get_task",
        lambda repo, task_id: {"task_id": task_id, "launch_request_id": NEW},
    )
    result = dashboard_mcp_app.task_live_output_view(TASK)
    assert result["ok"] is True
    assert result["request_id"] == NEW
    assert "OLD-ATTEMPT-OUTPUT" not in result["output"]
