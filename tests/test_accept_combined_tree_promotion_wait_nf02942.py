"""NF-2026-02942: the accept combined-tree step waits for a live promotion.

Two detached accepts started close together used to fail the second with
``worktree_seed_refused_promotion_in_flight`` while the first was promoting.
The combined-tree path now waits (bounded by the accept promotion lock wait
budget) for live markers to clear; a marker that never clears, or an unknown
owner, still refuses. The worker seed callers still refuse at once.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import gate_tree_commit as gtc  # noqa: E402
from aiworkhub import server  # noqa: E402
from aiworkhub import worker_workspace as ws  # noqa: E402

HEAD = "a" * 40
MARKER = "marker-1"
POLL_SECONDS = 0.02


class _Clock:
    """Deterministic stand-in for ``gtc.time``: sleeping advances a fake clock.

    The wait loop is asserted on bounded work (how many polls it made), never on
    elapsed wall-clock time.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.on_sleep: Callable[[int], None] | None = None

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(len(self.sleeps))


class _Env:
    def __init__(self, repo: Path, directory: Path, clock: _Clock) -> None:
        self.repo = repo
        self.directory = directory
        self.clock = clock
        self.verdicts: dict[str, str] = {}
        self.builds = 0
        self.cleaned = 0
        self.source = SimpleNamespace(repo=repo)

    def set_marker(self, verdict: str) -> None:
        (self.directory / MARKER).write_text("{}", encoding="utf-8")
        self.verdicts[MARKER] = verdict

    def clear_marker(self) -> None:
        self.verdicts.pop(MARKER, None)
        (self.directory / MARKER).unlink(missing_ok=True)

    def clear_marker_on_sleep(self, nth: int) -> None:
        """Clear the marker once the wait loop has slept ``nth`` times."""

        def _hook(count: int) -> None:
            if count == nth:
                self.clear_marker()

        self.clock.on_sleep = _hook

    def run(self) -> Any:
        return gtc.restart_on_head_move(self.source, {}, ["a.txt"])


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:
    directory = tmp_path / "inflight"
    directory.mkdir()
    clock = _Clock()
    state = _Env(tmp_path / "repo", directory, clock)
    monkeypatch.setattr(ws, "_promotion_inflight_dir", lambda _repo: directory)
    monkeypatch.setattr(
        ws, "_promotion_marker_verdict", lambda marker: state.verdicts.get(marker.name, "dead")
    )
    monkeypatch.setattr(gtc, "canonical_head", lambda _repo: HEAD)
    monkeypatch.setattr(gtc, "PROMOTION_WAIT_POLL_SECONDS", POLL_SECONDS)
    monkeypatch.setattr(gtc, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 5.0)

    def _build(_source: Any, _card: Any, _paths: Any, *, head_before: str) -> Any:
        state.builds += 1
        return SimpleNamespace(path=tmp_path / "w", home=tmp_path / "h"), {"head": head_before}

    def _cleanup(_repo: Path, _path: Path, _home: Path) -> None:
        state.cleaned += 1

    monkeypatch.setattr(ws, "create_combined_validation_workspace", _build)
    monkeypatch.setattr(ws, "cleanup_workspace", _cleanup)
    return state


def test_a_live_marker_that_clears_after_a_delay_is_waited_for(env: _Env) -> None:
    env.set_marker("live")
    env.clear_marker_on_sleep(3)

    combined, evidence = env.run()

    assert env.clock.sleeps == [POLL_SECONDS] * 3  # polled until the marker cleared
    assert evidence == {"head": HEAD}
    assert env.builds == 1 and env.cleaned == 0
    assert combined is not None


def test_a_marker_that_never_clears_refuses_after_the_bounded_wait(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "ACCEPT_LOCK_WAIT_SECONDS", 0.2)
    env.set_marker("live")

    with pytest.raises(ws.WorkspaceError) as caught:
        env.run()

    assert str(caught.value).startswith(gtc.PROMOTION_IN_FLIGHT_PREFIX)
    assert "owner_unknown" not in str(caught.value)
    assert env.clock.sleeps  # it waited
    assert sum(env.clock.sleeps) == pytest.approx(0.2)  # and no longer than the budget
    assert env.builds == 0


def test_an_unknown_owner_refuses_at_once_without_waiting(env: _Env) -> None:
    env.set_marker("unknown")

    with pytest.raises(ws.WorkspaceError) as caught:
        env.run()

    assert env.clock.sleeps == []
    assert "owner_unknown" in str(caught.value)
    assert env.builds == 0


def test_a_promotion_that_starts_during_the_build_is_waited_for(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = ws.create_combined_validation_workspace

    def _build_then_mark(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        if env.builds == 1:
            env.set_marker("live")
            env.clear_marker_on_sleep(2)
        return result

    monkeypatch.setattr(ws, "create_combined_validation_workspace", _build_then_mark)

    _combined, evidence = env.run()

    assert env.clock.sleeps == [POLL_SECONDS] * 2
    assert evidence == {"head": HEAD}
    assert env.builds == 2 and env.cleaned == 1


def test_the_worker_seed_guard_still_refuses_at_once(env: _Env) -> None:
    env.set_marker("live")

    with pytest.raises(ws.WorkspaceError) as caught:
        ws._refuse_if_promotion_in_flight(env.repo)

    assert env.clock.sleeps == []
    assert str(caught.value).startswith(gtc.PROMOTION_IN_FLIGHT_PREFIX)
