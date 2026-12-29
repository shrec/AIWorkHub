"""NF-2026-02936: seed files validation tests open through joined path segments.

The sparse seed closure already follows whole path literals, but a test that
builds a path from segments -- ``path.join(root, "media", "app.css")`` in a
``node --test`` file, ``REPO_ROOT / "exchange_server" / "x.py"`` in a local
test helper a pytest module imports -- names no whole path, so the file was
absent from the worker tree and a correct candidate went red with ENOENT.

A missed read must widen the tree, never end in ENOENT, so for each declared
validation test this module seeds:

(a) every tracked non-code file under the package root (nearest ancestor
    holding ``package.json``) of a JS validation test, and
(b) every tracked file whose repo-relative path is spelled by the string
    literal segments of one path-building call -- ``path.join``/
    ``path.resolve`` (JS), ``/`` chains, ``Path(...)``, ``os.path.join``,
    ``joinpath`` and ``spec_from_file_location`` (Python) -- in the test or
    in its local test-helper imports (one level: same-directory modules for
    Python, relative ``require`` for JS).  JS path-shaped string literals
    (``read("test/package-vsix.js")``) are candidates too.

Segments are resolved against every ancestor directory of the scanning file
up to the repository root.  Only tracked regular files beneath the repository
are seeded: a climb past the root, an absolute or unrepresentable segment, a
dot-prefixed component and a symlink are skipped before git is asked.  Only
the declared tests and their direct helpers are read -- never a repository-
wide content scan -- and the candidate count is bounded by ``MAX_SEED_FILES``.
"""

from __future__ import annotations

import ast
import hashlib
import re
import threading
from collections import OrderedDict
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any

JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx"})
CODE_SUFFIXES = JS_SUFFIXES | frozenset({".py", ".pyi"})
# A single test file larger than this is not parsed; the bound keeps one
# launch's parse cost proportional to the declared tests, not to their size.
MAX_SCANNED_SOURCE_BYTES = 4 * 1024 * 1024
# git argv stays far below the Windows 32 KiB command-line limit.
TRACKED_QUERY_CHUNK = 128
_PY_PATH_CONSTRUCTORS = frozenset(
    {"Path", "PurePath", "PurePosixPath", "PureWindowsPath", "joinpath"}
)
_PY_JOIN_OWNERS = frozenset({"path", "posixpath", "ntpath"})
_JS_PATH_METHODS = frozenset({"join", "resolve"})
_JS_PATHLIKE = re.compile(r"^[A-Za-z0-9_@.\-][A-Za-z0-9_@.\-/]*$")
_JS_REGEX_PRECEDING_PUNCT = frozenset("(,=:[!&|?{};+-*%<>~^")
_JS_REGEX_PRECEDING_WORDS = frozenset(
    {
        "return", "typeof", "case", "do", "else", "in", "of", "new", "delete",
        "void", "throw", "instanceof", "yield", "await",
    }
)
_DRIVE = re.compile(r"^[A-Za-z]:")

# NF-2026-03376: what a source text spells (its segment runs and the names its
# local helpers come from) is a pure function of that text, so it is kept by
# the sha256 of the text -- one key space per flavour.  Only the small derived
# tuples are retained, never a parse tree or the text itself.  Existence,
# containment and tracked-file checks stay outside the cache.  The LRU is
# process-local, lock-guarded and bounded; a changed file hashes differently
# and therefore always misses.
_SEGMENT_CACHE_MAX_ENTRIES = 1024
_SEGMENT_CACHE: OrderedDict[tuple[str, str], tuple[Any, ...]] = OrderedDict()
_SEGMENT_CACHE_LOCK = threading.Lock()
_UNPARSEABLE: tuple[Any, ...] = ()  # a Python text that does not parse


def clear_path_segment_cache() -> None:
    """Drop the process-local segment-fact LRU (tests and diagnostics)."""

    with _SEGMENT_CACHE_LOCK:
        _SEGMENT_CACHE.clear()


def _literal_tail(nodes: list[ast.expr]) -> tuple[str, ...]:
    """The trailing run of ``str`` constants: the segments after the anchor."""
    tail: list[str] = []
    for node in reversed(nodes):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            tail.append(node.value)
            continue
        break
    return tuple(reversed(tail))


