"""NF-2026-02537: batch form of ``aiworkhub_task_retry_terminal``.

Measured 2026-12-05/06 on a hosted project: four cards parked by a weekly quota
limit needed eight manager calls to requeue (four ``task_retry_terminal`` plus
four ``agent_launch_task``).  ``items=[...]`` with ``relaunch=true`` does it in
one call.

``server.py`` only parses and dispatches; this module owns the target and batch
shape checks, the per-item loop and the relaunch pass.  Its collaborators are
injected, so it never imports ``server`` (no import cycle) and a test drives it
with fakes:

* ``retry_one(item)`` -- the exact single-card receipt path, so every row is the
  receipt, or the refusal reason, the single-card call returns for that item;
* ``launch_one(task_id)`` -- the launch path behind ``aiworkhub_agent_launch_task``
  with the derived launch identity.  It takes the launch lock itself, and the
  dual AIWORKHUB_ALLOW_LAUNCH/AIWORKHUB_ALLOW_WRITES gate stays inside it, so
  the gate is enforced per launch;
* ``lifecycle_lock`` -- held around one item's retry only and released before
  any launch runs (NF-2026-02573: a launch never runs under the lifecycle lock;
  the documented lock order is lifecycle -> launch, and here the two are never
  even nested).

Fail closed: an invalid batch shape is refused before any item runs; one bad
item never fails the others; a launch refusal never undoes that item's requeue.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any

SCHEMA_ID = "aiworkhub.retry_terminal_batch.v1"
MAX_ITEMS = 25
ITEM_FIELDS: tuple[str, ...] = ("task_id", "request_id", "terminal_substatus")
MAX_ERROR_CHARS = 500
MAX_ECHO_CHARS = 120

# Named refusals; each says which rule the call broke.
TARGET_AMBIGUOUS = "retry_terminal_target_ambiguous"
TARGET_MISSING = "retry_terminal_target_missing"
RELAUNCH_REQUIRES_ITEMS = "retry_terminal_relaunch_requires_items"
ITEMS_NOT_LIST = "retry_terminal_batch_items_not_list"
ITEMS_EMPTY = "retry_terminal_batch_items_empty"
ITEMS_TOO_MANY = "retry_terminal_batch_items_too_many"
ITEM_NOT_OBJECT = "retry_terminal_batch_item_not_object"
ITEM_FIELD_MISSING = "retry_terminal_batch_item_field_missing"
ITEM_FIELD_UNKNOWN = "retry_terminal_batch_item_field_unknown"
ITEM_DUPLICATE_TASK_ID = "retry_terminal_batch_duplicate_task_id"


def _refusal(error: str, **detail: Any) -> dict[str, Any]:
    return {"schema_id": SCHEMA_ID, "ok": False, "error": error, **detail}


def _given(value: object) -> bool:
    return bool(str(value or "").strip())


def target_refusal(
    *,
    task_id: object,
    request_id: object,
    terminal_substatus: object,
    items: object,
    relaunch: object,
) -> dict[str, Any] | None:
    """Refuse both, or neither, of the single-card arguments and ``items``.

    ``None`` means the call names exactly one target form: the single-card
    arguments (``items`` absent) or ``items`` (single-card arguments empty).
    ``relaunch`` belongs to the batch form only, so the single-card call keeps
    its exact reply.
    """

    single = any(_given(value) for value in (task_id, request_id, terminal_substatus))
    if items is not None and single:
        return _refusal(
            TARGET_AMBIGUOUS,
            detail="pass items or task_id/request_id/terminal_substatus, never both",
        )
    if items is None and not _given(task_id):
        return _refusal(
            TARGET_MISSING,
            detail="pass task_id/request_id/terminal_substatus or items",
        )
    if items is None and bool(relaunch):
        return _refusal(RELAUNCH_REQUIRES_ITEMS, detail="relaunch=true needs items")
    return None


def shape_refusal(items: object) -> dict[str, Any] | None:
    """The whole batch's shape check, run before any item; ``None`` when valid."""

    if not isinstance(items, list):
        return _refusal(ITEMS_NOT_LIST, got=type(items).__name__)
    if not items:
        return _refusal(ITEMS_EMPTY, limit=MAX_ITEMS)
    if len(items) > MAX_ITEMS:
        return _refusal(ITEMS_TOO_MANY, limit=MAX_ITEMS, got=len(items))
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            return _refusal(ITEM_NOT_OBJECT, index=index, got=type(item).__name__)
        unknown = sorted(str(key)[:MAX_ECHO_CHARS] for key in item if key not in ITEM_FIELDS)
        if unknown:
            return _refusal(
                ITEM_FIELD_UNKNOWN,
                index=index,
                fields=unknown[: len(ITEM_FIELDS) + 1],
                allowed=list(ITEM_FIELDS),
            )
        for field in ITEM_FIELDS:
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                return _refusal(ITEM_FIELD_MISSING, index=index, field=field)
        task_id = str(item["task_id"]).strip()
        if task_id in seen:
            return _refusal(
                ITEM_DUPLICATE_TASK_ID, index=index, task_id=task_id[:MAX_ECHO_CHARS]
            )
        seen.add(task_id)
    return None


