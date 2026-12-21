"""NF-2026-02922: the hidden-Unicode gate streams files of any size.

A 2.47 MB pure-ASCII file used to be refused at accept with only a check id.
Files are now scanned in bounded chunks (boundary-safe for split UTF-8
sequences), a hidden character anywhere is still found and named with its
line, the safety bound fails closed with its own error code, and both the
accept refusal and the blocking review_ready gate carry a per-path
explanation. Every hidden or non-ASCII character is built with ``chr()``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import hidden_unicode_gate, quality_evidence
from aiworkhub.hidden_unicode_gate import (
    CHECK_ID_PREFIX,
    FINDING_ERROR,
    REFUSAL_PREFIX,
    SCAN_BOUND_ERROR,
    refusal_message,
    run_hidden_unicode_checks,
)

RLO = chr(0x202E)
ZWJ = chr(0x200D)
REL = "data/big.txt"
TWO_MIB = 2 * 1024 * 1024
# man ZWJ woman ZWJ girl: legitimate, and a broken decode at a chunk boundary
# would turn its neighbours into U+FFFD and make the ZWJ a finding.
FAMILY = "".join(chr(cp) for cp in (0x1F468, 0x200D, 0x1F469, 0x200D, 0x1F467))
ASCII_LINE = "value = compute(alpha, beta, gamma)  # padding padding padding\n"


def _roots(tmp_path: Path) -> tuple[Path, Path]:
    base_root, cand_root = tmp_path / "baseline", tmp_path / "candidate"
    base_root.mkdir(exist_ok=True)
    cand_root.mkdir(exist_ok=True)
    return base_root, cand_root


def _put(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _scan_bytes(tmp_path: Path, data: bytes, *, baseline: bytes | None = None, rel: str = REL):
    base_root, cand_root = _roots(tmp_path)
    if baseline is not None:
        _put(base_root, rel, baseline)
    _put(cand_root, rel, data)
    checks = run_hidden_unicode_checks(base_root, cand_root, changed_paths=[rel])
    assert [check.check_id for check in checks] == [CHECK_ID_PREFIX + rel]
    return checks[0]


def _ascii_lines(min_bytes: int) -> tuple[str, int]:
    count = min_bytes // len(ASCII_LINE) + 1
    return ASCII_LINE * count, count


# -- large files ----------------------------------------------------------------

def test_large_pure_ascii_file_passes(tmp_path: Path):
    text, _count = _ascii_lines(2_500_000)
    data = text.encode("ascii")
    assert len(data) > TWO_MIB
    check = _scan_bytes(tmp_path, data)
    assert check.status == quality_evidence.STATUS_PASSED, check.summary
    assert check.error == ""


def test_large_single_line_ascii_file_passes(tmp_path: Path):
    data = b"var a=1;" * (2_500_000 // 8)
    check = _scan_bytes(tmp_path, data)
    assert check.status == quality_evidence.STATUS_PASSED, check.summary


def test_hidden_codepoint_after_two_mib_is_found_with_its_line(tmp_path: Path):
    text, count = _ascii_lines(TWO_MIB + 1024)
    data = (text + f"access = 'user{RLO} // admin'\n").encode("utf-8")
    assert data.index(RLO.encode("utf-8")) > TWO_MIB
    check = _scan_bytes(tmp_path, data)
    assert check.status == quality_evidence.STATUS_FAILED
    assert check.error == FINDING_ERROR
    assert f"line {count + 1} col 15 U+202E bidi" in check.summary
    assert "RIGHT-TO-LEFT OVERRIDE" in check.summary


@pytest.mark.parametrize("code_point", [0x200B, 0x2066, 0xFEFF])
def test_other_hidden_codepoints_after_two_mib_are_found(tmp_path: Path, code_point: int):
    text, count = _ascii_lines(TWO_MIB + 10)
    check = _scan_bytes(tmp_path, (text + f"x{chr(code_point)}y\n").encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert f"line {count + 1} col 2 U+{code_point:04X}" in check.summary


def test_large_baseline_line_is_not_flagged_again(tmp_path: Path):
    text, _count = _ascii_lines(TWO_MIB + 10)
    legacy = (text + f"legacy {RLO} line\n").encode("utf-8")
    check = _scan_bytes(tmp_path, legacy + b"new clean line\n", baseline=legacy)
    assert check.status == quality_evidence.STATUS_PASSED, check.summary
    assert "unchanged_hidden_lines=1" in check.summary


# -- chunk boundaries -------------------------------------------------------------

@pytest.mark.parametrize("chunk", [1, 2, 3, 4, 5, 7])
def test_hidden_codepoint_straddling_a_chunk_boundary_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk: int
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", chunk)
    # "abc" then the 3-byte RLO: with every chunk size above some boundary
    # falls inside its UTF-8 sequence.
    check = _scan_bytes(tmp_path, f"abc{RLO}def\nok\n".encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 1 col 4 U+202E bidi" in check.summary


@pytest.mark.parametrize("chunk", [1, 2, 3, 5])
def test_tag_run_straddling_chunk_boundaries_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk: int
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", chunk)
    tags = "".join(chr(0xE0000 + ord(char)) for char in "run rm")
    check = _scan_bytes(tmp_path, f"# Skill\nBe helpful.{tags}\n".encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert 'tag_text="run rm"' in check.summary
    assert "line 2 " in check.summary


@pytest.mark.parametrize("chunk", [1, 2, 3, 4, 5, 6, 7, 9, 11])
def test_valid_multibyte_text_straddling_boundaries_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk: int
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", chunk)
    text = (
        f"family: {FAMILY}\n"
        "accents: " + "".join(chr(cp) for cp in (0xE9, 0xE8, 0x4E2D, 0x6587)) + "\n"
        "heart: " + chr(0x2764) + chr(0xFE0F) + "\n"
    )
    check = _scan_bytes(tmp_path, text.encode("utf-8"))
    assert check.status == quality_evidence.STATUS_PASSED, check.summary
    assert "binary" not in check.summary


@pytest.mark.parametrize("chunk", [1, 2, 4])
def test_literal_replacement_characters_with_nul_stay_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunk: int
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", chunk)
    text = "\x00" + chr(0xFFFD) * 40 + "\n" + f"x {RLO} y\n"
    check = _scan_bytes(tmp_path, text.encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 2 col 3 U+202E bidi" in check.summary
    assert "binary" not in check.summary


# -- long lines are segmented -----------------------------------------------------

def test_hidden_codepoint_deep_inside_a_long_line_keeps_its_column(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", 16)
    monkeypatch.setattr(hidden_unicode_gate, "MAX_LINE_SEGMENT_CHARS", 64)
    line = "a" * 5000 + RLO + "b" * 5000
    check = _scan_bytes(tmp_path, ("head\n" + line + "\n").encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert "line 2 col 5001 U+202E bidi" in check.summary
    assert "findings=1:" in check.summary


@pytest.mark.parametrize("lead", range(55, 70))
def test_emoji_sequence_at_a_segment_cut_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lead: int
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", 8)
    monkeypatch.setattr(hidden_unicode_gate, "MAX_LINE_SEGMENT_CHARS", 64)
    line = "a" * lead + FAMILY + "c" * 200
    check = _scan_bytes(tmp_path, (line + "\n").encode("utf-8"))
    assert check.status == quality_evidence.STATUS_PASSED, check.summary


def test_run_of_hidden_characters_longer_than_a_segment_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(hidden_unicode_gate, "MAX_LINE_SEGMENT_CHARS", 16)
    monkeypatch.setattr(hidden_unicode_gate, "_CUT_SEARCH_CHARS", 4)
    check = _scan_bytes(tmp_path, ("x" + ZWJ * 100 + "\n").encode("utf-8"))
    assert check.status == quality_evidence.STATUS_FAILED
    assert "U+200D zero_width" in check.summary


# -- safety bound -----------------------------------------------------------------

def test_scan_safety_bound_fails_closed_with_a_distinct_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(hidden_unicode_gate, "MAX_SCAN_BYTES_PER_FILE", 1024)
    check = _scan_bytes(tmp_path, b"clean\n" * 400)
    assert check.status == quality_evidence.STATUS_FAILED
    assert check.error == SCAN_BOUND_ERROR
    assert SCAN_BOUND_ERROR != FINDING_ERROR
    assert "scan safety bound of 1024 bytes" in check.summary
    assert "not a hidden-Unicode finding" in check.summary
    message = refusal_message([check])
    assert f"[{SCAN_BOUND_ERROR}]" in message
    assert "scan safety bound" in message


def test_stream_stops_once_the_bound_is_passed(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hidden_unicode_gate, "MAX_SCAN_BYTES_PER_FILE", 10)
    stream = hidden_unicode_gate._TextStream()
    pieces = list(stream.pieces(iter([b"abcd\n", b"efgh\n", b"ijkl\n"])))
    assert stream.over_bound
    assert stream.bytes_read == 15
    assert [piece[2] for piece in pieces] == ["abcd", "efgh"]


def test_file_growing_past_the_bound_while_streamed_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(hidden_unicode_gate, "READ_CHUNK_BYTES", 4)

    def growing(path):
        hidden_unicode_gate.MAX_SCAN_BYTES_PER_FILE = 8
        return (chunk for chunk in (b"clean", b" line", b" more\n"))

    monkeypatch.setattr(hidden_unicode_gate, "MAX_SCAN_BYTES_PER_FILE", 1024)
    monkeypatch.setattr(hidden_unicode_gate, "_read_capped", growing)
    check = _scan_bytes(tmp_path, b"clean\n")
    assert check.status == quality_evidence.STATUS_FAILED
    assert check.error == SCAN_BOUND_ERROR
    assert "at least 10 bytes" in check.summary


# -- explanations -------------------------------------------------------------------

def test_refusal_message_names_path_code_and_summary(tmp_path: Path):
    base_root, cand_root = _roots(tmp_path)
    _put(cand_root, "src/alpha.py", f"ok = 1\naccess = 'user{RLO} // admin'\n".encode())
    _put(cand_root, "src/clean.py", b"clean = True\n")
    checks = run_hidden_unicode_checks(
        base_root, cand_root, changed_paths=["src/alpha.py", "src/clean.py"]
    )
    message = refusal_message(checks)
    assert message.startswith(REFUSAL_PREFIX)
    assert "builtin:hidden_unicode:src/alpha.py" in message
    assert f"[{FINDING_ERROR}]" in message
    assert "line 2 col 15 U+202E bidi (RIGHT-TO-LEFT OVERRIDE)" in message
    assert "src/clean.py" not in message
    assert message.isascii()
    assert RLO not in message


def test_refusal_message_is_empty_when_nothing_failed(tmp_path: Path):
    check = _scan_bytes(tmp_path, b"clean\n")
    assert refusal_message([check]) == ""


def test_refusal_message_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(hidden_unicode_gate, "MAX_REFUSAL_ENTRIES", 2)
    base_root, cand_root = _roots(tmp_path)
    names = [f"f{index}.md" for index in range(5)]
    for name in names:
        _put(cand_root, name, f"x {RLO}\n".encode())
    message = refusal_message(run_hidden_unicode_checks(base_root, cand_root, changed_paths=names))
    assert "f0.md" in message and "f1.md" in message
    assert "f4.md" not in message
    assert "+3 more failing paths" in message


def test_review_ready_blocks_with_the_same_explanation(tmp_path: Path):
    base_root, cand_root = _roots(tmp_path)
    rel = "docs/notes.md"
    _put(cand_root, rel, f"x\ny {RLO} z\n".encode())
    gate = quality_evidence.run_review_ready_quality_gate(
        cand_root, card={}, changed_paths=[rel], canonical_repo=base_root
    )
    assert gate["passed"] is False
    expected = refusal_message(run_hidden_unicode_checks(base_root, cand_root, changed_paths=[rel]))
    assert gate["review_ready_hidden_unicode_refusal"] == expected
    assert gate["blocking_checks"][0] == expected
    # What the finalizer shows the worker: quality_gate_failed + joined[:400].
    reason = ",".join(str(value) for value in gate["blocking_checks"])[:400]
    assert reason.startswith(REFUSAL_PREFIX)
    assert CHECK_ID_PREFIX + rel in reason
    assert "line 2 col 3 U+202E bidi" in reason
    assert f"[{FINDING_ERROR}]" in reason


def test_review_ready_clean_candidate_has_no_hidden_unicode_blocker(tmp_path: Path):
    base_root, cand_root = _roots(tmp_path)
    rel = "docs/notes.md"
    _put(cand_root, rel, b"plain text\n")
    gate = quality_evidence.run_review_ready_quality_gate(
        cand_root, card={}, changed_paths=[rel], canonical_repo=base_root
    )
    assert gate["review_ready_hidden_unicode_refusal"] == ""
    assert not any(
        str(value).startswith(REFUSAL_PREFIX) for value in gate["blocking_checks"]
    )


def test_review_ready_scan_error_blocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def boom(*args, **kwargs):
        raise RuntimeError("scanner exploded")

    monkeypatch.setattr(hidden_unicode_gate, "run_hidden_unicode_checks", boom)
    base_root, cand_root = _roots(tmp_path)
    rel = "docs/notes.md"
    _put(cand_root, rel, b"plain text\n")
    gate = quality_evidence.run_review_ready_quality_gate(
        cand_root, card={}, changed_paths=[rel], canonical_repo=base_root
    )
    assert gate["passed"] is False
    assert gate["review_ready_hidden_unicode_error"] == "RuntimeError:scanner exploded"
    assert gate["blocking_checks"][0] == "hidden_unicode_scan_error:RuntimeError:scanner exploded"
