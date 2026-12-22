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
decision is made over ``ast``, never a regex over arbitrary text; a file that
mentions the module name but cannot be read or parsed counts as a direct
importer, because an unknown binding must run more, never less.

NF-2026-01130 adds the *reach* predicates beside it (re-exporters, changed names,
reach sites, test node spans): see the section comment further down.

:mod:`aiworkhub.accept_neighbour_tests` owns collection, the declared-run
filter and the worker count; this module owns only the predicates, the scans and
the caps, so it imports nothing from the selector.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
# NF-2026-02540: with every changed name known, an importer that names a change is the
# reach tier's; the direct tier keeps only the importers the testmap relates to a
# changed path and names the rest ``direct_unrelated:omitted=N`` (the full suite runs them).
DIRECT_UNRELATED_REASON = "direct_unrelated"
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


def binds_module(tree: ast.AST, modules: Sequence[str]) -> bool:
    """True when ``tree`` imports one of ``modules`` or names it by dotted string."""
    wanted = frozenset(modules)
    return any(next(_bound_by(node, wanted), None) is not None for node in ast.walk(tree))


def bound_modules(tree: ast.AST, modules: Sequence[str]) -> frozenset[str]:
    """Every one of ``modules`` that ``tree`` binds (:func:`binds_module`, per module)."""
    wanted = frozenset(modules)
    found: set[str] = set()
    for node in ast.walk(tree):
        found.update(_bound_by(node, wanted))
        if len(found) == len(wanted):
            break
    return frozenset(found)


def direct_bindings(path: Path, modules: Sequence[str]) -> frozenset[str]:
    """NF-2026-02971: the ``modules`` the test file at ``path`` directly imports.

    A file that mentions no module's last name is not parsed. Fail closed: an unreadable
    file binds every module; an oversized or unparseable one binds each module whose
    last name it mentions.
    """
    try:
        with open(path, "rb") as handle:
            data = handle.read(DIRECT_SCAN_MAX_BYTES + 1)
    except OSError:
        return frozenset(modules)  # unknown content: run it rather than drop a possible importer
    mentioned = frozenset(
        module for module in modules if module.rsplit(".", 1)[-1].encode("utf-8") in data
    )
    if not mentioned:
        return frozenset()
    if len(data) > DIRECT_SCAN_MAX_BYTES:
        return mentioned
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return mentioned  # a pathological file fails closed: run it
    return bound_modules(tree, modules)


def is_direct_importer(path: Path, modules: Sequence[str]) -> bool:
    """Whether the test file at ``path`` directly imports one of ``modules``.

    A file that does not even mention a module's last name is not parsed. One
    that does but is unreadable, oversized or not valid Python counts (fail closed).
    """
    return bool(direct_bindings(path, modules))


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


def scan_direct_importers(
    candidates: Sequence[tuple[str, Path]], modules: Sequence[str], *, workers: int
) -> tuple[str, ...]:
    """The repo-relative tests of ``candidates`` that directly import ``modules``, in
    ``candidates`` order (:func:`scan_direct_bindings` without the modules)."""
    found = scan_direct_bindings(candidates, modules, workers=workers)
    return tuple(test for test, _bound in found)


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


