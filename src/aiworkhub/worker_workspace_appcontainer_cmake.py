"""Build-output directory of a CMake/Ninja validation row, and whether the
AppContainer validation lane may write it.

NF-2026-02516, measured twice on a hosted C++ project: ``cmake --workflow``
failed inside the Windows AppContainer with ``Unable to (re)create the private
pkgRedirects directory <tree>/out/gnu`` although the card's ``allowed_writes``
had ``out/**``.  The lane grants the worktree ``read_execute`` only; HOME and
temp are the sole writable paths, and ``allowed_writes`` plays no part at
validation time.  dotnet is redirected into HOME by its sibling module, but a
``--workflow`` / ``--preset`` build cannot be redirected with ``-B``.

So this module answers two questions, and both callers -- the lane in
``worker_workspace._run_appcontainer_validation`` and the read-only
``recipes.preflight_card_winnability`` -- ask exactly these functions:

* :func:`resolve_build_output_dir` -- the directory a row writes: ``-B <dir>``,
  ``--build <dir>``, ``ninja -C <dir>``, or for ``--preset`` / ``--workflow``
  the configure preset's ``binaryDir`` from ``CMakePresets.json`` /
  ``CMakeUserPresets.json`` with ``${sourceDir}`` and ``${presetName}``
  expanded and ``inherits`` followed.  Anything it cannot resolve is ``None``.
* :func:`output_dir_denial` -- why that directory may NOT be granted, or
  ``None``: it must lie strictly under the worktree (never the root itself,
  never ``.git`` under any Win32 alias), be covered beneath by an
  ``allowed_writes`` glob, be gitignored there with nothing tracked inside,
  and have no symlink/junction/reparse component.

The lane itself takes :func:`appcontainer_output_dir_lane`: its grant goes in
the launch's grant list and its receipt onto the completed process, so
``worker_workspace`` carries a single call (that module sits at its size
ratchet).

Fail closed throughout: an unparseable preset file, a preset include that is
absolute, drive-qualified, outside the source tree, cyclic or too deep, an
unknown macro, an escape, a link component, a non-ignored, tracked or
out-of-scope directory, or a git that cannot answer yields a typed reason and
no grant -- never a broader one.  Stdlib only, besides ``ContainerGrant``; the
scope rule and the link test are imported from their owners,
``worker_workspace`` and ``build_lane``, lazily.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any

BLOCKER_KIND = "validation_output_denied"
RECEIPT_REASON_PREFIX = "validation_output_dir_not_granted"
HINT = (
    "the validation lane writes only HOME, temp and one gitignored build dir "
    "an allowed_writes glob covers (docs/VALIDATION_LANE.md); declare the build "
    "dir under allowed_writes and .gitignore, or run the build-heavy step in the "
    "host lane (host_commands)"
)

REASON_UNRESOLVED = "unresolved"
REASON_INCLUDE_REFUSED = "preset_include_refused"
REASON_OUTSIDE = "outside_worktree"
REASON_ROOT = "worktree_root"
REASON_GIT_METADATA = "git_metadata"
REASON_LINK = "link_component"
REASON_NOT_ALLOWED = "not_in_allowed_writes"
REASON_NOT_IGNORED = "not_gitignored"
REASON_TRACKED = "tracked_files"
REASON_IGNORE_UNVERIFIABLE = "gitignore_unverifiable"
REASON_CREATE_FAILED = "create_failed"
DENIAL_REASONS = (
    REASON_UNRESOLVED,
    REASON_INCLUDE_REFUSED,
    REASON_OUTSIDE,
    REASON_ROOT,
    REASON_GIT_METADATA,
    REASON_LINK,
    REASON_NOT_ALLOWED,
    REASON_NOT_IGNORED,
    REASON_TRACKED,
    REASON_IGNORE_UNVERIFIABLE,
    REASON_CREATE_FAILED,
)

PRESET_FILENAMES = ("CMakePresets.json", "CMakeUserPresets.json")
_PRESET_KINDS = ("configurePresets", "buildPresets", "testPresets", "workflowPresets")
_MAX_PRESET_BYTES = 1 << 20
_MAX_PRESET_FILES = 16
_MAX_INCLUDE_DEPTH = 8
_MAX_INHERIT_DEPTH = 32
_GIT_TIMEOUT_SECONDS = 60
# Probe names below the build dir: coverage and ignore-ness must hold for what
# CMake writes BENEATH it, one level and nested (``CMakeFiles/pkgRedirects``).
_PROBE = "__aiworkhub_build_probe__"

_CMAKE_NAMES = frozenset({"cmake"})
_NINJA_NAMES = frozenset({"ninja"})
# cmake modes that write no build tree: no grant, no blocker, no receipt.
_CMAKE_NON_BUILD = frozenset(
    {"-E", "-P", "--install", "--open", "--version", "-version", "--help", "-h",
     "-H", "--system-information", "--find-package", "--list-presets", "-N"}
)
_CMAKE_SEPARATE_VALUE = frozenset(
    {"-D", "-U", "-C", "-G", "-T", "-A", "-B", "-S", "--preset", "--toolchain",
     "--install-prefix", "--graphviz", "--log-level", "--log-context"}
)


class _Unresolved(Exception):
    """Internal: the row names a build dir this module cannot pin down."""

    def __init__(self, reason: str = REASON_UNRESOLVED) -> None:
        super().__init__(reason)
        self.reason = reason


def _tool_name(token: str) -> str:
    name = PurePath(str(token).replace("\\", "/")).name.lower()
    return name[:-4] if name.endswith(".exe") else name


def _option_value(args: Sequence[str], option: str) -> str | None:
    """``option VALUE`` or ``option=VALUE``; the last occurrence wins."""
    found: str | None = None
    for index, token in enumerate(args):
        if token == option and index + 1 < len(args):
            found = args[index + 1]
        elif token.startswith(option + "="):
            found = token[len(option) + 1:]
    return found


def _short_option(args: Sequence[str], flag: str) -> str | None:
    """``-B dir`` or ``-Bdir``; the last occurrence wins."""
    found: str | None = None
    skip = False
    for index, token in enumerate(args):
        if skip:
            skip = False
            continue
        if token == flag:
            if index + 1 < len(args):
                found = args[index + 1]
            skip = True
        elif token.startswith(flag) and len(token) > len(flag) and not token.startswith("--"):
            found = token[len(flag):]
        elif token in _CMAKE_SEPARATE_VALUE:
            skip = True
    return found


def _is_cmake_build_tree(path: str | Path) -> bool:
    """``path`` holds a ``CMakeCache.txt`` or ``CTestTestfile.cmake`` (a real file)."""
    try:
        return any(
            os.path.isfile(os.path.join(str(path), name))
            for name in (CMAKE_CACHE_NAME, "CTestTestfile.cmake")
        )
    except OSError:
        return False


def is_build_output_row(tokens: Sequence[str], *, cwd: str | Path | None = None) -> bool:
    """Whether ``tokens`` is a cmake build/configure/workflow row, ``ninja -C``,
    or a ctest row that writes ``<build>/Testing``: ``--test-dir``, ``--preset``,
    or -- only when ``cwd`` is given and holds ``CMakeCache.txt`` or
    ``CTestTestfile.cmake`` -- a plain ``ctest``."""
    if not tokens:
        return False
    tool, args = _tool_name(tokens[0]), [str(arg) for arg in tokens[1:]]
    if tool in _CTEST_NAMES:
        if _option_value(args, "--test-dir") or _option_value(args, "--preset"):
            return True
        return cwd is not None and _is_cmake_build_tree(os.path.abspath(str(cwd)))
    if tool in _NINJA_NAMES:
        return any(arg == "-C" or (arg.startswith("-C") and len(arg) > 2) for arg in args)
    if tool not in _CMAKE_NAMES or not args:
        return False
    if args[0] in ("--build", "--workflow"):
        return True
    return not any(
        arg in _CMAKE_NON_BUILD or arg.startswith("--help") or arg.startswith("--list-presets")
        for arg in args
    )


def resolve_build_output_dir(tokens: Sequence[str], *, cwd: str | Path) -> Path | None:
    """The absolute (normalised, unresolved) dir the row writes, else ``None``.

    Relative ``-B`` / ``--build`` / ``-C`` operands resolve against ``cwd``, as
    the tools do; presets are read from the source dir (``-S`` or ``cwd``).
    """
    return _resolved(tokens, cwd)[0]


def _resolved(tokens: Sequence[str], cwd: str | Path) -> tuple[Path | None, str | None]:
    """``(dir, None)``, or ``(None, reason)`` naming why it is unresolved."""
    if not is_build_output_row(tokens, cwd=cwd):
        return None, REASON_UNRESOLVED
    base = Path(os.path.abspath(str(cwd)))
    tool, args = _tool_name(tokens[0]), [str(arg) for arg in tokens[1:]]
    try:
        if tool in _NINJA_NAMES:
            return _normalised(_ninja_dir(args, base)), None
        if tool in _CTEST_NAMES:
            return _normalised(_ctest_dir(args, base)), None
        return _normalised(_cmake_dir(args, base)), None
    except _Unresolved as exc:
        return None, exc.reason


def _ctest_dir(args: Sequence[str], base: Path) -> Path:
    """``--test-dir`` (it wins when both are given), else the binaryDir of the
    ``--preset`` test preset's configure preset, read from ``base`` -- the same
    tables and fail-closed rules as a cmake preset row.  A plain ``ctest`` (the
    row gate already saw a CMake build tree) reads and writes ``base`` itself."""
    chosen = _option_value(args, "--test-dir")
    if chosen:
        return base / chosen
    preset = _option_value(args, "--preset")
    if not preset:
        return base
    tables = _load_presets(base)
    return _binary_dir(tables, _field(tables["testPresets"], preset, "configurePreset"), base)


def _normalised(path: Path) -> Path:
    return Path(os.path.normpath(str(path)))


def _ninja_dir(args: Sequence[str], base: Path) -> Path:
    """Ninja keeps only the LAST ``-C`` (it stores the dir and chdirs once),
    relative to the command's cwd: ``ninja -C out -C n`` runs in ``n``."""
    chosen: str | None = None
    skip = False
    for index, token in enumerate(args):
        if skip:
            skip = False
            continue
        if token == "-C":
            if index + 1 >= len(args):
                raise _Unresolved
            chosen = args[index + 1]
            skip = True
        elif token.startswith("-C") and len(token) > 2:
            chosen = token[2:]
        elif token in ("-f", "-j", "-k", "-l", "-d", "-t", "-w"):
            skip = True
    if not chosen:
        raise _Unresolved
    return base / chosen


