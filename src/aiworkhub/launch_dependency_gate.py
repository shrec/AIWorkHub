"""Launch-time dependency gate (NF-2026-02449, NF-2026-02550).

A card whose ``depends_on`` predecessor is not ACCEPTED must not launch: no
claim, workspace or provider spend. This module owns no acceptance predicate:
the per-dependency predicate is ``task_engine.dependency_acceptance_refusal``,
reached through ``core._card_dependencies_have_accepted_outcomes`` one
dependency at a time so the refusal can name the first failing id.

NF-2026-02550 adds only the repository binding. The launching repository is
passed explicitly (``repo=``), so a hosted launch never judges its predecessor
against ``core.repo_root()``; :func:`dependency_refusal_for_plan` hands
``task_plan`` the same predicate bound to the same repository, so the plan's
``dependency_blocked_count`` and the launch preflight cannot disagree.

Legacy rule (NF-2026-02550): a ``finished`` card WITHOUT an
``accepted_outcome_receipt`` is not accepted. It fails closed as
``accepted_outcome_receipt_missing`` at launch, in the autolaunch reconcile
(which launches through the same preflight) and in the plan snapshot alike;
it never passes silently.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from . import core, task_engine, task_plan, task_store

MALFORMED_DEPENDS_ON = "<malformed_depends_on>"
BLANK_DEPENDENCY_ID = "<blank_dependency_id>"
DEPENDENCY_UNREADABLE = "dependency_unreadable"


def _bound_root(repo: Path | None) -> Path:
    """The repository whose store and receipts are judged; ``None`` keeps ``repo_root()``."""
    return core.repo_root() if repo is None else repo


class _LazyCards(dict):  # type: ignore[type-arg]
    """``task_plan.resolve_superseded_dependency``'s ``cards``, filled on lookup.

    Only ids the resolver actually visits on a chain are loaded (bounded by the
    chain length); a load miss stays a miss, so the resolver fails closed with
    ``__superseded_replacement_not_found__`` inside a chain.
    """

    def __init__(self, load_dependency: Callable[[str], dict[str, Any]]) -> None:
        super().__init__()
        self._load = load_dependency
        self._missing: set[str] = set()

    def get(self, key: Any, default: Any = None) -> Any:
        if key not in self and key not in self._missing:
            loaded = self._load(key)
            if loaded:
                self[key] = loaded
            else:
                self._missing.add(key)
        return super().get(key, default)


def _first_unaccepted_resolution(
    card: dict[str, Any],
    load_dependency: Callable[[str], dict[str, Any]],
    *,
    repo: Path | None = None,
) -> tuple[str, str | None, list[str], str | None, dict[str, Any]] | None:
    """``(raw_id, resolved_id, chain, error, cards)`` of the first unaccepted dependency.

    NF-2026-02632: each raw id is resolved through the plan's own
    ``task_plan.resolve_superseded_dependency`` (one resolver, both judges);
    the RESOLVED card is then judged by the unchanged core predicate.
    """
    dependencies = card.get("depends_on")
    if not dependencies:
        return None
    if not isinstance(dependencies, list):
        return MALFORMED_DEPENDS_ON, None, [], None, {}
    root = _bound_root(repo)
    for raw_dependency in dependencies:
        dependency_id = str(raw_dependency or "").strip()
        if not dependency_id:
            return BLANK_DEPENDENCY_ID, None, [], None, {}
        cards = _LazyCards(load_dependency)
        resolved, chain, error = task_plan.resolve_superseded_dependency(dependency_id, cards)
        if error is not None or resolved is None:
            return dependency_id, None, chain, error or "__dependency_resolution_failed__", cards
        loaded = cards.get(resolved)
        if not loaded:
            # Unreadable or unknown: never accepted, and never re-looked-up by
            # core's store fallback behind the launching repo's own lookup.
            return dependency_id, resolved, chain, None, cards
        if not core._card_dependencies_have_accepted_outcomes(
            {"depends_on": [resolved]}, {resolved: loaded}, root=root
        ):
            return dependency_id, resolved, chain, None, cards
    return None


def first_unaccepted(
    card: dict[str, Any],
    load_dependency: Callable[[str], dict[str, Any]],
    *,
    repo: Path | None = None,
) -> str | None:
    """Return the first RAW ``depends_on`` id that is not accepted, else ``None``.

    ``load_dependency`` maps an id to its FULL stored card (``{}`` when
    unknown); it is only called for cards that actually declare dependencies,
    and only for ids on the dependency's superseded chain (NF-2026-02632).
    ``repo`` is the launching repository the predicate is bound to. A
    malformed ``depends_on`` or a blank entry fails closed under a named
    placeholder; a broken chain (cycle, missing/invalid replacement, archived
    without landing) refuses the raw id.
    """
    found = _first_unaccepted_resolution(card, load_dependency, repo=repo)
    return None if found is None else found[0]


def refuse_unaccepted_dependency(
    card: dict[str, Any],
    show_task: Callable[[str], dict[str, Any]],
    reject: Callable[[str], BaseException],
    *,
    repo: Path | None = None,
) -> None:
    """Raise ``reject("dependency_not_done:<id>")`` for the first unaccepted dependency.

    ``show_task`` is the launcher's task lookup (``returncode``/``stdout`` dict)
    whose stdout is the full stored card, ``accept_evidence`` included;
    ``reject`` is the launcher's refusal type, passed in so this module never
    imports ``process_launcher``; ``repo`` is the launching repository. An
    unreadable dependency maps to ``{}`` and is refused by name (fail closed).
    """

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
        return loaded

    found = _first_unaccepted_resolution(card, load, repo=repo)
    if found is not None:
        blocking, resolved, chain, error, cards = found
        exc = reject(f"dependency_not_done:{blocking}")
        if error is not None:
            reason = error.split(":", 1)[0]
        else:
            judged = resolved if resolved is not None else blocking
            reason = refusal_reason(judged, cards.get(judged), repo=repo)
        diagnostic: dict[str, Any] = {
            "dependency_id": blocking,
            "dependency_refusal_reason": reason,
        }
        if chain:
            diagnostic["resolved_dependency_id"] = resolved
            diagnostic["superseded_chain"] = list(chain)
        # NF-2026-02569: the refusal string stays exact (it is the transient
        # autolaunch reason token); the failing sub-check is named beside it
        # as the launch reply's ``diagnostic`` (NF-2026-02550).
        setattr(exc, "diagnostic", {
            **(getattr(exc, "diagnostic", None) or {}),
            **diagnostic,
        })
        raise exc


def _acceptance_refusal(root: Path, dependency_id: str, dependency: Any) -> str:
    """``""`` when accepted, else the named reason; an empty/unread card is unreadable."""
    if not isinstance(dependency, dict) or not dependency:
        return DEPENDENCY_UNREADABLE
    return task_engine.dependency_acceptance_refusal(root, dependency_id, dependency)


def refusal_reason(
    dependency_id: str,
    dependency: dict[str, Any] | None,
    *,
    repo: Path | None = None,
) -> str:
    """Name why ``dependency_id`` (as returned by :func:`first_unaccepted`) is not accepted.

    Placeholders and unreadable cards are named here; a readable card is judged
    by the one predicate ``task_engine.dependency_acceptance_refusal`` bound to
    the same repository ``first_unaccepted`` judged it against.
    """
    if dependency_id == MALFORMED_DEPENDS_ON:
        return "malformed_depends_on"
    if dependency_id == BLANK_DEPENDENCY_ID:
        return "blank_dependency_id"
    reason = _acceptance_refusal(_bound_root(repo), dependency_id, dependency)
    return reason or "dependency_not_accepted"


def dependency_refusal_for_plan(root: Path) -> Callable[[str], str | None]:
    """Return ``task_plan.build_snapshot``'s ``dependency_refusal`` bound to ``root``.

    The plan's summary rows omit ``accept_evidence``, so each dependency is
    judged on its FULL stored card from ``root``'s store by the same predicate
    the launch gate uses. ``None`` means accepted; otherwise the refusal is
    ``dependency_not_done:<id>:<reason>``. An unreadable store row fails closed.
    Verdicts are memoised per returned callable only, i.e. for one snapshot
    (bounded by its card count), never across snapshots.
    """
    verdicts: dict[str, str | None] = {}

    def refusal(dependency_id: str) -> str | None:
        if dependency_id in verdicts:
            return verdicts[dependency_id]
        try:
            dependency = task_store.get_task(root, dependency_id)
        except task_store.TaskStoreError:
            dependency = None
        reason = _acceptance_refusal(root, dependency_id, dependency)
        verdict = f"dependency_not_done:{dependency_id}:{reason}" if reason else None
        verdicts[dependency_id] = verdict
        return verdict

    return refusal
