"""Compact "summary" folds for oversized manager/worker MCP tool responses.

Mirrors the existing pattern in ``core.summarize_evidence`` /
``core.CARD_EVIDENCE_PATHS`` / ``core._fold_evidence``: a named heavy field is
folded to ``{summarized, bytes, sha256}`` plus the handful of facts a
reviewer actually reads, and every other field is returned exact. Kept in its
own module -- rather than growing ``server.py`` or ``core.py`` -- per the
module size ratchet in tests/test_module_size_ratchet.py.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from . import core, output_spill_store, validation_failure_markers

_REWORK_OUTCOME_REASON = {
    "delta_reused": "sealed delta artifact reused",
    "pinned_no_delta": "predecessor pinned without a reusable delta artifact",
    "no_changes": "predecessor recorded no changed paths",
}

# Static, author-written contract text that repeats on every read of a task's
# process status -- a caller re-reading status already has it from the
# create/launch call that started the run. Folded to identity here;
# task_id/title/status and the other lifecycle fields are left exact.
_CARD_STATIC_CONTRACT_KEYS = (
    "objective",
    "acceptance",
    "validation",
    "read_first",
    "template_provenance",
    "project_context",
    "forbidden",
    "required_outputs",
    "mandatory_changed_outputs",
)


def _fold_to_identity(value: Any) -> Any:
    """Fold ``value`` to ``{summarized, bytes, sha256}``; pass scalars through."""

    if value is None or isinstance(value, (int, float, bool)):
        return value
    size, digest = core._evidence_identity(value)
    return {"summarized": True, "bytes": size, "sha256": digest}


def fold_terminal_failure(value: Any) -> Any:
    """Fold a card's ``terminal_failure`` to the facts a reviewer reads."""

    if not isinstance(value, dict):
        return value
    size, digest = core._evidence_identity(value)
    evidence = value.get("evidence") if isinstance(value.get("evidence"), dict) else {}
    return {
        "summarized": True,
        "bytes": size,
        "sha256": digest,
        "substatus": value.get("substatus"),
        "reason": value.get("reason"),
        "category": evidence.get("failure_class") or value.get("category"),
        "first_error": core._evidence_text(
            value.get("error"),
            evidence.get("error"),
            evidence.get("stderr_tail"),
            evidence.get("stdout_tail"),
        ),
    }


def fold_rework_predecessor(value: Any, *, rework_base_oid: Any = None) -> Any:
    """Fold a card's ``rework_predecessor`` to the facts a reviewer reads.

    NF-2026-02720: when the rework's ``rework_base_oid`` differs from the
    predecessor's own ``workspace.base_oid`` the fold names both, so a hash
    difference that is only base movement is not read as worker work.
    """

    if not isinstance(value, dict):
        return value
    size, digest = core._evidence_identity(value)
    if value.get("rework_delta") is not None:
        outcome = "delta_reused"
    elif value.get("changed_path_hashes"):
        outcome = "pinned_no_delta"
    else:
        outcome = "no_changes"
    folded = {
        "summarized": True,
        "bytes": size,
        "sha256": digest,
        "task_id": value.get("task_id"),
        "request_id": value.get("request_id"),
        "outcome": outcome,
        "reason": _REWORK_OUTCOME_REASON[outcome],
    }
    from .quality_reviewer import rework_base_oids  # local: the one "rebased" predicate

    workspace = value.get("workspace")
    bases = rework_base_oids(
        workspace.get("base_oid") if isinstance(workspace, dict) else None, rework_base_oid
    )
    if bases is not None:
        folded["predecessor_base_oid"], folded["rework_base_oid"] = bases
    return folded


def _current_base_oid(card: dict) -> Any:
    """The current attempt's ``base_oid``: the card workspace, else its terminal evidence."""

    review = card.get("terminal_review")
    evidence = review.get("evidence") if isinstance(review, dict) else None
    for workspace in (
        card.get("workspace"),
        evidence.get("workspace") if isinstance(evidence, dict) else None,
    ):
        if isinstance(workspace, dict) and workspace.get("base_oid"):
            return workspace.get("base_oid")
    return None


_KNOWN_TERMINAL_REVIEW_EVIDENCE_KEYS = frozenset(
    {
        "validation",
        "quality_gate",
        "quality_review",
        "quality_review_receipt",
        "worker_mcp_gate",
        "workspace",
    }
)


def _fold_blob_generic(value: Any) -> Any:
    """Fold an unlisted evidence/telemetry blob to identity plus any verdict-like signal."""

    if not isinstance(value, (dict, list)):
        return value
    size, digest = core._evidence_identity(value)
    folded: dict[str, Any] = {"summarized": True, "bytes": size, "sha256": digest}
    if isinstance(value, dict):
        for key in ("verdict", "status", "measured", "evidence_observed"):
            if key in value:
                folded[key] = value[key]
    return folded


# Scalar members a folded Source Graph health block keeps exact, so a manager
# polling health/refresh_now still reads index_quality.degraded,
# integrity.status and recommendation_resolvability.status without the body.
_SOURCE_GRAPH_HEALTH_KEPT_MEMBERS = ("status", "state", "degraded", "ok")


def fold_source_graph_health_summary(payload: Any) -> Any:
    """Project a Source Graph health/refresh_now payload to its top-level facts.

    Top-level scalars stay exact; every other top-level value folds to
    ``{summarized, bytes, sha256}``, and a folded dict also keeps its own scalar
    status/state/degraded/ok members and its ``degraded_reasons`` list.
    """

    if not isinstance(payload, dict):
        return payload
    result: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None or isinstance(value, (str, int, float, bool)):
            result[key] = value
            continue
        folded = _fold_to_identity(value)
        if isinstance(value, dict):
            for member in _SOURCE_GRAPH_HEALTH_KEPT_MEMBERS:
                kept = value.get(member)
                if member in value and (kept is None or isinstance(kept, (str, int, float, bool))):
                    folded[member] = kept
            if isinstance(value.get("degraded_reasons"), list):
                folded["degraded_reasons"] = value["degraded_reasons"]
        result[key] = folded
    return result


