"""NF-2026-02938: a configured Exchange client says hello on its own and recovers.

``exchange_client.sync`` and the ``exchange_sync`` daemon thread run against the REAL
exchange server served in-process on 127.0.0.1 (as tests/test_exchange_client_nf02841.py
does), with a short poll and interval patched in.
"""

from __future__ import annotations

import itertools
import json
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import exchange_client, exchange_sync

PRIVATE_NAME = "Zebracorp"
POLL_SECONDS = 0.05
WAIT_SECONDS = 30.0


@pytest.fixture(scope="module")
def exchange() -> Any:
    from test_exchange_server import _load_module

    return _load_module()


@dataclass
class Live:
    url: str
    token: str
    store: Any

    def hubs(self) -> dict[str, dict[str, Any]]:
        return {hub["hub_id"]: hub for hub in self.store.list_hubs()["hubs"]}

    def forget_hubs(self) -> None:
        """What a restart with an empty database leaves the server knowing."""

        with self.store._write() as conn:
            conn.execute("DELETE FROM hubs")


@pytest.fixture
def live(tmp_path: Path, exchange: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    monkeypatch.setattr(exchange_client, "TIMEOUT_SECONDS", 60.0)
    token = "nf02938-" + secrets.token_hex(16)
    server = exchange.build_server("127.0.0.1", 0, tmp_path / "exchange-data", token)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield Live(f"http://{host}:{port}", token, server.store)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


@pytest.fixture
def fast_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exchange_sync, "EXCHANGE_SYNC_POLL_SECONDS", POLL_SECONDS)
    monkeypatch.setattr(exchange_sync, "EXCHANGE_SYNC_INTERVAL_SECONDS", 3600.0)


@pytest.fixture
def status_writable(tmp_path: Path) -> None:
    """Skip where the owner-only write of sync_status.json is refused (the AppContainer
    lane denies icacls WRITE_DAC on a new file); production drops the status there."""

    probe = tmp_path / "status-probe"
    probe.mkdir()
    exchange_client._write_sync_status(probe, {"ok": True})
    if not (probe.joinpath(*exchange_client.EXCHANGE_PARTS) / "sync_status.json").is_file():
        pytest.skip("NF-2026-02938: this lane cannot write an owner-only sync_status.json")


