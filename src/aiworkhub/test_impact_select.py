"""Select the tests a change can affect, from a recorded per-test map (NF-2026-02054, card A).

``python -m aiworkhub.test_impact_select --base <rev> [--head <rev>] [--paths ...] [--json]``

The map is written by the opt-in pytest plugin :mod:`aiworkhub.test_impact_recorder`
under ``.aiworkhub/runtime/test_impact/map.json``. ``git diff -U0`` gives the changed
lines of every changed file, against the working tree (plus untracked files) or
against ``--head``; each changed Python line is mapped to the innermost function
whose *body* contains it, and the tests are selected by these rules:

* a change only inside function bodies selects the tests that executed those functions
  (``executes:<path>::<qualname>``);
* any other change to a Python file -- a ``def`` line, a decorator, a class body, an
  import, a module constant, an added or deleted file -- or a body edit of a function
  that ran at import time is module-level and selects every test that imported the
  module (``imports:<path>``): the test file or a file whose code the test executed
  reaches it through the static import graph;
* except a hunk that only adds complete top-level blocks, each an undecorated ``def``
  with constant defaults and unevaluated annotations, or an import of files the same diff
  adds, binding names the base module never mentions: it selects nothing by itself and
  is recorded in the selection's ``notes`` (``added_function:<path>::<name>`` /
  ``added_import:<path>::<name>``, NF-2026-02576); the added module follows the new-file
  rule. It stays module-level when the base defines ``__getattr__``/``__dir__``, calls
  ``globals()``/``vars()``/``dir()``, has a non-literal ``__all__``, or an importer names
  a new name, star-imports, or enumerates an imported namespace;
* and except a module-level change that only rebinds names -- an import, an assignment
  of names to a value no call but a builtin constructor builds, a docstring, a ``def`` or
  ``class`` header without a changed decorator -- in a module that still parses: it
  selects the tests that executed a changed header's code or a function, here or in any
  importer, that can read a changed name (``binding:<path>``), plus the tests whose own
  file imports the module directly (``imports:<path>``), and does not fan out through a
  ``conftest.py`` (NF-2026-02542). Another module-level mention of a name, a dynamic
  namespace, a removed top-level name, a changed set of imported repository files, a
  module-level read in a non-test importer, a read at import time, an empty result, or
  drift keeps the importer rule above;
* a changed non-Python file selects the tests that opened it (``reads:<path>``) and the
  importers of the modules that opened it at import time (``import_reads:<path>``);
* a changed or new test file is selected whole (``changed_test`` / ``new_test``), a
  test file the map does not know is selected whole (``unmapped``), a test whose
  recorded files differ from ``--base`` is selected (``stale:<path>``), as are the
  importers of a stale import-time file, a test whose recording was incomplete is
  selected (``incomplete_record``), and a test that launched a child interpreter
  running repository code is selected when the import closure of the child's entry
  modules changed (``subprocess:<path>``) -- for any change at all when the child was
  unobservable (a shell, a console script, multiprocessing, ``os.spawn*``) or its
  closure holds a dynamic import with a non-literal target;
* a test file whose code or ``tests/`` helpers import dynamically -- ``importlib``,
  ``__import__``, ``runpy``, or a ``mock.patch``/``monkeypatch`` string target naming a
  repository module or an unknown one -- is selected for any change
  (``dynamic_import:<path>``); a literal target is also an import edge;
* when the importers of a changed or stale file include a ``conftest.py``, every test
  file under that conftest's directory is selected (``conftest:<conftest>:<reason>``);
* a stale Python source that is no test module nor conftest is classified like a change
  when git still holds its recorded content -- at the map's ``recorded_commit`` or in
  one of the last ``DRIFT_HISTORY_DEPTH`` commits touching it, matched by digest: the
  recorded -> ``--base`` hunks go through the rules above as ``drift:executes:...`` /
  ``drift:imports:...`` (NF-2026-02559). Unlocated, or on any git error, it stays
  ``stale:<path>``;
* a changed ``conftest.py``, ``pyproject.toml``, ``pytest.ini``, ``setup.cfg``,
  ``tox.ini``, ``test_impact_recorder.py`` or ``test_impact_select.py``, or a
  missing/unreadable/foreign map, sets ``full_suite_required`` with its reason instead
  of selecting anything. An unknown never selects less.

Comment-only and blank-line changes select nothing. A path under ``.aiworkhub/``, ``.git/``
or the untracked ``.scratch/`` (a release cut's pytest basetemp), or in a ``__pycache__``,
is neither a change nor a dependency (``is_ignored``): a digest an older map recorded
there never makes a test stale (NF-2026-01148). This module owns the map's vocabulary
(location, schema, digest, module resolution, ignored paths); the recorder imports it.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tokenize
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_ID = "aiworkhub.test_impact.map.v2"
SELECTION_SCHEMA_ID = "aiworkhub.test_impact.selection.v1"
MAP_DIRECTORY_PARTS = (".aiworkhub", "runtime", "test_impact")
MAP_FILE_NAME = "map.json"
SHARD_DIRECTORY_NAME = "shards"
# A child entry that could not be narrowed: any Python change re-runs the test.
WHOLE_REPOSITORY = "*"
# Files that change how pytest collects or configures every test. The recorder and
# this selector are here too: they do not record themselves, and they define the map.
GLOBAL_INVALIDATORS = frozenset(
    {
        "conftest.py",
        "pyproject.toml",
        "pytest.ini",
        "setup.cfg",
        "tox.ini",
        "test_impact_recorder.py",
        "test_impact_select.py",
    }
)
# Untracked scratch (/.scratch/ in .gitignore). A release cut hands pytest its --basetemp
# under .scratch/release/VERSION, so what a test writes to tmp_path lands here: it is never
# a change nor a dependency, and the recorder records nothing under it (NF-2026-01148).
SCRATCH_DIRECTORY = ".scratch"
_IGNORED_TOP_LEVEL = frozenset({".aiworkhub", ".git"})
# NF-2026-02559: the commit the recorder's tree had checked out; absent from older v2 maps.
RECORDED_COMMIT_KEY = "recorded_commit"
# NF-2026-02542: that commit again, written only when every recorded path the commit can
# hold had there the content the map records (verified_head): the map then describes the
# commit itself, so a diff from it is every change since recording (the accept lane's base).
RECORDED_HEAD_KEY = "recorded_head"
# NF-2026-02542: an incomplete row's reasons, ``<phase or audit event>:<exception type>`` ->
# count; explain_incomplete sums them over the map. A row recorded before has none.
INCOMPLETE_REASONS_KEY = "incomplete_reasons"
UNEXPLAINED_INCOMPLETE = "unexplained"
# NF-2026-02542: builtins whose call on pure arguments only builds a value, so a module
# binding assigned one stays a pure binding (_pure_expression).
_PURE_CONSTRUCTORS = frozenset({"frozenset", "set", "tuple", "list", "dict"})
_DYNAMIC_ATTRIBUTE_CALLS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
_PURE_NODES = (
    ast.Constant, ast.Name, ast.Attribute, ast.Tuple, ast.List, ast.Set, ast.Dict, ast.UnaryOp,
    ast.BinOp, ast.BoolOp, ast.Compare, ast.Subscript, ast.Slice, ast.IfExp, ast.Starred,
    ast.JoinedStr, ast.FormattedValue, ast.expr_context, ast.operator, ast.unaryop, ast.boolop,
    ast.cmpop, ast.keyword,
)
# NF-2026-02560: a test row an accept-time merge re-recorded carries its own digest of each
# path whose shared ``digests`` entry another row still depends on; the row is judged by it.
ROW_DIGESTS_KEY = "digests"
# How far back the drift classifier looks for a recorded digest when recorded_commit does
# not hold it, and how many candidate blobs one cat-file reads at a time (bounded memory).
DRIFT_HISTORY_DEPTH = 256
_DRIFT_BLOB_CHUNK = 16
_COMMIT_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Explicit prefixes: diff.noprefix and diff.mnemonicPrefix would rewrite the headers parse_diff reads.
_DIFF_ARGV = ("diff", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/")
# pytest's default python_files (test_*.py, *_test.py) under the tests/ testpath.
_TEST_MODULE = re.compile(r"tests/(?:[^/]+/)*(?:test_[^/]*|[^/]*_test)\.py")
_DIFF_HEADER = re.compile(r"diff --git a/(.+) b/(.+)")
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_INERT_TOKENS = frozenset(
    {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
)
_GIT_DETAIL_CHARS = 400
_CONFTEST = "conftest.py"
# Calls that import a module named by their first argument (or this keyword).
_MODULE_IMPORTERS = frozenset({"import_module", "__import__", "run_module"})
_PATCH_VARIANTS = frozenset({"dict", "multiple", "object"})
# ``<receiver>.patch``/``.setattr``/``.delattr``: a string first argument names a target.
_STRING_TARGET_CALLS = frozenset({"patch", "setattr", "delattr"})
# Receivers whose string-target calls are always mocking (pytest-mock, monkeypatch, mock).
_MOCK_RECEIVERS = frozenset({"mock", "mocker", "monkeypatch", "patch"})
_DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_DOTTED_PIECE = re.compile(r"[\w.]*")
_TARGET_KEYWORDS = frozenset({"name", "target", "mod_name", "in_dict"})
# NF-2026-02576: what lets a module, or an importer of it, see a new top-level name.
_NAMESPACE_HOOKS = frozenset({"__getattr__", "__dir__"})
_NAMESPACE_CALLS = frozenset({"globals", "vars", "dir", "locals", "getmembers"})
_REFLECTION_CALLS = frozenset({"dir", "vars", "getmembers"})
# Cheap prefilter on importer bytes: only a match is parsed by _reflects_on_import.
_REFLECTION_HINT = re.compile(rb"\b(?:dir|vars|getmembers)\s*\(|__dict__")
_STAR_IMPORT = re.compile(rb"\bimport\s*\*")


class SelectionError(Exception):
    """A named reason the selector cannot answer at all; the CLI exits 2 with it."""


def map_directory(root: Path) -> Path:
    """The only directory the recorder writes: ``<root>/.aiworkhub/runtime/test_impact``."""
    return Path(root).joinpath(*MAP_DIRECTORY_PARTS)


def is_global_invalidator(path: str) -> bool:
    """Whether a change to repository ``path`` reconfigures every test (``GLOBAL_INVALIDATORS``)."""
    return str(path).rsplit("/", 1)[-1] in GLOBAL_INVALIDATORS


# NF-2026-02619: a sandboxed run may hold its tree read-only (the Windows AppContainer
# grants the request directories read_execute), so a recording run writes its worker
# shards to ``<HOME or temp>/FALLBACK_SHARD_PARENT/<shard_root_key(tree)>/shards`` instead and
# prints one ``SHARD_REPORT_PREFIX`` line naming where it wrote. The harvest reads that
# line from the run's output; any tool can print and read it, so nothing here is pytest's.
SHARD_REPORT_PREFIX = "aiworkhub-test-impact-shards: "
FALLBACK_SHARD_PARENT = "aiworkhub-test-impact"
_SHARD_REPORT_MAX_CHARS = 64 * 1024


def shard_root_key(root: str | os.PathLike[str]) -> str:
    """The tree's key in a fallback shard path: sha256 of its normcased real path."""
    text = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(root))))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:32]


