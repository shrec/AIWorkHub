"""NF-2026-02712: an automatic reviewer blocked by infrastructure is relaunched once.

An automatically launched reviewer whose lane was unavailable (route refused,
preparation timeout, provider failed to start) used to leave its lens empty for
the manager.  The deferred owner now relaunches the same lens ONCE on the next
launchable lane -- workforce-ranked first, the target card's own adapter last --
records both attempts, and never relaunches a fallback, a manual launch or a
block that is a verdict rather than an infrastructure failure.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher as _pl
from aiworkhub import process_launcher_quality_reviewer as _qr
from aiworkhub import review_orchestrator as _ro
from aiworkhub import reviewer_reservation_recovery as _recovery

_PREP = _recovery.REVIEWER_PREPARATION_REFUSED_REASON_PREFIX
_PREP_TIMEOUT = _PREP + "quality_review_preparation_timeout:owner_build elapsed=61.0"
_LAUNCH_TIMEOUT = "quality_review_launch_timeout"
_LAUNCH_FAILED = "quality_review_launch_failed:route_unavailable"
_TARGET_CARD = {
    "task_id": "target-task-nf02712",
    "status": "review",
    "runner": "claude_sonnet-5",
    "adapter_id": "claude_cli",
    "model": "sonnet-5",
}
_FIRST_ROUTE = {"runner": "opencode", "adapter_id": "opencode_cli", "model": "glm-5"}
_RANKED_ROUTE = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet-5"}
_FIRST_TASK = "reviewer-task-nf02712"
_FALLBACK_TASK = _FIRST_TASK + _qr.LANE_FALLBACK_TASK_SUFFIX


def _lens() -> str:
    return sorted(_pl.quality_evidence.JUDGMENT_LENSES)[0]


class _SyncThread:
    """Runs the owner inline so the whole chain is deterministic."""

    def __init__(self, *, target: Any, kwargs: dict[str, Any], **_ignored: Any) -> None:
        self._target = target
        self._kwargs = kwargs

    def start(self) -> None:
        self._target(**self._kwargs)


class _Owner:
    """The manager surface the launch, the owner and the fallback touch."""

    def __init__(self, blocked_reasons: list[str | None]) -> None:
        self.repo = Path(".")
        self.events: dict[str, dict[str, Any]] = {}
        self.reserved: list[dict[str, Any]] = []
        self.owner_calls: list[dict[str, Any]] = []
        self._reasons = list(blocked_reasons)

    def _show_task(self, task_id: str) -> str:
        return "{}"

    def _live_reviewer_receipt(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def _exact_quality_review_target_refusal(self, *_args: Any) -> None:
        return None

    def _reserve_quality_reviewer_attempt(self, **kwargs: Any) -> dict[str, Any]:
        self.reserved.append(kwargs)
        request_id = f"req-{kwargs['reviewer_task_id']}"
        self.events[request_id] = {
            "request_id": request_id,
            "task_id": kwargs["reviewer_task_id"],
            "runner": kwargs["runner"],
            "adapter_id": kwargs["adapter_id"],
            "state": "starting",
        }
        return {"ok": True, "request_id": request_id, "already_reserved": False}

    def _ensure_quality_reviewer_card_bound(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def _launch_reserved_quality_reviewer(self, **kwargs: Any) -> None:
        self.owner_calls.append(kwargs)
        reason = self._reasons.pop(0) if self._reasons else None
        if reason is not None:
            self.events[kwargs["request_id"]] = {
                **self.events[kwargs["request_id"]],
                "state": "blocked",
                "blocked_reason": reason,
            }

    def _latest_by_request(self) -> dict[str, dict[str, Any]]:
        return dict(self.events)

    def _append_event(self, event: dict[str, Any]) -> None:
        self.events[event["request_id"]] = dict(event)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Patch the launcher seams; ``selected`` is the ranked lane (or an exception)."""
    state = SimpleNamespace(selected=dict(_RANKED_ROUTE), select_calls=[], card=dict(_TARGET_CARD))

    def _select(repo: Any, task_id: str, lens: str, **kwargs: Any) -> dict[str, str]:
        state.select_calls.append({"task_id": task_id, "lens": lens, **kwargs})
        if isinstance(state.selected, Exception):
            raise state.selected
        return state.selected

    monkeypatch.setattr(_pl, "threading", SimpleNamespace(Thread=_SyncThread))
    monkeypatch.setattr(_pl, "_parse_card", lambda _text, _task_id: dict(state.card))
    monkeypatch.setattr(
        _pl,
        "quality_review",
        SimpleNamespace(assess_reviewer_launch_target=lambda **_kw: {"can_launch": True}),
    )
    monkeypatch.setattr(
        _pl,
        "_launch_isolated_mod",
        SimpleNamespace(stale_reviewer_target_refusal=lambda *_a, **_kw: None),
    )
    monkeypatch.setattr(_ro, "select_reviewer_route", _select)
    monkeypatch.setattr(_ro, "fold_reviewer_runner", lambda runner: (runner, ""))
    monkeypatch.setattr(_ro, "reviewer_route_adapter_refusal", lambda _route: "")
    return state


