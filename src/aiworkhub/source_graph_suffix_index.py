"""Suffix lookups for cross-file import resolution (NF-2026-03079).

Every cross-file import match in ``source_graph`` is ``str.endswith`` on a
casefolded, extension-free path, and scanning every module per import made a
cold build quadratic (grpc: 298 M ``str.endswith`` calls in one pass).
:class:`SuffixIndex` answers "which keys end with S" by keeping the keys
reversed and sorted and bisecting for the prefix ``reversed(S)``: one
O(n log n) build per resolver pass, then O(log n + hits) per lookup.

Lookups return positions into the caller's own sequence, ascending, so a
caller keeps the order its module query returned and every "exactly one hit"
decision. Normalization stays in ``source_graph``; this module never imports it.

:class:`PythonImportResolver` stands on those lookups: it decides what an
imported Python name or member is, following re-exports, for the two resolver
passes in ``source_graph_cross_file``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence

from . import parallelism
from .source_graph_ast import AMBIGUOUS, EXTRACTED, EXTRACTOR_ID, INFERRED

__all__ = [
    "ImportFileIndex",
    "PythonImportResolver",
    "PythonModuleIndex",
    "SuffixIndex",
    "python_exports",
]

_PACKAGE_INIT = "/__init__"
_REEXPORT_DEPTH = 5
# A caller parses in about 40 ms and the spawn pool needs about 3 s to start.
_PARSE_POOL_MIN_FILES = 128
# Top-level name -> its (kind, qualname) definitions.
_Definitions = dict[str, set[tuple[str, str]]]
# (edge kind, line, column, name, receiver) -> import targets proven there.
_Accesses = Mapping[tuple[object, ...], Iterable[str]]


class SuffixIndex:
    """Positions whose key ends with a suffix (plain, unbounded ``str.endswith``)."""

    __slots__ = ("_positions", "_reversed")

    def __init__(self, entries: Iterable[tuple[str, int]]) -> None:
        pairs = sorted((key[::-1], position) for key, position in entries)
        self._reversed = [key for key, _ in pairs]
        self._positions = [position for _, position in pairs]

    def ending_with(self, suffix: str) -> set[int]:
        """Every position with a key ending in ``suffix``; one key per hit is visited."""

        needle = suffix[::-1]
        keys = self._reversed
        hits: set[int] = set()
        index = bisect_left(keys, needle)
        while index < len(keys) and keys[index].startswith(needle):
            hits.add(self._positions[index])
            index += 1
        return hits


class PythonModuleIndex:
    """Module files by the ``/`` path suffix a dotted Python import names.

    A module's key is ``"/" + stem`` (casefolded, ``\\`` -> ``/``, ``.py``
    removed) and, for a package ``.../__init__``, also ``"/" + package``. One
    lookup of ``"/" + suffix`` is therefore "the stem equals the suffix or ends
    with it at a ``/`` boundary, with or without a trailing ``/__init__``". A
    suffix without a ``/`` is never evidence: ``import ast`` must not match
    ``source_graph_ast.py``.
    """

    __slots__ = ("_index", "modules")

    def __init__(self, modules: Sequence[str]) -> None:
        self.modules = list(modules)
        entries: list[tuple[str, int]] = []
        for position, path in enumerate(self.modules):
            stem = path.replace("\\", "/").casefold()
            if stem.endswith(".py"):
                stem = stem[:-3]
            entries.append(("/" + stem, position))
            if stem.endswith(_PACKAGE_INIT):
                entries.append(("/" + stem[: -len(_PACKAGE_INIT)], position))
        self._index = SuffixIndex(entries)

    def files_at(self, suffix: str) -> list[str]:
        """Module paths, in input order, whose path ends at ``suffix``."""

        return self.ending_at(suffix) if "/" in suffix else []

    def ending_at(self, suffix: str) -> list[str]:
        """``files_at`` for a caller that rules out bare-name look-alikes itself."""

        hits = self._index.ending_with("/" + suffix.casefold())
        return [self.modules[position] for position in sorted(hits)]


class ImportFileIndex:
    """``source_graph._normalized_import_matches_file`` against many files at once.

    ``file_forms[i]`` is ``_normalized_candidate_file`` of candidate ``i``
    (``None`` never matches). A target form ``(bare_stem, suffixes)`` matches a
    file when the bare stem equals the file's stem or the file's extension-free
    path ends with any suffix -- NOT bounded at ``/``, exactly the pairwise rule.
    """

    __slots__ = ("_stems", "_suffixes")

    def __init__(self, file_forms: Iterable[tuple[str, str] | None]) -> None:
        self._stems: dict[str, list[int]] = {}
        entries: list[tuple[str, int]] = []
        for position, form in enumerate(file_forms):
            if form is None:
                continue
            self._stems.setdefault(form[0], []).append(position)
            entries.append((form[1], position))
        self._suffixes = SuffixIndex(entries)

    def matching(self, target_form: tuple[str, tuple[str, ...]] | None) -> list[int]:
        """Ascending candidate positions the normalized target matches."""

        if target_form is None:
            return []
        bare_stem, suffixes = target_form
        hits = set(self._stems.get(bare_stem, ())) if bare_stem else set()
        for suffix in suffixes:
            hits |= self._suffixes.ending_with(suffix)
        return sorted(hits)


def python_exports(conn: sqlite3.Connection, paths: Iterable[str]) -> set[tuple[str, ...]]:
    """What other files can bind to in ``paths``: (file, kind, name, qualname or import target).

    Read before and after a file is rewritten; the difference is what
    :meth:`PythonImportResolver.scope` turns into the edges to look at again.
    """

    return {
        tuple(row) for row in conn.execute(
            "SELECT file_path, kind, name, CASE kind WHEN 'import' THEN signature ELSE qualname END "
            "FROM entities WHERE file_path IN (SELECT value FROM json_each(?)) AND extractor=? "
            "AND +kind IN ('module','class','function','method','attribute','import')",
            (json.dumps(sorted(paths)), EXTRACTOR_ID),
        )
    }


class PythonImportResolver:
    """Exact targets of imported names and members, for one resolver pass.

    An import row says which module a local name comes from; that module's own
    top-level definitions and re-exports say what the name is there. Module
    lookup follows Python: a relative import names one place, an absolute one
    any file it could be imported as from some source root, and a bare
    standard library name never means a repository file.

    ``bind`` parses a caller only when an import row and the target module
    agree that a link is possible (or an existing link stopped being exact).
    Parsing then proves which binding the name has at that very expression.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._paths = {
            str(row[0]) for row in conn.execute(
                "SELECT e.file_path FROM entities e JOIN files f ON f.file_path=e.file_path "
                "WHERE e.kind='module' AND f.language='python'"
            )
        }
        self._index = PythonModuleIndex(sorted(self._paths))
        self._modules: dict[str, tuple[_Definitions, dict[str, set[str]]]] = {}
        self._exports: dict[tuple[str, str, int], set[tuple[str, str]]] = {}
        self._candidates: dict[tuple[str, str, bool], set[str]] = {}
        self._accesses: dict[str, _Accesses] = {}

    def _module_files(self, importer: str, module: str) -> list[str]:
        body = module.lstrip(".")
        level = len(module) - len(body)
        suffix = body.replace(".", "/")
        folder = importer.split("/")[:-1]
        if level:
            if level > len(folder) + 1:
                return []
            stem = "/".join([*folder[: len(folder) + 1 - level], *filter(None, [suffix])])
            return [
                path for path in (f"{stem}.py", f"{stem}/__init__.py".lstrip("/"))
                if path in self._paths
            ]
        if not body or body in sys.stdlib_module_names:
            return []
        found = []
        for path in self._index.ending_at(suffix):
            stem = path.removesuffix(".py").removesuffix(_PACKAGE_INIT)
            root = stem.removesuffix(suffix).rstrip("/")
            # Inside a package the module has a longer absolute name; the short
            # one works only for a script started from that same folder.
            nested = f"{root}/__init__.py" in self._paths and root != "/".join(folder)
            if stem.endswith(suffix) and path != importer and not nested:
                found.append(path)
        return found

    def _module(self, path: str) -> tuple[_Definitions, dict[str, set[str]]]:
        """The module's top-level definitions, and its imports by local name."""

        known = self._modules.get(path)
        if known is None:
            definitions: _Definitions = {}
            imports: dict[str, set[str]] = {}
            for kind, name, qualname, signature in self._conn.execute(
                "SELECT kind, name, qualname, signature FROM entities WHERE file_path=? "
                "AND +kind IN ('class','function','attribute','import')", (path,),
            ):
                if kind == "import":
                    imports.setdefault(name, set()).add(signature)
                    if signature.startswith(f"{name}."):  # ``import a.b`` binds ``a``.
                        imports[name].add(name)
                elif "." not in qualname[len(path) + 1:]:
                    definitions.setdefault(name, set()).add((kind, qualname))
            known = self._modules[path] = definitions, imports
        return known

    def _exported(self, path: str, name: str, depth: int) -> set[tuple[str, str]]:
        """What ``name`` is in the module ``path``, through at most ``depth`` re-exports."""

        key = path, name, depth
        found = self._exports.get(key)
        if found is None:
            definitions, imports = self._module(path)
            found = set(definitions.get(name, ()))
            if depth and all(kind == "attribute" for kind, _ in found):
                for signature in imports.get(name, ()):
                    found |= self._named(path, signature, depth - 1)
                if not found and not name.startswith("_"):
                    for signature in imports.get("*", ()):
                        found |= self._named(path, signature[:-1] + name, depth - 1)
            self._exports[key] = found
        return found

    def _named(self, importer: str, target: str, depth: int = _REEXPORT_DEPTH) -> set[tuple[str, str]]:
        """(kind, qualname) of every definition ``from <module> import <name>`` can mean."""

        module, _, name = target.rpartition(".")
        if not module.strip("."):  # ``..name``: every dot belongs to the package.
            module = target[: len(target) - len(name)]
        return {
            item for path in self._module_files(importer, module)
            for item in self._exported(path, name, depth)
        }

    def candidates(self, importer: str, target: str, *, attributes: bool) -> set[str]:
        """Qualnames the dotted ``target`` of ``importer`` can be; one means exact."""

        key = importer, target, attributes
        found = self._candidates.get(key)
        if found is None:
            named = self._named(importer, target)
            if not named:  # ``ImportedClass.member``
                owners = self._named(importer, target.rpartition(".")[0])
                if len(owners) == 1 and next(iter(owners))[0] == "class":
                    member = f"{next(iter(owners))[1]}.{target.rpartition('.')[2]}"
                    named = {
                        (kind, member) for (kind,) in self._conn.execute(
                            "SELECT kind FROM entities WHERE qualname=? "
                            "AND +kind IN ('method','class','attribute')", (member,),
                        )
                    }
            found = {qualname for kind, qualname in named if kind != "attribute"}
            if attributes and not found:
                found = {qualname for _, qualname in named}
            self._candidates[key] = found
        return found

    def bind(
        self,
        edge_kind: str,
        read_source: Callable[[str], str],
        parse: Callable[[str], _Accesses],
        *,
        files: set[str] | None = None,
        names: set[str] | None = None,
    ) -> int:
        """Bind, move or clear the ``edge_kind`` edges in scope; return how many got a target.

        Without both ``files`` and ``names`` every Python edge is in scope.
        Only an edge whose target really differs is written. ``read_source``
        runs here (it reads through this connection); ``parse``, the costly
        part, runs on a process pool when enough callers are in doubt.
        """

        sql = (
            "SELECT e.id, e.file_path, e.line, e.source_col, e.receiver_name, e.dst_name, "
            "e.dst_qualname, e.evidence_label, e.confidence "
            "FROM edges e JOIN files f ON f.file_path=e.file_path "
            "WHERE e.extractor=? AND f.language='python' AND e.kind=? "
        )
        params = [EXTRACTOR_ID, edge_kind]
        if files is not None and names is not None:
            sql += (
                "AND (e.file_path IN (SELECT value FROM json_each(?)) "
                "OR e.dst_name IN (SELECT value FROM json_each(?)))"
            )
            params += [json.dumps(sorted(files)), json.dumps(sorted(names))]
        attributes = edge_kind == "references"
        in_doubt = []
        for edge, path, line, column, receiver, name, bound, label, confidence in (
            self._conn.execute(sql, params)
        ):
            signatures = self._module(path)[1].get(receiver or name)
            if not signatures or (bound and bound.startswith(f"{path}.")):
                continue
            member = f".{name}" if receiver else ""
            current = {bound} if bound else set()
            if any(
                self.candidates(path, signature + member, attributes=attributes) != current
                for signature in signatures
            ):
                access = (edge_kind, line, column, name, receiver)
                in_doubt.append((edge, path, access, member, current, label, confidence))
        unread = sorted({row[1] for row in in_doubt} - self._accesses.keys())
        parsed, _telemetry = parallelism.process_map(
            parse, [read_source(path) for path in unread], min_jobs=_PARSE_POOL_MIN_FILES,
        )
        self._accesses.update(zip(unread, parsed))
        updates: list[tuple[str | None, str, float, int]] = []
        for edge, path, access, member, current, label, confidence in in_doubt:
            proven = {
                target
                for signature in self._accesses[path].get(access, ())
                for target in self.candidates(path, signature + member, attributes=attributes)
            }
            if proven == current or (len(proven) != 1 and not current):
                continue
            exact = proven.pop() if len(proven) == 1 else None
            if label != INFERRED:  # A direct call: its label says whether it is bound.
                label, confidence = (EXTRACTED, 1.0) if exact else (AMBIGUOUS, 0.4)
            updates.append((exact, label, confidence, edge))
        self._conn.executemany(
            "UPDATE edges SET dst_qualname=?, evidence_label=?, confidence=? WHERE id=?", updates
        )
        return sum(update[0] is not None for update in updates)

    def scope(
        self, before: set[tuple[str, ...]] | None, paths: set[str]
    ) -> tuple[set[str] | None, set[str] | None]:
        """The files and target names whose edges a rewrite of ``paths`` can move.

        ``before`` is :func:`python_exports` of ``paths`` before the rewrite;
        ``None`` (a full build) puts every edge in scope, and so does a change
        no name can describe: a star import, or a folder becoming a package.
        A moved name reaches further files through their re-exports of it.
        """

        if before is None:
            return None, None
        moved = before ^ python_exports(self._conn, paths)
        if any(
            name == "*" or (kind == "module" and path.endswith("__init__.py"))
            for path, kind, name, _ in moved
        ):
            return None, None
        files = set(paths)
        names = {
            name for path, kind, name, target in moved
            if kind != "import" or self._named(path, target)
        }
        imports = [(path, name, target) for path, kind, name, target in moved if kind == "import"]
        if names:
            imports += self._conn.execute(
                "SELECT file_path, name, signature FROM entities WHERE kind='import' AND extractor=?",
                (EXTRACTOR_ID,),
            ).fetchall()
        size = -1
        while size != len(names):
            size = len(names)
            for path, name, target in imports:
                if target.rpartition(".")[2] in names:
                    files.add(path)
                    names.add(name)
        return files, names
