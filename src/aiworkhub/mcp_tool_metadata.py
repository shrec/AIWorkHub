"""Docstring-derived MCP tool metadata for Tool Definition Quality Score.

Parses the Google-style ``Args:``/``Parameters:`` section of a tool docstring
into per-parameter ``pydantic.Field`` descriptions and derives MCP
``ToolAnnotations`` hints, so the single registration choke point in
``server._nonblocking_mcp_tool`` can publish both without changing any tool's
docstring text.

It also owns the declarative MCP tool profile table (RM-2026-00078):
``MCP_TOOL_PROFILES`` maps each tool name to the profiles that expose it and
how (``listed`` or ``callable``); ``server.mcp_tool_callable`` and
``server.mcp_tool_listed`` read it through ``tool_profile_visibility``.

Module scope imports only the stdlib; ``pydantic`` and ``mcp.types`` are
imported lazily so this module stays importable when the optional ``mcp`` SDK
(and its ``pydantic`` dependency) is absent.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

__all__ = [
    "split_docstring",
    "derive_annotations",
    "prepare_registration",
    "MCP_TOOL_PROFILES",
    "MCP_TOOL_ALIASES",
    "MCP_PREFIX_RENAMED_TOOLS",
    "MCP_ALIAS_RECORD_KEYS",
    "MCP_ALIAS_REPLY_KEY",
    "MANAGER_LISTED_CEILING",
    "MCP_PROFILE_MANAGER_LEAN",
    "MANAGER_LEAN_LISTED",
    "MANAGER_ROUTER_TOOL",
    "alias_canonical",
    "canonical_tool_name",
    "MCP_DEPRECATED_FACET_ALIASES",
    "MCP_FOLD_KEPT_REASONS",
    "MCP_FOLDED_TOOL_ALIASES",
    "DEPRECATED_ALIAS_REPLY_KEY",
    "deprecated_alias_reply",
    "alias_description",
    "tool_profile_visibility",
    "exposing_profiles",
    "NEEDFIX_BULK_MAX_IDS",
    "needfix_ids_refusal",
    "TOOL_APPROVAL_CLASS",
]

_SECTION_HEADERS = ("Returns:", "Raises:", "Example:", "Examples:", "Note:")

# NF-2026-02174: one cap and one refusal vocabulary for every NeedFix tool that
# accepts a bounded ``needfix_ids`` list (needfix_show and the transition tool).
NEEDFIX_BULK_MAX_IDS = 25


def needfix_ids_refusal(needfix_id: Any, needfix_ids: Any) -> dict[str, Any] | None:
    """Typed refusal for a malformed single/many NeedFix id selection, else None.

    Runs before any row does, so a refused call never half-applies: exactly one
    of ``needfix_id`` and ``needfix_ids``; at most NEEDFIX_BULK_MAX_IDS ids;
    no empty list, blank id or duplicate id.
    """
    single = str(needfix_id or "").strip()
    if needfix_ids is None:
        if single:
            return None
        return {"ok": False, "error": "needfix_id_or_needfix_ids_required"}
    if single:
        return {"ok": False, "error": "needfix_id_and_needfix_ids_are_exclusive"}
    if not isinstance(needfix_ids, (list, tuple)) or not needfix_ids:
        return {"ok": False, "error": "needfix_ids_empty", "max_ids": NEEDFIX_BULK_MAX_IDS}
    if len(needfix_ids) > NEEDFIX_BULK_MAX_IDS:
        return {
            "ok": False,
            "error": "needfix_ids_over_limit",
            "max_ids": NEEDFIX_BULK_MAX_IDS,
            "count": len(needfix_ids),
        }
    cleaned = [str(item or "").strip() for item in needfix_ids]
    if not all(cleaned):
        return {"ok": False, "error": "needfix_ids_contains_blank_id"}
    duplicates = sorted({item for item in cleaned if cleaned.count(item) > 1})
    if duplicates:
        return {"ok": False, "error": "needfix_ids_duplicate", "duplicates": duplicates}
    return None


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _split_entry(stripped: str) -> tuple[str | None, str]:
    """Split one ``name: text`` / ``name (type): text`` entry line."""
    colon = stripped.find(":")
    if colon <= 0:
        return None, ""
    name = stripped[:colon].strip()
    text = stripped[colon + 1:].strip()
    if not name:
        return None, ""
    if name.endswith(")"):
        open_idx = name.rfind("(")
        if open_idx > 0:
            name = name[:open_idx].strip()
    if not name:
        return None, ""
    return name, text


def _consume_args(
    lines: list[str], start: int, header_indent: int
) -> tuple[dict[str, str], int]:
    """Parse entries until a dedent to header level or another section header."""
    params: dict[str, str] = {}
    i = start
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if _indent(line) <= header_indent or stripped in _SECTION_HEADERS:
            break
        name, text = _split_entry(stripped)
        if name is None:
            i += 1
            continue
        entry_indent = _indent(line)
        parts = [text] if text else []
        j = i + 1
        while j < n:
            nxt = lines[j]
            if not nxt.strip():
                break
            if _indent(nxt) <= entry_indent or nxt.strip() in _SECTION_HEADERS:
                break
            parts.append(nxt.strip())
            j += 1
        params[name] = " ".join(part for part in parts if part)
        i = j
    return params, i


def split_docstring(doc: str | None) -> tuple[str, dict[str, str]]:
    """Split a Google-style docstring into ``(cleaned text, Args map)``.

    Returns the ``inspect.cleandoc`` text with any ``Args:``/``Parameters:``
    block removed (``Returns``/``Raises``/``Examples``/``Notes`` kept in order)
    plus a map of documented parameter name to its joined description text.
    Never raises: a missing or malformed docstring yields ``(cleaned, {})``.
    """
    if doc is None:
        return "", {}
    if not isinstance(doc, str):
        try:
            doc = str(doc)
        except Exception:
            return "", {}
    try:
        cleaned = inspect.cleandoc(doc)
    except Exception:
        cleaned = doc
    if not cleaned:
        return cleaned, {}
    lines = cleaned.split("\n")
    kept: list[str] = []
    params: dict[str, str] = {}
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.strip() in ("Args:", "Parameters:"):
            params, i = _consume_args(lines, i + 1, _indent(line))
            continue
        kept.append(line)
        i += 1
    return "\n".join(kept).rstrip(), params


_READ_ONLY_PREFIXES = ("READ-ONLY", "MANAGER READ", "READ:")
_DESTRUCTIVE_TOKENS = ("_purge", "_delete", "_discard")

# Last name segment of a tool that only reads state when no docstring prefix decides.
_READ_VERBS = frozenset({
    "list", "show", "get", "search", "status", "health", "count", "events", "snapshot",
    "preview", "readonly", "query", "inspect", "report", "related", "range", "catalog",
    "rank", "profile", "packet", "summary", "usage", "ledger", "queue", "diagnose", "read",
    "evaluate", "describe", "dryrun", "check", "bench", "current", "inbox",
    "recommend", "metrics", "eval", "gate", "scan", "guard", "wait", "digest",
})

# Trailing name segment(s) of a state-changing tool that converges on the same state
# when repeated with the same arguments (create-or-update, start-if-stopped, set-to-value).
_IDEMPOTENT_SUFFIXES = (
    "upsert", "ensure", "ensure_started", "stop", "set", "update", "rename", "restore",
    "archive", "link",
)

# Only WorkHub Mail (paired LAN peers) and the exchange client (NF-2026-02841: the LAN
# exchange server) reach another machine.
_OPEN_WORLD_TOKENS = ("hub_mail_send", "hub_mail_peers", "manager_exchange_")


def derive_annotations(tool_name: str, description: str) -> dict[str, Any]:
    """Derive MCP ``ToolAnnotations`` hints from a tool name and description.

    Always returns a full hint dict with ``readOnlyHint`` set. A READ-ONLY /
    MANAGER READ / READ: first line wins over the name; then a DESTRUCTIVE first
    line or a ``_purge``/``_delete``/``_discard`` name; then a read verb as the
    last name segment (or ``_readonly`` in the name). Anything else, including
    an unknown name, is a non-destructive write.
    """
    name = tool_name if isinstance(tool_name, str) else ""
    desc = description if isinstance(description, str) else ""
    first_line = desc.split("\n", 1)[0].strip() if desc else ""
    open_world = any(token in name for token in _OPEN_WORLD_TOKENS)
    if first_line.startswith(_READ_ONLY_PREFIXES):
        return {"readOnlyHint": True, "openWorldHint": open_world}
    if first_line.startswith("DESTRUCTIVE") or any(token in name for token in _DESTRUCTIVE_TOKENS):
        return {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": open_world,
        }
    if name and (name.rsplit("_", 1)[-1] in _READ_VERBS or "_readonly" in name):
        return {"readOnlyHint": True, "openWorldHint": open_world}
    hints: dict[str, Any] = {
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": open_world,
    }
    if name and any(name == suffix or name.endswith("_" + suffix) for suffix in _IDEMPOTENT_SUFFIXES):
        hints["idempotentHint"] = True
    return hints


def _has_field_description(annotation: Any) -> bool:
    """True when ``annotation`` is ``Annotated[..., FieldInfo(description=...)]``."""
    try:
        if typing.get_origin(annotation) is not typing.Annotated:
            return False
        for meta in typing.get_args(annotation)[1:]:
            if meta is not None and getattr(meta, "description", None):
                return True
    except Exception:
        return False
    return False


def _build_signature(function: Any, params: dict[str, str]) -> "inspect.Signature | None":
    try:
        sig = inspect.signature(function, eval_str=True)
    except (TypeError, ValueError, NameError):
        return None
    if not params:
        return sig
    try:
        from pydantic import Field
    except ImportError:
        return sig
    new_params = []
    for pname, param in sig.parameters.items():
        text = params.get(pname)
        if text is None:
            new_params.append(param)
            continue
        annotation = param.annotation
        if isinstance(annotation, str):
            try:
                hints = typing.get_type_hints(function, include_extras=True)
            except Exception:
                hints = {}
            annotation = hints.get(pname, annotation)
        if _has_field_description(annotation):
            new_params.append(param)
            continue
        new_params.append(
            param.replace(annotation=typing.Annotated[annotation, Field(description=text)])
        )
    return sig.replace(parameters=new_params)


def prepare_registration(
    function: Any, decorator_args: tuple, decorator_kwargs: dict
) -> tuple[list, dict, inspect.Signature]:
    """Build ``(args, kwargs, signature)`` for one MCP tool registration.

    ``args``/``kwargs`` are the (possibly augmented) ``mcp.tool(...)`` call
    arguments: the cleaned docstring becomes ``description`` unless one was
    given, and ``derive_annotations`` supplies ``mcp.types.ToolAnnotations``
    unless ``annotations`` was given (skipped when the SDK import fails). The
    returned signature wraps each documented parameter in
    ``Annotated[<annotation>, pydantic.Field(description=text)]`` while leaving
    an already-``Annotated`` ``FieldInfo`` parameter byte-identical.
    """
    args = list(decorator_args)
    kwargs = dict(decorator_kwargs)

    if "name" in kwargs:
        tool_name = kwargs["name"]
    elif args and isinstance(args[0], str):
        tool_name = args[0]
    else:
        tool_name = getattr(function, "__name__", "")

    doc = getattr(function, "__doc__", None)
    cleaned, params = split_docstring(doc)

    explicit_description = "description" in kwargs
    if not explicit_description:
        kwargs["description"] = alias_description(tool_name, cleaned)
    description = kwargs.get("description", cleaned)

    if "annotations" not in kwargs:
        derived = derive_annotations(canonical_tool_name(tool_name), description)
        if derived is not None:
            try:
                from mcp.types import ToolAnnotations
            except ImportError:
                pass
            else:
                kwargs["annotations"] = ToolAnnotations(**derived)

    signature = _build_signature(function, params)
    return args, kwargs, signature


# MCP tool profiles (RM-2026-00078). AIWORKHUB_MCP_SURFACE selects one profile.
# ``all`` is implicit: every registered tool, listed. Each other profile exposes
# only the tools MCP_TOOL_PROFILES names for it, ``listed`` (in tools/list and
# callable) or ``callable`` (callable by exact name, absent from tools/list).
MCP_PROFILE_ALL = "all"
MCP_PROFILE_MANAGER = "manager"
MCP_PROFILE_WORKER = "worker"
MCP_PROFILE_DASHBOARD = "dashboard"
# NF-2026-02521: the lean manager profile has no MCP_TOOL_PROFILES rows of its own;
# tool_profile_visibility derives it from the manager row (see MANAGER_LEAN_LISTED).
MCP_PROFILE_MANAGER_LEAN = "manager_lean"
MCP_PROFILES = (MCP_PROFILE_MANAGER, MCP_PROFILE_WORKER, MCP_PROFILE_DASHBOARD, MCP_PROFILE_MANAGER_LEAN)
MCP_SURFACES = (MCP_PROFILE_ALL, *MCP_PROFILES)

# NF-2026-02521: the one router tool. It forwards a call to any tool the manager
# profile can call, so a client that can only call listed tools reaches every
# manager-callable tool while manager_lean lists only MANAGER_LEAN_LISTED.
MANAGER_ROUTER_TOOL = "aiworkhub_manager_call"

# NF-2026-02521: the only tools manager_lean publishes in tools/list (each must also
# be manager-callable); every other manager-callable tool stays callable by exact
# name and through MANAGER_ROUTER_TOOL. Measured: one hosted manager session made
# 693 ToolSearch calls reloading deferred schemas of the full manager listing.
MANAGER_LEAN_LISTED: frozenset[str] = frozenset({
    "aiworkhub_manager_bootstrap",
    "aiworkhub_manager_source_graph_query",
    "aiworkhub_task_create",
    "aiworkhub_agent_launch_task",
    "aiworkhub_claude_callback_wait",
    "aiworkhub_claude_callback_ack",
    "aiworkhub_review_packet",
    "aiworkhub_agent_accept_review",
    # NF-2026-02518: one call accepts a green card or names its red items.
    "aiworkhub_manager_close_card",
    "aiworkhub_task_reject_review",
    "aiworkhub_task_show",
    "aiworkhub_task_list",
    "aiworkhub_needfix_add",
    "aiworkhub_manager_semantic_edit_prepare",
    "aiworkhub_manager_semantic_edit_apply",
    "aiworkhub_manager_session_write",
    "aiworkhub_manager_kb_search",
    "aiworkhub_manager_ai_memory_search",
    MANAGER_ROUTER_TOOL,
})

MCP_VISIBILITY_LISTED = "listed"
MCP_VISIBILITY_CALLABLE = "callable"
MCP_VISIBILITIES = (MCP_VISIBILITY_LISTED, MCP_VISIBILITY_CALLABLE)

MCP_DASHBOARD_TOOL_PREFIX = "aiworkhub_dashboard_"

_MANAGER = MappingProxyType({MCP_PROFILE_MANAGER: MCP_VISIBILITY_LISTED})
_MANAGER_CALLABLE = MappingProxyType({MCP_PROFILE_MANAGER: MCP_VISIBILITY_CALLABLE})
_DASHBOARD = MappingProxyType({MCP_PROFILE_DASHBOARD: MCP_VISIBILITY_LISTED})
_MANAGER_DASHBOARD = MappingProxyType({
    MCP_PROFILE_MANAGER: MCP_VISIBILITY_LISTED,
    MCP_PROFILE_DASHBOARD: MCP_VISIBILITY_LISTED,
})
_MANAGER_CALLABLE_DASHBOARD = MappingProxyType({
    MCP_PROFILE_MANAGER: MCP_VISIBILITY_CALLABLE,
    MCP_PROFILE_DASHBOARD: MCP_VISIBILITY_LISTED,
})
_WORKER = MappingProxyType({MCP_PROFILE_WORKER: MCP_VISIBILITY_LISTED})

# Tool name -> {profile: visibility}, in registration order. ``manager`` is exactly
# the pre-table manager surface: every server tool except the 47 webview-only
# dashboard tools. ``dashboard`` is every dashboard_mcp_app tool plus every tool
# the VS Code extension's dashboard code calls (its *_TOOLS maps, *_TOOL constants
# and literal callTool names). ``worker`` is the worker MCP server's tools
# (worker_ai_tools_mcp.MCP_TOOL_NAMES). tests/test_mcp_tool_profiles_rm00078.py
# pins every one of those sources against this table.
MCP_TOOL_PROFILES: dict[str, Mapping[str, str]] = {
    "aiworkhub_manager_bootstrap": _MANAGER,
    # NF-2026-02842: MANAGER_ROUTER_TOOL (a literal key: this table stays one literal) is
    # listed so every callable-only manager tool is reachable through it from tools/list.
    # It stays deferred: not in MCP_ALWAYS_LOAD_HOT_SET.
    "aiworkhub_manager_call": _MANAGER,
    "aiworkhub_manager_semantic_edit_prepare": _MANAGER,
    "aiworkhub_manager_semantic_edit_apply": _MANAGER,
    "aiworkhub_manager_source_graph_query": _MANAGER,
    "aiworkhub_manager_session_current_state": _MANAGER,
    "aiworkhub_manager_ai_memory_search": _MANAGER,
    "aiworkhub_manager_ai_memory_get": _MANAGER,
    "aiworkhub_manager_ai_memory_related": _MANAGER_CALLABLE,
    "aiworkhub_manager_ai_memory_review": _MANAGER_CALLABLE,
    "aiworkhub_manager_kb_search": _MANAGER,
    "aiworkhub_manager_kb_get": _MANAGER,
    "aiworkhub_manager_kb_related": _MANAGER,
    "aiworkhub_manager_context_graph_search": _MANAGER,
    "aiworkhub_manager_context_graph_range": _MANAGER,
    "aiworkhub_manager_context_graph_related": _MANAGER,
    "aiworkhub_manager_context_graph_event_write": _MANAGER_CALLABLE,
    "aiworkhub_manager_topic_close": _MANAGER_CALLABLE,
    "aiworkhub_manager_context_graph_rebuild": _MANAGER_CALLABLE,
    "aiworkhub_manager_workforce_catalog": _MANAGER,
    "aiworkhub_manager_workforce_rank": _MANAGER,
    "aiworkhub_manager_session_write": _MANAGER,
    "aiworkhub_manager_ai_memory_write": _MANAGER,
    "aiworkhub_manager_kb_write": _MANAGER,
    "aiworkhub_manager_learning_commit": _MANAGER,
    "aiworkhub_manager_needfix_markdown_preview": _MANAGER_CALLABLE,
    "aiworkhub_manager_needfix_markdown_commit": _MANAGER_CALLABLE,
    # NF-2026-02495: self-hosting runtime publish; callable by exact name because
    # MANAGER_LISTED_CEILING may only fall.
    "aiworkhub_manager_runtime_publish": _MANAGER_CALLABLE,
    "aiworkhub_manager_workforce_upsert": _MANAGER,
    "aiworkhub_manager_context_import": _MANAGER_CALLABLE,
    "aiworkhub_manager_context_write_intents": _MANAGER,
    "aiworkhub_manager_context_write_intent_dispose": _MANAGER,
    "aiworkhub_manager_skill_propose": _MANAGER,
    "aiworkhub_manager_skill_add_evidence": _MANAGER,
    "aiworkhub_manager_skill_usage": _MANAGER,
    "aiworkhub_manager_skill_activate": _MANAGER_CALLABLE,
    "aiworkhub_manager_skill_retire": _MANAGER_CALLABLE,
    "aiworkhub_manager_skill_mine": _MANAGER,
    "aiworkhub_manager_skill_retirement_report": _MANAGER,
    # NF-2026-03096: unlisted (0 calls in a week of transcripts) to make room for aiworkhub_task_create_plan.
    "aiworkhub_manager_skill_evidence_sweep": _MANAGER_CALLABLE,
    "aiworkhub_manager_loop_start": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_ensure": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_restore": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_rename": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_discard": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_continue": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_new": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_send": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_rotate": _MANAGER_CALLABLE_DASHBOARD,
    # status/events stay listed: runtime_adapters.MANAGER_SEAT_MCP_TOOLS enables them for LLM seats.
    "aiworkhub_manager_loop_status": _MANAGER_DASHBOARD,
    "aiworkhub_manager_loop_events": _MANAGER_DASHBOARD,
    "aiworkhub_manager_loop_close": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_loop_stop": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_manager_recipe_register": _MANAGER_CALLABLE,
    # NF-2026-01016: reached through aiworkhub_manager_call; never listed.
    "aiworkhub_manager_recipe_unregister": _MANAGER_CALLABLE,
    "aiworkhub_manager_recipe_seed_canonical": _MANAGER,
    "aiworkhub_manager_recipe_seed_plan": _MANAGER_CALLABLE,
    "aiworkhub_manager_recipe_list": _MANAGER,
    "aiworkhub_manager_recipe_usage": _MANAGER,
    "aiworkhub_manager_recipe_show": _MANAGER,
    "aiworkhub_manager_recipe_run": _MANAGER,
    "aiworkhub_manager_recipe_run_status": _MANAGER,
    "aiworkhub_manager_resource_status": _MANAGER,
    # NF-2026-02841: the LAN exchange client (push a report, pull problems, confirm a fix);
    # callable by exact name and through aiworkhub_manager_call because MANAGER_LISTED_CEILING
    # may only fall.
    "aiworkhub_manager_exchange_push": _MANAGER_CALLABLE,
    "aiworkhub_manager_exchange_pull": _MANAGER_CALLABLE,
    "aiworkhub_manager_exchange_confirm": _MANAGER_CALLABLE,
    # NF-2026-02500: the host job primitive (resume is a start argument; NF-2026-02832:
    # status without a job_id lists the jobs, so the listing needs no row of its own).
    "aiworkhub_manager_host_job_start": _MANAGER,
    "aiworkhub_manager_host_job_status": _MANAGER,
    "aiworkhub_manager_host_job_cancel": _MANAGER,
    "aiworkhub_manager_candidate_tree": _MANAGER,
    # NF-2026-02819: builds the manager_correction patch on the sealed candidate;
    # callable by exact name because MANAGER_LISTED_CEILING may only fall.
    "aiworkhub_manager_correction_prepare": _MANAGER_CALLABLE,
    # NF-2026-02533: listed; the bootstrap hint tells the manager to call it, and clients that
    # expose only tools/list could not reach a callable-only row.
    "aiworkhub_manager_development_rules": _MANAGER,
    "aiworkhub_manager_worker_steer": _MANAGER_CALLABLE,
    "aiworkhub_task_amend_pending": _MANAGER,
    "aiworkhub_manager_hub_mail_send": _MANAGER_CALLABLE,
    "aiworkhub_manager_hub_mail_inbox": _MANAGER_CALLABLE,
    "aiworkhub_manager_hub_mail_peers": _MANAGER_CALLABLE,
    "aiworkhub_vscode_lm_worker_tool": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_router_known_repositories": _MANAGER_CALLABLE,
    "aiworkhub_repo_list": _MANAGER,
    "aiworkhub_repo_current": _MANAGER,
    "aiworkhub_repo_switch": _MANAGER,
    "aiworkhub_task_create": _MANAGER,
    "aiworkhub_task_create_plan": _MANAGER,
    "aiworkhub_task_create_from_template": _MANAGER,
    "aiworkhub_task_template_list": _MANAGER,
    "aiworkhub_task_template_show": _MANAGER,
    "aiworkhub_task_plan_snapshot": _MANAGER,
    "aiworkhub_task_health": _MANAGER,
    # NF-2026-00977: folded into aiworkhub_completion_inbox; see MCP_FOLDED_TOOL_ALIASES.
    "aiworkhub_task_review_queue": _MANAGER_CALLABLE,
    "aiworkhub_task_list": _MANAGER,
    "aiworkhub_task_show": _MANAGER,
    "aiworkhub_task_pending_for_runner": _MANAGER_CALLABLE,
    "aiworkhub_task_auto_pickup": _MANAGER,
    "aiworkhub_task_auto_pickup_dryrun": _MANAGER,
    "aiworkhub_task_mark_review": _MANAGER_CALLABLE,
    "aiworkhub_task_mark_done": _MANAGER_CALLABLE,
    "aiworkhub_task_dependency_autolaunch_reconcile": _MANAGER,
    "aiworkhub_task_reject_review": _MANAGER,
    "aiworkhub_task_recover_blocked_rework": _MANAGER,
    "aiworkhub_task_retry_terminal": _MANAGER,
    "aiworkhub_task_reroute_launch_identity": _MANAGER,
    "aiworkhub_task_archive": _MANAGER,
    "aiworkhub_manager_reconcile_dead_processing": _MANAGER,
    "aiworkhub_task_supersede": _MANAGER,
    "aiworkhub_manager_task_archive": _MANAGER_CALLABLE,
    "aiworkhub_manager_task_supersede": _MANAGER_CALLABLE,
    "aiworkhub_task_collision_guard": _MANAGER,
    "aiworkhub_task_usage_report": _MANAGER,
    "aiworkhub_task_export_jsonl": _MANAGER_CALLABLE,
    "aiworkhub_task_audit_log_read": _MANAGER_CALLABLE,
    # NF-2026-00977: folded into aiworkhub_review_packet(view=checklist).
    "aiworkhub_task_review_summarize": _MANAGER_CALLABLE,
    "aiworkhub_task_codex_handoff": _MANAGER,
    "aiworkhub_task_codex_handoff_markdown": _MANAGER_CALLABLE,
    "aiworkhub_supervisor_loop_status": _MANAGER,
    "aiworkhub_cli_adapter_plan_readonly": _MANAGER_CALLABLE,
    "aiworkhub_cli_adapter_audit_summary_readonly": _MANAGER_CALLABLE,
    "aiworkhub_cli_adapter_report_readonly": _MANAGER_CALLABLE,
    "aiworkhub_dashboard_snapshot": _DASHBOARD,
    "aiworkhub_dashboard_task_detail": _DASHBOARD,
    "aiworkhub_dashboard_health": _DASHBOARD,
    "aiworkhub_dashboard_task_live_output": _DASHBOARD,
    "aiworkhub_dashboard_memory": _DASHBOARD,
    "aiworkhub_dashboard_sessions": _DASHBOARD,
    "aiworkhub_dashboard_kb": _DASHBOARD,
    "aiworkhub_dashboard_skills": _DASHBOARD,
    "aiworkhub_dashboard_needfix_list": _DASHBOARD,
    "aiworkhub_dashboard_needfix_detail": _DASHBOARD,
    "aiworkhub_dashboard_needfix_convert_preview": _DASHBOARD,
    "aiworkhub_dashboard_needfix_capture": _DASHBOARD,
    "aiworkhub_dashboard_needfix_update": _DASHBOARD,
    "aiworkhub_dashboard_needfix_transition": _DASHBOARD,
    "aiworkhub_dashboard_needfix_archive": _DASHBOARD,
    "aiworkhub_dashboard_needfix_restore": _DASHBOARD,
    "aiworkhub_dashboard_needfix_purge": _DASHBOARD,
    "aiworkhub_dashboard_needfix_convert_commit": _DASHBOARD,
    "aiworkhub_dashboard_needfix_link_existing_task": _DASHBOARD,
    "aiworkhub_dashboard_needfix_reopen_superseded_task_link": _DASHBOARD,
    "aiworkhub_dashboard_roadmap_list": _DASHBOARD,
    "aiworkhub_dashboard_roadmap_detail": _DASHBOARD,
    "aiworkhub_dashboard_hub_mail": _DASHBOARD,
    "aiworkhub_dashboard_hub_mail_detail": _DASHBOARD,
    "aiworkhub_dashboard_hub_mail_peers": _DASHBOARD,
    "aiworkhub_dashboard_settings": _DASHBOARD,
    "aiworkhub_dashboard_settings_update": _DASHBOARD,
    "aiworkhub_dashboard_model_settings_update": _DASHBOARD,
    "aiworkhub_dashboard_source_graph_settings_update": _DASHBOARD,
    "aiworkhub_dashboard_storage_retention_preview": _DASHBOARD,
    "aiworkhub_dashboard_storage_quarantine": _DASHBOARD,
    "aiworkhub_dashboard_storage_registration_prune": _DASHBOARD,
    "aiworkhub_dashboard_storage_restore": _DASHBOARD,
    "aiworkhub_dashboard_storage_purge": _DASHBOARD,
    "aiworkhub_dashboard_terminal_log_retention_preview": _DASHBOARD,
    "aiworkhub_dashboard_terminal_log_usage_backfill": _DASHBOARD,
    "aiworkhub_dashboard_terminal_log_quarantine": _DASHBOARD,
    "aiworkhub_dashboard_terminal_log_restore": _DASHBOARD,
    "aiworkhub_dashboard_terminal_log_purge": _DASHBOARD,
    "aiworkhub_dashboard_task_retention_preview": _DASHBOARD,
    "aiworkhub_dashboard_task_archive": _DASHBOARD,
    "aiworkhub_dashboard_task_restore": _DASHBOARD,
    "aiworkhub_dashboard_task_restart": _DASHBOARD,
    "aiworkhub_dashboard_task_quarantine": _DASHBOARD,
    "aiworkhub_dashboard_task_quarantine_restore": _DASHBOARD,
    "aiworkhub_dashboard_task_quarantine_purge": _DASHBOARD,
    "aiworkhub_dashboard_initialize": _DASHBOARD,
    "aiworkhub_agent_tool_instruction_preview": _MANAGER_CALLABLE,
    "aiworkhub_agent_tool_instruction_inspect": _MANAGER_CALLABLE,
    "aiworkhub_agent_tool_instruction_apply": _MANAGER_CALLABLE,
    "aiworkhub_launch_queue_describe_readonly": _MANAGER_CALLABLE,
    "aiworkhub_launch_queue_evaluate_readonly": _MANAGER_CALLABLE,
    "aiworkhub_launch_queue_audit_summary_readonly": _MANAGER_CALLABLE,
    "aiworkhub_task_queue_request": _MANAGER_CALLABLE,
    "aiworkhub_task_stale_recovery_recommend": _MANAGER,
    "aiworkhub_task_cost_ledger": _MANAGER,
    "aiworkhub_completion_inbox": _MANAGER,
    "aiworkhub_review_packet": _MANAGER,
    "aiworkhub_agent_launch_task": _MANAGER,
    "aiworkhub_quality_reviewer_launch": _MANAGER,
    "aiworkhub_agent_task_status": _MANAGER,
    "aiworkhub_agent_collect_result": _MANAGER,
    "aiworkhub_agent_cancel_task": _MANAGER,
    "aiworkhub_agent_retry_finalization": _MANAGER,
    "aiworkhub_manager_review_hold_resolve": _MANAGER,
    "aiworkhub_manager_review_finding_dispose": _MANAGER,
    "aiworkhub_agent_accept_preview": _MANAGER,
    "aiworkhub_agent_accept_review": _MANAGER,
    # NF-2026-02518: listed; it folds the review packet, preview and accept calls.
    "aiworkhub_manager_close_card": _MANAGER,
    "aiworkhub_agent_list_processes": _MANAGER,
    "aiworkhub_dispatcher_ensure_started": _MANAGER_DASHBOARD,
    "aiworkhub_dispatcher_health": _MANAGER_DASHBOARD,
    "aiworkhub_doctor_diagnose": _MANAGER,
    "aiworkhub_manager_callback_lane_claim": _MANAGER,
    "aiworkhub_dispatcher_stop": _MANAGER_CALLABLE_DASHBOARD,
    "aiworkhub_dispatcher_watchdog": _MANAGER_CALLABLE,
    "aiworkhub_source_graph_ensure_started": _MANAGER_DASHBOARD,
    "aiworkhub_source_graph_health": _MANAGER_DASHBOARD,
    "aiworkhub_source_graph_refresh_now": _MANAGER,
    "aiworkhub_source_graph_stop": _MANAGER_DASHBOARD,
    "aiworkhub_manager_callback_wait": _MANAGER,
    "aiworkhub_manager_callback_ack": _MANAGER,
    "aiworkhub_claude_callback_wait": _MANAGER,
    "aiworkhub_claude_callback_ack": _MANAGER,
    "aiworkhub_quality_profile": _MANAGER_CALLABLE,
    "aiworkhub_known_bug_scan": _MANAGER_CALLABLE,
    "aiworkhub_eval_artifact_gate": _MANAGER_CALLABLE,
    "aiworkhub_contract_consistency_check": _MANAGER_CALLABLE,
    "aiworkhub_source_graph_retrieval_eval": _MANAGER_CALLABLE,
    "aiworkhub_session_token_profile": _MANAGER,
    "aiworkhub_risk_mode_precision_bench": _MANAGER_CALLABLE,
    "aiworkhub_quality_gate_ratchet": _MANAGER_CALLABLE,
    "aiworkhub_prompt_bundle_ab_report": _MANAGER_CALLABLE,
    "aiworkhub_suite_profile": _MANAGER_CALLABLE,
    "aiworkhub_runtime_coverage_preview": _MANAGER_CALLABLE,
    "aiworkhub_runtime_coverage_import": _MANAGER_CALLABLE,
    "aiworkhub_quality_run_checks": _MANAGER,
    "aiworkhub_quality_evidence_packet": _MANAGER,
    "aiworkhub_quality_calibration_report": _MANAGER_CALLABLE,
    "aiworkhub_environment_preflight": _MANAGER,
    "aiworkhub_storage_recover_stranded_worktrees": _MANAGER,
    "aiworkhub_needfix_list": _MANAGER,
    "aiworkhub_needfix_show": _MANAGER,
    "aiworkhub_manager_needfix_draft": _MANAGER,
    "aiworkhub_needfix_add": _MANAGER,
    "aiworkhub_needfix_update": _MANAGER,
    "aiworkhub_needfix_transition": _MANAGER,
    "aiworkhub_needfix_archive": _MANAGER,
    "aiworkhub_needfix_restore": _MANAGER,
    "aiworkhub_needfix_purge": _MANAGER_CALLABLE,
    "needfix_count": _MANAGER_CALLABLE,
    "aiworkhub_needfix_events": _MANAGER,
    "aiworkhub_manager_sdlc_outcome_metrics": _MANAGER,
    "aiworkhub_manager_sdlc_case_create": _MANAGER_CALLABLE,
    "aiworkhub_manager_sdlc_stage_record": _MANAGER_CALLABLE,
    "aiworkhub_manager_sdlc_case_get": _MANAGER_CALLABLE,
    "aiworkhub_manager_sdlc_stage_packet": _MANAGER_CALLABLE,
    "aiworkhub_manager_sdlc_case_create_for_task": _MANAGER_CALLABLE,
    "aiworkhub_manager_sdlc_case_for_task": _MANAGER_CALLABLE,
    "aiworkhub_needfix_preview_convert": _MANAGER,
    "aiworkhub_needfix_convert": _MANAGER,
    "aiworkhub_needfix_link_existing_task": _MANAGER,
    "aiworkhub_needfix_reopen_superseded_task_link": _MANAGER,
    "aiworkhub_roadmap_list": _MANAGER,
    "aiworkhub_roadmap_show": _MANAGER,
    "aiworkhub_roadmap_events": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_snapshot": _MANAGER,
    "aiworkhub_roadmap_add": _MANAGER,
    "aiworkhub_roadmap_transition": _MANAGER,
    "aiworkhub_roadmap_link_task": _MANAGER,
    # NF-2026-00987: wave authoring is manager-only and callable by exact name;
    # MANAGER_LISTED_CEILING may only fall, so none of them joins tools/list.
    "aiworkhub_roadmap_wave_open": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_wave_goal_upsert": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_wave_goal_remove": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_wave_attach": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_wave_status": _MANAGER_CALLABLE,
    "aiworkhub_roadmap_wave_rollover": _MANAGER_CALLABLE,
    # NF-2026-00964: pre-rename names, served as MCP_TOOL_ALIASES rename aliases.
    "needfix_list": _MANAGER_CALLABLE,
    "needfix_show": _MANAGER_CALLABLE,
    "needfix_add": _MANAGER_CALLABLE,
    "needfix_update": _MANAGER_CALLABLE,
    "needfix_transition": _MANAGER_CALLABLE,
    "needfix_archive": _MANAGER_CALLABLE,
    "needfix_restore": _MANAGER_CALLABLE,
    "needfix_purge": _MANAGER_CALLABLE,
    "needfix_events": _MANAGER_CALLABLE,
    "needfix_preview_convert": _MANAGER_CALLABLE,
    "needfix_convert": _MANAGER_CALLABLE,
    "needfix_link_existing_task": _MANAGER_CALLABLE,
    "needfix_reopen_superseded_task_link": _MANAGER_CALLABLE,
    "roadmap_list": _MANAGER_CALLABLE,
    "roadmap_show": _MANAGER_CALLABLE,
    "roadmap_events": _MANAGER_CALLABLE,
    "roadmap_snapshot": _MANAGER_CALLABLE,
    "roadmap_add": _MANAGER_CALLABLE,
    "roadmap_transition": _MANAGER_CALLABLE,
    "roadmap_link_task": _MANAGER_CALLABLE,
    "aiworkhub_worker_source_graph_query": _WORKER,
    "aiworkhub_worker_semantic_edit_prepare": _WORKER,
    "aiworkhub_worker_semantic_edit_apply": _WORKER,
    "aiworkhub_worker_semantic_edit_exception_declare": _WORKER,
    "aiworkhub_worker_delete_file": _WORKER,
    "aiworkhub_worker_blocker_report": _WORKER,
    "aiworkhub_worker_session_current_state": _WORKER,
    "aiworkhub_worker_ai_memory_search": _WORKER,
    "aiworkhub_worker_ai_memory_get": _WORKER,
    "aiworkhub_worker_ai_memory_related": _WORKER,
    "aiworkhub_worker_kb_search": _WORKER,
    "aiworkhub_worker_kb_get": _WORKER,
    "aiworkhub_worker_kb_related": _WORKER,
    "aiworkhub_worker_session_write_intent": _WORKER,
    "aiworkhub_worker_ai_memory_write_intent": _WORKER,
    "aiworkhub_worker_kb_write_intent": _WORKER,
    "aiworkhub_worker_quality_review_packet_read": _WORKER,
    "aiworkhub_worker_quality_review_submit": _WORKER,
    "aiworkhub_worker_validation_run": _WORKER,
    "aiworkhub_worker_validation_output_page": _WORKER,
    "aiworkhub_worker_exit_preflight": _WORKER,
    "aiworkhub_worker_steering_ack": _WORKER,
}

# NF-2026-01979: the manager profile's listed count may only fall. Later TDQS
# cards lower this toward 45; a change that lists one more manager tool must
# first unlist or fold another. tests/test_mcp_surface_contract_nf01979.py pins
# listed <= ceiling and ceiling == the measured count.
# NF-2026-00964: 118 -> 116, the needfix_count and codex_handoff_markdown facet aliases left.
# NF-2026-00240: 116 -> 118, aiworkhub_manager_callback_wait/_ack are listed for every
# mailbox manager (OpenCode lists only tools/list); the Claude-named aliases stay listed
# because the bootstrap contract, Stop guard and remediation still name them.
# NF-2026-00977: 118 -> 116, measured from this table (listed manager rows before
# and after): aiworkhub_task_review_summarize folded into aiworkhub_review_packet
# (view=checklist) and aiworkhub_task_review_queue into aiworkhub_completion_inbox;
# both stay callable by exact name (MCP_FOLDED_TOOL_ALIASES).
# Per-tool 30-day call counts: UNMEASURED for every tool, so no tool was unlisted
# as "zero calls". The worker sandbox that ran the card is denied
# <repo>/.aiworkhub/runtime (the MCP audit ledger at
# .aiworkhub/runtime/process_logs/audit.jsonl and the per-task worker HMAC
# ledgers), and that repo ledger records write-gate actions only, so a tool absent
# from it is unmeasured (null), never zero (scripts/mcp_tool_inventory.py).
# Table: all 116 listed manager tools -> calls_30d = null (ledger unreadable).
# The <= 70 target is not met: the 46 tools above it stay listed because no
# measured zero-call evidence exists to unlist them (fail closed); a follow-up
# card that can read the ledger re-measures and lowers this ceiling. The fold
# candidates that stay listed carry their reason in MCP_FOLD_KEPT_REASONS.
# NF-2026-02500: 116 -> 119, the three listed host job manager tools
# (aiworkhub_manager_host_job_start/_status/_cancel) the card registers as _MANAGER.
# NF-2026-02518: 119 -> 120, aiworkhub_manager_close_card is listed: it replaces the
# aiworkhub_review_packet + aiworkhub_agent_accept_preview + aiworkhub_agent_accept_review
# call chain (measured ~12.8 hub calls per accepted card) with one call per green card.
# NF-2026-02533: 120 -> 121, aiworkhub_manager_development_rules is listed: the bootstrap
# hint names it, and a client that exposes only tools/list cannot reach a callable-only tool.
# NF-2026-02842: 121 -> 122, aiworkhub_manager_call (the router) is listed: one listed row
# makes every callable-only manager tool reachable for a client that exposes only tools/list.
MANAGER_LISTED_CEILING = 122

# Duplicate tool names: callable by exact name on the manager profile, absent from its tools/list.
# Each canonical must be listed on every profile that lists the alias. Verified same delegate and parameters.
# NF-2026-01979: each entry is a versioned record. ``canonical`` is the surviving
# tool; ``bound_kwargs`` are merged under the caller's kwargs by a delegate built
# with server.register_deprecated_alias; ``since`` is the release that made the
# name an alias and ``remove_in`` the release that must no longer carry it (a test
# fails once the package version reaches it). Read the canonical name through
# canonical_tool_name / alias_canonical, never by indexing a record.
MCP_ALIAS_RECORD_KEYS = ("canonical", "bound_kwargs", "since", "remove_in")
MCP_ALIAS_REPLY_KEY = "deprecated_alias"


def _alias_record(
    canonical: str, *, since: str, remove_in: str, bound_kwargs: Mapping[str, Any] | None = None
) -> Mapping[str, Any]:
    return MappingProxyType({
        "canonical": canonical,
        "bound_kwargs": MappingProxyType(dict(bound_kwargs or {})),
        "since": since,
        "remove_in": remove_in,
    })


# NF-2026-00964: the needfix_*/roadmap_* tools are registered under their
# ``aiworkhub_``-prefixed names; each pre-rename name below is a rename alias of
# ``aiworkhub_<name>`` until 0.14.0. The server's Python function keeps the
# pre-rename name, so server.<name> is the canonical function, not a delegate.
MCP_PREFIX_RENAMED_TOOLS: tuple[str, ...] = (
    "needfix_list",
    "needfix_show",
    "needfix_add",
    "needfix_update",
    "needfix_transition",
    "needfix_archive",
    "needfix_restore",
    "needfix_purge",
    "needfix_events",
    "needfix_preview_convert",
    "needfix_convert",
    "needfix_link_existing_task",
    "needfix_reopen_superseded_task_link",
    "roadmap_list",
    "roadmap_show",
    "roadmap_events",
    "roadmap_snapshot",
    "roadmap_add",
    "roadmap_transition",
    "roadmap_link_task",
)

MCP_TOOL_ALIASES: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    "aiworkhub_router_known_repositories": _alias_record(
        "aiworkhub_repo_list", since="0.13.7", remove_in="0.14.0"
    ),
    "aiworkhub_manager_task_archive": _alias_record(
        "aiworkhub_task_archive", since="0.13.7", remove_in="0.14.0"
    ),
    "aiworkhub_manager_task_supersede": _alias_record(
        "aiworkhub_task_supersede", since="0.13.7", remove_in="0.14.0"
    ),
    **{
        name: _alias_record(f"aiworkhub_{name}", since="0.13.16", remove_in="0.14.0")
        for name in MCP_PREFIX_RENAMED_TOOLS
    },
})


def alias_canonical(tool_name: Any) -> str | None:
    """Canonical tool name for alias ``tool_name``, or None when it is no alias."""
    record = MCP_TOOL_ALIASES.get(tool_name) if isinstance(tool_name, str) else None
    return None if record is None else str(record["canonical"])


def canonical_tool_name(tool_name: Any) -> Any:
    """``tool_name``'s canonical tool name; a non-alias name is returned unchanged."""
    canonical = alias_canonical(tool_name)
    return tool_name if canonical is None else canonical


