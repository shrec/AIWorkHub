"""The direct-importer tier of the accept neighbour selection (NF-2026-02390).

The neighbour selection capped the testmap ranking at 12 files, and a changed
module with more importers than that lost some of them to lower-confidence
string-reference tests: the 0.13.12 release cut went red on two files that
import ``process_launcher_accept_review`` directly yet were never selected.

A collected test file is a *direct importer* of a changed ``src/`` module when
its syntax tree binds that module:

* ``import pkg.mod`` (or a submodule of it),
* ``from pkg import mod`` (any alias, any position in the name list),
* ``from pkg.mod import name``,
* or a string constant naming it by dotted path, ``"pkg.mod"`` or
  ``"pkg.mod.attr"`` -- ``monkeypatch.setattr("pkg.mod.attr", ...)``.

A module only re-exported through another module does not count: the importer
of the re-exporting module is not a direct importer (the known ceiling). The
decision is text first (:func:`direct_bindings`): an import line that binds the
module decides it with no parse, and ``ast`` decides only the files that text
cannot. An import line inside a string literal (a test that writes or launches such
a file) counts as bound: that runs one test more, never one less. A file that
mentions the module name but cannot be read counts as a direct importer, because an
unknown binding must run more, never less.

Beside it live the re-exporter scan and the test node spans: see the section
comment further down.

:mod:`aiworkhub.accept_neighbour_tests` owns collection, the declared-run
filter and the worker count; this module owns only the predicates, the scans and
the caps, so it imports nothing from the selector.
"""

from __future__ import annotations

import ast
import functools
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# The direct tier runs outside the neighbour ``limit`` under its own ceiling;
# overflow beyond it is reported as ``direct_omitted`` with ``direct_reason``.
# Measured on this checkout (NF-2026-02390): process_launcher_accept_review has
# 42 direct importers. A cap of 40 cut two of them, one of which was a 0.13.12
# release-cut file. 64 holds all 42 with about 50% headroom. Also measured: a
# Source Graph bodygrep over tests/ returns 160+ direct-import lines for the hub
# process_launcher, so hub modules overflow 64 by design. That overflow is named
# in direct_omitted/direct_reason, and the selector orders the tier by testmap
# score before the cut, so the least-related importers are dropped first.
DIRECT_IMPORTER_CAP = 64
DIRECT_CAP_REASON = "direct_importer_cap"
# A test file larger than this is not parsed; when it mentions a changed module
# name it counts as a direct importer (fail closed).
DIRECT_SCAN_MAX_BYTES = 4 * 1024 * 1024
_SRC_PREFIX = "src/"


def changed_modules(production_paths: Iterable[str]) -> tuple[str, ...]:
    """The dotted module names of changed ``src/**.py`` paths, sorted.

    A package ``__init__.py`` is left out: every ``from pkg import x`` would
    match it. A path segment that is not an identifier names no importable module.
    """
    modules: set[str] = set()
    for path in production_paths:
        found = module_name(path)
        if found is not None and not found[1]:
            modules.add(found[0])
    return tuple(sorted(modules))


def _within(name: str, module: str) -> bool:
    return name == module or name.startswith(f"{module}.")


def _bound_by(node: ast.AST, wanted: frozenset[str]) -> Iterator[str]:
    """The modules of ``wanted`` one syntax node binds: the single binding predicate."""
    if isinstance(node, ast.Import):
        for module in wanted:
            if any(_within(alias.name, module) for alias in node.names):
                yield module
    elif isinstance(node, ast.ImportFrom):
        if node.level or not node.module:
            return  # a relative import inside tests/ never reaches src/
        for module in wanted:
            if _within(node.module, module) or any(
                f"{node.module}.{alias.name}" == module for alias in node.names
            ):
                yield module
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        for module in wanted:
            if _within(node.value, module):
                yield module


def bound_modules(tree: ast.AST, modules: Sequence[str]) -> frozenset[str]:
    """Every one of ``modules`` that ``tree`` imports or names by dotted string."""
    wanted = frozenset(modules)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom, ast.Constant)):
            continue  # most nodes: skip the generator and the set update
        found.update(_bound_by(node, wanted))
        if len(found) == len(wanted):
            break
    return frozenset(found)


