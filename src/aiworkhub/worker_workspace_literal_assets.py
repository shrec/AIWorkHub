"""Literal repository-asset seed closure of ``worker_workspace``.

NF-2026-02776: ``worker_workspace.py`` crossed its module size ratchet, so the
NF-2026-00551 literal-asset closure moved here verbatim.  ``worker_workspace``
re-binds every name defined below, so ``worker_workspace.<name>`` is the
identical object and callers keep using it.

Each moved function re-binds its runtime free names from the
``worker_workspace`` module object on entry instead of importing them here: the
test suite monkeypatches ``worker_workspace`` (for example
``_tracked_repository_paths`` or ``MAX_SEED_FILES``), and a name captured at
import time would leave such a patch pointing at code this module no longer
calls.  Moved siblings and constants are re-bound the same way.  This module
never imports ``worker_workspace`` at import time; it is package-only, like
every other seed-closure preflight (the bare-script Landlock wrapper never
seeds a worktree).
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterable


# NF-2026-00551 (NF919): a declared pytest module can depend on a repository
# file it never imports or requires. ``tests/test_opencode_workforce_
# integration.py`` computes ``Path(__file__).resolve().parents[1] /
# "vscode-extension" / "extension.js"`` and runs Node against it, so both
# closures above look straight past it, and the card cannot list it as an
# allowed write because the task never edits it. Recognition is static -- the
# path is read out of the module's AST, never by executing the module -- and
# deliberately narrow: a repository-root anchor derived from the module's own
# location, then string-literal components only. A component that is not a
# literal is left alone rather than guessed, so a computed name can never widen
# the seed set. Following a module-level alias (``_ROOT = Path(__file__)...``)
# is the next widening a measured case may ask for; no measured case needs it
# yet, so it is not carried speculatively.
_ASSET_ANCHOR_NORMALIZERS = frozenset({"resolve", "absolute"})


# A module is free to write ``Path(__file__)`` followed by ten thousand
# ``.parent`` attributes, and recursing once per attribute would raise
# RecursionError out of a provisioning walk that only reads repository content.
# The walk below is iterative and step-capped instead: past the cap the
# expression is simply not an anchor, which gives up nothing real -- no anchor
# naming a file inside this repository is written 64 steps deep.
_MAX_ASSET_ANCHOR_STEPS = 64


def _literal_asset_anchor_levels(node: ast.AST) -> int | None:
    """Levels above the declaring module for a static ``__file__`` anchor.

    ``Path(__file__)`` is level 0 -- the module file itself -- and ``.parent``
    and ``.parents[n]`` climb from there. ``None`` means the expression is not a
    static module-relative anchor and must therefore not be resolved at all.
    """
    from . import worker_workspace as _ww

    _ASSET_ANCHOR_NORMALIZERS = _ww._ASSET_ANCHOR_NORMALIZERS
    _MAX_ASSET_ANCHOR_STEPS = _ww._MAX_ASSET_ANCHOR_STEPS
    ast = _ww.ast
    sys = _ww.sys
    levels = 0
    cursor: ast.AST = node
    for _ in range(_MAX_ASSET_ANCHOR_STEPS):
        if isinstance(cursor, ast.Call):
            func = cursor.func
            called = (
                func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            )
            if called == "Path":
                argument = cursor.args[0] if len(cursor.args) == 1 else None
                if isinstance(argument, ast.Name) and argument.id == "__file__":
                    # Saturated: no module lies ``sys.maxsize`` deep, so the
                    # caller's depth comparison is unchanged, while a
                    # ``parents[...]`` literal as long as the source file never
                    # reaches int-to-str formatting, which CPython refuses past
                    # 4300 digits with an untyped ValueError.
                    return min(levels, sys.maxsize)
                return None
            if (
                isinstance(func, ast.Attribute)
                and called in _ASSET_ANCHOR_NORMALIZERS
                and not cursor.args
            ):
                cursor = func.value
                continue
            return None
        if isinstance(cursor, ast.Attribute) and cursor.attr == "parent":
            levels += 1
            cursor = cursor.value
            continue
        if isinstance(cursor, ast.Subscript):
            parents = cursor.value
            index = cursor.slice
            if (
                isinstance(parents, ast.Attribute)
                and parents.attr == "parents"
                and isinstance(index, ast.Constant)
                and isinstance(index.value, int)
                and not isinstance(index.value, bool)
                and index.value >= 0
            ):
                # ``index.value`` may be any size here; the total saturates on
                # return, and the caller refuses an impossible one before any
                # path is walked.
                levels += index.value + 1
                cursor = parents.value
                continue
        return None
    return None


def _literal_asset_path_parts(node: ast.BinOp) -> tuple[int, tuple[str, ...]] | None:
    """Flatten ``<anchor> / "a" / "b"`` into anchor levels and literal parts."""
    from . import worker_workspace as _ww

    _literal_asset_anchor_levels = _ww._literal_asset_anchor_levels
    ast = _ww.ast
    parts: list[str] = []
    cursor: ast.AST = node
    while isinstance(cursor, ast.BinOp) and isinstance(cursor.op, ast.Div):
        right = cursor.right
        if not (isinstance(right, ast.Constant) and isinstance(right.value, str)):
            return None
        parts.insert(0, right.value)
        cursor = cursor.left
    levels = _literal_asset_anchor_levels(cursor)
    # Level 0 is the module file itself, and joining path components onto a file
    # names nothing this can resolve, so only a directory anchor is accepted.
    if levels is None or levels < 1 or not parts:
        return None
    return levels, tuple(parts)


_LITERAL_ASSET_TRACKED_TIMEOUT_SECONDS = 30.0


def _is_private_repository_path(relative: str) -> bool:
    """True when a repo-relative path names private state rather than source.

    Every dot-prefixed component is refused: ``.git`` metadata, the
    ``.aiworkhub`` coordinator store (project state, runtime credentials and the
    nested worktrees beneath it) and dot-directories generally.  The module-level
    ``_VALIDATION_QUALITY_SUPPORT`` map may still name a ``.aiworkhub`` file
    because *this source* chose it; what matters is authorship, not the path --
    a literal read out of repository content was chosen by that content, so it
    is given no comparable reach.
    """
    from . import worker_workspace as _ww

    PurePosixPath = _ww.PurePosixPath
    return any(part.startswith(".") for part in PurePosixPath(relative).parts)


def _tracked_repository_paths(repo: Path, candidates: Iterable[str]) -> set[str]:
    """Return the subset of ``candidates`` that git reports as tracked.

    The index is the only authority for "repository-owned source": an untracked
    or ignored file sitting beside a tracked one is local private state -- a
    scratch credential, a build artifact, a developer's notes -- and copying it
    into a provider-visible worktree would disclose it.  ``--literal-pathspecs``
    stops a ``*`` or ``[`` inside a declared path from being read as a glob that
    widens the answer, and ``--full-name`` anchors the reply to the repository
    root so any disagreement denies rather than mis-resolves.

    NF-2026-03251: a failed or timed-out listing is not an empty one.  It is
    retried a small bounded number of times with a short pause; a listing that
    still fails raises :class:`worker_workspace_ext.TrackedListingError` naming
    the command, its exit code or timeout and a bounded stderr tail, which the
    terminal classifier files as a validation-environment fault.  Only a listing
    that *succeeds* with no rows is the empty set (a repository that really
    tracks nothing there), so every caller sees the difference.
    """
    from . import worker_workspace as _ww
    from . import worker_workspace_ext as _ext

    GitCommandTimeout = _ww.GitCommandTimeout
    _LITERAL_ASSET_TRACKED_TIMEOUT_SECONDS = _ww._LITERAL_ASSET_TRACKED_TIMEOUT_SECONDS
    _run = _ww._run
    subprocess = _ww.subprocess
    paths = tuple(candidates)
    if not paths:
        return set()
    argv = ["git", "--literal-pathspecs", "ls-files", "-z", "--full-name", "--", *paths]
    attempts = max(1, _ext.TRACKED_LISTING_ATTEMPTS)
    failure: dict[str, object] = {}
    for attempt in range(1, attempts + 1):
        failure = {}
        try:
            completed = _run(
                argv,
                cwd=repo,
                timeout=_LITERAL_ASSET_TRACKED_TIMEOUT_SECONDS,
                phase="workspace_provision",
            )
        except GitCommandTimeout as exc:
            failure = {"timeout": exc.timeout}
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            failure = {"error": type(exc).__name__, "stderr": str(exc)}
        else:
            if completed.returncode == 0:
                return {row for row in completed.stdout.split("\x00") if row}
            failure = {
                "returncode": completed.returncode,
                "stderr": completed.stderr or "",
            }
        if attempt < attempts:
            _ext.pause_before_retry(attempt)
    raise _ext.TrackedListingError(argv=argv, attempts=attempts, **failure)


def _imported_module_file(repo: Path, tree: ast.Module, name: str) -> Path | None:
    """Resolve a plain name a declared test module imports to a repository file.

    Only a top-level ``import pkg.mod [as name]`` or ``from pkg import mod``
    binding is recognized; a name left unresolved (a symbol rather than a
    module, or bound some other way) simply names no anchor.
    """
    from . import worker_workspace as _ww

    _require_beneath = _ww._require_beneath
    ast = _ww.ast
    parts: tuple[str, ...] | None = None
    for statement in ast.walk(tree):
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if bound == name:
                    dotted = alias.name if alias.asname else bound
                    parts = tuple(dotted.split("."))
        elif (
            isinstance(statement, ast.ImportFrom)
            and not statement.level
            and statement.module
        ):
            base = tuple(statement.module.split("."))
            for alias in statement.names:
                if (alias.asname or alias.name) == name:
                    parts = base + (alias.name,)
    if not parts or any(not part.isidentifier() for part in parts):
        return None
    for root in (repo, repo / "src"):
        if not root.is_dir() or root.is_symlink():
            continue
        for candidate in (
            root.joinpath(*parts).with_suffix(".py"),
            root.joinpath(*parts, "__init__.py"),
        ):
            resolved = _require_beneath(repo, candidate)
            if resolved.is_file():
                return resolved
    return None


def _resolve_literal_repository_assets(
    repo: Path, test_files: Iterable[str]
) -> tuple[str, ...]:
    """Return the bounded literal-asset closure for declared pytest modules.

    Only the outermost ``/`` chain of an expression is resolved, so the
    directory prefix of a chain whose last component is computed is never seeded
    on its own. Each resolved asset passes the same beneath-root and symlink-
    component guards as every other closure -- a literal that escapes the
    repository or hides behind a link fails closed rather than being dropped in
    silence -- and only a regular file is seeded, so a literal naming a
    directory or naming nothing at all simply contributes no seed.

    A declared module is repository *content*, and on a card that may write
    tests it is content the candidate itself controls, so recognizing a literal
    must not hand that module authority over which canonical bytes reach the
    provider.  Two categorical rules bound that reach, and a path failing either
    one is refused rather than copied: no dot-prefixed component
    (:func:`_is_private_repository_path`), and git must report the path as
    tracked (:func:`_tracked_repository_paths`).  Neither refusal opens the
    file it declines.
    """
    from . import worker_workspace as _ww

    MAX_SEED_FILES = _ww.MAX_SEED_FILES
    PurePosixPath = _ww.PurePosixPath
    WorkspaceError = _ww.WorkspaceError
    _imported_module_file = _ww._imported_module_file
    _is_private_repository_path = _ww._is_private_repository_path
    _is_unrepresentable_path = _ww._is_unrepresentable_path
    _literal_asset_path_parts = _ww._literal_asset_path_parts
    _relative_repo_path = _ww._relative_repo_path
    _require_beneath = _ww._require_beneath
    _tracked_repository_paths = _ww._tracked_repository_paths
    ast = _ww.ast
    repo = repo.resolve()
    rows: set[str] = set()
    for relative in sorted({_relative_repo_path(value) for value in test_files}):
        module_path = repo / relative
        if module_path.is_symlink() or not module_path.is_file():
            continue
        try:
            tree = ast.parse(module_path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, RecursionError, SyntaxError, ValueError):
            # A module this walk cannot parse -- including one nested deeply
            # enough to exhaust the parser's own recursion budget -- contributes
            # no seeds, rather than raising out of a provisioning path that only
            # reads repository content.
            continue
        module_parts = PurePosixPath(relative).parts
        nested_chains = {
            id(node.left)
            for node in ast.walk(tree)
            if isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Div)
            and isinstance(node.left, ast.BinOp)
            and isinstance(node.left.op, ast.Div)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
                continue
            if id(node) in nested_chains:
                continue
            flattened = _literal_asset_path_parts(node)
            if flattened is None:
                continue
            levels, parts = flattened
            if any(part.startswith(".") for part in parts):
                # Refused before the filesystem is touched at all, so a literal
                # naming ``.aiworkhub/project.json`` is never even stat-ed.
                continue
            if levels > len(module_parts):
                # A climb past the repository root can never name an in-repo
                # asset, and ``parents[1000000000000]`` would otherwise walk a
                # trillion parents before the guard below could say so. Refuse
                # on arithmetic, with the same fail-closed error the resolved
                # path would have raised.
                raise WorkspaceError(f"path_escapes_workspace:{relative}^{levels}")
            anchor = repo.joinpath(*module_parts[: len(module_parts) - levels])
            candidate = anchor.joinpath(*parts)
            if _is_unrepresentable_path(candidate):
                # Equally before any ``os`` call: a NUL, an unencodable code
                # point or an overlong name names no file, so it seeds nothing
                # rather than raising an untyped error out of provisioning.
                continue
            resolved = _require_beneath(repo, candidate)
            if not resolved.is_file():
                continue
            asset = _relative_repo_path(resolved.relative_to(repo).as_posix())
            # The climb above can land on a dot-directory the literal parts
            # never named, so the resolved path is re-checked in full.
            if _is_private_repository_path(asset) or asset in rows:
                continue
            rows.add(asset)
            if len(rows) > MAX_SEED_FILES:
                raise _ww.seed_file_limit_error(
                    len(rows), source="literal assets", entry=relative, files=rows
                )
        for node in ast.walk(tree):
            base: ast.expr | None = None
            literal: str | None = None
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "with_name"
                and len(node.args) == 1
                and not node.keywords
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                base, literal = node.func.value, node.args[0].value
            elif (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant)
                and isinstance(node.right.value, str)
                and isinstance(node.left, ast.Attribute)
                and node.left.attr == "parent"
            ):
                base, literal = node.left.value, node.right.value
            if base is None or literal is None:
                continue
            if not (
                isinstance(base, ast.Call)
                and isinstance(base.func, ast.Name)
                and base.func.id == "Path"
                and len(base.args) == 1
                and not base.keywords
                and isinstance(base.args[0], ast.Attribute)
                and base.args[0].attr == "__file__"
                and isinstance(base.args[0].value, ast.Name)
            ):
                continue
            # ``<name>.__file__`` names a module the declared test imports, not
            # the test file itself, so its sibling lives beside a different
            # file than every other literal asset resolved above.
            module_file_path = _imported_module_file(repo, tree, base.args[0].value.id)
            if module_file_path is None:
                continue
            try:
                sibling_candidate = module_file_path.with_name(literal)
            except ValueError:
                # ``with_name`` refuses a literal containing a path separator
                # or naming no file at all; neither can resolve to an asset.
                continue
            if _is_unrepresentable_path(sibling_candidate):
                continue
            resolved_sibling = _require_beneath(repo, sibling_candidate)
            if not resolved_sibling.is_file():
                continue
            sibling_asset = _relative_repo_path(
                resolved_sibling.relative_to(repo).as_posix()
            )
            if _is_private_repository_path(sibling_asset) or sibling_asset in rows:
                continue
            rows.add(sibling_asset)
            if len(rows) > MAX_SEED_FILES:
                raise _ww.seed_file_limit_error(
                    len(rows), source="literal assets", entry=relative, files=rows
                )
    # Bound the scan first (above), then authenticate what survived: the limit
    # constrains how much a module may make this walk resolve, not just how much
    # of it turns out to be tracked.
    return tuple(sorted(rows & _tracked_repository_paths(repo, sorted(rows))))


def _resolve_literal_asset_requires(
    repo: Path, assets: Iterable[str], seeded: Iterable[str]
) -> tuple[str, ...]:
    """Follow literal assets' local ``require`` edges, admitting only source.

    A literal asset was nominated by repository content rather than by the
    card, so whatever its requires reach was nominated by that content too and
    crosses into the provider-visible worktree only under the asset's own two
    rules: no dot-prefixed component and a git-tracked path.  A require failing
    either rule is neither seeded nor followed -- ``extension.js`` still brings
    its tracked ``./runtime-*`` siblings, while ``../.aiworkhub/project.json``
    is refused before it is even stat-ed and an untracked ``./local-secret.js``
    stays behind.  A target carrying NUL names no file and is skipped before
    ``os`` could raise an untyped ValueError on it.

    The card's own roots keep the ungated walk of
    :func:`_resolve_local_js_requires`, and everything ``seeded`` holds was
    walked there, so it is not walked again.  Links, escapes and unresolved
    requires fail closed exactly as in that walk, and ``MAX_SEED_FILES`` bounds
    each layer's scan before git authenticates what the layer found.
    """
    from . import worker_workspace as _ww

    MAX_SEED_FILES = _ww.MAX_SEED_FILES
    Path = _ww.Path
    WorkspaceError = _ww.WorkspaceError
    _JS_LOCAL_REQUIRE_RE = _ww._JS_LOCAL_REQUIRE_RE
    _is_private_repository_path = _ww._is_private_repository_path
    _resolve_one_local_js_require = _ww._resolve_one_local_js_require
    _tracked_repository_paths = _ww._tracked_repository_paths
    os = _ww.os
    repo = repo.resolve()
    rows = set(seeded)
    frontier = set(assets) - rows
    while frontier:
        rows |= frontier
        if len(rows) > MAX_SEED_FILES:
            raise _ww.seed_file_limit_error(
                len(rows),
                source="literal assets",
                entry=min(frontier),
                files=rows,
            )
        discovered: set[str] = set()
        for relative in sorted(frontier):
            source_path = repo / relative
            if (
                not relative.endswith(".js")
                or source_path.is_symlink()
                or not source_path.is_file()
            ):
                continue
            try:
                text = source_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            including_dir = source_path.parent
            for match in _JS_LOCAL_REQUIRE_RE.finditer(text):
                target = match.group(1)
                if "\x00" in target:
                    continue
                lexical = Path(os.path.abspath(including_dir / target))
                if repo in lexical.parents and _is_private_repository_path(
                    lexical.relative_to(repo).as_posix()
                ):
                    continue
                candidate = _resolve_one_local_js_require(repo, including_dir, target)
                if candidate is None:
                    raise WorkspaceError(
                        f"validation_js_require_unresolved:{relative}:{target}"
                    )
                candidate_relative = candidate.relative_to(repo).as_posix()
                # Re-checked once resolved: an extensionless target is tried
                # under derived names the lexical check above never saw.
                if candidate_relative in rows or _is_private_repository_path(
                    candidate_relative
                ):
                    continue
                discovered.add(candidate_relative)
                if len(rows) + len(discovered) > MAX_SEED_FILES:
                    raise _ww.seed_file_limit_error(
                        len(rows) + len(discovered),
                        source="literal assets",
                        entry=relative,
                        files=rows | discovered,
                    )
        frontier = discovered & _tracked_repository_paths(repo, sorted(discovered))
    return tuple(sorted(rows))
