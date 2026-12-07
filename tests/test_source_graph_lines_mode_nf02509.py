"""NF-2026-02509: Source Graph ``mode="lines"``, the lean numbered read."""

import dataclasses
import hashlib
import json
import typing

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as wtm
from aiworkhub.repository_state import bootstrap_repository


def content_payload(reply):
    """The decoded ``content`` of a single-page envelope reply."""

    payload = wtm._source_graph_payload(reply)
    assert payload is not None
    return payload

RELATIVE = "pkg/mod.py"
REPLY_KEYS = {
    "ok", "file_path", "line_start", "line_end", "total_lines", "source_hash", "text",
}


def _lines(count, tag="src"):
    return [f"    value_{tag}_{i:04d} = compute({i}, offset)" for i in range(1, count + 1)]


def _indexed_repo(tmp_path, name, lines):
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    target = root / "pkg" / "mod.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    sg.build_index(root, incremental=False)
    return root


def _ctx(root):
    return wtm.WorkerToolContext(
        task_id="nf02509-task",
        runner="test",
        topic="source_graph_lines",
        request_id="nf02509-request",
        repo=root,
        authority_repo=root,
        source_graph_targets=(RELATIVE,),
        allowed_writes=(RELATIVE,),
        session_topic="source_graph_lines",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
        rework_overlay_packet=None,
    )


def _read(ctx, query, target=RELATIVE, mode="lines", **extra):
    return wtm.source_graph_query(
        ctx, mode=mode, target=target, query=query,
        workflow_stage="implementation", compact_replay=False, **extra,
    )


def _numbered(reply):
    """``text`` as ``{line_number: content}``; the prefix is ``<n>:``."""

    rows = {}
    for row in reply["text"].split("\n"):
        number, separator, content = row.partition(":")
        assert separator == ":"
        rows[int(number)] = content
    return rows


@pytest.fixture
def audit_rows(monkeypatch):
    rows = []
    monkeypatch.setattr(wtm, "_append_audit", lambda ctx, **kwargs: rows.append(kwargs))
    return rows


def test_lines_is_a_known_mode_for_the_manager_and_worker_tools():
    assert "lines" in typing.get_args(wtm.SourceGraphMode)
    assert "lines" in wtm.SOURCE_GRAPH_MODES
    assert "lines" not in wtm.SOURCE_GRAPH_ANALYTIC_MODES


def test_parse_lines_mode_query():
    assert sg.parse_lines_mode_query("120-149") == ((120, 149), False)
    assert sg.parse_lines_mode_query("L5-L9") == ((5, 9), False)
    assert sg.parse_lines_mode_query("") == ((1, sg.LINES_MODE_DEFAULT_WINDOW), True)
    assert sg.parse_lines_mode_query("head") == ((1, sg.LINES_MODE_DEFAULT_WINDOW), True)
    assert sg.parse_lines_mode_query("50") == ((50, 50 + sg.LINES_MODE_DEFAULT_WINDOW - 1), True)
    assert sg.LINES_MODE_DEFAULT_WINDOW == 400
    for bad in ("9-3", "0-4", "abc", "1-2-3", "-5"):
        assert sg.parse_lines_mode_query(bad) is None


def test_window_reply_has_exactly_the_lean_keys_and_correct_numbers(tmp_path):
    lines = _lines(400)
    root = _indexed_repo(tmp_path, "lean", lines)
    reply = _read(_ctx(root), "120-149")

    assert set(reply) == REPLY_KEYS
    assert reply["ok"] is True
    assert reply["file_path"] == RELATIVE
    assert (reply["line_start"], reply["line_end"], reply["total_lines"]) == (120, 149, 400)
    indexed = sg.file_query(root, RELATIVE, 64, line_range=(120, 149))["contexts"][0]
    assert reply["source_hash"] == indexed["file"]["source_hash"]
    numbered = _numbered(reply)
    assert sorted(numbered) == list(range(120, 150))
    for number, content in numbered.items():
        assert content == lines[number - 1]
    assert reply["text"].split("\n")[0].startswith("120:")


def test_thirty_line_window_is_under_1_4x_the_raw_bytes(tmp_path):
    lines = _lines(400)
    root = _indexed_repo(tmp_path, "size", lines)
    reply = _read(_ctx(root), "120-149")
    raw = len("\n".join(lines[119:149]).encode("utf-8"))
    compact = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    spaced = json.dumps(reply, ensure_ascii=False).encode("utf-8")
    assert len(compact) < 1.4 * raw
    assert len(spaced) < 1.4 * raw
    file_reply = _read(_ctx(root), "120-149", mode="file")
    assert len(json.dumps(file_reply, ensure_ascii=False)) > 2 * len(compact)


def test_no_range_reads_the_default_window_and_says_it_is_capped(tmp_path):
    root = _indexed_repo(tmp_path, "capped", _lines(1000))
    for query in ("", "head", "1"):
        reply = _read(_ctx(root), query)
        assert (reply["line_start"], reply["line_end"]) == (1, 400)
        assert reply["total_lines"] == 1000
        assert reply["capped"] is True
        assert len(reply["text"].split("\n")) == 400
    later = _read(_ctx(root), "501")
    assert (later["line_start"], later["line_end"], later["capped"]) == (501, 900, True)


def test_a_short_file_without_a_range_is_whole_and_not_capped(tmp_path):
    root = _indexed_repo(tmp_path, "short", _lines(25))
    reply = _read(_ctx(root), "head")
    assert (reply["line_start"], reply["line_end"], reply["total_lines"]) == (1, 25, 25)
    assert "capped" not in reply


