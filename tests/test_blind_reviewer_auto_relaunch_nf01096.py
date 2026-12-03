"""A reviewer the hub measured blind is relaunched on the next route (NF-2026-01096).

Hosted GeoAI 0.13.26 (2026-12-03): 5 of 11 auto-reviewed cards ended a required
lens could_not_inspect and nothing relaunched. The shape: claude-haiku on
claude_cli, ``inspected_files`` hashes copied from the packet (they match the
candidate), 0 findings, non-zero usage -- and the hub's own audit ledger
measured no candidate-overlay read (overlay_unreachable).

Two gaps: the retirement decision consulted only the report-side blind rules,
so the hub's measurement reached nothing until the accept fold; and a
could-not-inspect retirement excluded the WHOLE adapter, so with claude_cli the
only usable adapter no successor was ever selectable.

Now the decision reads the hub's own measurement for the reviewer request
(the events ``record_inspection_seal`` reads, never the report), and when no
other adapter is selectable the successor is the next ranked route on the same
adapter, excluding only the exact blind route.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import quality_evidence, review_orchestrator
from aiworkhub import reviewer_hub_inspection as rhi
from aiworkhub import worker_ai_tools_mcp as mcp

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
# The GeoAI ranking: the weaker claude_cli model first (the haiku slot), a
# stronger one next. Runner names must be launcher-pinnable
# (reviewer_route_adapter_refusal), so the canonical claude_cli runners stand in.
_HAIKU = {"runner": "claude_sonnet-5", "adapter_id": "claude_cli", "model": "sonnet-5"}
_OPUS = {"runner": "claude_opus-5", "adapter_id": "claude_cli", "model": "opus-5"}
_DEEPSEEK = {
    "runner": "deepseek_native-v4-pro",
    "adapter_id": "deepseek_copilot_cli",
    "model": "deepseek-v4-pro",
}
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
_CHANGED = {"src/geo/tiles.py": "c" * 64}
_KEY = b"k" * 32
_TOPIC = "quality_review"
_UNAVAILABLE = "quality_review_candidate_source_graph_unavailable"
COULD_NOT_INSPECT = "review_ready:" + quality_evidence.STATUS_REVIEWER_COULD_NOT_INSPECT
# The hub-measured retirement: only this reason may stay on the same adapter.
OVERLAY_UNREACHABLE = COULD_NOT_INSPECT + ":" + quality_evidence.BLIND_BRANCH_OVERLAY_UNREACHABLE


class _Manager:
    """ProcessManager-shaped fake whose reviewer requests carry real audit ledgers."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.launches: list[dict] = []
        self.accepts: list[tuple[str, str]] = []
        self.statuses: dict[str, dict] = {}
        self.requests_by_task: dict[str, str] = {}
        self.events: list[dict] = []
        self.request_events: dict[str, list[dict]] = {}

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

    def _request_events(self, request_id):
        return list(self.request_events.get(request_id, ()))


@pytest.fixture(autouse=True)
def _fresh_routing_cache():
    review_orchestrator.reset_routing_catalog_cache()
    yield
    review_orchestrator.reset_routing_catalog_cache()


def _driver(monkeypatch, tmp_path: Path, *routes: dict):
    """The real route selector over exactly these routes, best first."""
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
    # The target's sealed changed_path_hashes, which the GeoAI report's
    # inspected_files copy exactly.
    monkeypatch.setattr(
        driver, "_target_sealed_hashes", lambda *_args, **_kwargs: dict(_CHANGED)
    )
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


def _ledger_row(attempt: dict, *, read: bool) -> dict[str, Any]:
    """One audit row the way ``_append_audit`` writes it, before its HMAC."""
    row: dict[str, Any] = {
        "schema_id": mcp.AUDIT_ENTRY_SCHEMA_ID,
        "timestamp": "2026-12-03T00:00:00+00:00",
        "task_id": attempt["reviewer_task_id"],
        "runner": attempt["runner"],
        "topic": _TOPIC,
        "request_id": attempt["reviewer_request_id"],
        "tool": "source_graph",
        "ok": read,
        "cache_hit": False,
        "hit_count": 1 if read else 0,
        "bytes_returned": 10,
        "violation": "" if read else _UNAVAILABLE,
        "authority_source": "candidate_overlay" if read else "",
        "authority_state": "quality_review_readonly" if read else "",
        "authority_repo": "/repo",
    }
    if read:
        row["payload"] = {"mode": "body"}
    return row


