"""discover() survives one transient socket-creation or select failure (NF-2026-02685).

A single OSError from ``_probe_socket`` or the readiness wait used to end discovery
immediately with count 0; it must be retried until the discover deadline.  A probe
socket whose fd is >= FD_SETSIZE must also work (``select.select`` raises ValueError).
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import hub_mail_net, hub_mail_pairing  # noqa: E402

LOOPBACK = "127.0.0.1"


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "default_home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "default_home"))
    monkeypatch.setattr(hub_mail_net, "_REDISCOVER_ATTEMPTS", {})
    home_a = tmp_path / "a"
    home_b = tmp_path / "b"
    home_a.mkdir()
    home_b.mkdir()
    hub_mail_net.set_machine_label("Alpha", home_a)
    hub_mail_net.set_machine_label("Beta", home_b)
    listener = hub_mail_net.Listener(
        bind_host=LOOPBACK, port=0, home=home_b, retry_interval=3600, discovery_port=0
    )
    listener.start()
    try:
        yield home_a, home_b, listener
    finally:
        listener.close()


def _discover(home_a, listener):
    return hub_mail_pairing.discover(
        5.0, targets=[(LOOPBACK, listener.record["discovery_port"])], home=home_a
    )


def test_first_probe_socket_failure_is_retried_until_the_deadline(peer, monkeypatch):
    home_a, home_b, listener = peer
    real = hub_mail_pairing._probe_socket
    calls: list[int] = []

    def flaky(family: int):
        calls.append(family)
        if len(calls) == 1:
            raise OSError("transient socket creation failure")
        return real(family)

    monkeypatch.setattr(hub_mail_pairing, "_probe_socket", flaky)
    found = _discover(home_a, listener)
    assert found["ok"] is True and found["count"] == 1
    assert found["found"][0]["machine_id"] == hub_mail_net.machine_id(home_b)
    assert len(calls) >= 2 and found["probe_errors"] >= 1


def test_first_select_failure_is_retried_until_the_deadline(peer, monkeypatch):
    home_a, home_b, listener = peer
    real = hub_mail_pairing._wait_readable
    calls: list[int] = []

    def flaky(sockets, timeout):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("transient select failure")
        return real(sockets, timeout)

    monkeypatch.setattr(hub_mail_pairing, "_wait_readable", flaky)
    found = _discover(home_a, listener)
    assert found["ok"] is True and found["count"] == 1
    assert found["found"][0]["machine_id"] == hub_mail_net.machine_id(home_b)
    assert len(calls) >= 2 and found["probe_errors"] >= 1


@pytest.mark.skipif(sys.platform == "win32", reason="FD_SETSIZE fd numbering is POSIX-only")
def test_discover_finds_peer_when_probe_fd_is_above_fd_setsize(peer, monkeypatch):
    import resource

    home_a, home_b, listener = peer
    high_fd = 1500
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    raised = False
    if soft != resource.RLIM_INFINITY and soft < 2048:
        wanted = 4096 if hard == resource.RLIM_INFINITY else min(hard, 4096)
        if wanted < 2048:
            pytest.skip("RLIMIT_NOFILE cannot be raised above 2048")
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        except (ValueError, OSError):
            pytest.skip("RLIMIT_NOFILE cannot be raised above 2048")
        raised = True
    try:
        try:
            os.fstat(high_fd)
        except OSError:
            pass
        else:
            pytest.skip(f"fd {high_fd} is already in use")
        real = hub_mail_pairing._probe_socket
        opened: list[int] = []

        def high_fd_probe(family: int):
            probe = real(family)
            try:
                os.dup2(probe.fileno(), high_fd)
            except OSError:
                probe.close()
                raise
            probe.close()
            high = socket.socket(fileno=high_fd)
            opened.append(high.fileno())
            return high

        monkeypatch.setattr(hub_mail_pairing, "_probe_socket", high_fd_probe)
        found = _discover(home_a, listener)
        assert opened and opened[0] >= 1024
        assert found["ok"] is True and found["count"] == 1
        assert found["found"][0]["machine_id"] == hub_mail_net.machine_id(home_b)
    finally:
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
