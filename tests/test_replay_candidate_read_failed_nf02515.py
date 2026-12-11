"""NF-2026-02515: a replay candidate ``read_failed`` names its OS error.

Measured on a hosted project (0.13.32): a validation_only replay refused a
present candidate with a bare ``read_failed``, so the manager could not tell a
transient Windows sharing lock from access denied or a real defect.  The hash
now names ``<OSErrorClass>:errno=<n>[:winerror=<n>]``, retries a bounded number
of times on a sharing/lock violation (winerror 32/33) only, refuses access
denied at once, and the automatic replay report advises a relaunch.
"""

from __future__ import annotations

import errno
import hashlib
import os
from typing import Any

import pytest

from aiworkhub import server, task_store


def _os_error(cls: type[OSError], err: int, winerror: int | None) -> OSError:
    """An OSError carrying ``winerror`` on every platform."""
    exc = cls(err, "injected")
    if winerror is not None:
        setattr(exc, "winerror", winerror)
    return exc


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(task_store.time, "sleep", recorded.append)
    return recorded


def _patch_open(
    monkeypatch: pytest.MonkeyPatch, candidate: Any, failures: list[OSError]
) -> list[int]:
    """Make the candidate's ``os.open`` raise ``failures`` in turn, then open."""
    real_open = os.open
    calls: list[int] = []

    def fake_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fspath(path) == os.fspath(candidate):
            calls.append(1)
            if failures:
                raise failures.pop(0)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(task_store.os, "open", fake_open)
    return calls


def test_sharing_violation_on_open_is_retried_then_hashes(tmp_path, monkeypatch, sleeps):
    candidate = tmp_path / "candidate.py"
    payload = b"print('retained')\n"
    candidate.write_bytes(payload)
    calls = _patch_open(
        monkeypatch,
        candidate,
        [
            _os_error(PermissionError, errno.EACCES, 32),
            _os_error(PermissionError, errno.EACCES, 32),
        ],
    )

    assert task_store._replay_candidate_sha256(candidate) == (
        hashlib.sha256(payload).hexdigest(),
        "",
    )
    assert len(calls) == 3
    assert len(sleeps) == 2
    assert sum(sleeps) < 1.0


def test_persistent_sharing_violation_still_refuses_naming_winerror(
    tmp_path, monkeypatch, sleeps
):
    candidate = tmp_path / "candidate.py"
    candidate.write_bytes(b"x = 1\n")
    calls = _patch_open(
        monkeypatch,
        candidate,
        [_os_error(PermissionError, errno.EACCES, 32) for _ in range(10)],
    )

    digest, reason = task_store._replay_candidate_sha256(candidate)

    assert digest is None
    assert reason == f"read_failed:PermissionError:errno={errno.EACCES}:winerror=32"
    assert "access_denied" not in reason
    # Bounded: one first attempt plus the declared retries, then fail closed.
    assert len(calls) == len(task_store._REPLAY_CANDIDATE_RETRY_BACKOFF_SECONDS) + 1
    assert sum(sleeps) < 1.0


def test_lock_violation_on_read_is_retried_with_a_fresh_open(
    tmp_path, monkeypatch, sleeps
):
    candidate = tmp_path / "candidate.py"
    payload = b"y = 2\n"
    candidate.write_bytes(payload)
    calls = _patch_open(monkeypatch, candidate, [])
    real_read = os.read
    read_failures = [_os_error(PermissionError, errno.EACCES, 33)]

    def fake_read(fd: int, size: int) -> bytes:
        if read_failures:
            raise read_failures.pop(0)
        return real_read(fd, size)

    monkeypatch.setattr(task_store.os, "read", fake_read)

    assert task_store._replay_candidate_sha256(candidate) == (
        hashlib.sha256(payload).hexdigest(),
        "",
    )
    assert len(calls) == 2
    assert len(sleeps) == 1


