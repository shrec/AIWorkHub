"""Let running work finish BEFORE interpreter shutdown closes the thread pools.

NF-2026-03183. A ``daemon=False`` thread keeps the process alive, but
``threading._shutdown`` first runs the hooks registered with
``threading._register_atexit`` in REVERSE registration order --
``concurrent.futures.thread._python_exit`` and
``concurrent.futures.process._python_exit`` close every pool -- and only then
joins the non-daemon threads. The surviving work thread then fails its next
``ThreadPoolExecutor`` submit/map with ``RuntimeError: cannot schedule new
futures after interpreter shutdown``.

This module registers one hook AFTER those two modules are imported, so it
runs BEFORE them: it joins the threads started through
:func:`start_work_thread` (never every non-daemon thread: an idle executor
worker never ends) and then runs the :func:`on_exit` callables. Exit time does
not grow: the interpreter already waited for these threads.
"""

from __future__ import annotations

import threading
import weakref
from collections.abc import Callable
from typing import Any

# Reentrant: work that runs on the starting thread may start work of its own.
_LOCK = threading.RLock()
_THREADS: weakref.WeakSet[Any] = weakref.WeakSet()
_CALLS: list[Callable[[], object]] = []
_HOOKED = False


def _hook_once() -> None:
    """Register the exit hook once, after the pool modules registered theirs."""
    global _HOOKED
    if _HOOKED:
        return
    # Imported first so their hooks are registered earlier than ours.
    import concurrent.futures.process  # noqa: F401
    import concurrent.futures.thread  # noqa: F401

    threading._register_atexit(_run_exit)  # type: ignore[attr-defined]
    _HOOKED = True


def start_work_thread(thread: Any) -> Any:
    """Remember ``thread`` so exit joins it before the pools close, then start it.

    Registered and started under the lock, so the exit hook never sees a thread
    that is registered but not yet running.
    """
    with _LOCK:
        _hook_once()
        _THREADS.add(thread)
        thread.start()
    return thread


def on_exit(call: Callable[[], object]) -> None:
    """Run ``call`` at exit after the registered threads ended, before pools close."""
    with _LOCK:
        _hook_once()
        _CALLS.append(call)


def _alive(thread: Any) -> bool:
    try:
        return bool(thread.is_alive())
    except Exception:  # noqa: BLE001 -- a broken thread object must not stop the hook
        return False


def _run_exit() -> None:
    """Join live registered threads, then run the callables, until none is left."""
    me = threading.current_thread()
    unjoinable: set[int] = set()
    while True:
        with _LOCK:
            threads = [
                t for t in list(_THREADS)
                if t is not me and id(t) not in unjoinable and _alive(t)
            ]
            calls = [] if threads else _CALLS[:]
            if not threads:
                _CALLS.clear()
        if not threads and not calls:
            return
        for thread in threads:
            try:
                thread.join()
            except Exception:  # noqa: BLE001 -- never skip the pool-closing hooks after us
                unjoinable.add(id(thread))
        for call in calls:
            try:
                call()
            except Exception:  # noqa: BLE001 -- one failing callable must not skip the rest
                pass
