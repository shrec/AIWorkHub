"""NF-2026-03269: ``mode="lines"`` serves a comma-separated list of places in one call."""

import dataclasses
import hashlib
import json

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_lines_batch as batch
from aiworkhub import worker_ai_tools_mcp as wtm
from aiworkhub.repository_state import bootstrap_repository

MOD = "pkg/mod.py"
OTHER = "pkg/other.py"
SINGLE_KEYS = {"ok", "file_path", "line_start", "line_end", "total_lines", "source_hash", "text"}


def _lines(count, tag="src"):
    return [f"    value_{tag}_{i:04d} = compute({i}, offset)" for i in range(1, count + 1)]


def _write(root, relative, lines):
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))


def _repo(tmp_path, name, mod_lines, other_lines=None):
    root = tmp_path / name
    root.mkdir()
    bootstrap_repository(root, repo_name=name)
    _write(root, MOD, mod_lines)
    if other_lines is not None:
        _write(root, OTHER, other_lines)
    sg.build_index(root, incremental=False)
    return root


def _ctx(root):
    return wtm.WorkerToolContext(
        task_id="nf03269-task", runner="test", topic="source_graph_lines",
        request_id="nf03269-request", repo=root, authority_repo=root,
        source_graph_targets=(MOD,), allowed_writes=(MOD,),
        session_topic="source_graph_lines", audit_ledger_path=None,
        audit_hmac_key_path=None, rework_overlay_packet=None,
    )


def _read(ctx, query, target=None, **extra):
    return wtm.source_graph_query(
        ctx, mode="lines", target=target, query=query,
        workflow_stage="implementation", compact_replay=False, **extra,
    )


def _numbered(part):
    rows = {}
    for row in part["text"].split("\n"):
        number, separator, content = row.partition(":")
        assert separator == ":"
        rows[int(number)] = content
    return rows


@pytest.fixture
def audit_rows(monkeypatch):
    rows = []
    monkeypatch.setattr(wtm, "_append_audit", lambda ctx, **kwargs: rows.append(kwargs))
    return rows


def test_ranges_of_one_target_come_back_as_parts_with_one_hash(tmp_path):
    lines = _lines(400)
    root = _repo(tmp_path, "ranges", lines)
    reply = _read(_ctx(root), "10-20,30-35", target=MOD)

    assert reply["ok"] is True
    assert reply["not_served"] == []
    first, second = reply["parts"]
    assert set(first) == SINGLE_KEYS and set(second) == SINGLE_KEYS
    assert (first["line_start"], first["line_end"]) == (10, 20)
    assert (second["line_start"], second["line_end"]) == (30, 35)
    assert _numbered(first) == {n: lines[n - 1] for n in range(10, 21)}
    assert _numbered(second) == {n: lines[n - 1] for n in range(30, 36)}
    indexed = sg.file_query(root, MOD, 64, line_range=(10, 20))["contexts"][0]
    assert first["source_hash"] == second["source_hash"] == indexed["file"]["source_hash"]
    assert first == _read(_ctx(root), "10-20", target=MOD)


def test_path_entries_without_target_serve_one_part_per_file(tmp_path):
    mod_lines, other_lines = _lines(100), _lines(50, tag="oth")
    root = _repo(tmp_path, "files", mod_lines, other_lines)
    reply = _read(_ctx(root), f"{MOD}:1-5,{OTHER}:2-3")

    assert reply["ok"] is True
    first, second = reply["parts"]
    assert (first["file_path"], second["file_path"]) == (MOD, OTHER)
    assert _numbered(first) == {n: mod_lines[n - 1] for n in range(1, 6)}
    assert _numbered(second) == {n: other_lines[n - 1] for n in range(2, 4)}
    assert first["source_hash"] != second["source_hash"]
    assert first["source_hash"] == _read(_ctx(root), "1-5", target=MOD)["source_hash"]
    assert second["source_hash"] == _read(_ctx(root), "2-3", target=OTHER)["source_hash"]
    assert second["source_hash"] == hashlib.sha256((root / OTHER).read_bytes()).hexdigest()
    lone = _read(_ctx(root), f"{OTHER}:2-3")
    assert lone["ok"] is True and lone["parts"] == [second]


