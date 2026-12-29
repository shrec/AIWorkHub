from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import validation_runner

SCHEMA_ID = "aiworkhub.task_mcp.terminal_failure_classification.v1"

MAX_DIAGNOSTIC_CHARS = 400
MAX_TAIL_READ_BYTES = 4096
MAX_OPENCODE_SCAN_LINE_BYTES = 4 * 1024 * 1024

_TIMEOUT_STALL_STATES = {"timed_out", "stalled", "liveness_lost"}
_CANCELLED_STATES = {"cancelled", "canceled"}
_LAUNCH_FAILED_STATES = {"launch_failed"}

# ``reconcile_pending`` is the isolated finalizer's own not-yet-settled retry
# state (a dead-supervisor reconciliation attempt that may still succeed on
# the next pass) -- it must carry no failure verdict of its own, the same as
# an in-flight cancellation, or a genuinely still-pending card would flash a
# spurious ``nonzero_exit``/etc verdict off its carried-over exit_code before
# its own retry ever gets a chance to settle (NF-2026-00622 V7 rework).
_NO_VERDICT_STATES = _CANCELLED_STATES | {"reconcile_pending"}

# Closed-vocabulary launcher terminal states whose failure_kind equals the
# state name itself. A missing/zero-ish exit_code is normal for these (the
# supervisor never ran a provider process, or ran one to a clean exit that
# still never reached review), so they cannot rely on the exit_code fallback
# below -- each must be named here explicitly, once, rather than rediscovered
# one exit_code-shaped gap at a time (NF-2026-00622 V7 rework).
#
# ``validation_failed``/``finalize_failed``/``scope_rejected``/
# ``promotion_conflict`` are the finalizer's own post-``exited`` outcomes
# (``_terminal_state_for_workspace_error``'s closed return set): a clean
# ``exit_code == 0`` provider exit followed by a failed validation/
# finalization/scope/promotion step. Same exit_code=0 fallback gap as the
# others -- these must be named here too, not rediscovered per state
# (NF-2026-00622 V7 rework-of-rework-of-rework).
_NAMED_FAILURE_KINDS: dict[str, str] = {
    "output_budget_exceeded": "output_budget_exceeded",
    "exited_without_review": "exited_without_review",
    "validation_failed": "validation_failed",
    "finalize_failed": "finalize_failed",
    "scope_rejected": "scope_rejected",
    "promotion_conflict": "promotion_conflict",
    # The isolated finalizer's own dead-end outcome when retry exhausts and
    # the target card can no longer be moved (archived/deleted/reclaimed) --
    # a genuine, named terminal failure, not a retryable ``reconcile_pending``
    # (NF-2026-00622 V7 rework).
    "finalize_abandoned": "finalize_abandoned",
}

# The finalizer's own post-exited outcomes: after a clean exit, stream prose names no cause.
_FINALIZER_OUTCOME_STATES = frozenset({
    "validation_failed", "finalize_failed", "scope_rejected", "promotion_conflict",
})

_UNCLASSIFIED = "unclassified"

_PROVIDER_TIMEOUT = "provider_timeout"
_RATE_LIMITED = "rate_limited"
# The VS Code LM bridge's machine-generated timeout reason (see process_launcher).
_BRIDGE_TIMEOUT_REASON = "vscode_lm_response_timeout"
# Timeout EVENT phrases only: a bare "timeout" also matches timeout_ms/timeout_phase fields.
# Identifier-like forms (bare "timedout", httpx "ReadTimeout", "Gateway/Request timeout") stop
# counting when they are a key echoing a number or boolean: "timedOut: false", "readTimeout=30".
_TIMEOUT_KEY_ECHO = r"""(?!["']?\s*[:=]\s*["']?(?:\d|true\b|false\b))"""
_PROVIDER_TIMEOUT_PROSE = re.compile(
    r"(?<![A-Za-z0-9_])(?:timed[ -]out|e(?:socket)?timedout|[a-z]*timeout(?:error|exception)"
    r"|timeout(?: of \d+ ?m?s)? exceeded"
    r"|(?:timedout|(?:read|connect|write|pool)timeout|(?:gateway|request) time-?out)"
    rf"{_TIMEOUT_KEY_ECHO}"
    rf"|{_BRIDGE_TIMEOUT_REASON})(?![A-Za-z0-9_])",
    re.I,
)

# NF-2026-00622 V7 rework: a regex that tries to spot-and-redact secrets
# inside free provider text is provably bypassable -- quoted JSON
# (`{"password": "x"}`), a Python repr (`{'authorization': 'Bearer x'}`), or
# any other shape the pattern author did not anticipate all sail through as
# plain unmatched text. The fix is not a wider regex: it is to never let any
# byte of caller-supplied text (``error``/stdout/stderr) become durable
# diagnostic content at all. Text is inspected transiently, here, only to
# pick one fixed code from this closed vocabulary; the text itself is
# discarded. A diagnostic can therefore never contain a secret in any shape,
# because it is built exclusively from these code words plus small
# system-owned numeric metadata (exit_code, an http status pulled from a
# launcher-owned ``http_status=NNN`` token) -- never a copied substring.

# WHOLE-TOKEN MATCHING is the one recognition primitive every closed vocabulary
# in this module shares. A literal this repository MINTED is recognised only when
# it is delimited by the separators these strings are actually built from (``:``
# ``|`` ``=`` whitespace) or by a string boundary, and what is returned is always
# the module's own element rather than a slice of the scanned text. Case-exact on
# purpose: a near-miss (``NOT_PROCESSING``, ``xnot_processing``,
# ``not_processing_soon``) must match nothing at all.
def _whole_token_pattern(token: str) -> re.Pattern[str]:
    return re.compile(r"(?:\A|[^0-9A-Za-z_])" + re.escape(token) + r"(?:\Z|[^0-9A-Za-z_])")


# --------------------------------------------------------------------------- #
# LAUNCHER-OWNED VS CODE LM TURN-FAILURE CODES (NF-2026-01018, audit B1).
#
# WHAT WAS MEASURED. Of all 141 non-zero worker exits recorded under
# ``.aiworkhub/runtime/process_logs/processes`` on 2026-09-26, 64 -- the single
# largest bucket -- were VS Code LM turn failures. Every one of them reached
# this module as ``vscode_lm_request_failed:<code>:diagnostics={...}``, the
# ``RuntimeError`` ``vscode_lm_worker.py`` raises from the bridge response's own
# ``error`` field, and every one of them was durably filed as ``runtime_error``
# because the catch-all below matches the bare word ``error`` and fires on the
# exception NAME. 24 ``semantic_edit_stage_required``, 11 ``agent_turn_limit``,
# 5 ``quality_review_submit_required``, 4 ``finalization_limit``, 3
# ``tool_not_allowed``, 2 ``text_response_too_large``, 1 each
# ``request_cancelled`` / ``text_protocol_invalid_json`` -- eight distinct,
# fully actionable diagnoses, recorded as "something threw".
#
# WHY THESE BELONG IN A VOCABULARY AND NOT IN A HEURISTIC. These are not
# provider prose. Each is a program constant minted by AIWorkHub's own VS Code
# extension (``vscode-extension/extension.js``, through its single
# ``vscodeLmProtocolFailure`` mint plus its corrective tool results) or by its
# own worker (``src/aiworkhub/vscode_lm_worker.py``'s edit-response and
# terminal-decision refusals). The list below is taken from those literals
# rather than from the measured tail, so a code that has simply not failed yet
# is recognised the first time it does.
#
# WHY THIS IS STILL SECRET-SAFE. Identical to ``_CONTROL_PLANE_REASONS`` below:
# recognition is a whole-token match against a fixed literal, and the value that
# travels is the tuple's own element. A token can be selected from caller text,
# never synthesised out of it, so the no-copy invariant documented above is
# unchanged -- and the ``diagnostics={...}`` blob the wrapper carries (paths,
# counts, protocol trace) is scanned transiently and never copied.
#
# ORDER IS PRIORITY, AND THE WRAPPER IS LAST. ``vscode_lm_request_failed`` is
# the envelope; the code it wraps is the diagnosis. Listing the wrapper strictly
# after every code is what makes the specific cause win, exactly as
# ``finalizer_retries_exhausted`` is ordered last in the control-plane tuple.
#
# HONEST CAVEAT, recorded for the same reason the control-plane note records
# its own: this sink cannot tell a code AIWorkHub minted from one a worker
# echoed into its stdout. The consequence of a spoof here is the conservative
# one -- candidate rework, no relaunch, no credential hold -- and closing it
# belongs at the mint site, not here.
_VSCODE_LM_CODE_PREFIX = "vscode_lm_"

# THE MODEL'S OWN TURN BEHAVIOUR was refused: it skipped the mandated semantic
# edit stage, burned its turn or finalization budget without progress, called a
# tool it was not allowed, answered outside the text protocol, or returned an
# edit response the worker could not apply. These are the codes this card
# places as candidate defects.
_VSCODE_LM_BEHAVIOUR_CODES: tuple[str, ...] = (
    # vscode-extension/extension.js -- ``vscodeLmProtocolFailure`` and the
    # corrective ``{ ok: false, error: ... }`` tool results.
    "vscode_lm_semantic_edit_stage_required",
    "vscode_lm_semantic_edit_no_progress",
    "vscode_lm_source_graph_no_progress",
    "vscode_lm_source_graph_not_acknowledged",
    "vscode_lm_source_graph_duplicate",
    "vscode_lm_agent_turn_limit",
    "vscode_lm_finalization_limit",
    "vscode_lm_finalization_nonprogress",
    "vscode_lm_finalization_tool_violation",
    "vscode_lm_authority_gate_violation",
    "vscode_lm_quality_review_submit_required",
    "vscode_lm_tool_not_allowed",
    "vscode_lm_tool_input_invalid",
    "vscode_lm_tool_input_too_large",
    "vscode_lm_text_protocol_invalid_json",
    "vscode_lm_text_protocol_ambiguous_json",
    "vscode_lm_text_protocol_invalid_object",
    "vscode_lm_text_protocol_schema_mismatch",
    "vscode_lm_text_response_too_large",
    # src/aiworkhub/vscode_lm_worker.py -- the edit response the model returned
    # could not be applied to the worktree.
    "vscode_lm_edit_fidelity_rejected",
    "vscode_lm_edit_response_create_exists",
    "vscode_lm_edit_response_create_invalid",
    "vscode_lm_edit_response_duplicate_path",
    "vscode_lm_edit_response_edit_invalid",
    "vscode_lm_edit_response_edit_target_invalid",
    "vscode_lm_edit_response_files_invalid",
    "vscode_lm_edit_response_file_invalid",
    "vscode_lm_edit_response_file_too_large",
    "vscode_lm_edit_response_hash_invalid",
    "vscode_lm_edit_response_invalid_json",
    "vscode_lm_edit_response_replacements_invalid",
    "vscode_lm_edit_response_schema_mismatch",
    "vscode_lm_edit_response_stale_hash",
    "vscode_lm_edit_response_unsupported_top_level",
    "vscode_lm_edit_response_v2_path_count_exceeded",
    "vscode_lm_edit_response_v2_shape_invalid",
    "vscode_lm_output_out_of_scope",
    "vscode_lm_semantic_edit_invalid",
    "vscode_lm_semantic_edit_ranges_invalid",
    "vscode_lm_semantic_edit_rejected",
)

# THE TRANSPORT OR THE HOST failed, or the request itself was refused before the
# model's behaviour was ever in question: a cancellation, an unavailable MCP
# host, a request/response identity or schema mismatch, an expired deadline.
# Recognised so the diagnosis survives, and deliberately left UNPLACED by the
# disposition taxonomy below -- none of them says whether the work was wrong.
#
# ``vscode_lm_response_timeout`` is deliberately absent: it is
# ``_BRIDGE_TIMEOUT_REASON`` above and already classifies as ``provider_timeout``
# off its typed envelope, which is the stronger statement.
_VSCODE_LM_TRANSPORT_CODES: tuple[str, ...] = (
    "vscode_lm_request_cancelled",
    "vscode_lm_mcp_unavailable",
    "vscode_lm_quality_review_submit_runtime_unavailable",
    "vscode_lm_request_expired",
    "vscode_lm_request_schema_mismatch",
    "vscode_lm_request_id_invalid",
    "vscode_lm_request_kind_invalid",
    "vscode_lm_response_schema_mismatch",
    "vscode_lm_response_identity_mismatch",
    "vscode_lm_response_repo_identity_mismatch",
    "vscode_lm_response_path_invalid",
    "vscode_lm_response_too_large",
    "vscode_lm_progress_path_invalid",
    "vscode_lm_repo_id_mismatch",
    "vscode_lm_repo_root_mismatch",
    "vscode_lm_target_window_id_invalid",
    "vscode_lm_target_window_mismatch",
    "vscode_lm_model_mismatch",
    "vscode_lm_prompt_missing",
    "vscode_lm_workspace_shape_invalid",
    "vscode_lm_workspace_request_mismatch",
    "vscode_lm_allowed_writes_invalid",
    "vscode_lm_cancel_token_invalid",
    "vscode_lm_cancel_path_invalid",
    "vscode_lm_cancel_decision_identity_changed",
    "vscode_lm_cancel_decision_identity_mismatch",
    "vscode_lm_cancel_decision_contract_mismatch",
    "vscode_lm_cancel_decision_persistent_invalid_json",
    "vscode_lm_initial_source_graph_request_invalid",
    "vscode_lm_initial_source_graph_result_invalid",
    "vscode_lm_terminal_decision_missing",
    "vscode_lm_terminal_decision_path_mismatch",
    "vscode_lm_terminal_decision_action_invalid",
)

# ``vscode_lm_worker.py:1412``: ``f"vscode_lm_request_failed:{response['error']}"``.
# The wrapper names only "the bridge turn failed"; what it wraps names why.
_VSCODE_LM_REQUEST_FAILED = "vscode_lm_request_failed"

# NF-2026-02107: the wrapper names only "the bridge turn failed", and an editor
# host's expired login arrives inside it. This module's own constant replaces
# the host's sentence so the diagnosis survives the no-copy rule above. Only the
# host-owned body right after the wrapper counts: the ``:diagnostics=`` blob
# carries a preview of model text and is never evidence about a credential.
VSCODE_LM_CREDENTIAL_REJECTED = "vscode_lm_credential_rejected"
_VSCODE_LM_CREDENTIAL_ENVELOPE = re.compile(
    r"\A(?:(?:(?!:diagnostics=)[\s\S])*?[^0-9A-Za-z_])?" + _VSCODE_LM_REQUEST_FAILED + r":"
    r"(?:(?!:diagnostics=)[^\r\n]){0,512}?"
    r"(?:token[\s_]+expired|expired[\s_]+token|incorrect[\s_]+token"
    r"|token[\s_]+(?:is[\s_]+)?(?:invalid|incorrect)|authenticat(?:ion|e|ing))",
    re.IGNORECASE,
)

_VSCODE_LM_CODES: tuple[str, ...] = (
    _VSCODE_LM_BEHAVIOUR_CODES
    + _VSCODE_LM_TRANSPORT_CODES
    + (VSCODE_LM_CREDENTIAL_REJECTED, _VSCODE_LM_REQUEST_FAILED)
)

# --------------------------------------------------------------------------- #
# SANDBOX FILESYSTEM DENIAL (NF-2026-01018, audit B1). The second and third
# measured buckets, 49 of the 141 non-zero exits between them:
#
#   * 22 Bun stderr ``EPERM: operation not permitted, realpath <home>\.local\state``
#     (grok/kilo running inside an AppContainer), and 14 Windows
#     ``Access is denied. (os error 5)`` (codex canonicalising a ``CODEX_HOME``
#     whose directory the container cannot reach). An OS refused a filesystem
#     operation. ``sandbox_filesystem_denied``.
#   * 13 supervisor ``AppContainerError:filesystem_grant_failed: write DACL <path>``
#     (11 with ``exit_code=126``, spawn phase ``child_spawn``) -- the launcher's
#     own abort, minted as ``windows_appcontainer.AppContainerReason``'s
#     ``FILESYSTEM_GRANT_FAILED`` and named (not imported) here for the same
#     reason ``_PROVIDER_REFUSAL_REASONS`` is. ``sandbox_filesystem_grant_failed``.
#
# BOTH SIT AHEAD OF ``auth_forbidden``, which is where they used to land or,
# worse, fall through to ``runtime_error``. Neither is a credential fact, and
# calling a container misconfiguration an authorization refusal points every
# reader at the wrong system.
#
# THE TWO ARE NOT THE SAME KIND OF EVIDENCE, and only one of them may place a
# card. ``sandbox_filesystem_grant_failed`` is a whole-token match on a literal
# THE LAUNCHER MINTED about its own abort, so it is an assertion by this
# repository. ``sandbox_filesystem_denied`` is a PROSE match over
# worker-controlled stderr, so it is a description and nothing more: it is
# recognised, and deliberately absent from ``REASON_DISPOSITION`` and
# ``_REASON_CAUSE``. See the note beside ``_SANDBOX_REASONS`` for what placing it
# would have cost.
#
# BARE ``permission denied`` IS DELIBERATELY NOT HERE. It is also the strerror
# an HTTP/provider refusal prints, ``auth_forbidden`` has owned it since
# NF-2026-00326, and ``test_ordinary_permission_denied_stays_auth_forbidden``
# pins that. Every phrase admitted below names an errno, a Python exception
# type, or a Windows error NUMBER -- forms provider prose does not use.
_SANDBOX_FILESYSTEM_GRANT_FAILED = "sandbox_filesystem_grant_failed"
_SANDBOX_FILESYSTEM_DENIED = "sandbox_filesystem_denied"
# The RECOGNISED sandbox vocabulary: both codes, because both deserve a name
# instead of ``runtime_error``. The PLACED subset is ``_SANDBOX_REASONS`` further
# down, and it is deliberately the smaller of the two.
_SANDBOX_CODES: tuple[str, ...] = (
    _SANDBOX_FILESYSTEM_GRANT_FAILED,
    _SANDBOX_FILESYSTEM_DENIED,
)
# The validation-lane refusal is minted by this repository (worker_workspace)
# about its own refusal, so it is a whole-token assertion, not prose, and it
# sits ahead of auth_forbidden.
_VALIDATION_LANE_FORBIDDEN = "validation_lane_forbidden"
# NF-2026-02480: the workspace seeder's own refusals (``symlink_seed_forbidden:<path>``,
# ``non_regular_seed_forbidden:<path>``) -- a workspace fact, never a credential one.
_WORKSPACE_SEED_FORBIDDEN = "workspace_seed_forbidden"
# NF-2026-03251: ``worker_workspace_ext.TRACKED_LISTING_FAILED`` -- named, not
# imported, like the other launcher-minted literals; a test asserts they are equal.
_TRACKED_LISTING_FAILED = "tracked_listing_failed"

# ``windows_appcontainer.AppContainerReason.FILESYSTEM_GRANT_FAILED``, reached
# here inside the launcher-minted ``AppContainerError:<reason>: <detail>``.
_FILESYSTEM_GRANT_FAILED_REASON = "filesystem_grant_failed"
# NF-2026-02828: the launcher's own pre-spawn refusal of a launcher-set home or
# temp path no modify grant covers, ``appcontainer_path_unreachable:<KEY>`` --
# ``AppContainerReason.PATH_UNREACHABLE`` and ``LAUNCHER_PATH_ENV_KEYS``, named
# (not imported) like the reason above; a test asserts they are identical. The
# same missing-grant fact as ``filesystem_grant_failed``, so the same code.
APPCONTAINER_PATH_UNREACHABLE = "appcontainer_path_unreachable"
APPCONTAINER_PATH_UNREACHABLE_KEYS: tuple[str, ...] = (
    "HOME",
    "USERPROFILE",
    "TMP",
    "TEMP",
    "CODEX_HOME",
)

_OS_FILESYSTEM_DENIAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:eperm|eacces|permissionerror)(?![A-Za-z0-9_])"
    r"|operation not permitted"
    r"|\[errno 13\]"
    r"|(?<![A-Za-z0-9_])os error 5(?![0-9])",
    re.I,
)

_SIGNATURES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (
        _VSCODE_LM_CREDENTIAL_ENVELOPE
        if code == VSCODE_LM_CREDENTIAL_REJECTED
        else _whole_token_pattern(code),
        code,
    )
    for code in _VSCODE_LM_CODES
) + (
    (_whole_token_pattern(_FILESYSTEM_GRANT_FAILED_REASON), _SANDBOX_FILESYSTEM_GRANT_FAILED),
    # NF-2026-02828: one whole token per key, so ``...:HOMEX`` never matches.
    *(
        (
            _whole_token_pattern(f"{APPCONTAINER_PATH_UNREACHABLE}:{key}"),
            _SANDBOX_FILESYSTEM_GRANT_FAILED,
        )
        for key in APPCONTAINER_PATH_UNREACHABLE_KEYS
    ),
    (_OS_FILESYSTEM_DENIAL, _SANDBOX_FILESYSTEM_DENIED),
    (_whole_token_pattern("vscode_lm_in_process_validation_adapter_forbidden"), _VALIDATION_LANE_FORBIDDEN),
    # NF-2026-02480: repository-minted seed refusals contain ``forbidden``, so
    # they must outrank the ``auth_forbidden`` substring match below.
    (_whole_token_pattern("symlink_seed_forbidden"), _WORKSPACE_SEED_FORBIDDEN),
    (_whole_token_pattern("non_regular_seed_forbidden"), _WORKSPACE_SEED_FORBIDDEN),
    # NF-2026-02924: ``worker_workspace`` / ``python_import_closure`` refusals.
    (_whole_token_pattern("symlink_path_component_forbidden"), _WORKSPACE_SEED_FORBIDDEN),
    (_whole_token_pattern("path_escapes_workspace"), _WORKSPACE_SEED_FORBIDDEN),
    # NF-2026-03251: the seeder's own failed-listing refusal.  Its message carries a
    # git stderr tail (``fatal:``, ``Permission denied``), so it must outrank the
    # ``forbidden|permission denied`` and catch-all prose signatures below.
    (_whole_token_pattern(_TRACKED_LISTING_FAILED), _TRACKED_LISTING_FAILED),
    (re.compile(r"invalid credential|re-?authenticat", re.I), "auth_invalid_credential"),
    (re.compile(r"cause_not_distinguished", re.I), "auth_cause_not_distinguished"),
    (re.compile(r"unauthoriz", re.I), "auth_unauthorized"),
    (re.compile(r"forbidden|permission denied", re.I), "auth_forbidden"),
    (re.compile(r"rate.?limit|too many requests|\bquota\b", re.I), _RATE_LIMITED),
    (re.compile(r"out of memory|\boom\b", re.I), "resource_exhausted"),
    (re.compile(r"missing required output artifact", re.I), "missing_output_artifact"),
    (
        re.compile(r"heartbeat_lease_and_recovery_grace_exceeded", re.I),
        "liveness_lost",
    ),
    (re.compile(r"connection refused|econnrefused", re.I), "connection_refused"),
    (_PROVIDER_TIMEOUT_PROSE, _PROVIDER_TIMEOUT),
    (re.compile(r"provider[ _]refused", re.I), "provider_refused"),
    (re.compile(r"traceback|exception|error|fatal", re.I), "runtime_error"),
)

# NF-2026-00427: the one list of network transport error codes, read both from
# a result sentence (below) and from a structured error field (``_harvest_provider_event``).
_NETWORK_TRANSPORT_CODES: tuple[str, ...] = (
    "ENOTFOUND", "EAI_AGAIN", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "ENETUNREACH",
)
_PROVIDER_UNREACHABLE_RESULT_RE = re.compile(
    r"\b(?:" + "|".join(_NETWORK_TRANSPORT_CODES) + r")\b"
    r"|Can't reach the API server|Unable to connect to API",
    re.I,
)

# The VS Code LM block is the leading run of ``_SIGNATURES``; see
# ``_signature_code`` for why its length is the one number that block needs.
_VSCODE_LM_SIGNATURE_COUNT = len(_VSCODE_LM_CODES)

# Launcher-minted prefix: a writable attempt finalized with nothing changed.
PROVIDER_NO_EFFECT = "provider_no_effect"

# NF-2026-02655: launcher-minted prefix for a writable attempt whose worker filed
# an authenticated ``aiworkhub_worker_blocker_report``; the run ends blocked.
WORKER_BLOCKER_REPORTED = "worker_blocker_reported"

# NF-2026-01717 / NF-2026-02464: the claude CLI's stream-json init event reported an
# ``aiworkhub_worker*`` MCP server as ``failed`` (connect timeout under host load) and
# the attempt made no edit. Infrastructure, never candidate work; also the launcher's
# no-change finalization reason (``no_effect_failure_reason``).
WORKER_MCP_CONNECT_FAILED = "worker_mcp_connect_failed"

# NF-2026-01749: an opencode run whose text parts carry tool calls as plain-text XML
# and which made no structured tool call, so nothing executed.
PROVIDER_TEXT_TOOL_CALL_PROTOCOL = "provider_text_tool_call_protocol"

