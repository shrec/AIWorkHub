"""NF-2026-01179: the quality-gate check child must not inherit the canonical repo binding.

The check runs against the candidate tree (cwd). An AIWORKHUB_REPO_ROOT or
AIWORKHUB_REPO inherited from the MCP server would bind core.repo_root to the
canonical repository and fail candidate tests that bind their own repo.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from aiworkhub import quality_evidence, runtime_temp

_CHILD_SCRIPT = (
    "import json, os\n"
    "keys = ('AIWORKHUB_REPO_ROOT', 'AIWORKHUB_REPO', 'NF01179_PROBE')\n"
    "seen = {k: v for k, v in os.environ.items() if k.upper() in keys}\n"
    "print(json.dumps(seen, sort_keys=True))\n"
)


def test_check_child_does_not_inherit_repo_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    patched = dict(os.environ)
    patched["AIWORKHUB_REPO_ROOT"] = str(tmp_path / "canonical")
    patched["AIWORKHUB_REPO"] = str(tmp_path / "candidate")
    patched["AiWorkHub_Repo"] = str(tmp_path / "mixed-case")
    patched["NF01179_PROBE"] = "keep"
    monkeypatch.setattr(quality_evidence, "_process_environ", patched)

    status, stdout, stderr, _duration = quality_evidence._run_command_array(
        [sys.executable, "-c", _CHILD_SCRIPT],
        cwd=tmp_path,
        timeout_seconds=60,
    )

    assert status == quality_evidence.STATUS_PASSED, stderr
    seen = json.loads(stdout)
    assert not [key for key in seen if key.upper() in {"AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"}], seen
    assert seen.get("NF01179_PROBE") == "keep"


def _fake_pytest_child(calls: list[list[str]], *, time_out: bool = False):
    """Stand-in for the pytest child: records argv and creates its --basetemp."""

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        for token in argv:
            if token.startswith("--basetemp="):
                basetemp = Path(token.split("=", 1)[1])
                basetemp.mkdir(parents=True, exist_ok=True)
                (basetemp / "marker.txt").write_text("x", encoding="utf-8")
        if time_out:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output="", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return fake_run


def _basetemp_tokens(argv: list[str]) -> list[str]:
    return [token for token in argv if token.startswith("--basetemp")]


def test_pytest_gate_child_gets_one_in_repo_short_basetemp_disposed_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(quality_evidence.subprocess, "run", _fake_pytest_child(calls))
    receipt: dict = {}

    status, _stdout, stderr, _duration = quality_evidence._run_command_array(
        ["{python}", "-m", "pytest", "-q"],
        cwd=tmp_path,
        timeout_seconds=60,
        execution_receipt=receipt,
    )

    assert status == quality_evidence.STATUS_PASSED, stderr
    executed = receipt["executed_command"]
    assert calls == [executed]
    tokens = _basetemp_tokens(executed)
    assert len(tokens) == 1
    basetemp = Path(tokens[0].split("=", 1)[1]).resolve()
    short_root = runtime_temp.namespace_root(tmp_path, runtime_temp.SHORT_NAMESPACE).resolve()
    assert short_root in basetemp.parents
    assert not basetemp.exists()
    assert not basetemp.parent.exists()


def test_pytest_gate_basetemp_is_disposed_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(
        quality_evidence.subprocess, "run", _fake_pytest_child(calls, time_out=True)
    )
    receipt: dict = {}

    status, _stdout, stderr, _duration = quality_evidence._run_command_array(
        ["{python}", "-m", "pytest", "-q"],
        cwd=tmp_path,
        timeout_seconds=1,
        execution_receipt=receipt,
    )

    assert status == quality_evidence.STATUS_FAILED
    assert "timeout after" in stderr
    basetemp = Path(_basetemp_tokens(receipt["executed_command"])[0].split("=", 1)[1]).resolve()
    assert not basetemp.exists()
    assert not basetemp.parent.exists()


def test_non_pytest_argv_gets_no_basetemp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(quality_evidence.subprocess, "run", _fake_pytest_child(calls))
    receipt: dict = {}

    status, _stdout, stderr, _duration = quality_evidence._run_command_array(
        [sys.executable, "-c", "print(1)"],
        cwd=tmp_path,
        timeout_seconds=60,
        execution_receipt=receipt,
    )

    assert status == quality_evidence.STATUS_PASSED, stderr
    executed = receipt["executed_command"]
    assert calls == [executed]
    assert executed[1:] == ["-c", "print(1)"]
    assert _basetemp_tokens(executed) == []


def test_argv_that_already_names_basetemp_is_left_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(quality_evidence.subprocess, "run", _fake_pytest_child(calls))
    given = f"--basetemp={tmp_path / 'given-basetemp'}"
    receipt: dict = {}

    status, _stdout, stderr, _duration = quality_evidence._run_command_array(
        ["{python}", "-m", "pytest", given, "-q"],
        cwd=tmp_path,
        timeout_seconds=60,
        execution_receipt=receipt,
    )

    assert status == quality_evidence.STATUS_PASSED, stderr
    assert _basetemp_tokens(receipt["executed_command"]) == [given]
