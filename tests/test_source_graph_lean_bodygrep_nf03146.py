"""NF-2026-03146: single-page bodygrep replies carry each hit once.

A bodygrep reply used to repeat the whole query and the file path in every
row next to ~20 constant scan fields, so the wrapper's size fit measured a
bloated payload, cut a ``budget=60`` page to 30 rows and spilled the rest.
``source_graph_lean_bodygrep`` presents the same rows grouped per file; the
size fit measures that lean form, and ``_source_graph_payload`` rebuilds the
engine's exact rows.
"""

from __future__ import annotations

import copy
import json

import pytest

from aiworkhub import source_graph as source_graph_mod
from aiworkhub import source_graph_lean_bodygrep as lb
from aiworkhub import worker_ai_tools_mcp as w
from aiworkhub.repository_state import bootstrap_repository
from aiworkhub.source_graph_bodygrep_text import _bodygrep_match_row

_QUERY = "parse_payload"
_FILES = ("src/pkg/alpha.py", "src/pkg/beta.py", "src/pkg/gamma.py")


def _row(path, line, text, name=_QUERY, kind="literal", token_hits=None):
    return _bodygrep_match_row(path, name, kind, line, text, token_hits)


def _payload(rows, *, query=_QUERY, **extra):
    files = list(dict.fromkeys(row["file_path"] for row in rows if isinstance(row, dict)))
    payload = {
        "mode": "bodygrep", "query": query, "budget": 60,
        "match_semantics": "exact_phrase", "matches": rows,
        "candidate_files": files, "files_scanned": len(files),
        "bytes_scanned": 393977, "cache_hits": 0, "scan_file_cap": 1920,
        "scan_byte_cap": 15728640, "scan_truncated": False,
        "scan_scope": "git_tracked_first", "oversized_files_skipped": 0,
        "oversized_files": [], "target": None, "cursor": None,
        "next_cursor": None, "truncated": False, "literal_index": "used",
        "literal_index_pruned": 12, "pages_scanned": 1,
        "query_tokens": ["parse", "payload"], "query_tokens_source": "query",
        "result_state": "complete", "scope": "target",
    }
    payload.update(extra)
    return payload


def _sixty_rows():
    return [
        _row(path, 10 + index, f"    x{index} = parse_payload(item)")
        for path in _FILES
        for index in range(20)
    ]


def _no_lean(monkeypatch):
    monkeypatch.setattr(lb, "lean", lambda *args, **kwargs: None)


def content_payload(reply):
    payload = w._source_graph_payload(reply)
    assert payload is not None, "reply content is not a decodable single-page payload"
    return payload


# ---------------------------------------------------------------------------
# Pure lean / unlean
# ---------------------------------------------------------------------------

def test_lean_groups_consecutive_rows_of_one_file_in_order():
    rows = [
        _row("a.py", 3, "x = parse_payload(1)"),
        _row("a.py", 9, "y = parse_payload(2)"),
        _row("b.py", 1, "parse_payload()"),
        _row("a.py", 40, "z = parse_payload(3)"),
    ]
    view = lb.lean(_payload(rows), _QUERY)
    assert view is not None and "matches" not in view
    assert view["hits"] == [
        {"file": "a.py", "lines": ["3: x = parse_payload(1)", "9: y = parse_payload(2)"]},
        {"file": "b.py", "lines": ["1: parse_payload()"]},
        {"file": "a.py", "lines": ["40: z = parse_payload(3)"]},
    ]
    assert lb.unlean(view, _QUERY)["matches"] == rows


@pytest.mark.parametrize("variant", ["literal", "regex", "token_and_line", "token_and_file"])
def test_unlean_rebuilds_the_exact_engine_rows_for_every_match_kind(variant):
    query = "re:parse_\\w+" if variant == "regex" else _QUERY
    kind = "literal" if variant == "literal" else variant
    tokens = (2, 3, 2) if variant == "token_and_file" else (None, None, None)
    rows = [
        _row("a.py", 3, "parse_payload(1)", query, kind, tokens[0]),
        _row("a.py", 5, "", query, kind, tokens[1]),
        _row("b.py", 8, "  tabbed", query, kind, tokens[2]),
    ]
    extra = {} if kind == "literal" else {"match_kind": kind}
    view = lb.lean(_payload(rows, query=query, **extra), query)
    assert view is not None
    if variant == "token_and_file":
        assert view["hits"][0]["token_hits"] == [2, 3]
        assert view["hits"][1]["token_hits"] == [2]
    else:
        assert all("token_hits" not in hit for hit in view["hits"])
    assert lb.unlean(view, query)["matches"] == rows


