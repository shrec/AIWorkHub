"""RM-2026-00058: every manager bootstrap reply states the repository's declared rules and quality checks."""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, quality_evidence  # noqa: E402

server = importlib.import_module("aiworkhub.server")

_HINT = (
    "This repository declares no development rules or quality checks that workers and "
    "reviewers would receive; see aiworkhub_manager_development_rules."
)


@pytest.fixture(autouse=True)
def _hermetic_bootstrap(tmp_path, monkeypatch):
    """Serve manager_bootstrap against tmp_path without a SQLite store or off-request-path sweep."""

    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        core,
        "_live_manager_identity",
        lambda: {"provider": "claude", "session_id": "rm58-session", "window_id": "claude_vscode_1"},
    )
    monkeypatch.setattr(core, "_schedule_task_hygiene", lambda *, run_when_due: {"status": "stubbed"})
    monkeypatch.setattr(core, "_repository_binding_source", lambda: "stubbed")
    monkeypatch.setattr(core, "_bootstrap_task_health", lambda _root, _readiness: {"status": "stubbed"})
    monkeypatch.setattr(core, "_bootstrap_dispatcher", lambda _route, _provider: {"status": "stubbed"})
    monkeypatch.setattr(core, "_adopt_callbacks_on_bootstrap", lambda _route: {"status": "stubbed"})
    monkeypatch.setattr(core, "_active_manager_chat_record", lambda: None)
    monkeypatch.setattr(core, "_CONTRACT_DELIVERIES", {})


def _bootstrap(**kwargs):
    tool = server.aiworkhub_manager_bootstrap
    tool = getattr(tool, "fn", tool)
    return tool(**kwargs)


def _write(root: Path, relpath: str, text: str) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_valid_manifest(root: Path) -> None:
    from aiworkhub import development_rules as rules

    manifest = server._development_rules_example_manifest(rules)
    _write(root, server._DEVELOPMENT_RULES_MANIFEST_RELPATH, json.dumps(manifest))


def _write_quality_checks(root: Path, count: int = 1) -> None:
    kind = sorted(quality_evidence.DECLARED_CHECK_KINDS)[0]
    checks = [{"id": f"check_{i}", "kind": kind, "command": ["python", "-c", "pass"]} for i in range(count)]
    _write(root, quality_evidence.CONFIG_RELATIVE_PATH, json.dumps({"checks": checks}))


def _size(block) -> int:
    return len(json.dumps(block, sort_keys=True).encode("utf-8"))


def test_absent_manifest_and_config_report_absent_with_hint(tmp_path):
    reply = _bootstrap()

    block = reply["repository_rules"]
    assert block["development_rules"] == {"state": "absent"}
    assert block["quality_checks"]["config_present"] is False
    assert block["quality_checks"]["declared_check_count"] == 0
    assert block["hint"] == _HINT
    # NF-2026-02513: the toolchain registry is named on first contact too.
    assert block["toolchain_registry"]["state"] == "absent"
    assert block["toolchain_registry"]["path"] == ".aiworkhub/config/toolchains.json"
    assert "docs/GETTING_STARTED.md" in block["toolchain_registry"]["hint"]
    assert "example_manifest" not in json.dumps(block)
    assert _size(block) < 1024


def test_valid_manifest_with_checks_reports_count_and_digest_without_hint(tmp_path):
    _write_valid_manifest(tmp_path)
    _write_quality_checks(tmp_path, count=2)

    block = _bootstrap()["repository_rules"]

    rules_entry = block["development_rules"]
    assert rules_entry["state"] == "valid"
    assert rules_entry["rule_count"] == 1
    assert len(rules_entry["digest"]) == 64
    assert "reason" not in rules_entry
    assert block["quality_checks"]["declared_check_count"] == 2
    assert block["quality_checks"]["status"] == "configured"
    assert "hint" not in block
    assert _size(block) < 1024


def test_valid_manifest_without_declared_checks_still_carries_hint(tmp_path):
    _write_valid_manifest(tmp_path)

    block = _bootstrap()["repository_rules"]

    assert block["development_rules"]["state"] == "valid"
    assert block["quality_checks"]["declared_check_count"] == 0
    assert block["hint"] != _HINT
    assert "1 development rule but no quality checks" in block["hint"]


