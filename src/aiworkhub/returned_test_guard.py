"""Returned-test guard (NF-2026-03200).

A card returned because an existing test failed can come back with that test's
assertion weakened: the suite is then green and the clean-candidate lane would
accept it with nobody reading the change (commit 384d7bbc, repaired by
d9c2818b). This module answers one question: which tests that RETURNED the card
had assertion lines changed or removed by the candidate?

* :func:`changed_returned_tests` is pure over the card, the recorded returns and
  the base/candidate texts. Only test files that existed at the base are
  compared (a file the card created is free); only the tests the returns named
  (a file-level id means every test of the file); the comparison is by AST: the
  ordered, normalized assertions of each test, a removed/renamed test, and a
  newly added skip/xfail. A pure addition is not a change. Unreadable or
  unparsable input is ``unavailable``, never clean.
* :func:`returned_test_section` gathers those inputs for the lane. A card that
  was never returned (no rework marker on it) does no database, git or file
  read at all.
"""

from __future__ import annotations

import ast
import collections
import difflib
import json
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, NamedTuple, Sequence, Union

SCHEMA_ID = "aiworkhub.returned_test_guard.v1"
# The review-packet key, and the auto-accept lane's packet key.
PACKET_KEY = "returned_test_guard"
STATE_CLEAR = "clear"
STATE_CHANGED = "changed"
STATE_UNAVAILABLE = "unavailable"
# Card fields core.reject_review writes when it returns a card to pending.
RETURNED_MARKERS = ("review_feedback", "rejection_disposition", "rework_predecessor")
CHANGE_REMOVED = "assertion_removed"
CHANGE_CHANGED = "assertion_changed"
CHANGE_TEST_REMOVED = "test_removed"
CHANGE_SKIP_ADDED = "skip_added"
MAX_FINDINGS = 10
MAX_NOTES = 10
MAX_LINE_CHARS = 200
MAX_TEST_FILES = 16
MAX_FILE_BYTES = 1_000_000
MAX_RETURN_EVENTS = 64  # newest terminal events read per card

TextSource = Union[Mapping[str, Any], Callable[[str], Any]]

_RAISES = frozenset({"raises", "warns", "deprecated_call"})
_SKIP_MARKS = frozenset({"skip", "skipif", "xfail", "skipunless", "expectedfailure"})
_SKIP_CALLS = frozenset({"skip", "xfail", "skiptest", "importorskip"})


class _Test(NamedTuple):
    node: Any
    owner: Any  # the enclosing ClassDef, or None


def unavailable_section(reason: str) -> dict[str, Any]:
    """The section for an input that could not be read or parsed (never clean)."""
    return _section([], [reason[:MAX_LINE_CHARS]], 0)


def _section(findings: list[dict[str, Any]], notes: list[str], tests: int) -> dict[str, Any]:
    state = STATE_CHANGED if findings else (STATE_UNAVAILABLE if notes else STATE_CLEAR)
    return {
        "schema_id": SCHEMA_ID,
        "state": state,
        "finding_count": len(findings),
        "findings": findings[:MAX_FINDINGS],
        "reason": notes[0] if notes else "",
        "notes": notes[:MAX_NOTES],
        "returned_test_count": tests,
    }


def _clip(text: str) -> str:
    return text if len(text) <= MAX_LINE_CHARS else text[: MAX_LINE_CHARS - 3] + "..."


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


# --- the tests that returned the card ---------------------------------------


def _records(card: Mapping[str, Any], returns: Sequence[Any]) -> list[Mapping[str, Any]]:
    held = card.get("terminal_failure")
    held = held if isinstance(held, list) else [held]
    return [rec for rec in (*held, *returns) if isinstance(rec, Mapping)]


def _failed_ids(card: Mapping[str, Any], returns: Sequence[Any]) -> list[str]:
    """Failed test ids named by the recorded returns, in first-seen order."""
    # The one extractor of failed pytest ids; not re-implemented here.
    from .validation_failed_packet import _row_nodeids

    found: list[str] = []
    for record in _records(card, returns):
        evidence = _mapping(record.get("evidence")) or record
        rows = evidence.get("validation")
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, Mapping):
                found.extend(_row_nodeids(
                    dict(row), str(row.get("stdout_tail") or ""), str(row.get("stderr_tail") or ""),
                ))
        gate = _mapping(_mapping(evidence.get("quality_gate")).get("full_validation_snapshot"))
        failed = _mapping(gate.get("neighbour_tests")).get("failed")
        if isinstance(failed, list):
            found.extend(item for item in failed if isinstance(item, str))
    return list(dict.fromkeys(item.strip() for item in found if item.strip()))