def _cmake_dir(args: Sequence[str], base: Path) -> Path:
    mode = args[0]
    if mode == "--build":
        rest = args[1:]
        if rest and not rest[0].startswith("-"):
            return base / rest[0]
    elif mode != "--workflow":
        explicit = _short_option(args, "-B")
        if explicit:
            return base / explicit
    chosen = _configure_preset(args, base)
    if chosen is None:
        raise _Unresolved  # no preset; an in-source configure writes cwd: never granted
    tables, configure, source_dir = chosen
    return _binary_dir(tables, configure, source_dir)


def _configure_preset(
    args: Sequence[str], base: Path
) -> tuple[Mapping[str, Mapping[str, Mapping[str, Any]]], str, Path] | None:
    """``(presets, configure preset, source dir)`` a preset row configures with.

    ``None`` when the row names no preset; :class:`_Unresolved` when it names
    one this module cannot pin down.  ``--build --preset`` follows the build
    preset's ``configurePreset``, ``--workflow`` its first (configure) step.
    """
    mode = args[0] if args else ""
    if mode == "--build":
        preset = _option_value(args[1:], "--preset")
        if not preset:
            return None
        tables = _load_presets(base)
        return tables, _field(tables["buildPresets"], preset, "configurePreset"), base
    if mode == "--workflow":
        rest = args[1:]
        preset = _option_value(rest, "--preset")
        if not preset:
            positional = [token for token in rest if not token.startswith("-")]
            preset = positional[0] if len(positional) == 1 else None
        if not preset:
            return None
        tables = _load_presets(base)
        return tables, _workflow_configure(tables, preset), base
    preset = _option_value(args, "--preset")
    if not preset:
        return None
    source = _short_option(args, "-S")
    source_dir = Path(os.path.normpath(str(base / source))) if source else base
    return _load_presets(source_dir), preset, source_dir


