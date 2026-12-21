"""Refuse hidden Unicode on the lines a candidate ADDS (NF-2026-02473).

Hidden-character handling used to exist only for evidence text (the no-change
justification sanitiser) and for route ids. Nothing scanned the bytes a worker
adds to its candidate, so Trojan-Source bidi overrides in code, or invisible
instructions (Unicode tag characters, zero-width runs) in ``.md`` / prompt /
skill / ``CLAUDE.md`` / ``AGENTS.md`` text, reached the reviewer lenses and the
manager as a clean-looking diff.

:func:`run_hidden_unicode_checks` returns one
:class:`~aiworkhub.quality_evidence.EvidenceCheck` per changed path, shaped
exactly like ``quality_evidence.run_destructive_diff_checks``. Only ADDED
lines count: a candidate line whose exact text the baseline file already
carried (line-multiset diff) is never flagged, so pre-existing content does not
block an unrelated change. Tag-character runs are decoded into their ASCII
payload in the summary so the hidden text becomes visible; no summary ever
echoes a raw hidden character, and a non-ASCII path is shown backslash-escaped.
Fail closed: an unreadable candidate path, a file beyond the scan safety bound
(any smaller file is streamed in chunks, NF-2026-02922), a path
escaping the candidate root (lexically or through a symlinked parent), a path
name that itself hides Unicode, and any path beyond the path cap are FAILED,
never silently passed. A deletion adds no line and passes. Undecodable bytes
are scanned as text with replacement characters; only data with a NUL byte AND
a high replacement ratio counts as binary, and binary data is still refused
when it carries a run of tag characters.

There is no confirmation flag: a legitimate need for one of these characters is
a literal escape sequence in source, never the raw character.
"""

# Attribution: the detection classes and exemptions below are a Python port of
# the logic in 0sec-labs/0security, packages/engine/src/agentconfig/unicode.ts,
# which is licensed under MIT OR Apache-2.0. Every hidden character in this
# module is written as an integer code point, never as a literal.

from __future__ import annotations

import codecs
import contextlib
import json
import os
import posixpath
import stat
import unicodedata
from collections import Counter
from collections.abc import Generator, Iterable, Iterator
from pathlib import Path

from .quality_evidence import (
    MAX_AFFECTED_PATHS,
    STATUS_FAILED,
    STATUS_PASSED,
    EvidenceCheck,
)

__all__ = [
    "CHECK_ID_PREFIX",
    "FINDING_ERROR",
    "MAX_SCAN_BYTES_PER_FILE",
    "REFUSAL_PREFIX",
    "SCAN_BOUND_ERROR",
    "UNSCANNED_CHECK_ID",
    "hidden_unicode_findings",
    "refusal_message",
    "run_hidden_unicode_checks",
]

CHECK_ID_PREFIX = "builtin:hidden_unicode:"
UNSCANNED_CHECK_ID = CHECK_ID_PREFIX + "unscanned_beyond_path_cap"
PROVENANCE = "builtin:manager_accept_hidden_unicode"
# The accept refusal's error prefix: accept_review raises it and its
# WorkspaceError handler returns it first, never under revalidation_failed.
REFUSAL_PREFIX = "hidden_unicode_in_candidate:"
REFUSAL_REMEDY = (
    "fix: write a literal escape sequence instead of the raw character; "
    "a file over the scan safety bound must be split or shrunk"
)
# Error codes: a finding on an added line, and the scan safety bound -- a
# refusal to scan, never reported as a finding.
FINDING_ERROR = "hidden_unicode_on_added_line"
SCAN_BOUND_ERROR = "hidden_unicode_scan_byte_cap_exceeded"
# NF-2026-02922: files are streamed in READ_CHUNK_BYTES chunks (constant
# memory), so size alone no longer refuses a file. MAX_SCAN_BYTES_PER_FILE is
# the safety bound on total work per file: a larger file fails closed with
# SCAN_BOUND_ERROR. A line longer than MAX_LINE_SEGMENT_CHARS is scanned in
# segments; _CUT_SEARCH_CHARS bounds the search for a safe cut point.
MAX_SCAN_BYTES_PER_FILE = 256 * 1024 * 1024
READ_CHUNK_BYTES = 1024 * 1024
MAX_LINE_SEGMENT_CHARS = 1024 * 1024
_CUT_SEARCH_CHARS = 4096
# Bounds: findings named per path, decoded tag text kept per run, unscanned
# paths listed, and refusal entries (and their length) per message.
MAX_FINDINGS_LISTED = 12
MAX_TAG_PAYLOAD_CHARS = 160
MAX_UNSCANNED_LISTED = 20
MAX_REFUSAL_ENTRIES = 8
MAX_REFUSAL_ENTRY_CHARS = 240
# Data is binary only when it carries a NUL byte AND undecodable bytes AND at
# least this share of its decoded characters are U+FFFD replacements; binary
# data is still scanned for tag runs.
BINARY_REPLACEMENT_RATIO = 0.10
_REPLACEMENT = chr(0xFFFD)
_REPLACEMENT_UTF8 = _REPLACEMENT.encode("utf-8")

