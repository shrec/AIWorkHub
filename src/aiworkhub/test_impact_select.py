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
  file under that conftest's directory is selected (``conftest:<conftest>:<reason>``):
  for a located module-level change only when importing the conftest imports the file at
  import time, or the conftest imports it directly inside a function and the hunks touched
  a top-level name it reaches through that import or import-time code (NF-2026-02691,
  :meth:`_Selector._pick_conftests`); a dynamic, unparsable or star-importing conftest, an
  unrecorded function-local import or an unresolvable use of one keeps the fan-out, noted
  as ``conftest_fanout_kept:<conftest>:<cause>``. A function-body edit fans out
  (``conftest:<conftest>:references:<path>``) only when a conftest function no recorded
  row vouches for (a hook, a wider-scope fixture's teardown) reaches the edited name;
* a stale Python source that is no test module nor conftest is classified like a change
  when git still holds its recorded content -- at the map's ``recorded_commit`` or in
  one of the last ``DRIFT_HISTORY_DEPTH`` commits touching it, matched by digest: the
  recorded -> ``--base`` hunks go through the rules above as ``drift:executes:...`` /
  ``drift:imports:...`` (NF-2026-02559). Unlocated, or on any git error, it stays
  ``stale:<path>``;
* a test file whose own text ties it to the change, with no edge, is selected whole
  (NF-2026-02645, :meth:`_Selector._apply_contracts`, reported as ``contract_neighbours``):
  a repository rule walking a directory that holds a changed path (``rule_scan:<dir>``), a
  read of a changed module's source (``reads_source:<path>``), a mention of a changed path
  or file name, top-level name or string literal (``names_path:``/``names_symbol:``/
  ``names_literal:``), or a monkeypatch of a changed name (``monkeypatches:<path>::<name>``),
  bounded by the ``CONTRACT_*`` thresholds; a ``tests/`` helper passes it to its importers.
  NF-2026-02881: also, uncapped, a read of a changed name as an attribute of the imported
  module (``A.func()`` after ``import pkg.A as A``/``from pkg import A``) no complete row of
  the file executed (``calls_attribute:<path>::<name>``), and a changed path -- a ``.py``
  source included -- spelled as quoted segments (``SRC / 'pkg' / 'A.py'``, ``names_path:``);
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
import bisect
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import tokenize
from collections import OrderedDict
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
# NF-2026-03192: a row whose only incompleteness is a skip (``SKIPPED_KEY``), the platform the
# map was recorded on (``PLATFORM_KEY``), and why each ``*`` child of a row is the whole
# repository (``CHILD_REASONS_KEY``, reason -> count). A map or row without them is read as
# before: a skipped row is incomplete, and a ``*`` is unexplained.
SKIPPED_KEY = "skipped"
PLATFORM_KEY = "platform"
CHILD_REASONS_KEY = "child_reasons"
# A child's ``-c`` payload or script longer than this is not parsed: its child stays ``*``.
MAX_CHILD_SOURCE = 65536


def current_platform() -> str:
    """``windows``, ``linux`` or ``macos`` for this process; ``""`` when it is none of them.

    The recorder stamps it into the map (``PLATFORM_KEY``) and the selector compares it, so
    a skip is trusted only on a platform this names. Unknown is never equal to anything.
    """
    try:
        from .platform_io import is_linux, is_macos, is_windows
    except ImportError:  # loaded outside the package: the platform is not known
        return ""
    for name, probe in (("windows", is_windows), ("linux", is_linux), ("macos", is_macos)):
        if probe():
            return name
    return ""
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
# prints one ``SHARD_REPORT_PREFIX`` line naming where it wrote; any tool can print and
# read it, so nothing here is pytest's.
SHARD_REPORT_PREFIX = "aiworkhub-test-impact-shards: "
FALLBACK_SHARD_PARENT = "aiworkhub-test-impact"
# NF-2026-02742: the recorder's terminal line when a session leaves the map as it was,
# ``f"{MAP_NOT_WRITTEN_PREFIX}{reason}{MAP_NOT_WRITTEN_SUFFIX}"``, so whoever ran the
# recording (the release cut, an operator) reads why from the run's output.
MAP_NOT_WRITTEN_PREFIX = "test_impact: map not written ("
MAP_NOT_WRITTEN_SUFFIX = "); the previous map is unchanged"
# The reason prefix of a session that ran less than the whole suite (``merge_shards``).
PARTIAL_SESSION_REASON = "partial_session"


def shard_root_key(root: str | os.PathLike[str]) -> str:
    """The tree's key in a fallback shard path: sha256 of its normcased real path."""
    text = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(root))))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:32]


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
    # NF-2026-02691: the static and literal dynamic targets imported at import time, by an
    # import or call not nested in a ``def``/``async def``/``lambda`` body.
    import_time: frozenset[str] = frozenset()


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
    """The repository files ``source`` imports, statically and dynamically; None if unparsable.

    ``import_time`` holds those an import or call outside every function body imports
    (NF-2026-02691): a decorator, a default, a class body or an ``if`` at module level runs
    when the module is imported, a ``def``/``async def``/``lambda`` body only when called.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    static: set[str] = set()
    dynamic: set[str] = set()
    eager: set[str] = set()
    opaque = False
    pending: list[tuple[ast.AST, bool]] = [(tree, False)]
    while pending:
        node, nested = pending.pop()
        found: set[str] = set()
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.update(resolve_module(alias.name, exists, origin=origin))
            static |= found
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            found.update(resolve_module(module, exists, origin=origin, level=node.level))
            for alias in node.names:
                if alias.name != "*":
                    dotted = f"{module}.{alias.name}" if module else alias.name
                    found.update(resolve_module(dotted, exists, origin=origin, level=node.level))
            static |= found
        elif isinstance(node, ast.Call):
            is_dynamic, target = _dynamic_target(node)
            if target is not None:
                found.update(resolve_module(target, exists, origin=origin))
                dynamic |= found
            elif is_dynamic:
                opaque = True
        if not nested:
            eager |= found
        inner: set[int] = set()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inner = {id(statement) for statement in node.body}
        elif isinstance(node, ast.Lambda):
            inner = {id(node.body)}
        pending.extend((child, nested or id(child) in inner) for child in ast.iter_child_nodes(node))
    if origin is not None:
        static.discard(origin)
        dynamic.discard(origin)
        eager.discard(origin)
    return ImportScan(frozenset(static), frozenset(dynamic), opaque, frozenset(eager))


def imported_files(
    source: bytes | str, exists: Callable[[str], bool], *, origin: str | None = None
) -> set[str] | None:
    """Repository files ``source`` imports with ``import`` statements; None when it does not parse."""
    scan = scan_imports(source, exists, origin=origin)
    return None if scan is None else set(scan.static)


# NF-2026-03192: what a child's source can do that no import edge shows. Each is a name the
# scan refuses to narrow (the child stays ``*``): code built or imported by name at run time,
# a nested process launch, and a file read (a data file a child reads has no edge either).
_UNSEEN_NAMES = _MODULE_IMPORTERS | frozenset(
    {
        "exec", "eval", "getattr", "globals", "locals", "vars", "breakpoint", "run_path", "exec_module",
        "load_module", "find_module", "__builtins__",
    }
)
_LAUNCH_NAMES = frozenset(
    {
        "system", "popen", "Popen", "fork", "forkpty", "posix_spawn", "posix_spawnp", "startfile",
        "check_call", "check_output", "getoutput", "getstatusoutput", "create_subprocess_exec",
        "create_subprocess_shell", "subprocess_exec", "subprocess_shell",
    }
)
_EXEC_FAMILY = re.compile(r"(?:exec|spawn)[lv]p?e?")
_FILE_ACCESS_NAMES = frozenset(
    {
        "open", "fdopen", "open_code", "FileIO", "read_text", "read_bytes",
        "listdir", "scandir", "walk", "fwalk", "iterdir", "glob", "rglob",
    }
)
# The standard-library modules a narrowed child may import: none reads a file, runs code or
# launches a process for its caller except through a name above. An allowlist, so a module nobody
# thought of (sqlite3, shutil, zipfile, ...) keeps the child ``*`` instead of hiding what it read.
_PLAIN_MODULES = frozenset(
    {
        "__future__", "_thread", "abc", "array", "asyncio", "atexit", "base64", "binascii", "bisect",
        "builtins", "collections", "contextlib", "contextvars", "copy", "dataclasses", "datetime",
        "decimal", "enum", "errno", "faulthandler", "fractions", "functools", "gc", "getpass",
        "hashlib", "heapq", "hmac", "io", "itertools", "json", "locale", "math", "msvcrt", "numbers",
        "operator", "os", "pathlib", "platform", "queue", "random", "re", "resource", "secrets",
        "select", "selectors", "signal", "socket", "stat", "statistics", "string", "struct", "sys",
        "tempfile", "textwrap", "threading", "time", "traceback", "types", "typing", "uuid",
        "warnings", "weakref", "zlib",
    }
)
_STDLIB_MODULES: frozenset[str] = frozenset(getattr(sys, "stdlib_module_names", ()))


@dataclass(frozen=True)
class ChildScan:
    """What a child interpreter's source starts from: repository files, or why it is ``*``."""

    entries: frozenset[str]
    reason: str | None = None  # set: the child cannot be narrowed (``entries`` is then empty)


