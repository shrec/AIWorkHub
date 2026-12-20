"""Hub-managed named resources with one persisted FIFO queue (NF-2026-02240).

Every holder and waiter of a named resource such as ``cpu_heavy`` is one row
of the runtime-DB table ``hub_resource_queue``. The head of a resource's queue
is its waiting row with the highest priority, oldest enqueue id first, so equal
priorities are strict FIFO; the head takes the resource only while no row holds
it. A row whose process is provably dead is removed by the next acquirer that
looks, so a crashed holder never wedges the queue. Liveness is the runtime's
single answer, ``platform_io.process_is_alive`` (alive unless proven dead).

NF-2026-01003: an entry may declare ``{ram_gb, cores, gpu}``. A declared head
may then join current holders that all declared too, while its RAM plus theirs
stays within the observed free RAM minus the reserve and its GPUs plus theirs
within the observed GPU count. An undeclared entry is exclusive, as before.

Writes go through ``task_store``'s one cross-process writer lease and are short
``BEGIN IMMEDIATE`` transactions; nothing waits while holding the database.
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import db_writer, task_store

STATUS_SCHEMA_ID = "aiworkhub.hub_resource_status.v1"
CPU_HEAVY = "cpu_heavy"
KNOWN_RESOURCES: frozenset[str] = frozenset({CPU_HEAVY})
POLL_SECONDS = 0.5
MAX_OWNER_CHARS = 200
MAX_STATUS_ROWS = 200
MIN_PRIORITY = -100
MAX_PRIORITY = 100
GIB = 1 << 30
REQUEST_KEYS = ("ram_gb", "cores", "gpu")
# Upper bounds of one declaration: far above any host, low enough that no
# arithmetic on a declaration can overflow (``resource_request``).
MAX_REQUEST_RAM_GB = 65536
MAX_REQUEST_CORES = 4096
MAX_REQUEST_GPU = 64
GPU_PROBE_TIMEOUT_SECONDS = 10.0
# The checkout this module runs from (``src/aiworkhub/..``): never a source of the GPU probe.
_SOURCE_ROOT = Path(__file__).resolve().parents[2]

_TABLE_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS hub_resource_queue ("
    " entry_id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " resource TEXT NOT NULL,"
    " owner TEXT NOT NULL,"
    " priority INTEGER NOT NULL DEFAULT 0,"
    " state TEXT NOT NULL CHECK (state IN ('waiting', 'holding')),"
    " pid INTEGER NOT NULL,"
    " enqueued_at REAL NOT NULL,"
    " acquired_at REAL)",
    "CREATE INDEX IF NOT EXISTS idx_hub_resource_queue_order"
    " ON hub_resource_queue(resource, state, priority, entry_id)",
)
# Added to any table that lacks them (one an older runtime created included);
# NULL is an undeclared entry.
_DECLARATION_COLUMNS = (("ram_gb", "REAL"), ("cores", "INTEGER"), ("gpu", "INTEGER"))
# Holders first, then the waiters in the exact order they will be served.
_QUEUE_ORDER = "CASE state WHEN 'holding' THEN 0 ELSE 1 END, priority DESC, entry_id ASC"


class ResourceQueueError(RuntimeError):
    """A refused queue operation; ``str(exc)`` is a stable ``cause:detail`` code."""


WAIT_TIMEOUT_REASON = "resource_wait_timeout"


class ResourceWaitTimeout(ResourceQueueError):
    """The queue made no progress for the whole limit; the waiter row was withdrawn."""


# NF-2026-01003: the class of a process the host killed (OOM killer, ``kill -9``):
# an infrastructure outcome, never the candidate's or the step's own verdict.
RESOURCE_EXHAUSTED = "resource_exhausted"
SIGKILL_RETURNCODE = -9
PEAK_RSS_BASIS = "largest_waited_descendant"
CLASSIFICATION_KEYS = ("failure_class", "peak_rss_bytes", "peak_rss_basis")


def children_peak_rss_bytes() -> int | None:
    """Peak RSS of the largest child this process has waited for; ``None`` when unmeasured.

    An upper bound for one child: the kernel keeps a single high-water mark for
    all of them. Windows has no such counter.
    """
    try:
        posix_resource: Any = importlib.import_module("resource")
        peak = int(posix_resource.getrusage(posix_resource.RUSAGE_CHILDREN).ru_maxrss)
    except (ImportError, AttributeError, OSError, ValueError):
        return None
    if peak <= 0:
        return None
    from . import platform_io

    return peak if platform_io.is_macos() else peak * 1024  # bytes on macOS, else KiB


def sigkill_classification(returncode: object, *, hub_killed: bool = False) -> dict[str, Any]:
    """The :data:`CLASSIFICATION_KEYS` of a SIGKILLed process, ``{}`` for any other exit.

    ``hub_killed`` marks a process the hub itself killed (timeout, stall): that
    row already names its own cause.
    """
    if hub_killed or type(returncode) is not int or returncode != SIGKILL_RETURNCODE:
        return {}
    found: dict[str, Any] = {"failure_class": RESOURCE_EXHAUSTED}
    peak = children_peak_rss_bytes()
    if peak is not None:
        found.update(peak_rss_bytes=peak, peak_rss_basis=PEAK_RSS_BASIS)
    return found


@dataclass(frozen=True)
class ResourceRequest:
    """What one entry declares it will use; built by :func:`resource_request`."""

    ram_gb: float
    cores: int = 1
    gpu: int = 0

    def as_record(self) -> dict[str, Any]:
        return {"ram_gb": self.ram_gb, "cores": self.cores, "gpu": self.gpu}


@dataclass(frozen=True)
class HostBudget:
    """One observation of the host; ``None`` is unmeasured, never unlimited.

    ``ram_bytes`` is free RAM and ``ram_capacity_bytes`` installed RAM, both
    already minus the reserve (:func:`ram_budget_bytes`).
    """

    ram_bytes: int | None = None
    gpu_count: int | None = None
    ram_capacity_bytes: int | None = None


@dataclass(frozen=True)
class ResourceLease:
    db_path: Path
    resource: str
    owner: str
    entry_id: int
    priority: int
    waited_seconds: float
    resources: ResourceRequest | None = None

    def as_record(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "resource": self.resource,
            "owner": self.owner,
            "entry_id": self.entry_id,
            "priority": self.priority,
            "waited_seconds": self.waited_seconds,
        }
        if self.resources is not None:
            record["resources"] = self.resources.as_record()
        return record


def default_db_path(repo_root: str | os.PathLike[str]) -> Path:
    """The verified canonical runtime database of one repository."""
    return task_store.canonical_db_path(repo_root)


def status_reply(repo_root: str | os.PathLike[str], resource: str = "") -> dict[str, Any]:
    """Manager tool reply: the queue view, or a named refusal (never an empty pass).

    NF-2026-02499: the reply also carries ``provider_quota`` -- per provider the
    last quota refusal, its kind, reset_at and the parked card count.
    NF-2026-02541: and ``host_slots`` -- the host heavy-slot holders and queued
    waiters with their priority class and wait start (``host_heavy_slots.status``),
    which needs no runtime database, so a refusal carries it too.
    """
    from . import host_heavy_slots

    try:
        db_path = default_db_path(repo_root)
        reply = status(db_path, resource)
    except (ResourceQueueError, task_store.TaskStoreError, sqlite3.Error, OSError) as exc:
        return {
            "schema_id": STATUS_SCHEMA_ID,
            "ok": False,
            "readonly": True,
            "error": f"{type(exc).__name__}:{exc}"[:300],
            "host_slots": host_heavy_slots.status(),
        }
    reply["provider_quota"] = _provider_quota_gauge(db_path)
    reply["host_slots"] = host_heavy_slots.status()
    return reply


def _resource(name: object) -> str:
    if not isinstance(name, str) or name not in KNOWN_RESOURCES:
        raise ResourceQueueError(f"resource_unknown:{str(name)[:64]}")
    return name


def _owner(owner: object) -> str:
    text = str(owner or "").strip()
    if not text or len(text) > MAX_OWNER_CHARS:
        raise ResourceQueueError("resource_owner_invalid")
    return text


def _priority(priority: object) -> int:
    if type(priority) is not int or not MIN_PRIORITY <= priority <= MAX_PRIORITY:
        raise ResourceQueueError(f"resource_priority_invalid:{priority!r}"[:80])
    return priority


def wait_limit(value: object) -> float:
    """The no-progress limit in seconds, ``0`` for none; anything else is refused."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not 0 <= value < float("inf")
    ):
        raise ResourceQueueError(f"resource_wait_limit_invalid:{value!r}"[:80])
    return float(value)


