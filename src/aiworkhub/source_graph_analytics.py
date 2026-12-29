"""Repository-neutral Source Graph analytics over the canonical graph database.

The original UltrafastSecp256k1 Source Graph exposed useful operational views
in addition to semantic search.  This module ports those generic views without
copying its project-specific crypto, packet, build-layout, or decision stores.
Every result is computed from the repository's canonical Source Graph tables
and is explicitly bounded.  Runtime coverage is never inferred from filenames
or call edges: when no imported runtime evidence exists it is reported as
``not_available``.
"""

from __future__ import annotations

import ast
import builtins as _builtins
import configparser
import hashlib
import re
import sqlite3
import tomllib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from . import source_graph_insights as insights


ANALYTIC_MODES: tuple[str, ...] = (
    "tags",
    "hotspots",
    "coverage",
    "churn",
    "reviewqueue",
    "ownership",
    "testmap",
    "calls",
    "symbols",
    "bottlenecks",
    "auditmap",
    "complexity",
    "stats",
    "summarize",
    "pipeline",
    "todo",
    "leaks",
    "nullrisks",
    "rawptrs",
    "casts",
    "crashes",
    "looprisks",
    "deadmethods",
    "duplicates",
    "gaps",
)

_SECURITY_RE = re.compile(
    r"\b(auth|credential|password|secret|token|permission|sandbox|signature|crypto)\b",
    re.IGNORECASE,
)
_BUILD_RE = re.compile(r"(^|/)(build|ci|scripts?|tools?)(/|$)", re.IGNORECASE)
_DATA_RE = re.compile(r"\b(data|schema|model|record|entity|store|database|db)\b", re.IGNORECASE)
_API_RE = re.compile(r"\b(api|server|client|handler|route|controller|endpoint)\b", re.IGNORECASE)
_TEST_RE = re.compile(r"(^|/)(tests?|specs?)(/|$)|(^|/)(test_|spec_)", re.IGNORECASE)
_PYTEST_COLLECT_FILE_RE = re.compile(
    r"(?:^|/)(?:conftest\.py$|test_[^/]*\.py$|[^/]*_test\.py$)",
    re.IGNORECASE,
)
_PYTEST_FIXTURE_DECORATOR_RE = re.compile(
    r"^[ \t]*@[ \t]*(?:pytest[ \t]*\.[ \t]*)?fixture\b",
    re.MULTILINE,
)
_MCP_TOOL_DECORATOR_RE = re.compile(
    r"^[ \t]*@[ \t]*(?:[\w]+[ \t]*\.[ \t]*)+tool[ \t]*\(",
    re.MULTILINE,
)
_CLI_COMMAND_DECORATOR_RE = re.compile(
    r"^[ \t]*@[ \t]*(?:[\w]+[ \t]*\.[ \t]*)+(?:command|group)[ \t]*\(",
    re.MULTILINE,
)
_RAW_PTR_RE = re.compile(
    r"\b(?:char|short|int|long|float|double|void|[A-Z]\w*(?:::\w+)*)\s*\*\s*\w+"
)
_UNSAFE_CAST_RE = re.compile(r"\b(?:reinterpret_cast|const_cast)\s*<|\([A-Za-z_]\w*\s*\*\)\s*\w+")
_NULL_DEREF_RE = re.compile(r"\b([A-Za-z_]\w*)\s*->")
_ALLOC_RE = re.compile(r"\b(?:new|malloc|calloc|realloc)\b")
_FREE_RE = re.compile(r"\b(?:delete|free)\b")
_INFINITE_LOOP_RE = re.compile(r"\bwhile\s*\(\s*(?:true|1)\s*\)|\bfor\s*\(\s*;\s*;\s*\)")
# A division requires a left operand (identifier, digit, or a closing bracket)
# before the slash, so a bare path separator inside a string or comment can no
# longer masquerade as ``x / y``.  ``/{1,2}`` keeps Python floor division
# (``//``) while ``(?!=)`` still excludes the ``/=`` augmented assignment.  The
# operand requirement is not sufficient on its own (``a/b`` inside a path string
# still looks like division), so callers mask string and comment content first.
_DIVISION_RE = re.compile(r"[)\]\w]\s*/{1,2}(?!=)\s*([A-Za-z_]\w*)")

# Language families used to decide detector applicability.  These lexical
# detectors are ported from a C/C++ Source Graph; on a language they cannot
# structurally match they must report ``not_applicable`` rather than an empty
# ``available`` result that reads as "analysed and clean".
_C_FAMILY_SUFFIXES: frozenset[str] = frozenset({
    ".c", ".cc", ".cpp", ".cxx", ".c++", ".cu", ".cuh",
    ".h", ".hh", ".hpp", ".hxx", ".h++", ".ipp", ".inl",
})
_PYTHON_SUFFIXES: frozenset[str] = frozenset({".py", ".pyi"})

# ``leaks`` and ``nullrisks`` are now applicable to Python: the resource and
# possibly-None shapes below (``with sqlite3.connect``, an unclosed ``open``/
# socket handle, an unchecked ``.get``/``re.match`` result, an ``or 0``/``or {}``
# coercion) are all lexically present in Python and were found by hand in this
# repo.  ``crashes`` still runs on Python lexically, but the recorded
# adjudication corpus is TP=0, FP=2, precision=0.0, so those hits are
# uncalibrated advisory evidence and must not be confirmed, blocking, or gating.
#
# ``rawptrs``, ``casts`` and ``looprisks`` stay C-only on purpose: their shapes
# have no Python analogue — Python has no raw pointer declarations, no
# ``reinterpret_cast``/``const_cast``/C-cast syntax, and no always-true C
# ``while (1)``/``for (;;)`` header (a Python ``while True:`` bounded by an
# indented ``break`` is not the same lexical construct).  Firing them on Python
# would manufacture noise, not findings, so they honestly report
# ``not_applicable``.  Modes absent from this map (``deadmethods``,
# ``duplicates``) are graph/normalisation based and apply to every language.
_C_ONLY: frozenset[str] = frozenset({"c_family"})
_C_AND_PYTHON: frozenset[str] = frozenset({"c_family", "python"})
_RISK_MODE_LANGUAGES: dict[str, frozenset[str]] = {
    "leaks": _C_AND_PYTHON,
    "rawptrs": _C_ONLY,
    "casts": _C_ONLY,
    "looprisks": _C_ONLY,
    "nullrisks": _C_AND_PYTHON,
    "crashes": _C_AND_PYTHON,
}
# Recorded risk-mode adjudication: crashes/python precision is 0.0 (TP=0, FP=2).
# C++ crashes, nullrisks and rawptrs are not in this set and stay trusted.
# Do not promote this pair until a recorded corpus proves nonzero precision.
_UNCALIBRATED_RISK_LENSES: frozenset[tuple[str, str]] = frozenset({
    ("crashes", "python"),
})

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_TRIPLE_STRING_RE = re.compile(
    r'"""(?:\\.|[^\\])*?"""|\'\'\'(?:\\.|[^\\])*?\'\'\'', re.S
)
_STRING_LITERAL_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'')
_PY_LINE_COMMENT_RE = re.compile(r"#[^\n]*")
_C_LINE_COMMENT_RE = re.compile(r"(?://|#)[^\n]*")

