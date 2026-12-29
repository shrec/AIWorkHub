"""NF-2026-01923: run a failing declared validation on the card's base commit.

``validation_auto_rework`` (NF-01922) returned every red declared validation to
the same worker, even a command that fails identically on the commit the card
started from: the worker then loops on a failure it did not cause. This module
answers one question before that return: does the failing command also fail on
``base_oid``?

* ``base_failed``     -- every failing command fails on the base too: the
  failure is environmental (or pre-existing), never the worker's to fix.
* ``base_passed``     -- at least one failing command passes on the base: the
  candidate broke it, the NF-01922 auto-return applies unchanged.
* ``base_unrunnable`` -- the base could not be judged (no base_oid, the
  workspace could not be created, the receipt is unrunnable, anything raised).
  Unknown is never classified as environment; the reason is carried along.

The base workspace follows ``finding_reproduction.manager_reproducer``: a
scratch workspace pinned to ``base_oid`` with an empty write scope, the failing
commands run through the launcher's own receipt runner, and the workspace is
cleaned up in ``finally``. ``process_launcher`` is imported lazily, at call
time, and is never modified.

Judged results (failed/passed) are cached per (command, base tree, adapter)
under the repository's gitignored ``.aiworkhub/runtime/cache/validation_base_runs``
with a TTL and an entry cap; an expired or malformed entry is deleted on read.
An unrunnable result is never cached: an error state is re-checked.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import hashlib
import json
import os
import posixpath
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, NamedTuple, Sequence

from . import validation_failed_packet
from .platform_io import atomic_replace
from .worker_workspace import ValidationRunError, WorkspaceError

SCHEMA_ID = "aiworkhub.validation_base_triage.v1"
# v2: entries carry base_failed_node_ids; v1 entries (no ids) are misses, deleted on read.
CACHE_SCHEMA_ID = "aiworkhub.validation_base_run_cache.v2"
_NEW_FAILURES_MAX = 20
BASE_FAILED = "base_failed"
BASE_PASSED = "base_passed"
BASE_UNRUNNABLE = "base_unrunnable"
OUTCOMES = (BASE_FAILED, BASE_PASSED, BASE_UNRUNNABLE)
_IDENTITY_UNPARSED = "failure_identity_unparsed"  # red on both trees, but not provably the same failure
AFTER_BASE_FAILED = "after_base_failed_command"
CACHE_PARTS = (".aiworkhub", "runtime", "cache", "validation_base_runs")
CACHE_TTL_SECONDS = 6 * 60 * 60
CACHE_MAX_ENTRIES = 256
TAIL_MAX_BYTES = validation_failed_packet._TAIL_MAX_BYTES
_REASON_MAX = 200
_GIT_TIMEOUT_SECONDS = 60
_TREE_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_OID_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


class RunCacheSpec(NamedTuple):
    """One digest-keyed judged-run cache: where it lives and what it may serve.

    NF-2026-02718: ``load_flake_rerun`` keeps its isolated reruns in a directory
    of its own under the same read/expire/prune rules. ``ttl_seconds`` None
    means ``CACHE_TTL_SECONDS``.
    """

    parts: tuple[str, ...]
    schema_id: str
    outcomes: tuple[str, ...]
    ttl_seconds: float | None = None


BASE_RUN_CACHE = RunCacheSpec(CACHE_PARTS, CACHE_SCHEMA_ID, (BASE_FAILED, BASE_PASSED))


def cache_dir(repo: str | Path, spec: RunCacheSpec = BASE_RUN_CACHE) -> Path:
    """The in-repo cache directory; never a system temp or home location."""
    return Path(repo).joinpath(*spec.parts)


def cache_key(command: str, base_tree: str, adapter_id: str) -> str:
    payload = json.dumps([str(command), str(base_tree), str(adapter_id)], separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _last_bytes(text: str, limit: int = TAIL_MAX_BYTES) -> str:
    return validation_failed_packet._last_bytes(str(text or ""), limit)


def _entry_path(repo: Path, key: str, spec: RunCacheSpec = BASE_RUN_CACHE) -> Path:
    return cache_dir(repo, spec) / f"{key}.json"


def _cache_read(
    repo: Path, key: str, now: float, spec: RunCacheSpec = BASE_RUN_CACHE
) -> dict[str, Any] | None:
    path = _entry_path(repo, key, spec)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        entry = None
    valid = (
        isinstance(entry, dict)
        and entry.get("schema_id") == spec.schema_id
        and entry.get("key") == key
        and entry.get("outcome") in spec.outcomes
        and isinstance(entry.get("expires_at"), (int, float))
        and float(entry["expires_at"]) > now
    )
    if not valid:
        # Expired or malformed: deleted on read, never served.
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return entry


def _prune(directory: Path, now: float) -> None:
    """Delete expired entries, then the oldest beyond CACHE_MAX_ENTRIES."""
    live: list[tuple[float, Path]] = []
    for path in directory.glob("*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            expires = float(entry.get("expires_at"))
        except (OSError, ValueError, TypeError, AttributeError):
            expires = 0.0
        if expires <= now:
            try:
                path.unlink()
            except OSError:
                pass
        else:
            live.append((expires, path))
    live.sort()
    for _expires, path in live[: max(0, len(live) - CACHE_MAX_ENTRIES)]:
        try:
            path.unlink()
        except OSError:
            pass


def _cache_write(
    repo: Path, key: str, entry: Mapping[str, Any], now: float, spec: RunCacheSpec = BASE_RUN_CACHE,
    *, prune: bool = True,
) -> None:
    directory = cache_dir(repo, spec)
    directory.mkdir(parents=True, exist_ok=True)
    ttl = CACHE_TTL_SECONDS if spec.ttl_seconds is None else spec.ttl_seconds
    payload = {
        **dict(entry),
        "schema_id": spec.schema_id,
        "key": key,
        "written_at": now,
        "expires_at": now + ttl,
    }
    final = _entry_path(repo, key, spec)
    scratch = directory / f".{key}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        scratch.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        atomic_replace(scratch, final)
    finally:
        if scratch.exists():
            try:
                scratch.unlink()
            except OSError:
                pass
    if prune:
        _prune(directory, now)


def base_tree(repo: str | Path, base_oid: str) -> str:
    """The tree hash of ``base_oid``; raises when git cannot resolve it."""
    if not _OID_RE.match(str(base_oid or "")):
        raise ValueError("base_oid_invalid")
    completed = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{base_oid}^{{tree}}"],
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_SECONDS,
        check=False,
    )
    tree = (completed.stdout or "").strip()
    if completed.returncode != 0 or not _TREE_RE.match(tree):
        raise LookupError("base_tree_unresolved")
    return tree


# NF-2026-03240: the HEAD the candidate rows were validated on is recorded under this one name
# in the host-stage tree record and the validation evidence.
VALIDATED_OID_FIELD = "validated_base_oid"


def resolve_replay_oid(repo: str | Path, validated_oid: object, fallback_oid: str) -> str:
    """The commit one base replay runs on: the HEAD the rows were validated on, else the fallback.

    Every base replay (host stage, auto-return, accept failure cause) resolves through here,
    so a test red on main is judged on the HEAD the candidate was validated against. An
    absent, malformed or non-commit value, or a git call that cannot answer, falls back to
    ``fallback_oid`` (today's base_oid); the fallback is never a pass.
    """
    value = str(validated_oid or "").strip()
    if not value or not _OID_RE.match(value):
        return fallback_oid
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{value}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return fallback_oid
    return value if completed.returncode == 0 else fallback_oid


def recorded_validated_oid(repo: str | Path, evidence: Mapping[str, Any]) -> str:
    """The HEAD the rows were validated on, as the evidence or its host-stage result recorded it.

    The stage writes it into its tree record (host_validation_stage build_candidate). The
    terminal evidence does not carry that record, so it is read back through the one
    host-stage reader (the evidence's own copy, else the request's stage result). Empty when
    nothing recorded it: the caller then uses today's base_oid.
    """
    direct = evidence.get(VALIDATED_OID_FIELD)
    if direct:
        return str(direct)
    identity = evidence.get("request_identity")
    request_id = str(
        evidence.get("request_id")
        or (identity.get("request_id") if isinstance(identity, Mapping) else "")
        or ""
    )
    if not request_id:
        return ""
    result = validation_failed_packet._host_stage_result(dict(evidence), request_id, repo)
    tree = result.get("tree") if isinstance(result, Mapping) else None
    record = tree.get("record") if isinstance(tree, Mapping) else None
    return str(record.get(VALIDATED_OID_FIELD) or "") if isinstance(record, Mapping) else ""


def _process_launcher() -> Any:
    # Re-bound at call time, as in finding_reproduction.manager_reproducer.
    from . import process_launcher as _pl

    return _pl


def _row_tail(row: Mapping[str, Any]) -> str:
    stderr_tail = str(row.get("stderr_tail") or "")
    stdout_tail = str(row.get("stdout_tail") or "")
    return _last_bytes("\n".join(part for part in (stderr_tail, stdout_tail) if part))


def _row_outcome(row: Any) -> tuple[str, str]:
    """(outcome, reason) for one receipt row of the base run."""
    if not isinstance(row, Mapping):
        return BASE_UNRUNNABLE, "receipt_row_missing"
    if row.get("timed_out"):
        return BASE_UNRUNNABLE, "receipt_timed_out"
    for key in ("validation_environment_disposition", "environment_blocked", "restriction"):
        if row.get(key):
            return BASE_UNRUNNABLE, f"receipt_{key}"
    returncode = row.get("returncode")
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        return BASE_UNRUNNABLE, "receipt_returncode_missing"
    return (BASE_PASSED, "") if returncode == 0 else (BASE_FAILED, "")


def run_base(
    repo: Path, card: Mapping[str, Any], adapter_id: str, base_oid: str, commands: Sequence[str]
) -> list[dict[str, Any]]:
    """Run ``commands`` in a scratch workspace pinned to ``base_oid``."""
    _pl = _process_launcher()
    base_card = {key: value for key, value in dict(card).items() if key != "rework_predecessor"}
    tag = uuid.uuid4().hex[:16]
    workspace = dataclasses.replace(
        _pl.create_workspace(repo, f"vbase_{tag}", base_card, adapter_id, pinned_base_oid=base_oid),
        allowed_writes=(),
    )
    try:
        # NF-2026-02448: the base run sees the repo hook's assets, exactly as the
        # candidate tree does; no candidate delta, so no index sync applies.
        # A failing hook raises here, which the caller records as unrunnable.
        from . import worker_workspace

        workspace, _prepared = worker_workspace.prepare_validation_tree(
            workspace, (), prefix="vbase_tree_", commands=list(commands)
        )
        try:
            rows = _pl._run_validations_with_toolchain_receipt(
                workspace,
                list(commands),
                {},
                **_pl._validation_route_kwargs({"adapter_id": adapter_id}),
            )
        except ValidationRunError as exc:
            # A failing command RAISES with its rows retained (as in
            # process_launcher_validation); those rows are exactly what is judged.
            # ValidationEnvironmentBlocked rows keep their restriction keys, so
            # _row_outcome still reads them as unrunnable.
            rows = exc.results
    finally:
        _pl.cleanup_workspace(
            workspace.repo, workspace.path, workspace.home, background=True
        )
    return [dict(row) if isinstance(row, Mapping) else {} for row in (rows or [])]


def _unrunnable(base: dict[str, Any], reason: str) -> dict[str, Any]:
    return {**base, "outcome": BASE_UNRUNNABLE, "reason": str(reason)[:_REASON_MAX]}


def _digest_node_ids(row: Mapping[str, Any]) -> frozenset[str] | None:
    """Failing ids from the row's full-stream ``pytest_failure_digest``; None unless complete.

    Complete means: schema matches, no id was clipped, the digest names every
    failure (``omitted`` less the ``nodeids`` top-up is 0, the accounting of
    ``accept_neighbour_tests._digest_entries``) and the totals line's
    failed+error count equals the id count.
    """
    from .process_launcher_validation import _PYTEST_ERROR_COUNT_RE, _PYTEST_FAILED_COUNT_RE
    from .validation_runner import PYTEST_DIGEST_TEST_MAX_CHARS, PYTEST_FAILURE_DIGEST_SCHEMA

    digest = row.get("pytest_failure_digest")
    if row.get("timed_out") or not isinstance(digest, Mapping):
        return None
    failures, nodeids, omitted = digest.get("failures"), digest.get("nodeids") or [], digest.get("omitted")
    if digest.get("schema") != PYTEST_FAILURE_DIGEST_SCHEMA or not isinstance(failures, (list, tuple)):
        return None
    if not isinstance(nodeids, (list, tuple)) or not isinstance(omitted, int) or isinstance(omitted, bool):
        return None
    names: list[Any] = []
    for item in failures:
        if not isinstance(item, Mapping) or item.get("test_clipped"):
            return None
        names.append(item.get("test"))
    ids = {name.strip() for name in names if isinstance(name, str) and name.strip()}
    remaining = max(0, omitted)
    for name in nodeids:
        if isinstance(name, str) and name.strip() and name.strip() not in ids:
            ids.add(name.strip())
            remaining = max(0, remaining - 1)
    # a bare node id at the clip bound was cut by _digest_failure: never an identity
    if remaining or not ids or any(len(i) >= PYTEST_DIGEST_TEST_MAX_CHARS and i.endswith("...") for i in ids):
        return None
    totals = digest.get("totals")
    if not isinstance(totals, str):
        return None
    counts = [int(v) for rx in (_PYTEST_FAILED_COUNT_RE, _PYTEST_ERROR_COUNT_RE) for v in rx.findall(totals)]
    return frozenset(ids) if counts and sum(counts) == len(ids) else None


def failed_node_ids(row: Any) -> frozenset[str] | None:
    """The strict pytest failure identity of one row, or None when it cannot be parsed.

    The row's tail is tried first; when it is truncated or unparseable the
    complete, count-checked full-stream digest is the fallback (NF-2026-02693).
    """
    # ponytail: identity is pytest node ids only; a non-pytest command never parses here, and _judge falls back to the normalized tail (_same_failure_tail).
    from .process_launcher_validation import pytest_failed_node_ids

    if not isinstance(row, Mapping):
        return None
    try:
        ids: frozenset[str] | None = pytest_failed_node_ids(row)
    except WorkspaceError:
        ids = None
    if ids is not None and (ids or row.get("returncode") == 0):
        return ids
    return _digest_node_ids(row)


def _same_failure_tail(base_tail: str, candidate_row: Any) -> bool:
    """True when the base and candidate tails match after normalization; never for an empty tail."""
    if not isinstance(candidate_row, Mapping):
        return False
    from .validation_auto_rework import normalize_tail  # lazy: validation_auto_rework imports this module

    base = normalize_tail(base_tail)
    return bool(base) and base == normalize_tail(_row_tail(candidate_row))


def _judge(result: dict[str, Any], candidate_row: Any) -> dict[str, Any]:
    """Compare a raw base_failed result's ids with the candidate's; adds the verdict."""
    if result["outcome"] != BASE_FAILED:
        return result
    stored = result.pop("base_failed_node_ids", None)
    base_ids = frozenset(str(i) for i in stored) if isinstance(stored, list) else None
    candidate_ids = failed_node_ids(candidate_row)
    if not base_ids and not candidate_ids and _same_failure_tail(str(result.get("base_tail") or ""), candidate_row):
        return result
    if not base_ids or not candidate_ids:
        return {**result, "outcome": BASE_UNRUNNABLE, "reason": _IDENTITY_UNPARSED}
    new = sorted(candidate_ids - base_ids)
    if new:
        return {**result, "outcome": BASE_PASSED, "reason": "candidate_new_failures",
                "new_failures": new[:_NEW_FAILURES_MAX]}
    return result


def _follow_first_failure(ordered: list[dict[str, Any]], candidate_rows: Mapping[str, Any]) -> None:
    """NF-2026-03298: what fails after a base-red first command is base-red too.

    A build after a failed configure step ends with one tail on the base and
    another on the candidate, so :func:`_judge` cannot identify it. The card cannot
    pass while its first failing command fails identically on the base, whatever a
    worker changes. A command that passes on the base, or whose candidate row names
    its failing tests, stays as judged.
    """
    if not ordered or ordered[0]["outcome"] != BASE_FAILED:
        return
    for entry in ordered[1:]:
        if entry.get("reason") == _IDENTITY_UNPARSED and not failed_node_ids(candidate_rows.get(entry["command"])):
            entry.update(outcome=BASE_FAILED, reason=AFTER_BASE_FAILED)


def triage(
    repo: str | Path,
    *,
    card: Mapping[str, Any],
    base_oid: str,
    adapter_id: str,
    commands: Sequence[str],
    candidate_rows: Mapping[str, Mapping[str, Any]] | None = None,
    now: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Classify the failing ``commands`` by their base-commit result. Never raises.

    ``candidate_rows`` maps each command to the candidate's terminal validation
    row; a base failure counts as "identical" when the candidate's failing
    pytest node ids are a subset of the base's, or, when neither side parses to
    pytest node ids, when the candidate's normalized tail equals the base tail.
    """
    base: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        "base_oid": str(base_oid or "") or None,
        "base_tree": None,
        "adapter_id": str(adapter_id or ""),
        "commands": [],
        "cache_hits": 0,
        "base_runs": 0,
    }
    try:
        return _triage(Path(repo), base, card, str(base_oid or ""), str(adapter_id or ""),
                       [str(c) for c in commands if c], dict(candidate_rows or {}), now)
    except Exception as exc:  # noqa: BLE001 -- unknown is base_unrunnable, never environment
        return _unrunnable(base, type(exc).__name__)