def fold_terminal_review_evidence_residual(card: Any) -> Any:
    """Fold every ``terminal_review.evidence`` sub-key CARD_EVIDENCE_PATHS doesn't list."""

    if not isinstance(card, dict):
        return card
    terminal_review = card.get("terminal_review")
    if not isinstance(terminal_review, dict):
        return card
    evidence = terminal_review.get("evidence")
    if not isinstance(evidence, dict):
        return card
    residual_keys = [key for key in evidence if key not in _KNOWN_TERMINAL_REVIEW_EVIDENCE_KEYS]
    if not residual_keys:
        return card
    folded_evidence = dict(evidence)
    for key in residual_keys:
        folded_evidence[key] = _fold_blob_generic(folded_evidence[key])
    result = dict(card)
    result["terminal_review"] = {**terminal_review, "evidence": folded_evidence}
    return result


def fold_task_card_facts(card: Any) -> Any:
    """Fold ``terminal_failure``/``rework_predecessor``/expanded_contract.

    Shared by ``aiworkhub_task_show`` and ``aiworkhub_agent_task_status``:
    these are outcome/provenance byproducts, never what a manager is reading
    the card in order to learn.
    """

    if not isinstance(card, dict):
        return card
    result = dict(card)
    if isinstance(result.get("terminal_failure"), dict):
        result["terminal_failure"] = fold_terminal_failure(result["terminal_failure"])
    if isinstance(result.get("rework_predecessor"), dict):
        result["rework_predecessor"] = fold_rework_predecessor(
            result["rework_predecessor"], rework_base_oid=_current_base_oid(card)
        )
    provenance = result.get("template_provenance")
    if isinstance(provenance, dict) and "expanded_contract" in provenance:
        folded_provenance = dict(provenance)
        folded_provenance["expanded_contract"] = _fold_to_identity(provenance["expanded_contract"])
        result["template_provenance"] = folded_provenance
    return fold_terminal_review_evidence_residual(result)


def fold_task_card_contract(card: Any) -> Any:
    """Fold a card's static contract text to identity; keep lifecycle fields."""

    if not isinstance(card, dict):
        return card
    result = dict(card)
    for key in _CARD_STATIC_CONTRACT_KEYS:
        if key in result and result[key]:
            result[key] = _fold_to_identity(result[key])
    allowed_writes = result.get("allowed_writes")
    if isinstance(allowed_writes, list):
        result["allowed_writes"] = {"summarized": True, "count": len(allowed_writes)}
    return result


# NF-2026-02362: the summary folds by size, not by a denylist. A card value
# whose compact JSON exceeds this many bytes folds to {summarized, bytes,
# sha256} unless it is an identity/lifecycle field the summary promises exact.
SUMMARY_VALUE_BYTE_LIMIT = 1024
# Exact on top of _BRIEF_CARD_KEYS (task_id, title, status, substatus, runner,
# topic, request ids) and every ``*_at`` timestamp.
_PROCESS_STATUS_EXACT_KEYS = ("claim_epoch", "allowed_writes")
# Folded afterwards by server._fold_card_manager_bodies with its own facts;
# tests/test_reply_size_nf02362.py asserts this matches server._CARD_MANAGER_BODY_KEYS.
PROCESS_STATUS_SERVER_FOLDED_KEYS = ("review_feedback", "recovery_feedback", "history")
# Containers the summary keeps open: descended, never folded whole.
# terminal_review keeps _BRIEF_TERMINAL_REVIEW_KEYS exact because
# brief_task_card reads them from the summary, so detail=brief stays unchanged.
_OPEN_SUMMARY_CONTAINERS = (("terminal_review",), ("terminal_review", "evidence"))


def _open_container_keep(path: tuple[str, ...]) -> tuple[str, ...] | None:
    """Members an open container keeps exact; ``None`` for a foldable dict."""

    if path not in _OPEN_SUMMARY_CONTAINERS:
        return None
    return _BRIEF_TERMINAL_REVIEW_KEYS if path == ("terminal_review",) else ()


def _process_status_exact(key: str) -> bool:
    return (
        key in _BRIEF_CARD_KEYS
        or key in _PROCESS_STATUS_EXACT_KEYS
        or key in PROCESS_STATUS_SERVER_FOLDED_KEYS
        or key.endswith("_at")
    )


def _fold_oversized(value: Any, path: tuple[str, ...]) -> Any:
    """Bound one summary value: what fits stays exact, the rest folds to identity.

    An oversized dict first folds its own oversized members; it folds whole
    (keeping verdict/status-like facts, via ``_fold_blob_generic``) only if it
    still exceeds the limit and is not an open container.
    """

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if core._evidence_identity(value)[0] <= SUMMARY_VALUE_BYTE_LIMIT:
        return value
    if not isinstance(value, dict):
        return _fold_to_identity(value)
    keep = _open_container_keep(path)
    folded = {
        key: member if keep and key in keep else _fold_oversized(member, (*path, str(key)))
        for key, member in value.items()
    }
    if keep is not None or core._evidence_identity(folded)[0] <= SUMMARY_VALUE_BYTE_LIMIT:
        return folded
    return _fold_blob_generic(value)


