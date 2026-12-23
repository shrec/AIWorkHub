"""NF-2026-00744: a cancel keeps its initiator and exact mechanical cause.

A manager cancel such as ``token_economy_nonprogress:...`` used to end as
``cancelled:unclassified`` with only ``exit_code=-15``: the reason lived on the
``cancel_requested`` row and the terminal projection dropped it.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher as pl
from aiworkhub import process_launcher_ext21
from aiworkhub import terminal_failure_classification as tfc
from aiworkhub.process_launcher import ProcessManager

_MANAGER_REASON = "token_economy_nonprogress:tokens=1834221:no_delta_turns=6"
_EDITOR_HOST_ERROR = "vscode_lm_request_failed:vscode_lm_request_cancelled:diagnostics={}"


def _finalizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, request_id: str, cancel_row: dict[str, Any],
) -> tuple[ProcessManager, list[dict[str, Any]]]:
    process_dir = tmp_path / "processes"
    process_dir.mkdir(exist_ok=True)
    stdout_path = process_dir / f"{request_id}.stdout.log"
    stderr_path = process_dir / f"{request_id}.stderr.log"
    metadata_path = process_dir / f"{request_id}.request.json"
    status_path = process_dir / f"{request_id}.supervisor-status.json"
    stdout_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")
    # SIGTERM while terminating the exact supervisor surfaces as ``exited``/-15.
    status_path.write_text(json.dumps({"state": "exited", "exit_code": -15}), encoding="utf-8")
    task_id = "NF00744_CANCEL_CAUSE"
    metadata = {
        "request_id": request_id,
        "claim_epoch": 1,
        "task_id": task_id,
        "runner": "worker",
        "topic": "cancel_cause_preserved",
        "adapter_id": "deepseek_vscode_lm",
        "model": "deepseek-v4-pro",
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "supervisor_status_path": str(status_path),
        "workspace": {
            "request_id": request_id,
            "repo": str(tmp_path / "repo"),
            "path": str(tmp_path / "repo" / "worktree"),
            "home": str(tmp_path / "repo" / "home"),
            "allowed_writes": [],
            "parent_baseline": {},
        },
    }
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    manager = ProcessManager(
        repo=tmp_path,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=process_dir,
        isolation_enabled=False,
        show_task=lambda _task_id: {
            "task_id": task_id,
            "status": "processing",
            "worker_status": "claimed",
            "runner": "worker",
            "topic": "cancel_cause_preserved",
            "claimed_by": "worker",
            "claim_epoch": 1,
        },
    )
    manager._append_event({  # noqa: SLF001 - exact finalizer lineage
        "request_id": request_id,
        "task_id": task_id,
        "runner": "worker",
        "topic": "cancel_cause_preserved",
        "adapter_id": "deepseek_vscode_lm",
        "model": "deepseek-v4-pro",
        "state": "cancel_requested",
        "pid": 999999999,
        "pid_start_ticks": 1,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path),
        **cancel_row,
    })
    card_evidence: list[dict[str, Any]] = []

    def _mark_terminal_failure(*_a: Any, **kwargs: Any) -> dict[str, Any]:
        card_evidence.append(dict(kwargs.get("evidence") or {}))
        return {"ok": True, "callback_enqueued": False}

    monkeypatch.setattr(pl, "_requires_bridge_cancellation", lambda _metadata: False)
    monkeypatch.setattr(pl, "DELTA_RETAINING_TERMINAL_STATES", frozenset())
    monkeypatch.setattr(pl, "_provider_auth_failure_from_output", lambda _path: None)
    monkeypatch.setattr(pl.task_engine, "mark_terminal_failure", _mark_terminal_failure)
    monkeypatch.setattr(
        pl.ProcessManager, "_record_usage", lambda self, *_a, **_k: ({}, False, "usage_not_under_test"),
    )
    monkeypatch.setattr(pl.ProcessManager, "_persist_attempt_artifacts", lambda self, *_a, **_k: None)
    return manager, card_evidence


def test_manager_cancel_reason_survives_finalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, card_evidence = _finalizer(
        tmp_path, monkeypatch, request_id="e" * 32,
        cancel_row=process_launcher_ext21.cancel_request_fields(_MANAGER_REASON, "manager"),
    )

    event = manager._finalize_isolated_request("e" * 32)  # noqa: SLF001

    assert event["state"] == "cancelled"
    assert event["cancel_initiator"] == "manager"
    assert event["cancel_reason"] == _MANAGER_REASON
    assert event["cancel_cause"] == "token_economy_nonprogress"
    assert event["error"].startswith("cancelled:token_economy_nonprogress")
    assert "unclassified" not in event["error"]
    # Cancellation still carries no failure verdict of its own.
    assert event["failure_kind"] is None
    assert event["diagnostic"] == ""
    # The card projection carries the same cause, without inference.
    assert card_evidence, "the cancelled outcome must reach the card"
    assert card_evidence[-1]["cancel_initiator"] == "manager"
    assert card_evidence[-1]["cancel_reason"] == _MANAGER_REASON
    assert card_evidence[-1]["cancel_cause"] == "token_economy_nonprogress"


def test_cancel_without_reason_stays_unclassified_and_initiator_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, card_evidence = _finalizer(tmp_path, monkeypatch, request_id="f" * 32, cancel_row={})

    event = manager._finalize_isolated_request("f" * 32)  # noqa: SLF001

    assert event["state"] == "cancelled"
    assert event["cancel_initiator"] == tfc.CANCEL_INITIATOR_UNKNOWN
    assert event["cancel_reason"] == ""
    assert event["cancel_cause"] == "unclassified"
    assert event["error"].startswith("cancelled:unclassified")
    assert card_evidence[-1]["cancel_cause"] == "unclassified"


def test_editor_host_request_cancelled_is_classified() -> None:
    assert tfc.cancel_cause_applies("worker_failed", _EDITOR_HOST_ERROR)
    cause = tfc.cancel_cause(error=_EDITOR_HOST_ERROR)
    assert cause == {
        "cancel_initiator": tfc.CANCEL_INITIATOR_UNKNOWN,
        "cancel_reason": "",
        "cancel_cause": "vscode_lm_request_cancelled",
    }
    # A substring of a longer token is not the editor host's code.
    assert not tfc.cancel_cause_applies("worker_failed", "x_vscode_lm_request_cancelled_y")
    assert not tfc.cancel_cause_applies("worker_failed", "vscode_lm_request_failed:vscode_lm_tool_not_allowed")


def test_editor_host_cancel_reaches_terminal_fields_without_cancel_row() -> None:
    class _Manager:
        def _request_events(self, _request_id: str) -> list[dict[str, Any]]:
            return [{"state": "running"}]

    fields = process_launcher_ext21.terminal_cancel_cause(_Manager(), "r", "worker_failed", _EDITOR_HOST_ERROR)
    assert fields["cancel_cause"] == "vscode_lm_request_cancelled"
    assert fields["cancel_initiator"] == tfc.CANCEL_INITIATOR_UNKNOWN
    # A worker_failed terminal keeps its own error; only a cancelled one is re-labelled.
    merged = process_launcher_ext21.cancel_event_fields(_Manager(), "r", "worker_failed", _EDITOR_HOST_ERROR, 1)
    assert "error" not in merged
    assert merged["cancel_cause"] == "vscode_lm_request_cancelled"
    assert process_launcher_ext21.terminal_cancel_cause(_Manager(), "r", "exited", "") == {}
    assert process_launcher_ext21.cancel_event_fields(_Manager(), "r", "exited", "", 0) == {}


@pytest.mark.parametrize("initiator", tfc.CANCEL_INITIATORS)
def test_declared_initiators_are_preserved(initiator: str) -> None:
    fields = process_launcher_ext21.cancel_request_fields("owner_cancelled", initiator.upper())
    assert fields["cancel_initiator"] is initiator
    assert fields["reason"] == "owner_cancelled"
    assert fields["cancel_cause"] == "owner_cancelled"


@pytest.mark.parametrize("value", [None, "", "operator", "manager ", "managers", 7])
def test_unknown_initiator_is_never_invented(value: object) -> None:
    expected = "manager" if value == "manager " else tfc.CANCEL_INITIATOR_UNKNOWN
    assert tfc.cancel_initiator(value) == expected


def test_reason_without_identifier_head_is_unclassified_and_bounded() -> None:
    cause = tfc.cancel_cause(initiator="user", reason="Stop! " + "x" * 500)
    assert cause["cancel_cause"] == "unclassified"
    assert len(cause["cancel_reason"]) == tfc.MAX_CANCEL_REASON_CHARS
    assert tfc.cancelled_terminal_error(cause, exit_code=-15) is None
    assert tfc.cancelled_terminal_error(
        {"cancel_cause": "token_economy_nonprogress"}, exit_code=-15,
    ) == "cancelled:token_economy_nonprogress:exit_code=-15"


def test_cancel_accepts_an_explicit_initiator() -> None:
    parameter = inspect.signature(ProcessManager.cancel).parameters["initiator"]
    assert parameter.default == tfc.CANCEL_INITIATOR_UNKNOWN


@pytest.mark.parametrize("reason", ["sk_live_abc123:x", "ghp_deadbeef", "Bearer sk-abc", "token_economy"])
def test_unregistered_reason_head_never_reaches_error(reason: str) -> None:
    cause = tfc.cancel_cause(initiator="manager", reason=reason)
    assert cause["cancel_cause"] == "unclassified"
    assert cause["cancel_reason"] == reason
    assert tfc.cancelled_terminal_error(cause, exit_code=-15) is None
    # A forged cause value is re-recognised, never copied.
    assert tfc.cancelled_terminal_error({"cancel_cause": "sk_live_abc123"}, exit_code=-15) is None


def test_zero_delta_enforce_reason_is_a_registered_cause() -> None:
    from aiworkhub import launch_zero_delta

    assert launch_zero_delta.ZERO_DELTA_ENFORCE_REASON in tfc.CANCEL_CAUSE_CODES
    assert "vscode_lm_request_cancelled" in tfc.CANCEL_CAUSE_CODES
    cause = tfc.cancel_cause(reason=launch_zero_delta.ZERO_DELTA_ENFORCE_REASON)
    assert cause["cancel_cause"] == launch_zero_delta.ZERO_DELTA_ENFORCE_REASON
    assert set(cause) == set(tfc.CANCEL_CAUSE_FIELDS)