def _unseen_reason(name: str) -> str | None:
    if name in _UNSEEN_NAMES:
        return f"unseen_code:{name}"
    if name in _LAUNCH_NAMES or _EXEC_FAMILY.fullmatch(name):
        return f"process_launch:{name}"
    if name in _FILE_ACCESS_NAMES:
        return f"file_access:{name}"
    return None


def _node_reason(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return _unseen_reason(node.id)
    if isinstance(node, ast.Attribute):
        return _unseen_reason(node.attr)
    if isinstance(node, ast.ImportFrom):
        return next((found for alias in node.names if (found := _unseen_reason(alias.name))), None)
    if isinstance(node, ast.Call) and _dynamic_target(node)[0]:
        return "unseen_code:dynamic_import"
    return None


def scan_child_source(
    source: bytes | str,
    exists: Callable[[str], bool],
    *,
    shadowed: Callable[[str], bool] | None = None,
) -> ChildScan:
    """The repository files a child's ``-c`` payload or script starts from (NF-2026-03192).

    One parse, bounded by ``MAX_CHILD_SOURCE``. Static imports of repository modules are the
    entries. A source importing only the standard library, with no dynamic import or
    execution, no nested process launch and no file access, has no entries at all. Anything
    else -- too long, unparsable, a refused name, a standard-library module outside
    ``_PLAIN_MODULES``, a relative import, an import that is neither repository nor
    standard library -- is the named reason it stays ``*``.
    ``shadowed`` says a standard-library name is a local module of the script's directory.
    """
    if len(source) > MAX_CHILD_SOURCE:
        return ChildScan(frozenset(), "payload_oversized")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ChildScan(frozenset(), "payload_unparsable")
    entries: set[str] = set()
    foreign: set[str] = set()
    for node in ast.walk(tree):
        reason = _node_reason(node)
        if reason is not None:
            return ChildScan(frozenset(), reason[:80])
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                return ChildScan(frozenset(), "relative_import")
            base = node.module or ""
            modules = [base, *(f"{base}.{alias.name}" if base else alias.name for alias in node.names)]
        else:
            continue
        for name in modules:
            if not name or name.endswith(".*"):
                continue
            found = resolve_module(name, exists)
            top = name.split(".", 1)[0]
            if found:
                entries.update(found)
            elif top not in _STDLIB_MODULES or (shadowed is not None and shadowed(top)):
                foreign.add(top)
            elif top not in _PLAIN_MODULES:
                return ChildScan(frozenset(), f"unseen_module:{name}"[:80])
    if entries:
        return ChildScan(frozenset(entries))
    if foreign:
        return ChildScan(frozenset(), f"non_stdlib_import:{min(foreign)}"[:80])
    return ChildScan(frozenset())


def child_can_load(path: str, package_prefixes: tuple[str, ...]) -> bool:
    """Whether a changed path can alter an opaque child (NF-2026-03192).

    A child imports Python files that are not test modules, and loads as data the non-Python
    files under a package directory (``package_prefixes``, each ending in ``/``). A changed
    document elsewhere, or a changed test module, is neither.
    """
    if path.endswith(".py"):
        return not is_test_module(path)
    return path.startswith(package_prefixes)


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
        # NF-2026-02691: the subset of each file's edges it imports at import time.
        self._import_time: dict[str, set[str]] = {}
        for path, data in sources.items():
            scan = scan_imports(data, exists, origin=path)
            if scan is None:
                self._edges[path] = set()
                self._import_time[path] = set()
                self.dynamic.add(path)
                self.opaque.add(path)
                continue
            self._edges[path] = set(scan.static | scan.dynamic)
            self._import_time[path] = set(scan.import_time)
            if scan.dynamic or scan.opaque:
                self.dynamic.add(path)
            if scan.opaque:
                self.opaque.add(path)
        self._reverse: dict[str, set[str]] = {}
        for path, targets in self._edges.items():
            for target in targets:
                self._reverse.setdefault(target, set()).add(path)
        self._import_time_reverse: dict[str, set[str]] = {}
        for path, targets in self._import_time.items():
            for target in targets:
                self._import_time_reverse.setdefault(target, set()).add(path)

    def importers(self, targets: Iterable[str]) -> set[str]:
        """``targets`` and every file that imports one of them, transitively."""
        return _reach(targets, self._reverse)

    def import_time_importers(self, targets: Iterable[str]) -> set[str]:
        """``targets`` and every file whose import imports one of them, transitively over
        import-time edges only (NF-2026-02691): importing such a file runs the target."""
        return _reach(targets, self._import_time_reverse)

    def direct_importers(self, target: str) -> set[str]:
        """The files whose own import statements name ``target`` (NF-2026-02542)."""
        return set(self._reverse.get(target, ()))

    def local_imports(self, path: str) -> set[str]:
        """The files ``path`` imports only inside a function body (NF-2026-02691)."""
        return self._edges.get(path, set()) - self._import_time.get(path, set())

    def closure(self, starts: Iterable[str]) -> set[str]:
        """``starts`` and every file they import, transitively."""
        return _reach(starts, self._edges)


@dataclass(frozen=True)
class LocalImport:
    """How a conftest imports one repository file inside function bodies (NF-2026-02691).

    ``owners`` maps each conftest top-level name (the first piece of a recorded qualname)
    whose body imports the file to the top-level names of the file it reaches through the
    imported binding, None when one use of the binding is not an attribute nor a literal
    ``getattr``/``setattr``/``delattr`` name; ``eager_owners`` are the wider-scope generator
    fixtures among them, whose teardown no row records.
    """

    owners: Mapping[str, frozenset[str] | None]
    eager_owners: frozenset[str] = frozenset()

    def references(self) -> frozenset[str] | None:
        """The names every owner reaches together; None when one owner's are unknown."""
        found: set[str] = set()
        for names in self.owners.values():
            if names is None:
                return None
            found |= names
        return frozenset(found)


@dataclass(frozen=True)
class _Touched:
    """What a located change touched in its module, for the conftest rule (NF-2026-02691).

    ``names``: the top-level names its hunks touched, None when they touched import-time
    code; ``module_level``: whether importing the module can now behave differently.
    """

    names: frozenset[str] | None
    module_level: bool


def _alias_references(scope: ast.AST, bound: str) -> frozenset[str] | None:
    """The attributes ``scope`` reads off the name ``bound``; None on any other use of it."""
    names: set[str] = set()
    consumed: set[int] = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == bound:
            names.add(node.attr)
            consumed.add(id(node.value))
        elif (
            isinstance(node, ast.Call)
            and _call_name(node.func) in _DYNAMIC_ATTRIBUTE_CALLS
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == bound
        ):
            literal = _literal_text(node.args[1])
            if literal is None:
                return None
            names.add(literal)
            consumed.add(id(node.args[0]))
    for node in ast.walk(scope):
        if isinstance(node, ast.Name) and node.id == bound and id(node) not in consumed:
            return None
    return frozenset(names)


def _package_references(chain: Sequence[str], dotted: str, level: int) -> dict[str, frozenset[str] | None]:
    """For the package files of ``chain`` (all but its last), the name of the next piece of
    an absolute ``dotted`` each one binds; None when the pieces cannot be paired."""
    segments = [part for part in dotted.split(".") if part]
    paired = not level and len(segments) == len(chain)
    return {
        file: frozenset({segments[index + 1]}) if paired else None for index, file in enumerate(chain[:-1])
    }


def _local_alias_targets(
    node: ast.Import | ast.ImportFrom, alias: ast.alias, scope: ast.AST, origin: str, exists: Callable[[str], bool]
) -> dict[str, frozenset[str] | None]:
    """The repository files one function-local import alias runs, with the top-level names
    of each that the enclosing function ``scope`` can reach through it (NF-2026-02691)."""
    if isinstance(node, ast.Import):
        chain = resolve_module(alias.name, exists, origin=origin)
        if not chain:
            return {}
        found = _package_references(chain, alias.name, 0)
        complete = len(chain) == len([part for part in alias.name.split(".") if part])
        if alias.asname and complete:
            found[chain[-1]] = _alias_references(scope, alias.asname)
        elif "." not in alias.name and complete:
            found[chain[-1]] = _alias_references(scope, alias.name)
        else:  # ``import a.b`` binds ``a``: the attribute path to ``b`` is not followed
            found = dict.fromkeys(chain)
        return found
    module = node.module or ""
    package = resolve_module(module, exists, origin=origin, level=node.level)
    dotted = f"{module}.{alias.name}" if module else alias.name
    member = resolve_module(dotted, exists, origin=origin, level=node.level)
    if not package and not member:
        return {}
    bound = alias.asname or alias.name
    if len(member) > len(package) and tuple(member[: len(package)]) == tuple(package):
        found = _package_references(member, dotted, node.level)
        found[member[-1]] = _alias_references(scope, bound)
        return found
    if not package:
        return dict.fromkeys(member)
    found = _package_references(package, module, node.level)
    found[package[-1]] = frozenset({alias.name})
    for file in member:  # a name the module binds: no other file than its own chain runs
        found.setdefault(file, None)
    return found


def _wide_generator_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether ``node`` has teardown (a ``yield`` or a ``request.addfinalizer`` call) and is
    decorated with a non-``function`` (or computed) scope."""
    # ponytail: an aliased decorator (``wide = pytest.fixture(scope="session")``) reads as
    # function scope; resolve module-level aliases if a conftest ever defines one.
    scoped = any(
        isinstance(decorator, ast.Call)
        and any(keyword.arg == "scope" and _literal_text(keyword.value) != "function" for keyword in decorator.keywords)
        for decorator in node.decorator_list
    )
    return scoped and any(
        isinstance(part, (ast.Yield, ast.YieldFrom))
        or (isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr == "addfinalizer")
        for part in ast.walk(node)
    )


def conftest_local_imports(
    source: bytes, origin: str, exists: Callable[[str], bool]
) -> tuple[dict[str, LocalImport], str | None]:
    """Each repository file a conftest imports inside a function body (NF-2026-02691).

    Returns (file -> :class:`LocalImport`, refusal): ``unparsable`` or ``star_import``
    refuse, and the conftest then keeps the transitive fan-out of every static edge.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return {}, "unparsable"
    if any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names) for node in ast.walk(tree)
    ):
        return {}, "star_import"
    owners: dict[str, dict[str, frozenset[str] | None]] = {}
    eager_owners: dict[str, set[str]] = {}
    # (node, outermost enclosing function, top-level name, inside a wide generator fixture)
    pending: list[tuple[ast.AST, ast.AST | None, str | None, bool]] = [(tree, None, None, False)]
    while pending:
        node, scope, top, eager = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)) and scope is not None:
            owner = top or ""
            for alias in node.names:
                for file, references in _local_alias_targets(node, alias, scope, origin, exists).items():
                    if file == origin:
                        continue
                    reached = owners.setdefault(file, {})
                    if owner in reached:
                        seen = reached[owner]
                        references = None if seen is None or references is None else seen | references
                    reached[owner] = references
                    if eager:
                        eager_owners.setdefault(file, set()).add(owner)
            continue
        for child in ast.iter_child_nodes(node):
            child_scope, child_top, child_eager = scope, top, eager
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                name = "<lambda>" if isinstance(child, ast.Lambda) else child.name
                child_top = top or name
                if scope is None and not isinstance(child, ast.ClassDef):
                    child_scope = child
                    child_eager = not isinstance(child, ast.Lambda) and _wide_generator_fixture(child)
            pending.append((child, child_scope, child_top, child_eager))
    found = {
        file: LocalImport(dict(reached), frozenset(eager_owners.get(file, ())))
        for file, reached in owners.items()
    }
    return found, None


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


