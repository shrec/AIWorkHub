"""NF-2026-03243: a file indexed before its glob entered ``deny_read`` is named by no query mode.

The index keeps the row until the next refresh. Every mode (worker wrapper and
manager query alike) must drop the denied path and the symbols defined only in
it, or refuse the query by name, even though nothing refreshed the index.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import manager_ai_tools as manager
from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository

DENIED = "secret/vault.py"
RULE = "secret/**"
APP = "src/app.py"
# Symbols that exist only in the denied file.
VAULT_SYMBOL = "vault_unlock"
HIDDEN_SYMBOL = "hidden_helper_nf03243"
FILES = {
    DENIED: (
        f"def {HIDDEN_SYMBOL}():\n    return 1\n\n\n"
        f"def {VAULT_SYMBOL}():\n    return {HIDDEN_SYMBOL}()\n"
    ),
    APP: (
        f"from secret.vault import {VAULT_SYMBOL}\n\n\n"
        f"def app_entry():\n    return {VAULT_SYMBOL}()\n"
    ),
}


def _write_policy(root: Path, deny_read: list[str] | None) -> None:
    payload: dict[str, Any] = {
        "schema_id": sg.POLICY_SCHEMA_ID,
        "revision": 1,
        "exclude_dirs": [],
        "exclude_globs": [],
        "disabled_languages": [],
    }
    if deny_read is not None:
        payload["deny_read"] = deny_read
    config = sg.ignore_config_path(root)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="deny_all_modes")
    for relative, text in FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    sg.build_index(root, incremental=False)
    w._source_graph_cache_clear()
    return root


def _ctx(root: Path, home: Path) -> w.WorkerToolContext:
    runtime = w.generate_worker_mcp_runtime(
        home=home, request_id="req_nf03243", task_id="TASK_NF03243", runner="claude_nf03243",
        topic="task_mcp", repo=root, authority_repo=root,
        source_graph_targets=[], session_topic="NF-2026-03243 deny all modes",
        package_import_root=w.resolve_host_package_import_root(),
    )
    return w.WorkerToolContext(
        task_id="TASK_NF03243", runner="claude_nf03243", topic="task_mcp",
        request_id="req_nf03243", repo=root, authority_repo=root,
        source_graph_targets=(), session_topic="NF-2026-03243 deny all modes",
        audit_ledger_path=runtime.audit_ledger_path,
        audit_hmac_key_path=runtime.audit_hmac_key_path,
    )


def _worker_query(ctx: w.WorkerToolContext, mode: str, query: str) -> dict[str, Any]:
    return w.source_graph_query(ctx, mode=mode, query=query)


def _manager_query_for(ctx: w.WorkerToolContext, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        manager, "_manager_context", lambda **_kwargs: (ctx, {"verified": True}),
    )

    def query(mode: str, text: str) -> dict[str, Any]:
        return manager.source_graph_query(mode=mode, query=text)

    return query


def _stable(reply: dict[str, Any]) -> dict[str, Any]:
    """The reply without per-call identity (receipt id, cache flags, manager envelope)."""

    drop = {"receipt_id", "cache_hit", "cache_receipt", "manager", "surface", "workflow_stage",
            "workflow_stage_source"}
    return {key: value for key, value in reply.items() if key not in drop}


def _assert_denied_absent(reply: dict[str, Any], *, mode: str, text: str, surface: str) -> None:
    dumped = json.dumps(reply, sort_keys=True)
    where = f"{surface}:{mode}:{text}"
    assert "secret/" not in dumped, where
    assert "vault.py" not in dumped, where
    # ``app.py`` legitimately calls ``vault_unlock``; only a symbol that no
    # allowed file mentions proves the denied file's rows were dropped.
    assert HIDDEN_SYMBOL not in dumped or text == HIDDEN_SYMBOL, where


@pytest.mark.parametrize("text", ["app_entry", VAULT_SYMBOL, HIDDEN_SYMBOL])
def test_every_mode_drops_a_newly_denied_file_before_refresh(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str,
) -> None:
    ctx = _ctx(repo, tmp_path / "home")
    manager_query = _manager_query_for(ctx, monkeypatch)
    # Indexed above with no policy; the glob is declared afterwards, no refresh.
    _write_policy(repo, [RULE])
    modes = list(w.SOURCE_GRAPH_MODES)
    assert {"trace", "impact", "deps", "calls", "symbols", "hotspots", "complexity",
            "testmap", "summarize", "function"} <= set(modes)

    for mode in modes:
        w._source_graph_cache_clear()
        _assert_denied_absent(_worker_query(ctx, mode, text), mode=mode, text=text, surface="worker")
        w._source_graph_cache_clear()
        _assert_denied_absent(manager_query(mode, text), mode=mode, text=text, surface="manager")


def test_scrubbed_reply_does_not_count_dropped_rows(repo: Path, tmp_path: Path) -> None:
    ctx = _ctx(repo, tmp_path / "home")
    before = _worker_query(ctx, "symbols", VAULT_SYMBOL)
    _write_policy(repo, [RULE])
    w._source_graph_cache_clear()
    after = _worker_query(ctx, "symbols", VAULT_SYMBOL)
    assert "vault.py" not in json.dumps(after)
    assert after["hit_count"] <= before["hit_count"], json.dumps(after["content"])[:3000]
    assert before["hit_count"] - after["hit_count"] >= 1, json.dumps(before["content"])[:3000]
    for key, value in after["content"].items():
        if isinstance(value, list) and key in {"matches", "symbols"}:
            assert after["hit_count"] >= len(value), key


@pytest.mark.parametrize("mode", ["hotspots", "trace"])
def test_empty_deny_read_leaves_a_reply_unchanged(repo: Path, tmp_path: Path, mode: str) -> None:
    ctx = _ctx(repo, tmp_path / "home")
    w._source_graph_cache_clear()
    without_policy = _stable(_worker_query(ctx, mode, "app_entry"))
    _write_policy(repo, [])
    w._source_graph_cache_clear()
    empty_policy = _stable(_worker_query(ctx, mode, "app_entry"))
    assert empty_policy == without_policy
    # No globs: the scrub helper hands back the very same object.
    payload = {"edges": [{"file_path": DENIED}]}
    assert sg._deny_scrub_payload(payload, ()) is payload


def test_direct_query_of_a_denied_file_is_still_refused_by_name(repo: Path, tmp_path: Path) -> None:
    ctx = _ctx(repo, tmp_path / "home")
    _write_policy(repo, [RULE])
    w._source_graph_cache_clear()
    reply = w.source_graph_query(ctx, mode="file", query=DENIED, target=DENIED)
    dumped = json.dumps(reply)
    assert HIDDEN_SYMBOL not in dumped
    assert RULE in dumped or reply.get("ok") is False
