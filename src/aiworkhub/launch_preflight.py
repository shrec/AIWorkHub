"""Launch preflight: the finalizer's launch-fixed checks, before any spend (NF-2026-02497).

A card that cannot be won from its own inputs used to burn a full provider run
before finalization refused it.  This module owns no second policy: it calls
the finalizer's own functions on the launch-time (dependency-enriched) card
against the canonical repository, in the order the provisioning seed closure
(``worker_workspace._declared_workspace_seed_closure``) runs them, and refuses
with exactly the code those functions raise.

Checks whose inputs are fixed at launch and are covered here:

* validation file operands and exact required card inputs (``immutable_inputs``
  / ``read_first``, including the ``dependency_materialized_inputs`` exemption)
  -- ``worker_workspace._validation_file_operands`` and
  ``worker_workspace._exact_required_card_inputs``;
* a required output that ``allowed_writes`` can never cover -- the per-pattern
  scope check below, which ``worker_workspace.validate_required_outputs``
  itself calls, so the refusal is the finalizer's ``required_output_mismatch``
  code with the same ``required_output_not_allowed:<pattern>`` legacy code.

``depends_on`` acceptance is refused earlier, by ``launch_dependency_gate`` in
``ProcessManager._preflight_card`` (``dependency_not_done:<id>``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import worker_workspace


def required_output_scope_violation(
    pattern: str, allowed_writes: Iterable[str]
) -> tuple[dict[str, str], str] | None:
    """Return the finalizer's scope-violation record and legacy code, else ``None``.

    ``pattern`` is an already-normalized required-output pattern.  This is the
    single definition shared by the finalizer and the launch preflight.
    """
    if worker_workspace._matches(pattern, allowed_writes):
        return None
    return (
        {"path": pattern, "reason": "required_output_not_allowed"},
        f"required_output_not_allowed:{pattern}",
    )


def required_output_mismatch_error(
    missing: list[str],
    unchanged: list[str],
    scope_violations: list[dict[str, str]],
    records: list[dict[str, Any]],
    legacy_error_codes: list[str],
) -> worker_workspace.WorkspaceError:
    """Build the finalizer's one deterministic ``required_output_mismatch`` error."""
    diagnostics = {
        "missing_required_artifacts": missing,
        "unchanged_mandatory_outputs": unchanged,
        "scope_violations": scope_violations,
        "primary_validation_result": records,
        "legacy_error_codes": legacy_error_codes,
    }
    return worker_workspace.WorkspaceError(
        "required_output_mismatch:"
        + json.dumps(diagnostics, sort_keys=True, separators=(",", ":"))
    )


def launch_refusal(repo: Path, card: Mapping[str, Any]) -> str | None:
    """Return the finalizer's refusal code for an unwinnable card, else ``None``.

    Every function is looked up on ``worker_workspace`` at call time, so the
    preflight and the finalizer can never drift onto two implementations.

    A card with no ``allowed_writes`` key is not judged here: every check below
    is relative to that scope, and ``worker_workspace.create_workspace`` --
    which the launcher runs next, still before any claim or provider -- owns
    and raises the ``allowed_writes_missing`` refusal itself.  This is a
    deferral to the single owner of that refusal, never a pass.
    """
    raw_allowed = card.get("allowed_writes")
    if raw_allowed is None:
        return None
    try:
        allowed = tuple(worker_workspace._relative_repo_path(v) for v in raw_allowed)
        root = Path(repo).resolve()
        worker_workspace._validation_file_operands(root, card, allowed)
        worker_workspace._exact_required_card_inputs(root, card, allowed)
        scope_violations: list[dict[str, str]] = []
        legacy_error_codes: list[str] = []
        for raw in card.get("required_outputs") or []:
            pattern = worker_workspace._relative_repo_path(raw)
            violation = required_output_scope_violation(pattern, allowed)
            if violation is not None:
                scope_violations.append(violation[0])
                legacy_error_codes.append(violation[1])
        if scope_violations:
            raise required_output_mismatch_error(
                [], [], scope_violations, [], legacy_error_codes
            )
    except worker_workspace.WorkspaceError as exc:
        return str(exc)
    return None


def refuse_unwinnable_launch(
    repo: Path,
    card: Mapping[str, Any],
    reject: Callable[[str], BaseException],
) -> None:
    """Raise ``reject(<finalizer code>)`` before any claim, workspace or provider.

    ``reject`` is the launcher's refusal type, passed in so this module never
    imports ``process_launcher``.
    """
    reason = launch_refusal(repo, card)
    if reason is not None:
        raise reject(reason)