def _launch(owner: _Owner, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "target_request_id": "target-req-nf02712",
        "target_task_id": "target-task-nf02712",
        "reviewer_task_id": _FIRST_TASK,
        "lens": _lens(),
        "model": _FIRST_ROUTE["model"],
        "runner": _FIRST_ROUTE["runner"],
        "adapter_id": _FIRST_ROUTE["adapter_id"],
        **overrides,
    }
    reply = _qr.launch_quality_reviewer(owner, **kwargs)
    assert reply["ok"] is True, reply
    return reply


def _first_event(owner: _Owner) -> dict[str, Any]:
    return owner.events[f"req-{_FIRST_TASK}"]


def test_preparation_block_relaunches_same_lens_on_ranked_lane(wired: SimpleNamespace) -> None:
    owner = _Owner([_PREP_TIMEOUT])

    _launch(owner)

    assert [row["reviewer_task_id"] for row in owner.reserved] == [_FIRST_TASK, _FALLBACK_TASK]
    fallback = owner.reserved[1]
    assert fallback["lens"] == _lens()
    assert (fallback["runner"], fallback["adapter_id"]) == ("claude_sonnet-5", "claude_cli")
    assert fallback["target_candidate_sha256"] == owner.reserved[0]["target_candidate_sha256"]
    # The ranker was told never to hand the failed lane back.
    excluded = wired.select_calls[0]
    assert excluded["excluded_adapters"] == frozenset({"opencode_cli"})
    assert (
        _FIRST_ROUTE["runner"], _FIRST_ROUTE["adapter_id"], _FIRST_ROUTE["model"]
    ) in excluded["excluded_routes"]
    # Both attempts are on the target's first reviewer row.
    record = _first_event(owner)["lane_fallback"]
    assert _first_event(owner)["state"] == "blocked"
    assert record["outcome"] == "fallback_launched"
    assert record["first_attempt"]["blocked_reason"] == _PREP_TIMEOUT[:500]
    assert record["first_attempt"]["adapter_id"] == "opencode_cli"
    assert record["fallback_attempt"]["task_id"] == _FALLBACK_TASK
    assert record["fallback_attempt"]["source"] == "workforce_ranked"


@pytest.mark.parametrize("reason", [_LAUNCH_TIMEOUT, _LAUNCH_FAILED])
def test_launch_block_relaunches_on_the_target_cards_own_adapter(
    wired: SimpleNamespace, reason: str
) -> None:
    wired.selected = RuntimeError("review_route_unavailable")
    owner = _Owner([reason])

    _launch(owner)

    assert len(owner.reserved) == 2
    assert owner.reserved[1]["adapter_id"] == "claude_cli"
    assert owner.reserved[1]["reviewer_task_id"] == _FALLBACK_TASK
    record = _first_event(owner)["lane_fallback"]
    assert record["fallback_attempt"]["source"] == "target_card_adapter"
    assert record["first_attempt"]["blocked_reason"] == reason


