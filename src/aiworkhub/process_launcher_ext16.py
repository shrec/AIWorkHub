"""Required-output refusal validation rows (NF-2026-00783), split out of process_launcher.

A finalizer that refuses a candidate for a missing or unchanged required output
used to skip every declared validation, so a SyntaxError in another changed file
stayed hidden until a whole extra rework round. ``refusal_validation_rows``
measures the declared validations on the paths the attempt really changed and
returns their rows for the terminal evidence. It never decides the outcome: the
caller re-raises the original refusal unchanged, so a validation failure never
replaces it and a validation pass never turns it green.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .finalize_retry_dispatch import FinalizationCancelled
from .worker_workspace import WorkspaceError

# The one prefix ``launch_preflight.required_output_mismatch_error`` mints. Any
# other refusal (claim/ownership, path safety, replay authorization) is out of
# scope and runs nothing.
REQUIRED_OUTPUT_REFUSAL_PREFIX = "required_output_mismatch"


def refusal_validation_rows(
    refusal: WorkspaceError,
    changed: Iterable[str],
    run_validations: Callable[[list[str]], list[dict[str, Any]]],
    *,
    validation_only_replay: bool = False,
) -> list[dict[str, Any]]:
    """Return the declared-validation rows for a required-output refusal, or ``[]``.

    ``run_validations`` is the finalizer's own validation runner, so the rows
    come from the same sandbox lane and bounds as the green path. Nothing runs
    when the refusal is not a required-output mismatch, when the attempt
    changed nothing (an empty path list would fall back to an in-place
    workspace run, a different lane), or for a validation-only replay, whose
    terminal state depends on whether validations ran. A failing batch returns
    the rows its ``ValidationRunError`` carries; any other crash returns
    ``[]`` so the caller's original refusal survives. A finalization
    cancellation is a fence, never a validation outcome, and propagates.
    """
    if validation_only_replay:
        return []
    if not str(refusal).startswith(REQUIRED_OUTPUT_REFUSAL_PREFIX):
        return []
    candidate_paths = sorted({str(path) for path in changed if str(path)})
    if not candidate_paths:
        return []
    try:
        return [dict(row) for row in run_validations(candidate_paths) or []]
    except FinalizationCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 -- the original refusal must survive
        results = getattr(exc, "results", None)
        if isinstance(results, list):
            return [dict(row) for row in results if isinstance(row, dict)]
        return []
