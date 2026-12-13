"""Bounded, dependency-free SQL DDL lexical extractor for the Source Graph.

No tree-sitter SQL grammar is importable in this project (the semantic parser
only supports JavaScript/TypeScript), so DDL structure is read by a small
scanner that is truthful about what it observes:

* mysqldump conditional-comment wrappers (``/*!50003 ... */``) are replaced by
  the same number of blanks, so the wrapped ``CREATE TRIGGER`` parses while
  every offset and line number stays exact. Ordinary comments are blanked the
  same way.
* Statements are split on the active delimiter outside quotes, backticks,
  dollar-quoted bodies and comments; ``DELIMITER`` directives are honoured.
* ``CREATE TABLE`` (+ its columns and inline ``KEY``/``INDEX``/``UNIQUE KEY``),
  ``ALTER TABLE ... ADD [COLUMN]``, ``CREATE INDEX``, ``CREATE TRIGGER`` and
  ``CREATE VIEW`` become entities carrying exact line spans. A trigger and a
  ``CREATE INDEX`` get a ``references`` edge to their ``ON`` table.

The module deliberately does not import ``source_graph_ast``: it returns plain
rows and the AST module owns the ``Entity``/``Edge`` vocabulary. Inputs larger
than ``MAX_SQL_BYTES`` are not scanned; the caller keeps exact file evidence.
"""

from __future__ import annotations

import bisect
import re
from typing import NamedTuple

EXTRACTOR_ID = "aiworkhub.source_graph_sql.ddl_lexical.v1"
MAX_SQL_BYTES = 8 * 1024 * 1024
_SIGNATURE_LIMIT = 500


class SqlEntity(NamedTuple):
    kind: str
    name: str
    qualname: str
    line_start: int
    line_end: int
    signature: str


class SqlEdge(NamedTuple):
    kind: str
    src_qualname: str
    dst_name: str
    dst_qualname: str | None
    line: int
    resolved: bool


class SqlExtraction(NamedTuple):
    entities: tuple[SqlEntity, ...]
    edges: tuple[SqlEdge, ...]


# ``#tmp`` / ``##tmp`` are T-SQL temp-table names, so ``#`` may lead a bare id.
_ID = r"(?:`[^`]*(?:``[^`]*)*`|\"[^\"]+\"|\[[^\]]+\]|\#{0,2}[\w$]+)"
_QNAME = _ID + r"(?:\s*\.\s*" + _ID + r")*"
_DEFINER = (
    r"(?:DEFINER\s*=\s*(?:CURRENT_USER(?:\s*\(\s*\))?"
    r"|(?:" + _ID + r"|'[^']*')(?:\s*@\s*(?:" + _ID + r"|'[^']*'))?)\s+)"
)
_FLAGS = re.IGNORECASE | re.DOTALL

