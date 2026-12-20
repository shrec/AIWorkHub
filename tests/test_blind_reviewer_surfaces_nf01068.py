"""NF-2026-01068: every surface agrees with the blind-reviewer rule.

Reviewer A read only PART of the candidate (its ``inspected_files`` are a strict
subset of the sealed changed paths); reviewer B read all of it and found
nothing. These pin, for that pair:

* the rule itself: A is blind and the paths it left unread are named;
* the accept fold (one function for preview and accept): naming only B
  accepts, naming only A refuses ``reviewer_could_not_inspect`` with A's
  ``missing_paths``, and A's per-lens row is ``could_not_inspect``, not usable;
* the reviewer automation: A's card is not auto-accepted, and manager_ready
  never pins A;
* the auto reviewer prompt requires every candidate path in inspected_files.
"""

from __future__ import annotations

import hashlib
import inspect
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher_accept_review as plar
from aiworkhub import quality_evidence as qe
from aiworkhub import quality_reviewer
from aiworkhub import review_orchestrator

LENS = qe.LENS_CORRECTNESS
HASHES = {"src/app.py": "a" * 64, "src/util.py": "b" * 64}
PARTIAL = {"src/app.py": "a" * 64}


def _report(inspected: dict[str, str], provider: str = "claude_cli") -> dict[str, Any]:
    return {
        "lens": LENS,
        "provider": provider,
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [],
        qe.REVIEWER_INSPECTED_FILES_KEY: [
            {"path": path, "sha256": digest} for path, digest in inspected.items()
        ],
    }


A_REPORT = _report(PARTIAL, provider="auto-reviewer")
B_REPORT = _report(HASHES)


# --- 1. the rule: a partial inspected_files list is blind ---------------------


def test_partial_inspected_files_are_blind_and_name_the_unread_paths() -> None:
    assert qe.blind_reviewer_lenses([A_REPORT], candidate_changed_path_hashes=HASHES) == {
        LENS
    }
    assert qe.reviewer_report_blind_reasons(
        A_REPORT, candidate_changed_path_hashes=HASHES
    ) == (qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE,)
    assert qe.reviewer_report_missing_paths(A_REPORT, HASHES) == ("src/util.py",)
    # The full read is sighted and answers the blind one for the lens.
    assert qe.reviewer_report_missing_paths(B_REPORT, HASHES) == ()
    assert (
        qe.blind_reviewer_lenses([A_REPORT, B_REPORT], candidate_changed_path_hashes=HASHES)
        == set()
    )


def test_fold_row_is_could_not_inspect_and_lists_missing_paths() -> None:
    verdict = qe.fold_quality_verdict(
        [],
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        reviewer_reports=[A_REPORT],
        candidate_changed_path_hashes=HASHES,
    )

    assert f"reviewer_could_not_inspect:{LENS}" in verdict["blocking_evidence"]
    (row,) = [row for row in verdict["lenses"] if row["lens"] == LENS]
    assert row["status"] == qe.STATUS_REVIEWER_COULD_NOT_INSPECT
    assert row["missing_paths"] == ["src/util.py"]


# --- 2. accept_preview and accept_review: one verdict over the named set -------


def _row(request_id: str, report: dict[str, Any]) -> dict[str, Any]:
    return {
        "lens": LENS,
        "task_id": f"QUALITY_REVIEW_{request_id}",
        "request_id": request_id,
        "state": "review_ready",
        "usable": True,
        "running": False,
        "receipt": {"report": dict(report)},
    }


def _verdict(tmp_path: Path, named: list[str] | None) -> dict[str, Any]:
    return plar.accept_reviewer_verdict(
        SimpleNamespace(repo=tmp_path),
        task_id="TARGET",
        request_id="target-request",
        reviewers=[_row("req-A", A_REPORT), _row("req-B", B_REPORT)],
        reviewer_request_ids=named,
        risk_profile={"required_reviewer_lenses": [LENS]},
        terminal_substatus="review_ready",
        candidate_changed_path_hashes=HASHES,
    )


