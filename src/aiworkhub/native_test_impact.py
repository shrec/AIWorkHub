"""Accept neighbours of changed non-Python files (NF-2026-02584).

The impact map only knows what the pytest recorder saw, so a changed C or JS file had no
neighbour tests. :func:`plan_native` answers for every changed non-Python path the
recorder does not cover, and :mod:`aiworkhub.accept_neighbour_tests` runs the answer.

Each path is decided by the first rule that applies:

1. ``python_recorder``: the recorded map covers it, nothing is added here;
2. ``compile_commands``: a declared ``mapping`` row, or the compile database -- the test
   targets that compile the file, include it (transitively) or link a target that does;
3. ``source_graph``: the test files in the reverse closure of the Source Graph edges,
   plus what its testmap relates. Only static edges are visible to it, and only for the
   languages whose imports name files (C family, JS/TS);
4. ``full_fallback``: anything else. One such path runs the declared full test command
   instead of any subset; it never means "no tests".

The project declares its commands under ``test_impact`` in ``.aiworkhub/project.json``
(read from the canonical root, so a candidate cannot narrow its own gate)::

    {"test_impact": {
        "full_test_command": "ctest --test-dir build --output-on-failure",
        "target_test_command": "ctest --test-dir build --output-on-failure -R ^{target}$",
        "test_file_command": "node --test {test}",
        "prepare_commands": ["cmake -S . -B build", "cmake --build build"],
        "compile_commands": "build/compile_commands.json",
        "test_targets": ["test_*"],
        "links": {"test_math": ["math"]},
        "mapping": [{"paths": ["proto/**"], "targets": ["test_proto"]}]}}

Only ``full_test_command`` is required. A malformed section refuses the run; without the
section no native command is known, and the evidence says so.

A native entry is one self-describing argv token (:func:`encode_entry`) that carries its
commands, so it survives the neighbour lane's string selections and the post-accept queue;
:func:`expand_command` turns it back into commands just before the run.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from .neighbour_select import (
    CONTRACT_TIER_PREFIX,
    LANE_IMPACT_MAP,
    LANE_STRUCTURAL,
    NeighbourSelection,
    _segment_matches,
    _valid_root_glob,
    glob_matches,
)
from .repository_state import PROJECT_MANIFEST_REL

METHOD_PYTHON_RECORDER = "python_recorder"
METHOD_SOURCE_GRAPH = "source_graph"
METHOD_COMPILE_COMMANDS = "compile_commands"
METHOD_FULL_FALLBACK = "full_fallback"
# A plan mixing methods is named by its least certain one; the path rows keep their own.
_METHOD_ORDER = (
    METHOD_FULL_FALLBACK, METHOD_SOURCE_GRAPH, METHOD_COMPILE_COMMANDS, METHOD_PYTHON_RECORDER,
)
DECLARATION_KEY = "test_impact"
ENTRY_PREFIX = "native-test:"
REFUSED_PREFIX = "native-refused:"
FULL_LABEL = "full"
UNDECLARED_REASON = "full_test_command_undeclared"
DEFAULT_COMPILE_COMMANDS = ("compile_commands.json", "build/compile_commands.json")

# Every input is bounded; going over a bound is a named full fallback, never a cut.
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_COMPILE_DB_BYTES = 64 * 1024 * 1024
MAX_COMPILE_ENTRIES = 20_000
MAX_SOURCE_BYTES = 4 * 1024 * 1024
MAX_INCLUDE_FILES = 50_000
MAX_GRAPH_ROWS = 200_000
MAX_CLOSURE_FILES = 5_000
MAX_NATIVE_ENTRIES = 64
MAX_DECLARED_ITEMS = 256
MAX_COMMAND_CHARS = 2_000
MAX_REPORTED_PATHS = 50

_C_SUFFIXES = (
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".ipp", ".tpp", ".m", ".mm",
)
_JS_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts")
_TEST_FILE_STEM = re.compile(r"(?:^|[._-])(?:test|spec)s?(?:[._-]|$)", re.IGNORECASE)
_SAFE_TARGET = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SAFE_TEST_FILE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
# CMake names an object ``CMakeFiles/<target>.dir/...``; Meson ``<target>.p/...``.
_OBJECT_TARGET = re.compile(
    r"(?:^|/)(?:CMakeFiles/([^/\n]+)\.dir|([^/\n]+)\.p)/", re.MULTILINE
)
_INCLUDE = re.compile(
    r'^[ \t]*#[ \t]*(?:include|include_next|import)\b[ \t]*(?:"([^"\n]+)"|<([^>\n]+)>|(\S+))',
    re.MULTILINE,
)
_BUILD_FILES = ("CMakeLists.txt", "meson.build")


class DeclarationError(ValueError):
    """The project's ``test_impact`` section is malformed; the message names the cause."""


class NativeRefusal(ValueError):
    """A native entry that must not run as a subset; the message names the cause."""


