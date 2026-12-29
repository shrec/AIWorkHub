"""Coordinator-run host validation stage on a FULL candidate tree (NF-2026-02240).

Opt-in per card through two fields; a card carrying neither never reaches any
work below and behaves exactly as before:

* ``host_commands`` -- argv lists, each accepted only when the declared
  validation-command parser reads it back unchanged;
* ``host_sweep`` -- ``{"tests": [pytest node ids or files], "processes": N}``.

Under the hub resource ``cpu_heavy`` (FIFO, runtime DB) the stage builds the
full candidate tree with ``worker_workspace.create_combined_validation_workspace``
(whole HEAD tree + canonical delta + the sealed candidate overlay) and runs
``workspace_prepare``; runs ``host_commands`` in order, stopping at the first
failure; joins files those commands created or changed inside
``allowed_writes`` to the sealed candidate (hashes re-recorded with an audit
event) and only reports the ones outside it; then runs the sweep sharded over N
processes, N bounded by the observed core count with 25% headroom. A failing
shard is judged by the existing suite_vs_base owner against the pinned base, so
a test that is red on base too is not a candidate failure.

Every command and sweep shard runs with the argv/env the card validation lane
builds (``validation_command``): the same interpreter resolution, ``-P``,
``PYTHONPATH`` rooted in the candidate tree and a pytest basetemp inside it.

Accept never blocks on the stage: without a final result it starts the stage
under an exclusive running marker -- in a detached child that outlives the
accepting process (NF-2026-02666) -- and refuses with
``host_validation_pending``; a stage whose process keeps dying without a
result is refused by name after a bounded number of attempts
(``host_validation_stage_never_completed``). The result is one JSON file per request; ``error``
(transient) is re-run by the next accept, ``failed`` is final for the stage
implementation that wrote it (``implementation_digest``) on the canonical base
it ran against (``canonical_base_digest`` of the selected test inputs,
NF-2026-01129); a result stamped by another implementation or computed on
another base is renamed aside and re-run. NF-2026-02766: a result another
runtime version wrote on a compatible ``STAGE_SCHEMA_VERSION`` with the same
tree digests is adopted, anything else it wrote is refused by name
(``host_stage_version_skew:<theirs>:<ours>``) and re-run. The review
packet shows it as its own section, accept refuses anything but ``passed``,
and the ready tree stays for ``aiworkhub_manager_candidate_tree``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace as _dc_replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from . import hub_resource_queue, platform_io, validation_failure_markers

RESULT_SCHEMA_ID = "aiworkhub.host_validation_stage.v1"
SECTION_SCHEMA_ID = "aiworkhub.host_validation_section.v1"
TREE_SCHEMA_ID = "aiworkhub.host_candidate_tree.v1"
RESEAL_SCHEMA_ID = "aiworkhub.host_stage_generated_join.v1"
GENERATED_JOINED_EVENT = "host_stage_generated_joined"
GENERATED_REVERTED_EVENT = "host_stage_generated_join_reverted"
PENDING_REFUSAL = "host_validation_pending"
ERROR_REFUSAL = "host_validation_error"
# ``accept_step`` refuses the FIRST accept with ``host_validation_pending`` while it starts the
# background host validation; every caller that must reach a final answer waits that out with
# ``wait_out_host_pending``. The wait stays below the auto-accept lane's ATTEMPT_STALE_SECONDS
# (1800) so its running row is never reclaimed as interrupted mid-wait.
HOST_PENDING_WAIT_SECONDS = 1500
HOST_PENDING_POLL_SECONDS = 15
REASON_HOST_PENDING_TIMEOUT = "host_validation_pending_timeout"


def pending_refusal(error: Any) -> bool:
    """Whether ``error`` only says that the host stage runs: started, or restarted.

    ``accept_step`` answers ``host_stage_version_skew:...`` exactly when it waits
    for, or has just restarted, the stage of another runtime (after an update).
    """

    return str(error or "").partition(":")[0] in (PENDING_REFUSAL, VERSION_SKEW_REFUSAL)


def host_pending(accepted: Any) -> bool:
    """True for the transient refusal ``accept_step`` answers while host validation starts."""

    return (
        isinstance(accepted, Mapping)
        and accepted.get("ok") is not True
        and pending_refusal(accepted.get("error"))
    )


def wait_out_host_pending(
    run: Callable[[], Any],
    *,
    wait_seconds: float = HOST_PENDING_WAIT_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Any:
    """Call ``run`` until its answer is not the host-pending refusal.

    A pending answer is retried every ``HOST_PENDING_POLL_SECONDS`` until a
    non-pending answer (returned unchanged) or the ``wait_seconds`` deadline,
    which answers ``{"ok": False, "error": REASON_HOST_PENDING_TIMEOUT}``.
    An exception from ``run`` propagates to the caller.
    """

    accepted = run()
    if not host_pending(accepted):
        return accepted
    deadline = clock_fn() + wait_seconds
    while host_pending(accepted):
        if clock_fn() >= deadline:
            return {"ok": False, "error": REASON_HOST_PENDING_TIMEOUT}
        sleep_fn(HOST_PENDING_POLL_SECONDS)
        accepted = run()
    return accepted
DISCARD_REFUSED = "discard_refused_outside_root"
HOST_FIELDS = ("host_commands", "host_sweep")
MAX_HOST_COMMANDS = 16
MAX_ARGV_TOKENS = 64
MAX_TOKEN_CHARS = 4096
# NF-2026-01123: whole-token shell operators refused in host_commands (exact equality only).
SHELL_OPERATOR_TOKENS = frozenset(
    {"|", "||", "&", "&&", ";", ">", ">>", "<", "2>", "2>&1", "&>"}
)
MAX_SWEEP_TESTS = 512
MAX_TEST_ID_CHARS = 1024
HEADROOM_FRACTION = 0.25
DEFAULT_RESOURCE_WAIT_SECONDS = 6 * 3600.0
DEFAULT_COMMAND_TIMEOUT_SECONDS = 3600.0
MAX_OUTPUT_TAIL_BYTES = 256 * 1024
SECTION_TAIL_CHARS = 1024
# NF-2026-01006: pytest FAILED/ERROR summary lines kept per row from the full output.
MAX_FAILURE_LINES = 50
MAX_FAILURE_LINE_CHARS = 512
_FAILURE_LINE = re.compile(r"(?:FAILED|ERROR) \S")
# NF-2026-01176: under ``-rs`` (or any -r without f/E) the short summary has no
# FAILED/ERROR line, so failures are also read from the FAILURES/ERRORS banners.
_SECTION_HEADER = re.compile(r"=+ (?P<name>.+?) =+")
_FAILURE_SECTIONS = {"FAILURES": "FAILED", "ERRORS": "ERROR"}
# NF-2026-03071: pytest centres the name in the terminal width, so a long name
# gets a single underscore on each side (``_ test_long_name _``). The name must
# start with neither ``_`` nor a space, so the ``_ _ _ _`` traceback separator
# is never read as a name.
_FAILURE_BANNER = re.compile(r"_+ (?P<name>[^_\s].*?) _+")
_ERROR_BANNER_PREFIX = re.compile(r"ERROR (?:at (?:setup|call|teardown) of |collecting )")
_TRACE_LOCATION = re.compile(r"(?P<path>(?:[A-Za-z]:)?[^\s:]+\.py):\d+:(?:\s|$)")
# NF-2026-03071: a FAILED row's ``failure_excerpt``: the cause lines read from
# the full output (pytest ``E `` lines and error-like lines of any tool), in
# output order and deduplicated, each line and the whole string bounded.
MAX_FAILURE_EXCERPT_CHARS = validation_failure_markers.MAX_EXCERPT_CHARS
MAX_FAILURE_EXCERPT_LINE_CHARS = validation_failure_markers.MAX_EXCERPT_LINE_CHARS
_EXCERPT_READ_BYTES = 64 * 1024
_EXCERPT_PYTEST_LINE = validation_failure_markers.EXCERPT_PYTEST_LINE
_EXCERPT_CAUSE = validation_failure_markers.EXCERPT_CAUSE
# Shown in an accept refusal's ``host_stage`` detail (NF-2026-01176).
MAX_REFUSAL_FAILED_TESTS = 8
MAX_STATE_FILE_BYTES = 8 * 1024 * 1024
MAX_REPORTED_PATHS = 200
MARKER_WRITE_GRACE_SECONDS = 60.0
# NF-2026-02666: the accept-started stage runs in a detached child that owns the
# running marker and outlives the process that answered the accept. A dead
# marker without a result is one failed attempt; after MAX_STAGE_ATTEMPTS of
# them (per implementation, canonical base and correction) accept refuses with
# NEVER_COMPLETED_REFUSAL and the last child stderr tail, never pending forever.
MAX_STAGE_ATTEMPTS = 3
NEVER_COMPLETED_REFUSAL = "host_validation_stage_never_completed"
ATTEMPTS_FILE = "attempts.json"
ATTEMPTS_SCHEMA_ID = "aiworkhub.host_stage_attempts.v1"
LAUNCH_FILE = "launch.json"
LAUNCH_SCHEMA_ID = "aiworkhub.host_stage_launch.v1"
CHILD_LOG_PREFIX = "stage_child."
CHILD_STATUS_FILE = "child_status.json"
MAX_CHILD_LOG_TAIL_BYTES = 2048
REFUSAL_TAIL_CHARS = 120
RESULT_FILE = "result.json"
# NF-2026-01087: result.json is stamped with the stage implementation digest.
DIGEST_FIELD = "implementation_digest"
# NF-2026-01129: result.json is also stamped with the canonical base the stage
# ran against, so a result computed on another base counts as absent and the
# stage re-runs. Input choice (narrowest correct one available at stamp time):
# a digest of the selected test inputs' canonical bytes -- sweep tests,
# env-skip route paths, host-command argv tokens naming an existing canonical
# file, and the conftest.py chain above each -- read from the canonical
# working tree the combined candidate tree is built from. Not the canonical
# HEAD oid: an unrelated canonical commit must not force a re-run, while a
# canonical fix of a selected (neighbour) test must.
BASE_DIGEST_FIELD = "canonical_base_digest"
BASE_DIGEST_SCHEMA = b"aiworkhub.host_stage_canonical_base.v1"
# NF-2026-01159: result.json is also stamped with the ``patch_sha256`` of the
# manager correction the stage applied to its candidate tree (``""`` for none),
# so a failed result never answers an accept carrying another correction.
CORRECTION_DIGEST_FIELD = "manager_correction_digest"
CORRECTION_MISMATCH_REFUSAL = "host_validation_stage_correction_digest_mismatch"
# NF-2026-02557: a ``promotion_merge_conflict`` raised building the candidate
# tree is a FINAL failure ``host_stage_merge_conflict:<path>``, stamped with a
# digest of the canonical bytes of the candidate-changed paths: it re-runs only
# when one of those changes, never on every accept like a transient error.
MERGE_CONFLICT_CODE = "promotion_merge_conflict"
MERGE_CONFLICT_DETAIL = "host_stage_merge_conflict"
CHANGED_DIGEST_FIELD = "canonical_changed_paths_digest"
CHANGED_DIGEST_SCHEMA = b"aiworkhub.host_stage_canonical_changed_paths.v1"
# NF-2026-02766: a detached stage child started by runtime N can outlive an
# upgrade to N+1. result.json, the running marker and launch.json carry the
# stage schema version and the runtime version that wrote them. A record of
# another runtime is adopted only on a compatible schema (a result: with the
# same tree digests), otherwise refused by name
# ``host_stage_version_skew:<theirs>:<ours>`` and the stage restarted; every
# adoption and refusal is recorded in HANDOVER_FILE. An unversioned record
# (written before this change) keeps the rules it had: a result is final only
# while all its existing digest fields match, otherwise it re-runs.
STAGE_SCHEMA_VERSION = 1
COMPATIBLE_STAGE_SCHEMA_VERSIONS = frozenset({STAGE_SCHEMA_VERSION})
SCHEMA_VERSION_FIELD = "stage_schema_version"
RUNTIME_VERSION_FIELD = "runtime_version"
VERSION_SKEW_REFUSAL = "host_stage_version_skew"
STAMP_CURRENT = "current"
STAMP_COMPATIBLE = "compatible"
STAMP_INCOMPATIBLE = "incompatible"
STAMP_UNVERSIONED = "unversioned"
_VERSION_TEXT = re.compile(r"[A-Za-z0-9._+-]{1,64}")
HANDOVER_FILE = "version_handover.json"
HANDOVER_SCHEMA_ID = "aiworkhub.host_stage_version_handover.v1"
MAX_HANDOVER_EVENTS = 16
HANDOVER_RESULT_ADOPTED = "result_adopted"
HANDOVER_RESULT_REFUSED = "result_refused_restarted"
HANDOVER_MARKER_ADOPTED = "running_marker_adopted"
HANDOVER_MARKER_RETIRED = "running_marker_retired_restarted"
HANDOVER_LAUNCH_ADOPTED = "launch_adopted"
HANDOVER_LAUNCH_REFUSED = "launch_refused"
MAX_BASE_INPUT_FILES = 20000
_BASE_WALK_SKIP_DIRS = frozenset({"__pycache__", "node_modules"})
# NF-2026-03059: the importable source tree a selected test reads. Dot
# directories (.git, .aiworkhub, .scratch, .venv) are never walked either.
_SOURCE_WALK_SKIP_DIRS = frozenset({"docs", "venv", "site-packages"})
_SOURCE_SUFFIXES = frozenset({".py", ".pyi", ".pyx", ".pxd"})


def _is_source_module_name(name: str) -> bool:
    """Whether *name* is an importable source file that is not itself a test module."""
    path = Path(name)
    if path.suffix.lower() not in _SOURCE_SUFFIXES:
        return False
    return not (path.stem.startswith("test_") or path.stem.endswith("_test"))
TREE_FILE = "tree.json"
RUNNING_FILE = "running.lock"
# NF-2026-01090: per-command bounded stdout/stderr, ``<stage dir>/logs/<n>.stdout|.stderr``.
LOG_DIR = "logs"
MAX_LOG_SLOTS = 4096
# OS advisory lock serializing every judge-and-remove of RUNNING_FILE.
MARKER_LOCK_FILE = "running.guard"
# Guard only: no per-command scratch lives in the candidate tree any more.
HOST_SCRATCH_DIR = ".aiwh-host-stage"
# Per-command TEMP/TMP/TMPDIR, pytest basetemp and fallback HOME: the
# repository's neutral temp area, ``<repo>/.aiworkhub/temp/<request key>``
# (``neutral_scratch_root``), never inside the candidate tree or
# ``.aiworkhub/runtime``. NF-2026-01081: the request key is
# ``SCRATCH_KEY_CHARS`` lowercase base32 characters of the request id's
# sha256 and each command's TEMP is a 1-2 character leaf under it, so the
# TEMP is ``<repo>`` + 24 characters and a nested AppContainer helper temp
# plus pytest's tmp_path and the private LSP cwd stay under the 258-character
# Windows cwd limit (WinError 267).
SCRATCH_KEY_CHARS = 5
# Per-command leaves are base36 names, first unused wins: 36 single
# characters, then two characters; more than this in one request is refused.
MAX_SCRATCH_LEAVES = 36 + 36 * 36
_LEAF_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
# Pre-NF-2026-01081 layout ``<repo>/.aiworkhub/temp/host_stage/<request_id>``;
# a stage still removes it for its own request id on the way out.
LEGACY_HOST_STAGE_SCRATCH = "host_stage"
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DRIVE = re.compile(r"^[A-Za-z]:")
_SHA256 = re.compile(r"[0-9a-f]{64}")

Row = dict[str, Any]
Runner = Callable[[Sequence[str], Path], Row]


class HostStageError(ValueError):
    """A refused host-stage input or step; ``str(exc)`` is a stable code."""


# NF-2026-02371: card key naming, per host command routed from a canonical
# env-skip, the files that host run must no longer skip.
HOST_ENV_SKIP_PATHS = "host_env_skip_paths"
MAX_ENV_SKIP_ROUTES = 64
# NF-2026-02547: the ``source`` tag of the one route minted from the finalization
# neighbour run's env-skipped tests, where that run's record sits in terminal
# evidence, and the result/section key listing the routed tests.
NEIGHBOUR_ENV_SKIP_SOURCE = "finalization_neighbour"
_NEIGHBOUR_RECORD_PATH = ("quality_gate", "full_validation_snapshot", "neighbour_tests")
NEIGHBOUR_ENV_SKIP_RESULT_KEY = "neighbour_env_skip_paths"


@dataclass(frozen=True)
class HostStageSpec:
    commands: tuple[tuple[str, ...], ...]
    sweep_tests: tuple[str, ...]
    sweep_processes: int
    env_skip_paths: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()
    neighbour_env_skip_paths: tuple[str, ...] = ()


@dataclass
class TreeHandle:
    """One materialized tree: path, build record, delta reader, cleanup, lane runner."""

    path: Path
    record: dict[str, Any]
    changed: Callable[[], Iterable[str]]
    cleanup: Callable[[], None]
    runner: Runner | None = None


@dataclass
class TreeOps:
    build_candidate: Callable[[], TreeHandle]
    build_base: Callable[[], TreeHandle]
    # Removes a tree an earlier run left, from its persisted tree state; a
    # returned code (e.g. DISCARD_REFUSED) means it was skipped and is recorded.
    discard: Callable[[Mapping[str, Any]], str | None] | None = None
    # NF-2026-02557: the sealed candidate-changed paths the candidate tree is
    # built from; a merge-conflict failure is keyed on their canonical bytes.
    candidate_paths: tuple[str, ...] = ()


# --------------------------------------------------------------------------- spec


def card_requests_host_stage(card: object) -> bool:
    return isinstance(card, Mapping) and any(card.get(key) is not None for key in HOST_FIELDS)


def _whitespace_or_nul(value: str) -> bool:
    return any(char.isspace() or char == "\0" for char in value)


def _commands(raw: object) -> tuple[tuple[str, ...], ...]:
    """Validated ``host_commands``; each argv must read back unchanged.

    NF-2026-02400: a token may carry inner whitespace (``-k "adapter or
    derive"``) -- the host stage runs argv shell-free, so it stays one
    argument. Empty and NUL-bearing tokens are refused; the round-trip quotes
    with ``shlex.join``, which the POSIX-quote validation tokenizer (on every
    platform) reads back to the identical argv.
    """
    if not isinstance(raw, list) or len(raw) > MAX_HOST_COMMANDS:
        raise HostStageError(f"host_commands_invalid:list_of_at_most_{MAX_HOST_COMMANDS}")
    from . import validation_row_env, worker_workspace

    commands: list[tuple[str, ...]] = []
    for index, argv in enumerate(raw):
        if (
            not isinstance(argv, list)
            or not argv
            or len(argv) > MAX_ARGV_TOKENS
            or any(
                not isinstance(token, str)
                or not token
                or len(token) > MAX_TOKEN_CHARS
                or "\0" in token
                for token in argv
            )
        ):
            raise HostStageError(f"host_command_invalid:{index}:argv")
        # NF-2026-01123: argv runs shell-free, so a whole-token shell operator
        # would reach the process as a literal argument; refuse it at create.
        operator = next((token for token in argv if token in SHELL_OPERATOR_TOKENS), None)
        if operator is not None:
            message = (
                f"host_command_invalid:{index}:shell_operator:{operator}; host_commands are "
                "argv lists run without a shell -- put the pipeline in a tracked script "
                "and call that script"
            )
            raise HostStageError(message[:200])
        # NF-2026-01108: leading allowlisted ``NAME=VALUE``/``PATH+=<dir>``
        # tokens are the row env (shared parser); the rest must read back unchanged.
        try:
            _row_env, command_argv = validation_row_env.split_leading_assignments(argv)
        except validation_row_env.RowEnvError as exc:
            raise HostStageError(f"host_command_invalid:{index}:{exc.reason}"[:200]) from exc
        try:
            parsed = worker_workspace.validation_argv(shlex.join(command_argv))
        except worker_workspace.WorkspaceError as exc:
            raise HostStageError(f"host_command_invalid:{index}:{exc}"[:200]) from exc
        if parsed != command_argv:
            raise HostStageError(f"host_command_invalid:{index}:prefix_form_unsupported")
        commands.append(tuple(argv))
    return tuple(commands)


def _test_path(test_id: str) -> str:
    return test_id.split("::", 1)[0].replace("\\", "/")


def _normalized_node_id(test_id: str) -> str:
    """``./tests//x.py::t`` and ``tests\\x.py::t`` both read ``tests/x.py::t``."""
    path, separator, rest = test_id.partition("::")
    return posixpath.normpath(path.replace("\\", "/")) + separator + rest


def _node_id_lexically_valid(value: object) -> bool:
    """One relative pytest node id or file: never an option, absolute, drive or ``..``."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_TEST_ID_CHARS
        or value.startswith(("-", "@"))
        or "\0" in value
    ):
        return False
    path_part = _test_path(value)
    pure = PurePosixPath(path_part)
    return (
        bool(path_part)
        and not pure.is_absolute()
        and ".." not in pure.parts
        and not _DRIVE.match(path_part)
    )


def _node_id_path(root: Path, node_id: object) -> Path | None:
    """The file of ``node_id`` under ``root``; ``None`` unless valid and contained."""
    if not _node_id_lexically_valid(node_id):
        return None
    assert isinstance(node_id, str)
    try:
        return _contained(root, _test_path(node_id))
    except HostStageError:
        return None


def _declared_covers(declared: str, node_id: str) -> bool:
    """Whether a reported node id is the declared test or lies within it."""
    declared, node_id = _normalized_node_id(declared), _normalized_node_id(node_id)
    if node_id == declared:
        return True
    declared_path, node_path = _test_path(declared).rstrip("/"), _test_path(node_id)
    if "::" in declared:
        # Its parametrized/nested ids, or a file-level error of its own file.
        return node_id.startswith((declared + "::", declared + "[")) or (
            "::" not in node_id and node_path == declared_path
        )
    return node_path == declared_path or node_path.startswith(declared_path + "/")


def _node_id_admitted(root: Path, node_id: object, declared: Sequence[str]) -> bool:
    """A reported failing id stays in ``root`` and inside one of the shard's tests."""
    return (
        _node_id_path(root, node_id) is not None
        and isinstance(node_id, str)
        and any(_declared_covers(test, node_id) for test in declared)
    )


def _sweep(raw: object) -> tuple[tuple[str, ...], int]:
    if not isinstance(raw, Mapping) or set(raw) - {"tests", "processes"}:
        raise HostStageError("host_sweep_invalid:keys_tests_and_processes_only")
    tests, processes = raw.get("tests"), raw.get("processes")
    if not isinstance(tests, list) or not tests or len(tests) > MAX_SWEEP_TESTS:
        raise HostStageError(f"host_sweep_tests_invalid:1_to_{MAX_SWEEP_TESTS}")
    for index, value in enumerate(tests):
        if not _node_id_lexically_valid(value) or _whitespace_or_nul(value):
            raise HostStageError(f"host_sweep_test_invalid:{index}")
    if len(set(tests)) != len(tests):
        raise HostStageError("host_sweep_tests_duplicate")
    if type(processes) is not int or processes < 1:
        raise HostStageError("host_sweep_processes_invalid:positive_int")
    return tuple(tests), processes


def _env_skip_paths(raw: object) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    """Validated ``host_env_skip_paths`` routes; refused unless strings throughout."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_ENV_SKIP_ROUTES:
        raise HostStageError(f"{HOST_ENV_SKIP_PATHS}_invalid:list_of_routes")
    routes: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for index, item in enumerate(raw):
        argv = item.get("argv") if isinstance(item, Mapping) else None
        paths = item.get("paths") if isinstance(item, Mapping) else None
        if (
            not isinstance(argv, list)
            or not isinstance(paths, list)
            or not all(isinstance(token, str) for token in argv)
            or not all(isinstance(path, str) for path in paths)
        ):
            raise HostStageError(f"{HOST_ENV_SKIP_PATHS}_invalid:{index}")
        routes.append((tuple(argv), tuple(paths)))
    return tuple(routes)


def _neighbour_env_skip_paths(raw: object) -> tuple[str, ...]:
    """Sorted distinct files of the routes tagged :data:`NEIGHBOUR_ENV_SKIP_SOURCE`.

    Read only after :func:`_env_skip_paths` validated *raw* (NF-2026-02547).
    """
    if not isinstance(raw, list):
        return ()
    return tuple(
        sorted(
            {
                path
                for item in raw
                if isinstance(item, Mapping) and item.get("source") == NEIGHBOUR_ENV_SKIP_SOURCE
                for path in item.get("paths") or ()
                if isinstance(path, str)
            }
        )
    )


def parse_host_spec(card: object) -> HostStageSpec | None:
    """The card's host-stage spec, ``None`` for a card that declares none."""
    if not card_requests_host_stage(card):
        return None
    assert isinstance(card, Mapping)
    raw_commands, raw_sweep = card.get("host_commands"), card.get("host_sweep")
    commands = () if raw_commands is None else _commands(raw_commands)
    tests, processes = ((), 0) if raw_sweep is None else _sweep(raw_sweep)
    if not commands and not tests:
        raise HostStageError("host_stage_empty")
    raw_routes = card.get(HOST_ENV_SKIP_PATHS)
    return HostStageSpec(
        commands=commands,
        sweep_tests=tests,
        sweep_processes=processes,
        env_skip_paths=_env_skip_paths(raw_routes),
        neighbour_env_skip_paths=_neighbour_env_skip_paths(raw_routes),
    )


def card_host_fields(
    host_commands: list[list[str]] | None, host_sweep: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Validated card fields for task creation; ``{}`` when neither is declared."""
    fields = {
        key: value
        for key, value in (("host_commands", host_commands), ("host_sweep", host_sweep))
        if value is not None
    }
    spec = parse_host_spec(fields)
    if spec is None:
        return {}
    out: dict[str, Any] = {}
    if host_commands is not None:
        out["host_commands"] = [list(argv) for argv in spec.commands]
    if host_sweep is not None:
        out["host_sweep"] = {"tests": list(spec.sweep_tests), "processes": spec.sweep_processes}
    return out


# NF-2026-02371: validation-row keys a worker evidence record may carry.
_EVIDENCE_VALIDATION_KEYS = ("validation_results", "validations", "validation")


def _evidence_validation_rows(evidence: object) -> list[Mapping[str, Any]]:
    if not isinstance(evidence, Mapping):
        return []
    rows: list[Mapping[str, Any]] = []
    for key in _EVIDENCE_VALIDATION_KEYS:
        value = evidence.get(key)
        if isinstance(value, list):
            rows.extend(row for row in value if isinstance(row, Mapping))
    return rows


def _routed_argv(command: object, allowed: Collection[str]) -> list[str]:
    """Host argv of one routed row's ``host_stage_command``; ``[""]`` when it cannot route.

    The one mapping from a declared validation command to its host argv, shared
    by :func:`_env_skip_routes` and the NF-2026-02620 behavioral host fold.  A
    command that is not exactly one of *allowed* (the card's declared
    ``validation``) or that the validation parser cannot read becomes ``[""]``,
    so ``parse_host_spec`` refuses it.
    """
    from . import worker_workspace

    text = command if isinstance(command, str) else ""
    if text not in allowed:
        return [""]
    try:
        # NF-2026-01108: the row's allowlisted assignments travel with
        # the routed argv, so the host run gets the same row env.
        rest, _components, _tmpdir, _cd, row_env = (
            worker_workspace._parse_validation_command_with_env(text)
        )
    except worker_workspace.WorkspaceError:
        return [""]
    return [*row_env.tokens(), *rest]


def _env_skip_routes(
    rows: Iterable[object], declared: object
) -> list[tuple[list[str], list[str]]]:
    """``(argv, skipped paths)`` of every routed (canonical or candidate-changed) env-skip row.

    Fail closed, never dropped: a command that is not exactly one of the card's
    *declared* validation commands, whose paths are not a list of strings, or
    that the validation parser cannot read becomes argv ``[""]``, so
    ``parse_host_spec`` refuses it.  (NF-2026-02400: a whitespace split is no
    longer refused once ``_commands`` admits spaced tokens, so it is not used.)
    """
    from . import validation_skip_audit

    items = declared if isinstance(declared, list) else []
    allowed = {item for item in items if isinstance(item, str)}
    routes: list[tuple[list[str], list[str]]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        # NF-2026-02374: a candidate-changed env-skip row routes exactly like a canonical one.
        skipped = next(
            (row.get(key) for key in validation_skip_audit.ENV_SKIP_ROUTED_KEYS if row.get(key)),
            None,
        )
        if not skipped:
            continue
        command = row.get(validation_skip_audit.HOST_STAGE_COMMAND)
        paths_ok = isinstance(skipped, list) and all(isinstance(path, str) for path in skipped)
        argv = _routed_argv(command, allowed) if paths_ok else [""]
        paths = list(skipped) if paths_ok else []
        for route_argv, route_paths in routes:
            if route_argv == argv:
                route_paths.extend(path for path in paths if path not in route_paths)
                break
        else:
            routes.append((argv, paths))
    return routes


def env_skip_host_commands(rows: Iterable[object], declared: object) -> list[list[str]]:
    """Host argv of every green row whose env-skip came from canonical-unchanged tests.

    *declared* is the card's own ``validation`` list; see :func:`_env_skip_routes`.
    """
    return [argv for argv, _paths in _env_skip_routes(rows, declared)]


def _evidence_neighbour_record(evidence: object) -> Mapping[str, Any] | None:
    """The finalization neighbour record in terminal evidence, ``None`` when there is none.

    It lives at ``quality_gate.full_validation_snapshot.neighbour_tests``, where
    the finalizer persists it (NF-2026-02069) and accept reads it for reuse.
    """
    node: object = evidence
    for key in _NEIGHBOUR_RECORD_PATH:
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    return node if isinstance(node, Mapping) else None


NEIGHBOUR_ENV_SKIPS_UNREADABLE = "neighbour_env_skips_unreadable"
NEIGHBOUR_ENV_SKIPS_UNREADABLE_REMEDY = (
    "re-finalize the candidate (aiworkhub_agent_retry_finalization) on a runtime "
    "whose neighbour command reports skip reasons"
)


def _is_unreadable_skip_placeholder(item: Mapping[str, Any]) -> bool:
    """True for the ``validation_skip_audit`` placeholder: no location, reasons unreadable."""
    from . import validation_skip_audit

    return (
        not str(item.get("location") or "").strip()
        and item.get("reason") == validation_skip_audit.SKIP_REASONS_UNREADABLE
    )


def _neighbour_env_skip_route(
    record: object, tree: str | os.PathLike[str] | None
) -> tuple[list[str], list[str]] | None:
    """``(argv, files)`` running a neighbour record's env-skipped tests on the host.

    NF-2026-02547: ``None`` when the record has no ``env_skipped`` entries.
    Otherwise the argv is minted by the hub -- one
    :func:`accept_neighbour_tests.neighbour_command` over the sorted distinct
    files, pinned to ``tree`` -- and never taken from recorded command text.
    Fail closed, never dropped: a non-list ``env_skipped``, a non-mapping item,
    a location :func:`validation_skip_audit.skip_location_path` refuses, or a
    command the validation parser cannot read becomes argv ``[""]``, so
    ``parse_host_spec`` refuses it.

    NF-2026-02599: the ``skip_reasons_unreadable`` placeholder (pytest printed
    no SKIPPED reason lines) names no test path. Beside readable entries it is
    dropped from the argv; when it is all the record holds, no runnable path
    exists and the route raises :class:`HostStageError` -- this module's
    refusal -- naming ``neighbour_env_skips_unreadable``, the unreadable count
    and the re-finalize remedy, instead of minting the opaque argv ``[""]``.
    """
    from . import accept_neighbour_tests, validation_skip_audit, worker_workspace

    if not isinstance(record, Mapping):
        return None
    items = record.get(accept_neighbour_tests.ENV_SKIPPED_KEY)
    if items is None or (isinstance(items, list) and not items):
        return None
    if not isinstance(items, list) or not all(isinstance(item, Mapping) for item in items):
        return [""], []
    unreadable = [item for item in items if _is_unreadable_skip_placeholder(item)]
    if unreadable:
        items = [item for item in items if not _is_unreadable_skip_placeholder(item)]
        if not items:
            raise HostStageError(
                f"{NEIGHBOUR_ENV_SKIPS_UNREADABLE}:{len(unreadable)}; "
                f"{NEIGHBOUR_ENV_SKIPS_UNREADABLE_REMEDY}"
            )
    paths = validation_skip_audit.environment_skip_paths([dict(item) for item in items])
    if not paths:
        return [""], []
    files = sorted(set(paths))
    if any(path.split() != [path] for path in files):
        # Whitespace would split one path into extra argv tokens; fail closed.
        return [""], files
    try:
        argv = worker_workspace.validation_argv(
            accept_neighbour_tests.neighbour_command(files, tree=tree)
        )
    except worker_workspace.WorkspaceError:
        return [""], files
    return (argv or [""]), files


def card_with_env_skip_host_commands(
    card: Any,
    rows: Iterable[object],
    *,
    evidence: object = None,
    tree: str | os.PathLike[str] | None = None,
) -> Any:
    """*card* with canonical env-skip commands joined to ``host_commands``.

    Each routed argv is bound to one of the card's declared ``validation``
    commands and records its skipped paths under ``host_env_skip_paths`` so the
    host stage fails when it still skips them.  Returns *card* itself when no
    row needs the host stage, so a card without such rows behaves exactly as
    before.

    NF-2026-02547: *evidence*'s finalization neighbour record adds one more
    route for its env-skipped tests (:func:`_neighbour_env_skip_route`, argv
    pinned to *tree*), recorded with ``source`` :data:`NEIGHBOUR_ENV_SKIP_SOURCE`;
    a record without ``env_skipped`` entries adds nothing.
    """
    if not isinstance(card, Mapping):
        return card
    routes = _env_skip_routes(rows, card.get("validation"))
    neighbour = _neighbour_env_skip_route(_evidence_neighbour_record(evidence), tree)
    if not routes and neighbour is None:
        return card
    existing = card.get("host_commands")
    if existing is not None and not isinstance(existing, list):
        return card  # malformed: parse_host_spec refuses it unchanged
    entries: list[dict[str, Any]] = [{"argv": argv, "paths": paths} for argv, paths in routes]
    if neighbour is not None:
        entries.append(
            {"argv": neighbour[0], "paths": neighbour[1], "source": NEIGHBOUR_ENV_SKIP_SOURCE}
        )
    merged = list(existing or [])
    merged.extend(entry["argv"] for entry in entries if entry["argv"] not in merged)
    return {
        **card,
        "host_commands": merged,
        HOST_ENV_SKIP_PATHS: entries,
    }


def sweep_process_bound(cpu_capacity: int | None = None) -> int:
    """Most sweep processes the cores allow: observed cores minus 25% headroom, at least 1."""
    from . import parallelism

    capacity = parallelism.get_cpu_capacity() if cpu_capacity is None else int(cpu_capacity)
    headroom = max(1, math.ceil(capacity * HEADROOM_FRACTION))
    return max(1, capacity - headroom)


def stage_worker_bound(cpu_capacity: int | None = None, *, spare: bool = False) -> int:
    """Most pytest workers this host allows now, by cores AND free memory (NF-2026-01003).

    Free RAM minus the queue's reserve, divided by the lane's own per-worker
    budget; ``spare`` takes that reserve a second time. Unmeasured memory
    leaves the core bound alone, as ``validation_runner.bounded_xdist_workers`` does.
    """
    from . import platform_io
    from .validation_runner import xdist_worker_memory_budget_bytes

    bound = sweep_process_bound(cpu_capacity)
    available = platform_io.available_memory_bytes()
    if available is None:
        return bound
    usable = hub_resource_queue.ram_budget_bytes(available)
    if spare:
        usable = hub_resource_queue.ram_budget_bytes(usable)
    return max(1, min(bound, usable // xdist_worker_memory_budget_bytes()))


_PYTHON_HEAD = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?w?|py)$")
# Interpreter flags that take no value and never change how wide a ``-m`` module runs.
_PYTHON_FLAGS = frozenset({"-P", "-I", "-u", "-B", "-s", "-S", "-E", "-O", "-OO", "-q"})
_NODE_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")


def _tool_name(token: str) -> str:
    """Lower-case leaf of an executable token, without ``.exe``; both separators split it."""
    leaf = re.split(r"[\\/]", token)[-1].lower()
    return leaf[:-4] if leaf.endswith(".exe") else leaf


def executed_pytest_argv(argv: Sequence[str], root: Path | None) -> list[str]:
    """*argv* as a host row runs it in the tree *root* (NF-2026-03167).

    ``validation_runner.cap_pytest_xdist_row_argv`` reads the config ``addopts``
    of *root*: a row of explicit test files under ``--dist loadfile`` runs
    ``min(files, bound)`` workers, one file ``-n 0``. The stage declares its
    width from this argv and the runner executes this argv, so they agree.
    """
    from . import validation_runner

    tokens = [str(token) for token in argv]
    return tokens if root is None else validation_runner.cap_pytest_xdist_row_argv(tokens, root)


_PYTEST_CONFIG_NAMES = ("pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg")


def _width_root(candidate_root: Path, base_root: Path | None) -> Path | None:
    """The tree whose pytest config sizes the stage: the candidate's, else the base's.

    The candidate's own config is the one a changed config would take effect
    from, so it wins when it holds a readable config file; otherwise the
    canonical base tree (``None`` there leaves the width unknown, so the bound).
    """
    for name in _PYTEST_CONFIG_NAMES:
        try:
            if (candidate_root / name).is_file():
                return candidate_root
        except OSError:
            continue
    return base_root


def _config_probe_files(args: Sequence[str]) -> list[str] | None:
    """Pseudo test files under the targets of *args*, to locate the pytest config.

    pytest starts its config walk at the targets' common ancestor; a directory
    target contributes a file below it. ``None`` for a glob target.
    """
    from . import validation_runner

    probes: list[str] = []
    for kind, token, _value in validation_runner._iter_pytest_args(list(args)):
        if kind != "positional":
            continue
        path = token.split("::", 1)[0].replace("\\", "/")
        if validation_runner._GLOB_CHARS & set(path):
            return None
        probes.append(path if path.endswith(".py") else path.rstrip("/") + "/_")
    return probes or ["_"]


def _xdist_value_width(value: str, bound: int) -> int:
    """Cores one ``-n`` value runs: ``auto``/``logical`` and a malformed value are *bound*."""
    from . import validation_runner

    text = value.strip().lower()
    if text in validation_runner._XDIST_AUTO_VALUES:
        return bound
    if text.isascii() and text.isdigit():
        return max(1, min(bound, int(text)))
    return bound


def _pytest_width(argv: Sequence[str], bound: int, root: Path | None) -> int:
    """Cores a pytest row uses, from its executed argv and the config of *root*.

    The last ``-n`` of ``executed_pytest_argv`` wins; with none, the last ``-n``
    of the config ``addopts`` (``validation_runner.pytest_config_addopts``);
    with none there either, 1. Everything this cannot read with certainty (an
    unmodelled option or config, a missing or non-numeric value, a prefix
    spelling of ``--numprocesses``, *root* ``None`` without an argv ``-n``)
    is the full *bound*: unknown never guesses low.
    """
    from . import validation_runner

    effective = validation_runner._pytest_args(executed_pytest_argv(argv, root))
    if effective is None:
        return bound
    for token in effective:
        name = token.partition("=")[0]
        if (
            token.startswith("--")
            and len(name) >= 4
            and name != "--numprocesses"
            and "--numprocesses".startswith(name)
        ):
            return bound  # an abbreviated spelling the shared reader does not know
    settings = validation_runner._xdist_layer_settings(effective, targets_allowed=True)
    if settings is None:
        return bound
    numprocesses = settings[0]
    if numprocesses is None:
        probes = _config_probe_files(effective)
        if root is None or probes is None:
            return bound
        config = validation_runner.pytest_config_addopts(root, probes, root)
        if config is None:
            # No config beneath the tree: pytest itself walks on above it.
            config = validation_runner.pytest_config_addopts(root, probes)
        layer = (
            None
            if config is None
            else validation_runner._xdist_layer_settings(config, targets_allowed=False)
        )
        if layer is None:
            return bound
        numprocesses = layer[0]
    return 1 if numprocesses is None else _xdist_value_width(numprocesses, bound)


def _node_runs_one_script(args: Sequence[str]) -> bool:
    """True for ``node <script>`` and ``node --test <one file>`` (only ``--opt=value`` options)."""
    if not args:
        return False
    if args[0] != "--test":
        return not args[0].startswith("-")
    options = [token for token in args[1:] if token.startswith("-")]
    files = [token for token in args[1:] if not token.startswith("-")]
    return (
        len(files) == 1
        and files[0].lower().endswith(_NODE_SCRIPT_SUFFIXES)
        and all(token.startswith("--") and "=" in token for token in options)
    )


def command_width(argv: Sequence[str], bound: int, root: Path | None = None) -> int:
    """Cores one host command can use, from ``1`` to *bound* (NF-2026-03167).

    * pytest (``pytest``, ``python -m pytest``, through any python path): the
      width the row really runs with, see ``_pytest_width``. The row's own
      last ``-n`` / ``-nN`` / ``--numprocesses[=]N`` wins (``0`` is 1,
      ``auto``/``logical`` is *bound*, an explicit N is clamped to *bound*); a
      row without one takes the ``-n`` of the config ``addopts`` of the tree
      *root*, and is 1 only when that config sets none. *root* ``None`` with
      no ``-n`` in argv, or a config this cannot model, is *bound*.
    * Known single-process tools are 1: git; ruff (multi-threaded, but about a
      second long); ``python -m ruff``; ``node <script>``; ``node --test`` with
      one file; ``python -m py_compile`` / ``compileall`` without ``-j``.
    * Everything else (cmake, ctest, ninja, make, npm, npx, cargo, dotnet, a
      python script, a shell, a leading ``NAME=value`` assignment, an unknown
      tool, an empty argv) is *bound*: unknown never guesses low.

    Only the elements of *argv* are read; a shell string is never parsed.
    """
    from . import validation_runner

    bound = max(1, int(bound))
    tokens = [str(token) for token in argv]
    if not tokens:
        return bound
    pytest_args = validation_runner._pytest_args(tokens)
    if pytest_args is not None:
        return max(1, min(bound, _pytest_width(tokens, bound, root)))
    head, rest = _tool_name(tokens[0]), tokens[1:]
    if head in {"git", "ruff"}:
        return 1
    if head == "node":
        return 1 if _node_runs_one_script(rest) else bound
    if _PYTHON_HEAD.match(head):
        index = 0
        while index < len(rest) and rest[index] in _PYTHON_FLAGS:
            index += 1
        if index + 1 < len(rest) and rest[index] == "-m":
            module, args = rest[index + 1], rest[index + 2 :]
            if module == "ruff":
                return 1
            if module in {"py_compile", "compileall"}:
                jobs = any(a.startswith("-") and "j" in a for a in args)
                return bound if jobs else 1
    return bound


def stage_resources(
    spec: HostStageSpec, cpu_capacity: int | None = None, *, root: Path | None = None
) -> tuple[int, dict[str, Any]]:
    """``(workers, declaration)`` the stage queues with and then stays within.

    ``workers`` follows what the stage runs (NF-2026-03167): the widest of its
    host commands (``command_width`` of the argv as executed) and, when it has
    sweep tests, the sweep's ``min(sweep_processes, len(sweep_tests))``,
    clamped to ``[1, bound]``. A stage of ``git status``, ruff or a pytest row
    that really runs one process declares one worker, so it no longer holds
    ``cpu_heavy`` against every other stage; a ``-n auto`` row, a cmake/npm
    command or an unknown tool still declares the full bound. A pytest row
    without ``-n`` takes its width from the config ``addopts`` of the tree
    *root* (the tree the row will run in): ``-n auto`` there is the bound,
    no ``-n`` there is 1; *root* ``None`` or a config this cannot model is the
    bound, never a guess low.
    Commands run one after another and the sweep after them
    (``_run_host_stage_claimed``), so the widest is the maximum, never a sum.
    A spec without commands declares what it did before.
    Sized with ``spare``: free RAM that moves a little between this sizing and
    the admission check must not leave the stage waiting for its own estimate.
    The declared RAM never exceeds the host's RAM capacity budget when it is
    known, so the one-worker floor stays admissible on an idle host even where
    one worker's budget is larger than the whole host allows.
    """
    from . import platform_io
    from .validation_runner import xdist_worker_memory_budget_bytes

    bound = stage_worker_bound(cpu_capacity, spare=True)
    widths = [command_width(host_command_argv(spec, argv), bound, root) for argv in spec.commands]
    if spec.sweep_tests:
        widths.append(min(spec.sweep_processes, len(spec.sweep_tests)))
    workers = max(1, min(bound, max(widths, default=1)))
    ram_bytes = workers * xdist_worker_memory_budget_bytes()
    total = platform_io.total_memory_bytes()
    if total is not None:
        capacity = hub_resource_queue.ram_budget_bytes(total)
        if capacity > 0:
            ram_bytes = min(ram_bytes, capacity)
    available = platform_io.available_memory_bytes()
    if available is not None:
        # Admission compares against free RAM, so the one-worker floor never
        # declares more than that, with the same spare as the worker bound.
        free = hub_resource_queue.ram_budget_bytes(
            hub_resource_queue.ram_budget_bytes(available)
        )
        if free > 0:
            ram_bytes = min(ram_bytes, free)
    ram_gb = ram_bytes / hub_resource_queue.GIB
    return workers, {"ram_gb": ram_gb, "cores": workers, "gpu": 0}


def _xdist_capped(runner: Runner, workers: int) -> Runner:
    """*runner* with its ``-n auto`` width capped; a runner without a lane env is unchanged."""
    if isinstance(runner, HostRunner):
        runner.xdist_workers = workers
    return runner


# ------------------------------------------------------------------- execution


def _tail(path: Path) -> tuple[str, bool]:
    size = path.stat().st_size
    with open(path, "rb") as handle:
        if size > MAX_OUTPUT_TAIL_BYTES:
            handle.seek(size - MAX_OUTPUT_TAIL_BYTES)
        data = handle.read(MAX_OUTPUT_TAIL_BYTES)
    return data.decode("utf-8", "replace"), size > MAX_OUTPUT_TAIL_BYTES


def _is_test_file(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name.startswith("test_") or name.endswith("_test.py")


def _banner_entry(banner: Mapping[str, str]) -> tuple[str, str, str]:
    """``(line, node id, bare name)`` of one FAILURES/ERRORS banner (NF-2026-01176).

    ``Class.test`` becomes ``Class::test``; the first test-file traceback
    location (else the first location) names the file; without one the line
    carries the bare banner name. A ``collecting <path>`` banner is its path.
    """
    kind, name = banner["kind"], banner["name"]
    prefix = _ERROR_BANNER_PREFIX.match(name)
    if prefix is not None:
        name = name[prefix.end():]
    path_part = name.partition("[")[0]  # a parametrize id may contain '/'
    if "/" in path_part or "\\" in path_part or path_part.endswith(".py"):
        node = name.replace("\\", "/")
        return f"{kind} {node}"[:MAX_FAILURE_LINE_CHARS], node, node
    head, bracket, params = name.partition("[")
    bare = "::".join(part for part in head.split(".") if part) + bracket + params
    location = (banner.get("test_location") or banner.get("location") or "").replace("\\", "/")
    node = f"{location}::{bare}" if location else bare
    return f"{kind} {node}"[:MAX_FAILURE_LINE_CHARS], node, bare


def _summary_node(line: str) -> str:
    # A parametrize id may hold ' - ': the distiller reads it bracket-aware.
    from . import validation_output_distill

    node = validation_output_distill._parse_node_line(line.strip())
    if node is not None:
        return node
    return line.split(" ", 1)[-1].split(" - ", 1)[0].strip()


def failure_summary_lines(*paths: Path) -> list[str]:
    """pytest ``FAILED <nodeid>`` / ``ERROR <nodeid>`` lines from the FULL output files.

    NF-2026-01006: the stored tails keep only the last bytes, so a long run's
    failing node ids would be lost. Streams each file line by line; keeps at
    most :data:`MAX_FAILURE_LINES` lines, each cut to :data:`MAX_FAILURE_LINE_CHARS`.

    NF-2026-01176: a run whose ``-r`` flags omit ``f``/``E`` (e.g. ``-rs``) has
    no such summary line, so each ``____ name ____`` banner inside the
    ``= FAILURES =`` / ``= ERRORS =`` sections also yields one entry; a banner
    whose test already has a summary line is dropped, so a default run's list
    is exactly the summary lines, in their order.
    """
    found: list[str] = []
    banners: list[dict[str, str]] = []
    for path in paths:
        try:
            handle = open(path, "rb")
        except OSError:
            continue
        section = ""
        pending: dict[str, str] | None = None
        with handle:
            for raw in handle:
                line = raw.decode("utf-8", "replace").strip()
                if _FAILURE_LINE.match(line):
                    found.append(line[:MAX_FAILURE_LINE_CHARS])
                    if len(found) >= MAX_FAILURE_LINES:
                        return found
                    continue
                header = _SECTION_HEADER.fullmatch(line)
                if header is not None:
                    section = _FAILURE_SECTIONS.get(header.group("name").strip(), "")
                    pending = None
                    continue
                if not section:
                    continue
                banner = _FAILURE_BANNER.fullmatch(line)
                if banner is not None:
                    pending = None
                    if len(banners) < MAX_FAILURE_LINES:
                        pending = {"kind": section, "name": banner.group("name").strip()}
                        banners.append(pending)
                    continue
                if pending is None or pending.get("test_location"):
                    continue
                location = _TRACE_LOCATION.match(line)
                if location is not None:
                    where = location.group("path")
                    pending.setdefault("location", where)
                    if _is_test_file(where):
                        pending["test_location"] = where
    # Dedupe by (kind, node): a FAILED and a teardown ERROR of one test are two
    # entries, as in pytest's own summary. The bare-name match runs only against
    # pytest's summary lines, so same-named tests in two files never shadow
    # each other under ``-rs``.
    summary = {(line.split(" ", 1)[0], _summary_node(line)) for line in found}
    seen = set(summary)
    for banner in banners:
        entry, node, bare = _banner_entry(banner)
        kind = banner["kind"]
        if (kind, node) in seen or any(
            known_kind == kind and (known == bare or known.endswith("::" + bare))
            for known_kind, known in summary
        ):
            continue
        seen.add((kind, node))
        found.append(entry)
        if len(found) >= MAX_FAILURE_LINES:
            break
    return found


def _bounded_lines(handle: Any) -> Iterator[bytes]:
    """Each line of a binary ``handle``, cut to :data:`_EXCERPT_READ_BYTES`.

    An overlong line yields its first fragment only; the rest is read and
    dropped piecewise, so memory stays bounded even without newlines.
    """
    while True:
        raw = handle.readline(_EXCERPT_READ_BYTES)
        if not raw:
            return
        if not raw.endswith(b"\n"):
            while True:
                more = handle.readline(_EXCERPT_READ_BYTES)
                if not more or more.endswith(b"\n"):
                    break
        yield raw


def _excerpt_lines(paths: Sequence[Path]) -> Iterator[str]:
    """Decoded lines of each readable file of ``paths``; an empty line ends each file."""
    for path in paths:
        try:
            handle = open(path, "rb")
        except OSError:
            continue
        with handle:
            for raw in _bounded_lines(handle):
                yield raw.decode("utf-8", "replace")
        yield ""


def failure_excerpt(*paths: Path) -> str:
    """NF-2026-03071: the cause lines of a failed run, read from the FULL output files.

    The stored tails keep only :data:`SECTION_TAIL_CHARS`, so a cause printed
    above the summary (``CMake Error: ... does not exist``) would be lost. The
    selection is :func:`validation_failure_markers.cause_excerpt` (NF-2026-03209:
    the one owner, shared with the declared rows); this function only streams
    the files into it, each line cut to :data:`_EXCERPT_READ_BYTES`. Empty when
    nothing matches; an unreadable file adds nothing.
    """
    return validation_failure_markers.cause_excerpt(_excerpt_lines(paths))


TREE_EXIT_WAIT_SECONDS = 3.0
TASKKILL_TIMEOUT_SECONDS = 10.0


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill ``proc`` and its whole process tree; never leaves a descendant behind.

    NF-2026-02526: the owner ``validation_stall.kill_process_tree`` runs first
    -- it lists every descendant (with its creation stamp) before anything
    dies, so a grandchild is killed even where ``taskkill`` cannot run or the
    root is a launcher whose real interpreter is its child -- and waits up to
    :data:`TREE_EXIT_WAIT_SECONDS` for those descendants to be gone, so none
    still holds the row's output files.  The platform tree kill below stays as
    the second line, bounded and never raising.
    """
    from . import platform_io, validation_stall

    validation_stall.kill_process_tree(proc, wait_seconds=TREE_EXIT_WAIT_SECONDS)
    if platform_io.is_windows():
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=TASKKILL_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            platform_io.signal_process_group(proc.pid, graceful=False)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _env_path(env: Mapping[str, str] | None) -> str | None:
    """The PATH value a command ran with (case-insensitive key; ambient when ``env`` is None)."""
    source: Mapping[str, str] = os.environ if env is None else env
    for key, value in source.items():
        if key.upper() == "PATH":
            return str(value)
    return None


def _persist_logs(log_dir: Path, stdout: str, stderr: str) -> dict[str, str]:
    """Write one command's bounded output to the first unused ``<n>.stdout`` / ``<n>.stderr``.

    NF-2026-01090: the exclusive create of ``<n>.stdout`` is the atomic claim,
    so concurrent sweep shards never share a slot. A failure here never
    changes the row's verdict; it is returned as ``log_error``.
    """
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        for index in range(MAX_LOG_SLOTS):
            out_path = log_dir / f"{index}.stdout"
            try:
                with open(out_path, "xb") as handle:
                    handle.write(stdout.encode("utf-8"))
            except FileExistsError:
                continue
            err_path = log_dir / f"{index}.stderr"
            with open(err_path, "wb") as handle:
                handle.write(stderr.encode("utf-8"))
            return {"stdout_log": str(out_path), "stderr_log": str(err_path)}
        return {"log_error": "host_stage_log_slots_exhausted"}
    except OSError as exc:
        return {"log_error": f"{type(exc).__name__}:{exc}"[:200]}


STALL_REASON_PREFIX = "stalled_after"


def _stall_window(stall_seconds: float | None) -> float:
    """The row's stall window (NF-2026-02526).

    An explicit positive ``stall_seconds`` within the policy ceiling wins;
    anything else -- absent, bool, non-numeric, non-positive, above the
    ceiling -- uses :func:`validation_stall.stall_seconds` (the limits bound
    for this thread, else the env override, else the default), and a value
    from there that is itself unusable answers the default window.
    """
    from . import validation_stall

    for candidate in (stall_seconds, validation_stall.stall_seconds()):
        if isinstance(candidate, bool) or not isinstance(candidate, (int, float)):
            continue
        value = float(candidate)
        if math.isfinite(value) and 0 < value <= validation_stall.LIMIT_CEILING_SECONDS:
            return value
    return float(validation_stall.STALL_SECONDS)


def _wait_watched(
    proc: subprocess.Popen[bytes],
    watchdog: Any,
    paths: Sequence[Path],
    timeout_seconds: float,
) -> tuple[int | None, bool]:
    """``(returncode, timed_out)`` of ``proc`` under the stall watchdog and the wall timeout.

    A bounded poll loop: every ``watchdog.poll_seconds`` the growth of the
    stdout/stderr files is credited as output progress; once neither output
    nor tree CPU advanced for its window the watchdog thread only raises a
    flag, and THIS thread -- the owner of ``proc`` and of its output files --
    kills the whole tree and waits for it, so no descendant still holds an
    output file when the caller closes and removes it.  The wall timeout still
    kills it at ``timeout_seconds``.
    """
    deadline = time.monotonic() + float(timeout_seconds)
    seen = [0] * len(paths)
    stall = threading.Event()

    def _note_growth() -> None:
        for index, path in enumerate(paths):
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size > seen[index]:
                watchdog.note_output(size - seen[index])
                seen[index] = size

    with watchdog.monitor(on_stall=stall.set):
        while True:
            _note_growth()
            if stall.is_set():
                _terminate_tree(proc)
                return proc.wait(), False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_tree(proc)
                return proc.wait(), True
            try:
                returncode = proc.wait(timeout=min(watchdog.poll_seconds, remaining))
            except subprocess.TimeoutExpired:
                continue
            if stall.is_set():
                # The flag rose while the root was exiting: still reap its tree.
                _terminate_tree(proc)
            return returncode, False


SCRATCH_CLEANUP_SECONDS = 5.0
SCRATCH_CLEANUP_POLL_SECONDS = 0.1


@contextmanager
def _scratch_dir(row: Row) -> Iterator[Path]:
    """A request-scoped scratch directory for one row's output files, removed on exit.

    NF-2026-02526: on Windows a just-killed descendant can still hold an
    inherited output handle for a moment, so removal is retried for at most
    :data:`SCRATCH_CLEANUP_SECONDS`; a directory that still cannot be removed
    is named on the row as ``scratch_cleanup_error`` (with its path) instead
    of turning the row's verdict into an exception.
    """
    path = Path(tempfile.mkdtemp(prefix="aiwh-host-stage-"))
    try:
        yield path
    finally:
        deadline = time.monotonic() + SCRATCH_CLEANUP_SECONDS
        while True:
            try:
                from .dependency_trees import unlink as unlink_dependency_trees

                unlink_dependency_trees(path)  # NF-2026-03088: an unremovable link keeps the tree
                shutil.rmtree(path)
                break
            except FileNotFoundError:
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    row["scratch_cleanup_error"] = f"{type(exc).__name__}:{path}:{exc}"[:300]
                    break
                time.sleep(SCRATCH_CLEANUP_POLL_SECONDS)


def run_argv(
    argv: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
    log_dir: Path | None = None,
    stall_seconds: float | None = None,
) -> Row:
    """Run one argv headless in its own process group; output kept as bounded tails.

    The process is owned by a ``with`` block and its whole tree is terminated
    on timeout, stall or interruption; ``env`` is the lane-built environment.
    With ``log_dir`` the bounded stdout/stderr are also persisted there
    (outside the candidate tree) and the row carries the paths; the row always
    names the ``executable`` (``argv[0]``) and the ``env_path`` it ran with.

    NF-2026-02526: the row runs under :class:`validation_stall.StallWatchdog`
    (window :func:`_stall_window`); a row whose output and process-tree CPU did
    not advance for the window is killed with its tree and carries
    ``stalled=True`` and ``stall_reason="stalled_after:<window>"`` (its tails
    and ``failed_tests`` kept, ``timed_out`` False).  While it runs its
    progress is published through :func:`validation_stall.last_progress_epoch`.
    """
    from . import platform_io, validation_stall

    started = time.monotonic()
    row: Row = {
        "argv": list(argv),
        "cwd": str(cwd),
        "timeout_seconds": timeout_seconds,
        "executable": str(argv[0]) if argv else "",
        "env_path": _env_path(env),
    }
    window = _stall_window(stall_seconds)
    stalled = False
    with _scratch_dir(row) as scratch:
        out_path, err_path = Path(scratch) / "stdout", Path(scratch) / "stderr"
        timed_out = False
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            try:
                proc = subprocess.Popen(
                    list(argv),
                    cwd=str(cwd),
                    env=None if env is None else dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    **platform_io.background_process_launch_kwargs(),
                )
            except OSError as exc:
                row.update(returncode=None, timed_out=False, spawn_error=type(exc).__name__)
                row["duration_seconds"] = round(time.monotonic() - started, 3)
                return row
            with proc:
                watchdog = validation_stall.StallWatchdog(window)
                watchdog.track_pid(proc.pid)
                try:
                    returncode, timed_out = _wait_watched(
                        proc, watchdog, (out_path, err_path), timeout_seconds
                    )
                except BaseException:
                    _terminate_tree(proc)
                    proc.wait()
                    raise
                stalled = bool(watchdog.fired) and not timed_out
        stdout_tail, stdout_truncated = _tail(out_path)
        stderr_tail, stderr_truncated = _tail(err_path)
        failed_tests = failure_summary_lines(out_path, err_path)
        # NF-2026-03071: only a FAILED row reads its cause lines; a passed row
        # stays byte for byte as before.
        excerpt = failure_excerpt(out_path, err_path) if timed_out or returncode != 0 else ""
    row.update(
        returncode=returncode,
        timed_out=timed_out,
        stdout_tail=stdout_tail,
        stderr_tail=stderr_tail,
        stdout_truncated=stdout_truncated,
        stderr_truncated=stderr_truncated,
        failed_tests=failed_tests,
        duration_seconds=round(time.monotonic() - started, 3),
    )
    if excerpt:
        row["failure_excerpt"] = excerpt
    if stalled:
        row.update(stalled=True, stall_reason=f"{STALL_REASON_PREFIX}:{int(window)}")
    if log_dir is not None:
        row.update(_persist_logs(log_dir, stdout_tail, stderr_tail))
    return row


def _scratch_leaf_name(index: int) -> str:
    """The ``index``-th per-command leaf: ``0``..``z``, then ``00``..``zz``."""
    if index < len(_LEAF_ALPHABET):
        return _LEAF_ALPHABET[index]
    return _base36(index - len(_LEAF_ALPHABET), 2)


def _claim_scratch_leaf(scratch_root: Path) -> Path:
    """Create and return the first unused per-command leaf under ``scratch_root``.

    ``mkdir`` without ``exist_ok`` is the atomic claim, so concurrent sweep
    shards never share a leaf; a stale leaf an earlier run left is skipped.
    More than :data:`MAX_SCRATCH_LEAVES` leaves is refused by name.
    """
    scratch_root.mkdir(parents=True, exist_ok=True)
    for index in range(MAX_SCRATCH_LEAVES):
        leaf = scratch_root / _scratch_leaf_name(index)
        try:
            leaf.mkdir()
        except FileExistsError:
            continue
        return leaf
    raise HostStageError("host_stage_scratch_leaves_exhausted")


def validation_command(
    workspace: Any,
    argv: Sequence[str],
    scratch_root: Path,
    *,
    read_roots: Sequence[str] = (),
) -> tuple[list[str], dict[str, str]]:
    """``(argv, env)`` for one host command exactly as the card validation lane builds it.

    Same owner helpers, same order as ``worker_workspace.run_validations``:
    interpreter resolution (a declared ``.venv`` python resolves in the tree,
    else the canonical repository), the console-script ``pytest`` spelling,
    the trusted pytest runtime root plus the candidate ``src`` and the tree
    itself on ``PYTHONPATH`` (absolute, rooted in ``workspace.path``), the
    trusted-executable resolver that injects ``-P``, a short per-command
    TEMP leaf under ``scratch_root`` (the stage's scratch, outside the tree)
    holding that command's fresh pytest basetemp, and the lane's
    ``sanitized_env("validation")``.
    """
    from . import platform_io, runtime_temp, validation_row_env, worker_workspace as ww

    tree = Path(workspace.path)
    # NF-2026-01108: leading allowlisted assignments (an env-skip route of a
    # ``QT_QPA_PLATFORM=offscreen ...`` row) are split by the one shared parser
    # and never reach interpreter/executable resolution as argv[0].
    # ``read_roots`` are the card's, exactly as the lane passes them
    # (``validation_row_env.lane_read_roots``), so an absolute ``PATH+=`` under a
    # card read_root that task creation and the lane accept is accepted here too.
    try:
        row_env, argv = validation_row_env.split_leading_assignments(
            argv, read_roots=tuple(read_roots)
        )
    except validation_row_env.RowEnvError as exc:
        raise ww.WorkspaceError(exc.reason) from exc
    tokens, _interpreter = ww._normalize_validation_interpreter_argv(workspace, list(argv))
    is_pytest = ww._is_pytest_validation_command(tokens)
    components: tuple[str, ...] = ()
    # NF-2026-01006: every row gets its own short leaf under the stage's
    # neutral scratch; its TEMP/TMP/TMPDIR and pytest basetemp live there,
    # never under the (long) union2 request HOME. NF-2026-01081: the leaf
    # itself is the TEMP (``<repo>`` + 24 characters) and the basetemp is its
    # ``b`` child, so a nested helper cwd stays under the Windows limit.
    row_temp = _claim_scratch_leaf(scratch_root)
    if is_pytest:
        components = (str(ww.resolve_trusted_pytest_runtime_root()),)
        tokens = runtime_temp.pytest_basetemp_argv(
            ww._normalize_pytest_validation_argv(tokens), row_temp
        )
    if ww._is_python_validation_command(tokens):
        components = ww._candidate_pythonpath_components(workspace, components)
    if is_pytest and "." not in components:
        components = (*components, ".")
    tokens, _roots, _authority = ww._normalize_trusted_validation_executable_argv_with_authority(
        tokens, Path(workspace.repo)
    )
    # The lane's own allowlisted environment, never the hub's ambient
    # ``os.environ``: no provider key, token or inherited PYTEST_ADDOPTS reaches
    # a host command. HOME is the tree's request HOME, else a private one in
    # the stage scratch (never reported as generated).
    home = getattr(workspace, "home", None) or scratch_root / "home"
    env = ww.sanitized_env(
        "validation", home=Path(home), repo=Path(workspace.repo), isolated_task_queue_db=True
    )
    # NF-2026-01108: the row's allowlisted assignments, exactly as the lane
    # applies them; the stage-owned keys set below still win.
    env = validation_row_env.apply_for_workspace(
        env,
        row_env,
        ww.WorkspaceError,
        workspace_root=Path(workspace.path),
        read_roots=tuple(read_roots),
    )
    if components:
        env["PYTHONPATH"] = os.pathsep.join(
            str(component) if Path(component).is_absolute() else str(tree / component)
            for component in components
        )
    else:
        env.pop("PYTHONPATH", None)
    # ``-P`` binds only the interpreter it is passed to; every interpreter a
    # host command spawns (xdist/execnet workers, subprocess pythons) inherits
    # this env, so safe-path holds for them too.
    env["PYTHONSAFEPATH"] = "1"
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = str(row_temp)
    # NF-2026-01084: an AppContainer child needs LOCALAPPDATA (win_error 203
    # otherwise); give it stage-owned dirs under the command HOME, never the
    # host user's real profile.
    if platform_io.is_windows():
        for key, parts in (
            ("LOCALAPPDATA", ("AppData", "Local")),
            ("APPDATA", ("AppData", "Roaming")),
        ):
            directory = Path(home).joinpath(*parts)
            directory.mkdir(parents=True, exist_ok=True)
            env[key] = str(directory)
    return tokens, env


class HostRunner:
    """The runner of one tree: lane-built argv/env, then :func:`run_argv`.

    ``log_dir`` (the stage dir's ``logs``) and ``read_roots`` (the card's
    ``read_roots`` for ``PATH+=`` containment, NF-2026-01108) are bound by the
    stage after construction, so :func:`host_runner` keeps its
    ``(workspace, scratch_root)`` call shape; while ``log_dir`` is ``None`` no
    per-command log is persisted.
    """

    def __init__(self, workspace: Any, scratch_root: Path) -> None:
        self.workspace = workspace
        self.scratch_root = scratch_root
        self.log_dir: Path | None = None
        self.read_roots: tuple[str, ...] = ()
        # NF-2026-01003: the stage's cap on ``-n auto``; ``None`` keeps the lane's own.
        self.xdist_workers: int | None = None
        # NF-2026-02952: bound for a sparse validation tree; a row missing a tracked
        # input expands the tree to full once, reruns, and is noted here.
        self.sparse_record: dict[str, Any] | None = None

    def __call__(self, argv: Sequence[str], cwd: Path) -> Row:
        if self.sparse_record is None:
            return self._call_once(argv, cwd)
        import shlex

        from . import worker_materialize, worker_workspace as ww

        tree = Path(self.workspace.path)
        git: dict[str, Any] = {
            "run": ww._run,
            "timeout": ww.WORKTREE_CREATE_TIMEOUT_SECONDS,
            "failure": lambda detail: HostStageError(
                "host_stage_tree_full_expansion_failed:" + detail
            ),
        }
        try:
            # The row's own pytest files (and their import closure) join first.
            command = [shlex.join([str(part) for part in argv])]
            tests = {
                *ww._extract_pytest_test_files(Path(self.workspace.repo), command),
                *ww._extract_pytest_test_files(tree, command),
            }
            worker_materialize.add_validation_closure(
                tree, self.workspace.repo, sorted(tests), record=self.sparse_record, **git
            )
            row: Row = worker_materialize.rerun_full_on_missing_input(
                tree, self.workspace.repo, lambda: self._call_once(argv, cwd),
                record=self.sparse_record, **git,
            )
        except Exception as exc:  # noqa: BLE001 -- a failed row naming the cause, never a pass
            return {
                "argv": list(argv),
                "returncode": None,
                "timed_out": False,
                "argv_error": f"{type(exc).__name__}:{exc}"[:300],
            }
        return row

    def _call_once(self, argv: Sequence[str], cwd: Path) -> Row:
        from .validation_runner import XDIST_AUTO_NUM_WORKERS_ENV

        try:
            built, env = validation_command(
                self.workspace, argv, self.scratch_root, read_roots=self.read_roots
            )
            if self.xdist_workers is not None:
                lane = env.get(XDIST_AUTO_NUM_WORKERS_ENV, "")
                cap = min(int(lane), self.xdist_workers) if lane.isdecimal() else self.xdist_workers
                env[XDIST_AUTO_NUM_WORKERS_ENV] = str(cap)
        except Exception as exc:  # noqa: BLE001 -- a failed row naming the cause, never a pass
            return {
                "argv": list(argv),
                "returncode": None,
                "timed_out": False,
                "argv_error": f"{type(exc).__name__}:{exc}"[:300],
            }
        row = self._run_bound(built, cwd, env)
        row["declared_argv"] = list(argv)
        from .validation_row_env import split_leading_assignments

        # NF-2026-01108: already validated by ``validation_command`` above.
        row_env_receipt = split_leading_assignments(argv)[0].receipt()
        if row_env_receipt is not None:
            row["row_env"] = row_env_receipt
        return row

    def _run_bound(self, built: Sequence[str], cwd: Path, env: Mapping[str, str]) -> Row:
        """:func:`run_argv` under the repository's row limits (NF-2026-02526).

        The limits are bound for this thread so the row's stall window is the
        repository's ``validation.stall_seconds`` and cleared afterwards; a
        limit that cannot be read leaves the default window in force and the
        row names why (``stall_limits_error``).
        """
        from . import validation_stall

        limits_error = ""
        bound = False
        try:
            validation_stall.bind_row_limits(Path(self.workspace.repo), None)
            bound = True
        except Exception as exc:  # noqa: BLE001 -- unreadable limit: the default window applies
            limits_error = f"{type(exc).__name__}:{exc}"[:300]
        try:
            row = run_argv(built, cwd, env=env, log_dir=self.log_dir)
        finally:
            if bound:
                validation_stall.clear_row_limits()
        if limits_error:
            row["stall_limits_error"] = limits_error
        return row


def host_runner(workspace: Any, scratch_root: Path) -> Runner:
    """The runner of one tree; ``scratch_root`` is the stage's own scratch, outside the candidate tree."""
    return HostRunner(workspace, scratch_root)


def _handle_runner(tree: TreeHandle) -> Runner:
    """A tree's own lane runner; there is no bare :func:`run_argv` (``env=None``) fallback."""
    if tree.runner is None:
        raise HostStageError("host_validation_error:no_runner")
    return tree.runner


def _row_failed(row: Mapping[str, Any]) -> bool:
    """A row failed: timed out, stalled (NF-2026-02526) or a non-zero/absent returncode."""
    return (
        bool(row.get("timed_out"))
        or bool(row.get("stalled"))
        or row.get("returncode") != 0
    )


def _routed_paths(spec: HostStageSpec, argv: Sequence[str]) -> set[str]:
    key = tuple(argv)
    return {path for route, paths in spec.env_skip_paths if route == key for path in paths}


def host_command_argv(spec: HostStageSpec, argv: Sequence[str]) -> list[str]:
    """*argv* as run on the host; a routed command also asks pytest for ``-rs`` skip reasons."""
    from . import validation_skip_audit

    flag = validation_skip_audit.SKIP_REPORT_FLAG
    if _routed_paths(spec, argv) and flag not in argv:
        return [*argv, flag]
    return list(argv)


def _routed_skip_scan(
    spec: HostStageSpec, argv: Sequence[str], row: Mapping[str, Any]
) -> tuple[set[str], Any]:
    """``(routed files, env-skip scan of the host row)``; the scan is ``None`` when unrouted."""
    routed = _routed_paths(spec, argv)
    if not routed:
        return routed, None
    from . import validation_runner, validation_skip_audit

    output = f"{row.get('stdout_tail') or ''}\n{row.get('stderr_tail') or ''}"
    outcomes = validation_runner.pytest_validation_evidence(output, 0).get("pytest_outcomes")
    expected = outcomes.get("skipped") if isinstance(outcomes, Mapping) else None
    scan = validation_skip_audit.scan_environment_skips(
        output, expected if isinstance(expected, int) else None, hint_scope=routed
    )
    return routed, scan


def _platform_skip_entries(row: Mapping[str, Any]) -> list[dict[str, str]]:
    """The well-formed ``host_platform_skips`` entries the stage recorded on *row*, in order."""
    from . import validation_skip_audit

    raw = row.get(validation_skip_audit.HOST_PLATFORM_SKIPS)
    entries: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, Mapping):
            continue
        location, reason = item.get("location"), item.get("reason")
        if isinstance(location, str) and location and isinstance(reason, str) and reason:
            entry = {"location": location, "reason": reason}
            if entry not in entries:
                entries.append(entry)
    return entries


def _platform_skip_extra(row: Mapping[str, Any]) -> dict[str, Any]:
    """The ``host_platform_skips`` field a stored row summary keeps; empty when there is none."""
    from . import validation_skip_audit

    entries = _platform_skip_entries(row)
    return {validation_skip_audit.HOST_PLATFORM_SKIPS: entries} if entries else {}


def host_platform_skips(
    spec: HostStageSpec,
    argv: Sequence[str],
    row: Mapping[str, Any],
    candidate_root: Path | None,
    base_root: Path | None,
) -> list[dict[str, str]]:
    """NF-2026-02933: the host row's pre-existing host-platform skips, ``[]`` for none.

    A routed skip the host reproduced whose source line is pre-existing per
    :func:`validation_skip_audit.is_preexisting_platform_skip` (sealed
    *candidate_root* line byte-identical in the canonical *base_root*). An
    unknown base, a row that already failed or an unrouted command yields none.
    """
    if base_root is None or candidate_root is None or _row_failed(row):
        return []
    routed, scan = _routed_skip_scan(spec, argv, row)
    if scan is None:
        return []
    from . import validation_skip_audit

    found: list[dict[str, str]] = []
    for item in scan.skips:
        location, reason = str(item.get("location") or ""), str(item.get("reason") or "")
        entry = {"location": location, "reason": reason}
        if entry not in found and validation_skip_audit.is_preexisting_platform_skip(
            location, reason, routed, candidate_root, base_root
        ):
            found.append(entry)
    return found


def _record_platform_skips(
    spec: HostStageSpec,
    argv: Sequence[str],
    row: Row,
    candidate_root: Path | None,
    base_root: Path | None,
) -> None:
    """Set *row*'s ``host_platform_skips`` from the stage's own classification (never the runner's)."""
    from . import validation_skip_audit

    row.pop(validation_skip_audit.HOST_PLATFORM_SKIPS, None)
    found = host_platform_skips(spec, argv, row, candidate_root, base_root)
    if found:
        row[validation_skip_audit.HOST_PLATFORM_SKIPS] = found


# NF-2026-02989: failure-row key naming the routed skips no rule exempted.
UNEXEMPT_HOST_SKIPS = "unexempt_host_skips"
UNEXEMPT_SKIPS_TEXT_CHARS = 2_000
# NF-2026-03030: stored-row key holding the unexempt verdict judged on the full output.
PERSISTED_UNEXEMPT_SKIPS = "host_unexempt_skips"


def _row_stops_stage(row: Mapping[str, Any]) -> bool:
    """A command row after which no further routed command runs: timed out, stalled or cancelled."""
    return bool(row.get("timed_out")) or bool(row.get("stalled")) or bool(row.get("cancelled"))


def unexempt_host_skips(
    spec: HostStageSpec, argv: Sequence[str], row: Mapping[str, Any]
) -> list[dict[str, str]]:
    """The host-reported skips that fail a routed command row, in report order; ``[]`` for none.

    NF-2026-02371: a skip in one of the files the command was routed to run,
    or one whose location cannot be read (fail closed). NF-2026-02630: a
    marker-less sandbox-hint skip in a routed file counts too. NF-2026-02933:
    except a pre-existing host-platform skip the stage recorded under
    ``host_platform_skips`` (same location and reason). An unrouted command
    has none.
    """
    routed, scan = _routed_skip_scan(spec, argv, row)
    if scan is None:
        return []
    from . import validation_skip_audit

    exempt = {(entry["location"], entry["reason"]) for entry in _platform_skip_entries(row)}
    found: list[dict[str, str]] = []
    for item in scan.skips:
        location, reason = str(item.get("location") or ""), str(item.get("reason") or "")
        if (location, reason) in exempt:
            continue
        path = validation_skip_audit.skip_location_path(location)
        entry = {"location": location, "reason": reason}
        if (path is None or path in routed) and entry not in found:
            found.append(entry)
    return found


def _unexempt_skips_text(skips: Sequence[Mapping[str, str]]) -> str:
    """One bounded human line naming *skips* as ``path:line (reason)``."""
    listed = "; ".join(
        f"{item.get('location') or '<unknown location>'} ({item.get('reason') or ''})"
        for item in skips
    )
    return f"{UNEXEMPT_HOST_SKIPS}: {listed}"[:UNEXEMPT_SKIPS_TEXT_CHARS]


def _persisted_unexempt_skips(row: Mapping[str, Any]) -> list[dict[str, str]] | None:
    """The unexempt verdict the stage persisted on *row*, ``None`` when absent or malformed.

    NF-2026-03030: computed on the full host output; the stored
    ``stdout_tail`` is truncated to :data:`SECTION_TAIL_CHARS`, so a stored row
    must never be re-scanned. ``None`` (a row from before the field, or an
    ill-formed value) makes the caller re-scan the row it has (fail closed).
    """
    raw = row.get(PERSISTED_UNEXEMPT_SKIPS)
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        location, reason = item.get("location"), item.get("reason")
        if not isinstance(location, str) or not isinstance(reason, str):
            return None
        entries.append({"location": location, "reason": reason})
    return entries


def judged_unexempt_skips(
    spec: HostStageSpec, argv: Sequence[str], row: Mapping[str, Any]
) -> list[dict[str, str]]:
    """The skips that fail *row*: its persisted verdict, else a re-scan of its own output."""
    persisted = _persisted_unexempt_skips(row)
    return persisted if persisted is not None else unexempt_host_skips(spec, argv, row)


def _unexempt_skips_extra(
    spec: HostStageSpec, argv: Sequence[str], row: Mapping[str, Any]
) -> dict[str, Any]:
    """The ``PERSISTED_UNEXEMPT_SKIPS`` field of a stored summary, judged on the FULL *row*."""
    return {PERSISTED_UNEXEMPT_SKIPS: unexempt_host_skips(spec, argv, row)[:MAX_REPORTED_PATHS]}


def host_command_failed(spec: HostStageSpec, argv: Sequence[str], row: Mapping[str, Any]) -> bool:
    """A host command row's verdict.

    Failed when the row itself failed (timeout, stall, non-zero returncode) or,
    for a command routed from an env-skip, when :func:`judged_unexempt_skips`
    names any skip (NF-2026-02371/02630; a pre-existing host-platform skip,
    NF-2026-02933, is exempt and that row is judged by its returncode). Every
    other command keeps the plain returncode judgment.
    """
    if _row_failed(row):
        return True
    return bool(judged_unexempt_skips(spec, argv, row))


def _classified(row: Row) -> Row:
    """*row* with the queue's SIGKILL classification (NF-2026-01003), if it has one.

    A row the stage itself killed (timeout, stall) already names its cause.
    """
    row.update(
        hub_resource_queue.sigkill_classification(
            row.get("returncode"), hub_killed=bool(row.get("timed_out") or row.get("stalled"))
        )
    )
    return row


def _exhausted_row(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The classification of the first row the host killed, or ``None``."""
    for row in rows:
        if row.get("failure_class") == hub_resource_queue.RESOURCE_EXHAUSTED:
            return {key: row[key] for key in hub_resource_queue.CLASSIFICATION_KEYS if key in row}
    return None


_SUMMARY_KEYS = (
    "argv", "declared_argv", "returncode", "timed_out", "duration_seconds", "spawn_error",
    "argv_error", "failed_tests", "executable", "env_path", "stdout_log", "stderr_log",
    "log_error", "stalled", "stall_reason", "stall_limits_error", "failure_excerpt",
    *hub_resource_queue.CLASSIFICATION_KEYS,
)


def _section_tail(value: object) -> str:
    return str(value or "")[-SECTION_TAIL_CHARS:]


def _row_summary(row: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    """One row as stored and shown; ``output_tail`` stays, the streams are also kept apart.

    NF-2026-01090: ``stdout_tail`` / ``stderr_tail`` each keep their own last
    :data:`SECTION_TAIL_CHARS`, so a long stdout never pushes out the stderr
    that names the failure; ``executable`` / ``env_path`` / the log paths
    label what ran and where its full bounded output is.
    """
    summary = {key: row.get(key) for key in _SUMMARY_KEYS if key in row}
    summary["output_tail"] = (
        str(row.get("stdout_tail") or "") + str(row.get("stderr_tail") or "")
    )[-SECTION_TAIL_CHARS:]
    summary["stdout_tail"] = _section_tail(row.get("stdout_tail"))
    summary["stderr_tail"] = _section_tail(row.get("stderr_tail"))
    summary.update(extra)
    return summary


_PROCESS_RECORD_KEYS = (
    "argv", "argv0", "argc", "declared_argv", "returncode", "status", "timed_out", "executable",
    "env_path", "stdout_log", "stderr_log",
)
_PROCESS_TAIL_KEYS = ("stdout_tail", "stderr_tail", "output_tail")


def _error_code(exc: BaseException) -> str:
    """The stable error code of a raise: the text before the first ``:``."""
    return (str(exc).split(":", 1)[0] or type(exc).__name__)[:200]


def failing_step_record(step: str, exc: BaseException) -> dict[str, Any]:
    """The failing-step record kept in ``result.json`` when a stage step raised.

    NF-2026-01090: step name, the stable error code (the text before the first
    ``:``) and the full bounded message; when the raise carries the receipt of
    a process it ran (``receipt`` / ``row`` on the exception or its cause
    chain, e.g. ``workspace_prepare``), that process's argv/returncode/tails.
    """
    message = f"{type(exc).__name__}:{exc}"[:500]
    record: dict[str, Any] = {
        "step": step,
        "error_code": _error_code(exc),
        "error": message,
    }
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen and len(seen) < 8:
        seen.add(id(link))
        for attribute in ("receipt", "row"):
            process = getattr(link, attribute, None)
            if isinstance(process, Mapping):
                for key in _PROCESS_RECORD_KEYS:
                    if key in process:
                        record[key] = process[key]
                for key in _PROCESS_TAIL_KEYS:
                    if key in process:
                        record[key] = _section_tail(process[key])
                return record
        link = link.__cause__ or link.__context__
    return record


def _run_parallel(jobs: list[tuple[list[str], Path]], runner: Runner, workers: int) -> list[Row]:
    """Run jobs at most ``workers`` at a time; rows come back in job order."""
    if len(jobs) <= 1 or workers <= 1:
        return [runner(argv, cwd) for argv, cwd in jobs]
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="host-sweep") as pool:
        return list(pool.map(lambda job: runner(job[0], job[1]), jobs))


def pytest_argv(python: str, tests: Sequence[str]) -> list[str]:
    """The declared shard command; each tree's runner resolves it like the lane does."""
    return [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=no", "-rfE", *tests]


def run_sweep(
    tree: Path,
    tests: Sequence[str],
    processes: int,
    *,
    runner: Runner,
    python: str,
    build_base: Callable[[], TreeHandle],
    base_oid: str,
    cpu_capacity: int | None = None,
    base_runner: Callable[[TreeHandle], Runner] | None = None,
) -> dict[str, Any]:
    """Sharded sweep on ``tree``; failing shards judged against the base tree.

    ``base_runner`` picks the base tree's own runner; without one ``runner``
    runs the base shards too.
    """
    from . import process_launcher_validation as plv
    from .worker_workspace import WorkspaceError

    for test in tests:
        # Declared ids are lexically checked at card creation; here each one's
        # file must also resolve inside this tree (no symlinked escape). The
        # same id escapes on every rerun, so this is a final failure, never a
        # transient error that accept would re-run.
        # A sweep of the tree root ('.') selects the whole tree; it is not an escape.
        if _node_id_path(tree, test) is None and posixpath.normpath(_test_path(test)) != ".":
            return {
                "requested_processes": int(processes),
                "test_count": len(tests),
                "shards": [],
                "detail": f"sweep_test_outside_tree:{test}"[:200],
                "passed": False,
            }
    bound = stage_worker_bound(cpu_capacity)
    effective = max(1, min(int(processes), bound, len(tests)))
    shards = [tuple(tests[index::effective]) for index in range(effective)]
    rows = [
        _classified(row)
        for row in _run_parallel(
            [(pytest_argv(python, shard), tree) for shard in shards], runner, effective
        )
    ]
    record: dict[str, Any] = {
        "requested_processes": int(processes),
        "process_bound": bound,
        "processes": effective,
        "test_count": len(tests),
        "shards": [
            _row_summary(row, shard=index, test_count=len(shards[index]))
            for index, row in enumerate(rows)
        ],
    }
    killed = _exhausted_row(rows)
    if killed is not None:
        # NF-2026-01003: a shard the host killed reported nothing to judge on base.
        record.update({hub_resource_queue.RESOURCE_EXHAUSTED: killed, "passed": False})
        return record
    failing = [index for index, row in enumerate(rows) if _row_failed(row)]
    unparsed: list[int] = []
    candidate_ids: dict[int, frozenset[str]] = {}
    for index in failing:
        try:
            ids = plv.pytest_failed_node_ids(rows[index])
        except WorkspaceError:
            unparsed.append(index)
            continue
        # A reported id that is not one of this shard's declared tests, or whose
        # file leaves the tree, is never judged against base nor put on a base
        # pytest argv: the whole shard fails closed as unparsed.
        if all(_node_id_admitted(tree, node_id, shards[index]) for node_id in ids):
            candidate_ids[index] = ids
        else:
            unparsed.append(index)
    base_rows: dict[int, Row] = {}
    if candidate_ids:
        base = build_base()
        # NF-2026-03240: the comparison names the commit the base replay actually ran on.
        base_oid = str((getattr(base, "record", None) or {}).get("base_oid") or base_oid)
        try:
            order: list[int] = []
            jobs: list[tuple[list[str], Path]] = []
            for index, ids in candidate_ids.items():
                on_base_paths = {node_id: _node_id_path(base.path, node_id) for node_id in ids}
                if any(path is None for path in on_base_paths.values()):
                    unparsed.append(index)
                    continue
                # A failing test whose file is absent on base cannot be red there.
                present = sorted(
                    node_id for node_id, path in on_base_paths.items() if path and path.exists()
                )
                if present:
                    order.append(index)
                    jobs.append((pytest_argv(python, present), base.path))
            on_base = base_runner(base) if base_runner is not None else runner
            for index, row in zip(order, _run_parallel(jobs, on_base, effective)):
                base_rows[index] = _classified(row)
        finally:
            base.cleanup()
        killed = _exhausted_row(base_rows.values())
        if killed is not None:
            # A killed base shard judges nothing, so the candidate is not judged either.
            record.update({hub_resource_queue.RESOURCE_EXHAUSTED: killed, "passed": False})
            return record
        for index in set(unparsed) & set(candidate_ids):
            del candidate_ids[index]
    new: set[str] = set()
    pre_existing: set[str] = set()
    new_count = pre_existing_count = 0
    for index in candidate_ids:
        judged = dict(rows[index])
        try:
            plv._record_pytest_suite_vs_base(
                judged, base_rows.get(index, {"returncode": 0}), base_oid
            )
        except WorkspaceError as exc:
            if str(exc) != "baseline_pytest_new_failures":
                unparsed.append(index)
                continue
        comparison = judged["baseline_comparison"]
        new.update(comparison["new_failures"])
        pre_existing.update(comparison["pre_existing"])
        new_count += int(comparison["new_count"])
        pre_existing_count += int(comparison["pre_existing_count"])
    if not failing:
        outcome = "sweep_passed"
    elif new_count:
        outcome = "baseline_new_failures"
    elif unparsed:
        outcome = "sweep_unparsed"
    else:
        outcome = "baseline_no_new_failures"
    record["comparison"] = {
        "schema_id": "aiworkhub.baseline_comparison.v1",
        "kind": "pytest_suite_vs_base",
        "outcome": outcome,
        "base_oid": base_oid,
        "new_count": new_count,
        "pre_existing_count": pre_existing_count,
        "new_failures": sorted(new)[: plv.PYTEST_FAILED_ID_CAP],
        "pre_existing": sorted(pre_existing)[: plv.PYTEST_FAILED_ID_CAP],
        "unparsed_shards": sorted(set(unparsed)),
    }
    record["passed"] = outcome in ("sweep_passed", "baseline_no_new_failures")
    return record


# ------------------------------------------------------------- generated files


def _hash_path(path: Path) -> str | None:
    """sha256 of a regular file, ``None`` when absent, a marker for anything else."""
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return "not_regular_file"
        # Read in fixed-size chunks by hashlib.file_digest (requires-python >= 3.12).
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _memo_hash(hashes: dict[str, str | None] | None, path: Path) -> str | None:
    """``_hash_path`` once per path within one ``hashes`` memo; ``None`` memo hashes every time."""
    if hashes is None:
        return _hash_path(path)
    key = str(path)
    if key not in hashes:
        hashes[key] = _hash_path(path)
    return hashes[key]


def snapshot(tree: Path, paths: Iterable[str]) -> dict[str, str | None]:
    return {relative: _hash_path(tree / relative) for relative in paths}


def detect_generated(
    before: Mapping[str, str | None], tree: Path, changed_after: Iterable[str]
) -> dict[str, str | None]:
    """Paths whose bytes the host commands changed, with their new digest.

    The stage's own per-command scratch (:data:`HOST_SCRATCH_DIR`) is never one.
    """
    after = set(changed_after)
    generated: dict[str, str | None] = {}
    for relative in sorted(after | set(before)):
        if relative.replace("\\", "/").split("/", 1)[0] == HOST_SCRATCH_DIR:
            continue
        now = _hash_path(tree / relative)
        if relative not in before or before[relative] != now:
            generated[relative] = now
    return generated


SEALED_REWRITE_REFUSAL = "sealed_candidate_path_rewritten"
SEALED_MUTATED_DETAIL = "sealed_candidate_mutated"


def partition_generated(
    generated: Mapping[str, str | None],
    allowed_writes: Iterable[str],
    *,
    sealed: Iterable[str] = (),
) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """``(joinable, outside_allowed_writes, refused)``; only regular in-scope files join.

    NF-2026-02523: a path in ``sealed`` (a sealed candidate output) is never
    joinable even inside ``allowed_writes``: its sealed bytes are what review
    saw and what the evidence audit's required-output record pins, so a host
    command rewriting it is refused as :data:`SEALED_REWRITE_REFUSAL`.
    """
    allowed = set(allowed_writes)
    sealed_set = set(sealed)
    joinable: dict[str, str] = {}
    outside: list[str] = []
    refused: dict[str, str] = {}
    for relative, digest in sorted(generated.items()):
        if relative not in allowed:
            outside.append(relative)
        elif relative in sealed_set:
            refused[relative] = SEALED_REWRITE_REFUSAL
        elif digest is None:
            refused[relative] = "deletion_not_joined"
        elif digest == "not_regular_file":
            refused[relative] = "not_regular_file"
        else:
            joinable[relative] = digest
    return joinable, outside, refused


def sealed_candidate_snapshot(candidate_root: Path, sealed: Iterable[str]) -> dict[str, str | None]:
    """The sealed candidate's own bytes (sha256, ``None`` = absent) for each sealed path."""
    return {relative: _hash_path(_contained(candidate_root, relative)) for relative in sorted(set(sealed))}


def sealed_candidate_mutation(
    candidate_root: Path, sealed_hashes: Mapping[str, str | None]
) -> str | None:
    """``sealed_candidate_mutated:<path>`` for the first sealed path whose bytes moved, else ``None``."""
    for relative, digest in sorted(sealed_hashes.items()):
        if _hash_path(_contained(candidate_root, relative)) != digest:
            return f"{SEALED_MUTATED_DETAIL}:{relative}"[:200]
    return None


def _contained(root: Path, relative: str) -> Path:
    pure = PurePosixPath(relative)
    if not relative or pure.is_absolute() or ".." in pure.parts or _DRIVE.match(relative):
        raise HostStageError(f"host_generated_path_invalid:{relative}"[:200])
    target = root.joinpath(*pure.parts)
    resolved_root = root.resolve()
    if resolved_root not in target.resolve().parents:
        raise HostStageError(f"host_generated_path_escapes:{relative}"[:200])
    return target


def _missing_parents(root: Path, target: Path) -> list[Path]:
    """Directories between ``root`` and ``target`` that do not exist yet, outermost first."""
    missing: list[Path] = []
    parent = target.parent
    while parent != root and not parent.exists():
        missing.append(parent)
        parent = parent.parent
    return list(reversed(missing))


def join_and_reseal(
    candidate_root: Path,
    tree: Path,
    joinable: Mapping[str, str],
    *,
    reseal: Callable[..., dict[str, Any]],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Reseal first, copy afterwards; any failure leaves the candidate at its sealed state.

    Every file is digest-checked and staged beside its target (nothing visible
    yet), then ``reseal(changes, event)`` records the new sealed hashes, and
    only then are the staged files moved into place. A reseal failure discards
    the staging; a move failure restores every replaced file and reverts the
    reseal with ``reseal(previous, reverted_event, previously_absent)``.
    """
    staged: list[tuple[str, Path, Path]] = []
    created: list[Path] = []
    replaced: list[tuple[Path, bytes | None]] = []
    joined: dict[str, str] = {}
    resealed: dict[str, Any] | None = None
    try:
        for relative, digest in sorted(joinable.items()):
            source, target = _contained(tree, relative), _contained(candidate_root, relative)
            data = source.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise HostStageError(f"host_generated_changed_during_join:{relative}"[:200])
            missing = _missing_parents(candidate_root, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            created.extend(missing)
            staging = target.with_name(f".{target.name}.host-stage-{uuid.uuid4().hex[:8]}")
            staged.append((relative, staging, target))
            staging.write_bytes(data)
            joined[relative] = digest
        resealed = reseal(joined, GENERATED_JOINED_EVENT)
        for _relative, staging, target in staged:
            previous = target.read_bytes() if target.is_file() else None
            platform_io.atomic_replace(staging, target)
            replaced.append((target, previous))
    except BaseException:
        for target, previous in reversed(replaced):
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(previous)
        for _relative, staging, _target in staged:
            staging.unlink(missing_ok=True)
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:  # not empty: something else lives there, keep it
                pass
        if resealed is not None:
            # Files are back at their sealed bytes; put the sealed hashes back too:
            # entries that existed (a sealed deletion stays a deletion) are
            # restored, entries this join added are dropped.
            reseal(
                resealed["previous"], GENERATED_REVERTED_EVENT, resealed["previously_absent"]
            )
        raise
    assert resealed is not None
    return joined, resealed


def reseal_generated(
    db_path: Path,
    task_id: str,
    request_id: str,
    changes: Mapping[str, str | None],
    *,
    event: str = GENERATED_JOINED_EVENT,
    absent: Iterable[str] = (),
) -> dict[str, Any]:
    """Re-record sealed candidate hashes plus one audit event.

    ``changes`` sets entries exactly as the sealed evidence spells them: a
    sha256, or ``None`` -- the sealed record of a path the candidate DELETES,
    which stays a deletion. Removing an entry is never inferred from a value;
    it is the separate ``absent`` set. The payload's ``previous`` (entries that
    existed, deletions included) and ``previously_absent`` restore the seal
    exactly when passed back as ``changes`` and ``absent``.
    """
    from . import task_store

    dropped = {str(relative) for relative in absent}
    if dropped & set(changes):
        raise HostStageError("host_reseal_change_and_drop_overlap")
    for relative, digest in changes.items():
        if digest is not None and (type(digest) is not str or not _SHA256.fullmatch(digest)):
            raise HostStageError(f"host_reseal_digest_invalid:{relative}"[:200])
    with task_store._write_connection(Path(db_path)) as conn:
        task_store._begin_immediate(conn)
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise HostStageError("host_reseal_task_missing")
        card = json.loads(row["card_json"])
        terminal = card.get("terminal_review") if isinstance(card, dict) else None
        evidence = terminal.get("evidence") if isinstance(terminal, dict) else None
        identity = evidence.get("request_identity") if isinstance(evidence, dict) else None
        hashes = evidence.get("changed_path_hashes") if isinstance(evidence, dict) else None
        if (
            not isinstance(identity, dict)
            or str(identity.get("request_id") or "") != request_id
            or not isinstance(hashes, dict)
        ):
            conn.rollback()
            raise HostStageError("host_reseal_sealed_evidence_mismatch")
        assert isinstance(evidence, dict)
        previous = {relative: hashes[relative] for relative in sorted(changes) if relative in hashes}
        previously_absent = sorted(relative for relative in changes if relative not in hashes)
        updated = {key: value for key, value in hashes.items() if key not in dropped}
        updated.update(changes)
        evidence["changed_path_hashes"] = dict(sorted(updated.items()))
        if isinstance(evidence.get("changed_paths"), list):
            evidence["changed_paths"] = sorted(
                (set(evidence["changed_paths"]) | set(changes)) - dropped
            )
        now = _now()
        conn.execute(
            "UPDATE tasks SET card_json = ?, updated_at = ? WHERE task_id = ?",
            (json.dumps(card, ensure_ascii=False, sort_keys=True), now, task_id),
        )
        payload = {
            "schema_id": RESEAL_SCHEMA_ID,
            "request_id": request_id,
            "joined": dict(sorted(changes.items())),
            "dropped": sorted(dropped),
            "previous": previous,
            "previously_absent": previously_absent,
        }
        conn.execute(
            "INSERT INTO task_events (task_id, event, runner, payload_json, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (task_id, event, "coordinator", json.dumps(payload, sort_keys=True), now),
        )
        conn.commit()
    return payload


# ------------------------------------------------------------------ state files


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stage_state_root(repo_root: str | os.PathLike[str]) -> Path:
    return Path(repo_root) / ".aiworkhub" / "runtime" / "host_stage"


def stage_dir(repo_root: str | os.PathLike[str], request_id: str) -> Path:
    return stage_state_root(repo_root) / _validated_request_id(request_id)


def _validated_request_id(request_id: str) -> str:
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise HostStageError("host_stage_request_id_invalid")
    return request_id


def _base36(value: int, width: int) -> str:
    """``value`` as exactly ``width`` base36 digits (low digits; lowercase)."""
    digits = []
    for _ in range(width):
        value, digit = divmod(value, len(_LEAF_ALPHABET))
        digits.append(_LEAF_ALPHABET[digit])
    return "".join(reversed(digits))


def neutral_scratch_root(repo_root: str | os.PathLike[str], request_id: str) -> Path:
    """The stage's per-command scratch: ``<repo>/.aiworkhub/temp/<request key>``.

    The request key is ``SCRATCH_KEY_CHARS`` base36 characters of the request
    id's sha256: deterministic per request id, fixed length whatever the id
    looks like, and short enough that a command's TEMP leaf leaves room for a
    nested helper cwd under the Windows limit (NF-2026-01081). The
    repository's neutral temp area, never under ``.aiworkhub/runtime`` and
    never inside a candidate tree, so a test's own AIWORKHUB_WORKTREE_ROOT is
    not a foreign worktree root (NF-2026-02394). Removed by the stage.
    """
    digest = hashlib.sha256(_validated_request_id(request_id).encode("utf-8")).digest()
    key = _base36(int.from_bytes(digest, "big"), SCRATCH_KEY_CHARS)
    return Path(repo_root) / ".aiworkhub" / "temp" / key


def legacy_scratch_root(repo_root: str | os.PathLike[str], request_id: str) -> Path:
    """The pre-NF-2026-01081 scratch ``<repo>/.aiworkhub/temp/host_stage/<request_id>``."""
    return (
        Path(repo_root) / ".aiworkhub" / "temp" / LEGACY_HOST_STAGE_SCRATCH
        / _validated_request_id(request_id)
    )


# NF-2026-03132: a scratch root whose stage died is never removed by the stage;
# the janitor collects it once nothing under it changed for this long, at most
# this many per pass (oldest first), so a large backlog drains over a few passes.
SCRATCH_ABANDONED_SECONDS = 24 * 3600
SCRATCH_GC_MAX_PER_PASS = 40


def _scratch_newest_mtime(path: Path) -> float:
    """Newest mtime of ``path`` and its direct children; ``OSError`` when unreadable."""
    newest = os.lstat(path).st_mtime
    with os.scandir(path) as entries:
        for entry in entries:
            newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
    return newest


def _live_scratch_keys(repo_root: str | os.PathLike[str]) -> set[str] | None:
    """Scratch keys of every request whose running marker is live; ``None`` = unknown.

    The key is a hash of the request id, so it is computed forwards from each
    request directory of the stage state root. A state root that cannot be
    listed (a missing one holds no run) or a marker that cannot be read leaves
    the protected set unknown, never empty.
    """
    state_root = stage_state_root(repo_root)
    try:
        names = sorted(os.listdir(state_root))
    except FileNotFoundError:
        return set()
    except OSError:
        return None
    keys: set[str] = set()
    for name in names:
        if not _REQUEST_ID.fullmatch(name):
            continue  # cannot be a request directory, so no scratch key derives from it
        directory = state_root / name
        marker = _read_json(directory / RUNNING_FILE)
        if marker is None:
            continue
        if marker.get("state") == "unreadable":
            return None
        if running_marker_live(directory):
            keys.add(neutral_scratch_root(repo_root, name).name)
    return keys


def abandoned_scratch_roots(
    repo_root: str | os.PathLike[str], *, now: float | None = None
) -> list[Path]:
    """Scratch roots under ``<repo>/.aiworkhub/temp`` that no stage can still use.

    A real directory (never a symlink or junction) named by exactly
    ``SCRATCH_KEY_CHARS`` base36 characters that is not the scratch root of a
    request with a live running marker and whose own mtime and that of every
    direct child are older than ``SCRATCH_ABANDONED_SECONDS``. Oldest first, at
    most ``SCRATCH_GC_MAX_PER_PASS``. Empty (fail closed) when the live set is
    unknown.
    """
    from .dependency_trees import is_link

    temp = Path(repo_root) / ".aiworkhub" / "temp"
    if is_link(temp) or is_link(temp.parent):
        return []
    protected = _live_scratch_keys(repo_root)
    if protected is None:
        return []
    try:
        names = os.listdir(temp)
    except OSError:
        return []
    cutoff = (time.time() if now is None else now) - SCRATCH_ABANDONED_SECONDS
    found: list[tuple[float, str]] = []
    for name in names:
        if (
            len(name) != SCRATCH_KEY_CHARS
            or any(char not in _LEAF_ALPHABET for char in name)
            or name in protected
        ):
            continue
        path = temp / name
        try:
            if is_link(path) or not path.is_dir():
                continue
            newest = _scratch_newest_mtime(path)
        except OSError:
            continue  # unreadable: kept
        if newest < cutoff:
            found.append((newest, name))
    found.sort()
    return [temp / name for _newest, name in found[:SCRATCH_GC_MAX_PER_PASS]]


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}")
    try:
        staging.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str), encoding="utf-8"
        )
        platform_io.atomic_replace(staging, path)
    finally:
        platform_io.retrying_unlink(staging, missing_ok=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    """``None`` when absent; an ``unreadable`` record (never a pass) otherwise."""
    try:
        # A state file replaced by its owner right now denies the open on Windows.
        raw = platform_io.retrying_read_bytes(path, MAX_STATE_FILE_BYTES + 1)
        if len(raw) > MAX_STATE_FILE_BYTES:
            return {"state": "unreadable", "reason": "too_large"}
        payload = json.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        # Absent (renamed away between the owner's write and this read), not unreadable.
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {"state": "unreadable", "reason": type(exc).__name__}
    return payload if isinstance(payload, dict) else {"state": "unreadable", "reason": "not_object"}


def read_result(repo_root: str | os.PathLike[str], request_id: str) -> dict[str, Any] | None:
    try:
        directory = stage_dir(repo_root, request_id)
    except HostStageError:
        return {"state": "unreadable", "reason": "request_id_invalid"}
    return _read_json(directory / RESULT_FILE)


def _runtime_version() -> str | None:
    """The running aiworkhub version; ``None`` when it cannot be imported."""
    try:
        from ._version import __version__
    except ImportError:
        return None
    return str(__version__)


def implementation_digest() -> str:
    """sha256 over the runtime version and this module's own bytes (NF-2026-01087).

    ``""`` when either cannot be read: an unreadable implementation never
    matches a stamped result, so the stage reruns (fails closed).
    """
    version = _runtime_version()
    if version is None:
        return ""
    try:
        source = Path(__file__).read_bytes()
    except OSError:
        return ""
    digest = hashlib.sha256()
    digest.update(version.encode("utf-8"))
    digest.update(b"\0")
    digest.update(source)
    return digest.hexdigest()


def version_stamp() -> dict[str, Any]:
    """The schema/runtime stamp of result.json, the running marker and launch.json.

    NF-2026-02766. An unreadable runtime version stamps ``""``, which no
    runtime reads as compatible (fails closed: refused by name, restarted).
    """
    return {
        SCHEMA_VERSION_FIELD: STAGE_SCHEMA_VERSION,
        RUNTIME_VERSION_FIELD: _runtime_version() or "",
    }


def _stamped_version(record: Mapping[str, Any]) -> str:
    """How this runtime reads ``record``'s version stamp: one of the ``STAMP_*`` names.

    ``unversioned`` carries neither field (written before NF-2026-02766);
    ``incompatible`` a schema outside ``COMPATIBLE_STAGE_SCHEMA_VERSIONS``, a
    non-int schema or an empty/non-string runtime; ``current`` exactly this
    runtime and schema; ``compatible`` another runtime on a compatible schema.
    """
    if SCHEMA_VERSION_FIELD not in record and RUNTIME_VERSION_FIELD not in record:
        return STAMP_UNVERSIONED
    schema = record.get(SCHEMA_VERSION_FIELD)
    runtime = record.get(RUNTIME_VERSION_FIELD)
    if (
        type(schema) is not int
        or schema not in COMPATIBLE_STAGE_SCHEMA_VERSIONS
        or not isinstance(runtime, str)
        or not runtime
    ):
        return STAMP_INCOMPATIBLE
    ours = _runtime_version()
    if ours and runtime == ours and schema == STAGE_SCHEMA_VERSION:
        return STAMP_CURRENT
    return STAMP_COMPATIBLE


def _version_label(record: Mapping[str, Any]) -> str:
    """``<runtime>@schema<n>``; untrusted text outside ``_VERSION_TEXT`` reads ``invalid``."""
    if SCHEMA_VERSION_FIELD not in record and RUNTIME_VERSION_FIELD not in record:
        return STAMP_UNVERSIONED
    runtime = record.get(RUNTIME_VERSION_FIELD)
    schema = record.get(SCHEMA_VERSION_FIELD)
    text = runtime if isinstance(runtime, str) and _VERSION_TEXT.fullmatch(runtime) else "invalid"
    level = str(schema) if type(schema) is int else "invalid"
    return f"{text}@schema{level}"


def version_skew_refusal(record: Mapping[str, Any]) -> str:
    """``host_stage_version_skew:<theirs>:<ours>`` for a record another runtime wrote."""
    theirs = _version_label(record)
    ours = _version_label(version_stamp())
    return f"{VERSION_SKEW_REFUSAL}:{theirs}:{ours}"[:200]


class _BaseInputsOverflow(Exception):
    """The selected test inputs exceed ``MAX_BASE_INPUT_FILES`` files."""


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _base_input_entries(
    root: Path,
    spec: HostStageSpec,
    *,
    hashes: dict[str, str | None] | None = None,
) -> dict[str, str]:
    """``{relative posix path: token}`` for every selected test input under ``root``.

    Tokens: ``file:<sha256>``, ``dir`` (its files are entries of their own),
    ``absent``, ``other`` (neither file nor directory) and ``unresolved`` (no
    contained relative path, e.g. the root itself). A host-command token counts
    only while it names an existing canonical file, so ``git``/``pytest``/``.``
    never widen the selection. Raises ``OSError`` when a present input cannot
    be read and ``_BaseInputsOverflow`` past ``MAX_BASE_INPUT_FILES`` files.
    """
    entries: dict[str, str] = {}
    files = 0

    def resolve(relative: str) -> Path | None:
        try:
            return _contained(root, relative)
        except HostStageError:
            return None

    def add_file(relative: str, path: Path) -> None:
        nonlocal files
        if relative in entries:
            return
        files += 1
        if files > MAX_BASE_INPUT_FILES:
            raise _BaseInputsOverflow(relative)
        # The stage's one file hasher: a symlink is a marker, a vanished file None.
        # A symlink to a regular file inside root also carries the target's bytes, so an
        # edit to the target moves the digest; any other link keeps the bare marker.
        entries[relative] = f"file:{_memo_hash(hashes, path) or 'absent'}"
        if path.is_symlink():
            target = path.resolve()
            if root.resolve() in target.parents and target.is_file():
                entries[relative] += f":{_memo_hash(hashes, target) or 'absent'}"

    def add(relative: str) -> None:
        if relative in entries:
            return
        path = resolve(relative)
        if path is None:
            entries[relative] = "unresolved"
        elif path.is_file():
            add_file(relative, path)
        elif path.is_dir():
            entries[relative] = "dir"
            for current, dirs, names in os.walk(path, onerror=_raise_walk_error):
                dirs[:] = sorted(
                    name for name in dirs if name not in _BASE_WALK_SKIP_DIRS and not name.startswith(".")
                )
                for name in sorted(names):
                    full = Path(current) / name
                    add_file(full.relative_to(root).as_posix(), full)
        elif path.is_symlink() or path.exists():
            entries[relative] = "other"
        else:
            entries[relative] = "absent"

    def normalized(raw: str) -> str:
        return posixpath.normpath(_test_path(raw))

    selected = [normalized(test) for test in spec.sweep_tests]
    selected += [normalized(path) for _argv, paths in spec.env_skip_paths for path in paths]
    for argv in spec.commands:
        for token in argv:
            if _node_id_lexically_valid(token):
                path = resolve(normalized(token))
                if path is not None and path.is_file():
                    selected.append(normalized(token))
    for relative in selected:
        add(relative)
    # The conftest.py chain above each selected input is part of its test inputs;
    # each distinct conftest path is probed once per call, found or not.
    probed: set[str] = set()
    for relative, token in list(entries.items()):
        if token == "unresolved":
            continue
        parts = PurePosixPath(relative).parts
        for depth in range(len(parts)):
            conftest = "/".join((*parts[:depth], "conftest.py"))
            if conftest in probed or conftest in entries:
                continue
            probed.add(conftest)
            path = resolve(conftest)
            if path is not None and path.is_file():
                add_file(conftest, path)
    # NF-2026-03059: a selected test imports the canonical source tree, so a
    # source module another card changed makes the base differ. Only a spec
    # that selects a test file reads it: a spec of tool commands imports nothing.
    if any(token.startswith("file:") for token in entries.values()):
        for current, dirs, names in os.walk(root, onerror=_raise_walk_error):
            dirs[:] = sorted(
                name
                for name in dirs
                if name not in _BASE_WALK_SKIP_DIRS
                and name not in _SOURCE_WALK_SKIP_DIRS
                and not name.startswith(".")
            )
            for name in sorted(names):
                if _is_source_module_name(name):
                    full = Path(current) / name
                    add_file(full.relative_to(root).as_posix(), full)
    return entries


def canonical_base_digest(
    repo_root: str | os.PathLike[str],
    spec: HostStageSpec | None,
    *,
    hashes: dict[str, str | None] | None = None,
) -> str:
    """sha256 over the canonical bytes of the stage's selected test inputs (NF-2026-01129).

    Read from ``repo_root``, the canonical working tree the combined candidate
    tree is built from, on both sides: the stage computes it before building
    its tree and stamps it, accept recomputes it, so a result computed on
    another base is absent. A missing input is a stable ``absent`` entry and an
    empty selection a constant digest; ``""`` (matches nothing, so the stage
    reruns -- fails closed) when there is no spec, an input cannot be read, or
    the selection exceeds ``MAX_BASE_INPUT_FILES`` files.
    """
    if spec is None:
        return ""
    try:
        entries = _base_input_entries(Path(repo_root), spec, hashes=hashes)
    except (OSError, _BaseInputsOverflow):
        return ""
    return _entries_digest(BASE_DIGEST_SCHEMA, entries)


def _entries_digest(schema: bytes, entries: Mapping[str, str]) -> str:
    """The stage's one stamp digest: sha256 of ``schema`` then each sorted entry."""
    digest = hashlib.sha256(schema)
    for relative in sorted(entries):
        digest.update(b"\0" + relative.encode("utf-8", "surrogateescape"))
        digest.update(b"\0" + entries[relative].encode("ascii"))
    return digest.hexdigest()


def card_canonical_base_digest(repo_root: str | os.PathLike[str], card: object) -> str:
    """``canonical_base_digest`` of the card's own host spec; ``""`` when it has none."""
    try:
        spec = parse_host_spec(card)
    except HostStageError:
        return ""
    return canonical_base_digest(repo_root, spec)


def canonical_changed_paths_digest(
    repo_root: str | os.PathLike[str], paths: Iterable[str]
) -> str:
    """sha256 over the canonical bytes of the candidate-changed ``paths`` (NF-2026-02557).

    Read from ``repo_root``, the canonical working tree, on both sides: the stage
    before building its tree, accept on every call. A missing file is a stable
    ``absent`` entry. ``""`` (matches nothing, so the stage reruns -- fails
    closed) for no paths, more than ``MAX_BASE_INPUT_FILES`` of them, a path
    that is not a contained relative path, or a file that cannot be read.
    """
    selected = sorted({str(path) for path in paths})
    if not selected or len(selected) > MAX_BASE_INPUT_FILES:
        return ""
    root = Path(repo_root)
    try:
        entries = {
            relative: f"file:{_hash_path(_contained(root, relative)) or 'absent'}"
            for relative in selected
        }
    except (OSError, HostStageError):
        return ""
    return _entries_digest(CHANGED_DIGEST_SCHEMA, entries)


def _merge_conflict_path(step: str, exc: BaseException) -> str | None:
    """The conflicting path of a ``promotion_merge_conflict`` raised building the tree.

    Only a ``WorkspaceError`` whose stable code (``failing_step_record``'s:
    the text before the first ``:``) is ``promotion_merge_conflict`` at step
    ``tree_build``; ``None`` for anything else, which stays a transient error.
    """
    if step != "tree_build":
        return None
    from .worker_workspace import WorkspaceError

    if not isinstance(exc, WorkspaceError):
        return None
    if _error_code(exc) != MERGE_CONFLICT_CODE:
        return None
    rest = str(exc).partition(":")[2]
    # ``promotion_merge_conflict:<path>:conflicts=<n>`` plus conflict_detail().
    path = rest.partition(":conflicts=")[0]
    return path or None


def _is_merge_conflict_result(result: Mapping[str, Any]) -> bool:
    """A result recording the NF-2026-02557 merge-conflict failure."""
    detail = result.get("detail")
    return CHANGED_DIGEST_FIELD in result or (
        isinstance(detail, str) and detail.startswith(MERGE_CONFLICT_DETAIL + ":")
    )


def _result_is_final(
    result: Mapping[str, Any] | None,
    base_digest: str,
    correction_digest: str = "",
    changed_digest: str = "",
) -> bool:
    """A persisted result accept may judge: present, not a transient ``error``,
    stamped by this very stage implementation, computed on the canonical
    base ``base_digest`` (NF-2026-01129) and run with the manager correction
    ``correction_digest`` (NF-2026-01159; ``""`` for none, which is also what a
    result written before that field existed carries). A failure stamped with
    every current digest stays final (no rerun loop); a missing/old-format
    implementation or base stamp is absent, and so is another correction's.
    A merge-conflict failure (NF-2026-02557) is additionally final only while
    its stamped ``changed_digest`` of the candidate-changed paths' canonical
    bytes is non-empty and current."""
    if result is None or result.get("state") == "error":
        return False
    current = implementation_digest()
    stamped = result.get(DIGEST_FIELD)
    return (
        bool(current)
        and isinstance(stamped, str)
        and stamped == current
        and _result_digests_current(result, base_digest, correction_digest, changed_digest)
    )


def _result_digests_current(
    result: Mapping[str, Any],
    base_digest: str,
    correction_digest: str = "",
    changed_digest: str = "",
) -> bool:
    """Every stamp of :func:`_result_is_final` but the implementation digest.

    The canonical base, the manager correction and, for a merge-conflict
    failure, the candidate-changed paths' canonical bytes -- the tree digests a
    result written by another runtime is adopted on (NF-2026-02766).
    """
    stamped_base = result.get(BASE_DIGEST_FIELD)
    stamped_correction = result.get(CORRECTION_DIGEST_FIELD, "")
    if _is_merge_conflict_result(result):
        stamped_changed = result.get(CHANGED_DIGEST_FIELD)
        if not (
            changed_digest
            and isinstance(stamped_changed, str)
            and stamped_changed == changed_digest
        ):
            return False
    return (
        bool(base_digest)
        and isinstance(stamped_base, str)
        and stamped_base == base_digest
        and isinstance(stamped_correction, str)
        and stamped_correction == correction_digest
    )


def _result_handover(
    result: Mapping[str, Any] | None,
    base_digest: str,
    correction_digest: str = "",
    changed_digest: str = "",
) -> tuple[bool, str]:
    """``(final, skew)``: whether accept may judge ``result``, and the named skew.

    NF-2026-02766. A result :func:`_result_is_final` accepts is final with no
    skew. One written by this runtime (or unversioned, before NF-2026-02766)
    that is not final re-runs exactly as before (``(False, "")``). One written
    by ANOTHER runtime on a compatible schema is adopted -- ``(True, skew)``,
    recorded by name -- when it is not a transient ``error`` and every tree
    digest (:func:`_result_digests_current`) matches; the implementation digest
    necessarily differs and is the one stamp relaxed. Anything else from another
    runtime -- another digest, an incompatible or unreadable schema stamp -- is
    ``(False, skew)``: refused by name and restarted, never silently trusted.
    """
    if _result_is_final(result, base_digest, correction_digest, changed_digest):
        return True, ""
    if result is None or result.get("state") == "unreadable":
        return False, ""
    stamp = _stamped_version(result)
    if stamp in (STAMP_CURRENT, STAMP_UNVERSIONED):
        return False, ""
    skew = version_skew_refusal(result)
    adoptable = (
        stamp == STAMP_COMPATIBLE
        and result.get("state") != "error"
        and _result_digests_current(result, base_digest, correction_digest, changed_digest)
    )
    return adoptable, skew


def manager_correction_digest(patch: str) -> str:
    """The digest a manager correction is known by: sha256 of its patch text.

    The same value ``validate_manager_correction`` records as ``patch_sha256``,
    so a stage result is keyed on exactly the correction accept validated.
    """
    return hashlib.sha256(patch.encode("utf-8")).hexdigest()


class HostStageCorrectionError(HostStageError):
    """A manager correction that does not apply to the stage's candidate tree."""


def apply_correction_to_tree(
    tree_root: Path, patch: str, candidate_root: Path | None = None
) -> list[str]:
    """Apply one manager correction to the stage's OWN candidate tree, strictly.

    The applier is ``manager_correction_patch``'s (no fuzz, no partial
    application); this only supplies the preimages and writes the result back
    byte-exactly. Every named path must stay inside the tree with no link on
    the way; a modified/deleted path must exist and a created one must not.
    Anything else raises :class:`HostStageCorrectionError` by name BEFORE any
    byte is written. Returns the sorted changed paths.

    With ``candidate_root`` the hunks anchor on the SEALED candidate -- the
    frame accept validated the patch in -- and the corrected delta is 3-way
    merged (``git merge-file``, base = sealed bytes) onto a tree path whose
    bytes differ, i.e. canonical drift merged into the stage tree: a canonical
    change above a hunk no longer refuses ``patch_context_mismatch``, and an
    overlapping one refuses ``patch_merge_conflict:<path>``.
    """
    from . import manager_correction_patch, promotion_merge

    root = Path(tree_root)
    frame = Path(candidate_root) if candidate_root is not None else root

    def _target(relative: str, base: Path = root) -> Path:
        target = base / relative
        if target.is_symlink() or base.resolve() not in target.resolve().parents:
            raise manager_correction_patch.ManagerCorrectionError(
                f"patch_target_outside_tree:{relative}"[:200]
            )
        return target

    def _preimage(relative: str) -> Path:
        # NF-2026-02663: a path the sealed candidate never changed (an
        # allowed_writes_amendment, e.g. a red neighbour test) is absent from a
        # sparse candidate worktree. Accept patched it against canonical bytes,
        # which the stage tree holds, so it anchors there.
        sealed = _target(relative, frame)
        return sealed if sealed.is_file() else _target(relative)

    def _read(relative: str) -> str:
        target = _preimage(relative)
        if not target.is_file():
            raise manager_correction_patch.ManagerCorrectionError(
                f"patch_target_missing:{relative}"[:200]
            )
        try:
            return target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise manager_correction_patch.ManagerCorrectionError(
                f"patch_target_unreadable:{relative}"[:200]
            ) from exc

    def _read_created(relative: str) -> str:
        if _target(relative).exists():
            raise manager_correction_patch.ManagerCorrectionError(
                f"patch_create_target_exists:{relative}"[:200]
            )
        return ""

    def _onto_tree(relative: str, corrected: bytes) -> bytes:
        sealed = _preimage(relative).read_bytes()
        current = _target(relative).read_bytes()
        if current == sealed:
            return corrected
        with tempfile.TemporaryDirectory(dir=root.parent) as home:
            theirs = Path(home) / "corrected"
            theirs.write_bytes(corrected)
            code, merged = promotion_merge._merge_file(
                Path(home), _target(relative), sealed, theirs
            )
        if code != 0:
            reason = "patch_merge_failed" if code is None else "patch_merge_conflict"
            raise manager_correction_patch.ManagerCorrectionError(f"{reason}:{relative}"[:200])
        return merged

    try:
        changes = manager_correction_patch.corrected_candidate_changes(
            patch, _read, read_created=_read_created
        )
        data = {relative: text.encode("utf-8") for relative, text in changes.texts.items()}
        if frame != root:
            for relative in sorted(set(data) - set(changes.created)):
                data[relative] = _onto_tree(relative, data[relative])
    except (manager_correction_patch.ManagerCorrectionError, OSError) as exc:
        raise HostStageCorrectionError(str(exc)[:200] or type(exc).__name__) from exc
    for relative, payload in data.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    for relative in changes.deleted:
        (root / relative).unlink()
    return sorted([*changes.texts, *changes.deleted])


def _archive_superseded_result(directory: Path) -> Path | None:
    """Rename a stale ``result.json`` beside the new one for evidence; never deletes."""
    result = directory / RESULT_FILE
    if not result.exists():
        return None
    while True:
        target = directory / f"result.superseded.{uuid.uuid4().hex[:12]}.json"
        if not target.exists():
            break
    platform_io.atomic_replace(result, target)
    return target


def _write_tree_state(directory: Path, request_id: str, state: str, tree: TreeHandle | None) -> None:
    _write_json(
        directory / TREE_FILE,
        {
            "schema_id": TREE_SCHEMA_ID,
            "request_id": request_id,
            "state": state,
            "path": str(tree.path) if tree is not None else None,
            "record": tree.record if tree is not None else None,
            "updated_at": _now(),
        },
    )


def _marker_live(marker: Path, is_alive: Callable[[int], bool] | None) -> bool:
    """A marker is live while its pid runs; a pid-less one only while being written."""
    from . import platform_io

    payload = _read_json(marker)
    if payload is None:
        return False
    pid = payload.get("pid")
    if type(pid) is not int or pid <= 0:
        try:
            age = time.time() - marker.stat().st_mtime
        except OSError:
            return False
        return age < MARKER_WRITE_GRACE_SECONDS
    return bool((is_alive or platform_io.process_is_alive)(pid))


def running_marker_live(
    directory: Path, *, is_alive: Callable[[int], bool] | None = None
) -> bool:
    return _marker_live(directory / RUNNING_FILE, is_alive)


@contextmanager
def _marker_lock(directory: Path) -> Iterator[None]:
    """Serialize every removal of one request's running marker on an OS lock.

    The kernel drops an advisory lock when its holder dies, so this lock never
    goes stale. A removal judges the marker and unlinks it while holding it: no
    other remover runs in between, and a fresh claim (O_CREAT|O_EXCL) can never
    create over a file that still exists -- so the file judged is the file
    removed, and a marker a live run just created is never deleted as stale.
    Pollers read the marker without this lock, and on Windows an open reader
    denies the unlink, so a removal uses ``retrying_unlink`` (NF-2026-03321).
    """
    from . import platform_io

    fd = platform_io.open_lock_file(directory / MARKER_LOCK_FILE)
    try:
        platform_io.lock_fd(fd, blocking=True)
        try:
            yield
        finally:
            platform_io.unlock_fd(fd)
    finally:
        os.close(fd)


def owns_running(directory: Path, token: str) -> bool:
    """Whether the running marker exists and carries exactly ``token``."""
    payload = _read_json(directory / RUNNING_FILE)
    return bool(token) and payload is not None and payload.get("token") == token


def claim_running(
    directory: Path, *, is_alive: Callable[[int], bool] | None = None
) -> str | None:
    """Create the exclusive running marker (O_CREAT|O_EXCL); its token, or ``None``.

    ``None`` means a live run holds it. An existing marker is judged under
    :func:`_marker_lock` and removed only when its pid is dead; the create is
    then retried, so a run that claimed in between wins and this returns ``None``.
    """
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / RUNNING_FILE
    token = uuid.uuid4().hex
    for _attempt in range(2):
        try:
            fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            with _marker_lock(directory):
                if _marker_live(marker, is_alive):
                    return None
                platform_io.retrying_unlink(marker, missing_ok=True)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {"pid": os.getpid(), "started_at": _now(), "token": token, **version_stamp()},
                handle,
            )
        return token
    return None


def release_running(directory: Path, token: str) -> None:
    """Remove the running marker only while it is still this run's own."""
    if not (directory / RUNNING_FILE).exists():
        return
    with _marker_lock(directory):
        if owns_running(directory, token):
            platform_io.retrying_unlink(directory / RUNNING_FILE, missing_ok=True)


def _record_handover(directory: Path, decision: str, refusal: str, key: object = "") -> None:
    """Append one named version-handover decision to ``HANDOVER_FILE`` (NF-2026-02766).

    Bounded to the last ``MAX_HANDOVER_EVENTS``; an identical decision on the
    same ``key`` is recorded once, so a polling accept does not grow it. Takes
    the marker lock itself: never call it while holding :func:`_marker_lock`.
    """
    directory.mkdir(parents=True, exist_ok=True)
    entry = {"decision": decision, "refusal": refusal[:200], "key": str(key or "")[:128]}
    with _marker_lock(directory):
        record = _read_json(directory / HANDOVER_FILE)
        rows = record.get("events") if isinstance(record, Mapping) else None
        events = [row for row in rows if isinstance(row, Mapping)] if isinstance(rows, list) else []
        if any(all(row.get(name) == value for name, value in entry.items()) for row in events):
            return
        events.append({**entry, "recorded_at": _now()})
        _write_json(
            directory / HANDOVER_FILE,
            {"schema_id": HANDOVER_SCHEMA_ID, "events": events[-MAX_HANDOVER_EVENTS:]},
        )


def _live_marker_skew(directory: Path) -> str:
    """The named refusal for a live running marker of an incompatible schema, else ``""``.

    A live marker another runtime wrote on a compatible schema is adopted:
    accept waits for it and judges its result when it lands; the adoption is
    recorded by name. An unversioned one (before NF-2026-02766) is waited for
    exactly as before.
    """
    payload = _read_json(directory / RUNNING_FILE)
    if payload is None or payload.get("state") == "unreadable":
        return ""
    stamp = _stamped_version(payload)
    if stamp in (STAMP_CURRENT, STAMP_UNVERSIONED):
        return ""
    skew = version_skew_refusal(payload)
    if stamp == STAMP_INCOMPATIBLE:
        return skew
    _record_handover(directory, HANDOVER_MARKER_ADOPTED, skew, payload.get("token"))
    return ""


def _retire_foreign_marker(directory: Path) -> str:
    """Remove a DEAD running marker another runtime wrote; its named refusal, else ``""``.

    NF-2026-02766: a versioned marker of another runtime (compatible schema or
    not) whose process died is no failed attempt of this runtime: it is judged
    and removed under :func:`_marker_lock`, recorded by name, and the stage
    restarts. Unversioned and current markers are left to the attempt count.
    """
    marker = directory / RUNNING_FILE
    if not marker.exists():
        return ""
    with _marker_lock(directory):
        payload = _read_json(marker)
        if (
            payload is None
            or payload.get("state") == "unreadable"
            or _stamped_version(payload) not in (STAMP_COMPATIBLE, STAMP_INCOMPATIBLE)
            or _marker_live(marker, None)
        ):
            return ""
        platform_io.retrying_unlink(marker, missing_ok=True)
    skew = version_skew_refusal(payload)
    _record_handover(directory, HANDOVER_MARKER_RETIRED, skew, payload.get("token"))
    return skew


# ------------------------------------------------- per-row reuse (NF-2026-02833)
#
# Accept re-ran every host command whenever the whole-result stamps missed --
# e.g. the accept-time card adds the NF-2026-02547 neighbour route to the
# pre-review spec, so the whole-spec base digest differs -- although most rows
# ran on byte-identical inputs minutes before. Each stored row now carries its
# own input digest: the command as run, the canonical base digest of THAT
# command's own selected test inputs, the sealed candidate hashes, the
# canonical bytes under the candidate paths, the manager correction and this
# stage implementation. A later run of the same request reuses a stored row
# only on an exact digest match; any empty component, an unreadable or
# foreign source, a source that generated files, or a row that did not pass
# runs the command (fail closed). The sweep is never reused.
ROW_DIGEST_FIELD = "input_digest"
ROW_REUSED_FIELD = "reused_from"
ROW_REUSE_KEY = "row_reuse"
ROW_REUSE_SCHEMA_ID = "aiworkhub.host_stage_row_reuse.v1"
ROW_DIGEST_SCHEMA = b"aiworkhub.host_stage_row_input.v1\0"
# Bounded: the newest prior results of this request directory that are read.
MAX_ROW_REUSE_SOURCES = 8
MAX_ROW_REUSE_SOURCE_BYTES = 8 * 1024 * 1024
ROW_REUSE_UNAVAILABLE = "row_digest_unavailable"
_SUPERSEDED_GLOB = "result.superseded.*.json"
# NF-2026-02833: wall seconds of each stage phase, stamped on the result.
PHASE_WALL_KEY = "phase_wall_seconds"


def _ascii_value(value: str) -> str:
    """*value* when ASCII, else its sha256 (``_entries_digest`` hashes ASCII values)."""
    return value if value.isascii() else "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def row_input_digest(
    spec: HostStageSpec,
    argv: Sequence[str],
    *,
    base_root: Path | None,
    sealed_hashes: Mapping[str, str | None],
    changed_digest: str,
    correction_digest: str = "",
    hashes: dict[str, str | None] | None = None,
) -> str:
    """The input digest of one host command row; ``""`` (never reused) when any input is unknown."""
    implementation = implementation_digest()
    if base_root is None or not sealed_hashes or not changed_digest or not implementation:
        return ""
    command = tuple(argv)
    own = _dc_replace(
        spec,
        commands=(command,),
        sweep_tests=(),
        env_skip_paths=tuple(entry for entry in spec.env_skip_paths if tuple(entry[0]) == command),
    )
    base = canonical_base_digest(base_root, own, hashes=hashes)
    if not base:
        return ""
    entries = {
        "argv": _ascii_value(json.dumps(host_command_argv(spec, command), ensure_ascii=False)),
        "base": base,
        "changed": changed_digest,
        "correction": _ascii_value(correction_digest),
        "implementation": _ascii_value(implementation),
    }
    for relative, digest in sealed_hashes.items():
        entries["sealed:" + relative] = _ascii_value(str(digest) if digest else "absent")
    return _entries_digest(ROW_DIGEST_SCHEMA, entries)


def _generated_empty(result: Mapping[str, Any]) -> bool:
    """Whether *result* recorded a ``generated`` section in which no command produced a file."""
    generated = result.get("generated")
    if not isinstance(generated, Mapping):
        return False
    return not any(
        generated.get(key) for key in ("joined", "outside_allowed_writes", "outside_count", "refused", "not_joined")
    )


def _row_reusable(spec: HostStageSpec, argv: Sequence[str], row: object, digest: str) -> bool:
    """A stored row that passed on exactly *digest*, with its unexempt-skip verdict persisted."""
    return (
        isinstance(row, Mapping)
        and bool(digest)
        and row.get(ROW_DIGEST_FIELD) == digest
        and row.get("returncode") == 0
        and not row.get("failure_class")
        and _persisted_unexempt_skips(row) is not None
        and not host_command_failed(spec, argv, row)
    )


def _row_reuse_sources(directory: Path, request_id: str, implementation: str) -> list[tuple[str, Mapping[str, Any]]]:
    """``[(file name, result)]`` of the newest bounded prior results this request may reuse rows from."""
    candidates: list[tuple[float, Path]] = []
    for path in [directory / RESULT_FILE, *directory.glob(_SUPERSEDED_GLOB)]:
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size <= MAX_ROW_REUSE_SOURCE_BYTES:
            candidates.append((stat.st_mtime, path))
    candidates.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    sources: list[tuple[str, Mapping[str, Any]]] = []
    for _mtime, path in candidates[:MAX_ROW_REUSE_SOURCES]:
        payload = _read_json(path)
        if (
            isinstance(payload, Mapping)
            and payload.get("request_id") == request_id
            # A transient ``error`` (a host-killed row, an environment failure) is
            # re-run whole, exactly as before: only a judged result lends rows.
            and payload.get("state") in _FINAL_STATES
            and payload.get(DIGEST_FIELD) == implementation
            and not payload.get("sealed_candidate_mutated")
            and _generated_empty(payload)
        ):
            sources.append((path.name, payload))
    return sources


class RowReuse:
    """The reusable stored rows of one stage run, keyed by row input digest."""

    def __init__(
        self,
        spec: HostStageSpec,
        digests: Mapping[tuple[str, ...], str],
        sources: Sequence[tuple[str, Mapping[str, Any]]],
    ) -> None:
        self._spec = spec
        self._digests = dict(digests)
        self._sources = list(sources)
        self._whole_list: bool | None = None
        self.reused = 0
        self.ran = 0
        self.reused_seconds = 0.0

    @classmethod
    def load(
        cls,
        directory: Path,
        request_id: str,
        spec: HostStageSpec,
        *,
        base_root: Path | None,
        sealed_hashes: Mapping[str, str | None],
        changed_digest: str,
        correction_digest: str = "",
    ) -> RowReuse:
        # One hash per canonical file for the whole load: the memo lives only in this call.
        hashes: dict[str, str | None] = {}
        digests = {
            tuple(argv): row_input_digest(
                spec,
                argv,
                base_root=base_root,
                sealed_hashes=sealed_hashes,
                changed_digest=changed_digest,
                correction_digest=correction_digest,
                hashes=hashes,
            )
            for argv in spec.commands
        }
        implementation = implementation_digest()
        sources = (
            _row_reuse_sources(directory, request_id, implementation)
            if implementation and any(digests.values())
            else []
        )
        return cls(spec, digests, sources)

    def stamp(self, argv: Sequence[str]) -> dict[str, Any]:
        """The digest field a freshly run row's summary carries."""
        return {ROW_DIGEST_FIELD: self._digests.get(tuple(argv), "")}

    def _find(self, argv: Sequence[str]) -> tuple[str, Mapping[str, Any], Mapping[str, Any]] | None:
        """``(source name, source, row)`` of the newest stored passing row of *argv*'s digest."""
        digest = self._digests.get(tuple(argv), "")
        if digest:
            for name, source in self._sources:
                rows = source.get("host_commands")
                for row in rows if isinstance(rows, list) else ():
                    if _row_reusable(self._spec, argv, row, digest):
                        return name, source, row
        return None

    def _may_reuse(self) -> bool:
        """NF-2026-03383: a stateful list reuses rows only when EVERY row is stored.

        A build folder row 0 wrote is read by row 1, so a partly stored list of
        anything but self-contained commands runs whole in this one tree.
        """
        if self._whole_list is None:
            from .process_launcher_validation import validation_list_is_stateful

            commands = self._spec.commands
            self._whole_list = all(self._find(argv) is not None for argv in commands) or not (
                validation_list_is_stateful(commands)
            )
        return self._whole_list

    def take(self, argv: Sequence[str]) -> dict[str, Any] | None:
        """A copy of the newest stored passing row of exactly *argv*'s digest, or ``None``."""
        found = self._find(argv) if self._may_reuse() else None
        if found is not None:
            name, source, row = found
            self.reused += 1
            seconds = row.get("duration_seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                self.reused_seconds += float(seconds)
            return {
                **dict(row),
                ROW_REUSED_FIELD: {"source": name, "finished_at": source.get("finished_at")},
            }
        self.ran += 1
        return None

    def record(self) -> dict[str, Any]:
        """The result's bounded ``row_reuse`` record."""
        record: dict[str, Any] = {
            "schema_id": ROW_REUSE_SCHEMA_ID,
            "reused": self.reused,
            "ran": self.ran,
            "reused_seconds": round(self.reused_seconds, 3),
            "sources_read": len(self._sources),
        }
        if self._digests and not any(self._digests.values()):
            record["reason"] = ROW_REUSE_UNAVAILABLE
        return record


class _PhaseClock:
    """Wall seconds per named stage phase; a phase entered twice accumulates."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._phase = ""
        self._since = clock()
        self.seconds: dict[str, float] = {}

    def enter(self, phase: str) -> None:
        now = self._clock()
        if self._phase:
            self.seconds[self._phase] = round(self.seconds.get(self._phase, 0.0) + now - self._since, 3)
        self._phase, self._since = phase, now

    def record(self) -> dict[str, float]:
        self.enter("")
        return dict(self.seconds)


# ----------------------------------------------------------------- orchestration


def _discard_previous_tree(
    directory: Path, request_id: str, tree_ops: TreeOps
) -> dict[str, Any] | None:
    """Remove the tree an earlier run of this request left, before building anew."""
    state = _read_json(directory / TREE_FILE)
    path = state.get("path") if isinstance(state, dict) else None
    if not isinstance(path, str) or not Path(path).exists():
        return None
    assert isinstance(state, dict)
    if tree_ops.discard is None:
        return {"path": path, "discarded": False, "reason": "no_discard_operation"}
    refusal = tree_ops.discard(state)
    if refusal:
        return {"path": path, "discarded": False, "reason": refusal}
    _write_tree_state(directory, request_id, "discarded", None)
    return {"path": path, "discarded": True}


def run_host_stage(
    *,
    repo_root: str | os.PathLike[str],
    request_id: str,
    task_id: str,
    spec: HostStageSpec,
    tree_ops: TreeOps,
    base_oid: str,
    candidate_root: Path,
    allowed_writes: Iterable[str],
    db_path: Path,
    runner: Runner | None = None,
    python: str = "python",
    cpu_capacity: int | None = None,
    resource_wait_seconds: float = DEFAULT_RESOURCE_WAIT_SECONDS,
    resource_kwargs: Mapping[str, Any] | None = None,
    marker_token: str | None = None,
    correction_patch: str = "",
    correction_digest: str = "",
) -> dict[str, Any]:
    """Run the whole stage once under ``cpu_heavy`` and the running marker; persist it.

    ``marker_token`` is a marker the caller already claimed; it must still be
    the live marker's own token, otherwise (gone, or now another run's) the
    stage returns ``pending`` without work and never releases that marker.
    Without one the stage claims its own and, when another run holds it,
    returns ``pending`` without doing any work. The marker is always released
    on the way out. ``runner`` overrides every tree's own validation-lane
    runner (tests). ``correction_patch`` (NF-2026-01159) is applied to the
    candidate tree before anything runs and ``correction_digest`` is stamped
    on the result (``""`` for none); a patch that does not apply fails the
    stage, never passes it.
    """
    pending = {"schema_id": RESULT_SCHEMA_ID, "request_id": request_id, "state": "pending"}
    directory = stage_dir(repo_root, request_id)
    if marker_token is not None and not owns_running(directory, marker_token):
        return pending
    token = marker_token if marker_token is not None else claim_running(directory)
    if token is None:
        return pending
    try:
        return _run_host_stage_claimed(
            directory=directory,
            scratch_root=neutral_scratch_root(repo_root, request_id),
            legacy_scratch=legacy_scratch_root(repo_root, request_id),
            request_id=request_id,
            task_id=task_id,
            spec=spec,
            tree_ops=tree_ops,
            base_oid=base_oid,
            candidate_root=candidate_root,
            allowed_writes=tuple(allowed_writes),
            db_path=db_path,
            runner=runner,
            python=python,
            cpu_capacity=cpu_capacity,
            resource_wait_seconds=resource_wait_seconds,
            resource_kwargs=resource_kwargs,
            base_root=Path(repo_root),
            correction_patch=correction_patch,
            correction_digest=correction_digest,
        )
    finally:
        release_running(directory, token)


def _run_host_stage_claimed(
    *,
    directory: Path,
    scratch_root: Path,
    legacy_scratch: Path | None = None,
    request_id: str,
    task_id: str,
    spec: HostStageSpec,
    tree_ops: TreeOps,
    base_oid: str,
    candidate_root: Path,
    allowed_writes: tuple[str, ...],
    db_path: Path,
    runner: Runner | None,
    python: str,
    cpu_capacity: int | None,
    resource_wait_seconds: float,
    resource_kwargs: Mapping[str, Any] | None,
    base_root: Path | None = None,
    correction_patch: str = "",
    correction_digest: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema_id": RESULT_SCHEMA_ID,
        "request_id": request_id,
        "task_id": task_id,
        "state": "error",
        "started_at": _now(),
    }
    if spec.neighbour_env_skip_paths:
        # NF-2026-02547: the env-skipped finalization-neighbour tests routed here.
        result[NEIGHBOUR_ENV_SKIP_RESULT_KEY] = list(spec.neighbour_env_skip_paths)
    base_digest = ""
    changed_digest = ""
    step = "resource_wait"
    phase_clock = _PhaseClock()
    phase_clock.enter(step)
    try:
        workers, declared = stage_resources(
            spec, cpu_capacity, root=_width_root(candidate_root, base_root)
        )
        with hub_resource_queue.held(
            db_path,
            hub_resource_queue.CPU_HEAVY,
            request_id,
            max_wait_seconds=resource_wait_seconds,
            **{"resources": declared, **dict(resource_kwargs or {})},
        ) as lease:
            result["resource"] = lease.as_record()
            phase_clock.enter("tree_build")
            step = "previous_tree_discard"
            result["previous_tree"] = _discard_previous_tree(directory, request_id, tree_ops)
            _write_tree_state(directory, request_id, "building", None)
            # NF-2026-01129: the canonical base is read BEFORE the tree is built
            # from it: a canonical change landing mid-run then mismatches on the
            # next accept (rerun) instead of being stamped onto an older tree.
            step = "canonical_base_digest"
            base_digest = canonical_base_digest(base_root, spec) if base_root is not None else ""
            # NF-2026-02557: read before the build too, so a canonical change of a
            # candidate-changed path landing mid-run re-runs a merge conflict.
            step = "canonical_changed_digest"
            changed_digest = (
                canonical_changed_paths_digest(base_root, tree_ops.candidate_paths)
                if base_root is not None
                else ""
            )
            step = "tree_build"
            try:
                tree = tree_ops.build_candidate()
            except BaseException:
                _write_tree_state(directory, request_id, "failed", None)
                raise
            try:
                if correction_patch:
                    # NF-2026-01159: the corrected bytes, applied BEFORE the
                    # snapshot so they are the candidate, never "generated".
                    step = "manager_correction"
                    result["manager_correction"] = {
                        "patch_sha256": correction_digest,
                        "paths": apply_correction_to_tree(tree.path, correction_patch, candidate_root),
                    }
                step = "host_commands"
                tree_runner = runner or _handle_runner(tree)
                _write_tree_state(directory, request_id, "running", tree)
                result["tree"] = {"path": str(tree.path), "record": tree.record}
                before = snapshot(tree.path, tree.changed())
                # NF-2026-02523: the sealed candidate paths (the evidence's
                # changed_path_hashes keys, the tree's own delta and any
                # correction path) are never joined back, and their bytes in
                # the sealed candidate_root must survive the stage unchanged.
                sealed = (
                    set(tree_ops.candidate_paths)
                    | set(before)
                    | set((result.get("manager_correction") or {}).get("paths") or ())
                )
                step = "sealed_snapshot"
                sealed_hashes = sealed_candidate_snapshot(candidate_root, sealed)
                step = "row_reuse"
                # NF-2026-02833: a stored row of this request whose input digest
                # still matches is reused instead of re-run on unchanged bytes.
                row_reuse = RowReuse.load(
                    directory,
                    request_id,
                    spec,
                    base_root=base_root,
                    sealed_hashes=sealed_hashes,
                    changed_digest=changed_digest,
                    correction_digest=correction_digest,
                )
                step = "host_commands"
                phase_clock.enter(step)
                command_rows: list[Row] = []
                summaries: list[dict[str, Any]] = []
                command_runner = _xdist_capped(tree_runner, workers)
                for argv in spec.commands:
                    reused_row = row_reuse.take(argv)
                    if reused_row is not None:
                        # A stored summary keeps its persisted skip verdicts; it is
                        # never re-scanned (its tails are truncated, NF-2026-03030).
                        command_rows.append(reused_row)
                        summaries.append(reused_row)
                        continue
                    command_row = _classified(
                        # NF-2026-03167: the argv the width was declared from; only the
                        # executed argv changes, every key stays on the declared one.
                        command_runner(
                            executed_pytest_argv(host_command_argv(spec, argv), tree.path),
                            tree.path,
                        )
                    )
                    _record_platform_skips(spec, argv, command_row, candidate_root, base_root)
                    command_rows.append(command_row)
                    summaries.append(
                        _row_summary(
                            command_row,
                            **_platform_skip_extra(command_row),
                            **_unexempt_skips_extra(spec, argv, command_row),
                            **row_reuse.stamp(argv),
                        )
                    )
                    # NF-2026-02989: every routed command runs, so the verdict
                    # covers every routed file; only a timeout, stall or cancel
                    # stops the stage early (commands_ok then fails on length).
                    if _row_stops_stage(command_row):
                        break
                commands_ok = len(command_rows) == len(spec.commands) and not any(
                    host_command_failed(spec, argv, row)
                    for argv, row in zip(spec.commands, command_rows)
                )
                result["host_commands"] = summaries
                result[ROW_REUSE_KEY] = row_reuse.record()
                generated = detect_generated(before, tree.path, tree.changed()) if spec.commands else {}
                joinable, outside, refused = partition_generated(
                    generated, allowed_writes, sealed=sealed
                )
                # Fail closed BEFORE any reseal: a sealed path whose candidate
                # bytes moved is never resealed over, and the stage never passes.
                mutated = sealed_candidate_mutation(candidate_root, sealed_hashes)
                joined: dict[str, str] = {}
                if joinable and commands_ok and mutated is None:
                    joined, result["reseal"] = join_and_reseal(
                        candidate_root,
                        tree.path,
                        joinable,
                        reseal=lambda changes, event, absent=(): reseal_generated(
                            db_path, task_id, request_id, changes, event=event, absent=absent
                        ),
                    )
                result["generated"] = {
                    "joined": joined,
                    "outside_allowed_writes": outside[:MAX_REPORTED_PATHS],
                    "outside_count": len(outside),
                    "refused": refused,
                    "not_joined": sorted(joinable) if joinable and not joined else [],
                }
                sweep = None
                if spec.sweep_tests and commands_ok and mutated is None:
                    step = "sweep"
                    phase_clock.enter(step)
                    # The shards are the parallelism: an ``-n auto`` inside one adds none.
                    sweep = run_sweep(
                        tree.path,
                        spec.sweep_tests,
                        min(spec.sweep_processes, workers),
                        runner=_xdist_capped(tree_runner, 1),
                        python=python,
                        build_base=tree_ops.build_base,
                        base_oid=base_oid,
                        cpu_capacity=cpu_capacity,
                        base_runner=(
                            None if runner else lambda base: _xdist_capped(_handle_runner(base), 1)
                        ),
                    )
                    sweep["requested_processes"] = spec.sweep_processes
                result["sweep"] = sweep
                if sweep is not None and sweep.get("detail"):
                    result["detail"] = sweep["detail"]
                step = "sealed_verify"
                phase_clock.enter(step)
                mutated = mutated or sealed_candidate_mutation(candidate_root, sealed_hashes)
                if mutated is not None:
                    result["detail"] = mutated
                    result["sealed_candidate_mutated"] = mutated.split(":", 1)[1]
                passed = (
                    commands_ok and mutated is None and (sweep is None or bool(sweep["passed"]))
                )
                result["state"] = "passed" if passed else "failed"
                killed = _exhausted_row(command_rows) or (sweep or {}).get(
                    hub_resource_queue.RESOURCE_EXHAUSTED
                )
                if killed is not None and mutated is None:
                    # NF-2026-01003: the host killed the row, so the candidate was
                    # never judged: a transient error the next accept re-runs.
                    result["state"] = "error"
                    result["error"] = (
                        f"{hub_resource_queue.RESOURCE_EXHAUSTED}:sigkill:"
                        f"peak_rss_bytes={killed.get('peak_rss_bytes')}"
                    )
                    result.update(
                        {key: killed[key] for key in hub_resource_queue.CLASSIFICATION_KEYS if key in killed}
                    )
            except BaseException:
                _write_tree_state(directory, request_id, "failed", tree)
                tree.cleanup()
                raise
            _write_tree_state(directory, request_id, "ready", tree)
    except HostStageCorrectionError as exc:
        # NF-2026-01159: a correction that does not apply to the stage tree is a
        # FINAL failure for that correction (never a pass, never a transient
        # error that would re-run on every accept); another correction re-runs.
        result["state"] = "failed"
        result["detail"] = f"host_stage_correction_not_applicable:{exc}"[:500]
        result["failed_step"] = failing_step_record(step, exc)
    except Exception as exc:  # noqa: BLE001 -- recorded as a named error, never a pass
        conflict = _merge_conflict_path(step, exc)
        if conflict is not None:
            # NF-2026-02557: a promotion merge conflict building the candidate
            # tree is a FINAL, named failure (no rerun on every accept), keyed on
            # the canonical bytes of the candidate-changed paths: a canonical
            # change of any of them re-runs the stage.
            result["state"] = "failed"
            result["detail"] = f"{MERGE_CONFLICT_DETAIL}:{conflict}"[:500]
            result[CHANGED_DIGEST_FIELD] = changed_digest
        else:
            result["state"] = "error"
            result["error"] = f"{type(exc).__name__}:{exc}"[:500]
        result["failed_step"] = failing_step_record(step, exc)
    result["finished_at"] = _now()
    # NF-2026-02833: per-phase wall seconds, so the post-worker chain saving is measured.
    result[PHASE_WALL_KEY] = phase_clock.record()
    result[DIGEST_FIELD] = implementation_digest()
    result[BASE_DIGEST_FIELD] = base_digest
    result[CORRECTION_DIGEST_FIELD] = correction_digest
    # NF-2026-02766: the schema/runtime that wrote it, for a later runtime's handover.
    result.update(version_stamp())
    # The per-command scratch and fallback HOME live in the repository's neutral
    # temp area (``neutral_scratch_root``), outside the candidate tree and the
    # runtime; the stage owns their removal, and that of the pre-NF-2026-01081
    # layout for this same request id (``legacy_scratch_root``).
    from .dependency_trees import rmtree_after_unlink  # NF-2026-03088 data-loss guard

    rmtree_after_unlink(scratch_root)
    if legacy_scratch is not None:
        rmtree_after_unlink(legacy_scratch)
    _write_json(directory / RESULT_FILE, result)
    return result


def workspace_tree_ops(
    workspace: Any, card: Mapping[str, Any], candidate_paths: Iterable[str], *, state_dir: Path
) -> TreeOps:
    """Real trees: the combined full candidate tree and a full pinned-base tree."""
    from . import dependency_trees, worker_materialize, worker_workspace as ww, workspace_prepare
    from . import validation_base_triage  # NF-2026-03240: the one replay-oid resolver

    paths = sorted(candidate_paths)

    def _prepare(tree_path: Path) -> Any:
        receipt = workspace_prepare.prepare_once(workspace.repo, tree_path, state_dir=state_dir)
        # NF-2026-03088: after the hook; a host command that may reinstall makes no link.
        dependency_trees.link(workspace.repo, tree_path, dependency_trees.card_commands(card))
        return dict(receipt) if isinstance(receipt, Mapping) else str(receipt)

    def _handle(tree: Any, record: dict[str, Any]) -> TreeHandle:
        record["workspace"] = {
            key: str(getattr(tree, key)) for key in ("repo", "path", "home")
        }
        runner = host_runner(tree, neutral_scratch_root(workspace.repo, state_dir.name))
        if isinstance(runner, HostRunner):
            from .validation_row_env import lane_read_roots

            runner.log_dir = state_dir / LOG_DIR
            # NF-2026-01108: the card's read_roots, exactly as run_validations passes them.
            runner.read_roots = lane_read_roots(tree, card)
        return TreeHandle(
            path=Path(tree.path),
            record=record,
            changed=lambda: list(ww.changed_paths(tree)),
            cleanup=lambda: ww.cleanup_workspace(tree.repo, tree.path, tree.home),
            runner=runner,
        )

    def _bind_sparse(handle: TreeHandle) -> None:
        # NF-2026-02952: a tree its own provisioning record calls sparse adds each
        # row's tests, and reruns once on full after a missing-input row; both are
        # noted in that record. Read from the record, never re-read from config.
        tree_record = handle.record.get("validation_tree")
        if (
            isinstance(handle.runner, HostRunner)
            and isinstance(tree_record, Mapping)
            and tree_record.get("validation_checkout") == "sparse"
        ):
            handle.runner.sparse_record = handle.record

    def discard(state: Mapping[str, Any]) -> str | None:
        record = state.get("record")
        where = record.get("workspace") if isinstance(record, Mapping) else None
        if not isinstance(where, Mapping) or not all(
            isinstance(where.get(key), str) and where.get(key) for key in ("repo", "path", "home")
        ):
            raise HostStageError("host_stage_previous_tree_unrecorded")
        # A tampered tree.json never steers a recursive delete: the removed
        # path/home must resolve under the runtime worktrees root, and repo (the
        # git -C target, never deleted) under it too or be this stage's own repo.
        root = ww.configured_worktree_root(Path(workspace.repo)).resolve()
        resolved = {key: Path(where[key]).resolve() for key in ("repo", "path", "home")}
        if not (
            root in resolved["path"].parents
            and root in resolved["home"].parents
            and (
                root in resolved["repo"].parents
                or resolved["repo"] == Path(workspace.repo).resolve()
            )
        ):
            return DISCARD_REFUSED
        ww.cleanup_workspace(resolved["repo"], resolved["path"], resolved["home"])
        return None

    # NF-2026-03240: the HEAD the candidate rows were validated on, set by build_candidate.
    validated_head: dict[str, str] = {}

    def build_candidate() -> TreeHandle:
        # NF-2026-02410: the combined tree already ran the repo hook once; its
        # receipt is reused, never re-run, and an unrecorded one fails closed.
        combined, record = ww.create_combined_validation_workspace(workspace, card, paths)
        handle = _handle(combined, dict(record))
        if not isinstance(handle.record.get("workspace_prepare"), Mapping):
            handle.cleanup()
            raise HostStageError("host_stage_candidate_workspace_prepare_unrecorded")
        # The combined tree's base is the pre-commit HEAD its rows ran on.
        validated_head["oid"] = str(getattr(combined, "base_oid", "") or "")
        handle.record[validation_base_triage.VALIDATED_OID_FIELD] = validated_head["oid"]
        _bind_sparse(handle)
        return handle

    def build_base() -> TreeHandle:
        base_card = dict(card)
        base_card.pop("rework_predecessor", None)
        # NF-2026-03240: the one base replay runs on the HEAD the rows were validated on.
        replay_oid = validation_base_triage.resolve_replay_oid(
            workspace.repo, validated_head.get("oid", ""), workspace.base_oid
        )
        base = ww.create_workspace(
            workspace.repo,
            f"hostbase_{uuid.uuid4().hex}",
            base_card,
            "validation",
            pinned_base_oid=replay_oid,
        )
        handle = _handle(base, {"base_oid": replay_oid})
        try:
            # NF-2026-02952: full, or the sparse validation closure; mode + files/bytes.
            handle.record["validation_tree"] = worker_materialize.expand_full_tree(
                base.path,
                base_card,
                workspace.repo,
                run=ww._run,
                timeout=ww.WORKTREE_CREATE_TIMEOUT_SECONDS,
                failure=lambda detail: ww.WorkspaceError(
                    "host_stage_base_full_tree_failed:" + detail
                ),
            )
            _bind_sparse(handle)
            handle.record["workspace_prepare"] = _prepare(handle.path)
        except BaseException:
            handle.cleanup()
            raise
        return handle

    return TreeOps(
        build_candidate=build_candidate,
        build_base=build_base,
        discard=discard,
        candidate_paths=tuple(paths),
    )


def _sealed_paths(evidence: object) -> list[str]:
    hashes = evidence.get("changed_path_hashes") if isinstance(evidence, Mapping) else None
    return sorted(str(path) for path in hashes) if isinstance(hashes, Mapping) else []


def _start_background(
    directory: Path,
    request_id: str,
    token: str,
    stage_kwargs: Mapping[str, Any],
    launch: Mapping[str, Any] | None = None,
) -> None:
    """Start the stage as the owner of the claimed running marker.

    NF-2026-02666: with a ``launch`` payload the stage runs in a detached child
    (:func:`stage_child_main`) that outlives the process answering this accept
    and takes the marker over under its own pid. Without one (a workspace no
    other process can rebuild, see :func:`_launch_payload`) it runs on one
    thread of this process, exactly as before.
    """
    if launch is not None:
        _start_detached(directory, token, launch)
        return

    def body() -> None:
        try:
            run_host_stage(**stage_kwargs, marker_token=token)
        finally:
            release_running(directory, token)

    thread = threading.Thread(target=body, name=f"host-stage-{request_id[:24]}", daemon=True)
    try:
        thread.start()
    except BaseException:
        release_running(directory, token)
        raise


_STAGE_TOKEN = re.compile(r"[0-9a-f]{32}")


def _is_stage_token(token: object) -> bool:
    """A running-marker token as :func:`claim_running` mints it (``uuid4().hex``)."""
    return isinstance(token, str) and _STAGE_TOKEN.fullmatch(token) is not None


def stage_child_log(directory: Path, token: str) -> Path:
    """The stderr log of the detached stage child that holds ``token``.

    Only a claimed token names the file; anything else (it is a path component)
    maps to the fixed ``stage_child.unknown.log`` inside ``directory``.
    """
    name = token if _is_stage_token(token) else "unknown"
    return directory / f"{CHILD_LOG_PREFIX}{name}.log"


def _log_tail(directory: Path, token: str) -> str:
    """At most ``MAX_CHILD_LOG_TAIL_BYTES`` from the end of ``token``'s child log."""
    try:
        with stage_child_log(directory, token).open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - MAX_CHILD_LOG_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _attempt_identity(base_digest: str, correction_digest: str) -> str:
    """Attempts count per implementation, canonical base and correction."""
    joined = "\0".join((implementation_digest(), base_digest, correction_digest))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _never_completed_refusal(
    directory: Path, identity: str, *, refusal: str = NEVER_COMPLETED_REFUSAL
) -> str:
    """Count a dead running marker without a result; the named refusal at the bound.

    Called with no live marker. A marker that is still on disk then belongs to
    a stage whose process died before it wrote ``result.json``: it is recorded
    once (keyed by its token, under the marker lock) with the tail of that
    child's stderr log. Returns ``""`` while fewer than ``MAX_STAGE_ATTEMPTS``
    such attempts exist for ``identity``; afterwards
    ``host_validation_stage_never_completed:attempts=N:last_stderr=<tail>``,
    and the dead marker stays, so every later accept refuses the same way.
    """
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / RUNNING_FILE
    with _marker_lock(directory):
        record = _read_json(directory / ATTEMPTS_FILE)
        rows = record.get("attempts") if isinstance(record, Mapping) else None
        same = isinstance(record, Mapping) and record.get("identity") == identity
        attempts = [row for row in rows if isinstance(row, Mapping)] if same and isinstance(
            rows, list
        ) else []
        if (
            marker.exists()
            and not (directory / RESULT_FILE).exists()
            and not _marker_live(marker, None)
        ):
            payload = _read_json(marker) or {}
            token = str(payload.get("token") or "")
            key = token or f"unreadable:{payload.get('started_at')}"
            if all(row.get("token") != key for row in attempts):
                attempts.append(
                    {
                        "token": key,
                        "pid": payload.get("pid"),
                        "started_at": payload.get("started_at"),
                        "recorded_at": _now(),
                        "stderr_tail": _log_tail(directory, token),
                    }
                )
                attempts = attempts[-MAX_STAGE_ATTEMPTS:]
                _write_json(
                    directory / ATTEMPTS_FILE,
                    {"schema_id": ATTEMPTS_SCHEMA_ID, "identity": identity, "attempts": attempts},
                )
    if len(attempts) < MAX_STAGE_ATTEMPTS:
        return ""
    lines = str(attempts[-1].get("stderr_tail") or "").splitlines()
    tail = " | ".join(line.strip() for line in lines if line.strip())[-REFUSAL_TAIL_CHARS:]
    detail = f"attempts={len(attempts)}:last_stderr={tail or 'none'}"
    # NF-2026-02739: the accept job counts its dead runs with this same bound.
    return f"{refusal}:{detail}"[:200]


def _adopt_running(directory: Path, token: str, pid: int) -> bool:
    """Re-stamp this run's own running marker with ``pid``, the process running it."""
    marker = directory / RUNNING_FILE
    with _marker_lock(directory):
        payload = _read_json(marker)
        if not token or payload is None or payload.get("token") != token:
            return False
        if payload.get("pid") != pid:
            _write_json(
                marker,
                {**payload, "pid": pid, "launcher_pid": payload.get("pid"), "adopted_at": _now()},
            )
    return True


def _launch_payload(
    repo_root: Path,
    request_id: str,
    task_id: str,
    workspace: Any,
    card: Mapping[str, Any],
    paths: list[str],
    *,
    correction_patch: str = "",
    correction_digest: str = "",
) -> dict[str, Any] | None:
    """What a detached child needs to rebuild :func:`_stage_kwargs`.

    ``None`` for an in-memory workspace without persisted metadata, which no
    other process can rebuild: that stage keeps the in-process thread. A card
    or workspace that is not plain JSON raises here, before any claim, and is
    refused by name.
    """
    as_metadata = getattr(workspace, "as_metadata", None)
    if not callable(as_metadata):
        return None
    payload = {
        "repo_root": str(repo_root),
        "request_id": request_id,
        "task_id": task_id,
        "card": dict(card),
        "paths": list(paths),
        "workspace": as_metadata(),
        "correction_patch": correction_patch,
        "correction_digest": correction_digest,
    }
    json.dumps(payload)
    return payload


def _stage_child_argv(launch_path: Path, log_path: Path) -> list[str]:
    """Argv of the detached stage child; imports this very source tree.

    The first statement points fd 2 at ``log_path`` at OS level, before any
    aiworkhub import, so an import failure or an interpreter fault still lands
    in the log the attempt count reads. ``-P`` keeps the cwd off ``sys.path``;
    ``root`` is inserted explicitly.
    """
    code = (
        "import os, sys; "
        "fd = os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600); "
        "os.dup2(fd, 2); "
        "sys.stderr = open(2, 'w', encoding='utf-8', errors='replace', buffering=1, "
        "closefd=False); "
        "sys.path.insert(0, sys.argv[1]); "
        "from aiworkhub.host_validation_stage import stage_child_main; "
        "raise SystemExit(stage_child_main(sys.argv[3:]))"
    )
    root = str(Path(__file__).resolve().parents[1])
    return [
        sys.executable, "-P", "-c", code, root, str(log_path), "--run-stage", str(launch_path)
    ]


def _stage_child_env() -> dict[str, str]:
    """The child's environment: this one without ``PYTHONPATH`` (no stdlib shadowing)."""
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


def _start_detached(directory: Path, token: str, launch: Mapping[str, Any]) -> None:
    """Spawn the stage child outside this process's tree and hand it the marker.

    The spawn goes through the worker-supervisor launcher (NF-2026-02484): on
    Windows a trampoline breaks the child away from this process's job and
    tree, on POSIX the child leads its own session. A failed spawn releases the
    marker and raises (a named refusal at accept).
    """
    from . import platform_io
    from . import process_launcher_launch_isolated as isolated

    launch_path = directory / LAUNCH_FILE
    try:
        _write_json(
            launch_path,
            {
                **launch,
                **version_stamp(),
                "schema_id": LAUNCH_SCHEMA_ID,
                "token": token,
                "written_at": _now(),
            },
        )
        process = isolated.spawn_with_stdin_payload(
            subprocess.Popen,
            _stage_child_argv(launch_path, stage_child_log(directory, token)),
            stdin_payload=None,
            detach_status_path=directory / CHILD_STATUS_FILE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(directory),
            env=_stage_child_env(),
            close_fds=True,
            **platform_io.process_group_launch_kwargs(),
        )
    except BaseException:
        release_running(directory, token)
        raise
    # The marker now names the child, so this process exiting never makes it dead.
    _adopt_running(directory, token, int(process.pid))
    if isinstance(process, subprocess.Popen):
        # POSIX direct child: reaped here while this process lives, never a zombie.
        threading.Thread(target=process.wait, name="host-stage-reaper", daemon=True).start()


def _launch_stage_kwargs(launch: Mapping[str, Any], directory: Path) -> dict[str, Any]:
    from .worker_workspace import WorkerWorkspace

    card = launch.get("card")
    workspace = launch.get("workspace")
    if not isinstance(card, Mapping) or not isinstance(workspace, Mapping):
        raise HostStageError("host_stage_launch_invalid")
    spec = parse_host_spec(card)
    paths = sorted(str(path) for path in launch.get("paths") or [])
    if spec is None or not paths:
        raise HostStageError("host_validation_stage_candidate_empty")
    return _stage_kwargs(
        Path(str(launch["repo_root"])),
        str(launch["request_id"]),
        str(launch["task_id"]),
        WorkerWorkspace.from_metadata(dict(workspace)),
        card,
        spec,
        paths,
        directory,
        correction_patch=str(launch.get("correction_patch") or ""),
        correction_digest=str(launch.get("correction_digest") or ""),
    )


def _launch_route_matches(launch: Mapping[str, Any], directory: Path) -> bool:
    """A launch file runs only the stage of the directory it sits in.

    Its ``repo_root``/``request_id`` must route (``stage_dir``) to
    ``directory``; anything else, including an unreadable route, is refused.
    """
    try:
        routed = stage_dir(Path(str(launch["repo_root"])), str(launch["request_id"]))
        return routed.resolve() == directory.resolve()
    except Exception:  # noqa: BLE001 -- fail closed: an unusable route never runs
        return False


def stage_child_main(argv: Sequence[str]) -> int:
    """Entry of the detached stage child (NF-2026-02666): run one launched stage.

    Re-stamps the running marker named by the launch file's token with this
    pid, runs :func:`run_host_stage` (which persists ``result.json`` and
    releases the marker) and exits. Stderr goes to :func:`stage_child_log`.
    A failure before the result leaves the marker in place: once this process
    is gone the next accept counts it as one failed attempt with that log's
    tail. Exit 2 is an unusable launch file (wrong schema, a token that is not
    a claimed ``uuid4().hex``, or a route naming another stage directory),
    1 a logged failure.
    """
    if len(argv) != 2 or argv[0] != "--run-stage":
        return 2
    launch_path = Path(argv[1])
    launch = _read_json(launch_path)
    token = str(launch.get("token") or "") if isinstance(launch, Mapping) else ""
    if not _is_stage_token(token) or not isinstance(launch, Mapping):
        return 2
    if launch.get("schema_id") != LAUNCH_SCHEMA_ID:
        return 2
    directory = launch_path.parent
    previous = sys.stderr
    with stage_child_log(directory, token).open("a", encoding="utf-8") as log:
        sys.stderr = log
        try:
            print(f"host_stage_child pid={os.getpid()} started_at={_now()}", file=log, flush=True)
            if not _launch_route_matches(launch, directory):
                print("host_stage_child launch_route_mismatch", file=log, flush=True)
                return 2
            # NF-2026-02766: a launch file another runtime wrote runs here only on
            # a compatible schema (adopted by name); an incompatible one is
            # refused by name and its marker released, so the next accept restarts.
            # An unversioned one (before this change) passed the schema_id check.
            stamp = _stamped_version(launch)
            if stamp in (STAMP_COMPATIBLE, STAMP_INCOMPATIBLE):
                skew = version_skew_refusal(launch)
                refused = stamp == STAMP_INCOMPATIBLE
                print(
                    f"host_stage_child {'refused' if refused else 'adopted'} {skew}",
                    file=log,
                    flush=True,
                )
                _record_handover(
                    directory, HANDOVER_LAUNCH_REFUSED if refused else HANDOVER_LAUNCH_ADOPTED,
                    skew, token,
                )
                if refused:
                    release_running(directory, token)
                    return 2
            if not _adopt_running(directory, token, os.getpid()):
                print("host_stage_child marker_not_owned", file=log, flush=True)
                return 0
            run_host_stage(**_launch_stage_kwargs(launch, directory), marker_token=token)
        except BaseException:  # noqa: BLE001 -- logged; the marker stays for the attempt count
            traceback.print_exc(file=log)
            log.flush()
            return 1
        finally:
            sys.stderr = previous
    return 0


def _stage_spec_and_paths(
    card: Mapping[str, Any], evidence: object
) -> tuple[HostStageSpec | None, list[str], str]:
    """``(spec, sealed paths, "")``, or ``(None, [], refusal)`` naming why no stage can run."""
    try:
        spec = parse_host_spec(card)
    except HostStageError as exc:
        return None, [], f"host_validation_stage_spec_invalid:{exc}"[:200]
    paths = _sealed_paths(evidence)
    if spec is None or not paths:
        return None, [], "host_validation_stage_candidate_empty"
    return spec, paths, ""


def _stage_kwargs(
    repo_root: Path,
    request_id: str,
    task_id: str,
    workspace: Any,
    card: Mapping[str, Any],
    spec: HostStageSpec,
    paths: list[str],
    directory: Path,
    *,
    correction_patch: str = "",
    correction_digest: str = "",
) -> dict[str, Any]:
    """The one :func:`run_host_stage` keyword set accept and the pre-review run share."""
    stage_kwargs: dict[str, Any] = {
        "repo_root": repo_root,
        "request_id": request_id,
        "task_id": task_id,
        "spec": spec,
        "tree_ops": workspace_tree_ops(workspace, card, paths, state_dir=directory),
        "base_oid": str(workspace.base_oid or ""),
        "candidate_root": Path(workspace.path),
        "allowed_writes": tuple(workspace.allowed_writes),
        "db_path": hub_resource_queue.default_db_path(repo_root),
    }
    if correction_patch:
        stage_kwargs["correction_patch"] = correction_patch
        stage_kwargs["correction_digest"] = correction_digest
    return stage_kwargs


# NF-2026-02492: declared env-skipped validation rows run on the host stage
# BEFORE review_ready, so the reviewer packet carries the proof instead of a
# skip.  The compact record lives under this key in the review_ready evidence,
# its quality_gate and the reviewer packet.
ENV_SKIP_RUN_KEY = "host_env_skip_run"
ENV_SKIP_RUN_SCHEMA_ID = "aiworkhub.host_env_skip_run.v1"
# ``ValidationRunError`` prefix of a red pre-review host run.
ENV_SKIP_RUN_FAILED = "validation_host_env_skip_failed"
_FINAL_STATES = frozenset({"passed", "failed"})


def _routed_env_skip_card(card: Any, evidence: object) -> Any:
    """*card* joined with *evidence*'s declared env-skip rows only (no neighbour route)."""
    return card_with_env_skip_host_commands(card, _evidence_validation_rows(evidence))


def evidence_has_env_skip_routes(evidence: object) -> bool:
    """Whether *evidence* holds a routed env-skip row; pure, so a card without one pays nothing."""
    return bool(_env_skip_routes(_evidence_validation_rows(evidence), None))


def run_env_skip_stage_before_review(
    repo_root: str | os.PathLike[str],
    card: Any,
    request_id: str,
    task_id: str,
    workspace: Any,
    evidence: Mapping[str, Any],
    *,
    resource_wait_seconds: float | None = None,
    archive_result: bool = False,
) -> dict[str, Any] | None:
    """Run the host stage for *evidence*'s routed env-skip rows synchronously; its final result.

    ``None`` when no declared env-skip row routes (the card is then untouched,
    explicit ``host_commands`` included: those still run at accept only).
    Otherwise the stage runs exactly like the accept-time one -- the same
    augmented card, spec, sealed paths and :func:`_stage_kwargs`, so the
    persisted result carries the digests :func:`accept_step` reuses -- under the
    claimed running marker. Fail closed: an unparseable route, marker
    contention, a stage ``error``, an unreadable result or a generated-file join
    (there is no seal to join into yet) raises :class:`HostStageError` by name;
    only a ``passed``/``failed`` result is returned.

    NF-2026-03312 (the worker-time run, ``worker_host_env_skip``):
    ``resource_wait_seconds`` bounds the wait for the CPU slot (``None``: the
    stage default), and ``archive_result`` renames the result to a
    ``result.superseded.*.json`` while the marker is still held, so neither the
    finalizer nor accept ever reads it as final; only row reuse sees it.
    """
    if not isinstance(card, Mapping):
        return None
    routed = _routed_env_skip_card(card, evidence)
    if routed is card or not card_requests_host_stage(routed):
        return None
    spec, paths, refusal = _stage_spec_and_paths(routed, evidence)
    if spec is None:
        raise HostStageError(refusal)
    root = Path(repo_root)
    directory = stage_dir(root, request_id)
    stage_kwargs = _stage_kwargs(root, request_id, task_id, workspace, routed, spec, paths, directory)
    if resource_wait_seconds is not None:
        stage_kwargs["resource_wait_seconds"] = float(resource_wait_seconds)
    token = claim_running(directory)
    if token is None:
        raise HostStageError(f"{ERROR_REFUSAL}:{PENDING_REFUSAL}")
    try:
        _archive_superseded_result(directory)
        run_host_stage(**stage_kwargs, marker_token=token)
        result = read_result(root, request_id)
        if archive_result:
            _archive_superseded_result(directory)
    finally:
        release_running(directory, token)
    state = str((result or {}).get("state") or "unreadable")
    if result is None or state not in _FINAL_STATES:
        detail = (result or {}).get("error") or (result or {}).get("detail") or ""
        raise HostStageError(f"{ERROR_REFUSAL}:{state}:{detail}"[:300])
    generated = result.get("generated")
    if isinstance(generated, Mapping) and generated.get("joined"):
        raise HostStageError(f"{ERROR_REFUSAL}:pre_review_generated_join")
    return result


# The finalizer heartbeat phase while a pre-review host stage runs. Neither
# ``validating`` (judged by the validation-stall watchdog's progress stamp, which
# the host runner never advances) nor ``materializing``: the plain heartbeat
# alone proves this finalizer is alive.
FINALIZER_HOST_STAGE_PHASE = "host_validating"
# NF-2026-03312: how long, and how often, the finalizer polls a live running
# marker of its own request (the worker's MCP server running the worker-time
# stage) before it claims the marker itself.
WORKER_TIME_STAGE_WAIT_SECONDS = 300.0
WORKER_TIME_STAGE_POLL_SECONDS = 2.0


def _await_worker_time_stage(directory: Path, heartbeat: Any, total: int) -> None:
    """Poll (bounded, heartbeat kept) while a live marker holds *directory*.

    A marker that is not live adds no heartbeat note and no wait. A dead
    holder's marker is retired by :func:`claim_running`; one still live after
    the bound is reported by the caller's claim as ``pending``, exactly as before.
    """
    deadline = time.monotonic() + WORKER_TIME_STAGE_WAIT_SECONDS
    while running_marker_live(directory) and time.monotonic() < deadline:
        heartbeat.note(FINALIZER_HOST_STAGE_PHASE, total)
        time.sleep(WORKER_TIME_STAGE_POLL_SECONDS)


def env_skip_host_stage_before_review(
    launcher: Any,
    metadata: Mapping[str, Any],
    request_id: str,
    workspace: Any,
    validations: list[dict[str, Any]],
    changed_path_hashes: Mapping[str, Any],
    heartbeat: Any,
) -> dict[str, Any] | None:
    """Run the finalizer's declared env-skipped rows on the host stage before review_ready.

    ``None`` -- no import, no card load, no stage, no heartbeat note, no event --
    unless a green row routes an env-skip (``validation_skip_audit.ENV_SKIP_ROUTED_KEYS``).
    Otherwise the compact ``host_env_skip_run`` record of a ``passed`` stage. A
    ``failed`` stage raises ``ValidationRunError`` naming the failing node ids
    (its host rows appended beside the declared ones); an unreadable card, a
    stage error, marker contention or an unroutable row raises a
    ``host_validation_error`` ``WorkspaceError``: never review_ready unproven.
    """
    # No sealed candidate (read-only research, a validation-only replay): no
    # tree to run on, so today's path is kept -- accept refuses candidate_empty.
    if not changed_path_hashes or not validations:
        return None
    evidence = {"validation": list(validations), "changed_path_hashes": dict(changed_path_hashes)}
    if not evidence_has_env_skip_routes(evidence):
        return None
    # Resolved at call time: ``process_launcher._parse_card`` stays its monkeypatch seam.
    from . import process_launcher
    from .worker_workspace import ValidationRunError, WorkspaceError

    task_id = str(metadata["task_id"])
    try:
        card = process_launcher._parse_card(launcher._show_task(task_id), task_id)
    except Exception as exc:  # noqa: BLE001 -- a named refusal, never a silent skip
        raise WorkspaceError(f"{ERROR_REFUSAL}:card_unreadable:{type(exc).__name__}:{exc}"[:300]) from exc
    _await_worker_time_stage(stage_dir(launcher.repo, request_id), heartbeat, len(validations))
    heartbeat.note(FINALIZER_HOST_STAGE_PHASE, len(validations))
    try:
        result = run_env_skip_stage_before_review(
            launcher.repo, card, request_id, task_id, workspace, evidence
        )
    except HostStageError as exc:
        text = str(exc)
        named = text if text.startswith(ERROR_REFUSAL) else f"{ERROR_REFUSAL}:{text}"
        raise WorkspaceError(named[:300]) from exc
    except Exception as exc:  # noqa: BLE001 -- recorded by name, never a pass
        raise WorkspaceError(f"{ERROR_REFUSAL}:{type(exc).__name__}:{exc}"[:300]) from exc
    finally:
        heartbeat.note()
    if result is None:
        raise WorkspaceError(f"{ERROR_REFUSAL}:env_skip_route_unrouted")
    record = env_skip_run_record(card, evidence, result)
    if record["state"] != "passed":
        named = ",".join(record["failed"]) or str(record.get("detail") or record["state"])
        raise ValidationRunError(
            f"{ENV_SKIP_RUN_FAILED}:{named}"[:500],
            [*validations, *env_skip_failure_rows(card, evidence, result)],
        )
    return record


def env_skip_gate_before_review(
    launcher: Any,
    metadata: Mapping[str, Any],
    request_id: str,
    workspace: Any,
    validations: list[dict[str, Any]],
    changed_path_hashes: Mapping[str, Any],
    heartbeat: Any,
    quality_gate: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any], float]:
    """The finalizer's one call: ``(record, quality_gate, host wall ms)``.

    Without a routed env-skip row it returns ``(None, quality_gate, 0.0)`` with
    *quality_gate* the very same object, so such a card's gate, evidence and
    validation wall time are byte-for-byte unchanged.
    """
    started = time.monotonic()
    record = env_skip_host_stage_before_review(
        launcher, metadata, request_id, workspace, validations, changed_path_hashes, heartbeat
    )
    if record is None:
        return None, quality_gate, 0.0
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return record, {**quality_gate, ENV_SKIP_RUN_KEY: record}, elapsed_ms


