"""Cross-file edge resolution, extracted from ``source_graph``.

NF-2026-02651: ``source_graph.py`` sat within 86 lines of the module size
ratchet.  The lexical-language resolver (``_resolve_cpp_cross_file_edges``)
and the Python imported-name resolvers moved here with their private helpers.
The bodies are byte-for-byte what they were in ``source_graph``; the only
addition is the seam preamble below.

Module level collaborators are re-bound from the ``source_graph`` module object
on entry rather than imported here, for two reasons: ``source_graph`` imports
this module (a top-level import back would be a cycle), and the test suite
monkeypatches ``source_graph`` names, so a name captured at import time would
leave those patches pointing at code the moved bodies no longer call --
silently, with the tests still green.  Sibling moved helpers are re-bound the
same way, so a patch of ``source_graph._indexed_python_source`` still reaches
the moved callers.

The two wall-clock constants below are default arguments, which Python
evaluates at import time, before any seam could run; they live here and
``source_graph`` re-imports them so there is one definition.
"""

from __future__ import annotations

import functools
import time
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    # ``re`` is a seam name (``_SELF_CALL_RE`` reads it from ``source_graph`` on
    # entry), so it is imported for annotations only, never bound at runtime.
    import re
    import sqlite3
    from pathlib import Path

__all__ = [
    "CROSS_FILE_RESOLUTION_STALL_SECONDS",
    "CROSS_FILE_RESOLUTION_WALL_CLOCK_CAP_SECONDS",
    "INDEXED_PYTHON_SOURCE_SEAM_NAMES",
    "MOVED_NAMES",
    "PYTHON_DOTTED_CALLS_SEAM_NAMES",
    "PYTHON_IMPORTED_MEMBER_ACCESSES_SEAM_NAMES",
    "RESOLVE_CPP_CROSS_FILE_EDGES_SEAM_NAMES",
    "RESOLVE_PYTHON_IMPORTED_CALLS_SEAM_NAMES",
    "RESOLVE_PYTHON_IMPORTED_REFERENCES_SEAM_NAMES",
    "RESOLVE_PYTHON_SELF_METHOD_CALLS_SEAM_NAMES",
    "SELF_CALL_RE_SEAM_NAMES",
]

CROSS_FILE_RESOLUTION_WALL_CLOCK_CAP_SECONDS = 1800.0
CROSS_FILE_RESOLUTION_STALL_SECONDS = 300.0

# Every public/private name this module defines that ``source_graph`` re-binds.
MOVED_NAMES: tuple[str, ...] = (
    "_SELF_CALL_RE",
    "_indexed_python_source",
    "_python_dotted_calls",
    "_python_imported_member_accesses",
    "_python_owner_class",
    "_resolve_cpp_cross_file_edges",
    "_resolve_python_imported_calls",
    "_resolve_python_imported_references",
    "_resolve_python_self_method_calls",
)

# Each tuple is the complete runtime free-name set of the function body on
# ``source_graph``.  ``sqlite3``/``Path``/``Any``/``Callable`` appear in
# annotations, which are never evaluated, and ``time`` only in a default
# argument; none of those is re-bound.
RESOLVE_CPP_CROSS_FILE_EDGES_SEAM_NAMES: tuple[str, ...] = (
    "_CrossFileResolutionProgress",
    "_LEXICAL_TARGET_KINDS_SQL",
    "_normalized_candidate_file",
    "_normalized_import_matches_file",
    "_normalized_import_target",
    "_resolution_languages_compatible",
    "json",
    "sgast",
)
PYTHON_DOTTED_CALLS_SEAM_NAMES: tuple[str, ...] = ("_PYTHON_DOTTED_CALL_RE",)
PYTHON_IMPORTED_MEMBER_ACCESSES_SEAM_NAMES: tuple[str, ...] = (
    "PYTHON_IMPORT_REPARSE_MAX_DEPTH",
    "PYTHON_IMPORT_REPARSE_MAX_NODES",
    "PYTHON_IMPORT_REPARSE_MAX_SOURCE_CHARS",
    "PYTHON_IMPORT_REPARSE_MAX_TOKENS",
    "ast",
    "io",
    "tokenize",
)
INDEXED_PYTHON_SOURCE_SEAM_NAMES: tuple[str, ...] = (
    "Path",
    "SourceGraphError",
    "_open_authenticated_regular_file_snapshot",
    "_validate_single_file_path",
)
RESOLVE_PYTHON_IMPORTED_REFERENCES_SEAM_NAMES: tuple[str, ...] = (
    "_import_target_matches_file",
    "_indexed_python_source",
    "_python_imported_member_accesses",
    "json",
    "sgast",
)
RESOLVE_PYTHON_IMPORTED_CALLS_SEAM_NAMES: tuple[str, ...] = (
    "_indexed_python_source",
    "_normalized_candidate_file",
    "_normalized_import_target",
    "_python_imported_member_accesses",
    "json",
    "sgast",
    "sgsi",
)
SELF_CALL_RE_SEAM_NAMES: tuple[str, ...] = ("re",)
RESOLVE_PYTHON_SELF_METHOD_CALLS_SEAM_NAMES: tuple[str, ...] = (
    "_SELF_CALL_RE",
    "_python_owner_class",
    "json",
    "sgast",
)


