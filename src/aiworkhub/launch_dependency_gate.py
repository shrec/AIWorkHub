"""Launch-time dependency gate (NF-2026-02449).

A card whose ``depends_on`` predecessor is not ACCEPTED must not launch: no
claim, workspace or provider spend. This module owns no acceptance predicate;
it asks ``core._card_dependencies_have_accepted_outcomes`` about ONE dependency
at a time so the refusal can name the first failing id.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import core, task_engine

MALFORMED_DEPENDS_ON = "<malformed_depends_on>"
BLANK_DEPENDENCY_ID = "<blank_dependency_id>"


def first_unaccepted(
    card: dict[str, Any],
    load_dependency: Callable[[str], dict[str, Any]],
) -> str | None:
    """Return the first ``depends_on`` id that is not accepted, else ``None``.

    ``load_dependency`` maps an id to its card (``{}`` when unknown); it is only
    called for cards that actually declare dependencies. A malformed
    ``depends_on`` or a blank entry fails closed under a named placeholder.
    """
    dependencies = card.get("depends_on")
    if not dependencies:
        return None
    if not isinstance(dependencies, list):
        return MALFORMED_DEPENDS_ON
    known: dict[str, dict[str, Any]] = {}
    for raw_dependency in dependencies:
        dependency_id = str(raw_dependency or "").strip()
        if not dependency_id:
            return BLANK_DEPENDENCY_ID
        loaded = load_dependency(dependency_id)
        if not loaded:
            # Unreadable or unknown: never accepted. core's predicate would fall
            # back to repo_root()'s store, which need not be this launch's repo.
            return dependency_id
        known[dependency_id] = loaded
        if not core._card_dependencies_have_accepted_outcomes(
            {"depends_on": [dependency_id]}, known
        ):
            return dependency_id
    return None


def refuse_unaccepted_dependency(
    card: dict[str, Any],
    show_task: Callable[[str], dict[str, Any]],
    reject: Callable[[str], BaseException],
) -> None:
    """Raise ``reject("dependency_not_done:<id>")`` for the first unaccepted dependency.

    ``show_task`` is the launcher's task lookup (``returncode``/``stdout`` dict);
    ``reject`` is the launcher's refusal type, passed in so this module never
    imports ``process_launcher``. An unreadable dependency maps to ``{}`` and is
    refused by name (fail closed); it is never judged by core's fallback lookup,
    which reads ``core.repo_root()`` rather than the launching repository.
    """

    loaded_cards: dict[str, dict[str, Any]] = {}

    def load(dependency_id: str) -> dict[str, Any]:
        result = show_task(dependency_id)
        if not isinstance(result, dict) or result.get("returncode") != 0:
            return {}
        try:
            loaded = json.loads(result.get("stdout", ""))
        except (TypeError, ValueError):
            return {}
        if not isinstance(loaded, dict) or loaded.get("task_id") != dependency_id:
            return {}
        loaded_cards[dependency_id] = loaded
        return loaded

    blocking = first_unaccepted(card, load)
    if blocking is not None:
        exc = reject(f"dependency_not_done:{blocking}")
        # NF-2026-02569: the refusal string stays exact; the inner reason rides
        # beside it as the launch reply's ``diagnostic``.
        setattr(exc, "diagnostic", {
            **(getattr(exc, "diagnostic", None) or {}),
            "dependency_id": blocking,
            "dependency_refusal_reason": refusal_reason(blocking, loaded_cards.get(blocking)),
        })
        raise exc


def refusal_reason(dependency_id: str, dependency: dict[str, Any] | None) -> str:
    """Name why ``dependency_id`` (as returned by :func:`first_unaccepted`) is not accepted.

    Placeholders and unreadable cards are named here; a readable card is judged
    by the one predicate ``task_engine.dependency_acceptance_refusal`` that
    ``core._card_dependencies_have_accepted_outcomes`` delegates to.
    """
    if dependency_id == MALFORMED_DEPENDS_ON:
        return "malformed_depends_on"
    if dependency_id == BLANK_DEPENDENCY_ID:
        return "blank_dependency_id"
    if not dependency:
        return "dependency_unreadable"
    reason = task_engine.dependency_acceptance_refusal(
        core.repo_root(), dependency_id, dependency
    )
    return reason or "dependency_not_accepted"
