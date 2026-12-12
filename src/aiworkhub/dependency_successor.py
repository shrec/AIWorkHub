"""Follow ``superseded_by`` from an archived dependency to its accepted successor (NF-2026-02633).

A capped card archived by a supersede (needfix conversion) carries no
``accept_evidence`` of its own; its continuation successor does. The one
dependency-readiness predicate (``task_engine.dependency_acceptance_refusal``)
asks this module for the verdict on the chain and judges every successor under
the successor's OWN id, so a receipt is always validated against the card that
earned it. Fail closed: a cycle, hop overflow, unknown or unreadable successor
is a named refusal, never ``""``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import task_store

MAX_SUCCESSOR_HOPS = 8
_PREFIX = "dependency_superseded"


def successor_id(card: Mapping[str, Any] | None) -> str:
    """Return the successor id of an archived, un-accepted, superseded card, else ``""``."""
    if not isinstance(card, Mapping):
        return ""
    if task_store.canonical_status(card) != "archived":
        return ""
    if isinstance(card.get("accept_evidence"), dict):
        return ""
    return str(card.get("superseded_by") or "").strip()


def successor_refusal(
    repo: Path,
    dependency_id: str,
    dependency: Mapping[str, Any],
    judge: Callable[[Path, str, dict[str, Any] | None], str],
) -> str:
    """Judge the accepted outcome reached through ``dependency``'s supersede chain.

    ``judge`` is the readiness predicate itself; it is called only on a card
    that does not chain further, so it never re-enters this walk.
    """
    visited = {dependency_id}
    next_id = successor_id(dependency)
    for _ in range(MAX_SUCCESSOR_HOPS):
        if next_id in visited:
            return f"{_PREFIX}:{next_id}:cycle"
        visited.add(next_id)
        try:
            card = task_store.get_task(repo, next_id)
        except task_store.TaskStoreError:
            return f"{_PREFIX}:{next_id}:unreadable"
        if not isinstance(card, dict):
            return f"{_PREFIX}:{next_id}:unknown"
        further = successor_id(card)
        if not further:
            reason = judge(repo, next_id, card)
            return f"{_PREFIX}:{next_id}:{reason}" if reason else ""
        next_id = further
    return f"{_PREFIX}:{next_id}:hop_limit"