def _resolve_cpp_cross_file_edges(
    conn: sqlite3.Connection,
    *,
    changed_files: set[str] | None = None,
    affected_names: set[str] | None = None,
    wall_clock_cap_seconds: float = CROSS_FILE_RESOLUTION_WALL_CLOCK_CAP_SECONDS,
    stall_seconds: float = CROSS_FILE_RESOLUTION_STALL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Resolve lexical-language targets only with unique bounded evidence.

    Lexical extraction proves that call syntax exists but not which overload or
    translation unit owns the callee.  A unique canonical entity name is safe
    to bind as inferred evidence. When a name is globally ambiguous, an exact
    import/include-to-file match may disambiguate one candidate. Zero or
    multiple candidates remain visibly unresolved.

    ``changed_files=None`` recomputes every lexical edge (full build). Otherwise
    only edges owned by a changed file, or whose ``dst_name`` is an entity name
    added/removed/renamed by this build (``affected_names``), are reset and
    re-resolved: nothing else can change a name's candidate count or an
    import match, so the result equals a full recompute. Both sets empty means
    no UPDATE at all. Verified for NF-2026-02061: the same ``scope_sql`` bounds
    the reset UPDATE and both unresolved-edge SELECTs, so an incremental build
    already reads only the changed files' edges plus edges aimed at affected
    names; the hours-long runs were the per-edge import matching, not scope.

    Progress is published through :func:`cross_file_resolution_heartbeat`
    (edges processed/resolved, files processed). The run aborts with
    :class:`SourceGraphResolutionAbortedError` and a recorded reason when no
    edge completes within ``stall_seconds`` or the run exceeds
    ``wall_clock_cap_seconds`` -- never after a fixed number of steps.

    JavaScript and TypeScript calls are excluded. A member call such as
    ``document.createElement`` shares ``dst_name`` with a helper, so a
    repo-wide unique name would fabricate that edge. The extractor and
    ``_resolve_javascript_same_file_calls`` own those calls.
    """
    # Seam preamble: ``RESOLVE_CPP_CROSS_FILE_EDGES_SEAM_NAMES``, asserted
    # against the body by ``test_source_graph_extraction_seams_nf02651.py``.
    from . import source_graph as _sg

    _CrossFileResolutionProgress = _sg._CrossFileResolutionProgress
    _LEXICAL_TARGET_KINDS_SQL = _sg._LEXICAL_TARGET_KINDS_SQL
    _normalized_candidate_file = _sg._normalized_candidate_file
    _normalized_import_matches_file = _sg._normalized_import_matches_file
    _normalized_import_target = _sg._normalized_import_target
    _resolution_languages_compatible = _sg._resolution_languages_compatible
    json = _sg.json
    sgast = _sg.sgast

    resolvable_extractors: tuple[str, ...] = (
        sgast.CPP_LEXICAL_EXTRACTOR_ID,
        sgast.POLYGLOT_LEXICAL_EXTRACTOR_ID,
        sgast.TREE_SITTER_JS_TS_EXTRACTOR_ID,
    )
    placeholders = ",".join("?" for _ in resolvable_extractors)
    scope_sql = ""
    if changed_files is not None:
        if not changed_files and not affected_names:
            return 0
        scope_sql = (
            "AND (e.file_path IN (SELECT value FROM json_each(?)) "
            "OR e.dst_name IN (SELECT value FROM json_each(?))) "
        )
        resolvable_extractors += (
            json.dumps(sorted(changed_files)),
            json.dumps(sorted(affected_names or ())),
        )
    js_calls = (
        "AND NOT (kind='calls' AND file_path IN ("
        "SELECT file_path FROM files WHERE language IN ('javascript', 'typescript'))) "
    )
    conn.execute(
        f"UPDATE edges SET dst_qualname=NULL WHERE id IN (SELECT e.id FROM edges e "
        f"WHERE e.extractor IN ({placeholders}) "
        f"AND e.kind IN ('calls','inherits') {scope_sql}) {js_calls}",
        resolvable_extractors,
    )
    resolved = 0
    progress = _CrossFileResolutionProgress(
        scope="full" if changed_files is None else "incremental",
        wall_clock_cap_seconds=wall_clock_cap_seconds,
        stall_seconds=stall_seconds,
        clock=clock,
    )
    # Unary ``+``, here and on every query narrowed to files or names: the index
    # has no planner statistics, so SQLite would take ``dst_qualname IS NULL``
    # (or ``kind=``), which matches most of the repository, over the narrow term.
    unresolved_with_language = conn.execute(
        f"SELECT e.id, e.file_path, e.dst_name, f.language FROM edges e "
        "JOIN files f ON f.file_path=e.file_path "
        f"WHERE e.extractor IN ({placeholders}) "
        "AND e.kind IN ('calls','inherits') AND +e.dst_qualname IS NULL "
        "AND NOT (e.kind='calls' AND f.language IN ('javascript', 'typescript')) "
        f"{scope_sql}ORDER BY e.id",
        resolvable_extractors,
    ).fetchall()
    progress.begin_phase("unique_name", len(unresolved_with_language))
    candidates_by_language_and_name: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for edge in unresolved_with_language:
        source_language = str(edge["language"])
        name = str(edge["dst_name"])
        key = (source_language, name)
        if key not in candidates_by_language_and_name:
            candidates = conn.execute(
                "SELECT e.file_path, e.qualname, f.language FROM entities e "
                "JOIN files f ON f.file_path=e.file_path WHERE e.name=? AND "
                f"e.kind IN ({_LEXICAL_TARGET_KINDS_SQL}) "
                "ORDER BY e.file_path, e.qualname",
                (name,),
            ).fetchall()
            candidates_by_language_and_name[key] = [
                candidate for candidate in candidates
                if _resolution_languages_compatible(
                    source_language, str(candidate["language"])
                )
            ]
        candidates = candidates_by_language_and_name[key]
        if len(candidates) != 1:
            progress.step(str(edge["file_path"]), 0)
            continue
        cur = conn.execute(
            "UPDATE edges SET dst_qualname=? WHERE id=? AND dst_qualname IS NULL",
            (candidates[0]["qualname"], edge["id"]),
        )
        bound = int(cur.rowcount or 0)
        resolved += bound
        progress.step(str(edge["file_path"]), bound)

    # Second pass: imported-file evidence can safely narrow a globally
    # ambiguous short name. This remains INFERRED authority; the resolver only
    # fills the canonical target identity already carried by the edge.
    unresolved = conn.execute(
        f"SELECT e.id, e.file_path, e.dst_name, f.language FROM edges e "
        "JOIN files f ON f.file_path=e.file_path "
        f"WHERE e.extractor IN ({placeholders}) "
        "AND e.kind IN ('calls','inherits') AND +e.dst_qualname IS NULL "
        "AND NOT (e.kind='calls' AND f.language IN ('javascript', 'typescript')) "
        f"{scope_sql}ORDER BY e.id",
        resolvable_extractors,
    ).fetchall()
    progress.begin_phase("import_disambiguation", len(unresolved))
    # NF-2026-02061: every import target is normalized once per file and every
    # candidate path once (``_normalized_*`` are LRU-cached pure functions), the
    # "does any import of this file name that candidate file" answer once per
    # (file, candidate file) pair, and the final verdict once per
    # (file, language, name). Duplicate or identity-free import targets cannot
    # change ``any(...)``, so they are dropped from the per-file tuple. The
    # UPDATE order (``ORDER BY e.id``) and every verdict equal the former
    # edges x candidates x imports pathlib loop.
    imports_by_file: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {}
    candidates_by_name: dict[tuple[str, str], list[sqlite3.Row]] = {}
    import_match_by_pair: dict[tuple[str, str], bool] = {}
    verdict_by_file_and_name: dict[tuple[str, str, str], Any] = {}
    for edge in unresolved:
        file_path = str(edge["file_path"])
        if file_path not in imports_by_file:
            import_forms = (
                _normalized_import_target(str(row["dst_name"]))
                for row in conn.execute(
                    "SELECT dst_name FROM edges WHERE file_path=? AND kind='imports' "
                    "ORDER BY id",
                    (file_path,),
                )
            )
            imports_by_file[file_path] = tuple(
                dict.fromkeys(form for form in import_forms if form is not None)
            )
        imports = imports_by_file[file_path]
        if not imports:
            progress.step(file_path, 0)
            continue
        name = str(edge["dst_name"])
        source_language = str(edge["language"])
        verdict_key = (file_path, source_language, name)
        if verdict_key in verdict_by_file_and_name:
            target_qualname = verdict_by_file_and_name[verdict_key]
        else:
            candidate_key = (source_language, name)
            if candidate_key not in candidates_by_name:
                rows = conn.execute(
                    "SELECT e.file_path, e.qualname, f.language FROM entities e "
                    "JOIN files f ON f.file_path=e.file_path WHERE e.name=? AND "
                    f"e.kind IN ({_LEXICAL_TARGET_KINDS_SQL}) "
                    "ORDER BY e.file_path, e.qualname",
                    (name,),
                ).fetchall()
                candidates_by_name[candidate_key] = [
                    row for row in rows
                    if _resolution_languages_compatible(
                        source_language, str(row["language"])
                    )
                ]
            matched: list[sqlite3.Row] = []
            for row in candidates_by_name[candidate_key]:
                candidate_file = str(row["file_path"])
                pair = (file_path, candidate_file)
                hit = import_match_by_pair.get(pair)
                if hit is None:
                    file_form = _normalized_candidate_file(candidate_file)
                    hit = file_form is not None and any(
                        _normalized_import_matches_file(form, file_form)
                        for form in imports
                    )
                    import_match_by_pair[pair] = hit
                if hit:
                    matched.append(row)
                    if len(matched) > 1:
                        # Only a unique match binds; a second one settles it.
                        break
            target_qualname = matched[0]["qualname"] if len(matched) == 1 else None
            verdict_by_file_and_name[verdict_key] = target_qualname
        if target_qualname is None:
            progress.step(file_path, 0)
            continue
        cur = conn.execute(
            "UPDATE edges SET dst_qualname=? WHERE id=? AND dst_qualname IS NULL",
            (target_qualname, edge["id"]),
        )
        bound = int(cur.rowcount or 0)
        resolved += bound
        progress.step(file_path, bound)
    progress.finish()
    return resolved


def _python_dotted_calls(source_line: str) -> tuple[tuple[str, ...], ...]:
    # Seam preamble: ``PYTHON_DOTTED_CALLS_SEAM_NAMES``.
    from . import source_graph as _sg

    _PYTHON_DOTTED_CALL_RE = _sg._PYTHON_DOTTED_CALL_RE

    return tuple(
        tuple(part.strip() for part in match.group(1).split("."))
        for match in _PYTHON_DOTTED_CALL_RE.finditer(source_line)
    )


def _python_imported_member_accesses(
    source: str,
) -> dict[tuple[object, ...], frozenset[str]]:
    """Return lexically proven module targets for ``alias.member`` accesses."""
    # Seam preamble: ``PYTHON_IMPORTED_MEMBER_ACCESSES_SEAM_NAMES``.
    from . import source_graph as _sg

    PYTHON_IMPORT_REPARSE_MAX_DEPTH = _sg.PYTHON_IMPORT_REPARSE_MAX_DEPTH
    PYTHON_IMPORT_REPARSE_MAX_NODES = _sg.PYTHON_IMPORT_REPARSE_MAX_NODES
    PYTHON_IMPORT_REPARSE_MAX_SOURCE_CHARS = _sg.PYTHON_IMPORT_REPARSE_MAX_SOURCE_CHARS
    PYTHON_IMPORT_REPARSE_MAX_TOKENS = _sg.PYTHON_IMPORT_REPARSE_MAX_TOKENS
    ast = _sg.ast
    io = _sg.io
    tokenize = _sg.tokenize

    # A Python code point occupies at most four UTF-8 bytes, so this character
    # ceiling also keeps reparsed source substantially below the authenticated
    # 64 MiB read limit without allocating a second encoded copy.
    if len(source) > PYTHON_IMPORT_REPARSE_MAX_SOURCE_CHARS:
        return {}
    try:
        token_count = 0
        for _token in tokenize.generate_tokens(io.StringIO(source).readline):
            token_count += 1
            if token_count > PYTHON_IMPORT_REPARSE_MAX_TOKENS:
                return {}
        tree = ast.parse(source)
        pending: list[tuple[ast.AST, int]] = [(tree, 0)]
        visited = 0
        while pending:
            node, depth = pending.pop()
            visited += 1
            if (
                visited > PYTHON_IMPORT_REPARSE_MAX_NODES
                or depth > PYTHON_IMPORT_REPARSE_MAX_DEPTH
            ):
                return {}
            pending.extend(
                (child, depth + 1) for child in ast.iter_child_nodes(node)
            )
    except (SyntaxError, tokenize.TokenError, RecursionError, MemoryError):
        return {}
    found: dict[tuple[object, ...], set[str]] = {}

    _nested_scopes = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.ClassDef,
        ast.Lambda,
        ast.ListComp,
        ast.SetComp,
        ast.DictComp,
        ast.GeneratorExp,
    )

    def assigned_names(node: ast.AST) -> set[str]:
        return {
            child.id
            for child in ast.walk(node)
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del))
        }

    def scope_declarations(node: ast.AST) -> set[str]:
        names: set[str] = set()

        def collect(child: ast.AST) -> None:
            if child is not node and isinstance(child, _nested_scopes):
                return
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                names.update(child.names)
                return
            for nested in ast.iter_child_nodes(child):
                collect(nested)

        collect(node)
        return names

    def bound_names(node: ast.AST) -> set[str]:
        names: set[str] = set()

        def collect(child: ast.AST) -> None:
            if child is not node and isinstance(child, _nested_scopes):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(child.name)
                return
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                names.add(child.id)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                names.update(alias.asname or alias.name.split(".")[0] for alias in child.names)
            for nested in ast.iter_child_nodes(child):
                collect(nested)

        collect(node)
        return names - scope_declarations(node)

    def merge_envs(
        env: dict[str, str | None],
        paths: list[dict[str, str | None]],
    ) -> None:
        if not paths:
            return
        keys = set().union(*(path.keys() for path in paths))
        env.clear()
        for name in keys:
            values = [path.get(name) for path in paths]
            first = values[0]
            env[name] = first if first is not None and all(value == first for value in values) else None

    def invalidate(target: ast.AST | None, env: dict[str, str | None]) -> None:
        if target is not None:
            for name in assigned_names(target):
                env[name] = None

    def expression(
        node: ast.AST | None,
        env: dict[str, str | None],
        *,
        lexical_env: dict[str, str | None] | None = None,
        call_func: bool = False,
    ) -> None:
        if node is None:
            return
        nested_parent = lexical_env if lexical_env is not None else env
        if isinstance(node, ast.Lambda):
            for item in (*node.args.defaults, *node.args.kw_defaults):
                expression(item, env, lexical_env=nested_parent)
            child_env = dict(nested_parent)
            arguments = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            for argument in arguments:
                child_env[argument.arg] = None
            if node.args.vararg:
                child_env[node.args.vararg.arg] = None
            if node.args.kwarg:
                child_env[node.args.kwarg.arg] = None
            expression(node.body, child_env)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            if not node.generators:
                return
            expression(node.generators[0].iter, env, lexical_env=nested_parent)
            child_env = dict(nested_parent)
            for index, generator in enumerate(node.generators):
                if index:
                    expression(generator.iter, child_env)
                invalidate(generator.target, child_env)
                for condition in generator.ifs:
                    expression(condition, child_env)
            if isinstance(node, ast.DictComp):
                expression(node.key, child_env)
                expression(node.value, child_env)
            else:
                expression(node.elt, child_env)
            return
        if isinstance(node, ast.NamedExpr):
            expression(node.value, env, lexical_env=nested_parent)
            invalidate(node.target, env)
            return
        if isinstance(node, ast.Call):
            expression(node.func, env, lexical_env=nested_parent, call_func=True)
            for argument in (*node.args, *(keyword.value for keyword in node.keywords)):
                expression(argument, env, lexical_env=nested_parent)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and call_func:
            target = env.get(node.id)
            if target is not None:
                key = ("calls", int(node.lineno), int(node.col_offset), node.id, "")
                found.setdefault(key, set()).add(target)
                found.setdefault((key[0], key[1], key[3]), set()).add(target)
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and isinstance(node.value, ast.Name)
        ):
            target = env.get(node.value.id)
            if target is not None:
                key = (
                    "calls" if call_func else "references",
                    int(node.lineno),
                    int(node.col_offset),
                    node.attr,
                    node.value.id,
                )
                found.setdefault(key, set()).add(target)
                found.setdefault((key[0], key[1], key[3]), set()).add(target)
                if call_func:
                    reference_key = (
                        "references",
                        int(node.lineno),
                        int(node.col_offset),
                        node.attr,
                        node.value.id,
                    )
                    found.setdefault(reference_key, set()).add(target)
                    found.setdefault(
                        (reference_key[0], reference_key[1], reference_key[3]), set()
                    ).add(target)
        for child in ast.iter_child_nodes(node):
            expression(child, env, lexical_env=nested_parent)

    def block(
        statements: list[ast.stmt],
        env: dict[str, str | None],
        *,
        lexical_env: dict[str, str | None] | None = None,
    ) -> None:
        nested_parent = lexical_env if lexical_env is not None else env
        for statement in statements:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for item in statement.decorator_list:
                    expression(item, env, lexical_env=nested_parent)
                for item in (*statement.args.defaults, *statement.args.kw_defaults):
                    expression(item, env, lexical_env=nested_parent)
                arguments = (
                    *statement.args.posonlyargs,
                    *statement.args.args,
                    *statement.args.kwonlyargs,
                )
                annotations = [
                    argument.annotation
                    for argument in arguments
                    if argument.annotation is not None
                ]
                if statement.args.vararg and statement.args.vararg.annotation is not None:
                    annotations.append(statement.args.vararg.annotation)
                if statement.args.kwarg and statement.args.kwarg.annotation is not None:
                    annotations.append(statement.args.kwarg.annotation)
                if statement.returns is not None:
                    annotations.append(statement.returns)
                for item in annotations:
                    expression(item, env, lexical_env=nested_parent)
                child_env = dict(nested_parent)
                for name in bound_names(statement):
                    child_env[name] = None
                for argument in arguments:
                    child_env[argument.arg] = None
                if statement.args.vararg:
                    child_env[statement.args.vararg.arg] = None
                if statement.args.kwarg:
                    child_env[statement.args.kwarg.arg] = None
                block(statement.body, child_env)
                env[statement.name] = None
                continue
            if isinstance(statement, ast.ClassDef):
                for item in (*statement.decorator_list, *statement.bases):
                    expression(item, env, lexical_env=nested_parent)
                class_env = dict(nested_parent)
                block(statement.body, class_env, lexical_env=nested_parent)
                env[statement.name] = None
                continue
            if isinstance(statement, ast.Import):
                for alias in statement.names:
                    local = alias.asname or alias.name.split(".")[0]
                    env[local] = alias.name if alias.asname else alias.name.split(".")[0]
                continue
            if isinstance(statement, ast.ImportFrom):
                for alias in statement.names:
                    module = f"{'.' * statement.level}{statement.module or ''}"
                    env[alias.asname or alias.name] = f"{module}.{alias.name}"
                continue
            if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                expression(getattr(statement, "value", None), env, lexical_env=nested_parent)
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                for target in targets:
                    invalidate(target, env)
                continue
            if isinstance(statement, ast.Delete):
                for target in statement.targets:
                    expression(target, env, lexical_env=nested_parent)
                    invalidate(target, env)
                continue
            if isinstance(statement, (ast.With, ast.AsyncWith)):
                for item in statement.items:
                    expression(item.context_expr, env, lexical_env=nested_parent)
                    invalidate(item.optional_vars, env)
                block(statement.body, env, lexical_env=lexical_env)
                continue
            if isinstance(statement, ast.If):
                expression(statement.test, env, lexical_env=nested_parent)
                body_env = dict(env)
                else_env = dict(env)
                block(statement.body, body_env, lexical_env=lexical_env)
                block(statement.orelse, else_env, lexical_env=lexical_env)
                merge_envs(env, [body_env, else_env])
                continue
            if isinstance(statement, ast.While):
                expression(statement.test, env, lexical_env=nested_parent)
                zero_env = dict(env)
                body_env = dict(env)
                block(statement.body, body_env, lexical_env=lexical_env)
                else_env: dict[str, str | None] = {}
                merge_envs(else_env, [zero_env, body_env])
                block(statement.orelse, else_env, lexical_env=lexical_env)
                merge_envs(env, [zero_env, body_env, else_env])
                continue
            if isinstance(statement, (ast.For, ast.AsyncFor)):
                expression(statement.iter, env, lexical_env=nested_parent)
                zero_env = dict(env)
                body_env = dict(env)
                invalidate(statement.target, body_env)
                block(statement.body, body_env, lexical_env=lexical_env)
                else_env = {}
                merge_envs(else_env, [zero_env, body_env])
                block(statement.orelse, else_env, lexical_env=lexical_env)
                merge_envs(env, [zero_env, body_env, else_env])
                continue
            if isinstance(statement, ast.Match):
                expression(statement.subject, env, lexical_env=nested_parent)
                paths = [dict(env)]
                for case in statement.cases:
                    case_env = dict(env)
                    for child in ast.walk(case.pattern):
                        if isinstance(child, ast.MatchAs) and child.name is not None:
                            case_env[child.name] = None
                        elif isinstance(child, ast.MatchStar) and child.name is not None:
                            case_env[child.name] = None
                        elif isinstance(child, ast.MatchMapping) and child.rest is not None:
                            case_env[child.rest] = None
                    expression(case.guard, case_env, lexical_env=nested_parent)
                    block(case.body, case_env, lexical_env=lexical_env)
                    paths.append(case_env)
                merge_envs(env, paths)
                continue
            if isinstance(statement, (ast.Try, ast.TryStar)):
                body_env = dict(env)
                block(statement.body, body_env, lexical_env=lexical_env)
                normal_env = dict(body_env)
                block(statement.orelse, normal_env, lexical_env=lexical_env)
                paths = [normal_env]
                for handler in statement.handlers:
                    handler_env = dict(env)
                    if handler.type is not None:
                        expression(handler.type, handler_env, lexical_env=nested_parent)
                    if handler.name is not None:
                        handler_env[handler.name] = None
                    block(handler.body, handler_env, lexical_env=lexical_env)
                    paths.append(handler_env)
                if statement.finalbody:
                    for path in paths:
                        block(statement.finalbody, path, lexical_env=lexical_env)
                merge_envs(env, paths)
                continue
            expression(statement, env, lexical_env=nested_parent)

    try:
        block(tree.body, {})
    except (RecursionError, MemoryError):
        return {}
    return {key: frozenset(targets) for key, targets in found.items()}


def _indexed_python_source(
    conn: sqlite3.Connection, repo_root: Path, file_path: str
) -> str:
    """Return only authenticated bytes that match the exact indexed file hash."""
    # Seam preamble: ``INDEXED_PYTHON_SOURCE_SEAM_NAMES``.
    from . import source_graph as _sg

    Path = _sg.Path
    SourceGraphError = _sg.SourceGraphError
    _open_authenticated_regular_file_snapshot = _sg._open_authenticated_regular_file_snapshot
    _validate_single_file_path = _sg._validate_single_file_path

    row = conn.execute(
        "SELECT source_hash FROM files WHERE file_path=? AND language='python'",
        (file_path,),
    ).fetchone()
    if row is None or not isinstance(row["source_hash"], str):
        return ""
    try:
        resolved = _validate_single_file_path(repo_root, file_path)
        snapshot = _open_authenticated_regular_file_snapshot(
            repo_root, Path(file_path)
        )
    except SourceGraphError:
        return ""
    if resolved.relative_to(repo_root).as_posix() != Path(file_path).as_posix():
        return ""
    if snapshot.source_hash != str(row["source_hash"]):
        return ""
    try:
        return snapshot.raw.decode("utf-8", errors="strict")
    except UnicodeError:
        return ""


def _resolve_python_imported_references(
    conn: sqlite3.Connection,
    repo_root: Path,
    *,
    changed_files: set[str] | None = None,
    affected_names: set[str] | None = None,
) -> int:
    """Resolve ``alias.member`` reads to unique indexed module attributes.

    The extractor deliberately cannot prove a cross-file module receiver while
    processing one file.  Here, the import entity proves the local alias and
    its signature proves the module.  We additionally reparse the caller so a
    same-line unrelated attribute (or a call) cannot borrow that evidence.
    """
    # Seam preamble: ``RESOLVE_PYTHON_IMPORTED_REFERENCES_SEAM_NAMES``.
    from . import source_graph as _sg

    _import_target_matches_file = _sg._import_target_matches_file
    _indexed_python_source = _sg._indexed_python_source
    _python_imported_member_accesses = _sg._python_imported_member_accesses
    json = _sg.json
    sgast = _sg.sgast

    conn.execute(
        "UPDATE edges SET dst_qualname=NULL "
        "WHERE extractor=? AND kind='references' AND dst_qualname IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM entities en WHERE en.qualname=edges.dst_qualname)",
        (sgast.EXTRACTOR_ID,),
    )
    unresolved_sql = (
        "SELECT e.id, e.file_path, e.line, e.source_col, e.receiver_name, "
        "e.dst_name FROM edges e "
        "JOIN files f ON f.file_path=e.file_path "
        "WHERE e.extractor=? AND f.language='python' AND e.kind='references' "
        "AND +e.dst_qualname IS NULL "
    )
    unresolved_params: list[Any] = [sgast.EXTRACTOR_ID]
    if changed_files is not None and affected_names is not None:
        unresolved_sql += (
            "AND (e.file_path IN (SELECT value FROM json_each(?)) "
            "OR e.dst_name IN (SELECT value FROM json_each(?))) "
        )
        unresolved_params.extend(
            (json.dumps(sorted(changed_files)), json.dumps(sorted(affected_names)))
        )
    unresolved_sql += "ORDER BY e.id"
    unresolved = conn.execute(unresolved_sql, unresolved_params).fetchall()
    accesses_by_file: dict[
        str, dict[tuple[object, ...], frozenset[str]]
    ] = {}
    candidates_by_name: dict[str, list[sqlite3.Row]] = {}
    resolved = 0
    for edge in unresolved:
        file_path = str(edge["file_path"])
        accesses = accesses_by_file.get(file_path)
        if accesses is None:
            source = _indexed_python_source(conn, repo_root, file_path)
            accesses = _python_imported_member_accesses(source)
            accesses_by_file[file_path] = accesses
        name = str(edge["dst_name"])
        targets = accesses.get(
            (
                "references",
                int(edge["line"] or 0),
                int(edge["source_col"]),
                name,
                str(edge["receiver_name"]),
            ),
            frozenset(),
        )
        if len(targets) != 1:
            continue
        module_target = next(iter(targets))
        candidates = candidates_by_name.get(name)
        if candidates is None:
            candidates = conn.execute(
                "SELECT e.file_path, e.qualname FROM entities e "
                "JOIN files f ON f.file_path=e.file_path "
                "WHERE e.name=? AND e.kind IN ('attribute','function','class') "
                "AND f.language='python' AND e.qualname=e.file_path || '.' || e.name "
                "ORDER BY e.file_path, e.qualname",
                (name,),
            ).fetchall()
            candidates_by_name[name] = candidates
        matched = [
            candidate for candidate in candidates
            if _import_target_matches_file(module_target, str(candidate["file_path"]))
        ]
        if len(matched) != 1:
            continue
        cur = conn.execute(
            "UPDATE edges SET dst_qualname=? WHERE id=? AND dst_qualname IS NULL",
            (matched[0]["qualname"], edge["id"]),
        )
        resolved += int(cur.rowcount or 0)
    return resolved


def _resolve_python_imported_calls(
    conn: sqlite3.Connection,
    repo_root: Path,
    *,
    changed_files: set[str] | None = None,
    affected_names: set[str] | None = None,
) -> int:
    """Bind Python calls only when imports and exact call syntax agree.

    Python AST extraction intentionally leaves cross-file targets unresolved.
    This pass resolves imported functions without guessing receiver types: a
    direct call must name the imported symbol, while an attribute call must
    use the exact local import alias on its recorded source line.  The target
    must map to exactly one Python callable entity in the imported module.

    Like the C++ resolver, recomputing after every build must also clear a
    binding whose target has disappeared. A Python call edge only fills when
    its ``dst_qualname`` resolves to a real entity, so any managed edge whose
    ``dst_qualname`` no longer names an existing entity -- an incremental build
    renamed/deleted the callee while the caller file was untouched -- is reset
    to NULL first, then re-resolved below. Without this, a stale binding to a
    vanished symbol would read as EXTRACTED against an entity that is gone.
    """
    # Seam preamble: ``RESOLVE_PYTHON_IMPORTED_CALLS_SEAM_NAMES``.
    from . import source_graph as _sg

    _indexed_python_source = _sg._indexed_python_source
    _normalized_candidate_file = _sg._normalized_candidate_file
    _normalized_import_target = _sg._normalized_import_target
    _python_imported_member_accesses = _sg._python_imported_member_accesses
    json = _sg.json
    sgast = _sg.sgast
    sgsi = _sg.sgsi

    incremental_scope = changed_files is not None and affected_names is not None
    changed_files_json = json.dumps(sorted(changed_files or ()))
    affected_names_json = json.dumps(sorted(affected_names or ()))

    # A changed caller is invalidated and rewritten before this pass.  A
    # changed/removed callee can only invalidate bindings with the same
    # extracted destination name.  Restricting the reset to those names avoids
    # a repository-wide edge scan for every one-file incremental refresh while
    # retaining exact rename/delete semantics.  Full/legacy callers keep the
    # conservative global pass by omitting the scope arguments.
    if not incremental_scope:
        conn.execute(
            "UPDATE edges SET dst_qualname=NULL "
            "WHERE extractor=? AND kind='calls' AND dst_qualname IS NOT NULL "
            "AND evidence_label IN (?, ?, ?) "
            "AND NOT EXISTS (SELECT 1 FROM entities en WHERE en.qualname = edges.dst_qualname)",
            (
                sgast.EXTRACTOR_ID,
                sgast.EXTRACTED,
                sgast.INFERRED,
                sgast.AMBIGUOUS,
            ),
        )
    elif affected_names:
        conn.execute(
            "UPDATE edges SET dst_qualname=NULL "
            "WHERE extractor=? AND kind='calls' AND dst_qualname IS NOT NULL "
            "AND evidence_label IN (?, ?, ?) "
            "AND dst_name IN (SELECT value FROM json_each(?)) "
            "AND NOT EXISTS (SELECT 1 FROM entities en WHERE en.qualname = edges.dst_qualname)",
            (
                sgast.EXTRACTOR_ID,
                sgast.EXTRACTED,
                sgast.INFERRED,
                sgast.AMBIGUOUS,
                affected_names_json,
            ),
        )

    unresolved_sql = (
        "SELECT e.id, e.file_path, e.line, e.source_col, e.receiver_name, "
        "e.dst_name, e.evidence_label "
        "FROM edges e JOIN files f ON f.file_path=e.file_path "
        "WHERE e.extractor=? AND f.language='python' AND e.kind='calls' "
        "AND +e.dst_qualname IS NULL AND e.evidence_label IN (?, ?, ?) "
    )
    unresolved_params: list[Any] = [
        sgast.EXTRACTOR_ID,
        sgast.EXTRACTED,
        sgast.INFERRED,
        sgast.AMBIGUOUS,
    ]
    if incremental_scope:
        unresolved_sql += (
            "AND (e.file_path IN (SELECT value FROM json_each(?)) "
            "OR e.dst_name IN (SELECT value FROM json_each(?))) "
        )
        unresolved_params.extend((changed_files_json, affected_names_json))
    unresolved_sql += "ORDER BY e.id"
    unresolved = conn.execute(unresolved_sql, unresolved_params).fetchall()
    imports_by_file: dict[str, list[sqlite3.Row]] = {}
    accesses_by_file: dict[
        str, dict[tuple[object, ...], frozenset[str]]
    ] = {}
    # Per target name: its candidate rows and one suffix index over their files.
    candidates_by_name: dict[str, tuple[list[sqlite3.Row], sgsi.ImportFileIndex]] = {}
    resolved = 0

    for edge in unresolved:
        file_path = str(edge["file_path"])
        imports = imports_by_file.get(file_path)
        if imports is None:
            imports = conn.execute(
                "SELECT name, signature FROM entities WHERE file_path=? "
                "AND +kind='import' AND extractor=? ORDER BY id",
                (file_path, sgast.EXTRACTOR_ID),
            ).fetchall()
            imports_by_file[file_path] = imports
        if not imports:
            continue

        name = str(edge["dst_name"])
        matching_imports: list[str] = []
        if str(edge["evidence_label"]) == sgast.EXTRACTED:
            matching_imports = [
                str(item["signature"])
                for item in imports
                if str(item["name"]) == name
                and str(item["signature"]).lstrip(".").rsplit(".", 1)[-1] == name
            ]
        else:
            accesses = accesses_by_file.get(file_path)
            if accesses is None:
                source = _indexed_python_source(conn, repo_root, file_path)
                accesses = _python_imported_member_accesses(source)
                accesses_by_file[file_path] = accesses
            line_number = int(edge["line"] or 0)
            matching_imports.extend(
                accesses.get(
                    (
                        "calls",
                        line_number,
                        int(edge["source_col"]),
                        name,
                        str(edge["receiver_name"]),
                    ),
                    frozenset(),
                )
            )
        if not matching_imports:
            continue

        target_names = (
            {name}
            if str(edge["receiver_name"])
            else {
                target.lstrip(".").rsplit(".", 1)[-1]
                for target in matching_imports
            }
        )
        if len(target_names) != 1:
            continue
        target_name = next(iter(target_names))
        candidates = candidates_by_name.get(target_name)
        if candidates is None:
            candidate_rows = conn.execute(
                "SELECT e.file_path, e.qualname FROM entities e "
                "JOIN files f ON f.file_path=e.file_path "
                "WHERE e.name=? AND e.kind IN ('function','class') "
                "AND f.language='python' "
                "ORDER BY e.file_path, e.qualname",
                (target_name,),
            ).fetchall()
            candidates = candidate_rows, sgsi.ImportFileIndex(
                _normalized_candidate_file(str(row["file_path"])) for row in candidate_rows
            )
            candidates_by_name[target_name] = candidates

        candidate_rows, candidate_index = candidates
        positions: set[int] = set()
        for target in matching_imports:
            module_target = target
            if not str(edge["receiver_name"]):
                module_target = target.rsplit(".", 1)[0]
            positions.update(candidate_index.matching(_normalized_import_target(module_target)))
        matched_candidates = [candidate_rows[position] for position in sorted(positions)]
        if len(matched_candidates) != 1:
            continue
        if str(edge["evidence_label"]) == sgast.AMBIGUOUS:
            cur = conn.execute(
                "UPDATE edges SET dst_qualname=?, evidence_label=?, confidence=1.0 "
                "WHERE id=? AND dst_qualname IS NULL",
                (
                    matched_candidates[0]["qualname"],
                    sgast.EXTRACTED,
                    edge["id"],
                ),
            )
        else:
            cur = conn.execute(
                "UPDATE edges SET dst_qualname=? WHERE id=? AND dst_qualname IS NULL",
                (matched_candidates[0]["qualname"], edge["id"]),
            )
        resolved += int(cur.rowcount or 0)
        if str(edge["receiver_name"]):
            conn.execute(
                "UPDATE edges SET dst_qualname=? WHERE file_path=? "
                "AND kind='references' AND line=? AND source_col=? "
                "AND receiver_name=? AND dst_name=? AND dst_qualname IS NULL",
                (
                    matched_candidates[0]["qualname"],
                    file_path,
                    int(edge["line"] or 0),
                    int(edge["source_col"]),
                    str(edge["receiver_name"]),
                    name,
                ),
            )
    return resolved


@functools.lru_cache(maxsize=2048)
def _SELF_CALL_RE(name: str) -> re.Pattern[str]:
    """``self.<name>(`` on the recorded line -- the receiver IS the evidence."""
    # Seam preamble: ``SELF_CALL_RE_SEAM_NAMES``.
    from . import source_graph as _sg

    re = _sg.re

    return re.compile(r"\bself\." + re.escape(name) + r"\s*\(")


def _python_owner_class(qualname: str, file_path: str) -> str | None:
    """Return the class a python entity qualname belongs to, or ``None``.

    Qualnames are ``<file_path>.<Class>.<method>``; anything shallower is a
    module-level function and owns no class.
    """

    if not qualname.startswith(file_path):
        return None
    parts = qualname[len(file_path):].lstrip(".").split(".")
    return f"{file_path}.{parts[0]}" if len(parts) >= 2 else None


def _resolve_python_self_method_calls(
    conn: sqlite3.Connection,
    repo_root: Path,
    *,
    changed_files: set[str] | None = None,
    affected_names: set[str] | None = None,
) -> int:
    """Bind ``self.method()`` to the method of the caller's OWN class.

    The import resolver cannot see these: a self-call names no module and has
    no import to agree with, so every one stayed unresolved.

    Measured on this repository before this pass: 10,436 unresolved python call
    edges named something defined exactly once in the whole repo -- which looks
    like a free 10k of resolution and is not. The most frequent of those names
    are ``exists`` (1132), ``join`` (928), ``sha256`` (836), ``stat`` (565),
    ``open`` (524, a builtin), ``time``, ``sleep``, ``search``: stdlib calls
    that happen to collide with one repo definition. Binding on uniqueness
    alone would have manufactured thousands of edges pointing at the wrong
    code, and a fabricated edge is worse than an absent one -- an absent edge
    is visibly absent.

    So uniqueness is a precondition, never the evidence. The evidence is the
    receiver: the call site must literally read ``self.<name>(``, and the one
    definition must be a method of the SAME class the caller is defined in.
    Under those two facts the binding is not a guess. 622 edges qualify.

    Inheritance is deliberately NOT followed. Of the 327 recorded ``inherits``
    edges, all 239 unresolved ones name classes outside the repository
    (RuntimeError, ctypes.Structure, Enum, unittest.TestCase), so an in-repo
    ancestor adds nothing measurable here -- and a mixin the extractor never
    saw would make the walk a guess again.
    """
    # Seam preamble: ``RESOLVE_PYTHON_SELF_METHOD_CALLS_SEAM_NAMES``.
    from . import source_graph as _sg

    _SELF_CALL_RE = _sg._SELF_CALL_RE
    _python_owner_class = _sg._python_owner_class
    json = _sg.json
    sgast = _sg.sgast

    # The AST extractor now proves direct method receivers (including flow
    # invalidation) and emits those calls as EXTRACTED.  Consequently every
    # remaining null/INFERRED ``self`` call is specifically one for which the
    # receiver was *not* proven: a rebound name, staticmethod parameter, or
    # nested-function shadow.  Textual post-processing cannot recover that
    # lexical proof and must never upgrade such an edge.
    return 0

    incremental_scope = changed_files is not None and affected_names is not None
    changed_files_json = json.dumps(sorted(changed_files or ()))
    affected_names_json = json.dumps(sorted(affected_names or ()))

    # Same rename/delete semantics as the import resolver: a binding whose
    # target no longer exists is cleared before anything is re-resolved, so a
    # vanished method never reads as EXTRACTED against an entity that is gone.
    if not incremental_scope:
        conn.execute(
            "UPDATE edges SET dst_qualname=NULL "
            "WHERE extractor=? AND kind='calls' AND dst_qualname IS NOT NULL "
            "AND evidence_label=? "
            "AND NOT EXISTS (SELECT 1 FROM entities en WHERE en.qualname = edges.dst_qualname)",
            (sgast.EXTRACTOR_ID, sgast.INFERRED),
        )

    sql = (
        "WITH defs AS ("
        "  SELECT en.name AS n, COUNT(*) AS c, MIN(en.qualname) AS qn, "
        "         MIN(en.file_path) AS fp, MIN(en.kind) AS k "
        "  FROM entities en JOIN files f ON f.file_path=en.file_path "
        "  WHERE f.language='python' AND en.kind IN ('function','method') "
        "  GROUP BY en.name) "
        "SELECT e.id, e.file_path, e.line, e.dst_name, e.src_qualname, "
        "       d.qn AS target_qualname, d.fp AS target_file, d.k AS target_kind "
        "FROM edges e JOIN files f ON f.file_path=e.file_path "
        "JOIN defs d ON d.n = e.dst_name AND d.c = 1 "
        "WHERE e.extractor=? AND f.language='python' AND e.kind='calls' "
        "AND e.dst_qualname IS NULL AND e.evidence_label=? "
    )
    params: list[Any] = [sgast.EXTRACTOR_ID, sgast.INFERRED]
    if incremental_scope:
        sql += (
            "AND (e.file_path IN (SELECT value FROM json_each(?)) "
            "OR e.dst_name IN (SELECT value FROM json_each(?))) "
        )
        params.extend((changed_files_json, affected_names_json))
    sql += "ORDER BY e.id"

    lines_by_file: dict[str, tuple[str, ...]] = {}
    resolved = 0
    for edge in conn.execute(sql, params).fetchall():
        if str(edge["target_kind"]) != "method":
            continue
        file_path = str(edge["file_path"])
        caller_class = _python_owner_class(str(edge["src_qualname"]), file_path)
        if caller_class is None:
            continue
        target_class = _python_owner_class(
            str(edge["target_qualname"]), str(edge["target_file"])
        )
        if target_class is None or target_class != caller_class:
            continue

        lines = lines_by_file.get(file_path)
        if lines is None:
            try:
                lines = tuple(
                    (repo_root / file_path)
                    .read_text(encoding="utf-8", errors="strict")
                    .splitlines()
                )
            except (OSError, UnicodeError):
                lines = ()
            lines_by_file[file_path] = lines
        line_number = int(edge["line"] or 0)
        if not (0 < line_number <= len(lines)):
            continue
        if not _SELF_CALL_RE(str(edge["dst_name"])).search(lines[line_number - 1]):
            continue

        cur = conn.execute(
            "UPDATE edges SET dst_qualname=? WHERE id=? AND dst_qualname IS NULL",
            (str(edge["target_qualname"]), edge["id"]),
        )
        resolved += int(cur.rowcount or 0)
    return resolved