def _triage(
    repo: Path, base: dict[str, Any], card: Mapping[str, Any], base_oid: str, adapter_id: str,
    commands: list[str], candidate_rows: Mapping[str, Any], now: Callable[[], float],
) -> dict[str, Any]:
    if not commands:
        return _unrunnable(base, "no_failing_command")
    if not base_oid:
        return _unrunnable(base, "base_oid_missing")
    if not adapter_id:
        return _unrunnable(base, "adapter_id_missing")
    tree = base_tree(repo, base_oid)
    base["base_tree"] = tree
    results: dict[str, dict[str, Any]] = {}
    pending: list[str] = []
    for command in dict.fromkeys(commands):
        entry = _cache_read(repo, cache_key(command, tree, adapter_id), now())
        if entry is None:
            pending.append(command)
        else:
            base["cache_hits"] += 1
            results[command] = {
                "command": command,
                "outcome": entry["outcome"],
                "base_returncode": entry.get("base_returncode"),
                "base_tail": _last_bytes(str(entry.get("base_tail") or "")),
                "base_failed_node_ids": entry.get("base_failed_node_ids"),
                "cached": True,
            }
    if pending:
        base["base_runs"] = 1
        try:
            rows = run_base(repo, card, adapter_id, base_oid, pending)
        except Exception as exc:  # noqa: BLE001 -- create/run failures are unrunnable
            return _unrunnable(base, f"base_run_raised:{type(exc).__name__}")
        wrote = False
        for index, command in enumerate(pending):
            row = rows[index] if index < len(rows) else None
            outcome, reason = _row_outcome(row)
            ids = failed_node_ids(row) if outcome == BASE_FAILED else None
            result: dict[str, Any] = {
                "command": command,
                "outcome": outcome,
                "base_returncode": row.get("returncode") if isinstance(row, Mapping) else None,
                "base_tail": _row_tail(row) if isinstance(row, Mapping) else "",
                "base_failed_node_ids": sorted(ids) if ids else None,
                "cached": False,
            }
            if reason:
                result["reason"] = reason
            results[command] = result
            if outcome != BASE_UNRUNNABLE:
                cached_entry: dict[str, Any] = {
                    "outcome": outcome, "command": command, "base_tree": tree,
                    "adapter_id": adapter_id, "base_returncode": result["base_returncode"],
                    "base_tail": result["base_tail"],
                }
                if ids:
                    cached_entry["base_failed_node_ids"] = sorted(ids)
                try:
                    _cache_write(
                        repo, cache_key(command, tree, adapter_id), cached_entry, now(), prune=False
                    )
                    wrote = True
                except OSError:
                    pass  # an unwritable cache only costs a re-run next time
        if wrote:
            # One prune per run: each write above skipped it (NF-2026-03343).
            try:
                _prune(cache_dir(repo, BASE_RUN_CACHE), now())
            except OSError:
                pass  # an unpruned cache only costs a later scan
    ordered = [
        _judge(results[command], candidate_rows.get(command)) for command in dict.fromkeys(commands)
    ]
    _follow_first_failure(ordered, candidate_rows)
    for entry in ordered:
        entry.pop("base_failed_node_ids", None)
    base["commands"] = ordered
    outcomes = {entry["outcome"] for entry in ordered}
    if BASE_PASSED in outcomes:
        reason = next((str(e.get("reason") or "") for e in ordered if e["outcome"] == BASE_PASSED), "")
        return {**base, "outcome": BASE_PASSED, "reason": reason}
    if outcomes == {BASE_FAILED}:
        return {**base, "outcome": BASE_FAILED, "reason": ""}
    reason = next((str(e.get("reason") or "") for e in ordered if e["outcome"] == BASE_UNRUNNABLE), "")
    return _unrunnable(base, reason or "receipt_unrunnable")