# --- NF-2026-01130: the reach tier ----------------------------------------------------
#
# Measured at the 0.13.25 release cut: two accepted cards broke tests that reach the
# changed module only through another module and a fake. e5b470bd changed
# ``core.supersede_task``; tests/test_server.py imports ``server`` (which imports
# ``core``) and monkeypatches ``server.core``. 71de7c61 changed
# ``process_launcher_quality_reviewer.prepared_quality_review``, which
# ``process_launcher`` imports as ``_qr_prepared_quality_review`` behind the wrapper
# ``ProcessManager._prepared_quality_review``; the broken tests import
# ``process_launcher`` and monkeypatch ``"_prepared_quality_review"``. Neither file
# binds the changed module, so the direct tier above cannot see them.
#
# A *re-exporter* is a ``src/`` module of the changed module's package that imports a
# changed module or a name from it. A collected test *reaches* a change when it binds a
# changed module or a re-exporter AND names the change: an attribute spelled like the
# changed module (``server.core``), or a changed name or its import alias -- leading
# underscores ignored, so a private wrapper counts -- as a name, an attribute or a
# dotted string, which is how ``monkeypatch.setattr`` spells its target. One re-export
# hop is followed (the known ceiling).
REACH_CAP = 64
REACH_CAP_REASON = "reach_cap"
# A changed name shorter than this, leading underscores stripped, is too generic
# (``run``, ``get``) to tie a test file to the change on its own.
MIN_REACH_NAME_CHARS = 6
_MAX_REACH_STRING_CHARS = 512
# One import statement, a parenthesised name list included: a source module is parsed
# for re-exports only when such a statement names a changed module's last name.
_IMPORT_STATEMENT = re.compile(
    rb"^[ \t]*(?:from[ \t]+[.\w]+[ \t]+import[ \t]+(?:\([^)]*\)|[^\r\n]*)|import[ \t]+[^\r\n]*)",
    re.MULTILINE,
)
_PARSE_ERRORS = (SyntaxError, ValueError, RecursionError, MemoryError)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class ReachHit:
    """One collected test that reaches a change.

    ``nodes`` holds the node-id suffixes (``test_x``, ``TestC::test_m``) whose bodies
    hold every site; ``None`` when a site lies outside every test node (a helper, a
    fixture, module level) or the file could not be parsed, so no node of the file
    is provably unrelated. ``direct`` marks a file the direct tier owns: it binds a
    changed module itself (or could not be read while mentioning one).
    """

    test: str
    direct: bool
    nodes: frozenset[str] | None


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


