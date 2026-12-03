"""NF-2026-01108: leading ``NAME=VALUE`` assignments in one validation row.

A validation row stays a plain string. A row may start with POSIX-style
assignments -- ``QT_QPA_PLATFORM=offscreen LANG=C.UTF-8 python -m pytest ...``
-- that are applied on top of the sanitized lane environment for that row
only, and stripped before executable resolution so argv[0] is always the real
command. Because the environment lives in the row string itself, every digest
or reuse key that already hashes the row (validation input digest, worker
validation reuse, accept reuse) covers it without a new key.

This module is the ONE parser for that prefix. Task creation
(``task_scope_contract``), the worker validation lane and its in-sandbox
resolver (``worker_workspace``), the host validation stage and the pytest
segment classifier (``validation_runner``) all call it; it imports no other
``aiworkhub`` module at import time (only ``platform_io`` lazily), so every one
of them can. The lane-facing helpers below re-raise a refusal as the caller's
own error type so ``worker_workspace`` keeps one-line call sites.

Rules
-----
* A name must match ``^[A-Z][A-Z0-9_]*$``.
* A denied name is refused first, whatever the allowlist says: anything
  containing TOKEN, SECRET, KEY, PASSWORD, CREDENTIAL or AUTH, the
  ``AIWORKHUB_``/``LD_``/``DYLD_`` prefixes, PYTHONPATH, HOME and USERPROFILE.
* A path-valued loader variable (any name but PATH ending in ``_PATH``/``_PATHS``,
  e.g. ``QT_PLUGIN_PATH``) or native-library name (ending in ``_DLL``, e.g.
  ``QT_OPENGL_DLL``) is refused by name, although ``QT_*`` is allowlisted.
* Otherwise the name must match :data:`ALLOWED_NAME_PATTERNS`.
* ``PATH`` is special: only ``PATH+=<dir>`` is accepted. It PREPENDS one
  directory that must resolve under the workspace (a relative directory) or
  under a card ``read_roots`` entry (an absolute directory). ``PATH=`` never
  replaces PATH, and ``NAME+=`` is refused for every other name.
* The pre-existing bounded lane channel (``PYTHONPATH=``/``TMPDIR=``, see
  ``worker_workspace._parse_validation_command_with_env``) is passed in as
  ``legacy_names`` by the lane and keeps its exact old semantics: one legacy
  assignment, alone. Task creation passes only :data:`CREATION_LEGACY_NAMES`,
  so a NEW card cannot declare a denied PYTHONPATH.
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA_ID = "aiworkhub.validation_row_env.v1"

# A leading ``NAME=VALUE`` or ``NAME+=VALUE`` token. Deliberately wider than
# :data:`NAME_RE` so a lower-case or otherwise invalid name is recognised as an
# assignment and refused by name, never passed on as argv[0].
ASSIGNMENT_TOKEN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")

PATH_NAME = "PATH"
APPEND_OPERATOR = "+="
ASSIGN_OPERATOR = "="

ALLOWED_NAME_PATTERNS: tuple[str, ...] = (
    "QT_*",
    "LANG",
    "LANGUAGE",
    "LC_*",
    "TZ",
    "NO_COLOR",
    "FORCE_COLOR",
    "CI",
    "PYTHONHASHSEED",
    "PYTHONUTF8",
    # Headless/offscreen toolkit switches.
    "*_OFFSCREEN",
    "MPLBACKEND",
    "SDL_VIDEODRIVER",
    "SDL_AUDIODRIVER",
)
DENIED_NAME_SUBSTRINGS: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "KEY",
    "PASSWORD",
    "CREDENTIAL",
    "AUTH",
)
DENIED_NAME_PREFIXES: tuple[str, ...] = ("AIWORKHUB_", "LD_", "DYLD_")
DENIED_NAMES = frozenset({"PYTHONPATH", "HOME", "USERPROFILE"})

# The lane's pre-existing bounded channel (PYTHONPATH components, TMPDIR=/dev/shm).
LANE_LEGACY_NAMES = frozenset({"PYTHONPATH", "TMPDIR"})
# Task creation keeps only the legacy names that are not denied by this policy.
CREATION_LEGACY_NAMES = frozenset(LANE_LEGACY_NAMES - DENIED_NAMES)

MAX_ASSIGNMENTS = 16
MAX_VALUE_CHARS = 1024
_REPORTED_CHARS = 120

NOT_SUPPORTED = "validation_env_assignment_not_supported"
MULTIPLE_NOT_SUPPORTED = "validation_env_assignment_multiple_not_supported"
WITHOUT_EXECUTABLE = "validation_env_assignment_without_executable"
LIMIT_EXCEEDED = "validation_env_assignment_limit_exceeded"
VALUE_FORBIDDEN = "validation_env_assignment_value_forbidden"
PATH_DIR_INVALID = "validation_env_assignment_path_dir_invalid"
PATH_OUTSIDE_ROOTS = "validation_env_assignment_path_outside_roots"
SPLIT_FORBIDDEN = "validation_env_assignment_split_forbidden"
# Path-valued loader variables (QT_PLUGIN_PATH, QT_QPA_PLATFORM_PLUGIN_PATH, ...)
# and native-library names (QT_OPENGL_DLL): refused by name; only ``PATH+=``
# carries a (containment-checked) directory.
PATH_VALUED_SUFFIXES: tuple[str, ...] = ("_PATH", "_PATHS", "_DLL")
PATH_VALUED_REFUSAL = "path_valued_forbidden"

_VALUE_FORBIDDEN_CHARS = frozenset("\x00\n\r")
_PATH_DIR_FORBIDDEN_CHARS = frozenset("\x00\n\r\t;$%`*?\"'<>|")
_DRIVE_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")


class RowEnvError(ValueError):
    """A refused row assignment; ``reason`` is the structured cause, ``name`` the variable."""

    def __init__(self, reason: str, name: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.name = name


@dataclass(frozen=True)
class RowEnv:
    """The parsed assignments of one row, in declared order."""

    assignments: tuple[tuple[str, str], ...] = ()
    path_prepend: tuple[str, ...] = ()
    legacy: Mapping[str, str] = field(default_factory=dict)

    @property
    def applied(self) -> bool:
        return bool(self.assignments or self.path_prepend)

    @property
    def names(self) -> tuple[str, ...]:
        names = tuple(name for name, _value in self.assignments)
        return names + ((PATH_NAME,) if self.path_prepend else ())

    def tokens(self) -> list[str]:
        """The non-legacy assignments re-spelled as leading argv tokens."""

        return [f"{name}{ASSIGN_OPERATOR}{value}" for name, value in self.assignments] + [
            f"{PATH_NAME}{APPEND_OPERATOR}{directory}" for directory in self.path_prepend
        ]

    def receipt(self) -> dict[str, object] | None:
        """Row-receipt evidence: applied names, values of allowlisted non-PATH vars."""

        if not self.applied:
            return None
        return {
            "schema_id": SCHEMA_ID,
            "names": list(self.names),
            "values": {name: value for name, value in self.assignments},
            "path_prepend": list(self.path_prepend),
        }


EMPTY_ROW_ENV = RowEnv()


def _reported(text: str) -> str:
    return text[:_REPORTED_CHARS]


def name_denied(name: str) -> bool:
    return (
        name in DENIED_NAMES
        or name.startswith(DENIED_NAME_PREFIXES)
        or any(part in name for part in DENIED_NAME_SUBSTRINGS)
    )


def name_allowlisted(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ALLOWED_NAME_PATTERNS)


def name_path_valued(name: str) -> bool:
    """A path-valued variable other than ``PATH`` itself (``QT_PLUGIN_PATH`` ...).

    Such a name can point a toolkit's native-plugin loader at any directory
    while its value is only length/NUL/CR/LF checked, so it is refused outright
    instead of being admitted by a wide allowlist pattern such as ``QT_*``.
    """

    return name != PATH_NAME and name.endswith(PATH_VALUED_SUFFIXES)


def name_refusal(name: str, operator: str = ASSIGN_OPERATOR) -> str | None:
    """Why ``name`` (with ``operator``) is refused, or ``None`` when it is accepted.

    Order is fixed: name grammar, then the denylist (so ``QT_AUTH_TOKEN`` is
    denied although ``QT_*`` is allowlisted), then PATH, then path-valued
    loader variables (so ``QT_PLUGIN_PATH`` is refused although ``QT_*`` is
    allowlisted), then the allowlist.
    """

    if not NAME_RE.match(name):
        return "invalid_name"
    if name_denied(name):
        return "denied"
    if name == PATH_NAME:
        return None if operator == APPEND_OPERATOR else "path_replace_forbidden"
    if operator != ASSIGN_OPERATOR:
        return "append_only_path"
    if name_path_valued(name):
        return PATH_VALUED_REFUSAL
    if not name_allowlisted(name):
        return "not_allowlisted"
    return None


def is_absolute_dir(value: str) -> bool:
    return value.startswith(("/", "\\")) or _DRIVE_ABSOLUTE_RE.match(value) is not None


def _normalized(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _within(candidate: str, root: str) -> bool:
    child, parent = _normalized(candidate), _normalized(root)
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def _checked_value(name: str, value: str) -> str:
    if len(value) > MAX_VALUE_CHARS or any(ch in _VALUE_FORBIDDEN_CHARS for ch in value):
        raise RowEnvError(f"{VALUE_FORBIDDEN}:{name}", name)
    return value


def _checked_path_dir(value: str, read_roots: Sequence[str] | None) -> str:
    """Lexically validate one ``PATH+=`` directory; relative ones come back posix-normalized.

    ``read_roots=None`` defers the absolute-directory containment check to
    :func:`resolve_path_prepend` (argv-only callers never apply the env).
    """

    if (
        not value
        or len(value) > MAX_VALUE_CHARS
        or value.startswith("~")
        or any(ch in _PATH_DIR_FORBIDDEN_CHARS for ch in value)
    ):
        raise RowEnvError(f"{PATH_DIR_INVALID}:{_reported(value)}", PATH_NAME)
    if is_absolute_dir(value):
        if ":" in value[2:] or (":" in value[:2] and not _DRIVE_ABSOLUTE_RE.match(value)):
            raise RowEnvError(f"{PATH_DIR_INVALID}:{_reported(value)}", PATH_NAME)
        if read_roots is not None and not any(
            _within(value, root) for root in read_roots if isinstance(root, str) and root
        ):
            raise RowEnvError(f"{PATH_OUTSIDE_ROOTS}:{_reported(value)}", PATH_NAME)
        return value
    if ":" in value:
        raise RowEnvError(f"{PATH_DIR_INVALID}:{_reported(value)}", PATH_NAME)
    segments = [segment for segment in value.replace("\\", "/").split("/") if segment != "."]
    while segments and segments[-1] == "":
        segments.pop()
    if any(segment in ("", "..") for segment in segments):
        raise RowEnvError(f"{PATH_OUTSIDE_ROOTS}:{_reported(value)}", PATH_NAME)
    return "/".join(segments) or "."


def split_leading_assignments(
    argv: Sequence[str],
    *,
    legacy_names: Iterable[str] = frozenset(),
    read_roots: Sequence[str] | None = None,
) -> tuple[RowEnv, list[str]]:
    """Strip and validate every leading assignment of ``argv``.

    Returns ``(row_env, rest)`` where ``rest[0]`` is the real command. Raises
    :class:`RowEnvError` naming the refused variable.
    """

    tokens = list(argv)
    raw: list[tuple[str, str, str]] = []
    while tokens:
        match = ASSIGNMENT_TOKEN_RE.match(tokens[0])
        if match is None:
            break
        raw.append((match.group(1), match.group(2), match.group(3)))
        tokens.pop(0)
        if len(raw) > MAX_ASSIGNMENTS:
            raise RowEnvError(f"{LIMIT_EXCEEDED}:{MAX_ASSIGNMENTS}")
    if not raw:
        return EMPTY_ROW_ENV, tokens
    if not tokens:
        raise RowEnvError(WITHOUT_EXECUTABLE, raw[0][0])
    legacy_set = frozenset(legacy_names)
    legacy_present = [name for name, op, _ in raw if op == ASSIGN_OPERATOR and name in legacy_set]
    if legacy_present and len(raw) > 1:
        # The legacy lane channel keeps its exact old contract: one assignment, alone.
        raise RowEnvError(f"{MULTIPLE_NOT_SUPPORTED}:{legacy_present[0]}", legacy_present[0])
    legacy: dict[str, str] = {}
    assignments: list[tuple[str, str]] = []
    path_prepend: list[str] = []
    seen: set[str] = set()
    for name, operator, value in raw:
        if operator == ASSIGN_OPERATOR and name in legacy_set:
            legacy[name] = value
            continue
        refusal = name_refusal(name, operator)
        if refusal is not None:
            raise RowEnvError(f"{NOT_SUPPORTED}:{_reported(name)}:{refusal}", name)
        if name == PATH_NAME:
            path_prepend.append(_checked_path_dir(value, read_roots))
            continue
        if name in seen:
            raise RowEnvError(f"{MULTIPLE_NOT_SUPPORTED}:{name}", name)
        seen.add(name)
        assignments.append((name, _checked_value(name, value)))
    return RowEnv(tuple(assignments), tuple(path_prepend), legacy), tokens


def strip_leading_assignments(tokens: Sequence[str]) -> list[str]:
    """Classification-only view: drop leading assignment tokens without validating them."""

    index = 0
    while index < len(tokens) and ASSIGNMENT_TOKEN_RE.match(tokens[index]):
        index += 1
    return list(tokens[index:])


def resolve_path_prepend(
    row_env: RowEnv,
    *,
    workspace_root: Path,
    read_roots: Sequence[str] = (),
    alias_root: str | None = None,
) -> list[str]:
    """Resolve every ``PATH+=`` directory; refuse one that escapes its root.

    A relative directory must resolve (symlinks followed) beneath
    ``workspace_root``; ``alias_root`` re-roots it where the sandbox mounts the
    workspace at another path. An absolute one must resolve beneath one of
    ``read_roots``.
    """

    root = Path(workspace_root).resolve()
    resolved: list[str] = []
    for raw in row_env.path_prepend:
        if is_absolute_dir(raw):
            target = Path(raw).resolve()
            if not any(
                _within(str(target), str(Path(item).resolve()))
                for item in read_roots
                if isinstance(item, str) and item
            ):
                raise RowEnvError(f"{PATH_OUTSIDE_ROOTS}:{_reported(raw)}", PATH_NAME)
            resolved.append(str(target))
            continue
        target = (root / raw).resolve()
        if not _within(str(target), str(root)):
            raise RowEnvError(f"{PATH_OUTSIDE_ROOTS}:{_reported(raw)}", PATH_NAME)
        if alias_root is None:
            resolved.append(str(target))
        else:
            relative = target.relative_to(root).as_posix()
            resolved.append(alias_root if relative == "." else f"{alias_root}/{relative}")
    return resolved


def apply_row_env(
    env: dict[str, str], row_env: RowEnv, path_dirs: Sequence[str] = ()
) -> dict[str, str]:
    """Overlay one row's assignments on ``env`` in place; PATH is only ever prepended."""

    from . import platform_io

    for name, value in row_env.assignments:
        env[name] = value
    if path_dirs:
        key = PATH_NAME
        if platform_io.is_windows():  # Windows environment names are case-insensitive (``Path``).
            key = next((item for item in env if item.upper() == PATH_NAME), PATH_NAME)
        existing = env.get(key, "")
        env[key] = os.pathsep.join([*path_dirs, *([existing] if existing else [])])
    return env