def _hub_ledger(manager: _Manager, tmp_path: Path, attempt: dict, *, read: bool) -> None:
    """Seal the reviewer request's metadata + authenticated ledger on its events."""
    rid = attempt["reviewer_request_id"]
    base = tmp_path / "ledgers" / rid
    base.mkdir(parents=True)
    key_path = base / "audit_hmac.key"
    ledger_path = base / "audit_ledger.jsonl"
    key_path.write_bytes(_KEY)
    rows = [_ledger_row(attempt, read=False)]
    if read:
        rows.append(_ledger_row(attempt, read=True))
    ledger_path.write_text(
        "".join(
            json.dumps({**row, "hmac_sha256": mcp._hmac_entry(row, _KEY)}, sort_keys=True)
            + "\n"
            for row in rows
        ),
        encoding="utf-8",
    )
    metadata_path = base / "metadata.json"
    metadata_path.write_text(
        json.dumps({
            "task_id": attempt["reviewer_task_id"],
            "runner": attempt["runner"],
            "topic": _TOPIC,
            "request_id": rid,
            "worker_mcp": {
                "audit_ledger_path": str(ledger_path),
                "audit_hmac_key_path": str(key_path),
            },
        }),
        encoding="utf-8",
    )
    manager.request_events[rid] = [{"request_id": rid, "metadata_path": str(metadata_path)}]


def _status(attempt: dict, findings: list[dict], lens: str = "correctness") -> dict:
    """A sealed review_ready status: inspected_files copied from the packet, usage present."""
    packet_sha256 = hashlib.sha256(f"review-packet:target-request:{lens}".encode()).hexdigest()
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
        "report": {
            "lens": lens, "provider": provider, "read_only": True,
            "can_mutate_repo": False,
            "findings": findings,
            quality_evidence.REVIEWER_INSPECTED_FILES_KEY: [
                {"path": path, "sha256": digest} for path, digest in _CHANGED.items()
            ],
            "usage": {"usage_observed": True, "input_tokens": 41200, "output_tokens": 912},
        },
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
                        "lens": lens, "packet_sha256": packet_sha256,
                        "target_request_id": "target-request", "target_task_id": "TARGET",
                        "target_claim_epoch": 1,
                    },
                    "quality_review_receipt": receipt,
                }
            }
        },
    }


_NOTE = {
    "id": "note-1",
    "severity": "low",
    "summary": "tile cache key omits the projection",
    "evidence": "src/geo/tiles.py builds the key from z/x/y only",
}


def _first_attempt(monkeypatch, tmp_path: Path, *routes: dict, read: bool, findings: list):
    manager, driver, chain = _driver(monkeypatch, tmp_path, *routes)
    assert driver.drain(max_actions=1, now=NOW).completed == 1
    (first,) = driver._route_attempts(chain.chain_id, "correctness")
    manager.statuses[first["reviewer_request_id"]] = _status(first, findings)
    _hub_ledger(manager, tmp_path, first, read=read)
    return manager, driver, chain, first


def test_the_geoai_report_is_sighted_by_its_own_rules_but_hub_measured_blind(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, _driver_, _chain, first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, _OPUS, read=False, findings=[]
    )
    receipt = manager.statuses[first["reviewer_request_id"]]["latest_event"][
        "quality_review_receipt"
    ]
    # Report-side: matching hashes, usage present -> nothing to call it blind.
    assert review_orchestrator.blind_accept_receipt_fields(
        receipt["report"], "correctness", _CHANGED
    ) is None
    # Hub-side: the ledger measured refused overlay calls and no candidate read.
    assert rhi.request_inspection_blind(manager, first["reviewer_request_id"], receipt)
    # Unknown (no event reader) is never blind.
    assert not rhi.request_inspection_blind(object(), first["reviewer_request_id"], receipt)


def test_hub_measured_blind_reviewer_relaunches_on_the_same_adapter_with_another_model(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain, _first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, _OPUS, read=False, findings=[]
    )

    assert driver._execute(_correctness(chain, "accept")) is None

    first, second = driver._route_attempts(chain.chain_id, "correctness")
    assert (first["model"], first["state"]) == (_HAIKU["model"], "retired")
    assert first["failure_reason"] == OVERLAY_UNREACHABLE
    assert (second["adapter_id"], second["model"], second["state"]) == (
        "claude_cli", _OPUS["model"], "launched",
    )
    assert manager.launches[-1]["adapter_id"] == "claude_cli"
    # A reviewer that never read the candidate is never this lens's verdict.
    assert manager.accepts == []


