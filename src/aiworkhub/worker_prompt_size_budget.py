"""NF-2026-02467: the module-size ratchet headroom a worker prompt states.

Two workers finished red only on ``tests/test_module_size_ratchet.py`` because
the ceiling and their file's current size were never in the prompt. This
renders a task-specific ``MODULE_SIZE_BUDGET`` block -- it follows
``END_TASK_CONTRACT_JSON`` and never enters the stable prefix -- listing, for
each existing ``src/aiworkhub`` ``.py`` file the card may write, its line count,
the ceiling and the headroom, plus one instruction line.

The ceiling reader, the path scoping (glob and directory entries skipped) and
the line count are owned by :mod:`card_contract_advice`; nothing is restated
here. Fail closed and silent: an unreadable ceiling or file renders an
``unavailable`` row, nothing raises and nothing blocks a launch. A card with no
existing scoped file renders ``""`` so its prompt stays byte-identical.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

MAX_SIZE_BUDGET_ROWS = 16
BLOCK_HEADER = "MODULE_SIZE_BUDGET"
BLOCK_END = "END_MODULE_SIZE_BUDGET"


def render_module_size_budget_block(
    repo_root: Path | str | None, card: Mapping[str, Any] | None
) -> str:
    """The prompt block for ``card``'s writable ``src/aiworkhub`` modules, else ``""``."""
    if repo_root is None or card is None:
        return ""
    try:
        return _render(Path(repo_root), card.get("allowed_writes"))
    except Exception as exc:  # a prompt aid reports itself and never blocks a launch
        return _block([f"- unavailable (size_budget_render_failed:{type(exc).__name__})"])


def _block(lines: Sequence[str]) -> str:
    return "\n\n" + BLOCK_HEADER + ":\n" + "\n".join(lines) + "\n" + BLOCK_END


def _row(path: str, lines: int | None, error: str, ceiling: int | None, reason: str) -> str:
    lines_text = "unavailable" if lines is None else str(lines)
    ceiling_text = "unavailable" if ceiling is None else str(ceiling)
    headroom = (
        "unavailable" if lines is None or ceiling is None else str(ceiling - lines)
    )
    causes = [cause for cause in (error, reason if ceiling is None else "") if cause]
    suffix = f" ({', '.join(causes)})" if causes else ""
    return f"- {path}: lines={lines_text} ceiling={ceiling_text} headroom={headroom}{suffix}"


def _render(root: Path, allowed: Any) -> str:
    if not isinstance(allowed, (list, tuple)):
        return ""
    # Deferred: card_contract_advice imports source_graph, and only a launch
    # that passes repo_root pays for it.
    from . import card_contract_advice as advice
    from .sdlc_attribution import safe_repo_relative_path

    entries = [
        entry
        for entry in allowed
        if isinstance(entry, str) and safe_repo_relative_path(entry)
    ]
    files, _unexpanded = advice._scoped_paths(entries, advice.AIWORKHUB_PACKAGE_PREFIX)
    counted: list[tuple[str, int | None, str]] = []
    omitted = 0
    for path in files:
        try:
            if not (root / path).is_file():
                continue  # a file this card will create has no lines to count yet
            if len(counted) >= MAX_SIZE_BUDGET_ROWS:
                omitted += 1
                continue
            counted.append((path, advice._module_line_count(root, path), ""))
        except FileNotFoundError:
            continue
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            counted.append((path, None, f"file_unreadable:{type(exc).__name__}"))
    if not counted:
        return ""
    ceiling = advice._ratchet_ceiling(root)
    limits = [advice._effective_module_limit(root, path, ceiling) for path, _, _ in counted]
    rows = [
        _row(path, lines, error, limit, reason)
        for (path, lines, error), (limit, reason, _own) in zip(counted, limits)
    ]
    if omitted:
        rows.append(
            f"- {omitted} more {advice.AIWORKHUB_PACKAGE_PREFIX} path(s) not listed "
            f"(row cap {MAX_SIZE_BUDGET_ROWS})"
        )
    closing = (
        f"Lines are counted as {advice.RATCHET_TEST_PATH} counts them "
        f"(read_text().splitlines()) against {advice.RATCHET_CEILING_NAME}. Stay "
        "under the ceiling; when the headroom is insufficient for your change, put "
        "the new code in a new module named in allowed_writes instead of growing "
        f"this file, and run {advice.RATCHET_TEST_PATH} before finishing."
    )
    own_tests = [
        f"{path} is held to its own lower limit by {own}; run it before finishing too."
        for (path, _, _), (_limit, _reason, own) in zip(counted, limits)
        if own
    ]
    rows.append(" ".join([closing, *own_tests]))
    return _block(rows)