@pytest.mark.parametrize(
    ("err", "winerror", "expected"),
    [
        (
            errno.EACCES,
            5,
            f"read_failed:access_denied:PermissionError:errno={errno.EACCES}:winerror=5",
        ),
        (
            errno.EACCES,
            None,
            f"read_failed:access_denied:PermissionError:errno={errno.EACCES}",
        ),
    ],
)
def test_access_denied_is_refused_at_once(
    tmp_path, monkeypatch, sleeps, err, winerror, expected
):
    candidate = tmp_path / "candidate.py"
    candidate.write_bytes(b"z = 3\n")
    calls = _patch_open(
        monkeypatch, candidate, [_os_error(PermissionError, err, winerror)]
    )

    assert task_store._replay_candidate_sha256(candidate) == (None, expected)
    assert len(calls) == 1
    assert sleeps == []


def test_unrecognized_error_is_not_retried_and_named(tmp_path, monkeypatch, sleeps):
    candidate = tmp_path / "candidate.py"
    candidate.write_bytes(b"w = 4\n")
    calls = _patch_open(monkeypatch, candidate, [_os_error(OSError, errno.EIO, None)])

    assert task_store._replay_candidate_sha256(candidate) == (
        None,
        f"read_failed:OSError:errno={errno.EIO}",
    )
    assert len(calls) == 1
    assert sleeps == []


def test_missing_file_names_errno(tmp_path, sleeps):
    digest, reason = task_store._replay_candidate_sha256(tmp_path / "missing.py")
    assert digest is None
    assert reason.startswith(f"read_failed:FileNotFoundError:errno={errno.ENOENT}")
    assert sleeps == []


def test_retry_reruns_identity_checks_on_the_new_descriptor(
    tmp_path, monkeypatch, sleeps
):
    candidate = tmp_path / "candidate.py"
    candidate.write_bytes(b"secret = 1\n")
    real_open = os.open
    calls: list[int] = []

    def fake_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fspath(path) == os.fspath(candidate):
            calls.append(1)
            if len(calls) == 1:
                # A second link appears while the first open is locked out.
                try:
                    os.link(candidate, tmp_path / "alias.py")
                except (OSError, NotImplementedError) as exc:
                    pytest.skip(f"hard links unavailable: {exc}")
                raise _os_error(PermissionError, errno.EACCES, 32)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(task_store.os, "open", fake_open)

    assert task_store._replay_candidate_sha256(candidate) == (None, "not_regular_file")
    assert len(calls) == 2


def test_read_failed_refusal_constant_matches_caller_format():
    assert task_store.REPLAY_CANDIDATE_READ_FAILED_REFUSAL == (
        "validation_only_replay_candidate_invalid:read_failed"
    )


# server._automatic_validation_replay ---------------------------------------


def _replay_with_refusal(monkeypatch: pytest.MonkeyPatch, refusal: str) -> dict[str, Any]:
    monkeypatch.setattr(
        server.core,
        "recover_blocked_rework",
        lambda *_a, **_k: {"ok": False, "reason": refusal},
    )
    monkeypatch.setattr(server, "_replay_workspace_gone", lambda *_a, **_k: False)
    return server._automatic_validation_replay(
        "NF-TEST-02515", "validation_environment", {}
    )


def test_automatic_replay_read_failed_refusal_advises_relaunch(monkeypatch):
    refusal = (
        "validation_only_replay_candidate_invalid:read_failed:"
        f"PermissionError:errno={errno.EACCES}:winerror=32:src/result.py"
    )

    record = _replay_with_refusal(monkeypatch, refusal)

    assert record["attempted"] is True
    assert record["succeeded"] is False
    assert record["reason"].startswith("recovery_refused:")
    assert "winerror=32" in record["reason"]
    assert record["next_action"] == "relaunch_required"
    assert record["advisory"]["kind"] == "replay_candidate_read_failed"
    assert record["advisory"]["next_action"] == "relaunch_required"


def test_automatic_replay_other_refusal_is_unchanged(monkeypatch):
    refusal = "validation_only_replay_hash_mismatch:hash_mismatch:src/result.py"

    record = _replay_with_refusal(monkeypatch, refusal)

    assert record == {
        "attempted": True,
        "succeeded": False,
        "reason": f"recovery_refused:{refusal}",
        "request_id": None,
    }