def test_one_unreadable_entry_names_its_reason_and_the_rest_are_served(tmp_path):
    root = _repo(tmp_path, "mixed", _lines(40))
    ctx = _ctx(root)
    bad = ("pkg/missing.py:1-5", "../outside.py:1-5", "pkg:1-5")
    reply = _read(ctx, ",".join((*bad, f"{MOD}:3-4")))

    assert reply["ok"] is True
    *failed, good = reply["parts"]
    assert [part["requested"] for part in failed] == list(bad)
    for part in failed:
        assert part["ok"] is False
        assert isinstance(part["reason"], str) and part["reason"]
        assert "text" not in part
    assert good["ok"] is True and (good["line_start"], good["line_end"]) == (3, 4)
    assert reply["not_served"] == []

    nothing = _read(ctx, "pkg/missing.py:1-5,pkg/gone.py:1-5")
    assert nothing["ok"] is False and all(part["ok"] is False for part in nothing["parts"])


def test_blank_and_range_less_entries_are_failed_parts_never_a_head_read(tmp_path):
    root = _repo(tmp_path, "blank", _lines(500))
    reply = _read(_ctx(root), "1-3,", target=MOD)
    assert reply["ok"] is True
    assert reply["parts"][1] == {"ok": False, "reason": "lines_entry_empty", "requested": ""}
    no_target = _read(_ctx(root), f"{MOD}:1-3,1-3")
    assert no_target["parts"][1]["reason"] == "lines_mode_requires_target"