def explain_children(payload: Mapping[str, Any]) -> dict[str, Any]:
    """How many recorded tests have a ``*`` child, and how many carry each reason (NF-2026-03192).

    A test counts once per distinct reason its row names (``CHILD_REASONS_KEY``); a ``*`` row
    without reasons (recorded before them) counts as ``UNEXPLAINED_INCOMPLETE``.
    """
    rows = payload["tests"]
    counts: dict[str, int] = {}
    whole = 0
    for row in rows.values():
        if WHOLE_REPOSITORY not in row["children"]:
            continue
        whole += 1
        reasons = row.get(CHILD_REASONS_KEY)
        named = sorted(reason for reason in reasons if isinstance(reason, str)) if isinstance(reasons, Mapping) else []
        for reason in named or [UNEXPLAINED_INCOMPLETE]:
            counts[reason] = counts.get(reason, 0) + 1
    return {"tests": len(rows), "whole_repository": whole, "reasons": dict(sorted(counts.items()))}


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


# NF-2026-02645: contract neighbours. A test can contradict a change with no import or call
# edge to it: a repository rule walking src/ or tests/, a test reading a changed module's
# source, naming the changed file, a changed name or a changed diagnostic string, or
# monkeypatching a changed function (:meth:`_Selector._apply_contracts`). The bounds:
# * a changed name counts with CONTRACT_MIN_NAME_CHARS characters past leading underscores:
#   ``f``, ``run``, ``main``, ``load``, ``alpha`` name too many things to mean one definition;
#   a monkeypatched name with CONTRACT_MIN_PATCHED_NAME_CHARS, as the patching file must also
#   import the changed module directly or name it;
# * a changed string literal piece (split at f-string fields, %-formats, escapes and line
#   breaks; docstrings excluded) or file name counts with CONTRACT_MIN_LITERAL_CHARS to
#   CONTRACT_MAX_LITERAL_CHARS characters holding a run of three letters;
# * a name, literal, file name or monkeypatched name more than CONTRACT_MAX_TERM_TEST_FILES
#   test files name is too common to tie them to the change: it selects nothing and is
#   counted (``contract_terms_too_common``) and noted
#   (``contract_too_common:<kind>:<term>:<files>``). A full changed path, a directory walk
#   and a source read are never too common, unless a conftest fans one out past that cap;
# * more than CONTRACT_MAX_TERMS searched path and literal terms is no bounded search:
#   the selection refuses (``contract_terms_over_limit:<terms>:<limit>``), full suite.
# Every selection measures these bounds in ``Selection.contract_stats``.
CONTRACT_MIN_NAME_CHARS = 6
CONTRACT_MIN_PATCHED_NAME_CHARS = 3
CONTRACT_MIN_LITERAL_CHARS = 8
_QUOTE = "[\"']"


def path_segment_pattern(path: str) -> str | None:
    """The regex source of ``path`` spelled as segments, or None without a parent (NF-2026-02839).

    A test opens ``data/x.json`` as ``ROOT / 'data' / 'x.json'`` or
    ``os.path.join(ROOT, 'data', 'x.json')``: the full path never occurs in its text and a
    short basename alone names nothing. The parent-directory literal (or a literal holding
    a trailing run of the parent's segments, ``'pkg/data'``) followed by the basename
    literal, joined by ``/`` or ``,`` with optional spaces, in either quote style, names the
    file whatever the basename's length. One definition for the static neighbour lane
    (:func:`aiworkhub.neighbour_select._with_referencing`) and the contract lane.
    """
    parent, sep, name = path.rpartition("/")
    parts = [part for part in parent.split("/") if part] if sep else []
    if not parts or not name:
        return None
    suffixes = sorted(
        {"/".join(parts[start:]) for start in range(len(parts))}, key=lambda item: (-len(item), item)
    )
    directory = "|".join(re.escape(item) for item in suffixes)
    return rf"{_QUOTE}(?:{directory}){_QUOTE}\s*[/,]\s*{_QUOTE}{re.escape(name)}{_QUOTE}"
CONTRACT_MAX_LITERAL_CHARS = 160
CONTRACT_MAX_TERM_TEST_FILES = 24
CONTRACT_MAX_TERMS = 512
# A changed text file is read from the working tree only inside the repository root and up
# to this many bytes; past it (or outside the root) the selection refuses
# (``contract_unreadable:<path>:<cause>``), full suite. A walk's receiver binding past
# CONTRACT_MAX_NAME_ANCHORS anchors, or unsettled within the rounds those anchors bound,
# refuses too (``contract_scan_unsettled:<path>:<rounds>``).
CONTRACT_MAX_READ_BYTES = 8 * 1024 * 1024
CONTRACT_MAX_NAME_ANCHORS = 256
# Facts are keyed by (path, content digest): an unchanged file is never re-scanned within the
# process, a miss scans it whole. LRU-bounded, with hit, miss and eviction counters.
CONTRACT_CACHE_LIMIT = 8192
_CONTRACT_ROOT = "tests/"
_WALK_METHODS = frozenset({"rglob", "glob", "iterdir", "walk"})
_WALK_MODULES = frozenset({"os", "glob"})
_WALK_FUNCTIONS = frozenset({"walk", "listdir", "scandir", "glob", "iglob"})
_PATH_METHODS = frozenset({"resolve", "absolute", "expanduser"})
_PATH_WRAPPERS = frozenset(
    {
        "Path", "PurePath", "PosixPath", "WindowsPath", "PurePosixPath", "PureWindowsPath",
        "str", "fspath", "realpath", "abspath", "normpath",
    }
)
_SETATTR_CALLS = frozenset({"setattr", "delattr"})
_SOURCE_READERS = frozenset({"getsource", "getsourcelines", "getsourcefile", "getfile"})
_GLOB_CHARS = frozenset("*?[")
# Cheap prefilter: only a file matching it is parsed for walks, source reads and patches.
_CONTRACT_HINT = re.compile(rb"glob|iterdir|walk|listdir|scandir|setattr|delattr|patch|__file__|getsource|getfile")
_IDENTIFIER = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*")
_LETTER_RUN = re.compile(r"[A-Za-z]{3}")
_LITERAL_SPLIT = re.compile(r"\{[^{}]*\}|%[-#0 +.\d]*[a-zA-Z]|\\.|\n")
_DRIVE = re.compile(r"[A-Za-z]:")
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", None)


@dataclass(frozen=True)
class ContractFacts:
    """What one file under ``tests/`` says about the repository, from its text (NF-2026-02645).

    ``identifiers``: every identifier-shaped token, in code, strings and comments;
    ``scan_prefixes``: the repository paths (``""`` the root) a walk or glob of it reads;
    ``source_modules``: dotted modules whose source it reads; ``patched``: the attribute
    names a ``setattr``/``delattr``/``patch`` of it targets. A file that does not parse has
    only identifiers: the import graph marks it opaque, so its tests run for any change.
    ``scan_round_cap``: 0, or the round cap a walking file's bindings did not settle within.
    """

    identifiers: frozenset[str]
    scan_prefixes: frozenset[str] = frozenset()
    source_modules: frozenset[str] = frozenset()
    patched: frozenset[str] = frozenset()
    scan_round_cap: int = 0


