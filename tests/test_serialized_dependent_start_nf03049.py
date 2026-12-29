"""NF-2026-03049 / NF-2026-03139 / NF-2026-03038: serialized dependents start.

NF-2026-03049: ``dependency_autolaunch.reconcile_after_accept`` was reached
only from ``core.mark_done``.  A review-first card is accepted through
``ProcessManager.accept_review`` (the accept tool, its detached job and a
``manager_correction`` accept), which never called it, so a
``serialized_behind`` dependent stayed pending until launched by hand.  The
shared ``process_launcher_ext17.start_dependents_after_accept`` runs the same
reconcile once the accept landed, and an unstarted dependent carries the
reason on its card.

NF-2026-03139: that start ran inside ``ProcessManager.accept_review``, before
its callers committed the promoted paths, so the dependent was seeded from the
old HEAD.  The accept tool and ``auto_accept_lane.run_accept`` now start it
after their own commit, outside the canonical-tree section or accept scope;
these tests record that order for both entry points and, in a real git
repository, that the launcher observes the accept commit as HEAD.

NF-2026-03038: the serialization refusal advertises ``parallel_overlap=true``,
yet its ``depends_on`` write made that relaunch fail ``dependency_not_done``.
The override now drops exactly the ``serialized_behind`` edges; an authored
``depends_on`` is still judged by the gate.
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import sqlite3
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import (
    accept_commit,
    accept_overlap_steer,
    auto_accept_lane,
    core,
    dependency_autolaunch,
    learning_commit_store,
    process_launcher,
    process_launcher_ext17,
    server,
    task_store,
)
from aiworkhub import process_launcher_accept_review as accept_module
from aiworkhub.sdlc_deploy_proof import scrubbed_git_env

_NF03019_PATH = Path(__file__).resolve().parent / "test_launch_serialization_nf03019.py"
_spec = importlib.util.spec_from_file_location("_nf03019_helpers_for_nf03049", _NF03019_PATH)
assert _spec is not None and _spec.loader is not None
s19 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s19)

# The NF-2026-03019 fixtures: a real task DB (autouse) and a real
# ProcessManager over it that stops right after preflight.
repo = s19.repo
manager = s19.manager

SRC = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"


class _Launcher:
    """A registered worker launcher recording every spawn it is asked for."""

    def __init__(self, reply: dict[str, Any] | None = None) -> None:
        self.reply = reply or {"ok": True, "process_started": True}
        self.launched: list[str] = []

    def __call__(self, task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        self.launched.append(task_id)
        return {**self.reply, "request_id": request_id}


def _serialized_candidate(repo_root: Path, mgr: process_launcher.ProcessManager) -> None:
    s19._launched(repo_root, "owner", ["src/shared.py"], status="review")
    s19._insert_card(repo_root, "candidate", allowed_writes=["src/shared.py"])
    assert s19._launch(mgr)["blocked_reason"] == "serialized_behind:owner"
    card = s19._card(repo_root, "candidate")
    assert (card["depends_on"], card["serialized_behind"]) == (["owner"], ["owner"])


def _land_accept(monkeypatch: pytest.MonkeyPatch, repo_root: Path, *, ok: bool = True) -> list[str]:
    """Stub only the accept implementation; it finishes the card like the real one."""
    calls: list[str] = []

    def accept_impl(self: Any, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        calls.append(task_id)
        if not ok:
            return {"ok": False, "error": "quality_gate_refused", "task_id": task_id}
        s19._accept(repo_root, task_id)
        return {"ok": True, "request_id": request_id, "task_id": task_id, "promoted_paths": []}

    monkeypatch.setattr(process_launcher, "_accept_review_impl", accept_impl)
    return calls


def _register(monkeypatch: pytest.MonkeyPatch, launcher: _Launcher | None) -> None:
    monkeypatch.setattr(dependency_autolaunch, "_registered_launch", launcher)


# -- NF-2026-03049: the shared post-accept start launches the dependent --------


def _accept_then_start(mgr: process_launcher.ProcessManager, repo_root: Path) -> dict[str, Any]:
    """What both accept entry points do: accept, commit, then the shared start."""
    result = mgr.accept_review("request-owner", "owner")
    return process_launcher_ext17.start_dependents_after_accept(repo_root, "owner", result)


def test_accept_review_alone_starts_no_dependent(repo, manager, monkeypatch):
    # NF-2026-03139: the delegation returns before its callers commit, so it
    # must not start anything itself.
    _serialized_candidate(repo, manager)
    calls = _land_accept(monkeypatch, repo)
    launcher = _Launcher()
    _register(monkeypatch, launcher)

    result = manager.accept_review("request-owner", "owner")

    assert calls == ["owner"]
    assert result["ok"] is True
    assert "dependency_autolaunch" not in result
    assert launcher.launched == []


def test_the_shared_start_launches_the_serialized_dependent(repo, manager, monkeypatch):
    _serialized_candidate(repo, manager)
    calls = _land_accept(monkeypatch, repo)
    launcher = _Launcher()
    _register(monkeypatch, launcher)

    result = _accept_then_start(manager, repo)

    assert calls == ["owner"]
    assert result["ok"] is True
    assert launcher.launched == ["candidate"]
    outcome = result["dependency_autolaunch"]
    assert outcome["trigger_task_id"] == "owner"
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]
    assert outcome["not_started_recorded"] == []


def test_a_refused_accept_starts_nothing(repo, manager, monkeypatch):
    _serialized_candidate(repo, manager)
    _land_accept(monkeypatch, repo, ok=False)
    launcher = _Launcher()
    _register(monkeypatch, launcher)

    result = _accept_then_start(manager, repo)

    assert result["ok"] is False
    assert "dependency_autolaunch" not in result
    assert launcher.launched == []
    assert s19._card(repo, "candidate")["depends_on"] == ["owner"]


def test_a_reconcile_failure_never_fails_the_landed_accept(repo, manager, monkeypatch):
    _serialized_candidate(repo, manager)
    _land_accept(monkeypatch, repo)

    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dependency_autolaunch, "reconcile_after_accept", broken)

    result = _accept_then_start(manager, repo)

    assert result["ok"] is True
    assert result["dependency_autolaunch"]["ok"] is False
    assert result["dependency_autolaunch"]["error"].startswith(
        "dependency_autolaunch_raised:OperationalError"
    )


def test_an_unstarted_dependent_records_why_and_keeps_its_hold(repo, manager, monkeypatch):
    _serialized_candidate(repo, manager)
    _land_accept(monkeypatch, repo)
    launcher = _Launcher({"ok": False, "stderr": "workforce_route_absent"})
    _register(monkeypatch, launcher)

    result = _accept_then_start(manager, repo)

    assert launcher.launched == ["candidate"]
    assert result["dependency_autolaunch"]["not_started_recorded"] == ["candidate"]
    note = s19._card(repo, "candidate")[dependency_autolaunch.DEPENDENT_NOT_STARTED_KEY]
    assert note["trigger_task_id"] == "owner"
    assert note["reason"] == "launch_not_claimed"
    assert note["detail"]["stderr"] == "workforce_route_absent"
    assert note["detail"]["denial_kind"] == "deterministic"
    # The annotation leaves updated_at alone, so the deterministic hold still
    # holds: a second pass does not re-issue the identical denied launch.
    again = dependency_autolaunch.reconcile_after_accept(
        repo, "owner", dependency_autolaunch.launch_registered
    )
    assert launcher.launched == ["candidate"]
    [skipped] = [row for row in again["skipped"] if row["task_id"] == "candidate"]
    assert skipped["reason"].startswith("deterministic_denial_hold:")


def test_without_a_registered_launcher_the_reason_is_recorded(repo, manager, monkeypatch):
    _serialized_candidate(repo, manager)
    _land_accept(monkeypatch, repo)
    _register(monkeypatch, None)

    _accept_then_start(manager, repo)

    note = s19._card(repo, "candidate")[dependency_autolaunch.DEPENDENT_NOT_STARTED_KEY]
    assert note["reason"] == dependency_autolaunch.LAUNCH_NOT_STARTED
    assert note["detail"]["detail"] == dependency_autolaunch.NO_WORKER_LAUNCHER
    card = s19._card(repo, "candidate")
    assert (card["status"], card["worker_status"]) == ("pending", "unclaimed")


def test_a_card_not_depending_on_the_accepted_one_is_not_annotated(repo, monkeypatch):
    s19._insert_card(repo, "elsewhere", depends_on=["unrelated"])
    s19._insert_card(repo, "unrelated")
    s19._insert_card(repo, "owner", status="finished", worker_status="done")
    _register(monkeypatch, _Launcher())

    outcome = dependency_autolaunch.reconcile_after_accept(
        repo, "owner", dependency_autolaunch.launch_registered
    )

    assert outcome["not_started_recorded"] == []
    assert dependency_autolaunch.DEPENDENT_NOT_STARTED_KEY not in s19._card(repo, "elsewhere")


def _function(path: Path, qualname: tuple[str, ...]) -> ast.FunctionDef:
    nodes: list[ast.stmt] = ast.parse(path.read_text(encoding="utf-8")).body
    found: ast.AST | None = None
    for name in qualname:
        found = next(
            node for node in nodes
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == name
        )
        nodes = found.body  # type: ignore[union-attr]
    assert isinstance(found, ast.FunctionDef)
    return found


def _called(fn: ast.FunctionDef) -> set[str]:
    return {
        ast.unparse(node.func) for node in ast.walk(fn) if isinstance(node, ast.Call)
    }


def _calls(fn: ast.FunctionDef, name: str) -> list[ast.Call]:
    return [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == name
    ]


START = "process_launcher_ext17.start_dependents_after_accept"


def test_the_dependent_start_is_wired_to_both_accept_entry_points_after_the_commit():
    # NF-2026-03139: the delegation no longer starts dependents; its callers do.
    accept = _function(SRC / "process_launcher.py", ("ProcessManager", "accept_review"))
    assert START not in _called(accept)
    start = _function(SRC / "process_launcher_ext17.py", ("start_dependents_after_accept",))
    assert "core.start_dependents_after_accept" in _called(start)
    # mark_done keeps its own call to the same core function, unchanged.
    mark_done = _function(SRC / "core.py", ("mark_done",))
    assert "start_dependents_after_accept" in _called(mark_done)
    shared = _function(SRC / "core.py", ("start_dependents_after_accept",))
    assert "dependency_autolaunch.reconcile_after_accept" in _called(shared)
    # The tool: once in the busy-commit refusal, once after leave + steering.
    tool = _function(SRC / "server.py", ("aiworkhub_agent_accept_review",))
    starts = sorted(node.lineno for node in _calls(tool, START))
    assert len(starts) == 2
    [leave] = [node.lineno for node in _calls(tool, "section.leave")]
    [steer] = [node.lineno for node in _calls(tool, "accept_overlap_steer.steer_after_accept")]
    [commit] = [node.lineno for node in _calls(tool, "accept_commit.commit_promoted")]
    assert starts[0] < commit < leave < steer < starts[1]
    # The lane: once, after the accept scope's block and steering.
    # The lane's body is _run_accept; its accept scope is the With on _accept_scope(...).
    lane = _function(SRC / "auto_accept_lane.py", ("_run_accept",))
    [lane_start] = [node.lineno for node in _calls(lane, START)]
    [scope] = [
        node
        for node in ast.walk(lane)
        if isinstance(node, ast.With)
        and any("_accept_scope" in ast.unparse(item.context_expr) for item in node.items)
    ]
    [lane_steer] = [
        node.lineno for node in _calls(lane, "accept_overlap_steer.steer_after_accept")
    ]
    assert scope.end_lineno is not None and scope.end_lineno < lane_steer < lane_start


# -- NF-2026-03139: dependents start only after the accept's own commit ---------


TOOL_TASK = "T-OWNER"
DEPENDENCY_OUTCOME = {"ok": True, "trigger_task_id": TOOL_TASK, "launched": []}


class _Order:
    """One accept's observable steps and what the dependent's launcher saw."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.starts: list[dict[str, Any]] = []
        self.head: Any = None

    def start(self, repo_root: Path, task_id: str) -> dict[str, Any]:
        """Stand-in for ``core.start_dependents_after_accept`` (the launcher)."""
        self.starts.append({
            "task_id": task_id,
            "section_held": task_id in server._CANONICAL_SECTION_SINCE,
            "events_before": list(self.events),
            "head": self.head(repo_root) if self.head is not None else None,
        })
        self.events.append("start")
        return {
            "source_graph_refresh": {"ok": True, "triggered": False},
            "dependency_autolaunch": dict(DEPENDENCY_OUTCOME),
        }


