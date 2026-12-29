"""NF-2026-02661: accepts of different cards validate concurrently.

``aiworkhub_agent_accept_review`` used to hold one server-wide accept lock for
its whole run, so one card's combined-tree validation (median ~300 s, up to
1571 s) blocked every other card's accept. Now only two accepts of the SAME
card exclude each other for the whole run; the canonical-tree exclusion
(``_TASK_ACCEPT_LOCK``) is held only from promotion through the accept commit.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import accept_commit
from aiworkhub import core
from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review as accept_module
from aiworkhub import server
from aiworkhub import task_store

WAIT = 10.0


class _Recorder:
    """Wall-clock intervals of each accept's validation and promote+commit section."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.validation: dict[str, tuple[float, float]] = {}
        self.section_start: dict[str, float] = {}
        self.section: dict[str, tuple[float, float]] = {}
        self.active_sections = 0
        self.max_active_sections = 0
        self.commits: list[str] = []


class _Manager:
    """``default_manager()``: a slow unlocked validation, then the real section hook."""

    def __init__(self, recorder: _Recorder, validate: Any) -> None:
        self.recorder = recorder
        self.validate = validate

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        rec = self.recorder
        started = time.monotonic()
        self.validate(task_id)
        with rec.lock:
            rec.validation[task_id] = (started, time.monotonic())
        # What ``_enter_promotion_lock`` does first, before the promotion lock.
        refusal = accept_module.promotion_section_enter()
        if refusal is not None:
            return {**refusal, "request_id": request_id, "task_id": task_id}
        with rec.lock:
            rec.section_start[task_id] = time.monotonic()
            rec.active_sections += 1
            rec.max_active_sections = max(rec.max_active_sections, rec.active_sections)
        time.sleep(0.05)  # promotion
        return {
            "ok": True, "request_id": request_id, "task_id": task_id,
            "promoted_paths": [f"src/{task_id}.py"],
        }


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    recorder = _Recorder()

    def setup(validate: Any) -> _Recorder:
        manager = _Manager(recorder, validate)
        monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
        monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
        monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(
            task_store, "get_task", lambda _root, task_id: {"task_id": task_id, "status": "done"}
        )
        monkeypatch.setattr(
            accept_commit, "snapshot_before_accept", lambda _root, auto_commit: object()
        )

        def commit_promoted(_snapshot, receipt, _card, *, task_id, **_kwargs):
            time.sleep(0.05)  # git add + commit
            with recorder.lock:
                recorder.section[task_id] = (recorder.section_start[task_id], time.monotonic())
                recorder.active_sections -= 1
                recorder.commits.append(task_id)
            return {"state": "committed", "sha": "0" * 40, "paths": receipt["promoted_paths"]}

        monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
        return recorder

    yield setup
    assert server._ACCEPTING_TASK_IDS == {}
    assert server._ACCEPT_SCOPE_SINCE == {}
    assert server._CANONICAL_SECTION_SINCE == {}
    assert server._TASK_ACCEPT_CARD_LOCKS == {}


def _accept(task_id: str, request_id: str | None = None) -> dict[str, Any]:
    return server.aiworkhub_agent_accept_review(
        request_id=request_id or f"R-{task_id}", task_id=task_id
    )


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def test_different_cards_validate_concurrently_and_promote_exclusively(install) -> None:
    # Each validation waits for the other to be validating too: under one
    # accept-wide lock the barrier breaks instead.
    barrier = threading.Barrier(2, timeout=WAIT)

    def validate(_task_id: str) -> None:
        barrier.wait()
        time.sleep(0.05)

    rec = install(validate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(_accept, ["T-A", "T-B"]))

    assert [reply["ok"] for reply in replies] == [True, True], replies
    assert [reply["commit"]["state"] for reply in replies] == ["committed", "committed"]
    assert _overlap(rec.validation["T-A"], rec.validation["T-B"])
    assert not _overlap(rec.section["T-A"], rec.section["T-B"])
    assert rec.max_active_sections == 1
    assert sorted(rec.commits) == ["T-A", "T-B"]