def test_naming_only_the_verified_reviewer_accepts(tmp_path: Path) -> None:
    verdict = _verdict(tmp_path, ["req-B"])

    assert verdict["blockers"] == []
    assert verdict["reviewer_request_ids"] == ["req-B"]
    rows = {row["request_id"]: row for row in verdict["per_lens"]}
    # The unnamed blind reviewer is not folded, and it is never shown usable.
    assert rows["req-A"]["selected"] is False
    assert rows["req-A"]["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert rows["req-A"]["usable"] is False
    assert rows["req-A"]["missing_paths"] == ["src/util.py"]
    assert rows["req-B"]["usable"] is True
    assert rows["req-B"]["state"] == "review_ready"
    assert "missing_paths" not in rows["req-B"]


def test_naming_only_the_blind_reviewer_refuses_with_its_missing_paths(
    tmp_path: Path,
) -> None:
    verdict = _verdict(tmp_path, ["req-A"])

    (blocker,) = [
        blocker
        for blocker in verdict["blockers"]
        if blocker["kind"] == "reviewer_could_not_inspect"
    ]
    assert blocker["error"] == f"reviewer_could_not_inspect:{LENS}"
    assert blocker["missing_paths"] == ["src/util.py"]
    rows = {row["request_id"]: row for row in verdict["per_lens"]}
    assert rows["req-A"]["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert rows["req-A"]["usable"] is False
    # The accept gate refuses the very same set with the very same string.
    gate = qe.fold_quality_verdict(
        [],
        risk_profile=qe.resolve_risk_profile(qe.RISK_MEDIUM),
        reviewer_reports=[A_REPORT],
        candidate_changed_path_hashes=HASHES,
    )
    assert blocker["error"] in gate["blocking_evidence"]


def test_preview_and_accept_compute_the_verdict_through_one_function() -> None:
    for entry in (plar.accept_preview, plar.accept_review):
        source = inspect.getsource(entry)
        assert "accept_reviewer_verdict(" in source, entry.__name__
        assert "fold_accept_blockers(" not in source, entry.__name__


def test_shared_verdict_is_deterministic_for_the_same_arguments(tmp_path: Path) -> None:
    for named in (["req-A"], ["req-B"], None):
        assert _verdict(tmp_path, named) == _verdict(tmp_path, named)


# --- 3. reviewer automation: no auto-accept, manager_ready never pins A ---------

NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)
_CLAUDE_OPUS = {"runner": "claude_opus-5", "adapter_id": "claude_cli", "model": "opus-5"}
_CLAUDE_SONNET = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet-5"}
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


def _driver(monkeypatch, tmp_path: Path):
    # One adapter only: no route off it is selectable, so the blind attempt is
    # not retired and the accept action decides on the report itself.
    routes = (_CLAUDE_OPUS, _CLAUDE_SONNET)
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
            "launch_contract": dict(routes[0]),
            "candidates": [
                {**route, "execution_runner": route["runner"], "excluded": False}
                for route in routes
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


def _sealed_status(attempt: dict, report: dict[str, Any]) -> dict:
    packet_sha256 = hashlib.sha256(b"review-packet:target-request:correctness").hexdigest()
    provider = attempt["adapter_id"]
    receipt = {
        "schema_id": "aiworkhub.quality_review_receipt.v1",
        "packet_sha256": packet_sha256,
        "target": {"request_id": "target-request", "task_id": "TARGET", "claim_epoch": 1},
        "reviewer": {
            "request_id": attempt["reviewer_request_id"],
            "task_id": attempt["reviewer_task_id"],
            "provider": provider,
        },
        "report": {**report, "provider": provider},
        "authority": {
            "process_identity_verified": True, "audit_verified": True,
            "terminal_state": "review_ready",
        },
        "submission_id": hashlib.sha256(attempt["reviewer_request_id"].encode()).hexdigest(),
        "physical_submission_count": 1,
        "logical_submission_count": 1,
    }
    return {
        "ok": True, "state": "review_ready",
        "request_id": attempt["reviewer_request_id"],
        "task_id": attempt["reviewer_task_id"],
        "runner": attempt["runner"], "adapter_id": provider, "model": attempt["model"],
        "latest_event": {"quality_review_receipt": receipt},
        "task_card": {
            "terminal_review": {
                "evidence": {
                    "quality_review": {
                        "lens": LENS, "packet_sha256": packet_sha256,
                        "target_request_id": "target-request", "target_task_id": "TARGET",
                        "target_claim_epoch": 1,
                    },
                    "quality_review_receipt": receipt,
                }
            }
        },
    }


def _accept_action(chain):
    return next(
        action for action in chain.actions
        if action.lens == LENS and action.action_type == "accept"
    )


def _drive_to_accept(monkeypatch, tmp_path: Path, report: dict[str, Any]):
    manager, driver, chain = _driver(monkeypatch, tmp_path)
    assert driver.drain(max_actions=1, now=NOW).completed == 1
    (first,) = driver._route_attempts(chain.chain_id, LENS)
    manager.statuses[first["reviewer_request_id"]] = _sealed_status(first, report)
    monkeypatch.setattr(driver, "_target_sealed_hashes", lambda *_args: dict(HASHES))
    return manager, driver, chain, first


def test_blind_report_does_not_auto_accept_its_reviewer_card(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain, first = _drive_to_accept(monkeypatch, tmp_path, A_REPORT)

    receipt = driver._execute(_accept_action(chain))

    assert receipt is not None
    assert manager.accepts == []
    assert receipt["could_not_inspect"] is True
    assert receipt["missing_paths"] == ["src/util.py"]
    assert receipt["result"]["state"] == qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT
    assert review_orchestrator.accept_receipt_could_not_inspect(receipt)

    reviews, could_not_inspect = review_orchestrator.manager_ready_reviews(
        [LENS], {LENS: receipt}
    )
    # manager_ready never pins A: it only names the lens and the unread paths.
    assert reviews == []
    assert could_not_inspect == [
        {
            "lens": LENS,
            "state": qe.REVIEWER_LENS_STATE_COULD_NOT_INSPECT,
            "reviewer_request_id": first["reviewer_request_id"],
            "reviewer_model": first["model"],
            "missing_paths": ["src/util.py"],
        }
    ]


def test_full_read_is_still_auto_accepted_and_pinned(monkeypatch, tmp_path: Path) -> None:
    manager, driver, chain, first = _drive_to_accept(monkeypatch, tmp_path, B_REPORT)

    receipt = driver._execute(_accept_action(chain))

    assert receipt is not None
    assert manager.accepts == [(first["reviewer_request_id"], first["reviewer_task_id"])]
    assert not review_orchestrator.accept_receipt_could_not_inspect(receipt)
    reviews, could_not_inspect = review_orchestrator.manager_ready_reviews(
        [LENS], {LENS: receipt}
    )
    assert [review["reviewer_request_id"] for review in reviews] == [
        first["reviewer_request_id"]
    ]
    assert could_not_inspect == []


def test_blind_accept_fields_reuse_the_fold_rule() -> None:
    fields = review_orchestrator.blind_accept_receipt_fields(A_REPORT, LENS, HASHES)

    assert fields == {
        "could_not_inspect": True,
        "blind_reasons": [qe.REVIEWER_BLIND_UNBOUND_TO_CANDIDATE],
        "missing_paths": ["src/util.py"],
    }
    assert review_orchestrator.blind_accept_receipt_fields(B_REPORT, LENS, HASHES) is None


# --- 4. the auto reviewer prompt requires every candidate path -----------------


def test_auto_reviewer_prompt_requires_every_candidate_path_in_inspected_files() -> None:
    packet = quality_reviewer.build_review_packet(
        request_id="req1",
        task_id="task1",
        claim_epoch=1,
        worker_provider="adapter-a",
        changed_path_hashes=dict(HASHES),
    )

    prompt = quality_reviewer.build_review_prompt(packet, lens=LENS)

    instruction = quality_reviewer.INSPECT_EVERY_CANDIDATE_PATH_INSTRUCTION
    assert prompt.count(instruction) == 1
    for stated in (
        "every path in candidate.changed_paths",
        "inspected_files argument with one row",
        "EACH of those paths",
        "leave out any candidate path cannot clear its lens",
        "split across reviewers",
    ):
        assert stated in instruction
    assert "one row for EVERY path in" in quality_reviewer.INLINE_PACKET_INSPECTION_INSTRUCTION