# Keyed by (kind, path, content digest): ``facts`` for :func:`contract_facts`, ``attributes``
# for :func:`attribute_references` (NF-2026-02881); one bound and one set of counters.
_contract_cache: OrderedDict[tuple[str, str, str], Any] = OrderedDict()
_contract_cache_lock = threading.Lock()
_contract_cache_counts = {"hits": 0, "misses": 0, "evictions": 0}


def contract_cache_stats() -> dict[str, int]:
    """The process-wide contract facts cache counters, its size and its bound."""
    with _contract_cache_lock:
        return {**_contract_cache_counts, "size": len(_contract_cache), "limit": CONTRACT_CACHE_LIMIT}


def _digest_cached(kind: str, path: str, data: bytes, scan: Callable[[str, bytes], Any]) -> tuple[Any, bool]:
    """``scan(path, data)`` through the digest-keyed LRU cache, and whether it held the result."""
    key = (kind, path, content_digest(data))
    with _contract_cache_lock:
        found = _contract_cache.get(key)
        if found is not None:
            _contract_cache.move_to_end(key)
            _contract_cache_counts["hits"] += 1
            return found, True
        _contract_cache_counts["misses"] += 1
    result = scan(path, data)
    with _contract_cache_lock:
        _contract_cache[key] = result
        _contract_cache.move_to_end(key)
        while len(_contract_cache) > CONTRACT_CACHE_LIMIT:
            _contract_cache.popitem(last=False)
            _contract_cache_counts["evictions"] += 1
    return result, False


def contract_facts(path: str, data: bytes) -> tuple[ContractFacts, bool]:
    """The facts of ``path`` holding ``data``, and whether the digest-keyed cache held them."""
    facts, hit = _digest_cached("facts", path, data, _scan_contract_facts)
    return facts, hit


def attribute_references(path: str, data: bytes) -> tuple[frozenset[tuple[str, str]], bool]:
    """(dotted import target, attribute) for each attribute ``data`` reads off an absolutely
    imported name (NF-2026-02881), and whether the digest-keyed cache held them.

    ``A.func`` after ``import pkg.A as A`` or ``from pkg import A`` gives ``("pkg.A", "func")``;
    ``pkg.A.func`` after ``import pkg.A`` gives that and ``("pkg", "A")``. Source that does not
    parse gives none: the import graph marks it opaque, and it has no import edge to follow.
    """
    found, hit = _digest_cached("attributes", path, data, _scan_attribute_references)
    return found, hit


def _scan_attribute_references(_path: str, data: bytes) -> frozenset[tuple[str, str]]:
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError):
        return frozenset()
    aliases = _import_aliases(tree)
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            dotted = _dotted_alias(node.value, aliases)
            if dotted:
                found.add((dotted, node.attr))
    return frozenset(found)


def _scan_contract_facts(path: str, data: bytes) -> ContractFacts:
    identifiers = frozenset(token.decode("ascii") for token in _IDENTIFIER.findall(data))
    if not _CONTRACT_HINT.search(data):
        return ContractFacts(identifiers)
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError):
        return ContractFacts(identifiers)
    prefixes, round_cap = _scan_prefixes(tree, path)
    return ContractFacts(identifiers, prefixes, _source_modules(tree), _patched_names(tree), round_cap)


def _read_inside(root: Path, relative: str, limit: int) -> tuple[bytes | None, str | None]:
    """The bytes of ``relative`` under ``root``, or None and why (NF-2026-02645).

    Both are resolved first: a path resolving outside the root -- a symlink or ``..`` out of
    the repository -- is never read (``outside_root``), nor more than ``limit`` bytes of a
    file (``over_limit:<limit>``), nor a file the OS refuses (``unreadable``). Each fails the
    selection closed to the full check.
    """
    try:
        base = root.resolve()
        target = (base / relative).resolve()
        if not target.is_relative_to(base):
            return None, "outside_root"
        with target.open("rb") as handle:
            data = handle.read(limit + 1)
    except (OSError, RuntimeError):
        return None, "unreadable"
    if len(data) > limit:
        return None, f"over_limit:{limit}"
    return data, None


def _join_parts(base: str, parts: Sequence[ast.expr]) -> str | None:
    """``base`` joined with the leading string constants of ``parts``, up to a glob segment
    or a non-constant part (a superset of what it names); None when it leaves the repository."""
    segments = base.split("/") if base else []
    for part in parts:
        if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
            break
        text = part.value.replace("\\", "/")
        if text.startswith("/") or _DRIVE.match(text):
            return None
        for segment in text.split("/"):
            if _GLOB_CHARS.intersection(segment):
                return "/".join(segments)
            if segment == "..":
                if not segments:
                    return None
                segments.pop()
            elif segment not in ("", "."):
                segments.append(segment)
    return "/".join(segments)


def _joined(bases: frozenset[str], parts: Sequence[ast.expr]) -> frozenset[str]:
    return frozenset(joined for base in bases if (joined := _join_parts(base, parts)) is not None)


def _ancestors(bases: frozenset[str], levels: int) -> frozenset[str]:
    found: set[str] = set()
    for base in bases:
        segments = base.split("/") if base else []
        if levels <= len(segments):
            found.add("/".join(segments[: len(segments) - levels]))
    return frozenset(found)


def _anchors(node: ast.AST, origin: str, env: Mapping[str, frozenset[str]]) -> frozenset[str]:
    """The repository paths (``""`` the root) expression ``node`` can denote (NF-2026-02645).

    A relative string constant (``"."`` or a leading glob anchor the root), ``__file__``
    (``origin``) and a name bound to
    one of those anchor a path; ``/``, ``joinpath``, ``os.path.join``, ``parent``,
    ``parents[k]``, ``dirname`` and the ``Path``/``str``/``resolve`` wrappers carry it. Any
    other expression -- a ``tmp_path`` fixture, a parameter -- anchors nothing.
    """
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        # A root-relative constant (``"."``, ``"./"``, a leading glob such as ``"**/*.py"``)
        # normalises to the repository root ``""``: a walk of it reads every path, so it is
        # kept, never dropped. Only an absolute path (None) anchors nothing.
        found = _join_parts("", [node])
        return frozenset() if found is None else frozenset({found})
    if isinstance(node, ast.Name):
        return frozenset({origin}) if node.id == "__file__" else env.get(node.id, frozenset())
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return frozenset().union(*(_anchors(item, origin, env) for item in node.elts))
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        return _ancestors(_anchors(node.value, origin, env), 1)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
        index = node.slice
        if isinstance(index, ast.Constant) and type(index.value) is int and index.value >= 0:
            return _ancestors(_anchors(node.value.value, origin, env), index.value + 1)
        return frozenset()
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _joined(_anchors(node.left, origin, env), [node.right])
    if isinstance(node, ast.Call):
        func = node.func
        name = _call_name(func)
        if isinstance(func, ast.Attribute):
            if name in _PATH_METHODS:
                return _anchors(func.value, origin, env)
            if name == "joinpath":
                return _joined(_anchors(func.value, origin, env), node.args)
            if name == "join" and _call_name(func.value) == "path" and node.args:
                return _joined(_anchors(node.args[0], origin, env), node.args[1:])
            if name == "dirname" and node.args:
                return _ancestors(_anchors(node.args[0], origin, env), 1)
        if name in _PATH_WRAPPERS and node.args:
            return _anchors(node.args[0], origin, env)
    return frozenset()


