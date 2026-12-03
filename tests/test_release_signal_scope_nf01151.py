from __future__ import annotations

import pytest

from aiworkhub import quality_evidence as qe

_CARD = {"task_type": "code", "validation": ["pytest -q"]}


def _signals(paths: list[str]) -> list[str]:
    return qe.derive_risk_signals(_CARD, paths)


def _tier(paths: list[str]) -> str:
    profile = qe.resolve_risk_profile(qe.RISK_LOW, signals=_signals(paths))
    return profile["effective_tier"]


def test_release_script_edit_has_no_release_signal_and_is_not_critical() -> None:
    paths = ["scripts/release_cut.py", "tests/test_release_cut.py"]

    signals = _signals(paths)

    assert "release" not in signals
    assert "code_change" in signals
    assert _tier(paths) != qe.RISK_CRITICAL


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        ".github/workflows/release.yml",
        "web/package.json",
        "CHANGELOG.md",
        "docs\\CHANGELOG.md",
    ],
)
def test_shipped_release_artifacts_still_derive_release_and_critical(path: str) -> None:
    assert "release" in _signals([path])
    assert _tier([path]) == qe.RISK_CRITICAL


@pytest.mark.parametrize(
    "path",
    [
        "scripts/release_cut.py",
        "src/aiworkhub/release/notes.py",
        "docs/changelog_policy.md",
    ],
)
def test_release_named_paths_without_artifact_basename_are_not_release(path: str) -> None:
    assert "release" not in _signals([path])