class _Unmapped(Exception):
    """No rule maps this path to tests; the message names why."""


@dataclass(frozen=True)
class Declaration:
    """The validated ``test_impact`` section of the project manifest."""

    full_test_command: str
    target_test_command: str = ""
    test_file_command: str = ""
    prepare_commands: tuple[str, ...] = ()
    compile_commands: str = ""
    test_targets: tuple[str, ...] = ()
    links: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    mapping: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = ()


_DECLARATION_KEYS = frozenset(item.name for item in fields(Declaration))


def _command(value: Any, name: str, placeholder: str = "") -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > MAX_COMMAND_CHARS
        or any(ord(char) < 32 for char in value)
    ):
        raise DeclarationError(f"{name}_invalid")
    if placeholder and placeholder not in value:
        raise DeclarationError(f"{name}_missing_placeholder:{placeholder}")
    return value.strip()


def _strings(value: Any, name: str, *, empty_ok: bool = False) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > MAX_DECLARED_ITEMS
        or not all(isinstance(item, str) and item for item in value)
        or not (value or empty_ok)
    ):
        raise DeclarationError(f"{name}_invalid")
    return tuple(dict.fromkeys(value))


def _targets(value: Any, name: str, *, empty_ok: bool = False) -> tuple[str, ...]:
    names = _strings(value, name, empty_ok=empty_ok)
    if not all(_SAFE_TARGET.fullmatch(item) for item in names):
        raise DeclarationError(f"{name}_invalid")
    return names


def load_declaration(root: Path) -> Declaration | None:
    """``root``'s ``test_impact`` section, ``None`` when undeclared; malformed raises."""
    try:
        with (root / PROJECT_MANIFEST_REL).open("rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise DeclarationError(f"manifest_unreadable:{type(exc).__name__}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise DeclarationError("manifest_too_large")
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        raise DeclarationError("manifest_invalid_json") from exc
    if not isinstance(manifest, dict):
        raise DeclarationError("manifest_not_an_object")
    if DECLARATION_KEY not in manifest:
        return None
    section = manifest[DECLARATION_KEY]
    if not isinstance(section, dict):
        raise DeclarationError("section_not_an_object")
    unknown = sorted(set(section) - _DECLARATION_KEYS)
    if unknown:
        raise DeclarationError(f"unknown_key:{unknown[0][:40]}")
    values: dict[str, Any] = {
        "full_test_command": _command(section.get("full_test_command"), "full_test_command")
    }
    for name, placeholder in (("target_test_command", "{target}"), ("test_file_command", "{test}")):
        if name in section:
            values[name] = _command(section[name], name, placeholder)
    if "prepare_commands" in section:
        values["prepare_commands"] = tuple(
            _command(item, "prepare_commands")
            for item in _strings(section["prepare_commands"], "prepare_commands")
        )
    if "compile_commands" in section:
        values["compile_commands"] = _relative_file(section["compile_commands"])
    if "test_targets" in section:
        values["test_targets"] = _strings(section["test_targets"], "test_targets")
    if "links" in section:
        links = section["links"]
        if not isinstance(links, dict) or len(links) > MAX_DECLARED_ITEMS:
            raise DeclarationError("links_invalid")
        values["links"] = {
            _targets([name], "links")[0]: _targets(linked, "links", empty_ok=True)
            for name, linked in links.items()
        }
    if "mapping" in section:
        values["mapping"] = _mapping(section["mapping"])
    return Declaration(**values)


def _relative_file(value: Any) -> str:
    from .accept_neighbour_tests import _canonical_path

    path = _canonical_path(value) if isinstance(value, str) else None
    if path is None:
        raise DeclarationError("compile_commands_path_invalid")
    return path


def _mapping(value: Any) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    if not isinstance(value, list) or len(value) > MAX_DECLARED_ITEMS:
        raise DeclarationError("mapping_invalid")
    rows: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"paths", "targets"}:
            raise DeclarationError("mapping_row_invalid")
        globs = _strings(row["paths"], "mapping_paths")
        if not all(_valid_root_glob(glob) for glob in globs):
            raise DeclarationError("mapping_paths_invalid")
        rows.append((globs, _targets(row["targets"], "mapping_targets")))
    return tuple(rows)


# --- the compile database -------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    """One compile entry: its repo-relative source, its target and its include roots."""

    source: str
    target: str
    quote_dirs: tuple[str, ...]
    include_dirs: tuple[str, ...]
    forced: tuple[str, ...]


def _mtime_ns(path: Path) -> int:
    """``path``'s mtime, ``-1`` when absent."""
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return -1


