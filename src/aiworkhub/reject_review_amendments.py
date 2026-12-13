"""reject_review amendment validators (NF-2026-01440 read_first, NF-2026-02528 inputs/host).

Kept out of ``core`` (module-size ratchet) and never imports it: the caller
passes the repository root, the reserved write roots, the bounded-list parser
and the lifecycle-error builder it already owns, so each policy keeps one
definition.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Mapping, Sequence

from . import task_store

READ_FIRST_ENTRY = re.compile(r"^(?P<path>.+?)(?::\d+(?:-\d+)?)?$")


def _under_reserved_root(rel_posix_lower: str, reserved_roots: Sequence[str]) -> bool:
    return any(
        rel_posix_lower == reserved or rel_posix_lower.startswith(f"{reserved}/")
        for reserved in reserved_roots
    )


def validate_repo_file_amendment_paths(
    paths: list[str],
    field: str,
    *,
    range_suffix: bool,
    root: Path,
    reserved_roots: Sequence[str],
    bound: Callable[..., list[str]],
    error: Callable[[str, int], dict[str, Any]],
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate ``<field>_amendment`` entries: each an existing repo-relative file.

    ``range_suffix`` admits the read_first ``:N`` / ``:N-M`` suffix. A refusal is
    ``<field>_amendment_invalid`` naming the entry under ``<field>_entry``.
    Returns ``(validated_entries, None)`` or ``([], refusal)``; callers must
    store the returned entries.
    """
    code = f"{field}_amendment_invalid"

    def refuse(entry: str) -> tuple[list[str], dict[str, Any] | None]:
        result = error(code, 2)
        result[f"{field}_entry"] = entry[:240]
        return [], result

    try:
        entries = bound(paths, f"{field}_amendment", required=True)
    except ValueError:
        return [], error(code, 2)
    for item in entries:
        if range_suffix:
            match = READ_FIRST_ENTRY.match(item)
            rel = match.group("path") if match else ""
        else:
            rel = item
        # Path.is_absolute() depends on the host OS; the card outlives the host.
        portable = PurePosixPath(rel.replace("\\", "/"))
        if (
            not rel
            or "\x00" in item
            or portable.is_absolute()
            or PureWindowsPath(rel).is_absolute()
            or PureWindowsPath(rel).drive
            or ".." in portable.parts
            # An NTFS stream spelling (``a.py::$DATA``) is a file on Windows only.
            or (not range_suffix and ":" in rel)
        ):
            return refuse(item)
        if _under_reserved_root(portable.as_posix().lower(), reserved_roots):
            return refuse(item)
        try:
            target = (root / portable).resolve()
            resolved_rel = target.relative_to(root.resolve()).as_posix().lower()
            exists = target.is_file()
        except (OSError, ValueError):
            return refuse(item)
        if _under_reserved_root(resolved_rel, reserved_roots) or not exists:
            return refuse(item)
    return list(entries), None


def validate_host_commands_amendment(
    card: Mapping[str, Any],
    commands: list[list[str]],
    *,
    error: Callable[[str, int], dict[str, Any]],
) -> tuple[list[list[str]], dict[str, Any] | None]:
    """NF-2026-02528: the amendment and the merged card list through the host-spec parser.

    Returns ``(validated_amendment, None)`` or ``([], refusal)``. The merged
    check is what holds ``MAX_HOST_COMMANDS`` on the card's total.
    """
    from .host_validation_stage import card_host_fields

    try:
        validated = card_host_fields(commands, None).get("host_commands") or []
        task_store.merged_host_commands(card.get("host_commands"), validated)
    except ValueError as exc:
        reason = str(exc)[:240]
        result = error(f"host_commands_amendment_invalid:{reason}", 2)
        result["host_commands_reason"] = reason
        return [], result
    return validated, None


def validate_input_host_amendments(
    card: Mapping[str, Any],
    disposition: str,
    immutable_inputs_amendment: list[str] | None,
    host_commands_amendment: list[list[str]] | None,
    *,
    validate_paths: Callable[..., tuple[list[str], dict[str, Any] | None]],
    error: Callable[..., dict[str, Any]],
) -> tuple[list[str], list[list[str]], dict[str, Any] | None]:
    """NF-2026-02528: validate both amendments before the write gate.

    ``validate_paths`` is core's repo-file path validator and ``error`` its
    lifecycle-error builder (this module never imports core). Returns
    ``(validated_inputs, validated_host_commands, None)`` or a refusal naming
    the field; either amendment needs the ``pending`` disposition.
    """
    inputs: list[str] = []
    commands: list[list[str]] = []
    if immutable_inputs_amendment:
        if disposition != "pending":
            return [], [], error("immutable_inputs_amendment_requires_pending")
        inputs, refusal = validate_paths(
            list(immutable_inputs_amendment), "immutable_inputs", range_suffix=False
        )
        if refusal is not None:
            return [], [], refusal
    if host_commands_amendment:
        if disposition != "pending":
            return [], [], error("host_commands_amendment_requires_pending")
        commands, refusal = validate_host_commands_amendment(
            card, list(host_commands_amendment), error=error
        )
        if refusal is not None:
            return [], [], refusal
    return inputs, commands, None


def apply_input_host_amendments(
    card: dict[str, Any],
    inputs: list[str],
    commands: list[list[str]],
    *,
    actor: str,
    request_id: str,
) -> tuple[list[str], list[list[str]]]:
    """NF-2026-02528: replace immutable_inputs, append host_commands (both audited).

    Raises ``ValueError`` from either task_store helper; the caller refuses.
    """
    applied_inputs = task_store.apply_immutable_inputs_amendment(
        card, inputs, actor=actor, request_id=request_id
    )
    applied_commands = task_store.apply_host_commands_amendment(
        card, commands, actor=actor, request_id=request_id
    )
    return applied_inputs, applied_commands
