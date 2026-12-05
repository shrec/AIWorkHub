"""The AppContainer validation watchdog a fenced finalization can cancel (NF-2026-02478).

Field case: ``end_if_finalizer_dead`` recorded ``validation_failed:
validation_hung`` and fenced the request, yet the finalizer thread -- inside the
MCP server process, so its pid must never be killed -- kept waiting on its
validation child. It held the request lock and its dispatch ``_IN_FLIGHT``
entry, so every retry answered ``already_in_flight`` until a window reload.

A plain-backend command is cancelled through :func:`validation_stall.run_watched`'s
own ``cancel`` hook. The AppContainer backend instead takes its watchdog as a
parameter of ``wait_appcontainer_watched``, so that watchdog also fires on the
cancel event of the dispatched retry running on this thread.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from . import finalize_retry_dispatch
from . import validation_stall as _stall


class _CancellableWatchdog(_stall.StallWatchdog):
    """A :class:`validation_stall.StallWatchdog` that also fires on a fenced cancel.

    On fire ``wait_appcontainer_watched`` terminates the job (its own child
    tree) and raises ``ValidationStalled``, which ``run_validations`` then
    turns into :class:`finalize_retry_dispatch.FinalizationCancelled`.
    """

    def __init__(self, cancel: threading.Event, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cancel = cancel

    @property
    def poll_seconds(self) -> float:
        return min(super().poll_seconds, _stall.CANCEL_POLL_SECONDS)

    def check(self) -> bool:
        return self._cancel.is_set() or super().check()


def cancellable_watchdog(factory: Callable[[], Any] = _stall.StallWatchdog) -> Any:
    """``factory()`` unless this thread runs a cancellable finalization (NF-2026-02478)."""
    cancel = finalize_retry_dispatch.current_cancel_event()
    return factory() if cancel is None else _CancellableWatchdog(cancel)