def _bound_names(node: ast.stmt) -> frozenset[str]:
    """The module-level names one top-level statement binds."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return frozenset(
            (alias.asname or alias.name).split(".")[0] for alias in node.names if alias.name != "*"
        )
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        targets = [node.target]
    return frozenset(
        name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)
    )


def _definitions(text: str) -> tuple[dict[str, str], Counter[str], dict[str, frozenset[str]]]:
    """Top-level functions, classes and methods of ``text`` by qualified name with their
    source (a class's own lines exclude its methods), and every other top-level
    statement's source with the names it binds."""
    tree = ast.parse(text)
    lines = text.split("\n")
    defs: dict[str, str] = {}
    others: Counter[str] = Counter()
    binds: dict[str, frozenset[str]] = {}
    for node in tree.body:
        start, end = _span(node)
        if isinstance(node, _DEFS):
            defs[node.name] = "\n".join(lines[start - 1 : end])
        elif isinstance(node, ast.ClassDef):
            methods: list[tuple[int, int]] = []
            for item in node.body:
                if isinstance(item, _DEFS):
                    low, high = _span(item)
                    defs[f"{node.name}.{item.name}"] = "\n".join(lines[low - 1 : high])
                    methods.append((low, high))
            # The class's own text drops its methods' lines entirely, so a method that
            # grows or shrinks never marks its class (and every test naming it) changed.
            defs[node.name] = "\n".join(
                line
                for number, line in enumerate(lines[start - 1 : end], start)
                if not any(low <= number <= high for low, high in methods)
            )
        else:
            source = "\n".join(lines[start - 1 : end])
            others[source] += 1
            binds[source] = _bound_names(node)
    return defs, others, binds


def changed_symbols(old_text: str | None, new_text: str | None) -> tuple[frozenset[str], str]:
    """The names whose source differs between two copies of one module, and ``""`` or why
    the set is incomplete.

    ``None`` is an absent copy (an added or deleted module). A function, class or
    method contributes its own name; a changed top-level statement the names it binds.
    A method whose own name :func:`reach_names` would drop (a dunder, a short name)
    also contributes its class; a distinctive method name never marks its class. A
    changed definition or top-level statement that still contributes no name a site
    could spell is ``unnamed_change``. One that binds no name (a bare call, an ``if``) is
    ``module_level``; several problems join with ``,``. An unparseable copy is
    ``unparseable:<error>`` with no names.
    """
    empty: tuple[dict[str, str], Counter[str], dict[str, frozenset[str]]] = ({}, Counter(), {})
    try:
        old = _definitions(old_text) if old_text is not None else empty
        new = _definitions(new_text) if new_text is not None else empty
    except _PARSE_ERRORS as exc:
        return frozenset(), f"unparseable:{type(exc).__name__}"
    names: set[str] = set()
    problems: set[str] = set()
    for key in set(old[0]) | set(new[0]):
        if old[0].get(key) == new[0].get(key):
            continue
        owner, _, member = key.rpartition(".")
        contributed = {member}
        if owner and not reach_names(contributed):
            contributed.add(owner)
        names |= contributed
        if not reach_names(contributed):
            problems.add("unnamed_change")
    binds = {**old[2], **new[2]}
    for source in (old[1] - new[1]) + (new[1] - old[1]):
        bound = binds.get(source, frozenset())
        names |= bound
        if not bound:
            problems.add("module_level")
        elif not reach_names(bound):
            problems.add("unnamed_change")
    return frozenset(names | call_site_names(old_text, new_text)), ",".join(sorted(problems))


# --- NF-2026-01146: call-site neighbours of a changed definition -----------------------
# A test stubs a changed symbol by name, but the name need not be redefined by the diff.
# Two kinds of name are touched by a change without being redefined: a callee whose call
# site changed (``f(a, b)`` became ``f(a, b, feedback_reason=...)``), and a same-module
# caller or callee of a changed definition (``evaluate_gate`` calls
# ``normalize_contract``). Both join the changed names, so the reach tier sees them.


def _call_sites(text: str) -> dict[str, frozenset[tuple[str, str]]]:
    """Each top-level def and method of ``text`` with its ``(callee, argument text)`` pairs."""
    tree = ast.parse(text)
    functions: list[tuple[str, ast.AST]] = []
    for node in tree.body:
        if isinstance(node, _DEFS):
            functions.append((node.name, node))
        elif isinstance(node, ast.ClassDef):
            functions.extend(
                (f"{node.name}.{item.name}", item) for item in node.body if isinstance(item, _DEFS)
            )
    sites: dict[str, frozenset[tuple[str, str]]] = {}
    for key, node in functions:
        pairs: set[tuple[str, str]] = set()
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            func = call.func
            if isinstance(func, ast.Name):
                callee = func.id
            elif isinstance(func, ast.Attribute):
                callee = func.attr
            else:
                continue
            arguments = [ast.unparse(arg) for arg in call.args]
            arguments += [f"{kw.arg or '**'}={ast.unparse(kw.value)}" for kw in call.keywords]
            pairs.add((callee, ", ".join(arguments)))
        sites[key] = frozenset(pairs)
    return sites


def _import_bindings(text: str) -> frozenset[str]:
    """The module-level names ``text`` binds by an import or a from-import (alias if any)."""
    tree = ast.parse(text)
    return frozenset(
        name
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for name in _bound_names(node)
    )


def call_site_names(old_text: str | None, new_text: str | None) -> frozenset[str]:
    """The names a test may stub to reach a change that only touches call sites.

    Within each changed definition: every callee the module defines or binds by import whose
    ``(callee, argument list)`` pair the diff added or removed. Within the bound module: the same-module callees and the
    same-module callers of each changed definition. An absent copy (an added or deleted
    module) adds nothing, because its own names already are changed names. An unparseable
    copy adds nothing either; :func:`changed_symbols` names that problem.
    """
    if old_text is None or new_text is None:
        return frozenset()
    try:
        old_defs = _definitions(old_text)[0]
        new_defs = _definitions(new_text)[0]
        old_sites = _call_sites(old_text)
        new_sites = _call_sites(new_text)
    except _PARSE_ERRORS:
        return frozenset()
    module_defs = {key.rsplit(".", 1)[-1] for key in new_defs}
    # Over-selection guard (NF-2026-01146): a moved callee counts only if this module defines
    # it or binds it by import, so ``items.append`` or ``json.dumps`` never becomes a name.
    known = module_defs | _import_bindings(old_text) | _import_bindings(new_text)
    changed = {key for key in set(old_defs) | set(new_defs) if old_defs.get(key) != new_defs.get(key)}
    names: set[str] = set()
    for key in changed:
        leaf = key.rsplit(".", 1)[-1]
        moved = old_sites.get(key, frozenset()) ^ new_sites.get(key, frozenset())
        names |= {callee for callee, _arguments in moved if callee in known}
        names |= {
            callee for callee, _arguments in new_sites.get(key, frozenset()) if callee in module_defs
        }
        names |= {
            caller.rsplit(".", 1)[-1]
            for caller, pairs in new_sites.items()
            if any(callee == leaf for callee, _arguments in pairs)
        }
    return frozenset(names)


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


def reach_names(names: Iterable[str]) -> frozenset[str]:
    """The distinctive changed names, leading underscores stripped, a site must spell."""
    stripped = {name.lstrip("_") for name in names if not name.startswith("__")}
    return frozenset(name for name in stripped if len(name) >= MIN_REACH_NAME_CHARS)


def _spells_change(value: str, wanted: frozenset[str]) -> bool:
    """A string such as ``"pkg.mod.name"`` or ``"_name"`` naming a wanted name."""
    if not value or len(value) > _MAX_REACH_STRING_CHARS:
        return False
    parts = value.split(".")
    return all(part.isidentifier() for part in parts) and any(
        part.lstrip("_") in wanted for part in parts
    )


def reach_sites(tree: ast.AST, leaves: frozenset[str], wanted: frozenset[str]) -> tuple[int, ...]:
    """The lines where ``tree`` names a change.

    An attribute in ``leaves`` (a changed module reached through another object,
    ``server.core``), or a name, an attribute or a dotted string naming one of
    ``wanted`` once leading underscores are stripped.
    """
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            hit = node.attr in leaves or node.attr.lstrip("_") in wanted
        elif isinstance(node, ast.Name):
            hit = node.id.lstrip("_") in wanted
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            hit = _spells_change(node.value, wanted)
        else:
            continue
        if hit:
            lines.add(int(getattr(node, "lineno", 0)))
    return tuple(sorted(lines))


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


def nodes_holding(
    spans: Sequence[tuple[str, int, int]], lines: Iterable[int]
) -> frozenset[str] | None:
    """The node suffixes whose spans hold ``lines``; ``None`` when a line is in none."""
    held: set[str] = set()
    for line in lines:
        inside = [suffix for suffix, start, end in spans if start <= line <= end]
        if not inside:
            return None
        held.update(inside)
    return frozenset(held)


def _reach_hit(
    item: tuple[str, Path],
    modules: Sequence[str],
    binding: Sequence[str],
    leaves: frozenset[str],
    wanted: frozenset[str],
) -> ReachHit | None:
    test, path = item
    changed_leaves = [module.rsplit(".", 1)[-1].encode("utf-8") for module in modules]
    binders = {name.rsplit(".", 1)[-1].encode("utf-8") for name in binding}
    # A leaf only counts as an attribute (``server.core``), so its needle is ``.core``:
    # bare ``core`` would also match ``score`` in most of the test tree.
    needles = [f".{leaf}".encode("utf-8") for leaf in leaves]
    needles += [name.encode("utf-8") for name in wanted]
    try:
        with open(path, "rb") as handle:
            data = handle.read(DIRECT_SCAN_MAX_BYTES + 1)
    except OSError:
        return ReachHit(test, True, None)  # the direct tier runs an unreadable file
    if not any(binder in data for binder in binders) or not any(n in data for n in needles):
        return None
    mentions_changed = any(leaf in data for leaf in changed_leaves)
    if len(data) > DIRECT_SCAN_MAX_BYTES:
        return ReachHit(test, mentions_changed, None)
    try:
        tree = ast.parse(data)
    except _PARSE_ERRORS:
        return ReachHit(test, mentions_changed, None)  # unknown binding: run it whole
    if not binds_module(tree, binding):
        return None
    sites = reach_sites(tree, leaves, wanted)
    if not sites:
        return None
    held = nodes_holding(collected_node_spans(tree), sites)
    return ReachHit(test, binds_module(tree, modules), held)


def scan_reach(
    candidates: Sequence[tuple[str, Path]],
    modules: Sequence[str],
    reexporters: Sequence[str],
    leaves: frozenset[str],
    wanted: frozenset[str],
    *,
    workers: int,
) -> tuple[ReachHit, ...]:
    """The tests of ``candidates`` that reach a change, in ``candidates`` order.

    ``leaves`` are the changed modules' last names and their import aliases;
    ``wanted`` the :func:`reach_names` of the changed names and their aliases.
    """
    if not modules or not candidates:
        return ()
    binding = tuple(dict.fromkeys((*modules, *reexporters)))
    found = _map(
        lambda item: _reach_hit(item, modules, binding, leaves, wanted), candidates, workers
    )
    return tuple(hit for hit in found if hit is not None)
