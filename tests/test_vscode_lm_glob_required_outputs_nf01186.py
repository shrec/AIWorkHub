"""NF-2026-01186: vscode_lm bridge accepts safe glob required_outputs covered by allowed_writes."""

from __future__ import annotations

import pytest

from aiworkhub import vscode_lm_bridge
from aiworkhub import worker_workspace


def _satisfied(required: list[str], changed: list[str]) -> bool:
    # Same pattern matcher the claude_cli required-outputs path uses.
    return any(worker_workspace._matches(path, required) for path in changed)


def test_safe_glob_required_output_covered_by_allowed_glob_is_accepted() -> None:
    assert vscode_lm_bridge._normalize_required_outputs(
        ["apps/dashboard/**"],
        ["apps/dashboard/**"],
    ) == ["apps/dashboard/**"]


def test_glob_required_output_is_satisfied_by_changed_file_under_it() -> None:
    required = vscode_lm_bridge._normalize_required_outputs(
        ["apps/dashboard/**"],
        ["apps/dashboard/**"],
    )
    assert _satisfied(required, ["apps/dashboard/x.ts"]) is True


def test_glob_required_output_is_unsatisfied_when_nothing_under_it_changed() -> None:
    required = vscode_lm_bridge._normalize_required_outputs(
        ["apps/dashboard/**"],
        ["apps/dashboard/**"],
    )
    assert _satisfied(required, ["apps/other/y.ts", "README.md"]) is False
    assert _satisfied(required, []) is False


def test_traversal_glob_required_output_is_refused() -> None:
    with pytest.raises(
        vscode_lm_bridge.BridgeError,
        match="bridge_required_outputs_invalid",
    ):
        vscode_lm_bridge._normalize_required_outputs(
            ["../x/**"],
            ["apps/dashboard/**"],
        )