# ---------------------------------------------------------------------------
# Lane-facing helpers. ``error`` is the caller's exception type (for example
# ``worker_workspace.WorkspaceError``); a refusal is re-raised as ``error(reason)``
# whose ``__cause__`` is the :class:`RowEnvError` naming the variable.
# ---------------------------------------------------------------------------


def split_or_raise(
    argv: Sequence[str],
    error: Callable[[str], Exception],
    *,
    read_roots: Sequence[str] | None = None,
    legacy_names: Iterable[str] | None = None,
) -> tuple[RowEnv, list[str]]:
    """:func:`split_leading_assignments` with the lane's legacy names by default."""

    try:
        return split_leading_assignments(
            argv,
            legacy_names=LANE_LEGACY_NAMES if legacy_names is None else legacy_names,
            read_roots=read_roots,
        )
    except RowEnvError as exc:
        raise error(exc.reason) from exc


def split_around_cwd(
    argv: Sequence[str],
    split_cwd: Callable[[list[str]], tuple[str | None, list[str]]],
    error: Callable[[str], Exception],
    *,
    read_roots: Sequence[str] | None = None,
    legacy_names: Iterable[str] | None = None,
) -> tuple[RowEnv, str | None, list[str]]:
    """Split assignments before OR right after a ``cd DIR &&`` prefix -- never both.

    ``PYTHONPATH=. cd sub && python3 ...`` and ``cd sub && QT_QPA_PLATFORM=offscreen
    python3 ...`` both strip every assignment before argv[0]; assignments on both
    sides are refused with :data:`SPLIT_FORBIDDEN`. Returns ``(row_env, cd_relative, rest)``.
    """

    env, rest = split_or_raise(argv, error, read_roots=read_roots, legacy_names=legacy_names)
    cd_relative, rest = split_cwd(rest)
    if cd_relative is not None:
        after, rest = split_or_raise(rest, error, read_roots=read_roots, legacy_names=legacy_names)
        if after.legacy or after.applied:
            if env.legacy or env.applied:
                name = next(iter((*after.legacy, *after.names)), "")
                cause = RowEnvError(SPLIT_FORBIDDEN, name)
                raise error(cause.reason) from cause
            env = after
    return env, cd_relative, rest