def python_segment_runs(tree: ast.AST) -> list[tuple[str, ...]]:
    """Literal segment runs of every path-building expression in ``tree``."""
    runs: list[tuple[str, ...]] = []
    nested = {
        id(node.left)
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.left, ast.BinOp)
        and isinstance(node.left.op, ast.Div)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if id(node) in nested:
                continue
            operands: list[ast.expr] = []
            current: ast.expr = node
            while isinstance(current, ast.BinOp) and isinstance(current.op, ast.Div):
                operands.append(current.right)
                current = current.left
            operands.append(current)
            operands.reverse()
            head = operands[0]
            if isinstance(head, ast.Call) and (
                getattr(head.func, "id", None) or getattr(head.func, "attr", None)
            ) in _PY_PATH_CONSTRUCTORS:
                operands[:1] = head.args  # Path("a") / "b" spells one run: a, b
            runs.append(_literal_tail(operands))
            continue
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            name, owner = func.id, None
        elif isinstance(func, ast.Attribute):
            name, owner = func.attr, func.value
        else:
            continue
        args: list[ast.expr]
        if name in _PY_PATH_CONSTRUCTORS:
            args = list(node.args)
        elif name == "join":
            # ``os.path.join`` / ``posixpath.join`` only: ``"/".join(...)``
            # and ``str.join`` build no path from their arguments.
            owner_name = (
                owner.attr
                if isinstance(owner, ast.Attribute)
                else owner.id
                if isinstance(owner, ast.Name)
                else None
            )
            if owner_name not in _PY_JOIN_OWNERS:
                continue
            args = list(node.args)
        elif name == "spec_from_file_location":
            args = list(node.args[1:2]) + [
                keyword.value for keyword in node.keywords if keyword.arg == "location"
            ]
        else:
            continue
        runs.append(_literal_tail(args))
    return [run for run in runs if run]


def js_tokens(text: str) -> list[tuple[str, str | None]]:
    """Tokenize JS into ``id``/``punct``/``str``/``regex`` tokens.

    Comments are dropped and string contents never yield code tokens, so a
    ``path.join(...)`` spelled inside a string is not a call.  A template
    with ``${`` or any escaped string has value ``None`` (not a literal).
    """
    tokens: list[tuple[str, str | None]] = []
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if text.startswith("//", index):
            end = text.find("\n", index)
            index = size if end < 0 else end
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = size if end < 0 else end + 2
            continue
        if char in "'\"`":
            cursor = index + 1
            dynamic = False
            buffer: list[str] = []
            while cursor < size and text[cursor] != char:
                current = text[cursor]
                if current == "\\":
                    dynamic = True
                    cursor += 2
                    continue
                if char != "`" and current == "\n":
                    break
                if char == "`" and text.startswith("${", cursor):
                    dynamic = True
                buffer.append(current)
                cursor += 1
            tokens.append(("str", None if dynamic else "".join(buffer)))
            index = cursor + 1
            continue
        if char == "/":
            previous = tokens[-1] if tokens else None
            if (
                previous is None
                or (previous[0] == "punct" and previous[1] in _JS_REGEX_PRECEDING_PUNCT)
                or (previous[0] == "id" and previous[1] in _JS_REGEX_PRECEDING_WORDS)
            ):
                cursor = index + 1
                in_class = False
                while cursor < size and text[cursor] != "\n":
                    current = text[cursor]
                    if current == "\\":
                        cursor += 2
                        continue
                    if current == "[":
                        in_class = True
                    elif current == "]":
                        in_class = False
                    elif current == "/" and not in_class:
                        break
                    cursor += 1
                tokens.append(("regex", None))
                index = cursor + 1
                continue
        if char.isalnum() or char in "_$":
            cursor = index
            while cursor < size and (text[cursor].isalnum() or text[cursor] in "_$"):
                cursor += 1
            tokens.append(("id", text[index:cursor]))
            index = cursor
            continue
        tokens.append(("punct", char))
        index += 1
    return tokens


def js_segment_runs(tokens: list[tuple[str, str | None]]) -> list[tuple[str, ...]]:
    """Literal tails of ``path.join``/``path.resolve`` and path-shaped literals."""
    runs: list[tuple[str, ...]] = []
    count = len(tokens)
    for start in range(count - 3):
        if not (
            tokens[start] == ("id", "path")
            and tokens[start + 1] == ("punct", ".")
            and tokens[start + 2][0] == "id"
            and tokens[start + 2][1] in _JS_PATH_METHODS
            and tokens[start + 3] == ("punct", "(")
        ):
            continue
        args: list[list[tuple[str, str | None]]] = [[]]
        depth = 1
        cursor = start + 4
        while cursor < count:
            kind, value = tokens[cursor]
            if kind == "punct" and value in ("(", "[", "{"):
                depth += 1
            elif kind == "punct" and value in (")", "]", "}"):
                depth -= 1
                if depth == 0:
                    break
            if depth == 1 and kind == "punct" and value == ",":
                args.append([])
            else:
                args[-1].append(tokens[cursor])
            cursor += 1
        if args and not args[-1]:
            args.pop()  # trailing comma
        tail: list[str] = []
        for arg in reversed(args):
            if len(arg) == 1 and arg[0][0] == "str" and arg[0][1] is not None:
                tail.append(arg[0][1])
                continue
            break
        if tail:
            runs.append(tuple(reversed(tail)))
    for kind, value in tokens:
        if (
            kind == "str"
            and value
            and len(value) <= 512
            and _JS_PATHLIKE.match(value)
            and ("/" in value or PurePosixPath(value).suffix)
        ):
            runs.append((value,))
    return runs