def needfix_dedupe_identity(command: str, base_tree_hash: str) -> tuple[str, str]:
    """(title, description) that depend only on (command, base tree): the store's dedupe key.

    The command is shown truncated, so the sha256 of the FULL command keeps two
    long commands that share a prefix on separate NeedFixes.
    """
    full = str(command)
    short = full[:120]
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:12]
    title = f"Declared validation fails on the base commit: {short} [cmd {digest}]"
    description = (
        "A card's declared validation failed on the candidate AND identically on the card's "
        "base commit, so it was classified as environment (NF-2026-01923) and not returned "
        f"to the worker.\ncommand: {short} [cmd {digest}]\nbase_tree: {base_tree_hash}\n"
        "Fix the baseline or the validation environment; the card cannot pass until then."
    )
    return title, description


# NF-2026-02986: a quality-gate check is never base-run as a whole command here;
# its failing test files are each judged on their own (gate_failing_test_files below).
GATE_COMMAND_PREFIX = "quality_gate:"


def never_base_run(entry: Mapping[str, Any]) -> bool:
    """True for a packet entry that is no declared validation command.

    Declared rows carry no ``source``; a host-stage step (NF-2026-02940) or a
    quality-gate entry carries one, and a gate blocker command is
    ``quality_gate:<id>``. Any sourced entry is skipped: unknown is never run.
    """
    command = str(entry.get("command") or "")
    return bool(entry.get("source")) or not command or command.startswith(GATE_COMMAND_PREFIX)