def shard_report(text: str) -> dict[str, Any] | None:
    """The last well-formed ``SHARD_REPORT_PREFIX`` line in a run's ``text``, decoded."""
    found: dict[str, Any] | None = None
    for line in str(text).splitlines():
        line = line.strip()
        if not line.startswith(SHARD_REPORT_PREFIX) or len(line) > _SHARD_REPORT_MAX_CHARS:
            continue
        try:
            payload = json.loads(line[len(SHARD_REPORT_PREFIX):])
        except ValueError:
            continue
        if isinstance(payload, dict):
            found = payload
    return found


def content_digest(data: bytes | None) -> str:
    """Line-ending independent digest of file content; ``missing`` for an absent file."""
    if data is None:
        return "missing"
    return hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()


def is_test_module(path: str) -> bool:
    """True for a repository path pytest collects as a test module."""
    return _TEST_MODULE.fullmatch(path) is not None


def resolve_module(
    name: str,
    exists: Callable[[str], bool],
    *,
    origin: str | None = None,
    level: int = 0,
) -> tuple[str, ...]:
    """Repository files executed by importing ``name``: package ``__init__``s, then the module.

    Absolute imports are searched under ``src/`` and the repository root, and -- for a
    file under ``tests/``, whose directory pytest puts on ``sys.path`` -- the importing
    file's directory first. ``exists`` answers for repository-relative paths.
    """
    segments = [part for part in name.split(".") if part]
    if level:
        if origin is None:
            return ()
        package = origin.split("/")[:-1]
        if level - 1 > len(package):
            return ()
        bases = ["/".join(package[: len(package) - (level - 1)])]
    else:
        bases = []
        if origin is not None and origin.startswith("tests/"):
            bases.append(origin.rsplit("/", 1)[0])
        bases += ["src", ""]
    for base in bases:
        found = _resolve_under(base, segments, exists)
        if found:
            return found
    return ()


def _resolve_under(base: str, segments: Sequence[str], exists: Callable[[str], bool]) -> tuple[str, ...]:
    if not segments:
        init = f"{base}/__init__.py" if base else "__init__.py"
        return (init,) if exists(init) else ()
    found: list[str] = []
    current = base
    for segment in segments:
        current = f"{current}/{segment}" if current else segment
        if exists(f"{current}/__init__.py"):
            found.append(f"{current}/__init__.py")
        elif exists(f"{current}.py"):
            found.append(f"{current}.py")
            break
    return tuple(found)


@dataclass(frozen=True)
class ImportScan:
    """What one Python source imports: ``import`` statements and dynamic import calls."""

    static: frozenset[str]
    dynamic: frozenset[str]  # repository files a literal dynamic import target names
    opaque: bool  # a dynamic import whose target is not a literal: it can be any module


def _call_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else None


def _may_name_a_module(node: ast.expr) -> bool:
    """Whether a non-literal string can be a dotted target: an f-string or concatenation
    whose literal pieces hold only identifier characters and dots."""
    if not isinstance(node, (ast.JoinedStr, ast.BinOp)):
        return False
    pieces = (part.value for part in ast.walk(node) if isinstance(part, ast.Constant))
    return all(isinstance(piece, str) and _DOTTED_PIECE.fullmatch(piece) for piece in pieces)


def _dynamic_target(node: ast.Call) -> tuple[bool, str | None]:
    """(whether the call imports dynamically, its literal dotted target or None).

    ``importlib.import_module``, ``__import__``, ``runpy.run_module``, ``mock.patch`` and
    ``mocker.patch`` take a module name, ``runpy.run_path`` a file. ``patch.dict`` /
    ``.multiple`` / ``.object`` and ``setattr``/``delattr`` on a mocking receiver import
    only when given a string target; on any other receiver a ``.patch``/``.setattr``/
    ``.delattr`` call imports when its first argument is a dotted string, or can be one.
    """
    func = node.func
    name = _call_name(func)
    receiver = _call_name(func.value) if isinstance(func, ast.Attribute) else None
    first = node.args[0] if node.args else next(
        (keyword.value for keyword in node.keywords if keyword.arg in _TARGET_KEYWORDS), None
    )
    if first is None:
        return False, None
    literal = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
    if name == "run_path":
        return True, None
    if name in _MODULE_IMPORTERS or (name == "patch" and receiver in (None, "mock", "mocker")):
        return True, literal if literal and not literal.startswith(".") else None
    string_target = receiver is not None and name in _STRING_TARGET_CALLS
    if not string_target and not (receiver == "patch" and name in _PATCH_VARIANTS):
        return False, None
    if literal is not None:
        if receiver in _MOCK_RECEIVERS or _DOTTED.fullmatch(literal):
            return True, literal
        return False, None
    if receiver in _MOCK_RECEIVERS:
        return isinstance(first, (ast.JoinedStr, ast.BinOp)), None
    return _may_name_a_module(first), None


def scan_imports(
    source: bytes | str, exists: Callable[[str], bool], *, origin: str | None = None
) -> ImportScan | None:
    """The repository files ``source`` imports, statically and dynamically; None if unparsable."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    static: set[str] = set()
    dynamic: set[str] = set()
    opaque = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                static.update(resolve_module(alias.name, exists, origin=origin))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            static.update(resolve_module(module, exists, origin=origin, level=node.level))
            for alias in node.names:
                if alias.name != "*":
                    dotted = f"{module}.{alias.name}" if module else alias.name
                    static.update(resolve_module(dotted, exists, origin=origin, level=node.level))
        elif isinstance(node, ast.Call):
            is_dynamic, target = _dynamic_target(node)
            if target is not None:
                dynamic.update(resolve_module(target, exists, origin=origin))
            elif is_dynamic:
                opaque = True
    if origin is not None:
        static.discard(origin)
        dynamic.discard(origin)
    return ImportScan(frozenset(static), frozenset(dynamic), opaque)


def imported_files(
    source: bytes | str, exists: Callable[[str], bool], *, origin: str | None = None
) -> set[str] | None:
    """Repository files ``source`` imports with ``import`` statements; None when it does not parse."""
    scan = scan_imports(source, exists, origin=origin)
    return None if scan is None else set(scan.static)


def _reach(starts: Iterable[str], edges: Mapping[str, Iterable[str]]) -> set[str]:
    seen = set(starts)
    pending = list(seen)
    while pending:
        for target in edges.get(pending.pop(), ()):
            if target not in seen:
                seen.add(target)
                pending.append(target)
    return seen


class ImportGraph:
    """Static import edges between the repository's Python files."""

    def __init__(self, sources: Mapping[str, bytes], also_exists: Iterable[str] = ()) -> None:
        # also_exists: files gone from ``sources`` whose importers must still be found.
        exists = {*sources, *also_exists}.__contains__
        self._edges: dict[str, set[str]] = {}
        # dynamic: files with a dynamic import naming a repository module or an unknown
        # target; opaque: the subset whose target is unknown, or that does not parse.
        self.dynamic: set[str] = set()
        self.opaque: set[str] = set()
        for path, data in sources.items():
            scan = scan_imports(data, exists, origin=path)
            if scan is None:
                self._edges[path] = set()
                self.dynamic.add(path)
                self.opaque.add(path)
                continue
            self._edges[path] = set(scan.static | scan.dynamic)
            if scan.dynamic or scan.opaque:
                self.dynamic.add(path)
            if scan.opaque:
                self.opaque.add(path)
        self._reverse: dict[str, set[str]] = {}
        for path, targets in self._edges.items():
            for target in targets:
                self._reverse.setdefault(target, set()).add(path)

    def importers(self, targets: Iterable[str]) -> set[str]:
        """``targets`` and every file that imports one of them, transitively."""
        return _reach(targets, self._reverse)

    def direct_importers(self, target: str) -> set[str]:
        """The files whose own import statements name ``target`` (NF-2026-02542)."""
        return set(self._reverse.get(target, ()))

    def closure(self, starts: Iterable[str]) -> set[str]:
        """``starts`` and every file they import, transitively."""
        return _reach(starts, self._edges)


@dataclass
class ChangedFile:
    """One changed path with its ``-U0`` hunk ranges as (start, count) per side."""

    path: str
    status: str  # "added" | "deleted" | "modified"
    old_ranges: list[tuple[int, int]] = field(default_factory=list)
    new_ranges: list[tuple[int, int]] = field(default_factory=list)
    binary: bool = False


