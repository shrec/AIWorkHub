"""Canonical task creation, extracted from ``core`` (NF-2026-02650).

``core.py`` sat 5 lines under the module size ratchet, so ``create_task`` and
its create-time payload readback ``_create_payload_from_card`` moved here
verbatim.  ``core`` re-binds both names, so ``core.create_task`` and
``core._create_payload_from_card`` are the identical objects and every caller
keeps using ``core.<name>``.

This module never imports ``core`` at import time (``core`` imports it).
``create_task`` re-binds each ``core`` module-level collaborator from the
``core`` module object on entry instead of importing it here, because the test
suite monkeypatches ``core`` and a name captured at import time would leave
those patches pointing at code this function no longer calls -- silently, with
the tests still green.
"""

from __future__ import annotations

from typing import Any, Mapping

__all__ = ["CREATE_TASK_SEAM_NAMES", "_create_payload_from_card", "create_task"]

# ``create_task``'s complete runtime free-variable set on ``core``.  ``Any``
# appears only in annotations, which are never evaluated, so it is resolved
# from this module's own import and is deliberately NOT re-bound; ``Mapping``
# is also used at runtime (``isinstance``), so it is re-bound like the rest.
CREATE_TASK_SEAM_NAMES: tuple[str, ...] = (
    "CODEX_RUNNER",
    "Mapping",
    "_TASK_IDENTITY_RE",
    "_TASK_ID_RE",
    "_WAVE_GOAL_BINDING_PENDING_EVENT",
    "_allowed_write_path_error",
    "_canonical_connect",
    "_canonical_result",
    "_canonical_write_gate",
    "_create_payload_from_card",
    "_lifecycle_error",
    "_lifecycle_state",
    "_live_manager_identity",
    "_manager_chat_session_origin",
    "_normalize_wave_goal_binding",
    "_review_target_callback_binding",
    "_task_context_query",
    "_task_create_warnings",
    "_valid_origin_thread_id",
    "_verify_coordinator_capability",
    "_wave_goal_binding_preflight_refusal",
    "apply_wave_goal_binding",
    "bounded_strings",
    "callback_store",
    "card_scope_warnings",
    "card_test_scope_warnings",
    "create_time_runner_route_warnings",
    "datetime",
    "fnmatch",
    "json",
    "repo_root",
    "resolve_create_time_runner",
    "sqlite3",
    "task_plan",
    "task_store",
    "timezone",
)


def _forward_slash_entries(values: Any) -> Any:
    """A path list with one separator, ``/``: only an entry containing a backslash changes.

    A non-list passes through unchanged so ``bounded_strings`` refuses it exactly as before.
    """
    if not isinstance(values, list):
        return values
    return [
        item.replace("\\", "/") if isinstance(item, str) and "\\" in item else item
        for item in values
    ]


def _coordinator_runner_refusal(runner: str) -> dict[str, Any]:
    """The one refusal for a card aimed at the coordinator runner, create and validate_only alike."""
    from . import core as _core  # lazy: create_task rebinds the seam names, so the module has no _core

    result = _core._lifecycle_error("worker_runner_required:coordinator_codex_forbidden", 2)
    result.update({
        "received_runner": runner,
        "contract_hint": (
            "Use the selected workforce decision's launch_contract.runner for both "
            "task_create and agent_launch_task. The exact runner 'codex' is the "
            "manager identity and cannot own or claim worker cards."
        ),
    })
    return result


def _create_receipt_notes(
    result: dict[str, Any],
    *,
    warnings: list[Any],
    validation_normalization: list[Any],
    validation_auto_appended: list[Any],
) -> None:
    """The advisory notes a create answers with; an identical retry answers with the same ones.

    Each field is written only when non-empty, as create has always written them.
    """
    if validation_normalization:
        result["validation_normalization"] = validation_normalization
    if validation_auto_appended:  # NF-2026-02780: rows already in the stored validation
        result["validation_auto_appended"] = validation_auto_appended
    if warnings:
        result["warnings"] = warnings


def _create_payload_from_card(existing_card: Mapping[str, Any]) -> dict[str, Any]:
    """The create-time contract payload an existing card reads back as."""
    from . import host_validation_stage, manager_card_amend, quality_evidence
    existing_context = existing_card.get("project_context")
    if not isinstance(existing_context, dict):
        existing_context = {}
    return {
        "title": str(existing_card.get("title") or ""),
        "runner": str(existing_card.get("runner") or ""),
        "topic": str(existing_card.get("topic") or ""),
        "objective": str(existing_card.get("objective") or ""),
        "evidence": manager_card_amend.normalize_evidence(existing_card.get("evidence")),
        "acceptance": existing_card.get("acceptance") or [],
        "read_only": existing_card.get("read_only") is True,
        "allowed_writes": existing_card.get("allowed_writes") or [],
        "forbidden": existing_card.get("forbidden") or [],
        "required_outputs": existing_card.get("required_outputs") or [],
        "allow_empty_required_outputs": (
            existing_card.get("allow_empty_required_outputs") or []
        ),
        "allow_unchanged_required_outputs": (
            existing_card.get("allow_unchanged_required_outputs") or []
        ),
        "validation": existing_card.get("validation") or [],
        "validation_roles": existing_card.get("validation_roles") or [
            quality_evidence.VALIDATION_ROLE_GENERIC
            for _ in (existing_card.get("validation") or [])
        ],
        "work_kind": str(
            existing_card.get("work_kind")
            or quality_evidence.WORK_KIND_GENERIC
        ),
        # The DECLARED tier. ``declared_risk_tier`` is stored only when the
        # declared tier differs from the effective one (a declared tier raised
        # to the derived floor), so it is read first. Otherwise: a card this
        # module derived carries origin "derived" and was never declared, so it
        # reads back as None; a card written before create-time derivation
        # carries no origin at all and keeps the original behaviour exactly.
        "risk_tier": (
            str(existing_card.get("declared_risk_tier") or "").strip().lower()
            or (
                None
                if str(existing_card.get("risk_tier_origin") or "").strip().lower()
                == "derived"
                else (
                    str(existing_card.get("risk_tier") or "").strip().lower() or None
                )
            )
        ),
        # Read back the DECLARED difficulty, mirroring requested_payload. A
        # card created without one, or written before the field existed,
        # carries none and reads back as None.
        "difficulty": (
            str(existing_card.get("difficulty") or "").strip().lower() or None
        ),
        "skill_task_family": str(
            existing_card.get("skill_task_family") or ""
        ),
        "skill_stage": str(existing_card.get("skill_stage") or ""),
        "skill_triggers": list(existing_card.get("skill_triggers") or []),
        "skill_applicability": list(
            existing_card.get("skill_applicability") or []
        ),
        "skill_path_scope": str(existing_card.get("skill_path_scope") or ""),
        "priority": str(existing_card.get("priority") or "normal"),
        "task_type": str(existing_context.get("task_type") or "code"),
        "depends_on": existing_card.get("depends_on") or [],
        "read_first": existing_card.get("read_first") or [],
        **{key: existing_card.get(key) or [] for key in ("read_roots", "deny_read")},
        "materialize": existing_card.get("materialize") or [],
        "checkout": existing_card.get("checkout") or "sparse",
        "immutable_inputs": existing_card.get("immutable_inputs") or [],
        "max_live_tokens": (
            (existing_card.get("token_budget") or {}).get("cap_tokens")
            if isinstance(existing_card.get("token_budget"), dict)
            else None
        ),
        "blind": existing_context.get("blind") is True,  # NF-2026-03051
        **{key: existing_card.get(key) for key in (
            "template_provenance", "wave_goal_binding", "resource_class",
            *host_validation_stage.HOST_FIELDS)},
    }


def immutable_input_violations(
    repo: Any, entries: Any, declared_outputs: Any = (), has_depends_on: bool = False
) -> list[tuple[str, str]]:
    """``(entry, reason)`` for each immutable_inputs entry that can never be a workspace input.

    NF-2026-00529: an entry is a repository-relative path. A provenance marker
    such as ``canonical_head=<sha>``, an absolute path or one that climbs out
    with ``..`` is not a path at all; a file that is neither in the canonical
    repo nor covered by the card's own allowed_writes/required_outputs is only
    acceptable when the card declares ``depends_on`` (a sibling may produce it).
    Coverage is the worker scope gate's own matcher, imported not restated.
    """
    from pathlib import Path, PurePosixPath, PureWindowsPath

    from . import worker_workspace

    declared = [str(item) for item in declared_outputs if isinstance(item, str) and item.strip()]
    try:
        base: Path | None = Path(repo).resolve()
    except OSError:
        base = None
    found: list[tuple[str, str]] = []
    for raw in entries:
        entry = str(raw)
        rel = entry.strip().replace("\\", "/")
        if "=" in rel:
            reason = "not_a_repository_path:contains_equals"
        elif (
            not rel
            or "\x00" in rel
            or PurePosixPath(rel).is_absolute()
            or PureWindowsPath(rel).is_absolute()
            or PureWindowsPath(rel).drive
        ):
            reason = "not_repository_relative:absolute_or_empty"
        elif ".." in rel.split("/"):
            reason = "escapes_repository:parent_segment"
        elif has_depends_on or any(ch in rel for ch in "*?["):
            continue
        else:
            try:
                present = base is not None and (base / rel).exists()
            except OSError:
                present = False
            try:
                written = bool(declared) and worker_workspace._matches(rel, declared)
            except (worker_workspace.WorkspaceError, ValueError):
                written = False
            if present or written:
                continue
            reason = "missing_in_repo_and_not_produced_by_card"
        found.append((entry, reason))
    return found


