"""NF-2026-02451: task_create, task_amend_pending and the launch gate share one selector grammar."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, development_rules as dr, project_context  # noqa: E402

_UNSAFE = "unsafe_path_selector"

# (selector, expected reason or None when accepted)
_CORPUS = [
    pytest.param("src/a.py", None, id="plain"),
    pytest.param("*", None, id="star"),
    pytest.param("src/*.py", None, id="star-ext"),
    pytest.param("src/a?.py", None, id="question"),
    pytest.param("src/[ab].py", None, id="bracket"),
    pytest.param("src/**/x.py", None, id="double-star"),
    pytest.param("eval/lexicon_*s36*.json", None, id="geoai-lexicon"),
    pytest.param("-x.py", _UNSAFE, id="leading-dash"),
    pytest.param("-*.py", _UNSAFE, id="leading-dash-glob"),
    pytest.param("../x.py", _UNSAFE, id="dotdot"),
    pytest.param("src/../*.py", _UNSAFE, id="dotdot-glob"),
    pytest.param("/abs/x.py", _UNSAFE, id="absolute"),
    pytest.param("/abs/*.py", _UNSAFE, id="absolute-glob"),
    pytest.param("a\\b.py", _UNSAFE, id="backslash"),
    pytest.param("a\\*.py", _UNSAFE, id="backslash-glob"),
    pytest.param("a\x00b.py", _UNSAFE, id="nul"),
    pytest.param("src/[a.py", _UNSAFE, id="unclosed-bracket"),
]


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    manifest = {
        "schema": dr.SCHEMA_ID, "schema_version": dr.SCHEMA_VERSION,
        "languages": ["python"],
        "rules": [{
            "id": "baseline", "topic": "baseline", "kind": "coding_convention",
            "applicability": {}, "forbid": ["unsafe_authority"],
            "payload": {"guideline_ids": ["baseline"], "severity": "error"},
        }],
    }
    path = repo / ".aiworkhub/config/development_rules.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return repo


def _create_outcome(item: str) -> str | None:
    error = core._allowed_write_path_error(item)
    return None if error is None else str(error.get("reason"))


def _amend_outcome(item: str) -> str | None:
    error = core._validate_allowed_writes_amendment_paths({"forbidden": []}, [item])
    return None if error is None else str(error.get("reason"))


def _launch_outcome(repo: Path, item: str) -> str | None:
    card = {"task_id": "T", "allowed_writes": [item], "task_category": "bugfix", "risk_tier": "low"}
    try:
        project_context._development_rules_section(repo, card, workspace_root=repo)
    except project_context.ProjectContextError as exc:
        message = str(exc)
        prefix = "allowed_writes_invalid:"
        assert message.startswith(prefix), message
        reason, _, selector = message[len(prefix):].partition(":")
        assert selector == item[:240]
        return reason
    return None


@pytest.mark.parametrize(("item", "expected"), _CORPUS)
def test_create_amend_and_launch_agree_on_accept_refuse_and_reason(tmp_path, monkeypatch, item, expected):
    repo = _repo(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    assert dr.allowed_write_refusal(item) == expected
    assert _create_outcome(item) == expected
    # A bare "*" is accepted by the selector grammar but amend's separate scope-breadth
    # policy (task_scope_contract) refuses it; that is not a grammar disagreement.
    if item != "*":
        assert _amend_outcome(item) == expected
    assert _launch_outcome(repo, item) == expected


@pytest.mark.parametrize("item", ["-x.py", "src/[a.py", "../x.py"])
def test_launch_refusal_of_a_card_selector_is_not_a_manifest_error(tmp_path, item):
    repo = _repo(tmp_path)
    card = {"task_id": "T", "allowed_writes": [item], "task_category": "bugfix", "risk_tier": "low"}
    with pytest.raises(project_context.ProjectContextError) as excinfo:
        project_context._development_rules_section(repo, card, workspace_root=repo)
    assert str(excinfo.value) == f"allowed_writes_invalid:{_UNSAFE}:{item}"


def test_a_genuinely_bad_manifest_still_reports_development_rules_invalid(tmp_path):
    repo = _repo(tmp_path)
    bad = {
        "schema": dr.SCHEMA_ID, "schema_version": dr.SCHEMA_VERSION, "languages": ["python"],
        "rules": [{
            "id": "bad", "topic": "bad", "kind": "coding_convention",
            "applicability": {"paths": ["../escape"]}, "forbid": ["x"],
            "payload": {"guideline_ids": ["bad"], "severity": "error"},
        }],
    }
    (repo / ".aiworkhub/config/development_rules.json").write_text(json.dumps(bad), encoding="utf-8")
    card = {"task_id": "T", "allowed_writes": ["src/a.py"], "task_category": "bugfix", "risk_tier": "low"}
    with pytest.raises(project_context.ProjectContextError, match=r"^development_rules_invalid:"):
        project_context._development_rules_section(repo, card, workspace_root=repo)


def test_manifest_selectors_are_no_weaker_than_the_allowed_writes_grammar():
    for value in ("-x.py", "../x", "/abs", "a\\b", "a\x00b", "x" * 300):
        with pytest.raises(dr.ManifestValidationError):
            dr._validate_path_selector(value, path="applicability.paths[0]")
        assert dr.allowed_write_refusal(value) == _UNSAFE