# The closed vocabulary of DETERMINISTIC CONTROL-PLANE REASONS: reason tokens
# minted by AIWorkHub's own code to state why the control plane refused or
# could not complete a state transition. They are not provider output and not
# exception text -- each is a program constant this repository writes, drawn
# from process_launcher's ``_FINALIZER_CARD_NOT_PROCESSING_REASONS`` plus the
# transition refusals ``mark_terminal_failure``/the finalizer report.
#
# WHY THIS EXISTS. ``_SIGNATURES`` above is a heuristic scan of UNTRUSTED
# provider text; its last entry matches the bare word ``error``. Every
# control-plane reason reaches ``terminal_event_authority`` embedded in a
# wrapper the finalizer builds around exception text -- e.g.
# ``finalizer_retries_exhausted:attempt=1:RuntimeError:...:not_processing`` --
# so the heuristic fired on ``RuntimeError`` and every such terminal event was
# recorded as ``runtime_error``: the module written to classify failures
# destroyed the one precise diagnosis it had. Naming these reasons in their
# own closed vocabulary, scanned first, is what keeps the diagnosis.
#
# WHY THIS IS STILL SECRET-SAFE. The no-copy invariant documented above is
# unchanged: ``_control_plane_code`` returns the module constant from this
# tuple, never a slice of the scanned text. Matching is a whole-token match
# against a fixed literal, so a token can only be recognised, never
# synthesised, from caller text -- an unrecognised string matches nothing here
# and falls through to sanitation exactly as before (fail-closed). This is an
# allowlist, deliberately, and not a "does this look safe" heuristic: a
# heuristic admitting unknown shapes is a secret-leak surface, an allowlist of
# constants cannot be one.
#
# ORDER IS PRIORITY, AND THE LAST ENTRY IS THE OUTERMOST WRAPPER. The finalizer
# nests reasons: ``finalizer_retries_exhausted:<exception text>:finalize_abandoned
# :<cause>``. A wrapper token names only "this machinery gave up"; the cause it
# wraps names *why*. Listing every wrapper strictly after every cause is what
# makes ``_control_plane_code`` return the innermost known reason, and
# ``test_every_control_plane_reason_survives_the_wrapper`` -- parametrized off
# this tuple, against a wrapper that always contains
# ``finalizer_retries_exhausted`` -- is the standing proof that no wrapper ever
# outranks a cause.
_CONTROL_PLANE_REASONS: tuple[str, ...] = (
    # process_launcher._FINALIZER_CARD_NOT_PROCESSING_REASONS -- the target
    # card can no longer be moved by this finalizer (archived/deleted/
    # reclaimed), which is exactly the dead end ``finalize_abandoned`` names.
    "not_processing",
    "not_claimed",
    "task_not_found",
    "claim_owner_mismatch",
    "runner_mismatch",
    "launch_request_mismatch",
    # The finalizer had no task/runner identity to transition at all.
    "request_identity_missing",
    # A losing race against another terminal writer: retryable, and the
    # reason the retry is kept rather than abandoned.
    "terminal_failure_transition_conflict",
    # ------------------------------------------------------------------ #
    # Mandatory-output validation refusals, minted per failing path by
    # ``validate_required_outputs`` (worker_workspace.py:5541-5552, and the
    # identical fallback at process_launcher.py:298-309) as the
    # ``legacy_error_codes`` entries inside one ``required_output_mismatch``
    # diagnostic. Same species as the transition refusals above: each is a
    # literal this repository writes to state why IT refused to promote the
    # attempt -- not provider output, not exception text.
    #
    # They matter because the mismatch diagnostic embeds a JSON object whose
    # key ``legacy_error_codes`` contains the substring ``error``, so
    # ``_SIGNATURES``' catch-all fired on the classifier's OWN structured
    # evidence and every mandatory-output failure was durably recorded as
    # ``runtime_error`` -- the single most reworkable failure class in the
    # system, filed as "something threw".
    #
    # Specific-before-general: the per-path reason outranks the
    # ``required_output_mismatch`` envelope that carries it. (The
    # whole-token matcher already stops ``required_output_unchanged`` from
    # matching inside ``required_output_unchanged_parent_mismatch`` -- ``_``
    # is a word character -- so these two cannot cross-match either way.)
    "required_output_unchanged_parent_mismatch",
    "required_output_unchanged",
    "required_output_zero_bytes",
    "required_output_symlink",
    "required_output_no_matches",
    "required_output_missing",
    "required_output_invalid",
    "required_output_mismatch",
    # ------------------------------------------------------------------ #
    # Supervisor-status and reconciliation terminal-transition refusals.
    # Same species as the groups above: each is a literal this repository
    # writes to state why IT could not complete a terminal transition. Each
    # reaches ``terminal_event_authority`` inside a string whose tail trips
    # ``_SIGNATURES``' catch-all (a ``RuntimeError`` name, or the bare word
    # ``error``), so until they are named here every one of them decayed to
    # ``runtime_error``/``unclassified``.
    #
    # ``token_budget_exceeded`` -- the FSM's own terminal substatus constant
    #   (task_fsm.py:118,133,155,178,210; task_store.py:3188,3724;
    #   callback_bridge.py:86; callback_store.py:561). The supervisor no
    #   longer authorizes a token budget, so a legacy packet still carrying
    #   it is infrastructure failure (process_launcher.py:11175-11178) -- but
    #   the reason must survive to name WHICH stale packet shape was seen.
    # ``supervisor_incomplete`` -- process_launcher.py:11215-11217,
    #   ``f"supervisor_incomplete:state={detail}:rc={supervisor_returncode}"``:
    #   the launcher's verdict when a supervisor status is missing, stale, or
    #   names a state it does not recognise.
    # ``claim_ownership_lost`` -- process_launcher.py:9883, 9886, 9893.
    #   Only the constant prefix is admitted; the ``:claimed_by=``/``:state=``
    #   tails are card data and are never returned.
    # ``write_gate_closed_during_reconciliation`` -- process_launcher.py:11456,
    #   a bare literal assignment with no interpolation at all.
    #
    # ORDER, AND ONE HONEST CAVEAT. Cause-before-envelope is kept, so a legacy
    # packet is diagnosed by the stale state it carries rather than by the
    # generic ``supervisor_incomplete`` envelope that wraps it. Note though
    # that this envelope's ``state={detail}`` slot is filled from
    # ``supervisor_status["state"]`` (process_launcher.py:11214) -- JSON
    # written by an external supervisor process, an OPEN vocabulary. That is
    # still not a leak (``_control_plane_code`` returns this tuple's own
    # constant and copies no byte), but a corrupt supervisor status CAN steer
    # WHICH constant is reported by writing an allowlisted token into its
    # ``state`` field -- ``supervisor_incomplete:state=not_processing``
    # already resolves to ``not_processing`` off group one, whatever this
    # group's internal order. The sink cannot tell a reason AIWorkHub minted
    # from one a supervisor echoed back at it; closing that is a mint-site
    # concern, not a sink-side one.
    "token_budget_exceeded",
    "supervisor_incomplete",
    "claim_ownership_lost",
    "write_gate_closed_during_reconciliation",
    # ------------------------------------------------------------------ #
    # The isolated finalizer's own two early-return refusals. Each reaches
    # this sink as ``<constant>:{exc}`` -- a literal this repository writes,
    # wrapped around an exception tail it does not -- so the catch-all
    # ``traceback|exception|error|fatal`` signature claimed both and every
    # occurrence was durably filed as ``finalize_failed:runtime_error``:
    # "something threw", for two refusals that state precisely what happened.
    # The tail stays caller text and is still never copied; only the prefix
    # is recognised.
    #
    # ``review_workspace_quarantine_failed`` -- process_launcher.py:10684, the
    #   review workspace could not be quarantined after an integrity refusal.
    # ``metadata_invalid`` -- process_launcher.py:10826, the request metadata
    #   file could not be read or parsed, so there is no identity to finalize.
    "review_workspace_quarantine_failed",
    "metadata_invalid",
    # Typed sandbox SemLock denial (NF-2026-00720). Named here so a
    # ``permission denied`` tail cannot win ``auth_forbidden`` for posix_shm
    # or named_semaphore backends.
    "validation_unsupported_in_sandbox",
    # NF-2026-02480: ``validation_failed:validation_hung`` -- the validation
    # lane's own stall verdict (``failure_class`` on a stalled row). No prose
    # signature matches it, so it was filed ``unclassified:exit_code=0``.
    "validation_hung",
    # Toolchain-authority receipt refusals (NF-2026-01346): bare literals from
    # ``toolchain_authority._verified_receipt_snapshot`` and worker_workspace's
    # ``_authority_receipt_fact``/``_verify_authority_receipt_executable``,
    # raised before (or instead of) any declared command running.
    # No ``_SIGNATURES`` entry matches them, so a replay refused here was filed
    # ``finalize_failed:unclassified:exit_code=0`` with the reason visible only
    # in the attempt evidence.
    #
    # NF-2026-02546: ``toolchain_authority.reverify_cache_identity_drift``
    # wraps a path/registry/metadata/card-identity receipt drift seen at first
    # finalization as ``receipt_refresh_required:<code>`` -- a
    # ``retry_finalization`` case, not a candidate failure. It precedes the
    # bare codes so the wrapped code it carries cannot win first.
    "receipt_refresh_required",
    "validation_toolchain_authority_secret_unavailable",
    "validation_toolchain_authority_receipt_schema",
    "validation_toolchain_authority_receipt_repository_mismatch",
    "validation_toolchain_authority_receipt_path_mismatch",
    "validation_toolchain_authority_receipt_registry_fingerprint_mismatch",
    "validation_toolchain_authority_receipt_repository_fingerprint_mismatch",
    "validation_toolchain_authority_receipt_request_id_mismatch",
    "validation_toolchain_authority_receipt_card_identity_mismatch",
    "validation_toolchain_authority_receipt_cache_identity_mismatch",
    "validation_toolchain_authority_receipt_mac_mismatch",
    "validation_toolchain_authority_receipt_malformed",
    "validation_toolchain_authority_receipt_digest_mismatch",
    "validation_toolchain_authority_executable_identity_drift",
    "validation_toolchain_authority_executable_missing",
    "validation_toolchain_authority_executable_unreceipted",
    # ``process_launcher_validation.py``'s ``validation_route_kwargs`` raises
    # this cause when the recorded sandbox backend drifted; naming it here
    # keeps the refusal out of ``unclassified`` (NF-2026-01346).
    "validation_route_backend_mismatch",
    # worker_workspace.py ``_isolated_worktree_base_oid`` /
    # ``_verified_worktree_admin_dir`` (NF-2026-01621): finalize refused because
    # the review worktree marker was gone; previously filed as ``unclassified``.
    "worktree_is_not_detached_and_isolated",
    PROVIDER_NO_EFFECT,
    PROVIDER_TEXT_TOOL_CALL_PROTOCOL,
    WORKER_BLOCKER_REPORTED,
    # worker_workspace.py:7481 mints ``"validation_exec_scratch_unavailable:" +
    # ";".join(tried)`` (NF-2026-01871); previously filed as ``unclassified``.
    "validation_exec_scratch_unavailable",
    # db_writer.py mints ``"write_lease_timeout:task_queue.sqlite:waited_ms=..."``
    # (NF-2026-01912); retryable via aiworkhub_agent_retry_finalization.
    "write_lease_timeout",
    # ------------------------------------------------------------------ #
    # WRAPPERS ONLY BELOW THIS LINE -- see the ordering note above.
    #
    # ``process_launcher.py:10345``: ``"finalizer_retries_exhausted:" +
    # "|".join(errors)``, each entry ``f"attempt={n}:{type(exc).__name__}:{exc}"``.
    # The literal prefix is minted by this repository; the ``{exc}`` tails are
    # not, and are exactly why the generic ``exception|error`` heuristic used
    # to win here. Recognising the prefix keeps the one fact the wrapper
    # actually carries -- the isolated finalizer exhausted its retry budget --
    # for the case where nothing more specific is present. Last, always.
    "finalizer_retries_exhausted",
)

# WHAT IS DELIBERATELY *NOT* IN THIS VOCABULARY: the structured evidence that
# travels with a mandatory-output failure. ``validate_required_outputs`` raises
# ``"required_output_mismatch:" + json.dumps({...,"unchanged_mandatory_outputs":
# ["out/result.json"],...})``, and that path list is the actionable half of the
# diagnosis -- it names which declared outputs the attempt failed to change.
#
# It is not admitted here, and ``error`` keeps its constant
# ``<failure_kind>:<code>[:http_status=NNN][:exit_code=N]`` shape, because a
# path is DATA and this tuple is a VOCABULARY. The distinction is not
# stylistic. ``required_outputs`` may be a glob, so the filename the validator
# reports back can be chosen by the worker -- ``out/AKIAIOSFODNN7EXAMPLE.json``
# is a legal filename -- and no character grammar separates that from a benign
# path: every credential shape that matters fits inside ``[A-Za-z0-9._/-]``.
# "Validate the shape, then copy it" is the same bypassable heuristic the
# module docstring above rejects, wearing a schema. An allowlist of constants
# is provably leak-free; an allowlist of *shapes* over caller-influenced bytes
# is not, and the difference is the whole invariant.
#
# The provable version, if the evidence is wanted durably, is a re-mint rather
# than a copy: emit only entries that exactly match the card's own declared
# ``required_outputs`` (card content, manager-authored, already durable), and
# reduce anything a glob discovered to the declared pattern plus a count -- in
# a separate field with its own validated schema, never inside ``error``.
# ``terminal_event_authority`` is not given the declared set, so that belongs
# to the caller in process_launcher.py, not to this module. Until it exists the
# reason travels and the paths do not: a missing detail is a bug, a copied byte
# is a breach.

# Whole-token match only, through the one primitive defined above: a reason must
# be delimited by the separators these control-plane strings are actually built
# from (``:`` ``|`` ``=`` whitespace) or by a string boundary, so ``not_claimed``
# can never be matched inside a longer unrelated word. Compiled once, in priority
# order. Two hand-rolled copies of that expression are how the VS Code LM and
# sandbox vocabularies would have drifted from this one (NF-2026-01018).
_CONTROL_PLANE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (_whole_token_pattern(t), t) for t in _CONTROL_PLANE_REASONS
)


def _control_plane_code(text: str) -> str | None:
    """Return the module's own constant for the first control-plane reason
    present in ``text``, else ``None``.

    Never returns a substring of ``text``: the value is always the element of
    ``_CONTROL_PLANE_REASONS`` that matched, so no caller-supplied byte can
    reach a durable diagnostic through this path.
    """
    for pattern, reason in _CONTROL_PLANE_PATTERNS:
        if pattern.search(text):
            return reason
    return None


# Digits only -- the surrounding ``http_status=`` token is a launcher-owned
# format (see process_launcher._provider_auth_failure_from_output), and a
# bare 3-digit capture can never itself carry secret material.
_HTTP_STATUS = re.compile(r"\bhttp_status=(\d{3})\b")

# A real process exit code never exceeds this magnitude; anything larger is
# not process-exit metadata, so it is treated the same as any other invalid
# shape (NF-2026-00622 V7 rework-of-rework: boundary-hardening finding).
_EXIT_CODE_BOUND = 2**31 - 1


def normalize_exit_code(value: Any) -> int | None:
    """Coerce untrusted supervisor/status ``exit_code`` metadata to a safe,
    bounded ``int`` or ``None``.

    ``supervisor_status`` is a JSON file the finalizer reads back from an
    external supervisor process, so its ``exit_code`` field carries no type
    guarantee at all -- a secret-bearing string, a bool, a float, a
    dict/list, or an out-of-range magnitude must never reach diagnostic/error
    formatting or a durable ``exit_code`` field as attacker-controlled
    content. Only a genuine ``int`` (``bool`` is deliberately excluded even
    though it is an ``int`` subclass) within a sane bounded magnitude is
    trusted; every other shape normalizes to ``None``, which classifies as an
    invalid/closed state rather than silently formatting the raw value.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if abs(value) > _EXIT_CODE_BOUND:
        return None
    return value


def _frame_payload(line: str) -> str:
    payload = line.strip()
    return payload[5:].strip() if payload.startswith("data:") else payload


def _json_event(line: str) -> dict[str, Any] | None:
    stripped = _frame_payload(line)
    if not stripped.startswith("{"):
        return None
    try:
        event = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return event if isinstance(event, dict) else None


_UNESCAPED_QUOTE = re.compile(r'(?<!\\)(?:\\\\)*"')
_JSON_STRUCTURE = re.compile(r"[\s\[\]{}:,]+")
_JSON_NUMBER_PIECE = re.compile(r"[+-]?\d*(?:\.\d*)?(?:[eE][+-]?\d*)?")
_JSON_LITERALS = ("true", "false", "null")


def _json_structure_only(text: str) -> bool:
    """Only JSON structure and scalars, either of which the cut may have clipped."""
    return all(
        _JSON_NUMBER_PIECE.fullmatch(token) or any(token in word for word in _JSON_LITERALS)
        for token in _JSON_STRUCTURE.split(text)
        if token
    )


def _json_fragment(line: str) -> bool:
    """A line cut out of a JSON record: outside its strings only structure, inside model text."""
    parts = _UNESCAPED_QUOTE.split(_frame_payload(line))
    # Quotes alternate string and structure, and a cut can land in either: try both alignments.
    return len(parts) > 1 and any(
        all(map(_json_structure_only, parts[start::2])) for start in (0, 1)
    )


def _timeout_event(event: dict[str, Any], *, prose: bool) -> bool:
    """Timeout evidence from one JSON line's typed fields; key names never count."""
    kind = str(event.get("type") or "").strip().lower()
    subtype = str(event.get("subtype") or "").strip().lower()
    failed_result = kind == "result" and event.get("is_error") is True
    error = event.get("error")
    if (
        failed_result
        and subtype == "error"
        and str(error or "").strip() == _BRIDGE_TIMEOUT_REASON
    ):
        return True
    # A CLI's own failure lines; assistant/user lines carry model or tool text and never count.
    cli_failure = failed_result or kind in _PROVIDER_OWNED_MESSAGE_TYPES
    if not prose or not (cli_failure or (kind == "system" and subtype == "error")):
        return False
    narration = [event.get("message"), event.get("result"), error]
    if isinstance(error, dict):
        narration.append(error.get("message"))
    return any(
        isinstance(text, str) and _PROVIDER_TIMEOUT_PROSE.search(text) is not None
        for text in narration
    )


def _provider_timeout_evidence(text: str, *, prose: bool) -> bool:
    """The typed bridge envelope always counts; phrases only when ``prose`` is allowed."""
    for line in text.splitlines():
        event = _json_event(line)
        if event is None:
            if prose and _PROVIDER_TIMEOUT_PROSE.search(line) and not _json_fragment(line):
                return True
        elif _timeout_event(event, prose=prose):
            return True
    return False


_RATE_LIMIT_EVENT = "rate_limit_event"
# A granted quota poll is telemetry; any other status, or none, is not exempt.
_RATE_LIMIT_HEADROOM_STATUSES = frozenset({"allowed", "allowed_warning"})


def _reports_rate_limit_headroom(line: str) -> bool:
    """A typed ``rate_limit_event`` whose own status says the request was allowed."""
    if _RATE_LIMIT_EVENT not in line:
        return False
    event = _json_event(line)
    if event is None or str(event.get("type") or "").strip().lower() != _RATE_LIMIT_EVENT:
        return False
    info = event.get("rate_limit_info")
    status = (info if isinstance(info, dict) else event).get("status")
    return isinstance(status, str) and status.strip().lower() in _RATE_LIMIT_HEADROOM_STATUSES


def _rate_limit_evidence(pattern: re.Pattern[str], text: str) -> bool:
    """A rate-limit phrase on any line except typed quota telemetry that reports headroom."""
    return any(
        pattern.search(line)
        for line in text.splitlines()
        if not _reports_rate_limit_headroom(line)
    )


def _signature_code(text: str, *, timeout_prose: bool = True) -> str | None:
    # Every VS Code LM code shares ``vscode_lm_``, so a text that does not
    # contain that prefix cannot match any pattern in that leading block:
    # skipping it is exactly equivalent to scanning it, and keeps the cost of
    # the common case -- a provider tail holding no launcher code at all -- at
    # what it was before the vocabulary was added (NF-2026-01018).
    entries = (
        _SIGNATURES if _VSCODE_LM_CODE_PREFIX in text
        else _SIGNATURES[_VSCODE_LM_SIGNATURE_COUNT:]
    )
    for pattern, code in entries:
        if code == _PROVIDER_TIMEOUT:
            if _provider_timeout_evidence(text, prose=timeout_prose):
                return code
        elif code == _RATE_LIMITED:
            if _rate_limit_evidence(pattern, text):
                return code
        elif pattern.search(text):
            return code
    return None


def _classify_evidence(
    *sources: str,
    control_plane: str = "",
    timeout_prose: bool = True,
    typed_timeout_sources: Sequence[str] = (),
) -> str:
    """Pick the first matching closed-vocabulary code across ``sources``, in order.

    Sources are scanned but never copied -- callers pass stderr before stdout
    before ``error`` so a specific provider signal always outranks the
    generic supervisor-wrapper string.

    ``control_plane`` is the AIWorkHub-minted ``error`` string (and only that
    string -- never a provider log tail). It is scanned first, against the
    closed ``_CONTROL_PLANE_REASONS`` vocabulary, so a deterministic reason
    this system minted about its own state transition is reported as itself
    instead of decaying into whichever provider heuristic its embedded
    exception text happens to trip (almost always ``runtime_error``). A
    control-plane refusal is why the terminal event exists at all, so it
    outranks provider text, which describes something that happened earlier
    and did not cause this outcome. Unrecognised text falls straight through
    to the provider signatures and, failing those, ``_UNCLASSIFIED``.

    ``timeout_prose`` gates the timeout-phrase heuristic; the typed bridge envelope always counts.
    ``typed_timeout_sources`` are provider streams read for that typed envelope alone.
    """
    if control_plane:
        code = _control_plane_code(control_plane)
        if code is not None:
            return code
    for source in typed_timeout_sources:
        if _provider_timeout_evidence(source, prose=False):
            return _PROVIDER_TIMEOUT
    for source in sources:
        if not source:
            continue
        code = _signature_code(source, timeout_prose=timeout_prose)
        if code is not None:
            return code
    return _UNCLASSIFIED


def _http_status(text: str) -> str | None:
    match = _HTTP_STATUS.search(text)
    return match.group(1) if match else None


def _assemble_diagnostic(
    failure_kind: str, *, code: str, exit_code: int | None, http_status: str | None,
) -> str:
    parts = [failure_kind, code]
    if http_status is not None:
        parts.append(f"http_status={http_status}")
    if exit_code is not None:
        parts.append(f"exit_code={exit_code}")
    return ":".join(parts)[:MAX_DIAGNOSTIC_CHARS]


def _open_nofollow_fd(path: str | Path | None) -> int | None:
    """Return an O_NOFOLLOW-guarded fd for ``path``, or None if missing, symlinked, or unopenable."""
    if not path:
        return None
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        return None
    flags = os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        return os.open(target, flags)
    except OSError:
        return None


