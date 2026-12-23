"""NF-2026-03039: an operational auto-retry survives a transient session-refresh launch refusal.

Right after a window reload the launch of an already-retried card was refused
with ``claude_auth.RUNTIME_AUTH_FAILURE_REASON``; the reconciler used to block
the card on the spot, spending the only retry.  That reason is transient, so the
card now stays pending for a later pass, bounded so a truly broken login still
ends blocked with the reason.  Every other launch error keeps blocking at once.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from aiworkhub import claude_auth, task_reconciler, task_store

try:  # tests/ is on sys.path (rootdir-relative) or a package, depending on collection mode
    import test_operational_auto_relaunch_nf01926 as base
except ImportError:  # pragma: no cover
    from tests import test_operational_auto_relaunch_nf01926 as base  # type: ignore[no-redef]

repo = base.repo  # the shared fixture: one definition, reused here

REASON = claude_auth.RUNTIME_AUTH_FAILURE_REASON


class _RefusingMgr(base._Mgr):
    """Refuses the first ``refusals`` launches with ``reason`` (``None`` = forever), then launches."""

    def __init__(self, repo_root: Path, *, reason: str = REASON, refusals: int | None = 1) -> None:
        super().__init__(repo_root)
        self.reason = reason
        self.refusals = refusals

    def launch(self, **kwargs: Any) -> dict[str, Any]:
        if self.refusals is None or len(self.launches) < self.refusals:
            self.launches.append(kwargs)
            return {"ok": False, "blocked_reason": self.reason}
        return super().launch(**kwargs)


def _states(repo_root: Path, task_id: str) -> list[str]:
    return [e["state"] for e in base._events(repo_root, task_id, task_reconciler.OPERATIONAL_RETRY_EVENT)]


def test_session_refresh_refusal_does_not_block_and_a_later_pass_launches(repo: Path) -> None:
    base._block(repo, task_id="TASK_AR_A", request_id="req-ar-a")
    mgr = _RefusingMgr(repo, refusals=1)

    first = base._scan(mgr)

    assert first["by_state"] == {"launch_deferred": 1}
    assert first["errors"] == []
    card = base._card(repo, "TASK_AR_A")
    assert task_store.canonical_status(card) == "pending"
    assert card["worker_status"] == "unclaimed"
    assert len(base._events(repo, "TASK_AR_A", "retry_terminal")) == 1

    second = base._scan(mgr)

    assert second["relaunched"] == 1
    assert len(mgr.launches) == 2
    assert _states(repo, "TASK_AR_A") == ["launch_deferred", "relaunched"]
    # The resumed launch spent no second retry.
    assert len(base._events(repo, "TASK_AR_A", "retry_terminal")) == 1
    # Once launched the episode is over: a further pass does nothing for it.
    third = base._scan(mgr)
    assert len(mgr.launches) == 2 and third["relaunched"] == 0


def test_persistent_refusal_ends_blocked_with_the_reason_after_the_bound(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_reconciler, "OPERATIONAL_LAUNCH_DEFER_BOUND", 3)
    base._block(repo, task_id="TASK_AR_B", request_id="req-ar-b")
    mgr = _RefusingMgr(repo, refusals=None)

    assert base._scan(mgr)["by_state"] == {"launch_deferred": 1}
    assert base._scan(mgr)["by_state"] == {"launch_deferred": 1}
    last = base._scan(mgr)

    assert last["by_state"] == {"launch_failed": 1}
    assert last["results"][0]["reblock"] == "reblocked"
    assert len(mgr.launches) == 3
    card = base._card(repo, "TASK_AR_B")
    assert task_store.canonical_status(card) == "blocked"
    assert card["terminal_substatus"] == "launch_failed"
    assert REASON in str(card["blocker_reason"])
    assert _states(repo, "TASK_AR_B") == ["launch_deferred", "launch_deferred", "launch_failed"]


def test_an_elapsed_window_ends_blocked_even_below_the_count_bound(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_reconciler, "OPERATIONAL_LAUNCH_DEFER_WINDOW_SECONDS", -1)
    base._block(repo, task_id="TASK_AR_W", request_id="req-ar-w")
    mgr = _RefusingMgr(repo, refusals=None)

    assert base._scan(mgr)["by_state"] == {"launch_deferred": 1}
    assert base._scan(mgr)["by_state"] == {"launch_failed": 1}

    card = base._card(repo, "TASK_AR_W")
    assert task_store.canonical_status(card) == "blocked"
    assert REASON in str(card["blocker_reason"])


def test_an_unrelated_launch_refusal_still_blocks_at_once(repo: Path) -> None:
    base._block(repo, task_id="TASK_AR_U", request_id="req-ar-u")
    mgr = _RefusingMgr(repo, reason="some_other_launch_refusal", refusals=None)

    result = base._scan(mgr)

    assert result["by_state"] == {"launch_failed": 1}
    assert result["results"][0]["reblock"] == "reblocked"
    assert len(mgr.launches) == 1
    card = base._card(repo, "TASK_AR_U")
    assert task_store.canonical_status(card) == "blocked"
    assert card["terminal_substatus"] == "launch_failed"
    assert _states(repo, "TASK_AR_U") == ["launch_failed"]
    assert len(base._scan(mgr)["results"]) <= 1  # nothing keeps it pending for a resume
