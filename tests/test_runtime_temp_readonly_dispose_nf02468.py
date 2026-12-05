"""NF-2026-02468: request-temp disposal survives read-only files (git objects)."""

from __future__ import annotations

import stat
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import quality_evidence, runtime_temp


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _readonly_file(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(stat.S_IREAD)
    return path


def test_dispose_request_temp_removes_tree_with_readonly_files(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    layout = runtime_temp.provision_request_temp(repo, "req-readonly", namespace="worker")
    root = layout.root
    _readonly_file(root / "top_readonly.txt")
    _readonly_file(root / "b" / "popen-gw0" / ".git" / "objects" / "ab" / "cdef")
    _readonly_file(root / "b" / "nested" / "leaf.bin")

    assert runtime_temp.dispose_request_temp(
        root, repo=repo, expected_request_id="req-readonly"
    ) is True
    assert not root.exists()


def test_dispose_request_temp_still_refuses_escape_and_identity(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    outsider = tmp_path / "outside"
    outsider.mkdir()
    _readonly_file(outsider / "keep.txt")
    with pytest.raises(runtime_temp.RuntimeTempError):
        runtime_temp.dispose_request_temp(outsider, repo=repo)
    assert (outsider / "keep.txt").exists()

    other = runtime_temp.provision_request_temp(repo, "req-keep", namespace="worker")
    _readonly_file(other.root / "keep.txt")
    with pytest.raises(runtime_temp.RuntimeTempError):
        runtime_temp.dispose_request_temp(
            other.root, repo=repo, expected_request_id="req-wrong"
        )
    assert (other.root / "keep.txt").exists()


def test_gate_verdict_survives_dispose_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    disposed: list[Path] = []

    def _boom(path: Path, **_kwargs: object) -> bool:
        disposed.append(Path(path))
        raise PermissionError(5, "Access is denied")

    def _fake_run(argv, **_kwargs):  # type: ignore[no-untyped-def]
        return subprocess.CompletedProcess(argv, 0, stdout="1 passed", stderr="")

    monkeypatch.setattr(runtime_temp, "dispose_request_temp", _boom)
    monkeypatch.setattr(quality_evidence.subprocess, "run", _fake_run)
    receipt: dict[str, object] = {}

    status, stdout, stderr, _duration = quality_evidence._run_command_array(
        ["{python}", "-m", "pytest", "-q"],
        cwd=repo,
        timeout_seconds=30,
        execution_receipt=receipt,
    )

    assert disposed, "the pytest gate scratch must be handed to dispose_request_temp"
    assert status == quality_evidence.STATUS_PASSED
    assert stdout == "1 passed"
    assert stderr == ""
    assert str(receipt["scratch_dispose_error"]).startswith("PermissionError:")
    assert sys.executable  # interpreter token resolved without raising
