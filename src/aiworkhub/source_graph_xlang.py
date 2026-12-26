"""Configured cross-language link rules for the Source Graph (NF-2026-02507).

A repository may list ``cross_language_rules`` in
``.aiworkhub/config/source_graph.json``. This first slice knows two kinds:

* ``call_literal`` -- a call to one of the configured function/method names,
  in a file of a configured language matching a configured glob. When the
  call's first argument is a plain string literal it is substituted into a
  path template (``templates/{0}.json``) and the edge targets that indexed
  file's entity.
* ``sql_in_json`` -- string elements of JSON arrays in matching files.
  ``SELECT``/``JOIN`` operands become ``sql_read`` edges and
  ``INSERT``/``REPLACE``/``UPDATE``/``DELETE`` targets become ``sql_write``
  edges to the SQL ``table``/``view`` entity of that name (backticks and any
  schema prefix stripped, case-insensitive exact match).

Every edge is kind ``calls`` with its own extractor id and is inserted only
when its target resolves to exactly one entity: no unbound edge is written.
No regex is accepted from config; function names are validated identifiers
and are ``re.escape``d. This module never imports ``source_graph``: the caller
passes the connection, the deny-read predicate and the scan-job runner.

Deferred to a follow-up NeedFix (recorded, not built in this slice):
string-pair RPC links, SQL inside PHP string literals, and 2-hop
table -> method impact.
"""

from __future__ import annotations

import bisect
import concurrent.futures
import functools
import hashlib
import json
import multiprocessing
import os
import re
import sqlite3
from collections.abc import Iterator
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, NamedTuple

from . import parallelism
from . import source_graph_ast as sgast
from . import source_graph_sql as sgsql
from .tool_guard_hook import glob_ignored

CALL_LITERAL_EXTRACTOR = "aiworkhub.source_graph.xlang.call_literal.v1"
SQL_READ_EXTRACTOR = "aiworkhub.source_graph.xlang.sql_read.v1"
SQL_WRITE_EXTRACTOR = "aiworkhub.source_graph.xlang.sql_write.v1"

LINK_CALL_LITERAL = "call_literal"
LINK_SQL_READ = "sql_read"
LINK_SQL_WRITE = "sql_write"

LINK_KIND_BY_EXTRACTOR: dict[str, str] = {
    CALL_LITERAL_EXTRACTOR: LINK_CALL_LITERAL,
    SQL_READ_EXTRACTOR: LINK_SQL_READ,
    SQL_WRITE_EXTRACTOR: LINK_SQL_WRITE,
}
EXTRACTOR_BY_LINK_KIND: dict[str, str] = {
    link: extractor for extractor, link in LINK_KIND_BY_EXTRACTOR.items()
}
EXTRACTOR_IDS: tuple[str, ...] = tuple(LINK_KIND_BY_EXTRACTOR)

RULE_CALL_LITERAL = "call_literal"
RULE_SQL_IN_JSON = "sql_in_json"
_RULE_KEYS: dict[str, frozenset[str]] = {
    RULE_CALL_LITERAL: frozenset({"kind", "languages", "files", "functions", "target"}),
    RULE_SQL_IN_JSON: frozenset({"kind", "files"}),
}
SQL_IN_JSON_LANGUAGE = "json"

MAX_RULES = 64
MAX_RULE_LIST_ITEMS = 64
MAX_SCAN_BYTES = sgsql.MAX_SQL_BYTES
MAX_FINDINGS_PER_FILE = 4096
PLACEHOLDER = "{0}"
STATE_META_KEY = "xlang_rules_state"
STATE_SCHEMA_ID = "aiworkhub.source_graph.xlang_state.v1"
# Bound on the call_literal target paths the state remembers as unbound; past
# it the state marks an overflow and incremental passes widen instead.
MAX_UNRESOLVED_TARGETS = 4096
# Minimum rule-matched file count before the caller's runner may start a
# spawn-context process pool (``parallelism.compute_worker_count``'s
# ``min_candidates``); smaller batches are scanned inline. This is a fixed
# threshold, not a measured break-even point.
POOL_MIN_FILES = 256

EVIDENCE_LABEL = sgast.INFERRED
CONFIDENCE = 0.9

_FUNCTION_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_LITERAL_VALUE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-/]{0,254}")
_DRIVE_PREFIX = re.compile(r"^[A-Za-z]:")
_JSON_TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"|[\[\]{}]')
_NEWLINE = re.compile("\n")
_JSON_CLOSERS = {"]": "[", "}": "{"}