def test_same_card_second_accept_is_busy_and_writes_naming_it_are_refused(
    install, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.1)
    validating, release = threading.Event(), threading.Event()

    def validate(task_id: str) -> None:
        if task_id == "T-SLOW":
            validating.set()
            assert release.wait(WAIT)

    install(validate)

    @server._serialize_task_lifecycle_write
    def mutation(**kwargs: str) -> dict[str, bool]:
        return {"ok": True}

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        first = pool.submit(_accept, "T-SLOW")
        assert validating.wait(WAIT)
        busy = _accept("T-SLOW", request_id="R-T-SLOW-2")
        assert busy["ok"] is False and busy["error"] == "accept_busy"
        assert busy["task_id"] == "T-SLOW"
        assert busy["accepting_task_ids"] == ["T-SLOW"]
        assert busy["held_seconds"]["T-SLOW"] >= 0
        refusal = mutation(task_id="T-SLOW")
        assert refusal["error"] == "accept_in_progress_for_task"
        assert refusal["task_id"] == "T-SLOW"
        # Another card is neither busy nor refused meanwhile.
        assert mutation(task_id="T-OTHER") == {"ok": True}
        assert _accept("T-OTHER")["ok"] is True
    finally:
        release.set()
        reply = first.result(timeout=WAIT)
        pool.shutdown()
    assert reply["ok"] is True
    assert mutation(task_id="T-SLOW") == {"ok": True}


def test_tool_never_promotes_while_the_lane_scope_holds_the_tree(
    install, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.1)
    rec = install(lambda _task_id: None)
    held, release = threading.Event(), threading.Event()

    def lane() -> None:
        with server._TaskAcceptScope("T-LANE") as scope:
            # The lane promotes: it holds the canonical-tree section from here on.
            assert scope.enter_section() is None
            held.set()
            release.wait(WAIT)

    thread = threading.Thread(target=lane)
    thread.start()
    try:
        assert held.wait(WAIT)
        reply = _accept("T-TOOL")
    finally:
        release.set()
        thread.join()
    # The tool validated, then refused at promotion naming the lane's card.
    assert "T-TOOL" in rec.validation
    assert reply["ok"] is False and reply["error"] == "accept_busy"
    assert reply["phase"] == "promotion"
    assert reply["accepting_task_ids"] == ["T-LANE"]
    assert rec.commits == [] and rec.section_start == {}
    assert _accept("T-TOOL")["ok"] is True


def test_section_is_left_after_the_commit_and_unbound_hook_is_a_no_op(install) -> None:
    assert accept_module.promotion_section_enter() is None
    install(lambda _task_id: None)
    assert _accept("T-ONE")["ok"] is True
    got: list[bool] = []

    def probe() -> None:
        if server._TASK_ACCEPT_LOCK.acquire(timeout=1):
            got.append(True)
            server._TASK_ACCEPT_LOCK.release()

    other = threading.Thread(target=probe)
    other.start()
    other.join()
    assert got == [True]


def test_promotion_section_is_entered_before_the_promotion_lock() -> None:
    source = Path(accept_module.__file__).read_text(encoding="utf-8")
    body = source[source.index("def _enter_promotion_lock():"):]
    assert body.index("promotion_section_enter()") < body.index("self._promotion_lock(")