def _read_log_tail(path: str | Path | None, *, max_bytes: int = MAX_TAIL_READ_BYTES) -> str:
    """Read up to ``max_bytes`` of whole lines from the end of ``path``, exactly once, transiently.

    The result is fed only to ``_classify_evidence`` for code selection and is
    never itself persisted, so a tail read landing mid-secret or mid-PEM-body
    carries no durability risk. A line the window cuts is dropped, not read: a
    JSON record cut open no longer parses, and its model or tool text would be
    scanned as if the provider had written it. Never raises on a missing,
    unreadable, or foreign-owned file -- absent log evidence must fall back to
    the generic supervisor error, not crash terminal finalization. Symlink-safe:
    a pre-open ``is_symlink`` check plus an O_NOFOLLOW-guarded open, since a log
    path can be replaced by a symlink to an arbitrary host file between
    process exit and terminal finalization reading it.
    """
    fd = _open_nofollow_fd(path)
    if fd is None:
        return ""
    try:
        with os.fdopen(fd, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            # The byte before the window says whether the window opens on a line boundary.
            handle.seek(max(0, start - 1))
            data = handle.read(max_bytes + 1)
    except OSError:
        return ""
    if start:
        data = data.partition(b"\n")[2]
    return data.decode("utf-8", errors="replace")


def classify_terminal_failure(
    *,
    state: str | None,
    exit_code: int | None,
    error: str | None,
    stdout_tail: str | None = None,
    stderr_tail: str | None = None,
    cancelled: bool = False,
) -> dict[str, Any]:
    """Classify one terminal event into a stable failure_kind + closed-vocabulary diagnostic.

    Computed exactly once at terminal finalization and persisted; later
    GC/retention overlay events must never recompute it. ``diagnostic`` is
    built only from a fixed code vocabulary plus ``exit_code``/``http_status``
    -- ``error``/``stdout_tail``/``stderr_tail`` are inspected transiently to
    pick a code and are never themselves written into it, so no shape of
    embedded secret (labelled, quoted JSON, Python repr, or anything else)
    can ever reach durable diagnostic state.

    ``launch_failed`` is classified on ``state`` alone, independent of
    ``exit_code``: a missing/malformed/stale supervisor status resolves
    ``exit_code`` to ``None`` even when the caller already found a stable
    provider auth-refusal reason in ``error``, and that verdict must never
    fall through to the no-failure default.
    """

    state_norm = str(state or "").strip().lower()
    exit_code = normalize_exit_code(exit_code)

    if cancelled or state_norm in _NO_VERDICT_STATES:
        return {
            "failure_kind": None,
            "diagnostic": "",
        }

    error_text = str(error or "")
    tails = (str(stderr_tail or ""), str(stdout_tail or ""))
    finalizer_outcome = state_norm in _FINALIZER_OUTCOME_STATES
    # If the provider did not fail, a finalizer outcome's streams are worker output, not a cause.
    streams_stale = finalizer_outcome and exit_code in (None, 0)
    code = _classify_evidence(
        *(() if streams_stale else tails),
        control_plane=error_text,
        timeout_prose=not streams_stale,
        typed_timeout_sources=tails if streams_stale else (),
    )
    if code == _UNCLASSIFIED:
        # A finalizer outcome's own error is validation or exception text, never provider prose.
        code = _classify_evidence(error_text, timeout_prose=not finalizer_outcome)
    http_status = _http_status(error_text)

    stderr_text = tails[0].lower()
    if not streams_stale and "snap-confine" in stderr_text and "cap_dac_override" in stderr_text:
        return {
            "failure_kind": "snap_confine_sandbox_failure",
            "diagnostic": _assemble_diagnostic(
                "snap_confine_sandbox_failure",
                code="snap_confine_sandbox_failure",
                exit_code=exit_code,
                http_status=http_status,
            ),
        }

    if state_norm in _TIMEOUT_STALL_STATES:
        return {
            "failure_kind": "timeout_stall",
            "diagnostic": _assemble_diagnostic(
                "timeout_stall", code=code, exit_code=exit_code, http_status=http_status,
            ),
        }

    if state_norm in _LAUNCH_FAILED_STATES:
        return {
            "failure_kind": "launch_failed",
            "diagnostic": _assemble_diagnostic(
                "launch_failed", code=code, exit_code=exit_code, http_status=http_status,
            ),
        }

    if state_norm == "worker_failed":
        return {
            "failure_kind": "worker_failed",
            "diagnostic": _assemble_diagnostic(
                "worker_failed", code=code, exit_code=exit_code, http_status=http_status,
            ),
        }

    if state_norm in _NAMED_FAILURE_KINDS:
        failure_kind = _NAMED_FAILURE_KINDS[state_norm]
        return {
            "failure_kind": failure_kind,
            "diagnostic": _assemble_diagnostic(
                failure_kind, code=code, exit_code=exit_code, http_status=http_status,
            ),
        }

    if exit_code not in (None, 0):
        return {
            "failure_kind": "nonzero_exit",
            "diagnostic": _assemble_diagnostic(
                "nonzero_exit", code=code, exit_code=exit_code, http_status=http_status,
            ),
        }

    return {
        "failure_kind": None,
        "diagnostic": "",
    }


def classify_terminal_failure_from_paths(
    *,
    state: str | None,
    exit_code: int | None,
    error: str | None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
    cancelled: bool = False,
) -> dict[str, Any]:
    """Read each log's bounded tail exactly once, then classify with it.

    Terminal finalization is the only caller: the read happens here, once,
    at terminal time. Collect/status rehydration must reuse the persisted
    ``failure_kind``/``diagnostic`` instead of calling this again against
    logs that may since have rotated, been GC'd, or moved.
    """
    state_norm = str(state or "").strip().lower()
    exit_code = normalize_exit_code(exit_code)
    needs_provider_evidence = not cancelled and (
        state_norm == "worker_failed"
        or state_norm in _LAUNCH_FAILED_STATES
        or state_norm in _NAMED_FAILURE_KINDS
        or (state_norm not in _NO_VERDICT_STATES and exit_code not in (None, 0))
    )
    stdout_tail = _read_log_tail(stdout_path) if needs_provider_evidence else None
    stderr_tail = _read_log_tail(stderr_path) if needs_provider_evidence else None
    return classify_terminal_failure(
        state=state,
        exit_code=exit_code,
        error=error,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        cancelled=cancelled,
    )


def safe_error_text(*, state: str | None, exit_code: int | None, error: str | None) -> str:
    """Bounded, closed-vocabulary-derived text safe for any durable/public
    error/reason/evidence surface, independent of the failure verdict.

    Content sanitation is orthogonal to ``classify_terminal_failure``'s
    verdict: a cancelled or otherwise successful terminal outcome carries no
    ``failure_kind``/``diagnostic`` of its own, but a pre-existing ``error``
    on that same outcome (e.g. a stale secret-shaped supervisor-status field)
    must still never reach a durable/public surface unsanitized. Built the
    same way ``diagnostic`` is -- a fixed code plus ``exit_code``/
    ``http_status``, never a copied substring -- so every terminal outcome
    gets one safe public error representation regardless of what produced
    the raw text. Returns ``""`` when ``error`` is empty: there is nothing to
    sanitize.
    """
    if not error:
        return ""
    error_text = str(error)
    label = str(state or "").strip().lower() or "unknown"
    code = _classify_evidence(
        error_text, control_plane=error_text,
        timeout_prose=label not in _FINALIZER_OUTCOME_STATES,
    )
    http_status = _http_status(error_text)
    return _assemble_diagnostic(
        label, code=code, exit_code=normalize_exit_code(exit_code), http_status=http_status,
    )


# --------------------------------------------------------------------------- #
# CANCELLATION CAUSE (NF-2026-00744).
#
# A cancel carried its reason only on the ``cancel_requested`` row; the terminal
# projection dropped it, so a manager cancel such as
# ``token_economy_nonprogress:...`` ended as ``cancelled:unclassified`` and
# retry/routing/cost accounting had to infer why. The initiator is a closed
# vocabulary the CALLER asserts; anything else is ``unknown``, never guessed
# from the reason text. The exact reason (the caller's own in-process argument,
# already persisted bounded on the cancel row) travels bounded in its own
# ``cancel_reason`` field. The cause is CLOSED like every other code here: the
# reason's leading token is RECOGNISED against ``CANCEL_CAUSE_CODES`` and the
# tuple's own element is returned, so ``error`` never carries a caller byte; an
# unregistered head is ``unclassified``.
CANCEL_INITIATORS: tuple[str, ...] = ("manager", "system", "user", "provider")
CANCEL_INITIATOR_UNKNOWN = "unknown"
MAX_CANCEL_REASON_CHARS = 300
CANCEL_CAUSE_FIELDS: tuple[str, ...] = ("cancel_initiator", "cancel_reason", "cancel_cause")
# The editor host's own request-cancelled refusal(s), a named subset of its transport codes.
_EDITOR_HOST_CANCEL_CODES: tuple[str, ...] = tuple(
    code for code in _VSCODE_LM_TRANSPORT_CODES if code.endswith("_request_cancelled")
)
# Mechanical cancel causes a caller states as the reason's leading token:
# the manager's token-economy non-progress cancel, ``ProcessManager.cancel``'s
# default, the launcher's own cancel verdict, and the zero-delta tripwire's
# ``launch_zero_delta.ZERO_DELTA_ENFORCE_REASON`` (identity asserted by test).
CANCEL_CAUSE_CODES: tuple[str, ...] = (
    "token_economy_nonprogress",
    "owner_cancelled",
    "worker_cancelled",
    "stalled_no_edit",
) + _EDITOR_HOST_CANCEL_CODES
_CANCEL_TOKEN_SPLIT = re.compile(r"[^a-z0-9_]+")
_MAX_CANCEL_SCAN_CHARS = 4096


def cancel_initiator(value: object) -> str:
    """This module's own initiator constant equal to ``value``, else ``unknown``."""
    text = str(value or "").strip().lower()
    for known in CANCEL_INITIATORS:
        if known == text:
            return known
    return CANCEL_INITIATOR_UNKNOWN


def bounded_cancel_reason(value: object) -> str:
    """The exact cancel reason, bounded to the cancel row's 300 chars, printable only."""
    text = "" if value is None else str(value)
    return "".join(ch for ch in text[:MAX_CANCEL_REASON_CHARS] if ch.isprintable())


def _editor_host_cancel_code(*texts: object) -> str | None:
    """The editor host's own request-cancelled constant, matched as a whole token."""
    for text in texts:
        for token in _CANCEL_TOKEN_SPLIT.split(str(text or "")[:_MAX_CANCEL_SCAN_CHARS].lower()):
            for code in _EDITOR_HOST_CANCEL_CODES:
                if code == token:
                    return code
    return None


def _registered_cancel_cause(head: str) -> str:
    for code in CANCEL_CAUSE_CODES:
        if code == head:
            return code
    return _UNCLASSIFIED


def cancel_cause_applies(state: object, error: object = None) -> bool:
    """A cancelled terminal state, or an editor-host request-cancelled refusal."""
    state_norm = str(state or "").strip().lower()
    return state_norm in _CANCELLED_STATES or _editor_host_cancel_code(error) is not None


def cancel_cause(*, initiator: object = None, reason: object = None, error: object = None) -> dict[str, str]:
    """``cancel_initiator``/``cancel_reason``/``cancel_cause`` for one cancellation.

    ``cancel_cause`` is the editor host's request-cancelled constant when the
    reason or the terminal error carries it, else the registered constant equal
    to the reason's leading ``:`` token (e.g. ``token_economy_nonprogress``),
    else ``unclassified``: no reason, or an unregistered one, is never promoted
    to a cause.
    """
    reason_text = bounded_cancel_reason(reason)
    code = _editor_host_cancel_code(reason_text, error)
    if code is None:
        code = _registered_cancel_cause(reason_text.split(":", 1)[0].strip())
    return {
        "cancel_initiator": cancel_initiator(initiator),
        "cancel_reason": reason_text,
        "cancel_cause": code,
    }


def cancelled_terminal_error(cause: Mapping[str, Any], *, exit_code: int | None) -> str | None:
    """``cancelled:<cause>[:exit_code=<n>]`` for a registered cause, else ``None``."""
    code = _registered_cancel_cause(str(cause.get("cancel_cause") or ""))
    if code == _UNCLASSIFIED:
        return None
    return _assemble_diagnostic(
        "cancelled", code=code, exit_code=normalize_exit_code(exit_code), http_status=None,
    )


# --------------------------------------------------------------------------- #
# FINALIZER RETRY CLASSIFICATION.
#
# Moved here from process_launcher (whose descending size ratchet forced the
# subject out, and this is its natural home: the module that decides what a
# terminal attempt MEANS). Nothing else referenced these four names, so the
# move is mechanical; process_launcher re-exports them under their original
# names so every existing reader resolves the same objects.
#
# Finalizer retry exhaustion is not one outcome, and terminalising every shape
# of it as ``finalize_failed`` blocks cards a later pass would have finalized
# cleanly. Exactly two shapes exist, and only one of them may be re-armed.
#
# TRANSIENT -- an attempt that ended on one of these exception types. They name
# a contended or temporarily-unavailable resource, never a decided outcome:
# ``OSError`` (and its subclasses ``PermissionError``/``BlockingIOError``/
# ``TimeoutError`` -- the Windows file and antivirus races the finalizer's own
# docstring names) and ``sqlite3.OperationalError`` (``database is locked``,
# whose default busy window is measured in seconds, i.e. more than an order of
# magnitude wider than that loop's whole 250ms budget). A later reconcile pass
# against an uncontended boundary can still succeed.
#
# PERMANENT -- everything else, including an attempt that returned no terminal
# event at all. ``_finalize_isolated_request`` has six ``None`` returns; five
# of them (an absent status hint, unreadable metadata, an absent status
# artifact, and a live-and-progressing liveness verdict) are each guarded by
# ``PidIdentityVerdict.MATCH`` and are already resolved by the caller's own
# MATCH branch before any error is recorded, while ``UNKNOWN`` already defers.
# The only ``None`` that can survive to exhaustion under a MISMATCH verdict is
# the missing or unusable request metadata file -- and ``retry_finalization``
# refuses precisely that condition, forever, as
# ``finalization_retry_metadata_invalid``. Re-arming it could only loop with no
# possible progress, so it stays terminal. An empty request history is likewise
# already handled: it carries no task identity, so no terminal transition is
# even attempted and the existing ``reconcile_pending`` fallback keeps it.
FINALIZER_TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    OSError,
    sqlite3.OperationalError,
)

# A transient cause must not defer without bound. A deterministic bug that
# raises a transient-shaped error on every single pass has to settle rather
# than re-arm forever, so each deferral is recorded on the request and counted;
# once the budget is spent the original terminal path runs. Five deferrals is
# roughly two and a half minutes of extra grace at the reconciler's thirty
# second cadence -- ample for any lock window, and strictly finite.
FINALIZER_TRANSIENT_DEFERRAL_BUDGET = 5
FINALIZER_TRANSIENT_DEFERRAL_REASON = "finalizer_transient_error"


def finalizer_attempt_is_transient(cause: BaseException | None) -> bool:
    """True only when an exhausted finalization attempt ended on a contended or
    temporarily-unavailable boundary.

    ``None`` -- the attempt produced no terminal event -- is a decided outcome,
    never a retry; see ``FINALIZER_TRANSIENT_EXCEPTIONS`` for the evidence.
    ``db_writer.WriteLeaseTimeout`` is a ``RuntimeError`` (NF-2026-03369): another
    thread held the task database write lease past the bounded wait, which is
    contention and says nothing about the candidate. It is imported here, not at
    module level, so this module keeps its standard-library-only import surface;
    every other ``RuntimeError`` stays a decided failure.
    """
    if cause is None:
        return False
    if isinstance(cause, FINALIZER_TRANSIENT_EXCEPTIONS):
        return True
    try:
        from .db_writer import WriteLeaseTimeout  # lazy: module level stays stdlib-only
    except ImportError:  # loaded outside the package: unknown stays decided, never transient
        return False
    return isinstance(cause, WriteLeaseTimeout)


# --------------------------------------------------------------------------- #
# TYPED REASONS -- the other half of the split, applied at the MINT site.
#
# The allowlist above is a SINK-side defence over an untrusted string channel
# (provider logs, exception tails, rows another writer already persisted, a
# foreign supervisor). It stays exactly as it is; it is the fail-closed floor.
#
# What it cannot do is carry STRUCTURE. ``_assemble_diagnostic`` emits one
# fixed ``<failure_kind>:<code>[:http_status=NNN][:exit_code=N]`` shape, so a
# launcher reason such as ``supervisor_incomplete:state=token_budget_exceeded``
# has nowhere to put its ``state=`` field and decays to the bare code: the
# system knew precisely which stale packet shape it saw and recorded only that
# something was incomplete. Three of this repository's own terminal reasons
# are structured that way.
#
# ``TerminalReason`` is that missing channel, minted where the launcher ALREADY
# HOLDS the constant, so nothing has to be recovered from prose downstream.
# Typed-at-mint and allowlist-at-sink are complements: a call site that knows
# its reason states it; every other string still goes through sanitation.
#
# IT IS DELIBERATELY NOT A ``str`` SUBCLASS. A str subclass would leave every
# existing ``f"{reason}:{tail}"`` compiling, silently reproducing an untyped
# string, and the marking would erode invisibly one interpolation at a time.
# A frozen, non-str dataclass makes that a type error at the point of misuse;
# ``render()`` is the single, explicit exit back to text.
#
# NO FREE TEXT CAN ENTER IT. ``code`` and every string-valued detail is passed
# through ``constant()``, which returns THIS MODULE'S OWN element rather than
# the caller's argument -- so the no-copy invariant stated in the module
# docstring holds for typed reasons exactly as it does for allowlisted
# diagnostics. Numeric detail is bounded by ``_EXIT_CODE_BOUND``. A caller that
# tries to smuggle a path, an exception tail or a provider message through gets
# ``unrecognized`` back, never its own bytes.
# --------------------------------------------------------------------------- #

_UNRECOGNIZED = "unrecognized"

# ``runtime_adapters.classify_provider_outcome``'s closed reason vocabulary,
# named here rather than imported because this module deliberately depends on
# nothing outside the standard library (every terminal writer imports it).
# ``test_provider_refusal_vocabulary_matches_runtime_adapters`` is the standing
# proof that the two cannot drift apart.
_PROVIDER_REFUSAL_REASONS: tuple[str, ...] = (
    "provider_refused",
    "cause_not_distinguished_by_response",
    "provider_refused_credential_rejected_needs_new_credential",
    # ``claude_auth.RUNTIME_AUTH_FAILURE_REASON`` -- the subscription-session
    # circuit's own verdict. Minted by this repository, not by a provider.
    "claude_subscription_session_refresh_required",
    # ``claude_auth.ENV_OAUTH_TOKEN_REJECTED_REASON`` (NF-2026-01183): the
    # passed-through env OAuth token was refused. Minted by this repository.
    "claude_env_oauth_token_rejected",
) + tuple(
    f"provider_refused_{kind}{tail}"
    for kind in (
        "credential_rejected", "quota_exhausted", "rate_limited",
        "balance_exhausted", "session_limit", "provider_unavailable",
        "cause_not_distinguished",
    )
    for tail in (
        "", "_recoverable_after_reported_window",
        "_recoverable_but_reset_window_unreported",
    )
)

# Supervisor/launcher terminal-state names. A supervisor status ``state`` is
# EXTERNAL JSON, so a state read from one is RECOGNISED against this tuple and
# never copied out of the packet -- selection is possible, synthesis is not
# (the same honest caveat the ``_CONTROL_PLANE_REASONS`` note records).
_TERMINAL_STATE_NAMES: tuple[str, ...] = (
    "starting", "running", "exited", "spawn_failed", "supervisor_error",
    "timed_out", "stalled", "liveness_lost", "cancelled", "canceled",
    "launch_failed", "worker_failed", "missing", "reconcile_pending",
    "review_pending", "release_pending", "blocked",
    # The supervisor's own output-budget refusal token, travelling in its
    # status ``error`` field. Recognising it is what keeps a byte-cap refusal
    # from being filed as ``unclassified``.
    "captured_output_bytes",
) + tuple(_NAMED_FAILURE_KINDS)

# Launcher-minted reasons that are not transition refusals and so have no place
# in ``_CONTROL_PLANE_REASONS``, but which a typed reason may still state: the
# two cancellation/timeout verdicts ``_finalize_isolated_request`` writes, and
# the Claude auth relaunch's prompt-delivery refusal (NF-2026-01360), which
# reaches the finalizer as ``worker_prompt_not_delivered:<detail>`` -- see
# ``_LAUNCHER_MINTED_SPAWN_RE``.
_WORKER_PROMPT_NOT_DELIVERED = "worker_prompt_not_delivered"
# NF-2026-00993: an OpenCode turn that never reached its worker MCP tools. The
# launcher mints ``worker_mcp_tools_unavailable:<detail>`` where the detail is
# ``worker_mcp_runtime_not_provisioned``, ``audit_ledger_unverifiable`` or
# ``worker_mcp_calls=<int>``; runtime_adapters imports these, never restates them.
WORKER_MCP_TOOLS_UNAVAILABLE = "worker_mcp_tools_unavailable"
WORKER_MCP_RUNTIME_NOT_PROVISIONED = "worker_mcp_runtime_not_provisioned"
AUDIT_LEDGER_UNVERIFIABLE = "audit_ledger_unverifiable"
WORKER_MCP_CALLS_FIELD = "worker_mcp_calls"
_LAUNCHER_MINTED_REASONS: tuple[str, ...] = (
    "worker_cancelled",
    "worker_timed_out",
    _WORKER_PROMPT_NOT_DELIVERED,
    WORKER_MCP_TOOLS_UNAVAILABLE,
    WORKER_MCP_RUNTIME_NOT_PROVISIONED,
    AUDIT_LEDGER_UNVERIFIABLE,
    WORKER_MCP_CONNECT_FAILED,
)

# The one registry every typed reason draws from. Values are the module's own
# constants; ``constant()`` hands back the KEY object, never the argument.
_REASON_CONSTANTS: dict[str, str] = {
    token: token
    for token in (
        _CONTROL_PLANE_REASONS
        + _PROVIDER_REFUSAL_REASONS
        + _TERMINAL_STATE_NAMES
        + _LAUNCHER_MINTED_REASONS
        + tuple(code for _pattern, code in _SIGNATURES)
        + (_UNCLASSIFIED,)
    )
}

# Detail field names a typed reason may use -- closed, like everything else.
_REASON_FIELDS: frozenset[str] = frozenset({
    "state", "supervisor_state", "exit_code", "rc", "http_status",
    "cap_bytes", "observed_bytes", "timeout_seconds", "attempt",
    WORKER_MCP_CALLS_FIELD,
})

# The only re-mintable structured evidence: mandatory-output paths, and only
# those that are exact members of the CARD's declared ``required_outputs``.
_REMINT_FIELDS: tuple[str, ...] = (
    "missing_required_artifacts",
    "unchanged_mandatory_outputs",
)

# A bounded ASCII-digits guard before ``int()``. ``str.isdigit()`` alone is not
# one: it is True for Unicode forms ``int()`` then refuses (``"²"``), and
# an unbounded digit run is neither an exit code nor an HTTP status.
_MAX_DETAIL_DIGITS = 12


def _is_bounded_digits(value: str) -> bool:
    digits = value.lstrip("-")
    return bool(digits) and digits.isascii() and digits.isdigit() and len(digits) <= _MAX_DETAIL_DIGITS


def constant(value: object) -> str:
    """Return THIS module's own element equal to ``value``, else ``unrecognized``.

    Never returns the argument. The object handed back is the registry key, so
    a caller's bytes can no more travel through a typed reason than they can
    through ``_control_plane_code``.
    """
    return _REASON_CONSTANTS.get(str(value or ""), _UNRECOGNIZED)


def _detail_value(value: object) -> int | str:
    """Ints stay bounded ints; every other shape must be a module constant."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value if abs(value) <= _EXIT_CODE_BOUND else _UNRECOGNIZED
    return constant(value)


@dataclass(frozen=True, slots=True)
class TerminalReason:
    """One deterministic control-plane reason, as a VALUE rather than a string.

    ``code`` names why the control plane produced this terminal event.
    ``detail`` carries the structured fields the allowlisted diagnostic shape
    has no room for: ``(field, value)`` renders ``field=value``, and
    ``("", value)`` renders a bare trailing token. ``outputs`` carries the one
    re-minted list this repository allows (see ``required_output_reason``).

    Both scalar slots are normalised at construction, so an invalid reason
    cannot exist: there is no state of this object in which a caller-supplied
    byte is held.
    """

    code: str
    detail: tuple[tuple[str, int | str], ...] = ()
    outputs: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", constant(self.code))
        object.__setattr__(self, "detail", tuple(
            (field if field in _REASON_FIELDS else "", _detail_value(value))
            for field, value in self.detail
        ))
        # ``outputs`` is the single slot whose safety rests on its mint
        # function rather than on a module-owned registry, because the registry
        # it is checked against -- the card's declared ``required_outputs`` --
        # is per-card and cannot live here. ``required_output_reason`` is the
        # only sanctioned mint, and it emits the CARD's own entries. The field
        # names are still closed.
        object.__setattr__(self, "outputs", tuple(
            (field, tuple(str(entry) for entry in entries))
            for field, entries in self.outputs
            if field in _REMINT_FIELDS and entries
        ))

    def render(self) -> str:
        """The bounded public string form -- the single exit from the type."""
        parts = [self.code]
        for field, value in self.detail:
            parts.append(f"{field}={value}" if field else str(value))
        for field, entries in self.outputs:
            parts.append(json.dumps({field: list(entries)}, separators=(",", ":")))
        return ":".join(parts)[:MAX_DIAGNOSTIC_CHARS]


def recognised_reason(text: str | None) -> TerminalReason | None:
    """Re-mint ``text`` as a typed reason IFF every one of its ``:``-separated
    tokens is already a module constant or a bounded ``field=<int|constant>``.

    This is the allowlist applied to a WHOLE string instead of to one code. A
    string that parses completely contains, by construction, no byte this
    module did not already own, so re-emitting it is a re-mint and not a copy:
    every part returned is a registry element or a bounded int. A single
    unrecognised token -- an exception tail, a filesystem path, a provider
    message, a card's ``claimed_by`` value -- fails the whole parse and returns
    ``None``, and the caller falls straight back to sanitation. Fail-closed.

    It exists for the strings AIWorkHub minted in ANOTHER process, chiefly the
    supervisor status ``error`` field, which Step 1 deliberately does not
    re-schema. Recognising such a string cannot leak, but it does let external
    JSON SELECT which known reason is reported; the spoofing surface is named
    at the read site in process_launcher.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    tokens = raw.split(":")
    if tokens[0] not in _REASON_CONSTANTS:
        return None
    detail: list[tuple[str, int | str]] = []
    for token in tokens[1:]:
        field, separator, value = token.partition("=")
        if not separator:
            if token not in _REASON_CONSTANTS:
                return None
            detail.append(("", token))
        elif field not in _REASON_FIELDS:
            return None
        elif _is_bounded_digits(value):
            detail.append((field, int(value)))
        elif value in _REASON_CONSTANTS:
            detail.append((field, value))
        else:
            return None
    return TerminalReason(tokens[0], tuple(detail))


def supervisor_failure_reason(state: object, exit_code: int | None) -> TerminalReason:
    """``worker_failed:supervisor_state=<state>[:exit_code=<n>]``, typed.

    The launcher reaches this only inside a closed ``supervisor_state`` branch,
    and the state is still recognised rather than copied so the value written
    is this module's constant even there.
    """
    detail: tuple[tuple[str, int | str], ...] = (("supervisor_state", constant(state)),)
    if exit_code is not None:
        detail += (("exit_code", exit_code),)
    return TerminalReason("worker_failed", detail)


def supervisor_incomplete_reason(state: object, returncode: object) -> TerminalReason:
    """``supervisor_incomplete:state=<state>[:rc=<n>]``, typed.

    ``state`` is the launcher's verdict when a supervisor status is missing,
    stale, or names something it does not recognise -- so this is exactly the
    reason whose ``state=`` slot the allowlisted diagnostic shape could not
    carry, and the reason a stale packet used to be filed as merely
    ``supervisor_incomplete`` with the packet shape it named thrown away.
    """
    detail: tuple[tuple[str, int | str], ...] = (("state", constant(state or "missing")),)
    rc = normalize_exit_code(returncode)
    if rc is not None:
        detail += (("rc", rc),)
    return TerminalReason("supervisor_incomplete", detail)


_SPAWN_FAILURE_CAUSE_MAX_CHARS = MAX_DIAGNOSTIC_CHARS if MAX_DIAGNOSTIC_CHARS <= 500 else 500

# Allowlist, not blocklist, for supervisor_spawn_failure_cause only. Every
# other sink in this module reduces caller text to a closed-vocabulary code
# and discards it (see the "SECRET-SAFE" notes above) -- but that function
# deliberately emits bounded supervisor text AS ITSELF, so nothing here may
# spot-and-redact a credential shape (V7 rejects that heuristic). Text is
# withheld unless it fullmatches one of the two fixed shapes below.
_SPAWN_ERROR_SHAPE_RE = re.compile(
    r"[A-Z][A-Za-z0-9]{0,63}Error:[a-z0-9_]{1,64}(?:: hr=0x[0-9A-Fa-f]{1,8})?"
)
# NF-2026-01360: the second fixed shape -- the launcher-minted
# ``worker_prompt_not_delivered:<detail>`` the Claude auth relaunch writes into a
# supervisor-shaped ``spawn_failed`` status itself, each detail token a
# lowercase literal or an exception type name. Without it the refusal was
# withheld and filed as the generic ``supervisor_spawn_failed``.
_LAUNCHER_MINTED_SPAWN_RE = re.compile(
    re.escape(_WORKER_PROMPT_NOT_DELIVERED)
    + r"(?::(?:[a-z0-9_]{1,64}|[A-Z][A-Za-z0-9]{0,63})){1,4}"
)


def supervisor_spawn_failure_cause(
    supervisor_state: object, supervisor_status: Mapping[str, Any] | None,
) -> str | None:
    """The bounded supervisor error text, IFF ``spawn_failed`` genuinely names one.

    ``spawn_failed`` means the worker process never ran, so no provider or
    model output is in play: this text is control-plane evidence the
    launcher's own supervisor recorded about itself, not untrusted work
    output, and may reach the terminal event as itself instead of behind
    ``safe_error_text``'s closed vocabulary.

    Fail-closed by whole-string allowlist, not blocklist: only
    ``supervisor_status["error"]`` is read (no other key); it must already be
    a ``str`` (a dict/list/int cause is withheld, never ``str()``-ified); and
    the bounded, stripped value must fullmatch ``_SPAWN_ERROR_SHAPE_RE`` --
    the fixed ``SomeError:some_code[: hr=0x...]`` shape the real launcher
    supervisor emits. Anything else is withheld (``None``), whatever it looks
    like.
    """
    if str(supervisor_state or "") != "spawn_failed":
        return None
    if not isinstance(supervisor_status, Mapping):
        return None
    raw = supervisor_status.get("error")
    if not isinstance(raw, str):
        return None
    text = raw[: 4 * _SPAWN_FAILURE_CAUSE_MAX_CHARS].strip()
    if len(text) > _SPAWN_FAILURE_CAUSE_MAX_CHARS or not (
        _SPAWN_ERROR_SHAPE_RE.fullmatch(text) or _LAUNCHER_MINTED_SPAWN_RE.fullmatch(text)
    ):
        return None
    return text


def workspace_error_reason(
    text: str | None, declared_outputs: Sequence[str] | None = None,
) -> TerminalReason | None:
    """Type the launcher-minted PREFIX of a ``WorkspaceError`` message.

    A workspace error reads ``<constant>:<caller text>`` -- the prefix is a
    reason this repository mints, the tail is a path, a card field
    (``claimed_by=``) or an exception. Only the prefix is typed, and only when
    it is a deterministic control-plane reason; anything else returns ``None``
    and keeps the existing sanitation verbatim.

    The single exception is the mandatory-output mismatch, whose actionable
    half is the list of declared outputs the attempt failed to change. Those
    entries are RE-MINTED from ``declared_outputs`` -- the card's own
    manager-authored ``required_outputs``, already durable -- by membership, so
    the strings that travel are the CARD's and never the validator's. This is
    the re-mint the ``WHAT IS DELIBERATELY *NOT* IN THIS VOCABULARY`` note
    above prescribes, now that a caller can supply the declared set.
    """
    raw = str(text or "")
    code = raw.partition(":")[0]
    if code not in _WORKSPACE_ERROR_REASONS:
        return None
    if not code.startswith("required_output"):
        return TerminalReason(code)
    return required_output_reason(code, raw.partition(":")[2], declared_outputs)


