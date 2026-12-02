"""NF-2026-01109: name the absolute interpreter the validation lane executes.

The single owner of ``executes_as``: card creation (``core.create_task``) reports
it in every ``validation_normalization`` entry, and it equals the
``executed_argv[0]`` the lane's ``run_validations`` record pins. The resolution
is ``worker_workspace``'s own; this module only composes those helpers in the
lane's order, so interpreter selection is unchanged. ``worker_workspace`` never
imports this module (no import cycle).
"""
from __future__ import annotations

from pathlib import Path

from . import worker_workspace


def validation_executes_as_head(argv: list[str]) -> str:
    """The absolute executable an executed argv names, else ``""``.

    A head that is not absolute is never guessed at (no PATH search): it is
    reported as ``""`` and the caller names that.
    """
    head = str(argv[0]) if argv else ""
    return head if head and Path(head).is_absolute() else ""


def validation_executes_as(command: str, repo: Path | None = None) -> str:
    """The absolute interpreter ``worker_workspace.run_validations`` executes.

    Applies the lane's own head resolution in the lane's order -- the bare
    ``pytest`` rewrite (``_normalize_pytest_validation_argv``), then
    ``_normalize_trusted_validation_executable_argv_with_authority`` -- without
    running anything, so a card can name the interpreter the lane will use. It
    never changes which interpreter is chosen. The lane's preceding venv-spelling
    step needs a workspace and rewrites only a ``.venv``-relative head; such a
    head is returned as ``""`` here rather than resolved against a different
    root. A refused resolution raises ``WorkspaceError`` exactly as the lane would.
    """
    tokens = worker_workspace.validation_argv(command)
    if not tokens:
        return ""
    if worker_workspace._recognized_venv_python_spelling(tokens[0]) is not None:
        return ""
    if worker_workspace._is_pytest_validation_command(tokens):
        tokens = worker_workspace._normalize_pytest_validation_argv(tokens)
    tokens, _roots, _authority = (
        worker_workspace._normalize_trusted_validation_executable_argv_with_authority(
            tokens, repo
        )
    )
    return validation_executes_as_head(tokens)


def executes_as_fields(command: str, repo: Path | None = None) -> dict[str, str]:
    """``executes_as`` for one card entry, plus a named reason when it is ``""``.

    A refused resolution is reported with the lane's own refusal text; an
    unrefused empty answer names the non-absolute head. Never guessed.
    """
    try:
        executes_as = validation_executes_as(command, repo)
    except (worker_workspace.WorkspaceError, OSError) as exc:
        return {"executes_as": "", "executes_as_refused": str(exc)[:240]}
    if executes_as:
        return {"executes_as": executes_as}
    return {
        "executes_as": "",
        "executes_as_refused": "executes_as_unresolved:head_not_absolute",
    }