def env_skip_evidence(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """The review_ready evidence entry for *record*: empty when no pre-review host run happened."""
    return {} if record is None else {ENV_SKIP_RUN_KEY: dict(record)}


def _failed_node_ids(row: Mapping[str, Any]) -> list[str]:
    """Failing pytest node ids a host row's bounded tails name (``validation_runner``'s parser)."""
    from . import validation_runner

    output = f"{row.get('stdout_tail') or ''}\n{row.get('stderr_tail') or ''}"
    digest = validation_runner.pytest_validation_evidence(output, 1).get("pytest_failure_digest")
    failures = digest.get("failures") if isinstance(digest, Mapping) else None
    return [
        str(item["test"])
        for item in failures or ()
        if isinstance(item, Mapping) and isinstance(item.get("test"), str) and item["test"]
    ]


def _judged_rows(
    card: Any, evidence: object, result: Mapping[str, Any]
) -> tuple[HostStageSpec | None, list[tuple[tuple[str, ...], Mapping[str, Any], bool]]]:
    """``(spec, [(argv, row summary, failed)])`` of a pre-review result, in command order."""
    try:
        spec = parse_host_spec(_routed_env_skip_card(card, evidence))
    except HostStageError:
        return None, []
    raw = result.get("host_commands")
    rows = [row for row in raw if isinstance(row, Mapping)] if isinstance(raw, list) else []
    if spec is None:
        return None, []
    passed = result.get("state") == "passed"
    return spec, [
        (argv, row, not passed and host_command_failed(spec, argv, row))
        for argv, row in zip(spec.commands, rows)
    ]


def env_skip_run_record(
    card: Any, evidence: object, result: Mapping[str, Any]
) -> dict[str, Any]:
    """The compact ``host_env_skip_run`` record of one pre-review stage result.

    ``passed`` lists the routed files whose host command ran them without an
    env skip (pytest ``-q -rs`` prints no passing node ids, and
    :func:`host_command_failed` already proved no routed file still skipped,
    apart from a pre-existing host-platform skip); ``failed`` lists the failing
    node ids the host output names, else the routed files (or the argv) of the
    command that failed. NF-2026-02933: the pre-existing host-platform skips the
    stage recorded on its rows are listed under one ``known_unknown`` entry of
    kind ``host_platform_skip``; their rows were judged by the returncode.
    """
    from . import validation_skip_audit

    spec, judged = _judged_rows(card, evidence, result)
    routes = list(spec.env_skip_paths) if spec is not None else []
    passed: list[str] = []
    failed: list[str] = []
    platform: list[dict[str, str]] = []
    for argv, row, row_failed in judged:
        platform.extend(entry for entry in _platform_skip_entries(row) if entry not in platform)
        routed_paths = sorted(_routed_paths(spec, argv)) if spec is not None else []
        if not row_failed:
            passed.extend(path for path in routed_paths if path not in passed)
            continue
        ids = _failed_node_ids(row) or routed_paths or [" ".join(argv)]
        failed.extend(item for item in ids if item not in failed)
    state = str(result.get("state") or "unknown")
    record: dict[str, Any] = {
        "schema_id": ENV_SKIP_RUN_SCHEMA_ID,
        "state": state,
        "argv": [list(argv) for argv, _paths in routes][:MAX_REPORTED_PATHS],
        "paths": sorted({path for _argv, paths in routes for path in paths})[:MAX_REPORTED_PATHS],
        "passed": passed[:MAX_REPORTED_PATHS],
        "failed": failed[:MAX_REPORTED_PATHS],
        "finished_at": result.get("finished_at"),
    }
    if platform:
        record["known_unknown"] = [
            {
                "kind": validation_skip_audit.HOST_PLATFORM_SKIP,
                "skips": platform[:MAX_REPORTED_PATHS],
                "reason": (
                    "pre-existing platform skip (source line byte-identical in the canonical"
                    " base) reproduced by the host; row judged by its returncode"
                ),
            }
        ]
    detail = result.get("detail") or result.get("error")
    if state != "passed" and detail:
        record["detail"] = str(detail)[:500]
    return record


def env_skip_failure_rows(
    card: Any, evidence: object, result: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Validation-evidence rows for each failed host command of a red pre-review run.

    Appended beside (never over) the declared rows, so ``validation_failed_packet``
    names the failing node ids; ``returncode`` is the host stage's verdict (``1``
    for an exit-0 run that still env-skipped a routed file), ``host_returncode``
    what the process returned.
    """
    from . import validation_skip_audit

    _spec, judged = _judged_rows(card, evidence, result)
    # The row names the card's OWN declared validation text it was routed from,
    # never a re-joined argv, so nothing downstream reads an undeclared command.
    declared = card.get("validation") if isinstance(card, Mapping) else None
    allowed = {item for item in declared if isinstance(item, str)} if isinstance(declared, list) else set()
    texts: dict[tuple[str, ...], str] = {}
    for env_row in _evidence_validation_rows(evidence):
        text = env_row.get(validation_skip_audit.HOST_STAGE_COMMAND)
        if isinstance(text, str) and text in allowed:
            texts.setdefault(tuple(_routed_argv(text, allowed)), text)
    out: list[dict[str, Any]] = []
    for argv, row, row_failed in judged:
        if not row_failed:
            continue
        code = row.get("returncode")
        command = texts.get(tuple(argv), " ".join(argv))
        # NF-2026-02989: name the routed skips that failed an otherwise green
        # row (a red row already names its FAILED node ids), in the row AND at
        # the very end of its stdout tail: the packet keeps the LAST bytes of
        # stderr-then-stdout, so the line survives a long host output.
        unexempt = (
            judged_unexempt_skips(_spec, argv, row)
            if _spec is not None and not _row_failed(row)
            else []
        )
        stdout_tail = str(row.get("stdout_tail") or "")
        if unexempt:
            stdout_tail = f"{stdout_tail.rstrip(chr(10))}\n{_unexempt_skips_text(unexempt)}\n"
        out.append(
            {
                "command": command,
                "declared_command": command,
                "argv": list(argv),
                "returncode": code if type(code) is int and code != 0 else 1,
                "host_returncode": code,
                "timed_out": bool(row.get("timed_out")),
                "stdout_tail": stdout_tail,
                "stderr_tail": str(row.get("stderr_tail") or ""),
                "lane": ENV_SKIP_RUN_KEY,
                **({UNEXEMPT_HOST_SKIPS: unexempt} if unexempt else {}),
            }
        )
    return out


def accept_step(
    repo_root: Path,
    card: Mapping[str, Any],
    request_id: str,
    task_id: str,
    workspace: Any,
    evidence: Mapping[str, Any],
    *,
    correction_patch: str = "",
    correction_digest: str = "",
) -> str:
    """``""`` when acceptance may continue, otherwise a stable refusal; never blocks.

    Without a final result (none yet, a transient ``error``, one stamped by
    another stage implementation -- NF-2026-01087 -- one computed on another
    canonical base of the selected test inputs -- NF-2026-01129 -- or one run
    with another manager correction -- NF-2026-01159) the stage is started in
    the background under an exclusive running marker and accept refuses with
    ``host_validation_pending``; while that marker is live every accept refuses
    the same way and starts nothing. A later accept reads the persisted result:
    only ``passed`` lets acceptance continue. A superseded result is renamed
    beside the new one, never deleted.

    ``correction_patch``/``correction_digest`` are an ALREADY validated manager
    correction and its ``patch_sha256``; both empty (the default) is the
    uncorrected candidate, exactly as before NF-2026-01159. The stage applies
    the patch to its own candidate tree, so the result judges the corrected
    bytes; a digest that is not the patch's own refuses by name.
    """
    # NF-2026-02371: a canonical-authored env-skip row routes its command here.
    # NF-2026-02547: so do the finalization neighbour run's env-skipped tests,
    # under one hub-minted argv pinned to the candidate root the stage uses.
    where = getattr(workspace, "path", None)
    try:
        card = card_with_env_skip_host_commands(
            card,
            _evidence_validation_rows(evidence),
            evidence=evidence,
            tree=where if isinstance(where, (str, os.PathLike)) else None,
        )
    except HostStageError as exc:
        # NF-2026-02599: a named route refusal (e.g. neighbour_env_skips_unreadable).
        return str(exc)[:200]
    if not card_requests_host_stage(card):
        # NF-2026-02620: a role still pending a host measurement that was never
        # routed here is refused by name, never accepted unmeasured.
        return behavioral_host_refusal(card, evidence, None)
    if (correction_patch or correction_digest) and (
        not correction_patch or correction_digest != manager_correction_digest(correction_patch)
    ):
        return CORRECTION_MISMATCH_REFUSAL
    result = read_result(repo_root, request_id)
    # Same card, same spec, same canonical tree as the stage reads: a match means
    # the persisted result was computed on today's canonical base.
    base_digest = card_canonical_base_digest(repo_root, card)
    # NF-2026-02557: a merge-conflict failure is keyed on the canonical bytes of
    # the sealed candidate paths, the very paths the stage's tree is built from.
    changed_digest = canonical_changed_paths_digest(repo_root, _sealed_paths(evidence))
    # NF-2026-02766: a result another runtime wrote is adopted (recorded by
    # name) or refused by name and restarted below -- never silently trusted.
    final, skew = _result_handover(result, base_digest, correction_digest, changed_digest)
    if final:
        if skew:
            try:
                _record_handover(stage_dir(repo_root, request_id), HANDOVER_RESULT_ADOPTED, skew)
            except Exception as exc:  # noqa: BLE001 -- a named refusal, never an escaping raise
                return f"{ERROR_REFUSAL}:{type(exc).__name__}:{exc}"[:200]
        return _final_accept(repo_root, card, request_id, evidence)
    spec, paths, refusal = _stage_spec_and_paths(card, evidence)
    if spec is None:
        return refusal
    try:
        directory = stage_dir(repo_root, request_id)
        if running_marker_live(directory):
            # NF-2026-02766: a live child of an incompatible schema is waited out
            # by name (never run beside, never killed); its result is refused
            # and the stage restarted once it lands.
            return _live_marker_skew(directory) or PENDING_REFUSAL
        # A dead marker another runtime wrote is no attempt of this one.
        marker_skew = _retire_foreign_marker(directory)
        # NF-2026-02666: a dead marker without a result is one failed attempt;
        # after MAX_STAGE_ATTEMPTS the stage is refused by name, never restarted.
        never = _never_completed_refusal(
            directory, _attempt_identity(base_digest, correction_digest)
        )
        if never:
            return never
        stage_kwargs = _stage_kwargs(
            repo_root,
            request_id,
            task_id,
            workspace,
            card,
            spec,
            paths,
            directory,
            correction_patch=correction_patch,
            correction_digest=correction_digest,
        )
        launch = _launch_payload(
            repo_root,
            request_id,
            task_id,
            workspace,
            card,
            paths,
            correction_patch=correction_patch,
            correction_digest=correction_digest,
        )
        token = claim_running(directory)
        if token is None:
            return PENDING_REFUSAL
        try:
            # A stage that finished between the read above and the claim is final.
            latest = read_result(repo_root, request_id)
            final, skew = _result_handover(
                latest, base_digest, correction_digest, changed_digest
            )
            if final:
                release_running(directory, token)
                if skew:
                    _record_handover(directory, HANDOVER_RESULT_ADOPTED, skew)
                return _final_accept(repo_root, card, request_id, evidence)
            archived = _archive_superseded_result(directory)
            # An unversioned result (before NF-2026-02766) keeps answering
            # ``host_validation_pending``, but its restart is still named.
            named = skew or (
                version_skew_refusal(latest)
                if archived is not None
                and latest is not None
                and latest.get("state") != "unreadable"
                and _stamped_version(latest) == STAMP_UNVERSIONED
                else ""
            )
            if named:
                _record_handover(
                    directory, HANDOVER_RESULT_REFUSED, named, archived.name if archived else ""
                )
        except BaseException:
            release_running(directory, token)
            raise
        _start_background(directory, request_id, token, stage_kwargs, launch)
    except Exception as exc:  # noqa: BLE001 -- a named refusal, never an escaping raise
        return f"{ERROR_REFUSAL}:{type(exc).__name__}:{exc}"[:200]
    return skew or marker_skew or PENDING_REFUSAL


# NF-2026-02833: the accept-time stage used to start only at the FIRST accept,
# i.e. after every required reviewer had reported, so host tests and reviewers
# ran strictly in sequence. It now starts as the required reviewers launch, on
# the sealed review_ready candidate, through :func:`accept_step` itself (the
# one start path: same routing, marker, attempt bound and digests). Accept
# still requires both: it reads the result exactly as before, and a result
# whose digests no longer hold is re-run there (per row, see ``RowReuse``).
PRESTART_FILE = "prestart.json"
PRESTART_KEY = "prestart"
PRESTART_SCHEMA_ID = "aiworkhub.host_stage_prestart.v1"
PRESTART_TRIGGER = "reviewer_launch"
PRESTART_EVIDENCE_MISSING = "host_prestart_evidence_missing"
PRESTART_WORKSPACE_INVALID = "host_prestart_workspace_invalid"
PRESTART_NOT_OPTED_IN = "host_prestart_not_opted_in"
PRESTART_RAISED = "host_prestart_raised"


def _prestart_workspace(root: Path, request_id: str, evidence: Mapping[str, Any]) -> tuple[Any, str]:
    """``(workspace, "")`` of *evidence*'s sealed worker workspace, or ``(None, refusal)``.

    The same identity and shape checks accept applies before its own stage call.
    """
    from .worker_workspace import WorkerWorkspace, assert_gc_safe_workspace_shape

    meta = evidence.get("workspace")
    if not isinstance(meta, dict):
        return None, PRESTART_EVIDENCE_MISSING
    try:
        workspace = WorkerWorkspace.from_metadata(meta)
        if Path(workspace.repo) != root or workspace.request_id != request_id:
            return None, f"{PRESTART_WORKSPACE_INVALID}:identity"
        assert_gc_safe_workspace_shape(request_id, workspace.path, workspace.home, repo=root)
    except Exception as exc:  # noqa: BLE001 -- a named refusal; accept still gates
        return None, f"{PRESTART_WORKSPACE_INVALID}:{type(exc).__name__}"[:200]
    path = Path(workspace.path)
    if path.is_symlink() or not path.is_dir():
        return None, f"{PRESTART_WORKSPACE_INVALID}:missing"
    return workspace, ""


def prestart_with_reviewers(
    repo_root: str | os.PathLike[str],
    card: object,
    request_id: str,
    task_id: str,
    *,
    evidence: Mapping[str, Any] | None = None,
) -> str:
    """Start this request's accept-time host stage beside its reviewers; never blocks, never raises.

    Returns :func:`accept_step`'s answer (``host_validation_pending`` once it
    started or while it runs, ``""`` for an already final pass, or the final
    refusal), else a ``host_prestart_*`` code naming why nothing started: no
    review_ready evidence of exactly *request_id*, a workspace accept would
    refuse, or a card that routes no host command. The first answer is kept
    in ``prestart.json`` (with its wall clock) so the review packet shows when
    host validation began relative to the reviewers.
    """
    try:
        root = Path(repo_root)
        if evidence is None:
            evidence = _review_ready_evidence(root, task_id, request_id)
        if not isinstance(card, Mapping) or not isinstance(evidence, Mapping):
            return PRESTART_EVIDENCE_MISSING
        workspace, refusal = _prestart_workspace(root, request_id, evidence)
        if workspace is None:
            return refusal
        routed = card_with_env_skip_host_commands(
            card, _evidence_validation_rows(evidence), evidence=evidence, tree=workspace.path
        )
        if not card_requests_host_stage(routed):
            return PRESTART_NOT_OPTED_IN
        started = _now()
        answer = accept_step(root, card, request_id, task_id, workspace, evidence)
        directory = stage_dir(root, request_id)
        if not (directory / PRESTART_FILE).exists():
            _write_json(
                directory / PRESTART_FILE,
                {
                    "schema_id": PRESTART_SCHEMA_ID,
                    "request_id": request_id,
                    "trigger": PRESTART_TRIGGER,
                    "started_at": started,
                    "answer": str(answer)[:200],
                },
            )
        return answer
    except Exception as exc:  # noqa: BLE001 -- accept starts the stage itself
        return f"{PRESTART_RAISED}:{type(exc).__name__}"[:200]


def prestart_record(repo_root: str | os.PathLike[str], request_id: str) -> dict[str, Any] | None:
    """The stored ``prestart.json`` of *request_id*, or ``None`` when absent or not this request's."""
    try:
        payload = _read_json(stage_dir(repo_root, request_id) / PRESTART_FILE)
    except HostStageError:
        return None
    if not isinstance(payload, dict) or payload.get("request_id") != request_id:
        return None
    return {key: payload.get(key) for key in ("trigger", "started_at", "answer")}