def _js_relative_requires(tokens: list[tuple[str, str | None]]) -> list[str]:
    specs: list[str] = []
    for start in range(len(tokens) - 3):
        if (
            tokens[start] == ("id", "require")
            and tokens[start + 1] == ("punct", "(")
            and tokens[start + 2][0] == "str"
            and tokens[start + 3] == ("punct", ")")
        ):
            value = tokens[start + 2][1]
            if value and (value.startswith("./") or value.startswith("../")):
                specs.append(value)
    return specs


def _join_beneath(anchor: PurePosixPath, parts: Iterable[str]) -> str | None:
    """``anchor`` joined with ``parts``, or ``None`` on a climb past the root.

    The one ``.``/``..`` normalizer both segment anchoring and relative
    ``require`` resolution use.
    """
    stack = [part for part in anchor.parts if part not in ("", ".")]
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                return None
            stack.pop()
            continue
        stack.append(part)
    return "/".join(stack) or None


def anchored_candidates(scanning_file: str, segments: Iterable[str]) -> set[str]:
    """Repo-relative paths ``segments`` name from each ancestor of the file.

    A climb past the repository root, an absolute or drive-anchored segment
    and an empty result name no in-repository file and yield nothing.
    """
    parts: list[str] = []
    for segment in segments:
        text = segment.replace("\\", "/")
        if text.startswith("/") or _DRIVE.match(text):
            # An absolute segment anchors at the filesystem, never the
            # repository (``Path``/``path.resolve`` restart at it).
            return set()
        parts.extend(text.split("/"))
    rows: set[str] = set()
    anchor = PurePosixPath(scanning_file).parent
    while True:
        joined = _join_beneath(anchor, parts)
        if joined is not None:
            rows.add(joined)
        if str(anchor) in ("", "."):
            break
        anchor = anchor.parent
    return rows


