"""NF-2026-02706: the Stop hook arms the callback wake itself (asyncRewake).

A second managed Claude Stop row runs ``aiworkhub_tool_guard.py --watch-wake``
with ``async`` + ``asyncRewake``. It self-dedupes on the session's watcher
heartbeat, holds that heartbeat while a ``manager_callback_watch
--no-heartbeat`` child peeks this session's route, and exits 2 with one stderr
line naming ``aiworkhub_claude_callback_wait`` when a callback is pending.
``stop_decision`` and ``claude_callback_contract`` no longer tell the model to
start a watcher.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store, provider_tool_guards  # noqa: E402
from aiworkhub import tool_guard_hook as hook  # noqa: E402
from conftest import wall_clock_scale  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "claude-session-A"
OTHER = "claude-session-B"


def _db(root: Path, rows: list[tuple[str, str, str]]) -> Path:
    path = root.joinpath(*hook.TASK_QUEUE_DB_PARTS)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
            "card_json TEXT NOT NULL DEFAULT '{}', archived_at TEXT NOT NULL DEFAULT '', "
            "origin_thread_id TEXT)"
        )
        conn.executemany(
            "INSERT INTO tasks (task_id, status, origin_thread_id) VALUES (?, ?, ?)", rows
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _set_status(path: Path, task_id: str, status: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id))
        conn.commit()
    finally:
        conn.close()


def _payload(**extra: object) -> dict:
    return {"session_id": SESSION, "stop_hook_active": False, "hook_event_name": "Stop", **extra}


def _heartbeat_path(root: Path) -> Path:
    path = hook.manager_watch_heartbeat_path(root, SESSION)
    assert path is not None
    return path


@pytest.fixture()
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the wake's clock so a deadline is reached in about two seconds."""

    monkeypatch.setattr(hook, "WATCH_WAKE_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(hook, "WATCH_WAKE_MARGIN_SECONDS", 1.0)
    monkeypatch.setattr(hook, "WATCH_WAKE_POLL_SECONDS", 0.2)


def _fake_child(monkeypatch: pytest.MonkeyPatch, code: str, *args: str) -> list[tuple]:
    calls: list[tuple] = []

    def child(root: object, session_id: str, timeout_seconds: float):
        calls.append((root, session_id, timeout_seconds))
        return [sys.executable, "-c", code, *args], dict(os.environ)

    monkeypatch.setattr(hook, "watch_wake_child", child)
    return calls


def _no_child(monkeypatch: pytest.MonkeyPatch) -> None:
    def child(*_args: object) -> None:
        raise AssertionError("no peek child may start")

    monkeypatch.setattr(hook, "watch_wake_child", child)


# --- the settings row -------------------------------------------------------


def test_the_wake_row_is_installed_beside_the_unchanged_stop_row(tmp_path: Path) -> None:
    provider_tool_guards.apply_workspace_guards(tmp_path, read_only=False)
    settings = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    stop_rows = settings["hooks"]["Stop"]
    assert stop_rows[0] == {
        "matcher": "",
        "hooks": [
            {
                "type": "command",
                "command": provider_tool_guards.CLAUDE_TOOL_GUARD_STOP_COMMAND,
                "timeout": 10,
            }
        ],
    }
    wake = stop_rows[1]["hooks"]
    assert len(stop_rows) == 2 and len(wake) == 1
    assert wake[0]["type"] == "command"
    assert wake[0]["async"] is True and wake[0]["asyncRewake"] is True
    assert wake[0]["timeout"] >= 1800
    assert wake[0]["timeout"] == hook.WATCH_WAKE_TIMEOUT_SECONDS
    # Located through CLAUDE_PROJECT_DIR exactly like the --stop command.
    assert wake[0]["command"] == provider_tool_guards.CLAUDE_TOOL_GUARD_STOP_COMMAND.replace(
        "'--stop'", "'--watch-wake'"
    )
    assert "CLAUDE_PROJECT_DIR" in wake[0]["command"]
    assert hook.watch_wake_armed(tmp_path) is True


def test_the_tracked_settings_arm_the_wake() -> None:
    assert hook.watch_wake_armed(REPO_ROOT) is True


@pytest.mark.parametrize("text", [None, "{broken", "[]", '{"hooks": {"Stop": "x"}}'])
def test_missing_or_malformed_settings_are_not_armed(tmp_path: Path, text: str | None) -> None:
    if text is not None:
        path = tmp_path / ".claude" / "settings.json"
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
    assert hook.watch_wake_armed(tmp_path) is False


def test_a_sync_watch_wake_row_does_not_arm(tmp_path: Path) -> None:
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    command = provider_tool_guards.CLAUDE_TOOL_GUARD_WATCH_WAKE_COMMAND
    path.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}),
        encoding="utf-8",
    )
    assert hook.watch_wake_armed(tmp_path) is False


