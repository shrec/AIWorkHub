"""NF-2026-03256: an infrastructure reviewer START failure relaunches under its own id.

A reviewer card whose launch ended ``launch_failed`` with
``quality_review_source_graph_authority_unverified:<detail>`` (raised before any
provider process exists) says nothing about the reviewer or the candidate, yet it
ended the review until a manager started a new reviewer by hand.  The one
existing same-id relaunch (``reviewer_launch_refusal``) now also accepts the
transient infrastructure codes of ``dependency_autolaunch``, bounded at two
relaunches counted from durable ``retry_terminal`` events, and the review
orchestrator re-arms such an attempt instead of retiring it.
"""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path
from typing import Any

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _path in (_SRC, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import pytest  # noqa: E402

import test_review_orchestrator as base  # noqa: E402
from aiworkhub import (  # noqa: E402
    claude_auth,
    core,
    dependency_autolaunch,
    review_orchestrator,
    reviewer_launch_refusal as rlr,
)

_CODE = "quality_review_source_graph_authority_unverified"
_REASON = _CODE + ":worker tool refused: index not ready"
_RUNNER = "claude_opus-5"
_REVIEWER = "quality-review-NF-2026-03256-r1"
_SENTINEL = "nf03256_past_the_refusal"


def _card(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": _REVIEWER,
        "runner": _RUNNER,
        "topic": "quality_review",
        "status": "blocked",
        "worker_status": "launch_failed",
        "terminal_substatus": "launch_failed",
        "blocker_reason": _REASON,
        "launch_request_id": "req-1",
        "claimed_by": _RUNNER,
    }
    card.update(overrides)
    return card


def _used(monkeypatch: pytest.MonkeyPatch, used: Any) -> None:
    """Serve the durable relaunch history: an int, or an exception to raise."""

    def count(_task_id: str) -> int:
        if isinstance(used, BaseException):
            raise used
        return used

    monkeypatch.setattr(rlr, "infra_relaunch_count", count)


# -- the one shared vocabulary ------------------------------------------------


def test_infra_codes_are_read_from_the_dependency_autolaunch_set() -> None:
    codes = rlr.reviewer_infra_launch_codes()
    assert _CODE in codes
    assert "quality_review_source_graph_prewarm_failed" in codes
    assert codes <= dependency_autolaunch.TRANSIENT_DENIAL_REASONS


@pytest.mark.parametrize(
    ("reason", "code"),
    [(_REASON, _CODE), (_CODE, _CODE), (" a:b:c ", "a"), ("", "")],
)
def test_the_code_is_the_text_before_the_first_colon(reason: str, code: str) -> None:
    assert rlr.launch_reason_code(reason) == code


# -- the predicate ------------------------------------------------------------


@pytest.mark.parametrize("used", [0, 1])
def test_infra_launch_failed_reviewer_is_relaunchable_below_the_bound(
    monkeypatch: pytest.MonkeyPatch, used: int
) -> None:
    _used(monkeypatch, used)
    assert rlr.reviewer_auth_relaunch_refusal(_card()) == ""
    assert rlr.reviewer_infra_relaunch_allowed(_card())


def test_the_third_infrastructure_failure_is_refused_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, rlr.INFRA_RELAUNCH_MAX)
    refusal = rlr.reviewer_auth_relaunch_refusal(_card())
    assert refusal.startswith(rlr.INFRA_RELAUNCH_EXHAUSTED)
    assert not rlr.reviewer_infra_relaunch_allowed(_card())


def test_an_unreadable_history_refuses_instead_of_permitting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, OSError("disk gone"))
    assert (
        rlr.reviewer_auth_relaunch_refusal(_card())
        == rlr.INFRA_RELAUNCH_COUNT_UNAVAILABLE
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"blocker_reason": "provider_rate_limited"},
        {"blocker_reason": "quality_review_packet_lens_scope_mismatch:a,b"},
        {"blocker_reason": "x" + _CODE},
        {"blocker_reason": ""},
        {"worker_status": "worker_failed", "terminal_substatus": "worker_failed"},
        {"topic": "needfix_conversion"},
        {"claimed_by": "someone_else"},
    ],
)
def test_everything_else_keeps_its_named_refusal(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    _used(monkeypatch, 0)
    assert rlr.reviewer_auth_relaunch_refusal(_card(**overrides)) != ""
    assert not rlr.reviewer_infra_relaunch_allowed(_card(**overrides))


def test_the_auth_class_is_unchanged_and_not_counted_against_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, rlr.INFRA_RELAUNCH_MAX)
    for reason in sorted(claude_auth.TYPED_AUTH_FAILURE_REASONS):
        assert rlr.reviewer_auth_relaunch_refusal(_card(blocker_reason=reason)) == ""
        assert not rlr.reviewer_infra_relaunch_allowed(_card(blocker_reason=reason))


