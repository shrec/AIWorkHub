"""NF-2026-02474: protected paths need a LITERAL allowed_writes entry.

A changed path on the protected list (built-in defaults plus the canonical
repository's ``protected_paths``) is refused when only a glob in
``allowed_writes`` covers it, and every protected change floors the risk tier
at high (correctness + security lenses). Accept-level coverage of the same
refusal lives in ``tests/test_process_launcher_accept_review.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from production_card import production_cards  # noqa: F401 - session fixture

from aiworkhub import protected_paths_gate as gate
from aiworkhub import quality_evidence as qe

DEFAULTS = gate.DEFAULT_PROTECTED_PATTERNS
_HIGH = qe._RISK_RANK[qe.RISK_HIGH]


def _write_config(root: Path, payload: object) -> Path:
    config = root / ".aiworkhub" / "quality.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    config.write_text(text, encoding="utf-8")
    return root


def _with_writes(card: dict, writes: list[str]) -> dict:
    card["allowed_writes"] = list(writes)
    return card


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md",
        "docs/CLAUDE.md",
        "claude.md",
        "AGENTS.md",
        ".claude/settings.json",
        ".claude/hooks/guard.py",
        ".mcp.json",
        ".github/workflows/ci.yml",
        ".aiworkhub/quality.json",
        "pyproject.toml",
        "package.json",
        "vscode-extension/package.json",
        "vscode-extension/package-lock.json",
        "requirements.txt",
        "requirements-dev.txt",
        "poetry.lock",
        "sub/uv.lock",
        "sub\\AGENTS.md",
    ],
)
def test_default_list_protects_each_contract_category(path):
    assert gate.protected_changed_paths([path], DEFAULTS)


@pytest.mark.parametrize(
    "path",
    [
        "src/example.py",
        "docs/readme.md",
        ".github/ISSUE_TEMPLATE/bug.md",
        ".aiworkhub/config/development_rules.json",
        "tests/test_example.py",
    ],
)
def test_default_list_leaves_ordinary_paths_alone(path):
    assert gate.protected_changed_paths([path], DEFAULTS) == []


def test_unnormalizable_changed_path_is_reported_not_skipped():
    assert gate.protected_changed_paths(["../escape.py"], DEFAULTS) == ["../escape.py"]


def test_glob_only_match_is_refused_with_first_path_sorted(production_cards):  # noqa: F811
    card = _with_writes(production_cards.card(), ["**/*.md", "src/**"])
    changed = ["src/example.py", "CLAUDE.md", "AGENTS.md"]

    assert gate.glob_only_protected(card, changed, DEFAULTS) == ["AGENTS.md", "CLAUDE.md"]


def test_literal_entry_passes_and_floors_high_with_security(production_cards):  # noqa: F811
    card = _with_writes(production_cards.card(), ["AGENTS.md", "src/**"])
    changed = ["AGENTS.md", "src/example.py"]

    assert gate.glob_only_protected(card, changed, DEFAULTS) == []

    signals = qe.derive_risk_signals(production_cards.card(), changed)
    assert qe.PROTECTED_PATH_SIGNAL in signals
    profile = qe.resolve_risk_profile(qe.RISK_LOW, signals=signals)
    assert qe._RISK_RANK[profile["effective_tier"]] >= _HIGH
    assert {qe.LENS_CORRECTNESS, qe.LENS_SECURITY} <= set(
        profile["required_reviewer_lenses"]
    )


def test_literal_comparison_is_on_the_forward_slash_form(production_cards):  # noqa: F811
    card = _with_writes(production_cards.card(), ["docs/AGENTS.md"])

    assert gate.glob_only_protected(card, ["docs\\AGENTS.md"], DEFAULTS) == []


def test_quality_json_protects_itself(production_cards):  # noqa: F811
    path = ".aiworkhub/quality.json"
    globbed = _with_writes(production_cards.card(), [".aiworkhub/*.json"])
    literal = _with_writes(production_cards.card(), [path])

    assert gate.glob_only_protected(globbed, [path], DEFAULTS) == [path]
    assert gate.glob_only_protected(literal, [path], DEFAULTS) == []
    signals = qe.derive_risk_signals(production_cards.card(), [path])
    assert qe.PROTECTED_PATH_SIGNAL in signals
    profile = qe.resolve_risk_profile(qe.RISK_LOW, signals=signals)
    assert profile["effective_tier"] == qe.RISK_HIGH


def test_ordinary_change_carries_no_protected_signal(production_cards):  # noqa: F811
    signals = qe.derive_risk_signals(production_cards.card(), ["src/example.py"])
    assert qe.PROTECTED_PATH_SIGNAL not in signals


def test_review_ready_observation_names_the_high_pair_before_accept(production_cards):  # noqa: F811
    observation = qe.review_ready_risk_observation(
        production_cards.card(), [".claude/settings.json"]
    )

    assert observation["error"] == ""
    assert qe.PROTECTED_PATH_SIGNAL in observation["signals"]
    assert observation["effective_tier"] == qe.RISK_HIGH
    assert {qe.LENS_CORRECTNESS, qe.LENS_SECURITY} <= set(
        observation["required_reviewer_lenses"]
    )


def test_missing_config_or_key_means_defaults_only(tmp_path: Path):
    assert gate.load_protected_patterns(tmp_path) == DEFAULTS
    _write_config(tmp_path, {"checks": []})
    assert gate.load_protected_patterns(tmp_path) == DEFAULTS


def test_repo_list_extends_the_defaults(tmp_path: Path):
    _write_config(tmp_path, {"checks": [], "protected_paths": ["src\\gate.py", "scripts/*.py"]})

    patterns = gate.load_protected_patterns(tmp_path)

    assert patterns[: len(DEFAULTS)] == DEFAULTS
    assert patterns[len(DEFAULTS):] == ("src/gate.py", "scripts/*.py")


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        {"checks": [], "protected_paths": "src/gate.py"},
        {"checks": [], "protected_paths": None},
        {"checks": [], "protected_paths": [""]},
        {"checks": [], "protected_paths": ["   "]},
        {"checks": [], "protected_paths": [7]},
        {"checks": [], "protected_paths": ["/etc/passwd"]},
        {"checks": [], "protected_paths": ["../outside.py"]},
        {"checks": [], "protected_paths": ["x.py"] * (gate.MAX_REPO_PROTECTED_PATTERNS + 1)},
    ],
)
def test_malformed_list_fails_closed(tmp_path: Path, payload):
    _write_config(tmp_path, payload)

    with pytest.raises(qe.MalformedConfigError):
        gate.load_protected_patterns(tmp_path)


def test_canonical_list_is_used_even_when_the_candidate_drops_an_entry(
    tmp_path: Path, production_cards  # noqa: F811
):
    canonical = _write_config(
        tmp_path / "canonical", {"checks": [], "protected_paths": ["src/gate.py"]}
    )
    candidate = _write_config(tmp_path / "candidate", {"checks": [], "protected_paths": []})
    card = _with_writes(production_cards.card(), ["src/**"])

    assert gate.glob_only_protected(
        card, ["src/gate.py"], gate.load_protected_patterns(canonical)
    ) == ["src/gate.py"]
    # The candidate's own copy would have let it through -- which is exactly
    # why accept_review reads the list from the canonical repository only.
    assert gate.glob_only_protected(
        card, ["src/gate.py"], gate.load_protected_patterns(candidate)
    ) == []


def test_repository_quality_json_declares_its_own_enforcement_code():
    repo = Path(__file__).resolve().parents[1]
    patterns = gate.load_protected_patterns(repo)

    for path in (
        "src/aiworkhub/protected_paths_gate.py",
        "src/aiworkhub/quality_evidence.py",
        "src/aiworkhub/process_launcher_accept_review.py",
    ):
        assert path in patterns
