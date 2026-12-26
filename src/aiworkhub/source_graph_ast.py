"""AST-first evidence extraction for the AIWorkHub canonical Source Graph.

Python files are parsed with :mod:`ast` so every entity and
edge carries exact ``file:line`` evidence, an extractor identity, and a
confidence label. Every extracted item is one of three explicit classes:

  * ``EXTRACTED`` -- directly observed in the AST (a ``def``/``class``
    statement, a literal ``import``, a call whose callee resolves to a
    name bound in the same module).
  * ``INFERRED`` -- derived with a documented, non-syntactic rule (an
    attribute call such as ``self.foo()`` or ``obj.method()`` where the
    receiver's type is not statically known).
  * ``AMBIGUOUS`` -- the callee name is never bound in this module (e.g.
    it may come from a ``from x import *`` or is simply undefined here).

PHP files use a conservative, dependency-free lexical structural extractor.
It masks strings/comments before observing namespaces, imports, class-like
declarations, functions/methods and inheritance. It deliberately emits no
call edges, because resolving dynamic PHP calls without a full parser would
overstate authority. Unsupported files remain explicit fail-closed records.

C/C++/CUDA/OpenCL/Metal files use a conservative lexical adapter derived from
the proven UltrafastSecp256k1 Source Graph design. It records includes,
namespaces, classes/structs/enums/macros, function bodies and observed call
syntax (including CUDA ``<<<...>>>`` launches). Cross-file call targets are
resolved later by the canonical index builder and stay explicitly inferred
when the target is ambiguous.

JavaScript/TypeScript, Rust, Go, Java, C# and Dart use the same donor-proven
adapter model with language-specific declaration/import rules and conservative
call syntax; Dart additionally masks raw, triple-quoted and interpolated
strings with its own lexer. SQL files (``source_graph_sql``) yield table, column,
index, trigger and view entities with exact line spans, after unwrapping
mysqldump conditional comments. Every other language registered by Source Graph receives one truthful
*file-level* authority record -- a ``kind="file"`` entity carrying the exact
language, path, byte size and content hash directly observed from disk
(``FILE_EVIDENCE``) -- without inventing any function/class/call/import
inside the file. No parser dependency is added; nothing about the file's
internal structure is claimed.
"""

from __future__ import annotations

import ast
import bisect
import hashlib
import io
import re
import sys
import tokenize
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import source_graph_languages as languages
from . import source_graph_sql as sql_ddl

EXTRACTOR_ID = "aiworkhub.source_graph_ast.python_stdlib_ast.v2"
FILE_EVIDENCE_EXTRACTOR_ID = "aiworkhub.source_graph_ast.file_evidence.v1"
PHP_LEXICAL_EXTRACTOR_ID = "aiworkhub.source_graph_ast.php_lexical.v1"
CPP_LEXICAL_EXTRACTOR_ID = "aiworkhub.source_graph_ast.cpp_lexical.v1"
SQL_LEXICAL_EXTRACTOR_ID = sql_ddl.EXTRACTOR_ID
POLYGLOT_LEXICAL_EXTRACTOR_ID = "aiworkhub.source_graph_ast.polyglot_lexical.v1"
# CMake has its own id so only CMake files re-extract when it changes (NF-2026-02527).
CMAKE_LEXICAL_EXTRACTOR_ID = "aiworkhub.source_graph_ast.cmake_lexical.v1"
# v2: JSX component usage (<Header />) is recorded as ``calls`` edges.
TREE_SITTER_JS_TS_EXTRACTOR_ID = (
    "aiworkhub.source_graph.tree_sitter.javascript_typescript.v2"
)

EXTRACTED = "EXTRACTED"
INFERRED = "INFERRED"
AMBIGUOUS = "AMBIGUOUS"
FILE_EVIDENCE = "FILE_EVIDENCE"

ENTITY_KINDS = (
    "module", "namespace", "class", "struct", "enum", "macro",
    "function", "method", "import", "file", "attribute", "decorator", "annotation",
    "table", "column", "index", "trigger", "view",
)
EDGE_KINDS = (
    "imports", "calls", "defines", "inherits", "writes", "references",
    "decorates", "annotates",
)

PYTHON_EXTENSIONS = tuple(languages.LANGUAGE_BY_ID["python"].extensions)
PHP_EXTENSIONS = (".php", ".phtml", ".php3", ".php4", ".php5", ".php7", ".php8")
CPP_EXTENSIONS = tuple(languages.LANGUAGE_BY_ID["cpp"].extensions)
SQL_EXTENSIONS = tuple(languages.LANGUAGE_BY_ID["sql"].extensions)
POLYGLOT_LEXICAL_LANGUAGES = frozenset({
    "javascript", "typescript", "rust", "go", "java", "csharp", "dart",
})


def _sql_within_scan_bound(file_path: Path) -> bool:
    """True when a ``.sql`` file is small enough for the DDL scanner.

    Larger files keep exact file evidence, so the expected extractor must match
    that choice or incremental indexing would re-extract them on every pass.
    An unreadable size is treated as in-bound; extraction then fails closed.
    """

    try:
        return file_path.stat().st_size <= sql_ddl.MAX_SQL_BYTES
    except OSError:
        return True


def expected_extractor_ids(file_path: Path) -> frozenset[str]:
    """Return the extractor generation expected for an unchanged file.

    Incremental indexing may skip reading a file only when its persisted
    extractor set still matches the currently available parser backend.  This
    keeps optional Tree-sitter installation/removal observable even though the
    repository file's size and mtime did not change.
    """

    suffix = file_path.suffix.casefold()
    language = languages.language_for_path(file_path)
    if language == "cmake":
        return frozenset({CMAKE_LEXICAL_EXTRACTOR_ID})
    if suffix in PHP_EXTENSIONS:
        return frozenset({PHP_LEXICAL_EXTRACTOR_ID})
    if suffix in CPP_EXTENSIONS:
        return frozenset({CPP_LEXICAL_EXTRACTOR_ID})
    if suffix in SQL_EXTENSIONS and _sql_within_scan_bound(file_path):
        return frozenset({SQL_LEXICAL_EXTRACTOR_ID})
    if language in {"javascript", "typescript"}:
        from . import source_graph_semantic

        capability = source_graph_semantic.parser_capability(
            language, file_path=file_path.as_posix(),
        )
        return frozenset({
            TREE_SITTER_JS_TS_EXTRACTOR_ID
            if capability.get("available")
            else POLYGLOT_LEXICAL_EXTRACTOR_ID
        })
    if language in POLYGLOT_LEXICAL_LANGUAGES:
        return frozenset({POLYGLOT_LEXICAL_EXTRACTOR_ID})
    if suffix in PYTHON_EXTENSIONS:
        return frozenset({EXTRACTOR_ID})
    if language is not None:
        return frozenset({FILE_EVIDENCE_EXTRACTOR_ID})
    return frozenset()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, slots=True)
class Entity:
    kind: str
    name: str
    qualname: str
    file_path: str
    line_start: int
    line_end: int
    signature: str
    evidence_label: str
    extractor: str
    confidence: float
    source_hash: str
    build_revision: str


@dataclass(frozen=True, slots=True)
class Edge:
    kind: str
    src_qualname: str
    dst_name: str
    dst_qualname: str | None
    file_path: str
    line: int
    evidence_label: str
    extractor: str
    confidence: float
    source_hash: str
    build_revision: str
    source_col: int = -1
    receiver_name: str = ""


@dataclass(frozen=True, slots=True)
class FileExtraction:
    file_path: str
    language: str
    status: str
    source_hash: str
    entities: tuple[Entity, ...] = field(default_factory=tuple)
    edges: tuple[Edge, ...] = field(default_factory=tuple)
    error: str = ""


def decode_source_text(raw: bytes) -> str:
    """Decode source bytes: strict UTF-8, else UTF-8 with replacement characters.

    Newlines are ASCII in every encoding this accepts, so line numbers and the
    declaration structure stay exact for a Windows-1251 or Latin-1 file. The
    real encoding is never guessed. Bytes that are not text (a NUL byte in
    content that is not valid UTF-8, e.g. UTF-16) re-raise the strict error.
    """

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if b"\0" in raw:
            raise
    return raw.decode("utf-8", errors="replace")


def _decode_python_source(raw: bytes) -> str:
    """Strict UTF-8, else the PEP 263 cookie; no cookie or a bad one fails closed."""

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as strict_error:
        try:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
            if encoding in {"utf-8", "utf-8-sig"} or b"\0" in raw:
                raise strict_error
            return raw.decode(encoding)
        except (SyntaxError, LookupError, UnicodeDecodeError):
            raise strict_error from None


def extract_file(repo_root: Path, file_path: Path, *, build_revision: str) -> FileExtraction:
    """Extract semantic or truthful file-level evidence for one known file."""

    rel = file_path.relative_to(repo_root).as_posix()
    try:
        raw = file_path.read_bytes()
    except OSError as exc:
        return FileExtraction(
            file_path=rel, language="unknown", status="unreadable_fail_closed",
            source_hash="", error=str(exc),
        )
    return extract_file_from_bytes(
        repo_root,
        file_path,
        raw,
        build_revision=build_revision,
    )


def extract_file_from_bytes(
    repo_root: Path,
    file_path: Path,
    raw: bytes,
    *,
    build_revision: str,
) -> FileExtraction:
    """Extract evidence from an authenticated byte snapshot."""

    rel = file_path.relative_to(repo_root).as_posix()
    source_hash = sha256_bytes(raw)

    suffix = file_path.suffix.lower()
    language = languages.language_for_path(file_path)

    # CMake is chosen by language (``CMakeLists.txt`` has a ``.txt`` suffix)
    # and never reaches the C++ lexical or Tree-sitter path.
    if language == "cmake":
        try:
            text = decode_source_text(raw)
        except UnicodeDecodeError as exc:
            return FileExtraction(
                file_path=rel, language="cmake", status="decode_error_fail_closed",
                source_hash=source_hash, error=str(exc),
            )
        return _extract_cmake_lexical(rel, text, source_hash, build_revision)

    if suffix in PHP_EXTENSIONS:
        try:
            text = decode_source_text(raw)
        except UnicodeDecodeError as exc:
            return FileExtraction(
                file_path=rel, language="php", status="decode_error_fail_closed",
                source_hash=source_hash, error=str(exc),
            )
        return _extract_php_lexical(rel, text, source_hash, build_revision)

    if suffix in CPP_EXTENSIONS:
        try:
            text = decode_source_text(raw)
        except UnicodeDecodeError as exc:
            return FileExtraction(
                file_path=rel, language="cpp", status="decode_error_fail_closed",
                source_hash=source_hash, error=str(exc),
            )
        return _extract_cpp_lexical(rel, text, source_hash, build_revision)

    if suffix in SQL_EXTENSIONS and len(raw) <= sql_ddl.MAX_SQL_BYTES:
        try:
            text = decode_source_text(raw)
        except UnicodeDecodeError as exc:
            return FileExtraction(
                file_path=rel, language="sql", status="decode_error_fail_closed",
                source_hash=source_hash, error=str(exc),
            )
        return _extract_sql_ddl(rel, text, source_hash, build_revision)

    if language in POLYGLOT_LEXICAL_LANGUAGES:
        if language in {"javascript", "typescript"}:
            from . import source_graph_semantic

            semantic = source_graph_semantic.extract_javascript_typescript(
                file_path=rel, raw=raw, language=language,
            )
            if semantic is not None:
                return FileExtraction(
                    file_path=rel,
                    language=language,
                    status="ok",
                    source_hash=source_hash,
                    entities=tuple(Entity(
                        kind=str(row["kind"]),
                        name=str(row["name"]),
                        qualname=str(row["qualname"]),
                        file_path=rel,
                        line_start=int(row["line_start"]),
                        line_end=int(row["line_end"]),
                        signature=str(row["signature"]),
                        evidence_label=EXTRACTED,
                        extractor=source_graph_semantic.EXTRACTOR_ID,
                        confidence=float(row["confidence"]),
                        source_hash=source_hash,
                        build_revision=build_revision,
                    ) for row in semantic.entities),
                    edges=tuple(Edge(
                        kind=str(row["kind"]),
                        src_qualname=str(row["src_qualname"]),
                        dst_name=str(row["dst_name"]),
                        dst_qualname=(
                            str(row["dst_qualname"])
                            if row.get("dst_qualname") is not None else None
                        ),
                        file_path=rel,
                        line=int(row["line"]),
                        evidence_label=str(row["evidence_label"]),
                        extractor=source_graph_semantic.EXTRACTOR_ID,
                        confidence=float(row["confidence"]),
                        source_hash=source_hash,
                        build_revision=build_revision,
                        source_col=int(row.get("source_col", -1)),
                    ) for row in semantic.edges),
                )
        try:
            text = decode_source_text(raw)
        except UnicodeDecodeError as exc:
            return FileExtraction(
                file_path=rel, language=language, status="decode_error_fail_closed",
                source_hash=source_hash, error=str(exc),
            )
        return _extract_polyglot_lexical(
            rel, text, source_hash, build_revision, language=language,
        )

    if suffix not in PYTHON_EXTENSIONS:
        if language is not None:
            return _extract_file_evidence(rel, raw, language, source_hash, build_revision)
        return FileExtraction(
            file_path=rel, language=suffix.lstrip(".") or "unknown",
            status="unsupported_fail_closed", source_hash=source_hash,
        )

    try:
        text = _decode_python_source(raw)
    except UnicodeDecodeError as exc:
        return FileExtraction(
            file_path=rel, language="python", status="decode_error_fail_closed",
            source_hash=source_hash, error=str(exc),
        )
    try:
        tree = ast.parse(text, filename=rel)
    except SyntaxError as exc:
        return FileExtraction(
            file_path=rel, language="python", status="parse_error_fail_closed",
            source_hash=source_hash, error=f"{exc.msg}:{exc.lineno}",
        )

    return _extract_python_ast(rel, tree, source_hash, build_revision)


