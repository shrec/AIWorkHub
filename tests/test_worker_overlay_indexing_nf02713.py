"""A file a worker creates in its worktree is answered by Source Graph (NF-2026-02713).

Field 0.13.36: a worker log said "Source Graph reports overlay targets
unindexed" for files the worker had itself just created or changed, so it fell
back to bounded built-in reads (tokens, and a weaker graph-first audit trail).
The worker's live worktree delta is composed over the canonical index at query
time, so mode=file (START-END window), mode=body and mode=bodygrep must answer
for such a file with no fallback reason recorded, while canonical answers stay
untouched.

The real worker sequence is query (warming the request caches), THEN create the
file through the semantic edit tools, THEN query again; every created-file test
follows it.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from aiworkhub import repository_state
from aiworkhub import source_graph
from aiworkhub import worker_ai_tools_mcp as w

_EXISTING = "src/existing_nf02713.py"
_NEW = "tests/test_created_by_worker_nf02713.py"
_NEW_JS = "src/created_nf02713.js"
_EXISTING_BODY = b"def existing_symbol_nf02713():\n    return 'canonical'\n"
_NEW_BODY = (
    b"import pytest\n"
    b"\n"
    b"\n"
    b"def created_symbol_nf02713():\n"
    b"    return 'created_marker_nf02713'\n"
    b"\n"
    b"\n"
    b"def test_created_nf02713():\n"
    b"    assert created_symbol_nf02713()\n"
)
_NEW_JS_BODY = (
    b"function createdJsNf02713() {\n"
    b"  return 'created_js_marker';\n"
    b"}\n"
)


@pytest.fixture(autouse=True)
def _isolated_caches():
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()
    yield
    w._rework_overlay_view_cache_clear()
    w._source_graph_cache_clear()


def _ctx(tmp_path: Path) -> w.WorkerToolContext:
    authority = tmp_path / "authority"
    workspace = tmp_path / "workspace"
    for root in (authority, workspace):
        (root / _EXISTING).parent.mkdir(parents=True, exist_ok=True)
        (root / _EXISTING).write_bytes(_EXISTING_BODY)
    repository_state.bootstrap_repository(authority)
    repository_state.bootstrap_repository(workspace)
    source_graph.build_index(authority, incremental=False)
    return w.WorkerToolContext(
        task_id="nf02713-task",
        runner="runner",
        topic="task_mcp",
        request_id="nf02713-request",
        repo=workspace,
        authority_repo=authority,
        source_graph_targets=(_EXISTING,),
        allowed_writes=(_EXISTING, _NEW, _NEW_JS),
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
    )


def _create(ctx: w.WorkerToolContext, relative: str, data: bytes) -> None:
    # The real tool path: semantic_edit_prepare(create=true) then
    # semantic_edit_apply leaves a new regular file in the worker worktree that
    # the canonical index has never seen.
    session = w.WorkerSemanticEditSession(ctx)
    prep = session.prepare(file_path=relative, start_line=0, end_line=0, create=True)
    assert prep["ok"] is True, prep
    applied = session.apply_or_one_shot(
        target_id=prep["target_id"],
        new=data.decode(),
        idempotency_key="nf02713-create-" + relative.replace("/", "-"),
    )
    assert applied["ok"] is True, applied
    assert (ctx.repo / relative).is_file()


def _query(ctx: w.WorkerToolContext, mode: str, query: str, **kwargs) -> dict:
    reply = w.source_graph_query(ctx, mode=mode, query=query, budget=16, **kwargs)
    assert reply["ok"] is True, reply
    return reply


def _warm(ctx: w.WorkerToolContext) -> None:
    # A query before the create warms the overlay-view and Source Graph caches,
    # exactly as a worker's first orientation query does.
    reply = _query(ctx, "body", "existing_symbol_nf02713")
    assert reply["hit_count"] >= 1, reply


def _content(reply: dict) -> dict:
    content = reply["content"]
    return content if isinstance(content, dict) else json.loads(content)


def _assert_no_fallback(reply: dict) -> None:
    assert not reply.get("retrieval_reason"), reply.get("retrieval_reason")
    assert not reply.get("fallback_hit_count"), reply.get("fallback_hit_count")
    assert reply["hit_count"] >= 1, reply
    text = json.dumps(reply)
    assert "unindexed" not in text
    assert "not_yet_indexed" not in text


def test_created_file_is_answered_by_file_window_without_fallback(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    _create(ctx, _NEW, _NEW_BODY)

    reply = _query(ctx, "file", "4-5", target=_NEW)
    _assert_no_fallback(reply)
    content = _content(reply)
    assert content["overlay"]["authority_source"] == "worker_live_overlay"
    assert _NEW in content["overlay"]["live_worktree_paths"]
    text = json.dumps(content)
    assert "def created_symbol_nf02713" in text
    assert "created_marker_nf02713" in text
    # The window names START-END of the created file, not the file head.
    assert "import pytest" not in json.dumps(content["matches"])


def test_created_file_symbol_is_answered_by_body_without_fallback(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    _create(ctx, _NEW, _NEW_BODY)

    reply = _query(ctx, "body", "created_symbol_nf02713")
    _assert_no_fallback(reply)
    rows = _content(reply)["matches"]
    assert [row["file_path"] for row in rows] == [_NEW]
    assert "created_marker_nf02713" in json.dumps(rows)


def test_created_file_text_is_answered_by_bodygrep_without_fallback(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    _create(ctx, _NEW, _NEW_BODY)

    reply = _query(ctx, "bodygrep", "created_marker_nf02713")
    _assert_no_fallback(reply)
    assert _NEW in {row["file_path"] for row in _content(reply)["matches"]}


def test_created_non_python_file_is_answered_by_body_and_file_without_fallback(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    _create(ctx, _NEW_JS, _NEW_JS_BODY)

    body = _query(ctx, "body", "createdJsNf02713")
    _assert_no_fallback(body)
    rows = _content(body)["matches"]
    assert [row["file_path"] for row in rows] == [_NEW_JS]
    assert "created_js_marker" in json.dumps(rows)

    window = _query(ctx, "file", "1-3", target=_NEW_JS)
    _assert_no_fallback(window)
    assert "created_js_marker" in json.dumps(_content(window))


def test_changed_file_is_answered_without_fallback_and_canonical_is_untouched(
    tmp_path: Path,
) -> None:
    ctx = _ctx(tmp_path)
    (ctx.repo / _EXISTING).write_bytes(
        b"def changed_symbol_nf02713():\n    return 'changed_marker_nf02713'\n",
    )

    reply = _query(ctx, "body", "changed_symbol_nf02713")
    _assert_no_fallback(reply)
    assert "changed_marker_nf02713" in json.dumps(_content(reply))

    # Canonical (non-overlay) answers: the authority index and file bytes are
    # exactly what they were before the worker edited its worktree.
    assert (ctx.authority_repo / _EXISTING).read_bytes() == _EXISTING_BODY
    canonical = source_graph.file_query(ctx.authority_repo, _EXISTING, 16)
    canonical_text = json.dumps(canonical)
    assert "existing_symbol_nf02713" in canonical_text
    assert "changed_symbol_nf02713" not in canonical_text
    assert "retrieval_reason" not in canonical


def _assert_lines_reply(
    ctx: w.WorkerToolContext, relative: str, data: bytes, window: tuple[int, int],
) -> None:
    from tests.test_source_graph_lines_mode_nf02509 import REPLY_KEYS

    first, last = window
    # A lines-mode reply is the lean payload itself, not a content envelope.
    payload = _query(ctx, "lines", f"{first}-{last}", target=relative)
    expected = data.decode().splitlines()
    assert set(payload) == REPLY_KEYS, payload
    assert payload["ok"] is True
    assert payload["file_path"] == relative
    assert payload["line_start"] == first
    assert payload["line_end"] == last
    assert payload["total_lines"] == len(expected)
    assert payload["source_hash"] == hashlib.sha256(data).hexdigest()
    numbered = [f"{n}:{expected[n - 1]}" for n in range(first, last + 1)]
    assert payload["text"].splitlines() == numbered


def test_lines_mode_serves_the_worktree_bytes_of_an_edited_file(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    edited = (
        b"def changed_symbol_nf02713():\n"
        b"    first = 'changed_marker_nf02713'\n"
        b"    second = 'second_marker_nf02713'\n"
        b"    return first, second\n"
    )
    (ctx.repo / _EXISTING).write_bytes(edited)

    _assert_lines_reply(ctx, _EXISTING, edited, (2, 3))
    # Canonical bytes are untouched, so the served text cannot come from them.
    assert (ctx.authority_repo / _EXISTING).read_bytes() == _EXISTING_BODY


def test_lines_mode_serves_a_file_the_worker_created(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    _create(ctx, _NEW, _NEW_BODY)

    _assert_lines_reply(ctx, _NEW, _NEW_BODY, (4, 5))
    assert not (ctx.authority_repo / _NEW).exists()


def test_lines_mode_past_the_end_of_an_edited_file_is_still_refused(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    _warm(ctx)
    (ctx.repo / _EXISTING).write_bytes(b"def changed_symbol_nf02713():\n    return 1\n")

    reply = w.source_graph_query(ctx, mode="lines", query="40-50", budget=16, target=_EXISTING)
    assert reply["ok"] is False, reply
    assert "lines_window_unavailable" in json.dumps(reply)
