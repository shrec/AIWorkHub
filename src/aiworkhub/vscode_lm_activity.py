"""Bounded request-owned visible tool journal; never completion authority.

Recognized credential keys, assignments, bearer/API tokens and URL credentials
are redacted again at relay. Arbitrary secrets cannot reliably be detected.
The same redactor serves both manager-chat capture paths.
"""

from __future__ import annotations

import json
import os
import re
import stat
import string
from pathlib import Path
from typing import Any

from .platform_io import current_user_uid, is_windows
from .skill_registry import _PRIVATE_KEY_RE

ACTIVITY_SCHEMA = "aiworkhub.vscode_lm.activity.v1"
ACTIVITY_FILENAME = ".aiworkhub_vscode_lm_activity.jsonl"
MAX_JOURNAL_BYTES = 1024 * 1024
MAX_ROW_BYTES = 16 * 1024
MAX_PREVIEW_BYTES = 4096
REDACTED = "[redacted]"
_CREDENTIAL = r"authorization|api[_-]?key|token|secret|password|credential|cookie"
_SECRET = rf"{_CREDENTIAL}|prompt|model_context"
_KEY = re.compile(_SECRET, re.I)
# A key *names* a secret when the word ends it: api_key and AWS_SECRET_ACCESS_KEY
# do, tokenizer and max_tokens do not.
_CREDENTIAL_NAME = re.compile(
    rf"(?:{_CREDENTIAL}|passwords|credentials|cookies)(?:[_-]?(?:access|base|hash|key|value|\d))*$", re.I
)
_SECRET_NAME = re.compile(rf"{_CREDENTIAL_NAME.pattern}|(?:prompt|model_context)$", re.I)
# Key and separator only, never across a newline. Tried only at the start of a key
# run: one try per keyword made a long unbroken run quadratic.
_ASSIGNMENT = re.compile(
    rf"(?<![\w-])(?=[\w-]*?(?:{_SECRET}))([\w-]+)([\"']?)[ \t]*(:=|=>|==?|:(?!:))[ \t]*", re.I
)
_ASSIGNING = frozenset({"=", ":=", "=>"})
# A quoted value ends on its own line unless the line ends in a backslash, which
# continues it; an unbalanced quote starts an unquoted value.
_VALUE = re.compile(
    r'''"(?:\\(?:\r\n|[\s\S])|[^"\\\n])*"|'(?:\\(?:\r\n|[\s\S])|[^'\\\n])*'|[^\s&,}]+'''
)
# The END marker of a PEM block opened by ``_PRIVATE_KEY_RE`` (owned by skill_registry).
_PRIVATE_KEY_END = re.compile(r"-----END[ A-Z]*PRIVATE KEY(?: BLOCK)?-----", re.I)
_LITERAL_VALUE = re.compile(r"(?:none|null|nil|true|false|undefined|bearer|basic|\d{1,3})[;.)\]]*", re.I)
_SCHEME = re.compile(r"\b(Bearer|Basic)[ \t]+(?!(?:Bearer|Basic)[ \t])[\"'\\]*([^\s\"']+)", re.I)
_SCHEMED_VALUE = re.compile(r"[\"']?(?:Bearer|Basic)[ \t]+([^\s\"']+)", re.I)
# Tried only at the start of a run, so searching a long run of dots stays linear.
_TOKEN_SHAPE = re.compile(r"(?<![A-Za-z0-9._~%+/=-])[A-Za-z0-9._~%+/=-]{16,}(?<!\.)")
_SK_KEY = re.compile(r"\bsk-([A-Za-z0-9_-]{8,})\b")
_URL_CREDENTIAL = re.compile(r"(?<=[A-Za-z0-9+.-])://([^/\s@]+)@")
_OPTION = re.compile(rf"--(?:{_CREDENTIAL})[ \t]+", re.I)
_WORD_JOINER = re.compile(r"[-'’/._–—]")
_WORD_EDGE = string.punctuation + "“”‘’«»„…–—"
_SENTENCE_END = ".,;:!?)]}>*`\\”’»…"
_ALLOWED = {
    "schema_id", "request_id", "repo_id", "sequence", "kind", "text", "call_id", "tool_name",
    "tool_state", "tool_transport", "updated_at", "input_preview", "output_preview",
    "preview_truncated", "elapsed_ms", "error_code", "capture_status", "dropped_events",
    "capture_end", "redaction_coverage",
}