def resource_request(value: object) -> ResourceRequest:
    """One validated ``{ram_gb, cores, gpu}`` declaration; a refusal names the bad key.

    ``ram_gb`` (GiB, above 0) is required: co-running rests on it. ``cores``
    defaults to 1 and ``gpu`` to 0.
    """
    if isinstance(value, ResourceRequest):
        return value
    if not isinstance(value, Mapping):
        raise ResourceQueueError("resource_request_invalid:not_an_object")
    unknown = sorted(str(key) for key in value if key not in REQUEST_KEYS)
    if unknown:
        raise ResourceQueueError(f"resource_request_invalid:unknown_key:{unknown[0][:40]}")
    ram, cores, gpu = value.get("ram_gb"), value.get("cores", 1), value.get("gpu", 0)
    if (
        isinstance(ram, bool)
        or not isinstance(ram, (int, float))
        or not 0 < ram <= MAX_REQUEST_RAM_GB
    ):
        raise ResourceQueueError(_request_refusal("ram_gb", ram, MAX_REQUEST_RAM_GB))
    if type(cores) is not int or not 1 <= cores <= MAX_REQUEST_CORES:
        raise ResourceQueueError(_request_refusal("cores", cores, MAX_REQUEST_CORES))
    if type(gpu) is not int or not 0 <= gpu <= MAX_REQUEST_GPU:
        raise ResourceQueueError(_request_refusal("gpu", gpu, MAX_REQUEST_GPU))
    return ResourceRequest(ram_gb=float(ram), cores=cores, gpu=gpu)