# NF-2026-02453: a provider that exits 0, changes nothing and leaves a final
# message stopped on purpose; the substatus names that, the text is the finding.
PROVIDER_NO_EFFECT_FINDING_SUBSTATUS = "blocked_with_finding"
WORKER_FINAL_TEXT_MAX_BYTES = 4096


def provider_no_effect_finding(
    error: str,
    exit_code: object,
    stdout_path: object,
    read_result: Callable[[Path], dict[str, Any]],
) -> tuple[str, str]:
    """``(error, worker_final_text)``; only exit 0 + non-empty final result text upgrades it.

    ``read_result`` is the launcher's existing final-result-row extractor and is
    only called for a plain ``PROVIDER_NO_EFFECT`` on exit 0 with a stdout path.
    NF-2026-02464: an init-event ``aiworkhub_worker*`` server ``failed`` (the typed
    signal, which a clean ``result`` success line cannot hide) wins first and
    returns ``(WORKER_MCP_CONNECT_FAILED, "")`` instead of a no-op finding.
    """
    if error != PROVIDER_NO_EFFECT or exit_code != 0 or not stdout_path:
        return error, ""
    if no_effect_failure_reason(str(stdout_path)) == WORKER_MCP_CONNECT_FAILED:
        return WORKER_MCP_CONNECT_FAILED, ""
    result = read_result(Path(str(stdout_path))).get("result")
    if not isinstance(result, str) or not result.strip():
        return error, ""
    tail = result.encode("utf-8", "replace")[-WORKER_FINAL_TEXT_MAX_BYTES:]  # a JSON "\ud83d" escape decodes to a lone surrogate
    return f"{error}:{PROVIDER_NO_EFFECT_FINDING_SUBSTATUS}", tail.decode("utf-8", "ignore")


def worker_blocker_report_text(report: dict[str, Any]) -> str:
    """The manager-facing ``worker_final_text`` of one authenticated blocker report.

    NF-2026-02655: kind, reason and paths, bounded to the same byte cap a
    ``blocked_with_finding`` message has, and UTF-8 safe at the cut.
    """
    lines = [
        f"worker_blocker_report kind={report.get('kind')}",
        f"reason: {report.get('reason')}",
    ]
    paths = [str(item) for item in (report.get("paths") or []) if str(item)]
    if paths:
        lines.append("paths: " + ", ".join(paths))
    head = "\n".join(lines).encode("utf-8", "replace")[:WORKER_FINAL_TEXT_MAX_BYTES]
    return head.decode("utf-8", "ignore")


def required_output_reason(
    code: str, payload_text: str, declared_outputs: Sequence[str] | None,
) -> TerminalReason:
    """Re-mint a mandatory-output refusal from the card's DECLARED outputs.

    ``payload_text`` is read only to decide WHICH declared entries to name; not
    one of its bytes is emitted. An entry appears in the result exactly when it
    is an element of ``declared_outputs`` that the payload also names, and the
    object emitted is the declared element -- so a glob-discovered filename a
    worker chose can never reach durable state, while the manager-authored path
    it corresponds to can.
    """
    declared = tuple(str(entry) for entry in (declared_outputs or ()))
    try:
        payload = json.loads(payload_text)
    except (TypeError, ValueError):
        return TerminalReason(code)
    if not isinstance(payload, dict) or not declared:
        return TerminalReason(code)
    outputs: list[tuple[str, tuple[str, ...]]] = []
    for field in _REMINT_FIELDS:
        observed = payload.get(field)
        if not isinstance(observed, list):
            continue
        kept = tuple(entry for entry in declared if entry in observed)
        if kept:
            outputs.append((field, kept))
    return TerminalReason(code, (), tuple(outputs))


# Only a DETERMINISTIC CONTROL-PLANE REASON may be typed out of a workspace
# error at all -- a terminal-state name or a provider signature code appearing
# at the head of an exception message is not evidence that the message IS that
# reason -- and, within those, only the three whose typed form the ALLOWLISTED
# DIAGNOSTIC SHAPE CANNOT REPRODUCE. That restriction is deliberate and is the
# whole of Step 1's blast radius:
#
# ``claim_ownership_lost`` -- the terminal state the launcher pairs it with is
#   the generic ``finalize_failed``, so the diagnostic ``finalize_failed:
#   claim_ownership_lost:exit_code=0`` MISNAMES the event: nothing failed to
#   finalize, a claim moved. The launcher's own control flow keys on the
#   reason's prefix (``ownership_lost = error.startswith(...)``), which is the
#   evidence that the reason, not the wrapper, is what this event is.
# ``required_output_mismatch`` -- the only reason carrying structured evidence
#   (which declared outputs went unchanged) that the fixed shape has no slot
#   for. See ``required_output_reason``.
# ``provider_no_effect`` -- the diagnostic leads with the terminal-state label
#   (``worker_failed:provider_no_effect``), but ``failure_disposition_from_substatus``
#   keys on a reason's FIRST ``:`` segment, so only the bare typed reason places it.
#
# Every other control-plane reason is already named correctly by the
# diagnostic, whose ``<failure_kind>:<code>[:exit_code=N]`` form states both
# halves; typing those too would only change the string that has been the
# settled authority triple's ``error`` since NF-2026-00622 (``error`` equals
# ``diagnostic`` on that path, and tests pin it). Widening this set is Step 2
# work and must revisit that contract deliberately, not as a side effect.
_WORKSPACE_ERROR_REASONS: frozenset[str] = frozenset({
    "claim_ownership_lost",
    "required_output_mismatch",
    PROVIDER_NO_EFFECT,
    # NF-2026-02464: the no-change gate's other verdict (``no_effect_failure_reason``).
    WORKER_MCP_CONNECT_FAILED,
    # NF-2026-02655: ``<reason>:<kind>``; only the prefix is typed, the kind is
    # a closed worker vocabulary and the report text travels as worker_final_text.
    WORKER_BLOCKER_REPORTED,
})


def terminal_event_authority(
    *,
    state: str | None,
    exit_code: int | None,
    error: str | None,
    reason: TerminalReason | None = None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
    cancelled: bool = False,
) -> dict[str, Any]:
    """The one durable ``failure_kind``/``diagnostic``/``error`` triple for a
    terminal event, and the only call every terminal-state append site may
    use to build them.

    NF-2026-00622 V7 rework: a metadata-parse early return once hand-built a
    ``finalize_failed`` event with a raw ``error`` string, skipping
    classification and sanitation entirely because it returned before the
    isolated finalizer's own local authority closure was ever defined. That
    bypass class -- any call site constructing ``failure_kind``/
    ``diagnostic``/``error`` by hand instead of through one shared function --
    is what this closes: every terminal-state append (an early return, the
    direct/non-isolated monitor, the isolated finalizer and its retry-
    exhaustion fallback) must route through this function, never assemble
    those fields itself.

    TWO CHANNELS, ONE SINK. ``error`` is the UNTRUSTED string channel: provider
    output, an exception tail, a row another writer persisted, a foreign
    supervisor's status field. It is never copied -- it selects a code from the
    closed vocabularies and is then discarded, exactly as before.

    ``reason`` is the TYPED channel, supplied by a call site that already holds
    the constant it is reporting. A ``TerminalReason`` cannot contain a byte
    the caller supplied (see its class docstring), so it is emitted as itself
    and can carry the structured detail -- ``state=``, ``http_status=``,
    ``exit_code=``, a re-minted declared-output list -- that the fixed
    ``<failure_kind>:<code>`` diagnostic shape has no room for. The two are
    complements, not alternatives: a reason is stated where it is known, and
    every other string still goes through sanitation.

    ``diagnostic`` is ALWAYS the classifier's own shape-guarded verdict, on
    both channels, so the field that downstream shape checks pin never widens.
    Only ``error`` -- the human/operator-facing reason -- takes the typed value
    when one is supplied, else the diagnostic when a failure verdict was found,
    else the orthogonal ``safe_error_text`` sanitation, so even a verdict-free
    terminal outcome never carries a raw/secret-shaped string.
    """
    verdict = classify_terminal_failure_from_paths(
        state=state,
        exit_code=exit_code,
        error=error,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        cancelled=cancelled,
    )
    if isinstance(reason, TerminalReason):
        safe_error = reason.render()
    elif verdict.get("failure_kind") is not None:
        safe_error = verdict["diagnostic"]
    else:
        safe_error = safe_error_text(state=state, exit_code=exit_code, error=error)
    return {**verdict, "error": safe_error}


# --------------------------------------------------------------------------- #
# FAILURE DISPOSITION -- transient / credential / defect (R4, NF-2026-00646).
#
# THE PROBLEM. Every terminal reason above answers "what happened". None answers
# "may this be tried again", so a provider at capacity, an expired credential
# and a genuinely broken card all end identically at ``blocked`` with a bare
# ``exit_code=1``. Measured on this repository: 40 of 147 blocked cards over 30
# days died on exactly that string, and one of them burned 190.8M tokens and
# $46.07 before its credential expired at the END of the run -- with the
# finished work then thrown away by the ``launch_failed`` cleanup path.
#
# THE RULE. A disposition is only ever read off something the provider or this
# repository ASSERTED: a typed field in the provider's own terminal envelope, an
# HTTP status it returned, a refusal kind ``runtime_adapters`` already named, or
# a control-plane constant AIWorkHub minted about its own refusal. Nothing here
# matches prose. The PROSE HEURISTICS in ``_SIGNATURES`` above are deliberately
# NOT an input -- that table's last entry matches the bare word ``error``, and a
# heuristic that can call a defect "transient" retries a broken card until its
# budget is spent. Where the evidence names no class the answer is ``unknown``,
# which behaves exactly as today.
#
# NF-2026-01018 draws the line one step more precisely, because ``_SIGNATURES``
# is no longer a single species. Some of its entries are WHOLE-TOKEN matches
# against literals this repository mints -- the VS Code LM turn-failure codes and
# ``sandbox_filesystem_grant_failed`` -- and those are the same kind of asserted
# constant as a control-plane reason, not prose. They are admitted, and only
# they: a code recognised by whole-token match against an AIWorkHub-minted
# literal may place a card, while every regex that matches free prose (``error``,
# ``forbidden``, ``out of memory``, a timeout phrase) still may not.
#
# ``sandbox_filesystem_denied`` IS ON THE PROSE SIDE OF THAT LINE, however exact
# its name reads, and is therefore NOT placed: ``_OS_FILESYSTEM_DENIAL`` scans
# worker-controlled stderr, where a candidate's own ``PermissionError`` or
# ``EACCES`` mints it. Calling that ``transient`` would requeue a real defect for
# its whole retry budget -- precisely the failure this section forbids. Worker
# text may DESCRIBE a failure here; it may never select the response to one.
#
# FAIL-CLOSED, PER CLASS -- the direction is NOT the same for all three, because
# the cost of being wrong is not the same:
#
#   transient  PROVEN ONLY, strictest. A wrong ``transient`` re-runs a real
#              defect for its whole retry budget and hides the diagnosis, so
#              only a provider-asserted retryable status or an already-named
#              recoverable refusal kind may set it. Unproven is never transient.
#              (Note this is the OPPOSITE direction from
#              ``dependency_autolaunch.TRANSIENT_DENIAL_REASONS`` and
#              ``task_reconciler.classify_lock_failure``, where unproven means
#              transient: a denied launch has not spent anything yet, so
#              retrying it is nearly free, while a terminal failure has already
#              consumed a whole card cycle.)
#   credential PROVEN ONLY, but a WIDER evidence set is admitted, because being
#              wrong here is cheap and reversible: the lane pauses and the owner
#              is told, the card is left holding its work, and nothing is
#              retried or destroyed. Missing a credential failure is what costs
#              $46.07; calling one falsely costs one operator message.
#   defect     PROVEN ONLY. Only AIWorkHub's OWN validator/scope refusals -- the
#              constants this repository mints to say the declared work did not
#              happen -- earn it. A defect is never inferred from a provider
#              message, and never from an exit code alone.
#   unknown    everything else, including a bare 401/403 whose body names no
#              cause (NF-2026-00326: a dead key, an expired token and a rate
#              condition are indistinguishable from that status). Behaves as
#              today, and records that the cause was not established rather than
#              pretending one was.
#
# NO BYTE OF PROVIDER TEXT SURVIVES. ``provider_terminal_signal`` parses typed
# JSON and returns THIS module's own constants plus a bounded int status; an
# unrecognised machine code becomes ``unrecognized``. The module docstring's
# no-copy invariant therefore holds here exactly as it does for diagnostics.
# --------------------------------------------------------------------------- #

FAILURE_CLASS_TRANSIENT = "transient"
FAILURE_CLASS_CREDENTIAL = "credential"
FAILURE_CLASS_DEFECT = "defect"
FAILURE_CLASS_UNKNOWN = "unknown"

FAILURE_CLASSES: frozenset[str] = frozenset({
    FAILURE_CLASS_TRANSIENT,
    FAILURE_CLASS_CREDENTIAL,
    FAILURE_CLASS_DEFECT,
    FAILURE_CLASS_UNKNOWN,
})

# ``runtime_adapters``' refusal-kind vocabulary, plus the one kind
# ``process_launcher._provider_model_rejection_from_output`` mints. Named here
# rather than imported for the same reason ``_PROVIDER_REFUSAL_REASONS`` is;
# ``test_refusal_kind_vocabulary_matches_runtime_adapters`` is the drift proof.
PROVIDER_REFUSAL_KINDS: tuple[str, ...] = (
    "session_limit", "quota_exhausted", "balance_exhausted", "rate_limited",
    "credential_rejected", "provider_unavailable", "cause_not_distinguished",
    "model_not_found",
)

# Every refusal kind, classified by reading what raises it, never its name.
#
# ``session_limit``/``quota_exhausted``/``rate_limited`` are exactly
# ``runtime_adapters._RECOVERABLE_REFUSALS`` -- the provider itself reports a
# reset window for them. ``provider_unavailable`` is a 5xx upstream outage.
# ``balance_exhausted`` is an HTTP 402 dead account: only added credit clears
# it, never elapsed time, so it is emphatically NOT transient -- it needs the
# owner, which is what ``credential`` means here. ``credential_rejected`` needs
# a new credential. ``cause_not_distinguished`` is the honest verdict for a
# bare 401/403 and must stay unplaced. ``model_not_found`` is the route being
# unusable for this account rather than the card being wrong: the work is
# retried, and R1's ``workforce_catalog`` circuit is what makes the retry land
# on a different route instead of the same wall.
REFUSAL_KIND_DISPOSITION: dict[str, str] = {
    "session_limit": FAILURE_CLASS_TRANSIENT,
    "quota_exhausted": FAILURE_CLASS_TRANSIENT,
    "rate_limited": FAILURE_CLASS_TRANSIENT,
    "provider_unavailable": FAILURE_CLASS_TRANSIENT,
    "model_not_found": FAILURE_CLASS_TRANSIENT,
    "balance_exhausted": FAILURE_CLASS_CREDENTIAL,
    "credential_rejected": FAILURE_CLASS_CREDENTIAL,
    "cause_not_distinguished": FAILURE_CLASS_UNKNOWN,
}

# HTTP statuses the PROVIDER returned in its own terminal envelope.
# 408/425/429 and the 5xx family are retryable by the specification that
# defines them. 402 PAYMENT REQUIRED is an account condition. 401/403 name no
# cause on their own and stay unplaced (NF-2026-00326). 400/404/409 are listed
# so that a status which reaches this table can never fall through unnoticed --
# they are unplaced on purpose, and only a machine CODE can place them.
PROVIDER_STATUS_DISPOSITION: dict[int, str] = {
    408: FAILURE_CLASS_TRANSIENT,
    425: FAILURE_CLASS_TRANSIENT,
    429: FAILURE_CLASS_TRANSIENT,
    500: FAILURE_CLASS_TRANSIENT,
    502: FAILURE_CLASS_TRANSIENT,
    503: FAILURE_CLASS_TRANSIENT,
    504: FAILURE_CLASS_TRANSIENT,
    529: FAILURE_CLASS_TRANSIENT,
    402: FAILURE_CLASS_CREDENTIAL,
    400: FAILURE_CLASS_UNKNOWN,
    401: FAILURE_CLASS_UNKNOWN,
    403: FAILURE_CLASS_UNKNOWN,
    404: FAILURE_CLASS_UNKNOWN,
    409: FAILURE_CLASS_UNKNOWN,
}

# Machine error codes carried in a typed field of a provider terminal envelope
# -- never prose. The OAuth block is RFC 6749 section 5.2: a token endpoint
# answers with an ``error`` member drawn from a fixed enumeration, and the four
# listed there each mean the credential this lane holds will not be accepted
# again without operator action. That is a machine field of a standard
# response, which is why it is admitted where a message never would be.
PROVIDER_CODE_DISPOSITION: dict[str, str] = {
    # model/route
    "model_not_found": FAILURE_CLASS_TRANSIENT,
    "model_not_supported": FAILURE_CLASS_TRANSIENT,
    "model_not_available": FAILURE_CLASS_TRANSIENT,
    "unknown_model": FAILURE_CLASS_TRANSIENT,
    # Claude's own per-response output-token cap: the request this route
    # received cannot be served as shaped, same as the route itself being
    # unusable for this account.
    "max_output_tokens": FAILURE_CLASS_TRANSIENT,
    # provider-side load / reachability
    "overloaded_error": FAILURE_CLASS_TRANSIENT,
    "rate_limit_error": FAILURE_CLASS_TRANSIENT,
    "provider_unreachable": FAILURE_CLASS_TRANSIENT,
    "worker_mcp_connect_failed": FAILURE_CLASS_TRANSIENT,
    # opencode text part holding a tool call written as XML, with no structured tool part.
    PROVIDER_TEXT_TOOL_CALL_PROTOCOL: FAILURE_CLASS_TRANSIENT,
    # credential / account
    "authentication_failed": FAILURE_CLASS_CREDENTIAL,
    "invalid_api_key": FAILURE_CLASS_CREDENTIAL,
    "insufficient_balance": FAILURE_CLASS_CREDENTIAL,
    # RFC 6749 5.2 token-endpoint error codes
    "invalid_grant": FAILURE_CLASS_CREDENTIAL,
    "invalid_client": FAILURE_CLASS_CREDENTIAL,
    "unauthorized_client": FAILURE_CLASS_CREDENTIAL,
    "invalid_token": FAILURE_CLASS_CREDENTIAL,
    "expired_token": FAILURE_CLASS_CREDENTIAL,
    # named, and deliberately unplaced: each is an envelope label rather than a
    # cause, so it must never on its own decide that a card may be retried.
    "api_error": FAILURE_CLASS_UNKNOWN,
    "invalid_request_error": FAILURE_CLASS_UNKNOWN,
    "not_found_error": FAILURE_CLASS_UNKNOWN,
    "permission_error": FAILURE_CLASS_UNKNOWN,
    "unauthorized": FAILURE_CLASS_UNKNOWN,
}

# The typed envelope labels that prove the PROVIDER (not the worker, not this
# repository) terminated the attempt. One of these must be present before any
# status or code is allowed to place a card.
_PROVIDER_TERMINAL_ENVELOPES: tuple[str, ...] = (
    "result_api_error", "api_retry", "provider_error", "turn_failed",
    "session_idle", "session_terminal", "worker_mcp_init_failed",
    "text_tool_call_protocol",
)

# NF-2026-01717: the claude CLI's stream-json init event reported an
# ``aiworkhub_worker*`` MCP server as ``failed`` (connect timeout under host
# load) and the attempt made no edit. Infrastructure, never candidate work.
# (``WORKER_MCP_CONNECT_FAILED`` is defined beside ``PROVIDER_NO_EFFECT`` above.)
_WORKER_MCP_SERVER_PREFIX = "aiworkhub_worker"
_EDIT_TOOL_NAMES = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"})
_EDIT_TOOL_SUFFIX = "semantic_edit_apply"

# The two stream events a CLI writes ABOUT A FAILED REQUEST rather than about
# model output. Only these may have a nested provider body read out of their
# ``message``: an ``assistant`` line's message is the MODEL's own content, and
# unwrapping one would let any worker mint any provider body simply by printing
# it -- the forgery ``test_worker_prose_cannot_forge_a_route_failure`` pins.
PROVIDER_OWNED_MESSAGE_TYPES: frozenset[str] = frozenset({"error", "turn.failed"})
_PROVIDER_OWNED_MESSAGE_TYPES = PROVIDER_OWNED_MESSAGE_TYPES

# NF-2026-00427: envelopes that carry a structured transport error code, and
# the events a CLI writes before any model or tool turn. Any other event kind
# (an assistant message, a tool event, an opencode step) counts as a turn, so
# an unrecognised shape fails closed to the existing classification.
_TRANSPORT_ERROR_KINDS = frozenset({"error", "session.error", "session_error", "turn.failed"})
_PRE_TURN_EVENT_KINDS = frozenset({
    "system", "result", "thread.started", "turn.started",
}) | _TRANSPORT_ERROR_KINDS

_NO_PROVIDER_ENVELOPE = "no_provider_terminal_envelope"
_ENVELOPE_NAMES_NO_CLASS = "envelope_names_no_class"

# Bounds on the transient parse. A log tail is untrusted input, so the scan is
# capped in both dimensions rather than trusting the caller to have bounded it.
_MAX_SIGNAL_LINES = 400
_MAX_EMBEDDED_BYTES = 8192
_MAX_EMBEDDED_DEPTH = 2

# --------------------------------------------------------------------------- #
# ANY ADAPTER'S BALANCE / HTTP 402 REFUSAL (NF-2026-02085).
#
# NF-2026-01601 sealed only opencode's ``provider.quota`` envelope. A reviewer
# routed to deepseek_v4-pro answered ``[402] You have run out of balance`` in an
# opencode ``APIError`` whose status sits in ``error.data.statusCode`` and whose
# body code is the unplaced ``invalid_request_error``: no status, no placed code,
# class ``unknown``, provider left in rotation. This is the ONE definition of
# "this provider-owned event says the account has no balance"; the launcher's
# seal (``process_launcher_provider_failures``) imports it rather than keeping a
# second predicate.
#
# WHAT MAY SPEAK. Only a CLI's own failure envelope: an ``error`` /
# ``turn.failed`` / ``session.error`` event, a failed ``result``, or an
# ``api_retry``. Assistant and tool text never counts, so a model that prints the
# sentence mints nothing. The evidence is a 402 status in a typed field, a typed
# balance code, or a balance sentence in the envelope's own message.
# --------------------------------------------------------------------------- #
_BALANCE_CODE = "insufficient_balance"
_BALANCE_EXHAUSTED_CODES = frozenset({"insufficient_balance", "balance_exhausted"})
_BALANCE_EXHAUSTED_PHRASE = re.compile(
    r"run out of (?:balance|credits?)|out of (?:balance|credits?)"
    r"|insufficient (?:balance|credits?|funds)"
    r"|(?:balance|credits?) (?:is |has been |was )?(?:exhausted|depleted)"
    r"|payment required|\[402\]"
    r"|(?<![0-9A-Za-z])(?:http[ _])?status(?:[ _]?code)?[ :=]+402(?![0-9])",
    re.I,
)
# A plaintext (non-JSON) stderr line is the least trustworthy surface, so it
# may mint a balance refusal only when it carries a 402 status marker; a bare
# balance phrase ("insufficient funds") alone must not.
_BALANCE_STATUS_PHRASE = re.compile(
    r"\[402\]|payment required"
    r"|(?<![0-9A-Za-z])status[ _]?(?:code)?[ :=]+402(?![0-9])",
    re.I,
)
_BALANCE_STATUS_FIELDS = ("status", "statusCode", "error_status", "api_error_status")
_BALANCE_TEXT_FIELDS = ("message", "result")
_OWNED_ERROR_EVENT_KINDS = frozenset({"error", "turn.failed", "session.error", "session_error"})


def _event_names_balance(event: dict[str, Any], depth: int) -> bool:
    result_event = str(event.get("type") or "").strip().lower() == "result"
    body = event.get("error")
    containers: list[dict[str, Any]] = [event]
    texts: list[str] = []
    if isinstance(body, str):
        if body.strip().lower() in _BALANCE_EXHAUSTED_CODES:
            return True
        texts.append(body)
    elif isinstance(body, dict):
        containers.append(body)
        data = body.get("data")
        if isinstance(data, dict):
            containers.append(data)
    for container in containers:
        for field in _BALANCE_STATUS_FIELDS:
            status = container.get(field)
            if isinstance(status, int) and not isinstance(status, bool) and status == 402:
                return True
        code = container.get("code")
        if isinstance(code, str) and code.strip().lower() in _BALANCE_EXHAUSTED_CODES:
            return True
        for field in _BALANCE_TEXT_FIELDS:
            value = container.get(field)
            if not isinstance(value, str):
                continue
            # A failed ``result`` event's free-text ``result`` is agent-authorable
            # prose; only the CLI's own ``API Error:`` sentence may speak.
            if (
                field == "result"
                and result_event
                and container is event
                and not value.startswith("API Error:")
            ):
                continue
            texts.append(value)
    if any(_BALANCE_EXHAUSTED_PHRASE.search(text[:_MAX_EMBEDDED_BYTES]) for text in texts):
        return True
    return depth < _MAX_EMBEDDED_DEPTH and any(
        _event_names_balance(nested, depth + 1)
        for text in texts
        for nested in _embedded_objects(text, depth)
    )


def provider_event_names_balance_exhaustion(event: object) -> bool:
    """True iff one CLI-owned failure envelope says the account is out of balance (HTTP 402)."""
    if not isinstance(event, dict):
        return False
    kind = str(event.get("type") or "").strip().lower()
    owned = (
        kind in _OWNED_ERROR_EVENT_KINDS
        or (kind == "result" and event.get("is_error") is True)
        or (kind == "system" and str(event.get("subtype") or "").strip().lower() == "api_retry")
    )
    return owned and _event_names_balance(event, 0)

# Reasons THIS repository mints, placed by reading the code that raises each.
#
# DEFECT is the narrow one on purpose. Only a refusal AIWorkHub itself issued
# after inspecting the attempt earns it: the mandatory-output validator saying
# the declared outputs did not change, the scope enforcer rejecting the diff,
# the declared validation failing. Those are this repository's own findings
# about the work, which is the only evidence that can honestly say "this work
# is wrong" rather than "something went wrong near it".
_DEFECT_REASONS: frozenset[str] = frozenset({
    "required_output_unchanged_parent_mismatch",
    "required_output_unchanged",
    "required_output_zero_bytes",
    "required_output_symlink",
    "required_output_no_matches",
    "required_output_missing",
    "required_output_invalid",
    "required_output_mismatch",
    "scope_rejected",
    "validation_failed",
})

# The one control-plane reason whose own definition states it is retryable:
# ``terminal_failure_transition_conflict`` is a losing race against another
# terminal writer, and ``TERMINAL_FAILURE_RECLAIM_REFUSAL_STATES`` in
# ``task_store`` exists because a later pass settles it.
_TRANSIENT_REASONS: frozenset[str] = frozenset({
    "terminal_failure_transition_conflict",
})