def fold_task_card_for_process_status(card: Any) -> Any:
    """Fold contract text, retry/reroute prose and any oversized value; keep lifecycle facts.

    Identity and lifecycle fields (``_BRIEF_CARD_KEYS``, claim_epoch,
    allowed_writes, ``*_at`` timestamps) stay exact; every other value whose
    compact JSON exceeds ``SUMMARY_VALUE_BYTE_LIMIT`` folds (NF-2026-02362).
    """
    result = fold_task_card_contract(fold_task_card_facts(card))
    if not isinstance(result, dict):
        return result
    minimality = result.get("minimality_contract")
    if minimality:
        result["minimality_contract"] = _fold_to_identity(minimality)
    for key in ("identity_reroute", "terminal_retry"):
        value = result.get(key)
        if not isinstance(value, dict):
            continue
        provenance = dict(value)
        if provenance.get("reason"):
            provenance["reason"] = _fold_to_identity(provenance["reason"])
        authorization = provenance.get("operational_provider_authorization")
        if isinstance(authorization, dict) and authorization.get("reason"):
            authorization = dict(authorization)
            authorization["reason"] = _fold_to_identity(authorization["reason"])
            provenance["operational_provider_authorization"] = authorization
        result[key] = provenance
    for key, value in result.items():
        if not _process_status_exact(key):
            result[key] = _fold_oversized(value, (key,))
    _bound_summary_total(result)
    return result


# NF-2026-02362: values that each fit SUMMARY_VALUE_BYTE_LIMIT can still sum
# past the total the summary promises; the largest foldable ones then fold to
# identity, largest first. Exact fields never fold, so the bound holds unless
# they alone exceed it. The server-folded bodies are bounded by the server.
SUMMARY_TOTAL_BYTE_LIMIT = 12 * 1024
# An identity fold is ~100 B; folding a smaller value would only grow it.
_TOTAL_FOLD_MIN_BYTES = 128


def _summary_bytes(result: dict) -> int:
    return core._evidence_identity(
        {key: value for key, value in result.items() if key not in PROCESS_STATUS_SERVER_FOLDED_KEYS}
    )[0]


def _bound_summary_total(result: dict) -> None:
    """Fold the largest non-exact members until the summary card fits."""

    if _summary_bytes(result) <= SUMMARY_TOTAL_BYTE_LIMIT:
        return
    slots: list[tuple[int, dict, Any]] = []

    def collect(container: dict, path: tuple[str, ...]) -> None:
        keep = _open_container_keep(path) or ()
        for key, member in container.items():
            child = (*path, str(key))
            if (not path and _process_status_exact(key)) or key in keep:
                continue
            if isinstance(member, dict) and _open_container_keep(child) is not None:
                container[key] = dict(member)  # never mutate the caller's card
                collect(container[key], child)
            elif not (isinstance(member, dict) and member.get("summarized") is True):
                size = core._evidence_identity(member)[0]
                if size > _TOTAL_FOLD_MIN_BYTES:
                    slots.append((size, container, key))

    collect(result, ())
    for _size, container, key in sorted(slots, key=lambda slot: slot[0], reverse=True):
        if _summary_bytes(result) <= SUMMARY_TOTAL_BYTE_LIMIT:
            return
        container[key] = _fold_to_identity(container[key])


# NF-2026-02153: the brief lifecycle view keeps these facts and nothing else.
_BRIEF_STATUS_KEYS = (
    "ok",
    "task_id",
    "request_id",
    "request_id_source",
    "status",
    "substatus",
    "state",
    "runner",
    "topic",
    "error",
    "first_failure",
    "liveness",
    "review_findings_count",
    "card_sha256",
    "card_bytes",
)
_BRIEF_CARD_KEYS = (
    "task_id",
    "title",
    "status",
    "substatus",
    "runner",
    "topic",
    "current_request_id",
    "last_request_id",
    "request_id",
)
_BRIEF_TERMINAL_REVIEW_KEYS = ("verdict", "blocker", "blocker_summary")
_BRIEF_EVENT_KEYS = (
    "event",
    "state",
    "substatus",
    "exit_code",
    "returncode",
    "started",
    "started_at",
    "ended",
    "ended_at",
)


_REVIEW_READY = "review_ready"
FINISHED_SUBSTATUS_BEFORE_KEY = "substatus_before_finish"


def finished_card_display(card: Any) -> Any:
    """The card as a reply shows it: a finished card never presents ``review_ready`` as current.

    Display only (NF-2026-03255): the stored card is not touched; every nested dict that
    changes is copied first. Where a finished card still names ``review_ready`` as its
    ``terminal_substatus``/``substatus``/``terminal_review.substatus``, that is shown as
    ``finished`` and the old value is kept once under ``substatus_before_finish``. Any other
    card is returned as is, so replies of unfinished cards stay byte-identical.
    """

    if not isinstance(card, dict):
        return card
    from . import task_store

    if task_store.canonical_status(card) != "finished":
        return card
    result = dict(card)
    changed = False
    for key in ("terminal_substatus", "substatus"):
        if result.get(key) == _REVIEW_READY:
            result[key] = "finished"
            changed = True
    review = result.get("terminal_review")
    if isinstance(review, dict) and review.get("substatus") == _REVIEW_READY:
        result["terminal_review"] = {**review, "substatus": "finished"}
        changed = True
    if not changed:
        return card
    result[FINISHED_SUBSTATUS_BEFORE_KEY] = _REVIEW_READY
    return result


def _brief_member(value: Any) -> Any:
    """Keep a scalar as is; fold any nested block to identity."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return _fold_to_identity(value)


def brief_task_card(card: Any) -> Any:
    """Project a summary-folded task card to its lifecycle scalars."""

    if not isinstance(card, dict):
        return card
    result = {key: _brief_member(card[key]) for key in _BRIEF_CARD_KEYS if key in card}
    review = card.get("terminal_review")
    # A stored card names this fact ``terminal_substatus``; ``substatus`` is the reply name.
    substatus = card.get("terminal_substatus") or (review.get("substatus") if isinstance(review, dict) else None)
    if substatus and not result.get("substatus"):
        result["substatus"] = _brief_member(substatus)
    if isinstance(review, dict):
        result["terminal_review"] = {
            key: _brief_member(review[key]) for key in _BRIEF_TERMINAL_REVIEW_KEYS if key in review
        }
    return result


def brief_latest_event(event: Any) -> Any:
    """Keep a latest event's state, exit code, timestamps and numeric usage totals."""

    if not isinstance(event, dict):
        return event
    result = {key: _brief_member(event[key]) for key in _BRIEF_EVENT_KEYS if key in event}
    usage = event.get("usage")
    if isinstance(usage, dict):
        result["usage"] = {
            key: value
            for key, value in usage.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        }
    return result


