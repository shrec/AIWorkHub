"""NF-2026-02549: a timed-out declared quality check is typed and configurable."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from aiworkhub import mcp_summary_folds
from aiworkhub import quality_evidence as qe

_PRINT_THEN_SLEEP = (
    "import sys, time; "
    "sys.stdout.write('x' * 50000); sys.stdout.flush(); "
    "time.sleep(5)"
)


def _write_config(repo: Path, checks: list[dict]) -> None:
    config_dir = repo / ".aiworkhub"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "quality.json").write_text(
        json.dumps({"checks": checks}), encoding="utf-8"
    )


def _entry(**extra: object) -> dict:
    entry: dict = {
        "id": "slow",
        "kind": "test",
        "command": ["{python}", "-I", "-S", "-c", _PRINT_THEN_SLEEP],
    }
    entry.update(extra)
    return entry


def test_timed_out_declared_check_is_typed(tmp_path: Path) -> None:
    _write_config(tmp_path, [_entry(timeout_seconds=1)])

    (check,) = qe.run_declared_checks(tmp_path)

    assert check.status == qe.STATUS_FAILED
    assert check.timed_out is True
    assert check.failure_class == "timeout"
    assert check.error.startswith("timeout after ")
    assert "(limit 1s)" in check.error

    payload = check.to_dict()
    assert payload["timed_out"] is True
    assert payload["failure_class"] == "timeout"
    assert payload["error"] == check.error
    assert payload["summary"].splitlines()[0] == check.error
    assert len(payload["summary"]) <= qe.MAX_SUMMARY_CHARS
    # The mapping path of the verdict payload keeps the typed fields too.
    mapped = qe._check_payload(payload)
    assert mapped["timed_out"] is True
    assert mapped["failure_class"] == "timeout"


def test_non_timeout_check_is_not_typed(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        qe, "_run_command_array", lambda *_a, **_k: (qe.STATUS_PASSED, "", "", 0.0)
    )
    _write_config(tmp_path, [_entry()])

    (check,) = qe.run_declared_checks(tmp_path)

    assert check.status == qe.STATUS_PASSED
    assert check.timed_out is False
    assert check.failure_class == ""
    assert check.error == ""


@pytest.mark.parametrize("value", [0, -1, 3601, True, False, 1.5, "30", None, [1]])
def test_invalid_timeout_seconds_is_refused(tmp_path: Path, value: object) -> None:
    with pytest.raises(qe.MalformedConfigError, match="timeout_seconds"):
        qe._validate_declared_check(_entry(timeout_seconds=value))

    _write_config(tmp_path, [_entry(timeout_seconds=value)])
    with pytest.raises(qe.MalformedConfigError):
        qe.load_repo_config(tmp_path)


@pytest.mark.parametrize("value", [1, 300, 3600])
def test_valid_timeout_seconds_is_accepted(value: int) -> None:
    qe._validate_declared_check(_entry(timeout_seconds=value))


def test_entry_timeout_replaces_call_level_default(monkeypatch, tmp_path: Path) -> None:
    seen: list[int] = []

    def fake_run(command, *, cwd, timeout_seconds, **_kwargs):
        seen.append(timeout_seconds)
        return qe.STATUS_PASSED, "", "", 0.0

    monkeypatch.setattr(qe, "_run_command_array", fake_run)
    _write_config(
        tmp_path,
        [
            _entry(id="own", timeout_seconds=17),
            _entry(id="default"),
        ],
    )

    qe.run_declared_checks(tmp_path, timeout_seconds=42)

    assert seen == [17, 42]


def _failed(text: str, limit: int = qe.MAX_SUMMARY_CHARS) -> str:
    return qe._bounded_summary(text, status=qe.STATUS_FAILED, limit=limit)


def test_elision_note_claims_failure_lines_only_with_a_block() -> None:
    plain = "\n".join(f"line {i} fine" for i in range(2000))
    noisy = plain + "\nTraceback (most recent call last):\nAssertionError: boom\n" + plain
    for text, expect_block in ((plain, False), (noisy, True)):
        for limit in (qe.MAX_SUMMARY_CHARS, 600, 200):
            out = _failed(text, limit)
            assert len(out) <= limit
            has_block = out.startswith(f"[{qe.SUMMARY_TRUNCATION_MARKER}: failure lines]\n")
            if "failure lines above" in out:
                assert has_block
                assert "[end failure lines]\n" in out
            if not has_block:
                assert "failure lines above" not in out
                assert "no diagnostic line recognised" in out
        default = _failed(text)
        assert ("failure lines above" in default) is expect_block


def test_first_failure_fold_reports_timeout_class(monkeypatch, tmp_path: Path) -> None:
    def fake_run(*_args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd="fake", timeout=kwargs.get("timeout"), output=b"x" * 50000
        )

    monkeypatch.setattr(qe.subprocess, "run", fake_run)
    _write_config(tmp_path, [_entry(timeout_seconds=1)])
    (check,) = qe.run_declared_checks(tmp_path)
    assert check.timed_out is True
    assert check.summary.splitlines()[0] == check.error

    failure = mcp_summary_folds.first_failure_from_status(
        {"validation": [check.to_dict()]}, {}
    )

    assert failure is not None
    assert failure["failure_class"] == "timeout"
    assert failure["timed_out"] is True
    assert failure["tail"].startswith("timeout after ")


def test_first_failure_fold_never_null_for_legacy_timeout_row() -> None:
    row = {"check_id": "slow", "kind": "test", "status": "failed", "timed_out": True}

    failure = mcp_summary_folds.first_failure_from_status({"validation": [row]}, {})

    assert failure is not None
    assert failure["failure_class"] == "timeout"