@functools.lru_cache(maxsize=256)
def _patterns(module: str) -> tuple[re.Pattern[bytes], re.Pattern[bytes]]:
    """``(sure, maybe)`` byte patterns of one dotted module, compiled once per module name.

    ``sure`` matches an import line that binds the module, so the file needs no parse.
    ``maybe`` matches what only ``ast`` can decide: a dotted name in a string, an import
    behind ``;`` or a comma, a list opened mid-line. Every tail stops at the next
    ``parent import`` and at the next statement, and no alternation backtracks per
    character, so each pattern is one linear pass over a line whatever its length.
    """
    head, _, leaf = module.rpartition(".")
    full = re.escape(module.encode("utf-8"))
    form = rb"from[ \t]+" + full + rb"(?:\.[\w.]+)?[ \t]+import\b|import[ \t]+" + full + rb"\b"
    if not head:
        return re.compile(rb"^[ \t]*(?:" + form + rb")", re.MULTILINE), re.compile(full + rb"\b")
    parent = re.escape(head.encode("utf-8"))
    last = re.escape(leaf.encode("utf-8"))
    stop = rb"(?!(?:from|import)[ \t])"  # a name list ends where the next statement begins
    names = (
        rb"(?:[ \t]*\((?:" + stop + rb"[^)#])*?|(?:" + stop + rb"[^\n(#\\]|\\\r?\n)*?)"
        + rb"\b" + last + rb"\b"
    )
    sure = rb"^[ \t]*(?:from[ \t]+" + parent + rb"[ \t]+import\b" + names + rb"|" + form + rb")"
    next_import = parent + rb"\s+import\b"
    # NF-2026-03349: a whole comment is one step, so a ")" inside it does not end the list.
    listed = rb"(?:#[^\n]*\n|[^)#])"
    tail = (
        rb"(?:(?!" + next_import + rb")(?:[^\n(]|\\\r?\n))*?"
        + rb"(?:\b" + last + rb"\b|\((?:(?!" + next_import + rb")" + listed + rb")*?\b" + last + rb"\b)"
    )
    maybe = rb"(?:" + full + rb"\b|" + next_import + tail + rb")"
    return re.compile(sure, re.MULTILINE), re.compile(maybe)