def accept_gate(repo_root: Path, card: Mapping[str, Any], request_id: str) -> str:
    """Refuse acceptance of a host-stage card unless this request's stage passed."""
    if not card_requests_host_stage(card):
        return ""
    result = read_result(repo_root, request_id)
    if result is None:
        return "host_validation_stage_missing"
    if result.get("state") != "unreadable" and result.get("request_id") != request_id:
        return "host_validation_stage_identity_mismatch"
    state = str(result.get("state") or "unknown")
    if state == "failed" and _is_merge_conflict_result(result):
        # NF-2026-02557: the refusal names the conflict and its path.
        return f"host_validation_stage_failed:{result.get('detail')}"[:200]
    return "" if state == "passed" else f"host_validation_stage_{state}"


BEHAVIORAL_HOST_REFUSAL_PREFIX = "behavioral_gate_failed:"


def _evidence_behavioral_gate(evidence: object) -> Mapping[str, Any] | None:
    """The review_ready behavioral gate the finalizer stored in *evidence*'s ``quality_gate``."""
    gate: object = evidence
    for key in ("quality_gate", "behavioral_gate"):
        gate = gate.get(key) if isinstance(gate, Mapping) else None
    return gate if isinstance(gate, Mapping) else None


def behavioral_host_refusal(card: object, evidence: object, result: object) -> str:
    """``""`` unless *evidence*'s behavioral gate still has a role the host stage did not satisfy.

    NF-2026-02620: a role row deferred at review_ready
    (``pending_host_measurement``) is decided here by the host stage's own row
    for its routed ``host_stage_command``: the check's command maps through the
    same routing as :func:`card_with_env_skip_host_commands` to its position in
    the routed *card*'s ``host_commands`` and so to the stage *result*'s row.
    Only a ``passed`` *result* supplies rows; without one (none, failed, not
    routed) every pending role stays unmeasured and the refusal names it.
    """
    from . import quality_evidence

    gate = _evidence_behavioral_gate(evidence)
    if not quality_evidence.behavioral_gate_awaits_host(gate):
        return ""
    assert gate is not None
    try:
        spec = parse_host_spec(card)
    except HostStageError:
        spec = None
    commands = list(spec.commands) if spec is not None else []
    listed = (
        result.get("host_commands")
        if isinstance(result, Mapping) and result.get("state") == "passed"
        else None
    )
    stage_rows = listed if isinstance(listed, list) else []
    declared = card.get("validation") if isinstance(card, Mapping) else None
    allowed = {item for item in declared if isinstance(item, str)} if isinstance(declared, list) else set()
    rows: dict[int, Mapping[str, Any]] = {}
    # NF-2026-03072: the joined host argv, spelled by the one owner of that text.
    host_rows = quality_evidence.behavioral_contract_rows(
        {"host_commands": [list(argv) for argv in commands]}
    )
    for check in gate.get("checks") or []:
        if not isinstance(check, Mapping) or not isinstance(check.get("index"), int):
            continue
        if quality_evidence.BEHAVIORAL_PENDING_HOST_MEASUREMENT not in check:
            continue
        pending = check.get(quality_evidence.BEHAVIORAL_PENDING_HOST_MEASUREMENT)
        if isinstance(pending, Mapping) and pending.get("host_only") is True:
            # NF-2026-03072: a host-commands-only role row IS host_commands[index];
            # the joined argv must still match, else the role stays unmeasured.
            position = check["index"]
            if not (0 <= position < len(host_rows) and host_rows[position] == check.get("command")):
                continue
        else:
            argv = tuple(_routed_argv(check.get("command"), allowed))
            if argv not in commands:
                continue
            position = commands.index(argv)
        if position < len(stage_rows) and isinstance(stage_rows[position], Mapping):
            rows[check["index"]] = stage_rows[position]
    folded = quality_evidence.fold_host_behavioral_measurement(gate, rows)
    if folded.get("passed") is True:
        return ""
    return f"{BEHAVIORAL_HOST_REFUSAL_PREFIX}{folded.get('reason') or 'unknown'}"[:200]


