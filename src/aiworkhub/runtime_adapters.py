"""Pure runtime command planning for supported local task adapters.

The plans produced here are inert data.  They contain an argument vector and
working directory for a launcher to use.  This module never accepts or returns
a process environment mapping (the OpenCode worker config's ``environment`` is
inert config data for its own MCP server), and it starts a child process only
inside the bounded release probe :func:`probe_release`, which is version
detection -- not a task launch -- and drains its streams deterministically.
The one environment exception is :func:`claude_advisor_worker_env`, which
derives only Claude Code's one-key advisor kill switch from a plan.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import zoneinfo
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import cli_model_discovery, platform_io, reasoning_policy, runtime_executable_registry
from . import rework_session_resume as _rework_session_resume


SUPPORTED_ADAPTERS: tuple[str, ...] = (
    "vscode_lm",
    "claude_cli",
    "codex_cli",
    "deepseek_copilot_cli",
    "deepseek_vscode_lm",
    "glm_copilot_cli",
    "glm_vscode_lm",
    "grok_kilo_cli",
    "opencode_cli",
    "deepseek_manual",
)
LOCAL_ADAPTERS: tuple[str, ...] = (
    "vscode_lm",
    "claude_cli",
    "codex_cli",
    "deepseek_copilot_cli",
    "deepseek_vscode_lm",
    "glm_copilot_cli",
    "glm_vscode_lm",
    "grok_kilo_cli",
)
MANUAL_ONLY_ADAPTERS: tuple[str, ...] = ("deepseek_manual",)

ADAPTER_EXECUTABLES: Mapping[str, str] = MappingProxyType(
    {
        "vscode_lm": sys.executable,
        "claude_cli": "claude",
        "codex_cli": "codex",
        # Official GitHub Copilot CLI, driven in BYOK mode against DeepSeek's
        # OpenAI-compatible API (see deepseek_credentials.py).
        "deepseek_copilot_cli": "copilot",
        "deepseek_vscode_lm": sys.executable,
        # Official GitHub Copilot CLI, driven in BYOK mode against GLM's
        # OpenAI-compatible API (see glm_credentials.py).
        "glm_copilot_cli": "copilot",
        "glm_vscode_lm": sys.executable,
        # Official Kilo CLI, authenticated against xAI in a request-scoped
        # home by the launcher.  This pure planner never reads credentials.
        "grok_kilo_cli": "kilo",
        "opencode_cli": "opencode",
    }
)
# DeepSeek model selection. ``pro`` is the production coding default; ``flash``
# is the cheaper/faster variant. A DeepSeek-labeled task may use only these
# models -- never a GitHub-hosted Claude/GPT model.
DEEPSEEK_COPILOT_ADAPTER = "deepseek_copilot_cli"
DEEPSEEK_VSCODE_LM_ADAPTER = "deepseek_vscode_lm"
DEEPSEEK_SUPPORTED_MODELS: tuple[str, ...] = ("deepseek-v4-pro", "deepseek-v4-flash")
DEEPSEEK_DEFAULT_MODEL = "deepseek-v4-pro"
# Copilot BYOK env var whose value the launcher declares as secret-redacted via
# the CLI's ``--secret-env-vars`` flag; the key is never placed in argv.
DEEPSEEK_SECRET_ENV_VAR = "COPILOT_PROVIDER_API_KEY"

GLM_COPILOT_ADAPTER = "glm_copilot_cli"
GLM_VSCODE_LM_ADAPTER = "glm_vscode_lm"
# GLM_SUPPORTED_MODELS is the Copilot BYOK *credential* surface for the
# open.bigmodel.cn endpoint (see glm_credentials.py); it is NOT the editor's
# callable catalog. The set of GLM models AIWorkHub can drive through the
# editor is discovered from vscode.lm at runtime (see the editor model
# vocabulary below), never enumerated here.
GLM_SUPPORTED_MODELS: tuple[str, ...] = ("glm-5.2",)
GLM_DEFAULT_MODEL = "glm-5.2"
GLM_SECRET_ENV_VAR = "COPILOT_PROVIDER_API_KEY"
GROK_KILO_ADAPTER = "grok_kilo_cli"
GROK_KILO_SUPPORTED_MODELS: tuple[str, ...] = ("xai/grok-4.6",)
GROK_KILO_DEFAULT_MODEL = GROK_KILO_SUPPORTED_MODELS[0]
_KILO_EXTENSION_DIR_GLOB = "kilocode.kilo-code-*"
OPENCODE_CLI_ADAPTER = "opencode_cli"
OPENCODE_SNAP_BIN = "/snap/bin/opencode"
OPENCODE_SNAP_LAUNCHER = "/usr/bin/snap"
OPENCODE_SNAP_NAME = "opencode"
OPENCODE_SNAP_ROOT = "/snap/opencode"
OPENCODE_SNAP_TRUSTED_UID = 0
OPENCODE_SNAP_METADATA_MAX_BYTES = 65536
OPENCODE_SNAP_FAIL_CLOSED = "opencode_snap_launcher_fail_closed"
OPENCODE_WORKER_MCP_SERVER = "awh"
OPENCODE_PERMISSION_ALLOW = "allow"
OPENCODE_PERMISSION_DENY = "deny"
# The two environment variable NAMES a launcher sets for one OpenCode worker:
# the request-local ``awh`` config inline, and the switch that stops OpenCode
# merging a project-level config over it.  Names only -- consistent with this
# module's contract, the mapping itself is built by ``worker_workspace``.
OPENCODE_WORKER_CONFIG_ENV = "OPENCODE_CONFIG_CONTENT"
OPENCODE_DISABLE_PROJECT_CONFIG_ENV = "OPENCODE_DISABLE_PROJECT_CONFIG"
OPENCODE_WORKER_CONFIG_MAX_BYTES = 16384
OPENCODE_NAME_MAX_CHARS = 64
VSCODE_LM_ADAPTER = "vscode_lm"
WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER = "windows_native_cli_requires_appcontainer_sandbox"
# The single spelling of the Windows confinement backend.  This exact string is
# what worker_supervisor dispatches its AppContainer launch on
# (``execution_backend == "windows_appcontainer"``) and what repo_policy gates
# native-CLI launchability on.  Accepting any other spelling here would hand
# back a plan that READS as sandboxed while the supervisor falls through to its
# plain ``subprocess.Popen`` branch -- a worker held only by a kill-on-close Job
# Object, with no filesystem, registry or network boundary whatsoever.  One
# identifier, shared by planner, policy and supervisor, is what makes that
# mismatch impossible.
WINDOWS_APPCONTAINER_SANDBOX_BACKEND = "windows_appcontainer"

# ── Route families ─────────────────────────────────────────────────────────
# A route family is the PROTOCOL a route speaks, not the model behind it.
# ``glm_vscode_lm`` and ``deepseek_vscode_lm`` are two models over one editor
# bridge: they share a transport, a tool-dispatch allowlist and an event
# envelope, so every capability statement true of one is true of the other.
# Keying capability contracts on this value -- rather than on an adapter or
# model name -- is what lets a newly added model on an existing family inherit
# that family's verified contract without a code change
# (see provider_route_contracts.py).
ROUTE_FAMILY_EDITOR_VSCODE_LM = "editor_hosted_vscode_lm"
ROUTE_FAMILY_COPILOT_BYOK_CLI = "copilot_byok_cli"
ROUTE_FAMILY_CLAUDE_CLI = "claude_cli"
ROUTE_FAMILY_CODEX_CLI = "codex_cli"
ROUTE_FAMILY_KILO_XAI_CLI = "kilo_xai_cli"
ROUTE_FAMILY_OPENCODE_CLI = "opencode_cli"
ROUTE_FAMILY_UNKNOWN = "unknown"

_ROUTE_FAMILY_BY_ADAPTER: Mapping[str, str] = MappingProxyType(
    {
        VSCODE_LM_ADAPTER: ROUTE_FAMILY_EDITOR_VSCODE_LM,
        GLM_VSCODE_LM_ADAPTER: ROUTE_FAMILY_EDITOR_VSCODE_LM,
        DEEPSEEK_VSCODE_LM_ADAPTER: ROUTE_FAMILY_EDITOR_VSCODE_LM,
        DEEPSEEK_COPILOT_ADAPTER: ROUTE_FAMILY_COPILOT_BYOK_CLI,
        GLM_COPILOT_ADAPTER: ROUTE_FAMILY_COPILOT_BYOK_CLI,
        "claude_cli": ROUTE_FAMILY_CLAUDE_CLI,
        "codex_cli": ROUTE_FAMILY_CODEX_CLI,
        GROK_KILO_ADAPTER: ROUTE_FAMILY_KILO_XAI_CLI,
        OPENCODE_CLI_ADAPTER: ROUTE_FAMILY_OPENCODE_CLI,
    }
)

def route_family(adapter_id: str) -> str:
    """Return the protocol family this adapter speaks, or ``unknown``.

    An unrecognized adapter resolves to ``unknown`` rather than raising or
    guessing: callers fail closed on that value instead of letting a new
    adapter silently inherit some other family's capability contract.
    """

    if not isinstance(adapter_id, str):
        return ROUTE_FAMILY_UNKNOWN
    return _ROUTE_FAMILY_BY_ADAPTER.get(adapter_id, ROUTE_FAMILY_UNKNOWN)

# ── Worker temp authority environment variables ────────────────────────────
# THE single declaration of which environment variables carry a launched
# worker's temporary-file root.  Both real ProcessManager launch paths overlay
# exactly these keys with the request-owned repository-local temp authority
# (``.aiworkhub/temp/worker/<request_id>/tmp``) so a worker-run pytest/tempfile
# never lands in the shared system temp or inside the candidate worktree.  This
# is inert naming data only: consistent with this module's contract it never
# builds, mutates, or returns an environment mapping -- it just names the keys
# ``process_launcher.worker_launch_env`` and ``worker_workspace`` agree on
# (POSIX ``TMPDIR`` plus the ``TMP``/``TEMP`` names Windows and macOS honour).
WORKER_TEMP_ENV_VARS: tuple[str, ...] = ("TMPDIR", "TMP", "TEMP")

# ── Editor model vocabulary ────────────────────────────────────────────────
# THE single declaration of how a VS Code-reported model is judged callable.
# vscode_lm_bridge, workforce_catalog and the VS Code extension all consume
# these rules; tests/test_lm_model_discovery.py fails if any consumer drifts
# (the extension mirror is checked against these literals).
#
# This is deliberately NOT an enumeration of model names. The callable model
# names are read from ``vscode.lm.selectChatModels`` at runtime and surfaced
# into the config from that discovery -- never typed by hand. The only GLM name
# in this module is the SINGLE cold-start fallback below, which a running system
# never consults once a live editor host has reported a catalog.
#
# The non-callable filters below are measured exclusions, not an allowlist of
# names: ``copilotcli``/``claude-code`` picker entries return empty streams when
# invoked through the public LM API, and ``copilot-utility*`` entries have no
# tokenizer (``Unknown tokenizer: undefined`` on sendRequest).
EDITOR_NONCALLABLE_VENDORS: frozenset[str] = frozenset({"copilotcli", "claude-code"})
EDITOR_NONCALLABLE_ID_PREFIXES: tuple[str, ...] = ("copilot-utility",)
EDITOR_REQUESTED_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}$")
# Cold-start ONLY: used when no editor host has reported a callable catalog yet
# so a first launch is not dead. A running system consults the discovered
# catalog (bridge readiness / workforce catalog), never this constant.
GLM_COLD_START_FALLBACK_MODEL = "glm-5.2"


def _normalize_editor_token(value: Any) -> str:
    """Lower-case and fold non-alphanumeric runs to ``-``.

    Mirrors the extension's ``normalizedVscodeLmModelName`` so both sides agree
    on model identity when applying the non-callable filters.
    """

    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")


def editor_requested_name_ok(name: Any) -> bool:
    """True when ``name`` is a well-formed requested/reported model id."""

    return bool(EDITOR_REQUESTED_MODEL_RE.fullmatch(str(name or "").strip()))


def editor_model_is_callable(
    *, vendor: Any = "", model_id: Any = "", family: Any = "",
) -> bool:
    """Apply the measured non-callable provider filters to one reported model.

    A measured exclusion, never an allowlist of names: an excluded entry is one
    that demonstrably returns empty streams or has no tokenizer.
    """

    if _normalize_editor_token(vendor) in EDITOR_NONCALLABLE_VENDORS:
        return False
    id_n = _normalize_editor_token(model_id)
    family_n = _normalize_editor_token(family)
    return not any(
        id_n.startswith(prefix) or family_n.startswith(prefix)
        for prefix in EDITOR_NONCALLABLE_ID_PREFIXES
    )


def discover_callable_model_names(
    reported: Iterable[Mapping[str, Any]],
) -> list[str]:
    """Return the de-duplicated callable model names from a raw editor report.

    ``reported`` is the ``vscode.lm.selectChatModels`` result (each entry an
    id/family/vendor mapping). Non-callable providers are excluded and only
    regex-valid ids and families survive. No name is enumerated here: the set is
    exactly what the editor reported minus what measurement excludes.
    """

    names: list[str] = []
    for entry in reported:
        if not isinstance(entry, Mapping):
            continue
        if not editor_model_is_callable(
            vendor=entry.get("vendor"),
            model_id=entry.get("id"),
            family=entry.get("family"),
        ):
            continue
        for field in ("id", "family"):
            raw = str(entry.get(field) or "").strip()
            if raw and editor_requested_name_ok(raw) and raw not in names:
                names.append(raw)
    return names

# Codex normally keeps its own workspace-write sandbox.  When Task MCP already
# places the whole worker under an outer Landlock/bubblewrap filesystem sandbox,
# the coordinator may disable only Codex's nested sandbox to avoid an unsupported
# bwrap-inside-Landlock network-namespace setup.  The safe default is unchanged.
CODEX_INNER_SANDBOX_MODE_ENV = "AIWORKHUB_CODEX_INNER_SANDBOX_MODE"
CODEX_INNER_SANDBOX_MODES: tuple[str, ...] = ("workspace-write", "danger-full-access")

# Autonomous workers discover code through the injected AIWorkHub Source
# Graph. These provider-native denies leave exact Read/Edit and card-declared
# validation available, but prevent raw repository search from silently
# replacing Source Graph. Unsupported/unindexed targets are handled by a new,
# exact coordinator-authorized fallback card rather than by weakening a live
# worker run.
#
# THE single raw-discovery command vocabulary.  Every provider tuple below is
# derived from it, so a command is added or removed in exactly one place.  It is
# deliberately identical to ``repo_policy.MANDATORY_RAW_DISCOVERY_DENIES`` and
# ``tests/test_runtime_adapters.py`` fails if the two ever drift.  That module
# cannot be imported here to share the constant: ``repo_policy`` already imports
# this one, so the dependency may only ever run in that direction.
RAW_DISCOVERY_DENIED_COMMANDS: tuple[str, ...] = ("grep", "rg", "find", "tree")

# Native provider search tools, denied alongside the shell commands for BUILD
# workers: Source Graph is the discovery path a worker is held to, and the
# repository policy names it.  Claude exposes them as ``Grep``/``Glob`` tool
# names; Copilot takes lower-case ``grep``/``glob`` entries for
# ``--excluded-tools``.  A read-only reviewer is the measured exception -- see
# ``CLAUDE_REVIEWER_SEARCH_TOOLS`` -- and receives only the shell denies.
CLAUDE_RAW_DISCOVERY_TOOL_DENIES: tuple[str, ...] = ("Grep", "Glob")
COPILOT_RAW_DISCOVERY_EXCLUDED_TOOLS: tuple[str, ...] = ("grep", "glob")

CLAUDE_RAW_DISCOVERY_SHELL_DENIES: tuple[str, ...] = tuple(
    f"Bash({command} *)" for command in RAW_DISCOVERY_DENIED_COMMANDS
)
CLAUDE_RAW_DISCOVERY_DENIES: tuple[str, ...] = (
    CLAUDE_RAW_DISCOVERY_TOOL_DENIES + CLAUDE_RAW_DISCOVERY_SHELL_DENIES
)
COPILOT_RAW_DISCOVERY_EXCLUDES = ",".join(COPILOT_RAW_DISCOVERY_EXCLUDED_TOOLS)
COPILOT_RAW_DISCOVERY_DENIES: tuple[str, ...] = tuple(
    f"shell({command}:*)" for command in RAW_DISCOVERY_DENIED_COMMANDS
)

# ---------------------------------------------------------------------------
# Raw-discovery deny ENFORCEMENT capability.
#
# Denying raw search is a provider-CLI argv capability, not a policy wish.  A
# flag that does not exist cannot be passed, and a flag that is accepted and
# then silently discarded is worse than no flag at all, because every
# downstream reader treats the unenforced run as an enforced one.  So this
# records what each transport can actually do, and ``build_runtime_command``
# passes a deny only on the branches where that is true.
#
# Verified against the installed CLIs on 2026-09-07:
#   claude_cli     ``claude --help`` lists
#                  ``--disallowedTools, --disallowed-tools <tools...>``.
#   *_copilot_cli  ``copilot --help`` lists ``--deny-tool[=tools...]`` and
#                  ``--excluded-tools[=tools...]``.
#   codex_cli      ``codex exec --help`` lists NO tool-deny option of any kind,
#                  and ``codex debug prompt-input -c <unknown-key>=1`` exits 0,
#                  so a speculative ``-c`` override would be accepted and
#                  silently ignored rather than enforced.
#   grok_kilo_cli  ``kilo run --help`` lists NO tool-deny option.  Its
#                  ``--auto`` flag auto-approves "permissions that are not
#                  explicitly denied", and that denial set is on-disk config.
#   *_vscode_lm    builds no provider argv at all (the in-process bridge).
#
# Codex and Kilo can each still be constrained by an on-disk policy file (Codex
# execpolicy ``.rules``, loaded unless ``--ignore-rules``; Kilo's config
# permission block).  Neither is an argv concern and neither is provisioned by
# this module, so neither is claimed here.  Routing should prefer an enforcing
# transport for code cards until a launcher provisions such a file.
#
# The polarity is inverted relative to ``NO_FILE_READ_ADAPTERS`` on purpose: an
# unlisted or unknown adapter must default to "does not enforce", so a newly
# added transport can never inherit an enforcement claim nobody verified.
# ---------------------------------------------------------------------------
RAW_DISCOVERY_ENFORCING_ADAPTERS: frozenset[str] = frozenset(
    {"claude_cli", DEEPSEEK_COPILOT_ADAPTER, GLM_COPILOT_ADAPTER}
)
RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED = "adapter not verified for a tool-deny flag"
_RAW_DISCOVERY_ENFORCEMENT_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "claude_cli": "argv --disallowedTools",
        DEEPSEEK_COPILOT_ADAPTER: "argv --excluded-tools and --deny-tool",
        GLM_COPILOT_ADAPTER: "argv --excluded-tools and --deny-tool",
        "codex_cli": (
            "codex exec exposes no tool-deny flag and accepts unknown -c "
            "overrides silently"
        ),
        GROK_KILO_ADAPTER: "kilo run exposes no tool-deny flag",
        OPENCODE_CLI_ADAPTER: (
            "opencode run exposes no argv tool-deny flag; "
            "permission deny is request-local config"
        ),
        VSCODE_LM_ADAPTER: "in-process bridge builds no provider argv",
        GLM_VSCODE_LM_ADAPTER: "in-process bridge builds no provider argv",
        DEEPSEEK_VSCODE_LM_ADAPTER: "in-process bridge builds no provider argv",
    }
)

# ---------------------------------------------------------------------------
# Reviewer file-read capability.
#
# A quality reviewer receives its candidate as a review packet.  The vscode_lm
# routes run the reviewer model in-process inside the editor host and launch
# only a bounded response-applier subprocess, so the model is handed no
# file-read tool of any kind: it physically cannot open a packet delivered only
# as a filesystem path.  Such a reviewer is "blind" and needs the packet
# content delivered inline in its prompt instead (see quality_review).
#
# A Copilot CLI adapter normally does expose a file-read tool, but when the
# workforce records ``adapter_fallback_used`` the effective transport is the
# in-process vscode_lm bridge, so the reviewer is blind for this purpose too.
# ---------------------------------------------------------------------------

# Canonical worker file-read tool vocabulary, matched case-insensitively with
# ``-`` normalized to ``_``.  Kept identical to the provider read-event
# classifier so an offered capability set and an observed provider tool record
# agree on what counts as a file read.
WORKER_FILE_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {"read", "read_file", "readfile", "file_read"}
)

# Adapters that run the reviewer model in-process and expose no file-read tool.
NO_FILE_READ_ADAPTERS: frozenset[str] = frozenset(
    {VSCODE_LM_ADAPTER, GLM_VSCODE_LM_ADAPTER, DEEPSEEK_VSCODE_LM_ADAPTER}
)

# Provider family for each supported adapter.  Independence is measured by
# provider (and then model), never by adapter route, so both GLM routes map to
# the same provider.  An unknown adapter maps to itself so it can never be
# silently treated as identical to a known provider.
_ADAPTER_PROVIDERS: Mapping[str, str] = MappingProxyType(
    {
        "vscode_lm": "vscode_lm",
        "claude_cli": "claude",
        "codex_cli": "gpt",
        "deepseek_copilot_cli": "deepseek",
        "deepseek_vscode_lm": "deepseek",
        "glm_copilot_cli": "glm",
        "glm_vscode_lm": "glm",
        "grok_kilo_cli": "xai",
        OPENCODE_CLI_ADAPTER: "opencode",
    }
)

def provider_for_adapter(adapter_id: str) -> str:
    """Return the provider family an adapter belongs to.

    Independence classification compares provider families, so both GLM routes
    (`glm_copilot_cli`, `glm_vscode_lm`) resolve to ``glm``.  An unknown adapter
    resolves to its own id so it is never conflated with a known provider.
    """

    return _ADAPTER_PROVIDERS.get(str(adapter_id), str(adapter_id))


def adapter_provides_file_read(
    adapter_id: str, *, adapter_fallback_used: bool = False
) -> bool:
    """Return True when a reviewer on this adapter has a worker file-read tool.

    In-process vscode_lm routes never do.  A Copilot CLI adapter that fell back
    to the in-process bridge (``adapter_fallback_used``) is treated as blind for
    the same reason.  This is a pure capability statement and starts no process.
    """

    if adapter_id not in SUPPORTED_ADAPTERS:
        return False
    if adapter_id in NO_FILE_READ_ADAPTERS:
        return False
    if adapter_fallback_used:
        return False
    return True


def capability_set_has_file_read(tool_names: Iterable[str]) -> bool:
    """Return True when a reviewer tool capability set includes a file read.

    ``tool_names`` is the exact set of tool names offered to the reviewer.
    Names are lower-cased with ``-`` normalized to ``_``; a name matches when it
    equals a known read tool or ends with one on an underscore boundary, so
    ``Read``, ``read_file`` and ``aiworkhub_worker_file_read`` all count while a
    submit or source-graph tool does not.
    """

    for name in tool_names:
        normalized = str(name).strip().lower().replace("-", "_")
        if normalized in WORKER_FILE_READ_TOOL_NAMES:
            return True
        for candidate in WORKER_FILE_READ_TOOL_NAMES:
            if normalized.endswith("_" + candidate):
                return True
    return False


def adapter_enforces_raw_discovery_denies(adapter_id: str) -> bool:
    """Return True when this adapter's launch argv actually denies raw search.

    True only for a transport whose CLI was verified to expose a tool-deny
    flag that ``build_runtime_command`` passes (see
    ``RAW_DISCOVERY_ENFORCING_ADAPTERS``).  An unknown or unlisted adapter
    returns False, so an unverified transport is never credited with
    enforcement it does not perform.  This is a pure capability statement and
    starts no process.
    """

    return adapter_id in RAW_DISCOVERY_ENFORCING_ADAPTERS


def raw_discovery_enforcement_fact(adapter_id: str) -> dict[str, Any]:
    """Return the launch-time raw-discovery enforcement fact for an adapter.

    Inert evidence for routing and launch records: ``enforced`` says whether
    the built argv carries the deny, and ``reason`` names the verified flag
    that carries it, or why the transport has none.  A transport that cannot
    deny is reported honestly rather than being handed a flag that would be
    silently ignored.
    """

    return {
        "adapter_id": adapter_id,
        "enforced": adapter_enforces_raw_discovery_denies(adapter_id),
        "reason": _RAW_DISCOVERY_ENFORCEMENT_REASONS.get(
            adapter_id, RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
        ),
        "denied_commands": list(RAW_DISCOVERY_DENIED_COMMANDS),
        "indexed_file_rw": indexed_file_rw_enforcement_fact(adapter_id),
    }


# ---------------------------------------------------------------------------
# Indexed-file Read/Write ban capability (NF-2026-01721).
#
# Owner rule 2026-10-26: no seat uses a built-in Read on an indexed file or a
# built-in Write over an existing file; reads go through Source Graph, edits
# through semantic_edit, and Write only creates a new file.  Same polarity as
# the raw-discovery table: an unlisted adapter is NOT enforced.  A row is
# ``enforced`` only where a mechanism was measured in code; every other adapter
# carries a named ``gap:`` so nobody reads an unenforced seat as enforced.
#
#   claude_cli    PreToolUse hook (tool_guard_hook.py, NF-2026-01719).
#   opencode_cli  ``opencode_worker_permission_contract``: deny-by-default, and
#                 read/edit/write/patch/multiedit are listed denies.
#   *_vscode_lm   closed dispatch surface; no native Read/Write is ever offered.
#   *_copilot_cli Copilot's ``write`` permission kind covers create AND modify
#                 and the worker MCP surface has no create-file tool, so
#                 excluding the native file tools would delete new-file
#                 creation.  Nothing is excluded; the gap is recorded.
#   codex_cli/kilo  no tool-deny flag; codex accepts unknown -c keys silently.
# ---------------------------------------------------------------------------
_COPILOT_INDEXED_FILE_RW_GAP = (
    "gap:copilot write permission kind covers create and modify and the awh "
    "worker tools have no new-file tool; native file tools are not excluded"
)
_VSCODE_LM_INDEXED_FILE_RW_MECHANISM = (
    "closed dispatch surface: native Read/Write are never offered"
)
_INDEXED_FILE_RW_ENFORCEMENT_REASONS: Mapping[str, str] = MappingProxyType(
    {
        "claude_cli": "PreToolUse hook tool_guard_hook.py (NF-2026-01719)",
        OPENCODE_CLI_ADAPTER: (
            "OPENCODE_CONFIG_CONTENT permission deny-by-default with "
            "read/edit/write/patch/multiedit denied"
        ),
        VSCODE_LM_ADAPTER: _VSCODE_LM_INDEXED_FILE_RW_MECHANISM,
        GLM_VSCODE_LM_ADAPTER: _VSCODE_LM_INDEXED_FILE_RW_MECHANISM,
        DEEPSEEK_VSCODE_LM_ADAPTER: _VSCODE_LM_INDEXED_FILE_RW_MECHANISM,
        DEEPSEEK_COPILOT_ADAPTER: _COPILOT_INDEXED_FILE_RW_GAP,
        GLM_COPILOT_ADAPTER: _COPILOT_INDEXED_FILE_RW_GAP,
        "codex_cli": "gap:codex exec exposes no tool-deny flag",
        GROK_KILO_ADAPTER: "gap:kilo run exposes no tool-deny flag",
        "deepseek_manual": "gap:no launch of ours; a human drives this adapter",
    }
)
INDEXED_FILE_RW_ENFORCING_ADAPTERS: frozenset[str] = frozenset(
    adapter_id
    for adapter_id, reason in _INDEXED_FILE_RW_ENFORCEMENT_REASONS.items()
    if not reason.startswith("gap:")
)
INDEXED_FILE_RW_ENFORCEMENT_UNVERIFIED = (
    "gap:adapter not verified for an indexed-file read/write ban"
)


def indexed_file_rw_enforcement_fact(adapter_id: str) -> dict[str, Any]:
    """Return ``{enforced, mechanism, gap}`` for the indexed-file Read/Write ban.

    ``mechanism`` is set only when enforced and ``gap`` only when not, so a
    reader cannot mistake a named gap for a control.  Unknown adapters are not
    enforced.  Inert: starts no process.
    """

    enforced = adapter_id in INDEXED_FILE_RW_ENFORCING_ADAPTERS
    detail = _INDEXED_FILE_RW_ENFORCEMENT_REASONS.get(
        adapter_id, INDEXED_FILE_RW_ENFORCEMENT_UNVERIFIED
    )
    return {
        "adapter_id": adapter_id,
        "enforced": enforced,
        "mechanism": detail if enforced else "",
        "gap": "" if enforced else detail,
    }


# ---------------------------------------------------------------------------
# CLOSED TOOL SURFACE -- a SECOND, independent enforcement mechanism.
#
# ``adapter_enforces_raw_discovery_denies`` above is, and stays, a statement
# about launch ARGV: does the built command line carry a tool-deny flag.  It is
# read by routing and by launch records that need exactly that meaning, so it
# is not widened here.
#
# But argv is not the only way a rule can be enforced, and for one family it is
# not the relevant one.  The ``*_vscode_lm`` adapters build no provider argv at
# all: AIWorkHub is itself the tool server.  Verified 2026-09-08 against the
# shipped extension (``vscode-extension/extension.js``):
#
#   * ``options.tools`` for every request is ``vscodeLmToolsForRequest(...)``
#     (:5140), drawn only from the frozen ``VSCODE_LM_PRIVATE_TOOLS`` array
#     (:3195) -- 20 entries, every one an ``aiworkhub_*`` tool, plus the two
#     bridge-internal edit tools ``aiworkhub_manager_semantic_edit_stage`` and
#     ``..._finalize``.  The VS Code Language Model API offers a model only the
#     tools passed in ``options.tools``; the editor's own tool registry is
#     never read here, so nothing else is reachable.
#   * A returned tool call is re-checked against that offered set
#     (``permittedToolNames``, :5304) and against ``VSCODE_LM_PRIVATE_TOOLS``
#     (:3650), so an invented name is refused rather than executed.
#   * The Python side agrees: ``process_launcher.invoke_vscode_lm_worker_tool``
#     dispatches a fixed chain of ``tool_name == "<literal>"`` comparisons and
#     falls through to ``worker_bridge_tool_not_allowed``.
#
# There is therefore NO ``Grep``, ``Glob``, ``Edit`` or ``Write`` on that
# surface -- not denied, ABSENT -- which is a stronger guarantee than any deny
# flag, because a tool that is never offered cannot be called, mis-spelled
# around, or re-enabled by provider configuration.  Reporting this family as
# "unenforced" because it carries no argv flag inverts the truth.
#
# The one honest boundary: this describes the model AIWorkHub drives through
# ``sendRequest``.  It says nothing about what a human's own chat session may
# do in the same editor -- that is not this worker, and no adapter fact covers
# it.
# ---------------------------------------------------------------------------
CLOSED_TOOL_SURFACE_ADAPTERS: frozenset[str] = frozenset(
    {VSCODE_LM_ADAPTER, GLM_VSCODE_LM_ADAPTER, DEEPSEEK_VSCODE_LM_ADAPTER}
)
TOOL_SURFACE_MECHANISM_DISPATCH = "closed_dispatch_surface"
TOOL_SURFACE_MECHANISM_ARGV = "argv_tool_deny"
TOOL_SURFACE_MECHANISM_NONE = "none_at_launch"

# What each adapter's LAUNCH actually does about the raw file editor.  Stated
# per adapter rather than derived from "carries some deny flag", because the
# two are not the same question and conflating them overclaims.
#
#   absent_from_surface        the raw editor is not among the offered tools.
#   modify_denied_create_open  ``Edit`` is denied; ``Write`` is deliberately
#                              kept, so creating a new file and rewriting most
#                              of one -- the mandate's own exceptions -- remain
#                              possible, and Write-over-existing stays open and
#                              is recorded rather than blocked.
#   not_denied                 nothing at launch touches the editor.
RAW_EDITOR_ABSENT_FROM_SURFACE = "absent_from_surface"
RAW_EDITOR_MODIFY_DENIED_CREATE_OPEN = "modify_denied_create_open"
RAW_EDITOR_NOT_DENIED = "not_denied"
_RAW_EDITOR_DENY_STATES: Mapping[str, str] = MappingProxyType(
    {
        "claude_cli": RAW_EDITOR_MODIFY_DENIED_CREATE_OPEN,
        # Verified 2026-09-08 from ``copilot help permissions`` on the installed
        # CLI: the ``write`` permission kind "matches tools that create and
        # modify files".  One kind covers both, so denying modify-an-existing
        # would also deny new-file creation.  Left undenied deliberately.
        DEEPSEEK_COPILOT_ADAPTER: RAW_EDITOR_NOT_DENIED,
        GLM_COPILOT_ADAPTER: RAW_EDITOR_NOT_DENIED,
        "codex_cli": RAW_EDITOR_NOT_DENIED,
        GROK_KILO_ADAPTER: RAW_EDITOR_NOT_DENIED,
        OPENCODE_CLI_ADAPTER: RAW_EDITOR_NOT_DENIED,
        VSCODE_LM_ADAPTER: RAW_EDITOR_ABSENT_FROM_SURFACE,
        GLM_VSCODE_LM_ADAPTER: RAW_EDITOR_ABSENT_FROM_SURFACE,
        DEEPSEEK_VSCODE_LM_ADAPTER: RAW_EDITOR_ABSENT_FROM_SURFACE,
        # No launch of ours at all: a human drives this one. Named rather than
        # left to the default, so the ninth adapter is a stated fact.
        "deepseek_manual": RAW_EDITOR_NOT_DENIED,
    }
)


def adapter_serves_a_closed_tool_surface(adapter_id: str) -> bool:
    """Return True when AIWorkHub itself decides every tool this adapter offers.

    A pure capability statement, like its argv sibling, and unlisted defaults
    to False so a new transport can never inherit a guarantee nobody verified.
    """

    return adapter_id in CLOSED_TOOL_SURFACE_ADAPTERS


def tool_surface_enforcement_fact(adapter_id: str) -> dict[str, Any]:
    """How -- if at all -- this adapter's raw tool denies are enforced at launch.

    Three outcomes, not two.  ``closed_dispatch_surface`` means the raw tools
    are absent from the offered set; ``argv_tool_deny`` means the built command
    line carries a verified deny flag; ``none_at_launch`` means neither, and
    the only boundary left is what AIWorkHub records and finalizes afterwards.
    Inert evidence: it starts no process and reads no configuration.

    Search and EDITING are reported separately and must not be collapsed.  The
    Copilot pair carries a verified argv deny, but that deny names ``grep``
    and ``glob`` only: verified 2026-09-08 against the installed CLI, Copilot's
    permission kind ``write`` "matches tools that create and modify files", one
    kind for both, so there is no way to deny modifying an existing file
    without also denying new-file creation -- and creating a new file is one of
    the mandate's own exceptions.  Reporting those two adapters as
    editor-enforced because they carry SOME deny would be exactly the overclaim
    this module exists to prevent.
    """

    closed = adapter_serves_a_closed_tool_surface(adapter_id)
    argv_deny = adapter_enforces_raw_discovery_denies(adapter_id)
    if closed:
        mechanism = TOOL_SURFACE_MECHANISM_DISPATCH
        reason = (
            "AIWorkHub is the tool server: the offered set is a fixed "
            "aiworkhub_* allowlist, so raw search and the raw editor are "
            "absent rather than denied"
        )
    elif argv_deny:
        mechanism = TOOL_SURFACE_MECHANISM_ARGV
        reason = _RAW_DISCOVERY_ENFORCEMENT_REASONS.get(
            adapter_id, RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
        )
    else:
        mechanism = TOOL_SURFACE_MECHANISM_NONE
        reason = _RAW_DISCOVERY_ENFORCEMENT_REASONS.get(
            adapter_id, RAW_DISCOVERY_ENFORCEMENT_UNVERIFIED
        )
    return {
        "adapter_id": adapter_id,
        "mechanism": mechanism,
        "reason": reason,
        "raw_discovery_reachable": not (closed or argv_deny),
        "raw_editor_deny": _RAW_EDITOR_DENY_STATES.get(
            adapter_id, RAW_EDITOR_NOT_DENIED
        ),
        "argv_deny_enforced": argv_deny,
        "closed_tool_surface": closed,
    }


PathValue = str | os.PathLike[str]
ExecutableOverrides = Mapping[str, PathValue]


@dataclass(frozen=True, slots=True)
class ExecutableResolution:
    """Result of resolving one adapter's local executable."""

    adapter_id: str
    executable: str | None
    ok: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "executable": self.executable,
            "ok": self.ok,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class RuntimeAdapterPlan:
    """A validated, non-executing adapter command plan.

    ``argv`` is always a token list, never a shell command.  A manual-only
    plan is validation-successful but deliberately not launchable.

    ``reasoning_decision`` is the canonical effort decision (or ``None`` for a
    route with no verified effort control); ``context_capacity`` is a verified
    provider/model context window (or ``None`` when unknown), never a task
    spend cap or an estimate.  The effort control tokens are already present in
    ``argv`` when the decision was applied, so ``argv`` is the single source of
    truth for what actually runs.
    """

    adapter_id: str
    argv: list[str]
    cwd: str | None
    executable: str | None
    launchable: bool
    manual_only: bool
    validation_ok: bool
    validation_reason: str
    reasoning_decision: reasoning_policy.ReasoningDecision | None = None
    context_capacity: int | None = None
    stdin_text: str | None = None
    # Claude Code advisor outcome of a claude_cli worker plan:
    # ``advisor_off``, ``advisor_applied:<alias>`` or
    # ``advisor_skipped:<reason>``; None for every other plan.
    advisor_status: str | None = None

    @property
    def reason(self) -> str:
        """Short alias useful to callers rendering adapter status."""
        return self.validation_reason

    @property
    def reasoning_receipt(self) -> dict[str, Any] | None:
        """Truthful, bounded account of the effort control on this plan.

        ``None`` when no decision was derived (an editor bridge or a route with
        no verified effort control).  ``flag_emitted`` is ``True`` only when the
        decision status is APPLIED *and* this route's verified spelling actually
        placed tokens in ``argv``; a capability-ceiling, provider-default,
        unsupported, or unverifiable decision is reported as not applied and not
        emitted, never claimed otherwise.
        """

        decision = self.reasoning_decision
        if decision is None:
            return None
        route_effort = decision.route_effort
        applied = bool(route_effort is not None and route_effort.applied)
        applied_key = route_effort.applied_key if applied and route_effort is not None else None
        flag_emitted = bool(applied and applied_key is not None and _effort_flag_tokens(self.adapter_id, applied_key))
        return {
            "applied": applied,
            "flag_emitted": flag_emitted,
            "status": None if route_effort is None else route_effort.status.value,
            "profile": decision.profile.value,
            "applied_key": applied_key,
            "provider_family": decision.request.provider_family.value,
            "difficulty": decision.request.difficulty.value,
            "context_capacity": self.context_capacity,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "executable": self.executable,
            "launchable": self.launchable,
            "manual_only": self.manual_only,
            "validation_ok": self.validation_ok,
            "validation_reason": self.validation_reason,
        }


