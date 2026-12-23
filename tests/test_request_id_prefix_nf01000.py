"""NF-2026-01000: request-id tools accept the 8-character prefix replies display."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import process_event_ledger, process_launcher, server, server_ext5

FULL_A = "a1b2c3d4" + "0" * 24
FULL_B = "a1b2c3d4" + "1" * 24
FULL_C = "ffeeddcc" + "2" * 24


def _ledger(tmp_path: Path, *request_ids: str) -> Path:
    path = tmp_path / "process.jsonl"
    rows = [{"request_id": rid, "state": "running", "event": "launch"} for rid in request_ids]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    process_event_ledger.reset_latest_event_cache()
    return path


@pytest.fixture(autouse=True)
def _clean_cache():
    process_event_ledger.reset_latest_event_cache()
    yield
    process_event_ledger.reset_latest_event_cache()


def _use_ledger(monkeypatch, path: Path) -> None:
    manager = SimpleNamespace(process_log_path=path)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)


def test_unique_prefix_resolves_to_full_id(tmp_path, monkeypatch):
    _use_ledger(monkeypatch, _ledger(tmp_path, FULL_A, FULL_C))
    assert server._request_id_for_tool(FULL_C[:8], "", prefer="launch", tool="t") == (
        FULL_C,
        "caller",
        None,
    )


def test_ambiguous_prefix_refuses_with_at_most_five_candidates(tmp_path, monkeypatch):
    ids = ["a1b2c3d4" + f"{index:024x}" for index in range(7)]
    _use_ledger(monkeypatch, _ledger(tmp_path, *ids))
    resolved, source, refusal = server._request_id_for_tool(
        "a1b2c3d4", "", prefer="launch", tool="aiworkhub_agent_task_status"
    )
    assert resolved == "" and source == "caller"
    assert refusal is not None and refusal["ok"] is False
    assert refusal["error"] == "request_id_prefix_ambiguous"
    assert refusal["candidates"] == sorted(ids)[:5]
    assert refusal["candidate_count"] == 7


def test_unknown_prefix_is_left_for_not_found(tmp_path, monkeypatch):
    _use_ledger(monkeypatch, _ledger(tmp_path, FULL_A))
    assert server._request_id_for_tool("deadbeef", "", prefer="launch", tool="t") == (
        "deadbeef",
        "caller",
        None,
    )


def test_full_id_takes_no_ledger_lookup(monkeypatch):
    def _boom():
        raise AssertionError("ledger consulted for a full id")

    monkeypatch.setattr(process_launcher, "default_manager", _boom)
    assert server._request_id_for_tool(FULL_A, "", prefer="launch", tool="t")[0] == FULL_A


@pytest.mark.parametrize("value", ["a1b2c3d", "A1B2C3D4", "a1b2c3dz", "task-id"])
def test_short_uppercase_or_non_hex_values_are_not_prefixes(tmp_path, value):
    path = _ledger(tmp_path, FULL_A)
    assert server_ext5.resolve_request_id_prefix(value, "t", log_path=path) == (value, None)


def test_missing_ledger_keeps_not_found_behaviour(tmp_path):
    missing = tmp_path / "absent.jsonl"
    assert server_ext5.resolve_request_id_prefix("a1b2c3d4", "t", log_path=missing) == (
        "a1b2c3d4",
        None,
    )