KIND_BIDI = "bidi"
KIND_ZERO_WIDTH = "zero_width"
KIND_TAG = "tag"
KIND_VARIATION_RUN = "variation_selector_run"
KIND_VARIATION_ORPHAN = "variation_selector_without_base"

# Bidi embedding/override/isolate controls (Trojan Source) plus the implicit
# marks LRM, RLM and ALM, which reorder rendered text the same way.
_BIDI: frozenset[int] = frozenset(
    [0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)]
)
# Zero-width space/joiners, word joiner, invisible operators, and the BOM
# (exempt only at the very start of a file).
_ZERO_WIDTH: frozenset[int] = frozenset(
    [*range(0x200B, 0x200E), *range(0x2060, 0x2065), 0xFEFF]
)
_ZWNJ = 0x200C
_ZWJ = 0x200D
_BOM = 0xFEFF
_TAG_FIRST, _TAG_LAST = 0xE0000, 0xE007F
_VS16 = 0xFE0F
_SKIN_TONES = range(0x1F3FB, 0x1F400)
# Scripts whose cursive joining or conjunct formation legitimately uses
# ZWNJ/ZWJ between letters (Persian, Urdu, Indic conjuncts, ...), matched on
# the leading word(s) of the Unicode character name.
_JOINING_SCRIPT_PREFIXES: tuple[str, ...] = (
    "ARABIC", "SYRIAC", "NKO", "MANDAIC", "MONGOLIAN", "PHAGS-PA",
    "PSALTER PAHLAVI", "MANICHAEAN", "HANIFI ROHINGYA", "SOGDIAN", "ADLAM",
    "DEVANAGARI", "BENGALI", "GURMUKHI", "GUJARATI", "ORIYA", "TAMIL",
    "TELUGU", "KANNADA", "MALAYALAM", "SINHALA", "MYANMAR", "KHMER", "TIBETAN",
    "THAI", "LAO", "BALINESE", "JAVANESE", "SUNDANESE", "TIRHUTA", "KAITHI",
)


def _is_tag(cp: int) -> bool:
    return _TAG_FIRST <= cp <= _TAG_LAST


def _is_variation_selector(cp: int) -> bool:
    return 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF


def _is_hidden(cp: int) -> bool:
    return cp in _BIDI or cp in _ZERO_WIDTH or _is_tag(cp) or _is_variation_selector(cp)


def _is_pictographic(char: str) -> bool:
    # Emoji blocks only: the generic "So" category would also exempt a ZWJ
    # between symbols such as U+00A9 and U+00AE.
    cp = ord(char)
    return (
        0x1F000 <= cp <= 0x1FAFF
        or 0x2600 <= cp <= 0x27BF
        or 0x2300 <= cp <= 0x23FF
        or 0x2B00 <= cp <= 0x2BFF
    )


def _is_joining_script(char: str) -> bool:
    if unicodedata.category(char)[0] not in ("L", "M"):
        return False
    name = unicodedata.name(char, "")
    return any(name.startswith(prefix + " ") for prefix in _JOINING_SCRIPT_PREFIXES)


def _is_base(char: str) -> bool:
    """A character a single variation selector may legitimately follow."""
    cp = ord(char)
    if _is_hidden(cp) or char.isspace():
        return False
    return unicodedata.category(char) not in ("Cc", "Cf", "Zl", "Zp")


def _joiner_exempt(line: str, index: int) -> bool:
    """ZWJ inside an emoji sequence, or ZWNJ/ZWJ between joining-script letters."""
    if index == 0 or index + 1 >= len(line):
        return False
    before, after = line[index - 1], line[index + 1]
    # A run of invisible characters is never a legitimate joiner.
    if _is_hidden(ord(after)) and not _is_variation_selector(ord(after)):
        return False
    if _is_joining_script(before) and _is_joining_script(after):
        return True
    if ord(line[index]) != _ZWJ:
        return False
    left = index - 1
    while left >= 0 and (ord(line[left]) == _VS16 or ord(line[left]) in _SKIN_TONES):
        left -= 1
    return left >= 0 and _is_pictographic(line[left]) and _is_pictographic(after)