class CompileIndex:
    """Which targets compile or include a file, read from one ``compile_commands.json``."""

    def __init__(self, root: Path, database: Path) -> None:
        self._roots = tuple(dict.fromkeys((os.path.abspath(root), os.path.realpath(root))))
        self._includes: dict[str, tuple[tuple[tuple[str, bool], ...], bool]] = {}
        self._repo_names: dict[str, str | None] = {}
        self._closures: dict[Any, tuple[frozenset[str], frozenset[str], bool]] = {}
        self.units = self._load(database)
        self._refuse_stale(root, database)

    def _load(self, database: Path) -> tuple[_Unit, ...]:
        try:
            with database.open("rb") as handle:
                raw = handle.read(MAX_COMPILE_DB_BYTES + 1)
        except OSError as exc:
            raise _Unmapped(f"compile_commands_unreadable:{type(exc).__name__}") from exc
        if len(raw) > MAX_COMPILE_DB_BYTES:
            raise _Unmapped("compile_commands_too_large")
        try:
            rows = json.loads(raw)
        except ValueError as exc:
            raise _Unmapped("compile_commands_invalid_json") from exc
        if not isinstance(rows, list) or not rows:
            raise _Unmapped("compile_commands_empty")
        if len(rows) > MAX_COMPILE_ENTRIES:
            raise _Unmapped(f"compile_commands_over_limit:{len(rows)}>{MAX_COMPILE_ENTRIES}")
        units = (self._unit(row, database.parent) for row in rows)
        return tuple(unit for unit in units if unit is not None)

    def _unit(self, row: Any, base: Path) -> _Unit | None:
        """One entry; ``None`` for a source outside the repository (a fetched dependency)."""
        if not isinstance(row, Mapping) or not isinstance(row.get("file"), str):
            raise _Unmapped("compile_commands_entry_invalid")
        directory = os.path.join(base, str(row.get("directory") or ""))
        source = self._relative(os.path.join(directory, row["file"]))
        if source is None:
            return None
        arguments = _arguments(row)
        output = row.get("output")
        if not isinstance(output, str) or not output:
            # ``-o`` also prefixes other options, so every value is joined and searched.
            output = "\n".join(value for _flag, value in _options(arguments, ("-o", "/Fo")))
        match = _OBJECT_TARGET.search(output.replace("\\", "/"))
        if match is None:
            raise _Unmapped(f"compile_commands_target_unknown:{source}")

        def dirs(*flags: str) -> tuple[str, ...]:
            return tuple(
                os.path.normpath(os.path.join(directory, value))
                for _flag, value in _options(arguments, flags)
            )

        return _Unit(
            source, match.group(1) or match.group(2),
            dirs("-iquote"), dirs("-I", "/I", "-isystem", "-idirafter"), dirs("-include", "/FI"),
        )

    def _refuse_stale(self, root: Path, database: Path) -> None:
        """A build file edited after the database was written makes its targets unknown."""
        written = _mtime_ns(database)
        directories = {""}
        for unit in self.units:
            parts = unit.source.split("/")[:-1]
            directories.update("/".join(parts[:depth]) for depth in range(1, len(parts) + 1))
        for directory in sorted(directories):
            for name in _BUILD_FILES:
                if _mtime_ns(root / directory / name) > written:
                    raise _Unmapped(f"compile_commands_stale:{posixpath.join(directory, name)}")

    def _relative(self, path: str) -> str | None:
        """``path`` relative to the repository, posix form; ``None`` when outside it."""
        if path in self._repo_names:
            return self._repo_names[path]
        found: str | None = None
        for form in dict.fromkeys((os.path.abspath(path), os.path.realpath(path))):
            for base in self._roots:
                try:
                    relative = os.path.relpath(form, base).replace("\\", "/")
                except ValueError:  # another Windows drive
                    continue
                if relative != ".." and not relative.startswith("../"):
                    found = found or relative
        self._repo_names[path] = found
        return found

    def _directives(self, path: str) -> tuple[tuple[tuple[str, bool], ...], bool]:
        """``((name, quoted) includes, opaque)``; opaque when not all includes are known."""
        if path not in self._includes:
            if len(self._includes) >= MAX_INCLUDE_FILES:
                raise _Unmapped(f"include_scan_over_limit:{MAX_INCLUDE_FILES}")
            try:
                with open(path, encoding="utf-8", errors="replace") as handle:
                    text = handle.read(MAX_SOURCE_BYTES + 1)
            except OSError:
                self._includes[path] = ((), True)
            else:
                found = _INCLUDE.findall(text)
                self._includes[path] = (
                    tuple((quoted or angled, bool(quoted)) for quoted, angled, _m in found
                          if quoted or angled),
                    len(text) > MAX_SOURCE_BYTES or any(macro for _q, _a, macro in found),
                )
        return self._includes[path]

    def _closure(self, unit: _Unit) -> tuple[frozenset[str], frozenset[str], bool]:
        """``(repository files, unresolved include names, opaque)`` of one entry."""
        key = (unit.source, unit.quote_dirs, unit.include_dirs, unit.forced)
        if key in self._closures:
            return self._closures[key]
        files: set[str] = {unit.source}
        unresolved: set[str] = set()
        opaque = False
        pending = [os.path.join(self._roots[0], unit.source), *unit.forced]
        seen: set[str] = set()
        while pending:
            current = os.path.normpath(pending.pop())
            if current in seen:
                continue
            seen.add(current)
            relative = self._relative(current)
            if relative is None:  # a system or fetched header: not repository content
                continue
            files.add(relative)
            names, unknown = self._directives(current)
            opaque = opaque or unknown
            for name, quoted in names:
                searched = (
                    (os.path.dirname(current), *unit.quote_dirs) if quoted else ()
                ) + unit.include_dirs
                target = next(
                    (hit for base in searched if os.path.isfile(hit := os.path.join(base, name))),
                    None,
                )
                if target is None:
                    unresolved.add(posixpath.basename(name.replace("\\", "/")))
                else:
                    pending.append(target)
        self._closures[key] = (frozenset(files), frozenset(unresolved), opaque)
        return self._closures[key]

    def targets_using(self, path: str) -> set[str]:
        """The targets that compile or include ``path``.

        An entry whose includes are not all known counts as using every file, and an
        include that resolves nowhere counts as ``path`` when their basenames match.
        """
        from .accept_neighbour_tests import _path_key

        key, name = _path_key(path), _path_key(posixpath.basename(path))
        found: set[str] = set()
        known = False
        for unit in self.units:
            files, unresolved, opaque = self._closure(unit)
            if key in map(_path_key, files) or name in map(_path_key, unresolved):
                known = True
                found.add(unit.target)
            elif opaque:
                found.add(unit.target)
        if not known:
            raise _Unmapped("not_in_compile_commands")
        return found

    def test_targets(self, globs: Sequence[str]) -> set[str]:
        """The declared test targets, else those named as, or compiling, a test file."""
        names = {unit.target for unit in self.units}
        if globs:
            return {name for name in names if any(_segment_matches(g, name) for g in globs)}
        tests = {unit.target for unit in self.units if _is_test_file(unit.source)}
        return tests | {name for name in names if _TEST_FILE_STEM.search(name)}