def lane_read_roots(workspace: object, card: object = None) -> tuple[str, ...]:
    """The workspace's and the card's ``read_roots`` as strings, for ``PATH+=`` containment."""

    card_roots = card.get("read_roots") if isinstance(card, Mapping) else None
    items = (*(getattr(workspace, "read_roots", None) or ()), *(card_roots or ()))
    return tuple(str(item) for item in items if isinstance(item, (str, os.PathLike)))


def resolved_overlay(
    row_env: RowEnv,
    error: Callable[[str], Exception],
    *,
    workspace_root: Path,
    read_roots: Sequence[str] = (),
    alias_root: str | None = None,
) -> dict[str, object] | None:
    """One row's resolved env overlay, ``None`` when the row sets nothing.

    ``{"assignments": {NAME: VALUE}, "path_dirs": [resolved dir, ...]}``: the
    exact input :func:`apply_resolved_overlay` (and so :func:`apply_for_workspace`)
    lays over a sanitized env. A lane that builds its child env elsewhere (the
    worker's in-sandbox advisory run) carries this value instead of re-deriving it.
    """

    if not row_env.applied:
        return None
    try:
        path_dirs = resolve_path_prepend(
            row_env, workspace_root=workspace_root, read_roots=read_roots, alias_root=alias_root
        )
    except RowEnvError as exc:
        raise error(exc.reason) from exc
    return {"assignments": dict(row_env.assignments), "path_dirs": list(path_dirs)}


