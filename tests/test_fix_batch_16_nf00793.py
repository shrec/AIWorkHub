"""Fix batch 16 regressions (NF-2026-00793, 00897, 00039)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import runtime_adapters, windows_appcontainer  # noqa: E402

_CLAUDE_EXPIRED_OAUTH = (
    'API Error: 401 {"type":"error","error":{"type":"authentication_error",'
    '"message":"OAuth token has expired. Please obtain a new token or refresh '
    'your existing token."}}'
)


# --- NF-2026-00793: expired Claude CLI OAuth surfaces re-authentication -------

def test_expired_claude_oauth_401_is_credential_rejected_and_needs_reauth():
    outcome = runtime_adapters.classify_provider_outcome(
        exit_code=1, stderr=_CLAUDE_EXPIRED_OAUTH
    )
    assert outcome["refusal"] is True
    assert outcome["refusal_kind"] == runtime_adapters.REFUSAL_CREDENTIAL_REJECTED
    assert outcome["recoverable"] is False
    assert outcome["remediation"] == "reauthentication_required"
    assert runtime_adapters.provider_body_names_cause(_CLAUDE_EXPIRED_OAUTH)


def test_bare_401_stays_undistinguished_without_reauth_claim():
    outcome = runtime_adapters.classify_provider_outcome(
        exit_code=1, stderr="HTTP 401 Unauthorized"
    )
    assert outcome["refusal_kind"] == runtime_adapters.REFUSAL_CAUSE_NOT_DISTINGUISHED
    assert "remediation" not in outcome


# --- NF-2026-00897: deterministic difficulty-to-effort + capacity receipt ----

def test_critical_claude_card_resolves_max_effort_with_capacity_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    decision = runtime_adapters.resolve_adapter_reasoning(
        "claude_cli", {"risk_tier": "critical"}, model="claude-opus-5"
    )
    again = runtime_adapters.resolve_adapter_reasoning(
        "claude_cli", {"risk_tier": "critical"}, model="claude-opus-5"
    )
    assert decision == again  # deterministic for the same card
    monkeypatch.setattr(runtime_adapters, "_is_windows_host", lambda: False)
    monkeypatch.setattr(runtime_adapters.shutil, "which", lambda _name: sys.executable)
    plan = runtime_adapters.build_runtime_command(
        "claude_cli",
        "do it",
        tmp_path,
        model="claude-opus-5",
        reasoning_decision=decision,
        context_capacity=1_000_000,
    )
    receipt = plan.reasoning_receipt
    assert receipt is not None
    assert receipt["applied_key"] == "max"
    assert receipt["context_capacity"] == 1_000_000


# --- NF-2026-00039: typed AppContainer terminal reason with icacls text ------

def test_install_root_grant_failure_carries_owner_grant_reason_and_icacls(tmp_path):
    hint = windows_appcontainer._all_packages_grant_hint(str(tmp_path))
    exc = windows_appcontainer.AppContainerError(
        windows_appcontainer.AppContainerReason.FILESYSTEM_GRANT_FAILED,
        detail=hint,
        operation="grant_path_access",
        win_error=5,
    )
    reason = windows_appcontainer.terminal_failure_reason(exc)
    assert reason["terminal_reason"] == "appcontainer_install_root_needs_owner_grant"
    assert reason["appcontainer_reason"] == "filesystem_grant_failed"
    assert "icacls " in reason["remediation"]
    assert "*S-1-15-2-1" in reason["remediation"]


def test_other_appcontainer_failures_are_typed_and_foreign_errors_unmapped():
    exc = windows_appcontainer.AppContainerError(
        windows_appcontainer.AppContainerReason.PROCESS_LAUNCH_FAILED, detail="x"
    )
    assert windows_appcontainer.terminal_failure_reason(exc) == {
        "terminal_reason": "appcontainer_launch_failed",
        "appcontainer_reason": "process_launch_failed",
    }
    assert windows_appcontainer.terminal_failure_reason(ValueError("icacls ")) == {}


# --- NF-2026-00992: direct-script entrypoint survives PYTHONSAFEPATH=1 -------

def test_worker_supervisor_direct_script_imports_under_pythonsafepath():
    import os
    import subprocess

    script = SRC / "aiworkhub" / "worker_supervisor.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--help"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONSAFEPATH": "1"},
        timeout=120,
        check=False,
    )
    assert "ModuleNotFoundError" not in proc.stderr
    assert proc.returncode == 0, proc.stderr