def _arguments(row: Mapping[str, Any]) -> list[str]:
    arguments = row.get("arguments")
    if isinstance(arguments, list) and all(isinstance(item, str) for item in arguments):
        return list(arguments)
    command = row.get("command")
    if not isinstance(command, str):
        raise _Unmapped("compile_commands_entry_invalid")
    try:  # non-posix: a Windows path keeps its backslashes
        return [token.replace('"', "") for token in shlex.split(command, posix=False)]
    except ValueError as exc:
        raise _Unmapped("compile_commands_command_unparseable") from exc


def _options(arguments: Sequence[str], flags: Sequence[str]) -> list[tuple[str, str]]:
    """Every ``(flag, value)`` of ``flags``, joined (``-Iinc``) or separate (``-I inc``)."""
    found: list[tuple[str, str]] = []
    for index, argument in enumerate(arguments):
        for flag in flags:
            if argument == flag and index + 1 < len(arguments):
                found.append((flag, arguments[index + 1]))
            elif argument.startswith(flag) and len(argument) > len(flag):
                found.append((flag, argument[len(flag):]))
            else:
                continue
            break
    return found


def _compile_targets(index: CompileIndex, declaration: Declaration, path: str) -> tuple[str, ...]:
    """The test targets that compile, include or link ``path``.

    The database does not record link edges. A target that is no test target may be a
    library, so it is followed only when ``links`` is declared for every test target.
    """
    using = index.targets_using(path)
    tests = index.test_targets(declaration.test_targets)
    others = using - tests
    selected = using & tests
    if others:
        undeclared = sorted(tests - set(declaration.links))
        if undeclared:
            raise _Unmapped(f"link_relation_undeclared:{sorted(others)[0]}:{undeclared[0]}")
        selected |= {test for test in tests if _linked(test, declaration.links) & others}
    if not selected:
        raise _Unmapped("no_test_target_uses_path")
    return tuple(sorted(selected))


def _linked(target: str, links: Mapping[str, Sequence[str]]) -> set[str]:
    found: set[str] = set()
    pending = [target]
    while pending:
        for name in links.get(pending.pop(), ()):
            if name not in found:
                found.add(name)
                pending.append(name)
    return found


# --- Source Graph ---------------------------------------------------------------------


def _is_test_file(path: str) -> bool:
    """A test by its file name; a helper inside a test directory is not one."""
    return _TEST_FILE_STEM.search(posixpath.splitext(posixpath.basename(path))[0]) is not None


