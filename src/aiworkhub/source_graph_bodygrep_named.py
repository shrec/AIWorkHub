"""NF-2026-03170: bodygrep over a NAMED target the ignore policy keeps out of the index.

An archived, vendored or generated folder (or file) inside the repository is left out of
the index by policy.  A caller who names it explicitly is searched from disk under the
engine's own caps, cursor, regex rules and reply shape; the repository-wide scan never
includes it.  The same module holds the ``files_only`` view of a bodygrep page.  Both live
here because ``source_graph`` is at its line ceiling.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

# A named walk lists its files before paging so that (scan tier, path) order and cursors
# are exactly the indexed walk's.  A tree larger than this is refused by name, never
# half-listed: name a narrower folder.  The listing is one cheap scandir pass of path
# strings; reading the files is what the engine's file and byte caps bound.
NAMED_TARGET_FILE_CAP = 20_000
# A files_only cursor is the engine cursor behind this mark, so it can never resume a
# row-level scan (and the other way round): the engine rejects the mark as a bad cursor.
FILES_ONLY_CURSOR_PREFIX = "fo:"


def _private(relative: str) -> bool:
    """Runtime state and credentials (``.git``, ``.aiworkhub``, ``.env``, ...) are never searched."""

    from .private_repository_paths import is_private_read_path

    return is_private_read_path(relative) or is_private_read_path(relative.casefold())


def searchable(miss: dict[str, Any], relative: str) -> bool:
    """True when ``relative`` is on disk, left out of the index by policy, and not private.

    ``miss`` is ``_unsupported_target_fields``: only ``excluded_by_policy`` is searched.
    A target that is merely not yet indexed, unreadable by policy, outside the
    repository or neither file nor directory keeps the unsupported_target page.
    """

    return miss.get("reason") == "excluded_by_policy" and not _private(relative)


def unsupported_page(
    miss: dict[str, Any], *, term: str, budget: int, regex: bool, target: str,
    cursor: str | None,
) -> dict[str, Any]:
    """The page for an on-disk target nothing of which can be searched (NF-2026-02535).

    Nothing was scanned, so ``complete`` (proven absent) would be false: the page says
    unsupported_target with the same reason file mode gives.
    """

    from .source_graph import BODYGREP_UNSUPPORTED_TARGET_STATE

    return {
        "mode": "bodygrep", "query": term, "budget": budget,
        # A re: query is labelled regex; literal/token answers keep their bytes.
        "match_semantics": "regex" if regex else "exact_phrase",
        **({"match_kind": "regex"} if regex else {}),
        "matches": [], "candidate_files": [],
        "files_scanned": 0, "bytes_scanned": 0, "cache_hits": 0,
        "scan_truncated": False, "scan_scope": "target",
        "oversized_files_skipped": 0, "oversized_files": [],
        "target": target, "cursor": cursor, "next_cursor": None,
        "truncated": False, "result_state": BODYGREP_UNSUPPORTED_TARGET_STATE,
        **miss,
        "hint": (
            f"target '{target}' is on disk but not searchable by "
            f"Source Graph ({miss.get('reason')}); 0 files were scanned, so "
            "this is NOT proof the literal is absent"
        ),
    }


def _is_link(path: str) -> bool:
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _p: False)(path)


def iter_candidates(
    repo_root: Path, target: str, resume_file: str | None, scan_tier: Callable[[str], int],
) -> Iterator[str]:
    """Yield the files under a named target in ``(scan tier, path)`` order from ``resume_file``.

    Same order and inclusive resume point as the indexed walk.  Linked directories are
    never entered and private state is pruned; each file is still resolved and denied
    by the scan loop itself.  Sequential on purpose: one scandir pass of path strings,
    far cheaper than the reads the file and byte caps already bound.
    """

    root = Path(repo_root).resolve()
    top = root / target
    found: list[tuple[int, str]] = []

    def add(relative: str) -> None:
        if len(found) >= NAMED_TARGET_FILE_CAP:
            from .source_graph import SourceGraphError

            raise SourceGraphError(f"bodygrep_named_target_too_large:{NAMED_TARGET_FILE_CAP}")
        found.append((scan_tier(relative), relative))

    if top.is_file():
        add(target)
    else:
        for dirpath, dirnames, filenames in os.walk(top):
            base = Path(dirpath).relative_to(root).as_posix()
            dirnames[:] = [
                name for name in dirnames
                if not _is_link(os.path.join(dirpath, name)) and not _private(f"{base}/{name}")
            ]
            for name in filenames:
                if not _private(f"{base}/{name}"):
                    add(f"{base}/{name}")
    found.sort()
    resume_tier = scan_tier(resume_file) if resume_file is not None else 0
    for tier, relative in found:
        if resume_file is None or tier > resume_tier or (
            tier == resume_tier and relative >= resume_file
        ):
            yield relative


def files_only_reply(payload: dict[str, Any]) -> dict[str, Any]:
    """One ``{file, matches}`` row per file of a bodygrep page, no line text.

    Rows keep scan order and the page keeps its cursor rules; ``next_cursor`` gets the
    files_only mark.  A file that straddles a page boundary is listed again on the next
    page with the rest of its count, so the counts always sum to the full search's.
    """

    counts: dict[str, int] = {}
    for row in payload.get("matches") or ():
        path = (row.get("file_path") or row.get("file")) if isinstance(row, dict) else None
        if isinstance(path, str):
            counts[path] = counts.get(path, 0) + 1
    reply = {
        **payload, "files_only": True,
        "matches": [{"file": path, "matches": count} for path, count in counts.items()],
    }
    following = reply.get("next_cursor")
    if isinstance(following, str) and following:
        reply["next_cursor"] = FILES_ONLY_CURSOR_PREFIX + following
    return reply


def split_files_only_cursor(cursor: str) -> str | None:
    """The engine cursor behind the files_only mark, or ``None`` when it is not one."""

    if not cursor.startswith(FILES_ONLY_CURSOR_PREFIX) or cursor == FILES_ONLY_CURSOR_PREFIX:
        return None
    return cursor[len(FILES_ONLY_CURSOR_PREFIX):]
