"""NF-2026-03271: the manager Source Graph reply drops fields that only repeat their expected value.

The audit ledger row, the cache and every internal reader keep the full record; a field at
any other value (candidate overlay, truncated, cache hit, other repository, declared stage,
a page of a paged reply) stays in the reply.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    manager_ai_tools,
    source_graph,
    source_graph_lean_bodygrep as lean_bodygrep,
    task_store,
    worker_ai_tools_mcp as worker_tools,
)

REPO = str(Path("/repo/aiworkhub"))
MANAGER = {"provider": "codex", "session_id": "s-1", "repo": REPO}
# Everything a manager reply carries at its expected value, named by the card.
EXPECTED = (
    "tool", "workflow_stage", "workflow_stage_source", "cache_hit", "authority_source",
    "authority_repo", "index_revision", "internal_truncated", "result_state", "truncated",
    "outer_truncated", "bytes", "content_sha256", "manager", "surface",
)


def _reply(**override):
    reply = {
        "ok": True, "tool": "source_graph", "mode": "body", "workflow_stage": "orientation",
        "workflow_stage_source": "inferred", "query": "q", "target": None, "hit_count": 1,
        "cache_hit": False, "authority_source": "canonical", "authority_repo": REPO,
        "index_revision": source_graph.BUILD_REVISION, "receipt_id": "abc123",
        "packet_sha256": "p" * 64, "internal_truncated": False, "result_state": "complete",
        "truncated": False, "outer_truncated": False, "bytes": 10, "content": {"matches": []},
        "content_sha256": "c" * 64, "manager": dict(MANAGER), "surface": "manager_mcp",
    }
    reply.update(override)
    return reply


def test_every_constant_field_goes_at_its_expected_value():
    trimmed = manager_ai_tools._trim_constant_fields(_reply(), "body")

    assert not set(EXPECTED) & set(trimmed)
    assert {"ok", "mode", "query", "hit_count", "receipt_id", "packet_sha256", "content"} <= set(trimmed)


@pytest.mark.parametrize(
    "override,kept",
    [
        ({"authority_source": "candidate_overlay"}, ("authority_source",)),
        ({"authority_source": "rework_overlay"}, ("authority_source",)),
        ({"cache_hit": True}, ("cache_hit", "bytes", "content_sha256")),
        ({"truncated": True}, ("truncated", "bytes", "content_sha256")),
        ({"internal_truncated": True}, ("internal_truncated",)),
        ({"outer_truncated": True, "truncated": True}, ("outer_truncated", "bytes", "content_sha256")),
        ({"result_state": "incomplete"}, ("result_state",)),
        ({"workflow_stage_source": "declared"}, ("workflow_stage", "workflow_stage_source")),
        ({"index_revision": "other.v1"}, ("index_revision",)),
        ({"tool": "other"}, ("tool",)),
        ({"surface": "other"}, ("surface",)),
        ({"authority_repo": str(Path("/elsewhere"))}, ("authority_repo", "manager")),
        (
            {"page_index": 1, "page_count": 3, "content_encoding": "utf-8"},
            ("content_sha256", "bytes", "truncated", "outer_truncated", "internal_truncated"),
        ),
    ],
)
def test_a_field_at_another_value_stays(override, kept):
    reply = _reply(**override)
    trimmed = manager_ai_tools._trim_constant_fields(reply, "body")

    for key in kept:
        assert trimmed[key] == reply[key], key
    # Only the named field at its other value (and what travels with it) stays.
    gone = set(EXPECTED) - set(kept) - set(override)
    assert not gone & set(trimmed), gone & set(trimmed)


def test_trimming_never_mutates_the_record_it_was_given():
    reply = _reply()
    before = copy.deepcopy(reply)

    manager_ai_tools._trim_constant_fields(reply, "body")

    assert reply == before


@pytest.mark.parametrize("mode", ["focus", "diff", "file", "slice"])
def test_other_modes_keep_the_whole_reply(mode):
    reply = _reply()

    assert manager_ai_tools._trim_constant_fields(reply, mode) == reply


def test_a_refusal_keeps_every_field():
    refusal = _reply(ok=False, error="candidate_overlay_unavailable")

    assert manager_ai_tools._trim_constant_fields(refusal, "bodygrep") == refusal


def test_lines_reply_overhead_is_only_the_requested_window():
    lines = {
        "ok": True, "file_path": "src/a.py", "line_start": 1, "line_end": 2, "total_lines": 2,
        "source_hash": "h" * 64, "text": "1:a\n2:b", "manager": dict(MANAGER),
        "surface": "manager_mcp",
    }

    trimmed = manager_ai_tools._trim_constant_fields(lines, "lines")

    assert trimmed == {key: lines[key] for key in lines if key not in ("manager", "surface")}


def _files_only_content(**override):
    content = {
        "mode": "bodygrep", "query": "q", "budget": 64, "match_semantics": "exact_phrase",
        "files_only": True, "matches": [{"file": "a.py", "matches": 2}, {"file": "b.py", "matches": 1}],
        "candidate_files": ["a.py", "b.py"], "files_scanned": 2, "bytes_scanned": 99,
        "cache_hits": 0, "scan_file_cap": 2048, "scan_byte_cap": 1, "scan_truncated": False,
        "scan_scope": "indexed", "oversized_files_skipped": 0, "oversized_files": [],
        "literal_index": "used", "literal_index_pruned": 5, "pages_scanned": 1,
        "result_state": "complete", "truncated": False, "query_tokens": ["q"],
        "query_tokens_source": "query", "next_cursor": None,
    }
    content.update(override)
    return content


def test_files_only_content_drops_the_copy_of_the_matches_and_the_constant_counters():
    content = _files_only_content()
    reply = _reply(mode="bodygrep", content=content)
    before = copy.deepcopy(content)

    trimmed = manager_ai_tools._trim_constant_fields(reply, "bodygrep")["content"]

    assert trimmed == {
        "mode": "bodygrep", "match_semantics": "exact_phrase", "files_only": True,
        "matches": content["matches"], "files_scanned": 2,
    }
    assert content == before, "the content shared with the cache must not be mutated"


def test_files_only_content_keeps_what_is_not_a_constant():
    content = _files_only_content(
        candidate_files=["a.py", "b.py", "c.py"], truncated=True, scan_truncated=True,
        result_state="incomplete", next_cursor="fo:abc", oversized_files_skipped=2,
    )

    trimmed = lean_bodygrep.without_constant_fields(content, "q", None)

    for key in ("candidate_files", "truncated", "scan_truncated", "result_state", "next_cursor",
                "oversized_files_skipped"):
        assert trimmed[key] == content[key], key
    assert "query_tokens" not in trimmed and "bytes_scanned" not in trimmed


# -- through the real manager boundary ---------------------------------------------------


@pytest.fixture
def manager_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    assert task_store.initialize_repository(root)["ok"]
    (root / "src" / "mod.py").write_bytes(
        b"def nf03271_marker():\n    return 1\n\n\ndef other():\n    return 2\n",
    )
    source_graph.build_index(root, incremental=False)
    session = "019f5097-6dbe-7172-870a-945afc5f3bfa"
    monkeypatch.setattr(core, "manager_bootstrap", lambda: {
        "ok": True, "role": "manager", "provider": "codex", "repo": str(root),
        "manager_route": {"provider": "codex", "session_id": session, "thread_id": session},
    })
    return root


@pytest.fixture
def ledger_rows(monkeypatch):
    rows: list[dict] = []
    original = worker_tools._append_audit

    def spy(*args, **kwargs):
        rows.append(dict(kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(worker_tools, "_append_audit", spy)
    return rows


def test_manager_bodygrep_reply_is_trimmed_and_the_ledger_row_is_not(manager_repo, ledger_rows):
    reply = manager_ai_tools.source_graph_query(mode="bodygrep", query="nf03271_marker", budget=16)

    assert reply["ok"] is True and reply["hit_count"] >= 1
    assert not set(EXPECTED) & set(reply)
    row = ledger_rows[-1]
    assert row["authority_source"] == "canonical"
    assert row["cache_hit"] is False
    assert row["bytes_returned"] > 0
    assert str(row["authority_repo"]) == str(manager_repo.resolve())


def test_manager_body_reply_is_trimmed(manager_repo):
    reply = manager_ai_tools.source_graph_query(mode="body", query="nf03271_marker", budget=16)

    assert reply["ok"] is True
    assert not set(EXPECTED) & set(reply)
    assert reply["content"]["matches"], reply


def test_compact_replay_false_returns_the_full_record(manager_repo):
    reply = manager_ai_tools.source_graph_query(
        mode="body", query="nf03271_marker", budget=16, compact_replay=False,
    )

    assert reply["authority_source"] == "canonical"
    assert reply["surface"] == "manager_mcp"
    assert reply["manager"]["repo"] == str(manager_repo.resolve())
    assert reply["content_sha256"] and reply["bytes"] > 0


def test_a_cache_hit_says_so_and_keeps_its_hash(manager_repo, ledger_rows):
    first = manager_ai_tools.source_graph_query(mode="body", query="nf03271_marker", budget=16)
    second = manager_ai_tools.source_graph_query(mode="body", query="nf03271_marker", budget=16)

    assert "cache_hit" not in first
    assert second["cache_hit"] is True
    assert second["content_sha256"] and "bytes" in second
    assert ledger_rows[-1]["cache_hit"] is True


def test_files_only_manager_reply_is_trimmed_and_the_cached_record_is_not(manager_repo):
    kwargs = {"mode": "bodygrep", "query": "nf03271_marker", "budget": 16, "files_only": True}
    first = manager_ai_tools.source_graph_query(**kwargs)
    full = manager_ai_tools.source_graph_query(**kwargs, compact_replay=False)

    content = first["content"]
    assert content["files_only"] is True
    assert content["matches"] == [{"file": "src/mod.py", "matches": 1}]
    assert not {"candidate_files", "query_tokens", "bytes_scanned", "scan_file_cap"} & set(content)
    # The cache replay (compact_replay=False) still holds the engine's own record.
    assert full["content"]["candidate_files"] == ["src/mod.py"]


def test_lines_reply_non_text_part_is_bounded(manager_repo):
    reply = manager_ai_tools.source_graph_query(
        mode="lines", query="1-2", target="src/mod.py", budget=16,
    )

    assert reply["ok"] is True
    assert reply["text"] == "1:def nf03271_marker():\n2:    return 1"
    assert "manager" not in reply and "surface" not in reply
    overhead = {key: value for key, value in reply.items() if key != "text"}
    assert len(json.dumps(overhead, separators=(",", ":")).encode("utf-8")) <= 256