def _graph_closure(root: Path, path: str) -> set[str]:
    """``path`` and every indexed file that reaches it over the Source Graph's edges."""
    from . import source_graph

    with closing(source_graph.connect(source_graph.resolve_db_path(root), read_only=True)) as conn:
        indexed = [str(row[0]) for row in conn.execute(
            "SELECT file_path FROM files ORDER BY file_path LIMIT ?", (MAX_GRAPH_ROWS + 1,)
        )]
        unresolved = conn.execute(
            "SELECT DISTINCT e.file_path, e.dst_name FROM edges e "
            "JOIN files f ON f.file_path = e.file_path "
            "WHERE e.kind = 'imports' AND e.dst_qualname IS NULL AND f.language <> 'python' "
            "LIMIT ?", (MAX_GRAPH_ROWS + 1,),
        ).fetchall()
        if max(len(indexed), len(unresolved)) > MAX_GRAPH_ROWS:
            raise _Unmapped(f"source_graph_over_limit:{MAX_GRAPH_ROWS}")
        by_name: dict[str, list[str]] = {}
        for file in indexed:
            by_name.setdefault(posixpath.basename(file), []).append(file)
        importers: dict[str, set[str]] = {}
        for row in unresolved:
            for target in _import_targets(str(row[0]), str(row[1]), by_name):
                importers.setdefault(target, set()).add(str(row[0]))
        closure, pending = {path}, [path]
        while pending:
            current = pending.pop()
            users = {str(row[0]) for row in conn.execute(
                "SELECT DISTINCT e.file_path FROM entities t "
                "JOIN edges e ON e.dst_qualname = t.qualname WHERE t.file_path = ?", (current,)
            )}
            for user in sorted((users | importers.get(current, set())) - closure):
                closure.add(user)
                pending.append(user)
            if len(closure) > MAX_CLOSURE_FILES:
                raise _Unmapped(f"source_graph_closure_over_limit:{MAX_CLOSURE_FILES}")
    return closure


def _import_targets(importer: str, name: str, by_name: Mapping[str, Sequence[str]]) -> set[str]:
    """The indexed files an unresolved import may name: the exact path, else every suffix match."""
    spec = name.strip("\"'<>").replace("\\", "/")
    variants = [spec]
    if importer.endswith(_JS_SUFFIXES):
        stem = spec[: -len(posixpath.splitext(spec)[1])] if spec.endswith(_JS_SUFFIXES) else spec
        variants += [stem + suffix for suffix in _JS_SUFFIXES]
        variants += [posixpath.join(spec, "index" + suffix) for suffix in _JS_SUFFIXES]
    exact: set[str] = set()
    loose: set[str] = set()
    for variant in variants:
        files = by_name.get(posixpath.basename(variant), ())
        beside = posixpath.normpath(posixpath.join(posixpath.dirname(importer), variant))
        tail = "/" + re.sub(r"^(?:\.{1,2}/|[@~]/)+", "", variant)
        exact.update(file for file in files if file == beside)
        loose.update(file for file in files if ("/" + file).endswith(tail))
    return exact or loose


def _graph_tests(root: Path, path: str, deleted: frozenset[str]) -> tuple[str, ...]:
    """The test files that reach ``path`` in a fresh Source Graph index."""
    from .accept_neighbour_tests import _advice

    if not path.endswith(_C_SUFFIXES + _JS_SUFFIXES):
        suffix = posixpath.splitext(path)[1] or "none"
        raise _Unmapped(f"source_graph_imports_not_file_based:{suffix}")
    state = _advice._freshness_states(root, (path,)).get(path)
    if state != "fresh":
        raise _Unmapped(f"source_graph_not_fresh:{state or 'unknown'}")
    reached = sorted(file for file in _graph_closure(root, path) if _is_test_file(file))
    if not reached:
        raise _Unmapped("source_graph_reaches_no_test")
    states = _advice._freshness_states(root, reached)
    stale = [file for file in reached if states.get(file) != "fresh"]
    if stale:
        raise _Unmapped(f"source_graph_not_fresh:{stale[0]}")
    related = _advice._related_tests(root, (path,), {path: "fresh"}, ())[0]
    tests = {*reached, *(file for file in related if _is_test_file(file))} - deleted
    present = tuple(sorted(file for file in tests if (root / file).is_file()))
    if not present:
        raise _Unmapped("source_graph_reaches_no_test")
    return present


# --- the plan -------------------------------------------------------------------------


@dataclass(frozen=True)
class NativePlan:
    """What the changed non-Python paths of one candidate run, and by which method."""

    method: str
    reason: str = ""
    rows: tuple[Mapping[str, Any], ...] = ()
    # ``(label, commands)`` per native entry, and the pytest files Source Graph reached.
    entries: tuple[tuple[str, tuple[str, ...]], ...] = ()
    pytest_tests: tuple[str, ...] = ()
    refused: bool = False

    def evidence(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "method": self.method,
            "paths": [dict(row) for row in self.rows[:MAX_REPORTED_PATHS]],
            "path_count": len(self.rows),
            "entries": [
                {"label": label, "commands": list(commands)} for label, commands in self.entries
            ],
            "pytest_tests": list(self.pytest_tests),
        }
        if self.reason:
            record["reason"] = self.reason
        return record


