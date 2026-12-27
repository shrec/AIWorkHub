"""NF-2026-03258: a manual launch of a card that is already launching or running.

The launcher refuses a second launch of a card with ``duplicate_*:<request_id>``
and, for an unclaimed launch, names that request in ``duplicate_of_request_id``
without recording a launch blocker.  The manager's launch entry answers such a
refusal with the live run (``attached``) instead of an error, after proving the
live request belongs to the same task.  Background and reviewer launches never
pass through here and keep the refusal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_ATTACH_NOT_APPLIED_ARGS = ("owner_prompt", "adapter_id", "model")


def _live_request_state(manager: Any, task_id: str, request_id: str) -> str:
    """State of ``request_id`` when it is a live launch of ``task_id``, else ``""``.

    Fail closed: an unreadable ledger, another task's request or a request that
    is no longer active proves nothing, so the refusal stands.
    """

    from . import process_launcher

    try:
        live = manager._live.get(request_id)
        if live is not None and live.task_id == task_id and live.process.poll() is None:
            return "running"
        events = manager._request_events(request_id)
        if not events:
            return ""
        if str(manager._event_identity(events).get("task_id") or "") != task_id:
            return ""
        state = str(dict(process_launcher.stated_lifecycle_tail(events)[0]).get("state") or "")
    except (AttributeError, OSError, TypeError, ValueError):
        return ""
    return state if state in process_launcher.ACTIVE_PROCESS_STATES else ""


def attach_live_duplicate(
    manager: Any,
    task_id: str,
    result: Any,
    *,
    request_id: str | None,
    owner_prompt: str = "",
    adapter_id: str | None = None,
    model: str | None = None,
) -> Any:
    """Turn a verified ``duplicate_of_request_id`` refusal into an attach reply.

    Any other reply, and a refusal whose live request cannot be proven to be a
    live launch of this same task, is returned unchanged.  An attach starts
    nothing; ``owner_prompt``, ``adapter_id`` and ``model`` given with it are
    listed in ``not_applied``.
    """

    if not isinstance(result, Mapping) or result.get("ok") is True:
        return result
    live_id = result.get("duplicate_of_request_id")
    if not isinstance(live_id, str) or not live_id:
        return result
    state = _live_request_state(manager, task_id, live_id)
    if not state:
        return result
    given = {"owner_prompt": owner_prompt, "adapter_id": adapter_id, "model": model}
    not_applied = [name for name in _ATTACH_NOT_APPLIED_ARGS if given[name]]
    if request_id and request_id != live_id:
        from . import launch_request_reservation

        # The reserved id names the live run, so polling it leads there.
        launch_request_reservation.record_successor(manager, request_id, live_id)
    return {
        "ok": True,
        "attached": True,
        "request_id": live_id,
        "task_id": task_id,
        "runner": result.get("runner"),
        "topic": result.get("topic"),
        "adapter_id": result.get("adapter_id"),
        "state": state,
        "launch_implemented": result.get("launch_implemented"),
        "launch_enabled": True,
        "shell": False,
        "next_action": f"aiworkhub_agent_task_status(request_id={live_id})",
        **({"not_applied": not_applied} if not_applied else {}),
    }