class _ToolManager:
    """``default_manager()``: promotes inside the bound canonical-tree section."""

    def __init__(self, order: _Order, *, ok: bool = True, hooked: bool = True) -> None:
        self.order, self.ok, self.hooked = order, ok, hooked
        self.promote: Any = None

    def accept_review(self, request_id: str, task_id: str, **_kw: Any) -> dict[str, Any]:
        if not self.ok:
            return {"ok": False, "error": "quality_gate_refused", "task_id": task_id}
        if self.hooked:
            refusal = accept_module.promotion_section_enter()
            if refusal is not None:
                return {**refusal, "request_id": request_id, "task_id": task_id}
        if self.promote is not None:
            self.promote()
        self.order.events.append("promote")
        return {
            "ok": True, "request_id": request_id, "task_id": task_id,
            "promoted_paths": ["src/feature.py"],
        }


def _common_stubs(
    monkeypatch: pytest.MonkeyPatch, order: _Order, *, stub_start: bool = True
) -> None:
    def steer(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        order.events.append("steer")
        return {"state": "none", "notified": [], "failed": []}

    monkeypatch.setattr(accept_overlap_steer, "steer_after_accept", steer)
    if stub_start:
        monkeypatch.setattr(core, "start_dependents_after_accept", order.start)
    monkeypatch.setattr(core, "schedule_posix_replay_after_accept", lambda *_a, **_kw: {})
    monkeypatch.setattr(
        core, "settle_callbacks_after_decision", lambda *_a, **_kw: {"callback_settled": []}
    )


@pytest.fixture
def tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The accept tool with a stub manager and a recording commit and launcher."""
    order = _Order()
    mgr = _ToolManager(order)
    _common_stubs(monkeypatch, order)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: mgr)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(task_store, "get_task", lambda _root, task_id: {"task_id": task_id})
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda _r, auto_commit: object())

    def commit_promoted(_snapshot, receipt, _card, *, task_id, **_kw) -> dict[str, Any]:
        assert task_id in server._CANONICAL_SECTION_SINCE, "commits inside the section"
        order.events.append("commit")
        return {"state": "committed", "sha": "0" * 40, "paths": receipt["promoted_paths"]}

    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
    yield SimpleNamespace(order=order, manager=mgr)
    assert server._CANONICAL_SECTION_SINCE == {}


def _tool_accept(**kwargs: Any) -> dict[str, Any]:
    return server.aiworkhub_agent_accept_review(
        request_id="R-" + TOOL_TASK, task_id=TOOL_TASK, **kwargs
    )


def test_tool_starts_the_dependent_after_the_commit_and_after_leaving_the_section(tool):
    reply = _tool_accept()

    assert reply["ok"] is True, reply
    assert tool.order.starts == [{
        "task_id": TOOL_TASK,
        "section_held": False,
        "events_before": ["promote", "commit", "steer"],
        "head": None,
    }]
    assert reply["dependency_autolaunch"] == DEPENDENCY_OUTCOME


def test_tool_hand_promotion_accept_starts_the_dependent(tool, monkeypatch):
    def hand(_manager, request_id, task_id, *, hand_promotion, **_kw) -> dict[str, Any]:
        tool.order.events.append("hand_accept")
        return {"ok": True, "request_id": request_id, "task_id": task_id,
                "promoted_paths": ["src/feature.py"], "hand_promotion": hand_promotion}

    monkeypatch.setattr(accept_module, "accept_review_hand_promotion", hand)

    reply = _tool_accept(hand_promotion={"commit_sha": "a" * 40, "reason": "landed by hand"})

    assert reply["ok"] is True, reply
    assert reply["commit"]["state"] == "skipped"
    assert [start["events_before"] for start in tool.order.starts] == [["hand_accept", "steer"]]
    assert tool.order.starts[0]["section_held"] is False
    assert reply["dependency_autolaunch"] == DEPENDENCY_OUTCOME


def test_tool_busy_commit_section_still_starts_the_dependent_once(tool, monkeypatch):
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.1)
    tool.manager.hooked = False
    held, release = threading.Event(), threading.Event()

    def lane() -> None:
        with server._TaskAcceptScope("T-LANE") as scope:
            # The lane promotes: it holds the canonical-tree section from here on.
            assert scope.enter_section() is None
            held.set()
            release.wait(10.0)

    thread = threading.Thread(target=lane)
    thread.start()
    try:
        assert held.wait(10.0)
        reply = _tool_accept()
    finally:
        release.set()
        thread.join()

    assert reply["ok"] is False and reply["error"] == "accept_commit_section_busy"
    assert reply["accept_landed"] is True
    assert reply["commit"]["state"] == "failed"
    assert [start["events_before"] for start in tool.order.starts] == [["promote"]]
    assert tool.order.starts[0]["section_held"] is False
    assert reply["dependency_autolaunch"] == DEPENDENCY_OUTCOME


def test_tool_refused_accept_starts_nothing(tool):
    tool.manager.ok = False

    reply = _tool_accept()

    assert reply["ok"] is False
    assert tool.order.starts == []
    assert "dependency_autolaunch" not in reply


def test_tool_raising_reconcile_never_fails_the_landed_accept(tool, monkeypatch):
    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(core, "start_dependents_after_accept", broken)

    reply = _tool_accept()

    assert reply["ok"] is True, reply
    assert reply["commit"]["state"] == "committed"
    assert reply["dependency_autolaunch"]["ok"] is False
    assert reply["dependency_autolaunch"]["error"].startswith(
        "dependency_autolaunch_raised:OperationalError"
    )


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """``auto_accept_lane.run_accept`` with a recording scope, commit and launcher."""
    order = _Order()
    state: dict[str, Any] = {"ok": True, "commit": {"state": "committed", "sha": "0" * 40}}
    _common_stubs(monkeypatch, order)

    @contextlib.contextmanager
    def scope(_task_id: str) -> Any:
        order.events.append("scope_enter")
        try:
            yield
        finally:
            order.events.append("scope_exit")

    class Manager:
        def accept_review(self, request_id: str, task_id: str) -> dict[str, Any]:
            order.events.append("accept")
            if not state["ok"]:
                return {"ok": False, "error": "quality_gate_refused"}
            return {"ok": True, "task_id": task_id, "promoted_paths": ["src/feature.py"]}

    def commit_promoted(_snapshot, _receipt, _card, **_kw) -> dict[str, Any]:
        order.events.append("commit")
        return dict(state["commit"])

    monkeypatch.setattr(auto_accept_lane, "_accept_scope", scope)
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda _r, **_kw: object())
    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
    monkeypatch.setattr(task_store, "get_task", lambda _root, task_id: {"task_id": task_id})
    monkeypatch.setattr(
        learning_commit_store, "record_disposition", lambda *_a, **_kw: {"ok": True}
    )

    def run() -> dict[str, Any]:
        return auto_accept_lane.run_accept(
            Manager(), repo=tmp_path, task_id=TOOL_TASK, request_id="R-" + TOOL_TASK
        )

    return SimpleNamespace(order=order, state=state, run=run)


@pytest.mark.parametrize(
    "commit",
    [
        {"state": "committed", "sha": "0" * 40},
        {"state": "failed", "reason": "pre_commit_hook_failed"},
        {"state": "skipped", "reason": "promoted_path_dirty_before_accept"},
    ],
    ids=["committed", "failed", "skipped"],
)
def test_lane_starts_the_dependent_once_after_its_scope_commit_and_steering(lane, commit):
    lane.state["commit"] = commit

    reply = lane.run()

    assert reply["ok"] is True, reply
    assert lane.order.starts == [{
        "task_id": TOOL_TASK,
        "section_held": False,
        "events_before": ["scope_enter", "accept", "commit", "scope_exit", "steer"],
        "head": None,
    }]
    assert reply["dependency_autolaunch"] == DEPENDENCY_OUTCOME


def test_lane_refused_accept_starts_nothing(lane):
    lane.state["ok"] = False

    reply = lane.run()

    assert reply["ok"] is False
    assert lane.order.starts == []
    assert "dependency_autolaunch" not in reply


# -- the real registered launcher of a real serialized_behind dependent --------


class _ObservingLauncher(_Launcher):
    """The registered worker launcher, noting what it observes when it is called."""

    def __init__(self, order: _Order) -> None:
        super().__init__()
        self.order = order
        self.seen: list[dict[str, Any]] = []

    def __call__(self, task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        self.seen.append({
            "task_id": task_id,
            "owner_section_held": "owner" in server._CANONICAL_SECTION_SINCE,
            "events_before": list(self.order.events),
        })
        return super().__call__(task_id, runner, topic, request_id)


def _real_dependent_setup(
    repo_root: Path, mgr: process_launcher.ProcessManager, monkeypatch: pytest.MonkeyPatch
) -> tuple[_Order, _ObservingLauncher]:
    _serialized_candidate(repo_root, mgr)
    order = _Order()
    _common_stubs(monkeypatch, order, stub_start=False)
    launcher = _ObservingLauncher(order)
    _register(monkeypatch, launcher)
    monkeypatch.setattr(core, "repo_root", lambda: repo_root)
    return order, launcher


def test_tool_real_launcher_starts_the_serialized_dependent_after_the_commit(
    repo, manager, monkeypatch
):
    order, launcher = _real_dependent_setup(repo, manager, monkeypatch)
    tool_manager = _ToolManager(order)
    tool_manager.promote = lambda: s19._accept(repo, "owner")
    monkeypatch.setattr(process_launcher, "default_manager", lambda: tool_manager)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda _r, auto_commit: object())

    def commit_promoted(_snapshot, receipt, _card, *, task_id, **_kw) -> dict[str, Any]:
        assert launcher.launched == [], "no dependent starts before the accept commit"
        order.events.append("commit")
        return {"state": "committed", "sha": "0" * 40, "paths": receipt["promoted_paths"]}

    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)

    reply = server.aiworkhub_agent_accept_review(request_id="request-owner", task_id="owner")

    assert reply["ok"] is True, reply
    assert launcher.launched == ["candidate"]
    assert launcher.seen == [{
        "task_id": "candidate",
        "owner_section_held": False,
        "events_before": ["promote", "commit", "steer"],
    }]
    outcome = reply["dependency_autolaunch"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]
    assert server._CANONICAL_SECTION_SINCE == {}


def test_lane_real_launcher_starts_the_serialized_dependent_after_the_commit(
    repo, manager, monkeypatch
):
    order, launcher = _real_dependent_setup(repo, manager, monkeypatch)

    @contextlib.contextmanager
    def scope(_task_id: str) -> Any:
        order.events.append("scope_enter")
        try:
            yield
        finally:
            order.events.append("scope_exit")

    class Manager:
        def accept_review(self, request_id: str, task_id: str) -> dict[str, Any]:
            s19._accept(repo, task_id)
            order.events.append("accept")
            return {"ok": True, "task_id": task_id, "promoted_paths": ["src/shared.py"]}

    def commit_promoted(_snapshot, _receipt, _card, **_kw) -> dict[str, Any]:
        assert launcher.launched == [], "no dependent starts before the accept commit"
        order.events.append("commit")
        return {"state": "committed", "sha": "0" * 40, "paths": ["src/shared.py"]}

    monkeypatch.setattr(auto_accept_lane, "_accept_scope", scope)
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda _r, **_kw: object())
    monkeypatch.setattr(accept_commit, "commit_promoted", commit_promoted)
    monkeypatch.setattr(
        learning_commit_store, "record_disposition", lambda *_a, **_kw: {"ok": True}
    )

    reply = auto_accept_lane.run_accept(
        Manager(), repo=repo, task_id="owner", request_id="request-owner"
    )

    assert reply["ok"] is True, reply
    assert launcher.launched == ["candidate"]
    assert launcher.seen == [{
        "task_id": "candidate",
        "owner_section_held": False,
        "events_before": ["scope_enter", "accept", "commit", "scope_exit", "steer"],
    }]
    outcome = reply["dependency_autolaunch"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]


def test_lane_raising_start_never_fails_the_landed_accept(lane, monkeypatch):
    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(core, "start_dependents_after_accept", broken)

    reply = lane.run()

    assert reply["ok"] is True, reply
    assert reply["dependency_autolaunch"]["ok"] is False
    assert reply["dependency_autolaunch"]["error"].startswith(
        "dependency_autolaunch_raised:OperationalError"
    )


# -- a real temporary git repository: the launcher sees the accept commit ------


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, env=scrubbed_git_env(), check=False,
    )
    assert completed.returncode == 0, (args, completed.stderr)
    return completed.stdout


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    for key, value in (
        ("user.name", "AIWorkHub Test"),
        ("user.email", "test@aiworkhub.invalid"),
        ("commit.gpgsign", "false"),
        ("core.autocrlf", "false"),
    ):
        _git(root, "config", key, value)
    (root / ".gitignore").write_bytes(b".aiworkhub/\n")
    (root / "src" / "feature.py").write_bytes(b"VALUE = 0\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


GIT_CARD = {
    "task_id": TOOL_TASK,
    "title": "Owner lands its feature",
    "topic": "serialized_start",
    "work_kind": "feature",
    "status": "finished",
    "worker_status": "done",
}


def _promote(root: Path) -> None:
    (root / "src" / "feature.py").write_bytes(b"VALUE = 1\n")


def _real_git_order(root: Path) -> _Order:
    order = _Order()
    order.head = lambda repo_root: _git(Path(repo_root), "rev-parse", "HEAD").strip()
    return order


def test_lane_launcher_observes_the_accept_commit_as_head_in_a_real_repo(
    git_repo, monkeypatch
):
    base = _git(git_repo, "rev-parse", "HEAD").strip()
    order = _real_git_order(git_repo)
    _common_stubs(monkeypatch, order)
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task_id: dict(GIT_CARD))
    monkeypatch.setattr(
        learning_commit_store, "record_disposition", lambda *_a, **_kw: {"ok": True}
    )

    class Manager:
        def accept_review(self, request_id: str, task_id: str) -> dict[str, Any]:
            _promote(git_repo)
            return {"ok": True, "task_id": task_id, "promoted_paths": ["src/feature.py"]}

    reply = auto_accept_lane.run_accept(
        Manager(), repo=git_repo, task_id=TOOL_TASK, request_id="R-" + TOOL_TASK
    )

    assert reply["commit"]["state"] == "committed", reply["commit"]
    sha = reply["commit"]["sha"]
    assert sha != base
    assert [start["head"] for start in order.starts] == [sha]


def test_tool_launcher_observes_the_accept_commit_as_head_in_a_real_repo(
    git_repo, monkeypatch
):
    base = _git(git_repo, "rev-parse", "HEAD").strip()
    order = _real_git_order(git_repo)
    _common_stubs(monkeypatch, order)
    mgr = _ToolManager(order)
    mgr.promote = lambda: _promote(git_repo)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: mgr)
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(core, "repo_root", lambda: git_repo)
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task_id: dict(GIT_CARD))

    reply = _tool_accept(detail="full")

    assert reply["ok"] is True, reply
    assert reply["commit"]["state"] == "committed", reply["commit"]
    sha = reply["commit"]["sha"]
    assert sha != base
    assert [start["head"] for start in order.starts] == [sha]
    assert order.starts[0]["section_held"] is False


# -- NF-2026-03038: parallel_overlap overrides only serialization edges --------


def test_parallel_overlap_relaunch_succeeds_after_a_serialized_refusal(repo, manager):
    _serialized_candidate(repo, manager)

    result = s19._launch(manager, parallel_overlap=True)

    assert result["blocked_reason"] == "stop_after_preflight"
    card = s19._card(repo, "candidate")
    assert card["depends_on"] == []
    assert card["serialized_behind"] == []
    # The manager's own launch owns the card now; reconcile does not.
    assert dependency_autolaunch.SERIALIZATION_RELEASED_KEY not in card
    [event] = s19._events(
        repo, "candidate", dependency_autolaunch.LAUNCH_SERIALIZATION_OVERRIDDEN_EVENT
    )
    assert event["released"] == ["owner"]


def test_an_authored_unmet_dependency_is_still_refused_under_the_override(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"], status="review")
    s19._insert_card(repo, "authored_dep")
    s19._insert_card(
        repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["authored_dep"]
    )
    added = dependency_autolaunch.add_launch_serialization(repo, "candidate", ["owner"])
    assert added["depends_on"] == ["authored_dep", "owner"]

    result = s19._launch(manager, parallel_overlap=True)

    assert result["ok"] is False
    assert result["blocked_reason"] == "dependency_not_done:authored_dep"
    card = s19._card(repo, "candidate")
    assert card["depends_on"] == ["authored_dep"]
    assert card["serialized_behind"] == []


def test_an_authored_dependency_on_the_overlapping_card_is_never_dropped(repo, manager):
    s19._launched(repo, "owner", ["src/shared.py"], status="review")
    s19._insert_card(repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["owner"])

    result = s19._launch(manager, parallel_overlap=True)

    assert result["blocked_reason"] == "dependency_not_done:owner"
    assert s19._card(repo, "candidate")["depends_on"] == ["owner"]
    assert s19._events(
        repo, "candidate", dependency_autolaunch.LAUNCH_SERIALIZATION_OVERRIDDEN_EVENT
    ) == []


def test_an_unrecordable_override_refuses_under_a_classified_reason(repo, monkeypatch):
    s19._insert_card(repo, "candidate", depends_on=["owner"], serialized_behind=["owner"])

    def locked(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dependency_autolaunch, "_release_serialization", locked)

    refusal = process_launcher_ext17.parallel_overlap_refusal(repo, "candidate")

    assert refusal == "serialization_unrecorded:override:OperationalError"
    assert dependency_autolaunch.classify_denial(refusal) == "transient"
    assert s19._card(repo, "candidate")["depends_on"] == ["owner"]
