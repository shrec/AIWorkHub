"""NF-2026-03309: hand a refused accept's real merge conflict back to its worker.

``accept_review`` refuses a ``review_ready`` candidate whose lines canonical
changed too (``promotion_merge_*`` with a named path) before any canonical
write. The manager used to reject and relaunch it by hand. This module wraps
``accept_review`` so that, once the accept has returned and released its locks,
the one return ``validation_auto_rework`` owns for a ``validation_failed``
candidate runs for it too. The refusal itself is unchanged: ``ok`` stays False
and the error text stays; the reply only gains ``automatic_return``.

Never started for a hand promotion or a manager correction: there the manager
is already working on the card.
"""

from __future__ import annotations

import contextvars
import functools
import logging
from typing import Any, Callable, TypeVar

logger = logging.getLogger(__name__)

_AcceptFn = TypeVar("_AcceptFn", bound=Callable[..., dict[str, Any]])


def returns_conflict(accept: _AcceptFn, *, hand_promotion: contextvars.ContextVar[Any]) -> _AcceptFn:
    """Wrap ``accept``: after a pre-write promotion-conflict refusal, run the automatic return."""

    @functools.wraps(accept)
    def wrapper(self: Any, request_id: str, task_id: str, **kwargs: Any) -> dict[str, Any]:
        result = accept(self, request_id, task_id, **kwargs)
        if (
            not isinstance(result, dict)
            or result.get("ok") is not False
            or result.get("error_class") != "promotion_conflict"
            or kwargs.get("manager_correction")
            or hand_promotion.get() is not None
        ):
            return result
        from . import validation_auto_rework

        try:
            outcome = validation_auto_rework.return_after_accept_conflict(
                self, request_id, task_id, result
            )
        except Exception as exc:  # noqa: BLE001 -- the refusal stands; the manager decides
            logger.warning(
                "promotion_conflict_return: no return for request %s: %s",
                request_id, type(exc).__name__,
            )
            return result
        return result if outcome is None else {**result, "automatic_return": outcome}

    return wrapper  # type: ignore[return-value]
