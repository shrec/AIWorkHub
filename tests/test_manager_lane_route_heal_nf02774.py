"""NF-2026-02774: the verified Claude manager's bootstrap heals a dead persisted Claude route.

The dashboard showed "! Route" for a live, verified Claude manager because the
coordinator-target file kept a dead Claude session id until someone claimed the
lane by hand. ``manager_lane.heal_dead_claude_route`` repoints it on the
bootstrap tool call, and never takes the lane from a live session or route.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, manager_lane, manager_route_probe, task_store  # noqa: E402

CALLER = "9ea55703-f15e-4c35-8253-4e0c96516781"
DEAD = "0b7c1d2e-3f40-4a5b-8c6d-7e8f9a0b1c2d"
THREAD = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
CLAUDE_CALLER = {"provider": "claude", "session_id": CALLER, "window_id": "claude_vscode_1"}
LIVE_CODEX = {
    "provider": "codex",
    "session_id": THREAD,
    "thread_id": THREAD,
    "window_id": "codex_window",
    "route_state": "available",
    "callback_supported": "true",
}


class Heal:
    def __init__(self, root: Path) -> None:
        self.identity: dict[str, Any] = dict(CLAUDE_CALLER)
        self.chat: dict[str, str] | None = None
        self.codex: dict[str, str] | None = None
        self.live: set[str] = set()
        self.dead_reason = "pid_not_alive"
        self.probed: list[str] = []
        self.audit_path = root / "audit.jsonl"
        self.targets_path = core._coordinator_route_state_path(root)

    def write_targets(self, payload: Any) -> bytes:
        self.targets_path.parent.mkdir(parents=True, exist_ok=True)
        raw = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
        self.targets_path.write_text(raw, encoding="utf-8")
        return self.targets_path.read_bytes()

    def targets(self) -> dict[str, Any]:
        return json.loads(self.targets_path.read_text(encoding="utf-8"))

    def audit_rows(self) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def heal(monkeypatch, tmp_path) -> Heal:
    state = Heal(tmp_path)
    monkeypatch.setenv("AIWORKHUB_AUDIT_LOG_PATH", str(state.audit_path))
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "_live_manager_identity", lambda: dict(state.identity) or None)
    monkeypatch.setattr(core, "stamped_manager_identity", lambda: dict(state.identity))
    monkeypatch.setattr(core, "_active_manager_chat_record", lambda: state.chat)
    monkeypatch.setattr(core, "_codex_manager_identity", lambda: state.codex)

    def claude_session_live(session_id: str, **_kwargs: Any) -> dict[str, Any]:
        state.probed.append(session_id)
        live = session_id in state.live
        return {"live": live, "reason": "verified" if live else state.dead_reason, "window_id": ""}

    monkeypatch.setattr(manager_route_probe, "claude_session_live", claude_session_live)
    return state


def _targets(selected: str = "claude", session_id: str = DEAD) -> dict[str, Any]:
    return {
        "schema_id": manager_lane.TARGETS_SCHEMA_ID,
        "selected_provider": selected,
        "repo_id": "repo_1",
        "targets": {
            "claude": {
                "capability_state": "callback_required",
                "route": {"session_id": session_id, "thread_id": "", "window_id": "claude_vscode_old"},
            },
            "codex": {"capability_state": "available", "route": {"thread_id": THREAD, "session_id": THREAD}},
        },
    }


# --- heal_dead_claude_route ---------------------------------------------------------------


def test_a_dead_persisted_claude_session_is_rewritten_to_the_caller_with_one_audit_row(heal) -> None:
    heal.write_targets(_targets())

    result = manager_lane.heal_dead_claude_route()

    assert result["healed"] is True
    assert result["reason"] == manager_lane.HEAL_OK
    assert result["previous_session_id"] == DEAD
    assert result["session_id"] == CALLER
    assert heal.probed == [DEAD]
    raw = heal.targets()
    assert raw["selected_provider"] == "claude"
    assert raw["repo_id"] == "repo_1"
    assert raw["targets"]["claude"]["capability_state"] == "callback_required"
    assert raw["targets"]["claude"]["route"]["session_id"] == CALLER
    assert raw["targets"]["claude"]["route"]["window_id"] == "claude_vscode_1"
    assert raw["targets"]["codex"] == _targets()["targets"]["codex"]
    assert sorted(path.name for path in heal.targets_path.parent.iterdir()) == [heal.targets_path.name]

    (row,) = heal.audit_rows()
    assert row["tool_name"] == manager_lane.CLAIM_TOOL
    assert row["blocked_reason"] == ""
    action = json.loads(row["action"])
    assert action["operation"] == "callback_lane_claim"
    assert action["outcome"] == "auto_heal"
    assert action["reason"] == manager_lane.HEAL_OK
    assert action["actor"] == {"provider": "claude", "session_id": CALLER}
    assert action["previous"] == {"provider": "claude", "session_id": DEAD}
    assert action["new"] == {"provider": "claude", "session_id": CALLER}


def test_an_unselected_or_absent_route_counts_as_dead_and_is_claimed(heal) -> None:
    heal.write_targets(_targets(selected="", session_id=""))
    result = manager_lane.heal_dead_claude_route()
    assert result["healed"] is True
    assert result["previous_session_id"] == ""
    assert heal.probed == []  # an empty persisted session is not live; nothing to probe
    assert heal.targets()["selected_provider"] == "claude"
    assert heal.targets()["targets"]["claude"]["route"]["session_id"] == CALLER

    heal.targets_path.unlink()
    assert manager_lane.heal_dead_claude_route()["healed"] is True
    created = heal.targets()
    assert created["schema_id"] == manager_lane.TARGETS_SCHEMA_ID
    assert created["targets"]["claude"]["route"]["session_id"] == CALLER
    assert len(heal.audit_rows()) == 2


@pytest.mark.parametrize(
    "setup, reason",
    [
        ("live_other_session", manager_lane.HEAL_PERSISTED_LIVE),
        ("liveness_unreadable", manager_lane.HEAL_LIVENESS_UNKNOWN),
        ("liveness_probe_failed", manager_lane.HEAL_LIVENESS_UNKNOWN),
        ("selected_codex", manager_lane.HEAL_SELECTED_OTHER),
        ("selected_manager_chat", manager_lane.HEAL_SELECTED_OTHER),
        ("live_manager_chat", manager_lane.CLAIM_HELD_BY_MANAGER_CHAT),
        ("live_codex", manager_lane.CLAIM_HELD_BY_CODEX),
        ("already_current", manager_lane.HEAL_ROUTE_CURRENT),
        ("caller_codex", manager_lane.HEAL_NOT_CLAUDE),
        ("caller_unverified", manager_lane.HEAL_NOT_CLAUDE),
        ("corrupt_targets", manager_lane.HEAL_TARGETS_UNREADABLE),
        ("targets_not_object", manager_lane.HEAL_TARGETS_UNREADABLE),
    ],
)
def test_refusals_leave_the_file_unchanged_and_write_no_audit_row(heal, setup, reason) -> None:
    payload: Any = _targets()
    if setup == "live_other_session":
        heal.live = {DEAD}
    elif setup == "liveness_unreadable":
        heal.dead_reason = "sessions_dir_unreadable"
    elif setup == "liveness_probe_failed":
        heal.dead_reason = "probe_failed:PermissionError"
    elif setup == "selected_codex":
        payload = _targets(selected="codex")
    elif setup == "selected_manager_chat":
        payload = _targets(selected="manager_chat")
    elif setup == "live_manager_chat":
        heal.chat = {"session_id": "mc_session_one"}
    elif setup == "live_codex":
        heal.codex = dict(LIVE_CODEX)
    elif setup == "already_current":
        payload = _targets(session_id=CALLER)
    elif setup == "caller_codex":
        heal.identity = dict(LIVE_CODEX)
    elif setup == "caller_unverified":
        heal.identity = {}
    elif setup == "corrupt_targets":
        payload = "{not json"
    elif setup == "targets_not_object":
        payload = "[1, 2]"
    before = heal.write_targets(payload)

    result = manager_lane.heal_dead_claude_route()

    assert result["healed"] is False
    assert result["reason"] == reason
    assert set(result) >= {"healed", "reason", "previous_session_id", "session_id"}
    assert heal.targets_path.read_bytes() == before
    assert heal.audit_rows() == []


def test_a_write_oserror_is_reported_not_raised(heal, monkeypatch) -> None:
    before = heal.write_targets(_targets())

    def refuse(path, payload):
        raise PermissionError("locked")

    monkeypatch.setattr(task_store, "_atomic_write_json", refuse)
    result = manager_lane.heal_dead_claude_route()
    assert result == {
        "healed": False,
        "reason": manager_lane.HEAL_WRITE_FAILED,
        "previous_session_id": DEAD,
        "session_id": CALLER,
    }
    assert heal.targets_path.read_bytes() == before
    assert heal.audit_rows() == []


def test_heal_reasons_are_distinct_and_never_collide_with_claim_reasons() -> None:
    heal_reasons = [
        manager_lane.HEAL_OK,
        manager_lane.HEAL_NOT_CLAUDE,
        manager_lane.HEAL_TARGETS_UNREADABLE,
        manager_lane.HEAL_SELECTED_OTHER,
        manager_lane.HEAL_ROUTE_CURRENT,
        manager_lane.HEAL_PERSISTED_LIVE,
        manager_lane.HEAL_LIVENESS_UNKNOWN,
        manager_lane.HEAL_WRITE_FAILED,
    ]
    claim_reasons = [
        manager_lane.CLAIM_OK,
        manager_lane.CLAIM_UNVERIFIED,
        manager_lane.CLAIM_CODEX_NOT_LIVE,
        manager_lane.CLAIM_HELD_BY_MANAGER_CHAT,
        manager_lane.CLAIM_HELD_BY_CODEX,
        manager_lane.CLAIM_TARGETS_UNREADABLE,
        manager_lane.CLAIM_WRITE_FAILED,
    ]
    assert len(set(heal_reasons)) == len(heal_reasons)
    assert not set(heal_reasons) & set(claim_reasons)


# --- core.manager_bootstrap wiring --------------------------------------------------------


@pytest.fixture
def hermetic_bootstrap(heal, monkeypatch) -> Heal:
    """Serve manager_bootstrap without a SQLite store, dispatcher or off-request-path sweep."""
    monkeypatch.setattr(core, "_schedule_task_hygiene", lambda *, run_when_due: {"status": "stubbed"})
    monkeypatch.setattr(core, "_repository_binding_source", lambda: "stubbed")
    monkeypatch.setattr(core, "_bootstrap_task_health", lambda _root, _readiness: {"status": "stubbed"})
    monkeypatch.setattr(core, "_bootstrap_dispatcher", lambda _route, _provider: {"status": "stubbed"})
    monkeypatch.setattr(core, "_adopt_callbacks_on_bootstrap", lambda _route: {"status": "stubbed"})
    monkeypatch.setattr(core, "_CONTRACT_DELIVERIES", {})
    return heal


def test_the_bootstrap_tool_heals_a_dead_claude_route(hermetic_bootstrap) -> None:
    hermetic_bootstrap.write_targets(_targets())

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["ok"] is True
    assert reply["route_heal"]["healed"] is True
    assert reply["route_heal"]["previous_session_id"] == DEAD
    assert hermetic_bootstrap.targets()["targets"]["claude"]["route"]["session_id"] == CALLER
    assert len(hermetic_bootstrap.audit_rows()) == 1


def test_a_route_gate_call_never_writes_the_target_file(hermetic_bootstrap) -> None:
    before = hermetic_bootstrap.write_targets(_targets())

    reply = core.manager_bootstrap()

    assert reply["contract_delivery_reason"] == "route_gate_call"
    assert "route_heal" not in reply
    assert hermetic_bootstrap.targets_path.read_bytes() == before
    assert hermetic_bootstrap.probed == []
    assert hermetic_bootstrap.audit_rows() == []


def test_the_bootstrap_tool_leaves_a_live_claude_session_alone(hermetic_bootstrap) -> None:
    before = hermetic_bootstrap.write_targets(_targets())
    hermetic_bootstrap.live = {DEAD}

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["route_heal"]["healed"] is False
    assert reply["route_heal"]["reason"] == manager_lane.HEAL_PERSISTED_LIVE
    assert hermetic_bootstrap.targets_path.read_bytes() == before


def test_a_failing_heal_keeps_bootstrap_available(hermetic_bootstrap, monkeypatch) -> None:
    def explode() -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(manager_lane, "heal_dead_claude_route", explode)

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["ok"] is True
    assert reply["route_heal"] == {"healed": False, "reason": "route_heal_failed:RuntimeError"}
    assert "toolsearch_select" in reply
