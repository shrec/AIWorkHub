"""NF-2026-02855: the lane fallback avoids auth-failed lanes and retries auth once.

The NF-2026-02712 fallback must never pick a lane whose provider recently failed
authentication (read from the process ledger the launcher already holds), and a
fallback reviewer that itself ends ``worker_failed`` with ``provider_auth`` is
relaunched exactly once on the target card's own adapter (``<task>-lanefb2``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher as _pl
from aiworkhub import process_launcher_quality_reviewer as _qr
from aiworkhub import review_orchestrator as _ro

_LAUNCH_TIMEOUT = "quality_review_launch_timeout"
_TARGET_CARD = {
    "task_id": "target-task-nf02855",
    "status": "review",
    "runner": "claude_sonnet-5",
    "adapter_id": "claude_cli",
    "model": "sonnet-5",
}
_FIRST_ROUTE = {"runner": "opencode", "adapter_id": "opencode_cli", "model": "glm-5"}
_KIMI_ROUTE = {"runner": "kimi", "adapter_id": "kimi_cli", "model": "k2"}
_CARD_ROUTE = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet-5"}
_FIRST_TASK = "reviewer-task-nf02855"
_FALLBACK_TASK = _FIRST_TASK + _qr.LANE_FALLBACK_TASK_SUFFIX
_RETRY_TASK = _FALLBACK_TASK + "2"
_AUTH_FAILED = {"state": "worker_failed", "failure_class": "provider_auth"}
_BLOCKED = {"state": "blocked", "blocked_reason": _LAUNCH_TIMEOUT}


def _lens() -> str:
    return sorted(_pl.quality_evidence.JUDGMENT_LENSES)[0]


def _stamp(age_seconds: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat()


class _SyncThread:
    def __init__(self, *, target: Any, kwargs: dict[str, Any], **_ignored: Any) -> None:
        self._target = target
        self._kwargs = kwargs

    def start(self) -> None:
        self._target(**self._kwargs)


class _Owner:
    """The manager surface the launch, the owner and the fallback touch."""

    def __init__(self, outcomes: list[dict[str, Any] | None]) -> None:
        self.repo = Path(".")
        self.events: dict[str, dict[str, Any]] = {}
        self.reserved: list[dict[str, Any]] = []
        self.owner_calls: list[dict[str, Any]] = []
        self._outcomes = list(outcomes)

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
            "model": kwargs.get("model"),
            "state": "starting",
            "timestamp": _stamp(),
            "timeout_seconds": kwargs.get("timeout_seconds"),
            "quality_review_attempt": {
                "target_request_id": kwargs["target_request_id"],
                "target_task_id": kwargs["target_task_id"],
                "lens": kwargs["lens"],
            },
        }
        return {"ok": True, "request_id": request_id, "already_reserved": False}

    def _ensure_quality_reviewer_card_bound(self, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    def _launch_reserved_quality_reviewer(self, **kwargs: Any) -> None:
        self.owner_calls.append(kwargs)
        outcome = self._outcomes.pop(0) if self._outcomes else None
        if outcome is not None:
            self.events[kwargs["request_id"]] = {**self.events[kwargs["request_id"]], **outcome}

    def _latest_by_request(self) -> dict[str, dict[str, Any]]:
        return dict(self.events)

    def _append_event(self, event: dict[str, Any]) -> None:
        self.events[event["request_id"]] = dict(event)

    def seed_auth_failure(self, adapter_id: str, *, age_seconds: float = 0.0, **extra: Any) -> None:
        """A past worker of ``adapter_id`` that ended on a provider auth failure."""
        self.events["req-past-" + adapter_id] = {
            "request_id": "req-past-" + adapter_id,
            "task_id": "past-" + adapter_id,
            "runner": adapter_id.removesuffix("_cli"),
            "adapter_id": adapter_id,
            "timestamp": _stamp(age_seconds),
            **_AUTH_FAILED,
            **extra,
        }


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(selected=dict(_KIMI_ROUTE), select_calls=[], card=dict(_TARGET_CARD))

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


def _launch(owner: _Owner) -> None:
    reply = _qr.launch_quality_reviewer(
        owner,
        target_request_id="target-req-nf02855",
        target_task_id="target-task-nf02855",
        reviewer_task_id=_FIRST_TASK,
        lens=_lens(),
        model=_FIRST_ROUTE["model"],
        runner=_FIRST_ROUTE["runner"],
        adapter_id=_FIRST_ROUTE["adapter_id"],
    )
    assert reply["ok"] is True, reply


def _reserved_ids(owner: _Owner) -> list[str]:
    return [row["reviewer_task_id"] for row in owner.reserved]


# --- the lane veto -------------------------------------------------------------


def test_ranked_lane_with_a_recent_auth_failure_is_skipped_for_the_card_adapter(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_BLOCKED])
    owner.seed_auth_failure("kimi_cli")  # the ranker's pick authenticated badly a minute ago

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]
    assert owner.reserved[1]["adapter_id"] == "claude_cli"
    # The ranker was also told not to hand the auth-failed adapter back.
    assert wired.select_calls[0]["excluded_adapters"] == frozenset({"opencode_cli", "kimi_cli"})
    record = owner.events[f"req-{_FIRST_TASK}"]["lane_fallback"]
    assert record["fallback_attempt"]["source"] == "target_card_adapter"


def test_no_lane_is_launched_when_every_candidate_recently_failed_authentication(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_BLOCKED])
    owner.seed_auth_failure("kimi_cli")
    owner.seed_auth_failure("claude_cli")

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK]
    assert "lane_fallback" not in owner.events[f"req-{_FIRST_TASK}"]
    assert len(owner.owner_calls) == 1


def test_credential_class_and_error_code_rows_also_veto_the_lane(wired: SimpleNamespace) -> None:
    owner = _Owner([_BLOCKED])
    owner.seed_auth_failure("kimi_cli", failure_class="credential")
    owner.seed_auth_failure("claude_cli", failure_class="", provider_error={"error_code": "authentication_failed"})

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK]


@pytest.mark.parametrize(
    "extra",
    [
        {"age_seconds": _qr.LANE_AUTH_FAILURE_WINDOW_SECONDS + 600},  # outside the window
        {"failure_class": "transient"},  # not an authentication failure
        {"state": "launch_failed"},  # not a worker failure
    ],
)
def test_old_or_non_auth_failures_do_not_veto_the_lane(
    wired: SimpleNamespace, extra: dict[str, Any]
) -> None:
    owner = _Owner([_BLOCKED])
    owner.seed_auth_failure("kimi_cli", **extra)

    _launch(owner)

    assert owner.reserved[1]["adapter_id"] == "kimi_cli"


def test_auth_failure_row_with_an_unreadable_time_counts_as_recent(wired: SimpleNamespace) -> None:
    owner = _Owner([_BLOCKED])
    owner.seed_auth_failure("kimi_cli")
    owner.events["req-past-kimi_cli"]["timestamp"] = "not-a-time"

    _launch(owner)

    assert owner.reserved[1]["adapter_id"] == "claude_cli"


def test_unreadable_ledger_leaves_the_blocked_attempt_as_recorded(
    wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Owner([_BLOCKED])
    calls = {"n": 0}
    real = owner._latest_by_request

    def _flaky() -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] > 1:  # the owner's own read works; the lane scan does not
            raise OSError("ledger unreadable")
        return real()

    monkeypatch.setattr(owner, "_latest_by_request", _flaky)

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK]
    assert owner.events[f"req-{_FIRST_TASK}"]["state"] == "blocked"


# --- the bounded auth relaunch -------------------------------------------------


def test_auth_failed_fallback_is_relaunched_once_on_the_cards_adapter(
    wired: SimpleNamespace,
) -> None:
    # first reviewer blocks, its fallback (kimi) fails auth, the relaunch fails auth too
    owner = _Owner([_BLOCKED, _AUTH_FAILED, _AUTH_FAILED])

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK, _RETRY_TASK]
    assert owner.reserved[1]["adapter_id"] == "kimi_cli"
    retry = owner.reserved[2]
    assert (retry["runner"], retry["adapter_id"]) == ("claude_sonnet-5", "claude_cli")
    assert retry["lens"] == _lens()
    record = owner.events[f"req-{_FALLBACK_TASK}"]["lane_fallback"]
    assert record["outcome"] == "auth_retry_launched"
    assert record["auth_retry_attempt"]["task_id"] == _RETRY_TASK
    assert record["first_attempt"]["task_id"] == _FIRST_TASK
    # Replaying either owner tail finds the spent slot: never a second, never a third.
    for call in (owner.owner_calls[1], owner.owner_calls[2]):
        again = _qr.relaunch_blocked_reviewer_on_next_lane(
            owner,
            target_card=wired.card,
            target_claim_epoch="",
            automatic=True,
            owner_kwargs=call,
        )
        assert again is None
    assert len(owner.reserved) == 3


def test_a_task_id_already_carrying_the_retry_suffix_is_never_relaunched(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_BLOCKED, _AUTH_FAILED, _BLOCKED])  # the relaunch itself blocks on infra

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK, _RETRY_TASK]
    assert len(owner.owner_calls) == 3


def test_non_auth_fallback_worker_failure_is_not_relaunched(wired: SimpleNamespace) -> None:
    owner = _Owner([_BLOCKED, {"state": "worker_failed", "failure_class": "transient"}])

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]


def test_auth_failed_first_reviewer_is_not_a_fallback_and_is_not_relaunched(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_AUTH_FAILED])

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK]


def test_auth_relaunch_requires_a_recorded_first_attempt_and_an_automatic_launch(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_BLOCKED, _AUTH_FAILED, None])
    _launch(owner)
    owner.reserved.clear()
    del owner.events[f"req-{_RETRY_TASK}"]
    call = owner.owner_calls[1]
    kwargs = {"target_card": wired.card, "target_claim_epoch": "", "owner_kwargs": call}

    assert _qr.relaunch_blocked_reviewer_on_next_lane(owner, automatic=False, **kwargs) is None
    # Without the first attempt's lane record the fallback is not provably ours.
    del owner.events[f"req-{_FIRST_TASK}"]["lane_fallback"]
    owner.events[f"req-{_FALLBACK_TASK}"].pop("lane_fallback", None)
    assert _qr.relaunch_blocked_reviewer_on_next_lane(owner, automatic=True, **kwargs) is None
    assert owner.reserved == []


def test_auth_relaunch_on_the_same_adapter_that_failed_is_not_attempted(
    wired: SimpleNamespace,
) -> None:
    wired.selected = dict(_CARD_ROUTE)  # ranked and card lanes coincide ...
    wired.card = {**_TARGET_CARD, "adapter_id": "claude_cli"}
    owner = _Owner([{**_BLOCKED}, _AUTH_FAILED])

    _launch(owner)

    # ... so the fallback ran on the card's adapter, whose auth failure is not retried there.
    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"state": "worker_failed", "failure_class": "provider_auth"}, True),
        ({"state": "worker_failed", "failure_class": "credential"}, True),
        ({"state": "worker_failed", "provider_error": {"failure_class": "credential"}}, True),
        ({"state": "worker_failed", "provider_error": {"error_code": "authentication_failed"}}, True),
        ({"state": "worker_failed", "failure_class": "transient"}, False),
        ({"state": "worker_failed"}, False),
        ({"state": "blocked", "failure_class": "provider_auth"}, False),
        (None, False),
    ],
)
def test_provider_auth_failure_classification(row: Any, expected: bool) -> None:
    assert _qr.lane_provider_auth_failure(row) is expected


def test_auth_relaunch_never_lands_on_a_card_adapter_that_recently_failed_auth(
    wired: SimpleNamespace,
) -> None:
    owner = _Owner([_BLOCKED, _AUTH_FAILED])
    owner.seed_auth_failure("claude_cli")  # the card's own adapter authenticated badly a minute ago

    _launch(owner)

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]
    assert owner.reserved[1]["adapter_id"] == "kimi_cli"


def test_retry_task_id_is_built_from_the_defined_suffix_constants() -> None:
    assert _qr.LANE_FALLBACK_AUTH_RETRY_TASK_SUFFIX.startswith(_qr.LANE_FALLBACK_TASK_SUFFIX)
    assert _RETRY_TASK == _FIRST_TASK + _qr.LANE_FALLBACK_AUTH_RETRY_TASK_SUFFIX


# --- the relaunch through the periodic review-ready recovery pass ---------------

_TARGET_REQUEST = "target-req-nf02855"
_IDENTITY = {
    "target_task_id": _TARGET_CARD["task_id"],
    "target_request_id": _TARGET_REQUEST,
    "claim_epoch": "",
    "packet_sha256": "a" * 64,
    "candidate_sha256": "b" * 64,
}


class _RecoveryOwner(_Owner):
    """The launch surface plus what ``recover_review_ready_targets`` reads."""

    def __init__(self, outcomes: list[dict[str, Any] | None]) -> None:
        super().__init__(outcomes)
        self.review_card = {
            **_TARGET_CARD,
            "topic": "code",
            "worker_status": "review",
            "terminal_substatus": "review_ready",
            "terminal_review": {"evidence": {
                "request_identity": {"request_id": _TARGET_REQUEST},
                "changed_path_hashes": {"src/a.py": "c" * 64},
            }},
        }

    def status(self, request_id: str) -> dict[str, Any]:
        assert request_id == _TARGET_REQUEST
        return {"ok": True, "state": "review_ready", "task_card": self.review_card}

    def existing_lens_reviewer(self, **_kwargs: Any) -> None:
        return None  # a failed reviewer holds no lens


@pytest.fixture
def recovery(wired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    owner = _RecoveryOwner([_BLOCKED, {"state": "running"}, None])
    registered: list[Any] = []
    monkeypatch.setattr(_ro.task_store, "list_review_queue_cards", lambda *_a, **_k: [owner.review_card])
    monkeypatch.setattr(_ro.task_store, "manager_ready_marker", lambda _card: None)
    monkeypatch.setattr(_ro.task_store, "get_task", lambda *_a, **_k: None)
    monkeypatch.setattr(_ro.review_lifecycle, "_chain_identity", lambda **kw: dict(kw))
    monkeypatch.setattr(_ro, "resolve_target_identity", lambda _status: {
        "identity": dict(_IDENTITY),
        "conflict": "",
        "identity_source": "terminal_review_evidence",
        "workspace_identity": "",
    })
    monkeypatch.setattr(_ro, "candidate_registration", lambda **_kw: {
        "candidate_sha256": _IDENTITY["candidate_sha256"],
        "required_reviewer_lenses": [_lens()],
    })
    monkeypatch.setattr(
        _ro, "register_candidate",
        lambda _manager, **kw: registered.append(kw) or SimpleNamespace(
            chain_id=1, chain_identity_sha256="", chain_identity={},
            actions=(SimpleNamespace(action_type="launch", lens=_lens(), action_id=1),),
        ),
    )

    def _run() -> dict[str, Any]:
        return _ro.recover_review_ready_targets(owner, db_path=tmp_path / "lifecycle.db")

    return SimpleNamespace(owner=owner, registered=registered, run=_run)


def test_recovery_pass_relaunches_an_auth_dead_fallback_once_on_the_cards_adapter(
    recovery: SimpleNamespace,
) -> None:
    owner = recovery.owner
    _launch(owner)  # the owner returns at provider commit: the fallback is still running
    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]
    assert owner.events[f"req-{_FALLBACK_TASK}"]["state"] == "running"

    # The recovery pass of a still-running fallback launches nothing in its place.
    recovery.registered.clear()
    owner.events[f"req-{_FALLBACK_TASK}"].update(_AUTH_FAILED)  # ... then it dies of provider_auth

    first = recovery.run()

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK, _RETRY_TASK]
    retry = owner.reserved[2]
    assert (retry["runner"], retry["adapter_id"]) == ("claude_sonnet-5", "claude_cli")
    assert retry["lens"] == _lens()
    assert first["review_recovery_ensured"] == 1
    assert first["review_recovery_reasons"] == {"auth_retry_launched": 1}
    assert recovery.registered == []  # the relaunch stood in for the ordinary ensure
    record = owner.events[f"req-{_FALLBACK_TASK}"]["lane_fallback"]
    assert record["outcome"] == "auth_retry_launched"
    assert record["auth_retry_attempt"]["task_id"] == _RETRY_TASK

    recovery.run()

    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK, _RETRY_TASK]  # never a second


def test_recovery_pass_does_not_relaunch_a_fallback_that_is_still_running(
    recovery: SimpleNamespace,
) -> None:
    _launch(recovery.owner)

    recovery.run()

    assert _reserved_ids(recovery.owner) == [_FIRST_TASK, _FALLBACK_TASK]


def test_recovery_pass_never_relaunches_a_non_auth_or_unrecorded_fallback(
    recovery: SimpleNamespace,
) -> None:
    owner = recovery.owner
    _launch(owner)
    owner.events[f"req-{_FALLBACK_TASK}"].update({"state": "worker_failed", "failure_class": "transient"})
    recovery.run()
    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]

    # An auth-dead -lanefb row with no recorded first attempt is not provably automatic.
    owner.events[f"req-{_FALLBACK_TASK}"].update(_AUTH_FAILED)
    del owner.events[f"req-{_FIRST_TASK}"]["lane_fallback"]
    recovery.run()
    assert _reserved_ids(owner) == [_FIRST_TASK, _FALLBACK_TASK]


def test_recovery_pass_fails_closed_on_an_unreadable_ledger(
    recovery: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = recovery.owner
    _launch(owner)
    owner.events[f"req-{_FALLBACK_TASK}"].update(_AUTH_FAILED)

    def _unreadable() -> dict[str, Any]:
        raise OSError("ledger unreadable")

    monkeypatch.setattr(owner, "_latest_by_request", _unreadable)

    result = recovery.run()

    assert len(owner.reserved) == 2
    assert result["review_recovery_reasons"].get("auth_retry_launched") is None


def test_recovery_pass_never_repeats_a_refused_auth_relaunch(
    recovery: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = recovery.owner
    _launch(owner)
    owner.events[f"req-{_FALLBACK_TASK}"].update(_AUTH_FAILED)
    attempts: list[str] = []

    def _refused(_manager: Any, **kwargs: Any) -> dict[str, Any]:
        attempts.append(kwargs["reviewer_task_id"])
        return {"ok": False, "error": "launch_refused_for_test"}

    monkeypatch.setattr(_qr, "launch_quality_reviewer", _refused)

    recovery.run()
    recovery.run()

    assert attempts.count(_RETRY_TASK) == 1  # the refusal spent the one slot
    record = owner.events[f"req-{_FALLBACK_TASK}"]["lane_fallback"]
    assert record["outcome"] == "auth_retry_launch_refused"