def plan_native(
    root: Path,
    paths: Sequence[str],
    recorded: Iterable[str] = (),
    deleted: Iterable[str] = (),
) -> NativePlan:
    """The native tests of the changed non-Python ``paths``; never raises.

    ``recorded`` are the paths the Python recorder's map decided, ``deleted`` the ones the
    candidate removes. One unmapped path runs the declared full command and a malformed
    declaration refuses. An undeclared project has no command to run, so nothing is looked
    up for it: ``reason`` names that, and its other lanes decide as before.
    """
    try:
        declaration = load_declaration(root)
    except Exception as exc:  # an unreadable declaration is unknown, never "undeclared"
        detail = str(exc) if isinstance(exc, DeclarationError) else type(exc).__name__
        return NativePlan(METHOD_FULL_FALLBACK, f"declaration_invalid:{detail}", refused=True)
    known = frozenset(recorded)
    resolver = (
        None if declaration is None else _Resolver(root, declaration, frozenset(deleted))
    )
    rows: list[dict[str, Any]] = []
    for path in paths:
        if path in known:
            rows.append({"path": path, "method": METHOD_PYTHON_RECORDER})
            continue
        try:
            if resolver is None:
                raise _Unmapped(UNDECLARED_REASON)
            rows.append({"path": path, **resolver.resolve(path)})
        except Exception as exc:  # whatever fails, this path is unmapped and says why
            reason = str(exc) if isinstance(exc, _Unmapped) else f"failed:{type(exc).__name__}"
            rows.append({"path": path, "method": METHOD_FULL_FALLBACK, "reason": reason})
    unmapped = next((row for row in rows if row["method"] == METHOD_FULL_FALLBACK), None)
    reason = "" if unmapped is None else f"{unmapped['reason']}:{unmapped['path']}"
    if declaration is None:
        method = METHOD_PYTHON_RECORDER if unmapped is None else METHOD_FULL_FALLBACK
        return NativePlan(method, reason, tuple(rows))
    if reason:
        return _full(declaration, rows, reason)
    targets = sorted({name for row in rows for name in row.get("targets", ())})
    tests = sorted({name for row in rows for name in row.get("tests", ())})
    pytest_tests = tuple(test for test in tests if test.endswith(".py"))
    files = [test for test in tests if not test.endswith(".py")]
    if len(targets) + len(files) > MAX_NATIVE_ENTRIES:
        return _full(declaration, rows, f"selection_too_wide:{len(targets) + len(files)}")
    entries: list[tuple[str, tuple[str, ...]]] = []
    for names, key, placeholder, safe in (
        (targets, "target_test_command", "{target}", _SAFE_TARGET),
        (files, "test_file_command", "{test}", _SAFE_TEST_FILE),
    ):
        template = getattr(declaration, key)
        for name in names:
            if not template:
                return _full(declaration, rows, f"{key}_undeclared")
            if not safe.fullmatch(name):
                return _full(declaration, rows, f"unsafe_name:{name[:80]}")
            command = template.replace(placeholder, name)
            entries.append((name, (*declaration.prepare_commands, command)))
    methods = {row["method"] for row in rows}
    method = next(name for name in _METHOD_ORDER if name in methods)
    return NativePlan(method, "", tuple(rows), tuple(entries), pytest_tests)


def _full(
    declaration: Declaration, rows: Sequence[Mapping[str, Any]], reason: str
) -> NativePlan:
    commands = (*declaration.prepare_commands, declaration.full_test_command)
    return NativePlan(METHOD_FULL_FALLBACK, reason, tuple(rows), ((FULL_LABEL, commands),))


# --- NF-2026-02797: a declared full native row narrowed by the plan --------------------

NATIVE_ROW_SCHEMA_ID = "aiworkhub.native_row_selection.v1"


def declared_full_forms(declaration: Declaration) -> tuple[str, ...]:
    """The declared rows that ARE the full test command: bare, or after its prepare chain."""
    forms = [declaration.full_test_command]
    if declaration.prepare_commands:
        forms.append(" && ".join((*declaration.prepare_commands, declaration.full_test_command)))
    return tuple(forms)