def test_malformed_manifest_is_invalid_with_reason_and_bootstrap_succeeds(tmp_path):
    _write(tmp_path, server._DEVELOPMENT_RULES_MANIFEST_RELPATH, "{not json" + "x" * 5000)
    _write_quality_checks(tmp_path)

    reply = _bootstrap()

    entry = reply["repository_rules"]["development_rules"]
    assert entry["state"] == "invalid"
    assert entry["reason"]
    assert "rule_count" not in entry and "digest" not in entry
    assert reply["repository_rules"]["hint"] == _HINT
    assert "toolsearch_select" in reply
    assert _size(reply["repository_rules"]) < 1024


def test_malformed_quality_config_is_invalid_with_reason_and_bootstrap_succeeds(tmp_path):
    _write_valid_manifest(tmp_path)
    _write(tmp_path, quality_evidence.CONFIG_RELATIVE_PATH, "{" + "y" * 5000)

    reply = _bootstrap()

    quality = reply["repository_rules"]["quality_checks"]
    assert quality["status"] == "invalid"
    assert quality["reason"]
    hint = reply["repository_rules"]["hint"]
    assert "no development rules" not in hint
    assert "1 development rule but its quality checks in" in hint
    assert "are invalid" in hint
    assert "toolsearch_select" in reply
    assert _size(reply["repository_rules"]) < 1024


def test_both_malformed_stay_under_one_kilobyte(tmp_path):
    _write(tmp_path, server._DEVELOPMENT_RULES_MANIFEST_RELPATH, "[" * 9000)
    _write(tmp_path, quality_evidence.CONFIG_RELATIVE_PATH, '{"checks": "' + "z" * 9000)

    block = _bootstrap()["repository_rules"]

    assert block["development_rules"]["state"] == "invalid"
    assert block["quality_checks"]["status"] == "invalid"
    assert _size(block) < 1024


def test_block_is_on_first_compact_and_diagnostics_replies(tmp_path):
    first = _bootstrap()
    compact = _bootstrap()
    diagnostics = _bootstrap(include_diagnostics=True)

    assert first["contract_delivered"] is True
    assert compact["contract_delivered"] is False
    assert compact["include_diagnostics"] is False
    for reply in (first, compact, diagnostics):
        assert set(reply["repository_rules"]) >= {"development_rules", "quality_checks"}
        assert reply["repository_rules"]["development_rules"]["state"] == "absent"


def test_core_manager_bootstrap_adds_no_block_and_reads_no_rule_files(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("core.manager_bootstrap must not read repository rule files")

    monkeypatch.setattr(server, "_development_rules_report", forbidden)
    monkeypatch.setattr(quality_evidence, "repo_config_status", forbidden)
    monkeypatch.setattr(quality_evidence, "load_repo_config", forbidden)

    for kwargs in ({"bootstrap_call": True}, {}):
        reply = core.manager_bootstrap(**kwargs)
        assert "repository_rules" not in reply


def test_building_the_block_never_raises(monkeypatch):
    def boom_report(*_args, **_kwargs):
        raise RuntimeError("report exploded")

    def boom_status(*_args, **_kwargs):
        raise OSError("status exploded")

    monkeypatch.setattr(server, "_development_rules_report", boom_report)
    monkeypatch.setattr(quality_evidence, "repo_config_status", boom_status)

    block = _bootstrap()["repository_rules"]

    assert block["development_rules"]["state"] == "unknown"
    assert "report exploded" in block["development_rules"]["reason"]
    assert block["quality_checks"]["status"] == "unknown"
    assert block["hint"] == _HINT


def test_unreadable_repo_root_degrades_to_unknown(monkeypatch):
    def no_root():
        raise RuntimeError("no repository bound")

    monkeypatch.setattr(server.core, "repo_root", no_root)

    block = server._bootstrap_repository_rules()

    assert block["development_rules"]["state"] == "unknown"
    assert "no repository bound" in block["development_rules"]["reason"]
    assert block["hint"] == _HINT
