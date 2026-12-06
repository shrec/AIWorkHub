"""NF-2026-02504: the bootstrap hint names only what is missing and points at the quality doc."""

from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, development_rules as rules, quality_evidence  # noqa: E402

server = importlib.import_module("aiworkhub.server")

_DOC_RELPATH = "docs/QUALITY_CONTROL.md"
_OLD_HINT = (
    "This repository declares no development rules or quality checks that workers and "
    "reviewers would receive; see aiworkhub_manager_development_rules."
)


@pytest.fixture(autouse=True)
def _repo(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)


def _write(root: Path, relpath: str, text: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_rules(root: Path) -> None:
    manifest = server._development_rules_example_manifest(rules)
    _write(root, server._DEVELOPMENT_RULES_MANIFEST_RELPATH, json.dumps(manifest))


def _doc_example() -> str:
    text = (_ROOT / _DOC_RELPATH).read_text(encoding="utf-8")
    section = text.split("## Repository quality-check configuration", 1)[1]
    match = re.search(r"```json\n(.*?)\n```", section, re.DOTALL)
    assert match, "documented example config missing"
    return match.group(1)


def test_rules_present_quality_missing_names_rule_count_and_no_quality_checks(tmp_path):
    _write_rules(tmp_path)

    block = server._bootstrap_repository_rules()

    count = block["development_rules"]["rule_count"]
    assert count > 0
    assert block["quality_checks"]["reason"] == "quality_config_missing"
    hint = block["hint"]
    assert str(count) in hint
    assert "no quality checks" in hint
    assert "no development rules" not in hint
    assert _DOC_RELPATH in hint
    assert quality_evidence.CONFIG_RELATIVE_PATH in hint


def test_both_missing_keeps_existing_text(tmp_path):
    block = server._bootstrap_repository_rules()

    assert block["development_rules"] == {"state": "absent"}
    assert block["quality_checks"]["reason"] == "quality_config_missing"
    assert block["hint"] == _OLD_HINT


def test_hint_agrees_with_reported_fields_in_both_branches(tmp_path):
    both_missing = server._bootstrap_repository_rules()
    _write_rules(tmp_path)
    rules_only = server._bootstrap_repository_rules()

    assert both_missing["development_rules"].get("rule_count") is None
    assert both_missing["hint"] == _OLD_HINT
    assert rules_only["development_rules"]["state"] == "valid"
    assert rules_only["quality_checks"]["status"] == "unverified"
    assert f"{rules_only['development_rules']['rule_count']} development rule" in rules_only["hint"]
    assert rules_only["hint"] != both_missing["hint"]


def test_no_hint_when_rules_and_checks_are_both_declared(tmp_path):
    _write_rules(tmp_path)
    _write(tmp_path, quality_evidence.CONFIG_RELATIVE_PATH, _doc_example())

    assert "hint" not in server._bootstrap_repository_rules()


def test_documented_example_config_reports_configured(tmp_path):
    _write(tmp_path, quality_evidence.CONFIG_RELATIVE_PATH, _doc_example())

    status = quality_evidence.repo_config_status(tmp_path)

    assert status["status"] == "configured"
    assert status["reason"] != "quality_config_missing"
    assert status["declared_check_count"] >= 1
    block = server._bootstrap_repository_rules()
    assert block["quality_checks"]["status"] == "configured"


def test_rules_present_quality_config_malformed_names_it_not_no_rules(tmp_path):
    _write_rules(tmp_path)
    _write(tmp_path, quality_evidence.CONFIG_RELATIVE_PATH, "{not json")

    block = server._bootstrap_repository_rules()

    status = block["quality_checks"]["status"]
    assert status in {"invalid", "unknown"}
    hint = block["hint"]
    assert "no development rules" not in hint
    assert f"{block['development_rules']['rule_count']} development rule" in hint
    assert status in hint
    assert quality_evidence.CONFIG_RELATIVE_PATH in hint
