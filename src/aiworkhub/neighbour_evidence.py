"""Neighbour-run evidence: failed nodes, refusals and red-record views (NF-2026-02756).

Phase 2.1 of the ``accept_neighbour_tests`` split: the code that reads a neighbour
run's rows (the failed node ids, each node's first error line, the environment
suspects), builds the bounded ``neighbour_tests_failed:`` refusal and turns a red
finalization record into its named view and routed error. Behaviour is unchanged:
every body below was moved verbatim from :mod:`aiworkhub.accept_neighbour_tests`.

:mod:`aiworkhub.accept_neighbour_tests` stays the public facade and re-exports
every name defined here, so no caller changes.

Name-resolution rule (shared with :mod:`aiworkhub.neighbour_runner`): the facade
is the one patch surface. A moved body binds every neighbour-lane name it reads
-- a function, class or constant of the facade or of either split module, its
own module included -- with one function-local ``from .accept_neighbour_tests
import ...`` executed at call time, so ``monkeypatch.setattr(accept_neighbour_tests,
name, ...)`` keeps intercepting the call and no test is repointed. Names owned
elsewhere (the standard library, ``worker_workspace``) are imported from their
owner at module load: the same module objects the facade holds, so a patch such
as ``_workspace.ValidationEnvironmentBlocked`` still applies. Neither split
module imports the facade at module load, so there is no import cycle. The one
exception is a value a signature default binds at definition time
(``MAX_REPORTED_FAILURES``): this module owns it and the facade imports it,
which is all that default ever bound.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from . import worker_workspace as _workspace
from .worker_workspace import ValidationRunError, WorkspaceError

# How many failed node ids a refusal or a red record reports. Owned here because
# :func:`_failed_tests` binds it as a signature default; the facade re-exports it.
MAX_REPORTED_FAILURES = 20


def _digest_entries(row: Mapping[str, Any]) -> tuple[list[tuple[str, str]], int]:
    """``(test, short-summary line)`` pairs and the omitted count of a row's digest.

    The line mirrors the pytest short-summary format the tail regex captures:
    ``FAILED|ERROR <node>[ - <message>]``, from the digest item's own kind/message.
    """
    digest = row.get("pytest_failure_digest")
    if not isinstance(digest, Mapping):
        return [], 0
    failures = digest.get("failures")
    if not isinstance(failures, (list, tuple)):
        return [], 0
    omitted = digest.get("omitted")
    omitted_count = omitted if isinstance(omitted, int) and omitted > 0 else 0
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in failures:
        if not isinstance(item, Mapping):
            continue
        name = item.get("test")
        if not isinstance(name, str) or not name.strip() or name in seen:
            continue
        seen.add(name)
        kind = "ERROR" if str(item.get("kind") or "").lower() == "error" else "FAILED"
        message = item.get("message")
        line = f"{kind} {name}"
        if isinstance(message, str) and message.strip():
            line = f"{line} - {message.strip()}"
        entries.append((name, line))
    # NF-2026-01037: a digest over its message cap also lists the bare node ids,
    # so a red set up to MAX_RERUN_NODES can be matched against the totals.
    nodeids = digest.get("nodeids")
    for name in nodeids if isinstance(nodeids, (list, tuple)) else ():
        if isinstance(name, str) and name.strip() and name not in seen:
            seen.add(name)
            entries.append((name, f"FAILED {name}"))
            omitted_count = max(0, omitted_count - 1)
    return entries, omitted_count


def _failed_tests(
    rows: Iterable[Mapping[str, Any]], limit: int = MAX_REPORTED_FAILURES
) -> tuple[list[str], str]:
    """Failed test names: the digest first, the tail regex as fallback and top-up.

    The 4 KB output tails can miss the summary lines of a large run, while every
    row carries a digest parsed from the full stdout. A row whose digest names no
    test, or whose digest dropped some (``omitted > 0``), is also scanned with
    ``_PYTEST_FAILURE``; new names are merged deduped. At most ``limit`` names
    are returned.
    """
    from .accept_neighbour_tests import (
        _FIRST_FAILURE_CHARS,
        _PYTEST_FAILURE,
        _digest_entries,
        _strip_ansi,
    )

    failed: list[str] = []
    first_line = ""
    for row in rows:
        entries, omitted = _digest_entries(row)
        for node, line in entries:
            if not first_line:
                first_line = line
            if node not in failed and len(failed) < limit:
                failed.append(node)
        if entries and not omitted:
            continue
        for key in ("stdout_tail", "stderr_tail"):
            raw = row.get(key)
            if not isinstance(raw, str):
                continue
            text = _strip_ansi(raw)
            for match in _PYTEST_FAILURE.finditer(text):
                node = match.group(1)
                if not first_line:
                    first_line = text[match.start() :].split("\n", 1)[0]
                if node not in failed and len(failed) < limit:
                    failed.append(node)
    return failed[:limit], first_line[:_FIRST_FAILURE_CHARS]


def _node_reasons(rows: Iterable[Mapping[str, Any]], nodes: Sequence[str]) -> dict[str, str]:
    """NF-2026-02558: each of ``nodes``' first error line, bounded, in ``nodes`` order.

    Read from the same summary lines :func:`_failed_tests` parses (the digest
    first, the ANSI-stripped tails after); a line with a ``- <message>`` part
    beats a bare ``FAILED <node>`` one. The reason is that message, else the bare
    line, so a node with no recorded message is still named, never invented.
    """
    from .accept_neighbour_tests import (
        _NODE_REASON_CHARS,
        _PYTEST_FAILURE,
        MAX_REPORTED_FAILURES,
        _digest_entries,
        _strip_ansi,
    )

    wanted = [str(node) for node in nodes][:MAX_REPORTED_FAILURES]
    lines: dict[str, str] = {}

    def offer(node: str, line: str) -> None:
        if node in wanted and (node not in lines or (" - " in line and " - " not in lines[node])):
            lines[node] = line

    for row in rows:
        for node, line in _digest_entries(row)[0]:
            offer(node, line)
        for key in ("stdout_tail", "stderr_tail"):
            raw = row.get(key)
            if not isinstance(raw, str):
                continue
            text = _strip_ansi(raw)
            for match in _PYTEST_FAILURE.finditer(text):
                offer(match.group(1), text[match.start() :].split("\n", 1)[0].strip())
    reasons: dict[str, str] = {}
    for node in wanted:
        head, sep, message = lines.get(node, "").partition(" - ")
        reason = (message if sep else head).strip()
        if reason:
            reasons[node] = reason[:_NODE_REASON_CHARS]
    return reasons


def _output_tail(rows: Sequence[Mapping[str, Any]]) -> str:
    """The last ``_OUTPUT_TAIL_CHARS`` of the first red row that names no node id.

    NF-2026-02408: stdout_tail then stderr_tail, ANSI stripped, so a refusal whose
    ``failed`` list is empty still shows what pytest printed.
    """
    from .accept_neighbour_tests import _OUTPUT_TAIL_CHARS, _PYTEST_FAILURE, _strip_ansi

    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        parts = [
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"))
            if isinstance(text, str) and text
        ]
        if parts and not any(_PYTEST_FAILURE.search(part) for part in parts):
            return "\n".join(parts)[-_OUTPUT_TAIL_CHARS:]
    return ""


def _outside_tree(value: str, tree: str | None) -> bool:
    """Whether pytest's reported ``value`` path is absolute and not within ``tree``.

    Lexical and case-folded on both separators; an unknown tree judges nothing.
    """
    from .accept_neighbour_tests import _ABSOLUTE_PATH

    raw = value.strip().strip("'\"")
    if not tree or not _ABSOLUTE_PATH.match(raw):
        return False

    def key(text: str) -> str:
        return text.replace("\\", "/").rstrip("/").casefold()

    path, root = key(raw), key(tree)
    return path != root and not path.startswith(root + "/")


def _environment_cause(text: str, tree: str | None) -> str:
    """The first environment cause ``text`` names, or ``""``."""
    from .accept_neighbour_tests import ENVIRONMENT_MARKERS, _PYTEST_CONFIG_PATH, _outside_tree

    for marker in ENVIRONMENT_MARKERS:
        if marker in text:
            return marker
    for match in _PYTEST_CONFIG_PATH.finditer(text):
        if _outside_tree(match.group(2), tree):
            return f"{match.group(1)}_outside_tree:{match.group(2).strip()}"
    return ""


def _environment_suspects(
    rows: Sequence[Mapping[str, Any]], tree: str | None
) -> tuple[set[str], str, str, str]:
    """``(nodes, cause, output tail, scope)`` of the red rows naming an environment cause.

    NF-2026-01001: a node is suspect when its own summary line names a cause; when
    no node line does, every red node of that row is. ``cause`` and the tail are
    the first such row's; ``("", "")`` means no red row named one. ``scope`` is
    ``"node"`` when node lines named the cause, ``"row"`` when any row fell back
    to all of its red nodes, ``""`` when nothing is suspect.
    """
    from .accept_neighbour_tests import (
        _OUTPUT_TAIL_CHARS,
        _PYTEST_FAILURE,
        _digest_entries,
        _environment_cause,
        _strip_ansi,
    )

    nodes: set[str] = set()
    cause = tail = scope = ""
    for row in rows:
        if row.get("returncode") == 0 and not row.get("timed_out"):
            continue
        texts = [
            _strip_ansi(text)
            for text in (row.get("stdout_tail"), row.get("stderr_tail"))
            if isinstance(text, str) and text
        ]
        lines = list(_digest_entries(row)[0])
        for text in texts:
            lines += [
                (match.group(1), text[match.start() :].split("\n", 1)[0])
                for match in _PYTEST_FAILURE.finditer(text)
            ]
        whole = "\n".join([*texts, *(line for _node, line in lines)])
        row_cause = _environment_cause(whole, tree)
        if not row_cause:
            continue
        named = {node for node, line in lines if _environment_cause(line, tree)}
        if named:
            nodes |= named
            scope = scope or "node"
        else:
            nodes |= {node for node, _line in lines}
            scope = "row"
        if not cause:
            cause, tail = row_cause, whole[-_OUTPUT_TAIL_CHARS:]
    return nodes, cause, tail, scope


def _fit_detail(detail: dict[str, Any]) -> str:
    """``detail`` as JSON within ``NEIGHBOUR_FAILURE_DETAIL_CHARS``, trimming the
    output tail first and then the test list, never the JSON structure."""
    from .accept_neighbour_tests import NEIGHBOUR_FAILURE_DETAIL_CHARS, _NODE_REASON_MIN_CHARS

    text = json.dumps(detail)
    # NF-2026-02488: a neighbour command lists every selected test file and alone can
    # exceed the bound, which used to empty first_failure and output_tail. Shorten it
    # to its head plus a ``...(+N more)`` marker first, then give the test list up
    # before the tail, so the cause (first_failure, output_tail) survives.
    command = detail.get("command")
    command_cap = NEIGHBOUR_FAILURE_DETAIL_CHARS // 8
    shortened = False
    if len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(command, str):
        tokens = command.split()
        if len(command) > command_cap and len(tokens) > 1:
            kept = len(tokens) - 1
            while kept > 1 and len(json.dumps(" ".join(tokens[:kept]))) > command_cap:
                kept -= 1
            detail["command"] = " ".join(tokens[:kept]) + f" ...(+{len(tokens) - kept} more)"
            text = json.dumps(detail)
            shortened = True
    while shortened and len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and detail["tests"]:
        detail["tests"] = detail["tests"][:-1]
        text = json.dumps(detail)
    tail = detail.get("output_tail")
    if len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and tail:
        # JSON escaping makes the cost per char vary: keep the longest suffix that fits.
        low, high = 0, len(tail)
        while low < high:
            mid = (low + high + 1) // 2
            detail["output_tail"] = tail[-mid:]
            if len(json.dumps(detail)) <= NEIGHBOUR_FAILURE_DETAIL_CHARS:
                low = mid
            else:
                high = mid - 1
        if low:
            detail["output_tail"] = tail[-low:]
        else:
            del detail["output_tail"]
        text = json.dumps(detail)
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and detail["tests"]:
        detail["tests"] = detail["tests"][:-1]
        text = json.dumps(detail)
    # Long node ids in ``failed`` or a JSON-escaped (non-ASCII) base_red_refused /
    # first_failure can still overflow: keep the first failure name, halve the texts.
    def _trimmable() -> bool:
        return len(detail["failed"]) > 1 or len(detail.get("environment_suspect_nodes") or ()) > 1

    # NF-2026-02757: the deferred node list shrinks from its end; ``deferred_node_count``
    # keeps every dropped id counted.
    deferred = detail.get("deferred_nodes")
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(deferred, list) and deferred:
        deferred = deferred[:-1]
        detail["deferred_nodes"] = deferred
        text = json.dumps(detail)
    # NF-2026-02558: per-node reasons shrink before any failed node is dropped:
    # halve the texts down to a short head, then drop reasons from the end.
    reasons = detail.get("failure_reasons")
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and isinstance(reasons, dict) and reasons:
        if max(len(value) for value in reasons.values()) > _NODE_REASON_MIN_CHARS:
            reasons = {
                node: value[: max(_NODE_REASON_MIN_CHARS, len(value) // 2)]
                for node, value in reasons.items()
            }
        else:
            reasons = dict(list(reasons.items())[:-1])
        detail["failure_reasons"] = reasons
        text = json.dumps(detail)
    if isinstance(reasons, dict) and not reasons:
        del detail["failure_reasons"]
        text = json.dumps(detail)
    while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and _trimmable():
        if len(detail["failed"]) > 1:
            detail["failed"] = detail["failed"][:-1]
        # NF-2026-01001: the omitted count follows the trimmed list; the suspect list
        # is trimmed on its own, never emptied, so environment_suspect keeps a node.
        if "failed_count" in detail:
            detail["failed_omitted"] = max(0, detail["failed_count"] - len(detail["failed"]))
        if len(detail.get("environment_suspect_nodes") or ()) > 1:
            detail["environment_suspect_nodes"] = detail["environment_suspect_nodes"][:-1]
        text = json.dumps(detail)
    for key in ("base_red_refused", "first_failure"):
        value = detail.get(key)
        while len(text) > NEIGHBOUR_FAILURE_DETAIL_CHARS and value:
            value = value[: len(value) // 2]
            detail[key] = value
            text = json.dumps(detail)
    # Backstop for one node id longer than the bound on its own.
    return text[:NEIGHBOUR_FAILURE_DETAIL_CHARS]


def _refusal(
    tests: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    error: str,
    default_failed: Sequence[str] = (),
    base_red_refused: str = "",
    *,
    tree: str | None = None,
    deferred: Sequence[str] = (),
) -> WorkspaceError:
    """The ``neighbour_tests_failed:`` refusal naming every red node it can.

    NF-2026-01001: ``failed`` holds only real pytest node ids, at most
    ``MAX_REPORTED_FAILURES``; ``failed_count`` is the run's red count and
    ``failed_omitted`` how many of those ``failed`` does not list. A red row whose
    output names an environment cause (``ENVIRONMENT_MARKERS``, or a pytest
    rootdir/configfile outside ``tree``) adds ``environment_suspect`` with the
    cause, its nodes and the output tail -- the refusal still stands.
    """
    from .accept_neighbour_tests import (
        _FIRST_FAILURE_CHARS,
        _REPORTED_NODE,
        MAX_REPORTED_FAILURES,
        MAX_RERUN_NODES,
        NEIGHBOUR_FAILURE_PREFIX,
        _environment_suspects,
        _failed_tests,
        _fit_detail,
        _node_reasons,
        _output_tail,
        _red_totals,
    )

    parsed, first_line = _failed_tests(rows, MAX_RERUN_NODES + 1)
    real = [node for node in parsed if _REPORTED_NODE.fullmatch(node)]
    failed = real[:MAX_REPORTED_FAILURES] or [
        node for node in default_failed if _REPORTED_NODE.fullmatch(node)
    ][:MAX_REPORTED_FAILURES]
    failed_count = max(len(parsed) or len(default_failed), _red_totals(rows) or 0)
    fallback = "neighbour_validation_failed" if rows else "neighbour_validation_returned_no_rows"
    detail: dict[str, Any] = {
        "tests": list(tests),
        "failed": failed,
        "failed_count": failed_count,
        "failed_omitted": max(0, failed_count - len(failed)),
        "first_failure": (first_line or error or fallback)[:_FIRST_FAILURE_CHARS],
    }
    suspects, cause, suspect_tail, scope = _environment_suspects(rows, tree)
    if cause:
        detail["environment_suspect"] = True
        detail["environment_cause"] = cause[:_FIRST_FAILURE_CHARS]
        # Not intersected with the capped ``failed``: a suspect beyond it still shows.
        detail["environment_suspect_nodes"] = sorted(
            node for node in suspects if _REPORTED_NODE.fullmatch(node)
        )[:MAX_REPORTED_FAILURES]
        detail["environment_suspect_scope"] = scope
        detail["output_tail"] = suspect_tail
    elif not real:
        tail = _output_tail(rows)
        if tail:
            detail["output_tail"] = tail
    if base_red_refused:
        # NF-2026-02101: why the still-red nodes were not excused as base_red.
        detail["base_red"] = False
        detail["base_red_refused"] = base_red_refused[:_FIRST_FAILURE_CHARS]
    if deferred:
        # NF-2026-02757: the nodes left to the post-accept sweep, capped like ``failed``;
        # the count keeps the omitted ones visible.
        detail["deferred_nodes"] = list(deferred)[:MAX_REPORTED_FAILURES]
        detail["deferred_node_count"] = len(deferred)
    # NF-2026-02558: each reported node's own first error line.
    reasons = _node_reasons(rows, failed)
    if reasons:
        detail["failure_reasons"] = reasons
    return WorkspaceError(NEIGHBOUR_FAILURE_PREFIX + _fit_detail(detail))


def _failure_kind(cause: BaseException | None, failed_names: Sequence[str]) -> str:
    """Name what a red neighbour run proved (NF-2026-02436).

    Only a run whose refusal (or candidate rows) names failed tests is a test
    verdict; a refusal with no named failure is ``unrunnable``, never a test
    failure, so it is not routed to ``validation_failed`` without evidence.
    """
    from .accept_neighbour_tests import (
        FAILURE_KIND_ENVIRONMENT,
        FAILURE_KIND_TEST,
        FAILURE_KIND_UNRUNNABLE,
    )

    if isinstance(cause, _workspace.ValidationEnvironmentBlocked):
        return FAILURE_KIND_ENVIRONMENT
    if failed_names:
        return FAILURE_KIND_TEST
    return FAILURE_KIND_UNRUNNABLE


def red_neighbour_view(recorded: Any) -> dict[str, Any] | None:
    """NF-2026-02436: the named view of a red neighbour record, else ``None``.

    Only ``passed is False`` is red; a green, absent or malformed record is not.
    A record written before ``failed`` was stored falls back to its refusal text.
    """
    from .accept_neighbour_tests import (
        _FIRST_FAILURE_CHARS,
        MAX_REPORTED_FAILURES,
        _reasons_of,
        _refusal_detail,
    )

    if not isinstance(recorded, Mapping) or recorded.get("passed") is not False:
        return None
    error = str(recorded.get("error") or "")
    detail = _refusal_detail(error)
    names = recorded.get("failed")
    if not isinstance(names, list):
        names = detail.get("failed")
    selected = recorded.get("selected")
    return {
        "selected": [str(test) for test in selected] if isinstance(selected, list) else [],
        "failed": (
            [str(name) for name in names][:MAX_REPORTED_FAILURES]
            if isinstance(names, list) else []
        ),
        "failure_kind": str(recorded.get("failure_kind") or ""),
        "first_failure": str(
            recorded.get("first_failure") or detail.get("first_failure") or error
        )[:_FIRST_FAILURE_CHARS],
        # NF-2026-02558: why each node was charged, and why base_red did not excuse it.
        "failure_reasons": _reasons_of(
            recorded.get("failure_reasons") or detail.get("failure_reasons")
        ),
        "base_red": bool(recorded.get("base_red") or detail.get("base_red")),
        "base_red_refused": str(
            recorded.get("base_red_refused") or detail.get("base_red_refused") or ""
        )[:_FIRST_FAILURE_CHARS],
    }


def finalization_neighbour_refusal(
    recorded: Any, validations: Sequence[Mapping[str, Any]]
) -> WorkspaceError | None:
    """The error a red finalization record finalizes with, ``None`` when it is not red.

    A test verdict is a ``ValidationRunError`` (``validation_failed``, the
    declared-validation failure route), an environment block a
    ``ValidationEnvironmentBlocked`` (as a declared one), and a run with no
    verdict a plain ``WorkspaceError`` (``finalize_failed``). The rows are the
    declared ``validations`` then the neighbour run's own, stamped
    ``finalization_neighbour``, whose digests name the failed tests.
    """
    from .accept_neighbour_tests import (
        FAILURE_KIND_ENVIRONMENT,
        FAILURE_KIND_TEST,
        FINALIZATION_FAILURE_PREFIX,
        FINALIZATION_UNRUNNABLE_PREFIX,
        _view_detail,
        red_neighbour_view,
    )

    view = red_neighbour_view(recorded)
    if view is None:
        return None
    rows = [dict(row) for row in validations] + [
        {**dict(row), "finalization_neighbour": True}
        for row in recorded.get("validation") or ()
        if isinstance(row, Mapping)
    ]
    text = _view_detail(view, failure_kind=view["failure_kind"])
    error: WorkspaceError
    if view["failure_kind"] == FAILURE_KIND_TEST:
        error = ValidationRunError(
            "validation_failed:" + FINALIZATION_FAILURE_PREFIX + text, rows
        )
    elif view["failure_kind"] == FAILURE_KIND_ENVIRONMENT:
        error = _workspace.ValidationEnvironmentBlocked(
            "validation_environment_blocked:" + FINALIZATION_FAILURE_PREFIX + text, rows,
            restriction=str(recorded.get("restriction") or "") or "finalization_neighbour_tests",
        )
    else:
        # NF-2026-01025: no verdict still names its cause -- the named refusal reason,
        # the exit code, the exact neighbour command and the tail of what it printed.
        cause = {
            key: recorded.get(key)
            for key in ("cause", "exit_code", "command", "output_tail")
            if recorded.get(key) not in (None, "")
        }
        error = WorkspaceError(
            FINALIZATION_UNRUNNABLE_PREFIX
            + _view_detail(view, failure_kind=view["failure_kind"], **cause)
        )
        # NF-2026-02488: the finalizer persists ``getattr(exc, "results", None)`` as the
        # attempt's validation rows; carry them so the cause is not lost with the error text.
        error.results = rows  # type: ignore[attr-defined]
    # NF-2026-02471: the error text is cut at ~500 chars by the store; the full record
    # (cause, exit_code, full command, output_tail, rows, selected tests) rides on the
    # refusal so the finalizer persists it uncut into the attempt artifact.
    error.neighbour_record = dict(recorded)  # type: ignore[attr-defined]
    return error