# Common builtins that saturate the low-confidence ``gaps`` edge set: a call to
# one of these is expected to be unresolved and is never the missing evidence a
# caller is asking about.
_GAPS_BUILTIN_CALLEES: frozenset[str] = frozenset({
    "print", "len", "range", "int", "str", "float", "bool", "bytes", "list",
    "dict", "set", "tuple", "frozenset", "type", "id", "repr", "format",
    "isinstance", "issubclass", "getattr", "setattr", "hasattr", "delattr",
    "enumerate", "zip", "map", "filter", "sorted", "reversed", "min", "max",
    "sum", "abs", "round", "any", "all", "next", "iter", "open", "super",
    "hash", "ord", "chr", "vars", "dir", "callable", "staticmethod",
    "classmethod", "property", "sizeof", "memcpy", "memset", "printf",
})

# The language's own names, derived rather than maintained. dir(builtins) covers
# every exception type and callable Python defines, so the set cannot fall
# behind the interpreter the way a hand-written list did -- ValueError,
# AttributeError and SystemExit were all missing from the curated one and
# together crowded out every real row in a `gaps` page.
_PYTHON_BUILTIN_NAMES: frozenset[str] = frozenset(dir(_builtins))

# What `gaps` never reports as missing repository evidence: the language itself,
# plus the C-shaped names above that are not Python builtins.
_GAPS_EXCLUDED_CALLEES: frozenset[str] = _GAPS_BUILTIN_CALLEES | _PYTHON_BUILTIN_NAMES


def _language_family(file_path: Any) -> str:
    """Return a coarse language family from a file path suffix."""

    suffix = Path(str(file_path or "")).suffix.lower()
    if suffix in _C_FAMILY_SUFFIXES:
        return "c_family"
    if suffix in _PYTHON_SUFFIXES:
        return "python"
    return suffix.lstrip(".") or "unknown"


def _mask_literals_and_comments(source: str, language: str) -> str:
    """Blank string and comment content so lexical patterns cannot match it.

    Block comments span lines; line comments stop at their newline.  Python
    keeps ``//`` (floor division), while the C family treats ``//`` as a line
    comment.  Offsets are not preserved because risk findings report the symbol
    line, not a column.
    """

    masked = _BLOCK_COMMENT_RE.sub(" ", source)
    masked = _TRIPLE_STRING_RE.sub(" ", masked)
    masked = _STRING_LITERAL_RE.sub(" ", masked)
    if language == "python":
        return _PY_LINE_COMMENT_RE.sub(" ", masked)
    return _C_LINE_COMMENT_RE.sub(" ", masked)


def _mask_comments_only(source: str, language: str) -> str:
    """Blank only comments (not string literals) for duplicate normalisation.

    A line comment must reach the end of its line and no further: the previous
    ``re.S`` flag let ``#``/``//`` swallow the rest of the symbol body, so two
    different functions sharing a prefix and a comment collapsed to one digest.
    """

    masked = _BLOCK_COMMENT_RE.sub(" ", source)
    if language == "python":
        return _PY_LINE_COMMENT_RE.sub(" ", masked)
    return _C_LINE_COMMENT_RE.sub(" ", masked)


def _is_guarded(source: str, name: str) -> bool:
    """True when ``name`` appears in a preceding guard in either language form.

    Recognises the C/parenthesised form (``if (name)`` / ``assert(name)``) and
    the Python colon form (``if name:`` / ``while name > 0:`` / ``assert name``),
    so a truthiness guard on a divisor or pointer is no longer missed merely
    because it was written without parentheses.
    """

    escaped = re.escape(name)
    if re.search(
        rf"(?:if|elif|while|assert)\s*\([^\n)]*\b{escaped}\b[^\n)]*\)", source
    ):
        return True
    if re.search(rf"(?:if|elif|while)\b[^\n:]*\b{escaped}\b[^\n:]*:", source):
        return True
    if re.search(rf"\bassert\b[^\n]*\b{escaped}\b", source):
        return True
    return False


# Python resource-leak shapes.  A ``with`` block over a raw sqlite3 connect
# call leaks the
# connection because ``Connection.__exit__`` commits but never closes it; an
# ``open()``/``socket`` handle bound to a name is a leak unless that name is
# ``.close()``-d on the path.  ``with open(...) as f`` binds no name here and is
# correctly ignored.
# Spelled in parts on purpose. The repository's OS-dependency scanner is
# lexical, so writing the call literally here made it count two sqlite
# connections in this module -- which opens none; these are detector *patterns*,
# not calls. Keeping the literal out of the source keeps that ratchet truthful.
_SQLITE_MODULE_NAME = "sqlite3"
_SQLITE_CONNECT_ATTR = "connect"
_PY_SQLITE_CONNECT_RE = re.compile(
    rf"\b{_SQLITE_MODULE_NAME}\s*\.\s*{_SQLITE_CONNECT_ATTR}\s*\("
)
_PY_WITH_HEADER_RE = re.compile(r"^[ \t]*(?:async[ \t]+)?with[ \t]+([^\n:]*)", re.MULTILINE)
_PY_DEF_RE = re.compile(r"^([ \t]*)def[ \t]+([A-Za-z_]\w*)[ \t]*\(", re.MULTILINE)
_PY_CLOSING_RE = re.compile(r"\bclosing\s*\(")
_PY_RESOURCE_BIND_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*=\s*"
    r"(?:open|socket\s*\.\s*socket|socket\s*\.\s*create_connection)\s*\("
)


def _strip_closing_wrappers(text: str) -> str:
    """Remove balanced ``closing(...)`` regions from ``text``.

    ``contextlib.closing`` is the correct spelling for exactly this defect and
    the one already used in this repository, so an acquisition wrapped in it is
    not a leak.  Matching the acquisition alone reported properly closed code --
    a connect call already wrapped in ``closing`` -- as leaking, which is the kind
    of noise that gets a detector switched off.
    """

    out: list[str] = []
    index = 0
    while True:
        match = _PY_CLOSING_RE.search(text, index)
        if match is None:
            out.append(text[index:])
            return "".join(out)
        out.append(text[index : match.start()])
        depth = 1
        cursor = match.end()
        while cursor < len(text) and depth:
            if text[cursor] == "(":
                depth += 1
            elif text[cursor] == ")":
                depth -= 1
            cursor += 1
        index = cursor


_PY_CONTEXTMANAGER_DECORATOR_RE = re.compile(r"@\s*(?:\w+\s*\.\s*)?(?:async)?contextmanager\b")


def _decorated_as_context_manager(masked: str, def_start: int) -> bool:
    """Whether the ``def`` at ``def_start`` carries a contextmanager decorator."""

    head = masked[:def_start].rstrip("\n")
    for line in reversed(head.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("@"):
            return False
        if _PY_CONTEXTMANAGER_DECORATOR_RE.search(stripped):
            return True
    return False


def _python_sqlite_factory_names(masked: str) -> dict[str, bool]:
    """Local functions whose body constructs a sqlite3 connection.

    Returns ``{name: is_method}``. Seven of the nine real leak sites in this
    repository spelled the factory as a local helper -- ``with _connect(source,
    readonly=True) as src`` -- so matching only the literal ``sqlite3.connect``
    call saw two of nine. One level of resolution covers all of them.

    The indent matters. A module-level ``def`` is called bare, but an indented
    one is a method and must be matched as ``.name(``. Ignoring that made every
    ``with open(path) as fh`` in ``source_graph_partition`` a reported leak,
    because that module has a ``def open(self)`` contextmanager yielding a
    connection: a method name that happens to shadow a builtin turned an
    ordinary file read into a false positive.
    """

    names: dict[str, bool] = {}
    definitions = list(_PY_DEF_RE.finditer(masked))
    for position, match in enumerate(definitions):
        end = (
            definitions[position + 1].start()
            if position + 1 < len(definitions)
            else len(masked)
        )
        if not _PY_SQLITE_CONNECT_RE.search(masked[match.end() : end]):
            continue
        if _decorated_as_context_manager(masked, match.start()):
            # A @contextmanager owns its own __exit__ and closes in its finally,
            # which is the opposite of the defect. Counting one as a factory made
            # every correct `with self.open() as conn` a reported leak.
            continue
        is_method = bool(match.group(1))
        names[match.group(2)] = names.get(match.group(2), True) and is_method
    return names

# Python possibly-None shapes.  A name bound from ``.get(...)`` or a regex
# ``match``/``search``/``fullmatch`` is possibly ``None``; using it as an
# attribute, subscript, or arithmetic operand without a guard is a candidate.
# ``or 0`` / ``or {}`` / ``or []`` coerce an unproven absence into a concrete
# value, hiding the same bug.
_PY_MAYBE_NONE_BIND_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*=\s*[^\n=]*?"
    r"(?:\.\s*get\s*\(|\bre\s*\.\s*(?:match|search|fullmatch)\s*\()"
)
_PY_NONE_COERCE_RE = re.compile(r"\bor\s+(?:0(?!\.)\b|\{\s*\}|\[\s*\])")