def test_quoted_query_rows_are_named_by_the_unquoted_literal():
    rows = [_row("a.py", 3, "parse payload here", name="parse payload")]
    payload = _payload(
        rows, query='"parse payload"', query_unquoted=True,
        query_literal="parse payload",
    )
    view = lb.lean(payload, '"parse payload"')
    assert view is not None and "query" not in view
    assert view["query_literal"] == "parse payload" and view["query_unquoted"] is True
    assert lb.unlean(view, '"parse payload"')["matches"] == rows


def _mutations():
    good = _row("a.py", 3, "parse_payload(1)")
    return {
        "kind": {**good, "kind": "function"},
        "evidence_label": {**good, "evidence_label": "INFERRED"},
        "confidence": {**good, "confidence": 0.5},
        "int_confidence": {**good, "confidence": 1},
        "qualname": {**good, "qualname": "a.py.parse"},
        "line_end": {**good, "line_end": 4},
        "name": {**good, "name": "other"},
        "match_kind": {**good, "match_kind": "regex"},
        "extra_key": {**good, "source": "def x(): ..."},
        "padded_signature": {**good, "signature": "parse_payload(1) "},
        "token_hits_mixed": {**good, "token_hits": 2},
        "bool_line": {**good, "line_start": True, "line_end": True},
        "not_a_dict": "row",
    }


@pytest.mark.parametrize("label", sorted(_mutations()))
def test_one_non_standard_row_keeps_the_whole_reply_in_the_old_format(label):
    rows = [_row("a.py", 4, "parse_payload(2)"), _mutations()[label]]
    assert lb.lean(_payload(rows), _QUERY) is None


def test_lean_declines_non_bodygrep_empty_and_malformed_payloads():
    assert lb.lean({"mode": "focus", "matches": [_row("a.py", 1, "x")]}, "q") is None
    assert lb.lean(_payload([]), _QUERY) is None
    assert lb.lean("not-a-dict", _QUERY) is None
    assert lb.lean(_payload([_row("a.py", 1, "x")], query=7), _QUERY) is None


def test_constants_are_dropped_and_decision_fields_are_kept():
    rows = [_row("a.py", 3, "parse_payload(1)")]
    quiet = lb.lean(_payload(rows), _QUERY)
    assert set(quiet) == {
        "mode", "match_semantics", "hits", "files_scanned", "result_state",
    }

    loud = lb.lean(_payload(
        rows, target="src", next_cursor="abc-1-def", scan_truncated=True,
        truncated=True, pages_scanned=4, files_total=900, hint="pass next_cursor",
        fallback="raw_window", reason="unindexed", missing_files=["gone.py"],
        missing_files_skipped=1, oversized_files=["big.c"], oversized_files_skipped=1,
        regex_files_skipped=["slow.py"], retrieval_reason="fallback:bodygrep_token_and_line",
        fit_dropped=["oversized_files"], cursor="in-1-cur", brand_new_key=[],
        candidate_files=["a.py", "elsewhere.py"],
    ), _QUERY, "other")
    for key in (
        "next_cursor", "scan_truncated", "truncated", "pages_scanned", "files_total",
        "hint", "fallback", "reason", "missing_files", "missing_files_skipped",
        "oversized_files", "oversized_files_skipped", "regex_files_skipped",
        "retrieval_reason", "fit_dropped", "cursor", "brand_new_key", "target",
        "candidate_files", "result_state",
    ):
        assert key in loud, key
    for key in (
        "budget", "bytes_scanned", "cache_hits", "scan_file_cap", "scan_byte_cap",
        "scan_scope", "scope", "query_tokens", "query_tokens_source",
        "literal_index", "literal_index_pruned", "query",
    ):
        assert key not in loud, key


def test_query_and_target_are_dropped_only_when_the_envelope_names_them():
    rows = [_row("a.py", 3, "parse_payload(1)")]
    payload = _payload(rows, target="src")
    same = lb.lean(payload, _QUERY, "src")
    assert "query" not in same and "target" not in same
    differs = lb.lean(payload, "other", "docs")
    assert differs["query"] == _QUERY and differs["target"] == "src"
    restored = lb.unlean(same, _QUERY, "src")
    assert restored["query"] == _QUERY and restored["target"] == "src"


def test_unlean_refuses_malformed_content():
    assert lb.unlean({"mode": "bodygrep", "matches": []}, "q") is None
    assert lb.unlean({"hits": [{"file": "a.py", "lines": ["x"]}], "query": "q"}, "q") is None
    assert lb.unlean({"hits": [{"lines": ["1: x"]}], "query": "q"}, "q") is None
    assert lb.unlean({"hits": [], "query": 3}, None) is None