def _dependency_declared_writes(dependency_ids: Any, connect: Any) -> list[str]:
    """required_outputs and allowed_writes of the live ``depends_on`` cards (NF-2026-03252).

    ``dependency_ids`` is the normalized ``depends_on`` list and ``connect`` the
    task-store connection factory creation itself uses to validate it (passed in
    because ``create_task`` re-binds its ``core`` collaborators per call).  An
    unknown, archived or unreadable dependency contributes nothing, so a path
    only it could create stays refused as missing.
    """
    import json as _json
    import sqlite3 as _sqlite3

    from . import task_store as _task_store

    if not dependency_ids:
        return []
    declared: list[str] = []
    try:
        conn = connect()
    except _task_store.TaskStoreError:
        return []
    try:
        for dependency_id in dependency_ids:
            row = conn.execute(
                "SELECT card_json, archived_at FROM tasks WHERE task_id=?", (dependency_id,)
            ).fetchone()
            if row is None or str(row["archived_at"] or "").strip():
                continue
            try:
                dependency_card = _json.loads(row["card_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(dependency_card, dict):
                continue
            for key in ("required_outputs", "allowed_writes"):
                values = dependency_card.get(key)
                if isinstance(values, list):
                    declared.extend(item for item in values if isinstance(item, str))
    except _sqlite3.Error:
        return []
    finally:
        conn.close()
    return declared


def create_task(
    task_id: str,
    title: str,
    runner: str,
    topic: str,
    objective: str,
    acceptance: list[str],
    allowed_writes: list[str],
    forbidden: list[str] | None = None,
    required_outputs: list[str] | None = None,
    allow_empty_required_outputs: list[str] | None = None,
    allow_unchanged_required_outputs: list[str] | None = None,
    validation: list[str] | None = None,
    priority: str = "normal",
    callback_required: bool = True,
    task_type: str = "code",
    depends_on: list[str] | None = None,
    read_first: list[str] | None = None,
    immutable_inputs: list[str] | None = None,
    read_only: bool = False,
    max_live_tokens: int | None = None,
    work_kind: str = "generic",
    validation_roles: list[str] | None = None,
    risk_tier: str | None = None,
    difficulty: str | None = None,
    skill_task_family: str | None = None,
    skill_stage: str | None = None,
    skill_triggers: list[str] | None = None,
    skill_applicability: list[str] | None = None,
    skill_path_scope: str | None = None,
    template_provenance: Mapping[str, Any] | None = None,
    custom_template_escape: str | None = None,
    validation_exemption: str | None = None,
    apply_contract_patch: str | None = None,
    wave_goal_binding: Mapping[str, Any] | None = None,
    *,
    review_target_task_id: str | None = None,
    read_roots: list[str] | None = None,
    deny_read: list[str] | None = None,
    host_commands: list[list[str]] | None = None, host_sweep: Mapping[str, Any] | None = None,
    materialize: list[str] | None = None,
    checkout: str | None = None,
    evidence: str | None = None,
    resource_class: str | None = None,
    blind: bool | None = None,
    windows_host: bool | None = None,
    validate_only: bool = False,
) -> dict[str, Any]:
    """Create one new canonical task card for the verified manager chat.

    Identity, callback provider, and origin thread are derived from the live
    manager route.  They are intentionally not caller-controlled parameters.
    Existing task ids are never overwritten.

    ``callback_required`` controls whether creation must fail closed until a
    callback-capable manager route is observed. Polling-only cards may be
    created while that route is pending. ``depends_on`` (optional) names other task_ids in the same repo that must
    reach the ``finished`` lifecycle state before this card is DAG-ready (see
    ``task_plan.py``). Omitting it (the default, ``None``) is identical to the
    pre-DAG behavior: an empty dependency list that never blocks readiness.

    ``apply_contract_patch`` (optional) is the sha256 digest of a contract
    patch a finalizer already published (``task_templates.build_contract_patch``
    / ``record_contract_patch``). It supplies
    ``allow_unchanged_required_outputs`` BY REFERENCE instead of asking the
    manager to retype paths that must match ``required_outputs`` and
    ``allowed_writes`` byte-for-byte. It is never applied automatically: the
    manager names the digest, and the resolved list then passes exactly the
    same ``validate_required_output_exceptions`` checks a typed list passes.
    Naming both a digest and an explicit list is refused rather than merged.

    ``wave_goal_binding`` (optional) is exactly ``{roadmap_id, goal_id,
    predecessor_task_id}``: this card replaces that predecessor as the named
    active wave goal's current task. It is stored on the card before the
    Roadmap is touched, is part of the idempotent create payload, and is
    never inferred when omitted. A foreign, missing or non-current predecessor
    refuses the create; the reply's ``wave_goal_binding.state`` is
    ``applied``, ``refused`` (a concurrent successor won) or ``pending`` (the
    reconciler repairs it from the durable card binding).

    ``difficulty`` (optional) is ``bounded``, ``standard`` or ``complex``: how
    much of the problem the objective already pins down. It is stored on the
    card as declared (``difficulty_origin`` ``declared``); omitting it stores
    ``None`` with origin ``undeclared`` and is never inferred. It only selects
    the worker's reasoning effort, never lowers the risk tier, and any other
    value is refused as ``invalid_difficulty``.

    ``review_target_task_id`` is internal (no MCP tool passes it): a system
    quality reviewer card names its target and inherits that target's
    callback route instead of the live one (NF-2026-01095). With no live
    manager identity, only a read-only, no-writes ``quality_review`` card
    whose target binding resolves runs under that route (NF-2026-02372);
    the write and capability gates still apply.

    The card's ``project_context`` field (built below from ``task_type``,
    ``topic`` and the objective) is validated at launch by
    ``project_context._validate_contract``. Besides ``required``,
    ``task_type``, ``source_graph``, ``session``, ``ai_memory`` and ``kb`` it
    accepts ``blind`` (bool, default false; any other type is refused as
    ``project_context.blind_must_be_bool``). A blind card's worker sees only
    its own contract (NF-2026-01010): the prompt carries no project-context
    section (no development rules, Source Graph excerpt, session, AI Memory
    or KB text; ``project_context_bytes`` 0), the launch receipt's
    ``project_context`` records ``blind_context_suppressed: true``, and the
    worker's AI Memory, KB and session tools refuse with
    ``blind_card_context_refused``; live Source Graph queries stay available.
    """
    from . import core as _core
    CODEX_RUNNER = _core.CODEX_RUNNER
    Mapping = _core.Mapping
    _TASK_IDENTITY_RE = _core._TASK_IDENTITY_RE
    _TASK_ID_RE = _core._TASK_ID_RE
    _WAVE_GOAL_BINDING_PENDING_EVENT = _core._WAVE_GOAL_BINDING_PENDING_EVENT
    _allowed_write_path_error = _core._allowed_write_path_error
    _canonical_connect = _core._canonical_connect
    _canonical_result = _core._canonical_result
    _canonical_write_gate = _core._canonical_write_gate
    _create_payload_from_card = _core._create_payload_from_card
    _lifecycle_error = _core._lifecycle_error
    _lifecycle_state = _core._lifecycle_state
    _live_manager_identity = _core._live_manager_identity
    _manager_chat_session_origin = _core._manager_chat_session_origin
    _normalize_wave_goal_binding = _core._normalize_wave_goal_binding
    _review_target_callback_binding = _core._review_target_callback_binding
    _task_context_query = _core._task_context_query
    _task_create_warnings = _core._task_create_warnings
    _valid_origin_thread_id = _core._valid_origin_thread_id
    _verify_coordinator_capability = _core._verify_coordinator_capability
    _wave_goal_binding_preflight_refusal = _core._wave_goal_binding_preflight_refusal
    apply_wave_goal_binding = _core.apply_wave_goal_binding
    bounded_strings = _core.bounded_strings
    callback_store = _core.callback_store
    card_scope_warnings = _core.card_scope_warnings
    card_test_scope_warnings = _core.card_test_scope_warnings
    create_time_runner_route_warnings = _core.create_time_runner_route_warnings
    datetime = _core.datetime
    fnmatch = _core.fnmatch
    json = _core.json
    repo_root = _core.repo_root
    resolve_create_time_runner = _core.resolve_create_time_runner
    sqlite3 = _core.sqlite3
    task_plan = _core.task_plan
    task_store = _core.task_store
    timezone = _core.timezone
    from .system_reviewer_identity import system_reviewer_identity
    identity = _live_manager_identity() or system_reviewer_identity(
        _review_target_callback_binding(review_target_task_id),
        review_target_task_id=review_target_task_id,
        topic=topic, read_only=read_only, allowed_writes=allowed_writes)
    if identity is None:
        return _lifecycle_error("manager_identity_required:task_create", 126)
    # Creation has no pre-existing card whose runner/topic could authorize the
    # write, so the normal card-scoped allowlist is inapplicable here.  Keep
    # the write gate, then require the verified manager capability directly.
    blocked = _canonical_write_gate("add-card")
    if blocked is not None:
        return blocked
    capability_ok, capability_reason = _verify_coordinator_capability(CODEX_RUNNER)
    if not capability_ok:
        return _lifecycle_error(capability_reason, 126)

    task_id = str(task_id or "").strip()
    runner = str(runner or "").strip()
    topic = str(topic or "").strip()
    title = str(title or "").strip()
    objective = str(objective or "").strip()
    priority = str(priority or "normal").strip().lower()
    task_type = str(task_type or "code").strip().lower()
    work_kind = str(work_kind or "generic").strip().lower()
    risk_tier = (
        str(risk_tier).strip().lower()
        if risk_tier is not None
        else None
    )
    difficulty = (
        str(difficulty).strip().lower()
        if difficulty is not None
        else None
    )
    if not _TASK_ID_RE.fullmatch(task_id):
        return _lifecycle_error("invalid_task_id", 2)
    if not _TASK_IDENTITY_RE.fullmatch(runner) or not _TASK_IDENTITY_RE.fullmatch(topic):
        return _lifecycle_error("invalid_runner_or_topic", 2)
    runner, route_error = resolve_create_time_runner(runner)
    if route_error is not None:
        return route_error
    coordinator_worker_runner = runner == CODEX_RUNNER
    # Validate-all-then-refuse over the closed vocabularies and limits the
    # server owns. Measured over 27 manager sessions: 66 of 221 creates were
    # refused, 39 of them on title/objective length, and the refusal was one
    # word for four causes ("invalid_title_or_objective") that named neither
    # the field nor the limit, so the manager found the boundary by re-sending
    # the whole ~5 KB card up to four times. Each check below is deterministic
    # on data already in hand; every violation is collected and returned in one
    # reply. ``stderr`` keeps the first violation's code (callers match on it)
    # and a length refusal names field, cause, length and limit exactly as
    # ``task_templates._bounded_text`` does.
    # ONE shared limit for both creation paths. These used to be two inline
    # numbers here (300/4000) beside ``task_templates.MAX_OBJECTIVE_LENGTH``'s
    # 2000 when measured (4000 now), so 18 of the 66 refusals were an objective the raw create
    # accepted and the template create refused -- the same text, two answers,
    # neither of them stating that a second limit existed. The constants now
    # live in exactly one module and both paths read them.
    from . import manager_card_amend, task_templates

    title_limit = task_templates.MAX_TITLE_LENGTH
    objective_limit = task_templates.MAX_OBJECTIVE_LENGTH
    allowed_priorities = task_templates.ALLOWED_PRIORITIES
    allowed_risk_tiers = task_templates.ALLOWED_RISK_TIERS
    allowed_difficulties = task_templates.ALLOWED_DIFFICULTIES
    allowed_task_types = ("code", "data_classification", "research")
    violations: list[dict[str, Any]] = []
    violation_extra: dict[str, Any] = {}

    def text_violation(field: str, value: str, limit: int) -> None:
        if not value:
            reason = f"invalid_{field}:empty"
        elif len(value) > limit:
            reason = f"invalid_{field}:too_long:{len(value)}_chars_exceeds_limit_{limit}"
        else:
            return
        violations.append({
            "code": f"invalid_title_or_objective:{reason}",
            "field": field,
            "length": len(value),
            "limit": limit,
        })

    title_warnings: list[dict[str, Any]] = []
    full_title = title
    title, original_title_length = task_templates.clip_title(title)
    if original_title_length is not None:
        prefixed = f"Full title: {full_title}\n\n{objective}"
        objective = prefixed if len(prefixed) <= objective_limit else objective
        title_warnings.append({
            "code": "title_truncated",
            "original_length": original_title_length,
            "limit": title_limit,
        })
    text_violation("title", title, title_limit)
    text_violation("objective", objective, objective_limit)
    violations.extend(manager_card_amend.evidence_violations(evidence))
    if priority not in allowed_priorities:
        violations.append({
            "code": "invalid_priority",
            "field": "priority",
            "received": priority[:80],
            "allowed": list(allowed_priorities),
        })
        violation_extra["allowed_priorities"] = list(allowed_priorities)
        violation_extra["received_priority"] = priority[:80]
    if risk_tier is not None and risk_tier not in allowed_risk_tiers:
        violations.append({
            "code": "invalid_risk_tier",
            "field": "risk_tier",
            "received": risk_tier[:80],
            "allowed": list(allowed_risk_tiers),
        })
        violation_extra["allowed_risk_tiers"] = list(allowed_risk_tiers)
        violation_extra["received_risk_tier"] = risk_tier[:80]
    if difficulty is not None and difficulty not in allowed_difficulties:
        violations.append({
            "code": "invalid_difficulty",
            "field": "difficulty",
            "received": difficulty[:80],
            "allowed": list(allowed_difficulties),
        })
        violation_extra["allowed_difficulties"] = list(allowed_difficulties)
        violation_extra["received_difficulty"] = difficulty[:80]
    if task_type not in allowed_task_types:
        violations.append({
            "code": "invalid_task_type",
            "field": "task_type",
            "received": task_type[:80],
            "allowed": list(allowed_task_types),
        })
        violation_extra["allowed_task_types"] = list(allowed_task_types)
        violation_extra["received_task_type"] = task_type[:80]
    if not isinstance(read_only, bool):
        violations.append({"code": "read_only_invalid", "field": "read_only"})
    if (
        max_live_tokens is not None
        and (
            isinstance(max_live_tokens, bool)
            or not isinstance(max_live_tokens, int)
            or not 1 <= max_live_tokens <= 100_000_000
        )
    ):
        violations.append({
            "code": "max_live_tokens_out_of_range",
            "field": "max_live_tokens",
            "limit": 100_000_000,
        })
    wave_binding, wave_binding_error = _normalize_wave_goal_binding(
        wave_goal_binding, task_id
    )
    if wave_binding_error:
        violations.append({"code": wave_binding_error, "field": "wave_goal_binding"})
    if violations:
        result = _lifecycle_error(str(violations[0]["code"]), 2)
        result.update(violation_extra)
        result["violations"] = violations
        result["violation_count"] = len(violations)
        result["limits"] = {"title": title_limit, "objective": objective_limit}
        return result

    from . import task_templates

    if (
        isinstance(validation, (list, tuple))
        and len(validation) > task_templates.MAX_PATHS_PER_FIELD
    ):
        return _lifecycle_error("invalid_validation", 2)
    if (
        isinstance(validation_roles, (list, tuple))
        and len(validation_roles) > task_templates.MAX_PATHS_PER_FIELD
    ):
        return _lifecycle_error("invalid_validation_roles", 2)

    try:
        task_templates.validate_custom_validation_roles(
            validation if validation is not None else [],
            validation_roles if validation_roles is not None else [],
        )
    except task_templates.TaskTemplateError as exc:
        return _lifecycle_error(str(exc), 2)

    # Approve the unchanged-output exception BY REFERENCE. 243 tasks ended on
    # required_output_unchanged / residual_contract_file_unchanged /
    # required_output_mismatch / required_output_zero_bytes, and only 32 of
    # 4,681 cards ever declared the exception -- because declaring it meant
    # retyping paths that must match required_outputs AND allowed_writes
    # byte-for-byte. A digest names the exact list the finalizer already
    # measured. Nothing is auto-applied: the manager passes the digest, and the
    # resolved list then faces the identical validation a typed list faces.
    applied_contract_patch: dict[str, Any] | None = None
    patch_digest = str(apply_contract_patch or "").strip()
    if patch_digest:
        if allow_unchanged_required_outputs:
            result = _lifecycle_error(
                "contract_patch_conflicts_with_explicit_list", 2
            )
            result["apply_contract_patch"] = patch_digest[:80]
            result["contract_hint"] = (
                "pass apply_contract_patch OR allow_unchanged_required_outputs, "
                "never both; the digest already names the exact measured list"
            )
            return result
        try:
            patch = task_templates.load_contract_patch(repo_root(), patch_digest)
        except task_templates.TaskTemplateError as exc:
            result = _lifecycle_error(f"invalid_contract_patch:{exc}", 2)
            result["apply_contract_patch"] = patch_digest[:80]
            return result
        patch_task_id = str(patch.get("task_id") or "")
        if patch_task_id and patch_task_id != task_id:
            result = _lifecycle_error(
                f"contract_patch_task_mismatch:{patch_task_id}", 2
            )
            result["apply_contract_patch"] = patch_digest[:80]
            return result
        allow_unchanged_required_outputs = list(
            patch.get("allow_unchanged_required_outputs") or []
        )
        applied_contract_patch = {
            "digest": patch_digest,
            "task_id": patch_task_id,
            "allow_unchanged_required_outputs": list(
                allow_unchanged_required_outputs
            ),
        }

    try:
        acceptance2 = bounded_strings(acceptance, "acceptance", required=True)
        writes2 = bounded_strings(_forward_slash_entries(allowed_writes), "allowed_writes")
        forbidden2 = bounded_strings(forbidden or [], "forbidden")
        outputs2 = bounded_strings(
            _forward_slash_entries(required_outputs or []), "required_outputs"
        )
        allow_empty_outputs2 = bounded_strings(
            _forward_slash_entries(allow_empty_required_outputs or []),
            "allow_empty_required_outputs",
        )
        allow_unchanged_outputs2 = bounded_strings(
            _forward_slash_entries(allow_unchanged_required_outputs or []),
            "allow_unchanged_required_outputs",
        )
        validation2 = bounded_strings(validation or [], "validation")
        validation_roles2 = bounded_strings(validation_roles or [], "validation_roles")
        read_first2 = bounded_strings(read_first or [], "read_first")
        immutable_inputs2 = bounded_strings(immutable_inputs or [], "immutable_inputs")
        # Lazy, like ``toolchain_authority`` below: creation must not widen
        # core's startup dependency surface.
        from .linux_read_roots import read_surface_fields, validate_read_surface
        read_roots2, deny_read2 = validate_read_surface(read_roots, deny_read, repo_root())
        from .card_read_roots import refuse_unseedable_read_roots
        refuse_unseedable_read_roots(read_roots2, repo_root=repo_root())
        from .worker_materialize import card_checkout_fields, validate_card_checkout
        materialize2, checkout2 = validate_card_checkout(materialize, checkout)
        from .host_validation_stage import HOST_FIELDS, card_host_fields  # NF-2026-02240, opt-in
        host_fields = card_host_fields(host_commands, host_sweep)
        from .host_heavy_slots import resource_class_fields  # NF-2026-03041, opt-in
        resource_fields = resource_class_fields(resource_class)
        if blind is not None and not isinstance(blind, bool):  # NF-2026-03051
            raise ValueError("project_context.blind_must_be_bool")
    except ValueError as exc:
        return {**_lifecycle_error(str(exc), 2), **getattr(exc, "fields", {})}
    # NF-2026-02999: a read_first path absent from the repository can never be
    # read, and read_first was add-only, so it used to force a supersede. Refused
    # here, in the one create path that template, direct and needfix_convert
    # cards all share, naming the path and creating no card. Unlike the
    # advisory ``contract_warnings`` below this is a refusal: nothing a sibling
    # card produces later makes a path the manager listed as *existing* readable.
    # A path this card's own allowed_writes covers is exempt: the card creates it.
    # NF-2026-03252: so is a path a depends_on card's required_outputs or
    # allowed_writes covers; that card is accepted before this one launches.
    from . import toolchain_authority as _read_first_authority

    missing_read_first = _read_first_authority.read_first_missing_entries(
        repo_root(), read_first2, writes2
    )
    if missing_read_first and depends_on:
        # Only a card that would be refused reads the task store here.
        try:
            dependency_ids = task_plan.normalize_depends_on(depends_on)
        except task_plan.TaskPlanError:
            dependency_ids = []  # the depends_on refusal is reported further on
        dependency_writes = _dependency_declared_writes(dependency_ids, _canonical_connect)
        if dependency_writes:
            missing_read_first = _read_first_authority.read_first_missing_entries(
                repo_root(), read_first2, writes2, dependency_writes
            )
    if missing_read_first:
        from .source_graph_target_suggest import nearest_paths as _nearest_paths
        nearest = {}
        for entry in missing_read_first:
            found = _nearest_paths(repo_root(), entry.split(":", 1)[0])
            if found:
                nearest[entry[:240]] = found
        return {
            **_lifecycle_error(f"read_first_path_missing:{missing_read_first[0][:240]}", 2),
            "read_first_missing": [entry[:240] for entry in missing_read_first],
            "nearest_paths": nearest,
        }
    if read_only:
        if writes2:
            return _lifecycle_error("read_only_allowed_writes_forbidden", 2)
        if outputs2:
            return _lifecycle_error("read_only_required_outputs_forbidden", 2)
        if allow_empty_outputs2 or allow_unchanged_outputs2:
            return _lifecycle_error("read_only_output_exceptions_forbidden", 2)
    elif not writes2 and not outputs2:
        return _lifecycle_error("read_only_declaration_required", 2)
    # NF-2026-01946: a card that writes the tool-use policy module also writes
    # every file rendered from it. Widened here, before any check reads
    # writes2, so preview, convert and direct create store one scope. A
    # template receipt hashes its exact expanded list, so it stays as bound.
    from .policy_derived_writes import expand_policy_derived_writes

    writes2, derived_writes2 = (
        expand_policy_derived_writes(writes2, read_only=read_only)
        if template_provenance is None
        else (writes2, [])
    )
    # NF-2026-02683: a module this card writes that is within
    # MODULE_DESTINATION_GRANT_HEADROOM_LINES of its limit gets one new module in
    # scope, so a worker that must move lines out has a destination without a
    # reject round-trip. Add-only, deduped, within MAX_PATHS_PER_FIELD and never a
    # forbidden path; applied here, before any check reads writes2, so every check,
    # the classified provenance and the stored card see one scope. A template
    # receipt hashes its exact list, so it stays as bound (like the derived writes).
    from .card_contract_advice import (
        MODULE_DESTINATION_GRANTS_KEY,
        _covers,
        _live_card_destination_names,
        declared_allowed_writes,
        module_destination_grants,
    )

    declared_writes2 = writes2
    destination_grants: list[dict[str, Any]] = []
    if template_provenance is None and not read_only:
        # NF-2026-02722: names other live cards already hold are taken too, so two
        # cards for one near-limit module never both get the same ``_extN`` file.
        for grant in module_destination_grants(
            repo_root(), writes2, _live_card_destination_names(repo_root(), task_id)
        ):
            granted_path = grant["granted_path"]
            if (
                len(writes2) >= task_templates.MAX_PATHS_PER_FIELD
                or granted_path in writes2
                or _covers(forbidden2, granted_path)
            ):
                continue
            writes2 = [*writes2, granted_path]
            destination_grants.append(grant)
    # NF-2026-02837: a tracked file that stores the sha256 of a file this card
    # writes must change with it, so it joins the scope here (add-only). One that
    # cannot join makes the card unwinnable, so creation refuses and names it.
    from . import digest_pin_dependents as digest_pins

    pin_dependents: dict[str, list[str]] = {}
    pin_scan_truncated: list[str] = []
    if template_provenance is None and not read_only:
        # A retry for an existing card rebuilds the scope stored at its create (the
        # provenance digest hashes it) and never re-widens, so reconcile_existing
        # decides it. An unreadable store takes the new-card path here; the
        # transaction below reports it and repeats this lookup with authority.
        try:
            stored_card = task_store.get_task(repo_root(), task_id)
        except (task_store.TaskStoreError, sqlite3.Error):
            stored_card = None
        widening = (
            digest_pins.widen_allowed_writes(repo_root(), writes2, forbidden2)
            if stored_card is None
            else digest_pins.stored_widening(stored_card, writes2)
        )
        if widening.refused_path is not None:
            return {
                **_lifecycle_error(
                    f"digest_pin_dependent_outside_allowed_writes:{widening.refused_path}", 2
                ),
                **widening.refusal_fields,
            }
        writes2 = widening.allowed_writes
        pin_dependents = widening.appended
        pin_scan_truncated = widening.truncation_causes
    # NF-2026-03068: flutter/dart cannot start in the Windows AppContainer, so a
    # validation row launching one is refused here, by index and head, naming the
    # argv to move to host_commands. Never moved silently: host_commands run
    # outside the sandbox, so that stays the author's explicit choice.
    unsupported_row = task_templates.windows_sandbox_unsupported_row(
        validation2, windows_host=windows_host
    )
    if unsupported_row is not None:
        return {
            **_lifecycle_error(unsupported_row["reason"], 2),
            "unsupported_validation_row": unsupported_row["row"],
            "move_to_host_commands": unsupported_row["move_to_host_commands"],
        }
    # A non-empty host_commands list is the card's measurement (host_commands_only);
    # host_sweep alone is not.
    if (
        task_type == "code"
        and (writes2 or outputs2)
        and not validation2
        and not host_fields.get("host_commands")
    ):
        return _lifecycle_error("code_task_validation_required", 2)
    # NF-2026-00735: an ``npm [--prefix <dir>] run <script>`` row whose
    # package.json declares no such script fails ``Missing script`` whatever
    # the worker changes. Refused here, before any card is written, for
    # template-created and direct cards alike; the check only reads the list,
    # so a template receipt's hashed validation stays exactly as bound.
    try:
        task_templates.check_validation_package_scripts(validation2, repo_root())
    except task_templates.TaskTemplateError as exc:
        return {**_lifecycle_error(str(exc), 2), **getattr(exc, "fields", {})}
    # NF-2026-02780: a required tests/**/test_*.py no validation row runs gets its
    # own pytest row (roles stay aligned). A template receipt hashes its exact
    # list, and an empty validation is an explicit exemption: both stay as bound.
    validation_auto_appended: list[str] = []
    if template_provenance is None and not read_only and validation2:
        validation2, validation_roles2, validation_auto_appended = (
            task_templates.with_required_test_validation(
                outputs2, validation2, validation_roles2
            )
        )
    # The gate above is opt-in twice over: it fires only for task_type "code",
    # and only when the card has a write scope.  A "research" or
    # "data_classification" card with the same write scope declared zero
    # validation, ran zero tests, and still reached review_ready carrying
    # nothing_measured -- which the reviewer short-circuit deliberately does
    # not treat as a failure.  Close that by requiring every card to either
    # declare validation or carry one explicit named exemption.
    try:
        validation_exemption2 = task_templates.resolve_validation_exemption(
            validation=validation2,
            read_only=read_only,
            allowed_writes=writes2,
            required_outputs=outputs2,
            declared=validation_exemption,
            host_commands=host_fields.get("host_commands"),  # NF-2026-03068
        )
    except task_templates.TaskTemplateError as exc:
        result = _lifecycle_error(str(exc), 2)
        result["allowed_validation_exemptions"] = list(
            task_templates.VALIDATION_EXEMPTIONS
        )
        return result
    from . import quality_evidence

    try:
        # NF-2026-03072: on a host-commands-only card the roles align with
        # host_commands; a card that declares none keeps storing [].
        host_roles_omitted = not validation2 and not validation_roles2
        work_kind, validation_roles2 = quality_evidence.normalize_behavioral_contract(
            work_kind,
            quality_evidence.behavioral_contract_rows(
                {
                    "validation": validation2,
                    "host_commands": host_fields.get("host_commands"),
                    "work_kind": work_kind,
                }
            ),
            validation_roles2,
        )
        if host_roles_omitted:
            validation_roles2 = []
    except ValueError as exc:
        result = _lifecycle_error(str(exc), 2)
        result["allowed_work_kinds"] = list(quality_evidence.WORK_KINDS)
        result["allowed_validation_roles"] = list(
            quality_evidence.VALIDATION_ROLES
        )
        return result

    # Risk tier at CREATE, not only at accept.
    #
    # The computation already existed but ran only in accept_review, against
    # the candidate diff: quality_evidence.derive_risk_signals over the changed
    # paths, folded by resolve_risk_profile into an effective tier. Every input
    # it needs is present here -- task_type, validation, and allowed_writes,
    # which IS the card's declared change set -- so the same two functions are
    # called on the same data, earlier. Nothing is re-implemented; a divergence
    # between the create-time and accept-time tier could only come from the
    # candidate touching paths outside its declared write scope, which the
    # write gate already refuses.
    #
    # A caller-declared tier is a floor, never a ceiling: resolve_risk_profile
    # is monotonic, so a declaration can raise the tier and can never lower the
    # floor the paths imply.
    declared_risk_tier = risk_tier
    try:
        risk_signals = quality_evidence.derive_risk_signals(
            {
                "task_type": task_type,
                "validation": validation2,
                "read_only": read_only,
            },
            writes2,
        )
        risk_tier = quality_evidence.resolve_risk_profile(
            declared_risk_tier or quality_evidence.RISK_LOW,
            signals=risk_signals,
        )["effective_tier"]
    except quality_evidence.MalformedConfigError as exc:
        return _lifecycle_error(f"invalid_risk_signals:{exc}", 2)
    risk_tier_origin = "declared" if declared_risk_tier is not None else "derived"
    # Difficulty is declared or absent, never derived: nothing at create time
    # can know how much of the problem the statement already pins down.
    difficulty_origin = "declared" if difficulty is not None else "undeclared"

    # Skill selection vocabulary. Closed sets shared with skill_registry; an
    # unknown token is refused here rather than silently matching nothing.
    from . import skill_registry as _skill_registry

    try:
        skill_task_family2 = (
            _skill_registry.validate_vocabulary_token(skill_task_family, "task_family")
            if skill_task_family is not None and str(skill_task_family).strip()
            else ""
        )
        skill_stage2 = (
            _skill_registry.validate_vocabulary_token(skill_stage, "stage")
            if skill_stage is not None and str(skill_stage).strip()
            else ""
        )
        skill_triggers2 = list(
            _skill_registry.validate_vocabulary_tokens(skill_triggers, "triggers")
        )
        skill_applicability2 = list(
            _skill_registry.validate_vocabulary_tokens(
                skill_applicability, "applicability"
            )
        )
    except _skill_registry.SkillRegistryError as exc:
        result = _lifecycle_error(f"invalid_skill_vocabulary:{exc.code}", 2)
        result["reason_detail"] = str(exc)[:200]
        result["allowed_skill_task_families"] = sorted(
            _skill_registry.SKILL_TASK_FAMILIES
        )
        result["allowed_skill_stages"] = sorted(_skill_registry.SKILL_STAGES)
        result["allowed_skill_triggers"] = sorted(_skill_registry.SKILL_TRIGGERS)
        result["allowed_skill_applicability"] = sorted(
            _skill_registry.SKILL_APPLICABILITY
        )
        return result
    skill_path_scope2 = str(skill_path_scope or "").strip()
    if skill_path_scope2:
        try:
            skill_path_scope2 = _skill_registry.validate_path_scope(skill_path_scope2)
        except _skill_registry.SkillRegistryError as exc:
            result = _lifecycle_error(f"invalid_skill_path_scope:{exc.code}", 2)
            result["reason_detail"] = str(exc)[:200]
            return result
    # Parse every validation command before persisting the card.  The worker
    # uses this exact fail-closed parser later, so accepting syntax here that
    # can never reach execution only burns a provider run before ending in
    # validation_failed.  Import lazily to keep core's startup dependency
    # surface unchanged.
    from . import launch_preflight, worker_workspace

    for output_index, output_pattern in enumerate(outputs2):
        try:
            normalized_output = worker_workspace._relative_repo_path(output_pattern)
            output_allowed = worker_workspace._matches(normalized_output, writes2)
        except worker_workspace.WorkspaceError as exc:
            result = _lifecycle_error(
                f"invalid_required_output_path:{exc}",
                2,
            )
            result.update({
                "required_output_index": output_index,
                "required_output": output_pattern[:240],
            })
            return result
        # NF-2026-00432: a directory entry can only end in the finalizer's
        # non_file_promotion_target after a full provider run.
        directory_refusal = launch_preflight.required_output_directory_refusal(
            repo_root(), output_pattern
        )
        if directory_refusal is not None:
            result = _lifecycle_error(directory_refusal, 2)
            result.update({
                "required_output_index": output_index,
                "required_output": output_pattern[:240],
                "contract_hint": launch_preflight.required_output_directory_hint(
                    directory_refusal
                ),
            })
            return result
        if not output_allowed:
            result = _lifecycle_error(
                f"required_output_not_allowed:{normalized_output}",
                2,
            )
            result.update({
                "required_output_index": output_index,
                "required_output": output_pattern[:240],
                "contract_hint": (
                    "required_outputs accepts repo-relative file paths or glob patterns only; "
                    "put prose requirements in acceptance"
                ),
            })
            return result

    def validate_required_output_exceptions(
        values: list[str],
        *,
        field: str,
        allow_required_glob_match: bool,
        allow_write_glob_match: bool,
    ) -> dict[str, Any] | None:
        for index, raw_path in enumerate(values):
            try:
                normalized = worker_workspace._relative_repo_path(raw_path)
            except worker_workspace.WorkspaceError as exc:
                result = _lifecycle_error(f"invalid_{field}:{exc}", 2)
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            if any(ch in normalized for ch in "*?["):
                result = _lifecycle_error(f"invalid_{field}:glob_forbidden", 2)
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            output_match = any(
                normalized == required
                or (
                    allow_required_glob_match
                    and fnmatch.fnmatchcase(normalized, required)
                )
                for required in outputs2
            )
            if not output_match:
                result = _lifecycle_error(
                    f"{field.removesuffix('s')}_not_in_required_outputs:{normalized}",
                    2,
                )
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
            write_match = any(
                normalized == allowed
                or (
                    allow_write_glob_match
                    and fnmatch.fnmatchcase(normalized, allowed)
                )
                for allowed in writes2
            )
            if not write_match:
                result = _lifecycle_error(
                    f"{field.removesuffix('s')}_not_in_allowed_writes:{normalized}",
                    2,
                )
                result.update({f"{field}_index": index, field: raw_path[:240]})
                return result
        return None

    exception_error = validate_required_output_exceptions(
        allow_empty_outputs2,
        field="allow_empty_required_outputs",
        allow_required_glob_match=True,
        allow_write_glob_match=True,
    )
    if exception_error is not None:
        return exception_error
    exception_error = validate_required_output_exceptions(
        allow_unchanged_outputs2,
        field="allow_unchanged_required_outputs",
        allow_required_glob_match=False,
        allow_write_glob_match=False,
    )
    if exception_error is not None:
        return exception_error

    for validation_index, validation_command in enumerate(validation2):
        try:
            worker_workspace.validation_argv(validation_command)
        except worker_workspace.WorkspaceError as exc:
            result = _lifecycle_error(
                f"invalid_validation_command:{exc}",
                2,
            )
            result.update({
                "validation_index": validation_index,
                "validation_command": validation_command[:240],
                "supported_validation_examples": [
                    "pytest -q tests/test_target.py",
                    "ruff check src/target.py tests/test_target.py",
                    "python3 -m pytest -q tests/test_target.py",
                    "python3 scripts/validate_target.py",
                ],
            })
            return result

    # Advisory canonical spelling for the declared command head.
    #
    # Measured: 5,793 declared validation commands use 12 first-token spellings
    # for three tools. The commands are NOT rewritten here, and that is
    # deliberate -- the declared command IS the acceptance evidence, and a card
    # expanded from a template carries a ``template_provenance`` whose
    # ``expanded_contract_digest`` hashes this exact validation list, so a
    # post-expansion rewrite would invalidate the card's own provenance at
    # launch. The canonical spelling is emitted at the point the command is
    # GENERATED (``task_templates`` now builds every command head from
    # ``CANONICAL_VALIDATION_PYTHON``), and reported here for a hand-written
    # command so the manager can see the divergence before it becomes 12
    # spellings of one route.
    #
    # NF-2026-01109: each entry also names ``executes_as``, the absolute
    # interpreter the lane will run (``validation_executes_as.executes_as_fields``).
    from . import validation_executes_as as executes_as_owner

    validation_normalization: list[dict[str, str]] = []
    validation_head_warnings: list[str] = []
    for validation_command in validation2:
        canonical = task_templates.canonical_validation_command(validation_command)
        if canonical != validation_command:
            validation_normalization.append({
                "declared": validation_command[:240],
                "canonical": canonical[:240],
                **executes_as_owner.executes_as_fields(validation_command, repo_root()),
            })
        validation_head_warnings.extend(
            task_templates.validation_command_head_warnings(validation_command)
        )
    for item in writes2:
        path_error = _allowed_write_path_error(item)
        if path_error is not None:
            return path_error
    from . import task_scope_contract

    scope_refusal = task_scope_contract.creation_scope_refusal(repo_root(), {
        "objective": objective,
        "validation": validation2,
        "allowed_writes": writes2,
        "required_outputs": outputs2,
        **(
            {"allow_empty_required_outputs": allow_empty_outputs2}
            if allow_empty_outputs2
            else {}
        ),
        **(
            {"allow_unchanged_required_outputs": allow_unchanged_outputs2}
            if allow_unchanged_outputs2
            else {}
        ),
        "read_first": read_first2,
        "immutable_inputs": immutable_inputs2,
        "forbidden": forbidden2,
    })
    if scope_refusal is not None:
        return scope_refusal

    # Name an unwinnable contract HERE, not one launch turn later.
    #
    # ``ProcessManager._preflight_card`` refuses these with
    # ``task_contract_unwinnable``; measured launch refusals it produced:
    # task_contract_unwinnable 16, workspace_required_input_missing 10,
    # required_outputs_invalid 7. Each was decidable from the card and the
    # repository at creation, and each first cost a claim, a launch turn and a
    # recovery decision.
    #
    # ``toolchain_authority.card_contract_missing_inputs`` is the CARD-PURE half
    # of the launcher's evaluation, split out so it can run here: the full
    # ``ToolchainAuthority.evaluate`` measured 15.0s per card on this repository
    # (13.5s of it resolving the sparse import closure), which no creation path
    # may spend; the split check is three filesystem stats (measured 0.003s).
    # Host capability (a missing ruff, an absent module, a sandbox lane) is
    # deliberately not consulted at all: it is repairable, the launcher repairs
    # it before judging, and the machine composing a card is not necessarily the
    # machine that will run it.
    #
    # ADVISORY, NOT A REFUSAL -- and that is a measured decision, not caution.
    # ``dependency_autolaunch`` classifies ``workspace_required_input_missing``
    # as TRANSIENT for a stated reason: "A sibling card's accept can promote the
    # file into the canonical tree, clearing it." A wave routinely declares a
    # card against a file an earlier card in the same wave produces, so refusing
    # at CREATE -- before any sibling has run -- would refuse cards that become
    # winnable, which is a strictly worse failure than the launch refusal it
    # replaces. Applied to this repository's 1,651 cards carrying validation, the
    # rule fires on 21 (1.3%); every one of them is named here at creation, and
    # the launcher keeps the authority to refuse.
    contract_warnings: list[str] = []
    contract_card_probe = {
        "task_type": task_type,
        "validation": validation2,
        "allowed_writes": writes2,
        "required_outputs": outputs2,
        "read_only": read_only,
        "read_first": read_first2,
        "immutable_inputs": immutable_inputs2,
    }
    try:
        # Lazy, like ``worker_workspace`` above: creation must not widen core's
        # startup dependency surface.
        from . import toolchain_authority as _toolchain_authority

        _missing_inputs = _toolchain_authority.card_contract_missing_inputs(
            repo_root(), contract_card_probe
        )
    except Exception:  # noqa: BLE001 - an unreadable repository never invents a warning
        _missing_inputs = ()
    contract_warnings = [f"{reason}:{token}" for token, reason in _missing_inputs]
    # NF-2026-03252: a materialize glob that seeds nothing is named here, in the
    # reply that carries contract_warnings. Advisory: a dependency may create it.
    from .worker_materialize import materialize_unseeded_entries

    try:
        materialize_unseeded_found = materialize_unseeded_entries(repo_root(), materialize2)
    except Exception:  # noqa: BLE001 - an unreadable repository never invents a warning
        materialize_unseeded_found = []
    allowed_writes_elsewhere_found = _task_create_warnings.allowed_writes_elsewhere(
        repo_root(), writes2
    )
    # NF-2026-02764: a forbidden glob is a read-deny for the worker as well, so
    # it over a declared input leaves the worker unable to read what it needs.
    from . import task_forbidden_overlap

    forbidden_overlap_warnings_found = task_forbidden_overlap.forbidden_overlap_warnings(
        repo_root(), forbidden2, read_first2, immutable_inputs2, materialize2, validation2
    )

    try:
        depends_on2 = task_plan.normalize_depends_on(depends_on)
    except task_plan.TaskPlanError as exc:
        return _lifecycle_error(str(exc), 2)
    # NF-2026-00529: an immutable_inputs entry that can never be a workspace
    # input (a provenance marker, an absolute or escaping path, or a file nothing
    # produces) blocks the worker at launch, so it is refused here instead.
    invalid_inputs = immutable_input_violations(
        repo_root(), immutable_inputs2, [*writes2, *outputs2], bool(depends_on2)
    )
    if invalid_inputs:
        return {
            **_lifecycle_error(
                f"immutable_inputs_invalid:{invalid_inputs[0][0][:240]}:{invalid_inputs[0][1]}", 2
            ),
            "immutable_inputs_invalid": [
                {"entry": entry[:240], "reason": reason} for entry, reason in invalid_inputs
            ],
        }

    # Codex routes expose ``thread_id`` while Claude's verified VS Code
    # manager descriptor exposes ``session_id``.  Both are exact originating
    # chat identities and must be persisted in the same canonical card field.
    # Requiring only thread_id made every valid Claude manager-created task
    # fail with the misleading Codex-specific route_pending error.
    candidate_origin_thread_id = str(
        identity.get("thread_id") or identity.get("session_id") or ""
    ).strip()
    uuid_origin = (
        candidate_origin_thread_id
        if _valid_origin_thread_id(candidate_origin_thread_id)
        else ""
    )
    chat_origin = "" if uuid_origin else _manager_chat_session_origin()
    # A Codex/Claude thread owns its card's callbacks; the seated Manager Chat
    # session is stamped only when no such thread was observed.
    origin_thread_id = uuid_origin or chat_origin
    provider = str(identity["provider"])
    route_state = str(identity.get("route_state") or "")
    inherited_route = _review_target_callback_binding(review_target_task_id)
    if inherited_route is not None:
        origin_thread_id, chat_origin, provider, route_state = inherited_route
    if callback_required and not origin_thread_id:
        provider_name = str(identity.get("provider") or "manager").strip().lower()
        missing_route = (
            "codex_thread_id_not_observed"
            if provider_name == "codex"
            else f"{provider_name}_origin_id_not_observed"
        )
        return _lifecycle_error(
            f"callback_route_pending:{missing_route}",
            126,
        )
    now = datetime.now(timezone.utc).isoformat()
    context_query = _task_context_query(
        title=title,
        topic=topic,
        objective=objective,
        acceptance=acceptance2,
        read_first=read_first2,
        immutable_inputs=immutable_inputs2,
        allowed_writes=writes2,
    )
    session_topic = title.encode("utf-8")[:128].decode("utf-8", errors="ignore").strip() or topic
    semantic_query = f"{title} {topic}".encode("utf-8")[:512].decode(
        "utf-8", errors="ignore"
    ).strip()
    card = {
        "schema_id": "aiworkhub.task_card.v1",
        "task_id": task_id,
        "title": title,
        "runner": runner,
        "topic": topic,
        "mode": "",
        "priority": priority,
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": objective,
        **manager_card_amend.evidence_card_fields(evidence),
        "origin_thread_id": origin_thread_id,
        "manager_chat_session_id": chat_origin,
        "coordinator_provider": provider,
        "callback_required": bool(callback_required),
        "callback_supported": bool(origin_thread_id),
        "manager_route_state": route_state,
        "acceptance": acceptance2,
        "read_only": read_only,
        "allowed_writes": writes2,
        "forbidden": forbidden2,
        "required_outputs": outputs2,
        **(
            {"allow_empty_required_outputs": allow_empty_outputs2}
            if allow_empty_outputs2
            else {}
        ),
        **(
            {"allow_unchanged_required_outputs": allow_unchanged_outputs2}
            if allow_unchanged_outputs2
            else {}
        ),
        "read_first": read_first2,
        **read_surface_fields(read_roots2, deny_read2),
        **card_checkout_fields(materialize2, checkout2), **host_fields, **resource_fields,
        "immutable_inputs": immutable_inputs2,
        "validation": validation2,
        "validation_roles": validation_roles2,
        # Why this card is allowed to reach review having measured nothing,
        # by name.  Absent whenever the card declares validation commands, so
        # a downstream reader can tell "exempt for a named reason" apart from
        # "nobody declared anything".  Deliberately NOT part of the
        # create-idempotency payload below: it is derived from read_only and
        # the write scope, which are already compared there, so stamping it
        # cannot turn a legitimate same-payload retry into a false conflict.
        **(
            {"validation_exemption": validation_exemption2}
            if validation_exemption2
            else {}
        ),
        "work_kind": work_kind,
        # Always present now: the tier is computed here from the declared write
        # scope rather than waiting for accept_review to discover it from the
        # candidate diff. ``risk_tier_origin`` says which of the two produced
        # the value, and ``risk_signals`` shows the exact observations behind
        # it, so a reader never has to guess whether a tier was declared.
        "risk_tier": risk_tier,
        "risk_tier_origin": risk_tier_origin,
        # The declared tier, stored only when it differs from the effective one
        # (a declared tier below the derived floor). The readback and the
        # create-idempotency comparison read this field first.
        **(
            {"declared_risk_tier": declared_risk_tier}
            if declared_risk_tier is not None and declared_risk_tier != risk_tier
            else {}
        ),
        "risk_signals": list(risk_signals),
        # The caller-declared difficulty, or None. It is never derived here:
        # ``difficulty_origin`` says whether the value was declared, so a reader
        # (the reasoning-effort policy included) can tell an undeclared card
        # from one that declared "standard".
        "difficulty": difficulty,
        "difficulty_origin": difficulty_origin,
        **({"skill_task_family": skill_task_family2} if skill_task_family2 else {}),
        **({"skill_stage": skill_stage2} if skill_stage2 else {}),
        **({"skill_triggers": skill_triggers2} if skill_triggers2 else {}),
        **(
            {"skill_applicability": skill_applicability2}
            if skill_applicability2
            else {}
        ),
        **({"skill_path_scope": skill_path_scope2} if skill_path_scope2 else {}),
        "depends_on": depends_on2,
        # The exact successor binding, stored before any Roadmap write and
        # never derived from this card's own title, topic or prose.
        **({"wave_goal_binding": wave_binding} if wave_binding is not None else {}),
        "token_budget": (
            {
                "schema_id": "aiworkhub.task_token_budget.v1",
                "cap_tokens": max_live_tokens,
                "enforcement": "live_when_provider_reports_usage",
            }
            if max_live_tokens is not None
            else None
        ),
        # ``project_context.blind`` (NF-2026-03051): written only when true, so a
        # card created without it keeps exactly the contract it always had.
        "project_context": {
            "required": True,
            "task_type": task_type,
            "source_graph": {
                "mode": "focus",
                "query": context_query,
                "budget": 48,
                "bundle_type": "explore",
                "required": task_type == "code",
            },
            "session": {"topic": session_topic, "limit": 8},
            "ai_memory": {"query": semantic_query, "limit": 5},
            "kb": {"query": semantic_query, "limit": 5},
            **({"blind": True} if blind is True else {}),
        },
    }

    # Only caller-controlled task semantics participate in idempotency.  The
    # manager route fields are runtime provenance and may legitimately change
    # after a transport restart, while the requested operation is still the
    # same create.  A same-id/different-payload retry remains a hard conflict.
    requested_payload = {
        "title": title,
        "runner": runner,
        "topic": topic,
        "objective": objective,
        "evidence": manager_card_amend.normalize_evidence(evidence),
        "acceptance": acceptance2,
        "read_only": read_only,
        # The declared scope only: reconcile compares declared_allowed_writes(existing_card).
        "allowed_writes": declared_writes2,
        "forbidden": forbidden2,
        "required_outputs": outputs2,
        "allow_empty_required_outputs": allow_empty_outputs2,
        "allow_unchanged_required_outputs": allow_unchanged_outputs2,
        "validation": validation2,
        "validation_roles": validation_roles2,
        "work_kind": work_kind,
        # The CALLER-declared tier, not the derived one. Idempotency compares
        # what was requested; a pre-existing card created before create-time
        # derivation carries no tier at all, and a same-payload retry of it must
        # still reconcile instead of failing as a payload conflict.
        "risk_tier": declared_risk_tier,
        # Declared difficulty as requested (None when the caller declared none),
        # compared against the readback of the stored card field.
        "difficulty": difficulty,
        "skill_task_family": skill_task_family2,
        "skill_stage": skill_stage2,
        "skill_triggers": skill_triggers2,
        "skill_applicability": skill_applicability2,
        "skill_path_scope": skill_path_scope2,
        "priority": priority,
        "task_type": task_type,
        "depends_on": depends_on2,
        "read_first": read_first2,
        **{"read_roots": read_roots2, "deny_read": deny_read2},
        **dict.fromkeys(HOST_FIELDS), **host_fields,
        "resource_class": resource_fields.get("resource_class"),  # NF-2026-03041
        "blind": blind is True,  # NF-2026-03051
        "materialize": materialize2,
        "checkout": checkout2,
        "immutable_inputs": immutable_inputs2,
        "max_live_tokens": max_live_tokens,
        # None for every caller that declares no binding, exactly as a card
        # written before this field existed reads back.
        "wave_goal_binding": wave_binding,
    }

    try:
        task_templates.reject_unchanged_public_test_outputs(
            allow_unchanged_outputs2, outputs2
        )
        if template_provenance is None:
            bound_provenance = task_templates.classify_task_card(
                allowed_writes=writes2,
                required_outputs=outputs2,
                validation=validation2,
                validation_roles=validation_roles2,
                work_kind=work_kind,
                read_only=read_only,
                read_first=read_first2,
                allow_unchanged_required_outputs=allow_unchanged_outputs2,
                custom_escape=custom_template_escape, read_roots=read_roots2,
            )
        else:
            # A bound provenance object carries the exact source card it was
            # expanded from; a plain JSON receipt (persisted or re-supplied)
            # does not, so authenticate that one against the actual card fields
            # this request would create rather than a caller-chosen expansion.
            # A writable card's authoritative minimality contract is implicit in
            # its expansion, so add it here before the embedded-contract
            # comparison; without it a genuine plain JSON receipt for a writable
            # template is wrongly rejected as a contract mismatch.
            requested_card = (
                None
                if hasattr(template_provenance, "expanded_card")
                else {
                    "allowed_writes": writes2,
                    "read_first": read_first2,
                    "read_only": read_only,
                    "required_outputs": outputs2,
                    "validation": validation2,
                    "validation_roles": validation_roles2,
                    "work_kind": work_kind,
                    **(
                        {}
                        if read_only
                        else {
                            "minimality_contract": (
                                task_templates.CANONICAL_MINIMALITY_CONTRACT
                            )
                        }
                    ),
                }
            )
            bound_provenance = task_templates.validate_template_provenance(
                template_provenance,
                expanded_card=requested_card, read_roots=read_roots2,
            )
            expected_digest = task_templates.expanded_contract_digest(
                {
                    "allowed_writes": writes2,
                    "required_outputs": outputs2,
                    "validation": validation2,
                    "validation_roles": validation_roles2,
                    "work_kind": work_kind,
                    "read_only": read_only,
                    "read_first": read_first2,
                }
            )
            if bound_provenance["expanded_contract_digest"] != expected_digest:
                raise task_templates.TaskTemplateError(
                    "template_expanded_digest_mismatch"
                )
    except task_templates.TaskTemplateError as exc:
        return _lifecycle_error(str(exc), 2)
    # NF-2026-00806: a writable card's authoritative minimality contract is part
    # of the expansion the receipt above authenticates, so persist it as a real
    # card field. Launch re-binds that embedded contract to the PERSISTED fields,
    # and omitting it rejected a genuine empty-required-outputs writable card as
    # ``required_outputs_invalid``. Mirror what the receipt actually hashed
    # rather than asserting a canonical value it never carried; a read-only
    # expansion hashes none, so inventing one would change its own digest.
    embedded_contract = bound_provenance.get("expanded_contract")
    embedded_minimality = (
        embedded_contract.get("minimality_contract")
        if isinstance(embedded_contract, Mapping)
        else None
    )
    if not read_only and isinstance(embedded_minimality, str) and embedded_minimality:
        card["minimality_contract"] = embedded_minimality
    # NF-2026-03091: an omitted read_first is stored as the template's own list
    # (the receipt hashed it), exactly as minimality is above. Both the card and
    # the idempotency payload take it, so an identical retry still reconciles.
    template_read_first = (
        embedded_contract.get("read_first")
        if isinstance(embedded_contract, Mapping)
        else None
    )
    if not read_first2 and isinstance(template_read_first, list) and template_read_first:
        card["read_first"] = list(template_read_first)
        requested_payload["read_first"] = list(template_read_first)
    card["template_provenance"] = bound_provenance
    if derived_writes2:
        card["allowed_writes_derived"] = derived_writes2
    if destination_grants:
        card[MODULE_DESTINATION_GRANTS_KEY] = destination_grants
    if pin_dependents:
        card[digest_pins.DEPENDENTS_KEY] = pin_dependents
    requested_payload["template_provenance"] = bound_provenance

    def reconcile_existing(existing_row: Any) -> dict[str, Any]:
        existing_raw = dict(existing_row)
        try:
            existing_card = json.loads(existing_raw["card_json"] or "{}")
        except (TypeError, json.JSONDecodeError):
            existing_card = {}
        if not isinstance(existing_card, dict):
            existing_card = {}
        # Preserve the stored columns before canonical_status projects the row
        # through card_json.  Those columns are authoritative when they name a
        # closed row, even if the embedded card still says pending.
        raw_status = str(existing_raw.get("status") or "").strip().lower()
        raw_worker_status = str(
            existing_raw.get("worker_status") or ""
        ).strip().lower()
        if (
            str(existing_raw.get("archived_at") or "").strip()
            or raw_status == "archived"
        ):
            raw_lifecycle = "archived"
        elif raw_status == "superseded" or raw_worker_status == "superseded":
            raw_lifecycle = "superseded"
        elif (
            raw_status in {"finished", "completed", "stale_already_done"}
            or raw_worker_status in {"done", "failed"}
        ):
            raw_lifecycle = "finished"
        else:
            projected = dict(existing_raw)
            projected["status"] = task_store.canonical_status(existing_raw)
            raw_lifecycle = _lifecycle_state(projected)
        existing_lifecycle = (
            raw_lifecycle
            if raw_lifecycle in {"finished", "archived", "superseded"}
            else _lifecycle_state(existing_card)
        )
        if existing_lifecycle in {"finished", "archived", "superseded"}:
            result = _canonical_result(
                ok=False,
                returncode=1,
                stderr=f"task_terminal:{existing_lifecycle}:{task_id}",
                command=["add-card", task_id],
            )
            result.update({
                "task_id": task_id,
                "created": False,
                "reconciled": False,
                "receipt_state": "existing_terminal",
                "terminal_state": existing_lifecycle,
            })
            return result
        existing_payload = _create_payload_from_card(existing_card)
        # NF-2026-02683/02837: compare the declared scope; create appended the
        # grants and the digest-pin dependents itself.
        existing_payload["allowed_writes"] = digest_pins.without_appended_dependents(
            declared_allowed_writes(existing_card), existing_card
        )
        if existing_payload == requested_payload:
            result = _canonical_result(
                ok=True,
                stdout=json.dumps(existing_card, ensure_ascii=False),
                command=["add-card", task_id],
            )
            result.update({
                "task_id": task_id,
                "created": False,
                "reconciled": True,
                "receipt_state": "existing_identical",
            })
            from .worker_materialize import checkout_create_warnings  # NF-2026-02553, advisory only
            _create_receipt_notes(
                result,
                warnings=[*title_warnings, *checkout_create_warnings(checkout2, repo_root())],
                validation_normalization=validation_normalization,
                validation_auto_appended=validation_auto_appended,
            )
            if existing_card.get(MODULE_DESTINATION_GRANTS_KEY):
                result[MODULE_DESTINATION_GRANTS_KEY] = existing_card[
                    MODULE_DESTINATION_GRANTS_KEY
                ]
            result[digest_pins.DEPENDENTS_KEY] = (
                existing_card.get(digest_pins.DEPENDENTS_KEY) or {}
            )
            if pin_scan_truncated:
                result[digest_pins.SCAN_TRUNCATED_KEY] = pin_scan_truncated
            if wave_binding is not None:
                # A retry after an interrupted cross-store write converges on
                # the same verdict; an applied binding is never applied twice.
                result["wave_goal_binding"] = apply_wave_goal_binding(
                    repo_root(), task_id
                )
            return result
        differing_fields = sorted(
            key for key, value in requested_payload.items()
            if existing_payload.get(key) != value
        )
        result = _canonical_result(
            ok=False,
            returncode=1,
            stderr=f"task_already_exists:{task_id}",
            command=["add-card", task_id],
        )
        result.update({
            "task_id": task_id,
            "created": False,
            "reconciled": False,
            "conflict_fields": differing_fields,
        })
        return result

    if validate_only:
        # The coordinator-runner refusal needs no store, so a preview refuses
        # exactly what create refuses instead of answering "validated" first.
        if coordinator_worker_runner:
            return _coordinator_runner_refusal(runner)
        # Every check above has run and passed. Nothing below is decided here:
        # existence of the id, sibling/external dependencies and a wave binding
        # that moves after a first create are all judged against the store, so
        # an identical resend of an existing card must not be refused by them.
        return {
            "ok": True,
            "task_id": task_id,
            "created": False,
            "receipt_state": "validated",
        }

    # Read-only and before any write: a binding that cannot apply refuses the
    # create instead of persisting a card whose goal pointer never moves.
    wave_binding_refusal = (
        _wave_goal_binding_preflight_refusal(wave_binding, task_id)
        if wave_binding is not None
        else None
    )
    command = ["add-card", task_id]
    try:
        conn = _canonical_connect()
    except task_store.TaskStoreError as exc:
        return _canonical_result(ok=False, returncode=1, stderr=str(exc), command=command)
    try:
        callback_store.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing_row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if existing_row is not None:
            conn.rollback()
            return reconcile_existing(existing_row)
        if coordinator_worker_runner:
            conn.rollback()
            return _coordinator_runner_refusal(runner)
        if wave_binding_refusal is not None:
            # Decided only for a NEW card: an identical retry of an existing
            # card reconciled above and reports its own recorded verdict.
            conn.rollback()
            return wave_binding_refusal
        if depends_on2:
            existing_cards: dict[str, dict[str, Any]] = {}
            for row in conn.execute(
                "SELECT task_id, card_json, archived_at, worker_status FROM tasks"
            ):
                try:
                    existing_card = json.loads(row["card_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    existing_card = {}
                if not isinstance(existing_card, dict):
                    existing_card = {}
                if str(row["archived_at"] or "").strip():
                    existing_card["archived_at"] = str(row["archived_at"])
                    existing_card["status"] = "archived"
                    # archive_task never rewrites worker_status, so the row
                    # column is the prior state that decides whether the
                    # archived card's work landed (task_plan owns the rule).
                    existing_card["worker_status"] = str(row["worker_status"] or "")
                existing_cards[row["task_id"]] = existing_card
            existing_edges, invalid_ids = task_plan.existing_edges_from_cards(existing_cards)
            try:
                task_plan.validate_new_dependency_edge(
                    task_id, depends_on2, existing_edges, invalid_ids=invalid_ids,
                    archived_unsatisfied=task_plan.archived_unsatisfied_ids(existing_cards),
                )
            except task_plan.TaskPlanError as exc:
                conn.rollback()
                return _canonical_result(ok=False, returncode=2, stderr=str(exc), command=command)
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,mode,status,worker_status,priority,objective,card_json,created_at,updated_at,origin_thread_id,archived_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?, '')",
            (
                task_id, runner, topic, "", "pending", "unclaimed", priority,
                objective, json.dumps(card, ensure_ascii=False), now, now,
                origin_thread_id,
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
            (
                task_id, "created", CODEX_RUNNER,
                json.dumps({"provider": provider, "topic": topic}, ensure_ascii=False), now,
            ),
        )
        if wave_binding is not None:
            # Same transaction as the card: the durable, index-backed marker
            # the reconciler repairs from if the Roadmap projection fails.
            conn.execute(
                "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) VALUES(?,?,?,?,?)",
                (
                    task_id, _WAVE_GOAL_BINDING_PENDING_EVENT, CODEX_RUNNER,
                    json.dumps(wave_binding, ensure_ascii=False, sort_keys=True), now,
                ),
            )
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        existing_row = conn.execute(
            "SELECT status, worker_status, archived_at, card_json "
            "FROM tasks WHERE task_id=?",
            (task_id,),
        ).fetchone()
        if existing_row is not None:
            return reconcile_existing(existing_row)
        return _canonical_result(
            ok=False, returncode=1, stderr="task_create_integrity_error", command=command
        )
    finally:
        conn.close()
    result = _canonical_result(
        ok=True,
        stdout=json.dumps(card, ensure_ascii=False),
        command=command,
    )
    result.update({
        "task_id": task_id,
        "created": True,
        "reconciled": False,
        "receipt_state": "created",
        # NF-2026-00258: advisory-only; a non-empty list names evidence paths the
        # declared allowed_writes does not cover. Never blocks creation.
        "scope_warnings": card_scope_warnings(card),
    })
    if destination_grants:  # NF-2026-02683: already in the stored allowed_writes
        result[MODULE_DESTINATION_GRANTS_KEY] = destination_grants
    # NF-2026-02837: always present; the named files are already in allowed_writes.
    result[digest_pins.DEPENDENTS_KEY] = pin_dependents
    if pin_scan_truncated:
        result[digest_pins.SCAN_TRUNCATED_KEY] = pin_scan_truncated
    # Advisory-only test-scope evidence. ``suggested_allowed_writes`` is a
    # SUGGESTION: the card was stored with the declared scope and nothing here
    # widened it. The manager decides whether to recreate with a wider scope.
    result.update(card_test_scope_warnings(card))
    # Advisory Source Graph/ratchet evidence; fails closed per part and never blocks creation.
    from . import card_contract_advice
    # The applied grants only (often none): a skipped grant is never reported as one.
    result["contract_advice"] = card_contract_advice.contract_advice(
        repo_root(), {**card, MODULE_DESTINATION_GRANTS_KEY: destination_grants}
    )
    result.update(_task_create_warnings.objective_network_advisory_fields(objective, acceptance))  # NF-2026-02514
    from .worker_materialize import checkout_create_warnings  # NF-2026-02553, advisory only

    _create_receipt_notes(
        result,
        warnings=[*title_warnings, *checkout_create_warnings(checkout2, repo_root())],
        validation_normalization=validation_normalization,
        validation_auto_appended=validation_auto_appended,
    )
    if validation_head_warnings:
        result["validation_head_warnings"] = sorted(set(validation_head_warnings))
    if forbidden_overlap_warnings_found:  # NF-2026-02764: advisory, the card is already created
        result["forbidden_overlap_warnings"] = forbidden_overlap_warnings_found
    if contract_warnings:
        # Same vocabulary the launcher uses, so the manager reads one wording at
        # creation and at launch. Advisory: see the note at the check.
        result["contract_warnings"] = contract_warnings
        result["contract_hint"] = (
            "a declared validation command reads a repository path that neither "
            "exists nor is a declared output of this card; add it to "
            "allowed_writes/required_outputs if the worker must create it, "
            "declare depends_on if a sibling card produces it, or correct the "
            "path -- the launcher refuses this contract"
        )
    if allowed_writes_elsewhere_found:  # NF-2026-03303: advisory, a new file is normal
        result["allowed_writes_elsewhere"] = allowed_writes_elsewhere_found
        result["allowed_writes_hint"] = (
            "these allowed_writes files do not exist, but git tracks the same file name "
            "at exists_at; correct the directory unless the card creates a new file"
        )
    if materialize_unseeded_found:
        # NF-2026-03252: advisory, additive; a dependency may create the files.
        result["materialize_unseeded"] = materialize_unseeded_found
    if applied_contract_patch is not None:
        result["applied_contract_patch"] = applied_contract_patch
    runner_route_warnings = _task_create_warnings.dedupe_runner_route_warnings(
        repo_root(), runner, create_time_runner_route_warnings(runner)
    )
    if runner_route_warnings:
        result["runner_route_warnings"] = runner_route_warnings
        result["runner_route_hint"] = manager_card_amend.runner_route_remedy_hint(runner)
    if wave_binding is not None:
        # The card and its pending binding are already durable, so this
        # projection can only ever be repaired later, never lost or guessed.
        result["wave_goal_binding"] = apply_wave_goal_binding(repo_root(), task_id)
    return result