def _split_id(nodeid: str) -> tuple[str, list[str]]:
    """``(path, ["Class", "test"])`` of a pytest node id; a ``[param]`` suffix is dropped."""
    raw = nodeid.replace("\\", "/")
    cut = raw.find("[")
    raw = raw if cut < 0 else raw[:cut]
    path, *parts = raw.split("::")
    return path.strip(), [part.strip() for part in parts if part.strip()]


def _safe_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return not (pure.is_absolute() or ".." in pure.parts or ":" in pure.parts[0])


# --- the AST comparison ------------------------------------------------------


def _callee(func: Any) -> str:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else ""


def _assertish(name: str) -> bool:
    bare = name.lstrip("_")
    return bare.startswith("assert") or bare in _RAISES or bare == "fail"


class _Rows(ast.NodeVisitor):
    """Source-ordered assertion rows and skip rows of one test body."""

    def __init__(self) -> None:
        self.assertions: list[tuple[int, str]] = []
        self.skips: list[tuple[int, str]] = []

    def visit_Assert(self, node: ast.Assert) -> None:  # noqa: N802 -- ast visitor name
        self.assertions.append((node.lineno, "assert " + ast.unparse(node.test)))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802 -- ast visitor name
        name = _callee(node.func)
        if _assertish(name):
            self.assertions.append((node.lineno, ast.unparse(node)))
        elif name.lower() in _SKIP_CALLS:
            self.skips.append((node.lineno, ast.unparse(node)))
        self.generic_visit(node)


def _param_rows(call: ast.Call) -> list[tuple[int, str]]:
    """One row per literal parametrize value, so adding a case is not a change."""
    if len(call.args) >= 2:
        names, values = ast.unparse(call.args[0]), call.args[1]
        if isinstance(values, (ast.List, ast.Tuple)):
            return [(elt.lineno, f"param[{names}] {ast.unparse(elt)}") for elt in values.elts]
        return [(call.lineno, f"param[{names}] {ast.unparse(values)}")]
    return [(call.lineno, "param " + ast.unparse(call))]


def _decorator_rows(dec: Any, rows: _Rows) -> None:
    target = dec.func if isinstance(dec, ast.Call) else dec
    name = _callee(target).lower()
    if name == "parametrize" and isinstance(dec, ast.Call):
        rows.assertions.extend(_param_rows(dec))
    elif name in _SKIP_MARKS:
        rows.skips.append((dec.lineno, "@" + ast.unparse(dec)))


def _module_marks(tree: ast.Module) -> _Rows:
    rows = _Rows()
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            value = node.value
            for mark in value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]:
                _decorator_rows(mark, rows)
    return rows


def _index(tree: ast.Module) -> dict[str, _Test]:
    functions = (ast.FunctionDef, ast.AsyncFunctionDef)
    tests: dict[str, _Test] = {}
    for node in tree.body:
        if isinstance(node, functions):
            tests[node.name] = _Test(node, None)
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, functions):
                    tests[f"{node.name}.{sub.name}"] = _Test(sub, node)
    return tests


def _facts(test: _Test, module: _Rows) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    rows = _Rows()
    for dec in [*test.node.decorator_list, *(test.owner.decorator_list if test.owner else [])]:
        _decorator_rows(dec, rows)
    for stmt in test.node.body:
        rows.visit(stmt)
    return rows.assertions, [*rows.skips, *module.skips]


def _collectable(qualname: str) -> bool:
    return qualname.rsplit(".", 1)[-1].startswith("test")


def _select(index: Mapping[str, Any], parts: list[str]) -> set[str]:
    """The base tests one id names; a test the base lacks was created by the card."""
    if not parts:
        return {name for name in index if _collectable(name)}
    if len(parts) == 1:
        if parts[0] in index:
            return {parts[0]}
        return {name for name in index if name.startswith(parts[0] + ".") and _collectable(name)}
    name = f"{parts[0]}.{parts[1]}"
    return {name} if name in index else set()


def _line(row: tuple[int, str] | None) -> str:
    return "" if row is None else _clip(f"L{row[0]}: {row[1]}")


def _missing(
    base_rows: list[tuple[int, str]], cand_rows: list[tuple[int, str]]
) -> list[tuple[tuple[int, str], tuple[int, str] | None]]:
    """Base assertions the candidate lacks (multiset difference), each with its replacement."""
    remaining = collections.Counter(text for _, text in cand_rows)
    lost: list[int] = []
    for position, (_, text) in enumerate(base_rows):
        if remaining[text] > 0:
            remaining[text] -= 1
        else:
            lost.append(position)
    if not lost:
        return []
    paired: dict[int, tuple[int, str]] = {}
    matcher = difflib.SequenceMatcher(
        None, [t for _, t in base_rows], [t for _, t in cand_rows], autojunk=False
    )
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "replace":
            paired.update({i1 + k: cand_rows[j1 + k] for k in range(min(i2 - i1, j2 - j1))})
    return [(base_rows[position], paired.get(position)) for position in lost]