def test_fits_counts_the_envelope_fields_added_after_the_fit():
    payload = _payload([_row("a.py", 3, "parse_payload(1)")], next_cursor="c" * 400)
    view = lb.lean(payload, _QUERY)
    meta = {"ok": True, "query": _QUERY}
    exact = w._serialized_response_bytes({
        **meta, "next_cursor": "c" * 400, "result_state": "complete",
        "files_scanned": 1, "scan_truncated": False, "truncated": True,
        "outer_truncated": False, "internal_truncated": True, "bytes": 10 ** 9,
        "content": view, "content_sha256": "0" * 64,
    })
    assert lb.fits(meta, payload, view, exact, w._serialized_response_bytes)
    assert not lb.fits(meta, payload, view, exact - 1, w._serialized_response_bytes)
    assert not lb.fits(meta, payload, None, 10 ** 9, w._serialized_response_bytes)


# ---------------------------------------------------------------------------
# Wiring in worker_ai_tools_mcp
# ---------------------------------------------------------------------------

def test_compact_uses_lean_and_keeps_old_format_byte_for_byte_for_odd_rows(monkeypatch):
    standard = _payload(_sixty_rows()[:5])
    assert "hits" in w._compact_source_graph_content(standard)

    odd_rows = _sixty_rows()[:5]
    odd_rows[2] = {**odd_rows[2], "confidence": 0.5, "evidence_label": "INFERRED"}
    odd = _payload(odd_rows)
    with_lean = w._compact_source_graph_content(copy.deepcopy(odd))
    _no_lean(monkeypatch)
    before = w._compact_source_graph_content(copy.deepcopy(odd))
    assert "hits" not in with_lean
    assert json.dumps(with_lean, sort_keys=True) == json.dumps(before, sort_keys=True)
    assert w._reapply_elided_defaults_in_payload(with_lean) == odd


@pytest.mark.parametrize("variant", ["literal", "regex", "token_and_file"])
def test_source_graph_payload_returns_the_engines_rows(variant):
    query = "re:parse_\\w+" if variant == "regex" else _QUERY
    kind = "literal" if variant == "literal" else variant
    tokens = 2 if variant == "token_and_file" else None
    rows = [_row(path, 5, "parse_payload(x)", query, kind, tokens) for path in _FILES]
    extra = {} if kind == "literal" else {"match_kind": kind}
    payload = _payload(rows, query=query, **extra)
    envelope = {"ok": True, "query": query, "target": None}
    reply = {**envelope, "content": w._compact_source_graph_content(payload, envelope)}
    assert "hits" in reply["content"]
    assert w._source_graph_payload(reply)["matches"] == rows
    assert content_payload(reply)["matches"] == rows