# vscode-extension/test/run-all.js runs every file, names each failing one, and repeats them in a closing block.
_RUN_ALL_FILE = r"([A-Za-z0-9_][A-Za-z0-9_.-]*\.test\.js)"
_RUN_ALL_FAIL_RE = re.compile(
    rf"(?m)^\s*(?:Failed to start {_RUN_ALL_FILE}:"
    rf"|{_RUN_ALL_FILE} (?:failed with exit code|timed out after|could not run in isolation))"
)
_GATE_TEXT_MAX_CHARS = 64 * 1024


def _prefix_dir(command: Any) -> str:
    """The ``npm --prefix <dir>`` directory of a gate command; ``""`` when absent or unsafe."""
    tokens = [str(t) for t in command] if isinstance(command, (list, tuple)) else str(command or "").split()
    found = ""
    for index, token in enumerate(tokens):
        if token == "--prefix" and index + 1 < len(tokens):
            found = tokens[index + 1]
        elif token.startswith("--prefix="):
            found = token.split("=", 1)[1]
    text = found.strip().strip("'\"").replace("\\", "/").rstrip("/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or ":" in text or text != posixpath.normpath(text):
        return ""
    # Plain path characters only and never a leading "-": the result is spliced into `node <path>`.
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", text):
        return ""
    return "" if any(part in ("", ".", "..") for part in text.split("/")) else text


def gate_failing_test_files(row: Any) -> list[str]:
    """Every repository-relative test file a failed gate check row names, sorted.

    Read from the row's ``summary`` and ``error`` (run-all's FAIL lines, also repeated
    in its closing block) and its ``command`` (``npm --prefix <dir> test`` runs
    ``<dir>/test/*.test.js``). No file named, or an unresolvable directory, is
    ``[]``: the caller keeps today's auto-return.
    """
    if not isinstance(row, Mapping):
        return []
    text = "\n".join(str(row.get(key) or "") for key in ("summary", "error"))[-_GATE_TEXT_MAX_CHARS:]
    names = {a or b for a, b in _RUN_ALL_FAIL_RE.findall(text)}
    # EvidenceCheck.to_dict(): the declared ``command`` list, else the resolved ``executed_command``.
    directory = _prefix_dir(row.get("command")) or _prefix_dir(row.get("executed_command"))
    if not names or not directory:
        return []
    return [f"{directory}/test/{name}" for name in sorted(names)]


def canonical_changed_since(repo: str | Path, base_oid: str, path: str) -> bool | None:
    """Whether canonical HEAD's ``path`` differs from ``base_oid``'s; None when unknown."""
    if not _OID_RE.match(str(base_oid or "")) or not str(path or "").strip():
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo), "diff", "--quiet", str(base_oid), "HEAD", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {0: False, 1: True}.get(completed.returncode)