def _load_presets(source_dir: Path) -> dict[str, dict[str, Mapping[str, Any]]]:
    """Every preset by kind across the two preset files and their includes.

    The host reads these files, and the candidate writes them, so every file
    is confined: an include resolves against the including file's directory;
    an absolute or drive-qualified include, any file whose symlink-resolved
    path leaves the source tree, an include cycle, or nesting deeper than
    ``_MAX_INCLUDE_DEPTH`` is ``REASON_INCLUDE_REFUSED`` -- never skipped.  A
    malformed file, a duplicate name, a missing include or a macro in an
    include path is unresolved rather than guessed around.  A file two others
    include (a diamond, not a cycle) is merged once.
    """
    tables: dict[str, dict[str, Mapping[str, Any]]] = {kind: {} for kind in _PRESET_KINDS}
    real_source = os.path.normcase(os.path.realpath(str(source_dir)))
    # Depth-first, each entry carrying its include chain (real paths of the
    # files that included it), so a cycle is seen before the merge-once check.
    stack: list[tuple[Path, tuple[str, ...]]] = [
        (source_dir / name, ()) for name in reversed(PRESET_FILENAMES)
    ]
    loaded: set[str] = set()
    while stack:
        path, chain = stack.pop()
        real = os.path.normcase(os.path.realpath(str(path)))
        if real in chain or len(chain) > _MAX_INCLUDE_DEPTH or not _contains(real_source, real):
            raise _Unresolved(REASON_INCLUDE_REFUSED)
        if real in loaded:
            continue
        if not os.path.isfile(real):
            if chain:
                raise _Unresolved  # a missing include
            continue
        if len(loaded) >= _MAX_PRESET_FILES:
            raise _Unresolved
        try:
            if os.stat(real).st_size > _MAX_PRESET_BYTES:
                raise _Unresolved
            with open(real, encoding="utf-8") as handle:
                data = json.loads(handle.read(_MAX_PRESET_BYTES + 1))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise _Unresolved from exc
        if not isinstance(data, dict):
            raise _Unresolved
        loaded.add(real)
        for kind in _PRESET_KINDS:
            entries = data.get(kind, [])
            if not isinstance(entries, list):
                raise _Unresolved
            for entry in entries:
                name = entry.get("name") if isinstance(entry, dict) else None
                if not isinstance(name, str) or not name or name in tables[kind]:
                    raise _Unresolved
                tables[kind][name] = entry
        includes = data.get("include", [])
        if not isinstance(includes, list):
            raise _Unresolved
        for include in reversed(includes):
            if not isinstance(include, str) or not include or "$" in include:
                raise _Unresolved
            if _anchored(include):
                raise _Unresolved(REASON_INCLUDE_REFUSED)
            stack.append((path.parent / include, (*chain, real)))
    if not loaded:
        raise _Unresolved
    return tables