def _final_accept(
    repo_root: Path, card: Mapping[str, Any], request_id: str, evidence: object
) -> str:
    """:func:`accept_gate`, then the behavioral host fold over the same persisted result."""
    refusal = accept_gate(repo_root, card, request_id)
    if refusal:
        return refusal
    return behavioral_host_refusal(card, evidence, read_result(repo_root, request_id))


def refusal_detail(repo_root: str | os.PathLike[str], request_id: str) -> dict[str, Any]:
    """What an accept refusal shows of this request's host stage result (NF-2026-01176).

    ``state`` is the persisted result's (``missing`` without one, ``unreadable``
    when it cannot be read, ``identity_mismatch`` for another request's);
    ``failed_tests`` are the first :data:`MAX_REFUSAL_FAILED_TESTS` across the
    host commands; ``returncode`` and the log paths are the first failing host
    command's. Read-only and never raises: it explains a refusal, it never
    decides one -- :func:`accept_gate` alone does.
    """
    try:
        result = read_result(repo_root, request_id)
        if result is None:
            return {"state": "missing"}
        state = str(result.get("state") or "unknown")
        if state == "unreadable":
            return {"state": "unreadable", "reason": result.get("reason")}
        if result.get("request_id") != request_id:
            return {"state": "identity_mismatch"}
        commands = result.get("host_commands")
        listed = commands if isinstance(commands, list) else []
        rows = [row for row in listed if isinstance(row, Mapping)]
        failed_tests: list[str] = []
        for row in rows:
            tests = row.get("failed_tests")
            for line in tests if isinstance(tests, list) else []:
                if len(failed_tests) >= MAX_REFUSAL_FAILED_TESTS:
                    break
                failed_tests.append(str(line)[:MAX_FAILURE_LINE_CHARS])
        failing: Mapping[str, Any] = next((row for row in rows if _row_failed(row)), {})
        return {
            "state": state,
            "failed_step": result.get("failed_step"),
            "failed_tests": failed_tests,
            "returncode": failing.get("returncode"),
            "stdout_log": failing.get("stdout_log"),
            "stderr_log": failing.get("stderr_log"),
        }
    except Exception as exc:  # noqa: BLE001 -- detail only; the refusal itself stands
        return {"state": "unreadable", "reason": type(exc).__name__}


