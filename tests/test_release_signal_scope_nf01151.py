from __future__ import annotations

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub import quality_evidence as qe


@pytest.fixture(scope="module")
def card(production_cards):  # noqa: F811
    # A validated code card, as create_task stores it.
    return production_cards.card()


def _signals(card: dict, paths: list[str]) -> list[str]:
    return qe.derive_risk_signals(card, paths)


def _tier(card: dict, paths: list[str]) -> str:
    profile = qe.resolve_risk_profile(qe.RISK_LOW, signals=_signals(card, paths))
    return profile["effective_tier"]


def test_release_script_edit_has_no_release_signal_and_is_not_critical(card) -> None:
    paths = ["scripts/release_cut.py", "tests/test_release_cut.py"]

    signals = _signals(card, paths)

    assert "release" not in signals
    assert "code_change" in signals
    assert _tier(card, paths) != qe.RISK_CRITICAL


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
def test_shipped_release_artifacts_still_derive_release_and_critical(card, path: str) -> None:
    assert "release" in _signals(card, [path])
    assert _tier(card, [path]) == qe.RISK_CRITICAL


@pytest.mark.parametrize(
    "path",
    [
        "scripts/release_cut.py",
        "src/aiworkhub/release/notes.py",
        "docs/changelog_policy.md",
    ],
)
def test_release_named_paths_without_artifact_basename_are_not_release(card, path: str) -> None:
    assert "release" not in _signals(card, [path])