def _diff_path(value: str) -> str | None:
    value = value.rstrip("\t")
    if value == "/dev/null":
        return None
    return value[2:] if value[:2] in ("a/", "b/") else value


def parse_diff(text: str) -> list[ChangedFile]:
    """Parse ``git diff -U0 --no-renames`` output into changed files and hunk ranges."""
    changes: list[ChangedFile] = []
    current: ChangedFile | None = None
    in_header = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            match = _DIFF_HEADER.fullmatch(line)
            current = ChangedFile(match.group(2) if match else line[11:], "modified")
            changes.append(current)
            in_header = True
            continue
        if current is None:
            continue
        if line.startswith("@@"):
            in_header = False
            hunk = _HUNK.match(line)
            if hunk is not None:
                old_count = 1 if hunk.group(2) is None else int(hunk.group(2))
                new_count = 1 if hunk.group(4) is None else int(hunk.group(4))
                current.old_ranges.append((int(hunk.group(1)), old_count))
                current.new_ranges.append((int(hunk.group(3)), new_count))
        elif in_header:
            if line.startswith("new file mode"):
                current.status = "added"
            elif line.startswith("deleted file mode"):
                current.status = "deleted"
            elif line.startswith("Binary files "):
                current.binary = True
            elif line.startswith("+++ ") and _diff_path(line[4:]):
                current.path = _diff_path(line[4:]) or current.path
            elif line.startswith("--- ") and current.status == "deleted":
                current.path = _diff_path(line[4:]) or current.path
    return changes


def _git(root: Path, args: Sequence[str], data: bytes | None = None) -> bytes:
    argv = ["git", "-c", "core.quotePath=false", *args]
    try:
        completed = subprocess.run(argv, cwd=root, input=data, capture_output=True, check=False)
    except FileNotFoundError as exc:
        raise SelectionError("git_unavailable") from exc
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()[-_GIT_DETAIL_CHARS:]
        raise SelectionError(f"git_failed:{args[0]}:{completed.returncode}:{detail}")
    return completed.stdout


def _git_names(root: Path, args: Sequence[str]) -> list[str]:
    raw = _git(root, args).decode("utf-8", "surrogateescape")
    return [name for name in raw.split("\0") if name]


def is_scratch(path: str) -> bool:
    """True for a "/"-separated repository path under the top-level ``.scratch/`` only.

    The one scratch predicate: the selector (:func:`is_ignored`) and the recorder both use
    it, so a nested ``fixtures/.scratch/x.json`` is a tracked file for both (NF-2026-01154).
    """
    return path.split("/", 1)[0] == SCRATCH_DIRECTORY


def is_ignored(path: str) -> bool:
    """True for a repository path that is never a change nor a dependency: one under
    ``.aiworkhub/``, ``.git/`` or ``.scratch/`` (is_scratch), in a ``__pycache__``, or in
    a ``*.egg-info`` directory. The egg-info is generated by an editable install from
    ``pyproject.toml`` -- a global invalidator -- and is untracked, so a fresh validation
    worktree lacks it: as a dependency it made ~6000 tests stale on every accept."""
    parts = path.split("/")
    return (
        parts[0] in _IGNORED_TOP_LEVEL
        or is_scratch(path)
        or "__pycache__" in parts
        or any(part.endswith(".egg-info") for part in parts)
    )


def collect_changes(
    root: Path, base: str, head: str | None = None, paths: Sequence[str] = ()
) -> list[ChangedFile]:
    """Changed files between ``base`` and ``head`` (default: working tree plus untracked)."""
    argv = [*_DIFF_ARGV, base]
    if head is not None:
        argv.append(head)
    text = _git(root, [*argv, "--", *paths]).decode("utf-8", "surrogateescape")
    changes = parse_diff(text)
    if head is None:
        untracked = ["ls-files", "-z", "--others", "--exclude-standard", "--", *paths]
        changes += [ChangedFile(name, "added") for name in _git_names(root, untracked)]
    return [change for change in changes if not is_ignored(change.path)]


def _cat_file_batch(root: Path, specs: Sequence[str]) -> list[bytes | None]:
    """Content of each ``<rev>:<path>`` spec through one ``git cat-file --batch``; None if absent."""
    if not specs:
        return []
    output = _git(root, ["cat-file", "--batch"], "".join(f"{spec}\n" for spec in specs).encode())
    blobs: list[bytes | None] = []
    position = 0
    for _spec in specs:
        end = output.index(b"\n", position)
        header = output[position:end].split()
        position = end + 1
        if header[-1] == b"missing":  # "<rev>:<path> missing", and no payload follows
            blobs.append(None)
            continue
        if len(header) != 3 or header[1] != b"blob":
            blobs.append(None)
            if len(header) == 3:
                position += int(header[2]) + 1
            continue
        size = int(header[2])
        blobs.append(output[position : position + size])
        position += size + 1
    return blobs


def read_blobs(root: Path, rev: str, paths: Sequence[str]) -> dict[str, bytes | None]:
    """Content of each path at ``rev`` through one ``git cat-file --batch``; None if absent."""
    return dict(zip(paths, _cat_file_batch(root, [f"{rev}:{path}" for path in paths]), strict=True))


