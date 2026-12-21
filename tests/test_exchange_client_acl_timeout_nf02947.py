"""NF-2026-02947: the icacls bound tolerates a loaded host and still fails closed.

Measured under host load: process start of icacls alone exceeded the old 5 s bound, so
the owner-only write of client.json (the hub id write-back included) was refused. The
bound is raised; a timeout must still refuse and leave no temp file behind.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import exchange_client


def test_the_icacls_bound_tolerates_a_loaded_host() -> None:
    assert exchange_client.ACL_TIMEOUT_SECONDS >= 30


def _patch_icacls(monkeypatch: pytest.MonkeyPatch, fake_run: Any) -> None:
    # Platform-neutral: the program and account lookups are Windows-only, so stand in
    # for them and for the subprocess boundary.
    monkeypatch.setattr(exchange_client, "_icacls_program", lambda: "icacls-stub")
    monkeypatch.setattr(exchange_client, "_process_user", lambda: "stub-account")
    monkeypatch.setattr(exchange_client.subprocess, "run", fake_run)


def test_an_icacls_timeout_refuses_with_a_named_detail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    limits: list[Any] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        limits.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    _patch_icacls(monkeypatch, fake_run)
    with pytest.raises(exchange_client._AclRefused, match=r"^icacls_timeout:limit_\d+_seconds$"):
        exchange_client._restrict_to_owner(tmp_path / "client.json")
    assert limits == [exchange_client.ACL_TIMEOUT_SECONDS]


def test_an_icacls_timeout_leaves_no_temp_file_and_no_token_byte(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    _patch_icacls(monkeypatch, fake_run)
    monkeypatch.setattr(exchange_client, "_OWNER_ONLY_BY_ACL", True)
    target = tmp_path / "client.json"
    with pytest.raises(exchange_client._AclRefused, match=r"^icacls_timeout:"):
        exchange_client._write_atomic(target, b"secret-token-bytes", owner_only=True)
    assert not target.exists(), "nothing was renamed into place"
    assert list(tmp_path.iterdir()) == [], "the temp file was deleted"