# ------------------------------------------------------------------- read views


def task_card(repo_root: str | os.PathLike[str], task_id: str) -> Mapping[str, Any] | None:
    """The stored card of ``task_id`` for the opt-in check; ``None`` when unknown."""
    if not isinstance(task_id, str) or not task_id:
        return None
    from . import task_store

    try:
        detail = task_store.get_task(repo_root, task_id)
    except Exception:  # noqa: BLE001 -- no card, no provable opt-in; accept still gates
        return None
    if not isinstance(detail, Mapping):
        return None
    nested = detail.get("card")
    return nested if card_requests_host_stage(nested) else detail


def _fold_passing_env_path(row: Any) -> Any:
    """*row* with ``env_path`` folded to ``{entries, bytes, sha256}`` when it PASSED.

    NF-2026-02664: the whole host PATH (about 5 KB) rode every review_packet
    call even for a passing command. A failing row (non-zero returncode,
    ``spawn_error``, ``timed_out`` or ``stalled``) keeps the verbatim string
    NF-2026-01090 made visible; a row that does not state ``returncode == 0``
    is never treated as passing. Pure: the stored row is not mutated.
    """
    if not isinstance(row, Mapping):
        return row
    env_path = row.get("env_path")
    passed = (
        row.get("returncode") == 0
        and row.get("returncode") is not False
        and not row.get("spawn_error")
        and not row.get("timed_out")
        and not row.get("stalled")
    )
    if not passed or not isinstance(env_path, str):
        return row
    return {
        **row,
        "env_path": {
            "entries": sum(1 for entry in env_path.split(os.pathsep) if entry),
            "bytes": len(env_path),
            "sha256": hashlib.sha256(env_path.encode("utf-8", "surrogateescape")).hexdigest(),
        },
    }