def head_commit(root: Path) -> str | None:
    """The commit ``root`` has checked out (the map's ``recorded_commit``); None without one."""
    try:
        raw = _git(Path(root), ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
    except SelectionError:
        return None
    oid = raw.decode("ascii", "replace").strip()
    return oid if _COMMIT_OID.fullmatch(oid) else None


def verified_head(root: Path, commit: str | None, digests: Mapping[str, str]) -> str | None:
    """``commit`` when the recorded tree was that commit (NF-2026-02542), else None.

    Every recorded path the selector does not ignore (:func:`is_ignored`) must have at
    ``commit`` the content digest the map records; a path ``commit`` lacks matches only
    when git does not track it either (an untracked dependency is judged by the working
    tree, NF-2026-01169). A worktree change to any other recorded path, a ``root`` that is
    not the top of its git checkout (its paths would all look untracked in an enclosing
    repository), or any git error gives None: a map without ``recorded_head`` is selected
    from as before.
    """
    if commit is None or not _COMMIT_OID.fullmatch(commit):
        return None
    paths = sorted(path for path in digests if not is_ignored(path))
    try:
        if _git(Path(root), ["rev-parse", "--show-prefix"]).strip():
            return None
        blobs = read_blobs(Path(root), commit, paths)
        absent = [path for path in paths if blobs[path] is None]
        tracked = set(_git_names(Path(root), ["ls-files", "-z", "--cached"])) if absent else set()
    except SelectionError:
        return None
    for path in paths:
        blob = blobs[path]
        if blob is None and path in tracked:
            return None
        if blob is not None and content_digest(blob) != digests[path]:
            return None
    return commit


def recorded_head(payload: Mapping[str, Any]) -> str | None:
    """The map's ``RECORDED_HEAD_KEY`` when it is a commit id; None for any other value."""
    value = payload.get(RECORDED_HEAD_KEY)
    return value if isinstance(value, str) and _COMMIT_OID.fullmatch(value) else None


def is_ancestor(root: Path, commit: str, head: str = "HEAD") -> bool:
    """Whether ``commit`` is ``head`` or an ancestor of it in ``root``; False on any git error."""
    if not _COMMIT_OID.fullmatch(commit):
        return False
    try:
        _git(Path(root), ["merge-base", "--is-ancestor", commit, head])
    except SelectionError:  # exit 1 is "not an ancestor"; any other failure is unknown
        return False
    return True


def explain_incomplete(payload: Mapping[str, Any]) -> dict[str, Any]:
    """How many recorded tests are incomplete, and how many carry each reason (NF-2026-02542).

    A test counts once per distinct reason its row names (``INCOMPLETE_REASONS_KEY``); an
    incomplete row without reasons (recorded before them) counts as ``UNEXPLAINED_INCOMPLETE``.
    """
    rows = payload["tests"]
    counts: dict[str, int] = {}
    incomplete = 0
    for row in rows.values():
        if not row["incomplete"]:
            continue
        incomplete += 1
        reasons = row.get(INCOMPLETE_REASONS_KEY)
        named = sorted(reason for reason in reasons if isinstance(reason, str)) if isinstance(reasons, Mapping) else []
        for reason in named or [UNEXPLAINED_INCOMPLETE]:
            counts[reason] = counts.get(reason, 0) + 1
    return {"tests": len(rows), "incomplete": incomplete, "reasons": dict(sorted(counts.items()))}


def _io_workers(jobs: int) -> int:
    """Threads for ``jobs`` IO-bound git calls: derived from the core count, a quarter kept free."""
    cores = os.cpu_count() or 1
    return max(1, min(jobs, cores - cores // 4))


@dataclass(frozen=True)
class Bindings:
    """A module-level change that only rebinds names (NF-2026-02542, :func:`_binding_change`).

    ``names`` are the names the changed statements bind on either side (a class body's
    change adds its class names); ``targets`` the qualnames whose definition header
    changed, a trailing ``.`` standing for every qualname of that class.
    """

    names: frozenset[str]
    targets: frozenset[str]


@dataclass(frozen=True)
class PythonChange:
    """What a change to one Python file touched: function bodies, or module-level code.

    ``additions`` holds (kind, name) for each complete top-level block a hunk only added
    that binds a name the base never mentions (NF-2026-02576): ``added_function`` for an
    undecorated ``def``, ``added_import`` for an import of a file the same diff adds.
    ``bindings`` is set only for a module-level change made of pure bindings alone.
    """

    functions: frozenset[str]
    module_level: bool
    additions: frozenset[tuple[str, str]] = frozenset()
    bindings: Bindings | None = None


def _header_end(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    end = node.lineno
    for part in ast.walk(node.args):
        end = max(end, getattr(part, "end_lineno", None) or end)
    if node.returns is not None:
        end = max(end, node.returns.end_lineno or end)
    return end


def function_scopes(tree: ast.AST) -> list[tuple[int, int, str]]:
    """(first body line, last line, co_qualname) of every function with a separate body."""
    scopes: list[tuple[int, int, str]] = []
    pending: list[tuple[ast.AST, str]] = [(tree, "")]
    while pending:
        node, prefix = pending.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = prefix + child.name
                body_start = child.body[0].lineno
                if body_start > _header_end(child):
                    scopes.append((body_start, child.end_lineno or body_start, qualname))
                pending.append((child, f"{qualname}.<locals>."))
            elif isinstance(child, ast.ClassDef):
                pending.append((child, f"{prefix}{child.name}."))
            else:
                pending.append((child, prefix))
    return scopes


def _inert_lines(source: bytes) -> set[int]:
    code_lines: set[int] = set()
    try:
        for token in tokenize.tokenize(io.BytesIO(source).readline):
            if token.type not in _INERT_TOKENS:
                code_lines.update(range(token.start[0], token.end[0] + 1))
    except (tokenize.TokenError, SyntaxError):
        return set()
    return set(range(1, source.count(b"\n") + 2)) - code_lines


def _innermost(scopes: Sequence[tuple[int, int, str]], line: int) -> str | None:
    best: tuple[int, int, str] | None = None
    for scope in scopes:
        if scope[0] <= line <= scope[1] and (best is None or scope[0] > best[0]):
            best = scope
    return None if best is None else best[2]


def _mentioned_names(tree: ast.AST) -> set[str]:
    """Every identifier in ``tree`` and every string constant, with its dotted pieces."""
    names: set[str] = set()
    for node in ast.walk(tree):
        values: list[object] = [
            getattr(node, attr, None) for attr in ("id", "name", "attr", "arg", "asname", "module", "rest")
        ]
        if isinstance(node, ast.Constant):
            values.append(node.value)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            values.extend(node.names)
        for value in values:
            if isinstance(value, str):
                names.add(value)
                names.update(value.split("."))
    return names


def _dynamic_namespace(tree: ast.Module, mentioned: set[str]) -> bool:
    """Whether code of the module can observe a new top-level name in its own namespace.

    A module ``__getattr__``/``__dir__``, a namespace call (``globals``, ``vars``, ``dir``,
    ``locals``, ``getmembers``), ``sys.modules``, a frame's ``f_globals``/``f_locals``, or an
    ``__all__`` other than one top-level literal list or tuple of strings can.
    """
    if mentioned & _NAMESPACE_HOOKS:
        return True
    literal_all = sum(
        1
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == "__all__"
        and isinstance(statement.value, (ast.List, ast.Tuple))
        and all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in statement.value.elts)
    )
    all_names = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node.func) in _NAMESPACE_CALLS:
            return True
        if isinstance(node, ast.Attribute) and node.attr == "modules" and _call_name(node.value) == "sys":
            return True
        if isinstance(node, ast.Attribute) and node.attr in {"f_globals", "f_locals"}:
            return True
        if isinstance(node, ast.Name) and node.id == "__all__":
            all_names += 1
    return literal_all > 1 or all_names > literal_all


def _ancestor_inits(origin: str) -> set[str]:
    """The package ``__init__`` files importing ``origin`` as a package member already ran."""
    parts = origin.split("/")[:-1]
    return {"/".join([*parts[:index], "__init__.py"]) for index in range(len(parts) + 1)}


def _constant_default(node: ast.expr | None) -> bool:
    if node is None:  # a keyword-only parameter without a default
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant)


def _added_function_name(node: ast.stmt, lazy_annotations: bool) -> str | None:
    """The name a top-level ``def`` binds when executing it does nothing else: undecorated,
    without type parameters, with constant defaults and with no annotation evaluated."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.decorator_list:
        return None
    if getattr(node, "type_params", None):
        return None
    arguments = node.args
    if not all(_constant_default(default) for default in [*arguments.defaults, *arguments.kw_defaults]):
        return None
    parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    annotated = node.returns is not None or any(p is not None and p.annotation is not None for p in parameters)
    if annotated and not lazy_annotations:
        return None
    return node.name


def _added_import_names(
    node: ast.stmt, origin: str, added_paths: frozenset[str], exists: Callable[[str], bool]
) -> list[str] | None:
    """The names an import binds when each alias imports a file the same diff adds and
    nothing else runs but package ``__init__`` files importing ``origin`` already ran."""
    if not isinstance(node, (ast.Import, ast.ImportFrom)):
        return None
    allowed = added_paths | _ancestor_inits(origin)
    names: list[str] = []
    for alias in node.names:
        if alias.name == "*":
            return None
        if isinstance(node, ast.Import):
            own = resolve_module(alias.name, exists, origin=origin)
            files = set(own)
            bound = alias.asname or alias.name.split(".")[0]
        else:
            module = node.module or ""
            dotted = f"{module}.{alias.name}" if module else alias.name
            own = resolve_module(dotted, exists, origin=origin, level=node.level)
            files = {*own, *resolve_module(module, exists, origin=origin, level=node.level)}
            bound = alias.asname or alias.name
        if added_paths.isdisjoint(own) or not files <= allowed:
            return None
        names.append(bound)
    return names


def _pure_additions(
    old: bytes,
    new: bytes,
    change: ChangedFile,
    added_paths: frozenset[str],
    exists: Callable[[str], bool] | None,
) -> tuple[set[int], set[tuple[str, str]]]:
    """New-side lines explained by complete top-level blocks that hunks only add, with the
    (kind, name) each binds (NF-2026-02576).

    A block qualifies when every line of it is added, it is an undecorated ``def``
    (:func:`_added_function_name`) or an import of files the diff adds
    (:func:`_added_import_names`, only when ``exists`` is given), and each name it binds
    is no dunder, never mentioned by the base module, bound once and never declared
    ``global``. A base whose namespace is dynamic (:func:`_dynamic_namespace`) explains
    nothing. Any other overlapping block keeps its lines unexplained (module-level).
    """
    if len(change.old_ranges) != len(change.new_ranges):  # not hunk pairs: explain nothing
        return set(), set()
    pairs = zip(change.old_ranges, change.new_ranges, strict=True)
    added = {line for (_s, old_count), (start, count) in pairs if old_count == 0 for line in range(start, start + count)}
    if not added:
        return set(), set()
    try:
        base, head = ast.parse(old), ast.parse(new)
    except (SyntaxError, ValueError):
        return set(), set()
    mentioned = _mentioned_names(base)
    if _dynamic_namespace(base, mentioned):
        return set(), set()
    declared_global = {name for node in ast.walk(head) if isinstance(node, ast.Global) for name in node.names}
    lazy = _lazy_annotations(head)
    explained: set[int] = set()
    blocked: set[int] = set()
    additions: set[tuple[str, str]] = set()
    bound: list[str] = []
    for statement in head.body:
        first = min([statement.lineno, *(d.lineno for d in getattr(statement, "decorator_list", ()))])
        span = set(range(first, (statement.end_lineno or statement.lineno) + 1))
        if added.isdisjoint(span):
            continue
        entries: list[tuple[str, str]] | None = None
        if span <= added:
            name = _added_function_name(statement, lazy)
            if name is not None:
                entries = [("added_function", name)]
            elif exists is not None:
                imported = _added_import_names(statement, change.path, added_paths, exists)
                entries = None if imported is None else [("added_import", item) for item in imported]
        if entries is None or any(
            item in mentioned or item in declared_global or (item.startswith("__") and item.endswith("__"))
            for _kind, item in entries
        ):
            blocked |= span
            continue
        explained |= span
        additions.update(entries)
        bound.extend(item for _kind, item in entries)
    if len(bound) != len(set(bound)):  # a new name bound twice: the later binding rebinds it
        return set(), set()
    return explained - blocked, additions


def _lazy_annotations(tree: ast.Module) -> bool:
    """Whether ``from __future__ import annotations`` leaves the module's annotations unevaluated."""
    return any(
        isinstance(statement, ast.ImportFrom)
        and statement.module == "__future__"
        and any(alias.name == "annotations" for alias in statement.names)
        for statement in tree.body
    )


def _lazy_annotation_nodes(tree: ast.AST) -> set[int]:
    """ids of every node inside a parameter, return or variable annotation of ``tree``."""
    found: set[int] = set()
    for node in ast.walk(tree):
        roots: list[ast.expr] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
            roots = [p.annotation for p in parameters if p is not None and p.annotation is not None]
            if node.returns is not None:
                roots.append(node.returns)
        elif isinstance(node, ast.AnnAssign):
            roots = [node.annotation]
        for root in roots:
            found.update(id(part) for part in ast.walk(root))
    return found


def _pure_expression(node: ast.AST | None) -> bool:
    """Whether evaluating ``node`` only builds a value (NF-2026-02542).

    No call but one of ``_PURE_CONSTRUCTORS`` by name, and no lambda, comprehension,
    await, yield or assignment expression: anything else may run code at import time.
    """
    if node is None:
        return True
    for part in ast.walk(node):
        if isinstance(part, ast.Call):
            if not (isinstance(part.func, ast.Name) and part.func.id in _PURE_CONSTRUCTORS):
                return False
        elif not isinstance(part, _PURE_NODES):
            return False
    return True


def _header_pure(node: ast.FunctionDef | ast.AsyncFunctionDef, lazy: bool) -> bool:
    """Whether executing a ``def`` statement only binds it: pure defaults, and pure or
    unevaluated annotations, without type parameters. Decorators are judged by the caller."""
    if getattr(node, "type_params", None):
        return False
    arguments = node.args
    if not all(_pure_expression(default) for default in [*arguments.defaults, *arguments.kw_defaults]):
        return False
    parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, arguments.vararg, arguments.kwarg]
    annotations = [p.annotation for p in parameters if p is not None and p.annotation is not None]
    return lazy or all(_pure_expression(annotation) for annotation in [*annotations, node.returns])