def _invalid_plan(
    adapter_id: str,
    reason: str,
    *,
    cwd: str | None = None,
    manual_only: bool = False,
) -> RuntimeAdapterPlan:
    return RuntimeAdapterPlan(
        adapter_id=adapter_id,
        argv=[],
        cwd=cwd,
        executable=None,
        launchable=False,
        manual_only=manual_only,
        validation_ok=False,
        validation_reason=reason,
    )


def _validate_override_mapping(
    executable_overrides: ExecutableOverrides | None,
) -> str | None:
    if executable_overrides is None:
        return None
    if not isinstance(executable_overrides, Mapping):
        return "executable overrides must be a mapping keyed by adapter id"
    if any(key not in ADAPTER_EXECUTABLES for key in executable_overrides):
        return "executable overrides contain an unsupported adapter key"
    return None


def _resolve_override(adapter_id: str, raw_path: PathValue) -> ExecutableResolution:
    try:
        candidate = Path(raw_path)
    except (TypeError, ValueError):
        return ExecutableResolution(
            adapter_id, None, False, "executable override must be a filesystem path"
        )

    if not candidate.is_absolute():
        return ExecutableResolution(
            adapter_id, None, False, "executable override must be an absolute path"
        )

    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return ExecutableResolution(
            adapter_id, None, False, "executable override does not exist"
        )

    if not resolved.is_file():
        return ExecutableResolution(
            adapter_id, None, False, "executable override is not a file"
        )
    if not os.access(resolved, os.X_OK):
        return ExecutableResolution(
            adapter_id, None, False, "executable override is not executable"
        )

    return ExecutableResolution(adapter_id, str(resolved), True, "")


def _default_kilo_extension_roots() -> tuple[Path, ...]:
    """Return only the bounded editor extension roots Kilo officially uses."""

    home = Path.home()
    return (
        home / ".vscode" / "extensions",
        home / ".vscode-server" / "extensions",
        home / ".vscode-server-insiders" / "extensions",
    )


def _kilo_extension_version(path: Path) -> tuple[int, ...]:
    match = re.search(r"kilocode\.kilo-code-(\d+(?:\.\d+)*)", path.name)
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def _resolve_kilo_extension_executable(adapter_id: str) -> ExecutableResolution:
    binary_name = platform_io.executable_name("kilo")
    candidates: list[Path] = []
    for root in _default_kilo_extension_roots():
        # A root the process may not stat (an AppContainer sandbox denies the
        # user profile) is an absent root, never a provider-preflight crash.
        try:
            if root.is_symlink() or not root.is_dir():
                continue
            extension_dirs = sorted(
                root.glob(_KILO_EXTENSION_DIR_GLOB), key=lambda path: path.name
            )[:128]
        except OSError:
            continue
        for extension_dir in extension_dirs:
            candidate = extension_dir / "bin" / binary_name
            if (
                extension_dir.is_symlink()
                or candidate.parent.is_symlink()
                or candidate.is_symlink()
            ):
                continue
            if candidate.is_file() and os.access(candidate, os.X_OK):
                candidates.append(candidate)
    if not candidates:
        return ExecutableResolution(
            adapter_id, None, False, "executable not found: kilo"
        )
    selected = max(
        candidates,
        key=lambda path: (_kilo_extension_version(path.parent.parent), str(path)),
    )
    try:
        resolved = selected.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return ExecutableResolution(
            adapter_id, None, False, "discovered Kilo executable is not a file"
        )
    return ExecutableResolution(adapter_id, str(resolved), True, "")


def _is_snap_launcher(resolved: Path) -> bool:
    """Match only the platform launcher path; its trust is checked separately."""
    try:
        launcher = Path(OPENCODE_SNAP_LAUNCHER).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return False
    return resolved == launcher


def _snap_fail(adapter_id: str, detail: str) -> ExecutableResolution:
    return ExecutableResolution(
        adapter_id, None, False, f"{OPENCODE_SNAP_FAIL_CLOSED}:{detail}"
    )


def _snap_trusted_owner(st: os.stat_result) -> bool:
    return st.st_uid == OPENCODE_SNAP_TRUSTED_UID


def _snap_not_writable(st: os.stat_result) -> bool:
    return not st.st_mode & 0o022