class ActivityCaptureError(RuntimeError):
    """Only the optional activity capture is rejected, never terminal authority."""


def _redact_json(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "[truncated]"
    if isinstance(value, dict):
        return {key: "[redacted]" if _KEY.search(str(key)) else _redact_json(item, depth + 1)
                for key, item in list(value.items())[:40]}
    if isinstance(value, list):
        return [_redact_json(item, depth + 1) for item in value[:40]]
    return redact_text(value, parse_json=False) if isinstance(value, str) else value


def _plain_word(word: str) -> bool:
    """Letters only, and not a long mixed-case run such as base64."""
    letters = all(char.isalpha() or (not char.isascii() and not char.isdigit()) for char in word)
    return letters and (len(word) < 16 or word[1:] == word[1:].lower())


def _is_prose(text: str) -> bool:
    """Only ordinary words; one short number such as ``16-char`` or ``v2`` is allowed."""
    short_numbers = 0
    for word in text.split():
        for part in _WORD_JOINER.split(word.strip(_WORD_EDGE)):
            if not part or _plain_word(part):
                continue
            short_numbers += 1
            if short_numbers > 1 or len(part) > 3:
                return False
    return True


def _is_single_word(value: str) -> bool:
    """One plain word or ``either/or``; unlike prose, ``short-secret`` is not one."""
    return all(_plain_word(part) for part in value.strip(_WORD_EDGE).split("/"))


def _is_sentence_word(value: str) -> bool:
    """An unquoted word as written after a spaced ``=``: letters only, not ``xKqPz``."""
    if value[0] in "\"'":
        return False
    parts = re.split(r"[/'’]", value.lstrip("([{<*`“‘«").rstrip(_SENTENCE_END + "\"'"))
    return any(parts) and all(
        _plain_word(part) and part[1:] in (part[1:].lower(), part[1:].upper()) for part in parts
    )


def _secret_assignment(key: str, separator: str, value: str, *, json_pair: bool, spaced: bool) -> bool:
    """A secret key name with a non-prose value, or a secret-shaped value."""
    body = value.strip("\"'")
    if not body or _LITERAL_VALUE.fullmatch(body):
        return False
    if _SECRET_NAME.search(key) and (json_pair or separator in _ASSIGNING):
        return not (spaced and _is_sentence_word(value))
    if _CREDENTIAL_NAME.search(key):
        # After ':' an ordinary word stays prose ("password: required"), but a quoted
        # value or a mixed-case letter run is a value, as on the '=' path above.
        if value[0] in "\"'" or (body.isalpha() and not _is_sentence_word(value)):
            return True
        return not _is_prose(body)
    return bool(_TOKEN_SHAPE.fullmatch(body.strip(_WORD_EDGE))) and not _is_prose(body)


def _private_key_spans(text: str) -> list[tuple[int, int]]:
    """Each PEM private-key block, BEGIN marker through END marker.

    An unterminated block runs to the end of the input (fail closed), and then no
    later marker needs a search, so the scan stays linear.
    """
    spans: list[tuple[int, int]] = []
    position = 0
    while begin := _PRIVATE_KEY_RE.search(text, position):
        end = _PRIVATE_KEY_END.search(text, begin.end())
        if end is None:
            spans.append((begin.start(), len(text)))
            break
        spans.append((begin.start(), end.end()))
        position = end.end()
    return spans


def _secret_spans(text: str, *, relay: bool) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in _SCHEME.finditer(text):
        value = match[2]
        if relay and not _is_single_word(value):
            spans.append(match.span(2))
            continue
        token = _TOKEN_SHAPE.search(value)
        if token is None:
            continue
        # From the first character after leading punctuation, so "1|<token>" goes whole.
        start = min(token.start(), len(value) - len(value.lstrip(_WORD_EDGE)))
        # Basic credentials are base64, so "basic responsibilities" is not one; nor is
        # a bearer value whose token-shaped run only follows other ordinary words.
        if match[1].lower() == "bearer":
            secret = start == token.start() or not _is_prose(value)
        else:
            secret = not _is_prose(token[0])
        if secret:
            end = len(value.rstrip(_SENTENCE_END))
            spans.append((match.start(2) + start, match.start(2) + end))
    for match in _SK_KEY.finditer(text):
        if "-" not in match[1] or not _is_prose(match[1]):
            spans.append(match.span())
    spans.extend(match.span(1) for match in _URL_CREDENTIAL.finditer(text))
    spans.extend(_private_key_spans(text))
    for match in _OPTION.finditer(text):
        if schemed := _SCHEMED_VALUE.match(text, match.end()):
            spans.append(schemed.span(1))
        elif (found := _VALUE.match(text, match.end())) and not found[0].startswith("-") and (
            relay or found[0][0] in "\"'" or not _is_single_word(found[0])
        ):
            spans.append(found.span())
    # Nested keys share the tail of one long value; examining it again for each of
    # them is quadratic. A value that is not secret itself can still quote a real
    # credential, and such a key is decided once: its value is redacted or is prose.
    examined = redacted = 0
    for match in _ASSIGNMENT.finditer(text):
        key, key_quote, separator = match.groups()
        if match.start() < redacted or (match.start() < examined and not _CREDENTIAL_NAME.search(key)):
            continue
        spaced = match.end(2) < match.start(3) and match.end(3) < match.end()
        if schemed := _SCHEMED_VALUE.match(text, match.end()):
            start, end = schemed.span(1)
            secret = "authorization" in key.lower() or _secret_assignment(
                key, separator, schemed[1], json_pair=False, spaced=spaced
            )
        elif found := _VALUE.match(text, match.end()):
            start, end = found.span()
            json_pair = bool(key_quote) and found[0][0] in "\"'"
            secret = _secret_assignment(key, separator, found[0], json_pair=json_pair, spaced=spaced)
        else:
            continue
        examined = max(examined, end)
        if secret:
            spans.append((start, end))
            redacted = end
    return sorted(
        (start, end) for start, end in spans if text[start:end].strip("\"'.,;)") != REDACTED
    )


def _redact(text: str, *, relay: bool) -> tuple[str, int]:
    """Replace each recognized secret once; overlapping matches are one secret."""
    merged: list[tuple[int, int]] = []
    for start, end in _secret_spans(text, relay=relay):
        if merged and start < merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    pieces: list[str] = []
    position = 0
    for start, end in merged:
        pieces += text[position:start], REDACTED
        position = end
    pieces.append(text[position:])
    return "".join(pieces), len(merged)


def redact_spans(text: str) -> str:
    """Recognized secrets in the whole of ``text``: linear time, never truncated.

    Ordinary prose stays byte-identical. ``Bearer``/``Basic`` is kept and its
    value is redacted only after ``Authorization:``, another secret key, or when
    the value has 16 or more token characters.
    """
    return _redact(text, relay=False)[0]


def redact_captured_message(text: str) -> tuple[str, dict[str, int]]:
    """Chat content for storage plus the event metadata naming how often it was redacted.

    The one entry point of every chat capture path. The metadata is empty when
    nothing was redacted.
    """
    redacted, count = _redact(text, relay=False)
    return redacted, {"redaction_count": count} if count else {}


def redact_text(value: str, *, parse_json: bool = True) -> str:
    """Recognized secrets only, before stdout; preserve valid bounded Unicode.

    Logs and tool metadata are not stored chat, so this relay also redacts a
    short ``Bearer``/``Basic`` value unless it is a plain word.
    """
    text = str(value)
    if parse_json and text.lstrip().startswith(("{", "[")):
        try:
            text = json.dumps(_redact_json(json.loads(text)), ensure_ascii=False)
        except (ValueError, RecursionError):
            pass
    redacted, _count = _redact(text, relay=True)
    bounded = redacted.encode("utf-8", errors="replace")[:MAX_PREVIEW_BYTES]
    return bounded.decode("utf-8", errors="ignore")


class ActivityReader:
    """Single reader cursor, bounded by the producer cap, replay/identity fail closed."""

    def __init__(self, path: Path, home: Path, request_id: str, repo_id: str) -> None:
        if path.absolute() != home.absolute() / ACTIVITY_FILENAME:
            raise ActivityCaptureError("vscode_lm_activity_path_invalid")
        if home.name != "home" or home.parent.name != request_id or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise ActivityCaptureError("vscode_lm_activity_path_identity_invalid")
        self.path, self.home = path.absolute(), home.absolute()
        self.request_id, self.repo_id = request_id, repo_id
        self.offset = 0
        self.sequence = 0
        self.identity: tuple[int, int] | None = None
        self.availability = "unknown"
        self.capture_end = False
        self.dropped_events: int | None = None

    @staticmethod
    def _private(metadata: os.stat_result, *, directory: bool = False) -> None:
        uid = current_user_uid()
        regular = stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
        if not regular or stat.S_ISLNK(metadata.st_mode) or (not directory and metadata.st_nlink != 1) or (not is_windows() and (
            metadata.st_mode & 0o077 or (uid is not None and metadata.st_uid != uid)
        )):
            raise ActivityCaptureError("vscode_lm_activity_owner_invalid")

    def _row(self, raw: bytes, sequence: int) -> dict[str, Any]:
        if len(raw) > MAX_ROW_BYTES:
            raise ActivityCaptureError("vscode_lm_activity_row_limit")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise ActivityCaptureError("vscode_lm_activity_invalid_json") from exc
        if not isinstance(value, dict) or set(value) - _ALLOWED:
            raise ActivityCaptureError("vscode_lm_activity_metadata_invalid")
        # Validate every allowed field before membership, encoding or relay. Optional
        # fields stay optional for legacy journals; present values must be scalars.
        for key, item in value.items():
            expected = bool if key in {"capture_end", "preview_truncated"} else (
                int if key in {"sequence", "elapsed_ms", "dropped_events"} else str
            )
            if type(item) is not expected:
                raise ActivityCaptureError("vscode_lm_activity_metadata_invalid")
            if expected is str:
                try:
                    size = len(item.encode("utf-8"))
                except UnicodeError as exc:
                    raise ActivityCaptureError("vscode_lm_activity_unicode_invalid") from exc
                if size > MAX_PREVIEW_BYTES:
                    raise ActivityCaptureError("vscode_lm_activity_metadata_limit")
        for key, choices in (
            ("tool_transport", {"native", "emulated", "unknown"}),
            ("tool_state", {"started", "completed", "failed"}),
            ("capture_status", {"available", "limited", "unavailable"}),
        ):
            if key in value and value[key] not in choices:
                raise ActivityCaptureError("vscode_lm_activity_metadata_invalid")
        if not isinstance(value, dict) or set(value) - _ALLOWED or (
            value.get("schema_id") != ACTIVITY_SCHEMA or value.get("request_id") != self.request_id
            or value.get("repo_id") != self.repo_id or type(value.get("sequence")) is not int
            or value["sequence"] != sequence or value.get("kind") not in {"tool", "status", "assistant_text", "reasoning"}
        ):
            raise ActivityCaptureError("vscode_lm_activity_identity_or_sequence_invalid")
        if value["kind"] == "tool":
            if value.get("tool_state") not in {"started", "completed", "failed"} or not (
                isinstance(value.get("call_id"), str) and 0 < len(value["call_id"]) <= 200
            ) or not isinstance(value.get("tool_name"), str) or len(value["tool_name"]) > 200:
                raise ActivityCaptureError("vscode_lm_activity_tool_invalid")
        elif value["kind"] in {"assistant_text", "reasoning"}:
            if not (isinstance(value.get("text"), str) and value["text"]):
                raise ActivityCaptureError("vscode_lm_activity_text_invalid")
        elif value.get("capture_status") not in {"available", "limited", "unavailable"}:
            raise ActivityCaptureError("vscode_lm_activity_status_invalid")
        for key in ("dropped_events", "elapsed_ms"):
            if key in value and (type(value[key]) is not int or not 0 <= value[key] <= 86_400_000):
                raise ActivityCaptureError("vscode_lm_activity_count_invalid")
        for key in ("input_preview", "output_preview", "error_code", "text"):
            if key in value:
                if not isinstance(value[key], str) or len(value[key].encode("utf-8")) > MAX_PREVIEW_BYTES:
                    raise ActivityCaptureError("vscode_lm_activity_preview_invalid")
                value[key] = redact_text(value[key])
        for key, item in value.items():
            if isinstance(item, str):
                value[key] = redact_text(item)
        if "capture_end" in value and type(value["capture_end"]) is not bool:
            raise ActivityCaptureError("vscode_lm_activity_end_invalid")
        if "preview_truncated" in value and type(value["preview_truncated"]) is not bool:
            raise ActivityCaptureError("vscode_lm_activity_preview_invalid")
        return {**value, "type": "aiworkhub_tool_activity"}

    def drain(self, *, final: bool = False) -> list[dict[str, Any]]:
        try:
            return self._drain(final=final)
        except OSError as exc:
            raise ActivityCaptureError("vscode_lm_activity_io_unavailable") from exc

    def _drain(self, *, final: bool) -> list[dict[str, Any]]:
        # Request ancestors may not redirect the owned home through a link/junction.
        for ancestor in (self.home, *self.home.parents):
            if ancestor.is_symlink() or ancestor.resolve() != ancestor:
                raise ActivityCaptureError("vscode_lm_activity_path_escape")
        self._private(self.home.lstat(), directory=True)
        try:
            initial = self.path.lstat()
        except FileNotFoundError:
            if self.identity is not None:
                raise ActivityCaptureError("vscode_lm_activity_identity_changed")
            return []
        self._private(initial)
        if initial.st_size > MAX_JOURNAL_BYTES or initial.st_size < self.offset:
            raise ActivityCaptureError("vscode_lm_activity_journal_limit_or_truncated")
        flags = os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_BINARY", 0))
        fd = os.open(self.path, flags)
        try:
            opened = os.fstat(fd)
            self._private(opened)
            identity = (opened.st_dev, opened.st_ino)
            if identity != (initial.st_dev, initial.st_ino) or (
                self.identity is not None and identity != self.identity
            ):
                raise ActivityCaptureError("vscode_lm_activity_identity_changed")
            os.lseek(fd, self.offset, os.SEEK_SET)
            raw = bytearray()
            # IO reads release the GIL; this one request cursor is ordered by contract.
            while len(raw) <= MAX_JOURNAL_BYTES:
                chunk = os.read(fd, min(65536, MAX_JOURNAL_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            after = os.fstat(fd)
            named = self.path.lstat()
            self._private(after)
            self._private(named)
            if (named.st_dev, named.st_ino) != identity or after.st_size < initial.st_size:
                raise ActivityCaptureError("vscode_lm_activity_identity_changed")
            if after.st_size > MAX_JOURNAL_BYTES or self.offset + len(raw) > MAX_JOURNAL_BYTES:
                raise ActivityCaptureError("vscode_lm_activity_journal_limit")
        finally:
            os.close(fd)
        boundary = raw.rfind(b"\n") + 1
        if final and boundary != len(raw):
            raise ActivityCaptureError("vscode_lm_activity_incomplete")
        lines = bytes(raw[:boundary]).splitlines()
        # Validate the entire batch before exposing any foreign/replayed payload.
        events = [self._row(line, self.sequence + index + 1) for index, line in enumerate(lines)]
        self.identity = identity
        self.offset += boundary
        self.sequence += len(events)
        for event in events:
            if event["kind"] == "status":
                self.availability = event["capture_status"]
                self.capture_end = event.get("capture_end") is True
                self.dropped_events = event.get("dropped_events")
        return events