def isolated_file_row(
    card: Mapping[str, Any], metadata: Mapping[str, Any], evidence: Mapping[str, Any], path: str
) -> dict[str, Any] | None:
    """The one validation row of just ``path`` (``node <path>``) on a fresh combined candidate tree.

    None when there is no row to judge (no candidate identity, the tree or the
    run failed, an environment-blocked run, not exactly one row). A timed-out
    or restricted row is returned as it is: :func:`_row_outcome` judges it.
    Never cached: it runs at most once per gate failure. Raises only
    ``FinalizationCancelled``.
    """
    from .finalize_retry_dispatch import FinalizationCancelled

    changed = evidence.get("changed_path_hashes")
    workspace = evidence.get("workspace")
    if not str(path).endswith(".test.js") or not isinstance(changed, Mapping) or not changed:
        return None
    if not isinstance(workspace, Mapping):
        return None
    try:
        from . import host_heavy_slots, worker_workspace

        _pl = _process_launcher()
        source = worker_workspace.WorkerWorkspace.from_metadata(dict(workspace))
        tree_card = {key: value for key, value in dict(card).items() if key != "rework_predecessor"}
        route = _pl._validation_route_kwargs(metadata)
        tree = _pl.create_combined_validation_workspace(source, tree_card, sorted(str(p) for p in changed))[0]
        try:
            try:
                with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
                    rows = _pl._run_validations_with_toolchain_receipt(tree, [f"node {path}"], metadata, **route)
            except worker_workspace.ValidationEnvironmentBlocked:
                return None
            except ValidationRunError as exc:
                rows = exc.results
        finally:
            _pl.cleanup_workspace(tree.repo, tree.path, tree.home, background=True)
    except FinalizationCancelled:
        raise
    except Exception:  # noqa: BLE001 -- no verdict is never a pass
        return None
    rows = list(rows or [])
    if len(rows) != 1 or not isinstance(rows[0], Mapping):
        return None
    return dict(rows[0])


