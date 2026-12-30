"""Keep a configured Exchange client visible on the LAN exchange server (NF-2026-02938).

One daemon thread per MCP server process, started from ``server.main()``. Its loop:

* sync once at start (``exchange_client.sync``: a forced hello, then a pull);
* every ``EXCHANGE_SYNC_POLL_SECONDS`` compare client.json's stat fingerprint
  (size, mtime_ns; a missing file is off) and sync when it changed;
* sync when ``EXCHANGE_SYNC_INTERVAL_SECONDS`` have passed since the last one, so a server
  restarted with an empty database relearns the hub;
* on every other poll send the hello alone (``exchange_client.say_hello``, about 20 ms), so
  the counts on the server's page are never older than one poll;
* after a sync that could not reach the server (``exchange_client.TRANSPORT_ERRORS``) sync
  again after ``EXCHANGE_SYNC_RETRY_SECONDS``, so hubs join soon after the server starts.

Only one process per repository syncs (NF-2026-02961): a cross-process lease file
``.aiworkhub/runtime/exchange/sync.lease.json`` names the holder (pid, a per-instance token
and a wall-clock refresh time). The holder renews it every poll cycle; any other instance
skips the cycle and stays due, so it syncs at once if it takes the lease over. A lease whose
pid is dead or that was not refreshed for ``LEASE_STALE_CYCLES`` poll cycles is stale and is
taken over. The holder releases it when its loop ends.

Exchange off -- no client.json, or an empty url -- opens no socket and writes no
``sync_status.json`` or lease. Each sync is the client's one 5 s-bounded attempt. An
exception is swallowed into the status file. The thread waits on
an Event, so ``stop`` ends it at once, and it never touches the MCP request loop.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import exchange_auto_report, exchange_client, manager_route_probe
from .platform_io import atomic_replace

__all__ = [
    "EXCHANGE_SYNC_POLL_SECONDS",
    "EXCHANGE_SYNC_INTERVAL_SECONDS",
    "EXCHANGE_SYNC_RETRY_SECONDS",
    "LEASE_NAME",
    "LEASE_STALE_CYCLES",
    "STOP_JOIN_SECONDS",
    "ExchangeSync",
    "start",
]

EXCHANGE_SYNC_POLL_SECONDS = 30.0
EXCHANGE_SYNC_INTERVAL_SECONDS = 600.0
EXCHANGE_SYNC_RETRY_SECONDS = 60.0
# stop() waits this long for the thread; a sync mid-flight is bounded by the client's 5 s.
STOP_JOIN_SECONDS = 1.0
SYNC_FAILED = "exchange_sync_failed"
LEASE_NAME = "sync.lease.json"
# A holder renews each poll cycle; a lease unrefreshed for this many cycles is stale.
LEASE_STALE_CYCLES = 3

Fingerprint = tuple[int, int]


def _fingerprint(repo: Path) -> Fingerprint | None:
    """client.json's (size, mtime_ns), or None when it is missing or unreadable (off)."""

    try:
        info = os.lstat(exchange_client.config_path(repo))
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns)


