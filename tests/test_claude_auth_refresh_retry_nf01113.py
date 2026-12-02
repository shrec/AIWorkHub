"""NF-2026-01113: a claude_cli terminal on claude_subscription_session_refresh_required.

Hosted report 2026-12-02: a ``claude_cli`` card went terminal with
``claude_subscription_session_refresh_required`` and needed a manual
``aiworkhub_task_retry_terminal``.  ``ProcessManager._retry_claude_auth_refresh``
had five exits that returned ``None`` without saying why, so nobody could tell
which one stopped the automatic refresh.

CARD EVIDENCE -- which exit skipped the retry for the hosted failure shape:

* The hosted shape is the mid-run subscription expiry the CLI really emits: a
  provider-owned assistant API-error event carrying ``error=authentication_
  failed`` and a session id, followed by a result whose ``api_error_status`` is
  ``null`` (http_status 0, not 401).  Driven through the real detector below,
  the retry's classifier ACCEPTS it, so the ``classify_runtime_auth_failure is
  None`` exit was not the one: the finalizer's label and the retry's classifier
  share one predicate fed one projection
  (``claude_auth.runtime_auth_failure_inputs``), and a shape that earns the
  label is a shape the retry recognises (pinned for a whole shape matrix).
* With the classifier passed, the exits a labelled ``claude_cli`` terminal can
  still reach are ``retry_budget_exhausted`` (the relaunch itself failed again),
  ``worker_argv_missing``/``worker_cwd_missing``, and ``host_auth_not_launchable``.
  The one reproduced here for the hosted shape is
  ``host_auth_not_launchable:<cause>``: ``refresh_subscription_session_for_retry``
  runs the bare ``claude auth status`` probe with no transient grace, so a
  probe that times out on a loaded host (measured 8.7 s) or reports no login is
  not launchable and the retry stops there.  It now records
  ``claude_auth_retry_skipped=host_auth_not_launchable:<cause>``.

Every exit now records ``claude_auth_retry_skipped=<reason>`` on the request
metadata (on disk and in the finalizer's dict, from which the terminal event is
stamped), and the budget stays one automatic refresh per request.
"""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import claude_auth, process_launcher, worker_workspace  # noqa: E402

_SESSION = "session-hosted-nf01113"

# The hosted mid-run subscription expiry, provider-owned fields only: the code
# and session ride the assistant API-error event; the result carries prose and
# a null status (NF-2026-01685's measured stream).
_HOSTED_STREAM = (
    {
        "type": "assistant",
        "is_api_error_message": True,
        "error": "authentication_failed",
        "session_id": _SESSION,
        "message": {"content": [{"type": "text", "text": "API Error"}]},
    },
    {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": None,
        "result": "API Error: OAuth token has expired",
        "session_id": _SESSION,
    },
)

_SKIP_KEY = claude_auth.RETRY_SKIPPED_KEY
assert _SKIP_KEY == "claude_auth_retry_skipped"


def _hosted_failure(tmp_path: Path) -> dict[str, Any]:
    stdout = tmp_path / "hosted.stdout.jsonl"
    stdout.write_text(
        "".join(json.dumps(event) + "\n" for event in _HOSTED_STREAM), encoding="utf-8"
    )
    failure = process_launcher._provider_auth_failure_from_output(stdout)
    assert failure is not None, "the real detector must place the hosted shape"
    return failure


@pytest.fixture
def isolated_circuit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Never touch the host's persisted Claude auth circuit or caches."""
    monkeypatch.setenv(
        "AIWORKHUB_CLAUDE_AUTH_STATE_FILE", str(tmp_path / "claude_auth_failure.json")
    )
    monkeypatch.setattr(claude_auth, "_runtime_failures", {})
    monkeypatch.setattr(claude_auth, "_cache", {})


def _metadata(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "task_id": "needfix-NF-2026-01113",
        "runner": "claude_opus-5",
        "topic": "needfix_conversion",
        "adapter_id": "claude_cli",
        "worker_argv": ["claude", "-p", "--output-format", "stream-json"],
        "worker_cwd": str(tmp_path),
    }
    metadata.update(overrides)
    return metadata


