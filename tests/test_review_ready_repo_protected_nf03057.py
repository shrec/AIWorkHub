"""NF-2026-03057: review_ready names the tier accept will demand.

``review_ready_risk_observation`` used only the built-in protected patterns, so
a candidate touching a file on the canonical repository's OWN ``protected_paths``
reported a lower tier (and fewer lenses) than ``derive_effective_risk_profile``
at accept, and accept then refused ``required_reviewer_missing:security``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub import protected_paths_gate as gate
from aiworkhub import quality_evidence as qe
from aiworkhub.process_launcher_accept_review import derive_effective_risk_profile

REPO_ONLY_PATH = "src/widgets/plain_thing.py"


def _write_config(root: Path, payload: object) -> Path:
    config = root / ".aiworkhub" / "quality.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    config.write_text(text, encoding="utf-8")
    return root


def test_repo_only_protected_hit_matches_accept_profile(tmp_path: Path, production_cards):  # noqa: F811
    card = production_cards.card()
    paths = [REPO_ONLY_PATH]
    assert not gate.protected_changed_paths(paths, gate.DEFAULT_PROTECTED_PATTERNS)
    _write_config(tmp_path, {"checks": [], "protected_paths": [REPO_ONLY_PATH]})

    before = qe.review_ready_risk_observation(card, paths)
    observation = qe.review_ready_risk_observation(card, paths, canonical_repo=tmp_path)
    accept_profile, accept_signals = derive_effective_risk_profile(tmp_path, card, paths)

    assert qe.PROTECTED_PATH_SIGNAL not in before["signals"]
    assert observation["error"] == ""
    assert qe.PROTECTED_PATH_SIGNAL in observation["signals"]
    assert observation["effective_tier"] == qe.RISK_HIGH
    assert qe.LENS_SECURITY in observation["required_reviewer_lenses"]
    assert observation["effective_tier"] == accept_profile["effective_tier"]
    assert observation["required_reviewer_lenses"] == list(
        accept_profile["required_reviewer_lenses"]
    )
    assert observation["signals"] == accept_signals


@pytest.mark.parametrize("config", [None, {"checks": []}, {"checks": [], "protected_paths": ["docs/other.md"]}])
def test_repo_without_matching_list_behaves_as_before(tmp_path: Path, production_cards, config):  # noqa: F811
    card = production_cards.card()
    paths = [REPO_ONLY_PATH]
    if config is not None:
        _write_config(tmp_path, config)

    before = qe.review_ready_risk_observation(card, paths)
    observation = qe.review_ready_risk_observation(card, paths, canonical_repo=tmp_path)

    assert observation == before
    assert "protected_paths_error" not in observation
    assert qe.PROTECTED_PATH_SIGNAL not in observation["signals"]


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        {"checks": [], "protected_paths": "src/x.py"},
        {"checks": [], "protected_paths": [""]},
        {"checks": [], "protected_paths": [7]},
    ],
)
def test_unreadable_repo_list_never_lowers_tier(tmp_path: Path, production_cards, payload):  # noqa: F811
    card = production_cards.card()
    paths = [REPO_ONLY_PATH]
    _write_config(tmp_path, payload)

    before = qe.review_ready_risk_observation(card, paths)
    observation = qe.review_ready_risk_observation(card, paths, canonical_repo=tmp_path)

    assert observation["protected_paths_error"]
    assert qe.PROTECTED_PATH_SIGNAL in observation["signals"]
    assert observation["effective_tier"] == qe.RISK_HIGH
    assert qe.LENS_SECURITY in observation["required_reviewer_lenses"]
    assert set(before["required_reviewer_lenses"]) <= set(observation["required_reviewer_lenses"])
    assert qe._RISK_RANK[observation["effective_tier"]] >= qe._RISK_RANK[before["effective_tier"]]


def test_finalizer_gate_records_repo_protected_tier(tmp_path: Path, production_cards):  # noqa: F811
    repo = _write_config(
        tmp_path / "repo", {"checks": [], "protected_paths": [REPO_ONLY_PATH]}
    )
    candidate = tmp_path / "candidate"
    (candidate / "src" / "widgets").mkdir(parents=True)
    (candidate / REPO_ONLY_PATH).write_text("VALUE = 1\n", encoding="utf-8")

    gate_result = qe.run_review_ready_quality_gate(
        candidate,
        card=production_cards.card(),
        changed_paths=[REPO_ONLY_PATH],
        canonical_repo=repo,
    )

    profile = gate_result["review_risk_profile"]
    assert profile["effective_tier"] == qe.RISK_HIGH
    assert qe.LENS_SECURITY in profile["required_reviewer_lenses"]
