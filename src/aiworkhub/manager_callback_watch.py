"""Host-side wake signal for a direct-chat Claude manager (NF-2026-01892).

Run as a background command; it exits as soon as a callback is claimable for
the given route, which re-invokes the model.  It only peeks -- it never claims,
leases or acknowledges, so ``aiworkhub_claude_callback_wait`` still returns the
same batch afterwards.  Each poll reads through a short-lived read-only
connection and never takes the task_queue write lease, so other writers are
never blocked by a long-running watch.

While it runs it keeps a heartbeat, ``{pid, updated_at, poll_interval, provider}``, at
``tool_guard_hook.manager_watch_heartbeat_path`` -- rewritten by atomic replace
at start and on every poll, removed on every exit -- so the manager's Stop
hook can tell a live watcher from none (NF-2026-02110). The heartbeat is the
watcher's only write and is best-effort: failing to write it never ends the
watch. It is also the route's watcher lease: health reports the route
``subscribed`` only while it is live for that provider (NF-2026-00805).
``--no-heartbeat`` writes none: the ``--watch-wake`` Stop hook runs this as its
one-shot peek child and holds the heartbeat itself (NF-2026-02706).

With ``--follow`` (NF-2026-01020) the watcher does not exit on a pending batch:
it emits one ``callback_pending`` JSON line per batch identity (the peek's
``batch_id``, else the batch's canonical JSON) not yet emitted by this process,
then keeps polling until ``--timeout``.  The same batch peeked on later polls is
never re-emitted; the seen-set keeps only the last ``FOLLOW_SEEN_LIMIT`` ids.
It still only peeks.  Expiry at ``--timeout`` is normal, even while a batch is
pending: the watcher never re-arms itself.  On a Claude route the Stop hook
does (``tool_guard_hook.watch_wake``), and until then ``manager_mailbox`` health
names the gap as ``wake_path_missing`` (NF-2026-02905).

Exit codes: 0 callback pending, 3 timeout, 2 store error.  With ``--follow``
the process ends only on timeout (3) or a store error (2).  A not-ready store
(``callback_store_not_ready``) is not an error for ``--follow`` at first
(NF-2026-02483): it emits ``{"status":"store_not_ready","reason":...,"attempt":n}``,
sleeps with exponential backoff (``poll_interval`` doubling, capped at
``NOT_READY_BACKOFF_CAP_SECONDS``), keeps the heartbeat alive and retries.  It
exits 2 only once not-ready has lasted longer than
``NOT_READY_WALL_CLOCK_SECONDS``; any other store error exits 2 at once, and
without ``--follow`` a not-ready store exits 2 immediately.  A busy/locked peek
(``sqlite3.OperationalError`` "database is locked"/"database is busy"/"database
table is locked", NF-2026-02934) is retried the same way in both modes, emitting
``{"status":"store_busy","reason":...,"attempt":n}``; it exits 2 only once busy
has lasted longer than ``NOT_READY_WALL_CLOCK_SECONDS``, and a successful poll
resets it.  Every other sqlite3 error still exits 2 at once.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import OrderedDict
from pathlib import Path
from typing import Sequence

from . import callback_store
from .sqlite_readonly import connect_readonly
from .tool_guard_hook import (
    manager_watch_heartbeat_path,
    remove_manager_watch_heartbeat,
    write_manager_watch_heartbeat,
)

EXIT_PENDING = 0
EXIT_ERROR = 2
EXIT_TIMEOUT = 3


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


# The heartbeat's one writer and remover live beside its path and its reader in
# the stdlib-only hook, which also holds it for ``--watch-wake`` (NF-2026-02706).
_write_heartbeat = write_manager_watch_heartbeat
_remove_heartbeat = remove_manager_watch_heartbeat


SEED_PEEK_INTERVAL_SECONDS = 30.0
FOLLOW_SEEN_LIMIT = 1024
# NF-2026-02483: --follow retries a not-ready store with exponential backoff
# (poll_interval doubling, capped) and gives up once it has lasted this long.
NOT_READY_WALL_CLOCK_SECONDS = 300.0
NOT_READY_BACKOFF_CAP_SECONDS = 30.0
# NF-2026-02934: sqlite3.OperationalError messages that mean a transient busy/locked store.
_BUSY_MESSAGES = ("database is locked", "database is busy", "database table is locked")


def _is_busy_error(exc: BaseException) -> bool:
    """True only for an OperationalError that reports a busy/locked database."""

    return isinstance(exc, sqlite3.OperationalError) and any(m in str(exc).lower() for m in _BUSY_MESSAGES)


def _batch_identity(batch: dict) -> str:
    """The batch id the peek returned, else the batch's canonical JSON."""

    batch_id = batch.get("batch_id")
    if batch_id:
        return f"batch_id:{batch_id}"
    return "json:" + json.dumps(batch, sort_keys=True)