def test_claim_start_allows_the_infra_card_until_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = _card()
    monkeypatch.setattr(core, "_live_card", lambda _t: (card, None))
    _used(monkeypatch, 0)
    verdict = core._check_card_scoped_write_authority(
        ["claim-start", _REVIEWER], _RUNNER, "quality_review"
    )
    assert verdict == {
        "allowed": True, "reason": rlr.REVIEWER_AUTH_RELAUNCH_ALLOWED_REASON,
    }
    _used(monkeypatch, rlr.INFRA_RELAUNCH_MAX)
    assert core._check_card_scoped_write_authority(
        ["claim-start", _REVIEWER], _RUNNER, "quality_review"
    ) == {"allowed": False, "reason": "card_scoped_claim_start_ineligible:blocked"}


# -- the durable count --------------------------------------------------------


def test_the_count_is_read_from_retry_terminal_events_of_this_reason_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads = [
        {"reason": rlr.REVIEWER_INFRA_RELAUNCH_REASON_PREFIX + _CODE},
        {"reason": rlr.REVIEWER_AUTH_RELAUNCH_REASON_PREFIX + "claude_x"},
        {"reason": "manager-authorized exact reviewer attempt recovery"},
        {"reason": rlr.REVIEWER_INFRA_RELAUNCH_REASON_PREFIX + _CODE},
        {},
    ]
    monkeypatch.setattr(core, "retry_terminal_event_payloads", lambda _t: payloads)
    assert rlr.infra_relaunch_count(_REVIEWER) == 2
    assert rlr.infra_relaunch_bound_refusal(_REVIEWER).startswith(
        rlr.INFRA_RELAUNCH_EXHAUSTED
    )


# -- the same-id requeue ------------------------------------------------------


def _route(card: Any, requeued: list[str]) -> str:
    def requeue(task_id: str) -> dict[str, Any]:
        requeued.append(task_id)
        return {"ok": True}

    return rlr.auth_relaunch_requeue_refusal(
        {"ok": False, "stderr": f"task_already_exists:{_REVIEWER}"},
        reviewer_task_id=_REVIEWER,
        read_card=lambda _t: card,
        read_errors=(LookupError,),
        ineligible=rlr.reviewer_auth_relaunch_refusal,
        requeue=requeue,
    )


def test_the_launcher_requeues_an_infra_card_below_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, 1)
    requeued: list[str] = []
    assert _route(_card(), requeued) == "" and requeued == [_REVIEWER]


def test_the_launcher_names_the_exhausted_bound_and_requeues_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, rlr.INFRA_RELAUNCH_MAX)
    requeued: list[str] = []
    refusal = _route(_card(), requeued)
    assert refusal.startswith(
        rlr.INFRA_RELAUNCH_REFUSED_PREFIX + rlr.INFRA_RELAUNCH_EXHAUSTED
    )
    assert requeued == []


def test_the_launcher_leaves_an_unrelated_ineligible_card_to_its_own_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _used(monkeypatch, 0)
    requeued: list[str] = []
    assert _route(_card(blocker_reason="provider_rate_limited"), requeued) == ""
    assert requeued == []


def test_the_relaunch_requeues_through_retry_terminal_with_the_infra_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(core, "_live_card", lambda _t: (_card(), None))
    monkeypatch.setattr(
        core, "retry_terminal_task",
        lambda *a, **k: calls.append((a, k)) or {"ok": True},
    )
    _used(monkeypatch, 0)
    assert rlr.relaunch_auth_failed_reviewer_card(_REVIEWER) == {"ok": True}
    (args, kwargs), = calls
    assert args == (_REVIEWER, "req-1", "launch_failed")
    assert kwargs["reason"] == rlr.REVIEWER_INFRA_RELAUNCH_REASON_PREFIX + _REASON
    assert kwargs["topic"] == "quality_review" and kwargs.get("automatic") is not True