def _anchored(include: str) -> bool:
    """Absolute or drive-qualified under EITHER path flavour, on every host.

    ``C:x.json`` (drive-relative), ``\\\\server\\share\\x`` and ``/x`` all count,
    so a tree behaves the same whichever OS the host runs.
    """
    windows = PureWindowsPath(include)
    return bool(windows.drive or windows.root) or PurePosixPath(include).is_absolute()


def _contains(real_root: str, real_target: str) -> bool:
    """Whether ``real_target`` is ``real_root`` or beneath it (both normcased)."""
    try:
        return os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        return False  # another drive


def _field(table: Mapping[str, Mapping[str, Any]], name: str, field: str) -> Any:
    """``field`` of preset ``name``, own value first, then ``inherits`` in order."""

    def lookup(current: str, depth: int, chain: frozenset[str]) -> tuple[bool, Any]:
        if depth > _MAX_INHERIT_DEPTH or current in chain:
            raise _Unresolved
        preset = table.get(current)
        if preset is None:
            raise _Unresolved
        if field in preset:
            return True, preset[field]
        parents = preset.get("inherits", [])
        if isinstance(parents, str):
            parents = [parents]
        if not isinstance(parents, list) or not all(isinstance(p, str) for p in parents):
            raise _Unresolved
        for parent in parents:
            found, value = lookup(parent, depth + 1, chain | {current})
            if found:
                return True, value
        return False, None

    found, value = lookup(name, 0, frozenset())
    if not found or not isinstance(value, str) or not value:
        raise _Unresolved
    return value


def _workflow_configure(tables: Mapping[str, Mapping[str, Mapping[str, Any]]], name: str) -> str:
    workflow = tables["workflowPresets"].get(name)
    steps = workflow.get("steps") if workflow is not None else None
    if not isinstance(steps, list) or not steps or not isinstance(steps[0], dict):
        raise _Unresolved
    first = steps[0]
    configure = first.get("name")
    if first.get("type") != "configure" or not isinstance(configure, str) or not configure:
        raise _Unresolved
    return configure


def _binary_dir(
    tables: Mapping[str, Mapping[str, Mapping[str, Any]]], configure: str, source_dir: Path
) -> Path:
    raw = _field(tables["configurePresets"], configure, "binaryDir")
    if "\0" in raw:
        raise _Unresolved
    marked = raw.replace("${sourceDir}", "\0S").replace("${presetName}", "\0P")
    if "$" in marked:
        raise _Unresolved  # $env{}, ${sourceParentDir}, ...: not expanded, not guessed
    expanded = marked.replace("\0S", str(source_dir)).replace("\0P", configure)
    candidate = Path(expanded)
    return candidate if candidate.is_absolute() else source_dir / candidate