def direct_bindings(path: Path, modules: Sequence[str]) -> frozenset[str]:
    """NF-2026-02971: the ``modules`` the test file at ``path`` directly imports.

    Text first. A module the file mentions (its last name is in the bytes) is bound by its
    ``sure`` pattern with no parse. A module only its ``maybe`` pattern matches is left to
    ``ast``, and one parse decides all of those together. A module neither pattern matches
    is not bound, even in a file with a syntax error: learning that the file is broken
    would cost the parse this rule avoids. Fail closed where the content is unknown: an
    unreadable file binds every module, an oversized one binds each module it mentions,
    and a file that has to be parsed and cannot be binds each module its ``maybe`` matched.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(DIRECT_SCAN_MAX_BYTES + 1)
    except OSError:
        return frozenset(modules)  # unknown content: run it rather than drop a possible importer
    mentioned = [
        module for module in modules if module.rsplit(".", 1)[-1].encode("utf-8") in data
    ]
    if not mentioned:
        return frozenset()
    if len(data) > DIRECT_SCAN_MAX_BYTES:
        return frozenset(mentioned)
    bound: set[str] = set()
    unsure: list[str] = []
    for module in mentioned:
        sure, maybe = _patterns(module)
        if sure.search(data):
            bound.add(module)
        elif maybe.search(data):
            unsure.append(module)
    if not unsure:
        return frozenset(bound)
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return frozenset(bound.union(unsure))  # a file that has to be parsed and cannot be runs
    return frozenset(bound.union(bound_modules(tree, unsure)))


def scan_direct_bindings(
    candidates: Sequence[tuple[str, Path]], modules: Sequence[str], *, workers: int
) -> tuple[tuple[str, frozenset[str]], ...]:
    """``(test, bound modules)`` of each test of ``candidates`` that imports ``modules``.

    The result keeps ``candidates`` order. ``workers`` comes from the selector's
    core-count helper; ``pool.map`` preserves input order, so any worker count
    returns exactly the sequential result (asserted by the NF-2026-02390 and
    NF-2026-02971 tests). Reads are I/O-bound and the substring pre-filter keeps the
    GIL-bound parse to the few files that mention a changed module.
    """
    if not modules or not candidates:
        return ()
    found = _map(lambda item: direct_bindings(item[1], modules), candidates, workers)
    return tuple((test, bound) for (test, _path), bound in zip(candidates, found) if bound)


# NF-2026-02976: a test reading a changed module's ``__file__`` checks the module's own
# file -- tests/test_process_launcher_extraction_seams_nf01729.py counts process_launcher's
# lines, tests/test_exit_preflight_module_limits_nf02648.py parses ``w.__file__`` of
# worker_ai_tools_mcp. No testmap score relates it to a change, so a rank cap, the hub cap
# or the development budget cuts it first; the selector pins it (``module_file_read``).
_FILE_ATTRIBUTE = "__file__"


def _dotted_name(node: ast.AST) -> str | None:
    """``a.b.c`` for a pure ``Name``/``Attribute`` chain, else ``None``."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def module_file_reads(text: str, modules: Sequence[str]) -> frozenset[str]:
    """The ``modules`` whose ``__file__`` the test source ``text`` reads.

    A read is ``<name>.__file__`` where ``<name>`` an import binds to the module:
    ``from pkg import mod [as name]``, ``import pkg.mod as name``, or the full chain
    ``pkg.mod.__file__`` after ``import pkg.mod``. A bare ``__file__`` (the test's own
    path) and an unbound name are no read. Text without ``.__file__`` or without a
    module's last name is not parsed; text that is not valid Python reads every module
    whose last name it mentions (fail closed: run it).
    """
    if f".{_FILE_ATTRIBUTE}" not in text:
        return frozenset()
    mentioned = tuple(module for module in modules if module.rsplit(".", 1)[-1] in text)
    if not mentioned:
        return frozenset()
    try:
        tree = ast.parse(text)
    except _PARSE_ERRORS:
        return frozenset(mentioned)
    wanted = frozenset(mentioned)
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in wanted:
                    bound[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for alias in node.names:
                if f"{node.module}.{alias.name}" in wanted:
                    bound[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    if not bound:
        return frozenset()
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == _FILE_ATTRIBUTE:
            module = bound.get(_dotted_name(node.value) or "")
            if module is not None:
                found.add(module)
    return frozenset(found)


# NF-2026-02971: 57bc99c6 changed the hub process_launcher and two small modules. The hub
# overflowed the cap, and one cap over the pooled importers dropped
# tests/test_process_launcher_appcontainer_spec.py, a low-scoring direct importer of
# process_launcher_launch_isolated (12 tests went red on canonical). A changed module with
# more importers than the cap is a *hub*. Only files binding nothing but hubs are ranked
# and cut. Every importer of a non-hub module stays, so the tier is bounded by
# DIRECT_IMPORTER_CAP per changed module.
NON_HUB_KEPT_LABEL = "non_hub_kept"


def non_hub_importers(
    bindings: Sequence[tuple[str, frozenset[str]]], *, cap: int | None = None
) -> frozenset[str]:
    """The tests of ``bindings`` that bind a changed module with at most ``cap`` importers.

    ``cap`` defaults to :data:`DIRECT_IMPORTER_CAP`, read at call time. A test with no
    known binding is kept too (fail closed): nothing proves it imports only a hub.
    """
    limit = DIRECT_IMPORTER_CAP if cap is None else cap
    counts = Counter(module for _test, bound in bindings for module in bound)
    hubs = frozenset(module for module, count in counts.items() if count > limit)
    return frozenset(test for test, bound in bindings if not bound or bound - hubs)


def cap_direct(
    found: Sequence[str], protected: frozenset[str] = frozenset()
) -> tuple[tuple[str, ...], int, str]:
    """``(kept, omitted, reason)``: at most ``DIRECT_IMPORTER_CAP`` tests, overflow named.

    NF-2026-02971: the tests in ``protected`` (:func:`non_hub_importers`) are kept
    outside the cap, in their ``found`` position; only the rest is cut. When the cut
    omits anything, the reason ends with ``:non_hub_kept=N``.
    """
    if not protected:
        return cap_tests(found, DIRECT_IMPORTER_CAP, DIRECT_CAP_REASON)
    rest = [test for test in found if test not in protected]
    capped, omitted, reason = cap_tests(rest, DIRECT_IMPORTER_CAP, DIRECT_CAP_REASON)
    keep = protected.union(capped)
    kept = tuple(test for test in found if test in keep)
    if reason:
        reason += f":{NON_HUB_KEPT_LABEL}={len(kept) - len(capped)}"
    return kept, omitted, reason


def cap_tests(found: Sequence[str], cap: int, label: str) -> tuple[tuple[str, ...], int, str]:
    """``(kept, omitted, reason)``: at most ``cap`` of ``found``, overflow named by ``label``."""
    kept = tuple(found[:cap])
    omitted = len(found) - len(kept)
    reason = f"{label}:{cap}:omitted={omitted}" if omitted else ""
    return kept, omitted, reason


# --- re-exporters and test node spans -------------------------------------------------
#
# A *re-exporter* is a ``src/`` module of the changed module's package that imports a
# changed module or a name from it (:func:`scan_reexporters`); the referencing tier reads
# the importers of a module the candidate adds through it (NF-2026-01146). One re-export
# hop is followed. :func:`file_node_spans` maps a skip location onto the collected test
# nodes of a file for the run's ``unexecuted`` record.
# One import statement, a parenthesised name list included: a source module is parsed
# for re-exports only when such a statement names a changed module's last name.
_IMPORT_STATEMENT = re.compile(
    rb"^[ \t]*(?:from[ \t]+[.\w]+[ \t]+import[ \t]+(?:\([^)]*\)|[^\r\n]*)|import[ \t]+[^\r\n]*)",
    re.MULTILINE,
)
_PARSE_ERRORS = (SyntaxError, ValueError, RecursionError, MemoryError)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def module_name(path: str) -> tuple[str, bool] | None:
    """``(dotted name, is a package)`` of a ``src/**.py`` path, else ``None``."""
    if not (path.startswith(_SRC_PREFIX) and path.endswith(".py")):
        return None
    parts = path[len(_SRC_PREFIX) : -len(".py")].split("/")
    if not all(part.isidentifier() for part in parts):
        return None
    if parts[-1] == "__init__":
        return (".".join(parts[:-1]), True) if len(parts) > 1 else None
    return ".".join(parts), False


def _span(node: ast.AST) -> tuple[int, int]:
    """1-based inclusive lines of ``node``, its decorators included."""
    decorators = getattr(node, "decorator_list", None) or ()
    start = min([int(getattr(node, "lineno", 1)), *(item.lineno for item in decorators)])
    return start, int(getattr(node, "end_lineno", None) or start)


def _imports(
    tree: ast.AST, name: str, is_package: bool
) -> Iterator[tuple[str, str, str | None]]:
    """Every ``(absolute module, imported name, alias)`` binding of module ``name``.

    ``import a.b`` yields ``("a.b", "", alias)``; relative imports resolve against
    ``name``'s package; one that climbs above the top package is skipped.
    """
    package = name.split(".") if is_package else name.split(".")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, "", alias.asname
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level - 1 >= len(package):
                    continue
                base = package[: len(package) - (node.level - 1)]
                module = ".".join([*base, *([node.module] if node.module else [])])
            else:
                module = node.module or ""
            for alias in node.names:
                yield module, alias.name, alias.asname


def _reexport_bindings(
    path: Path, name: str, is_package: bool, modules: Sequence[str], names: frozenset[str]
) -> tuple[frozenset[str], frozenset[str]] | None:
    """``(module aliases, name aliases)`` when the source module ``name`` at ``path``
    imports a changed module or a name from it, else ``None``.

    Fail closed: a file whose import statements name a changed module but which is
    oversized or unparseable, or a file that cannot be read, is a re-exporter
    without known aliases -- the tests binding it still need a site to be selected.
    """
    leaves = {module.rsplit(".", 1)[-1].encode("utf-8") for module in modules}
    try:
        with open(path, "rb") as handle:
            data = handle.read(DIRECT_SCAN_MAX_BYTES + 1)
    except OSError:
        return frozenset(), frozenset()
    if not any(
        leaf in statement for statement in _IMPORT_STATEMENT.findall(data) for leaf in leaves
    ):
        return None
    if len(data) > DIRECT_SCAN_MAX_BYTES:
        return frozenset(), frozenset()
    try:
        tree = ast.parse(data)
    except _PARSE_ERRORS:
        return frozenset(), frozenset()
    found = False
    module_aliases: set[str] = set()
    name_aliases: set[str] = set()
    for module, imported, alias in _imports(tree, name, is_package):
        if imported and any(_within(module, changed) for changed in modules):
            found = True  # ``from <changed> import x``: a name of the changed module
            if alias and (imported in names or imported == "*"):
                name_aliases.add(alias)
        elif any(
            _within(f"{module}.{imported}" if imported else module, changed) for changed in modules
        ):
            found = True  # ``import <changed>`` / ``from <package> import <leaf>``
            if alias:
                module_aliases.add(alias)
    return (frozenset(module_aliases), frozenset(name_aliases)) if found else None


def _map(check: Callable[[Any], Any], items: Sequence[Any], workers: int) -> list[Any]:
    """``check`` over ``items`` in input order; threads when ``workers`` > 1."""
    if workers <= 1:
        return [check(item) for item in items]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(check, items))


def scan_reexporters(
    sources: Sequence[tuple[str, Path]],
    modules: Sequence[str],
    names: frozenset[str],
    *,
    workers: int,
) -> tuple[tuple[str, ...], frozenset[str], frozenset[str]]:
    """``(re-exporting modules, module aliases, name aliases)`` among ``sources``.

    ``sources`` are ``(repo-relative path, path)`` pairs of ``src/`` modules; the
    changed modules themselves are never their own re-exporters.
    """
    entries = [
        (found[0], found[1], path)
        for relative, path in sources
        for found in (module_name(relative),)
        if found is not None and found[0] not in modules
    ]
    results = _map(
        lambda entry: _reexport_bindings(entry[2], entry[0], entry[1], modules, names),
        entries,
        workers,
    )
    reexporters: list[str] = []
    module_aliases: set[str] = set()
    name_aliases: set[str] = set()
    for (name, _package, _path), result in zip(entries, results):
        if result is not None:
            reexporters.append(name)
            module_aliases |= result[0]
            name_aliases |= result[1]
    return tuple(sorted(reexporters)), frozenset(module_aliases), frozenset(name_aliases)


def collected_node_spans(tree: ast.Module) -> tuple[tuple[str, int, int], ...]:
    """``(node-id suffix, first line, last line)`` of every test pytest collects by default:
    a top-level ``test*`` function, or a ``test*`` method of a top-level ``Test*`` class."""
    spans: list[tuple[str, int, int]] = []
    for node in tree.body:
        if isinstance(node, _DEFS) and node.name.startswith("test"):
            spans.append((node.name, *_span(node)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            spans.extend(
                (f"{node.name}::{item.name}", *_span(item))
                for item in node.body
                if isinstance(item, _DEFS) and item.name.startswith("test")
            )
    return tuple(spans)


def file_node_spans(path: Path) -> tuple[tuple[str, int, int], ...] | None:
    """:func:`collected_node_spans` of the file at ``path``; ``None`` when it cannot be parsed."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(DIRECT_SCAN_MAX_BYTES + 1)
        if len(data) > DIRECT_SCAN_MAX_BYTES:
            return None
        return collected_node_spans(ast.parse(data))
    except (OSError, *_PARSE_ERRORS):
        return None