def _repo(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    return root


def _ctx(repo, name):
    return w.WorkerToolContext(
        task_id=f"t-{name}", runner="r", topic="topic", request_id=f"req-{name}",
        repo=repo, authority_repo=repo, source_graph_targets=(), session_topic="topic",
        audit_ledger_path=None, audit_hmac_key_path=None,
    )


def _serve_fixture(tmp_path, monkeypatch, name, payload, *, cap=None, lean_on=True):
    repo = _repo(tmp_path, name)
    source_graph_mod.build_index(repo, incremental=True)
    monkeypatch.setattr(
        source_graph_mod, "bodygrep_query",
        lambda *args, **kwargs: copy.deepcopy(payload),
    )
    if cap is not None:
        monkeypatch.setattr(w, "_source_graph_output_cap", lambda mode: cap)
    if not lean_on:
        _no_lean(monkeypatch)
    return w.source_graph_query(_ctx(repo, name), mode="bodygrep", query=_QUERY, budget=60)


def test_budget_60_reply_returns_all_rows_without_a_spill(tmp_path, monkeypatch):
    payload = _payload(_sixty_rows(), next_cursor=None)
    cap = 8192
    assert len(json.dumps(payload, sort_keys=True)) > cap  # the bloated form cannot fit

    old = _serve_fixture(tmp_path, monkeypatch, "old", payload, cap=cap, lean_on=False)
    assert old["hit_count"] == 60
    assert len(content_payload(old)["matches"]) < 60  # reproduction: rows lost to the fit
    assert "spill_locator" in old or "spill_unavailable_reason" in old
    monkeypatch.undo()

    new = _serve_fixture(tmp_path, monkeypatch, "new", payload, cap=cap)
    assert new["ok"] is True and new["hit_count"] == 60
    assert "spill_locator" not in new and "telemetry" not in new
    assert new["outer_truncated"] is False
    assert "hits" in new["content"]
    assert content_payload(new)["matches"] == payload["matches"]
    assert w._serialized_response_bytes(new) <= cap


def test_lean_reply_is_at_least_60_percent_smaller_and_hashes_are_unchanged(
    tmp_path, monkeypatch,
):
    payload = _payload(_sixty_rows())
    roomy = 1 << 20  # both forms fit, so the rows and the sizes are comparable
    lean_reply = _serve_fixture(tmp_path, monkeypatch, "lean", payload, cap=roomy)
    monkeypatch.undo()
    old_reply = _serve_fixture(
        tmp_path, monkeypatch, "elided", payload, cap=roomy, lean_on=False,
    )

    assert len(content_payload(old_reply)["matches"]) == 60
    assert content_payload(lean_reply)["matches"] == content_payload(old_reply)["matches"]
    before = len(json.dumps({"content": old_reply["content"]}, ensure_ascii=False))
    after = len(json.dumps({"content": lean_reply["content"]}, ensure_ascii=False))
    assert after <= before * 0.4, (before, after)
    # canonical bytes and the hash covering them do not depend on the view.
    assert lean_reply["content_sha256"] == old_reply["content_sha256"]
    assert lean_reply["bytes"] == old_reply["bytes"]


def test_a_reply_whose_lean_form_is_still_over_the_cap_is_fit_as_before(
    tmp_path, monkeypatch,
):
    payload = _payload(_sixty_rows() * 10)
    reply = _serve_fixture(tmp_path, monkeypatch, "tiny", payload, cap=4096)
    assert reply["ok"] is True
    assert (
        "spill_locator" in reply or "spill_unavailable_reason" in reply
        or reply["outer_truncated"] is True
    )


def test_scan_state_stays_visible_when_the_lean_reply_is_incomplete(tmp_path, monkeypatch):
    payload = _payload(
        _sixty_rows()[:6], scan_truncated=True, truncated=True,
        next_cursor="abc-17-def", result_state="incomplete", files_total=900,
    )
    reply = _serve_fixture(tmp_path, monkeypatch, "cursor", payload)
    content = reply["content"]
    assert "hits" in content
    assert content["next_cursor"] == "abc-17-def"
    assert content["scan_truncated"] is True
    assert content["result_state"] == "incomplete"
    assert reply["next_cursor"] == "abc-17-def"


# ---------------------------------------------------------------------------
# Real engine: regex and token_and_file rows round-trip through the wrapper
# ---------------------------------------------------------------------------

def _engine_round_trip(tmp_path, monkeypatch, name, query):
    repo = _repo(tmp_path, name)
    (repo / "pkg").mkdir()
    # No line holds all three tokens, so token_and_line finds nothing and the
    # cascade ends in token_and_file rows that carry token_hits.
    (repo / "pkg" / "one.py").write_text(
        "def one():\n    zephyrquartz = 1\n    mnemonicvortex = 2\n    return 3\n"
        "def two():\n    pair = zephyrquartz + mnemonicvortex\n    xylophonegrid = 1\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "two.py").write_text(
        "zephyrquartz_value = 4\nmnemonicvortex_value = 5\n", encoding="utf-8",
    )
    source_graph_mod.build_index(repo, incremental=True)
    served: list[dict] = []
    real = source_graph_mod.bodygrep_query

    def spy(*args, **kwargs):
        result = real(*args, **kwargs)
        served.append(copy.deepcopy(result))
        return result

    monkeypatch.setattr(source_graph_mod, "bodygrep_query", spy)
    reply = w.source_graph_query(_ctx(repo, name), mode="bodygrep", query=query, budget=60)
    assert reply["ok"] is True and served
    return reply, served[-1]


@pytest.mark.parametrize("name,query", [
    ("regex", "re:(zephyrquartz|mnemonicvortex)_value"),
    ("token_and_file", "zephyrquartz mnemonicvortex xylophonegrid"),
    ("literal", "zephyrquartz"),
])
def test_engine_replies_round_trip_through_the_lean_content(
    tmp_path, monkeypatch, name, query,
):
    reply, engine = _engine_round_trip(tmp_path, monkeypatch, f"eng_{name}", query)
    assert engine["matches"], "fixture must produce rows"
    assert "hits" in reply["content"], "engine rows must be accepted as standard"
    assert content_payload(reply)["matches"] == engine["matches"]
