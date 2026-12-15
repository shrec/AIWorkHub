"""NF-2026-01197: the published manager watcher is the long-lived ``--follow`` form.

* ``tool_guard_hook.manager_watch_command`` renders ``--follow`` by default and
  the one-shot form with ``follow=False``;
* a live ``--follow`` watcher keeps the manager Stop hook passing across
  consecutive callbacks without exiting or being restarted (the existing
  heartbeat is the only liveness signal);
* the installed hook copy stays byte-identical to its source.
"""

from __future__ import annotations

import importlib.util
import queue
import shlex
import threading
import time
from pathlib import Path

from aiworkhub import callback_store, manager_callback_watch
from aiworkhub import tool_guard_hook as hook

_ROOT = Path(__file__).resolve().parents[1]
# Real-time poll; the heartbeat stays live for HEARTBEAT_STALE_FACTOR x this.
POLL_SECONDS = 0.5
WAIT_SECONDS = 30.0


def _load_test_module(filename: str, alias: str):
    """Reuse another test module's fixtures and helpers without copying them."""

    path = Path(__file__).with_name(filename)
    spec = importlib.util.spec_from_file_location(alias, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_store = _load_test_module("test_manager_callback_watch_nf01892.py", "_nf01892_fake_store_nf01197")
_guard = _load_test_module("test_manager_stop_guard_nf02110.py", "_nf02110_stop_guard_nf01197")
db_path = _store.db_path  # pytest fixture, re-exported for this module
SESSION = _store.SESSION


class _StoppableClock:
    """The watcher's ``time``: real time until ``stop()``, which jumps
    ``monotonic`` past any deadline so the watcher ends via its own timeout."""

    def __init__(self) -> None:
        self._stopped = threading.Event()

    def stop(self) -> None:
        self._stopped.set()

    def monotonic(self) -> float:
        return time.monotonic() + (1e9 if self._stopped.is_set() else 0.0)

    def sleep(self, seconds: float) -> None:
        self._stopped.wait(seconds)


def _claim_and_ack(path: Path) -> None:
    """What the manager does on each callback_pending line: wait, then ack."""

    conn = callback_store.open_db(path)
    try:
        batch = callback_store.claim_pending_callback_batch(
            conn, provider="claude", origin_thread_id=SESSION
        )
        assert batch is not None
        assert callback_store.acknowledge_callback_batch(
            conn, batch["batch_id"], batch["lease_id"], provider="claude", origin_thread_id=SESSION
        )
    finally:
        conn.close()


def test_default_command_is_the_follow_form_and_one_shot_stays_available(tmp_path: Path) -> None:
    default = hook.manager_watch_command(tmp_path, SESSION)
    one_shot = hook.manager_watch_command(tmp_path, SESSION, follow=False)
    words = shlex.split(default)
    assert words.count("--follow") == 1
    assert words.index("--origin-thread-id") < words.index("--follow") < words.index("--timeout")
    assert "--follow" not in shlex.split(one_shot)
    assert default.replace(" --follow", "", 1) == one_shot

    placeholder = hook.manager_watch_command(None, None, provider=None, timeout=None)
    assert placeholder.endswith("--origin-thread-id <manager session id> --follow")
    assert "--follow" not in hook.manager_watch_command(
        None, None, provider=None, timeout=None, follow=False
    )
    assert f"`{placeholder}`" in callback_store.MANAGER_INBOX_REMEDIATION
    # NF-2026-02706: the bootstrap contract names no command; the Stop hook arms the wake.
    assert placeholder not in hook.claude_callback_contract()


def test_live_follow_watcher_keeps_stop_passing_across_two_callbacks(
    db_path: Path, tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path.resolve()  # the watcher's ``--repo .`` (db_path chdirs here)
    _guard._db(root, [("NF-P", "processing", SESSION, None)])
    payload = _guard._payload()
    # Without a watcher the stop is blocked, and the remediation is the follow form.
    blocked = hook.stop_decision(payload, root)
    assert blocked is not None and "--follow" in blocked

    clock = _StoppableClock()
    emitted: queue.Queue = queue.Queue()
    monkeypatch.setattr(manager_callback_watch, "time", clock)
    # As in NF-2026-01892: staleness is judged on real time (3 x poll interval);
    # widen it so a live watcher stays live under load. Liveness still needs the
    # heartbeat file and its running pid, and the file goes when the watcher exits.
    monkeypatch.setattr(hook, "HEARTBEAT_STALE_FACTOR", 400)
    monkeypatch.setattr(manager_callback_watch, "_emit", emitted.put)
    argv = [
        "--repo", ".", "--provider", "claude", "--origin-thread-id", SESSION,
        "--follow", "--timeout", "60", "--poll-interval", str(POLL_SECONDS),
    ]
    results: list[int] = []
    watcher = threading.Thread(
        target=lambda: results.append(manager_callback_watch.main(argv)), daemon=True
    )
    watcher.start()
    try:
        for task_id in ("T1", "T2"):
            _store._enqueue_raw(db_path, task_id)
            line = emitted.get(timeout=WAIT_SECONDS)
            assert line["status"] == "callback_pending"
            assert [m["task_id"] for m in line["members"]] == [task_id]
            assert watcher.is_alive()
            # The live heartbeat lets the manager stop while the card processes.
            assert hook.stop_decision(payload, root) is None
            _claim_and_ack(db_path)
            assert watcher.is_alive()
    finally:
        clock.stop()
        watcher.join(timeout=WAIT_SECONDS)

    assert not watcher.is_alive()
    # One process, one exit: it never left between the two callbacks.
    assert results == [manager_callback_watch.EXIT_TIMEOUT]
    assert emitted.get_nowait() == {"status": "timeout"}
    assert emitted.empty()
    # The heartbeat left with the watcher, so the same stop blocks again.
    assert hook.stop_decision(payload, root) is not None


def test_installed_hook_copy_is_byte_identical_to_the_source() -> None:
    source = _ROOT / "src" / "aiworkhub" / "tool_guard_hook.py"
    installed = _ROOT / ".claude" / "hooks" / "aiworkhub_tool_guard.py"
    assert installed.read_bytes() == source.read_bytes()
