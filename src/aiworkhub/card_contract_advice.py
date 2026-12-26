"""Advisory Source Graph and size-ratchet hints for one task-card plan.

``contract_advice`` reports what a manager cannot see from a card alone and
never rewrites ``allowed_writes`` or ``validation``: the tests Source Graph
``testmap`` relates to the card's production paths that no validation command
names (and which of those the card cannot write), and the ``src/aiworkhub``
files close to the module-size ratchet ceiling.

Every part fails closed. When its evidence is missing, stale or raises, the
part reports ``status: "unavailable"`` plus a short named ``reason`` and no
result lists, so an unavailable check never reads as an all-clear. Nothing
here raises. Keys that only matter when non-empty (``unavailable_paths``,
``not_expanded``, ``truncated_paths``, ``unreadable_paths``, ``omitted_*``)
are left out when empty to keep the preview receipt small.

The one exception is opt-in: :func:`preview_convert_applying_advice` merges the
testmap suggestions scoring at least ``APPLY_ADVICE_SCORE_FLOOR`` into a
previewed plan when that plan sets ``apply_contract_advice`` (NF-2026-01791).
"""

from __future__ import annotations

import ast
import fnmatch
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from . import source_graph
from .quality_evidence import VALIDATION_ROLE_GENERIC, VALIDATION_ROLE_REGRESSION
from .sdlc_attribution import is_test_path
from .task_templates import split_command_argv

# testmap scores 4 per resolved call edge from a test into the file and 2 for a
# path-stem match alone, so 4 keeps call-edge evidence and drops stem-only noise.
RELATED_TEST_SCORE_FLOOR = 4
RATCHET_HEADROOM_WARN_LINES = 30
RATCHET_TEST_PATH = "tests/test_module_size_ratchet.py"
RATCHET_CEILING_NAME = "MAX_AIWORKHUB_MODULE_LINES"
AIWORKHUB_PACKAGE_PREFIX = "src/aiworkhub/"
# NF-2026-02683: a typical card adds 50-300 lines, so a module with 400 lines of
# headroom or less may not take the change; such a card is granted one new module
# at creation instead of learning it from a module_size_ratchet_exceeded reject.
MODULE_DESTINATION_GRANT_HEADROOM_LINES = 400
# The card field (and create receipt key) that carries the applied grants.
MODULE_DESTINATION_GRANTS_KEY = "module_destination_grants"
MAX_DESTINATION_NAME_PROBES = 64
# Modules with a limit of their own below the global ceiling: {path: (test path, constant name)}.
MODULE_OWN_LIMITS: dict[str, tuple[str, str]] = {
    "src/aiworkhub/process_launcher.py": (
        "tests/test_process_launcher_extraction_seams_nf01729.py",
        "PROCESS_LAUNCHER_MAX_LINES",
    ),
    "src/aiworkhub/worker_workspace.py": (
        "tests/test_worker_workspace_extraction_seams_nf02649.py",
        "WORKER_WORKSPACE_MAX_LINES",
    ),
    "src/aiworkhub/core.py": (
        "tests/test_core_extraction_seams_nf02650.py",
        "CORE_MAX_LINES",
    ),
    "src/aiworkhub/source_graph.py": (
        "tests/test_source_graph_extraction_seams_nf02651.py",
        "SOURCE_GRAPH_MAX_LINES",
    ),
    "src/aiworkhub/core_needfix.py": (
        "tests/test_core_needfix_extraction_seams.py",
        "CORE_NEEDFIX_MAX_LINES",
    ),
}
TESTMAP_BUDGET = 40
MAX_VALIDATION_PATHS = 64
_PARTS = ("testmap", "ratchet", "validation_paths")
MAX_PRODUCTION_PATHS = 16
MAX_SUGGESTED_TESTS = 10
APPLY_CONTRACT_ADVICE_KEY = "apply_contract_advice"
APPLY_CONTRACT_ADVICE_NONE = "none"
APPLY_CONTRACT_ADVICE_MODES = ("allowed_writes", "allowed_writes+validation", "none")
# Merging writes a card without a manager reading it, so an explicit mode applies only
# far stronger evidence than RELATED_TEST_SCORE_FLOOR.
APPLY_ADVICE_SCORE_FLOOR = 100
# NF-2026-03216: the default (no key) drafts from this floor; measured on 44 widened
# cards, 100 named 19 of 71 hand-added tests and 32 named 29.
DEFAULT_DRAFT_SCORE_FLOOR = 32
_DEFAULT_MODE = "default"
APPLIED_VALIDATION_PREFIX = "python -m pytest -q -p no:cacheprovider"

_FRESHNESS_REASONS = {
    "stale": "index_stale",
    "missing": "file_not_on_disk",
    "unknown": "not_indexed",
}


