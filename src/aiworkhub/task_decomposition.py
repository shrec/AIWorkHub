"""Plan contract for ``aiworkhub_task_create_plan``: shape, order, and the run.

The shape check, cycle check and creation order are pure.  ``run_plan`` drives
the three stages (check every card, create in dependency order, launch the
ready ones) through callables the server supplies, so this module never
imports the server and never touches the task store itself.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import inspect
from enum import Enum
from typing import Any, Callable, Mapping

from . import task_plan

MAX_PLAN_CARDS = 32
# Parameters of the single-card tool that are reply shaping, not card fields.
_NOT_CARD_FIELDS = frozenset({"echo_card"})


class ApprovalActionClass(str, Enum):
    ARCHITECTURE_BROAD_REFACTOR = "architecture_broad_refactor"
    DEPENDENCY_TOOLCHAIN_CHANGE = "dependency_toolchain_change"
    DESTRUCTIVE_STORAGE = "destructive_storage"
    SECURITY_SENSITIVE_CHANGE = "security_sensitive_change"
    RELEASE_PROMOTION = "release_promotion"
    LOW_CONFIDENCE_LARGE_DECOMPOSITION = "low_confidence_large_decomposition"


APPROVAL_ACTION_CLASSES = tuple(action.value for action in ApprovalActionClass)


class TaskDecompositionError(ValueError):
    pass


def plan_fields(tool: Callable[..., Any]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(allowed, required)`` card keys, read from the single-card tool's signature."""

    parameters = inspect.signature(tool).parameters
    allowed = tuple(name for name in parameters if name not in _NOT_CARD_FIELDS)
    required = tuple(
        name for name in allowed if parameters[name].default is inspect.Parameter.empty
    )
    return allowed, required


def _refusal(index: int | None, task_id: str, error: str) -> dict[str, Any]:
    return {"index": index, "task_id": task_id, "error": error}


def _card_id(card: Any) -> str:
    value = card.get("task_id") if isinstance(card, Mapping) else None
    return value if isinstance(value, str) else ""


def sibling_dependencies(cards: list[Any]) -> dict[str, list[str]]:
    """Each card id -> the ids of other cards of this plan it depends on, in its own order."""

    ids = {_card_id(card) for card in cards} - {""}
    edges: dict[str, list[str]] = {}
    for card in cards:
        task_id = _card_id(card)
        if not task_id or task_id in edges:
            continue
        try:
            declared = task_plan.normalize_depends_on(card.get("depends_on"))
        except task_plan.TaskPlanError:
            declared = []  # the card's own create check refuses a malformed depends_on
        edges[task_id] = [dependency for dependency in declared if dependency in ids]
    return edges


def plan_order(cards: list[Any]) -> list[str]:
    """Task ids with every card after the siblings it depends on, else in the given order."""

    edges = sibling_dependencies(cards)
    state: dict[str, int] = {}
    placed: list[str] = []

    def visit(task_id: str, path: list[str]) -> None:
        if state.get(task_id) == 2:
            return
        if state.get(task_id) == 1:
            cycle = path[path.index(task_id):]
            members = sorted(cycle) if len(cycle) > 1 else cycle * 2
            raise TaskDecompositionError("plan_dependency_cycle:" + ",".join(members))
        state[task_id] = 1
        for dependency in edges[task_id]:
            visit(dependency, [*path, task_id])
        state[task_id] = 2
        placed.append(task_id)

    for task_id in edges:
        visit(task_id, [])
    return placed


def check_plan(
    cards: Any, allowed: tuple[str, ...], required: tuple[str, ...]
) -> tuple[list[dict[str, Any]], list[str]]:
    """``(refusals, order)``: every shape, duplicate, self-dependency and cycle refusal."""

    if not isinstance(cards, list) or not 1 <= len(cards) <= MAX_PLAN_CARDS:
        return [_refusal(
            None, "", f"plan_cards_invalid:expected_1_to_{MAX_PLAN_CARDS}_objects"
        )], []
    refusals: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, card in enumerate(cards):
        if not isinstance(card, Mapping):
            refusals.append(_refusal(index, "", f"plan_card_invalid:{index}:not_an_object"))
            continue
        task_id = _card_id(card)
        for name in sorted(str(key) for key in card if key not in allowed):
            refusals.append(_refusal(index, task_id, f"plan_card_invalid:{index}:unknown_field:{name}"))
        for name in required:
            if name not in card:
                refusals.append(_refusal(index, task_id, f"plan_card_invalid:{index}:missing_field:{name}"))
        if task_id and task_id in seen:
            refusals.append(_refusal(index, task_id, f"plan_duplicate_task_id:{task_id}"))
        seen.add(task_id)
    if refusals:
        return refusals, []
    try:
        return [], plan_order(cards)
    except TaskDecompositionError as exc:
        members = str(exc).split(":", 1)[1].split(",")
        index = next(i for i, card in enumerate(cards) if _card_id(card) in members)
        return [_refusal(index, _card_id(cards[index]), str(exc))], []