@pytest.fixture
def stamps(exchange: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A server clock that advances on every request, so last_seen is comparable."""

    counter = itertools.count(1)

    def now() -> str:
        n = next(counter)
        return f"2026-01-01T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z"

    monkeypatch.setattr(exchange, "_utc_now", now)


def _configure(root: Path, url: str, token: str, **extra: Any) -> Path:
    path = exchange_client.config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"url": url, "label": "", "token": token, "hub_id": secrets.token_hex(8), **extra}),
        encoding="utf-8",
    )
    return path


def _status_path(root: Path) -> Path:
    return exchange_client.config_path(root).with_name("sync_status.json")


def _wait(condition: Callable[[], Any], what: str) -> Any:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _hub_id(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["hub_id"]


def _report() -> dict[str, Any]:
    return {"title": "validation hangs", "tool": "tool-x", "kind": "timeout", "severity": "high"}


@pytest.fixture
def no_transport(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Fail every transport call and every socket; the list records the attempts."""

    calls: list[Any] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        calls.append(args[:1])
        raise AssertionError("the exchange client used the network")

    monkeypatch.setattr(exchange_client, "_request", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return calls


# ----------------------------------------------------------------------------- sync()


def test_sync_says_hello_even_after_a_hello_in_this_process(
    live: Live, repo: Path, stamps: None, status_writable: None
) -> None:
    path = _configure(repo, live.url, live.token)
    hub_id = _hub_id(path)
    assert exchange_client.push_report(repo, _report())["ok"] is True  # the first hello
    before = live.hubs()[hub_id]["last_seen"]

    reply = exchange_client.sync(repo)

    # A member lists only its own reported problems that are fixed: this one is still new.
    assert reply["ok"] is True and reply["pulled"] == 0
    assert live.hubs()[hub_id]["last_seen"] > before, "the forced hello moved last_seen"
    again = live.hubs()[hub_id]["last_seen"]
    assert exchange_client.sync(repo)["ok"] is True
    assert live.hubs()[hub_id]["last_seen"] > again, "every sync says hello"


def test_sync_records_its_outcome_without_the_token(
    live: Live, repo: Path, status_writable: None
) -> None:
    path = _configure(repo, live.url, live.token)
    assert exchange_client.sync(repo)["ok"] is True
    raw = _status_path(repo).read_text(encoding="utf-8")
    status = json.loads(raw)
    assert set(status) == {"ok", "at", "error", "pulled", "new"}
    assert status["ok"] is True and status["error"] is None
    assert status["at"].endswith("Z") and status["pulled"] == 0 and status["new"] == 0
    assert live.token not in raw and live.token in path.read_text(encoding="utf-8")

    # An unreachable server is recorded by its error name alone.
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        dead_port = closed.getsockname()[1]
    _configure(repo, f"http://127.0.0.1:{dead_port}", live.token)
    reply = exchange_client.sync(repo)
    assert reply["ok"] is False and reply["error"] == "exchange_unreachable"
    failed = json.loads(_status_path(repo).read_text(encoding="utf-8"))
    assert failed["ok"] is False and failed["error"] == "exchange_unreachable"
    assert live.token not in _status_path(repo).read_text(encoding="utf-8")


def test_sync_pulls_new_problems_into_the_inbox(
    live: Live, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange_client, "_developer_hub", lambda root: True)
    sender = tmp_path / "sender"
    sender.mkdir()
    _configure(sender, live.url, live.token)
    assert exchange_client.push_report(sender, _report())["ok"] is True
    _configure(repo, live.url, live.token)
    reply = exchange_client.sync(repo)
    assert reply["ok"] is True and reply["pulled"] == 1 and reply["new"] == 1
    assert len(list(exchange_client.inbox_dir(repo).iterdir())) == 1


def test_a_private_name_in_the_label_sends_nothing_and_is_recorded(
    live: Live, repo: Path, status_writable: None
) -> None:
    from aiworkhub import private_names

    list_path = private_names.list_path(repo)
    list_path.parent.mkdir(parents=True, exist_ok=True)
    list_path.write_text(json.dumps({"names": [{"name": PRIVATE_NAME}]}), encoding="utf-8")
    path = _configure(repo, live.url, live.token, label=f"{PRIVATE_NAME} hub")

    reply = exchange_client.sync(repo)

    assert reply["ok"] is False and reply["error"] == "private_name_refused"
    assert live.hubs() == {}, "nothing was sent"
    raw = _status_path(repo).read_text(encoding="utf-8")
    assert json.loads(raw)["error"] == "private_name_refused"
    assert live.token not in raw and PRIVATE_NAME.lower() not in raw.lower()
    assert _hub_id(path)


def test_sync_is_off_without_a_config_or_with_an_empty_url(
    repo: Path, no_transport: list[Any]
) -> None:
    assert exchange_client.sync(repo) == {"ok": False, "error": "exchange_disabled"}
    assert not (repo / ".aiworkhub").exists(), "off writes nothing"
    _configure(repo, "", "t" * 32)
    assert exchange_client.sync(repo) == {"ok": False, "error": "exchange_disabled"}
    assert not _status_path(repo).exists()
    assert no_transport == []


def test_pull_says_hello_once_per_process(live: Live, repo: Path, stamps: None) -> None:
    path = _configure(repo, live.url, live.token)
    hub_id = _hub_id(path)
    assert exchange_client.pull_problems(repo)["ok"] is True
    first = live.hubs()[hub_id]["last_seen"]
    assert exchange_client.pull_problems(repo)["ok"] is True
    assert live.hubs()[hub_id]["last_seen"] == first, "the second pull said no second hello"


# ------------------------------------------------------------------------------ thread


def test_the_thread_says_hello_at_start_and_when_client_json_changes(
    live: Live, repo: Path, fast_loop: None
) -> None:
    runner = exchange_sync.start(repo)
    try:
        time.sleep(POLL_SECONDS * 4)
        assert live.hubs() == {}, "no client.json is off"
        path = _configure(repo, live.url, live.token, label="first")
        hub_id = _hub_id(path)
        _wait(lambda: live.hubs().get(hub_id, {}).get("label") == "first", "the first hello")
        _configure(repo, live.url, live.token, hub_id=hub_id, label="second")
        _wait(lambda: live.hubs().get(hub_id, {}).get("label") == "second", "a hello after the change")
    finally:
        assert runner.stop(timeout=WAIT_SECONDS) is True  # a sync may be mid-flight


def test_the_thread_says_hello_at_start_when_already_configured(
    live: Live, repo: Path, fast_loop: None
) -> None:
    hub_id = _hub_id(_configure(repo, live.url, live.token))
    runner = exchange_sync.start(repo)
    try:
        _wait(lambda: hub_id in live.hubs(), "the hello at start")
    finally:
        assert runner.stop(timeout=WAIT_SECONDS) is True  # a sync may be mid-flight


def test_a_restarted_server_relearns_the_hub_on_the_next_interval(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(exchange_sync, "EXCHANGE_SYNC_POLL_SECONDS", POLL_SECONDS)
    monkeypatch.setattr(exchange_sync, "EXCHANGE_SYNC_INTERVAL_SECONDS", 0.2)
    hub_id = _hub_id(_configure(repo, live.url, live.token))
    runner = exchange_sync.start(repo)
    try:
        _wait(lambda: hub_id in live.hubs(), "the first hello")
        live.forget_hubs()
        assert hub_id not in live.hubs()
        _wait(lambda: hub_id in live.hubs(), "the hub to be relearned")
    finally:
        assert runner.stop(timeout=WAIT_SECONDS) is True  # a sync may be mid-flight


def test_the_thread_is_off_without_a_config_or_with_an_empty_url(
    repo: Path, fast_loop: None, no_transport: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    polls: list[int] = []
    real = exchange_sync._fingerprint

    def counting(root: Path) -> Any:
        polls.append(1)
        return real(root)

    monkeypatch.setattr(exchange_sync, "_fingerprint", counting)
    runner = exchange_sync.start(repo)
    try:
        _wait(lambda: len(polls) >= 4, "several polls with no client.json")
        assert not (repo / ".aiworkhub").exists()
        _configure(repo, "", "t" * 32)
        seen = len(polls)
        _wait(lambda: len(polls) >= seen + 4, "several polls with an empty url")
    finally:
        assert runner.stop() is True
    assert not _status_path(repo).exists(), "off writes no sync_status.json"
    assert no_transport == [], "off opens no socket"


def test_an_exception_in_a_sync_is_swallowed_into_the_status_file(
    repo: Path, fast_loop: None, monkeypatch: pytest.MonkeyPatch, status_writable: None
) -> None:
    def explode(root: Any) -> Any:
        raise RuntimeError("boom with /some/private/path")

    monkeypatch.setattr(exchange_client, "sync", explode)
    _configure(repo, "http://exchange-host:9", "t" * 32)
    runner = exchange_sync.start(repo)
    try:
        status = _wait(
            lambda: _status_path(repo).is_file() and json.loads(_status_path(repo).read_text("utf-8")),
            "the failure to be recorded",
        )
    finally:
        assert runner.stop() is True
    assert status["ok"] is False and status["error"] == "exchange_sync_failed"
    assert "boom" not in json.dumps(status) and "/some" not in json.dumps(status)


def test_the_thread_is_a_daemon_and_stopping_it_is_bounded(
    repo: Path, fast_loop: None, no_transport: list[Any]
) -> None:
    runner = exchange_sync.start(repo)
    assert runner._thread.daemon is True
    began = time.monotonic()
    assert runner.stop() is True
    assert time.monotonic() - began < exchange_sync.STOP_JOIN_SECONDS + 1.0


@pytest.mark.parametrize(
    ("reply", "next_after"),
    [
        ({"ok": False, "error": "exchange_unreachable"}, exchange_sync.EXCHANGE_SYNC_RETRY_SECONDS),
        ({"ok": False, "error": "exchange_timeout"}, exchange_sync.EXCHANGE_SYNC_RETRY_SECONDS),
        ({"ok": False, "error": "exchange_http_401"}, exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS),
        ({"ok": True}, exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS),
    ],
)
def test_only_an_unreachable_server_is_tried_again_soon(
    repo: Path, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any], next_after: float
) -> None:
    clock = [1000.0]
    calls: list[float] = []

    def fake(root: Any) -> dict[str, Any]:
        calls.append(clock[0])
        return reply if len(calls) == 1 else {"ok": True}

    monkeypatch.setattr(exchange_client, "sync", fake)
    monkeypatch.setattr(exchange_client, "say_hello", lambda root: {"ok": True})
    monkeypatch.setattr(exchange_sync.exchange_auto_report, "run", lambda root: None)
    monkeypatch.setattr(exchange_sync.time, "monotonic", lambda: clock[0])
    _configure(repo, "http://exchange-host:9", "t" * 32)
    runner = exchange_sync.ExchangeSync(repo)

    for at in (0.0, next_after - 1, next_after, next_after + exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS - 1):
        clock[0] = 1000.0 + at
        runner._cycle()

    assert calls == [1000.0, 1000.0 + next_after], "one more try, then the usual interval again"


def test_the_counts_reach_the_server_between_two_syncs(
    live: Live, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = [1]
    monkeypatch.setattr(exchange_client, "_hello_status", lambda root: {"cards_pending": pending[0]})
    monkeypatch.setattr(exchange_sync.exchange_auto_report, "run", lambda root: None)
    hub_id = _hub_id(_configure(repo, live.url, live.token))
    runner = exchange_sync.ExchangeSync(repo)
    runner._cycle()
    assert live.hubs()[hub_id]["status"] == {"cards_pending": 1}

    def no_sync(root: Any) -> Any:
        raise AssertionError("a sync ran before its interval")

    monkeypatch.setattr(exchange_client, "sync", no_sync)
    pending[0] = 7
    runner._cycle()
    assert live.hubs()[hub_id]["status"] == {"cards_pending": 7}, "ten minutes was the old wait"


@pytest.mark.parametrize(
    ("reply", "hellos", "next_after"),
    [
        ({"ok": True}, 3, exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS),
        ({"ok": False, "error": "exchange_unreachable"}, 1, exchange_sync.EXCHANGE_SYNC_RETRY_SECONDS),
        ({"ok": False, "error": "exchange_http_401"}, 1, exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS),
    ],
)
def test_a_refused_hello_waits_for_the_next_sync(
    repo: Path, monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any], hellos: int, next_after: float
) -> None:
    clock = [1000.0]
    syncs: list[float] = []
    said: list[float] = []

    def sync(root: Any) -> dict[str, Any]:
        syncs.append(clock[0])
        return {"ok": True}

    def hello(root: Any) -> dict[str, Any]:
        said.append(clock[0])
        return reply

    monkeypatch.setattr(exchange_client, "sync", sync)
    monkeypatch.setattr(exchange_client, "say_hello", hello)
    monkeypatch.setattr(exchange_sync.exchange_auto_report, "run", lambda root: None)
    monkeypatch.setattr(exchange_sync.time, "monotonic", lambda: clock[0])
    _configure(repo, "http://exchange-host:9", "t" * 32)
    runner = exchange_sync.ExchangeSync(repo)
    for at in (0.0, 1.0, 2.0, 3.0, next_after):
        clock[0] = 1000.0 + at
        runner._cycle()

    assert len(said) == hellos and syncs == [1000.0, 1000.0 + next_after]


def test_the_production_cadence_and_the_server_starts_the_thread() -> None:
    from aiworkhub import server

    assert exchange_sync.EXCHANGE_SYNC_POLL_SECONDS == 30.0
    assert exchange_sync.EXCHANGE_SYNC_RETRY_SECONDS == 60.0
    assert exchange_sync.EXCHANGE_SYNC_INTERVAL_SECONDS == 600.0
    source = Path(server.__file__).read_text(encoding="utf-8")
    main = source[source.index("\ndef main() -> None:") :]
    main = main[: main.index("\n# --- NeedFix MCP manager tools")]
    assert "_start_exchange_sync_safely" in main
    assert "runner.stop()" in main
    assert "exchange_sync" not in main.split("mcp.run()")[0].replace("_start_exchange_sync_safely", "").replace(
        "exchange_sync_runners", ""
    ).replace("aiworkhub-exchange-sync-start", ""), "nothing exchange-related runs inline before mcp.run()"


# ------------------------------------------------------------------------------- lease (NF-2026-02961)


@pytest.fixture
def pulls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Count exchange_client.sync calls (the hello+pull) without any transport; every
    cycle is due, so only the lease decides who syncs."""

    calls: list[Path] = []

    def fake(root: Any) -> dict[str, Any]:
        calls.append(Path(root))
        return {"ok": True}

    monkeypatch.setattr(exchange_client, "sync", fake)
    monkeypatch.setattr(exchange_sync, "EXCHANGE_SYNC_INTERVAL_SECONDS", 0.0)
    return calls


def _lease_path(root: Path) -> Path:
    return exchange_client.config_path(root).with_name(exchange_sync.LEASE_NAME)


def _write_lease(root: Path, pid: int, refreshed_at: float, token: str = "someone-else") -> None:
    _lease_path(root).write_text(
        json.dumps({"pid": pid, "token": token, "refreshed_at": refreshed_at}), encoding="utf-8"
    )


def _lease_token(root: Path) -> str:
    return json.loads(_lease_path(root).read_text(encoding="utf-8"))["token"]


def test_two_instances_on_one_repo_run_exactly_one_pull_per_cycle(
    repo: Path, pulls: list[Path]
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32)
    first, second = exchange_sync.ExchangeSync(repo), exchange_sync.ExchangeSync(repo)

    first._cycle()
    second._cycle()
    assert pulls == [repo], "only the lease holder ran hello+pull"
    first._cycle()
    second._cycle()
    assert pulls == [repo, repo], "one pull per cycle, still by the holder"
    assert _lease_token(repo) == first._lease._token


def test_a_skipped_instance_syncs_at_once_when_the_holder_releases(
    repo: Path, pulls: list[Path]
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32)
    first, second = exchange_sync.ExchangeSync(repo), exchange_sync.ExchangeSync(repo)
    first._cycle()
    second._cycle()
    assert len(pulls) == 1

    first._lease.release()
    assert not _lease_path(repo).exists()
    second._cycle()

    assert len(pulls) == 2
    assert _lease_token(repo) == second._lease._token


def test_a_lease_of_a_dead_holder_is_taken_over(
    repo: Path, pulls: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    dead_pid = 2_000_000_000
    _configure(repo, "http://exchange-host:9", "t" * 32)
    _write_lease(repo, dead_pid, time.time())  # fresh, but its holder is gone
    monkeypatch.setattr(
        exchange_sync.manager_route_probe, "pid_alive", lambda pid: pid != dead_pid
    )
    runner = exchange_sync.ExchangeSync(repo)

    runner._cycle()

    assert len(pulls) == 1
    assert _lease_token(repo) == runner._lease._token


def test_a_lease_not_refreshed_for_three_cycles_is_taken_over(
    repo: Path, pulls: list[Path]
) -> None:
    import os

    _configure(repo, "http://exchange-host:9", "t" * 32)
    limit = exchange_sync.LEASE_STALE_CYCLES * exchange_sync.EXCHANGE_SYNC_POLL_SECONDS
    assert exchange_sync.LEASE_STALE_CYCLES == 3
    live_pid = os.getpid()

    _write_lease(repo, live_pid, time.time() - limit / 2)  # a live, recent holder
    waiting = exchange_sync.ExchangeSync(repo)
    waiting._cycle()
    assert pulls == [] and _lease_token(repo) == "someone-else"

    _write_lease(repo, live_pid, time.time() - limit - 5)  # live pid, but not refreshed
    waiting._cycle()
    assert len(pulls) == 1
    assert _lease_token(repo) == waiting._lease._token


def test_an_unreadable_lease_is_judged_by_its_age_not_taken_at_once(
    repo: Path, pulls: list[Path]
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32)
    _lease_path(repo).write_text("{not json", encoding="utf-8")  # a fresh, half-written lease
    runner = exchange_sync.ExchangeSync(repo)

    runner._cycle()

    assert pulls == [], "a fresh unreadable lease is somebody else's"


def test_the_holder_renews_its_lease_every_cycle(repo: Path, pulls: list[Path]) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32)
    runner = exchange_sync.ExchangeSync(repo)
    runner._cycle()
    first = json.loads(_lease_path(repo).read_text(encoding="utf-8"))["refreshed_at"]
    time.sleep(0.02)

    runner._cycle()

    again = json.loads(_lease_path(repo).read_text(encoding="utf-8"))
    assert again["refreshed_at"] > first and again["token"] == runner._lease._token
    assert len(pulls) == 2


def test_the_thread_releases_its_lease_when_it_stops(
    repo: Path, pulls: list[Path], fast_loop: None
) -> None:
    _configure(repo, "http://exchange-host:9", "t" * 32)
    runner = exchange_sync.start(repo)
    try:
        _wait(lambda: _lease_path(repo).is_file(), "the lease to be taken")
    finally:
        assert runner.stop(timeout=WAIT_SECONDS) is True
    assert not _lease_path(repo).exists()


def test_exchange_off_takes_no_lease(repo: Path, pulls: list[Path]) -> None:
    runner = exchange_sync.ExchangeSync(repo)
    runner._cycle()
    assert pulls == []
    assert not (repo / ".aiworkhub").exists(), "no client.json: no lease file, nothing written"
