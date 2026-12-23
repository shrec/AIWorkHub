"""Launch-side helpers extracted from ``process_launcher`` (module budget seam).

NF-2026-00647: a required output absent from the canonical tree is an output
to create, never a read_first input. The policy has one owner,
``task_templates.planned_output_paths``; this module only projects it into the
request metadata the launcher records.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from .task_templates import split_read_first

__all__ = ["outputs_to_create_metadata"]


def outputs_to_create_metadata(card: Mapping[str, Any], repo: Path) -> dict[str, list[str]]:
    """``read_first_inputs`` / ``outputs_to_create`` for ``card`` at ``repo``.

    ``read_first_inputs`` is the card's ``read_first`` minus planned outputs;
    ``outputs_to_create`` is every exact required output with nothing at
    ``repo/<path>``. The card's own ``read_first`` is recorded unchanged by the
    caller, so authenticated template provenance is unaffected.
    """
    inputs, planned = split_read_first(card, repo)
    return {"read_first_inputs": list(inputs), "outputs_to_create": list(planned)}
