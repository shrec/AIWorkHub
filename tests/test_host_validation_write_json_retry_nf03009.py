"""host_validation_stage._write_json rides out a Windows sharing denial (NF-2026-03009)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aiworkhub import host_validation_stage, platform_io

PAYLOAD = {"beat": 7, "state": "running"}


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep the retry's budget tiny and make its backoff sleep a no-op.
    monkeypatch.setattr(platform_io, "WINDOWS_REPLACE_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(platform_io.time, "sleep", lambda _seconds: None)


def _leftovers(directory: Path, target: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p != target)


@pytest.mark.skipif(os.name != "nt", reason="the bounded retry only runs on Windows")
def test_write_json_retries_one_transient_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "job.json"
    real_replace = os.replace
    calls: list[int] = []

    def flaky_replace(src: object, dst: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "denied")
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "replace", flaky_replace)

    host_validation_stage._write_json(target, PAYLOAD)

    assert len(calls) == 2
    assert json.loads(target.read_text(encoding="utf-8")) == PAYLOAD
    assert _leftovers(tmp_path, target) == []


@pytest.mark.skipif(os.name != "nt", reason="the bounded retry only runs on Windows")
def test_read_json_rides_out_one_transient_denial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A reader that hits the owner's replace must not see an "unreadable" record.
    target = tmp_path / "job.json"
    host_validation_stage._write_json(target, PAYLOAD)
    calls: list[int] = []

    def flaky_open(path: object, mode: str) -> object:
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "denied")
        return open(path, mode)  # type: ignore[call-overload]

    monkeypatch.setattr(platform_io, "open", flaky_open, raising=False)

    assert host_validation_stage._read_json(target) == PAYLOAD
    assert len(calls) == 2


def test_write_json_exhaustion_raises_and_cleans_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "job.json"

    def always_denied(src: object, dst: object) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(os, "replace", always_denied)

    with pytest.raises(PermissionError):
        host_validation_stage._write_json(target, PAYLOAD)

    assert not target.exists()
    assert _leftovers(tmp_path, target) == []
