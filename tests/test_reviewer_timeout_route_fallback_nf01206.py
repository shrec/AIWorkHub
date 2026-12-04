"""A required-lens reviewer that times out is relaunched ONCE on another model (NF-2026-01206).

Hosted-project report (0.13.29): an Opus reviewer stalls on timeout and the
manager launches a Sonnet reviewer by hand.

MEASURED (before the fix). ``reviewer_recovery_dispatch`` on a reviewer whose
state is ``timed_out`` -- or whose card's ``terminal_failure.failure_class`` is a
provider/stall timeout -- went ``reviewer_terminal_disposition`` ->
``failure_disposition_from_substatus`` -> ``CAUSE_TIMEOUT`` (or
``provider_runtime_unclassified``) -> ``manager_judgment_unknown``. That action
is NOT ``route_retry``: it is a member of ``ROUTE_HOLD_ACTIONS``, so the
attempt-retire path stamped ``:hold=manager_judgment_unknown`` and every later
pass refused the successor with ``review_route_hold:manager_judgment_unknown``.

FIX (reviewer path only). A reviewer timeout that nothing stronger placed takes
``route_retry`` inside the one ``MAX_DISTINCT_ROUTE_RETRIES`` budget. The
successor excludes the failed route AND its model, never takes a route the
ranker set aside for the risk/quality floor (so no haiku for a high-risk
candidate), and records ``route_fallback.reason == "provider_timeout"`` with the
failed route identity. A second timeout keeps today's disposition exactly. The
implementation-worker classification of ``timed_out`` is untouched.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import review_orchestrator, terminal_failure_classification  # noqa: E402
import pytest  # noqa: E402


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)
# The timed-out Opus route, and a second route serving the SAME model on
# another adapter: excluding only the exact failed identity would pick it.
_OPUS = {"runner": "copilot_claude-opus-5", "adapter_id": "vscode_lm", "model": "claude-opus-5"}
_OPUS_ELSEWHERE = {
    "runner": "claude_opus-5", "adapter_id": "claude_cli", "model": "claude-opus-5",
}
_SONNET = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet-5"}
# The canonical workforce row pins haiku to risk tiers low/medium only.
_HAIKU = {"runner": "claude_haiku", "adapter_id": "claude_cli", "model": "haiku"}
# Why the ranker sets haiku aside for a high-risk reviewer task.
_RISK_EXCLUSION = ("risk_exceeds_worker_limit",)
_CATALOG = {"schema_id": "aiworkhub.workforce_catalog.v1", "workers": [{"worker_id": "gpt-5.5"}]}
_TARGET_CARD = {
    "task_id": "TARGET",
    "request_id": "target-request",
    "claim_epoch": "1",
    "packet_sha256": "a" * 64,
    "candidate_sha256": "b" * 64,
    "workspace_identity": "workspace-candidate-a",
    "evidence": {"source_graph_partition_readiness": {"target": True}},
}


class _Manager:
    """ProcessManager-shaped fake: one request per reviewer task, scripted statuses."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.launches: list[dict] = []
        self.accepts: list[tuple[str, str]] = []
        self.statuses: dict[str, dict] = {}
        self.requests_by_task: dict[str, str] = {}
        self.events: list[dict] = []

    def launch_quality_reviewer(self, **kwargs):
        self.launches.append(dict(kwargs))
        task_id = kwargs["reviewer_task_id"]
        request_id = self.requests_by_task.setdefault(
            task_id, f"review-request-{len(self.requests_by_task) + 1}"
        )
        return {"ok": True, "request_id": request_id, "task_id": task_id, "state": "starting"}

    def status(self, request_id):
        if request_id == "target-request":
            return {"ok": True, "state": "review_ready", "task_card": dict(_TARGET_CARD)}
        return {
            "request_id": request_id,
            **self.statuses.get(request_id, {"ok": True, "state": "starting"}),
        }

    def accept_review(self, request_id, task_id, **kwargs):
        self.accepts.append((request_id, task_id))
        return {"ok": True, "request_id": request_id, "task_id": task_id}

    def _append_event(self, event):
        self.events.append(event)


@pytest.fixture(autouse=True)
def _fresh_routing_cache():
    review_orchestrator.reset_routing_catalog_cache()
    yield
    review_orchestrator.reset_routing_catalog_cache()


