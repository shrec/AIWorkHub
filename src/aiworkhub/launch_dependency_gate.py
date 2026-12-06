"""Launch-time dependency gate (NF-2026-02449).

A card whose ``depends_on`` predecessor is not ACCEPTED must not launch: no
claim, workspace or provider spend. This module owns no acceptance predicate;
it asks ``core._card_dependencies_have_accepted_outcomes`` about ONE dependency
at a time so the refusal can name the first failing id.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import core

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

    def load(dependency_id: str) -> dict[str, Any]:
        result = show_task(dependency_id)
        if not isinstance(result, dict) or result.get("returncode") != 0:
            return {}
        try:
            loaded = json.loads(result.get("stdout", ""))
        except (TypeError, ValueError):
            return {}
        return loaded if isinstance(loaded, dict) and loaded.get("task_id") == dependency_id else {}

    blocking = first_unaccepted(card, load)
    if blocking is not None:
        raise reject(f"dependency_not_done:{blocking}")
