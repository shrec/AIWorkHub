"""NF-2026-01183: a passed-through CLAUDE_CODE_OAUTH_TOKEN the provider rejects.

The defect: the host env token was passed through to every ``claude_cli``
worker, the provider refused it (403 ``oauth_not_allowed_for_organization``)
while the host's own login was valid, every launch failed the same way and
route health / workforce rank kept offering the lane.

These tests drive the real detector, the real ``claude_auth`` classifier, the
real one-shot relaunch and the real readiness gate and prove: the 403 with the
token present is typed ``claude_env_oauth_token_rejected`` (and is not without
it), the relaunch drops the passthrough exactly once, a second failure is
terminal with the typed reason, and the lane closes on a token DIGEST -- the
token value is never stored, logged or echoed.
"""

from __future__ import annotations

# This file relies on the shared nf01159 _Manager seam (NF-2026-02975).

import hashlib
import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    claude_auth,
    process_launcher,
    terminal_failure_classification,
    worker_workspace,
)
from test_claude_auth_relaunch_nf01354 import (  # noqa: E402
    _metadata,
    _refreshable,
    _retry,
)
from test_claude_cli_prompt_delivery_nf01159 import (  # noqa: E402
    _PROMPT,
    _harness,
    _launch,
)

_TOKEN = "sk-ant-oat01-NF01183-SENTINEL-never-stored"
_DIGEST = hashlib.sha256(_TOKEN.encode("utf-8")).hexdigest()[
    : claude_auth.ENV_OAUTH_TOKEN_DIGEST_CHARS
]

# The provider-owned JSONL shape ``claude -p --output-format stream-json`` emits
# when the organisation refuses the env OAuth token.
_ENV_403 = {
    "type": "result",
    "is_error": True,
    "terminal_reason": "api_error",
    "api_error_status": 403,
    "error": "oauth_not_allowed_for_organization",
    "session_id": "session-nf01183",
}

_FAILURE_403 = {
    "http_status": 403,
    "error_code": "oauth_not_allowed_for_organization",
    "session_id": "session-nf01183",
}


@pytest.fixture(autouse=True)
def _isolated_auth_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    state = tmp_path / "auth-state" / "claude_auth_failure.json"
    monkeypatch.setenv("AIWORKHUB_CLAUDE_AUTH_STATE_FILE", str(state))
    monkeypatch.delenv(claude_auth.ENV_OAUTH_TOKEN_VAR, raising=False)
    claude_auth.invalidate()
    yield state
    claude_auth.invalidate()


def _detected_403(tmp_path: Path) -> dict:
    stdout = tmp_path / "provider.stdout.jsonl"
    stdout.write_text(json.dumps(_ENV_403) + "\n", encoding="utf-8")
    failure = process_launcher._provider_auth_failure_from_output(stdout)
    assert failure is not None
    return failure


def test_the_403_fixture_with_the_token_present_is_typed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failure = _detected_403(tmp_path)
    assert failure["http_status"] == 403
    assert failure["error_code"] == "oauth_not_allowed_for_organization"
    monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, _TOKEN)

    classified = claude_auth.classify_env_oauth_token_rejection(
        **claude_auth.runtime_auth_failure_inputs(failure)
    )

    assert classified is not None
    assert classified["reason"] == "claude_env_oauth_token_rejected"
    assert classified["http_status"] == 403
    assert classified[claude_auth.ENV_OAUTH_TOKEN_DIGEST_KEY] == _DIGEST
    assert _TOKEN not in json.dumps(classified)
    # The one retry recognises the same shape through the same projection.
    preconditioned, skipped = claude_auth.retry_preconditions(
        {"adapter_id": "claude_cli", "worker_argv": ["claude"], "worker_cwd": "x"},
        failure,
    )
    assert skipped == "" and preconditioned == classified


@pytest.mark.parametrize("token", [None, "", "   "])
def test_without_the_token_present_it_is_not_this_class(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, token: str | None
) -> None:
    if token is not None:
        monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, token)
    failure = _detected_403(tmp_path)

    assert claude_auth.classify_env_oauth_token_rejection(
        **claude_auth.runtime_auth_failure_inputs(failure)
    ) is None
    assert claude_auth.env_oauth_token_terminal(
        {"adapter_id": "claude_cli"}, failure
    ) is None


@pytest.mark.parametrize(
    ("status", "code"),
    [(429, "oauth_not_allowed_for_organization"), (403, "rate_limit_error"), (403, "")],
)
def test_a_non_auth_failure_with_the_token_present_is_not_this_class(
    status: int, code: str
) -> None:
    assert claude_auth.classify_env_oauth_token_rejection(
        http_status=status, error_code=code, session_id="s", env_token=_TOKEN
    ) is None


def test_a_non_auth_failure_of_the_tokenless_retry_keeps_its_own_reason() -> None:
    metadata = {
        "adapter_id": "claude_cli",
        "claude_auth_retry": {
            claude_auth.ENV_OAUTH_TOKEN_DROPPED_KEY: True,
            claude_auth.ENV_OAUTH_TOKEN_DIGEST_KEY: _DIGEST,
        },
    }
    for failure in (
        {"http_status": 429, "error_code": "rate_limit_error"},
        {"http_status": 404, "error_code": "not_found_error"},
    ):
        assert claude_auth.env_oauth_token_terminal(metadata, failure, env_token="") is None