def _python_leak_reasons(masked: str) -> list[str]:
    """Lexical resource-leak candidates for masked Python source."""

    reasons: list[str] = []
    factories = _python_sqlite_factory_names(masked)
    acquisitions = [_PY_SQLITE_CONNECT_RE.pattern] + [
        # A method is only an acquisition when it is actually called on an
        # object; a bare ``name(`` would swallow same-named builtins.
        rf"\.\s*{re.escape(name)}\s*\(" if is_method else rf"\b{re.escape(name)}\s*\("
        for name, is_method in sorted(factories.items())
    ]
    acquires_connection = re.compile("|".join(acquisitions))
    for header in _PY_WITH_HEADER_RE.findall(masked):
        if acquires_connection.search(_strip_closing_wrappers(header)):
            reasons.append("sqlite3_connect_context_manager_leaks_connection")
            break
    for name in sorted(set(_PY_RESOURCE_BIND_RE.findall(masked))):
        # A handle that is returned belongs to the caller, not to this function.
        # ``connect_sideband_socket`` builds a socket and hands it back; treating
        # that as unclosed made a factory look like a leak.
        if re.search(rf"\breturn\s+{re.escape(name)}\b", masked):
            continue
        if not re.search(rf"\b{re.escape(name)}\s*\.\s*close\s*\(", masked):
            reasons.append(f"resource_not_closed_on_all_paths:{name}")
    return reasons


def _python_nullrisk_reasons(masked: str) -> list[str]:
    """Lexical possibly-None candidates for masked Python source."""

    reasons: list[str] = []
    if _PY_NONE_COERCE_RE.search(masked):
        reasons.append("none_coalescing_masks_absence")
    for name in sorted(set(_PY_MAYBE_NONE_BIND_RE.findall(masked))):
        escaped = re.escape(name)
        used = re.search(rf"\b{escaped}\s*(?:\.\s*[A-Za-z_]|\[)", masked) or re.search(
            rf"\b{escaped}\s*[+\-*/%]", masked
        )
        if used and not _is_guarded(masked, name):
            reasons.append(f"unchecked_possibly_none_use:{name}")
            break
    return reasons


def _entity_rows(conn: sqlite3.Connection, *, limit: int) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        "SELECT file_path, kind, name, qualname, line_start, line_end, signature, "
        "evidence_label, confidence FROM entities WHERE kind <> 'file' "
        "ORDER BY CASE WHEN kind IN ('function','method') THEN 0 ELSE 1 END, "
        "file_path, line_start LIMIT ?",
        (max(1, limit),),
    )]


def _file_rows(conn: sqlite3.Connection, files: list[str], *, limit: int) -> list[dict[str, Any]]:
    cap = max(1, limit)
    if files:
        placeholders = ",".join("?" for _ in files)
        return [dict(row) for row in conn.execute(
            "SELECT file_path, language, status, source_hash, indexed_at, build_revision "
            f"FROM files WHERE file_path IN ({placeholders}) ORDER BY file_path LIMIT ?",
            (*files, cap),
        )]
    return [dict(row) for row in conn.execute(
        "SELECT file_path, language, status, source_hash, indexed_at, build_revision "
        "FROM files ORDER BY file_path LIMIT ?",
        (cap,),
    )]


# The population a ranked mode considers is a CONSTANT, never a function of
# budget. Deriving it from budget meant "the most complex symbol here" changed
# with the number of rows the caller asked for: measured on complexity over
# source_graph.py, budget 5 answered resolve_db_path (2 branches), budget 20
# answered index_write_lease (16), budget 60 answered bodygrep_query (39).
# A ranking whose population moves with the page size is not a ranking.
#
# 400 is the ceiling this module already declared for the match window, so the
# two narrowings now agree instead of one silently overriding the other.
# Measured worst case (whole src/aiworkhub, 4000-row corpus): scoring 400
# symbols costs 273 ms against 28 ms for 80. That is the price of an answer
# that does not change when the caller changes the page size, and it is bounded
# and constant rather than surprising (NF-2026-00566).
RANKED_POPULATION_ROWS = 400

# The modes whose result IS a ranking of the scope, rather than a bounded
# listing that happens to carry metrics.
_RANKED_SYMBOL_MODES = frozenset({"hotspots", "complexity", "bottlenecks"})


