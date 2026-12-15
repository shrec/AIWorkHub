"""Launch pre-claim phase timings and the incremental launch collision guard.

NF-2026-02570: ``aiworkhub_agent_launch_task`` spent 1-9 minutes before
``claim_start`` while the post-claim start took 3 s, and no receipt said where.

Timings
    ``recording(task_id)`` opens one recorder per launch in a ``ContextVar``
    (threads the launch starts never inherit it).  ``lap(phase)`` closes the
    named stretch: the monotonic time since the previous mark is charged to
    ``phase``.  The vocabulary is fixed in ``PRE_CLAIM_PHASES`` and an unknown
    name is a programming error.  ``mark_claim()`` closes the last pre-claim
    stretch and freezes the report, so every later lifecycle event of the
    launch and the reply carry the same object.  A phase the launch never
    reached is ``None``, never ``0``.  With no recorder active every call is a
    no-op, so the marks cost nothing outside a launch.  Each stretch also
    records the launching thread's CPU time (``thread_cpu_seconds`` per phase,
    ``thread_cpu_total_seconds`` overall): wall much greater than thread CPU
    means the phase waited (GIL held by another MCP-server thread, a lock, IO
    or a child process); wall roughly equal to CPU means it computed.

Incremental collision guard
    ``launch_collision_report`` is the single owner of the launch collision
    verdict; ``core.launch_collision_guard`` reads the active cards and
    delegates here.  The verdict is a pure function of a projection of the
    active card set (id, lifecycle, scope ownership, ``allowed_writes``) plus
    the candidate, the repository and the code computing it.  It is memoised
    in a bounded LRU keyed by the sha256 of exactly that projection; any
    change misses and runs the full check, an input whose shape the
    projection cannot describe is never cached (fail closed), and an error
    (unknown candidate) is never cached.  Hits and misses are counted.
"""

from __future__ import annotations

import contextvars
import copy
import functools
import hashlib
import json
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping

from . import core

SCHEMA_ID = "aiworkhub.launch_phase_timings.v1"
REPLY_KEY = "launch_phase_timings"
# ``dominant_phase`` is the largest lapped phase, or this value when the
# ``unattributed_seconds`` (time no mark claimed) strictly exceeds it, or None
# when nothing was spent at all.
DOMINANT_UNATTRIBUTED = "unattributed"

# Launch order.  Each name is the stretch that ENDS at its mark; a skipped
# mark charges its time to the next mark that does fire.
PRE_CLAIM_PHASES: tuple[str, ...] = (
    "launch_identity",  # entry -> preflight: prompt bound, identity, gates
    "card_read",  # card read, identity tokens, lifecycle checks
    "dependency_gate",  # launch_dependency_gate (NF-2026-02449)
    "scope_contract",  # allowed-writes scope, required outputs, path contract
    "repo_policy",
    "toolchain_authority",
    "relaunch_refusal",
    "collision_guard",
    "dependency_inputs",  # depends_on outputs declared as immutable inputs
    "workforce_admission",  # workforce identity, memory admission, read surface
    "project_context",  # prompt bundle: project context collection
    "launch_preflight",  # provider env, sandbox read surface, unwinnable refusal
    "launch_reservation",  # ledger snapshot, reconcile, admission, starting row
    "workspace_creation",  # worktree, prepare, residual manifest, overlays
    "worker_runtime_and_prompt",  # worker MCP runtime, prefetch, prompt assembly
    "adapter_plan_and_claim",  # adapter plan, sandbox argv, manifest, claim_start
)
CLAIM_PHASE = "adapter_plan_and_claim"
_PHASE_SET = frozenset(PRE_CLAIM_PHASES)
_UNANNOTATED_STATES = frozenset({"starting"})

# Monotonic clock; a test substitutes a counting clock here.
CLOCK: Callable[[], float] = time.monotonic
# CPU time of the calling thread (the recorder's owner); substitutable like CLOCK.
CPU_CLOCK: Callable[[], float] = time.thread_time


def _check_phase(phase: str) -> None:
    if phase not in _PHASE_SET:
        raise ValueError(f"unknown_launch_phase:{phase}")