def _read_source(repo: Path, relative: str) -> str | None:
    """Bounded UTF-8 text of a regular file genuinely beneath ``repo``."""
    path = repo / relative
    try:
        if path.is_symlink() or not path.is_file():
            return None
        # A symlinked parent directory could otherwise route the read outside.
        path.resolve().relative_to(repo)
        if path.stat().st_size > MAX_SCANNED_SOURCE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _python_import_names(tree: ast.AST) -> tuple[str, ...]:
    """Sorted top-level module names a Python tree imports (same-directory candidates)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level in (0, 1):
            names.add(node.module.split(".")[0])
    return tuple(sorted(names))


def _python_local_helpers(repo: Path, relative: str, names: Iterable[str]) -> list[str]:
    """Same-directory modules a pytest module imports (``from helper import x``)."""
    directory = PurePosixPath(relative).parent
    helpers: list[str] = []
    for name in names:
        if not name.isidentifier():
            continue
        helper = (directory / f"{name}.py").as_posix()
        path = repo / helper
        if helper != relative and path.is_file() and not path.is_symlink():
            helpers.append(helper)
    return helpers


def _segment_facts(flavour: str, text: str) -> tuple[Any, ...] | None:
    """``(runs, names-or-requires)`` of ``text``; ``None`` when Python does not parse."""
    key = (flavour, hashlib.sha256(text.encode("utf-8")).hexdigest())
    with _SEGMENT_CACHE_LOCK:
        hit = _SEGMENT_CACHE.get(key)
        if hit is not None:
            _SEGMENT_CACHE.move_to_end(key)
            return hit or None
    facts: tuple[Any, ...]
    if flavour == "py":
        try:
            tree = ast.parse(text)
        except RecursionError:
            return None  # depends on the interpreter's stack, never cached
        except (SyntaxError, ValueError):
            facts = _UNPARSEABLE
        else:
            facts = (tuple(python_segment_runs(tree)), _python_import_names(tree))
    else:
        tokens = js_tokens(text)
        facts = (tuple(js_segment_runs(tokens)), tuple(_js_relative_requires(tokens)))
    with _SEGMENT_CACHE_LOCK:
        _SEGMENT_CACHE[key] = facts
        _SEGMENT_CACHE.move_to_end(key)
        while len(_SEGMENT_CACHE) > _SEGMENT_CACHE_MAX_ENTRIES:
            _SEGMENT_CACHE.popitem(last=False)
    return facts or None


def _js_local_helpers(repo: Path, relative: str, specs: Iterable[str]) -> list[str]:
    """Files a JS test reaches through ``require("./x")``, beside the test only."""
    helpers: list[str] = []
    directory = PurePosixPath(relative).parent
    for spec in specs:
        base = _join_beneath(directory, spec.split("/"))
        if base is None:
            continue
        for option in (base, f"{base}.js", f"{base}/index.js"):
            path = repo / option
            if path.is_file() and not path.is_symlink():
                helpers.append(option)
                break
    return helpers


def _js_package_root(repo: Path, relative: str) -> str | None:
    parent = PurePosixPath(relative).parent
    while True:
        here = "" if str(parent) in ("", ".") else parent.as_posix()
        manifest = repo / here / "package.json" if here else repo / "package.json"
        if manifest.is_file() and not manifest.is_symlink():
            return here
        if not here:
            break
        parent = parent.parent
    parts = PurePosixPath(relative).parts
    # No manifest at all: the test's top-level directory is the widest tree
    # that still belongs to it.
    return parts[0] if len(parts) > 1 else None


def joined_path_segment_support(
    repo: Path, validation_files: Iterable[str]
) -> tuple[str, ...]:
    """Tracked files the declared validation tests open through path segments."""
    from . import worker_workspace as _ww

    repo = repo.resolve()
    candidates: set[str] = set()
    package_roots: set[str] = set()
    scanned: set[str] = set()
    pending: list[tuple[str, bool]] = []
    for value in validation_files:
        try:
            relative = _ww._relative_repo_path(value)
        except _ww.WorkspaceError:
            continue
        pending.append((relative, True))
    while pending:
        relative, follow_helpers = pending.pop(0)
        if relative in scanned:
            continue
        scanned.add(relative)
        suffix = PurePosixPath(relative).suffix.lower()
        if suffix not in (".py", *JS_SUFFIXES):
            continue
        text = _read_source(repo, relative)
        if suffix in JS_SUFFIXES and follow_helpers:
            root = _js_package_root(repo, relative)
            if root is not None:
                package_roots.add(root)
        if text is None:
            continue
        facts = _segment_facts("py" if suffix == ".py" else "js", text)
        if facts is None:
            continue
        runs: Iterable[tuple[str, ...]] = facts[0]
        helpers: list[str]
        if not follow_helpers:
            helpers = []
        elif suffix == ".py":
            helpers = _python_local_helpers(repo, relative, facts[1])
        else:
            helpers = _js_local_helpers(repo, relative, facts[1])
        for helper in helpers:
            candidates.add(helper)
            pending.append((helper, False))
        for run in runs:
            candidates.update(anchored_candidates(relative, run))
    existing: list[str] = []
    for relative in sorted(candidates):
        try:
            relative = _ww._relative_repo_path(relative)
        except _ww.WorkspaceError:
            continue
        if _ww._is_private_repository_path(relative):
            continue
        candidate = repo / relative
        if _ww._is_unrepresentable_path(candidate):
            continue
        try:
            resolved = _ww._require_beneath(repo, candidate)
        except _ww.WorkspaceError:
            continue  # an outside-repository path is never added
        if candidate.is_symlink() or not resolved.is_file():
            continue
        existing.append(relative)
        # Bounded on files that exist, as the literal-asset walk is: phantom
        # ancestor-anchored candidates cost one stat each, never a refusal.
        if len(existing) > _ww.MAX_SEED_FILES:
            raise _ww.seed_file_limit_error(
                len(existing),
                source="joined path segments",
                entry=relative,
                files=existing,
            )
    rows: set[str] = set()
    for start in range(0, len(existing), TRACKED_QUERY_CHUNK):
        chunk = existing[start : start + TRACKED_QUERY_CHUNK]
        rows |= _ww._tracked_repository_paths(repo, chunk) & set(chunk)
    for root in sorted(package_roots):
        assets: set[str] = set()
        for relative in sorted(_ww._tracked_repository_paths(repo, [root or "."])):
            path = PurePosixPath(relative)
            if root and not relative.startswith(f"{root}/"):
                continue
            if path.suffix.lower() in CODE_SUFFIXES or "node_modules" in path.parts:
                continue
            if _ww._is_private_repository_path(relative):
                continue
            candidate = repo / relative
            if _ww._is_unrepresentable_path(candidate):
                continue
            try:
                resolved = _ww._require_beneath(repo, candidate)
            except _ww.WorkspaceError:
                continue  # a linked parent leaving the repository
            if candidate.is_symlink() or not resolved.is_file():
                continue
            assets.add(relative)
        # A safety net only widens: assets that do not fit are left out, never
        # a refusal (a repository-root package.json names the whole repository).
        if len(rows | assets) <= _ww.MAX_SEED_FILES:
            rows |= assets
    return tuple(sorted(rows))