# NF-2026-02270: facet tools folded behind a parameter on a surviving tool. Each
# old name stays registered (same profile entry, same parameters) for one release
# as a thin alias that delegates to ``surviving_tool`` with ``facet`` and adds
# DEPRECATED_ALIAS_REPLY_KEY to its reply; a later card drops every name here.
# Kept apart from MCP_TOOL_ALIASES, whose names are same-parameter duplicates
# already unlisted on manager: these take their own parameters until removal.
DEPRECATED_ALIAS_REPLY_KEY = "deprecated_alias_of"
MCP_DEPRECATED_FACET_ALIASES: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    # NF-2026-00964: needfix_count stays a facet alias, of the renamed list tool.
    "needfix_count": MappingProxyType({
        "surviving_tool": "aiworkhub_needfix_list",
        "facet": MappingProxyType({"count_only": True}),
    }),
    "aiworkhub_task_codex_handoff_markdown": MappingProxyType({
        "surviving_tool": "aiworkhub_task_codex_handoff",
        "facet": MappingProxyType({"format": "markdown"}),
    }),
})

# NF-2026-00977: read-only tools folded so each question has one listed owner. Each
# record has the MCP_ALIAS_RECORD_KEYS shape (``canonical`` is the tool that now
# owns the question). Kept apart from MCP_TOOL_ALIASES on purpose: these old names
# are not served by deprecated_alias_delegate. Each keeps its own registered
# function and frozen input schema (tests/mcp_stdio_client_smoke.py pins both) and
# returns its pre-fold reply byte for byte, with no deprecation stamp, so
# ``bound_kwargs`` records the canonical call that answers the same question and is
# never merged into a call. aiworkhub_completion_inbox's review_queue facet lists
# the same review-state cards in its own shape, so that alias is not delegate-safe.
MCP_FOLDED_TOOL_ALIASES: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    "aiworkhub_task_review_summarize": _alias_record(
        "aiworkhub_review_packet",
        since="0.13.22",
        remove_in="0.14.0",
        bound_kwargs={"view": "checklist"},
    ),
    "aiworkhub_task_review_queue": _alias_record(
        "aiworkhub_completion_inbox", since="0.13.22", remove_in="0.14.0"
    ),
})