def test_planner_and_successor_check_share_the_same_adapter_fallback(
    monkeypatch, tmp_path: Path,
) -> None:
    _manager, driver, chain = _driver(monkeypatch, tmp_path, _HAIKU, _OPUS)
    launch = _correctness(chain, "launch")
    first = driver._plan_route_attempt(launch)

    assert driver._successor_route_selectable(
        launch, first, retirement=OVERLAY_UNREACHABLE
    ) is True
    # A report-side could-not-inspect keeps the whole-adapter exclusion.
    assert driver._successor_route_selectable(launch, first) is False
    assert driver._retire_route_attempt(launch, first, OVERLAY_UNREACHABLE) is True
    second = driver._plan_route_attempt(launch)

    assert (first["model"], second["model"]) == (_HAIKU["model"], _OPUS["model"])
    # The fallback narrows only the hub-measured reason: the exact blind route
    # stays excluded, and the default whole-adapter derivation is intact.
    retired = driver._route_attempts(chain.chain_id, "correctness")[:1]
    assert review_orchestrator._route_attempt_exclusions(retired)[1] == {"claude_cli"}
    excluded, adapters = review_orchestrator._route_attempt_exclusions(
        retired, could_not_inspect_adapter_wide=False
    )
    assert adapters == frozenset()
    assert (_HAIKU["runner"], "claude_cli", _HAIKU["model"]) in excluded


def test_with_a_second_adapter_the_successor_still_leaves_the_blind_adapter(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain, _first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, _OPUS, _DEEPSEEK, read=False, findings=[]
    )

    assert driver._execute(_correctness(chain, "accept")) is None

    first, second = driver._route_attempts(chain.chain_id, "correctness")
    assert (first["adapter_id"], first["state"]) == ("claude_cli", "retired")
    assert (second["adapter_id"], second["state"]) == ("deepseek_copilot_cli", "launched")
    assert manager.accepts == []


def test_a_sighted_reviewer_the_hub_measured_reading_is_accepted_without_relaunch(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain, first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, _OPUS, read=True, findings=[dict(_NOTE)]
    )

    receipt = driver._execute(_correctness(chain, "accept"))

    assert receipt is not None
    assert not receipt.get("could_not_inspect")
    (still,) = driver._route_attempts(chain.chain_id, "correctness")
    assert still["state"] != "retired"
    assert len(manager.launches) == 1
    assert manager.accepts == [(first["reviewer_request_id"], first["reviewer_task_id"])]


def test_with_no_route_left_nothing_retires_and_the_blind_report_is_kept(
    monkeypatch, tmp_path: Path,
) -> None:
    manager, driver, chain, first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, read=False, findings=[]
    )

    receipt = driver._execute(_correctness(chain, "accept"))

    (still,) = driver._route_attempts(chain.chain_id, "correctness")
    assert still["state"] == "launched"
    assert len(manager.launches) == 1
    assert receipt is not None
    assert receipt["reviewer_request_id"] == first["reviewer_request_id"]
    report = manager.statuses[first["reviewer_request_id"]]["latest_event"][
        "quality_review_receipt"
    ]["report"]
    assert receipt["review_report_sha256"] == review_orchestrator.canonical_digest(report)
    # The hub's blind verdict is sealed for the accept fold before the accept.
    (seal,) = [
        event[rhi.INSPECTION_SEAL_KEY] for event in manager.events
        if event.get("event_type") == "reviewer_inspection_sealed"
    ]
    assert (seal["request_id"], seal["blind"]) == (first["reviewer_request_id"], True)


def test_a_report_side_blind_reviewer_does_not_fall_back_to_the_same_adapter(
    monkeypatch, tmp_path: Path,
) -> None:
    # A report blind by its OWN rules (inspected_files cover none of the
    # candidate) while the hub measured a read: the could-not-inspect retirement
    # keeps indicting the whole adapter (NF-2026-01620 / NF-2026-01068), so with
    # one adapter nothing is retired and the report is kept for the accept fold.
    manager, driver, chain, first = _first_attempt(
        monkeypatch, tmp_path, _HAIKU, _OPUS, read=True, findings=[dict(_NOTE)]
    )
    status = manager.statuses[first["reviewer_request_id"]]
    for receipt in (
        status["latest_event"]["quality_review_receipt"],
        status["task_card"]["terminal_review"]["evidence"]["quality_review_receipt"],
    ):
        receipt["report"][quality_evidence.REVIEWER_INSPECTED_FILES_KEY] = [
            {"path": "src/geo/other.py", "sha256": "d" * 64}
        ]

    receipt = driver._execute(_correctness(chain, "accept"))

    (still,) = driver._route_attempts(chain.chain_id, "correctness")
    assert still["state"] == "launched"
    assert len(manager.launches) == 1
    assert receipt is not None and receipt["could_not_inspect"] is True
    assert manager.accepts == []
    # The derivation: only the hub-measured reason narrows to the exact route.
    retired = [{**first, "state": "retired", "failure_reason": COULD_NOT_INSPECT}]
    assert review_orchestrator._route_attempt_exclusions(
        retired, could_not_inspect_adapter_wide=False
    )[1] == {"claude_cli"}
