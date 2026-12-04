from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import development_rules as dr, project_context  # noqa: E402

_MANIFEST = {
    "schema": dr.SCHEMA_ID, "schema_version": dr.SCHEMA_VERSION,
    "languages": ["python"],
    "rules": [
        {
            "id": "src_rule", "topic": "src_topic", "kind": "coding_convention",
            "applicability": {"paths": ["src/*.py"]}, "forbid": ["unsafe_authority"],
            "payload": {"guideline_ids": ["src_rule"], "severity": "error"},
        },
        {
            "id": "docs_rule", "topic": "docs_topic", "kind": "coding_convention",
            "applicability": {"paths": ["docs/x.md"]}, "forbid": ["unsafe_authority"],
            "payload": {"guideline_ids": ["docs_rule"], "severity": "error"},
        },
        {
            "id": "global_rule", "topic": "global_topic", "kind": "coding_convention",
            "applicability": {}, "forbid": ["unsafe_authority"],
            "payload": {"guideline_ids": ["global_rule"], "severity": "error"},
        },
    ],
}


def _manifest():
    return dr.parse_manifest_bytes(json.dumps(_MANIFEST).encode("utf-8"))


def _delivered_ids(glob: str) -> set[str]:
    return {rule.id for rule in dr.resolve_glob(_manifest(), path_glob=glob).rules}


def test_glob_delivers_the_overlapping_src_rule_and_not_the_disjoint_docs_rule():
    ids = _delivered_ids("src/test_*.py")
    assert "src_rule" in ids
    assert "docs_rule" not in ids


def test_double_star_glob_with_empty_static_prefix_delivers_the_src_rule():
    assert "src_rule" in _delivered_ids("**/*.py")


def test_prefix_disjoint_glob_delivers_neither_path_rule_but_keeps_path_less_rules():
    ids = _delivered_ids("web/*.js")
    assert "src_rule" not in ids
    assert "docs_rule" not in ids
    assert "global_rule" in ids


def test_concrete_path_still_uses_exact_resolve_and_is_unchanged():
    assert {rule.id for rule in dr.resolve(_manifest(), path="src/a.py").rules} == {"src_rule", "global_rule"}


def test_launch_section_delivers_scoped_rules_for_a_glob_allowed_write(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".aiworkhub/config").mkdir(parents=True)
    (repo / ".aiworkhub/config/development_rules.json").write_text(json.dumps(_MANIFEST), encoding="utf-8")
    card = {"task_id": "T", "allowed_writes": ["src/test_*.py"], "task_category": "bugfix", "risk_tier": "low"}
    section = project_context._development_rules_section(repo, card, workspace_root=repo)
    payload = json.loads(section["content"])
    assert any("src/test_*.py" in context["paths"] for context in payload["contexts"])
    assert "src_rule" in {r["id"] for r in payload["rules"]}
    assert "docs_rule" not in {r["id"] for r in payload["rules"]}


def test_launch_section_rebases_a_glob_under_a_split_workspace(tmp_path):
    workspace = tmp_path / "ws"
    repo = workspace / "pkg"
    (repo / ".aiworkhub/config").mkdir(parents=True)
    (repo / ".aiworkhub/config/development_rules.json").write_text(json.dumps(_MANIFEST), encoding="utf-8")
    card = {"task_id": "T", "allowed_writes": ["pkg/src/test_*.py"], "task_category": "bugfix", "risk_tier": "low"}
    section = project_context._development_rules_section(repo, card, workspace_root=workspace)
    payload = json.loads(section["content"])
    assert any("src/test_*.py" in context["paths"] for context in payload["contexts"])
    assert "src_rule" in {r["id"] for r in payload["rules"]}


def test_launch_section_keeps_a_double_star_glob_without_static_dir_under_a_split_workspace(tmp_path):
    workspace = tmp_path / "ws"
    repo = workspace / "pkg"
    (repo / ".aiworkhub/config").mkdir(parents=True)
    (repo / ".aiworkhub/config/development_rules.json").write_text(json.dumps(_MANIFEST), encoding="utf-8")
    card = {"task_id": "T", "allowed_writes": ["**/*.py"], "task_category": "bugfix", "risk_tier": "low"}
    section = project_context._development_rules_section(repo, card, workspace_root=workspace)
    payload = json.loads(section["content"])
    assert "src_rule" in {r["id"] for r in payload["rules"]}