def _mask_php_non_code(text: str) -> str:
    """Mask PHP strings/comments while preserving byte positions/newlines."""

    chars = list(text)
    i = 0
    state = "code"
    quote = ""
    while i < len(chars):
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < len(chars) else ""
        if state == "code":
            if ch in {"'", '"', "`"}:
                state, quote = "string", ch
                chars[i] = " "
            elif ch == "/" and nxt == "/":
                state = "line_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
            elif ch == "#":
                state = "line_comment"
                chars[i] = " "
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
        elif state == "string":
            if ch == "\\" and i + 1 < len(chars):
                if chars[i] != "\n":
                    chars[i] = " "
                if chars[i + 1] != "\n":
                    chars[i + 1] = " "
                i += 1
            elif ch == quote:
                chars[i] = " "
                state = "code"
            elif ch != "\n":
                chars[i] = " "
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
            else:
                chars[i] = " "
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                chars[i] = chars[i + 1] = " "
                i += 1
                state = "code"
            elif ch != "\n":
                chars[i] = " "
        i += 1
    return "".join(chars)


def _matching_delimiter(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    for index in range(start, len(text)):
        if text[index] == opening:
            depth += 1
        elif text[index] == closing:
            depth -= 1
            if depth == 0:
                return index
    return len(text) - 1


def _php_line(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _php_signature(text: str, start: int, end: int) -> str:
    return " ".join(text[start:end].strip().split())[:400]


def _extract_php_lexical(
    rel: str, text: str, source_hash: str, build_revision: str,
) -> FileExtraction:
    """Extract conservative PHP declarations without external dependencies."""

    masked = _mask_php_non_code(text)
    namespace_match = re.search(r"\bnamespace\s+([A-Za-z_][A-Za-z0-9_\\]*)\s*[;{]", masked)
    namespace = namespace_match.group(1) if namespace_match else ""
    module_qualname = rel
    entities: list[Entity] = [Entity(
        kind="module", name=rel, qualname=module_qualname, file_path=rel,
        line_start=1, line_end=max(1, text.count("\n") + 1),
        signature=f"namespace {namespace}" if namespace else "",
        evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    )]
    edges: list[Edge] = []
    # One per-file qualname counter shared by EVERY declaration kind this
    # extractor emits -- class-like declarations, imports and functions/methods
    # -- mirroring the C family's single ``counts`` dict threaded through
    # _cpp_qualname. Two same-named class/interface/trait declarations, or a
    # class and a free function that resolve to one namespaced name, would
    # otherwise emit an identical ``(file_path, qualname)`` pair and abort the
    # whole index on the UNIQUE constraint. The ``module`` entity deliberately
    # keeps the bare relative path: it is unique per file and can never collide
    # with any ``::``/``\\``-qualified declaration, matching the C family.
    seen_qualnames: dict[str, int] = {}

    class_pattern = re.compile(
        r"\b(class|interface|trait|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b([^;{]*)\{",
        re.IGNORECASE,
    )
    class_ranges: list[tuple[int, int, str, str]] = []
    pending_inherits: list[tuple[str, str, int]] = []
    local_classes: dict[str, str] = {}
    for match in class_pattern.finditer(masked):
        kind_label, name, tail = match.group(1).lower(), match.group(2), match.group(3)
        open_brace = match.end() - 1
        close_brace = _matching_delimiter(masked, open_brace, "{", "}")
        qualname = _dedupe_qualname(
            seen_qualnames, f"{namespace}\\{name}" if namespace else f"{rel}::{name}"
        )
        # First-wins for the bare-name -> qualname table: when a file declares
        # the same class-like name twice, a same-file ``extends``/``implements``
        # edge must resolve to the FIRST (primary) declaration, never the
        # ``~N``-suffixed duplicate. PHP itself would fatal on a genuine
        # redeclaration, so the first lexical occurrence is the only sensible
        # owner of the bare name; keeping it stable also avoids re-pointing
        # every inheritance edge whenever a duplicate is added or removed.
        local_classes.setdefault(name, qualname)
        class_ranges.append((match.start(), close_brace, name, qualname))
        signature = _php_signature(text, match.start(), open_brace)
        line = _php_line(text, match.start())
        entities.append(Entity(
            kind="class", name=name, qualname=qualname, file_path=rel,
            line_start=line, line_end=_php_line(text, close_brace),
            signature=f"{kind_label} {signature.split(None, 1)[-1]}",
            evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
            confidence=0.98, source_hash=source_hash, build_revision=build_revision,
        ))
        edges.append(Edge(
            kind="defines", src_qualname=module_qualname, dst_name=name,
            dst_qualname=qualname, file_path=rel, line=line,
            evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
            confidence=0.98, source_hash=source_hash, build_revision=build_revision,
        ))
        extends_match = re.search(r"\bextends\s+([A-Za-z_\\][A-Za-z0-9_\\]*)", tail, re.IGNORECASE)
        if extends_match:
            pending_inherits.append((qualname, extends_match.group(1), line))
        implements_match = re.search(r"\bimplements\s+([^\{]+)$", tail, re.IGNORECASE)
        if implements_match:
            for base in implements_match.group(1).split(","):
                base = base.strip()
                if re.fullmatch(r"[A-Za-z_\\][A-Za-z0-9_\\]*", base):
                    pending_inherits.append((qualname, base, line))

    def containing_class(position: int) -> tuple[int, int, str, str] | None:
        matches = [item for item in class_ranges if item[0] < position < item[1]]
        return min(matches, key=lambda item: item[1] - item[0]) if matches else None

    import_aliases: dict[str, str] = {}
    for match in re.finditer(r"\buse\s+([^;{}]+);", masked, re.IGNORECASE):
        if containing_class(match.start()) is not None:
            continue
        clause = match.group(1).strip()
        if clause.lower().startswith(("function ", "const ")):
            clause = clause.split(None, 1)[1]
        for item in clause.split(","):
            item = item.strip()
            alias_match = re.fullmatch(
                r"([A-Za-z_\\][A-Za-z0-9_\\]*)(?:\s+as\s+([A-Za-z_][A-Za-z0-9_]*))?",
                item,
                re.IGNORECASE,
            )
            if not alias_match:
                continue
            target, explicit_alias = alias_match.groups()
            alias = explicit_alias or target.rsplit("\\", 1)[-1]
            import_aliases[alias] = target
            line = _php_line(text, match.start())
            import_qualname = _dedupe_qualname(
                seen_qualnames, f"{rel}::import::{alias}::{line}"
            )
            entities.append(Entity(
                kind="import", name=alias, qualname=import_qualname,
                file_path=rel, line_start=line, line_end=line, signature=target,
                evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
                confidence=0.98, source_hash=source_hash, build_revision=build_revision,
            ))
            edges.append(Edge(
                kind="imports", src_qualname=module_qualname, dst_name=target,
                dst_qualname=None, file_path=rel, line=line,
                evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
                confidence=0.98, source_hash=source_hash, build_revision=build_revision,
            ))

    function_pattern = re.compile(
        r"\bfunction\s+&?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\(",
        re.IGNORECASE,
    )
    for match in function_pattern.finditer(masked):
        name = match.group(1)
        open_paren = match.end() - 1
        close_paren = _matching_delimiter(masked, open_paren, "(", ")")
        terminators = [(masked.find(token, close_paren + 1), token) for token in ("{", ";")]
        terminators = [(pos, token) for pos, token in terminators if pos >= 0]
        body_pos, token = min(terminators, default=(close_paren, ";"))
        body_end = _matching_delimiter(masked, body_pos, "{", "}") if token == "{" else body_pos
        owner = containing_class(match.start())
        base_qualname = (
            f"{owner[3]}::{name}" if owner
            else f"{namespace}\\{name}" if namespace
            else f"{rel}::{name}"
        )
        qualname = _dedupe_qualname(seen_qualnames, base_qualname)
        line = _php_line(text, match.start())
        kind = "method" if owner else "function"
        signature = f"function {name}{_php_signature(text, open_paren, close_paren + 1)}"
        entities.append(Entity(
            kind=kind, name=name, qualname=qualname, file_path=rel,
            line_start=line, line_end=_php_line(text, body_end), signature=signature,
            evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
            confidence=0.96, source_hash=source_hash, build_revision=build_revision,
        ))
        parent_qualname = owner[3] if owner else module_qualname
        edges.append(Edge(
            kind="defines", src_qualname=parent_qualname, dst_name=name,
            dst_qualname=qualname, file_path=rel, line=line,
            evidence_label=EXTRACTED, extractor=PHP_LEXICAL_EXTRACTOR_ID,
            confidence=0.96, source_hash=source_hash, build_revision=build_revision,
        ))

    for src, raw_base, line in pending_inherits:
        simple = raw_base.lstrip("\\").rsplit("\\", 1)[-1]
        resolved = local_classes.get(simple)
        target = import_aliases.get(simple, raw_base)
        edges.append(Edge(
            kind="inherits", src_qualname=src, dst_name=target,
            dst_qualname=resolved, file_path=rel, line=line,
            evidence_label=EXTRACTED if resolved else AMBIGUOUS,
            extractor=PHP_LEXICAL_EXTRACTOR_ID,
            confidence=0.98 if resolved else 0.7,
            source_hash=source_hash, build_revision=build_revision,
        ))

    return FileExtraction(
        file_path=rel, language="php", status="ok", source_hash=source_hash,
        entities=tuple(entities), edges=tuple(edges),
    )


_CPP_CONTROL_NAMES = frozenset({
    "if", "for", "while", "switch", "catch", "sizeof", "alignof",
    "decltype", "return", "new", "delete", "static_assert", "requires",
})


_JAVASCRIPT_REGEX_PREFIX_CHARS = frozenset("=(:,[!&|?{};+-*%^~<>")
_JAVASCRIPT_REGEX_PREFIX_WORDS = frozenset({
    "await", "case", "delete", "in", "instanceof", "new", "of", "return",
    "throw", "typeof", "void", "yield",
})


def _javascript_regex_literal_starts(chars: list[str], index: int) -> bool:
    """Conservatively distinguish a JS regex literal from division."""

    previous = index - 1
    while previous >= 0 and chars[previous].isspace():
        previous -= 1
    if previous < 0 or chars[previous] in _JAVASCRIPT_REGEX_PREFIX_CHARS:
        return True
    if chars[previous].isalnum() or chars[previous] in {"_", "$"}:
        end = previous + 1
        while previous >= 0 and (
            chars[previous].isalnum() or chars[previous] in {"_", "$"}
        ):
            previous -= 1
        return "".join(chars[previous + 1:end]) in _JAVASCRIPT_REGEX_PREFIX_WORDS
    return False


def _mask_c_family_non_code(
    text: str, *, javascript_regex_literals: bool = False,
) -> str:
    """Mask C-family strings/comments while preserving offsets and lines."""

    chars = list(text)
    i = 0
    state = "code"
    quote = ""
    regex_character_class = False
    while i < len(chars):
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < len(chars) else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
            elif (
                javascript_regex_literals
                and ch == "/"
                and _javascript_regex_literal_starts(chars, i)
            ):
                state = "regex"
                regex_character_class = False
                chars[i] = " "
            elif ch in {"'", '"', "`"}:
                state, quote = "string", ch
                chars[i] = " "
        elif state == "string":
            if ch == "\\" and i + 1 < len(chars):
                if chars[i] != "\n":
                    chars[i] = " "
                if chars[i + 1] != "\n":
                    chars[i + 1] = " "
                i += 1
            elif ch == quote:
                chars[i] = " "
                state = "code"
            elif ch != "\n":
                chars[i] = " "
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
            else:
                chars[i] = " "
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                chars[i] = chars[i + 1] = " "
                i += 1
                state = "code"
            elif ch != "\n":
                chars[i] = " "
        elif state == "regex":
            if ch == "\n":
                state = "code"
                regex_character_class = False
            elif ch == "\\" and i + 1 < len(chars):
                chars[i] = " "
                if chars[i + 1] != "\n":
                    chars[i + 1] = " "
                i += 1
            elif ch == "[":
                regex_character_class = True
                chars[i] = " "
            elif ch == "]" and regex_character_class:
                regex_character_class = False
                chars[i] = " "
            elif ch == "/" and not regex_character_class:
                chars[i] = " "
                state = "code"
                while i + 1 < len(chars) and chars[i + 1].isalpha():
                    i += 1
                    chars[i] = " "
            else:
                chars[i] = " "
        i += 1
    return "".join(chars)


def _mask_comments_preserve_strings(text: str) -> str:
    """Mask line/block comments but preserve quoted import/include targets."""

    chars = list(text)
    i = 0
    state = "code"
    quote = ""
    while i < len(chars):
        ch = chars[i]
        nxt = chars[i + 1] if i + 1 < len(chars) else ""
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
            elif ch == "/" and nxt == "*":
                state = "block_comment"
                chars[i] = chars[i + 1] = " "
                i += 1
            elif ch in {"'", '"', "`"}:
                state, quote = "string", ch
        elif state == "string":
            if ch == "\\" and i + 1 < len(chars):
                i += 1
            elif ch == quote:
                state = "code"
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
            else:
                chars[i] = " "
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                chars[i] = chars[i + 1] = " "
                i += 1
                state = "code"
            elif ch != "\n":
                chars[i] = " "
        i += 1
    return "".join(chars)


_LINE_INDEX_CACHE: tuple[str, list[int]] | None = None


def _line_for_offset(text: str, position: int) -> int:
    global _LINE_INDEX_CACHE
    cached = _LINE_INDEX_CACHE
    if cached is None or cached[0] is not text:
        cached = (text, [m.start() for m in re.finditer("\n", text)])
        _LINE_INDEX_CACHE = cached
    return bisect.bisect_left(cached[1], max(0, position)) + 1


def _collapse_whitespace(masked: str) -> tuple[str, Callable[[int], int]]:
    """Cut each whitespace run to one character; also return the offset map back.

    Masked comments leave whitespace runs of up to megabytes, and the C++
    function pattern backtracks over them for hours. It never needs two
    whitespace characters in a row, so the shorter text has the same matches.
    """

    pieces: list[str] = []
    starts, dropped = [0], [0]
    last = 0
    for run in re.finditer(r"\s{2,}", masked):
        pieces.append(masked[last:run.start() + 1])
        starts.append(run.start() + 1 - dropped[-1])
        dropped.append(dropped[-1] + run.end() - run.start() - 1)
        last = run.end()
    pieces.append(masked[last:])
    return "".join(pieces), lambda at: at + dropped[bisect.bisect_right(starts, at) - 1]


def _cpp_signature(text: str, start: int, opening_brace: int) -> str:
    return " ".join(text[start:opening_brace].strip().split())[:500]


def _cpp_qualname(rel: str, name: str, counts: dict[str, int]) -> str:
    normalized = re.sub(r"\s+", "", name)
    base = f"{rel}::{normalized}"
    seen = counts.get(base, 0) + 1
    counts[base] = seen
    return base if seen == 1 else f"{base}~{seen}"


def _extract_cpp_lexical(
    rel: str, text: str, source_hash: str, build_revision: str,
) -> FileExtraction:
    """Conservatively extract C/C++/CUDA declarations and observed calls.

    This is deliberately lexical: declarations/call syntax are directly
    observed, while cross-file target identity remains inferred until the
    canonical builder can prove one unique matching entity.
    """

    masked = _mask_c_family_non_code(text)
    line_count = max(1, text.count("\n") + 1)
    entities: list[Entity] = [Entity(
        kind="module", name=rel, qualname=rel, file_path=rel,
        line_start=1, line_end=line_count, signature="",
        evidence_label=EXTRACTED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    )]
    edges: list[Edge] = []
    counts: dict[str, int] = {}

    import_text = _mask_comments_preserve_strings(text)
    for match in re.finditer(
        r"(?m)^[ \t]*#\s*include\s*[<\"]([^>\"]+)[>\"]", import_text,
    ):
        name = match.group(1).strip()
        line = _line_for_offset(masked, match.start())
        qualname = _cpp_qualname(rel, f"include::{name}@{line}", counts)
        entities.append(Entity(
            kind="import", name=name, qualname=qualname, file_path=rel,
            line_start=line, line_end=line, signature=f"#include {name}",
            evidence_label=EXTRACTED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
            confidence=1.0, source_hash=source_hash, build_revision=build_revision,
        ))
        edges.append(Edge(
            kind="imports", src_qualname=rel, dst_name=name, dst_qualname=None,
            file_path=rel, line=line, evidence_label=EXTRACTED,
            extractor=CPP_LEXICAL_EXTRACTOR_ID, confidence=1.0,
            source_hash=source_hash, build_revision=build_revision,
        ))

    for match in re.finditer(r"(?m)^[ \t]*#\s*define\s+([A-Za-z_]\w*)\b([^\n]*)", masked):
        name = match.group(1)
        line = _line_for_offset(masked, match.start())
        entities.append(Entity(
            kind="macro", name=name, qualname=_cpp_qualname(rel, name, counts),
            file_path=rel, line_start=line, line_end=line,
            signature=f"#define {name}{match.group(2)}"[:500],
            evidence_label=EXTRACTED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
            confidence=1.0, source_hash=source_hash, build_revision=build_revision,
        ))

    namespace_ranges: list[tuple[int, int, str]] = []
    for match in re.finditer(r"\bnamespace\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)\s*\{", masked):
        name = match.group(1)
        opening = masked.find("{", match.start(), match.end())
        ending = _matching_delimiter(masked, opening, "{", "}")
        line = _line_for_offset(masked, match.start())
        qualname = _cpp_qualname(rel, name, counts)
        namespace_ranges.append((opening, ending, qualname))
        entities.append(Entity(
            kind="namespace", name=name, qualname=qualname, file_path=rel,
            line_start=line, line_end=_line_for_offset(masked, ending),
            signature=f"namespace {name}", evidence_label=EXTRACTED,
            extractor=CPP_LEXICAL_EXTRACTOR_ID, confidence=1.0,
            source_hash=source_hash, build_revision=build_revision,
        ))

    type_ranges: list[tuple[int, int, str, str]] = []
    type_pattern = re.compile(
        r"\b(class|struct|union|enum(?:\s+class)?)\s+([A-Za-z_]\w*)\b([^;{]*)\{"
    )
    for match in type_pattern.finditer(masked):
        raw_kind, name, tail = match.group(1), match.group(2), match.group(3)
        kind = "enum" if raw_kind.startswith("enum") else ("struct" if raw_kind in {"struct", "union"} else "class")
        opening = masked.find("{", match.start(), match.end())
        ending = _matching_delimiter(masked, opening, "{", "}")
        line = _line_for_offset(masked, match.start())
        qualname = _cpp_qualname(rel, name, counts)
        type_ranges.append((opening, ending, name, qualname))
        entities.append(Entity(
            kind=kind, name=name, qualname=qualname, file_path=rel,
            line_start=line, line_end=_line_for_offset(masked, ending),
            signature=_cpp_signature(text, match.start(), opening),
            evidence_label=EXTRACTED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
            confidence=1.0, source_hash=source_hash, build_revision=build_revision,
        ))
        inheritance = tail.split(":", 1)[1] if ":" in tail and kind in {"class", "struct"} else ""
        for base in re.findall(r"(?:public|protected|private|virtual|\s)*\b([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)", inheritance):
            edges.append(Edge(
                kind="inherits", src_qualname=qualname, dst_name=base.split("::")[-1],
                dst_qualname=None, file_path=rel, line=line,
                evidence_label=INFERRED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
                confidence=0.8, source_hash=source_hash, build_revision=build_revision,
            ))

    function_pattern = re.compile(
        r"(?m)(?<![\w])(?:template\s*<[^;{}]*>\s*)?"
        r"(?:(?:[A-Za-z_][\w:<>,\s*&\[\]~]*?)\s+)?"
        r"(?P<name>(?:[A-Za-z_]\w*::)*~?[A-Za-z_]\w*|operator\s*[^\s(]+)\s*"
        r"\((?P<params>[^;{}]*)\)\s*"
        r"(?:const\b\s*)?(?:noexcept(?:\s*\([^)]*\))?\s*)?"
        r"(?:override\b\s*)?(?:final\b\s*)?(?:->\s*[^;{]+)?"
        r"(?:\s*:\s*[^;{}]+)?\s*\{"
    )
    call_patterns = (
        re.compile(r"\b([A-Za-z_]\w*(?:::[A-Za-z_]\w*)+)\s*\("),
        re.compile(r"(?:->|\.)\s*([A-Za-z_]\w*)\s*\("),
        re.compile(r"\b([A-Za-z_]\w*)\s*<<<[^;{}]*?>>>\s*\("),
        re.compile(r"\b([A-Za-z_]\w*)\s*\("),
    )
    collapsed, original_offset = _collapse_whitespace(masked)
    for match in function_pattern.finditer(collapsed):
        full_name = re.sub(r"\s+", "", match.group("name"))
        short_name = full_name.split("::")[-1]
        if short_name in _CPP_CONTROL_NAMES:
            continue
        start = original_offset(match.start())
        opening = original_offset(match.end() - 1)
        ending = _matching_delimiter(masked, opening, "{", "}")
        if ending <= opening:
            continue
        owner = next((row for row in type_ranges if row[0] < start < row[1]), None)
        kind = "method" if "::" in full_name or owner is not None else "function"
        semantic_name = full_name if "::" in full_name else (f"{owner[2]}::{short_name}" if owner else short_name)
        qualname = _cpp_qualname(rel, semantic_name, counts)
        start_line = _line_for_offset(masked, start)
        end_line = _line_for_offset(masked, ending)
        entities.append(Entity(
            kind=kind, name=short_name, qualname=qualname, file_path=rel,
            line_start=start_line, line_end=end_line,
            signature=_cpp_signature(text, start, opening),
            evidence_label=EXTRACTED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
            confidence=0.95, source_hash=source_hash, build_revision=build_revision,
        ))
        edges.append(Edge(
            kind="defines", src_qualname=owner[3] if owner else rel,
            dst_name=short_name, dst_qualname=qualname, file_path=rel,
            line=start_line, evidence_label=EXTRACTED,
            extractor=CPP_LEXICAL_EXTRACTOR_ID, confidence=1.0,
            source_hash=source_hash, build_revision=build_revision,
        ))
        body_text = masked[opening + 1:ending]
        observed: set[tuple[str, int]] = set()
        for pattern in call_patterns:
            for call in pattern.finditer(body_text):
                called = call.group(1).split("::")[-1]
                if called in _CPP_CONTROL_NAMES or called == short_name:
                    continue
                absolute = opening + 1 + call.start()
                call_line = _line_for_offset(masked, absolute)
                key = (called, call_line)
                if key in observed:
                    continue
                observed.add(key)
                edges.append(Edge(
                    kind="calls", src_qualname=qualname, dst_name=called,
                    dst_qualname=None, file_path=rel, line=call_line,
                    evidence_label=INFERRED, extractor=CPP_LEXICAL_EXTRACTOR_ID,
                    confidence=0.7, source_hash=source_hash,
                    build_revision=build_revision,
                ))

    return FileExtraction(
        file_path=rel, language="cpp", status="ok", source_hash=source_hash,
        entities=tuple(entities), edges=tuple(edges),
    )


_POLYGLOT_CONTROL_NAMES = frozenset({
    "if", "else", "for", "foreach", "while", "switch", "catch", "case",
    "return", "throw", "new", "delete", "typeof", "sizeof", "match", "loop",
    "select", "defer", "go", "function", "class", "interface", "struct",
})


def _split_rust_use_body(body: str) -> list[str]:
    """Split a Rust use-tree only at commas outside nested braces."""

    rows: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(body):
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth < 0:
                return []
        elif char == "," and depth == 0:
            rows.append(body[start:index].strip())
            start = index + 1
    if depth != 0:
        return []
    rows.append(body[start:].strip())
    return [row for row in rows if row]


def _expand_rust_use_clause(clause: str, prefix: str = "") -> list[str]:
    """Expand one balanced Rust use-tree into deterministic leaf targets."""

    clause = clause.strip()
    if not clause:
        return []
    opening = clause.find("{")
    if opening < 0:
        if clause == "self":
            return [prefix] if prefix else []
        return [f"{prefix}::{clause}" if prefix else clause]

    depth = 0
    closing = -1
    for index in range(opening, len(clause)):
        if clause[index] == "{":
            depth += 1
        elif clause[index] == "}":
            depth -= 1
            if depth == 0:
                closing = index
                break
    if closing < 0 or clause[closing + 1:].strip():
        return []
    branch = clause[:opening].rstrip(":").strip()
    branch_prefix = f"{prefix}::{branch}" if prefix and branch else branch or prefix
    items = _split_rust_use_body(clause[opening + 1:closing])
    if not items:
        return []
    leaves: list[str] = []
    for item in items:
        leaves.extend(_expand_rust_use_clause(item, branch_prefix))
    return leaves


def _rust_imports(text: str) -> list[tuple[str, int, str]]:
    """Extract balanced Rust use-trees, visibility prefixes and aliases."""

    rows: list[tuple[str, int, str]] = []
    pattern = re.compile(
        r"(?m)^[ \t]*(?:pub(?:\s*\([^)]*\))?\s+)?use\s+([^;]+);"
    )
    for match in pattern.finditer(text):
        signature = " ".join(match.group(0).split())[:500]
        for target in _expand_rust_use_clause(match.group(1)):
            rows.append((target, match.start(), signature))
    return rows


def _polyglot_imports(
    language: str, text: str, masked: str | None = None,
) -> list[tuple[str, int, str]]:
    """Return directly observed import target, offset and signature.

    ``masked`` is the Dart comment/string-masked text; it is computed here
    when the caller has not already done so.
    """

    if language == "rust":
        return _rust_imports(text)
    if language == "dart":
        return _dart_imports(text, _mask_dart_non_code(text) if masked is None else masked)

    patterns: dict[str, tuple[re.Pattern[str], ...]] = {
        "javascript": (
            re.compile(r"(?m)^[ \t]*import\s+.*?\s+from\s+['\"]([^'\"]+)['\"]"),
            re.compile(r"(?m)^[ \t]*(?:const|let|var)\s+\w+\s*=\s*require\(\s*['\"]([^'\"]+)['\"]\s*\)"),
        ),
        "typescript": (
            re.compile(r"(?m)^[ \t]*import\s+.*?\s+from\s+['\"]([^'\"]+)['\"]"),
            re.compile(r"(?m)^[ \t]*import\s+['\"]([^'\"]+)['\"]"),
        ),
        "go": (re.compile(r"(?m)^[ \t]*(?:import\s+)?(?:[A-Za-z_.]\w*\s+)?\"([\w./-]+)\""),),
        "java": (re.compile(r"(?m)^[ \t]*import\s+(?:static\s+)?([\w.]+)\s*;"),),
        "csharp": (re.compile(r"(?m)^[ \t]*using\s+(?:static\s+)?([\w.]+)\s*;"),),
    }
    rows: list[tuple[str, int, str]] = []
    for pattern in patterns.get(language, ()):
        for match in pattern.finditer(text):
            rows.append((match.group(1), match.start(), " ".join(match.group(0).split())[:500]))
    rows.sort(key=lambda row: row[1])
    return rows


def _polyglot_type_patterns(language: str) -> tuple[re.Pattern[str], ...]:
    if language == "dart":
        return _DART_TYPE_PATTERNS
    if language in {"javascript", "typescript"}:
        return (
            re.compile(r"\b(?P<kind>class|interface|enum)\s+(?P<name>[$A-Za-z_]\w*)\b(?P<tail>[^;{]*)\{"),
            re.compile(r"\b(?P<kind>type)\s+(?P<name>[$A-Za-z_]\w*)\b(?P<tail>[^;{=]*)=\s*\{"),
        )
    if language == "rust":
        return (
            re.compile(r"\b(?P<kind>struct|enum|trait)\s+(?P<name>[A-Za-z_]\w*)\b(?P<tail>[^;{]*)\{"),
            re.compile(
                r"\b(?P<kind>impl)(?:\s*<[^>{}]*>)?\s+"
                r"(?:(?P<trait>[A-Za-z_]\w*(?:::\w+)*)\s+for\s+)?"
                r"(?P<name>[A-Za-z_]\w*(?:::\w+)*)\b(?P<tail>[^;{]*)\{"
            ),
        )
    if language == "go":
        return (
            re.compile(r"\btype\s+(?P<name>[A-Za-z_]\w*)\s+(?P<kind>struct|interface)\s*\{"),
        )
    if language == "java":
        return (
            re.compile(
                r"\b(?P<kind>class|interface|enum|record)\s+"
                r"(?P<name>[A-Za-z_]\w*)\b(?P<tail>[^;{]*)\{"
            ),
        )
    return (
        re.compile(
            r"\b(?P<kind>class|interface|struct|enum|record)\s+"
            r"(?P<name>[A-Za-z_]\w*)\b(?P<tail>[^;{]*)\{"
        ),
    )


def _polyglot_function_patterns(language: str) -> tuple[re.Pattern[str], ...]:
    if language == "dart":
        return _DART_FUNCTION_PATTERNS
    if language in {"javascript", "typescript"}:
        return (
            re.compile(
                r"(?m)^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+"
                r"(?P<name>[$A-Za-z_]\w*)\s*(?:<[^>{}]*>)?\s*"
                r"\((?:[^;(){}]|\{[^;(){}]*\})*\)\s*"
                r"(?:\:\s*[^={]+)?\{"
            ),
            re.compile(
                r"(?m)^[ \t]*(?:module\.exports|exports\.[$A-Za-z_]\w*|[$A-Za-z_]\w*(?:\.[$A-Za-z_]\w*)*)"
                r"\s*=\s*(?:async\s+)?function\s+(?P<name>[$A-Za-z_]\w*)\s*"
                r"\((?:[^;(){}]|\{[^;(){}]*\})*\)\s*\{"
            ),
            re.compile(
                r"(?m)^[ \t]*(?:export\s+)?(?:const|let|var)\s+(?P<name>[$A-Za-z_]\w*)"
                r"(?:\s*:\s*[^=]+)?\s*=\s*(?:async\s+)?"
                r"(?:\((?:[^;(){}]|\{[^;(){}]*\})*\)|[$A-Za-z_]\w*)"
                r"\s*=>\s*\{"
            ),
            re.compile(
                r"(?m)^[ \t]*(?:(?:public|private|protected|static|async|abstract|override|readonly)\s+)*"
                r"(?P<name>[$A-Za-z_]\w*)\s*(?:<[^>{}]*>)?\s*"
                r"\((?:[^;(){}]|\{[^;(){}]*\})*\)\s*"
                r"(?:\:\s*[^={]+)?\{"
            ),
        )
    if language == "rust":
        return (
            re.compile(
                r"(?m)^[ \t]*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
                r"(?:extern\s+\"[^\"]+\"\s+)?fn\s+(?P<name>[A-Za-z_]\w*)"
                r"\s*(?:<[^>{}]*>)?\s*\([^;{}]*\)[^{;]*\{"
            ),
        )
    if language == "go":
        return (
            re.compile(
                r"(?m)^[ \t]*func\s+(?:\([^)]*\)\s*)?(?P<name>[A-Za-z_]\w*)"
                r"\s*\([^;{}]*\)[^{;]*\{"
            ),
        )
    modifiers = (
        r"(?:(?:public|private|protected|internal|static|final|abstract|synchronized|"
        r"native|default|virtual|override|sealed|async|partial|extern|unsafe|readonly)\s+)*"
    )
    return (
        re.compile(
            rf"(?m)^[ \t]*(?:\[[^\]]+\]\s*|@\w+(?:\([^)]*\))?\s*)*{modifiers}"
            r"(?:<[^>{}]*>\s*)?(?:[A-Za-z_]\w*(?:[<>,.?\[\]\s]*\w)?\s+)?"
            r"(?P<name>[A-Za-z_]\w*)\s*\([^;{}]*\)\s*"
            r"(?:throws\s+[\w,.\s]+)?\{"
        ),
    )


# Dart lexical surface. Every pattern runs on ``_mask_dart_non_code`` output,
# so string, raw-string, triple-quoted and interpolated text never matches.
_DART_IDENT = r"[A-Za-z_$][\w$]*"
_DART_DECLARATION_PREFIX = (
    r"(?m)^[ \t]*(?:@[\w$.]+(?:\([^()\n]*\))?[ \t]+)*"
    r"(?:(?:static|external|abstract|covariant|const|factory|late|final)\s+)*"
    r"(?:(?P<rtype>" + _DART_IDENT + r"(?:\." + _DART_IDENT + r")*(?:<[^;{}()=\n]*>)?\??"
    r"(?:[ \t]+Function[ \t]*(?:<[^;{}()\n]*>)?\([^;{}]*?\)\??)?)[ \t]+)?"
)
_DART_BODY_MODIFIER = r"\s*(?:async\*?|sync\*)?\s*"
# Parameter lists nest one level of ``(...)``, ``{named}`` and ``[optional]``.
_DART_PARAMETERS = (
    r"\((?:[^;(){}\[\]]|\([^;(){}]*\)|\{(?:[^;(){}]|\([^;(){}]*\))*\}"
    r"|\[(?:[^;(){}\[\]]|\([^;(){}]*\))*\])*\)"
)
_DART_TYPE_PATTERNS = (
    re.compile(
        r"(?m)^[ \t]*(?:(?:abstract|sealed|base|final|interface)\s+)*"
        r"(?P<kind>class|mixin(?:\s+class)?|enum)\s+(?P<name>" + _DART_IDENT + r")"
        r"(?P<tail>[^;{]*)\{"
    ),
    re.compile(
        r"(?m)^[ \t]*(?P<kind>extension)\s+(?:type\s+)?(?!on\b)"
        r"(?P<name>" + _DART_IDENT + r")(?P<tail>[^;{]*)\{"
    ),
    re.compile(
        r"(?m)^[ \t]*(?P<kind>typedef)\s+(?P<name>" + _DART_IDENT + r")"
        r"(?P<tail>[ \t]*(?:<[^;{=]*>)?\s*=[^;{]*);"
    ),
    re.compile(
        r"(?m)^[ \t]*(?P<kind>typedef)\s+[^;{=()]*?\b(?P<name>" + _DART_IDENT + r")"
        r"(?P<tail>[ \t]*(?:<[^;{=()]*>)?[ \t]*\([^;{]*\))[ \t]*;"
    ),
)
# Getters run first so a constructor-shaped call statement inside a getter
# body is already known to be nested when the general pattern meets it.
_DART_FUNCTION_PATTERNS = (
    re.compile(
        _DART_DECLARATION_PREFIX + r"get[ \t]+(?P<name>" + _DART_IDENT + r")"
        + _DART_BODY_MODIFIER + r"(?P<body>\{|=>)"
    ),
    re.compile(
        _DART_DECLARATION_PREFIX + r"(?:set[ \t]+)?"
        r"(?P<name>" + _DART_IDENT + r"(?:\." + _DART_IDENT + r")?)"
        r"[ \t]*(?:<[^;{}()=\n]*>)?[ \t]*" + _DART_PARAMETERS + _DART_BODY_MODIFIER
        + r"(?:[:=](?!>)[^;{}]*?)?(?P<body>\{|=>|;)"
    ),
)
_DART_DIRECTIVE_KEYWORD = re.compile(
    r"(?m)^[ \t]*(?P<kw>import|export|part(?:[ \t]+of)?)(?![\w$])"
)
_DART_DIRECTIVE_URI = re.compile(r"[ \t]+(?P<q>['\"])(?P<target>[^'\"\n]+)(?P=q)")
# Spans lines on purpose: show/hide combinators may wrap.
_DART_DIRECTIVE_TAIL = re.compile(r"[^;]*;")
_DART_NON_DECLARATION_WORDS = frozenset({
    "if", "for", "while", "switch", "catch", "return", "await", "throw", "yield",
    "else", "case", "default", "new", "assert", "super", "this", "in", "is", "as",
    "do", "try", "on", "rethrow",
})


def _mask_dart_non_code(text: str) -> str:
    """Mask Dart comments and strings while preserving offsets and lines.

    Beyond the C-family masker this understands raw ``r'...'`` strings (no
    escapes), triple-quoted strings, nested ``/* */`` comments and ``${...}``
    interpolation, whose code, braces and nested strings all stay masked.
    """

    chars = list(text)
    size = len(text)
    # A string frame is its delimiter (``r``-prefixed when raw); an
    # interpolation frame is ``${`` and each nested code brace is ``{``.
    stack: list[str] = []

    def blank(start: int, end: int) -> None:
        for index in range(start, min(end, size)):
            if chars[index] != "\n":
                chars[index] = " "

    i = 0
    while i < size:
        ch = text[i]
        top = stack[-1] if stack else ""
        if top and top[-1] in "'\"":
            raw = top[0] == "r"
            delimiter = top.lstrip("r")
            if text.startswith(delimiter, i):
                stack.pop()
                blank(i, i + len(delimiter))
                i += len(delimiter)
            elif not raw and ch == "\\":
                blank(i, i + 2)
                i += 2
            elif not raw and text.startswith("${", i):
                stack.append("${")
                blank(i, i + 2)
                i += 2
            else:
                if ch == "\n" and len(delimiter) == 1:
                    stack.pop()  # unterminated single-line string: recover here
                blank(i, i + 1)
                i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            end = size if end < 0 else end
            blank(i, end)
            i = end
            continue
        if text.startswith("/*", i):
            depth, end = 0, i
            while end < size:
                if text.startswith("/*", end):
                    depth, end = depth + 1, end + 2
                elif text.startswith("*/", end):
                    depth, end = depth - 1, end + 2
                    if depth == 0:
                        break
                else:
                    end += 1
            blank(i, end)
            i = end
            continue
        raw = (
            ch in "rR" and i + 1 < size and text[i + 1] in "'\""
            and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_$"))
        )
        quote_at = i + 1 if raw else i
        if text[quote_at] in "'\"":
            quote = text[quote_at]
            delimiter = quote * 3 if text.startswith(quote * 3, quote_at) else quote
            stack.append(("r" if raw else "") + delimiter)
            blank(i, quote_at + len(delimiter))
            i = quote_at + len(delimiter)
            continue
        if top:
            if ch == "{":
                stack.append("{")
            elif ch == "}":
                stack.pop()
            blank(i, i + 1)
        i += 1
    return "".join(chars)


def _dart_imports(text: str, masked: str) -> list[tuple[str, int, str]]:
    """Return import/export/part directives with the keyword offset.

    The keyword and the terminating ``;`` are located on ``masked`` (comments
    and strings blanked, offsets preserved), so commented-out or quoted
    directive text can neither match nor swallow a real directive; only the
    URI literal is sliced from the raw ``text`` at the same offsets.
    """

    directives: list[tuple[str, int, str]] = []
    for match in _DART_DIRECTIVE_KEYWORD.finditer(masked):
        uri = _DART_DIRECTIVE_URI.match(text, match.end())
        if uri is None:
            continue
        tail = _DART_DIRECTIVE_TAIL.match(masked, uri.end())
        if tail is None:
            continue
        start = match.start("kw")
        signature = " ".join((text[start:uri.end()] + masked[uri.end():tail.end()]).split())
        directives.append((uri.group("target"), start, signature[:500]))
    return directives


def _dart_bases(kind: str, tail: str) -> list[str]:
    """Return extends/with/implements (and mixin ``on``) names of one header."""

    accepted = {"extends", "with", "implements"} | ({"on"} if kind == "mixin" else set())
    stripped = tail
    while True:
        reduced = re.sub(r"<[^<>]*>", "", stripped)
        if reduced == stripped:
            break
        stripped = reduced
    # An extension type representation ``(int value)`` is not a base.
    stripped = re.sub(r"\([^()]*\)", " ", stripped)
    parts = re.split(r"\b(extends|with|implements|on)\b", stripped)
    bases: list[str] = []
    for keyword, clause in zip(parts[1::2], parts[2::2]):
        if keyword not in accepted:
            continue
        for item in clause.split(","):
            found = re.match(r"\s*(" + _DART_IDENT + r"(?:\." + _DART_IDENT + r")*)", item)
            if found:
                bases.append(found.group(1).split(".")[-1])
    return bases


def _dart_function_span(
    masked: str, match: re.Match[str], owner_name: str | None, *, nested: bool,
) -> tuple[int, int] | None:
    """Return the (opening, ending) offsets of one Dart declaration body.

    Block bodies end at their matching brace and ``=>`` bodies at the first
    top-level ``;``. A body-less ``;`` declaration counts only as a
    constructor of the enclosing type (``Owner(...)``, ``Owner.named(...)``,
    redirecting factory); a call statement inside a body never declares one.
    """

    head = match.group("name").split(".")[0]
    rtype = match.groupdict().get("rtype") or ""
    if head in _DART_NON_DECLARATION_WORDS or rtype in _DART_NON_DECLARATION_WORDS:
        return None
    opening = match.start("body")
    token = match.group("body")
    if token == "{":
        return opening, _matching_delimiter(masked, opening, "{", "}")
    if token == "=>":
        depth = 0
        for index in range(opening + 2, len(masked)):
            char = masked[index]
            if char in "([{":
                depth += 1
            elif char in ")]}":
                if depth == 0:
                    return opening, index
                depth -= 1
            elif char == ";" and depth == 0:
                return opening, index
        return opening, len(masked) - 1
    if nested or owner_name is None or head != owner_name:
        return None
    return opening, opening


def _extract_polyglot_lexical(
    rel: str,
    text: str,
    source_hash: str,
    build_revision: str,
    *,
    language: str,
) -> FileExtraction:
    """Extract donor-proven structural surfaces for seven brace languages."""

    masked = _mask_dart_non_code(text) if language == "dart" else _mask_c_family_non_code(
        text, javascript_regex_literals=language in {"javascript", "typescript"},
    )
    line_count = max(1, text.count("\n") + 1)
    entities: list[Entity] = [Entity(
        kind="module", name=rel, qualname=rel, file_path=rel,
        line_start=1, line_end=line_count, signature="",
        evidence_label=EXTRACTED, extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    )]
    edges: list[Edge] = []
    counts: dict[str, int] = {}

    # Dart directives are located on ``masked`` and read their URI from the raw
    # text, so comment/string text never forms or swallows a directive.
    import_text = text if language == "dart" else _mask_comments_preserve_strings(text)
    for target, position, signature in _polyglot_imports(language, import_text, masked):
        line = _line_for_offset(text, position)
        qualname = _cpp_qualname(rel, f"import::{target}@{line}", counts)
        import_name = (
            re.split(r"[/:]", target)[-1].removesuffix(".dart") if language == "dart"
            else target.split(".")[-1].split("::")[-1]
        )
        entities.append(Entity(
            kind="import", name=import_name,
            qualname=qualname, file_path=rel, line_start=line, line_end=line,
            signature=signature, evidence_label=EXTRACTED,
            extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID, confidence=1.0,
            source_hash=source_hash, build_revision=build_revision,
        ))
        edges.append(Edge(
            kind="imports", src_qualname=rel, dst_name=target, dst_qualname=None,
            file_path=rel, line=line, evidence_label=EXTRACTED,
            extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID, confidence=1.0,
            source_hash=source_hash, build_revision=build_revision,
        ))

    type_ranges: list[tuple[int, int, str, str]] = []
    pending_inherits: list[tuple[str, str, int]] = []
    seen_type_positions: set[tuple[int, str]] = set()
    type_qualnames: dict[str, str] = {}
    for pattern in _polyglot_type_patterns(language):
        for match in pattern.finditer(masked):
            name = match.group("name").split("::")[-1]
            identity = (match.start(), name)
            if identity in seen_type_positions:
                continue
            seen_type_positions.add(identity)
            raw_kind = match.group("kind")
            opening = masked.rfind("{", match.start(), match.end())
            if opening < 0:
                # A Dart ``typedef`` is a body-less declaration ending at ``;``.
                opening = ending = match.end() - 1
            else:
                ending = _matching_delimiter(masked, opening, "{", "}")
            line = _line_for_offset(masked, match.start())
            if raw_kind == "impl":
                # Rust ``impl Type`` is an owner scope, not a second type
                # declaration. Reuse the declared type identity when it is
                # present and keep a stable inferred owner otherwise.
                qualname = type_qualnames.get(name, f"{rel}::{name}")
                type_ranges.append((opening, ending, name, qualname))
                trait = match.groupdict().get("trait")
                if trait:
                    pending_inherits.append((qualname, trait.split("::")[-1], line))
                continue
            kind = "enum" if raw_kind == "enum" else (
                "struct" if raw_kind in {"struct", "record", "type", "typedef"} else "class"
            )
            qualname = _cpp_qualname(rel, name, counts)
            type_qualnames.setdefault(name, qualname)
            type_ranges.append((opening, ending, name, qualname))
            entities.append(Entity(
                kind=kind, name=name, qualname=qualname, file_path=rel,
                line_start=line, line_end=_line_for_offset(masked, ending),
                signature=_cpp_signature(text, match.start(), opening),
                evidence_label=EXTRACTED, extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
                confidence=0.96, source_hash=source_hash, build_revision=build_revision,
            ))
            edges.append(Edge(
                kind="defines", src_qualname=rel, dst_name=name,
                dst_qualname=qualname, file_path=rel, line=line,
                evidence_label=EXTRACTED, extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
                confidence=1.0, source_hash=source_hash, build_revision=build_revision,
            ))
            tail = match.groupdict().get("tail") or ""
            trait = match.groupdict().get("trait")
            if trait:
                pending_inherits.append((qualname, trait.split("::")[-1], line))
            for base in _dart_bases(raw_kind, tail) if language == "dart" else ():
                pending_inherits.append((qualname, base, line))
            clauses = () if language == "dart" else re.findall(
                r"\b(?:extends|implements)\s+([^\{]+)", tail,
            )
            for clause in clauses:
                for base in re.findall(r"[A-Za-z_]\w*(?:::\w+|\.\w+)*", clause):
                    pending_inherits.append((qualname, base.split("::")[-1].split(".")[-1], line))
            if language == "csharp" and ":" in tail:
                for base in re.findall(r"[A-Za-z_]\w*(?:\.\w+)*", tail.split(":", 1)[1]):
                    pending_inherits.append((qualname, base.split(".")[-1], line))

    def owner_for(position: int) -> tuple[int, int, str, str] | None:
        owners = [row for row in type_ranges if row[0] < position < row[1]]
        return min(owners, key=lambda row: row[1] - row[0]) if owners else None

    function_ranges: list[tuple[int, int, str, str]] = []
    seen_functions: set[tuple[int, str]] = set()
    for pattern in _polyglot_function_patterns(language):
        for match in pattern.finditer(masked):
            name = match.group("name")
            if language not in {"rust", "dart"} and name in _POLYGLOT_CONTROL_NAMES:
                continue
            identity = (match.start(), name)
            if identity in seen_functions:
                continue
            seen_functions.add(identity)
            owner = owner_for(match.start())
            if language == "dart":
                span = _dart_function_span(
                    masked, match, owner[2] if owner else None,
                    nested=any(row[0] < match.start() < row[1] for row in function_ranges),
                )
                if span is None:
                    continue
                opening, ending = span
            else:
                opening = masked.rfind("{", match.start(), match.end())
                ending = _matching_delimiter(masked, opening, "{", "}")
            if opening < 0 or ending < opening:
                continue
            semantic_name = f"{owner[2]}::{name}" if owner else name
            if language == "dart":
                # ``Shape.unit`` stays in qualname/signature; the entity name is
                # the selector body lookup resolves (``unit``, ``fromJson``).
                name = name.rsplit(".", 1)[-1]
            qualname = _cpp_qualname(rel, semantic_name, counts)
            line = _line_for_offset(masked, match.start())
            entities.append(Entity(
                kind="method" if owner else "function", name=name,
                qualname=qualname, file_path=rel, line_start=line,
                line_end=_line_for_offset(masked, ending),
                signature=_cpp_signature(text, match.start(), opening),
                evidence_label=EXTRACTED, extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
                confidence=0.93, source_hash=source_hash, build_revision=build_revision,
            ))
            edges.append(Edge(
                kind="defines", src_qualname=owner[3] if owner else rel,
                dst_name=name, dst_qualname=qualname, file_path=rel, line=line,
                evidence_label=EXTRACTED, extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
                confidence=1.0, source_hash=source_hash, build_revision=build_revision,
            ))
            function_ranges.append((opening, ending, name, qualname))

    local_targets: dict[str, list[str]] = {}
    for entity in entities:
        if entity.kind in {"function", "method", "class", "struct", "enum"}:
            local_targets.setdefault(entity.name, []).append(entity.qualname)

    for src_qualname, base, line in pending_inherits:
        targets = local_targets.get(base, [])
        edges.append(Edge(
            kind="inherits", src_qualname=src_qualname, dst_name=base,
            dst_qualname=targets[0] if len(targets) == 1 else None,
            file_path=rel, line=line,
            evidence_label=EXTRACTED if len(targets) == 1 else INFERRED,
            extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
            confidence=1.0 if len(targets) == 1 else 0.75,
            source_hash=source_hash, build_revision=build_revision,
        ))

    # The member pattern is recorded, but its property name is not a local
    # binding: document.createElement must not resolve to a same-file helper.
    call_patterns = (
        (re.compile(r"(?:\.|->|::)\s*([$A-Za-z_]\w*)\s*[!(]?\s*\("), False),
        (re.compile(r"\b([$A-Za-z_]\w*)\s*[!(]?\s*\("), True),

    )
    for opening, ending, function_name, qualname in function_ranges:
        body_text = masked[opening + 1:ending]
        observed: set[tuple[str, int]] = set()
        for pattern, bind_locally in call_patterns:
            for call in pattern.finditer(body_text):
                called = call.group(1)
                if called in _POLYGLOT_CONTROL_NAMES or called == function_name:
                    continue
                line = _line_for_offset(masked, opening + 1 + call.start())
                key = (called, line)
                if key in observed:
                    continue
                observed.add(key)
                targets = local_targets.get(called, []) if bind_locally else []
                edges.append(Edge(
                    kind="calls", src_qualname=qualname, dst_name=called,
                    dst_qualname=targets[0] if len(targets) == 1 else None,
                    file_path=rel, line=line,
                    evidence_label=EXTRACTED if len(targets) == 1 else INFERRED,
                    extractor=POLYGLOT_LEXICAL_EXTRACTOR_ID,
                    confidence=1.0 if len(targets) == 1 else 0.65,
                    source_hash=source_hash, build_revision=build_revision,
                ))

    return FileExtraction(
        file_path=rel, language=language, status="ok", source_hash=source_hash,
        entities=tuple(entities), edges=tuple(edges),
    )


def _extract_sql_ddl(
    rel: str, text: str, source_hash: str, build_revision: str,
) -> FileExtraction:
    """Tables, columns, indexes, triggers and views of a SQL file with line spans.

    The scanner lives in :mod:`source_graph_sql`; this adapter only maps its
    plain rows onto ``Entity``/``Edge``. A trigger/index ``references`` edge is
    ``EXTRACTED`` when its ``ON`` table is defined in the same file and
    ``INFERRED`` (no ``dst_qualname``) otherwise.
    """

    parsed = sql_ddl.extract_sql_ddl(text, rel)
    entities: list[Entity] = [Entity(
        kind="module", name=rel, qualname=rel, file_path=rel,
        line_start=1, line_end=max(1, text.count("\n") + 1), signature="",
        evidence_label=EXTRACTED, extractor=SQL_LEXICAL_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    )]
    entities.extend(Entity(
        kind=row.kind, name=row.name, qualname=row.qualname, file_path=rel,
        line_start=row.line_start, line_end=row.line_end, signature=row.signature,
        evidence_label=EXTRACTED, extractor=SQL_LEXICAL_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    ) for row in parsed.entities)
    edges = tuple(Edge(
        kind=row.kind, src_qualname=row.src_qualname, dst_name=row.dst_name,
        dst_qualname=row.dst_qualname, file_path=rel, line=row.line,
        evidence_label=EXTRACTED if row.resolved else INFERRED,
        extractor=SQL_LEXICAL_EXTRACTOR_ID,
        confidence=1.0 if row.resolved else 0.7,
        source_hash=source_hash, build_revision=build_revision,
    ) for row in parsed.edges)
    return FileExtraction(
        file_path=rel, language="sql", status="ok", source_hash=source_hash,
        entities=tuple(entities), edges=edges,
    )


def _extract_file_evidence(
    rel: str, raw: bytes, language: str, source_hash: str, build_revision: str,
) -> FileExtraction:
    """One truthful ``kind="file"`` entity: exact path/language/size/hash.

    No function/class/call/import is claimed for the file's contents. This is
    used only for registered language families without a semantic adapter, so
    nothing beyond directly observed file facts (line count, byte size,
    language, hash) is recorded.
    """

    line_count = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
    entity = Entity(
        kind="file", name=rel, qualname=rel, file_path=rel,
        line_start=1, line_end=max(1, line_count), signature=f"bytes={len(raw)}",
        evidence_label=FILE_EVIDENCE, extractor=FILE_EVIDENCE_EXTRACTOR_ID,
        confidence=1.0, source_hash=source_hash, build_revision=build_revision,
    )
    return FileExtraction(
        file_path=rel, language=language, status="file_evidence_only",
        source_hash=source_hash, entities=(entity,), edges=(),
    )


_CMAKE_BRACKET_OPEN = re.compile(r"\[(=*)\[")
# A CMake command invocation starts its own line (after optional blanks).
_CMAKE_COMMAND = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*\(", re.MULTILINE)
_CMAKE_PARENS = re.compile(r"[()]")
_CMAKE_BLOCK_OPEN = {"function": "function", "macro": "macro"}
_CMAKE_BLOCK_CLOSE = {"endfunction": "function", "endmacro": "macro"}
_CMAKE_TARGET_COMMANDS = frozenset({"add_executable", "add_library"})
_CMAKE_SIGNATURE_MAX_CHARS = 500


def _mask_cmake_non_code(text: str) -> str:
    """Blank CMake comments, quoted and bracket arguments, keeping offsets/newlines.

    Line comments (``# ...``), bracket comments (``#[=[ ... ]=]``), quoted
    arguments and bracket arguments (``[[ ... ]]``) cannot open or close a
    command, so masking them first keeps paren matching lexical and exact.
    """

    chars = list(text)
    size = len(text)

    def blank(start: int, end: int) -> None:
        for at in range(start, end):
            if chars[at] != "\n":
                chars[at] = " "

    i = 0
    while i < size:
        ch = text[i]
        # A bracket argument only opens at the start of an argument; an
        # unquoted element may carry "[" mid-token (``set(X a[[b)``).
        if ch == "#" or (ch == "[" and (i == 0 or text[i - 1] in " \t\r\n(")):
            bracket = _CMAKE_BRACKET_OPEN.match(text, i + 1 if ch == "#" else i)
            if bracket is not None:
                close = "]" + bracket.group(1) + "]"
                end = text.find(close, bracket.end())
                end = size if end < 0 else end + len(close)
            elif ch == "#":
                end = text.find("\n", i)
                end = size if end < 0 else end
            else:
                i += 1
                continue
            blank(i, end)
            i = end
            continue
        if ch == '"':
            j = i + 1
            while j < size and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            end = min(size, j + 1)
            blank(i, end)
            i = end
            continue
        i += 1
    return "".join(chars)


def _extract_cmake_lexical(
    rel: str, text: str, source_hash: str, build_revision: str,
) -> FileExtraction:
    """``function()``/``macro()`` blocks and ``add_executable``/``add_library`` targets.

    One linear lexical pass over a comment/string-masked copy: every command
    invocation is matched to its closing parenthesis, ``function``/``macro``
    blocks span to their ``endfunction``/``endmacro`` (an unterminated block
    spans to the last line), and each target is a ``module`` entity whose
    signature is the command text. Command names are case-insensitive, as in
    CMake. Nothing else inside the file is claimed.
    """

    masked = _mask_cmake_non_code(text)
    size = len(masked)
    line_starts = [0]
    line_starts.extend(match.end() for match in re.finditer("\n", text))
    last_line = max(1, text.count("\n") + (0 if text.endswith("\n") else 1))

    def line_of(offset: int) -> int:
        return bisect.bisect_right(line_starts, offset)

    def signature(start: int, end: int) -> str:
        return " ".join(text[start:end].split())[:_CMAKE_SIGNATURE_MAX_CHARS]

    seen: dict[str, int] = {}

    def unique(qualname: str) -> str:
        count = seen.get(qualname, 0)
        seen[qualname] = count + 1
        return qualname if count == 0 else f"{qualname}~{count}"

    def entity(kind: str, name: str, qualname: str, start: int, end: int, sig: str) -> Entity:
        return Entity(
            kind=kind, name=name, qualname=qualname, file_path=rel,
            line_start=start, line_end=max(start, end), signature=sig,
            evidence_label=EXTRACTED, extractor=CMAKE_LEXICAL_EXTRACTOR_ID,
            confidence=1.0, source_hash=source_hash, build_revision=build_revision,
        )

    entities: list[Entity] = [
        entity("module", rel, rel, 1, last_line, ""),
    ]
    open_blocks: list[tuple[str, str, int, str]] = []
    pos = 0
    while pos < size:
        command = _CMAKE_COMMAND.search(masked, pos)
        if command is None:
            break
        depth = 1
        close = size
        for paren in _CMAKE_PARENS.finditer(masked, command.end()):
            depth += 1 if paren.group(0) == "(" else -1
            if depth == 0:
                close = paren.start()
                break
        pos = close + 1
        name_lower = command.group(1).lower()
        start_line = line_of(command.start(1))
        end_line = line_of(min(close, size - 1)) if size else start_line
        tokens = masked[command.end():close].split()
        target = tokens[0] if tokens else ""
        if name_lower in _CMAKE_BLOCK_OPEN and target:
            open_blocks.append((
                _CMAKE_BLOCK_OPEN[name_lower], target, start_line,
                signature(command.start(1), close + 1),
            ))
        elif name_lower in _CMAKE_BLOCK_CLOSE:
            kind = _CMAKE_BLOCK_CLOSE[name_lower]
            for at in range(len(open_blocks) - 1, -1, -1):
                if open_blocks[at][0] == kind:
                    _, block_name, block_start, block_sig = open_blocks.pop(at)
                    entities.append(entity(
                        kind, block_name, unique(f"{rel}::{block_name}"),
                        block_start, end_line, block_sig,
                    ))
                    break
        elif name_lower in _CMAKE_TARGET_COMMANDS and target:
            entities.append(entity(
                "module", target, unique(f"{rel}::target::{target}"),
                start_line, end_line, signature(command.start(1), close + 1),
            ))
    for kind, block_name, block_start, block_sig in open_blocks:
        entities.append(entity(
            kind, block_name, unique(f"{rel}::{block_name}"),
            block_start, last_line, block_sig,
        ))
    edges = tuple(Edge(
        kind="defines", src_qualname=rel, dst_name=row.name, dst_qualname=row.qualname,
        file_path=rel, line=row.line_start, evidence_label=EXTRACTED,
        extractor=CMAKE_LEXICAL_EXTRACTOR_ID, confidence=1.0,
        source_hash=source_hash, build_revision=build_revision,
    ) for row in entities[1:])
    return FileExtraction(
        file_path=rel, language="cmake", status="ok", source_hash=source_hash,
        entities=tuple(entities), edges=edges,
    )


def _sig_of(node: ast.AST) -> str:
    limit = 500
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        sig = f"{prefix} {node.name}({ast.unparse(node.args)})"
        if node.returns is not None:
            sig += f" -> {ast.unparse(node.returns)}"
    elif isinstance(node, ast.ClassDef):
        parts = [ast.unparse(b) for b in node.bases]
        parts.extend(ast.unparse(k) for k in node.keywords)
        sig = f"class {node.name}({', '.join(parts)})" if parts else f"class {node.name}"
    else:
        return ""
    # A cut signature must look incomplete, never like a complete arity.
    return sig if len(sig) <= limit else sig[:limit - 3] + "..."


def _end_line(node: ast.AST) -> int:
    return int(getattr(node, "end_lineno", None) or getattr(node, "lineno", 0))


def _dedupe_qualname(qualname_counts: dict[str, int], base_qualname: str) -> str:
    """Disambiguate repeated nested definitions sharing one lexical scope.

    Two sibling ``def``/``class`` statements with the same name under the
    same owner (e.g. a helper named ``_avg`` redefined twice inside the
    same function) would otherwise collide on the ``(file_path, qualname)``
    UNIQUE constraint. The first occurrence keeps the plain qualname
    (backward compatible); each further occurrence gets a stable ``~N``
    suffix driven by deterministic AST traversal order, so repeated
    incremental builds of unchanged source always assign the same
    disambiguated identity.
    """

    seen = qualname_counts.get(base_qualname, 0) + 1
    qualname_counts[base_qualname] = seen
    return base_qualname if seen == 1 else f"{base_qualname}~{seen}"


def _walk_lexical_scope(scope_node: ast.AST):
    """Yield nodes owned by one lexical scope, excluding nested scopes."""

    yield scope_node
    children = (
        scope_node.body
        if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        else ast.iter_child_nodes(scope_node)
    )
    for child in children:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Definition-time expressions execute in the enclosing lexical
            # scope.  The definition body itself belongs to the child scope.
            expressions: list[ast.AST] = list(child.decorator_list)
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                expressions.extend(child.args.defaults)
                expressions.extend(
                    default for default in child.args.kw_defaults if default is not None
                )
                expressions.extend(
                    arg.annotation
                    for arg in (
                        *child.args.posonlyargs,
                        *child.args.args,
                        *child.args.kwonlyargs,
                    )
                    if arg.annotation is not None
                )
                if child.args.vararg and child.args.vararg.annotation is not None:
                    expressions.append(child.args.vararg.annotation)
                if child.args.kwarg and child.args.kwarg.annotation is not None:
                    expressions.append(child.args.kwarg.annotation)
                if child.returns is not None:
                    expressions.append(child.returns)
            else:
                expressions.extend(child.bases)
                expressions.extend(keyword.value for keyword in child.keywords)
            for expression in expressions:
                yield from _walk_lexical_scope(expression)
            continue
        yield from _walk_lexical_scope(child)


def _walk_enclosing_bindings(scope_node: ast.AST):
    """Yield enclosing-scope nodes without comprehension-local targets."""

    yield scope_node
    if isinstance(scope_node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        for generator in scope_node.generators:
            yield from _walk_enclosing_bindings(generator.iter)
            for condition in generator.ifs:
                yield from _walk_enclosing_bindings(condition)
        if isinstance(scope_node, ast.DictComp):
            yield from _walk_enclosing_bindings(scope_node.key)
            yield from _walk_enclosing_bindings(scope_node.value)
        else:
            yield from _walk_enclosing_bindings(scope_node.elt)
        return
    for child in ast.iter_child_nodes(scope_node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _walk_enclosing_bindings(child)


def _module_name_reads(tree: ast.Module) -> list[tuple[ast.AST, ast.Name, bool]]:
    """(scope, its first read, imported) of each module-level name a scope reads by name.

    A constant, a function passed as a value, a class in ``except`` or in an
    annotation. A direct call has its own edge. ``imported`` is a name bound by
    ``from m import name``, wherever that stands; ``import m`` names no symbol, and
    neither does a name of the standard library.
    A name that the scope or a function around it binds is not the module's.
    One that only a comprehension or lambda binds is left out of the whole scope.
    """

    definitions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    called = {node.func for node in ast.walk(tree) if isinstance(node, ast.Call)}
    first: dict[tuple[ast.AST, str], tuple[ast.Name, bool]] = {}
    pending: list[tuple[ast.AST, set[str], set[str]]] = [(tree, set(), set())]
    while pending:
        scope, hidden, imports = pending.pop()
        body = set(scope.body)
        header = [child for child in ast.iter_child_nodes(scope) if child not in body]
        # The header runs in the scope around the definition, the body in its own.
        for roots in (header, scope.body):
            reads: list[ast.Name] = []
            nested: list[ast.AST] = []
            bound: set[str] = set()
            inner: set[str] = set()
            imported: set[str] = set()
            shared: set[str] = set()
            stack = list(roots)
            while stack:
                node = stack.pop()
                if isinstance(node, definitions):
                    nested.append(node)
                    bound.add(node.name)
                    continue
                stack.extend(ast.iter_child_nodes(node))
                if isinstance(node, ast.Name):
                    if not isinstance(node.ctx, ast.Load):
                        bound.add(node.id)
                    elif node not in called:
                        reads.append(node)
                elif isinstance(node, ast.comprehension):
                    inner.update(
                        name.id for name in ast.walk(node.target) if isinstance(name, ast.Name)
                    )
                elif isinstance(node, ast.Lambda):
                    inner.update(arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg))
                elif isinstance(node, ast.ImportFrom):
                    repository = node.level or node.module not in sys.stdlib_module_names
                    (imported if repository else bound).update(
                        alias.asname or alias.name for alias in node.names
                    )
                elif isinstance(node, ast.Import):
                    bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.Global):
                    shared.update(node.names)
                elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
                    bound.add(node.name)
                elif isinstance(node, ast.MatchMapping) and node.rest:
                    bound.add(node.rest)
            around = hidden, imports
            if roots is not header:
                if scope is tree:
                    bound = set()
                elif not isinstance(scope, ast.ClassDef):
                    bound.update(arg.arg for arg in ast.walk(scope.args) if isinstance(arg, ast.arg))
                bound -= shared
                hidden = (hidden | bound) - imported - shared
                imports = (imports - bound) | imported
                if isinstance(scope, ast.ClassDef):  # Its methods do not see its names.
                    pending.extend((node, *around) for node in nested)
                else:
                    pending.extend((node, hidden, imports) for node in nested)
            for read in reads:
                if read.id in hidden or read.id in inner:
                    continue
                known = first.get((scope, read.id))
                if known is None or (read.lineno, read.col_offset) < (
                    known[0].lineno, known[0].col_offset
                ):
                    first[scope, read.id] = read, read.id in imports
    return [(scope, read, imported) for (scope, _), (read, imported) in first.items()]


def _extract_python_ast(rel: str, tree: ast.Module, source_hash: str, build_revision: str) -> FileExtraction:
    entities: list[Entity] = []
    edges: list[Edge] = []
    module_qualname = rel
    entities.append(Entity(
        kind="module", name=rel, qualname=module_qualname, file_path=rel,
        line_start=1, line_end=_end_line(tree) or 1, signature="",
        evidence_label=EXTRACTED, extractor=EXTRACTOR_ID, confidence=1.0,
        source_hash=source_hash, build_revision=build_revision,
    ))

    bound_names: set[str] = set()
    bound_qualnames: dict[str, str] = {}
    import_targets: dict[str, str] = {}
    scopes: list[tuple[ast.AST, str, str | None]] = []
    qualname_counts: dict[str, int] = {}
    node_qualnames: dict[ast.AST, str] = {}
    method_receivers: dict[ast.AST, str] = {}

    def _entity(kind: str, name: str, qualname: str, node: ast.AST, signature: str = "") -> None:
        entities.append(Entity(
            kind=kind, name=name, qualname=qualname, file_path=rel,
            line_start=getattr(node, "lineno", 1), line_end=_end_line(node),
            signature=signature, evidence_label=EXTRACTED, extractor=EXTRACTOR_ID,
            confidence=1.0, source_hash=source_hash, build_revision=build_revision,
        ))

    def _edge(kind: str, owner: str, name: str, qualname: str | None, node: ast.AST,
              label: str = EXTRACTED, confidence: float = 1.0) -> None:
        receiver_name = (
            node.value.id
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            else ""
        )
        edges.append(Edge(
            kind=kind, src_qualname=owner, dst_name=name, dst_qualname=qualname,
            file_path=rel, line=getattr(node, "lineno", 1), evidence_label=label,
            extractor=EXTRACTOR_ID, confidence=confidence, source_hash=source_hash,
            build_revision=build_revision,
            source_col=int(getattr(node, "col_offset", -1)),
            receiver_name=receiver_name,
        ))

    def _collect(node: ast.AST, owner: str, child_kind: str, class_owner: str | None) -> None:
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scopes.append((node, owner, class_owner))
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualname = _dedupe_qualname(qualname_counts, f"{owner}.{child.name}")
                node_qualnames[child] = qualname
                bound_names.add(child.name)
                bound_qualnames[child.name] = qualname
                direct_method = isinstance(node, ast.ClassDef)
                kind = "method" if direct_method else "function"
                _entity(kind, child.name, qualname, child, _sig_of(child))
                _edge("defines", owner, child.name, qualname, child)
                decorator_nodes = (
                    decorator.func if isinstance(decorator, ast.Call) else decorator
                    for decorator in child.decorator_list
                )
                decorators = {
                    decorator.id if isinstance(decorator, ast.Name) else decorator.attr
                    for decorator in decorator_nodes
                    if isinstance(decorator, (ast.Name, ast.Attribute))
                }
                positional = (*child.args.posonlyargs, *child.args.args)
                if direct_method and "staticmethod" not in decorators and positional:
                    receiver = positional[0].arg
                    if receiver in {"self", "cls"}:
                        method_receivers[child] = receiver
                _collect(child, qualname, "function", class_owner if direct_method else None)
            elif isinstance(child, ast.ClassDef):
                qualname = _dedupe_qualname(qualname_counts, f"{owner}.{child.name}")
                node_qualnames[child] = qualname
                bound_names.add(child.name)
                bound_qualnames[child.name] = qualname
                _entity("class", child.name, qualname, child, _sig_of(child))
                _edge("defines", owner, child.name, qualname, child)
                _collect(child, qualname, "method", qualname)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    module = getattr(child, "module", None)  # None: ``import a`` or ``from . import a``
                    dst = "." * (getattr(child, "level", 0) or 0) + (module + "." if module else "") + alias.name
                    local_name = alias.asname or alias.name.split(".")[0]
                    bound_names.add(local_name)
                    import_targets[local_name] = dst
                    qualname = _dedupe_qualname(
                        qualname_counts, f"{module_qualname}::import::{local_name}::{child.lineno}"
                    )
                    _entity("import", local_name, qualname, child, dst)
                    _edge("imports", owner, dst, None, child)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)):
                targets = child.targets if isinstance(child, ast.Assign) else [child.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        bound_names.add(target.id)
                _collect(child, owner, child_kind, class_owner)
            else:
                _collect(child, owner, child_kind, class_owner)

    _collect(tree, module_qualname, "function", None)

    member_entities: dict[str, Entity] = {}
    exact_member_destinations: dict[ast.Attribute, str] = {}
    direct_member_identities: set[str] | None = None

    def _member_destination(
        attribute: ast.Attribute, class_owner: str | None, scope_node: ast.AST
    ) -> tuple[str | None, bool]:
        destination = exact_member_destinations.get(attribute)
        if (
            destination is not None
            and direct_member_identities is not None
            and destination not in direct_member_identities
        ):
            destination = None
        return destination, destination is not None

    def _define_member(
        owner: str, class_owner: str | None, scope_node: ast.AST, target: ast.AST
    ) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            for element in target.elts:
                _define_member(owner, class_owner, scope_node, element)
            return
        if isinstance(target, ast.Starred):
            _define_member(owner, class_owner, scope_node, target.value)
            return
        if isinstance(target, ast.Name):
            destination = f"{owner}.{target.id}" if owner == module_qualname or class_owner == owner else None
            name = target.id
        elif isinstance(target, ast.Attribute):
            destination, exact = _member_destination(target, class_owner, scope_node)
            destination = destination if exact else None
            name = target.attr
        else:
            return
        if destination is not None:
            member_entities.setdefault(destination, Entity(
                kind="attribute", name=name, qualname=destination, file_path=rel,
                line_start=getattr(target, "lineno", 1), line_end=_end_line(target),
                signature="definition", evidence_label=EXTRACTED, extractor=EXTRACTOR_ID,
                confidence=1.0, source_hash=source_hash, build_revision=build_revision,
            ))
        _edge(
            "writes", owner, name, destination, target,
            EXTRACTED if destination else INFERRED, 1.0 if destination else 0.5,
        )
        if destination is not None:
            _edge("defines", owner, name, destination, target)

    shadowed_receivers: dict[ast.Attribute, bool] = {}
    exact_direct_destinations: dict[ast.Name, str] = {}
    shadowed_direct_calls: set[ast.Name] = set()
    inherited_bindings: dict[ast.AST, dict[str, str]] = {tree: {}}
    class_owner_by_scope = {scope_node: class_owner for scope_node, _, class_owner in scopes}

    def _analyze_scope(scope_node: ast.AST) -> None:
        current_types = dict(inherited_bindings.get(scope_node, {}))
        rebound_names: set[str] = set()
        if isinstance(scope_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = scope_node.args
            parameter_names = {
                arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
            }
            if args.vararg:
                parameter_names.add(args.vararg.arg)
            if args.kwarg:
                parameter_names.add(args.kwarg.arg)
            # Python decides function locals for the whole body. A later
            # binding, including a class statement, therefore prevents an
            # earlier access from borrowing a same-named outer class. The
            # forward pass makes the local class authoritative only after its
            # statement executes.
            for statement in scope_node.body:
                if isinstance(
                    statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    parameter_names.add(statement.name)
                    continue
                parameter_names.update(
                    child.id for child in _walk_enclosing_bindings(statement)
                    if isinstance(child, ast.Name)
                    and isinstance(child.ctx, (ast.Store, ast.Del))
                )
                parameter_names.update(
                    child.name for child in _walk_lexical_scope(statement)
                    if isinstance(child, (ast.MatchAs, ast.MatchStar)) and child.name
                )
                parameter_names.update(
                    child.rest for child in _walk_lexical_scope(statement)
                    if isinstance(child, ast.MatchMapping) and child.rest
                )
                parameter_names.update(
                    child.name for child in _walk_lexical_scope(statement)
                    if isinstance(child, ast.ExceptHandler) and child.name
                )
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    parameter_names.update(
                        alias.asname or alias.name.split(".")[0]
                        for alias in statement.names
                    )
            for name in parameter_names:
                current_types.pop(name, None)
                rebound_names.add(name)
            class_owner = class_owner_by_scope.get(scope_node)
            receiver = method_receivers.get(scope_node)
            if class_owner and receiver:
                current_types[receiver] = class_owner
                rebound_names.discard(receiver)

        def _invalidate(
            nodes: list[ast.AST], types: dict[str, str], rebound: set[str]
        ) -> None:
            names = {
                child.id for node in nodes for child in ast.walk(node)
                if isinstance(child, ast.Name)
                and isinstance(child.ctx, (ast.Store, ast.Del))
            }
            for name in names:
                types.pop(name, None)
                rebound.add(name)

        def _bind_expression_target(
            target: ast.AST,
            value: ast.AST,
            types: dict[str, str],
            rebound: set[str],
        ) -> None:
            _invalidate([target], types, rebound)
            if (
                isinstance(target, ast.Name)
                and isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and (class_qualname := types.get(value.func.id))
                and not class_qualname.startswith("::")
            ):
                types[target.id] = class_qualname
                rebound.discard(target.id)

        def _observe(node: ast.AST, types: dict[str, str], rebound: set[str]) -> None:
            """Observe expressions in evaluation order, applying local bindings."""

            if isinstance(node, ast.Lambda):
                # Lambdas are implicit function scopes.  In particular, a lambda
                # created in a class body does not close over that class namespace.
                parent_types = (
                    inherited_bindings.get(scope_node, {})
                    if isinstance(scope_node, ast.ClassDef)
                    else types
                )
                local_types, local_rebound = dict(parent_types), set(rebound)
                arguments = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
                argument_names = {argument.arg for argument in arguments}
                if node.args.vararg:
                    argument_names.add(node.args.vararg.arg)
                if node.args.kwarg:
                    argument_names.add(node.args.kwarg.arg)
                for name in argument_names:
                    local_types.pop(name, None)
                    local_rebound.add(name)
                _observe(node.body, local_types, local_rebound)
                return
            if isinstance(node, ast.NamedExpr):
                _observe(node.value, types, rebound)
                _bind_expression_target(node.target, node.value, types, rebound)
                return
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                generators = node.generators
                if not generators:
                    return
                # The first iterable belongs to the surrounding scope. Everything
                # after it executes in the comprehension's implicit child scope.
                _observe(generators[0].iter, types, rebound)
                parent_types = (
                    inherited_bindings.get(scope_node, {})
                    if isinstance(scope_node, ast.ClassDef)
                    else types
                )
                local_types, local_rebound = dict(parent_types), set(rebound)
                for index, generator in enumerate(generators):
                    if index:
                        _observe(generator.iter, local_types, local_rebound)
                    _invalidate([generator.target], local_types, local_rebound)
                    for condition in generator.ifs:
                        _observe(condition, local_types, local_rebound)
                if isinstance(node, ast.DictComp):
                    _observe(node.key, local_types, local_rebound)
                    _observe(node.value, local_types, local_rebound)
                else:
                    _observe(node.elt, local_types, local_rebound)
                return
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
            ):
                destination = types.get(node.func.id)
                if destination is not None and destination.startswith("::callable::"):
                    exact_direct_destinations[node.func] = destination.removeprefix(
                        "::callable::"
                    )
                elif destination is not None and not destination.startswith("::"):
                    exact_direct_destinations[node.func] = destination
                elif node.func.id in rebound:
                    shadowed_direct_calls.add(node.func)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                receiver_name = node.value.id
                destination = types.get(receiver_name)
                if destination is not None and not destination.startswith("::"):
                    exact_member_destinations[node] = f"{destination}.{node.attr}"
                shadowed_receivers[node] = receiver_name in rebound
            for child in ast.iter_child_nodes(node):
                _observe(child, types, rebound)

        def _process_block(
            statements: list[ast.stmt], types: dict[str, str], rebound: set[str]
        ) -> None:
            for statement in statements:
                _process_statement(statement, types, rebound)

        def _merge_flow_states(
            states: list[tuple[dict[str, str], set[str]]],
        ) -> tuple[dict[str, str], set[str]]:
            """Keep only type facts that agree on every reachable loop path."""

            if not states:
                return {}, set()
            common = dict(states[0][0])
            for name, destination in list(common.items()):
                if any(types.get(name) != destination for types, _ in states[1:]):
                    common.pop(name)
            rebound = set().union(*(names for _, names in states))
            rebound.update(
                name
                for types, _ in states
                for name in types
                if name not in common
            )
            return common, rebound

        def _process_statement(
            statement: ast.stmt, types: dict[str, str], rebound: set[str]
        ) -> None:
            # Nested scope bodies are analyzed exactly once in their own state.
            # Walking a definition as a statement would otherwise stamp its
            # body with the parent's receiver bindings before that child scope
            # gets a chance to apply parameters and local rebinding.
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                definition_expressions: list[ast.AST] = list(statement.decorator_list)
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    definition_expressions.extend(statement.args.defaults)
                    definition_expressions.extend(
                        default
                        for default in statement.args.kw_defaults
                        if default is not None
                    )
                    definition_expressions.extend(
                        argument.annotation
                        for argument in (
                            *statement.args.posonlyargs,
                            *statement.args.args,
                            *statement.args.kwonlyargs,
                        )
                        if argument.annotation is not None
                    )
                    if statement.args.vararg and statement.args.vararg.annotation:
                        definition_expressions.append(statement.args.vararg.annotation)
                    if statement.args.kwarg and statement.args.kwarg.annotation:
                        definition_expressions.append(statement.args.kwarg.annotation)
                    if statement.returns is not None:
                        definition_expressions.append(statement.returns)
                else:
                    definition_expressions.extend(statement.bases)
                    definition_expressions.extend(
                        keyword.value for keyword in statement.keywords
                    )
                for expression in definition_expressions:
                    _observe(expression, types, rebound)
                child_bindings = types
                if isinstance(scope_node, ast.ClassDef):
                    # Nested function and class bodies both skip their containing
                    # class namespace. Preserve only bindings that entered the
                    # class from its lexical parent; self/cls is seeded separately.
                    child_bindings = inherited_bindings.get(scope_node, {})
                inherited_bindings[statement] = dict(child_bindings)

            compound_blocks: list[list[ast.stmt]] = []
            header_nodes: list[ast.AST] = []
            body_targets: list[ast.AST] = []
            if isinstance(statement, ast.While):
                _observe(statement.test, types, rebound)
                zero_state = (dict(types), set(rebound))
                body_state = (dict(types), set(rebound))
                _process_block(statement.body, *body_state)
                else_types, else_rebound = _merge_flow_states(
                    [zero_state, body_state]
                )
                _process_block(statement.orelse, else_types, else_rebound)
                merged_types, merged_rebound = _merge_flow_states(
                    [zero_state, body_state, (else_types, else_rebound)]
                )
                types.clear()
                types.update(merged_types)
                rebound.clear()
                rebound.update(merged_rebound)
                return
            if isinstance(statement, (ast.For, ast.AsyncFor)):
                _observe(statement.iter, types, rebound)
                zero_state = (dict(types), set(rebound))
                body_types, body_rebound = dict(types), set(rebound)
                _invalidate([statement.target], body_types, body_rebound)
                _process_block(statement.body, body_types, body_rebound)
                body_state = (body_types, body_rebound)
                else_types, else_rebound = _merge_flow_states(
                    [zero_state, body_state]
                )
                _process_block(statement.orelse, else_types, else_rebound)
                merged_types, merged_rebound = _merge_flow_states(
                    [zero_state, body_state, (else_types, else_rebound)]
                )
                types.clear()
                types.update(merged_types)
                rebound.clear()
                rebound.update(merged_rebound)
                return
            if isinstance(statement, ast.If):
                header_nodes = [statement.test]
                compound_blocks = [statement.body, statement.orelse]
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                # With-items execute left to right: each context expression is
                # evaluated before that item's optional target is bound.
                for item in statement.items:
                    _observe(item.context_expr, types, rebound)
                    if item.optional_vars is not None:
                        _invalidate([item.optional_vars], types, rebound)
                _process_block(statement.body, dict(types), set(rebound))
                _invalidate([statement], types, rebound)
                return
            elif isinstance(statement, ast.Try):
                compound_blocks = [statement.body, statement.orelse]
                for handler in statement.handlers:
                    handler_types, handler_rebound = dict(types), set(rebound)
                    if handler.name:
                        handler_types.pop(handler.name, None)
                        handler_rebound.add(handler.name)
                    _observe(handler.type, handler_types, handler_rebound) if handler.type else None
                    _process_block(handler.body, handler_types, handler_rebound)
                compound_blocks.append(statement.finalbody)
            elif isinstance(statement, ast.Match):
                _observe(statement.subject, types, rebound)
                for case in statement.cases:
                    case_types, case_rebound = dict(types), set(rebound)
                    captured = [
                        child
                        for child in ast.walk(case.pattern)
                        if (
                            isinstance(child, (ast.MatchAs, ast.MatchStar))
                            and child.name
                        )
                        or (isinstance(child, ast.MatchMapping) and child.rest)
                    ]
                    for capture in captured:
                        name = capture.rest if isinstance(capture, ast.MatchMapping) else capture.name
                        case_types.pop(name, None)
                        case_rebound.add(name)
                    if case.guard is not None:
                        _observe(case.guard, case_types, case_rebound)
                    _process_block(case.body, case_types, case_rebound)
                _invalidate([statement], types, rebound)
                return

            if compound_blocks:
                for node in header_nodes:
                    _observe(node, types, rebound)
                if body_targets:
                    _invalidate(body_targets, types, rebound)
                for block in compound_blocks:
                    _process_block(block, dict(types), set(rebound))
                # A compound statement can take multiple paths.  Unless all
                # exits are proven equal, retaining an incoming exact type is
                # unsafe; invalidate every name any nested path may bind.
                _invalidate([statement], types, rebound)
                return

            if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _observe(statement, types, rebound)

            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                assigned = {
                    child.id
                    for target in targets
                    for child in ast.walk(target)
                    if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
                }
                for name in assigned:
                    types.pop(name, None)
                    rebound.add(name)
                value = statement.value
                if (
                    len(assigned) == 1
                    and isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and (class_qualname := types.get(value.func.id))
                    and not class_qualname.startswith("::")
                ):
                    assigned_name = next(iter(assigned))
                    types[assigned_name] = class_qualname
                    rebound.discard(assigned_name)
            elif isinstance(statement, ast.ClassDef):
                types[statement.name] = node_qualnames[statement]
                rebound.discard(statement.name)
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # The definition makes direct calls exact from this point on,
                # but a function result is not constructor/type evidence.
                types[statement.name] = f"::callable::{node_qualnames[statement]}"
                rebound.discard(statement.name)
            elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                for alias in statement.names:
                    local_name = alias.asname or alias.name.split(".")[0]
                    destination = (
                        alias.name
                        if isinstance(statement, ast.Import)
                        else f"{'.' * (statement.level or 0)}"
                        f"{statement.module or ''}.{alias.name}"
                    )
                    # Keep imports in the lexical flow state for direct-name
                    # calls, but do not mistake module aliases for proven
                    # class receivers. Qualified import members are resolved
                    # by the bounded import reparser in source_graph.py.
                    types[local_name] = f"::import::{destination}"
                    rebound.discard(local_name)
            else:
                stored = {
                    child.id for child in _walk_enclosing_bindings(statement)
                    if isinstance(child, ast.Name)
                    and isinstance(child.ctx, (ast.Store, ast.Del))
                }
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    stored.update(
                        alias.asname or alias.name.split(".")[0]
                        for alias in statement.names
                    )
                if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    stored.add(statement.name)
                stored.update(
                    child.name for child in _walk_lexical_scope(statement)
                    if isinstance(child, (ast.MatchAs, ast.MatchStar)) and child.name
                )
                stored.update(
                    child.rest for child in _walk_lexical_scope(statement)
                    if isinstance(child, ast.MatchMapping) and child.rest
                )
                stored.update(
                    child.name for child in _walk_lexical_scope(statement)
                    if isinstance(child, ast.ExceptHandler) and child.name
                )
                for name in stored:
                    types.pop(name, None)
                    rebound.add(name)

        _process_block(list(getattr(scope_node, "body", ())), current_types, rebound_names)

    for scope_node, _, _ in scopes:
        _analyze_scope(scope_node)

    # A proven receiver does not prove that an arbitrary member is defined
    # directly on that type.  Keep exact destinations only for identities
    # already extracted (methods/class attributes), or for exact member writes
    # that will themselves produce an attribute entity below.
    direct_member_identities = {entity.qualname for entity in entities}
    direct_member_identities.update(
        destination
        for attribute, destination in exact_member_destinations.items()
        if isinstance(attribute.ctx, (ast.Store, ast.Del))
    )

    for scope_node, owner, class_owner in scopes:
        instance_types_by_line: dict[int, dict[str, str]] = {}
        shadowed_names_by_line = {
            node.lineno: {node.func.value.id}
            for node in _walk_lexical_scope(scope_node)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and shadowed_receivers.get(node.func, False)
            )
        }
        _extract_calls(
            scope_node, owner, edges, rel, source_hash, build_revision,
            bound_names, bound_qualnames, class_owner, import_targets,
            instance_types_by_line, shadowed_names_by_line,
            {
                node: destination
                for node in _walk_lexical_scope(scope_node)
                if isinstance(node, ast.Attribute)
                for destination, exact in [_member_destination(node, class_owner, scope_node)]
                if exact and destination is not None
            },
            exact_direct_destinations,
            shadowed_direct_calls,
        )
        for node in _walk_lexical_scope(scope_node):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    _define_member(owner, class_owner, scope_node, target)
                if isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Attribute):
                    destination, exact = _member_destination(
                        node.target, class_owner, scope_node
                    )
                    _edge(
                        "references", owner, node.target.attr, destination, node.target,
                        EXTRACTED if exact else INFERRED, 1.0 if exact else 0.5,
                    )
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                destination, exact = _member_destination(node, class_owner, scope_node)
                _edge(
                    "references", owner, node.attr, destination, node,
                    EXTRACTED if exact else INFERRED, 1.0 if exact else 0.5,
                )

    entities.extend(member_entities.values())

    defined = {entity.qualname for entity in entities}
    for scope, read, imported in _module_name_reads(tree):
        destination = f"{module_qualname}.{read.id}"
        owner = node_qualnames.get(scope, module_qualname)
        if imported:  # The index binds it, as it binds a call of an imported name.
            _edge("references", owner, read.id, None, read, INFERRED, 0.5)
        elif destination in defined and f"{destination}~2" not in defined:
            _edge("references", owner, read.id, destination, read)

    def _semantic_roles(node: ast.AST, lexical_owner: str) -> None:
        owner = node_qualnames.get(node, lexical_owner)

        def _role_names(expression: ast.AST, *, include_root: bool) -> list[tuple[str, ast.AST]]:
            attributes = [
                child for child in ast.walk(expression) if isinstance(child, ast.Attribute)
            ]
            facts = [(child.attr, child) for child in attributes]
            root = expression.func if isinstance(expression, ast.Call) else expression
            if include_root and isinstance(root, ast.Name):
                facts.insert(0, (root.id, root))
            elif not facts:
                if isinstance(root, ast.Attribute):
                    facts.append((root.attr, root))
                elif isinstance(root, ast.Name):
                    facts.append((root.id, root))
            return facts

        def _emit_role(kind: str, edge_kind: str, expression: ast.AST,
                       *, include_root: bool = False) -> None:
            for name, fact_node in _role_names(expression, include_root=include_root):
                line = getattr(fact_node, "lineno", getattr(expression, "lineno", 1))
                _edge(edge_kind, owner, name, None, fact_node, EXTRACTED, 1.0)
                _entity(
                    kind, name, f"{owner}::{kind}::{name}::{line}", fact_node,
                )

        for decorator in getattr(node, "decorator_list", ()):
            _emit_role("decorator", "decorates", decorator, include_root=True)

        annotations: list[ast.AST] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                annotations.append(node.returns)
            args = node.args
            annotations.extend(
                arg.annotation
                for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)
                if arg.annotation is not None
            )
            if args.vararg and args.vararg.annotation:
                annotations.append(args.vararg.annotation)
            if args.kwarg and args.kwarg.annotation:
                annotations.append(args.kwarg.annotation)
        elif isinstance(node, ast.AnnAssign):
            annotations.append(node.annotation)

        for annotation in annotations:
            _emit_role("annotation", "annotates", annotation)

        for child in ast.iter_child_nodes(node):
            _semantic_roles(child, owner)

    _semantic_roles(tree, module_qualname)

    for child in ast.walk(tree):
        if isinstance(child, ast.ClassDef):
            qualname = node_qualnames.get(child)
            if qualname is None:
                continue
            for base in child.bases:
                base_name = ast.unparse(base)
                if base_name:
                    _edge(
                        "inherits", qualname, base_name, bound_qualnames.get(base_name), child,
                        EXTRACTED if base_name in bound_names else AMBIGUOUS,
                        1.0 if base_name in bound_names else 0.5,
                    )

    unique_entities = {entity.qualname: entity for entity in entities}
    unique_edges = {
        (
            edge.kind,
            edge.src_qualname,
            edge.dst_name,
            edge.dst_qualname,
            edge.line,
            edge.source_col,
            edge.receiver_name,
        ): edge
        for edge in edges
    }
    return FileExtraction(
        file_path=rel, language="python", status="ok", source_hash=source_hash,
        entities=tuple(unique_entities[key] for key in sorted(unique_entities)),
        edges=tuple(unique_edges[key] for key in sorted(
            unique_edges,
            key=lambda item: (
                item[0], item[1], item[2], item[3] or "", item[4], item[5], item[6]
            ),
        )),
    )


