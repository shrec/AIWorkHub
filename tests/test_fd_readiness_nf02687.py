"""NF-2026-02687 regression: fd readiness must work for fds >= FD_SETSIZE."""

from __future__ import annotations

import os
import select
import socket
import sys

import pytest

from aiworkhub.fd_readiness import wait_readable


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fd ceiling only")
def test_wait_readable_handles_fd_above_fd_setsize() -> None:
    import fcntl
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = 1100
    raised = False
    if soft != resource.RLIM_INFINITY and soft < wanted:
        if hard != resource.RLIM_INFINITY and hard < wanted:
            pytest.skip("RLIMIT_NOFILE hard limit below 1100")
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
        raised = True
    read_fd, write_fd = os.pipe()
    high_fd = -1
    try:
        high_fd = fcntl.fcntl(read_fd, fcntl.F_DUPFD, 1024)
        assert high_fd >= 1024
        os.write(write_fd, b"x")
        assert wait_readable([high_fd], 1.0) == [high_fd]
        with pytest.raises(ValueError):
            select.select([high_fd], [], [], 0)
    finally:
        for fd in (high_fd, read_fd, write_fd):
            if fd >= 0:
                os.close(fd)
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_wait_readable_times_out_with_empty_list() -> None:
    left, right = socket.socketpair()
    try:
        assert wait_readable([left], 0.05) == []
    finally:
        left.close()
        right.close()


def test_wait_readable_returns_readable_socket() -> None:
    left, right = socket.socketpair()
    try:
        right.sendall(b"x")
        assert wait_readable([left], 1.0) == [left]
    finally:
        left.close()
        right.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX regular-file fd only")
def test_wait_readable_reports_regular_file_as_readable(tmp_path) -> None:
    # epoll refuses regular files with EPERM; select.select called them
    # readable, and the mux reads its stdin (possibly a file) through here.
    path = tmp_path / "input.jsonl"
    path.write_bytes(b"{}\n")
    read_fd, write_fd = os.pipe()
    try:
        with path.open("rb") as handle:
            fd = handle.fileno()
            assert wait_readable([fd, read_fd], None) == [fd]
    finally:
        os.close(read_fd)
        os.close(write_fd)