def _compare_test(
    test_id: str, base: _Test, cand: _Test | None, base_module: _Rows, cand_module: _Rows
) -> list[dict[str, Any]]:
    def finding(change: str, base_line: str, candidate_line: str) -> dict[str, Any]:
        return {"test_id": test_id, "change": change,
                "base_line": base_line, "candidate_line": candidate_line}

    if cand is None:
        return [finding(CHANGE_TEST_REMOVED, _line((base.node.lineno, "def " + base.node.name)), "")]
    base_asserts, base_skips = _facts(base, base_module)
    cand_asserts, cand_skips = _facts(cand, cand_module)
    found = [
        finding(CHANGE_CHANGED if after else CHANGE_REMOVED, _line(before), _line(after))
        for before, after in _missing(base_asserts, cand_asserts)
    ]
    known = {text for _, text in base_skips}
    found.extend(
        finding(CHANGE_SKIP_ADDED, "", _line(row)) for row in cand_skips if row[1] not in known
    )
    return found


# --- the public check --------------------------------------------------------


def _read(source: TextSource, path: str) -> str | None:
    """The text of ``path``; ``None`` when the file does not exist; raises when unreadable."""
    text = source(path) if callable(source) else source.get(path)
    if text is None:
        return None
    if not isinstance(text, str) or len(text) > MAX_FILE_BYTES:
        raise ValueError("not_text_or_too_large")
    return text


def _parse(text: str) -> ast.Module:
    return ast.parse(text)


def changed_returned_tests(
    card: Mapping[str, Any],
    base_texts: TextSource,
    candidate_texts: TextSource,
    *,
    returns: Sequence[Any] = (),
) -> dict[str, Any]:
    """The returned tests whose assertions the candidate changed or removed.

    ``returns`` are the card's recorded terminal outcomes that were rejected;
    the failed test ids come from their validation rows (and from the card's
    own ``terminal_failure``). ``base_texts`` and ``candidate_texts`` map a
    repo-relative path to its text (a mapping, or a reader returning ``None``
    for an absent file and raising for an unreadable one). Only files read are
    the test files the returns named, at most :data:`MAX_TEST_FILES`.
    """
    by_path: dict[str, list[list[str]]] = {}
    notes: list[str] = []
    for nodeid in _failed_ids(card, returns):
        path, parts = _split_id(nodeid)
        if not path.endswith(".py"):
            continue  # not a test file id (a bare error line)
        if not _safe_test_path(path):
            notes.append(f"unsafe_test_path:{path}")
            continue
        by_path.setdefault(path, []).append(parts)
    if not by_path and not notes:
        return _section([], [], 0)
    if len(by_path) > MAX_TEST_FILES:
        notes.append(f"too_many_test_files:{len(by_path)}>{MAX_TEST_FILES}")
        by_path = dict(sorted(by_path.items())[:MAX_TEST_FILES])
    findings: list[dict[str, Any]] = []
    checked = 0
    for path, selectors in sorted(by_path.items()):
        try:
            base = _read(base_texts, path)
        except Exception as exc:  # noqa: BLE001 -- unreadable is named, never clean
            notes.append(f"base_unreadable:{path}:{type(exc).__name__}")
            continue
        if not base:
            continue  # absent at the base: the card created it, so it is free
        try:
            cand = _read(candidate_texts, path)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"candidate_unreadable:{path}:{type(exc).__name__}")
            continue
        if cand == base:
            checked += len(selectors)
            continue
        try:
            base_tree = _parse(base)
        except (SyntaxError, ValueError):
            notes.append(f"base_unparsable:{path}")
            continue
        try:
            cand_tree = _parse(cand) if cand else None
        except (SyntaxError, ValueError):
            notes.append(f"candidate_unparsable:{path}")
            continue
        base_index = _index(base_tree)
        cand_index = _index(cand_tree) if cand_tree else {}
        base_module = _module_marks(base_tree)
        cand_module = _module_marks(cand_tree) if cand_tree else _Rows()
        names: set[str] = set()
        for parts in selectors:
            names |= _select(base_index, parts)
        for name in sorted(names):
            checked += 1
            test_id = f"{path}::{name.replace('.', '::')}"
            findings.extend(
                _compare_test(test_id, base_index[name], cand_index.get(name),
                              base_module, cand_module)
            )
    return _section(findings, notes, checked)


# --- gathering the inputs for the lane ---------------------------------------