def test_entries_that_do_not_fit_the_cap_are_listed_not_served_in_order():
    entries = [f"f{i}.py:1-2" for i in range(4)]
    reads = []

    def read(path, window):
        reads.append((path, window))
        return {
            "ok": True, "file_path": path, "line_start": 1, "line_end": 2,
            "total_lines": 2, "source_hash": "h" * 64, "text": "1:xx\n2:yy",
        }

    def refuse(reason, **fields):
        raise AssertionError(reason)

    cap = 420
    reply = batch.serve(",".join(entries), None, read=read, refuse=refuse, cap=cap)
    size = len(json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert size <= cap
    assert 1 <= len(reply["parts"]) < len(entries)
    assert reply["not_served"] == entries[len(reply["parts"]):]
    assert [part["file_path"] for part in reply["parts"]] == [e.split(":")[0] for e in entries][
        : len(reply["parts"])
    ]
    assert reply["ok"] is True
    assert len(reads) == len(reply["parts"]) + 1  # the first part that did not fit; none after it

    roomy = batch.serve(",".join(entries), None, read=read, refuse=refuse, cap=10_000)
    assert len(roomy["parts"]) == 4 and roomy["not_served"] == []
    tiny = batch.serve(",".join(entries), None, read=read, refuse=refuse, cap=60)
    assert tiny["ok"] is False and tiny["parts"] == [] and tiny["not_served"] == entries


def test_nine_entries_are_refused_by_name_before_any_read(tmp_path, audit_rows):
    root = _repo(tmp_path, "nine", _lines(40))
    reply = _read(_ctx(root), ",".join(["1-2"] * 9), target=MOD)
    assert reply["ok"] is False
    assert reply["reason"] == "lines_batch_too_many_entries"
    assert (reply["requested"], reply["max_entries"]) == (9, 8)
    assert not [row for row in audit_rows if row.get("ok") is True]

    reads = []

    def read(path, window):
        reads.append(window)
        return {"ok": False}

    refused = batch.serve(
        ",".join(["1-2"] * 9), MOD, read=read, cap=10_000,
        refuse=lambda reason, **fields: {"ok": False, "reason": reason, **fields},
    )
    assert refused["reason"] == "lines_batch_too_many_entries" and reads == []
    eight = _read(_ctx(root), ",".join(["1-2"] * 8), target=MOD)
    assert eight["ok"] is True and len(eight["parts"]) == 8


def test_a_single_range_with_a_target_answers_as_before(tmp_path, monkeypatch):
    lines = _lines(400)
    root = _repo(tmp_path, "single", lines)
    expected = _read(_ctx(root), "120-149", target=MOD)

    def boom(*args, **kwargs):
        raise AssertionError("the batch path must not run for one entry with a target")

    monkeypatch.setattr(batch, "serve", boom)
    reply = _read(_ctx(root), "120-149", target=MOD)
    assert reply == expected
    assert set(reply) == SINGLE_KEYS
    assert not batch.is_batch("120-149", MOD)
    assert not batch.is_batch("head", MOD)
    assert not batch.is_batch("1-5", None)
    assert batch.is_batch("10-20,30-35", MOD)
    assert batch.is_batch("a.py:1-5", None)
    no_target = wtm.source_graph_query(_ctx(root), mode="lines", query="1-5")
    assert no_target["reason"] == "lines_mode_requires_target"


def test_a_cursor_with_a_list_is_refused_by_name(tmp_path):
    root = _repo(tmp_path, "cursor", _lines(40))
    reply = _read(_ctx(root), "1-2,5-6", target=MOD, cursor="abc")
    assert (reply["ok"], reply["reason"]) == (False, "lines_mode_has_no_cursor")


def test_every_part_comes_from_the_candidate_binding(tmp_path):
    canonical = _repo(tmp_path, "canonical", _lines(60, tag="canon"), _lines(60, tag="canon"))
    candidate_lines = _lines(60, tag="cand")
    candidate = _repo(tmp_path, "candidate", candidate_lines, _lines(60, tag="cand"))
    binding = wtm.AuthorityBinding(
        db_path=sg.resolve_db_path(candidate), authority_source="candidate_overlay",
        authority_state="review_ready", authority_repo=candidate,
        target_request_id="cand-request", packet_sha256="c" * 64,
    )
    ctx = dataclasses.replace(_ctx(canonical), source_graph_binding_override=binding)
    reply = _read(ctx, f"{MOD}:5-9,{OTHER}:1-2")
    assert [part["ok"] for part in reply["parts"]] == [True, True]
    assert all("cand" in part["text"] and "canon" not in part["text"] for part in reply["parts"])
    plain = _read(_ctx(canonical), f"{MOD}:5-9,{OTHER}:1-2")
    assert all("canon" in part["text"] for part in plain["parts"])


def test_each_entry_is_audited_like_a_single_read(tmp_path, audit_rows):
    root = _repo(tmp_path, "audit", _lines(100))
    _read(_ctx(root), "1-5,10-19", target=MOD)
    rows = [row for row in audit_rows if row.get("tool") == "source_graph"]
    assert len(rows) == 2 and all(row["ok"] is True for row in rows)
    assert [(r["payload"]["line_start"], r["payload"]["line_end"]) for r in rows] == [(1, 5), (10, 19)]


def test_every_served_part_is_registered_as_delivered(tmp_path):
    root = _repo(tmp_path, "delivery", _lines(100), _lines(50, tag="oth"))
    ctx = _ctx(root)
    session = wtm.WorkerSemanticEditSession(ctx)
    reply = _read(ctx, f"{MOD}:1-5,{OTHER}:2-3,pkg/gone.py:1-2")
    assert [part["ok"] for part in reply["parts"]] == [True, True, False]
    assert session.note_source_graph_delivery(reply) == 2
    assert session.note_source_graph_delivery(_read(ctx, "1-5", target=MOD)) == 1
    assert session.note_source_graph_delivery({"ok": True, "parts": []}) == 0
    assert session.note_source_graph_delivery({"ok": False, "parts": reply["parts"]}) == 0
