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
    # NF-2026-02711 reserves the request id through the live manager first; a
    # double without reserve_launch_request keeps this test off the real store.
    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: object())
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


def _hold_accept(server, task_id, held, release):  # type: ignore[no-untyped-def]
    def run() -> None:
        with server._TaskAcceptScope(task_id):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_lifecycle_write_is_not_queued_behind_an_accept() -> None:
    # NF-2026-02587: a reject parked 1801 s on the lifecycle lock while the
    # auto-accept lane ran neighbour tests; accepts now hold their own lock.
    from aiworkhub import server

    @server._serialize_task_lifecycle_write
    def mutation(*, task_id: str) -> dict[str, str]:
        return {"task_id": task_id}

    held, release = threading.Event(), threading.Event()
    holder = _hold_accept(server, "accepting", held, release)
    try:
        assert held.wait(10)
        pool = ThreadPoolExecutor(max_workers=1)
        reply = pool.submit(mutation, task_id="other").result(timeout=5)
        pool.shutdown()
        assert reply == {"task_id": "other"}
    finally:
        release.set()
        holder.join()


def test_lifecycle_write_naming_the_accepting_card_is_refused() -> None:
    from aiworkhub import server

    ran: list[dict[str, str]] = []

    @server._serialize_task_lifecycle_write
    def mutation(**kwargs: str) -> dict[str, bool]:
        ran.append(kwargs)
        return {"ok": True}

    @server._serialize_reject_then_relaunch
    def reject(**kwargs: str) -> dict[str, bool]:
        ran.append(kwargs)
        return {"ok": True}

    with server._TaskAcceptScope("c1"):
        for call in (
            lambda: mutation(task_id="c1"),
            lambda: mutation(target_task_id="c1"),
            lambda: reject(task_id="c1", request_id="r1"),
        ):
            refusal = call()
            assert refusal["ok"] is False
            assert refusal["error"] == "accept_in_progress_for_task"
            assert refusal["task_id"] == "c1"
        assert mutation(task_id="c2") == {"ok": True}
    assert ran == [{"task_id": "c2"}]
    assert mutation(task_id="c1") == {"ok": True}
    assert server._ACCEPTING_TASK_IDS == {}


def test_accepts_of_one_card_still_exclude_each_other() -> None:
    from aiworkhub import server

    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def accept(task_id: str) -> str:
        nonlocal active, max_active
        with server._TaskAcceptScope(task_id):
            with state_lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.01)
            with state_lock:
                active -= 1
        return task_id

    with ThreadPoolExecutor(max_workers=3) as pool:
        # Same card: its accept lock excludes the others. Other cards validate side by side.
        assert sorted(pool.map(accept, ["a", "a", "a"])) == ["a", "a", "a"]
    assert max_active == 1
    assert server._ACCEPTING_TASK_IDS == {}


def test_auto_accept_lane_takes_the_server_accept_scope() -> None:
    from aiworkhub import auto_accept_lane, server

    scope = auto_accept_lane._accept_scope("c1")
    assert isinstance(scope, server._TaskAcceptScope)
    with scope:
        assert server._ACCEPTING_TASK_IDS == {"c1": 1}
    assert server._ACCEPTING_TASK_IDS == {}


def test_accept_claim_answers_accept_busy_instead_of_queueing() -> None:
    # NF-2026-02659: a hung accept held the lock 3.6 h and later accepts
    # queued on it with no reply; the tool's claim waits a bounded time and
    # names the accept that holds it.
    from aiworkhub import server

    held, release = threading.Event(), threading.Event()
    holder = _hold_accept(server, "slow", held, release)
    try:
        assert held.wait(10)
        # NF-2026-02661: the claim is per card; only an accept of "slow" blocks it.
        claim = server._AcceptLockClaim("slow", 0.05)
        busy = claim.busy
        assert busy is not None and busy["ok"] is False
        assert busy["error"] == "accept_busy"
        assert busy["accepting_task_ids"] == ["slow"]
        assert busy["held_seconds"]["slow"] >= 0
        with claim:  # a refused claim gives back nothing it never took
            pass
    finally:
        release.set()
        holder.join()
    assert server._ACCEPTING_TASK_IDS == {} and server._ACCEPT_SCOPE_SINCE == {}

    claim = server._AcceptLockClaim("next", 0.05)
    assert claim.busy is None
    with claim, server._TaskAcceptScope("next"):
        assert server._ACCEPTING_TASK_IDS == {"next": 1}
    got: list[bool] = []

    def probe() -> None:
        if server._TASK_ACCEPT_LOCK.acquire(timeout=1):
            got.append(True)
            server._TASK_ACCEPT_LOCK.release()

    other = threading.Thread(target=probe)
    other.start()
    other.join()
    assert got == [True]  # claim and scope both gave the lock back
    assert server._ACCEPT_SCOPE_SINCE == {}
