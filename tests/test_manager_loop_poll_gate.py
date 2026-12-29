from __future__ import annotations

import sys
import types
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import pytest  # noqa: E402

from aiworkhub import server  # noqa: E402

REFUSED = {"ok": False, "error": "verified_manager_identity_required"}
LAUNCH_CLOSED = {"ok": False, "error": "launch_gate_closed"}


class _Gate:
    """Counting fake of core.manager_bootstrap; ``verified`` picks the next reply."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls = 0
        self.verified = True

    def __call__(self) -> dict:
        self.calls += 1
        if not self.verified:
            return {"role": "worker_or_unverified_client", "manager_route": {}, "repo": str(self.repo)}
        return {"role": "manager", "manager_route": {"thread_id": "sess-1"}, "repo": str(self.repo)}


@pytest.fixture
def gate(monkeypatch, tmp_path):
    repo = tmp_path / "repo_a"
    repo.mkdir()
    fake = _Gate(repo)
    clock = types.SimpleNamespace(now=0.0)
    monkeypatch.setattr(server.core, "manager_bootstrap", fake)
    monkeypatch.setattr(server.core, "repo_root", lambda: repo)
    monkeypatch.setattr(server, "time", types.SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(server, "_loop_gate_entry", None)
    monkeypatch.delenv("AIWORKHUB_ALLOW_LAUNCH", raising=False)
    for name in ("status", "events", "close", "stop"):
        monkeypatch.setattr(
            server.manager_loop_service, name, lambda *args, _n=name, **kwargs: {"ok": True, "tool": _n}
        )
    return types.SimpleNamespace(fake=fake, clock=clock, repo=repo, monkeypatch=monkeypatch)


def test_two_polls_inside_the_window_verify_once(gate) -> None:
    assert server.aiworkhub_manager_loop_status()["tool"] == "status"
    gate.clock.now = 4.0
    assert server.aiworkhub_manager_loop_events("sess-1")["tool"] == "events"
    gate.clock.now = 9.9
    assert server.aiworkhub_manager_loop_status()["tool"] == "status"
    assert gate.fake.calls == 1


def test_a_poll_after_the_window_verifies_again(gate) -> None:
    server.aiworkhub_manager_loop_status()
    gate.clock.now = 10.0  # at exactly 10 s the kept result is no longer reused
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 2


def test_a_refusal_is_never_reused_and_clears_the_kept_result(gate) -> None:
    gate.fake.verified = False
    assert server.aiworkhub_manager_loop_status() == REFUSED
    assert server.aiworkhub_manager_loop_status() == REFUSED
    assert gate.fake.calls == 2
    gate.fake.verified = True
    assert server.aiworkhub_manager_loop_status()["tool"] == "status"
    assert gate.fake.calls == 3
    gate.fake.verified = False
    gate.clock.now = 10.0  # the kept result has expired, so this poll verifies and is refused
    assert server.aiworkhub_manager_loop_events("sess-1") == REFUSED
    assert gate.fake.calls == 4
    gate.fake.verified = True
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 5  # the refusal cleared the kept verified result


def test_a_changed_repository_root_verifies_again(gate) -> None:
    server.aiworkhub_manager_loop_status()
    other = gate.repo.parent / "repo_b"
    other.mkdir()
    gate.monkeypatch.setattr(server.core, "repo_root", lambda: other)
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 2


def test_a_changed_route_environment_verifies_again(gate) -> None:
    server.aiworkhub_manager_loop_status()
    gate.monkeypatch.setenv("AIWORKHUB_MANAGER_SEAT_TOKEN", "a" * 64)
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 2


def test_a_replaced_bootstrap_function_verifies_again(gate) -> None:
    server.aiworkhub_manager_loop_status()
    other = _Gate(gate.repo)
    gate.monkeypatch.setattr(server.core, "manager_bootstrap", other)
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 1
    assert other.calls == 1


def test_close_stop_and_launch_calls_each_verify_themselves(gate) -> None:
    server.aiworkhub_manager_loop_status()
    assert server.aiworkhub_manager_loop_close()["tool"] == "close"
    assert gate.fake.calls == 2
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 3
    assert server.aiworkhub_manager_loop_stop()["tool"] == "stop"
    assert gate.fake.calls == 4
    # A send or rotate reaches the same gate with launching=True; the launch gate is closed here,
    # so the call stops after its own verification and never touches the service.
    assert server._manager_loop_repo_root(launching=True) == (None, LAUNCH_CLOSED)
    assert gate.fake.calls == 5
    server.aiworkhub_manager_loop_status()
    assert gate.fake.calls == 6
