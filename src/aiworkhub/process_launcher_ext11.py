"""Finalization-side reach of the card ``resource_class`` (NF-2026-03041).

Accept validates against the card itself, which carries ``resource_class``. The
finalizer validates against the launch metadata, which carries the class from
launch time; :func:`with_card_resource_class` reads the card only for metadata
written without it, so the single choke point,
``process_launcher._run_full_snapshot_validations``, sees it on both paths.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import host_heavy_slots, process_launcher_ext13


def with_card_resource_class(
    manager: Any, metadata: Mapping[str, Any]
) -> Mapping[str, Any]:
    """``metadata`` plus the card's ``resource_class``, else ``metadata`` itself.

    Metadata already carrying the field, and every card without it, return the very
    same mapping, so those cards validate exactly as before. The card is read via
    :func:`process_launcher_ext13.card_or_metadata`: an unreadable card degrades to
    the metadata (no class), as every finalization card description does; the slot
    locks still bound the run. A stored value outside
    :data:`host_heavy_slots.RESOURCE_CLASSES` raises ``ValueError``
    (``resource_class_invalid:...``) instead of running unclassed.
    """

    if "resource_class" in metadata:
        return metadata
    card = process_launcher_ext13.card_or_metadata(manager, metadata)
    fields = host_heavy_slots.resource_class_fields(card.get("resource_class"))
    return {**metadata, **fields} if fields else metadata
