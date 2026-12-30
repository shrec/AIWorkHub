"""Host-wide heavy-run slots shared by every repository (NF-2026-01893).

Each slot is an advisory OS lock on ``slot-{i}.lock`` under one per-user
directory, so detached recipe runs from different repositories contend for the
same bounded set. OS locks vanish with the holding process, so a crashed
holder never leaks a slot.
"""

from __future__ import annotations

import contextvars
import functools
import itertools
import math
import ntpath
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

# parallelism and platform_io are imported per call: worker_workspace imports this
# module before _load_runtime_temp has checked platform_io and its private
# siblings are regular files (NF-00841).


def default_slots_dir() -> Path:
    return Path.home() / ".aiworkhub" / "host-slots"


def per_run_cores(cpu_capacity: int | None = None) -> int:
    """Return the core budget of one heavy run: ``max(2, capacity // 4)``.

    ``capacity`` defaults to ``parallelism.get_cpu_capacity()``. ``slot_count``
    uses this one budget; the neighbour xdist width (NF-2026-02489) uses it as the
    floor of ``elastic_run_cores`` and on a busy or unmeasured host (NF-2026-02617).
    """

    from . import parallelism

    capacity = parallelism.get_cpu_capacity() if cpu_capacity is None else cpu_capacity
    return max(2, capacity // 4)


def slot_count(cpu_capacity: int | None = None) -> int:
    """Return how many heavy runs may hold a slot at once.

    ``capacity`` defaults to ``parallelism.get_cpu_capacity()``. One run is
    budgeted ``per_run = per_run_cores(capacity)`` cores and one run's worth of
    capacity stays free for the host: ``max(1, capacity // per_run - 1)``.
    """

    from . import parallelism

    capacity = parallelism.get_cpu_capacity() if cpu_capacity is None else cpu_capacity
    per_run = per_run_cores(capacity)
    return max(1, capacity // per_run - 1)


# NF-2026-02541: slots are served by class, then first-come within a class. One
# measured finalization's 40 s flaky rerun waited 1765 s behind other cards'
# finalization suites. A waiter takes no slot a live waiter ahead of it may take:
# one of a strictly higher class, or of its own class that queued earlier. Waiters
# see each other through ticket files in TICKETS_DIRNAME, each locked by its live
# owner (the slot-lock primitive); an acquirable ticket is a dead waiter's and is
# removed. Any ticket error degrades to first-come; what runs never changes.
ACCEPT = "accept"
RERUN = "rerun"
FINALIZATION = "finalization"
PRIORITY_CLASSES = (ACCEPT, RERUN, FINALIZATION)  # service order
# NF-2026-03022: ``benchmark`` is the exclusive resource class of a card measuring
# performance, not a service class: ``wait_acquire`` at this class takes ALL slots,
# and every other waiter takes none while a benchmark ticket is live. It ranks
# before every service class and is not listed in PRIORITY_CLASSES.
BENCHMARK = "benchmark"
_RANK = {name: rank for rank, name in enumerate(PRIORITY_CLASSES)}
_RANK[BENCHMARK] = -1
TICKETS_DIRNAME = "tickets"
TICKET_SUFFIX = ".ticket"
# A ticket is created, then locked: an unlocked one this close to its stamp may be
# a live waiter between the two steps, so it is not probed.
TICKET_GRACE_SECONDS = 5.0
MAX_TICKETS_SCANNED = 4096
_TICKET_KINDS = ("wait", "hold", "elastic")
_HOLDER_KINDS = {"slot": "hold", "elastic": "elastic"}  # slot-lock prefix -> holder ticket kind
_PRIORITY: contextvars.ContextVar[str] = contextvars.ContextVar(
    "aiworkhub_host_slot_priority", default=FINALIZATION
)


def current_priority() -> str:
    """The slot class of this context (``finalization`` unless raised)."""

    return _PRIORITY.get()


@contextmanager
def slot_priority(priority_class: str) -> Iterator[str]:
    """Raise this context's slot class for the block; usable as a decorator.

    The class only rises: inside an ``accept`` block a ``rerun`` block stays
    ``accept``. Yields the effective class; an unknown class raises
    ``ValueError("host_slot_priority_unknown:...")``.
    """

    if priority_class not in _RANK:
        raise ValueError(f"host_slot_priority_unknown:{str(priority_class)[:64]}")
    effective = min(_PRIORITY.get(), priority_class, key=_RANK.__getitem__)
    token = _PRIORITY.set(effective)
    try:
        yield effective
    finally:
        _PRIORITY.reset(token)


# NF-2026-03041: the card ``resource_class`` vocabulary, owned here beside the slot
# class it selects. Only ``benchmark`` exists; a card without the field keeps the
# slot class its caller set, exactly as before the field existed.
RESOURCE_CLASSES: tuple[str, ...] = (BENCHMARK,)


def resource_class_fields(value: object) -> dict[str, str]:
    """``{}`` for an absent class, ``{"resource_class": value}`` for a known one.

    Any other value (empty, other case, non-string) raises
    ``ValueError("resource_class_invalid:...")`` naming it and the allowed set.
    """

    if value is None:
        return {}
    if isinstance(value, str) and value in RESOURCE_CLASSES:
        return {"resource_class": value}
    raise ValueError(
        f"resource_class_invalid:{str(value)[:64]!r}; allowed: {list(RESOURCE_CLASSES)} or omit"
    )


def card_slot_priority(card: Mapping[str, Any]) -> AbstractContextManager[object]:
    """``slot_priority(BENCHMARK)`` for a ``resource_class=benchmark`` card, else a no-op.

    The class only rises, so inside an ``accept`` block a benchmark card still runs
    as ``benchmark``. An unknown stored value raises like :func:`resource_class_fields`.
    """

    if resource_class_fields(card.get("resource_class")).get("resource_class") == BENCHMARK:
        return slot_priority(BENCHMARK)
    return nullcontext()


def bind_priority(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return ``fn`` bound to the caller's current class and priority epoch.

    A thread-pool worker starts from its own context, so a submitted call would
    otherwise wait at ``finalization`` and at its own arrival time; submit
    ``bind_priority(fn)`` instead.
    """

    priority_class = _PRIORITY.get()
    epoch = current_epoch()

    @functools.wraps(fn)
    def bound(*args: Any, **kwargs: Any) -> Any:
        with slot_priority(priority_class):
            if epoch is None:
                return fn(*args, **kwargs)
            with priority(epoch):
                return fn(*args, **kwargs)

    return bound


# NF-2026-02567: within a class, waiters are served oldest priority epoch first.
# Polling first-come let later finalizations overtake cards that had waited hours
# (one 412 s run waited 5804 s), because every slotted stage of a finalization
# re-entered the queue at the back. A finalization sets its start time once
# (``priority``) so all its stages queue with that one epoch; outside one, the
# epoch is the wait's own start, i.e. first-come by arrival.
_EPOCH = threading.local()


def _valid_epoch(epoch: object) -> float | None:
    # sdlc_phase_timeline owns "finite, non-negative seconds"; imported per call (NF-00841).
    from .sdlc_phase_timeline import _seconds

    return _seconds(epoch)


@contextmanager
def priority(epoch: float) -> Iterator[float]:
    """Queue every :func:`wait_acquire` on this thread at priority ``epoch`` (Unix seconds).

    Nested blocks keep the older epoch, as :func:`slot_priority` keeps the higher
    class, so an inner entry never pushes an outer finalization back. Yields the
    effective epoch; a non-numeric, non-finite or negative ``epoch`` raises
    ``ValueError("host_slot_priority_epoch_invalid:...")``.
    """

    value = _valid_epoch(epoch)
    if value is None:
        raise ValueError(f"host_slot_priority_epoch_invalid:{str(epoch)[:64]}")
    outer = getattr(_EPOCH, "value", None)
    effective = value if outer is None else min(outer, value)
    _EPOCH.value = effective
    try:
        yield effective
    finally:
        _EPOCH.value = outer


def current_epoch() -> float | None:
    """This thread's priority epoch: :func:`priority`'s, else its finalization's start.

    The finalization fallback is ``finalize_retry_dispatch.finalization_slot_epoch``,
    read from ``sys.modules`` and never imported here, so a sparse validation
    worktree does not pull in the launcher. ``None`` means the wait's own start.
    """

    epoch = getattr(_EPOCH, "value", None)
    if epoch is not None:
        return float(epoch)
    dispatch = sys.modules.get(f"{__package__}.finalize_retry_dispatch") if __package__ else None
    resolve = getattr(dispatch, "finalization_slot_epoch", None)
    return _valid_epoch(resolve()) if callable(resolve) else None


class HostSlot:
    """One held slot; ``release`` is idempotent.

    ``kind`` is ``fixed`` for a ``slot-{i}`` lock and ``elastic`` for an
    ``elastic-{j}`` lock admitted by measured host load (NF-2026-02613), which
    also carries the ``cpu_busy`` fraction that admitted it.
    """

    kind = "fixed"
    cpu_busy: float | None = None
    _ticket: _Ticket | None = None  # NF-2026-02541: the holder ticket, closed on release

    def __init__(self, index: int, fd: int) -> None:
        self.index = index
        self._fd: int | None = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        from . import platform_io

        try:
            platform_io.unlock_fd(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        ticket, self._ticket = self._ticket, None
        if ticket is not None:
            ticket.close()

    @property
    def ticket_name(self) -> str:
        """This holder's ticket file name, ``""`` without one (NF-2026-02742).

        A caller that must see every OTHER holder passes it as ``live_tickets(exclude=)``.
        """
        ticket = self._ticket
        return "" if ticket is None else ticket.info.name

    def __enter__(self) -> HostSlot:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def try_acquire(
    slots_dir: Path | None = None,
    count: int | None = None,
    *,
    prefix: str = "slot",
    start: int = 0,
) -> HostSlot | None:
    """Take the first free ``{prefix}-{i}`` slot, ``start <= i < count``, without blocking.

    ``None`` when all are held. NF-2026-02541: the holder also locks a ``hold``
    (or ``elastic``) ticket naming its class for :func:`status`; a ticket that
    cannot be made never costs the slot.
    """

    from . import platform_io

    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    total = slot_count() if count is None else count
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(max(0, start), total):
        fd = platform_io.open_lock_file(directory / f"{prefix}-{index}.lock")
        try:
            platform_io.lock_fd(fd, blocking=False)
        except OSError:
            os.close(fd)
            continue
        except BaseException:
            os.close(fd)
            raise
        slot = HostSlot(index, fd)
        kind = _HOLDER_KINDS.get(prefix)
        if kind is not None:
            slot._ticket = _open_ticket(directory, kind, current_priority(), index)
        return slot
    return None


HELD_ENV = "AIWORKHUB_HOST_HEAVY_SLOT_HELD"
POLL_SECONDS = 2.0
# NF-2026-02585: a ``slotted`` batch (declared/accept validation rows, ~1 min) may
# also take this many slots beyond ``slot_count()``; ``hold`` (neighbour stages,
# 5-40 min) and detached recipe runs never do. Measured: 60 s rows waited
# 937-3278 s behind neighbour stages. ponytail: one static short lane; size it
# from measured batch durations if short batches ever queue on each other.
SHORT_BATCH_EXTRA_SLOTS = 1
# NF-2026-02613: ``slot_count`` assumes a heavy run keeps ``per_run_cores`` busy.
# Measured holders were I/O-bound (~1/3 core per test process), so a 16-core host
# sat at 30-40% CPU while 8 of 12 finalizations queued (a 412 s run waited
# 5804 s). Past the fixed floor a waiter may take an elastic slot -- up to
# ``capacity // 2`` heavy runs in all -- when host CPU measured over at least
# ELASTIC_WINDOW_SECONDS of its own wait stayed under ELASTIC_CPU_BUSY_MAX, memory
# in use is under ELASTIC_MEMORY_LOAD_MAX, and no elastic admission happened
# host-wide within ELASTIC_COOLDOWN_SECONDS, so each admission's load is measured
# before the next. Any unmeasured figure fails closed to the fixed floor.
ELASTIC_CPU_BUSY_MAX = 0.70
ELASTIC_MEMORY_LOAD_MAX = 0.85
ELASTIC_WINDOW_SECONDS = 10.0
ELASTIC_COOLDOWN_SECONDS = 30.0


def elastic_slot_count(cpu_capacity: int | None = None) -> int:
    """Return how many elastic slots may exist beyond ``slot_count``."""

    from . import parallelism

    capacity = parallelism.get_cpu_capacity() if cpu_capacity is None else cpu_capacity
    return max(0, capacity // 2 - slot_count(capacity))


def _cpu_busy(window: list[float] | None) -> tuple[float | None, list[float] | None]:
    """Advance one waiter's CPU window ``[monotonic, busy, total]``.

    Returns the host busy fraction once the window spans
    ``ELASTIC_WINDOW_SECONDS`` of real time (then the window restarts), else
    ``None``. Real time, not the waiter's injectable clock: a wait shorter than
    the window never measures, so it never admits an elastic slot.
    """

    from . import platform_io

    now = time.monotonic()
    if window is not None and now - window[0] < ELASTIC_WINDOW_SECONDS:
        return None, window
    times = platform_io.system_cpu_times()
    if times is None:
        return None, None
    fresh = [now, float(times[0]), float(times[1])]
    if window is None:
        return None, fresh
    return _busy_fraction(window, fresh), fresh


def _busy_fraction(before: Sequence[float], after: Sequence[float]) -> float | None:
    """``delta busy / delta total`` of two ``(..., busy, total)`` CPU samples.

    The one busy measurement of this module: ``_cpu_busy`` (elastic slots) and
    ``run_cpu_busy`` (elastic run width) both use it. ``None`` when no CPU time
    passed between the samples.
    """

    total = after[-1] - before[-1]
    return (after[-2] - before[-2]) / total if total > 0 else None


# NF-2026-02617: ``per_run_cores`` sizes a run as if ``slot_count`` runs kept their
# cores busy, so every neighbour run used -n 4 on a 16-core host: a ~3700-test
# closure took 48 min at finalization and 58 at accept while CPU sat at 30-40%.
# A run may widen to the cores measured idle just before it starts, less
# ``validation_runner.XDIST_HEADROOM_FRACTION`` of capacity kept free for the
# interactive MCP server. The sample spans ELASTIC_RUN_SAMPLE_SECONDS; a measured
# value is reused for ELASTIC_RUN_SAMPLE_TTL_SECONDS (one entry, so a run's command
# and its record agree), an unmeasured one is never kept.
ELASTIC_RUN_SAMPLE_SECONDS = 1.0
ELASTIC_RUN_SAMPLE_TTL_SECONDS = ELASTIC_WINDOW_SECONDS
_RUN_BUSY_LOCK = threading.Lock()
_RUN_BUSY: list[float] = []  # [monotonic, busy] of the last measured sample, or empty


def run_cpu_busy(sleep: Callable[[float], object] = time.sleep) -> float | None:
    """Host CPU busy fraction over ELASTIC_RUN_SAMPLE_SECONDS; ``None`` when unmeasured.

    Two ``platform_io.system_cpu_times`` samples through ``_busy_fraction``, the
    measurement ``_cpu_busy`` uses. An unreadable sample returns ``None`` at once,
    without sleeping; a fraction outside ``[0, 1]`` is unmeasured too.
    """

    from . import platform_io

    with _RUN_BUSY_LOCK:
        if _RUN_BUSY and time.monotonic() - _RUN_BUSY[0] < ELASTIC_RUN_SAMPLE_TTL_SECONDS:
            return _RUN_BUSY[1]
        before = platform_io.system_cpu_times()
        if before is None:
            return None
        sleep(ELASTIC_RUN_SAMPLE_SECONDS)
        after = platform_io.system_cpu_times()
        busy = None if after is None else _busy_fraction(before, after)
        if busy is None or not 0.0 <= busy <= 1.0:
            return None
        _RUN_BUSY[:] = [time.monotonic(), busy]
        return busy


def elastic_run_cores(cpu_capacity: int | None = None, busy: float | None = None) -> int:
    """Return one heavy run's core budget from measured idle cores (NF-2026-02617).

    ``max(per_run_cores(cap), floor(cap * (1 - busy)) - headroom)`` with
    ``headroom = ceil(cap * validation_runner.XDIST_HEADROOM_FRACTION)``, so the
    measured part never takes every core. ``cap`` defaults to
    ``parallelism.get_cpu_capacity()`` and ``busy`` to ``run_cpu_busy()``. An
    unmeasured, NaN or out-of-range ``busy`` fails closed to ``per_run_cores(cap)``,
    the fixed width; a busy host lands there too.
    """

    import math

    from . import parallelism, validation_runner

    capacity = parallelism.get_cpu_capacity() if cpu_capacity is None else cpu_capacity
    fixed = per_run_cores(capacity)
    measured = run_cpu_busy() if busy is None else busy
    if measured is None or not 0.0 <= measured <= 1.0:
        return fixed
    headroom = math.ceil(capacity * validation_runner.XDIST_HEADROOM_FRACTION)
    return max(fixed, math.floor(capacity * (1.0 - measured)) - headroom)


def _try_elastic(slots_dir: Path | None, busy: float | None) -> HostSlot | None:
    """Take an elastic slot when measured load leaves room; ``None`` otherwise."""

    from . import platform_io

    if busy is None or busy >= ELASTIC_CPU_BUSY_MAX:
        return None
    total = platform_io.total_memory_bytes()
    available = platform_io.available_memory_bytes()
    if not total or available is None or 1 - available / total >= ELASTIC_MEMORY_LOAD_MAX:
        return None
    extra = elastic_slot_count()
    if extra <= 0:
        return None
    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    stamp = directory / "elastic-admit.stamp"
    gate = platform_io.open_lock_file(directory / "elastic-admit.lock")
    try:
        platform_io.lock_fd(gate, blocking=False)
    except OSError:
        os.close(gate)
        return None
    try:
        try:
            # A negative age is a wall clock stepped back, not a cooldown (NF-2026-03404).
            age = time.time() - stamp.stat().st_mtime
            if 0 <= age < ELASTIC_COOLDOWN_SECONDS:
                return None
        except FileNotFoundError:
            pass
        slot = try_acquire(directory, extra, prefix="elastic")
        if slot is not None:
            slot.kind, slot.cpu_busy = "elastic", round(busy, 3)
            with suppress(OSError):
                stamp.touch()
        return slot
    finally:
        with suppress(OSError):
            platform_io.unlock_fd(gate)
        os.close(gate)


def service_key(priority: str, epoch_ns: int, name: str) -> tuple[int, int, str]:
    """The one service-order key: class, then oldest priority epoch, then name (NF-2026-02541).

    A class name this version does not know (e.g. one an older version recorded) ranks
    after every known class instead of raising.
    """

    return (_RANK.get(priority, len(PRIORITY_CLASSES)), epoch_ns, name)


class TicketInfo(NamedTuple):
    """One ticket file's parsed name.

    ``{kind}-{priority}-{number}-{ns}-{pid}-{token}-{epoch_ns}-{thread}``; the
    6-field NF-2026-02541 form (no epoch, no thread) still parses, its epoch being
    its stamp. ``number`` is a waiter's eligible slot count, or a holder's slot
    index; ``started_ns`` is when the ticket was made, ``epoch_ns`` its priority
    epoch (NF-2026-02567).
    """

    kind: str
    priority: str
    number: int
    started_ns: int
    pid: int
    token: str
    name: str
    epoch_ns: int = 0
    thread: int = 0

    @property
    def key(self) -> tuple[int, int, str]:
        """Service order: class first, then oldest priority epoch; ties by name order."""

        return service_key(self.priority, self.epoch_ns, self.name)


class _Ticket:
    """One ticket this process holds locked; ``close`` is idempotent and removes it."""

    def __init__(self, path: Path, fd: int, info: TicketInfo) -> None:
        self.path, self.info = path, info
        self._fd: int | None = fd

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        from . import platform_io

        with suppress(OSError):
            platform_io.unlock_fd(fd)
        with suppress(OSError):
            os.close(fd)
        with suppress(OSError):
            self.path.unlink()


def _parse_ticket(name: str) -> TicketInfo | None:
    if not name.endswith(TICKET_SUFFIX):
        return None
    parts = name[: -len(TICKET_SUFFIX)].split("-")
    if len(parts) == 6:  # NF-2026-02541 form: its stamp is its epoch
        parts += [parts[3], "0"]
    if len(parts) != 8:
        return None
    kind, priority, number, started, pid, token, epoch, thread = parts
    # A class this version does not know (one an older version wrote) still parses:
    # ``service_key`` ranks it after every known class.
    well_formed = priority.isascii() and priority.isalpha()
    if kind not in _TICKET_KINDS or not well_formed or not token.isalnum():
        return None
    if not all(field.isdigit() for field in (number, started, pid, epoch, thread)):
        return None
    try:
        return TicketInfo(
            kind, priority, int(number), int(started), int(pid), token, name,
            int(epoch), int(thread),
        )
    except ValueError:
        return None


def _ticket_name(
    kind: str, priority: str, number: int, started_ns: int, pid: int, token: str,
    epoch_ns: int, thread: int,
) -> str:
    """The one ticket name format: priority epoch, pid, thread id and nonce (NF-2026-02567)."""

    return (
        f"{kind}-{priority}-{int(number)}-{int(started_ns)}-{int(pid)}-{token}"
        f"-{int(epoch_ns)}-{int(thread)}{TICKET_SUFFIX}"
    )


def _open_ticket(
    slots_dir: Path,
    kind: str,
    priority: str,
    number: int,
    *,
    started_ns: int | None = None,
    token: str | None = None,
    epoch_ns: int | None = None,
) -> _Ticket | None:
    """Create and lock one ticket; ``None`` when the ticket dir is unusable (first-come).

    ``epoch_ns`` defaults to the stamp ``started_ns``, i.e. first-come.
    """

    from . import platform_io

    if kind not in _TICKET_KINDS or priority not in _RANK:
        raise ValueError(f"host_slot_ticket_invalid:{kind[:16]}:{priority[:32]}")
    stamp = time.time_ns() if started_ns is None else started_ns
    tag = secrets.token_hex(4) if token is None else token
    epoch = stamp if epoch_ns is None else epoch_ns
    name = _ticket_name(
        kind, priority, number, stamp, os.getpid(), tag, epoch, threading.get_ident()
    )
    info = _parse_ticket(name)
    if info is None:
        return None
    path = Path(slots_dir) / TICKETS_DIRNAME / name
    try:
        fd = platform_io.open_lock_file(path)
    except OSError:
        return None
    try:
        platform_io.lock_fd(fd, blocking=False)
    except OSError:
        os.close(fd)
        with suppress(OSError):
            path.unlink()
        return None
    except BaseException:
        os.close(fd)
        raise
    return _Ticket(path, fd, info)


def _owner_gone(pid: int) -> bool:
    """True only when ``pid`` is proven dead; this process and any doubt read as alive."""

    from . import platform_io

    if pid == os.getpid():
        return False
    try:
        return not platform_io.process_is_alive(pid)
    except (OSError, ValueError):
        return False


def _ticket_alive(path: Path, info: TicketInfo, now_ns: int) -> bool:
    """True while the ticket's owner holds its lock; a dead owner's ticket is removed.

    An unlocked ticket within TICKET_GRACE_SECONDS of its stamp may be a live
    waiter between creating and locking it, so it is not probed -- unless its
    pid is proven dead (NF-2026-02567), which no live waiter's is.
    """

    from . import platform_io

    # abs(): a ticket stamped in the future (a backward clock step, a stray name)
    # must not keep the grace window forever and pin a phantom waiter ahead.
    if abs(now_ns - info.started_ns) < TICKET_GRACE_SECONDS * 1_000_000_000:
        if not _owner_gone(info.pid):
            return True
        with suppress(OSError):
            path.unlink()
        return False
    try:
        fd = platform_io.open_lock_file(path)
    except OSError:
        return False  # being removed, or unreadable: it holds nobody back
    try:
        platform_io.lock_fd(fd, blocking=False)
    except OSError:
        os.close(fd)
        return True
    except BaseException:
        os.close(fd)
        raise
    with suppress(OSError):
        platform_io.unlock_fd(fd)
    os.close(fd)
    with suppress(OSError):
        path.unlink()
    return False


def live_tickets(
    slots_dir: Path | None = None,
    *,
    kinds: tuple[str, ...] = _TICKET_KINDS,
    exclude: str = "",
    priority: str | None = None,
) -> list[TicketInfo]:
    """Live tickets of ``kinds`` in service order; dead ones are removed on the way.

    At most MAX_TICKETS_SCANNED names are read. A missing ticket dir has none;
    any other listing error raises ``OSError`` (callers degrade to first-come).
    """

    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    folder = directory / TICKETS_DIRNAME
    try:
        with os.scandir(folder) as entries:
            names = [entry.name for entry in itertools.islice(entries, MAX_TICKETS_SCANNED)]
    except FileNotFoundError:
        return []
    now_ns = time.time_ns()
    live: list[TicketInfo] = []
    for name in names:
        info = _parse_ticket(name)
        if info is None or info.kind not in kinds or name == exclude:
            continue
        if priority is not None and info.priority != priority:
            continue
        if _ticket_alive(folder / name, info, now_ns):
            live.append(info)
    live.sort(key=lambda item: item.key)
    return live


def _waiters_ahead(directory: Path, key: tuple[int, int, str], own: str) -> list[int] | None:
    """Eligible widths of the live waiters served before ``key``, in service order.

    ``None`` on a ticket-dir error, so the waiter degrades to first-come instead
    of stalling.
    """

    try:
        return [info.number for info in live_tickets(directory, kinds=("wait",), exclude=own)
                if info.key < key]
    except OSError:
        return None


def _take_in_turn(slots_dir: Path | None, count: int, ahead: Sequence[int]) -> HostSlot | None:
    """Take a free fixed slot only while this waiter is among the k oldest (NF-2026-02567).

    ``k`` is the number of free fixed slots this waiter can see. Each waiter ahead
    is fitted, narrowest range first, to the lowest free slot its eligible range
    reaches, so a narrower waiter never blocks a slot above its range. Free slots are found
    by taking them (at most ``count``); every one not kept is released at once.
    A waiter that could not be among the k oldest however many slots were free
    touches no slot lock, so deep in the queue it never delays the head's poll.
    """

    if ahead and all(
        count - low <= sum(1 for width in ahead if width > low) for low in range(count)
    ):
        return None
    taken: list[HostSlot] = []
    try:
        while True:
            start = taken[-1].index + 1 if taken else 0
            slot = try_acquire(slots_dir, count, start=start)
            if slot is None:
                return None
            taken.append(slot)
            # Each rival takes the lowest free slot its range reaches, narrowest
            # first; a slot none of them can use is this waiter's.
            fitted = 0
            for width in sorted(ahead):
                if fitted < len(taken) and taken[fitted].index < width:
                    fitted += 1
            if len(taken) > fitted:
                return taken.pop()  # the highest: the lower ones fit the rivals
    finally:
        for slot in taken:
            slot.release()


_GATE_PREFIX = "benchmark-gate"  # one lock: benchmark waiters take the slots one at a time


def _benchmark_active(directory: Path) -> bool:
    """True while a live ``benchmark`` ticket (a waiter's or a holder's) exists (NF-2026-03022).

    A ticket-dir error reads as no benchmark: the benchmark still takes every slot
    lock, so exclusivity holds; only the early stop of new runs is lost.
    """

    try:
        return bool(live_tickets(directory, priority=BENCHMARK))
    except OSError:
        return False


def _benchmark_slots(total: int) -> list[tuple[str, int]]:
    """Every slot a benchmark takes, fixed then elastic, in lock order (NF-2026-03022)."""

    fixed = [("slot", index) for index in range(max(total, slot_count() + SHORT_BATCH_EXTRA_SLOTS))]
    return fixed + [("elastic", index) for index in range(elastic_slot_count())]


def _older_benchmark_waits(directory: Path, ticket: _Ticket | None) -> bool:
    """True while a live ``benchmark`` wait ticket served before ``ticket`` exists (NF-2026-03404).

    No own ticket, or a ticket-dir error, reads as no older waiter: the gate is then
    tried as before, so an unknown queue never makes a benchmark wait.
    """

    if ticket is None:
        return False
    try:
        older = live_tickets(
            directory, kinds=("wait",), priority=BENCHMARK, exclude=ticket.info.name
        )
    except OSError:
        return False
    return any(info.key < ticket.info.key for info in older)


def _holds_every_benchmark_slot(
    info: TicketInfo, held: dict[tuple[int, int], set[tuple[str, int]]]
) -> bool:
    """True when a benchmark ``wait`` ticket's pid and thread hold every slot it needs.

    A running benchmark keeps its wait ticket (NF-2026-03041) beside its hold tickets;
    one still short of a slot holds fewer and stays a waiter.
    """

    owned = held.get((info.pid, info.thread), set())
    return all(
        (_HOLDER_KINDS[prefix], index) in owned for prefix, index in _benchmark_slots(info.number)
    )


class _ExclusiveSlot(HostSlot):
    """Every host slot held by one benchmark run; ``release`` frees them together.

    The slot locks are OS locks, so a crashed holder frees them all with its process.
    NF-2026-03041: it also owns the ``benchmark`` ticket, so :func:`_benchmark_active`
    stays True while the benchmark holds; ``release`` closes it last.
    """

    kind = "benchmark"

    def __init__(
        self, slots: list[HostSlot], gate: HostSlot, ticket: _Ticket | None = None
    ) -> None:
        self.index = -1
        self._fd = None
        self._slots: list[HostSlot] = slots
        self._gate: HostSlot | None = gate
        self._ticket: _Ticket | None = ticket

    def release(self) -> None:
        slots, self._slots = self._slots, []
        gate, self._gate = self._gate, None
        ticket, self._ticket = self._ticket, None
        for slot in reversed(slots):
            slot.release()
        if gate is not None:
            gate.release()
        if ticket is not None:
            ticket.close()


def _wait_exclusive(
    max_wait_seconds: float,
    *,
    poll_seconds: float,
    directory: Path,
    total: int,
    sleep: Callable[[float], object],
    clock: Callable[[], float],
    on_wait: Callable[[int], object] | None,
) -> tuple[HostSlot | None, float, str]:
    """Take ALL host slots, fixed, short-batch and elastic, for one benchmark (NF-2026-03022).

    A ``benchmark`` wait ticket is made before the first lock try, so every other
    waiter stops taking slots at once (see :func:`_benchmark_active`). One gate lock
    serializes benchmark waiters; its holder keeps each slot it finds free and waits
    for running holders to finish, so no new heavy run starts meanwhile. Timeout or
    error releases everything it took. Same return shape as :func:`wait_acquire`.
    """

    started = clock()
    started_ns = time.time_ns()
    needed = _benchmark_slots(total)
    held: list[HostSlot] = []
    gate: HostSlot | None = None
    ticket: _Ticket | None = None
    first_try = True
    done = False
    try:
        try:
            ticket = _open_ticket(directory, "wait", BENCHMARK, total, started_ns=started_ns)
        except OSError:
            ticket = None
        while True:
            try:
                if gate is None and not _older_benchmark_waits(directory, ticket):
                    gate = try_acquire(directory, 1, prefix=_GATE_PREFIX)
                while gate is not None and len(held) < len(needed):
                    prefix, index = needed[len(held)]
                    slot = try_acquire(directory, index + 1, prefix=prefix, start=index)
                    if slot is None:
                        break
                    held.append(slot)
            except OSError:
                return None, max(0.0, clock() - started), "slots_dir_unusable"
            waited = max(0.0, clock() - started)
            if gate is not None and len(held) == len(needed):
                done = True
                # NF-2026-03041: the ticket goes with the slots; closing it here
                # let every other waiter start while the benchmark still ran.
                return (
                    _ExclusiveSlot(held, gate, ticket), waited,
                    "acquired" if first_try else "acquired_after_wait",
                )
            remaining = max_wait_seconds - waited
            if remaining <= 0:
                return None, waited, "wait_timeout"
            if first_try and on_wait is not None:
                on_wait(total)
            first_try = False
            sleep(min(poll_seconds, remaining))
    finally:
        if not done:
            for slot in reversed(held):
                slot.release()
            if gate is not None:
                gate.release()
            if ticket is not None:
                ticket.close()


_QUEUE = threading.local()  # the last wait's queue fields, read by hold/slotted


def wait_acquire(
    max_wait_seconds: float,
    *,
    poll_seconds: float = POLL_SECONDS,
    slots_dir: Path | None = None,
    count: int | None = None,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    on_wait: Callable[[int], object] | None = None,
) -> tuple[HostSlot | None, float, str]:
    """Wait at most ``max_wait_seconds`` for a slot; never raises ``OSError``.

    Returns ``(slot_or_None, waited_seconds, reason)`` where reason is
    ``acquired`` (first try), ``acquired_after_wait``, ``wait_timeout`` or
    ``slots_dir_unusable`` (fail open: the caller runs unslotted). While every
    fixed slot is held, measured host load may admit an elastic slot
    (NF-2026-02613, ``slot.kind == "elastic"``).

    NF-2026-02541: the waiter runs at :func:`current_priority` and, once its first
    try fails, holds a ``wait`` ticket until it returns (``finally``: no timeout
    or exception leaves one behind).

    NF-2026-02567: within a class, waiters are ordered by :func:`current_epoch`
    (else this wait's start). Polling stays at ``poll_seconds``, but a free fixed
    slot goes only to a waiter among the k oldest live waiters, k being the free
    slots it can see, and an elastic slot only to the oldest. The queue position
    at the first try and the epoch are left for :func:`hold`/:func:`slotted`.
    """

    started = clock()
    first_try = True
    window: list[float] | None = None
    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    total = slot_count() if count is None else count
    priority_class = current_priority()
    if priority_class == BENCHMARK:
        return _wait_exclusive(
            max_wait_seconds, poll_seconds=poll_seconds, directory=directory, total=total,
            sleep=sleep, clock=clock, on_wait=on_wait,
        )
    started_ns, token = time.time_ns(), secrets.token_hex(4)
    epoch = current_epoch()
    epoch_ns = started_ns if epoch is None else int(epoch * 1_000_000_000)
    own = _ticket_name(
        "wait", priority_class, total, started_ns, os.getpid(), token, epoch_ns,
        threading.get_ident(),
    )
    key = service_key(priority_class, epoch_ns, own)
    ticket: _Ticket | None = None
    try:
        while True:
            ahead = _waiters_ahead(directory, key, own)
            if first_try:
                _QUEUE.fields = {
                    "queue_position_at_start": None if ahead is None else len(ahead),
                    "priority_epoch": round(epoch_ns / 1e9, 3),
                }
            # NF-2026-03022: while a benchmark waits or holds, no other run starts.
            blocked = _benchmark_active(directory)
            slot = None
            if not blocked:
                try:
                    slot = _take_in_turn(slots_dir, total, ahead or ())
                except OSError:
                    return None, max(0.0, clock() - started), "slots_dir_unusable"
            if slot is None:
                busy, window = _cpu_busy(window)
                if not ahead and not blocked:  # the queue head (or first-come on a ticket-dir error)
                    try:
                        slot = _try_elastic(slots_dir, busy)
                    except OSError:
                        slot = None  # elastic only adds to the fixed floor; failing keeps it
            if slot is not None and _benchmark_active(directory):
                # A benchmark queued between the check and the lock: give the slot back.
                slot.release()
                slot = None
            waited = max(0.0, clock() - started)
            if slot is not None:
                return slot, waited, "acquired" if first_try else "acquired_after_wait"
            remaining = max_wait_seconds - waited
            if remaining <= 0:
                return None, waited, "wait_timeout"
            if ticket is None:
                try:
                    ticket = _open_ticket(
                        directory, "wait", priority_class, total,
                        started_ns=started_ns, token=token, epoch_ns=epoch_ns,
                    )
                except OSError:
                    ticket = None
            if first_try and on_wait is not None:
                on_wait(total)  # NF-2026-02604: every slot this waiter may take is held
            first_try = False
            sleep(min(poll_seconds, remaining))
    finally:
        if ticket is not None:
            ticket.close()


def _wait_note(total: int, waited: float, slot: HostSlot | None, reason: str) -> dict[str, Any]:
    note: dict[str, Any] = {
        "slots": total,
        "waited_seconds": round(waited, 3),
        "acquired": slot is not None,
        "reason": reason,
        "priority": current_priority(),  # NF-2026-02541: the class the wait was served at
    }
    if getattr(slot, "kind", "fixed") == "elastic":
        note["slot"], note["cpu_busy"] = "elastic", getattr(slot, "cpu_busy", None)
    return note


def _queued_wait(
    max_wait_seconds: float, total: int, *, on_wait: Callable[[int], object] | None = None
) -> tuple[HostSlot | None, float, dict[str, Any] | None]:
    """One ``wait_acquire`` for :func:`hold`/:func:`slotted`: ``(slot, waited, note)``.

    The note is ``None`` for an immediate acquire; otherwise it also carries
    ``queue_position_at_start`` and ``priority_epoch`` (NF-2026-02567) when the
    wait measured them.
    """

    _QUEUE.fields = None
    # Only a caller with a callback passes it, so a wait_acquire stand-in sees
    # exactly the call it saw before NF-2026-02604.
    extra: dict[str, Any] = {} if on_wait is None else {"on_wait": on_wait}
    slot, waited, reason = wait_acquire(max(0, max_wait_seconds), count=total, **extra)
    if reason == "acquired":
        return slot, waited, None
    queue = getattr(_QUEUE, "fields", None)
    return slot, waited, {**_wait_note(total, waited, slot, reason), **(queue or {})}


_THREAD = threading.local()


@contextmanager
def hold(
    max_wait_seconds: float, *, on_wait: Callable[[int], object] | None = None
) -> Iterator[dict[str, Any] | None]:
    """Hold one slot on this thread; ``slotted`` batches inside it take no other.

    NF-2026-02551: a stage of several batches (neighbour run, serial rerun,
    base-red run) queued for a slot before each one. Thread-local, unlike
    ``HELD_ENV``, so the server's other threads still contend. Yields the wait
    note -- ``None`` for an immediate acquire or a slot already held -- which
    ``slotted`` copies onto the rows of every batch inside. A timeout or an
    unusable directory runs the stage unslotted, as ``slotted`` does.

    NF-2026-02604: ``on_wait(total)`` is called once, when the first try finds
    every slot held and the wait begins; polling is unchanged.
    """

    if os.environ.get(HELD_ENV) == "1" or getattr(_THREAD, "held", False):
        yield None
        return
    total = slot_count()
    slot, _waited, note = _queued_wait(max_wait_seconds, total, on_wait=on_wait)
    _THREAD.held, _THREAD.note, _THREAD.slot = True, note, slot
    try:
        yield note
    finally:
        # ``released`` may have swapped the slot (or left none after a timed-out requeue).
        slot = getattr(_THREAD, "slot", None)
        _THREAD.held, _THREAD.note, _THREAD.slot = False, None, None
        if slot is not None:
            slot.release()


@contextmanager
def released(max_wait_seconds: float) -> Iterator[None]:
    """Give this thread's held slot back for an IO-only step, then queue for one again.

    Neighbour refactor Phase 0.4: a base-red rerun builds its base worktree (disk IO,
    no tests) inside the stage's ``hold``; other heavy runs need not wait on that.
    The requeue keeps the caller's priority class; a timed-out requeue goes on
    unslotted, as ``hold`` does. No slot held: the step just runs.
    """

    slot = getattr(_THREAD, "slot", None)
    if slot is None:
        yield
        return
    _THREAD.slot = None
    slot.release()
    try:
        yield
    finally:
        _THREAD.slot = _queued_wait(max_wait_seconds, slot_count())[0]


def _iso_utc(started_ns: int) -> str | None:
    try:
        return datetime.fromtimestamp(started_ns / 1e9, tz=timezone.utc).isoformat(
            timespec="seconds"
        )
    except (OverflowError, ValueError, OSError):
        return None


def status(slots_dir: Path | None = None) -> dict[str, Any]:
    """Host slot holders and queued waiters, waiters in service order (NF-2026-02541).

    Read-only apart from removing dead tickets. An unusable slots dir is a named
    refusal (``ok`` False, ``error`` ``slots_dir_unusable:...``), never an empty pass.
    """

    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    holders: list[dict[str, Any]] = []
    waiters: list[dict[str, Any]] = []
    reply: dict[str, Any] = {
        "slots_dir": str(directory),
        "service_order": list(PRIORITY_CLASSES),
        "holders": holders,
        "waiters": waiters,
    }
    try:
        if directory.exists() and not directory.is_dir():
            raise NotADirectoryError(f"not a directory: {directory}")
        tickets = live_tickets(directory)
    except OSError as exc:
        error = f"slots_dir_unusable:{type(exc).__name__}:{exc}"[:300]
        return {**reply, "ok": False, "error": error}
    now_ns = time.time_ns()
    benchmark_held: dict[tuple[int, int], set[tuple[str, int]]] = {}
    for info in tickets:
        if info.kind != "wait" and info.priority == BENCHMARK:
            benchmark_held.setdefault((info.pid, info.thread), set()).add((info.kind, info.number))
    for info in tickets:
        since = _iso_utc(info.started_ns)
        seconds = round(max(0.0, (now_ns - info.started_ns) / 1e9), 3)
        if info.kind == "wait":
            if info.priority == BENCHMARK and _holds_every_benchmark_slot(info, benchmark_held):
                continue  # NF-2026-03041: a running benchmark keeps its wait ticket; it is a holder
            waiters.append({
                "priority": info.priority, "pid": info.pid, "eligible_slots": info.number,
                "wait_started_at": since, "waited_seconds": seconds,
            })
        else:
            holders.append({
                "slot": info.number, "kind": "fixed" if info.kind == "hold" else "elastic",
                "priority": info.priority, "pid": info.pid,
                "held_since": since, "held_seconds": seconds,
            })
    holders.sort(key=lambda row: (row["kind"], row["slot"]))
    return {**reply, "ok": True}


def _light_segment(argv: list[str]) -> bool:
    """True only for one argv segment known not to need a heavy slot.

    Known light: ``cd``, ``git diff --check``, ``ruff`` and ``python -m ruff``.
    Anything else -- pytest, ``node --test``, an unknown program -- is heavy.
    """

    from . import validation_runner

    head = ntpath.basename(argv[0]).lower()
    if head.endswith(".exe"):
        head = head[: -len(".exe")]
    if head == "cd":
        return True
    if head == "git":
        return argv[1:2] == ["diff"] and "--check" in argv[2:]
    if head == "ruff":
        return True
    if head.startswith("python"):
        return validation_runner.dash_m_validator_modules(list(argv)) == ("ruff",)
    return False


def is_light_command(command: object) -> bool:
    """True when ``command`` needs no heavy host slot (NF-2026-02551).

    Fails closed: a non-string, a ``lane:`` row, an unlexable command or a
    chain with any segment that is not known light is heavy.
    """

    if not isinstance(command, str) or command.startswith("lane:"):
        return False
    from . import validation_runner

    segments = [segment for segment in validation_runner._command_segments(command) if segment]
    return bool(segments) and all(_light_segment(segment) for segment in segments)


def batch_needs_slot(commands: Iterable[object]) -> bool:
    """True unless every command of the batch is light; an empty batch needs none."""

    return not all(is_light_command(command) for command in commands)


def _batch_commands(
    args: tuple[Any, ...], kwargs: dict[str, Any], where: tuple[int, str]
) -> tuple[tuple[Any, ...], dict[str, Any], list[Any] | None]:
    """Materialize the batch's commands once, so a generator still reaches ``fn``."""

    index, keyword = where
    if keyword in kwargs:
        commands = list(kwargs[keyword])
        return args, {**kwargs, keyword: commands}, commands
    if len(args) > index:
        commands = list(args[index])
        return (*args[:index], commands, *args[index + 1:]), kwargs, commands
    return args, kwargs, None


def _stamp(rows: object, note: dict[str, Any] | None, waited: float | None) -> None:
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        if note is not None:
            row["host_slot_wait"] = dict(note)
        if waited is not None:
            row["host_slot_wait_seconds"] = waited


def slotted(
    max_wait_seconds: float, *, commands_arg: tuple[int, str] | None = None
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Hold one host slot while the wrapped batch function runs.

    The wait is bounded by the call's ``timeout_seconds`` keyword (default
    ``max_wait_seconds``). Anything but an immediate acquire is recorded as
    ``host_slot_wait`` on every returned row; a timeout or unusable slots
    directory runs the batch unslotted. Under ``HELD_ENV`` no slot is taken;
    inside :func:`hold` the held slot and its wait note are used.

    NF-2026-02551: ``commands_arg`` names the ``(position, keyword)`` of the
    batch's commands; a batch whose commands are all light
    (:func:`is_light_command`) runs without a slot and gets no wait fields.
    Wherever ``host_slot_wait`` is recorded, the batch's own wait is recorded
    beside it as ``host_slot_wait_seconds`` -- ``0.0`` inside :func:`hold`,
    whose wait belongs to the stage -- and is never added to a row's
    ``duration_seconds`` (rows time only their own command).
    """

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            if os.environ.get(HELD_ENV) == "1":
                return fn(*args, **kwargs)
            if commands_arg is not None:
                args, kwargs, commands = _batch_commands(args, kwargs, commands_arg)
                if commands is not None and not batch_needs_slot(commands):
                    return fn(*args, **kwargs)
            waited: float
            if getattr(_THREAD, "held", False):
                slot, note, waited = None, getattr(_THREAD, "note", None), 0.0
            else:
                total = slot_count() + SHORT_BATCH_EXTRA_SLOTS
                limit = kwargs.get("timeout_seconds")
                limit = max_wait_seconds if limit is None else limit
                slot, waited, note = _queued_wait(limit, total)
            # An immediate acquire leaves the rows byte-identical (no wait to report).
            seconds = None if note is None else round(waited, 3)
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                # NF-2026-02488: a raised batch still names a slot-starved run on the
                # rows the exception carries; the exception itself propagates unchanged.
                _stamp(getattr(exc, "results", None), note, seconds)
                raise
            finally:
                if slot is not None:
                    slot.release()
            _stamp(result, note, seconds)
            return result

        return wrapper

    return decorate