def brief_status_reply(reply: dict[str, Any]) -> dict[str, Any]:
    """Project a summary-folded agent_task_status reply to its brief lifecycle view."""

    result = {key: reply[key] for key in _BRIEF_STATUS_KEYS if key in reply}
    if "task_card" in reply:
        result["task_card"] = brief_task_card(reply["task_card"])
    if "latest_event" in reply:
        result["latest_event"] = brief_latest_event(reply["latest_event"])
    return result


def _compact_provider_status_map(items: Any, *, adapter_id: str | None) -> dict[str, Any]:
    """Fold provider rows to a flat {adapter_id: status} map."""

    if not isinstance(items, list):
        return items
    status_by_id = {
        str(item.get("adapter_id")): item.get("status")
        for item in items if isinstance(item, dict)
    }
    if adapter_id:
        return {key: value for key, value in status_by_id.items() if key == adapter_id}
    return status_by_id


def _compact_adapter_observability_row(item: Any) -> Any:
    """One compact row per adapter: identity, reachability and quota facts only."""

    if not isinstance(item, dict):
        return item
    return {
        "adapter_id": item.get("adapter_id"),
        "installed": item.get("installed"),
        "reachable": item.get("reachable"),
        "access_observed": item.get("access_observed"),
        "quota_observable": item.get("quota_observable"),
        "reason": item.get("quota_observability_reason"),
    }


def _compact_route_family_row(family: str, contract: Any) -> dict[str, Any]:
    """One compact row per route family: identity, verification status, supported-capability count."""

    if not isinstance(contract, dict):
        return {"family": family, "status": None, "count": 0}
    capabilities = contract.get("capabilities")
    supported_count = 0
    if isinstance(capabilities, dict):
        supported_count = sum(
            1 for record in capabilities.values()
            if isinstance(record, dict) and record.get("state") == "supported"
        )
    return {
        "family": family,
        "status": contract.get("last_verification"),
        "count": supported_count,
    }


_ID_LIST_PREVIEW = 5


def _compact_capability_route_map(value: Any) -> Any:
    """Fold each capability's route/exclusion list to a count plus a first few adapter ids."""

    if not isinstance(value, dict):
        return value
    result: dict[str, Any] = {}
    for capability, entries in value.items():
        if isinstance(entries, list):
            ids = [
                str(item.get("adapter_id")) if isinstance(item, dict) else str(item)
                for item in entries
            ]
            result[capability] = {
                "count": len(entries),
                "adapter_ids": ids[:_ID_LIST_PREVIEW],
            }
        else:
            result[capability] = entries
    return result


def _compact_route_list(value: Any) -> Any:
    """Fold a flat route list to a count plus a first few adapter ids."""

    if not isinstance(value, list):
        return value
    ids = [str(item.get("adapter_id")) for item in value if isinstance(item, dict)]
    return {"count": len(value), "adapter_ids": ids[:_ID_LIST_PREVIEW]}


_POLICY_VERDICT_KEYS = (
    "valid",
    "configured",
    "error",
    "model_settings_valid",
    "model_settings_error",
)
_WORKER_FINALIZATION_STATE_KEYS = ("ok", "status", "reason", "phase")


def fold_preflight_summary(report: Any, *, adapter_id: str | None) -> Any:
    """Fold ``repo_policy.build_preflight``'s output for a compact summary."""

    if not isinstance(report, dict):
        return report
    result = dict(report)
    source_graph = result.get("source_graph")
    if isinstance(source_graph, dict):
        folded_source_graph = dict(source_graph)
        refresh_job = folded_source_graph.get("refresh_job")
        if isinstance(refresh_job, dict) and "report" in refresh_job:
            folded_refresh_job = dict(refresh_job)
            folded_refresh_job["report"] = _fold_to_identity(refresh_job["report"])
            folded_source_graph["refresh_job"] = folded_refresh_job
        result["source_graph"] = folded_source_graph
    providers = result.get("providers")
    if isinstance(providers, list):
        result["providers"] = _compact_provider_status_map(providers, adapter_id=adapter_id)
    observability = result.get("provider_observability")
    if isinstance(observability, dict):
        folded_observability = dict(observability)
        for key in ("adapters", "providers"):
            rows = folded_observability.get(key)
            if isinstance(rows, list):
                rows = [
                    _compact_adapter_observability_row(item) if isinstance(item, dict) else item
                    for item in rows
                ]
                if adapter_id:
                    rows = [
                        row for row in rows
                        if isinstance(row, dict) and row.get("adapter_id") == adapter_id
                    ]
                folded_observability[key] = rows
        result["provider_observability"] = folded_observability
    route_contracts = result.get("provider_route_contracts")
    if isinstance(route_contracts, dict) and isinstance(route_contracts.get("route_families"), dict):
        folded_route_contracts = dict(route_contracts)
        folded_route_contracts["route_families"] = [
            _compact_route_family_row(family, contract)
            for family, contract in route_contracts["route_families"].items()
        ]
        result["provider_route_contracts"] = folded_route_contracts
    provider_summary = result.get("provider_summary")
    if isinstance(provider_summary, dict):
        folded_provider_summary = dict(provider_summary)
        if isinstance(folded_provider_summary.get("capability_exclusions"), dict):
            folded_provider_summary["capability_exclusions"] = _compact_capability_route_map(
                folded_provider_summary["capability_exclusions"]
            )
        if isinstance(folded_provider_summary.get("capability_launchable_routes"), dict):
            folded_provider_summary["capability_launchable_routes"] = _compact_capability_route_map(
                folded_provider_summary["capability_launchable_routes"]
            )
        if isinstance(folded_provider_summary.get("unavailable_routes"), list):
            folded_provider_summary["unavailable_routes"] = _compact_route_list(
                folded_provider_summary["unavailable_routes"]
            )
        if "route_status_questions" in folded_provider_summary:
            folded_provider_summary["route_status_questions"] = _fold_to_identity(
                folded_provider_summary["route_status_questions"]
            )
        result["provider_summary"] = folded_provider_summary
    policy = result.get("policy")
    if isinstance(policy, dict):
        result["policy"] = {key: policy.get(key) for key in _POLICY_VERDICT_KEYS}
    worker_finalization = result.get("worker_finalization")
    if isinstance(worker_finalization, dict):
        result["worker_finalization"] = {
            key: worker_finalization[key]
            for key in _WORKER_FINALIZATION_STATE_KEYS
            if key in worker_finalization
        }
    return result