# --- stop_decision and the bootstrap contract ----------------------------------


def test_stop_no_longer_asks_for_a_watcher_once_the_row_is_installed(tmp_path: Path) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    unarmed = hook.stop_decision(_payload(), tmp_path)
    assert unarmed is not None and "manager_callback_watch" in unarmed
    provider_tool_guards.apply_workspace_guards(tmp_path, read_only=False)
    assert hook.stop_decision(_payload(), tmp_path) is None


def test_the_review_pending_block_is_unchanged_when_armed(tmp_path: Path) -> None:
    _db(tmp_path, [("NF-1", "review", SESSION), ("NF-3", "processing", SESSION)])
    before = hook.stop_decision(_payload(), tmp_path)
    provider_tool_guards.apply_workspace_guards(tmp_path, read_only=False)
    after = hook.stop_decision(_payload(), tmp_path)
    assert after is not None and after == before
    assert "NF-1" in after and "aiworkhub_claude_callback_wait" in after


def test_the_contract_gives_the_model_no_command() -> None:
    contract = hook.claude_callback_contract()
    assert "Stop hook arms the callback wake" in contract
    assert "aiworkhub_claude_callback_wait" in contract
    assert "manager_callback_watch" not in contract
    assert "python" not in contract and "`" not in contract and "--" not in contract


# --- watch_wake: nothing to wait for, self-dedupe -------------------------------


def test_no_card_of_this_session_exits_at_once_holding_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-1", "processing", OTHER), ("NF-2", "done", SESSION)])
    _no_child(monkeypatch)
    assert hook.watch_wake(_payload(), tmp_path) is None
    assert not _heartbeat_path(tmp_path).exists()


@pytest.mark.parametrize("payload", [None, [], {}, {"session_id": ""}, {"session_id": 7}])
def test_a_payload_without_a_session_exits_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    _no_child(monkeypatch)
    assert hook.watch_wake(payload, tmp_path) is None


def test_a_missing_task_queue_exits_at_once_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_child(monkeypatch)
    assert hook.watch_wake(_payload(), tmp_path) is None
    assert not (tmp_path / ".aiworkhub").exists()


@pytest.mark.wall_clock_bound
def test_a_live_heartbeat_dedupes_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    path = _heartbeat_path(tmp_path)
    hook.write_manager_watch_heartbeat(path, 2.0, "claude")
    before = path.read_bytes()
    _no_child(monkeypatch)
    started = time.monotonic()
    assert hook.watch_wake(_payload(), tmp_path) is None
    assert time.monotonic() - started < 2.0 * wall_clock_scale()
    # The other watcher's heartbeat is left exactly as it was.
    assert path.read_bytes() == before


# --- watch_wake: waiting ---------------------------------------------------------

# Exit 0 (callback pending) only while the waiting process (argv[2]: its pid; a
# Windows venv launcher sits between it and this child, so not getppid) holds
# the session's "claude" heartbeat.
_HOLDS_HEARTBEAT = (
    "import json,sys;from pathlib import Path;"
    "d=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'));"
    "sys.exit(0 if d['pid']==int(sys.argv[2]) and d['provider']=='claude' else 5)"
)
_SLEEPS = "import time;time.sleep(60)"