def test_the_typed_reason_is_a_recognised_credential_terminal() -> None:
    reason = terminal_failure_classification.recognised_reason(
        claude_auth.ENV_OAUTH_TOKEN_REJECTED_REASON
    )
    assert reason.render() == "claude_env_oauth_token_rejected"


def test_the_retry_drops_the_passthrough_exactly_once_and_the_second_failure_is_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _isolated_auth_state: Path
) -> None:
    monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, _TOKEN)
    # The first launch's environment does carry the passthrough.
    assert worker_workspace.sanitized_env("claude_cli")[claude_auth.ENV_OAUTH_TOKEN_VAR] == _TOKEN
    harness = _harness(
        monkeypatch,
        tmp_path,
        child_argv=[sys.executable, "-c", "pass"],
        stdin_text=_PROMPT,
        real_popen=False,
    )
    assert _launch(harness)["ok"] is True
    _refreshable(monkeypatch)
    spawned_envs: list[dict[str, str]] = []

    def _capture_spawn(_popen, _argv, **kwargs):
        spawned_envs.append(dict(kwargs["env"]))
        raise OSError("nf01183: the relaunch environment is captured, not run")

    monkeypatch.setattr(process_launcher, "_spawn_with_stdin_payload", _capture_spawn)

    first = _retry(harness, _metadata(harness), _FAILURE_403)

    assert first is not None and first["state"] == "spawn_failed"
    assert len(spawned_envs) == 1
    assert claude_auth.ENV_OAUTH_TOKEN_VAR not in spawned_envs[0]
    metadata = _metadata(harness)
    assert metadata["claude_auth_retry_count"] == 1
    evidence = metadata["claude_auth_retry"]
    assert evidence[claude_auth.ENV_OAUTH_TOKEN_DROPPED_KEY] is True
    assert evidence[claude_auth.ENV_OAUTH_TOKEN_DIGEST_KEY] == _DIGEST
    assert evidence["http_status"] == 403

    # A second failure never relaunches: the budget is one.
    second = _retry(harness, metadata, _FAILURE_403)

    assert second is None
    assert len(spawned_envs) == 1
    assert _metadata(harness)[claude_auth.RETRY_SKIPPED_KEY] == claude_auth.RETRY_SKIP_BUDGET
    # ...and is terminal with the typed reason, even when the retried failure
    # itself no longer names the (dropped) token.
    monkeypatch.delenv(claude_auth.ENV_OAUTH_TOKEN_VAR)
    terminal = claude_auth.env_oauth_token_terminal(
        _metadata(harness), {"http_status": 401, "error_code": "authentication_failed"}
    )
    assert terminal is not None
    assert terminal["reason"] == "claude_env_oauth_token_rejected"
    assert terminal["retry_exhausted"] is True

    # The token value is in no metadata, ledger event or state file.
    request_files = "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in harness.process_dir.iterdir()
        if path.is_file()
    )
    assert _TOKEN not in request_files
    assert _TOKEN not in json.dumps(harness.manager.events, default=str)
    state_files = list(_isolated_auth_state.parent.iterdir())
    assert state_files
    assert all(_TOKEN not in path.read_text(encoding="utf-8") for path in state_files)


def test_the_rejection_closes_the_lane_by_digest_until_the_token_changes(
    monkeypatch: pytest.MonkeyPatch, _isolated_auth_state: Path
) -> None:
    monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, _TOKEN)
    classified = claude_auth.classify_env_oauth_token_rejection(**_FAILURE_403)
    assert classified is not None

    assert claude_auth.record_env_oauth_token_rejection(classified) is True

    state_path = _isolated_auth_state.with_name("claude_env_oauth_rejected.json")
    raw = state_path.read_text(encoding="utf-8")
    assert _TOKEN not in raw
    payload = json.loads(raw)
    assert payload[claude_auth.ENV_OAUTH_TOKEN_DIGEST_KEY] == _DIGEST
    assert set(payload) == {
        "schema_id", "observed_at", "http_status", claude_auth.ENV_OAUTH_TOKEN_DIGEST_KEY,
    }
    # The readiness gate route health and workforce rank read: closed, typed.
    _path, _now, known = claude_auth._status_without_probe(sys.executable)
    assert known is not None and known["launchable"] is False
    assert known["blocker_reason"] == "claude_env_oauth_token_rejected"
    assert _TOKEN not in json.dumps(known)
    # Survives a runtime reload (memory cleared): the digest is on disk.
    claude_auth.invalidate()
    assert claude_auth.env_oauth_rejection_active() is True
    # A changed token reopens the lane and drops the stale record.
    monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, _TOKEN + "-rotated")
    claude_auth.invalidate()
    assert claude_auth.env_oauth_rejection_active() is False
    _path, _now, known = claude_auth._status_without_probe(sys.executable)
    assert known is None or known.get("blocker_reason") != "claude_env_oauth_token_rejected"
    assert not state_path.exists()
