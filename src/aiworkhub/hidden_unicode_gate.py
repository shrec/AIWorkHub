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
Fail closed: an unreadable candidate path, a file beyond the byte cap, a path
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

import json
import os
import posixpath
import unicodedata
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from .quality_evidence import (
    MAX_AFFECTED_PATHS,
    STATUS_FAILED,
    STATUS_PASSED,
    EvidenceCheck,
)

__all__ = [
    "CHECK_ID_PREFIX",
    "MAX_SCAN_BYTES_PER_FILE",
    "REFUSAL_PREFIX",
    "UNSCANNED_CHECK_ID",
    "hidden_unicode_findings",
    "run_hidden_unicode_checks",
]

CHECK_ID_PREFIX = "builtin:hidden_unicode:"
UNSCANNED_CHECK_ID = CHECK_ID_PREFIX + "unscanned_beyond_path_cap"
PROVENANCE = "builtin:manager_accept_hidden_unicode"
# The accept refusal's error prefix: accept_review raises it and its
# WorkspaceError handler returns it first, never under revalidation_failed.
REFUSAL_PREFIX = "hidden_unicode_in_candidate:"
# Bounds: bytes read per file (a larger candidate file is refused, not
# skipped), findings named per path, and decoded tag text kept per run.
MAX_SCAN_BYTES_PER_FILE = 2 * 1024 * 1024
MAX_FINDINGS_LISTED = 12
MAX_TAG_PAYLOAD_CHARS = 160
MAX_UNSCANNED_LISTED = 20
# Data is binary only when it carries a NUL byte AND at least this share of its
# decoded characters are U+FFFD replacements; binary data is still scanned for
# tag runs.
BINARY_REPLACEMENT_RATIO = 0.10
_REPLACEMENT = chr(0xFFFD)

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


def _lines(text: str) -> list[str]:
    # Split on LF only: str.splitlines() also breaks on U+2028/U+2029 and C0/C1
    # separators, which would shift line numbers off what a reviewer sees.
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def _read_capped(path: Path) -> bytes:
    """At most ``MAX_SCAN_BYTES_PER_FILE + 1`` bytes; a symlink is its link text."""
    if path.is_symlink():
        return os.fsencode(os.readlink(path))
    with path.open("rb") as handle:
        return handle.read(MAX_SCAN_BYTES_PER_FILE + 1)


def _decode(data: bytes) -> tuple[str, bool]:
    """``(text, is_binary)``; an undecodable byte becomes U+FFFD, never a skip.

    Data is binary only when it carries a NUL byte AND at least
    ``BINARY_REPLACEMENT_RATIO`` of its decoded characters are U+FFFD. NUL is
    not counted, so UTF-16 ASCII text stays text, and one stray NUL plus one
    invalid byte cannot switch the text scan off for the rest of the file.
    """
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        text = data.decode("utf-8", errors="replace")
    if b"\x00" not in data or not text:
        return text, False
    return text, text.count(_REPLACEMENT) / len(text) >= BINARY_REPLACEMENT_RATIO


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


def _baseline_budget(baseline: Path, relative: str, notes: list[str]) -> Counter[str]:
    """Line multiset of the baseline file; empty (all lines added) when unusable."""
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
    try:
        before_bytes = _read_capped(before_path)
    except (OSError, ValueError):
        before_bytes = None
    if before_bytes is None or len(before_bytes) > MAX_SCAN_BYTES_PER_FILE:
        # Fail closed: an unusable baseline makes every candidate line new.
        notes.append("baseline_unavailable=all_lines_added")
        return Counter()
    return Counter(_lines(_decode(before_bytes)[0]))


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
        os.lstat(after_path)
    except (FileNotFoundError, NotADirectoryError):
        return _check(relative, STATUS_PASSED, "deleted on candidate; no added lines")
    except (OSError, ValueError) as exc:
        return _check(
            relative, STATUS_FAILED,
            f"unscanned: candidate path unreadable ({type(exc).__name__})",
            "hidden_unicode_candidate_unreadable",
        )
    try:
        after_bytes = _read_capped(after_path)
    except (OSError, ValueError) as exc:
        return _check(
            relative, STATUS_FAILED,
            f"unscanned: candidate path unreadable ({type(exc).__name__})",
            "hidden_unicode_candidate_unreadable",
        )
    if len(after_bytes) > MAX_SCAN_BYTES_PER_FILE:
        return _check(
            relative, STATUS_FAILED,
            f"unscanned: candidate file exceeds scan cap of {MAX_SCAN_BYTES_PER_FILE} bytes",
            "hidden_unicode_scan_byte_cap_exceeded",
        )
    after_text, binary = _decode(after_bytes)
    notes: list[str] = ["binary"] if binary else []
    budget = _baseline_budget(baseline, relative, notes)
    # Tag payloads and other findings are bounded separately and tags lead, so
    # the summary bound can never cut the decoded hidden text.
    tags: list[str] = []
    others: list[str] = []
    total = 0
    added = 0
    for line_no, line in enumerate(_lines(after_text), start=1):
        if budget[line] > 0:
            budget[line] -= 1
            continue
        added += 1
        for finding in hidden_unicode_findings(line, file_start=line_no == 1):
            if binary and not _binary_relevant(finding):
                continue
            total += 1
            bucket = tags if finding["kind"] == KIND_TAG else others
            if len(bucket) < MAX_FINDINGS_LISTED:
                bucket.append(_describe(line_no, finding))
    notes.append(f"added_lines={added}")
    if not total:
        lead = "binary: tag-run scan clean; " if binary else "clean; "
        return _check(relative, STATUS_PASSED, lead + "; ".join(n for n in notes if n != "binary"))
    described = (tags + others)[:MAX_FINDINGS_LISTED]
    if total > len(described):
        described.append(f"+{total - len(described)} more")
    return _check(
        relative, STATUS_FAILED,
        f"hidden_unicode findings={total}: " + "; ".join(described) + "; " + "; ".join(notes),
        "hidden Unicode on an added candidate line; write a literal escape sequence instead",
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