# The isolated row of the rerun that ran inside ``capture_isolated_rows`` (context-local, so concurrent finalizers never mix).
_ISOLATED_ROWS: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "validation_base_triage_isolated_rows", default=None
)
# NF-2026-03160: the failing output a worker (or the manager) sees for a gate file.
GATE_TAIL_MAX_BYTES = 1500


@contextlib.contextmanager
def capture_isolated_rows() -> Iterator[list[dict[str, Any]]]:
    """Collect the row of every :func:`isolated_file_rerun` made inside the block."""
    rows: list[dict[str, Any]] = []
    token = _ISOLATED_ROWS.set(rows)
    try:
        yield rows
    finally:
        _ISOLATED_ROWS.reset(token)


def gate_row_tail(row: Any, limit: int = GATE_TAIL_MAX_BYTES) -> str:
    """The last ``limit`` bytes of one row's output, empty when the row is no row."""
    return _last_bytes(_row_tail(row), limit) if isinstance(row, Mapping) else ""


def isolated_file_rerun(
    card: Mapping[str, Any], metadata: Mapping[str, Any], evidence: Mapping[str, Any], path: str
) -> bool | None:
    """One run of just ``path`` (``node <path>``) on a fresh combined candidate tree.

    True passed, False failed, None no verdict (no candidate identity, the tree or
    the run failed, a restricted or timed-out row). Never cached: it runs at most
    once per gate failure. Raises only ``FinalizationCancelled``.
    """
    row = isolated_file_row(card, metadata, evidence, path)
    if row is None:
        return None
    sink = _ISOLATED_ROWS.get()
    if sink is not None:
        sink.append(row)
    outcome, _reason = _row_outcome(row)
    return {BASE_PASSED: True, BASE_FAILED: False}.get(outcome)


def gate_file_red_on_base(
    repo: str | Path, card: Mapping[str, Any], base_oid: str, adapter_id: str, path: str,
    candidate_row: Mapping[str, Any] | None,
) -> bool | None:
    """True when ``node <path>`` fails on ``base_oid`` with the candidate's failure, False when it passes there.

    NF-2026-03160: a file that is red alone on the candidate and red on the
    card's base too is not the worker's fault. The comparison and the cache are
    :func:`triage`'s (failure identity via ``_judge``); anything it cannot judge is None.
    """
    command = f"node {path}"
    result = triage(
        repo, card=card, base_oid=base_oid, adapter_id=adapter_id,
        commands=[command], candidate_rows={command: candidate_row},  # type: ignore[dict-item]
    )
    return {BASE_FAILED: True, BASE_PASSED: False}.get(str(result.get("outcome")))