def _snap_regular_file(path: Path) -> os.stat_result | None:
    """Return an lstat only for a regular file, never for a symlink."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return st


def _snap_trusted_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISDIR(st.st_mode)
        and _snap_trusted_owner(st)
        and _snap_not_writable(st)
    )


def _snap_metadata_is_classic(metadata: bytes) -> bool:
    """Read the two required top-level snap.yaml facts without YAML execution."""
    try:
        text = metadata.decode("utf-8")
    except UnicodeDecodeError:
        return False
    values: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith((" ", "\t")):
            continue
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or key not in {"name", "confinement"}:
            continue
        if key in values:
            return False
        values[key] = value.strip().strip("'\"")
    return (
        values.get("name") == OPENCODE_SNAP_NAME
        and values.get("confinement") == "classic"
    )


def _authenticate_classic_snap_opencode(adapter_id: str) -> ExecutableResolution:
    """Authenticate and return a classic Snap's real OpenCode executable.

    The generic snap launcher needs capabilities that the worker's Landlock
    boundary intentionally withholds. A classic Snap already runs without
    snap confinement, so the safe equivalent is its exact installed binary,
    after verifying the root-owned launcher, layout, metadata, and target.
    """
    launcher = Path(OPENCODE_SNAP_LAUNCHER)
    launcher_st = _snap_regular_file(launcher)
    if (
        launcher_st is None
        or not _snap_trusted_owner(launcher_st)
        or not _snap_not_writable(launcher_st)
        or not launcher_st.st_mode & 0o111
    ):
        return _snap_fail(adapter_id, "snap_launcher_untrusted")

    root = Path(OPENCODE_SNAP_ROOT)
    if root.is_symlink() or not _snap_trusted_dir(root):
        return _snap_fail(adapter_id, "snap_root_untrusted")
    try:
        base = root.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return _snap_fail(adapter_id, "snap_root_missing")
    if base != root:
        return _snap_fail(adapter_id, "snap_root_untrusted")

    current_link = root / "current"
    try:
        current_link_st = os.lstat(current_link)
        current_real = current_link.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return _snap_fail(adapter_id, "current_missing")
    if not stat.S_ISLNK(current_link_st.st_mode) or not _snap_trusted_owner(
        current_link_st
    ):
        return _snap_fail(adapter_id, "current_untrusted")
    if current_real.parent != base or not _snap_trusted_dir(current_real):
        return _snap_fail(adapter_id, "current_escapes_snap_root")

    meta_dir = current_real / "meta"
    if not _snap_trusted_dir(meta_dir):
        return _snap_fail(adapter_id, "metadata_directory_untrusted")
    meta_path = meta_dir / "snap.yaml"
    meta_st = _snap_regular_file(meta_path)
    if meta_st is None:
        return _snap_fail(adapter_id, "metadata_missing")
    if not _snap_trusted_owner(meta_st):
        return _snap_fail(adapter_id, "metadata_not_root_owned")
    if not _snap_not_writable(meta_st):
        return _snap_fail(adapter_id, "metadata_writable")
    if meta_st.st_size > OPENCODE_SNAP_METADATA_MAX_BYTES:
        return _snap_fail(adapter_id, "metadata_malformed")
    try:
        metadata = meta_path.read_bytes()
    except OSError:
        return _snap_fail(adapter_id, "metadata_malformed")
    if (
        len(metadata) > OPENCODE_SNAP_METADATA_MAX_BYTES
        or not _snap_metadata_is_classic(metadata)
    ):
        return _snap_fail(adapter_id, "snap_not_classic")

    bin_dir = current_real / "bin"
    if not _snap_trusted_dir(bin_dir):
        return _snap_fail(adapter_id, "executable_directory_untrusted")
    executable = bin_dir / OPENCODE_SNAP_NAME
    executable_st = _snap_regular_file(executable)
    if executable_st is None:
        return _snap_fail(adapter_id, "executable_missing")
    if not _snap_trusted_owner(executable_st):
        return _snap_fail(adapter_id, "executable_not_root_owned")
    if not _snap_not_writable(executable_st):
        return _snap_fail(adapter_id, "executable_writable")
    if not executable_st.st_mode & 0o111:
        return _snap_fail(adapter_id, "executable_not_executable")
    return ExecutableResolution(adapter_id, str(executable), True, "")


def _resolve_codex_windows_stable_shim(
    executable: Path,
) -> tuple[bool, Path | None]:
    """Resolve the trusted Codex desktop shim to the exact native CLI.

    cmd.exe cannot execute batch files from a user-profile install inside the
    AppContainer. Recognize only the stable launcher under LocalAppData and
    reproduce its newest-directory selection. A false recognized flag means
    callers must preserve the arbitrary shim unchanged.
    """
    if not _is_windows_host() or executable.name.lower() != "codex.cmd":
        return False, None
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if not local_app_data:
        return False, None
    expected_shim = Path(local_app_data) / "OpenAI" / "Codex" / "shim" / "codex.cmd"
    try:
        expected_resolved = expected_shim.resolve(strict=True)
        if os.path.normcase(str(executable)) != os.path.normcase(
            str(expected_resolved)
        ):
            return False, None
        with open(executable, encoding="utf-8", errors="replace") as stream:
            source = stream.read(65537)
    except (OSError, RuntimeError, ValueError):
        return False, None
    if len(source) > 65536 or "\x00" in source:
        return False, None

    commands = tuple(
        line.strip()
        for line in source.splitlines()
        if line.strip() and not line.lstrip().lower().startswith("rem ")
    )
    expected_commands = (
        "@echo off",
        "setlocal",
        'set "CODEX_ROOT=%LOCALAPPDATA%\\OpenAI\\Codex\\bin"',
        'set "CODEX_BIN="',
        'for /f "delims=" %%i in (\'dir /b /a:d /o:-d "%CODEX_ROOT%" '
        "2^>nul\') do (",
        'if not defined CODEX_BIN if exist "%CODEX_ROOT%\\%%i\\codex.exe" '
        'set "CODEX_BIN=%CODEX_ROOT%\\%%i\\codex.exe"',
        ")",
        "if not defined CODEX_BIN (",
        'echo [codex shim] codex.exe not found under "%CODEX_ROOT%" 1>&2',
        "exit /b 9009",
        ")",
        '"%CODEX_BIN%" %*',
    )
    if commands == (
        "@echo off",
        'call "%APPDATA%\\npm\\codex.cmd" %*',
        "exit /b %ERRORLEVEL%",
    ):
        app_data = os.environ.get("APPDATA", "")
        architecture = os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
        target = {
            "amd64": ("x64", "x86_64-pc-windows-msvc"),
            "arm64": ("arm64", "aarch64-pc-windows-msvc"),
        }.get(architecture)
        if not app_data or not Path(app_data).is_absolute() or target is None:
            return True, None
        package_root = Path(app_data) / "npm" / "node_modules" / "@openai" / "codex"
        arch, triple = target
        vendors = (
            package_root / "node_modules" / "@openai" / f"codex-win32-{arch}" / "vendor",
            package_root / "vendor",
        )
        try:
            for vendor in vendors:
                binary = vendor / triple / "bin" / "codex.exe"
                if not binary.is_file():
                    continue
                selected = binary.resolve(strict=True)
                selected.relative_to(package_root.resolve(strict=True))
                if not os.access(selected, os.X_OK):
                    return True, None
                return True, selected
        except (OSError, RuntimeError, ValueError):
            return True, None
        return True, None
    if commands != expected_commands:
        return False, None

    bin_root = expected_shim.parent.parent / "bin"
    try:
        candidates = [
            (entry.stat().st_mtime_ns, entry / "codex.exe")
            for entry in bin_root.iterdir()
            if entry.is_dir() and (entry / "codex.exe").is_file()
        ]
        if not candidates:
            return True, None
        selected = max(candidates, key=lambda item: item[0])[1].resolve(strict=True)
        selected.relative_to(bin_root.resolve(strict=True))
        if not selected.is_file() or not os.access(selected, os.X_OK):
            return True, None
    except (OSError, RuntimeError, ValueError):
        return True, None
    return True, selected


# NF-2026-02066: ``shutil.which`` walks PATH x PATHEXT on every call (17.6k
# access checks per full dashboard snapshot on Windows).  Resolutions are
# memoized in-process for a short, named TTL under a key holding every input
# the uncached path reads -- the adapter, PATH, PATHEXT, the explicit override,
# the home/profile variables the extension-root discovery reads, the platform,
# and the identity of ``shutil.which``/``os.access`` and of this module's own
# discovery helpers -- so a test that monkeypatches any of them, or PATH,
# bypasses the memo without a reset.  A memoized success is re-verified on
# every hit (still a regular executable file) and re-resolved when it is not.
EXECUTABLE_RESOLUTION_TTL_SECONDS = 60.0
_EXECUTABLE_RESOLUTION_MAX_ENTRIES = 128
_EXECUTABLE_RESOLUTION_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "XDG_DATA_HOME",
)
_EXECUTABLE_RESOLUTION_HELPERS: tuple[str, ...] = (
    "_resolve_executable_uncached",
    "_resolve_override",
    "_validate_override_mapping",
    "_resolve_kilo_extension_executable",
    "_default_kilo_extension_roots",
    "_resolve_codex_windows_stable_shim",
    "_is_snap_launcher",
    "_authenticate_classic_snap_opencode",
    "_is_linux_host",
    "OPENCODE_SNAP_BIN",
)
_EXECUTABLE_RESOLUTION_LOCK = threading.Lock()
_EXECUTABLE_RESOLUTION_MEMO: "OrderedDict[tuple[Any, ...], tuple[float, ExecutableResolution]]" = (
    OrderedDict()
)


def reset_executable_resolution_cache() -> None:
    """Drop every memoized executable resolution (tests and explicit refresh)."""

    with _EXECUTABLE_RESOLUTION_LOCK:
        _EXECUTABLE_RESOLUTION_MEMO.clear()


def _executable_resolution_key(
    adapter_id: str, executable_overrides: ExecutableOverrides | None
) -> tuple[Any, ...] | None:
    """Return the memo key, or None when an input cannot be keyed exactly."""

    override: Any = None
    if executable_overrides is not None:
        if not isinstance(executable_overrides, Mapping):
            return None
        try:
            override = tuple(
                sorted(
                    (str(key), type(value).__name__, os.fspath(value))
                    for key, value in executable_overrides.items()
                )
            )
        except (TypeError, ValueError):
            return None
    # The callables themselves (hashed by identity) are held in the key, never
    # their id(): a freed monkeypatch fake could hand its id to a new one.
    module_globals = globals()
    helpers = tuple(module_globals.get(name) for name in _EXECUTABLE_RESOLUTION_HELPERS)
    return (
        adapter_id,
        ADAPTER_EXECUTABLES.get(adapter_id),
        tuple(os.environ.get(name) for name in _EXECUTABLE_RESOLUTION_ENV_KEYS),
        override,
        # Platform branches all go through platform_io (no raw sys.platform).
        platform_io.is_windows(),
        platform_io.is_linux(),
        os.name,
        shutil.which,
        os.access,
        Path.resolve,
        Path.is_file,
        Path.home,
        helpers,
    )


def _memoized_resolution_still_valid(resolution: ExecutableResolution) -> bool:
    if not resolution.ok:
        return True
    executable = resolution.executable
    if not isinstance(executable, str) or not executable:
        return False
    try:
        return os.path.isfile(executable) and os.access(executable, os.X_OK)
    except (OSError, ValueError):
        return False


def resolve_executable(
    adapter_id: str,
    executable_overrides: ExecutableOverrides | None = None,
) -> ExecutableResolution:
    """Memoized :func:`_resolve_executable_uncached` (identical results).

    The memo is in-process only and bounded in entries and age
    (``EXECUTABLE_RESOLUTION_TTL_SECONDS``).
    """

    key = _executable_resolution_key(adapter_id, executable_overrides)
    if key is None:
        return _resolve_executable_uncached(adapter_id, executable_overrides)
    now = time.monotonic()
    with _EXECUTABLE_RESOLUTION_LOCK:
        entry = _EXECUTABLE_RESOLUTION_MEMO.get(key)
    if entry is not None:
        stored_at, memoized = entry
        if now - stored_at < EXECUTABLE_RESOLUTION_TTL_SECONDS and (
            _memoized_resolution_still_valid(memoized)
        ):
            return memoized
    resolution = _resolve_executable_uncached(adapter_id, executable_overrides)
    with _EXECUTABLE_RESOLUTION_LOCK:
        _EXECUTABLE_RESOLUTION_MEMO[key] = (now, resolution)
        _EXECUTABLE_RESOLUTION_MEMO.move_to_end(key)
        while len(_EXECUTABLE_RESOLUTION_MEMO) > _EXECUTABLE_RESOLUTION_MAX_ENTRIES:
            _EXECUTABLE_RESOLUTION_MEMO.popitem(last=False)
    return resolution


def _resolve_executable_uncached(
    adapter_id: str,
    executable_overrides: ExecutableOverrides | None = None,
) -> ExecutableResolution:
    """Resolve a supported adapter executable without executing it.

    Caller-provided overrides take precedence over ``shutil.which``.  Override
    values are accepted only for local adapters and only as absolute paths to
    executable regular files.
    """

    if adapter_id not in SUPPORTED_ADAPTERS:
        return ExecutableResolution(
            adapter_id, None, False, "unsupported adapter"
        )

    override_error = _validate_override_mapping(executable_overrides)
    if override_error:
        return ExecutableResolution(adapter_id, None, False, override_error)

    if adapter_id in MANUAL_ONLY_ADAPTERS:
        return ExecutableResolution(
            adapter_id,
            None,
            False,
            "manual-only adapter has no local executable",
        )

    if executable_overrides is not None and adapter_id in executable_overrides:
        return _resolve_override(adapter_id, executable_overrides[adapter_id])

    binary = ADAPTER_EXECUTABLES[adapter_id]
    discovered = shutil.which(binary)
    if not discovered:
        if adapter_id == GROK_KILO_ADAPTER:
            return _resolve_kilo_extension_executable(adapter_id)
        if adapter_id == OPENCODE_CLI_ADAPTER and _is_linux_host():
            try:
                wrapper = Path(OPENCODE_SNAP_BIN)
                resolved = wrapper.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                return ExecutableResolution(
                    adapter_id, None, False, f"executable not found: {binary}"
                )
            if not resolved.is_file() or not os.access(resolved, os.X_OK):
                return ExecutableResolution(
                    adapter_id,
                    None,
                    False,
                    f"discovered executable is not executable: {binary}",
                )
            if _is_snap_launcher(resolved):
                return _authenticate_classic_snap_opencode(adapter_id)
            return ExecutableResolution(adapter_id, str(wrapper), True, "")
        return ExecutableResolution(
            adapter_id, None, False, f"executable not found: {binary}"
        )

    try:
        discovered_path = Path(discovered)
        resolved = discovered_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return ExecutableResolution(
            adapter_id, None, False, f"discovered executable is not a file: {binary}"
        )

    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return ExecutableResolution(
            adapter_id, None, False, f"discovered executable is not executable: {binary}"
        )

    if adapter_id == "codex_cli":
        recognized, native = _resolve_codex_windows_stable_shim(resolved)
        if recognized:
            if native is None:
                return ExecutableResolution(
                    adapter_id,
                    None,
                    False,
                    "Codex stable launcher target not found",
                )
            resolved = native

    if adapter_id == OPENCODE_CLI_ADAPTER and _is_snap_launcher(resolved):
        return _authenticate_classic_snap_opencode(adapter_id)

    executable = (
        str(discovered_path) if adapter_id == OPENCODE_CLI_ADAPTER else str(resolved)
    )
    return ExecutableResolution(adapter_id, executable, True, "")


def resolve_deepseek_model(model: str | None) -> tuple[str | None, str | None]:
    """Resolve and guard a DeepSeek model selection.

    Returns ``(resolved_model, None)`` for a supported model, defaulting a
    missing selection to production ``deepseek-v4-pro``. Returns
    ``(None, reason)`` for any non-DeepSeek model so a DeepSeek-labeled task can
    never be routed to a GitHub-hosted Claude/GPT model.
    """
    if model is None:
        return DEEPSEEK_DEFAULT_MODEL, None
    if not isinstance(model, str) or not model.strip():
        return None, "model must be a nonempty string when provided"
    if "\x00" in model:
        return None, "model contains a NUL character"
    candidate = model.strip()
    if candidate not in DEEPSEEK_SUPPORTED_MODELS:
        return None, (
            "unsupported_deepseek_model:"
            f"{candidate}:allowed={'|'.join(DEEPSEEK_SUPPORTED_MODELS)}"
        )
    return candidate, None


def resolve_grok_kilo_model(model: str | None) -> tuple[str | None, str | None]:
    """Resolve the single xAI model supported by the Kilo CLI adapter."""

    if model is None:
        return GROK_KILO_DEFAULT_MODEL, None
    if not isinstance(model, str) or not model.strip() or "\x00" in model:
        return None, "unsupported_grok_kilo_model:malformed"
    candidate = model.strip()
    if candidate not in GROK_KILO_SUPPORTED_MODELS:
        return None, (
            "unsupported_grok_kilo_model:"
            f"{candidate}:allowed={'|'.join(GROK_KILO_SUPPORTED_MODELS)}"
        )
    return candidate, None


def resolve_opencode_model(model: str | None) -> tuple[str | None, str | None]:
    """Preserve an exact OpenCode ``provider/model`` identity; no inventory."""

    if model is None or (isinstance(model, str) and not model.strip()):
        return None, "unsupported_opencode_model:model_required"
    if not isinstance(model, str) or "\x00" in model:
        return None, "unsupported_opencode_model:malformed"
    candidate = model.strip()
    if any(ch.isspace() for ch in candidate):
        return None, "unsupported_opencode_model:malformed"
    provider, sep, remainder = candidate.partition("/")
    if not sep or not provider or not remainder or remainder.startswith("/"):
        return None, "unsupported_opencode_model:missing_provider_or_model"
    return candidate, None


def opencode_model_is_free_tier(model: str) -> bool:
    """Exact shape of OpenCode's hosted free-tier identity: ``opencode/<x>-free``.

    The free route 403s "can only be used from within OpenCode" through a
    headless ``opencode_cli`` launch (NF-2026-01081). Callers use this to
    report or block the restriction without dropping the identity from
    discovery. Whether a per-request sandbox HOME losing the persistent
    client session is the unavoidable cause is unmeasured: no live canary
    has exercised this route through this adapter.
    """

    provider, sep, remainder = model.partition("/")
    return bool(sep) and provider == "opencode" and remainder.endswith("-free")


def _is_glm_family(name: str) -> bool:
    """True when ``name`` normalizes into the GLM provider family."""

    return _normalize_editor_token(name).startswith("glm")


def resolve_glm_model(
    model: str | None,
    observed_models: Iterable[str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve and guard a GLM model selection against the editor-discovered set.

    ``observed_models`` is the set of models the editor actually reported (a
    discovery result). When it is provided, ONLY a reported model resolves; any
    other name is refused BY NAME together with the reported catalog -- never
    silently accepted and never silently dropped. When it is ``None`` -- a
    cold start, or a route with no editor catalog such as Copilot BYOK -- any
    well-formed GLM-family id is accepted so the route's own authoritative gate
    (bridge readiness or the credential layer) can confirm it, and a missing
    selection defaults to the single named cold-start fallback. No enumerated
    list of GLM names gates this: the vocabulary is family shape + discovery.
    """
    if model is None:
        candidate = GLM_COLD_START_FALLBACK_MODEL
    else:
        if not isinstance(model, str) or not model.strip():
            return None, "model must be a nonempty string when provided"
        if "\x00" in model:
            return None, "model contains a NUL character"
        candidate = model.strip()
    if observed_models is not None:
        observed = [str(value).strip() for value in observed_models if str(value).strip()]
        if candidate not in observed:
            catalog = "|".join(sorted(set(observed))) or "none"
            return None, (
                "unsupported_glm_model:"
                f"{candidate}:not_reported_by_editor:observed={catalog}"
            )
        return candidate, None
    if not editor_requested_name_ok(candidate) or not _is_glm_family(candidate):
        return None, f"unsupported_glm_model:{candidate}:not_glm_family_or_malformed"
    return candidate, None


def _resolve_repo(repo: PathValue) -> tuple[str | None, str | None]:
    if isinstance(repo, str) and not repo.strip():
        return None, "repo path must be nonempty"

    try:
        resolved = Path(repo).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None, "repo path does not exist or cannot be resolved"

    if not resolved.is_dir():
        return None, "repo path is not a directory"
    return str(resolved), None


def _is_windows_host() -> bool:
    # Every platform branch belongs to platform_io.  This stays a named
    # function only because it is the seam the adapter tests inject a host
    # platform through; the decision itself is made in exactly one module.
    return platform_io.is_windows()


def _is_linux_host() -> bool:
    return platform_io.is_linux()


def _resolve_additional_readonly_dirs(
    values: Sequence[PathValue] | None,
) -> tuple[list[str], str | None]:
    """Resolve coordinator-approved Copilot read directories.

    The repository launcher owns the allowlist decision; this adapter layer
    only enforces an absolute, existing-directory argv shape and deduplicates
    it.  It never broadens a file path to a directory itself.
    """
    if values is None:
        return [], None
    if isinstance(values, (str, bytes, os.PathLike)):
        return [], "additional readonly dirs must be a sequence of paths"
    resolved: list[str] = []
    try:
        candidates = list(values)
    except TypeError:
        return [], "additional readonly dirs must be a sequence of paths"
    for raw in candidates:
        try:
            candidate = Path(raw)
        except (TypeError, ValueError):
            return [], "additional readonly dir must be a filesystem path"
        if not candidate.is_absolute():
            return [], "additional readonly dir must be absolute"
        try:
            directory = candidate.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return [], "additional readonly dir does not exist"
        if not directory.is_dir():
            return [], "additional readonly path is not a directory"
        value = str(directory)
        if value not in resolved:
            resolved.append(value)
    return resolved, None


_WORKER = "mcp__aiworkhub_worker_ai_tools__aiworkhub_worker_"

# Tools any worker may hold, whatever its role.
CLAUDE_READ_TOOLS: tuple[str, ...] = (
    "Read",
    "Bash",
    f"{_WORKER}source_graph_query",
    f"{_WORKER}session_current_state",
    f"{_WORKER}ai_memory_search",
    f"{_WORKER}ai_memory_get",
    f"{_WORKER}ai_memory_related",
    f"{_WORKER}kb_search",
    f"{_WORKER}kb_get",
    f"{_WORKER}kb_related",
    f"{_WORKER}validation_output_page",
    f"{_WORKER}exit_preflight",
    # RM-2026-00047: any worker may receive a manager correction and must be
    # able to acknowledge it; the ack changes no repository file.
    f"{_WORKER}steering_ack",
)

# NF-2026-01203: the card's OWN declared validation, run through the bounded
# ``validation_run`` lane (it executes only the card's declared command, with
# pytest cache/bytecode/basetemp in the private runtime temp).  A build worker
# holds it through CLAUDE_WRITE_TOOLS; a read-only card that declares
# validation is the one read-only seat that may hold it too.  It is not a write.
CLAUDE_VALIDATION_TOOLS: tuple[str, ...] = (f"{_WORKER}validation_run",)


def read_only_card_declares_validation(card: Mapping[str, Any] | None) -> bool:
    """True only for a ``read_only`` card whose declared validation is non-empty.

    The one predicate for the read-only validation grant: both the Claude tool
    list and the rendered worker policy ask it, so the prompt and the tool
    list can never disagree.  A missing, malformed or blank-only validation is
    False (fail closed: no grant, the unchanged read-only seat).
    """

    if not isinstance(card, Mapping) or card.get("read_only") is not True:
        return False
    validation = card.get("validation")
    if isinstance(validation, str):
        validation = [validation]
    if not isinstance(validation, (list, tuple)):
        return False
    return any(isinstance(item, str) and item.strip() for item in validation)

# Tools that change something. A read-only reviewer must not be handed one:
# its card says read_only with an empty allowed_writes and repository_write
# forbidden, and the sandbox enforces that -- so offering Write, Edit and
# semantic_edit_apply could only ever produce a denial. Measured on reviewer
# request 5415654189de: seven write tools offered, zero used, and the
# candidate-review turn budget spent partly on being refused.
#
# ``Edit`` is deliberately ABSENT here and denied at launch (see
# ``CLAUDE_WORKER_RAW_EDITOR_DENIES``).  Modifying an existing file is exactly
# what ``semantic_edit_prepare``/``_apply`` replaces, so granting the raw
# spelling beside them left the only repository rule whose alternative was
# still on the tool list -- and it is the only one that did not take (pooled
# path coverage 9.1% over 2,648 gate-verified attempts).  ``Write`` STAYS:
# two of the three policy exceptions -- a new file, and a change spanning most
# of a file -- have no semantic-edit form at all, so denying it would delete
# the exception rather than the shortcut.
CLAUDE_WRITE_TOOLS: tuple[str, ...] = (
    "Write",
    *CLAUDE_VALIDATION_TOOLS,
    f"{_WORKER}semantic_edit_prepare",
    f"{_WORKER}semantic_edit_apply",
    f"{_WORKER}semantic_edit_exception_declare",
    # NF-2026-02972: contained delete inside allowed_writes; a writer-only tool.
    f"{_WORKER}delete_file",
    f"{_WORKER}session_write_intent",
    f"{_WORKER}ai_memory_write_intent",
    f"{_WORKER}kb_write_intent",
)

# NF-2026-03048: "this card cannot be completed" is a report, not a repository
# write.  It records one authenticated row in the worker receipt ledger and
# touches no file, so EVERY worker role holds it -- a read-only worker that
# cannot read its input must be able to say so (measured 2026-12-23: 16
# read-only verification cards ended review_ready with an empty answer because
# the tool was denied).  It is deliberately not in CLAUDE_WRITE_TOOLS: that
# tuple is exactly what a read-only role must not hold.
CLAUDE_BLOCKER_TOOLS: tuple[str, ...] = (f"{_WORKER}blocker_report",)

# The reviewer's own submission channel. A build worker has nothing to submit
# through it, and holding it invites a worker to file a review of itself.
CLAUDE_REVIEW_TOOLS: tuple[str, ...] = (
    f"{_WORKER}quality_review_packet_read",
    f"{_WORKER}quality_review_submit",
)

# Native search for the read-only reviewer only.  The same reasoning that
# stripped the write tools above applies to a deny the sandbox makes
# pointless: the reviewer sandbox is Landlock read-only with an empty
# allowed_writes, so ``Grep`` and ``Glob`` cannot change anything, and denying
# them protected nothing.  Measured over 242 claude_cli reviewer runs
# (2026-09-08 reviewer audit): 1,080 Bash permission denials -- 25% of every
# reviewer Bash call, in 181/242 runs (804 grep, 96 find, 52 rg) -- each a
# wasted turn with zero information, followed by python3 -c file readers,
# Agent subagents (110 in 60 runs), sandbox probes and whole-file Reads as
# substitutes, ~285K input tokens per run.  Build workers keep the full deny:
# Source Graph is their discovery path and the repository policy holds them to
# it.  The raw shell forms stay denied for reviewers too -- the bounded native
# tools are the substitute, not an unbounded shell scan.
CLAUDE_REVIEWER_SEARCH_TOOLS: tuple[str, ...] = CLAUDE_RAW_DISCOVERY_TOOL_DENIES

# Host tools a reviewer must not hold.  ``ReportFindings`` is the host's own
# code-review channel: 73/242 claude reviewer runs (30%) filed findings
# through it (90 calls, 13 InputValidationErrors), 66 typed the same findings
# twice, and 9 runs filed ONLY there -- where ingest never looked -- losing
# the whole 1.5M-token review.  ``ScheduleWakeup`` (15 calls) schedules a
# turn no supervisor will ever answer.  The one authoritative channel is the
# final JSON report the supervisor ingests and submits.
CLAUDE_REVIEWER_HOST_TOOL_DENIES: tuple[str, ...] = ("ReportFindings", "ScheduleWakeup")

# Validation commands a BUILD worker must route through
# ``aiworkhub_worker_validation_run`` rather than raw Bash.  Measured over 659
# parseable worker runs on 2026-09-08: validation was 42.7% of every
# tool-result byte on 16.1% of calls; 170 single Codex calls carried more than
# 100 KB each (74.9 MB) and one pytest call returned 988,306 bytes; 550
# IDENTICAL commands were re-run inside one run (14.7 MB) across 210 of 478
# runs; and only 39-49% of the commands typed were the card's declared command.
# The MCP tool resolves the declared command itself, memoises on the current
# candidate bytes and returns a bounded record, so the raw spellings are denied
# the same way raw discovery is.
#
# Scope, stated exactly: these are Claude Bash PREFIX rules, so they deny the
# bare console-script spellings (``pytest ...``, ``ruff ...``, ``mypy ...``)
# that the audit found among 109 distinct first tokens.  They cannot deny a
# ``<python> -m pytest`` spelling -- no prefix rule can -- which is why the
# worker runtime policy states the rule in words as well.  A read-only reviewer
# is unaffected: it holds no card validation to route.
WORKER_VALIDATION_DENIED_COMMANDS: tuple[str, ...] = ("pytest", "ruff", "mypy")
CLAUDE_WORKER_VALIDATION_SHELL_DENIES: tuple[str, ...] = tuple(
    f"Bash({command} *)" for command in WORKER_VALIDATION_DENIED_COMMANDS
)

