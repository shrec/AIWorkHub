"""NF-2026-02718: rerun only the failing pytest node ids of a red row once, in isolation.

A declared or neighbour row that goes red under host load holds a sound candidate
for the manager. Before such a hold is recorded, :func:`isolated_rerun` answers one
question: do exactly the failing node ids pass when they run alone (``-n 0``) on the
same candidate?

* ``isolated_passed`` -- every failing node passed alone: the red row was load
  sensitive, and ``validation_auto_rework`` routes the candidate to one
  validation-only replay.
* ``isolated_failed`` -- at least one node is still red: the hold stands.
* ``not_run``         -- nothing was proven (node ids unparsed or not safe to pass
  on, no candidate digest, the tree or the run failed, a node was skipped). The
  reason is named and the hold stands: unknown is never a flake.

The run uses the finalizer's own parts: the combined candidate tree, the launcher's
receipt runner with the request's metadata (same lane and interpreter) and
``neighbour_command(serial=True)``. Node ids come only from
``validation_base_triage.failed_node_ids``.

Verdicts are cached by (candidate digest, sorted node ids, failing commands) with
the base triage's cache rules, so a repeat is served, never rerun. A key that cannot
be computed never runs. An absent, expired or malformed entry is an ordinary miss
and runs once. ``not_run`` is never cached. The cache only saves work: whether a
replay was already spent is read from the durable reject history by the caller.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import validation_base_triage, validation_failed_packet, validation_replay_policy
from .finalize_retry_dispatch import FinalizationCancelled

SCHEMA_ID = "aiworkhub.load_flake_rerun.v1"
CLASSIFICATION = "load_sensitive_flake"
ISOLATED_PASSED = "isolated_passed"
ISOLATED_FAILED = "isolated_failed"
NOT_RUN = "not_run"
# Content-addressed, so it outlives the base triage's TTL; still bounded by it and
# by validation_base_triage.CACHE_MAX_ENTRIES.
RERUN_CACHE = validation_base_triage.RunCacheSpec(
    parts=(".aiworkhub", "runtime", "cache", "load_flake_reruns"),
    schema_id="aiworkhub.load_flake_rerun_cache.v1",
    outcomes=(ISOLATED_PASSED, ISOLATED_FAILED),
    ttl_seconds=30 * 24 * 60 * 60,
)
_REASON_MAX = 200
_COMMAND_MAX = 512
_NODE_MAX = 512
# One test in one repository-relative file, safe as one unquoted command token.
_NODE_RE = re.compile(r"(?![-/])[^\s'\"`\\$;&|<>:*?\[\]]+\.py::[^\s'\"`\\$;&|<>]+")


def not_run(reason: str, **fields: Any) -> dict[str, Any]:
    return {"schema_id": SCHEMA_ID, "outcome": NOT_RUN, "reason": str(reason)[:_REASON_MAX], **fields}


def candidate_digest(evidence: Mapping[str, Any]) -> str:
    """The candidate's identity, by the replay policy's own definition; ``""`` when unsealed."""
    return validation_replay_policy.candidate_digest(evidence.get("changed_path_hashes"))


def _failing_rows(evidence: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The failing rows, by the validation_failed packet's own definition of one."""
    rows = evidence.get("validation")
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, Mapping)
        and validation_failed_packet.packet_from_evidence(
            task_id=None, request_id="", evidence={"validation": [dict(row)]}, roles=None
        )["failing"]
    ]


def _row_command(row: Mapping[str, Any]) -> str:
    return str(row.get("declared_command") or row.get("command") or "")


def _row_seconds(row: Mapping[str, Any]) -> Any:
    """The row's recorded wall time: the runner's key first, then the packet's older ones."""
    for key in ("duration_seconds", "duration_s", "duration"):
        if row.get(key) is not None:
            return row.get(key)
    return None


