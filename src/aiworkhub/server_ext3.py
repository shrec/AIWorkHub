"""NF-2026-00851: refuse a malformed or card-differing launch runner/topic up front.

``aiworkhub_agent_launch_task`` takes free-text ``runner``/``topic``.  The card
already owns both, so a supplied value is an assertion, never a decision.  A
value outside the identity grammar (whitespace included, which ``.strip()``
would otherwise hide) or differing from the card is refused HERE, before a
request id is reserved or any thread or launch blocker is started; recording a
launch blocker under the same malformed topic would fail on that very topic.
"""

from __future__ import annotations

from typing import Any

from . import core, runner_topic_policy, task_store

_SUPPLIED_ECHO_CHARS = 200


def _card_identity(task_id: str) -> dict[str, str]:
    """The card's stored runner/topic; empty strings when the card is unreadable."""

    try:
        card = task_store.get_task(core.repo_root(), task_id)
    except Exception:  # noqa: BLE001 - the launcher names an unreadable card itself
        card = None
    if not isinstance(card, dict):
        return {"runner": "", "topic": ""}
    return {field: str(card.get(field) or "") for field in ("runner", "topic")}


def launch_identity_refusal(
    task_id: str, runner: str | None, topic: str | None
) -> dict[str, Any] | None:
    """Typed refusal for a supplied runner/topic that is malformed or not the card's, else None.

    Only ``None`` and ``""`` mean omitted (the launcher then derives the card's
    value).  The refusal names the card's canonical runner and topic.
    """

    supplied = {
        field: value
        for field, value in (("runner", runner), ("topic", topic))
        if value is not None and value != ""
    }
    if not supplied:
        return None
    card = _card_identity(task_id)
    for field, raw in supplied.items():
        value = raw if isinstance(raw, str) else str(raw)
        reason = None
        if runner_topic_policy._is_malformed_identity_token(value) is not None:
            reason = "invalid_characters"
        elif card[field]:
            compared = value
            if field == "runner":
                # A catalog worker id folds onto the card's stored runner, as the launcher does.
                compared = core.canonical_runner_id(value, (card["runner"],)) or value
            if compared != card[field]:
                reason = "differs_from_card"
        if reason is not None:
            return {
                "ok": False,
                "task_id": task_id,
                "state": "refused",
                "error": "launch_identity_mismatch",
                "field": field,
                "supplied": value[:_SUPPLIED_ECHO_CHARS],
                "reason": reason,
                "card_runner": card["runner"],
                "card_topic": card["topic"],
                "next_action": "omit runner and topic, or pass the card's values exactly",
            }
    return None