Finding = tuple[str, int, int, int, str]
ScanJob = tuple[str, str, tuple[tuple[int, str, tuple[str, ...]], ...]]
ScanResult = tuple[str, str, tuple[Finding, ...]]
JobRunner = Callable[[list[ScanJob]], tuple[list[ScanResult], dict[str, Any]]]


class RuleConfigError(ValueError):
    """A malformed ``cross_language_rules`` entry; the message names the cause."""


def unsafe_relative_path(original: str, normalized: str) -> bool:
    """True unless ``normalized`` is a plain repository-relative path or glob.

    Absolute, drive-qualified, backslash, empty-segment, ``.`` and ``..``
    forms are refused. ``original`` is the raw config text, checked for the
    backslash that list normalisation already rewrote.
    """

    return (
        "\\" in original
        or normalized.startswith("/")
        or any(part in ("", ".", "..") for part in normalized.split("/"))
        or _DRIVE_PREFIX.match(normalized) is not None
    )


@dataclass(frozen=True)
class CrossLanguageRule:
    """One validated rule; immutable and hashable."""

    kind: str
    files: tuple[str, ...]
    languages: tuple[str, ...] = ()
    functions: tuple[str, ...] = ()
    target: str = ""

    def to_payload(self) -> dict[str, Any]:
        """Canonical config form (what ``update_language_policy`` writes back)."""

        payload: dict[str, Any] = {"kind": self.kind, "files": list(self.files)}
        if self.kind == RULE_CALL_LITERAL:
            payload["languages"] = list(self.languages)
            payload["functions"] = list(self.functions)
            payload["target"] = self.target
        return payload

    def matches(self, rel: str, language: str) -> bool:
        if self.kind == RULE_CALL_LITERAL:
            if language not in self.languages:
                return False
        elif language != SQL_IN_JSON_LANGUAGE:
            return False
        return glob_ignored(rel, self.files)

    def target_path(self, literal: str) -> str | None:
        """The path ``literal`` names, or None when it is not a plain path part."""

        if self.kind != RULE_CALL_LITERAL or not _LITERAL_VALUE.fullmatch(literal):
            return None
        if any(part in ("", ".", "..") for part in literal.split("/")):
            return None
        return self.target.replace(PLACEHOLDER, literal, 1)

    def target_shape_matches(self, rel: str) -> bool:
        if self.kind != RULE_CALL_LITERAL:
            return False
        prefix, suffix = self.target.split(PLACEHOLDER, 1)
        return (
            len(rel) > len(prefix) + len(suffix)
            and rel.startswith(prefix)
            and rel.endswith(suffix)
        )


def _bounded_list(
    value: Any, field: str, string_list: Callable[[Any, str], list[str]],
) -> list[str]:
    items = string_list(value, field)
    if not items:
        raise RuleConfigError(f"{field}_must_not_be_empty")
    if len(items) > MAX_RULE_LIST_ITEMS:
        raise RuleConfigError(f"{field}_too_many:{len(items)}>{MAX_RULE_LIST_ITEMS}")
    return items


def parse_rules(
    raw: Any,
    *,
    string_list: Callable[[Any, str], list[str]],
    known_languages: frozenset[str],
) -> tuple[CrossLanguageRule, ...]:
    """Validate ``cross_language_rules`` fail-closed; absent means no rules.

    ``string_list`` is the policy loader's own list validator (non-string or
    blank items are refused there). Unknown kinds or keys, absolute or ``..``
    paths, unknown languages, non-identifier function names, a target without
    exactly one ``{0}`` and more than ``MAX_RULES`` rules raise
    ``RuleConfigError``.
    """

    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RuleConfigError("cross_language_rules_must_be_list")
    if len(raw) > MAX_RULES:
        raise RuleConfigError(f"cross_language_rules_too_many:{len(raw)}>{MAX_RULES}")
    rules: list[CrossLanguageRule] = []
    for index, item in enumerate(raw):
        where = f"cross_language_rules[{index}]"
        if not isinstance(item, dict):
            raise RuleConfigError(f"{where}_must_be_object")
        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in _RULE_KEYS:
            raise RuleConfigError(f"{where}_unknown_kind")
        allowed = _RULE_KEYS[kind]
        unknown = sorted(str(key) for key in item if key not in allowed)
        if unknown:
            raise RuleConfigError(f"{where}_unknown_keys:{','.join(unknown)}")
        missing = sorted(allowed - set(item))
        if missing:
            raise RuleConfigError(f"{where}_missing_keys:{','.join(missing)}")
        files = _bounded_list(item["files"], f"{where}.files", string_list)
        for original, glob in zip(item["files"], files):
            if unsafe_relative_path(original, glob):
                raise RuleConfigError(f"{where}.files_must_be_relative")
        if kind == RULE_SQL_IN_JSON:
            rules.append(CrossLanguageRule(kind, tuple(dict.fromkeys(files))))
            continue
        languages = _bounded_list(item["languages"], f"{where}.languages", string_list)
        unknown_languages = sorted(set(languages) - known_languages)
        if unknown_languages:
            raise RuleConfigError(
                f"{where}.languages_unknown:{','.join(unknown_languages)}"
            )
        functions = _bounded_list(item["functions"], f"{where}.functions", string_list)
        if not all(_FUNCTION_NAME.fullmatch(name) for name in functions):
            raise RuleConfigError(f"{where}.functions_must_be_identifiers")
        target = item["target"]
        if not isinstance(target, str) or target.count(PLACEHOLDER) != 1:
            raise RuleConfigError(f"{where}.target_must_contain_one_placeholder")
        normalized = target.strip()
        bare = normalized.replace(PLACEHOLDER, "x", 1)
        if unsafe_relative_path(target, normalized) or "{" in bare or "}" in bare:
            raise RuleConfigError(f"{where}.target_must_be_relative")
        rules.append(CrossLanguageRule(
            kind,
            tuple(dict.fromkeys(files)),
            tuple(sorted(set(languages))),
            tuple(dict.fromkeys(functions)),
            normalized,
        ))
    return tuple(rules)


