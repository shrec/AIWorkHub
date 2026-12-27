"""NF-2026-03273: the wake-path notice rides a reply when it is news, not on every reply.

Locks, per verified route (repository, provider, origin):

* the first reply with a missing wake path carries ``mailbox_notice``; the next
  ten replies with the same counts do not;
* a changed ``waiting_callbacks`` / ``waiting_cards`` is carried by the next
  reply, a changed ``oldest_waiting_at`` alone is not;
* with a waiting callback the notice returns after five minutes of the fake
  clock; with zero waiting callbacks it never does;
* two routes and two repositories do not silence each other;
* after the wake path was healthy the next missing one is announced at once;
* worker, dashboard, non-dict and ``ok: False`` replies stay unchanged.

Run: python -m pytest -q tests/test_mailbox_notice_once_nf03273.py
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import core, manager_mailbox, server_ext2  # noqa: E402

_KEY = server_ext2.MAILBOX_NOTICE_KEY
_RESEND = 300.0


def _route(index: int = 1) -> dict:
    return {"provider": "claude", "session_id": str(uuid.UUID(int=index)), "window_id": "w"}


class _World:
    """A fake clock and a fake store: per origin ``(callbacks, cards, oldest)`` or ``None`` (healthy)."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.root = Path("repo_a")
        self.route = _route(1)
        self.state: dict[str, tuple[int, int, str] | None] = {}

    def set(self, callbacks: int, cards: int, oldest: str = "2026-01-01T00:00:00Z", origin: int = 1) -> None:
        self.state[str(uuid.UUID(int=origin))] = (callbacks, cards, oldest)

    def healthy(self, origin: int = 1) -> None:
        self.state[str(uuid.UUID(int=origin))] = None

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def reply(self) -> dict:
        return server_ext2.with_mailbox_notice({"ok": True}, manager_profile=True)

    def sent(self) -> bool:
        return _KEY in self.reply()


@pytest.fixture
def world(tmp_path, monkeypatch):
    fake = _World()
    fake.root = tmp_path / "repo_a"

    def store(_root, route, _state):
        entry = fake.state.get(route.origin)
        if entry is None:
            return True, None
        return True, {
            "waiting_callbacks": entry[0],
            "waiting_cards": entry[1],
            "oldest_waiting_at": entry[2],
            "next": "call aiworkhub_manager_callback_wait",
        }

    monkeypatch.setattr(manager_mailbox, "_notice_clock", lambda: fake.now)
    monkeypatch.setattr(manager_mailbox, "_subscription", lambda *_a: {"delivery_mode": "passive", "reason": "x"})
    monkeypatch.setattr(manager_mailbox, "_notice_from_store", store)
    monkeypatch.setattr(core, "repo_root", lambda: fake.root)
    monkeypatch.setattr(
        manager_mailbox, "resolve_mailbox_route", lambda: manager_mailbox.mailbox_route_from(fake.route)
    )
    manager_mailbox.clear_mailbox_notice_cache()
    yield fake
    manager_mailbox.clear_mailbox_notice_cache()


def test_the_first_reply_carries_the_notice_and_the_next_ten_do_not(world):
    world.set(2, 1)

    first = world.reply()
    assert first[_KEY]["waiting_callbacks"] == 2 and first["ok"] is True

    for _ in range(10):
        assert world.reply() == {"ok": True}


def test_a_changed_count_is_carried_by_the_next_reply(world):
    world.set(2, 1)
    assert world.sent()
    assert not world.sent()

    world.advance(31)  # past the store cache, well inside the resend window
    world.set(3, 1)
    assert world.reply()[_KEY]["waiting_callbacks"] == 3
    assert not world.sent()

    world.advance(31)
    world.set(3, 2)
    assert world.reply()[_KEY]["waiting_cards"] == 2
    assert not world.sent()


def test_a_changed_oldest_waiting_at_alone_is_not_a_change(world):
    world.set(2, 1, "2026-01-01T00:00:00Z")
    assert world.sent()

    world.advance(31)
    world.set(2, 1, "2026-01-01T00:10:00Z")
    assert not world.sent()


def test_a_waiting_callback_repeats_the_notice_after_five_minutes(world):
    world.set(2, 1)
    assert world.sent()

    world.advance(_RESEND - 1)
    assert not world.sent()

    world.advance(1)
    assert world.sent()  # five minutes since it was sent
    assert not world.sent()  # and the window restarts from that send

    world.advance(_RESEND)
    assert world.sent()


def test_zero_waiting_callbacks_never_repeat_the_notice(world):
    world.set(0, 3)
    assert world.sent()

    for _ in range(5):
        world.advance(_RESEND * 4)
        assert not world.sent()


def test_two_routes_do_not_silence_each_other(world):
    world.set(1, 1, origin=1)
    world.set(1, 1, origin=2)
    assert world.sent()

    world.route = _route(2)
    assert world.sent()
    assert not world.sent()

    world.route = _route(1)
    assert not world.sent()


def test_two_repositories_do_not_silence_each_other(world, tmp_path):
    world.set(1, 1)
    assert world.sent()
    assert not world.sent()

    world.root = tmp_path / "repo_b"
    assert world.sent()
    assert not world.sent()

    world.root = tmp_path / "repo_a"
    assert not world.sent()


def test_the_next_missing_wake_path_after_a_healthy_one_is_announced_at_once(world):
    world.set(1, 1)
    assert world.sent()
    assert not world.sent()

    world.advance(31)
    world.healthy()
    assert not world.sent()  # healthy: nothing to say, and the route is forgotten

    world.advance(31)
    world.set(1, 1)  # the very same counts, a minute later, far inside the resend window
    assert world.sent()


def test_worker_dashboard_non_dict_and_failed_replies_stay_unchanged(world):
    world.set(2, 1)
    failed = {"ok": False, "error": "write_gate_closed"}
    worker = {"ok": True}

    assert server_ext2.with_mailbox_notice(failed, manager_profile=True) is failed
    assert server_ext2.with_mailbox_notice(worker, manager_profile=False) is worker
    for other in (["a"], "text", None):
        assert server_ext2.with_mailbox_notice(other, manager_profile=True) is other

    # none of those consumed the one notice this route is owed
    assert world.sent()


def test_mailbox_notice_itself_keeps_returning_the_current_state(world):
    world.set(2, 1)
    assert world.sent()

    notice = manager_mailbox.mailbox_notice(world.root, world.route)
    assert notice is not None and notice["waiting_callbacks"] == 2


def test_clear_mailbox_notice_cache_forgets_what_was_sent(world):
    world.set(2, 1)
    assert world.sent()
    assert not world.sent()

    manager_mailbox.clear_mailbox_notice_cache()
    assert not manager_mailbox._NOTICE_SENT
    assert world.sent()


def test_the_sent_map_is_bounded_like_the_notice_cache(world):
    limit = manager_mailbox.MAX_MAILBOX_NOTICE_CACHE_ENTRIES
    for index in range(1, limit + 6):
        world.set(1, 1, origin=index)
        world.route = _route(index)
        assert world.sent()

    assert len(manager_mailbox._NOTICE_SENT) == limit