def test_second_infrastructure_failure_launches_no_third_and_names_both_reasons(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_PREP_TIMEOUT, _LAUNCH_TIMEOUT])

    _launch(owner)

    assert len(owner.reserved) == 2 and len(owner.owner_calls) == 2
    fallback_row = owner.events[f"req-{_FALLBACK_TASK}"]
    assert fallback_row["state"] == "blocked"
    record = fallback_row["lane_fallback"]
    assert record["outcome"] == "exhausted"
    assert record["blocked_reasons"] == [_PREP_TIMEOUT[:500], _LAUNCH_TIMEOUT]
    assert record["first_attempt"]["task_id"] == _FIRST_TASK
    assert record["fallback_attempt"]["task_id"] == _FALLBACK_TASK
    # Replaying the first owner's tail finds the spent slot in the ledger.
    again = _qr.relaunch_blocked_reviewer_on_next_lane(
        owner,
        target_card=wired.card,
        target_claim_epoch="",
        automatic=True,
        owner_kwargs=owner.owner_calls[0],
    )
    assert again is None
    assert len(owner.reserved) == 2


def test_no_launchable_lane_records_the_block_and_launches_nothing(
    wired: SimpleNamespace,
) -> None:
    wired.selected = RuntimeError("review_route_unavailable")
    wired.card = {**_TARGET_CARD, "adapter_id": "opencode_cli"}  # same adapter that failed
    owner = _Owner([_LAUNCH_TIMEOUT])

    _launch(owner)

    assert len(owner.reserved) == 1
    # The attempt keeps its single blocked row; the outcome is reported, not appended.
    assert "lane_fallback" not in _first_event(owner)
    outcome = _qr.relaunch_blocked_reviewer_on_next_lane(
        owner,
        target_card=wired.card,
        target_claim_epoch="",
        automatic=True,
        owner_kwargs=owner.owner_calls[0],
    )
    assert outcome is not None and outcome["outcome"] == "no_lane"
    assert outcome["ranker_error"] == "RuntimeError: review_route_unavailable"
    assert outcome["first_attempt"]["blocked_reason"] == _LAUNCH_TIMEOUT
    assert len(owner.reserved) == 1


@pytest.mark.parametrize(
    "reason",
    [
        _PREP + "quality_review_target_invalid:boom",
        _PREP + "lens_packet:packet_invalid",
        "quality_review_launch_failed:provider_refusal",
        "quality_review_launch_failed:policy_disabled",
        "quality_review_launch_failed:manager_cancelled",
        "reviewer_cancelled_by_manager",
        "reviewer_findings_blocking",
        "",
    ],
)
def test_non_infrastructure_block_is_never_relaunched(
    wired: SimpleNamespace, reason: str
) -> None:
    owner = _Owner([reason])

    _launch(owner)

    assert len(owner.reserved) == 1 and len(owner.owner_calls) == 1
    assert "lane_fallback" not in _first_event(owner)
    assert wired.select_calls == []


@pytest.mark.parametrize(
    "overrides",
    [{"refuse_live_lens": True}, {"hedge_incumbent_request_id": "req-incumbent"}],
)
def test_manual_and_hedge_launches_are_never_relaunched(
    wired: SimpleNamespace, overrides: dict[str, Any]
) -> None:
    owner = _Owner([_LAUNCH_TIMEOUT])

    _launch(owner, **overrides)

    assert len(owner.reserved) == 1
    assert "lane_fallback" not in _first_event(owner)


def test_unblocked_attempt_is_left_alone(wired: SimpleNamespace) -> None:
    owner = _Owner([None])  # the owner committed a provider: the row stays starting

    _launch(owner)

    assert len(owner.reserved) == 1
    assert _first_event(owner)["state"] == "starting"