def _returned_outcomes(repo: Path, task_id: str, under_review: str = "") -> list[dict[str, Any]]:
    """Terminal outcomes that returned the card; raises when unreadable or none.

    ``launch_replay_guard``'s readers fail open (an unreadable store is ``[]``),
    which here would read as "nothing returned this card", so this one raises.

    With ``under_review`` (the request id the card's current terminal evidence
    names) every recorded terminal outcome of another request returned the card:
    a ``retry_terminal`` or blocked-rework continuation leaves no reject event
    (NF-2026-03402). Without it only the rejected requests count.
    """
    from . import launch_replay_guard, sqlite_readonly, task_store, validation_auto_rework

    rejected: set[str] = set()
    if not under_review:
        rejected = {
            str(payload.get("request_id") or "")
            for payload in validation_auto_rework._reject_history(repo, task_id)
        } - {""}
        if not rejected:
            raise ValueError("reject_history_empty_for_a_returned_card")
    events = launch_replay_guard._TERMINAL_OUTCOME_EVENTS
    conn = sqlite_readonly.connect_readonly(task_store.canonical_db_path(repo))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? "
            f"AND event IN ({','.join('?' for _ in events)}) ORDER BY event_id DESC LIMIT ?",
            (task_id, *events, MAX_RETURN_EVENTS),
        ).fetchall()
    finally:
        conn.close()
    outcomes: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(str(row[0] or "{}"))
        if not isinstance(payload, dict):
            raise ValueError("terminal_event_unparsable")
        request_id = str(payload.get("request_id") or "")
        if (request_id != under_review) if under_review else (request_id in rejected):
            outcomes.append(payload)
    if under_review and not outcomes:
        raise ValueError("no_earlier_outcome_for_a_returned_card")
    return outcomes


def _under_review(card: Mapping[str, Any]) -> str:
    """The request id the card's latest ``terminal_review`` names; ``""`` when unreadable."""
    from . import launch_replay_guard

    terminal = launch_replay_guard._latest_recorded(card.get("terminal_review"))
    return str(_mapping(terminal).get("request_id") or "").strip()


def _without_request(card: Mapping[str, Any], request_id: str) -> Mapping[str, Any]:
    """``card`` minus the ``terminal_failure`` rows of the request under review (not a return)."""
    held = card.get("terminal_failure")
    if not request_id or held is None:
        return card
    items = held if isinstance(held, list) else [held]
    kept = [
        item for item in items
        if not (isinstance(item, Mapping) and str(item.get("request_id") or "").strip() == request_id)
    ]
    return {**card, "terminal_failure": kept}


class _Readers:
    """Lazy base/candidate readers: the workspace and git are touched on first use only."""

    def __init__(self, repo: Path, card: Mapping[str, Any]) -> None:
        self._repo = repo
        self._card = card
        self._context: tuple[str, Path] | None = None

    def _load(self) -> tuple[str, Path]:
        if self._context is None:
            from . import launch_replay_guard
            from .promotion_merge import _OID_RE
            from .worker_workspace import WorkerWorkspace

            terminal = launch_replay_guard._latest_recorded(self._card.get("terminal_review"))
            evidence = _mapping(_mapping(terminal).get("evidence"))
            workspace = WorkerWorkspace.from_metadata(evidence.get("workspace"))  # type: ignore[arg-type]
            base = str(workspace.base_oid or "")
            if _OID_RE.fullmatch(base) is None:
                raise ValueError("base_oid_unrecorded")
            self._context = (base, Path(workspace.path))
        return self._context

    def base(self, rel: str) -> str | None:
        from . import recent_accept_clobber

        base, _ = self._load()
        blob = recent_accept_clobber._base_blob(self._repo, base, rel)
        if blob is None:
            raise OSError("base_blob_unreadable")
        return blob.decode("utf-8") if blob else None

    def candidate(self, rel: str) -> str | None:
        from . import recent_accept_clobber

        _, root = self._load()
        path = recent_accept_clobber._contained(root, rel)
        if path is None:
            raise OSError("candidate_outside_worktree")
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            raise OSError("candidate_not_a_readable_file")
        return path.read_text(encoding="utf-8")


def returned_test_section(repo: str | Path, card: Mapping[str, Any]) -> dict[str, Any] | None:
    """The guard section for ``card``; ``None`` when it was never returned (no I/O).

    Never raises: an unreadable history or workspace is an ``unavailable``
    section, which the lane treats as a refusal.
    """
    if not any(card.get(key) for key in RETURNED_MARKERS):
        return None
    try:
        under_review = _under_review(card)
        returns = _returned_outcomes(Path(repo), str(card.get("task_id") or ""), under_review)
    except Exception as exc:  # noqa: BLE001 -- unknown history refuses
        return unavailable_section(f"history_unreadable:{type(exc).__name__}:{str(exc)[:80]}")
    readers = _Readers(Path(repo), card)
    try:
        return changed_returned_tests(
            _without_request(card, under_review), readers.base, readers.candidate, returns=returns
        )
    except Exception as exc:  # noqa: BLE001 -- unknown input refuses
        return unavailable_section(f"internal_error:{type(exc).__name__}:{str(exc)[:80]}")
