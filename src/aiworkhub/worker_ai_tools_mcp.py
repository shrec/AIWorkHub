"""B833 dynamic, task-scoped worker MCP tool surface.

This module is a SEPARATE, minimal stdio MCP server -- distinct from the
coordinator's ``server.py`` (AIWorkHub MCP). It is what the parent launcher
(``process_launcher.py`` + ``worker_workspace.py``) injects into a claimed
worker's Claude/Codex/Copilot process so the model can make bounded, live
calls for Source Graph discovery, Session Manager current-state, AI Memory
search and KB lookups WITHOUT shelling out to ``AITools/*.py`` and WITHOUT any
access to task mutation, process launch, coordinator state, arbitrary shell,
or a caller-selected repository/path.

Hard invariants:
  * Every tool call is bound to an immutable ``task_id`` / ``runner`` /
    ``topic`` / ``request_id`` / ``repo`` supplied via environment variables
    at process start (``load_context_from_env``). No tool function accepts a
    caller-supplied repository path, database path, or task identity -- the
    worker-controlled arguments are limited to query/mode/budget/target
    (target itself is validated against the coordinator-declared allowlist
    when one was declared).
  * No task mutation, process launch, or coordinator tool is exposed here.
    Those live only in ``server.py`` / ``process_launcher.py`` and are never
    imported by this module.
  * Every call is recorded to a per-request, HMAC-authenticated, append-only
    audit ledger (``_append_audit``). ``verify_audit_ledger`` independently
    re-verifies every entry's HMAC using the same per-request secret before
    counting it -- a worker cannot fabricate a "live call" record merely by
    writing text that looks like one, because it cannot forge the HMAC
    without the secret, and any tampered line is dropped by the verifier
    rather than trusted.
  * No DISCOVERY tool ever shells out to a script or spawns a subprocess:
    Source Graph, Session Manager, AI Memory and KB are all queried in-process
    (direct ``sqlite3`` reads against the canonical registry-resolved database,
    or a direct call into ``aiworkhub.source_graph``), bounded and
    output-capped, mirroring the bounded-context pattern already used by
    ``project_context.py`` for the coordinator's own precomputed bundle.
    ``aiworkhub_worker_validation_run`` is the single, deliberate exception and
    it spawns exactly one thing: the card's OWN declared validation command,
    resolved by the coordinator's own resolver
    (``worker_workspace.resolve_worker_validation_argv``) and never a
    caller-supplied argv.  It runs shell-free, inside the sandbox this server is
    already confined by, so it executes nothing the worker's own Bash tool could
    not already execute at that moment -- no boundary moves.  Its purpose is
    purely to keep the megabytes that command prints OUT of the model's context
    (measured 2026-09-08: validation was 42.7% of all worker tool-result bytes,
    82.0 MB on the Codex lane alone, one pytest call returning 988,306 bytes),
    and it is advisory: the coordinator's post-exit ``run_validations`` remains
    the only acceptance evidence.  Its one caller-supplied form is the optional
    ``command`` of a Windows AppContainer worker, which has no shell
    (NF-2026-03061): one shell-free argv line with a trusted head, run through
    that same contained ``run_validations`` lane, never on this host, and
    reported as feedback that is never evidence.

Binding note (B834 authority repair): this module receives TWO separate,
immutable repository bindings, never one conflated path:

  * ``ENV_REPO`` / ``ctx.repo`` -- the isolated writable worktree
    (``workspace.path``). A full ``git worktree add --detach`` checkout, so
    every ``AITools/*.py`` script is present there, but its own SQLite index
    databases (``source_graph.db``, ``session.db``, ``ai_memory.db``) are
    gitignored/absent in a fresh worktree. Retained for identity/consistency
    checks; not used to source authoritative index data.
  * ``ENV_AUTHORITY_REPO`` / ``ctx.authority_repo`` -- the coordinator-owned
    host repository the worktree was created FROM. Every Source Graph,
    Session Manager, AI Memory and KB call in this module resolves its
    database path from that repository's own ``.aiworkhub`` canonical
    registry and reads it directly (in-process ``sqlite3``, read-only) --
    never by shelling out to ``AITools/*.py``. B878 removed the last
    subprocess-based lookups: ``AITools/ai_memory/ai_memory.py`` resolves its
    database relative to its own ``__file__`` with no path-override flag, so
    it could never be pointed at the canonical
    ``.aiworkhub/memory/memory.sqlite`` location once a repository has no
    adjacent ``AITools/ai_memory/ai_memory.db`` at all -- a canonical-only
    repository could never satisfy that script's hardcoded path, so it had to
    stop being invoked altogether, not just be pointed at a different file.

Authority-state discipline: before running any query, this module resolves
the target database path from the coordinator-owned
``.aiworkhub/config/storage.json`` registry (read from ``ctx.authority_repo``,
never from ``ctx.repo``) and requires the resolved file to actually exist and
be non-empty -- a missing or empty database is a hard, fail-closed violation,
never silently substituted with a fresh/empty one and never counted as a
successful live call. Resolution is canonical-only: a component's registry
entry must be marked ``authority.canonical_active`` true, or the lookup fails
closed -- there is no ``legacy_source`` fallback and no automatic legacy
discovery. The resolved ``authority_source`` (always ``"canonical"`` for a
successful lookup) and ``authority_state`` are recorded on both the tool
result and the audit entry so the ledger records real authority identity, not
just a bare ok/fail bit.
"""

from __future__ import annotations

import base64
import collections
import hashlib
import hmac
import json
import errno
import math
import os
import re
import secrets
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
from typing import Any, Literal, Mapping, NamedTuple, Sequence

try:
    # make_request_dir's owner is platform_io (NF-2026-02876): the minimal copied
    # worker package ships it, and this module imports no process_launcher*.
    from .platform_io import atomic_replace, chmod_fd, detach_inheritable_stdin, make_request_dir
except ImportError:  # minimal copied worker package / direct-script mode
    from platform_io import atomic_replace, chmod_fd, detach_inheritable_stdin, make_request_dir  # type: ignore[no-redef]

from .repository_state import RepositoryStateError
from . import output_spill_store
from . import quality_reviewer
from . import semantic_edit
from . import semantic_edit_applier
class _LazyLeanBodygrep:
    """NF-2026-03146: import ``source_graph_lean_bodygrep`` at first use, so importing this
    module still loads no Source Graph module (NF-2026-02050) and the minimal copied
    worker package stays importable."""

    def __getattr__(self, name: str) -> Any:
        from . import source_graph_lean_bodygrep as owner
        return getattr(owner, name)


lean_bodygrep = _LazyLeanBodygrep()
# The codex ``config.toml`` block below quotes with the package's single TOML
# basic-string owner rather than a copy of it.  ``runtime_adapters`` is a pure
# planner whose own package imports are ``platform_io`` and
# ``reasoning_policy``, so this edge cannot close a cycle (NF-2026-01022).
from .runtime_adapters import toml_basic_string, toml_string_array
from .sqlite_readonly import connect_readonly, fallback_mode

# Names the shape of the ``degraded`` / ``degraded_reason`` pair a worker read
# attaches when ``connect_readonly`` had to serve it from a fallback open.
_READONLY_DEGRADED_SCHEMA_ID = "aiworkhub.task_mcp.readonly_storage_degraded.v1"


SERVER_NAME = "aiworkhub_worker_ai_tools"

AUDIT_ENTRY_SCHEMA_ID = "aiworkhub.task_mcp.worker_mcp_audit_entry.v1"
AUDIT_LEDGER_VERIFICATION_SCHEMA_ID = "aiworkhub.task_mcp.worker_mcp_audit_verification.v1"
RUNTIME_SCHEMA_ID = "aiworkhub.task_mcp.worker_mcp_runtime.v1"
# NF-2026-02308: the refusals a reviewer's source_graph call gets when the
# candidate overlay cannot be read, and the modes that read candidate bytes.
CANDIDATE_OVERLAY_UNAVAILABLE_VIOLATIONS = frozenset({
    "candidate_overlay_unavailable",
    "quality_review_candidate_source_graph_unavailable",
})
CANDIDATE_READ_MODES = frozenset({"body", "file", "diff", "bodygrep"})

ENV_TASK_ID = "AIWORKHUB_WORKER_MCP_TASK_ID"
ENV_RUNNER = "AIWORKHUB_WORKER_MCP_RUNNER"
ENV_TOPIC = "AIWORKHUB_WORKER_MCP_TOPIC"
ENV_REQUEST_ID = "AIWORKHUB_WORKER_MCP_REQUEST_ID"
ENV_REPO = "AIWORKHUB_WORKER_MCP_REPO"
ENV_AUTHORITY_REPO = "AIWORKHUB_WORKER_MCP_AUTHORITY_REPO"
ENV_SOURCE_GRAPH_TARGETS = "AIWORKHUB_WORKER_MCP_SOURCE_GRAPH_TARGETS"
ENV_ALLOWED_WRITES = "AIWORKHUB_WORKER_MCP_ALLOWED_WRITES"
ENV_SESSION_TOPIC = "AIWORKHUB_WORKER_MCP_SESSION_TOPIC"
ENV_AUDIT_LEDGER_PATH = "AIWORKHUB_WORKER_MCP_AUDIT_LEDGER_PATH"
ENV_AUDIT_HMAC_KEY_PATH = "AIWORKHUB_WORKER_MCP_AUDIT_HMAC_KEY_PATH"
ENV_QUALITY_REVIEW_PACKET_PATH = "AIWORKHUB_WORKER_MCP_QUALITY_REVIEW_PACKET_PATH"
# Sealed exit-contract packet (see worker_workspace.seal_worker_contract_packet):
# the card's validation commands, required outputs and the launch baselines the
# finalizer will re-measure.  Advisory input only; never acceptance evidence.
ENV_CONTRACT_PACKET_PATH = "AIWORKHUB_WORKER_MCP_CONTRACT_PACKET_PATH"
ENV_REWORK_OVERLAY_PATH = "AIWORKHUB_REWORK_OVERLAY_PATH"
ENV_PROVIDER_CALL_ID = "AIWORKHUB_WORKER_MCP_PROVIDER_CALL_ID"
ENV_PROVENANCE = "AIWORKHUB_WORKER_MCP_PROVENANCE"
# Names the sandbox the worker itself is confined by when this server runs
# OUTSIDE it, bridged to the worker (NF-2026-00034: "windows_appcontainer").
ENV_CONTAINED_WORKER = "AIWORKHUB_WORKER_MCP_CONTAINED_WORKER"
# And that worker's adapter id, from which its own AppContainer SID is derived,
# so validation_run can hand a command to that container (NF-2026-01120).
ENV_CONTAINED_WORKER_ADAPTER = "AIWORKHUB_WORKER_MCP_CONTAINED_WORKER_ADAPTER"
# The interpreter's own import-path variable (never an AIWORKHUB_* identity
# binding) -- carries the portable ".../src" import root so `python -m
# aiworkhub.worker_ai_tools_mcp` resolves regardless of the launcher's cwd.
ENV_PYTHONPATH = "PYTHONPATH"

BOUND_ENV_VARS: tuple[str, ...] = (
    ENV_TASK_ID, ENV_RUNNER, ENV_TOPIC, ENV_REQUEST_ID, ENV_REPO, ENV_AUTHORITY_REPO,
    ENV_SOURCE_GRAPH_TARGETS, ENV_ALLOWED_WRITES, ENV_SESSION_TOPIC,
    ENV_AUDIT_LEDGER_PATH, ENV_AUDIT_HMAC_KEY_PATH,
    ENV_PROVIDER_CALL_ID, ENV_PROVENANCE,
)

# NF-2026-01010: the session binding project_context gives a blind card's
# worker (``project_context.blind``).  A server bound to it serves no AI Memory,
# KB or session text: each such tool refuses with BLIND_CARD_CONTEXT_REFUSED.
BLIND_CARD_SESSION_TOPIC = "aiworkhub.blind_card_context"
BLIND_CARD_CONTEXT_REFUSED = "blind_card_context_refused"

# Bounded identity: a provider_call_id must be a short, printable, non-empty
# string with no control/space characters. This mirrors route_identity.py's
# ``_MAX_PROVIDER_LEN = 32`` so native and text paths share one bound.
MAX_PROVIDER_CALL_ID_LEN = 32
PROVENANCE_VALUES: frozenset[str] = frozenset({
    "prefetch", "live", "cache", "continuation",
})

# ``\Z`` (not ``$``) and ``fullmatch`` together reject any trailing newline or
# whitespace so a spoofed identity like ``pci_ok\n`` can never reach the ledger.
_UID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,%d}\Z" % (MAX_PROVIDER_CALL_ID_LEN - 1))


def validate_provider_call_id(value: object) -> str:
    """Return a bounded, authenticated-shaped ``provider_call_id`` or fail closed.

    Accepts an existing provider identifier (``codex``/``claude``/``copilot``
    call ids, ``pci_...`` synthesized ids) as long as it is bounded and
    printable. Only a genuine ``str`` is accepted; scalar values (``int``,
    ``bool``, ``float``) fail closed so a spoofed numeric identity can never be
    coerced into the ledger. Rejects empty, oversized, malformed or
    whitespace-bearing values with a named error.
    """

    if value is None:
        raise WorkerToolError("worker_mcp_provider_call_id_missing")
    if type(value) is not str:
        raise WorkerToolError("worker_mcp_provider_call_id_malformed")
    text = value
    if not text:
        raise WorkerToolError("worker_mcp_provider_call_id_empty")
    if len(text) > MAX_PROVIDER_CALL_ID_LEN:
        raise WorkerToolError("worker_mcp_provider_call_id_oversized")
    if not _UID_RE.fullmatch(text):
        raise WorkerToolError("worker_mcp_provider_call_id_malformed")
    return text


def validate_provenance(value: object) -> str:
    """Return a bounded provenance label or fail closed.

    Only ``prefetch`` (injected/predictive observations), ``live`` (a genuine
    provider call) and ``cache`` (a replayed result) are accepted; empty or
    spoofed provenance is rejected with a named error. Provenance is auditable
    but never satisfies the live Source Graph gate by itself. Only a genuine
    ``str`` is accepted — scalar values (``int``, ``bool``, ``float``) and any
    object with a custom ``__str__`` fail closed so a spoofed value can never
    be coerced into the ledger, mirroring ``validate_provider_call_id``.
    """

    if value is None:
        raise WorkerToolError("worker_mcp_provenance_missing")
    if type(value) is not str:
        raise WorkerToolError("worker_mcp_provenance_invalid")
    if value not in PROVENANCE_VALUES:
        raise WorkerToolError("worker_mcp_provenance_invalid")
    return value

STORAGE_REGISTRY_RELATIVE_PATH = Path(".aiworkhub") / "config" / "storage.json"

SOURCE_GRAPH_MODES: tuple[str, ...] = (
    "focus", "slice", "context", "file", "function", "class", "body", "bodygrep",
    "impact", "trace", "deps", "bundle", "diff", "lines",
    "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership",
    "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity",
    "stats", "summarize", "pipeline",
    "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes",
    "looprisks", "deadmethods", "duplicates", "gaps",
)
SOURCE_GRAPH_ANALYTIC_MODES: frozenset[str] = frozenset({
    "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership",
    "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity",
    "stats", "summarize", "pipeline",
    "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes",
    "looprisks", "deadmethods", "duplicates", "gaps",
})
# ``target`` means two incompatible things across modes, and the wrapper used
# to encode that split in two places -- which term the engine searched, and
# which modes were re-filtered by a path prefix -- that could, and did, drift
# apart.  State the distinction ONCE here so the engine call and the post-
# retrieval filter are both driven from the same set.  For a SELECTOR mode
# ``target`` is an exact symbol selector (a bare name or a ``<file>.<symbol>``
# qualname, e.g. the qualnames ``focus.recommended_next_steps`` emits): it is
# resolved by the engine and its result is never re-filtered by a path prefix,
# because a file path never starts with a qualname and that filter would drop
# every resolved symbol.  For every other non-analytic mode ``target`` is a
# PATH SCOPE applied as a prefix filter over the returned payload.  Analytic
# modes are neither -- ``analytics_query`` consumes ``target``/``cursor`` inside
# the engine (see ``SOURCE_GRAPH_ANALYTIC_MODES`` above).
SOURCE_GRAPH_SELECTOR_MODES: frozenset[str] = frozenset({"slice", "body", "function"})
# The selector modes whose resolved symbol must additionally honour the file
# allowlist: an out-of-scope symbol is refused BY NAME, never emptied.  ``slice``
# returns its resolved dependency neighbourhood verbatim (behaviour unchanged),
# so it is derived out of the file re-check here rather than maintained as a
# separate hand-written list.
SOURCE_GRAPH_SYMBOL_SELECTOR_MODES: frozenset[str] = (
    SOURCE_GRAPH_SELECTOR_MODES - {"slice"}
)
# ``mode=diff`` (RM-2026-00071) is served by ``source_graph_diff`` over one
# registered worker worktree, never the index: its ledger rows carry this
# authority, and ``budget`` times the byte factor is the hunk page size, so the
# default budget 64 pages 8 KiB of hunk text and ``next_cursor`` resumes.
SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE = "worker_workspace"
SOURCE_GRAPH_DIFF_AUTHORITY_STATE = "worktree_diff"
SOURCE_GRAPH_DIFF_BYTES_PER_BUDGET = 128
SOURCE_GRAPH_DIFF_CURSOR_MAX_BYTES = 256
SOURCE_GRAPH_BUNDLE_TYPES: tuple[str, ...] = (
    "bugfix", "feature", "refactor", "audit", "optimize", "explore",
)
SourceGraphMode = Literal[
    "focus", "slice", "context", "file", "function", "class", "body", "bodygrep",
    "impact", "trace", "deps", "bundle", "diff", "lines",
    "tags", "hotspots", "coverage", "churn", "reviewqueue", "ownership",
    "testmap", "calls", "symbols", "bottlenecks", "auditmap", "complexity",
    "stats", "summarize", "pipeline",
    "todo", "leaks", "nullrisks", "rawptrs", "casts", "crashes",
    "looprisks", "deadmethods", "duplicates", "gaps",
]
SourceGraphBundleType = Literal["bugfix", "feature", "refactor", "audit", "optimize", "explore"]
WORKFLOW_STAGES: tuple[str, ...] = (
    "orientation", "implementation", "validation", "review", "rework", "unspecified",
)
WorkflowStage = Literal[
    "orientation", "implementation", "validation", "review", "rework", "unspecified",
]
MAX_QUERY_BYTES = 512
MAX_KEY_BYTES = 256
MIN_BUDGET = 8
MAX_BUDGET = 160
MIN_LIMIT = 1
MAX_LIMIT = 20
MAX_TOOL_OUTPUT_BYTES = 16 * 1024
SOURCE_GRAPH_ORIENTATION_OUTPUT_BYTES = 8 * 1024
SOURCE_GRAPH_ANALYSIS_OUTPUT_BYTES = 12 * 1024
MAX_RAW_TOOL_OUTPUT_BYTES = 512 * 1024
# Modes whose reply IS the exact bytes the caller asked for (a symbol body, a
# file preview).  Those bytes are never trimmed to the outer cap: they page
# through the signed continuation store below.  Every other mode is analytic
# and is fitted to the outer cap in ONE plain-JSON page by the structure-aware
# priority trimmer (``source_graph._fit_payload_bytes``), so a reader never
# has to base64-decode and concatenate pages to see the first match
# (source_graph-1).
SOURCE_GRAPH_EXACT_CONTENT_MODES: frozenset[str] = frozenset({
    "body", "function", "class", "file",
})
# Modes with a server-side, single-turn zero-hit cascade (source_graph-4/5).
SOURCE_GRAPH_FALLBACK_MODES: frozenset[str] = frozenset({"focus", "slice", "bodygrep"})
SOURCE_GRAPH_FALLBACK_REASON_PREFIX = "fallback:"
# Tools whose audit row is a validation command receipt: a Source Graph call
# right after one is inferred as ``validation`` when no stage was declared.
VALIDATION_RECEIPT_TOOLS: frozenset[str] = frozenset({
    "validation_command", "validation_receipt",
})
_FIT_MAX_PASSES = 8
# Telemetry embeds its own presented_bytes/pruned_bytes counters inside the
# envelope it measures, so inserting or updating them can shift the envelope's
# own serialized size (rare digit-width changes). Re-measure and update until
# the stored presented_bytes matches the actual returned bytes (fixpoint).
_TELEMETRY_FIXPOINT_PASSES = 4
# Signed outer-pagination continuation (NF-2026-00510).  When the exact
# canonical JSON bytes of a Source Graph response exceed a mode's outer output
# cap, the worker pages those bytes across a signed cursor instead of
# discarding the tail into a lossy preview.  Continuation state is process-local
# and bounded by TTL, entry count and retained bytes; every page (initial and
# continuation) appends an authenticated audit entry.
CONTINUATION_SCHEMA_ID = "aiworkhub.task_mcp.source_graph_continuation.v1"
SOURCE_GRAPH_CONTINUATION_TTL_SECONDS = 600.0
SOURCE_GRAPH_CONTINUATION_MAX_ENTRIES = 256
SOURCE_GRAPH_CONTINUATION_MAX_BYTES = 8 * 1024 * 1024
MAX_DECLARED_INPUT_PREVIEW_BYTES = 12 * 1024
MAX_DECLARED_INPUT_HASH_BYTES = 8 * 1024 * 1024
# NF-2026-01092: file mode on an exact target Source Graph cannot serve
# (not_found / not_yet_indexed / excluded_by_policy / outside the index but in a
# card read root) answers a bounded raw text window of that file.  A file above
# this many bytes is refused (``file_too_large``), never partially hashed.
UNINDEXED_RAW_WINDOW_REASON = "fallback:unindexed_raw_window"
MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES = MAX_DECLARED_INPUT_HASH_BYTES
MAX_QUALITY_REVIEW_PACKET_BYTES = 256 * 1024
# NF-2026-01029: a whole packet came back as one result, the host said it
# exceeded its inline limit and spilled it to a file, and because the evidence
# strings carry escaped newlines that file was a single ~26.6k-token line no
# paged read could walk. The packet is delivered one part at a time instead,
# each part's serialized result bounded by this cap -- well under the host's
# inline limit, so nothing is ever spilled.
QUALITY_REVIEW_PACKET_PART_BYTES = 48 * 1024
MAX_REWORK_OVERLAY_PACKET_BYTES = 12 * 1024 * 1024
MAX_REWORK_OVERLAY_FILES = 512
MAX_QUALITY_REVIEW_FINDINGS = 50
SQLITE_QUERY_TIMEOUT_SECONDS = 5
SESSION_SNIPPET_CHARS = 280
# A topic nobody wrote to for a day is history, not the state of current work.
SESSION_STALE_AFTER_SECONDS = 24 * 60 * 60
# A newest write further ahead than this is an unusable clock, not a fresh write.
SESSION_CLOCK_SKEW_SECONDS = 5 * 60
SESSION_REVIEW_DECISION_LIMIT = 10


class WorkerToolError(RuntimeError):
    """A bounded, fail-closed worker MCP tool failure."""


def _source_graph_output_cap(mode: SourceGraphMode) -> int:
    """Return the response-byte ceiling appropriate for one graph mode.

    ``focus`` and ``slice`` are the low-token orientation path advertised to
    managers and workers, so they receive the smallest envelope.  Execution
    flow, impact and validation-ownership modes retain a larger analysis
    budget, while content-rich and repository-wide modes keep the existing
    global ceiling.  For every mode outside
    ``SOURCE_GRAPH_EXACT_CONTENT_MODES`` the wrapper fits the payload to this
    cap in one plain-JSON page (``_fit_response_payload``); exact-content
    modes page their bytes through the signed continuation store instead.
    """

    if mode in {"focus", "slice"}:
        return SOURCE_GRAPH_ORIENTATION_OUTPUT_BYTES
    if mode in {
        "context", "impact", "trace", "deps", "coverage", "testmap",
        "calls", "symbols", "bottlenecks", "auditmap", "complexity",
    }:
        return SOURCE_GRAPH_ANALYSIS_OUTPUT_BYTES
    return MAX_TOOL_OUTPUT_BYTES


@dataclass(frozen=True, slots=True)
class WorkerToolContext:
    """Immutable per-request binding read once from the injected environment."""

    task_id: str
    runner: str
    topic: str
    request_id: str
    repo: Path
    authority_repo: Path
    source_graph_targets: tuple[str, ...]
    session_topic: str
    audit_ledger_path: Path | None
    audit_hmac_key_path: Path | None
    quality_review_packet_path: Path | None = None
    allowed_writes: tuple[str, ...] = ()
    rework_overlay_packet: dict[str, Any] | None = None
    rework_overlay_packet_path: Path | None = None
    contract_packet_path: Path | None = None
    provider_call_id: str = ""
    provenance: str = ""
    # Set when this server runs on the host for a worker confined elsewhere
    # (ENV_CONTAINED_WORKER, NF-2026-00034): nothing may be EXECUTED for it here.
    contained_worker: str = ""
    # That worker's adapter (ENV_CONTAINED_WORKER_ADAPTER), which names its own
    # container for validation_run (NF-2026-01120).
    contained_worker_adapter: str = ""
    # A caller-verified Source Graph binding (the manager's read-only review
    # candidate overlay).  Only trusted in-process callers can set it; it is
    # never derived from a packet path or tool argument.
    source_graph_binding_override: AuthorityBinding | None = None
    # Repository-wide Source Graph READ authority: set only by the manager seat
    # and the Source Graph self-check, never inferred from runner/task/topic.
    repository_read_authority: bool = False
    _supervisor_owned: bool = False
    # NF-2026-01010: bound from the reserved blind session topic only; every
    # AI Memory / KB / session tool then refuses (Source Graph stays live).
    blind_context: bool = False


def load_context_from_env(env: Any = None) -> WorkerToolContext:
    """Bind this server's tool calls to the coordinator-injected identity.

    Fails closed (raises ``WorkerToolError``) when any required identity
    variable is absent -- a worker MCP server must never fall back to a
    guessed or ambient repository/task identity. ``repo`` (isolated worktree)
    and ``authority_repo`` (coordinator-owned host repository) are two
    separate required bindings; neither has a fallback to the other.
    """

    source = env if env is not None else os.environ
    missing = [
        name for name in (ENV_TASK_ID, ENV_RUNNER, ENV_TOPIC, ENV_REPO, ENV_AUTHORITY_REPO)
        if not source.get(name)
    ]
    if missing:
        raise WorkerToolError(f"worker_mcp_context_missing:{','.join(missing)}")
    repo = Path(str(source[ENV_REPO])).resolve()
    if not repo.is_dir():
        raise WorkerToolError(f"worker_mcp_repo_not_directory:{repo}")
    authority_repo = Path(str(source[ENV_AUTHORITY_REPO])).resolve()
    if not authority_repo.is_dir():
        raise WorkerToolError(f"worker_mcp_authority_repo_not_directory:{authority_repo}")
    targets_raw = str(source.get(ENV_SOURCE_GRAPH_TARGETS) or "[]")
    try:
        targets_parsed = json.loads(targets_raw)
    except json.JSONDecodeError:
        targets_parsed = []
    targets = tuple(
        str(item) for item in targets_parsed if isinstance(item, str) and item.strip()
    ) if isinstance(targets_parsed, list) else ()
    allowed_raw = str(source.get(ENV_ALLOWED_WRITES) or "[]")
    try:
        allowed_parsed = json.loads(allowed_raw)
    except json.JSONDecodeError:
        allowed_parsed = []
    allowed_writes = tuple(
        str(item) for item in allowed_parsed if isinstance(item, str) and item.strip()
    ) if isinstance(allowed_parsed, list) else ()
    ledger_raw = source.get(ENV_AUDIT_LEDGER_PATH) or ""
    key_raw = source.get(ENV_AUDIT_HMAC_KEY_PATH) or ""
    review_packet_raw = source.get(ENV_QUALITY_REVIEW_PACKET_PATH) or ""
    contract_packet_raw = source.get(ENV_CONTRACT_PACKET_PATH) or ""
    rework_overlay_raw = source.get(ENV_REWORK_OVERLAY_PATH) or ""
    rework_packet: dict[str, Any] | None = None
    if rework_overlay_raw:
        overlay_path = Path(rework_overlay_raw).resolve()
        if overlay_path.is_symlink() or not overlay_path.is_file():
            raise WorkerToolError(f"worker_mcp_rework_overlay_path_not_file:{overlay_path}")
        if overlay_path.stat().st_size > MAX_REWORK_OVERLAY_PACKET_BYTES:
            raise WorkerToolError("worker_mcp_rework_overlay_packet_too_large")
        try:
            rework_packet = json.loads(overlay_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkerToolError("worker_mcp_rework_overlay_packet_unreadable") from exc
        if not isinstance(rework_packet, dict):
            raise WorkerToolError("worker_mcp_rework_overlay_packet_invalid")
        _verify_rework_overlay_packet(
            rework_packet,
            str(source[ENV_TASK_ID]),
            str(source.get(ENV_REQUEST_ID) or ""),
            str(source[ENV_RUNNER]),
            authority_repo,
        )
        materialize_rework_overlay_sealed_files(
            repo, rework_packet, allowed_writes=allowed_writes,
        )
    # NF389/r6: only an ABSENT key retains the backward-compatible empty
    # sentinel. A PRESENT key -- even an explicit empty string -- must route
    # through the fail-closed validators so an empty/spoofed identity can never
    # be silently coerced into the audit context.
    provider_call_id = ""
    if ENV_PROVIDER_CALL_ID in source:
        provider_call_id = validate_provider_call_id(source.get(ENV_PROVIDER_CALL_ID))
    provenance = ""
    if ENV_PROVENANCE in source:
        provenance = validate_provenance(source.get(ENV_PROVENANCE))
    return WorkerToolContext(
        task_id=str(source[ENV_TASK_ID]),
        runner=str(source[ENV_RUNNER]),
        topic=str(source[ENV_TOPIC]),
        request_id=str(source.get(ENV_REQUEST_ID) or ""),
        repo=repo,
        authority_repo=authority_repo,
        source_graph_targets=targets,
        allowed_writes=allowed_writes,
        session_topic=str(source.get(ENV_SESSION_TOPIC) or source[ENV_TOPIC]),
        blind_context=source.get(ENV_SESSION_TOPIC) == BLIND_CARD_SESSION_TOPIC,
        audit_ledger_path=Path(str(ledger_raw)) if ledger_raw else None,
        audit_hmac_key_path=Path(str(key_raw)) if key_raw else None,
        quality_review_packet_path=(
            Path(str(review_packet_raw)) if review_packet_raw else None
        ),
        rework_overlay_packet=rework_packet,
        rework_overlay_packet_path=(overlay_path if rework_overlay_raw else None),
        contract_packet_path=(
            Path(str(contract_packet_raw)) if contract_packet_raw else None
        ),
        provider_call_id=provider_call_id,
        provenance=provenance,
        contained_worker=str(source.get(ENV_CONTAINED_WORKER) or ""),
        contained_worker_adapter=str(source.get(ENV_CONTAINED_WORKER_ADAPTER) or ""),
    )


# ---------------------------------------------------------------------------
# Bounded, read-only, in-process SQLite queries (never a subprocess, never a
# fixed AITools script path -- see module docstring, B878)
# ---------------------------------------------------------------------------

_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_SQLITE_LIKE_ESCAPE_RE = re.compile(r"([%_\\\\])")


def _fts_query_tokens(raw: str) -> list[str]:
    """Distinct casefolded word tokens of a free-text query, in query order."""
    tokens: list[str] = []
    seen: set[str] = set()
    for token in _FTS_TOKEN_RE.findall(raw):
        folded = token.casefold()
        if folded not in seen:
            seen.add(folded)
            tokens.append(folded)
    return tokens


def _fts_match_expr(raw: str) -> str | None:
    """Convert free text into a literal, injection-safe FTS5 MATCH expression.

    Each Unicode word token is emitted as its own double-quoted phrase so
    punctuation (``-``, ``:``, ``(``, ``)``, ``"``, ``*``) already present in
    a topic/query string can never be parsed as FTS5 query grammar.  Tokens
    are joined with ``OR``: a space-joined list is FTS5's implicit AND of
    every word, which required all six words of a typical manager query to
    sit in one row of a 93-row store and returned zero on 34 of 38 real
    manager calls (startup-3).  Precision comes back through ranking:
    ``_rank_fts_rows`` orders the OR candidates by how many query tokens each
    row covers (an all-token match first), then by bm25.  Returns ``None``
    when the input has no searchable token.
    """
    tokens = _FTS_TOKEN_RE.findall(raw)
    if not tokens:
        return None
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _rank_fts_rows(
    rows: Sequence[sqlite3.Row], tokens: Sequence[str], *, fields: Sequence[str],
) -> list[sqlite3.Row]:
    """Order bm25-ranked OR candidates by query-token coverage, then bm25.

    ``rows`` arrive in bm25 order and the sort is stable, so rows covering the
    same number of tokens keep that order; a row holding every token (the old
    AND result) ranks first without a second MATCH.
    """

    def coverage(row: sqlite3.Row) -> int:
        keys = row.keys()
        text = " ".join(
            str(row[field] or "") for field in fields if field in keys
        ).casefold()
        return sum(1 for token in tokens if token in text)

    return sorted(rows, key=lambda row: -coverage(row))


def _context_store_stats(
    con: sqlite3.Connection, *, table: str, component: str,
) -> dict[str, Any]:
    """``store_rows``/``last_write_at`` so an empty store is visible at a glance.

    ``table`` and ``component`` are module constants, never caller input.
    """
    stats: dict[str, Any] = {"store_rows": 0, "last_write_at": None}
    try:
        if _table_exists(con, table):
            stats["store_rows"] = int(
                con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
        if _table_exists(con, "context_mutations"):
            row = con.execute(
                "SELECT MAX(created_at) FROM context_mutations WHERE component=?",
                (component,),
            ).fetchone()
            stats["last_write_at"] = str(row[0]) if row and row[0] else None
    except sqlite3.Error:
        pass
    return stats


def _sqlite_like_literal(raw: str) -> str:
    return _SQLITE_LIKE_ESCAPE_RE.sub(r"\\\1", raw)


def _open_readonly_db(path: Path, *, tool: str) -> sqlite3.Connection:
    try:
        con = connect_readonly(path, timeout=SQLITE_QUERY_TIMEOUT_SECONDS)
        con.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        raise WorkerToolError(f"tool_db_unopenable:{tool}:{exc}") from exc
    return con


def _readonly_degraded_fields(con: sqlite3.Connection) -> dict[str, Any]:
    """Typed degraded marker for a read served by a fallback open.

    NF-2026-01162: ``connect_readonly`` keeps a reader working when the
    canonical database's WAL sidecars are unwritable from this seat, by
    reopening it ``immutable=1``. That read is real, but it is not
    equivalent -- an immutable reader cannot see uncheckpointed WAL frames --
    so a response built on one says so and NAMES the fallback instead of
    passing for a normal read. ``degraded`` is always present so a consumer
    never has to infer it from a missing key.
    """

    fallback = fallback_mode(con)
    return {
        "degraded": fallback is not None,
        "degraded_reason": fallback,
        "degraded_schema_id": _READONLY_DEGRADED_SCHEMA_ID,
    }


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _bounded_text(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def fit_result_rows(
    payload: dict[str, Any], max_bytes: int, *, separators: tuple[str, str] | None = None,
) -> tuple[str, bool, int | None]:
    """Serialize ``payload`` within ``max_bytes`` by dropping trailing ``results`` rows.

    Returns ``(text, truncated, kept_rows)``; ``kept_rows`` is ``None`` when
    the payload has no ``results`` list. Rows are never cut: the byte cut
    applies only when a single remaining row alone exceeds the cap.
    """

    def dump(value: dict[str, Any]) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=separators)

    text = dump(payload)
    rows = payload.get("results")
    if not isinstance(rows, list):
        return (*_bounded_text(text, max_bytes), None)
    if len(text.encode("utf-8")) <= max_bytes:
        return text, False, len(rows)
    prior = payload.get("results_omitted")
    prior = prior if isinstance(prior, int) and not isinstance(prior, bool) else 0
    for keep in range(len(rows) - 1, 0, -1):
        candidate = {**payload, "results": rows[:keep], "results_omitted": prior + len(rows) - keep}
        if "count" in payload:
            candidate["count"] = keep
        text = dump(candidate)
        if len(text.encode("utf-8")) <= max_bytes:
            return text, True, keep
    return (*_bounded_text(text, max_bytes), min(len(rows), 1))


# Structural containers counted for payloads that carry no ``matches`` list.
# Projections of the primary rows (``related_tests``, ``todos``, the old
# ``hot_symbols``/``risks``) are deliberately absent: they are not hits.
_JSON_HIT_CONTAINER_KEYS: frozenset[str] = frozenset({
    "items", "results", "matches", "rows", "symbols", "files",
    "sections", "relevant_files", "candidate_files", "neighbors",
    "contexts", "entities", "edges", "call_edges",
    "cross_file_edges", "suspects",
})


def _is_fallback_payload(value: Any) -> bool:
    reason = value.get("retrieval_reason") if isinstance(value, dict) else None
    return isinstance(reason, str) and reason.startswith(
        SOURCE_GRAPH_FALLBACK_REASON_PREFIX
    )


def _json_hit_count(value: Any) -> int:
    """Count first-class hits: the ``matches`` rows when a payload has them.

    A payload with a ``matches`` list counts exactly those rows -- never the
    projections (``related_tests``, ``todos``, the old ``hot_symbols``) that
    let a reply whose matches were trimmed still report ``hit_count > 0``
    (source_graph-2).  A server-side fallback result (``retrieval_reason``
    ``fallback:<step>``) counts ZERO here so it can never satisfy the live
    Source Graph gate as a first-class hit; ``_json_fallback_hit_count``
    reports it separately.  Payloads without ``matches`` (analytics rows,
    contexts, stub fixtures) keep the structural container count.
    """
    if isinstance(value, dict):
        if _is_fallback_payload(value):
            return 0
        matches = value.get("matches")
        if isinstance(matches, list):
            return len(matches)
    return _json_container_hit_count(value)


def _json_fallback_hit_count(value: Any) -> int:
    """Rows a labelled fallback step returned; 0 for a first-class result."""
    if not _is_fallback_payload(value):
        return 0
    matches = value.get("matches")
    if isinstance(matches, list):
        return len(matches)
    return _json_container_hit_count(
        {key: item for key, item in value.items() if key != "retrieval_reason"}
    )


def _json_container_hit_count(value: Any) -> int:
    if isinstance(value, list):
        return len(value) + sum(_json_container_hit_count(item) for item in value)
    if isinstance(value, dict):
        total = 0
        saw_container = False
        for key, item in value.items():
            # Retrieval provenance is useful even on a zero-hit response, but
            # it is not itself graph evidence.  Counting restored query
            # tokens as hits would turn an honest scoped miss into a false
            # positive and could satisfy the live Source Graph gate.
            if key == "query_tokens":
                saw_container = True
                continue
            if key in _JSON_HIT_CONTAINER_KEYS:
                saw_container = True
                total += _json_container_hit_count(item)
            elif isinstance(item, (dict, list)):
                total += _json_container_hit_count(item)
        if total:
            return total
        return 0 if saw_container else (1 if value else 0)
    return 0


# Canonical bounded-preview helpers (NF-2026-00683).  ``project_context``
# imports this module, so it is the cycle-free owner; it reuses these names.
PREVIEW_PRIORITY_KEYS = (
    "ranked_symbols",
    "related_tests",
    "risks",
    "todos",
    "recommended_next_steps",
)
_PREVIEW_SEMANTIC_KEYS = (
    "name", "qualname", "file_path", "kind", "signature",
    "line_start", "line_end", "priority_score", "risk_reasons",
    "metrics_evidence", "confidence", "evidence_label",
)


def ordered_mapping_keys(value: dict[Any, Any]) -> list[Any]:
    ordered = [key for key in _PREVIEW_SEMANTIC_KEYS if key in value]
    ordered.extend(key for key in sorted(value, key=str) if key not in ordered)
    return ordered


def preview_value(value: Any, depth: int = 0) -> Any:
    if depth >= 3:
        if isinstance(value, list):
            return {"truncated": True, "original_items": len(value)}
        if isinstance(value, dict):
            return {"truncated": True, "original_keys": len(value)}
    if isinstance(value, str):
        return value if len(value) <= 768 else value[:768] + "…"
    if isinstance(value, list):
        return [preview_value(item, depth + 1) for item in value[:3]]
    if isinstance(value, dict):
        return {
            str(key): preview_value(value[key], depth + 1)
            for key in ordered_mapping_keys(value)[:10]
        }
    return value


def _canonical_json_output(
    name: str, text: str, *, max_bytes: int, repo: Path | str
) -> tuple[str, bool]:
    """Strip Source Graph's one bounded banner line, canonicalize the JSON.

    Over-cap text is spilled in full via ``output_spill_store`` BEFORE this
    builds its bounded preview (RM-2026-00044): the exact original stays
    retrievable and digest-verified from the wrapper's ``spill_locator``
    rather than being discarded the moment it is trimmed. A spill that is
    merely UNTRUSTWORTHY -- a digest collision or a tampered payload -- still
    raises ``OutputSpillError`` here rather than returning a preview-only
    reply. A spill root this seat simply cannot write is not that
    (NF-2026-01162): nothing is corrupt, so the wrapper carries
    ``spill_unavailable_reason`` and NO locator, keeping the bounded preview
    the caller can still use instead of failing the whole query.
    """

    start = text.find("{")
    if start < 0:
        raise WorkerToolError(f"tool_malformed_json:{name}:missing_object")
    prefix = text[:start].strip()
    if prefix and not prefix.startswith("[*] Language:"):
        raise WorkerToolError(f"tool_malformed_json:{name}:unexpected_prefix")
    try:
        payload = json.loads(text[start:])
    except json.JSONDecodeError as exc:
        raise WorkerToolError(f"tool_malformed_json:{name}:{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise WorkerToolError(f"tool_malformed_json:{name}:object_required")
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    encoded = canonical.encode("utf-8")
    if len(encoded) <= max_bytes:
        return canonical, False

    spilled = output_spill_store.try_spill_text(canonical, repo=repo)
    if isinstance(spilled, output_spill_store.SpillReceipt):
        spilled_bytes = spilled.original_bytes
        spill_fields: dict[str, Any] = {
            "spill_locator": spilled.locator,
            "spill_retrieval_hint": (
                "output_spill_store.retrieve_text(spill_locator, repo=<repository root>)"
            ),
        }
    else:
        spilled_bytes = 0
        spill_fields = {
            "spill_unavailable_reason": output_spill_store.SPILL_UNAVAILABLE,
            "spill_unavailable_detail": spilled.detail,
        }

    priority_keys = PREVIEW_PRIORITY_KEYS
    identity_keys = (
        "schema_id", "ok", "tool", "mode", "query", "target", "hit_count", "budget",
        "coverage", "cursor", "next_cursor",
    )

    wrapper: dict[str, Any] = {
        "schema_id": "aiworkhub.task_mcp.bounded_json_preview.v1",
        "truncated": True,
        "original_bytes": len(encoded),
        "original_sha256": hashlib.sha256(encoded).hexdigest(),
        "original_hit_count": _json_hit_count(payload),
        "preview_semantics": "structure_aware_priority_preserving",
        **spill_fields,
        "preview": {},
    }
    preview: dict[str, Any] = wrapper["preview"]
    ordered_keys = [key for key in (*identity_keys, *priority_keys) if key in payload]
    ordered_keys.extend(key for key in sorted(payload) if key not in ordered_keys)
    omitted = 0
    for key in ordered_keys:
        preview[key] = preview_value(payload[key])
        candidate = json.dumps(
            wrapper, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        if len(candidate.encode("utf-8")) <= max_bytes:
            continue
        preview.pop(key, None)
        omitted += 1
        if key in priority_keys:
            value = payload[key]
            preview[key] = {
                "truncated": True,
                "original_items": len(value) if isinstance(value, (list, dict)) else 1,
            }
            candidate = json.dumps(
                wrapper, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            if len(candidate.encode("utf-8")) > max_bytes:
                preview.pop(key, None)
    wrapper["omitted_key_count"] = omitted
    wrapper["priority_keys_present"] = [key for key in priority_keys if key in preview]

    def _serialize() -> str:
        return json.dumps(wrapper, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    bounded = _serialize()
    while len(bounded.encode("utf-8")) > max_bytes:
        removable = next(
            (key for key in reversed(list(preview)) if key not in priority_keys),
            None,
        )
        if removable is None:
            break
        preview.pop(removable, None)
        wrapper["omitted_key_count"] += 1
        bounded = _serialize()

    def _stabilize_telemetry() -> str:
        # ``telemetry`` is embedded in the wrapper it measures, so writing a
        # new presented_bytes value can itself shift the envelope's byte
        # count (rare digit-width changes). Re-measure/update to a fixpoint
        # so telemetry.presented_bytes always equals len(returned bytes).
        text = _serialize()
        for _ in range(_TELEMETRY_FIXPOINT_PASSES):
            telemetry = wrapper.get("telemetry")
            if telemetry is None:
                break
            actual_bytes = len(text.encode("utf-8"))
            if telemetry["presented_bytes"] == actual_bytes:
                break
            telemetry["presented_bytes"] = actual_bytes
            telemetry["pruned_bytes"] = len(encoded) - actual_bytes
            text = _serialize()
        return text

    wrapper["telemetry"] = output_spill_store.build_telemetry(
        original_bytes=len(encoded),
        presented_bytes=len(bounded.encode("utf-8")),
        spilled_bytes=spilled_bytes,
        pruned_bytes=len(encoded) - len(bounded.encode("utf-8")),
    )
    bounded = _stabilize_telemetry()
    while len(bounded.encode("utf-8")) > max_bytes:
        removable = next(
            (key for key in reversed(list(preview)) if key not in priority_keys),
            None,
        )
        if removable is None:
            wrapper.pop("telemetry", None)
            bounded = _serialize()
            break
        preview.pop(removable, None)
        wrapper["omitted_key_count"] += 1
        bounded = _stabilize_telemetry()

    return bounded, True


# ---------------------------------------------------------------------------
# Authority database resolution (coordinator-owned storage.json registry)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class AuthorityBinding:
    """A resolved, existence-checked, non-empty authority database path."""

    db_path: Path
    authority_source: str  # "legacy" | "canonical"
    authority_state: str   # raw storage.json authority.state, e.g. "shadow"
    authority_repo: Path | None = None
    target_request_id: str = ""
    target_task_id: str = ""
    packet_sha256: str = ""
    # NF-2026-01100: a reviewer binding's packet-verified ``(path, sha256)``
    # changed-path digests; ``()`` for every other binding.
    sealed_path_hashes: tuple[tuple[str, str], ...] = ()


_STORAGE_REGISTRY_CACHE: dict[str, dict[str, Any]] = {}
_SOURCE_GRAPH_DB_OVERRIDE_LOCK = threading.RLock()
_CANDIDATE_SOURCE_GRAPH_META_KEY = "candidate_packet_binding"


@contextmanager
def _with_source_graph_db(source_graph_module: Any, db_path: Path):
    """Context-locally bind Source Graph to one already-verified DB.

    The worker MCP server is one process per request, but FastMCP may dispatch
    concurrent calls.  ``database_path_override`` is a ``ContextVar``, so each
    caller's override is isolated from every other caller and restored in
    ``finally``.  Distinct overrides therefore never serialize on a shared
    lock.  This is required for a quality reviewer: its repository is the
    immutable combined candidate worktree while its ephemeral index lives in
    the private runtime directory, not in that read-only worktree.
    """

    override = getattr(source_graph_module, "database_path_override", None)
    if override is None:
        raise WorkerToolError("source_graph_context_override_unavailable")
    with override(db_path):
        yield


def _quality_review_candidate_root(repo: Path) -> Path:
    """Resolve the launched candidate worktree a review packet is SEALED from.

    NF-2026-00794: this root is only the seal source.  Verification itself runs
    against the request-scoped sealed snapshot of the packet's exact
    ``target.request_id`` (:func:`quality_reviewer.verify_review_packet_sealed_candidate`),
    so an old ``review_ready`` candidate still verifies after this live tree
    has moved on.  An unresolvable root fails closed with a named refusal.
    """

    try:
        root = Path(repo).resolve(strict=True)
    except (OSError, RuntimeError, TypeError) as exc:
        raise WorkerToolError("quality_review_candidate_root_unresolved") from exc
    if not root.is_dir():
        raise WorkerToolError("quality_review_candidate_root_unresolved")
    return root


def _verify_quality_review_packet_binding(
    packet_path: Path,
    repo: Path,
) -> tuple[str, str, str, Path, list[dict[str, str]]]:
    """Verify the packet digest, target identity and every changed-path byte.

    Returns ``(packet_sha256, target_request_id, target_task_id, db_path,
    changed_paths)`` where ``db_path`` is the packet-bound private overlay the
    reviewer Source Graph reads from and ``changed_paths`` is the verified
    ``[{"path": ..., "sha256": ...}]`` list.  The exact packet/candidate-byte
    verification lives in
    :func:`quality_reviewer.verify_review_packet_sealed_candidate` and is
    consumed here by both the prewarm (build) path and the runtime (query-only)
    path, so the two can never disagree about which bytes were authorized.
    """

    from . import quality_reviewer

    live_root = _quality_review_candidate_root(repo)
    try:
        verified = quality_reviewer.verify_review_packet_sealed_candidate(
            packet_path,
            live_root,
            max_packet_bytes=MAX_QUALITY_REVIEW_PACKET_BYTES,
        )
    except quality_reviewer.ReviewerEvidenceError as exc:
        raise WorkerToolError(str(exc)) from exc
    packet_sha256 = verified["packet_sha256"]
    target_request_id = verified["target_request_id"]
    target_task_id = verified["target_task_id"]
    changed_paths = verified["changed_paths"]
    runtime_dir = packet_path.parent.resolve()
    db_path = runtime_dir / f"candidate_source_graph_{packet_sha256[:16]}.sqlite"
    return (
        packet_sha256, target_request_id, target_task_id, db_path, changed_paths,
    )


def _candidate_db_marker_value(
    packet_sha256: str, target_request_id: str, target_task_id: str,
) -> str:
    """Serialize the packet-bound marker stored in the overlay ``meta`` table."""

    return json.dumps(
        {
            "packet_sha256": packet_sha256,
            "target_request_id": target_request_id,
            "target_task_id": target_task_id,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _read_candidate_db_marker(db_path: Path) -> dict[str, Any] | None:
    """Read the packet-bound marker; ``None`` when missing or unreadable."""

    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (_CANDIDATE_SOURCE_GRAPH_META_KEY,),
            ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    if row is None:
        return None
    try:
        payload = json.loads(str(row[0]))
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_candidate_db_marker(
    db_path: Path, packet_sha256: str, target_request_id: str, target_task_id: str,
) -> None:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (
                _CANDIDATE_SOURCE_GRAPH_META_KEY,
                _candidate_db_marker_value(
                    packet_sha256, target_request_id, target_task_id,
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()


_CANDIDATE_SOURCE_GRAPH_REQUIRED_TABLES = (
    "meta",
    "files",
    "entities",
    "edges",
    "entities_fts",
)


def _candidate_db_readiness_failure(
    db_path: Path,
    repo: Path,
    packet_sha256: str,
    target_request_id: str,
    target_task_id: str,
    changed_paths: Sequence[Mapping[str, str]],
) -> tuple[str, str] | None:
    """Return ``(path, reason)`` naming why the overlay is not ready, else None.

    Marker-only readiness is insufficient: a partial, stale or tampered DB with
    a correct marker must fail closed.  The database is opened read-only and
    must (1) contain the Source Graph schema and (2) for every packet path the
    partition builder admits -- decided by the ONE shared
    :func:`source_graph_partition.admitted_changed_path` -- contain the exact
    ``file_path`` and the packet ``sha256``, the same value the builder hands
    ``index_file`` as its expected hash, so both sides share one hash basis.
    Deleted and policy-skipped paths legitimately have no row, including
    partitions with zero rows. This runs both before ``os.replace`` and again
    on runtime binding, so publish and query always agree on the same bytes.
    ``reason`` is one of ``marker``, ``schema``, ``missing_row`` or
    ``hash_mismatch``; DB-level failures name the DB file as ``path``.
    """

    from . import source_graph as _source_graph_mod
    from . import source_graph_partition as _source_graph_partition

    db_name = db_path.name
    try:
        if not db_path.is_file() or db_path.stat().st_size <= 0:
            return db_name, "schema"
    except OSError:
        return db_name, "schema"
    marker = _read_candidate_db_marker(db_path)
    if marker is None:
        return db_name, "marker"
    if (
        str(marker.get("packet_sha256") or "") != packet_sha256
        or str(marker.get("target_request_id") or "") != target_request_id
        or str(marker.get("target_task_id") or "") != target_task_id
    ):
        return db_name, "marker"
    if not changed_paths:
        return db_name, "marker"
    try:
        policy = _source_graph_mod.load_ignore_policy(repo)
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            conn.execute("PRAGMA query_only=ON")
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                )
            }
            if not set(_CANDIDATE_SOURCE_GRAPH_REQUIRED_TABLES).issubset(tables):
                return db_name, "schema"
            for changed in changed_paths:
                relative = str(changed.get("path") or "")
                expected = str(changed.get("sha256") or "")
                if not relative:
                    return db_name, "missing_row"
                found = conn.execute(
                    "SELECT source_hash FROM files WHERE file_path=?",
                    (relative,),
                ).fetchone()
                if not expected:
                    # A sealed deletion (``sha256: None``): the builder removes
                    # it via ``remove_file``, so it needs NO row -- and a row or
                    # a file still present for it is a tampered/stale overlay.
                    if found is not None or (repo / relative).exists():
                        return relative, "hash_mismatch"
                    continue
                if not _source_graph_partition.admitted_changed_path(
                    repo, relative, policy,
                ):
                    continue
                if found is None:
                    return relative, "missing_row"
                if str(found[0]) != expected:
                    return relative, "hash_mismatch"
        finally:
            conn.close()
    except (OSError, sqlite3.Error, _source_graph_mod.SourceGraphError):
        return db_name, "schema"
    return None


def _candidate_db_is_ready(
    db_path: Path,
    repo: Path,
    packet_sha256: str,
    target_request_id: str,
    target_task_id: str,
    changed_paths: Sequence[Mapping[str, str]],
) -> bool:
    """True only when the overlay is schema-complete and exactly packet-bound."""

    return _candidate_db_readiness_failure(
        db_path, repo, packet_sha256, target_request_id, target_task_id,
        changed_paths,
    ) is None


def _candidate_source_graph_empty_error(failure: tuple[str, str]) -> WorkerToolError:
    """The prewarm refusal, keeping its prefix and naming path and reason."""

    path, reason = failure
    return WorkerToolError(
        f"quality_review_candidate_source_graph_empty:path={path}:reason={reason}"
    )


class _CandidatePrewarmFlight:
    """Single-flight guard for one packet-bound candidate overlay build.

    Distinct candidate DBs share no lock and build concurrently.  Concurrent
    callers for the same packet-bound ``db_path`` wait on this flight so the
    overlay is built, verified and atomically published exactly once.
    """

    __slots__ = ("_condition", "_done", "_result", "_error")

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._done = False
        self._result: dict[str, Any] | None = None
        self._error: BaseException | None = None

    def wait(self) -> None:
        with self._condition:
            while not self._done:
                self._condition.wait()
            if self._error is not None:
                raise self._error

    def publish(self, result: dict[str, Any]) -> None:
        with self._condition:
            self._result = result
            self._done = True
            self._condition.notify_all()

    def fail(self, exc: BaseException) -> None:
        with self._condition:
            self._error = exc
            self._done = True
            self._condition.notify_all()


_CANDIDATE_PREWARM_FLIGHTS: dict[Path, _CandidatePrewarmFlight] = {}
_CANDIDATE_PREWARM_FLIGHTS_LOCK = threading.Lock()


def _candidate_prewarm_flight(
    db_path: Path,
) -> tuple[_CandidatePrewarmFlight, bool]:
    """Return ``(flight, is_owner)`` for the overlay at ``db_path``."""
    with _CANDIDATE_PREWARM_FLIGHTS_LOCK:
        flight = _CANDIDATE_PREWARM_FLIGHTS.get(db_path)
        if flight is None:
            flight = _CandidatePrewarmFlight()
            _CANDIDATE_PREWARM_FLIGHTS[db_path] = flight
            return flight, True
        return flight, False


def _release_candidate_prewarm_flight(db_path: Path) -> None:
    with _CANDIDATE_PREWARM_FLIGHTS_LOCK:
        _CANDIDATE_PREWARM_FLIGHTS.pop(db_path, None)


def _candidate_prewarm_result(
    *,
    built: bool,
    db_path: Path,
    repo: Path,
    packet_sha256: str,
    target_request_id: str,
    target_task_id: str,
) -> dict[str, Any]:
    return {
        "ok": True,
        "built": built,
        "db_path": str(db_path),
        "authority_source": "candidate_overlay",
        "authority_state": "quality_review_readonly",
        "authority_repo": str(repo.resolve()),
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "packet_sha256": packet_sha256,
    }


def prewarm_quality_review_source_graph(
    packet_path: Path,
    *,
    repo: Path,
    authority_repo: Path,
) -> dict[str, Any]:
    """Prebuild and atomically publish the packet-bound reviewer candidate index.

    This is the only path that ever prepares a reviewer candidate Source
    Graph index, and it never calls ``build_index``: the launcher calls it
    after the review packet is materialized and before the reviewer provider
    is launched.  The candidate is NO LONGER a clone of the canonical
    database.  Instead :func:`source_graph_partition.build_partition` indexes
    this packet's ``changed_paths`` ALONE into a fresh partition and records the
    canonical base (opened read-only) so a later reviewer query composes the two
    without ever copying the base -- preparation cost now scales with the changed
    set, not repository size.  Reconciliation still runs through the same
    exact-file ``index_file``/``remove_file`` primitives.  This function always
    re-derives the canonical binding from ``authority_repo`` itself via
    :func:`verify_quality_review_prewarm_authority`, so a forged or stale
    binding can never be smuggled in by a caller.  Runtime reviewer Source
    Graph calls remain query-only and never invoke ``build_index`` either.
    The partition build is bound context-locally through
    ``source_graph.database_path_override`` (a ``ContextVar``), so distinct
    candidate DBs build concurrently without any process-global lock.  Only
    callers for the same packet-bound ``db_path`` single-flight, so the
    candidate is verified and published exactly once.
    """

    from . import source_graph as _source_graph_mod
    from . import source_graph_partition as _source_graph_partition

    canonical = verify_quality_review_prewarm_authority(authority_repo)

    packet_sha256, target_request_id, target_task_id, db_path, changed_paths = (
        _verify_quality_review_packet_binding(packet_path, repo)
    )
    if db_path.is_symlink():
        raise WorkerToolError("quality_review_candidate_source_graph_symlink")
    if _candidate_db_is_ready(
        db_path, repo, packet_sha256, target_request_id, target_task_id,
        changed_paths,
    ):
        return _candidate_prewarm_result(
            built=False,
            db_path=db_path,
            repo=repo,
            packet_sha256=packet_sha256,
            target_request_id=target_request_id,
            target_task_id=target_task_id,
        )

    flight, is_owner = _candidate_prewarm_flight(db_path)
    if not is_owner:
        flight.wait()
        failure = _candidate_db_readiness_failure(
            db_path, repo, packet_sha256, target_request_id, target_task_id,
            changed_paths,
        )
        if failure is not None:
            raise _candidate_source_graph_empty_error(failure)
        return _candidate_prewarm_result(
            built=False,
            db_path=db_path,
            repo=repo,
            packet_sha256=packet_sha256,
            target_request_id=target_request_id,
            target_task_id=target_task_id,
        )

    try:
        temporary = db_path.parent / f".{db_path.name}.{secrets.token_hex(8)}.tmp"
        try:
            # The full-index clone is gone. Instead of cloning the canonical
            # database and reconciling changed files back onto it -- cost
            # proportional to repository size -- build a PARTITION over this
            # packet's changed paths alone, and record the base (opened
            # read-only) so a later reviewer query composes the two without any
            # copy. Cost now scales with the changed set, not the base index.
            # ``build_partition`` reconciles each indexable path through the same
            # exact-file ``index_file``/``remove_file`` primitives as before. It
            # records a per-file Source Graph failure instead of raising
            # (NF-2026-01858); a reviewer DB is never published partial, so the
            # first failure surfaces as a ``SourceGraphError`` normalized by the
            # handler below. A path-safety violation keeps its WorkerToolError identity.
            try:
                report = _source_graph_partition.build_partition(
                    repo, changed_paths, temporary,
                    base_db_path=canonical.db_path,
                )
            except _source_graph_partition.PartitionError as exc:
                raise WorkerToolError(str(exc)) from exc
            if report.failed_files:
                first = report.failed_files[0]
                raise _source_graph_mod.SourceGraphError(
                    f"partition_index_failed:{first['path']}:{first['reason']}"
                )
            _write_candidate_db_marker(
                temporary, packet_sha256, target_request_id, target_task_id,
            )
            failure = _candidate_db_readiness_failure(
                temporary, repo, packet_sha256, target_request_id, target_task_id,
                changed_paths,
            )
            if failure is not None:
                raise _candidate_source_graph_empty_error(failure)
            # NF-2026-02385: a concurrent reviewer's pin prune may hold this
            # partition open for a moment (a Windows sharing violation); the
            # owner retries that transient within its budget, and only a
            # persistent failure surfaces with its measured reason.
            _source_graph_partition.publish_partition(temporary, db_path)
        finally:
            temporary.unlink(missing_ok=True)
        failure = _candidate_db_readiness_failure(
            db_path, repo, packet_sha256, target_request_id, target_task_id,
            changed_paths,
        )
        if failure is not None:
            raise _candidate_source_graph_empty_error(failure)
        result = _candidate_prewarm_result(
            built=True,
            db_path=db_path,
            repo=repo,
            packet_sha256=packet_sha256,
            target_request_id=target_request_id,
            target_task_id=target_task_id,
        )
        flight.publish(result)
        return result
    except WorkerToolError as exc:
        flight.fail(exc)
        raise
    except (_source_graph_mod.SourceGraphError, sqlite3.Error, OSError) as exc:
        # These are prewarm-owned Source Graph/candidate-DB contract and data
        # failures (partition build I/O, extraction, hash/schema mismatch) --
        # never a provider process launch anomaly.  Wrapping them in
        # WorkerToolError lets the launcher's existing WorkerToolError catch
        # classify them truthfully as
        # "quality_review_source_graph_prewarm_failed" instead of falling
        # through to the generic unexpected-launch-error path, and every
        # ``flight.wait()`` joiner observes this same normalized error.
        wrapped = WorkerToolError(
            "quality_review_candidate_source_graph_prewarm_error:"
            + type(exc).__name__ + ":" + str(exc)[:240]
        )
        flight.fail(wrapped)
        raise wrapped from exc
    except BaseException as exc:
        flight.fail(exc)
        raise
    finally:
        _release_candidate_prewarm_flight(db_path)


def _candidate_source_graph_binding(ctx: WorkerToolContext) -> AuthorityBinding | None:
    """Return the prebuilt packet-bound reviewer candidate index, query-only.

    Ordinary workers have no quality-review packet and return ``None``.  A
    reviewer re-verifies the packet digest, target identity and every
    changed-path byte against the immutable combined worktree, then reads the
    overlay the launcher prewarmed with
    :func:`prewarm_quality_review_source_graph`.  Missing, empty, mismatched or
    corrupt overlays fail closed here -- this function never builds an index,
    so a provider Source Graph call can never wedge on synchronous index
    construction.
    """

    path = ctx.quality_review_packet_path
    if path is None:
        return None
    packet_sha256, target_request_id, target_task_id, db_path, changed_paths = (
        _verify_quality_review_packet_binding(path, ctx.repo)
    )
    if db_path.is_symlink():
        raise WorkerToolError("quality_review_candidate_source_graph_symlink")
    if not _candidate_db_is_ready(
        db_path, ctx.repo, packet_sha256, target_request_id, target_task_id,
        changed_paths,
    ):
        raise WorkerToolError("quality_review_candidate_source_graph_unavailable")
    return AuthorityBinding(
        db_path=db_path,
        authority_source="candidate_overlay",
        authority_state="quality_review_readonly",
        authority_repo=ctx.repo.resolve(),
        target_request_id=target_request_id,
        target_task_id=target_task_id,
        packet_sha256=packet_sha256,
        sealed_path_hashes=tuple(
            (str(row.get("path") or ""), str(row.get("sha256") or ""))
            for row in changed_paths
            if row.get("path") and row.get("sha256")
        ),
    )


def _load_storage_registry(authority_repo: Path) -> dict[str, Any]:
    cache_key = str(authority_repo)
    cached = _STORAGE_REGISTRY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    path = authority_repo / STORAGE_REGISTRY_RELATIVE_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    _STORAGE_REGISTRY_CACHE[cache_key] = payload
    return payload


def _storage_registry_entry(authority_repo: Path, component: str, db_id: str) -> dict[str, Any] | None:
    registry = _load_storage_registry(authority_repo)
    for entry in registry.get("databases") or []:
        if isinstance(entry, dict) and entry.get("component") == component and entry.get("id") == db_id:
            return entry
    return None


def _resolve_authority_db(ctx: WorkerToolContext, *, component: str, db_id: str) -> AuthorityBinding:
    """Resolve a component's authoritative, canonical-only database path.

    Reads ONLY ``ctx.authority_repo`` (never ``ctx.repo``, the isolated
    worktree). Always resolves the registry's own ``canonical_durable_path``
    rooted under ``<authority_repo>/.aiworkhub`` -- there is no
    ``legacy_source`` fallback and no automatic legacy discovery. Fails
    closed (raises ``WorkerToolError``) when the registry entry is missing,
    is not marked ``authority.canonical_active``, or the resolved canonical
    database file does not exist or is empty -- this is what stops the
    isolated worktree's (or any other) missing/empty database, or a
    not-yet-cutover registry entry, from ever being mistaken for a
    successful authoritative lookup.
    """

    entry = _storage_registry_entry(ctx.authority_repo, component, db_id)
    if entry is None:
        raise WorkerToolError(f"authority_registry_entry_missing:{component}.{db_id}")
    authority = entry.get("authority") or {}
    state = str(authority.get("state") or "unknown")
    if not authority.get("canonical_active"):
        raise WorkerToolError(f"authority_component_not_canonical_active:{component}.{db_id}:{state}")
    registry = _load_storage_registry(ctx.authority_repo)
    durable_root = str(registry.get("durable_root") or ".aiworkhub")
    rel = entry.get("canonical_durable_path")
    base = ctx.authority_repo / durable_root
    if not rel:
        raise WorkerToolError(f"authority_db_path_undeclared:{component}.{db_id}:canonical")
    db_path = (base / str(rel)).resolve()
    if not db_path.is_relative_to(ctx.authority_repo.resolve()):
        raise WorkerToolError(f"authority_db_path_escapes_repo:{component}.{db_id}")
    if not db_path.is_file() or db_path.stat().st_size <= 0:
        raise WorkerToolError(f"authority_db_absent_or_empty:{component}.{db_id}:canonical:{state}")
    return AuthorityBinding(db_path=db_path, authority_source="canonical", authority_state=state)


def _canonical_source_graph_binding_for_repo(authority_repo: Path) -> AuthorityBinding:
    """Resolve and verify the repository's sole canonical Source Graph database.

    Unlike :func:`_resolve_authority_db`, Source Graph is never read through a
    legacy/canonical toggle (task B849 made ``aiworkhub.source_graph`` the
    sole implementation and storage authority for this component), so once
    the registry entry is verified ``canonical_active`` in state
    ``canonical_active`` the resolved database is, by architecture, always
    the sole authority.  This still fails closed on every other forgery or
    corruption vector: an unresolved repository identity, a missing registry
    entry, any state other than a verified canonical cutover (rejecting
    shadow/rolled-back/forged entries), a resolved path that escapes
    ``authority_repo`` or is symlinked, a missing/empty/unreadable file, a
    schema-incomplete database, or a database another build revision wrote.
    An earlier revision of this runtime's series with its whole schema is
    served while its rebuild, asked for here, is due (NF-2026-03232).
    """

    from . import source_graph as _source_graph_mod
    from . import storage_registry as _storage_registry_mod

    resolved_repo = Path(authority_repo).resolve()
    try:
        registry = _storage_registry_mod.load_storage_registry(resolved_repo)
    except (RepositoryStateError, _storage_registry_mod.StorageRegistryError) as exc:
        raise WorkerToolError(
            f"authority_registry_unresolved:source_graph.source_graph:{exc}"
        ) from exc
    db = registry.databases.get("source_graph")
    if db is None:
        raise WorkerToolError("authority_registry_entry_missing:source_graph.source_graph")
    if not db.canonical_active or db.authority_state != "canonical_active":
        raise WorkerToolError(
            "authority_component_not_canonical_active:"
            f"source_graph.source_graph:{db.authority_state}"
        )
    try:
        db_path = _storage_registry_mod.resolve_database_path(registry, "source_graph")
    except _storage_registry_mod.StorageRegistryError as exc:
        raise WorkerToolError(
            f"authority_registry_unresolved:source_graph.source_graph:{exc}"
        ) from exc
    if not db_path.is_relative_to(resolved_repo):
        raise WorkerToolError("authority_db_path_escapes_repo:source_graph.source_graph")
    if db_path.is_symlink():
        raise WorkerToolError("authority_source_graph_db_symlink")
    try:
        if not db_path.is_file() or db_path.stat().st_size <= 0:
            raise WorkerToolError(
                "authority_db_absent_or_empty:source_graph.source_graph:canonical"
            )
    except OSError as exc:
        raise WorkerToolError(f"authority_source_graph_db_unreadable:{exc}") from exc
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    except (OSError, sqlite3.Error) as exc:
        raise WorkerToolError(f"authority_source_graph_db_unreadable:{exc}") from exc
    try:
        conn.execute("PRAGMA query_only=ON")
        try:
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                )
            }
        except sqlite3.Error as exc:
            raise WorkerToolError(f"authority_source_graph_db_unreadable:{exc}") from exc
    finally:
        conn.close()
    if not set(_CANDIDATE_SOURCE_GRAPH_REQUIRED_TABLES).issubset(tables):
        raise WorkerToolError("authority_source_graph_db_schema_incomplete")
    identity = _source_graph_index_identity(
        db_path, default_revision=_source_graph_mod.BUILD_REVISION
    )
    if not identity["finished_at"]:
        raise WorkerToolError("authority_source_graph_db_generation_unrecorded")
    recorded = identity["build_revision"]
    if not _source_graph_mod.revision_is_current(recorded):
        # The rebuild is asked for once per process and revision, not per read.
        _source_graph_mod.notify_stale_read(resolved_repo, "", "old_revision", recorded)
        if not _source_graph_mod.revision_is_readable(recorded, db_path):
            raise WorkerToolError(
                f"authority_source_graph_db_wrong_revision:{recorded} "
                f"needs {_source_graph_mod.BUILD_REVISION}; "
                "call aiworkhub_source_graph_refresh_now"
            )
    return AuthorityBinding(
        db_path=db_path,
        authority_source="canonical",
        authority_state="sole_authority",
        authority_repo=resolved_repo,
    )


def _canonical_source_graph_binding(ctx: WorkerToolContext) -> AuthorityBinding:
    """Resolve the repository's canonical Source Graph database."""

    return _canonical_source_graph_binding_for_repo(ctx.authority_repo)


def verify_quality_review_prewarm_authority(authority_repo: Path) -> AuthorityBinding:
    """Fail-closed canonical Source Graph authority binding for reviewer prewarm.

    The launcher calls this before reviewer prewarm and before reviewer
    runtime/provider registration, so a launch fails closed on a
    noncanonical, mismatched, missing, symlinked, unreadable, empty,
    schema-incomplete, or wrong-revision generation before either side
    effect ever runs.  ``prewarm_quality_review_source_graph`` always
    re-derives this same binding from ``authority_repo`` itself rather than
    trusting a caller-supplied value, so a forged or stale binding can never
    bypass these checks.
    """

    return _canonical_source_graph_binding_for_repo(authority_repo)


_REWORK_OVERLAY_SNAPSHOT_META_KEY = "rework_overlay_snapshot"


def _rework_overlay_snapshot_digest(db_path: Path) -> str | None:
    """Return the overlay snapshot digest recorded in a rework partition.

    ``None`` when the marker is absent or the database is unreadable; the caller
    treats that as not-ready and rebuilds the packet-scoped partition.  The
    digest fingerprints the workspace bytes the partition was last built from,
    so a later worker edit of a retained path no longer matches and forces a
    rebuild -- without ever reading or copying the base.
    """

    try:
        conn = sqlite3.connect(
            f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True
        )
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?",
                (_REWORK_OVERLAY_SNAPSHOT_META_KEY,),
            ).fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None
    return str(row[0]) if row is not None else None


def _write_rework_overlay_snapshot_digest(
    db_path: Path, snapshot_digest: str
) -> None:
    """Persist the overlay snapshot digest in the rework partition ``meta``.

    ``build_partition`` always creates the ``meta`` table (and writes the
    composed-view marker into it), so this only adds the overlay's own
    change-detection key beside it.
    """

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_REWORK_OVERLAY_SNAPSHOT_META_KEY, snapshot_digest),
        )
        conn.commit()
    finally:
        conn.close()


def _rework_source_graph_binding(ctx: WorkerToolContext) -> AuthorityBinding | None:
    """Return a request-local graph with retained predecessor paths overlaid.

    The durable canonical graph remains the sole authority and is NEVER copied.
    This request-scoped view is a PARTITION over the packet's retained paths
    alone, composed against the canonical base opened read-only -- the same
    primitive the reviewer prewarm uses
    (:func:`source_graph_partition.build_partition`).  Preparation cost scales
    with the packet, not with repository size, because the base index is never
    read, copied, or opened here.  The overlay stays keyed on the packet
    ``canonical_digest``.  A later worker edit of a retained path changes the
    observed workspace snapshot, so the packet-scoped partition is rebuilt on
    the next query and the worker never falls back to stale canonical bytes --
    still without copying the base.
    """

    packet = ctx.rework_overlay_packet
    packet_path = ctx.rework_overlay_packet_path
    if packet is None:
        return None
    if packet_path is None:
        raise WorkerToolError("rework_overlay_packet_path_missing")

    from . import source_graph_partition as _source_graph_partition

    canonical = _canonical_source_graph_binding(ctx)
    runtime_dir = packet_path.parent.resolve()
    if packet_path.resolve().parent != runtime_dir:
        raise WorkerToolError("rework_overlay_runtime_invalid")
    packet_digest = str(packet.get("canonical_digest") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", packet_digest):
        raise WorkerToolError("rework_overlay_digest_invalid")
    db_path = runtime_dir / f"rework_source_graph_{packet_digest[:16]}.sqlite"

    # Resolve the packet's retained paths against the isolated workspace ONCE,
    # deriving both the partition's ``changed_paths`` input and the binding
    # snapshot.  The path-safety and symlink refusals keep their original
    # ``rework_overlay_*`` identities and fire before any build side effect;
    # ``build_partition`` re-checks the same invariants against the base's
    # admission policy.  ``changed_paths`` is the packet-shaped
    # ``[{"path", "sha256"}]`` list the partition consumes -- the rework packet
    # carries extra ``content_base64`` used by the separate in-memory overlay,
    # which the partition simply ignores, so no shape is loosened at the seam.
    repo_root = ctx.repo.resolve()
    changed_paths: list[dict[str, str]] = []
    snapshot_rows: list[dict[str, Any]] = []
    for entry in packet["files"]:
        relative = str(entry["path"])
        raw = ctx.repo / relative
        candidate = raw.resolve(strict=False)
        if not candidate.is_relative_to(repo_root):
            raise WorkerToolError(
                f"rework_overlay_path_escapes_workspace:{relative}"
            )
        # ``resolve`` canonicalizes the final component, so a symlink must be
        # tested on the UNRESOLVED path (as the partition primitive does on its
        # own candidates); a post-resolve ``is_symlink`` can never fire.
        if raw.is_symlink():
            raise WorkerToolError(f"rework_overlay_path_symlink:{relative}")
        expected_hash = str(entry.get("sha256") or "")
        sealed = None
        if entry.get("deleted") is not True:
            sealed = _sealed_rework_overlay_bytes(entry, relative)
        if sealed is not None and not candidate.exists():
            materialize_rework_overlay_sealed_files(
                ctx.repo, {"files": [entry]}, allowed_writes=ctx.allowed_writes,
            )
            candidate = raw.resolve(strict=False)
        if candidate.is_file():
            observed_hash = hashlib.sha256(candidate.read_bytes()).hexdigest()
            admission = _admit_rework_overlay_observation(
                relative=relative,
                expected_hash=expected_hash,
                observed_hash=observed_hash,
                has_sealed=sealed is not None,
                allowed_writes=ctx.allowed_writes,
            )
            if admission == "authorized_overlay":
                changed_paths.append({"path": relative, "sha256": observed_hash})
                snapshot_rows.append({
                    "path": relative,
                    "sha256": expected_hash,
                    "observed_sha256": observed_hash,
                })
            else:
                sealed_hash = expected_hash or observed_hash
                changed_paths.append({"path": relative, "sha256": sealed_hash})
                snapshot_rows.append({"path": relative, "sha256": sealed_hash})
        elif candidate.exists():
            raise WorkerToolError(f"rework_overlay_path_not_file:{relative}")
        elif expected_hash:
            changed_paths.append({"path": relative, "sha256": expected_hash})
            snapshot_rows.append({"path": relative, "sha256": expected_hash})
        else:
            changed_paths.append({"path": relative, "sha256": ""})
            snapshot_rows.append({"path": relative, "deleted": True})

    snapshot_digest = hashlib.sha256(
        json.dumps(
            {"packet": packet_digest, "files": snapshot_rows},
            ensure_ascii=True,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    with _SOURCE_GRAPH_DB_OVERRIDE_LOCK:
        if db_path.is_symlink():
            raise WorkerToolError("rework_overlay_source_graph_symlink")
        # Readiness stays "the overlay DB exists and is non-empty"; an edited
        # workspace snapshot (a later worker edit of a retained path) is treated
        # as not-ready so the packet-scoped partition is rebuilt -- never the
        # base.  ``build_partition`` writes the composed-view marker itself, so
        # a later read-only open composes the two indexes without any copy.
        ready = (
            db_path.is_file()
            and db_path.stat().st_size > 0
            and _rework_overlay_snapshot_digest(db_path) == snapshot_digest
        )
        if not ready:
            temporary = runtime_dir / f".{db_path.name}.{secrets.token_hex(8)}.tmp"
            try:
                try:
                    _source_graph_partition.build_partition(
                        ctx.repo,
                        changed_paths,
                        temporary,
                        base_db_path=canonical.db_path,
                    )
                except _source_graph_partition.PartitionError as exc:
                    raise WorkerToolError(str(exc)) from exc
                _write_rework_overlay_snapshot_digest(temporary, snapshot_digest)
                atomic_replace(temporary, db_path)
            finally:
                temporary.unlink(missing_ok=True)

    return AuthorityBinding(
        db_path=db_path,
        authority_source="rework_overlay",
        authority_state="request_scoped_predecessor",
        authority_repo=ctx.repo,
        target_request_id=str(packet.get("predecessor_request_id") or ""),
        target_task_id=str(packet.get("predecessor_task_id") or ""),
        packet_sha256=snapshot_digest,
    )


def _resolve_source_graph_db(ctx: WorkerToolContext) -> AuthorityBinding:
    """Resolve canonical Source Graph or a request-scoped verified overlay.

    Unlike the other components resolved by ``_resolve_authority_db``, Source
    Graph is never read from a legacy/canonical toggle: task B849 made
    ``aiworkhub.source_graph`` the sole implementation and storage authority,
    so this always resolves through ``aiworkhub.storage_registry`` to
    ``<authority_repo>/.aiworkhub/source_graph/source_graph.sqlite`` and never
    falls back to ``AITools/source_graph.db``.
    """

    if ctx.source_graph_binding_override is not None:
        return ctx.source_graph_binding_override
    candidate = _candidate_source_graph_binding(ctx)
    if candidate is not None:
        return candidate
    rework = _rework_source_graph_binding(ctx)
    if rework is not None:
        return rework
    return _canonical_source_graph_binding(ctx)


def _source_graph_index_identity(db_path: Path, *, default_revision: str) -> dict[str, str]:
    """Return bounded canonical index identity without exposing its path.

    Full refreshes advance ``last_build`` while successful exact-file
    mutations advance ``single_file_last_mutation``.  Older runtimes used
    ``single_file_last_index`` for the latter, so retain it as a read-only
    compatibility source.  The newest valid timestamp is the repository-local
    cache-generation boundary.  Missing or malformed rows remain a truthful
    empty timestamp rather than turning a supported query into a false failure.
    """

    identity = {"build_revision": default_revision[:96], "finished_at": ""}
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT key, value FROM meta WHERE key IN "
                "('last_build', 'single_file_last_mutation', 'single_file_last_index')"
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return identity
    for _key, value in rows:
        if not isinstance(value, str):
            continue
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        finished_at = str(payload.get("finished_at") or "")[:64]
        if not finished_at or finished_at <= identity["finished_at"]:
            continue
        identity = {
            "build_revision": str(
                payload.get("build_revision") or default_revision
            )[:96],
            "finished_at": finished_at,
        }
    return identity


def _source_graph_evidence_counts(value: Any) -> dict[str, int]:
    """Count unique bounded evidence identities returned by one query.

    The result is deliberately structural: it counts only rows that expose a
    stable file/symbol or call-edge identity.  Generic nested lists are not
    guessed into entities, and duplicate projections of the same row count
    once.
    """

    entities: set[tuple[str, str, str, int]] = set()
    edges: set[tuple[str, str, str, str, int]] = set()
    files: set[str] = set()

    def safe_line(raw: Any) -> int:
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError):
            return 0

    def visit(item: Any) -> None:
        if isinstance(item, list):
            for child in item:
                visit(child)
            return
        if not isinstance(item, dict):
            return
        file_path = str(item.get("file_path") or "")[:512]
        if file_path:
            files.add(file_path)
        src = str(item.get("src_qualname") or item.get("src") or "")[:512]
        dst = str(
            item.get("dst_qualname") or item.get("dst_name") or item.get("dst") or ""
        )[:512]
        if src and dst:
            edges.add((
                file_path,
                str(item.get("kind") or "")[:64],
                src,
                dst,
                safe_line(item.get("line")),
            ))
        else:
            qualname = str(item.get("qualname") or "")[:512]
            if file_path and qualname:
                entities.add((
                    file_path,
                    str(item.get("kind") or "")[:64],
                    qualname,
                    safe_line(item.get("line_start") or item.get("line")),
                ))
        for child in item.values():
            if isinstance(child, (dict, list)):
                visit(child)

    visit(value)
    return {
        "entity_rows": len(entities),
        "edge_rows": len(edges),
        "file_rows": len(files),
    }


# ---------------------------------------------------------------------------
# Per-request HMAC-authenticated audit ledger
# ---------------------------------------------------------------------------

def _append_line_0600(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        # The worker sandbox deliberately blocks metadata-changing syscalls
        # (including fchmod) after launch.  The coordinator pre-creates this
        # request-private ledger as 0600 before entering the sandbox, so an
        # EPERM/EACCES here is safe only when fstat proves that the invariant
        # already holds.  Previously the denied fchmod aborted before write;
        # _append_audit swallowed that OSError and every genuine MCP call left
        # an empty ledger.
        try:
            chmod_fd(fd, 0o600)
        except OSError as exc:
            mode = os.fstat(fd).st_mode & 0o777
            if exc.errno not in {errno.EPERM, errno.EACCES} or mode != 0o600:
                raise
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


def _touch_0600(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        chmod_fd(fd, 0o600)
    finally:
        os.close(fd)


def _hmac_entry(entry: dict[str, Any], key: bytes) -> str:
    canonical = json.dumps(entry, ensure_ascii=False, sort_keys=True)
    return hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


# Process-local order of what this server already served per (task, request):
# the facts the workflow-stage inference reads (worker_prompt-5).  Kept even
# when no ledger is bound (manager contexts) and bounded so a long-lived
# server cannot grow it.
_TOOL_CALL_STATE: dict[tuple[str, str], dict[str, Any]] = {}
_TOOL_CALL_STATE_LOCK = threading.Lock()
_MAX_TOOL_CALL_STATE_ENTRIES = 256


def _record_tool_call(ctx: WorkerToolContext, tool: str, ok: bool) -> None:
    key = (str(ctx.task_id), str(ctx.request_id))
    with _TOOL_CALL_STATE_LOCK:
        state = _TOOL_CALL_STATE.pop(key, None) or {
            "calls": 0, "prepares": 0, "applies": 0, "last_tool": "",
        }
        state["calls"] += 1
        if ok and tool == "semantic_edit_prepare":
            state["prepares"] += 1
        if ok and tool == "semantic_edit_apply":
            state["applies"] += 1
        state["last_tool"] = tool
        _TOOL_CALL_STATE[key] = state
        while len(_TOOL_CALL_STATE) > _MAX_TOOL_CALL_STATE_ENTRIES:
            _TOOL_CALL_STATE.pop(next(iter(_TOOL_CALL_STATE)))


def _tool_call_state(ctx: WorkerToolContext) -> dict[str, Any]:
    with _TOOL_CALL_STATE_LOCK:
        state = _TOOL_CALL_STATE.get((str(ctx.task_id), str(ctx.request_id)))
        if state is None:
            return {"calls": 0, "prepares": 0, "applies": 0, "last_tool": ""}
        return dict(state)


def _is_manager_context(ctx: WorkerToolContext) -> bool:
    return (
        str(ctx.task_id).startswith("manager:")
        or str(ctx.runner).endswith("_manager")
    )


def _manager_thread_identity(ctx: WorkerToolContext) -> tuple[str, str] | None:
    """``(provider, session_id)`` of a manager-bound context, else ``None``."""
    if not _is_manager_context(ctx):
        return None
    runner = str(ctx.runner)
    provider = runner[: -len("_manager")] if runner.endswith("_manager") else runner
    session_id = str(ctx.request_id or "").strip()
    if not session_id and str(ctx.task_id).startswith("manager:"):
        session_id = str(ctx.task_id)[len("manager:"):]
    if not provider or not session_id:
        return None
    return provider, session_id


def _infer_workflow_stage(ctx: WorkerToolContext) -> str:
    """Derive the stage the server can already see (worker_prompt-5).

    Rework attempt (overlay packet bound) -> ``rework``; reviewer role or a
    manager context -> ``review``; previous call a validation receipt ->
    ``validation``; after the first semantic-edit apply -> ``implementation``;
    otherwise ``orientation``.  A declared stage always overrides this.
    """
    if ctx.rework_overlay_packet is not None:
        return "rework"
    if ctx.quality_review_packet_path is not None or _is_manager_context(ctx):
        return "review"
    state = _tool_call_state(ctx)
    if str(state.get("last_tool") or "") in VALIDATION_RECEIPT_TOOLS:
        return "validation"
    if int(state.get("applies") or 0) > 0:
        return "implementation"
    return "orientation"


def _infer_ledger_row_stage(
    *, authority_source: str, runner: str, apply_seen: bool, review_seen: bool,
) -> str:
    """The same inference over an authenticated ledger row's own facts."""
    if authority_source == "rework_overlay":
        return "rework"
    if review_seen or runner.endswith("_manager"):
        return "review"
    if apply_seen:
        return "implementation"
    return "orientation"


def _append_audit(
    ctx: WorkerToolContext,
    *,
    tool: str,
    ok: bool,
    cache_hit: bool,
    hit_count: int,
    bytes_returned: int,
    violation: str = "",
    authority_source: str = "",
    authority_state: str = "",
    authority_repo: Path | None = None,
    payload: Mapping[str, Any] | None = None,
    provider_call_id: str = "",
    provenance: str = "",
    max_payload_bytes: int = MAX_TOOL_OUTPUT_BYTES,
    record_call: bool = True,
) -> bool:
    # record_call=False: a bookkeeping row (RM-2026-00047 steering delivery)
    # that rides on a call already recorded, so the workflow-stage facts
    # (_TOOL_CALL_STATE) see the worker's call, not the bookkeeping.
    if record_call:
        _record_tool_call(ctx, tool, ok)
    if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
        return False
    try:
        key = ctx.audit_hmac_key_path.read_bytes()
    except OSError:
        return False
    effective_provider_call_id = provider_call_id or ctx.provider_call_id
    effective_provenance = provenance or ctx.provenance
    if effective_provider_call_id:
        try:
            effective_provider_call_id = validate_provider_call_id(
                effective_provider_call_id
            )
        except WorkerToolError:
            return False
    if effective_provenance:
        try:
            effective_provenance = validate_provenance(effective_provenance)
        except WorkerToolError:
            return False
    entry = {
        "schema_id": AUDIT_ENTRY_SCHEMA_ID,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "task_id": ctx.task_id,
        "runner": ctx.runner,
        "topic": ctx.topic,
        "request_id": ctx.request_id,
        "tool": tool,
        "ok": bool(ok),
        "cache_hit": bool(cache_hit),
        "hit_count": max(0, int(hit_count)),
        "bytes_returned": max(0, int(bytes_returned)),
        "violation": violation[:160],
        "authority_source": authority_source[:32],
        "authority_state": authority_state[:64],
        "authority_repo": str(authority_repo or ctx.authority_repo),
    }
    # NF389/r6: an unbound (empty) identity stays ABSENT from the authenticated
    # ledger. The verifier's absent-vs-empty distinction then treats a missing
    # key as the backward-compatible empty sentinel while a PRESENT-but-empty
    # (or otherwise invalid) value is a hard, fail-closed identity violation.
    if effective_provider_call_id:
        entry["provider_call_id"] = effective_provider_call_id[:MAX_PROVIDER_CALL_ID_LEN]
    if effective_provenance:
        entry["provenance"] = effective_provenance
    if payload is not None:
        encoded_payload = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        if len(encoded_payload) > max_payload_bytes:
            return False
        entry["payload"] = dict(payload)
    digest = _hmac_entry(entry, key)
    line = json.dumps({**entry, "hmac_sha256": digest}, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        _append_line_0600(ctx.audit_ledger_path, line)
    except OSError:
        return False
    return True


def _jsonl_lines(text: str) -> list[str]:
    """Split JSONL text on ``\\n`` only.

    ``str.splitlines`` also breaks on ``\\v``, ``\\f``, ``\\x1c``-``\\x1e``,
    ``\\x85``, U+2028 and U+2029, which ``json.dumps(ensure_ascii=False)``
    leaves raw inside one entry. A trailing ``\\r`` is JSON whitespace.
    """

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _ast_source_lines(text: str) -> list[str]:
    """Split source text the way AST line numbers count (``\\n``/``\\r\\n``/``\\r``)."""

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def verify_audit_ledger(
    ledger_path: Path,
    key_path: Path,
    *,
    task_id: str,
    runner: str,
    topic: str,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Independently re-verify every ledger entry's HMAC before counting it.

    A tampered or forged line (wrong/missing HMAC, or an HMAC computed with a
    different key) is dropped rather than trusted -- this is what makes the
    ledger an authenticated record of real MCP tool calls rather than
    something a worker's own final text could fake.
    """

    result: dict[str, Any] = {
        "schema_id": AUDIT_LEDGER_VERIFICATION_SCHEMA_ID,
        "ok": False,
        "entries_total": 0,
        "entries_verified": 0,
        "entries_tampered": 0,
        "entries_invalid_identity": 0,
        "entries_malformed": 0,
        "call_count_by_tool": {},
        "successful_call_count_by_tool": {},
        "failed_call_count_by_tool": {},
        "bounded_bytes_returned": 0,
        "bounded_bytes_by_tool": {},
        "candidate_overlay_unavailable_calls": 0,
        "candidate_overlay_read_successes": 0,
        "cache_hits": 0,
        "cache_hits_by_tool": {},
        "compact_replay": {
            "receipt_count": 0,
            "original_bytes": 0,
            "returned_bytes": 0,
            "bytes_avoided": 0,
            "provider_tokens_saved": None,
            "provider_token_savings_measured": False,
        },
        "policy_violations": 0,
        "fresh_source_graph_calls": 0,
        "live_source_graph_calls": 0,
        "source_graph_hit_count": 0,
        "source_graph_zero_hit_calls": 0,
        "source_graph_failed_calls": 0,
        # NF389/r6 live-scoped discipline counters. The counters above stay
        # backward-compatible: they aggregate EVERY authenticated source_graph
        # entry regardless of provenance (prefetch/live/cache). These new,
        # explicitly-named ``live_*`` counters aggregate ONLY authenticated
        # provenance=="live" entries, so a launch-time prefetch or a cache
        # replay is still auditable in the totals but can never inflate the
        # live discipline score or the dashboard-facing live metrics that
        # consume them. Provenance itself never satisfies the required-tool
        # gate; only ``live_source_graph_calls`` (a fresh, authoritative,
        # non-cache live call) does.
        "live_source_graph_call_count": 0,
        "live_source_graph_success_count": 0,
        "live_source_graph_hit_count": 0,
        "live_source_graph_zero_hit_calls": 0,
        "live_source_graph_failed_calls": 0,
        "live_source_graph_repeated_query_calls": 0,
        "live_source_graph_mode_counts": {},
        "live_source_graph_mode_sequence": [],
        "live_source_graph_query_sequence": [],
        "live_source_graph_stage_counts": {},
        "source_graph_mode_counts": {},
        "source_graph_mode_sequence": [],
        "source_graph_query_sequence": [],
        "source_graph_stage_counts": {},
        "source_graph_stage_sequence": [],
        "source_graph_mode_stage_counts": {},
        "source_graph_mode_attributed_calls": 0,
        "source_graph_stage_attributed_calls": 0,
        # worker_prompt-5: every row carries a stage; this says how many were
        # declared by the caller and how many the server inferred.
        "source_graph_stage_source_counts": {},
        "source_graph_latency": {
            "count": 0, "total_ms": 0.0, "min_ms": None, "max_ms": None,
            "p50_ms": None, "p95_ms": None,
        },
        "source_graph_call_gaps": {
            "count": 0, "total_seconds": 0.0, "min_seconds": None,
            "max_seconds": None, "p50_seconds": None, "p95_seconds": None,
        },
        "source_graph_evidence_rows": {
            "entity_rows": 0, "edge_rows": 0, "file_rows": 0,
        },
        "source_graph_index_revision_counts": {},
        "source_graph_index_sequence": [],
        "authority_index_identity": [],
        "verified_payloads": [],
        "semantic_edit_apply_receipts": [],
        # Worker-declared policy exceptions for paths edited without the
        # semantic editor ("a new file", "spans most of a file", "an adapter
        # without these tools").  Carried as hashed path identifiers only, on
        # the same rule as the apply receipts below.
        "semantic_edit_exception_declarations": [],
        # NF-2026-02655: authenticated worker blocker reports (kind, reason,
        # bounded repo-relative paths) for THIS request; see blocker_report.
        "blocker_reports": [],
        "provider_call_ids": [],
        "provenance_counts": {},
        "provider_call_id_by_tool": {},
        # NF-2026-01078: refused clean reports whose only fault was a partial
        # inspected_files list (no finding intent; see
        # _prior_rejected_finding_intent).
        "clean_inspected_files_missing_count_by_tool": {},
        "reason": "",
    }
    try:
        key = key_path.read_bytes()
    except OSError:
        result["reason"] = "audit_key_unreadable"
        return result
    try:
        ledger_bytes = ledger_path.read_bytes()
    except OSError:
        result["reason"] = "audit_ledger_unreadable"
        return result
    # Decode per line: a torn multi-byte tail must count as one malformed
    # line (NUL is never valid JSON) instead of raising for the whole ledger.
    decoded_lines: list[str] = []
    for chunk in ledger_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"):
        try:
            decoded_lines.append(chunk.decode("utf-8"))
        except UnicodeDecodeError:
            decoded_lines.append("\x00")
    lines = _jsonl_lines("\n".join(decoded_lines))

    call_count: dict[str, int] = {}
    successful_call_count: dict[str, int] = {}
    failed_call_count: dict[str, int] = {}
    bounded_bytes_by_tool: dict[str, int] = {}
    cache_hits_by_tool: dict[str, int] = {}
    authority_seen: set[tuple[str, str, str, str]] = set()
    invalid_identity_codes: list[str] = []
    source_graph_latencies: list[float] = []
    source_graph_call_times: list[float] = []
    # Ledger order facts for rows that carry no declared stage.
    semantic_apply_seen = False
    review_seen = False
    for raw_line in lines:
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError:
            result["entries_malformed"] += 1
            continue
        if not isinstance(entry, dict):
            result["entries_malformed"] += 1
            continue
        if entry.get("schema_id") != AUDIT_ENTRY_SCHEMA_ID:
            result["entries_malformed"] += 1
            continue
        digest = entry.pop("hmac_sha256", None)
        if not isinstance(digest, str):
            result["entries_malformed"] += 1
            continue
        expected = _hmac_entry(entry, key)
        result["entries_total"] += 1
        if not hmac.compare_digest(expected, digest):
            result["entries_tampered"] += 1
            continue
        if (
            str(entry.get("task_id")) != task_id
            or str(entry.get("runner")) != runner
            or str(entry.get("topic")) != topic
            or (request_id is not None and str(entry.get("request_id")) != request_id)
        ):
            continue
        # NF389/r6: an HMAC-valid entry is authenticated but not yet
        # schema-valid. Re-run the exact bounded identity validators on the
        # authenticated fields BEFORE any aggregation or gate counting. An
        # ABSENT key is the backward-compatible empty sentinel; a PRESENT-but-
        # invalid value (empty, oversized, malformed, control characters, or a
        # provenance outside {prefetch, live, cache}) is an authenticated
        # identity violation -- fail closed, never copied raw, never counted.
        try:
            provider_call_id = (
                validate_provider_call_id(entry["provider_call_id"])
                if "provider_call_id" in entry
                else ""
            )
            provenance = (
                validate_provenance(entry["provenance"])
                if "provenance" in entry
                else ""
            )
        except WorkerToolError as exc:
            result["entries_invalid_identity"] += 1
            if str(exc) not in invalid_identity_codes:
                invalid_identity_codes.append(str(exc))
            continue
        result["entries_verified"] += 1
        tool = str(entry.get("tool") or "unknown")
        call_count[tool] = call_count.get(tool, 0) + 1
        # An authenticated ok=false row is a charge, whatever else the call
        # was: a receipt that landed with ok=true is never one.
        if not entry.get("ok"):
            failed_call_count[tool] = failed_call_count.get(tool, 0) + 1
            if str(entry.get("violation") or "").startswith(
                QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN + "|"
            ):
                clean_partial = result["clean_inspected_files_missing_count_by_tool"]
                clean_partial[tool] = int(clean_partial.get(tool) or 0) + 1
        if provider_call_id:
            if len(result["provider_call_ids"]) < 128:
                result["provider_call_ids"].append(provider_call_id)
            by_tool = result["provider_call_id_by_tool"].setdefault(tool, [])
            if len(by_tool) < 128:
                by_tool.append(provider_call_id)
        if provenance:
            result["provenance_counts"][provenance] = int(
                result["provenance_counts"].get(provenance) or 0
            ) + 1
        payload = entry.get("payload")
        if tool == "source_graph":
            # ``is_live`` gates the live-scoped discipline counters below. A
            # prefetch/cache/absent provenance row still updates every total
            # counter, but never the live ones.
            is_live = provenance == "live"
            source_hits = max(0, int(entry.get("hit_count") or 0))
            result["source_graph_hit_count"] += source_hits
            if source_hits == 0:
                result["source_graph_zero_hit_calls"] += 1
            if not entry.get("ok"):
                result["source_graph_failed_calls"] += 1
            # Both sequences describe the SAME calls, so both must record one
            # element per call -- ``receipt_conformance_report`` refuses on a
            # length difference. A FAILED source_graph call carries no usable
            # payload mode, and appending only when the mode was recognised made
            # the mode sequence shorter than the stage sequence by exactly the
            # number of failed calls, which read as a worker labelling fault and
            # was AIWorkHub's own bookkeeping. Mirror the stage recorder: an
            # unrecognised mode is ``unspecified`` and still occupies its slot.
            mode = str(payload.get("mode") or "") if isinstance(payload, dict) else ""
            mode_recognised = mode in SOURCE_GRAPH_MODES
            if not mode_recognised:
                mode = "unspecified"
            mode_counts = result["source_graph_mode_counts"]
            mode_counts[mode] = int(mode_counts.get(mode) or 0) + 1
            if mode_recognised:
                result["source_graph_mode_attributed_calls"] += 1
            if len(result["source_graph_mode_sequence"]) < 64:
                result["source_graph_mode_sequence"].append(mode)
            query_sha256 = (
                str(payload.get("query_sha256") or "")
                if isinstance(payload, dict) else ""
            )
            if (
                len(query_sha256) == 64
                and all(char in "0123456789abcdef" for char in query_sha256)
                and len(result["source_graph_query_sequence"]) < 64
            ):
                result["source_graph_query_sequence"].append(query_sha256)
            declared_stage = (
                str(payload.get("workflow_stage") or "")
                if isinstance(payload, dict) else ""
            )
            declared_source = (
                str(payload.get("workflow_stage_source") or "")
                if isinstance(payload, dict) else ""
            )
            if declared_stage in WORKFLOW_STAGES and declared_stage != "unspecified":
                stage = declared_stage
                stage_source = (
                    declared_source
                    if declared_source in {"declared", "inferred"}
                    else "declared"
                )
            else:
                # A row without a label is inferred from the ledger's own
                # order, never counted as "unspecified" (worker_prompt-5).
                stage = _infer_ledger_row_stage(
                    authority_source=str(entry.get("authority_source") or ""),
                    runner=str(entry.get("runner") or ""),
                    apply_seen=semantic_apply_seen,
                    review_seen=review_seen,
                )
                stage_source = "inferred"
            stage_sources = result["source_graph_stage_source_counts"]
            stage_sources[stage_source] = int(stage_sources.get(stage_source) or 0) + 1
            stage_counts = result["source_graph_stage_counts"]
            stage_counts[stage] = int(stage_counts.get(stage) or 0) + 1
            if stage != "unspecified":
                result["source_graph_stage_attributed_calls"] += 1
            if len(result["source_graph_stage_sequence"]) < 64:
                result["source_graph_stage_sequence"].append(stage)
            if mode_recognised:
                mode_stage = result["source_graph_mode_stage_counts"].setdefault(stage, {})
                mode_stage[mode] = int(mode_stage.get(mode) or 0) + 1
            # NF389/r6: live-scoped discipline accounting. ONLY genuine,
            # authenticated provenance=="live" rows feed the discipline score
            # and the dashboard live metrics. A prefetch ("prefetch") or a
            # cache replay ("cache") row is auditable in the total counters
            # above but must never enter these live-scoped ones -- that is the
            # exact defect this repair closes (one prefetch + one live call was
            # reported as source_graph=2 in the live discipline metrics).
            if is_live:
                result["live_source_graph_call_count"] += 1
                result["live_source_graph_hit_count"] += source_hits
                if source_hits == 0:
                    result["live_source_graph_zero_hit_calls"] += 1
                if entry.get("ok") and not entry.get("violation"):
                    result["live_source_graph_success_count"] += 1
                else:
                    result["live_source_graph_failed_calls"] += 1
                live_mode_counts = result["live_source_graph_mode_counts"]
                live_mode_counts[mode] = int(live_mode_counts.get(mode) or 0) + 1
                if len(result["live_source_graph_mode_sequence"]) < 64:
                    result["live_source_graph_mode_sequence"].append(mode)
                live_stage_counts = result["live_source_graph_stage_counts"]
                live_stage_counts[stage] = int(live_stage_counts.get(stage) or 0) + 1
                if (
                    len(query_sha256) == 64
                    and all(char in "0123456789abcdef" for char in query_sha256)
                    and len(result["live_source_graph_query_sequence"]) < 64
                ):
                    result["live_source_graph_query_sequence"].append(query_sha256)
            latency = payload.get("latency_ms") if isinstance(payload, dict) else None
            if isinstance(latency, (int, float)) and 0 <= float(latency) <= 3_600_000:
                source_graph_latencies.append(round(float(latency), 3))
            evidence_counts = (
                payload.get("evidence_counts") if isinstance(payload, dict) else None
            )
            if isinstance(evidence_counts, dict):
                for evidence_key in ("entity_rows", "edge_rows", "file_rows"):
                    result["source_graph_evidence_rows"][evidence_key] += max(
                        0, int(evidence_counts.get(evidence_key) or 0)
                    )
            revision = (
                str(payload.get("index_revision") or "")[:96]
                if isinstance(payload, dict) else ""
            )
            if revision:
                revisions = result["source_graph_index_revision_counts"]
                revisions[revision] = int(revisions.get(revision) or 0) + 1
                if len(result["source_graph_index_sequence"]) < 64:
                    result["source_graph_index_sequence"].append({
                        "revision": revision,
                        "finished_at": (
                            str(payload.get("index_finished_at") or "")[:64]
                            if isinstance(payload, dict) else ""
                        ),
                    })
            try:
                timestamp = datetime.fromisoformat(
                    str(entry.get("timestamp") or "").replace("Z", "+00:00")
                )
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                source_graph_call_times.append(timestamp.timestamp())
            except (ValueError, OverflowError):
                pass
        if tool == "semantic_edit_apply" and entry.get("ok") and not entry.get("violation"):
            semantic_apply_seen = True
        if tool == "quality_review_packet_read" and entry.get("ok"):
            review_seen = True
        returned_bytes = max(0, int(entry.get("bytes_returned") or 0))
        result["bounded_bytes_returned"] += returned_bytes
        bounded_bytes_by_tool[tool] = bounded_bytes_by_tool.get(tool, 0) + returned_bytes
        if entry.get("cache_hit"):
            result["cache_hits"] += 1
            cache_hits_by_tool[tool] = cache_hits_by_tool.get(tool, 0) + 1
            if isinstance(payload, dict) and payload.get("compact_replay") is True:
                replay = result["compact_replay"]
                original = max(0, int(payload.get("replay_original_bytes") or 0))
                returned = max(0, int(payload.get("replay_returned_bytes") or 0))
                avoided = max(0, int(payload.get("replay_bytes_avoided") or 0))
                replay["receipt_count"] += 1
                replay["original_bytes"] += original
                replay["returned_bytes"] += returned
                replay["bytes_avoided"] += avoided
        if entry.get("violation"):
            result["policy_violations"] += 1
        authority_source = str(entry.get("authority_source") or "")
        authority_state = str(entry.get("authority_state") or "")
        authority_repo = str(entry.get("authority_repo") or "")
        semantic_edit_authority = (
            tool == "semantic_edit_prepare"
            and authority_source == "worker_workspace"
            and authority_state == "hash_bound_fragment"
        ) or (
            tool == "semantic_edit_apply"
            and authority_source == "worker_workspace"
            and authority_state == "deterministic_apply"
        ) or (
            # A declaration is a successful worker call like any other.  Without
            # this pairing it would land in ``call_count_by_tool`` and never in
            # ``successful_call_count_by_tool``, which makes
            # ``_failed_attempts`` read every recorded exception as a FAILURE --
            # the record would be evidence against the worker that filed it.
            tool == "semantic_edit_exception_declare"
            and authority_source == "worker_workspace"
            and authority_state == "declared_exception"
        ) or (
            # NF-2026-02655: a recorded blocker report is a successful call too.
            tool == "blocker_report"
            and authority_source == "worker_workspace"
            and authority_state == "declared_blocker"
        ) or (
            # NF-2026-02972: a contained worker delete is a successful call.
            tool == "delete_file"
            and authority_source == "worker_workspace"
            and authority_state == "deterministic_delete"
        )
        review_packet_authority = (
            tool == "quality_review_packet_read"
            and authority_source == "candidate_packet"
            and authority_state == "quality_review_readonly"
        )
        # ``mode=diff`` reads one registered worktree, not the canonical index.
        source_graph_diff_authority = (
            tool == "source_graph"
            and authority_source == SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE
            and authority_state == SOURCE_GRAPH_DIFF_AUTHORITY_STATE
        )
        if (
            entry.get("ok")
            and not entry.get("violation")
            and (
                (
                    authority_source == "canonical"
                    and authority_state in {"canonical_active", "sole_authority"}
                )
                or semantic_edit_authority
                or review_packet_authority
                or source_graph_diff_authority
            )
        ):
            successful_call_count[tool] = successful_call_count.get(tool, 0) + 1
        if authority_source or authority_state:
            authority_seen.add((tool, authority_source, authority_state, authority_repo))
        if (
            tool == "quality_review_submit"
            and entry.get("ok")
            and isinstance(payload, dict)
            and len(result["verified_payloads"]) < 12
        ):
            result["verified_payloads"].append(payload)
        if (
            tool == "semantic_edit_apply"
            and entry.get("ok")
            and not entry.get("violation")
            and semantic_edit_authority
            and isinstance(payload, dict)
            and len(result["semantic_edit_apply_receipts"]) < 128
        ):
            # Only deterministic byte counts and ONE opaque path IDENTIFIER
            # leave the authenticated ledger.  Replacement text, path TEXT,
            # preimage/postimage hashes and idempotency keys remain private to
            # the worker runtime, exactly as before.
            #
            # Why the identifier does not breach that boundary: it is
            # sha256(repo-relative path text), a fixed-width digest that
            # carries no directory names, no file names, no extensions, no
            # content and no filesystem layout, and it is not invertible.  It
            # is only useful to a reader who ALREADY holds the path and hashes
            # it the same way -- which is precisely the finalizer, and only for
            # paths that attempt already declared as changed.  Without it an
            # apply can never be joined to the candidate's changed paths, so
            # "this worker used the tool at least once" was the strongest claim
            # the ledger could support; with it the denominator exists and
            # semantic-edit coverage becomes a measurement instead of an
            # assertion.
            path_text = str(payload.get("path") or "").strip().replace("\\", "/")
            result["semantic_edit_apply_receipts"].append({
                "path_sha256": (
                    hashlib.sha256(path_text.encode("utf-8")).hexdigest()
                    if path_text else ""
                ),
                "file_bytes": max(0, int(payload.get("file_bytes") or 0)),
                "range_count": max(0, int(payload.get("range_count") or 0)),
                "old_region_bytes": max(
                    0, int(payload.get("old_region_bytes") or 0)
                ),
                "replacement_bytes": max(
                    0, int(payload.get("replacement_bytes") or 0)
                ),
                "model_reemitted_old_bytes": max(
                    0, int(payload.get("model_reemitted_old_bytes") or 0)
                ),
                "token_savings_claimed": False,
            })
        if (
            tool == "semantic_edit_exception_declare"
            and entry.get("ok")
            and not entry.get("violation")
            and isinstance(payload, dict)
            and len(result["semantic_edit_exception_declarations"]) < 128
        ):
            # The policy allows three exceptions to mandatory semantic editing.
            # Two of them the runtime can derive by itself (a new file has no
            # baseline hash; an adapter that was never granted the tool cannot
            # have used it).  The third -- "a change spanning most of a file" --
            # is a judgement about an edit the runtime never saw, so it needs
            # the worker's word, recorded here under the same authenticated
            # HMAC as every other entry and under the same path-identifier rule
            # as the apply receipts above.  A declaration is EVIDENCE, never an
            # authority: nothing consults it to admit or refuse a candidate.
            declared_path = str(payload.get("path") or "").strip().replace("\\", "/")
            result["semantic_edit_exception_declarations"].append({
                "path_sha256": (
                    hashlib.sha256(declared_path.encode("utf-8")).hexdigest()
                    if declared_path else ""
                ),
                "exception": str(payload.get("exception") or "")[:64],
                "reason": str(payload.get("reason") or "")[:200],
            })
        if (
            tool == "blocker_report"
            and entry.get("ok")
            and not entry.get("violation")
            and authority_source == "worker_workspace"
            and authority_state == "declared_blocker"
            and isinstance(payload, dict)
            and str(payload.get("kind") or "") in BLOCKER_REPORT_KINDS
            and str(payload.get("reason") or "").strip()
        ):
            # NF-2026-02655: unlike the exception declarations above, the
            # manager needs the path TEXT -- naming the out-of-scope file is
            # the report's point -- so kind, reason and paths are kept, bounded.
            reported_paths = payload.get("paths")
            result["blocker_reports"].append({
                "kind": str(payload.get("kind")),
                "reason": str(payload.get("reason"))[:BLOCKER_REPORT_REASON_MAX_CHARS],
                "paths": [
                    str(item)[:BLOCKER_REPORT_PATH_MAX_CHARS]
                    for item in (reported_paths if isinstance(reported_paths, list) else [])
                ][:BLOCKER_REPORT_MAX_PATHS],
            })
            del result["blocker_reports"][:-8]  # the last report decides: drop the oldest
        # NF-2026-02308: hub-measured candidate-overlay reachability, counted
        # only from authenticated rows (see ``reviewer_hub_inspection``).
        if tool == "source_graph":
            overlay_mode = payload.get("mode") if isinstance(payload, dict) else None
            if (
                not entry.get("ok")
                and str(entry.get("violation") or "")
                in CANDIDATE_OVERLAY_UNAVAILABLE_VIOLATIONS
            ):
                result["candidate_overlay_unavailable_calls"] += 1
            elif (
                entry.get("ok")
                and not entry.get("violation")
                and overlay_mode in CANDIDATE_READ_MODES
                and authority_source
                in {"candidate_overlay", SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE}
            ):
                result["candidate_overlay_read_successes"] += 1
        authoritative_source_graph = (
            authority_source == "canonical"
            and authority_state in {"canonical_active", "sole_authority"}
        ) or (
            authority_source == "candidate_overlay"
            and authority_state == "quality_review_readonly"
        ) or (
            authority_source == "rework_overlay"
            and authority_state
            in {"request_scoped_predecessor", "request_scoped_worktree"}
        )
        # A fresh call is real tool-use telemetry even when its bounded query
        # returns zero rows.  Result usefulness is reported independently by
        # source_graph_hit_count/source_graph_zero_hit_calls; it must not be
        # confused with whether the authenticated invocation happened.
        if (
            tool == "source_graph"
            and entry.get("ok")
            and not entry.get("violation")
            and not entry.get("cache_hit")
            and provenance == "live"
            and authoritative_source_graph
        ):
            result["fresh_source_graph_calls"] += 1
        # "Live" means a genuinely fresh, successful authoritative invocation.
        # A zero-hit result is still a real live call; query usefulness remains
        # visible through the separate hit/zero-hit counters.  Cache replays,
        # denied calls, failures and non-authoritative sources never count.
        if (
            tool == "source_graph"
            and entry.get("ok")
            and not entry.get("violation")
            and not entry.get("cache_hit")
            and provenance == "live"
            and authoritative_source_graph
        ):
            result["live_source_graph_calls"] += 1
    result["call_count_by_tool"] = call_count
    result["successful_call_count_by_tool"] = successful_call_count
    result["failed_call_count_by_tool"] = failed_call_count
    result["bounded_bytes_by_tool"] = bounded_bytes_by_tool
    result["cache_hits_by_tool"] = cache_hits_by_tool
    # Repeated-query discipline is measured over the LIVE query sequence only:
    # a cache replay of an earlier live query is itself a "cache" row and never
    # appears here, so it cannot be double-charged as a repeated live query.
    live_query_sequence = result["live_source_graph_query_sequence"]
    result["live_source_graph_repeated_query_calls"] = max(
        0, len(live_query_sequence) - len(set(live_query_sequence))
    )
    result["authority_index_identity"] = sorted(
        f"{t}:{src}:{state}:{repo}" for t, src, state, repo in authority_seen
    )
    if source_graph_latencies:
        ordered = sorted(source_graph_latencies)

        def percentile(fraction: float) -> float:
            index = min(
                len(ordered) - 1,
                max(0, int(round((len(ordered) - 1) * fraction))),
            )
            return ordered[index]

        result["source_graph_latency"] = {
            "count": len(ordered),
            "total_ms": round(sum(ordered), 3),
            "min_ms": ordered[0],
            "max_ms": ordered[-1],
            "p50_ms": percentile(0.50),
            "p95_ms": percentile(0.95),
            "samples_ms": ordered[:64],
            "samples_truncated": len(ordered) > 64,
        }
    if len(source_graph_call_times) > 1:
        ordered_times = sorted(source_graph_call_times)
        gaps = [
            round(max(0.0, later - earlier), 3)
            for earlier, later in zip(ordered_times, ordered_times[1:])
        ]

        def gap_percentile(fraction: float) -> float:
            ordered_gaps = sorted(gaps)
            index = min(
                len(ordered_gaps) - 1,
                max(0, int(round((len(ordered_gaps) - 1) * fraction))),
            )
            return ordered_gaps[index]

        result["source_graph_call_gaps"] = {
            "count": len(gaps),
            "total_seconds": round(sum(gaps), 3),
            "min_seconds": min(gaps),
            "max_seconds": max(gaps),
            "p50_seconds": gap_percentile(0.50),
            "p95_seconds": gap_percentile(0.95),
            "samples_seconds": gaps[:64],
            "samples_truncated": len(gaps) > 64,
        }
    if result["entries_invalid_identity"]:
        result["ok"] = False
        result["reason"] = (
            "authenticated_ledger_identity_violation:"
            + ",".join(invalid_identity_codes)
        )
    elif result["entries_malformed"]:
        result["ok"] = False
        result["reason"] = f"audit_ledger_malformed_lines:{result['entries_malformed']}"
    else:
        result["ok"] = True
    result["receipt_conformance"] = receipt_conformance_report(result)
    result["tool_discipline"] = tool_discipline_report(result)
    return result


def receipt_conformance_report(verification: Mapping[str, Any]) -> dict[str, Any]:
    """Check internally verifiable receipt invariants without trusting prose.

    This is deliberately structural.  It does not reinterpret a provider's
    answer or claim code quality; it checks that authenticated observations
    are arithmetically and causally coherent.
    """

    blockers: list[str] = []
    calls = verification.get("call_count_by_tool") or {}
    successful = verification.get("successful_call_count_by_tool") or {}
    for tool, count in successful.items():
        if int(count or 0) > int(calls.get(tool) or 0):
            blockers.append(f"successful_calls_exceed_calls:{tool}")

    replay = verification.get("compact_replay") or {}
    original = max(0, int(replay.get("original_bytes") or 0))
    returned = max(0, int(replay.get("returned_bytes") or 0))
    avoided = max(0, int(replay.get("bytes_avoided") or 0))
    if int(replay.get("receipt_count") or 0) and original - returned != avoided:
        blockers.append("compact_replay_arithmetic_mismatch")
    if replay.get("provider_token_savings_measured") is not False:
        blockers.append("compact_replay_token_claim_not_explicitly_unmeasured")

    mode_sequence = verification.get("source_graph_mode_sequence") or []
    stage_sequence = verification.get("source_graph_stage_sequence") or []
    if len(mode_sequence) != len(stage_sequence):
        blockers.append("source_graph_mode_stage_sequence_mismatch")
    fresh = max(0, int(verification.get("fresh_source_graph_calls") or 0))
    revisions = verification.get("source_graph_index_revision_counts") or {}
    if fresh and not revisions:
        blockers.append("fresh_source_graph_revision_missing")
    if int(verification.get("entries_tampered") or 0):
        blockers.append("tampered_receipts_observed")
    if int(verification.get("entries_invalid_identity") or 0):
        blockers.append("invalid_authenticated_identity_observed")

    checks = {
        "authenticated_entries": int(verification.get("entries_verified") or 0),
        "tampered_entries": int(verification.get("entries_tampered") or 0),
        "invalid_authenticated_identity_entries": int(
            verification.get("entries_invalid_identity") or 0
        ),
        "call_accounting_coherent": not any(
            item.startswith("successful_calls_exceed_calls:") for item in blockers
        ),
        "source_graph_stage_sequence_coherent": (
            "source_graph_mode_stage_sequence_mismatch" not in blockers
        ),
        "fresh_source_graph_revision_present": (
            "fresh_source_graph_revision_missing" not in blockers
        ),
        "compact_replay_arithmetic_coherent": (
            "compact_replay_arithmetic_mismatch" not in blockers
        ),
        "provider_token_claim_boundary_preserved": (
            "compact_replay_token_claim_not_explicitly_unmeasured" not in blockers
        ),
    }
    return {
        "schema_id": "aiworkhub.receipt_conformance.v1",
        "status": "pass" if not blockers else "fail",
        "blocking": bool(blockers),
        "blockers": blockers,
        "checks": checks,
    }


def tool_discipline_report(verification: Mapping[str, Any]) -> dict[str, Any]:
    """Describe observed live Source Graph use without inventing task intent.

    Scores are observational and normalized only over evidence that exists.
    They are suitable for telemetry and ranking calibration, never an
    independent completion gate.

    NF389/r6: every input here is the LIVE-scoped counter (provenance=="live"
    only). A launch-time prefetch or a cache replay is auditable in the total
    counters but must never move a worker's discipline score, so this report
    reads exclusively from ``live_source_graph_*`` -- never the backward-
    compatible totals.
    """

    calls = max(0, int(verification.get("live_source_graph_call_count") or 0))
    failed = max(0, int(verification.get("live_source_graph_failed_calls") or 0))
    zero_hits = max(0, int(verification.get("live_source_graph_zero_hit_calls") or 0))
    queries = [str(item) for item in verification.get("live_source_graph_query_sequence") or []]
    repeated = max(0, len(queries) - len(set(queries)))
    modes = [str(item) for item in verification.get("live_source_graph_mode_sequence") or []]
    trace_index = next((index for index, mode in enumerate(modes) if mode == "trace"), None)
    deps_after_trace = bool(
        trace_index is not None and any(mode == "deps" for mode in modes[trace_index + 1:])
    )
    checks_observed = 0
    penalty = 0.0
    if calls:
        checks_observed += 3
        penalty += min(1.0, failed / calls) * 40.0
        penalty += min(1.0, zero_hits / calls) * 25.0
        penalty += min(1.0, repeated / calls) * 25.0
        if trace_index is not None:
            checks_observed += 1
            penalty += 10.0 if deps_after_trace else 0.0
    score = None if checks_observed == 0 else round(max(0.0, 100.0 - penalty), 2)
    return {
        "schema_id": "aiworkhub.tool_discipline.v1",
        "status": "not_observed" if score is None else "observed",
        "observation_only": True,
        "score": score,
        "source_graph_calls": calls,
        "failed_calls": failed,
        "zero_hit_calls": zero_hits,
        "repeated_query_calls": repeated,
        "deps_after_trace": deps_after_trace,
        "query_identity_coverage": {
            "observed": len(queries),
            "expected": calls,
        },
    }


# ---------------------------------------------------------------------------
# Bounded worker-safe tool implementations (pure functions of an explicit ctx)
# ---------------------------------------------------------------------------

_MAX_SOURCE_GRAPH_CACHE_ENTRIES = 256

# Values a degraded index meta row can leave in an identity field.
# ``_source_graph_index_identity`` deliberately answers a missing/malformed
# ``meta`` row with an EMPTY ``finished_at`` rather than failing a supported
# query, so an empty or sentinel value is a truthful "generation unknown", not
# a generation: two genuinely different index states collapse onto the same
# value. Nothing is cached or replayed under one -- see
# ``_source_graph_generation_is_definite``.
_DEGRADED_INDEX_GENERATION_VALUES: frozenset[str] = frozenset({
    "", "-", "0", "n/a", "nan", "nat", "nil", "none", "null", "pending",
    "unknown", "unset",
})


class _SourceGraphCacheKey(NamedTuple):
    """The full identity one cached Source Graph result answers for.

    A ``NamedTuple`` rather than a bare positional tuple: it is still hashable
    and ordered (so it works as a dict key), but the two projections below read
    the slots they mean by NAME instead of re-deriving them from position.
    ``_source_graph_cache_key`` is the single production constructor -- every
    caller, including the tests, builds keys through it, so the layout can
    never be hand-copied out of sync.
    """

    kind: str
    task_id: str
    request_id: str
    repo: str
    mode: str
    query: str
    target: str | None
    cursor: str | None
    budget: int
    bundle_type: str
    packet_sha256: str
    overlay_sha256: str
    build_revision: str
    index_finished_at: str
    # NF-2026-03170: a files_only page and a row page of one query are different replies.
    files_only: bool = False

    @property
    def authority(self) -> tuple[str, ...]:
        """The task/request/repo/packet/overlay identity this entry is bound to.

        Entries differing in ANY of these fields answer different authorities
        and are never interchangeable.
        """

        return (
            self.kind, self.task_id, self.request_id, self.repo,
            self.packet_sha256, self.overlay_sha256,
        )

    @property
    def generation(self) -> tuple[str, str]:
        """Which index generation produced the entry, as an ORDERED pair.

        ``finished_at`` leads so generations compare by index time, with
        ``build_revision`` only as a deterministic tie-break -- the same
        ordering ``_source_graph_index_identity`` already uses to select the
        newest meta row. This makes "newer generation" a total comparison
        rather than a function of arrival order.
        """

        return (self.index_finished_at, self.build_revision)


_CACHE: dict[_SourceGraphCacheKey, dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()


def _source_graph_cache_key(
    *,
    task_id: Any,
    request_id: Any,
    repo: Any,
    mode: str,
    query: str,
    target: str | None,
    cursor: str | None,
    budget: int,
    bundle_type: str,
    packet_sha256: str,
    overlay_sha256: str,
    index_identity: Mapping[str, Any],
    files_only: bool = False,
) -> _SourceGraphCacheKey:
    """Build the one production Source Graph cache key.

    ``source_graph_query`` calls exactly this helper, so the key layout has a
    single definition: authority binding (task/request/repo/packet/overlay),
    the query identity that was actually evaluated, and the index generation
    that produced it. Widening the key here widens it everywhere.
    """

    return _SourceGraphCacheKey(
        kind="source_graph",
        task_id=str(task_id),
        request_id=str(request_id),
        repo=str(repo),
        mode=str(mode),
        query=str(query),
        target=target,
        cursor=cursor,
        budget=int(budget),
        bundle_type=str(bundle_type),
        packet_sha256=str(packet_sha256),
        overlay_sha256=str(overlay_sha256),
        build_revision=str(index_identity.get("build_revision") or ""),
        index_finished_at=str(index_identity.get("finished_at") or ""),
        files_only=bool(files_only),
    )


def _source_graph_generation_is_definite(index_identity: Mapping[str, Any]) -> bool:
    """Is this index identity a real, distinguishable generation?

    Fail-closed: an unreadable ``meta`` table, a missing row or a sentinel
    timestamp all yield the SAME identity for two different index states, so a
    result cached under one could be replayed after a mutation the key cannot
    see. Callers must then neither read nor write the cache and simply re-run
    the live query.
    """

    for value in (
        str(index_identity.get("build_revision") or "").strip(),
        str(index_identity.get("finished_at") or "").strip(),
    ):
        if value.lower() in _DEGRADED_INDEX_GENERATION_VALUES:
            return False
    return True


def _source_graph_cache_get(key: _SourceGraphCacheKey) -> dict[str, Any] | None:
    """Return the entry stored under EXACTLY this key, refreshing its recency.

    Reads are exact-key only. Authority binding and index generation are both
    part of the key, so a lookup made under a different task/request/repo/
    packet/overlay -- or after a generation rollover -- simply misses. No read
    can ever be answered with another authority's bytes or a stale
    generation's bytes.
    """

    with _CACHE_LOCK:
        entry = _CACHE.pop(key, None)
        if entry is None:
            return None
        _CACHE[key] = entry  # reinsert at the most-recently-used tail
        return entry


def _source_graph_cache_store(
    key: _SourceGraphCacheKey, entry: dict[str, Any],
) -> bool:
    """Record ``entry`` under ``key``; return whether it was recorded.

    Three deterministic rules, all applied under one lock so concurrent
    callers observe the same order:

      * generation fence -- a store whose generation is OLDER than the one
        currently resident for the SAME authority is a late write from an index
        state that has already been superseded. It is declined outright: it
        neither evicts nor supersedes the newer generation. Its caller keeps
        the live result it already computed; only caching it is refused.
      * rollover eviction -- a store whose generation is NEWER retires every
        resident entry of that SAME authority, so a rebuild or exact-file
        mutation cannot leave the previous generation resident. This eviction
        is AUTHORITY-SCOPED: it never touches another task/request/repo/packet/
        overlay's entries.
      * capacity -- the cache as a whole is then trimmed to
        ``_MAX_SOURCE_GRAPH_CACHE_ENTRIES``, least-recently-used first, so a
        long-lived worker process cannot grow it without limit. Unlike
        rollover, this GLOBAL bound may drop an entry belonging to a different
        authority. That is only a harmless cache miss -- the next call re-runs
        the live query and gets the same bytes -- never a cross-authority read,
        because every read is exact-key.
    """

    authority = key.authority
    generation = key.generation
    with _CACHE_LOCK:
        resident = [other for other in _CACHE if other.authority == authority]
        newest = max((other.generation for other in resident), default=None)
        if newest is not None and generation < newest:
            return False
        if newest is not None and generation > newest:
            for stale in resident:
                del _CACHE[stale]
        _CACHE.pop(key, None)
        _CACHE[key] = entry
        while len(_CACHE) > _MAX_SOURCE_GRAPH_CACHE_ENTRIES:
            _CACHE.pop(next(iter(_CACHE)))
        return True


def _source_graph_cache_clear() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


_SESSION_DELTA_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_MAX_SESSION_DELTA_ENTRIES = 256
_SESSION_DELTA_LOCK = threading.Lock()


def _remember_session_state(key: tuple[Any, ...], value: dict[str, Any]) -> None:
    with _SESSION_DELTA_LOCK:
        _SESSION_DELTA_CACHE[key] = value
        while len(_SESSION_DELTA_CACHE) > _MAX_SESSION_DELTA_ENTRIES:
            _SESSION_DELTA_CACHE.pop(next(iter(_SESSION_DELTA_CACHE)))


def _prior_session_state(key: tuple[Any, ...]) -> dict[str, Any] | None:
    with _SESSION_DELTA_LOCK:
        return _SESSION_DELTA_CACHE.get(key)


def _violation(
    ctx: WorkerToolContext, tool: str, reason: str, **detail: Any,
) -> dict[str, Any]:
    """Audit a refused call and return it with what the valid next call is.

    ``detail`` rides on the reply only (never the ledger): the allowed target
    list for ``target_not_allowed``, the valid next call for cursor errors.
    """
    _append_audit(ctx, tool=tool, ok=False, cache_hit=False, hit_count=0, bytes_returned=0, violation=reason)
    result: dict[str, Any] = {"ok": False, "tool": tool, "reason": reason}
    result.update(detail)
    return result


def _blind_card_refusal(ctx: WorkerToolContext, tool: str) -> dict[str, Any] | None:
    """The one refusal every AI Memory / KB / session tool gives a blind card.

    ``None`` for any other card.  Source Graph never calls this (NF-2026-01010).
    """
    if not ctx.blind_context:
        return None
    return _violation(ctx, tool, BLIND_CARD_CONTEXT_REFUSED)


_CONTINUATION_CURSOR_NEXT_CALL: dict[str, str] = {
    "invalid_continuation_cursor": (
        "The cursor is not one this server minted (or was altered). Re-issue "
        "the original query without continuation_cursor; page 0 mints a fresh "
        "cursor when the reply pages."
    ),
    "continuation_unavailable": (
        "The paged reply expired or was evicted. Re-issue the original query "
        "without continuation_cursor to get page 0 and a fresh cursor."
    ),
    "continuation_authority_mismatch": (
        "Pass the identical mode, query, target, budget, bundle_type and "
        "workflow_stage that minted the cursor; any change starts a new query "
        "(omit continuation_cursor)."
    ),
    "continuation_page_out_of_range": (
        "Every page was already served; the last page returned "
        "continuation_cursor=null. Re-issue the query to start over."
    ),
    "cursor_not_supported_for_mode": (
        "cursor is accepted by analytic modes (tags, hotspots, coverage, "
        "churn, testmap, ...) and by bodygrep, which resumes a truncated "
        "scan from the previous page's next_cursor. For a paged reply of "
        "every other mode pass the continuation_cursor from the previous "
        "page instead."
    ),
}


def _bounded_query(value: Any, *, max_bytes: int = MAX_QUERY_BYTES) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or "\x00" in text or len(text.encode("utf-8")) > max_bytes:
        return None
    return text


def _normalize_source_graph_target(value: str) -> str:
    """Backslash -> '/', strip whitespace and a trailing ``:N`` / ``:N-M`` range."""
    normalized = value.strip().replace("\\", "/")
    prefix, sep, suffix = normalized.rpartition(":")
    if sep and prefix:
        parts = suffix.split("-")
        if len(parts) <= 2 and all(p.isascii() and p.isdigit() for p in parts):
            return prefix
    return normalized


_SOURCE_GRAPH_FILE_KEYS: tuple[str, ...] = (
    "file", "file_path", "file_name", "caller_file", "callee_file",
)


def _filter_by_scope(value: Any, scope: str) -> Any:
    """Constrain a Source Graph JSON payload to entries under ``scope``.

    Recurses through lists/dicts: a bare string list entry (e.g.
    ``relevant_files``) is kept only if it starts with ``scope``; a dict
    carrying a recognized file-path key (e.g. a ``risks``/``suspects`` row)
    is kept or dropped wholesale by that same prefix check; any other dict is
    walked deeper so unrelated scalar fields (``target``, ``mode``, ...) pass
    through untouched.
    """

    return _filter_by_scopes(value, (scope,))


def _filter_by_scopes(value: Any, scopes: Sequence[str]) -> Any:
    """``_filter_by_scope`` over ANY of several path scopes (declared targets)."""

    normalized_scopes = [
        str(scope).replace("\\", "/").rstrip("/") for scope in scopes if str(scope)
    ]

    def in_scope(candidate: str) -> bool:
        normalized_candidate = candidate.replace("\\", "/")
        candidate_cmp = normalized_candidate.casefold() if os.name == "nt" else normalized_candidate
        for normalized_scope in normalized_scopes:
            scope_cmp = normalized_scope.casefold() if os.name == "nt" else normalized_scope
            if candidate_cmp == scope_cmp or candidate_cmp.startswith(f"{scope_cmp}/"):
                return True
        return False

    if isinstance(value, list):
        kept: list[Any] = []
        for item in value:
            if isinstance(item, str):
                if in_scope(item):
                    kept.append(item)
                continue
            filtered_item = _filter_by_scopes(item, scopes)
            if filtered_item is not None:
                kept.append(filtered_item)
        return kept
    if isinstance(value, dict):
        for key in _SOURCE_GRAPH_FILE_KEYS:
            file_value = value.get(key)
            if isinstance(file_value, str):
                return value if in_scope(file_value) else None
        return {
            key: _filter_by_scopes(item, scopes) if isinstance(item, (list, dict)) else item
            for key, item in value.items()
        }
    return value


_RESOLUTION_NOTE_MODES = frozenset({"body", "function", "slice"})


def _normalized_scope_path(scope: str) -> str:
    return scope.replace("\\", "/").strip().strip("/")


def _scope_is_existing_file(repo, scope: str) -> bool:
    """True when ``scope`` is an on-disk file inside ``repo`` or an indexed file.

    Reuses Source Graph's own exact file lookup (``file_query``); no new index.
    """

    from . import source_graph as _sg

    relative = _normalized_scope_path(scope)
    if not relative:
        return False
    try:
        root = Path(repo).resolve()
        candidate = (root / relative).resolve()
        candidate.relative_to(root)
        if candidate.is_file():
            return True
    except (OSError, ValueError):
        pass
    try:
        return _json_hit_count(_sg.file_query(repo, relative, 1)) > 0
    except (_sg.SourceGraphError, OSError, ValueError):
        return False


def _scope_has_indexed_extension(scope: str) -> bool:
    from pathlib import PurePosixPath

    from .source_graph_languages import LANGUAGE_BY_EXTENSION

    return PurePosixPath(_normalized_scope_path(scope)).suffix.lower() in LANGUAGE_BY_EXTENSION


def _selector_prefix_is_symbolic(prefix: str) -> bool:
    return bool(prefix) and all(part.isidentifier() for part in prefix.split("."))


def _selector_forms(selector: str, repo=None) -> list[str]:
    """Exact engine-resolvable forms of a symbol selector.

    ``source_graph.body`` resolves a bare name OR a qualname; ``source_graph.func``
    resolves the bare name only.  The bare tail is offered ONLY when the part
    before the last dot is itself an existing file (``<file>.<symbol>``) or a
    dotted symbol/module prefix; a file-path target (``scripts/x.py``, tail
    ``py``) is never tail-split into a bogus symbol.
    """

    forms = [selector]
    prefix, dot, tail = selector.rpartition(".")
    if not (dot and prefix and tail):
        return forms
    if _selector_prefix_is_symbolic(prefix) or (
        repo is not None and _scope_is_existing_file(repo, prefix)
    ):
        forms.append(tail)
    return forms


def _selector_names_match(selector: str, match: dict[str, Any]) -> bool:
    """True when ``match`` is the symbol the dotted ``selector`` spells."""

    from pathlib import PurePosixPath

    file_path = str(match.get("file_path") or "")
    qualname = str(match.get("qualname") or match.get("name") or "")
    symbol = (
        qualname[len(file_path) + 1:]
        if file_path and qualname.startswith(file_path + ".")
        else qualname
    )
    if symbol == selector or symbol.endswith("." + selector):
        return True
    path = PurePosixPath(file_path)
    for lead in (path.with_suffix("").as_posix().replace("/", "."), path.stem):
        if lead and selector.startswith(lead + ".") and symbol == selector[len(lead) + 1:]:
            return True
    return False


def _keep_tail_matches(payload: dict[str, Any], repo, selector: str) -> dict[str, Any]:
    """Restrict a bare-tail result to the symbol the full selector names."""

    matches = payload.get("matches") if isinstance(payload, dict) else None
    if not isinstance(matches, list) or not matches:
        return payload
    prefix = selector.rpartition(".")[0]
    prefix_file = (
        _normalized_scope_path(prefix) if _scope_is_existing_file(repo, prefix) else None
    )
    kept = [
        match for match in matches
        if isinstance(match, dict) and (
            str(match.get("file_path") or "") == prefix_file
            if prefix_file is not None
            else _selector_names_match(selector, match)
        )
    ]
    if len(kept) == len(matches):
        return payload
    narrowed = {**payload, "matches": kept}
    narrowed.pop("ambiguous_count", None)
    narrowed.pop("ambiguous_truncated", None)
    narrowed["candidate_files"] = sorted({
        str(match.get("file_path") or "") for match in kept if match.get("file_path")
    })
    return narrowed


def _resolve_symbol_selector(engine_fn, repo, selector: str, budget: int) -> dict[str, Any]:
    """Resolve an exact symbol selector, returning the first non-empty payload.

    Returns the honestly empty full-selector payload when the selector names no
    indexed symbol; the caller then treats ``target`` as a path scope instead.
    """

    payload: dict[str, Any] = {}
    for index, candidate in enumerate(_selector_forms(selector, repo)):
        found = engine_fn(repo, candidate, budget)
        if index > 0:
            found = _keep_tail_matches(found, repo, selector)
        if _json_hit_count(found) > 0:
            return found
        if index == 0:
            payload = found
    return payload


def _selector_scoped_payload(
    engine_fn, repo, scope: str | None, bounded_query: str, budget: int,
    path_scoped_fn=None,
) -> tuple[dict[str, Any], bool]:
    """Selector-first resolution for a symbol-selector mode.

    Returns ``(payload, selector_resolved)``.  A ``scope`` that is a file path
    (an existing file, or one ending in an indexed source extension) is a FILE
    SCOPE: ``bounded_query`` is looked up inside that file and no selector
    resolution runs, so the path's tail (``py`` of ``x.py``) can never resolve
    to an unrelated symbol (NF-2026-02456).  Otherwise, when ``scope`` names an
    indexed symbol the resolved payload is returned and the path-prefix filter
    is skipped downstream; else ``scope`` is a path scope, the free-text query is
    searched, and the existing prefix filter/rescue applies to the result.
    ``path_scoped_fn(repo, query, budget, scope)`` lets an engine filter its
    candidates by path prefix before limiting, so a path ``target`` still
    reaches that file's definition when the name is defined in several files.
    """

    if scope is None:
        return engine_fn(repo, bounded_query, budget), False
    existing_file = _scope_is_existing_file(repo, scope)
    if existing_file or _scope_has_indexed_extension(scope):
        if path_scoped_fn is not None:
            path_scoped = path_scoped_fn(repo, bounded_query, budget, scope)
            if _json_hit_count(path_scoped) > 0:
                return path_scoped, False
        if not existing_file:
            # An extension-shaped target that is no file may still be an exact
            # qualname; only the full selector is tried, never its tail.
            exact = engine_fn(repo, scope, budget)
            if _json_hit_count(exact) > 0:
                return exact, True
        return engine_fn(repo, bounded_query, budget), False
    resolved = _resolve_symbol_selector(engine_fn, repo, scope, budget)
    if _json_hit_count(resolved) > 0:
        return resolved, True
    if path_scoped_fn is not None:
        path_scoped = path_scoped_fn(repo, bounded_query, budget, scope)
        if _json_hit_count(path_scoped) > 0:
            return path_scoped, False
    return engine_fn(repo, bounded_query, budget), False


def _slice_scoped_payload(
    sg_mod, repo, scope: str | None, bounded_query: str, budget: int,
) -> dict[str, Any]:
    """``slice`` honouring a file-path target as a file scope for ``query``.

    ``slice_`` ranks its ``target`` as the lookup text and ignores ``query``,
    so a file path ranked arbitrary symbols.  For a file scope the symbol named
    by ``query`` is resolved inside that file, then sliced by its exact
    qualname; a result that is not that file's symbol is zero hits.
    """

    if scope is None or not (
        _scope_is_existing_file(repo, scope) or _scope_has_indexed_extension(scope)
    ):
        return sg_mod.slice_(repo, bounded_query, budget, target=scope)
    prefix = _normalized_scope_path(scope)

    def _in_scope(match: Any) -> bool:
        file_path = str(match.get("file_path") or "") if isinstance(match, dict) else ""
        return file_path == prefix or file_path.startswith(prefix + "/")

    located = sg_mod.body_query(repo, bounded_query, 1, path_prefix=scope).get("matches")
    first = located[0] if isinstance(located, list) and located else None
    if isinstance(first, dict) and first.get("qualname"):
        payload = sg_mod.slice_(repo, bounded_query, budget, target=str(first["qualname"]))
        matches = payload.get("matches")
        if isinstance(matches, list) and matches and _in_scope(matches[0]):
            return payload
    else:
        payload = sg_mod.slice_(repo, bounded_query, budget, target=scope)
        matches = payload.get("matches")
        if isinstance(matches, list) and matches and all(_in_scope(m) for m in matches):
            return payload
    return {
        "mode": "slice", "query": bounded_query, "budget": budget,
        "matches": [], "candidate_files": [], "truncated": False,
        "target": scope, "query_tokens": sg_mod._query_tokens(bounded_query),
        "query_tokens_source": "query",
    }


def _symbol_resolution_note(
    query: str, payload: Any, *, via: str,
) -> dict[str, str] | None:
    """Name both the caller's ``query`` and the symbol served when they differ."""

    matches = payload.get("matches") if isinstance(payload, dict) else None
    first = matches[0] if isinstance(matches, list) and matches else None
    if not isinstance(first, dict):
        return None
    resolved = str(first.get("name") or "")
    if not resolved or resolved in {query, query.rsplit(".", 1)[-1]}:
        return None
    return {"requested": query, "resolved": resolved, "via": via}


def _split_file_query_range(query: str) -> tuple[str, str] | None:
    """Split ``"<path> START-END"`` into ``(path, "START-END")``, else ``None``."""

    from . import source_graph as _sg

    parts = query.rsplit(None, 1)
    if len(parts) != 2:
        return None
    head, tail = parts[0].strip(), parts[1]
    if not head or any(ch.isspace() for ch in head) or _sg.parse_file_line_range(tail) is None:
        return None
    if not any(sep in head for sep in ("/", "\\", ".")):
        return None
    return head, tail


def _selector_match_in_scope(file_path: str, targets: Any) -> bool:
    """The ONE rule every selector-scope boundary obeys for a single match.

    A resolved selector match is in scope only when it carries an attributable
    ``file_path`` AND that file is covered by the coordinator's allowlist.  A
    match with no attributable path is OUT of scope -- refused by name like any
    other, never returned, because it could not be attributed.  Stated once here
    so the enforcement gate and the declared-target fallback drive their in/out
    decision from the same statement and cannot silently disagree on the
    empty-path case the way they did before (one fail-open, one fail-closed on
    the same boundary in the same file).

    The unrestricted "no target allowlist configured" grant is NOT decided here:
    an empty ``targets`` authorizes nothing at this per-match check (``targets``
    reaches ``path_is_allowed`` which returns ``False`` for a missing/empty
    allowlist).  The grant is applied once by the caller that needs it
    (``_enforce_selector_allowlist``), mirroring the ``target_not_allowed`` gate,
    so the per-match rule stays uniformly fail-closed.
    """

    if not file_path:
        return False
    return semantic_edit.path_is_allowed(file_path, targets)


_MAX_CARD_READ_DENIALS_CACHE_ENTRIES = 8
_CARD_READ_DENIALS_CACHE: dict[tuple[str, int, int], tuple[str, ...]] = {}
_CARD_READ_DENIALS_LOCK = threading.Lock()


def _card_read_denials(ctx: WorkerToolContext) -> tuple[str, ...] | None:
    """The card's ``deny_read`` / ``forbidden`` path globs, from the sealed packet.

    ``()`` when no contract packet is bound (nothing declared to deny); ``None``
    when one is bound but unreadable, so the caller fails closed.  Only a
    successful read is memoized (keyed by the packet's path, mtime and size,
    bounded); an error state is re-checked on every call.  ``forbidden`` may
    carry prose, so only a whitespace-free entry is taken as a path glob.
    """

    path = ctx.contract_packet_path
    if path is None:
        return ()
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), int(stat.st_mtime_ns), int(stat.st_size))
    with _CARD_READ_DENIALS_LOCK:
        cached = _CARD_READ_DENIALS_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        packet = _contract_packet(ctx)
    except WorkerToolError:
        return None
    sources: list[Mapping[str, Any]] = [packet]
    card = packet.get("card")
    if isinstance(card, Mapping):
        sources.append(card)
    globs: list[str] = []
    for source in sources:
        for key_name in ("deny_read", "forbidden"):
            value = source.get(key_name)
            for item in value if isinstance(value, list) else ():
                text = item.strip().replace("\\", "/").strip("/") if isinstance(item, str) else ""
                if text and not any(ch.isspace() for ch in text) and text not in globs:
                    globs.append(text)
    denials = tuple(globs)
    with _CARD_READ_DENIALS_LOCK:
        _CARD_READ_DENIALS_CACHE[key] = denials
        while len(_CARD_READ_DENIALS_CACHE) > _MAX_CARD_READ_DENIALS_CACHE_ENTRIES:
            _CARD_READ_DENIALS_CACHE.pop(next(iter(_CARD_READ_DENIALS_CACHE)))
    return denials


def _source_graph_read_refusal(ctx: WorkerToolContext, path: str) -> str | None:
    """Why a Source Graph READ of ``path`` is refused, or ``None`` when allowed.

    READ authority is every repository file the index/overlay can serve
    (NF-2026-02363) except: a path outside the repository, private repository
    state (``private_repository_paths.is_private_read_path`` -- ``.git/**``,
    ``.aiworkhub/**``, ``.scratch/**``, ``.env``/``.env.*``, ``.venv``-style
    interpreter dirs and known credential files; tracked project dot-paths
    such as ``.github/**`` and ``.gitignore`` stay readable, NF-2026-01120)
    and the card's ``deny_read`` /
    ``forbidden`` globs.  ``source_graph_targets`` is the focus list, not this
    gate; writes stay bounded by ``allowed_writes`` in the semantic editor.
    A context with ``repository_read_authority`` (manager seat, self-check) is
    refused only outside the repository; the remaining checks bind workers.
    """

    from . import linux_read_roots
    from . import platform_io
    from . import private_repository_paths

    # The outside-repo test runs on the RAW normalized text: stripping the
    # leading "/" first would turn "/etc/passwd" or "//srv/share" (UNC) into
    # an innocent-looking relative path.
    raw = _normalize_source_graph_target(path)
    if not raw:
        return None
    if (
        raw.startswith("/") or re.match(r"[A-Za-z]:", raw)
        or ".." in PurePosixPath(raw).parts or "\x00" in raw
    ):
        return "path_outside_repo"
    text = raw.strip("/")
    if not text:
        return None
    if ctx.repository_read_authority:
        return None
    # NTFS is case-insensitive: "SECRET/a.py" and ".GIT/config" name the same
    # bytes as "secret/a.py" and ".git/config", so both the path and every
    # deny glob are compared casefolded there.  Win32 also drops a trailing
    # dot/space of a component ("secret./a.py") and opens an 8.3 short name
    # ("SECRE~1/a.py") as its long directory: the first is normalized away,
    # the second cannot be mapped without the disk, so it is refused.
    fold = platform_io.is_windows()
    compared = text
    if fold:
        parts = [part.rstrip(". ") for part in text.split("/")]
        if any(re.search(r"~\d", part) for part in parts):
            return "path_short_name_alias"
        compared = "/".join(parts).casefold()
    pure = PurePosixPath(compared)
    if private_repository_paths.is_private_read_path(compared):
        return "private_repository_path"
    denials = _card_read_denials(ctx)
    if denials is None:
        declared = {_normalize_source_graph_target(t) for t in ctx.source_graph_targets}
        return None if text in declared else "card_read_scope_unreadable"
    prefixes = ["/".join(pure.parts[:depth]) for depth in range(1, len(pure.parts) + 1)]
    for glob in denials:
        try:
            pattern = linux_read_roots.glob_regex(glob.casefold() if fold else glob)
            if fold:
                pattern = re.compile(pattern.pattern, pattern.flags | re.IGNORECASE)
        except re.error:
            return f"card_deny_read_invalid:{glob}"[:160]
        if any(pattern.fullmatch(prefix) for prefix in prefixes):
            return f"card_deny_read:{glob}"[:160]
    return None


# Payload keys whose bare-string entries are repository paths (a string in any
# other list -- query tokens, reasons -- is never a path and passes through).
_READ_GATE_PATH_LIST_KEYS = frozenset({"candidate_files", "relevant_files"})


def _apply_source_graph_read_gate(
    ctx: WorkerToolContext, payload: Mapping[str, Any],
) -> tuple[dict[str, Any], int]:
    """Drop every row of ``payload`` whose file is an excluded READ path.

    The single post-filter of the worker ``source_graph`` handler: a dict row
    carrying a ``_SOURCE_GRAPH_FILE_KEYS`` path (a match, a context or slice
    neighborhood row, a fallback row) or a ``candidate_files`` entry is removed
    when :func:`_source_graph_read_refusal` names a reason for that path.  The
    worker's own ``overlay`` metadata is left as-is.  Returns the filtered
    payload and the exact number of rows dropped.  One refusal is computed per
    distinct path.
    """

    refusals: dict[str, str | None] = {}
    dropped = 0

    def refused(path: str) -> bool:
        if path not in refusals:
            refusals[path] = _source_graph_read_refusal(ctx, path)
        return refusals[path] is not None

    def walk(value: Any, path_list: bool) -> Any:
        nonlocal dropped
        if isinstance(value, list):
            kept: list[Any] = []
            for item in value:
                if isinstance(item, str):
                    if path_list and item and refused(item):
                        dropped += 1
                        continue
                    kept.append(item)
                    continue
                filtered = walk(item, False)
                if filtered is _READ_GATE_DROPPED:
                    dropped += 1
                    continue
                kept.append(filtered)
            return kept
        if isinstance(value, dict):
            # Every file key of the row is checked: an edge row names a caller
            # and a callee file, and either one being excluded drops the row.
            for key in _SOURCE_GRAPH_FILE_KEYS:
                file_value = value.get(key)
                if isinstance(file_value, str) and file_value and refused(file_value):
                    return _READ_GATE_DROPPED
            kept_dict: dict[str, Any] = {}
            for key, item in value.items():
                if key == "overlay" or not isinstance(item, (list, dict)):
                    kept_dict[key] = item
                    continue
                filtered = walk(item, key in _READ_GATE_PATH_LIST_KEYS)
                if filtered is _READ_GATE_DROPPED:
                    dropped += 1
                    continue
                kept_dict[key] = filtered
            return kept_dict
        return value

    filtered_payload = walk(dict(payload), False)
    if filtered_payload is _READ_GATE_DROPPED:
        # The whole reply describes one excluded file: answer an empty result.
        return {
            "mode": payload.get("mode"), "query": payload.get("query"),
            "matches": [], "candidate_files": [],
        }, 1
    return filtered_payload, dropped


_READ_GATE_DROPPED = object()


def _enforce_selector_allowlist(
    ctx: WorkerToolContext, tool: str, payload: Any, targets: Any = None,
) -> tuple[dict[str, Any] | None, Any]:
    """Constrain a resolved symbol selector to the READ gate.

    Returns ``(violation, payload)``.  A match is in scope when it carries an
    attributable ``file_path`` that ``_source_graph_read_refusal`` allows.  When
    every resolved match is out of scope the symbol is refused BY NAME with the
    exclusion reason -- the caller learns the symbol exists and why it is out of
    scope, never an empty ``no such symbol`` result.  When only some matches are
    out of scope, those rows are dropped and the rest are returned.  An
    unattributable match is refused, never kept.  ``targets`` is legacy: only an
    explicitly empty allowlist still grants pass-through (nothing to enforce).
    """

    if not isinstance(payload, dict):
        return None, payload
    if targets is not None and not targets:
        return None, payload
    matches = payload.get("matches")
    if not isinstance(matches, list) or not matches:
        return None, payload
    in_scope: list[Any] = []
    out_of_scope: list[tuple[dict[str, Any], str]] = []
    for match in matches:
        file_path = (
            str(match.get("file_path") or match.get("file") or "")
            if isinstance(match, dict) else ""
        )
        excluded = (
            _source_graph_read_refusal(ctx, file_path) if file_path
            else "unattributable_match"
        )
        if excluded is None:
            in_scope.append(match)
        else:
            out_of_scope.append((match if isinstance(match, dict) else {}, excluded))
    if not in_scope:
        first, excluded = out_of_scope[0]
        name = str(first.get("qualname") or first.get("name") or "")
        file_path = str(first.get("file_path") or first.get("file") or "")
        reason = f"symbol_out_of_scope:{name or file_path}@{file_path}"
        return _violation(
            ctx, tool, reason[:160], excluded_reason=excluded,
        ), payload
    if len(in_scope) == len(matches):
        return None, payload
    scoped = dict(payload)
    scoped["matches"] = in_scope
    scoped["candidate_files"] = sorted({
        str(match.get("file_path") or match.get("file") or "")
        for match in in_scope
        if isinstance(match, dict) and (match.get("file_path") or match.get("file"))
    })
    return None, scoped


def _confined_regular_file(root: Path, relative: str) -> tuple[Path | None, str]:
    """Resolve ``relative`` beneath ``root`` or name why it cannot be served.

    Returns ``(path, "")`` for a regular file whose every component below
    ``root`` is a real (non-symlink, non-junction) entry and whose resolved real
    path stays strictly inside ``root``.  Otherwise ``(None, reason)`` with a
    stable reason: ``path_escape`` (absolute, ``..``, NUL, a link component or
    a resolved path outside ``root``), ``not_found`` or ``unreadable``.
    """

    if not relative or "\x00" in relative:
        return None, "path_escape"
    raw = PurePosixPath(relative.replace("\\", "/"))
    if raw.is_absolute() or ".." in raw.parts or re.match(r"[A-Za-z]:", relative):
        return None, "path_escape"
    try:
        real_root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, "unreadable"
    current = real_root
    try:
        for part in raw.parts:
            if part in {"", "."}:
                continue
            current = current / part
            if not current.exists() and not current.is_symlink():
                return None, "not_found"
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                return None, "path_escape"
        resolved = current.resolve(strict=True)
    except FileNotFoundError:
        return None, "not_found"
    except (OSError, RuntimeError):
        return None, "unreadable"
    if resolved == real_root or real_root not in resolved.parents:
        return None, "path_escape"
    if not resolved.is_file():
        return None, "not_found"
    return resolved, ""


def _unindexed_raw_window(
    root: Path,
    relative: str,
    display_path: str,
    line_range: tuple[int, int] | None,
) -> tuple[dict[str, Any] | None, str]:
    """Serve a bounded raw text window of one file Source Graph cannot serve.

    The single raw-read path of worker file mode (NF-2026-01092): the caller
    has already decided WHICH root may be read (the card worktree or a declared
    read root) and applied the READ gate / ``deny_read``.  This confines the
    real path to ``root`` (:func:`_confined_regular_file`), refuses binary
    content (a NUL byte, ``binary_content``) and files above
    ``MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES`` (``file_too_large``), and slices the
    text with ``source_graph.ranged_text_preview`` -- the requested START-END
    or the default head window -- naming the continuation through
    ``source_graph.next_file_window_fields``.  Returns ``(payload, "")`` or
    ``(None, reason)``; it never performs discovery or globbing.
    """

    from . import source_graph as _source_graph_mod

    resolved, reason = _confined_regular_file(root, relative)
    if resolved is None:
        return None, reason
    try:
        size = resolved.stat().st_size
        if size > MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES:
            return None, "file_too_large"
        with resolved.open("rb") as handle:
            data = handle.read(MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES + 1)
    except OSError:
        return None, "unreadable"
    if len(data) > MAX_UNINDEXED_RAW_WINDOW_FILE_BYTES:
        return None, "file_too_large"
    if b"\x00" in data:
        return None, "binary_content"
    text = data.decode("utf-8", errors="replace")
    requested = line_range or (1, _source_graph_mod.FILE_NEXT_WINDOW_LINES)
    window_fields = _source_graph_mod.ranged_text_preview(text, requested)
    preview_text = str(window_fields.pop("source_preview"))
    preview_size = int(window_fields.pop("source_preview_bytes"))
    preview_truncated = bool(window_fields.pop("source_preview_truncated"))
    next_window: dict[str, Any] = {}
    if line_range is None:
        total = int(window_fields.get("source_preview_total_lines") or 0)
        served_end = int(window_fields.get("source_preview_line_end") or 0)
        preview_truncated = served_end < total
        if not preview_truncated and preview_text:
            # The head window IS the whole file: answer its exact bytes.
            preview_text = text
            preview_size = len(data)
        if not preview_truncated:
            # NF-2026-01098: a head that needs no paging keeps the pre-window
            # shape (NF-2026-01825): no requested range, no window metadata.
            window_fields.pop("source_preview_line_start", None)
            window_fields.pop("source_preview_line_end", None)
        next_window = _source_graph_mod.next_file_window_fields(
            display_path,
            {"source_preview": preview_text, "source_preview_truncated": preview_truncated},
        )
    match = {
        "file_path": display_path,
        "kind": "declared_input_file",
        "size": size,
        "sha256": hashlib.sha256(data).hexdigest(),
        "hash_complete": True,
        "preview": preview_text,
        "preview_bytes": preview_size,
        "preview_truncated": preview_truncated,
        **window_fields,
        **next_window,
        "authority": "worker_workspace_declared_input",
        "fallback_reason": "declared_input_unindexed",
        "retrieval_reason": UNINDEXED_RAW_WINDOW_REASON,
    }
    return {
        "mode": "file",
        "query": display_path,
        "budget": 1,
        "matches": [match],
        "candidate_files": [display_path],
        "fallback_reason": "declared_input_unindexed",
        "retrieval_reason": UNINDEXED_RAW_WINDOW_REASON,
        "truncated": preview_truncated,
    }, ""


def _declared_input_file_payload(
    ctx: WorkerToolContext,
    relative_path: str,
    line_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """The worktree raw window for ``relative_path``, or ``None`` when refused.

    Kept for callers that only need the payload; the refusal reason is
    available from :func:`_unindexed_raw_window`.
    """

    payload, _reason = _unindexed_raw_window(ctx.repo, relative_path, relative_path, line_range)
    return payload


def _attach_sealed_raw_window_freshness(
    payload: dict[str, Any], sealed: Mapping[str, str],
) -> None:
    """Give a reviewer raw-window row of a sealed changed path its freshness proof.

    NF-2026-01100: an extensionless changed file (``tools/x``, a shebang
    script) is ``excluded_by_policy`` in Source Graph, so the reviewer reads it
    through the raw window -- which carried no ``freshness`` dict, leaving the
    reviewer's step-1 hash check unpassable (``could_not_inspect``).  The proof
    names the digest of the bytes actually served and is ``fresh`` only when it
    equals the packet's sealed digest for that exact path; any other path gets
    no proof (fail closed).
    """

    matches = payload.get("matches")
    for row in matches if isinstance(matches, list) else ():
        if not isinstance(row, dict) or row.get("hash_complete") is not True:
            continue
        sealed_sha = sealed.get(str(row.get("file_path") or ""))
        served_sha = row.get("sha256")
        if not sealed_sha or not isinstance(served_sha, str) or not served_sha:
            continue
        row["freshness"] = {
            "state": "fresh" if served_sha == sealed_sha else "stale",
            "indexed_source_hash": served_sha,
            "disk_source_hash": served_sha,
        }


def _raw_window_request(
    root: Path,
    relative: str,
    display_path: str,
    query: str,
    target: str | None,
) -> tuple[str, str, tuple[int, int] | None]:
    """The ``(relative, display_path, line_range)`` one raw-window read serves.

    NF-2026-01098: the raw window accepts the line-range spellings indexed
    file mode accepts (``source_graph.file_query``): a bare ``START-END``
    query, ``<target>:START-END`` (or ``:N``) as the query, and a target that
    itself carries ``:START-END``.  The suffix is split off the path only when
    the suffixed spelling is not itself a file under ``root`` (NF-2026-01041),
    and only a suffix on the very path being read selects the window.
    """

    from . import source_graph as _source_graph_mod

    def _split(spelling: str) -> tuple[str, tuple[int, int] | None]:
        normalized = spelling.strip().replace("\\", "/")
        base = _normalize_source_graph_target(normalized)
        if base == normalized:
            return normalized, None
        start, _sep, end = normalized.rpartition(":")[2].partition("-")
        return base, _source_graph_mod.parse_file_line_range(f"{start}-{end or start}")

    line_range = _source_graph_mod.parse_file_line_range(query)
    relative_base, relative_range = _split(relative)
    if relative_range is not None and not (root / relative).is_file():
        relative, display_path = relative_base, _split(display_path)[0]
        line_range = line_range or relative_range
    display_base = _split(display_path)[0]
    for spelling in (query, target or ""):
        if line_range is not None:
            break
        base, spelled_range = _split(spelling)
        if spelled_range is not None and base == display_base:
            line_range = spelled_range
    return relative, display_path, line_range


def _card_read_roots(ctx: WorkerToolContext) -> tuple[Path, ...]:
    """The card's declared absolute ``read_roots`` from the sealed packet.

    ``()`` when no packet is bound or it is unreadable: an undeclared or
    unknown root grants nothing (fail closed).
    """

    if ctx.contract_packet_path is None:
        return ()
    try:
        packet = _contract_packet(ctx)
    except WorkerToolError:
        return ()
    sources: list[Mapping[str, Any]] = [packet]
    card = packet.get("card")
    if isinstance(card, Mapping):
        sources.append(card)
    roots: list[Path] = []
    for source in sources:
        value = source.get("read_roots")
        for item in value if isinstance(value, list) else ():
            if not isinstance(item, str) or not item.strip() or "\x00" in item:
                continue
            root = Path(item.strip())
            if root.is_absolute() and root not in roots:
                roots.append(root)
    return tuple(roots)


def _read_root_file_target(
    ctx: WorkerToolContext, target: str,
) -> tuple[tuple[Path, str] | None, str]:
    """Map an absolute file-mode ``target`` into a declared card read root.

    Returns ``((root, relative), "")`` when ``target`` lies lexically beneath a
    declared read root and its root-relative path passes ``deny_read``;
    ``(None, reason)`` when it lies beneath one but is refused
    (``path_escape`` / ``card_deny_read:<glob>``); ``(None, "")`` when no
    declared read root contains it.  Real-path confinement is re-checked when
    the window is read (:func:`_confined_regular_file`).
    """

    if not target or "\x00" in target:
        return None, ""
    candidate = Path(target)
    if not candidate.is_absolute():
        return None, ""
    for root in _card_read_roots(ctx):
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            try:
                relative = candidate.relative_to(root.resolve())
                root = root.resolve()
            except (ValueError, OSError, RuntimeError):
                continue
        relative_text = relative.as_posix()
        if ".." in relative.parts or relative_text in {"", "."}:
            return None, "path_escape"
        refusal = _source_graph_read_refusal(ctx, relative_text)
        if refusal is not None:
            return None, refusal
        return (root, relative_text), ""
    return None, ""


_REWORK_OVERLAY_EXTRACT_OK = frozenset({"ok", "file_evidence_only"})
_REWORK_OVERLAY_REPAIR_EVIDENCE_STATUS = "parse_error_fail_closed"
_REWORK_OVERLAY_DIGEST_ONLY_STATUS = "unsupported_fail_closed"
_REWORK_OVERLAY_EVIDENCE_ONLY = _REWORK_OVERLAY_EXTRACT_OK | frozenset({
    _REWORK_OVERLAY_REPAIR_EVIDENCE_STATUS,
    _REWORK_OVERLAY_DIGEST_ONLY_STATUS,
})


def _sealed_rework_overlay_bytes(entry: Mapping[str, Any], relative: str) -> bytes | None:
    if entry.get("deleted") is True:
        return None
    expected = str(entry.get("sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise WorkerToolError(f"rework_packet_file_hash_invalid:{relative}")
    encoded = entry.get("content_base64")
    if encoded is None:
        return None
    import base64
    try:
        content = base64.b64decode(str(encoded), validate=True)
    except (ValueError, TypeError) as exc:
        raise WorkerToolError(f"rework_packet_file_content_invalid:{relative}") from exc
    if hashlib.sha256(content).hexdigest() != expected:
        raise WorkerToolError(f"rework_packet_file_content_hash_mismatch:{relative}")
    return content


def _admit_rework_overlay_observation(
    *,
    relative: str,
    expected_hash: str,
    observed_hash: str,
    has_sealed: bool,
    allowed_writes: Sequence[str],
    canonical_hash: str | None = None,
) -> Literal["match", "authorized_overlay"]:
    """Admit a workspace digest against immutable packet-sealed authority."""

    if not expected_hash:
        return "match"
    if observed_hash == expected_hash:
        if (
            not has_sealed
            and relative in allowed_writes
            and observed_hash != canonical_hash
        ):
            return "authorized_overlay"
        return "match"
    if has_sealed and relative in allowed_writes:
        return "authorized_overlay"
    raise WorkerToolError(f"rework_overlay_hash_mismatch:{relative}")


def materialize_rework_overlay_sealed_files(
    repo: Path,
    packet: Mapping[str, Any],
    *,
    allowed_writes: Sequence[str] = (),
) -> list[str]:
    """Write sealed predecessor bytes; hash-only entries stay digest-bound."""

    repo_root = repo.resolve()
    written: list[str] = []
    files = packet.get("files")
    if not isinstance(files, list):
        raise WorkerToolError("rework_packet_files_invalid")
    for entry in files:
        if not isinstance(entry, dict):
            raise WorkerToolError("rework_packet_file_entry_invalid")
        relative = str(entry.get("path") or "")
        if entry.get("deleted") is True:
            continue
        content = _sealed_rework_overlay_bytes(entry, relative)
        raw = repo / relative
        candidate = raw.resolve(strict=False)
        if not candidate.is_relative_to(repo_root):
            raise WorkerToolError(f"rework_overlay_path_escapes_workspace:{relative}")
        if raw.is_symlink():
            raise WorkerToolError(f"rework_overlay_path_symlink:{relative}")
        if candidate.exists() and not candidate.is_file():
            raise WorkerToolError(f"rework_overlay_path_not_file:{relative}")
        # NF-2026-02384: an inherited file over the packet's inline budget travels
        # hash-only.  Its bytes exist only in the workspace, so an absent one is
        # refused by name rather than leaving the tree without it.
        if content is None and not candidate.exists():
            raise WorkerToolError(f"rework_overlay_hash_only_missing:{relative}")
        expected = str(entry["sha256"])
        # Held (semantic_edit.held_path): this may run on the host for a
        # contained worker, whose tree could otherwise redirect the write.
        try:
            with semantic_edit.held_path(
                repo_root, relative, include_file=False, create_directories=True
            ) as held:
                if held.is_file():
                    with semantic_edit.held_path(repo_root, relative):
                        observed = hashlib.sha256(held.read_bytes()).hexdigest()
                    # A present hash-only file is admitted against its digest
                    # exactly as a sealed one is.
                    _admit_rework_overlay_observation(
                        relative=relative,
                        expected_hash=expected,
                        observed_hash=observed,
                        has_sealed=True,
                        allowed_writes=allowed_writes,
                    )
                    continue
                if content is None:
                    raise WorkerToolError(f"rework_overlay_hash_only_missing:{relative}")
                tmp = held.parent / f".{held.name}.{secrets.token_hex(8)}.tmp"
                try:
                    tmp.write_bytes(content)
                    atomic_replace(tmp, held)
                finally:
                    tmp.unlink(missing_ok=True)
        except semantic_edit.SemanticEditError as exc:
            raise WorkerToolError(f"rework_overlay_path_unsafe:{relative}:{exc}") from exc
        written.append(relative)
    return written


@dataclass(frozen=True, slots=True)
class _ReworkOverlayView:
    """Read-only, request-local Source Graph delta from sealed hashes/deltas."""

    changed: Mapping[str, Any]
    deleted: frozenset[str]
    snapshot_sha256: str
    sealed_sources: Mapping[str, str] = field(default_factory=dict)
    digest_refs: Mapping[str, str] = field(default_factory=dict)
    authorized_sources: Mapping[str, str] = field(default_factory=dict)
    authorized_digests: Mapping[str, str] = field(default_factory=dict)
    repair_evidence: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # The worker's own live delta beneath allowed_writes (NF-2026-02363) and the
    # live paths past the overlay limits (named up to a bound, counted exactly).
    live_paths: frozenset[str] = frozenset()
    live_overflow: tuple[str, ...] = ()
    live_overflow_count: int = 0


class _ReworkOverlayObservation(NamedTuple):
    """One packet entry after path checks, materialization and admission."""

    relative: str
    resolved: Path
    deleted: bool
    expected_hash: str
    sealed: bytes | None
    # ``None`` for a deleted entry or a hash-only entry absent from the worktree.
    observed: bytes | None
    observed_hash: str
    admission: str


# Measured 2026-10-30 (NF-2026-01875): every rework Source Graph call re-ran
# ``source_graph_ast.extract_file`` for each packet file differing from
# canonical -- 8.1-11.6 s per call for three files in the worker sandbox, almost
# all of it AST walking, while reading and hashing those files took ~2.5 ms.
# The prepared view is therefore memoized under a key covering every input it
# is a function of (``_rework_overlay_view_cache_key``).  Path checks,
# materialization, hashing and admission still run on every call, so a refusal
# is re-checked each time; only a fully built view is ever stored.
_MAX_REWORK_OVERLAY_VIEW_CACHE_ENTRIES = 4
_REWORK_OVERLAY_VIEW_CACHE: dict[str, _ReworkOverlayView] = {}
_REWORK_OVERLAY_VIEW_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}
_REWORK_OVERLAY_VIEW_CACHE_LOCK = threading.Lock()


def _rework_overlay_view_cache_get(key: str) -> _ReworkOverlayView | None:
    with _REWORK_OVERLAY_VIEW_CACHE_LOCK:
        view = _REWORK_OVERLAY_VIEW_CACHE.pop(key, None)
        if view is None:
            _REWORK_OVERLAY_VIEW_CACHE_STATS["misses"] += 1
            return None
        _REWORK_OVERLAY_VIEW_CACHE[key] = view  # most-recently-used tail
        _REWORK_OVERLAY_VIEW_CACHE_STATS["hits"] += 1
        return view


def _rework_overlay_view_cache_store(key: str, view: _ReworkOverlayView) -> None:
    with _REWORK_OVERLAY_VIEW_CACHE_LOCK:
        _REWORK_OVERLAY_VIEW_CACHE.pop(key, None)
        _REWORK_OVERLAY_VIEW_CACHE[key] = view
        while len(_REWORK_OVERLAY_VIEW_CACHE) > _MAX_REWORK_OVERLAY_VIEW_CACHE_ENTRIES:
            _REWORK_OVERLAY_VIEW_CACHE.pop(next(iter(_REWORK_OVERLAY_VIEW_CACHE)))


def _rework_overlay_view_cache_clear() -> None:
    with _REWORK_OVERLAY_VIEW_CACHE_LOCK:
        _REWORK_OVERLAY_VIEW_CACHE.clear()
        _REWORK_OVERLAY_VIEW_CACHE_STATS.update(hits=0, misses=0)


def _rework_overlay_view_cache_stats() -> dict[str, int]:
    with _REWORK_OVERLAY_VIEW_CACHE_LOCK:
        return {
            **_REWORK_OVERLAY_VIEW_CACHE_STATS,
            "entries": len(_REWORK_OVERLAY_VIEW_CACHE),
        }


def _rework_overlay_canonical_hashes(
    canonical_db_path: Path, paths: Mapping[str, Any],
) -> dict[str, str]:
    from . import source_graph as _source_graph

    canonical_hashes: dict[str, str] = {}
    conn = _source_graph.connect(canonical_db_path, read_only=True)
    try:
        ordered = tuple(sorted(paths))
        for offset in range(0, len(ordered), 400):
            batch = ordered[offset:offset + 400]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT file_path, source_hash FROM files WHERE file_path IN ({placeholders})",
                batch,
            ).fetchall()
            canonical_hashes.update({str(row[0]): str(row[1]) for row in rows})
    finally:
        conn.close()
    return canonical_hashes


def _observe_rework_overlay_entries(
    ctx: WorkerToolContext,
    entries: Mapping[str, Mapping[str, Any]],
    canonical_hashes: Mapping[str, str],
) -> tuple[_ReworkOverlayObservation, ...]:
    """Path-check, materialize, read, hash and admit every packet entry."""

    repo_root = ctx.repo.resolve()
    observations: list[_ReworkOverlayObservation] = []
    for relative in sorted(entries):
        entry = entries[relative]
        raw_path = ctx.repo / relative
        resolved = raw_path.resolve(strict=False)
        if not resolved.is_relative_to(repo_root):
            raise WorkerToolError(f"rework_overlay_path_escapes_workspace:{relative}")
        if raw_path.is_symlink():
            raise WorkerToolError(f"rework_overlay_path_symlink:{relative}")
        if entry.get("deleted") is True:
            observations.append(_ReworkOverlayObservation(
                relative, resolved, True, "", None, None, "", "",
            ))
            continue
        expected_hash = str(entry.get("sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise WorkerToolError(f"rework_packet_file_hash_invalid:{relative}")
        sealed = _sealed_rework_overlay_bytes(entry, relative)
        if sealed is not None and not resolved.exists():
            materialize_rework_overlay_sealed_files(
                ctx.repo, {"files": [entry]}, allowed_writes=ctx.allowed_writes,
            )
            resolved = raw_path.resolve(strict=False)
        if not resolved.exists():
            if sealed is None:
                observations.append(_ReworkOverlayObservation(
                    relative, resolved, False, expected_hash, None, None, "", "",
                ))
                continue
            raise WorkerToolError(f"rework_overlay_file_missing:{relative}")
        if not resolved.is_file():
            raise WorkerToolError(f"rework_overlay_path_not_file:{relative}")
        observed = resolved.read_bytes()
        observed_hash = hashlib.sha256(observed).hexdigest()
        admission = _admit_rework_overlay_observation(
            relative=relative,
            expected_hash=expected_hash,
            observed_hash=observed_hash,
            has_sealed=sealed is not None,
            allowed_writes=ctx.allowed_writes,
            canonical_hash=canonical_hashes.get(relative),
        )
        observations.append(_ReworkOverlayObservation(
            relative, resolved, False, expected_hash, sealed, observed,
            observed_hash, admission,
        ))
    return tuple(observations)


def _rework_overlay_view_cache_key(
    ctx: WorkerToolContext,
    packet: Mapping[str, Any],
    canonical_db_path: Path,
    canonical_hashes: Mapping[str, str],
    observations: Sequence[_ReworkOverlayObservation],
    build_revision: str,
) -> str:
    """Digest every input the prepared view is a function of.

    The whole packet (identity fields and sealed bytes), the worktree root,
    ``allowed_writes``, the canonical database and its hashes for the packet
    paths, the build revision and each entry's resolved path, admission and
    observed sha256: change any one and the view is rebuilt.
    """

    return hashlib.sha256(json.dumps(
        {
            "packet": packet,
            "repo": str(ctx.repo.resolve()),
            "allowed_writes": list(ctx.allowed_writes),
            "canonical_db": str(canonical_db_path),
            "canonical_hashes": dict(canonical_hashes),
            "build_revision": build_revision,
            "files": [
                [
                    item.relative, str(item.resolved), item.deleted,
                    item.admission, item.observed_hash,
                ]
                for item in observations
            ],
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")).hexdigest()


_LIVE_OVERLAY_PACKET: Mapping[str, Any] = {"canonical_digest": "worker_live_overlay"}
# How many unserved live paths a reply names.  The count is exact except after
# a ``scan_limit`` stop: that one entry stands for every file left unexamined.
_LIVE_OVERLAY_NAMED_OVERFLOW = 20
# How many files beneath ``allowed_writes`` one live-overlay walk examines
# (changed or not); hitting it is reported as ``scan_limit:<n>:<pattern>``.
_LIVE_OVERLAY_SCAN_LIMIT = 4096


def _live_overlay_enabled(ctx: WorkerToolContext) -> bool:
    """A worker with its own isolated worktree and paths it may write.

    A context whose worktree IS the indexed repository (the manager, local
    tools) has no delta the canonical index cannot already see.
    """

    if not ctx.allowed_writes or ctx.source_graph_binding_override is not None:
        return False
    try:
        return ctx.repo.resolve() != ctx.authority_repo.resolve()
    except OSError:
        return False


def _observe_live_worktree_files(
    ctx: WorkerToolContext,
    canonical_db_path: Path,
    exclude: frozenset[str],
) -> tuple[tuple[_ReworkOverlayObservation, ...], dict[str, str], tuple[str, ...], int]:
    """The worker's CURRENT changed/untracked files beneath ``allowed_writes``.

    Returns ``(observations, canonical_hashes, named_unserved, unserved_count)``.
    Every regular, non-private file an ``allowed_writes`` entry names (exact
    path, directory or glob) whose bytes differ from the canonical index row --
    or that has none, i.e. a file the worker just created -- becomes an
    ``authorized_overlay`` observation keyed by its content sha256, so an edit
    moves the view cache key.  Bounded by ``MAX_REWORK_OVERLAY_FILES`` files and
    ``MAX_REWORK_OVERLAY_PACKET_BYTES`` changed bytes; a path past either limit
    or unreadable is counted and named (``live_overflow``), never silently
    dropped.  ``exclude`` (rework packet paths) keeps packet admission the sole
    authority for those.  A deletion is not shadowed: a sparse worktree cannot
    tell a deleted file from one never materialized.
    """

    from . import private_repository_paths

    root = ctx.repo.resolve()
    candidates: dict[str, Path] = {}
    named: list[str] = []
    unserved = 0
    scan_limited = False

    def _unserved(relative: str) -> None:
        nonlocal unserved
        unserved += 1
        if len(named) < _LIVE_OVERLAY_NAMED_OVERFLOW:
            named.append(relative)

    # 1. Collect the candidate paths.  The walk has its OWN bound
    # (``_LIVE_OVERLAY_SCAN_LIMIT``), independent of the overlay file cap, so a
    # directory entry full of unchanged files cannot crowd out a new one; when
    # the walk bound is hit the reply names it instead of implying completeness.
    patterns = sorted({
        _normalize_source_graph_target(str(item)).strip("/")
        for item in ctx.allowed_writes
    })
    for pattern in patterns:
        if scan_limited:
            break
        pure = PurePosixPath(pattern)
        if (
            not pattern or pure.is_absolute() or ".." in pure.parts
            or private_repository_paths.is_private_read_path(pattern)
        ):
            continue
        try:
            if any(ch in pattern for ch in "*?["):
                matches: Any = root.glob(pattern)
            else:
                exact = root / Path(*pure.parts)
                if exact.is_symlink():
                    continue
                matches = (
                    exact.rglob("*") if exact.is_dir()
                    else ([exact] if exact.is_file() else [])
                )
            for match in matches:
                try:
                    relative = match.relative_to(root).as_posix()
                except ValueError:
                    continue
                if (
                    relative in exclude or relative in candidates
                    or private_repository_paths.is_private_read_path(relative)
                    or match.is_symlink() or not match.is_file()
                ):
                    continue
                if len(candidates) >= _LIVE_OVERLAY_SCAN_LIMIT:
                    scan_limited = True
                    _unserved(f"scan_limit:{_LIVE_OVERLAY_SCAN_LIMIT}:{pattern}")
                    break
                candidates[relative] = match
        except OSError:
            _unserved(pattern)
    if not candidates:
        return (), {}, tuple(named), unserved

    # 2. Hash against the canonical rows; 3. cap only CHANGED or NEW files.
    canonical_hashes = _rework_overlay_canonical_hashes(canonical_db_path, candidates)
    observations: list[_ReworkOverlayObservation] = []
    total = 0
    for relative in sorted(candidates):
        try:
            resolved = candidates[relative].resolve(strict=True)
            if not resolved.is_relative_to(root) or not resolved.is_file():
                _unserved(relative)
                continue
            data = resolved.read_bytes()
        except (OSError, RuntimeError):
            _unserved(relative)
            continue
        digest = hashlib.sha256(data).hexdigest()
        if canonical_hashes.get(relative) == digest:
            continue
        if (
            len(observations) >= MAX_REWORK_OVERLAY_FILES
            or total + len(data) > MAX_REWORK_OVERLAY_PACKET_BYTES
        ):
            _unserved(relative)
            continue
        total += len(data)
        observations.append(_ReworkOverlayObservation(
            relative, resolved, False, digest, None, data, digest,
            "authorized_overlay",
        ))
    return tuple(observations), canonical_hashes, tuple(named), unserved


def _prepare_rework_overlay_view(
    ctx: WorkerToolContext,
    canonical_db_path: Path,
    *,
    build_revision: str,
) -> _ReworkOverlayView | None:
    """Extract packet-bound files plus the worker's live worktree delta.

    Packet entries come from sealed bytes or digest-bound hashes; on top of
    them (or alone, for a first-launch worker) every changed/untracked file
    beneath ``allowed_writes`` (``_observe_live_worktree_files``).  Admission
    runs on every call; the extracted view is reused from
    ``_REWORK_OVERLAY_VIEW_CACHE`` only while every keyed input is unchanged.
    """

    packet = ctx.rework_overlay_packet
    live = _live_overlay_enabled(ctx)
    if packet is None and not live:
        return None

    entries = _build_rework_overlay_map(packet) if packet is not None else {}
    canonical_hashes = (
        _rework_overlay_canonical_hashes(canonical_db_path, entries) if entries else {}
    )
    observations: tuple[_ReworkOverlayObservation, ...] = (
        _observe_rework_overlay_entries(ctx, entries, canonical_hashes)
        if entries else ()
    )
    live_observations, live_hashes, named, unserved = (
        _observe_live_worktree_files(ctx, canonical_db_path, frozenset(entries))
        if live else ((), {}, (), 0)
    )
    if not live_observations and not unserved:
        if packet is None:
            return None
        if not entries:
            return _ReworkOverlayView({}, frozenset(), str(packet["canonical_digest"]))
    canonical_hashes = {**canonical_hashes, **live_hashes}
    observations = (*observations, *live_observations)
    keyed_packet: Mapping[str, Any] = (
        packet if packet is not None and not live
        else {"packet": packet, "live_unserved": [unserved, list(named)]}
    )
    key = _rework_overlay_view_cache_key(
        ctx, keyed_packet, canonical_db_path, canonical_hashes, observations,
        build_revision,
    )
    cached = _rework_overlay_view_cache_get(key)
    if cached is not None:
        return cached
    view = _build_rework_overlay_view(
        ctx, packet if packet is not None else _LIVE_OVERLAY_PACKET,
        observations, canonical_hashes, build_revision=build_revision,
        live_paths=frozenset(item.relative for item in live_observations),
        live_overflow=named, live_overflow_count=unserved,
    )
    # The build re-reads each file from disk, so a write racing it would be
    # cached under the pre-write hash; store only when every file still matches.
    if all(
        item.observed is None
        or _rework_overlay_file_sha256(item.resolved) == item.observed_hash
        for item in observations
    ):
        _rework_overlay_view_cache_store(key, view)
    return view


def _rework_overlay_file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _build_rework_overlay_view(
    ctx: WorkerToolContext,
    packet: Mapping[str, Any],
    observations: Sequence[_ReworkOverlayObservation],
    canonical_hashes: Mapping[str, str],
    *,
    build_revision: str,
    live_paths: frozenset[str] = frozenset(),
    live_overflow: tuple[str, ...] = (),
    live_overflow_count: int = 0,
) -> _ReworkOverlayView:
    from . import source_graph_ast as _source_graph_ast

    repo_root = ctx.repo.resolve()
    changed: dict[str, Any] = {}
    deleted: set[str] = set()
    sealed_sources: dict[str, str] = {}
    digest_refs: dict[str, str] = {}
    authorized_sources: dict[str, str] = {}
    authorized_digests: dict[str, str] = {}
    repair_evidence: dict[str, Mapping[str, str]] = {}
    snapshot_rows: list[dict[str, str | bool]] = []
    for item in observations:
        relative = item.relative
        if item.deleted:
            deleted.add(relative)
            snapshot_rows.append({"path": relative, "deleted": True})
            continue
        expected_hash = item.expected_hash
        if item.sealed is not None:
            sealed_sources[relative] = item.sealed.decode("utf-8", errors="replace")
        if item.observed is None:
            digest_refs[relative] = expected_hash
            snapshot_rows.append({"path": relative, "sha256": expected_hash})
            continue
        observed_hash = item.observed_hash
        if item.admission == "authorized_overlay":
            authorized_sources[relative] = item.observed.decode(
                "utf-8", errors="replace",
            )
            authorized_digests[relative] = observed_hash
            snapshot_rows.append({
                "path": relative,
                "sha256": expected_hash,
                "observed_sha256": observed_hash,
            })
        else:
            snapshot_rows.append({"path": relative, "sha256": observed_hash})
        if item.sealed is None and item.admission != "authorized_overlay":
            digest_refs[relative] = expected_hash
            continue
        if canonical_hashes.get(relative) == observed_hash:
            continue
        extraction = _source_graph_ast.extract_file(
            repo_root, item.resolved, build_revision=build_revision,
        )
        if extraction.status not in _REWORK_OVERLAY_EVIDENCE_ONLY:
            if relative not in live_paths:
                raise WorkerToolError(
                    f"rework_overlay_extract_failed:{relative}:{extraction.status}"
                )
            # A live file mid-edit must not refuse every query: it is served
            # digest-bound (named in ``digest_bound_paths``), never dropped.
            digest_refs[relative] = observed_hash
            continue
        if extraction.status == _REWORK_OVERLAY_DIGEST_ONLY_STATUS:
            digest_refs[relative] = observed_hash
            continue
        if extraction.status == _REWORK_OVERLAY_REPAIR_EVIDENCE_STATUS:
            repair_evidence[relative] = {
                "path": relative,
                "pinned_sha256": expected_hash,
                "observed_sha256": observed_hash,
                "parse_status": extraction.status,
                "provenance": "request_scoped_rework_overlay",
            }
            continue
        changed[relative] = extraction

    snapshot: dict[str, Any] = {
        "packet": packet["canonical_digest"], "files": snapshot_rows,
    }
    if live_overflow_count:
        snapshot["live_overflow"] = [live_overflow_count, list(live_overflow)]
    snapshot_sha256 = hashlib.sha256(json.dumps(
        snapshot,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()
    return _ReworkOverlayView(
        changed, frozenset(deleted), snapshot_sha256,
        sealed_sources, digest_refs, authorized_sources, authorized_digests,
        repair_evidence, live_paths, live_overflow, live_overflow_count,
    )


def _drop_shadowed_source_graph_rows(value: Any, shadowed: frozenset[str]) -> Any:
    """Remove canonical rows and path lists owned by the request-local overlay."""

    if isinstance(value, list):
        rows = []
        for item in value:
            if isinstance(item, str) and item in shadowed:
                continue
            filtered = _drop_shadowed_source_graph_rows(item, shadowed)
            if filtered is not None:
                rows.append(filtered)
        return rows
    if not isinstance(value, dict):
        return value
    file_path = str(value.get("file_path") or value.get("file") or "")
    if file_path in shadowed:
        return None
    return {
        key: filtered
        for key, item in value.items()
        if (filtered := _drop_shadowed_source_graph_rows(item, shadowed)) is not None
    }


def _overlay_entity_match(extraction: Any, entity: Any, source: str) -> dict[str, Any]:
    return {
        "kind": entity.kind,
        "name": entity.name,
        "qualname": entity.qualname,
        "file_path": entity.file_path,
        "line_start": entity.line_start,
        "line_end": entity.line_end,
        "signature": entity.signature,
        "evidence_label": entity.evidence_label,
        "confidence": entity.confidence,
        "source_hash": extraction.source_hash,
        "build_revision": entity.build_revision,
        "freshness": {
            "state": "worktree_overlay",
            "indexed_source_hash": extraction.source_hash,
            "disk_source_hash": extraction.source_hash,
        },
        "source": source,
        "provenance": "request_scoped_worktree",
    }


def _rerank_overlay_focus_rows(
    canonical_rows: Any,
    view: _ReworkOverlayView,
    shadowed: frozenset[str],
    overlay_matches: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The canonical focus ranking with the overlay's changed files re-ranked in.

    Every canonical row keeps its rank. A row in an unshadowed file is kept
    (its nested shadowed rows dropped, as before). A row in a changed file is
    replaced AT THAT RANK by the same symbol extracted from the worktree bytes
    -- matched by qualname, else by kind and name -- unless the all-token
    overlay pass already emitted it. A row whose symbol the overlay no longer
    has, or whose file is deleted, digest-bound or repair evidence, is dropped:
    stale canonical bytes are never served for a shadowed file. So a focus
    query that ranks canonically cannot read as zero merely because the
    overlay's all-token filter is stricter than the canonical ranking.
    """

    emitted = {
        (
            str(row.get("file_path") or ""),
            str(row.get("qualname") or ""),
            str(row.get("line_start") or ""),
        )
        for row in overlay_matches
    }
    ranked: list[dict[str, Any]] = []
    for row in canonical_rows if isinstance(canonical_rows, list) else []:
        if not isinstance(row, dict):
            continue
        file_path = str(row.get("file_path") or row.get("file") or "")
        if file_path not in shadowed:
            filtered = _drop_shadowed_source_graph_rows(row, shadowed)
            if isinstance(filtered, dict):
                ranked.append(filtered)
            continue
        extraction = view.changed.get(file_path)
        if extraction is None:
            continue
        qualname = str(row.get("qualname") or "")
        name = str(row.get("name") or "")
        kind = str(row.get("kind") or "")
        entity = next(
            (
                item for item in extraction.entities
                if qualname and item.qualname == qualname
                and (file_path, item.qualname, str(item.line_start)) not in emitted
            ),
            None,
        ) or next(
            (
                item for item in extraction.entities
                if name and item.name == name and item.kind == kind
                and (file_path, item.qualname, str(item.line_start)) not in emitted
            ),
            None,
        )
        if entity is None:
            continue
        emitted.add((file_path, entity.qualname, str(entity.line_start)))
        text = view.authorized_sources.get(file_path)
        if text is None:
            text = view.sealed_sources.get(file_path)
        if text is None:
            raise WorkerToolError(f"rework_overlay_sealed_source_missing:{file_path}")
        lines = _ast_source_lines(text)
        start = max(0, int(entity.line_start) - 1)
        end = max(start, int(entity.line_end))
        ranked.append(
            _overlay_entity_match(extraction, entity, "\n".join(lines[start:end]))
        )
    return ranked


def _merge_rework_overlay_payload(
    ctx: WorkerToolContext,
    payload: dict[str, Any],
    view: _ReworkOverlayView | None,
    *,
    mode: str,
    query: str,
    target: str | None,
    budget: int,
    file_line_range: tuple[int, int] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Compose a canonical query result with a small in-memory worktree delta."""

    if view is None or (
        not view.changed and not view.deleted and not view.digest_refs
        and not view.authorized_digests and not view.repair_evidence
        and not view.live_overflow_count
    ):
        return payload, False
    shadowed = frozenset((
        *view.changed.keys(), *view.deleted, *view.digest_refs,
        *view.authorized_digests, *view.repair_evidence.keys(),
    ))
    merged = _drop_shadowed_source_graph_rows(payload, shadowed)
    if not isinstance(merged, dict):
        merged = {}

    query_lower = query.casefold()
    query_tokens = tuple(
        token for token in re.split(r"[^a-zA-Z0-9_]+", query_lower) if token
    )
    overlay_matches: list[dict[str, Any]] = []
    overlay_contexts: list[dict[str, Any]] = []
    for relative, extraction in sorted(view.changed.items()):
        text = view.authorized_sources.get(relative)
        if text is None:
            text = view.sealed_sources.get(relative)
        if text is None:
            raise WorkerToolError(f"rework_overlay_sealed_source_missing:{relative}")
        lines = _ast_source_lines(text)
        if mode == "file":
            requested = target or query
            if requested != relative:
                continue
            file_row = {
                "file_path": relative,
                "language": extraction.language,
                "status": extraction.status,
                "source_hash": extraction.source_hash,
                "build_revision": (
                    extraction.entities[0].build_revision
                    if extraction.entities else "worktree_overlay"
                ),
                "kind": "file",
                "name": Path(relative).name,
                "qualname": relative,
                "line_start": 1,
                "line_end": 1,
                "provenance": "request_scoped_worktree",
            }
            overlay_matches.append(file_row)
            context_base = {
                "found": True,
                "file": file_row,
            }
            from . import source_graph as _source_graph_mod

            if file_line_range is None:
                source_preview = text[:4096]
                preview_fields = {
                    "source_preview": source_preview,
                    "source_preview_bytes": len(source_preview.encode("utf-8")),
                    # Cut by characters, so judged by characters: a short
                    # multibyte file is whole and earns no next window.
                    "source_preview_truncated": len(source_preview) < len(text),
                }
                overlay_contexts.append({
                    **context_base,
                    **preview_fields,
                    **_source_graph_mod.next_file_window_fields(relative, preview_fields),
                })
            else:
                overlay_contexts.append({
                    **context_base,
                    **_source_graph_mod.ranged_text_preview(
                        text, file_line_range,
                    ),
                })
            continue
        if mode == "bodygrep":
            # NF-2026-02441: canonical bodygrep scopes a target to the exact path or
            # its directory prefix (``file_path = t OR file_path LIKE t/%``); reuse the
            # owner's component-wise twin rather than an equality test.
            from . import source_graph as _source_graph_mod

            if target is not None:
                scope = str(target).strip().replace("\\", "/").strip("/")
                prefixed = payload.get("target_match") == "name_prefix" and relative.startswith(scope)
                if not prefixed and not _source_graph_mod._row_under_include_roots(relative, (scope,)):
                    continue
            for line_number, line in enumerate(lines, 1):
                if query_lower in line.casefold():
                    overlay_matches.append({
                        "kind": "body_match",
                        "name": query,
                        "qualname": f"{relative}:{line_number}",
                        "file_path": relative,
                        "line_start": line_number,
                        "line_end": line_number,
                        "signature": line.strip(),
                        "source_hash": extraction.source_hash,
                        "provenance": "request_scoped_worktree",
                    })
            continue
        for entity in extraction.entities:
            haystack = " ".join(
                (entity.name, entity.qualname, entity.signature)
            ).casefold()
            exact = query_lower in {entity.name.casefold(), entity.qualname.casefold()}
            if mode == "function" and entity.kind not in {"function", "method"}:
                continue
            if mode == "class" and entity.kind not in {"class", "struct", "enum"}:
                continue
            if mode in {"body", "function", "class"} and not exact:
                continue
            # ``slice`` names a symbol too: an overlay-only symbol (a file the
            # worker just created) must resolve there as well (NF-2026-02363).
            if mode in {"focus", "symbols", "slice"} and not all(
                token in haystack for token in query_tokens
            ):
                continue
            if mode not in {"body", "function", "class", "focus", "symbols", "slice"}:
                continue
            start = max(0, int(entity.line_start) - 1)
            end = max(start, int(entity.line_end))
            overlay_matches.append(
                _overlay_entity_match(
                    extraction, entity, "\n".join(lines[start:end]),
                )
            )

    for relative, digest in sorted(view.digest_refs.items()):
        if mode == "file":
            requested = target or query
            if requested != relative:
                continue
        elif mode not in {"focus", "symbols"}:
            continue
        elif query_tokens and not all(
            token in relative.casefold() for token in query_tokens
        ):
            continue
        overlay_matches.append({
            "file_path": relative,
            "kind": "file",
            "name": Path(relative).name,
            "qualname": relative,
            "source_hash": digest,
            "status": "file_evidence_only",
            "line_start": 1,
            "line_end": 1,
            "provenance": "digest_bound_reference",
        })

    for relative, evidence in sorted(view.repair_evidence.items()):
        if mode == "file":
            requested = target or query
            if requested != relative:
                continue
        elif mode not in {"focus", "symbols"}:
            continue
        elif query_tokens and not all(
            token in relative.casefold() for token in query_tokens
        ):
            continue
        overlay_matches.append({
            "file_path": relative,
            "kind": "file",
            "name": Path(relative).name,
            "qualname": relative,
            "source_hash": evidence["observed_sha256"],
            "pinned_sha256": evidence["pinned_sha256"],
            "observed_sha256": evidence["observed_sha256"],
            "status": "file_evidence_only",
            "parse_status": evidence["parse_status"],
            "line_start": 1,
            "line_end": 1,
            "provenance": evidence["provenance"],
        })

    overlay_matches.sort(key=lambda row: (
        str(row.get("file_path") or ""),
        int(row.get("line_start") or 0),
        str(row.get("qualname") or row.get("name") or ""),
    ))
    existing = merged.get("matches")
    canonical_matches = existing if isinstance(existing, list) else []
    if mode == "focus":
        canonical_matches = _rerank_overlay_focus_rows(
            payload.get("matches"), view, shadowed, overlay_matches,
        )
    merged["matches"] = (overlay_matches + canonical_matches)[:budget]
    merged["candidate_files"] = sorted({
        str(row.get("file_path") or "")
        for row in merged["matches"]
        if isinstance(row, dict) and str(row.get("file_path") or "")
    })
    if overlay_contexts:
        overlay_paths = {ctx["file"]["file_path"] for ctx in overlay_contexts}
        canonical_contexts = merged.get("contexts")
        kept_contexts = [
            row for row in canonical_contexts
            if not (isinstance(row, dict) and row.get("file_path") in overlay_paths)
        ] if isinstance(canonical_contexts, list) else []
        merged["contexts"] = overlay_contexts + kept_contexts
    # Overlay rows already lead ``matches``; focus carries its per-symbol
    # metrics on the match rows now (no ``ranked_symbols`` projection).
    packet = ctx.rework_overlay_packet or {}
    merged["overlay"] = {
        "authority_source": "rework_overlay",
        "provenance": "request_scoped_worktree",
        "predecessor_task_id": str(packet.get("predecessor_task_id") or ""),
        "predecessor_request_id": str(packet.get("predecessor_request_id") or ""),
        "snapshot_sha256": view.snapshot_sha256,
        "changed_paths": sorted(view.changed),
        "deleted_paths": sorted(view.deleted),
        "digest_bound_paths": sorted(view.digest_refs),
        "authorized_overlay_paths": sorted(view.authorized_digests),
        "authorized_overlay_digests": dict(view.authorized_digests),
        "repair_evidence_paths": sorted(view.repair_evidence),
        "repair_evidence": {
            path: dict(evidence)
            for path, evidence in sorted(view.repair_evidence.items())
        },
    }
    if view.live_paths or view.live_overflow_count:
        # The worker's own current delta beneath allowed_writes (NF-2026-02363);
        # anything past the overlay file/byte limits is named, never dropped.
        if ctx.rework_overlay_packet is None:
            merged["overlay"]["authority_source"] = "worker_live_overlay"
        merged["overlay"]["live_worktree_paths"] = sorted(view.live_paths)
        if view.live_overflow_count:
            merged["overlay"]["live_overflow"] = {
                "count": view.live_overflow_count,
                "paths": list(view.live_overflow),
                "max_files": MAX_REWORK_OVERLAY_FILES,
                "max_bytes": MAX_REWORK_OVERLAY_PACKET_BYTES,
            }
    if mode in {"body", "function", "class"}:
        merged["freshness"] = "worktree_overlay" if overlay_matches else "no_match"
    return merged, True


def _apply_rework_overlay_query(
    ctx: WorkerToolContext,
    mode: str,
    query: str,
    target: str | None,
    budget: int,
    *,
    canonical_payload: dict[str, Any] | None = None,
    view: _ReworkOverlayView | None = None,
) -> Any:
    """Production overlay seam; the legacy direct probe remains test-compatible."""

    if canonical_payload is not None:
        from . import source_graph as _source_graph_mod

        return _merge_rework_overlay_payload(
            ctx, canonical_payload, view,
            mode=mode, query=query, target=target, budget=budget,
            file_line_range=(
                _source_graph_mod.parse_file_line_range(query)
                if mode == "file" and target
                else None
            ),
        )
    if not ctx.rework_overlay_packet or target is None:
        return None
    entry = _build_rework_overlay_map(ctx.rework_overlay_packet).get(target)
    if entry is None:
        return None
    if entry.get("deleted") is True:
        return {"ok": False, "reason": "file_deleted_by_rework_overlay"}
    encoded = entry.get("content_base64")
    if encoded is None:
        return {
            "ok": True, "overlay": True, "mode": mode, "query": query,
            "target": target, "source_hash": str(entry.get("sha256") or ""),
            "matches": [], "candidate_files": [],
        }
    import base64
    content = base64.b64decode(str(encoded), validate=True).decode(
        "utf-8", errors="replace",
    )
    return {
        "ok": True, "overlay": True, "mode": mode, "query": query,
        "target": target, "source_hash": str(entry.get("sha256") or ""),
        "source_preview": content[:8192],
        "source_preview_truncated": len(content) > 8192,
    }


# ---------------------------------------------------------------------------
# Signed outer-pagination continuation (NF-2026-00510)
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class _ContinuationEntry:
    canonical_bytes: bytes
    created_at: float
    content_sha256: str
    bind: tuple[tuple[str, str], ...]
    meta: dict[str, Any]
    chunk_size: int
    page_count: int
    # Identity/index/evidence block for the ledger row of every continuation
    # page; it is no longer part of the model-facing ``meta`` (source_graph-3).
    ledger_meta: dict[str, Any] = field(default_factory=dict)


_CONTINUATION_STORE: dict[str, _ContinuationEntry] = {}
_CONTINUATION_RETAINED_BYTES = 0
_CONTINUATION_LOCK = threading.Lock()
# Process-local signing secret.  HMAC-authenticates cursors without depending
# on the per-request audit key (which manager contexts do not carry).  It never
# leaves the process, so a cursor is unforgeable but not portable across
# processes -- exactly the bounded, process-local lifetime this feature needs.
_CONTINUATION_HMAC_KEY: bytes = secrets.token_bytes(32)


def _continuation_bind(
    ctx: WorkerToolContext,
    *,
    mode: str,
    query: str,
    target: str | None,
    budget: int,
    bundle_type: str,
    workflow_stage: str,
    content_sha256: str,
    index_identity: Mapping[str, str],
    authority_source: str,
    authority_state: str,
    authority_repo: str,
    packet_sha256: str,
    target_request_id: str,
    target_task_id: str,
) -> tuple[tuple[str, str], ...]:
    """The exact immutable authority a continuation cursor is bound to."""
    return (
        ("task_id", str(ctx.task_id)),
        ("request_id", str(ctx.request_id)),
        ("repo", str(authority_repo)),
        ("mode", mode),
        ("query", query),
        ("target", target or ""),
        ("budget", str(budget)),
        ("bundle_type", bundle_type),
        ("workflow_stage", workflow_stage),
        ("authority_source", authority_source),
        ("authority_state", authority_state),
        ("index_revision", str(index_identity["build_revision"])),
        ("index_finished_at", str(index_identity["finished_at"])),
        ("packet_sha256", packet_sha256),
        ("target_request_id", target_request_id),
        ("target_task_id", target_task_id),
        ("content_sha256", content_sha256),
    )


def _continuation_sign(body: str) -> str:
    return hmac.new(
        _CONTINUATION_HMAC_KEY, body.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _encode_continuation_cursor(fields: dict[str, Any]) -> str:
    body = json.dumps(
        fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    token = {**fields, "hmac_sha256": _continuation_sign(body)}
    return base64.urlsafe_b64encode(
        json.dumps(
            token, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).decode("ascii")


def _decode_continuation_cursor(cursor: str) -> dict[str, Any] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        decoded = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(decoded, dict):
        return None
    presented = decoded.get("hmac_sha256")
    if not isinstance(presented, str) or len(presented) != 64:
        return None
    fields = {key: value for key, value in decoded.items() if key != "hmac_sha256"}
    body = json.dumps(
        fields, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    if not hmac.compare_digest(_continuation_sign(body), presented):
        return None
    return fields


def _continuation_evict_for(needed: int) -> None:
    """Evict oldest entries until count and retained-byte bounds both hold."""
    global _CONTINUATION_RETAINED_BYTES
    while _CONTINUATION_STORE and (
        len(_CONTINUATION_STORE) >= SOURCE_GRAPH_CONTINUATION_MAX_ENTRIES
        or _CONTINUATION_RETAINED_BYTES + needed > SOURCE_GRAPH_CONTINUATION_MAX_BYTES
    ):
        oldest_id = min(
            _CONTINUATION_STORE,
            key=lambda store_id: _CONTINUATION_STORE[store_id].created_at,
        )
        entry = _CONTINUATION_STORE.pop(oldest_id)
        _CONTINUATION_RETAINED_BYTES -= len(entry.canonical_bytes)


def _continuation_put(
    *,
    canonical_bytes: bytes,
    content_sha256: str,
    bind: tuple[tuple[str, str], ...],
    meta: dict[str, Any],
    store_id: str | None = None,
    chunk_size: int | None = None,
    page_count: int | None = None,
    ledger_meta: dict[str, Any] | None = None,
) -> str | None:
    """Store one pageable response and return its bounded store identifier."""
    global _CONTINUATION_RETAINED_BYTES
    if len(canonical_bytes) > SOURCE_GRAPH_CONTINUATION_MAX_BYTES:
        return None
    if chunk_size is None:
        chunk_size = max(1, len(canonical_bytes))
    if page_count is None:
        page_count = len(_continuation_page_bounds(canonical_bytes, chunk_size))
    if chunk_size <= 0 or page_count <= 0:
        return None
    with _CONTINUATION_LOCK:
        _continuation_evict_for(len(canonical_bytes))
        if store_id is None:
            while True:
                store_id = secrets.token_hex(16)
                if store_id not in _CONTINUATION_STORE:
                    break
        elif store_id in _CONTINUATION_STORE:
            return None
        _CONTINUATION_STORE[store_id] = _ContinuationEntry(
            canonical_bytes=canonical_bytes,
            created_at=time.time(),
            content_sha256=content_sha256,
            bind=bind,
            meta=meta,
            chunk_size=chunk_size,
            page_count=page_count,
            ledger_meta=dict(ledger_meta or {}),
        )
        _CONTINUATION_RETAINED_BYTES += len(canonical_bytes)
    return store_id


def _continuation_fetch(store_id: str) -> _ContinuationEntry | None:
    """Return a live, unexpired entry or evict it and fail closed."""
    global _CONTINUATION_RETAINED_BYTES
    with _CONTINUATION_LOCK:
        entry = _CONTINUATION_STORE.get(store_id)
        if entry is None:
            return None
        if time.time() - entry.created_at > SOURCE_GRAPH_CONTINUATION_TTL_SECONDS:
            _CONTINUATION_STORE.pop(store_id, None)
            _CONTINUATION_RETAINED_BYTES -= len(entry.canonical_bytes)
            return None
    return entry


def _continuation_remove(store_id: str) -> None:
    """Drop a fully-consumed entry and reclaim its exact retained bytes."""
    global _CONTINUATION_RETAINED_BYTES
    with _CONTINUATION_LOCK:
        entry = _CONTINUATION_STORE.pop(store_id, None)
        if entry is not None:
            _CONTINUATION_RETAINED_BYTES -= len(entry.canonical_bytes)


def _continuation_clear() -> None:
    """Test seam: drop every entry and reset retained-byte accounting."""
    global _CONTINUATION_RETAINED_BYTES
    with _CONTINUATION_LOCK:
        _CONTINUATION_STORE.clear()
        _CONTINUATION_RETAINED_BYTES = 0


def _payload_internal_truncation(payload: Any) -> bool:
    """Report only payload loss, never wrapper response size.

    Payload loss is the engine truncating, the engine signalling a
    continuation cursor, or the wrapper's structure-aware fit dropping
    evidence -- the fit declares itself through the payload's own
    ``truncated`` flag and names what it dropped in ``fit_dropped``.
    Response size alone is outer pagination, reported separately.
    """
    if not isinstance(payload, dict):
        return False
    if bool(payload.get("truncated")) or bool(payload.get("scan_truncated")):
        return True
    # NF-2026-01059: a bodygrep page that names itself "incomplete" (e.g. an
    # oversized file was skipped) is payload loss too, matching result_state.
    if payload.get("result_state") == "incomplete":
        return True
    return payload.get("next_cursor") not in (None, "")


def _canonical_json_bytes(name: str, text: str) -> bytes:
    """Return the exact ordered canonical JSON bytes for one tool payload."""
    start = text.find("{")
    if start < 0:
        raise WorkerToolError(f"tool_malformed_json:{name}:missing_object")
    prefix = text[:start].strip()
    if prefix and not prefix.startswith("[*] Language:"):
        raise WorkerToolError(f"tool_malformed_json:{name}:unexpected_prefix")
    try:
        payload = json.loads(text[start:])
    except json.JSONDecodeError as exc:
        raise WorkerToolError(f"tool_malformed_json:{name}:{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise WorkerToolError(f"tool_malformed_json:{name}:object_required")
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


_ELIDED_MARKER = "_elided"
_ELIDED_DEFAULT_KEY = "_elided_default"


def _elide_default_row_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Drop per-row fields that equal their universal default so a manager
    reply stops paying wire bytes for data the schema already implies; any
    value that differs from the default is always kept verbatim. The dropped
    fields are recorded as letter codes under ``_ELIDED_MARKER`` so
    ``_reapply_elided_row_defaults`` restores exactly them and nothing else
    (``_reapply(_elide(row)) == row`` for every row)."""
    elided = dict(row)
    code = ""
    confidence = elided.get("confidence")
    if type(confidence) is float and confidence == 1.0:
        del elided["confidence"]
        code += "c"
    if elided.get("evidence_label") == "EXTRACTED":
        del elided["evidence_label"]
        code += "e"
    if elided.get("kind") == "body_match":
        del elided["kind"]
        code += "k"
    file_path = row.get("file_path")
    qualname = row.get("qualname")
    line_start = row.get("line_start")
    name = row.get("name")
    if isinstance(file_path, str) and isinstance(qualname, str):
        if type(line_start) is int and qualname == f"{file_path}:{line_start}":
            del elided["qualname"]
            code += "q"
        elif isinstance(name, str) and qualname == f"{file_path}.{name}":
            del elided["qualname"]
            code += "n"
    line_end = row.get("line_end")
    if type(line_start) is int and type(line_end) is int and line_end == line_start:
        del elided["line_end"]
        code += "l"
    freshness = row.get("freshness")
    source_hash = row.get("source_hash")
    if (
        isinstance(freshness, dict)
        and freshness.get("state") == "fresh"
        and isinstance(source_hash, str)
        and freshness.get("disk_source_hash") == source_hash
        and freshness.get("indexed_source_hash") == source_hash
    ):
        elided["freshness"] = {
            key: value for key, value in freshness.items()
            if key not in ("disk_source_hash", "indexed_source_hash")
        }
        code += "h"
    if code:
        elided[_ELIDED_MARKER] = code
    return elided


def _elide_default_fields_in_rows(rows: object) -> object:
    """Apply ``_elide_default_row_fields`` to each dict in a match/symbol list."""
    if not isinstance(rows, list):
        return rows
    return [
        _elide_default_row_fields(row) if isinstance(row, dict) else row
        for row in rows
    ]


def _compact_source_graph_content(payload: Any, envelope: Mapping[str, Any] | None = None) -> Any:
    """Presentation view of one canonical single-page payload: the same
    object with per-row default fields elided. ``canonical_bytes`` and
    ``content_sha256`` are always computed from the full, unelided payload
    and never from this view. The most common non-empty elision code is
    stored once under ``_ELIDED_DEFAULT_KEY``; a row carries its own marker
    only when its code differs (``""`` when nothing was elided). A standard
    bodygrep payload takes the lean form instead (NF-2026-03146)."""
    if not isinstance(payload, dict):
        return payload
    lean = lean_bodygrep.lean(payload, *lean_bodygrep.envelope_pair(envelope))
    if lean is not None:
        return lean
    compact = dict(payload)
    row_lists: list[list[Any]] = []
    for key in ("matches", "symbols"):
        if key in compact:
            compact[key] = _elide_default_fields_in_rows(compact[key])
            if isinstance(compact[key], list):
                row_lists.append(compact[key])
    contexts = compact.get("contexts")
    if isinstance(contexts, list):
        compact_contexts = []
        for context in contexts:
            if isinstance(context, dict) and isinstance(context.get("entities"), list):
                entities = _elide_default_fields_in_rows(context["entities"])
                row_lists.append(entities)
                context = {**context, "entities": entities}
            compact_contexts.append(context)
        compact["contexts"] = compact_contexts
    rows = [row for rows in row_lists for row in rows if isinstance(row, dict)]
    counts = collections.Counter(
        row[_ELIDED_MARKER] for row in rows if row.get(_ELIDED_MARKER)
    )
    if counts:
        default_code = counts.most_common(1)[0][0]
        compact[_ELIDED_DEFAULT_KEY] = default_code
        for row in rows:
            if row.get(_ELIDED_MARKER) == default_code:
                del row[_ELIDED_MARKER]
            elif _ELIDED_MARKER not in row:
                row[_ELIDED_MARKER] = ""
    return compact


def _continuation_cut(canonical_bytes: bytes, start: int, chunk_size: int) -> int:
    """End offset of the page starting at ``start``: at most ``chunk_size``
    bytes, moved back at most 3 bytes so the next page never begins inside a
    multi-byte UTF-8 sequence.  Bytes that are not UTF-8 keep the plain cut."""
    total = len(canonical_bytes)
    end = min(start + chunk_size, total)
    if end >= total:
        return total
    cut = end
    back = 0
    while back < 3 and cut > start + 1 and (canonical_bytes[cut] & 0xC0) == 0x80:
        cut -= 1
        back += 1
    if (canonical_bytes[cut] & 0xC0) == 0x80:
        return end
    return cut


def _continuation_page_bounds(
    canonical_bytes: bytes, chunk_size: int
) -> list[tuple[int, int]]:
    """Every page's ``(start, end)`` byte offsets, in order, covering the
    canonical bytes exactly once."""
    bounds: list[tuple[int, int]] = []
    start = 0
    total = len(canonical_bytes)
    while start < total:
        end = _continuation_cut(canonical_bytes, start, chunk_size)
        bounds.append((start, end))
        start = end
    return bounds


def _continuation_page_result(
    *,
    store_id: str,
    page_index: int,
    start: int,
    meta: dict[str, Any],
    canonical_bytes: bytes,
    chunk_size: int,
    page_count: int,
    content_sha256: str,
) -> tuple[dict[str, Any], int]:
    """Render the page beginning at byte ``start`` (UTF-8 text when the page
    bytes are valid UTF-8, else base64) and mint the next cursor, carrying the
    next page's byte offset, when bytes remain."""
    end = _continuation_cut(canonical_bytes, start, chunk_size)
    chunk = canonical_bytes[start:end]
    has_more = end < len(canonical_bytes)
    if has_more:
        next_cursor = _encode_continuation_cursor({
            "schema_id": CONTINUATION_SCHEMA_ID,
            "store_id": store_id,
            "page_index": page_index + 1,
            "offset": end,
            "content_sha256": content_sha256,
        })
    else:
        next_cursor = None
    try:
        content = chunk.decode("utf-8")
        content_encoding = "utf-8"
    except UnicodeDecodeError:
        content = base64.b64encode(chunk).decode("ascii")
        content_encoding = "base64"
    result = {
        **meta,
        "truncated": bool(meta.get("internal_truncated")) or has_more,
        "outer_truncated": has_more,
        "bytes": len(chunk),
        "content": content,
        "content_encoding": content_encoding,
        "content_sha256": content_sha256,
        # ``content_sha256`` covers the WHOLE canonical response; on a paged
        # reply the bytes actually returned are this chunk, so it keeps its own
        # hash.  Without it a page can be truncated or swapped and nothing in
        # the reply proves it until every page has been reassembled.  It is
        # also written to the HMAC ledger row for that page.
        "page_sha256": hashlib.sha256(chunk).hexdigest(),
        "page_index": page_index,
        "page_count": page_count,
        "full_bytes": len(canonical_bytes),
        "continuation_cursor": next_cursor,
    }
    return result, len(chunk)


def _serialized_response_bytes(result: Mapping[str, Any]) -> int:
    return len(
        json.dumps(
            result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    )


def _continuation_page_text(result: Mapping[str, Any]) -> str | None:
    """The page text of a paged reply, whichever encoding it carries
    (``utf-8`` text, or ``base64`` for a page that is not valid UTF-8)."""
    content = result.get("content")
    encoding = result.get("content_encoding")
    if not isinstance(content, str):
        return None
    if encoding == "utf-8":
        return content
    if encoding == "base64":
        try:
            return base64.b64decode(content, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    return None


def _source_graph_payload(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """Decode a ``source_graph_query`` reply's ``content`` back to a dict.

    ``content`` is a structured object (with per-row defaults elided for
    wire size) on a single-page reply, or a ``utf-8`` / ``base64`` page string
    on a paged one.  Returns the payload with every elided default re-applied,
    so a caller sees the same canonical row shape the engine produced;
    returns ``None`` for a partial page (a continuation is outstanding or this
    is not the first page) or content that fails to decode to a dict.
    """
    if not isinstance(result, Mapping):
        return None
    content = result.get("content")
    if result.get("content_encoding"):
        if result.get("outer_truncated") or result.get("page_count") != 1:
            return None
        content = _continuation_page_text(result)
    if isinstance(content, dict):
        payload = content
    elif isinstance(content, str):
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None
    else:
        return None
    if not isinstance(payload, dict):
        return None
    return _reapply_elided_defaults_in_payload(payload, result)


def _reapply_elided_row_defaults(
    row: dict[str, Any], default_code: str = ""
) -> dict[str, Any]:
    """Exact inverse of ``_elide_default_row_fields``: restore only the
    fields the row's ``_ELIDED_MARKER`` code says were dropped (or the
    payload-level ``default_code`` when the row carries no marker), then
    remove the marker."""
    code = row.get(_ELIDED_MARKER)
    if not isinstance(code, str):
        code = default_code
        if not code:
            return dict(row)
    full = {key: value for key, value in row.items() if key != _ELIDED_MARKER}
    if "c" in code:
        full["confidence"] = 1.0
    if "e" in code:
        full["evidence_label"] = "EXTRACTED"
    if "k" in code:
        full["kind"] = "body_match"
    if "q" in code:
        full["qualname"] = f"{full.get('file_path')}:{full.get('line_start')}"
    elif "n" in code:
        full["qualname"] = f"{full.get('file_path')}.{full.get('name')}"
    if "l" in code:
        full["line_end"] = full.get("line_start")
    if "h" in code:
        freshness = full.get("freshness")
        if isinstance(freshness, dict):
            full["freshness"] = {
                **freshness,
                "disk_source_hash": full.get("source_hash"),
                "indexed_source_hash": full.get("source_hash"),
            }
    return full


def _single_file_freshness(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the one per-file freshness proof a single-file reply carries.

    ``None`` unless every ``matches``/``contexts``/``sections`` row that names a
    file names the SAME file, at least one carries a dict ``freshness`` with a
    ``state``, and all such rows agree on state and hash.  The hash comes from
    ``freshness.indexed_source_hash``, else the row's (or its ``file``'s)
    ``source_hash``: never invented, so an unproven reply keeps no dict.
    """

    proofs: set[tuple[str, str, str]] = set()
    disks: set[str] = set()
    paths: set[str] = set()
    for key in ("matches", "contexts", "sections"):
        items = payload.get(key)
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            path = item.get("file_path")
            if isinstance(path, str) and path:
                paths.add(path)
            fresh = item.get("freshness")
            if not isinstance(fresh, dict) or not isinstance(fresh.get("state"), str):
                continue
            file_row = item.get("file") if isinstance(item.get("file"), dict) else {}
            indexed = (
                fresh.get("indexed_source_hash")
                or item.get("source_hash")
                or file_row.get("source_hash")
            )
            if not isinstance(indexed, str) or not indexed:
                return None
            # A disk hash is reported only when a row measured one: never copied from indexed.
            disk = fresh.get("disk_source_hash")
            if isinstance(disk, str) and disk:
                disks.add(disk)
            proofs.add((str(path or ""), fresh["state"], indexed))
    if len(paths) != 1 or len(proofs) != 1 or len(disks) > 1:
        return None
    path, state, indexed = next(iter(proofs))
    if path and path not in paths:
        return None
    proof = {"state": state, "file_path": next(iter(paths)), "indexed_source_hash": indexed}
    if disks:
        proof["disk_source_hash"] = next(iter(disks))
    return proof


def _reapply_elided_defaults_in_rows(rows: object, default_code: str = "") -> object:
    """Apply ``_reapply_elided_row_defaults`` to each dict in a match/symbol list."""
    if not isinstance(rows, list):
        return rows
    return [
        _reapply_elided_row_defaults(row, default_code) if isinstance(row, dict) else row
        for row in rows
    ]


def _reapply_elided_defaults_in_payload(
    payload: dict[str, Any], envelope: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Invert the single-page elision for every row-bearing key, so a
    decoded payload matches the engine's unelided canonical shape; a lean
    bodygrep view (``hits``) is rebuilt into the engine's ``matches`` first."""
    rebuilt = lean_bodygrep.unlean(payload, *lean_bodygrep.envelope_pair(envelope))
    restored = dict(rebuilt or payload)
    default_code = restored.pop(_ELIDED_DEFAULT_KEY, "")
    if not isinstance(default_code, str):
        default_code = ""
    for key in ("matches", "symbols"):
        if key in restored:
            restored[key] = _reapply_elided_defaults_in_rows(restored[key], default_code)
    contexts = restored.get("contexts")
    if isinstance(contexts, list):
        restored["contexts"] = [
            {
                **context,
                "entities": _reapply_elided_defaults_in_rows(
                    context["entities"], default_code
                ),
            }
            if isinstance(context, dict) and isinstance(context.get("entities"), list)
            else context
            for context in contexts
        ]
    return restored


def _continuation_chunk_size_for_cap(
    *,
    store_id: str,
    meta: dict[str, Any],
    canonical_bytes: bytes,
    content_sha256: str,
    output_cap_bytes: int,
) -> int:
    """Return one fixed raw chunk size whose every page serializes under cap."""

    cap = int(output_cap_bytes)
    if cap <= 0 or not canonical_bytes:
        raise WorkerToolError("continuation_output_cap_too_small")

    def fits(chunk_size: int) -> bool:
        bounds = _continuation_page_bounds(canonical_bytes, chunk_size)
        for index, (start, _end) in enumerate(bounds):
            page, _bytes_returned = _continuation_page_result(
                store_id=store_id,
                page_index=index,
                start=start,
                meta=meta,
                canonical_bytes=canonical_bytes,
                chunk_size=chunk_size,
                page_count=len(bounds),
                content_sha256=content_sha256,
            )
            if _serialized_response_bytes(page) > cap:
                return False
        return True

    low, high = 1, len(canonical_bytes)
    best = 0
    while low <= high:
        mid = (low + high) // 2
        if fits(mid):
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    if best <= 0:
        raise WorkerToolError("continuation_output_cap_too_small")
    return best


def _serve_continuation(
    ctx: WorkerToolContext,
    *,
    tool: str,
    cursor: str,
    started: float,
    query_sha256: str,
    mode: str,
    query: str,
    target: str | None,
    budget: int,
    bundle_type: str,
    workflow_stage: str,
) -> dict[str, Any]:
    """Serve one continuation page from the bounded process-local store."""
    fields = _decode_continuation_cursor(cursor)
    if fields is None or fields.get("schema_id") != CONTINUATION_SCHEMA_ID:
        return _violation(ctx, tool, "invalid_continuation_cursor")
    store_id = fields.get("store_id")
    page_index = fields.get("page_index")
    content_sha256 = fields.get("content_sha256")
    if not isinstance(store_id, str) or not store_id:
        return _violation(ctx, tool, "invalid_continuation_cursor")
    if (
        not isinstance(page_index, int)
        or isinstance(page_index, bool)
        or page_index < 1
    ):
        return _violation(ctx, tool, "invalid_continuation_cursor")
    if not isinstance(content_sha256, str) or len(content_sha256) != 64:
        return _violation(ctx, tool, "invalid_continuation_cursor")
    offset = fields.get("offset")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 1:
        return _violation(ctx, tool, "invalid_continuation_cursor")

    from . import source_graph as _source_graph_mod
    try:
        overlay_view = None
        overlay_target_request_id = ""
        overlay_target_task_id = ""
        overlay_packet = ctx.rework_overlay_packet
        if overlay_packet is None:
            binding = _resolve_source_graph_db(ctx)
        else:
            overlay_target_request_id = str(
                overlay_packet.get("predecessor_request_id") or ""
            )
            overlay_target_task_id = str(
                overlay_packet.get("predecessor_task_id") or ""
            )
            candidate_binding = _candidate_source_graph_binding(ctx)
            binding = candidate_binding or _canonical_source_graph_binding(ctx)
            if candidate_binding is None:
                overlay_view = _prepare_rework_overlay_view(
                    ctx,
                    binding.db_path,
                    build_revision=_source_graph_mod.BUILD_REVISION,
                )
    except (WorkerToolError, OSError, sqlite3.Error) as exc:
        return _violation(ctx, tool, str(exc)[:160])
    query_repo = binding.authority_repo or ctx.authority_repo
    index_identity = _source_graph_index_identity(
        binding.db_path, default_revision=_source_graph_mod.BUILD_REVISION,
    )
    if overlay_view is not None and (
        overlay_view.changed or overlay_view.deleted or overlay_view.digest_refs
        or overlay_view.authorized_digests or overlay_view.repair_evidence
    ):
        authority_source = "rework_overlay"
        authority_state = "request_scoped_worktree"
        packet_sha256 = overlay_view.snapshot_sha256
        target_request_id = overlay_target_request_id
        target_task_id = overlay_target_task_id
    else:
        authority_source = binding.authority_source
        authority_state = binding.authority_state
        packet_sha256 = binding.packet_sha256
        target_request_id = binding.target_request_id
        target_task_id = binding.target_task_id

    entry = _continuation_fetch(store_id)
    if entry is None:
        return _violation(
            ctx, tool, "continuation_unavailable",
            valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["continuation_unavailable"],
        )
    if not hmac.compare_digest(entry.content_sha256, content_sha256):
        return _violation(
            ctx, tool, "invalid_continuation_cursor",
            valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["invalid_continuation_cursor"],
        )

    meta = entry.meta
    ledger_meta = entry.ledger_meta or {}
    expected_bind = _continuation_bind(
        ctx,
        mode=mode,
        query=query,
        target=target,
        budget=budget,
        bundle_type=bundle_type,
        workflow_stage=workflow_stage,
        content_sha256=entry.content_sha256,
        index_identity=index_identity,
        authority_source=authority_source,
        authority_state=authority_state,
        authority_repo=str(query_repo),
        packet_sha256=packet_sha256,
        target_request_id=target_request_id,
        target_task_id=target_task_id,
    )
    if expected_bind != entry.bind:
        return _violation(
            ctx, tool, "continuation_authority_mismatch",
            valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["continuation_authority_mismatch"],
        )

    if page_index >= entry.page_count:
        return _violation(
            ctx, tool, "continuation_page_out_of_range",
            valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["continuation_page_out_of_range"],
        )
    if offset >= len(entry.canonical_bytes):
        return _violation(
            ctx, tool, "invalid_continuation_cursor",
            valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["invalid_continuation_cursor"],
        )
    result, bytes_returned = _continuation_page_result(
        store_id=store_id,
        page_index=page_index,
        start=offset,
        meta=meta,
        canonical_bytes=entry.canonical_bytes,
        chunk_size=entry.chunk_size,
        page_count=entry.page_count,
        content_sha256=entry.content_sha256,
    )
    receipt_id = secrets.token_hex(6)
    result["receipt_id"] = receipt_id
    page_sha256 = str(result["page_sha256"])
    if result["continuation_cursor"] is None:
        _continuation_remove(store_id)
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=False,
        hit_count=int(meta.get("hit_count") or 0),
        bytes_returned=bytes_returned,
        authority_source=str(
            ledger_meta.get("authority_source") or meta.get("authority_source") or ""
        ),
        authority_state=str(ledger_meta.get("authority_state") or ""),
        authority_repo=query_repo,
        provenance="continuation",
        payload={
            "mode": meta.get("mode"),
            "query_sha256": query_sha256,
            "workflow_stage": meta.get("workflow_stage"),
            "workflow_stage_source": meta.get("workflow_stage_source"),
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "index_revision": index_identity["build_revision"],
            "index_finished_at": index_identity["finished_at"],
            "evidence_counts": ledger_meta.get("evidence_counts"),
            "output_cap_bytes": ledger_meta.get("output_cap_bytes"),
            "target_request_id": ledger_meta.get("target_request_id"),
            "target_task_id": ledger_meta.get("target_task_id"),
            "packet_sha256": ledger_meta.get("packet_sha256"),
            "internal_truncated": bool(meta.get("internal_truncated")),
            "outer_truncated": result["outer_truncated"],
            "page_index": page_index,
            "page_sha256": page_sha256,
            "receipt_id": receipt_id,
        },
    )
    return result


def _source_graph_spill_repo(
    binding: AuthorityBinding, canonical_repo: Path,
) -> Path:
    """The repository whose spill store a Source Graph reply may write to.

    NF-2026-02997: a ``candidate_overlay`` binding's ``authority_repo`` is the
    sealed candidate worktree -- the READ authority only.  Spilling there wrote
    ``<candidate>/.aiworkhub/spill/...`` and the accept refused the candidate
    with ``scope_violation``; such a spill goes to the canonical repository,
    where ``retrieve_text(locator, repo=<canonical repo>)`` finds it.  Every
    other binding spills exactly where it always did (its query repo).
    """

    if binding.authority_source == "candidate_overlay":
        return canonical_repo
    return binding.authority_repo or canonical_repo


def _fit_response_payload(
    sg_module: Any,
    payload: dict[str, Any],
    meta: dict[str, Any],
    output_cap_bytes: int,
    *,
    repo: Path | str,
) -> tuple[dict[str, Any], list[str]]:
    """Fit one analytic payload to the outer cap as ONE plain-JSON page.

    The engine's own trimmer runs at ``budget*512`` (32 KiB at budget 64),
    four times the 8 KiB orientation cap, so focus/slice replies used to be
    chunked into base64 pages cut mid-object that no reader ever decoded
    (source_graph-1).  Here the same structure-aware priority trimmer is
    re-run at ``output_cap_bytes`` minus the MEASURED envelope overhead (the
    serialized reply with an empty content string).  ``content`` is a JSON
    string inside JSON, so its escaping adds bytes a payload-level cap cannot
    see: the whole reply is re-measured and the cap lowered by the exact
    overage until the reply fits.  Returns the fitted payload (mutated in
    place) and the sections it dropped; hashes and the ledger row are
    computed over the fitted bytes actually returned.

    Every section this drops is permanent loss unless spilled: whenever the
    trimmer actually runs, the pre-trim payload is persisted in full via
    ``output_spill_store`` (RM-2026-00044) BEFORE its sections are lost, and
    ``meta`` (mutated in place, flows into the caller's response envelope)
    carries the spill locator and byte telemetry so the exact original stays
    retrievable and digest-verified rather than being discarded the moment
    it is trimmed.  Those spill fields are themselves envelope bytes the
    first fit pass never measured (it fit against a ``meta`` that did not
    carry them yet): once the receipt and telemetry are known, a second
    bounded pass re-measures the COMPLETE response with them included and
    trims further if that pushed it back over the cap, so the reply this
    returns is fit against the exact envelope the caller actually sends.
    """

    fit = getattr(sg_module, "_fit_payload_bytes", None)
    if fit is None or not isinstance(payload, dict):
        return payload, []
    probe: dict[str, Any] = {
        **meta,
        "truncated": True,
        "outer_truncated": False,
        "internal_truncated": True,
        "bytes": 10 ** 9,
        "content": "",
        "content_sha256": "0" * 64,
    }
    before = payload.get("fit_dropped")
    before_names = list(before) if isinstance(before, list) else []
    cap = output_cap_bytes - _serialized_response_bytes(probe) - 64
    fitted_once = False
    original_text = ""
    for _ in range(_FIT_MAX_PASSES):
        text = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        if not fitted_once:
            original_text = text
        probe["content"] = text
        probe["bytes"] = len(text.encode("utf-8"))
        size = _serialized_response_bytes(probe)
        if size <= output_cap_bytes:
            break
        if fitted_once:
            cap -= (size - output_cap_bytes) + 32
        if cap < 256:
            break
        payload = fit(payload, cap)
        fitted_once = True
    if fitted_once:
        original_bytes = len(original_text.encode("utf-8"))
        # NF-2026-01162: an unwritable spill root DEGRADES this reply rather
        # than failing it. ``try_spill_text`` returns a typed
        # ``spill_unavailable`` instead of raising, and the envelope then
        # carries that reason and no locator. The telemetry fields stay
        # exactly as they are today, honestly reporting spilled_bytes=0 for
        # a payload that really was not kept.
        spilled = output_spill_store.try_spill_text(original_text, repo=repo)
        if isinstance(spilled, output_spill_store.SpillReceipt):
            spilled_bytes = spilled.original_bytes
            spill_fields: dict[str, Any] = {
                "spill_locator": spilled.locator,
                "spill_retrieval_hint": spilled.retrieval_hint,
            }
        else:
            spilled_bytes = 0
            spill_fields = {
                "spill_unavailable_reason": output_spill_store.SPILL_UNAVAILABLE,
                "spill_unavailable_detail": spilled.detail,
            }
        for _ in range(_FIT_MAX_PASSES):
            presented_text = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            presented_bytes = len(presented_text.encode("utf-8"))
            meta.update(spill_fields)
            meta["telemetry"] = output_spill_store.build_telemetry(
                original_bytes=original_bytes,
                presented_bytes=presented_bytes,
                spilled_bytes=spilled_bytes,
                pruned_bytes=max(0, original_bytes - presented_bytes),
            )
            probe["content"] = presented_text
            probe["bytes"] = presented_bytes
            probe.update(spill_fields)
            probe["telemetry"] = meta["telemetry"]
            size = _serialized_response_bytes(probe)
            if size <= output_cap_bytes:
                break
            cap -= (size - output_cap_bytes) + 32
            if cap < 256:
                break
            payload = fit(payload, cap)
        else:
            # The pass budget ran out right after a ``fit()`` call: that
            # final call changed ``payload`` but the loop had no further
            # iteration left to re-measure it, so meta/telemetry above still
            # describe the pre-fit payload. Re-measure once more against the
            # payload this function actually returns.
            presented_text = json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            presented_bytes = len(presented_text.encode("utf-8"))
            meta["telemetry"] = output_spill_store.build_telemetry(
                original_bytes=original_bytes,
                presented_bytes=presented_bytes,
                spilled_bytes=spilled_bytes,
                pruned_bytes=max(0, original_bytes - presented_bytes),
            )
    dropped = payload.get("fit_dropped")
    dropped_now = (
        [name for name in dropped if name not in before_names]
        if isinstance(dropped, list) else []
    )
    return payload, dropped_now


_BODYGREP_FALLBACK_CURSOR_KINDS: tuple[str, ...] = ("token_and_line", "token_and_file")
_BODYGREP_LITERAL_WALK_MAX_PAGES = 8
_BODYGREP_LITERAL_WALK_MAX_BYTES = 64 * 1024 * 1024


def _bodygrep_fallback_kwargs(ctx: WorkerToolContext, query_repo: Path) -> dict[str, Path]:
    """NF-2026-03080: bodygrep over a non-canonical (sparse) tree falls back to canonical.

    A candidate/reviewer overlay lists every canonical file while its worktree
    holds only the materialized ones; the canonical root serves the rest.  An
    unreadable canonical root makes those files count as missing, never complete.
    """

    canonical = getattr(ctx, "authority_repo", None)
    if canonical is None or Path(canonical).resolve() == Path(query_repo).resolve():
        return {}
    return {"fallback_root": Path(canonical)}


def _bodygrep_resume_page(
    sg_module: Any,
    query_repo: Path,
    query: str,
    budget: int,
    scope: str | None,
    cursor: str | None,
    **fallback: Path,
) -> tuple[dict[str, Any], str]:
    """One bodygrep page; a token-fallback cursor resumes under its own kind.

    The cursor digest binds the match kind that minted it, so a cursor the
    literal decoder refuses is retried against each fallback kind.  A cursor
    no kind accepts keeps the engine's ``invalid_cursor``.  Returns the page
    and the fallback step label (``""`` for a literal page).
    """

    engine_error = sg_module.SourceGraphError
    try:
        return (
            sg_module.bodygrep_query(
                query_repo, query, budget, target=scope, cursor=cursor, **fallback,
            ),
            "",
        )
    except engine_error as exc:
        if not cursor or str(exc) != "invalid_cursor":
            raise
    for kind in _BODYGREP_FALLBACK_CURSOR_KINDS:
        try:
            page = sg_module.bodygrep_query(
                query_repo, query, budget, target=scope, cursor=cursor,
                match_kind=kind, **fallback,
            )
        except engine_error:
            continue
        step = f"bodygrep_{kind}"
        if isinstance(page, dict):
            page["retrieval_reason"] = f"{SOURCE_GRAPH_FALLBACK_REASON_PREFIX}{step}"
        return page, step
    raise engine_error("invalid_cursor")


def _bodygrep_literal_walk(
    sg_module: Any,
    query_repo: Path,
    query: str,
    budget: int,
    scope: str | None,
    first_page: Any,
    **fallback: Path,
) -> tuple[Any, str]:
    """Follow a literal zero page's cursor until a page has hits or the walk ends.

    A page capped by the scan byte budget is not proof of absence, so a zero
    page that still carries ``next_cursor`` keeps scanning server-side (same
    term, target and budget) up to ``_BODYGREP_LITERAL_WALK_MAX_PAGES`` pages or
    ``_BODYGREP_LITERAL_WALK_MAX_BYTES`` scanned.  Pages are never merged: the
    first page with hits is returned with its own ``next_cursor``.  Returns
    ``(payload, state)`` where state is ``"resumed"`` (hits found on a later
    page), ``"incomplete"`` (bound reached; the last zero page and its cursor
    are returned) or ``""`` (nothing to walk, or the walk completed with zero
    hits so the token fallback may run).

    The walk stays sequential: the measured full scan is ~1.1 s per 16 MiB
    page, each page's cursor depends on the previous page, and the bound keeps
    the worst case near 5 s.
    """

    page = first_page
    if (
        not isinstance(page, dict)
        or page.get("match_kind")
        or _json_hit_count(page) > 0
        or not page.get("next_cursor")
    ):
        return page, ""
    pages = 1
    scanned = int(page.get("bytes_scanned") or 0)
    while not _json_hit_count(page) and page.get("next_cursor"):
        if (
            pages >= _BODYGREP_LITERAL_WALK_MAX_PAGES
            or scanned >= _BODYGREP_LITERAL_WALK_MAX_BYTES
        ):
            page["retrieval_reason"] = "bodygrep_literal_scan_incomplete"
            return page, "incomplete"
        page = sg_module.bodygrep_query(
            query_repo, query, budget, target=scope, cursor=str(page["next_cursor"]),
            **fallback,
        )
        pages += 1
        scanned += int(page.get("bytes_scanned") or 0) if isinstance(page, dict) else 0
        if not isinstance(page, dict):
            return page, ""
    if _json_hit_count(page) > 0:
        page["retrieval_reason"] = f"bodygrep_literal_resumed:{pages}"
        return page, "resumed"
    return page, ""


# NF-2026-02535: the engine owns the result_state vocabulary; the worker only
# reads it (imported lazily like every other engine use in this module).
def _is_unsupported_target_page(page: Any) -> bool:
    from . import source_graph as _sg

    return (
        isinstance(page, dict)
        and page.get("result_state") == _sg.BODYGREP_UNSUPPORTED_TARGET_STATE
    )


def _source_graph_zero_hit_fallback(
    ctx: WorkerToolContext,
    sg_module: Any,
    query_repo: Path,
    *,
    mode: str,
    query: str,
    scope: str | None,
    budget: int,
    unscoped_payload: Any,
    primary_payload: Any = None,
) -> tuple[dict[str, Any], str] | None:
    """Run the deterministic zero-hit cascade server-side, in the same turn.

    ranked query (already missed) -> declared targets -> OR terms ->
    bodygrep token-AND within one line, then within one file (whitespace
    phrases), each on the requested scope then the declared targets.  The
    first non-empty step wins and is labelled
    ``retrieval_reason='fallback:<step>'`` (and ``scope`` /
    ``requested_target`` when it broadened past the requested target), so
    ``_json_hit_count`` reports it as zero first-class hits and the live gate
    and zero-hit KPI still record the primary miss (source_graph-4/5).  An
    engine without a step's surface (a stubbed engine) skips that step.
    """

    # NF-2026-02535: an unsupported_target primary page searched nothing for its
    # target; it is terminal and never masked by a broader or token fallback.
    if _is_unsupported_target_page(primary_payload):
        return None
    # NF-2026-02508: a ``re:`` bodygrep query is a regex search; a zero-hit regex
    # stays zero with its own result_state, never re-run as token/literal fallbacks.
    regex_pattern = getattr(sg_module, "bodygrep_regex_pattern", None)
    if mode == "bodygrep" and callable(regex_pattern) and regex_pattern(query) is not None:
        return None
    targets = tuple(str(item) for item in ctx.source_graph_targets if str(item))
    tokenizer = getattr(sg_module, "_query_tokens", None)
    tokens = list(tokenizer(query)) if callable(tokenizer) else query.split()
    # ``slice`` treats its target as a symbol selector, never a path prefix.
    path_scope = scope if mode != "slice" else None
    engine_error = getattr(sg_module, "SourceGraphError", Exception)

    def labelled(candidate: dict[str, Any], step: str, scope_label: str) -> tuple[dict[str, Any], str]:
        result = dict(candidate)
        result["mode"] = mode
        result["query"] = query
        result["retrieval_reason"] = f"{SOURCE_GRAPH_FALLBACK_REASON_PREFIX}{step}"
        if scope is not None:
            result["requested_target"] = scope
            result["scope"] = scope_label or "target"
        return result, step

    def within_scope(candidate: Any) -> tuple[dict[str, Any] | None, str]:
        """Apply the request scope, broadening to declared targets if needed."""
        if not isinstance(candidate, dict) or not candidate:
            return None, ""
        if path_scope is None:
            return candidate, ""
        narrowed = _filter_by_scope(candidate, path_scope)
        if isinstance(narrowed, dict) and _json_hit_count(narrowed) > 0:
            return narrowed, "target"
        if targets:
            broadened = _filter_by_scopes(candidate, targets)
            if isinstance(broadened, dict) and _json_hit_count(broadened) > 0:
                return broadened, "declared_target_fallback"
        return None, ""

    # 1. declared targets: the ranked result exists, just not under the
    #    requested scope (mirrors body mode's declared_target_fallback).
    if path_scope is not None and targets and _json_hit_count(unscoped_payload) > 0:
        broadened = _filter_by_scopes(unscoped_payload, targets)
        if isinstance(broadened, dict) and _json_hit_count(broadened) > 0:
            return labelled(broadened, "declared_targets", "declared_target_fallback")

    # 2. OR terms: any token instead of every token.
    if mode in {"focus", "slice"} and len(tokens) > 1:
        engine = getattr(sg_module, "focus" if mode == "focus" else "slice_", None)
        candidate: Any = None
        if callable(engine):
            try:
                if mode == "focus":
                    candidate = engine(query_repo, query, budget, retrieval="or_terms")
                else:
                    candidate = engine(
                        query_repo, query, budget, target=scope, retrieval="or_terms",
                    )
            except TypeError:
                candidate = None  # engine without the broadened pass
            except engine_error:
                candidate = None
        chosen, scope_label = within_scope(candidate)
        if chosen is not None and _json_hit_count(chosen) > 0:
            return labelled(chosen, "or_terms", scope_label)

    # 3. bodygrep token-AND for whitespace phrases: one line, then one file,
    #    on the requested scope first, then each declared target.
    grep = getattr(sg_module, "bodygrep_query", None)
    fallback = _bodygrep_fallback_kwargs(ctx, query_repo)
    if callable(grep) and (len(tokens) > 1 or mode == "bodygrep"):
        scan_targets: list[str | None] = [path_scope] if path_scope is not None else [None]
        if path_scope is not None:
            scan_targets.extend(
                [target for target in targets if target != path_scope][:8]
            )
        kinds = ("token_and_line", "token_and_file") if len(tokens) > 1 else ()
        unsupported = False
        for kind in kinds:
            for scan_target in scan_targets:
                try:
                    candidate = grep(
                        query_repo, query, budget, target=scan_target, match_kind=kind,
                        **fallback,
                    )
                except TypeError:
                    unsupported = True  # engine without token kinds
                    break
                except engine_error:
                    continue
                if _is_unsupported_target_page(candidate):
                    if scan_target == path_scope:
                        # The requested target itself is unsupported: terminal.
                        return None
                    continue
                if isinstance(candidate, dict) and _json_hit_count(candidate) > 0:
                    scope_label = (
                        "target" if scan_target == path_scope
                        else "declared_target_fallback"
                    )
                    return labelled(candidate, f"bodygrep_{kind}", scope_label)
            if unsupported:
                break
        # 4. a scoped literal bodygrep miss: the literal on the other declared targets.
        if mode == "bodygrep" and path_scope is not None:
            for scan_target in [target for target in targets if target != path_scope][:8]:
                try:
                    candidate = grep(query_repo, query, budget, target=scan_target, **fallback)
                except (TypeError, engine_error):
                    continue
                if isinstance(candidate, dict) and _json_hit_count(candidate) > 0:
                    return labelled(candidate, "declared_targets", "declared_target_fallback")
    return None


def _refreshed_entity_row(
    extraction: Any, entity: Any, source: str, indexed_hash: Any,
) -> dict[str, Any]:
    return {
        "kind": entity.kind,
        "name": entity.name,
        "qualname": entity.qualname,
        "file_path": entity.file_path,
        "line_start": entity.line_start,
        "line_end": entity.line_end,
        "signature": entity.signature,
        "evidence_label": entity.evidence_label,
        "confidence": entity.confidence,
        "source_hash": extraction.source_hash,
        "build_revision": entity.build_revision,
        "freshness": {
            "state": "fresh",
            "indexed_source_hash": indexed_hash,
            "disk_source_hash": extraction.source_hash,
            "refresh": "inline",
        },
        "source": source,
        "refresh": "inline",
    }


def _inline_refresh_stale_rows(
    sg_module: Any, query_repo: Path, payload: dict[str, Any],
) -> list[str]:
    """Re-extract stale files inline and answer from the refreshed rows.

    A worker has no refresh tool and the canonical index is read-only under
    its sandbox, so a body-style reply whose per-file freshness was ``stale``
    used to hand back stale line numbers and no source while the policy told
    the worker to "refresh once" (source_graph-8).  The file is re-extracted
    from the authority tree in memory -- the same extractor the rework
    overlay uses -- the row's range, signature and source come from the fresh
    extraction, and the receipt records ``refresh='inline'``.  Nothing is
    written to the index; a file that cannot be re-extracted stays stale.
    Returns the refreshed file paths.
    """

    if not isinstance(payload, dict):
        return []
    try:
        from . import source_graph_ast as _sgast
    except ImportError:
        return []
    root = Path(query_repo).resolve()
    build_revision = str(getattr(sg_module, "BUILD_REVISION", "") or "")
    cache: dict[str, tuple[Any, list[str]] | None] = {}

    def extraction_for(file_path: str) -> tuple[Any, list[str]] | None:
        if file_path in cache:
            return cache[file_path]
        found: tuple[Any, list[str]] | None = None
        try:
            raw = Path(file_path)
            if file_path and not raw.is_absolute() and ".." not in raw.parts:
                current = root
                symlinked = False
                for part in raw.parts:
                    current = current / part
                    if current.is_symlink():
                        symlinked = True
                        break
                target = (root / raw).resolve()
                if not symlinked and target.is_relative_to(root) and target.is_file():
                    extraction = _sgast.extract_file(
                        root, target, build_revision=build_revision,
                    )
                    if extraction.status in _REWORK_OVERLAY_EXTRACT_OK:
                        found = (
                            extraction,
                            _ast_source_lines(target.read_text(encoding="utf-8")),
                        )
        except (OSError, UnicodeDecodeError, ValueError, RuntimeError):
            found = None
        cache[file_path] = found
        return found

    refreshed: list[str] = []
    rows = payload.get("matches")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        freshness = row.get("freshness")
        if not isinstance(freshness, dict) or freshness.get("state") != "stale":
            continue
        file_path = str(row.get("file_path") or "")
        found = extraction_for(file_path)
        if found is None:
            continue
        extraction, lines = found
        qualname = str(row.get("qualname") or "")
        name = str(row.get("name") or "")
        kind = str(row.get("kind") or "")
        entity = next(
            (item for item in extraction.entities if item.qualname == qualname), None,
        )
        if entity is None:
            entity = next(
                (
                    item for item in extraction.entities
                    if item.name == name and item.kind == kind
                ),
                None,
            )
        if entity is None:
            continue
        start = max(0, int(entity.line_start) - 1)
        end = max(start, int(entity.line_end))
        update: dict[str, Any] = {
            "line_start": entity.line_start,
            "line_end": entity.line_end,
            "signature": entity.signature,
            "source_hash": extraction.source_hash,
            "freshness": {
                "state": "fresh",
                "indexed_source_hash": freshness.get("indexed_source_hash"),
                "disk_source_hash": extraction.source_hash,
                "refresh": "inline",
            },
            "refresh": "inline",
        }
        if "source" in row:
            update["source"] = "\n".join(lines[start:end])
        row.update(update)
        refreshed.append(file_path)

    for key in ("contexts", "sections"):
        sections = payload.get(key)
        for section in sections if isinstance(sections, list) else []:
            if not isinstance(section, dict):
                continue
            freshness = section.get("freshness")
            if not isinstance(freshness, dict) or freshness.get("state") != "stale":
                continue
            file_path = str(section.get("file_path") or "")
            found = extraction_for(file_path)
            if found is None:
                continue
            extraction, lines = found
            previous = section.get("entities")
            limit = len(previous) if isinstance(previous, list) and previous else 8
            entities: list[dict[str, Any]] = []
            for index, entity in enumerate(extraction.entities[:limit]):
                source = ""
                if index < 4 and entity.kind in {"function", "method", "class", "struct"}:
                    start = max(0, int(entity.line_start) - 1)
                    end = max(start, int(entity.line_end))
                    source = "\n".join(lines[start:end])[:800]
                entities.append(_refreshed_entity_row(
                    extraction, entity, source, freshness.get("indexed_source_hash"),
                ))
            section["entities"] = entities
            # Call edges are graph evidence from the stale generation; they
            # are kept but named as such rather than silently presented fresh.
            section["edges_freshness"] = "stale"
            section["freshness"] = {
                "state": "fresh",
                "indexed_source_hash": freshness.get("indexed_source_hash"),
                "disk_source_hash": extraction.source_hash,
                "refresh": "inline",
            }
            section["refresh"] = "inline"
            refreshed.append(file_path)

    if refreshed:
        payload["refresh"] = "inline"
        payload["refreshed_files"] = sorted(set(refreshed))[:16]
        if isinstance(payload.get("freshness"), str):
            states: list[str] = []
            for key in ("matches", "contexts", "sections"):
                items = payload.get(key)
                for item in items if isinstance(items, list) else []:
                    state = item.get("freshness") if isinstance(item, dict) else None
                    if isinstance(state, dict):
                        states.append(str(state.get("state") or ""))
            if states and all(state == "fresh" for state in states):
                payload["freshness"] = "fresh"
    return sorted(set(refreshed))


def _source_graph_diff_query(
    ctx: WorkerToolContext,
    *,
    query: str,
    query_sha256: str,
    budget: int,
    target: str | None,
    cursor: str | None,
    workflow_stage: str,
    started: float,
) -> dict[str, Any]:
    """Serve ``mode=diff``: one registered worktree's change, hunks paged.

    A manager names the worktree by ``target`` (its request id); a worker may
    read only its own (``ctx.request_id``), so a target naming another request
    is refused. A ``query`` naming changed files or folders limits the reply to
    them. ``cursor`` -- or a ``query`` that is itself a diff cursor -- resumes
    the hunk page; ``source_graph_diff`` binds it to the diff fingerprint. A
    ``SourceGraphDiffError`` is a structured refusal.
    """
    from . import source_graph_diff

    tool = "source_graph"
    wanted: str | None = None
    if target is not None:
        wanted = _bounded_query(target, max_bytes=256)
        if wanted is None:
            return _violation(ctx, tool, "invalid_target")
    if _is_manager_context(ctx):
        if wanted is None:
            return _violation(
                ctx, tool, "diff_request_id_required",
                valid_next_call="Pass the worker request id as target.",
            )
        request_id = wanted
    else:
        request_id = ctx.request_id
        if wanted is not None and wanted != request_id:
            return _violation(
                ctx, tool, "diff_foreign_request_refused",
                requested_target=wanted,
                valid_next_call="Omit target: a worker diffs only its own worktree.",
            )
    if cursor is None and query.startswith((
        f"{source_graph_diff._CURSOR_PREFIX}:", f"{source_graph_diff._INVENTORY_CURSOR_PREFIX}:",
    )):
        cursor = query
    if cursor is not None:
        cursor = _bounded_query(cursor, max_bytes=SOURCE_GRAPH_DIFF_CURSOR_MAX_BYTES)
        if cursor is None:
            return _violation(ctx, tool, "invalid_cursor")
    try:
        payload = source_graph_diff.diff_registered_worktree(
            ctx.authority_repo, request_id,
            byte_budget=budget * SOURCE_GRAPH_DIFF_BYTES_PER_BUDGET, cursor=cursor, query=query,
        )
    except source_graph_diff.SourceGraphDiffError as exc:
        # The fingerprint a cursor carries covers the files the first query named.
        hint = {
            "valid_next_call": "Send the first page's query again with its cursor, or no cursor."
        } if str(exc) == "cursor_stale" else {}
        return _violation(
            ctx, tool, f"source_graph_diff_refused:{exc}"[:160],
            error="source_graph_diff_refused", diff_reason=str(exc)[:160],
            request_id=request_id, **hint,
        )
    except OSError as exc:
        return _violation(
            ctx, tool, f"source_graph_diff_failed:{type(exc).__name__}",
            error="source_graph_diff_failed", request_id=request_id,
        )
    if workflow_stage == "unspecified":
        effective_stage, stage_source = _infer_workflow_stage(ctx), "inferred"
    else:
        effective_stage, stage_source = workflow_stage, "declared"
    content_bytes = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    hit_count = len(payload.get("files") or ())
    receipt_id = secrets.token_hex(6)
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=False, hit_count=hit_count,
        bytes_returned=len(content_bytes),
        authority_source=SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE,
        authority_state=SOURCE_GRAPH_DIFF_AUTHORITY_STATE,
        provenance=ctx.provenance or "live",
        payload={
            "mode": "diff",
            "query_sha256": query_sha256,
            "workflow_stage": effective_stage,
            "workflow_stage_source": stage_source,
            "declared_workflow_stage": workflow_stage,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "target_request_id": request_id,
            "receipt_id": receipt_id,
        },
    )
    return {
        "ok": True,
        "tool": tool,
        "mode": "diff",
        "workflow_stage": effective_stage,
        "workflow_stage_source": stage_source,
        "query": query,
        "target": request_id,
        "hit_count": hit_count,
        "cache_hit": False,
        "authority_source": SOURCE_GRAPH_DIFF_AUTHORITY_SOURCE,
        "authority_state": SOURCE_GRAPH_DIFF_AUTHORITY_STATE,
        "authority_repo": str(ctx.authority_repo),
        "receipt_id": receipt_id,
        "truncated": bool(payload.get("truncated")),
        "next_cursor": payload.get("next_cursor"),
        "bytes": len(content_bytes),
        "content": payload,
        "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
    }


# NF-2026-02012: wall-clock deadline for the MCP-registered Source Graph tool.
# A measured worker call sent nothing for 1801 s; past this deadline the tool
# answers a typed ``source_graph_timeout`` naming the last phase reached.
SOURCE_GRAPH_TOOL_DEADLINE_SECONDS = 120.0
# Per-thread holder for the coarse phase the running query last reached.
_SOURCE_GRAPH_PHASE = threading.local()


def _source_graph_phase(name: str) -> None:
    """Record the coarse phase of the Source Graph call on this thread."""
    holder = getattr(_SOURCE_GRAPH_PHASE, "holder", None)
    if holder is not None:
        holder["phase"] = name


def _source_graph_query_with_deadline(
    ctx: WorkerToolContext, **kwargs: Any,
) -> dict[str, Any]:
    """Run ``source_graph_query`` on a daemon thread under the tool deadline.

    A Python thread cannot be killed: on expiry it is abandoned and keeps
    running to completion on its own sqlite connections (opened inside the
    call, e.g. ``ComposedView.open``, and bound through the ContextVar
    ``database_path_override``; no connection object reaches a later call).
    Each later
    call gets its own thread and its own deadline, so one that queues behind
    a lock the abandoned call holds (``_SOURCE_GRAPH_DB_OVERRIDE_LOCK``,
    ``_CACHE_LOCK``) also returns this typed timeout instead of hanging.  A
    late ledger append from the abandoned call is one more independently
    HMAC-signed line written by a single ``O_APPEND`` write; the ledger has
    no hash chain for it to break.
    """
    import contextvars

    holder: dict[str, str] = {"phase": "dispatch"}
    box: dict[str, Any] = {}
    done = threading.Event()

    def _run() -> None:
        _SOURCE_GRAPH_PHASE.holder = holder
        try:
            box["result"] = source_graph_query(ctx, **kwargs)
        except BaseException as exc:  # re-raised on the caller's thread
            box["error"] = exc
        finally:
            _SOURCE_GRAPH_PHASE.holder = None
            done.set()

    deadline = float(SOURCE_GRAPH_TOOL_DEADLINE_SECONDS)
    started = time.monotonic()
    context = contextvars.copy_context()
    threading.Thread(
        target=context.run, args=(_run,),
        name="aiworkhub-source-graph-query", daemon=True,
    ).start()
    if done.wait(deadline):
        if "error" in box:
            raise box["error"]
        return box["result"]
    elapsed = round(time.monotonic() - started, 3)
    phase = str(holder.get("phase") or "dispatch")
    mode = str(kwargs.get("mode") or "")
    _append_audit(
        ctx, tool="source_graph", ok=False, cache_hit=False, hit_count=0,
        bytes_returned=0, violation="source_graph_timeout",
        payload={
            "mode": mode, "phase": phase,
            "deadline_seconds": deadline, "elapsed_seconds": elapsed,
        },
    )
    return {
        "ok": False,
        "tool": "source_graph",
        "error": "source_graph_timeout",
        "reason": "source_graph_timeout",
        "mode": mode,
        "deadline_seconds": deadline,
        "elapsed_seconds": elapsed,
        "phase": phase,
        "valid_next_call": (
            "Narrow the query or pass an allowed target; the abandoned call "
            "keeps no state this reply depends on."
        ),
    }


def audit_target_sha256(target: str | None) -> str:
    """Audit digest of a Source Graph ``target`` path, or ``""`` when absent.

    The single normalization (strip, ``\\`` -> ``/``, UTF-8) both the
    source_graph audit payload and ``reviewer_hub_inspection`` use to bind a
    measured read to a sealed candidate changed path.
    """

    if not isinstance(target, str) or not target.strip():
        return ""
    return hashlib.sha256(target.strip().replace("\\", "/").encode("utf-8")).hexdigest()


_INVALID_CURSOR_HINT = (
    "a bodygrep cursor belongs to one exact query, target and files_only setting: "
    "repeat the call with the same three, or start again without a cursor"
)


def _violation_with_hint(
    ctx: WorkerToolContext, tool: str, reason: str, repo: Any = None,
) -> dict[str, Any]:
    """``_violation`` that explains ``invalid_cursor`` and names the nearest real paths."""
    if reason.startswith("target_not_found:") and repo is not None:
        from . import source_graph_target_suggest as _suggest_mod
        target = reason.partition(":")[2]
        return _violation(ctx, tool, reason, nearest_paths=_suggest_mod.nearest_paths(repo, target))
    if reason != "invalid_cursor":
        return _violation(ctx, tool, reason)
    return _violation(ctx, tool, reason, hint=_INVALID_CURSOR_HINT)


def source_graph_query(
    ctx: WorkerToolContext,
    *,
    mode: SourceGraphMode,
    query: str,
    budget: int = 64,
    target: str | None = None,
    cursor: str | None = None,
    continuation_cursor: str | None = None,
    bundle_type: SourceGraphBundleType = "explore",
    workflow_stage: WorkflowStage = "unspecified",
    compact_replay: bool = True,
    files_only: bool = False,
) -> dict[str, Any]:
    """Bounded Source Graph discovery and repository analytics.

    ``target`` means one of two things, decided once by
    ``SOURCE_GRAPH_SELECTOR_MODES`` so the engine call and the response filter
    can never disagree. For a SELECTOR mode (``slice``/``body``/``function``)
    ``target`` is an exact symbol selector (a bare name or a ``<file>.<symbol>``
    qualname, e.g. the qualnames ``focus.recommended_next_steps`` emits): it is
    resolved by the engine in place of the free-text ``query`` and its result is
    never re-filtered by a path prefix. A resolved ``body``/``function`` symbol
    still honours the file allowlist -- one whose file is out of scope is refused
    BY NAME, not returned empty. When a ``body``/``function`` target names no
    indexed symbol it is treated as a PATH SCOPE instead (below). For every other
    non-analytic mode ``query`` is ALWAYS the semantic search term (B834 repair:
    the B833 candidate discarded ``query`` whenever any target was declared) and
    ``target`` constrains the RETURNED scope: matching file-path-bearing entries
    are kept, everything else is dropped. In ``file`` mode an indexed exact
    target is also the requested file authority; directory targets fall back to
    the query path. A ``file`` query of ``<start>-<end>`` (1-based, inclusive)
    with an exact file target returns exactly those lines instead
    of the file head. Omitting ``target`` returns the unscoped query result.

    For analytic modes (``sganalytics.ANALYTIC_MODES``), ``target`` and
    ``cursor`` are instead applied INSIDE the engine (``analytics_query``):
    the engine is the sole authority for which rows are in scope and which
    page is returned, so this wrapper never re-filters or re-paginates an
    analytic payload on top of what the engine already decided. ``cursor``
    is also the bodygrep scan-resume token: pass the previous page's
    ``next_cursor`` back unchanged and the scan continues from the first
    unscanned file. It is rejected for every other non-analytic mode rather
    than silently ignored.

    ``continuation_cursor`` is the signed outer-pagination cursor minted by a
    previous page of THIS call: it reassembles the exact canonical response
    bytes when the response exceeded the mode's outer output cap, and is
    orthogonal to the engine-level ``cursor`` above. A bodygrep scan cursor
    is not a continuation cursor and must not be passed as one.

    ``files_only`` (bodygrep only): one ``{file, matches}`` row per file, no line text.
    """

    tool = "source_graph"
    started = time.perf_counter()
    _source_graph_phase("validate")
    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "source_graph"):
        return feature_settings.disabled_result("source_graph")
    if mode not in SOURCE_GRAPH_MODES:
        result = _violation(ctx, tool, f"invalid_mode:{mode}")
        result["allowed_modes"] = list(SOURCE_GRAPH_MODES)
        result["example"] = {"mode": "focus", "query": "symbol or behavior", "budget": 64}
        return result
    if bundle_type not in SOURCE_GRAPH_BUNDLE_TYPES:
        result = _violation(ctx, tool, f"invalid_bundle_type:{bundle_type}")
        result["allowed_bundle_types"] = list(SOURCE_GRAPH_BUNDLE_TYPES)
        return result
    if workflow_stage not in WORKFLOW_STAGES:
        result = _violation(ctx, tool, f"invalid_workflow_stage:{workflow_stage}")
        result["allowed_workflow_stages"] = list(WORKFLOW_STAGES)
        return result
    if files_only and mode != "bodygrep":
        return _violation(
            ctx, tool, "files_only_requires_bodygrep",
            valid_next_call="files_only=true lists matching files for mode='bodygrep' only; drop it for other modes.",
        )
    lines_window: tuple[tuple[int, int], bool] | None = None
    if mode == "lines":
        # NF-2026-02509: ``lines`` is the lean reply of the ranged ``file``
        # read, so it runs the file branch unchanged (freshness, READ gate,
        # candidate overlay) and only the reply envelope differs.
        from . import source_graph as _source_graph_mod, source_graph_lines_batch as _lines_batch

        if cursor is None and continuation_cursor is None and _lines_batch.is_batch(query, target):
            # NF-2026-03269: a list is one single-range read per entry (a cursor is refused below).
            return _lines_batch.serve(
                query, target, cap=_source_graph_output_cap("lines"),
                read=lambda path, window: source_graph_query(
                    ctx, mode="lines", query=window, target=path, budget=budget,
                    workflow_stage=workflow_stage, compact_replay=compact_replay),
                refuse=lambda reason, **fields: _violation(ctx, tool, reason, **fields),
            )

        if not isinstance(target, str) or not target.strip():
            return _violation(
                ctx, tool, "lines_mode_requires_target",
                valid_next_call="Pass the exact file path as target and 'START-END' as query.",
            )
        if cursor is not None or continuation_cursor is not None:
            return _violation(
                ctx, tool, "lines_mode_has_no_cursor",
                valid_next_call="Request the next window with a new 'START-END' query.",
            )
        lines_window = _source_graph_mod.parse_lines_mode_query(query)
        if lines_window is None:
            return _violation(
                ctx, tool, "lines_query_invalid",
                valid_next_call=(
                    "Use query 'START-END' (1-based, inclusive); an empty query or "
                    f"'head' reads the first {_source_graph_mod.LINES_MODE_DEFAULT_WINDOW} lines."
                ),
            )
        mode, query = "file", f"{lines_window[0][0]}-{lines_window[0][1]}"
    bounded_query = _bounded_query(query)
    if bounded_query is None:
        return _violation(ctx, tool, "invalid_query")
    # NF-2026-02456: ``query="<path> START-END"`` without a target is the same
    # request as ``query="START-END", target="<path>"``; split it once here so
    # both spellings take the identical exact-path + line_range read.  The
    # caller's own query stays in ``requested_query`` and a resolution_note
    # names the split, so the rewrite is never silent.
    requested_query = bounded_query
    resolution_note: dict[str, Any] | None = None
    if mode == "file" and target is None:
        split = _split_file_query_range(bounded_query)
        if split is not None:
            target, bounded_query = split
            resolution_note = {
                "requested": requested_query,
                "resolved": bounded_query,
                "target": target,
                "via": "query_path_range_split",
            }
    query_sha256 = hashlib.sha256(bounded_query.encode("utf-8")).hexdigest()
    target_sha256 = audit_target_sha256(target)
    try:
        budget = max(MIN_BUDGET, min(int(budget), MAX_BUDGET))
    except (TypeError, ValueError):
        return _violation(ctx, tool, "invalid_budget")
    if mode == "diff":
        if continuation_cursor is not None:
            return _violation(
                ctx, tool, "continuation_cursor_not_supported_for_mode",
                valid_next_call="Pass a diff page's next_cursor back as cursor.",
            )
        return _source_graph_diff_query(
            ctx, query=bounded_query, query_sha256=query_sha256, budget=budget,
            target=target, cursor=cursor, workflow_stage=workflow_stage,
            started=started,
        )

    is_analytic_mode = mode in SOURCE_GRAPH_ANALYTIC_MODES
    # bodygrep's next_cursor is an engine scan cursor (hex path, line, digest),
    # not an analytic offset and not the signed outer-pagination token. Accept
    # it on cursor so a truncated scan resumes from the first unscanned file.
    bodygrep_scan_cursor = mode == "bodygrep"
    # Set by the symbol-selector engine dispatch below when ``target`` resolved
    # to an indexed symbol; drives the selector-vs-path decision in the filter.
    selector_resolved = False
    if cursor is not None:
        if not is_analytic_mode and not bodygrep_scan_cursor:
            return _violation(
                ctx, tool, "cursor_not_supported_for_mode",
                valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["cursor_not_supported_for_mode"],
                analytic_modes=sorted(SOURCE_GRAPH_ANALYTIC_MODES),
            )
        # A bodygrep scan cursor hex-encodes its path, so it takes the larger bound.
        cursor_max_bytes = 4096 if bodygrep_scan_cursor else 64
        bounded_cursor = _bounded_query(cursor, max_bytes=cursor_max_bytes)
        if bounded_cursor is None:
            return _violation_with_hint(ctx, tool, "invalid_cursor")
        cursor = bounded_cursor
        # NF-2026-03170: a files_only cursor carries its own mark: it resumes as files_only.
        from . import source_graph_bodygrep_named as _named_cursor_mod
        unmarked = _named_cursor_mod.split_files_only_cursor(cursor)
        if unmarked is None and files_only:
            return _violation_with_hint(ctx, tool, "invalid_cursor")
        if unmarked is not None and bodygrep_scan_cursor:
            files_only = True
            cursor = unmarked

    scope: str | None = None
    # NF-2026-01092: an absolute file-mode target inside a declared card read
    # root (outside the index by construction) is served as a raw window.
    read_root_file: tuple[Path, str] | None = None
    if target is not None:
        bounded_target = _bounded_query(target, max_bytes=256)
        if bounded_target is None:
            return _violation(ctx, tool, "invalid_target")

        normalized_target = _normalize_source_graph_target(bounded_target)
        normalized_allowed = {
            _normalize_source_graph_target(t): t for t in ctx.source_graph_targets
        }
        # READ authority is every repository path except the excluded set
        # (NF-2026-02363); ``source_graph_targets`` is the focus list only.
        # Both sides are normalized (backslash -> '/', trailing :START-END or
        # :LINE suffix stripped) so target=src/x.py:10-20 maps to src/x.py.
        excluded_reason = _source_graph_read_refusal(ctx, normalized_target)
        if (
            excluded_reason == "path_outside_repo"
            and mode == "file"
            and not ctx.repository_read_authority
        ):
            read_root_file, read_root_refusal = _read_root_file_target(ctx, normalized_target)
            if read_root_file is not None:
                excluded_reason = None
            elif read_root_refusal:
                excluded_reason = read_root_refusal
        if excluded_reason is not None:
            return _violation(
                ctx, tool, "target_not_allowed",
                requested_target=bounded_target,
                excluded_reason=excluded_reason,
                allowed_targets=list(ctx.source_graph_targets),
                valid_next_call=(
                    "This target is an excluded path (excluded_reason). Pass any "
                    "other repository path, one of allowed_targets, or omit "
                    "target for the unscoped query."
                ),
            )
        scope = (
            normalized_target
            if read_root_file is not None
            else normalized_allowed.get(normalized_target, bounded_target)
        )

    if continuation_cursor is not None:
        bounded_continuation = _bounded_query(continuation_cursor, max_bytes=1024)
        if bounded_continuation is None:
            return _violation(
                ctx, tool, "invalid_continuation_cursor",
                valid_next_call=_CONTINUATION_CURSOR_NEXT_CALL["invalid_continuation_cursor"],
            )
        return _serve_continuation(
            ctx, tool=tool, cursor=bounded_continuation,
            started=started, query_sha256=query_sha256,
            mode=mode, query=bounded_query, target=scope, budget=budget,
            bundle_type=bundle_type, workflow_stage=workflow_stage,
        )

    _source_graph_phase("resolve_binding")
    from . import source_graph as _source_graph_mod, source_graph_target_suggest as _suggest_mod
    try:
        if ctx.rework_overlay_packet is None:
            binding = _resolve_source_graph_db(ctx)
            # A first-launch worker composes its own live worktree delta over
            # the canonical index (NF-2026-02363); a packet-bound, candidate or
            # manager-override binding already IS the request's view.
            overlay_view = (
                _prepare_rework_overlay_view(
                    ctx,
                    binding.db_path,
                    build_revision=_source_graph_mod.BUILD_REVISION,
                )
                if binding.authority_source == "canonical"
                and ctx.source_graph_binding_override is None
                else None
            )
        else:
            candidate_binding = _candidate_source_graph_binding(ctx)
            binding = candidate_binding or _canonical_source_graph_binding(ctx)
            overlay_view = (
                _prepare_rework_overlay_view(
                    ctx,
                    binding.db_path,
                    build_revision=_source_graph_mod.BUILD_REVISION,
                )
                if candidate_binding is None
                else None
            )
    except (WorkerToolError, OSError, sqlite3.Error) as exc:
        return _violation(ctx, tool, str(exc)[:160])

    _source_graph_phase("cache_lookup")
    query_repo = binding.authority_repo or ctx.authority_repo
    index_identity = _source_graph_index_identity(
        binding.db_path, default_revision=_source_graph_mod.BUILD_REVISION,
    )
    cache_key = _source_graph_cache_key(
        task_id=ctx.task_id,
        request_id=ctx.request_id,
        repo=query_repo,
        mode=mode,
        query=requested_query,
        target=scope,
        cursor=cursor,
        budget=budget,
        bundle_type=bundle_type,
        files_only=files_only,
        packet_sha256=binding.packet_sha256,
        overlay_sha256=(
            overlay_view.snapshot_sha256 if overlay_view is not None else ""
        ),
        index_identity=index_identity,
    )
    # A degraded index identity is not a generation: an unreadable ``meta``
    # table or an empty/sentinel ``finished_at`` makes two different index
    # states collapse onto the same key, so a result cached under one could be
    # replayed after a mutation the key cannot see. Neither read nor write the
    # cache in that state -- fall back to the live query every time.
    generation_is_definite = _source_graph_generation_is_definite(index_identity)
    # A ``lines`` call never reads the file-mode cache entry its rewritten key
    # shares, and it returns before the cache store below.
    cached = (
        _source_graph_cache_get(cache_key)
        if generation_is_definite and lines_window is None else None
    )
    # Stage: declared by the caller, else inferred from what this server has
    # already served for the request (worker_prompt-5 / source_graph-7).
    if workflow_stage == "unspecified":
        effective_stage = _infer_workflow_stage(ctx)
        stage_source = "inferred"
    else:
        effective_stage = workflow_stage
        stage_source = "declared"
    receipt_id = secrets.token_hex(6)

    if cached is not None:
        cached_result = cached["result"]
        receipt_payload = {
            "schema_id": "aiworkhub.source_graph.cache_receipt.v1",
            "reuse_previous_result": True,
            "content_sha256": cached["content_sha256"],
            "original_content_bytes": cached["bytes"],
        }
        receipt_bytes = len(json.dumps(
            receipt_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8"))
        use_receipt = compact_replay and receipt_bytes < int(cached["bytes"])
        if use_receipt:
            returned_content = receipt_payload
        elif isinstance(cached_result["content"], dict):
            returned_content = json.loads(json.dumps(cached_result["content"]))
        else:
            returned_content = cached_result["content"]
        returned_bytes = receipt_bytes if use_receipt else int(cached["bytes"])
        replay_bytes_avoided = max(0, int(cached["bytes"]) - returned_bytes)
        _append_audit(
            ctx, tool=tool, ok=True, cache_hit=True,
            hit_count=cached["hit_count"], bytes_returned=returned_bytes,
            authority_source=cached["authority_source"], authority_state=cached["authority_state"],
            authority_repo=query_repo,
            provenance="cache",
            payload={
                "mode": mode,
                "query_sha256": query_sha256,
                "target_sha256": target_sha256,
                "workflow_stage": effective_stage,
                "workflow_stage_source": stage_source,
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                "index_revision": index_identity["build_revision"],
                "index_finished_at": index_identity["finished_at"],
                "evidence_counts": cached["evidence_counts"],
                "output_cap_bytes": (
                    cached.get("output_cap_bytes")
                    or cached["result"].get("output_cap_bytes")
                ),
                "compact_replay": use_receipt,
                "replay_original_bytes": int(cached["bytes"]),
                "replay_returned_bytes": returned_bytes,
                "replay_bytes_avoided": replay_bytes_avoided,
                "provider_tokens_saved": None,
                "provider_token_savings_measured": False,
                "receipt_id": receipt_id,
            },
        )
        return {
            **cached_result,
            "workflow_stage": effective_stage,
            "workflow_stage_source": stage_source,
            "content": returned_content,
            "bytes": returned_bytes,
            "cache_hit": True,
            # Only a cache-hit reply says whether ``content`` is the receipt
            # or a verbatim replay; live replies do not carry the flag.
            "cache_receipt": use_receipt,
            "content_sha256": cached["content_sha256"],
            "receipt_id": receipt_id,
            "replay_original_bytes": int(cached["bytes"]),
            "replay_bytes_avoided": replay_bytes_avoided,
            "provider_tokens_saved": None,
            "provider_token_savings_measured": False,
        }

    _source_graph_phase("engine_query")
    literal_walk_state = ""
    resumed_fallback_step = ""
    try:
        with _with_source_graph_db(_source_graph_mod, binding.db_path):
            if mode == "bundle":
                payload = _source_graph_mod.bundle(query_repo, bundle_type, bounded_query, budget)
            elif mode == "slice":
                payload = _slice_scoped_payload(
                    _source_graph_mod, query_repo, scope, bounded_query, budget,
                )
            elif mode == "context":
                payload = _source_graph_mod.context_query(query_repo, bounded_query, budget)
            elif mode == "file" and read_root_file is not None:
                # A declared read root lies outside the repository the index
                # covers: the canonical answer is a miss by construction.
                payload = {
                    "mode": "file", "query": bounded_query, "budget": budget,
                    "matches": [], "candidate_files": [],
                    "found": False, "reason": "not_found",
                }
            elif mode == "file":
                # ``file`` is the one mode whose target can itself be the
                # exact authority being requested.  Prefer that scoped path
                # when it is indexed, while retaining the semantic-query
                # path as a fallback for directory-scoped calls.
                file_query_path = scope or bounded_query

                def _indexed(path: str) -> bool:
                    return _json_hit_count(
                        _source_graph_mod.file_query(query_repo, path, budget)
                    ) > 0

                # The declared target is one path even when it contains a
                # space, so only the rest of the query can name further paths.
                # A declared target the query does not name, or that is the
                # whole query, leaves the query nothing to list: it is never
                # probed, so the exact target is the only file read (B834).
                lists_paths = scope is None or (
                    scope != bounded_query and scope in bounded_query
                )
                target_path = (
                    scope
                    if scope is not None and lists_paths and _indexed(scope)
                    else None
                )
                rest = bounded_query.replace(target_path, " ") if target_path else bounded_query
                requested_paths = list(dict.fromkeys(
                    ([target_path] if target_path else [])
                    + (_source_graph_mod.file_query_paths(rest, _indexed) if lists_paths else [])
                ))
                if (
                    len(requested_paths) > 1
                    and bounded_query != scope
                    and not _indexed(bounded_query)
                ):
                    return _violation(
                        ctx, tool, "file_mode_one_path_per_call",
                        requested_paths=requested_paths,
                        valid_next_call=(
                            "mode=file reads one path per call: issue a separate "
                            "mode=file call for each path in requested_paths."
                        ),
                    )
                file_range = (
                    _source_graph_mod.parse_file_line_range(bounded_query) if scope else None
                )
                if file_range is not None:
                    payload = _source_graph_mod.file_query(
                        query_repo, file_query_path, budget, line_range=file_range,
                    )
                else:
                    payload = _source_graph_mod.file_query(query_repo, file_query_path, budget)
                    if (
                        scope is not None
                        and file_query_path != bounded_query
                        and _json_hit_count(payload) == 0
                    ):
                        payload = _source_graph_mod.file_query(query_repo, bounded_query, budget)
            elif mode == "function":
                payload, selector_resolved = _selector_scoped_payload(
                    _source_graph_mod.function_query, query_repo, scope, bounded_query, budget,
                    path_scoped_fn=lambda repo, query, limit, prefix: (
                        _source_graph_mod.function_query(repo, query, limit, path_prefix=prefix)
                    ),
                )
            elif mode == "class":
                payload = _source_graph_mod.class_query(query_repo, bounded_query, budget)
            elif mode == "body":
                payload, selector_resolved = _selector_scoped_payload(
                    _source_graph_mod.body_query, query_repo, scope, bounded_query, budget,
                    path_scoped_fn=lambda repo, query, limit, prefix: (
                        _source_graph_mod.body_query(repo, query, limit, path_prefix=prefix)
                    ),
                )
            elif mode == "bodygrep":
                fallback = _bodygrep_fallback_kwargs(ctx, query_repo)
                payload, resumed_fallback_step = _bodygrep_resume_page(
                    _source_graph_mod, query_repo, bounded_query, budget, scope, cursor,
                    **fallback,
                )
                payload, literal_walk_state = _bodygrep_literal_walk(
                    _source_graph_mod, query_repo, bounded_query, budget, scope, payload,
                    **fallback,
                )
            elif mode == "impact":
                payload = _source_graph_mod.impact(query_repo, bounded_query, budget)
            elif mode == "trace":
                payload = _source_graph_mod.trace(query_repo, bounded_query, budget)
            elif mode == "deps":
                payload = _source_graph_mod.deps_query(query_repo, bounded_query, budget)
            elif mode == "focus":
                payload = _source_graph_mod.focus(query_repo, bounded_query, budget)
            else:
                payload = _source_graph_mod.analytics_query(
                    query_repo, mode, bounded_query, budget,
                    target=scope, cursor=cursor,
                )
    except _source_graph_mod.SourceGraphError as exc:
        return _violation_with_hint(ctx, tool, str(exc)[:160], query_repo)
    if read_root_file is None:
        payload, overlay_applied = _apply_rework_overlay_query(
            ctx,
            mode,
            bounded_query,
            scope,
            budget,
            canonical_payload=payload,
            view=overlay_view,
        )
    else:
        overlay_applied = False
    # NF-2026-01092: set once the raw-window fallback ran (served or refused);
    # its bytes are read live from disk, so the reply is never cached.
    raw_window_attempted = False
    raw_window_served = False
    if (
        mode == "file"
        and scope is not None
        and (
            read_root_file is not None
            or _json_hit_count(payload) == 0
            # A live file the AST cannot index (JSON, a mid-edit parse) is
            # digest-bound in the view; its exact worktree bytes are the read.
            or (
                overlay_view is not None
                and scope in overlay_view.live_paths
                and scope in overlay_view.digest_refs
            )
        )
    ):
        raw_window_attempted = True
        raw_root, raw_relative = read_root_file or (ctx.repo, scope)
        raw_relative, raw_display, raw_range = _raw_window_request(
            raw_root, raw_relative, scope, bounded_query, target,
        )
        exact_payload, raw_window_refusal = _unindexed_raw_window(
            raw_root, raw_relative, raw_display, raw_range,
        )
        if exact_payload is not None:
            payload = exact_payload
            if read_root_file is None and binding.sealed_path_hashes:
                _attach_sealed_raw_window_freshness(
                    payload, dict(binding.sealed_path_hashes),
                )
            # Only a window whose ``:START-END`` suffix was split off the
            # scope bypasses the prefix filter (it would drop the bare path).
            raw_window_served = raw_display != scope
        elif raw_window_refusal and raw_window_refusal != "not_found" and isinstance(payload, dict):
            payload["raw_window_refused"] = raw_window_refusal
    # The engine result before any wrapper scope filter: the zero-hit cascade
    # and the truthful ``retrieval_reason`` both read it.
    unscoped_payload = payload
    selector_scoped = scope is not None and (
        mode == "slice"
        or (mode in SOURCE_GRAPH_SYMBOL_SELECTOR_MODES and selector_resolved)
    )
    if selector_scoped:
        # A selector-mode ``target`` is an exact symbol selector (often a
        # qualname emitted by focus.recommended_next_steps), not a file-prefix
        # response filter -- a file path never starts with a qualname, so the
        # prefix filter would drop every resolved symbol.  ``slice`` returns its
        # resolved dependency neighborhood verbatim (already validated against
        # the read gate above).  A resolved body/function symbol must still
        # honour the read gate: one whose file is an excluded path is refused
        # BY NAME so the caller learns it exists and why it is out of scope,
        # never an empty result that reads as "no such symbol".
        if mode in SOURCE_GRAPH_SYMBOL_SELECTOR_MODES:
            refusal, payload = _enforce_selector_allowlist(ctx, tool, payload)
            if refusal is not None:
                return refusal
        if isinstance(payload, dict):
            payload.setdefault("scope", "target_selector")
    elif scope is not None and (
        is_analytic_mode or read_root_file is not None or raw_window_served
        or isinstance(payload, dict) and payload.get("target_match") == "name_prefix"
    ):
        # A read-root raw window (NF-2026-01092) is already exactly the
        # confined target; it is not a repository-relative prefix to filter.
        # Neither is a served worktree raw window whose target carried a
        # ``:START-END`` suffix the read split off (NF-2026-01098).
        # ``analytics_query`` already applied ``target``/``cursor`` as the
        # sole in-engine authority (scoping, pagination, coverage truth).
        # Re-running the generic path-prefix filter here would be a second,
        # independent filter pass that can silently diverge from what the
        # engine already decided -- e.g. dropping rows the engine already
        # excluded for a different reason, or keeping stale unscoped rows
        # the engine never should have emitted. Trust the engine's payload
        # verbatim instead of re-deriving scope in the wrapper.
        pass
    elif scope is not None:
        unscoped_payload = payload
        payload = _filter_by_scope(payload, scope) or {}
        # ``_filter_by_scope`` deliberately treats bare string-list entries
        # as file paths because Source Graph emits several path-only lists.
        # Query tokens are also a string list, but they are retrieval
        # provenance rather than repository paths.  Restore that bounded
        # metadata after the security filter so a scoped zero-hit response
        # never erases the query that was actually evaluated (NF-71).
        if isinstance(payload, dict) and isinstance(unscoped_payload, dict):
            query_tokens = unscoped_payload.get("query_tokens")
            if not isinstance(query_tokens, list):
                query_tokens = _source_graph_mod._query_tokens(bounded_query)
            if isinstance(query_tokens, list):
                payload["query_tokens"] = list(query_tokens)
                payload["query_tokens_source"] = str(
                    unscoped_payload.get("query_tokens_source") or "query"
                )
        # An exact body symbol can legitimately live in a second coordinator-
        # declared target even when the model carried forward a narrower
        # orientation target.  The declared focus list still decides WHERE to
        # broaden (it is ordering, not the read gate any more, NF-2026-02363),
        # and the read gate still refuses excluded paths, so a broadened row is
        # never one the worker could not have read by naming it.
        if mode == "body" and _json_hit_count(payload) == 0:
            matches = (
                unscoped_payload.get("matches")
                if isinstance(unscoped_payload, dict)
                else None
            )
            permitted_matches = []
            for match in matches if isinstance(matches, list) else []:
                if not isinstance(match, dict):
                    continue
                file_path = str(match.get("file_path") or match.get("file") or "")
                # An unattributable match is never broadened in: both
                # predicates refuse an empty path.
                if _selector_match_in_scope(
                    file_path, ctx.source_graph_targets,
                ) and _source_graph_read_refusal(ctx, file_path) is None:
                    permitted_matches.append(match)
            if permitted_matches:
                bounded_matches = permitted_matches[:budget]
                payload = {
                    "mode": "body",
                    "query": bounded_query,
                    "budget": budget,
                    "matches": bounded_matches,
                    "candidate_files": sorted({
                        str(match.get("file_path") or match.get("file") or "")
                        for match in bounded_matches
                        if str(match.get("file_path") or match.get("file") or "")
                    }),
                    "truncated": bool(unscoped_payload.get("truncated")),
                    "scope": "declared_target_fallback",
                    "requested_target": scope,
                }
        if isinstance(payload, dict) and payload:
            payload.setdefault("scope", "target")

    # Server-side, single-turn zero-hit cascade (source_graph-4/5): the next
    # expression is deterministic, so the server runs it instead of handing
    # back a bare zero and waiting for the model to retype the query.
    fallback_step = resumed_fallback_step
    if (
        mode in SOURCE_GRAPH_FALLBACK_MODES
        and not overlay_applied
        and read_root_file is None
        and isinstance(payload, dict)
        and _json_hit_count(payload) == 0
        # A resumed bodygrep page must keep its scan cursor. Replacing a
        # zero-hit page with a from-scratch fallback would restart at the
        # alphabetical beginning and drop the files this page has not reached.
        and not (mode == "bodygrep" and cursor)
        # A bounded literal walk that stopped early has NOT proven absence; the
        # token fallback runs only once the literal walk completed with zero hits.
        and literal_walk_state != "incomplete"
        # NF-2026-02535: an unsupported_target page searched nothing; it is
        # terminal for that target and never re-answered by a token fallback.
        and not _is_unsupported_target_page(payload)
    ):
        _source_graph_phase("zero_hit_fallback")
        fallback = _source_graph_zero_hit_fallback(
            ctx, _source_graph_mod, query_repo,
            mode=mode, query=bounded_query, scope=scope, budget=budget,
            unscoped_payload=unscoped_payload, primary_payload=payload,
        )
        if fallback is not None:
            payload, fallback_step = fallback
    if (
        mode in {"focus", "slice"}
        and isinstance(payload, dict)
        and payload
        and not fallback_step
        and _json_hit_count(payload) == 0
    ):
        payload.setdefault(
            "retrieval_reason",
            "no_ranked_match_within_target"
            if scope is not None and _json_hit_count(unscoped_payload) > 0
            else "no_ranked_semantic_match",
        )
        if scope is not None:
            payload["requested_target"] = scope

    # Stale per-file freshness is answered from an inline re-extraction of
    # that file rather than handed back as stale line numbers (source_graph-8).
    refreshed_files: list[str] = []
    if (
        isinstance(payload, dict) and payload and not overlay_applied
        and read_root_file is None
    ):
        _source_graph_phase("inline_refresh")
        refreshed_files = _inline_refresh_stale_rows(_source_graph_mod, query_repo, payload)

    # NF-2026-03243: one common exit for EVERY mode. A file indexed before its
    # glob entered deny_read stays in the index until the next refresh, and the
    # analytic/graph engine functions never consult the policy; drop each row,
    # path string and symbol qualname naming it before the read gate, paging
    # and byte fitting. No globs -> the helper returns the same object.
    if isinstance(payload, dict) and payload:
        payload = _source_graph_mod._deny_scrub_payload(
            payload, _source_graph_mod._deny_read_globs(query_repo),
        )

    # One READ-gate pass over the final payload, every mode alike: unscoped
    # body/bodygrep/focus/file rows, fallback rows and slice neighborhoods from
    # an excluded path (deny_read, private state, outside the repo) never leave.
    # A read-root raw window already passed the same predicate root-relative
    # (``_read_root_file_target``); its absolute path would read as outside.
    if isinstance(payload, dict) and payload and read_root_file is None:
        payload, read_gate_filtered = _apply_source_graph_read_gate(ctx, payload)
        if read_gate_filtered:
            payload["read_gate_filtered"] = read_gate_filtered
    if resolution_note is None and not fallback_step and mode in _RESOLUTION_NOTE_MODES:
        resolution_note = _symbol_resolution_note(
            bounded_query, payload,
            via="target_selector" if selector_resolved else "path_scope",
        )

    if files_only and isinstance(payload, dict):
        # NF-2026-03170: the last step, after the read gate: one {file, matches} row per file.
        from . import source_graph_bodygrep_named as _named_mod

        payload = _named_mod.files_only_reply(payload)
    hit_payload = (
        {key: value for key, value in payload.items() if key != "overlay"}
        if isinstance(payload, dict)
        else payload
    )
    if overlay_applied and mode in {
        "focus", "file", "function", "class", "body", "bodygrep", "symbols",
    }:
        matches = payload.get("matches") if isinstance(payload, dict) else None
        hit_count = len(matches) if isinstance(matches, list) else 0
    else:
        hit_count = _json_hit_count(hit_payload)
    fallback_hit_count = _json_fallback_hit_count(hit_payload) if fallback_step else 0
    # Evidence counts and hit count describe the FULL engine result, before
    # the wrapper's fit trims the returned bytes.
    evidence_counts = _source_graph_evidence_counts(payload)
    output_cap_bytes = _source_graph_output_cap(mode)

    authority_source = "rework_overlay" if overlay_applied else binding.authority_source
    authority_state = (
        "request_scoped_worktree" if overlay_applied else binding.authority_state
    )
    target_request_id = (
        str(ctx.rework_overlay_packet.get("predecessor_request_id") or "")
        if overlay_applied and ctx.rework_overlay_packet is not None
        else binding.target_request_id
    )
    target_task_id = (
        str(ctx.rework_overlay_packet.get("predecessor_task_id") or "")
        if overlay_applied and ctx.rework_overlay_packet is not None
        else binding.target_task_id
    )
    packet_sha256 = (
        overlay_view.snapshot_sha256
        if overlay_applied and overlay_view is not None
        else binding.packet_sha256
    )

    if lines_window is not None:
        # NF-2026-02509: ``mode="lines"`` answers the SAME ranged window the
        # file branch above produced (freshness, READ gate and candidate
        # overlay already applied) as numbered text in a minimal envelope.
        lines_reply = _source_graph_mod.lines_reply_from_file_payload(
            payload, lines_window[0], defaulted=lines_window[1],
        )
        if lines_reply is None:
            return _violation(
                ctx, tool, "lines_window_unavailable",
                requested_target=scope,
                **_suggest_mod.lines_window_detail(payload, query_repo, scope),
                valid_next_call=(
                    "mode=lines needs an exact file target that Source Graph or the "
                    "worktree can serve and a START-END range inside the file."
                ),
            )
        _append_audit(
            ctx, tool=tool, ok=True, cache_hit=False, hit_count=hit_count,
            bytes_returned=len(json.dumps(
                lines_reply, ensure_ascii=False, separators=(",", ":"),
            ).encode("utf-8")),
            authority_source=authority_source,
            authority_state=authority_state,
            authority_repo=query_repo,
            provenance=ctx.provenance or "live",
            payload={
                "mode": "lines",
                "query_sha256": query_sha256,
                "target_sha256": target_sha256,
                "workflow_stage": effective_stage,
                "workflow_stage_source": stage_source,
                "declared_workflow_stage": workflow_stage,
                "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
                "index_revision": index_identity["build_revision"],
                "index_finished_at": index_identity["finished_at"],
                "evidence_counts": evidence_counts,
                "target_request_id": target_request_id,
                "target_task_id": target_task_id,
                "packet_sha256": packet_sha256,
                "receipt_id": receipt_id,
                "line_start": lines_reply["line_start"],
                "line_end": lines_reply["line_end"],
            },
        )
        return lines_reply

    # Model-facing envelope (source_graph-3): only what drives the next call.
    # Index generation, evidence counts, the cap, authority state and the
    # candidate/rework identity block live in the authenticated ledger row
    # named by ``receipt_id``.  ``authority_source``, ``authority_repo`` and
    # ``index_revision`` stay: receipt verification (task_decomposition) reads
    # them off the reply, and the source tells a rework worker which tree
    # answered.  Empty identity fields are omitted rather than sent as "".
    meta: dict[str, Any] = {
        "ok": True,
        "tool": tool,
        "mode": mode,
        "workflow_stage": effective_stage,
        "workflow_stage_source": stage_source,
        "query": requested_query,
        "target": scope,
        "hit_count": hit_count,
        "cache_hit": False,
        "authority_source": authority_source,
        "authority_repo": str(query_repo),
        "index_revision": index_identity["build_revision"],
        "receipt_id": receipt_id,
    }
    if resolution_note is not None:
        # NF-2026-02456: the envelope (not only ``content``) names both the
        # caller's request and what was served, so a rewrite is never silent
        # and survives the cache replay and continuation pages.
        meta["resolution_note"] = resolution_note
    if fallback_step:
        meta["retrieval_reason"] = f"{SOURCE_GRAPH_FALLBACK_REASON_PREFIX}{fallback_step}"
        meta["fallback_hit_count"] = fallback_hit_count
    elif (
        isinstance(payload, dict)
        and payload.get("retrieval_reason") == UNINDEXED_RAW_WINDOW_REASON
    ):
        # A raw window is a server-side fallback: hit_count stays 0 (it never
        # satisfies the live Source Graph gate) and the row is counted here.
        meta["retrieval_reason"] = UNINDEXED_RAW_WINDOW_REASON
        matches = payload.get("matches")
        meta["fallback_hit_count"] = len(matches) if isinstance(matches, list) else 0
    elif isinstance(payload, dict) and isinstance(payload.get("retrieval_reason"), str):
        meta["retrieval_reason"] = payload["retrieval_reason"]
    if isinstance(payload, dict) and isinstance(payload.get("freshness"), str):
        meta["freshness"] = payload["freshness"]
    if authority_source == "candidate_overlay" and isinstance(payload, dict):
        # NF-2026-02356: the reviewer's step-1 proof is freshness.state plus a
        # source hash for the listed path.  It used to live only inside
        # ``content``; once a large reply is outer-paged, ``content`` is an
        # opaque byte slice and pages after the first carried just the bare
        # string above.  Lift the single file's freshness onto the envelope,
        # which every continuation page reuses verbatim.
        file_freshness = _single_file_freshness(payload)
        if file_freshness is not None:
            meta["freshness"] = file_freshness
    if refreshed_files:
        meta["refresh"] = "inline"
    for key, value in (
        ("target_request_id", target_request_id),
        ("target_task_id", target_task_id),
        ("packet_sha256", packet_sha256),
    ):
        if value:
            meta[key] = value

    # Fit, do not page (source_graph-1): every analytic mode is trimmed to the
    # outer cap in one plain-JSON page; exact-content modes keep their bytes
    # and page below.
    _source_graph_phase("compact")
    fit_dropped: list[str] = []
    # NF-2026-03146: a bodygrep reply whose lean form fits the cap is neither fit nor spilled.
    lean_view = lean_bodygrep.lean(payload, requested_query, scope)
    if mode not in SOURCE_GRAPH_EXACT_CONTENT_MODES and isinstance(payload, dict) and not (
        lean_bodygrep.fits(meta, payload, lean_view, output_cap_bytes, _serialized_response_bytes)
    ):
        payload, fit_dropped = _fit_response_payload(
            _source_graph_mod, payload, meta, output_cap_bytes,
            repo=_source_graph_spill_repo(binding, ctx.authority_repo),
        )
        lean_view = lean_bodygrep.lean(payload, requested_query, scope)
    raw_text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    try:
        canonical_bytes = _canonical_json_bytes(tool, raw_text)
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    # Payload loss is the ONLY internal truncation: the engine truncated, it
    # signalled a continuation cursor, or the wrapper's fit dropped evidence
    # (declared through the payload's own ``truncated``).  Response size alone
    # is never classified as internal -- that is outer pagination (below).
    internal_truncated = _payload_internal_truncation(payload)
    full_content_sha256 = hashlib.sha256(canonical_bytes).hexdigest()
    meta["internal_truncated"] = internal_truncated
    if mode == "bodygrep" and isinstance(payload, dict):
        # hit_count is this page only. A truncated scan is not a complete
        # answer: keep truncated=true, and surface the same next_cursor the
        # payload already returns so it can be passed back unchanged as cursor.
        if payload.get("scan_truncated"):
            meta["scan_truncated"] = True
        # NF-2026-01059: "incomplete" vs "complete" is passed through unchanged,
        # so a zero hit_count from a capped scan never reads as a negative result.
        result_state = payload.get("result_state")
        if isinstance(result_state, str) and result_state:
            meta["result_state"] = result_state
        for count_key in ("files_scanned", "files_total"):
            count_value = payload.get(count_key)
            if isinstance(count_value, int) and not isinstance(count_value, bool):
                meta[count_key] = count_value
        scan_cursor = payload.get("next_cursor")
        if isinstance(scan_cursor, str) and scan_cursor:
            meta["next_cursor"] = scan_cursor
    ledger_meta: dict[str, Any] = {
        "authority_source": authority_source,
        "authority_state": authority_state,
        "evidence_counts": evidence_counts,
        "output_cap_bytes": output_cap_bytes,
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "packet_sha256": packet_sha256,
    }

    # A raw window (or its refusal) reflects live disk bytes the index
    # generation cannot see, so it is never replayed from the cache.
    cacheable = generation_is_definite and not raw_window_attempted
    bytes_returned = len(canonical_bytes)
    result = {
        **meta,
        "truncated": internal_truncated,
        "outer_truncated": False,
        "bytes": bytes_returned,
        "content": payload,
        "content_sha256": full_content_sha256,
    }
    page_sha256 = ""
    if _serialized_response_bytes({**result, "content": lean_view or payload}) > output_cap_bytes:
        # Exact-content modes (and the pathological analytic reply the fit
        # could not bring under the cap) page their exact bytes through the
        # signed continuation store.
        bind = _continuation_bind(
            ctx,
            mode=mode,
            query=bounded_query,
            target=scope,
            budget=budget,
            bundle_type=bundle_type,
            workflow_stage=workflow_stage,
            content_sha256=full_content_sha256,
            index_identity=index_identity,
            authority_source=authority_source,
            authority_state=authority_state,
            authority_repo=str(query_repo),
            packet_sha256=str(packet_sha256),
            target_request_id=str(target_request_id),
            target_task_id=str(target_task_id),
        )
        if len(canonical_bytes) > SOURCE_GRAPH_CONTINUATION_MAX_BYTES:
            return _violation(ctx, tool, "continuation_payload_too_large")
        store_id = secrets.token_hex(16)
        try:
            chunk_size = _continuation_chunk_size_for_cap(
                store_id=store_id,
                meta=meta,
                canonical_bytes=canonical_bytes,
                content_sha256=full_content_sha256,
                output_cap_bytes=output_cap_bytes,
            )
        except WorkerToolError as exc:
            return _violation(ctx, tool, str(exc)[:160])
        page_count = len(_continuation_page_bounds(canonical_bytes, chunk_size))
        stored_id = _continuation_put(
            canonical_bytes=canonical_bytes,
            content_sha256=full_content_sha256,
            bind=bind,
            meta=meta,
            store_id=store_id,
            chunk_size=chunk_size,
            page_count=page_count,
            ledger_meta=ledger_meta,
        )
        if stored_id is None:
            return _violation(ctx, tool, "continuation_payload_too_large")
        result, bytes_returned = _continuation_page_result(
            store_id=store_id,
            page_index=0,
            start=0,
            meta=meta,
            canonical_bytes=canonical_bytes,
            chunk_size=chunk_size,
            page_count=page_count,
            content_sha256=full_content_sha256,
        )
        page_sha256 = str(result["page_sha256"])
        # A paginated page is a partial view of the response; never cache it.
        cacheable = False
    else:
        result["content"] = _compact_source_graph_content(payload, result)

    if cacheable:
        _source_graph_cache_store(cache_key, {
            "result": result, "hit_count": hit_count, "bytes": bytes_returned,
            "content_sha256": full_content_sha256,
            "authority_source": authority_source,
            "authority_state": authority_state,
            "evidence_counts": evidence_counts,
            "output_cap_bytes": output_cap_bytes,
        })
    audit_payload: dict[str, Any] = {
        "mode": mode,
        "query_sha256": query_sha256,
        "target_sha256": target_sha256,
        "workflow_stage": effective_stage,
        "workflow_stage_source": stage_source,
        "declared_workflow_stage": workflow_stage,
        "latency_ms": round((time.perf_counter() - started) * 1000.0, 3),
        "index_revision": index_identity["build_revision"],
        "index_finished_at": index_identity["finished_at"],
        "evidence_counts": evidence_counts,
        "output_cap_bytes": output_cap_bytes,
        "target_request_id": target_request_id,
        "target_task_id": target_task_id,
        "packet_sha256": packet_sha256,
        "internal_truncated": internal_truncated,
        "outer_truncated": result["outer_truncated"],
        "page_index": result.get("page_index", 0),
        "receipt_id": receipt_id,
    }
    if fit_dropped:
        audit_payload["fit_dropped"] = fit_dropped[:16]
    if fallback_step:
        audit_payload["fallback_step"] = fallback_step
        audit_payload["fallback_hit_count"] = fallback_hit_count
    if refreshed_files:
        audit_payload["refresh"] = "inline"
        audit_payload["refreshed_files"] = refreshed_files[:8]
    if page_sha256:
        audit_payload["page_sha256"] = page_sha256
    # ``hit_count`` on the ledger row is the PRIMARY count: a fallback result
    # keeps it at zero so the zero-hit KPI records the miss and the live gate
    # is never inflated by a broadened retrieval.
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=False, hit_count=hit_count, bytes_returned=bytes_returned,
        authority_source=authority_source,
        authority_state=authority_state,
        authority_repo=query_repo,
        # A fresh, authoritative, non-cache result is a live provider call by
        # default, but a coordinator-side launch-time prefetch carries
        # ctx.provenance == "prefetch" and must never be credited as live.
        provenance=ctx.provenance or "live",
        payload=audit_payload,
    )
    return result


def source_graph_recommendation_roundtrip_gate(
    ctx: WorkerToolContext,
    *,
    sample_limit: int = 6,
) -> dict[str, Any]:
    """Replay emitted guidance through the production MCP wrapper path.

    The manager MCP delegates to :func:`source_graph_query`, so this single
    probe exercises the shared manager/worker wrapper, including authority
    resolution, bounded canonical JSON, hit counting and cache behavior.  A
    direct engine replay is performed only after a wrapper miss so the defect
    is attributed to either emission/engine or wrapper handling.
    """

    from . import source_graph as _source_graph_mod

    sample_limit = max(1, min(int(sample_limit), 16))
    try:
        binding = _resolve_source_graph_db(ctx)
        conn = _source_graph_mod.connect(binding.db_path, read_only=True)
        try:
            seeds = [
                str(row["qualname"])
                for row in conn.execute(
                    "SELECT qualname FROM entities WHERE qualname != '' "
                    "ORDER BY confidence DESC, qualname, file_path LIMIT ?",
                    (sample_limit,),
                )
            ]
        finally:
            conn.close()
    except (WorkerToolError, OSError, sqlite3.Error) as exc:
        return {
            "schema_id": "aiworkhub.source_graph.recommendation_roundtrip.v1",
            "ok": False,
            "status": "probe_unavailable",
            "error": f"{type(exc).__name__}:{exc}"[:240],
            "sampled_symbols": 0,
            "emitted": 0,
            "resolved": 0,
            "resolvability_ratio": None,
            "failures": [],
        }

    emitted: dict[tuple[str, str], dict[str, str]] = {}
    seed_failures: list[dict[str, str]] = []
    for seed in seeds:
        focus_result = source_graph_query(
            ctx, mode="focus", query=seed, budget=16,
            workflow_stage="orientation",
        )
        if not focus_result.get("ok") or int(focus_result.get("hit_count") or 0) < 1:
            seed_failures.append({
                "kind": "focus_seed",
                "value": seed,
                "layer": "wrapper",
                "reason": str(focus_result.get("error") or "zero_hits")[:160],
            })
            continue
        payload = _source_graph_payload(focus_result)
        if payload is None:
            seed_failures.append({
                "kind": "focus_seed",
                "value": seed,
                "layer": "wrapper",
                "reason": "non_json_content",
            })
            continue
        for raw_step in payload.get("recommended_next_steps") or []:
            if not isinstance(raw_step, str) or ":" not in raw_step:
                continue
            mode, value = raw_step.split(":", 1)
            if mode in {"slice", "context"} and value.strip():
                emitted[(mode, value.strip())] = {
                    "kind": "recommended_next_step", "source": seed,
                }
        for raw_file in payload.get("candidate_files") or []:
            if isinstance(raw_file, str) and raw_file.strip():
                emitted[("file", raw_file.strip())] = {
                    "kind": "candidate_file", "source": seed,
                }

    failures = list(seed_failures)
    resolved = 0
    for (mode, value), origin in sorted(emitted.items()):
        wrapped = source_graph_query(
            ctx,
            mode=mode,  # type: ignore[arg-type]
            query=value,
            budget=16,
            workflow_stage="orientation",
        )
        if wrapped.get("ok") and int(wrapped.get("hit_count") or 0) >= 1:
            resolved += 1
            continue
        try:
            if mode == "slice":
                direct = _source_graph_mod.slice_(ctx.authority_repo, value, 16)
            elif mode == "context":
                direct = _source_graph_mod.context_query(ctx.authority_repo, value, 16)
            else:
                direct = _source_graph_mod.file_query(ctx.authority_repo, value, 16)
            direct_hits = _json_hit_count(direct)
        except (OSError, sqlite3.Error, _source_graph_mod.SourceGraphError):
            direct_hits = 0
        failures.append({
            "kind": origin["kind"],
            "value": f"{mode}:{value}",
            "source": origin["source"],
            "layer": "wrapper" if direct_hits >= 1 else "engine_or_emission",
            "reason": str(wrapped.get("error") or "zero_hits")[:160],
        })

    total = len(emitted)
    ratio = (resolved / total) if total else None
    no_guidance = bool(seeds) and total == 0
    ok = not failures and not no_guidance
    return {
        "schema_id": "aiworkhub.source_graph.recommendation_roundtrip.v1",
        "ok": ok,
        "status": "ready" if ok else "guidance_degraded",
        "build_revision": _source_graph_mod.BUILD_REVISION,
        "sampled_symbols": len(seeds),
        "emitted": total,
        "resolved": resolved,
        "resolvability_ratio": round(ratio, 6) if ratio is not None else None,
        "no_guidance_emitted": no_guidance,
        "failures": failures[:32],
        "measurement_boundary": "full_shared_mcp_wrapper_roundtrip",
    }


def _session_timestamp(value: Any) -> datetime | None:
    """A stored document timestamp as aware UTC, or ``None`` when unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _session_freshness(timestamps: Sequence[Any]) -> dict[str, Any]:
    """Judge the newest readable write among exactly the rows a reply returns.

    ``unknown`` covers no rows, no readable timestamp and a newest write further
    in the future than clock skew explains: none of those proves currency.
    """
    dated = [
        (parsed, str(value)) for value in timestamps
        if (parsed := _session_timestamp(value)) is not None
    ]
    freshness: dict[str, Any] = {
        "state": "unknown", "last_write_at": None, "age_seconds": None,
        "stale_after_seconds": SESSION_STALE_AFTER_SECONDS,
        "unreadable_timestamp_count": len(timestamps) - len(dated),
    }
    if not dated:
        freshness["reason"] = "no_readable_timestamp" if timestamps else "no_rows"
        return freshness
    newest, freshness["last_write_at"] = max(dated)
    age = (datetime.now(timezone.utc) - newest).total_seconds()
    if age < -SESSION_CLOCK_SKEW_SECONDS:
        freshness["reason"] = "newest_timestamp_in_future"
        return freshness
    freshness["age_seconds"] = max(0, int(age))
    freshness["state"] = (
        "stale" if freshness["age_seconds"] > SESSION_STALE_AFTER_SECONDS else "current"
    )
    return freshness


def _session_decision_item(row: sqlite3.Row) -> dict[str, Any]:
    """The bounded identity of one stored review decision.

    The path list sorts first in the stored JSON and can fill a whole snippet,
    so the fields are read by name; an unreadable document says so.
    """
    keys = row.keys()
    item: dict[str, Any] = {
        "source_id": row["source_id"],
        "timestamp": row["timestamp"] if "timestamp" in keys else None,
    }
    try:
        stored = json.loads(row["content"] or "")
    except ValueError:
        stored = None
    if not isinstance(stored, dict):
        return {**item, "decision": "unreadable", "snippet": str(row["content"] or "")[:SESSION_SNIPPET_CHARS]}
    for name in ("decision", "task_id", "request_id", "failure_category"):
        item[name] = str(stored.get(name) or "")[:SESSION_SNIPPET_CHARS]
    return item


def session_current_state(
    ctx: WorkerToolContext, *, limit: int = 12, decision_source_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Bounded Session Manager current-state, scoped to this task's topic.

    ``freshness`` judges only the returned rows.  ``decision_source_ids`` names
    the calling manager session's own review-decision documents; it comes from
    the verified manager route and is ignored for any non-manager context.

    Self-contained (B878): reads the canonical transcript-graph database
    directly (``documents`` / ``documents_fts``) in-process, bounded to
    ``limit`` rows ordered most-recent-first. This is a deliberately
    simplified reimplementation of ``AITools/transcript_graph.py``'s
    ``current_state`` (no authority-class ranking, supersession, or conflict
    detection) -- that engine is a large, standalone module this worker
    surface must not depend on or shell out to; what it preserves is the
    bounded, evidence-with-source-id contract the caller actually relies on.
    The ``sessions`` component's own database is still resolved and required
    to exist (matching the registry's authority contract for that
    component) even though this simplified query does not read its rows.
    """

    tool = "session_current_state"
    refused = _blind_card_refusal(ctx, tool)
    if refused is not None:
        return refused
    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "session_manager"):
        return feature_settings.disabled_result("session_manager")
    try:
        limit = max(MIN_LIMIT, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        return _violation(ctx, tool, "invalid_limit")
    try:
        session_binding = _resolve_authority_db(ctx, component="sessions", db_id="session")
        graph_binding = _resolve_authority_db(ctx, component="sessions", db_id="transcript")
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    try:
        con = _open_readonly_db(graph_binding.db_path, tool=tool)
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    try:
        doc_columns = {
            str(row[1])
            for row in con.execute("PRAGMA table_info(documents)").fetchall()
        }
        selected_columns = [
            column for column in (
                "doc_id", "source", "source_id", "session_id", "timestamp",
                "kind", "speaker", "content", "tags",
            )
            if column in doc_columns
        ]
        if not {"source_id", "content"}.issubset(selected_columns):
            raise WorkerToolError("transcript_schema_missing_core_columns")
        clauses: list[str] = []
        params: list[Any] = []
        if "tags" in doc_columns:
            clauses.append("tags = ?")
            params.append(ctx.session_topic)
        if "source_id" in doc_columns:
            topic_like = _sqlite_like_literal(ctx.session_topic)
            clauses.append("(source_id = ? OR source_id LIKE ? ESCAPE '\\')")
            params.extend((ctx.session_topic, f"%:{topic_like}"))
        order_by = "timestamp DESC" if "timestamp" in doc_columns else "rowid DESC"
        if "doc_id" in doc_columns:
            order_by += ", doc_id DESC"
        select_sql = f"SELECT {','.join(selected_columns)} FROM documents "
        match_kind = ""
        if not clauses:
            rows = []
        else:
            rows = con.execute(
                select_sql
                + f"WHERE {' OR '.join(clauses)} "
                + f"ORDER BY {order_by} LIMIT ?",
                (*params, limit),
            ).fetchall()
            if rows:
                match_kind = "exact_source"
        # Manager-only broadening (startup-3).  A worker's topic is injected
        # by the coordinator and its isolation is a security property (a
        # worker never reads another task's rows), so only a verified manager
        # context -- whose typed topic is a guess at server-generated ids like
        # ``manager:<provider>:<thread>:<topic>`` -- falls through to its own
        # thread's rows, then to rows whose content mentions the topic.  Each
        # step is labelled ``match_kind`` so a broadened hit is never mistaken
        # for an exact one.
        manager_identity = _manager_thread_identity(ctx)
        if not rows and manager_identity is not None and "source_id" in doc_columns:
            provider, session_id = manager_identity
            own_prefix = _sqlite_like_literal(f"manager:{provider}:{session_id}:") + "%"
            rows = con.execute(
                select_sql + f"WHERE source_id LIKE ? ESCAPE '\\' ORDER BY {order_by} LIMIT ?",
                (own_prefix, limit),
            ).fetchall()
            if rows:
                match_kind = "own_thread"
        if not rows and manager_identity is not None:
            content_like = "%" + _sqlite_like_literal(ctx.session_topic) + "%"
            rows = con.execute(
                select_sql + f"WHERE content LIKE ? ESCAPE '\\' ORDER BY {order_by} LIMIT ?",
                (content_like, limit),
            ).fetchall()
            if rows:
                match_kind = "content_substring"
        # A separate section with its own timestamps: a decision is another topic's
        # write, so it must not refresh this topic's evidence or freshness.
        manager_fields: dict[str, Any] = {}
        if manager_identity is not None:
            own_ids = tuple(decision_source_ids)
            decision_rows = con.execute(
                select_sql
                + f"WHERE source_id IN ({','.join('?' * len(own_ids))}) "
                + f"ORDER BY {order_by} LIMIT ?",
                (*own_ids, SESSION_REVIEW_DECISION_LIMIT + 1),
            ).fetchall() if own_ids else []
            manager_fields = {
                "review_decisions": [
                    _session_decision_item(row)
                    for row in decision_rows[:SESSION_REVIEW_DECISION_LIMIT]
                ],
                "review_decisions_truncated": len(decision_rows) > SESSION_REVIEW_DECISION_LIMIT,
            }
        store_rows = int(con.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
    except sqlite3.Error as exc:
        return _violation(ctx, tool, f"tool_query_failed:{tool}:{exc}"[:160])
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    finally:
        con.close()

    evidence_rows: list[tuple[dict[str, Any], str]] = []
    for ordinal, row in enumerate(rows):
        item = {
            "source": row["source"] if "source" in row.keys() else "",
            "source_id": row["source_id"],
            "session_id": row["session_id"] if "session_id" in row.keys() else None,
            "topic": row["tags"] if "tags" in row.keys() else ctx.session_topic,
            "speaker": row["speaker"] if "speaker" in row.keys() else "",
            "timestamp": row["timestamp"] if "timestamp" in row.keys() else "",
            "kind": row["kind"] if "kind" in row.keys() else "",
            "snippet": (row["content"] or "")[:SESSION_SNIPPET_CHARS],
        }
        identity = str(row["doc_id"]) if "doc_id" in row.keys() else hashlib.sha256(
            f"{ordinal}:".encode("utf-8")
            + json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        evidence_rows.append((item, identity))
    evidence = [item for item, _identity in evidence_rows]
    freshness = _session_freshness([item["timestamp"] for item in evidence])
    if evidence and match_kind != "exact_source":
        # Broadened rows are other topics' writes: they date themselves, and say
        # nothing about whether the requested topic is current.
        freshness.update(
            state="unknown", age_seconds=None, reason=f"broadened_match:{match_kind}",
        )
    state = freshness["state"]
    last_write_at = freshness["last_write_at"]
    payload = {
        "topic": ctx.session_topic, "state": state, "evidence_count": len(evidence),
        "evidence": evidence,
        "match_kind": match_kind,
        "store_rows": store_rows,
        "last_write_at": last_write_at,
        "stale_after_seconds": SESSION_STALE_AFTER_SECONDS,
        "authority": {
            "source": session_binding.authority_source,
            "state": session_binding.authority_state,
            "repo": str(ctx.authority_repo),
        },
    }
    text, truncated = _bounded_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True), MAX_TOOL_OUTPUT_BYTES,
    )
    content_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
    delta_key = (
        "session_current_state",
        ctx.task_id,
        ctx.request_id,
        str(ctx.authority_repo),
        ctx.session_topic,
        limit,
        session_binding.authority_source,
        session_binding.authority_state,
    )
    previous = _prior_session_state(delta_key)
    returned_text = text
    delta_applied = False
    unchanged_reference = False
    base_content_sha256: str | None = None
    if previous is not None:
        base_content_sha256 = str(previous.get("content_sha256") or "") or None
        prior_evidence = {
            str(identity): item
            for identity, item in (previous.get("evidence_by_identity") or {}).items()
            if str(identity) and isinstance(item, Mapping)
        }
        current_evidence = {
            identity: item
            for item, identity in evidence_rows
            if identity
        }
        unchanged_reference = base_content_sha256 == content_sha256
        removed_identities = sorted(prior_evidence.keys() - current_evidence.keys())
        delta_payload = {
            "schema_id": "aiworkhub.session_context_delta.v1",
            "topic": ctx.session_topic,
            "base_content_sha256": base_content_sha256,
            "content_sha256": content_sha256,
            "unchanged": unchanged_reference,
            "current_state": state,
            "current_evidence_count": len(evidence),
            "added_or_changed": [
                current_evidence[identity]
                for identity in sorted(current_evidence)
                if prior_evidence.get(identity) != current_evidence[identity]
            ],
            "removed_source_ids": sorted({
                str(prior_evidence[identity].get("source_id") or "")
                for identity in removed_identities
                if str(prior_evidence[identity].get("source_id") or "")
            }),
            "removed_evidence_refs": removed_identities,
            "full_content_omitted": True,
            "canonical_audit_retained": True,
        }
        candidate = json.dumps(
            delta_payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        )
        if len(candidate.encode("utf-8")) < len(text.encode("utf-8")):
            returned_text = candidate
            delta_applied = True
    _remember_session_state(delta_key, {
        "content_sha256": content_sha256,
        "evidence_by_identity": {
            identity: item for item, identity in evidence_rows if identity
        },
    })
    hit_count = len(evidence)
    bytes_returned = len(returned_text.encode("utf-8"))
    original_bytes = len(text.encode("utf-8"))
    replay_bytes_avoided = max(0, original_bytes - bytes_returned)
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=delta_applied,
        hit_count=hit_count, bytes_returned=bytes_returned,
        authority_source=session_binding.authority_source, authority_state=session_binding.authority_state,
        payload={
            "session_delta": delta_applied,
            "unchanged_reference": unchanged_reference,
            "content_sha256": content_sha256,
            "base_content_sha256": base_content_sha256,
            "replay_original_bytes": original_bytes,
            "replay_returned_bytes": bytes_returned,
            "replay_bytes_avoided": replay_bytes_avoided,
            "provider_tokens_saved": None,
            "provider_token_savings_measured": False,
        },
    )
    return {
        **manager_fields,
        "ok": True, "tool": tool, "topic": ctx.session_topic, "limit": limit,
        "truncated": truncated, "hit_count": hit_count, "bytes": bytes_returned,
        "match_kind": match_kind, "store_rows": store_rows, "last_write_at": last_write_at,
        # The age moves on every call, so it stays out of the hashed content: there
        # it would defeat the unchanged-reference replay, and a delta would omit it.
        "freshness": freshness,
        "content": returned_text, "cache_hit": delta_applied,
        "delta_receipt": delta_applied,
        "unchanged_reference": unchanged_reference,
        "content_sha256": content_sha256,
        "base_content_sha256": base_content_sha256,
        "replay_original_bytes": original_bytes,
        "replay_bytes_avoided": replay_bytes_avoided,
        "provider_tokens_saved": None,
        "provider_token_savings_measured": False,
        "authority_source": session_binding.authority_source, "authority_state": session_binding.authority_state,
    }


_MEMORY_TERM_RE = re.compile(r"[^\W_]+", re.UNICODE)
# Function words that carry no retrieval signal: one of them in a long record
# must never be enough to surface that record for a multi-word query.
_MEMORY_SEARCH_STOPWORDS = frozenset(
    "a about all also am an and any are as at be been but by can could did do "
    "does for from had has have how i if in into is it its just may me more my "
    "no not of on or our out should so some than that the their them then "
    "there these they this to up us was we were what when where which who why "
    "will with would you your".split()
)
_MEMORY_SEARCH_MAX_TERMS = 32
_MEMORY_SEARCH_CANDIDATES = 100
_MEMORY_SEARCH_SUMMARY_CHARS = 400
# bm25() column weights for memories_fts(key, value, tags, scope): key and
# value score, tags and scope do not.
_MEMORY_SEARCH_BM25_WEIGHTS = "2.0, 1.0, 0.0, 0.0"
_BM25_K1 = 1.2
_BM25_B = 0.75


def _memory_search_terms(raw: str) -> list[str]:
    """Distinct casefolded non-stopword terms of a query, in query order, capped."""
    terms: list[str] = []
    seen: set[str] = set()
    for token in _MEMORY_TERM_RE.findall(raw.casefold()):
        if token in _MEMORY_SEARCH_STOPWORDS or token in seen:
            continue
        seen.add(token)
        terms.append(token)
        if len(terms) >= _MEMORY_SEARCH_MAX_TERMS:
            break
    return terms


def _memory_search_floor(term_count: int) -> int:
    """Distinct query terms a hit must match: ``min(3, ceil(q / 3))``."""
    return min(3, -(-term_count // 3))


def _memory_search_summary(value: str) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= _MEMORY_SEARCH_SUMMARY_CHARS:
        return text
    return text[: _MEMORY_SEARCH_SUMMARY_CHARS - 3] + "..."


def _memory_search_doc_tokens(row: sqlite3.Row) -> list[str]:
    return _MEMORY_TERM_RE.findall(
        (str(row["key"] or "") + " " + str(row["value"] or "")).casefold()
    )


def _python_bm25_scores(
    rows: Sequence[sqlite3.Row], terms: Sequence[str],
) -> list[float]:
    """BM25 over the candidate rows only (key+value), for a store without FTS5 bm25().

    Statistics come from the candidate set, so scores are comparable only
    within one result list, which is all ranking needs.
    """
    docs = [_memory_search_doc_tokens(row) for row in rows]
    count = len(docs)
    if count == 0:
        return []
    avg_len = (sum(len(doc) for doc in docs) / count) or 1.0
    doc_freq = {term: sum(1 for doc in docs if term in doc) for term in terms}
    scores: list[float] = []
    for doc in docs:
        score = 0.0
        for term in terms:
            tf = doc.count(term)
            if not tf:
                continue
            idf = math.log(1.0 + (count - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))
            norm = tf + _BM25_K1 * (1.0 - _BM25_B + _BM25_B * len(doc) / avg_len)
            score += idf * tf * (_BM25_K1 + 1.0) / norm
        scores.append(score)
    return scores


def _ranked_memory_hits(
    rows: Sequence[sqlite3.Row], scores: Sequence[float], terms: Sequence[str],
    *, limit: int, full: bool,
) -> list[dict[str, Any]]:
    """Apply the relevance floor, order by score, shape summary (or full) hits."""
    floor = _memory_search_floor(len(terms))
    scored: list[tuple[float, str, dict[str, Any]]] = []
    for row, score in zip(rows, scores):
        present = set(_memory_search_doc_tokens(row))
        matched = [term for term in terms if term in present]
        if len(matched) < floor:
            continue
        raw_value = str(row["value"] or "")
        hit: dict[str, Any] = {
            "key": row["key"], "score": round(score, 4), "matched_terms": matched,
            "updated_at": row["updated_at"],
            "summary": _memory_search_summary(raw_value),
        }
        if full:
            hit.update(
                value=raw_value, value_truncated=False,
                tags=row["tags"], scope=row["scope"],
            )
        else:
            # Every row keeps a ``value`` key for existing consumers, but it is
            # bounded: the full text needs ``full=True`` or ``ai_memory_get``.
            hit.update(
                value=raw_value[:_MEMORY_SEARCH_SUMMARY_CHARS],
                value_truncated=len(raw_value) > _MEMORY_SEARCH_SUMMARY_CHARS,
            )
        scored.append((score, str(row["key"]), hit))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [hit for _score, _key, hit in scored[:limit]]


def ai_memory_search(
    ctx: WorkerToolContext, *, query: str, limit: int = 8, full: bool = False,
) -> dict[str, Any]:
    """Bounded AI Memory search: BM25 over key+value with a relevance floor.

    Self-contained (B878): reads the canonical memory database's
    ``memories`` / ``memories_fts`` tables directly, in-process, read-only.
    ``AITools/ai_memory/ai_memory.py`` resolves its database relative to its
    own ``__file__`` with no path-override flag -- a canonical-only
    repository (no adjacent ``AITools/ai_memory/ai_memory.db``) could never
    satisfy that hardcoded path, so this tool no longer shells out to it.

    Candidates are the FTS5 OR-match of the non-stopword query terms, ranked by
    ``bm25()``.  A hit must match at least ``min(3, ceil(q/3))`` distinct terms
    in key+value, so one common word in a long record cannot surface it.  Each
    hit carries ``key``, ``score``, ``matched_terms``, ``updated_at`` and a
    summary; the full value only with ``full=True`` (or via ``ai_memory_get``).
    Zero hits is a valid answer.  A missing ``memories_fts`` is refused, as
    before; only a failing ``bm25()`` call falls back to Python BM25 over the
    candidate rows.
    """

    tool = "ai_memory"
    refused = _blind_card_refusal(ctx, tool)
    if refused is not None:
        return refused
    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "ai_memory"):
        return feature_settings.disabled_result("ai_memory")
    bounded = _bounded_query(query)
    if bounded is None:
        return _violation(ctx, tool, "invalid_query")
    try:
        limit = max(MIN_LIMIT, min(int(limit), 10))
    except (TypeError, ValueError):
        return _violation(ctx, tool, "invalid_limit")
    full = bool(full)
    try:
        binding = _resolve_authority_db(ctx, component="memory", db_id="memory")
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    try:
        con = _open_readonly_db(binding.db_path, tool=tool)
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    # Captured at open time: the connection is closed before the reply is
    # built, and a degraded read must still be NAMED in that reply.
    degraded = _readonly_degraded_fields(con)
    stats: dict[str, Any] = {"store_rows": 0, "last_write_at": None}
    terms = _memory_search_terms(bounded)
    hits: list[dict[str, Any]] = []
    ranking = "fts5_bm25"
    try:
        if not _table_exists(con, "memories"):
            return _violation(ctx, tool, "fts_unavailable:memories_table_absent")
        if not _table_exists(con, "memories_fts"):
            return _violation(ctx, tool, "fts_unavailable:memories_fts_absent")
        if terms:
            # Legacy stores may predate the nullable updated_at column.
            has_updated = any(
                column[1] == "updated_at"
                for column in con.execute("PRAGMA table_info(memories)").fetchall()
            )
            state_join = (
                "LEFT JOIN context_entity_state s ON s.entity_type='memory' AND s.entity_id=m.id "
                if _table_exists(con, "context_entity_state") else ""
            )
            state_filter = "AND COALESCE(s.status,'active')='active' " if state_join else ""
            match_expr = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)

            def fetch(score_sql: str, order_sql: str) -> list[sqlite3.Row]:
                return con.execute(
                    "SELECT m.key AS key, m.value AS value, m.tags AS tags, m.scope AS scope, "
                    + ("m.updated_at" if has_updated else "NULL") + " AS updated_at, "
                    + score_sql + " AS bm "
                    "FROM memories m JOIN memories_fts f ON m.id = f.rowid " + state_join +
                    "WHERE memories_fts MATCH ? " + state_filter + order_sql + " LIMIT ?",
                    (match_expr, _MEMORY_SEARCH_CANDIDATES),
                ).fetchall()

            try:
                rows = fetch(
                    f"bm25(memories_fts, {_MEMORY_SEARCH_BM25_WEIGHTS})", "ORDER BY bm",
                )
                scores = [-float(row["bm"]) for row in rows]
            except sqlite3.OperationalError:
                # bm25() itself is unusable: rank the candidate rows in Python.
                # Deterministic candidate window (newest first); the reply names
                # the fallback so a degraded ranking is never silent.
                rows = fetch("0.0", "ORDER BY m.id DESC")
                scores = _python_bm25_scores(rows, terms)
                ranking = "python_bm25_fallback"
            hits = _ranked_memory_hits(rows, scores, terms, limit=limit, full=full)
        stats = _context_store_stats(con, table="memories", component="memory")
    except sqlite3.Error as exc:
        return _violation(ctx, tool, f"tool_query_failed:{tool}:{exc}"[:160])
    finally:
        con.close()

    payload = {
        "results": hits, "count": len(hits),
        "match_semantics": "bm25_min_distinct_terms", "ranking": ranking,
        "terms": terms, "min_terms": _memory_search_floor(len(terms)),
        **stats,
    }
    text, truncated, kept_rows = fit_result_rows(payload, 8 * 1024)
    hit_count = len(hits) if kept_rows is None else kept_rows
    bytes_returned = len(text.encode("utf-8"))
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=False, hit_count=hit_count, bytes_returned=bytes_returned,
        authority_source=binding.authority_source, authority_state=binding.authority_state,
    )
    return {
        "ok": True, "tool": tool, "query": bounded, "limit": limit,
        "truncated": truncated, "hit_count": hit_count, "bytes": bytes_returned,
        "store_rows": stats["store_rows"], "last_write_at": stats["last_write_at"],
        "content": text, "cache_hit": False,
        **degraded,
        "authority_source": binding.authority_source, "authority_state": binding.authority_state,
    }


def _ai_memory_exact(ctx: WorkerToolContext, *, key: str, related: bool) -> dict[str, Any]:
    refused = _blind_card_refusal(ctx, "ai_memory")
    if refused is not None:
        return refused
    tool = "ai_memory_related" if related else "ai_memory_get"
    bounded = _bounded_query(key, max_bytes=MAX_KEY_BYTES)
    if bounded is None:
        return _violation(ctx, tool, "invalid_key")
    try:
        binding = _resolve_authority_db(ctx, component="memory", db_id="memory")
        con = _open_readonly_db(binding.db_path, tool=tool)
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc)[:160])
    try:
        has_state = _table_exists(con, "context_entity_state")
        state_join = (
            "LEFT JOIN context_entity_state s ON s.entity_type='memory' AND s.entity_id=m.id "
            if has_state else ""
        )
        state_filter = "AND COALESCE(s.status,'active')='active' " if has_state else ""
        row = con.execute(
            "SELECT m.id,m.key,m.value,m.tags,m.scope FROM memories m " + state_join +
            "WHERE m.key=? " + state_filter + "ORDER BY m.id DESC LIMIT 1",
            (bounded,),
        ).fetchone()
        payload: dict[str, Any]
        if not related:
            payload = {"memory": dict(row) if row is not None else None, "count": 1 if row is not None else 0}
        elif row is None:
            payload = {"related": [], "count": 0}
        else:
            seen = {bounded}
            candidates: list[dict[str, Any]] = []
            for tag in (item.strip() for item in str(row["tags"] or "").split(",") if item.strip()):
                rows = con.execute(
                    "SELECT m.id,m.key,m.value,m.tags,m.scope FROM memories m " + state_join +
                    "WHERE m.key<>? AND (',' || m.tags || ',') LIKE ? " + state_filter +
                    "ORDER BY m.id DESC LIMIT 8",
                    (bounded, f"%,{tag},%"),
                ).fetchall()
                for candidate in rows:
                    if candidate["key"] not in seen:
                        seen.add(candidate["key"])
                        candidates.append(dict(candidate))
                        if len(candidates) >= 8:
                            break
                if len(candidates) >= 8:
                    break
            payload = {"related": candidates, "count": len(candidates)}
    except sqlite3.Error as exc:
        return _violation(ctx, tool, f"tool_query_failed:{tool}:{exc}"[:160])
    finally:
        con.close()
    text, truncated = _bounded_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), 8 * 1024)
    hit_count = int(payload.get("count") or 0)
    bytes_returned = len(text.encode("utf-8"))
    _append_audit(
        ctx, tool=tool, ok=True, cache_hit=False, hit_count=hit_count,
        bytes_returned=bytes_returned, authority_source=binding.authority_source,
        authority_state=binding.authority_state,
    )
    return {
        "ok": True, "tool": tool, "key": bounded, "truncated": truncated,
        "hit_count": hit_count, "bytes": bytes_returned, "content": text,
        "cache_hit": False, "authority_source": binding.authority_source,
        "authority_state": binding.authority_state,
    }


def ai_memory_get(ctx: WorkerToolContext, *, key: str) -> dict[str, Any]:
    """Bounded exact lookup of one active canonical AI Memory entry."""
    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "ai_memory"):
        return feature_settings.disabled_result("ai_memory")
    return _ai_memory_exact(ctx, key=key, related=False)


def ai_memory_related(ctx: WorkerToolContext, *, key: str) -> dict[str, Any]:
    """Bounded active memories sharing one or more normalized tags."""
    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "ai_memory"):
        return feature_settings.disabled_result("ai_memory")
    return _ai_memory_exact(ctx, key=key, related=True)


def _kb_invoke(ctx: WorkerToolContext, *, subcommand: str, argument: str, tool_label: str) -> dict[str, Any]:
    """Bounded, in-process KB lookup against the canonical ``entries``/
    ``links`` tables (B878: no more shelling out to ``AITools/kb.py``)."""

    refused = _blind_card_refusal(ctx, tool_label)
    if refused is not None:
        return refused
    bounded = _bounded_query(argument, max_bytes=MAX_KEY_BYTES if subcommand != "search" else MAX_QUERY_BYTES)
    if bounded is None:
        return _violation(ctx, tool_label, f"invalid_{subcommand}_argument")
    try:
        binding = _resolve_authority_db(ctx, component="kb", db_id="kb")
    except WorkerToolError as exc:
        return _violation(ctx, tool_label, str(exc)[:160])
    try:
        con = _open_readonly_db(binding.db_path, tool=tool_label)
    except WorkerToolError as exc:
        return _violation(ctx, tool_label, str(exc)[:160])
    try:
        payload = _kb_query(con, subcommand=subcommand, argument=bounded)
    except sqlite3.Error as exc:
        return _violation(ctx, tool_label, f"tool_query_failed:{tool_label}:{exc}"[:160])
    finally:
        con.close()

    text, truncated, kept_rows = fit_result_rows(payload, 8 * 1024)
    hit_count = int(payload.get("count") or 0) if kept_rows is None else kept_rows
    bytes_returned = len(text.encode("utf-8"))
    _append_audit(
        ctx, tool=tool_label, ok=True, cache_hit=False, hit_count=hit_count, bytes_returned=bytes_returned,
        authority_source=binding.authority_source, authority_state=binding.authority_state,
    )
    result = {
        "ok": True, "tool": tool_label, subcommand: bounded,
        "truncated": truncated, "hit_count": hit_count, "bytes": bytes_returned,
        "content": text, "cache_hit": False,
        "authority_source": binding.authority_source, "authority_state": binding.authority_state,
    }
    if "store_rows" in payload:
        result["store_rows"] = payload["store_rows"]
        result["last_write_at"] = payload.get("last_write_at")
    return result


def _kb_query(con: sqlite3.Connection, *, subcommand: str, argument: str) -> dict[str, Any]:
    has_state = _table_exists(con, "context_entity_state")
    if subcommand == "search":
        match_expr = _fts_match_expr(argument)
        rows: list[sqlite3.Row] = []
        if match_expr is not None:
            state_join = (
                "LEFT JOIN context_entity_state s ON s.entity_type='kb' AND s.entity_id=e.id "
                if has_state else ""
            )
            state_filter = "AND COALESCE(s.status,'active')='active' " if has_state else ""
            # OR candidates, over-fetched so coverage ranking has rows to order.
            rows = con.execute(
                "SELECT e.key AS key, e.title AS title, e.category AS category, "
                "e.tags AS tags, e.body AS body FROM entries e "
                "JOIN entries_fts f ON e.id = f.rowid " + state_join +
                "WHERE entries_fts MATCH ? " + state_filter + "ORDER BY rank LIMIT 32",
                (match_expr,),
            ).fetchall()
            rows = _rank_fts_rows(
                rows, _fts_query_tokens(argument),
                fields=("key", "title", "body", "category", "tags"),
            )[:8]
        return {
            "results": [dict(row) for row in rows], "count": len(rows),
            "match_semantics": "any_token_ranked_by_coverage",
            **_context_store_stats(con, table="entries", component="kb"),
        }

    if subcommand == "get":
        if has_state:
            row = con.execute(
                "SELECT e.key,e.title,e.body,e.category,e.tags,e.source_refs FROM entries e "
                "LEFT JOIN context_entity_state s ON s.entity_type='kb' AND s.entity_id=e.id "
                "WHERE e.key=? AND COALESCE(s.status,'active')='active'", (argument,),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT key, title, body, category, tags, source_refs FROM entries WHERE key=?",
                (argument,),
            ).fetchone()
        return {"entry": dict(row) if row is not None else None, "count": 1 if row is not None else 0}

    # subcommand == "related"
    row = con.execute("SELECT key, tags FROM entries WHERE key=?", (argument,)).fetchone()
    if row is None:
        return {"related": [], "count": 0}
    seen = {argument}
    related: list[dict[str, Any]] = []
    for tag in (t.strip() for t in (row["tags"] or "").split(",") if t.strip()):
        for candidate in con.execute(
            "SELECT key, title, category FROM entries WHERE key != ? "
            "AND (',' || tags || ',') LIKE ? LIMIT 5",
            (argument, f"%,{tag},%"),
        ).fetchall():
            if candidate["key"] not in seen:
                seen.add(candidate["key"])
                related.append({"via": tag, **dict(candidate)})
    for link in con.execute(
        "SELECT to_key AS k, relation FROM links WHERE from_key=? "
        "UNION SELECT from_key AS k, relation FROM links WHERE to_key=?",
        (argument, argument),
    ).fetchall():
        if link["k"] in seen:
            continue
        entry = con.execute(
            "SELECT key, title, category FROM entries WHERE key=?", (link["k"],),
        ).fetchone()
        if entry is not None:
            seen.add(link["k"])
            related.append({"via": f"link:{link['relation']}", **dict(entry)})
    return {"related": related, "count": len(related)}


def kb_search(ctx: WorkerToolContext, *, query: str, limit: int = 8) -> dict[str, Any]:
    """Bounded KB full-text search."""

    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "knowledge_base"):
        return feature_settings.disabled_result("knowledge_base")
    del limit  # kb.py search's own --limit is fixed at 8 by _kb_invoke; kept for a stable tool signature
    return _kb_invoke(ctx, subcommand="search", argument=query, tool_label="kb")


def kb_get(ctx: WorkerToolContext, *, key: str) -> dict[str, Any]:
    """Bounded KB exact-key lookup."""

    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "knowledge_base"):
        return feature_settings.disabled_result("knowledge_base")
    return _kb_invoke(ctx, subcommand="get", argument=key, tool_label="kb")


def kb_related(ctx: WorkerToolContext, *, key: str) -> dict[str, Any]:
    """Bounded KB related-entries lookup."""

    from . import feature_settings

    if not feature_settings.enabled(ctx.authority_repo, "knowledge_base"):
        return feature_settings.disabled_result("knowledge_base")
    return _kb_invoke(ctx, subcommand="related", argument=key, tool_label="kb")


def _context_write_intent(
    ctx: WorkerToolContext, *, component: str, action: str,
    payload: dict[str, Any], idempotency_key: str, provenance: str,
) -> dict[str, Any]:
    """Append a proposal to the authenticated request ledger only.

    This deliberately never resolves or opens a canonical database.  The
    verified manager owns disposition and canonical application.
    """

    refused = _blind_card_refusal(ctx, f"{component}_write_intent")
    if refused is not None:
        return refused
    from . import feature_settings

    feature = {
        "session": "session_manager",
        "memory": "ai_memory",
        "kb": "knowledge_base",
    }.get(component)
    if feature and not feature_settings.enabled(ctx.authority_repo, feature):
        return feature_settings.disabled_result(feature)
    if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
        return {"ok": False, "error": "worker_context_intent_runtime_unavailable"}
    # Lazy by design: minimal/bundled read-only worker packages used for
    # discovery portability can still import this module.  A runtime that
    # advertises the write-intent tools must ship the complete package.
    from . import context_write_intents
    try:
        return context_write_intents.append_intent(
            ledger_path=ctx.audit_ledger_path,
            key_path=ctx.audit_hmac_key_path,
            task_id=ctx.task_id,
            runner=ctx.runner,
            topic=ctx.topic,
            request_id=ctx.request_id,
            authority_repo=ctx.authority_repo,
            component=component,  # type: ignore[arg-type]
            action=action,
            payload=payload,
            idempotency_key=idempotency_key,
            provenance=provenance,
        )
    except context_write_intents.ContextWriteIntentError as exc:
        return {"ok": False, "error": str(exc)[:240]}
    except OSError as exc:
        return {"ok": False, "error": f"worker_context_intent_failed:{type(exc).__name__}"}


def session_write_intent(
    ctx: WorkerToolContext, *, action: str, content: str,
    idempotency_key: str, provenance: str,
) -> dict[str, Any]:
    return _context_write_intent(
        ctx, component="session", action=action,
        payload={"topic": ctx.session_topic, "content": content},
        idempotency_key=idempotency_key, provenance=provenance,
    )


def ai_memory_write_intent(
    ctx: WorkerToolContext, *, action: str, key: str, value: str = "",
    tags: str = "", scope: str = "project", idempotency_key: str,
    provenance: str,
) -> dict[str, Any]:
    return _context_write_intent(
        ctx, component="memory", action=action,
        payload={"key": key, "value": value, "tags": tags, "scope": scope},
        idempotency_key=idempotency_key, provenance=provenance,
    )


def kb_write_intent(
    ctx: WorkerToolContext, *, action: str, key: str, title: str = "",
    body: str = "", category: str = "", tags: str = "",
    source_refs: str = "", replacement_key: str = "",
    idempotency_key: str, provenance: str,
) -> dict[str, Any]:
    return _context_write_intent(
        ctx, component="kb", action=action,
        payload={
            "key": key, "title": title, "body": body, "category": category,
            "tags": tags, "source_refs": source_refs,
            "replacement_key": replacement_key,
        },
        idempotency_key=idempotency_key, provenance=provenance,
    )


MAX_FINDING_JSON_STRING_CHARS = 32_768


def _decode_finding_json_object(
    raw: str,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    """Decode one bounded JSON-object finding input string.

    The callable MCP schema may expose findings as JSON strings.  Preserve the
    documented canonical evidence object so the shared finding normalizer can
    validate and flatten it; all other nested values remain fail-closed here.
    """
    empty: dict[str, Any] = {}
    if len(raw) > MAX_FINDING_JSON_STRING_CHARS:
        return None, "finding_json_object_string_too_large", empty
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None, "finding_json_object_string_syntax_invalid", empty
    if not isinstance(decoded, dict):
        return None, "finding_json_object_string_not_object", empty
    for key, value in decoded.items():
        if key == "evidence" and isinstance(value, Mapping):
            continue
        if value is not None and not isinstance(value, (bool, int, float, str)):
            field = str(key)
            correction: dict[str, Any] = {"field": field}
            return None, f"finding_json_object_nested_field:{field}", correction
    return decoded, None, empty


def _record_rejected_finding_intent(
    ctx: WorkerToolContext,
    tool: str,
    reason: str,
    *,
    packet_sha256: str,
    lens: str,
    raw_findings: list[Any],
) -> dict[str, Any]:
    """Authenticate rejected intent without admitting it as verified payload."""
    intent_bytes = json.dumps(
        {
            "findings": raw_findings,
            "lens": lens,
            "packet_sha256": packet_sha256,
        },
        default=str,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    intent_sha256 = hashlib.sha256(intent_bytes).hexdigest()
    appended = _append_audit(
        ctx,
        tool=tool,
        ok=False,
        cache_hit=False,
        hit_count=0,
        bytes_returned=0,
        violation=f"{reason}|rejected_intent_sha256={intent_sha256}",
    )
    authenticated = bool(appended)
    has_audit = (
        ctx.audit_ledger_path is not None and ctx.audit_hmac_key_path is not None
    )
    if appended and has_audit:
        verification = verify_audit_ledger(
            ctx.audit_ledger_path,
            ctx.audit_hmac_key_path,
            task_id=ctx.task_id,
            runner=ctx.runner,
            topic=ctx.topic,
            request_id=ctx.request_id,
        )
        authenticated = bool(verification.get("ok")) and int(
            verification.get("entries_tampered") or 0
        ) == 0
    return {
        "ok": False,
        "tool": tool,
        "reason": reason,
        "rejected_intent_authenticated": authenticated,
        "rejected_intent_sha256": intent_sha256,
    }


def _ledger_fault_branch(verification: Mapping[str, Any]) -> str:
    """Name the persistence check an audit-ledger read fails, or "" when it holds.

    The same names label a receipt that could not be proven durable and an
    empty report that could not be checked against the ledger: either way the
    fault is the supervisor's, not the reviewer's.
    """
    if not verification.get("ok"):
        return "ledger_verify_not_ok"
    if int(verification.get("entries_tampered") or 0) != 0:
        return "ledger_tampered"
    return ""


def _prior_rejected_finding_intent(
    ctx: WorkerToolContext, tool: str
) -> tuple[bool, str]:
    """Say what the ledger proves about an earlier rejected intent of this run.

    Returns ``(rejected, ledger_fault)``.  ``rejected`` is true only when a
    verified ledger shows this exact reviewer already submitted a rejected
    intent and holds no receipt.  A ledger that cannot be verified proves
    neither way, so ``ledger_fault`` names the failed check instead and
    ``rejected`` stays false: that fault is not the reviewer's to pay for.
    """
    if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
        return False, ""
    verification = verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    ledger_fault = _ledger_fault_branch(verification)
    if ledger_fault:
        return False, ledger_fault
    calls = verification.get("call_count_by_tool") or {}
    # NF-2026-01078: a clean report refused only for a partial inspected_files
    # list carried no finding intent; counting it would refuse the corrected
    # clean resubmit forever.
    clean_partial = verification.get(
        "clean_inspected_files_missing_count_by_tool"
    ) or {}
    counted = 0
    if isinstance(calls, dict):
        counted = int(calls.get(tool) or 0)
        if isinstance(clean_partial, dict):
            counted -= int(clean_partial.get(tool) or 0)
    rejected = counted > 0 and not verification.get("verified_payloads")
    return rejected, ""


# One initial submission plus exactly one correction retry.  Only the
# reviewer's own rejected attempts are charged against it: a persistence
# failure is never charged and is bounded by
# QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES below instead.  A run thus
# allows charged attempts up to QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS or
# persistence failures up to QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES,
# whichever is spent first.  M6 measured a ~300k-input-token review run
# discarded at finalize with review_protocol:structured_report_invalid because
# the reviewer only learned its report was out of scope after the run had
# ended; an unbounded correction loop would burn the same tokens a different
# way.
QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS = 2
# NF-2026-01078: refusal reason for a non-empty inspected_files list that leaves
# sealed changed paths out (followed by the sorted, comma-joined missing paths),
# and the bounded ledger token recording that refusal of a CLEAN report.
QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX = "quality_review_inspected_files_missing:"
QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN = (
    "quality_review_inspected_files_missing_clean_report"
)

# A normalized reviewer receipt may exceed MAX_TOOL_OUTPUT_BYTES (many findings);
# only the quality_review_submit append gets this larger bound.
QUALITY_REVIEW_RECEIPT_MAX_BYTES = 64 * 1024

_QUALITY_REVIEW_ATTEMPT_LOCK = threading.Lock()
_QUALITY_REVIEW_ATTEMPTS: dict[tuple[str, str, str, str], int] = {}

# ponytail: in-process, so a server restart starts a new bound (the reviewer process timeout bounds a restart loop); persist it as its own authenticated ledger rows if that is ever seen.
QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES = 2
_QUALITY_REVIEW_DURABILITY_FAILURES: dict[tuple[str, str, str, str], list[str]] = {}


def _quality_review_attempt_key(
    ctx: WorkerToolContext, tool: str
) -> tuple[str, str, str, str]:
    """Scope the correction and durability budgets to this reviewer run and ledger."""
    return (ctx.request_id, ctx.task_id, str(ctx.audit_ledger_path), tool)


def _durable_failed_submit_attempts(ctx: WorkerToolContext, tool: str) -> int:
    """Count this run's authenticated rejected submissions.

    These are its spent corrections.  Failures are counted, not calls, so a
    receipt that landed with ok=true (say behind a failed read-back) is never
    a spent correction -- in this process or after a restart.
    """
    if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
        return 0
    verification = verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    if not verification.get("ok") or int(verification.get("entries_tampered") or 0):
        return 0
    failed = verification.get("failed_call_count_by_tool") or {}
    return max(0, int(failed.get(tool) or 0))


def _spent_submit_attempts(ctx: WorkerToolContext, tool: str) -> int:
    """Report how much of the correction budget this run has already spent.

    The authenticated ledger is the durable source, so a provider cannot reset
    its own budget.  The in-process tally is kept beside it because an
    unavailable or tampered ledger authenticates nothing: without it a failing
    audit writer would hand the reviewer an unbounded retry loop.
    """
    with _QUALITY_REVIEW_ATTEMPT_LOCK:
        spent = _QUALITY_REVIEW_ATTEMPTS.get(
            _quality_review_attempt_key(ctx, tool), 0
        )
    return max(spent, _durable_failed_submit_attempts(ctx, tool))


def _charge_failed_submit_attempt(
    ctx: WorkerToolContext, tool: str, result: dict[str, Any]
) -> dict[str, Any]:
    """Spend one attempt and tell the reviewer whether a correction remains.

    The validator's own machine-readable reason is passed through untouched:
    the reviewer has to see the exact error for the one retry to be useful.
    """
    key = _quality_review_attempt_key(ctx, tool)
    durable = _durable_failed_submit_attempts(ctx, tool)
    with _QUALITY_REVIEW_ATTEMPT_LOCK:
        spent = min(
            QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS,
            max(_QUALITY_REVIEW_ATTEMPTS.get(key, 0) + 1, durable),
        )
        _QUALITY_REVIEW_ATTEMPTS[key] = spent
    return {
        **result,
        "attempt": spent,
        "corrections_remaining": QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS - spent,
        "terminal": spent >= QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS,
    }


def _durability_failures(ctx: WorkerToolContext, tool: str) -> list[str]:
    """Name the persistence checks this reviewer run has failed, oldest first."""
    key = _quality_review_attempt_key(ctx, tool)
    with _QUALITY_REVIEW_ATTEMPT_LOCK:
        return list(_QUALITY_REVIEW_DURABILITY_FAILURES.get(key, ()))


def _charge_durability_failure(
    ctx: WorkerToolContext,
    tool: str,
    *,
    spent: int,
    submission_id: str,
    branch: str,
) -> dict[str, Any]:
    """Refuse a submission that could not be proven durable.

    A ledger fault is the supervisor's, not the reviewer's, so it spends no
    correction: ``attempt`` and ``corrections_remaining`` stay what they were
    before the call.  It is bounded by its own tally instead -- the last one
    allowed is terminal, and every terminal result reports no corrections
    left.  The receipt may have landed despite the fault, so a retry must
    resubmit the identical report.
    """
    key = _quality_review_attempt_key(ctx, tool)
    with _QUALITY_REVIEW_ATTEMPT_LOCK:
        failures = _QUALITY_REVIEW_DURABILITY_FAILURES.setdefault(key, [])
        failures.append(branch)
        terminal = len(failures) >= QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES
    result: dict[str, Any] = {
        "ok": False,
        "tool": tool,
        "reason": "quality_review_submission_not_durable",
        "submission_id": submission_id,
        "durable": False,
        "durability_branch": branch,
        "attempt": spent,
        "corrections_remaining": (
            0 if terminal else QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS - spent
        ),
        "terminal": terminal,
    }
    if not terminal:
        result["retry_requires_identical_receipt"] = True
    return result


_OVERBUILD_REASON_RE = re.compile(r"^review_finding_(\d+)_overbuild_")


def _normalize_dropping_unbound_overbuild(
    packet: dict[str, Any],
    *,
    lens: str,
    findings: list[Any],
    symbol_resolver: Any,
    drop_overbuild: bool,
    record: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Canonical normalization; on the terminal attempt, drop refused overbuild rows only."""
    remaining = list(findings)
    positions = list(range(len(remaining)))
    while True:
        try:
            return quality_reviewer.normalize_packet_findings(
                packet, lens=lens, findings=remaining, symbol_resolver=symbol_resolver
            )
        except quality_reviewer.ReviewerEvidenceError as exc:
            reason = str(exc)
            match = _OVERBUILD_REASON_RE.match(reason)
            if not drop_overbuild or match is None or int(match.group(1)) >= len(remaining):
                raise
            if len(remaining) == 1:
                # NF-2026-02920: dropping the last remaining row would seal an
                # EMPTY report that the caller then charges as an attempt to
                # drop the finding (quality_review_empty_after_rejected_intent),
                # hiding which field still failed.  Refuse with the original
                # overbuild reason instead (the first row's, as the caller
                # indexed it), so the reviewer is told the field.
                first_reason = record[0]["dropped"] if record else reason
                record.clear()
                raise quality_reviewer.ReviewerEvidenceError(first_reason) from exc
            position = int(match.group(1))
            record.append(
                {
                    "index": positions[position],
                    "dropped": reason,
                    "note": "dropped_unbound_overbuild",
                }
            )
            del remaining[position]
            del positions[position]


# NF-2026-01061: measured 2026-11-30, two correctness reviewers given their
# packet inline submitted in three turns without one Source Graph call; both
# reports were blind at the accept fold after the supplemental round was spent.
# ``quality_review_submit`` refuses such a report while the reviewer can still
# read.  The bound keeps the refusal from becoming a loop: once it is spent the
# report seals as before and the fold's blind rules (unchanged) decide it.
QUALITY_REVIEW_SUBMIT_MAX_INSPECTION_REFUSALS = 2
_QUALITY_REVIEW_INSPECTION_REFUSALS: dict[tuple[str, str, str, str], int] = {}
#: Changed paths named in one ``inspection_required`` refusal.
QUALITY_REVIEW_INSPECTION_PATHS_SHOWN = 16


def _inspected_file_rows(
    packet: Mapping[str, Any], inspected_files: Any
) -> tuple[list[dict[str, str | None]], str]:
    """Canonical ``inspected_files`` rows for the receipt, or a refusal reason.

    ``None`` or ``[]`` is no rows (the report is then judged exactly as before).
    Otherwise every row must be ``{"path", "sha256"}`` naming a changed path of
    this packet with its exact sealed hash
    (:func:`reviewer_hub_inspection.packet_changed_path_hashes`) -- the rule
    :func:`quality_evidence.inspected_hashes_match_candidate` applies at the
    fold -- and the list is bounded by ``MAX_REVIEWER_INSPECTED_FILES``.

    NF-2026-03001: a path the packet lists as DELETED (``sha256`` null, e.g.
    the old side of a ``git mv``) has no bytes to hash.  It may be named with
    ``sha256: null`` (the deletion marker) -- only for a path the packet lists
    as deleted (:func:`reviewer_hub_inspection.packet_deleted_paths`) -- and
    is never required: coverage is measured over the hashed paths alone.
    """

    from . import quality_evidence, reviewer_hub_inspection

    if inspected_files is None:
        return [], ""
    if not isinstance(inspected_files, list):
        return [], "quality_review_inspected_files_not_a_list"
    if len(inspected_files) > quality_evidence.MAX_REVIEWER_INSPECTED_FILES:
        return [], "quality_review_inspected_files_too_many"
    sealed = reviewer_hub_inspection.packet_changed_path_hashes(packet)
    deleted = reviewer_hub_inspection.packet_deleted_paths(packet)
    rows: dict[str, str | None] = {}
    for index, row in enumerate(inspected_files):
        if not isinstance(row, Mapping) or set(row) != {"path", "sha256"}:
            return [], f"quality_review_inspected_files_{index}_shape_invalid"
        path, digest = row.get("path"), row.get("sha256")
        if not isinstance(path, str) or not (digest is None or isinstance(digest, str)):
            return [], f"quality_review_inspected_files_{index}_shape_invalid"
        if digest is None:
            if path not in deleted:
                return [], f"quality_review_inspected_files_{index}_not_a_deleted_path"
            rows[path] = None
            continue
        if path not in sealed:
            return [], f"quality_review_inspected_files_{index}_not_a_changed_path"
        if sealed[path] != digest:
            return [], f"quality_review_inspected_files_{index}_sha256_mismatch"
        rows[path] = digest
    # NF-2026-01078: a non-empty list is a claim to have inspected the
    # candidate; a subset of its changed paths is refused at submit, naming
    # what is missing, so the still-running reviewer can complete it instead
    # of the fold later calling the whole lens blind.  Deleted paths are not
    # in ``sealed`` (no hash), so omitting them is never "missing".
    missing = sorted(set(sealed) - set(rows)) if rows else []
    if missing:
        return [], QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX + ",".join(missing)
    return [{"path": path, "sha256": rows[path]} for path in sorted(rows)], ""


def _candidate_inspection_refusal(
    ctx: WorkerToolContext,
    tool: str,
    *,
    packet: Mapping[str, Any],
    findings: list[Any],
) -> dict[str, Any] | None:
    """The ``inspection_required`` refusal for an uninspected report, or ``None``.

    Refused only when ALL of these hold, so it never refuses a report the
    reviewer had no way to make acceptable:

    * the model is submitting, not the supervisor's stdout ingest (only the
      model can act on the refusal);
    * not every finding is ``disposition=process_limit`` (an honest
      could-not-inspect report is always accepted);
    * the packet names changed paths and the candidate overlay is servable to
      this reviewer (:func:`_candidate_source_graph_binding`); an unservable
      overlay is NF-2026-02308's measured blindness, decided at the fold;
    * the reviewer's ledger verifies and records no successful candidate read
      of a changed path --
      :func:`reviewer_hub_inspection.request_changed_path_read_measured`, the
      fold's own rule.  An unverifiable ledger is left to the durability
      checks that follow, which refuse to seal on it.

    Nothing is appended to the ledger: a recorded rejected intent would turn
    the corrected empty report into ``quality_review_empty_after_rejected_intent``.
    """

    from . import quality_evidence, reviewer_hub_inspection

    if ctx._supervisor_owned:
        return None
    if findings and all(
        isinstance(finding, Mapping)
        and finding.get("disposition")
        == quality_evidence.FINDING_DISPOSITION_PROCESS_LIMIT
        for finding in findings
    ):
        return None
    changed_paths = sorted(reviewer_hub_inspection.packet_changed_path_hashes(packet))
    if not changed_paths:
        return None
    try:
        if _candidate_source_graph_binding(ctx) is None:
            return None
    except Exception:  # noqa: BLE001 -- an unservable overlay is measured at the fold
        return None
    measured = reviewer_hub_inspection.request_changed_path_read_measured(
        audit_ledger_path=ctx.audit_ledger_path,
        audit_hmac_key_path=ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
        changed_paths=changed_paths,
    )
    if measured is not False:
        return None
    key = _quality_review_attempt_key(ctx, tool)
    with _QUALITY_REVIEW_ATTEMPT_LOCK:
        refused = _QUALITY_REVIEW_INSPECTION_REFUSALS.get(key, 0)
        if refused >= QUALITY_REVIEW_SUBMIT_MAX_INSPECTION_REFUSALS:
            return None
        _QUALITY_REVIEW_INSPECTION_REFUSALS[key] = refused + 1
    shown = changed_paths[:QUALITY_REVIEW_INSPECTION_PATHS_SHOWN]
    return {
        "ok": False,
        "tool": tool,
        "status": "inspection_required",
        "reason": "quality_review_inspection_required",
        "retryable": True,
        "terminal": False,
        "sealed": False,
        "changed_paths": shown,
        "changed_path_count": len(changed_paths),
        "inspection_refusals_remaining": (
            QUALITY_REVIEW_SUBMIT_MAX_INSPECTION_REFUSALS - refused - 1
        ),
        "accepted_read_modes": sorted(CANDIDATE_READ_MODES),
        "next_call": {
            "tool": "aiworkhub_worker_source_graph_query",
            "mode": "diff",
            "target": shown[0],
            "query": shown[0],
        },
        "instruction": (
            "Nothing was sealed. The packet is not inspection evidence: read the "
            "candidate first. Call aiworkhub_worker_source_graph_query with "
            "mode='diff' (or 'body'/'file') and target set to one of "
            "changed_paths exactly, then submit again. A report whose findings "
            "are all disposition=process_limit is accepted without a read."
        ),
    }


def quality_review_submit(
    ctx: WorkerToolContext,
    *,
    packet_sha256: str,
    lens: str,
    findings: list[quality_reviewer.QualityReviewFinding | str],
    inspected_files: list[Any] | None = None,
) -> dict[str, Any]:
    """Submit findings for the exact coordinator-bound review packet.

    Finding objects use the single canonical quality-review finding shape
    (see quality_reviewer.QUALITY_REVIEW_FINDING_SCHEMA_DOC). Undocumented
    keys are rejected by name and an empty findings list is valid. A finding
    may also be a bounded JSON string encoding one canonical finding object.

    The report's schema and scope are validated here, inside the run, at
    submission time. A rejected attempt returns the validator's exact
    machine-readable reason plus ``attempt``/``corrections_remaining``/
    ``terminal``, so the reviewer can correct and resubmit once. The second
    failed attempt is terminal and a third attempt is refused outright.

    A persistence fault (``quality_review_submission_not_durable``, with
    ``durability_branch`` naming the check that failed) is not the reviewer's
    doing, so it spends no correction: it is bounded by
    ``QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES`` instead, and the last
    one is terminal.  The receipt may already have landed, so a non-terminal
    one carries ``retry_requires_identical_receipt``: resubmit the same report.
    An empty report is refused the same way while the ledger cannot be
    verified to show that no rejected intent came before it.

    This tool is inert for ordinary workers: the launcher must bind one
    immutable packet path into the worker runtime. The model cannot choose a
    target task/provider, and the signed audit payload carries the worker's
    immutable request/task identity rather than caller-supplied identity.
    """

    from . import quality_evidence

    tool = "quality_review_submit"
    spent = _spent_submit_attempts(ctx, tool)
    durability_failures = _durability_failures(ctx, tool)
    durability_exhausted = (
        len(durability_failures) >= QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES
    )
    if spent >= QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS or durability_exhausted:
        # Refuse before validating anything once EITHER the correction budget
        # (QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS) OR the durability bound
        # (QUALITY_REVIEW_SUBMIT_MAX_DURABILITY_FAILURES) is spent.
        # Persistence failures are uncharged, so a run allows charged attempts
        # up to the correction budget or persistence failures up to the
        # durability bound, whichever is spent first, and after that nothing
        # more is validated or appended.
        exhausted: dict[str, Any] = {
            "ok": False,
            "tool": tool,
            "reason": "quality_review_correction_retry_exhausted",
            "attempt": spent,
            "corrections_remaining": 0,
            "terminal": True,
        }
        if durability_exhausted:
            # A persistence fault, not the reviewer, ended this run: keep
            # naming the check that failed last.
            exhausted["durability_branch"] = durability_failures[-1]
        return exhausted
    path = ctx.quality_review_packet_path
    if path is None:
        return _violation(ctx, tool, "quality_review_packet_not_bound")
    try:
        if path.is_symlink() or not path.is_file():
            return _violation(ctx, tool, "quality_review_packet_invalid")
        measured = path.stat().st_size
        if measured > MAX_QUALITY_REVIEW_PACKET_BYTES:
            return _violation(
                ctx,
                tool,
                quality_reviewer.packet_too_large_refusal(
                    measured, MAX_QUALITY_REVIEW_PACKET_BYTES
                ),
            )
        packet = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _violation(ctx, tool, "quality_review_packet_unreadable")
    if not isinstance(packet, dict) or packet.get("schema_id") != quality_reviewer.PACKET_SCHEMA_ID:
        return _violation(ctx, tool, "quality_review_packet_schema_mismatch")
    if packet.get("packet_sha256") != packet_sha256:
        return _violation(ctx, tool, "quality_review_packet_digest_mismatch")
    decoded_findings: list[Any] = []
    for raw_finding in findings:
        if isinstance(raw_finding, str):
            decoded, decode_reason, decode_correction = _decode_finding_json_object(
                raw_finding
            )
            if decoded is None:
                recorded = _record_rejected_finding_intent(
                    ctx,
                    tool,
                    decode_reason,
                    packet_sha256=packet_sha256,
                    lens=lens,
                    raw_findings=list(findings),
                )
                if decode_correction:
                    recorded.update(decode_correction)
                return _charge_failed_submit_attempt(ctx, tool, recorded)
            decoded_findings.append(decoded)
        else:
            decoded_findings.append(raw_finding)
    dropped_overbuild: list[dict[str, Any]] = []
    try:
        from .quality_review_ingest import canonical_symbol_resolver
        normalized_findings = _normalize_dropping_unbound_overbuild(
            packet,
            lens=lens,
            findings=decoded_findings,
            symbol_resolver=canonical_symbol_resolver(ctx.authority_repo),
            drop_overbuild=spent + 1 >= QUALITY_REVIEW_SUBMIT_MAX_ATTEMPTS,
            record=dropped_overbuild,
        )
        # Recompute the digest instead of trusting the file's digest field.
        quality_reviewer.verify_reviewer_receipt(
            {
                "schema_id": quality_reviewer.RECEIPT_SCHEMA_ID,
                "packet_sha256": packet_sha256,
                "target": dict(packet.get("target") or {}),
                "reviewer": {
                    "request_id": ctx.request_id,
                    "task_id": ctx.task_id,
                    "provider": ctx.runner,
                },
                "report": {
                    "lens": lens,
                    "read_only": True,
                    "can_mutate_repo": False,
                    "findings": normalized_findings,
                },
            },
            packet=packet,
            expected_reviewer_request_id=ctx.request_id,
            expected_reviewer_task_id=ctx.task_id,
            observed_provider=ctx.runner,
            observed_terminal_state="review_ready",
            audit_verified=True,
        )
    except quality_reviewer.ReviewerEvidenceError as exc:
        return _charge_failed_submit_attempt(
            ctx,
            tool,
            _record_rejected_finding_intent(
                ctx,
                tool,
                str(exc),
                packet_sha256=packet_sha256,
                lens=lens,
                raw_findings=list(findings),
            ),
        )
    normalized, errors = quality_evidence.normalize_reviewer_reports(
        [
            {
                "lens": lens,
                "provider": ctx.runner,
                "read_only": True,
                "can_mutate_repo": False,
                "findings": normalized_findings,
            }
        ]
    )
    if errors or len(normalized) != 1:
        return _charge_failed_submit_attempt(
            ctx,
            tool,
            _record_rejected_finding_intent(
                ctx,
                tool,
                (errors[0] if errors else "reviewer_report_invalid"),
                packet_sha256=packet_sha256,
                lens=lens,
                raw_findings=list(findings),
            ),
        )
    # NF-2026-01061: the report-level candidate binding the fold reads
    # (quality_evidence.reviewer_report_unbound_to_candidate).  Rows must name a
    # sealed changed path with its exact packet hash, so a contradicting list
    # is refused here, while the reviewer can still correct it.
    inspected_rows, inspected_reason = _inspected_file_rows(packet, inspected_files)
    if inspected_reason:
        # NF-2026-01078: a partial list names the missing paths to the reviewer
        # (the full reason), but the ledger row carries a fixed bounded token:
        # the violation column is truncated, and a refused CLEAN report must be
        # recognisable so its corrected clean resubmit is not read as an empty
        # report after a rejected finding intent.
        ledger_reason = inspected_reason
        if inspected_reason.startswith(QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX):
            ledger_reason = (
                QUALITY_REVIEW_INSPECTED_FILES_MISSING_CLEAN_TOKEN
                if not normalized_findings
                else QUALITY_REVIEW_INSPECTED_FILES_MISSING_PREFIX.rstrip(":")
            )
        recorded = _record_rejected_finding_intent(
            ctx,
            tool,
            ledger_reason,
            packet_sha256=packet_sha256,
            lens=lens,
            raw_findings=list(findings),
        )
        recorded["reason"] = inspected_reason
        return _charge_failed_submit_attempt(ctx, tool, recorded)
    receipt = {
        "schema_id": quality_reviewer.RECEIPT_SCHEMA_ID,
        "packet_sha256": packet_sha256,
        "target": {
            key: (packet.get("target") or {}).get(key)
            for key in ("request_id", "task_id", "claim_epoch")
        },
        "reviewer": {
            "request_id": ctx.request_id,
            "task_id": ctx.task_id,
        },
        "report": {
            **normalized[0],
            # The provider is deliberately omitted from the signed model
            # report. The coordinator inserts the adapter/provider observed
            # in its own process registry during receipt verification.
            "provider": "",
            # Absent unless supplied, so every other receipt is byte-identical.
            **(
                {quality_evidence.REVIEWER_INSPECTED_FILES_KEY: inspected_rows}
                if inspected_rows
                else {}
            ),
        },
    }
    receipt_bytes = json.dumps(
        receipt, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    submission_id = hashlib.sha256(receipt_bytes).hexdigest()
    if len(receipt_bytes) > QUALITY_REVIEW_RECEIPT_MAX_BYTES:
        # Nothing landed, so this is the reviewer's to shorten: spend a
        # correction and do not demand the identical oversized receipt.
        return _charge_failed_submit_attempt(
            ctx,
            tool,
            _record_rejected_finding_intent(
                ctx,
                tool,
                "quality_review_report_too_large",
                packet_sha256=packet_sha256,
                lens=lens,
                raw_findings=list(findings),
            ),
        )

    if not normalized_findings:
        # An empty report is only trusted once the ledger shows no rejected
        # intent came first.  A ledger that cannot be verified shows neither
        # way: the report is refused all the same, but as a persistence fault
        # (the supervisor's, uncharged, bounded by the durability bound) and
        # not as the reviewer's rejected intent.
        prior_rejected, ledger_fault = _prior_rejected_finding_intent(ctx, tool)
        if ledger_fault:
            return _charge_durability_failure(
                ctx,
                tool,
                spent=spent,
                submission_id=submission_id,
                branch=ledger_fault,
            )
        if prior_rejected:
            return _charge_failed_submit_attempt(
                ctx,
                tool,
                _record_rejected_finding_intent(
                    ctx,
                    tool,
                    "quality_review_empty_after_rejected_intent",
                    packet_sha256=packet_sha256,
                    lens=lens,
                    raw_findings=[],
                ),
            )

    # NF-2026-01061: an inline packet is not inspection.  Before anything is
    # sealed, this reviewer's own ledger must show a candidate read of a
    # CHANGED path, measured by the fold's own rule.
    inspection_refusal = _candidate_inspection_refusal(
        ctx, tool, packet=packet, findings=normalized_findings
    )
    if inspection_refusal is not None:
        return inspection_refusal

    def durable_ack(*, deduplicated: bool, retry_count: int) -> dict[str, Any]:
        ack = {
            "ok": True,
            "tool": tool,
            "status": "submitted",
            "durable": True,
            "submission_id": submission_id,
            "logical_receipt_count": 1,
            "retry_count": max(0, int(retry_count)),
            "deduplicated": bool(deduplicated),
            "packet_sha256": packet_sha256,
            "finding_count": len(normalized_findings),
        }
        ack.update(quality_reviewer.unbound_ack(normalized_findings, dropped_overbuild))
        return ack

    def verified_payloads() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
            return {}, []
        verification = verify_audit_ledger(
            ctx.audit_ledger_path,
            ctx.audit_hmac_key_path,
            task_id=ctx.task_id,
            runner=ctx.runner,
            topic=ctx.topic,
            request_id=ctx.request_id,
        )
        payloads = [
            payload
            for payload in verification.get("verified_payloads") or []
            if isinstance(payload, dict)
        ]
        return verification, payloads

    # A provider may retry after losing the tool response.  Reuse the already
    # authenticated record instead of appending another physical receipt.
    before, prior_payloads = verified_payloads()
    if prior_payloads:
        if any(payload != receipt for payload in prior_payloads):
            return _charge_failed_submit_attempt(
                ctx,
                tool,
                {
                    "ok": False,
                    "tool": tool,
                    "reason": "quality_review_submission_conflict",
                    "submission_id": submission_id,
                    "durable": bool(before.get("ok")),
                },
            )
        if before.get("ok") and int(before.get("entries_tampered") or 0) == 0:
            return durable_ack(deduplicated=True, retry_count=len(prior_payloads))

    appended = _append_audit(
        ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=len(normalized_findings),
        bytes_returned=0,
        authority_source="supervisor" if ctx._supervisor_owned else "runtime",
        authority_state="process_bound",
        payload=receipt,
        max_payload_bytes=QUALITY_REVIEW_RECEIPT_MAX_BYTES,
    )
    if not appended:
        # The audit ledger is unavailable, so nothing about this submission can
        # be authenticated: fail closed, without spending a correction.
        return _charge_durability_failure(
            ctx,
            tool,
            spent=spent,
            submission_id=submission_id,
            branch="audit_append_failed",
        )
    after, persisted_payloads = verified_payloads()
    durability_branch = _ledger_fault_branch(after)
    if not durability_branch and not persisted_payloads:
        durability_branch = "payload_not_persisted"
    if durability_branch:
        return _charge_durability_failure(
            ctx,
            tool,
            spent=spent,
            submission_id=submission_id,
            branch=durability_branch,
        )
    if any(payload != receipt for payload in persisted_payloads):
        return _charge_failed_submit_attempt(
            ctx,
            tool,
            {
                "ok": False,
                "tool": tool,
                "reason": "quality_review_submission_conflict",
                "submission_id": submission_id,
                "durable": True,
            },
        )
    return durable_ack(
        deduplicated=len(persisted_payloads) > 1,
        retry_count=max(0, len(persisted_payloads) - 1),
    )


def _json_escaped_width(character: str) -> int:
    """Bytes ``json.dumps`` spends on one character inside a string value.

    Measured against ``ensure_ascii=True``, the default the host and the tests
    serialize with, which also makes it an upper bound for an
    ``ensure_ascii=False`` encoder: a BMP character costs 6 here and at most 3
    UTF-8 bytes there.
    """

    code = ord(character)
    if character in '"\\':
        return 2
    if code in (0x08, 0x09, 0x0A, 0x0C, 0x0D):
        return 2
    if 0x20 <= code <= 0x7E:
        return 1
    return 12 if code > 0xFFFF else 6


def _quality_review_packet_parts(text: str, *, envelope_bytes: int) -> list[str]:
    """Split packet text into consecutive slices that rejoin to exactly it.

    The cap is on the SERIALIZED result rather than on the raw text, so each
    character is charged the width it occupies once escaped.  A packet whose
    evidence strings are mostly escapes would otherwise pass a raw-length check
    and still come back as one oversized line -- which is how NF-2026-01029
    produced a single ~26.6k-token result the host spilled to a file that could
    not be paged.
    """

    budget = max(1, QUALITY_REVIEW_PACKET_PART_BYTES - envelope_bytes)
    parts: list[str] = []
    start = 0
    width = 0
    for index, character in enumerate(text):
        cost = _json_escaped_width(character)
        if width + cost > budget and index > start:
            parts.append(text[start:index])
            start = index
            width = 0
        width += cost
    parts.append(text[start:])
    return parts


def quality_review_packet_read(
    ctx: WorkerToolContext,
    part: int = 0,
) -> dict[str, Any]:
    """Return one bounded part of the coordinator-bound, verified packet.

    Every verification below is the one the single-result version ran, in the
    same order and with the same typed refusals; only the delivery is paged.
    The parts are consecutive character slices of the canonical packet text --
    the exact bytes ``packet_sha256`` is the digest of -- so joining part 0
    through ``part_count - 1`` reproduces that text, and re-hashing the join
    re-authenticates it against the digest returned with every part.
    """

    tool = "quality_review_packet_read"
    path = ctx.quality_review_packet_path
    if path is None:
        return _violation(ctx, tool, "quality_review_packet_not_bound")
    try:
        if path.is_symlink() or not path.is_file():
            return _violation(ctx, tool, "quality_review_packet_invalid")
        measured = path.stat().st_size
        if measured > MAX_QUALITY_REVIEW_PACKET_BYTES:
            return _violation(
                ctx,
                tool,
                quality_reviewer.packet_too_large_refusal(
                    measured, MAX_QUALITY_REVIEW_PACKET_BYTES
                ),
            )
        before = path.read_bytes()
        # NF-2026-00794: bound to the sealed snapshot of the packet's exact
        # request, never to a live worktree that has since moved on.
        verified = quality_reviewer.verify_review_packet_sealed_candidate(
            path,
            _quality_review_candidate_root(ctx.repo),
            max_packet_bytes=MAX_QUALITY_REVIEW_PACKET_BYTES,
        )
        after = path.read_bytes()
        if before != after:
            return _violation(ctx, tool, "quality_review_packet_changed_during_read")
        packet = json.loads(after.decode("utf-8"))
    except WorkerToolError as exc:
        return _violation(ctx, tool, str(exc))
    except quality_reviewer.ReviewerEvidenceError as exc:
        return _violation(ctx, tool, str(exc))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _violation(ctx, tool, "quality_review_packet_unreadable")
    if not isinstance(packet, dict):
        return _violation(ctx, tool, "quality_review_packet_schema_mismatch")
    packet_sha256 = verified["packet_sha256"]
    text = json.dumps(
        {key: value for key, value in packet.items() if key != "packet_sha256"},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    # A part holds at least one character, so ``len(text)`` is the widest either
    # integer can print: the envelope reserved here is measured, never guessed.
    envelope = {
        "ok": True,
        "tool": tool,
        "packet_sha256": packet_sha256,
        "part": len(text),
        "part_count": len(text),
        "text": "",
    }
    parts = _quality_review_packet_parts(
        text,
        envelope_bytes=len(json.dumps(envelope).encode("utf-8")),
    )
    valid_part = (
        isinstance(part, int)
        and not isinstance(part, bool)
        and 0 <= part < len(parts)
    )
    if not valid_part:
        return _violation(ctx, tool, "quality_review_packet_part_invalid")
    result = {
        "ok": True,
        "tool": tool,
        "packet_sha256": packet_sha256,
        "part": part,
        "part_count": len(parts),
        "text": parts[part],
    }
    audit_configured = (
        ctx.audit_ledger_path is not None and ctx.audit_hmac_key_path is not None
    )
    appended = _append_audit(
        ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=len(
            json.dumps(result, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ),
        authority_source="candidate_packet",
        authority_state="quality_review_readonly",
        payload={
            "packet_sha256": packet_sha256,
            "target_request_id": verified["target_request_id"],
            "target_task_id": verified["target_task_id"],
            "part": part,
            "part_count": len(parts),
        },
    )
    if audit_configured and not appended:
        return {
            "ok": False,
            "tool": tool,
            "reason": "quality_review_packet_read_not_durable",
        }
    return result


def _input_left_out(value: Any) -> bool:
    """True when a caller left an optional tool input out: absent, null or blank."""
    return value is None or (isinstance(value, str) and not value.strip())


def _invalid_apply_text_fields(new: Any, idempotency_key: Any) -> list[str]:
    """Names of the ``new`` / ``idempotency_key`` inputs an apply cannot accept."""
    return [
        name
        for name, bad in (
            ("new", not isinstance(new, str)),
            (
                "idempotency_key",
                not isinstance(idempotency_key, str)
                or not idempotency_key.strip()
                or len(idempotency_key.encode("utf-8")) > 256,
            ),
        )
        if bad
    ]


class WorkerSemanticEditSession:
    """Request-local handles for Source-Graph-sized deterministic edits.

    Keeps a delivered-range registry keyed ``(path, current_sha256)`` ->
    ``(start_line, end_line, delivered_by)``, fed by ``prepare`` and by the
    body/file/lines Source Graph replies served through the same server
    (worker_validation-5).  A prepare whose range (or a containing range) was
    already delivered for the same file sha returns the hash-only receipt --
    which is all ``apply`` needs, since apply re-verifies both preimage hashes
    on the live file -- instead of re-sending bytes the caller already holds
    (83% of codex prepares were never applied and 93% targeted a file the run
    had already read).  Because the key carries the file sha, any edit
    invalidates every earlier delivery of that file.
    """

    _MAX_DELIVERED_RANGES_PER_FILE = 512
    _ONE_SHOT_NEXT_CALL = (
        "Call aiworkhub_worker_semantic_edit_apply with EITHER {target_id: "
        "<target_id returned by prepare>, new: <replacement text>, "
        "idempotency_key: <non-empty string of at most 256 UTF-8 bytes, unique "
        "to this edit>} OR, to edit in ONE call without prepare, {file_path, "
        "start_line, end_line, expected_first_line: <exact text of the first "
        "line to replace>, expected_last_line: <exact text of the last line to "
        "replace>, new, idempotency_key}; never both. Both one-call anchors "
        "must be non-blank lines: choose a range whose first and last lines "
        "are non-blank, or use prepare. Only for an intentional escape fix, "
        "add allow_escape_level_change: true."
    )

    def __init__(self, ctx: WorkerToolContext) -> None:
        self.ctx = ctx
        self._targets: dict[str, semantic_edit.PreparedLineTarget] = {}
        # NF-2026-01928: a create target binds a path that must not exist yet.
        self._create_targets: dict[str, str] = {}
        self._receipts: dict[str, dict[str, Any]] = {}
        self._one_shot_calls: dict[str, dict[str, Any]] = {}
        self._delivered: dict[tuple[str, str], list[tuple[int, int, str]]] = {}
        self._lock = threading.Lock()

    def _delivered_by(
        self, path: str, current_sha256: str, start_line: int, end_line: int,
    ) -> str | None:
        with self._lock:
            for start, end, delivered_by in self._delivered.get((path, current_sha256), ()):
                if start <= start_line and end_line <= end:
                    return delivered_by
        return None

    def _note_delivery(
        self, path: str, current_sha256: str, start_line: int, end_line: int,
        delivered_by: str,
    ) -> None:
        with self._lock:
            ranges = self._delivered.setdefault((path, current_sha256), [])
            ranges.append((start_line, end_line, delivered_by))
            if len(ranges) > self._MAX_DELIVERED_RANGES_PER_FILE:
                del ranges[: len(ranges) - self._MAX_DELIVERED_RANGES_PER_FILE]

    def note_source_graph_delivery(self, result: Mapping[str, Any]) -> int:
        """Register the hash-bound ranges a Source Graph reply already delivered.

        Only complete, fresh symbol bodies (``matches[*].source`` with a
        ``fresh`` per-file freshness), untruncated file previews (a windowed
        preview counts for the window it starts at, ``source_preview_line_start``
        through its last line; a whole-file preview for lines 1..N) and a lean
        ``mode=lines`` reply whose ``source_hash``, relative ``file_path`` and
        text line count agree with its range count; a paged (base64) reply or
        a fitted/truncated string is not a delivery.  Returns the number of
        ranges registered.
        """

        if not isinstance(result, Mapping) or result.get("ok") is not True:
            return 0
        payload = _source_graph_payload(result)
        if payload is None:
            # A lean mode=lines reply has no ``content``: recognise it by keys.
            parts = result.get("parts")  # NF-2026-03269: a batch registers each served part
            if isinstance(parts, list):
                return sum(self._note_lines_reply(p) for p in parts if isinstance(p, Mapping))
            return self._note_lines_reply(result)
        delivered_by = "source_graph:" + str(
            result.get("receipt_id") or str(result.get("content_sha256") or "")[:12]
        )
        registered = 0
        rows = payload.get("matches")
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            source = row.get("source")
            freshness = row.get("freshness")
            if (
                not isinstance(source, str) or not source
                or not isinstance(freshness, dict)
                or freshness.get("state") != "fresh"
            ):
                continue
            sha = str(freshness.get("disk_source_hash") or "")
            try:
                path = semantic_edit.normalize_relative_path(row.get("file_path"))
                start_line = int(row.get("line_start") or 0)
                end_line = int(row.get("line_end") or 0)
            except (semantic_edit.SemanticEditError, TypeError, ValueError):
                continue
            if not sha or start_line < 1 or end_line < start_line:
                continue
            # A body is "\n".join(lines[start-1:end]); a shorter string is a
            # trimmed one and was not fully delivered.
            if source.count("\n") + 1 != end_line - start_line + 1:
                continue
            self._note_delivery(path, sha, start_line, end_line, delivered_by)
            registered += 1
        contexts = payload.get("contexts")
        for context in contexts if isinstance(contexts, list) else []:
            if not isinstance(context, dict):
                continue
            preview = context.get("source_preview")
            if (
                not isinstance(preview, str) or not preview
                or context.get("source_preview_truncated") is not False
            ):
                continue
            file_row = context.get("file") if isinstance(context.get("file"), dict) else {}
            sha = str(file_row.get("source_hash") or "")
            try:
                path = semantic_edit.normalize_relative_path(
                    context.get("file_path") or file_row.get("file_path")
                )
            except semantic_edit.SemanticEditError:
                continue
            line_count = len(semantic_edit._split_lines(preview))
            if not sha or line_count < 1:
                continue
            # A windowed preview carries source_preview_line_start; only a
            # whole-file preview omits the key and begins at line 1.
            first = context.get("source_preview_line_start")
            start = (
                first if isinstance(first, int) and not isinstance(first, bool)
                and first >= 1 else 1
            )
            self._note_delivery(path, sha, start, start + line_count - 1, delivered_by)
            registered += 1
        return registered

    def _note_lines_reply(self, result: Mapping[str, Any]) -> int:
        """Register the range a lean ``mode=lines`` reply delivered, or 0.

        A lines reply has no ``content``, receipt_id or content_sha256; it is
        recognised by its keys and bound to ``(file_path, source_hash)``.  An
        absolute or escaping path, a non-int range, or a ``text`` whose line
        count differs from ``line_end - line_start + 1`` records nothing.
        """

        text = result.get("text")
        sha = result.get("source_hash")
        start_line = result.get("line_start")
        end_line = result.get("line_end")
        if (
            not isinstance(text, str) or not text
            or not isinstance(sha, str) or not sha
            or "total_lines" not in result
            or any(
                isinstance(value, bool) or not isinstance(value, int)
                for value in (start_line, end_line)
            )
            or start_line < 1 or end_line < start_line
        ):
            return 0
        try:
            path = semantic_edit.normalize_relative_path(result.get("file_path"))
        except (semantic_edit.SemanticEditError, TypeError, ValueError):
            return 0
        # Each served line is "N:text" joined by "\n", so a short or trimmed
        # text was not fully delivered.
        if text.count("\n") + 1 != end_line - start_line + 1:
            return 0
        self._note_delivery(
            path, sha, start_line, end_line,
            f"source_graph:lines:{start_line}-{end_line}",
        )
        return 1

    def prepare(
        self,
        *,
        file_path: str,
        start_line: int,
        end_line: int,
        include_fragment: bool = False,
        expected_first_line: str | None = None,
        expected_last_line: str | None = None,
        create: bool = False,
        audit: bool = True,
    ) -> dict[str, Any]:
        tool = "semantic_edit_prepare"
        if create is not False:
            return self._prepare_create(
                file_path=file_path, start_line=start_line, end_line=end_line,
                create=create, expected_first_line=expected_first_line,
                expected_last_line=expected_last_line, audit=audit,
            )
        try:
            target = semantic_edit.prepare_line_target(
                self.ctx.repo,
                path=file_path,
                start_line=start_line,
                end_line=end_line,
                allowed_writes=self.ctx.allowed_writes,
                expected_first_line=expected_first_line,
                expected_last_line=expected_last_line,
            )
        except semantic_edit.SemanticEditAnchorMismatch as exc:
            # The real lines and where the anchors do match ride on the reply
            # so the next prepare can name the intended range.  Unlike other
            # refusals this one carries file content, so the ledger records
            # the bytes it returns.
            shown = len(json.dumps(exc.detail, ensure_ascii=False).encode("utf-8"))
            _append_audit(
                self.ctx, tool=tool, ok=False, cache_hit=False, hit_count=0,
                bytes_returned=shown, violation=str(exc),
            )
            return {"ok": False, "tool": tool, "reason": str(exc), **exc.detail}
        except semantic_edit.SemanticEditError as exc:
            return _violation(self.ctx, tool, str(exc))
        target_id = secrets.token_hex(16)
        # The bound range, not the request: content anchors may have moved it.
        delivered_by = (
            None if include_fragment
            else self._delivered_by(
                target.path, target.current_sha256, target.start_line, target.end_line,
            )
        )
        with self._lock:
            self._targets[target_id] = target
        receipt = target.receipt(
            target_id=target_id, include_fragment=delivered_by is None,
        )
        if delivered_by is None:
            self._note_delivery(
                target.path, target.current_sha256, target.start_line, target.end_line,
                target_id,
            )
            bytes_returned = target.fragment_bytes
        else:
            receipt["delivered_by"] = delivered_by
            receipt["fragment_bytes_avoided"] = target.fragment_bytes
            bytes_returned = 0
        if audit:
            _append_audit(
                self.ctx,
                tool=tool,
                ok=True,
                cache_hit=delivered_by is not None,
                hit_count=1,
                bytes_returned=bytes_returned,
                authority_source="worker_workspace",
                authority_state="hash_bound_fragment",
                payload={key: value for key, value in receipt.items() if key != "fragment"},
            )
        return {"ok": True, "tool": tool, **receipt}

    _CREATE_NEXT_CALL = (
        "To create a NEW file in ONE call use aiworkhub_worker_semantic_edit_apply "
        "with {file_path, create: true, new: <the whole file content>, "
        "idempotency_key} and no start_line, end_line, anchors or target_id "
        "(aiworkhub_worker_semantic_edit_prepare with {file_path, start_line: 0, "
        "end_line: 0, create: true} then apply with {target_id, new, "
        "idempotency_key} also works)."
    )
    _EDITS_NEXT_CALL = (
        "To change 2 to 8 places of ONE file in one call use "
        "aiworkhub_worker_semantic_edit_apply with {file_path, edits: [{start_line, "
        "end_line, expected_first_line, expected_last_line, new}, ...], "
        "idempotency_key}: every line number means the file as it is before the "
        "call, ranges must not overlap, and target_id, new and the top-level range "
        "fields are not used."
    )

    def _prepare_create(
        self, *, file_path: str, start_line: int, end_line: int, create: Any,
        expected_first_line: str | None, expected_last_line: str | None,
        audit: bool = True,
    ) -> dict[str, Any]:
        """Bind a path that must not exist yet (NF-2026-01928).

        The containment, ``allowed_writes`` and absence checks are the shared
        :func:`semantic_edit_applier.create_target`; ``apply`` repeats them
        when it writes, so a path that appeared in between is refused.
        """

        tool = "semantic_edit_prepare"
        invalid_fields = [
            name for name, bad in (
                ("create", create is not True),
                ("start_line", start_line != 0 or isinstance(start_line, bool)),
                ("end_line", end_line != 0 or isinstance(end_line, bool)),
                ("expected_first_line", not _input_left_out(expected_first_line)),
                ("expected_last_line", not _input_left_out(expected_last_line)),
            ) if bad
        ]
        if invalid_fields:
            return _violation(
                self.ctx, tool, "semantic_edit_create_input_invalid",
                invalid_fields=invalid_fields, next_call=self._CREATE_NEXT_CALL,
            )
        try:
            relative = semantic_edit_applier.create_target(
                self.ctx.repo, file_path, allowed_writes=self.ctx.allowed_writes,
            )
        except semantic_edit.SemanticEditError as exc:
            return _violation(self.ctx, tool, str(exc))
        target_id = secrets.token_hex(16)
        with self._lock:
            self._create_targets[target_id] = relative
        receipt = {
            "target_id": target_id,
            "path": relative,
            "create": True,
            "start_line": 0,
            "end_line": 0,
            "current_sha256": "",
            "file_bytes": 0,
        }
        if audit:
            _append_audit(
                self.ctx,
                tool=tool,
                ok=True,
                cache_hit=False,
                hit_count=1,
                bytes_returned=0,
                authority_source="worker_workspace",
                authority_state="hash_bound_fragment",
                payload=receipt,
            )
        return {"ok": True, "tool": tool, **receipt}

    def _preimage_of(self, relative: str) -> tuple[str, int]:
        """sha256 and size of the file bytes an apply is about to replace.

        An unreadable file yields ``("", 0)``; the applier then refuses it with
        its own named cause, so no receipt is ever written for it.
        """

        try:
            data = semantic_edit.resolve_existing_file(
                self.ctx.repo, relative
            ).read_bytes()
        except (OSError, semantic_edit.SemanticEditError):
            return "", 0
        return hashlib.sha256(data).hexdigest(), len(data)

    def apply(
        self, *, target_id: str, new: str, idempotency_key: str,
        allow_escape_level_change: bool = False,
    ) -> dict[str, Any]:
        tool = "semantic_edit_apply"
        # NF-2026-01373: name every bad field and the exact valid call, or an
        # emulated-transport model retries the same incomplete call blind.
        invalid_fields = _invalid_apply_text_fields(new, idempotency_key)
        if not isinstance(target_id, str) or not target_id:
            invalid_fields.insert(0, "target_id")
        if invalid_fields:
            return _violation(
                self.ctx, tool, "semantic_edit_apply_input_invalid",
                invalid_fields=invalid_fields,
                next_call=(
                    "Call aiworkhub_worker_semantic_edit_apply with exactly "
                    "{target_id: <target_id returned by prepare>, new: "
                    "<replacement text>, idempotency_key: <non-empty string of "
                    "at most 256 UTF-8 bytes, unique to this edit>} and, only "
                    "for an intentional escape fix, allow_escape_level_change: "
                    "true."
                ),
            )
        if not isinstance(allow_escape_level_change, bool):
            return _violation(
                self.ctx, tool, "semantic_edit_escape_policy_invalid:0",
                next_call=(
                    "allow_escape_level_change must be the boolean true or "
                    "false; omit it unless the backslash change is intended."
                ),
            )
        new_sha256 = hashlib.sha256(new.encode("utf-8")).hexdigest()
        with self._lock:
            existing = self._receipts.get(idempotency_key)
            target = self._targets.get(target_id)
            created_path = self._create_targets.get(target_id)
        if existing is not None:
            # A replay is the SAME operation only when it names the same
            # prepared target AND the identical replacement bytes.  The cache
            # is keyed on idempotency_key alone, so a reused key that points at
            # a different target_id or different content is a caller error --
            # refuse it explicitly instead of silently discarding the new edit
            # and answering with the first call's receipt for a different file.
            if (
                existing["target_id"] != target_id
                or existing["new_sha256"] != new_sha256
            ):
                return _violation(
                    self.ctx, tool, "semantic_edit_idempotency_key_conflict"
                )
            return {**existing["receipt"], "idempotent_replay": True}
        if target is None and created_path is None:
            return _violation(self.ctx, tool, "semantic_edit_target_unknown")
        # NF-2026-02092: hash the bytes this apply is about to replace; an
        # earlier apply to the same file may have moved them off prepare's.
        preimage_sha256, preimage_bytes = (
            self._preimage_of(target.path) if target is not None else ("", 0)
        )
        try:
            if created_path is not None:
                # NF-2026-01928: the shared create re-checks allowed_writes,
                # containment and absence, and never overwrites.
                next_text, metrics = semantic_edit_applier.create_new_file(
                    self.ctx.repo,
                    created_path,
                    new,
                    allowed_writes=self.ctx.allowed_writes,
                )
            else:
                with semantic_edit.escape_level_change_allowed(allow_escape_level_change):
                    next_text, metrics = semantic_edit_applier.replace_prepared_range(
                        self.ctx.repo,
                        target,
                        new,
                        allowed_writes=self.ctx.allowed_writes,
                    )
        except (OSError, semantic_edit.SemanticEditError) as exc:
            # The edge-drop and escape-level refusals name the offending lines
            # and the next call; the file was not written.
            return _violation(
                self.ctx, tool, str(exc), **getattr(exc, "detail", {})
            )
        next_bytes = next_text.encode("utf-8", "surrogateescape")
        receipt = {
            "ok": True,
            "tool": tool,
            "schema_id": "aiworkhub.semantic_edit_apply_receipt.v1",
            "target_id": target_id,
            "path": target.path if target is not None else created_path,
            # The range actually replaced: content anchors may have moved it
            # off the one the caller first asked prepare for.
            "start_line": target.start_line if target is not None else 0,
            "end_line": target.end_line if target is not None else 0,
            # NF-2026-02092: the bytes this apply read and replaced, not the
            # ones prepare saw -- an earlier apply may have changed the file.
            "before_sha256": preimage_sha256,
            "after_sha256": hashlib.sha256(next_bytes).hexdigest(),
            "idempotency_key": idempotency_key,
            "idempotent_replay": False,
            "file_bytes": preimage_bytes,
            **metrics,
        }
        if target is not None and preimage_sha256 != target.current_sha256:
            receipt["prepared_sha256"] = target.current_sha256
            receipt["rebased"] = True
        # The authenticated audit record is part of the apply contract (see
        # _commit_receipt): a non-durable apply fails closed and is not cached.
        return self._commit_receipt(
            receipt, {"target_id": target_id, "new_sha256": new_sha256}
        )

    def apply_or_one_shot(
        self,
        *,
        new: str | None = None,
        idempotency_key: str,
        target_id: str = "",
        allow_escape_level_change: bool = False,
        file_path: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        expected_first_line: str | None = None,
        expected_last_line: str | None = None,
        create: bool = False,
        edits: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """``apply`` a prepared ``target_id``, or prepare and apply in one call.

        A ``target_id`` takes the two-call path unchanged.  Without one, all
        five one-shot inputs are required: ``prepare`` binds the range (its
        refusal is returned as is) and ``apply`` then writes it, so neither
        gate is restated here.  A repeat of a one-shot call that already
        succeeded replays through the target it bound, because preparing again
        would hold it to anchors its own edit has since changed.

        ``create=true`` (a NEW file) and ``edits`` (2 to 8 ranges of one file)
        are the two other one-call forms; see :meth:`_one_call`.
        """
        tool = "semantic_edit_apply"
        one_shot = {
            "file_path": file_path,
            "start_line": start_line,
            "end_line": end_line,
            "expected_first_line": expected_first_line,
            "expected_last_line": expected_last_line,
        }
        supplied = [
            name for name, value in one_shot.items() if not _input_left_out(value)
        ]
        if create is not False or edits is not None:
            others = {key: value for key, value in one_shot.items() if key != "file_path"}
            return self._one_call(
                create=create, edits=edits, file_path=file_path, new=new,
                idempotency_key=idempotency_key,
                allow_escape_level_change=allow_escape_level_change,
                others={"target_id": target_id, **others},
            )
        if target_id not in (None, ""):
            if supplied:
                return _violation(
                    self.ctx, tool, "semantic_edit_apply_input_invalid",
                    invalid_fields=["target_id", *supplied],
                    next_call=self._ONE_SHOT_NEXT_CALL,
                )
            return self.apply(
                target_id=target_id, new=new, idempotency_key=idempotency_key,
                allow_escape_level_change=allow_escape_level_change,
            )
        if all(type(value) is int and value == 0 for value in (start_line, end_line)):
            # Line 0 is the create form's, never a range: name the one call.
            return _violation(
                self.ctx, tool, "semantic_edit_apply_input_invalid",
                invalid_fields=["start_line", "end_line"],
                next_call=self._CREATE_NEXT_CALL,
            )
        invalid_fields = [
            *(name for name in one_shot if name not in supplied),
            *_invalid_apply_text_fields(new, idempotency_key),
        ]
        if invalid_fields:
            return _violation(
                self.ctx, tool, "semantic_edit_apply_input_invalid",
                invalid_fields=invalid_fields, next_call=self._ONE_SHOT_NEXT_CALL,
            )
        request = (*one_shot.values(), hashlib.sha256(new.encode("utf-8")).hexdigest())
        with self._lock:
            recorded = self._one_shot_calls.get(idempotency_key)
        if recorded is not None and recorded["request"] == request:
            bound_target_id = recorded["target_id"]
        else:
            prepared = self.prepare(
                file_path=file_path, start_line=start_line, end_line=end_line,
                expected_first_line=expected_first_line,
                expected_last_line=expected_last_line,
            )
            if prepared.get("ok") is not True:
                return prepared
            bound_target_id = prepared["target_id"]
        applied = self.apply(
            target_id=bound_target_id, new=new, idempotency_key=idempotency_key,
            allow_escape_level_change=allow_escape_level_change,
        )
        if applied.get("ok") is True and recorded is None:
            with self._lock:
                self._one_shot_calls[idempotency_key] = {
                    "request": request, "target_id": bound_target_id,
                }
        return {**applied, "mode": "one_shot"}

    _EDIT_KEYS = (
        "start_line", "end_line", "expected_first_line", "expected_last_line", "new",
    )

    @classmethod
    def _edit_entry_problems(cls, edits: Any) -> list[str]:
        """Names of the ``edits`` inputs that are not 2 to 8 complete entries."""
        if not isinstance(edits, list) or not 2 <= len(edits) <= 8:
            return ["edits"]
        problems: list[str] = []
        for index, entry in enumerate(edits):
            if not isinstance(entry, dict) or set(entry) != set(cls._EDIT_KEYS):
                problems.append(f"edits[{index}]")
                continue
            for name in cls._EDIT_KEYS:
                value = entry[name]
                if name in ("start_line", "end_line"):
                    bad = isinstance(value, bool) or not isinstance(value, int)
                elif name == "new":
                    bad = not isinstance(value, str)
                else:
                    bad = not isinstance(value, str) or _input_left_out(value)
                if bad:
                    problems.append(f"edits[{index}].{name}")
        return problems

    def _one_call(
        self, *, create: Any, edits: Any, file_path: Any, new: Any,
        idempotency_key: Any, allow_escape_level_change: Any, others: dict[str, Any],
    ) -> dict[str, Any]:
        """The two one-call forms: create a NEW file, or edit ranges of one file.

        ``others`` are the inputs that belong to neither form; one that is
        supplied (a line number 0 included) is refused by name.  The replay
        record is checked before anything is prepared, because a created file
        already exists on the repeat.  Neither form writes a prepare row: the
        one apply row is the call's evidence.
        """
        tool = "semantic_edit_apply"
        creating = create is not False
        bad = [name for name, value in others.items() if not _input_left_out(value)]
        if creating:
            if create is not True:
                bad.insert(0, "create")
            if edits is not None:
                bad.append("edits")
            bad += _invalid_apply_text_fields(new, idempotency_key)
            next_call, mode = self._CREATE_NEXT_CALL, "one_call_create"
        else:
            if new is not None:
                bad.append("new")
            bad += _invalid_apply_text_fields("", idempotency_key)
            bad += self._edit_entry_problems(edits)
            next_call, mode = self._EDITS_NEXT_CALL, "one_call_edits"
        if not isinstance(file_path, str) or _input_left_out(file_path):
            bad.append("file_path")
        if not isinstance(allow_escape_level_change, bool):
            bad.append("allow_escape_level_change")
        if bad:
            return _violation(
                self.ctx, tool, "semantic_edit_apply_input_invalid",
                invalid_fields=bad, next_call=next_call,
            )

        def digest(text: str) -> str:
            return hashlib.sha256(text.encode("utf-8")).hexdigest()

        request = (mode, file_path, allow_escape_level_change) + (
            (digest(new),) if creating else tuple(
                (*(entry[name] for name in self._EDIT_KEYS[:4]), digest(entry["new"]))
                for entry in edits
            )
        )
        with self._lock:
            existing = self._receipts.get(idempotency_key)
        if existing is not None:
            if existing.get("request") != request:
                return _violation(self.ctx, tool, "semantic_edit_idempotency_key_conflict")
            return {**existing["receipt"], "idempotent_replay": True, "mode": mode}
        if creating:
            prepared = self._prepare_create(
                file_path=file_path, start_line=0, end_line=0, create=True,
                expected_first_line=None, expected_last_line=None, audit=False,
            )
            if prepared.get("ok") is not True:
                return prepared
            applied = self.apply(
                target_id=prepared["target_id"], new=new,
                idempotency_key=idempotency_key,
            )
        else:
            applied = self._apply_edits(
                file_path=file_path, edits=edits, idempotency_key=idempotency_key,
                allow_escape_level_change=allow_escape_level_change,
            )
        if applied.get("ok") is True:
            with self._lock:
                record = self._receipts.get(idempotency_key)
                if record is not None:
                    record["request"] = request
        return {**applied, "mode": mode}

    def _apply_edits(
        self, *, file_path: str, edits: list[dict[str, Any]], idempotency_key: str,
        allow_escape_level_change: bool,
    ) -> dict[str, Any]:
        """Bind every range, check them together, then write the file once.

        Each range goes through :meth:`prepare` (same anchors, relocation and
        hash rules); the bound ranges must share one file hash and not
        overlap.  Any refusal names ``edit_index`` and leaves the file as it was.
        """
        tool = "semantic_edit_apply"
        targets: list[semantic_edit.PreparedLineTarget] = []
        target_ids: list[str] = []
        try:
            for index, entry in enumerate(edits):
                prepared = self.prepare(
                    file_path=file_path, audit=False,
                    **{name: entry[name] for name in self._EDIT_KEYS[:4]},
                )
                if prepared.get("ok") is not True:
                    return {**prepared, "edit_index": index}
                target_ids.append(prepared["target_id"])
                with self._lock:
                    targets.append(self._targets[prepared["target_id"]])
        finally:
            with self._lock:
                for bound_id in target_ids:
                    self._targets.pop(bound_id, None)
        first = targets[0]
        for index, target in enumerate(targets):
            if target.path != first.path or target.current_sha256 != first.current_sha256:
                return _violation(
                    self.ctx, tool, "semantic_edit_ranges_file_state_differs",
                    edit_index=index,
                )
        order = sorted(
            range(len(targets)),
            key=lambda i: (targets[i].start_line, targets[i].end_line),
        )
        for earlier, later in zip(order, order[1:]):
            if targets[later].start_line <= targets[earlier].end_line:
                return _violation(
                    self.ctx, tool, "semantic_edit_ranges_overlap",
                    edit_index=max(earlier, later),
                    overlaps_edit_index=min(earlier, later),
                )
        before_sha256, before_bytes = self._preimage_of(first.path)
        try:
            with semantic_edit.escape_level_change_allowed(allow_escape_level_change):
                next_text, metrics = semantic_edit_applier.replace_prepared_ranges(
                    self.ctx.repo, targets, [entry["new"] for entry in edits],
                    allowed_writes=self.ctx.allowed_writes,
                )
        except (OSError, semantic_edit.SemanticEditError) as exc:
            detail = dict(getattr(exc, "detail", {}))
            tail = str(exc).rsplit(":", 1)[-1]
            index = detail.get("range_index", int(tail) if tail.isdigit() else None)
            if index is not None:
                detail["edit_index"] = index
            return _violation(self.ctx, tool, str(exc), **detail)
        receipt = {
            "ok": True,
            "tool": tool,
            "schema_id": "aiworkhub.semantic_edit_apply_receipt.v1",
            "path": first.path,
            # The bound ranges, in caller order, as the file was before the call.
            "edits": [
                {"start_line": target.start_line, "end_line": target.end_line}
                for target in targets
            ],
            "before_sha256": before_sha256,
            "after_sha256": hashlib.sha256(
                next_text.encode("utf-8", "surrogateescape")
            ).hexdigest(),
            "idempotency_key": idempotency_key,
            "idempotent_replay": False,
            "file_bytes": before_bytes,
            **metrics,
        }
        return self._commit_receipt(receipt, {"target_id": "", "new_sha256": ""})

    def _commit_receipt(
        self, receipt: dict[str, Any], record: dict[str, Any],
    ) -> dict[str, Any]:
        """Write the authenticated audit row for ``receipt``, then cache it.

        The audit record is part of the apply contract, not a fire-and-forget
        side effect: process_launcher counts semantic-edit runtime evidence
        from these ledger receipts, so an apply whose record could not be
        written fails closed rather than report ok: True for a change
        acceptance can never observe.  A ctx with no ledger bound leaves audit
        intentionally disabled (the append is a no-op returning False) and is
        not a durability failure.  Only a receipt the ledger recorded (or that
        needed no ledger) is cached, so a same-key retry never replays a
        success the ledger never authenticated.
        """
        tool = "semantic_edit_apply"
        audit_configured = (
            self.ctx.audit_ledger_path is not None
            and self.ctx.audit_hmac_key_path is not None
        )
        appended = _append_audit(
            self.ctx,
            tool=tool,
            ok=True,
            cache_hit=False,
            hit_count=1,
            bytes_returned=len(json.dumps(receipt, sort_keys=True).encode("utf-8")),
            authority_source="worker_workspace",
            authority_state="deterministic_apply",
            payload=receipt,
        )
        if audit_configured and not appended:
            return {
                "ok": False,
                "tool": tool,
                "reason": "semantic_edit_apply_not_durable",
                "target_id": receipt.get("target_id", ""),
                "path": receipt["path"],
            }
        with self._lock:
            self._receipts[receipt["idempotency_key"]] = {"receipt": receipt, **record}
        return receipt


SEMANTIC_EDIT_EXCEPTION_SCHEMA_ID = "aiworkhub.semantic_edit_exception_declaration.v1"


def semantic_edit_exception_declare(
    ctx: WorkerToolContext,
    *,
    path: str,
    exception: str,
    reason: str = "",
) -> dict[str, Any]:
    """Record "I changed this path WITHOUT the semantic editor, for this reason".

    A RECORD, never a gate.  It refuses nothing, it changes nothing in the
    tree, and no acceptance path consults it.  Its only consumer is
    ``process_launcher._semantic_edit_coverage``, where a changed path holding
    no apply receipt and no declaration is reported as ``undeclared_raw_only``;
    this tool is how a worker moves such a path from undeclared to DECLARED.

    It exists because the mandate has three legitimate exceptions -- a new
    file, a change spanning most of a file, and an adapter without these tools
    -- so a blanket deny of the raw editor would be wrong, and because a failed
    ``prepare``/``apply`` must not silently become an unrecorded raw edit.  The
    fallback is permitted; the fallback going UNRECORDED is what is not.

    Deliberately NOT validated against the exception vocabulary: an unknown
    code is reported by the coverage record as ``unknown_exception_code``,
    which is visible, whereas refusing it here would destroy the evidence that
    a worker took a fallback at all.  For the same reason a path outside
    ``allowed_writes`` is recorded rather than refused, with
    ``path_in_allowed_writes`` stating the fact next to it.

    The ledger payload is exactly ``path``/``exception``/``reason`` because
    ``verify_audit_ledger`` hashes ``path`` into the same ``path_sha256`` join
    key it derives for an apply receipt.  A second shape would not join.
    """

    tool = "semantic_edit_exception_declare"
    try:
        relative = semantic_edit.normalize_relative_path(path)
    except semantic_edit.SemanticEditError as exc:
        # A declaration that cannot name a path is not evidence -- the coverage
        # record would have nothing to join it to -- so the unjoinable row is
        # never written into the authenticated ledger.  Reported, not refused.
        return {
            "ok": True,
            "tool": tool,
            "schema_id": SEMANTIC_EDIT_EXCEPTION_SCHEMA_ID,
            "is_gate": False,
            "recorded": False,
            "unrecorded_reason": str(exc)[:120],
            "token_savings_claimed": False,
        }
    declared = str(exception or "")[:64]
    reason_text = str(reason or "")[:200]
    recorded = _append_audit(
        ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=0,
        authority_source="worker_workspace",
        authority_state="declared_exception",
        payload={"path": relative, "exception": declared, "reason": reason_text},
    )
    return {
        "ok": True,
        "tool": tool,
        "schema_id": SEMANTIC_EDIT_EXCEPTION_SCHEMA_ID,
        "is_gate": False,
        # False also when this ctx has no ledger bound (audit intentionally
        # disabled); the caller is told, rather than being shown a success the
        # coverage record will never see.
        "recorded": bool(recorded),
        "path": relative,
        "exception": declared,
        "reason": reason_text,
        "path_in_allowed_writes": semantic_edit.path_is_allowed(
            relative, ctx.allowed_writes
        ),
        "token_savings_claimed": False,
    }


def worker_delete_file(ctx: WorkerToolContext, *, path: str) -> dict[str, Any]:
    """Delete one existing regular file inside ``allowed_writes`` (NF-2026-02972).

    A deletion-only refactor had no contained channel and blocked with
    ``worker_blocker_reported:environment``.  The checks are the semantic
    editor's own, so a delete is contained exactly like an edit: a repo-relative
    path with no ``..`` or drive (``normalize_relative_path``), no ``.git`` or
    ``.aiworkhub`` component, covered by ``allowed_writes``, and an existing
    regular file under no symlink or junction (``resolve_existing_file``, which
    also refuses a directory or a missing path).  Every refusal is named and
    deletes nothing.  The removal itself lands in the worktree, so the
    candidate delta reports the path deleted and ``promote`` unlinks it in
    canonical at accept; no second bookkeeping channel exists to drift.
    """

    tool = "delete_file"
    from . import private_repository_paths

    try:
        relative = semantic_edit.normalize_relative_path(path)
        # The one private-state predicate (casefolded, any depth, ADS and
        # trailing-dot spellings): .git, .aiworkhub, .env, credential stores.
        if private_repository_paths.is_private_read_path(relative):
            raise semantic_edit.SemanticEditError(f"worker_delete_private_path:{relative}")
        if not semantic_edit.path_is_allowed(relative, ctx.allowed_writes):
            raise semantic_edit.SemanticEditError(f"semantic_edit_path_not_allowed:{relative}")
        target = semantic_edit.resolve_existing_file(ctx.repo, relative)
    except semantic_edit.SemanticEditError as exc:
        return _violation(ctx, tool, str(exc))
    try:
        file_bytes = target.stat().st_size
        target.unlink()
    except OSError as exc:
        return _violation(
            ctx, tool, f"worker_delete_failed:{relative}:errno={exc.errno}"
        )
    recorded = _append_audit(
        ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=0,
        authority_source="worker_workspace",
        authority_state="deterministic_delete",
        payload={"path": relative, "file_bytes": file_bytes},
    )
    return {
        "ok": True,
        "tool": tool,
        "path": relative,
        "deleted": True,
        "file_bytes": file_bytes,
        "recorded": bool(recorded),
    }


# NF-2026-02655: a worker that finds its card cannot be completed as written
# says so in ONE structured call instead of leaving the manager to rebuild the
# reason from logs. The kinds are a closed set; the finalizer reads the row
# back through ``verify_audit_ledger`` (``blocker_reports``).
BLOCKER_REPORT_SCHEMA_ID = "aiworkhub.worker_blocker_report.v1"
BLOCKER_REPORT_KINDS: frozenset[str] = frozenset(
    {"scope", "missing_input", "contradictory_contract", "environment"}
)
# 200 cut a cause mid-sentence and sent the manager to the raw stdout log. 1000
# letters stay inside WORKER_FINAL_TEXT_MAX_BYTES (4096) at 3 bytes a letter.
BLOCKER_REPORT_REASON_MAX_CHARS = 1000
BLOCKER_REPORT_MAX_PATHS = 16
BLOCKER_REPORT_PATH_MAX_CHARS = 240


def worker_blocker_report(
    ctx: WorkerToolContext,
    *,
    kind: str,
    reason: str,
    paths: list[str] | None = None,
) -> dict[str, Any]:
    """Record "this card cannot be completed as written" in the authenticated ledger.

    Unlike ``semantic_edit_exception_declare`` this row IS consulted: the
    finalizer ends a run holding one as blocked, with the report as the
    manager-facing ``worker_final_text``. It only ever ends in blocked -- it
    never skips validation for an accepted candidate and never widens
    ``allowed_writes``. So a row that could not be read back exactly (an
    unknown kind, an empty reason, a path escaping the repository, too many
    paths) is refused by name and NOTHING is written. A path outside
    ``allowed_writes`` is legal here; naming it is usually the point.
    """

    tool = "blocker_report"

    def _refused(error: str, detail: str = "") -> dict[str, Any]:
        return {
            "ok": False,
            "tool": tool,
            "schema_id": BLOCKER_REPORT_SCHEMA_ID,
            "error": error,
            "detail": detail[:120],
            "recorded": False,
            "allowed_kinds": sorted(BLOCKER_REPORT_KINDS),
        }

    kind_text = str(kind or "").strip()
    if kind_text not in BLOCKER_REPORT_KINDS:
        return _refused("blocker_report_unknown_kind", kind_text[:64])
    full_reason = str(reason or "").strip()
    reason_text = full_reason[:BLOCKER_REPORT_REASON_MAX_CHARS]
    reason_cut = len(full_reason) > len(reason_text)
    if not reason_text:
        return _refused("blocker_report_empty_reason")
    raw_paths = [paths] if isinstance(paths, str) else list(paths or ())
    if len(raw_paths) > BLOCKER_REPORT_MAX_PATHS:
        return _refused(
            "blocker_report_too_many_paths", f"max={BLOCKER_REPORT_MAX_PATHS}"
        )
    relative_paths: list[str] = []
    for raw in raw_paths:
        try:
            relative = semantic_edit.normalize_relative_path(str(raw))
        except semantic_edit.SemanticEditError as exc:
            return _refused("blocker_report_bad_path", str(exc))
        if len(relative) > BLOCKER_REPORT_PATH_MAX_CHARS:
            return _refused(
                "blocker_report_bad_path", f"max_chars={BLOCKER_REPORT_PATH_MAX_CHARS}"
            )
        if relative not in relative_paths:
            relative_paths.append(relative)
    recorded = _append_audit(
        ctx,
        tool=tool,
        ok=True,
        cache_hit=False,
        hit_count=1,
        bytes_returned=0,
        authority_source="worker_workspace",
        authority_state="declared_blocker",
        payload={"kind": kind_text, "reason": reason_text, "paths": relative_paths},
    )
    return {
        "ok": True,
        "tool": tool,
        "schema_id": BLOCKER_REPORT_SCHEMA_ID,
        # False when no ledger is bound to this ctx: then the finalizer never
        # sees the report, and the caller is told so rather than shown success.
        "recorded": bool(recorded),
        "kind": kind_text,
        "reason": reason_text,
        # Never a silent cut: the worker learns its text did not fit.
        **({"reason_cut_at": BLOCKER_REPORT_REASON_MAX_CHARS} if reason_cut else {}),
        "paths": relative_paths,
        "next": (
            "stop and end the run: it finishes blocked and the manager reads this"
            if recorded
            else "not recorded: no audit ledger is bound to this run"
        ),
    }

# ---------------------------------------------------------------------------
# Bounded validation execution + exit preflight (token audit 2026-09-08)
#
# Measured over 659 parseable worker runs (22,204 tool calls, 194.7 MB of
# tool-result bytes): VALIDATION was 42.7% of every byte on 16.1% of calls.
# Codex alone spent 82.0 MB on validation, of which 170 single calls carried
# more than 100 KB each (74.9 MB) and one pytest call returned 988,306 bytes;
# per-run p90 was 666 KB.  34% of validation commands exited non-zero, and 550
# IDENTICAL commands were re-run inside one run (14.7 MB) across 210 of 478
# runs.  Workers already tried to self-trim -- 777 calls piped to tail/head.
# Separately the worker RE-DERIVED the command: env probes in 146 of 181 claude
# runs, 109 distinct first-token spellings, and only 39-49% of commands were
# the card's declared command verbatim.
#
# So the server resolves the command itself, runs it, and returns the finalizer
# -shaped record instead of the log.  Full output always lands on disk and is
# addressable by sha256, so nothing is lost -- it simply stops being re-sent on
# every subsequent turn.
# ---------------------------------------------------------------------------

MAX_VALIDATION_DIAGNOSTIC_TAIL_CHARS = 2048
MAX_VALIDATION_SUMMARY_LINES = 40
MAX_VALIDATION_PATH_REFS = 40
MAX_VALIDATION_OUTPUT_PAGE_BYTES = 8 * 1024
# Bounded, process-local memo of (command, candidate bytes) -> receipt.  The
# candidate-bytes half is what makes it safe: an edit to ANY allowed_writes path
# changes the key, so a stale pass can never be served after a change.
MAX_VALIDATION_MEMO_ENTRIES = 32
# (request_id, command_sha256, candidate_bytes_sha256, toolchain_registry_digest)
_ValidationMemoKey = tuple[str, str, str, str]
_VALIDATION_MEMO: dict[_ValidationMemoKey, dict[str, Any]] = {}
_VALIDATION_MEMO_LOCK = threading.Lock()
# The auto-attached exit preflight is one-shot per (task, request): a worker
# that finishes a green validation gets the contract diagnostics in that same
# tool result -- exactly one more turn's worth of information -- and never a
# second time, so it cannot loop on it.
_EXIT_PREFLIGHT_AUTO_ATTACHED: set[tuple[str, str]] = set()
_EXIT_PREFLIGHT_LOCK = threading.Lock()

_VALIDATION_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PYTEST_SUMMARY_RE = re.compile(r"^(?:FAILED|ERROR)\s+\S.*$")
_PATH_REF_RE = re.compile(r"(?<![\w/.])([\w./\-]+\.(?:py|js|ts|tsx|jsx|json|md)):(\d+)")

# Failure classes this tool reports.  They are advisory labels for the worker,
# never a terminal substatus -- ``task_fsm`` owns that vocabulary and never
# reads these.
VALIDATION_FAILURE_CLASSES: tuple[str, ...] = (
    "passed",
    "test_failed",
    "collection_error",
    "validator_finding",
    "tool_unavailable",
    "timed_out",
    "nonzero_exit",
)


def _validation_memo_reset() -> None:
    """Clear the process-local memo and one-shot preflight arming (tests)."""

    with _VALIDATION_MEMO_LOCK:
        _VALIDATION_MEMO.clear()
    with _EXIT_PREFLIGHT_LOCK:
        _EXIT_PREFLIGHT_AUTO_ATTACHED.clear()


def _cached_validation_receipt(
    ctx: WorkerToolContext, memo_key: _ValidationMemoKey, index: int
) -> dict[str, Any] | None:
    """The memoised receipt for ``memo_key``, audited as a memo hit, or None."""

    with _VALIDATION_MEMO_LOCK:
        cached = _VALIDATION_MEMO.get(memo_key)
    if cached is None:
        return None
    _append_audit(
        ctx,
        tool="validation_command",
        ok=cached.get("returncode") == 0,
        cache_hit=True,
        hit_count=1,
        bytes_returned=0,
        authority_source="worker_advisory",
        authority_state="validation_memo_hit",
    )
    return {**cached, "unchanged_since_last_run": True, "index": index}


def _validation_memo_key(
    ctx: WorkerToolContext,
    command_sha256: str,
    candidate_digest: str,
    registry_root: Any,
) -> _ValidationMemoKey:
    """The memo key for one validation row (NF-2026-02781).

    The toolchain registry's content digest is part of the key: the resolved
    ``path_prepend``/env a row runs with derives from ``toolchains.json``, so an
    edit under this running server must miss the memo instead of replaying a
    receipt produced under the old PATH.  ``candidate_digest`` stays at index 2.
    ``registry_root`` is whatever registry the row itself reads: the live
    canonical repo, or the launch-sealed bundle in the sandbox (NF-2026-02847).
    """

    from .toolchain_registry import registry_digest

    return (
        str(ctx.request_id),
        command_sha256,
        candidate_digest,
        registry_digest(registry_root),
    )


def _remember_validation_receipt(
    memo_key: _ValidationMemoKey, receipt: Mapping[str, Any]
) -> None:
    with _VALIDATION_MEMO_LOCK:
        _VALIDATION_MEMO[memo_key] = dict(receipt)
        while len(_VALIDATION_MEMO) > MAX_VALIDATION_MEMO_ENTRIES:
            _VALIDATION_MEMO.pop(next(iter(_VALIDATION_MEMO)))


def _contract_packet(ctx: WorkerToolContext) -> dict[str, Any]:
    """Read the coordinator-sealed contract packet, or fail closed with why."""

    path = ctx.contract_packet_path
    if path is None:
        raise WorkerToolError("worker_contract_packet_not_bound")
    try:
        if path.is_symlink() or not path.is_file():
            raise WorkerToolError(f"worker_contract_packet_not_file:{path}")
        if path.stat().st_size > 4 * 1024 * 1024:
            raise WorkerToolError("worker_contract_packet_too_large")
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerToolError("worker_contract_packet_unreadable") from exc
    if not isinstance(payload, dict):
        raise WorkerToolError("worker_contract_packet_invalid")
    return payload


def _packet_workspace(ctx: WorkerToolContext, packet: Mapping[str, Any]) -> Any:
    """Rebuild the launcher's ``WorkerWorkspace`` view inside the sandbox.

    The baselines are the coordinator's own sealed maps -- not recomputed here
    -- so ``validate_required_outputs`` measures precisely what the finalizer
    will measure after exit.  ``worker_workspace`` is imported lazily because it
    imports THIS module during host-side provisioning.
    """

    from . import worker_workspace
    from .toolchain_registry import REGISTRY_BUNDLE_PACKET_KEY

    home = (
        ctx.contract_packet_path.parent
        if ctx.contract_packet_path is not None
        else ctx.repo
    )
    return worker_workspace.WorkerWorkspace(
        request_id=str(packet.get("request_id") or ctx.request_id),
        repo=ctx.authority_repo,
        path=ctx.repo,
        home=home,
        allowed_writes=tuple(
            str(v) for v in (packet.get("allowed_writes") or ctx.allowed_writes)
        ),
        parent_baseline={
            str(k): (None if v is None else str(v))
            for k, v in dict(packet.get("parent_baseline") or {}).items()
        },
        workspace_baseline={
            str(k): (None if v is None else str(v))
            for k, v in dict(packet.get("workspace_baseline") or {}).items()
        },
        inherited_rework_paths=tuple(
            str(v) for v in (packet.get("inherited_rework_paths") or ())
        ),
        base_oid=str(packet.get("base_oid") or "") or None,
        toolchain_registry_bundle=packet.get(REGISTRY_BUNDLE_PACKET_KEY),
    )


def _candidate_bytes_digest(
    workspace_path: Path, allowed_writes: Sequence[str]
) -> str:
    """Digest the CURRENT bytes of every allowed_writes path in the worktree.

    This is the half of the memo key that makes memoisation correct rather than
    merely fast: any edit to a path this card may write changes the digest, so
    a cached pass can never outlive the bytes it was measured on.  A pattern
    that matches nothing contributes its own name and an empty marker, so a
    file appearing or disappearing also moves the key.
    """

    digest = hashlib.sha256()
    for pattern in sorted({str(p) for p in allowed_writes}):
        digest.update(pattern.encode("utf-8"))
        digest.update(b"\x00")
        try:
            if any(ch in pattern for ch in "*?["):
                matches = sorted(workspace_path.glob(pattern))
            else:
                candidate = workspace_path / Path(*PurePosixPath(pattern).parts)
                matches = [candidate] if candidate.exists() else []
        except (OSError, ValueError):
            digest.update(b"unreadable\x00")
            continue
        for match in matches:
            try:
                relative = match.relative_to(workspace_path).as_posix()
            except ValueError:
                continue
            digest.update(relative.encode("utf-8"))
            digest.update(b"\x00")
            try:
                if match.is_symlink() or not match.is_file():
                    digest.update(b"non_file\x00")
                    continue
                digest.update(hashlib.sha256(match.read_bytes()).digest())
            except OSError:
                digest.update(b"unreadable")
            digest.update(b"\x00")
    return digest.hexdigest()


def _classify_validation_failure(
    returncode: int, summary_lines: Sequence[str], text: str, timed_out: bool
) -> str:
    if timed_out:
        return "timed_out"
    if returncode == 0:
        return "passed"
    lowered = text.lower()
    if returncode == 127 or "no module named" in lowered or "command not found" in lowered:
        return "tool_unavailable"
    if "error collecting" in lowered or "errors during collection" in lowered:
        return "collection_error"
    if summary_lines:
        return "test_failed"
    return "nonzero_exit"


def _validation_digest(
    *,
    text: str,
    returncode: int,
    timed_out: bool,
    total_bytes: int,
) -> dict[str, Any]:
    """Reduce a validation log to the record the finalizer itself would keep."""

    summary_lines = [
        line.strip()
        for line in text.splitlines()
        if _PYTEST_SUMMARY_RE.match(line.strip())
    ][:MAX_VALIDATION_SUMMARY_LINES]
    path_refs: list[str] = []
    for match in _PATH_REF_RE.finditer(text):
        ref = f"{match.group(1)}:{match.group(2)}"
        if ref not in path_refs:
            path_refs.append(ref)
        if len(path_refs) >= MAX_VALIDATION_PATH_REFS:
            break
    truncated = len(text) > MAX_VALIDATION_DIAGNOSTIC_TAIL_CHARS
    return {
        "diagnostic_tail": text[-MAX_VALIDATION_DIAGNOSTIC_TAIL_CHARS:],
        "stdout_truncated": truncated,
        "output_bytes": total_bytes,
        "short_summary_lines": summary_lines,
        "path_refs": path_refs,
        "failure_class": _classify_validation_failure(
            returncode, summary_lines, text, timed_out
        ),
    }


def _attach_receipt_excerpt(
    receipt: dict[str, Any], *, row: dict[str, Any] | None = None, text: str = ""
) -> None:
    """NF-2026-03209: a failed non-pytest receipt's cause lines (evidence only, never the class).

    Sandbox path: copied from the finalizer row. Direct path: read from the full
    output by the one shared reader. A green or pytest receipt stays unchanged.
    """
    if receipt.get("returncode") == 0 and not receipt.get("timed_out"):
        return
    from . import validation_failure_markers, worker_workspace

    if worker_workspace._is_pytest_validation_command([str(arg) for arg in receipt.get("argv") or ()]):
        return
    excerpt = (
        row.get("failure_excerpt")
        if row is not None
        else validation_failure_markers.cause_excerpt(text.splitlines())
    )
    if isinstance(excerpt, str) and excerpt.strip():
        receipt["failure_excerpt"] = excerpt[:MAX_VALIDATION_DIAGNOSTIC_TAIL_CHARS]


def _validation_run_dir(ctx: WorkerToolContext, repo: Any = None) -> Path:
    """The request-private directory this server may write full logs into.

    NF-2026-02004: beside the audit ledger or contract packet, else -- with a
    repository known -- under its ``.aiworkhub/temp/mcp``; the system temp is
    the NO_REPO fallback only.
    """

    from . import runtime_temp

    if ctx.audit_ledger_path is not None:
        base = ctx.audit_ledger_path.parent
    elif ctx.contract_packet_path is not None:
        base = ctx.contract_packet_path.parent
    else:
        known = runtime_temp.known_repository(repo)
        if known is not None:
            # Owner-stamped request dir, so the retention janitor reclaims
            # it once this server is gone.
            owner = str(getattr(ctx, "request_id", None) or f"mcp-{os.getpid()}")
            base = runtime_temp.request_dir(known, owner, "mcp")
            make_request_dir(base, parents=True, exist_ok=True)
            # Re-stamp a dir inherited from an earlier process with this request id.
            stamp = runtime_temp.read_owner_manifest(base)
            if stamp is None or stamp.get("pid") != os.getpid():
                runtime_temp.write_owner_manifest(base, owner, known)
        else:
            base = Path(tempfile.gettempdir())  # NO_REPO: no repository is known
    run_dir = base / "validation_runs"
    make_request_dir(run_dir, parents=True, exist_ok=True)
    return run_dir


def _validation_child_env(
    workspace: Any, resolution: Mapping[str, Any], run_dir: Path
) -> dict[str, str]:
    """The worker's own environment plus the same validation affordances the
    coordinator's ``run_validations`` sets (cache redirection and the bounded
    ``PYTEST_ADDOPTS`` literal), reusing ``worker_workspace``'s constant rather
    than restating it."""

    from . import validation_runner, worker_workspace

    env = validation_runner.validation_child_env()  # + PYTHONIOENCODING/PYTHONUTF8 pins
    # A ``<name> -m <module>`` spelling still needs PATH to find the
    # interpreter, and an adapter that REPLACES (rather than merges) this
    # server's environment can leave it unset. Fall back to the platform
    # default rather than failing a resolvable command for a missing variable.
    if not env.get("PATH"):
        env["PATH"] = os.defpath
    scratch = str(run_dir)
    env.setdefault("TMPDIR", scratch)
    env.setdefault("TMP", scratch)
    env.setdefault("TEMP", scratch)
    env["RUFF_CACHE_DIR"] = env.get("RUFF_CACHE_DIR") or scratch
    env["MYPY_CACHE_DIR"] = env.get("MYPY_CACHE_DIR") or scratch
    if resolution.get("is_pytest"):
        env["PYTEST_ADDOPTS"] = env.get(
            "PYTEST_ADDOPTS", worker_workspace._WORKER_PYTEST_ADDOPTS
        )
    components = tuple(resolution.get("pythonpath_components") or ())
    if components:
        env["PYTHONPATH"] = worker_workspace.resolve_validation_pythonpath(
            workspace, "landlock", components
        )
    # NF-2026-03208: the files that differ from the base commit.  An inherited
    # value from this server's own environment never reaches the row; a value the
    # row declares itself wins (and its overlay is applied below).
    from . import validation_changed_paths as _changed_paths

    env.pop(_changed_paths.CHANGED_PATHS_FILE_ENV, None)
    row_overlay = resolution.get("row_env_overlay")
    declared_row_env = row_overlay.get("assignments") if isinstance(row_overlay, Mapping) else None
    env |= _changed_paths.changed_paths_env(
        _changed_paths.delta_from_base(workspace),
        host_dir=run_dir,
        visible_dir=run_dir,
        name=f"changed-paths-{os.urandom(6).hex()}.txt",
        declared=declared_row_env if isinstance(declared_row_env, Mapping) else (),
    )
    # NF-2026-02767: the row's ``PATH+=`` overlay, then the registered toolchain's
    # launch env -- the coordinator lane's own helpers in its own order, read from
    # the launch-bound canonical repo, so a package-manager compiler earlier on
    # PATH cannot win here while the same row passes at finalization.
    # NF-2026-03105: ``launch_row_toolchains`` is the ONE call every coordinator
    # lane makes, on every OS: the head's own entry first, every other registered
    # entry ahead of the ambient PATH for a registered head, after it otherwise.
    # NF-2026-02847: ``workspace_registry`` reads the bytes sealed at launch; the
    # sandbox cannot open the canonical file and must not mistake that for empty.
    from .toolchain_registry import launch_row_toolchains, workspace_registry
    from .validation_row_env import apply_resolved_overlay

    overlay = resolution.get("row_env_overlay")
    env = apply_resolved_overlay(env, overlay if isinstance(overlay, Mapping) else None)
    argv = resolution.get("argv") or ()
    return launch_row_toolchains(
        str(argv[0]) if argv else "",
        env,
        applies=bool(argv),
        registry_root=workspace_registry(workspace),
    ).env


# NF-2026-03086: the worker lane's default row limit.  1800 s equalled the MCP
# client's own 1800 s idle limit, so a row that ran out was never reported in
# the first call; half of it leaves the client room to receive the timeout.
WORKER_ROW_TIMEOUT_SECONDS = 900


def validation_run(
    ctx: WorkerToolContext,
    *,
    index: Any = "all",
    force: bool = False,
    timeout_seconds: int | None = None,
    command: Any = None,
) -> dict[str, Any]:
    """Run the card's own declared validation command(s) and return a digest.

    ``index`` is an integer position in ``card.validation`` or the literal
    ``"all"``.  The worker never retypes a command, so the 51-61% of ad-hoc
    spellings measured in the audit cannot occur here.

    A server bridged to a contained worker (``ctx.contained_worker``) runs on
    the host, outside that worker's sandbox, and a validation command runs
    the worker's candidate code -- so it never executes one here.  For a
    Windows AppContainer worker whose adapter is bound (NF-2026-01120) it
    resolves the packet, selection and workspace exactly as below and hands
    the commands to ``worker_workspace.run_validations`` with that backend:
    the coordinator's own post-exit lane, which runs them in an AppContainer
    under a separate ``<adapter>_validation`` identity, so its grant cleanup
    never touches the live worker's own container grants.  That lane runs
    with a fresh HOME beside this server's private runtime directory
    (``_contained_validation_workspace``), never the packet's own HOME, which
    the bridge places inside it (NF-2026-01822).  Any other
    contained backend, an unbound adapter, or a validation HOME that would
    still expose that private runtime directory
    (``_contained_validation_blocker``) keeps the refusal, and the
    coordinator's post-exit validation stays the only run.

    On the full-snapshot lane (``index="all"``, NF-2026-02052) an explicit ``timeout_seconds``
    is ignored (``timeout_seconds_ignored``); omitted, it is ``WORKER_ROW_TIMEOUT_SECONDS``.
    ``command`` (NF-2026-03061) goes to ``_worker_command_run``: feedback that never counts.
    NF-2026-03312: a green contained run of every row hands its routed env-skip rows to
    ``worker_host_env_skip.attach``, the host stage while this worker still runs.
    """

    if command is not None:
        return _worker_command_run(
            ctx, command=command, index=index, timeout_seconds=timeout_seconds
        )
    timeout_override = timeout_seconds is not None
    if timeout_seconds is None:
        timeout_seconds = WORKER_ROW_TIMEOUT_SECONDS
    contained = bool(ctx.contained_worker)
    if contained:
        from . import worker_workspace

        if ctx.contained_worker != worker_workspace.WINDOWS_APPCONTAINER_BACKEND:
            return _contained_validation_refusal(
                ctx, "no in-sandbox validation lane exists for this backend"
            )
        if not ctx.contained_worker_adapter:
            return _contained_validation_refusal(
                ctx, "no adapter id is bound, so the worker's own container is unknown"
            )
    packet = _contract_packet(ctx)
    commands = [str(v) for v in (packet.get("validation") or [])]
    if not commands:
        return {
            "ok": True,
            "tool": "validation_run",
            "reason": "card_declares_no_validation",
            "commands": [],
            "results": [],
        }
    if isinstance(index, bool):
        raise WorkerToolError("validation_index_invalid")
    if isinstance(index, str) and index.strip().lower() == "all":
        selected = list(range(len(commands)))
    else:
        try:
            position = int(index)
        except (TypeError, ValueError) as exc:
            raise WorkerToolError("validation_index_invalid") from exc
        if not 0 <= position < len(commands):
            raise WorkerToolError(
                f"validation_index_out_of_range:0..{len(commands) - 1}"
            )
        selected = [position]

    workspace = _packet_workspace(ctx, packet)
    candidate_digest = _candidate_bytes_digest(
        Path(workspace.path), workspace.allowed_writes
    )
    run_dir = _validation_run_dir(ctx, getattr(workspace, "repo", None))
    results: list[dict[str, Any]]
    if contained:
        with _contained_validation_workspace(ctx, workspace) as lane_workspace:
            blocker = _contained_validation_blocker(ctx, lane_workspace)
            if blocker:
                return _contained_validation_refusal(ctx, blocker)
            results = _run_contained_validations(
                ctx,
                workspace=lane_workspace,
                commands=commands,
                selected=selected,
                candidate_digest=candidate_digest,
                run_dir=run_dir,
                force=bool(force),
                timeout_seconds=timeout_seconds,
            )
    else:
        # NF-2026-02052: an "all" run goes to the coordinator's combined
        # canonical-plus-candidate snapshot and seals a reuse record; a sparse
        # worktree run is never reusable and runs only when that lane cannot.
        full: dict[str, Any] = {"ok": False, "reason": "partial_selection"}
        if set(selected) == set(range(len(commands))):
            from . import worker_validation_reuse

            full = worker_validation_reuse.run_for_worker_context(
                ctx, commands, candidate_digest, force=bool(force)
            )
        results = list(full["results"]) if full.get("ok") else [
            _run_one_validation(
                ctx,
                workspace=workspace,
                command=commands[position],
                index=position,
                candidate_digest=candidate_digest,
                run_dir=run_dir,
                force=bool(force),
                timeout_seconds=timeout_seconds,
            )
            for position in selected
        ]
    result: dict[str, Any] = {
        "ok": True,
        "tool": "validation_run",
        "schema_id": "aiworkhub.worker_validation_run.v1",
        "declared_command_count": len(commands),
        "candidate_bytes_sha256": candidate_digest,
        "advisory_only": True,
        "acceptance_evidence": "coordinator_post_exit_run_validations",
        "results": results,
    }
    if not contained:
        result["validation_lane"] = (
            "combined_full_snapshot" if full.get("ok") else "sparse_worktree"
        )
        if full.get("ok") and timeout_override:
            result["timeout_seconds_ignored"] = True
        result["full_snapshot_reason"] = str(full.get("reason") or "")
    # NF-2026-02652: a snapshot run that refused the candidate (red or unrunnable
    # neighbour tests, a failed batch) is not green, whatever the declared rows say.
    refusal = full.get("snapshot_refusal") if not contained and full.get("ok") else None
    if refusal:
        result["snapshot_refusal"] = dict(refusal)
    green = not refusal and all(row.get("returncode") == 0 for row in results)
    result["all_passed"] = green
    if contained and green and set(selected) == set(range(len(commands))):
        from .worker_host_env_skip import attach  # NF-2026-03312
        green = attach(ctx, result, workspace, candidate_digest)
    if green and set(selected) == set(range(len(commands))):
        attached = _auto_attach_exit_preflight(ctx)
        if attached is not None:
            result["exit_preflight"] = attached
    return result


WORKER_COMMAND_REFUSED = "worker_command_refused"


def _worker_command_refusal(code: str, detail: str) -> dict[str, Any]:
    """A refused worker ``command`` (NF-2026-03061): one stable reason plus why."""

    return {
        "ok": False,
        "tool": "validation_run",
        "reason": WORKER_COMMAND_REFUSED,
        "refusal_code": code,
        "detail": detail,
        "advisory_only": True,
        "evidence": False,
    }


def _routes_to_host_git(head: str) -> bool:
    """``run_validations``' host-git predicate, read with both separators.

    Its AppContainer branch runs a head whose ``Path(...).stem.lower()`` is
    ``git`` on the host (NF-40).  The Windows path flavour reads ``/`` and
    ``\\`` alike, so this is that predicate or a superset of it on every OS.
    """

    from pathlib import PureWindowsPath

    return PureWindowsPath(head).stem.lower() == "git"


def _worker_command_route(workspace: Any, command: str) -> tuple[str, str]:
    """``("", "")`` when ``run_validations`` routes ``command`` into the container.

    An ALLOW decision from the AppContainer lane's own predicates in its own
    order (NF-2026-03061): ``recipe:`` and ``lane:`` rows are executed
    elsewhere, the argv comes from the lane's shell-free parser, and the head
    must be one the AppContainer interpreter resolver or the trusted
    executable resolver vouched for and not the host-side git.  Anything else
    -- an absolute or unresolved head, or a host-side form a later lane adds --
    stays refused.  Returns ``(refusal_code, detail)``.
    """

    from . import recipe_runner, worker_workspace as ww
    from .build_lane import LANE_PREFIX

    if not command.strip():
        return "command_empty", "command is empty"
    if recipe_runner.is_recipe_ref(command):
        return "recipe_row", "a recipe: row resolves from the canonical store, not in this lane"
    if command.startswith(LANE_PREFIX):
        return "lane_row", "a lane: row runs in a host build-lane container, not this one"
    host_git = "git runs on the host outside the container (HOST_READONLY_GIT_BOUNDARY)"
    try:
        tokens = list(ww._parse_validation_command_with_env(command)[0])
        declared = str(tokens[0]) if tokens else ""
        if _routes_to_host_git(declared):
            return "host_git", host_git
        tokens, interpreter = ww._normalize_validation_interpreter_argv(
            workspace, tokens, workspace_local=False
        )
        if ww._is_pytest_validation_command(tokens):
            tokens = ww._normalize_pytest_validation_argv(tokens)
        tokens, roots, module_authority = (
            ww._normalize_trusted_validation_executable_argv_with_authority(
                tokens, workspace.repo
            )
        )
    except (ww.WorkspaceError, OSError, ValueError) as exc:
        return "command_unresolved", (str(exc) or type(exc).__name__)[:300]
    if not tokens or not declared:
        return "command_empty", "command has no executable head"
    head = str(tokens[0])
    if _routes_to_host_git(head):
        return "host_git", host_git
    vouched = (
        interpreter is not None or bool(roots) or module_authority is not None
        or head != declared
    )
    if not vouched:
        return "untrusted_head", f"{declared[:120]} is not a trusted validation head"
    return "", ""


def _worker_command_run(
    ctx: WorkerToolContext,
    *,
    command: Any,
    index: Any,
    timeout_seconds: int | None,
) -> dict[str, Any]:
    """Run ONE worker-supplied argv line in the contained lane (NF-2026-03061).

    Only a Windows AppContainer worker with a bound adapter gets this: it has no
    shell, so one build target or one test would otherwise cost every declared
    row.  The line goes through exactly the declared-row lane
    (``_contained_validation_workspace``, ``_contained_validation_blocker``,
    ``_run_contained_validations`` -> ``run_validations``) with
    ``feedback_only``: no memo read or write, no reuse record, no exit
    preflight, and the reply says ``evidence: false``.
    """

    from . import worker_workspace

    use_shell = "run the command with your own shell there"
    if not ctx.contained_worker:
        return _worker_command_refusal(
            "not_contained", f"this server is not bridged to an AppContainer worker; {use_shell}"
        )
    if ctx.contained_worker != worker_workspace.WINDOWS_APPCONTAINER_BACKEND:
        return _worker_command_refusal(
            "backend_has_shell",
            f"a {ctx.contained_worker} worker runs commands itself; {use_shell}",
        )
    if not ctx.contained_worker_adapter:
        return _worker_command_refusal(
            "adapter_unbound", "no adapter id is bound, so the worker's own container is unknown"
        )
    if not (isinstance(index, str) and index.strip().lower() == "all"):
        return _worker_command_refusal(
            "command_with_index", "pass either command or index, never both"
        )
    if not isinstance(command, str):
        return _worker_command_refusal("command_invalid", "command must be one string")
    packet = _contract_packet(ctx)
    if packet.get("read_only"):
        return _worker_command_refusal("read_only_card", "a read-only card executes nothing")
    workspace = _packet_workspace(ctx, packet)
    code, detail = _worker_command_route(workspace, command)
    if code:
        return _worker_command_refusal(code, detail)
    declared = [str(v) for v in (packet.get("validation") or [])]
    candidate_digest = _candidate_bytes_digest(
        Path(workspace.path), workspace.allowed_writes
    )
    run_dir = _validation_run_dir(ctx, getattr(workspace, "repo", None))
    with _contained_validation_workspace(ctx, workspace) as lane_workspace:
        blocker = _contained_validation_blocker(ctx, lane_workspace)
        if blocker:
            return _worker_command_refusal("validation_home_blocked", blocker)
        [row] = _run_contained_validations(
            ctx,
            workspace=lane_workspace,
            commands=[command],
            selected=[0],
            candidate_digest=candidate_digest,
            run_dir=run_dir,
            force=True,
            timeout_seconds=(
                WORKER_ROW_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
            ),
            feedback_only=True,
        )
    row["index"] = None
    matches = [position for position, text in enumerate(declared) if text == command]
    return {
        "ok": True,
        "tool": "validation_run",
        "schema_id": "aiworkhub.worker_validation_run.v1",
        "mode": "worker_command",
        "command": command,
        "declared_command_count": len(declared),
        "matches_declared_row": matches,
        "candidate_bytes_sha256": candidate_digest,
        "advisory_only": True,
        "evidence": False,
        "evidence_note": (
            "worker feedback only: never a declared row's result, never memoized, "
            "never exit_preflight or validation evidence"
            + (" even though it equals a declared row" if matches else "")
            + "; full_output_path and full_output_sha256 locate the log, which "
            "validation_output_page does not serve"
        ),
        "acceptance_evidence": "coordinator_post_exit_run_validations",
        "passed": row.get("returncode") == 0,
        "results": [row],
    }


def _run_one_validation(
    ctx: WorkerToolContext,
    *,
    workspace: Any,
    command: str,
    index: int,
    candidate_digest: str,
    run_dir: Path,
    force: bool,
    timeout_seconds: int,
) -> dict[str, Any]:
    from . import worker_workspace
    from .toolchain_registry import workspace_registry

    command_sha256 = hashlib.sha256(command.encode("utf-8")).hexdigest()
    registry_source = workspace_registry(workspace)
    memo_key = _validation_memo_key(ctx, command_sha256, candidate_digest, registry_source)
    if not force:
        cached = _cached_validation_receipt(ctx, memo_key, index)
        if cached is not None:
            return cached

    try:
        resolution = worker_workspace.resolve_worker_validation_argv(
            workspace, command
        )
        # NF-2026-02767: a registry/toolchain env refusal is named, never "no toolchain".
        env = _validation_child_env(workspace, resolution, run_dir)
    except worker_workspace.WorkspaceError as exc:
        _append_audit(
            ctx,
            tool="validation_command",
            ok=False,
            cache_hit=False,
            hit_count=0,
            bytes_returned=0,
            violation=str(exc)[:160],
            authority_source="worker_advisory",
            authority_state="validation_unresolved",
        )
        refusal: dict[str, Any] = {
            "index": index,
            "command": command,
            "command_sha256": command_sha256,
            "resolved": False,
            "reason": str(exc)[:300],
            "returncode": None,
            "failure_class": "tool_unavailable",
            "unchanged_since_last_run": False,
            # NF-2026-02554: the exact refusal code and which registry decided.
            **_validation_registry_receipt(workspace, str(exc)),
        }
        refused_head = _refused_validation_executable_name(str(exc))
        if refused_head:
            # NF-2026-02164: the same typed reason and toolchains.json remedy
            # the AppContainer lane returns, on every non-AppContainer lane.
            refusal["spawn_diagnosis"] = _validation_spawn_diagnosis(
                refused_head, str(exc), registry_root=registry_source
            )
        return refusal

    cwd = Path(workspace.path)
    cd_relative = resolution.get("cd_relative")
    if cd_relative:
        cwd = cwd / Path(*PurePosixPath(str(cd_relative)).parts)
    output_path = run_dir / f"validation_{index}_{command_sha256[:16]}.log"
    started = time.monotonic()
    timed_out = False
    try:
        with open(output_path, "wb") as handle:
            completed = subprocess.run(  # noqa: S603 -- card-declared argv only
                list(resolution["argv"]),
                cwd=str(cwd),
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                shell=False,
                timeout=max(1, int(timeout_seconds)),
                check=False,
            )
        returncode = int(completed.returncode)
    except subprocess.TimeoutExpired:
        timed_out = True
        returncode = 124
    except OSError as exc:
        argv = [str(token) for token in resolution["argv"]]
        head = (resolution.get("declared_argv") or argv or [""])[0]
        diagnosis = _validation_spawn_diagnosis(
            str(head), str(exc), registry_root=registry_source
        )
        _append_audit(
            ctx,
            tool="validation_command",
            ok=False,
            cache_hit=False,
            hit_count=0,
            bytes_returned=0,
            violation=f"{diagnosis['reason']}:{exc}"[:160],
            authority_source="worker_advisory",
            authority_state="validation_spawn_failed",
        )
        return {
            "index": index,
            "command": command,
            "command_sha256": command_sha256,
            "resolved": True,
            "argv": argv,
            "returncode": None,
            "failure_class": "tool_unavailable",
            "reason": str(exc)[:300],
            "spawn_diagnosis": diagnosis,
            "unchanged_since_last_run": False,
        }
    duration = round(time.monotonic() - started, 3)

    try:
        raw = output_path.read_bytes()
    except OSError:
        raw = b""
    text = raw.decode("utf-8", errors="replace")
    digest = _validation_digest(
        text=text,
        returncode=returncode,
        timed_out=timed_out,
        total_bytes=len(raw),
    )
    receipt = {
        "index": index,
        "command": command,
        "command_sha256": command_sha256,
        "resolved": True,
        "argv": [str(token) for token in resolution["argv"]],
        "declared_head": resolution.get("declared_head", ""),
        "returncode": returncode,
        "duration_seconds": duration,
        "timed_out": timed_out,
        "candidate_bytes_sha256": candidate_digest,
        "full_output_path": str(output_path),
        "full_output_sha256": hashlib.sha256(raw).hexdigest(),
        "unchanged_since_last_run": False,
        **digest,
    }
    _attach_receipt_excerpt(receipt, text=text)  # NF-2026-03209
    _remember_validation_receipt(memo_key, receipt)
    # Recorded with a purely advisory authority so it can never be counted as a
    # satisfying canonical call: ``verify_audit_ledger`` only counts an entry
    # whose authority_source is "canonical" (or one of the two named
    # semantic-edit/review-packet authorities), so acceptance never reads this.
    _append_audit(
        ctx,
        tool="validation_command",
        ok=returncode == 0,
        cache_hit=False,
        hit_count=1,
        bytes_returned=len(raw),
        authority_source="worker_advisory",
        authority_state="validation_executed",
    )
    return receipt


def _contained_validation_refusal(ctx: WorkerToolContext, why: str) -> dict[str, Any]:
    """The refusal a server bridged to a contained worker returns, naming why."""

    return {
        "ok": False,
        "tool": "validation_run",
        "reason": "validation_run_unavailable_outside_the_worker_sandbox",
        "detail": (
            f"this server runs outside the worker's {ctx.contained_worker} sandbox "
            f"and never executes candidate code itself; {why}; the coordinator "
            "runs the card's validation inside the sandbox after you exit"
        ),
        "advisory_only": True,
    }


def _contained_validation_blocker(ctx: WorkerToolContext, workspace: Any) -> str:
    """Why the contained validation lane cannot run a command now, or ``""``.

    ``run_validations``' AppContainer lane grants its HOME to the validation
    container, and that grant reaches each protected directory beneath HOME
    -- it withholds none -- so a HOME at or above this server's private
    runtime directory would hand the audit key and ledger to candidate code.
    """

    home = Path(workspace.home).resolve()
    for secret in (ctx.audit_hmac_key_path, ctx.audit_ledger_path):
        private = None if secret is None else secret.resolve().parent
        if private is not None and (private == home or home in private.parents):
            return (
                f"the validation HOME {home} would grant candidate code this "
                f"server's private runtime directory {private}"
            )
    return ""


@contextmanager
def _contained_validation_workspace(ctx: WorkerToolContext, workspace: Any):
    """``workspace`` re-homed to a fresh validation HOME for one contained run.

    The bridge binds the contract packet into this server's private runtime
    directory, so the packet's own HOME is that directory and the blocker
    above refuses it (NF-2026-01822).  The lane gets a new empty directory
    beside the private one instead -- in the request HOME holding it, never
    inside it -- and the directory is removed again on exit.
    """

    private = ctx.audit_ledger_path or ctx.audit_hmac_key_path
    base = Path(workspace.home) if private is None else private.resolve().parent.parent
    home = Path(tempfile.mkdtemp(prefix="vh", dir=base)).resolve()
    try:
        yield replace(workspace, home=home)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _run_contained_validations(
    ctx: WorkerToolContext,
    *,
    workspace: Any,
    commands: Sequence[str],
    selected: Sequence[int],
    candidate_digest: str,
    run_dir: Path,
    force: bool,
    timeout_seconds: int,
    feedback_only: bool = False,
) -> list[dict[str, Any]]:
    """Run the selected commands in an AppContainer, never on the host.

    Every command the memo cannot answer goes to ONE
    ``worker_workspace.run_validations`` call on the backend the coordinator's
    post-exit validation uses, so no candidate command ever runs in this
    process's security context.  A failing batch still carries its rows
    (``ValidationRunError``); any other ``WorkspaceError`` or ``OSError``
    becomes a ``tool_unavailable`` row per command, never a traceback.
    ``feedback_only`` (a worker ``command``, NF-2026-03061) neither reads nor
    writes the memo, so it can never answer or replace a declared row.
    """

    from . import worker_workspace

    receipts: dict[int, dict[str, Any]] = {}
    pending: list[tuple[int, str, _ValidationMemoKey]] = []
    for position in selected:
        command_sha256 = hashlib.sha256(commands[position].encode("utf-8")).hexdigest()
        memo_key = _validation_memo_key(
            ctx, command_sha256, candidate_digest, getattr(workspace, "repo", None)
        )
        reuse = not (force or feedback_only)
        cached = _cached_validation_receipt(ctx, memo_key, position) if reuse else None
        if cached is None:
            pending.append((position, command_sha256, memo_key))
        else:
            receipts[position] = cached
    rows: list[dict[str, Any]] = []
    failure = "run_validations_returned_no_row"
    if pending:
        # The "_validation" suffix gives this run its OWN AppContainer SID (the
        # SID derives from the adapter id's worker kind and the repo id).  The
        # lane grants request_root and HOME to whichever SID it launches and on
        # exit revokes every explicit ACE of that SID; under the worker's own
        # SID that cleanup would strip the live worker's worktree and HOME grants.
        try:
            rows = worker_workspace.run_validations(
                workspace,
                [commands[position] for position, _sha, _key in pending],
                timeout_seconds=max(1, int(timeout_seconds)),
                backend=worker_workspace.WINDOWS_APPCONTAINER_BACKEND,
                adapter_id=f"{ctx.contained_worker_adapter}_validation",
            )
        except worker_workspace.ValidationRunError as exc:
            rows = exc.results
        except (worker_workspace.WorkspaceError, OSError) as exc:
            failure = str(exc) or type(exc).__name__
    for offset, (position, command_sha256, memo_key) in enumerate(pending):
        receipts[position] = _contained_validation_receipt(
            ctx,
            index=position,
            command=commands[position],
            command_sha256=command_sha256,
            memo_key=memo_key,
            row=rows[offset] if offset < len(rows) else None,
            failure=failure,
            run_dir=run_dir,
            feedback_only=feedback_only,
        )
    return [receipts[position] for position in selected]


def _refused_validation_executable_name(message: str) -> str:
    """The head named by a head-resolution refusal, else ``""`` (NF-2026-02164).

    The prefixes are ``toolchain_registry``'s single definition; a
    ``not_executable`` refusal names the resolved path, which the diagnosis
    accepts as an absolute head.
    """
    from .toolchain_registry import VALIDATION_EXECUTABLE_REFUSAL_PREFIXES

    for prefix in VALIDATION_EXECUTABLE_REFUSAL_PREFIXES:
        if message.startswith(prefix):
            return message[len(prefix):].strip()
    return ""


def _validation_spawn_diagnosis(
    declared_head: str, launch_message: str, registry_root: Any = None
) -> dict[str, Any]:
    """Typed reason and remedy for one failed validation launch (NF-2026-01936).

    ``registry_root`` is the launch-bound registry the resolution read
    (``toolchain_registry.workspace_registry``, NF-2026-02554/02847), so the
    diagnosis never re-reads a different registry.
    """
    from .validation_spawn_diagnosis import diagnose_validation_spawn_failure

    return diagnose_validation_spawn_failure(
        declared_head,
        launch_message,
        path=os.environ.get("PATH", ""),
        pathext=os.environ.get("PATHEXT", ""),
        registry_root=registry_root,
    )


def _validation_registry_receipt(workspace: Any, message: str) -> dict[str, Any]:
    """Exact refusal code plus the registry consulted for it (NF-2026-02554)."""
    from .toolchain_registry import (
        registry_consulted,
        validation_executable_refusal_code,
        workspace_registry,
    )

    return {
        "refusal_code": validation_executable_refusal_code(message),
        "toolchain_registry": registry_consulted(workspace_registry(workspace)),
    }


def _contained_validation_receipt(
    ctx: WorkerToolContext,
    *,
    index: int,
    command: str,
    command_sha256: str,
    memo_key: _ValidationMemoKey,
    row: Mapping[str, Any] | None,
    failure: str,
    run_dir: Path,
    feedback_only: bool = False,
) -> dict[str, Any]:
    """Reduce one ``run_validations`` row to ``_run_one_validation``'s receipt.

    That lane keeps only a bounded head and tail of each stream, so the digest
    -- and the log ``validation_output_page`` serves -- are its stream tails.
    ``feedback_only`` (a worker ``command``, NF-2026-03061) keeps the shape but
    writes no memo entry, so no declared row or page lookup ever reads it.
    """

    timed_out = bool(row is not None and row.get("timed_out"))
    if row is None or (row.get("returncode") is None and not timed_out):
        from .worker_host_env_skip import withheld_fields  # NF-2026-03338
        withheld = withheld_fields(row)  # an env-skip row ran: no spawn diagnosis
        reason = str((row or {}).get("launch_error_message") or failure)
        diagnosis: dict[str, Any] | None = None
        violation = reason
        if row is not None and not withheld:
            head = (row.get("declared_argv") or row.get("argv") or [""])[0]
            diagnosis = _validation_spawn_diagnosis(str(head), reason)
            violation = f"{diagnosis['reason']}:{reason}"
        _append_audit(
            ctx,
            tool="validation_command",
            ok=False,
            cache_hit=False,
            hit_count=0, bytes_returned=0,
            violation=violation[:160],
            authority_source="worker_advisory",
            authority_state="validation_unresolved" if row is None else "validation_spawn_failed",
        )
        failed: dict[str, Any] = {
            "index": index,
            "command": command,
            "command_sha256": command_sha256,
            "resolved": row is not None,
            "returncode": None,
            "failure_class": "tool_unavailable",
            "reason": reason[:300],
            "unchanged_since_last_run": False,
            **withheld,
        }
        return {**failed, "spawn_diagnosis": diagnosis} if diagnosis is not None else failed
    stdout = str(row.get("stdout_tail") or "")
    stderr = str(row.get("stderr_tail") or "")
    text = stdout + ("\n" if stdout and stderr and not stdout.endswith("\n") else "") + stderr
    raw = text.encode("utf-8")
    log_name = (
        f"worker_command_{command_sha256[:16]}.log"
        if feedback_only
        else f"validation_{index}_{command_sha256[:16]}.log"
    )
    output_path = run_dir / log_name
    try:
        output_path.write_bytes(raw)
    except OSError:
        pass
    returncode = 124 if timed_out else int(row["returncode"])
    receipt = {
        "index": index,
        "command": command,
        "command_sha256": command_sha256,
        "resolved": True,
        "argv": [str(token) for token in row.get("executed_argv") or row.get("argv") or ()],
        "declared_head": str((row.get("declared_argv") or [""])[0]),
        "returncode": returncode,
        "duration_seconds": row.get("duration_seconds"),
        "timed_out": timed_out,
        "sandbox_backend": row.get("sandbox_backend"),
        "candidate_bytes_sha256": memo_key[2],
        "full_output_path": str(output_path),
        "full_output_sha256": hashlib.sha256(raw).hexdigest(),
        "unchanged_since_last_run": False,
        **_validation_digest(
            text=text, returncode=returncode, timed_out=timed_out, total_bytes=len(raw)
        ),
    }
    _attach_receipt_excerpt(receipt, row=row)  # NF-2026-03209
    from .worker_host_env_skip import routed_fields  # NF-2026-03312: a cached row still routes
    receipt.update(routed_fields(row))
    if not feedback_only:  # NF-2026-03061: a worker command never enters a row memo
        _remember_validation_receipt(memo_key, receipt)
    _append_audit(
        ctx,
        tool="validation_command",
        ok=returncode == 0,
        cache_hit=False,
        hit_count=1,
        bytes_returned=len(raw),
        authority_source="worker_advisory",
        authority_state="worker_command_executed" if feedback_only else "validation_executed",
    )
    return receipt


def validation_output_page(
    ctx: WorkerToolContext,
    *,
    full_output_sha256: str,
    offset: int = 0,
    limit: int = MAX_VALIDATION_OUTPUT_PAGE_BYTES,
) -> dict[str, Any]:
    """Serve a bounded page of an already-produced validation log by digest."""

    if not _VALIDATION_SHA256_HEX_RE.fullmatch(str(full_output_sha256 or "")):
        raise WorkerToolError("validation_output_sha256_invalid")
    with _VALIDATION_MEMO_LOCK:
        rows = [
            row
            for row in _VALIDATION_MEMO.values()
            if row.get("full_output_sha256") == full_output_sha256
        ]
    if not rows:
        raise WorkerToolError("validation_output_unknown_sha256")
    path = Path(str(rows[0]["full_output_path"]))
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise WorkerToolError("validation_output_unreadable") from exc
    if hashlib.sha256(raw).hexdigest() != full_output_sha256:
        raise WorkerToolError("validation_output_digest_mismatch")
    start = max(0, int(offset))
    size = max(1, min(int(limit), MAX_VALIDATION_OUTPUT_PAGE_BYTES))
    chunk = raw[start:start + size]
    return {
        "ok": True,
        "tool": "validation_output_page",
        "full_output_sha256": full_output_sha256,
        "offset": start,
        "returned_bytes": len(chunk),
        "total_bytes": len(raw),
        "eof": start + len(chunk) >= len(raw),
        "text": chunk.decode("utf-8", errors="replace"),
    }


# --- exit preflight --------------------------------------------------------

# The class the accept gate already uses for a module over its line limit.
MODULE_SIZE_FAILURE_CLASS = "module_size_ratchet_exceeded"
# The exact contract classes measured in the 2026-09-08 audit.  Every one of
# them is recomputable before exit; naming them here keeps the diagnostic the
# worker reads and the failure the finalizer emits in the same vocabulary.
EXIT_PREFLIGHT_FAILURE_CLASSES: tuple[str, ...] = (
    "required_output_unchanged",
    "required_output_mismatch",
    "required_output_zero_bytes",
    "required_output_not_allowed",
    "residual_contract_file_unchanged",
    "validation_required_aiworkhub_mcp_call_missing",
    MODULE_SIZE_FAILURE_CLASS,
    # Same vocabulary as ``exit_preflight_lint.LINT_FAILURE_CLASSES``; a test
    # pins the two together (that module is imported lazily, see exit_preflight).
    "lint_ruff",
    "lint_diff_check", "lint_declared_check",
    "os_dependency_boundary",
)
_GATEABLE_MCP_TOOLS: tuple[str, ...] = (
    "source_graph", "session_current_state", "ai_memory", "kb",
)
# Tool lists the coordinator seals into the packet at launch, using the post-exit gate's helpers.
PACKET_REQUIRED_MCP_TOOLS_KEY = "required_live_mcp_tools"
PACKET_COORDINATOR_SATISFIED_KEY = "coordinator_satisfied_tools"
# {src/aiworkhub path: line limit} sealed at launch for the card's existing modules (bounded).
PACKET_MODULE_LIMITS_KEY = "module_line_limits"
MAX_SEALED_MODULE_LIMITS = 64
# {module path: new-module path granted to the card for it} (NF-2026-02683), same bound.
PACKET_MODULE_DESTINATIONS_KEY = "module_destinations"


def _packet_tool_set(packet: Any, key: str) -> frozenset[str] | None:
    """One packet tool list, or ``None`` when absent or not a list of strings."""

    value = packet.get(key) if isinstance(packet, dict) else None
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        return None
    return frozenset(t for t in value if t in _GATEABLE_MCP_TOOLS)


def _required_output_findings(
    workspace: Any, packet: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the finalizer's own ``validate_required_outputs`` read-only."""

    from . import worker_workspace

    findings: list[dict[str, Any]] = []
    required = [str(v) for v in (packet.get("required_outputs") or [])]
    if not required:
        return findings, {"checked": False, "reason": "card_declares_no_required_outputs"}
    try:
        records = worker_workspace.validate_required_outputs(
            workspace,
            required,
            allow_empty=tuple(packet.get("allow_empty_required_outputs") or []),
            allow_unchanged=tuple(packet.get("allow_unchanged_required_outputs") or []),
        )
    except worker_workspace.WorkspaceError as exc:
        message = str(exc)
        diagnostics: dict[str, Any] = {}
        if message.startswith("required_output_mismatch:"):
            try:
                diagnostics = json.loads(message.split(":", 1)[1])
            except (ValueError, IndexError):
                diagnostics = {}
        for path in diagnostics.get("missing_required_artifacts") or []:
            findings.append({
                "failure_class": "required_output_mismatch",
                "path": str(path),
                "action": (
                    f"{path} is a mandatory output and does not exist in the "
                    "worktree; create it before you stop"
                ),
            })
        for path in diagnostics.get("unchanged_mandatory_outputs") or []:
            findings.append({
                "failure_class": "required_output_unchanged",
                "path": str(path),
                "action": (
                    f"{path} is a mandatory output and is byte-identical to "
                    "baseline; allow_unchanged was not granted"
                ),
            })
        for violation in diagnostics.get("scope_violations") or []:
            reason = str((violation or {}).get("reason") or "")
            path = str((violation or {}).get("path") or "")
            failure_class = (
                "required_output_zero_bytes"
                if "zero_bytes" in reason
                else "required_output_not_allowed"
                if "not_allowed" in reason
                else "required_output_mismatch"
            )
            findings.append({
                "failure_class": failure_class,
                "path": path,
                "action": (
                    f"{path} fails the required-output scope check ({reason}); "
                    "the finalizer refuses it in this state"
                ),
            })
        if not findings:
            findings.append({
                "failure_class": "required_output_mismatch",
                "path": "",
                "action": message[:300],
            })
        return findings, {"checked": True, "raised": message[:200]}
    return findings, {
        "checked": True,
        "raised": "",
        "records": [
            {"path": row.get("path"), "bytes": row.get("bytes")} for row in records
        ],
    }


def _residual_findings(
    workspace: Any, packet: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from . import worker_workspace

    manifest = [
        row for row in (packet.get("residual_contract_manifest") or [])
        if isinstance(row, dict)
    ]
    if not manifest:
        return [], {"checked": False, "reason": "no_residual_contract"}
    findings: list[dict[str, Any]] = []
    try:
        rows = worker_workspace.validate_residual_contract(workspace, manifest)
    except worker_workspace.WorkspaceError as exc:
        return (
            [{
                "failure_class": "residual_contract_file_unchanged",
                "path": "",
                "action": str(exc)[:300],
            }],
            {"checked": True, "raised": str(exc)[:200]},
        )
    for row in rows:
        if row.get("scope") == "whole_file" and row.get("changed") is False:
            path = str(row.get("path") or "")
            findings.append({
                "failure_class": "residual_contract_file_unchanged",
                "path": path,
                "action": (
                    f"{path} is a residual contract file inherited from the "
                    "predecessor and is still byte-identical to it; this "
                    "rework must change it"
                ),
            })
    return findings, {"checked": True, "raised": ""}


def _mcp_gate_findings(
    ctx: WorkerToolContext, packet: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Report which gateable MCP tools have NO authenticated live call yet.

    This never says a gate is satisfied.  Whether a tool is actually REQUIRED is
    the coordinator's decision (``process_launcher._worker_mcp_live_call_gate``
    reads the request's ``project_context`` contract, which the worker does not
    hold), so this reports the one fact the ledger can prove -- that no
    authenticated successful call exists -- and names the terminal class that
    fact produces when the coordinator did require it.  172 attempts died on
    exactly this, 165 of them with every declared validation row already green.

    With the packet's launch lists, only a required tool no launch fact satisfies is reported.
    """

    if ctx.audit_ledger_path is None or ctx.audit_hmac_key_path is None:
        return (
            [],
            {"checked": False, "reason": "worker_mcp_runtime_not_provisioned"},
        )
    verification = verify_audit_ledger(
        ctx.audit_ledger_path,
        ctx.audit_hmac_key_path,
        task_id=ctx.task_id,
        runner=ctx.runner,
        topic=ctx.topic,
        request_id=ctx.request_id,
    )
    successful = verification.get("successful_call_count_by_tool") or {}
    live_source_graph = int(verification.get("live_source_graph_calls") or 0)
    required = _packet_tool_set(packet, PACKET_REQUIRED_MCP_TOOLS_KEY)
    satisfied = _packet_tool_set(packet, PACKET_COORDINATOR_SATISFIED_KEY)
    # The gate grants its prompt-binding credit only on a verified ledger, and only
    # against a sealed required list: a satisfied list alone never narrows findings.
    credited = (
        satisfied
        if required is not None and satisfied and verification.get("ok") is True
        else frozenset()
    )
    # Never more lenient than the gate's source_graph_orientation_voided (not importable here).
    failed_counts = verification.get("failed_call_count_by_tool")
    if isinstance(failed_counts, dict):
        failed_source_graph = failed_counts.get("source_graph")
        failure_recorded = failed_source_graph is not None and (
            type(failed_source_graph) is not int or failed_source_graph != 0
        )
    else:
        failure_recorded = failed_counts is not None
    source_graph_failed = failure_recorded and int(successful.get("source_graph") or 0) == 0
    findings: list[dict[str, Any]] = []
    for tool in _GATEABLE_MCP_TOOLS:
        if tool == "source_graph":
            if live_source_graph > 0:
                continue
        elif int(successful.get(tool) or 0) > 0:
            continue
        if required is not None and tool not in required:
            continue
        if tool in credited and not (tool == "source_graph" and source_graph_failed):
            continue
        findings.append({
            "failure_class": "validation_required_aiworkhub_mcp_call_missing",
            "path": "",
            "tool": tool,
            "action": (
                f"no authenticated live aiworkhub_worker_{tool} call is recorded "
                "for this request; if the coordinator's project_context required "
                "it, the finalizer refuses this attempt with "
                "validation_required_aiworkhub_mcp_call_missing even when every "
                "validation row is green"
            ),
        })
    packet_detail: dict[str, list[str]] = {}
    if required is not None or satisfied is not None:
        packet_detail = {
            PACKET_REQUIRED_MCP_TOOLS_KEY: sorted(required or ()),
            PACKET_COORDINATOR_SATISFIED_KEY: sorted(satisfied or ()),
        }
    return findings, {
        "checked": True,
        "ledger_ok": bool(verification.get("ok")),
        "ledger_reason": str(verification.get("reason") or "")[:200],
        "live_source_graph_calls": live_source_graph,
        "successful_call_count_by_tool": {
            str(k): int(v or 0) for k, v in dict(successful).items()
        },
        **packet_detail,
    }


def _module_limit_findings(
    ctx: WorkerToolContext, packet: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Report a sealed module whose worktree file is over its sealed line limit.

    The coordinator seals ``{path: limit}`` at launch.  This only compares those
    numbers with ``read_text().splitlines()`` of the worktree file, the count the
    size tests apply; it reads no test and imports no launcher module.  An absent
    or malformed key judges nothing and says why.
    """

    sealed = packet.get(PACKET_MODULE_LIMITS_KEY)
    destinations = packet.get(PACKET_MODULE_DESTINATIONS_KEY)  # NF-2026-02683
    if sealed is None:
        return [], {"checked": False, "reason": "no_module_limits_sealed"}
    if (
        not isinstance(sealed, dict)
        or len(sealed) > MAX_SEALED_MODULE_LIMITS
        or not all(
            isinstance(path, str) and type(limit) is int and limit > 0
            for path, limit in sealed.items()
        )
    ):
        return [], {"checked": False, "reason": "module_limits_malformed"}
    findings: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for path, limit in sorted(sealed.items()):
        try:
            target = (ctx.repo / path).resolve()
            target.relative_to(ctx.repo.resolve())  # ValueError: outside, also by symlink
            lines = len(target.read_text(encoding="utf-8").splitlines())
        except FileNotFoundError:
            continue  # a module the worker removed has no lines to count
        except (OSError, UnicodeDecodeError, ValueError):
            unreadable.append(path)
            continue
        if lines <= limit:
            continue
        granted = destinations.get(path) if isinstance(destinations, dict) else None
        destination = (
            f"{granted} (granted for this card)"
            if isinstance(granted, str) and granted
            else "a module named in allowed_writes (a new one or one with headroom)"
        )
        findings.append({
            "failure_class": MODULE_SIZE_FAILURE_CLASS,
            "path": path,
            "lines": lines,
            "limit": limit,
            "lines_to_move": lines - limit,
            "action": (
                f"{path} has {lines} lines and its limit is {limit}: move at least "
                f"{lines - limit} lines into {destination} before you stop; the "
                "finalizer's size test fails this attempt otherwise"
            ),
        })
    return findings, {
        "checked": True,
        "modules": len(sealed),
        "over_limit": len(findings),
        "unreadable": unreadable,
    }


def exit_preflight(ctx: WorkerToolContext) -> dict[str, Any]:
    """Read-only rehearsal of the exit contract the finalizer will enforce.

    It NEVER marks anything satisfied and it changes nothing: the coordinator
    re-runs the identical ``validate_required_outputs`` /
    ``validate_residual_contract`` functions against its own retained metadata
    after this process exits, which is what keeps the whole surface fail-closed.
    A worker that rewrote its own contract packet would fool only itself.
    """

    try:
        packet = _contract_packet(ctx)
    except WorkerToolError as exc:
        _append_audit(
            ctx,
            tool="validation_receipt",
            ok=False,
            cache_hit=False,
            hit_count=0,
            bytes_returned=0,
            violation=str(exc)[:160],
            authority_source="worker_advisory",
            authority_state="exit_preflight_unavailable",
        )
        return {
            "ok": False,
            "tool": "exit_preflight",
            "schema_id": "aiworkhub.worker_exit_preflight.v1",
            "reason": str(exc),
            "satisfies_nothing": True,
            "findings": [],
        }
    workspace = _packet_workspace(ctx, packet)
    findings: list[dict[str, Any]] = []
    required_findings, required_detail = _required_output_findings(workspace, packet)
    findings.extend(required_findings)
    residual_findings, residual_detail = _residual_findings(workspace, packet)
    findings.extend(residual_findings)
    gate_findings, gate_detail = _mcp_gate_findings(ctx, packet)
    findings.extend(gate_findings)
    size_findings, size_detail = _module_limit_findings(ctx, packet)
    findings.extend(size_findings)
    # NF-2026-02684: ruff and ``git diff --check`` on the changed files, advisory
    # like the rest; the module never raises and reports an unavailable tool.
    # Imported here, not at module load, so the minimal-package import of this
    # module (bubblewrap portability) does not need the lint module.
    from . import exit_preflight_lint

    lint_found, lint_detail = exit_preflight_lint.lint_findings(ctx, None)
    findings.extend(lint_found)
    # NF-2026-02689: the OS-dependency boundary ratchet on the changed files.
    os_found, os_detail = exit_preflight_lint.os_boundary_findings(ctx, None)
    findings.extend(os_found)
    result = {
        "ok": True,
        "tool": "exit_preflight",
        "schema_id": "aiworkhub.worker_exit_preflight.v1",
        "read_only": True,
        # There is deliberately no "satisfied"/"pass" key: nothing this tool
        # observes may be treated as having cleared a gate.
        "satisfies_nothing": True,
        "acceptance_evidence": "coordinator_post_exit_finalizer",
        "failure_classes": list(EXIT_PREFLIGHT_FAILURE_CLASSES),
        "finding_count": len(findings),
        "findings": findings,
        "required_outputs": required_detail,
        "residual_contract": residual_detail,
        "worker_mcp_gate": gate_detail,
        "module_size": size_detail,
        "lint": lint_detail,
        "os_boundary": os_detail,
    }
    _append_audit(
        ctx,
        tool="validation_receipt",
        ok=True,
        cache_hit=False,
        hit_count=len(findings),
        bytes_returned=0,
        authority_source="worker_advisory",
        authority_state="exit_preflight",
    )
    return result


def _auto_attach_exit_preflight(ctx: WorkerToolContext) -> dict[str, Any] | None:
    """Attach the preflight to a green validation result exactly once.

    A tool result IS a turn, so a worker that has just finished its declared
    validation green and is about to stop receives the contract diagnostics in
    that same result and gets exactly one more turn to repair them.  The
    one-shot arming per (task, request) is what bounds it: a second green run
    attaches nothing, so no retry loop is possible.

    WHY HERE, AND NOT AT THE WORKER'S FINAL MESSAGE.  Hooking the final message
    is the more direct expression of the intent, and it is not reachable from
    this process.  Every native worker runs one-shot (``claude -p ...``,
    ``codex exec ...``); there is no in-run turn loop for this server to append
    to, and the only component that can SEE a terminal message is the
    coordinator's supervisor while it reads the adapter's stream-json output.
    Acting on it there would mean spawning the provider again with a nudge
    prompt -- a relaunch, with its own claim, reservation and cost, for a
    diagnostic the worker can be handed for free one turn earlier.  So the
    green-validation boundary is where the extra turn actually exists today: it
    is the last thing a finishing worker does, and the diagnostics arrive
    inside a result it was already going to read.  If a supervisor-side
    final-message hook is ever built, it belongs in the stream-json reader and
    should consume this same ``exit_preflight`` rather than restating it.
    """

    key = (str(ctx.task_id), str(ctx.request_id))
    with _EXIT_PREFLIGHT_LOCK:
        if key in _EXIT_PREFLIGHT_AUTO_ATTACHED:
            return None
        _EXIT_PREFLIGHT_AUTO_ATTACHED.add(key)
        while len(_EXIT_PREFLIGHT_AUTO_ATTACHED) > _MAX_TOOL_CALL_STATE_ENTRIES:
            _EXIT_PREFLIGHT_AUTO_ATTACHED.pop()
    preflight = exit_preflight(ctx)
    preflight["auto_attached"] = True
    preflight["auto_attach_retries_remaining"] = 0
    return preflight


# ---------------------------------------------------------------------------
# Per-request MCP runtime generation (host-side; called BEFORE the sandboxed
# adapter process starts, so it may write freely under the isolated home)
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class WorkerMcpRuntime:
    server_name: str
    env: dict[str, str]
    claude_mcp_config_path: Path
    copilot_mcp_config_path: Path
    codex_config_toml_path: Path
    kilo_config_path: Path
    audit_ledger_path: Path
    audit_hmac_key_path: Path
    tool_names: tuple[str, ...]
    codex_tool_names: tuple[str, ...]
    package_import_root: Path


def resolve_host_package_import_root() -> Path:
    """Return this module's own package import root: the real directory that
    must be on ``sys.path`` for ``import aiworkhub`` to resolve, derived from
    the running module's actual, installed ``__file__`` location.

    This is intentionally the ONLY thing this function computes -- the parent
    of the ``aiworkhub`` package directory this file lives in. It never counts
    a fixed number of additional parents to guess a repository root, and it
    never assumes a monorepo-specific package subpath or a
    standalone ``<repo>/src/aiworkhub`` layout: whichever of those (or a
    bundled/installed location entirely outside any project repository) is
    true on this host, ``Path(__file__).resolve().parent.parent`` is correct
    by construction, because it is the direct parent of THIS package
    directory, not an inferred ancestor of some other root.
    """
    return Path(__file__).resolve().parent.parent


_CODEX_CODE_WORKER_REQUIRED_TOOLS: tuple[str, ...] = (
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_semantic_edit_prepare",
    "aiworkhub_worker_semantic_edit_apply",
    # NF-2026-02972: without it a deletion-only card blocks on environment.
    "aiworkhub_worker_delete_file",
)
_CODEX_QUALITY_REVIEW_TOOLS: tuple[str, ...] = (
    "aiworkhub_worker_quality_review_packet_read",
    "aiworkhub_worker_quality_review_submit",
)


def require_codex_code_worker_tool_contract(
    tool_names: tuple[str, ...] | list[str],
) -> tuple[str, ...]:
    names = tuple(tool_names)
    missing = [n for n in _CODEX_CODE_WORKER_REQUIRED_TOOLS if n not in names]
    if missing:
        raise WorkerToolError(
            "codex_code_worker_tool_contract_incomplete:" + ",".join(missing)
        )
    return names


def resolve_codex_enabled_tools(
    catalog: tuple[str, ...],
    *,
    quality_review_bound: bool,
) -> tuple[str, ...]:
    skip = set() if quality_review_bound else set(_CODEX_QUALITY_REVIEW_TOOLS)
    return require_codex_code_worker_tool_contract(
        tuple(name for name in catalog if name not in skip)
    )


def _write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        chmod_fd(fd, 0o600)
        os.write(fd, data.encode("utf-8"))
    finally:
        os.close(fd)


def generate_worker_mcp_runtime(
    *,
    home: Path,
    request_id: str,
    task_id: str,
    runner: str,
    topic: str,
    repo: Path,
    authority_repo: Path,
    source_graph_targets: list[str] | tuple[str, ...],
    session_topic: str,
    package_import_root: Path,
    allowed_writes: list[str] | tuple[str, ...] = (),
    python_executable: str | None = None,
    quality_review_packet_path: Path | None = None,
    rework_overlay_path: Path | None = None,
    contract_packet_path: Path | PurePosixPath | None = None,
    provider_call_id: str | None = None,
    provenance: str | None = None,
) -> WorkerMcpRuntime:
    """Provision this request's isolated MCP config, env and audit ledger.

    Everything this writes lives under ``home`` (the isolated per-request
    HOME), mode 0700/0600. The generated per-adapter config files embed the
    binding env directly (rather than relying on ambient env inheritance
    into the MCP server subprocess), so each config is self-contained and
    portable across the three adapter injection shapes.

    ``repo`` and ``authority_repo`` are two independent, already-resolved
    bindings the caller computes (see ``worker_workspace.provision_worker_mcp_runtime``
    for the backend-aware sandbox-path rewrite -- under bubblewrap neither
    value is the real host path; each is instead the bound sandbox alias
    that will become visible only once the sandboxed process actually starts,
    so this function cannot validate them as existing directories on the
    host. The caller validates the real host paths before rewriting them.

    B869 launch repair: every generated config launches this server as the
    package module ``python -m aiworkhub.worker_ai_tools_mcp`` -- never the
    bare file path. Executing the file directly makes Python treat it as
    ``__main__`` with no known parent package, so its own
    ``from .repository_state import ...`` relative import raises
    ``ImportError: attempted relative import with no known parent package``
    before the server can even bind ``ctx``.

    B870 V2 portability repair: ``env[PYTHONPATH]`` is set VERBATIM to the
    caller-supplied ``package_import_root`` -- this function never derives it
    itself, never counts ``Path(__file__)`` parents, and never assumes a
    repository layout (no monorepo-specific subpath, no fixed parent
    depth). The caller (``worker_workspace.provision_worker_mcp_runtime``)
    resolves the real host package root via ``resolve_host_package_import_root()``
    and, only for the bubblewrap backend, substitutes the dedicated
    ``SANDBOX_PACKAGE_IMPORT_ROOT`` alias that ``sandbox_argv`` binds that same
    real host directory to (read-only) in the SAME mount namespace the worker
    adapter process (and the MCP server subprocess it spawns) runs under. For
    landlock and direct/no-sandbox invocation the real host path is passed
    through unchanged -- Landlock confines writes only, so no read-side alias
    is ever needed there. This works identically whether the package lives in
    a standalone ``<repo>/src/aiworkhub`` checkout, nested inside a monorepo,
    or bundled/installed entirely outside ``authority_repo``, because the
    value is never rebased onto ``authority_repo`` at all.
    """

    runtime_dir = (home / "task_mcp_worker_runtime").resolve()
    # NF-2026-02828: not a container-reachable request dir -- it holds the audit
    # HMAC key and ledger the AppContainer bridge withholds, so it keeps the
    # owner-only protected DACL that mkdir(mode=0o700) applies on Windows.
    runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(runtime_dir, 0o700)

    key_path = runtime_dir / "audit_hmac.key"
    if not key_path.exists():
        _touch_0600(key_path)
        os.truncate(key_path, 0)
        with open(key_path, "wb") as handle:
            handle.write(secrets.token_bytes(32))
        os.chmod(key_path, 0o600)
    ledger_path = runtime_dir / "audit_ledger.jsonl"
    _touch_0600(ledger_path)

    env = {
        ENV_TASK_ID: task_id,
        ENV_RUNNER: runner,
        ENV_TOPIC: topic,
        ENV_REQUEST_ID: request_id,
        ENV_REPO: str(repo),
        ENV_AUTHORITY_REPO: str(authority_repo),
        ENV_SOURCE_GRAPH_TARGETS: json.dumps(list(source_graph_targets)),
        ENV_ALLOWED_WRITES: json.dumps(list(allowed_writes)),
        ENV_SESSION_TOPIC: session_topic,
        ENV_AUDIT_LEDGER_PATH: str(ledger_path),
        ENV_AUDIT_HMAC_KEY_PATH: str(key_path),
    }
    if quality_review_packet_path is not None:
        env[ENV_QUALITY_REVIEW_PACKET_PATH] = str(quality_review_packet_path)
    if rework_overlay_path is not None:
        env[ENV_REWORK_OVERLAY_PATH] = str(rework_overlay_path)
    if contract_packet_path is not None:
        env[ENV_CONTRACT_PACKET_PATH] = str(contract_packet_path)
    # NF389/r6: absent (None) identity stays unbound; a present value -- even an
    # explicit empty string -- fails closed instead of silently dropping the
    # binding.
    if provider_call_id is not None:
        env[ENV_PROVIDER_CALL_ID] = validate_provider_call_id(provider_call_id)
    if provenance is not None:
        env[ENV_PROVENANCE] = validate_provenance(provenance)

    module_file = Path(__file__).resolve()
    package_module = f"{module_file.parent.name}.{module_file.stem}"
    env[ENV_PYTHONPATH] = str(package_import_root)

    py = python_executable or sys.executable
    launch_args = ["-m", package_module]
    mcp_config = {
        "mcpServers": {
            SERVER_NAME: {"command": py, "args": launch_args, "env": env}
        }
    }

    claude_path = runtime_dir / "claude_mcp_config.json"
    _write_json_0600(claude_path, mcp_config)
    copilot_path = runtime_dir / "copilot_mcp_config.json"
    _write_json_0600(copilot_path, mcp_config)

    kilo_config_root = (home / ".config").resolve()
    make_request_dir(kilo_config_root, parents=True, exist_ok=True)
    os.chmod(kilo_config_root, 0o700)
    kilo_path = (kilo_config_root / "kilo" / "kilo.json").resolve()
    kilo_config = {
        "mcp": {
            SERVER_NAME: {
                "type": "local",
                "command": [py, *launch_args],
                "environment": env,
                "enabled": True,
            }
        }
    }
    _write_json_0600(kilo_path, kilo_config)

    codex_tool_names = require_codex_code_worker_tool_contract(
        resolve_codex_enabled_tools(
            MCP_TOOL_NAMES,
            quality_review_bound=quality_review_packet_path is not None,
        )
    )
    codex_home = (home / ".codex").resolve()
    # NF-2026-02828: CODEX_HOME must inherit the container's modify ACE.
    make_request_dir(codex_home, parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    codex_config_path = codex_home / "config.toml"
    lines = [
        f"[mcp_servers.{SERVER_NAME}]",
        f"command = {toml_basic_string(py)}",
        f"args = [{', '.join(toml_basic_string(a) for a in launch_args)}]",
        f"enabled_tools = {toml_string_array(codex_tool_names)}",
        "",
        f"[mcp_servers.{SERVER_NAME}.env]",
    ]
    for name, value in env.items():
        lines.append(f"{name} = {toml_basic_string(value)}")
    toml_text = "\n".join(lines) + "\n"
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(codex_config_path, flags, 0o600)
    try:
        chmod_fd(fd, 0o600)
        os.write(fd, toml_text.encode("utf-8"))
    finally:
        os.close(fd)

    return WorkerMcpRuntime(
        server_name=SERVER_NAME,
        env=env,
        claude_mcp_config_path=claude_path,
        copilot_mcp_config_path=copilot_path,
        codex_config_toml_path=codex_config_path,
        kilo_config_path=kilo_path,
        audit_ledger_path=ledger_path,
        audit_hmac_key_path=key_path,
        tool_names=MCP_TOOL_NAMES,
        codex_tool_names=codex_tool_names,
        package_import_root=package_import_root,
    )


APPCONTAINER_BRIDGE_CONFIG_NAME = "worker_mcp_bridge.json"
# The default adapter process_launcher_launch_isolated bridges (the server is the
# one the generated Claude config names).  Bound into the bridged server's env
# so validation_run can name the worker's own container (NF-2026-01120).
APPCONTAINER_BRIDGE_ADAPTER_ID = "claude_cli"
# Adapters whose contained CLI reaches the worker MCP server through the bridge:
# a Python interpreter or package root is never readable from inside the container.
APPCONTAINER_BRIDGE_ADAPTER_IDS: tuple[str, ...] = ("claude_cli", "opencode_cli")
# Every binding that names a file the server reads or writes for authority.
APPCONTAINER_BRIDGE_AUTHORITY_FILES: tuple[str, ...] = (
    ENV_AUDIT_LEDGER_PATH,
    ENV_AUDIT_HMAC_KEY_PATH,
    ENV_CONTRACT_PACKET_PATH,
    ENV_QUALITY_REVIEW_PACKET_PATH,
    ENV_REWORK_OVERLAY_PATH,
)


def appcontainer_mcp_bridge(
    runtime: WorkerMcpRuntime,
    *,
    request_id: str,
    home: Path,
    stderr_path: Path,
    adapter_id: str = APPCONTAINER_BRIDGE_ADAPTER_ID,
    loopback_relay: Any = None,
) -> tuple[Path, dict[str, Any]]:
    """Split one Windows AppContainer worker's MCP runtime across the
    container boundary (NF-2026-00034).

    Returns the MCP config the contained CLI loads -- the stdio<->pipe shim of
    :func:`windows_appcontainer.worker_pipe_shim_argv`, written to the
    request's HOME root -- and the supervisor's ``worker_mcp_bridge`` spec:
    the exact server the generated Claude config names, which the supervisor
    now starts on the host, marked contained so it executes nothing.  The
    runtime directory, which holds the audit key and ledger the worker never
    needs once the server lives outside, is withheld from the container.
    The spec also carries ``shim_argv`` for a CLI (OpenCode) whose MCP config
    is not the Claude file shape.  Given a ``loopback_relay`` (a sealed
    ``appcontainer_loopback_relay.LoopbackRelaySpec``, NF-2026-01503) the shim
    also serves its port, and the spec carries the relay pipe, that port and
    the owner's original target for the supervisor to validate and relay.

    Every file the host server reads for authority must be one the container
    cannot alter, so each lives in that withheld directory: the audit key and
    ledger, the review packet and the rework overlay already do, and the
    exit-contract packet -- sealed into the container-writable HOME root --
    is copied there now, before the worker exists, and the server bound to
    the copy.  Any other placement fails closed.  The server also runs FROM
    that directory (``cwd``), never from the worker's worktree.
    """

    from . import windows_appcontainer

    if adapter_id not in APPCONTAINER_BRIDGE_ADAPTER_IDS:
        raise WorkerToolError(f"appcontainer_bridge_adapter_unsupported:{adapter_id}")
    runtime_dir = runtime.audit_ledger_path.parent.resolve()
    real = json.loads(runtime.claude_mcp_config_path.read_text(encoding="utf-8"))
    server = real["mcpServers"][SERVER_NAME]
    env = {
        **server["env"],
        ENV_CONTAINED_WORKER: "windows_appcontainer",
        ENV_CONTAINED_WORKER_ADAPTER: adapter_id,
    }
    sealed = env.get(ENV_CONTRACT_PACKET_PATH)
    if sealed:
        private_copy = runtime_dir / Path(sealed).name
        private_copy.write_bytes(Path(sealed).read_bytes())
        env[ENV_CONTRACT_PACKET_PATH] = str(private_copy)
    for key in APPCONTAINER_BRIDGE_AUTHORITY_FILES:
        value = env.get(key)
        if value and Path(value).resolve().parent != runtime_dir:
            raise WorkerToolError(f"appcontainer_bridge_authority_file_not_private:{key}")
    pipe = windows_appcontainer.new_worker_pipe_name(request_id)
    shim = windows_appcontainer.worker_pipe_shim_argv(
        pipe, None if loopback_relay is None else (loopback_relay.pipe, loopback_relay.port)
    )
    config_path = home / APPCONTAINER_BRIDGE_CONFIG_NAME
    _write_json_0600(
        config_path, {"mcpServers": {SERVER_NAME: {"command": shim[0], "args": shim[1:]}}}
    )
    bridge: dict[str, Any] = {
        "pipe": pipe,
        "command": str(server["command"]),
        "args": [str(arg) for arg in server["args"]],
        "env": env,
        "cwd": str(runtime_dir),
        "stderr_path": str(stderr_path),
        "withheld_directories": [str(runtime_dir)],
        "shim_argv": [str(part) for part in shim],
    }
    if loopback_relay is not None:
        from . import appcontainer_loopback_relay

        bridge[appcontainer_loopback_relay.BRIDGE_SPEC_KEY] = loopback_relay.as_bridge()
    return config_path, bridge


# ---------------------------------------------------------------------------
# MCP tool registration (FastMCP-like server; see server.py for the sibling
# coordinator-facing pattern this mirrors)
# ---------------------------------------------------------------------------

MCP_TOOL_NAMES: tuple[str, ...] = (
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_semantic_edit_prepare",
    "aiworkhub_worker_semantic_edit_apply",
    "aiworkhub_worker_semantic_edit_exception_declare",
    # NF-2026-02972: a deletion-only change needs a contained delete.
    "aiworkhub_worker_delete_file",
    "aiworkhub_worker_blocker_report",
    "aiworkhub_worker_session_current_state",
    "aiworkhub_worker_ai_memory_search",
    "aiworkhub_worker_ai_memory_get",
    "aiworkhub_worker_ai_memory_related",
    "aiworkhub_worker_kb_search",
    "aiworkhub_worker_kb_get",
    "aiworkhub_worker_kb_related",
    "aiworkhub_worker_session_write_intent",
    "aiworkhub_worker_ai_memory_write_intent",
    "aiworkhub_worker_kb_write_intent",
    "aiworkhub_worker_quality_review_packet_read",
    "aiworkhub_worker_quality_review_submit",
    "aiworkhub_worker_validation_run",
    "aiworkhub_worker_validation_output_page",
    "aiworkhub_worker_exit_preflight",
    "aiworkhub_worker_steering_ack",
)


def _carry_manager_corrections(
    ctx: WorkerToolContext, delivery: Any, tool_name: str, result: Any
) -> Any:
    """Attach undelivered/unacked manager corrections to one tool reply.

    RM-2026-00047. Called once per reply by the registration proxy below, so
    no tool body knows about steering. A non-dict reply is returned unchanged.
    The first reply that carries a seq writes one ``steering_delivery`` row to
    the HMAC audit ledger with ``delivered_seq``; it is bookkeeping on a call
    already recorded, so it does not count as a tool call itself.
    """

    if not isinstance(result, dict):
        return result
    fields, fresh = delivery.pending()
    if not fields:
        return result
    carried = {**result, **fields}
    if fresh:
        receipt_written = delivery.record_delivery(fresh, tool_name)
        _append_audit(
            ctx, tool="steering_delivery", ok=True, cache_hit=False,
            hit_count=len(fresh), bytes_returned=0,
            payload={
                "delivered_seq": list(fresh),
                "carried_by": tool_name[:96],
                "receipt_written": bool(receipt_written),
            },
            record_call=False,
        )
    return carried


class _SteeringToolRegistrar:
    """``mcp`` as seen by :func:`register_tools`: every tool bound through
    ``tool(...)`` returns its reply with the pending manager corrections.

    The wrapper keeps the tool's signature, name and docstring
    (``functools.wraps``), so FastMCP and the stdlib fallback derive the same
    inputSchema, and the decorated name in ``register_tools`` stays the
    original function.
    """

    def __init__(self, mcp: Any, ctx: WorkerToolContext, delivery: Any) -> None:
        self._mcp = mcp
        self._ctx = ctx
        self._delivery = delivery

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        import functools

        register = self._mcp.tool(*args, **kwargs)
        tool_name = str(kwargs.get("name") or "")

        def decorate(function: Any) -> Any:
            @functools.wraps(function)
            def with_manager_corrections(*call_args: Any, **call_kwargs: Any) -> Any:
                return _carry_manager_corrections(
                    self._ctx, self._delivery,
                    tool_name or function.__name__,
                    function(*call_args, **call_kwargs),
                )

            register(with_manager_corrections)
            return function

        return decorate

    def __getattr__(self, attribute: str) -> Any:
        return getattr(self._mcp, attribute)


def register_tools(mcp: Any, ctx: WorkerToolContext) -> tuple[str, ...]:
    """Register every worker-safe tool, bound to ``ctx``, on ``mcp``.

    No registered tool accepts a repository path, database path, task_id,
    runner or topic argument -- every one of those is closed over from
    ``ctx`` and cannot be overridden by the caller.

    RM-2026-00047: this is the single registration point, so it is also where
    every reply gains the pending manager corrections (``manager_corrections``)
    -- once, through ``_SteeringToolRegistrar``, never per tool.
    """

    from . import worker_steering

    steering = worker_steering.WorkerSteeringDelivery(ctx.authority_repo, ctx.request_id)
    mcp = _SteeringToolRegistrar(mcp, ctx, steering)
    semantic_edits = WorkerSemanticEditSession(ctx)

    @mcp.tool(name="aiworkhub_worker_source_graph_query")
    def _source_graph_query(
        mode: SourceGraphMode, query: str, budget: int = 64,
        target: str | None = None, cursor: str | None = None,
        continuation_cursor: str | None = None,
        bundle_type: SourceGraphBundleType = "explore",
        workflow_stage: WorkflowStage = "unspecified",
        files_only: bool = False,
    ) -> dict[str, Any]:
        """Bounded Source Graph discovery for this task; bodygrep is literal unless the query starts with re: (e.g. re:a|b); bodygrep files_only=true returns {file, matches} rows without line text. In lines mode the query may list up to 8 comma-separated entries ('10-40,120-160' with target, 'a.py:10-40,b.py:5-9' without): reply {ok, parts, not_served}."""
        # NF-2026-02012: a wall-clock deadline at the tool boundary, so a
        # blocked engine returns a typed source_graph_timeout instead of
        # silencing the worker until the client aborts.
        result = _source_graph_query_with_deadline(
            ctx, mode=mode, query=query, budget=budget,
            target=target, cursor=cursor,
            continuation_cursor=continuation_cursor,
            bundle_type=bundle_type, workflow_stage=workflow_stage,
            files_only=files_only,
        )
        # A body/file/lines reply served here is a delivery: a later prepare of
        # the same hash-bound range comes back hash-only.
        semantic_edits.note_source_graph_delivery(result)
        return result

    @mcp.tool(name="aiworkhub_worker_semantic_edit_prepare")
    def _semantic_edit_prepare(
        file_path: str, start_line: int, end_line: int,
        include_fragment: bool = False,
        expected_first_line: str | None = None,
        expected_last_line: str | None = None,
        create: bool = False,
    ) -> dict[str, Any]:
        """Bind one Source Graph-selected line range's hashes for apply.

        The fragment text is returned once per (file sha, range): a range
        already delivered by this server (an earlier prepare, or a body/file
        Source Graph reply) comes back hash-only with ``fragment_omitted``
        and ``delivered_by``, which is all apply needs. Pass
        include_fragment=true to force the text.
        expected_first_line/expected_last_line: the exact text of the first/last line to replace.
        apply's `new` replaces the WHOLE prepared range: prepare only lines you change or delete.
        create=true with start_line=0, end_line=0 and no anchors binds a NEW
        file instead: refused if the path exists, escapes the worktree, sits
        under a symlink/junction or is outside allowed_writes; apply's `new`
        is then the whole file.
        """
        return semantic_edits.prepare(
            file_path=file_path, start_line=start_line, end_line=end_line,
            include_fragment=include_fragment,
            expected_first_line=expected_first_line,
            expected_last_line=expected_last_line,
            create=create,
        )

    @mcp.tool(name="aiworkhub_worker_semantic_edit_apply")
    def _semantic_edit_apply(
        *, target_id: str = "", new: str | None = None, idempotency_key: str,
        allow_escape_level_change: bool = False,
        file_path: str | None = None, start_line: int | None = None,
        end_line: int | None = None, expected_first_line: str | None = None,
        expected_last_line: str | None = None, create: bool = False,
        edits: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Apply replacement-only code to an immutable prepared target.

        `target_id` may be replaced by `file_path`/`start_line`/`end_line` plus
        both exact anchor lines (`expected_first_line`/`expected_last_line`) to
        edit in ONE call without prepare; both anchors must be non-blank lines,
        so choose a range whose first and last lines are non-blank, or prepare.
        `new` replaces the WHOLE prepared range; re-emit every line you keep;
        to insert, prepare the line you insert after and emit it first.
        allow_escape_level_change: true only for an intentional regex/escape
        fix; otherwise a re-emitted line whose backslash level changed is refused.
        One call can also create a NEW file (create=true with file_path, new,
        idempotency_key, no range fields) or change 2 to 8 places of one
        file_path (edits: [{start_line, end_line, expected_first_line,
        expected_last_line, new}], line numbers as the file is before the call).
        """
        reply = semantic_edits.apply_or_one_shot(
            target_id=target_id, new=new, idempotency_key=idempotency_key,
            allow_escape_level_change=allow_escape_level_change,
            file_path=file_path, start_line=start_line, end_line=end_line,
            expected_first_line=expected_first_line,
            expected_last_line=expected_last_line,
            create=create, edits=edits,
        )
        return reply

    @mcp.tool(name="aiworkhub_worker_semantic_edit_exception_declare")
    def _semantic_edit_exception_declare(
        file_path: str, exception: str, reason: str = "",
    ) -> dict[str, Any]:
        """Record a path changed WITHOUT the semantic editor, and why.

        Use when the mandate's named exceptions apply -- "new_file",
        "spans_most_of_file", "adapter_without_tools" -- or when a prepare or
        apply failed and you fell back to a raw write. It is a record, not a
        gate: it refuses nothing and blocks nothing. An undeclared raw edit is
        reported as exactly that, so declaring is strictly better than not.
        """
        # ``file_path`` on the wire, matching semantic_edit_prepare and the
        # invariant that no registered tool exposes a bare ``path`` binding
        # parameter; ``path`` stays the LEDGER key, where the coverage record
        # already derives its join digest from it.
        return semantic_edit_exception_declare(
            ctx, path=file_path, exception=exception, reason=reason
        )

    @mcp.tool(name="aiworkhub_worker_delete_file")
    def _delete_file(file_path: str) -> dict[str, Any]:
        """Delete one existing file inside allowed_writes (repo-relative path).

        Refused, deleting nothing, when the path is outside allowed_writes,
        escapes the worktree (.., drive, symlink/junction), is a directory or
        missing, or lies under .git/.aiworkhub. The deletion lands in the
        candidate delta and is applied to canonical at accept.
        """
        return worker_delete_file(ctx, path=file_path)

    @mcp.tool(name="aiworkhub_worker_blocker_report")
    def _blocker_report(
        kind: str, reason: str, paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Report that this card cannot be completed as written, and why.

        kind: scope, missing_input, contradictory_contract or environment.
        reason: the full cause in a few sentences (max 1000 characters).
        paths: optional repo-relative paths involved; outside allowed_writes is fine.
        After a recorded report the run ends blocked and the manager reads it.
        """
        return worker_blocker_report(ctx, kind=kind, reason=reason, paths=paths)

    @mcp.tool(name="aiworkhub_worker_session_current_state")
    def _session_current_state(limit: int = 12) -> dict[str, Any]:
        """Bounded Session Manager current-state for this task's topic."""
        return session_current_state(ctx, limit=limit)

    @mcp.tool(name="aiworkhub_worker_ai_memory_search")
    def _ai_memory_search(query: str, limit: int = 8, full: bool = False) -> dict[str, Any]:
        """Bounded AI Memory search; hits are summaries unless full=true."""
        return ai_memory_search(ctx, query=query, limit=limit, full=full)

    @mcp.tool(name="aiworkhub_worker_ai_memory_get")
    def _ai_memory_get(key: str) -> dict[str, Any]:
        """Bounded AI Memory exact-key lookup."""
        return ai_memory_get(ctx, key=key)

    @mcp.tool(name="aiworkhub_worker_ai_memory_related")
    def _ai_memory_related(key: str) -> dict[str, Any]:
        """Bounded AI Memory related-entry lookup."""
        return ai_memory_related(ctx, key=key)

    @mcp.tool(name="aiworkhub_worker_kb_search")
    def _kb_search(query: str, limit: int = 8) -> dict[str, Any]:
        """Bounded KB full-text search."""
        return kb_search(ctx, query=query, limit=limit)

    @mcp.tool(name="aiworkhub_worker_kb_get")
    def _kb_get(key: str) -> dict[str, Any]:
        """Bounded KB exact-key lookup."""
        return kb_get(ctx, key=key)

    @mcp.tool(name="aiworkhub_worker_kb_related")
    def _kb_related(key: str) -> dict[str, Any]:
        """Bounded KB related-entries lookup."""
        return kb_related(ctx, key=key)

    @mcp.tool(name="aiworkhub_worker_session_write_intent")
    def _session_write_intent(
        action: str, content: str, idempotency_key: str, provenance: str,
    ) -> dict[str, Any]:
        """Submit a bounded Session proposal for explicit manager review."""
        return session_write_intent(
            ctx, action=action, content=content,
            idempotency_key=idempotency_key, provenance=provenance,
        )

    @mcp.tool(name="aiworkhub_worker_ai_memory_write_intent")
    def _ai_memory_write_intent(
        action: str, key: str, idempotency_key: str, provenance: str,
        value: str = "", tags: str = "", scope: str = "project",
    ) -> dict[str, Any]:
        """Submit a bounded AI Memory proposal for explicit manager review."""
        return ai_memory_write_intent(
            ctx, action=action, key=key, value=value, tags=tags, scope=scope,
            idempotency_key=idempotency_key, provenance=provenance,
        )

    @mcp.tool(name="aiworkhub_worker_kb_write_intent")
    def _kb_write_intent(
        action: str, key: str, idempotency_key: str, provenance: str,
        title: str = "", body: str = "", category: str = "", tags: str = "",
        source_refs: str = "", replacement_key: str = "",
    ) -> dict[str, Any]:
        """Submit a bounded KB proposal for explicit manager review."""
        return kb_write_intent(
            ctx, action=action, key=key, title=title, body=body,
            category=category, tags=tags, source_refs=source_refs,
            replacement_key=replacement_key, idempotency_key=idempotency_key,
            provenance=provenance,
        )

    @mcp.tool(
        name="aiworkhub_worker_quality_review_packet_read",
        description=(
            "Read the exact coordinator-bound sealed quality-review packet, "
            "one bounded part at a time. Reviewer-only; part (int, default 0) "
            "is the only argument -- never a path or an identity. Call it with "
            "no arguments for part 0, then once per remaining part up to "
            "part_count-1, and join every returned text."
        ),
    )
    def _quality_review_packet_read(part: int = 0) -> dict[str, Any]:
        """Read one bounded packet part after canonical candidate verification."""
        return quality_review_packet_read(ctx, part=part)

    @mcp.tool(
        name="aiworkhub_worker_quality_review_submit",
        description=quality_reviewer.QUALITY_REVIEW_SUBMIT_TOOL_DESCRIPTION,
    )
    def _quality_review_submit(
        packet_sha256: str,
        lens: str,
        findings: list[quality_reviewer.QualityReviewFinding],
        inspected_files: list[dict[str, str | None]] | None = None,
    ) -> dict[str, Any]:
        """Submit findings for the exact bound anti-anchored packet."""
        return quality_review_submit(
            ctx,
            packet_sha256=packet_sha256,
            lens=lens,
            findings=findings,
            inspected_files=inspected_files,
        )

    _quality_review_submit.__doc__ = quality_reviewer.QUALITY_REVIEW_SUBMIT_TOOL_DESCRIPTION

    @mcp.tool(
        name="aiworkhub_worker_validation_run",
        description=(
            "Run this card's OWN declared validation command(s) and return only "
            "the finalizer-shaped record: returncode, duration, failure_class, a "
            "<=2048-char diagnostic tail, the pytest short-summary lines and "
            "path:line refs, plus the full log's path and sha256 for optional "
            "paging. Never retype a validation command and never run pytest, "
            "ruff or mypy through Bash: this is the surface for them. Advisory "
            "only -- the coordinator re-runs canonical validation after exit. "
            "Optional command (Windows AppContainer workers only, no shell "
            "there): ONE shell-free argv line with a trusted validation head, "
            "e.g. 'cmake --build build --target foo', 'ctest -R bar', "
            "'python -m pytest tests/x.py::test_y', run in the same container "
            "lane; never with index, never recipe:/lane:/git, refused on a "
            "read-only card and anywhere else (use your shell there). Its "
            "result is feedback only (evidence: false): never a declared "
            "row's result, never memoized, never exit_preflight evidence."
        ),
    )
    def _validation_run(
        index: int | str = "all", force: bool = False, command: str | None = None
    ) -> dict[str, Any]:
        """Run card.validation[index] (or all), or one contained worker command."""
        return validation_run(ctx, index=index, force=force, command=command)

    @mcp.tool(
        name="aiworkhub_worker_validation_output_page",
        description=(
            "Read one bounded page of a validation log already produced by "
            "aiworkhub_worker_validation_run, addressed by its full_output_sha256."
        ),
    )
    def _validation_output_page(
        full_output_sha256: str, offset: int = 0,
        limit: int = MAX_VALIDATION_OUTPUT_PAGE_BYTES,
    ) -> dict[str, Any]:
        """Page an already-measured validation log by digest."""
        return validation_output_page(
            ctx,
            full_output_sha256=full_output_sha256,
            offset=offset,
            limit=limit,
        )

    @mcp.tool(
        name="aiworkhub_worker_exit_preflight",
        description=(
            "Read-only rehearsal of the exit contract the coordinator enforces "
            "after you exit: mandatory outputs that are missing, unchanged, "
            "zero-byte or out of scope, residual-contract files still identical "
            "to the predecessor, and gateable AIWorkHub MCP tools with no "
            "authenticated live call. It never marks anything satisfied. Call "
            "it before your final message."
        ),
    )
    def _exit_preflight() -> dict[str, Any]:
        """Rehearse the coordinator's exit contract; satisfies nothing."""
        return exit_preflight(ctx)

    @mcp.tool(
        name="aiworkhub_worker_steering_ack",
        description=(
            "Acknowledge the manager corrections this run has obeyed. Every "
            "worker tool reply carries manager_corrections (seq, message) until "
            "they are acknowledged: apply them within the unchanged card and "
            "allowed_writes, then call this with the highest seq applied; every "
            "correction up to seq is acknowledged and stops being repeated. "
            "note is optional, at most 500 characters. A correction never "
            "changes the card, allowed_writes, forbidden, required_outputs or "
            "risk tier."
        ),
    )
    def _steering_ack(seq: int, note: str = "") -> dict[str, Any]:
        """Acknowledge every delivered manager correction up to ``seq``."""
        result = steering.ack(seq, note)
        _append_audit(
            ctx, tool="steering_ack", ok=bool(result.get("ok")), cache_hit=False,
            hit_count=0,
            bytes_returned=len(json.dumps(result, ensure_ascii=False, default=str)),
            violation="" if result.get("ok") else str(result.get("error") or ""),
            payload={
                "requested_seq": seq if isinstance(seq, int) and not isinstance(seq, bool) else 0,
                "acked_seq": int(result.get("acked_seq") or 0),
                "note_sha256": hashlib.sha256(
                    (note if isinstance(note, str) else "").encode("utf-8")
                ).hexdigest(),
            },
        )
        return result

    return MCP_TOOL_NAMES


def _advertise_portable_input_schemas(mcp: Any) -> None:
    """Make every advertised inputSchema Gemini-portable (NF-2026-01750).

    Only the advertised projection changes: FastMCP validates arguments with
    each tool's pydantic ``fn_metadata`` model and the stdlib fallback with the
    function signature, and neither reads the schema rewritten here.
    """
    from .stdio_fastmcp import FallbackFastMCP, portable_input_schema

    if isinstance(mcp, FallbackFastMCP):
        mcp.input_schema_transform = portable_input_schema
        return
    tool_manager = getattr(mcp, "_tool_manager", None)
    if tool_manager is None or not callable(getattr(tool_manager, "list_tools", None)):
        raise RuntimeError(
            "worker_mcp_portable_schema_unsupported_server:"
            f"{type(mcp).__module__}.{type(mcp).__qualname__} has no _tool_manager.list_tools"
        )
    for tool in tool_manager.list_tools():
        tool.parameters = portable_input_schema(tool.parameters)


def build_server(ctx: WorkerToolContext) -> Any:
    try:
        from mcp.server.fastmcp import FastMCP
    except ModuleNotFoundError:
        from .stdio_fastmcp import FallbackFastMCP as FastMCP

    mcp = FastMCP("AIWorkHub Worker AI Tools")
    register_tools(mcp, ctx)
    _advertise_portable_input_schemas(mcp)
    return mcp


def main() -> None:
    # Before anything can start a child: one that inherits the request pipe hangs.
    detach_inheritable_stdin()
    ctx = load_context_from_env(os.environ)
    server = build_server(ctx)
    server.run()


__all__ = [
    "AUDIT_ENTRY_SCHEMA_ID",
    "AUDIT_LEDGER_VERIFICATION_SCHEMA_ID",
    "AuthorityBinding",
    "BOUND_ENV_VARS",
    "ENV_AUDIT_HMAC_KEY_PATH",
    "ENV_AUDIT_LEDGER_PATH",
    "ENV_AUTHORITY_REPO",
    "ENV_ALLOWED_WRITES",
    "ENV_REPO",
    "ENV_PYTHONPATH",
    "ENV_REQUEST_ID",
    "ENV_RUNNER",
    "ENV_SESSION_TOPIC",
    "ENV_SOURCE_GRAPH_TARGETS",
    "ENV_TASK_ID",
    "ENV_TOPIC",
    "ENV_QUALITY_REVIEW_PACKET_PATH",
    "MCP_TOOL_NAMES",
    "RUNTIME_SCHEMA_ID",
    "SERVER_NAME",
    "SOURCE_GRAPH_BUNDLE_TYPES",
    "SOURCE_GRAPH_MODES",
    "STORAGE_REGISTRY_RELATIVE_PATH",
    "WorkerMcpRuntime",
    "WorkerToolContext",
    "WorkerToolError",
    "ai_memory_search",
    "build_server",
    "generate_worker_mcp_runtime",
    "kb_get",
    "kb_related",
    "kb_search",
    "load_context_from_env",
    "register_tools",
    "require_codex_code_worker_tool_contract",
    "resolve_codex_enabled_tools",
    "session_write_intent",
    "ai_memory_write_intent",
    "kb_write_intent",
    "quality_review_submit",
    "quality_review_packet_read",
    "resolve_host_package_import_root",
    "session_current_state",
    "source_graph_query",
    "source_graph_recommendation_roundtrip_gate",
    "verify_audit_ledger",
    "verify_quality_review_prewarm_authority",
]


def _verify_rework_overlay_packet(
    packet: dict[str, Any],
    successor_task_id: str,
    successor_request_id: str,
    runner: str,
    authority_repo: Path,
) -> None:
    """Fail closed on identity mismatch, missing canonical digest, or foreign repo."""
    required = ["successor_task_id", "successor_request_id",
                "predecessor_task_id", "predecessor_request_id",
                "authority_repo", "files", "canonical_digest"]
    missing = [k for k in required if k not in packet]
    if missing:
        raise WorkerToolError(f"rework_packet_missing_keys:{','.join(missing)}")
    if packet["successor_task_id"] != successor_task_id:
        raise WorkerToolError(
            f"rework_packet_successor_task_id_mismatch:"
            f"{packet['successor_task_id']} vs {successor_task_id}"
        )
    if packet["successor_request_id"] != successor_request_id:
        raise WorkerToolError(
            f"rework_packet_successor_request_id_mismatch:"
            f"{packet['successor_request_id']} vs {successor_request_id}"
        )
    if packet["successor_request_id"] == packet["predecessor_request_id"]:
        raise WorkerToolError("rework_packet_identity_not_distinct")
    # A rework episode normally keeps the same canonical task ID. Distinct
    # request IDs are the attempt identity and are mandatory above.
    if not str(packet["successor_task_id"]) or not str(packet["predecessor_task_id"]):
        raise WorkerToolError("rework_packet_task_identity_missing")
    if not _REQUEST_ID_RE.fullmatch(packet["successor_request_id"]):
        raise WorkerToolError("rework_packet_invalid_successor_request_id")
    if not _REQUEST_ID_RE.fullmatch(packet["predecessor_request_id"]):
        raise WorkerToolError("rework_packet_invalid_predecessor_request_id")
    packet_authority = Path(str(packet["authority_repo"])).resolve()
    if packet_authority != authority_repo.resolve():
        raise WorkerToolError(
            f"rework_packet_authority_mismatch:{packet_authority} vs {authority_repo}"
        )
    payload = {k: packet[k] for k in required if k != "canonical_digest"}
    expected_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    if packet["canonical_digest"] != expected_digest:
        raise WorkerToolError(
            f"rework_packet_digest_mismatch:"
            f"{packet['canonical_digest']} vs {expected_digest}"
        )
    if not isinstance(packet["files"], list):
        raise WorkerToolError("rework_packet_files_invalid")
    if len(packet["files"]) > MAX_REWORK_OVERLAY_FILES:
        raise WorkerToolError("rework_packet_file_count_exceeded")
    seen_paths: set[str] = set()
    total_content_bytes = 0
    for entry in packet["files"]:
        if not isinstance(entry, dict):
            raise WorkerToolError("rework_packet_file_entry_invalid")
        p = str(entry.get("path", ""))
        parts = p.split("/")
        if (
            not p
            or p.startswith("/")
            or "\\" in p
            or any(part in {"", ".", ".."} for part in parts)
        ):
            raise WorkerToolError(f"rework_packet_invalid_file_path:{p}")
        if p in seen_paths:
            raise WorkerToolError(f"rework_packet_duplicate_file_path:{p}")
        seen_paths.add(p)
        if "deleted" in entry and "sha256" in entry:
            raise WorkerToolError(f"rework_packet_file_both_deleted_and_sha:{p}")
        if entry.get("deleted") is True:
            if "content_base64" in entry:
                raise WorkerToolError(f"rework_packet_deleted_file_has_content:{p}")
            continue
        expected_hash = str(entry.get("sha256") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise WorkerToolError(f"rework_packet_file_hash_invalid:{p}")
        encoded = entry.get("content_base64")
        if encoded is not None:
            import base64
            try:
                content = base64.b64decode(str(encoded), validate=True)
            except (ValueError, TypeError) as exc:
                raise WorkerToolError(
                    f"rework_packet_file_content_invalid:{p}"
                ) from exc
            total_content_bytes += len(content)
            if total_content_bytes > MAX_REWORK_OVERLAY_PACKET_BYTES:
                raise WorkerToolError("rework_packet_content_bytes_exceeded")
            if hashlib.sha256(content).hexdigest() != expected_hash:
                raise WorkerToolError(
                    f"rework_packet_file_content_hash_mismatch:{p}"
                )


def _build_rework_overlay_map(packet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return the verified packet entries keyed by normalized relative path."""

    return {str(entry["path"]): entry for entry in packet["files"]}


if __name__ == "__main__":
    main()
