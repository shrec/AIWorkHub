"""NF-2026-00974: the FIRST reviewer lane choice skips recently auth-failed lanes.

The fallback hop already consults ``recent_provider_auth_failed_lanes``; the
orchestrator's own route selection must too, so a reviewer is never launched on a
lane that just returned 401 / a credential failure while another lane exists.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher_quality_reviewer as _qr
from aiworkhub import review_orchestrator as _ro

_LENS = "correctness"
_LANE_X = {"runner": "glm_5.3", "adapter_id": "glm_cli", "model": "5.3"}
_LANE_Y = {"runner": "kimi", "adapter_id": "kimi_cli", "model": "k2"}


def _stamp(age_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()


def _failure_row(adapter: str, *, age_seconds: float = 0.0, **extra: Any) -> dict[str, Any]:
    return {
        "request_id": "req-past-" + adapter,
        "task_id": "past-" + adapter,
        "runner": adapter.removesuffix("_cli"),
        "adapter_id": adapter,
        "timestamp": _stamp(age_seconds),
        "state": "worker_failed",
        "failure_class": "credential",
        **extra,
    }


def _orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    lanes: list[dict[str, str]],
    rows: list[dict[str, Any]],
) -> tuple[Any, list[frozenset[str]]]:
    """An orchestrator whose ranker serves ``lanes`` in order, honouring exclusions."""
    seen: list[frozenset[str]] = []

    def _ranker(_repo: Any, _task_id: str, lens: str, **kwargs: Any) -> dict[str, str]:
        excluded = frozenset(kwargs.get("excluded_adapters") or ())
        seen.append(excluded)
        for lane in lanes:
            if lane["adapter_id"] not in excluded:
                return dict(lane)
        raise _ro.ReviewRouteUnavailable(lens, [{**lane, "skip": "excluded_adapter"} for lane in lanes])

    monkeypatch.setattr(_ro, "select_reviewer_route", _ranker)
    monkeypatch.setattr(_ro, "reviewer_route_adapter_refusal", lambda _route: "")
    orchestrator = object.__new__(_ro.ReviewOrchestrator)
    orchestrator.db_path = tmp_path / "side.sqlite"  # absent: no route is proven
    orchestrator.manager = SimpleNamespace(
        repo=tmp_path,
        _latest_by_request=lambda: {row["request_id"]: row for row in rows},
    )
    orchestrator.route_selector = _ranker
    orchestrator._candidate_profile = lambda _target: None
    return orchestrator, seen


def _first_route(orchestrator: Any) -> dict[str, Any]:
    return orchestrator._select_successor_route("reviewer-nf00974", _LENS, [])


def test_first_attempt_skips_a_lane_with_a_recent_credential_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orchestrator, seen = _orchestrator(
        monkeypatch, tmp_path, [_LANE_X, _LANE_Y], [_failure_row("glm_cli")]
    )

    route = _first_route(orchestrator)

    assert route["adapter_id"] == "kimi_cli"
    assert "glm_cli" in seen[0]


def test_first_attempt_keeps_the_auth_failed_lane_when_it_is_the_only_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orchestrator, seen = _orchestrator(
        monkeypatch, tmp_path, [_LANE_X], [_failure_row("glm_cli")]
    )

    route = _first_route(orchestrator)

    assert route["adapter_id"] == "glm_cli"  # today's behaviour, not a refusal
    assert "glm_cli" in seen[0] and "glm_cli" not in seen[-1]


def test_a_failure_older_than_the_window_does_not_exclude_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    old = _failure_row("glm_cli", age_seconds=_qr.LANE_AUTH_FAILURE_WINDOW_SECONDS + 600)
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], [old])

    route = _first_route(orchestrator)

    assert route["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_a_non_auth_worker_failure_does_not_exclude_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    row = _failure_row("glm_cli", failure_class="transient")
    orchestrator, _seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], [row])

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"


def test_an_unreadable_ledger_selects_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orchestrator, _seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], [])

    def _unreadable() -> dict[str, Any]:
        raise OSError("ledger unreadable")

    orchestrator.manager._latest_by_request = _unreadable

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"


# NF-2026-01171: a lane that has only ever failed on this host is skipped too.
def _dead_rows(adapter: str, count: int, **extra: Any) -> list[dict[str, Any]]:
    """``count`` distinct non-auth worker failures of one adapter (one request each)."""
    return [
        _failure_row(
            adapter,
            request_id=f"req-dead-{adapter}-{index}",
            failure_class="unknown",
            **extra,
        )
        for index in range(count)
    ]


def test_three_non_auth_failures_and_no_success_skip_the_lane_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES)
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    route = _first_route(orchestrator)

    assert route["adapter_id"] == "kimi_cli"
    assert "glm_cli" in seen[0]


def test_two_non_auth_failures_keep_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES - 1)
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_a_success_row_keeps_a_lane_with_many_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES + 2)
    rows.append(
        _failure_row("glm_cli", request_id="req-ok", state="review_ready", failure_class="")
    )
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_failures_older_than_the_dead_window_keep_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows(
        "glm_cli", _qr.LANE_DEAD_MIN_FAILURES,
        age_seconds=_qr.LANE_DEAD_WINDOW_SECONDS + 600,
    )
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_one_recent_failure_among_old_ones_still_kills_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows(
        "glm_cli", _qr.LANE_DEAD_MIN_FAILURES - 1,
        age_seconds=_qr.LANE_DEAD_WINDOW_SECONDS + 600,
    )
    rows.append(_failure_row("glm_cli", request_id="req-new", failure_class="unknown"))
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "kimi_cli"
    assert "glm_cli" in seen[0]


def test_rate_limited_rows_neither_fail_nor_kill_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES + 1, refusal_kind="rate_limited")
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_cancelled_rows_neither_fail_nor_kill_the_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES + 1, state="cancelled")
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    assert _first_route(orchestrator)["adapter_id"] == "glm_cli"
    assert "glm_cli" not in seen[0]


def test_a_dead_lane_is_still_chosen_when_it_is_the_only_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES)
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X], rows)

    route = _first_route(orchestrator)

    assert route["adapter_id"] == "glm_cli"  # unrestricted second selection
    assert "glm_cli" in seen[0] and "glm_cli" not in seen[-1]


def test_the_fallback_hop_skips_a_dead_lane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rows = _dead_rows("glm_cli", _qr.LANE_DEAD_MIN_FAILURES)
    orchestrator, seen = _orchestrator(monkeypatch, tmp_path, [_LANE_X, _LANE_Y], rows)

    lane = _qr._next_launchable_lane(
        orchestrator.manager, {}, ("claude", "claude_cli", "x"), "reviewer-nf01171", _LENS
    )

    assert lane is not None and lane["adapter_id"] == "kimi_cli"
    assert "glm_cli" in seen[0]
