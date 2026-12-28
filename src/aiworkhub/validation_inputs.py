"""Repository-level declaration of gitignored validation inputs (NF-2026-01396).

A tracked ``.aiworkhub/validation_inputs.json`` names globs of gitignored
canonical files (for example test fixtures) that every worker and combined
validation workspace must hydrate without a per-card declaration.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path, PureWindowsPath
from threading import Lock
from typing import Any

from .platform_io import atomic_replace

SCHEMA_ID = "aiworkhub.validation_inputs.v1"
CONFIG_RELATIVE_PATH = ".aiworkhub/validation_inputs.json"
_MAX_CONFIG_BYTES = 1 << 20
_MAX_NATIVE_EXCLUDE = 256

# NF-2026-03289: gitignored files a failed row names, hydrated once and remembered.
LEARNED_SCHEMA_ID = "aiworkhub.validation_inputs_learned.v1"
LEARNED_RELATIVE_PATH = ".aiworkhub/runtime/validation_inputs_learned.json"
MAX_LEARNED_PATHS = 256
MAX_HYDRATED_FILES = 32
MAX_HYDRATED_BYTES = 256 << 20
_MAX_SCANNED_TOKENS = 512
_MAX_TOKEN_CHARS = 1024
_LEARNED_LOCK = Lock()
_QUOTED_RE = re.compile(r"""(["'])([^"'\r\n]{1,1024}?)\1""")
_BARE_RE = re.compile(r"""[^\s"'<>|*?,;()\[\]{}=]+""")
_LINE_SUFFIX_RE = re.compile(r"(?::\d+)+:?$")
# A gitignored file below one of these is a build output, never an input to carry.
_BUILD_OUTPUT_DIR_NAMES = frozenset({"bin", "build", "debug", "obj", "out", "release", "target"})


def repo_validation_input_paths(source_root: Path) -> list[str]:
    """Return the files every workspace must hydrate, deduplicated.

    That is the files ``.aiworkhub/validation_inputs.json`` declares
    (dot-prefixed matches skipped; a malformed config still raises), then the
    learned files (NF-2026-03289: ``remember_inputs``; only those still regular
    files of the repository, an unreadable or malformed learned file adds
    nothing and never raises), then the project tool library
    (``project_tools.library_paths``), which is included even when the config
    file is absent. A library failure adds nothing and never raises.
    """
    declared = _declared_input_paths(source_root)
    learned = _learned_input_paths(source_root)
    try:
        from . import project_tools

        library = project_tools.library_paths(source_root)
    except Exception:  # noqa: BLE001 - the tool library is an optional extra
        library = []
    return list(dict.fromkeys([*declared, *learned, *library]))


def native_exclude_patterns(source_root: Path) -> list[str]:
    """Return the ``native_exclude`` globs of the repository config (NF-2026-03206).

    ``[]`` when the config file or the key is absent.  Tracked files matching a
    glob are left out of the whole-tree native build seed only; a file the card
    itself names is still seeded.  A malformed value is refused by name.
    """
    from . import worker_workspace as _ww

    payload = _read_config(source_root)
    if payload is None or "native_exclude" not in payload:
        return []
    exclude = payload["native_exclude"]
    if not isinstance(exclude, list):
        raise _ww.WorkspaceError("validation_inputs_native_exclude_not_list")
    if len(exclude) > _MAX_NATIVE_EXCLUDE:
        raise _ww.WorkspaceError(
            f"validation_inputs_native_exclude_too_many:{_MAX_NATIVE_EXCLUDE}"
        )
    return _checked_patterns(exclude)


def _read_config(source_root: Path) -> dict[str, object] | None:
    """Return the checked config payload, or ``None`` when the file is absent."""
    from . import worker_workspace as _ww

    config = source_root / CONFIG_RELATIVE_PATH
    if config.is_symlink():
        raise _ww.WorkspaceError("validation_inputs_symlink_refused")
    if not config.is_file():
        return None
    try:
        if config.stat().st_size > _MAX_CONFIG_BYTES:
            raise _ww.WorkspaceError("validation_inputs_too_large")
        payload = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _ww.WorkspaceError(f"validation_inputs_malformed:{exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_id") != SCHEMA_ID:
        raise _ww.WorkspaceError("validation_inputs_schema_id_invalid")
    return payload


def _checked_patterns(entries: list[object]) -> list[str]:
    """Return the entries as repo-relative patterns, refusing any bad entry."""
    from . import worker_workspace as _ww

    patterns: list[str] = []
    for entry in entries:
        if not isinstance(entry, str):
            raise _ww.WorkspaceError("validation_inputs_entry_not_str")
        if PureWindowsPath(entry).is_absolute() or PureWindowsPath(entry).drive:
            raise _ww.WorkspaceError(f"validation_inputs_absolute_pattern:{entry}")
        pattern = _ww._relative_repo_path(entry)  # rejects absolute, empty and ``..``
        if _ww._is_private_repository_path(pattern):
            raise _ww.WorkspaceError(f"validation_inputs_private_pattern:{entry}")
        patterns.append(pattern)
    return patterns


def _declared_input_paths(source_root: Path) -> list[str]:
    """Return the files the repository declares, dot-prefixed matches skipped."""
    from . import worker_workspace as _ww

    payload = _read_config(source_root)
    if payload is None:
        return []
    include = payload.get("include")
    if not isinstance(include, list):
        raise _ww.WorkspaceError("validation_inputs_include_not_list")
    if len(include) > _ww.MAX_SEED_FILES:
        raise _ww.seed_file_limit_error(
            len(include),
            source="validation inputs",
            entry=CONFIG_RELATIVE_PATH,
            files=(item for item in include if isinstance(item, str)),
        )
    patterns = _checked_patterns(include)
    root = source_root.resolve()
    paths: list[str] = []
    for relative in _ww._expand_declared(source_root, patterns):
        # A dotfile under a declared tree (.gitkeep, .DS_Store) is private
        # state and never hydrated; refusing it instead would abort every
        # workspace this repository creates.
        if _ww._is_private_repository_path(relative):
            continue
        try:
            target = (source_root / relative).resolve().relative_to(root)
        except ValueError as exc:
            raise _ww.WorkspaceError(
                f"validation_inputs_escapes_repo:{relative}"
            ) from exc
        # An in-repo symlink can still point at private state (.git, .env).
        if _ww._is_private_repository_path(target.as_posix()):
            raise _ww.WorkspaceError(f"validation_inputs_private_target:{relative}")
        paths.append(relative)
    return paths


# --- NF-2026-03289: gitignored inputs a failed validation row names ---------


def union2_worktree_tail(recorded: str) -> tuple[str, ...] | None:
    """Return the ``<tail>`` of a ``union2_<id>/worktree/<tail>`` path, else ``None``.

    The sandbox may show the combined tree under another drive; the first
    ``union2_*`` segment followed by ``worktree`` names it.  An empty tail or one
    holding ``..``, a drive or a root is refused.
    """
    parts = PureWindowsPath(recorded).parts
    for index in range(len(parts) - 1):
        if (
            parts[index].lower().startswith("union2_")
            and parts[index + 1].lower() == "worktree"
        ):
            rest = parts[index + 2 :]
            if not rest or any(
                part == ".."
                or PureWindowsPath(part).drive
                or PureWindowsPath(part).root
                for part in rest
            ):
                return None
            return tuple(rest)
    return None


def _path_tokens(text: str) -> list[str]:
    """Quoted and bare path-like tokens of ``text``, bounded and in first-seen order."""
    found: dict[str, None] = {}
    for match in _QUOTED_RE.finditer(text):
        found.setdefault(match.group(2), None)
    for match in _BARE_RE.finditer(text):
        found.setdefault(match.group(0), None)
    cleaned: dict[str, None] = {}
    for token in found:
        token = _LINE_SUFFIX_RE.sub("", token.strip()).rstrip(".,:;")
        if token and "\x00" not in token and len(token) <= _MAX_TOKEN_CHARS:
            cleaned.setdefault(token, None)
        if len(cleaned) >= _MAX_SCANNED_TOKENS:
            break
    return list(cleaned)


def _tree_relative_candidate(tree: Path, token: str) -> str | None:
    """``token`` as a tree-relative path: under ``tree``, a union2 path or relative."""
    from . import worker_materialize

    relative = worker_materialize._tree_relative(tree, token)
    if relative is None:
        tail = union2_worktree_tail(token)
        if tail is not None:
            relative = worker_materialize._tree_relative(tree, "/".join(tail))
    return relative


def _hydration_row(row: object) -> bool:
    """A failed, started, not-timed-out row: the only rows whose output is read."""
    from . import validation_runner

    if not isinstance(row, Mapping):
        return False
    returncode = row.get("returncode")
    return (
        not isinstance(returncode, bool)
        and isinstance(returncode, int)
        and not row.get("timed_out")
        and not row.get("launch_error")
        and validation_runner._is_failing_row(row)
    )


def _git_ignored(repo: Path, relatives: list[str]) -> set[str]:
    """The paths of ``relatives`` git ignores; an unusable answer is the empty set."""
    from . import worker_workspace as _ww

    result = _ww._run(
        ["git", "check-ignore", "-z", "--stdin"],
        cwd=repo,
        timeout=_ww.WORKTREE_CREATE_TIMEOUT_SECONDS,
        phase="workspace_provision",
        input_text="\0".join(relatives) + "\0",
    )
    if result.returncode not in (0, 1):
        return set()
    return {entry for entry in str(result.stdout or "").split("\0") if entry}


def _in_build_output(repo: Path, relative: str) -> bool:
    """Whether ``relative`` lies in a directory a build writes.

    A built file is an output: every card's build rewrites it, so a seeded copy
    turns into candidate delta and the build directory loses its sandbox grant.
    A directory strictly below ``repo`` counts by its name or by the marker a
    build system leaves in it (a CMake build tree, a ``CACHEDIR.TAG``).
    """
    from . import cachedir_tag, worker_workspace_appcontainer_cmake as _cmake

    directories = relative.split("/")[:-1]
    if not _BUILD_OUTPUT_DIR_NAMES.isdisjoint(part.casefold() for part in directories):
        return True
    return cachedir_tag.in_tagged_cache_dir(repo, relative, {}) or any(
        _cmake._is_cmake_build_tree(repo.joinpath(*directories[: depth + 1]))
        for depth in range(len(directories))
    )


def _hydratable_size(repo: Path, relative: str) -> int | None:
    """Size of a repo file the tree may be given, or ``None`` when it may not."""
    from . import worker_materialize, worker_workspace as _ww

    try:
        if _ww._is_private_repository_path(relative) or _in_build_output(repo, relative):
            return None
        if not worker_materialize.materialize_overlay_seedable(repo, relative):
            return None
        return int((repo / relative).stat().st_size)
    except (OSError, _ww.WorkspaceError):
        return None


def missing_ignored_inputs(
    repo: str | os.PathLike[str],
    tree: str | os.PathLike[str],
    rows: Sequence[Mapping[str, object]],
) -> list[str]:
    """Gitignored canonical files the failed rows name and ``tree`` lacks.

    Only failed, started, not-timed-out rows are read, through the validation
    runner's own scan text.  A token counts as an absolute path under ``tree``, a
    ``union2_<id>/worktree/<tail>`` path or a relative path.  It is kept only
    when the tree lacks it, the canonical repository holds it as a regular
    non-symlink seedable file, no private name is involved and ``git
    check-ignore`` says it is ignored (a tracked or merely untracked file never
    is).  Over :data:`MAX_HYDRATED_FILES` or :data:`MAX_HYDRATED_BYTES` the answer
    is ``[]``.
    """
    from . import validation_runner

    repo_root, tree_root = Path(repo), Path(tree)
    candidates: dict[str, None] = {}
    for row in rows:
        if not _hydration_row(row):
            continue
        text = validation_runner._signature_scan(row)[0].replace("\\\\", "\\")
        for token in _path_tokens(text):
            relative = _tree_relative_candidate(tree_root, token)
            if relative is not None:
                candidates.setdefault(relative, None)
    sizes: dict[str, int] = {}
    for relative in candidates:
        if os.path.lexists(tree_root / relative):
            continue
        size = _hydratable_size(repo_root, relative)
        if size is not None:
            sizes[relative] = size
    if not sizes:
        return []
    ignored = _git_ignored(repo_root, list(sizes))
    kept = [relative for relative in sizes if relative in ignored]
    if len(kept) > MAX_HYDRATED_FILES or sum(sizes[p] for p in kept) > MAX_HYDRATED_BYTES:
        return []
    return kept


def _learned_file(repo: str | os.PathLike[str]) -> Path:
    return Path(repo) / LEARNED_RELATIVE_PATH


def _read_learned(repo: str | os.PathLike[str]) -> list[str]:
    """The learned paths, oldest first; any unreadable or malformed file is ``[]``."""
    path = _learned_file(repo)
    try:
        if path.is_symlink() or not path.is_file():
            return []
        if path.stat().st_size > _MAX_CONFIG_BYTES:
            return []
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("schema_id") != LEARNED_SCHEMA_ID:
        return []
    paths = payload.get("paths")
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        return []
    recent = payload.get("recent")
    if (
        isinstance(recent, list)
        and all(isinstance(item, str) for item in recent)
        and set(recent) == set(paths)
    ):
        return list(dict.fromkeys(recent))
    return list(dict.fromkeys(paths))


def seeded_build_outputs(workspace: Any, changed: Collection[str]) -> set[str]:
    """The ``changed`` paths that are a build output an earlier version learned as an input.

    Such a file was seeded into the worktree, so the card's own build rewrites it
    and it reads as candidate delta: the combined tree then tracks it, the build
    directory loses its sandbox grant and CMake cannot write there.  No new
    workspace is given one (:func:`_hydratable_size`), but a card launched before
    that, and every rework that replays its saved delta, still holds them.  A path
    the card names exactly, or one Git does not ignore, stays delta.
    """
    learned = set(_read_learned(workspace.repo)).intersection(changed)
    if not learned:
        return set()
    from . import worker_workspace as _ww
    from .validation_changed_paths import ignored_paths

    learned -= {_ww._relative_repo_path(raw) for raw in workspace.allowed_writes}
    built = sorted(path for path in learned if _in_build_output(workspace.repo, path))
    return ignored_paths(_ww._run, workspace, built, git_phase="workspace_scope")


def remember_inputs(
    repo: str | os.PathLike[str], paths: Sequence[str]
) -> None:
    """Merge exact repo-relative ``paths`` into the untracked learned-inputs file.

    ``paths`` is stored sorted, the newest :data:`MAX_LEARNED_PATHS` are kept
    (``recent`` carries the order) and the file is replaced atomically.  A
    malformed earlier file is a cache and is rewritten.  A private or invalid
    path is refused by name.
    """
    from . import worker_workspace as _ww
    if not paths:  # nothing learned: writing an empty file would dirty the repository
        return

    fresh: list[str] = []
    for entry in paths:
        relative = _ww._relative_repo_path(str(entry))
        if _ww._is_private_repository_path(relative):
            raise _ww.WorkspaceError(f"validation_inputs_learned_private:{entry}")
        fresh.append(relative)
    target = _learned_file(repo)
    with _LEARNED_LOCK:
        kept = [item for item in _read_learned(repo) if item not in fresh]
        recent = list(dict.fromkeys([*kept, *fresh]))[-MAX_LEARNED_PATHS:]
        payload = {
            "schema_id": LEARNED_SCHEMA_ID,
            "paths": sorted(recent),
            "recent": recent,
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            staging.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            atomic_replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)


def _learned_input_paths(source_root: Path) -> list[str]:
    """Learned paths that are still hydratable files of the repository.

    The checks are those of :func:`missing_ignored_inputs` except ``git
    check-ignore``; a path over the byte cap is left out.  Never raises.
    """
    try:
        from . import worker_workspace as _ww

        root = Path(source_root)
        usable: list[str] = []
        total = 0
        for entry in _read_learned(root):
            try:
                relative = _ww._relative_repo_path(entry)
            except _ww.WorkspaceError:
                continue
            size = _hydratable_size(root, relative)
            if size is None or total + size > MAX_HYDRATED_BYTES:
                continue
            total += size
            usable.append(relative)
        return usable
    except Exception:  # noqa: BLE001 - the learned file is a cache, never fatal
        return []