_WORKFORCE_RANK_FULL_ROW_PREVIEW = 3
_WORKFORCE_RANK_EXCLUDED_ID_PREVIEW = 10


def _compact_compatible_candidate_row(item: dict[str, Any]) -> dict[str, Any]:
    """Reduce a lower-ranked compatible candidate to identity plus one score."""

    components = item.get("score_components")
    score = (
        components.get("evidence_weighted_success_rate")
        if isinstance(components, dict)
        else None
    )
    return {
        "worker_id": item.get("worker_id"),
        "adapter_id": item.get("adapter_id"),
        "model": item.get("model"),
        "score": score,
    }


def _compact_excluded_candidate_row(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "worker_id": item.get("worker_id"),
        "adapter_id": item.get("adapter_id"),
        "model": item.get("model"),
    }


def fold_workforce_rank_summary(result: Any) -> Any:
    """Fold ``manager_ai_tools.workforce_rank``'s output for a compact summary."""

    if not isinstance(result, dict):
        return result
    candidates = result.get("candidates")
    if not isinstance(candidates, list):
        return result
    folded = dict(result)
    compatible: list[Any] = []
    excluded: list[dict[str, Any]] = []
    reason_counts: dict[str, int] = {}
    for item in candidates:
        if not isinstance(item, dict):
            continue
        if item.get("excluded"):
            reasons = [str(reason) for reason in (item.get("exclusion_reasons") or [])]
            for reason in reasons:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
            excluded.append(item)
        else:
            compatible.append(item)
    folded["candidates"] = [
        item if index < _WORKFORCE_RANK_FULL_ROW_PREVIEW else _compact_compatible_candidate_row(item)
        for index, item in enumerate(compatible)
    ]
    folded["excluded_candidates"] = [
        _compact_excluded_candidate_row(item)
        for item in excluded[:_WORKFORCE_RANK_EXCLUDED_ID_PREVIEW]
    ]
    folded["excluded_candidates_by_reason"] = reason_counts
    return folded


def fold_latest_event_for_process_status(event: Any) -> Any:
    """Fold usage samples and other large event blocks for agent_task_status's summary."""

    if not isinstance(event, dict):
        return event
    result = dict(event)
    usage = result.get("usage")
    if isinstance(usage, dict) and isinstance(usage.get("usage_samples"), list):
        samples = usage["usage_samples"]
        size, digest = core._evidence_identity(samples)
        folded_usage = dict(usage)
        folded_usage["usage_samples"] = {
            "summarized": True,
            "count": len(samples),
            "bytes": size,
            "sha256": digest,
        }
        result["usage"] = folded_usage
    for key in ("semantic_edit_coverage", "evidence_record", "read_efficiency"):
        value = result.get(key)
        if isinstance(value, (dict, list)) and value:
            result[key] = _fold_blob_generic(value)
    # Core has already computed these summaries' identity. Drop only the redundant
    # field-name inventory; retain its original digest, bytes and every fact.
    for key in ("project_context", "worker_mcp_gate", "token_budget", "quality_gate"):
        value = result.get(key)
        if isinstance(value, dict) and value.get("summarized") is True and "keys" in value:
            result[key] = {name: fact for name, fact in value.items() if name != "keys"}
    # Named receipts contain repeatable manifests/registration, not live state.
    # Keep explicit unknown/observed flags, errors and operational facts visible.
    for key, facts in (
        ("review_automation", ("state", "chain_identity_sha256")),
        ("attempt_artifact_manifest", ("attempt_id", "artifact_count", "verified")),
        ("project_context_delivery", ("injected", "section_count", "bundle_bytes")),
    ):
        value = result.get(key)
        if not isinstance(value, dict) or not value or value.get("summarized") is True:
            continue
        receipt = _fold_to_identity(value)
        for name, fact in value.items():
            if (name in facts or isinstance(fact, bool) or fact is None
                    or name in ("status", "verdict", "reason", "error", "unknown_reason",
                                "telemetry_reason", "evidence_observed")):
                receipt[name] = fact
        result[key] = receipt
    return result


FIRST_FAILURE_COMMAND_CHARS = 512
FIRST_FAILURE_TAIL_LINES = 20
FIRST_FAILURE_TAIL_BYTES = 2_048
FIRST_FAILURE_FIELD_CHARS = 128
# command (<=512 chars, <=2 KiB) + tail (<=2 KiB) + a few short scalar fields.
FIRST_FAILURE_MAX_BYTES = 4_608
_VALIDATION_ROW_LISTS = ("commands", "results", "rows", "entries")


def _bounded_tail(text: str) -> str:
    """Last <=20 lines of ``text``, capped at 2,048 UTF-8 bytes on a character boundary."""

    raw = "\n".join(text.rstrip().splitlines()[-FIRST_FAILURE_TAIL_LINES:]).encode("utf-8", "replace")
    if len(raw) > FIRST_FAILURE_TAIL_BYTES:
        raw = raw[-FIRST_FAILURE_TAIL_BYTES:]
        while raw and (raw[0] & 0xC0) == 0x80:
            raw = raw[1:]
    return raw.decode("utf-8", "ignore")


