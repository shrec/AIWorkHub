"""NF-2026-03226: the manager edits one range in ONE call, with the same gates as two calls.

Run: python3 -m pytest -q tests/test_manager_one_call_edit_nf03226.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

from aiworkhub import core, manager_ai_tools  # noqa: E402

_SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfc"
QUALITY = ".aiworkhub/quality.json"
_QUALITY_TEXT = json.dumps({"checks": []}, indent=2) + "\n"
_PLAIN = "alpha\nbeta\ngamma\n"


@pytest.fixture(autouse=True)
def _clean_manager_state():
    def clear() -> None:
        manager_ai_tools._MANAGER_EDIT_SESSIONS.clear()
        manager_ai_tools._MANAGER_CONFIG_TARGETS.clear()
        manager_ai_tools._MANAGER_CONFIG_ROLLBACKS.clear()
        manager_ai_tools._MANAGER_ONE_CALL_CONFIG_EDITS.clear()

    clear()
    yield
    clear()


def _seat(monkeypatch, root: Path, *, writes: bool = True) -> None:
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
    monkeypatch.setattr(core, "writes_allowed", lambda: writes)


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _one_call(relative: str, line: int, text: str, new: str, key: str):
    return manager_ai_tools.semantic_edit_apply(
        file_path=relative, start_line=line, end_line=line,
        expected_first_line=text, expected_last_line=text,
        new=new, idempotency_key=key,
    )


def test_one_call_edits_a_file_and_a_repeat_is_a_noop_replay(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, "src/a.txt", _PLAIN)
    first = _one_call("src/a.txt", 2, "beta", "BETA\n", "nf03226-plain")
    assert first["ok"] is True and first["mode"] == "one_shot", first
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"
    again = _one_call("src/a.txt", 2, "beta", "BETA\n", "nf03226-plain")
    assert again["ok"] is True and again["idempotent_replay"] is True, again
    assert again["mode"] == "one_shot"
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


def test_two_call_form_behaves_as_before(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, "src/a.txt", _PLAIN)
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="src/a.txt", start_line=2, end_line=2,
        expected_first_line="beta", expected_last_line="beta",
    )
    assert prepared["ok"] is True, prepared
    applied = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="BETA\n", idempotency_key="nf03226-two",
    )
    assert applied["ok"] is True and applied.get("mode") != "one_shot", applied
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


def test_one_call_may_leave_out_an_edge_line_it_named_and_two_calls_may_not(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, "src/a.txt", _PLAIN)
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="src/a.txt", start_line=1, end_line=3,
        expected_first_line="alpha", expected_last_line="gamma",
    )
    refused = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], new="beta\ngamma\n", idempotency_key="edge-two",
    )
    assert refused["reason"] == "semantic_edit_range_edge_dropped:0:head"
    assert path.read_text(encoding="utf-8") == _PLAIN

    applied = manager_ai_tools.semantic_edit_apply(
        file_path="src/a.txt", start_line=1, end_line=3,
        expected_first_line="alpha", expected_last_line="gamma",
        new="beta\ngamma\n", idempotency_key="edge-one",
    )
    assert applied["ok"] is True, applied
    assert applied["edge_dropped"] == [{"range_index": 0, "edge": "head", "dropped_lines": ["1\talpha"]}]
    assert path.read_text(encoding="utf-8") == "beta\ngamma\n"


def test_missing_and_mixed_inputs_are_refused_naming_the_fields(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, "src/a.txt", _PLAIN)
    missing = manager_ai_tools.semantic_edit_apply(
        file_path="src/a.txt", start_line=2, new="BETA\n", idempotency_key="nf03226-miss",
    )
    assert missing["ok"] is False
    assert "end_line" in json.dumps(missing) and "expected_first_line" in json.dumps(missing)
    nothing = manager_ai_tools.semantic_edit_apply(new="x\n", idempotency_key="nf03226-none")
    assert nothing["ok"] is False and "file_path" in json.dumps(nothing)
    prepared = manager_ai_tools.semantic_edit_prepare(
        file_path="src/a.txt", start_line=2, end_line=2,
        expected_first_line="beta", expected_last_line="beta",
    )
    mixed = manager_ai_tools.semantic_edit_apply(
        target_id=prepared["target_id"], file_path="src/a.txt",
        new="BETA\n", idempotency_key="nf03226-mixed",
    )
    assert mixed["ok"] is False and "file_path" in json.dumps(mixed)
    assert path.read_text(encoding="utf-8") == _PLAIN


@pytest.mark.parametrize("relative", [
    ".git/config",
    ".aiworkhub/runtime/state.txt",
    "../outside.txt",
    "ABSOLUTE",
])
def test_a_path_outside_the_edit_scope_is_refused_and_writes_nothing(
    tmp_path, monkeypatch, relative
):
    root = tmp_path / "repo"
    root.mkdir()
    _seat(monkeypatch, root)
    _write(root, ".git/config", _PLAIN)
    _write(root, ".aiworkhub/runtime/state.txt", _PLAIN)
    outside = _write(tmp_path, "outside.txt", _PLAIN)
    absolute = _write(root, "src/abs.txt", _PLAIN)
    if relative == "ABSOLUTE":
        relative = str(absolute)
    reply = _one_call(relative, 2, "beta", "BETA\n", "nf03226-scope")
    assert reply["ok"] is False, reply
    for path in (root / ".git/config", root / ".aiworkhub/runtime/state.txt", outside, absolute):
        assert path.read_text(encoding="utf-8") == _PLAIN, path


def test_a_closed_write_gate_refuses_a_one_call_edit(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path, writes=False)
    path = _write(tmp_path, "src/a.txt", _PLAIN)
    reply = _one_call("src/a.txt", 2, "beta", "BETA\n", "nf03226-gate")
    assert reply["ok"] is False and reply["error"] == "write_gate_closed", reply
    assert path.read_text(encoding="utf-8") == _PLAIN


def test_a_valid_config_one_call_edit_is_kept_and_replays(tmp_path, monkeypatch):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, QUALITY, _QUALITY_TEXT)
    first = _one_call(QUALITY, 2, '  "checks": []', '  "checks": [],\n  "x": 1\n', "nf03226-cfg-ok")
    assert first["ok"] is True and first["mode"] == "one_shot", first
    kept = path.read_bytes()
    assert b'"x": 1' in kept
    again = _one_call(QUALITY, 2, '  "checks": []', '  "checks": [],\n  "x": 1\n', "nf03226-cfg-ok")
    assert again["ok"] is True and again["idempotent_replay"] is True, again
    assert path.read_bytes() == kept


def test_a_config_edit_the_loader_rejects_is_rolled_back_and_the_refusal_replays(
    tmp_path, monkeypatch
):
    _seat(monkeypatch, tmp_path)
    path = _write(tmp_path, QUALITY, _QUALITY_TEXT)
    before = path.read_bytes()
    first = _one_call(QUALITY, 2, '  "checks": []', '  "checks": {}\n', "nf03226-cfg-bad")
    assert first["ok"] is False and first["rolled_back"] is True, first
    assert path.read_bytes() == before
    again = _one_call(QUALITY, 2, '  "checks": []', '  "checks": {}\n', "nf03226-cfg-bad")
    assert again["ok"] is False and again["rolled_back"] is True, again
    assert again["idempotent_replay"] is True
    assert path.read_bytes() == before