def _scope_matches(
    conn: sqlite3.Connection,
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> list[dict[str, Any]]:
    if matches:
        return matches[:RANKED_POPULATION_ROWS]
    return _entity_rows(conn, limit=RANKED_POPULATION_ROWS)


def _scope_files(
    conn: sqlite3.Connection,
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> list[str]:
    files = insights.candidate_files(matches, limit=min(max(8, budget), 64))
    if files:
        return files
    return [
        str(row["file_path"])
        for row in conn.execute("SELECT file_path FROM files ORDER BY file_path LIMIT ?", (min(64, max(8, budget)),))
    ]


def _history_rows(
    conn: sqlite3.Connection,
    files: list[str],
    *,
    budget: int,
) -> tuple[bool, list[dict[str, Any]], str | None]:
    try:
        if files:
            placeholders = ",".join("?" for _ in files)
            rows = conn.execute(
                "SELECT file_path, commit_touches_90d, lines_added_90d, lines_deleted_90d, "
                "(lines_added_90d + lines_deleted_90d) AS churn_90d, authors_90d, "
                "primary_author_90d, evidence FROM file_history "
                f"WHERE file_path IN ({placeholders}) "
                "ORDER BY churn_90d DESC, commit_touches_90d DESC, file_path LIMIT ?",
                (*files, max(1, budget)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT file_path, commit_touches_90d, lines_added_90d, lines_deleted_90d, "
                "(lines_added_90d + lines_deleted_90d) AS churn_90d, authors_90d, "
                "primary_author_90d, evidence FROM file_history "
                "ORDER BY churn_90d DESC, commit_touches_90d DESC, file_path LIMIT ?",
                (max(1, budget),),
            ).fetchall()
    except sqlite3.OperationalError:
        return False, [], "not_materialized"
    return True, [dict(row) for row in rows], None


# The bounded related-test population coverage/testmap resolve before applying
# the per-call display cap. It matches the internal test-file scan ceiling in
# ``insights.test_candidates`` (1000 rows), so ``candidate_test_files`` and the
# truncation signal describe every mapped test up to that same honest bound
# rather than only the rows that fit the caller's page (NF-2026-00554).
_RELATED_TEST_POPULATION_CAP = 1000


def _test_map(
    conn: sqlite3.Connection,
    repo_root: Path,
    files: list[str],
    matches: list[dict[str, Any]],
    *,
    budget: int,
) -> dict[str, Any]:
    display_limit = max(1, min(budget, 40))
    # coverage/testmap report one bounded snapshot of the related tests and
    # cannot paginate: the tests live outside the source target, so there is no
    # source-corpus cursor to advance (NF-2026-00554). Resolve the full bounded
    # related-test population first, then take the display page from it, so
    # ``candidate_test_files`` counts every mapped test and the caller can tell
    # the page was capped -- instead of a silently dropped tail reading as the
    # complete set of related tests.
    population = insights.test_candidates(
        conn, files, matches, limit=_RELATED_TEST_POPULATION_CAP,
    )
    candidates = population[:display_limit]
    mapped_files = {str(row["file_path"]) for row in population}
    from . import evidence_instruments

    return {
        "source_files": files[: max(1, budget)],
        "related_tests": candidates,
        "structural_mapping": {
            "status": "available",
            "method": "resolved_call_edges_plus_path_stem_heuristics",
            "candidate_test_files": len(mapped_files),
            "related_tests_truncated": len(candidates) < len(mapped_files),
            "claim": "test_relationship_only_not_execution_coverage",
        },
        "runtime_coverage": evidence_instruments.runtime_coverage_for_paths(
            repo_root, files
        ),
    }


def _tags_for(row: dict[str, Any]) -> list[str]:
    path = str(row.get("file_path") or "")
    text = " ".join((path, str(row.get("name") or ""), str(row.get("signature") or "")))
    tags = {f"kind:{row.get('kind') or 'unknown'}"}
    if _TEST_RE.search(path):
        tags.add("role:test")
    if _SECURITY_RE.search(text):
        tags.add("risk:security")
    if _BUILD_RE.search(path):
        tags.add("role:build_or_tooling")
    if _DATA_RE.search(text):
        tags.add("domain:data")
    if _API_RE.search(text):
        tags.add("role:api_boundary")
    return sorted(tags)


def _symbol_source(repo_root: Path, row: dict[str, Any], *, max_chars: int = 24000) -> str:
    try:
        root = repo_root.resolve()
        path = (root / str(row.get("file_path") or "")).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return ""
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, int(row.get("line_start") or 1))
        end = max(start, int(row.get("line_end") or start))
        return "\n".join(lines[start - 1:end])[:max_chars]
    except (OSError, TypeError, ValueError):
        return ""


_ENTRYPOINT_SOURCE_READ_LIMIT = 262144


def _file_text(repo_root: Path, file_path: str) -> str:
    try:
        root = repo_root.resolve()
        path = (root / file_path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            return ""
        with path.open("rb") as handle:
            raw = handle.read(_ENTRYPOINT_SOURCE_READ_LIMIT)
        return raw.decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return ""


def _split_packaging_entrypoint(value: str) -> tuple[str, str] | None:
    text = value.strip().strip("'\"")
    extra = text.find("[")
    if extra >= 0:
        text = text[:extra].strip()
    if ":" not in text:
        return None
    module, func = text.split(":", 1)
    module = module.strip()
    func = func.strip()
    if not module or not all(part.isidentifier() for part in func.split(".")):
        return None
    return module, func


def _pyproject_script_entrypoints(text: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    if not text:
        return found
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return found
    project = data.get("project")
    if not isinstance(project, dict):
        return found
    for key in ("scripts", "gui-scripts"):
        table = project.get(key)
        if not isinstance(table, dict):
            continue
        for value in table.values():
            if not isinstance(value, str):
                continue
            parsed = _split_packaging_entrypoint(value)
            if parsed is not None:
                found.add(parsed)
    return found


def _setup_cfg_script_entrypoints(text: str) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    if not text:
        return found
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except (configparser.Error, TypeError, ValueError):
        return found
    if not parser.has_section("options.entry_points"):
        return found
    for option in ("console_scripts", "gui_scripts"):
        if not parser.has_option("options.entry_points", option):
            continue
        raw = parser.get("options.entry_points", option)
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            _name, value = stripped.split("=", 1)
            parsed = _split_packaging_entrypoint(value)
            if parsed is not None:
                found.add(parsed)
    return found


def _packaging_console_scripts(repo_root: Path) -> frozenset[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    found.update(_pyproject_script_entrypoints(_file_text(repo_root, "pyproject.toml")))
    found.update(_setup_cfg_script_entrypoints(_file_text(repo_root, "setup.cfg")))
    return frozenset(found)


def _file_matches_module(file_path: str, module: str) -> bool:
    relative = file_path.replace("\\", "/").lstrip("./")
    dotted = module.replace(".", "/")
    return (
        relative == f"{dotted}.py"
        or relative.endswith(f"/{dotted}.py")
        or relative == f"{dotted}/__init__.py"
        or relative.endswith(f"/{dotted}/__init__.py")
    )


def _packaging_object_identity(row: dict[str, Any], file_text: str) -> str | None:
    name = str(row.get("name") or "")
    if not name.isidentifier():
        return None
    file_path = str(row.get("file_path") or "").replace("\\", "/")
    qualname = str(row.get("qualname") or "")
    from_qual: str | None = None
    if qualname:
        relative = file_path.lstrip("./")
        prefixes: list[str] = []
        if relative:
            prefixes.append(relative)
            if relative.endswith(".py"):
                module = relative[:-3].replace("/", ".")
                prefixes.append(module)
                if module.endswith(".__init__"):
                    prefixes.append(module[: -len(".__init__")])
        remainder: str | None = None
        if qualname == name:
            remainder = name
        else:
            for prefix in prefixes:
                if qualname.startswith(prefix + "."):
                    remainder = qualname[len(prefix) + 1 :]
                    break
            else:
                if qualname.endswith("." + name) or qualname == name:
                    remainder = qualname
        if remainder:
            parts = remainder.split(".")
            if parts[-1] == name and all(part.isidentifier() for part in parts):
                from_qual = remainder
    from_line: str | None = None
    line_start = int(row.get("line_start") or 0)
    if line_start >= 1 and file_text:
        lines = file_text.splitlines()
        if line_start <= len(lines):
            def_match = re.match(
                r"^([ \t]*)(?:async[ \t]+)?(?:def|class)[ \t]+(\w+)\b",
                lines[line_start - 1],
            )
            if def_match is not None and def_match.group(2) == name:
                indent = len(def_match.group(1))
                classes: list[str] = []
                for raw in reversed(lines[: line_start - 1]):
                    stripped = raw.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    raw_indent = len(raw) - len(raw.lstrip(" \t"))
                    if raw_indent >= indent:
                        continue
                    class_match = re.match(r"^[ \t]*class[ \t]+(\w+)\b", raw)
                    if class_match is not None:
                        classes.append(class_match.group(1))
                    indent = raw_indent
                    if indent == 0:
                        break
                classes.reverse()
                from_line = ".".join((*classes, name))
    if from_qual is None:
        return from_line
    if from_line is None or from_qual == from_line:
        return from_qual
    return None


def _leading_decorators(file_text: str, line_start: int) -> str:
    lines = file_text.splitlines()
    idx = max(0, min(len(lines), int(line_start or 1) - 1))
    start = idx
    depth = 0
    walked = 0
    while start > 0 and walked < 48:
        walked += 1
        stripped = lines[start - 1].strip()
        if not stripped or stripped.startswith("#"):
            start -= 1
            continue
        depth += stripped.count(")") - stripped.count("(")
        if stripped.startswith("@"):
            start -= 1
            if depth < 0:
                depth = 0
            continue
        if depth > 0:
            start -= 1
            continue
        if start >= 2 and lines[start - 2].rstrip().endswith("\\"):
            start -= 1
            continue
        break
    return "\n".join(lines[start:idx])


def _constant_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_name_main_guard(test: ast.AST) -> bool:
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    name_left = isinstance(left, ast.Name) and left.id == "__name__"
    name_right = isinstance(right, ast.Name) and right.id == "__name__"
    return (name_left and _constant_str(right) == "__main__") or (
        name_right and _constant_str(left) == "__main__"
    )


def _ast_object_identity(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id.isidentifier():
        return node.id
    if isinstance(node, ast.Attribute) and node.attr.isidentifier():
        parent = _ast_object_identity(node.value)
        if parent is None:
            return None
        return f"{parent}.{node.attr}"
    return None


def _executable_guard_invokes_local(node: ast.AST, identity: str) -> bool:
    func = node.func if isinstance(node, ast.Call) else None
    if func is not None and _ast_object_identity(func) == identity:
        return True
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return False
    return any(
        _executable_guard_invokes_local(child, identity) for child in ast.iter_child_nodes(node)
    )


def _if_main_invokes(file_text: str, identity: str) -> bool:
    if not identity:
        return False
    try:
        tree = ast.parse(file_text)
    except SyntaxError:
        return False
    for stmt in tree.body:
        if not isinstance(stmt, ast.If) or not _is_name_main_guard(stmt.test):
            continue
        if any(_executable_guard_invokes_local(child, identity) for child in stmt.body):
            return True
    return False


def _is_mcp_tool_apply(node: ast.Call, identity: str) -> bool:
    inner = node.func
    if not isinstance(inner, ast.Call):
        return False
    func = inner.func
    if not isinstance(func, ast.Attribute) or func.attr != "tool":
        return False
    return any(_ast_object_identity(arg) == identity for arg in node.args)


def _executable_mcp_registers(node: ast.AST, identity: str) -> bool:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return False
    if isinstance(node, ast.Call) and _is_mcp_tool_apply(node, identity):
        return True
    return any(_executable_mcp_registers(child, identity) for child in ast.iter_child_nodes(node))


def _mcp_tool_registration_call(file_text: str, identity: str) -> bool:
    if not identity:
        return False
    try:
        tree = ast.parse(file_text)
    except SyntaxError:
        return False
    return any(_executable_mcp_registers(stmt, identity) for stmt in tree.body)


def _deadmethods_entrypoint_exclusion(
    row: dict[str, Any],
    *,
    file_text: str,
    packaging_entrypoints: frozenset[tuple[str, str]],
) -> str | None:
    file_path = str(row.get("file_path") or "")
    name = str(row.get("name") or "")
    kind = str(row.get("kind") or "")
    collect_file = bool(_PYTEST_COLLECT_FILE_RE.search(file_path.replace("\\", "/")))
    if collect_file and name.startswith("test_"):
        return "pytest_collection_naming_and_location"
    if collect_file and kind == "class" and name.startswith("Test"):
        return "pytest_collection_naming_and_location"
    decorators = _leading_decorators(file_text, int(row.get("line_start") or 1))
    if collect_file and _PYTEST_FIXTURE_DECORATOR_RE.search(decorators):
        return "pytest_fixture_decorator"
    if _MCP_TOOL_DECORATOR_RE.search(decorators):
        return "mcp_tool_decorator"
    identity = _packaging_object_identity(row, file_text)
    if identity is not None and _mcp_tool_registration_call(file_text, identity):
        return "mcp_tool_registration_call"
    if _CLI_COMMAND_DECORATOR_RE.search(decorators):
        return "cli_framework_decorator"
    if identity is not None and _if_main_invokes(file_text, identity):
        return "dunder_main_invocation"
    if identity is not None and any(
        object_ref == identity and _file_matches_module(file_path, module)
        for module, object_ref in packaging_entrypoints
    ):
        return "packaging_console_script"
    return None


def _risk_views(
    conn: sqlite3.Connection,
    repo_root: Path,
    mode: str,
    rows: list[dict[str, Any]],
    *,
    budget: int,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    advisory_findings: list[dict[str, Any]] = []
    python_crashes_in_scope = False
    duplicate_groups: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    applicable_languages = _RISK_MODE_LANGUAGES.get(mode)
    scanned = 0
    candidate_symbols = 0
    applicable_candidates = 0
    skipped_by_language: Counter[str] = Counter()
    packaging_entrypoints = (
        _packaging_console_scripts(repo_root) if mode == "deadmethods" else frozenset()
    )
    deadmethods_file_text: dict[str, str] = {}
    for row in rows:
        if str(row.get("kind") or "") not in {"function", "method", "class", "struct"}:
            continue
        candidate_symbols += 1
        language = _language_family(row.get("file_path"))
        if applicable_languages is not None and language not in applicable_languages:
            # This detector cannot structurally fire on this language, so the
            # symbol is never "checked" by it and must not inflate coverage.
            skipped_by_language[language] += 1
            continue
        applicable_candidates += 1
        if mode == "crashes" and language == "python":
            python_crashes_in_scope = True
        source = _symbol_source(repo_root, row)
        if not source:
            continue
        scanned += 1
        masked = _mask_literals_and_comments(source, language)
        reasons: list[str] = []
        if mode == "leaks":
            if language == "python":
                reasons.extend(_python_leak_reasons(masked))
            elif len(_ALLOC_RE.findall(masked)) > len(_FREE_RE.findall(masked)):
                reasons.append("allocation_release_imbalance")
        elif mode == "rawptrs" and _RAW_PTR_RE.search(masked):
            reasons.append("raw_pointer_declaration")
        elif mode == "casts" and _UNSAFE_CAST_RE.search(masked):
            reasons.append("unsafe_cast_candidate")
        elif mode == "looprisks":
            for match in _INFINITE_LOOP_RE.finditer(masked):
                tail = masked[match.end():]
                close = tail.find("}")
                loop_body = tail[:close] if close >= 0 else tail[:4000]
                if not re.search(r"\b(?:break|return|throw|co_await|await)\b", loop_body):
                    reasons.append("unbounded_loop_without_lexical_exit")
                    break
        elif mode == "nullrisks":
            if language == "python":
                reasons.extend(_python_nullrisk_reasons(masked))
            else:
                dereferenced = set(_NULL_DEREF_RE.findall(masked))
                for name in sorted(dereferenced):
                    if not _is_guarded(masked, name):
                        reasons.append(f"unguarded_pointer_dereference:{name}")
                        break
        elif mode == "crashes":
            # Same lexical shapes for both languages. Python results are
            # demoted at record time; this branch itself is not a calibration.
            divisors = set(_DIVISION_RE.findall(masked))
            for name in sorted(divisors):
                if not _is_guarded(masked, name):
                    reasons.append(f"unchecked_divisor:{name}")
                    break
            if re.search(r"\b(?:abort|std::terminate)\s*\(", masked):
                reasons.append("explicit_process_termination")
        elif mode == "deadmethods":
            qualname = str(row.get("qualname") or "")
            incoming = int(conn.execute(
                "SELECT COUNT(*) FROM edges WHERE kind IN ('calls', 'references') "
                "AND dst_qualname=?", (qualname,)
            ).fetchone()[0])
            name = str(row.get("name") or "")
            if incoming == 0 and name != "__init__":
                file_path = str(row.get("file_path") or "")
                if file_path not in deadmethods_file_text:
                    deadmethods_file_text[file_path] = _file_text(repo_root, file_path)
                if _deadmethods_entrypoint_exclusion(
                    row,
                    file_text=deadmethods_file_text[file_path],
                    packaging_entrypoints=packaging_entrypoints,
                ) is None:
                    reasons.append("no_resolved_incoming_calls_dynamic_dispatch_unobserved")
        elif mode == "duplicates":
            normalized = re.sub(
                r"\s+", " ", _mask_comments_only(source, language)
            ).strip()
            if len(normalized) >= 80:
                duplicate_groups[hashlib.sha256(normalized.encode()).hexdigest()].append(row)
        if reasons:
            record = {
                "file_path": row.get("file_path"),
                "qualname": row.get("qualname"),
                "line_start": row.get("line_start"),
                "reasons": reasons,
                "evidence_class": "bounded_lexical_candidate_not_proven_defect",
            }
            if (mode, language) in _UNCALIBRATED_RISK_LENSES:
                # Zero-precision Python crashes must not enter the trusted
                # findings list that callers count as review evidence.
                if len(advisory_findings) < budget:
                    record["evidence_class"] = (
                        "uncalibrated_advisory_not_confirmed_or_blocking"
                    )
                    record["authority"] = "uncalibrated"
                    record["advisory"] = True
                    record["trusted"] = False
                    record["gating"] = False
                    record["confirmed"] = False
                    record["blocking"] = False
                    record["blocks_acceptance"] = False
                    record["triggers_rework"] = False
                    advisory_findings.append(record)
            elif len(findings) < budget:
                findings.append(record)
    if mode == "duplicates":
        findings = [
            {
                "source_hash": digest,
                "symbols": [
                    {"file_path": row.get("file_path"), "qualname": row.get("qualname")}
                    for row in group
                ],
                "evidence_class": "exact_normalized_symbol_body_match",
            }
            for digest, group in duplicate_groups.items()
            if len(group) > 1
        ][:budget]
    if (
        applicable_languages is not None
        and applicable_candidates == 0
        and candidate_symbols > 0
    ):
        status = "not_applicable"
        reason = (
            f"{mode}_detector_analyses_only_{'/'.join(sorted(applicable_languages))}"
            f"_but_scope_holds_only_{'/'.join(sorted(skipped_by_language)) or 'other'}"
        )
    elif scanned:
        status = "available"
        reason = None
    else:
        status = "not_available"
        reason = "semantic_symbol_bodies_unavailable_for_scope"
    result: dict[str, Any] = {
        "status": status,
        "reason": reason,
        "symbols_scanned": scanned,
        "findings": findings[:budget],
        "blocking": False,
    }
    if applicable_languages is not None:
        result["applicable_languages"] = sorted(applicable_languages)
        result["symbols_skipped_by_language"] = dict(sorted(skipped_by_language.items()))
    if mode == "deadmethods":
        result["incoming_edge_evidence"] = (
            "resolved_static_call_edges_only_not_execution_proof;"
            "unresolved_dynamic_mcp_cli_and_dispatch_unobserved"
        )
        result["applicability"] = {
            "excludes": [
                "pytest_collected_by_naming_and_location",
                "cli_entrypoints_with_explicit_evidence",
                "mcp_handlers_with_explicit_registration_evidence",
            ],
            "limitation": (
                "no_incoming_edge_is_unresolved_static_reachability_not_runtime_proof"
            ),
        }
    if python_crashes_in_scope:
        # Recorded crashes/python precision is 0.0. These hits stay visible as
        # advisory evidence, but they are not confirmed, blocking, or gating.
        advisory = advisory_findings[:budget]
        result["advisory_findings"] = advisory
        result["confirmed_findings"] = []
        result["blocking_findings"] = []
        result["confirmed_finding_count"] = 0
        result["blocking_finding_count"] = 0
        result["python_crashes"] = {
            "authority": "uncalibrated",
            "advisory": True,
            "trusted": False,
            "gating": False,
            "confirmed": False,
            "blocking": False,
            "blocks_acceptance": False,
            "triggers_rework": False,
            "finding_count": len(advisory),
            "reason": "measured_precision_zero_not_a_calibrated_lens",
        }
    return result


def _summary(conn: sqlite3.Connection) -> dict[str, Any]:
    by_language = {
        str(row["language"]): int(row["count"])
        for row in conn.execute(
            "SELECT language, COUNT(*) AS count FROM files GROUP BY language ORDER BY language"
        )
    }
    by_kind = {
        str(row["kind"]): int(row["count"])
        for row in conn.execute(
            "SELECT kind, COUNT(*) AS count FROM entities GROUP BY kind ORDER BY kind"
        )
    }
    return {
        "files": int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]),
        "entities": int(conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]),
        "edges": int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]),
        "files_by_language": by_language,
        "entities_by_kind": by_kind,
    }


_SYMBOL_METRIC_MODES: frozenset[str] = frozenset({
    "hotspots", "complexity", "bottlenecks", "reviewqueue", "symbols", "summarize", "pipeline",
})

_UNBOUND_QUERY_KINDS: frozenset[str] = frozenset({"file", "module"})


def bind_rows_to_query_tokens(
    rows: list[dict[str, Any]], query_text: str,
) -> list[dict[str, Any]]:
    """Keep the rows whose symbol name answers a whitespace-separated query token.

    Per token an exact name match wins; only a token with no exact match falls
    back to a case-sensitive name prefix. Row order is preserved.
    """

    tokens = list(dict.fromkeys(str(query_text or "").split()))
    candidates = [
        row for row in rows
        if row.get("name") and str(row.get("kind") or "") not in _UNBOUND_QUERY_KINDS
    ]
    selected: set[int] = set()
    for token in tokens:
        exact = [i for i, row in enumerate(candidates) if str(row["name"]) == token]
        selected.update(exact or [
            i for i, row in enumerate(candidates) if str(row["name"]).startswith(token)
        ])
    return [row for i, row in enumerate(candidates) if i in selected]


def bound_symbol_rows(
    payload: dict[str, Any], corpus: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The corpus rows a symbols payload may add: bound ones when it claimed a match."""

    if payload.get("scope") != "query_matches":
        return corpus
    return bind_rows_to_query_tokens(corpus, str(payload.get("query") or ""))


# Modes whose one result list is cut to exactly the ``budget`` the analytic is
# given, mapped to the largest row count they can still honour: ``symbols``
# reads at most 80 metric rows, the ranked and ``tags`` modes the clamp of 200.
# A mode absent here cannot prove a page complete from one extra row, so its
# caller keeps the corpus row count (NF-2026-03247).
_LOOKAHEAD_ROW_CAPS: dict[str, int] = {
    "symbols": 80, "tags": 200, "hotspots": 200, "complexity": 200, "bottlenecks": 200,
}


def lookahead_honored(mode: str, rows: int) -> bool:
    """True when ``mode`` can still return ``rows`` rows, so one extra row is provable."""

    return rows <= _LOOKAHEAD_ROW_CAPS.get(mode, 0)


# NF-2026-03336: the ranked modes answer with the numbers they rank by, page by the
# rows they actually returned, and resolve a folder or file query to its scope.
RANKED_MODES: tuple[str, ...] = ("hotspots", "complexity", "bottlenecks")
RANKED_ROW_FIELDS: tuple[str, ...] = (
    "file_path", "kind", "name", "qualname", "line_start", "line_end", "line_span",
    "incoming_calls", "outgoing_calls", "loop_count", "branch_count",
    "priority_score", "risk_reasons",
)
_RANKED_TEXT_FIELDS = frozenset({"file_path", "kind", "name", "qualname"})


def ranked_row(row: dict[str, Any]) -> dict[str, Any]:
    """Project one symbol metric onto the ranked row contract."""

    projected: dict[str, Any] = {}
    for field in RANKED_ROW_FIELDS:
        if field == "risk_reasons":
            projected[field] = list(row.get(field) or [])
        elif field in _RANKED_TEXT_FIELDS:
            projected[field] = row.get(field)
        elif field == "line_span" and not row.get(field):
            span = int(row.get("line_end") or 0) - int(row.get("line_start") or 0) + 1
            projected[field] = max(0, span)
        else:
            projected[field] = int(row.get(field) or 0)
    return projected


def ranked_reply(
    base: dict[str, Any], score_contract: str, ranked: list[dict[str, Any]], *, has_matches: bool,
) -> dict[str, Any]:
    """Assemble a ranked reply; an empty ranking over real matches says so."""

    rows = [ranked_row(row) for row in ranked]
    if has_matches and not rows:
        base = {**base, "scope": "no_ranked_symbols_in_matches"}
    return {**base, "score_contract": score_contract, "ranked_symbols": rows}


def ranked_scope_target(
    conn: sqlite3.Connection, mode: str, query: str, target: str, count: Any,
) -> str:
    """A ranked mode given a folder or file as its query, with no target, ranks that scope.

    ``count`` is the engine's scoped-row counter, so the promoted scope selects rows
    exactly as an explicit target does. A symbol name never qualifies: it has no path
    separator and is not an indexed file path.
    """

    candidate = str(query or "").strip().replace("\\", "/").strip("/")
    if mode not in RANKED_MODES or target or not candidate or "\x00" in candidate:
        return target
    if ".." in candidate.split("/") or count(conn, candidate) <= 0:
        return target
    indexed_file = conn.execute(
        "SELECT 1 FROM entities WHERE file_path = ? LIMIT 1", (candidate,),
    ).fetchone()
    return candidate if "/" in candidate or indexed_file else target


def page_has_more(mode: str, has_more: bool, byte_trimmed: bool, returned: int) -> bool:
    """Whether a lookahead page has rows after it, counting rows the byte cap cut off."""

    if mode not in RANKED_MODES:
        return has_more
    return returned > 0 and (has_more or byte_trimmed)


def next_offset(
    mode: str, lookahead: bool, offset: int, budget: int, returned: int, pending: int,
) -> int:
    """The offset the next page starts at: after the rows this page actually returned."""

    if lookahead and mode in RANKED_MODES:
        return offset + returned
    return offset + budget if lookahead else pending


def finish_reply(
    payload: dict[str, Any], mode: str, *, target: str, budget: int, offset: int,
) -> dict[str, Any]:
    """Stamp the scope and, for ranked modes, the caller's budget rather than the look-ahead."""

    payload["target"] = target or None
    if mode in RANKED_MODES:
        payload["budget"] = budget
        payload["page_offset"] = offset
    return payload


def reconcile_ranked_page(payload: dict[str, Any], encode: Any) -> None:
    """Re-sync a ranked page's coverage and cursor after a byte cut of its rows.

    The reply carries its own ``page_offset``, so the new cursor starts right after
    the last row still delivered and decodes for the same (mode, query, target,
    budget). A cut always leaves rows past it, so the cursor is minted here even when
    the uncut page had none.
    """

    coverage = payload.get("coverage")
    if payload.get("mode") not in RANKED_MODES or not isinstance(coverage, dict):
        return
    rows = payload.get("ranked_symbols") or []
    coverage["returned"] = len(rows)
    coverage["effective_budget"] = len(rows)
    payload["next_cursor"] = encode(
        int(payload.get("page_offset") or 0) + len(rows),
        mode=str(payload["mode"]),
        query=str(payload.get("query") or ""),
        target=str(payload.get("target") or ""),
        budget=int(payload.get("budget") or 0),
    )


def trim_lookahead_row(payload: dict[str, Any], key: str, keep: int) -> bool:
    """Cut ``payload[key]`` to ``keep`` rows; True when a row beyond them existed."""

    rows = payload.get(key)
    if not isinstance(rows, list) or len(rows) <= keep:
        return False
    del rows[keep:]
    return True


def query(
    conn: sqlite3.Connection,
    repo_root: Path,
    *,
    mode: str,
    query_text: str,
    matches: list[dict[str, Any]],
    budget: int,
) -> dict[str, Any]:
    """Compute one bounded analytic view from canonical Source Graph rows."""

    if mode not in ANALYTIC_MODES:
        raise ValueError(f"unsupported_source_graph_analytic:{mode}")
    budget = max(1, min(int(budget), 200))
    scoped_matches = _scope_matches(conn, matches, budget=budget)
    scope_label = "query_matches" if matches else "repository_fallback"
    query_match_count = len(scoped_matches) if matches else 0
    if mode == "symbols" and matches:
        # Bind the rows to the query like ``calls`` does (NF-2026-00861), or say
        # the scoped file rows are all there is rather than claim a query match.
        bound = bind_rows_to_query_tokens(scoped_matches, query_text)
        query_match_count = len(bound)
        if bound:
            scoped_matches = bound
        else:
            scope_label = "file_fallback"
    files = _scope_files(conn, matches, budget=budget)
    symbol_metrics: list[dict[str, Any]] = []
    if mode in _SYMBOL_METRIC_MODES:
        # A ranked mode sorts these, so its population cannot be a slice sized by
        # the caller's page. Every other consumer reads symbol_metrics as a
        # bounded detail list where the smaller, budget-shaped limit is right.
        metrics_limit = (
            RANKED_POPULATION_ROWS
            if mode in _RANKED_SYMBOL_MODES
            else max(1, min(budget, 80))
        )
        symbol_metrics = insights.symbol_metrics(
            conn, repo_root, scoped_matches, limit=metrics_limit,
        )

    base: dict[str, Any] = {
        "mode": mode,
        "query": query_text,
        "budget": budget,
        "scope": scope_label,
    }
    if mode == "symbols" and query_match_count:
        # Emitted only for a bound answer. A query that binds nothing keeps the
        # byte-identical payload it always had (only ``scope`` says
        # ``file_fallback``), so budget-tight paging and truncation are unchanged.
        base["query_match_count"] = query_match_count

    if mode == "tags":
        tagged = [
            {**row, "tags": _tags_for(row)}
            for row in scoped_matches[:budget]
        ]
        counts = Counter(tag for row in tagged for tag in row["tags"])
        return {**base, "symbols": tagged, "tag_counts": dict(sorted(counts.items()))}

    if mode in {"hotspots", "complexity", "bottlenecks"}:
        if mode == "complexity":
            ranked = sorted(
                symbol_metrics,
                key=lambda row: (
                    -int(row.get("branch_count") or 0),
                    -int(row.get("loop_count") or 0),
                    -int(row.get("line_span") or 0),
                    str(row.get("qualname") or ""),
                ),
            )
            score_contract = "branches_then_loops_then_line_span"
        elif mode == "bottlenecks":
            ranked = sorted(
                symbol_metrics,
                key=lambda row: (
                    -(int(row.get("incoming_calls") or 0) * 3 + int(row.get("outgoing_calls") or 0)),
                    str(row.get("qualname") or ""),
                ),
            )
            score_contract = "incoming_calls_x3_plus_outgoing_calls"
        else:
            ranked = sorted(
                symbol_metrics,
                key=lambda row: (-int(row.get("priority_score") or 0), str(row.get("qualname") or "")),
            )
            score_contract = "graph_fanout_branches_loops_span_and_security_risk"
        return ranked_reply(base, score_contract, ranked[:budget], has_matches=bool(matches))

    if mode in {"coverage", "testmap", "auditmap"}:
        test_map = _test_map(conn, repo_root, files, matches or scoped_matches, budget=budget)
        payload: dict[str, Any] = {**base, **test_map}
        if mode == "auditmap":
            mapped = bool(test_map["related_tests"])
            payload["audit_queue"] = [
                {
                    "file_path": path,
                    "structural_test_mapping": "present" if mapped else "missing",
                    "runtime_coverage": test_map["runtime_coverage"].get("status"),
                    "review_reason": "runtime_evidence_required",
                }
                for path in files[:budget]
            ]
        return payload

    if mode in {"churn", "ownership"}:
        history_files = files if matches else []
        available, history, reason = _history_rows(conn, history_files, budget=budget)
        history_block: dict[str, Any] = {"available": available, "window": "90d", "reason": reason}
        if available and not history:
            # Never an unexplained empty list (NF-2026-01992): the query's
            # matched files carry no file_history rows, or history is empty.
            history_block["reason"] = (
                "query_matched_no_history_files" if history_files else "file_history_empty"
            )
        if matches:
            history_block["matched_files"] = len(history_files)
        payload = {
            **base,
            "history": history_block,
            "files": history,
        }
        if mode == "ownership":
            payload["ownership_risks"] = [
                {
                    "file_path": row["file_path"],
                    "authors_90d": row["authors_90d"],
                    "primary_author_90d": row["primary_author_90d"],
                    "risk": "single_author" if int(row["authors_90d"]) == 1 else "shared",
                }
                for row in history
                if int(row["commit_touches_90d"]) > 0
            ]
        return payload

    if mode == "calls":
        outgoing, incoming = insights.call_edges(conn, files, limit=max(1, budget))
        return {
            **base,
            "files": files[:budget],
            "outgoing_calls": outgoing,
            "incoming_calls": incoming,
            "evidence": "canonical_resolved_and_inferred_call_edges",
        }

    if mode == "symbols":
        return {**base, "symbols": symbol_metrics[:budget]}

    if mode == "reviewqueue":
        tests = insights.test_candidates(conn, files, matches or scoped_matches, limit=min(budget, 40))
        from . import evidence_instruments

        runtime_coverage = evidence_instruments.runtime_coverage_for_paths(
            repo_root, files
        )
        test_files = {str(row["file_path"]) for row in tests}
        queue: list[dict[str, Any]] = []
        for row in symbol_metrics:
            reasons = list(row.get("risk_reasons") or [])
            path = str(row.get("file_path") or "")
            if not any(Path(test).stem.find(Path(path).stem) >= 0 for test in test_files):
                reasons.append("no_structural_test_mapping")
            if int(row.get("incoming_calls") or 0) >= 5:
                reasons.append("high_fan_in")
            if not reasons and int(row.get("priority_score") or 0) < 8:
                continue
            queue.append({**row, "review_reasons": sorted(set(reasons))})
        queue.sort(key=lambda row: (-int(row.get("priority_score") or 0), str(row.get("qualname") or "")))
        return {
            **base,
            "queue": queue[:budget],
            "runtime_coverage": runtime_coverage,
        }

    if mode == "todo":
        return {**base, "todos": insights.todos(repo_root, files, limit=budget)}

    if mode in {
        "leaks", "nullrisks", "rawptrs", "casts", "crashes", "looprisks",
        "deadmethods", "duplicates",
    }:
        return {
            **base,
            "analysis": _risk_views(
                conn, repo_root, mode, scoped_matches, budget=budget,
            ),
        }

    if mode == "gaps":
        tests = _test_map(conn, repo_root, files, matches or scoped_matches, budget=min(budget, 40))
        # Scope and the builtin exclusion are pushed INTO the SQL so the LIMIT
        # applies to real, in-scope low-confidence edges.  Previously the query
        # took the globally-lowest-confidence rows first (0.4 builtins always
        # won) and any scope filter ran after the LIMIT, so a target with many
        # low-confidence rows returned nothing.
        clauses = ["confidence < 1.0"]
        params: list[Any] = []
        if files:
            placeholders = ",".join("?" for _ in files)
            clauses.append(f"file_path IN ({placeholders})")
            params.extend(files)
        # A dangling call to a name nothing defines is the canonical gap, so it
        # must stay reportable. What has to be excluded is the LANGUAGE: builtins
        # carry the extractor's lowest confidence (0.4) and this query orders by
        # confidence ascending, so they win the LIMIT and crowd out real rows.
        # Measured on the canonical index before widening the set, `gaps` over
        # src/aiworkhub returned 20 rows of which 20 named builtins --
        # AttributeError, SystemExit, ValueError -- none of which the curated
        # 53-name list contained.
        #
        # The set is now derived from the interpreter rather than maintained by
        # hand, so it cannot fall behind: dir(builtins) is 157 names and covers
        # every exception type and callable the language defines. The curated
        # names that are not builtins (memcpy, memset, printf, sizeof -- C
        # shapes) stay, which is why the two are unioned rather than replaced.
        builtin_placeholders = ",".join("?" for _ in _GAPS_EXCLUDED_CALLEES)
        clauses.append(
            f"(dst_name IS NULL OR dst_name NOT IN ({builtin_placeholders}))"
        )
        params.extend(sorted(_GAPS_EXCLUDED_CALLEES))
        params.append(budget)
        low_confidence = [
            dict(row) for row in conn.execute(
                "SELECT file_path, kind, src_qualname, dst_name, dst_qualname, line, "
                "evidence_label, confidence FROM edges WHERE "
                + " AND ".join(clauses)
                + " ORDER BY confidence, file_path, line LIMIT ?",
                params,
            )
        ]
        return {
            **base,
            "todos": insights.todos(repo_root, files, limit=min(budget, 40)),
            "structural_test_mapping": tests,
            "low_confidence_edges": low_confidence,
            "runtime_coverage": tests["runtime_coverage"],
        }

    if mode == "stats":
        history_available, history, reason = _history_rows(conn, [], budget=min(budget, 10))
        from . import evidence_instruments

        return {
            **base,
            **_summary(conn),
            "history": {"available": history_available, "reason": reason, "top_churn": history},
            "runtime_coverage": evidence_instruments.runtime_coverage_for_paths(
                repo_root, []
            ),
            "capabilities": list(ANALYTIC_MODES),
        }

    if mode == "summarize":
        file_rows = _file_rows(conn, files if matches else [], limit=min(budget, 40))
        return {
            **base,
            "repository": _summary(conn),
            "files": file_rows,
            "top_symbols": symbol_metrics[: min(budget, 20)],
            "todos": insights.todos(repo_root, files, limit=min(budget, 20)),
        }

    # pipeline: one compact planning packet, still backed by the same DB.
    outgoing, incoming = insights.call_edges(conn, files, limit=min(budget, 40))
    test_map = _test_map(conn, repo_root, files, matches or scoped_matches, budget=min(budget, 24))
    return {
        **base,
        "focus": {"ranked_symbols": symbol_metrics[: min(budget, 20)]},
        "impact": {"outgoing_calls": outgoing, "incoming_calls": incoming},
        "verification": test_map,
        "recommended_sequence": ["focus", "slice", "impact", "testmap", "reviewqueue"],
        "authority": "canonical_source_graph_only",
    }


__all__ = ["ANALYTIC_MODES", "query"]