class LaunchPhaseRecorder:
    """Monotonic lap recorder owned by exactly one launch on one thread."""

    def __init__(
        self,
        task_id: str,
        clock: Callable[[], float],
        cpu_clock: Callable[[], float] | None = None,
    ) -> None:
        self.task_id = task_id
        self._clock = clock
        self._cpu_clock = CPU_CLOCK if cpu_clock is None else cpu_clock
        self._start = clock()
        self._last = self._start
        self._cpu_start = self._cpu_clock()
        self._cpu_last = self._cpu_start
        self._phases: dict[str, float] = {}
        self._cpu_phases: dict[str, float] = {}
        self._frozen: dict[str, Any] | None = None
        self._persisted: dict[str, Any] | None = None
        self.collision_guard_cache = {"hits": 0, "misses": 0, "uncacheable": 0}

    def lap(self, phase: str) -> None:
        _check_phase(phase)
        if self._frozen is not None:
            return
        now = self._clock()
        cpu_now = self._cpu_clock()
        self._phases[phase] = self._phases.get(phase, 0.0) + max(0.0, now - self._last)
        self._cpu_phases[phase] = self._cpu_phases.get(phase, 0.0) + max(
            0.0, cpu_now - self._cpu_last
        )
        self._last = now
        self._cpu_last = cpu_now

    def mark_claim(self) -> None:
        if self._frozen is None:
            self.lap(CLAIM_PHASE)
            self._frozen = self._build(
                claim_reached=True, end=self._last, cpu_end=self._cpu_last
            )

    def _build(self, *, claim_reached: bool, end: float, cpu_end: float) -> dict[str, Any]:
        reached = dict(self._phases)
        cpu_reached = dict(self._cpu_phases)
        total = max(0.0, end - self._start)
        unattributed = max(0.0, total - sum(reached.values()))
        dominant = (
            max(reached, key=lambda name: (reached[name], -PRE_CLAIM_PHASES.index(name)))
            if reached
            else None
        )
        # Time no mark claimed outweighing every lapped phase is named, never
        # hidden behind a minor phase (see DOMINANT_UNATTRIBUTED).
        if unattributed > (reached[dominant] if dominant is not None else 0.0):
            dominant = DOMINANT_UNATTRIBUTED
        return {
            "schema_id": SCHEMA_ID,
            "clock": "monotonic",
            "unit": "seconds",
            "claim_reached": claim_reached,
            "phases": {
                name: (round(reached[name], 6) if name in reached else None)
                for name in PRE_CLAIM_PHASES
            },
            "unattributed_seconds": round(unattributed, 6),
            "total_seconds": round(total, 6),
            "dominant_phase": dominant,
            "collision_guard_cache": dict(self.collision_guard_cache),
            "thread_cpu_seconds": {
                name: (round(cpu_reached[name], 6) if name in cpu_reached else None)
                for name in PRE_CLAIM_PHASES
            },
            "thread_cpu_total_seconds": round(max(0.0, cpu_end - self._cpu_start), 6),
        }

    def snapshot(self) -> dict[str, Any]:
        if self._frozen is not None:
            return self._frozen
        return self._build(claim_reached=False, end=self._clock(), cpu_end=self._cpu_clock())

    def persisted_snapshot(self) -> dict[str, Any]:
        self._persisted = self.snapshot()
        return self._persisted

    def reply_report(self) -> dict[str, Any]:
        """The frozen claim report, else the last persisted one, else a fresh one."""
        if self._frozen is not None:
            return self._frozen
        if self._persisted is not None:
            return self._persisted
        return self.snapshot()


_ACTIVE: contextvars.ContextVar[LaunchPhaseRecorder | None] = contextvars.ContextVar(
    "aiworkhub_launch_phase_recorder", default=None
)


@contextmanager
def recording(task_id: str) -> Iterator[LaunchPhaseRecorder]:
    """Record one launch's pre-claim phases for the duration of the block."""
    recorder = LaunchPhaseRecorder(str(task_id or ""), CLOCK, CPU_CLOCK)
    token = _ACTIVE.set(recorder)
    try:
        yield recorder
    finally:
        _ACTIVE.reset(token)


def active() -> LaunchPhaseRecorder | None:
    return _ACTIVE.get()


def lap(phase: str) -> None:
    """Close the stretch named ``phase`` on the active launch, if any."""
    _check_phase(phase)
    recorder = _ACTIVE.get()
    if recorder is not None:
        recorder.lap(phase)