def _retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    metadata: dict[str, Any],
    failure: dict[str, Any],
    *,
    host_auth: dict[str, Any],
) -> tuple[dict[str, Any] | None, Path, list[str]]:
    refresh_calls: list[str] = []

    def refresh() -> dict[str, Any]:
        refresh_calls.append("host")
        return host_auth

    def forbidden_projection(_home: Any) -> dict[str, Any]:
        raise AssertionError("a skipped retry must not project credentials")

    monkeypatch.setattr(
        process_launcher.claude_auth, "refresh_subscription_session_for_retry", refresh
    )
    monkeypatch.setattr(
        worker_workspace, "refresh_claude_credential_projection", forbidden_projection
    )
    metadata_path = tmp_path / "request.json"
    manager = object.__new__(process_launcher.ProcessManager)
    event = manager._retry_claude_auth_refresh(
        request_id="r" * 32,
        metadata_path=metadata_path,
        metadata=metadata,
        workspace=SimpleNamespace(home=tmp_path),
        provider_launch_failure=failure,
    )
    return event, metadata_path, refresh_calls


def _assert_skipped(
    event: Any, metadata: dict[str, Any], metadata_path: Path, reason: str
) -> None:
    assert event is None
    assert metadata[_SKIP_KEY] == reason
    assert json.loads(metadata_path.read_text(encoding="utf-8"))[_SKIP_KEY] == reason
    assert claude_auth.retry_skip_stamp(metadata) == {_SKIP_KEY: reason}


def test_nf01113_hosted_shape_passes_the_classifier_and_names_the_exit_that_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, isolated_circuit: None
) -> None:
    failure = _hosted_failure(tmp_path)
    # The hosted shape is status-less (0), not 401 -- and it is still recognised.
    assert failure["http_status"] == 0
    inputs = claude_auth.runtime_auth_failure_inputs(failure)
    classified = claude_auth.classify_runtime_auth_failure(**inputs)
    assert classified is not None and classified["http_status"] == 0
    # The finalizer labels the terminal through the SAME predicate and inputs.
    assert claude_auth.record_runtime_auth_failure(sys.executable, **inputs) is True
    assert (
        claude_auth.RUNTIME_AUTH_FAILURE_REASON
        == "claude_subscription_session_refresh_required"
    )

    # The exit the hosted shape reaches, measured on the REAL refresh path: the
    # host ``claude auth status`` probe times out on every bounded attempt, so
    # ``refresh_subscription_session_for_retry`` is not launchable.
    probes: list[list[str]] = []

    def timed_out(argv: list[str], **kwargs: Any) -> Any:
        probes.append(list(argv))
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0.0)

    def forbidden_projection(_home: Any) -> dict[str, Any]:
        raise AssertionError("a skipped retry must not project credentials")

    monkeypatch.setattr(claude_auth.shutil, "which", lambda _name: sys.executable)
    monkeypatch.setattr(claude_auth.subprocess, "run", timed_out)
    monkeypatch.setattr(claude_auth.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        worker_workspace, "refresh_claude_credential_projection", forbidden_projection
    )
    metadata = _metadata(tmp_path)
    metadata_path = tmp_path / "request.json"
    manager = object.__new__(process_launcher.ProcessManager)
    event = manager._retry_claude_auth_refresh(
        request_id="r" * 32,
        metadata_path=metadata_path,
        metadata=metadata,
        workspace=SimpleNamespace(home=tmp_path),
        provider_launch_failure=failure,
    )
    _assert_skipped(
        event, metadata, metadata_path,
        "host_auth_not_launchable:claude_auth_status_transient:TimeoutExpired",
    )
    assert probes and all(argv[1:] == ["auth", "status", "--json"] for argv in probes)
    assert "claude_auth_retry_count" not in metadata, "a skip spends no retry budget"

    # The same stamp survives into the terminal ledger row the finalizer writes.
    ledger = process_launcher.ProcessManager(
        repo=tmp_path, process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
    )
    row = ledger._retention_event(
        {"request_id": "r" * 32, "state": "launch_failed",
         **claude_auth.retry_skip_stamp(metadata)},
        disposition="retained_in_place",
    )
    assert row[_SKIP_KEY] == metadata[_SKIP_KEY]


_AUTH_401 = {"http_status": 401, "error_code": "authentication_failed", "session_id": "s"}


