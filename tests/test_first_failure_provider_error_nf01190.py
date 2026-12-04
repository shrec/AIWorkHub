"""NF-2026-01190: first_failure names a provider error instead of unknown/''."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import mcp_summary_folds  # noqa: E402
from aiworkhub import process_launcher_provider_failures as plf  # noqa: E402
from aiworkhub import terminal_failure_classification as tfc  # noqa: E402

_OAUTH_CODE = "oauth_not_allowed_for_organization"
_FAKE_KEY = "sk-ant-api03-Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNbVcXz"

# The measured claude_cli stream-json terminal envelope (usage trimmed).
_CLAUDE_403_RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": True,
    "terminal_reason": "api_error",
    "api_error_status": 403,
    "error": _OAUTH_CODE,
    "result": (
        "API Error: 403 OAuth authentication is currently not allowed for this "
        "organization."
    ),
    "session_id": "sess-1",
    "usage": {"input_tokens": 0, "output_tokens": 0, "padding": "u" * 6000},
}

# The measured vscode_lm worker envelope.
_VSCODE_LM_RESULT = {
    "type": "result",
    "subtype": "error",
    "is_error": True,
    "error": "vscode_lm_request_failed:DeepSeek API key is not configured",
}


def _streams(tmp_path: Path, *events: dict, stderr: str = "") -> tuple[Path, Path]:
    stdout = tmp_path / "stdout.jsonl"
    stdout.write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    err = tmp_path / "stderr.log"
    err.write_text(stderr, encoding="utf-8")
    return stdout, err


def _summary_from_streams(tmp_path: Path, state: str, *events: dict) -> dict:
    stdout, stderr = _streams(tmp_path, {"type": "system", "subtype": "init"}, *events)
    sealed = plf._provider_auth_failure_from_output(stdout)
    summary = tfc.provider_error_summary(
        state=state, sealed_failure=sealed, stdout_path=stdout, stderr_path=stderr,
    )
    assert summary is not None
    return summary


def test_stored_403_oauth_provider_error_is_typed_auth_with_tail() -> None:
    card = {"terminal_failure": {
        "substatus": "launch_failed", "category": "unknown", "reason": "launch_failed",
        "evidence": {
            "failure_class": "unknown",
            "provider_error": {
                "http_status": 403,
                "error_code": _OAUTH_CODE,
                "message": "API Error: 403 OAuth authentication is not allowed",
            },
        },
    }}
    first = mcp_summary_folds.first_failure_from_status({"validation": []}, card)
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert first["tail_source"] == "provider_error"
    assert "403" in first["tail"] and _OAUTH_CODE in first["tail"]
    assert "class=provider_auth" in first["tail"] and "OAuth" not in first["tail"]
    assert first["index"] is None


def test_launch_failed_event_provider_error_is_folded_without_terminal_record() -> None:
    event = {
        "state": "launch_failed",
        "validation": [],
        "provider_error": {"http_status": 403, "error_code": _OAUTH_CODE, "message": "denied",
                           "failure_class": tfc.PROVIDER_FAILURE_AUTH},
    }
    first = mcp_summary_folds.first_failure_from_status(event, {"task_id": "T"})
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert first["tail"] == f"provider_error http_status=403 code={_OAUTH_CODE} class=provider_auth"
    assert "denied" not in first["tail"]
    # No stored provider error and no terminal record: still no first_failure.
    assert mcp_summary_folds.first_failure_from_status({"validation": []}, {}) is None


def test_vscode_lm_api_key_not_configured_is_provider_config(tmp_path: Path) -> None:
    summary = _summary_from_streams(tmp_path, "worker_failed", _VSCODE_LM_RESULT)
    assert summary["failure_class"] == tfc.PROVIDER_FAILURE_CONFIG
    assert summary["error_code"] == "vscode_lm_request_failed"
    assert "message" not in summary
    assert "DeepSeek" not in json.dumps(summary)
    card = {"terminal_failure": {
        "substatus": "worker_failed",
        "evidence": {"failure_class": "unknown", "exit_code": 1, "provider_error": summary},
    }}
    first = mcp_summary_folds.first_failure_from_status({"validation": []}, card)
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_CONFIG
    assert first["tail"] == "provider_error code=vscode_lm_request_failed class=provider_config"
    assert first["tail_source"] == "provider_error"
    assert first["exit_code"] == 1


def test_terminal_writer_stores_provider_error_from_stream_json_result(tmp_path: Path) -> None:
    summary = _summary_from_streams(tmp_path, "launch_failed", _CLAUDE_403_RESULT)
    assert summary["schema_id"] == tfc.PROVIDER_ERROR_SUMMARY_SCHEMA
    assert summary["http_status"] == 403
    assert summary["error_code"] == _OAUTH_CODE
    assert summary["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert summary["source"] in {"sealed", "stream"}
    # Free-form provider text is never persisted: the stream ``result`` string
    # is read only to type the failure.
    assert "message" not in summary
    assert _CLAUDE_403_RESULT["result"] not in json.dumps(summary)
    assert "OAuth authentication" not in json.dumps(summary)
    # Never sealed: a route circuit must not trust this summary.
    assert "sealed" not in summary and "owner" not in summary
    first = mcp_summary_folds.first_failure_from_status(
        {"validation": [], "provider_error": summary}, {"terminal_failure": {
            "substatus": "launch_failed", "evidence": {}}},
    )
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert first["tail"] == f"provider_error http_status=403 code={_OAUTH_CODE} class=provider_auth"
    assert "OAuth authentication" not in json.dumps(first)


def test_non_provider_states_and_clean_streams_store_nothing(tmp_path: Path) -> None:
    stdout, stderr = _streams(tmp_path, _CLAUDE_403_RESULT)
    assert tfc.provider_error_summary(
        state="exited", stdout_path=stdout, stderr_path=stderr,
    ) is None
    clean, clean_err = _streams(tmp_path, {"type": "result", "is_error": False, "result": "ok"})
    assert tfc.provider_error_summary(
        state="worker_failed", stdout_path=clean, stderr_path=clean_err,
    ) is None


def test_no_token_or_key_value_is_ever_stored(tmp_path: Path) -> None:
    leaky = dict(
        _CLAUDE_403_RESULT,
        result=f"API Error: 401 invalid x-api-key {_FAKE_KEY} Authorization: Bearer abc.def.ghi",
        api_error_status=401,
        error="authentication_failed",
    )
    summary = _summary_from_streams(tmp_path, "launch_failed", leaky)
    stored = json.dumps(summary)
    assert _FAKE_KEY not in stored
    assert "abc.def.ghi" not in stored
    assert summary["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    tail = mcp_summary_folds.first_failure_from_status(
        {"validation": []}, {"terminal_failure": {"evidence": {"provider_error": summary}}},
    )["tail"]
    assert _FAKE_KEY not in tail


def test_provider_failure_class_vocabulary() -> None:
    assert tfc.provider_failure_class(429, "rate_limit_error", "") == tfc.PROVIDER_FAILURE_QUOTA
    assert tfc.provider_failure_class(402, "", "") == tfc.PROVIDER_FAILURE_QUOTA
    assert tfc.provider_failure_class(None, "", "session limit reached") == tfc.PROVIDER_FAILURE_QUOTA
    assert tfc.provider_failure_class(401, "", "") == tfc.PROVIDER_FAILURE_AUTH
    assert tfc.provider_failure_class(None, "oauth_token_expired", "") == tfc.PROVIDER_FAILURE_AUTH
    assert tfc.provider_failure_class(None, "", "API key is not configured") == tfc.PROVIDER_FAILURE_CONFIG
    assert tfc.provider_failure_class(500, "overloaded_error", "busy") == tfc.PROVIDER_FAILURE_ERROR


def test_sealed_route_error_shape_is_folded() -> None:
    sealed = {"schema_id": "aiworkhub.provider_route_error.v1", "owner": "provider",
              "sealed": True, "code": "insufficient_balance", "http_status": 402,
              "detail": "Insufficient Balance"}
    card = {"terminal_failure": {"substatus": "worker_failed",
                                 "evidence": {"failure_class": "credential", "provider_error": sealed}}}
    first = mcp_summary_folds.first_failure_from_status({"validation": []}, card)
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_QUOTA
    assert first["tail"] == (
        "provider_error http_status=402 code=insufficient_balance class=provider_quota"
    )
    # The sealed record's free-form ``detail`` is never read into the summary.
    assert "Insufficient Balance" not in json.dumps(first)


def test_validation_row_first_failure_is_unchanged() -> None:
    rows = [{"command": "pytest -q a", "returncode": 1, "failure_class": "test_failed",
             "timed_out": False, "stderr_tail": "E boom\n1 failed"}]
    expected = {"command": "pytest -q a", "index": 0, "exit_code": 1,
                "failure_class": "test_failed", "tail": "E boom\n1 failed",
                "tail_source": "stderr", "timed_out": False}
    plain = mcp_summary_folds.first_failure_from_status({"validation": rows}, {})
    provider = {"http_status": 403, "error_code": _OAUTH_CODE, "message": "denied"}
    with_provider = mcp_summary_folds.first_failure_from_status(
        {"validation": copy.deepcopy(rows), "provider_error": provider},
        {"terminal_failure": {"evidence": {"provider_error": provider}}},
    )
    assert plain == expected
    assert with_provider == expected
    assert json.dumps(plain, sort_keys=True) == json.dumps(with_provider, sort_keys=True)


def test_stream_tail_still_wins_over_provider_text() -> None:
    card = {"terminal_failure": {
        "substatus": "worker_failed",
        "evidence": {"stdout_tail": "worker said no",
                     "provider_error": {"http_status": 500, "error_code": "api_error"}},
    }}
    first = mcp_summary_folds.first_failure_from_status({"validation": []}, card)
    assert first["tail"] == "worker said no"
    assert first["tail_source"] == "stdout"
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_ERROR


def test_recovered_retry_is_not_the_terminal_cause(tmp_path: Path) -> None:
    retry = {"type": "system", "subtype": "api_retry", "error_status": 529,
             "error": "overloaded_error"}
    stdout, stderr = _streams(tmp_path, retry, {"type": "result", "is_error": False, "result": "done"})
    assert tfc.provider_error_summary(
        state="worker_failed", stdout_path=stdout, stderr_path=stderr,
    ) is None


def test_fieldless_error_result_clears_an_earlier_retry(tmp_path: Path) -> None:
    retry = {"type": "system", "subtype": "api_retry", "error_status": 529,
             "error": "overloaded_error"}
    max_turns = {"type": "result", "subtype": "error_max_turns", "is_error": True}
    stdout, stderr = _streams(tmp_path, retry, max_turns)
    assert tfc.provider_error_summary(
        state="worker_failed", stdout_path=stdout, stderr_path=stderr,
    ) is None


def test_free_text_only_envelope_stores_nothing(tmp_path: Path) -> None:
    stdout, stderr = _streams(tmp_path, {"type": "error", "message": "session limit reached"})
    assert tfc.provider_error_summary(
        state="worker_failed", stdout_path=stdout, stderr_path=stderr,
    ) is None


def test_lone_word_string_error_is_never_stored_as_a_code(tmp_path: Path) -> None:
    leaky = {"type": "result", "is_error": True, "api_error_status": 401,
             "error": "hunter2: invalid password"}
    summary = _summary_from_streams(tmp_path, "launch_failed", leaky)
    assert summary["error_code"] == ""
    assert summary["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert "hunter2" not in json.dumps(summary)


def test_provider_error_record_is_the_one_mergeable_launcher_call(tmp_path: Path) -> None:
    stdout, stderr = _streams(tmp_path, _CLAUDE_403_RESULT)
    record = tfc.provider_error_record(
        state="launch_failed", sealed_failure="not-a-mapping",
        stdout_path=stdout, stderr_path=stderr,
    )
    assert set(record) == {"provider_error"}
    assert record["provider_error"]["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert _CLAUDE_403_RESULT["result"] not in json.dumps(record)
    assert tfc.provider_error_record(
        state="exited", sealed_failure=None, stdout_path=stdout, stderr_path=stderr,
    ) == {}


def test_agent_task_status_launch_failed_carries_provider_first_failure(
    monkeypatch, tmp_path: Path,
) -> None:
    from aiworkhub import server

    summary = _summary_from_streams(tmp_path, "launch_failed", _CLAUDE_403_RESULT)
    payload = {
        "ok": True, "request_id": "req-1", "task_id": "T-1", "state": "launch_failed",
        "task_card": {"task_id": "T-1", "title": "t", "status": "blocked",
                      "worker_status": "launch_failed"},
        "latest_event": {"event": "launch_failed", "state": "launch_failed",
                         "validation": [], "provider_error": summary},
    }

    class FakeManager:
        def status(self, request_id: str) -> dict:
            return copy.deepcopy(payload)

    monkeypatch.setattr(server.process_launcher, "default_manager", lambda: FakeManager())
    first = server.aiworkhub_agent_task_status("req-1", detail="summary")["first_failure"]
    assert first["failure_class"] == tfc.PROVIDER_FAILURE_AUTH
    assert first["tail_source"] == "provider_error"
    assert "http_status=403" in first["tail"] and _OAUTH_CODE in first["tail"]