def review_packet_section(
    repo_root: str | os.PathLike[str], request_id: str, card: object = None
) -> dict[str, Any] | None:
    """Bounded review-packet section; ``None`` unless the card opted in and a stage ran.

    NF-2026-02547: a stage that ran env-skipped finalization-neighbour tests the
    hub routed to it shows the section (listing those tests) even for a stored
    card that declares no host fields itself.
    """
    opted_in = card_requests_host_stage(card)
    result = read_result(repo_root, request_id)
    if result is None:
        return None
    routed = result.get(NEIGHBOUR_ENV_SKIP_RESULT_KEY)
    routed_paths = (
        [str(path) for path in routed][:MAX_REPORTED_PATHS] if isinstance(routed, list) else []
    )
    if not opted_in and not routed_paths:
        return None
    sweep = result.get("sweep") if isinstance(result.get("sweep"), dict) else None
    section = {
        "schema_id": SECTION_SCHEMA_ID,
        "state": str(result.get("state") or "unknown"),
        "error": result.get("error") or result.get("detail") or result.get("reason"),
        "resource": result.get("resource"),
        "failed_step": result.get("failed_step"),
        "host_commands": [_fold_passing_env_path(row) for row in result.get("host_commands") or []],
        "generated": result.get("generated"),
        "sweep": (
            {
                key: sweep.get(key)
                for key in ("requested_processes", "process_bound", "processes", "test_count", "passed", "comparison")
            }
            if sweep is not None
            else None
        ),
        "candidate_tree": candidate_tree(repo_root, request_id),
        "finished_at": result.get("finished_at"),
    }
    # NF-2026-02833: what was reused, the per-phase wall time and when the stage
    # was started beside the reviewers; shown only when the result/record has it.
    for key in (ROW_REUSE_KEY, PHASE_WALL_KEY, "started_at"):
        if isinstance(result.get(key), (Mapping, str)):
            section[key] = result[key]
    prestart = prestart_record(repo_root, request_id)
    if prestart is not None:
        section[PRESTART_KEY] = prestart
    if routed_paths:
        section[NEIGHBOUR_ENV_SKIP_RESULT_KEY] = routed_paths
    # NF-2026-02492: the declared env-skipped files the stage was routed to run.
    env_skip_paths = _declared_env_skip_paths(card)
    if env_skip_paths:
        section[HOST_ENV_SKIP_PATHS] = env_skip_paths
    return section


