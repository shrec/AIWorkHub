"""The manager development rules tool reports absent, valid and invalid manifests."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import development_rules, mcp_tool_metadata, server  # noqa: E402

_TOOL = "aiworkhub_manager_development_rules"
_ABSENT_NOTE = "No development rules manifest: workers and reviewers receive no repository rules."


def _manifest_path(repo: Path) -> Path:
    return repo / ".aiworkhub" / "config" / "development_rules.json"


def _write(repo: Path, data: bytes) -> None:
    path = _manifest_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _two_rule_manifest() -> dict:
    return {
        "schema": development_rules.SCHEMA_ID,
        "schema_version": development_rules.SCHEMA_VERSION,
        "languages": ["python"],
        "rules": [
            {
                "id": "zeta_rule",
                "topic": "zeta_topic",
                "kind": "forbidden_pattern",
                "applicability": {"languages": ["python"], "paths": ["src/*"], "risk_levels": ["high"]},
                "allow": ["safe_thing"],
                "forbid": ["bad_thing", "worse_thing"],
                "payload": {"severity": "error", "rationale_id": "because"},
            },
            {
                "id": "alpha_rule",
                "kind": "coding_convention",
                "payload": {"guideline_ids": ["one", "two"], "severity": "warning"},
            },
        ],
    }


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    return tmp_path


def test_tool_is_registered_callable_on_the_manager_profile():
    entry = mcp_tool_metadata.MCP_TOOL_PROFILES[_TOOL]
    assert entry == {mcp_tool_metadata.MCP_PROFILE_MANAGER: mcp_tool_metadata.MCP_VISIBILITY_CALLABLE}
    assert server.aiworkhub_manager_development_rules.__name__ == _TOOL
    assert server.aiworkhub_manager_development_rules.__doc__.startswith("MANAGER READ:")


def test_absent_manifest_returns_round_trippable_example(repo):
    report = server.aiworkhub_manager_development_rules()
    assert report["schema_id"] == "aiworkhub.development_rules_report.v1"
    assert report["state"] == "absent"
    assert report["path"] == ".aiworkhub/config/development_rules.json"
    assert report["message"] == _ABSENT_NOTE
    example = report["example_manifest"]
    manifest = development_rules.parse_manifest_bytes(json.dumps(example).encode("utf-8"))
    assert len(manifest.rules) == 1
    assert manifest.rules[0].kind is development_rules.RuleKind.CODING_CONVENTION
    assert not _manifest_path(repo).exists()


def test_valid_manifest_folds_bodies_by_default(repo):
    raw = json.dumps(_two_rule_manifest()).encode("utf-8")
    _write(repo, raw)
    expected = development_rules.parse_manifest_bytes(raw)

    report = server.aiworkhub_manager_development_rules()

    assert report["state"] == "valid"
    assert report["rule_count"] == 2
    assert report["schema_version"] == development_rules.SCHEMA_VERSION
    assert report["manifest_digest"] == development_rules.canonical_digest(expected)
    assert [row["id"] for row in report["rules"]] == ["alpha_rule", "zeta_rule"]
    zeta = report["rules"][1]
    assert zeta["topic"] == "zeta_topic"
    assert zeta["kind"] == "forbidden_pattern"
    assert zeta["applicability"]["risk_levels"] == ["high"]
    assert zeta["applicability"]["paths"] == ["src/*"]
    forbid_digest = hashlib.sha256(
        json.dumps(["bad_thing", "worse_thing"], sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert zeta["forbid"] == {"count": 2, "sha256": forbid_digest}
    assert set(zeta["allow"]) == {"count", "sha256"}
    assert set(zeta["payload"]) == {"count", "sha256"}
    assert report["rules"][0]["topic"] == "alpha_rule"


def test_valid_manifest_full_returns_bodies(repo):
    _write(repo, json.dumps(_two_rule_manifest()).encode("utf-8"))
    report = server.aiworkhub_manager_development_rules(full=True)
    zeta = report["rules"][1]
    assert zeta["allow"] == ["safe_thing"]
    assert zeta["forbid"] == ["bad_thing", "worse_thing"]
    assert zeta["payload"] == {"severity": "error", "rationale_id": "because"}


def test_malformed_manifest_is_invalid_with_bounded_reason(repo):
    _write(repo, b"{not json" + b"x" * 5000)
    report = server.aiworkhub_manager_development_rules()
    assert report["state"] == "invalid"
    assert 0 < len(report["reason"]) <= 500
    assert "example_manifest" not in report


def test_schema_violation_is_invalid(repo):
    broken = _two_rule_manifest()
    broken["schema_version"] = "9.9.9"
    _write(repo, json.dumps(broken).encode("utf-8"))
    report = server.aiworkhub_manager_development_rules()
    assert report["state"] == "invalid"
    assert report["reason_code"] == development_rules.ReasonCode.UNSUPPORTED_SCHEMA_VERSION.value
    assert len(report["reason"]) <= 500


def test_oversized_manifest_is_invalid(repo):
    _write(repo, b" " * (2 * 1024 * 1024 + 1))
    report = server.aiworkhub_manager_development_rules()
    assert report["state"] == "invalid"
    assert "too_large" in report["reason"]
    assert len(report["reason"]) <= 500


def test_unreadable_manifest_is_invalid_not_raised(repo):
    _manifest_path(repo).mkdir(parents=True)
    report = server.aiworkhub_manager_development_rules()
    assert report["state"] == "invalid"
    assert report["reason"]


def test_repo_root_failure_is_invalid_not_raised(monkeypatch):
    def boom():
        raise RuntimeError("no repository")

    monkeypatch.setattr(server.core, "repo_root", boom)
    report = server.aiworkhub_manager_development_rules()
    assert report["state"] == "invalid"
    assert "no repository" in report["reason"]


def test_tool_never_writes(repo):
    server.aiworkhub_manager_development_rules()
    assert list(repo.iterdir()) == []
