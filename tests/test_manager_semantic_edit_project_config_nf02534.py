"""NF-2026-02534: the manager may edit AIWorkHub project config, safely.

Measured on a hosted project: the manager seat could not edit
``.aiworkhub/config/development_rules.json``, ``.aiworkhub/config/toolchains.json``
or ``.aiworkhub/quality.json`` through any sanctioned tool, because every path
under ``.aiworkhub`` was refused as state, and it fell back to a raw edit the
policy forbids.  These tests pin the replacement: config is editable, each file
is checked by its own loader after the edit, an edit the loader rejects is rolled
back byte-for-byte with the loader's error, and real state stays refused.

Run: python3 -m pytest -q tests/test_manager_semantic_edit_project_config_nf02534.py
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from aiworkhub import (  # noqa: E402
    core,
    development_rules,
    manager_ai_tools,
    manager_config_edit,
    quality_evidence,
    toolchain_registry,
)
from aiworkhub import worker_ai_tools_mcp as worker_tools  # noqa: E402

CLI = _ROOT / "scripts" / "manager_semantic_edit.py"
_SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfb"

RULES = ".aiworkhub/config/development_rules.json"
TOOLCHAINS = ".aiworkhub/config/toolchains.json"
QUALITY = ".aiworkhub/quality.json"
OTHER = ".aiworkhub/config/other.json"

_RULES_DOC = {
    "schema": development_rules.SCHEMA_ID,
    "schema_version": development_rules.SCHEMA_VERSION,
    "languages": ["python"],
    "rules": [{
        "id": "one_rule",
        "kind": "forbidden_pattern",
        "payload": {"severity": "error", "rationale_id": "because"},
    }],
}
_TOOLCHAINS_DOC = {"schema_id": toolchain_registry.REGISTRY_SCHEMA_ID, "toolchains": {}}
_QUALITY_DOC = {"checks": []}


def _text(document: object) -> str:
    return json.dumps(document, indent=2) + "\n"


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _repo(tmp_path: Path) -> Path:
    _write(tmp_path, RULES, _text(_RULES_DOC))
    _write(tmp_path, TOOLCHAINS, _text(_TOOLCHAINS_DOC))
    _write(tmp_path, QUALITY, _text(_QUALITY_DOC))
    return tmp_path


def _line_of(path: Path, needle: str) -> tuple[int, str]:
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if needle in line:
            return number, line
    raise AssertionError(f"{needle!r} not found in {path}")


@pytest.fixture(autouse=True)
def _clean_manager_state():
    manager_ai_tools._MANAGER_EDIT_SESSIONS.clear()
    manager_ai_tools._MANAGER_CONFIG_TARGETS.clear()
    manager_ai_tools._MANAGER_CONFIG_ROLLBACKS.clear()
    yield
    manager_ai_tools._MANAGER_EDIT_SESSIONS.clear()
    manager_ai_tools._MANAGER_CONFIG_TARGETS.clear()
    manager_ai_tools._MANAGER_CONFIG_ROLLBACKS.clear()


def _seat(monkeypatch, root: Path) -> None:
    route = {
        "ok": True,
        "role": "manager",
        "provider": "claude",
        "repo": str(root),
        "manager_route": {
            "provider": "claude", "session_id": _SESSION_ID, "thread_id": _SESSION_ID,
        },
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)


def _mcp_replace_line(root: Path, relative: str, needle: str, new_line: str, key: str):
    number, line = _line_of(root / relative, needle)
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path=relative, start_line=number, end_line=number,
        expected_first_line=line, expected_last_line=line,
    )
    assert prepared["ok"] is True, prepared
    return manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new=new_line + "\n", idempotency_key=key,
    )


# -- the shared helper ---------------------------------------------------------


@pytest.mark.parametrize("relative", [
    ".aiworkhub/quality.json",
    ".aiworkhub/config/development_rules.json",
    ".aiworkhub/config/toolchains.json",
    ".aiworkhub/config/anything.json",
])
def test_config_paths_are_editable(relative):
    assert manager_config_edit.is_editable_config(relative) is True


@pytest.mark.parametrize("relative", [
    ".aiworkhub/runtime/state.json",
    ".aiworkhub/runtime/manager_semantic_edit/audit_ledger.jsonl",
    ".aiworkhub/config/routing/route.json",
    ".aiworkhub/config/routing/deep/route.json",
    ".aiworkhub/config/events.jsonl",
    ".aiworkhub/config/notes.txt",
    ".aiworkhub/config",
    ".aiworkhub/quality.jsonl",
    ".aiworkhub/state.db",
    ".aiworkhub/other/quality.json",
    ".aiworkhub",
    "config/development_rules.json",
    "src/aiworkhub/manager_config_edit.py",
])
def test_everything_else_is_not_editable_config(relative):
    assert manager_config_edit.is_editable_config(relative) is False


def test_the_quality_path_is_the_quality_loaders_own_path():
    assert manager_config_edit.is_editable_config(quality_evidence.CONFIG_RELATIVE_PATH)


def test_each_valid_fixture_loads_and_other_config_must_be_an_object(tmp_path):
    root = _repo(tmp_path)
    for relative in (RULES, TOOLCHAINS, QUALITY):
        assert manager_config_edit.validate_config(root, relative) == "", relative
    _write(root, OTHER, "{}\n")
    assert manager_config_edit.validate_config(root, OTHER) == ""
    _write(root, OTHER, "[1]\n")
    assert manager_config_edit.validate_config(root, OTHER) != ""
    _write(root, OTHER, "{\"a\": NaN}\n")
    assert manager_config_edit.validate_config(root, OTHER) != ""
    _write(root, OTHER, "{")
    assert manager_config_edit.validate_config(root, OTHER) != ""


# -- the manager MCP surface ---------------------------------------------------


def test_a_valid_quality_edit_is_applied(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)

    applied = _mcp_replace_line(
        root, QUALITY, '"checks"', '  "checks": [],\n  "note": "kept"', "nf02534-q-1",
    )

    assert applied["ok"] is True, applied
    assert (root / QUALITY).read_bytes() == b'{\n  "checks": [],\n  "note": "kept"\n}\n'
    assert manager_config_edit.validate_config(root, QUALITY) == ""


def test_an_invalid_rules_edit_is_rolled_back_with_the_loader_error(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / RULES).read_bytes()

    applied = _mcp_replace_line(
        root, RULES, '"schema":', '  "schema": "not-the-schema",', "nf02534-r-1",
    )

    broken = preimage.replace(
        development_rules.SCHEMA_ID.encode(), b"not-the-schema", 1,
    )
    with pytest.raises(Exception) as loader:
        development_rules.parse_manifest_bytes(broken)
    assert applied["ok"] is False
    assert applied["rolled_back"] is True
    assert applied["reason"].startswith(f"manager_semantic_edit_config_invalid:{RULES}:")
    assert str(loader.value)[:100] in applied["reason"]
    assert len(applied["reason"]) <= 240
    assert (root / RULES).read_bytes() == preimage

    # The same key and bytes replay the refusal; they never resurrect the edit.
    number, line = _line_of(root / RULES, '"schema":')
    again = manager_ai_tools.semantic_edit_apply(
        target_id=applied["target_id"], new='  "schema": "not-the-schema",\n',
        idempotency_key="nf02534-r-1",
    )
    assert again["ok"] is False and again["rolled_back"] is True
    assert (root / RULES).read_bytes() == preimage

    # And the file is still editable afterwards, by a valid edit.
    ok = _mcp_replace_line(
        root, RULES, '"schema":', f'  "schema": "{development_rules.SCHEMA_ID}",',
        "nf02534-r-2",
    )
    assert ok["ok"] is True, ok
    assert (root / RULES).read_bytes() == preimage


def test_an_invalid_toolchains_edit_is_rolled_back_with_the_registry_error(
    tmp_path, monkeypatch,
):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / TOOLCHAINS).read_bytes()
    broken = preimage.replace(
        toolchain_registry.REGISTRY_SCHEMA_ID.encode(), b"wrong-schema", 1,
    )
    with pytest.raises(Exception) as loader:
        toolchain_registry.parse_registry(broken, root)

    applied = _mcp_replace_line(
        root, TOOLCHAINS, '"schema_id"', '  "schema_id": "wrong-schema",', "nf02534-t-1",
    )

    assert applied["ok"] is False
    assert applied["rolled_back"] is True
    assert applied["reason"] == (
        f"manager_semantic_edit_config_invalid:{TOOLCHAINS}:{loader.value}"
    )[:240]
    assert (root / TOOLCHAINS).read_bytes() == preimage


def test_an_invalid_quality_edit_is_rolled_back(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / QUALITY).read_bytes()

    applied = _mcp_replace_line(root, QUALITY, '"checks"', '  "checks": {}', "nf02534-q-2")

    assert applied["ok"] is False and applied["rolled_back"] is True
    assert applied["reason"].startswith(f"manager_semantic_edit_config_invalid:{QUALITY}:")
    assert (root / QUALITY).read_bytes() == preimage


@pytest.mark.parametrize("relative", [
    ".aiworkhub/runtime/state.json",
    ".aiworkhub/runtime/manager_semantic_edit/audit_ledger.jsonl",
    ".aiworkhub/config/routing/route.json",
    ".aiworkhub/config/events.jsonl",
    ".aiworkhub/state.db",
])
def test_state_paths_are_still_refused_by_the_manager(tmp_path, monkeypatch, relative):
    root = _repo(tmp_path)
    original = b"{\"a\": 1}\n"
    _write(root, relative, original.decode("utf-8"))
    _seat(monkeypatch, root)

    refused = manager_ai_tools.semantic_edit_prepare(
        file_path=relative, start_line=1, end_line=1,
    )

    assert refused["ok"] is False
    assert refused["reason"].startswith("manager_semantic_edit_path_is_aiworkhub_state")
    assert (root / relative).read_bytes() == original


# -- the script ----------------------------------------------------------------


def _run_cli(root: Path, *args: str, payload: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CLI), "--repo", str(root), *args],
        input=payload.encode("utf-8"), capture_output=True,
    )


def test_the_cli_refuses_and_rolls_back_an_invalid_rules_edit(tmp_path):
    root = _repo(tmp_path)
    preimage = (root / RULES).read_bytes()
    number, _line = _line_of(root / RULES, '"schema":')

    result = _run_cli(
        root, "--path", RULES, "--start", str(number), "--end", str(number),
        payload='  "schema": "not-the-schema",\n',
    )

    assert result.returncode == 1, result.stdout
    refusal = json.loads(result.stderr)
    assert refusal["ok"] is False
    assert refusal["rolled_back"] is True
    assert refusal["reason"].startswith(f"manager_semantic_edit_config_invalid:{RULES}:")
    assert (root / RULES).read_bytes() == preimage


def test_the_cli_keeps_a_valid_config_edit(tmp_path):
    root = _repo(tmp_path)

    result = _run_cli(
        root, "--path", QUALITY, "--start", "2", "--end", "2",
        payload='  "checks": [],\n  "note": "kept"\n',
    )

    assert result.returncode == 0, result.stderr
    assert (root / QUALITY).read_bytes() == b'{\n  "checks": [],\n  "note": "kept"\n}\n'


def test_the_cli_removes_a_created_config_the_loader_rejects(tmp_path):
    root = _repo(tmp_path)

    result = _run_cli(root, "--create", "--path", OTHER, payload="[1]\n")

    assert result.returncode == 1
    assert json.loads(result.stderr)["rolled_back"] is True
    assert not (root / OTHER).exists()


def test_the_cli_keeps_a_created_config_the_loader_accepts(tmp_path):
    root = _repo(tmp_path)

    result = _run_cli(root, "--create", "--path", OTHER, payload="{}\n")

    assert result.returncode == 0, result.stderr
    assert (root / OTHER).read_bytes() == b"{}\n"


# -- workers stay bound by the card ---------------------------------------------


def test_a_worker_without_the_path_in_allowed_writes_is_refused(tmp_path):
    root = _repo(tmp_path)
    preimage = (root / RULES).read_bytes()
    context = worker_tools.WorkerToolContext(
        task_id="task-nf02534",
        runner="claude_worker",
        topic="needfix_conversion",
        request_id="req-nf02534",
        repo=root,
        authority_repo=root,
        source_graph_targets=(),
        session_topic="",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        allowed_writes=("src/aiworkhub/something_else.py",),
    )
    session = worker_tools.WorkerSemanticEditSession(context)

    refused = session.prepare(file_path=RULES, start_line=2, end_line=2)

    assert refused["ok"] is False
    assert (root / RULES).read_bytes() == preimage


# -- a rollback withdraws the apply's ledger claim, under one lock ---------------

_LEDGER = ".aiworkhub/runtime/manager_semantic_edit/audit_ledger.jsonl"


def _apply_records(root: Path) -> list[dict]:
    records = [
        json.loads(line)
        for line in (root / _LEDGER).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [record for record in records if record["tool"] == "semantic_edit_apply"]


def test_a_rollback_leaves_a_compensating_ledger_record(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / RULES).read_bytes()

    applied = _mcp_replace_line(
        root, RULES, '"schema":', '  "schema": "not-the-schema",', "nf02534-l-1",
    )

    assert applied["ok"] is False and applied["rolled_back"] is True
    records = _apply_records(root)
    assert [record["ok"] for record in records] == [True, False]
    rollback = records[1]
    assert rollback["authority_state"] == "config_rollback"
    payload = rollback["payload"]
    assert payload["rolled_back"] is True
    assert payload["path"] == RULES
    assert payload["idempotency_key"] == "nf02534-l-1"
    assert payload["after_sha256"] == hashlib.sha256(preimage).hexdigest()
    assert payload["before_sha256"] == records[0]["payload"]["after_sha256"]
    assert payload["before_sha256"] != payload["after_sha256"]
    assert (root / RULES).read_bytes() == preimage


def test_a_rollback_whose_record_cannot_be_written_fails_closed(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / RULES).read_bytes()
    real_append = worker_tools._append_audit

    def _append(ctx, **kwargs):
        if kwargs.get("authority_state") == "config_rollback":
            return False
        return real_append(ctx, **kwargs)

    monkeypatch.setattr(worker_tools, "_append_audit", _append)

    number, line = _line_of(root / RULES, '"schema":')
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path=RULES, start_line=number, end_line=number,
        expected_first_line=line, expected_last_line=line,
    )
    assert prepared["ok"] is True, prepared
    new = '  "schema": "not-the-schema",\n'

    applied = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new=new, idempotency_key="nf02534-l-2",
    )

    assert applied["ok"] is False and applied["rolled_back"] is True
    assert applied["reason"] == (
        f"manager_semantic_edit_config_rollback_not_durable:{RULES}"
    )
    assert (root / RULES).read_bytes() == preimage
    # The session already holds the apply receipt: a same-key retry must replay
    # this refusal, never the session's cached success.
    retried = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new=new, idempotency_key="nf02534-l-2",
    )
    assert retried["ok"] is False and retried["idempotent_replay"] is True
    assert retried["reason"] == applied["reason"]
    assert (root / RULES).read_bytes() == preimage


def test_the_restore_runs_under_the_config_apply_lock(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _seat(monkeypatch, root)
    preimage = (root / RULES).read_bytes()
    real_restore = manager_config_edit.restore_preimage
    held: list[bool] = []

    def _restore(*args, **kwargs):
        held.append(manager_ai_tools._MANAGER_CONFIG_APPLY_LOCK.locked())
        return real_restore(*args, **kwargs)

    monkeypatch.setattr(manager_config_edit, "restore_preimage", _restore)

    applied = _mcp_replace_line(
        root, RULES, '"schema":', '  "schema": "not-the-schema",', "nf02534-k-1",
    )

    assert applied["ok"] is False and applied["rolled_back"] is True
    assert held == [True]
    assert manager_ai_tools._MANAGER_CONFIG_APPLY_LOCK.locked() is False
    assert (root / RULES).read_bytes() == preimage