def _pick_tail(*sources: Any) -> tuple[str, str | None]:
    # NF-2026-03209: a row's own ``failure_excerpt`` (the cause lines read from
    # the FULL output) beats every cut tail; ``tail_source`` is only reported.
    for source in sources:
        value = source.get("failure_excerpt") if isinstance(source, dict) else None
        if isinstance(value, str) and value.strip():
            return value.strip().encode("utf-8")[:FIRST_FAILURE_TAIL_BYTES].decode("utf-8", "ignore"), "failure_excerpt"
    # NF-2026-02084: the first failure-marker line (and its context) of either
    # stream beats an unrelated stderr line; the plain tail is the fallback.
    for label in ("stderr", "stdout"):
        for source in sources:
            value = source.get(f"{label}_tail") if isinstance(source, dict) else None
            excerpt = validation_failure_markers.failure_excerpt(value) if isinstance(value, str) else None
            if excerpt:
                return excerpt.encode("utf-8")[:FIRST_FAILURE_TAIL_BYTES].decode("utf-8", "ignore"), label
    for label in ("stderr", "stdout"):
        for source in sources:
            value = source.get(f"{label}_tail") if isinstance(source, dict) else None
            if isinstance(value, str) and value.strip():
                return _bounded_tail(value), label
    return "", None


def _command_text(*sources: Any) -> str:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("command", "declared_command", "argv"):
            value = source.get(key)
            if isinstance(value, (list, tuple)):
                value = " ".join(str(part) for part in value)
            if isinstance(value, str) and value.strip():
                return value.strip()[:FIRST_FAILURE_COMMAND_CHARS]
    return ""


def _short_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()[:FIRST_FAILURE_FIELD_CHARS]
    return None


def _exit_code(*sources: Any) -> int | None:
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("returncode", "exit_code"):
            value = source.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
    return None


def _validation_rows(event: Any) -> list[Any]:
    validation = event.get("validation") if isinstance(event, dict) else None
    if isinstance(validation, dict):
        for key in _VALIDATION_ROW_LISTS:
            if isinstance(validation.get(key), list):
                return validation[key]
        return []
    return validation if isinstance(validation, list) else []


def _first_failed_row(rows: list[Any]) -> dict[str, Any] | None:
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        timed_out = bool(row.get("timed_out"))
        stalled = bool(row.get("stalled"))
        code = row.get("returncode")
        if not timed_out and not stalled and code in (0, None):
            continue
        tail, tail_source = _pick_tail(row)
        error_text = row.get("error")
        if not tail and timed_out and isinstance(error_text, str) and error_text.strip():
            # NF-2026-02549: a quality-gate row carries no stream tails; its
            # typed ``error`` names the timeout limit.
            tail, tail_source = _bounded_tail(error_text), "error"
        failure: dict[str, Any] = {
            "command": _command_text(row),
            "index": index,
            "exit_code": _exit_code(row),
            "failure_class": _short_text(
                row.get("failure_class"),
                "validation_hung" if stalled else None,
                "timeout" if timed_out and row.get("kind") is not None else None,
                "timed_out" if timed_out else None,
            ),
            "tail": tail,
            "tail_source": tail_source,
        }
        if "timed_out" in row:
            failure["timed_out"] = timed_out
        if stalled:
            failure["reason"] = _short_text(row.get("failure_reason"))
        return failure
    return None


def _stored_provider_error(*sources: Any) -> dict[str, Any] | None:
    # NF-2026-01190: the bounded provider error the finalizer stored -- the
    # unsealed summary (error_code) or a sealed route error (code).
    for source in sources:
        value = source.get("provider_error") if isinstance(source, dict) else None
        if isinstance(value, dict) and value:
            return value
    return None


def _provider_error_code(record: dict[str, Any]) -> str:
    return _short_text(record.get("error_code"), record.get("code")) or ""


def _provider_error_class(record: dict[str, Any]) -> str:
    stored = _short_text(record.get("failure_class"))
    if stored is not None:
        return stored
    # Lazy: terminal_failure_classification owns the vocabulary and is heavy.
    # Machine fields only: a stored free-form message/detail is never read.
    from . import terminal_failure_classification

    return terminal_failure_classification.provider_failure_class(
        record.get("http_status"), _provider_error_code(record)
    )


def _provider_error_tail(record: dict[str, Any]) -> str:
    parts = ["provider_error"]
    status = record.get("http_status")
    if isinstance(status, int) and not isinstance(status, bool):
        parts.append(f"http_status={status}")
    code = _provider_error_code(record)
    if code:
        parts.append(f"code={code}")
    parts.append(f"class={_provider_error_class(record)}")
    line = " ".join(parts)
    return line.encode("utf-8")[:FIRST_FAILURE_TAIL_BYTES].decode("utf-8", "ignore")


def _blocker_reason_text(card: Any) -> str:
    """The card's terminal ``blocker_reason``, bounded like any other tail; ``""`` when absent."""

    value = card.get("blocker_reason") if isinstance(card, dict) else None
    return _bounded_tail(value) if isinstance(value, str) and value.strip() else ""


def _plain_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _terminal_is_earlier_attempt(terminal: Any, card: Any, request_id: str) -> bool:
    """True only on positive evidence that ``terminal`` was recorded by another attempt.

    The record's own ``request_id`` decides when it has one; otherwise its ``claim_epoch``
    against the card's current epoch. A record carrying neither (a forced terminalization)
    or a caller that names no request keeps today's answer: shown. NF-2026-03255.
    """

    if not request_id or not isinstance(terminal, dict):
        return False
    recorded = str(terminal.get("request_id") or "")
    if recorded:
        return recorded != request_id
    epoch = _plain_int(terminal.get("claim_epoch"))
    current = _plain_int(card.get("claim_epoch")) if isinstance(card, dict) else None
    return epoch is not None and current is not None and epoch < current