_ID_RE = re.compile(_ID)
_WS = re.compile(r"\s*")
_CREATE_TABLE = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?"
    r"(?:(?:GLOBAL\s+|LOCAL\s+)?(?:TEMPORARY|TEMP)\s+|UNLOGGED\s+|EXTERNAL\s+)?"
    r"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>" + _QNAME + r")",
    _FLAGS,
)
_CREATE_INDEX = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:UNIQUE|FULLTEXT|SPATIAL|CLUSTERED|NONCLUSTERED)\s+)*"
    r"INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>" + _ID + r")\s+"
    r"(?:USING\s+\w+\s+)?ON\s+(?:ONLY\s+)?(?P<table>" + _QNAME + r")",
    _FLAGS,
)
_CREATE_TRIGGER = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?" + _DEFINER + r"?(?:CONSTRAINT\s+)?"
    r"TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>" + _QNAME + r")\s+"
    r"(?:BEFORE|AFTER|INSTEAD\s+OF)\b(?:(?!\bON\b).)*?\bON\s+(?:ONLY\s+)?(?P<table>" + _QNAME + r")",
    _FLAGS,
)
# T-SQL order: CREATE TRIGGER name ON table {AFTER | INSTEAD OF | FOR} ...
_CREATE_TRIGGER_TSQL = re.compile(
    r"CREATE\s+(?:OR\s+ALTER\s+)?TRIGGER\s+(?P<name>" + _QNAME + r")\s+"
    # A DDL trigger ON DATABASE / ALL SERVER has no table: no ``table`` group, no edge.
    r"ON\s+(?:DATABASE\b|ALL\s+SERVER\b|(?P<table>" + _QNAME + r"))\s+"
    r"(?:AFTER|INSTEAD\s+OF|FOR)\b",
    _FLAGS,
)
_CREATE_VIEW = re.compile(
    r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:ALGORITHM\s*=\s*\w+\s+)?" + _DEFINER + r"?"
    r"(?:SQL\s+SECURITY\s+(?:DEFINER|INVOKER)\s+)?"
    r"(?:(?:MATERIALIZED|TEMPORARY|TEMP|RECURSIVE)\s+)?"
    r"VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>" + _QNAME + r")",
    _FLAGS,
)
_ALTER_TABLE = re.compile(
    r"ALTER\s+(?:(?:ONLINE|IGNORE)\s+)*TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?"
    r"(?P<name>" + _QNAME + r")",
    _FLAGS,
)
_ADD = re.compile(r"ADD\s+(?P<col>COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?", _FLAGS)
# The ``(`` must open a column list, not a type length: ``key varchar(64)`` is a column.
_INLINE_INDEX = re.compile(
    r"(?:(?:UNIQUE|FULLTEXT|SPATIAL)\s+)?(?:KEY|INDEX)\b\s*(?:(?P<name>" + _ID + r")\s*)?"
    r"(?:(?:USING\s+\w+|(?:NON)?CLUSTERED)\s*)?(?=\(\s*[^\s\d')])",
    _FLAGS,
)
# No KEY / INDEX here: one that _INLINE_INDEX did not match is a column named key / index.
_NON_COLUMN = frozenset({
    "PRIMARY", "UNIQUE", "FULLTEXT", "SPATIAL", "FOREIGN",
    "CONSTRAINT", "CHECK", "EXCLUDE", "LIKE",
})
_NON_COLUMN_ALTER = _NON_COLUMN | frozenset({"PARTITION", "PERIOD", "SYSTEM"})

_STR_SQ = re.compile(r"'[^']*(?:''[^']*)*'", re.DOTALL)
# Backslash is an escape only inside PostgreSQL ``E'...'`` strings.
_STR_SQ_E = re.compile(r"'[^'\\]*(?:(?:\\.|'')[^'\\]*)*'", re.DOTALL)
_STR_DQ = re.compile(r'"[^"\\]*(?:(?:\\.|"")[^"\\]*)*"', re.DOTALL)
_STR_BT = re.compile(r"`[^`]*(?:``[^`]*)*`")
_QUOTE_RE = {"'": _STR_SQ, '"': _STR_DQ, "`": _STR_BT}


def _quote_match(code: str, index: int, limit: int | None = None) -> re.Match[str] | None:
    """Match the quoted run opening at ``index`` (``E'..'`` honours backslashes)."""

    char = code[index]
    pattern = _QUOTE_RE[char]
    if char == "'" and index > 0 and code[index - 1] in "eE" and (
        index < 2 or not (code[index - 2].isalnum() or code[index - 2] in "_$")
    ):
        pattern = _STR_SQ_E
    if limit is None:
        return pattern.match(code, index)
    return pattern.match(code, index, limit)


_TOP_TOKEN = re.compile(r"['\"`(),]")
_PAREN_TOKEN = re.compile(r"['\"`()]")
_NOT_NEWLINE = re.compile(r"[^\n]")

_SCANNER_TAIL = (
    r"|(?P<cond>/\*M?!\d*[ \t]*)"
    r"|(?P<bc>/\*)"
    r"|(?P<cend>\*/)"
    r"|(?P<lc>--|\#(?=[ \t\r\n]|$))"
    r"|(?P<sq>')|(?P<dq>\")|(?P<bt>`)"
    r"|(?P<dollar>(?<![\w$])\$(?:[A-Za-z_]\w*)?\$)"
)


def _scanner(delimiter: str) -> re.Pattern[str]:
    return re.compile(
        r"(?P<dir>^[ \t]*DELIMITER[ \t]+[^\w\s]\S*[ \t\r]*$)"
        r"|(?P<delim>" + re.escape(delimiter) + r")" + _SCANNER_TAIL,
        re.IGNORECASE | re.MULTILINE,
    )