def _relative_inside(root: Path, target: Path) -> tuple[str | None, str | None]:
    """``(posix relative path, None)`` or ``(None, reason)``."""
    root_text = os.path.normpath(os.path.abspath(str(root)))
    target_text = os.path.normpath(os.path.abspath(str(target)))
    try:
        relative = os.path.relpath(target_text, root_text)
    except ValueError:
        return None, REASON_OUTSIDE  # another drive
    if relative == os.curdir:
        return None, REASON_ROOT
    parts = PurePath(relative).parts
    if not parts or os.path.isabs(relative) or parts[0] == os.pardir:
        return None, REASON_OUTSIDE
    if any(_is_git_metadata_name(part) for part in parts):
        return None, REASON_GIT_METADATA
    return "/".join(parts), None


def _is_git_metadata_name(part: str) -> bool:
    """Whether a component names ``.git`` as a Windows filesystem would read it.

    Win32 drops trailing dots and spaces, folds case, reads ``name::$STREAM``
    as ``name``, and may answer to an 8.3 short name (``GIT~1``) -- so
    ``.git.``, ``.git ``, ``.GIT`` and ``.git::$INDEX_ALLOCATION`` all count.
    """
    name = part.split(":", 1)[0].rstrip(" .").casefold()
    return name == ".git" or name.startswith("git~")


def link_component_reason(root: Path, relative: str) -> str | None:
    """``REASON_LINK`` when any existing component below ``root`` is a link."""
    from .build_lane import _is_link  # its owner; lazy, as the module docstring says

    current = os.path.normpath(os.path.abspath(str(root)))
    for part in relative.split("/"):
        current = os.path.join(current, part)
        try:
            if _is_link(Path(current)):
                return REASON_LINK
        except FileNotFoundError:
            return None  # nothing below a missing component exists yet
        except OSError:
            return REASON_LINK  # unreadable: never assumed plain
    real_root = os.path.normcase(os.path.realpath(str(root)))
    real_target = os.path.normcase(os.path.realpath(current))
    try:
        inside = os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        inside = False  # another drive
    if not inside or real_root == real_target:
        return REASON_LINK
    return None


def _covered(relative: str, allowed_writes: Iterable[str]) -> bool:
    from .worker_workspace import WorkspaceError, _matches

    patterns = [str(entry) for entry in allowed_writes]
    try:
        return all(
            _matches(f"{relative}/{probe}", patterns)
            for probe in (_PROBE, f"{_PROBE}/{_PROBE}")
        )
    except WorkspaceError:
        return False