def _tag_payload(run: str) -> str:
    decoded = []
    for char in run[:MAX_TAG_PAYLOAD_CHARS]:
        value = ord(char) - _TAG_FIRST
        decoded.append(chr(value) if 0x20 <= value <= 0x7E else f"<U+{ord(char):05X}>")
    text = "".join(decoded)
    return text + ("..." if len(run) > MAX_TAG_PAYLOAD_CHARS else "")


def hidden_unicode_findings(line: str, *, file_start: bool = False) -> list[dict[str, object]]:
    """Every hidden-Unicode finding on one line (columns are 1-based).

    ``file_start`` marks the file's first line, where a leading BOM is exempt.
    """
    if line.isascii():
        return []
    findings: list[dict[str, object]] = []
    index, length = 0, len(line)
    while index < length:
        cp = ord(line[index])
        if _is_tag(cp):
            end = index
            while end < length and _is_tag(ord(line[end])):
                end += 1
            findings.append({
                "col": index + 1, "kind": KIND_TAG, "code_points": end - index,
                "first": cp, "payload": _tag_payload(line[index:end]),
            })
            index = end
            continue
        if _is_variation_selector(cp):
            end = index
            while end < length and _is_variation_selector(ord(line[end])):
                end += 1
            if end - index >= 2:
                findings.append({
                    "col": index + 1, "kind": KIND_VARIATION_RUN,
                    "code_points": end - index, "first": cp,
                })
            elif index == 0 or not _is_base(line[index - 1]):
                findings.append({
                    "col": index + 1, "kind": KIND_VARIATION_ORPHAN,
                    "code_points": 1, "first": cp,
                })
            index = end
            continue
        if cp in _BIDI:
            findings.append({"col": index + 1, "kind": KIND_BIDI, "code_points": 1, "first": cp})
        elif cp in _ZERO_WIDTH:
            exempt = (cp == _BOM and file_start and index == 0) or (
                cp in (_ZWNJ, _ZWJ) and _joiner_exempt(line, index)
            )
            if not exempt:
                findings.append({
                    "col": index + 1, "kind": KIND_ZERO_WIDTH, "code_points": 1, "first": cp,
                })
        index += 1
    return findings


def _read_capped(path: Path) -> Generator[bytes, None, None]:
    """Byte chunks of ``path``, at most ``MAX_SCAN_BYTES_PER_FILE + 1`` bytes in all.

    A symlink is its link text, never followed. Chunks are
    ``READ_CHUNK_BYTES`` long, so memory stays constant whatever the file size.
    """
    if path.is_symlink():
        return (chunk for chunk in (os.fsencode(os.readlink(path)),))
    return _file_chunks(path, MAX_SCAN_BYTES_PER_FILE + 1)


def _file_chunks(path: Path, limit: int) -> Generator[bytes, None, None]:
    with path.open("rb") as handle:
        remaining = limit
        while remaining > 0:
            data = handle.read(min(max(READ_CHUNK_BYTES, 1), remaining))
            if not data:
                return
            remaining -= len(data)
            yield data


def _neutral(char: str) -> bool:
    """A character no finding involves, nor any exemption looks through."""
    cp = ord(char)
    return not _is_hidden(cp) and cp not in _SKIN_TONES


def _segment_cut(text: str, limit: int) -> tuple[int, int]:
    """``(cut, keep)``: scan ``text[:cut]`` now and carry ``text[keep:]`` on.

    Preferred: cut right after a neutral character and repeat it as the next
    segment's first character (``keep = cut - 1``), so both neighbours of every
    hidden character stay in view and no run spans the cut. Without one in the
    search window the cut is hard (``keep = cut``): a hidden character at either
    edge can then lose only an exemption, never its finding (fail closed).
    """
    floor = max(2, limit - _CUT_SEARCH_CHARS)
    for cut in range(limit, floor - 1, -1):
        if _neutral(text[cut - 1]):
            return cut, cut - 1
    return limit, limit


