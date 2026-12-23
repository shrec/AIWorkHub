"""NF-2026-00683: one canonical bounded-preview and one transition helper."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import project_context, task_engine, task_store, worker_ai_tools_mcp


def test_preview_value_truncates_depth_strings_and_lists() -> None:
    long_text = "x" * 800
    assert worker_ai_tools_mcp.preview_value(long_text) == "x" * 768 + "…"
    assert worker_ai_tools_mcp.preview_value([1, 2, 3, 4, 5]) == [1, 2, 3]
    assert worker_ai_tools_mcp.preview_value([1, 2], depth=3) == {
        "truncated": True,
        "original_items": 2,
    }
    assert worker_ai_tools_mcp.preview_value({"a": 1}, depth=3) == {
        "truncated": True,
        "original_keys": 1,
    }


def test_ordered_mapping_keys_puts_semantic_keys_first_then_sorted() -> None:
    value = {"zeta": 1, "alpha": 2, "name": 3, "kind": 4}
    assert worker_ai_tools_mcp.ordered_mapping_keys(value) == [
        "name", "kind", "alpha", "zeta",
    ]


def test_project_context_uses_the_worker_canonical_preview(monkeypatch) -> None:
    seen: list[str] = []
    real = worker_ai_tools_mcp.preview_value

    def spy(value, depth=0):
        seen.append("called")
        return real(value, depth)

    monkeypatch.setattr(worker_ai_tools_mcp, "preview_value", spy)
    payload = {
        "schema_id": "s",
        "ok": True,
        "ranked_symbols": [{"name": f"n{i}", "signature": "y" * 700} for i in range(200)],
    }
    text = json.dumps(payload)
    bounded, truncated = project_context._canonical_json_output(
        "source_graph", text, max_bytes=2048
    )
    assert truncated is True
    assert seen, "project_context must reuse worker_ai_tools_mcp.preview_value"
    assert len(bounded.encode("utf-8")) <= 2048
    wrapper = json.loads(bounded)
    assert wrapper["schema_id"] == "aiworkhub.task_mcp.bounded_json_preview.v1"
    assert wrapper["truncated"] is True
    assert "ranked_symbols" in wrapper["preview"]


def test_no_local_preview_copies_remain() -> None:
    for module in (project_context, worker_ai_tools_mcp):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert source.count("def preview_value(") == (
            1 if module is worker_ai_tools_mcp else 0
        )
        assert source.count("def ordered_mapping_keys(") == (
            1 if module is worker_ai_tools_mcp else 0
        )


@pytest.mark.parametrize(
    ("call", "label"),
    [
        (lambda r: task_engine.mark_launch_failed(r, "T-1", "run", reason="r"),
         ["launch-failed", "T-1", "--runner", "run"]),
        (lambda r: task_engine.mark_terminal_failure(r, "T-1", "run", "sub"),
         ["terminal-failure", "T-1", "--runner", "run", "--substatus", "sub"]),
        (lambda r: task_engine.mark_review_workspace_missing(
            r, "T-1", "run", "req-1", reason="r"),
         ["review-workspace-missing", "T-1", "--request-id", "req-1"]),
    ],
)
def test_transition_helper_store_error_and_not_ok_paths(
    monkeypatch, tmp_path: Path, call, label
) -> None:
    def boom(*_args, **_kwargs):
        raise task_store.TaskStoreError("store_down")

    for name in ("mark_launch_failed", "mark_terminal_failure", "mark_review_workspace_missing"):
        monkeypatch.setattr(task_store, name, boom)
    result = call(tmp_path)
    assert result == {
        "ok": False,
        "returncode": 1,
        "command": label,
        "stdout": "",
        "stderr": "store_down",
        "callback_enqueued": False,
    }

    for name in ("mark_launch_failed", "mark_terminal_failure", "mark_review_workspace_missing"):
        monkeypatch.setattr(task_store, name, lambda *a, **k: (False, "not_claimed"))
    result = call(tmp_path)
    assert result["ok"] is False
    assert result["returncode"] == 1
    assert result["command"] == label
    assert result["stderr"] == "not_claimed"
    assert result["callback_enqueued"] is False
    assert json.loads(result["stdout"]) == {"task_id": "T-1", "status": "not_claimed"}