def apply_resolved_overlay(
    env: dict[str, str], overlay: Mapping[str, object] | None
) -> dict[str, str]:
    """Lay a :func:`resolved_overlay` value over ``env`` in place; PATH is only prepended."""

    if not overlay:
        return env
    assignments = overlay.get("assignments")
    path_dirs = overlay.get("path_dirs")
    pairs = tuple(
        (str(name), str(value))
        for name, value in (assignments.items() if isinstance(assignments, Mapping) else ())
    )
    dirs = [str(item) for item in path_dirs] if isinstance(path_dirs, (list, tuple)) else []
    return apply_row_env(env, RowEnv(pairs), dirs)


def apply_for_workspace(
    env: dict[str, str],
    row_env: RowEnv,
    error: Callable[[str], Exception],
    *,
    workspace_root: Path,
    read_roots: Sequence[str] = (),
    alias_root: str | None = None,
) -> dict[str, str]:
    """Overlay one row's assignments on its sanitized lane env (that row only).

    ``PATH+=`` directories are resolved (symlinks followed) beneath the
    workspace -- re-rooted at ``alias_root`` where the sandbox mounts it --
    or beneath a ``read_roots`` entry, then PREPENDED; PATH is never replaced.
    """

    overlay = resolved_overlay(
        row_env, error, workspace_root=workspace_root, read_roots=read_roots, alias_root=alias_root
    )
    return apply_resolved_overlay(env, overlay)