def _request_refusal(key: str, value: object, limit: int) -> str:
    """``resource_request_invalid:<key>:<value>`` with the limit, bounded for any value.

    ``repr`` of a huge int can itself raise (Python's int string-digit limit).
    """
    try:
        shown = repr(value)
    except ValueError:
        shown = f"<{type(value).__name__}>"
    return f"resource_request_invalid:{key}:{shown[:40]}:limit={limit}"


def ram_budget_bytes(memory_bytes: int) -> int:
    """``memory_bytes`` minus the reserve that is never handed out (xdist's own fraction)."""
    from .validation_runner import XDIST_MEMORY_RESERVE_FRACTION

    return int(int(memory_bytes) * (1.0 - XDIST_MEMORY_RESERVE_FRACTION))


def nvidia_smi_path() -> str | None:
    """The one ``nvidia-smi`` this module will run, or ``None`` when none is trusted.

    Never ``shutil.which``: on Windows it searches the current directory first and
    honours PATHEXT (``.bat``/``.cmd``), and a host job's cwd is the repository.
    Only absolute ``PATH`` entries count, only the exact executable name, only a
    regular executable file whose resolved path is outside the cwd and the
    repository root.
    """
    from . import platform_io

    name = "nvidia-smi.exe" if platform_io.is_windows() else "nvidia-smi"
    try:
        fenced = (Path.cwd().resolve(), _SOURCE_ROOT)
    except (OSError, RuntimeError):
        return None
    for entry in os.get_exec_path():
        if not entry or not Path(entry).is_absolute():
            continue
        try:
            resolved = (Path(entry) / name).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        if any(resolved == root or resolved.is_relative_to(root) for root in fenced):
            continue
        return str(resolved)
    return None