class _Lease:
    """The per-repository sync lease, held by at most one ``ExchangeSync`` at a time."""

    def __init__(self, repo: Path) -> None:
        self._path = exchange_client.config_path(repo).with_name(LEASE_NAME)
        self._token = uuid.uuid4().hex
        self._held = False

    def _record(self) -> dict[str, Any]:
        return {"pid": os.getpid(), "token": self._token, "refreshed_at": time.time()}

    def _read(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _stale(self, record: dict[str, Any] | None) -> bool:
        """Dead holder pid, or no refresh for LEASE_STALE_CYCLES poll cycles. An unreadable
        or time-less record is judged by the file's own mtime; a missing file is not stale
        (the next cycle simply creates it)."""

        limit = LEASE_STALE_CYCLES * EXCHANGE_SYNC_POLL_SECONDS
        if record is not None and not manager_route_probe.pid_alive(record.get("pid")):
            return True
        refreshed = record.get("refreshed_at") if record is not None else None
        if isinstance(refreshed, bool) or not isinstance(refreshed, (int, float)):
            try:
                refreshed = self._path.stat().st_mtime
            except OSError:
                return False
        return time.time() - float(refreshed) > limit

    def _create(self) -> bool:
        """Create the lease exclusively; False when another instance created it first."""

        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return False
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(self._record()))
        except OSError:
            self._unlink(self._path)
            return False
        return True

    def _renew(self) -> None:
        temporary = self._path.with_name(f"{LEASE_NAME}.{self._token}.tmp")
        try:
            temporary.write_text(json.dumps(self._record()), encoding="utf-8")
            atomic_replace(temporary, self._path)
        except OSError:
            self._unlink(temporary)  # still the holder; the next cycle renews again

    @staticmethod
    def _unlink(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def acquire(self) -> bool:
        """True when this instance holds the lease after the call (acquired or renewed)."""

        record = self._read()
        if self._held:
            if record is not None and record.get("token") == self._token:
                self._renew()
                return True
            self._held = False  # taken over while we were away
        if self._create():
            self._held = True
            return True
        record = self._read()
        if not self._stale(record):
            return False
        # Take over: move the stale lease aside (one racer wins the rename), then create.
        if self._read() != record:
            return False
        aside = self._path.with_name(f"{LEASE_NAME}.{self._token}.stale")
        try:
            atomic_replace(self._path, aside)
        except OSError:
            return False
        self._unlink(aside)
        self._held = self._create()
        return self._held

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        record = self._read()
        if record is not None and record.get("token") == self._token:
            self._unlink(self._path)


class ExchangeSync:
    """The sync loop for one repository, on one daemon thread."""

    def __init__(self, repo: str | os.PathLike[str]) -> None:
        self._repo = Path(repo)
        self._stop = threading.Event()
        self._lease = _Lease(self._repo)
        self._last_fingerprint: Fingerprint | None = None
        self._last_sync: float | None = None
        self._unreachable = False
        self._answered = False  # the server took the last sync or hello
        tag = abs(hash(str(self._repo))) & 0xFFFF
        self._thread = threading.Thread(
            target=self._run, name=f"aiworkhub-exchange-sync-{tag:x}", daemon=True
        )

    def start(self) -> ExchangeSync:
        self._thread.start()
        return self

    def stop(self, timeout: float | None = None) -> bool:
        """Ask the loop to end and wait at most ``timeout`` (STOP_JOIN_SECONDS); True once
        the thread has ended."""

        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(STOP_JOIN_SECONDS if timeout is None else timeout)
        return not self._thread.is_alive()

    def _say_counts(self) -> bool:
        """The hello alone, between two syncs, so the server's page shows this hub's counts
        as they are now; True when the server could not be reached. Any refusal ends the
        light hellos until the next sync answers."""

        try:
            reply = exchange_client.say_hello(self._repo)
        except Exception:  # noqa: BLE001 - nothing may end the thread; the next sync names it
            reply = {}
        self._answered = reply.get("ok") is True
        return reply.get("error") in exchange_client.TRANSPORT_ERRORS

    def _sync_once(self) -> bool:
        """Sync now; True when the server could not be reached, so the next try is soon."""

        self._answered = False
        try:
            reply = exchange_client.sync(self._repo)
        except Exception:  # noqa: BLE001 - nothing may end the thread; the status names it
            status = exchange_client._sync_status({"ok": False, "error": SYNC_FAILED})
            exchange_client._write_sync_status(self._repo, status)
            return False
        if not isinstance(reply, dict):
            return False
        if reply.get("ok") is True:
            self._answered = True
            try:
                exchange_auto_report.run(self._repo)  # the daily self-report of tool failures
            except Exception:  # noqa: BLE001 - a report fault changes neither the thread nor the status
                pass
        return reply.get("error") in exchange_client.TRANSPORT_ERRORS

    def _cycle(self) -> None:
        """One poll cycle: renew or take the lease, and sync when due and holding it."""

        fingerprint = _fingerprint(self._repo)
        now = time.monotonic()
        if fingerprint is None:
            self._lease.release()  # exchange off: no lease file, no socket, no status
            held = False
        else:
            held = self._lease.acquire()
        interval = EXCHANGE_SYNC_RETRY_SECONDS if self._unreachable else EXCHANGE_SYNC_INTERVAL_SECONDS
        due = (
            self._last_sync is None
            or fingerprint != self._last_fingerprint
            or now - self._last_sync >= interval
        )
        if fingerprint is not None and not held:
            return  # another process syncs: stay due so a takeover syncs at once
        if not due:
            if held and self._answered:
                self._unreachable = self._say_counts()
            return
        # The fingerprint is taken before the sync: a hub_id the sync writes into
        # client.json shows up as one more change and one more (harmless) sync.
        self._last_fingerprint, self._last_sync = fingerprint, now
        self._unreachable = fingerprint is not None and self._sync_once()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                self._cycle()
                if self._stop.wait(EXCHANGE_SYNC_POLL_SECONDS):
                    return
        finally:
            self._lease.release()


def start(repo: str | os.PathLike[str]) -> ExchangeSync:
    """Start the daemon sync thread for ``repo``; ``.stop()`` ends it, bounded."""

    return ExchangeSync(repo).start()
