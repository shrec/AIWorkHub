"""NF-2026-03049 / NF-2026-03038: a serialized card starts after its blocker's accept.

NF-2026-03049: ``dependency_autolaunch.reconcile_after_accept`` was reached
only from ``core.mark_done``.  A review-first card is accepted through
``ProcessManager.accept_review`` (the accept tool, its detached job and a
``manager_correction`` accept), which never called it, so a
``serialized_behind`` dependent stayed pending until launched by hand.  The
accept delegation now runs the same reconcile once the accept landed, and an
unstarted dependent carries the reason on its card.

NF-2026-03038: the serialization refusal advertises ``parallel_overlap=true``,
yet its ``depends_on`` write made that relaunch fail ``dependency_not_done``.
The override now drops exactly the ``serialized_behind`` edges; an authored
``depends_on`` is still judged by the gate.
"""

from __future__ import annotations

import ast
import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import dependency_autolaunch, process_launcher, process_launcher_ext17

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


# -- NF-2026-03049: the production accept path starts the dependent -----------


def test_accept_review_launches_the_serialized_dependent_without_a_manual_call(
    repo, manager, monkeypatch
):
    _serialized_candidate(repo, manager)
    calls = _land_accept(monkeypatch, repo)
    launcher = _Launcher()
    _register(monkeypatch, launcher)

    result = manager.accept_review("request-owner", "owner")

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

    result = manager.accept_review("request-owner", "owner")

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

    result = manager.accept_review("request-owner", "owner")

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

    result = manager.accept_review("request-owner", "owner")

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

    manager.accept_review("request-owner", "owner")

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


def test_the_tool_accept_path_reaches_the_dependent_start():
    accept = _function(SRC / "process_launcher.py", ("ProcessManager", "accept_review"))
    assert "process_launcher_ext17.start_dependents_after_accept" in _called(accept)
    start = _function(SRC / "process_launcher_ext17.py", ("start_dependents_after_accept",))
    assert "core.start_dependents_after_accept" in _called(start)
    # One post-accept dependent start: mark_done reaches the same core function.
    mark_done = _function(SRC / "core.py", ("mark_done",))
    assert "start_dependents_after_accept" in _called(mark_done)
    shared = _function(SRC / "core.py", ("start_dependents_after_accept",))
    assert "dependency_autolaunch.reconcile_after_accept" in _called(shared)
    # The accept tool (and its detached job, which re-runs the tool) lands
    # through ProcessManager.accept_review.
    server_calls = {
        ast.unparse(node.func)
        for node in ast.walk(ast.parse((SRC / "server.py").read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
    }
    assert "manager.accept_review" in server_calls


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
