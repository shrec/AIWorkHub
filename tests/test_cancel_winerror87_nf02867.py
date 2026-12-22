from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import process_launcher, process_launcher_ext13


def _winerror(code: int) -> OSError:
    exc = OSError(22, "The parameter is incorrect")
    exc.winerror = code  # type: ignore[attr-defined]
    return exc


def test_winerror_87_is_treated_as_vanished_with_teardown_note() -> None:
    note = process_launcher_ext13.vanished_pid_note(_winerror(87))
    assert note == process_launcher_ext13.WINERROR_87_TEARDOWN_NOTE


def test_process_lookup_error_is_vanished_without_note() -> None:
    assert process_launcher_ext13.vanished_pid_note(ProcessLookupError()) == ""


@pytest.mark.parametrize("exc", [PermissionError(13, "denied"), OSError(5, "io"), _winerror(5)])
def test_other_oserrors_are_not_classified_as_vanished(exc: OSError) -> None:
    assert process_launcher_ext13.vanished_pid_note(exc) is None


def _manager_with_running_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[process_launcher.ProcessManager, str]:
    request_id = "winerror87-cancel-request"
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    metadata_path = process_dir / f"{request_id}.request.json"
    process_launcher.write_json_0600(
        metadata_path,
        {
            "request_id": request_id,
            "cancel_path": str(process_dir / f"{request_id}.cancel.json"),
            "supervisor_status_path": str(process_dir / f"{request_id}.status.json"),
        },
    )
    manager = process_launcher.ProcessManager(
        repo=tmp_path,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
    )
    manager._append_event(  # noqa: SLF001 - persisted restart setup
        {
            "request_id": request_id,
            "task_id": "WINERROR87_CANCEL_TEST",
            "runner": "codex",
            "topic": "winerror87-cancel",
            "state": "running",
            "pid": 424242,
            "pid_start_ticks": 17,
            "metadata_path": str(metadata_path),
        }
    )
    monkeypatch.setattr(
        process_launcher,
        "_pid_identity_evidence",
        lambda pid, ticks: process_launcher.PidIdentityEvidence(
            verdict=process_launcher.PidIdentityVerdict.MATCH,
            pid=int(pid),
            expected_start_ticks=int(ticks),
            observed_start_ticks=int(ticks),
            attempts=1,
            operation="test_exact_match",
        ),
    )
    return manager, request_id


def test_cancel_treats_winerror_87_as_vanished_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, request_id = _manager_with_running_request(tmp_path, monkeypatch)

    def raise_winerror_87(pid: int, signal_number: int) -> None:
        raise _winerror(87)

    monkeypatch.setattr(process_launcher.os, "kill", raise_winerror_87)
    finalized: list[str] = []
    monkeypatch.setattr(manager, "_finalize_after_process_exit", finalized.append)
    monkeypatch.setattr(manager, "status", lambda rid: {"ok": True, "state": "blocked"})

    result = manager.cancel(request_id)

    assert result["ok"] is True
    assert result["blocked_reason"] == "supervisor_not_alive"
    assert result["teardown_note"] == process_launcher_ext13.WINERROR_87_TEARDOWN_NOTE
    assert finalized == [request_id]


def test_cancel_reraises_other_oserror_without_finalizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, request_id = _manager_with_running_request(tmp_path, monkeypatch)

    def raise_permission_error(pid: int, signal_number: int) -> None:
        raise PermissionError(13, "denied")

    monkeypatch.setattr(process_launcher.os, "kill", raise_permission_error)
    finalized: list[str] = []
    monkeypatch.setattr(manager, "_finalize_after_process_exit", finalized.append)

    with pytest.raises(PermissionError):
        manager.cancel(request_id)

    assert finalized == []