def first_failure_from_status(
    event: Any, card: Any, *, request_id: str = ""
) -> dict[str, Any] | None:
    """First failed validation command (declaration order) from the UNFOLDED event.

    Falls back to the failed row a finalize/validation failure stored in the
    card's ``terminal_failure.evidence.validation`` (NF-2026-02269: that is
    where finalization records it), then to the terminal record itself. Pure:
    reads stored records only and never re-runs anything. NF-2026-01190: a
    stored ``provider_error`` (terminal evidence, the terminal record, then the
    request's terminal event) supplies the typed class and, when no stream tail
    was stored, a one-line tail naming the provider status/code/class.
    NF-2026-03255: with ``request_id`` (the request being described) a terminal
    failure of an earlier attempt, and the card ``blocker_reason`` it left, are
    not this request's failure and are ignored.
    """

    failure = _first_failed_row(_validation_rows(event))
    if failure is not None:
        return failure
    terminal = card.get("terminal_failure") if isinstance(card, dict) else None
    blocker = _blocker_reason_text(card)
    if _terminal_is_earlier_attempt(terminal, card, str(request_id or "")):
        terminal, blocker = None, ""
    if not isinstance(terminal, dict) or not terminal:
        if _stored_provider_error(event) is None:
            if not blocker:
                return None
            # NF-2026-02480: only the card's terminal reason names the cause.
            return {
                "command": "",
                "index": None,
                "exit_code": None,
                "failure_class": None,
                "tail": blocker,
                "tail_source": "blocker_reason",
            }
        terminal = {}
    evidence = terminal.get("evidence") if isinstance(terminal.get("evidence"), dict) else {}
    failure = _first_failed_row(_validation_rows(evidence))
    if failure is not None:
        return failure
    provider_error = _stored_provider_error(evidence, terminal, event)
    tail, tail_source = _pick_tail(evidence, terminal)
    if not tail and provider_error is not None:
        tail = _provider_error_tail(provider_error)
        tail_source = "provider_error" if tail else None
    if not tail and blocker:
        tail, tail_source = blocker, "blocker_reason"
    failure = {
        "command": _command_text(evidence, terminal),
        "index": None,
        "exit_code": _exit_code(evidence, terminal),
        "failure_class": _short_text(
            _provider_error_class(provider_error) if provider_error is not None else None,
            evidence.get("failure_class"), terminal.get("category"),
            terminal.get("substatus"), terminal.get("reason"),
        ),
        "tail": tail,
        "tail_source": tail_source,
    }
    for source in (evidence, terminal):
        if "timed_out" in source:
            failure["timed_out"] = bool(source.get("timed_out"))
            break
    if failure["failure_class"] is None and failure.get("timed_out"):
        # NF-2026-02549: a stored timeout is never an untyped failure.
        failure["failure_class"] = "timeout"
    return failure


def _scalar_text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _canonical_texts(root: Any) -> dict[int, str]:
    """Canonical JSON text of every dict/list node, composed bottom-up (O(n))."""

    texts: dict[int, str] = {}

    def visit(node: Any) -> str:
        if isinstance(node, dict):
            items = sorted(((str(k), v) for k, v in node.items()), key=lambda kv: kv[0])
            text = "{" + ",".join(f"{_scalar_text(k)}:{visit(v)}" for k, v in items) + "}"
        elif isinstance(node, list):
            text = "[" + ",".join(visit(v) for v in node) + "]"
        else:
            return _scalar_text(node)
        texts[id(node)] = text
        return text

    visit(root)
    return texts


def _child_path(path: str, key: Any) -> str:
    if isinstance(key, int):
        return f"{path}[{key}]"
    text = str(key)
    if text.isidentifier():
        return f"{path}.{text}"
    return f"{path}[{json.dumps(text, ensure_ascii=False)}]"


def dedupe_repeated_subtrees(value: Any, min_bytes: int = 2048) -> Any:
    """Replace repeated dict/list subtrees >= ``min_bytes`` with ``same_as`` refs.

    Lossless: ``expand_same_as`` restores the input. The first occurrence in
    depth-first document order is kept whole; later identical copies become
    ``{"same_as": path, "sha256", "bytes"}``. The input is not mutated.
    """

    texts = _canonical_texts(value)
    seen: dict[str, str] = {}

    def walk(node: Any, path: str) -> Any:
        text = texts.get(id(node))
        if text is None:
            return node
        encoded = text.encode("utf-8")
        if len(encoded) >= min_bytes:
            earlier = seen.get(text)
            if earlier is not None:
                return {
                    "same_as": earlier,
                    "sha256": hashlib.sha256(encoded).hexdigest(),
                    "bytes": len(encoded),
                }
            seen[text] = path
        if isinstance(node, dict):
            return {k: walk(v, _child_path(path, k)) for k, v in node.items()}
        return [walk(v, _child_path(path, i)) for i, v in enumerate(node)]

    return walk(value, "$")


def _is_ref(node: Any) -> bool:
    return (
        isinstance(node, dict)
        and set(node) == {"same_as", "sha256", "bytes"}
        and isinstance(node["same_as"], str)
    )


def _resolve_path(root: Any, path: str) -> Any:
    node = root
    i = 1
    while i < len(path):
        if path[i] == ".":
            j = i + 1
            while j < len(path) and path[j] not in ".[":
                j += 1
            node = node[path[i + 1 : j]]
            i = j
        elif path[i + 1] == '"':
            key, end = json.JSONDecoder().raw_decode(path, i + 1)
            node = node[key]
            i = end + 1
        else:
            j = path.index("]", i)
            node = node[int(path[i + 1 : j])]
            i = j + 1
    return node


def expand_same_as(value: Any) -> Any:
    """Inverse of ``dedupe_repeated_subtrees``: restore the exact original value.

    Each ref names an earlier, non-ancestor path of the deduped input, so it is
    resolved against the input and the target is expanded recursively.
    """

    def build(node: Any, path: str) -> Any:
        if _is_ref(node):
            ref = node["same_as"]
            return build(_resolve_path(value, ref), ref)
        if isinstance(node, dict):
            return {k: build(v, _child_path(path, k)) for k, v in node.items()}
        if isinstance(node, list):
            return [build(v, _child_path(path, i)) for i, v in enumerate(node)]
        return node

    return build(value, "$")


