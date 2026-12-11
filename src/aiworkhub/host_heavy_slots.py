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
import ntpath
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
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
_RANK = {name: rank for rank, name in enumerate(PRIORITY_CLASSES)}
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


def bind_priority(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return ``fn`` bound to the caller's current class.

    A thread-pool worker starts from its own context, so a submitted call would
    otherwise wait at ``finalization``; submit ``bind_priority(fn)`` instead.
    """

    priority = _PRIORITY.get()

    @functools.wraps(fn)
    def bound(*args: Any, **kwargs: Any) -> Any:
        with slot_priority(priority):
            return fn(*args, **kwargs)

    return bound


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
            if time.time() - stamp.stat().st_mtime < ELASTIC_COOLDOWN_SECONDS:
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


class TicketInfo(NamedTuple):
    """One ticket file's parsed name: ``{kind}-{priority}-{number}-{ns}-{pid}-{token}``.

    ``number`` is a waiter's eligible slot count, or a holder's slot index.
    """

    kind: str
    priority: str
    number: int
    started_ns: int
    pid: int
    token: str
    name: str

    @property
    def key(self) -> tuple[int, int, int, str]:
        """Service order: class first, then first-come (wall-clock stamp)."""

        return (_RANK[self.priority], self.started_ns, self.pid, self.token)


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
    if len(parts) != 6:
        return None
    kind, priority, number, started, pid, token = parts
    if kind not in _TICKET_KINDS or priority not in _RANK or not token.isalnum():
        return None
    if not (number.isdigit() and started.isdigit() and pid.isdigit()):
        return None
    try:
        return TicketInfo(kind, priority, int(number), int(started), int(pid), token, name)
    except ValueError:
        return None


def _open_ticket(
    slots_dir: Path,
    kind: str,
    priority: str,
    number: int,
    *,
    started_ns: int | None = None,
    token: str | None = None,
) -> _Ticket | None:
    """Create and lock one ticket; ``None`` when the ticket dir is unusable (first-come)."""

    from . import platform_io

    if kind not in _TICKET_KINDS or priority not in _RANK:
        raise ValueError(f"host_slot_ticket_invalid:{kind[:16]}:{priority[:32]}")
    stamp = time.time_ns() if started_ns is None else started_ns
    tag = secrets.token_hex(4) if token is None else token
    name = f"{kind}-{priority}-{int(number)}-{stamp}-{os.getpid()}-{tag}{TICKET_SUFFIX}"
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


def _ticket_alive(path: Path, info: TicketInfo, now_ns: int) -> bool:
    """True while the ticket's owner holds its lock; a dead owner's ticket is removed.

    An unlocked ticket within TICKET_GRACE_SECONDS of its stamp may be a live
    waiter between creating and locking it, so it is not probed.
    """

    from . import platform_io

    # abs(): a ticket stamped in the future (a backward clock step, a stray name)
    # must not keep the grace window forever and pin a phantom waiter ahead.
    if abs(now_ns - info.started_ns) < TICKET_GRACE_SECONDS * 1_000_000_000:
        return True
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
        if _ticket_alive(folder / name, info, now_ns):
            live.append(info)
    live.sort(key=lambda item: item.key)
    return live


def _reserved_width(directory: Path, key: tuple[int, int, int, str], own: str) -> int | None:
    """Widest eligible range of the live waiters ahead of ``key``; ``None`` when none.

    Slots below it are theirs to take first. A ticket-dir error reports none, so
    the waiter degrades to first-come instead of stalling.
    """

    try:
        ahead = [info.number for info in live_tickets(directory, kinds=("wait",), exclude=own)
                 if info.key < key]
    except OSError:
        return None
    return max(ahead) if ahead else None


def wait_acquire(
    max_wait_seconds: float,
    *,
    poll_seconds: float = POLL_SECONDS,
    slots_dir: Path | None = None,
    count: int | None = None,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[HostSlot | None, float, str]:
    """Wait at most ``max_wait_seconds`` for a slot; never raises ``OSError``.

    Returns ``(slot_or_None, waited_seconds, reason)`` where reason is
    ``acquired`` (first try), ``acquired_after_wait``, ``wait_timeout`` or
    ``slots_dir_unusable`` (fail open: the caller runs unslotted). While every
    fixed slot is held, measured host load may admit an elastic slot
    (NF-2026-02613, ``slot.kind == "elastic"``).

    NF-2026-02541: the waiter runs at :func:`current_priority` and, once its first
    try fails, holds a ``wait`` ticket until it returns. It takes no slot below
    the eligible range of a live waiter ahead of it (a strictly higher class, or
    its own class queued earlier) and no elastic slot while one exists.
    """

    started = clock()
    first_try = True
    window: list[float] | None = None
    directory = default_slots_dir() if slots_dir is None else Path(slots_dir)
    total = slot_count() if count is None else count
    priority = current_priority()
    started_ns, token = time.time_ns(), secrets.token_hex(4)
    key = (_RANK[priority], started_ns, os.getpid(), token)
    ticket: _Ticket | None = None
    try:
        while True:
            reserved = _reserved_width(directory, key, "" if ticket is None else ticket.info.name)
            try:
                if reserved is None:
                    slot = try_acquire(slots_dir, count)
                else:
                    slot = try_acquire(slots_dir, count, start=reserved)
            except OSError:
                return None, max(0.0, clock() - started), "slots_dir_unusable"
            if slot is None:
                busy, window = _cpu_busy(window)
                if reserved is None:
                    try:
                        slot = _try_elastic(slots_dir, busy)
                    except OSError:
                        slot = None  # elastic only adds to the fixed floor; failing keeps it
            waited = max(0.0, clock() - started)
            if slot is not None:
                return slot, waited, "acquired" if first_try else "acquired_after_wait"
            remaining = max_wait_seconds - waited
            if remaining <= 0:
                return None, waited, "wait_timeout"
            if ticket is None:
                try:
                    ticket = _open_ticket(
                        directory, "wait", priority, total, started_ns=started_ns, token=token
                    )
                except OSError:
                    ticket = None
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


_THREAD = threading.local()


@contextmanager
def hold(max_wait_seconds: float) -> Iterator[dict[str, Any] | None]:
    """Hold one slot on this thread; ``slotted`` batches inside it take no other.

    NF-2026-02551: a stage of several batches (neighbour run, serial rerun,
    base-red run) queued for a slot before each one. Thread-local, unlike
    ``HELD_ENV``, so the server's other threads still contend. Yields the wait
    note -- ``None`` for an immediate acquire or a slot already held -- which
    ``slotted`` copies onto the rows of every batch inside. A timeout or an
    unusable directory runs the stage unslotted, as ``slotted`` does.
    """

    if os.environ.get(HELD_ENV) == "1" or getattr(_THREAD, "held", False):
        yield None
        return
    total = slot_count()
    slot, waited, reason = wait_acquire(max(0, max_wait_seconds), count=total)
    note = None if reason == "acquired" else _wait_note(total, waited, slot, reason)
    _THREAD.held, _THREAD.note = True, note
    try:
        yield note
    finally:
        _THREAD.held, _THREAD.note = False, None
        if slot is not None:
            slot.release()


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
    for info in tickets:
        since = _iso_utc(info.started_ns)
        seconds = round(max(0.0, (now_ns - info.started_ns) / 1e9), 3)
        if info.kind == "wait":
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
                slot, waited, reason = wait_acquire(max(0, limit), count=total)
                note = None if reason == "acquired" else _wait_note(total, waited, slot, reason)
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