def test_unreadable_ledger_fails_closed(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Owner([_LAUNCH_TIMEOUT])

    def _boom() -> dict[str, Any]:
        raise OSError("ledger unreadable")

    monkeypatch.setattr(owner, "_latest_by_request", _boom)

    _launch(owner)  # the wrapper swallows the fault: the blocked attempt stands

    assert len(owner.reserved) == 1


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (_PREP_TIMEOUT, True),
        ("quality_review_preparation_timeout:capacity_wait", True),
        (_LAUNCH_TIMEOUT, True),
        (_LAUNCH_FAILED, True),
        (_PREP + "quality_review_target_invalid:x", False),
        ("quality_review_launch_failed:provider_refusal_policy", False),
        ("reservation_owner_dead", False),
        ("", False),
        (None, False),
    ],
)
def test_infrastructure_reason_classification(reason: Any, expected: bool) -> None:
    assert _qr.lane_fallback_infrastructure_reason(reason) is expected


@pytest.mark.parametrize(
    "detail",
    [
        "",
        "   ",
        "something_new",
        "non_ok_receipt",
    ],
)
def test_empty_or_unknown_launch_failure_detail_is_not_infrastructure(detail: str) -> None:
    # ALLOWLIST: an empty or unrecognised detail fails closed (no relaunch).
    assert _qr.lane_fallback_infrastructure_reason(
        "quality_review_launch_failed:" + detail
    ) is False


@pytest.mark.parametrize(
    "detail",
    [
        "[WinError 2] The system cannot find the file specified: executable not found",
        "[Errno 2] No such file or directory: 'opencode'",
        "spawn failed: opencode",
        "provider_start_timeout",
        "read timed out",
        "ConnectionResetError: connection aborted",
        "route_unavailable",
        "adapter opencode_cli unavailable",
        "provider exited before commit (rc=1)",
        "provider_exited_before_spawn_commit",
    ],
)
def test_allowlisted_lane_fault_detail_is_infrastructure(detail: str) -> None:
    assert _qr.lane_fallback_infrastructure_reason(
        "quality_review_launch_failed:" + detail
    ) is True


@pytest.mark.parametrize(
    "detail",
    ["route_blocked:opencode_cli", "review route unlaunchable: opencode/glm-5"],
)
def test_blocked_or_unlaunchable_route_is_infrastructure(detail: str) -> None:
    # The NF-2026-02712 incident itself: the route blocked.
    assert _qr.lane_fallback_infrastructure_reason(
        "quality_review_launch_failed:" + detail
    ) is True


@pytest.mark.parametrize(
    "detail",
    [
        "auth_required",
        "deepseek_credential_missing:helper_unavailable",
        "policy_disabled",
        "reviewer_findings_blocking",
        "stale_target_candidate",
        "superseded_by_newer_candidate",
        "manager_cancelled",
        "quality_review_target_invalid",
        "not_review_ready",
    ],
)
def test_auth_policy_and_verdict_details_are_not_infrastructure(detail: str) -> None:
    assert _qr.lane_fallback_infrastructure_reason(
        "quality_review_launch_failed:" + detail
    ) is False


def test_raising_ranker_still_yields_card_adapter_and_records_ranker_error(
    wired: SimpleNamespace,
) -> None:
    wired.selected = RuntimeError("workforce_catalog_unreadable")
    owner = _Owner([_LAUNCH_TIMEOUT])

    _launch(owner)

    assert len(owner.reserved) == 2
    assert owner.reserved[1]["adapter_id"] == "claude_cli"
    record = _first_event(owner)["lane_fallback"]
    expected = "RuntimeError: workforce_catalog_unreadable"
    assert record["fallback_attempt"]["source"] == "target_card_adapter"
    assert record["fallback_attempt"]["ranker_error"] == expected
    assert record["ranker_error"] == expected