# Fold candidates NF-2026-02270 and NF-2026-00977 examined and kept, with the reason.
MCP_FOLD_KEPT_REASONS: Mapping[str, str] = MappingProxyType({
    "aiworkhub_dashboard_snapshot": (
        "not a duplicate: it is the only reader that joins storage health, queue counts, "
        "callback delivery, manager identity and repository routing in one call, and the "
        "VS Code webview reads its full=true shape; aiworkhub_task_plan_snapshot, "
        "aiworkhub_task_health and aiworkhub_roadmap_snapshot each return one of those parts only"
    ),
    "aiworkhub_agent_task_status": (
        "NF-2026-00977 fold into aiworkhub_task_show blocked: it is a "
        "tool_guard_hook.MANAGER_TOOLSEARCH_SELECT_NAMES name, which must stay listed, and "
        "aiworkhub_task_show's input schema is frozen in tests/mcp_stdio_client_smoke.py, so "
        "a per-request view cannot be added there without re-freezing that pin"
    ),
    "aiworkhub_task_codex_handoff": (
        "NF-2026-00977 fold into aiworkhub_task_show blocked: it is the surviving tool of the "
        "aiworkhub_task_codex_handoff_markdown facet alias, which "
        "tests/test_mcp_tool_surface_fold_nf02270.py pins as manager-listed, and both its and "
        "aiworkhub_task_show's input schemas are frozen in tests/mcp_stdio_client_smoke.py"
    ),
    "aiworkhub_task_show": (
        "NF-2026-00977 card-view survivor; gained no view parameter because its input schema is "
        "frozen in tests/mcp_stdio_client_smoke.py, so the per-request and handoff views it would "
        "absorb stay on aiworkhub_agent_task_status and aiworkhub_task_codex_handoff"
    ),
    "aiworkhub_completion_inbox": (
        "NF-2026-00977 queue survivor; its input schema is frozen in "
        "tests/mcp_stdio_client_smoke.py, so it gained no view parameter: its review_queue facet "
        "owns the review-queue question and the folded alias keeps the old reply shape"
    ),
})