# NF-2026-02093: a card with a rework and an accept reached 226 KB and a
# detail=full reply 195,000 chars, more than an MCP client accepts. The exact
# card stays exact while it fits CARD_BYTE_BUDGET; above it, old history entries
# and the heaviest evidence bodies fold to {sha256, bytes, spill_locator} with
# the exact canonical JSON kept in the output spill store.
CARD_BYTE_BUDGET = 64_000
CARD_HISTORY_KEEP = 3
_CARD_FOLD_PASSES = (2048, 256, 0)
_CARD_BOUND_RESERVE = 1024
_CARD_FOLD_DEPTH = 6
_CARD_UNBOUNDED_KEYS = frozenset(
    {"task_id", "status", "title", "topic", "created_at", "updated_at", "card_bound"}
)


def _compact_len(value: Any) -> int:
    text = json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    return len(text.encode("utf-8"))


def _is_folded(node: Any) -> bool:
    return isinstance(node, dict) and node.get("summarized") is True and "sha256" in node


def _spill_fold(value: Any, repo: Any) -> dict[str, Any]:
    """Spill ``value``'s canonical JSON and return its ``{sha256, bytes}`` stand-in."""

    size, digest = core._evidence_identity(value)
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    folded: dict[str, Any] = {"summarized": True, "bytes": size, "sha256": digest}
    receipt = output_spill_store.try_spill_text(text, repo=repo)
    if isinstance(receipt, output_spill_store.SpillReceipt):
        folded["spill_locator"] = receipt.locator
    else:
        folded["spill_unavailable"] = receipt.reason
    return folded


def retrieve_folded(locator: str, *, repo: Any) -> Any:
    """Exact value a ``spill_locator`` stand-in replaced (digest-verified)."""

    return json.loads(output_spill_store.retrieve_text(locator, repo=repo))


def _heavy_leaves(
    node: Any, path: tuple[Any, ...], threshold: int, found: list[tuple[int, tuple[Any, ...]]]
) -> bool:
    """Collect nodes >= ``threshold`` bytes that have no heavy descendant."""

    if not isinstance(node, (dict, list, str)) or _is_folded(node):
        return False
    size = _compact_len(node)
    if size < threshold:
        return False
    heavy_child = False
    if len(path) < _CARD_FOLD_DEPTH and not isinstance(node, str):
        children = node.items() if isinstance(node, dict) else enumerate(node)
        for key, child in children:
            if _heavy_leaves(child, (*path, key), threshold, found):
                heavy_child = True
    if not heavy_child:
        found.append((size, path))
    return True


def _node_at(root: Any, path: tuple[Any, ...]) -> Any:
    for key in path:
        root = root[key]
    return root


def bound_task_card(card: dict[str, Any], *, repo: Any, budget: int = CARD_BYTE_BUDGET) -> dict[str, Any]:
    """Return ``card`` unchanged when it fits ``budget`` bytes, else a bounded copy.

    Over budget, history older than the last ``CARD_HISTORY_KEEP`` entries folds
    into one spilled stand-in, then the largest evidence bodies fold one by one
    until the compact card fits. Identity keys are never folded. ``card_bound``
    records the accounting; ``over_budget`` is set if the unfoldable part alone
    exceeds the budget.
    """

    original = _compact_len(card)
    if original <= budget:
        return card
    result = copy.deepcopy(card)
    target = budget - _CARD_BOUND_RESERVE
    history_folded = 0
    folded_nodes = 0
    history = result.get("history")
    if isinstance(history, list) and len(history) > CARD_HISTORY_KEEP:
        old = history[:-CARD_HISTORY_KEEP]
        stub = _spill_fold(old, repo)
        stub["count"] = len(old)
        result["history"] = [stub, *history[-CARD_HISTORY_KEEP:]]
        history_folded = len(old)
    total = _compact_len(result)
    for threshold in _CARD_FOLD_PASSES:
        if total <= target:
            break
        found: list[tuple[int, tuple[Any, ...]]] = []
        for key in sorted(result, key=str):
            if key in _CARD_UNBOUNDED_KEYS:
                continue
            if threshold:
                _heavy_leaves(result[key], (key,), threshold, found)
            elif isinstance(result[key], (dict, list, str)) and not _is_folded(result[key]):
                found.append((_compact_len(result[key]), (key,)))
        found.sort(key=lambda item: (-item[0], [str(part) for part in item[1]]))
        for size, path in found:
            if total <= target:
                break
            stub = _spill_fold(_node_at(result, path), repo)
            stub_size = _compact_len(stub)
            if stub_size >= size:
                continue
            _node_at(result, path[:-1])[path[-1]] = stub
            total -= size - stub_size
            folded_nodes += 1
    result["card_bound"] = {
        "budget": budget,
        "original_bytes": original,
        "history_entries_folded": history_folded,
        "folded_nodes": folded_nodes,
        "retrieve": "retrieve_text(spill_locator, repo=<same repository root>) returns the exact folded JSON",
    }
    bounded = _compact_len(result)
    result["card_bound"]["bounded_bytes"] = bounded
    if bounded > budget:
        result["card_bound"]["over_budget"] = True
    return result


def bound_full_task_reply(result: Any, *, repo: Any, budget: int = CARD_BYTE_BUDGET) -> Any:
    """Bound a ``task_show detail=full`` envelope; an in-budget reply is untouched."""

    stdout = result.get("stdout") if isinstance(result, dict) else None
    if not isinstance(stdout, str) or len(stdout.encode("utf-8")) <= budget:
        return result
    try:
        card = json.loads(stdout)
    except ValueError:
        return result
    if not isinstance(card, dict):
        return result
    rendered = dict(result)
    bounded = bound_task_card(card, repo=repo, budget=budget)
    rendered["stdout"] = json.dumps(bounded, ensure_ascii=False, default=str, separators=(",", ":"))
    rendered["bounded"] = True
    return rendered
