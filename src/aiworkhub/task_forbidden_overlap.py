"""``task_create`` forbidden-overlap warning (NF-2026-02764).

Lives apart from ``core_task_create`` so ``create_task`` reaches it through a
body-local import instead of a new module-level seam name.
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["forbidden_overlap_warnings"]

_FORBIDDEN_OVERLAP_LIMIT = 32


def forbidden_overlap_warnings(
    repo: Path,
    forbidden: list[str],
    read_first: list[str],
    immutable_inputs: list[str],
    materialize: list[str],
    validation: list[str],
) -> list[str]:
    """NF-2026-02764: ``forbidden_overlaps_declared_input:<field>:<path>`` names.

    The worker read gate (``worker_ai_tools_mcp._card_read_denials``) refuses a
    read of any path whose prefix fullmatches a whitespace-free ``forbidden``
    glob, so such a glob over a declared input leaves the worker unable to read
    what the card needs.  The matcher is that gate's own,
    ``linux_read_roots.glob_regex``, over the path and each of its prefixes.
    Advisory only: the card is still created.  An uncompilable glob names no
    overlap here (``validate_deny_read`` owns that refusal); the list is
    bounded and keeps declaration order.
    """
    import re
    import shlex

    from .linux_read_roots import glob_regex

    patterns = []
    for glob in forbidden:
        if not glob or re.search(r"\s", glob):  # prose, not a path glob
            continue
        try:
            patterns.append(glob_regex(glob))
        except re.error:
            continue
    if not patterns:
        return []

    def normalized(raw: str) -> str:
        return raw.replace("\\", "/").strip().strip("/")

    def overlaps(path: str) -> bool:
        parts = [part for part in path.split("/") if part]
        prefixes = ["/".join(parts[:depth]) for depth in range(1, len(parts) + 1)]
        return any(p.fullmatch(prefix) for p in patterns for prefix in prefixes)

    candidates: list[tuple[str, str]] = []
    for entry in read_first:
        candidates.append(("read_first", re.sub(r":\d+(?:-\d+)?$", "", entry)))
    candidates.extend(("immutable_inputs", entry) for entry in immutable_inputs)
    candidates.extend(("materialize", entry) for entry in materialize)
    for command in validation:
        try:
            operands = shlex.split(command)[1:]
        except ValueError:
            continue
        for operand in operands:
            if operand.startswith("-"):
                continue
            operand = operand.split("::", 1)[0]
            relative = normalized(operand)
            if not relative or relative.startswith("..") or ".." in relative.split("/"):
                continue
            if re.match(r"[A-Za-z]:", relative):
                continue
            try:
                if (repo / relative).is_file():
                    candidates.append(("validation", operand))
            except OSError:
                continue
    found: list[str] = []
    for field, raw in candidates:
        path = normalized(raw)
        if not path or not overlaps(path):
            continue
        warning = f"forbidden_overlaps_declared_input:{field}:{raw.strip()}"
        if warning not in found:
            found.append(warning)
        if len(found) >= _FORBIDDEN_OVERLAP_LIMIT:
            break
    return found
