"""NF-2026-02606: a launch failure keeps its original cause.

Two defects are pinned here:

* a cleanup / bridge-release exception raised out of the launch-failure
  handler and replaced the launch's real cause; release errors must instead be
  bounded entries appended AFTER that cause;
* a launch that failed before its provider spawned left no supervisor file or
  log, so request forensics answered ``request_not_found``; a durable
  pre-provider failure record must name the cause instead.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_launch_isolated as launch_isolated_module
from aiworkhub.recipes import _common as recipe_common
from aiworkhub.recipes import process_liveness, request_forensics, request_log_tail

REQUEST_ID = "0123456789abcdef0123456789abcdef"
ORIGINAL_CAUSE = "original_launch_cause_x"


def _workspace(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        repo=tmp_path / "repo", path=tmp_path / "wt", home=tmp_path / "home"
    )


def _emitted(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    return payload


# --- release never raises -------------------------------------------------


def test_release_never_raises_and_bounds_unexpected_errors(tmp_path: Path) -> None:
    calls: list[str] = []

    def cancel(_request: object) -> None:
        calls.append("cancel")
        raise RuntimeError("bridge exploded " + "x" * 5000)

    def cleanup(*_args: object) -> None:
        calls.append("cleanup")
        raise OSError("disk gone")

    errors = process_launcher._release_launch_request_resources(
        bridge_request=object(),
        workspace=_workspace(tmp_path),
        cancel=cancel,
        cleanup=cleanup,
    )

    # Claim before workspace, and a cancel failure never skips the cleanup.
    assert calls == ["cancel", "cleanup"]
    assert errors[0].startswith("bridge_release_failed:RuntimeError:bridge exploded")
    assert len(errors[0]) <= 400
    assert errors[1] == "cleanup_failed:OSError:disk gone"


def test_typed_release_errors_keep_their_historical_text(tmp_path: Path) -> None:
    def cancel(_request: object) -> None:
        raise process_launcher.vscode_lm_bridge.BridgeError("claim gone")

    def cleanup(*_args: object) -> None:
        raise process_launcher.WorkspaceError(
            "workspace_cleanup_live_candidate_retained:held"
        )

    errors = process_launcher._release_launch_request_resources(
        bridge_request=object(),
        workspace=_workspace(tmp_path),
        cancel=cancel,
        cleanup=cleanup,
    )

    assert errors[0] == "bridge_cancel_failed:claim gone"
    # NF-2026-01007's reviewer filter still prefix-matches the typed error.
    assert errors[1].startswith(launch_isolated_module.LIVE_CANDIDATE_RETAINED)


# --- the handler keeps the original cause first ---------------------------


class _TaskEngine:
    blockers: list[dict[str, Any]] = []

    @classmethod
    def record_launch_blocker(cls, *_a: object, **kwargs: Any) -> dict[str, Any]:
        cls.blockers.append(kwargs)
        return {"ok": True}


def _failing_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Any, Path, list[dict[str, Any]]]:
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)
    manager.repo = tmp_path
    manager.process_dir = process_dir
    events: list[dict[str, Any]] = []

    def append_event(event: dict[str, Any]) -> dict[str, Any]:
        events.append(event)
        return event

    manager._append_event = append_event
    # Cancel-gate seams (NF-2026-02932: the launch-failure path now reads
    # process_launcher_ext12.locked_cancel_cause under the registry lock); this
    # bare manager has no registry log, and no reservation is cancelled here.
    manager._registry_lock = nullcontext
    manager._request_events = lambda _request_id: []
    manager._preflight_card = lambda *_a, **_k: {
        "request_id": REQUEST_ID,
        "status": "pending",
    }

    def raise_original(*_a: object, **_k: object) -> None:
        raise RuntimeError(ORIGINAL_CAUSE)

    real_release = process_launcher._release_launch_request_resources

    def release_with_failing_cleanup(**kwargs: Any) -> list[str]:
        def cleanup(*_args: object) -> None:
            raise OSError("disk gone")

        # The launch had provisioned a request workspace whose cleanup fails.
        return real_release(
            bridge_request=kwargs.get("bridge_request"),
            workspace=_workspace(tmp_path),
            cleanup=cleanup,
        )

    _TaskEngine.blockers = []
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *_a: None)
    monkeypatch.setattr(
        process_launcher, "_enforce_quality_review_launch_binding", raise_original
    )
    monkeypatch.setattr(process_launcher, "task_engine", _TaskEngine)
    monkeypatch.setattr(
        process_launcher,
        "_release_launch_request_resources",
        release_with_failing_cleanup,
    )
    result = launch_isolated_module.launch_isolated(
        manager,
        task_id="t-nf02606",
        runner="claude_opus-5",
        topic="needfix_conversion",
        adapter_id="claude_cli",
        model=None,
        owner_prompt="",
        timeout_seconds=600,
    )
    return result, process_dir, events


def test_launch_cause_stays_first_and_cleanup_error_is_appended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, _process_dir, events = _failing_launch(monkeypatch, tmp_path)

    reason = result["blocked_reason"]
    assert result["ok"] is False
    assert result["request_id"] == REQUEST_ID
    assert reason.startswith(f"unexpected_launch_error:RuntimeError:{ORIGINAL_CAUSE}")
    assert reason.index(ORIGINAL_CAUSE) < reason.index("cleanup_failed:OSError:disk gone")
    assert events and events[-1]["blocked_reason"] == reason


def test_never_spawned_request_leaves_a_durable_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _result, process_dir, _events = _failing_launch(monkeypatch, tmp_path)

    record = process_launcher.load_pre_provider_launch_failure(process_dir, REQUEST_ID)
    assert record is not None
    assert record["state"] == request_log_tail.PRE_PROVIDER_FAILURE_STATE
    assert record["provider_spawned"] is False
    assert record["exception_type"] == "RuntimeError"
    assert record["reason"].startswith(
        f"unexpected_launch_error:RuntimeError:{ORIGINAL_CAUSE}"
    )
    assert record["release_errors"] == ["cleanup_failed:OSError:disk gone"]
    # The record is not a supervisor file: no supervisor scan can see it.
    assert not list(process_dir.glob("*.supervisor.json"))
    assert not list(process_dir.glob("*.request.json"))


# --- forensics report the cause instead of request_not_found ---------------


def _write_record(process_dir: Path, **overrides: Any) -> None:
    fields: dict[str, Any] = {
        "request_id": REQUEST_ID,
        "task_id": "t-nf02606",
        "runner": "claude_opus-5",
        "topic": "quality_review",
        "adapter_id": "claude_cli",
        "reason": f"quality_review_launch_failed:{ORIGINAL_CAUSE}",
        "launch_phase": "reviewer_launch_owner",
        "exception_type": "RuntimeError",
        "release_errors": ["cleanup_failed:OSError:disk gone"],
    }
    fields.update(overrides)
    assert process_launcher.record_pre_provider_launch_failure(process_dir, **fields) == ""


@pytest.fixture
def logs_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    directory = tmp_path / "process_logs"
    directory.mkdir()
    monkeypatch.setattr(recipe_common, "PROCESS_LOGS_DIR", directory)
    return directory


def test_request_log_tail_returns_the_record(
    logs_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_record(logs_dir)

    code = request_log_tail.main(["--request-id", REQUEST_ID])
    payload = _emitted(capsys)

    assert code == 0, payload
    assert payload["ok"] is True
    assert payload["supervisor"] is None
    assert payload["pre_provider_failure"]["reason"].endswith(ORIGINAL_CAUSE)


def test_process_liveness_returns_the_record_as_not_alive(
    logs_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_record(logs_dir)

    code = process_liveness.main(["--request-id", REQUEST_ID])
    payload = _emitted(capsys)

    assert code == 0, payload
    (entry,) = payload["processes"]
    assert entry["claimed_state"] == request_log_tail.PRE_PROVIDER_FAILURE_STATE
    assert entry["child_alive"] is False and entry["supervisor_alive"] is False
    assert ORIGINAL_CAUSE in entry["error"]
    assert payload["alive_count"] == 0


def test_request_forensics_names_the_cause(
    logs_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_record(logs_dir)
    # The launcher touches the stream logs empty before any spawn, so a
    # never-spawned request has an empty log and still no supervisor file.
    (logs_dir / f"{REQUEST_ID}.stderr.log").write_bytes(b"")
    (logs_dir / f"{REQUEST_ID}.stdout.log").write_bytes(b"")
    monkeypatch.setattr(
        request_forensics,
        "_validation",
        lambda _rid: {"available": False, "reason": "absent", "failure_classes": None},
    )
    monkeypatch.setattr(
        request_forensics,
        "_changed_paths",
        lambda _rid: {"available": False, "reason": "absent", "paths": []},
    )

    code = request_forensics.main(["--request-id", REQUEST_ID])
    payload = _emitted(capsys)

    assert code == 0, payload
    assert payload["state"] == request_log_tail.PRE_PROVIDER_FAILURE_STATE
    assert ORIGINAL_CAUSE in payload["error"]
    assert payload["phase"] == "reviewer_launch_owner"
    assert payload["liveness"]["available"] is True


def test_unknown_request_is_still_not_found(
    logs_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = request_log_tail.main(["--request-id", REQUEST_ID])
    payload = _emitted(capsys)

    assert code == 2
    assert payload["reason"] == "request_not_found"


def test_retry_path_returns_the_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    _write_record(process_dir)
    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)
    manager.process_dir = process_dir
    manager._request_lock = lambda _rid, blocking=True: nullcontext()
    manager._request_events = lambda _rid: []
    monkeypatch.setattr(process_launcher.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(
        process_launcher._launcher_validation,
        "normalized_validation_lane",
        lambda lane: lane,
    )

    result = manager._retry_finalization(REQUEST_ID, "t-nf02606", "worker", None)

    assert result["ok"] is False
    assert result["error"] == "request_failed_pre_provider"
    assert result["reason"].endswith(ORIGINAL_CAUSE)
    assert result["pre_provider_failure"]["release_errors"] == [
        "cleanup_failed:OSError:disk gone"
    ]
    # Without a record the retry path still answers not-found.
    result = manager._retry_finalization("e" * 32, "t-nf02606", "worker", None)
    assert result["error"] == "request_not_found"

    # A real failed launch appended a launch_failed event: the not-retryable
    # refusal carries the durable cause too.
    manager._request_events = lambda _rid: [
        {
            "request_id": REQUEST_ID,
            "task_id": "t-nf02606",
            "runner": "claude_opus-5",
            "adapter_id": "claude_cli",
            "state": "launch_failed",
            "blocked_reason": "truncated",
        }
    ]
    result = manager._retry_finalization(REQUEST_ID, "t-nf02606", "worker", None)
    assert result["error"] == "request_not_retryable_finalization_failure:launch_failed"
    assert result["reason"].endswith(ORIGINAL_CAUSE)
    assert result["pre_provider_failure"]["exception_type"] == "RuntimeError"


# --- the record writer ------------------------------------------------------


def test_record_keeps_first_cause_and_skips_spawned_requests(tmp_path: Path) -> None:
    process_dir = tmp_path / "processes"
    process_dir.mkdir()
    _write_record(process_dir)
    _write_record(process_dir, reason="later_reviewer_owner_reason", overwrite=False)

    record = request_log_tail.load_pre_provider_failure(process_dir, REQUEST_ID)
    assert record is not None and record["reason"].endswith(ORIGINAL_CAUSE)

    spawned = "f" * 32
    (process_dir / f"{spawned}.supervisor.json").write_text("{}", encoding="utf-8")
    _write_record(process_dir, request_id=spawned)
    assert request_log_tail.load_pre_provider_failure(process_dir, spawned) is None


def test_record_writer_never_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "not_a_directory"
    blocker.write_text("", encoding="utf-8")

    error = process_launcher.record_pre_provider_launch_failure(
        blocker,
        request_id=REQUEST_ID,
        task_id="t",
        runner="r",
        topic="x",
        adapter_id="a",
        reason=ORIGINAL_CAUSE,
    )

    assert error.startswith("pre_provider_record_failed:")
    # A malformed id or an absent process directory is not applicable.
    assert process_launcher.record_pre_provider_launch_failure(
        tmp_path, request_id="../escape", task_id="t", runner="r", topic="x",
        adapter_id="a", reason=ORIGINAL_CAUSE,
    ) == ""
    assert process_launcher.record_pre_provider_launch_failure(
        None, request_id=REQUEST_ID, task_id="t", runner="r", topic="x",
        adapter_id="a", reason=ORIGINAL_CAUSE,
    ) == ""
