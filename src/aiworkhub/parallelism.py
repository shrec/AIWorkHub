"""Shared, bounded CPU-capacity policy for internal worker pools."""

from __future__ import annotations

import concurrent.futures
import multiprocessing
import os
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, TypeVar


_Job = TypeVar("_Job")
_Result = TypeVar("_Result")

_POOL_DEPTH: ContextVar[int] = ContextVar("aiworkhub_pool_depth", default=0)


def get_cpu_capacity() -> int:
    """Return process-visible CPU capacity, preferring affinity to host size."""

    try:
        affinity = os.sched_getaffinity(0)
        if affinity:
            return len(affinity)
    except (AttributeError, OSError, NotImplementedError):
        pass
    return max(1, int(os.cpu_count() or 1))


def pool_is_nested() -> bool:
    """Return whether the current execution context already owns a pool."""

    return _POOL_DEPTH.get() > 0


@contextmanager
def worker_pool_scope() -> Iterator[None]:
    """Mark a bounded pool lifetime so nested sizing remains serial."""

    token = _POOL_DEPTH.set(_POOL_DEPTH.get() + 1)
    try:
        yield
    finally:
        _POOL_DEPTH.reset(token)


@dataclass(frozen=True, slots=True)
class WorkerSelection:
    available_cpus: int
    selected_workers: int
    reserve: int
    ceiling: int
    nested: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "available_cpus": self.available_cpus,
            "selected_workers": self.selected_workers,
            "reserve": self.reserve,
            "ceiling": self.ceiling,
            "nested": self.nested,
            "reason": self.reason,
        }


def compute_worker_count(
    *,
    candidate_count: int,
    reserve: int = 1,
    ceiling: int | None = None,
    soft_max: int | None = None,
    min_candidates: int = 2,
) -> tuple[int, WorkerSelection]:
    """Select a deterministic, bounded width and return truthful telemetry."""

    capacity = max(1, int(get_cpu_capacity()))
    effective_reserve = max(0, int(reserve))
    if capacity > 1:
        effective_reserve = max(1, effective_reserve)

    adaptive_ceiling = max(1, capacity - effective_reserve)
    applied_ceiling = adaptive_ceiling
    if ceiling is None:
        if soft_max is not None:
            applied_ceiling = min(applied_ceiling, max(1, int(soft_max)))
    else:
        applied_ceiling = min(applied_ceiling, max(1, int(ceiling)))

    nested = pool_is_nested()

    if nested:
        reason = "nested_invocation_serial"
        workers = 1
    elif capacity <= 1:
        reason = "single_cpu_serial"
        workers = 1
    elif candidate_count < max(1, int(min_candidates)):
        reason = "below_min_candidates"
        workers = 1
    else:
        workers = min(
            applied_ceiling,
            max(1, int(candidate_count)),
        )
        reason = "capacity_based" if workers > 1 else "effective_single_worker"

    selection = WorkerSelection(
        available_cpus=capacity,
        selected_workers=int(workers),
        reserve=effective_reserve,
        ceiling=applied_ceiling,
        nested=nested,
        reason=reason,
    )
    return int(workers), selection


def spawn_bootstrap_in_progress() -> bool:
    """True while the current process is inside multiprocessing spawn bootstrap.

    ``multiprocessing`` sets ``current_process()._inheriting`` only during the
    handshake a freshly spawned child re-executes before importing and running
    its target.  Constructing a nested ``ProcessPoolExecutor`` from inside that
    window would re-enter the spawn bootstrap and deadlock or corrupt the
    pickle protocol, so callers must detect it *before* pool construction and
    fall back to deterministic sequential work.
    """

    return bool(getattr(multiprocessing.current_process(), "_inheriting", False))


def process_map(
    function: Callable[[_Job], _Result],
    jobs: Sequence[_Job],
    *,
    min_jobs: int,
    bootstrap_busy: Callable[[], bool] = spawn_bootstrap_in_progress,
) -> tuple[list[_Result], dict[str, Any]]:
    """``[function(job) for job in jobs]`` on a core-count-sized spawn pool, else inline.

    For CPU-bound work: ``function`` is a module-level callable that writes
    nothing. A quarter of the visible CPUs is held back, and below ``min_jobs``
    the pool's start-up would cost more than the work. Every fallback is named
    in the returned telemetry; the results are the same either way.
    """

    workers, selection = compute_worker_count(
        candidate_count=len(jobs),
        reserve=max(1, -(-get_cpu_capacity() // 4)),
        min_candidates=min_jobs,
    )
    telemetry: dict[str, Any] = {"backend": "sequential", **selection.to_dict()}
    reason = "fallback_spawn_bootstrap_in_progress"
    if workers > 1 and not bootstrap_busy():
        try:
            with worker_pool_scope(), concurrent.futures.ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
            ) as executor:
                results = list(executor.map(
                    function, jobs, chunksize=max(1, len(jobs) // (workers * 4)),
                ))
            return results, {**telemetry, "backend": "process_pool"}
        except (OSError, BrokenProcessPool) as exc:
            reason = f"fallback_{type(exc).__name__}"
    if workers > 1:
        telemetry.update(backend="sequential_fallback", selected_workers=1, reason=reason)
    return [function(job) for job in jobs], telemetry