def declared_allowed_writes(card: Mapping[str, Any]) -> Any:
    """The card's ``allowed_writes`` without the destinations create granted (NF-2026-02683).

    A grant is recorded only for a path create itself appended, so removing every
    recorded ``granted_path`` restores exactly the declared scope an identical
    retry compares against.
    """
    writes = card.get("allowed_writes") or []
    grants = card.get(MODULE_DESTINATION_GRANTS_KEY)
    if not isinstance(writes, list) or not isinstance(grants, list):
        return writes
    granted = _granted_paths(grants)
    return [path for path in writes if path not in granted]


def _granted_paths(grants: Any) -> set[str]:
    """Every recorded ``granted_path``; a malformed row is skipped, never raised on."""
    return {
        grant["granted_path"] for grant in _items(grants)
        if isinstance(grant, Mapping) and isinstance(grant.get("granted_path"), str)
    }


def contract_advice(repo_root: Path | str, task_plan: Mapping[str, Any]) -> dict[str, Any]:
    """Advisory report for one plan; each part is ok, partial, unavailable or not_applicable.

    ``findings`` (NF-2026-02520) flattens the parts into sorted, deduplicated
    ``{code, path, detail}`` rows; ``unavailable_parts`` (present only when
    non-empty) names the parts whose rows could not be computed, so an empty
    ``findings`` next to it is not an all-clear. A non-mapping plan keeps the
    original all-unavailable shape and carries no ``findings``.
    """
    if not isinstance(task_plan, Mapping):
        return {
            "advisory": True,
            "testmap": _unavailable("task_plan_not_a_mapping"),
            "ratchet": _unavailable("task_plan_not_a_mapping"),
        }
    allowed = [
        path for path in map(_normalize_path, _items(task_plan.get("allowed_writes"))) if path
    ]
    commands = [item for item in _items(task_plan.get("validation")) if isinstance(item, str)]
    granted = task_plan.get(MODULE_DESTINATION_GRANTS_KEY)
    # A granted destination is a module nobody has written yet: no test can relate to it.
    new_paths = _granted_paths(granted)
    advice: dict[str, Any] = {
        "advisory": True,
        "testmap": _guarded(
            "testmap", _testmap_part, repo_root,
            [path for path in allowed if path not in new_paths], commands,
        ),
        "ratchet": _guarded("ratchet", _ratchet_part, repo_root, allowed, granted),
        "validation_paths": _guarded(
            "validation_paths", _validation_paths_part, repo_root, allowed, commands
        ),
    }
    unavailable = [
        name for name in _PARTS if advice[name].get("status") == "unavailable"
    ]
    try:
        advice["findings"] = _parts_findings(advice)
    except Exception as exc:  # advisory: a malformed part result must not raise
        advice["findings"] = []
        advice["findings_reason"] = f"findings_failed:{type(exc).__name__}"
        unavailable.append("findings")
    if unavailable:
        advice["unavailable_parts"] = unavailable
    return advice


def _unavailable(reason: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason}


def _not_applicable(reason: str, unexpanded: Sequence[str]) -> dict[str, Any]:
    part: dict[str, Any] = {"status": "not_applicable", "reason": reason}
    if unexpanded:
        part["not_expanded"] = list(unexpanded)
    return part


def _guarded(part: str, build: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    try:
        return build(*args)
    except Exception as exc:  # advisory: a failing part reports itself and never raises
        return _unavailable(f"{part}_failed:{type(exc).__name__}")


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, source_graph.SourceGraphError):
        code = str(exc).split(":", 1)[0].strip()
        return (code or type(exc).__name__)[:64]
    return f"source_graph_unavailable:{type(exc).__name__}"