def _blank(fragment: str) -> str:
    """Replace every non-newline character so offsets and lines are preserved."""

    return _NOT_NEWLINE.sub(" ", fragment)


def _lex(text: str) -> tuple[str, list[tuple[int, int]]]:
    """Return ``(code, statement_bounds)`` with ``len(code) == len(text)``.

    ``code`` has comments, conditional-comment wrappers and ``DELIMITER`` lines
    blanked; string, backtick and dollar-quoted text is kept verbatim.
    ``statement_bounds`` are offset pairs between active delimiters.
    """

    out: list[str] = []
    bounds: list[tuple[int, int]] = []
    size = len(text)
    pos = 0
    stmt_start = 0
    in_conditional = False
    pattern = _scanner(";")
    while pos < size:
        match = pattern.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        start, end = match.start(), match.end()
        if start > pos:
            out.append(text[pos:start])
        kind = match.lastgroup
        pos = end
        if kind == "dir":
            bounds.append((stmt_start, start))
            out.append(_blank(match.group()))
            stmt_start = end
            pattern = _scanner(match.group().split()[1])
        elif kind == "delim":
            bounds.append((stmt_start, start))
            out.append(" " * (end - start))
            stmt_start = end
        elif kind == "cond":
            out.append(" " * (end - start))
            in_conditional = True
        elif kind == "cend":
            if in_conditional:
                out.append("  ")
                in_conditional = False
            else:
                out.append(match.group())
        elif kind == "bc":
            close = text.find("*/", end)
            pos = size if close < 0 else close + 2
            out.append(_blank(text[start:pos]))
        elif kind == "lc":
            close = text.find("\n", end)
            pos = size if close < 0 else close
            out.append(_blank(text[start:pos]))
        elif kind == "dollar":
            tag = match.group()
            close = text.find(tag, end)
            pos = size if close < 0 else close + len(tag)
            out.append(text[start:pos])
        else:
            quoted = _quote_match(text, start)
            if quoted is None:
                out.append(match.group())
            else:
                pos = quoted.end()
                out.append(quoted.group())
    bounds.append((stmt_start, size))
    return "".join(out), bounds


def _skip_quote(code: str, index: int, limit: int) -> int:
    quoted = _quote_match(code, index, limit)
    return quoted.end() if quoted else index + 1


def _match_paren(code: str, open_index: int, limit: int) -> int:
    """Index of the ``)`` closing the ``(`` at ``open_index``; -1 if unbalanced."""

    depth = 0
    index = open_index
    while True:
        token = _PAREN_TOKEN.search(code, index, limit)
        if token is None:
            return -1
        char = token.group()
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return token.start()
        else:
            index = _skip_quote(code, token.start(), limit)
            continue
        index = token.end()


def _split_top(code: str, lo: int, hi: int) -> list[tuple[int, int]]:
    """Trimmed non-empty ``(start, end)`` segments split on top-level commas."""

    segments: list[tuple[int, int]] = []
    depth = 0
    start = lo
    index = lo
    while True:
        token = _TOP_TOKEN.search(code, index, hi)
        if token is None:
            break
        char = token.group()
        if char in _QUOTE_RE:
            index = _skip_quote(code, token.start(), hi)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            segments.append((start, token.start()))
            start = token.end()
        index = token.end()
    segments.append((start, hi))
    trimmed: list[tuple[int, int]] = []
    for seg_start, seg_end in segments:
        piece = code[seg_start:seg_end]
        lead = len(piece) - len(piece.lstrip())
        if piece.strip():
            trimmed.append((seg_start + lead, seg_start + len(piece.rstrip())))
    return trimmed


def _unquote(identifier: str) -> str:
    """Last dotted component of ``identifier`` with its quotes removed."""

    parts = _ID_RE.findall(identifier)
    last = parts[-1] if parts else identifier
    if len(last) >= 2 and last[0] in "`\"[":
        inner = last[1:-1]
        return inner.replace("``", "`") if last[0] == "`" else inner
    return last