def test_second_promotion_waits_for_first_commit_and_both_commit(
    install, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both cards promote the SAME path. The second tries to promote while the
    # first sits between its promotion and its commit; the snapshot it is
    # committed against must be taken inside the section, after that commit,
    # or the first card's uncommitted bytes would make it skip.
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", WAIT)
    shared = "src/shared.py"
    tree_dirty: set[str] = set()
    tree_lock = threading.Lock()
    first_in_commit, release_first = threading.Event(), threading.Event()
    second_validated = threading.Event()
    commits: list[str] = []

    class _SharedPathManager:
        def accept_review(self, request_id: str, task_id: str, **_kw: Any) -> dict[str, Any]:
            if task_id == "T-SECOND":
                assert first_in_commit.wait(WAIT)
                second_validated.set()
            refusal = accept_module.promotion_section_enter()
            if refusal is not None:
                return {**refusal, "request_id": request_id, "task_id": task_id}
            with tree_lock:
                tree_dirty.add(shared)  # promotion
            return {
                "ok": True, "request_id": request_id, "task_id": task_id,
                "promoted_paths": [shared],
            }

    def snapshot(_root: Any, auto_commit: bool) -> accept_commit.PreAcceptSnapshot:
        with tree_lock:
            return accept_commit.PreAcceptSnapshot(Path("."), dirty=frozenset(tree_dirty))

    def commit_promoted(snap, receipt, _card, *, task_id, **_kw) -> dict[str, Any]:
        paths = list(receipt["promoted_paths"])
        if task_id == "T-FIRST":
            first_in_commit.set()
            assert second_validated.wait(WAIT)
            time.sleep(0.1)  # the second accept reaches the section meanwhile
            assert release_first.wait(WAIT)
        if set(paths) & snap.dirty:
            return {"state": "skipped", "reason": "promoted_path_dirty_before_accept",
                    "paths": paths}
        with tree_lock:
            tree_dirty.difference_update(paths)
            commits.append(task_id)
        return {"state": "committed", "sha": "0" * 40, "paths": paths}

    install(lambda _task_id: None)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: _SharedPathManager())
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", snapshot)
    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_accept, "T-FIRST")
        # Started only once the first is between promote and commit, so its
        # unlocked pre-accept snapshot surely sees the shared path dirty.
        assert first_in_commit.wait(WAIT)
        assert tree_dirty == {shared}
        second = pool.submit(_accept, "T-SECOND")
        assert second_validated.wait(WAIT)
        release_first.set()
        replies = [first.result(timeout=WAIT), second.result(timeout=WAIT)]

    assert [reply["ok"] for reply in replies] == [True, True], replies
    for reply in replies:
        assert reply["commit"]["state"] == "committed", reply["commit"]
        assert reply["commit"]["paths"] == [shared]
    assert commits == ["T-FIRST", "T-SECOND"]
    assert tree_dirty == set()


def test_promotion_outside_the_section_fails_closed_when_it_is_busy(
    install, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A manager that promotes without the bound hook gets its commit section
    # entered afterwards; a busy section is an explicit failure, never an ok
    # reply with the promoted bytes left uncommitted.
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.1)
    rec = install(lambda _task_id: None)

    class _Unhooked:
        def accept_review(self, request_id: str, task_id: str, **_kw: Any) -> dict[str, Any]:
            return {"ok": True, "request_id": request_id, "task_id": task_id,
                    "promoted_paths": ["src/unhooked.py"]}

    monkeypatch.setattr(process_launcher, "default_manager", lambda: _Unhooked())
    held, release = threading.Event(), threading.Event()

    def lane() -> None:
        with server._TaskAcceptScope("T-LANE") as scope:
            # The lane promotes: it holds the canonical-tree section from here on.
            assert scope.enter_section() is None
            held.set()
            release.wait(WAIT)

    thread = threading.Thread(target=lane)
    thread.start()
    try:
        assert held.wait(WAIT)
        reply = _accept("T-UNHOOKED")
    finally:
        release.set()
        thread.join()
    assert reply["ok"] is False and reply["error"] == "accept_commit_section_busy"
    assert reply["accept_landed"] is True
    assert reply["promoted_paths"] == ["src/unhooked.py"]
    assert reply["commit"]["state"] == "failed"
    assert rec.commits == []
