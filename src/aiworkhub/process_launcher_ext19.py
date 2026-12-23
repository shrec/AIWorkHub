"""NF-2026-00463: provider-free lane for a fresh ``validation_replay`` card.

A ``validation_replay@v1`` card is read-only (template work_kind ``replay``,
empty ``allowed_writes``, no mandatory outputs) and exists only to re-run its
declared validators against the current head.  It has no retained
predecessor delta, so the task store never mints the hash-pinned
``validation_only_replay_authorization`` grant (``launch_replay_guard`` owns
that) and ``launch_isolated`` used to fall through to a provider worker for
purely deterministic work.

This module is the single owner of the predicate that selects the existing
``ProcessManager._launch_validation_only_replay`` lane for such a card and of
the coordinator-side grant that lane carries.  Selection is fail closed: the
card must authenticate as the built-in ``validation_replay`` template through
``task_templates.authenticated_template_name`` -- a similarly shaped card or a
look-alike ``work_kind`` never selects it -- and a card carrying a real replay
grant or a predecessor with a sealed delta is left to the owner unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import task_templates

FRESH_REPLAY_GRANT_SCHEMA_ID = "aiworkhub.fresh_validation_replay_grant.v1"
FRESH_REPLAY_MODE = "fresh_current_head"
FRESH_REPLAY_TEMPLATE = "validation_replay"


def is_fresh_grant(grant: Any) -> bool:
    """True only for a grant minted by :func:`fresh_replay_authorization`."""

    return (
        isinstance(grant, Mapping)
        and grant.get("schema_id") == FRESH_REPLAY_GRANT_SCHEMA_ID
        and grant.get("mode") == FRESH_REPLAY_MODE
    )


def _predecessor_carries_nothing(predecessor: Any) -> bool:
    """An absent predecessor, or one with no changed path, has no bytes to pin."""

    if predecessor is None:
        return True
    return isinstance(predecessor, Mapping) and not predecessor.get("changed_path_hashes")


def fresh_replay_authorization(
    card: Mapping[str, Any], task_id: str
) -> dict[str, Any] | None:
    """Return the provider-free grant for a fresh replay card, else ``None``.

    ``None`` keeps every other card on its existing route.  A card that IS a
    fresh replay but cannot run deterministically raises ``ValueError`` with a
    named cause (the caller maps it to ``LaunchRejected``) instead of falling
    back to a provider: unknown is never success, and a replay never spends
    provider work.
    """

    if card.get("validation_only_replay_authorization") is not None:
        return None
    # ``work_kind`` is not a selector: the template's ``replay`` kind is stored
    # flattened (``task_templates._canonical_work_kind``) and the authenticated
    # provenance below already binds whatever value the card carries.
    if card.get("read_only") is not True:
        return None
    if card.get("allowed_writes") or card.get("required_outputs"):
        return None
    if not _predecessor_carries_nothing(card.get("rework_predecessor")):
        return None
    if task_templates.authenticated_template_name(card) != FRESH_REPLAY_TEMPLATE:
        return None
    card_task_id = str(card.get("task_id") or "")
    if card_task_id and card_task_id != task_id:
        raise ValueError("fresh_validation_replay_task_mismatch")
    validation = card.get("validation")
    if (
        not isinstance(validation, list)
        or not validation
        or not all(isinstance(command, str) and command.strip() for command in validation)
    ):
        raise ValueError("fresh_validation_replay_validation_missing")
    return {
        "schema_id": FRESH_REPLAY_GRANT_SCHEMA_ID,
        "mode": FRESH_REPLAY_MODE,
        "task_id": task_id,
        "template_id": FRESH_REPLAY_TEMPLATE,
        "one_episode_binding": True,
        "predecessor_request_id": "",
        "changed_path_hashes": {},
    }


def bind_committed_grant(
    grant: dict[str, Any] | None,
    card: Mapping[str, Any],
    request_id: str,
    repo: Path,
) -> dict[str, Any] | None:
    """Bind a fresh grant re-derived from the committed claim card to its episode.

    The task store mints a real grant already bound to the claim epoch, the
    request and the repository; a fresh grant is derived from the card itself,
    so the launch binds the same three facts here before comparing it with the
    pre-claim grant.  Any other value is returned unchanged, so a committed card
    that gained a real grant or a sealed predecessor still fails the equality.
    """

    if not is_fresh_grant(grant):
        return grant
    return {
        **dict(grant or {}),
        "next_claim_epoch": card.get("claim_epoch"),
        "request_id": request_id,
        "repo": str(Path(repo).resolve()),
    }


def workspace_card(card: Mapping[str, Any], grant: Any) -> Mapping[str, Any]:
    """The card a fresh replay provisions from: no predecessor to materialize."""

    if not is_fresh_grant(grant):
        return card
    return {key: value for key, value in card.items() if key != "rework_predecessor"}


def metadata_predecessor(card: Mapping[str, Any], grant: Any) -> dict[str, Any]:
    """The request packet's ``rework_predecessor``: empty for a fresh replay."""

    if is_fresh_grant(grant):
        return {}
    return dict(card["rework_predecessor"])