def _import_binding(node: ast.Import | ast.ImportFrom, alias: ast.alias) -> str:
    """The name one import alias binds: ``import a.b`` binds ``a``."""
    if alias.asname:
        return alias.asname
    return alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name


def _assigned_names(targets: Sequence[ast.expr]) -> set[str] | None:
    """The names plain assignment targets bind; None when one is an attribute, subscript or so."""
    names: set[str] = set()
    for target in targets:
        for part in ast.walk(target):
            if isinstance(part, ast.Name):
                names.add(part.id)
            elif not isinstance(part, (ast.Tuple, ast.List, ast.Starred, ast.expr_context)):
                return None
    return names


_BindingStatement = tuple[ast.stmt, tuple[ast.ClassDef, ...], frozenset[str], frozenset[str]]


def _binding_statement(body: Sequence[ast.stmt], line: int, prefix: str, lazy: bool) -> _BindingStatement | None:
    """The statement of ``body`` holding module-level ``line`` when it is a pure binding.

    Returns (statement, enclosing classes, names it binds, header qualnames). A pure
    binding is an import (not ``*``, not ``__future__``), an assignment of names to a
    pure value (:func:`_pure_expression`), a constant expression (a docstring), a ``def``
    header (:func:`_header_pure`), or one of those in a class body. A ``class`` header
    line (bases, keywords, metaclass: class creation runs code at import), a decorator
    line and every other statement are None.
    """
    for node in body:
        decorators = getattr(node, "decorator_list", ())
        first = min([node.lineno, *(decorator.lineno for decorator in decorators)])
        if not first <= line <= (node.end_lineno or node.lineno):
            continue
        if line < node.lineno:  # a decorator runs a call at import time
            return None
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                return None
            if any(alias.name == "*" for alias in node.names):
                return None
            bound = frozenset(_import_binding(node, alias) for alias in node.names)
            return node, (), bound, frozenset()
        if isinstance(node, ast.Assign):
            names = _assigned_names(node.targets)
            if names is None or not _pure_expression(node.value):
                return None
            return node, (), frozenset(names), frozenset()
        if isinstance(node, ast.AnnAssign):
            if not isinstance(node.target, ast.Name) or not _pure_expression(node.value):
                return None
            if not (lazy or _pure_expression(node.annotation)):
                return None
            return node, (), frozenset({node.target.id}), frozenset()
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return node, (), frozenset(), frozenset()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _header_pure(node, lazy):
                return None
            return node, (), frozenset({node.name}), frozenset({prefix + node.name})
        if isinstance(node, ast.ClassDef):
            parts = [*node.bases, *node.keywords]
            header = max([node.lineno, *(part.end_lineno or part.lineno for part in parts)])
            if line <= header:
                # Creating the class runs the bases' __init_subclass__, the metaclass and
                # __set_name__ at import: a changed class header is never a pure binding.
                return None
            found = _binding_statement(node.body, line, f"{prefix}{node.name}.", lazy)
            if found is None:
                return None
            statement, classes, names, targets = found
            return statement, (node, *classes), names | {node.name}, targets
        return None
    return None


def _top_level_names(tree: ast.Module) -> set[str]:
    """The names the module's own top-level code binds (not function or class bodies)."""
    names: set[str] = set()
    pending: list[ast.AST] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(_import_binding(node, alias) for alias in node.names)
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        if not isinstance(node, ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))
    return names


def _reads_binding(node: ast.AST, names: frozenset[str] | set[str], local: set[str]) -> bool:
    """Whether ``node`` can read one of ``names`` (NF-2026-02542).

    A bare name bound to one (``local``), an attribute, import alias or ``global`` of one,
    a string naming one (a ``getattr`` or ``mock.patch`` target), and any dynamic attribute
    or namespace access (``getattr`` with a computed name, ``vars``, ``__dict__``, frames,
    ``sys.modules``), which can name anything.
    """
    if isinstance(node, ast.Name):
        return node.id in local
    if isinstance(node, ast.Attribute):
        if node.attr in names or node.attr in {"__dict__", "f_globals", "f_locals"}:
            return True
        return node.attr == "modules" and _call_name(node.value) == "sys"
    if isinstance(node, ast.alias):
        return node.name.rsplit(".", 1)[-1] in names or (node.asname or "") in local
    if isinstance(node, ast.Constant):
        value = node.value
        return isinstance(value, str) and (value in names or value.rsplit(".", 1)[-1] in names)
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return not local.isdisjoint(node.names)
    if isinstance(node, ast.Call):
        name = _call_name(node.func)
        if name in _DYNAMIC_ATTRIBUTE_CALLS:
            return len(node.args) < 2 or not isinstance(node.args[1], ast.Constant)
        return name in _NAMESPACE_CALLS
    return False


def _mentions_outside(
    tree: ast.Module, names: set[str], changed: set[int], enclosing: set[int], lazy: bool
) -> bool:
    """Whether module-level code other than the ``changed`` statements can read ``names``.

    Function bodies run later and are judged by the tests that execute them; decorators,
    defaults and evaluated annotations are module-level. A ``def``/``class`` binding one
    of the names rebinds it, unless it is a class enclosing a changed statement.
    """
    skipped = _lazy_annotation_nodes(tree) if lazy else set()
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if id(node) in changed or id(node) in skipped:
            continue
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name in names:
                return True
            pending.extend([*node.decorator_list, node.args, *([node.returns] if node.returns else [])])
            continue
        if isinstance(node, ast.ClassDef):
            if node.name in names and id(node) not in enclosing:
                return True
            pending.extend([*node.decorator_list, *node.bases, *node.keywords, *node.body])
            continue
        if _reads_binding(node, names, names):
            return True
        pending.extend(ast.iter_child_nodes(node))
    return False


def _binding_change(
    path: str,
    old: bytes,
    new: bytes,
    outside: Mapping[str, set[int]],
    exists: Callable[[str], bool] | None,
) -> Bindings | None:
    """What a module-level change rebinds, when rebinding is all it does (NF-2026-02542).

    ``outside`` holds the changed module-level lines of each side (``"old"``/``"new"``).
    Each must lie in a pure binding statement (:func:`_binding_statement`). Then neither
    side may reach its own namespace dynamically (:func:`_dynamic_namespace`) nor mention
    a bound name in other module-level code (:func:`_mentions_outside`), no dunder but a
    docstring may change, every top-level name bound must still be bound by the new
    module (a removed one breaks the importers naming it), and a changed import needs
    ``exists`` and must leave the files the module imports unchanged (a new repository
    import runs that module). Any miss is None: the change stays module-level.
    """
    try:
        trees = {"old": ast.parse(old), "new": ast.parse(new)}
    except (SyntaxError, ValueError):
        return None
    names: set[str] = set()
    targets: set[str] = set()
    top: set[str] = set()
    changed: dict[str, set[int]] = {}
    enclosing: dict[str, set[int]] = {}
    imports = False
    for side, tree in trees.items():
        if _dynamic_namespace(tree, _mentioned_names(tree)):
            return None
        lazy = _lazy_annotations(tree)
        changed[side], enclosing[side] = set(), set()
        for line in sorted(outside.get(side, ())):
            found = _binding_statement(tree.body, line, "", lazy)
            if found is None:
                return None
            statement, classes, bound, header = found
            changed[side].add(id(statement))
            enclosing[side].update(id(node) for node in classes)
            names |= bound
            targets |= header
            top |= {classes[0].name} if classes else bound
            imports = imports or isinstance(statement, (ast.Import, ast.ImportFrom))
    if any(name.startswith("__") and name.endswith("__") for name in names):
        return None
    if not top <= _top_level_names(trees["new"]):
        return None
    if imports:
        if exists is None:
            return None
        scans = [scan_imports(source, exists, origin=path) for source in (old, new)]
        if scans[0] is None or scans[0] != scans[1]:
            return None
    for side, tree in trees.items():
        if _mentions_outside(tree, names, changed[side], enclosing[side], _lazy_annotations(tree)):
            return None
    return Bindings(frozenset(names), frozenset(targets))