def test_the_relaunch_reaches_the_write_gate_through_the_real_retry_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer-card retry refusal exempts the infra reason prefix too."""

    gate: list[str] = []
    monkeypatch.setattr(core, "_live_card", lambda _t: (_card(), None))
    monkeypatch.setattr(core, "_verified_manager_actor", lambda: "manager")
    monkeypatch.setattr(
        core, "_canonical_write_gate",
        lambda *a, **k: gate.append("gate") or {"ok": False, "stderr": _SENTINEL},
    )
    _used(monkeypatch, 0)
    reply = rlr.relaunch_auth_failed_reviewer_card(_REVIEWER)
    assert reply["stderr"] == _SENTINEL and gate == ["gate"]


def test_the_exhausted_relaunch_never_reaches_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_live_card", lambda _t: (_card(), None))
    monkeypatch.setattr(
        core, "retry_terminal_task", lambda *a, **k: pytest.fail("must not requeue")
    )
    _used(monkeypatch, rlr.INFRA_RELAUNCH_MAX)
    reply = rlr.relaunch_auth_failed_reviewer_card(_REVIEWER)
    assert reply["ok"] is False and rlr.INFRA_RELAUNCH_EXHAUSTED in str(reply)


# -- the review orchestrator --------------------------------------------------


def _seed(tmp_path: Path, name: str) -> tuple[Any, Any, Any, str, str]:
    manager = base._FailoverManager(tmp_path)
    driver = review_orchestrator.ReviewOrchestrator(
        manager, db_path=tmp_path / f"{name}.sqlite",
        route_selector=lambda *_args: dict(base.FIRST_ROUTE),
    )
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=base.NOW,
        **base._one_lens_plan(),
    )
    task = driver._reviewer_task_id(chain.chain_identity, "correctness")
    driver.route_selector = base._two_route_selector(task)
    assert driver.drain(max_actions=1, now=base.NOW).completed == 1
    return manager, driver, chain, task, manager.requests_by_task[task]


def _failed(
    task: str, request: str, *, state: str = "launch_failed",
    reason: str = _REASON, **extra: Any,
) -> dict[str, Any]:
    card = _card(
        task_id=task, worker_status=state, terminal_substatus=state,
        blocker_reason=reason, runner=base.FIRST_ROUTE["runner"],
        claimed_by=base.FIRST_ROUTE["runner"],
    )
    return {
        "ok": True, "request_id": request, "task_id": task, "state": state,
        **base.FIRST_ROUTE, "task_card": card, **extra,
    }


def test_an_infra_start_failure_is_relaunched_under_the_same_card_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _used(monkeypatch, 0)
    manager, driver, chain, task, request = _seed(tmp_path, "infra")
    manager.status_results[request] = _failed(task, request)

    first_pass = driver.drain(max_actions=1, now=base.NOW)

    (attempt,) = driver._route_attempts(chain.chain_id, "correctness")
    assert attempt["state"] != "retired", (first_pass, attempt)
    assert attempt["reviewer_task_id"] == task

    manager.status_results.pop(request)
    passes = []
    for step in range(1, 16):
        passes.append(driver.drain(max_actions=1, now=base.NOW + timedelta(minutes=step)))
        if [c["reviewer_task_id"] for c in manager.launches].count(task) >= 2:
            break

    # The SAME reviewer card id was launched again: no successor, no manager.
    (attempt,) = driver._route_attempts(chain.chain_id, "correctness")
    launched = [call["reviewer_task_id"] for call in manager.launches]
    assert launched.count(task) >= 2, (
        len(passes), attempt["state"], attempt["failure_reason"],
        [(p.attempted, p.completed, p.failed, p.pending) for p in passes],
    )
    assert attempt["state"] == "launched" and attempt["reviewer_task_id"] == task


@pytest.mark.parametrize(
    "used", [rlr.INFRA_RELAUNCH_MAX, OSError("history unreadable")]
)
def test_an_exhausted_or_unreadable_bound_retires_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, used: Any
) -> None:
    _used(monkeypatch, used)
    manager, driver, chain, task, request = _seed(tmp_path, "exhausted")
    manager.status_results[request] = _failed(task, request)

    driver.drain(max_actions=1, now=base.NOW)

    first = driver._route_attempts(chain.chain_id, "correctness")[0]
    assert first["state"] == "retired" and first["reviewer_task_id"] == task


def test_a_launch_class_denial_still_fails_over_to_the_next_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _used(monkeypatch, 0)
    manager, driver, chain, task, request = _seed(tmp_path, "denied")
    manager.status_results[request] = _failed(
        task, request,
        latest_event={"error": "AppContainer spawn denied: [WinError 5]"},
    )

    driver.drain(max_actions=1, now=base.NOW)

    first = driver._route_attempts(chain.chain_id, "correctness")[0]
    assert first["state"] == "retired"
    assert review_orchestrator.reviewer_launch_refusal.launch_class_retirement(
        first["failure_reason"]
    )


def test_a_reviewer_that_ran_and_failed_is_never_relaunched_by_this_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _used(monkeypatch, 0)
    manager, driver, chain, task, request = _seed(tmp_path, "ran")
    manager.status_results[request] = _failed(task, request, state="worker_failed")

    driver.drain(max_actions=1, now=base.NOW)

    first = driver._route_attempts(chain.chain_id, "correctness")[0]
    assert first["state"] == "retired"
