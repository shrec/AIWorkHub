"""Cancellation cause carriage for process_launcher (NF-2026-00744).

process_launcher is held at its size ceiling, so the launcher-side glue lives
here: a cancel row stamps the caller-asserted initiator next to the exact
reason, and the terminal event plus the card's failure evidence carry both,
classified once by ``terminal_failure_classification.cancel_cause``. An
initiator the caller did not assert stays ``unknown``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from . import terminal_failure_classification

_CANCEL_ROW_STATES = frozenset({"cancel_requested", "cancelled"})


def cancel_request_fields(reason: object, initiator: object) -> dict[str, str]:
    """The bounded exact ``reason`` plus its classified cause for a cancel row.

    ``reason`` keeps the row's existing key and bound; ``cancel_initiator``,
    ``cancel_reason`` and ``cancel_cause`` are the same fields the terminal
    event and card projection carry.
    """
    cause = terminal_failure_classification.cancel_cause(initiator=initiator, reason=reason)
    return {"reason": cause["cancel_reason"], **cause}


def latest_cancel_row(events: Iterable[Any]) -> Mapping[str, Any] | None:
    """The newest ``cancel_requested``/``cancelled`` row in one request's lineage."""
    found: Mapping[str, Any] | None = None
    for event in events:
        if isinstance(event, Mapping) and event.get("state") in _CANCEL_ROW_STATES:
            found = event
    return found


def terminal_cancel_cause(
    manager: Any, request_id: str, terminal_state: object, error: object,
) -> dict[str, str]:
    """``cancel_initiator``/``cancel_reason``/``cancel_cause`` for a cancelled
    (or editor-host request-cancelled) terminal outcome, else ``{}``.

    The durable request lineage is re-read here, at the point of use, so a
    cancel row appended while the supervisor was exiting is still seen.
    """
    if not terminal_failure_classification.cancel_cause_applies(terminal_state, error):
        return {}
    row = latest_cancel_row(manager._request_events(request_id)) or {}
    return terminal_failure_classification.cancel_cause(
        initiator=row.get("cancel_initiator"), reason=row.get("reason"), error=error,
    )


def cancel_event_fields(
    manager: Any,
    request_id: str,
    terminal_state: object,
    error: object,
    exit_code: int | None,
) -> dict[str, Any]:
    """The cancellation cause fields the terminal event spreads AFTER its
    ``terminal_event_authority`` triple.

    A cancelled outcome with a classified cause also reports
    ``cancelled:<cause>[:exit_code=<n>]`` as its ``error`` instead of
    ``cancelled:unclassified``; with no reason it is left exactly as it was.
    """
    cause: dict[str, Any] = dict(terminal_cancel_cause(manager, request_id, terminal_state, error))
    if cause and terminal_failure_classification.cancel_cause_applies(terminal_state):
        classified = terminal_failure_classification.cancelled_terminal_error(cause, exit_code=exit_code)
        if classified:
            cause["error"] = classified
    return cause
