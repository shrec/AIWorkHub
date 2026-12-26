"""NF-2026-03108: semantic edit is byte-lossless on files that are not UTF-8.

A cp1251 or latin-1 file is read with ``surrogateescape`` and every escaped
byte is written back unchanged.  A caller sees and anchors on the display
form (each invalid run as U+FFFD, the picture Source Graph gives); a kept
legacy line gets its original bytes back, and a changed non-ASCII line is
refused because the encoding is unknown and never guessed.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
from pathlib import Path
from typing import Any, Callable

import pytest

from aiworkhub import semantic_edit, stdio_fastmcp
from aiworkhub import worker_ai_tools_mcp as worker_tools

_PATH = "src/legacy.py"
_PREPARE = "aiworkhub_worker_semantic_edit_prepare"
_APPLY = "aiworkhub_worker_semantic_edit_apply"
_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "manager_semantic_edit.py"
_SURROGATE = re.compile("[\ud800-\udfff]")

# Rows 2 and 4 are legacy text; rows 1, 3 and 5 are ASCII.  "её" is E5 B8 in
# cp1251: one invalid run, so it shows as ONE U+FFFD but escapes to two bytes.
_ROWS = {
    "cp1251": (
        "# -*- coding: cp1251 -*-",
        "# Комментарий: её код",
        "value = 1",
        'name = "Привет"',
        "total = value + 1",
    ),
    "latin-1": (
        "# -*- coding: latin-1 -*-",
        "# Café résumé",
        "value = 1",
        'name = "René"',
        "total = value + 1",
    ),
}
_EOLS = {"lf": b"\n", "crlf": b"\r\n"}
_CASES = [
    pytest.param(encoding, eol, id=f"{encoding}-{name}")
    for encoding in _ROWS
    for name, eol in _EOLS.items()
]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rows(encoding: str) -> list[bytes]:
    return [row.encode(encoding) for row in _ROWS[encoding]]


def _legacy_bytes(encoding: str, eol: bytes) -> bytes:
    raw = b"".join(row + eol for row in _rows(encoding))
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    return raw


def _shown(row: bytes) -> str:
    """What Source Graph shows for ``row``."""
    return row.decode("utf-8", "replace")


def _json_bytes(payload: Any) -> bytes:
    """Both serializations succeed and no lone surrogate is in the reply."""
    text = json.dumps(payload, ensure_ascii=False)
    assert not _SURROGATE.search(text), text
    json.dumps(payload).encode("utf-8")
    return text.encode("utf-8")


def _write(root: Path, raw: bytes) -> Path:
    target = root / _PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return target


class _Client:
    def __init__(self, root: Path) -> None:
        self.server = stdio_fastmcp.FallbackFastMCP("nf03108")
        worker_tools.register_tools(
            self.server,
            worker_tools.WorkerToolContext(
                task_id="TASK", runner="runner", topic="topic", request_id="request",
                repo=root, authority_repo=root, source_graph_targets=(_PATH,),
                session_topic="topic", audit_ledger_path=None,
                audit_hmac_key_path=None, allowed_writes=("src/*.py",),
            ),
        )

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        reply = stdio_fastmcp._dispatch(
            self.server.name, self.server._tools, "tools/call",
            {"name": tool, "arguments": arguments},
        )
        assert "isError" not in reply, reply
        return json.loads(reply["content"][0]["text"])

    def prepare(self, start: int, end: int, first: str, last: str) -> dict[str, Any]:
        reply = self.call(
            _PREPARE, file_path=_PATH, start_line=start, end_line=end,
            expected_first_line=first, expected_last_line=last,
            include_fragment=True,
        )
        assert reply["ok"] is True, reply
        _json_bytes(reply)
        return reply

    def apply(self, target_id: str, new: str, key: str) -> dict[str, Any]:
        reply = self.call(_APPLY, target_id=target_id, new=new, idempotency_key=key)
        _json_bytes(reply)
        return reply


def _manager_main() -> Callable[[list[str]], int]:
    spec = importlib.util.spec_from_file_location("manager_semantic_edit_nf03108", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _manager(
    root: Path, start: int, end: int, first: str, last: str, new: str,
) -> list[str]:
    new_file = root.parent / f"{root.name}-new.txt"
    new_file.write_bytes(new.encode("utf-8"))
    return [
        "--repo", str(root), "--path", _PATH, "--start", str(start),
        "--end", str(end), "--expected-first-line", first,
        "--expected-last-line", last, "--new-file", str(new_file),
    ]


# -- reading --------------------------------------------------------------


@pytest.mark.parametrize(("encoding", "eol"), _CASES)
def test_legacy_text_encodes_back_to_the_same_bytes(
    tmp_path: Path, encoding: str, eol: bytes,
) -> None:
    raw = _legacy_bytes(encoding, eol)
    data, text = semantic_edit.read_utf8_file(_write(tmp_path, raw), _PATH)
    assert data == raw
    assert text.encode("utf-8", "surrogateescape") == raw


def test_display_form_is_the_source_graph_picture() -> None:
    row = _rows("cp1251")[1]
    text = row.decode("utf-8", "surrogateescape")
    shown = semantic_edit._display_text(text)
    assert shown == row.decode("utf-8", "replace")
    assert not _SURROGATE.search(shown)
    # One U+FFFD for the E5 B8 run, though it escapes to two surrogates.
    assert shown.count("\ufffd") < len(_SURROGATE.findall(text))


def test_nul_byte_in_non_utf8_content_is_still_refused(tmp_path: Path) -> None:
    _write(tmp_path, b"value = 1\n# \xff\x00\n")
    with pytest.raises(semantic_edit.SemanticEditError) as raised:
        semantic_edit.prepare_line_target(
            tmp_path, path=_PATH, start_line=1, end_line=1, allowed_writes=["src/*"],
        )
    assert str(raised.value) == f"semantic_edit_utf8_required:{_PATH}"


def test_utf8_file_with_nul_still_reads_strictly(tmp_path: Path) -> None:
    raw = "value = 'é'\x00\n".encode("utf-8")
    _data, text = semantic_edit.read_utf8_file(_write(tmp_path, raw), _PATH)
    assert text == raw.decode("utf-8")


# -- worker prepare/apply ---------------------------------------------------


@pytest.mark.parametrize(("encoding", "eol"), _CASES)
def test_worker_edits_an_ascii_line_and_keeps_every_other_byte(
    tmp_path: Path, encoding: str, eol: bytes,
) -> None:
    raw = _legacy_bytes(encoding, eol)
    target = _write(tmp_path, raw)
    client = _Client(tmp_path)
    prepared = client.prepare(3, 3, "value = 1", "value = 1")
    applied = client.apply(prepared["target_id"], "value = 2", "ascii")
    assert applied["ok"] is True, applied
    after = target.read_bytes()
    assert after == raw.replace(b"value = 1" + eol, b"value = 2" + eol)
    assert applied["before_sha256"] == _sha(raw)
    assert applied["after_sha256"] == _sha(after)


@pytest.mark.parametrize(("encoding", "eol"), _CASES)
def test_worker_restores_a_legacy_line_kept_in_display_form(
    tmp_path: Path, encoding: str, eol: bytes,
) -> None:
    raw = _legacy_bytes(encoding, eol)
    rows = _rows(encoding)
    target = _write(tmp_path, raw)
    client = _Client(tmp_path)
    shown = _shown(rows[1])
    prepared = client.prepare(2, 3, shown, "value = 1")
    assert prepared["fragment"] == _shown(rows[1] + eol + rows[2] + eol)
    applied = client.apply(prepared["target_id"], f"{shown}\nvalue = 2\n", "keep")
    assert applied["ok"] is True, applied
    after = target.read_bytes()
    assert after == raw.replace(b"value = 1" + eol, b"value = 2" + eol)
    assert applied["after_sha256"] == _sha(after)


@pytest.mark.parametrize(("encoding", "eol"), _CASES)
def test_worker_refuses_a_changed_legacy_line_and_leaves_the_file(
    tmp_path: Path, encoding: str, eol: bytes,
) -> None:
    raw = _legacy_bytes(encoding, eol)
    target = _write(tmp_path, raw)
    client = _Client(tmp_path)
    prepared = client.prepare(2, 3, _shown(_rows(encoding)[1]), "value = 1")
    refused = client.apply(prepared["target_id"], "# changé\nvalue = 2\n", "changed")
    assert refused["ok"] is False
    assert refused["reason"] == "semantic_edit_legacy_line_changed:0"
    assert refused["replacement_line"] == 1
    assert refused["line"] == "# changé"
    assert "outside the prepared range" in refused["next_call"]
    assert target.read_bytes() == raw


def test_worker_anchor_mismatch_on_a_legacy_file_shows_display_form(
    tmp_path: Path,
) -> None:
    raw = _legacy_bytes("cp1251", b"\n")
    _write(tmp_path, raw)
    reply = _Client(tmp_path).call(
        _PREPARE, file_path=_PATH, start_line=2, end_line=2,
        expected_first_line="no such line", expected_last_line="no such line",
    )
    assert reply["ok"] is False, reply
    assert reply["reason"].startswith("semantic_edit_anchor_mismatch:")
    assert reply["actual_first_line"] == _shown(_rows("cp1251")[1])
    _json_bytes(reply)


def test_worker_relocates_a_second_range_in_a_legacy_file(tmp_path: Path) -> None:
    raw = _legacy_bytes("cp1251", b"\r\n")
    target = _write(tmp_path, raw)
    client = _Client(tmp_path)
    first = client.prepare(3, 3, "value = 1", "value = 1")
    second = client.prepare(5, 5, "total = value + 1", "total = value + 1")
    assert client.apply(first["target_id"], "value = 1\nextra = 0", "a")["ok"] is True
    applied = client.apply(second["target_id"], "total = value + 2", "b")
    assert applied["ok"] is True, applied
    after = target.read_bytes()
    assert after == raw.replace(b"value = 1\r\n", b"value = 1\r\nextra = 0\r\n").replace(
        b"total = value + 1", b"total = value + 2"
    )
    assert applied["before_sha256"] != _sha(raw)
    assert applied["after_sha256"] == _sha(after)


# -- manager script ---------------------------------------------------------


@pytest.mark.parametrize(("encoding", "eol"), _CASES)
def test_manager_script_edits_a_legacy_file_losslessly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], encoding: str, eol: bytes,
) -> None:
    root = tmp_path / "repo"
    raw = _legacy_bytes(encoding, eol)
    target = _write(root, raw)
    shown = _shown(_rows(encoding)[1])
    main = _manager_main()
    assert main(_manager(root, 2, 3, shown, "value = 1", f"{shown}\nvalue = 2\n")) == 0
    receipt = json.loads(capsys.readouterr().out)
    _json_bytes(receipt)
    after = target.read_bytes()
    assert after == raw.replace(b"value = 1" + eol, b"value = 2" + eol)
    assert receipt["before_sha256"] == _sha(raw)
    assert receipt["file_bytes"] == len(after)


def test_manager_script_refuses_a_changed_legacy_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    raw = _legacy_bytes("cp1251", b"\n")
    target = _write(root, raw)
    shown = _shown(_rows("cp1251")[1])
    main = _manager_main()
    assert main(_manager(root, 2, 3, shown, "value = 1", "# новый\nvalue = 2\n")) == 1
    refusal = json.loads(capsys.readouterr().err)
    _json_bytes(refusal)
    assert refusal["reason"] == "semantic_edit_legacy_line_changed:0"
    assert target.read_bytes() == raw


# -- replacement rule and guards ----------------------------------------------


def test_legacy_lines_sharing_one_display_form_are_restored_in_order() -> None:
    raw = b"# \xe9 x\nmid = 1\n# \xe8 x\n"
    text = raw.decode("utf-8", "surrogateescape")
    next_text, _metrics = semantic_edit.apply_line_ranges(
        text, [{"start_line": 1, "end_line": 3, "new": "# \ufffd x\nmid = 2\n# \ufffd x\n"}],
    )
    assert next_text.encode("utf-8", "surrogateescape") == b"# \xe9 x\nmid = 2\n# \xe8 x\n"


def test_edge_drop_listing_of_a_legacy_line_is_display_form() -> None:
    text = b"# \xe9 head\nx = 1\ny = 2\n".decode("utf-8", "surrogateescape")
    with pytest.raises(semantic_edit.SemanticEditEdgeDropped) as raised:
        semantic_edit.apply_line_ranges(
            text, [{"start_line": 1, "end_line": 3, "new": "x = 1\ny = 3\n"}],
        )
    assert raised.value.detail["dropped_lines"] == ["1\t# \ufffd head"]
    _json_bytes(raised.value.detail)


def test_utf8_text_keeps_todays_replacement_behaviour() -> None:
    next_text, _metrics = semantic_edit.apply_line_ranges(
        "a = 'é'\nb = 1\n", [{"start_line": 1, "end_line": 1, "new": "a = 'ü'"}],
    )
    assert next_text == "a = 'ü'\nb = 1\n"
    # A lone surrogate never reaches a UTF-8 file as a raw byte.
    with pytest.raises(UnicodeEncodeError):
        semantic_edit.apply_line_ranges(
            "a = 1\n", [{"start_line": 1, "end_line": 1, "new": "a = '\udce9'"}],
        )


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_coding_cookie_file_passes_a_good_edit_and_refuses_a_broken_one(
    tmp_path: Path, eol: bytes,
) -> None:
    raw = _legacy_bytes("cp1251", eol)
    text = raw.decode("utf-8", "surrogateescape")
    good = text.replace("value = 1", "value = 2")
    bad = text.replace("value = 1", "value = (")
    assert semantic_edit.syntax_regression(_PATH, text, good) == ""
    assert semantic_edit.syntax_regression(_PATH, text, bad).startswith(
        f"semantic_edit_syntax_regression:{_PATH}:"
    )
    target = _write(tmp_path, raw)
    client = _Client(tmp_path)
    prepared = client.prepare(3, 3, "value = 1", "value = 1")
    refused = client.apply(prepared["target_id"], "value = (", "broken")
    assert refused["ok"] is False
    assert refused["reason"].startswith(f"semantic_edit_syntax_regression:{_PATH}:")
    assert target.read_bytes() == raw
    prepared = client.prepare(3, 3, "value = 1", "value = 1")
    assert client.apply(prepared["target_id"], "value = 2", "good")["ok"] is True
    assert target.read_bytes() == raw.replace(b"value = 1", b"value = 2")


def test_legacy_python_without_a_cookie_compiles_as_bytes_without_crashing() -> None:
    raw = b"# \xe9\nvalue = 1\n"
    text = raw.decode("utf-8", "surrogateescape")
    assert semantic_edit.syntax_regression(_PATH, text, text.replace("1", "2")) == ""
    broken = semantic_edit.syntax_regression(_PATH, text, text.replace("1", "("))
    try:
        compile(raw, _PATH, "exec", dont_inherit=True)
    except SyntaxError:
        # Python 3.14 refuses the file itself without a cookie: no regression to guard.
        assert broken == ""
    else:
        assert broken.startswith(f"semantic_edit_syntax_regression:{_PATH}:2:")