def test_a_pending_callback_wakes_while_the_heartbeat_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    path = _heartbeat_path(tmp_path)
    calls = _fake_child(monkeypatch, _HOLDS_HEARTBEAT, str(path), str(os.getpid()))
    line = hook.watch_wake(_payload(), tmp_path)
    assert line is not None and "aiworkhub_claude_callback_wait" in line
    assert "\n" not in line
    assert calls and calls[0][1] == SESSION
    assert calls[0][2] < hook.WATCH_WAKE_TIMEOUT_SECONDS
    assert not path.exists()


def test_a_failing_child_fails_open_and_releases_the_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    _fake_child(monkeypatch, "import sys;sys.exit(2)")
    assert hook.watch_wake(_payload(), tmp_path) is None
    assert not _heartbeat_path(tmp_path).exists()


@pytest.mark.wall_clock_bound
def test_near_its_timeout_it_wakes_while_cards_still_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast: None
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    _fake_child(monkeypatch, _SLEEPS)
    started = time.monotonic()
    line = hook.watch_wake(_payload(), tmp_path)
    assert time.monotonic() - started < 30.0 * wall_clock_scale()
    assert line is not None and "NF-3" in line and "still processing" in line
    assert "aiworkhub_claude_callback_wait" not in line
    assert not _heartbeat_path(tmp_path).exists()


def test_near_its_timeout_it_exits_0_without_a_processing_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast: None
) -> None:
    _db(tmp_path, [("NF-1", "review", SESSION)])
    _fake_child(monkeypatch, "import sys;sys.exit(3)")
    assert hook.watch_wake(_payload(), tmp_path) is None
    assert not _heartbeat_path(tmp_path).exists()


@pytest.mark.wall_clock_bound
def test_the_wait_ends_quietly_once_the_session_has_no_card_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _db(tmp_path, [("NF-3", "processing", SESSION)])
    monkeypatch.setattr(hook, "WATCH_WAKE_POLL_SECONDS", 0.2)
    _fake_child(monkeypatch, _SLEEPS)
    timer = threading.Timer(0.5, _set_status, (db, "NF-3", "done"))
    timer.start()
    try:
        started = time.monotonic()
        assert hook.watch_wake(_payload(), tmp_path) is None
        assert time.monotonic() - started < 30.0 * wall_clock_scale()
    finally:
        timer.cancel()
    assert not _heartbeat_path(tmp_path).exists()


def test_the_peek_child_is_this_sessions_claude_route_without_a_heartbeat(
    tmp_path: Path,
) -> None:
    child = hook.watch_wake_child(tmp_path, "-dash", 120)
    assert child is not None
    argv, env = child
    assert argv[1:3] == ["-m", "aiworkhub.manager_callback_watch"]
    assert f"--repo={tmp_path.as_posix()}" in argv
    assert "--provider=claude" in argv
    assert "--origin-thread-id=-dash" in argv
    assert "--timeout=120" in argv
    assert "--no-heartbeat" in argv and "--follow" not in argv
    assert env["PYTHONPATH"]


# --- the real peek child: only this session's Claude callback wakes ------------

_REAL_CHILD = (
    "import sys;from pathlib import Path;"
    "from aiworkhub import callback_store as c, manager_callback_watch as m;"
    "db=Path(sys.argv.pop(1));"
    "c.resolve_db_path=lambda repo: db;"
    "c._task_still_in_matching_terminal_state=lambda *a, **k: True;"
    "raise SystemExit(m.main(sys.argv[1:]))"
)