def observed_gpu_count() -> int | None:
    """GPUs ``nvidia-smi`` lists, or ``None`` when they cannot be counted."""
    executable = nvidia_smi_path()
    if executable is None:
        return None
    try:
        listed = subprocess.run(  # noqa: S603 - fixed argv, shell=False
            [executable, "--query-gpu=index", "--format=csv,noheader"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=GPU_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None
    return sum(1 for line in listed.stdout.splitlines() if line.strip())


def host_observer(request: ResourceRequest) -> Callable[[], HostBudget]:
    """Samples the host for ``request``: free RAM on every call, fixed hardware once."""
    from . import platform_io

    gpus = observed_gpu_count() if request.gpu else None
    total = platform_io.total_memory_bytes()
    capacity = None if total is None else ram_budget_bytes(total)

    def observe() -> HostBudget:
        available = platform_io.available_memory_bytes()
        return HostBudget(
            ram_bytes=None if available is None else ram_budget_bytes(available),
            gpu_count=gpus,
            ram_capacity_bytes=capacity,
        )

    return observe


def _refuse_impossible(request: ResourceRequest, budget: HostBudget) -> None:
    """Refuse what this host can never grant, so it never blocks the queue behind it."""
    capacity = budget.ram_capacity_bytes
    if capacity is not None and request.ram_gb * GIB > capacity:
        raise ResourceQueueError(
            f"resource_request_exceeds_host:ram_gb:{request.ram_gb:g}>{capacity / GIB:.2f}"
        )
    if request.gpu:
        if budget.gpu_count is None:
            raise ResourceQueueError("resource_request_unobservable:gpu")
        if request.gpu > budget.gpu_count:
            raise ResourceQueueError(
                f"resource_request_exceeds_host:gpu:{request.gpu}>{budget.gpu_count}"
            )


def _fits(request: ResourceRequest, held: list[ResourceRequest], budget: HostBudget) -> bool:
    """Whether ``request`` beside the declared holders stays inside the observed budget.

    Unmeasured RAM admits only a lone holder; an unmeasured GPU count admits
    no GPU request. ``cores`` is recorded, never a reason to wait.
    """
    if request.gpu:
        gpus = request.gpu + sum(item.gpu for item in held)
        if budget.gpu_count is None or gpus > budget.gpu_count:
            return False
    if budget.ram_bytes is None:
        return not held
    return (request.ram_gb + sum(item.ram_gb for item in held)) * GIB <= budget.ram_bytes


def _row_request(row: sqlite3.Row) -> ResourceRequest | None:
    """The declaration stored on a queue row; ``None`` for an undeclared entry."""
    if "ram_gb" not in row.keys() or row["ram_gb"] is None:
        return None
    return ResourceRequest(
        ram_gb=float(row["ram_gb"]), cores=int(row["cores"]), gpu=int(row["gpu"])
    )


def _ensure_table(conn: sqlite3.Connection) -> None:
    for statement in _TABLE_STATEMENTS:
        conn.execute(statement)
    present = {str(row["name"]) for row in conn.execute("PRAGMA table_info(hub_resource_queue)")}
    for column, kind in _DECLARATION_COLUMNS:
        if column not in present:
            conn.execute(f"ALTER TABLE hub_resource_queue ADD COLUMN {column} {kind}")


def _process_is_alive(pid: int) -> bool:
    from . import platform_io

    return platform_io.process_is_alive(pid)


def enqueue(
    db_path: str | os.PathLike[str],
    resource: str,
    owner: str,
    *,
    priority: int = 0,
    pid: int | None = None,
    clock: Callable[[], float] = time.time,
    resources: object = None,
) -> int:
    """Append one waiter and return its enqueue id."""
    name, who, rank = _resource(resource), _owner(owner), _priority(priority)
    request = None if resources is None else resource_request(resources)
    declared = (None, None, None) if request is None else (request.ram_gb, request.cores, request.gpu)
    with task_store._write_connection(Path(db_path)) as conn:
        task_store._begin_immediate(conn)
        _ensure_table(conn)
        cursor = conn.execute(
            "INSERT INTO hub_resource_queue"
            " (resource, owner, priority, state, pid, enqueued_at, ram_gb, cores, gpu)"
            " VALUES (?, ?, ?, 'waiting', ?, ?, ?, ?, ?)",
            (
                name,
                who,
                rank,
                int(os.getpid() if pid is None else pid),
                float(clock()),
                *declared,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid or 0)


def try_take(
    db_path: str | os.PathLike[str],
    entry_id: int,
    *,
    is_alive: Callable[[int], bool] | None = None,
    clock: Callable[[], float] = time.time,
    budget: HostBudget | None = None,
) -> bool:
    """Make ``entry_id`` a holder if it may take the resource now; idempotent.

    Without a ``budget`` the host counts as unmeasured: a declared entry then
    takes the resource only alone, like an undeclared one.
    """
    return not _take_or_ahead(db_path, entry_id, is_alive=is_alive, clock=clock, budget=budget)


def _take_or_ahead(
    db_path: str | os.PathLike[str],
    entry_id: int,
    *,
    is_alive: Callable[[int], bool] | None,
    clock: Callable[[], float],
    budget: HostBudget | None = None,
) -> list[tuple[int, str]]:
    """Take the resource (empty list), or the ``(entry_id, state)`` rows it waits for.

    Those are the live rows ahead, or, for a declared head that is over the
    observed budget with no holder left to wait for, its own row.
    """
    alive = is_alive or _process_is_alive
    with task_store._write_connection(Path(db_path)) as conn:
        task_store._begin_immediate(conn)
        _ensure_table(conn)
        row = conn.execute(
            "SELECT resource, state, ram_gb, cores, gpu FROM hub_resource_queue WHERE entry_id = ?",
            (int(entry_id),),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise ResourceQueueError(f"resource_queue_entry_missing:{entry_id}")
        if row["state"] == "holding":
            conn.rollback()
            return []
        rows = conn.execute(
            "SELECT entry_id, state, pid, ram_gb, cores, gpu FROM hub_resource_queue"
            f" WHERE resource = ? ORDER BY {_QUEUE_ORDER}",
            (row["resource"],),
        ).fetchall()
        dead = {
            int(other["entry_id"])
            for other in rows
            if int(other["entry_id"]) != int(entry_id) and not alive(int(other["pid"]))
        }
        if dead:
            conn.executemany(
                "DELETE FROM hub_resource_queue WHERE entry_id = ?",
                [(value,) for value in sorted(dead)],
            )
        live_rows = [other for other in rows if int(other["entry_id"]) not in dead]
        live = [(int(other["entry_id"]), str(other["state"])) for other in live_rows]
        ahead = live[: live.index((int(entry_id), "waiting"))]
        request = _row_request(row)
        if request is not None and all(state == "holding" for _entry, state in ahead):
            # NF-2026-01003: a declared head may join holders that all declared.
            holders = [_row_request(other) for other in live_rows[: len(ahead)]]
            held_requests = [item for item in holders if item is not None]
            if len(held_requests) == len(holders):
                if _fits(request, held_requests, budget or HostBudget()):
                    ahead = []
                elif not ahead:
                    ahead = [(int(entry_id), "waiting")]
        if ahead:
            conn.commit()
            return ahead
        conn.execute(
            "UPDATE hub_resource_queue SET state = 'holding', acquired_at = ?"
            " WHERE entry_id = ?",
            (float(clock()), int(entry_id)),
        )
        conn.commit()
        return []


def release(db_path: str | os.PathLike[str], entry_id: int) -> bool:
    """Remove one holder or waiter row; ``False`` when it was already gone."""
    with task_store._write_connection(Path(db_path)) as conn:
        task_store._begin_immediate(conn)
        _ensure_table(conn)
        cursor = conn.execute(
            "DELETE FROM hub_resource_queue WHERE entry_id = ?", (int(entry_id),)
        )
        conn.commit()
        return cursor.rowcount > 0


def acquire(
    db_path: str | os.PathLike[str],
    resource: str,
    owner: str,
    *,
    max_wait_seconds: float,
    priority: int = 0,
    poll_seconds: float = POLL_SECONDS,
    sleep: Callable[[float], object] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
    is_alive: Callable[[int], bool] | None = None,
    pid: int | None = None,
    resources: object = None,
    observe: Callable[[], HostBudget] | None = None,
) -> ResourceLease:
    """Wait in FIFO order for ``resource``; the waiter row never outlives a failure.

    NF-2026-02857: ``max_wait_seconds`` bounds the time WITHOUT queue progress, not
    the total wait: the clock restarts whenever the front entry changes or this
    waiter moves up. ``0`` means no deadline; dead holders are still reaped.

    NF-2026-01003: ``resources`` declares ``{ram_gb, cores, gpu}``. The host is
    sampled (``observe``, default :func:`host_observer`) before each poll, never
    inside the write transaction. A declaration the host can never satisfy is
    refused by name before it is queued.
    """
    limit = wait_limit(max_wait_seconds)
    request = None if resources is None else resource_request(resources)
    sample: Callable[[], HostBudget | None] = lambda: None  # noqa: E731
    if request is not None:
        sample = observe or host_observer(request)
        _refuse_impossible(request, sample() or HostBudget())
    entry_id = enqueue(
        db_path, resource, owner, priority=priority, pid=pid, clock=wall_clock, resources=request
    )
    started = progressed = clock()
    seen: list[tuple[int, str]] = []
    try:
        while True:
            # NF-2026-02862: a poll that loses the write lease is "not taken this
            # round", never a failure of the wait: the row keeps its FIFO place,
            # the round counts as no progress, and the deadline below still bounds it.
            polled: list[tuple[int, str]] | None
            budget = sample()
            try:
                polled = _take_or_ahead(
                    db_path, entry_id, is_alive=is_alive, clock=wall_clock, budget=budget
                )
            except db_writer.WriteLeaseTimeout:
                polled = None
            now = clock()
            if polled is not None:
                if not polled:
                    return ResourceLease(
                        db_path=Path(db_path),
                        resource=resource,
                        owner=_owner(owner),
                        entry_id=entry_id,
                        priority=priority,
                        waited_seconds=round(max(0.0, now - started), 3),
                        resources=request,
                    )
                if seen and (polled[0] != seen[0] or len(polled) < len(seen)):
                    progressed = now
                seen = polled
            pause = float(poll_seconds)
            if limit:
                idle = now - progressed
                if idle >= limit:
                    raise ResourceWaitTimeout(f"{WAIT_TIMEOUT_REASON}:{resource}:{limit:g}s")
                pause = min(pause, limit - idle)
            sleep(max(0.0, pause))
    except BaseException:
        try:
            release(db_path, entry_id)
        except db_writer.WriteLeaseTimeout:
            # NF-2026-02862: never let the cleanup's lease timeout replace the
            # original error; a later acquirer's dead-pid sweep reclaims the row.
            pass
        raise


@contextmanager
def held(
    db_path: str | os.PathLike[str],
    resource: str,
    owner: str,
    **kwargs: Any,
) -> Iterator[ResourceLease]:
    """Hold ``resource`` for the block; released on every exit path."""
    lease = acquire(db_path, resource, owner, **kwargs)
    try:
        yield lease
    finally:
        release(db_path, lease.entry_id)


def _read_rows(path: Path, names: list[str], limit: int) -> list[sqlite3.Row]:
    if not path.exists():
        return []
    conn = task_store._connect(path, readonly=True)
    try:
        placeholders = ",".join("?" for _ in names)
        # ``*``: a table an older runtime created has no declaration columns yet.
        return conn.execute(
            f"SELECT * FROM hub_resource_queue WHERE resource IN ({placeholders})"
            f" ORDER BY resource, {_QUEUE_ORDER} LIMIT ?",
            (*names, int(limit)),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    finally:
        conn.close()


def status(
    db_path: str | os.PathLike[str],
    resource: str = "",
    *,
    clock: Callable[[], float] = time.time,
    limit: int = MAX_STATUS_ROWS,
) -> dict[str, Any]:
    """Read-only queue view: holder, ordered waiters, priority and wait time.

    An entry that declared resources carries them as ``resources``; holders
    admitted beside ``holder`` (NF-2026-01003) are listed in ``co_holders``,
    a key that is absent while there is at most one holder.
    """
    names = [_resource(resource)] if resource else sorted(KNOWN_RESOURCES)
    bound = max(1, min(int(limit), MAX_STATUS_ROWS))
    rows = _read_rows(Path(db_path), names, bound + 1)
    now = float(clock())
    views: dict[str, dict[str, Any]] = {
        name: {"resource": name, "holder": None, "waiters": [], "waiter_count": 0}
        for name in names
    }
    for row in rows[:bound]:
        view = views[str(row["resource"])]
        enqueued = float(row["enqueued_at"])
        acquired = row["acquired_at"]
        entry: dict[str, Any] = {
            "entry_id": int(row["entry_id"]),
            "owner": str(row["owner"]),
            "priority": int(row["priority"]),
            "pid": int(row["pid"]),
            "enqueued_at": enqueued,
            "wait_seconds": round(
                max(0.0, (float(acquired) if acquired is not None else now) - enqueued), 3
            ),
        }
        declared = _row_request(row)
        if declared is not None:
            entry["resources"] = declared.as_record()
        if row["state"] == "holding":
            entry["acquired_at"] = float(acquired) if acquired is not None else None
            entry["held_seconds"] = round(
                max(0.0, now - (float(acquired) if acquired is not None else now)), 3
            )
            if view["holder"] is None:
                view["holder"] = entry
            else:
                view.setdefault("co_holders", []).append(entry)
        else:
            entry["position"] = len(view["waiters"]) + 1
            view["waiters"].append(entry)
            view["waiter_count"] = len(view["waiters"])
    return {
        "schema_id": STATUS_SCHEMA_ID,
        "ok": True,
        "readonly": True,
        "resources": [views[name] for name in names],
        "truncated": len(rows) > bound,
    }


def _provider_quota_gauge(path: Path) -> dict[str, Any]:
    """NF-2026-02499: the provider quota gauge, or a named refusal, never a blank."""
    try:
        return task_store.provider_quota_gauge(path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return {
            "schema_id": task_store.PROVIDER_QUOTA_GAUGE_SCHEMA_ID,
            "ok": False,
            "error": f"{type(exc).__name__}:{exc}"[:300],
        }


BOOTSTRAP_QUOTA_SCHEMA_ID = "aiworkhub.bootstrap_provider_quota.v1"
BOOTSTRAP_QUOTA_FIELDS: tuple[str, ...] = ("provider", "reset_at", "parked_count", "next_resume_at")


def bootstrap_quota_summary(repo_root: str | os.PathLike[str]) -> dict[str, Any] | None:
    """NF-2026-02537: the compact provider quota summary for manager bootstrap.

    A projection of the NF-2026-02499 gauge (``provider_quota`` on
    ``aiworkhub_manager_resource_status``), never a second computation: per
    provider only provider, reset_at, parked_count and next_resume_at.
    ``None`` -- the bootstrap reply then carries no key at all -- unless the
    gauge reads ok and reports a parked card or a provider quota refusal.  A
    gauge that cannot be read is also ``None``: it must never fail bootstrap,
    and ``aiworkhub_manager_resource_status`` still names that failure.
    """
    try:
        gauge = _provider_quota_gauge(default_db_path(repo_root))
    except Exception:  # noqa: BLE001 -- a gauge failure never fails bootstrap
        return None
    if not isinstance(gauge, dict) or gauge.get("ok") is not True:
        return None
    providers = [row for row in gauge.get("providers") or () if isinstance(row, dict)]
    parked_total = gauge.get("parked_total")
    parked = type(parked_total) is int and parked_total > 0
    refused = any(row.get("refusal_kind") or row.get("last_refusal_at") for row in providers)
    if not parked and not refused:
        return None
    summary: dict[str, Any] = {
        "schema_id": BOOTSTRAP_QUOTA_SCHEMA_ID,
        "parked_total": parked_total if type(parked_total) is int else 0,
        "providers": [
            {field: row.get(field) for field in BOOTSTRAP_QUOTA_FIELDS} for row in providers
        ],
        "detail_request": {"tool": "aiworkhub_manager_resource_status"},
    }
    if gauge.get("truncated") is True:
        summary["truncated"] = True
    return summary
