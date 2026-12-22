"""The capped relaunch's successor launch (NF-2026-02871), kept out of ``server``.

A reject's relaunch at the reject depth cap continues the card and launches
the successor.  Field report: past the 20-second dispatch bound the card was
continued in the background, yet its successor was never launched, and a
later ``aiworkhub_task_supersede(continue_capped=true)`` answered the
misleading ``continuation_not_capped``.  These helpers make the continuation
lead to the successor's launch on every route:

* a card already continued (a retried or racing continuation) launches the
  successor it was continued into, instead of stopping at a refusal;
* the supersede refusal for such a card names that successor;
* the late ``finish`` of a detached relaunch runs in the request's own
  context, as the thread route already runs its launch.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable

from . import capped_continuation, core, task_store

SUCCESSOR_NOT_PENDING = "continuation_successor_not_pending"
SUCCESSOR_UNREADABLE = "continuation_successor_unreadable"


def launch_successor_next_action(successor: str) -> str:
    """The exact follow-up call that launches ``successor``."""

    return f"aiworkhub_agent_launch_task(task_id={successor})"


def continuation_refusal_fields(exc: BaseException) -> dict[str, Any]:
    """Receipt fields a refused continuation adds: the successor of a card already continued."""

    if not isinstance(exc, capped_continuation.AlreadyContinued):
        return {}
    return {
        "successor_task_id": exc.successor,
        "next_action": launch_successor_next_action(exc.successor),
    }


def relaunch_already_continued(
    task_id: str,
    exc: capped_continuation.AlreadyContinued,
    *,
    adapter_id: str | None,
    launch_reply: Callable[[str, str | None], dict[str, Any]],
) -> dict[str, Any]:
    """Launch the successor ``task_id`` was already continued into; never raises.

    Only a ``pending`` successor is launched (``launch_reply`` is the server's
    one relaunch launch); any other state, or an unreadable store, is refused
    by name and still reports the continuation that landed.
    """

    continued = {
        "predecessor_task_id": task_id,
        "successor_task_id": exc.successor,
        "delta_digest": exc.delta_digest,
    }
    try:
        card = task_store.get_task(core.repo_root(), exc.successor)
    except Exception as error:  # noqa: BLE001 - the committed reject must still be reported
        return {
            "ok": False,
            "error": f"{SUCCESSOR_UNREADABLE}:{type(error).__name__}",
            "continued_capped": continued,
        }
    status = str((card or {}).get("status") or "") if isinstance(card, dict) else ""
    if status != "pending":
        return {
            "ok": False,
            "error": f"{SUCCESSOR_NOT_PENDING}:{exc.successor}:{status or 'missing'}",
            "continued_capped": continued,
            "next_action": f"aiworkhub_task_show(task_id={exc.successor})",
        }
    return {
        **launch_reply(exc.successor, adapter_id),
        "continued_capped": continued,
        "already_continued": True,
    }


def relaunch_if_continued(
    task_id: str,
    error: str,
    *,
    adapter_id: str | None,
    launch_reply: Callable[[str, str | None], dict[str, Any]],
) -> dict[str, Any] | None:
    """After a failed or raising continuation: launch its successor iff it landed.

    ``core.supersede_task`` commits the archive before its follow-up steps
    (needfix rebind, workspace reconcile, callbacks); one of those failing
    must not leave the landed successor unlaunched.  The live card is
    re-read; only a continuation :func:`capped_continuation.continued_successor`
    proves is launched, with the original ``error`` kept beside it.  ``None``
    when nothing is proven (an unreadable store included).
    """

    try:
        card, _error = core._live_card(task_id)
        continued = (
            capped_continuation.continued_successor(
                card, task_id, authority_repo=core.repo_root()
            )
            if isinstance(card, dict)
            else None
        )
    except Exception:  # noqa: BLE001 - nothing proven: the caller's refusal stands
        return None
    if continued is None:
        return None
    reply = relaunch_already_continued(
        task_id,
        capped_continuation.AlreadyContinued(*continued),
        adapter_id=adapter_id,
        launch_reply=launch_reply,
    )
    return {**reply, "continuation_error": error}


def in_request_context(
    finish: Callable[[str, dict[str, Any]], Any],
) -> Callable[[str, dict[str, Any]], Any]:
    """``finish`` bound to a copy of the calling request's context.

    ``launch_job.run_detached`` runs a late ``finish`` on its watcher thread,
    which starts with an empty context; the thread route of ``_bounded_launch``
    runs its launch in ``contextvars.copy_context()``.  The copy is taken here,
    on the request thread, and entered once, by whichever thread finishes.
    """

    context = contextvars.copy_context()

    def bound(request_id: str, reply: dict[str, Any]) -> Any:
        return context.run(finish, request_id, reply)

    return bound
