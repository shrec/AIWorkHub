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
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path
from typing import Sequence

from . import callback_store, runtime_generation
from .process_identity import _pid_alive
from .sqlite_readonly import connect_readonly
from .tool_guard_hook import (
    WATCHER_MODULE,
    manager_watch_heartbeat_path,
    remove_manager_watch_heartbeat,
    write_manager_watch_heartbeat,
)

EXIT_PENDING = 0
EXIT_ERROR = 2
EXIT_TIMEOUT = 3
EXIT_PARENT_EXITED = 4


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


def _identity_digest(identity: str) -> str:
    """The fixed-size key the seen-set (and its hand-off) holds for an identity."""

    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


# One hex digest is 64 characters; JSON quoting and a comma bring it to 67.
_SEEN_HANDOFF_BYTES_PER_DIGEST = 80


def _load_seen_handoff(enabled: bool) -> list[str]:
    """Digests the replaced generation had already emitted, read from stdin (NF-2026-02592).

    The read is bounded at ``FOLLOW_SEEN_LIMIT`` digests.  Unreadable input is
    named on stderr and ignored: the worst outcome is a repeated
    ``callback_pending`` line, never a lost one.
    """

    if not enabled:
        return []
    try:
        loaded = json.loads(sys.stdin.read(FOLLOW_SEEN_LIMIT * _SEEN_HANDOFF_BYTES_PER_DIGEST))
        if not isinstance(loaded, list) or not all(isinstance(item, str) for item in loaded):
            raise ValueError("not a list of strings")
    except (OSError, ValueError) as exc:
        sys.stderr.write(f"seen_handoff_unreadable: {type(exc).__name__}: {exc}\n")
        return []
    return loaded[-FOLLOW_SEEN_LIMIT:]


def _parent_gone(args: argparse.Namespace) -> bool:
    """True when this watcher was started by another watcher that no longer runs."""

    parent = getattr(args, "parent_pid", None)
    return parent is not None and not _pid_alive(parent)


def _successor_argv(args: argparse.Namespace, remaining: float) -> list[str]:
    # Every value travels as one ``--opt=value`` word, so a value that starts
    # with "-" is never read as an option by the successor's argparse.
    argv = [
        sys.executable or "python",
        "-m",
        WATCHER_MODULE,
        f"--repo={args.repo}",
        f"--provider={args.provider}",
        f"--origin-thread-id={args.origin_thread_id}",
        f"--timeout={max(0.0, remaining)!r}",
        f"--poll-interval={args.poll_interval!r}",
        f"--parent-pid={os.getpid()}",
        "--follow",
        "--seen-handoff",
    ]
    if args.no_heartbeat:
        argv.append("--no-heartbeat")
    return argv


def _stop_child(child: subprocess.Popen) -> None:
    child.terminate()
    child.wait()


def _run_successor(
    args: argparse.Namespace, runtime: Path, seen: OrderedDict[str, None], remaining: float
) -> int | None:
    """Re-exec this ``--follow`` watcher into the generation at ``runtime``.

    NF-2026-02592: the successor gets the remaining timeout and the digests of
    every batch already announced on its stdin, so no callback is lost or
    announced twice (the watcher only peeks).  It inherits stdout/stderr, and
    this process -- which keeps its own heartbeat cleanup -- returns the
    successor's exit code once it ends.  While it waits it checks that its own
    parent watcher still runs, and the successor does the same for this
    process, so a hard kill anywhere in the chain leaves no orphan.  None when
    the successor could not be started: the caller keeps watching from the
    generation it already runs.
    """

    env = {**os.environ, "PYTHONPATH": str(runtime)}
    payload = json.dumps(list(seen), separators=(",", ":")).encode("utf-8")
    try:
        child = subprocess.Popen(_successor_argv(args, remaining), env=env, stdin=subprocess.PIPE)
    except OSError as exc:
        sys.stderr.write(f"watcher_successor_not_started: {type(exc).__name__}: {exc}\n")
        return None
    with child:
        try:
            try:
                assert child.stdin is not None
                child.stdin.write(payload)
                child.stdin.close()
            except OSError as exc:
                sys.stderr.write(f"watcher_successor_not_started: {type(exc).__name__}: {exc}\n")
                _stop_child(child)
                return None
            wait_seconds = max(0.05, args.poll_interval)
            while True:
                try:
                    return child.wait(timeout=wait_seconds)
                except subprocess.TimeoutExpired:
                    if _parent_gone(args):
                        _stop_child(child)
                        _emit({"status": "parent_exited", "parent_pid": args.parent_pid})
                        return EXIT_PARENT_EXITED
        except BaseException:
            _stop_child(child)
            raise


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
    parser.add_argument(
        "--seen-handoff",
        action="store_true",
        help="internal: read the JSON list of already-emitted batch digests from stdin (the replaced generation)",
    )
    parser.add_argument(
        "--parent-pid",
        type=int,
        default=None,
        help="internal: the pid of the watcher that started this one; exit once it is gone",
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
    # --follow only: identity digests already emitted, oldest first, capped at FOLLOW_SEEN_LIMIT.
    seen: OrderedDict[str, None] = OrderedDict(
        (digest, None) for digest in _load_seen_handoff(args.seen_handoff)
    )
    # --follow only: when the store first reported not-ready (monotonic), and how often in a row.
    not_ready_since: float | None = None
    not_ready_attempt = 0
    db_path: Path | None = None
    # --follow only: digest of the last peeked batch that carried a real batch_id (NF-2026-03339).
    last_real_digest: str | None = None
    refused_runtime: Path | None = None
    try:
        while True:
            if args.follow and _parent_gone(args):
                _emit({"status": "parent_exited", "parent_pid": args.parent_pid})
                return EXIT_PARENT_EXITED
            if args.follow:
                # NF-2026-02592: current.json names another generation: continue there.
                successor = runtime_generation.successor_runtime()
                if successor is not None and successor != refused_runtime:
                    code = _run_successor(args, successor, seen, deadline - time.monotonic())
                    if code is not None:
                        return code
                    refused_runtime = successor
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
            # NF-2026-03339: a real batch that is no longer what the peek returns left the
            # peek (leased or acked); forget it so its next return is announced again. A peek
            # that raised never reaches here, so it forgets nothing. JSON identities stay.
            peeked_digest = None if batch is None else _identity_digest(_batch_identity(batch))
            if args.follow and last_real_digest is not None and peeked_digest != last_real_digest:
                seen.pop(last_real_digest, None)
                last_real_digest = None
            if batch is not None:
                if not args.follow:
                    _emit({"status": "callback_pending", **batch})
                    return EXIT_PENDING
                identity = _identity_digest(_batch_identity(batch))
                if identity not in seen:
                    _emit({"status": "callback_pending", **batch})
                seen[identity] = None
                seen.move_to_end(identity)
                while len(seen) > FOLLOW_SEEN_LIMIT:
                    seen.popitem(last=False)
                if batch.get("batch_id"):
                    last_real_digest = identity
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