@pytest.mark.parametrize(
    ("overrides", "failure", "host_auth", "reason", "refreshed"),
    [
        pytest.param(
            {"adapter_id": "codex_cli"}, _AUTH_401, {"launchable": True},
            "adapter_not_claude_cli", False, id="adapter",
        ),
        pytest.param(
            {"claude_auth_retry_count": 1}, _AUTH_401, {"launchable": True},
            "retry_budget_exhausted", False, id="budget",
        ),
        pytest.param(
            {}, {"http_status": 429, "error_code": "rate_limit", "session_id": "s"},
            {"launchable": True},
            "not_subscription_session_failure", False, id="not-auth",
        ),
        pytest.param(
            {"worker_argv": None},
            {"http_status": 0, "error_code": "authentication_failed", "session_id": "s"},
            {"launchable": True},
            "worker_argv_missing", False, id="argv",
        ),
        pytest.param(
            {"worker_cwd": "  "}, _AUTH_401, {"launchable": True},
            "worker_cwd_missing", False, id="cwd",
        ),
        pytest.param(
            {}, _AUTH_401,
            {"launchable": False, "blocker_reason": "claude_authentication_required"},
            "host_auth_not_launchable:claude_authentication_required", True,
            id="host-auth",
        ),
        pytest.param(
            {}, _AUTH_401,
            {"launchable": False, "blocker_reason": "token=secret value/../"},
            "host_auth_not_launchable:unknown", True,
            id="host-auth-untrusted-detail-never-copied",
        ),
    ],
)
def test_nf01113_every_skipped_retry_names_its_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    overrides: dict[str, Any],
    failure: dict[str, Any],
    host_auth: dict[str, Any],
    reason: str,
    refreshed: bool,
) -> None:
    metadata = _metadata(tmp_path, **overrides)
    event, metadata_path, refresh_calls = _retry(
        monkeypatch, tmp_path, metadata, dict(failure), host_auth=host_auth
    )
    _assert_skipped(event, metadata, metadata_path, reason)
    assert refresh_calls == (["host"] if refreshed else [])


@pytest.mark.parametrize(
    ("http_status", "error_code", "session_id"),
    [
        (401, "authentication_failed", "s"),
        (0, "authentication_failed", "s"),
        (403, "authentication_failed", "s"),
        (401, "unauthorized", "s"),
        (401, "invalid_api_key", "s"),
        (401, "authentication_failed", ""),
        (None, "authentication_failed", "s"),
        ("401", "authentication_failed", "s"),
        (True, "authentication_failed", "s"),
        (429, "rate_limit", "s"),
    ],
)
def test_nf01113_label_and_retry_classifier_are_one_predicate(
    isolated_circuit: None, http_status: object, error_code: object, session_id: object
) -> None:
    """A shape earns the label exactly when the retry recognises it."""
    inputs = claude_auth.runtime_auth_failure_inputs(
        {"http_status": http_status, "error_code": error_code, "session_id": session_id}
    )
    recognised = claude_auth.classify_runtime_auth_failure(**inputs) is not None
    labelled = claude_auth.record_runtime_auth_failure(sys.executable, **inputs)
    assert labelled is recognised


def test_nf01113_label_retry_and_terminal_event_share_their_owners() -> None:
    """Both call sites feed one projection; the terminal event carries the skip."""
    retry_source = inspect.getsource(
        process_launcher.ProcessManager._retry_claude_auth_refresh
    )
    assert "claude_auth.retry_preconditions(metadata, provider_launch_failure)" in retry_source
    preconditions = inspect.getsource(claude_auth.retry_preconditions)
    assert "classify_runtime_auth_failure(**runtime_auth_failure_inputs(failure))" in preconditions
    manager_source = inspect.getsource(process_launcher.ProcessManager)
    # The finalizer's label is the only other caller of the shared projection.
    assert manager_source.count("claude_auth.runtime_auth_failure_inputs(") == 1
    assert "**claude_auth.retry_skip_stamp(metadata)" in manager_source
    assert claude_auth.retry_skip_stamp({}) == {}


def test_nf01113_skip_metadata_write_failure_is_named_not_swallowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def failing_write(_path: Any, _data: Any) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(process_launcher, "write_json_0600", failing_write)
    metadata = _metadata(tmp_path, claude_auth_retry_count=1)
    manager = object.__new__(process_launcher.ProcessManager)
    assert manager._retry_claude_auth_refresh(
        request_id="r" * 32,
        metadata_path=tmp_path / "request.json",
        metadata=metadata,
        workspace=SimpleNamespace(home=tmp_path),
        provider_launch_failure={},
    ) is None
    assert claude_auth.retry_skip_stamp(metadata) == {
        _SKIP_KEY: "retry_budget_exhausted",
        "claude_auth_retry_skip_persist_error": "PermissionError",
    }