def _declared_env_skip_paths(card: object) -> list[str]:
    """Bounded sorted files of *card*'s declared (non-neighbour) env-skip routes."""
    entries = card.get(HOST_ENV_SKIP_PATHS) if isinstance(card, Mapping) else None
    if not isinstance(entries, list):
        return []
    paths = {
        path
        for entry in entries
        if isinstance(entry, Mapping) and entry.get("source") != NEIGHBOUR_ENV_SKIP_SOURCE
        and isinstance(entry.get("paths"), list)
        for path in entry["paths"]
        if isinstance(path, str)
    }
    return sorted(paths)[:MAX_REPORTED_PATHS]


def _review_ready_evidence(
    repo_root: str | os.PathLike[str], task_id: str, request_id: str
) -> Mapping[str, Any] | None:
    """The stored review_ready evidence of exactly *request_id*; ``None`` when absent."""
    from . import task_store

    try:
        detail = task_store.get_task(repo_root, task_id)
    except Exception:  # noqa: BLE001 -- no evidence, no routes; accept still gates
        return None
    if not isinstance(detail, Mapping):
        return None
    for holder in (detail, detail.get("card")):
        terminal = holder.get("terminal_review") if isinstance(holder, Mapping) else None
        evidence = terminal.get("evidence") if isinstance(terminal, Mapping) else None
        identity = evidence.get("request_identity") if isinstance(evidence, Mapping) else None
        if isinstance(identity, Mapping) and str(identity.get("request_id") or "") == request_id:
            return evidence
    return None