def _binding_uses(
    source: bytes,
    origin: str,
    names: frozenset[str],
    *,
    own: bool,
    sources: set[str],
    exists: Callable[[str], bool],
) -> tuple[set[str], bool] | None:
    """Where ``origin`` can read one of ``names`` (NF-2026-02542): (the qualnames of the
    functions whose body can, whether its module-level code can); None if it does not parse.

    In the module that binds them (``own``) a bare name is one; elsewhere only a name an
    ``import`` from one of ``sources`` (the module and its importers, which can re-export
    it) bound, or a ``*`` import of one. An import alias at module level only binds.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    local = set(names) if own else set()
    if not own:
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            files = resolve_module(node.module or "", exists, origin=origin, level=node.level)
            if sources.isdisjoint(files):
                continue
            for alias in node.names:
                if alias.name == "*":
                    local |= names
                elif alias.name in names:
                    local.add(alias.asname or alias.name)
    skipped = _lazy_annotation_nodes(tree) if _lazy_annotations(tree) else set()
    scopes = function_scopes(tree)
    functions: set[str] = set()
    module_level = False
    for node in ast.walk(tree):
        if id(node) in skipped or not _reads_binding(node, names, local):
            continue
        owner = _innermost(scopes, getattr(node, "lineno", 0))
        if owner is not None:
            functions.add(owner)
        elif not isinstance(node, ast.alias):
            module_level = True
    return functions, module_level


def classify_python_change(
    old: bytes | None,
    new: bytes | None,
    change: ChangedFile,
    *,
    added_paths: frozenset[str] = frozenset(),
    exists: Callable[[str], bool] | None = None,
) -> PythonChange:
    """Map the changed lines of both sides to function bodies or to module-level code.

    Lines of complete top-level blocks a hunk only adds (:func:`_pure_additions`) are
    neither: they are returned as ``additions``. ``added_paths`` are the Python files the
    same diff adds and ``exists`` answers for the new tree; without ``exists`` an added
    import stays module-level. A module-level change made of pure bindings alone also
    carries them as ``bindings`` (:func:`_binding_change`, NF-2026-02542).
    """
    if change.binary or old is None or new is None:
        return PythonChange(frozenset(), True)
    explained, additions = _pure_additions(old, new, change, added_paths, exists)
    functions: set[str] = set()
    module_level = False
    outside: dict[str, set[int]] = {}
    sides: tuple[tuple[str, bytes, list[tuple[int, int]], set[int]], ...] = (
        ("old", old, change.old_ranges, set()),
        ("new", new, change.new_ranges, explained),
    )
    for side, source, ranges, skip in sides:
        lines = [line for start, count in ranges for line in range(start, start + count)]
        if not lines:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            return PythonChange(frozenset(functions), True)
        scopes = function_scopes(tree)
        inert = _inert_lines(source)
        for line in lines:
            if line in inert or line in skip:
                continue
            owner = _innermost(scopes, line)
            if owner is None:
                module_level = True
                outside.setdefault(side, set()).add(line)
            else:
                functions.add(owner)
    bindings = _binding_change(change.path, old, new, outside, exists) if module_level else None
    return PythonChange(frozenset(functions), module_level, frozenset(additions), bindings)


def _reflects_on_import(source: bytes) -> bool:
    """Whether ``source`` may enumerate the namespace of something it imported.

    Any ``dir``/``vars``/``getmembers`` call with an argument, and any ``.__dict__``, does,
    whatever its target: an alias, an importlib result or a fixture parameter can hold
    the module, so an unknown target fails closed. So does source that does not parse.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _call_name(node.func) in _REFLECTION_CALLS and node.args:
            return True
        if isinstance(node, ast.Attribute) and node.attr == "__dict__":
            return True
    return False


@dataclass(frozen=True)
class _Recorded:
    file: str
    code: frozenset[str]
    code_files: frozenset[str]
    reads: frozenset[str]
    children: frozenset[str]
    incomplete: bool
    # NF-2026-02560: the row's own digests (``ROW_DIGESTS_KEY``), overriding the shared ones.
    digests: Mapping[str, str] = field(default_factory=dict, compare=False)


def row_digests(row: Mapping[str, Any]) -> dict[str, str]:
    """The digests a merged row recorded itself (``ROW_DIGESTS_KEY``, NF-2026-02560).

    A malformed entry is dropped, so its path is judged by the shared, older digest: stale,
    never fresher (fail closed).
    """
    own = row.get(ROW_DIGESTS_KEY)
    if not isinstance(own, Mapping):
        return {}
    return {path: digest for path, digest in own.items() if isinstance(path, str) and isinstance(digest, str)}


@dataclass(frozen=True)
class Selection:
    """The selected tests with their reasons, or why the full suite is required.

    ``notes`` names each change that selected nothing by itself, such as
    ``added_function:<path>::<name>`` (NF-2026-02576).
    """

    full_suite_required: bool
    full_suite_reasons: tuple[str, ...]
    selected: dict[str, tuple[str, ...]]
    changed_paths: tuple[str, ...]
    notes: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_id": SELECTION_SCHEMA_ID,
            "full_suite_required": self.full_suite_required,
            "full_suite_reasons": list(self.full_suite_reasons),
            "changed_paths": list(self.changed_paths),
            "selected_count": len(self.selected),
            "selected": [
                {"test": test, "reasons": list(reasons)}
                for test, reasons in sorted(self.selected.items())
            ],
            "notes": list(self.notes),
        }

    def render(self) -> str:
        if self.full_suite_required:
            return "full_suite_required: " + "; ".join(self.full_suite_reasons)
        lines = [f"{test}\t{'; '.join(reasons)}" for test, reasons in sorted(self.selected.items())]
        lines.append(f"selected {len(self.selected)} test(s) for {len(self.changed_paths)} changed path(s)")
        return "\n".join(lines)


