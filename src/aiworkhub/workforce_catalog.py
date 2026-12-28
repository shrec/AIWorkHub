"""Repository-local model inventory backed by observed task outcomes.

Configuration declares capability only. Availability, quota and performance
are never invented: runtime readiness and canonical task/process evidence are
joined at read time, with missing observations labeled explicitly.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from threading import Lock
from typing import Any, Iterable, Iterator, Mapping

from . import (
    adapter_capability,
    cli_model_discovery,
    core,
    cost_ledger,
    learning_commit,
    model_settings,
    provider_route_contracts,
    repo_policy,
    runner_topic_policy,
    runtime_adapters,
    task_store,
    workforce_router,
)
from .platform_io import (
    AdvisoryLockTimeout,
    atomic_replace,
    lock_fd,
    posix_path_modes_supported,
    unlock_fd,
)


# Editor (vscode_lm) routes seed a single capability row per provider; when the
# live editor host reports a catalog, that seed expands to one row per
# discovered model.  Only these adapters read their model set from VS Code.
# NF-2026-01454 note: opencode_cli deliberately stays OUT of this set.  Its
# seed rows are concrete (exact models). Every other hosted model is a manager
# seat through the CLI list, not through family-stem expansion: the stem rule
# would copy a seed's review and high-risk supports onto every free-tier row.
# Discovered rows stay low-risk mechanical implementation workers, and they
# are also manager seats, including when repository policy disables them.
_DISCOVERY_ADAPTERS: frozenset[str] = frozenset({"glm_vscode_lm"})

# These adapters all execute through the VS Code Language Model API.  The
# model vendor (OpenAI, Anthropic, Zhipu, ...) and the subscription/transport
# owner are different identities: repository policy must be able to disable
# Copilot without also disabling a native Codex/Claude/provider route.
SCHEMA_ID = "aiworkhub.workforce_catalog.v1"
CATALOG_RELATIVE_PATH = Path(".aiworkhub/config/workforce.json")
AUDIT_RELATIVE_PATH = Path(".aiworkhub/config/workforce.audit.jsonl")
MAX_CATALOG_BYTES = 256 * 1024
MAX_WORKERS = 64
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MODEL_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,127}$")
ROUTE_CIRCUIT_COOLDOWN_SECONDS = 600.0
ROUTE_CIRCUIT_LOOKBACK_SECONDS = 86_400.0
# A sealed balance/quota refusal that names its own reset time keeps the route
# open until that time, which is routinely days away (a monthly credit limit).
# Such evidence is honoured past the ordinary lookback, up to this horizon, so
# the circuit does not silently close a day after the refusal.
ROUTE_CIRCUIT_RESET_HORIZON_SECONDS = 40 * 86_400.0
ROUTE_CIRCUIT_TRANSIENT_THRESHOLD = 2
# Availability is NOT time-gated.  It used to require a terminal success
# inside `ROUTE_CIRCUIT_LOOKBACK_SECONDS` for the editor-bridge/BYOK provider
# families, which made the gate self-locking: a route that is never available
# is never launched, so it can never earn the success that would make it
# available, and a route that worked last week reads as unavailable after a
# week away.  Absence of a recent success is the UNMEASURED case, not a
# measured failure, and this repository does not publish unmeasured as
# measured-negative.  A circuit breaker trips on observed FAILURES, and
# `_route_circuit` below already is that breaker -- correctly bounded to
# recent failures, with its own threshold and cooldown.  The round-trip
# observation remains published as evidence (`route_observation`) and remains
# available to ranking; it is no longer a gate, so the provider-membership
# switch that carried the asymmetry has no remaining reader and is gone.
# outcomes: the provider returned a usable result, so they close (never open)
# a route circuit and are never counted as provider-route failures.
_ROUTE_SUCCESS_STATES = frozenset(
    {"accepted", "review_ready", "validation_failed", "finalize_failed"}
)
# Route-terminal kinds that fail closed after a single authenticated,
# provider-owned terminal error rather than the transient retry threshold.
#
# ``model_not_found`` joins them because it is the same shape of fact as a
# dead credential: the provider's own sealed response says this route cannot
# serve this account, and treating it as transient cost 103 launches with 0
# accepts on ``codex_cli``/``gpt-5.4`` (NF-2026-00655).  A launch-class start
# failure (NF-2026-02086) is the sandbox's own equivalent: it cannot run the
# adapter at all, so the route stays skipped until a later start succeeds.
#
# Both sets are built on first use so ``reviewer_launch_refusal`` (the owner of
# the launch-class name) is not executed by a bare ``import aiworkhub.server``
# (NF-2026-01988 module budget).  The module-level names stay readable through
# ``__getattr__`` below.
def _route_long_cooldown_kinds() -> frozenset[str]:
    from . import reviewer_launch_refusal

    return frozenset({"model_not_found", reviewer_launch_refusal.LAUNCH_FAILURE_CLASS})


def _route_single_failure_kinds() -> frozenset[str]:
    return frozenset({"auth", "quota"}) | _route_long_cooldown_kinds()


_LAZY_ROUTE_KIND_SETS = {
    "_ROUTE_LONG_COOLDOWN_KINDS": _route_long_cooldown_kinds,
    "_ROUTE_SINGLE_FAILURE_KINDS": _route_single_failure_kinds,
}


def __getattr__(name: str) -> Any:
    factory = _LAZY_ROUTE_KIND_SETS.get(name)
    if factory is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return factory()


# NF-2026-01674: the kinds an AUTOMATIC reroute may act on -- a named subset of
# ``_ROUTE_SINGLE_FAILURE_KINDS``.  A refused balance or a dead credential
# belongs to the route, so moving the card to another route is the repair.
# ``model_not_found`` stays out on purpose: it names an identity this account
# does not have, a card-creation defect the manager must see rather than one a
# silent reroute papers over.  Every multi-failure kind (transient,
# harness_behaviour) can clear without touching the card.
QUOTA_REROUTE_FAILURE_KINDS = frozenset({"auth", "quota"})
QUOTA_CIRCUIT_REROUTE_SCHEMA_ID = "aiworkhub.quota_circuit_reroute.v1"
# Sealed, provider-owned structured terminal error codes.  These are honoured
# only from an error object the transport sealed itself; the free-form ``error``
# string and any assistant/model prose are never scanned for them, so a model
# cannot spoof a balance/quota or refresh-token failure into a route circuit.
_ROUTE_QUOTA_ERROR_CODES = frozenset({
    "insufficient_balance", "insufficient_quota",
    "balance_exhausted", "quota_exhausted",
})
_ROUTE_AUTH_ERROR_CODES = frozenset({
    "invalid_grant", "unknown_refresh_token",
    "invalid_api_key", "unauthorized",
    "authentication_failed", "authorization_failed",
})
# The provider says the model does not exist, or does not exist for this
# account/subscription.  These codes are sealed by the transport that read the
# response body; a 400 alone is NOT one of them, because a bad request is
# usually the caller's payload rather than the route.
_ROUTE_MODEL_ERROR_CODES = frozenset({
    "model_not_found", "model_not_supported",
    "unknown_model", "model_not_available",
})
_ROUTE_TRANSIENT_MARKERS = (
    "provider_timeout", "mcp_request_timeout", "no_terminal_event",
    "empty_provider_response", "direct app-server input", "turn/start failed",
    "access is denied", "mcp_unavailable", "malformed_stream",
)


def execution_runner(worker_id: str, adapter_id: str) -> str:
    """Return the stable worker identity used by create+launch receipts.

    Workforce selection used to return adapter/model without the third exact
    identity required by task creation and launch.  Managers consequently
    reused their own ``codex`` identity, which preflight accepted but the
    card-scoped claim gate correctly rejected.  Keep the identity derived and
    deterministic so the rank receipt is directly executable.
    """

    family = {
        "claude_cli": "claude",
        "codex_cli": "codex",
        "deepseek_vscode_lm": "deepseek",
        "deepseek_copilot_cli": "deepseek",
        "deepseek_manual": "deepseek",
        "glm_vscode_lm": "glm",
        "glm_copilot_cli": "glm",
        "grok_kilo_cli": "grok",
        "vscode_lm": "copilot",
        "opencode_cli": "opencode",
    }.get(str(adapter_id).strip(), "worker")
    slug = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(worker_id).strip()).strip("_.:-")
    remainder = slug
    for separator in ("_", "-", ".", ":"):
        prefix = family + separator
        if slug.casefold().startswith(prefix.casefold()):
            remainder = slug[len(prefix) :]
            break
    candidate = f"{family}_{remainder or slug}"
    if len(candidate) <= 128 and _TOKEN_RE.fullmatch(candidate):
        return candidate
    digest = hashlib.sha256(
        f"{worker_id}\0{adapter_id}".encode("utf-8")
    ).hexdigest()[:12]
    return f"{candidate[:115].rstrip('_.:-')}_{digest}"


def match_reroute_routes(
    workers: Iterable[Mapping[str, Any]],
    to_runner: str,
    to_adapter_id: str,
    identity_tuple: tuple[str, ...],
) -> tuple[list[Mapping[str, Any]], str]:
    """Select the catalog rows a reroute target names, and the runner to record.

    A row is named by its ``execution_runner``; NF-2026-01602 also lets any
    member of the runner's identity tuple select that runner's single row.
    NF-2026-01761: when no row carries ``to_runner`` as its execution runner,
    the catalog ``worker_id`` (``xai_grok-4.7``) selects rows on the requested
    adapter and the canonical ``execution_runner`` (never the worker_id) is
    returned.  Zero or several rows stay the caller's refusal.
    """

    # NF-2026-01185: a duplicate runner+adapter is resolved once, by
    # resolve_duplicate_routes, so reroute matches the row rank offers.
    rows = [
        row for row in resolve_duplicate_routes(workers)
        if not row.get("duplicate_route_of")
    ]
    runner_routes = [
        route for route in rows if str(route.get("execution_runner") or "") == to_runner
    ]
    route_matches = [
        route
        for route in runner_routes
        if str(route.get("effective_adapter_id") or "") == to_adapter_id
    ]
    if (
        not route_matches
        and len(runner_routes) == 1
        and to_adapter_id in identity_tuple
        and str(runner_routes[0].get("effective_adapter_id") or "") in identity_tuple
    ):
        route_matches = runner_routes
    if not runner_routes:
        route_matches = [
            route
            for route in rows
            if str(route.get("worker_id") or "") == to_runner
            and str(route.get("effective_adapter_id") or "") == to_adapter_id
            and str(route.get("execution_runner") or "")
        ]
    if len(route_matches) != 1:
        return route_matches, to_runner
    return route_matches, str(route_matches[0].get("execution_runner") or "") or to_runner


def route_identity(route: Mapping[str, Any]) -> tuple[str, str]:
    """The launch identity a catalog row advertises: ``(runner, adapter)``.

    The adapter is the EFFECTIVE one (a codex_cli row that fell back to
    vscode_lm launches on vscode_lm), and the runner is the row's own
    ``execution_runner`` -- the value reroute matches and the card stores.
    """

    adapter = str(route.get("effective_adapter_id") or route.get("adapter_id") or "")
    runner = str(route.get("execution_runner") or "") or (
        execution_runner(str(route.get("worker_id") or ""), adapter) if adapter else ""
    )
    return runner, adapter


def route_eligibility(
    route: Mapping[str, Any],
    *,
    card: Mapping[str, Any] | None = None,
    card_unreadable: str = "",
    card_unknown: str = "",
) -> str:
    """NF-2026-01185: THE route-eligibility rule; ``""`` or the named blocker.

    The catalog's ``launch_eligible``, rank's availability and reroute's
    acceptance all call this, so a route rank offers is one reroute and launch
    accept.  With a ``card``, a vscode_lm-family route is refused FIRST (as
    launch consults capability before bridge readiness) when the card's
    validation needs a native toolchain or shell -- the exact check launch
    applies (``adapter_capability.reject_incapable``); ``card_unreadable``
    names a card that could not be read and refuses those routes too.
    NF-2026-02830: ``card_unknown`` (the lookup state of a card that was not
    found) refuses those routes as ``capability:capability_unknown:<lookup>``
    when no card is loaded; it is empty unless the caller requires evidence.
    ``enabled`` and ``available`` (the catalog's published startability-and-
    circuit verdict) must be present and true.  ``launch_eligible`` is only
    refused when explicitly false: build_catalog publishes it equal to
    ``available`` and flips both together, while rank fixtures carry only
    ``available``.  A duplicate runner+adapter loser
    (see :func:`resolve_duplicate_routes`) is never eligible.
    """

    if card is not None or card_unreadable or card_unknown:
        from . import process_launcher  # local import: cycle-safe (launcher -> catalog)

        if route_identity(route)[1] in process_launcher._VSCODE_LM_IN_PROCESS_ADAPTERS:
            if card_unreadable:
                return f"capability:card_unreadable:{card_unreadable}"
            if card is None:
                # NF-2026-02830: no loaded card means no proof this adapter
                # serves the card; only a caller that asked for evidence
                # passes ``card_unknown``, so every other caller is unchanged.
                return f"capability:capability_unknown:{card_unknown}"
            blocker = adapter_capability.card_capability_blocker(card)
            if blocker:
                return f"capability:{blocker}"
    if not route.get("enabled"):
        return "workforce_route_disabled"
    if not route.get("available") or route.get("launch_eligible") is False:
        return "workforce_route_unavailable"
    duplicate_of = str(route.get("duplicate_route_of") or "")
    if duplicate_of:
        return f"workforce_route_duplicate:winner={duplicate_of}"
    return ""


def resolve_duplicate_routes(workers: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Copy ``workers`` marking every row whose launch identity another owns.

    Rows sharing one :func:`route_identity` are one launch identity (the card
    stores only the runner), so exactly one is kept: an eligible row first,
    then one launching on its declared adapter, then the lexical
    ``(worker_id, model)``.  Each loser gets ``duplicate_route_of=<winner>``.
    Idempotent: earlier marks are recomputed, never trusted.
    """

    rows = [dict(item) for item in workers if isinstance(item, Mapping)]
    groups: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(rows):
        row.pop("duplicate_route_of", None)
        identity = route_identity(row)
        if all(identity):
            groups.setdefault(identity, []).append(index)
    for members in groups.values():
        if len(members) < 2:
            continue
        winner = min(
            members,
            key=lambda index: (
                bool(route_eligibility(rows[index])),
                bool(rows[index].get("adapter_fallback_used")),
                str(rows[index].get("worker_id") or ""),
                str(rows[index].get("model") or ""),
                index,
            ),
        )
        for index in members:
            if index != winner:
                rows[index]["duplicate_route_of"] = str(rows[winner].get("worker_id") or "")
    return rows


def advertised_route_hint(
    workers: Iterable[Mapping[str, Any]], to_runner: str, to_adapter_id: str
) -> str:
    """Name the route a row advertises when it launches on another adapter.

    A codex_cli row whose effective adapter fell back to vscode_lm still
    carries ``adapter_id=codex_cli``; a reroute naming that declared pair is
    absent, and this names the runner+adapter rank lists for the same row.
    """

    for row in workers:
        if not isinstance(row, Mapping):
            continue
        declared = str(row.get("adapter_id") or "")
        runner, adapter = route_identity(row)
        worker_id = str(row.get("worker_id") or "")
        if (
            declared == to_adapter_id
            and adapter != to_adapter_id
            and to_runner in {worker_id, execution_runner(worker_id, declared)}
        ):
            return f":advertised_route=runner={runner}:adapter={adapter}"
    return ""


_ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_])"
)
_OPENCODE_MODELS_MAX_BYTES = 64 * 1024
# NF-2026-01454: the hosted catalog grew past 64 entries (measured 74 on
# 2026-10-11), and the cap silently dropped the tail of the alphabetical
# listing -- ``xai/grok-4.7`` was listed by the CLI but invisible to the
# manager picker.  256 keeps the parse bounded while covering the provider's
# realistic model surface with headroom.
_OPENCODE_MODELS_MAX_ROWS = 256
# Public alias: dashboard_mcp_app mirrors this cap for its own upstream
# identity ceiling so the two can never drift apart.
OPENCODE_MODELS_MAX_ROWS = _OPENCODE_MODELS_MAX_ROWS


def parse_opencode_models_output(raw: str | bytes | None) -> list[str]:
    """Parse bounded ``opencode models`` text into exact provider/model ids."""

    if raw is None:
        return []
    if isinstance(raw, bytes):
        if len(raw) > _OPENCODE_MODELS_MAX_BYTES:
            return []
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return []
    elif isinstance(raw, str):
        if len(raw.encode("utf-8")) > _OPENCODE_MODELS_MAX_BYTES:
            return []
        text = raw
    else:
        return []
    cleaned = _ANSI_ESCAPE_RE.sub("", text).replace("\x00", "")
    candidates: list[str] = []
    stripped = cleaned.strip()
    if stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, list) and all(isinstance(item, str) for item in payload):
            candidates = list(payload)
    if not candidates:
        for line in cleaned.splitlines():
            token = line.strip().split()[0] if line.strip() else ""
            if token:
                candidates.append(token)
    discovered: list[str] = []
    seen: set[str] = set()
    for value in candidates:
        identity, error = runtime_adapters.resolve_opencode_model(str(value).strip())
        if error or not identity or not _MODEL_TOKEN_RE.fullmatch(identity):
            continue
        if identity in seen:
            continue
        seen.add(identity)
        discovered.append(identity)
        if len(discovered) >= _OPENCODE_MODELS_MAX_ROWS:
            break
    return discovered


# Keep the declared worker/provider/model identity stable while allowing an
# equivalent launch transport when the preferred VS Code LM surface is not
# visible in the current host.  The effective adapter remains explicit in the
# catalog response; this is routing evidence, not fabricated credential/quota
# evidence.
_WORKER_ADAPTER_FALLBACKS: dict[str, tuple[str, ...]] = {
    # First-party Claude subscription workers never fall back to the editor
    # broker.  A VS Code/Copilot Claude model is a distinct authorization and
    # billing surface, and a Claude Code-contributed LM may be visible while
    # yielding no background response parts.  Copilot-owned Claude workers
    # must be declared explicitly with their own ``copilot_*`` identity.
    "codex_cli": ("vscode_lm",),
    "deepseek_vscode_lm": ("vscode_lm", "deepseek_copilot_cli"),
    "glm_vscode_lm": ("vscode_lm", "glm_copilot_cli"),
}