def _node_refusal(nodes: Sequence[str]) -> str:
    """Why these node ids may not be rerun as they are, or ``""``."""
    from .accept_neighbour_tests import MAX_FLAKY_RERUN_NODES

    if len(nodes) > MAX_FLAKY_RERUN_NODES:
        return f"over_max_nodes:{len(nodes)}>{MAX_FLAKY_RERUN_NODES}"
    for node in nodes:
        # A bare file (a collection error) would rerun the whole file; a clipped id
        # names no test.
        if (
            len(node) > _NODE_MAX
            or node.endswith("...")
            or not _NODE_RE.fullmatch(node)
            or ".." in node.split("::", 1)[0].split("/")
        ):
            return f"node_not_rerunnable:{node[:80]}"
    return ""


def rerun_key(candidate: str, nodes: Sequence[str], commands: Sequence[str]) -> str:
    payload = json.dumps([candidate, sorted(nodes), sorted(commands)], separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _all_passed(row: Mapping[str, Any], count: int) -> bool:
    """True only when pytest itself reports ``count`` passed tests: a skip is no pass."""
    from .validation_runner import pytest_validation_evidence

    outcomes = row.get("pytest_outcomes")
    if not isinstance(outcomes, Mapping):
        outcomes = pytest_validation_evidence(str(row.get("stdout_tail") or ""), 0).get("pytest_outcomes")
    return isinstance(outcomes, Mapping) and outcomes.get("passed") == count


def _run(
    card: Mapping[str, Any], metadata: Mapping[str, Any], evidence: Mapping[str, Any],
    nodes: Sequence[str], clock: Callable[[], float],
) -> tuple[str, float, list[Any]]:
    """(command, seconds, rows) of the node ids alone on a fresh combined candidate tree."""
    from . import finalize_retry_dispatch, host_heavy_slots, worker_workspace
    from .accept_neighbour_tests import neighbour_command

    _pl = validation_base_triage._process_launcher()
    source = worker_workspace.WorkerWorkspace.from_metadata(dict(evidence["workspace"]))
    tree_card = {key: value for key, value in dict(card).items() if key != "rework_predecessor"}
    route = _pl._validation_route_kwargs(metadata)
    finalize_retry_dispatch.note_materializing(1)
    tree = _pl.create_combined_validation_workspace(
        source, tree_card, sorted(str(path) for path in evidence["changed_path_hashes"])
    )[0]
    try:
        command = neighbour_command(nodes, serial=True, tree=tree.path)
        finalize_retry_dispatch.note_validating(1)
        started = clock()
        try:
            with host_heavy_slots.slot_priority(host_heavy_slots.RERUN):
                rows = _pl._run_validations_with_toolchain_receipt(tree, [command], metadata, **route)
        except worker_workspace.ValidationEnvironmentBlocked:
            raise  # no verdict on the nodes
        except worker_workspace.ValidationRunError as exc:
            rows = exc.results
        return command, round(max(0.0, clock() - started), 3), list(rows or [])
    finally:
        _pl.cleanup_workspace(tree.repo, tree.path, tree.home)


def _judge(rows: Sequence[Any], count: int) -> tuple[str, str]:
    """(outcome, reason) of the isolated run's one row."""
    if len(rows) != 1:
        return NOT_RUN, f"receipt_row_count:{len(rows)}"
    outcome, reason = validation_base_triage._row_outcome(rows[0])
    if outcome == validation_base_triage.BASE_PASSED:
        return (ISOLATED_PASSED, "") if _all_passed(rows[0], count) else (NOT_RUN, "nodes_not_all_passed")
    if outcome == validation_base_triage.BASE_FAILED:
        if validation_base_triage.failed_node_ids(rows[0]):
            return ISOLATED_FAILED, ""
        return NOT_RUN, "rerun_not_a_parseable_test_verdict"
    return NOT_RUN, reason


def isolated_rerun(
    repo: str | Path,
    *,
    card: Mapping[str, Any],
    metadata: Mapping[str, Any],
    evidence: Mapping[str, Any],
    now: Callable[[], float] = time.time,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The isolated verdict on the failing nodes of ``evidence``.

    Raises only ``FinalizationCancelled``: a fenced finalizer must unwind.
    """
    try:
        return _isolated_rerun(Path(repo), card, metadata, evidence, now, clock)
    except FinalizationCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 -- unknown is never a flake
        return not_run(f"rerun_raised:{type(exc).__name__}")


def _isolated_rerun(
    repo: Path, card: Mapping[str, Any], metadata: Mapping[str, Any], evidence: Mapping[str, Any],
    now: Callable[[], float], clock: Callable[[], float],
) -> dict[str, Any]:
    rows = _failing_rows(evidence)
    if not rows:
        return not_run("no_failing_row")
    found: set[str] = set()
    for row in rows:
        if validation_base_triage._row_outcome(row)[0] != validation_base_triage.BASE_FAILED:
            return not_run("failing_row_not_a_test_verdict")
        ids = validation_base_triage.failed_node_ids(row)
        if not ids:
            return not_run("nodeids_unparsed")
        found |= ids
    nodes = sorted(found)
    refusal = _node_refusal(nodes)
    if refusal:
        return not_run(refusal)
    candidate = candidate_digest(evidence)
    if not candidate:
        return not_run("candidate_digest_missing")
    if not isinstance(evidence.get("workspace"), Mapping):
        return not_run("candidate_workspace_missing")

    key = rerun_key(candidate, nodes, [_row_command(row) for row in rows])
    record: dict[str, Any] = {
        "key": key,
        "candidate_sha256": candidate,
        "nodeids": nodes,
        "original": [
            {
                "command": _row_command(row)[:_COMMAND_MAX],
                "duration_seconds": _row_seconds(row),
                "finalization_neighbour": row.get("finalization_neighbour") is True,
            }
            for row in rows
        ],
    }
    entry = validation_base_triage._cache_read(repo, key, now(), RERUN_CACHE)
    cached = entry is not None
    if entry is None:
        command, seconds, rerun_rows = _run(card, metadata, evidence, nodes, clock)
        outcome, reason = _judge(rerun_rows, len(nodes))
        if outcome == NOT_RUN:
            return not_run(reason, **record)
        entry = {"outcome": outcome, "command": command[:_COMMAND_MAX], "duration_seconds": seconds}
        try:
            validation_base_triage._cache_write(repo, key, entry, now(), RERUN_CACHE)
        except OSError:
            pass  # an unwritable cache only costs a rerun next time
    return {
        "schema_id": SCHEMA_ID,
        "outcome": entry["outcome"],
        "reason": "",
        **record,
        "command": entry.get("command"),
        "duration_seconds": entry.get("duration_seconds"),
        "cached": cached,
    }


WALL_CLOCK_BOUND_MARKER = "wall_clock_bound"  # the pytest marker that tests/conftest.py also names
_MARKER_SOURCE_MAX = 2 * 1024 * 1024  # bytes; a larger test file is not read, so it is not marked
_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef)


def _is_wall_clock_marker(expr: ast.expr) -> bool:
    """True for ``pytest.mark.wall_clock_bound``, bare or called."""
    if isinstance(expr, ast.Call):
        expr = expr.func
    return (
        isinstance(expr, ast.Attribute)
        and expr.attr == WALL_CLOCK_BOUND_MARKER
        and isinstance(expr.value, ast.Attribute)
        and expr.value.attr == "mark"
        and isinstance(expr.value.value, ast.Name)
        and expr.value.value.id == "pytest"
    )


def _module_marked(tree: ast.Module) -> bool:
    """The last top-level ``pytestmark`` decides, as Python binds it: one mark or a list."""
    marked = False
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            names, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            names, value = [stmt.target], stmt.value
        else:
            continue
        if not any(isinstance(name, ast.Name) and name.id == "pytestmark" for name in names):
            continue
        marks = [] if value is None else (value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value])
        marked = any(_is_wall_clock_marker(mark) for mark in marks)
    return marked


def _node_marked(tree: ast.Module, parts: Sequence[str]) -> bool:
    """Whether the test named by ``parts`` (``[name]`` or ``[class, name]``) is marked."""
    if _module_marked(tree):
        return True
    name = parts[-1].split("[", 1)[0]
    if len(parts) == 1:
        found = [(node, None) for node in tree.body if isinstance(node, _FUNCTION_NODES) and node.name == name]
    else:
        found = [
            (method, owner)
            for owner in tree.body
            if isinstance(owner, ast.ClassDef) and owner.name == parts[0]
            for method in owner.body
            if isinstance(method, _FUNCTION_NODES) and method.name == name
        ]
    return bool(found) and all(
        any(_is_wall_clock_marker(dec) for dec in func.decorator_list)
        or (owner is not None and any(_is_wall_clock_marker(dec) for dec in owner.decorator_list))
        for func, owner in found
    )


def _parse_test_file(read_source: Callable[[str], str | None], path: str) -> ast.Module | None:
    try:
        text = read_source(path)
        return None if text is None else ast.parse(text, filename=path)
    except Exception:  # noqa: BLE001 -- unreadable or unparsable is never a marker
        return None


def wall_clock_bound_verdict(nodes: Sequence[str], read_source: Callable[[str], str | None]) -> bool:
    """True only when every node id names a test whose source marks it ``wall_clock_bound``.

    ``read_source`` returns a repo-relative file's text, or None. An unreadable, oversized
    or unparsable file, an unknown test or a malformed node id is not marked: unknown is
    never a marker. Pure: the source is read by the caller, parsed here with ``ast`` only.
    """
    if not nodes:
        return False
    trees: dict[str, ast.Module | None] = {}
    for node in nodes:
        path, sep, rest = node.partition("::")
        parts = rest.split("::") if sep else []
        if not path or len(parts) not in (1, 2) or not all(parts):
            return False
        if path not in trees:
            trees[path] = _parse_test_file(read_source, path)
        tree = trees[path]
        if tree is None or not _node_marked(tree, parts):
            return False
    return True


def auto_return_wall_clock_bound(evidence: Mapping[str, Any], read_source: Callable[[str], str | None]) -> bool:
    """True only when every failing row parses and every failed node is ``wall_clock_bound``.

    A refusal (over the node maximum, an unsafe node id) is False too, so such an automatic
    return stays exactly as it is, with no rerun. Nodes come from the same parse as the rerun.
    """
    rows = _failing_rows(evidence)
    if not rows:
        return False
    found: set[str] = set()
    for row in rows:
        if validation_base_triage._row_outcome(row)[0] != validation_base_triage.BASE_FAILED:
            return False
        ids = validation_base_triage.failed_node_ids(row)
        if not ids:
            return False
        found |= ids
    nodes = sorted(found)
    return not _node_refusal(nodes) and wall_clock_bound_verdict(nodes, read_source)


def candidate_test_source(evidence: Mapping[str, Any]) -> Callable[[str], str | None]:
    """Reader of a failing test file as the candidate has it.

    A file the candidate changed is read from its own worktree; any other from the canonical
    repo, because the worker worktree is sparse. Returns None when the file cannot be read,
    is over ``_MARKER_SOURCE_MAX`` bytes, or is not a repo-relative ``.py`` path.
    """
    workspace = evidence.get("workspace")
    workspace = workspace if isinstance(workspace, Mapping) else {}
    changed = evidence.get("changed_path_hashes")
    changed_paths = set(changed) if isinstance(changed, Mapping) else set()

    def read(rel: str) -> str | None:
        root = workspace.get("path") if rel in changed_paths else workspace.get("repo")
        if not root or not rel.endswith(".py") or ".." in rel.split("/"):
            return None
        try:
            path = Path(str(root)) / rel
            if path.stat().st_size > _MARKER_SOURCE_MAX:
                return None
            return path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None

    return read
