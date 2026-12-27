"""NF-2026-03272: a NEW file, or several places of one file, in ONE apply call.

``semantic_edit_apply`` takes ``create=true`` (a new file, no range fields) and
``edits`` (2 to 8 ranges of one ``file_path``, every line number meaning the
file as it is before the call).  The tests reach the tool the way a model does,
as a JSON-RPC ``tools/call``, with a bound audit ledger so the one-row-per-call
contract is read from the ledger itself.

Run: python3 -m pytest -q tests/test_semantic_edit_one_call_nf03272.py
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import semantic_edit, semantic_edit_applier, stdio_fastmcp
from aiworkhub import worker_ai_tools_mcp as worker_tools

_APPLY = "aiworkhub_worker_semantic_edit_apply"
_PATH = "src/module.py"
_TEXT = "".join(f"line{n}\n" for n in range(1, 11)).encode("utf-8")
_KEYS = ("start_line", "end_line", "expected_first_line", "expected_last_line", "new")
# (start_line, end_line, first line, last line, new): none overlap, none adjacent.
_EDITS = (
    (2, 2, "line2", "line2", "TWO"),
    (5, 6, "line5", "line6", "FIVE\nSIX"),
    (9, 9, "line9", "line9", "NINE"),
)
_ALLOWED = ("src/*.py",)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _edits(*specs: tuple[Any, ...]) -> list[dict[str, Any]]:
    return [dict(zip(_KEYS, spec)) for spec in specs]


def _repo(tmp_path: Path, name: str = "repo", content: bytes = _TEXT) -> Path:
    root = tmp_path / name
    (root / "src").mkdir(parents=True)
    (root / _PATH).write_bytes(content)
    return root


class _Worker:
    """The worker MCP tools reached the way a model reaches them, with a ledger."""

    def __init__(self, root: Path, tmp_path: Path, name: str = "worker") -> None:
        self.root = root
        self.ledger = tmp_path / f"{name}.jsonl"
        self.key = tmp_path / f"{name}.key"
        self.key.write_bytes(b"k" * 32)
        self.server = stdio_fastmcp.FallbackFastMCP(name)
        worker_tools.register_tools(
            self.server,
            worker_tools.WorkerToolContext(
                task_id="TASK", runner="runner", topic="topic", request_id="request",
                repo=root, authority_repo=root, source_graph_targets=(_PATH,),
                session_topic="topic", audit_ledger_path=self.ledger,
                audit_hmac_key_path=self.key, allowed_writes=_ALLOWED,
            ),
        )

    def rpc(self, method: str, params: dict[str, Any]) -> Any:
        return stdio_fastmcp._dispatch(self.server.name, self.server._tools, method, params)

    def apply(self, **arguments: Any) -> dict[str, Any]:
        reply = self.rpc("tools/call", {"name": _APPLY, "arguments": arguments})
        assert "isError" not in reply, reply
        return json.loads(reply["content"][0]["text"])

    def verify(self) -> dict[str, Any]:
        return worker_tools.verify_audit_ledger(
            self.ledger, self.key,
            task_id="TASK", runner="runner", topic="topic", request_id="request",
        )

    def read(self, path: str = _PATH) -> bytes:
        return (self.root / path).read_bytes()


# -- create=true in one call ---------------------------------------------------


def test_create_in_one_call_writes_the_file_and_one_ledger_row(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    reply = worker.apply(
        file_path="src/fresh.py", create=True, new="x = 1\n", idempotency_key="c1"
    )

    assert reply["ok"] is True, reply
    assert worker.read("src/fresh.py") == b"x = 1\n"
    assert (reply["path"], reply["created"], reply["before_sha256"]) == ("src/fresh.py", True, "")
    assert reply["after_sha256"] == _sha(b"x = 1\n")
    counts = worker.verify()["successful_call_count_by_tool"]
    assert counts.get("semantic_edit_apply") == 1
    assert counts.get("semantic_edit_prepare", 0) == 0
    assert len(worker.verify()["semantic_edit_apply_receipts"]) == 1


def test_create_refuses_an_existing_path_and_writes_nothing(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(file_path=_PATH, create=True, new="x\n", idempotency_key="c1")

    assert refused["ok"] is False
    assert refused["reason"].startswith("semantic_edit_create_target_exists")
    assert worker.read() == _TEXT


def test_create_refuses_a_path_outside_allowed_writes(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(file_path="docs/x.md", create=True, new="x\n", idempotency_key="c1")

    assert refused["ok"] is False
    assert refused["reason"].startswith("semantic_edit_path_not_allowed")
    assert not (worker.root / "docs").exists()


@pytest.mark.parametrize(
    ("extra", "named"),
    [
        ({"start_line": 0, "end_line": 0}, ["start_line", "end_line"]),
        ({"start_line": 1, "end_line": 1}, ["start_line", "end_line"]),
        ({"expected_first_line": "x"}, ["expected_first_line"]),
        ({"target_id": "abc"}, ["target_id"]),
        ({"edits": _edits(*_EDITS[:2])}, ["edits"]),
    ],
    ids=["zero-range", "range", "anchor", "target", "edits"],
)
def test_create_together_with_range_fields_is_refused(tmp_path, extra, named):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(
        file_path="src/fresh.py", create=True, new="x\n", idempotency_key="c1", **extra
    )

    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_apply_input_invalid"
    assert refused["invalid_fields"] == named
    assert "create: true" in refused["next_call"]
    assert not (worker.root / "src" / "fresh.py").exists()


def test_a_one_shot_range_of_lines_zero_names_the_create_form(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(
        file_path="src/fresh.py", start_line=0, end_line=0,
        expected_first_line="a", expected_last_line="a", new="x\n", idempotency_key="c1",
    )

    assert refused["ok"] is False
    assert "create: true" in refused["next_call"]
    assert "idempotency_key" in refused["next_call"]
    assert not (worker.root / "src" / "fresh.py").exists()


def test_create_replay_returns_the_first_receipt_and_other_content_is_refused(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    arguments = {"file_path": "src/fresh.py", "create": True, "new": "x = 1\n",
                 "idempotency_key": "c1"}

    first = worker.apply(**arguments)
    again = worker.apply(**arguments)
    other = worker.apply(**{**arguments, "new": "x = 2\n"})

    assert first["ok"] is True and first["idempotent_replay"] is False
    assert again["ok"] is True and again["idempotent_replay"] is True
    assert again["after_sha256"] == first["after_sha256"]
    assert other["ok"] is False and other["reason"] == "semantic_edit_idempotency_key_conflict"
    assert worker.read("src/fresh.py") == b"x = 1\n"
    assert worker.verify()["successful_call_count_by_tool"]["semantic_edit_apply"] == 1


# -- edits: several ranges of one file in one call --------------------------------


@pytest.mark.parametrize("picked", [(0, 2), (0, 1, 2)], ids=["two", "three"])
def test_edits_in_one_call_give_the_bytes_of_the_same_edits_made_bottom_to_top(
    tmp_path, picked,
):
    specs = [_EDITS[index] for index in picked]
    one = _Worker(_repo(tmp_path, "one"), tmp_path, "one")
    sequential = _Worker(_repo(tmp_path, "sequential"), tmp_path, "sequential")

    reply = one.apply(file_path=_PATH, edits=_edits(*specs), idempotency_key="k")
    for number, (start, end, first, last, new) in enumerate(reversed(specs)):
        step = sequential.apply(
            file_path=_PATH, start_line=start, end_line=end, expected_first_line=first,
            expected_last_line=last, new=new, idempotency_key=f"step-{number}",
        )
        assert step["ok"] is True, step

    assert reply["ok"] is True, reply
    assert one.read() == sequential.read() != _TEXT
    assert reply["mode"] == "one_call_edits"
    assert reply["before_sha256"] == _sha(_TEXT)
    assert reply["after_sha256"] == _sha(one.read())
    assert reply["edits"] == [{"start_line": s, "end_line": e} for s, e, *_ in specs]
    assert reply["range_count"] == len(specs)


def test_edits_write_one_ledger_row_whose_bytes_are_the_sum_over_the_ranges(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    reply = worker.apply(file_path=_PATH, edits=_edits(*_EDITS), idempotency_key="k")

    assert reply["ok"] is True, reply
    verification = worker.verify()
    counts = verification["successful_call_count_by_tool"]
    assert counts.get("semantic_edit_apply") == 1
    assert counts.get("semantic_edit_prepare", 0) == 0
    (row,) = verification["semantic_edit_apply_receipts"]
    assert row["path_sha256"] == _sha(_PATH.encode("utf-8"))
    assert row["range_count"] == 3
    assert row["old_region_bytes"] == len(b"line2\nline5\nline6\nline9\n")
    assert row["replacement_bytes"] == len(b"TWO\nFIVE\nSIX\nNINE\n")
    assert row["file_bytes"] == len(_TEXT)


def test_edits_replay_returns_the_first_receipt_and_other_content_is_refused(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    arguments = {"file_path": _PATH, "edits": _edits(*_EDITS[:2]), "idempotency_key": "k"}

    first = worker.apply(**arguments)
    after_first = worker.read()
    again = worker.apply(**arguments)
    other = worker.apply(**{**arguments, "edits": _edits(*_EDITS[1:])})
    single = worker.apply(
        file_path=_PATH, start_line=1, end_line=1, expected_first_line="line1",
        expected_last_line="line1", new="ONE", idempotency_key="k",
    )

    assert first["ok"] is True and first["idempotent_replay"] is False
    assert again["ok"] is True and again["idempotent_replay"] is True
    assert again["after_sha256"] == first["after_sha256"]
    assert other["ok"] is False and other["reason"] == "semantic_edit_idempotency_key_conflict"
    assert single["ok"] is False and single["reason"] == "semantic_edit_idempotency_key_conflict"
    assert worker.read() == after_first
    assert worker.verify()["successful_call_count_by_tool"]["semantic_edit_apply"] == 1


def test_one_stale_anchor_refuses_every_range_and_names_its_index(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    entries = _edits(*_EDITS)
    entries[1]["expected_first_line"] = "not that line"

    refused = worker.apply(file_path=_PATH, edits=entries, idempotency_key="k")

    assert refused["ok"] is False
    assert refused["reason"].startswith("semantic_edit_anchor_mismatch")
    assert refused["edit_index"] == 1
    assert worker.read() == _TEXT
    entries[1]["expected_first_line"] = "line5"
    assert worker.apply(file_path=_PATH, edits=entries, idempotency_key="k2")["ok"] is True


def test_overlapping_ranges_are_refused_and_name_both_entries(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    entries = _edits((2, 4, "line2", "line4", "A"), (4, 5, "line4", "line5", "B"))

    refused = worker.apply(file_path=_PATH, edits=entries, idempotency_key="k")

    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_ranges_overlap"
    assert (refused["edit_index"], refused["overlaps_edit_index"]) == (1, 0)
    assert worker.read() == _TEXT


def test_a_per_range_guard_refusal_names_the_entry_and_leaves_the_file(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)
    # The second range starts inside itself: line3 is skipped over and dropped.
    entries = _edits((1, 1, "line1", "line1", "ONE"), (3, 4, "line3", "line4", "line4"))

    refused = worker.apply(file_path=_PATH, edits=entries, idempotency_key="k")

    assert refused["ok"] is False
    assert refused["reason"].startswith("semantic_edit_range_edge_dropped")
    assert refused["edit_index"] == 1
    assert worker.read() == _TEXT


def test_the_syntax_guard_runs_on_the_final_text_and_writes_nothing(tmp_path):
    root = _repo(tmp_path, content=b"a = 1\nb = 2\nc = 3\n")
    worker = _Worker(root, tmp_path)
    entries = _edits((1, 1, "a = 1", "a = 1", "a = 10"), (3, 3, "c = 3", "c = 3", "c = ("))

    refused = worker.apply(file_path=_PATH, edits=entries, idempotency_key="k")

    assert refused["ok"] is False
    assert worker.read() == b"a = 1\nb = 2\nc = 3\n"


@pytest.mark.parametrize(
    ("entries", "named"),
    [
        (_edits(_EDITS[0]), ["edits"]),
        (_edits(*([_EDITS[0]] * 9)), ["edits"]),
        ([{"start_line": 1}, *_edits(_EDITS[1])], ["edits[0]"]),
        ([*_edits(_EDITS[0]), {**_edits(_EDITS[1])[0], "end_line": "6"}], ["edits[1].end_line"]),
    ],
    ids=["one", "nine", "missing-keys", "bad-type"],
)
def test_edits_input_is_checked_and_names_the_bad_entry(tmp_path, entries, named):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(file_path=_PATH, edits=entries, idempotency_key="k")

    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_apply_input_invalid"
    assert refused["invalid_fields"] == named
    assert worker.read() == _TEXT


def test_edits_with_new_or_a_target_id_are_refused(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    refused = worker.apply(
        file_path=_PATH, edits=_edits(*_EDITS), new="x", target_id="abc", idempotency_key="k"
    )

    assert refused["ok"] is False
    assert refused["invalid_fields"] == ["target_id", "new"]
    assert worker.read() == _TEXT


def test_bound_ranges_of_different_file_states_are_refused_by_index(tmp_path):
    root = _repo(tmp_path)
    allowed = list(_ALLOWED)
    first = semantic_edit.prepare_line_target(
        root, path=_PATH, start_line=1, end_line=1, allowed_writes=allowed,
        expected_first_line="line1", expected_last_line="line1",
    )
    (root / _PATH).write_bytes(_TEXT.replace(b"line10", b"LINE10"))
    second = semantic_edit.prepare_line_target(
        root, path=_PATH, start_line=3, end_line=3, allowed_writes=allowed,
        expected_first_line="line3", expected_last_line="line3",
    )
    before = (root / _PATH).read_bytes()

    with pytest.raises(
        semantic_edit.SemanticEditError, match="semantic_edit_ranges_file_state_differs:1"
    ):
        semantic_edit_applier.replace_prepared_ranges(
            root, [first, second], ["ONE", "THREE"], allowed_writes=allowed
        )

    assert (root / _PATH).read_bytes() == before


# -- what stays as it was -------------------------------------------------------


def test_single_range_one_shot_and_the_target_id_path_are_unchanged(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    shot = worker.apply(
        file_path=_PATH, start_line=2, end_line=2, expected_first_line="line2",
        expected_last_line="line2", new="TWO", idempotency_key="one-shot",
    )
    prepared = worker.rpc("tools/call", {"name": "aiworkhub_worker_semantic_edit_prepare",
                                         "arguments": {"file_path": _PATH, "start_line": 4,
                                                       "end_line": 4}})
    target_id = json.loads(prepared["content"][0]["text"])["target_id"]
    two_call = worker.apply(target_id=target_id, new="FOUR", idempotency_key="two-call")

    assert shot["ok"] is True and shot["mode"] == "one_shot"
    assert two_call["ok"] is True and "mode" not in two_call
    assert worker.read() == _TEXT.replace(b"line2", b"TWO").replace(b"line4", b"FOUR")


def test_apply_schema_lists_create_and_edits_as_optional(tmp_path):
    worker = _Worker(_repo(tmp_path), tmp_path)

    listed = {tool["name"]: tool for tool in worker.rpc("tools/list", {})["tools"]}
    schema = listed[_APPLY]["inputSchema"]

    assert {"create", "edits"} <= set(schema["properties"])
    assert not {"create", "edits", "new"} & set(schema.get("required", []))