def _reply_error(reply: Mapping[str, Any]) -> str:
    return str(reply.get("error") or reply.get("stderr") or "task_create_refused")


def _call(step: Callable[[Any], Any], argument: Any) -> Mapping[str, Any]:
    """One callable step; an exception or a non-object reply becomes a refusal reply."""

    try:
        reply = step(argument)
    except Exception as exc:  # reported against the card, never raised out of the plan
        return {"ok": False, "error": f"plan_step_exception:{type(exc).__name__}: {exc}"}
    if not isinstance(reply, Mapping):
        return {"ok": False, "error": "plan_step_reply_invalid"}
    return reply


MAX_PARALLEL_LAUNCHES = 8


def _launch_outcome(task_id: str, future: concurrent.futures.Future[Any]) -> dict[str, Any]:
    try:
        reply = future.result()
    except Exception as exc:  # the creates stand; the failure is reported per card
        return {
            "task_id": task_id,
            "ok": False,
            "error": f"launch_exception:{type(exc).__name__}: {exc}",
        }
    reply = reply if isinstance(reply, Mapping) else {}
    if reply.get("ok") is True:
        return {"task_id": task_id, "ok": True, "request_id": reply.get("request_id")}
    if reply.get("ok") is None and reply.get("state") == "dispatching":
        # The launch goes on in the background; this is not a refusal.
        return {
            "task_id": task_id,
            "ok": None,
            "state": "dispatching",
            "request_id": reply.get("request_id"),
        }
    error = (
        reply.get("error") or reply.get("blocked_reason")
        or reply.get("stderr") or "launch_refused"
    )
    return {"task_id": task_id, "ok": False, "error": str(error)}


def _launch_all(
    order: list[str], edges: Mapping[str, list[str]], launch: Callable[[str], Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    waiting = [task_id for task_id in order if edges.get(task_id)]
    ready = [task_id for task_id in order if not edges.get(task_id)]
    if not ready:
        return [], waiting
    # Each launch may take about 20 s, so the ready cards launch at the same
    # time; results stay in plan order and one raising launch affects no other.
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(MAX_PARALLEL_LAUNCHES, len(ready))
    ) as pool:
        futures = [
            (task_id, pool.submit(contextvars.copy_context().run, launch, task_id))
            for task_id in ready
        ]
        launched = [_launch_outcome(task_id, future) for task_id, future in futures]
    return launched, waiting


def run_plan(
    cards: Any,
    *,
    allowed: tuple[str, ...],
    required: tuple[str, ...],
    validate: Callable[[Any], Any],
    create: Callable[[Any], Any],
    launch: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Check every card, create in dependency order, then launch the ready cards.

    ``validate`` and ``create`` take one card and return the single-card tool's
    reply; ``validate`` must write nothing.  ``launch`` is None when the caller
    did not ask for launches.
    """

    refusals, order = check_plan(cards, allowed, required)
    if not refusals:
        for index, card in enumerate(cards):
            reply = _call(validate, card)
            if reply.get("ok") is not True:
                refusal = _refusal(index, _card_id(card), _reply_error(reply))
                if reply.get("violations"):
                    refusal["violations"] = reply["violations"]
                refusals.append(refusal)
    if refusals:
        return {"ok": False, "error": "plan_refused", "refusals": refusals, "created": []}

    by_id = {_card_id(card): card for card in cards}
    created: list[dict[str, Any]] = []
    for position, task_id in enumerate(order):
        reply = _call(create, by_id[task_id])
        if reply.get("ok") is not True:
            return {
                "ok": False,
                "error": "plan_create_stopped",
                "created": [entry["task_id"] for entry in created],
                "failed": {"task_id": task_id, "error": _reply_error(reply)},
                "not_created": order[position + 1:],
                "next_action": (
                    f"Correct card {task_id} (or the card it conflicts with) and send "
                    "the same plan again: cards already created come back as "
                    "existing_identical and the rest are created."
                ),
            }
        created.append({
            "task_id": task_id,
            "receipt_state": reply.get("receipt_state"),
            "warnings": {
                key: value for key, value in reply.items() if "warning" in str(key) and value
            },
        })
    launched: list[dict[str, Any]] = []
    waiting: list[str] = []
    if launch is not None:
        launched, waiting = _launch_all(order, sibling_dependencies(cards), launch)
    return {
        "ok": True,
        "created": created,
        "order": order,
        "launched": launched,
        "waiting": waiting,
    }


__all__ = [
    "APPROVAL_ACTION_CLASSES",
    "ApprovalActionClass",
    "MAX_PLAN_CARDS",
    "TaskDecompositionError",
    "check_plan",
    "plan_fields",
    "plan_order",
    "run_plan",
    "sibling_dependencies",
]