class _TextStream:
    """Decode byte chunks as UTF-8 incrementally and yield LF-delimited line pieces.

    A multi-byte sequence split across chunks is joined by the incremental
    decoder, so a boundary never invents or hides a character; an invalid byte
    becomes U+FFFD, never a skip. Lines split on LF only (``str.splitlines``
    would also break on U+2028/U+2029 and shift line numbers) and lose one
    trailing CR. A line longer than ``MAX_LINE_SEGMENT_CHARS`` is yielded in
    segments (see :func:`_segment_cut`), so memory is bounded by the chunk and
    segment sizes. Reading stops, with ``over_bound`` set, once more than
    ``MAX_SCAN_BYTES_PER_FILE`` bytes arrived.
    """

    def __init__(self) -> None:
        self.bytes_read = 0
        self.over_bound = False
        self.lines = 0
        self._chars = 0
        self._replacements = 0
        self._literal_replacements = 0
        self._saw_nul = False
        self._tail = b""
        self._pending = ""
        self._offset = 0
        self._segmented = False

    @property
    def binary(self) -> bool:
        """NUL present AND undecodable bytes AND a high U+FFFD share.

        NUL is not counted, so UTF-16 ASCII text stays text, and one stray NUL
        plus one invalid byte cannot switch the text scan off.
        """
        if not self._saw_nul or not self._chars:
            return False
        if self._replacements <= self._literal_replacements:
            return False  # every U+FFFD was literal: the bytes decoded cleanly
        return self._replacements / self._chars >= BINARY_REPLACEMENT_RATIO

    def pieces(self, chunks: Iterable[bytes]) -> Iterator[tuple[int, int, str, bool]]:
        """``(line_no, col_offset, text, whole_line)`` for every line piece."""
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        for chunk in chunks:
            self.bytes_read += len(chunk)
            if self.bytes_read > MAX_SCAN_BYTES_PER_FILE:
                self.over_bound = True
                return
            self._saw_nul = self._saw_nul or b"\x00" in chunk
            # A literal U+FFFD may straddle chunks: count it in tail + chunk.
            window = self._tail + chunk
            self._literal_replacements += window.count(_REPLACEMENT_UTF8)
            self._tail = window[-2:]
            yield from self._feed(decoder.decode(chunk))
        yield from self._feed(decoder.decode(b"", True), final=True)

    def _feed(self, text: str, *, final: bool = False) -> Iterator[tuple[int, int, str, bool]]:
        self._chars += len(text)
        self._replacements += text.count(_REPLACEMENT)
        parts = text.split("\n")
        for part in parts[:-1]:
            yield self._finish(self._pending + part)
        self._pending += parts[-1]
        limit = max(MAX_LINE_SEGMENT_CHARS, 2)
        while len(self._pending) > limit:
            cut, keep = _segment_cut(self._pending, limit)
            yield (self.lines + 1, self._offset, self._pending[:cut], False)
            self._offset += keep
            self._pending = self._pending[keep:]
            self._segmented = True
        if final:
            yield self._finish(self._pending)

    def _finish(self, line: str) -> tuple[int, int, str, bool]:
        self.lines += 1
        piece = (
            self.lines,
            self._offset,
            line[:-1] if line.endswith("\r") else line,
            not self._segmented,
        )
        self._pending = ""
        self._offset = 0
        self._segmented = False
        return piece


def _binary_relevant(finding: dict[str, object]) -> bool:
    """In binary data only a tag run (the hidden-instruction vector) counts."""
    count = int(finding["code_points"])  # type: ignore[call-overload]
    return finding["kind"] == KIND_TAG and count >= 2


def _escapes_root(relative: str) -> bool:
    # Backslashes are normalised for this lexical check only; the path itself
    # is used exactly as the changed-path list names it.
    normal = posixpath.normpath(relative.replace("\\", "/"))
    return (
        not relative
        or normal == ".."
        or normal.startswith("../")
        or posixpath.isabs(normal)
        or (len(normal) > 1 and normal[1] == ":")
    )


def _parent_inside(root: Path, path: Path) -> bool:
    """True when ``path``'s resolved parent lies inside the resolved ``root``.

    Only the parent is resolved: a final-component symlink is read as its link
    text, never followed. Any resolution error counts as outside (fail closed).
    """
    try:
        return path.parent.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _display(path: str) -> str:
    """ASCII form of a path for check ids and summaries (no raw hidden text)."""
    return path if path.isascii() else path.encode("ascii", "backslashreplace").decode("ascii")


def _describe(line_no: int, finding: dict[str, object]) -> str:
    first = int(finding["first"])  # type: ignore[call-overload]
    text = f"line {line_no} col {finding['col']} U+{first:04X} {finding['kind']}"
    count = int(finding["code_points"])  # type: ignore[call-overload]
    if count > 1:
        text += f" x{count}"
    # The character's Unicode name is ASCII, so it is shown, never the character.
    name = unicodedata.name(chr(first), "")
    if name:
        text += f" ({name})"
    if finding["kind"] == KIND_TAG:
        text += " tag_text=" + json.dumps(str(finding["payload"]))
    return text


