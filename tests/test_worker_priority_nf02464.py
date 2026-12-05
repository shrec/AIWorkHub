"""NF-2026-02464: the agent lane keeps normal priority; a failed worker MCP wins over no-effect.

Under concurrent claude_cli launches the below-normal class inherited by the provider CLI
and its stdio worker MCP server starved the MCP connect handshake, the model finished with
no edits, and finalization recorded ``provider_no_effect`` for what was infrastructure.
Every test is a pure unit call (fake request objects, a ``tmp_path`` stream), so none starts
a process and all of them run on any OS.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import terminal_failure_classification as tfc
from aiworkhub import windows_appcontainer as wac


def _request(*, agent_shell: bool, create_no_window: bool = True, environment=None) -> Any:
    return SimpleNamespace(
        agent_shell=agent_shell,
        create_no_window=create_no_window,
        environment=environment,
    )


@pytest.mark.parametrize("create_no_window", [True, False])
@pytest.mark.parametrize("environment", [None, {"A": "b"}])
def test_validation_lane_is_below_normal_and_agent_lane_is_not(create_no_window, environment):
    validation = wac._creation_flags(
        _request(agent_shell=False, create_no_window=create_no_window, environment=environment)
    )
    agent = wac._creation_flags(
        _request(agent_shell=True, create_no_window=create_no_window, environment=environment)
    )

    assert validation & wac.BELOW_NORMAL_PRIORITY_CLASS
    assert not agent & wac.BELOW_NORMAL_PRIORITY_CLASS
    # Only the priority bit differs between the lanes.
    assert validation & ~wac.BELOW_NORMAL_PRIORITY_CLASS == agent
    for flags in (validation, agent):
        assert flags & wac.EXTENDED_STARTUPINFO_PRESENT
        assert flags & wac.CREATE_SUSPENDED
        assert bool(flags & wac.CREATE_NO_WINDOW) is create_no_window
        assert bool(flags & wac.CREATE_UNICODE_ENVIRONMENT) is (environment is not None)


def test_appcontainer_request_defaults_to_the_agent_lane():
    request = wac.AppContainerRequest(argv=["x"], repo_id="repo", worker_kind="claude_cli")

    assert request.agent_shell is True
    assert not wac._creation_flags(request) & wac.BELOW_NORMAL_PRIORITY_CLASS


def _stream(tmp_path: Path, *, server_status: str) -> Path:
    events = [
        {
            "type": "system",
            "subtype": "init",
            "mcp_servers": [{"name": "aiworkhub_worker_ai_tools", "status": server_status}],
        },
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": "Done."},
    ]
    path = tmp_path / f"stdout_{server_status}.log"
    path.write_text("\n".join(json.dumps(event) for event in events) + "\n", encoding="utf-8")
    return path


def test_failed_worker_mcp_beats_provider_no_effect_despite_success_result(tmp_path):
    reason = tfc.no_effect_failure_reason(_stream(tmp_path, server_status="failed"))

    assert reason == tfc.WORKER_MCP_CONNECT_FAILED == "worker_mcp_connect_failed"


def test_connected_worker_mcp_still_yields_provider_no_effect(tmp_path):
    reason = tfc.no_effect_failure_reason(_stream(tmp_path, server_status="connected"))

    assert reason == tfc.PROVIDER_NO_EFFECT


@pytest.mark.parametrize("name", [None, "missing.log"])
def test_unreadable_stream_stays_provider_no_effect(tmp_path, name):
    stdout = None if name is None else tmp_path / name

    assert tfc.no_effect_failure_reason(stdout) == tfc.PROVIDER_NO_EFFECT


def test_failed_worker_mcp_after_an_edit_is_not_reported_as_connect_failure(tmp_path):
    edit = {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]},
    }
    path = _stream(tmp_path, server_status="failed")
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(edit) + "\n", encoding="utf-8")

    assert tfc.no_effect_failure_reason(path) == tfc.PROVIDER_NO_EFFECT


def _read_result(path: Path) -> dict[str, Any]:
    return {"result": "Done."}


def test_finding_reclassifies_no_effect_to_connect_failed_despite_success_result(tmp_path):
    stdout = _stream(tmp_path, server_status="failed")

    error, final_text = tfc.provider_no_effect_finding(
        tfc.PROVIDER_NO_EFFECT, 0, stdout, _read_result
    )

    assert (error, final_text) == (tfc.WORKER_MCP_CONNECT_FAILED, "")


def test_finding_with_clean_init_keeps_the_no_effect_finding_path(tmp_path):
    stdout = _stream(tmp_path, server_status="connected")

    error, final_text = tfc.provider_no_effect_finding(
        tfc.PROVIDER_NO_EFFECT, 0, stdout, _read_result
    )

    assert error.startswith(tfc.PROVIDER_NO_EFFECT)
    assert error != tfc.WORKER_MCP_CONNECT_FAILED
    assert final_text == "Done."


def test_finding_leaves_other_errors_alone(tmp_path):
    stdout = _stream(tmp_path, server_status="failed")

    assert tfc.provider_no_effect_finding("other_error", 0, stdout, _read_result) == (
        "other_error",
        "",
    )


def test_no_effect_raise_still_lands_on_worker_failed_and_connect_failed_is_transient():
    exc = process_launcher.WorkspaceError(tfc.PROVIDER_NO_EFFECT)

    assert process_launcher._terminal_state_for_workspace_error(exc) == "worker_failed"
    error = tfc.WORKER_MCP_CONNECT_FAILED
    reason = tfc.workspace_error_reason(error)
    assert reason is not None and reason.render() == "worker_mcp_connect_failed"
    assert tfc.disposition_for_reason(error) == tfc.FAILURE_CLASS_TRANSIENT
    assert tfc.WORKER_MCP_CONNECT_FAILED not in tfc.unclassified_reason_constants()


def test_connect_failed_stream_is_transient_through_the_path_disposition(tmp_path):
    disposition = tfc.failure_disposition_from_paths(
        state="worker_failed",
        error=tfc.WORKER_MCP_CONNECT_FAILED,
        stdout_path=_stream(tmp_path, server_status="failed"),
    )

    assert disposition["failure_class"] == tfc.FAILURE_CLASS_TRANSIENT