def rules_digest(rules: Iterable[CrossLanguageRule]) -> str:
    """Digest of the rule config plus the extractor ids its edges carry."""

    canonical = json.dumps(
        {
            "schema_id": STATE_SCHEMA_ID,
            "extractors": list(EXTRACTOR_IDS),
            "rules": [rule.to_payload() for rule in rules],
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def extractor_sql_list() -> str:
    """``('id', ...)`` for an ``IN`` clause; the ids are module constants."""

    return "(" + ",".join(f"'{extractor}'" for extractor in EXTRACTOR_IDS) + ")"


def count_rule_edges(conn: sqlite3.Connection) -> int:
    """Rule edges in the graph; the scorecard reports them apart from cross-language ones.

    They are intended links, not an extractor binding across a language
    boundary by mistake, so they never count as ``cross_language`` edges.
    """

    return int(conn.execute(
        f"SELECT COUNT(*) FROM edges WHERE extractor IN {extractor_sql_list()}"
    ).fetchone()[0])


def rules_payload(rules: Iterable[CrossLanguageRule]) -> list[dict[str, Any]]:
    """Config payloads of ``rules``, so a policy rewrite never drops them."""

    return [rule.to_payload() for rule in rules]


def link_kind_sql(column: str) -> str:
    """SQL ``CASE`` deriving ``link_kind`` from an edge's extractor column.

    Any other extractor yields NULL, so callers can omit the key for every
    edge that is not a rule edge.
    """

    arms = " ".join(
        f"WHEN '{extractor}' THEN '{link}'"
        for extractor, link in LINK_KIND_BY_EXTRACTOR.items()
    )
    return f"CASE {column} {arms} END"


# --------------------------------------------------------------------------
# Per-file scan: pure, top-level and picklable so a process pool can run it.
# --------------------------------------------------------------------------


@functools.lru_cache(maxsize=MAX_RULES)
def _call_pattern(functions: tuple[str, ...]) -> re.Pattern[str]:
    names = "|".join(
        re.escape(name) for name in sorted(functions, key=lambda name: (-len(name), name))
    )
    return re.compile(
        r"(?<![A-Za-z0-9_$])(?:" + names + r")\s*\(\s*"
        r"(?:'(?P<sq>[^'\\\r\n]*)'|\"(?P<dq>[^\"\\$\r\n]*)\")"
    )


def _call_literal_offsets(text: str, functions: tuple[str, ...]) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for match in _call_pattern(functions).finditer(text):
        value = match["sq"] if match["sq"] is not None else match["dq"]
        found.append((match.start(), value))
    return found


def _sql_in_json_offsets(text: str) -> list[tuple[int, str, str]]:
    """``(offset, link, table)`` for SQL in string elements of JSON arrays.

    Object keys and values are not array elements and are never read as SQL.
    Unbalanced brackets mean the text is not the JSON it claims to be, so it
    yields no evidence at all.
    """

    stack: list[str] = []
    found: list[tuple[int, str, str]] = []
    for token in _JSON_TOKEN.finditer(text):
        lexeme = token.group()
        head = lexeme[0]
        if head in "[{":
            stack.append(head)
            continue
        if head in _JSON_CLOSERS:
            if not stack or stack.pop() != _JSON_CLOSERS[head]:
                return []
            continue
        if not stack or stack[-1] != "[":
            continue
        try:
            value = json.loads(lexeme)
        except ValueError:
            continue
        if not isinstance(value, str):
            continue
        for direction, table in sgsql.extract_sql_table_refs(value):
            found.append((
                token.start(),
                LINK_SQL_WRITE if direction == "write" else LINK_SQL_READ,
                table,
            ))
    return [] if stack else found


def scan_file(job: ScanJob) -> ScanResult:
    """Read one rule-matched file and return its raw findings.

    Findings are ``(link_kind, rule_index, line, column, value)``; ``value``
    is the call literal or the table name. Nothing is resolved here: the
    parent owns every database read and write.

    Only ``unreadable`` (an I/O error) is worth a retry. ``unsafe_path`` is a
    path that goes through a link: its target could be a file the deny-read
    globs cover or one outside the repository, so it is never opened.
    """

    repo_root, rel, specs = job
    root = os.path.realpath(repo_root)
    path = Path(root, rel)
    if os.path.normcase(os.path.realpath(path)) != os.path.normcase(path):
        return rel, "unsafe_path", ()
    try:
        if path.stat().st_size > MAX_SCAN_BYTES:
            return rel, "too_large", ()
        text = path.read_bytes().decode("utf-8")
    except UnicodeError:
        return rel, "undecodable", ()
    except OSError:
        return rel, "unreadable", ()
    raw: list[tuple[int, str, int, str]] = []
    for rule_index, kind, functions in specs:
        if kind == RULE_CALL_LITERAL:
            raw.extend(
                (offset, LINK_CALL_LITERAL, rule_index, value)
                for offset, value in _call_literal_offsets(text, functions)
            )
        elif kind == RULE_SQL_IN_JSON:
            raw.extend(
                (offset, link, rule_index, table)
                for offset, link, table in _sql_in_json_offsets(text)
            )
    if not raw:
        return rel, "ok", ()
    status = "ok"
    if len(raw) > MAX_FINDINGS_PER_FILE:
        raw = raw[:MAX_FINDINGS_PER_FILE]
        status = "findings_truncated"
    newlines = [match.start() for match in _NEWLINE.finditer(text)]
    findings: list[Finding] = []
    for offset, link, rule_index, value in raw:
        line_index = bisect.bisect_left(newlines, offset)
        line_start = newlines[line_index - 1] + 1 if line_index else 0
        findings.append((link, rule_index, line_index + 1, offset - line_start, value))
    return rel, status, tuple(findings)


def run_sequential(jobs: list[ScanJob]) -> tuple[list[ScanResult], dict[str, Any]]:
    """Inline runner: every job in order on the calling thread."""

    return [scan_file(job) for job in jobs], {"backend": "sequential", "selected_workers": 1}


# --------------------------------------------------------------------------
# Resolution: sequential, on the caller's write connection.
# --------------------------------------------------------------------------


class _FileRow(NamedTuple):
    language: str
    source_hash: str
    build_revision: str


def _load_state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Stored rule state; ``{}`` when present but unreadable (forces full)."""

    row = conn.execute(
        "SELECT value FROM meta WHERE key=?", (STATE_META_KEY,),
    ).fetchone()
    if row is None:
        return None
    try:
        state = json.loads(str(row[0]))
    except ValueError:
        return {}
    if not isinstance(state, dict) or state.get("schema_id") != STATE_SCHEMA_ID:
        return {}
    return state


def _save_state(conn: sqlite3.Connection, state: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (STATE_META_KEY, json.dumps(state, sort_keys=True)),
    )


def _rule_specs(
    rules: tuple[CrossLanguageRule, ...], rel: str, language: str,
) -> tuple[tuple[int, str, tuple[str, ...]], ...]:
    return tuple(
        (index, rule.kind, rule.functions)
        for index, rule in enumerate(rules)
        if rule.matches(rel, language)
    )


def _matching_files(
    conn: sqlite3.Connection,
    rules: tuple[CrossLanguageRule, ...],
    indexes: Iterable[int],
    is_denied: Callable[[str], bool],
) -> dict[str, _FileRow]:
    selected = [rules[index] for index in sorted(set(indexes))]
    languages: set[str] = set()
    for rule in selected:
        if rule.kind == RULE_CALL_LITERAL:
            languages.update(rule.languages)
        else:
            languages.add(SQL_IN_JSON_LANGUAGE)
    if not languages:
        return {}
    placeholders = ",".join("?" for _ in languages)
    matched: dict[str, _FileRow] = {}
    for row in conn.execute(
        "SELECT file_path, language, source_hash, build_revision FROM files "
        f"WHERE language IN ({placeholders}) ORDER BY file_path",
        tuple(sorted(languages)),
    ):
        rel, language = str(row[0]), str(row[1])
        if any(rule.matches(rel, language) for rule in selected) and not is_denied(rel):
            matched[rel] = _FileRow(language, str(row[2] or ""), str(row[3] or ""))
    return matched


def _present_files(conn: sqlite3.Connection, paths: set[str]) -> dict[str, _FileRow]:
    present: dict[str, _FileRow] = {}
    ordered = sorted(paths)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            "SELECT file_path, language, source_hash, build_revision FROM files "
            f"WHERE file_path IN ({placeholders})",
            chunk,
        ):
            present[str(row[0])] = _FileRow(
                str(row[1]), str(row[2] or ""), str(row[3] or ""),
            )
    return present


def _is_sql_path(rel: str) -> bool:
    return PurePosixPath(rel).suffix.lower() in sgast.SQL_EXTENSIONS


def _table_digest(conn: sqlite3.Connection) -> str:
    """Digest of every table/view entity identity an ``sql_*`` edge can bind.

    A schema edit that leaves this unchanged (a comment, a column type) cannot
    change any table binding, so it rescans no template.
    """

    identities = sorted(
        (str(row[0]).lower(), str(row[1]), str(row[2]))
        for row in conn.execute(
            "SELECT name, qualname, file_path FROM entities WHERE kind IN ('table', 'view')"
        )
    )
    return hashlib.sha256(
        json.dumps(identities, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class _Incremental(NamedTuple):
    rescan: dict[str, _FileRow]
    widened: list[int]
    orphaned_targets: set[str]
    table_digest: str | None


def _incremental_rescan_set(
    conn: sqlite3.Connection,
    rules: tuple[CrossLanguageRule, ...],
    changed: set[str],
    is_denied: Callable[[str], bool],
    state: dict[str, Any],
) -> _Incremental:
    """Files whose rule edges this change can alter, and the rules widened.

    A changed rule-matched file is rescanned alone. Unbound references are
    never written as edges, so a change that may make one bind widens to a
    rule-wide rescan, and only then:

    * a changed SQL path widens every ``sql_in_json`` rule when the table/view
      entity digest differs from the stored one (or none is stored);
    * a changed, present template-shaped path widens its ``call_literal`` rule
      when a call already names it (the stored unresolved-target set) or that
      set overflowed its bound.

    A deleted template loses its incoming edges and joins the unresolved set.
    """

    present = _present_files(conn, changed)
    widened: set[int] = set()
    sql_rules = [
        index for index, rule in enumerate(rules) if rule.kind == RULE_SQL_IN_JSON
    ]
    table_digest = state.get("table_digest")
    table_digest = table_digest if isinstance(table_digest, str) else None
    if sql_rules and any(_is_sql_path(path) for path in changed):
        stored = table_digest
        table_digest = _table_digest(conn)
        if table_digest != stored:
            widened.update(sql_rules)
    unresolved = state.get("unresolved_targets")
    overflow = bool(state.get("unresolved_targets_overflow")) or not isinstance(
        unresolved, list,
    )
    named = set(unresolved) if isinstance(unresolved, list) else set()
    orphaned: set[str] = set()
    for index, rule in enumerate(rules):
        if rule.kind != RULE_CALL_LITERAL:
            continue
        for path in sorted(changed):
            if not rule.target_shape_matches(path):
                continue
            if path not in present:
                cursor = conn.execute(
                    "DELETE FROM edges WHERE extractor=? AND dst_qualname=?",
                    (CALL_LITERAL_EXTRACTOR, path),
                )
                if cursor.rowcount:
                    orphaned.add(path)
            elif overflow or path in named:
                widened.add(index)
    rescan = _matching_files(conn, rules, widened, is_denied) if widened else {}
    for path, row in present.items():
        if path not in rescan and not is_denied(path) and any(
            rule.matches(path, row.language) for rule in rules
        ):
            rescan[path] = row
    return _Incremental(rescan, sorted(widened), orphaned, table_digest)


def _table_index(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Lower-cased table/view name -> every entity qualname carrying it."""

    index: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT name, qualname FROM entities WHERE kind IN ('table', 'view')"
    ):
        index.setdefault(str(row[0]).lower(), []).append(str(row[1]))
    return index


def _unique_qualname(conn: sqlite3.Connection, qualname: str) -> list[str]:
    return [
        str(row[0]) for row in conn.execute(
            "SELECT file_path FROM entities WHERE qualname=? LIMIT 2", (qualname,),
        )
    ]


def _resolve_table(
    conn: sqlite3.Connection,
    name: str,
    tables: dict[str, list[str]],
    cache: dict[str, str | None],
) -> str | None:
    key = name.lower()
    if key not in cache:
        candidates = tables.get(key, [])
        cache[key] = (
            candidates[0]
            if len(candidates) == 1 and len(_unique_qualname(conn, candidates[0])) == 1
            else None
        )
    return cache[key]


def _resolve_target(
    conn: sqlite3.Connection, path: str, cache: dict[str, str | None],
) -> str | None:
    if path not in cache:
        owners = _unique_qualname(conn, path)
        cache[path] = path if owners == [path] else None
    return cache[path]


class _Inserted(NamedTuple):
    count: int
    statuses: dict[str, int]
    unresolved_targets: set[str]
    resolved_targets: set[str]


def _insert_edges(
    conn: sqlite3.Connection,
    rules: tuple[CrossLanguageRule, ...],
    rescan: dict[str, _FileRow],
    results: list[ScanResult],
) -> _Inserted:
    """Bind and write each finding; unbound or ambiguous ones write nothing.

    The call_literal target paths that did or did not bind are returned so the
    rule state knows which template a later change could newly bind.
    """

    tables: dict[str, list[str]] | None = None
    table_cache: dict[str, str | None] = {}
    target_cache: dict[str, str | None] = {}
    statuses: dict[str, int] = {}
    unresolved_targets: set[str] = set()
    resolved_targets: set[str] = set()
    inserted = 0
    for rel, status, findings in sorted(results):
        statuses[status] = statuses.get(status, 0) + 1
        if not findings or rel not in rescan:
            continue
        row = rescan[rel]
        owners: list[tuple[str, int, int]] | None = None
        seen: set[tuple[str, int, str]] = set()
        for link, rule_index, line, column, value in findings:
            dst_name: str | None
            if link == LINK_CALL_LITERAL:
                dst_name = rules[rule_index].target_path(value)
                dst = _resolve_target(conn, dst_name, target_cache) if dst_name else None
                if dst_name is not None:
                    (resolved_targets if dst else unresolved_targets).add(dst_name)
            else:
                if tables is None:
                    tables = _table_index(conn)
                dst_name = value
                dst = _resolve_table(conn, value, tables, table_cache)
            if dst is None or dst_name is None:
                continue
            extractor = EXTRACTOR_BY_LINK_KIND[link]
            identity = (extractor, line, dst)
            if identity in seen:
                continue
            seen.add(identity)
            if owners is None:
                owners = [
                    (str(owner[0]), int(owner[1]), int(owner[2]))
                    for owner in conn.execute(
                        "SELECT qualname, line_start, line_end FROM entities "
                        "WHERE file_path=? AND kind IN ('function', 'method')",
                        (rel,),
                    )
                ]
            covering = [owner for owner in owners if owner[1] <= line <= owner[2]]
            src = (
                min(covering, key=lambda owner: (owner[2] - owner[1], owner[0]))[0]
                if covering else rel
            )
            conn.execute(
                "INSERT INTO edges(file_path, kind, src_qualname, dst_name, "
                "dst_qualname, line, evidence_label, extractor, confidence, "
                "source_hash, build_revision, source_col, receiver_name) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rel, "calls", src, dst_name, dst, line, EVIDENCE_LABEL,
                    extractor, CONFIDENCE, row.source_hash, row.build_revision,
                    column, "",
                ),
            )
            inserted += 1
    return _Inserted(inserted, statuses, unresolved_targets, resolved_targets)


