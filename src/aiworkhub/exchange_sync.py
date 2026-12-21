"""Keep a configured Exchange client visible on the LAN exchange server (NF-2026-02938).

One daemon thread per MCP server process, started from ``server.main()``. Its loop:

* sync once at start (``exchange_client.sync``: a forced hello, then a pull);
* every ``EXCHANGE_SYNC_POLL_SECONDS`` compare client.json's stat fingerprint
  (size, mtime_ns; a missing file is off) and sync when it changed;
* sync when ``EXCHANGE_SYNC_INTERVAL_SECONDS`` have passed since the last one, so a server
  restarted with an empty database relearns the hub.

Exchange off -- no client.json, or an empty url -- opens no socket and writes no
``sync_status.json``. Each sync is the client's one 5 s-bounded attempt, with no retry loop
of its own. An exception is swallowed into the status file. The thread waits on an Event, so
``stop`` ends it at once, and it never touches the MCP request loop.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from . import exchange_client

__all__ = [
    "EXCHANGE_SYNC_POLL_SECONDS",
    "EXCHANGE_SYNC_INTERVAL_SECONDS",
    "STOP_JOIN_SECONDS",
    "ExchangeSync",
    "start",
]

EXCHANGE_SYNC_POLL_SECONDS = 30.0
EXCHANGE_SYNC_INTERVAL_SECONDS = 600.0
# stop() waits this long for the thread; a sync mid-flight is bounded by the client's 5 s.
STOP_JOIN_SECONDS = 1.0
SYNC_FAILED = "exchange_sync_failed"

Fingerprint = tuple[int, int]


def _fingerprint(repo: Path) -> Fingerprint | None:
    """client.json's (size, mtime_ns), or None when it is missing or unreadable (off)."""

    try:
        info = os.lstat(exchange_client.config_path(repo))
    except OSError:
        return None
    return (info.st_size, info.st_mtime_ns)


class ExchangeSync:
    """The sync loop for one repository, on one daemon thread."""

    def __init__(self, repo: str | os.PathLike[str]) -> None:
        self._repo = Path(repo)
        self._stop = threading.Event()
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

    def _sync_once(self) -> None:
        try:
            exchange_client.sync(self._repo)
        except Exception:  # noqa: BLE001 - nothing may end the thread; the status names it
            status = exchange_client._sync_status({"ok": False, "error": SYNC_FAILED})
            exchange_client._write_sync_status(self._repo, status)

    def _run(self) -> None:
        last_fingerprint: Fingerprint | None = None
        last_sync: float | None = None
        while not self._stop.is_set():
            fingerprint = _fingerprint(self._repo)
            now = time.monotonic()
            if (
                last_sync is None
                or fingerprint != last_fingerprint
                or now - last_sync >= EXCHANGE_SYNC_INTERVAL_SECONDS
            ):
                # The fingerprint is taken before the sync: a hub_id the sync writes into
                # client.json shows up as one more change and one more (harmless) sync.
                last_fingerprint, last_sync = fingerprint, now
                if fingerprint is not None:
                    self._sync_once()
            if self._stop.wait(EXCHANGE_SYNC_POLL_SECONDS):
                return


def start(repo: str | os.PathLike[str]) -> ExchangeSync:
    """Start the daemon sync thread for ``repo``; ``.stop()`` ends it, bounded."""

    return ExchangeSync(repo).start()