def _peek_once(db_path: Path, args: argparse.Namespace, include_seed: bool) -> dict | None:
    """One read-only peek through a short-lived connection."""

    conn = connect_readonly(db_path)
    try:
        conn.row_factory = sqlite3.Row
        # NF-2026-01112: never wake on a review_ready/worker_done batch
        # of a card the manager already decided (done/archived); it
        # stays queued for callback_wait, untouched.  The plain peek
        # runs first; only a decided batch triggers a skip_decided
        # re-peek for the next actionable one.
        batch = callback_store.peek_claimable_callback(
            conn,
            provider=args.provider,
            origin_thread_id=args.origin_thread_id,
            include_seed=include_seed,
        )
        if callback_store.peek_batch_decided(conn, batch):
            batch = callback_store.peek_claimable_callback(
                conn,
                provider=args.provider,
                origin_thread_id=args.origin_thread_id,
                include_seed=include_seed,
                skip_decided=True,
            )
        return batch
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aiworkhub.manager_callback_watch")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--provider", required=True)
    parser.add_argument("--origin-thread-id", required=True)
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument(
        "--follow",
        action="store_true",
        help="stay alive and emit one JSON line per newly pending batch until --timeout",
    )
    parser.add_argument(
        "--no-heartbeat",
        action="store_true",
        help="write no heartbeat: the caller holds it (the --watch-wake Stop hook)",
    )
    args = parser.parse_args(argv)
    poll_interval = max(0.05, args.poll_interval)
    deadline = time.monotonic() + max(0.0, args.timeout)
    try:
        heartbeat = (
            None
            if args.no_heartbeat
            else manager_watch_heartbeat_path(Path(args.repo).resolve(), args.origin_thread_id)
        )
    except (OSError, RuntimeError, ValueError):
        heartbeat = None
    last_seed_at: float | None = None
    # --follow only: identities already emitted, oldest first, capped at FOLLOW_SEEN_LIMIT.
    seen: OrderedDict[str, None] = OrderedDict()
    # --follow only: when the store first reported not-ready (monotonic), and how often in a row.
    not_ready_since: float | None = None
    not_ready_attempt = 0
    db_path: Path | None = None
    try:
        while True:
            _write_heartbeat(heartbeat, poll_interval, args.provider)
            now = time.monotonic()
            include_seed = last_seed_at is None or (now - last_seed_at) >= SEED_PEEK_INTERVAL_SECONDS
            try:
                if db_path is None:
                    db_path = callback_store.resolve_db_path(args.repo)
                batch = _peek_once(db_path, args, include_seed)
            except (callback_store.CallbackStoreError, sqlite3.OperationalError) as exc:
                # NF-2026-02483: a transient not-ready store must not end a
                # --follow watch; any other store error, or a not-ready that
                # outlasts NOT_READY_WALL_CLOCK_SECONDS, still exits.
                # NF-2026-02934: a busy/locked peek is retried the same way in
                # both modes; every other sqlite3 error still exits at once.
                if _is_busy_error(exc):
                    status, reason = "store_busy", f"{type(exc).__name__}: {exc}"
                elif args.follow and isinstance(exc, callback_store.CallbackStoreError) and (
                    exc.category == callback_store._NOT_READY_CATEGORY
                ):
                    status, reason = "store_not_ready", exc.reason
                else:
                    raise
                now = time.monotonic()
                if not_ready_since is None:
                    not_ready_since = now
                if now - not_ready_since > NOT_READY_WALL_CLOCK_SECONDS:
                    raise
                not_ready_attempt += 1
                _emit({"status": status, "reason": reason, "attempt": not_ready_attempt})
                backoff = min(NOT_READY_BACKOFF_CAP_SECONDS, poll_interval * 2 ** min(not_ready_attempt - 1, 16))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _emit({"status": "timeout"})
                    return EXIT_TIMEOUT
                # Advertise the longer backoff sleep so the lease never looks stale mid-backoff.
                _write_heartbeat(heartbeat, backoff, args.provider)
                time.sleep(min(backoff, remaining))
                continue
            not_ready_since = None
            not_ready_attempt = 0
            if include_seed:
                # Seed scan ran this poll; throttle until SEED_PEEK_INTERVAL_SECONDS elapses.
                last_seed_at = now
            if batch is not None:
                if not args.follow:
                    _emit({"status": "callback_pending", **batch})
                    return EXIT_PENDING
                identity = _batch_identity(batch)
                if identity not in seen:
                    _emit({"status": "callback_pending", **batch})
                seen[identity] = None
                seen.move_to_end(identity)
                while len(seen) > FOLLOW_SEEN_LIMIT:
                    seen.popitem(last=False)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _emit({"status": "timeout"})
                return EXIT_TIMEOUT
            time.sleep(min(poll_interval, remaining))
    except (callback_store.CallbackStoreError, sqlite3.Error, OSError, ValueError) as exc:
        _emit({"status": "error", "reason": f"{type(exc).__name__}: {exc}"})
        return EXIT_ERROR
    finally:
        _remove_heartbeat(heartbeat)


if __name__ == "__main__":
    raise SystemExit(main())
