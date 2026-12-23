"""mailbox.loop must not tell an armed Claude manager to start a watcher (NF-2026-03029)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import manager_mailbox, tool_guard_hook

_CLAUDE = {"provider": "claude", "session_id": "9ea55703-f15e-4c35-8253-4e0c96516781"}
_OPENCODE = {"provider": "opencode", "session_id": "ses_nf03029"}

_LEGACY_LOOP = (
    "start watch_argv (with watch_env) in the background once; when it exits a callback "
    "is pending: call {wait} with the previous reply's batch_id/lease_id as "
    "ack_batch_id/ack_lease_id, then start the watcher again"
)


def _install_stop_hook(root: Path, *, armed: bool = True) -> None:
    item = {"type": "command", "command": f"python hook.py {tool_guard_hook.WATCH_WAKE_FLAG}"}
    if armed:
        item["asyncRewake"] = True
    settings = {"hooks": {"Stop": [{"hooks": [item]}]}}
    target = root / ".claude" / "settings.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(settings), encoding="utf-8")


def _block(route, root: Path) -> dict:
    return manager_mailbox.mailbox_block(route, root)


def test_armed_claude_route_does_not_start_the_watcher(tmp_path):
    _install_stop_hook(tmp_path)
    assert tool_guard_hook.watch_wake_armed(tmp_path) is True
    block = _block(_CLAUDE, tmp_path)
    loop = block["loop"]
    assert "do not start watch_argv" in loop
    assert "Stop hook" in loop
    assert "end the turn" in loop
    assert block["wait_tool"] in loop
    assert "ack_batch_id/ack_lease_id" in loop
    assert "batch_id/lease_id" in loop
    assert "start watch_argv (with watch_env)" not in loop
    # watch_argv/watch_env stay present.
    assert block["watch_argv"] and "watch_env" in block


@pytest.mark.parametrize("armed_settings", ["missing", "unarmed", "malformed"])
def test_unarmed_claude_route_keeps_todays_text(tmp_path, armed_settings):
    if armed_settings == "unarmed":
        _install_stop_hook(tmp_path, armed=False)
    elif armed_settings == "malformed":
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text("{not json", encoding="utf-8")
    block = _block(_CLAUDE, tmp_path)
    assert block["loop"] == _LEGACY_LOOP.format(wait=block["wait_tool"])


def test_armed_hook_does_not_change_a_non_claude_route(tmp_path):
    _install_stop_hook(tmp_path)
    block = _block(_OPENCODE, tmp_path)
    assert block["provider"] == "opencode"
    assert block["loop"] == _LEGACY_LOOP.format(wait=block["wait_tool"])


def test_only_the_loop_key_differs_between_armed_and_unarmed(tmp_path):
    unarmed_root = tmp_path / "unarmed"
    armed_root = tmp_path / "armed"
    unarmed_root.mkdir()
    armed_root.mkdir()
    _install_stop_hook(armed_root)
    unarmed = _block(_CLAUDE, unarmed_root)
    armed = _block(_CLAUDE, armed_root)
    assert set(unarmed) == set(armed)
    differing = {key for key in armed if armed[key] != unarmed[key]}
    # Keys derived from the root path (argv/env/wake path) may differ by path; loop must.
    assert "loop" in differing
    for key in ("schema_id", "available", "provider", "wait_tool", "ack_tool", "alias_tools"):
        assert armed[key] == unarmed[key]