def _items(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _normalize_path(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return "" if ".." in text.split("/") else text


def _has_glob(text: str) -> bool:
    return any(char in text for char in "*?[")


def _covers(entries: Iterable[str], path: str) -> bool:
    """True when ``path`` equals, sits under, or glob-matches one of ``entries``."""
    for entry in entries:
        if path == entry or path.startswith(entry.rstrip("/") + "/"):
            return True
        if _has_glob(entry) and fnmatch.fnmatchcase(path, entry):
            return True
    return False


def _scoped_paths(allowed: Iterable[str], prefix: str) -> tuple[list[str], list[str]]:
    """Plain ``.py`` files under ``prefix``, plus the glob/dir entries that cannot be expanded."""
    files: set[str] = set()
    unexpanded: set[str] = set()
    for entry in allowed:
        if not entry.startswith(prefix):
            continue
        if _has_glob(entry) or entry.endswith("/"):
            unexpanded.add(entry)
        elif entry.endswith(".py"):
            files.add(entry)
    return sorted(files), sorted(unexpanded)


def _command_tokens(commands: Iterable[str]) -> Iterable[tuple[str, int, str]]:
    """``(command, position, token)`` as the runner splits it, quotes and ``::`` suffix removed."""
    for command in commands:
        for position, token in enumerate(split_command_argv(command)):
            yield command, position, token.strip("\"'").split("::", 1)[0].replace("\\", "/")


def _command_names(commands: Iterable[str]) -> list[str]:
    """Paths the validation commands name, tokenised exactly as the runner splits them."""
    names: list[str] = []
    for _command, _position, token in _command_tokens(commands):
        name = _normalize_path(token)
        if name:
            names.append(name)
    return names


def _command_path_tokens(commands: Iterable[str]) -> list[tuple[str, str]]:
    """``(command, path)`` for tokens that look like files: a ``/`` or a ``.py`` suffix.

    Options (``-q``) and the interpreter/tool word in first position are not paths;
    an option's separate value (``--junitxml out/r.xml``) is not told apart and
    may be reported, which is why the finding stays advisory.
    """
    tokens: list[tuple[str, str]] = []
    for command, position, token in _command_tokens(commands):
        if not token or token.startswith("-"):
            continue
        if position == 0 and not token.endswith((".py", ".sh", ".ps1")):
            continue
        if "/" in token or token.endswith(".py"):
            tokens.append((command, token))
    return tokens


def _freshness_states(root: Path, paths: Sequence[str]) -> dict[str, str]:
    # Source Graph exposes no public per-file freshness API; this is its own check.
    with closing(source_graph.connect(source_graph.resolve_db_path(root), read_only=True)) as conn:
        return {
            path: str(source_graph._file_freshness_state(conn, root, path)["state"])
            for path in paths
        }


def _related_rows(payload: Any) -> tuple[list[tuple[str, Any]] | None, str]:
    """Related-test rows of a recognised testmap payload, else ``(None, reason)``."""
    if not isinstance(payload, Mapping):
        return None, "testmap_payload_unrecognized"
    if payload.get("scope") == "target_scope_empty":
        return None, "target_scope_empty"
    rows = payload.get("related_tests")
    if not isinstance(rows, list):
        return None, "testmap_payload_unrecognized"
    parsed: list[tuple[str, Any]] = []
    for row in rows:
        path = _normalize_path(row.get("file_path")) if isinstance(row, Mapping) else ""
        score = row.get("score") if isinstance(row, Mapping) else None
        if not path or isinstance(score, bool) or not isinstance(score, (int, float)):
            return None, "testmap_payload_unrecognized"
        parsed.append((path, score))
    return parsed, ""


def _related_tests(
    root: Path,
    consulted: Sequence[str],
    freshness: Mapping[str, str],
    named: Sequence[str],
) -> tuple[dict[str, tuple[Any, str]], list[dict[str, str]], list[str], int]:
    """One testmap pass: the best ``(score, production_path)`` per related test.

    Tests scoring under ``RELATED_TEST_SCORE_FLOOR`` or covered by ``named`` are
    dropped. Also returns the unavailable paths with their reasons, the paths
    whose answer was truncated and how many paths answered. Never raises; the
    accept-time neighbour lane (:mod:`aiworkhub.accept_neighbour_tests`) shares
    this exact pass rather than keeping a second testmap client.
    """
    unavailable = [
        {"path": path, "reason": _FRESHNESS_REASONS.get(freshness.get(path, ""), "not_indexed")}
        for path in consulted
        if freshness.get(path) != "fresh"
    ]
    queryable = [path for path in consulted if freshness.get(path) == "fresh"]
    best: dict[str, tuple[Any, str]] = {}
    truncated_paths: list[str] = []
    answered = 0
    # Sequential: a thread pool is not adopted until measured faster; <=16 short read-only queries.
    for position, path in enumerate(queryable):
        try:
            payload = source_graph.analytics_query(
                root, "testmap", path, TESTMAP_BUDGET, target=path
            )
        except Exception as exc:
            # The first engine failure ends the pass: a locked index can stall 30 s per query.
            reason = _failure_reason(exc)
            unavailable.extend({"path": rest, "reason": reason} for rest in queryable[position:])
            break
        rows, reason = _related_rows(payload)
        if rows is None:
            unavailable.append({"path": path, "reason": reason})
            continue
        answered += 1
        if payload.get("truncated"):
            truncated_paths.append(path)
        for test, score in rows:
            if score < RELATED_TEST_SCORE_FLOOR or _covers(named, test):
                continue
            if test not in best or score > best[test][0]:
                best[test] = (score, path)
    return best, unavailable, truncated_paths, answered


def _testmap_part(
    repo_root: Path | str, allowed: Sequence[str], commands: Sequence[str]
) -> dict[str, Any]:
    root = Path(repo_root)
    files, unexpanded = _scoped_paths(allowed, "src/")
    production = [path for path in files if not is_test_path(path)]
    if not production:
        return _not_applicable("no_production_python_in_allowed_writes", unexpanded)
    consulted = production[:MAX_PRODUCTION_PATHS]
    try:
        freshness = _freshness_states(root, consulted)
    except Exception as exc:  # unresolved repo, missing or unreadable index, ...
        return _unavailable(_failure_reason(exc))
    best, unavailable, truncated_paths, answered = _related_tests(
        root, consulted, freshness, _command_names(commands)
    )
    if not answered:
        return {**_unavailable(unavailable[0]["reason"]), "unavailable_paths": unavailable}
    # Tests the card cannot write come first so the cap never drops the actionable ones.
    ranked = sorted(
        best.items(), key=lambda item: (_covers(allowed, item[0]), -item[1][0], item[0])
    )
    kept = sorted(ranked[:MAX_SUGGESTED_TESTS], key=lambda item: item[0])
    suggested = [
        {"test": test, "score": score, "production_path": path} for test, (score, path) in kept
    ]
    part: dict[str, Any] = {
        "status": "partial" if unavailable else "ok",
        "score_floor": RELATED_TEST_SCORE_FLOOR,
        "production_paths": consulted,
        "suggested_validation_tests": suggested,
        "allowed_writes_missing_tests": [
            entry["test"] for entry in suggested if not _covers(allowed, entry["test"])
        ],
    }
    extras = {
        "reason": "some_paths_unavailable" if unavailable else "",
        "unavailable_paths": unavailable,
        "not_expanded": unexpanded,
        "truncated_paths": truncated_paths,
        "omitted_paths": len(production) - len(consulted),
        "omitted_suggestions": len(best) - len(kept),
    }
    part.update({key: value for key, value in extras.items() if value})
    return part


def _literal_limit(
    root: Path, test_path: str, name: str, label: str
) -> tuple[int | None, str]:
    """The positive int literal ``name`` that ``test_path`` assigns, else ``(None, reason)``."""
    try:
        tree = ast.parse((root / test_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{label}_test_missing"
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{label}_test_unreadable:{type(exc).__name__}"
    except (SyntaxError, ValueError):
        return None, f"{label}_test_unparseable"
    limit: int | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        if (
            any(isinstance(t, ast.Name) and t.id == name for t in targets)
            and isinstance(value, ast.Constant)
            and type(value.value) is int
        ):
            limit = value.value
    if limit is None or limit <= 0:
        return None, f"{label}_ceiling_not_found"
    return limit, ""


def _ratchet_ceiling(root: Path) -> tuple[int | None, str]:
    """The ceiling literal from the ratchet test (its single source), else ``(None, reason)``."""
    return _literal_limit(root, RATCHET_TEST_PATH, RATCHET_CEILING_NAME, "ratchet")


def _effective_module_limit(
    root: Path, path: str, ceiling: tuple[int | None, str] | None = None
) -> tuple[int | None, str, str]:
    """``(limit, reason, own_test)`` for one ``src/aiworkhub`` module.

    The limit is the global ceiling, or the module's own limit from
    ``MODULE_OWN_LIMITS`` when that is lower; ``own_test`` names the test that
    owns it and is ``""`` when the global ceiling governs. An own limit that
    cannot be read never loosens anything: the global ceiling stands. ``ceiling``
    is an already-read ``_ratchet_ceiling(root)`` result.
    """
    limit, reason = _ratchet_ceiling(root) if ceiling is None else ceiling
    own = MODULE_OWN_LIMITS.get(path)
    if own is None:
        return limit, reason, ""
    own_limit, _own_reason = _literal_limit(root, own[0], own[1], "module_limit")
    if own_limit is None or (limit is not None and own_limit >= limit):
        return limit, reason, ""
    return own_limit, "", own[0]


def _module_line_count(root: Path, path: str) -> int:
    """The line count tests/test_module_size_ratchet.py applies; read errors propagate."""
    return len((root / path).read_text(encoding="utf-8").splitlines())


def _ratchet_part(
    repo_root: Path | str, allowed: Sequence[str], granted: Any = None
) -> dict[str, Any]:
    root = Path(repo_root)
    files, unexpanded = _scoped_paths(allowed, AIWORKHUB_PACKAGE_PREFIX)
    if not files:
        return _not_applicable("no_python_file_under_src_aiworkhub", unexpanded)
    ceiling, reason = _ratchet_ceiling(root)
    if ceiling is None:
        return _unavailable(reason)
    warnings: list[dict[str, Any]] = []
    unreadable: list[str] = []
    for path in files:
        try:
            lines = _module_line_count(root, path)
        except FileNotFoundError:
            continue  # a file this card will create has no lines to count yet
        except (OSError, UnicodeDecodeError):
            unreadable.append(path)
            continue
        # The module's own limit (MODULE_OWN_LIMITS) when lower, else the global ceiling.
        limit = _effective_module_limit(root, path, (ceiling, reason))[0] or ceiling
        headroom = limit - lines
        if headroom <= RATCHET_HEADROOM_WARN_LINES:
            warnings.append(
                {"path": path, "lines": lines, "ceiling": limit, "headroom": headroom}
            )
    part: dict[str, Any] = {
        "status": "partial" if unreadable else "ok",
        "ceiling": ceiling,
        "warn_within_lines": RATCHET_HEADROOM_WARN_LINES,
        "ratchet_headroom_warnings": warnings,
    }
    extras = {
        "reason": "some_files_unreadable" if unreadable else "",
        "unreadable_paths": unreadable,
        "not_expanded": unexpanded,
        # A stored card reports the grants create_task applied; a plan, what it would get.
        MODULE_DESTINATION_GRANTS_KEY: (
            granted if isinstance(granted, list) else module_destination_grants(root, allowed)
        ),
    }
    part.update({key: value for key, value in extras.items() if value})
    return part


def module_destination_grants(
    repo_root: Path | str, allowed_writes: Any, taken_elsewhere: Any = None
) -> list[dict[str, Any]]:
    """One new-module destination per near-limit module the card writes (NF-2026-02683).

    For each EXISTING ``src/aiworkhub`` ``.py`` file in ``allowed_writes`` whose
    headroom (``_effective_module_limit`` minus ``_module_line_count``) is at most
    ``MODULE_DESTINATION_GRANT_HEADROOM_LINES``, grant the new path
    ``src/aiworkhub/<stem>_ext.py``, or the next free ``<stem>_ext2.py``,
    ``<stem>_ext3.py``, ... when that one is on disk, named by the card, already
    granted, or listed in ``taken_elsewhere`` (names already handed to other live
    cards, NF-2026-02722). Each grant is ``{for_path, granted_path, lines, limit,
    headroom}``.
    Nothing is granted when ``allowed_writes`` already names a ``src/aiworkhub``
    module that does not exist yet: the card has its destination. Pure apart from
    reads; fails closed to ``[]`` when the ceiling or a named module cannot be
    read, and never raises.
    """
    try:
        return _destination_grants(Path(repo_root), allowed_writes, taken_elsewhere)
    except Exception:  # fail closed: an unreadable input grants nothing
        return []


def _destination_grants(
    root: Path, allowed_writes: Any, taken_elsewhere: Any = None
) -> list[dict[str, Any]]:
    entries = [path for path in map(_normalize_path, _items(allowed_writes)) if path]
    files, _unexpanded = _scoped_paths(entries, AIWORKHUB_PACKAGE_PREFIX)
    if not files or not all((root / path).exists() for path in files):
        return []
    ceiling = _ratchet_ceiling(root)
    if ceiling[0] is None:
        return []
    taken = set(entries)
    # Names other live cards already hold; a non-string or empty item is skipped.
    taken.update(
        path for path in map(_normalize_path, _items(taken_elsewhere)) if path
    )
    grants: list[dict[str, Any]] = []
    for path in files:
        limit = _effective_module_limit(root, path, ceiling)[0]
        if limit is None:
            return []
        lines = _module_line_count(root, path)  # a read error propagates: grant nothing
        headroom = limit - lines
        if headroom > MODULE_DESTINATION_GRANT_HEADROOM_LINES:
            continue
        granted = _free_destination(root, path, taken)
        if granted:
            taken.add(granted)
            grants.append({
                "for_path": path, "granted_path": granted,
                "lines": lines, "limit": limit, "headroom": headroom,
            })
    return grants


def _free_destination(root: Path, path: str, taken: set[str]) -> str:
    """``src/aiworkhub/<stem>_ext.py`` or the next free ``_extN``; ``""`` past the bound."""
    stem = path.rsplit("/", 1)[-1][: -len(".py")]
    for index in range(1, MAX_DESTINATION_NAME_PROBES + 1):
        suffix = "_ext" if index == 1 else f"_ext{index}"
        candidate = f"{AIWORKHUB_PACKAGE_PREFIX}{stem}{suffix}.py"
        if candidate not in taken and not (root / candidate).exists():
            return candidate
    return ""


# Most cards read per live state; the live states are task_store's (NF-2026-02722).
MAX_LIVE_CARDS_SCANNED = 5000


def _live_card_destination_names(repo_root: Path | str, task_id: str = "") -> list[str]:
    """Destination names other non-terminal cards already hold (NF-2026-02722).

    Their ``module_destination_grants`` ``granted_path`` values, plus their
    ``allowed_writes`` ``src/aiworkhub`` ``.py`` paths that do not exist on disk yet
    (a card that will create that file). The card ``task_id`` itself is skipped so
    an identical retry reconciles to its own grant. Sorted and deterministic; any
    error reading the other cards returns ``[]`` (today's behaviour), never raises.
    """
    try:
        from . import task_store

        root = Path(repo_root)
        own = str(task_id or "").strip()
        names: set[str] = set()
        # Live cards only, filtered in SQL per state: an unfiltered scan loads every
        # historical card to keep a handful (measured 5000 cards, 8.1 s per create).
        live_cards = (
            card
            for status in sorted(task_store._NON_TERMINAL_CANONICAL)
            for card in task_store.list_task_cards(
                root, limit=MAX_LIVE_CARDS_SCANNED, status=status
            )
        )
        for card in live_cards:
            if not isinstance(card, dict) or str(card.get("task_id") or "") == own:
                continue
            for grant in _items(card.get(MODULE_DESTINATION_GRANTS_KEY)):
                path = _normalize_path(grant.get("granted_path")) if isinstance(grant, dict) else ""
                if path:
                    names.add(path)
            for path in map(_normalize_path, _items(card.get("allowed_writes"))):
                if (
                    path.startswith(AIWORKHUB_PACKAGE_PREFIX)
                    and path.endswith(".py")
                    and not (root / path).exists()
                ):
                    names.add(path)
        return sorted(names)
    except Exception:  # fail closed to today's behaviour: never block task creation
        return []


def _is_absolute_token(path: str) -> bool:
    """POSIX-rooted, ``~``-rooted, UNC or Windows drive-rooted, whatever the host OS."""
    drive = len(path) >= 3 and path[0].isalpha() and path[1] == ":" and path[2] == "/"
    return path.startswith(("/", "~")) or drive


def _validation_path_class(root: Path, allowed: Sequence[str], path: str) -> str:
    """``outside``, ``missing`` or ``ok`` for one raw (slash-normalised) validation path token."""
    if _is_absolute_token(path) or ".." in path.split("/"):
        return "outside"
    path = path[2:] if path.startswith("./") else path
    if not path or _covers(allowed, path):
        return "ok"
    if _has_glob(path):
        return "ok" if next(iter(root.glob(path)), None) is not None else "missing"
    # A directory argument (``pytest tests/``) exists, so it is not a guaranteed failure.
    return "ok" if (root / path).exists() else "missing"


def _validation_paths_part(
    repo_root: Path | str, allowed: Sequence[str], commands: Sequence[str]
) -> dict[str, Any]:
    """Validation path tokens that neither exist on disk nor are writable by the card.

    Such a path makes its command fail no matter what the worker writes, so it
    is reported as ``validation_path_missing`` (``validation_path_outside_repo``
    for ``..``/absolute tokens, which are never resolved). Tokens are
    heuristic (see ``_command_path_tokens``); the part is advisory only.
    """
    if not commands:
        return _not_applicable("no_validation_commands", ())
    root = Path(repo_root)
    seen: set[str] = set()
    missing: list[dict[str, str]] = []
    outside: list[dict[str, str]] = []
    omitted = 0
    for command, path in _command_path_tokens(commands):
        if path in seen:
            continue
        if len(seen) >= MAX_VALIDATION_PATHS:
            omitted += 1
            continue
        seen.add(path)
        verdict = _validation_path_class(root, allowed, path)
        if verdict != "ok":
            (outside if verdict == "outside" else missing).append(
                {"path": path, "command": command}
            )
    part: dict[str, Any] = {
        "status": "partial" if omitted else "ok",
        "paths_checked": len(seen),
        "missing": missing,
        "outside_repo": outside,
    }
    if omitted:
        part.update({"reason": "validation_paths_over_cap", "omitted_paths": omitted})
    return part


def _finding(code: str, path: str, detail: str) -> dict[str, str]:
    return {"code": code, "path": path, "detail": detail}


def _parts_findings(advice: Mapping[str, Any]) -> list[dict[str, str]]:
    """One flat, sorted, deduplicated ``{code, path, detail}`` list over the parts' results."""
    found: list[dict[str, str]] = []
    paths = advice.get("validation_paths")
    if isinstance(paths, Mapping):
        for key, code, why in (
            ("missing", "validation_path_missing", "is not on disk and not writable"),
            ("outside_repo", "validation_path_outside_repo", "escapes the repository"),
        ):
            for entry in _items(paths.get(key)):
                found.append(
                    _finding(code, entry["path"], f"{entry['command']!r} names a path that {why}")
                )
        if paths.get("status") == "partial":
            found.append(
                _finding(
                    "validation_paths_over_cap",
                    "",
                    f"{paths.get('omitted_paths', '?')} validation paths were not checked"
                    f" (cap {MAX_VALIDATION_PATHS})",
                )
            )
    testmap = advice.get("testmap")
    if isinstance(testmap, Mapping):
        production = {
            row["test"]: row["production_path"]
            for row in _items(testmap.get("suggested_validation_tests"))
        }
        for test in _items(testmap.get("allowed_writes_missing_tests")):
            found.append(
                _finding(
                    "testmap_test_not_writable",
                    test,
                    f"related to {production.get(test, '?')} by testmap but not in allowed_writes",
                )
            )
    ratchet = advice.get("ratchet")
    if isinstance(ratchet, Mapping):
        for row in _items(ratchet.get("ratchet_headroom_warnings")):
            found.append(
                _finding(
                    "ratchet_headroom",
                    row["path"],
                    f"{row['lines']} lines of {row['ceiling']} (headroom {row['headroom']})",
                )
            )
    unique = {(item["code"], item["path"], item["detail"]): item for item in found}
    return [unique[key] for key in sorted(unique)]


def preview_convert_applying_advice(
    repo_root: Path | str,
    store: Any,
    needfix_id: str,
    task_plan: Mapping[str, Any] | None,
) -> Any:
    """``store.preview_convert`` that drafts the related tests into the plan it signs.

    Without ``apply_contract_advice`` (NF-2026-03216) every suggested test scoring at
    least ``DEFAULT_DRAFT_SCORE_FLOOR`` (strongest first, at most ``MAX_SUGGESTED_TESTS``)
    and the seam test of each own-limit module the plan names are appended to
    ``allowed_writes``; a plan with no validation rows also gets one ``regression``
    row naming them. ``allowed_writes`` and ``allowed_writes+validation`` keep their
    floor of ``APPLY_ADVICE_SCORE_FLOOR``; ``none`` previews the plan as typed.
    Drafting only appends: a typed entry is never removed, reordered or replaced and
    a typed validation list is never touched. The flag is stripped from a copy (the
    store refuses unknown keys), the merged plan is previewed again so ``plan_digest``
    signs it, and the testmap runs once: its ``contract_advice`` result is returned
    on the preview, minus the tests drafted. An unknown mode is refused before any preview.
    """
    if not isinstance(task_plan, Mapping):
        return store.preview_convert(repo_root, needfix_id, task_plan=task_plan)
    plan: Mapping[str, Any] = task_plan
    mode = _DEFAULT_MODE
    if APPLY_CONTRACT_ADVICE_KEY in task_plan:
        mode = task_plan[APPLY_CONTRACT_ADVICE_KEY]
        if not isinstance(mode, str) or mode not in APPLY_CONTRACT_ADVICE_MODES:
            return {
                "needfix_id": needfix_id,
                "convertible": False,
                "refusal_reason": "apply_contract_advice_unknown_mode",
                "allowed_apply_contract_advice": list(APPLY_CONTRACT_ADVICE_MODES),
            }
        plan = {k: v for k, v in task_plan.items() if k != APPLY_CONTRACT_ADVICE_KEY}
        if mode == APPLY_CONTRACT_ADVICE_NONE:
            return store.preview_convert(repo_root, needfix_id, task_plan=plan)
    preview = store.preview_convert(repo_root, needfix_id, task_plan=plan)
    previewed = preview.get("task_plan") if isinstance(preview, dict) else None
    if not isinstance(previewed, Mapping) or not previewed:
        return preview
    try:
        advice = contract_advice(repo_root, previewed)
        merged, applied = _merged_advice(repo_root, previewed, mode, advice)
    except Exception as exc:  # advisory: a failing drafter keeps the typed plan and says why
        reason = f"drafting_failed:{type(exc).__name__}"
        advice = {"advisory": True, "testmap": _unavailable(reason), "findings": []}
        merged, applied = {}, _applied_report(mode, [], [], reason)
    if applied["added_allowed_writes"] or applied["added_validation"]:
        preview, applied = _preview_merged(
            store, repo_root, needfix_id, plan, preview, merged, applied
        )
    preview["contract_advice_applied"] = applied
    preview["contract_advice"] = _advice_after_draft(advice, applied["added_allowed_writes"])
    return preview


def _applied_report(
    mode: str, added_writes: list[str], added_validation: list[str], reason: str = ""
) -> dict[str, Any]:
    drafted = mode == _DEFAULT_MODE
    report: dict[str, Any] = {
        "score_floor": DEFAULT_DRAFT_SCORE_FLOOR if drafted else APPLY_ADVICE_SCORE_FLOOR,
        "added_allowed_writes": added_writes,
        "added_validation": added_validation,
        "drafted": drafted,
    }
    if reason:
        report["reason"] = reason
    return report


def _preview_merged(
    store: Any,
    repo_root: Path | str,
    needfix_id: str,
    plan: Mapping[str, Any],
    preview: dict[str, Any],
    merged: Mapping[str, Any],
    applied: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Preview ``plan`` with ``merged`` on top; default drafting never makes a refusal.

    An explicit mode keeps its earlier behaviour (the second preview stands). When
    the drafted plan is refused or raises although the typed one was convertible,
    the typed preview is kept and the report names the refusal.
    """
    try:
        second = store.preview_convert(repo_root, needfix_id, task_plan={**plan, **merged})
    except Exception as exc:
        if not applied["drafted"]:
            raise
        return preview, _applied_report(
            _DEFAULT_MODE, [], [], f"draft_refused:{type(exc).__name__}"
        )
    if (
        applied["drafted"]
        and preview.get("convertible")
        and not (isinstance(second, dict) and second.get("convertible"))
    ):
        why = str(second.get("refusal_reason") or "not_convertible") if isinstance(
            second, dict
        ) else "preview_not_a_mapping"
        return preview, _applied_report(_DEFAULT_MODE, [], [], f"draft_refused:{why}")
    return second, applied


def _advice_after_draft(advice: Any, drafted: Sequence[str]) -> Any:
    """``advice`` with the drafted tests no longer listed as missing from ``allowed_writes``."""
    testmap = advice.get("testmap") if isinstance(advice, Mapping) else None
    if not drafted or not isinstance(testmap, Mapping):
        return advice
    out = dict(advice)
    out["testmap"] = {
        **testmap,
        "allowed_writes_missing_tests": [
            test for test in _items(testmap.get("allowed_writes_missing_tests"))
            if test not in drafted
        ],
    }
    if isinstance(advice.get("findings"), list):
        out["findings"] = [
            row for row in advice["findings"]
            if not (
                isinstance(row, Mapping)
                and row.get("code") == "testmap_test_not_writable"
                and row.get("path") in drafted
            )
        ]
    return out


def committed_plan(preview: Any, typed_plan: Any) -> Any:
    """The plan a commit must carry for ``preview``'s digest: the drafted one, else the typed one.

    ``plan_digest`` signs the plan after drafting, so a typed plan resent with that
    digest would no longer match; the signed ``task_plan`` is what the digest binds.
    """
    applied = preview.get("contract_advice_applied") if isinstance(preview, Mapping) else None
    signed = preview.get("task_plan") if isinstance(preview, Mapping) else None
    if (
        isinstance(applied, Mapping)
        and (applied.get("added_allowed_writes") or applied.get("added_validation"))
        and isinstance(signed, Mapping)
        and signed
    ):
        return dict(signed)
    return typed_plan


def _own_limit_seam_tests(root: Path, entries: Sequence[str]) -> list[str]:
    """Seam tests of the own-limit modules ``entries`` name, when they exist on disk."""
    return [
        test for path, (test, _name) in sorted(MODULE_OWN_LIMITS.items())
        if path in entries and (root / test).is_file()
    ]


def _merged_advice(
    repo_root: Path | str, previewed: Mapping[str, Any], mode: str, advice: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Plan fields with the applied suggestions merged in, and the report of what was added."""
    drafted = mode == _DEFAULT_MODE
    floor = DEFAULT_DRAFT_SCORE_FLOOR if drafted else APPLY_ADVICE_SCORE_FLOOR
    testmap = advice.get("testmap") if isinstance(advice, Mapping) else None
    entries: list[Any] = []
    if isinstance(testmap, Mapping):
        entries = _items(testmap.get("suggested_validation_tests"))
    found: list[tuple[str, Any]] = []
    for entry in entries:
        test = _normalize_path(entry.get("test")) if isinstance(entry, Mapping) else ""
        score = entry.get("score") if isinstance(entry, Mapping) else None
        if (
            test
            and not any(char.isspace() for char in test)
            and not isinstance(score, bool)
            and isinstance(score, (int, float))
            and score >= floor
            and all(test != known for known, _score in found)
        ):
            found.append((test, score))
    if drafted:
        found.sort(key=lambda item: (-item[1], item[0]))
    tests = [test for test, _score in found][:MAX_SUGGESTED_TESTS]
    allowed = _items(previewed.get("allowed_writes"))
    covered = [path for path in map(_normalize_path, allowed) if path]
    if drafted:
        # An own-limit module's seam test is certain evidence: no score floor, no index.
        seams = _own_limit_seam_tests(Path(repo_root), covered)
        tests = [*seams, *(test for test in tests if test not in seams)][:MAX_SUGGESTED_TESTS]
    added_writes = [test for test in tests if not _covers(covered, test)]
    merged: dict[str, Any] = {"allowed_writes": allowed + added_writes}
    added_validation: list[str] = []
    commands = _items(previewed.get("validation"))
    roles = _items(previewed.get("validation_roles"))
    # Default drafting only fills an empty validation list; a typed one is never touched.
    fills_empty = drafted and not commands and not roles
    if tests and (mode == APPLY_CONTRACT_ADVICE_MODES[1] or fills_empty):
        roles = roles or [VALIDATION_ROLE_GENERIC for _ in commands]
        added_validation = [f"{APPLIED_VALIDATION_PREFIX} {' '.join(tests)}"]
        merged["validation"] = commands + added_validation
        merged["validation_roles"] = roles + [VALIDATION_ROLE_REGRESSION]
    status = testmap.get("status") if isinstance(testmap, Mapping) else None
    reason = ""
    if status not in ("ok", "partial"):
        why = testmap.get("reason") if isinstance(testmap, Mapping) else ""
        reason = f"testmap_{status or 'missing'}:{why or 'no_reason'}"
    return merged, _applied_report(mode, added_writes, added_validation, reason)