def review_packet_card(
    repo_root: str | os.PathLike[str], task_id: str, request_id: str
) -> Mapping[str, Any] | None:
    """NF-2026-02492: the stored card joined with its review_ready evidence's env-skip routes.

    What ``aiworkhub_review_packet`` hands :func:`review_packet_section`: an
    env-skip-only card opts in exactly as accept sees it. Without such rows (or
    without evidence for *request_id*) the stored :func:`task_card` itself.
    """
    stored = task_card(repo_root, task_id)
    if stored is None:
        return None
    evidence = _review_ready_evidence(repo_root, task_id, request_id)
    if evidence is None:
        return stored
    return _routed_env_skip_card(stored, evidence)


def candidate_tree(repo_root: str | os.PathLike[str], request_id: str) -> dict[str, Any]:
    """Read-only path and state of one request's full candidate tree."""
    base: dict[str, Any] = {"schema_id": TREE_SCHEMA_ID, "readonly": True, "request_id": request_id}
    try:
        state = _read_json(stage_dir(repo_root, request_id) / TREE_FILE)
    except HostStageError as exc:
        return {**base, "ok": False, "error": str(exc)}
    if state is None:
        return {**base, "ok": False, "error": "candidate_tree_not_found"}
    path = state.get("path")
    status = str(state.get("state") or "unknown")
    if status == "ready" and not (isinstance(path, str) and Path(path).is_dir()):
        status = "missing_on_disk"
    view = {
        **base,
        "ok": status != "unreadable",
        "state": status,
        "ready": status == "ready",
        "path": path,
        "updated_at": state.get("updated_at"),
    }
    # NF-2026-01176: the stage verdict sits beside the unchanged tree state, so a
    # ready tree is never read as a passed stage; only this request's own
    # ``passed`` result is ``stage_passed`` (fail closed).
    # NF-2026-02557: a failed stage names its cause here (e.g. the merge conflict).
    result = read_result(repo_root, request_id)
    stage_state = "missing" if result is None else str(result.get("state") or "unknown")
    view["stage_state"] = stage_state
    view["stage_passed"] = (
        stage_state == "passed" and result is not None and result.get("request_id") == request_id
    )
    if result is not None and stage_state == "failed":
        view["detail"] = result.get("detail")
        view["failed_step"] = result.get("failed_step")
    return view


RETAINED_TREE_SOURCE = "retained_worktree"
TREE_NOT_RETAINED = "candidate_tree_not_retained"
TREE_DIFF_REFUSED = "candidate_tree_diff_refused"

# NF-2026-03276: a program built in the Windows worker sandbox carries the Low
# mandatory integrity label and so runs with low rights when the manager starts
# it on the host. The label stays (it limits an unreviewed program); the view
# only says how to get out of it.
HOST_RUN_NOTE = (
    "built in the sandbox, runs with low rights on the host; "
    "copy the program to a new file under .scratch and run the copy"
)
_LOW_INTEGRITY_RID = 0x1000  # S-1-16-4096
_PROGRAM_SCAN_CAP = 64  # .exe candidates looked at; the diff page is bounded already


def _is_windows() -> bool:
    from .platform_io import is_windows

    return is_windows()


def _read_integrity_rid(path: str) -> int | None:
    """Mandatory integrity RID of one file (the SACL label ACE); None when unreadable.

    No other helper in the repository reads integrity labels, so this is the
    one reader: ctypes only (no dependency), READ_CONTROL access, one call.
    """
    try:
        import ctypes

        advapi32 = ctypes.WinDLL("advapi32")  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        pointer = ctypes.c_void_p
        advapi32.GetNamedSecurityInfoW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_int, ctypes.c_uint32, pointer, pointer, pointer,
            ctypes.POINTER(pointer), ctypes.POINTER(pointer),
        ]
        advapi32.GetNamedSecurityInfoW.restype = ctypes.c_uint32
        kernel32.LocalFree.argtypes = [pointer]
        kernel32.LocalFree.restype = pointer
        sacl, descriptor = pointer(), pointer()
        # SE_FILE_OBJECT = 1, LABEL_SECURITY_INFORMATION = 0x10
        status = advapi32.GetNamedSecurityInfoW(
            path, 1, 0x10, None, None, None, ctypes.byref(sacl), ctypes.byref(descriptor)
        )
        if status or not descriptor.value:
            return None
        try:
            if not sacl.value:
                return None
            head = ctypes.string_at(sacl.value, 8)
            size = int.from_bytes(head[2:4], "little")
            count = int.from_bytes(head[4:6], "little")
            acl = ctypes.string_at(sacl.value, size)
            offset = 8
            for _ in range(min(count, 64)):
                if offset + 4 > len(acl):
                    return None
                ace_type, ace_size = acl[offset], int.from_bytes(acl[offset + 2:offset + 4], "little")
                if ace_size < 4:
                    return None
                if ace_type == 0x11:  # SYSTEM_MANDATORY_LABEL_ACE_TYPE
                    sid = offset + 8  # header 4 + mask 4
                    subs = acl[sid + 1] if sid + 2 <= len(acl) else 0
                    end = sid + 8 + 4 * subs
                    if subs < 1 or end > len(acl):
                        return None
                    return int.from_bytes(acl[end - 4:end], "little")
                offset += ace_size
            return None
        finally:
            kernel32.LocalFree(descriptor)
    except Exception:  # noqa: BLE001 - an unreadable label says nothing (no note).
        return None


def _tree_holds_low_label_program(worktree: Path, files: list[Any]) -> bool:
    """True when one of the tree's new ``.exe`` files carries the Low label (Windows only)."""
    if not _is_windows():
        return False
    seen = 0
    for row in files:
        if not isinstance(row, Mapping) or row.get("status") != "added":
            continue
        relative = str(row.get("path") or "")
        if not relative.lower().endswith(".exe") or Path(relative).is_absolute():
            continue
        seen += 1
        if seen > _PROGRAM_SCAN_CAP:
            return False
        candidate = worktree / relative
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
        except OSError:
            continue
        # The label is read once, on the first program found (all were built in
        # the same sandbox); an unreadable label says nothing.
        rid = _read_integrity_rid(str(candidate))
        return rid is not None and rid <= _LOW_INTEGRITY_RID
    return False


def manager_candidate_tree_view(
    repo_root: str | os.PathLike[str], request_id: str, *, terminal_substatus: str = ""
) -> dict[str, Any]:
    """Manager view of one request's candidate: host-stage tree, else retained worktree.

    NF-2026-02545: a candidate whose host stage never ran (a ``validation_failed``
    card, or one without ``host_commands``) has no ``TREE_FILE`` but may still
    keep its registered worker worktree. This returns :func:`candidate_tree`
    unchanged whenever the host stage left a tree file (or refused the id), and
    otherwise a read-only view of that worktree: its path, recorded ``base_oid``,
    changed paths and the first diff page of
    ``source_graph_diff.diff_registered_worktree`` with its ``next_cursor``.
    Nothing retained fails closed with ``candidate_tree_not_retained`` (the known
    ``terminal_substatus`` appended); a refused diff reports its reason.
    :func:`candidate_tree` itself is untouched: the review packet and accept gate
    depend on its host-stage meaning.
    """
    view = candidate_tree(repo_root, request_id)
    if view.get("error") != "candidate_tree_not_found":
        return view
    from . import source_graph_diff

    base: dict[str, Any] = {
        "schema_id": TREE_SCHEMA_ID, "readonly": True, "request_id": request_id,
        "source": RETAINED_TREE_SOURCE,
    }
    repo = Path(repo_root)
    suffix = f":{terminal_substatus}" if terminal_substatus else ""
    try:
        _root, worktree, _head = source_graph_diff.registered_worktree(repo, request_id)
    except source_graph_diff.SourceGraphDiffError as exc:
        reason = str(exc)
        if reason == "invalid_request_id":
            return {
                **base, "source": None, "ok": False, "error": f"{TREE_NOT_RETAINED}{suffix}",
            }
        if reason.startswith("worktree_not_registered"):
            refusal = {
                **base, "source": None, "ok": False, "error": f"{TREE_NOT_RETAINED}{suffix}",
            }
            from . import sealed_copy_view

            sealed = sealed_copy_view.find_sealed_copy(repo, request_id)
            if sealed is not None:
                refusal["sealed_copy"] = sealed
            return refusal
        return {**base, "ok": False, "error": f"{TREE_DIFF_REFUSED}:{reason}"}
    try:
        page = source_graph_diff.diff_registered_worktree(repo, request_id)
    except source_graph_diff.SourceGraphDiffError as exc:
        return {**base, "ok": False, "error": f"{TREE_DIFF_REFUSED}:{exc}"}
    files = [row for row in page.get("files") or [] if isinstance(row, Mapping)]
    totals = page.get("inventory_total")
    total_files = totals.get("files") if isinstance(totals, Mapping) else None
    retained: dict[str, Any] = {
        **base,
        "ok": True,
        "state": RETAINED_TREE_SOURCE,
        "ready": False,
        "path": str(worktree),
        "base_oid": page.get("base_oid"),
        "changed_paths": [str(row.get("path")) for row in files],
        "changed_paths_complete": total_files == len(files),
        "files": files,
        "hunks": page.get("hunks") or [],
        "hunk_total": page.get("hunk_total"),
        "inventory_total": totals,
        "truncated": bool(page.get("truncated")),
        "next_cursor": page.get("next_cursor"),
        "diff_fingerprint": page.get("fingerprint"),
        "continue_with": f"aiworkhub_source_graph mode=diff target={request_id} cursor=<next_cursor>",
    }
    # NF-2026-03276: the key exists only when a labelled program is found.
    if _tree_holds_low_label_program(worktree, files):
        retained["host_run_note"] = HOST_RUN_NOTE
    return retained