def native_row_proof(
    root: Path,
    commands: Iterable[str],
    paths: Iterable[str],
    deleted: Iterable[str] = (),
    *,
    path_limit: int,
    refusal: str = "",
) -> dict[str, Any]:
    """Which declared rows are the full native command, and the plan narrowing them.

    Never raises. ``commands`` names the declared rows equal to a form of the declared
    ``full_test_command``; every other row is not this proof's to decide. ``ok`` only
    when :func:`plan_native` maps every changed path -- ``.py`` included, since nothing
    here counts as recorded -- without refusing or falling back to the full command.
    ``executed_commands`` then holds the plan's commands in order, empty when the plan
    proves that no test is affected. ``refusal`` names a cause the caller already knows.
    """
    record: dict[str, Any] = {
        "schema_id": NATIVE_ROW_SCHEMA_ID, "ok": False, "commands": [], "executed_commands": [],
    }
    try:
        declaration = load_declaration(root)
    except Exception as exc:  # malformed: no row is known to be the full command
        detail = str(exc) if isinstance(exc, DeclarationError) else type(exc).__name__
        return {**record, "reason": f"declaration_invalid:{detail}"}
    if declaration is None:
        return {**record, "reason": UNDECLARED_REASON}
    forms = declared_full_forms(declaration)
    rows = sorted({str(command) for command in commands if command in forms})
    if not rows:
        return {**record, "reason": "no_full_test_command_row"}
    record["commands"] = rows
    try:
        changed = sorted({str(path).replace("\\", "/") for path in paths})
        if refusal:
            return {**record, "reason": refusal}
        if not changed:
            return {**record, "reason": "no_changed_paths"}
        if len(changed) > path_limit:
            return {**record, "reason": f"changed_paths_over_limit:{len(changed)}"}
        plan = plan_native(root, changed, (), sorted({str(path) for path in deleted}))
        record["selection_method"] = plan.method
        record["native_test_impact"] = plan.evidence()
        if (
            plan.refused
            or plan.reason
            or plan.method in (METHOD_FULL_FALLBACK, METHOD_PYTHON_RECORDER)
        ):
            detail = plan.reason or "no_native_method"
            return {**record, "reason": f"native_plan_unproven:{plan.method}:{detail}"}
        executed = list(
            dict.fromkeys(command for _label, entry in plan.entries for command in entry)
        )
        record.update(ok=True, reason="native_plan_proved", executed_commands=executed)
        blob = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)
        record["digest"] = hashlib.sha256(blob.encode("utf-8")).hexdigest()
        return record
    except Exception as exc:  # any doubt runs the full row
        return {**record, "ok": False, "reason": f"selector_error:{type(exc).__name__}"}


class _Resolver:
    """Maps one path at a time; the compile database is read at most once per plan."""

    def __init__(self, root: Path, declaration: Declaration, deleted: frozenset[str]) -> None:
        self._root = root
        self._declaration = declaration
        self._deleted = deleted
        self._index: CompileIndex | None = None
        self._index_error = ""

    def resolve(self, path: str) -> dict[str, Any]:
        declaration = self._declaration
        mapped = {
            target
            for globs, targets in declaration.mapping
            if any(glob_matches(glob, path) for glob in globs)
            for target in targets
        }
        if mapped:
            return {
                "method": METHOD_COMPILE_COMMANDS, "source": "declared_mapping",
                "targets": sorted(mapped),
            }
        if path.endswith(_C_SUFFIXES):
            index = self._compile_index(declaration)
            if index is not None:
                return {
                    "method": METHOD_COMPILE_COMMANDS, "source": "compile_database",
                    "targets": list(_compile_targets(index, declaration, path)),
                }
        tests = _graph_tests(self._root, path, self._deleted)
        return {"method": METHOD_SOURCE_GRAPH, "tests": list(tests)}

    def _compile_index(self, declaration: Declaration) -> CompileIndex | None:
        """The compile database; ``None`` only when none is declared or found."""
        if self._index_error:
            raise _Unmapped(self._index_error)
        if self._index is None:
            declared = declaration.compile_commands
            candidates = (declared,) if declared else DEFAULT_COMPILE_COMMANDS
            database = next(
                (path for name in candidates if (path := self._root / name).is_file()), None
            )
            if database is None and not declared:
                return None
            try:
                self._index = CompileIndex(self._root, database or self._root / declared)
            except _Unmapped as exc:
                self._index_error = str(exc)
                raise
        return self._index


# --- native entries in the neighbour lane ---------------------------------------------


def is_native_entry(entry: Any) -> bool:
    return isinstance(entry, str) and entry.startswith((ENTRY_PREFIX, REFUSED_PREFIX))


def encode_entry(label: str, commands: Sequence[str]) -> str:
    """One whitespace-free, slash-free token carrying ``commands`` in order."""
    body = "+".join(quote(command, safe="") for command in commands)
    return f"{ENTRY_PREFIX}{quote(label, safe='')}:{body}"


def entry_commands(entry: str) -> tuple[str, ...]:
    """The commands of a native entry; a refused or malformed one raises."""
    if entry.startswith(REFUSED_PREFIX):
        raise NativeRefusal(unquote(entry[len(REFUSED_PREFIX):]))
    _label, separator, body = entry[len(ENTRY_PREFIX):].partition(":")
    commands = tuple(unquote(part) for part in body.split("+"))
    if not separator or not all(command.strip() for command in commands):
        raise NativeRefusal("native_entry_malformed")
    return commands


def expand_command(command: str) -> list[str]:
    """The commands one neighbour command stands for.

    A command without native entries is returned as it is. Otherwise each native command
    runs once, in order, and the pytest command follows with only its Python tests --
    dropped when none is left, since a bare ``pytest`` would collect the whole tree.
    """
    tokens = command.split(" ")
    native = [token for token in tokens if is_native_entry(token)]
    if not native:
        return [command]
    commands = dict.fromkeys(item for entry in native for item in entry_commands(entry))
    rest = [token for token in tokens if not is_native_entry(token)]
    if any(
        not token.startswith("-") and token.partition("::")[0].endswith(".py") for token in rest
    ):
        commands.setdefault(" ".join(rest))
    return list(commands)


