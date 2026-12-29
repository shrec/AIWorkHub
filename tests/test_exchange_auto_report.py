"""A hub reports its own repeated tool failures to the Exchange server by itself.

``exchange_auto_report.run`` runs against the REAL exchange server served in-process on
127.0.0.1 (as tests/test_exchange_sync_nf02938.py does). Meter rows are written with
timestamps relative to the real clock, because the meter skips a rotated file whose
mtime is older than the window and a test cannot move an mtime.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import exchange_auto_report, exchange_client, exchange_sync, mcp_call_meter

SECRET_TEXT = "Zebra-secret C:\\vault\\private\\notes.txt"
HOUR = timedelta(hours=1)
DAY = timedelta(hours=24)
# The first run's "now": far enough back that a run a day later is still in the past.
T0 = datetime.now(timezone.utc).replace(microsecond=0) - 30 * HOUR


@pytest.fixture(scope="module")
def exchange() -> Any:
    from test_exchange_server import _load_module

    return _load_module()


@dataclass
class Live:
    url: str
    token: str
    store: Any

    def problems(self) -> list[dict[str, Any]]:
        return self.store.list_problems(None)["problems"]

    def cases(self, problem: dict[str, Any]) -> list[dict[str, Any]]:
        return self.store.problem_detail(problem["id"])["evidence_cases"]

    def stored_reports(self) -> list[tuple[Any, ...]]:
        with self.store._connect() as conn:
            return [tuple(row) for row in conn.execute("SELECT * FROM reports ORDER BY id")]


@pytest.fixture
def live(tmp_path: Path, exchange: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", 60.0)
    monkeypatch.delenv(mcp_call_meter.METER_PATH_ENV, raising=False)
    monkeypatch.delenv(mcp_call_meter.METER_SWITCH_ENV, raising=False)
    token = "nf-auto-" + secrets.token_hex(16)
    server = exchange.build_server("127.0.0.1", 0, tmp_path / "exchange-data", token)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield Live(f"http://{host}:{port}", token, server.store)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _repo(tmp_path: Path, name: str, live: Live | None = None) -> Path:
    root = tmp_path / name
    root.mkdir()
    if live is not None:
        path = exchange_client.config_path(root)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"url": live.url, "label": "", "token": live.token, "hub_id": secrets.token_hex(8)}),
            encoding="utf-8",
        )
    return root


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _fail(moment: datetime, tool: str, error: str | None, millis: int = 1500) -> dict[str, Any]:
    row: dict[str, Any] = {"ts": _stamp(moment), "tool": tool, "surface": "manager", "ok": False, "duration_ms": millis}
    if error is not None:
        row["error"] = error
    return row


def _append(repo: Path, rows: list[dict[str, Any]]) -> Path:
    path = mcp_call_meter.meter_path(repo)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    return path


def _state_path(repo: Path) -> Path:
    return exchange_client.config_path(repo).with_name(exchange_auto_report.STATE_NAME)


def _state(repo: Path) -> dict[str, Any]:
    return json.loads(_state_path(repo).read_text(encoding="utf-8"))


@pytest.fixture
def no_transport(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[:1])
        raise AssertionError("a socket was used")

    monkeypatch.setattr(exchange_client, "_request", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return calls


def _many(moment: datetime, tool: str, error: str | None, count: int, millis: int = 1500) -> list[dict[str, Any]]:
    return [_fail(moment, tool, error, millis) for _ in range(count)]


# ---------------------------------------------------------------- the one problem


def test_failures_of_one_tool_and_error_become_one_problem_with_summed_cost(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(
        repo,
        _many(T0 - 2 * HOUR, "aiworkhub_task_a", "worker_busy", 6)
        + _many(T0 - 3 * HOUR, "aiworkhub_task_b", "disk_full", 4),
    )

    counts = exchange_auto_report.run(repo, now=T0)

    assert counts == {"problems": 1, "sent": 1, "refused": 0, "pending": 0}
    [problem] = live.problems()
    assert problem["title"] == "aiworkhub_task_a fails with worker_busy"
    assert problem["tool"] == "aiworkhub_task_a" and problem["kind"] == "tool_error"
    assert problem["lost_seconds"] == pytest.approx(9.0) and problem["lost_tokens"] == 0
    [case] = live.cases(problem)
    assert case["occurrences"] == 6 and case["conditions"] == {"error": "worker_busy"}
    [row] = live.stored_reports()
    assert any(isinstance(item, str) and json.loads(item).get("window_seconds") == 86400 for item in row if str(item).startswith("{"))
    assert _state(repo)["window_end"] == _stamp(T0) and _state(repo)["pending"] == []


def test_a_second_run_at_once_sends_nothing_and_a_run_a_day_later_counts_only_new_rows(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", live)
    meter = _append(repo, _many(T0 - 2 * HOUR, "aiworkhub_task_a", "worker_busy", 6))
    assert exchange_auto_report.run(repo, now=T0)["sent"] == 1

    reads: list[Any] = []
    real = mcp_call_meter.failed_rows
    monkeypatch.setattr(mcp_call_meter, "failed_rows", lambda *a, **k: reads.append(a) or real(*a, **k))
    assert exchange_auto_report.run(repo, now=T0) == {"problems": 0, "sent": 0, "refused": 0, "pending": 0}
    assert exchange_auto_report.run(repo, now=T0 + 23 * HOUR)["sent"] == 0
    assert reads == [], "less than a day since the window end: the meter is not read"
    assert len(live.stored_reports()) == 1

    with meter.open("a", encoding="utf-8") as handle:
        for row in _many(T0 + HOUR, "aiworkhub_task_a", "worker_busy", 5):
            handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    counts = exchange_auto_report.run(repo, now=T0 + DAY)

    assert counts["sent"] == 1 and len(reads) == 1
    [problem] = live.problems()
    assert sorted(case["occurrences"] for case in live.cases(problem)) == [5, 6]
    assert _state(repo)["window_end"] == _stamp(T0 + DAY)


def test_below_five_occurrences_and_only_the_top_ten_are_reported(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    rows = _many(T0 - HOUR, "aiworkhub_task_few", "worker_busy", 4)
    for index in range(12):
        rows += _many(T0 - HOUR, f"aiworkhub_task_{index:02d}", "worker_busy", 5 + index)
    _append(repo, rows)

    counts = exchange_auto_report.run(repo, now=T0)

    assert counts["problems"] == 10 and counts["sent"] == 10
    titles = {problem["title"] for problem in live.problems()}
    assert "aiworkhub_task_11 fails with worker_busy" in titles
    assert "aiworkhub_task_02 fails with worker_busy" in titles
    assert "aiworkhub_task_01 fails with worker_busy" not in titles
    assert not any("task_few" in title for title in titles)


def test_rows_of_an_older_version_name_no_error_and_are_not_reported(live: Live, tmp_path: Path) -> None:
    # The first report after an update looks back at rows that an older version wrote.
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", None, 50) + _many(T0 - HOUR, "aiworkhub_task_b", "worker_busy", 5))
    assert exchange_auto_report.run(repo, now=T0)["sent"] == 1
    assert [problem["title"] for problem in live.problems()] == ["aiworkhub_task_b fails with worker_busy"]


def test_a_reply_without_a_usable_error_name_gets_a_readable_title(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", mcp_call_meter.UNNAMED_ERROR, 5))
    assert exchange_auto_report.run(repo, now=T0)["sent"] == 1
    assert live.problems()[0]["title"] == "aiworkhub_task_a fails and its reply does not name the error"


def test_the_window_is_at_most_seven_days(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - 8 * DAY, "aiworkhub_task_a", "worker_busy", 9) + _many(T0 - DAY, "aiworkhub_task_a", "worker_busy", 5))
    state = _state_path(repo)
    state.write_text(json.dumps({"window_end": _stamp(T0 - 30 * DAY), "pending": []}), encoding="utf-8")

    assert exchange_auto_report.run(repo, now=T0)["sent"] == 1

    [problem] = live.problems()
    [case] = live.cases(problem)
    assert case["occurrences"] == 5
    assert str(7 * 86400) in str(live.stored_reports()[0])


# ------------------------------------------------------------------ two hubs, one problem


def test_two_repositories_with_the_same_failure_merge_into_one_problem(live: Live, tmp_path: Path) -> None:
    first, second = _repo(tmp_path, "one", live), _repo(tmp_path, "two", live)
    for repo in (first, second):
        _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 7))
        assert exchange_auto_report.run(repo, now=T0)["sent"] == 1

    [problem] = live.problems()
    assert problem["evidence_count"] == 2 and problem["hub_count"] == 2
    assert [case["occurrences"] for case in live.cases(problem)] == [7, 7]


# ---------------------------------------------------------------- the server goes away


def test_a_server_that_stops_between_two_pushes_leaves_the_unsent_report_pending(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 8) + _many(T0 - HOUR, "aiworkhub_task_b", "disk_full", 6))
    real = exchange_client.push_report
    sent: list[str] = []

    def flaky(root: Any, report: Any) -> dict[str, Any]:
        if sent:
            return {"ok": False, "error": "exchange_unreachable"}
        sent.append(report["tool"])
        return real(root, report)

    monkeypatch.setattr(exchange_client, "push_report", flaky)
    counts = exchange_auto_report.run(repo, now=T0)

    assert counts == {"problems": 2, "sent": 1, "refused": 0, "pending": 1}
    assert [report["tool"] for report in _state(repo)["pending"]] == ["aiworkhub_task_b"]
    assert [problem["tool"] for problem in live.problems()] == ["aiworkhub_task_a"]

    monkeypatch.setattr(exchange_client, "push_report", real)
    counts = exchange_auto_report.run(repo, now=T0 + HOUR)

    assert counts == {"problems": 0, "sent": 1, "refused": 0, "pending": 0}
    assert _state(repo)["pending"] == []
    assert sorted(problem["tool"] for problem in live.problems()) == ["aiworkhub_task_a", "aiworkhub_task_b"]
    assert [problem["evidence_count"] for problem in live.problems()] == [1, 1], "no double count"
    assert exchange_auto_report.run(repo, now=T0 + 2 * HOUR)["sent"] == 0


def test_at_most_fifty_reports_stay_pending_and_the_oldest_are_dropped(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", live)
    monkeypatch.setattr(exchange_client, "push_report", lambda *a, **k: {"ok": False, "error": "exchange_timeout"})
    for day in range(6):
        moment = T0 - 5 * DAY + day * DAY  # never past the real clock: the meter file's mtime bounds a window
        _append(repo, [row for index in range(10) for row in _many(moment - HOUR, f"aiworkhub_t{day}_{index}", "worker_busy", 5)])
        exchange_auto_report.run(repo, now=moment)

    pending = _state(repo)["pending"]
    assert len(pending) == exchange_auto_report.MAX_PENDING
    assert pending[-1]["tool"].startswith("aiworkhub_t5_") and not any(r["tool"].startswith("aiworkhub_t0_") for r in pending)


def test_a_permanently_refused_report_is_dropped_and_the_run_goes_on(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 8) + _many(T0 - HOUR, "aiworkhub_task_b", "disk_full", 6))
    real = exchange_client.push_report
    monkeypatch.setattr(
        exchange_client,
        "push_report",
        lambda root, report: {"ok": False, "error": "private_name_refused"} if report["tool"] == "aiworkhub_task_a" else real(root, report),
    )
    assert exchange_auto_report.run(repo, now=T0) == {"problems": 2, "sent": 1, "refused": 1, "pending": 0}
    assert [problem["tool"] for problem in live.problems()] == ["aiworkhub_task_b"]


# ------------------------------------------------------------------------ privacy


def test_nothing_private_reaches_the_server_the_state_or_the_reply(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", live)
    meter = mcp_call_meter.meter_path(repo)
    assert meter is not None
    result = {"ok": False, "error": "disk_full: " + SECRET_TEXT, "reason": SECRET_TEXT, "detail": SECRET_TEXT}
    for _ in range(5):
        mcp_call_meter.record_call("aiworkhub_task_a", "manager", False, 0.0, path=meter, error=mcp_call_meter.result_error(result))
        mcp_call_meter.record_call("aiworkhub_task_b", "manager", False, 0.0, path=meter, error=mcp_call_meter.result_error({"ok": False, "error": SECRET_TEXT}))
    when = datetime.now(timezone.utc).replace(microsecond=0) + 1 * HOUR

    real = exchange_client.push_report
    monkeypatch.setattr(exchange_client, "push_report", lambda *a, **k: {"ok": False, "error": "exchange_unreachable"})
    first = exchange_auto_report.run(repo, now=when)
    pending_text = _state_path(repo).read_text(encoding="utf-8")
    monkeypatch.setattr(exchange_client, "push_report", real)
    second = exchange_auto_report.run(repo, now=when + HOUR)

    assert first["pending"] == 2 and second["sent"] == 2
    seen = [json.dumps(first), json.dumps(second), pending_text, _state_path(repo).read_text(encoding="utf-8"), str(live.stored_reports()), json.dumps(live.problems())]
    for text in seen:
        for needle in ("Zebra", "secret", "vault", "C:\\", "notes", live.token):
            assert needle not in text
    assert "disk_full" in pending_text and "unnamed" in pending_text
    assert live.token in exchange_client.config_path(repo).read_text(encoding="utf-8")


def test_a_hand_edited_pending_entry_cannot_carry_other_text_to_the_server(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    hostile = {
        "title": SECRET_TEXT,
        "tool": SECRET_TEXT,
        "kind": "tool_error",
        "severity": "high",
        "conditions": {"error": SECRET_TEXT},
        "measured": {"occurrences": 5, "window_seconds": 1, "lost_seconds": 1, "lost_tokens": 0},
    }
    smuggled = dict(hostile, tool="aiworkhub_task_a", conditions={"error": "worker_busy"}, opinion=SECRET_TEXT, title=SECRET_TEXT)
    _state_path(repo).write_text(json.dumps({"window_end": _stamp(T0), "pending": [hostile, smuggled, "x", 3]}), encoding="utf-8")

    counts = exchange_auto_report.run(repo, now=T0 + HOUR)

    assert counts["sent"] == 1
    assert "Zebra" not in str(live.stored_reports()) and live.problems()[0]["title"] == "aiworkhub_task_a fails with worker_busy"


# ------------------------------------------------------------------- off and damaged


def test_exchange_off_reads_writes_and_sends_nothing(tmp_path: Path, no_transport: list[Any]) -> None:
    repo = _repo(tmp_path, "repo")
    meter = _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 9))
    before = meter.read_bytes()

    assert exchange_auto_report.run(repo, now=T0) == {"problems": 0, "sent": 0, "refused": 0, "pending": 0}

    assert no_transport == [] and meter.read_bytes() == before
    assert not exchange_client.config_path(repo).parent.exists(), "no exchange directory, no state file"


def test_metering_off_does_nothing(live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_transport: list[Any]) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 9))
    monkeypatch.setenv(mcp_call_meter.METER_SWITCH_ENV, "0")

    assert exchange_auto_report.run(repo, now=T0)["sent"] == 0

    assert no_transport == [] and not _state_path(repo).exists()


def test_no_meter_file_writes_no_state_file(live: Live, tmp_path: Path, no_transport: list[Any]) -> None:
    repo = _repo(tmp_path, "repo", live)
    assert exchange_auto_report.run(repo, now=T0) == {"problems": 0, "sent": 0, "refused": 0, "pending": 0}
    assert no_transport == [] and not _state_path(repo).exists()


@pytest.mark.parametrize("damage", ["corrupt", "oversized", "not_an_object"])
def test_a_corrupt_or_oversized_state_file_reads_as_empty(live: Live, tmp_path: Path, damage: str) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(datetime.now(timezone.utc) - HOUR, "aiworkhub_task_a", "worker_busy", 5))
    body = {
        "corrupt": b"{not json",
        "oversized": b" " * (exchange_auto_report.MAX_STATE_BYTES + 1),
        "not_an_object": b"[1, 2]",
    }[damage]
    _state_path(repo).write_bytes(body)

    assert exchange_auto_report.run(repo)["sent"] == 1

    assert _state(repo)["pending"] == []


def test_a_state_file_that_is_a_directory_or_a_link_is_left_alone(live: Live, tmp_path: Path, no_transport: list[Any]) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(datetime.now(timezone.utc) - HOUR, "aiworkhub_task_a", "worker_busy", 5))
    _state_path(repo).mkdir()
    assert exchange_auto_report.run(repo)["sent"] == 0
    assert _state_path(repo).is_dir()
    _state_path(repo).rmdir()

    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    try:
        os.symlink(target, _state_path(repo))
    except (OSError, NotImplementedError):
        pytest.skip("this lane cannot create a symlink")
    assert exchange_auto_report.run(repo)["sent"] == 0
    assert target.read_text(encoding="utf-8") == "{}" and no_transport == []


def test_an_unreadable_meter_file_raises_nothing_and_writes_no_state(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_transport: list[Any]
) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 5))

    def unreadable(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("denied")
        yield  # pragma: no cover - makes this a generator, as failed_rows is

    monkeypatch.setattr(mcp_call_meter, "failed_rows", unreadable)
    assert exchange_auto_report.run(repo, now=T0) == {"problems": 0, "sent": 0, "refused": 0, "pending": 0}
    assert not _state_path(repo).exists() and no_transport == []


def test_a_meter_path_that_is_a_directory_raises_nothing(live: Live, tmp_path: Path, no_transport: list[Any]) -> None:
    repo = _repo(tmp_path, "repo", live)
    meter = mcp_call_meter.meter_path(repo)
    assert meter is not None
    meter.mkdir(parents=True)
    assert exchange_auto_report.run(repo, now=T0)["sent"] == 0
    assert no_transport == [] and not _state_path(repo).exists()


def test_run_never_raises(live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(T0 - HOUR, "aiworkhub_task_a", "worker_busy", 5))
    monkeypatch.setattr(exchange_auto_report, "_collect", lambda *a, **k: 1 / 0)
    assert exchange_auto_report.run(repo, now=T0) == {"problems": 0, "sent": 0, "refused": 0, "pending": 0}


# ------------------------------------------------------------------ the sync thread


def test_run_is_called_only_after_a_successful_sync_and_never_changes_the_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[Any] = []
    written: list[Any] = []
    replies: list[Any] = [{"ok": False, "error": "exchange_unreachable"}, {"ok": True, "pulled": 0, "new": 0}]
    monkeypatch.setattr(exchange_client, "sync", lambda root: replies.pop(0))
    monkeypatch.setattr(exchange_client, "_write_sync_status", lambda root, status: written.append(status))
    monkeypatch.setattr(exchange_auto_report, "run", lambda root: calls.append(root) or (_ for _ in ()).throw(RuntimeError("report fault")))
    runner = exchange_sync.ExchangeSync(repo)

    runner._sync_once()
    assert calls == [] and written == []

    runner._sync_once()  # the report raises: neither the call nor the status changes
    assert calls == [repo] and written == []


def test_the_sync_thread_reports_after_a_successful_sync(live: Live, tmp_path: Path) -> None:
    repo = _repo(tmp_path, "repo", live)
    _append(repo, _many(datetime.now(timezone.utc) - HOUR, "aiworkhub_task_a", "worker_busy", 5))

    exchange_sync.ExchangeSync(repo)._sync_once()

    [problem] = live.problems()
    assert problem["title"] == "aiworkhub_task_a fails with worker_busy"