def _callback_db(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    conn = callback_store.open_db(path)
    try:
        callback_store._ensure_callback_outbox_table(conn)
        callback_store._ensure_callback_batches_table(conn)
        stamp = "2026-01-01T00:00:00+00:00"
        for task_id, provider, thread in rows:
            conn.execute(
                "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, "
                "request_id, state, created_at, updated_at) "
                "VALUES (?, ?, ?, 'review_ready', ?, 'pending', ?, ?)",
                (task_id, provider, thread, f"req-{task_id}", stamp, stamp),
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _real_child(monkeypatch: pytest.MonkeyPatch, callbacks: Path) -> None:
    def launcher(root: object = None):
        return [sys.executable, "-c", _REAL_CHILD, str(callbacks)], {"PYTHONPATH": str(_SRC)}

    monkeypatch.setattr(hook, "watcher_launcher", launcher)
    monkeypatch.setattr(hook, "WATCH_WAKE_TIMEOUT_SECONDS", 40)
    monkeypatch.setattr(hook, "WATCH_WAKE_MARGIN_SECONDS", 15.0)
    monkeypatch.setattr(hook, "WATCH_WAKE_POLL_SECONDS", 0.5)


def test_a_callback_for_this_session_wakes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    callbacks = _callback_db(tmp_path / "callbacks.sqlite", [("NF-0", "claude", SESSION)])
    _real_child(monkeypatch, callbacks)
    line = hook.watch_wake(_payload(), tmp_path)
    assert line is not None and "aiworkhub_claude_callback_wait" in line
    assert not _heartbeat_path(tmp_path).exists()


def test_another_sessions_or_providers_callback_never_wakes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    callbacks = _callback_db(
        tmp_path / "callbacks.sqlite",
        [("NF-8", "claude", OTHER), ("NF-9", "codex", SESSION)],
    )
    _real_child(monkeypatch, callbacks)
    line = hook.watch_wake(_payload(), tmp_path)
    # The child ran to its own timeout: the only wake is the still-processing one.
    assert line is not None and "still processing" in line
    assert "aiworkhub_claude_callback_wait" not in line
    assert not _heartbeat_path(tmp_path).exists()


# --- main --watch-wake --------------------------------------------------------------


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: Path,
    data: bytes,
) -> tuple[int, str, str]:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
    code = hook.main([hook.WATCH_WAKE_FLAG])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_main_exits_2_with_one_stderr_line_on_a_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[object] = []

    def wake(payload: object, root: object) -> str:
        seen.append(root)
        return "AIWorkHub: call aiworkhub_claude_callback_wait"

    monkeypatch.setattr(hook, "watch_wake", wake)
    code, out, err = _run_main(monkeypatch, capsys, tmp_path, json.dumps(_payload()).encode())
    assert code == 2 and out == ""
    assert err == "AIWorkHub: call aiworkhub_claude_callback_wait\n"
    assert seen == [str(tmp_path)]


def test_main_exits_0_silently_without_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run_main(monkeypatch, capsys, tmp_path, json.dumps(_payload()).encode()) == (0, "", "")


@pytest.mark.parametrize("data", [b"", b"not json", b"[1, 2]"])
def test_main_fails_open_on_bad_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    data: bytes,
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    _no_child(monkeypatch)
    assert _run_main(monkeypatch, capsys, tmp_path, data) == (0, "", "")


def test_main_fails_open_on_an_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(payload: object, root: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr(hook, "watch_wake", boom)
    assert _run_main(monkeypatch, capsys, tmp_path, json.dumps(_payload()).encode()) == (0, "", "")


def test_an_error_inside_the_wait_still_releases_the_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _db(tmp_path, [("NF-3", "processing", SESSION)])
    _fake_child(monkeypatch, _SLEEPS)

    def broken(*_args: object) -> str:
        assert _heartbeat_path(tmp_path).is_file()
        raise RuntimeError("wait failed")

    monkeypatch.setattr(hook, "_wait_watch_child", broken)
    assert _run_main(monkeypatch, capsys, tmp_path, json.dumps(_payload()).encode()) == (0, "", "")
    assert not _heartbeat_path(tmp_path).exists()