def _scan_prefixes(tree: ast.Module, origin: str) -> tuple[frozenset[str], int]:
    """The repository paths a walk or glob in ``tree`` reads (NF-2026-02645), and 0 or the
    round cap its bindings did not settle within when it walks at all.

    ``rglob``/``glob``/``iterdir``/``walk`` on an anchored receiver (:func:`_anchors`), joined
    with a literal pattern up to its first glob segment, and ``os.walk``/``listdir``/
    ``scandir`` or ``glob.glob``/``iglob`` of an anchored argument. A name is bound to the
    anchors of each assignment, ``for`` target, parameter default and argument of a call to
    a function the file defines, to a fixed point bounded by the number of bindings.
    """
    bindings: list[tuple[str, ast.expr]] = []
    parameters: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            bindings.extend((target.id, node.value) for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            if isinstance(node.target, ast.Name) and node.value is not None:
                bindings.append((node.target.id, node.value))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            if isinstance(node.target, ast.Name):
                bindings.append((node.target.id, node.iter))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            positional = [p.arg for p in [*arguments.posonlyargs, *arguments.args]]
            parameters[node.name] = positional
            bindings.extend(zip(positional[len(positional) - len(arguments.defaults) :], arguments.defaults))
            bindings.extend(
                (p.arg, default)
                for p, default in zip(arguments.kwonlyargs, arguments.kw_defaults, strict=True)
                if default is not None
            )
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in parameters:
            bindings.extend(zip(parameters[node.func.id], node.args))
            bindings.extend((keyword.arg, keyword.value) for keyword in node.keywords if keyword.arg)
    env: dict[str, frozenset[str]] = {}
    # Every growing round adds at least one anchor to some name, and a name holding more than
    # CONTRACT_MAX_NAME_ANCHORS anchors stops the loop, so an env settles within ``rounds``
    # (an upward search through ``parent`` included) or overflows that cap -- one extending its
    # own path (``p = p / "x"`` in a loop). Either unsettled end is reported, never cut short.
    rounds = len(bindings) * (CONTRACT_MAX_NAME_ANCHORS + 1) + 1
    settled = False
    for _round in range(rounds):
        grown = False
        for name, value in bindings:
            found = _anchors(value, origin, env)
            known = env.get(name, frozenset())
            if not found <= known:
                env[name] = known | found
                grown = True
        if not grown:
            settled = True
            break
        if any(len(anchors) > CONTRACT_MAX_NAME_ANCHORS for anchors in env.values()):
            break
    prefixes: set[str] = set()
    walked = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attribute = node.func.attr
        if attribute in _WALK_FUNCTIONS and _call_name(node.func.value) in _WALK_MODULES:
            walked = True
            if node.args:
                prefixes |= _anchors(node.args[0], origin, env)
        elif attribute in _WALK_METHODS:
            walked = True
            prefixes |= _joined(_anchors(node.func.value, origin, env), node.args[:1])
    return frozenset(prefixes), 0 if settled or not walked else rounds


def _dotted_alias(node: ast.expr, aliases: Mapping[str, str]) -> str | None:
    """The dotted name ``node`` spells through an import alias, or None."""
    attributes: list[str] = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name) or node.id not in aliases:
        return None
    return ".".join([aliases[node.id], *reversed(attributes)])


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    """Each name an absolute import in ``tree`` binds -> the dotted name it stands for."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                aliases[bound] = alias.name if alias.asname else bound
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            for alias in node.names:
                if alias.name != "*":
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def _source_modules(tree: ast.Module) -> frozenset[str]:
    """Dotted modules whose source ``tree`` reads: ``<imported>.__file__`` or an ``inspect``
    source call on an imported module or a name of it (NF-2026-02645)."""
    aliases = _import_aliases(tree)
    found: set[str] = set()
    for node in ast.walk(tree):
        target: ast.expr | None = None
        if isinstance(node, ast.Attribute) and node.attr == "__file__":
            target = node.value
        elif isinstance(node, ast.Call) and _call_name(node.func) in _SOURCE_READERS and node.args:
            target = node.args[0]
        dotted = None if target is None else _dotted_alias(target, aliases)
        if dotted:
            found.add(dotted)
    return frozenset(found)


def _literal_text(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _patched_names(tree: ast.Module) -> frozenset[str]:
    """Attribute names a ``setattr``/``delattr`` (any receiver) or ``patch.object`` names,
    and the last piece of a dotted ``setattr``/``delattr``/``patch`` string target."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = _call_name(node.func)
        receiver = _call_name(node.func.value) if isinstance(node.func, ast.Attribute) else None
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        first = _literal_text(node.args[0] if node.args else keywords.get("target"))
        target: str | None = None
        if name in _SETATTR_CALLS and first is not None and "." in first:
            target = first
        elif name in _SETATTR_CALLS or (name == "object" and receiver == "patch"):
            second = node.args[1] if len(node.args) > 1 else keywords.get("name", keywords.get("attribute"))
            target = _literal_text(second)
        elif name == "patch" and first is not None and "." in first:
            target = first
        if target:
            names.add(target.rsplit(".", 1)[-1])
    return frozenset(names)


@dataclass(frozen=True)
class ChangeTerms:
    """The names and string literal pieces a change touched on either side (NF-2026-02645)."""

    names: frozenset[str]
    literals: frozenset[str]


def _literal_pieces(body: str) -> set[str]:
    """The pieces of a string literal's text long and lettered enough to search for."""
    pieces: set[str] = set()
    for piece in _LITERAL_SPLIT.split(body):
        piece = piece.strip()
        if CONTRACT_MIN_LITERAL_CHARS <= len(piece) <= CONTRACT_MAX_LITERAL_CHARS and _LETTER_RUN.search(piece):
            pieces.add(piece)
    return pieces


def _string_body(token: str) -> str:
    """The text between the quotes of a STRING token, its prefix dropped."""
    start = next((index for index, char in enumerate(token) if char in "'\""), len(token))
    quote = token[start : start + 3] if token[start : start + 3] in ('"""', "'''") else token[start : start + 1]
    return token[start + len(quote) : len(token) - len(quote)] if quote else ""


def _quoted_bodies(line: str) -> list[str]:
    """The bodies of the quoted strings on ``line``, in one linear pass (NF-2026-02645).

    What matching ``"[^"\\\\]*(?:\\\\.[^"\\\\]*)*"`` (or its single-quoted twin) at each quote, left
    to right, finds -- without a backtracking regex, whose nested quantifiers made a long
    unterminated quote cost exponential or quadratic time. A quote left unterminated leaves
    every later quote of its kind on the line unterminated too (each sat escaped inside the
    first one's scan), so each kind is scanned to the line's end at most once.
    """
    bodies: list[str] = []
    dead: set[str] = set()
    index, size = 0, len(line)
    while index < size:
        quote = line[index]
        if quote not in "\"'" or quote in dead:
            index += 1
            continue
        cursor = index + 1
        while cursor < size and line[cursor] != quote:
            cursor += 2 if line[cursor] == "\\" else 1
        if cursor >= size:
            dead.add(quote)
            index += 1
            continue
        bodies.append(line[index + 1 : cursor])
        index = cursor + 1
    return bodies


def _text_literals(source: bytes, lines: Sequence[int]) -> set[str]:
    """The quoted strings on ``lines`` of any text file, as literal pieces."""
    text = source.decode("utf-8", "replace").splitlines()
    found: set[str] = set()
    for line in lines:
        if 1 <= line <= len(text):
            for body in _quoted_bodies(text[line - 1]):
                found |= _literal_pieces(body)
    return found


def _statement_names(body: Sequence[ast.AST], touched: Callable[[int, int], bool], names: set[str], local: bool) -> None:
    """Add the names of each def/class spanning a touched line, and outside functions of
    each assignment on one, walking nested statement bodies."""
    for statement in body:
        decorators = getattr(statement, "decorator_list", ())
        first = min([getattr(statement, "lineno", 0), *(decorator.lineno for decorator in decorators)])
        if not touched(first, getattr(statement, "end_lineno", None) or first):
            continue
        function = isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(statement.name)
        elif not local and isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            names.update(part.id for target in targets for part in ast.walk(target) if isinstance(part, ast.Name))
        for attribute in ("body", "orelse", "finalbody", "handlers"):
            nested = getattr(statement, attribute, None)
            if isinstance(nested, list):
                _statement_names(nested, touched, names, local or function)