# ``claude_auth.RUNTIME_AUTH_FAILURE_REASON``: the subscription-session circuit
# has decided this credential must be renewed before the route can run again.
# This is the reason on the card that spent 190.8M tokens and $46.07.
_CREDENTIAL_REASONS: frozenset[str] = frozenset({
    "claude_subscription_session_refresh_required",
    # ``claude_auth.ENV_OAUTH_TOKEN_REJECTED_REASON`` (NF-2026-01183): the
    # passed-through CLAUDE_CODE_OAUTH_TOKEN was refused by the provider.
    "claude_env_oauth_token_rejected",
})


def _provider_refused_disposition() -> dict[str, str]:
    """Derive every ``provider_refused_<kind>[_suffix]`` reason from the KIND table.

    Deriving rather than restating is what keeps the compound reason vocabulary
    and ``REFUSAL_KIND_DISPOSITION`` from ever disagreeing about the same kind.
    The recoverability suffixes describe whether the provider reported a reset
    window; they never change WHICH cause was named, so they never change the
    class.
    """
    placed: dict[str, str] = {}
    for reason in _PROVIDER_REFUSAL_REASONS:
        if not reason.startswith("provider_refused_"):
            continue
        tail = reason[len("provider_refused_") :]
        for kind, kind_class in REFUSAL_KIND_DISPOSITION.items():
            if tail == kind or tail.startswith(kind + "_"):
                if kind_class != FAILURE_CLASS_UNKNOWN:
                    placed[reason] = kind_class
                break
    return placed


# NF-2026-01018: the LAUNCHER-MINTED sandbox abort is INFRASTRUCTURE. The
# supervisor could not write the DACL the child needed and said so itself, in its
# own ``AppContainerError:filesystem_grant_failed``. Nothing about that is a
# statement about the work, and no diff the candidate writes next time changes
# it, which is exactly ``CAUSE_SANDBOX_UNSUPPORTED``'s hold-until-remediation
# shape rather than a retry.
#
# ONLY THAT ONE CODE IS PLACED (rework round 1). ``sandbox_filesystem_denied``
# is recognised -- it names the measured Bun/codex denials far better than
# ``runtime_error`` ever did -- but it stays out of this set and out of
# ``_REASON_CAUSE``, because ``_OS_FILESYSTEM_DENIAL`` reads WORKER-CONTROLLED
# stderr: a candidate whose own tests raise ``PermissionError: [WinError 32]``,
# or whose Node build prints ``EACCES``, mints it just as readily as a container
# that was never granted a path. Placed as ``transient`` it would have the
# launcher requeue that card through ``task_store.mark_transient_retry`` until
# the retry budget was spent, instead of reworking a real defect. Unplaced, it
# falls into ``_DISCLAIMED_REASONS`` below and the card reaches a manager.
_SANDBOX_REASONS: frozenset[str] = frozenset({_SANDBOX_FILESYSTEM_GRANT_FAILED})

REASON_DISPOSITION: dict[str, str] = {
    **{reason: FAILURE_CLASS_DEFECT for reason in _DEFECT_REASONS},
    **{reason: FAILURE_CLASS_TRANSIENT for reason in _TRANSIENT_REASONS},
    **{reason: FAILURE_CLASS_CREDENTIAL for reason in _CREDENTIAL_REASONS},
    **_provider_refused_disposition(),
    # NF-2026-01018: the VS Code LM launcher refused THIS WORKER'S OWN TURN after
    # inspecting it -- no staged semantic edit, a spent turn or finalization
    # budget with no progress, a tool outside its allowlist, an answer outside
    # the text protocol, an edit response that could not be applied. That is the
    # same species of evidence as the mandatory-output validator's refusal: this
    # repository's own finding about the attempt, which is the only thing allowed
    # to earn ``defect``. The transport/host codes beside them are NOT placed --
    # a cancellation or an unavailable MCP host says nothing about the work.
    **{code: FAILURE_CLASS_DEFECT for code in _VSCODE_LM_BEHAVIOUR_CODES},
    **{reason: FAILURE_CLASS_TRANSIENT for reason in _SANDBOX_REASONS},
    # NF-2026-01136: the launcher's own spawn_failed verdict is a control-plane
    # fact about the sandbox, never the candidate's work -- same shape as the
    # other launcher-minted sandbox reasons above.
    "sandbox_spawn_failed": FAILURE_CLASS_TRANSIENT,
    # NF-2026-01749: the route cannot speak the tool protocol; a distinct route can.
    PROVIDER_TEXT_TOOL_CALL_PROTOCOL: FAILURE_CLASS_TRANSIENT,
    # NF-2026-00993: the launcher's own verdict that an OpenCode worker never
    # reached its worker MCP tools -- infrastructure, never the candidate's work.
    WORKER_MCP_TOOLS_UNAVAILABLE: FAILURE_CLASS_TRANSIENT,
    # NF-2026-02464: the finalization reason for a claude worker MCP server that
    # failed to connect in a no-change attempt -- infrastructure, never the work.
    WORKER_MCP_CONNECT_FAILED: FAILURE_CLASS_TRANSIENT,
}

# Reasons deliberately left unplaced, and why they cannot be placed:
#
#   * every remaining control-plane reason states that the CARD ROW moved or
#     that this finalizer could not act (``not_processing``, ``not_claimed``,
#     ``claim_ownership_lost``, ``finalizer_retries_exhausted``, ...). None of
#     them says anything about the work or about the provider.
#   * every terminal STATE name is an envelope label. ``worker_failed`` is the
#     exact string this whole card exists because it means nothing.
#   * every PROSE ``_SIGNATURES`` code is a heuristic over untrusted text -- see
#     the section header for why none of those may place a card. The whole-token
#     launcher-minted codes in that same table are the named exception
#     (NF-2026-01018) and are placed above; the transport/host half of the VS
#     Code LM vocabulary, and the ``vscode_lm_request_failed`` wrapper that names
#     only "the bridge turn failed", are recognised and land here.
#   * ``sandbox_filesystem_denied`` lands here for the same reason, even though
#     its name is precise: its pattern is prose over WORKER-CONTROLLED stderr,
#     not a literal AIWorkHub minted, so it may describe the failure and must
#     not choose the response to it.
#   * ``provider_refused`` and ``cause_not_distinguished_by_response`` are the
#     classifier's own admissions that the cause was NOT distinguished.
_DISCLAIMED_REASONS: frozenset[str] = (
    frozenset(_CONTROL_PLANE_REASONS)
    | frozenset(_TERMINAL_STATE_NAMES)
    | frozenset(_LAUNCHER_MINTED_REASONS)
    | frozenset(code for _pattern, code in _SIGNATURES)
    | frozenset(_PROVIDER_REFUSAL_REASONS)
    | {_UNCLASSIFIED, _UNRECOGNIZED}
) - frozenset(REASON_DISPOSITION)


def unclassified_reason_constants() -> tuple[str, ...]:
    """Reason constants this taxonomy neither places nor disclaims.

    Empty by construction today. A constant added to any of the vocabularies
    above lands in neither set, so
    ``test_every_reason_constant_is_placed_or_disclaimed`` fails on it -- the
    same gate ``dependency_autolaunch.unclassified_denial_reasons`` provides
    for launch denials, for the same reason: a new reason must not be able to
    arrive silently unclassified.
    """
    return tuple(sorted(
        token
        for token in _REASON_CONSTANTS
        if token not in REASON_DISPOSITION and token not in _DISCLAIMED_REASONS
    ))


def _embedded_objects(text: object, depth: int) -> list[dict[str, Any]]:
    """Return JSON objects a provider nested INSIDE a message string.

    The Codex CLI forwards the upstream provider's own error body as a quoted
    JSON string in ``message`` rather than as an object -- measured on the 13
    byte-identical ``gpt-5.4`` failures, whose outer line carries no status at
    all while the nested body carries ``status: 400`` and
    ``error.type: invalid_request_error``. Reading only the outer line loses
    every typed field the provider actually sent.

    Bounded on all three axes (depth, byte length, one object per string) and
    parsed, never pattern-matched: a string that is not JSON yields nothing.
    """
    if depth > _MAX_EMBEDDED_DEPTH or not isinstance(text, str):
        return []
    if not text or len(text) > _MAX_EMBEDDED_BYTES:
        return []
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return []
    try:
        obj = json.loads(text[start : end + 1])
    except (TypeError, ValueError):
        return []
    return [obj] if isinstance(obj, dict) else []


def embedded_provider_objects(text: object) -> list[dict[str, Any]]:
    """Public entry to :func:`_embedded_objects` for one un-nested message.

    ``process_launcher``'s provider-boundary detectors read the same streams
    this module reads, so the rule for "what did the provider actually send"
    lives in ONE place. Two implementations of it would drift, and the drift
    would show up as a route seal that matches nothing on a real log.
    """
    return _embedded_objects(text, 0)


def _opencode_session_id(event: dict[str, Any]) -> str:
    containers: list[dict[str, Any]] = [event]
    props = event.get("properties")
    if isinstance(props, dict):
        containers.append(props)
        nested_part = props.get("part")
        if isinstance(nested_part, dict):
            containers.append(nested_part)
    part = event.get("part")
    if isinstance(part, dict):
        containers.append(part)
    info = event.get("info")
    if isinstance(info, dict):
        containers.append(info)
    for container in containers:
        for key in ("sessionID", "session_id"):
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:128]
    if isinstance(info, dict):
        value = info.get("id")
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return ""


def _opencode_parent_id(event: dict[str, Any]) -> str:
    containers: list[Any] = [
        event,
        event.get("properties"),
        event.get("info"),
        event.get("part"),
    ]
    props = event.get("properties")
    if isinstance(props, dict):
        containers.append(props.get("part"))
    for container in containers:
        if not isinstance(container, dict):
            continue
        value = container.get("parentID")
        if value is None:
            value = container.get("parent_id")
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return ""


def _opencode_is_step_finish(event: dict[str, Any]) -> bool:
    kind = str(event.get("type") or "").strip().lower().replace("-", "_")
    if kind == "step_finish":
        return True
    part = event.get("part")
    if isinstance(part, dict) and str(part.get("type") or "").strip().lower().replace("-", "_") == "step_finish":
        return True
    props = event.get("properties")
    if isinstance(props, dict):
        part = props.get("part")
        if isinstance(part, dict) and str(part.get("type") or "").strip().lower().replace("-", "_") == "step_finish":
            return True
    return False


def _opencode_idle_session(event: dict[str, Any]) -> str:
    kind = str(event.get("type") or "").strip().lower()
    if kind in {"session.idle", "session_idle"}:
        return _opencode_session_id(event)
    if kind in {"session.status", "session_status"}:
        props = event.get("properties") if isinstance(event.get("properties"), dict) else event
        status = props.get("status") if isinstance(props, dict) else None
        status_type = ""
        if isinstance(status, dict):
            status_type = str(status.get("type") or "").strip().lower()
        elif isinstance(status, str):
            status_type = status.strip().lower()
        if status_type == "idle":
            return _opencode_session_id(event)
    return ""


def _opencode_completed_session(event: dict[str, Any]) -> str:
    info = event.get("info") if isinstance(event.get("info"), dict) else event
    if not isinstance(info, dict):
        return ""
    time = info.get("time")
    if not isinstance(time, dict):
        return ""
    completed = time.get("completed")
    if completed in (None, "", False):
        return ""
    if isinstance(completed, (int, float)) and completed <= 0:
        return ""
    session = _opencode_session_id(event)
    if session:
        return session
    value = info.get("id")
    if isinstance(value, str) and value.strip():
        return value.strip()[:128]
    return ""


def _record_opencode_terminal(event: dict[str, Any], found: dict[str, Any]) -> None:
    steps = found.setdefault("_oc_steps", set())
    idle = found.setdefault("_oc_idle", set())
    completed = found.setdefault("_oc_completed", set())
    children = found.setdefault("_oc_children", set())
    session = _opencode_session_id(event)
    parent = _opencode_parent_id(event)
    if _opencode_is_step_finish(event) and session:
        steps.add(session)
        if parent:
            children.add(session)
    idle_session = _opencode_idle_session(event)
    if idle_session:
        idle.add(idle_session)
        if parent:
            children.add(idle_session)
    completed_session = _opencode_completed_session(event)
    if completed_session:
        completed.add(completed_session)
        if parent:
            children.add(completed_session)
    messages = event.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages[:64]:
        if not isinstance(message, dict):
            continue
        parts = message.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts[:64]:
            if not isinstance(part, dict):
                continue
            if str(part.get("type") or "").strip().lower().replace("-", "_") != "step_finish":
                continue
            part_session = _opencode_session_id(part) or _opencode_session_id(message) or session
            part_parent = _opencode_parent_id(part) or _opencode_parent_id(message) or parent
            if part_session:
                steps.add(part_session)
                if part_parent:
                    children.add(part_session)


_OPENCODE_TOOL_PART_TYPES = frozenset({"tool", "tool_use", "tool_call", "tool_result"})
_OPENCODE_TOOL_EVENT_KINDS = frozenset({"tool", "tool_use", "tool_call"})
_TEXT_TOOL_CALL_TAGS = ("tool_call", "function_call", "function_calls", "tool_use", "invoke")
_TEXT_TOOL_CALL_SCAN_CHARS = 65536


def _opencode_part_type(part: dict[str, Any]) -> str:
    return str(part.get("type") or "").strip().lower().replace("-", "_")


def _opencode_event_parts(event: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """The event's parts, at most 64 per list, and whether any list ran past that cap."""
    parts: list[dict[str, Any]] = []
    props = event.get("properties")
    for candidate in (event.get("part"), props.get("part") if isinstance(props, dict) else None):
        if isinstance(candidate, dict):
            parts.append(candidate)
    messages = event.get("messages")
    messages = messages if isinstance(messages, list) else []
    capped = len(messages) > 64
    for message in messages[:64]:
        message_parts = message.get("parts") if isinstance(message, dict) else None
        if not isinstance(message_parts, list):
            continue
        capped = capped or len(message_parts) > 64
        parts.extend(part for part in message_parts[:64] if isinstance(part, dict))
    return parts, capped


def _text_has_tool_call_block(text: str) -> bool:
    """True iff ``text`` holds an opening and a closing tag of one tool-call element."""
    lowered = text[:_TEXT_TOOL_CALL_SCAN_CHARS].lower()
    for tag in _TEXT_TOOL_CALL_TAGS:
        opener = "<" + tag
        start = lowered.find(opener)
        while start != -1:
            end = start + len(opener)
            if end < len(lowered) and lowered[end] in " \t\r\n>/":
                if lowered.find("</" + tag, end) != -1:
                    return True
                break
            start = lowered.find(opener, end)
    return False


def _record_opencode_text_tool_call(event: dict[str, Any], kind: str, found: dict[str, Any]) -> None:
    """Note an opencode ``text`` part carrying a tool call written as XML, and any structured tool part.

    Only the stream's own ``text`` event with a ``text`` part is read, so a
    model's tool use, a Claude/Codex message, or a prompt echo is never the source.
    """
    if kind in _OPENCODE_TOOL_EVENT_KINDS:
        found["_oc_tool_part"] = True
    text_part = event.get("part") if kind == "text" else None
    parts, capped = _opencode_event_parts(event)
    if capped:
        # A capped listing cannot prove the rest holds no tool part: fail closed.
        found["_oc_tool_part"] = True
    for part in parts:
        part_type = _opencode_part_type(part)
        if part_type in _OPENCODE_TOOL_PART_TYPES:
            found["_oc_tool_part"] = True
        elif part is text_part and part_type == "text" and not found["_oc_text_tool_call"]:
            text = part.get("text")
            if isinstance(text, str) and _text_has_tool_call_block(text):
                found["_oc_text_tool_call"] = True


def opencode_stream_has_tool_part(stdout_path: str | Path | None) -> bool:
    """True iff the WHOLE opencode stream may hold a structured tool part.

    Fail-closed: an unreadable file or an over-long line cannot prove the run
    made zero tool calls, so it answers True. Each line is capped at
    MAX_OPENCODE_SCAN_LINE_BYTES and the scan never reads past the size at open.
    """
    fd = _open_nofollow_fd(stdout_path)
    if fd is None:
        return True
    try:
        with os.fdopen(fd, "rb") as handle:
            remaining = os.fstat(handle.fileno()).st_size
            while remaining > 0:
                raw_line = handle.readline(min(MAX_OPENCODE_SCAN_LINE_BYTES + 1, remaining))
                if not raw_line:
                    break
                remaining -= len(raw_line)
                if len(raw_line) > MAX_OPENCODE_SCAN_LINE_BYTES:
                    return True
                if b"tool" not in raw_line:
                    continue
                line = _frame_payload(raw_line.decode("utf-8", errors="replace"))
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                found: dict[str, Any] = {"_oc_tool_part": False, "_oc_text_tool_call": True}
                _record_opencode_text_tool_call(event, str(event.get("type") or "").strip().lower(), found)
                if found["_oc_tool_part"]:
                    return True
    except OSError:
        return True
    return False


def _record_worker_mcp_stream(
    event: dict[str, Any], kind: str, subtype: str, found: dict[str, Any],
) -> None:
    """Note a failed AIWorkHub worker MCP server in the CLI's init event, and any edit tool call."""
    if kind == "system" and subtype == "init":
        servers = event.get("mcp_servers")
        for server in servers[:64] if isinstance(servers, list) else ():
            if (
                isinstance(server, dict)
                and str(server.get("name") or "").startswith(_WORKER_MCP_SERVER_PREFIX)
                and str(server.get("status") or "").strip().lower() == "failed"
            ):
                found["_mcp_failed"] = True
        return
    if kind != "assistant":
        return
    message = event.get("message")
    blocks = message.get("content") if isinstance(message, dict) else None
    for block in blocks[:256] if isinstance(blocks, list) else ():
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = str(block.get("name") or "")
        if name in _EDIT_TOOL_NAMES or name.endswith(_EDIT_TOOL_SUFFIX):
            found["_edited"] = True


def _harvest_provider_event(event: object, found: dict[str, Any], depth: int = 0) -> None:
    """Fold one typed provider event into the accumulating signal.

    Only named fields are read. The first status and the first recognised code
    win, so a nested upstream body cannot be overwritten by a later generic
    wrapper, and no branch ever stores a slice of the event.
    """
    if depth > _MAX_EMBEDDED_DEPTH or not isinstance(event, dict):
        return
    kind = str(event.get("type") or "").strip().lower()
    subtype = str(event.get("subtype") or "").strip().lower()
    status = None
    for field in ("api_error_status", "error_status", "status"):
        candidate = event.get(field)
        if isinstance(candidate, int) and not isinstance(candidate, bool):
            status = candidate
            break
    if status is not None and found["status"] is None and 100 <= status <= 599:
        found["status"] = status

    body = event.get("error")
    message = event.get("message") if isinstance(event.get("message"), str) else ""
    code = ""
    if isinstance(body, str):
        code = body.strip().lower()
    elif isinstance(body, dict):
        code = str(body.get("code") or body.get("type") or "").strip().lower()
        # OpenCode nests its HTTP status in error.status; only an account-balance status is read.
        nested_status = body.get("status")
        if (
            kind in _PROVIDER_OWNED_MESSAGE_TYPES
            and found["status"] is None
            and isinstance(nested_status, int)
            and not isinstance(nested_status, bool)
            and PROVIDER_STATUS_DISPOSITION.get(nested_status) == FAILURE_CLASS_CREDENTIAL
        ):
            found["status"] = nested_status
        if not message and isinstance(body.get("message"), str):
            message = body["message"]
        data = body.get("data")
        if not message and isinstance(data, dict) and isinstance(data.get("message"), str):
            message = data["message"]
    if not code and kind == "result" and event.get("is_error") is True:
        # The Claude CLI's own fixed sentence for its per-response
        # output-token cap -- CLI-minted, not model prose, and read only
        # from the ``result`` envelope's own ``result`` field, never from
        # message content, so it cannot be forged the way
        # ``test_worker_prose_cannot_forge_a_route_failure`` forbids.
        result_text = event.get("result")
        if (
            isinstance(result_text, str)
            and result_text.startswith("API Error: Claude's response exceeded the ")
            and " output token maximum" in result_text
        ):
            code = "max_output_tokens"
        elif (
            isinstance(result_text, str)
            and result_text.startswith("API Error:")
            and _PROVIDER_UNREACHABLE_RESULT_RE.search(result_text)
        ):
            code = "provider_unreachable"
    # A network transport code is read only from the structured error field of a
    # provider-owned envelope, never from message text or an assistant event.
    if (
        code.upper() in _NETWORK_TRANSPORT_CODES
        and (kind in _TRANSPORT_ERROR_KINDS or (kind == "result" and event.get("is_error") is True))
    ):
        found["_transport"] = True
    if depth == 0 and kind not in _PRE_TURN_EVENT_KINDS:
        found["_turn"] = True
    # NF-2026-02085: a balance refusal outranks an envelope label that places
    # nothing (``invalid_request_error`` is what DeepSeek's 402 body carries).
    if (
        PROVIDER_CODE_DISPOSITION.get(code, FAILURE_CLASS_UNKNOWN) == FAILURE_CLASS_UNKNOWN
        and provider_event_names_balance_exhaustion(event)
    ):
        code = _BALANCE_CODE
    if code and not found["code"] and code in PROVIDER_CODE_DISPOSITION:
        # The KEY object is stored, never the parsed argument, so no provider
        # byte can reach a durable field through this path.
        found["code"] = next(key for key in PROVIDER_CODE_DISPOSITION if key == code)

    _record_opencode_terminal(event, found)
    _record_opencode_text_tool_call(event, kind, found)
    _record_worker_mcp_stream(event, kind, subtype, found)

    if not found["envelope"]:
        if (
            kind == "result"
            and event.get("is_error") is True
            and str(event.get("terminal_reason") or "").strip().lower() == "api_error"
        ):
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[0]
        elif kind == "system" and subtype == "api_retry":
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[1]
        elif kind in {"error", "session.error", "session_error"}:
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[2]
        elif kind == "turn.failed":
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[3]

    # UNWRAP ONLY A PROVIDER-OWNED ENVELOPE'S MESSAGE.  An ``assistant`` line's
    # ``message`` is the MODEL's own content, so unwrapping one would let a
    # worker mint any provider body it liked simply by printing it -- exactly
    # what ``test_worker_prose_cannot_forge_a_route_failure`` forbids, and what
    # an unrestricted unwrap regressed. Only ``error``/``turn.failed``, the two
    # envelopes a CLI writes about a failed request rather than about model
    # output, carry a nested body worth reading.
    if kind in _PROVIDER_OWNED_MESSAGE_TYPES:
        for nested in _embedded_objects(message, depth):
            _harvest_provider_event(nested, found, depth + 1)


def provider_terminal_signal(
    text: str | None, *, structured_tool_seen: bool = False, plain_text: bool = False,
) -> dict[str, Any]:
    """Read the PROVIDER's own typed terminal envelope out of a bounded tail.

    Returns ``{"status", "code", "envelope"}`` where ``status`` is a bounded
    int or ``None``, ``code`` is an element of ``PROVIDER_CODE_DISPOSITION`` or
    ``""``, and ``envelope`` is an element of ``_PROVIDER_TERMINAL_ENVELOPES``
    or ``""``. Every returned string is this module's own constant.

    WHY A TAIL IS SOUND EVIDENCE. The tail is the LAST bytes of the stream, and
    a provider CLI writes its terminal envelope last, by construction. Model
    prose that happened to look like one of these envelopes would have to be
    the final line of the stream to be read at all, which is the same anchor
    ``_provider_auth_failure_from_output`` has always relied on. It is not
    proof against a determined forger, and it is not asked to be: a forged
    ``transient`` costs the card's bounded retry budget and nothing else, and a
    forged ``credential`` pauses a lane and destroys no work.
    """
    found: dict[str, Any] = {
        "status": None,
        "code": "",
        "envelope": "",
        "_mcp_failed": False,
        "_edited": False,
        "_oc_steps": set(),
        "_oc_idle": set(),
        "_oc_completed": set(),
        "_oc_children": set(),
        "_oc_text_tool_call": False,
        "_oc_tool_part": False,
        "_transport": False,
        "_turn": False,
    }
    for index, raw_line in enumerate(str(text or "").splitlines()):
        if index >= _MAX_SIGNAL_LINES:
            break
        line = raw_line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line.startswith("{"):
            if (
                plain_text
                and not found["code"]
                and _BALANCE_STATUS_PHRASE.search(line[:_MAX_EMBEDDED_BYTES])
            ):
                found["code"] = _BALANCE_CODE
                found["envelope"] = found["envelope"] or _PROVIDER_TERMINAL_ENVELOPES[2]
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        _harvest_provider_event(event, found)
    if not found["envelope"]:
        children = found["_oc_children"]
        steps = found["_oc_steps"] - children
        if found["_oc_idle"] & steps:
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[4]
        elif found["_oc_completed"] & steps:
            found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[5]
    if (
        found["_mcp_failed"]
        and not found["_edited"]
        and not found["code"]
        and not found["envelope"]
        and found["status"] is None
    ):
        found["code"] = WORKER_MCP_CONNECT_FAILED
        found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[6]
    # A network transport code in a provider-owned error envelope, with no model
    # or tool turn and no edit before it, means the provider was never reached.
    # Any turn (model prose or tool call, opencode step or tool part) keeps the
    # existing classification: the failure may then be the candidate's.
    if (
        found["_transport"]
        and not found["_turn"]
        and not found["_edited"]
        and not found["_oc_steps"]
        and not found["_oc_tool_part"]
        and not structured_tool_seen
        and not found["code"]
    ):
        found["code"] = "provider_unreachable"
        found["envelope"] = found["envelope"] or _PROVIDER_TERMINAL_ENVELOPES[2]
    # A clean opencode turn end (idle/step-finish) names no cause; plain-text tool
    # calls with zero structured tool parts is the cause. Any real provider error,
    # status or code already decided stays decided.
    if (
        found["_oc_text_tool_call"]
        and not found["_oc_tool_part"]
        and not structured_tool_seen
        and not found["code"]
        and found["status"] is None
        and found["envelope"] in {"", _PROVIDER_TERMINAL_ENVELOPES[4], _PROVIDER_TERMINAL_ENVELOPES[5]}
    ):
        found["code"] = PROVIDER_TEXT_TOOL_CALL_PROTOCOL
        found["envelope"] = _PROVIDER_TERMINAL_ENVELOPES[7]
    return {
        "status": found["status"],
        "code": found["code"],
        "envelope": found["envelope"],
    }


def opencode_recovered_exit(adapter_id: str | None, stdout_path: str | Path | None) -> bool:
    """True iff an opencode_cli stream contains an error event that is not the final event.

    Scans the WHOLE stdout stream, one line at a time: a mid-session provider
    error the model recovered from can sit far past any bounded tail. Each
    line is capped at MAX_OPENCODE_SCAN_LINE_BYTES and the scan never reads
    past the file's size at open time, so a newline-free or still-growing log
    cannot be pulled into memory unbounded.
    """
    if adapter_id != "opencode_cli":
        return False
    fd = _open_nofollow_fd(stdout_path)
    if fd is None:
        return False
    saw_error = False
    ended_in_error = False
    try:
        with os.fdopen(fd, "rb") as handle:
            remaining = os.fstat(handle.fileno()).st_size
            while remaining > 0:
                raw_line = handle.readline(min(MAX_OPENCODE_SCAN_LINE_BYTES + 1, remaining))
                if not raw_line:
                    break
                remaining -= len(raw_line)
                if len(raw_line) > MAX_OPENCODE_SCAN_LINE_BYTES:
                    return False
                line = _frame_payload(raw_line.decode("utf-8", errors="replace"))
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    continue
                if not isinstance(event, dict):
                    continue
                event_type = str(event.get("type") or "").strip().lower()
                ended_in_error = event_type in {"error", "session.error", "session_error"}
                saw_error = saw_error or ended_in_error
    except OSError:
        return False
    return saw_error and not ended_in_error


def recovered_exit_code(adapter_id: str | None, stdout_path: str | Path | None, exit_code: int | None) -> int | None:
    """Return 0 when ``exit_code`` is 1 and the opencode stream recovered, else ``exit_code`` unchanged.

    Only the provider's own error exit (1) may be promoted; crash/signal codes
    (-9, 137, ...) are never masked.
    """
    if exit_code == 1 and opencode_recovered_exit(adapter_id, stdout_path):
        return 0
    return exit_code


def disposition_for_reason(reason: str | None) -> str:
    """Class named by a reason constant THIS repository minted, else ``unknown``.

    Only a reason that parses completely as a module constant is read; a string
    carrying anything else falls through, exactly as ``recognised_reason`` does.
    """
    token = str(reason or "").strip().split(":")[0]
    return REASON_DISPOSITION.get(token, FAILURE_CLASS_UNKNOWN)


def _legacy_failure_disposition(
    *,
    refusal_kind: str | None = None,
    reason: str | None = None,
    stdout_tail: str | None = None,
    stderr_tail: str | None = None,
    structured_tool_seen: bool = False,
) -> dict[str, Any]:
    """The R4 three-way class and the evidence string that named it.

    PRECEDENCE, and why. A refusal kind already established at the provider
    boundary is read first: ``process_launcher`` held the provider's response
    body when it minted that kind, which is strictly more evidence than a log
    tail retains. A control-plane reason this repository minted is read next --
    it states why the control plane refused, which is the reason the terminal
    event exists at all. The provider tail is read last, and only to place what
    the first two left unplaced.

    ``evidence`` is assembled from module constants and a bounded int only.
    Kept as its own function so the legacy fields every existing reader pins
    are produced by exactly the code that always produced them, and the typed
    disposition is layered on top rather than reimplementing them.
    """
    kind = str(refusal_kind or "").strip().lower()
    if kind in REFUSAL_KIND_DISPOSITION:
        placed = REFUSAL_KIND_DISPOSITION[kind]
        if placed != FAILURE_CLASS_UNKNOWN:
            named = next(key for key in REFUSAL_KIND_DISPOSITION if key == kind)
            return {
                "failure_class": placed,
                "evidence": f"refusal_kind={named}",
                "provider_status": None,
                "provider_code": "",
                "envelope": "",
            }

    reason_class = disposition_for_reason(reason)
    if reason_class != FAILURE_CLASS_UNKNOWN:
        token = str(reason or "").strip().split(":")[0]
        named = next(key for key in REASON_DISPOSITION if key == token)
        return {
            "failure_class": reason_class,
            "evidence": f"control_plane_reason={named}",
            "provider_status": None,
            "provider_code": "",
            "envelope": "",
        }

    # NF-2026-02085: only stderr (the CLI's own channel, never model output) may
    # carry a balance sentence as plain text; stdout is read as typed JSON only.
    for is_stderr, tail in ((True, stderr_tail), (False, stdout_tail)):
        signal = provider_terminal_signal(
            tail, structured_tool_seen=structured_tool_seen, plain_text=is_stderr,
        )
        if signal["envelope"] not in _PROVIDER_TERMINAL_ENVELOPES:
            continue
        code = str(signal["code"])
        status = signal["status"]
        if PROVIDER_CODE_DISPOSITION.get(code, FAILURE_CLASS_UNKNOWN) != FAILURE_CLASS_UNKNOWN:
            return {
                "failure_class": PROVIDER_CODE_DISPOSITION[code],
                "evidence": f"provider_code={code}",
                "provider_status": status,
                "provider_code": code,
                "envelope": signal["envelope"],
            }
        placed_status = PROVIDER_STATUS_DISPOSITION.get(status, FAILURE_CLASS_UNKNOWN)
        if placed_status != FAILURE_CLASS_UNKNOWN:
            return {
                "failure_class": placed_status,
                "evidence": f"provider_status={status}",
                "provider_status": status,
                "provider_code": code,
                "envelope": signal["envelope"],
            }
        return {
            "failure_class": FAILURE_CLASS_UNKNOWN,
            "evidence": f"{_ENVELOPE_NAMES_NO_CLASS}={signal['envelope']}",
            "provider_status": status,
            "provider_code": code,
            "envelope": signal["envelope"],
        }

    return {
        "failure_class": FAILURE_CLASS_UNKNOWN,
        "evidence": _NO_PROVIDER_ENVELOPE,
        "provider_status": None,
        "provider_code": "",
        "envelope": "",
    }


def failure_disposition(
    *,
    refusal_kind: str | None = None,
    reason: str | None = None,
    stdout_tail: str | None = None,
    stderr_tail: str | None = None,
    terminal_state: str | None = None,
    structured_tool_seen: bool = False,
) -> dict[str, Any]:
    """Name the class of one terminal failure, the typed action it selects, and
    the evidence that named both.

    The legacy ``failure_class``/``evidence``/``provider_*``/``envelope`` fields
    are byte-identical to what this function has always returned; the typed
    fields (``cause``/``cause_owner``/``action``/``retry_scope``/
    ``provider_launched``/``candidate_bytes_preserved``/
    ``evidence_authority``) are the canonical disposition projected off the
    SAME resolved evidence, so a reader of either half can never disagree with
    a reader of the other.
    """
    legacy = _legacy_failure_disposition(
        refusal_kind=refusal_kind,
        reason=reason,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        structured_tool_seen=structured_tool_seen,
    )
    cause, authority = _tail_cause(
        evidence=str(legacy["evidence"]),
        provider_code=str(legacy["provider_code"]),
        provider_status=legacy["provider_status"],
    )
    if cause == CAUSE_NOT_ESTABLISHED:
        # The tail named nothing. A reason or a terminal state this repository
        # minted may still name the cause -- that is structured evidence, not
        # prose, and leaving it unread is how ``not_processing`` used to become
        # a blind relaunch.
        fallback = failure_disposition_from_substatus(
            terminal_substatus=terminal_state, reason=reason,
        )
        cause = str(fallback["cause"])
        authority = str(fallback["evidence_authority"])
    typed = _typed_disposition(
        cause=cause,
        evidence_authority=authority,
        evidence=str(legacy["evidence"]),
        terminal_state=terminal_state,
        failure_class=str(legacy["failure_class"]),
        provider_status=legacy["provider_status"],
        provider_code=str(legacy["provider_code"]),
        envelope=str(legacy["envelope"]),
    )
    return {**typed, **legacy}


def failure_disposition_from_paths(
    *,
    state: str | None,
    error: str | None = None,
    refusal_kind: str | None = None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
    cancelled: bool = False,
) -> dict[str, Any]:
    """``failure_disposition`` over the same bounded log tails the classifier reads.

    A cancelled or verdict-free outcome is never dispositioned: there is no
    failure to retry, pause a lane for, or blame on the card. It still carries
    the typed shape, so a dispatcher never has to special-case a missing key --
    a cancelled outcome is ``cancellation_final`` and a verdict-free one is
    ``manager_judgment_unknown``, and neither starts a provider.
    """
    state_norm = str(state or "").strip().lower()
    if cancelled or state_norm in _NO_VERDICT_STATES:
        typed = _typed_disposition(
            cause=(
                CAUSE_CANCELLED if cancelled or state_norm in _CANCELLED_STATES
                else CAUSE_NOT_ESTABLISHED
            ),
            evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
            evidence="no_failure_verdict",
            terminal_state=state_norm,
        )
        return {
            **typed,
            "failure_class": FAILURE_CLASS_UNKNOWN,
            "evidence": "no_failure_verdict",
            "provider_status": None,
            "provider_code": "",
            "envelope": "",
        }
    stdout_tail = _read_log_tail(stdout_path)
    stderr_tail = _read_log_tail(stderr_path)
    disposition = failure_disposition(
        refusal_kind=refusal_kind,
        reason=error,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        terminal_state=state,
    )
    if disposition["provider_code"] != PROVIDER_TEXT_TOOL_CALL_PROTOCOL:
        return disposition
    # The tail drops whole lines at its far edge and the signal reader stops after
    # _MAX_SIGNAL_LINES lines, so a structured tool part elsewhere in the stream is
    # invisible to it; only the bounded whole-stream check can prove zero tool calls.
    if opencode_stream_has_tool_part(stdout_path):
        return failure_disposition(
            refusal_kind=refusal_kind,
            reason=error,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            terminal_state=state,
            structured_tool_seen=True,
        )
    return disposition


def no_effect_failure_reason(stdout_path: str | Path | None) -> str:
    """The launcher-minted reason for a writable attempt that changed nothing.

    NF-2026-02464: ``worker_mcp_connect_failed`` when the provider's own stream-json
    init event named an ``aiworkhub_worker*`` MCP server ``failed`` (read through the
    same typed signal reader as every other provider envelope, so a clean ``result``
    success line cannot hide it); ``provider_no_effect`` otherwise. Both strings are
    this module's own constants.
    """
    signal = provider_terminal_signal(_read_log_tail(stdout_path))
    if signal["code"] == WORKER_MCP_CONNECT_FAILED:
        return WORKER_MCP_CONNECT_FAILED
    return PROVIDER_NO_EFFECT


# NF-2026-01190: the ONE bounded provider-error summary a launch_failed /
# worker_failed terminal record carries, so ``first_failure`` can name the
# provider's own status/code and a typed class from stored records instead of
# ``unknown``. Machine-shaped fields only: free-form provider text never persists.
PROVIDER_ERROR_SUMMARY_SCHEMA = "aiworkhub.provider_error_summary.v1"
PROVIDER_FAILURE_AUTH = "provider_auth"
PROVIDER_FAILURE_CONFIG = "provider_config"
PROVIDER_FAILURE_QUOTA = "provider_quota"
PROVIDER_FAILURE_ERROR = "provider_error"
_PROVIDER_SUMMARY_STATES = frozenset({"launch_failed", "worker_failed"})
_PROVIDER_SUMMARY_MAX_LINES = 400
_PROVIDER_SUMMARY_TAIL_BYTES = 256 * 1024
_PROVIDER_SUMMARY_ENVELOPES = frozenset({"error", "session.error", "session_error", "turn.failed"})
_PROVIDER_AUTH_CODES = frozenset({
    "authentication_failed", "authentication_error", "unauthorized",
    "invalid_api_key", "permission_denied", "forbidden",
})
_PROVIDER_CONFIG_RE = re.compile(
    r"\b(?:api[ _-]?key|credentials?|access[ _-]?token|auth(?:entication)?[ _-]?token)s?\b"
    r"[^\n]{0,80}?\bnot[ _]+(?:configured|set|found|provided)\b"
    r"|\b(?:missing|no)[ _]+(?:api[ _-]?key|credentials?)\b",
    re.IGNORECASE,
)
_PROVIDER_QUOTA_RE = re.compile(
    r"quota|rate[ _-]?limit|session[ _-]?limit|usage[ _-]?limit|insufficient[ _-]?balance",
    re.IGNORECASE,
)
_PROVIDER_MACHINE_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9._:/-]{0,127}$")
_PROVIDER_SECRET_RE = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+"
    r"|\b(?:sk|pk|rk|ghp|gho|ghs|xox[abps])[-_][A-Za-z0-9_-]{6,}"
    r"|\b(?:api[_-]?key|x-api-key|token|secret|password|authorization)\b\s*[:=]\s*"
    r"(?:(?:bearer|basic)\s+)?\S+"
    r"|(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*\d)(?=[A-Za-z0-9_-]*[A-Za-z])[A-Za-z0-9_-]{32,}"
)


