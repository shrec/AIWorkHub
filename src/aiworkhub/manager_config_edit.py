"""Project-config edits for the manager seat (NF-2026-02534).

The manager's semantic-edit surfaces -- the MCP tools in ``manager_ai_tools``
and ``scripts/manager_semantic_edit.py`` -- refuse AIWorkHub's runtime state,
but the project's own CONFIG lives under the same ``.aiworkhub`` directory:

* ``.aiworkhub/quality.json`` (``quality_evidence.CONFIG_RELATIVE_PATH``)
* ``.aiworkhub/config/<name>.json`` -- direct children only

A blanket refusal sent the manager back to the raw edit the policy forbids.
This module is the one definition of "which paths are editable config" and
"is this config still loadable", shared by both callers so the MCP tool and
the script cannot drift apart.  An edit that leaves a config its own loader
rejects is rolled back byte-for-byte and refused with the loader's error.

The loaders are imported lazily inside :func:`validate_config` so the script
keeps its light import graph.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any

from . import semantic_edit, semantic_edit_applier
from .platform_io import atomic_replace

CONFIG_INVALID_REASON = "manager_semantic_edit_config_invalid"
# Bound on the whole refusal reason, so a loader that echoes input cannot
# flood a receipt.
MAX_REASON_CHARS = 240

_QUALITY_NAME = "quality.json"
_CONFIG_DIRNAME = "config"
_DEVELOPMENT_RULES_NAME = "development_rules.json"
_TOOLCHAINS_NAME = "toolchains.json"


def _hub_dirname() -> str:
    from . import repository_state

    return repository_state.HUB_DIRNAME


def is_editable_config(relative: str) -> bool:
    """True for ``.aiworkhub/quality.json`` and ``.aiworkhub/config/<name>.json``.

    Subdirectories (``config/routing/**``), ``*.jsonl`` ledgers, ``runtime/**``,
    databases and everything else under ``.aiworkhub`` are not config.
    """

    parts = PurePosixPath(str(relative)).parts
    if not parts or parts[0] != _hub_dirname():
        return False
    if len(parts) == 2:
        return parts[1] == _QUALITY_NAME
    if len(parts) == 3 and parts[1] == _CONFIG_DIRNAME:
        name = parts[2]
        return name.endswith(".json") and name != ".json"
    return False


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non_finite_json_constant:{name}")


def _generic_config_error(raw: bytes, relative: str) -> str:
    try:
        document = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        return f"{relative}: not valid JSON: {exc}"
    if not isinstance(document, dict):
        return f"{relative}: must be a JSON object"
    return ""


def validate_config(root: Path, relative: str) -> str:
    """``""`` when the config at ``relative`` loads, else the loader's error text.

    Every failure -- including an unreadable file or an unexpected loader
    exception -- is reported as an error, never as success.
    """

    root = Path(root)
    path = root.joinpath(*PurePosixPath(relative).parts)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return f"config_unreadable:{relative}: {exc}"
    name = PurePosixPath(relative).name
    try:
        if name == _QUALITY_NAME and PurePosixPath(relative).parent.name != _CONFIG_DIRNAME:
            from . import quality_evidence

            quality_evidence.load_repo_config(root)
            return ""
        if name == _DEVELOPMENT_RULES_NAME:
            from . import development_rules

            development_rules.parse_manifest_bytes(raw)
            return ""
        if name == _TOOLCHAINS_NAME:
            from . import toolchain_registry

            toolchain_registry.parse_registry(raw, root)
            return ""
    except Exception as exc:  # noqa: BLE001 - any loader failure means invalid
        return str(exc) or type(exc).__name__
    return _generic_config_error(raw, relative)


def refusal_reason(relative: str, error: str) -> str:
    """``manager_semantic_edit_config_invalid:<path>:<loader error>``, bounded."""

    return f"{CONFIG_INVALID_REASON}:{relative}:{error}"[:MAX_REASON_CHARS]


def restore_preimage(root: Path, relative: str, preimage: bytes) -> None:
    """Put ``preimage`` back atomically (temp sibling + ``os.replace``).

    The temp is created with the live file's mode, exactly as the applier does
    for the edit itself, so the restore changes bytes and nothing else.
    """

    target = semantic_edit.resolve_existing_file(Path(root), relative)
    mode = os.stat(target).st_mode & 0o7777
    temp, fd = semantic_edit_applier._create_temp_with_mode(target, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(preimage)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def remove_created(root: Path, relative: str) -> None:
    """Remove a file this edit just created (``--create`` rollback)."""

    path = Path(root).joinpath(*PurePosixPath(relative).parts)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