# The raw file EDITOR a build worker must not hold.  Measured 2026-09-08 over
# 2,648 gate-verified attempts that changed at least one file: 1,500 made ZERO
# semantic-edit applies and pooled path coverage was 9.1% (codex_cli 13.1%,
# claude_cli 12.6%, deepseek_copilot_cli 0.6%) -- while every one of those
# adapters was granted ``semantic_edit_prepare`` and ``_apply``, so missing
# tools explain none of it.  That whole window PREDATES the mandate (the policy
# section landed 2026-09-08 19:14Z; the last measured attempt ran 14:52Z, under
# a prompt that said "prefer"), so 9.1% is a baseline, not disobedience.  What
# separates this rule from the two that DID take is the shape of the fix:
# search compliance was won by DELETING Grep/Glob and validation compliance by
# denying the raw pytest/ruff/mypy spellings, whereas editing was asked for in
# prose with ``Edit`` left on the tool list beside the semantic pair.
#
# Scope, stated exactly, because a deny that overclaims is worse than none.
# The per-tool numbers below are from 215 retained claude_cli worker runs
# (2026-09-02 .. 2026-09-08); they are a floor for that slice, not a census.
#
# * ``Edit`` -- 547 calls, and 523 of them (95.6%) hit a file for which
#   ``semantic_edit_prepare`` was NEVER called anywhere in that run.  Edit is
#   not a fallback after a failed prepare, it is the FIRST choice, so this is
#   the leak.  It also only ever modifies a file that already exists, which is
#   exactly what prepare/apply performs with a hash precondition -- a total
#   substitute.  Denying it removes the shortcut precisely where the
#   replacement is complete.
# * ``Write`` is deliberately NOT denied -- 79 calls over 60 distinct targets,
#   of which 49 (82%) were authoring a NEW file and only 11 overwrote existing
#   content.  Of those 11, eight were rework attempts re-authoring a file the
#   card itself creates; just two were true whole-file rewrites of a canonical
#   pre-existing file.  Write is the new-file channel, and new files are one of
#   the mandate's own exceptions, so denying it would delete the exception
#   rather than the shortcut.
# * Write-over-an-existing-file therefore stays OPEN, measured at 2 of 60
#   targets.  It is not closed, it is RECORDED:
#   ``process_launcher._semantic_edit_coverage`` reports a changed path with no
#   apply receipt and no declaration as ``undeclared_raw_only``, and
#   ``aiworkhub_worker_semantic_edit_exception_declare`` is how a worker moves
#   such a path from undeclared to declared.  Nothing here gates on either.
# * ``Bash`` is NOT a third hole today: across 2,445 Bash calls in that slice
#   there were zero ``sed -i``, zero redirections into the worktree and zero
#   ``mv``/``cp`` into it.  So the earlier hypothesis that denying ``Write``
#   would simply relocate whole-file writes into the shell is NOT supported by
#   the data, and is not the reason for keeping it -- the reason is the new-file
#   exception above.  What the data does show is that ``Write`` sits one step
#   from becoming the substitute once ``Edit`` is gone, which is why the
#   residual is re-measured after this change rather than declared closed.
#   Constraining ``Write`` to absent-or-empty targets cannot be expressed in a
#   tool-name deny list and needs its own mechanism; it is deliberately not
#   attempted here.
#
# The extra spellings cost nothing: an unknown tool NAME in a deny list is
# inert, unlike an unknown CLI FLAG, which is accepted and silently ignored.
# ``MultiEdit`` was never observed in the retained slice (0 calls); it and
# ``NotebookEdit`` are listed because they are the same operation under other
# names, not because they were seen.
CLAUDE_WORKER_RAW_EDITOR_DENIES: tuple[str, ...] = (
    "Edit",
    "MultiEdit",
    "NotebookEdit",
)

# The owner's host-side manager seat (build_manager_command) holds the
# repository's AIWorkHub manager MCP server, registered as "AIWorkHub" in the
# project .mcp.json; a server-name entry allows every tool on that server.
# It keeps Read and Bash (reviews run the card's gates) and stays denied raw
# discovery and the raw file editor, like a build worker.
CLAUDE_MANAGER_ALLOWED_TOOLS: tuple[str, ...] = ("Read", "Bash", "mcp__AIWorkHub")
CLAUDE_MANAGER_DISALLOWED_TOOLS: tuple[str, ...] = (
    *CLAUDE_RAW_DISCOVERY_DENIES,
    *CLAUDE_WORKER_RAW_EDITOR_DENIES,
)

# Shell selector for the claude_cli worker tool lists (NF-2026-01043).  Git
# Bash/msys cannot start inside the Windows agent-lane AppContainer (bash.exe
# 0xC0000142; the CLI's Bash tool exits 66), while Windows PowerShell and pwsh
# run native commands there, so a contained Windows worker is handed Claude's
# ``PowerShell`` tool in place of ``Bash``.  ``Bash`` stays the default so every
# existing caller -- ``provider_tool_guards`` included -- gets today's lists
# byte-for-byte.
CLAUDE_SHELL_BASH = "Bash"
CLAUDE_SHELL_POWERSHELL = "PowerShell"
CLAUDE_SHELLS: tuple[str, ...] = (CLAUDE_SHELL_BASH, CLAUDE_SHELL_POWERSHELL)

# PowerShell-native raw discovery, denied in PowerShell mode beside the
# ``PowerShell(...)`` mirrors of every ``Bash(...)`` prefix deny.  Scope,
# stated exactly as for the Bash rules: these are PREFIX rules, so they catch
# the common recursive-listing and text-search spellings and cannot catch
# every one -- ``Get-ChildItem -Path . -Recurse``, ``gci -r`` or a pipeline
# through ``Where-Object`` pass.  The worker runtime policy states the rule in
# words for exactly that reason.
CLAUDE_POWERSHELL_RAW_DISCOVERY_PREFIXES: tuple[str, ...] = (
    "Get-ChildItem -Recurse",
    "gci -Recurse",
    "dir -Recurse",
    "ls -Recurse",
    "Select-String",
    "sls",
)
CLAUDE_POWERSHELL_RAW_DISCOVERY_DENIES: tuple[str, ...] = tuple(
    f"PowerShell({prefix} *)" for prefix in CLAUDE_POWERSHELL_RAW_DISCOVERY_PREFIXES
)


def _check_claude_shell(shell: str) -> None:
    if shell not in CLAUDE_SHELLS:
        raise ValueError(f"unsupported claude shell: {shell!r}")


def claude_allowed_tools(
    *,
    read_only: bool,
    shell: str = CLAUDE_SHELL_BASH,
    read_only_validation: bool = False,
) -> tuple[str, ...]:
    """Tools this role can actually use -- never the union of every role.

    Every worker used to receive one flat list: a strictly read-only reviewer
    got Write, Edit and semantic_edit_apply, and a build worker got the
    reviewer's submit channel. Each tool's schema is prompt text the model
    pays for on every turn, and a tool the sandbox will refuse is worse than
    absent -- it is an invitation to spend a turn discovering that.

    ``shell=CLAUDE_SHELL_POWERSHELL`` holds ``PowerShell`` in place of
    ``Bash``; the rest of the role's list is unchanged.

    ``read_only_validation`` (NF-2026-01203) is the one grant a read-only seat
    can receive: the card's OWN declared validation through ``validation_run``
    (``CLAUDE_VALIDATION_TOOLS``).  It adds no write, edit, delete or shell
    tool, and a reviewer plan never sets it.
    """

    _check_claude_shell(shell)
    if read_only:
        tools = (
            *CLAUDE_READ_TOOLS,
            *CLAUDE_REVIEWER_SEARCH_TOOLS,
            *CLAUDE_REVIEW_TOOLS,
            *CLAUDE_BLOCKER_TOOLS,
            *(CLAUDE_VALIDATION_TOOLS if read_only_validation else ()),
        )
    else:
        tools = (*CLAUDE_READ_TOOLS, *CLAUDE_WRITE_TOOLS, *CLAUDE_BLOCKER_TOOLS)
    if shell == CLAUDE_SHELL_BASH:
        return tools
    return tuple(shell if tool == CLAUDE_SHELL_BASH else tool for tool in tools)


def claude_builtin_tools(
    *,
    read_only: bool,
    shell: str = CLAUDE_SHELL_BASH,
    read_only_validation: bool = False,
) -> tuple[str, ...]:
    """Built-in tool names for ``claude --tools``: the role's list, MCP names removed.

    ``--allowedTools`` is a permission allowlist only; every built-in tool stays
    in the model's prompt. ``--tools`` sets availability. The worker's AIWorkHub
    MCP tools are deferred and reached through ``ToolSearch``, so that loader is
    the one built-in added back. Order follows ``claude_allowed_tools``.
    """
    names = [
        tool
        for tool in claude_allowed_tools(
            read_only=read_only, shell=shell, read_only_validation=read_only_validation
        )
        if not tool.startswith("mcp__")
    ]
    names.append("ToolSearch")
    return tuple(names)


def claude_disallowed_tools(
    *,
    read_only: bool,
    shell: str = CLAUDE_SHELL_BASH,
    read_only_validation: bool = False,
) -> tuple[str, ...]:
    """The ``--disallowedTools`` list for this role.

    A build worker is denied raw discovery in every form (native ``Grep``/
    ``Glob`` and the shell commands), the raw validation spellings it must
    route through ``aiworkhub_worker_validation_run``, and the raw file EDITOR
    it must route through ``semantic_edit_prepare``/``_apply`` (see
    ``CLAUDE_WORKER_RAW_EDITOR_DENIES``, which records exactly what that deny
    does and does not close).  A read-only reviewer keeps the discovery shell
    denies, is granted the native search tools instead (see
    ``CLAUDE_REVIEWER_SEARCH_TOOLS``), and is additionally denied the host
    tools that would file its report where the supervisor never reads; it
    holds no card validation to route and no tree it may write, so neither the
    validation nor the editor denies apply to it.

    ``shell=CLAUDE_SHELL_POWERSHELL`` keeps that list and adds ``Bash`` itself,
    a ``PowerShell(...)`` mirror of every ``Bash(...)`` prefix deny, and
    ``CLAUDE_POWERSHELL_RAW_DISCOVERY_DENIES``.
    """

    _check_claude_shell(shell)
    if read_only:
        denies = (*CLAUDE_RAW_DISCOVERY_SHELL_DENIES, *CLAUDE_REVIEWER_HOST_TOOL_DENIES)
        if read_only_validation:
            # NF-2026-01203: it holds the card's own validation_run, so the raw
            # spellings are denied exactly as for a build worker.
            denies = (*denies, *CLAUDE_WORKER_VALIDATION_SHELL_DENIES)
    else:
        denies = (
            *CLAUDE_RAW_DISCOVERY_DENIES,
            *CLAUDE_WORKER_VALIDATION_SHELL_DENIES,
            *CLAUDE_WORKER_RAW_EDITOR_DENIES,
        )
    if shell == CLAUDE_SHELL_BASH:
        return denies
    bash_prefix = f"{CLAUDE_SHELL_BASH}("
    mirrors = tuple(
        f"{CLAUDE_SHELL_POWERSHELL}({deny[len(bash_prefix):]}"
        for deny in denies
        if deny.startswith(bash_prefix)
    )
    return (
        *denies,
        CLAUDE_SHELL_BASH,
        *mirrors,
        *CLAUDE_POWERSHELL_RAW_DISCOVERY_DENIES,
    )


# NF-2026-02669: the tool-guard hook a tree's ``.claude/settings.json`` runs, and
# the module it must be a byte copy of.  The guard judges built-in ``Grep`` and
# ``Glob`` by the place they search (R1/R2): indexed source is denied with the
# Source Graph hint, while a gitignored, unindexed or out-of-repository target
# -- the bounded fallback the policy allows -- stays searchable.  The name deny
# ``Grep``/``Glob`` is path-blind, so where a tree verifiably routes them through
# the hook the build-worker launch drops it; anywhere else it stays (fail closed).
CLAUDE_TOOL_GUARD_HOOK_REL = Path(".claude/hooks/aiworkhub_tool_guard.py")
CLAUDE_TOOL_GUARD_SOURCE = Path(__file__).with_name("tool_guard_hook.py")
_CLAUDE_SETTINGS_PARTS = (".claude", "settings.json")


def claude_tool_guard_installed(root: Path | str) -> bool:
    """True only when ``root`` holds a byte-identical copy of the tool-guard hook.

    A missing, stale or unreadable copy -- or an unreadable source -- is False.
    """

    try:
        installed = (Path(root) / CLAUDE_TOOL_GUARD_HOOK_REL).read_bytes()
        return installed == CLAUDE_TOOL_GUARD_SOURCE.read_bytes()
    except OSError:
        return False