def _provider_machine_code(value: object) -> str:
    code = str(value or "").strip().lower() if isinstance(value, str) else ""
    if not _PROVIDER_MACHINE_CODE_RE.match(code) or _PROVIDER_SECRET_RE.search(code):
        return ""
    return code


_PROVIDER_STRING_CODE_RE = re.compile(r"^[a-z]+(?:[._][a-z0-9]+)+$")


def _provider_string_code(value: str) -> str:
    """A machine code taken from free-form text only when it is separator-shaped."""
    code = _provider_machine_code(value)
    return code if _PROVIDER_STRING_CODE_RE.match(code) else ""


def _provider_http_status(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def provider_failure_class(
    http_status: object = None, error_code: object = "", message: object = "",
) -> str:
    """Typed class of one provider error: auth, config, quota, else error."""
    code = str(error_code or "").strip().lower()
    text = str(message or "")
    status = _provider_http_status(http_status)
    if _PROVIDER_CONFIG_RE.search(f"{code} {text}"):
        return PROVIDER_FAILURE_CONFIG
    if status in (402, 429) or _PROVIDER_QUOTA_RE.search(code):
        return PROVIDER_FAILURE_QUOTA
    if (
        status in (401, 403)
        or code in _PROVIDER_AUTH_CODES
        or code.startswith("oauth_")
        or "authentication" in code
        or "credential" in code
    ):
        return PROVIDER_FAILURE_AUTH
    if _PROVIDER_QUOTA_RE.search(text):
        return PROVIDER_FAILURE_QUOTA
    return PROVIDER_FAILURE_ERROR


def _provider_error_fields(event: object) -> tuple[int | None, str, str] | None:
    """Status/code/message of ONE provider- or CLI-owned error envelope."""
    if not isinstance(event, dict):
        return None
    kind = str(event.get("type") or "").strip().lower()
    subtype = str(event.get("subtype") or "").strip().lower()
    assistant = kind == "assistant" and event.get("is_api_error_message") is True
    if not (
        (kind == "result" and event.get("is_error") is True)
        or (kind == "system" and subtype == "api_retry")
        or assistant
        or kind in _PROVIDER_SUMMARY_ENVELOPES
    ):
        return None
    status = None
    for field in ("api_error_status", "error_status", "status"):
        status = _provider_http_status(event.get(field))
        if status is not None:
            break
    body = event.get("error")
    code = ""
    message = ""
    if isinstance(body, str):
        # A bare string is free-form text: keep only a separator-shaped code
        # (authentication_failed), never a lone word that could be a credential.
        # ponytail: shape heuristic; an underscore-shaped secret still passes.
        code = _provider_string_code(body)
        if not code:
            head, sep, rest = body.strip().partition(":")
            code = _provider_string_code(head) if sep else ""
            message = rest if code else body
    elif isinstance(body, dict):
        code = _provider_machine_code(body.get("code") or body.get("type"))
        if status is None:
            status = _provider_http_status(body.get("status"))
        data = body.get("data")
        for candidate in (body.get("message"), data.get("message") if isinstance(data, dict) else None):
            if isinstance(candidate, str) and candidate.strip():
                message = candidate
                break
    # An assistant line's own content is MODEL output: only its code is read.
    if not message and not assistant:
        for field in ("result", "message"):
            candidate = event.get(field)
            if isinstance(candidate, str) and candidate.strip():
                message = candidate
                break
    if status is None and not code and not message.strip():
        return None
    return status, code, message


def provider_error_summary(
    *,
    state: str | None,
    sealed_failure: Mapping[str, Any] | None = None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Bounded ``{http_status, error_code, failure_class, source}`` for a
    launch_failed/worker_failed terminal, read where the logs are still in hand.

    The launcher's sealed refusal record (when one was parsed) wins for status
    and code; the LAST provider/CLI-owned error envelope of the stream supplies
    whatever it lacks. The provider's free-form message is read only to type
    the failure and is NEVER stored: it can carry a token or key value, so the
    record holds machine-shaped fields only (status, code, class).
    """
    if str(state or "").strip().lower() not in _PROVIDER_SUMMARY_STATES:
        return None
    found: tuple[int | None, str, str] | None = None
    for path in (stdout_path, stderr_path):
        # A stream-json ``result`` line carries usage blocks and can exceed the
        # classifier's 4 KiB window, which drops a cut line; read a wider window.
        tail = _read_log_tail(path, max_bytes=_PROVIDER_SUMMARY_TAIL_BYTES)
        lines = tail.splitlines()[-_PROVIDER_SUMMARY_MAX_LINES:]
        for raw_line in lines:
            line = raw_line.strip()
            if line.startswith("data:"):
                line = line[5:].strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except (TypeError, ValueError, RecursionError):
                continue
            fields = _provider_error_fields(event)
            if isinstance(event, dict) and str(event.get("type") or "").strip().lower() == "result":
                # The run's own result line is authoritative: a clean one, or an
                # is_error one with no status/code/text (error_max_turns), means
                # an earlier retry/error envelope was not this terminal's cause.
                found = fields
            elif fields is not None:
                found = fields
        if found is not None:
            break
    status, code, message = found if found is not None else (None, "", "")
    sealed = sealed_failure if isinstance(sealed_failure, Mapping) else {}
    sealed_error = sealed.get("provider_error")
    sealed_error = sealed_error if isinstance(sealed_error, Mapping) else {}
    sealed_status = _provider_http_status(sealed.get("http_status")) or _provider_http_status(
        sealed_error.get("http_status")
    )
    sealed_code = _provider_machine_code(sealed.get("error_code")) or _provider_machine_code(
        sealed_error.get("code")
    )
    status = sealed_status or status
    code = sealed_code or code
    if not message.strip() and isinstance(sealed_error.get("detail"), str):
        message = sealed_error["detail"]
    if status is None and not code:
        # Free text alone never types a stored record: without a status or a
        # machine code the terminal classifier's own class stands.
        return None
    # ``message`` only classifies: free-form provider text is never persisted.
    return {
        "schema_id": PROVIDER_ERROR_SUMMARY_SCHEMA,
        "http_status": status,
        "error_code": code,
        "failure_class": provider_failure_class(status, code, message),
        "source": "sealed" if (sealed_status or sealed_code) else "stream",
    }


def provider_error_record(
    *,
    state: str | None,
    sealed_failure: object = None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
) -> dict[str, Any]:
    """``{}`` or ``{"provider_error": summary}`` for a terminal record to merge.

    The ONE call the launcher makes at terminal time (NF-2026-01190); the
    summary is unsealed, so no route circuit ever trusts it.
    """
    summary = provider_error_summary(
        state=state,
        sealed_failure=sealed_failure if isinstance(sealed_failure, Mapping) else None,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )
    return {} if summary is None else {"provider_error": summary}


def terminal_workspace_cleanup_allowed(
    *, terminal_state: str | None, failure_class: str | None,
) -> bool:
    """May the finalizer delete this attempt's worktree?

    Only ``launch_failed`` ever swept a workspace, on the reasoning that a
    launch failure means nothing ran. That reasoning holds for a launch that
    genuinely never started and fails for the case R4 exists to fix: a
    CREDENTIAL that expires at the END of a run flips a completed attempt onto
    ``launch_failed``, and the sweep then deletes finished work. One measured
    card lost 190.8M tokens and $46.07 that way.

    So a credential-class outcome never sweeps, whatever state it landed on.
    The owner has to renew a credential either way; the work must still be on
    disk when they do. Every other combination is unchanged.

    A predicate rather than an inline expression because this is exactly the
    kind of rule that must be provable in a test without standing up a
    supervisor, a workspace and a provider.
    """
    if str(terminal_state or "").strip().lower() != "launch_failed":
        return False
    return str(failure_class or "") != FAILURE_CLASS_CREDENTIAL


# --------------------------------------------------------------------------- #
# THE CANONICAL TYPED DISPOSITION (NF-2026-00847).
#
# THE PROBLEM THIS CLOSES. Three independent taxonomies answered "what do we do
# now" about the same terminal event and could not agree: R4's three-way
# ``failure_class`` above, ``learning_commit.FailureCategory``'s seven-way
# learning taxonomy, and ``review_orchestrator``'s marker-scan reviewer class.
# Each inferred its own answer from its own table, so a card could be a
# ``transient`` here, a ``candidate_code`` there, and a ``provider_quota``
# relaunch in the third -- and the third one spent a provider.
#
# WHAT REPLACES THEM. One typed disposition carrying eight stable fields:
#
#   failure_class            the R4 three-way, kept so no external schema breaks
#   cause_owner              WHO the evidence says owns the failure
#   cause                    the closed cause constant the evidence named
#   action                   the ONE mechanical next step
#   retry_scope              what that step is allowed to re-run
#   provider_launched        whether the action starts a provider process
#   candidate_bytes_preserved whether the attempt's bytes are still on disk
#   evidence_authority       WHICH trusted channel named the cause
#
# THE ADMISSION RULE. An automatic action may only be selected by a typed
# provider refusal/envelope, a reason AIWorkHub itself minted, a sealed
# validation/toolchain/callback receipt, or an authenticated manager intent.
# Anything else -- worker prose, reviewer prose, manager prose, a bare exit
# code, an unmatched terminal state -- resolves to ``manager_judgment_unknown``
# and launches nothing. ``_typed_disposition`` enforces that centrally rather
# than trusting each call site to remember it.
# --------------------------------------------------------------------------- #

DISPOSITION_SCHEMA_ID = "aiworkhub.terminal_failure_disposition.v1"

CAUSE_OWNER_CANDIDATE = "candidate"
CAUSE_OWNER_PROVIDER_ROUTE = "provider_route"
CAUSE_OWNER_PROVIDER_ACCOUNT = "provider_account"
CAUSE_OWNER_VALIDATION_ENVIRONMENT = "validation_environment"
CAUSE_OWNER_DEPENDENCY = "dependency"
CAUSE_OWNER_CONTROL_PLANE = "control_plane"
CAUSE_OWNER_MANAGER = "manager"
CAUSE_OWNER_UNKNOWN = "unknown"

CAUSE_OWNERS: frozenset[str] = frozenset({
    CAUSE_OWNER_CANDIDATE, CAUSE_OWNER_PROVIDER_ROUTE,
    CAUSE_OWNER_PROVIDER_ACCOUNT, CAUSE_OWNER_VALIDATION_ENVIRONMENT,
    CAUSE_OWNER_DEPENDENCY, CAUSE_OWNER_CONTROL_PLANE, CAUSE_OWNER_MANAGER,
    CAUSE_OWNER_UNKNOWN,
})

ACTION_CANDIDATE_REWORK = "candidate_rework"
ACTION_VALIDATION_ONLY_REPLAY = "validation_only_replay"
ACTION_DEPENDENCY_HOLD = "dependency_hold"
ACTION_CALLBACK_RECONCILE = "callback_reconcile"
ACTION_ROUTE_RETRY = "route_retry"
ACTION_CAPACITY_HOLD = "capacity_hold"
ACTION_CREDENTIAL_HOLD = "credential_hold"
ACTION_CANCELLATION_FINAL = "cancellation_final"
ACTION_MANAGER_JUDGMENT_UNKNOWN = "manager_judgment_unknown"

DISPOSITION_ACTIONS: frozenset[str] = frozenset({
    ACTION_CANDIDATE_REWORK, ACTION_VALIDATION_ONLY_REPLAY,
    ACTION_DEPENDENCY_HOLD, ACTION_CALLBACK_RECONCILE, ACTION_ROUTE_RETRY,
    ACTION_CAPACITY_HOLD, ACTION_CREDENTIAL_HOLD, ACTION_CANCELLATION_FINAL,
    ACTION_MANAGER_JUDGMENT_UNKNOWN,
})

# The ONLY two actions that may start a provider process. Every other action is
# a hold, a replay of bytes already on disk, or a control-plane reconciliation,
# and starting a provider for one of those is the exact waste R4 measured.
PROVIDER_LAUNCHING_ACTIONS: frozenset[str] = frozenset({
    ACTION_CANDIDATE_REWORK, ACTION_ROUTE_RETRY,
})

RETRY_SCOPE_NONE = "none"
RETRY_SCOPE_CANDIDATE_REWORK = "candidate_rework"
RETRY_SCOPE_VALIDATION_ONLY = "validation_only"
RETRY_SCOPE_DISTINCT_ROUTE = "distinct_route"
RETRY_SCOPE_CALLBACK_ONLY = "callback_only"
RETRY_SCOPE_HOLD_UNTIL_REMEDIATION = "hold_until_remediation_identity_change"
RETRY_SCOPE_HOLD_UNTIL_CREDENTIAL_CHANGE = "hold_until_credential_identity_change"

RETRY_SCOPES: frozenset[str] = frozenset({
    RETRY_SCOPE_NONE, RETRY_SCOPE_CANDIDATE_REWORK,
    RETRY_SCOPE_VALIDATION_ONLY, RETRY_SCOPE_DISTINCT_ROUTE,
    RETRY_SCOPE_CALLBACK_ONLY, RETRY_SCOPE_HOLD_UNTIL_REMEDIATION,
    RETRY_SCOPE_HOLD_UNTIL_CREDENTIAL_CHANGE,
})

EVIDENCE_AUTHORITY_PROVIDER_ENVELOPE = "provider_envelope"
EVIDENCE_AUTHORITY_PROVIDER_REFUSAL = "provider_refusal"
EVIDENCE_AUTHORITY_AIWORKHUB_REASON = "aiworkhub_minted_reason"
EVIDENCE_AUTHORITY_SEALED_RECEIPT = "sealed_receipt"
EVIDENCE_AUTHORITY_MANAGER_INTENT = "authenticated_manager_intent"
EVIDENCE_AUTHORITY_NONE = "none"

EVIDENCE_AUTHORITIES: frozenset[str] = frozenset({
    EVIDENCE_AUTHORITY_PROVIDER_ENVELOPE, EVIDENCE_AUTHORITY_PROVIDER_REFUSAL,
    EVIDENCE_AUTHORITY_AIWORKHUB_REASON, EVIDENCE_AUTHORITY_SEALED_RECEIPT,
    EVIDENCE_AUTHORITY_MANAGER_INTENT, EVIDENCE_AUTHORITY_NONE,
})

# Free text is NOT here, and that absence is the whole admission rule.
AUTOMATIC_EVIDENCE_AUTHORITIES: frozenset[str] = (
    EVIDENCE_AUTHORITIES - {EVIDENCE_AUTHORITY_NONE}
)

CAUSE_CANDIDATE_CODE = "candidate_code"
CAUSE_CANDIDATE_REQUIRED_OUTPUT = "candidate_required_output"
CAUSE_CANDIDATE_SCOPE = "candidate_scope"
CAUSE_POLICY_BUDGET = "policy_budget"
CAUSE_VALIDATION_ENVIRONMENT = "validation_environment"
CAUSE_TOOLCHAIN_UNAVAILABLE = "toolchain_unavailable"
CAUSE_SANDBOX_UNSUPPORTED = "sandbox_unsupported"
CAUSE_DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
CAUSE_CALLBACK_CONFLICT = "callback_conflict"
CAUSE_PROVIDER_TRANSIENT = "provider_transient"
CAUSE_PROVIDER_CAPACITY = "provider_capacity"
CAUSE_PROVIDER_CREDENTIAL = "provider_credential"
CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED = "provider_runtime_unclassified"
CAUSE_CANCELLED = "cancelled"
CAUSE_TIMEOUT = "timeout"
CAUSE_BASE_DRIFT = "base_drift"
CAUSE_NOT_ESTABLISHED = "cause_not_established"

# THE ACTION MATRIX -- cause -> (owner, action, retry_scope, provider_launched).
# One table, read by everything. Adding a cause without an entry raises a
# KeyError at classification time rather than silently defaulting to a retry,
# which is the failure mode this card exists to remove.
_ACTION_MATRIX: dict[str, tuple[str, str, str, bool]] = {
    # The candidate's own work is wrong. This is the ONLY family that earns a
    # fresh provider, and it never retires or penalises the route that ran it.
    CAUSE_CANDIDATE_CODE: (
        CAUSE_OWNER_CANDIDATE, ACTION_CANDIDATE_REWORK,
        RETRY_SCOPE_CANDIDATE_REWORK, True,
    ),
    CAUSE_CANDIDATE_REQUIRED_OUTPUT: (
        CAUSE_OWNER_CANDIDATE, ACTION_CANDIDATE_REWORK,
        RETRY_SCOPE_CANDIDATE_REWORK, True,
    ),
    CAUSE_CANDIDATE_SCOPE: (
        CAUSE_OWNER_CANDIDATE, ACTION_CANDIDATE_REWORK,
        RETRY_SCOPE_CANDIDATE_REWORK, True,
    ),
    CAUSE_POLICY_BUDGET: (
        CAUSE_OWNER_CANDIDATE, ACTION_CANDIDATE_REWORK,
        RETRY_SCOPE_CANDIDATE_REWORK, True,
    ),
    # The bytes are fine; the thing that judged them was not. Replay the exact
    # request against the exact retained candidate -- no provider, no new diff.
    CAUSE_VALIDATION_ENVIRONMENT: (
        CAUSE_OWNER_VALIDATION_ENVIRONMENT, ACTION_VALIDATION_ONLY_REPLAY,
        RETRY_SCOPE_VALIDATION_ONLY, False,
    ),
    # Nothing on this machine can make the next attempt different, so nothing
    # is attempted until the remediation identity itself changes.
    CAUSE_TOOLCHAIN_UNAVAILABLE: (
        CAUSE_OWNER_DEPENDENCY, ACTION_DEPENDENCY_HOLD,
        RETRY_SCOPE_HOLD_UNTIL_REMEDIATION, False,
    ),
    CAUSE_SANDBOX_UNSUPPORTED: (
        CAUSE_OWNER_DEPENDENCY, ACTION_DEPENDENCY_HOLD,
        RETRY_SCOPE_HOLD_UNTIL_REMEDIATION, False,
    ),
    CAUSE_DEPENDENCY_UNAVAILABLE: (
        CAUSE_OWNER_DEPENDENCY, ACTION_DEPENDENCY_HOLD,
        RETRY_SCOPE_HOLD_UNTIL_REMEDIATION, False,
    ),
    # A terminal-writer / finalizer / callback race. The work already happened;
    # only the bookkeeping lost. Re-running a provider would redo the work.
    CAUSE_CALLBACK_CONFLICT: (
        CAUSE_OWNER_CONTROL_PLANE, ACTION_CALLBACK_RECONCILE,
        RETRY_SCOPE_CALLBACK_ONLY, False,
    ),
    # A route-level hiccup the provider itself asserted: one bounded retry, on
    # a DISTINCT route. Same-route retry needs authenticated reset evidence.
    CAUSE_PROVIDER_TRANSIENT: (
        CAUSE_OWNER_PROVIDER_ROUTE, ACTION_ROUTE_RETRY,
        RETRY_SCOPE_DISTINCT_ROUTE, True,
    ),
    # Session/quota/rate. Emphatically NOT credential: the account is fine and
    # will be usable again on its own. Hold, or take a distinct eligible route.
    CAUSE_PROVIDER_CAPACITY: (
        CAUSE_OWNER_PROVIDER_ROUTE, ACTION_CAPACITY_HOLD,
        RETRY_SCOPE_DISTINCT_ROUTE, False,
    ),
    # Only added credit or a new credential clears this, never elapsed time.
    CAUSE_PROVIDER_CREDENTIAL: (
        CAUSE_OWNER_PROVIDER_ACCOUNT, ACTION_CREDENTIAL_HOLD,
        RETRY_SCOPE_HOLD_UNTIL_CREDENTIAL_CHANGE, False,
    ),
    # ``worker_failed``/``launch_failed`` with nothing else: the exact string
    # this whole card exists because it means nothing. It gets a manager, not
    # a relaunch.
    CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED: (
        CAUSE_OWNER_UNKNOWN, ACTION_MANAGER_JUDGMENT_UNKNOWN,
        RETRY_SCOPE_NONE, False,
    ),
    CAUSE_CANCELLED: (
        CAUSE_OWNER_MANAGER, ACTION_CANCELLATION_FINAL, RETRY_SCOPE_NONE, False,
    ),
    # A timeout can be a slow provider OR an infinite loop in the candidate,
    # and nothing in the evidence separates them. Fail closed.
    CAUSE_TIMEOUT: (
        CAUSE_OWNER_UNKNOWN, ACTION_MANAGER_JUDGMENT_UNKNOWN,
        RETRY_SCOPE_NONE, False,
    ),
    # Canonical main moved under a sound candidate: the rework is a rebase, not
    # a judgement of the candidate's code, so the control plane owns it.
    CAUSE_BASE_DRIFT: (
        CAUSE_OWNER_CONTROL_PLANE, ACTION_CANDIDATE_REWORK,
        RETRY_SCOPE_CANDIDATE_REWORK, True,
    ),
    CAUSE_NOT_ESTABLISHED: (
        CAUSE_OWNER_UNKNOWN, ACTION_MANAGER_JUDGMENT_UNKNOWN,
        RETRY_SCOPE_NONE, False,
    ),
}

DISPOSITION_CAUSES: frozenset[str] = frozenset(_ACTION_MATRIX)

# Projection 1: the R4 three-way class, so every existing reader of
# ``failure_class`` keeps its meaning.
_CAUSE_FAILURE_CLASS: dict[str, str] = {
    CAUSE_CANDIDATE_CODE: FAILURE_CLASS_DEFECT,
    CAUSE_CANDIDATE_REQUIRED_OUTPUT: FAILURE_CLASS_DEFECT,
    CAUSE_CANDIDATE_SCOPE: FAILURE_CLASS_DEFECT,
    CAUSE_POLICY_BUDGET: FAILURE_CLASS_DEFECT,
    CAUSE_VALIDATION_ENVIRONMENT: FAILURE_CLASS_UNKNOWN,
    CAUSE_TOOLCHAIN_UNAVAILABLE: FAILURE_CLASS_TRANSIENT,
    CAUSE_SANDBOX_UNSUPPORTED: FAILURE_CLASS_TRANSIENT,
    CAUSE_DEPENDENCY_UNAVAILABLE: FAILURE_CLASS_TRANSIENT,
    CAUSE_CALLBACK_CONFLICT: FAILURE_CLASS_TRANSIENT,
    CAUSE_PROVIDER_TRANSIENT: FAILURE_CLASS_TRANSIENT,
    CAUSE_PROVIDER_CAPACITY: FAILURE_CLASS_TRANSIENT,
    CAUSE_PROVIDER_CREDENTIAL: FAILURE_CLASS_CREDENTIAL,
    CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED: FAILURE_CLASS_UNKNOWN,
    CAUSE_CANCELLED: FAILURE_CLASS_UNKNOWN,
    CAUSE_TIMEOUT: FAILURE_CLASS_UNKNOWN,
    CAUSE_BASE_DRIFT: FAILURE_CLASS_TRANSIENT,
    CAUSE_NOT_ESTABLISHED: FAILURE_CLASS_UNKNOWN,
}

# Projection 2: ``learning_commit.FailureCategory``'s value vocabulary. The
# learning taxonomy keeps its external schema and stops inferring its own.
FAILURE_CATEGORY_CANDIDATE_CODE = "candidate_code"
FAILURE_CATEGORY_VALIDATION_ENVIRONMENT = "validation_environment"
FAILURE_CATEGORY_PROVIDER_RUNTIME = "provider_runtime"
FAILURE_CATEGORY_DEPENDENCY_OR_ROUTE = "dependency_or_route"
FAILURE_CATEGORY_POLICY_OR_SCOPE = "policy_or_scope"
FAILURE_CATEGORY_CANCELLATION_OR_TIMEOUT = "cancellation_or_timeout"
FAILURE_CATEGORY_BASE_DRIFT = "base_drift"
FAILURE_CATEGORY_INCONCLUSIVE = "inconclusive"

_CAUSE_FAILURE_CATEGORY: dict[str, str] = {
    CAUSE_CANDIDATE_CODE: FAILURE_CATEGORY_CANDIDATE_CODE,
    CAUSE_CANDIDATE_REQUIRED_OUTPUT: FAILURE_CATEGORY_CANDIDATE_CODE,
    CAUSE_CANDIDATE_SCOPE: FAILURE_CATEGORY_CANDIDATE_CODE,
    CAUSE_POLICY_BUDGET: FAILURE_CATEGORY_POLICY_OR_SCOPE,
    CAUSE_VALIDATION_ENVIRONMENT: FAILURE_CATEGORY_VALIDATION_ENVIRONMENT,
    # A finalizer/terminal-writer conflict is an environment failure to the
    # learning taxonomy -- it says nothing about the candidate's code, which is
    # exactly what ``validation_environment`` means there.
    CAUSE_CALLBACK_CONFLICT: FAILURE_CATEGORY_VALIDATION_ENVIRONMENT,
    CAUSE_TOOLCHAIN_UNAVAILABLE: FAILURE_CATEGORY_DEPENDENCY_OR_ROUTE,
    CAUSE_SANDBOX_UNSUPPORTED: FAILURE_CATEGORY_DEPENDENCY_OR_ROUTE,
    CAUSE_DEPENDENCY_UNAVAILABLE: FAILURE_CATEGORY_DEPENDENCY_OR_ROUTE,
    CAUSE_PROVIDER_TRANSIENT: FAILURE_CATEGORY_PROVIDER_RUNTIME,
    CAUSE_PROVIDER_CAPACITY: FAILURE_CATEGORY_PROVIDER_RUNTIME,
    CAUSE_PROVIDER_CREDENTIAL: FAILURE_CATEGORY_PROVIDER_RUNTIME,
    CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED: FAILURE_CATEGORY_PROVIDER_RUNTIME,
    CAUSE_CANCELLED: FAILURE_CATEGORY_CANCELLATION_OR_TIMEOUT,
    CAUSE_TIMEOUT: FAILURE_CATEGORY_CANCELLATION_OR_TIMEOUT,
    CAUSE_BASE_DRIFT: FAILURE_CATEGORY_BASE_DRIFT,
    CAUSE_NOT_ESTABLISHED: FAILURE_CATEGORY_INCONCLUSIVE,
}

# The worker's own structured terminal substatus vocabulary, moved here from
# ``learning_commit`` so one module owns it. Published because
# ``workforce_catalog`` reuses the infrastructure grouping.
CANDIDATE_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({
    "review_ready", "validation_failed",
})
VALIDATION_ENVIRONMENT_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({
    "finalize_failed",
})
PROVIDER_RUNTIME_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({
    "launch_failed", "worker_failed", "process_lost", "liveness_lost",
})
CANCELLATION_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({
    "timed_out", "cancelled",
})
POLICY_TERMINAL_SUBSTATUSES: frozenset[str] = frozenset({
    "output_budget_exceeded",
})

_SUBSTATUS_CAUSE: dict[str, str] = {
    **{s: CAUSE_CANDIDATE_CODE for s in CANDIDATE_TERMINAL_SUBSTATUSES},
    **{
        s: CAUSE_CALLBACK_CONFLICT
        for s in VALIDATION_ENVIRONMENT_TERMINAL_SUBSTATUSES
    },
    **{
        s: CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED
        for s in PROVIDER_RUNTIME_TERMINAL_SUBSTATUSES
    },
    **{s: CAUSE_POLICY_BUDGET for s in POLICY_TERMINAL_SUBSTATUSES},
    "timed_out": CAUSE_TIMEOUT,
    "cancelled": CAUSE_CANCELLED,
    "canceled": CAUSE_CANCELLED,
    # RM-2026-00015: every other ``task_fsm.KNOWN_TERMINAL_SUBSTATUSES`` member
    # is named here by judgement, never left to fall through by omission.
    # Direct entries rather than group members, so the published groups (and
    # ``learning_commit``'s infrastructure projection of them) stay unchanged.
    # Each agrees with the ``_REASON_CAUSE`` entry of the same name, if any.
    "token_budget_exceeded": CAUSE_POLICY_BUDGET,
    "scope_rejected": CAUSE_CANDIDATE_SCOPE,
    "required_output_unchanged": CAUSE_CANDIDATE_REQUIRED_OUTPUT,
    # The candidate exists; only the promotion/finalizer bookkeeping lost.
    "promotion_conflict": CAUSE_CALLBACK_CONFLICT,
    "finalize_abandoned": CAUSE_CALLBACK_CONFLICT,
    "dependency_blocked": CAUSE_DEPENDENCY_UNAVAILABLE,
    # The worker went away without a handoff -- worker_failed/process_lost
    # shaped, so a manager decides rather than a relaunch.
    "exited_without_review": CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
    "stale": CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
    # NF-2026-01161: the reviewer's packet preparation was refused before any
    # provider started. Not provider runtime (nothing ran) and not candidate
    # rework (a fresh reviewer meets the same refusal): a manager decides from
    # the refusal text in first_failure, and nothing is retried automatically.
    "reviewer_preparation_refused": CAUSE_NOT_ESTABLISHED,
    # Deliberately no cause: a bare process exit, the canonical ``blocked``
    # bucket and AIWorkHub's own monitor failing say nothing about the work,
    # the provider or the environment. The lookup below treats these as
    # unestablished, so their evidence authority stays ``none``.
    "exited": CAUSE_NOT_ESTABLISHED,
    "blocked": CAUSE_NOT_ESTABLISHED,
    "monitor_error": CAUSE_NOT_ESTABLISHED,
}

# A sealed provider receipt's machine code. Split where the old learning table
# conflated: ``quota`` is CAPACITY (time clears it) and ``balance`` is
# CREDENTIAL (only the owner clears it). Both still project to
# ``provider_runtime``, so the learning schema is unchanged.
_SEALED_CAPACITY_CODES: frozenset[str] = frozenset({
    "insufficient_quota", "quota_exhausted",
})
_SEALED_BALANCE_CODES: frozenset[str] = frozenset({
    "insufficient_balance", "balance_exhausted",
})
_SEALED_CREDENTIAL_CODES: frozenset[str] = _SEALED_BALANCE_CODES | frozenset({
    "invalid_grant", "unknown_refresh_token", "invalid_api_key", "unauthorized",
    "authentication_failed", "authorization_failed",
})
_REVIEWER_ROUTE_CREDENTIAL_EVIDENCE = "reviewer_route_credential"
_SEALED_DEPENDENCY_CODES: frozenset[str] = frozenset({
    "dependency_unavailable", "route_unavailable",
    "upstream_unavailable", "mcp_unavailable",
})

_SEALED_CODE_OWNER: dict[str, str] = {
    **{code: CAUSE_PROVIDER_CAPACITY for code in _SEALED_CAPACITY_CODES},
    **{code: CAUSE_PROVIDER_CREDENTIAL for code in _SEALED_CREDENTIAL_CODES},
    **{code: CAUSE_DEPENDENCY_UNAVAILABLE for code in _SEALED_DEPENDENCY_CODES},
}

# 402 is an account condition. 401/403 name no cause on their own
# (NF-2026-00326), so they are recognised as provider-runtime and then handed
# to a manager rather than being guessed at.
_SEALED_STATUS_CAUSE: dict[int, str] = {
    401: CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
    402: CAUSE_PROVIDER_CREDENTIAL,
    403: CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
}

_REFUSAL_KIND_CAUSE: dict[str, str] = {
    "session_limit": CAUSE_PROVIDER_CAPACITY,
    "quota_exhausted": CAUSE_PROVIDER_CAPACITY,
    "rate_limited": CAUSE_PROVIDER_CAPACITY,
    "provider_unavailable": CAUSE_PROVIDER_TRANSIENT,
    "model_not_found": CAUSE_PROVIDER_TRANSIENT,
    "balance_exhausted": CAUSE_PROVIDER_CREDENTIAL,
    "credential_rejected": CAUSE_PROVIDER_CREDENTIAL,
    # ``cause_not_distinguished`` is deliberately absent: it is the
    # classifier's own admission that nothing was established.
}

_PROVIDER_CODE_CAUSE: dict[str, str] = {
    "model_not_found": CAUSE_PROVIDER_TRANSIENT,
    "model_not_supported": CAUSE_PROVIDER_TRANSIENT,
    "model_not_available": CAUSE_PROVIDER_TRANSIENT,
    "unknown_model": CAUSE_PROVIDER_TRANSIENT,
    "max_output_tokens": CAUSE_PROVIDER_TRANSIENT,
    "provider_unreachable": CAUSE_PROVIDER_TRANSIENT,
    WORKER_MCP_CONNECT_FAILED: CAUSE_PROVIDER_TRANSIENT,
    PROVIDER_TEXT_TOOL_CALL_PROTOCOL: CAUSE_PROVIDER_TRANSIENT,
    "overloaded_error": CAUSE_PROVIDER_CAPACITY,
    "rate_limit_error": CAUSE_PROVIDER_CAPACITY,
    "authentication_failed": CAUSE_PROVIDER_CREDENTIAL,
    "invalid_api_key": CAUSE_PROVIDER_CREDENTIAL,
    "insufficient_balance": CAUSE_PROVIDER_CREDENTIAL,
    "invalid_grant": CAUSE_PROVIDER_CREDENTIAL,
    "invalid_client": CAUSE_PROVIDER_CREDENTIAL,
    "unauthorized_client": CAUSE_PROVIDER_CREDENTIAL,
    "invalid_token": CAUSE_PROVIDER_CREDENTIAL,
    "expired_token": CAUSE_PROVIDER_CREDENTIAL,
}

_PROVIDER_STATUS_CAUSE: dict[int, str] = {
    408: CAUSE_PROVIDER_TRANSIENT,
    425: CAUSE_PROVIDER_TRANSIENT,
    429: CAUSE_PROVIDER_CAPACITY,
    500: CAUSE_PROVIDER_TRANSIENT,
    502: CAUSE_PROVIDER_TRANSIENT,
    503: CAUSE_PROVIDER_TRANSIENT,
    504: CAUSE_PROVIDER_TRANSIENT,
    529: CAUSE_PROVIDER_TRANSIENT,
    402: CAUSE_PROVIDER_CREDENTIAL,
}

_REASON_CAUSE: dict[str, str] = {
    **{
        reason: CAUSE_CANDIDATE_REQUIRED_OUTPUT
        for reason in _DEFECT_REASONS
        if reason.startswith("required_output")
    },
    "scope_rejected": CAUSE_CANDIDATE_SCOPE,
    "validation_failed": CAUSE_CANDIDATE_CODE,
    # NF-2026-01370: a rework that reproduced its predecessor byte for byte
    # produced no candidate of its own. The remediation is a fresh provider
    # rework -- emphatically NOT ACTION_VALIDATION_ONLY_REPLAY, which would
    # replay the identical bytes forever, nor validation_environment, which
    # blames the sandbox for work that was never done.
    "rework_no_delta": CAUSE_CANDIDATE_CODE,
    # A writable attempt that changed nothing: a provider fault, not candidate code or the sandbox.
    PROVIDER_NO_EFFECT: CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
    # NF-2026-02655: the worker's own word that the card cannot be completed.
    # It is free text, not established evidence, and it must never relaunch a
    # provider by itself: manager judgment, no retry (never CANDIDATE_SCOPE,
    # whose row is an automatic candidate rework).
    WORKER_BLOCKER_REPORTED: CAUSE_NOT_ESTABLISHED,
    # The model wrote its tool calls as text: another route can run the card, this one cannot.
    PROVIDER_TEXT_TOOL_CALL_PROTOCOL: CAUSE_PROVIDER_TRANSIENT,
    "claude_subscription_session_refresh_required": CAUSE_PROVIDER_CREDENTIAL,
    "claude_env_oauth_token_rejected": CAUSE_PROVIDER_CREDENTIAL,
    "validation_unsupported_in_sandbox": CAUSE_SANDBOX_UNSUPPORTED,
    # NF-2026-03251: a git tracked-file listing that failed or timed out on every
    # bounded attempt.  The candidate's bytes were never judged, so this is a
    # validation-environment fault: the provider-free validation-only replay, no
    # candidate rework.
    _TRACKED_LISTING_FAILED: CAUSE_VALIDATION_ENVIRONMENT,
    # NF-2026-00993: an OpenCode worker launched with no worker MCP tools. Same
    # shape as WORKER_MCP_CONNECT_FAILED: infrastructure, one distinct-route retry.
    WORKER_MCP_TOOLS_UNAVAILABLE: CAUSE_PROVIDER_TRANSIENT,
    # NF-2026-02464: the launcher-minted finalization reason for the same MCP failure.
    WORKER_MCP_CONNECT_FAILED: CAUSE_PROVIDER_TRANSIENT,
    # Every control-plane reason that says the CARD ROW moved or that this
    # finalizer could not complete its transition. None of them says anything
    # about the work or the provider, and every one of them is settled by
    # reconciling the exact task/request/claim/candidate -- never by a launch.
    **{
        reason: CAUSE_CALLBACK_CONFLICT
        for reason in (
            "not_processing", "not_claimed", "task_not_found",
            "claim_owner_mismatch", "runner_mismatch", "launch_request_mismatch",
            "request_identity_missing", "terminal_failure_transition_conflict",
            "claim_ownership_lost", "write_gate_closed_during_reconciliation",
            "finalize_abandoned", "finalizer_retries_exhausted",
            "review_workspace_quarantine_failed", "metadata_invalid",
        )
    },
    **{
        f"provider_refused_{kind}{tail}": cause
        for kind, cause in _REFUSAL_KIND_CAUSE.items()
        for tail in (
            "", "_recoverable_after_reported_window",
            "_recoverable_but_reset_window_unreported",
        )
    },
    # NF-2026-01018, the measured causes the ``runtime_error`` catch-all used to
    # swallow. Both spreads read the SAME sets ``REASON_DISPOSITION`` above does,
    # so a reader of the class and a reader of the cause can never disagree: a VS
    # Code LM turn the launcher refused on the worker's own behaviour is candidate
    # rework, and the launcher's own filesystem-grant abort is a dependency hold
    # nothing the candidate does can clear. ``sandbox_filesystem_denied`` is
    # absent from both, for the reason recorded beside ``_SANDBOX_REASONS``.
    **{code: CAUSE_CANDIDATE_CODE for code in _VSCODE_LM_BEHAVIOUR_CODES},
    **{reason: CAUSE_SANDBOX_UNSUPPORTED for reason in _SANDBOX_REASONS},
}

# An authenticated manager may state one of exactly these dispositions when it
# parks a candidate. ``core.reject_review``'s allowed override set is this
# mapping's key set -- a projection, not a second table.
MANAGER_REJECTION_INTENT_CAUSES: dict[str, str] = {
    FAILURE_CATEGORY_VALIDATION_ENVIRONMENT: CAUSE_VALIDATION_ENVIRONMENT,
    FAILURE_CATEGORY_PROVIDER_RUNTIME: CAUSE_PROVIDER_RUNTIME_UNCLASSIFIED,
    FAILURE_CATEGORY_DEPENDENCY_OR_ROUTE: CAUSE_DEPENDENCY_UNAVAILABLE,
    FAILURE_CATEGORY_CANCELLATION_OR_TIMEOUT: CAUSE_CANCELLED,
    FAILURE_CATEGORY_BASE_DRIFT: CAUSE_BASE_DRIFT,
}

MANAGER_INTENT_RESUME = "resume"

# One bounded distinct-route retry. Not two: a second distinct route that fails
# the same way is evidence about the card, not about the routes.
MAX_DISTINCT_ROUTE_RETRIES = 1


def sealed_provider_diagnostic(value: Any) -> dict[str, Any] | None:
    """Return ``value`` only if the provider transport sealed it itself.

    ``owner`` must be exactly ``"provider"`` and ``sealed`` exactly ``True``.
    Any other shape -- including a structured-looking dict an assistant wrote
    about itself -- is untrusted and ignored, so substring/dict spoofing cannot
    forge a disposition.
    """
    if not isinstance(value, dict):
        return None
    if str(value.get("owner") or "").strip().casefold() != "provider":
        return None
    if value.get("sealed") is not True:
        return None
    return value


def authenticated_manager_intent(value: Any) -> str | None:
    """Return THIS module's own intent constant for an authenticated manager
    statement, else ``None``.

    The same seal shape as a provider receipt, with ``owner == "manager"``.
    The returned value is the registry key, never the caller's bytes.
    """
    if not isinstance(value, dict):
        return None
    if str(value.get("owner") or "").strip().casefold() != "manager":
        return None
    if value.get("authenticated") is not True:
        return None
    intent = str(value.get("intent") or "").strip().casefold()
    if intent == MANAGER_INTENT_RESUME:
        return MANAGER_INTENT_RESUME
    for key in MANAGER_REJECTION_INTENT_CAUSES:
        if key == intent:
            return key
    return None


def _typed_disposition(
    *,
    cause: str,
    evidence_authority: str,
    evidence: str = "",
    terminal_state: str | None = None,
    failure_class: str | None = None,
    provider_status: int | None = None,
    provider_code: str = "",
    envelope: str = "",
) -> dict[str, Any]:
    """Build the one canonical disposition record from a NAMED cause.

    Two centrally-enforced degradations, so no call site can forget them:

    * an ``evidence_authority`` outside :data:`AUTOMATIC_EVIDENCE_AUTHORITIES`
      -- i.e. free text, or nothing at all -- can never select an automatic
      action, whatever cause the caller thought it had;
    * ``validation_only_replay`` requires the candidate bytes to still exist.
      Replaying validation against a swept workspace is not a replay, it is a
      silent re-run of nothing, so that case goes to a manager instead.
    """
    owner, action, retry_scope, provider_launched = _ACTION_MATRIX[cause]
    resolved_class = (
        failure_class if failure_class in FAILURE_CLASSES
        else _CAUSE_FAILURE_CLASS[cause]
    )
    preserved = not terminal_workspace_cleanup_allowed(
        terminal_state=terminal_state, failure_class=resolved_class,
    )
    if evidence_authority not in AUTOMATIC_EVIDENCE_AUTHORITIES or (
        action == ACTION_VALIDATION_ONLY_REPLAY and not preserved
    ):
        owner, action, retry_scope, provider_launched = (
            _ACTION_MATRIX[CAUSE_NOT_ESTABLISHED]
        )
    return {
        "schema_id": DISPOSITION_SCHEMA_ID,
        "failure_class": resolved_class,
        "cause_owner": owner,
        "cause": cause,
        "action": action,
        "retry_scope": retry_scope,
        "provider_launched": provider_launched,
        "candidate_bytes_preserved": preserved,
        "evidence_authority": evidence_authority,
        "evidence": evidence or cause,
        "provider_status": provider_status,
        "provider_code": provider_code,
        "envelope": envelope,
    }


def failure_disposition_from_substatus(
    *,
    terminal_substatus: str | None = None,
    sealed_diagnostics: Any = None,
    refusal_kind: str | None = None,
    reason: str | None = None,
    manager_intent: Any = None,
) -> dict[str, Any]:
    """The canonical classifier over one card's STRUCTURED terminal evidence.

    PRECEDENCE. An authenticated manager intent outranks everything -- a human
    with the account in front of them knows more than any table. A sealed
    provider receipt is next, then the refusal kind the provider boundary
    already established, then a reason AIWorkHub minted, and last the worker's
    own terminal substatus. Free-form prose is never an input at any level.

    ``terminal_state`` is threaded into EVERY branch, including both sealed
    early returns: ``candidate_bytes_preserved`` is decided by
    :func:`terminal_workspace_cleanup_allowed`, which reads the terminal state,
    so a branch that omitted it silently reported preserved bytes for a
    ``launch_failed`` sweep that had already deleted them.
    """
    substatus = str(terminal_substatus or "").strip().lower()

    intent = authenticated_manager_intent(manager_intent)
    if intent is not None and intent != MANAGER_INTENT_RESUME:
        return _typed_disposition(
            cause=MANAGER_REJECTION_INTENT_CAUSES[intent],
            evidence_authority=EVIDENCE_AUTHORITY_MANAGER_INTENT,
            evidence=f"manager_intent={intent}",
            terminal_state=substatus,
        )

    sealed = sealed_provider_diagnostic(sealed_diagnostics)
    if sealed is not None:
        code = str(sealed.get("code") or "").strip().casefold()
        status = sealed.get("http_status")
        status_code = (
            status if isinstance(status, int) and not isinstance(status, bool)
            else 0
        )
        if status_code in _SEALED_STATUS_CAUSE:
            return _typed_disposition(
                cause=_SEALED_STATUS_CAUSE[status_code],
                evidence_authority=EVIDENCE_AUTHORITY_SEALED_RECEIPT,
                evidence=f"sealed_provider_status={status_code}",
                terminal_state=substatus,
                provider_status=status_code,
            )
        if code in _SEALED_CODE_OWNER:
            named = next(key for key in _SEALED_CODE_OWNER if key == code)
            return _typed_disposition(
                cause=_SEALED_CODE_OWNER[named],
                evidence_authority=EVIDENCE_AUTHORITY_SEALED_RECEIPT,
                evidence=f"sealed_provider_code={named}",
                terminal_state=substatus,
                provider_status=status_code or None,
                provider_code=named,
            )

    kind = str(refusal_kind or "").strip().lower()
    if kind in _REFUSAL_KIND_CAUSE:
        named_kind = next(key for key in _REFUSAL_KIND_CAUSE if key == kind)
        return _typed_disposition(
            cause=_REFUSAL_KIND_CAUSE[named_kind],
            evidence_authority=EVIDENCE_AUTHORITY_PROVIDER_REFUSAL,
            evidence=f"refusal_kind={named_kind}",
            terminal_state=substatus,
        )

    token = str(reason or "").strip().split(":")[0]
    if token in _REASON_CAUSE:
        named_reason = next(key for key in _REASON_CAUSE if key == token)
        return _typed_disposition(
            cause=_REASON_CAUSE[named_reason],
            evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
            evidence=f"control_plane_reason={named_reason}",
            terminal_state=substatus,
        )

    if _SUBSTATUS_CAUSE.get(substatus, CAUSE_NOT_ESTABLISHED) != CAUSE_NOT_ESTABLISHED:
        named_state = next(key for key in _SUBSTATUS_CAUSE if key == substatus)
        return _typed_disposition(
            cause=_SUBSTATUS_CAUSE[named_state],
            evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
            evidence=f"terminal_substatus={named_state}",
            terminal_state=substatus,
        )

    return _typed_disposition(
        cause=CAUSE_NOT_ESTABLISHED,
        evidence_authority=EVIDENCE_AUTHORITY_NONE,
        evidence=_NO_PROVIDER_ENVELOPE,
        terminal_state=substatus,
    )


def reviewer_route_behaviour_code(reason: Any) -> str:
    """The vscode_lm behaviour code owning one reviewer's own reason, or ``""``.

    Only the closed ``_VSCODE_LM_BEHAVIOUR_CODES`` vocabulary a reviewer's own
    text-protocol turn can raise, or the wrapper's ``vscode_lm_request_failed``,
    can select this -- never free provider or model prose.
    """
    for token in str(reason or "").strip().split(":"):
        token = token.strip()
        if token in _VSCODE_LM_BEHAVIOUR_CODES or token == "vscode_lm_request_failed":
            return token
    return ""


def reviewer_route_transport_code(reason: Any) -> str:
    """The vscode_lm transport/host code owning one reviewer's own reason, or ``""``.

    NF-2026-01772: only the closed ``_VSCODE_LM_TRANSPORT_CODES`` vocabulary can
    select this. It is read on the REVIEWER path alone -- an implementation
    worker's transport code keeps its unplaced classification exactly -- and the
    caller decides whether the attempt may take a distinct route at all.
    """
    for token in str(reason or "").strip().split(":"):
        token = token.strip()
        if token in _VSCODE_LM_TRANSPORT_CODES:
            return token
    return ""


def reviewer_route_retry_disposition(
    code: str, *, terminal_state: str | None = None,
) -> dict[str, Any]:
    """The typed route_retry disposition for one reviewer's own vscode_lm code.

    ``cause`` is :data:`CAUSE_PROVIDER_TRANSIENT`, so :data:`_ACTION_MATRIX`
    gives ``route_retry`` on a distinct route -- the same action a
    provider-asserted transient route failure already gets -- instead of the
    generic ``manager_judgment_unknown`` an unrecognised reviewer reason would
    otherwise fall to.
    """
    return _typed_disposition(
        cause=CAUSE_PROVIDER_TRANSIENT,
        evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
        evidence=f"reviewer_route_behaviour={code}",
        terminal_state=terminal_state,
    )


# NF-2026-01206: a REVIEWER that timed out or stalled (``timed_out``, a
# provider/stall timeout class, ``no_terminal_event``) only failed to report on
# its route; it judged nothing. The worker path keeps ``CAUSE_TIMEOUT`` ->
# ``manager_judgment_unknown`` exactly, because there a timeout can be an
# infinite loop in the candidate. Closed vocabulary, matched by whole token.
# The timeout/stall STATES are the module's own (``liveness_lost`` is a lost
# process, not a timeout, and stays out); the reviewer-only codes are added.
REVIEWER_ROUTE_TIMEOUT_CODES: frozenset[str] = frozenset(
    _TIMEOUT_STALL_STATES - {"liveness_lost"}
) | frozenset({
    "worker_timed_out", "provider_timeout", "stall_timeout", "no_terminal_event",
})
_REVIEWER_ROUTE_TIMEOUT_EVIDENCE = "reviewer_route_timeout"


def reviewer_route_timeout_code(*values: Any) -> str:
    """The first timeout code among ``values``' ``:``-separated tokens, or ``""``."""
    for value in values:
        for token in str(value or "").strip().lower().split(":"):
            token = token.strip()
            if token in REVIEWER_ROUTE_TIMEOUT_CODES:
                return token
    return ""


def reviewer_route_timeout_disposition(
    code: str, *, terminal_state: str | None = None,
) -> dict[str, Any]:
    """The typed distinct-route retry for one reviewer's own timeout.

    ``route_retry`` through :data:`CAUSE_PROVIDER_TRANSIENT`, so the one
    :data:`MAX_DISTINCT_ROUTE_RETRIES` budget bounds it. ``failure_class`` is
    pinned to unknown, never transient: a timed-out model is not evidence that
    its own route will answer next time, so no same-route successor is earned.
    """
    return _typed_disposition(
        cause=CAUSE_PROVIDER_TRANSIENT,
        evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
        evidence=f"{_REVIEWER_ROUTE_TIMEOUT_EVIDENCE}={code}",
        terminal_state=terminal_state,
        failure_class=FAILURE_CLASS_UNKNOWN,
    )


def reviewer_route_timeout(disposition: Any) -> bool:
    """Whether ``disposition`` is :func:`reviewer_route_timeout_disposition`'s."""
    return isinstance(disposition, Mapping) and str(
        disposition.get("evidence") or ""
    ).startswith(_REVIEWER_ROUTE_TIMEOUT_EVIDENCE + "=")


def reviewer_route_credential_code(reason: Any) -> str:
    """The adapter-scoped credential code owning one reviewer's reason, or ``""``.

    NF-2026-02107. Selected by the classifier's own whole token, or by the
    ``vscode_lm_request_failed`` envelope's credential body on a status that
    still carries that envelope. The value returned is always this module's
    constant, so no caller text travels. A ``:diagnostics=`` tail is provider
    controlled and is never evidence about the credential.
    """
    text = str(reason or "").partition(":diagnostics=")[0]
    if any(token.strip() == VSCODE_LM_CREDENTIAL_REJECTED for token in text.split(":")):
        return VSCODE_LM_CREDENTIAL_REJECTED
    if _VSCODE_LM_CREDENTIAL_ENVELOPE.search(text):
        return VSCODE_LM_CREDENTIAL_REJECTED
    return ""


def reviewer_route_credential_disposition(
    code: str, *, terminal_state: str | None = None,
) -> dict[str, Any]:
    """The typed credential hold for one reviewer's own adapter-credential code."""
    return _typed_disposition(
        cause=CAUSE_PROVIDER_CREDENTIAL,
        evidence_authority=EVIDENCE_AUTHORITY_AIWORKHUB_REASON,
        evidence=f"{_REVIEWER_ROUTE_CREDENTIAL_EVIDENCE}={code}",
        terminal_state=terminal_state,
    )


VALIDATION_ENVIRONMENT_RECOVERY_SCHEMA_ID = "aiworkhub.validation_environment_recovery.v1"


def validation_environment_disposition(
    *,
    terminal_state: str | None,
    validations: Any,
    required_outputs: Any,
    required_output_records: Any,
    task_id: str,
) -> dict[str, Any] | None:
    """The typed ``validation_environment`` disposition of a ``validation_failed``
    whose every failing row carries one measured sandbox signature, else ``None``
    (NF-2026-01671).

    Only that case is placed -- the signatures are
    ``validation_runner.VALIDATION_ENVIRONMENT_SIGNATURES`` and every declared
    required output must be hash-recorded -- so every other terminal keeps its
    classification and routing exactly.

    CLASSIFICATION, NEVER EXECUTION. A text signature is read from the
    candidate's own validation output, so it is labelled ``candidate_forgeable``;
    the lane-measured ``lane_infrastructure`` entry (NF-2026-01971) is labelled
    with its own source and ``candidate_forgeable=False``. Either way the
    disposition names no trusted authority: ``_typed_disposition`` resolves the
    action to ``manager_judgment_unknown`` and nothing launches. The recovery
    plan is the two manager calls that park the card and replay its retained
    bytes in the validation lane; it never runs the candidate on the host.
    """
    if str(terminal_state or "").strip().lower() != "validation_failed":
        return None
    match = validation_runner.match_validation_environment_signature(
        validations,
        required_outputs=required_outputs,
        required_output_records=required_output_records,
    )
    if match is None:
        return None
    entry = next(
        (
            signature
            for signature in validation_runner.VALIDATION_ENVIRONMENT_SIGNATURES
            if signature.name == match.signature
        ),
        None,
    )
    if entry is None:
        return None
    provenance = {
        "evidence_source": entry.evidence_source,
        "candidate_forgeable": entry.candidate_forgeable,
    }
    env_skip_only = _env_skip_withheld_only(validations)
    return {
        **_typed_disposition(
            cause=CAUSE_VALIDATION_ENVIRONMENT,
            evidence_authority=EVIDENCE_AUTHORITY_NONE,
            evidence=f"validation_environment_signature={entry.name}",
            terminal_state="validation_failed",
        ),
        **provenance,
        "validation_environment_recovery": {
            "schema_id": VALIDATION_ENVIRONMENT_RECOVERY_SCHEMA_ID,
            "signature": entry.name,
            "signature_version": validation_runner.VALIDATION_ENVIRONMENT_SIGNATURES_VERSION,
            "command": match.command,
            "sandbox_backend": match.sandbox_backend,
            **provenance,
            "host_execution": False,
            "lane_change_available": False,
            "lane_change_reason": entry.lane_change_reason,
            # NF-2026-02374: replaying a withheld env-skip row in the lane repeats the same skip.
            **({"lane_replay_deterministic": True} if env_skip_only else {}),
            "plan": [
                {
                    "tool": "aiworkhub_task_reject_review",
                    "arguments": {
                        "task_id": task_id,
                        "reason": f"validation_environment_signature={entry.name}",
                        "to": "blocked",
                        "failure_category": FAILURE_CATEGORY_VALIDATION_ENVIRONMENT,
                    },
                },
                *(
                    []
                    if env_skip_only
                    else [
                        {
                            "tool": "aiworkhub_task_recover_blocked_rework",
                            "arguments": {"task_id": task_id, "validation_only_replay": True},
                        }
                    ]
                ),
            ],
        },
    }


def _env_skip_withheld_only(validations: Any) -> bool:
    """Every failing validation row is an NF-2026-02307 env-skip withhold (``validation_env_skipped``)."""
    from .validation_skip_audit import VALIDATION_ENV_SKIPPED

    rows = validations if isinstance(validations, list) else []
    failing = [
        row
        for row in rows
        if isinstance(row, Mapping) and (row.get("returncode") != 0 or row.get("timed_out"))
    ]
    return bool(failing) and all(row.get(VALIDATION_ENV_SKIPPED) is True for row in failing)


# The refusal suffix ``core.mark_done`` appends when the plan above is on record.
VALIDATION_ENVIRONMENT_RECOVERY_NAME = "validation_only_replay"


def validation_environment_recovery_plan(evidence: Any) -> list[dict[str, Any]] | None:
    """The recorded replay plan of a terminal's evidence, else ``None``
    (NF-2026-01971).

    Reads back only what :func:`validation_environment_disposition` placed --
    the finalizer's ``validation_environment_recovery`` key -- so a refusal can
    name the way forward. It never executes the plan.
    """
    if not isinstance(evidence, Mapping):
        return None
    recovery = evidence.get("validation_environment_recovery")
    if not isinstance(recovery, Mapping) or (
        recovery.get("schema_id") != VALIDATION_ENVIRONMENT_RECOVERY_SCHEMA_ID
    ):
        return None
    plan = recovery.get("plan")
    if not isinstance(plan, list) or not plan or not all(
        isinstance(step, Mapping) and step.get("tool") for step in plan
    ):
        return None
    return [dict(step) for step in plan]


def failure_category_projection(disposition: Any) -> str:
    """Project one canonical disposition onto the Learning Commit vocabulary.

    A mapping without a recognised ``cause`` projects to ``inconclusive``:
    the learning taxonomy must never invent a category for evidence the
    canonical classifier refused to place.
    """
    cause = ""
    if isinstance(disposition, dict):
        cause = str(disposition.get("cause") or "")
    return _CAUSE_FAILURE_CATEGORY.get(cause, FAILURE_CATEGORY_INCONCLUSIVE)


def disposition_action(disposition: Any) -> str:
    """The typed action of a disposition mapping, or ``manager_judgment_unknown``."""
    action = ""
    if isinstance(disposition, dict):
        action = str(disposition.get("action") or "")
    return action if action in DISPOSITION_ACTIONS else ACTION_MANAGER_JUDGMENT_UNKNOWN


def _within_distinct_retry_budget(attempts_made: Any) -> bool:
    if isinstance(attempts_made, bool) or not isinstance(attempts_made, int):
        return False
    return attempts_made <= MAX_DISTINCT_ROUTE_RETRIES


def distinct_route_retry_allowed(*, disposition: Any, attempts_made: int) -> bool:
    """One bounded distinct-route retry, and only for a proven route failure."""
    if disposition_action(disposition) != ACTION_ROUTE_RETRY:
        return False
    return _within_distinct_retry_budget(attempts_made)


def adapter_scoped_credential_failure(disposition: Any) -> bool:
    """Whether a credential hold indicts one adapter's login, not the account.

    NF-2026-02107. A token an editor host or CLI holds is scoped to that
    adapter, so another adapter can still run the reviewer. An exhausted balance
    is the account's: no adapter switch adds credit, and it stays a hold. Fails
    closed: credential evidence this does not name is not adapter-scoped.
    """
    if (
        disposition_action(disposition) != ACTION_CREDENTIAL_HOLD
        or not isinstance(disposition, dict)
    ):
        return False
    kind, _, value = str(disposition.get("evidence") or "").partition("=")
    if kind == _REVIEWER_ROUTE_CREDENTIAL_EVIDENCE:
        return True
    if kind == "refusal_kind":
        return value == "credential_rejected"
    if kind == "sealed_provider_code":
        return value in _SEALED_CREDENTIAL_CODES - _SEALED_BALANCE_CODES
    if kind == "control_plane_reason":
        return (
            value in _CREDENTIAL_REASONS
            or value.startswith("provider_refused_credential_rejected")
        )
    return False


def adapter_credential_retry_allowed(*, disposition: Any, attempts_made: int) -> bool:
    """The one relaunch on a different adapter a scoped credential failure earns."""
    return adapter_scoped_credential_failure(
        disposition
    ) and _within_distinct_retry_budget(attempts_made)


def same_route_retry_allowed(
    *,
    disposition: Any,
    reset_evidence: Any = None,
    circuit_allows: bool = False,
) -> bool:
    """May the FAILING route be launched again right now?

    Only with both halves: a provider-sealed receipt that reports a reset or
    retry-after window, and an explicit circuit allowance from the caller that
    owns the route's health. Elapsed-time optimism is not evidence, and a
    capacity/credential hold can never satisfy this on its own.
    """
    action = disposition_action(disposition)
    if action not in {ACTION_ROUTE_RETRY, ACTION_CAPACITY_HOLD}:
        return False
    if circuit_allows is not True:
        return False
    sealed = sealed_provider_diagnostic(reset_evidence)
    if sealed is None:
        return False
    for field in ("retry_after_seconds", "reset_at", "retry_after"):
        value = sealed.get(field)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) or (isinstance(value, str) and value.strip()):
            return True
    return False


def hold_released(*, disposition: Any, held_identity: Any, current_identity: Any) -> bool:
    """A hold is released only when its EXACT remediation identity changes.

    Both a dependency hold and a credential hold work this way: nothing about
    elapsed time can make the next attempt different, so the only honest
    release condition is that the thing that has to change, changed.
    """
    if disposition_action(disposition) not in {
        ACTION_DEPENDENCY_HOLD, ACTION_CREDENTIAL_HOLD, ACTION_CAPACITY_HOLD,
    }:
        return False
    held = str(held_identity or "")
    current = str(current_identity or "")
    return bool(current) and current != held


def cancellation_resume_allowed(*, disposition: Any, resume_intent: Any) -> bool:
    """Cancellation is final unless a NEW authenticated resume intent exists."""
    if disposition_action(disposition) != ACTION_CANCELLATION_FINAL:
        return False
    return authenticated_manager_intent(resume_intent) == MANAGER_INTENT_RESUME


def disposition_telemetry(
    disposition: Any,
    *,
    hold_count: int = 0,
    attempt_count: int = 0,
    avoided_provider_launches: int = 0,
) -> dict[str, Any]:
    """The bounded telemetry record for one mechanical recovery decision.

    Every string is a module constant and every number is a bounded count, so
    the record is safe on any durable surface. ``avoided_provider_launches``
    is the measurement this whole card is judged by: how many provider starts
    the typed action prevented.
    """
    action = disposition_action(disposition)
    cause = ""
    owner = ""
    authority = ""
    scope = ""
    preserved = False
    if isinstance(disposition, dict):
        cause = str(disposition.get("cause") or "")
        owner = str(disposition.get("cause_owner") or "")
        authority = str(disposition.get("evidence_authority") or "")
        scope = str(disposition.get("retry_scope") or "")
        preserved = disposition.get("candidate_bytes_preserved") is True
    return {
        "schema_id": DISPOSITION_SCHEMA_ID,
        "cause": cause if cause in DISPOSITION_CAUSES else CAUSE_NOT_ESTABLISHED,
        "cause_owner": owner if owner in CAUSE_OWNERS else CAUSE_OWNER_UNKNOWN,
        "action": action,
        "retry_scope": scope if scope in RETRY_SCOPES else RETRY_SCOPE_NONE,
        "evidence_authority": (
            authority if authority in EVIDENCE_AUTHORITIES
            else EVIDENCE_AUTHORITY_NONE
        ),
        "provider_launched": action in PROVIDER_LAUNCHING_ACTIONS,
        "candidate_bytes_preserved": preserved,
        "hold_count": _bounded_count(hold_count),
        "attempt_count": _bounded_count(attempt_count),
        "avoided_provider_launches": _bounded_count(avoided_provider_launches),
    }


def _bounded_count(value: Any) -> int:
    """A non-negative bounded int, or 0 -- a bool is never a count."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, _EXIT_CODE_BOUND)


def _tail_cause(
    *, evidence: str, provider_code: str, provider_status: Any,
) -> tuple[str, str]:
    """Name the cause and authority behind one ``failure_disposition`` verdict.

    The legacy verdict already decided WHICH channel spoke; this re-reads that
    decision against the typed tables instead of re-deriving it, so the two can
    never disagree about the same terminal event. An evidence string no typed
    table recognises -- ``envelope_names_no_class``, ``no_provider_envelope``,
    or a refusal/code/status the matrix deliberately leaves unplaced -- names
    no cause and carries no authority, which is what makes it launch nothing.
    """
    field, _separator, value = evidence.partition("=")
    if field == "refusal_kind" and value in _REFUSAL_KIND_CAUSE:
        return _REFUSAL_KIND_CAUSE[value], EVIDENCE_AUTHORITY_PROVIDER_REFUSAL
    if field == "control_plane_reason" and value in _REASON_CAUSE:
        return _REASON_CAUSE[value], EVIDENCE_AUTHORITY_AIWORKHUB_REASON
    if field == "provider_code" and provider_code in _PROVIDER_CODE_CAUSE:
        return _PROVIDER_CODE_CAUSE[provider_code], EVIDENCE_AUTHORITY_PROVIDER_ENVELOPE
    if field == "provider_status" and provider_status in _PROVIDER_STATUS_CAUSE:
        return (
            _PROVIDER_STATUS_CAUSE[provider_status],
            EVIDENCE_AUTHORITY_PROVIDER_ENVELOPE,
        )
    return CAUSE_NOT_ESTABLISHED, EVIDENCE_AUTHORITY_NONE


# NF-2026-03384: a worker whose supervisor vanished (machine restart, killed
# supervisor) has no observed exit code. That is UNKNOWN, never 0 and never a
# proven failure; the evidence names it and no record ever claims exit code 0.
WORKER_EXIT_UNKNOWN_SUPERVISOR_LOST = "unknown_supervisor_lost"
_LOST_REFUSING_ROW_STATES = frozenset(
    {"cancel_requested", "cancelled", "canceled", "timed_out", "output_budget_exceeded",
     "token_budget_exceeded"}
)
_LOST_LIVE_RECORD_STATES = frozenset({"starting", "running"})
_LOST_RESULT_TAIL_BYTES = 64 * 1024


def successful_final_result_event(stdout_path: str | Path | None) -> bool:
    """True when the provider's stdout log ENDS with a successful ``result`` event.

    The last complete JSON event of the bounded tail must be a ``result`` with
    ``subtype == "success"`` and ``is_error`` false. An unreadable log, a cut
    line or any other last event reads as false.
    """
    last: object = None
    for raw_line in _read_log_tail(stdout_path, max_bytes=_LOST_RESULT_TAIL_BYTES).splitlines():
        line = _frame_payload(raw_line)
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            last = event
    return (
        isinstance(last, dict)
        and str(last.get("type") or "").strip().lower() == "result"
        and str(last.get("subtype") or "") == "success"
        and last.get("is_error") is False
    )


def _positive_pid(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def exit_unknown_after_supervisor_loss(
    supervisor_status: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] | None,
    supervisor_identity: Mapping[str, Any] | None,
) -> bool:
    """True only when the worker's exit code was never observed because its supervisor is gone.

    Every condition must hold: the supervisor record carries no exit code and is
    either still non-terminal or was stamped by the launcher as
    ``supervisor_incomplete``; the supervisor AND its child have a positive
    recorded pid whose pid + start-tick identity is PROVEN dead (an unknown or
    unreadable identity is not dead); and no request row records a
    cancellation, timeout or budget stop. Anything unreadable is false.
    """
    from . import process_identity

    try:
        if not isinstance(supervisor_status, Mapping) or not supervisor_status:
            return False
        if supervisor_status.get("exit_code") is not None:
            return False
        state = str(supervisor_status.get("state") or "")
        launcher_stamped = (
            state == "worker_failed"
            and supervisor_status.get("finalized_by") == "launcher"
            and str(supervisor_status.get("error") or "").startswith("supervisor_incomplete")
        )
        if state not in _LOST_LIVE_RECORD_STATES and not launcher_stamped:
            return False
        if any(
            not isinstance(row, Mapping) or str(row.get("state") or "") in _LOST_REFUSING_ROW_STATES
            for row in events or ()
        ):
            return False
        identity = supervisor_identity if isinstance(supervisor_identity, Mapping) else {}
        for pid, ticks in (
            (identity.get("pid"), identity.get("pid_start_ticks")),
            (supervisor_status.get("child_pid"), supervisor_status.get("child_pid_start_ticks")),
        ):
            # ``_process_proven_dead`` reads pid <= 0 as "absent"; a missing pid is no proof.
            if not _positive_pid(pid) or not process_identity._process_proven_dead(
                _positive_pid(pid), ticks
            ):
                return False
    except Exception:  # noqa: BLE001 -- unreadable evidence is never proof of death
        return False
    return True