def load_map(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The recorded map, or None with the named reason it cannot be used."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, "map_missing"
    except OSError as exc:
        return None, f"map_unreadable:{type(exc).__name__}"
    try:
        payload = json.loads(raw)
    except ValueError:
        return None, "map_unreadable:invalid_json"
    if not isinstance(payload, dict) or payload.get("schema_id") != SCHEMA_ID:
        return None, "map_schema_mismatch"
    return payload, None


class _Selector:
    def __init__(self, root: Path, base: str, head: str | None, payload: Mapping[str, Any]):
        self.root, self.base, self.head = root, base, head
        objects = payload["objects"]
        self.tests: dict[str, _Recorded] = {}
        for nodeid, row in payload["tests"].items():
            code = frozenset(objects[index] for index in row["code"])
            self.tests[nodeid] = _Recorded(
                file=str(row["file"]),
                code=code,
                code_files=frozenset(item.split("::", 1)[0] for item in code),
                reads=frozenset(row["reads"]),
                children=frozenset(row["children"]),
                incomplete=bool(row["incomplete"]),
                digests=row_digests(row),
            )
        self.digests: dict[str, str] = dict(payload["digests"])
        # A v2 map without it (or with a malformed one) still drifts through the history walk.
        commit = payload.get(RECORDED_COMMIT_KEY)
        self.recorded_commit = commit if isinstance(commit, str) and _COMMIT_OID.fullmatch(commit) else None
        self.import_code = frozenset(payload["import_time"])
        self.import_code_files = frozenset(item.split("::", 1)[0] for item in self.import_code)
        self.import_reads: dict[str, frozenset[str]] = {
            path: frozenset(modules) for path, modules in payload["import_reads"].items()
        }
        self.new_sources: Mapping[str, bytes] = {}
        self.added_paths: frozenset[str] = frozenset()
        self.changed: frozenset[str] = frozenset()
        self.picked: dict[str, set[str]] = {}
        # Reasons of changes that selected nothing by themselves (NF-2026-02576).
        self.notes: set[str] = set()

    def _pick(self, test: str, reason: str, into: dict[str, set[str]] | None = None) -> None:
        """Select ``test`` for ``reason``; ``into`` stages the pick instead (NF-2026-02542)."""
        (self.picked if into is None else into).setdefault(test, set()).add(reason)

    def _new_python_sources(self) -> dict[str, bytes]:
        if self.head is not None:
            names = _git_names(self.root, ["ls-tree", "-r", "-z", "--name-only", self.head])
            wanted = [name for name in names if name.endswith(".py") and not is_ignored(name)]
            return {k: v for k, v in read_blobs(self.root, self.head, wanted).items() if v is not None}
        listing = ["ls-files", "-z", "--cached", "--others", "--exclude-standard"]
        sources: dict[str, bytes] = {}
        for name in _git_names(self.root, listing):
            if name.endswith(".py") and not is_ignored(name) and (self.root / name).is_file():
                sources[name] = (self.root / name).read_bytes()
        return sources

    def _disk_digest(self, path: str) -> str:
        """Digest of the working-tree file; ``missing`` when it is absent or unreadable."""
        try:
            return content_digest((self.root / path).read_bytes())
        except OSError:
            return content_digest(None)

    @staticmethod
    def _own_judged(test: _Recorded, drifted: str | None) -> bool:
        """Whether ``test`` judges the drifted path by its own row digest (NF-2026-02560)."""
        return drifted is not None and drifted in test.digests

    def run(self, changes: Sequence[ChangedFile], changed_paths: tuple[str, ...]) -> Selection:
        new_sources = self._new_python_sources()
        self.new_sources = new_sources
        self.added_paths = frozenset(c.path for c in changes if c.status == "added" and c.path.endswith(".py"))
        self.changed = frozenset(changed_paths)
        graph = ImportGraph(new_sources, (c.path for c in changes if c.status == "deleted"))
        changed_python = {change.path for change in changes if change.path.endswith(".py")}
        # Only repository files are dependencies: a map recorded before NF-2026-01148 holds
        # tmp_path reads under .scratch/, pytest's in-repo basetemp, which no base has a blob
        # of, so each would be stale for ever and select its tests in every selection.
        recorded = {path: digest for path, digest in self.digests.items() if not is_ignored(path)}
        # NF-2026-02560: the paths rows judge by their own digests are read at --base too.
        own_paths = {path for test in self.tests.values() for path in test.digests if not is_ignored(path)}
        wanted = sorted(set(recorded) | own_paths | {c.path for c in changes if c.status != "added"})
        base_blobs = read_blobs(self.root, self.base, wanted)
        for change in changes:
            self._apply_change(change, base_blobs, new_sources, graph)
        self._apply_children(graph, changed_python, set(changed_paths))
        self._apply_dynamic(graph, set(changed_paths))
        self._apply_unmapped(new_sources, {c.path for c in changes if c.status == "added"})
        # NF-2026-01169: a recorded dependency git does not track (an ignored
        # src/*.egg-info/entry_points.txt) has no blob at any base, so it would be stale in every
        # selection. It is judged by the working tree instead; a missing file or a different
        # digest stays stale. Tracked-ness is read once for the whole set, and only when needed.
        blobless = [p for p in sorted(set(recorded) | own_paths) if base_blobs.get(p) is None]
        tracked = set(_git_names(self.root, ["ls-files", "-z", "--cached"])) if blobless else set()
        on_disk = {p for p in blobless if p not in tracked}

        def now(path: str) -> str:
            """The digest ``path`` has where this selection judges it."""
            return self._disk_digest(path) if path in on_disk else content_digest(base_blobs.get(path))

        stale = {p for p, digest in recorded.items() if now(p) != digest}
        # NF-2026-02559: drift git can still diff is classified function-level, like a change.
        stale -= self._apply_drift(stale, base_blobs, on_disk, graph)
        for nodeid, test in self.tests.items():
            references = {test.file} | test.code_files | test.reads | test.children
            for path in sorted(references & stale):
                if path not in test.digests:
                    self._pick(test.file if path == test.file else nodeid, f"stale:{path}")
            # NF-2026-02560: a path the row recorded itself is stale for that row alone.
            for path in sorted(references & own_paths & set(test.digests)):
                if now(path) != test.digests[path]:
                    self._pick(test.file if path == test.file else nodeid, f"stale:{path}")
            if test.incomplete:
                self._pick(nodeid, "incomplete_record")
        for path in sorted(stale):
            modules = set(self.import_reads.get(path, ()))
            if path in self.import_code_files:
                modules.add(path)
            if modules:
                self._pick_importers(graph, modules, f"stale:{path}")
        return Selection(False, (), self._collapsed(), changed_paths, tuple(sorted(self.notes)))

    def _pick_importers(
        self, graph: ImportGraph, modules: Iterable[str], reason: str, drifted: str | None = None
    ) -> None:
        importers = graph.importers(modules)
        for nodeid, test in self.tests.items():
            if self._own_judged(test, drifted):
                continue
            if test.file in importers or not importers.isdisjoint(test.code_files):
                self._pick(nodeid, reason)
        # A conftest runs before every test under its directory: if importing it can
        # break, so can every one of them, whatever they executed.
        for conftest in sorted(importers):
            if conftest.rsplit("/", 1)[-1] == _CONFTEST:
                self._pick_tests_under(conftest, f"conftest:{conftest}:{reason}")

    def _apply_change(
        self,
        change: ChangedFile,
        base_blobs: Mapping[str, bytes | None],
        new_sources: Mapping[str, bytes],
        graph: ImportGraph,
    ) -> None:
        path = change.path
        if is_test_module(path) and change.status != "deleted":
            self._pick(path, "new_test" if change.status == "added" else "changed_test")
        if not path.endswith(".py"):
            self._apply_readers(path, graph, "")
            return
        # NF-2026-02561: a recorded text read of a .py file selects on any change to it.
        self._apply_readers(path, graph, "")
        old = None if change.status == "added" else base_blobs.get(path)
        self._apply_python(change, old, new_sources.get(path), graph, "")

    def _apply_readers(self, path: str, graph: ImportGraph, prefix: str) -> None:
        """The tests that opened ``path`` as data, and the importers of modules that did at import."""
        for nodeid, test in self.tests.items():
            if path in test.reads:
                self._pick(nodeid, f"{prefix}reads:{path}")
        if path in self.import_reads:
            self._pick_importers(graph, self.import_reads[path], f"{prefix}import_reads:{path}")

    def _apply_python(
        self, change: ChangedFile, old: bytes | None, new: bytes | None, graph: ImportGraph, prefix: str
    ) -> None:
        """The function-level rules for one Python file's hunks from ``old`` to ``new``.

        A change passes ``prefix=""``; drift since recording passes ``"drift:"`` with the
        recorded content as ``old`` and the base content as ``new`` (NF-2026-02559).
        """
        path = change.path
        # Drift has no diff-wide added set, so an added import there stays module-level.
        result = classify_python_change(
            old,
            new,
            change,
            added_paths=frozenset() if prefix else self.added_paths,
            exists=None if prefix else self.new_sources.__contains__,
        )
        # NF-2026-02560: drift is relative to the shared digest; a row with its own digest
        # of ``path`` is judged by that digest in :meth:`run`, not by this drift.
        drifted = path if prefix else None
        for qualname in sorted(result.functions):
            target = f"{path}::{qualname}"
            for nodeid, test in self.tests.items():
                if target in test.code and not self._own_judged(test, drifted):
                    self._pick(nodeid, f"{prefix}executes:{target}")
        module_level = result.module_level
        names = {name for _kind, name in result.additions}
        # NF-2026-02576: an importer that can see a new top-level name (it names one, star-
        # imports, reflects on the namespace) keeps the importer rule. The same check runs
        # when the diff also rebinds names, so the binding rule never narrows past it.
        observed = bool(names) and self._observes_namespace(graph, path, names)
        if observed:
            module_level = True
        import_time = any(f"{path}::{q}" in self.import_code for q in result.functions)
        # NF-2026-02542: a change that only rebinds names selects their readers and the
        # direct test importers; drift keeps the importer rule (its base is not the tree).
        narrowed = (
            module_level
            and not observed
            and not import_time
            and not prefix
            and result.bindings is not None
            and self._apply_bindings(graph, path, result.bindings)
        )
        if (module_level or import_time) and not narrowed:
            self._pick_importers(graph, [path], f"{prefix}imports:{path}", drifted)
        if not module_level:
            self.notes.update(f"{prefix}{kind}:{path}::{name}" for kind, name in result.additions)

    def _apply_bindings(self, graph: ImportGraph, path: str, bindings: Bindings) -> bool:
        """Select for a change that only rebinds names of ``path`` (NF-2026-02542).

        Picks every test that executed a changed ``def``/``class`` header's code or a
        function that can read one of the names (:func:`_binding_uses`) -- in ``path`` or
        in any importer of it -- as ``binding:<path>``, and every test whose own file
        imports ``path`` directly as ``imports:<path>``: those import the module at
        collection, so an import-time break of it still fails the selected run. A test
        module reading a name at module level is picked whole. Returns False, picking
        nothing, so that every importer is selected as before, when an importer's source
        is unknown or does not parse, a non-test importer can read a name at module level,
        a read ran at import time, or nothing would be selected.
        """
        importers = graph.importers([path])
        exists = self.new_sources.__contains__
        staged: dict[str, set[str]] = {}
        reads: set[str] = set()
        for importer in sorted(importers):
            source = self.new_sources.get(importer)
            if source is None:
                return False
            uses = _binding_uses(
                source, importer, bindings.names, own=importer == path, sources=importers, exists=exists
            )
            if uses is None:
                return False
            functions, module_level = uses
            if module_level and importer != path:  # the module's own were judged by classify
                if not is_test_module(importer):
                    return False
                self._pick(importer, f"imports:{path}", staged)
            reads.update(f"{importer}::{qualname}" for qualname in functions)
        exact = reads | {f"{path}::{target}" for target in bindings.targets if not target.endswith(".")}
        prefixes = tuple(f"{path}::{target}" for target in bindings.targets if target.endswith("."))

        def hit(code: frozenset[str]) -> bool:
            return not exact.isdisjoint(code) or bool(prefixes) and any(item.startswith(prefixes) for item in code)

        if hit(self.import_code):
            return False
        direct = graph.direct_importers(path)
        for nodeid, test in self.tests.items():
            if hit(test.code):
                self._pick(nodeid, f"binding:{path}", staged)
            if test.file in direct and is_test_module(test.file):
                self._pick(nodeid, f"imports:{path}", staged)
        if not staged:
            return False
        for test, reasons in staged.items():
            self.picked.setdefault(test, set()).update(reasons)
        return True

    def _observes_namespace(self, graph: ImportGraph, path: str, names: Iterable[str]) -> bool:
        """Whether an importer of ``path`` can see new top-level ``names`` of it (NF-2026-02576).

        It can when it names one of them, star-imports, or enumerates the namespace of an
        imported name (:func:`_reflects_on_import`). The module itself, files the diff adds
        (the new-file rule picks their importers) and changed test files (picked whole) are
        judged by their own rules; an importer whose source is unknown observes it.
        """
        mention = re.compile(rb"\b(?:" + rb"|".join(re.escape(n.encode()) for n in sorted(names)) + rb")\b")
        for importer in sorted(graph.importers([path]) - {path} - self.added_paths):
            if importer in self.changed and is_test_module(importer):
                continue
            source = self.new_sources.get(importer)
            if source is None or mention.search(source) or _STAR_IMPORT.search(source):
                return True
            if _REFLECTION_HINT.search(source) and _reflects_on_import(source):
                return True
        return False

    def _apply_drift(
        self,
        stale: set[str],
        base_blobs: Mapping[str, bytes | None],
        on_disk: set[str],
        graph: ImportGraph,
    ) -> set[str]:
        """Classify drift since recording like a change; return the stale paths it handled.

        Only a tracked Python source that is no test module nor global invalidator and that
        exists at ``--base`` qualifies: a stale test file is still picked whole and a data
        file still selects its readers. Its recorded content is located by digest
        (:meth:`_locate_recorded`) and its recorded -> base hunks run through
        :meth:`_apply_python`. A path not located, or whose diff git does not give, stays
        file-level stale (fail closed).
        """
        eligible = sorted(
            path
            for path in stale
            if path.endswith(".py")
            and not is_test_module(path)
            and not is_global_invalidator(path)
            and path not in on_disk
            and base_blobs.get(path) is not None
        )
        if not eligible:
            return set()
        located = self._locate_recorded(eligible)
        hunks = self._drift_hunks(located)
        for path in sorted(hunks):
            self._apply_python(hunks[path], located[path][1], base_blobs[path], graph, "drift:")
            # NF-2026-02561: a text reader of the file depends on all of it, whatever the hunk.
            self._apply_readers(path, graph, "drift:")
        # A child interpreter's run is opaque: drift in its import closure re-runs the test,
        # as file-level stale did through the test's recorded children.
        drifted = set(hunks)
        self._apply_children(graph, drifted, drifted, prefix="drift:")
        # A dynamic importer has no static edge to diff, so drift re-runs it as a change does.
        self._apply_dynamic(graph, drifted)
        return drifted

    def _locate_recorded(self, paths: Sequence[str]) -> dict[str, tuple[str, bytes]]:
        """(commit, content) whose content has the recorded digest, per path git still holds it.

        The map's ``recorded_commit`` is tried first in one cat-file; each other path walks
        its own last ``DRIFT_HISTORY_DEPTH`` commits, the walks run in parallel threads.
        """
        located: dict[str, tuple[str, bytes]] = {}
        if self.recorded_commit is not None:
            try:
                blobs = read_blobs(self.root, self.recorded_commit, paths)
            except SelectionError:
                blobs = {}
            for path in paths:
                data = blobs.get(path)
                if data is not None and content_digest(data) == self.digests[path]:
                    located[path] = (self.recorded_commit, data)
        rest = [path for path in paths if path not in located]
        if rest:
            with ThreadPoolExecutor(max_workers=_io_workers(len(rest))) as pool:
                for path, hit in zip(rest, pool.map(self._walk_history, rest), strict=True):
                    if hit is not None:
                        located[path] = hit
        return located

    def _walk_history(self, path: str) -> tuple[str, bytes] | None:
        """The newest recent commit touching ``path`` whose blob has the recorded digest.

        One ``git log`` lists the commits, newest first; their blobs are read in bounded
        cat-file batches until one matches. None when none does or git fails.
        """
        try:
            raw = _git(self.root, ["log", f"-n{DRIFT_HISTORY_DEPTH}", "--format=%H", self.base, "--", path])
            commits = [oid for oid in raw.decode("ascii", "replace").split() if _COMMIT_OID.fullmatch(oid)]
            for start in range(0, len(commits), _DRIFT_BLOB_CHUNK):
                chunk = commits[start : start + _DRIFT_BLOB_CHUNK]
                blobs = _cat_file_batch(self.root, [f"{commit}:{path}" for commit in chunk])
                for commit, data in zip(chunk, blobs, strict=True):
                    if data is not None and content_digest(data) == self.digests[path]:
                        return commit, data
        except SelectionError:
            return None
        return None

    def _drift_hunks(self, located: Mapping[str, tuple[str, bytes]]) -> dict[str, ChangedFile]:
        """The ``-U0`` hunks of each located path from its recorded commit to ``--base``.

        One ``git diff`` per distinct recorded commit (a single one when the map's
        ``recorded_commit`` held every path), run in parallel threads; a failed diff
        leaves its paths out, so they stay stale.
        """
        groups: dict[str, list[str]] = {}
        for path, (commit, _data) in located.items():
            groups.setdefault(commit, []).append(path)
        if not groups:
            return {}

        def diff(commit: str) -> list[ChangedFile]:
            try:
                text = _git(self.root, [*_DIFF_ARGV, commit, self.base, "--", *sorted(groups[commit])])
            except SelectionError:
                return []
            return parse_diff(text.decode("utf-8", "surrogateescape"))

        commits = sorted(groups)
        hunks: dict[str, ChangedFile] = {}
        with ThreadPoolExecutor(max_workers=_io_workers(len(commits))) as pool:
            for commit, changes in zip(commits, pool.map(diff, commits), strict=True):
                for change in changes:
                    if change.path in groups[commit] and change.status == "modified" and not change.binary:
                        hunks[change.path] = change
        return hunks

    def _apply_children(
        self, graph: ImportGraph, changed_python: set[str], changed: set[str], prefix: str = ""
    ) -> None:
        """A child is opaque: re-run its test when the child's import closure changed.

        A child that could not be narrowed (``*``) or whose closure imports a target this
        selector cannot name can run anything, so any change at all re-runs the test.
        Drift since recording passes ``prefix="drift:"`` with the drifted paths.
        """
        closures: dict[frozenset[str], set[str]] = {}
        for nodeid, test in self.tests.items():
            if not test.children:
                continue
            if test.children not in closures:
                closures[test.children] = graph.closure(test.children - {WHOLE_REPOSITORY})
            closure = closures[test.children]
            if WHOLE_REPOSITORY in test.children or not closure.isdisjoint(graph.opaque):
                hits = changed
            else:
                hits = closure & changed_python
            for path in sorted(hits):
                self._pick(nodeid, f"{prefix}subprocess:{path}")

    def _apply_dynamic(self, graph: ImportGraph, changed: set[str]) -> None:
        """A test file that imports dynamically runs for any change (NF-2026-02219).

        Its dynamic targets are not all static edges, so no diff can prove it unaffected.
        A ``tests/`` helper that imports dynamically marks every test file importing it.
        A conftest's literal targets are edges, so its tests follow the conftest rule in
        :meth:`_pick_importers`; a conftest with an unknown target -- its own, or one of a
        ``tests/`` helper it imports -- marks every test under it.
        """
        if not changed:
            return
        for path in sorted(self.new_sources):
            if path.startswith("tests/") and path.rsplit("/", 1)[-1] == _CONFTEST:
                hidden = {item for item in graph.closure([path]) & graph.opaque if item.startswith("tests/")}
                for source in sorted(hidden):
                    self._pick_tests_under(path, f"conftest:{path}:dynamic_import:{source}")
        for path in sorted(graph.dynamic):
            if not path.startswith("tests/") or path.rsplit("/", 1)[-1] == _CONFTEST:
                continue
            for importer in sorted(graph.importers([path])):
                if is_test_module(importer):
                    self._pick(importer, f"dynamic_import:{path}")

    def _pick_tests_under(self, conftest: str, reason: str) -> None:
        """Every test file in the directory tree a conftest applies to, picked whole."""
        prefix = conftest[: -len(_CONFTEST)]
        files = {test.file for test in self.tests.values()} | set(self.new_sources)
        for path in sorted(files):
            if path.startswith(prefix) and is_test_module(path):
                self._pick(path, reason)

    def _apply_unmapped(self, new_sources: Mapping[str, bytes], added: set[str]) -> None:
        mapped = {test.file for test in self.tests.values()}
        for path in sorted(new_sources):
            if is_test_module(path) and path not in mapped and path not in added:
                self._pick(path, "unmapped")

    def _collapsed(self) -> dict[str, tuple[str, ...]]:
        """Drop picks under a deleted file; a selected test file absorbs its test ids."""
        # pytest exits 4 on a path that does not exist, losing the whole selected run.
        picked = {k: v for k, v in self.picked.items() if k.split("::", 1)[0] in self.new_sources}
        merged: dict[str, set[str]] = {k: set(v) for k, v in picked.items() if "::" not in k}
        for test, reasons in picked.items():
            if "::" in test:
                owner = test.split("::", 1)[0]
                merged.setdefault(owner if owner in merged else test, set()).update(reasons)
        return {test: tuple(sorted(reasons)) for test, reasons in sorted(merged.items())}


def select_tests(
    root: Path,
    base: str,
    *,
    head: str | None = None,
    paths: Sequence[str] = (),
    map_path: Path | None = None,
) -> Selection:
    """Apply the selection rules to the diff ``base..head`` (or ``base..working tree``)."""
    root = Path(root)
    _git(root, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
    changes = collect_changes(root, base, head, paths)
    changed_paths = tuple(sorted({change.path for change in changes}))
    reasons = [f"global_invalidator:{path}" for path in changed_paths if is_global_invalidator(path)]
    payload, problem = load_map(map_path or map_directory(root) / MAP_FILE_NAME)
    if problem is not None:
        reasons.append(problem)
    if reasons or payload is None:
        return Selection(True, tuple(reasons), {}, changed_paths)
    try:
        selector = _Selector(root, base, head, payload)
    except (KeyError, IndexError, TypeError, AttributeError):
        return Selection(True, ("map_schema_mismatch",), {}, changed_paths)
    return selector.run(changes, changed_paths)


def _explain_main(map_path: Path, as_json: bool) -> int:
    """``--explain-incomplete``: the map's incomplete records counted per reason (NF-2026-02542)."""
    payload, problem = load_map(map_path)
    explained: dict[str, Any] | None = None
    if payload is not None:
        try:
            explained = explain_incomplete(payload)
        except (KeyError, TypeError, AttributeError):
            problem = "map_schema_mismatch"
    if explained is None:
        print(f"test_impact_select: {problem or 'map_schema_mismatch'}", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(explained, indent=2, sort_keys=True))
        return 0
    for reason, count in explained["reasons"].items():
        print(f"{reason}\t{count}")
    print(f"incomplete {explained['incomplete']} of {explained['tests']} recorded test(s)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m aiworkhub.test_impact_select",
        description="Select the tests a change can affect from the recorded test impact map.",
    )
    parser.add_argument(
        "--base", default=None, help="revision the change is measured from (required unless --explain-incomplete)"
    )
    parser.add_argument("--head", default=None, help="compare against this revision, not the working tree")
    parser.add_argument("--paths", nargs="*", default=[], help="limit the diff to these paths")
    parser.add_argument("--json", action="store_true", help="print the selection as JSON")
    parser.add_argument("--root", default=None, help="repository root (default: git toplevel)")
    parser.add_argument("--map", default=None, help="map file (default: the recorder's location)")
    parser.add_argument(
        "--explain-incomplete",
        action="store_true",
        help="print how many recorded tests are incomplete per reason instead of selecting",
    )
    args = parser.parse_args(argv)
    if args.base is None and not args.explain_incomplete:
        parser.error("--base is required")
    try:
        if args.explain_incomplete and args.map:
            return _explain_main(Path(args.map), args.json)
        if args.root is not None:
            root = Path(args.root)
        else:
            toplevel = _git(Path.cwd(), ["rev-parse", "--show-toplevel"])
            root = Path(toplevel.decode("utf-8", "surrogateescape").strip())
        if args.explain_incomplete:
            return _explain_main(map_directory(root) / MAP_FILE_NAME, args.json)
        selection = select_tests(
            root,
            args.base,
            head=args.head,
            paths=args.paths,
            map_path=Path(args.map) if args.map else None,
        )
    except SelectionError as exc:
        print(f"test_impact_select: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(selection.to_json(), indent=2, sort_keys=True))
    else:
        print(selection.render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