def _delete_file_edges(conn: sqlite3.Connection, paths: Iterable[str]) -> None:
    conn.executemany(
        f"DELETE FROM edges WHERE file_path=? AND extractor IN {extractor_sql_list()}",
        [(path,) for path in sorted(set(paths))],
    )


def rule_pass_needed(
    conn: sqlite3.Connection, rules: tuple[CrossLanguageRule, ...],
) -> bool:
    """Read-only: would ``resolve_rule_edges(changed_paths=set())`` write?

    True exactly when that call would not answer ``unconfigured`` or
    ``unchanged``: no rules but a stored state (cleared), or rules with no or
    unreadable state, another digest, or files the last pass could not read.
    """

    state = _load_state(conn)
    if not rules:
        return state is not None
    return (
        not state
        or state.get("digest") != rules_digest(rules)
        or bool(state.get("retry_files"))
    )


def resolve_rule_edges(
    conn: sqlite3.Connection,
    repo_root: Path,
    rules: tuple[CrossLanguageRule, ...],
    *,
    changed_paths: set[str] | None,
    run_jobs: JobRunner,
    is_denied: Callable[[str], bool],
) -> dict[str, Any]:
    """Recompute the rule edges this build can have changed.

    No rules and no stored state: return before any file is read or any edge
    written. No rules but stored state: drop every rule edge and the state.
    ``changed_paths`` None, missing or unreadable state, or a digest change:
    full recompute. Otherwise only changed rule-matched files are rescanned,
    widened per ``_incremental_rescan_set`` when a binding may have changed.
    A file the last pass could not read counts as changed until it is read.
    """

    state = _load_state(conn)
    if not rules:
        if state is None:
            return {"mode": "unconfigured", "edges_inserted": 0}
        conn.execute(f"DELETE FROM edges WHERE extractor IN {extractor_sql_list()}")
        conn.execute("DELETE FROM meta WHERE key=?", (STATE_META_KEY,))
        return {"mode": "cleared", "edges_inserted": 0}
    digest = rules_digest(rules)
    if changed_paths is not None and state:
        changed_paths = set(changed_paths) | set(state.get("retry_files") or ())
    widened: list[int] = []
    orphaned: set[str] = set()
    named: set[str] = set()
    overflow = False
    if changed_paths is None or not state or state.get("digest") != digest:
        mode = "full"
        conn.execute(f"DELETE FROM edges WHERE extractor IN {extractor_sql_list()}")
        rescan = _matching_files(conn, rules, range(len(rules)), is_denied)
        table_digest = (
            _table_digest(conn)
            if any(rule.kind == RULE_SQL_IN_JSON for rule in rules) else None
        )
    elif not changed_paths:
        return {"mode": "unchanged", "edges_inserted": 0}
    else:
        mode = "incremental"
        rescan, widened, orphaned, table_digest = _incremental_rescan_set(
            conn, rules, set(changed_paths), is_denied, state,
        )
        prior = state.get("unresolved_targets")
        named = {str(path) for path in prior} if isinstance(prior, list) else set()
        overflow = bool(state.get("unresolved_targets_overflow")) or not isinstance(
            prior, list,
        )
        _delete_file_edges(conn, set(changed_paths) | set(rescan))
    jobs: list[ScanJob] = [
        (str(repo_root), rel, _rule_specs(rules, rel, row.language))
        for rel, row in sorted(rescan.items())
    ]
    if jobs:
        results, telemetry = run_jobs(jobs)
    else:
        results, telemetry = [], {"backend": "none", "selected_workers": 0}
    inserted = _insert_edges(conn, rules, rescan, results)
    named = (named | inserted.unresolved_targets | orphaned) - inserted.resolved_targets
    if len(named) > MAX_UNRESOLVED_TARGETS:
        # Past the bound the set is no longer kept; every later change to a
        # template-shaped path widens until a full recompute rebuilds it.
        overflow = True
    summary = {
        "schema_id": STATE_SCHEMA_ID,
        "digest": digest,
        "rule_count": len(rules),
        "mode": mode,
        "widened_rules": widened,
        "files_scanned": len(jobs),
        "file_status": inserted.statuses,
        "edges_inserted": inserted.count,
        "scan": telemetry,
        "table_digest": table_digest,
        "unresolved_targets": [] if overflow else sorted(named),
        "unresolved_targets_overflow": overflow,
        "retry_files": sorted(rel for rel, status, _ in results if status == "unreadable"),
    }
    _save_state(conn, summary)
    return summary