def _driver(monkeypatch, tmp_path: Path, ranked: list[tuple[dict, tuple[str, ...]]]):
    """A real orchestrator over a fake manager; ``ranked`` is best first.

    Each entry is ``(route, exclusion_reasons)``; a non-empty reason tuple is a
    route the ranker EXCLUDED, exactly the shape ``workforce_catalog.rank_task``
    returns for a worker below the task's risk floor.
    """
    monkeypatch.setattr(
        review_orchestrator.task_store,
        "storage_readiness",
        lambda _repo: SimpleNamespace(
            ready=True, reason="ready", repo_id="repo-test",
            canonical_db=str(tmp_path / "queue.sqlite"),
        ),
    )
    eligible = [route for route, reasons in ranked if not reasons]
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "rank_task",
        lambda *_args, **_kwargs: {
            "launch_contract": dict(eligible[0]),
            "candidates": [
                {
                    **route,
                    "execution_runner": route["runner"],
                    "excluded": bool(reasons),
                    "exclusion_reasons": list(reasons),
                }
                for route, reasons in ranked
            ],
        },
    )
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "build_routing_catalog",
        lambda _repo: dict(_CATALOG),
    )
    manager = _Manager(tmp_path)
    driver = review_orchestrator.ReviewOrchestrator(manager, db_path=tmp_path / "review.sqlite")
    chain = driver.ensure_chain(
        target_task_id="TARGET", target_request_id="target-request", claim_epoch=1,
        packet_sha256="a" * 64, candidate_sha256="b" * 64, now=NOW,
    )
    return manager, driver, chain


def _correctness(chain, action_type: str):
    return next(
        action for action in chain.actions
        if action.lens == "correctness" and action.action_type == action_type
    )


def _timed_out_status(attempt: dict | None = None, **overrides) -> dict:
    """A reviewer process that ended ``timed_out`` without submitting."""
    attempt = attempt or {
        "reviewer_request_id": "review-request", "reviewer_task_id": "QUALITY_REVIEW",
        **_OPUS,
    }
    status = {
        "ok": True,
        "state": "timed_out",
        "request_id": attempt["reviewer_request_id"],
        "task_id": attempt["reviewer_task_id"],
        "runner": attempt["runner"],
        "adapter_id": attempt["adapter_id"],
        "model": attempt["model"],
        "latest_event": {"failure_kind": "timed_out"},
        "task_card": {"terminal_substatus": "timed_out", "worker_status": "timed_out"},
    }
    status.update(overrides)
    return status


def _stall_failure_status(failure_class: str = "provider_timeout") -> dict:
    """A ``blocked`` reviewer whose card's terminal_failure names a timeout class."""
    return {
        "ok": True,
        "state": "blocked",
        "request_id": "review-request",
        "task_id": "QUALITY_REVIEW",
        **_OPUS,
        "task_card": {
            "terminal_substatus": "worker_failed",
            "worker_status": "worker_failed",
            "terminal_failure": {"failure_class": failure_class},
        },
    }


def _route_fallback(driver, chain_id: int, attempt_index: int) -> dict | None:
    with closing(sqlite3.connect(str(driver.db_path))) as conn:
        try:
            row = conn.execute(
                "SELECT fallback_json FROM review_orchestrator_route_fallbacks "
                "WHERE chain_id=? AND lens=? AND attempt_index=?",
                (int(chain_id), "correctness", int(attempt_index)),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    return json.loads(row[0]) if row else None


def _first_attempt_times_out(monkeypatch, tmp_path: Path, ranked):
    manager, driver, chain = _driver(monkeypatch, tmp_path, ranked)
    assert driver.drain(max_actions=1, now=NOW).completed == 1
    (first,) = driver._route_attempts(chain.chain_id, "correctness")
    assert (first["runner"], first["adapter_id"], first["model"]) == (
        _OPUS["runner"], _OPUS["adapter_id"], _OPUS["model"]
    )
    manager.statuses[first["reviewer_request_id"]] = _timed_out_status(first)
    return manager, driver, chain


# -- step 1: the measured dispatch ------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        _timed_out_status(),
        _stall_failure_status("provider_timeout"),
        _stall_failure_status("stall_timeout"),
        _stall_failure_status("no_terminal_event"),
    ],
    ids=["timed_out", "provider_timeout", "stall_timeout", "no_terminal_event"],
)
def test_a_first_reviewer_timeout_is_one_distinct_route_retry(status: dict) -> None:
    assert review_orchestrator.mechanical_reviewer_failure_reason(status)

    dispatch = review_orchestrator.reviewer_recovery_dispatch(status, attempts_made=1)

    assert dispatch["action"] == terminal_failure_classification.ACTION_ROUTE_RETRY
    assert dispatch["relaunch_distinct_route"] is True
    assert dispatch["route_hold"] is False
    assert terminal_failure_classification.reviewer_route_timeout(dispatch["disposition"])
    # Never a same-route successor: the timed-out model must not run again.
    assert review_orchestrator.reviewer_same_route_retry_allowed(
        dispatch["disposition"], attempts_made=1,
    ) is False


