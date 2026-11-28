"""NF-2026-01031: Landlock validation names why chmod has no metadata broker.

Landlock cannot confine the chmod family, so a Landlock validation child lets it
through only via the seccomp metadata broker.  On a host whose init already
holds a user-notification listener (WSL), the broker probe fails with
``seccomp_load_failed:125`` (EBUSY) and the child keeps its EPERM deny list.
These tests pin that every probe branch records a named reason, that
``run_validations``' annotation labels only Landlock records with it, and that
``unbrokered_chmod_reason`` defers to an outer AIWorkHub Landlock boundary.

The probe child, the descriptor handshake and the process-group kill are
replaced by fakes, so every test runs on any platform.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import worker_workspace  # noqa: E402
from aiworkhub.metadata_broker_status import (  # noqa: E402
    annotate_landlock_record,
    unbrokered_chmod_reason,
)

_ROOTS_ENV = worker_workspace.METADATA_AUTHORITY_ROOTS_ENV


@pytest.fixture(autouse=True)
def _unprobed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts from an unprobed cache outside any Landlock child."""
    monkeypatch.setattr(worker_workspace, "_SECCOMP_NOTIFY_RUNTIME_SUPPORTED", None)
    monkeypatch.setattr(worker_workspace, "_SECCOMP_NOTIFY_RUNTIME_REASON", None)
    monkeypatch.delenv(_ROOTS_ENV, raising=False)


class _FakeProbeChild:
    """Stands in for ``subprocess.Popen`` launching the broker probe child."""

    launches = 0
    exit_code = 0

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        type(self).launches += 1
        self.pid = 4242
        self.returncode: int | None = None

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = type(self).exit_code
        return self.returncode

    def poll(self) -> int | None:
        return self.returncode


def _patch_probe(
    monkeypatch: pytest.MonkeyPatch,
    handshake: tuple[int, str | None],
    exit_code: int = 0,
) -> list[int]:
    """Fake a Linux host whose probe handshake returns ``handshake``."""
    _FakeProbeChild.launches = 0
    _FakeProbeChild.exit_code = exit_code
    killed: list[int] = []
    monkeypatch.setattr(worker_workspace._platform_io, "is_linux", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", _FakeProbeChild)
    monkeypatch.setattr(
        worker_workspace,
        "_metadata_broker_handshake_receive",
        lambda *_args: handshake,
    )
    monkeypatch.setattr(worker_workspace, "_kill_validator_group", killed.append)
    return killed


def _transferred_listener() -> int:
    """A real descriptor the probe closes as if it were the transferred listener."""
    read_fd, write_fd = os.pipe()
    os.close(write_fd)
    return read_fd


def test_non_linux_host_reason_is_not_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeProbeChild.launches = 0
    monkeypatch.setattr(worker_workspace._platform_io, "is_linux", lambda: False)
    monkeypatch.setattr(subprocess, "Popen", _FakeProbeChild)

    assert worker_workspace._seccomp_notify_runtime_supported() is False
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON == "not_linux"
    assert unbrokered_chmod_reason() == "not_linux"
    assert _FakeProbeChild.launches == 0


@pytest.mark.parametrize(
    ("handshake_error", "reason"),
    [
        ("seccomp_load_failed:125", "seccomp_load_failed:125"),
        ("", "listener_transfer_failed"),
    ],
)
def test_failed_handshake_keeps_the_probe_reason(
    monkeypatch: pytest.MonkeyPatch, handshake_error: str, reason: str
) -> None:
    killed = _patch_probe(monkeypatch, (-1, handshake_error))

    assert worker_workspace._seccomp_notify_runtime_supported() is False
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON == reason
    assert killed == [4242]
    assert unbrokered_chmod_reason() == reason

    # Beneath an AIWorkHub Landlock child its boundary may mediate chmod for us.
    monkeypatch.setenv(_ROOTS_ENV, '["/tmp/awh-x"]')
    assert unbrokered_chmod_reason() is None
    # The probe result is cached: one launch however often it is consulted.
    assert _FakeProbeChild.launches == 1


def test_probe_child_failure_after_transfer_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed = _patch_probe(monkeypatch, (_transferred_listener(), None), exit_code=125)

    assert worker_workspace._seccomp_notify_runtime_supported() is False
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON == "probe_exit:125"
    assert killed == []
    assert unbrokered_chmod_reason() == "probe_exit:125"


def test_probe_launch_error_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_probe(monkeypatch, (-1, "unused"))

    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("exec refused")

    monkeypatch.setattr(subprocess, "Popen", _refuse)

    assert worker_workspace._seccomp_notify_runtime_supported() is False
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON == "probe_error:OSError"
    assert unbrokered_chmod_reason() == "probe_error:OSError"


def test_supported_runtime_is_not_labelled(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_probe(monkeypatch, (_transferred_listener(), None), exit_code=0)

    assert worker_workspace._seccomp_notify_runtime_supported() is True
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_REASON == "probe_exit:0"
    assert unbrokered_chmod_reason() is None
    record: dict[str, Any] = {"command": "python -m pytest"}
    annotate_landlock_record(record, "landlock")
    assert record == {"command": "python -m pytest"}


def test_landlock_record_is_labelled_with_the_probe_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_probe(monkeypatch, (-1, "seccomp_load_failed:125"))
    record: dict[str, Any] = {"command": "python -m pytest"}

    annotate_landlock_record(record, "landlock")

    assert record == {
        "command": "python -m pytest",
        "metadata_broker": "unavailable:seccomp_load_failed:125",
    }


def test_unknown_probe_reason_is_still_labelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_workspace, "_SECCOMP_NOTIFY_RUNTIME_SUPPORTED", False)
    monkeypatch.setattr(worker_workspace, "_SECCOMP_NOTIFY_RUNTIME_REASON", None)
    record: dict[str, Any] = {}

    annotate_landlock_record(record, "landlock")

    assert record == {"metadata_broker": "unavailable:unknown"}
    assert unbrokered_chmod_reason() == "unknown"


@pytest.mark.parametrize(
    "backend", ["bubblewrap", "windows_appcontainer", "vscode_lm_in_process"]
)
def test_non_landlock_record_is_untouched_and_never_probes(
    monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    _patch_probe(monkeypatch, (-1, "seccomp_load_failed:125"))
    record: dict[str, Any] = {"command": "python -m pytest", "sandbox_backend": backend}

    annotate_landlock_record(record, backend)

    assert record == {"command": "python -m pytest", "sandbox_backend": backend}
    assert _FakeProbeChild.launches == 0
    assert worker_workspace._SECCOMP_NOTIFY_RUNTIME_SUPPORTED is None