def pytest_rows(
    rows: Sequence[Mapping[str, Any]], tests: Iterable[str]
) -> Sequence[Mapping[str, Any]]:
    """``rows`` without the native commands of ``tests``: those report no pytest outcome."""
    native = {
        command
        for entry in tests
        if isinstance(entry, str) and entry.startswith(ENTRY_PREFIX)
        for command in entry_commands(entry)
    }
    return [row for row in rows if row.get("command") not in native] if native else rows


@dataclass(frozen=True, eq=False)
class MethodSelection(NeighbourSelection):
    """A neighbour selection that names its method, and its native plan when it has one.

    Both are evidence only: it compares equal to the plain selection of the same tests.
    """

    selection_method: str = field(default="", compare=False)
    native: NativePlan | None = field(default=None, compare=False)
    # Why no native command ran for a changed path the Python lanes did not record.
    selection_reason: str = field(default="", compare=False)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, NeighbourSelection):
            return NotImplemented
        return all(
            getattr(self, item.name) == getattr(other, item.name)
            for item in fields(NeighbourSelection)
            if item.compare
        )

    __hash__ = NeighbourSelection.__hash__

    def evidence(self) -> dict[str, Any]:
        record = super().evidence()
        if self.selection_method:
            record["selection_method"] = self.selection_method
        if self.native is not None:
            record["native_test_impact"] = self.native.evidence()
        if self.selection_reason:
            record["selection_reason"] = self.selection_reason
        return record


def _extended(selection: NeighbourSelection, **changes: Any) -> MethodSelection:
    values = {item.name: getattr(selection, item.name) for item in fields(selection)}
    return MethodSelection(**{**values, **changes})


def with_plan(selection: NeighbourSelection, plan: NativePlan) -> NeighbourSelection:
    """``selection`` carrying ``plan``; :func:`with_native_entries` adds its tests last."""
    return _extended(selection, native=plan)


def with_native_entries(
    selection: NeighbourSelection, declared_commands: Sequence[str]
) -> NeighbourSelection:
    """:func:`_merged`, never raising: a failed merge of a plan refuses the run by name."""
    try:
        return _merged(selection, declared_commands)
    except Exception as exc:
        if getattr(selection, "native", None) is None:
            return selection  # only the method name is missing, no test
        entry = _refused(type(exc).__name__)
        return replace(  # in the contract tier too, so the budget cannot defer the refusal
            selection,
            tests=(*selection.tests, entry),
            contract_tier=(*selection.contract_tier, entry),
        )


def _refused(reason: str) -> str:
    return REFUSED_PREFIX + quote(f"native_test_impact:{reason}", safe="")


def _merged(
    selection: NeighbourSelection, declared_commands: Sequence[str]
) -> NeighbourSelection:
    """Add the carried plan's tests, and name the method that decided.

    Native entries join the contract tier: never cut by the development budget, never
    answered from the Python digest cache, re-run once canonical moved. An entry whose
    commands the declared validation already runs is not run twice. Pytest files join the
    referencing tier, whose reuse also checks more than their Python imports. An
    undeclared project ran no native method, so the Python lane's is named, and the
    receipt names why its unrecorded paths ran nothing native (no command to run).
    """
    plan = getattr(selection, "native", None)
    if plan is None or plan.reason.startswith(UNDECLARED_REASON):
        method = {
            LANE_IMPACT_MAP: METHOD_PYTHON_RECORDER, LANE_STRUCTURAL: METHOD_SOURCE_GRAPH,
        }.get(selection.lane, "")
        changes: dict[str, Any] = {}
        if method and (selection.tests or selection.production_paths):
            changes["selection_method"] = method
        if plan is not None:
            changes["selection_reason"] = f"native_test_impact:{plan.reason}"
        return _extended(selection, **changes) if changes else selection
    declared = {command for command in declared_commands if isinstance(command, str)}
    entries = tuple(
        encode_entry(label, commands)
        for label, commands in plan.entries
        if not declared.issuperset(commands)
    )
    if plan.refused:
        entries = (_refused(plan.reason),)
    python = tuple(test for test in plan.pytest_tests if test not in selection.tests)
    reason = f"{CONTRACT_TIER_PREFIX}:native_test_impact:{plan.method}"
    return _extended(
        selection,
        selection_method=plan.method,
        tests=(*selection.tests, *python, *entries),
        referencing=(*selection.referencing, *python),
        contract_tier=(*selection.contract_tier, *entries),
        contract_tier_reasons=(
            *selection.contract_tier_reasons,
            *({"test": entry, "reason": reason} for entry in entries),
        ),
    )