def test_a_second_reviewer_timeout_keeps_todays_disposition_exactly() -> None:
    status = _timed_out_status()
    today = terminal_failure_classification.failure_disposition_from_substatus(
        terminal_substatus="timed_out",
    )

    dispatch = review_orchestrator.reviewer_recovery_dispatch(status, attempts_made=2)

    assert dispatch["relaunch_distinct_route"] is False
    assert dispatch["action"] == today["action"]
    assert dispatch["disposition"]["cause"] == today["cause"]
    assert dispatch["route_hold"] is True


def test_cancelled_and_submitted_reviewers_are_never_a_timeout_retry() -> None:
    cancelled = review_orchestrator.reviewer_recovery_dispatch(
        _timed_out_status(
            state="cancelled",
            task_card={"terminal_substatus": "cancelled", "worker_status": "cancelled"},
        ),
        attempts_made=1,
    )
    assert cancelled["action"] == terminal_failure_classification.ACTION_CANCELLATION_FINAL
    assert cancelled["relaunch_distinct_route"] is False

    submitted = _timed_out_status()
    submitted["task_card"] = {
        **submitted["task_card"],
        "terminal_review": {"evidence": {"quality_review_receipt": {"n": 1}}},
    }
    dispatch = review_orchestrator.reviewer_recovery_dispatch(submitted, attempts_made=1)
    assert dispatch["action"] != terminal_failure_classification.ACTION_ROUTE_RETRY
    assert dispatch["relaunch_distinct_route"] is False


def test_the_implementation_worker_timeout_classification_is_unchanged() -> None:
    disposition = terminal_failure_classification.failure_disposition_from_substatus(
        terminal_substatus="timed_out",
    )

    assert disposition["cause"] == terminal_failure_classification.CAUSE_TIMEOUT
    assert (
        disposition["action"]
        == terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN
    )


# -- the orchestrator relaunches exactly once, on another model --------------