def deprecated_alias_reply(alias: str, reply: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``reply`` stamped with the surviving tool name for deprecated ``alias``.

    Refuses (KeyError) a name MCP_DEPRECATED_FACET_ALIASES does not mark and
    (TypeError) a non-mapping reply, so an alias can never answer unmarked.
    """
    surviving = MCP_DEPRECATED_FACET_ALIASES[alias]["surviving_tool"]
    if not isinstance(reply, Mapping):
        raise TypeError(f"deprecated alias {alias} reply must be a mapping, got {type(reply).__name__}")
    stamped = dict(reply)
    stamped["server_tool"] = alias
    stamped[DEPRECATED_ALIAS_REPLY_KEY] = surviving
    return stamped


def alias_description(tool_name: str, cleaned: str) -> str:
    canonical = alias_canonical(tool_name)
    if canonical is None:
        return cleaned
    return f"Deprecated alias of {canonical}; call {canonical}. {cleaned}"


def tool_profile_visibility(name: Any, profile: str) -> str | None:
    """Return how ``profile`` exposes tool ``name``: listed, callable, or None.

    ``all`` lists every name. A name in MCP_TOOL_PROFILES is exposed only where
    its entry says. A name the table does not know (a tool registered without an
    entry, or a test's synthetic registry) keeps the pre-table manager rule --
    exposed on ``manager`` unless it is an ``aiworkhub_dashboard_*`` name -- so a
    new tool never silently leaves the manager surface; ``worker`` and
    ``dashboard`` expose only what the table names. A non-string name, which can
    be neither registered nor called, stays exposed on ``manager`` as before.
    An unknown profile exposes nothing.

    ``manager_lean`` (NF-2026-02521) has no rows: it can call exactly what
    ``manager`` can call, and lists only the MANAGER_LEAN_LISTED names among
    them. A non-string name is not exposed on it.
    """
    if profile == MCP_PROFILE_ALL:
        return MCP_VISIBILITY_LISTED
    if profile == MCP_PROFILE_MANAGER_LEAN:
        if not isinstance(name, str) or tool_profile_visibility(name, MCP_PROFILE_MANAGER) is None:
            return None
        return MCP_VISIBILITY_LISTED if name in MANAGER_LEAN_LISTED else MCP_VISIBILITY_CALLABLE
    if not isinstance(name, str):
        return MCP_VISIBILITY_LISTED if profile == MCP_PROFILE_MANAGER else None
    entry = MCP_TOOL_PROFILES.get(name)
    if entry is not None:
        return entry.get(profile)
    if profile == MCP_PROFILE_MANAGER and not name.startswith(MCP_DASHBOARD_TOOL_PREFIX):
        return MCP_VISIBILITY_LISTED
    return None


def exposing_profiles(name: Any) -> tuple[str, ...]:
    """Every profile that lists or calls ``name``, in MCP_PROFILES order, then ``all``."""
    named = [profile for profile in MCP_PROFILES if tool_profile_visibility(name, profile)]
    return (*named, MCP_PROFILE_ALL)


# RM-17 operator trust surface: every MCP tool whose function takes a ``confirm``
# parameter declares the approval action class (task_decomposition.
# APPROVAL_ACTION_CLASSES) it gates. Each of these tools purges, quarantines,
# archives, restores or rewrites stored records, so all map to
# ``destructive_storage``. The values are literals so this module stays
# stdlib-only; tests/test_approval_class_contract.py pins that the keys are
# exactly the confirm-gated tools of server and dashboard_mcp_app and that every
# value is an APPROVAL_ACTION_CLASSES member. No runtime behaviour reads this.
_DESTRUCTIVE_STORAGE = "destructive_storage"
TOOL_APPROVAL_CLASS: Mapping[str, str] = MappingProxyType({
    "aiworkhub_storage_recover_stranded_worktrees": _DESTRUCTIVE_STORAGE,
    "aiworkhub_needfix_transition": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_transition": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_storage_quarantine": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_storage_registration_prune": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_storage_restore": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_storage_purge": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_terminal_log_usage_backfill": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_terminal_log_quarantine": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_terminal_log_restore": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_terminal_log_purge": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_archive": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_restore": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_restart": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_quarantine": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_quarantine_restore": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_task_quarantine_purge": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_archive": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_restore": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_purge": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_convert_commit": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_link_existing_task": _DESTRUCTIVE_STORAGE,
    "aiworkhub_dashboard_needfix_reopen_superseded_task_link": _DESTRUCTIVE_STORAGE,
    # Pairs/unpairs LAN WorkHub Mail peers: a trust change, not a storage delete.
    "aiworkhub_dashboard_hub_mail_peers": "security_sensitive_change",
    # NF-2026-02819: confirm gates run_validation, which executes the card's
    # declared validation commands on the host against a corrected copy.
    "aiworkhub_manager_correction_prepare": "security_sensitive_change",
})


# NF-2026-02814: Claude Code defers every MCP tool behind ToolSearch, but loads
# a tools/list entry carrying ``_meta["anthropic/alwaysLoad"] = true`` upfront
# (2.1.285+; other clients ignore the vendor-prefixed key). One table names the
# small hot set per surface; ``with_always_load`` is the one place that stamps
# it, so the manager (server._stdio_tools_list) and worker/reviewer
# (stdio_fastmcp tools/list) builders cannot drift.
ALWAYS_LOAD_META_KEY = "anthropic/alwaysLoad"
MCP_HOT_SURFACE_MANAGER = "manager"
MCP_HOT_SURFACE_WORKER = "worker"
MCP_ALWAYS_LOAD_HOT_SET: Mapping[str, frozenset[str]] = MappingProxyType({
    MCP_HOT_SURFACE_MANAGER: frozenset({
        "aiworkhub_manager_source_graph_query",
        "aiworkhub_review_packet",
        "aiworkhub_claude_callback_wait",
        "aiworkhub_claude_callback_ack",
        "aiworkhub_manager_callback_wait",
        "aiworkhub_manager_callback_ack",
        "aiworkhub_task_show",
        "aiworkhub_agent_task_status",
        # NF-2026-03221: the most reloaded manager tools (ToolSearch reload counts).
        "aiworkhub_needfix_convert",
        "aiworkhub_agent_accept_review",
        "aiworkhub_needfix_add",
        "aiworkhub_needfix_show",
    }),
    MCP_HOT_SURFACE_WORKER: frozenset({
        "aiworkhub_worker_source_graph_query",
        "aiworkhub_worker_semantic_edit_prepare",
        "aiworkhub_worker_semantic_edit_apply",
        "aiworkhub_worker_validation_run",
    }),
})
# Byte budget for the compact-JSON of one surface's hot entries.
MCP_ALWAYS_LOAD_BUDGET_BYTES = 32768


def with_always_load(entry: dict[str, Any], hot_surface: str) -> dict[str, Any]:
    """Stamp ``_meta["anthropic/alwaysLoad"] = True`` on a hot tools/list entry.

    Only an entry whose ``name`` is in ``hot_surface``'s hot set is touched; any
    other ``_meta`` keys are preserved. Every other entry, and an unknown
    surface, is returned unchanged. Mutates and returns ``entry``.
    """
    name = entry.get("name")
    if not isinstance(name, str) or name not in MCP_ALWAYS_LOAD_HOT_SET.get(hot_surface, ()):
        return entry
    meta = entry.get("_meta")
    entry["_meta"] = {**meta, ALWAYS_LOAD_META_KEY: True} if isinstance(meta, dict) else {
        ALWAYS_LOAD_META_KEY: True
    }
    return entry
