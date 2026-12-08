from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from aiworkhub.server import _serialize_task_lifecycle_write


def test_task_lifecycle_write_wrapper_allows_only_one_active_call() -> None:
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    @_serialize_task_lifecycle_write
    def mutation(value: int) -> int:
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.01)
        with state_lock:
            active -= 1
        return value

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sorted(pool.map(mutation, range(3))) == [0, 1, 2]
    assert max_active == 1


def test_launch_is_not_queued_behind_a_lifecycle_write(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # NF-2026-02570: an accept holds the lifecycle lock for its whole
    # validation; a launch arriving meanwhile must still run.
    from aiworkhub import server

    monkeypatch.setattr(
        server, "_launch_task_internal", lambda **kwargs: {"task_id": kwargs["task_id"]}
    )
    held = threading.Event()
    release = threading.Event()

    def hold_lifecycle() -> None:
        with server._TASK_LIFECYCLE_WRITE_LOCK:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold_lifecycle)
    holder.start()
    try:
        assert held.wait(10)
        pool = ThreadPoolExecutor(max_workers=1)
        reply = pool.submit(server.aiworkhub_agent_launch_task, task_id="t1").result(timeout=5)
        pool.shutdown()
        assert reply == {"task_id": "t1"}
    finally:
        release.set()
        holder.join()