def _extract_calls(
    scope_node: ast.AST,
    owner_qualname: str,
    edges: list[Edge],
    rel: str,
    source_hash: str,
    build_revision: str,
    bound_names: set[str],
    bound_qualnames: dict[str, str],
    class_owner: str | None = None,
    import_targets: dict[str, str] | None = None,
    instance_types_by_line: dict[int, dict[str, str]] | None = None,
    shadowed_names_by_line: dict[int, set[str]] | None = None,
    exact_member_destinations: dict[ast.Attribute, str] | None = None,
    exact_direct_destinations: dict[ast.Name, str] | None = None,
    shadowed_direct_calls: set[ast.Name] | None = None,
) -> None:
    """Record direct calls, resolving members only when receiver identity is proven."""

    import_targets = import_targets or {}
    instance_types_by_line = instance_types_by_line or {}
    shadowed_names_by_line = shadowed_names_by_line or {}
    exact_member_destinations = exact_member_destinations or {}
    exact_direct_destinations = exact_direct_destinations or {}
    shadowed_direct_calls = shadowed_direct_calls or set()
    lexical_import_names = {
        alias.asname or alias.name.split(".")[0]
        for statement in _walk_lexical_scope(scope_node)
        if isinstance(statement, (ast.Import, ast.ImportFrom))
        for alias in statement.names
    }
    for node in _walk_lexical_scope(scope_node):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        dst_qualname: str | None = None
        if isinstance(func, ast.Name):
            dst_name = func.id
            dst_qualname = exact_direct_destinations.get(func)
            if (
                dst_qualname is None
                and func not in shadowed_direct_calls
                and dst_name not in lexical_import_names
            ):
                dst_qualname = bound_qualnames.get(dst_name)
            exact = dst_qualname is not None
            label = EXTRACTED if exact else AMBIGUOUS
            confidence = 1.0 if exact else 0.4
        elif isinstance(func, ast.Attribute):
            dst_name = func.attr
            receiver = func.value
            dst_qualname = exact_member_destinations.get(func)
            if dst_qualname is None and isinstance(receiver, ast.Name):
                instance_type = instance_types_by_line.get(node.lineno, {}).get(receiver.id)
                if instance_type:
                    dst_qualname = f"{instance_type}.{dst_name}"
            label = EXTRACTED if dst_qualname else INFERRED
            confidence = 1.0 if dst_qualname else 0.6
        else:
            continue
        edges.append(Edge(
            kind="calls", src_qualname=owner_qualname, dst_name=dst_name,
            dst_qualname=dst_qualname, file_path=rel, line=node.lineno,
            evidence_label=label, extractor=EXTRACTOR_ID, confidence=confidence,
            source_hash=source_hash, build_revision=build_revision,
            source_col=int(getattr(func, "col_offset", -1)),
            receiver_name=(
                func.value.id
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                else ""
            ),
        ))


__all__ = [
    "AMBIGUOUS",
    "CPP_EXTENSIONS",
    "CPP_LEXICAL_EXTRACTOR_ID",
    "EDGE_KINDS",
    "ENTITY_KINDS",
    "EXTRACTED",
    "EXTRACTOR_ID",
    "FILE_EVIDENCE",
    "FILE_EVIDENCE_EXTRACTOR_ID",
    "INFERRED",
    "PHP_EXTENSIONS",
    "PHP_LEXICAL_EXTRACTOR_ID",
    "POLYGLOT_LEXICAL_EXTRACTOR_ID",
    "POLYGLOT_LEXICAL_LANGUAGES",
    "Edge",
    "Entity",
    "FileExtraction",
    "extract_file",
    "sha256_bytes",
]
