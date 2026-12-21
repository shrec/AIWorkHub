"""NF-2026-02480: seed refusals and validation_hung must not decay to auth_forbidden/unclassified."""

from __future__ import annotations

import pytest

from aiworkhub import mcp_summary_folds
from aiworkhub.terminal_failure_classification import classify_terminal_failure


def _finalize_diagnostic(error: str) -> str:
    result = classify_terminal_failure(
        state="finalize_failed", exit_code=0, error=error, stdout_tail=None, stderr_tail=None
    )
    return str(result["diagnostic"])


@pytest.mark.parametrize(
    "error",
    [
        "finalize_failed:non_regular_seed_forbidden:src/aiworkhub/some_fifo",
        "finalize_failed:symlink_seed_forbidden:src/aiworkhub/some_link.py",
        "non_regular_seed_forbidden:C:\\work\\tree\\dev",
        "symlink_seed_forbidden:a/b/c",
    ],
)
def test_seed_refusals_classify_to_the_workspace_seed_class(error: str) -> None:
    diagnostic = _finalize_diagnostic(error)
    assert "workspace_seed_forbidden" in diagnostic
    assert "auth_forbidden" not in diagnostic
    assert "unclassified" not in diagnostic


@pytest.mark.parametrize(
    "error",
    [
        "finalize_failed:symlink_path_component_forbidden:src/aiworkhub/link/x.py",
        "symlink_path_component_forbidden:a/b",
        "finalize_failed:path_escapes_workspace:../outside.py",
        "path_escapes_workspace",
    ],
)
def test_path_refusals_classify_to_the_workspace_seed_class(error: str) -> None:
    diagnostic = _finalize_diagnostic(error)
    assert "workspace_seed_forbidden" in diagnostic
    assert "auth_forbidden" not in diagnostic
    assert "unclassified" not in diagnostic


@pytest.mark.parametrize(
    "error",
    [
        "x_symlink_path_component_forbidden_y: 403 forbidden",
        "not_path_escapes_workspace_really: permission denied",
        "xsymlink_path_component_forbidden",
    ],
)
def test_path_refusal_tokens_match_whole_tokens_only(error: str) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=error, stdout_tail=None, stderr_tail=None
    )
    assert "workspace_seed_forbidden" not in str(result["diagnostic"])


def test_validation_hung_classifies_as_its_own_validation_class() -> None:
    diagnostic = _finalize_diagnostic("validation_failed:validation_hung")
    assert diagnostic.split(":")[1] == "validation_hung"
    assert "unclassified" not in diagnostic


@pytest.mark.parametrize(
    "error",
    [
        "provider returned 403 Forbidden",
        "request failed: permission denied",
        "HTTP 403 Forbidden",
    ],
)
def test_genuine_provider_forbidden_stays_auth_forbidden(error: str) -> None:
    result = classify_terminal_failure(
        state="worker_failed", exit_code=1, error=error, stdout_tail=None, stderr_tail=None
    )
    assert ":auth_forbidden" in str(result["diagnostic"])
    assert "workspace_seed_forbidden" not in str(result["diagnostic"])


def test_first_failure_falls_back_to_the_card_blocker_reason() -> None:
    card = {"blocker_reason": "finalize_failed:non_regular_seed_forbidden:dev/fifo"}
    failure = mcp_summary_folds.first_failure_from_status({}, card)
    assert failure is not None
    assert failure["tail"] == "finalize_failed:non_regular_seed_forbidden:dev/fifo"
    assert failure["tail_source"] == "blocker_reason"


def test_first_failure_blocker_reason_fills_an_empty_terminal_tail() -> None:
    card = {
        "blocker_reason": "validation_failed:validation_hung",
        "terminal_failure": {"reason": "finalize_failed", "evidence": {}},
    }
    failure = mcp_summary_folds.first_failure_from_status({}, card)
    assert failure is not None
    assert failure["tail"] == "validation_failed:validation_hung"
    assert failure["tail_source"] == "blocker_reason"


def test_first_failure_stays_empty_without_any_failure_text() -> None:
    assert mcp_summary_folds.first_failure_from_status({}, {}) is None
    assert mcp_summary_folds.first_failure_from_status({}, {"blocker_reason": "  "}) is None


def test_first_failure_prefers_stored_tail_over_blocker_reason() -> None:
    card = {
        "blocker_reason": "ignored",
        "terminal_failure": {"evidence": {"stderr_tail": "boom happened"}},
    }
    failure = mcp_summary_folds.first_failure_from_status({}, card)
    assert failure is not None
    assert failure["tail_source"] == "stderr"