_EDITOR_MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "haiku": ("claude-haiku-4.5",),
    "sonnet": ("claude-sonnet-5", "claude-sonnet-4.6", "claude-sonnet-4.5"),
    "opus": ("claude-opus-5", "claude-opus-4.8-fast", "claude-opus-4.8"),
}


DEFAULT_WORKERS: tuple[dict[str, Any], ...] = (
    {"worker_id": "claude-haiku", "adapter_id": "claude_cli", "model": "haiku", "provider": "anthropic", "supports": ["mechanical", "code", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 200_000, "max_risk": "medium", "quality_ceiling": 0.85},
    {"worker_id": "claude-sonnet-5", "adapter_id": "claude_cli", "model": "sonnet", "provider": "anthropic", "supports": ["mechanical", "code", "research", "linguistic", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 1_000_000, "max_risk": "high", "quality_ceiling": 0.97, "reviewer": True},
    {"worker_id": "claude-opus-5", "adapter_id": "claude_cli", "model": "opus", "provider": "anthropic", "supports": ["code", "research", "linguistic", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 1_000_000, "max_risk": "critical", "quality_ceiling": 1.0},
    {"worker_id": "gpt-5.5", "adapter_id": "codex_cli", "model": "gpt-5.5", "provider": "openai", "supports": ["code", "research", "linguistic", "review"], "tools": ["filesystem", "source-graph"], "max_context_tokens": 921_000, "max_risk": "critical", "quality_ceiling": 1.0},
    {"worker_id": "gpt-5.3-codex", "adapter_id": "codex_cli", "model": "gpt-5.3-codex", "provider": "openai", "supports": ["mechanical", "code", "review"], "tools": ["filesystem", "source-graph"], "max_context_tokens": 272_000, "max_risk": "high", "quality_ceiling": 0.96},
    {"worker_id": "gpt-5.3-codex-spark", "adapter_id": "codex_cli", "model": "gpt-5.3-codex-spark", "provider": "openai", "supports": ["mechanical", "code"], "tools": ["filesystem", "source-graph"], "max_context_tokens": 272_000, "max_risk": "medium", "quality_ceiling": 0.88},
    {"worker_id": "deepseek-v4-pro", "adapter_id": "deepseek_vscode_lm", "model": "deepseek-v4-pro", "provider": "deepseek", "supports": ["mechanical", "code", "research", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 1_000_000, "max_risk": "high", "quality_ceiling": 0.96},
    {"worker_id": "deepseek-v4-flash", "adapter_id": "deepseek_vscode_lm", "model": "deepseek-v4-flash", "provider": "deepseek", "supports": ["mechanical", "code"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 1_000_000, "max_risk": "medium", "quality_ceiling": 0.86},
    {"worker_id": "glm-5.2", "adapter_id": "glm_vscode_lm", "model": "glm-5.2", "provider": "zhipu", "supports": ["mechanical", "code", "research", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 1_000_000, "max_risk": "high", "quality_ceiling": 0.95},
    {"worker_id": "grok-4.6", "adapter_id": "grok_kilo_cli", "model": "xai/grok-4.6", "provider": "xai", "supports": ["mechanical", "code", "research", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 256_000, "max_risk": "high", "quality_ceiling": 0.97},
    # OpenCode seat seeds (NF-2026-01454): the manager picker and
    # ``catalog_declares_route`` refused every opencode_cli model because no
    # catalog row carried the adapter, so a manager chat that asked for Muse
    # died with ``manager_backend_unavailable`` even though the CLI was
    # installed, authenticated and serving.  Every other hosted model stays
    # CLI-discovered through the ``authorize_selected_route`` fallback (see
    # the note above ``_DISCOVERY_ADAPTERS``), so it needs no catalog edit.
    {"worker_id": "opencode-grok-4.6", "adapter_id": "opencode_cli", "model": "opencode-go/grok-4.6", "provider": "opencode", "supports": ["mechanical", "code", "research", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 256_000, "max_risk": "high", "quality_ceiling": 0.97, "reviewer": True},
    {"worker_id": "opencode-muse-spark-1.3", "adapter_id": "opencode_cli", "model": "opencode-go/muse-spark-1.3-contributor", "provider": "opencode", "supports": ["mechanical", "code", "research", "linguistic", "review"], "tools": ["filesystem", "source-graph", "session-manager", "ai-memory", "kb", "semantic-edit"], "max_context_tokens": 256_000, "max_risk": "high", "quality_ceiling": 0.96},
)


class WorkforceCatalogError(RuntimeError):
    pass


def policy_route_identity(provider: str, adapter_id: str) -> tuple[str, str]:
    """Return the repository-policy owner for one effective launch route.

    Editor-hosted models are paid/authorized through the Copilot/VS Code LM
    surface even when their model vendor is GLM, DeepSeek or OpenAI.  Collapse
    the implementation-specific editor adapters into one stable policy key so
    a single Copilot switch, and its exact per-model children, gate every such
    route consistently.
    """

    return model_settings.policy_route_identity(provider, adapter_id)


POLICY_BLOCKER = "repository_model_policy"
WORKER_DISABLED_BLOCKER = "worker_disabled_in_workforce_catalog"


def _policy_identity(provider: str, adapter_id: str, model: str) -> dict[str, str]:
    """The exact repository-policy leaf that owns one launch route."""
    owner, transport = policy_route_identity(provider, adapter_id)
    return {"provider": owner, "adapter": transport, "model": model}


def _set_model_policy(
    root: Path,
    worker: Mapping[str, Any],
    enabled: bool,
    *,
    actor: Mapping[str, str],
    revision: int,
) -> None:
    """Toggle ``worker``'s models.json leaf through the dashboard's own path.

    An enable also opens the vendor spelling of the same route: the launcher
    checks both gates, and this worker's reply names both.
    """
    provider, adapter_id, model = worker["provider"], worker["adapter_id"], worker["model"]
    try:
        owner, transport = model_settings.policy_identity_for_adapter(adapter_id)
        if policy_route_identity(provider, adapter_id) != (owner, transport):
            raise WorkforceCatalogError(
                f"worker_policy_provider_unknown:{provider}:adapter={adapter_id}:expected={owner}"
            )
        state = model_settings.update(
            root,
            provider=owner,
            adapter=transport,
            model=model,
            enabled=enabled,
            expected_revision=model_settings.load(root)["revision"],
        )
        if enabled and not model_settings.evaluate_state(
            state, provider=provider, adapter=adapter_id, model=model
        ):
            state = model_settings.update(
                root,
                provider=provider,
                adapter=adapter_id,
                model=model,
                enabled=True,
                expected_revision=state["revision"],
            )
    except model_settings.ModelSettingsError as exc:
        raise WorkforceCatalogError(f"repository_model_policy_update_failed:{exc}") from exc
    _append_audit(
        root,
        actor,
        "policy_enabled" if enabled else "policy_disabled",
        worker["worker_id"],
        revision,
        detail={
            "policy_identity": {"provider": owner, "adapter": transport, "model": model},
            "policy_revision": state["revision"],
        },
    )


def _upsert_launch_report(root: Path, worker: Mapping[str, Any]) -> dict[str, Any]:
    """Configuration-level launch verdict for one just-written worker.

    Host readiness and failure circuits are the catalog's to report; this names
    only what the repository's own files decide, for the DECLARED adapter.  The
    catalog row follows the adapter a ready host falls back to, so a blocked
    worker also lists the fallbacks the policy leaves open.
    """
    provider, adapter_id, model = worker["provider"], worker["adapter_id"], worker["model"]
    report: dict[str, Any] = {
        "adapter_id": adapter_id,
        "policy_identity": None,
        "blocked_policy_keys": [],
        "policy_open_fallbacks": [],
    }
    try:
        report["policy_identity"] = _policy_identity(provider, adapter_id, model)
        state = model_settings.load(root)
        report["blocked_policy_keys"] = model_settings.disabled_policy_keys(
            state, provider=provider, adapter=adapter_id, model=model
        )
        policy_blocked = bool(report["blocked_policy_keys"])
        if policy_blocked:
            report["policy_open_fallbacks"] = [
                fallback
                for fallback in _WORKER_ADAPTER_FALLBACKS.get(adapter_id, ())
                if not model_settings.disabled_policy_keys(
                    state, provider=provider, adapter=fallback, model=model
                )
            ]
    except model_settings.ModelSettingsError as exc:
        report["policy_error"] = str(exc)
        policy_blocked = True
    if policy_blocked:
        blocked_by = POLICY_BLOCKER
    else:
        blocked_by = "" if worker["enabled"] else WORKER_DISABLED_BLOCKER
    return {**report, "launchable": not blocked_by, "blocked_by": blocked_by}


def model_identity_valid(value: str) -> bool:
    """Return whether a discovered model id is safe for policy persistence."""

    return bool(_MODEL_TOKEN_RE.fullmatch(str(value)))


def catalog_path(repo_root: Path | str) -> Path:
    return Path(repo_root).resolve() / CATALOG_RELATIVE_PATH


def _tokens(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 32:
        raise WorkforceCatalogError(f"{field}_must_be_bounded_list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _TOKEN_RE.fullmatch(item):
            raise WorkforceCatalogError(f"{field}_invalid_token")
        normalized = item.strip().lower()
        if normalized not in out:
            out.append(normalized)
    return out


def _worker(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise WorkforceCatalogError("worker_must_be_object")
    worker_id = str(value.get("worker_id") or "").strip()
    adapter_id = str(value.get("adapter_id") or "").strip()
    model = str(value.get("model") or "").strip()
    provider = str(value.get("provider") or "").strip().lower()
    if (
        not all(_TOKEN_RE.fullmatch(item) for item in (worker_id, adapter_id, provider))
        or not _MODEL_TOKEN_RE.fullmatch(model)
    ):
        raise WorkforceCatalogError("worker_identity_invalid")
    if adapter_id not in repo_policy.DEFAULT_POLICY["providers"]["allowed_adapters"]:
        raise WorkforceCatalogError("worker_adapter_unsupported")
    max_context = value.get("max_context_tokens", 0)
    if isinstance(max_context, bool) or not isinstance(max_context, int) or not 0 <= max_context <= 10_000_000:
        raise WorkforceCatalogError("max_context_tokens_out_of_range")
    risk = str(value.get("max_risk") or "medium").strip().lower()
    if risk not in workforce_router.RISK_ORDER:
        raise WorkforceCatalogError("max_risk_invalid")
    try:
        ceiling = float(value.get("quality_ceiling", 1.0))
        adjustment = float(value.get("manager_score_adjustment", 0.0))
    except (TypeError, ValueError, OverflowError) as exc:
        raise WorkforceCatalogError("worker_score_invalid") from exc
    if not math.isfinite(ceiling) or not 0.0 <= ceiling <= 1.0:
        raise WorkforceCatalogError("quality_ceiling_out_of_range")
    if not math.isfinite(adjustment) or not -20.0 <= adjustment <= 20.0:
        raise WorkforceCatalogError("manager_score_adjustment_out_of_range")
    supports = _tokens(value.get("supports"), "supports")
    if not supports or set(supports) - set(workforce_router.TASK_KINDS):
        raise WorkforceCatalogError("worker_supports_invalid")

    def _role_bool(key: str, default: bool) -> bool:
        if key not in value:
            return default
        raw = value[key]
        if isinstance(raw, bool):
            return raw
        raise WorkforceCatalogError("worker_roles_invalid")

    manager = _role_bool("manager", True)
    implementation_worker = _role_bool("implementation_worker", True)
    reviewer = _role_bool("reviewer", False)

    runner_id = execution_runner(worker_id, adapter_id)
    if adapter_id == "codex_cli" or runner_id == "codex" or runner_id.startswith("codex_gpt"):
        manager, implementation_worker, reviewer = True, False, False

    return {
        "worker_id": worker_id,
        "adapter_id": adapter_id,
        "model": model,
        "provider": provider,
        "enabled": bool(value.get("enabled", True)),
        "supports": supports,
        "tools": _tokens(value.get("tools", []), "tools"),
        "max_context_tokens": max_context,
        "max_risk": risk,
        "quality_ceiling": ceiling,
        "manager_score_adjustment": adjustment,
        "manager": manager,
        "implementation_worker": implementation_worker,
        "reviewer": reviewer,
    }


def validate_catalog(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("schema_id") != SCHEMA_ID:
        raise WorkforceCatalogError("catalog_schema_invalid")
    raw_workers = value.get("workers")
    if not isinstance(raw_workers, list) or len(raw_workers) > MAX_WORKERS:
        raise WorkforceCatalogError("workers_must_be_bounded_list")
    workers = [_worker(item) for item in raw_workers]
    ids = [item["worker_id"] for item in workers]
    if len(ids) != len(set(ids)):
        raise WorkforceCatalogError("duplicate_worker_id")
    revision = value.get("revision", 1)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
        raise WorkforceCatalogError("catalog_revision_invalid")
    return {"schema_id": SCHEMA_ID, "revision": revision, "workers": workers}


def _default_catalog() -> dict[str, Any]:
    return validate_catalog({"schema_id": SCHEMA_ID, "revision": 1, "workers": [dict(item, enabled=True, manager_score_adjustment=0.0) for item in DEFAULT_WORKERS]})


def _merge_new_builtin_workers(catalog: dict[str, Any]) -> dict[str, Any]:
    """Expose newly shipped built-ins without overwriting repository choices."""

    existing = {str(row["worker_id"]) for row in catalog["workers"]}
    additions = [
        dict(item, enabled=True, manager_score_adjustment=0.0)
        for item in DEFAULT_WORKERS
        if str(item["worker_id"]) not in existing
    ]
    if not additions:
        return catalog
    return validate_catalog(
        {
            "schema_id": catalog["schema_id"],
            "revision": catalog["revision"],
            "workers": [*catalog["workers"], *additions],
        }
    )


def _atomic_write(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(payload) > MAX_CATALOG_BYTES:
        raise WorkforceCatalogError("catalog_too_large")
    fd, name = tempfile.mkstemp(prefix=".workforce-", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        if (
            posix_path_modes_supported()
            and os.fstat(fd).st_mode & 0o777 != 0o600
        ):
            os.chmod(tmp, 0o600)
        handle = os.fdopen(fd, "wb")
        fd = -1  # ownership transferred to ``handle``
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp, path)
        if posix_path_modes_supported() and path.stat().st_mode & 0o777 != 0o600:
            os.chmod(path, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def load_catalog(repo_root: Path | str) -> dict[str, Any]:
    path = catalog_path(repo_root)
    if not path.exists():
        return {**_default_catalog(), "configured": False}
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CATALOG_BYTES:
        raise WorkforceCatalogError("catalog_file_invalid")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkforceCatalogError(f"catalog_invalid_json:{type(exc).__name__}") from exc
    return {**_merge_new_builtin_workers(validate_catalog(value)), "configured": True}


def ensure_catalog(repo_root: Path | str) -> tuple[Path, bool]:
    root = Path(repo_root).resolve()
    if not (root / ".aiworkhub/project.json").is_file():
        raise WorkforceCatalogError("repository_not_initialized")
    path = catalog_path(root)
    if path.exists():
        load_catalog(root)
        return path, False
    _atomic_write(path, _default_catalog())
    return path, True


@contextmanager
def _catalog_update_lock(root: Path) -> Iterator[None]:
    """Serialize catalog read-modify-write across threads and processes."""

    path = catalog_path(root)
    lock_path = path.with_name(f".{path.name}.lock")
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise WorkforceCatalogError(
            f"workforce_catalog_lock_unavailable:{type(exc).__name__}"
        ) from exc
    acquired = False
    try:
        try:
            lock_fd(fd, blocking=True)
            acquired = True
        except (AdvisoryLockTimeout, OSError) as exc:
            raise WorkforceCatalogError("workforce_catalog_update_busy") from exc
        yield
    finally:
        if acquired:
            unlock_fd(fd)
        os.close(fd)


def _append_audit(
    root: Path,
    actor: Mapping[str, str],
    action: str,
    worker_id: str,
    revision: int,
    detail: Mapping[str, Any] | None = None,
) -> None:
    path = root / AUDIT_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {
        **(detail or {}),
        "schema_id": "aiworkhub.workforce_audit.v1",
        "timestamp": datetime.now().astimezone().isoformat(),
        "action": action,
        "worker_id": worker_id,
        "revision": revision,
        "role": str(actor.get("role") or "manager")[:40],
        "provider": str(actor.get("provider") or "manager")[:80],
        "actor_id_suffix": str(actor.get("actor_id") or "")[-12:],
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def upsert_worker(repo_root: Path | str, worker: Mapping[str, Any], *, actor: Mapping[str, str]) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    with _catalog_update_lock(root):
        return _upsert_worker_locked(root, worker, actor=actor)


def _upsert_worker_locked(repo_root: Path | str, worker: Mapping[str, Any], *, actor: Mapping[str, str]) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    ensure_catalog(root)
    catalog = load_catalog(root)
    workers = [dict(item) for item in catalog["workers"]]
    incoming = dict(worker)
    # A catalog row sent back carries policy_enabled as its verdict, next to
    # blocked_policy_keys; only a bare field is a request to write the policy.
    has_policy_request = (
        "policy_enabled" in incoming and "blocked_policy_keys" not in incoming
    )
    policy_request = incoming.pop("policy_enabled", None)
    if has_policy_request and not isinstance(policy_request, bool):
        raise WorkforceCatalogError("worker_policy_enabled_must_be_bool")
    provided_roles = {
        role
        for role in ("manager", "implementation_worker", "reviewer")
        if role in incoming
    }
    existing = next(
        (
            item
            for item in workers
            if item["worker_id"] == str(incoming.get("worker_id") or "").strip()
        ),
        None,
    )
    # The public manager upsert predates explicit role flags. Preserve the
    # canonical roles when that bounded surface updates capabilities, rather
    # than silently resetting a reviewer route to the legacy defaults.
    if existing is not None:
        for role in ("manager", "implementation_worker", "reviewer"):
            incoming.setdefault(role, existing[role])
    normalized = _worker(incoming)
    # NF-2026-00549 slice A: fold a variant runner-id spelling onto the one
    # already-registered canonical identity (runner_topic_policy is the single
    # grammar authority). An accepted upsert must never persist a second
    # spelling of an existing runner, because the launcher would then fail to
    # resolve it with workforce_route_absent. A spelling that folds onto a
    # registered runner but carries a conflicting adapter/model/provider is an
    # unresolvable identity and is rejected with a deterministic named reason.
    registered_runner_ids = {
        execution_runner(item["worker_id"], item["adapter_id"]): item["worker_id"]
        for item in workers
    }
    incoming_runner = execution_runner(
        normalized["worker_id"], normalized["adapter_id"]
    )
    canonical_runner = runner_topic_policy.canonical_runner_id(
        incoming_runner, registered_runner_ids.keys()
    )
    if canonical_runner is not None and canonical_runner != incoming_runner:
        registered_worker_id = registered_runner_ids[canonical_runner]
        registered_worker = next(
            item for item in workers if item["worker_id"] == registered_worker_id
        )
        if (
            normalized["adapter_id"] != registered_worker["adapter_id"]
            or normalized["model"] != registered_worker["model"]
            or normalized["provider"] != registered_worker["provider"]
        ):
            raise WorkforceCatalogError("runner_id_variant_identity_conflict")
        normalized["worker_id"] = registered_worker_id
        for role in ("manager", "implementation_worker", "reviewer"):
            if role not in provided_roles:
                normalized[role] = registered_worker[role]
    index = next((idx for idx, item in enumerate(workers) if item["worker_id"] == normalized["worker_id"]), None)
    action = "updated" if index is not None else "created"
    if index is None:
        if len(workers) >= MAX_WORKERS:
            raise WorkforceCatalogError("worker_limit_reached")
        workers.append(normalized)
    else:
        workers[index] = normalized
    revision = int(catalog["revision"]) + 1
    payload = validate_catalog({"schema_id": SCHEMA_ID, "revision": revision, "workers": workers})
    path = catalog_path(root)
    previous = json.loads(path.read_text(encoding="utf-8"))
    _atomic_write(path, payload)
    if has_policy_request:
        try:
            _set_model_policy(root, normalized, policy_request, actor=actor, revision=revision)
        except Exception:
            # The catalog lock is still held, so the prior revision goes back
            # whole: a refused or failed toggle leaves both files as they were.
            _atomic_write(path, previous)
            raise
    _append_audit(root, actor, action, normalized["worker_id"], revision)
    return {
        "ok": True,
        "action": action,
        "worker_id": normalized["worker_id"],
        "revision": revision,
        **_upsert_launch_report(root, normalized),
    }


def _iso_seconds(start: Any, finish: Any) -> float | None:
    try:
        first = datetime.fromisoformat(str(start))
        last = datetime.fromisoformat(str(finish))
    except (TypeError, ValueError):
        return None
    return max(0.0, (last - first).total_seconds())


def _process_event_epoch(process: Mapping[str, Any]) -> float | None:
    for field in ("finished_at", "timestamp", "started_at"):
        raw = process.get(field)
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _sealed_provider_error(process: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the sealed, provider-owned structured terminal error, if present.

    Only an error object the provider transport sealed itself (``owner`` is the
    provider and ``sealed`` is exactly ``True``) is trusted.  Arbitrary
    assistant/model prose -- including free-form ``error`` text that merely
    contains ``402`` or ``insufficient_balance`` -- is never a classification
    signal, so substring spoofing cannot forge a balance/quota or refresh-token
    failure into a route circuit.
    """

    sealed = process.get("provider_error")
    if not isinstance(sealed, Mapping):
        return None
    if str(sealed.get("owner") or "").strip().casefold() != "provider":
        return None
    if sealed.get("sealed") is not True:
        return None
    return sealed


def _sealed_error_kind(sealed: Mapping[str, Any]) -> str:
    code = str(sealed.get("code") or "").strip().casefold()
    status = sealed.get("http_status")
    status_code = (
        status if isinstance(status, int) and not isinstance(status, bool) else 0
    )
    if status_code == 402 or code in _ROUTE_QUOTA_ERROR_CODES:
        return "quota"
    if status_code in {401, 403} or code in _ROUTE_AUTH_ERROR_CODES:
        return "auth"
    # Keyed on the sealed machine code only, never on the status: a bare 400
    # is an unusable-request signal that usually belongs to the payload, while
    # these codes are the provider naming the ROUTE as the thing that does not
    # exist for this account.
    if code in _ROUTE_MODEL_ERROR_CODES:
        return "model_not_found"
    return ""


def _sealed_reset_epoch(process: Mapping[str, Any]) -> float | None:
    """The reset time a sealed balance/quota refusal recorded, as an epoch.

    Read only from the sealed, provider-owned error object, never from prose,
    and only for the ``quota`` kind; a reset time without a zone is refused
    rather than guessed here (the transport that sealed it already chose the
    conservative zone).
    """

    sealed = _sealed_provider_error(process)
    if sealed is None or _sealed_error_kind(sealed) != "quota":
        return None
    raw = sealed.get("reset_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


_PROCESS_TOKEN_FIELDS = (
    "total_tokens", "input_tokens", "output_tokens", "visible_output_tokens",
    "reasoning_output_tokens", "usage_total_tokens", "usage_input_tokens",
    "usage_output_tokens",
)
_PROCESS_TAIL_FIELDS = ("output_tail", "stdout_tail", "stderr_tail", "tail")
_PROCESS_EXIT_FIELDS = ("exit_code", "returncode")


def _process_shows_model_ran(process: Mapping[str, Any]) -> bool:
    """Whether a present field proves the process reached a model.

    Only evidence that IS present vetoes: the canonical terminal rows that feed
    ``route_circuit_for`` carry no token, tail or exit fields at all, and an
    absent field must not hide a dead start (``fail_closed_default``).
    """

    sources: list[Mapping[str, Any]] = [process]
    usage = process.get("usage")
    if isinstance(usage, Mapping):
        sources.append(usage)
    for source in sources:
        for field in _PROCESS_TOKEN_FIELDS:
            try:
                if int(source.get(field) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
    if any(str(process.get(field) or "").strip() for field in _PROCESS_TAIL_FIELDS):
        return True
    for field in _PROCESS_EXIT_FIELDS:
        value = process.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value == 0:
            return True
    # A row that already names its cause -- a structured (even unsealed)
    # ``provider_error`` or a classified ``failure_kind`` -- is not an
    # unexplained dead start; it keeps today's classification.
    if process.get("provider_error") or str(process.get("failure_kind") or "").strip():
        return True
    return False


def _route_failure_kind(process: Mapping[str, Any]) -> str:
    sealed = _sealed_provider_error(process)
    if sealed is not None:
        sealed_kind = _sealed_error_kind(sealed)
        if sealed_kind:
            return sealed_kind
    # Auth/quota kinds come only from the sealed provider error above: free-form
    # ``error`` text is never scanned for them, so model prose cannot forge a
    # single-failure trip.  A ``launch_failed`` start ran no model, so its error
    # is the launcher's own and may name a launch-class cause (NF-2026-02086);
    # other unauthenticated transport signals fall to the transient threshold.
    state = str(process.get("state") or "").strip().casefold()
    error = str(process.get("error") or "").strip().casefold()
    from . import reviewer_launch_refusal  # Lazy: keeps ``import aiworkhub.server`` cheap.

    if reviewer_launch_refusal.launch_class_signal(process, {}, error):
        return reviewer_launch_refusal.LAUNCH_FAILURE_CLASS
    if state in {"launch_failed", "timed_out"}:
        return "transient"
    if state == "worker_failed" and any(
        marker in error for marker in _ROUTE_TRANSIENT_MARKERS
    ):
        return "transient"
    # NF-2026-01091: the editor bridge is a route FAMILY (vscode_lm, glm_vscode_lm,
    # deepseek_vscode_lm), taken from runtime_adapters' own mapping, so every
    # adapter over that bridge gets the credential/behaviour branch below.
    if state == "worker_failed" and (
        runtime_adapters.route_family(str(process.get("adapter_id") or "").strip())
        == runtime_adapters.ROUTE_FAMILY_EDITOR_VSCODE_LM
    ):
        if not error:
            # A dead start (nonzero exit, no provider tokens, nothing printed)
            # ran no model.  It is counted as transient so repeated dead starts
            # open the circuit; any field that shows the model ran vetoes it.
            return "" if _process_shows_model_ran(process) else "transient"
        # Lazy: terminal_failure_classification is a heavy module.
        from .terminal_failure_classification import (
            _VSCODE_LM_BEHAVIOUR_CODES,
            reviewer_route_credential_code,
        )

        # NF-2026-02404: a rejected editor credential is an auth fact, so it
        # trips the single-failure circuit.  The classifier's whole token
        # decides; the ``:diagnostics=`` tail never counts (the owner's rule).
        if reviewer_route_credential_code(process.get("error")):
            return "auth"
        tokens = set(re.split(r"[^a-z0-9_]+", error))
        if tokens & set(_VSCODE_LM_BEHAVIOUR_CODES):
            return "harness_behaviour"
    return ""


_SANDBOX_START_FAILURE_STREAK_MIN_LAUNCHES = 3


def _is_sandbox_start_failure(process: Mapping[str, Any]) -> bool:
    for field in ("failure_kind", "diagnostic"):
        if str(process.get(field) or "").startswith("sandbox_"):
            return True
    terminal_reason = process.get("terminal_reason")
    return (
        isinstance(terminal_reason, Mapping)
        and str(terminal_reason.get("code") or "") == "sandbox_spawn_failed"
    )


def _sandbox_start_failure_streak(matched: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    # NF-2026-01140: every measured launch dying in the sandbox (never a
    # provider round trip) is measured dead, distinct from _route_circuit's
    # auth/quota/transient provider-failure classification below.
    launches = list(matched)
    total = len(launches)
    successes = sum(
        1 for process in launches
        if str(process.get("state") or "").strip().casefold() in _ROUTE_SUCCESS_STATES
    )
    sandbox_failures = sum(1 for process in launches if _is_sandbox_start_failure(process))
    tripped = (
        total >= _SANDBOX_START_FAILURE_STREAK_MIN_LAUNCHES
        and successes == 0
        and sandbox_failures == total
    )
    return {
        "tripped": tripped,
        "launch_count": total,
        "success_count": successes,
        "sandbox_failure_count": sandbox_failures,
    }


def _route_circuit(
    matched: Iterable[Mapping[str, Any]], *, now_epoch: float,
) -> dict[str, Any]:
    """Derive one exact adapter+model circuit from durable process evidence.

    Validation/finalization failures are route successes: the provider
    returned a usable result and must not be penalized for a downstream gate.
    Only authenticated route failures and repeated transport failures count.
    The circuit is advisory/selection-local; it never mutates or disables the
    shared MCP control plane.
    """

    long_cooldown_kinds = _route_long_cooldown_kinds()
    single_failure_kinds = _route_single_failure_kinds()
    observed: list[tuple[float, Mapping[str, Any]]] = []
    for process in matched:
        epoch = _process_event_epoch(process)
        if epoch is None:
            continue
        age = now_epoch - epoch
        if 0.0 <= age <= ROUTE_CIRCUIT_LOOKBACK_SECONDS:
            observed.append((epoch, process))
            continue
        if not 0.0 <= age <= ROUTE_CIRCUIT_RESET_HORIZON_SECONDS:
            continue
        # Past the ordinary lookback only two facts still matter: a sealed
        # balance/quota refusal whose own reset time has not arrived yet, and
        # a success, which still ends the run that refusal would start.
        reset_epoch = _sealed_reset_epoch(process)
        state = str(process.get("state") or "").strip().casefold()
        if (reset_epoch is not None and reset_epoch > now_epoch) or (
            state in _ROUTE_SUCCESS_STATES and not _route_failure_kind(process)
        ):
            observed.append((epoch, process))
    # NF-2026-03288: a success anywhere in the window proves the route has run
    # on this host, so the orchestrator can tell a proven route from one that
    # has only ever failed. Counted over every observed row, not only the run
    # up to the break below.
    success_in_window = any(
        str(process.get("state") or "").strip().casefold() in _ROUTE_SUCCESS_STATES
        and not _route_failure_kind(process)
        for _epoch, process in observed
    )
    observed.sort(key=lambda item: item[0], reverse=True)
    consecutive = 0
    latest_kind = ""
    latest_failure_epoch: float | None = None
    latest_reset_epoch: float | None = None
    harness_count = 0
    harness_epoch: float | None = None
    for epoch, process in observed:
        kind = _route_failure_kind(process)
        state = str(process.get("state") or "").strip().casefold()
        if kind == "harness_behaviour":
            harness_count += 1
            harness_epoch = epoch if harness_epoch is None else harness_epoch
            continue
        if kind:
            consecutive += 1
            latest_kind = latest_kind or kind
            latest_failure_epoch = (
                epoch if latest_failure_epoch is None else latest_failure_epoch
            )
            reset_epoch = _sealed_reset_epoch(process)
            if reset_epoch is not None and (
                latest_reset_epoch is None or reset_epoch > latest_reset_epoch
            ):
                latest_reset_epoch = reset_epoch
            if kind in single_failure_kinds:
                break
            continue
        if state in _ROUTE_SUCCESS_STATES:
            break

    threshold = (
        1 if latest_kind in single_failure_kinds
        else ROUTE_CIRCUIT_TRANSIENT_THRESHOLD
    )
    # Harness-behaviour failures are counted apart from the shared run so they
    # can neither extend nor mask another kind's verdict; they open the circuit
    # only when no other kind's circuit is open right now.  A run of another
    # kind that tripped but whose cooldown has passed (half_open) must not hide
    # newer harness failures, so its open state is measured here the same way
    # ``open_now`` measures it below.
    shared_cooldown = (
        ROUTE_CIRCUIT_LOOKBACK_SECONDS
        if latest_kind in long_cooldown_kinds
        else ROUTE_CIRCUIT_COOLDOWN_SECONDS
    )
    if latest_reset_epoch is not None and latest_failure_epoch is not None:
        shared_cooldown = max(shared_cooldown, latest_reset_epoch - latest_failure_epoch)
    shared_open = bool(
        latest_kind
        and consecutive >= threshold
        and latest_failure_epoch is not None
        and max(0.0, now_epoch - latest_failure_epoch) < shared_cooldown
    )
    if not shared_open and harness_count >= ROUTE_CIRCUIT_TRANSIENT_THRESHOLD:
        latest_kind = "harness_behaviour"
        consecutive = harness_count
        latest_failure_epoch = harness_epoch
        latest_reset_epoch = None
        threshold = ROUTE_CIRCUIT_TRANSIENT_THRESHOLD
    # "How long until this is worth trying again?" differs by kind.  A
    # credential or balance can be fixed in minutes (the transient cooldown).  A
    # model the account does not have is not: a 600s cooldown re-admitted the
    # dead ``gpt-5.4`` route 68 times in 16.3 hours (2026-09-04), and an adapter
    # this sandbox cannot start (NF-2026-02086) is no different.  Those stay open
    # for the evidence window; a single observed SUCCESS still closes them.
    cooldown = ROUTE_CIRCUIT_LOOKBACK_SECONDS if latest_kind in (
        long_cooldown_kinds | {"harness_behaviour"}
    ) else ROUTE_CIRCUIT_COOLDOWN_SECONDS
    failure_age = (
        max(0.0, now_epoch - latest_failure_epoch)
        if latest_failure_epoch is not None else None
    )
    tripped = bool(latest_kind and consecutive >= threshold)
    # NF-2026-01036: a sealed balance/quota refusal that NAMED its reset time
    # (a monthly credit limit) is not worth retrying until then, so the
    # cooldown stretches to that reset; the ordinary cooldown remains the
    # fallback when no reset time is known.  Stretching the cooldown itself,
    # rather than adding a side condition, keeps ``cooldown_remaining_seconds``
    # in ``launch_route_refusal_reason`` truthful.
    if latest_reset_epoch is not None and latest_failure_epoch is not None:
        cooldown = max(cooldown, latest_reset_epoch - latest_failure_epoch)
    open_now = bool(
        tripped
        and failure_age is not None
        and failure_age < cooldown
    )
    circuit: dict[str, Any] = {
        "schema_id": "aiworkhub.route_failure_circuit.v1",
        "scope": "exact_adapter_and_model",
        "state": "open" if open_now else ("half_open" if tripped else "closed"),
        "failure_kind": latest_kind,
        "consecutive_failures": consecutive,
        "threshold": threshold,
        "latest_failure_age_seconds": failure_age,
        "cooldown_seconds": cooldown,
        "mcp_control_plane_affected": False,
        "success_in_window": success_in_window,
    }
    if latest_reset_epoch is not None:
        circuit["reset_at"] = datetime.fromtimestamp(
            latest_reset_epoch, tz=timezone.utc
        ).isoformat()
    return circuit


def _model_provider_prefix(model: Any) -> str:
    prefix, separator, remainder = str(model or "").partition("/")
    return prefix.strip().casefold() if separator and remainder.strip() else ""


_ACCOUNT_BALANCE_ERROR_CODES = frozenset({"insufficient_balance", "balance_exhausted"})


def _is_account_balance_seal(process: Mapping[str, Any]) -> bool:
    sealed = _sealed_provider_error(process)
    if sealed is None:
        return False
    status = sealed.get("http_status")
    if status == 402 and not isinstance(status, bool):
        return True
    return str(sealed.get("code") or "").strip().casefold() in _ACCOUNT_BALANCE_ERROR_CODES


def _provider_quota_circuit(
    processes: Iterable[Mapping[str, Any]],
    *,
    adapter_ids: set[str],
    model: Any,
    now_epoch: float,
) -> dict[str, Any] | None:
    """A sealed 402 belongs to the account, so it holds every route sharing the provider prefix."""

    prefix = _model_provider_prefix(model)
    if not prefix:
        return None
    evidence: list[Mapping[str, Any]] = []
    for process in processes:
        if str(process.get("adapter_id") or "") not in adapter_ids:
            continue
        if _model_provider_prefix(process.get("model")) != prefix:
            continue
        kind = _route_failure_kind(process)
        state = str(process.get("state") or "").strip().casefold()
        if not kind and state in _ROUTE_SUCCESS_STATES:
            evidence.append(process)
        elif kind == "quota" and _is_account_balance_seal(process):
            evidence.append(process)
    circuit = _route_circuit(evidence, now_epoch=now_epoch)
    if circuit["state"] != "open":
        return None
    return {**circuit, "scope": "adapter_and_provider_prefix", "provider_prefix": prefix}


LAUNCH_ROUTE_SCHEMA_ID = "aiworkhub.launch_route_identity.v1"


def _family_stem(model: Any) -> str:
    """The provider-family stem of a model id: its leading letters (``glm`` for ``glm-5.2``)."""

    stem_match = re.match(r"[a-z]+", str(model or "").lower())
    return stem_match.group(0) if stem_match else ""


def _in_family(stem: str, name: str) -> bool:
    """Whether the model ``name`` belongs to the provider family ``stem``."""

    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-").startswith(stem)


def _is_discovery_seed_for(worker: Mapping[str, Any], model: str) -> bool:
    """Whether ``worker`` seeds editor discovery for the family ``model`` belongs to."""

    if str(worker.get("adapter_id") or "") not in _DISCOVERY_ADAPTERS:
        return False
    stem = _family_stem(worker.get("model"))
    return bool(stem) and _in_family(stem, model)


def _model_settings_route_adapters(
    workers: list[dict[str, Any]], provider: str, adapter: str, model: str
) -> tuple[str, tuple[str, ...]]:
    """The declared adapter, and every adapter, an enabled ``models.json`` leaf publishes under."""

    if model_settings.policy_route_identity(provider, adapter) == ("copilot", "vscode_lm"):
        for worker in workers:
            if _is_discovery_seed_for(worker, model):
                declared = str(worker.get("adapter_id") or "")
                return declared, (declared, *_WORKER_ADAPTER_FALLBACKS.get(declared, ()))
    return adapter, (adapter,)


def _model_settings_launch_identities(
    repo_root: Path | str,
    workers: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Owner-enabled ``models.json`` leaves as launch identities; none if unreadable."""

    try:
        state = model_settings.load(repo_root)
        routes: dict[str, dict[str, Any]] = {}
        for provider, adapters in sorted(state["models"].items()):
            for adapter, leaves in sorted(adapters.items()):
                for model in sorted(leaves):
                    if not model_identity_valid(model) or not model_settings.evaluate_state(
                        state, provider=provider, adapter=adapter, model=model
                    ):
                        continue
                    worker_id = (
                        _opencode_worker_id(model) if adapter == "opencode_cli" else model
                    )
                    declared, route_adapters = _model_settings_route_adapters(
                        workers, provider, adapter, model
                    )
                    for route_adapter in route_adapters:
                        routes.setdefault(
                            execution_runner(worker_id, route_adapter),
                            {
                                "worker_id": worker_id,
                                "adapter_id": declared,
                                "route_adapter_id": route_adapter,
                                "model": model,
                                "provider": provider,
                                "identity_source": "model_settings",
                            },
                        )
        return routes
    except model_settings.ModelSettingsError:
        return {}


def catalog_launch_identities(
    repo_root: Path | str,
) -> dict[str, dict[str, Any]]:
    """Return every runner identity this repository's configuration can construct.

    Read from ``load_catalog`` (configuration plus the built-in defaults) and the
    routes the owner enabled in ``models.json``, NOT from ``build_catalog``: both
    are facts about the repository, while a built catalog is a fact about the
    host that happens to be running -- its rows appear and disappear with an
    editor window, and its ``launch_eligible`` reads false for every
    ``claude_cli`` route on a machine where the MCP server cannot see that CLI.
    An identity vocabulary that changes when a window closes is not an identity
    vocabulary.

    Both the declared adapter and each documented transport fallback are
    published, because a worker legitimately launches under either one.  A
    ``models.json`` leaf in a family the catalog seeds for editor discovery
    (``glm-5.3`` under the ``glm-5.2`` seed) is published exactly as the
    discovered row is, so the runner the catalog names for that route is the
    runner that pins its model; any other leaf is published under its own
    adapter only.  A catalog row wins any runner collision with a
    ``models.json`` route.  Between two catalog rows that build the same runner
    an enabled row beats a disabled one (a row without an ``enabled`` flag counts
    as enabled, as ``validate_catalog`` defaults it); rows of equal eligibility
    keep the first-row rule.
    """

    workers = load_catalog(repo_root)["workers"]
    identities: dict[str, dict[str, Any]] = {}
    for worker in workers:
        declared = str(worker.get("adapter_id") or "")
        enabled = bool(worker.get("enabled", True))
        for adapter in (declared, *_WORKER_ADAPTER_FALLBACKS.get(declared, ())):
            runner = execution_runner(str(worker.get("worker_id") or ""), adapter)
            held = identities.get(runner)
            if held is not None and (bool(held.get("enabled", True)) or not enabled):
                continue
            identities[runner] = {**dict(worker), "route_adapter_id": adapter}
    for runner, route in _model_settings_launch_identities(repo_root, workers).items():
        identities.setdefault(runner, route)
    return identities


def launch_adapter_candidates(repo: Path | str, runner: str) -> tuple[tuple[str, ...], bool]:
    """``(adapters, from_catalog)`` for an unpinned runner; empty means launch refuses it (NF-2026-02360)."""
    from .process_launcher import adapter_identity_tuple

    candidates = adapter_identity_tuple(runner)
    if candidates:
        return candidates, False
    try:
        identities = catalog_launch_identities(Path(repo))
    except Exception:  # noqa: BLE001 - an unreadable catalog pins no adapter
        identities = {}
    worker = identities.get(runner) if isinstance(identities, Mapping) else None
    route_adapter = worker.get("route_adapter_id") if isinstance(worker, Mapping) else ""
    route_adapter = str(route_adapter or "").strip()
    return ((route_adapter,), True) if route_adapter else ((), False)


def catalog_declares_route(repo_root: Path | str, adapter_id: str, model: str) -> bool:
    """Whether the configured catalog declares this exact (adapter, model).

    Editor-discovery adapters (``_DISCOVERY_ADAPTERS``) are answered by family
    stem rather than by exact model, because their model set is populated by
    the live editor and cannot be enumerated from configuration at all: the
    seed row for ``glm-5.2`` is a declaration that the GLM family comes from
    VS Code, and ``glm-5.3`` was measured serving 6 accepted cards while being
    absent from every configuration file.  This is the same stem rule
    ``_discovered_family_models`` uses, reused rather than respelled.
    """

    adapter = str(adapter_id or "").strip()
    name = str(model or "").strip()
    if not adapter or not name:
        return False
    for worker in load_catalog(repo_root)["workers"]:
        declared = str(worker.get("adapter_id") or "")
        adapters = (declared, *_WORKER_ADAPTER_FALLBACKS.get(declared, ()))
        if adapter not in adapters:
            continue
        if name in route_model_identities(str(worker.get("model") or "")):
            return True
        if _is_discovery_seed_for(worker, name):
            return True
    return False


def resolve_launch_route(
    repo_root: Path | str,
    runner: str,
    adapter_id: str,
    model: str | None = None,
) -> dict[str, Any]:
    """Resolve one launch identity against the repository's catalog vocabulary.

    This is the inverse of ``execution_runner`` and reports, never decides: the
    verdict names what the runner resolved to (or that it resolved to nothing)
    and whether the pinned model names a declared route, so a refusal upstream
    can tell the caller what it should have said instead of returning a bare
    no on a free-text field.
    """

    identities = catalog_launch_identities(repo_root)
    resolved = runner_topic_policy.canonical_runner_id(runner, identities.keys())
    entry = identities.get(resolved or "", {})
    pinned = str(model or "").strip()
    declared = bool(pinned) and catalog_declares_route(repo_root, adapter_id, pinned)
    route_adapter = str(adapter_id or "").strip()
    model_matching_runners = (
        sorted(
            name
            for name, row in identities.items()
            if name != resolved
            and str(row.get("route_adapter_id") or row.get("adapter_id") or "") == route_adapter
            and str(row.get("model") or "") == pinned
        )
        if pinned and str(entry.get("model") or "") != pinned
        else []
    )
    if resolved is None:
        identity_state = "unknown_runner"
    elif resolved != str(runner or "").strip():
        identity_state = "resolved_variant_spelling"
    else:
        identity_state = "resolved"
    return {
        "schema_id": LAUNCH_ROUTE_SCHEMA_ID,
        "runner": str(runner or "").strip(),
        "adapter_id": str(adapter_id or "").strip(),
        "model": pinned,
        "resolved_runner": resolved or "",
        "resolved_worker_id": str(entry.get("worker_id") or ""),
        "resolved_model": str(entry.get("model") or ""),
        "identity_state": identity_state,
        "model_declared_by_catalog": declared,
        "catalog_runners": sorted(identities),
        "model_matching_runners": model_matching_runners,
    }


def route_circuit_for(
    repo_root: Path | str,
    adapter_id: str,
    model: str,
    *,
    now_epoch: float | None = None,
    observations: Iterable[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate the failure circuit for ANY exact route, catalog row or not.

    ``build_catalog`` computes ``_route_circuit`` once per catalog row, so a
    route with no row -- exactly the population NF-2026-00655 measured -- had
    its circuit computed by nobody, and ``consecutive_failures`` stayed 0 no
    matter how many identical refusals it took.  The circuit is not a property
    of being listed; it is a property of what the route DID.  Evidence comes
    from the 90-day canonical event log rather than the short-horizon process
    ledger, for the reason ``task_store.route_terminal_observations``
    documents.
    """

    observed_now = (
        float(now_epoch)
        if now_epoch is not None
        else datetime.now(timezone.utc).timestamp()
    )
    provider_observations_loaded_from_store = observations is None
    since = ""
    if observations is None:
        # The reset horizon, not the lookback: ``_route_circuit`` itself keeps
        # only the rows that still matter past the lookback.
        since = datetime.fromtimestamp(
            observed_now - ROUTE_CIRCUIT_RESET_HORIZON_SECONDS, tz=timezone.utc
        ).isoformat()
        try:
            observations = task_store.route_terminal_observations(
                Path(repo_root).resolve(),
                adapter_id=str(adapter_id or ""),
                model=str(model or ""),
                since_iso=since,
            )
        except Exception as exc:  # noqa: BLE001 - evidence unavailable is not a verdict
            # An unreadable store is UNMEASURED, never a measured failure: a
            # circuit derived from no evidence must not refuse a launch.
            return {
                "schema_id": "aiworkhub.route_failure_circuit.v1",
                "scope": "exact_adapter_and_model",
                "state": "unobserved",
                "failure_kind": "",
                "consecutive_failures": 0,
                "threshold": ROUTE_CIRCUIT_TRANSIENT_THRESHOLD,
                "latest_failure_age_seconds": None,
                "cooldown_seconds": ROUTE_CIRCUIT_COOLDOWN_SECONDS,
                "mcp_control_plane_affected": False,
                "reason": f"route_evidence_unavailable:{type(exc).__name__}",
            }
    all_observations = list(observations)
    wanted_model = str(model or "").strip()
    exact_observations = (
        all_observations
        if provider_observations_loaded_from_store
        else [
            row
            for row in all_observations
            if str(row.get("model") or "").strip() in {"", wanted_model}
        ]
    )
    circuit = _route_circuit(exact_observations, now_epoch=observed_now)
    if circuit["state"] != "open":
        prefix = _model_provider_prefix(model)
        if prefix:
            provider_observations = all_observations
            if provider_observations_loaded_from_store:
                try:
                    provider_observations = task_store.route_terminal_observations(
                        Path(repo_root).resolve(),
                        adapter_id=str(adapter_id or ""),
                        model="",
                        since_iso=since,
                        provider_prefix=prefix,
                    )
                except Exception:  # noqa: BLE001 - unmeasured provider evidence never refuses a launch
                    provider_observations = ()
            provider_circuit = _provider_quota_circuit(
                provider_observations,
                adapter_ids={str(adapter_id or "").strip()},
                model=model,
                now_epoch=observed_now,
            )
            if provider_circuit is not None:
                circuit = provider_circuit
    circuit["adapter_id"] = str(adapter_id or "").strip()
    circuit["model"] = str(model or "").strip()
    return circuit


def launch_route_refusal_reason(
    repo_root: Path | str, runner: str, adapter_id: str, model: str
) -> str:
    """Return a typed launch refusal for an extinguished route, or "".

    Membership in the catalog is deliberately NOT the gate.  It was measured
    against 11 days of this repository's own launches: a catalog-membership
    gate would have refused ``codex_gpt-5.6-terra`` (250 claims, 30 accepted),
    ``claude_haiku-4.5`` (26 claims, 20 accepted) and ``glm_5.3`` (65 claims,
    6 accepted) alongside the one dead route, and 804 of 2,660 ``claim_start``
    events -- most of them per-card reviewer identities such as
    ``codex_qr_nf492_correctness`` that name no model at all.  What separates
    the dead route from the working ones is outcome, not registration.

    The catalog identity is still resolved and quoted, because a bare no on a
    free-text field the caller believed was fine is not actionable: the reason
    names the runner, what it resolved to (or that it resolved to nothing),
    the route, the provider's own failure kind, when the route is worth trying
    again, and what this repository does declare.
    """

    circuit = route_circuit_for(repo_root, adapter_id, model)
    if circuit.get("state") != "open":
        return ""
    # An open harness-behaviour circuit never refuses an explicit pin;
    # derivation skips it like any other open circuit.
    if circuit.get("failure_kind") == "harness_behaviour":
        return ""
    identity = resolve_launch_route(repo_root, runner, adapter_id, model)
    resolved = identity["resolved_runner"] or "nothing_in_this_repository_catalog"
    age = circuit.get("latest_failure_age_seconds")
    remaining = (
        int(max(0.0, float(circuit["cooldown_seconds"]) - float(age)))
        if isinstance(age, (int, float))
        else int(circuit["cooldown_seconds"])
    )
    return (
        "route_failure_circuit_open:"
        f"runner={runner}:resolved={resolved}:adapter={adapter_id}:model={model}"
        f":failure_kind={circuit.get('failure_kind') or 'unknown'}"
        f":consecutive_failures={circuit.get('consecutive_failures')}"
        f":threshold={circuit.get('threshold')}"
        f":cooldown_remaining_seconds={remaining}"
        f":model_declared_by_catalog={identity['model_declared_by_catalog']}"
        f":catalog_runners={','.join(identity['catalog_runners'][:12])}"
    )


def _percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(fraction * len(ordered)) - 1))
    return float(ordered[index])


def _canonical_cards(root: Path) -> list[dict[str, Any]]:
    # build_catalog reads only the columns and card_json paths the summary
    # projection carries (terminal_review/terminal_failure substatus and route
    # evidence, deterministic_verification, project_context.task_type,
    # risk_tier), never each card's history/evidence body (NF-2026-02114).
    return task_store.list_task_cards(
        root, limit=5000, projection=task_store.TASK_SUMMARY_PROJECTION
    )


def _resolve_effective_adapter(
    worker: Mapping[str, Any],
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
    model_policy: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any]]:
    def policy_enabled(adapter_id: str) -> bool:
        return not model_settings.disabled_policy_keys(
            model_policy,
            provider=str(worker.get("provider") or ""),
            adapter=adapter_id,
            model=str(worker.get("model") or ""),
        )

    def launchable(adapter_id: str, readiness: Mapping[str, Any]) -> bool:
        if not readiness.get("launchable") or not policy_enabled(adapter_id):
            return False
        observed = readiness.get("observed_models")
        model = str(worker.get("model") or "")
        if adapter_id == "codex_cli":
            # An installed Codex binary proves neither account access nor
            # model entitlement. Require a current authenticated capability
            # receipt for this exact model; historical outcomes remain useful
            # scoring evidence but cannot override present route authority.
            if readiness.get("access_observed") is not True:
                return False
            if not isinstance(observed, list):
                return False
            return model in {
                str(value) for value in observed if isinstance(value, str)
            }
        if adapter_id == "opencode_cli":
            if not isinstance(observed, list):
                return True
            visible = {str(value) for value in observed if isinstance(value, str)}
            return model in visible
        if adapter_id not in {
            "vscode_lm",
            "deepseek_vscode_lm",
            "glm_vscode_lm",
        }:
            return True
        # Older/fake preflight receipts have no catalog. Preserve their
        # explicit launchable verdict; current receipts always include a
        # bounded observed_models list and therefore get exact model gating.
        if not isinstance(observed, list):
            return True
        visible = {str(value) for value in observed if isinstance(value, str)}
        accepted = {model, *_EDITOR_MODEL_ALIASES.get(model, ())}
        return bool(visible.intersection(accepted))

    declared = str(worker.get("adapter_id") or "")
    candidate = ready_by_adapter.get(declared, {})
    if launchable(declared, candidate):
        return declared, candidate
    for fallback in _WORKER_ADAPTER_FALLBACKS.get(declared, ()):
        candidate = ready_by_adapter.get(fallback, {})
        if launchable(fallback, candidate):
            return fallback, candidate
    unavailable = dict(ready_by_adapter.get(declared, {}))
    if unavailable.get("launchable"):
        unavailable["transport_launchable"] = True
    unavailable["launchable"] = False
    if declared == "codex_cli":
        complete_models = _codex_complete_models(unavailable)
        if complete_models is not None and str(worker.get("model") or "") not in complete_models:
            # The authenticated probe returned its whole catalog and this seed
            # is not in it: a definite answer, not an unverified one.
            unavailable["status"] = "model_not_listed"
            unavailable["reason"] = "codex_model_not_listed"
        else:
            unavailable["status"] = "model_access_unverified"
            unavailable["reason"] = "codex_model_capability_not_observed"
    return declared, unavailable


def _discovered_family_models(
    worker: Mapping[str, Any],
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Return the editor-discovered models that belong to ``worker``'s family.

    The names come from the live editor readiness (``observed_models``), held to
    the shared requested-name regex and to the seed's provider-family stem so a
    GLM seed only ever fans out into GLM models the editor actually reported.
    No model name is enumerated here.
    """

    readiness = ready_by_adapter.get(str(worker.get("adapter_id") or ""), {})
    observed = readiness.get("observed_models")
    if not isinstance(observed, list):
        return []
    stem = _family_stem(worker.get("model"))
    discovered: list[str] = []
    for value in observed:
        name = str(value).strip()
        if not name or not runtime_adapters.editor_requested_name_ok(name):
            continue
        if not _in_family(stem, name):
            continue
        if name not in discovered:
            discovered.append(name)
    return discovered


def _expand_discovered_workers(
    workers: Iterable[Mapping[str, Any]],
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project each editor-discovered seed into one row per discovered model.

    Configuration is populated from what VS Code reported, never by hand: a
    model newly exposed by the endpoint appears as its own row without a code
    change. Explicit concrete rows remain authoritative for their model, while
    the first configured family row projects any otherwise undeclared models.
    A seed for an adapter with no live catalog stays a single row (cold start).
    """

    configured = [dict(worker) for worker in workers]
    explicit_models = {
        (
            str(worker.get("adapter_id") or ""),
            str(worker.get("model") or ""),
        )
        for worker in configured
    }
    expanded: list[dict[str, Any]] = []
    emitted_identities: set[tuple[str, str]] = set()
    for row_worker in configured:
        adapter_id = str(row_worker.get("adapter_id") or "")
        if adapter_id not in _DISCOVERY_ADAPTERS:
            expanded.append(row_worker)
            continue
        discovered = _discovered_family_models(row_worker, ready_by_adapter)
        if not discovered:
            expanded.append(row_worker)
            continue
        seed_model = str(row_worker.get("model") or "")
        seed_worker_id = str(row_worker.get("worker_id") or "")
        for name in discovered:
            if name != seed_model and (adapter_id, name) in explicit_models:
                continue
            projected_worker_id = seed_worker_id if name == seed_model else name
            identity = (projected_worker_id, name)
            if identity in emitted_identities:
                continue
            projected = dict(row_worker, model=name, worker_id=projected_worker_id)
            projected["discovered_from_editor"] = True
            expanded.append(projected)
            emitted_identities.add(identity)
        if seed_model and seed_model not in discovered:
            identity = (seed_worker_id, seed_model)
            if identity not in emitted_identities:
                preserved = dict(row_worker)
                preserved["discovered_from_editor"] = False
                expanded.append(preserved)
                emitted_identities.add(identity)
    expanded = _attach_opencode_discovered_workers(expanded, ready_by_adapter)
    return _attach_codex_discovered_workers(expanded, ready_by_adapter)


def _codex_complete_models(readiness: Mapping[str, Any]) -> list[str] | None:
    """Return the authenticated Codex model list, or None when not complete.

    Only a probe that observed access and declared its catalog complete may
    treat an absent model as definitively unlisted; anything else stays
    unverified.
    """

    if readiness.get("access_observed") is not True:
        return None
    if readiness.get("model_catalog_complete") is not True:
        return None
    observed = readiness.get("observed_models")
    if not isinstance(observed, list):
        return None
    return [value for value in observed if isinstance(value, str)]


def _attach_codex_discovered_workers(
    expanded: list[dict[str, Any]],
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Project one codex_cli row per model the authenticated probe listed.

    Models already declared by a configured codex_cli row keep that row; every
    other listed model is copied from the first codex_cli seed.
    """

    listed = _codex_complete_models(ready_by_adapter.get("codex_cli", {}))
    if not listed:
        return expanded
    seed = next(
        (worker for worker in expanded if worker.get("adapter_id") == "codex_cli"),
        None,
    )
    if seed is None:
        return expanded
    declared = {
        str(worker.get("model") or "")
        for worker in expanded
        if worker.get("adapter_id") == "codex_cli"
    }
    worker_ids = {str(worker.get("worker_id") or "") for worker in expanded}
    for model in listed:
        # The launch gate compares the listed strings verbatim: never strip them.
        if not model.strip() or model in declared:
            continue
        worker_id = _opencode_worker_id(model)
        if worker_id in worker_ids:
            # Editor discovery may already own the bare id: qualify it.
            worker_id = _opencode_worker_id(f"codex_cli:{model}")
        if worker_id in worker_ids:
            continue
        expanded.append(
            dict(
                seed,
                model=model,
                worker_id=worker_id,
                discovered_from_codex=True,
            )
        )
        declared.add(model)
        worker_ids.add(worker_id)
    return expanded


def _opencode_worker_id(identity: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(identity).strip()).strip("_.:-")
    return slug[:128] or "opencode"


def _opencode_discovered_identities(
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    readiness = ready_by_adapter.get("opencode_cli", {})
    raw = readiness.get("provider_observed_models")
    if not isinstance(raw, list):
        raw = readiness.get("observed_models")
    if not isinstance(raw, list):
        return []
    return parse_opencode_models_output(
        "\n".join(str(item) for item in raw if isinstance(item, str))
    )


def opencode_identities_from_preflight(
    preflight: Mapping[str, Any] | None,
) -> list[str]:
    """Return exact OpenCode identities from one catalog preflight snapshot.

    This never probes the CLI. The snapshot must already carry
    ``provider_observed_models`` or ``observed_models`` on the opencode_cli
    adapter row -- the same fields ``build_catalog`` consumes.
    """

    ready_by_adapter: dict[str, Mapping[str, Any]] = {}
    if isinstance(preflight, Mapping):
        for item in preflight.get("providers") or []:
            if not isinstance(item, Mapping):
                continue
            adapter_id = str(item.get("adapter_id") or "")
            if adapter_id:
                ready_by_adapter[adapter_id] = item
    return _opencode_discovered_identities(ready_by_adapter)


_PREFLIGHT_HANDOFF_LOCK = Lock()
_PREFLIGHT_HANDOFF: dict[str, dict[str, Any]] = {}
_PREFLIGHT_HANDOFF_MAX_REPOS = 8
_PREFLIGHT_HANDOFF_MAX_PROVIDERS = 64


def remember_preflight_snapshot(
    repo_root: Path | str,
    preflight: Mapping[str, Any] | None,
) -> None:
    """Store a bounded, repo-keyed copy of the catalog's consumed preflight."""

    if not isinstance(preflight, Mapping):
        return
    try:
        key = str(Path(repo_root).resolve())
    except (OSError, TypeError, ValueError):
        return
    providers: list[dict[str, Any]] = []
    for item in preflight.get("providers") or []:
        if not isinstance(item, Mapping):
            continue
        providers.append(dict(item))
        if len(providers) >= _PREFLIGHT_HANDOFF_MAX_PROVIDERS:
            break
    snapshot = {"providers": providers}
    with _PREFLIGHT_HANDOFF_LOCK:
        _PREFLIGHT_HANDOFF.pop(key, None)
        _PREFLIGHT_HANDOFF[key] = snapshot
        while len(_PREFLIGHT_HANDOFF) > _PREFLIGHT_HANDOFF_MAX_REPOS:
            _PREFLIGHT_HANDOFF.pop(next(iter(_PREFLIGHT_HANDOFF)))


def cached_preflight_snapshot(repo_root: Path | str) -> dict[str, Any] | None:
    """Return the catalog preflight already built for this repo, or None."""

    try:
        key = str(Path(repo_root).resolve())
    except (OSError, TypeError, ValueError):
        return None
    with _PREFLIGHT_HANDOFF_LOCK:
        snapshot = _PREFLIGHT_HANDOFF.get(key)
        if snapshot is None:
            return None
        providers = [dict(item) for item in snapshot.get("providers") or []]
        return {"providers": providers}


def _attach_opencode_discovered_workers(
    expanded: list[dict[str, Any]],
    ready_by_adapter: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    present = {
        (str(worker.get("adapter_id") or ""), str(worker.get("model") or ""))
        for worker in expanded
    }
    for identity in _opencode_discovered_identities(ready_by_adapter):
        key = ("opencode_cli", identity)
        if key in present:
            for worker in expanded:
                if (
                    str(worker.get("adapter_id") or ""),
                    str(worker.get("model") or ""),
                ) == key:
                    worker["discovered_from_opencode"] = True
            continue
        provider, _sep, _remainder = identity.partition("/")
        projected = {
            "worker_id": _opencode_worker_id(identity),
            "adapter_id": "opencode_cli",
            "model": identity,
            "provider": provider.lower(),
            "enabled": True,
            "supports": ["mechanical"],
            "tools": [
                "filesystem",
                "source-graph",
                "session-manager",
                "ai-memory",
                "kb",
                "semantic-edit",
            ],
            "max_context_tokens": 256_000,
            "max_risk": "low",
            "quality_ceiling": 0.95,
            "manager_score_adjustment": 0.0,
            "manager": True,
            "implementation_worker": True,
            "reviewer": False,
            "discovered_from_opencode": True,
        }
        expanded.append(projected)
        present.add(key)
    return expanded


def route_model_identities(model: str) -> frozenset[str]:
    """Every spelling one catalog model identity is recorded under.

    The catalog names Claude models by their CLI alias (``sonnet``) while the
    retained ledgers record what was actually requested (``claude-sonnet-5``).
    That translation already exists exactly once, in ``_EDITOR_MODEL_ALIASES``,
    and is reused here rather than respelled: a second alias table is how the
    two vocabularies drifted apart in the first place.  ``claude_cli`` also
    pins each alias to one explicit id (NF-2026-01517); that id is read from
    its own single owner, ``cli_model_discovery.CLAUDE_CLI_PINNED_MODELS``,
    rather than grafted onto ``_EDITOR_MODEL_ALIASES``, whose vscode_lm
    acceptance check must keep seeing Copilot ids only.
    """

    name = str(model or "").strip()
    if not name:
        return frozenset()
    identities = {name, *_EDITOR_MODEL_ALIASES.get(name, ())}
    pinned = cli_model_discovery.CLAUDE_CLI_PINNED_MODELS.get(name)
    if pinned:
        identities.add(pinned)
    return frozenset(identities)


def route_evidence_identity(
    adapter_id: Any, model: Any, *, adapter_fallback: Any = ""
) -> tuple[str, str]:
    """Resolve one retained record onto the catalog's exact route identity.

    Returns ``(adapter_id, model)`` in the catalog's own vocabulary.  Either
    half is returned EMPTY when it cannot be resolved, and an empty half means
    unknown -- never "this route".  An adapter is resolved only against the
    declared registry (``runtime_adapters.SUPPORTED_ADAPTERS``); the ledgers
    also carry provider-family spellings (``deepseek_copilot``, ``codex``,
    ``claude``) that name a vendor rather than a route, and attributing those
    to one exact adapter would over-count a sibling route's history onto this
    one.  Under-counting publishes real history as never-observed and
    over-counting invents history; the empty half is how a record says
    neither.
    """

    adapter = str(adapter_id or "").strip()
    if adapter not in runtime_adapters.SUPPORTED_ADAPTERS:
        fallback = str(adapter_fallback or "").strip()
        adapter = fallback if fallback in runtime_adapters.SUPPORTED_ADAPTERS else ""
    return adapter, str(model or "").strip()


def retained_route_observations(
    cards: Iterable[Mapping[str, Any]],
    usage_rows: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Index "has this exact route ever run?" over the RETAINED ledgers.

    This answers a different question from ``_route_circuit`` and must read a
    different ledger.  The circuit asks "did this route fail recently?" and is
    correctly answered from the process log, which this repository retains for
    ``logs_days`` (7).  "Has it ever run at all?" cannot be answered there: on
    this repository that log held 78 minutes of history while the card store
    held 4,628 decided cards, so every route read as never-observed.

    Both retained stores already carry the exact route identity in the
    catalog's own vocabulary -- a decided card in ``terminal_review.evidence``
    (adapter_id + model, retained ``archived_tasks_days`` = 90) and a usage
    record in ``adapter_id``/``requested_model``.  Neither is keyed on
    ``runner``, and deliberately so: measured on this repository the runner
    ``glm`` covers six different requested models, so a runner-keyed join
    cannot attribute a record to one route without over-counting.

    Sequential by measurement, not by default.  This is one pass of dict
    lookups over the card and usage lists the caller has already materialized:
    4,628 cards + 6,511 usage rows index in 7 ms on this repository, against
    1,358 ms for the card read that produced them.  Handing 11k dict lookups
    to a worker pool costs more in pickling and process start-up than the
    whole pass, so the multicore default does not apply here.
    """

    decided: dict[tuple[str, str], int] = {}
    usage: dict[tuple[str, str], int] = {}
    unresolved_cards = 0
    unresolved_usage = 0
    for card in cards:
        terminal = card.get("terminal_review") if isinstance(card, Mapping) else None
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        if not isinstance(evidence, Mapping):
            # Not a decided card: it never reached a terminal review, so it is
            # not evidence that the route completed anything.
            continue
        identity = route_evidence_identity(
            evidence.get("adapter_id"), evidence.get("model")
        )
        if not identity[0] or not identity[1]:
            unresolved_cards += 1
            continue
        decided[identity] = decided.get(identity, 0) + 1
    for row in usage_rows:
        if not isinstance(row, Mapping):
            continue
        identity = route_evidence_identity(
            row.get("adapter_id"),
            row.get("requested_model") or row.get("model"),
            adapter_fallback=row.get("provider"),
        )
        if not identity[0] or not identity[1]:
            unresolved_usage += 1
            continue
        usage[identity] = usage.get(identity, 0) + 1
    return {
        "decided_tasks": decided,
        "usage_records": usage,
        "unresolved_decided_cards": unresolved_cards,
        "unresolved_usage_records": unresolved_usage,
    }


# Published-rate basis (RM-2026-00015).  A card whose terminal cause the
# canonical taxonomy cannot establish (FailureCategory.INCONCLUSIVE) and whose
# outcome no rate counts -- not accepted, not review-ready, no failed
# deterministic verification -- is evidence about nobody: keeping it in the
# denominator penalised a route for outcomes nobody could attribute.  It is
# excluded from every published rate and reported as its own count, and every
# rate publishes the classes on both sides so a reader can re-derive it.
_RATE_SUCCESS_STATUSES = frozenset({"review", "finished"})
_RATE_DENOMINATOR_CLASSES: tuple[str, ...] = tuple(sorted(
    "failure_category:" + category.value
    for category in learning_commit.FailureCategory
    if category not in learning_commit.INFRASTRUCTURE_FAILURE_CATEGORIES
    and category is not learning_commit.FailureCategory.INCONCLUSIVE
)) + ("failure_category:inconclusive:attributed_outcome",)
_RATE_EXCLUDED_CLASSES: tuple[str, ...] = tuple(sorted(
    "failure_category:" + category.value
    for category in learning_commit.INFRASTRUCTURE_FAILURE_CATEGORIES
)) + ("failure_category:inconclusive:unattributed_outcome",)
_RATE_NUMERATOR_CLASSES: dict[str, tuple[str, ...]] = {
    "accepted_rate": ("status:finished",),
    "review_ready_rate": ("status:finished", "status:review"),
    "validation_failure_rate": (
        "deterministic_verification:failed",
        "failure_category:candidate_code:not_accepted",
    ),
}
PUBLISHED_RATE_KEYS: tuple[str, ...] = (*_RATE_NUMERATOR_CLASSES, "retry_rate")


def _deterministic_verification_failed(card: Mapping[str, Any]) -> bool:
    verification = card.get("deterministic_verification")
    return isinstance(verification, Mapping) and verification.get("passed") is False


def _card_accepted(card: Mapping[str, Any]) -> bool:
    """THE manager-acceptance predicate for one decided card (NF-2026-02901).

    An accepted card is ``finished`` until it is archived; archiving moves the
    canonical status to ``archived`` but keeps ``accepted_at``.  A status-only
    test therefore counted every archived accepted card (2,734 Opus cards when
    measured) as not accepted.  The published ``status:finished`` numerator
    class covers both halves of that one lifecycle.
    """
    return str(card.get("status") or "") == "finished" or bool(
        str(card.get("accepted_at") or "").strip()
    )


def _inconclusive_unattributed(card: Mapping[str, Any]) -> bool:
    """True when no published rate can attribute this card's outcome."""
    return (
        str(card.get("status") or "") not in _RATE_SUCCESS_STATUSES
        and not _card_accepted(card)
        and not _deterministic_verification_failed(card)
        and core.classify_terminal_disposition(card)
        == learning_commit.FailureCategory.INCONCLUSIVE
    )


def _outcome_bucket(card: Mapping[str, Any]) -> str:
    """``quality``, ``infrastructure`` or ``inconclusive`` for one card.

    The canonical taxonomy (aiworkhub.learning_commit.FailureCategory) is the
    single source of truth for "this finalized task's failure is
    infrastructure, not a candidate-code failure": classification reuses
    core.classify_terminal_disposition, the exact function the learning-commit
    path calls, so code-quality rates and learning-commit classification can
    never disagree, and a sealed provider diagnostic hidden behind an
    otherwise-successful terminal substatus is excluded here too.
    Inconclusive, unattributed outcomes leave every rate's denominator and are
    published as their own count (see _inconclusive_unattributed).
    """

    if (
        core.classify_terminal_disposition(card)
        in learning_commit.INFRASTRUCTURE_FAILURE_CATEGORIES
    ):
        return "infrastructure"
    return "inconclusive" if _inconclusive_unattributed(card) else "quality"


# The published numerator count behind each card rate.
_RATE_COUNT_KEYS: dict[str, str] = {
    "accepted_rate": "accepted_count",
    "review_ready_rate": "review_ready_count",
    "validation_failure_rate": "validation_failure_count",
}


def _card_rates(quality_cards: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Counts and rates over quality cards; a rate with no sample is None."""

    sample_count = accepted = review_ready = failed = 0
    for card in quality_cards:
        sample_count += 1
        card_accepted = _card_accepted(card)
        accepted += int(card_accepted)
        review_ready += int(
            card_accepted or str(card.get("status") or "") in _RATE_SUCCESS_STATUSES
        )
        # Same single source of truth as _outcome_bucket: a quality card only
        # counts as a code-quality failure when the canonical taxonomy
        # classifies it CANDIDATE_CODE and it was not itself manager-accepted
        # (an accepted review_ready card is a success, not a failure) -- never
        # a private literal here.
        failed += int(
            _deterministic_verification_failed(card)
            or (
                not card_accepted
                and core.classify_terminal_disposition(card)
                in learning_commit.CODE_QUALITY_FAILURE_CATEGORIES
            )
        )
    rates: dict[str, Any] = {
        "sample_count": sample_count,
        "accepted_count": accepted,
        "review_ready_count": review_ready,
        "validation_failure_count": failed,
    }
    for rate_key, count_key in _RATE_COUNT_KEYS.items():
        rates[rate_key] = rates[count_key] / sample_count if sample_count else None
    return rates


def _card_decided(card: Mapping[str, Any]) -> bool:
    """A card that reached an outcome: accepted, or terminally reviewed/failed."""
    return (
        _card_accepted(card)
        or isinstance(card.get("terminal_review"), Mapping)
        or isinstance(card.get("terminal_failure"), Mapping)
        or (
            bool(card.get("terminal_substatus"))
            and card.get("status") not in ("pending", "processing")
        )
    )


def _model_family(model: str) -> str:
    """The alias a model spelling belongs to, or the spelling itself.

    The inverse of :func:`route_model_identities`, read from the same two alias
    owners, so ``opus``, ``claude-opus-5`` and the pinned launcher id are one
    family in both directions.
    """

    name = str(model or "").strip()
    for alias in (*_EDITOR_MODEL_ALIASES, *cli_model_discovery.CLAUDE_CLI_PINNED_MODELS):
        if name in route_model_identities(alias):
            return alias
    return name


def _route_runner_keys(worker: Mapping[str, Any], adapter_ids: Iterable[str]) -> set[str]:
    """Every runner spelling a card launched on this route may carry, folded.

    The one runner-to-worker mapping: ``execution_runner`` over the worker id
    and each model identity (so a renamed worker keeps the runners its model
    was launched under), folded by the runner policy's own spelling key.
    """

    worker_id = str(worker.get("worker_id") or "")
    names = {worker_id, *route_model_identities(str(worker.get("model") or ""))}
    spellings = {worker_id} | {
        execution_runner(name, adapter) for name in names for adapter in adapter_ids
    }
    return {
        key
        for key in (runner_topic_policy.runner_id_fold_key(name) for name in spellings)
        if key
    }


def _attribute_decided_cards(
    cards: Iterable[Mapping[str, Any]],
    claims: list[tuple[Mapping[str, Any], set[str]]],
    processes: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Attribute each decided canonical card to the catalog route that owns it.

    Outcomes are read from the canonical card store, not from the rotating
    process ledger (which held 22 processes while the store held 5,000 decided
    cards).  ``claims`` holds each catalog row with the adapters it answers
    for.  A card resolves, in order, to:

    1. the rows owning its exact ``terminal_review.evidence`` adapter+model;
    2. when no row does, the rows of its model family, so history survives a
       route moving to a new adapter;
    3. when it names no model, the rows its ``runner`` names;
    4. when it records no route at all, the rows its ``processes`` ran on.

    Steps 2 to 4 are inferences, so they count only when they settle on ONE
    route (the runner breaks a tie); otherwise the card is counted as
    unattributed instead of guessed.  One pass over a materialized list.
    """

    route_owners: dict[tuple[str, str], list[int]] = {}
    family_owners: dict[str, list[int]] = {}
    runner_owners: dict[str, list[int]] = {}
    route_of: list[tuple[str, str]] = []
    for position, (worker, adapter_ids) in enumerate(claims):
        model = str(worker.get("model") or "")
        family = _model_family(model)
        route_of.append((str(worker.get("adapter_id") or ""), family))
        family_owners.setdefault(family, []).append(position)
        for adapter in adapter_ids:
            for name in route_model_identities(model):
                route_owners.setdefault((adapter, name), []).append(position)
        for key in _route_runner_keys(worker, adapter_ids):
            runner_owners.setdefault(key, []).append(position)

    process_routes: dict[str, set[tuple[str, str]]] = {}
    for process in processes:
        process_routes.setdefault(str(process.get("task_id") or ""), set()).add(
            (str(process.get("adapter_id") or ""), str(process.get("model") or ""))
        )

    attributed: list[list[Mapping[str, Any]]] = [[] for _ in claims]
    decided = unattributed = 0
    for card in cards:
        if not _card_decided(card):
            continue
        decided += 1
        terminal = card.get("terminal_review")
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        if not isinstance(evidence, Mapping):
            evidence = {}
        adapter, model = route_evidence_identity(
            evidence.get("adapter_id"), evidence.get("model")
        )
        owners = route_owners.get((adapter, model), []) if adapter and model else []
        if not owners:
            named = runner_owners.get(
                runner_topic_policy.runner_id_fold_key(str(card.get("runner") or "")), []
            )
            owners = family_owners.get(_model_family(model), []) if model else named
            if len({route_of[position] for position in owners}) > 1:
                owners = [position for position in owners if position in named]
            if len({route_of[position] for position in owners}) != 1:
                owners = []
        if not owners and not (adapter and model):
            # A card retried on another route names two owners (an undeclared
            # route is an empty one), so it is credited to neither.
            ran_on = {
                tuple(route_owners.get(route, ()))
                for route in process_routes.get(str(card.get("task_id") or ""), ())
            }
            owners = list(ran_on.pop()) if len(ran_on) == 1 else []
        for position in owners:
            attributed[position].append(card)
        if not owners:
            unattributed += 1
    return {
        "cards": attributed,
        "decided_cards": decided,
        "unattributed_decided_cards": unattributed,
    }


def _outcomes_by_class(
    quality_cards: Iterable[Mapping[str, Any]],
    inconclusive_cards: Iterable[Mapping[str, Any]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """Card rates per task family and risk tier.

    Raw per-model rates carry routing selection bias (the easy cards go to the
    cheap model, the rework to the strong one), so history-based ranking must
    compare models within one family/risk class.  Family and risk are read by
    their single owners, ``cost_ledger._task_family``/``_task_risk``, the same
    partition ``cost_per_accepted_outcome`` publishes.  Numerator, denominator
    and excluded classes are those of the overall ``rate_basis``.
    """

    cells: dict[tuple[str, str], tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]] = {}
    for slot, cards in enumerate((quality_cards, inconclusive_cards)):
        for card in cards:
            record = dict(card)
            key = (cost_ledger._task_family(record), cost_ledger._task_risk(record))
            cells.setdefault(key, ([], []))[slot].append(card)
    published: dict[str, dict[str, dict[str, Any]]] = {}
    for (family, risk), (quality, inconclusive) in sorted(
        cells.items(), key=lambda cell: cell[0]
    ):
        published.setdefault(family, {})[risk] = {
            **_card_rates(quality),
            "inconclusive_outcome_count": len(inconclusive),
        }
    return published


CARD_CLASS_RATE_SOURCE = "canonical_cards_same_task_family_and_risk"


def _class_outcomes(
    outcomes: Mapping[str, Any], family: str, risk: str
) -> tuple[Mapping[str, Any], bool]:
    """``(rates, class_matched)`` a rank may compare for one family/risk class.

    A row that publishes ``by_class`` is read only from the requested cell; a
    missing cell, or a request that names no single family, is no evidence.  A
    row without the partition (a snapshot not built here) keeps its overall
    rates and is reported as not class-matched.
    """

    by_class = outcomes.get("by_class")
    if not isinstance(by_class, Mapping):
        return outcomes, False
    risks = by_class.get(family) if family != "unknown" else None
    cell = risks.get(risk) if isinstance(risks, Mapping) else None
    return (cell, True) if isinstance(cell, Mapping) else ({}, True)


def _rate_basis(
    numerator: int,
    denominator: int,
    *,
    unit: str,
    numerator_classes: Iterable[str],
    denominator_classes: Iterable[str],
    excluded_classes: Iterable[str],
    excluded_inconclusive_count: int | None,
) -> dict[str, Any]:
    """The machine-readable basis published beside one rate value.

    ``excluded_inconclusive_count`` is ``None`` only when the rate's owner
    does not measure inconclusive exclusion -- never a silent zero.
    """
    return {
        "unit": unit,
        "numerator": numerator,
        "denominator": denominator,
        "numerator_classes": list(numerator_classes),
        "denominator_classes": list(denominator_classes),
        "excluded_classes": list(excluded_classes),
        "excluded_inconclusive_count": excluded_inconclusive_count,
    }


def _usage_row_cost_known(item: Mapping[str, Any]) -> bool:
    declared = item.get("cost_known")
    if declared is not None:
        return declared is True
    return float(item.get("cost_usd") or 0.0) > 0.0


def _usage_totals(attempts: int, rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Token and cost numbers of one row set, computed like the overall ones."""
    tokens = sum(int(item.get("total_tokens") or 0) for item in rows)
    known = [item for item in rows if _usage_row_cost_known(item)]
    known_tokens = sum(int(item.get("total_tokens") or 0) for item in known)
    cost = sum(float(item.get("cost_usd") or 0.0) for item in known)
    return {
        "attempts": attempts,
        "total_tokens": tokens,
        "estimated_tokens_per_attempt": (
            round(tokens / attempts) if tokens and attempts else None
        ),
        "cost_usd_per_1k_tokens": (
            round(cost * 1000.0 / known_tokens, 6) if cost and known_tokens else None
        ),
    }


def _usage_by_work(
    matched: list[Mapping[str, Any]],
    usage_source: list[Mapping[str, Any]],
    card_by_task: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Split one route's attempts and usage into review runs and other work.

    A row is a review when the canonical card of its task is a review card
    (``cost_ledger._task_family``); a row with no card is work.
    """

    def partition(item: Mapping[str, Any]) -> str:
        card = card_by_task.get(str(item.get("task_id") or ""))
        is_review = isinstance(card, Mapping) and cost_ledger._task_family(card) == "review"
        return "review" if is_review else "work"

    return {
        name: _usage_totals(
            sum(1 for item in matched if partition(item) == name),
            [item for item in usage_source if partition(item) == name],
        )
        for name in ("review", "work")
    }


def _cost_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value >= 0.0 else None


def _route_cost_stats(route: Mapping[str, Any], partition: str) -> dict[str, Any]:
    """One route's own-partition and overall cost numbers plus published price.

    A row carrying no ``usage_by_work`` (a caller-built catalog) has only its
    overall numbers, which then stand for its partition too (``legacy``).
    """
    outcomes = route.get("outcomes") if isinstance(route, Mapping) else None
    outcomes = outcomes if isinstance(outcomes, Mapping) else {}
    overall = {
        "attempts": int(_cost_number(outcomes.get("attempt_count")) or 0),
        "tokens": _cost_number(outcomes.get("estimated_tokens_per_attempt")),
        "rate": _cost_number(outcomes.get("cost_usd_per_1k_tokens")),
    }
    by_work = outcomes.get("usage_by_work")
    legacy = not isinstance(by_work, Mapping)
    if legacy:
        own = overall
    else:
        part = by_work.get(partition)
        part = part if isinstance(part, Mapping) else {}
        own = {
            "attempts": int(_cost_number(part.get("attempts")) or 0),
            "tokens": _cost_number(part.get("estimated_tokens_per_attempt")),
            "rate": _cost_number(part.get("cost_usd_per_1k_tokens")),
        }
    price = cost_ledger.published_input_price(str(route.get("model") or ""))
    return {
        "own": own,
        "overall": overall,
        "legacy": legacy,
        "price": price if price is not None and price > 0.0 else None,
        "order": (str(route.get("model") or ""), str(route.get("worker_id") or "")),
        "pooled": not route.get("duplicate_route_of"),
    }


def _resolve_route_costs(
    routes: list[Mapping[str, Any]], partition: str
) -> list[dict[str, Any]]:
    """Cost rate and token estimate of every route for one kind of work.

    Pure over the route list; the answer is aligned with ``routes``.  Tokens per
    attempt: the route's own partition value once it has MIN_OUTCOME_SAMPLES
    attempts there, else the median of the routes that do, else None (the
    router's prior, the same for every route).  Rate, first that applies:
    own partition (observed); the published price ratio against the priced
    reference route (published_price_ratio); own overall rate
    (observed_other_work); own published price / 1000 when no priced route is
    measured at all (published_price); else None (unknown, sorts behind).
    """
    stats = [_route_cost_stats(route, partition) for route in routes]
    pool = [item for item in stats if item["pooled"]]
    minimum = workforce_router.MIN_OUTCOME_SAMPLES

    def reference(basis: str) -> tuple[float, float] | None:
        candidates = [
            item for item in pool
            if item["price"] is not None
            and (item[basis]["rate"] or 0.0) > 0.0
        ]
        if not candidates:
            return None
        best = min(candidates, key=lambda item: (-item[basis]["attempts"], item["order"]))
        return best[basis]["rate"], best["price"]

    # The partition's own reference first; only when no priced route has a
    # rate there does the priced route with the most attempts overall stand in.
    ref = reference("own") or reference("overall")
    qualified = [
        item["own"]["tokens"] for item in pool
        if item["own"]["attempts"] >= minimum and item["own"]["tokens"]
    ]
    resolved: list[dict[str, Any]] = []
    for item in stats:
        own, price = item["own"], item["price"]
        if own["rate"] is not None:
            rate, rate_source = own["rate"], "observed"
        elif price is not None and ref is not None:
            rate, rate_source = ref[0] * price / ref[1], "published_price_ratio"
        elif item["overall"]["rate"] is not None:
            rate, rate_source = item["overall"]["rate"], "observed_other_work"
        elif price is not None:
            rate, rate_source = price / 1000.0, "published_price"
        else:
            rate, rate_source = None, "unknown"
        own_tokens = own["tokens"]
        if own_tokens and (own["attempts"] >= minimum or item["legacy"]):
            tokens, tokens_source = own_tokens, "observed"
        elif qualified:
            tokens, tokens_source = median(qualified), "partition_median"
        else:
            tokens, tokens_source = None, "conservative_prior"
        resolved.append({
            "rate": rate,
            "rate_source": rate_source,
            "tokens": int(round(tokens)) if tokens is not None else None,
            "tokens_source": tokens_source,
        })
    return resolved


def build_catalog(
    repo_root: Path | str,
    *,
    cards: Iterable[Mapping[str, Any]] | None = None,
    process_rows: Iterable[Mapping[str, Any]] | None = None,
    usage_rows: Iterable[Mapping[str, Any]] | None = None,
    preflight: Mapping[str, Any] | None = None,
    cost_per_accepted_outcome: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    catalog = load_catalog(root)
    model_policy = model_settings.load(root)
    task_cards = [dict(item) for item in (cards if cards is not None else _canonical_cards(root))]
    processes = [dict(item) for item in (process_rows or [])]
    usage = [dict(item) for item in (usage_rows or [])]
    card_by_task = {str(item.get("task_id") or ""): item for item in task_cards}
    identity_recovered = 0
    for process in processes:
        task_id = str(process.get("task_id") or "")
        card = card_by_task.get(task_id) or {}
        terminal = card.get("terminal_review") if isinstance(card, Mapping) else {}
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else {}
        recovered_fields: list[str] = []
        if not str(process.get("model") or "") and isinstance(evidence, Mapping):
            model = str(evidence.get("model") or "")
            if model:
                process["model"] = model
                recovered_fields.append("model")
        if not str(process.get("adapter_id") or "") and isinstance(evidence, Mapping):
            adapter = str(evidence.get("adapter_id") or "")
            if adapter:
                process["adapter_id"] = adapter
                recovered_fields.append("adapter_id")
        if not str(process.get("runner") or ""):
            runner = str(card.get("runner") or "") if isinstance(card, Mapping) else ""
            if runner:
                process["runner"] = runner
                recovered_fields.append("runner")
        if recovered_fields:
            process["identity_evidence_source"] = "canonical_terminal_review"
            process["identity_recovered_fields"] = recovered_fields
            identity_recovered += 1
    readiness = preflight or repo_policy.build_preflight(root)
    remember_preflight_snapshot(root, readiness)
    ready_by_adapter = {
        str(item.get("adapter_id") or ""): item
        for item in readiness.get("providers") or []
        if isinstance(item, Mapping)
    }
    observed_now_epoch = (
        float(now_epoch)
        if now_epoch is not None
        else datetime.now(timezone.utc).timestamp()
    )
    economic_view = dict(
        cost_per_accepted_outcome
        or cost_ledger.cost_per_accepted_outcome_view(usage, {}, task_cards)
    )
    economics_by_model = economic_view.get("routes")
    if not isinstance(economics_by_model, Mapping):
        economics_by_model = {}
    # Built once per catalog, not once per worker: reading a 90-day store per
    # row would turn the preflight path the dashboard and every launch
    # decision hit into a quadratic scan.  Both inputs are already in memory,
    # so this adds no I/O at all to any caller.
    retained_observations = retained_route_observations(task_cards, usage)
    rows: list[dict[str, Any]] = []
    attributed_process_ids: set[int] = set()
    resolved_workers = [
        (worker, *_resolve_effective_adapter(worker, ready_by_adapter, model_policy))
        for worker in _expand_discovered_workers(catalog["workers"], ready_by_adapter)
    ]
    attribution = _attribute_decided_cards(
        task_cards,
        [
            (worker, {worker["adapter_id"], effective_adapter})
            for worker, effective_adapter, _ready in resolved_workers
        ],
        processes,
    )
    for row_index, (worker, effective_adapter, adapter_ready) in enumerate(resolved_workers):
        adapter_ids_to_match = {worker["adapter_id"], effective_adapter}
        model_identities = route_model_identities(worker["model"])
        matched: list[dict[str, Any]] = []
        for index, process in enumerate(processes):
            if str(process.get("adapter_id") or "") not in adapter_ids_to_match:
                continue
            if str(process.get("model") or "") not in model_identities:
                continue
            matched.append(process)
            attributed_process_ids.add(index)
        task_ids = {str(item.get("task_id") or "") for item in matched if item.get("task_id")}
        runners = {str(item.get("runner") or "") for item in matched if item.get("runner")}
        matched_usage = [
            item for item in usage
            if str(item.get("task_id") or "") in task_ids
            and (
                not str(item.get("model") or "")
                or str(item.get("model") or "") in model_identities
            )
            and (
                not runners
                or not str(item.get("runner") or "")
                or str(item.get("runner") or "") in runners
            )
        ]
        # Cards the process ledger links to this route: attempts, retries and
        # the process-log observation count only.
        process_cards = [card_by_task[task_id] for task_id in task_ids if task_id in card_by_task]
        # Outcomes come only from the decided canonical cards this route owns.
        outcome_cards = attribution["cards"][row_index]
        quality_cards: list[Mapping[str, Any]] = []
        inconclusive_cards: list[Mapping[str, Any]] = []
        infrastructure_count = 0
        for card in outcome_cards:
            bucket = _outcome_bucket(card)
            if bucket == "infrastructure":
                infrastructure_count += 1
            elif bucket == "inconclusive":
                inconclusive_cards.append(card)
            else:
                quality_cards.append(card)
        rates = _card_rates(quality_cards)
        sample_count = rates["sample_count"]
        latencies = [
            value
            for value in (_iso_seconds(item.get("started_at"), item.get("finished_at")) for item in matched)
            if value is not None
        ]
        attempts = len(matched)
        retries = max(0, attempts - len(process_cards))
        usage_source = matched_usage or matched
        tokens = sum(int(item.get("total_tokens") or 0) for item in usage_source)
        cost_known = _usage_row_cost_known

        known_cost_rows = [item for item in usage_source if cost_known(item)]
        known_cost_tokens = sum(
            int(item.get("total_tokens") or 0) for item in known_cost_rows
        )
        cost = sum(float(item.get("cost_usd") or 0.0) for item in known_cost_rows)
        unknown_cost_tokens = sum(
            int(item.get("total_tokens") or 0)
            for item in usage_source
            if not cost_known(item)
        )
        accepted_rate = rates["accepted_rate"]
        review_rate = rates["review_ready_rate"]
        failure_rate = rates["validation_failure_rate"]
        # Attempts on an inconclusive, unattributed card leave the retry
        # denominator too; the raw attempt/retry counts above stay unchanged.
        inconclusive_task_ids = {
            str(item.get("task_id") or "")
            for item in process_cards
            if _outcome_bucket(item) == "inconclusive"
        }
        rated_attempts = sum(
            1 for item in matched
            if str(item.get("task_id") or "") not in inconclusive_task_ids
        )
        rated_retries = max(
            0, rated_attempts - (len(process_cards) - len(inconclusive_task_ids))
        )
        retry_rate = rated_retries / rated_attempts if rated_attempts else None
        rate_basis = {
            key: _rate_basis(
                rates[_RATE_COUNT_KEYS[key]],
                sample_count,
                unit="task_card",
                numerator_classes=numerator_classes,
                denominator_classes=_RATE_DENOMINATOR_CLASSES,
                excluded_classes=_RATE_EXCLUDED_CLASSES,
                excluded_inconclusive_count=len(inconclusive_cards),
            )
            for key, numerator_classes in _RATE_NUMERATOR_CLASSES.items()
        }
        rate_basis["retry_rate"] = _rate_basis(
            rated_retries,
            rated_attempts,
            unit="process_attempt",
            numerator_classes=("process_attempt:retry",),
            denominator_classes=("process_attempt:any",),
            excluded_classes=("process_attempt:inconclusive_unattributed_card",),
            excluded_inconclusive_count=attempts - rated_attempts,
        )
        discipline_scores = []
        for process in matched:
            infra = process.get("ai_infra_context")
            tool_use = infra.get("tool_use") if isinstance(infra, Mapping) else None
            discipline = (
                tool_use.get("tool_discipline")
                if isinstance(tool_use, Mapping)
                else None
            )
            score = discipline.get("score") if isinstance(discipline, Mapping) else None
            if isinstance(score, (int, float)):
                discipline_scores.append(max(0.0, min(100.0, float(score))))
        tool_discipline_score = (
            round(sum(discipline_scores) / len(discipline_scores), 2)
            if discipline_scores else None
        )
        effective = (
            max(0.0, min(accepted_rate or 0.0, review_rate or 0.0) - (failure_rate or 0.0))
            if sample_count else None
        )
        observed_score = (
            round(100.0 * (0.8 * effective + 0.2 * (1.0 - (retry_rate or 0.0))), 2)
            if effective is not None else None
        )
        effective_score = max(0.0, min(100.0, (observed_score if observed_score is not None else 50.0) + worker["manager_score_adjustment"]))
        access_observed = bool(adapter_ready.get("access_observed"))
        route_health = _route_circuit(matched, now_epoch=observed_now_epoch)
        if route_health["state"] != "open":
            route_health = (
                _provider_quota_circuit(
                    processes,
                    adapter_ids=adapter_ids_to_match,
                    model=worker["model"],
                    now_epoch=observed_now_epoch,
                )
                or route_health
            )
        route_available = route_health["state"] != "open"
        sandbox_start_failure_streak = _sandbox_start_failure_streak(matched)
        policy_provider, policy_adapter = policy_route_identity(
            worker["provider"], effective_adapter
        )
        # Preserve 0.10.24 vendor-level settings while adding the explicit
        # transport-owner gate.  A legacy disabled vendor remains fail-closed;
        # a newly disabled Copilot group now also blocks every editor route.
        vendor_policy_enabled = model_settings.evaluate_state(
            model_policy,
            provider=worker["provider"],
            adapter=effective_adapter,
            model=worker["model"],
        )
        blocked_policy_keys = model_settings.disabled_policy_keys(
            model_policy,
            provider=worker["provider"],
            adapter=effective_adapter,
            model=worker["model"],
        )
        policy_enabled = not blocked_policy_keys
        effective_enabled = bool(worker["enabled"] and policy_enabled)
        launch_eligible = bool(
            effective_enabled
            and adapter_ready.get("launchable")
            and route_available
            and not sandbox_start_failure_streak["tripped"]
        )
        exact_route_success_observed = any(
            str(process.get("state") or "").strip().casefold()
            in _ROUTE_SUCCESS_STATES
            and (epoch := _process_event_epoch(process)) is not None
            and 0.0 <= observed_now_epoch - epoch <= ROUTE_CIRCUIT_LOOKBACK_SECONDS
            for process in matched
        )
        model_routes = economics_by_model.get(worker["model"])
        if not isinstance(model_routes, Mapping):
            model_routes = {}
        model_economics = model_routes.get(effective_adapter)
        if not isinstance(model_economics, Mapping):
            model_economics = model_routes.get(worker["adapter_id"])
        if not isinstance(model_economics, Mapping):
            model_economics = {}
        # How much history this exact route already has, at ANY time -- not
        # only inside the window.  This is a different question from the
        # circuit's, and until this commit it was answered from the circuit's
        # ledger: every source below descended from the process log, which
        # this repository retains for 7 days and which held 78 minutes of
        # history when the defect was measured.  A card whose process row had
        # aged out was unreachable even though the card itself is retained for
        # 90 days, so the max of three blind sources was still blind and every
        # route published `no_terminal_execution_ever_recorded` while the
        # usage ledger returned 143 records for the same runner.
        #
        # The retained sources below reach the 90-day card store and the usage
        # ledger directly, keyed on an identity both of them record and both
        # vocabularies agree on (adapter + model).  Taking the largest fails
        # closed in the honest direction: an under-count republishes real
        # history as never-observed, which is the defect.  Over-counting is
        # prevented on the other side, in `route_evidence_identity`, which
        # refuses to attribute a record whose route it cannot resolve exactly.
        route_terminal_executions = sum(
            1 for process in matched if _process_event_epoch(process) is not None
        )
        route_identities = {
            (adapter, name)
            for adapter in adapter_ids_to_match
            for name in route_model_identities(worker["model"])
        }
        retained_decided_tasks = sum(
            retained_observations["decided_tasks"].get(identity, 0)
            for identity in route_identities
        )
        retained_usage_records = sum(
            retained_observations["usage_records"].get(identity, 0)
            for identity in route_identities
        )
        cost_ledger_decided_tasks = sum(
            int(partition.get("matched_decided_tasks") or 0)
            for family in model_economics.values()
            if isinstance(family, Mapping)
            for partition in family.values()
            if isinstance(partition, Mapping)
        )
        prior_observation_sources = {
            "process_log_cards": len(process_cards),
            "process_log_terminal_events": route_terminal_executions,
            "cost_ledger_decided_tasks": cost_ledger_decided_tasks,
            "retained_decided_task_cards": retained_decided_tasks,
            "retained_usage_records": retained_usage_records,
        }
        prior_observation_count = max(prior_observation_sources.values())
        route_family = provider_route_contracts.route_family_for_adapter(
            effective_adapter
        )
        # ONE predicate, shared with the preflight surface, for "has a round
        # trip been observed on this route?".  It reports state and evidence
        # class in the repository's existing capability vocabulary, so a
        # reader can tell a route that has never run from one that has 205
        # decided tasks and has merely gone quiet -- the two were previously
        # both published as `route_unobserved`.  It is evidence a ranker may
        # weigh; it is not a gate on selection.
        route_observation = repo_policy.route_observation_verdict(
            observed_in_window=exact_route_success_observed,
            prior_observation_count=prior_observation_count,
            observation_window_seconds=ROUTE_CIRCUIT_LOOKBACK_SECONDS,
            circuit_open_failure_kind=(
                str(route_health.get("failure_kind") or "")
                if not route_available
                else ""
            ),
            evidence_sources=prior_observation_sources,
        )
        current_round_trip = bool(exact_route_success_observed)
        if current_round_trip:
            round_trip_observed: bool | str = True
        elif (
            route_observation["state"]
            == provider_route_contracts.CAPABILITY_UNSUPPORTED
        ):
            round_trip_observed = True
        else:
            round_trip_observed = "unknown"
        availability_observed = current_round_trip
        availability_observation = {
            "question": repo_policy.ROUTE_QUESTION_ACCESS_PROBE_OBSERVED,
            "access_probe_observed": access_observed,
            "historical_quality_cards": int(sample_count),
            "windowed": False,
            "proves_round_trip": False,
            "basis": (
                "adapter_access_probe"
                if access_observed
                else "historical_quality_cards"
                if sample_count > 0
                else "none"
            ),
        }
        historical_route_observation = {
            "recorded": prior_observation_count > 0,
            "count": int(prior_observation_count),
            "sources": dict(prior_observation_sources),
            "in_current_window": current_round_trip
            or route_observation["state"]
            == provider_route_contracts.CAPABILITY_UNSUPPORTED,
            "reason": (
                str(route_observation["reason"])
                if prior_observation_count > 0 and round_trip_observed == "unknown"
                else ""
            ),
        }
        reviewer_submit = provider_route_contracts.capability_record(
            route_family,
            provider_route_contracts.CAPABILITY_REVIEWER_SUBMIT,
        ).as_dict()
        readiness_status = (
            "route_circuit_open"
            if not route_available
            else str(adapter_ready.get("status") or "unobserved")
        )
        # Availability is startability AND no tripped failure circuit -- one
        # question each, both already answered elsewhere and quoted here.  It
        # deliberately does NOT require an observed round trip: a route nobody
        # has run yet is unmeasured, not known-bad, and requiring a success to
        # become available is a gate that can never open on a fresh install
        # and that closes again after a week away.  Failures, not the absence
        # of successes, are what `route_available` reports.
        available = launch_eligible
        # `available=false` must never be a bare no.  Each branch names the
        # exact fact that blocked selection, and when the blocker belongs to
        # the OTHER surface the row quotes that surface's own verdict rather
        # than inventing a second word for it -- which is how the two stop
        # contradicting each other.
        if available:
            availability_reason = ""
        elif not worker["enabled"]:
            availability_reason = WORKER_DISABLED_BLOCKER
        elif not policy_enabled:
            availability_reason = "route_disabled_by_repository_model_settings"
        elif sandbox_start_failure_streak["tripped"]:
            availability_reason = "sandbox_start_failure_streak"
        elif not adapter_ready.get("launchable"):
            availability_reason = (
                f"{repo_policy.ROUTE_QUESTION_STARTABLE}:"
                f"{str(adapter_ready.get('status') or 'unknown')[:64]}"
            )
        else:
            availability_reason = str(route_observation["reason"])
        rows.append({
            "execution_runner": execution_runner(
                worker["worker_id"], effective_adapter
            ),
            **worker,
            "enabled": effective_enabled,
            "policy_enabled": policy_enabled,
            "policy_provider": policy_provider,
            "policy_adapter": policy_adapter,
            "vendor_policy_enabled": vendor_policy_enabled,
            "policy_identity": _policy_identity(
                worker["provider"], effective_adapter, worker["model"]
            ),
            "blocked_policy_keys": blocked_policy_keys,
            "effective_adapter_id": effective_adapter,
            "adapter_fallback_used": effective_adapter != worker["adapter_id"],
            "launch_eligible": launch_eligible,
            "available": available,
            # `route_question` names the question `route_observation` answers,
            # which is the round-trip one for every row.
            #
            # `available` answers a different question and must not be
            # mislabelled.  It is a conjunction of exactly the two questions
            # below, the same two for every route: can this route be STARTED
            # here (preflight's question, decided from preflight's own
            # `launchable`), and is its failure circuit closed.  It used to
            # conjoin a third question -- "was a round trip observed in the
            # last 24 hours?" -- for two provider families only, which is why
            # a fresh install could never start them.  Publishing the
            # conjunction is what lets a reader check it.
            "route_question": repo_policy.ROUTE_QUESTION_ROUND_TRIP_OBSERVED,
            "availability_predicate": [
                repo_policy.ROUTE_QUESTION_STARTABLE,
                repo_policy.ROUTE_QUESTION_FAILURE_CIRCUIT_CLOSED,
            ],
            "route_family": route_family,
            "availability_reason": availability_reason,
            "route_observation": route_observation,
            "availability_observed": availability_observed,
            "availability_observation": availability_observation,
            "round_trip_observed": round_trip_observed,
            "historical_route_observation": historical_route_observation,
            "reviewer_submit": reviewer_submit,
            "readiness_status": readiness_status,
            "readiness": {
                "status": readiness_status,
                "question": repo_policy.ROUTE_QUESTION_STARTABLE,
                "proves_round_trip": False,
            },
            "route_health": route_health,
            "sandbox_start_failure_streak": sandbox_start_failure_streak,
            "quota_observed": False,
            "quota_state": "unavailable_from_provider_api",
            "outcomes": {
                "sample_count": sample_count,
                "attempted_task_count": len(outcome_cards),
                "infrastructure_failure_count": infrastructure_count,
                "inconclusive_outcome_count": len(inconclusive_cards),
                "attempt_count": attempts,
                "retry_count": retries,
                "accepted_rate": accepted_rate,
                "review_ready_rate": review_rate,
                "validation_failure_rate": failure_rate,
                "retry_rate": retry_rate,
                "rate_basis": rate_basis,
                "by_class": _outcomes_by_class(quality_cards, inconclusive_cards),
                "p50_latency_seconds": median(latencies) if latencies else None,
                "p95_latency_seconds": _percentile(latencies, 0.95),
                "total_tokens": tokens,
                "estimated_tokens_per_attempt": (
                    round(tokens / attempts) if tokens and attempts else None
                ),
                "tool_discipline_score": tool_discipline_score,
                "tool_discipline_samples": len(discipline_scores),
                "tool_discipline_role": "observational_tiebreaker_only",
                "cost_usd": round(cost, 6) if cost else None,
                "cost_known_records": len(known_cost_rows),
                "cost_unknown_records": len(usage_source) - len(known_cost_rows),
                "tokens_with_known_cost": known_cost_tokens,
                "tokens_with_unknown_cost": unknown_cost_tokens,
                "cost_usd_per_1k_tokens": (
                    round(cost * 1000.0 / known_cost_tokens, 6)
                    if cost and known_cost_tokens else None
                ),
                "usage_by_work": _usage_by_work(matched, usage_source, card_by_task),
                "evidence_source": "observed" if sample_count else "conservative_prior",
            },
            "cost_per_accepted_outcome": dict(model_economics),
            "observed_score": observed_score,
            "effective_score": round(effective_score, 2),
        })
    # NF-2026-01185: the published launch_eligible/available pass through the
    # same rule rank and reroute call, so a duplicate runner+adapter loser is
    # never advertised as launchable.
    rows = resolve_duplicate_routes(rows)
    for row in rows:
        blocker = route_eligibility(row)
        if blocker and row["launch_eligible"]:
            row["launch_eligible"] = False
            row["available"] = False
            row["availability_reason"] = blocker
        # NF-2026-02908: the same fields an upsert reply carries, after the
        # final eligibility verdict so the two can never disagree.
        row["launchable"] = bool(row["launch_eligible"])
        row["blocked_by"] = "" if row["launchable"] else (
            POLICY_BLOCKER if not row["policy_enabled"] else row["availability_reason"]
        )
    unattributed = [
        process for index, process in enumerate(processes)
        if index not in attributed_process_ids
    ]
    missing_model = sum(1 for process in unattributed if not str(process.get("model") or ""))
    return {
        "ok": True,
        "schema_id": SCHEMA_ID,
        "revision": catalog["revision"],
        "configured": bool(catalog.get("configured")),
        "workers": rows,
        "summary": {
            "workers": len(rows),
            "enabled": sum(1 for item in rows if item["enabled"]),
            "available": sum(1 for item in rows if item["available"]),
            "observed": sum(1 for item in rows if item["outcomes"]["sample_count"]),
            # The two facts the operator needs, side by side.  A route can be
            # startable and never have completed anything; both counts being
            # different is normal and is no longer readable as the control
            # plane disagreeing with itself.
            "startable": sum(1 for item in rows if item["launch_eligible"]),
            "round_trip_observed_in_window": sum(
                1
                for item in rows
                if item["route_observation"]["state"]
                == provider_route_contracts.CAPABILITY_SUPPORTED
            ),
            "startable_without_observed_round_trip": sum(
                1
                for item in rows
                if item["launch_eligible"]
                and item["route_observation"]["state"]
                != provider_route_contracts.CAPABILITY_SUPPORTED
            ),
            # Routes that have decided history the window cannot see.  A
            # non-zero count here is exactly the population that used to be
            # published as never observed.
            "decided_history_outside_observation_window": sum(
                1
                for item in rows
                if item["route_observation"]["reason"]
                == repo_policy.ROUTE_OBSERVATION_OUTSIDE_WINDOW
            ),
            "unattributed_process_rows": len(unattributed),
            "unattributed_missing_model_rows": missing_model,
            "unattributed_unknown_adapter_or_model_rows": len(unattributed) - missing_model,
            "process_identity_recovered_rows": identity_recovered,
            # Decided canonical cards, and those no single catalog route owns:
            # a zero sample_count is checkable against both.
            "decided_cards": attribution["decided_cards"],
            "unattributed_decided_cards": attribution["unattributed_decided_cards"],
        },
        "truth_contract": {
            "provider_quota_fabricated": False,
            "missing_outcomes_use_labeled_prior": True,
            "manager_adjustment_range": [-20.0, 20.0],
            "economic_routing_is_advisory_only": True,
            "unknown_cost_never_ranks_as_free": True,
            "repository_model_policy_enforced": True,
            # This surface answers the round-trip question only.  Whether a
            # route can be STARTED is `build_preflight`'s question and is
            # quoted verbatim into `availability_reason` when it is the
            # blocker, so the two surfaces never publish rival words for the
            # same fact.
            "route_question": repo_policy.ROUTE_QUESTION_ROUND_TRIP_OBSERVED,
            "startability_question_answered_by": "repo_policy.build_preflight",
            "unmeasured_never_reported_as_measured_empty": True,
            "availability_observed_is_current_round_trip_only": True,
            "startability_never_sets_round_trip_observed": True,
        },
    }


def default_process_rows(repo_root: Path | str, *, limit: int = 1000) -> list[dict[str, Any]]:
    """Read one authority repository's bounded process ledger, read-only."""
    # Imported lazily: dashboard imports this module during server bootstrap.
    # The reader is handed the exact authority repository's process log, so it
    # can never fall back to the ambient ProcessManager of another VS Code
    # window and attribute another repository's runs to this one.
    from . import dashboard

    report = dashboard.read_process_runs(
        process_log_path=(
            Path(repo_root) / ".aiworkhub/runtime/process_logs/process_events.jsonl"
        ),
        limit=limit,
    )
    return [dict(item) for item in report.get("processes") or [] if isinstance(item, dict)]


def build_routing_catalog(
    repo_root: Path | str,
    *,
    cards: Iterable[Mapping[str, Any]] | None = None,
    process_rows: Iterable[Mapping[str, Any]] | None = None,
    preflight: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Assemble the fully evidenced catalog every routing caller needs.

    ``build_catalog`` defaults ``process_rows``, ``usage_rows`` and
    ``cost_per_accepted_outcome`` to empty.  A caller that omits them therefore
    ranks every candidate on the conservative prior and resolves the resulting
    total tie on the lexical ``(provider, model, worker_id)`` tie-break -- a
    routing decision reached on no evidence at all, and one that looks
    successful from the outside.

    Outcome rates come from the canonical cards (NF-2026-02901); the process
    ledger supplies attempts, latency and live route state.

    This is the single place that joins the process ledger and the cost ledger
    onto the catalog, so no caller has to remember to assemble three arguments
    by hand and none can assemble only some of them.  It is strictly slower
    than the bare ``build_catalog`` call because it reads two ledgers; the
    point is that the evidence is present, never that ranking gets faster.
    """
    root = Path(repo_root).resolve()
    rows = (
        [dict(item) for item in process_rows]
        if process_rows is not None
        else default_process_rows(root)
    )
    ledger = cost_ledger.build_cost_ledger(repo_root=root, include_tasks=True)
    return build_catalog(
        root,
        cards=cards,
        process_rows=rows,
        usage_rows=ledger.get("tasks") or [],
        cost_per_accepted_outcome=ledger.get("cost_per_accepted_outcome") or {},
        preflight=preflight,
        now_epoch=now_epoch,
    )


def _rank_card(repo_root: Path | str, task_id: str) -> tuple[Mapping[str, Any] | None, str]:
    """Load the ranked card by task_id; ``(None, state)`` keeps the old ranking.

    The state is published on the decision, so an unknown or unreadable card
    is a named fact, never a silent capability pass.
    """

    if not str(task_id or "").strip():
        return None, "no_task_id"
    try:
        card = task_store.get_task(Path(repo_root), str(task_id))
    except task_store.StorageNotReadyError:
        # No task store at all: no card can be named, exactly an unknown id.
        return None, "unknown_task_id:store_not_ready"
    except Exception as exc:  # noqa: BLE001 - refuses vscode_lm routes in rank_task
        return None, f"card_unreadable:{type(exc).__name__}"
    if not isinstance(card, Mapping):
        return None, "unknown_task_id"
    return card, "loaded"


def rank_task(
    repo_root: Path | str,
    task: workforce_router.TaskRequirements,
    *,
    catalog: Mapping[str, Any] | None = None,
    require_capability_evidence: bool = False,
) -> dict[str, Any]:
    snapshot = dict(catalog or build_catalog(repo_root))
    card, card_lookup = _rank_card(repo_root, task.task_id)
    workers_prior: list[workforce_router.WorkerCapability] = []
    workers_measured: list[workforce_router.WorkerCapability] = []
    outcome_evidence_by_route: dict[tuple[str, str, str], dict[str, Any]] = {}
    item_by_route: dict[tuple[str, str, str], tuple[Mapping[str, Any], str]] = {}
    excluded_routes: list[dict[str, Any]] = []
    requested_families = [
        family
        for family in ("code", "research", "linguistic", "review", "mechanical")
        if family in task.kinds
    ]
    requested_family = (
        requested_families[0] if len(requested_families) == 1 else "unknown"
    )
    # NF-2026-01185: rank resolves duplicates and judges availability with the
    # very rule reroute and the catalog call; a route the card's validation
    # rules out (native toolchain/shell on vscode_lm) is dropped BEFORE
    # ranking, so scores and tie-breaks of the remaining routes are untouched.
    routes = resolve_duplicate_routes(snapshot.get("workers") or [])
    # NF-2026-03236: cost is compared on the same kind of work: a review is
    # priced from review runs, everything else from implementation runs.
    route_costs = _resolve_route_costs(
        routes, "review" if requested_family == "review" else "work"
    )
    winner_keys = {
        (str(row.get("worker_id") or ""), route_identity(row)[1], str(row.get("model") or ""))
        for row in routes
        if not row.get("duplicate_route_of")
    }
    for route_index, item in enumerate(routes):
        eligibility = route_eligibility(
            item,
            card=card,
            card_unreadable=card_lookup.partition(":")[2]
            if card_lookup.startswith("card_unreadable:")
            else "",
            # NF-2026-02830: a manager rank must prove the adapter serves the
            # card; a card that was never loaded proves nothing.
            card_unknown=card_lookup if require_capability_evidence and card is None else "",
        )
        runner, adapter = route_identity(item)
        route_key = (str(item.get("worker_id") or ""), adapter, str(item.get("model") or ""))
        # A duplicate loser with its winner's exact key (the codex_cli fallback
        # onto vscode_lm) is the same launch identity: ranking it as well would
        # overwrite the winner's annotations, so it is listed as excluded.
        if eligibility.startswith("capability:") or (
            item.get("duplicate_route_of") and route_key in winner_keys
        ):
            excluded_routes.append({
                "worker_id": route_key[0],
                "adapter_id": adapter,
                "execution_runner": runner,
                "model": route_key[2],
                "reason": eligibility,
            })
            continue
        item_by_route[route_key] = (item, eligibility)
        outcomes = item.get("outcomes") if isinstance(item, Mapping) else {}
        if not isinstance(outcomes, Mapping):
            outcomes = {}
        economic_by_family = item.get("cost_per_accepted_outcome") if isinstance(item, Mapping) else {}
        if not isinstance(economic_by_family, Mapping):
            economic_by_family = {}
        economics = economic_by_family.get(requested_family)
        if not isinstance(economics, Mapping):
            economics = {}
        economics = economics.get(task.risk)
        if not isinstance(economics, Mapping):
            economics = {}
        # The measured cost_per_accepted_outcome partition already joins matched
        # decided tasks on the SAME task family and risk tier resolved here, so
        # its acceptance rate is the outcome evidence for this exact population.
        # A partition with a matched population is scored on its measured rate;
        # one with none reads the canonical cards of the same class, and a route
        # with neither keeps the labelled conservative prior, so a caller can
        # always tell a ranked-on-evidence decision from a ranked-on-nothing one.
        class_outcomes, class_matched = _class_outcomes(
            outcomes, requested_family, task.risk
        )
        prior_accepted_rate = class_outcomes.get("accepted_rate")
        prior_sample_count = int(class_outcomes.get("sample_count") or 0)
        matched_decided_tasks = int(economics.get("matched_decided_tasks") or 0)
        accepted_outcomes = int(economics.get("accepted_outcomes") or 0)
        measured_acceptance_rate = economics.get("acceptance_rate")
        if measured_acceptance_rate is None and matched_decided_tasks > 0:
            measured_acceptance_rate = accepted_outcomes / matched_decided_tasks
        if matched_decided_tasks > 0 and measured_acceptance_rate is not None:
            reported_accepted_rate: float | None = round(float(measured_acceptance_rate), 6)
            accepted_rate_source = "measured_cost_per_accepted_outcome_partition"
            evidence_sample_count = matched_decided_tasks
            # The partition's owner (cost_ledger) does not measure inconclusive
            # exclusion, so its count is published as unmeasured, not zero.
            accepted_rate_basis: Mapping[str, Any] | None = _rate_basis(
                accepted_outcomes,
                matched_decided_tasks,
                unit="decided_task",
                numerator_classes=("cost_ledger:accepted_outcome",),
                denominator_classes=("cost_ledger:matched_decided_task",),
                excluded_classes=(),
                excluded_inconclusive_count=None,
            )
        elif class_matched and prior_sample_count > 0:
            reported_accepted_rate = prior_accepted_rate
            accepted_rate_source = CARD_CLASS_RATE_SOURCE
            evidence_sample_count = prior_sample_count
            accepted_rate_basis = _rate_basis(
                int(class_outcomes.get("accepted_count") or 0),
                prior_sample_count,
                unit="task_card",
                numerator_classes=_RATE_NUMERATOR_CLASSES["accepted_rate"],
                denominator_classes=_RATE_DENOMINATOR_CLASSES,
                excluded_classes=_RATE_EXCLUDED_CLASSES,
                excluded_inconclusive_count=int(
                    class_outcomes.get("inconclusive_outcome_count") or 0
                ),
            )
        else:
            reported_accepted_rate = prior_accepted_rate
            accepted_rate_source = "conservative_prior"
            evidence_sample_count = 0
            prior_basis = class_outcomes.get("rate_basis")
            accepted_rate_basis = (
                prior_basis.get("accepted_rate")
                if isinstance(prior_basis, Mapping) else None
            )
        shared_evidence = dict(
            review_ready_rate=class_outcomes.get("review_ready_rate"),
            validation_failure_rate=class_outcomes.get("validation_failure_rate"),
            p50_latency_seconds=outcomes.get("p50_latency_seconds"),
            p95_latency_seconds=outcomes.get("p95_latency_seconds"),
            cost_usd_per_1k_tokens=route_costs[route_index]["rate"],
            estimated_tokens=route_costs[route_index]["tokens"],
            cost_source=route_costs[route_index]["rate_source"],
            tokens_source=route_costs[route_index]["tokens_source"],
            tool_discipline_score=outcomes.get("tool_discipline_score"),
            cost_per_accepted_outcome_usd=economics.get("cost_per_accepted_outcome_usd"),
            economic_evidence_state=str(economics.get("state") or "UNMEASURED"),
            economic_matched_tasks=matched_decided_tasks,
            economic_accepted_outcomes=accepted_outcomes,
            economic_cost_coverage=economics.get("cost_coverage"),
        )
        common = dict(
            worker_id=item["worker_id"], adapter_id=adapter, model=item["model"], provider=item["provider"],
            supports=item["supports"], tools=item["tools"], max_context_tokens=item["max_context_tokens"],
            max_risk=item["max_risk"], quality_ceiling=item["quality_ceiling"],
            available=not eligibility, credential_ok=not eligibility, quota_available=None,
            manager_score_adjustment=float(item.get("manager_score_adjustment") or 0.0),
        )
        # The prior keeps its own reported sample_count; the measured candidate
        # carries the matched-population count so its score_components can never
        # show a measured accepted_rate beside a zero sample_count (NF-2026-00585).
        workers_prior.append(workforce_router.WorkerCapability.build(
            **common,
            evidence=workforce_router.OutcomeEvidence(accepted_rate=prior_accepted_rate, sample_count=prior_sample_count, **shared_evidence),
        ))
        workers_measured.append(workforce_router.WorkerCapability.build(
            **common,
            evidence=workforce_router.OutcomeEvidence(accepted_rate=reported_accepted_rate, sample_count=evidence_sample_count, **shared_evidence),
        ))
        outcome_evidence_by_route[route_key] = {
            "accepted_rate": reported_accepted_rate,
            "accepted_rate_source": accepted_rate_source,
            "accepted_rate_basis": accepted_rate_basis,
            "task_family": requested_family,
            "risk_tier": task.risk,
            "sample_count": evidence_sample_count,
            "matched_decided_tasks": matched_decided_tasks,
            "accepted_outcomes": accepted_outcomes,
            "economic_evidence_state": str(economics.get("state") or "UNMEASURED"),
        }
    # Which worker policy selects is computed from the canonical card outcomes
    # of the requested family/risk class (or the conservative prior when that
    # class has none), never from a route's overall rate, which only records
    # which cards routing gave it.  The cost_per_accepted_outcome partition
    # changes what the score reports, never selection: letting it select is a
    # separate, still-gated routing decision (economic_routing_is_advisory_only
    # stays true).
    prior_decision = workforce_router.rank_workforce(task, workers_prior)
    decision = prior_decision.as_dict()
    measured_components = {
        (candidate.worker_id, candidate.adapter_id, candidate.model): candidate.score_components
        for candidate in workforce_router.rank_workforce(task, workers_measured).candidates
    }
    decision["economic_advisory"] = workforce_router.economic_advisory(prior_decision)
    decision["economic_advisory"]["task_family"] = requested_family
    decision["economic_advisory"]["risk_tier"] = task.risk
    for candidate in decision.get("candidates") or []:
        worker_id = str(candidate.get("worker_id") or "")
        route_key = (
            worker_id,
            str(candidate.get("adapter_id") or ""),
            str(candidate.get("model") or ""),
        )
        item, eligibility = item_by_route.get(route_key, ({}, ""))
        measured = measured_components.get(route_key)
        if isinstance(measured, Mapping):
            components = dict(measured)
            outcome_evidence = outcome_evidence_by_route.get(route_key, {})
            evidence_sources = dict(components.get("evidence_sources") or {})
            if outcome_evidence.get("accepted_rate_source") == "measured_cost_per_accepted_outcome_partition":
                evidence_sources["accepted_rate"] = "measured_cost_per_accepted_outcome_partition"
            components["evidence_sources"] = evidence_sources
            components["outcome_evidence"] = outcome_evidence
            candidate["score_components"] = components
        # The row's own advertised runner: the exact value reroute matches.
        candidate["execution_runner"] = route_identity(
            {**item, "worker_id": worker_id, "effective_adapter_id": route_key[1]}
        )[0]
        # The router can only say `worker_unavailable`; it never saw why.
        # Carry the catalog's exact reason and its round-trip verdict onto the
        # candidate so an excluded route is actionable at the point a human or
        # a router reads the decision, instead of sending them back to the
        # catalog to find out what "unavailable" meant.
        if item:
            candidate["availability_reason"] = (
                str(item.get("availability_reason") or "") or eligibility
            )
            observation = item.get("route_observation")
            if isinstance(observation, Mapping):
                candidate["route_observation"] = dict(observation)
    selected_runner = ""
    if decision.get("selected_worker_id"):
        selected_runner = next(
            (
                str(candidate.get("execution_runner") or "")
                for candidate in decision.get("candidates") or []
                if not candidate.get("excluded")
                and candidate.get("worker_id") == decision.get("selected_worker_id")
                and candidate.get("adapter_id") == decision.get("selected_adapter_id")
                and candidate.get("model") == decision.get("selected_model")
            ),
            "",
        )
    decision["selected_execution_runner"] = selected_runner or None
    decision["launch_contract"] = (
        {
            "runner": selected_runner,
            "adapter_id": decision.get("selected_adapter_id"),
            "model": decision.get("selected_model"),
            "task_id": task.task_id,
            "identity_rule": "use_same_runner_for_task_create_and_agent_launch_task",
        }
        if selected_runner
        else None
    )
    decision["excluded_routes"] = excluded_routes
    decision["card_capability"] = {
        "task_id": task.task_id,
        "card_lookup": card_lookup,
        "blocker": adapter_capability.card_capability_blocker(card) if card is not None else "",
    }
    return decision


__all__ = ["AUDIT_RELATIVE_PATH", "CATALOG_RELATIVE_PATH", "DEFAULT_WORKERS", "SCHEMA_ID", "WorkforceCatalogError", "build_catalog", "catalog_path", "ensure_catalog", "execution_runner", "load_catalog", "rank_task", "upsert_worker", "validate_catalog"]