def _git(root: Path, args: Sequence[str]) -> subprocess.CompletedProcess[bytes] | None:
    """Host git in ``root``, argv only, bounded; ``None`` when it cannot run.

    System/global config and fsmonitor are off: the candidate controls HOME
    and the worktree, never what runs here.  Every inherited ``GIT_*`` is
    dropped: ``GIT_LITERAL_PATHSPECS`` would turn the ls-files pathspec magic
    into a literal name that matches nothing (read as "nothing tracked"), and
    ``GIT_DIR`` / ``GIT_INDEX_FILE`` / ``GIT_WORK_TREE`` would answer for
    another repository or index.
    """
    git = shutil.which("git")
    if not git:
        return None
    env = {
        **{key: value for key, value in os.environ.items()
           if not key.upper().startswith("GIT_")},
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        return subprocess.run(
            [git, "-c", "core.fsmonitor=false", "-C", str(root), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
            shell=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def gitignored(root: Path, relative: str) -> bool | None:
    """Whether git ignores what lands beneath ``relative``; ``None`` if unknown.

    Dropping the global excludes can only turn an ignored dir into a refusal.
    """
    completed = _git(root, ["check-ignore", "-q", "--", f"{relative}/{_PROBE}"])
    if completed is None:
        return None
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    return None


def tracked_files(root: Path, relative: str) -> bool | None:
    """Whether the index tracks anything at or beneath ``relative``.

    ``check-ignore`` probes a synthetic untracked child, so an ignore rule says
    nothing about files already tracked there -- and a build writing over those
    would reach the candidate's changed-file set.  The pathspec is literal (a
    glob character in the dir name never matches vacuously) and case-folded
    (a case-insensitive tree may track ``Out/gnu`` for ``out/gnu``).
    """
    completed = _git(root, ["ls-files", "-z", "--", f":(literal,icase){relative}"])
    if completed is None or completed.returncode != 0:
        return None
    return bool(completed.stdout.strip(b"\0"))


def git_ignore_reason(root: Path, relative: str) -> str | None:
    """``None`` when git vouches that ``relative`` is ignored and tracks nothing."""
    ignored = gitignored(root, relative)
    if ignored is None:
        return REASON_IGNORE_UNVERIFIABLE
    if not ignored:
        return REASON_NOT_IGNORED
    tracked = tracked_files(root, relative)
    if tracked is None:
        return REASON_IGNORE_UNVERIFIABLE
    return REASON_TRACKED if tracked else None


def output_dir_denial(
    root: Path, target: Path | None, allowed_writes: Iterable[str]
) -> tuple[str | None, str | None]:
    """``(relative, reason)``: ``reason`` is ``None`` only when grantable."""
    if target is None:
        return None, REASON_UNRESOLVED
    relative, reason = _relative_inside(root, target)
    if relative is None:
        return None, reason
    reason = link_component_reason(root, relative)
    if reason is None and not _covered(relative, allowed_writes):
        reason = REASON_NOT_ALLOWED
    if reason is None:
        reason = git_ignore_reason(root, relative)
    return relative, reason


@dataclass(frozen=True)
class OutputDirDecision:
    """One build row's verdict; ``reason is None`` means grantable."""

    relative: str | None
    reason: str | None

    @property
    def granted(self) -> bool:
        return self.reason is None

    def receipt(self) -> dict[str, Any]:
        return {
            "path": self.relative,
            "granted": self.granted,
            "reason": None if self.granted else f"{RECEIPT_REASON_PREFIX}:{self.reason}",
        }

    def blocker(self) -> str:
        return f"{BLOCKER_KIND}:{self.relative or self.reason}"


def _plain_ctest_at_root(tokens: Sequence[str], root: str | Path, cwd: str | Path) -> bool:
    """A plain ``ctest`` (no ``--test-dir``, no ``--preset``) run in the worktree root."""
    args = [str(arg) for arg in tokens[1:]]
    return (
        _tool_name(str(tokens[0])) in _CTEST_NAMES
        and not _option_value(args, "--test-dir")
        and not _option_value(args, "--preset")
        and os.path.normcase(os.path.abspath(str(cwd)))
        == os.path.normcase(os.path.abspath(str(root)))
    )


def _source_anchor_denial(tokens: Sequence[str], root: Path, cwd: str | Path) -> str | None:
    """Why the dir a preset row reads presets from (``-S`` or ``cwd``) is not a
    plain dir of ``root``, else ``None``.  ``_load_presets`` confines includes
    to that anchor, so the anchor itself must not lead out of the worktree.
    A ctest preset row always reads them from ``cwd`` (its ``-S`` is a script);
    a ctest row without a preset (or with ``--test-dir``) reads none."""
    args = [str(arg) for arg in tokens[1:]]
    ctest = _tool_name(str(tokens[0])) in _CTEST_NAMES
    if ctest:
        if not _option_value(args, "--preset") or _option_value(args, "--test-dir"):
            return None
    elif _tool_name(str(tokens[0])) not in _CMAKE_NAMES or not (
        (args and args[0] == "--workflow") or _option_value(args, "--preset")
    ):
        return None
    base = os.path.abspath(str(cwd))
    source = None if ctest else _short_option(args, "-S")
    anchor = os.path.normpath(os.path.join(base, source)) if source else base
    try:
        relative = os.path.relpath(anchor, os.path.abspath(str(root)))
    except ValueError:
        return REASON_OUTSIDE  # another drive
    if relative == os.curdir:
        return None
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return REASON_OUTSIDE
    return link_component_reason(root, relative.replace(os.sep, "/"))


def validation_output_dir_decision(
    tokens: Sequence[str], *, root: Path, cwd: str | Path, allowed_writes: Iterable[str]
) -> OutputDirDecision | None:
    """``None`` for a row that writes no build tree; otherwise the verdict."""
    if not is_build_output_row(tokens, cwd=cwd) or _plain_ctest_at_root(tokens, root, cwd):
        return None
    anchor = _source_anchor_denial(tokens, Path(root), cwd)
    if anchor is not None:
        return OutputDirDecision(None, anchor)
    target, unresolved = _resolved(tokens, cwd)
    if target is None:
        return OutputDirDecision(None, unresolved or REASON_UNRESOLVED)
    relative, reason = output_dir_denial(Path(root), target, allowed_writes)
    return OutputDirDecision(relative, reason)


def appcontainer_output_dir_grant(
    argv: Sequence[str],
    *,
    worktree: Path,
    cwd: str | Path,
    allowed_writes: Iterable[str],
    home: Path | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """``(dir to grant modify, receipt)`` for the AppContainer validation lane.

    The host pre-creates the dir (the ACL primitive needs it to exist) and then
    re-checks every component, so a link planted in the meantime is refused.

    NF-2026-02670: a dir outside the worktree is still refused -- unless it
    lies strictly beneath ``home``, the request HOME the lane already owns for
    writing (``-B $HOME/build`` keeps the build out of the read-only tree).
    That dir gets the same pre-create, link check and revocable ``modify``
    grant, and its receipt carries ``scope`` :data:`SCOPE_REQUEST_HOME`.
    """
    decision = validation_output_dir_decision(
        argv, root=worktree, cwd=cwd, allowed_writes=allowed_writes
    )
    if decision is None:
        return None, None
    if decision.reason == REASON_OUTSIDE and home is not None:
        scoped = _request_home_output_dir(argv, Path(home), cwd)
        if scoped is not None:
            return scoped
    if decision.granted and decision.relative is not None:
        target = os.path.join(
            os.path.normpath(os.path.abspath(str(worktree))), *decision.relative.split("/")
        )
        reason = _precreated_reason(worktree, decision.relative, target)
        if reason is None:
            return target, decision.receipt()
        decision = OutputDirDecision(decision.relative, reason)
    return None, decision.receipt()


SCOPE_REQUEST_HOME = "request_home"


def _precreated_reason(root: Path, relative: str, target: str) -> str | None:
    """Create ``target`` (``root``/``relative``), then re-check it; ``None`` if usable."""
    try:
        os.makedirs(target, exist_ok=True)
        reason = link_component_reason(root, relative)
        if reason is None and not os.path.isdir(target):
            reason = REASON_CREATE_FAILED
    except OSError:
        reason = REASON_CREATE_FAILED
    return reason


def _request_home_output_dir(
    argv: Sequence[str], home: Path, cwd: str | Path
) -> tuple[str | None, dict[str, Any]] | None:
    """The grant and receipt for a build dir strictly beneath the request HOME.

    ``None`` when the dir is not strictly beneath it (HOME itself, or a ``..``
    walk out of it): the caller keeps its ``outside_worktree`` refusal.
    """
    target, _unresolved = _resolved(argv, cwd)
    if target is None:
        return None
    relative, reason = _relative_inside(home, target)
    if relative is None:
        return None
    absolute = os.path.join(os.path.normpath(os.path.abspath(str(home))), *relative.split("/"))
    if reason is None:
        reason = link_component_reason(home, relative)
    if reason is None:
        reason = _precreated_reason(home, relative, absolute)
    receipt = {
        "path": absolute,
        "granted": reason is None,
        "reason": None if reason is None else f"{RECEIPT_REASON_PREFIX}:{reason}",
        "scope": SCOPE_REQUEST_HOME,
    }
    return (absolute if reason is None else None), receipt


@dataclass(frozen=True)
class AppContainerOutputDirLane:
    """What ``worker_workspace._run_appcontainer_validation`` splices in for a row.

    ``grants`` (at most one revocable ``modify`` grant) goes right before the
    worktree's ``read_execute`` root grant -- like HOME, so the root's walk
    keeps it -- and is revoked with the launch.  :meth:`attach` hands the
    receipt to ``run_validations`` on the completed process, which merges
    ``appcontainer_record_fields`` into the row's validation record.  A row
    that writes no build tree gets no grant and no receipt.
    """

    grants: tuple[Any, ...] = ()
    receipt: dict[str, Any] | None = None

    def attach(self, completed: Any) -> Any:
        if self.receipt is not None:
            completed.appcontainer_record_fields = {"validation_output_dir": dict(self.receipt)}
        return completed


def appcontainer_output_dir_lane(
    argv: Sequence[str], *, workspace: Any, cwd: str | Path
) -> AppContainerOutputDirLane:
    """The lane's build-dir grant (if any) and receipt for ``argv``.

    ``workspace.allowed_writes`` absent reads as empty: no scope, no grant.  A
    row that writes no build tree never touches ``workspace`` at all.
    ``workspace.home`` (the request HOME) is the one place outside the worktree
    a build dir may be granted.
    """
    if not is_build_output_row(argv, cwd=cwd):
        return AppContainerOutputDirLane()
    from .windows_appcontainer import ContainerGrant

    home = getattr(workspace, "home", None)
    target, receipt = appcontainer_output_dir_grant(
        argv, worktree=Path(workspace.path), cwd=cwd,
        allowed_writes=getattr(workspace, "allowed_writes", ()),
        home=Path(home) if home else None,
    )
    grants = (ContainerGrant(target, "modify"),) if target else ()
    return AppContainerOutputDirLane(grants, receipt)


# ---------------------------------------------------------------------------
# NF-2026-02670: which generator a row builds with, and what its cache names
# ---------------------------------------------------------------------------

CMAKE_CACHE_NAME = "CMakeCache.txt"
_MAX_CMAKE_CACHE_BYTES = 8 << 20
_CTEST_NAMES = frozenset({"ctest"})
# ninja invocations that run no build edge, so never open its subprocess pipe.
_NINJA_NON_BUILD = frozenset({"--version", "-h", "--help", "-t"})


def cmake_cache_entries(build_dir: str | Path | None, names: Iterable[str]) -> dict[str, str]:
    """``{NAME: value}`` for ``names`` in ``<build_dir>/CMakeCache.txt``.

    Bounded and read-only.  An absent, oversized or unreadable cache answers
    ``{}``: the caller then decides from argv alone, never from a guess.
    """
    if build_dir is None:
        return {}
    wanted = set(names)
    path = Path(build_dir) / CMAKE_CACHE_NAME
    try:
        if not path.is_file() or path.stat().st_size > _MAX_CMAKE_CACHE_BYTES:
            return {}
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    found: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith(("#", "//")):
            continue
        key, separator, value = line.partition("=")
        name = key.split(":", 1)[0].strip()
        if separator and name in wanted and name not in found:
            found[name] = value.strip()
    return found


def row_build_dir(tokens: Sequence[str], *, cwd: str | Path) -> Path | None:
    """The build tree a cmake row writes or a ctest row reads, else ``None``.

    ctest reads ``--test-dir <dir>`` (relative to ``cwd``), else the binaryDir
    of the ``--preset`` test preset's configure preset (``None`` when that
    cannot be pinned down: never a guess), else ``cwd`` itself.
    """
    if not tokens:
        return None
    if _tool_name(str(tokens[0])) in _CTEST_NAMES:
        base = Path(os.path.abspath(str(cwd)))
        args = [str(arg) for arg in tokens[1:]]
        chosen = _option_value(args, "--test-dir")
        if chosen:
            return _normalised(base / chosen)
        if _option_value(args, "--preset"):
            return _resolved(tokens, cwd)[0]
        return base
    return _resolved(tokens, cwd)[0]


def _preset_generator(args: Sequence[str], base: Path) -> str | None:
    try:
        chosen = _configure_preset(args, base)
        if chosen is None:
            return None
        tables, configure, _source = chosen
        return str(_field(tables["configurePresets"], configure, "generator"))
    except _Unresolved:
        return None


def selected_generator(
    tokens: Sequence[str], *, cwd: str | Path, env: Mapping[str, str]
) -> tuple[str, str] | None:
    """``(generator, selected_by)`` a cmake or ninja row builds with, else ``None``.

    ``selected_by`` names the source, in CMake's own precedence: ``argv``
    (``-G``), ``cmake_cache`` (the build tree's cached ``CMAKE_GENERATOR``),
    ``preset`` (the configure preset's ``generator``), ``env``
    (``CMAKE_GENERATOR``; never for ``--build``, which only reads the cache).
    A ``ninja`` head that runs a build is ``("Ninja", "ninja")``.  A row that
    writes no build tree, or a selection this module cannot see, is ``None``.
    """
    if not tokens:
        return None
    tool, args = _tool_name(str(tokens[0])), [str(arg) for arg in tokens[1:]]
    if tool in _NINJA_NAMES:
        return None if any(arg in _NINJA_NON_BUILD for arg in args) else ("Ninja", "ninja")
    if tool not in _CMAKE_NAMES or not is_build_output_row(tokens):
        return None
    if args[0] not in ("--build", "--workflow"):
        explicit = _short_option(args, "-G")
        if explicit:
            return explicit, "argv"
    cached = cmake_cache_entries(_resolved(tokens, cwd)[0], ("CMAKE_GENERATOR",))
    if cached.get("CMAKE_GENERATOR"):
        return cached["CMAKE_GENERATOR"], "cmake_cache"
    preset = _preset_generator(args, Path(os.path.abspath(str(cwd))))
    if preset:
        return preset, "preset"
    if args[0] == "--build":
        return None
    value = next(
        (str(text) for key, text in env.items() if key.upper() == "CMAKE_GENERATOR"), ""
    ).strip()
    return (value, "env") if value else None