def claude_tool_guard_routes_search(root: Path | str) -> bool:
    """True only when ``root`` verifiably sends built-in Grep and Glob through the guard.

    Both halves must hold: the hook script is this module's byte copy, and the
    tree's settings carry a ``PreToolUse`` row whose matcher is exactly the
    installer's build matcher (it names ``Grep`` and ``Glob``) and whose hook
    command is exactly the managed guard command, not merely a command that
    mentions the script's name.  Anything unreadable, malformed
    or absent is False, so the caller keeps the path-blind name deny.
    """

    if not claude_tool_guard_installed(root):
        return False
    try:
        payload = json.loads(Path(root).joinpath(*_CLAUDE_SETTINGS_PARTS).read_text(encoding="utf-8"))
        rows = payload["hooks"]["PreToolUse"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if not isinstance(rows, list):
        return False
    # The installer owns the managed vocabulary; ``provider_tool_guards``
    # imports this module, so the owner is imported here, at call time.
    from . import provider_tool_guards

    matcher_required = provider_tool_guards.CLAUDE_TOOL_GUARD_MATCHER
    command_required = provider_tool_guards.CLAUDE_TOOL_GUARD_COMMAND
    for row in rows:
        matcher = row.get("matcher") if isinstance(row, dict) else None
        hooks = row.get("hooks") if isinstance(row, dict) else None
        if (
            matcher == matcher_required
            and isinstance(hooks, list)
            and any(isinstance(item, dict) and item.get("command") == command_required for item in hooks)
        ):
            return True
    return False


OPENCODE_WORKER_MCP_TOOLS: tuple[str, ...] = (
    "aiworkhub_worker_source_graph_query",
    "aiworkhub_worker_session_current_state",
    "aiworkhub_worker_ai_memory_search",
    "aiworkhub_worker_ai_memory_get",
    "aiworkhub_worker_ai_memory_related",
    "aiworkhub_worker_kb_search",
    "aiworkhub_worker_kb_get",
    "aiworkhub_worker_kb_related",
    "aiworkhub_worker_validation_output_page",
    "aiworkhub_worker_exit_preflight",
    "aiworkhub_worker_validation_run",
    "aiworkhub_worker_semantic_edit_prepare",
    "aiworkhub_worker_semantic_edit_apply",
    "aiworkhub_worker_semantic_edit_exception_declare",
    "aiworkhub_worker_delete_file",
    "aiworkhub_worker_blocker_report",
    "aiworkhub_worker_session_write_intent",
    "aiworkhub_worker_ai_memory_write_intent",
    "aiworkhub_worker_kb_write_intent",
    # A reviewer on this family reads the sealed packet and submits findings
    # through these two tools and nothing else.  While they were absent, the
    # ``"*": deny`` default made every OpenCode-routed quality review
    # impossible to complete: the reviewer launched, found no packet tool, and
    # died with ``review_protocol:no_report_in_final`` after burning its
    # prompt.  Both are bound server-side to the reviewer's own card, so a code
    # worker that reaches for them is refused there, not here.
    "aiworkhub_worker_quality_review_packet_read",
    "aiworkhub_worker_quality_review_submit",
    # RM-2026-00047: every worker reply may carry manager corrections; the
    # worker acknowledges them through this tool, so it must be reachable.
    "aiworkhub_worker_steering_ack",
)
OPENCODE_DENIED_BUILTIN_TOOLS: tuple[str, ...] = (
    "read",
    "edit",
    "write",
    "patch",
    "multiedit",
    "bash",
    "task",
    "todowrite",
    "todoread",
    "skill",
    "lsp",
    "websearch",
    "glob",
    "grep",
    "list",
    "webfetch",
    "question",
    "external_directory",
    "doom_loop",
)


def opencode_mcp_tool_name(mcp_tool: str) -> str:
    return f"{OPENCODE_WORKER_MCP_SERVER}_{mcp_tool}"


# NF-2026-00993/00994: OpenCode exposes an MCP tool as ``<server>_<tool>``
# (server key ``awh``), so a worker instruction naming the bare tool names
# something the model cannot find.  This is the ONE adapter tool-name mapping:
# derived from ``OPENCODE_WORKER_MCP_SERVER`` -- the key the config builder
# writes -- and applied to rendered instruction text.  Every other adapter keeps
# the names it was already given.
#
# The ``worker_mcp_tools_unavailable`` reason vocabulary is owned by
# ``terminal_failure_classification`` and imported lazily inside the rule
# below, never at module level: ``worker_ai_tools_mcp`` imports this module, and
# the vendored worker MCP runtime ships a closed file set that does not (and
# must not need to) include the classifier and its validation_runner closure.
_BARE_AIWORKHUB_TOOL_NAME = re.compile(r"(?<![A-Za-z0-9_])aiworkhub_[A-Za-z0-9_]+")


def adapter_exposed_worker_tool_names(adapter_id: str | None) -> frozenset[str] | None:
    """The worker MCP tool names ``adapter_id`` exposes, or None when unmapped."""
    if adapter_id == OPENCODE_CLI_ADAPTER:
        return frozenset(opencode_mcp_tool_name(tool) for tool in OPENCODE_WORKER_MCP_TOOLS)
    return None


def adapter_worker_tool_name(adapter_id: str | None, mcp_tool: str) -> str:
    """``mcp_tool`` spelled as ``adapter_id`` exposes it to the model."""
    if adapter_id == OPENCODE_CLI_ADAPTER and mcp_tool in OPENCODE_WORKER_MCP_TOOLS:
        return opencode_mcp_tool_name(mcp_tool)
    return mcp_tool


def render_adapter_tool_names(adapter_id: str | None, text: str) -> str:
    """Rewrite every bare worker MCP tool name in ``text`` for ``adapter_id``.

    Identity for any adapter without a mapping, so Claude and the other
    transports keep byte-identical instructions.  A bare name the adapter does
    not expose is left as written (the prompt contract test catches that drift).
    """
    if adapter_exposed_worker_tool_names(adapter_id) is None or not text:
        return text
    return _BARE_AIWORKHUB_TOOL_NAME.sub(
        lambda match: adapter_worker_tool_name(adapter_id, match.group(0)), text
    )


def render_adapter_worker_runtime_policy(
    adapter_id: str | None, *, card: dict[str, Any] | None = None
) -> str:
    """The stable worker runtime policy with tool names as ``adapter_id`` exposes them.

    NF-2026-00993/00994: the one composition of
    ``agent_tool_instructions.render_worker_runtime_policy`` with
    :func:`render_adapter_tool_names` (OpenCode: ``awh_<tool>``; identity for
    Claude and every other adapter).
    """
    from . import agent_tool_instructions

    return render_adapter_tool_names(
        adapter_id, agent_tool_instructions.render_worker_runtime_policy(adapter_id, card=card)
    )


def opencode_worker_mcp_tools_unavailable(
    metadata: Mapping[str, Any], request_id: str, terminal_state: str
) -> str:
    """NF-2026-00993: the infra reason for an OpenCode turn that had no worker tools.

    An OpenCode worker's built-in tools are all denied, so the ``awh`` worker
    MCP server is its only way to read, search or write.  A cleanly ``exited``
    OpenCode turn whose authenticated audit ledger holds zero worker-side MCP
    calls (a launch-time prefetch row is the coordinator's, not the worker's)
    therefore ran with an empty tool list: it is ``launch_failed`` with this
    reason, never a review_ready or no-work model turn.  Absent or unverifiable
    ledger evidence is not a pass (fail closed).  A ``worker_failed`` turn (the
    provider itself exited non-zero) is already a failure with its own,
    stronger provider evidence and keeps that verdict.  Returns "" when the
    rule does not apply or the worker demonstrably reached its tools.
    """
    if str(metadata.get("adapter_id") or "") != OPENCODE_CLI_ADAPTER:
        return ""
    if terminal_state != "exited":
        return ""
    if metadata.get("execution_mode") == "validation_only_replay":
        return ""
    from . import terminal_failure_classification as tfc

    tools_unavailable = tfc.WORKER_MCP_TOOLS_UNAVAILABLE
    worker_mcp = metadata.get("worker_mcp")
    worker_mcp = worker_mcp if isinstance(worker_mcp, Mapping) else {}
    ledger_path = worker_mcp.get("audit_ledger_path")
    key_path = worker_mcp.get("audit_hmac_key_path")
    if not ledger_path or not key_path:
        return f"{tools_unavailable}:{tfc.WORKER_MCP_RUNTIME_NOT_PROVISIONED}"
    from . import worker_ai_tools_mcp

    unverifiable = f"{tools_unavailable}:{tfc.AUDIT_LEDGER_UNVERIFIABLE}"
    try:
        verification = worker_ai_tools_mcp.verify_audit_ledger(
            Path(str(ledger_path)),
            Path(str(key_path)),
            task_id=str(metadata.get("task_id") or ""),
            runner=str(metadata.get("runner") or ""),
            topic=str(metadata.get("topic") or ""),
            request_id=request_id,
        )
    except Exception:  # noqa: BLE001 - a malformed ledger row must fail closed too
        # The finalizer must never raise out of this rule; an unreadable
        # ledger proves nothing, so it fails closed.  Any exception type
        # (e.g. TypeError/KeyError from a malformed row) is caught.
        return unverifiable
    # Only a VERIFIED ledger may prove the worker reached its tools: entry
    # counts from a ledger whose HMAC chain did not verify are not evidence.
    if not isinstance(verification, Mapping) or verification.get("ok") is not True:
        return unverifiable
    provenance = verification.get("provenance_counts")
    try:
        prefetch = int(provenance.get("prefetch") or 0) if isinstance(provenance, Mapping) else 0
        worker_calls = int(verification.get("entries_verified") or 0) - prefetch
    except (TypeError, ValueError):
        return unverifiable
    if worker_calls > 0:
        return ""
    return f"{tools_unavailable}:{tfc.WORKER_MCP_CALLS_FIELD}={max(worker_calls, 0)}"


def opencode_worker_mcp_tools_gate(
    metadata: Mapping[str, Any],
    request_id: str,
    terminal_state: str,
    error: Any,
    reason: Any,
    provider_sealed_failure: Any,
) -> tuple[str, Any, Any]:
    """Finalizer gate: ``(terminal_state, error, reason)`` after the NF-2026-00993 rule.

    A provider-sealed failure keeps its own verdict.  Otherwise an OpenCode
    turn that never reached its worker MCP tools becomes ``launch_failed`` with
    the typed ``worker_mcp_tools_unavailable`` infra reason, never a model turn
    to review or to blame for producing no work.  Every other turn is returned
    unchanged.
    """
    # Truthy, not ``is not None``: the caller passes
    # ``provider_launch_failure or provider_route_failure``, so an empty mapping
    # is "no sealed failure" and must not bypass this rule.
    if provider_sealed_failure:
        return terminal_state, error, reason
    tools_unavailable = opencode_worker_mcp_tools_unavailable(metadata, request_id, terminal_state)
    if not tools_unavailable:
        return terminal_state, error, reason
    from . import terminal_failure_classification

    recognised = terminal_failure_classification.recognised_reason(tools_unavailable)
    return "launch_failed", tools_unavailable, recognised


def opencode_worker_permission_contract() -> dict[str, str]:
    permission: dict[str, str] = {"*": OPENCODE_PERMISSION_DENY}
    for tool in OPENCODE_DENIED_BUILTIN_TOOLS:
        permission[tool] = OPENCODE_PERMISSION_DENY
    for mcp_tool in OPENCODE_WORKER_MCP_TOOLS:
        permission[opencode_mcp_tool_name(mcp_tool)] = OPENCODE_PERMISSION_ALLOW
    return permission


def _opencode_permission_pattern_matches(pattern: str, name: str) -> bool:
    escaped = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    return re.fullmatch(escaped, name) is not None


def opencode_permission_action(tool_name: str) -> str:
    action = OPENCODE_PERMISSION_DENY
    for pattern, value in opencode_worker_permission_contract().items():
        if _opencode_permission_pattern_matches(pattern, tool_name):
            action = value
    return action


def opencode_tool_is_allowed(tool_name: str) -> bool:
    return opencode_permission_action(tool_name) == OPENCODE_PERMISSION_ALLOW


OPENCODE_CONFIG_SCHEMA_URL = "https://opencode.ai/config.json"
# The only keys the ``awh`` server's ``environment`` may carry: exactly the
# request binding ``worker_ai_tools_mcp.generate_worker_mcp_runtime`` emits.
# A provider credential or any other inherited variable is refused.
OPENCODE_WORKER_MCP_ENVIRONMENT_KEYS: frozenset[str] = frozenset(
    {
        "AIWORKHUB_WORKER_MCP_TASK_ID",
        "AIWORKHUB_WORKER_MCP_RUNNER",
        "AIWORKHUB_WORKER_MCP_TOPIC",
        "AIWORKHUB_WORKER_MCP_REQUEST_ID",
        "AIWORKHUB_WORKER_MCP_REPO",
        "AIWORKHUB_WORKER_MCP_AUTHORITY_REPO",
        "AIWORKHUB_WORKER_MCP_SOURCE_GRAPH_TARGETS",
        "AIWORKHUB_WORKER_MCP_ALLOWED_WRITES",
        "AIWORKHUB_WORKER_MCP_SESSION_TOPIC",
        "AIWORKHUB_WORKER_MCP_AUDIT_LEDGER_PATH",
        "AIWORKHUB_WORKER_MCP_AUDIT_HMAC_KEY_PATH",
        "AIWORKHUB_WORKER_MCP_QUALITY_REVIEW_PACKET_PATH",
        "AIWORKHUB_WORKER_MCP_CONTRACT_PACKET_PATH",
        "AIWORKHUB_REWORK_OVERLAY_PATH",
        "AIWORKHUB_WORKER_MCP_PROVIDER_CALL_ID",
        "AIWORKHUB_WORKER_MCP_PROVENANCE",
        "PYTHONPATH",
    }
)


class OpenCodeWorkerConfigError(ValueError):
    """A request-local OpenCode worker config that must refuse the launch.

    ``cause`` is the stable typed reason; the message starts with
    ``opencode_worker_mcp_config_<cause>`` so a receipt names an infrastructure
    fault, never a model-quality failure.
    """

    def __init__(self, cause: str, detail: str = "") -> None:
        self.cause = cause
        message = f"opencode_worker_mcp_config_{cause}"
        super().__init__(f"{message}:{detail}" if detail else message)


def _opencode_command_argv(mcp_command: Sequence[str]) -> list[str]:
    if isinstance(mcp_command, (str, bytes)) or not isinstance(mcp_command, Sequence):
        raise ValueError("opencode_mcp_command_must_be_argv")
    command: list[str] = []
    for token in mcp_command:
        if not isinstance(token, str) or not token or "\x00" in token:
            raise ValueError("opencode_mcp_command_token_invalid")
        command.append(token)
    if not command:
        raise ValueError("opencode_mcp_command_empty")
    return command


def _opencode_mcp_environment(environment: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(environment, Mapping) or not environment:
        raise ValueError("opencode_mcp_environment_invalid")
    checked: dict[str, str] = {}
    for key, value in environment.items():
        if (
            key not in OPENCODE_WORKER_MCP_ENVIRONMENT_KEYS
            or not isinstance(value, str)
            or "\x00" in value
        ):
            raise ValueError("opencode_mcp_environment_invalid")
        checked[key] = value
    return checked


# The OpenCode config contract is ONE implementation with two roles. A worker
# seat and a manager seat differ in exactly two things: which environment
# binding the ``awh`` server may carry, and which permission contract the
# config must equal. Everything else -- the schema URL, the single server
# alias, the argv check, the 64-character name bound, the byte bound and every
# refusal cause -- has one definition below, so the two public surfaces cannot
# drift. Each public name delegates; none of them restates the contract.
OPENCODE_WORKER_ROLE = "worker"
OPENCODE_MANAGER_ROLE = "manager"


def _opencode_role_contract(
    role: str,
) -> tuple[Callable[[Mapping[str, str]], dict[str, str]], Callable[[], dict[str, str]]]:
    """The (environment checker, permission contract) pair one role declares."""
    if role == OPENCODE_MANAGER_ROLE:
        return _manager_seat_mcp_environment, opencode_manager_permission_contract
    return _opencode_mcp_environment, opencode_worker_permission_contract


# Schema source: the OpenCode config JSON schema at OPENCODE_CONFIG_SCHEMA_URL
# (https://opencode.ai/config.json, the ``$schema`` every config written here
# carries).  Its current MCP block is ``mcp.servers.<name>`` holding a local
# server ``{type: "local", command: [argv], environment?, codemode}``; the
# older ``mcp.<name>`` shape is the v1 form OpenCode's ConfigMigrateV1.migrateMcp
# rewrites (dropping ``codemode``), so it is refused, not emitted.  The server
# key is OPENCODE_WORKER_MCP_SERVER, which is also the ``<server>_`` prefix
# ``render_adapter_tool_names`` gives every worker tool name (NF-2026-00993).
# tests/test_opencode_worker_tools_nf00993.py pins this shape.
def _build_opencode_mcp_config(
    mcp_command: Sequence[str], *, environment: Mapping[str, str] | None, role: str
) -> dict[str, Any]:
    check_environment, permission_contract = _opencode_role_contract(role)
    server: dict[str, Any] = {
        "type": "local",
        "command": _opencode_command_argv(mcp_command),
        "codemode": False,
    }
    if environment is not None:
        server["environment"] = check_environment(environment)
    return {
        "$schema": OPENCODE_CONFIG_SCHEMA_URL,
        "permission": permission_contract(),
        "mcp": {"servers": {OPENCODE_WORKER_MCP_SERVER: server}},
    }


def _validate_opencode_config(config: Any, *, role: str) -> Any:
    check_environment, permission_contract = _opencode_role_contract(role)
    if (
        not isinstance(config, dict)
        or set(config) - {"provider"} != {"$schema", "permission", "mcp"}
        or config["$schema"] != OPENCODE_CONFIG_SCHEMA_URL
    ):
        raise OpenCodeWorkerConfigError("malformed", "top_level")
    alias = OPENCODE_WORKER_MCP_SERVER
    if len(alias) > OPENCODE_NAME_MAX_CHARS:
        raise OpenCodeWorkerConfigError("alias_too_long", str(len(alias)))
    mcp = config["mcp"]
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    server = servers.get(alias) if isinstance(servers, dict) else None
    if (
        not isinstance(mcp, dict)
        or list(mcp) != ["servers"]
        or not isinstance(server, dict)
        or list(servers) != [alias]
    ):
        raise OpenCodeWorkerConfigError("malformed", "mcp_servers")
    if (
        not {"type", "command", "codemode"}
        <= set(server)
        <= {"type", "command", "codemode", "environment"}
        or server["type"] != "local"
        or server["codemode"] is not False
    ):
        raise OpenCodeWorkerConfigError("malformed", "mcp_server")
    try:
        _opencode_command_argv(server["command"])
        if "environment" in server:
            check_environment(server["environment"])
    except ValueError as exc:
        raise OpenCodeWorkerConfigError("malformed", str(exc)) from exc
    permission = config["permission"]
    if not isinstance(permission, dict) or list(permission.items()) != list(
        permission_contract().items()
    ):
        raise OpenCodeWorkerConfigError("permission_contract_mismatch")
    for name, action in permission.items():
        if action == OPENCODE_PERMISSION_ALLOW and len(name) > OPENCODE_NAME_MAX_CHARS:
            raise OpenCodeWorkerConfigError("tool_name_too_long", name)
    return _check_opencode_manager_provider(config, role)


def _serialize_opencode_config(config: Any, *, role: str) -> str:
    _validate_opencode_config(config, role=role)
    text = json.dumps(config, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(text) > OPENCODE_WORKER_CONFIG_MAX_BYTES:
        raise OpenCodeWorkerConfigError(
            "oversized", f"{len(text)}>{OPENCODE_WORKER_CONFIG_MAX_BYTES}"
        )
    return text


def build_opencode_worker_mcp_config(
    mcp_command: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    provider: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Inert OpenCode config data: the ``awh`` server and the worker permissions.

    ``environment`` is the MCP server's own request binding inside the config,
    never the launcher's process environment.  ``provider`` is the bounded,
    single-provider/single-model custom-provider block ``opencode_auth``
    projects for an owner-configured model, or ``None`` for a built-in one.
    """
    config = _build_opencode_mcp_config(
        mcp_command, environment=environment, role=OPENCODE_WORKER_ROLE
    )
    if provider is not None:
        config["provider"] = dict(provider)
    return config


def validate_opencode_worker_config(config: Any) -> Any:
    """Refuse any OpenCode config that is not exactly the worker contract."""
    return _validate_opencode_config(config, role=OPENCODE_WORKER_ROLE)


def serialize_opencode_worker_config(config: Any) -> str:
    """The validated config as one bounded ASCII JSON line for the child env."""
    return _serialize_opencode_config(config, role=OPENCODE_WORKER_ROLE)


# ---------------------------------------------------------------------------
# Manager seat MCP surface (Manager Chat acting as manager).
#
# A manager seat drafts Task MCP cards and reads the control plane; it never
# launches workers, never finalizes review, and never edits the tree. The
# allowlist below is the ONLY manager/world boundary each new transport must
# enforce: every entry is an exact ``aiworkhub.server`` tool name, verified
# against the server surface. Deliberately excluded: agent launch/finalize
# (``aiworkhub_agent_launch_task``, ``aiworkhub_task_mark_done``,
# ``aiworkhub_task_reject_review``), semantic edit apply, all write-intent
# and learning/commit surfaces, and the loop's own start/send/rotate/close
# (a seat must never drive itself recursively).
MANAGER_SEAT_MCP_SERVER = "AIWorkHub"


def toml_basic_string(value: str) -> str:
    """One TOML basic string: the package's single owner for this quoting.

    Both codex ``config.toml`` writers quote with it -- the manager seat block
    below, and ``worker_ai_tools_mcp``'s worker block, which imports this name
    instead of restating the body (NF-2026-01022).
    """
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def toml_string_array(values: tuple[str, ...] | list[str]) -> str:
    """One TOML array of basic strings, shared by both codex writers."""
    return "[" + ", ".join(toml_basic_string(v) for v in values) + "]"


MANAGER_SEAT_MCP_TOOLS: tuple[str, ...] = (
    # Identity and orientation.
    "aiworkhub_manager_bootstrap",
    "aiworkhub_repo_current",
    # Code discovery (read-only).
    "aiworkhub_manager_source_graph_query",
    # Durable context reads.
    "aiworkhub_manager_session_current_state",
    "aiworkhub_manager_ai_memory_search",
    "aiworkhub_manager_ai_memory_get",
    "aiworkhub_manager_ai_memory_related",
    "aiworkhub_manager_kb_search",
    "aiworkhub_manager_kb_get",
    "aiworkhub_manager_kb_related",
    "aiworkhub_manager_context_graph_search",
    "aiworkhub_manager_context_graph_range",
    "aiworkhub_manager_context_graph_related",
    # Routing and planning reads.
    "aiworkhub_manager_workforce_catalog",
    "aiworkhub_manager_workforce_rank",
    "aiworkhub_manager_task_decomposition_preview",
    # Own-loop observation only (never start/send/rotate/close/ensure).
    "aiworkhub_manager_loop_status",
    "aiworkhub_manager_loop_events",
    # Mark an owner thread closed in the Context Graph (idempotent per session and topic).
    "aiworkhub_manager_topic_close",
    # Opening task cards (pending only; launch/finalize stay out).
    "aiworkhub_task_create",
    "aiworkhub_task_create_from_template",
    # Task-plane reads.
    "aiworkhub_task_plan_snapshot",
    "aiworkhub_task_health",
    "aiworkhub_task_review_queue",
    "aiworkhub_task_list",
    "aiworkhub_task_show",
    "aiworkhub_task_pending_for_runner",
    "aiworkhub_task_auto_pickup_dryrun",
    "aiworkhub_task_collision_guard",
    "aiworkhub_completion_inbox",
    "aiworkhub_task_cost_ledger",
    "aiworkhub_task_usage_report",
    # WorkHub Mail on the seat: inbox and peers for their read actions only;
    # server._hub_mail_local refuses every writing action from a Manager Chat seat.
    "aiworkhub_manager_hub_mail_inbox",
    "aiworkhub_manager_hub_mail_peers",
)

# Tools without which a seat cannot stand as manager at all: identity,
# discovery, and opening a card.
MANAGER_SEAT_REQUIRED_TOOLS: tuple[str, ...] = (
    "aiworkhub_manager_bootstrap",
    "aiworkhub_manager_source_graph_query",
    "aiworkhub_task_create",
    "aiworkhub_task_create_from_template",
)


def require_manager_seat_tool_contract(
    tool_names: tuple[str, ...] | list[str],
) -> tuple[str, ...]:
    """Fail closed when the manager seat contract is incomplete."""
    names = tuple(tool_names)
    missing = [n for n in MANAGER_SEAT_REQUIRED_TOOLS if n not in names]
    if missing:
        raise OpenCodeWorkerConfigError(
            "manager_seat_tool_contract_incomplete", ",".join(missing)
        )
    return names


def resolve_manager_seat_codex_tools() -> tuple[str, ...]:
    """The exact ``enabled_tools`` list for the seat's Codex config.toml."""
    return require_manager_seat_tool_contract(MANAGER_SEAT_MCP_TOOLS)
def _manager_seat_mcp_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Checked seat env: only the server binding keys, never worker bindings."""
    allowed = frozenset(
        {
            "AIWORKHUB_REPO",
            "AIWORKHUB_REPO_ROOT",
            "AIWORKHUB_ALLOW_WRITES",
            "AIWORKHUB_ALLOW_LAUNCH",
            "AIWORKHUB_MCP_STDIO_BACKEND",
            "AIWORKHUB_MCP_SURFACE",  # NF-2026-02352 pinned manager profile
            "AIWORKHUB_MANAGER_SEAT_BACKEND",
            "AIWORKHUB_MANAGER_SEAT_TOKEN",  # NF-2026-01383 seat identity
            "PYTHONPATH",
        }
    )
    if not isinstance(environment, Mapping) or not environment:
        raise ValueError("manager_seat_mcp_environment_invalid")
    checked: dict[str, str] = {}
    for key, value in environment.items():
        if key not in allowed or not isinstance(value, str) or "\x00" in value:
            raise ValueError("manager_seat_mcp_environment_invalid")
    checked = dict(environment)
    return checked


def build_manager_codex_config_toml(
    *,
    python_executable: str,
    launch_args: Sequence[str],
    environment: Mapping[str, str],
) -> str:
    """The seat's isolated ``CODEX_HOME/config.toml`` text (0600 at rest).

    Mirrors the worker shape (``worker_ai_tools_mcp`` codex block): one
    ``[mcp_servers.AIWorkHub]`` server launching ``python -m aiworkhub.server``
    with the seat env embedded, plus the contract-checked ``enabled_tools``.
    """
    checked_env = _manager_seat_mcp_environment(environment)
    lines = [
        f"[mcp_servers.{MANAGER_SEAT_MCP_SERVER}]",
        # Codex resolves a stdio transport from ``command``; without it the
        # whole table is refused as "invalid transport" (GitHub #33).
        f"command = {toml_basic_string(python_executable)}",
        f"args = [{', '.join(toml_basic_string(a) for a in ['-m', 'aiworkhub.server', *launch_args])}]",
        f"enabled_tools = {toml_string_array(resolve_manager_seat_codex_tools())}",
        "",
        f"[mcp_servers.{MANAGER_SEAT_MCP_SERVER}.env]",
    ]
    for name, value in checked_env.items():
        lines.append(f"{name} = {toml_basic_string(value)}")
    return "\n".join(lines) + "\n"


def opencode_manager_permission_contract() -> dict[str, str]:
    """``"*": deny`` plus an allow per manager seat MCP tool.

    Tool names are namespaced exactly like the worker contract
    (``opencode_mcp_tool_name`` with the seat server alias); builtin tools
    stay denied, mirroring ``OPENCODE_DENIED_BUILTIN_TOOLS``.
    """
    permission: dict[str, str] = {"*": OPENCODE_PERMISSION_DENY}
    for tool in OPENCODE_DENIED_BUILTIN_TOOLS:
        permission[tool] = OPENCODE_PERMISSION_DENY
    for mcp_tool in require_manager_seat_tool_contract(MANAGER_SEAT_MCP_TOOLS):
        permission[f"{OPENCODE_WORKER_MCP_SERVER}_{mcp_tool}"] = OPENCODE_PERMISSION_ALLOW
    return permission


OPENCODE_MANAGER_REASONING_VARIANT = "aiworkhub"


def opencode_manager_reasoning_target(model: str) -> tuple[str, str] | None:
    """Return the (provider, model) pair for the seat reasoning variant.

    NF-2026-01384: the OpenCode manager seat may declare a provider model
    variant with ``reasoningSummary: "detailed"``. An empty model, a model
    without a provider ``/`` separator, or one that already carries an
    explicit ``#variant`` is the owner's choice and is kept unchanged, so no
    target is returned for those.
    """
    provider, separator, name = str(model or "").partition("/")
    if not separator or not provider or not name or "#" in provider or "#" in name:
        return None
    return provider, name


def _opencode_manager_provider_block(target: tuple[str, str]) -> dict[str, Any]:
    """Declare the manager reasoning variant for one provider model."""
    provider, name = target
    return {
        provider: {
            "models": {
                name: {
                    "variants": {
                        OPENCODE_MANAGER_REASONING_VARIANT: {
                            "reasoningSummary": "detailed"
                        }
                    }
                }
            }
        }
    }


_OPENCODE_CUSTOM_PROVIDER_KEYS = frozenset({"npm", "name", "options", "models"})
_OPENCODE_CUSTOM_PROVIDER_OPTION_KEYS = frozenset({"baseURL", "apiKey", "headers"})


def _check_opencode_worker_provider(block: Any) -> None:
    """Accept exactly one custom provider with exactly one model and bounded keys.

    A built-in provider id is refused; every projected string is a ``str`` with
    no ``{env:``/``{file:`` left (the projection already resolved them),
    ``headers`` is a mapping, and the model entry keeps only ``id`` (str),
    ``limit`` (positive ``context``/``output`` ints) and the boolean flags.
    """
    from . import opencode_auth

    try:
        ((provider, entry),) = block.items()
    except (AttributeError, ValueError):
        raise OpenCodeWorkerConfigError("malformed", "provider") from None
    if (
        provider in opencode_auth._OPENCODE_BUILTIN_PROVIDERS
        or not isinstance(entry, dict)
        or not set(entry) <= _OPENCODE_CUSTOM_PROVIDER_KEYS
    ):
        raise OpenCodeWorkerConfigError("malformed", "provider")
    options = entry.get("options", {})
    headers = options.get("headers", {}) if isinstance(options, dict) else None
    if (
        not isinstance(headers, dict)
        or not set(options) <= _OPENCODE_CUSTOM_PROVIDER_OPTION_KEYS
    ):
        raise OpenCodeWorkerConfigError("malformed", "provider")
    texts = [entry[key] for key in ("npm", "name") if key in entry]
    texts += [options[key] for key in ("baseURL", "apiKey") if key in options]
    if not all(
        isinstance(text, str) and "{env:" not in text and "{file:" not in text
        for text in (*texts, *headers, *headers.values())
    ):
        raise OpenCodeWorkerConfigError("malformed", "provider")
    try:
        ((_name, model_entry),) = entry.get("models", {}).items()
    except (AttributeError, ValueError):
        raise OpenCodeWorkerConfigError("malformed", "provider") from None
    flags = opencode_auth._OPENCODE_MODEL_FLAGS
    limit = model_entry.get("limit", {}) if isinstance(model_entry, dict) else None
    if (
        not isinstance(limit, dict)
        or not set(model_entry) <= {"id", "limit", *flags}
        or not isinstance(model_entry.get("id", ""), str)
        or "{env:" in model_entry.get("id", "")
        or "{file:" in model_entry.get("id", "")
        or not set(limit) <= set(opencode_auth._OPENCODE_MODEL_LIMIT_KEYS)
        or not all(type(value) is int and value > 0 for value in limit.values())
        or not all(isinstance(model_entry[flag], bool) for flag in flags if flag in model_entry)
    ):
        raise OpenCodeWorkerConfigError("malformed", "provider")


def _check_opencode_manager_provider(config: Any, role: str) -> Any:
    """Accept exactly the manager/worker provider block, or no provider at all."""
    if "provider" not in config:
        return config
    block = config["provider"]
    if role == OPENCODE_WORKER_ROLE:
        _check_opencode_worker_provider(block)
        return config
    try:
        ((provider, entry),) = block.items()
        ((name, _),) = entry["models"].items()
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OpenCodeWorkerConfigError("malformed", "provider") from None
    if role != OPENCODE_MANAGER_ROLE or block != _opencode_manager_provider_block(
        (provider, name)
    ):
        raise OpenCodeWorkerConfigError("malformed", "provider")
    return config


def opencode_manager_variant_model(model: str, config_text: str) -> str:
    """Return ``model#aiworkhub`` only when the seat config declares it.

    NF-2026-01384: the turn runs the declared reasoning variant only when the
    seat's serialized OpenCode config carries the exact provider block for
    this model. An unparseable or non-matching config leaves the model
    unchanged.
    """
    target = opencode_manager_reasoning_target(model)
    if target is None or not config_text:
        return model
    try:
        provider_block = json.loads(config_text).get("provider")
    except (AttributeError, ValueError):
        return model
    if provider_block != _opencode_manager_provider_block(target):
        return model
    return f"{model}#{OPENCODE_MANAGER_REASONING_VARIANT}"


def build_opencode_manager_mcp_config(
    mcp_command: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
    model: str = "",
) -> dict[str, Any]:
    """Inert OpenCode config data: the seat server and the manager permissions."""
    config = _build_opencode_mcp_config(
        mcp_command, environment=environment, role=OPENCODE_MANAGER_ROLE
    )
    target = opencode_manager_reasoning_target(model)
    if target is not None:
        config["provider"] = _opencode_manager_provider_block(target)
    return config


def validate_opencode_manager_config(config: Any) -> Any:
    """Refuse any OpenCode config that is not exactly the manager contract."""
    return _validate_opencode_config(config, role=OPENCODE_MANAGER_ROLE)


def serialize_opencode_manager_config(config: Any) -> str:
    """The validated manager config as one bounded ASCII JSON line for the child env."""
    return _serialize_opencode_config(config, role=OPENCODE_MANAGER_ROLE)


def build_runtime_command(
    adapter_id: str,
    prompt: str,
    repo: PathValue,
    *,
    model: str | None = None,
    executable_overrides: ExecutableOverrides | None = None,
    outer_sandbox_backend: str | None = None,
    additional_readonly_dirs: Sequence[PathValue] | None = None,
    include_partial_messages: bool = False,
    read_only: bool = False,
    reasoning_decision: reasoning_policy.ReasoningDecision | None = None,
    context_capacity: int | None = None,
    canonical_repo: PathValue | None = None,
    resume_session_id: str | None = None,
    _manager_host: bool = False,
    read_only_validation: bool = False,
) -> RuntimeAdapterPlan:
    """Build a validated argv/cwd plan for one supported adapter.

    Invalid input and unavailable executables produce non-launchable plans
    with empty argv.  Prompt and model strings are preserved as single argv
    tokens, including spaces and Unicode text.  A supplied
    ``reasoning_decision`` contributes verified effort-control argv tokens only
    when its status is APPLIED; ``context_capacity`` records a verified
    provider/model context window on the plan but never pads the prompt toward
    it.  ``canonical_repo`` is the verified canonical repository root the
    coordinator already holds: a claude_cli worker plan reads the owner's
    advisor setting only from there -- never from ``repo`` (the worker
    worktree) -- and without it the advisor is off.

    Only a write-capable claude_cli worker plan persists its provider session
    (so a rework can resume it); read-only and manager-host plans keep
    ``--no-session-persistence``.  ``resume_session_id`` (NF-2026-02519) adds
    ``--resume <id>``; it is valid only for a write-capable claude_cli worker
    plan with a uuid-shaped id, and anything else is an invalid plan.
    """

    if not isinstance(adapter_id, str) or adapter_id not in SUPPORTED_ADAPTERS:
        safe_adapter_id = adapter_id if isinstance(adapter_id, str) else ""
        return _invalid_plan(safe_adapter_id, "unsupported adapter")

    if not isinstance(prompt, str) or not prompt.strip():
        return _invalid_plan(adapter_id, "prompt must be a nonempty string")
    if "\x00" in prompt:
        return _invalid_plan(adapter_id, "prompt contains a NUL character")

    if model is not None and adapter_id != GROK_KILO_ADAPTER:
        if not isinstance(model, str) or not model.strip():
            return _invalid_plan(adapter_id, "model must be a nonempty string when provided")
        if "\x00" in model:
            return _invalid_plan(adapter_id, "model contains a NUL character")

    if resume_session_id is not None:
        if adapter_id != _rework_session_resume.RESUME_ADAPTER_ID:
            return _invalid_plan(adapter_id, "resume_session_id_unsupported_adapter")
        if read_only or _manager_host:
            return _invalid_plan(adapter_id, "resume_session_id_requires_write_worker")
        if _rework_session_resume.valid_session_id(resume_session_id) is None:
            return _invalid_plan(adapter_id, "resume_session_id_malformed")

    cwd, repo_error = _resolve_repo(repo)
    if repo_error:
        return _invalid_plan(adapter_id, repo_error)
    assert cwd is not None

    readonly_dirs, readonly_error = _resolve_additional_readonly_dirs(
        additional_readonly_dirs
    )
    if readonly_error:
        return _invalid_plan(adapter_id, readonly_error, cwd=cwd)
    if readonly_dirs and adapter_id not in {DEEPSEEK_COPILOT_ADAPTER, GLM_COPILOT_ADAPTER}:
        return _invalid_plan(
            adapter_id,
            "additional readonly dirs are supported only by deepseek_copilot_cli",
            cwd=cwd,
        )

    override_error = _validate_override_mapping(executable_overrides)
    if override_error:
        return _invalid_plan(
            adapter_id,
            override_error,
            cwd=cwd,
            manual_only=adapter_id in MANUAL_ONLY_ADAPTERS,
        )

    if adapter_id in MANUAL_ONLY_ADAPTERS:
        return RuntimeAdapterPlan(
            adapter_id=adapter_id,
            argv=[],
            cwd=cwd,
            executable=None,
            launchable=False,
            manual_only=True,
            validation_ok=True,
            validation_reason="manual-only adapter; no local command is available",
        )

    registered_overrides, registration_error = (
        runtime_executable_registry.select_executable_overrides(
            adapter_id,
            Path(cwd),
            executable_overrides,
        )
    )
    if registration_error is not None:
        # A repo-owned registration selected for this adapter was malformed,
        # unreadable, unsafe, platform-mismatched, SHA-tampered, or present
        # as a non-regular manifest path: fail closed with the concrete
        # registration reason and never fall back to PATH/default resolution.
        return _invalid_plan(adapter_id, registration_error, cwd=cwd)

    resolution = resolve_executable(adapter_id, registered_overrides)
    if not resolution.ok or resolution.executable is None:
        return _invalid_plan(adapter_id, resolution.reason, cwd=cwd)

    executable = resolution.executable
    if adapter_id in {VSCODE_LM_ADAPTER, GLM_VSCODE_LM_ADAPTER, DEEPSEEK_VSCODE_LM_ADAPTER}:
        return _invalid_plan(
            adapter_id,
            "vscode_lm_requires_process_launcher_bridge_context",
            cwd=cwd,
        )
    if (
        _is_windows_host()
        and not _manager_host
        and outer_sandbox_backend != WINDOWS_APPCONTAINER_SANDBOX_BACKEND
    ):
        return _invalid_plan(
            adapter_id,
            WINDOWS_NATIVE_CLI_REQUIRES_APPCONTAINER,
            cwd=cwd,
        )

    effort_tokens: list[str] = []
    if reasoning_decision is not None and reasoning_decision.route_effort is not None:
        route_effort = reasoning_decision.route_effort
        if route_effort.applied and route_effort.applied_key is not None:
            effort_tokens = _effort_flag_tokens(adapter_id, route_effort.applied_key)

    stdin_text: str | None = None
    advisor_status: str | None = None
    if adapter_id == "claude_cli":
        # A non-manager Windows launch reaching here runs in the AppContainer
        # (refused above otherwise), where Git Bash cannot start: hand it the
        # PowerShell tool lists instead (NF-2026-01043).
        worker_shell = (
            CLAUDE_SHELL_POWERSHELL if _is_windows_host() else CLAUDE_SHELL_BASH
        )
        worker_builtin_tools = list(
            claude_builtin_tools(
                read_only=read_only,
                shell=worker_shell,
                read_only_validation=read_only_validation,
            )
        )
        worker_allowed_tools = list(
            claude_allowed_tools(
                read_only=read_only,
                shell=worker_shell,
                read_only_validation=read_only_validation,
            )
        )
        worker_disallowed_tools = list(
            claude_disallowed_tools(
                read_only=read_only,
                shell=worker_shell,
                read_only_validation=read_only_validation,
            )
        )
        if (
            not read_only
            and not _manager_host
            and claude_tool_guard_routes_search(Path(cwd))
        ):
            # NF-2026-02669: the worktree's own tool guard judges built-in
            # Grep/Glob by path, so the path-blind name deny is replaced by the
            # hook route.  A tree without a verified guard keeps the deny.
            routed = CLAUDE_RAW_DISCOVERY_TOOL_DENIES
            worker_disallowed_tools = [
                name for name in worker_disallowed_tools if name not in routed
            ]
            worker_allowed_tools.extend(name for name in routed if name not in worker_allowed_tools)
            loader = worker_builtin_tools.index("ToolSearch")
            worker_builtin_tools[loader:loader] = [
                name for name in routed if name not in worker_builtin_tools
            ]
        if worker_shell == CLAUDE_SHELL_POWERSHELL:
            # NF-2026-01144: inside the AppContainer PowerShell starts at C:\ and
            # cannot reach the worktree, reporting false success; give no shell.
            worker_builtin_tools = [
                name for name in worker_builtin_tools if name != CLAUDE_SHELL_POWERSHELL
            ]
            worker_allowed_tools = [
                name for name in worker_allowed_tools if name != CLAUDE_SHELL_POWERSHELL
            ]
            if CLAUDE_SHELL_POWERSHELL not in worker_disallowed_tools:
                worker_disallowed_tools.insert(0, CLAUDE_SHELL_POWERSHELL)
        argv = [
            executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "dontAsk",
            *(
                ()
                if _manager_host
                else (
                    "--tools",
                    ",".join(worker_builtin_tools),
                    "--disable-slash-commands",
                )
            ),
            "--allowedTools",
            *(
                CLAUDE_MANAGER_ALLOWED_TOOLS
                if _manager_host
                else worker_allowed_tools
            ),
            # NF-2026-02519: only a write-capable worker persists its session
            # so a rework can ``--resume`` it; reviewers and the manager loop
            # stay ephemeral.
            *(
                ("--no-session-persistence",)
                if read_only or _manager_host
                else (
                    ("--resume", resume_session_id)
                    if resume_session_id is not None
                    else ()
                )
            ),
            "--disallowedTools",
            *(
                CLAUDE_MANAGER_DISALLOWED_TOOLS
                if _manager_host
                else worker_disallowed_tools
            ),
        ]
        # Partial-message mode emits a JSON event for nearly every provider
        # delta and can turn a small task into a multi-megabyte stdout log.
        # Terminal stream-json messages retain final text, tool receipts,
        # usage and exit evidence. Enable deltas only when an explicit owner
        # token budget needs live cumulative-usage enforcement.
        if include_partial_messages:
            argv.insert(argv.index("--permission-mode"), "--include-partial-messages")
        if model is not None:
            argv.extend(("--model", _claude_cli_model_id(model)))
        if not _manager_host:
            # ``cwd`` is the worker worktree and is never consulted: the
            # owner's advisor setting comes only from the canonical root the
            # coordinator passed, and the decision -- applied, off or skipped
            # with a reason -- is recorded on the plan.
            advisor, advisor_status = claude_advisor_decision(
                read_claude_advisor_setting(canonical_repo), model
            )
            if advisor is not None:
                argv.extend(("--advisor", advisor))
        argv.extend(effort_tokens)
        stdin_text = prompt
    elif adapter_id == "codex_cli":
        if outer_sandbox_backend in {"landlock", "bubblewrap"}:
            codex_sandbox_mode = "danger-full-access"
        else:
            codex_sandbox_mode = os.environ.get(
                CODEX_INNER_SANDBOX_MODE_ENV,
                "workspace-write",
            )
        if codex_sandbox_mode not in CODEX_INNER_SANDBOX_MODES:
            return _invalid_plan(
                adapter_id,
                f"invalid Codex inner sandbox mode: {codex_sandbox_mode}",
                cwd=cwd,
            )
        argv = [
            executable,
            "exec",
            "--json",
            "--ephemeral",
            "-s",
            codex_sandbox_mode,
            "-C",
            cwd,
        ]
        if model is not None:
            argv.extend(("--model", model))
        argv.extend(effort_tokens)
        argv.append("-")
        stdin_text = prompt
    elif adapter_id == GROK_KILO_ADAPTER:
        resolved_model, model_error = resolve_grok_kilo_model(model)
        if model_error:
            return _invalid_plan(adapter_id, model_error, cwd=cwd)
        assert resolved_model is not None
        argv = [
            executable,
            "run",
            "--pure",
            "--model",
            resolved_model,
            "--format",
            "json",
            "--dir",
            cwd,
            "--auto",
        ]
        stdin_text = prompt
    elif adapter_id == OPENCODE_CLI_ADAPTER:
        resolved_model, model_error = resolve_opencode_model(model)
        if model_error:
            return _invalid_plan(adapter_id, model_error, cwd=cwd)
        assert resolved_model is not None
        if opencode_model_is_free_tier(resolved_model):
            return _invalid_plan(
                adapter_id, "opencode_free_tier_client_restricted", cwd=cwd
            )
        argv = [
            executable,
            "run",
            # A bare `run` shares the fixed managed-service port 55552 across
            # seats; `--standalone` spawns a private `serve --stdio --port 0`.
            "--standalone",
            "--format",
            "json",
            "--model",
            resolved_model,
            *effort_tokens,
        ]
        stdin_text = prompt
    else:  # Copilot CLI in BYOK mode for OpenAI-compatible local-worker adapters
        if adapter_id == DEEPSEEK_COPILOT_ADAPTER:
            resolved_model, model_error = resolve_deepseek_model(model)
            secret_env_var = DEEPSEEK_SECRET_ENV_VAR
        else:
            resolved_model, model_error = resolve_glm_model(model)
            secret_env_var = GLM_SECRET_ENV_VAR
        if model_error:
            return _invalid_plan(adapter_id, model_error, cwd=cwd)
        assert resolved_model is not None
        # One prompt token (-p), JSONL output, autonomous/no-question mode
        # (--allow-all-tools required for non-interactive + --no-ask-user),
        # disabled remote export/control and unneeded built-in MCPs, explicit
        # cwd/model, and a declared secret-redaction of the BYOK API key. The
        # API key itself is NEVER in argv; it enters only the child env. We do
        # NOT pass --allow-all-paths/--yolo, so Copilot's own permissions stay
        # subordinate to the outer Landlock/bubblewrap filesystem sandbox.
        argv = [
            executable,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--allow-all-tools",
            f"--excluded-tools={COPILOT_RAW_DISCOVERY_EXCLUDES}",
            "--no-ask-user",
            "--no-remote",
            "--no-remote-export",
            "--disable-builtin-mcps",
            "--no-color",
            "--no-auto-update",
            "--secret-env-vars",
            secret_env_var,
        ]
        for denied_tool in COPILOT_RAW_DISCOVERY_DENIES:
            argv.append(f"--deny-tool={denied_tool}")
        for directory in readonly_dirs:
            argv.extend(("--add-dir", directory))
        argv.extend(("-C", cwd, "--model", resolved_model))

    return RuntimeAdapterPlan(
        adapter_id=adapter_id,
        argv=argv,
        cwd=cwd,
        executable=executable,
        launchable=True,
        manual_only=False,
        validation_ok=True,
        validation_reason="",
        reasoning_decision=reasoning_decision,
        context_capacity=context_capacity,
        stdin_text=stdin_text,
        advisor_status=advisor_status,
    )


# NF-2026-01159.  The supervisor spec key carrying the prompt's byte COUNT --
# never the prompt itself -- so the supervisor can tell a plan that has no
# prompt apart from a plan whose prompt was lost before it arrived.
WORKER_PROMPT_BYTES_SPEC_KEY = "stdin_text_bytes"
# NF-2026-01354.  The adapters whose plan carries the prompt on stdin (the
# four ``stdin_text = prompt`` branches above: claude_cli, codex_cli,
# grok_kilo_cli and opencode_cli since NF-2026-01417).  A supervisor spec for
# one of them that omits WORKER_PROMPT_BYTES_SPEC_KEY was built by a launcher
# that forgot the prompt, and the supervisor refuses it rather than spawn the
# CLI on EOF.
PROMPT_ON_STDIN_ADAPTERS: frozenset[str] = frozenset(
    {"claude_cli", "codex_cli", "grok_kilo_cli", "opencode_cli"}
)


def plan_stdin_payload(plan: object) -> bytes | None:
    """The exact bytes a launcher must put on the worker's stdin, or ``None``.

    Every launcher routes a plan's prompt through this one encoder, so the
    count a supervisor is told to expect and the bytes actually written can
    never be derived two different ways (NF-2026-01159: a prompt that went
    missing between the two was indistinguishable from a plan that never
    carried one, and the worker was launched with ``stdin=DEVNULL``).

    ``None`` means "this plan has no prompt to deliver" and is the answer for
    every argv-prompt adapter, for a plan with no ``stdin_text`` attribute at
    all, and for an empty ``stdin_text`` -- an empty prompt is not something a
    launcher can deliver, so those callers keep the unchanged DEVNULL branch.
    """
    stdin_text = getattr(plan, "stdin_text", None)
    if stdin_text is None:
        return None
    payload = str(stdin_text).encode("utf-8")
    return payload or None

def build_manager_command(
    adapter_id: str,
    prompt: str,
    repo: PathValue,
    *,
    model: str | None = None,
    executable_overrides: ExecutableOverrides | None = None,
) -> RuntimeAdapterPlan:
    """The owner's host-side manager seat, never a worker.

    Returns build_runtime_command's plan without its Windows worker-confinement
    refusal. Only manager_loop_backends may call it.
    """
    return build_runtime_command(
        adapter_id,
        prompt,
        repo,
        model=model,
        executable_overrides=executable_overrides,
        _manager_host=True,
    )


def inject_worker_mcp_config(
    plan: RuntimeAdapterPlan,
    worker_mcp_config_path: PathValue,
) -> RuntimeAdapterPlan:
    """Return a new plan with the B833 worker MCP config flag appended.

    ``claude_cli`` receives ``--mcp-config <path> --strict-mcp-config``;
    ``deepseek_copilot_cli``/``glm_copilot_cli`` receive
    ``--additional-mcp-config <path>``. ``codex_cli`` is unchanged here --
    Codex instead picks up its worker MCP server from the isolated
    ``$HOME/.codex/config.toml`` the launcher provisions alongside this
    config (see ``worker_ai_tools_mcp.generate_worker_mcp_runtime``).

    A non-launchable plan or a manual-only plan is returned UNCHANGED -- it
    was never going to receive the flag regardless of MCP provisioning.

    For an adapter that DOES require the worker MCP surface (``claude_cli``,
    ``deepseek_copilot_cli``, ``glm_copilot_cli``), a config path that fails
    to resolve to an existing, non-symlink file raises ``ValueError`` instead
    of silently returning the plan unchanged (B834 repair: the B833 candidate
    degraded to "launch without worker tools" here, which is exactly the
    silent-degradation failure mode the generated-config-is-mandatory
    requirement forbids -- a provisioning problem must reject the launch).
    """

    if not plan.launchable or plan.manual_only:
        return plan
    if plan.adapter_id not in {"claude_cli", DEEPSEEK_COPILOT_ADAPTER, GLM_COPILOT_ADAPTER}:
        return plan
    try:
        resolved = Path(worker_mcp_config_path).resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError(f"worker_mcp_config_unresolvable:{worker_mcp_config_path}:{exc}") from exc
    if resolved.is_symlink() or not resolved.is_file():
        raise ValueError(f"worker_mcp_config_missing_or_not_a_file:{resolved}")

    if plan.adapter_id == "claude_cli":
        argv = [*plan.argv, "--mcp-config", str(resolved), "--strict-mcp-config"]
    else:
        argv = [*plan.argv, "--additional-mcp-config", f"@{resolved}"]

    return RuntimeAdapterPlan(
        adapter_id=plan.adapter_id,
        argv=argv,
        cwd=plan.cwd,
        executable=plan.executable,
        launchable=plan.launchable,
        manual_only=plan.manual_only,
        validation_ok=plan.validation_ok,
        validation_reason=plan.validation_reason,
        reasoning_decision=plan.reasoning_decision,
        context_capacity=plan.context_capacity,
        stdin_text=plan.stdin_text,
        advisor_status=plan.advisor_status,
    )


def build_adapter_command(
    adapter_id: str,
    prompt: str,
    repo: PathValue,
    *,
    model: str | None = None,
    executable_overrides: ExecutableOverrides | None = None,
    outer_sandbox_backend: str | None = None,
    additional_readonly_dirs: Sequence[PathValue] | None = None,
    include_partial_messages: bool = False,
    read_only: bool = False,
    reasoning_decision: reasoning_policy.ReasoningDecision | None = None,
    context_capacity: int | None = None,
    canonical_repo: PathValue | None = None,
    resume_session_id: str | None = None,
    read_only_validation: bool = False,
) -> RuntimeAdapterPlan:
    """Compatibility name for callers that describe commands by adapter."""

    return build_runtime_command(
        adapter_id,
        prompt,
        repo,
        model=model,
        executable_overrides=executable_overrides,
        outer_sandbox_backend=outer_sandbox_backend,
        additional_readonly_dirs=additional_readonly_dirs,
        include_partial_messages=include_partial_messages,
        read_only=read_only,
        reasoning_decision=reasoning_decision,
        context_capacity=context_capacity,
        canonical_repo=canonical_repo,
        resume_session_id=resume_session_id,
        read_only_validation=read_only_validation,
    )


# ---------------------------------------------------------------------------
# Provider refusal vs worker crash classification.
#
# A launched worker that exits non-zero was, until now, always recorded as
# ``worker_failed`` exit_code 1 -- so a provider that REFUSED the turn (a 429
# session limit, a dead balance, an expired credential) was indistinguishable
# from a genuine crash in the worker's own code.  The operator was then told
# "the worker failed" when the truth was "the provider would not serve the
# request", and an exhausted-quota refusal -- which becomes serviceable again
# the moment its reported reset window elapses -- was treated as a permanent
# worker bug.
#
# ``classify_provider_outcome`` separates the two from the provider's own exit
# code and message.  A refusal carries the provider's verbatim message, names
# its shape, and -- for an exhausted quota/session/rate limit -- is marked
# operationally recoverable and carries the reset window it reported so a retry
# respects that window instead of hammering a limited endpoint.  A refusal
# whose window is not reported is still recoverable in principle but is flagged
# ``reset_reported`` False so a caller never retries immediately without a bound.
# ---------------------------------------------------------------------------
PROVIDER_OUTCOME_SCHEMA_ID = "aiworkhub.provider_outcome.v1"

OUTCOME_OK = "ok"
OUTCOME_PROVIDER_REFUSED = "provider_refused"
OUTCOME_WORKER_FAILED = "worker_failed"

# Refusal shapes.  ``session_limit``, ``quota_exhausted`` and ``rate_limited``
# recover once their reported window resets; ``balance_exhausted`` is a dead
# account -- an HTTP 402 or an ``insufficient_balance`` body -- and needs credit,
# not a wait, so time alone never recovers it and it is emphatically NOT rate
# limiting or usage-quota exhaustion (NF-2026-00275 rework); ``credential_rejected``
# is a refusal too but needs a new credential; ``provider_unavailable`` is a
# transient upstream outage.
REFUSAL_SESSION_LIMIT = "session_limit"
REFUSAL_QUOTA_EXHAUSTED = "quota_exhausted"
REFUSAL_BALANCE_EXHAUSTED = "balance_exhausted"
REFUSAL_RATE_LIMITED = "rate_limited"
REFUSAL_CREDENTIAL_REJECTED = "credential_rejected"
# The one remediation a credential_rejected outcome carries (NF-2026-00793).
REMEDIATION_REAUTHENTICATION_REQUIRED = "reauthentication_required"
REFUSAL_PROVIDER_UNAVAILABLE = "provider_unavailable"
# A bare 401/403 whose body names no cause: authentication, quota and rate
# limiting are indistinguishable from the status code alone, so the classifier
# records that the cause was not distinguished rather than guessing one of them.
# This is the honest verdict for the NF-2026-00326 case -- a credential that
# launched nine workers, then hit an HTTP 401 with an empty body, then cleared
# on its own is a quota/rate condition, not a bad key, and the status code can
# never prove which.
REFUSAL_CAUSE_NOT_DISTINGUISHED = "cause_not_distinguished"

_RECOVERABLE_REFUSALS: frozenset[str] = frozenset(
    {REFUSAL_SESSION_LIMIT, REFUSAL_QUOTA_EXHAUSTED, REFUSAL_RATE_LIMITED}
)

# HTTP 402 PAYMENT REQUIRED is never a recoverable wait, whatever the body
# says: only added credit clears it, never elapsed time.  This is enforced as a
# status-level invariant so the "wait, it will clear" verdict can never attach
# to a dead account even if a future body token would otherwise pull a 402 into
# a recoverable kind -- token membership has been wrong about this twice, so the
# guard no longer depends on it (NF-2026-00275 rework round four).
_NEVER_RECOVERABLE_STATUSES: frozenset[int] = frozenset({402})

# Body tokens that name a concrete cause.  These are matched against the
# provider's OWN response body -- which, at the launch boundary, is the
# provider's machine error code (e.g. ``insufficient_balance``) rather than
# prose.  Tokens are therefore written in a single canonical space form and the
# text under test is normalised (``_`` and ``-`` -> space) before matching, so a
# machine code and a prose message that mean the same thing match the same
# token.  This is what keeps the launch-time detector and this classifier on ONE
# vocabulary: the detector reuses ``provider_body_names_cause`` below rather than
# maintaining a parallel token list that could drift (NF-2026-00275 rework).  The
# HTTP status code alone is deliberately NOT treated as a credential signal,
# because a dead key, an expired token and a transient rate/quota condition can
# all surface as an identical bare 401.
#
# ``balance`` is split out from ``quota``: a dead account (HTTP 402, an
# ``insufficient_balance`` code, ``out of credit``) is recovered by adding
# credit, never by waiting, so it must NOT be lumped with usage-quota exhaustion
# or reported as a recoverable rate limit.  Balance is checked before quota and
# rate so that a body naming a balance condition classifies as balance even when
# the status code says 429.
_BALANCE_TOKENS: tuple[str, ...] = (
    "insufficient balance",
    "insufficient funds",
    "insufficient credit",
    "insufficient credits",
    "out of credit",
    "out of credits",
    "balance exhausted",
    "credit exhausted",
    "credits exhausted",
    "billing hard limit",
    "payment required",
)
# ``exhausted`` is deliberately NOT a bare quota token: quota, balance, credits
# and sessions can all be "exhausted", so on its own it names nothing and would
# capture whichever branch reached it first -- which is how a 402/429 body
# saying ``balance_exhausted`` was once mis-reported as a recoverable quota wait
# (NF-2026-00275 rework round four).  The balance phrasings above carry the
# ``exhausted`` forms that DO name a dead account; quota keeps only the tokens
# that name usage-quota specifically.
_QUOTA_TOKENS: tuple[str, ...] = (
    "insufficient quota",
    "quota exceeded",
    "quota exhausted",
    "usage limit reached",
)
_RATE_TOKENS: tuple[str, ...] = (
    "rate limit",
    "too many requests",
)
# Concrete credential defects only -- a named bad/expired/revoked key or token.
# The bare HTTP reason phrase ("unauthorized") and generic "authentication"
# boilerplate are intentionally excluded: they accompany every 401 regardless of
# the real cause and so distinguish nothing.
_CREDENTIAL_TOKENS: tuple[str, ...] = (
    "invalid api key",
    "invalid x-api-key",
    "api key not valid",
    "api key is invalid",
    "no api key",
    "missing api key",
    "api key expired",
    "expired token",
    "expired credential",
    "credential expired",
    "token expired",
    "oauth session expired",
    "oauth expired",
    # NF-2026-00793: the Claude CLI's own expired-OAuth 401 body reads
    # "OAuth token has expired. Please obtain a new token or refresh your
    # existing token." and, for a logged-out profile, "Please run /login".
    # Both name the credential, so the bare-401 fallback must not swallow them.
    "token has expired",
    "please run /login",
    "invalid bearer token",
    "session expired",
    "revoked",
)
_UNAVAILABLE_TOKENS: tuple[str, ...] = (
    "overloaded",
    "service unavailable",
    "server error",
)

# The launch-refusal cause families the detector forwards to the classifier.
# Provider-unavailable (5xx / "overloaded") is deliberately excluded: a transient
# upstream outage is left to the worker path, not treated as a launch refusal.
_LAUNCH_REFUSAL_BODY_TOKENS: tuple[str, ...] = (
    _BALANCE_TOKENS + _QUOTA_TOKENS + _RATE_TOKENS + _CREDENTIAL_TOKENS
    + ("session limit",)
)

# Provider-owned HTTP refusal statuses and the refusal kind each names.  The
# launch-time detector forwards exactly these statuses, and every one of them
# resolves to a kind here, so a status can never be forwarded and then land on
# ``worker_failed`` for lack of a branch (the NF-2026-00275 rework defect: 402
# was forwarded but unnamed).  402 is PAYMENT REQUIRED -> balance, not quota and
# not rate limiting.
_STATUS_REFUSAL_KIND: dict[int, str] = {
    401: REFUSAL_CAUSE_NOT_DISTINGUISHED,
    402: REFUSAL_BALANCE_EXHAUSTED,
    403: REFUSAL_CAUSE_NOT_DISTINGUISHED,
    429: REFUSAL_RATE_LIMITED,
}
PROVIDER_REFUSAL_STATUSES: frozenset[int] = frozenset(_STATUS_REFUSAL_KIND)


def _normalize_cause_text(text: str) -> str:
    """Lower-case and fold ``_``/``-`` to spaces so machine codes match tokens."""

    return text.lower().replace("_", " ").replace("-", " ")


def provider_body_names_cause(text: str) -> bool:
    """True when the provider's own body/machine code names a launch-refusal cause.

    Shared with ``process_launcher``'s launch-time detector so the gate that
    decides whether to forward a body to :func:`classify_provider_outcome` and
    the classifier that names it draw on ONE vocabulary and cannot drift onto
    different token forms again (NF-2026-00275 rework).
    """

    normalized = _normalize_cause_text(text)
    return _names_quota(normalized) or any(
        token in normalized for token in _LAUNCH_REFUSAL_BODY_TOKENS
    )

_RETRY_AFTER_RE = re.compile(
    r"retry[\s_-]*after[\s:=]*([0-9]+)\s*(?:s|sec|secs|seconds)?", re.IGNORECASE
)
_RESET_IN_RE = re.compile(
    r"(?:try again in|resets? in|reset in)\s+([0-9]+)\s*(?:s|sec|secs|seconds)?",
    re.IGNORECASE,
)
_RESET_AT_RE = re.compile(
    r"resets?(?:\s+at)?\s+(\d{4}-\d{2}-\d{2}T[0-9:.+Z-]+)", re.IGNORECASE
)
# A parsed reset is believed only inside (now, now + MAX_RESET_HORIZON]: the
# longest window a provider reports is a weekly limit.
MAX_RESET_HORIZON = timedelta(days=8)
_RESET_WALL_CLOCK_RE = re.compile(
    r"resets\s+"
    r"(?:(?:(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})|(?P<iso>\d{4}-\d{2}-\d{2}))"
    r"[,\s]+(?:at\s+)?)?"
    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>am|pm)?"
    r"(?:\s*\((?P<zone>[A-Za-z0-9_+:/-]{1,64})\))?",
    re.IGNORECASE,
)


def _provider_status_code(text: str) -> int | None:
    """Return the first standalone HTTP 4xx/5xx status token in ``text``."""

    for match in re.finditer(r"\b([0-9]{3})\b", text):
        code = int(match.group(1))
        if 400 <= code <= 599:
            return code
    return None


def _host_local_reset_at(current: datetime, hour24: int, minute: int) -> str:
    """The next ``hour24:minute`` on the host's own clock, never before ``current``, as UTC."""

    now_stamp = current.timestamp()
    today = time.localtime(now_stamp)
    day = datetime(today.tm_year, today.tm_mon, today.tm_mday)
    stamp = now_stamp
    for target in (day, day + timedelta(days=1)):
        stamp = time.mktime(
            (target.year, target.month, target.day, hour24, minute, 0, 0, 0, -1)
        )
        if stamp >= now_stamp:
            break
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat()


_MONTHS: tuple[str, ...] = (
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
)
_UTC_ZONE_NAMES: frozenset[str] = frozenset(
    {"UTC", "GMT", "UT", "Z", "ETC/UTC", "ETC/GMT", "ETC/UCT", "UCT", "ZULU"}
)
_FIXED_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?([+-])(\d{1,2})(?::?(\d{2}))?$")
# Anything shaped like a fixed offset (``UTC+15``, ``UTC-13``, ``+14:60``) is
# resolved by ``_fixed_zone`` or by nothing: never by a tz-database or host lookup.
_OFFSET_SHAPED_RE = re.compile(r"^(?:UTC|GMT|UT)?\s*[+-]\s*\d")
# The civil range of UTC offsets: UTC-12:00 (see NAIVE_RESET_ASSUMED_UTC_OFFSET)
# through UTC+14:00.
_MIN_FIXED_OFFSET = timedelta(hours=-12)
_MAX_FIXED_OFFSET = timedelta(hours=14)


def _fixed_zone(name: str) -> timezone | None:
    """Resolve ``UTC``/``GMT``/``Z`` and ``UTC+4``/``+04:00`` with no tz database.

    An offset outside ``[UTC-12:00, UTC+14:00]`` or with minutes over 59 is ``None``.
    """

    upper = name.strip().upper()
    if upper in _UTC_ZONE_NAMES:
        return timezone.utc
    match = _FIXED_OFFSET_RE.match(upper)
    if match is None:
        return None
    hours, minutes = int(match.group(2)), int(match.group(3) or 0)
    if minutes > 59:
        return None
    magnitude = timedelta(hours=hours, minutes=minutes)
    offset = -magnitude if match.group(1) == "-" else magnitude
    if not _MIN_FIXED_OFFSET <= offset <= _MAX_FIXED_OFFSET:
        return None
    return timezone(offset)


def _month_number(name: str) -> int | None:
    lowered = name.lower().rstrip(".")
    if lowered == "sept":
        return 9
    for number, month in enumerate(_MONTHS, start=1):
        if lowered == month or (len(lowered) == 3 and month.startswith(lowered)):
            return number
    return None


def _reset_clock(now: datetime | None) -> datetime:
    """``now`` (default: the current time) as an aware UTC instant; naive is read as UTC."""

    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def _bounded_reset(candidate: datetime, current: datetime) -> str | None:
    """UTC ISO of ``candidate`` when it lies in ``(current, current + MAX_RESET_HORIZON]``.

    An instant at or before ``current`` is no future reset, and one past the
    horizon is longer than any window a provider reports; both name no window.
    """

    try:
        instant = candidate.astimezone(timezone.utc)
    except OverflowError:  # a year-1 / year-9999 stamp shifted out of datetime's range
        return None
    if not current < instant <= current + MAX_RESET_HORIZON:
        return None
    return instant.isoformat()


def _bounded_iso_reset(stamp: str, current: datetime) -> str | None:
    """Bound an ISO ``reset_at`` stamp like ``_bounded_reset``; unparseable is ``None``.

    A zone-less stamp is read at ``NAIVE_RESET_ASSUMED_UTC_OFFSET``, the same
    assumption every other zone-less reset uses.
    """

    text = stamp.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        candidate = datetime.fromisoformat(text)
    except ValueError:
        return None
    if candidate.tzinfo is None:
        candidate = candidate.replace(tzinfo=timezone(NAIVE_RESET_ASSUMED_UTC_OFFSET))
    return _bounded_reset(candidate, current)


def _wall_clock_reset_at(text: str, now: datetime | None) -> str | None:
    """Resolve ``resets 2:40am (Asia/Tbilisi)`` to its next UTC instant, else ``None``.

    The next occurrence of that local time, after ``now`` and never more than
    ``MAX_RESET_HORIZON`` after it.  ``resets Dec 7, 4:30pm (UTC)`` and
    ``resets 2026-12-07, 16:30 (+04:00)`` name a date; a date with no zone is read
    at ``NAIVE_RESET_ASSUMED_UTC_OFFSET``.  ``UTC``/``GMT``/``Z`` and fixed offsets
    resolve with ``datetime.timezone`` alone.  An unknown zone, an offset outside
    the civil range, an hour/minute outside its clock, or a time with neither a
    date nor a zone names no instant, so the window stays unreported rather than
    guessed.  Only a host with no tz database at all (Windows without tzdata)
    cannot check a NAMED zone, and reads a date-less time in its own zone instead.
    Every ``resets`` phrase is tried in order and the first that names a valid,
    bounded instant wins, so an earlier ``resets 12 items`` cannot hide a later
    ``resets 4pm (UTC)``.
    """

    current = _reset_clock(now)
    for match in _RESET_WALL_CLOCK_RE.finditer(text):
        reset_at = _wall_clock_match_reset_at(match, current)
        if reset_at is not None:
            return reset_at
    return None


def _wall_clock_match_reset_at(match: re.Match[str], current: datetime) -> str | None:
    """The bounded UTC instant one ``_RESET_WALL_CLOCK_RE`` match names, else ``None``."""

    hour, minute = int(match.group("hour")), int(match.group("minute") or 0)
    meridiem = (match.group("meridiem") or "").lower()
    dated = bool(match.group("month") or match.group("iso"))
    zone_name = match.group("zone")
    if meridiem:
        if not 1 <= hour <= 12 or minute > 59:
            return None
        hour24 = hour % 12 + (12 if meridiem == "pm" else 0)
    else:
        # A 24-hour ``16:30`` is believed only beside a date; a bare one is ambiguous.
        if not dated or match.group("minute") is None or hour > 23 or minute > 59:
            return None
        hour24 = hour
    if not dated and not zone_name:
        return None
    host_local = False
    zone: Any
    if not zone_name:
        zone = timezone(NAIVE_RESET_ASSUMED_UTC_OFFSET)
    else:
        zone = _fixed_zone(zone_name)
        if zone is None and _OFFSET_SHAPED_RE.match(zone_name.strip().upper()):
            # An offset outside the civil range names no instant, tz database or not;
            # it must never fall back to the host's own clock.
            return None
        if zone is None:
            try:
                zone = ZoneInfo(zone_name)
            except ZoneInfoNotFoundError:
                if zoneinfo.available_timezones() or dated:
                    return None
                # The Claude CLI is launched on this host and prints the reset in this host's zone.
                host_local = True
            except (ValueError, OSError):
                return None
    if host_local:
        return _bounded_reset(
            datetime.fromisoformat(_host_local_reset_at(current, hour24, minute)), current
        )
    local_now = current.astimezone(zone)
    if dated:
        if match.group("iso"):
            # The regex guarantees ``YYYY-MM-DD`` digits; a month/day out of range
            # fails at the datetime constructor below and stays unreported.
            year_text, month_text, day_text = match.group("iso").split("-")
            fields = (int(year_text), int(month_text), int(day_text))
            years = (0,)
        else:
            month = _month_number(match.group("month"))
            if month is None:
                return None
            fields = (local_now.year, month, int(match.group("day")))
            years = (0, 1)
        for bump in years:
            try:
                candidate = datetime(
                    fields[0] + bump, fields[1], fields[2], hour24, minute, tzinfo=zone, fold=0
                )
            except ValueError:
                return None
            if candidate.astimezone(timezone.utc) >= current:
                break
        return _bounded_reset(candidate, current)
    # fold=0 pins an ambiguous (DST fall-back) local time to its first occurrence.
    candidate = local_now.replace(
        hour=hour24, minute=minute, second=0, microsecond=0, fold=0
    )
    if candidate.astimezone(timezone.utc) < current:
        # A fall-back repeats the hour, and its second pass may still lie ahead of now.
        repeated = candidate.replace(fold=1)
        if repeated.astimezone(timezone.utc) >= current:
            candidate = repeated
        else:
            candidate += timedelta(days=1)
    return _bounded_reset(candidate, current)


# A provider that prints ``reset at 2026-10-17 06:35:11`` names a wall-clock
# time and NO zone (NF-2026-01586, GLM code 1308).  ASSUMPTION: the westernmost
# civil offset, UTC-12:00, which is the LATEST instant that wall time can
# denote, so a route circuit opened until that reset is never re-admitted
# before the provider could really have reset -- only (at most ~26 h) after.
# A stamp that is not a real calendar time names no instant and stays ``None``.
NAIVE_RESET_ASSUMED_UTC_OFFSET = timedelta(hours=-12)
_RESET_AT_NAIVE_RE = re.compile(
    r"resets?(?:\s+at)?\s+(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})(?![0-9TZ:.+-])",
    re.IGNORECASE,
)
# Provider machine code 1308 is GLM's "Usage limit reached for <window>" quota.
_USAGE_LIMIT_CODE_RE = re.compile(r'"code"\s*:\s*"?1308"?(?![0-9])')


def _names_quota(normalized: str) -> bool:
    """True when normalised provider text names a usage-quota exhaustion."""

    return any(token in normalized for token in _QUOTA_TOKENS) or bool(
        _USAGE_LIMIT_CODE_RE.search(normalized)
    )


def _naive_reset_at(text: str) -> str | None:
    """Resolve a zone-less ``reset at YYYY-MM-DD HH:MM:SS`` to UTC, else ``None``."""

    match = _RESET_AT_NAIVE_RE.search(text)
    if match is None:
        return None
    try:
        wall = datetime.strptime(
            f"{match.group(1)} {match.group(2)}", "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return None
    local = wall.replace(tzinfo=timezone(NAIVE_RESET_ASSUMED_UTC_OFFSET))
    return local.astimezone(timezone.utc).isoformat()


def _reset_window(
    text: str, now: datetime | None = None
) -> tuple[int | None, str | None]:
    """Extract a reported reset window: ``(retry_after_seconds, reset_at)``."""

    retry_after: int | None = None
    reset_at: str | None = None
    after = _RETRY_AFTER_RE.search(text)
    if after:
        retry_after = int(after.group(1))
    if retry_after is None:
        reset_in = _RESET_IN_RE.search(text)
        if reset_in:
            retry_after = int(reset_in.group(1))
    reset = _RESET_AT_RE.search(text)
    if reset:
        reset_at = reset.group(1)
    else:
        reset_at = _naive_reset_at(text) or _wall_clock_reset_at(text, now)
    return retry_after, reset_at


def _refusal_kind(lowered: str, status_code: int | None) -> str | None:
    """Name the refusal shape from the provider's body, or ``None`` if none.

    Body-derived signals are authoritative: the provider's own words name the
    cause, so they are checked first and BEAT the status code -- an
    ``insufficient_balance`` body is a dead account even when the status is 429,
    because the body is more specific than the status.  Balance is checked before
    quota and rate for the same reason a dead account must never be reported as a
    recoverable wait.  The HTTP status code is only a fallback, and 401/403 alone
    is deliberately NOT allowed to name ``credential_rejected`` -- a dead key, an
    expired token and a transient rate/quota condition are indistinguishable from
    a bare 401, so such a refusal is reported as ``cause_not_distinguished``
    rather than guessed (NF-2026-00326).  Token matching runs on ``_``/``-``
    normalised text so a machine error code matches the same token as its prose
    form (NF-2026-00275 rework).
    """

    normalized = _normalize_cause_text(lowered)
    if "session limit" in normalized:
        return REFUSAL_SESSION_LIMIT
    if any(token in normalized for token in _BALANCE_TOKENS):
        return REFUSAL_BALANCE_EXHAUSTED
    if _names_quota(normalized):
        return REFUSAL_QUOTA_EXHAUSTED
    if any(token in normalized for token in _RATE_TOKENS):
        return REFUSAL_RATE_LIMITED
    if any(token in normalized for token in _CREDENTIAL_TOKENS):
        return REFUSAL_CREDENTIAL_REJECTED
    if any(token in normalized for token in _UNAVAILABLE_TOKENS):
        return REFUSAL_PROVIDER_UNAVAILABLE
    # Status-code fallbacks, used only where the body named no cause.  Every
    # provider-owned refusal status resolves through the shared status map, so a
    # status the detector forwards can never fall through to ``worker_failed``.
    if status_code in (500, 502, 503, 529):
        return REFUSAL_PROVIDER_UNAVAILABLE
    if status_code in _STATUS_REFUSAL_KIND:
        return _STATUS_REFUSAL_KIND[status_code]
    return None


def classify_provider_outcome(
    *,
    exit_code: int,
    message: str = "",
    stderr: str = "",
    machine_code: str = "",
    now: datetime | None = None,
    reset_text: str = "",
) -> dict[str, Any]:
    """Classify a worker exit as provider refusal, worker crash, or clean exit.

    ``message``/``stderr`` are the provider's own text; both are carried
    verbatim (bounded) as ``provider_message`` so an operator sees the real
    reason.  A refusal is distinct from a crash: a dead balance, an expired
    credential and a genuine ``ZeroDivisionError`` no longer collapse into one
    ``worker_failed`` verdict.  An exhausted-quota / session-limit / rate-limit
    refusal is ``recoverable`` and carries the reset window it reported
    (``retry_after_seconds`` / ``reset_at``); ``reset_reported`` is False when
    the provider named no window, so a caller must not retry without a bound.
    A wall-clock ``resets 2:40am (Asia/Tbilisi)`` window resolves, against
    ``now`` (default: the current UTC time), to the next such instant.
    """

    parts = [part for part in (str(message or ""), str(stderr or "")) if part]
    text = "\n".join(parts)
    lowered = text.lower()
    provider_message = text[:1000]
    try:
        code = int(exit_code)
    except (TypeError, ValueError):
        code = 1

    if code == 0:
        return {
            "schema_id": PROVIDER_OUTCOME_SCHEMA_ID,
            "outcome": OUTCOME_OK,
            "refusal": False,
            "refusal_kind": "",
            "recoverable": False,
            "retry_after_seconds": None,
            "reset_at": None,
            "reset_reported": False,
            "provider_message": provider_message,
            "exit_code": code,
            "reason": "worker_exited_zero",
        }

    status_code = _provider_status_code(lowered)
    kind = _refusal_kind(lowered, status_code)
    # NF-2026-00822: this OpenCode/Kilo capacity signal is authoritative only
    # when it arrived through the typed APIError envelope.  Deliberately keep it
    # out of the free-form refusal vocabulary above so model/worker prose cannot
    # forge a route-capacity seal.
    if (
        isinstance(machine_code, str)
        and machine_code.strip().lower()
        == "personal-team-blocked:spending-limit"
    ):
        kind = REFUSAL_BALANCE_EXHAUSTED
    if kind is None:
        return {
            "schema_id": PROVIDER_OUTCOME_SCHEMA_ID,
            "outcome": OUTCOME_WORKER_FAILED,
            "refusal": False,
            "refusal_kind": "",
            "recoverable": False,
            "retry_after_seconds": None,
            "reset_at": None,
            "reset_reported": False,
            "provider_message": provider_message,
            "exit_code": code,
            "status_code": status_code,
            "reason": "worker_process_failure_no_provider_refusal_signal",
        }

    recoverable = (
        kind in _RECOVERABLE_REFUSALS
        and status_code not in _NEVER_RECOVERABLE_STATUSES
    )
    retry_after, reset_at = _reset_window(text, now) if recoverable else (None, None)
    if recoverable and retry_after is None and reset_at is None and reset_text:
        # NF-2026-02498: ``reset_text`` is the provider's terminal ``result`` prose.
        # The refusal and its kind were decided above from the structured status /
        # machine code alone; the prose is read ONLY for the window it reports, and
        # every window it names is bounded to (now, now + MAX_RESET_HORIZON].
        retry_after, reset_at = _reset_window(str(reset_text), now)
        horizon_seconds = MAX_RESET_HORIZON.total_seconds()
        if retry_after is not None and not 0 < retry_after <= horizon_seconds:
            retry_after = None
        if reset_at is not None:
            reset_at = _bounded_iso_reset(reset_at, _reset_clock(now))
            if reset_at is None:
                # An instant outside the window reports no window at all.
                retry_after = None
    reset_reported = recoverable and (retry_after is not None or reset_at is not None)
    if kind == REFUSAL_CAUSE_NOT_DISTINGUISHED:
        # A bare 401/403: name the status and say explicitly that the response
        # did not distinguish authentication from quota or rate limiting, rather
        # than picking one of them as if it were established (NF-2026-00326).
        reason = (
            f"provider_refused:http_status={status_code}"
            ":cause_not_distinguished_by_response"
        )
    elif kind == REFUSAL_CREDENTIAL_REJECTED:
        reason = "provider_refused_credential_rejected_needs_new_credential"
    elif recoverable and reset_reported:
        reason = f"provider_refused_{kind}_recoverable_after_reported_window"
    elif recoverable:
        reason = f"provider_refused_{kind}_recoverable_but_reset_window_unreported"
    else:
        reason = f"provider_refused_{kind}"
    return {
        "schema_id": PROVIDER_OUTCOME_SCHEMA_ID,
        "outcome": OUTCOME_PROVIDER_REFUSED,
        "refusal": True,
        "refusal_kind": kind,
        "recoverable": bool(recoverable),
        "retry_after_seconds": retry_after,
        "reset_at": reset_at,
        "reset_reported": bool(reset_reported),
        "provider_message": provider_message,
        "exit_code": code,
        "status_code": status_code,
        "reason": reason,
        # NF-2026-00793: a rejected credential (e.g. an expired Claude CLI
        # OAuth token) is never retried on the same route; the operator must
        # re-authenticate, and the outcome says so in one closed token.
        **(
            {"remediation": REMEDIATION_REAUTHENTICATION_REQUIRED}
            if kind == REFUSAL_CREDENTIAL_REJECTED
            else {}
        ),
    }


# --- reasoning-effort wiring ------------------------------------------------
# Verified provider spellings for reasoning-effort controls.  Each ladder is
# the route's OWN declared key names (consumed through
# ``reasoning_policy.RouteCapability``).  A key is emitted on a command only
# when the canonical decision status is APPLIED, so a non-applied decision can
# never place a control flag on the argv, and the plan receipt records
# ``flag_emitted`` truthfully instead of claiming an applied value.
_ROUTE_EFFORT_KEYS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        ROUTE_FAMILY_CODEX_CLI: ("minimal", "low", "medium", "high", "xhigh"),
    }
)


# Verified maximum context windows (tokens) per canonical model id, mirroring
# the canonical workforce catalog's declared ``max_context_tokens`` route
# capability (the seed rows in ``workforce_catalog``).  These are used only to
# report ``context_capacity`` truthfully; a task card's token budget is a spend
# cap and is never conflated with them.  An unknown model yields ``None``.
_VERIFIED_CONTEXT_CAPACITY: Mapping[str, int] = MappingProxyType(
    {
        "claude-opus-5-5": 1_000_000,
        "claude-sonnet-5-5": 1_000_000,
        "claude-haiku-5-5": 200_000,
        "gpt-5.5": 921_000,
    }
)


# Canonical workforce model aliases.  The workforce catalog names Claude models
# by their short ``model`` field (``opus``/``sonnet``/``haiku``/``fable``) while
# the canonical workforce table and every CLI ``--model`` spelling use the full
# id.  A Claude Code alias is not guaranteed to resolve to the newest model of
# its family, so the hub pins: each alias maps to the explicit id
# ``cli_model_discovery.CLAUDE_CLI_PINNED_MODELS`` owns, and each legacy
# canonical id an older card or catalog row may still carry upgrades to its
# family's pinned id.  ``process_launcher`` normalizes a claude_cli pin through
# this map too; this resolver is robust to whichever verified spelling
# reaches it -- and still fails closed on anything else.
_WORKFORCE_MODEL_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        **cli_model_discovery.CLAUDE_CLI_PINNED_MODELS,
        "claude-opus-5": cli_model_discovery.CLAUDE_CLI_PINNED_MODELS["opus"],
        "claude-sonnet-5": cli_model_discovery.CLAUDE_CLI_PINNED_MODELS["sonnet"],
        "claude-haiku-4.5": cli_model_discovery.CLAUDE_CLI_PINNED_MODELS["haiku"],
    }
)


def _canonical_model_id(model: str | None) -> str:
    """Resolve a verified workforce model spelling to its canonical id."""

    stripped = (model or "").strip().lower()
    return _WORKFORCE_MODEL_ALIASES.get(stripped, stripped)


def _claude_cli_model_id(model: str | None) -> str:
    """Map a verified workforce model spelling to Claude Code's CLI ``--model``.

    A Claude Code alias is not guaranteed to be the newest model of its
    family, so the hub never passes one: a bare alias or a legacy canonical
    Claude id both resolve to the explicit id the hub pins for that family;
    any other explicit id passes through unchanged.
    """

    return _canonical_model_id(model)


# Claude Code advisor: a stronger model a claude_cli worker may consult
# mid-task through ``--advisor <alias>``.  The owner picks it with the VS Code
# setting ``aiworkhub.claudeAdvisorModel``; the extension writes the choice to
# the CANONICAL repository's host-local (git-ignored)
# ``.aiworkhub/config/claude_advisor.json`` and every worker launch re-reads
# it, so a change needs neither an MCP restart nor a window reload.
CLAUDE_ADVISOR_SETTING_SCHEMA_ID = "aiworkhub.claude_advisor_setting.v1"
CLAUDE_ADVISOR_SETTING_PATH: tuple[str, ...] = (".aiworkhub", "config", "claude_advisor.json")
CLAUDE_ADVISOR_SETTING_MAX_BYTES = 4096
CLAUDE_ADVISOR_CHOICES: tuple[str, ...] = ("off", "opus", "sonnet")
CLAUDE_ADVISOR_APPLIED_PREFIX = "advisor_applied:"
CLAUDE_ADVISOR_SKIPPED_PREFIX = "advisor_skipped:"
# Claude Code's advisor kill switch.  ``claude_advisor_worker_env`` keeps it at
# "1" in a claude_cli worker launch env unless the worker's plan applied an
# advisor, so an owner-level ``advisorModel`` (``~/.claude/settings.json`` or a
# project settings file) never reaches a worker its plan gave no advisor.
CLAUDE_ADVISOR_DISABLE_ENV = "CLAUDE_CODE_DISABLE_ADVISOR_TOOL"
# The API accepts an advisor only when it is at least as capable as the
# executor.  Rank by the family token of the canonical ``claude-<family>-*`` id.
_CLAUDE_FAMILY_RANK: Mapping[str, int] = MappingProxyType(
    {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4, "mythos": 4}
)
_CLAUDE_FAMILY_RE = re.compile(r"^claude-([a-z]+)-")


def read_claude_advisor_setting(canonical_repo: PathValue | None) -> str:
    """Return the owner's advisor choice: ``off``, ``opus`` or ``sonnet``.

    ``canonical_repo`` is the verified canonical repository root the
    coordinator already holds, and the file is read from that root only --
    never from a worker worktree or its cwd, and never from a root derived
    from git metadata (a ``.git`` file, gitdir or commondir) a worker can
    write.  No root, or a missing, unreadable, oversized or malformed file,
    is ``off``.
    """

    if canonical_repo is None:
        return "off"
    try:
        setting_path = Path(canonical_repo).joinpath(*CLAUDE_ADVISOR_SETTING_PATH)
        with setting_path.open("rb") as handle:
            raw = handle.read(CLAUDE_ADVISOR_SETTING_MAX_BYTES + 1)
        if len(raw) > CLAUDE_ADVISOR_SETTING_MAX_BYTES:
            return "off"
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, RecursionError, TypeError, ValueError):
        return "off"
    if not isinstance(payload, dict) or payload.get("schema_id") != CLAUDE_ADVISOR_SETTING_SCHEMA_ID:
        return "off"
    model = payload.get("model")
    return model if isinstance(model, str) and model in CLAUDE_ADVISOR_CHOICES else "off"


def claude_advisor_decision(setting: str, model: str | None) -> tuple[str | None, str]:
    """Pure advisor decision for one claude_cli worker: ``(alias, status)``.

    ``alias`` is the ``--advisor`` value, or None.  ``status`` is
    ``advisor_off``, ``advisor_applied:<alias>`` or
    ``advisor_skipped:<reason>``: an unknown executor model fails closed
    (``executor_model_unknown``) and an advisor ranked below the executor is
    refused (``advisor_weaker_than_executor``) -- recorded, never dropped.
    """

    if setting == "off" or setting not in CLAUDE_ADVISOR_CHOICES:
        return None, "advisor_off"
    family = _CLAUDE_FAMILY_RE.match(_canonical_model_id(model))
    executor_rank = _CLAUDE_FAMILY_RANK.get(family.group(1)) if family else None
    if executor_rank is None:
        return None, CLAUDE_ADVISOR_SKIPPED_PREFIX + "executor_model_unknown"
    if _CLAUDE_FAMILY_RANK[setting] < executor_rank:
        return None, CLAUDE_ADVISOR_SKIPPED_PREFIX + "advisor_weaker_than_executor"
    return setting, CLAUDE_ADVISOR_APPLIED_PREFIX + setting


# Where a claude_cli worker's executor model came from (NF-2026-01094), in
# precedence order; ``unresolved`` means nothing was pinned and the CLI's own
# account default would run -- a model the hub never guesses.
CLAUDE_EXECUTOR_MODEL_SOURCES: tuple[str, ...] = ("launch", "card", "route_default")
CLAUDE_EXECUTOR_MODEL_UNRESOLVED = "unresolved"


def resolve_claude_executor_model(
    explicit: object, *, card_model: object = None, route_default: object = None
) -> tuple[str | None, str]:
    """Pure executor-model precedence for one claude_cli worker: ``(model, source)``.

    The explicit launch ``model`` wins, then a model the card records, then
    the workforce route/catalog default pinned for the claude_cli adapter.
    Only a nonempty, NUL-free string counts.  When none resolves the result
    is ``(None, "unresolved")``: no ``--model`` is emitted and the advisor
    decision keeps failing closed with ``executor_model_unknown``.
    """

    for source, candidate in zip(
        CLAUDE_EXECUTOR_MODEL_SOURCES, (explicit, card_model, route_default)
    ):
        if isinstance(candidate, str) and candidate.strip() and "\x00" not in candidate:
            return candidate.strip(), source
    return None, CLAUDE_EXECUTOR_MODEL_UNRESOLVED


def _claude_advisor_argv_alias(argv: object) -> str | None:
    """The alias of the one ``--advisor <alias>`` pair ``argv`` carries, else None."""

    tokens = list(argv) if isinstance(argv, (list, tuple)) else []
    if tokens.count("--advisor") != 1:
        return None
    index = tokens.index("--advisor") + 1
    alias = tokens[index] if index < len(tokens) else None
    return alias if alias != "off" and alias in CLAUDE_ADVISOR_CHOICES else None


@dataclass(frozen=True, slots=True)
class ClaudeAdvisorReplay:
    """The advisor evidence of a recorded claude_cli argv a relaunch replays.

    The auth-retry relaunch holds no plan object, only the argv that runs
    again, so that argv is its whole evidence: ``advisor_status`` is
    ``advisor_applied:<alias>`` only when it carries one ``--advisor <alias>``.
    """

    advisor_status: str | None
    argv: tuple[str, ...]


def claude_advisor_replay(argv: Sequence[str]) -> ClaudeAdvisorReplay:
    """The :class:`ClaudeAdvisorReplay` of replaying ``argv`` verbatim."""

    tokens = tuple(argv)
    alias = _claude_advisor_argv_alias(tokens)
    status = None if alias is None else CLAUDE_ADVISOR_APPLIED_PREFIX + alias
    return ClaudeAdvisorReplay(advisor_status=status, argv=tokens)


def claude_advisor_worker_env(adapter_id: str, plan: object = None) -> dict[str, str]:
    """Claude Code's advisor kill switch for one worker launch env, from its plan.

    ``plan`` is the worker's own :class:`RuntimeAdapterPlan` -- whose
    ``build_runtime_command`` decision is the single source -- or the
    :class:`ClaudeAdvisorReplay` of the argv a relaunch replays.  A claude_cli
    env carries ``CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`` unless that decision is
    ``advisor_applied:<alias>`` AND the plan's argv actually carries
    ``--advisor <alias>``: an off or skipped decision, no plan, or evidence
    that disagrees keeps the switch.  The setting file is never read here, so
    the env can never disagree with the argv that runs.  Any other adapter
    gets nothing.
    """

    if adapter_id != "claude_cli":
        return {}
    alias = _claude_advisor_argv_alias(getattr(plan, "argv", None))
    status = getattr(plan, "advisor_status", None)
    if alias is not None and status == CLAUDE_ADVISOR_APPLIED_PREFIX + alias:
        return {}
    return {CLAUDE_ADVISOR_DISABLE_ENV: "1"}


# Claude CLI's documented ``--effort`` ladder.  The pinned Opus and Sonnet 5.5
# models attest the full rungs up to ``max``, so a MAXIMUM profile maps to
# ``max`` instead of silently downgrading to ``high``.  The pinned Haiku 5.5
# attests only ``low``/``medium``/``high``, and any unverified model (Fable
# included) attests nothing (fail closed) so no effort flag is ever emitted
# without model-specific evidence.
_CLAUDE_EFFORT_FULL: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_CLAUDE_MAX_EFFORT_MODELS: frozenset[str] = frozenset(
    ("claude-opus-5-5", "claude-sonnet-5-5")
)


def _claude_effort_keys(model: str | None) -> tuple[str, ...]:
    """Verified Claude ``--effort`` ladder for one canonical model id.

    Accepts the canonical id (``claude-opus-5-5``), a verified workforce alias
    (``opus``) or a legacy id (``claude-opus-5``) and resolves it through
    ``_canonical_model_id``.
    """

    canonical = _canonical_model_id(model)
    if canonical in _CLAUDE_MAX_EFFORT_MODELS:
        return _CLAUDE_EFFORT_FULL
    if canonical == "claude-haiku-5-5":
        return ("low", "medium", "high")
    return ()


def route_reasoning_capability(
    adapter_id: str,
    model: str | None = None,
) -> reasoning_policy.RouteCapability | None:
    """Declared reasoning-effort capability for one adapter, or ``None``.

    Only the Claude and Codex CLI routes declare a selectable effort ladder.
    Claude's ladder is model-aware: a Claude-5 model selects its verified
    ceiling (``max``) for MAXIMUM, a standard-tier model selects ``high``, and
    an unverified model yields no ladder (fail closed).  OpenCode's
    ``--variant`` is not a rankable effort ladder, so it declares none.  Editor
    bridges and Copilot-BYOK routes also return ``None``: they expose no
    verified effort control, so no decision can be applied.
    """

    family = route_family(adapter_id)
    if family == ROUTE_FAMILY_CLAUDE_CLI:
        keys = _claude_effort_keys(model)
    else:
        keys = _ROUTE_EFFORT_KEYS.get(family)
    if not keys:
        return None
    return reasoning_policy.RouteCapability(
        route_id=adapter_id,
        provider_family=reasoning_policy.provider_family_for_route(adapter_id),
        supports_effort_control=True,
        effort_keys=keys,
    )


def _effort_flag_tokens(adapter_id: str, applied_key: str) -> list[str]:
    """Verified argv tokens that apply one applied effort key to a route.

    The spellings are the providers' own documented CLI surfaces: Claude
    ``--effort`` and Codex ``-c model_reasoning_effort="..."`` (a TOML value
    quote).  Callers must only invoke this with a decision whose status is
    APPLIED; any other route returns no tokens.
    """

    if adapter_id == "claude_cli":
        return ["--effort", applied_key]
    if adapter_id == "codex_cli":
        return ["-c", f'model_reasoning_effort="{applied_key}"']
    return []


_RISK_TIER_BY_CARD: Mapping[str, reasoning_policy.RiskTier] = MappingProxyType(
    {
        "low": reasoning_policy.RiskTier.LOW,
        "medium": reasoning_policy.RiskTier.MEDIUM,
        "high": reasoning_policy.RiskTier.HIGH,
        "critical": reasoning_policy.RiskTier.CRITICAL,
    }
)


def _coerce_risk_tier(value: Any) -> reasoning_policy.RiskTier:
    if not isinstance(value, str):
        return reasoning_policy.RiskTier.MEDIUM
    return _RISK_TIER_BY_CARD.get(
        value.strip().lower(), reasoning_policy.RiskTier.MEDIUM
    )


_DIFFICULTY_BY_CARD: Mapping[str, reasoning_policy.Difficulty] = MappingProxyType(
    {
        "bounded": reasoning_policy.Difficulty.BOUNDED,
        "standard": reasoning_policy.Difficulty.STANDARD,
        "complex": reasoning_policy.Difficulty.COMPLEX,
    }
)


def _coerce_difficulty(value: Any) -> reasoning_policy.Difficulty | None:
    """The difficulty a card declared, or ``None`` when it declared none.

    Unlike risk there is no default to fall back to here: an absent or unknown
    value must stay distinguishable from a declared ``standard`` so the caller
    can apply the undeclared-card rule instead.
    """
    if not isinstance(value, str):
        return None
    return _DIFFICULTY_BY_CARD.get(value.strip().lower())


def _coerce_work_kind(value: Any, *, is_reviewer: bool) -> reasoning_policy.WorkKind:
    normalized = value.strip().lower() if isinstance(value, str) else ""
    if normalized == "security":
        return reasoning_policy.WorkKind.SECURITY
    if normalized == "architecture":
        return reasoning_policy.WorkKind.ARCHITECTURE
    if is_reviewer:
        return reasoning_policy.WorkKind.CORRECTNESS_REVIEW
    return reasoning_policy.WorkKind.REPOSITORY_CODING


def _derive_reasoning_request(
    adapter_id: str,
    card: Mapping[str, Any],
    *,
    is_reviewer: bool,
    target_card: Mapping[str, Any] | None = None,
    lens: str | None = None,
) -> reasoning_policy.EffortRequest:
    """Derive the canonical effort request from a real task card.

    The card vocabulary differs from the policy vocabulary: a card carries
    ``risk_tier``, ``work_kind`` and an optional declared ``difficulty`` but no
    ``role``.  Role is derived from whether this is a quality-review launch, and
    the provider family is the route's own family.  A declared, valid card
    difficulty wins, also on a rework card; only an undeclared card keeps the
    older rule of COMPLEX when it declares a rework predecessor and STANDARD
    otherwise.

    A reviewer launch is shaped by the card under review, never by the
    reviewer card (whose risk tier is derived low and whose difficulty is
    undeclared): risk tier, work kind and difficulty come from ``target_card``
    and the lens is passed through.  A reviewer launch whose target card is
    unknown fails closed to a high-risk target, which selects HIGH and never
    MAXIMUM.
    """

    source: Mapping[str, Any] = card
    if is_reviewer:
        source = target_card if isinstance(target_card, Mapping) else {}
    difficulty = _coerce_difficulty(source.get("difficulty"))
    if difficulty is None:
        difficulty = (
            reasoning_policy.Difficulty.COMPLEX
            if isinstance(source.get("rework_predecessor"), Mapping)
            else reasoning_policy.Difficulty.STANDARD
        )
    if is_reviewer and not isinstance(target_card, Mapping):
        risk_tier = reasoning_policy.RiskTier.HIGH
    else:
        risk_tier = _coerce_risk_tier(source.get("risk_tier"))
    work_kind = _coerce_work_kind(source.get("work_kind"), is_reviewer=is_reviewer)
    return reasoning_policy.EffortRequest(
        role=(
            reasoning_policy.TaskRole.REVIEWER
            if is_reviewer
            else reasoning_policy.TaskRole.IMPLEMENTER
        ),
        risk_tier=risk_tier,
        work_kind=work_kind,
        difficulty=difficulty,
        provider_family=reasoning_policy.provider_family_for_route(adapter_id),
        review_lens=(str(lens).strip().lower() or None) if is_reviewer and lens else None,
    )


def resolve_adapter_reasoning(
    adapter_id: str,
    card: Mapping[str, Any],
    *,
    is_reviewer: bool = False,
    model: str | None = None,
    target_card: Mapping[str, Any] | None = None,
    lens: str | None = None,
) -> reasoning_policy.ReasoningDecision | None:
    """Derive the canonical effort decision for one adapter launch.

    A route with no verified effort control yields ``None`` (nothing to apply).
    Claude's capability is model-aware, so ``model`` (the canonical workforce
    model id) selects the verified ladder; an unverified model fails closed to
    ``None``.  Otherwise the decision is the pure
    :func:`reasoning_policy.resolve_reasoning_effort` result for the request
    derived from ``card`` (or, for a reviewer, ``target_card`` and ``lens``)
    against the route's declared capability.
    """

    capability = route_reasoning_capability(adapter_id, model)
    if capability is None:
        return None
    request = _derive_reasoning_request(
        adapter_id,
        card,
        is_reviewer=is_reviewer,
        target_card=target_card,
        lens=lens,
    )
    return reasoning_policy.resolve_reasoning_effort(request, capability)


def unsupported_reasoning_receipt(
    adapter_id: str,
    card: Mapping[str, Any],
    *,
    is_reviewer: bool = False,
    target_card: Mapping[str, Any] | None = None,
    lens: str | None = None,
    context_capacity: int | None = None,
) -> dict[str, Any]:
    """Informational receipt for a route that has no verified effort control.

    Display-only: it reports the canonical profile the task deserves while
    stating truthfully that no control was applied or emitted.
    """

    request = _derive_reasoning_request(
        adapter_id,
        card,
        is_reviewer=is_reviewer,
        target_card=target_card,
        lens=lens,
    )
    decision = reasoning_policy.resolve_reasoning_effort(request, None)
    return {
        "applied": False,
        "flag_emitted": False,
        "status": reasoning_policy.ControlStatus.UNSUPPORTED.value,
        "profile": decision.profile.value,
        "applied_key": None,
        "provider_family": decision.request.provider_family.value,
        "difficulty": decision.request.difficulty.value,
        "context_capacity": context_capacity,
    }


def resolve_context_capacity(
    adapter_id: str,
    model: str | None = None,
) -> int | None:
    """Verified route-declared context window, or ``None`` when unknown.

    Reads the declared maximum context capacity (``max_context_tokens``) for the
    canonical model id, resolving a verified workforce alias (``opus``) through
    ``_canonical_model_id``.  A task card's ``token_budget.cap_tokens`` is a
    spend cap, not a context window, and is deliberately never used here.  An
    unverified model yields ``None`` -- never an estimate -- and callers must
    not pad the prompt toward this value.
    """

    family = route_family(adapter_id)
    if family not in (ROUTE_FAMILY_CLAUDE_CLI, ROUTE_FAMILY_CODEX_CLI):
        return None
    return _VERIFIED_CONTEXT_CAPACITY.get(_canonical_model_id(model))


def probe_release(
    executable: str,
    *,
    args: Sequence[str] = ("--version",),
    limit: int = 4096,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Bounded cross-platform release probe for one CLI executable.

    Runs ``executable args`` and drains BOTH stdout and stderr to a combined
    ``limit + 1`` byte cap using two reader threads -- never a selector on the
    anonymous child pipes -- so a fast-exit child is fully drained before its
    pipes close and a talkative one cannot grow memory without bound.  The child
    is always waited and its handles closed (deterministic cleanup, no temp
    files).  A spawn failure, timeout, combined-output overflow, or non-zero
    exit all return an evidence-free result with an empty ``release``.
    """

    import subprocess
    import threading

    result: dict[str, Any] = {
        "ok": False,
        "status": "spawn_failed",
        "release": "",
        "returncode": None,
    }
    try:
        proc = subprocess.Popen(
            [executable, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return result

    chunks: list[bytes] = []
    total = 0
    overflow = False
    lock = threading.Lock()

    def drain(stream: Any) -> None:
        nonlocal total, overflow
        while True:
            try:
                piece = stream.read(4096)
            except OSError:
                piece = b""
            if not piece:
                return
            with lock:
                if overflow:
                    continue
                remaining = (limit + 1) - total
                if remaining <= 0:
                    overflow = True
                    continue
                if len(piece) <= remaining:
                    total += len(piece)
                    chunks.append(piece)
                else:
                    total = limit + 1
                    chunks.append(piece[:remaining])
                    overflow = True

    stdout_reader = threading.Thread(target=drain, args=(proc.stdout,), daemon=True)
    stderr_reader = threading.Thread(target=drain, args=(proc.stderr,), daemon=True)
    stdout_reader.start()
    stderr_reader.start()

    try:
        returncode = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        stdout_reader.join(timeout=2.0)
        stderr_reader.join(timeout=2.0)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        return {"ok": False, "status": "timeout", "release": "", "returncode": None}
    stdout_reader.join(timeout=2.0)
    stderr_reader.join(timeout=2.0)
    if proc.stdout is not None:
        proc.stdout.close()
    if proc.stderr is not None:
        proc.stderr.close()

    if overflow:
        return {
            "ok": False,
            "status": "overflow",
            "release": "",
            "returncode": returncode,
        }
    if returncode != 0:
        return {
            "ok": False,
            "status": "nonzero_exit",
            "release": "",
            "returncode": returncode,
        }
    release = b"".join(chunks).decode("utf-8", errors="replace")
    return {
        "ok": True,
        "status": "ok",
        "release": release,
        "returncode": returncode,
    }


__all__ = [
    "ADAPTER_EXECUTABLES",
    "DEEPSEEK_COPILOT_ADAPTER",
    "DEEPSEEK_VSCODE_LM_ADAPTER",
    "DEEPSEEK_DEFAULT_MODEL",
    "DEEPSEEK_SECRET_ENV_VAR",
    "DEEPSEEK_SUPPORTED_MODELS",
    "GLM_COPILOT_ADAPTER",
    "GLM_VSCODE_LM_ADAPTER",
    "GLM_DEFAULT_MODEL",
    "GLM_COLD_START_FALLBACK_MODEL",
    "GLM_SECRET_ENV_VAR",
    "GLM_SUPPORTED_MODELS",
    "GROK_KILO_ADAPTER",
    "GROK_KILO_DEFAULT_MODEL",
    "GROK_KILO_SUPPORTED_MODELS",
    "ROUTE_FAMILY_CLAUDE_CLI",
    "ROUTE_FAMILY_CODEX_CLI",
    "ROUTE_FAMILY_COPILOT_BYOK_CLI",
    "ROUTE_FAMILY_EDITOR_VSCODE_LM",
    "ROUTE_FAMILY_KILO_XAI_CLI",
    "ROUTE_FAMILY_UNKNOWN",
    "route_family",
    "route_reasoning_capability",
    "resolve_adapter_reasoning",
    "resolve_context_capacity",
    "probe_release",
    "EDITOR_NONCALLABLE_VENDORS",
    "EDITOR_NONCALLABLE_ID_PREFIXES",
    "EDITOR_REQUESTED_MODEL_RE",
    "editor_requested_name_ok",
    "editor_model_is_callable",
    "discover_callable_model_names",
    "LOCAL_ADAPTERS",
    "MANUAL_ONLY_ADAPTERS",
    "SUPPORTED_ADAPTERS",
    "VSCODE_LM_ADAPTER",
    "ExecutableResolution",
    "RuntimeAdapterPlan",
    "PROVIDER_OUTCOME_SCHEMA_ID",
    "OUTCOME_OK",
    "OUTCOME_PROVIDER_REFUSED",
    "OUTCOME_WORKER_FAILED",
    "REFUSAL_SESSION_LIMIT",
    "REFUSAL_QUOTA_EXHAUSTED",
    "REFUSAL_BALANCE_EXHAUSTED",
    "REFUSAL_RATE_LIMITED",
    "REFUSAL_CREDENTIAL_REJECTED",
    "REFUSAL_PROVIDER_UNAVAILABLE",
    "REFUSAL_CAUSE_NOT_DISTINGUISHED",
    "PROVIDER_REFUSAL_STATUSES",
    "build_adapter_command",
    "build_runtime_command",
    "classify_provider_outcome",
    "provider_body_names_cause",
    "inject_worker_mcp_config",
    "resolve_deepseek_model",
    "resolve_executable",
    "resolve_glm_model",
    "resolve_grok_kilo_model",
]
