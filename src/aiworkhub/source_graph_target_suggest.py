"""Nearest indexed paths for a refused Source Graph target (NF-2026-03406).

Read-only helpers for the reply layer: ``nearest_paths`` names what a caller most likely
meant when a target matches nothing, ``name_prefix_indexed`` recognises a bare name
prefix of indexed paths that the engine may scan, and ``lines_window_detail`` explains a
refused ``mode=lines`` window. Nothing here writes, and ``nearest_paths`` never raises.
"""

from __future__ import annotations

import difflib
from pathlib import Path
from typing import Any

from . import source_graph as _sg

NEAREST_PATHS_LIMIT = 5


def _normalized(value: str) -> str:
    return str(value).strip().replace("\\", "/")


def _indexed_paths(repo_root: Path) -> list[str]:
    conn = _sg.connect(_sg.resolve_db_path(repo_root), read_only=True)
    try:
        return [str(row[0]) for row in conn.execute("SELECT file_path FROM files")]
    finally:
        conn.close()


def nearest_paths(repo_root: Path, wanted: str, limit: int = NEAREST_PATHS_LIMIT) -> list[str]:
    """Up to ``limit`` indexed paths nearest to ``wanted``; ``[]`` when none is close.

    A path with the same file name elsewhere comes first, then the closest file names by
    difflib. A deny_read path is never named. Never raises: any failure answers ``[]``.
    """

    try:
        base = _normalized(wanted).strip("/").rpartition("/")[2]
        if not base or limit <= 0:
            return []
        root = Path(repo_root)
        globs = _sg._deny_read_globs(root)
        allowed = sorted(
            {p for p in _indexed_paths(root) if _sg._deny_lexical_rule(p, globs) is None}
        )
        by_name: dict[str, list[str]] = {}
        for path in allowed:
            by_name.setdefault(path.rpartition("/")[2], []).append(path)
        ranked = list(by_name.get(base, []))
        close = difflib.get_close_matches(
            base, [name for name in by_name if name != base], n=limit, cutoff=0.6,
        )
        for name in close:
            ranked.extend(by_name[name])
        return list(dict.fromkeys(ranked))[:limit]
    except Exception:
        return []


def name_prefix_indexed(repo_root: Path, target: str, indexed_target: bool = False) -> bool:
    """True when ``target`` is a bare name prefix of indexed paths (NF-2026-03406).

    An indexed target or one that exists on disk is never a prefix (the exact file or
    directory keeps winning). The last segment must be non-empty. Any failure answers
    False, so the caller keeps the refusal.
    """

    try:
        name = _normalized(target).strip("/")
        if indexed_target or not name or not name.rpartition("/")[2]:
            return False
        if _sg._bodygrep_target_on_disk(Path(repo_root), name):
            return False
        conn = _sg.connect(_sg.resolve_db_path(Path(repo_root)), read_only=True)
        try:
            row = conn.execute(
                "SELECT 1 FROM files WHERE substr(file_path, 1, ?) = ? LIMIT 1",
                (len(name), name),
            ).fetchone()
        finally:
            conn.close()
        return row is not None
    except Exception:
        return False


def lines_window_detail(payload: Any, repo_root: Path, scope: str) -> dict[str, Any]:
    """Extra fields for a refused ``mode=lines`` window (NF-2026-03406).

    A file the read gate served names its ``total_lines``; a target that is no file names
    ``nearest_paths`` instead.
    """

    row = None
    contexts = payload.get("contexts") if isinstance(payload, dict) else None
    if isinstance(contexts, list) and contexts and isinstance(contexts[0], dict):
        row = contexts[0]
    total = row.get("source_preview_total_lines") if row is not None else None
    if isinstance(total, int) and not isinstance(total, bool):
        return {"total_lines": total}
    return {"nearest_paths": nearest_paths(repo_root, scope)}
