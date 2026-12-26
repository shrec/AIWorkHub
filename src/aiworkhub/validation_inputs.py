"""Repository-level declaration of gitignored validation inputs (NF-2026-01396).

A tracked ``.aiworkhub/validation_inputs.json`` names globs of gitignored
canonical files (for example test fixtures) that every worker and combined
validation workspace must hydrate without a per-card declaration.
"""

from __future__ import annotations

import json
from pathlib import Path, PureWindowsPath

SCHEMA_ID = "aiworkhub.validation_inputs.v1"
CONFIG_RELATIVE_PATH = ".aiworkhub/validation_inputs.json"
_MAX_CONFIG_BYTES = 1 << 20
_MAX_NATIVE_EXCLUDE = 256


def repo_validation_input_paths(source_root: Path) -> list[str]:
    """Return the files every workspace must hydrate, deduplicated.

    That is the files ``.aiworkhub/validation_inputs.json`` declares
    (dot-prefixed matches skipped; a malformed config still raises) followed by
    the project tool library (``project_tools.library_paths``), which is
    included even when the config file is absent. A library failure adds
    nothing and never raises.
    """
    declared = _declared_input_paths(source_root)
    try:
        from . import project_tools

        library = project_tools.library_paths(source_root)
    except Exception:  # noqa: BLE001 - the tool library is an optional extra
        library = []
    return list(dict.fromkeys([*declared, *library]))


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