def test_a_range_past_the_end_is_clamped_or_refused(tmp_path):
    root = _indexed_repo(tmp_path, "eof", _lines(400))
    clamped = _read(_ctx(root), "390-500")
    assert (clamped["line_start"], clamped["line_end"]) == (390, 400)
    assert "capped" not in clamped
    refused = _read(_ctx(root), "450-500")
    assert refused["ok"] is False
    assert refused["reason"] == "lines_window_unavailable"
    assert "text" not in refused


def test_the_byte_cap_ends_the_window_and_reports_the_served_end(tmp_path):
    lines = [f"line {i:05d} " + "y" * 60 for i in range(1, 3001)]
    root = _indexed_repo(tmp_path, "bytes", lines)
    reply = _read(_ctx(root), "1-3000")
    assert reply["line_end"] < 3000
    assert reply["capped"] is True
    numbered = _numbered(reply)
    assert sorted(numbered) == list(range(1, reply["line_end"] + 1))
    assert all(numbered[number] == lines[number - 1] for number in numbered)


def test_lines_refuses_a_missing_target_cursor_or_bad_query(tmp_path):
    root = _indexed_repo(tmp_path, "refuse", _lines(10))
    ctx = _ctx(root)
    no_target = wtm.source_graph_query(ctx, mode="lines", query="1-5")
    assert (no_target["ok"], no_target["reason"]) == (False, "lines_mode_requires_target")
    bad_query = _read(ctx, "not-a-range")
    assert (bad_query["ok"], bad_query["reason"]) == (False, "lines_query_invalid")
    with_cursor = _read(ctx, "1-5", cursor="abc")
    assert (with_cursor["ok"], with_cursor["reason"]) == (False, "lines_mode_has_no_cursor")
    directory = _read(ctx, "1-5", target="pkg")
    assert directory["ok"] is False


def test_an_unindexed_file_is_served_from_the_raw_window(tmp_path):
    root = _indexed_repo(tmp_path, "raw", _lines(10))
    extra = _lines(60, tag="new")
    (root / "pkg" / "fresh.py").write_bytes(("\n".join(extra) + "\n").encode("utf-8"))
    reply = _read(_ctx(root), "10-19", target="pkg/fresh.py")
    assert set(reply) == REPLY_KEYS
    assert reply["file_path"] == "pkg/fresh.py"
    assert (reply["line_start"], reply["line_end"], reply["total_lines"]) == (10, 19, 60)
    assert reply["source_hash"] == hashlib.sha256((root / "pkg" / "fresh.py").read_bytes()).hexdigest()
    assert {n: c for n, c in _numbered(reply).items()} == {
        n: extra[n - 1] for n in range(10, 20)
    }


def test_the_candidate_binding_serves_candidate_bytes_not_canonical(tmp_path):
    canonical = _indexed_repo(tmp_path, "canonical", _lines(60, tag="canon"))
    candidate_lines = _lines(60, tag="cand")
    candidate = _indexed_repo(tmp_path, "candidate", candidate_lines)
    binding = wtm.AuthorityBinding(
        db_path=sg.resolve_db_path(candidate),
        authority_source="candidate_overlay",
        authority_state="review_ready",
        authority_repo=candidate,
        target_request_id="cand-request",
        packet_sha256="c" * 64,
    )
    ctx = dataclasses.replace(_ctx(canonical), source_graph_binding_override=binding)
    reply = _read(ctx, "5-9")
    assert {n: c for n, c in _numbered(reply).items()} == {
        n: candidate_lines[n - 1] for n in range(5, 10)
    }
    assert "canon" not in reply["text"]
    plain = _read(_ctx(canonical), "5-9")
    assert "canon" in plain["text"]


def test_file_mode_is_unchanged_and_never_shares_a_reply_with_lines(tmp_path):
    root = _indexed_repo(tmp_path, "regression", _lines(400))
    ctx = _ctx(root)
    first = _read(ctx, "120-149", mode="file")
    lean = _read(ctx, "120-149")
    again = _read(ctx, "120-149", mode="file")

    assert set(lean) == REPLY_KEYS
    for file_reply in (first, again):
        assert file_reply["ok"] is True
        assert file_reply["mode"] == "file"
        assert "text" not in file_reply
        assert file_reply["content_sha256"] == first["content_sha256"]
        context = content_payload(file_reply)["contexts"][0]
        assert context["source_preview_line_start"] == 120
        assert context["source_preview_line_end"] == 149
        assert context["source_preview_total_lines"] == 400
    assert content_payload(first) == content_payload(again)
    served = content_payload(first)["contexts"][0]["source_preview"]
    assert served.splitlines() == _lines(400)[119:149]


def test_the_call_is_recorded_in_the_audit_ledger(tmp_path, audit_rows):
    root = _indexed_repo(tmp_path, "audit", _lines(100))
    reply = _read(_ctx(root), "10-19")
    rows = [row for row in audit_rows if row.get("tool") == "source_graph"]
    assert len(rows) == 1
    row = rows[0]
    assert row["ok"] is True
    assert row["cache_hit"] is False
    assert row["hit_count"] >= 1
    assert row["payload"]["mode"] == "lines"
    assert row["bytes_returned"] == len(
        json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    assert len(row["payload"]["query_sha256"]) == 64
    assert (row["payload"]["line_start"], row["payload"]["line_end"]) == (10, 19)

    _read(_ctx(root), "1-5", target="pkg")
    refused = [row for row in audit_rows if row.get("ok") is False]
    assert refused and refused[-1]["violation"] == "lines_window_unavailable"