def _python_terms(source: bytes, lines: Sequence[int]) -> tuple[set[str], set[str]] | None:
    """(names, literal pieces) the changed code ``lines`` of Python ``source`` touch; None
    when it does not parse. Comment and blank lines touch nothing; docstrings are no literal."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    wanted = sorted(set(lines) - _inert_lines(source))

    def touched(first: int, last: int) -> bool:
        index = bisect.bisect_left(wanted, first)
        return index < len(wanted) and wanted[index] <= last

    names: set[str] = set()
    _statement_names(tree.body, touched, names, False)
    docstrings = [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and _literal_text(node.value) is not None
    ]
    literals: set[str] = set()
    try:
        tokens = list(tokenize.tokenize(io.BytesIO(source).readline))
    except (tokenize.TokenError, SyntaxError):
        return names, _text_literals(source, wanted)
    for token in tokens:
        if token.type == tokenize.STRING:
            body = _string_body(token.string)
        elif _FSTRING_MIDDLE is not None and token.type == _FSTRING_MIDDLE:
            body = token.string
        else:
            continue
        first, last = token.start[0], token.end[0]
        if touched(first, last) and not any(start <= first and last <= end for start, end in docstrings):
            literals |= _literal_pieces(body)
    return names, literals


def change_terms(change: ChangedFile, old: bytes | None, new: bytes | None) -> ChangeTerms:
    """The names and literal pieces ``change`` touched on either side (NF-2026-02645).

    A Python side gives the name of each ``def``/``class`` spanning a changed code line and,
    outside function bodies, of each assignment on one, plus the string literals on those
    lines but docstrings; any other text side, or Python that does not parse, gives its
    quoted strings. An added or deleted file without hunks counts whole; binary gives none.
    """
    if change.binary:
        return ChangeTerms(frozenset(), frozenset())
    names: set[str] = set()
    literals: set[str] = set()
    whole = change.status in ("added", "deleted")
    for source, ranges in ((old, change.old_ranges), (new, change.new_ranges)):
        if source is None:
            continue
        if whole and not ranges:
            lines = list(range(1, source.count(b"\n") + 2))
        else:
            lines = sorted({line for start, count in ranges for line in range(start, start + count)})
        if not lines:
            continue
        found = _python_terms(source, lines) if change.path.endswith(".py") else None
        if found is None:
            literals |= _text_literals(source, lines)
        else:
            names |= found[0]
            literals |= found[1]
    return ChangeTerms(frozenset(names), frozenset(literals))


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
    # NF-2026-03192: the row's only incompleteness is a skip (``SKIPPED_KEY``).
    skipped: bool = False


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
    ``added_function:<path>::<name>`` (NF-2026-02576). ``contract_neighbours`` holds the
    test files only the contract rules selected, with their reasons, and
    ``contract_stats`` what those rules scanned, reused, bounded and added (NF-2026-02645).
    """

    full_suite_required: bool
    full_suite_reasons: tuple[str, ...]
    selected: dict[str, tuple[str, ...]]
    changed_paths: tuple[str, ...]
    notes: tuple[str, ...] = ()
    contract_neighbours: dict[str, tuple[str, ...]] = field(default_factory=dict)
    contract_stats: dict[str, int] = field(default_factory=dict)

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
            "contract_neighbour_count": len(self.contract_neighbours),
            "contract_neighbours": [
                {"test": test, "reasons": list(reasons)}
                for test, reasons in sorted(self.contract_neighbours.items())
            ],
            "contract_stats": dict(sorted(self.contract_stats.items())),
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
    def __init__(
        self, root: Path, base: str, head: str | None, payload: Mapping[str, Any], platform: str | None = None
    ):
        self.root, self.base, self.head = root, base, head
        # NF-2026-03192: a skip is a complete record only for the platform that recorded it.
        self.platform = current_platform() if platform is None else platform
        recorded_platform = payload.get(PLATFORM_KEY)
        self.recorded_platform = recorded_platform if isinstance(recorded_platform, str) and recorded_platform else None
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
                skipped=row.get(SKIPPED_KEY) is True,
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
        # NF-2026-02645: why a changed file's new side was unreadable, named in the refusal.
        self.contract_unreadable: dict[str, str] = {}
        # NF-2026-02691: per conftest of this selection, its function-local imports and the
        # top-level names of it the map's rows executed; bounded by the conftests present.
        self._conftest_imports: dict[str, tuple[dict[str, LocalImport], str | None]] = {}
        self._conftest_recorded: dict[str, frozenset[str]] = {}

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

    def run(
        self, changes: Sequence[ChangedFile], changed_paths: tuple[str, ...], moved: Sequence[str] = ()
    ) -> Selection:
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
        # NF-2026-02707: a path the caller found moved relative to the map, absent from the
        # diff, is judged by no blob here: every row referencing it runs its file whole.
        forced = frozenset(moved)
        for nodeid, test in self.tests.items():
            references = {test.file} | test.code_files | test.reads | test.children
            for path in sorted(references & stale):
                if path not in test.digests:
                    self._pick(test.file if path == test.file else nodeid, f"stale:{path}")
            # NF-2026-02560: a path the row recorded itself is stale for that row alone.
            for path in sorted(references & own_paths & set(test.digests)):
                if now(path) != test.digests[path]:
                    self._pick(test.file if path == test.file else nodeid, f"stale:{path}")
            for path in sorted(references & forced):
                self._pick(test.file, f"moved:{path}")
            # NF-2026-03192: a skip recorded on this platform is a complete record; one recorded
            # elsewhere, or by a map without a platform, is as unknown as any other incomplete row.
            if test.incomplete and not (test.skipped and self.recorded_platform == self.platform):
                self._pick(nodeid, "incomplete_record")
        # NF-2026-02707: a moved path reaches its import-time importers like a stale one;
        # no row names a module only import executes, so skipping it would fail open.
        for path in sorted(stale | forced):
            modules = set(self.import_reads.get(path, ()))
            if path in self.import_code_files:
                modules.add(path)
            if modules:
                self._pick_importers(graph, modules, f"{'stale' if path in stale else 'moved'}:{path}")
        # NF-2026-02645: last, so a test file the rules above selected whole is no addition.
        added, stats, refusal = self._apply_contracts(changes, base_blobs, graph)
        if refusal is not None:
            return Selection(True, (refusal,), {}, changed_paths, contract_stats=stats)
        selected = self._collapsed()
        contract = {test: reasons for test, reasons in added.items() if test in selected}
        stats["contract_selected"] = len(contract)
        notes = tuple(sorted(self.notes))
        return Selection(False, (), selected, changed_paths, notes, contract, stats)

    def _pick_importers(
        self,
        graph: ImportGraph,
        modules: Iterable[str],
        reason: str,
        drifted: str | None = None,
        touched: _Touched | None = None,
    ) -> None:
        modules = set(modules)
        importers = graph.importers(modules)
        for nodeid, test in self.tests.items():
            if self._own_judged(test, drifted):
                continue
            if test.file in importers or not importers.isdisjoint(test.code_files):
                self._pick(nodeid, reason)
        # A conftest runs before every test under its directory: if importing it can
        # break, so can every one of them, whatever they executed. Without located hunks
        # (a stale file) every static edge still counts, as before NF-2026-02691.
        if touched is None:
            for conftest in sorted(importers):
                if conftest.rsplit("/", 1)[-1] == _CONFTEST:
                    self._pick_tests_under(conftest, f"conftest:{conftest}:{reason}")
            return
        self._pick_conftests(graph, modules, reason, importers, touched)

    def _pick_conftests(
        self, graph: ImportGraph, modules: set[str], reason: str, importers: set[str], touched: _Touched
    ) -> None:
        """Fan a located change of ``modules`` out through each conftest it can break (NF-2026-02691).

        ``importers`` is every file reaching ``modules`` over any static edge, a superset of
        the candidates. A module-level change (``touched.module_level``) fans a conftest out
        when importing it imports a changed module (:meth:`ImportGraph.import_time_importers`),
        also through a function-local import no row vouches for (a hook, a helper only they
        call, a wider-scope generator fixture): those are import-time edges here. It also fans
        out when the conftest imports a changed module directly inside a function and the
        hunks touched a top-level name the conftest reaches through that import, or the
        module's import-time code (``touched.names`` None). A change deeper behind a
        function-local import does not: the rows of the tests that ran the importing function
        hold the conftest's code, so the per-test rule selects them. A body edit fans out only
        when such an unvouched-for function reaches the edited name (``references:<path>``):
        what a recorded one runs is in the rows already. A dynamic, opaque, unparsable or
        star-importing conftest, or a use of the binding that names no attribute, keeps the
        fan-out of a module-level change, with a note.
        """
        reached = graph.import_time_importers(modules) if touched.module_level else set()
        for conftest in sorted(importers):
            if conftest.rsplit("/", 1)[-1] != _CONFTEST:
                continue
            fan, note = (True, None) if conftest in reached else self._conftest_fans(
                graph, conftest, modules, reached, touched
            )
            if note is not None:
                self.notes.add(f"conftest_fanout_kept:{conftest}:{note}")
            if fan:
                self._pick_tests_under(conftest, f"conftest:{conftest}:{reason}")

    def _conftest_fans(
        self, graph: ImportGraph, conftest: str, modules: set[str], reached: set[str], touched: _Touched
    ) -> tuple[bool, str | None]:
        """(whether a conftest the import-time edges do not reach still fans out, why if it
        fails closed). See :meth:`_pick_conftests`."""
        if conftest in graph.dynamic:
            return (True, "dynamic_import") if touched.module_level else (False, None)
        if conftest not in self._conftest_imports:
            source = self.new_sources.get(conftest)
            exists = self.new_sources.__contains__
            analysis: tuple[dict[str, LocalImport], str | None] = ({}, "unreadable")
            if source is not None:
                analysis = conftest_local_imports(source, conftest, exists)
            self._conftest_imports[conftest] = analysis
        local, refusal = self._conftest_imports[conftest]
        if refusal is not None:
            return (True, refusal) if touched.module_level else (False, None)
        recorded = self._recorded_tops(conftest)
        for file in sorted(graph.local_imports(conftest)):
            found = local.get(file)
            if found is None:  # an edge the analysis cannot explain
                if touched.module_level:
                    return True, f"unresolved_import:{file}"
                continue
            # Owners no row vouches for: never executed in a test window, or a wider-scope
            # generator fixture whose teardown runs outside every window.
            uncovered = sorted(o for o in found.owners if o not in recorded or o in found.eager_owners)
            if touched.module_level:
                if uncovered:
                    if file in reached:  # an import-time edge, in effect
                        where = "wide_generator_fixture" if uncovered[0] in found.eager_owners else uncovered[0]
                        return True, f"unrecorded_import:{file}:{where}"
                    continue
                references = found.references()
                if references is None:
                    # The binding escapes (returned, passed on): what reads it is unknown.
                    return True, f"unresolvable_reference:{file}"
                if file in modules and (touched.names is None or not touched.names.isdisjoint(references)):
                    return True, None
                continue
            # A body edit: what a covered owner runs is in the rows (``executes:``); only an
            # uncovered owner can run the edited function unseen.
            if file not in modules:
                continue
            for owner in uncovered:
                names = found.owners[owner]
                if names is None:
                    return True, f"unresolvable_reference:{file}"
                if touched.names is not None and not touched.names.isdisjoint(names):
                    return True, None
        return False, None

    def _recorded_tops(self, conftest: str) -> frozenset[str]:
        """The top-level names of ``conftest`` whose code some recorded test row executed."""
        if conftest not in self._conftest_recorded:
            prefix = f"{conftest}::"
            self._conftest_recorded[conftest] = frozenset(
                item[len(prefix) :].split(".", 1)[0]
                for test in self.tests.values()
                if conftest in test.code_files
                for item in test.code
                if item.startswith(prefix)
            )
        return self._conftest_recorded[conftest]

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
            # The data changes what the reading modules do at import: their import-time code.
            reason = f"{prefix}import_reads:{path}"
            self._pick_importers(graph, self.import_reads[path], reason, touched=_Touched(None, True))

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
        # NF-2026-02691: the top-level names the hunks touched, for a conftest importing the
        # module inside a function; None when they touched its import-time code.
        touched_names: frozenset[str] | None = frozenset(
            {qualname.split(".", 1)[0] for qualname in result.functions} | names
        )
        if import_time or (module_level and result.bindings is None):
            touched_names = None
        elif module_level and result.bindings is not None:
            touched_names = touched_names | result.bindings.names
        if (module_level or import_time) and not narrowed:
            self._pick_importers(graph, [path], f"{prefix}imports:{path}", drifted, _Touched(touched_names, True))
        elif not module_level and not import_time and result.functions:
            # A body edit of a name a conftest reaches through a function-local import: the
            # conftest may call it outside every recorded test window (a hook, a teardown).
            self._pick_conftests(
                graph, {path}, f"{prefix}references:{path}", graph.importers([path]), _Touched(touched_names, False)
            )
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

        A child that could not be narrowed (``*``) can run anything, so any change at all
        re-runs the test. One whose closure imports a target this selector cannot name
        (opaque) can import any Python file or load any data file of a package, so a change it
        can load re-runs the test: a Python file that is not a test module, or a non-Python
        file under a package directory (``child_can_load``, NF-2026-03192).
        Drift since recording passes ``prefix="drift:"`` with the drifted paths.
        """
        package_directories = {"src", *(p.rsplit("/", 1)[0] for p in self.new_sources if p.endswith("/__init__.py"))}
        package_prefixes = tuple(f"{directory}/" for directory in sorted(package_directories))
        loadable = {path for path in changed if child_can_load(path, package_prefixes)}
        closures: dict[frozenset[str], set[str]] = {}
        for nodeid, test in self.tests.items():
            if not test.children:
                continue
            if test.children not in closures:
                closures[test.children] = graph.closure(test.children - {WHOLE_REPOSITORY})
            closure = closures[test.children]
            if WHOLE_REPOSITORY in test.children:
                hits = changed
            elif not closure.isdisjoint(graph.opaque):
                hits = loadable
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

    def _contract_new_content(self, changes: Sequence[ChangedFile]) -> dict[str, bytes | None]:
        """The new side of each changed text file the Python sources lack (NF-2026-02645).

        Read from ``--head`` in one cat-file, else from the working tree through
        :func:`_read_inside` (inside the root, at most ``CONTRACT_MAX_READ_BYTES``); None when
        unreadable, its cause kept in ``contract_unreadable`` for the refusal.
        """
        wanted = sorted(
            change.path
            for change in changes
            if change.status != "deleted" and not change.binary and change.path not in self.new_sources
        )
        if not wanted:
            return {}
        if self.head is not None:
            return read_blobs(self.root, self.head, wanted)
        found: dict[str, bytes | None] = {}
        for path in wanted:
            found[path], cause = _read_inside(self.root, path, CONTRACT_MAX_READ_BYTES)
            if cause is not None:
                self.contract_unreadable[path] = cause
        return found

    def _apply_contracts(
        self, changes: Sequence[ChangedFile], base_blobs: Mapping[str, bytes | None], graph: ImportGraph
    ) -> tuple[dict[str, tuple[str, ...]], dict[str, int], str | None]:
        """Select the test files a change's contract ties to it, whole (NF-2026-02645).

        A file under ``tests/`` ties a test to the change -- itself when it is a test module,
        else every test module importing it, through a conftest every test under it -- when
        it walks a directory holding a changed path (``rule_scan:<dir>``), reads the source of
        a changed module (``reads_source:<path>``), names a changed path or file name
        (``names_path:<path>``), a changed name (``names_symbol:<path>::<name>``) or string
        literal (``names_literal:<path>:<literal>``), or monkeypatches a changed name of a
        module it imports or names (``monkeypatches:<path>::<name>``), within the
        ``CONTRACT_*`` bounds. A test file another rule selected whole is no addition.
        A walk whose bindings did not settle reads an unknown subset of the repository, so it
        ties its file's test targets to any change (``contract_scan_unsettled:<path>:<rounds>``,
        NF-2026-02690). Returns (the test files added with their reasons, the counts, a
        refusal or None): an unreadable changed file (``contract_unreadable:<path>[:<cause>]``),
        a changed file without a base blob (``contract_base_unreadable:<path>``), an unsettled
        walk a conftest fans out past ``CONTRACT_MAX_TERM_TEST_FILES``
        (``contract_scan_unsettled:<path>:<rounds>``) or too many terms refuse (fail closed to
        the full check). A changed file never matches its own terms.
        """
        sources = self.new_sources
        files = sorted(path for path in sources if path.startswith(_CONTRACT_ROOT))
        with ThreadPoolExecutor(max_workers=_io_workers(len(files))) as pool:
            scanned = list(pool.map(lambda path: contract_facts(path, sources[path]), files))
        facts = {path: found for path, (found, _hit) in zip(files, scanned, strict=True)}
        cached = sum(1 for _found, hit in scanned if hit)
        stats = {
            "contract_files_scanned": len(files),
            "contract_cache_hits": cached,
            "contract_cache_misses": len(files) - cached,
            "contract_terms": 0,
            "contract_names_too_short": 0,
            "contract_terms_too_common": 0,
            "contract_selected": 0,
        }
        # A walk whose receiver bindings never settled within the round cap reads an unknown
        # subset of the repository: it is held as a walk of the root (NF-2026-02690), never
        # as a refusal of every other selection.
        unsettled = {path: facts[path].scan_round_cap for path in files if facts[path].scan_round_cap}
        tests = [path for path in files if is_test_module(path)]
        reach: dict[str, tuple[frozenset[str], bool]] = {}

        def targets(path: str) -> tuple[frozenset[str], bool]:
            """The test modules a hit in ``path`` ties, and whether a conftest fanned it out."""
            if path not in reach:
                found: set[str] = set()
                fanned = False
                for importer in graph.importers([path]):
                    if is_test_module(importer):
                        found.add(importer)
                    elif importer.rsplit("/", 1)[-1] == _CONFTEST:
                        fanned = True
                        found.update(test for test in tests if test.startswith(importer[: -len(_CONFTEST)]))
                reach[path] = (frozenset(found), fanned)
            return reach[path]

        staged: dict[str, set[str]] = {}

        def stage(
            kind: str,
            label: str,
            hits: Iterable[str],
            reason: str,
            capped: bool,
            exclude: frozenset[str] = frozenset(),
        ) -> None:
            # ``exclude``: test files a complete recorded node-level read already attributes, which
            # the file-level rule must not widen (NF-2026-01154). Dropped before any count.
            reached: list[tuple[str, frozenset[str], bool]] = []
            for hit in sorted(hits):
                found, fanned = targets(hit)
                reached.append((hit, found - exclude, fanned))
            total = {test for _hit, found, _fanned in reached for test in found}
            if not total:
                return
            # A term that ties more test files than the cap names no one contract; a conftest
            # fan-out is bounded by the same cap whatever the rule.
            if (capped or any(fanned for *_rest, fanned in reached)) and len(total) > CONTRACT_MAX_TERM_TEST_FILES:
                stats["contract_terms_too_common"] += 1
                self.notes.add(f"contract_too_common:{kind}:{label[:80]}:{len(total)}")
                return
            for hit, found, _fanned in reached:
                for test in found:
                    staged.setdefault(test, set()).add(reason if test == hit else f"{reason}:via:{hit}")

        changed = sorted({change.path for change in changes})
        changed_set = frozenset(changed)
        # A changed test file is never its own contract: the edge rules select it whole, once
        # (``changed_test``/``new_test``); matching it against its own terms only inflated the
        # counts a cap compares, so it is left out of every match below. A changed ``tests/``
        # helper still passes a rule it holds to its importers.
        unchanged = [path for path in files if not (path in changed_set and is_test_module(path))]
        for path in unchanged:
            for prefix in sorted(facts[path].scan_prefixes):
                if any(not prefix or item == prefix or item.startswith(f"{prefix}/") for item in changed):
                    stage("rule", prefix or ".", [path], f"rule_scan:{prefix or '.'}", False)
        for path in unchanged:
            if path not in unsettled or not changed:
                continue
            # Scan prefix "" ties the file to any change; a conftest fan-out past the cap
            # names no bounded selection, so only then does the unsettled walk refuse.
            reason = f"contract_scan_unsettled:{path}:{unsettled[path]}"
            found, fanned = targets(path)
            if fanned and len(found) > CONTRACT_MAX_TERM_TEST_FILES:
                return {}, stats, reason
            stage("unsettled", path, [path], reason, False)
        exists = sources.__contains__
        for path in unchanged:
            for dotted in sorted(facts[path].source_modules):
                resolved = resolve_module(dotted, exists, origin=path)
                if resolved and resolved[-1] in changed_set:
                    stage("source", resolved[-1], [path], f"reads_source:{resolved[-1]}", False)
        self.contract_unreadable = {}
        new_content = self._contract_new_content(changes)
        searched: list[tuple[str, str, str, bool]] = []  # (kind, needle, reason, capped)
        symbols: list[tuple[str, str]] = []
        segmented: list[tuple[str, str, re.Pattern[bytes]]] = []  # (path, basename, segment regex)
        patches: list[tuple[str, frozenset[str]]] = []
        attributed: list[tuple[str, frozenset[str]]] = []  # (changed .py path, its changed names)
        covered: dict[str, frozenset[str]] = {}  # names_path reason -> test files a node-level read covers
        for change in changes:
            path = change.path
            old = None if change.status == "added" else base_blobs.get(path)
            new = None if change.status == "deleted" else sources.get(path, new_content.get(path))
            if new is None and change.status != "deleted" and not change.binary:
                cause = self.contract_unreadable.get(path)
                return {}, stats, f"contract_unreadable:{path}" + (f":{cause}" if cause else "")
            if old is None and change.status != "added" and not change.binary:
                # No base side to diff (git holds no blob of it at --base): the names and
                # literals it removed are unknown, so no term set is complete (fail closed).
                return {}, stats, f"contract_base_unreadable:{path}"
            terms = change_terms(change, old, new)
            basename = path.rsplit("/", 1)[-1]
            # A complete recorded row that read this file as text already attributes it at node
            # level (``reads:``); its file is not widened to the whole file by the names rule.
            covered[f"names_path:{path}"] = frozenset(
                row.file for row in self.tests.values() if path in row.reads and not row.incomplete
            )
            searched.append(("path", path, f"names_path:{path}", False))
            if basename != path and len(basename) >= CONTRACT_MIN_LITERAL_CHARS:
                searched.append(("path", basename, f"names_path:{path}", True))
            # NF-2026-02839: a file opened as ROOT / 'data' / 'x.json' names its path whatever the
            # basename's length; the bare-basename rule keeps its minimum. NF-2026-02881: a Python
            # source read as SRC / 'aiworkhub' / 'x.py' (its text or AST) names it the same way.
            segments = path_segment_pattern(path)
            if segments is not None:
                segmented.append((path, basename, re.compile(segments.encode("utf-8", "surrogateescape"))))
            searched.extend(
                ("literal", literal, f"names_literal:{path}:{literal[:80]}", True)
                for literal in sorted(terms.literals - {path, basename})
            )
            names = sorted(name for name in terms.names if not (name.startswith("__") and name.endswith("__")))
            long_names = [name for name in names if len(name.lstrip("_")) >= CONTRACT_MIN_NAME_CHARS]
            stats["contract_names_too_short"] += len(names) - len(long_names)
            symbols.extend((path, name) for name in long_names)
            patched = frozenset(name for name in names if len(name.lstrip("_")) >= CONTRACT_MIN_PATCHED_NAME_CHARS)
            if patched and path.endswith(".py"):
                patches.append((path, patched))
            if names and path.endswith(".py"):
                attributed.append((path, frozenset(names)))
        stats["contract_terms"] = len(searched) + len(symbols) + len(segmented)
        if len(searched) > CONTRACT_MAX_TERMS:
            return {}, stats, f"contract_terms_over_limit:{len(searched)}:{CONTRACT_MAX_TERMS}"
        for kind, needle, reason, capped in searched:
            raw = needle.encode("utf-8", "surrogateescape")
            stage(kind, needle, (p for p in unchanged if raw in sources[p]), reason, capped, covered.get(reason, frozenset()))
        for path, name, pattern in segmented:
            # The basename substring is the cheap filter; the regex confirms the segments.
            raw = name.encode("utf-8", "surrogateescape")
            hits = (p for p in unchanged if raw in sources[p] and pattern.search(sources[p]))
            stage("path", path, hits, f"names_path:{path}", False, covered.get(f"names_path:{path}", frozenset()))
        for path, name in symbols:
            hits = (p for p in unchanged if name in facts[p].identifiers)
            stage("name", name, hits, f"names_symbol:{path}::{name}", True)
        for path, patched in patches:
            # Only a file importing the module itself, or naming it, patches its name: a
            # patched ``run`` of another module is no contract of this one. Capped like a mention.
            importers = graph.direct_importers(path)
            stem = path.rsplit("/", 1)[-1][: -len(".py")]
            raw = path.encode("utf-8", "surrogateescape")
            for name in sorted(patched):
                hits = (
                    p
                    for p in unchanged
                    if name in facts[p].patched
                    and (p in importers or stem in facts[p].identifiers or raw in sources[p])
                )
                stage("patch", name, hits, f"monkeypatches:{path}::{name}", True)
        self._stage_attribute_calls(attributed, unchanged, facts, graph, stage, stats)
        whole = {test for test in self.picked if "::" not in test}
        added = {test: tuple(sorted(reasons)) for test, reasons in sorted(staged.items()) if test not in whole}
        for test, reasons in added.items():
            self.picked.setdefault(test, set()).update(reasons)
        return added, stats, None

    def _stage_attribute_calls(
        self,
        attributed: Sequence[tuple[str, frozenset[str]]],
        unchanged: Sequence[str],
        facts: Mapping[str, ContractFacts],
        graph: ImportGraph,
        stage: Callable[..., None],
        stats: dict[str, int],
    ) -> None:
        """Stage each ``tests/`` file reading a changed name off the imported module (NF-2026-02881).

        A test calling ``context_graph.search(...)`` after ``search`` changed its returned keys
        has no recorded row when its map row predates the call, and ``search`` names too many
        files for ``names_symbol``. Only the direct importers of a changed module under
        ``tests/`` are parsed (bounded by the import graph, cached by digest,
        :func:`attribute_references`): a read of ``A.<name>`` whose ``A`` resolves to the changed
        file ties that file, uncapped, since the qualified read names that one definition. Left
        out: a name the file also monkeypatches (its reads see the fake; the monkeypatch rule
        judges it) and a file a complete row of which executed the changed name (``executes:``
        attributes it at node level, which this rule must not widen). ``stats`` counts the
        importer files parsed (``contract_attribute_files``).
        """
        sources = self.new_sources
        exists = sources.__contains__
        # Only a test module itself: a conftest's fan-out is _pick_conftests' to judge, and a
        # file an edge rule already picked (whole or by node) is never widened by this rule.
        held = {test.split("::", 1)[0] for test in self.picked}
        candidates = frozenset(path for path in unchanged if is_test_module(path) and path not in held)
        changed_paths = {path for path, _names in attributed}
        ran: dict[str, set[str]] = {}
        for row in self.tests.values():
            if not row.incomplete and not row.code_files.isdisjoint(changed_paths):
                ran.setdefault(row.file, set()).update(
                    item for item in row.code if item.split("::", 1)[0] in changed_paths
                )
        parsed: set[str] = set()
        resolved: dict[tuple[str, str], tuple[str, ...]] = {}
        for path, names in attributed:
            for importer in sorted(graph.direct_importers(path) & candidates):
                parsed.add(importer)
                references, _hit = attribute_references(importer, sources[importer])
                executed = ran.get(importer, set())
                for dotted, name in sorted(references):
                    if name not in names or name in facts[importer].patched:
                        continue
                    if (dotted, importer) not in resolved:
                        resolved[(dotted, importer)] = resolve_module(dotted, exists, origin=importer)
                    chain = resolved[(dotted, importer)]
                    if not chain or chain[-1] != path:
                        continue
                    target = f"{path}::{name}"
                    if target in executed or any(item.startswith(f"{target}.") for item in executed):
                        continue
                    stage("attribute", target, [importer], f"calls_attribute:{target}", False)
        stats["contract_attribute_files"] = len(parsed)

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
    moved: Sequence[str] = (),
    platform: str | None = None,
) -> Selection:
    """Apply the selection rules to the diff ``base..head`` (or ``base..working tree``).

    NF-2026-02707: ``moved`` names recorded paths whose content moved relative to the map
    but are absent from that diff (the caller measured them); each joins the change set:
    every test whose row references one runs whole. A global invalidator among them is a
    full-suite answer, as in the diff. They are no ``changed_paths`` of the selection.
    """
    root = Path(root)
    _git(root, ["rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"])
    changes = collect_changes(root, base, head, paths)
    changed_paths = tuple(sorted({change.path for change in changes}))
    forced = tuple(sorted({str(path) for path in moved} - set(changed_paths)))
    reasons = [
        f"global_invalidator:{path}" for path in (*changed_paths, *forced) if is_global_invalidator(path)
    ]
    payload, problem = load_map(map_path or map_directory(root) / MAP_FILE_NAME)
    if problem is not None:
        reasons.append(problem)
    if reasons or payload is None:
        return Selection(True, tuple(reasons), {}, changed_paths)
    try:
        selector = _Selector(root, base, head, payload, platform)
    except (KeyError, IndexError, TypeError, AttributeError):
        return Selection(True, ("map_schema_mismatch",), {}, changed_paths)
    return selector.run(changes, changed_paths, forced)


def _explain_main(map_path: Path, as_json: bool, children: bool = False) -> int:
    """``--explain-incomplete``: the map's incomplete records counted per reason (NF-2026-02542).

    ``children`` counts the ``*`` children per reason instead (``--explain-children``).
    """
    payload, problem = load_map(map_path)
    explained: dict[str, Any] | None = None
    if payload is not None:
        try:
            explained = explain_children(payload) if children else explain_incomplete(payload)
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
    if children:
        print(f"whole repository {explained['whole_repository']} of {explained['tests']} recorded test(s)")
    else:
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
    parser.add_argument(
        "--explain-children",
        action="store_true",
        help="print how many recorded tests have a whole-repository child per reason instead of selecting",
    )
    args = parser.parse_args(argv)
    explaining = args.explain_incomplete or args.explain_children
    if args.base is None and not explaining:
        parser.error("--base is required")
    try:
        if explaining and args.map:
            return _explain_main(Path(args.map), args.json, args.explain_children)
        if args.root is not None:
            root = Path(args.root)
        else:
            toplevel = _git(Path.cwd(), ["rev-parse", "--show-toplevel"])
            root = Path(toplevel.decode("utf-8", "surrogateescape").strip())
        if explaining:
            return _explain_main(map_directory(root) / MAP_FILE_NAME, args.json, args.explain_children)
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