def run_scan_jobs(
    jobs: list[ScanJob], *, bootstrap_busy: Callable[[], bool],
) -> tuple[list[ScanResult], dict[str, Any]]:
    """Run rule-file scans on a core-count-sized spawn pool, else inline.

    Width comes from ``parallelism.compute_worker_count`` with a quarter of
    the visible CPUs held back; below ``POOL_MIN_FILES`` files the pool's
    start-up would cost more than the scan, so it stays inline. Workers only
    read files and return findings; the parent stays the sole DB writer.
    ``bootstrap_busy`` is the Source Graph's spawn-bootstrap probe: inside a
    spawn child's bootstrap no nested pool starts. Every fallback is named in
    the returned telemetry, which the rule state records.
    """

    capacity = parallelism.get_cpu_capacity()
    workers, selection = parallelism.compute_worker_count(
        candidate_count=len(jobs),
        reserve=max(1, -(-capacity // 4)),
        min_candidates=POOL_MIN_FILES,
    )
    telemetry: dict[str, Any] = {"backend": "sequential", **selection.to_dict()}
    if workers > 1 and not bootstrap_busy():
        try:
            with parallelism.worker_pool_scope():
                with concurrent.futures.ProcessPoolExecutor(
                    max_workers=workers,
                    mp_context=multiprocessing.get_context("spawn"),
                ) as executor:
                    results = list(executor.map(
                        scan_file, jobs,
                        chunksize=max(1, len(jobs) // (workers * 4)),
                    ))
            return results, {**telemetry, "backend": "process_pool"}
        except (OSError, BrokenProcessPool) as exc:
            telemetry.update(
                backend="sequential_fallback", selected_workers=1,
                reason=f"fallback_{type(exc).__name__}",
            )
    elif workers > 1:
        telemetry.update(
            backend="sequential_fallback", selected_workers=1,
            reason="fallback_spawn_bootstrap_in_progress",
        )
    results, _inline = run_sequential(jobs)
    return results, telemetry


def resolve_configured_rule_edges(
    conn: sqlite3.Connection,
    repo_root: Path,
    rules: tuple[CrossLanguageRule, ...],
    *,
    changed_paths: set[str] | None,
    deny_read_globs: Callable[[Path], tuple[str, ...]],
    read_denied: Callable[[Path, str, tuple[str, ...]], bool],
    bootstrap_busy: Callable[[], bool],
) -> dict[str, Any]:
    """Apply the repository's ``cross_language_rules`` through ``resolve_rule_edges``.

    ``changed_paths`` None is a full recompute. With no rules configured and
    no stored rule state nothing is read and no edge is written; the deny-read
    globs are only loaded when rules exist, and rule files a ``deny_read``
    glob covers are never opened. The Source Graph passes its own policy
    readers and spawn-bootstrap probe, so this module never imports it.
    """

    deny_globs = deny_read_globs(repo_root) if rules else ()

    def denied(rel: str) -> bool:
        return bool(deny_globs) and read_denied(repo_root, rel, deny_globs)

    return resolve_rule_edges(
        conn, repo_root, rules,
        changed_paths=changed_paths,
        run_jobs=lambda jobs: run_scan_jobs(jobs, bootstrap_busy=bootstrap_busy),
        is_denied=denied,
    )


def calls_edge_rows(rows: Iterable[Any]) -> Iterator[dict[str, Any]]:
    """Source Graph ``_CALLS_EDGE_SELECT`` rows as dicts; ``link_kind`` only on rule edges.

    The shared SELECT carries ``link_kind_sql``'s column, NULL for every edge
    but a rule edge. Dropping the NULL key keeps every payload without a rule
    edge byte-for-byte what it was before the column existed. Rows stream, so
    a caller that stops at its cap never materialises the rest of the cursor.
    """

    for row in rows:
        edge = dict(row)
        if edge.get("link_kind") is None:
            edge.pop("link_kind", None)
        yield edge


# Kinds of a code definition; a SQL table or view is not one.
CALLS_CODE_DEFINITION_KINDS: frozenset[str] = frozenset({"function", "method", "class", "struct"})


def calls_edge_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """One call edge's identity, for de-duplicating merged edge lists."""

    return (
        row.get("caller_symbol"), row.get("caller_file"),
        row.get("callee_symbol"), row.get("dst_qualname"), row.get("line"),
        row.get("link_kind"),  # splits a rule edge's sql_read/sql_write of one line
    )


def calls_definition_files(conn: sqlite3.Connection, name: str) -> dict[str, str]:
    """Every code *definition* owning ``name``, as ``{qualname: file_path}``."""

    placeholders = ",".join("?" for _ in CALLS_CODE_DEFINITION_KINDS)
    return {
        str(qualname or ""): str(file_path or "")
        for qualname, file_path in conn.execute(
            "SELECT DISTINCT qualname, file_path FROM entities "
            f"WHERE name = ? AND kind IN ({placeholders}) ORDER BY qualname",
            (name, *sorted(CALLS_CODE_DEFINITION_KINDS)),
        )
    }


def call_edges_for_files(
    conn: sqlite3.Connection, files: list[str], *, limit: int, select: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Outgoing and incoming ``calls`` edges of ``files``, through ``select``.

    Same rows and order as ``source_graph_insights.call_edges``; ``select`` is
    the Source Graph's ``_CALLS_EDGE_SELECT``, which also carries ``link_kind``
    so an ``impact`` on a template or schema file names the rule that linked
    each cross-language caller; rows of every other edge are unchanged.
    """

    if not files:
        return [], []
    placeholders = ",".join("?" for _ in files)
    cap = max(1, limit)
    outgoing = list(calls_edge_rows(conn.execute(
        select
        + f"WHERE e.kind='calls' AND e.file_path IN ({placeholders}) "
        "ORDER BY e.confidence DESC, e.file_path, e.line LIMIT ?",
        (*files, cap),
    )))
    incoming = list(calls_edge_rows(conn.execute(
        select
        + f"WHERE e.kind='calls' AND t.file_path IN ({placeholders}) "
        "ORDER BY e.confidence DESC, t.file_path, e.line LIMIT ?",
        (*files, cap),
    )))
    return outgoing, incoming