def mark_claim() -> None:
    """The canonical claim committed: close the last phase and freeze."""
    recorder = _ACTIVE.get()
    if recorder is not None:
        recorder.mark_claim()


def annotate_event(event: dict[str, Any]) -> dict[str, Any]:
    """Return ``event`` carrying the timings when it is this launch's own row.

    Only a lifecycle row (it has a ``state``) of the launching task gains the
    field.  The ``starting`` reservation is left byte-identical because claim
    binding snapshots it, and runtime notices / other requests' rows written
    during the launch (reconciliation) are never touched.
    """
    recorder = _ACTIVE.get()
    if (
        recorder is None
        or str(event.get("task_id") or "") != recorder.task_id
        or not event.get("state")
        or event.get("state") in _UNANNOTATED_STATES
        or event.get("event_kind")
        or REPLY_KEY in event
    ):
        return event
    return {**event, REPLY_KEY: copy.deepcopy(recorder.persisted_snapshot())}


def attach(result: Any, recorder: LaunchPhaseRecorder) -> Any:
    """Put the launch's report on a dict reply (the persisted object)."""
    if isinstance(result, dict):
        result[REPLY_KEY] = copy.deepcopy(recorder.reply_report())
    return result


def timed_launch(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Record one ``ProcessManager.launch`` call and attach its timings.

    The whole call -- every early refusal included -- runs inside
    ``recording(task_id)``, so every launch reply carries the report and the
    launch's own lifecycle rows persist the same object.
    """

    @functools.wraps(fn)
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        task_id = kwargs.get("task_id", args[0] if args else "")
        with recording(str(task_id or "")) as recorder:
            return attach(fn(self, *args, **kwargs), recorder)

    return wrapper


# --------------------------------------------------------------------------
# Incremental launch collision guard
# --------------------------------------------------------------------------

COLLISION_GUARD_CACHE_MAX_ENTRIES = 64
_COLLISION_DIGEST_SCHEMA = "aiworkhub.launch_collision_inputs.v1"


class CollisionVerdictCache:
    """Bounded LRU of launch collision verdicts keyed by an input digest."""

    def __init__(self, max_entries: int = COLLISION_GUARD_CACHE_MAX_ENTRIES) -> None:
        self.max_entries = max(1, int(max_entries))
        self.enabled = True
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self.uncacheable = 0

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._entries.get(key)
            if value is None:
                return None
            self._entries.move_to_end(key)
            return copy.deepcopy(value)

    def put(self, key: str, value: Mapping[str, Any]) -> None:
        with self._lock:
            self._entries[key] = copy.deepcopy(dict(value))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def count(self, outcome: str) -> None:
        with self._lock:
            setattr(self, outcome, getattr(self, outcome) + 1)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = self.misses = self.uncacheable = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            looked_up = self.hits + self.misses
            return {
                "hits": self.hits,
                "misses": self.misses,
                "uncacheable": self.uncacheable,
                "entries": len(self._entries),
                "max_entries": self.max_entries,
                "hit_rate": (self.hits / looked_up) if looked_up else None,
            }


COLLISION_GUARD_CACHE = CollisionVerdictCache()


def _note_cache(outcome: str) -> None:
    COLLISION_GUARD_CACHE.count(outcome)
    recorder = _ACTIVE.get()
    if recorder is not None:
        recorder.collision_guard_cache[outcome] += 1


def _code_identity(fn: Any) -> str:
    name = f"{getattr(fn, '__module__', '')}.{getattr(fn, '__qualname__', '')}"
    return f"{name}:{id(fn)}"


def collision_inputs_digest(
    by_id: Mapping[str, dict[str, Any]],
    *,
    task_id: str,
    print_json: bool,
    repo: str,
) -> str | None:
    """sha256 of every input the verdict reads, or ``None`` when undescribable.

    The candidate contributes its scope only (its own lifecycle is never
    read); every other card contributes id, scope, lifecycle and scope
    ownership.  Row order is kept because ``blockers`` keeps it.
    """
    rows: list[list[Any]] = []
    for other_id, card in by_id.items():
        writes = card.get("allowed_writes") or []
        if not isinstance(writes, (list, tuple)):
            return None
        scope = [str(raw) for raw in writes]
        if other_id == task_id:
            rows.append([other_id, scope])
            continue
        lifecycle = core.task_store.canonical_status(card)
        owns_scope = core.task_plan.writes_canonical_tree(card, lifecycle)
        rows.append([other_id, scope, str(lifecycle), bool(owns_scope)])
    code = [
        _code_identity(fn)
        for fn in (
            core._normalize_allowed_write_path,
            core._paths_overlap,
            core.task_store.canonical_status,
            core.task_plan.writes_canonical_tree,
            _compute_launch_collision_report,
        )
    ]
    payload = json.dumps(
        {
            "schema": _COLLISION_DIGEST_SCHEMA,
            "repo": repo,
            "task_id": task_id,
            "print_json": bool(print_json),
            "rows": rows,
            "code": code,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _normalized_scope(card: Mapping[str, Any]) -> list[str]:
    return [
        normalized
        for raw_path in card.get("allowed_writes") or []
        if (normalized := core._normalize_allowed_write_path(str(raw_path)))
    ]


def _compute_launch_collision_report(
    by_id: Mapping[str, dict[str, Any]],
    *,
    task_id: str,
    candidate: Mapping[str, Any],
    print_json: bool,
    command: list[str],
    repo: str,
) -> dict[str, Any]:
    """The full launch collision check (the uncached path)."""
    candidate_paths = _normalized_scope(candidate)
    blockers: list[dict[str, Any]] = []
    merge_risks: list[dict[str, Any]] = []
    for other_id, other in by_id.items():
        if other_id == task_id:
            continue
        other_paths = _normalized_scope(other)
        overlaps = sorted(
            {
                left if left == right else f"{left} <-> {right}"
                for left in candidate_paths
                for right in other_paths
                if core._paths_overlap(left, right, glob_aware=False)
            }
        )
        if not overlaps:
            continue
        lifecycle = core.task_store.canonical_status(other)
        # A launched card runs in its own worktree and merges at promotion
        # (NF-2026-01381); only an in-place canonical writer owns its scope.
        owns_scope = core.task_plan.writes_canonical_tree(other, lifecycle)
        if owns_scope:
            blockers.append({"task_id": other_id, "lifecycle": lifecycle, "paths": overlaps})
        elif lifecycle in ("processing", "review"):
            merge_risks.append({"task_id": other_id, "lifecycle": lifecycle, "paths": overlaps})

    merge_risks.sort(key=lambda risk: risk["task_id"])
    result = {
        "schema_id": "aiworkhub.task_launch_collision_report.v1",
        "repo": repo,
        "task_id": task_id,
        "collision_free": not blockers,
        "blockers": blockers,
        "merge_risks": merge_risks,
    }
    stdout = json.dumps(result, ensure_ascii=False, sort_keys=True) if print_json else ""
    return core._canonical_result(
        ok=not blockers,
        returncode=0 if not blockers else 1,
        stdout=stdout,
        command=command,
    )


def launch_collision_report(
    cards: list[dict[str, Any]],
    *,
    task_id: str,
    print_json: bool,
    command: list[str],
) -> dict[str, Any]:
    """Launch collision verdict for ``task_id`` over ``cards``, digest-memoised."""
    by_id = {str(card.get("task_id") or ""): card for card in cards}
    candidate = by_id.get(task_id)
    if candidate is None:
        return core._canonical_result(
            ok=False,
            returncode=1,
            stderr=f"collision_candidate_not_found:{task_id}",
            command=command,
        )
    repo = str(core.repo_root())
    key = (
        collision_inputs_digest(by_id, task_id=task_id, print_json=print_json, repo=repo)
        if COLLISION_GUARD_CACHE.enabled
        else None
    )
    if key is not None:
        cached = COLLISION_GUARD_CACHE.get(key)
        if cached is not None:
            _note_cache("hits")
            return cached
    result = _compute_launch_collision_report(
        by_id,
        task_id=task_id,
        candidate=candidate,
        print_json=print_json,
        command=command,
        repo=repo,
    )
    if key is None:
        _note_cache("uncacheable")
    else:
        _note_cache("misses")
        COLLISION_GUARD_CACHE.put(key, result)
    return result