def _reason(reply: Mapping[str, Any], default: str) -> str:
    for key in ("error", "blocked_reason", "stderr"):
        value = reply.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_ERROR_CHARS]
    return default


def _retry_row(task_id: str, reply: object) -> dict[str, Any]:
    """The single-card receipt as-is, or ``{task_id, ok: false, error}``."""

    if isinstance(reply, Mapping) and reply.get("ok") is True:
        return dict(reply)
    if not isinstance(reply, Mapping):
        return {"task_id": task_id, "ok": False, "error": "retry_terminal_reply_invalid"}
    return {"task_id": task_id, "ok": False, "error": _reason(reply, "retry_terminal_refused")}


def launch_projection(reply: object) -> dict[str, Any]:
    """A compact launch outcome: its request id and state, or the refusal."""

    if not isinstance(reply, Mapping):
        return {"ok": False, "error": "relaunch_reply_invalid"}
    if reply.get("ok") is not True:
        return {"ok": False, "error": _reason(reply, "relaunch_refused")}
    projected: dict[str, Any] = {"ok": True}
    for key in ("request_id", "state"):
        value = reply.get(key)
        if value not in (None, ""):
            projected[key] = value
    return projected


def run_batch(
    items: list[Mapping[str, Any]],
    *,
    retry_one: Callable[[Mapping[str, Any]], object],
    lifecycle_lock: AbstractContextManager[Any],
    launch_one: Callable[[str], object] | None = None,
) -> dict[str, Any]:
    """Retry every item, then (``launch_one`` given) launch every requeued one.

    Rows keep input order.  Each retry runs alone under ``lifecycle_lock``,
    released before the next item and before any launch.  Launches run one at
    a time: the launch lock serializes them anyway, so a pool buys nothing.
    """

    refusal = shape_refusal(items)
    if refusal is not None:
        return refusal
    rows: list[dict[str, Any]] = []
    for item in items:
        task_id = str(item["task_id"]).strip()
        try:
            with lifecycle_lock:
                reply = retry_one(item)
        except Exception as exc:  # noqa: BLE001 -- one bad item never fails the others
            rows.append(
                {"task_id": task_id, "ok": False, "error": f"retry_terminal_raised:{type(exc).__name__}"}
            )
            continue
        rows.append(_retry_row(task_id, reply))
    ok_count = sum(1 for row in rows if row.get("ok") is True)
    reply_body: dict[str, Any] = {
        "schema_id": SCHEMA_ID,
        # True only when every item requeued; the rows carry each outcome.
        "ok": ok_count == len(rows),
        "items": rows,
        "count": len(rows),
        "ok_count": ok_count,
        "relaunch": launch_one is not None,
    }
    if launch_one is None:
        return reply_body
    launched_count = 0
    for item, row in zip(items, rows):
        if row.get("ok") is not True:
            continue
        task_id = str(item["task_id"]).strip()
        try:
            launch = launch_projection(launch_one(task_id))
        except Exception as exc:  # noqa: BLE001 -- a launch failure never undoes the requeue
            launch = {"ok": False, "error": f"relaunch_raised:{type(exc).__name__}"}
        row["launch"] = launch
        if launch.get("ok") is True:
            launched_count += 1
    reply_body["launched_count"] = launched_count
    return reply_body