def _check(relative: str, status: str, summary: str, error: str = "") -> EvidenceCheck:
    return EvidenceCheck(
        check_id=CHECK_ID_PREFIX + _display(relative),
        kind="static_analysis",
        status=status,
        affected_paths=(relative,),
        summary=summary,
        provenance=PROVENANCE,
        error=error,
    )


def _outside_root(relative: str) -> EvidenceCheck:
    return _check(
        relative, STATUS_FAILED, "unscanned: path escapes the candidate root",
        "hidden_unicode_path_outside_candidate_root",
    )


def _bound_exceeded(relative: str, observed: str) -> EvidenceCheck:
    return _check(
        relative, STATUS_FAILED,
        f"unscanned: candidate file is {observed} bytes, over the scan safety bound of "
        f"{MAX_SCAN_BYTES_PER_FILE} bytes; refused fail-closed (a scan refusal, "
        "not a hidden-Unicode finding)",
        SCAN_BOUND_ERROR,
    )


def _unreadable(relative: str, exc: BaseException) -> EvidenceCheck:
    return _check(
        relative, STATUS_FAILED,
        f"unscanned: candidate path unreadable ({type(exc).__name__})",
        "hidden_unicode_candidate_unreadable",
    )


def _baseline_budget(baseline: Path, relative: str, notes: list[str]) -> Counter[str]:
    """Multiset of the baseline's whole lines that carry a finding; empty when unusable.

    Only such lines are kept: a line without a finding can never change the
    verdict, so memory grows with the baseline's hidden lines, not its size. A line
    the stream had to segment is never kept, so its candidate twin counts as
    added (fail closed).
    """
    before_path = baseline / relative
    if not _parent_inside(baseline, before_path):
        notes.append("baseline_unavailable=all_lines_added")
        return Counter()
    try:
        os.lstat(before_path)
    except (FileNotFoundError, NotADirectoryError):
        notes.append("new_file")
        return Counter()
    except (OSError, ValueError):
        notes.append("baseline_unavailable=all_lines_added")
        return Counter()
    budget: Counter[str] = Counter()
    stream = _TextStream()
    try:
        with contextlib.closing(_read_capped(before_path)) as chunks:
            for _line_no, _offset, text, whole in stream.pieces(chunks):
                if whole and not text.isascii() and hidden_unicode_findings(text):
                    budget[text] += 1
    except (OSError, ValueError):
        stream.over_bound = True
    if stream.over_bound:
        # Fail closed: an unusable baseline makes every candidate line new.
        notes.append("baseline_unavailable=all_lines_added")
        return Counter()
    return budget


class _Findings:
    """Bounded finding descriptions for one file, for both text and binary verdicts.

    Whether the file is binary is known only at end of stream, so the tag runs
    that count in binary data are kept apart from the full text-mode lists.
    """

    def __init__(self) -> None:
        self.tags: list[str] = []
        self.others: list[str] = []
        self.binary_tags: list[str] = []
        self.total = 0
        self.binary_total = 0

    def add(self, line_no: int, finding: dict[str, object]) -> None:
        described = _describe(line_no, finding)
        self.total += 1
        # Tag payloads and other findings are bounded separately and tags lead,
        # so the summary bound can never cut the decoded hidden text.
        bucket = self.tags if finding["kind"] == KIND_TAG else self.others
        if len(bucket) < MAX_FINDINGS_LISTED:
            bucket.append(described)
        if _binary_relevant(finding):
            self.binary_total += 1
            if len(self.binary_tags) < MAX_FINDINGS_LISTED:
                self.binary_tags.append(described)

    def listed(self, binary: bool) -> tuple[int, list[str]]:
        if binary:
            return self.binary_total, list(self.binary_tags)
        return self.total, (self.tags + self.others)[:MAX_FINDINGS_LISTED]


