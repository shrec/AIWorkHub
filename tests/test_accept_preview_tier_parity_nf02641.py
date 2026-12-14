"""NF-2026-02641: accept_preview and accept_review derive the tier through ONE function.

Measured on needfix-NF-2026-02638: the preview answered tier medium with no
security lens and no approval blocker, then the accept refused the same
candidate because ``src/aiworkhub/core.py`` is a protected path. Both now call
``derive_effective_risk_profile``, so the protected-path signal reaches the tier,
the required lenses and the approval requirement in both.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import process_launcher
from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub import quality_evidence

PROTECTED = "src/aiworkhub/core.py"
PLAIN = "docs/nf02641_plain_note.md"


def _card() -> dict[str, Any]:
    return {
        "task_id": "needfix-NF-2026-02638",
        "risk_tier": "medium",
        "allowed_writes": [PROTECTED, PLAIN],
    }


def _preview_profile(repo: Path, changed: list[str]) -> dict[str, Any]:
    # accept_preview's call: no retained worktree, so no destructive checks.
    profile, _signals = accept_review.derive_effective_risk_profile(
        repo, _card(), changed, requested_risk_tier=None
    )
    return profile


def _accept_profile(repo: Path, changed: list[str]) -> dict[str, Any]:
    # accept_review's call: the measured destructive checks (none here).
    profile, _signals = accept_review.derive_effective_risk_profile(
        repo, _card(), changed, requested_risk_tier=None, destructive_checks=[]
    )
    return profile


def _approval_blocked(profile: dict[str, Any]) -> bool:
    return not quality_evidence.high_risk_approval_satisfied(
        explicit_human_approval=False,
        manager_high_risk_confirmed=False,
        repository_requires_explicit_human_approval=bool(
            profile["explicit_human_approval_required"]
        ),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    # The canonical repository declares src/aiworkhub/core.py protected in its
    # own .aiworkhub/quality.json; the built-in defaults do not name it.
    config = tmp_path / ".aiworkhub" / "quality.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"protected_paths": [PROTECTED]}), encoding="utf-8")
    return tmp_path


def test_protected_path_on_medium_card_has_equal_tier_lenses_and_approval(
    repo: Path,
) -> None:
    preview = _preview_profile(repo, [PROTECTED])
    accept = _accept_profile(repo, [PROTECTED])
    assert preview["effective_tier"] == accept["effective_tier"]
    assert preview["required_reviewer_lenses"] == accept["required_reviewer_lenses"]
    assert _approval_blocked(preview) == _approval_blocked(accept)
    # The signal is what lifted it: the declared medium alone would not.
    assert quality_evidence.PROTECTED_PATH_SIGNAL in preview["signals"]
    assert preview["effective_tier"] != "medium"
    assert "security" in preview["required_reviewer_lenses"]
    assert _approval_blocked(preview) is True


def test_non_protected_candidate_keeps_the_declared_tier_in_both(
    repo: Path,
) -> None:
    preview = _preview_profile(repo, [PLAIN])
    accept = _accept_profile(repo, [PLAIN])
    assert preview["effective_tier"] == accept["effective_tier"] == "medium"
    assert preview["required_reviewer_lenses"] == accept["required_reviewer_lenses"]
    assert quality_evidence.PROTECTED_PATH_SIGNAL not in preview["signals"]
    assert _approval_blocked(preview) == _approval_blocked(accept)


def test_preview_and_accept_delegate_to_the_shared_function() -> None:
    # No second copy of the rule: neither site resolves a profile itself.
    for site in (accept_review.accept_preview, accept_review.accept_review):
        source = inspect.getsource(site)
        assert "derive_effective_risk_profile(" in source
        assert "resolve_risk_profile(" not in source
        assert "PROTECTED_PATH_SIGNAL" not in source


def test_accept_preview_calls_the_shared_function_with_the_candidate_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    card = {
        **_card(),
        "terminal_review": {"evidence": {"changed_paths": [PROTECTED]}},
    }
    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def _spy(repo: Any, spied_card: Any, changed: Any, **kwargs: Any) -> Any:
        seen["changed"] = list(changed)
        raise _Stop("stop")

    monkeypatch.setattr(accept_review, "derive_effective_risk_profile", _spy)
    monkeypatch.setattr(accept_review, "accept_in_flight", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "_parse_card", lambda raw, task_id: card)

    class _Manager:
        repo = tmp_path

        def _show_task(self, task_id: str) -> dict[str, Any]:
            return card

    answer = accept_review.accept_preview(_Manager(), "task-1", "req-1")
    assert seen["changed"] == [PROTECTED]
    assert answer["ok"] is False
    assert answer["error"].startswith("risk_profile_unavailable:_Stop")
