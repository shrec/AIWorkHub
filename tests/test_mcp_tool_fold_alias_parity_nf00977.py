"""NF-2026-00977: folded read-only tools keep their exact replies under the old name.

aiworkhub_task_review_summarize folds into aiworkhub_review_packet(view="checklist") and
aiworkhub_task_review_queue into aiworkhub_completion_inbox. Both old names stay callable by
exact name until 0.14.0 (MCP_FOLDED_TOOL_ALIASES), unlisted on manager, and reply byte for byte
as before the fold. The banner and ToolSearch names stay listed.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import __version__, core, mcp_tool_metadata, review_summarizer, server  # noqa: E402
from aiworkhub.manager_toolsearch_names import MANAGER_TOOLSEARCH_SELECT_NAMES  # noqa: E402

_FOLDED = {
    "aiworkhub_task_review_summarize": "aiworkhub_review_packet",
    "aiworkhub_task_review_queue": "aiworkhub_completion_inbox",
}
_TOOL_TOKEN = re.compile(r"\baiworkhub_[a-z0-9_]+\b")

# A non-empty summarizer reply, so the task_ids filter and batch_label paths really run.
_SUMMARY = {
    "ok": True,
    "readonly": True,
    "review_queue_count": 3,
    "groups": [
        {"topic": "alpha", "runner": "claude", "task_ids": ["T-1", "T-2"]},
        {"topic": "beta", "runner": "codex", "task_ids": ["T-3"]},
    ],
    "codex_review_checklist": [
        {"task_id": "T-1", "validation": ["python -m pytest a"], "allowed_writes_count": 2},
        {"task_id": "T-2", "validation": ["python -m pytest b"], "allowed_writes_count": 1},
        {"task_id": "T-3", "validation": [], "allowed_writes_count": 0},
    ],
}


def _bytes(reply: Any) -> bytes:
    # Insertion order kept (no sort_keys): byte-identical means the same keys in the same order.
    return json.dumps(reply, ensure_ascii=False, default=str).encode("utf-8")


def _pre_fold_summarize(task_ids: list[str] | None, batch_label: str | None) -> dict[str, Any]:
    """The aiworkhub_task_review_summarize body as it stood before NF-2026-00977."""
    result = review_summarizer.summarize_review_queue()
    if task_ids:
        result["codex_review_checklist"] = [
            c for c in result.get("codex_review_checklist", []) if c.get("task_id") in task_ids
        ]
        result["filtered_by_task_ids"] = True
        result["requested_task_ids"] = task_ids
    if batch_label:
        result["batch_label"] = batch_label
    result["server_tool"] = "aiworkhub_task_review_summarize"
    result["contract"] = "B111_v1_readonly_server_wiring"
    return result


@pytest.fixture
def summary_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_summarizer, "summarize_review_queue", lambda: copy.deepcopy(_SUMMARY))


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"task_ids": ["T-1", "T-3"]},
        {"task_ids": []},
        {"batch_label": "nf00977"},
        {"task_ids": ["T-2"], "batch_label": "nf00977"},
        {"task_ids": ["T-missing"]},
    ],
    ids=["unfiltered", "filtered", "empty_ids", "label", "filtered_label", "no_match"],
)
def test_review_packet_checklist_is_byte_identical_to_the_folded_alias(summary_queue: None, kwargs: dict) -> None:
    alias = server.aiworkhub_task_review_summarize(**kwargs)
    owner = server.aiworkhub_review_packet(view="checklist", **kwargs)
    pre_fold = _pre_fold_summarize(kwargs.get("task_ids"), kwargs.get("batch_label"))
    assert _bytes(alias) == _bytes(owner) == _bytes(pre_fold)
    assert alias["server_tool"] == "aiworkhub_task_review_summarize"
    assert mcp_tool_metadata.MCP_ALIAS_REPLY_KEY not in alias
    assert mcp_tool_metadata.DEPRECATED_ALIAS_REPLY_KEY not in alias


def test_review_packet_checklist_matches_the_alias_on_the_real_summarizer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        review_summarizer,
        "_collect_review_cards",
        lambda run, show: ("TASK review queue: empty", [], [], []),
    )
    kwargs = {"task_ids": ["T-nf00977"], "batch_label": "nf00977"}
    alias = server.aiworkhub_task_review_summarize(**kwargs)
    owner = server.aiworkhub_review_packet(view="checklist", **kwargs)
    assert _bytes(alias) == _bytes(owner)
    assert alias["batch_label"] == "nf00977" and alias["requested_task_ids"] == ["T-nf00977"]


def test_review_packet_view_refusals_and_unchanged_packet_default() -> None:
    schema = server.completion_inbox.REVIEW_PACKET_SCHEMA_ID
    assert server.aiworkhub_review_packet() == {
        "schema_id": schema,
        "ok": False,
        "readonly": True,
        "error": "request_id_or_request_ids_required",
    }
    assert server.aiworkhub_review_packet(view="bogus") == {  # type: ignore[arg-type]
        "schema_id": schema,
        "ok": False,
        "readonly": True,
        "error": "unknown_view",
        "view": "bogus",
        "accepted": ["packet", "checklist"],
    }
    for kwargs in ({"request_id": "r1"}, {"task_id": "T-1"}, {"request_ids": ["r1"]}):
        refused = server.aiworkhub_review_packet(view="checklist", **kwargs)
        assert refused["error"] == "checklist_view_takes_task_ids_not_request_ids", kwargs
        assert refused["ok"] is False and refused["readonly"] is True
    for kwargs in ({"task_ids": ["T-1"]}, {"batch_label": "b"}):
        refused = server.aiworkhub_review_packet(request_id="r1", **kwargs)
        assert refused["error"] == "task_ids_and_batch_label_need_view_checklist", kwargs
    # MCP clients send [] for an omitted array: it is absent in the packet view too.
    assert server.aiworkhub_review_packet(task_ids=[])["error"] == "request_id_or_request_ids_required"


def test_task_review_queue_alias_reply_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    queue = {"ok": True, "returncode": 0, "command": ["taskctl", "review"], "stdout": "T-1\nT-2\n", "stderr": ""}
    monkeypatch.setattr(core, "review_queue", lambda: copy.deepcopy(queue))
    reply = server.aiworkhub_task_review_queue()
    assert _bytes(reply) == _bytes(queue)


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def test_folded_alias_records_are_versioned_and_owners_stay_listed() -> None:
    table = mcp_tool_metadata.MCP_FOLDED_TOOL_ALIASES
    assert {alias: record["canonical"] for alias, record in table.items()} == _FOLDED
    for alias, record in table.items():
        assert tuple(record) == mcp_tool_metadata.MCP_ALIAS_RECORD_KEYS, alias
        assert record["remove_in"] == "0.14.0", alias
        assert _version(record["since"]) < _version(record["remove_in"]), alias
        # An alias still present once the package reaches remove_in fails the suite.
        assert _version(__version__) < _version(record["remove_in"]), (alias, __version__)
        assert alias not in mcp_tool_metadata.MCP_TOOL_ALIASES
        assert alias not in mcp_tool_metadata.MCP_DEPRECATED_FACET_ALIASES
        assert dict(mcp_tool_metadata.MCP_TOOL_PROFILES[alias]) == {"manager": "callable"}
        assert server.mcp_tool_callable(alias, "manager") is True
        assert server.mcp_tool_listed(alias, "manager") is False
        assert server.mcp_tool_listed(record["canonical"], "manager") is True
        doc = getattr(server, alias).__doc__ or ""
        assert record["canonical"] in doc and "0.14.0" in doc, alias
    assert dict(table["aiworkhub_task_review_summarize"]["bound_kwargs"]) == {"view": "checklist"}


def test_banner_contract_and_toolsearch_names_stay_listed_on_manager() -> None:
    named = set(_TOOL_TOKEN.findall(core.MCP_MANAGER_CONTRACT_BANNER)) | set(MANAGER_TOOLSEARCH_SELECT_NAMES)
    assert named
    unlisted = sorted(name for name in named if not server.mcp_tool_listed(name, "manager"))
    assert unlisted == []


def test_manager_ceiling_is_the_measured_listed_count() -> None:
    listed = [
        name
        for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items()
        if entry.get("manager") == mcp_tool_metadata.MCP_VISIBILITY_LISTED
    ]
    # NF-2026-02518: 119 -> 120, aiworkhub_manager_close_card is listed.
    # NF-2026-02533: 120 -> 121, aiworkhub_manager_development_rules is listed.
    # NF-2026-02842: 121 -> 122, aiworkhub_manager_call (the router) is listed.
    assert len(listed) == mcp_tool_metadata.MANAGER_LISTED_CEILING == 122


def test_no_listed_manager_docstring_names_a_folded_alias() -> None:
    offenders = []
    for name, entry in mcp_tool_metadata.MCP_TOOL_PROFILES.items():
        if entry.get("manager") != mcp_tool_metadata.MCP_VISIBILITY_LISTED:
            continue
        function = getattr(server, name, None) or getattr(server, name.removeprefix("aiworkhub_"), None)
        doc = getattr(function, "__doc__", None) or ""
        offenders += [f"{name} -> {alias}" for alias in _FOLDED if alias in doc]
        if "review_summarize" in doc:
            offenders.append(f"{name} -> review_summarize")
    assert offenders == []