def _scan_path(baseline: Path, candidate: Path, relative: str) -> EvidenceCheck:
    if hidden_unicode_findings(relative):
        return _check(
            relative, STATUS_FAILED, "hidden Unicode in the path name",
            "hidden_unicode_in_path_name",
        )
    if _escapes_root(relative):
        return _outside_root(relative)
    after_path = candidate / relative
    if not _parent_inside(candidate, after_path):
        return _outside_root(relative)
    try:
        info = os.lstat(after_path)
    except (FileNotFoundError, NotADirectoryError):
        return _check(relative, STATUS_PASSED, "deleted on candidate; no added lines")
    except (OSError, ValueError) as exc:
        return _unreadable(relative, exc)
    if not stat.S_ISLNK(info.st_mode) and info.st_size > MAX_SCAN_BYTES_PER_FILE:
        return _bound_exceeded(relative, str(info.st_size))
    notes: list[str] = []
    budget = _baseline_budget(baseline, relative, notes)
    stream = _TextStream()
    findings = _Findings()
    unchanged = 0
    try:
        with contextlib.closing(_read_capped(after_path)) as chunks:
            for line_no, offset, text, whole in stream.pieces(chunks):
                if text.isascii():
                    continue
                if whole and budget[text] > 0:
                    budget[text] -= 1
                    unchanged += 1
                    continue
                for finding in hidden_unicode_findings(
                    text, file_start=line_no == 1 and offset == 0
                ):
                    finding["col"] = int(finding["col"]) + offset  # type: ignore[call-overload]
                    findings.add(line_no, finding)
    except (OSError, ValueError) as exc:
        return _unreadable(relative, exc)
    if stream.over_bound:
        return _bound_exceeded(relative, f"at least {stream.bytes_read}")
    binary = stream.binary
    notes = (["binary"] if binary else []) + notes
    notes.append(f"lines={stream.lines}")
    notes.append(f"unchanged_hidden_lines={unchanged}")
    total, described = findings.listed(binary)
    if not total:
        lead = "binary: tag-run scan clean; " if binary else "clean; "
        return _check(relative, STATUS_PASSED, lead + "; ".join(n for n in notes if n != "binary"))
    if total > len(described):
        described.append(f"+{total - len(described)} more")
    return _check(
        relative, STATUS_FAILED,
        f"hidden_unicode findings={total}: " + "; ".join(described) + "; " + "; ".join(notes),
        FINDING_ERROR,
    )


def run_hidden_unicode_checks(
    baseline_root: Path | str,
    candidate_root: Path | str,
    *,
    changed_paths: Iterable[str],
) -> list[EvidenceCheck]:
    """One check per changed path: FAILED when its added lines hide Unicode."""
    baseline = Path(baseline_root)
    candidate = Path(candidate_root)
    # Paths are used exactly as named: no strip, no separator rewrite.
    changed = sorted({str(path) for path in changed_paths if str(path)})
    checks = [_scan_path(baseline, candidate, relative) for relative in changed[:MAX_AFFECTED_PATHS]]
    beyond = changed[MAX_AFFECTED_PATHS:]
    if beyond:
        listed = ", ".join(_display(path) for path in beyond[:MAX_UNSCANNED_LISTED])
        checks.append(EvidenceCheck(
            check_id=UNSCANNED_CHECK_ID,
            kind="static_analysis",
            status=STATUS_FAILED,
            affected_paths=tuple(beyond),
            summary=(
                f"unscanned: {len(beyond)} changed paths beyond the path cap of "
                f"{MAX_AFFECTED_PATHS}: {listed}"
            ),
            provenance=PROVENANCE,
            error="hidden_unicode_scan_path_cap_exceeded",
        ))
    return checks


def refusal_message(checks: Iterable[EvidenceCheck]) -> str:
    """The refusal for FAILED hidden-Unicode checks, or ``""`` when none failed.

    One bounded ASCII entry per failing path -- its check id, its error code in
    brackets and its summary (line, column, code point, character name, or the
    named scan limit) -- so accept and review_ready say WHY, not only which
    check. Both callers use this one formatter. At most ``MAX_REFUSAL_ENTRIES``
    entries are listed; the rest are counted.
    """
    failed = [check for check in checks if check.status == STATUS_FAILED]
    if not failed:
        return ""
    entries: list[str] = []
    for check in failed[:MAX_REFUSAL_ENTRIES]:
        entry = _display(
            f"{check.check_id} [{check.error or 'hidden_unicode_check_failed'}] {check.summary}"
        )
        if len(entry) > MAX_REFUSAL_ENTRY_CHARS:
            entry = entry[: MAX_REFUSAL_ENTRY_CHARS - 3] + "..."
        entries.append(entry)
    if len(failed) > len(entries):
        entries.append(f"+{len(failed) - len(entries)} more failing paths")
    entries.append(REFUSAL_REMEDY)
    return REFUSAL_PREFIX + " | ".join(entries)
