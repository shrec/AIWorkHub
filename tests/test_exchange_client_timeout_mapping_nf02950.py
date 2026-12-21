"""NF-2026-02950: URLError(TimeoutError) answers exchange_timeout, not exchange_unreachable.

urllib wraps a socket timeout raised during connect or the status-line read as
URLError(reason=TimeoutError). When that beats the watchdog it must still be reported as
a timeout; every other URLError stays exchange_unreachable. The opener is monkeypatched
to raise, so no socket is opened and nothing sleeps.
"""

from __future__ import annotations

import urllib.error
from typing import Any

import pytest

from aiworkhub import exchange_client


class _RaisingOpener:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def open(self, request: Any, timeout: float | None = None) -> Any:
        raise self.error


def _send_with(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> dict[str, Any]:
    monkeypatch.setattr(exchange_client, "_OPENER", _RaisingOpener(error))
    deadline = exchange_client._Deadline(exchange_client.TIMEOUT_SECONDS)
    request = exchange_client._DeadlineRequest(
        "http://127.0.0.1:1/api/x", deadline, data=None, method="GET"
    )
    return exchange_client._send(request, "t" * 32, deadline, 1.0)


def test_urlerror_wrapping_timeout_error_answers_exchange_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = _send_with(monkeypatch, urllib.error.URLError(TimeoutError("timed out")))
    assert reply == {
        "ok": False,
        "error": "exchange_timeout",
        "detail": f"limit_{exchange_client.TIMEOUT_SECONDS:g}_seconds",
    }


def test_urlerror_wrapping_connection_refused_still_answers_exchange_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = _send_with(monkeypatch, urllib.error.URLError(ConnectionRefusedError()))
    assert reply == {
        "ok": False,
        "error": "exchange_unreachable",
        "detail": "ConnectionRefusedError",
    }


def test_urlerror_with_a_string_reason_still_answers_exchange_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = _send_with(monkeypatch, urllib.error.URLError("no route"))
    assert reply["error"] == "exchange_unreachable"