class _Builder:
    def __init__(self, text: str, code: str, module_qualname: str) -> None:
        self.code = code
        self.module = module_qualname
        self.entities: list[SqlEntity] = []
        self._newlines: list[int] = []
        found = text.find("\n")
        while found >= 0:
            self._newlines.append(found)
            found = text.find("\n", found + 1)
        self._seen: dict[str, int] = {}
        self._tables: dict[str, str] = {}
        self._defines: list[tuple[str, str, str, int]] = []
        self._refs: list[tuple[str, str, int]] = []

    def _line(self, offset: int) -> int:
        return bisect.bisect_left(self._newlines, offset) + 1

    def _sig(self, start: int, end: int) -> str:
        return " ".join(self.code[start:end].split())[:_SIGNATURE_LIMIT]

    def _emit(
        self, kind: str, name: str, base: str, start: int, end: int, signature: str,
    ) -> str:
        count = self._seen.get(base, 0) + 1
        self._seen[base] = count
        qualname = base if count == 1 else f"{base}~{count}"
        self.entities.append(SqlEntity(
            kind, name, qualname, self._line(start),
            self._line(max(start, end - 1)), signature,
        ))
        return qualname

    def statement(self, start: int, end: int) -> None:
        code = self.code
        match = _CREATE_TABLE.match(code, start, end)
        if match is not None:
            self._create_table(match, start, end)
            return
        match = _CREATE_TRIGGER.match(code, start, end) or _CREATE_TRIGGER_TSQL.match(
            code, start, end,
        )
        if match is not None:
            name = _unquote(match["name"])
            qualname = self._emit(
                "trigger", name, name, start, end, self._sig(start, match.end()),
            )
            table = match["table"]
            if table:
                self._refs.append((qualname, _unquote(table), self._line(start)))
            return
        match = _CREATE_VIEW.match(code, start, end)
        if match is not None:
            name = _unquote(match["name"])
            self._emit("view", name, name, start, end, self._sig(start, match.end()))
            return
        match = _CREATE_INDEX.match(code, start, end)
        if match is not None:
            name = _unquote(match["name"])
            table = _unquote(match["table"])
            qualname = self._emit(
                "index", name, f"{table}.index.{name}", start, end,
                self._sig(start, match.end()),
            )
            self._refs.append((qualname, table, self._line(start)))
            return
        match = _ALTER_TABLE.match(code, start, end)
        if match is not None:
            self._alter_table(match, end)

    def _create_table(self, match: re.Match[str], start: int, end: int) -> None:
        table = _unquote(match["name"])
        qualname = self._emit(
            "table", table, table, start, end, self._sig(start, match.end()),
        )
        self._tables.setdefault(table, qualname)
        opening = _WS.match(self.code, match.end(), end).end()
        if opening < end and self.code[opening] == "(":
            closing = _match_paren(self.code, opening, end)
            if closing > 0:
                for seg_start, seg_end in _split_top(self.code, opening + 1, closing):
                    self._table_item(seg_start, seg_end, table, alter=False, column=False)

    def _alter_table(self, match: re.Match[str], end: int) -> None:
        table = _unquote(match["name"])
        for seg_start, seg_end in _split_top(self.code, match.end(), end):
            add = _ADD.match(self.code, seg_start, seg_end)
            if add is None:
                continue
            first = add.end()
            if first < seg_end and self.code[first] == "(":
                closing = _match_paren(self.code, first, seg_end)
                if closing > 0:
                    for a, b in _split_top(self.code, first + 1, closing):
                        self._table_item(a, b, table, alter=True, column=False)
                continue
            self._table_item(
                first, seg_end, table, alter=True, column=add["col"] is not None,
            )

    def _table_item(
        self, start: int, end: int, table: str, *, alter: bool, column: bool,
    ) -> None:
        code = self.code
        if not column:
            index = _INLINE_INDEX.match(code, start, end)
            if index is not None:
                if index["name"]:
                    name = _unquote(index["name"])
                    qualname = self._emit(
                        "index", name, f"{table}.index.{name}", start, end,
                        self._sig(start, end),
                    )
                    self._defines.append((table, name, qualname, self._line(start)))
                return
        first = _ID_RE.match(code, start, end)
        if first is None:
            return
        token = first.group()
        blocked = _NON_COLUMN_ALTER if alter else _NON_COLUMN
        if not column and token[0] not in "`\"[" and token.upper() in blocked:
            return
        name = _unquote(token)
        if not name:
            return
        qualname = self._emit(
            "column", name, f"{table}.{name}", start, end, self._sig(start, end),
        )
        self._defines.append((table, name, qualname, self._line(start)))

    def finish(self) -> SqlExtraction:
        edges: list[SqlEdge] = []
        for table, name, qualname, line in self._defines:
            edges.append(SqlEdge(
                "defines", self._tables.get(table, self.module), name, qualname,
                line, True,
            ))
        for source, table, line in self._refs:
            edges.append(SqlEdge(
                "references", source, table, self._tables.get(table), line,
                table in self._tables,
            ))
        return SqlExtraction(tuple(self.entities), tuple(edges))