def test_a_timed_out_reviewer_relaunches_once_on_a_different_model(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain = _first_attempt_times_out(
        monkeypatch, tmp_path,
        [(_OPUS, ()), (_OPUS_ELSEWHERE, ()), (_HAIKU, _RISK_EXCLUSION), (_SONNET, ())],
    )

    assert driver._execute(_correctness(chain, "accept")) is None

    first, second = driver._route_attempts(chain.chain_id, "correctness")
    assert first["state"] == "retired"
    assert review_orchestrator.route_attempt_hold(first["failure_reason"]) == ""
    assert (second["attempt_index"], second["state"]) == (2, "launched")
    # Not the failed identity, not the same model on another adapter, not haiku.
    assert second["model"] != first["model"]
    assert (second["runner"], second["adapter_id"], second["model"]) == (
        _SONNET["runner"], _SONNET["adapter_id"], _SONNET["model"]
    )
    assert len(manager.launches) == 2
    assert manager.accepts == []

    fallback = _route_fallback(driver, chain.chain_id, 2)
    assert fallback is not None
    assert fallback["reason"] == "provider_timeout"
    assert fallback["failed_route"] == {
        "runner": _OPUS["runner"], "adapter_id": _OPUS["adapter_id"],
        "model": _OPUS["model"],
    }


def test_a_second_timeout_on_the_lens_plans_no_further_reviewer(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain = _first_attempt_times_out(
        monkeypatch, tmp_path,
        [(_OPUS, ()), (_SONNET, ()), (_OPUS_ELSEWHERE, ())],
    )
    accept = _correctness(chain, "accept")
    assert driver._execute(accept) is None
    _first, second = driver._route_attempts(chain.chain_id, "correctness")
    manager.statuses[second["reviewer_request_id"]] = _timed_out_status(second)

    assert driver._execute(accept) is None

    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert len(attempts) == 2
    assert all(attempt["state"] == "retired" for attempt in attempts)
    # The second timeout ends exactly as a timeout did before this card: the
    # fail-closed manager hold, with its reason, and no third reviewer.
    assert review_orchestrator.route_attempt_hold(attempts[-1]["failure_reason"]) == (
        terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN
    )
    assert len(manager.launches) == 2
    with pytest.raises(review_orchestrator._DeferredLaunch) as deferred:
        driver._execute(accept)
    assert deferred.value.reason == (
        "review_route_hold:"
        + terminal_failure_classification.ACTION_MANAGER_JUDGMENT_UNKNOWN
    )
    assert len(manager.launches) == 2


def test_a_high_risk_timeout_fallback_never_takes_a_haiku_route(
    monkeypatch, tmp_path: Path,
) -> None:
    """The only other route is haiku, set aside for the risk floor: none is planned."""
    manager, driver, chain = _first_attempt_times_out(
        monkeypatch, tmp_path, [(_OPUS, ()), (_HAIKU, _RISK_EXCLUSION)],
    )

    with pytest.raises(review_orchestrator._DeferredLaunch) as deferred:
        driver._execute(_correctness(chain, "accept"))

    assert deferred.value.reason.startswith("review_route_unavailable:")
    attempts = driver._route_attempts(chain.chain_id, "correctness")
    assert [attempt["model"] for attempt in attempts] == [_OPUS["model"]]
    assert all("haiku" not in str(launch.get("model")) for launch in manager.launches)
    assert len(manager.launches) == 1


def test_the_risk_floor_fallback_is_unchanged_for_a_first_selection(
    monkeypatch, tmp_path: Path,
) -> None:
    """Strictness is scoped to the timeout successor; ordinary selection keeps
    its soft-exclusion fallback exactly."""
    monkeypatch.setattr(
        review_orchestrator.task_store,
        "storage_readiness",
        lambda _repo: SimpleNamespace(
            ready=True, reason="ready", repo_id="repo-test",
            canonical_db=str(tmp_path / "queue.sqlite"),
        ),
    )
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "rank_task",
        lambda *_args, **_kwargs: {
            "candidates": [{
                **_HAIKU, "execution_runner": _HAIKU["runner"], "excluded": True,
                "exclusion_reasons": list(_RISK_EXCLUSION),
            }],
        },
    )
    monkeypatch.setattr(
        review_orchestrator.workforce_catalog,
        "build_routing_catalog",
        lambda _repo: dict(_CATALOG),
    )

    selected = review_orchestrator.select_reviewer_route(
        tmp_path, "QUALITY_REVIEW", "correctness",
    )

    assert selected["model"] == _HAIKU["model"]
    assert selected["route_fallback"]["reason"] == "ranked_routes_exhausted"
    with pytest.raises(review_orchestrator.ReviewRouteUnavailable):
        review_orchestrator.select_reviewer_route(
            tmp_path, "QUALITY_REVIEW", "correctness", capability_floor_strict=True,
        )


def test_a_timed_out_model_is_excluded_on_every_adapter(
    monkeypatch, tmp_path: Path,
) -> None:
    """The exact failed identity is not enough: the same model elsewhere is skipped."""
    _driver(monkeypatch, tmp_path, [(_OPUS_ELSEWHERE, ())])

    with pytest.raises(review_orchestrator.ReviewRouteUnavailable) as unavailable:
        review_orchestrator.select_reviewer_route(
            tmp_path, "QUALITY_REVIEW", "correctness",
            excluded_routes=frozenset({
                (_OPUS["runner"], _OPUS["adapter_id"], _OPUS["model"]),
            }),
            excluded_models=frozenset({_OPUS["model"]}),
        )

    assert [row["skip"] for row in unavailable.value.skipped] == ["excluded_model"]


def _row(index: int, route: dict, failure_reason: str) -> dict:
    return {"attempt_index": index, "state": "retired", "failure_reason": failure_reason, **route}


def test_a_fallback_that_never_started_keeps_the_timeout_constraints() -> None:
    """Attempt 2 (the fallback) failed to START: attempt 3 is still the timeout
    fallback, so it keeps the model exclusion, the floor and the record."""
    timed_out = _row(
        1, _OPUS,
        "timed_out:provider_timeout" + review_orchestrator._TIMEOUT_FALLBACK_MARKER,
    )
    never_started = _row(2, _SONNET, "launch_failed:launch_failure")

    assert review_orchestrator._timeout_failed_route([timed_out, never_started]) == (
        _OPUS["runner"], _OPUS["adapter_id"], _OPUS["model"],
    )
    # A fallback that RAN and failed some other way ends the timeout chain.
    ran = _row(2, _SONNET, "worker_failed:mechanical_terminal")
    assert review_orchestrator._timeout_failed_route([timed_out, ran]) is None
    # A still-live last attempt is never a timeout successor's history.
    live = {**never_started, "state": "launched"}
    assert review_orchestrator._timeout_failed_route([timed_out, live]) is None
