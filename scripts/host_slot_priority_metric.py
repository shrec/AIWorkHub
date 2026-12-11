"""Grants served ahead of an accept-path waiter on one contended host slot (NF-2026-02541).

``--policy fifo`` (baseline) queues every waiter at the default class; ``--policy
priority`` (delta) runs the same path with the late accept waiter bound to the
accept class through ``bind_priority``. Counts grants, never wall time, and prints
exactly one ``AIWORKHUB_METRIC:`` line. Slot and ticket files live in a temporary
directory under the repo's ``.scratch/`` that is removed on exit.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))  # measure the candidate's own module

from aiworkhub import host_heavy_slots as hs  # noqa: E402

DEADLINE_SECONDS = 30.0
POLL_SECONDS = 0.01
MAX_WAITERS = 32


def _same(fn: Callable[..., Any]) -> Callable[..., Any]:
    return fn


def _wait_tickets(slots_dir: Path) -> int:
    tickets = slots_dir / hs.TICKETS_DIRNAME
    if not tickets.is_dir():
        return 0
    return sum(1 for path in tickets.iterdir() if path.name.startswith("wait-"))


def _queue(
    slots_dir: Path, name: str, order: list[str], wrap: Callable[..., Any]
) -> threading.Thread:
    """Start one waiter; it records ``name`` when granted the slot, then frees it."""

    def waiter() -> None:
        slot, _waited, reason = hs.wait_acquire(
            DEADLINE_SECONDS, poll_seconds=POLL_SECONDS, slots_dir=slots_dir, count=1
        )
        if slot is None:
            order.append(f"failed:{reason}")
            return
        order.append(name)
        slot.release()

    before = _wait_tickets(slots_dir)
    thread = threading.Thread(target=wrap(waiter), daemon=True)
    thread.start()
    deadline = time.monotonic() + DEADLINE_SECONDS
    while _wait_tickets(slots_dir) <= before:
        if time.monotonic() > deadline:
            raise SystemExit(f"host_slot_metric_ticket_never_registered:{name}")
        time.sleep(0.005)
    time.sleep(0.05)  # distinct wall-clock ticket stamps define first-come order
    return thread


def _scenario(slots_dir: Path, policy: str, waiters: int) -> list[str]:
    blocker = hs.try_acquire(slots_dir, 1)
    if blocker is None:
        raise SystemExit("host_slot_metric_blocker_unavailable")
    order: list[str] = []
    threads: list[threading.Thread] = []
    try:
        for index in range(waiters):
            threads.append(_queue(slots_dir, f"background-{index}", order, _same))
        if policy == "priority":
            with hs.slot_priority(hs.ACCEPT):
                threads.append(_queue(slots_dir, "accept", order, hs.bind_priority))
        else:
            threads.append(_queue(slots_dir, "accept", order, _same))
    finally:
        blocker.release()
        for thread in threads:
            thread.join(DEADLINE_SECONDS)
    if any(thread.is_alive() for thread in threads):
        raise SystemExit("host_slot_metric_waiter_never_finished")
    failed = [entry for entry in order if entry.startswith("failed:")]
    if failed or "accept" not in order:
        raise SystemExit(f"host_slot_metric_waiter_failed:{failed}")
    return order


@contextmanager
def _scratch_dir() -> Iterator[Path]:
    """A removed-on-exit temp dir under the repo's ``.scratch/``.

    A sandbox that refuses writes in the working tree gets the process's
    request-scoped TMPDIR instead, named on stderr (stdout carries only the metric).
    """

    scratch = ROOT / ".scratch"
    created = not scratch.exists()
    try:
        scratch.mkdir(exist_ok=True)
        holder = tempfile.TemporaryDirectory(prefix="host-slot-metric-", dir=scratch)
    except OSError as exc:
        cause = f"{type(exc).__name__}:{exc.errno}"
        print(f"host_slot_metric_scratch_fallback: {cause}", file=sys.stderr)
        created = False
        holder = tempfile.TemporaryDirectory(prefix="host-slot-metric-")
    try:
        with holder as tmp:
            yield Path(tmp)
    finally:
        if created:
            try:
                scratch.rmdir()
            except OSError:
                pass


def grants_ahead(policy: str, waiters: int) -> int:
    with _scratch_dir() as slots_dir:
        order = _scenario(slots_dir, policy, waiters)
    return order.index("accept")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", choices=("fifo", "priority"), required=True)
    parser.add_argument("--waiters", type=int, default=3)
    args = parser.parse_args(argv)
    if not 1 <= args.waiters <= MAX_WAITERS:
        parser.error(f"--waiters must be within 1..{MAX_WAITERS}")
    value = grants_ahead(args.policy, args.waiters)
    metric = {
        "metric": "accept_waiter_grants_ahead",
        "unit": "grants",
        "value": value,
        "direction": "lower",
        "max_regression_percent": 0,
    }
    print("AIWORKHUB_METRIC: " + json.dumps(metric, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