def extract_sql_ddl(text: str, module_qualname: str) -> SqlExtraction:
    """Extract DDL entities and edges from ``text`` (callers bound its size)."""

    code, bounds = _lex(text)
    builder = _Builder(text, code, module_qualname)
    for lo, hi in bounds:
        piece = code[lo:hi]
        stripped = piece.lstrip()
        if stripped:
            start = lo + len(piece) - len(stripped)
            builder.statement(start, lo + len(piece.rstrip()))
    return builder.finish()


# NF-2026-02507: table references of one DML/query string (a JSON query array
# element). Only the statement heads below are read; no SQL is executed or
# fully parsed. ``REPLACE`` must be followed by whitespace and a name, so the
# ``REPLACE(col, 'a', 'b')`` string function never reads as a write.
MAX_DML_CHARS = 1024 * 1024
_DML_WRITE = re.compile(
    r"\b(?:(?:INSERT|REPLACE)\s+(?:(?:LOW_PRIORITY|DELAYED|HIGH_PRIORITY|IGNORE)\s+)*"
    r"(?:INTO\s+)?"
    r"|(?P<update>UPDATE)\s+(?:(?:LOW_PRIORITY|IGNORE|ONLY)\s+)*"
    r"|DELETE\s+(?:(?:LOW_PRIORITY|QUICK|IGNORE)\s+)*FROM\s+(?:ONLY\s+)?)"
    r"(?P<name>" + _QNAME + r")",
    _FLAGS,
)
_DML_READ = re.compile(r"\b(?:FROM|JOIN)\s+(?P<name>" + _QNAME + r")", _FLAGS)
# ``ON DUPLICATE KEY UPDATE``, ``FOR UPDATE`` and ``ON UPDATE CASCADE`` are
# clauses, not an ``UPDATE <table>`` statement head.
_NOT_UPDATE_HEAD = frozenset({"KEY", "FOR", "ON"})
_PREVIOUS_WORD = re.compile(r"(\w+)\s*$")


def extract_sql_table_refs(text: str) -> tuple[tuple[str, str], ...]:
    """``(("read" | "write", table), ...)`` named by one SQL string, in order.

    INSERT/REPLACE/UPDATE/DELETE targets are writes; FROM/JOIN operands are
    reads. Names lose backticks/quotes and any schema prefix (``_unquote``).
    Quoted values and comments are blanked first, so a literal never names a
    table. Inputs longer than ``MAX_DML_CHARS`` are not scanned.
    """

    if not text or len(text) > MAX_DML_CHARS:
        return ()
    code, _bounds = _lex(text)
    code = _STR_SQ.sub(lambda match: _blank(match.group()), code)
    refs: list[tuple[str, str]] = []
    write_spans: list[tuple[int, int]] = []
    for match in _DML_WRITE.finditer(code):
        if match["update"] is not None:
            # A bounded look-behind window keeps the scan linear in the input.
            previous = _PREVIOUS_WORD.search(
                code, max(0, match.start() - 64), match.start(),
            )
            if previous is not None and previous.group(1).upper() in _NOT_UPDATE_HEAD:
                continue
        write_spans.append((match.start(), match.end()))
        name = _unquote(match["name"])
        if name:
            refs.append(("write", name))
    for match in _DML_READ.finditer(code):
        if any(start <= match.start() < end for start, end in write_spans):
            continue
        name = _unquote(match["name"])
        if name:
            refs.append(("read", name))
    return tuple(dict.fromkeys(refs))
