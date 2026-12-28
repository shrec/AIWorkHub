"""NF-2026-03107: a source file in a legacy encoding is indexed, not dropped.

One Windows-1251 or Latin-1 byte used to make a whole PHP/C++/SQL/CMake/polyglot
file ``decode_error_fail_closed``. Newlines are ASCII, so the file is decoded
with replacement characters and keeps its entities and line numbers. Python
follows PEP 263, and a file that is not text (a NUL byte) still fails closed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_ast as sgast
from aiworkhub.repository_state import bootstrap_repository

BUILD = "legacy-test"
CYR = "\u043a\u043e\u043c\u043c\u0435\u043d\u0442"  # a Cyrillic word

PHP_REL = "src/legacy.php"
PHP_LINES = [
    "<?php",                                           # 1
    f"// {CYR}",                                        # 2
    "function legacy_fn($a) {",                        # 3
    f'    $s = "{CYR}";',                               # 4
    "    return $a;",                                  # 5
    "}",                                               # 6
]
PHP_RAW = ("\n".join(PHP_LINES) + "\n").encode("cp1251")

CPP_REL = "src/legacy.cpp"
CPP_RAW = (
    b"// caf\xe9 comment\n"
    b"int legacy_helper(int x) {\n"
    b'    const char *s = "na\xefve";\n'
    b"    return x + 1;\n"
    b"}\n"
)


def _ascii_twin(raw: bytes) -> bytes:
    return bytes(b if b < 0x80 else 0x3F for b in raw)


def _extract(root: Path, rel: str, raw: bytes) -> sgast.FileExtraction:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return sgast.extract_file(root, target, build_revision=BUILD)


def _shape(extraction: sgast.FileExtraction) -> list[tuple[str, str, int, int]]:
    return sorted(
        (e.kind, e.qualname, e.line_start, e.line_end) for e in extraction.entities
    )


def _same_as_ascii(tmp_path: Path, rel: str, raw: bytes) -> sgast.FileExtraction:
    legacy = _extract(tmp_path / "legacy", rel, raw)
    twin = _extract(tmp_path / "ascii", rel, _ascii_twin(raw))
    assert twin.status == "ok"
    assert legacy.status == "ok"
    assert twin.entities
    assert _shape(legacy) == _shape(twin)
    return legacy


def test_php_cp1251_matches_ascii_twin(tmp_path: Path) -> None:
    legacy = _same_as_ascii(tmp_path, PHP_REL, PHP_RAW)

    assert ("function", "src/legacy.php::legacy_fn", 3, 6) in _shape(legacy)


def test_cpp_latin1_matches_ascii_twin(tmp_path: Path) -> None:
    legacy = _same_as_ascii(tmp_path, CPP_REL, CPP_RAW)

    assert any(e.name == "legacy_helper" and (e.line_start, e.line_end) == (2, 5)
               for e in legacy.entities)


def test_sql_cmake_and_go_with_latin1_comment_are_extracted(tmp_path: Path) -> None:
    sql = _same_as_ascii(tmp_path, "db/s.sql", b"-- caf\xe9\nCREATE TABLE t (a int);\n")
    cmake = _same_as_ascii(
        tmp_path, "CMakeLists.txt", b"# caf\xe9\nadd_library(core core.cpp)\n",
    )
    go = _same_as_ascii(
        tmp_path, "app/main.go",
        b"package main\n// caf\xe9\nfunc Legacy() int {\n\treturn 1\n}\n",
    )

    assert {e.name for e in sql.entities} >= {"t"}
    assert cmake.language == "cmake"
    assert go.language == "go"


def test_python_needs_a_valid_pep263_cookie(tmp_path: Path) -> None:
    body = b"def f():\n    return '\xe9'\n"
    cookie = _extract(
        tmp_path / "a", "m.py", b"# -*- coding: latin-1 -*-\n" + body,
    )
    no_cookie = _extract(tmp_path / "b", "m.py", b"# caf\xe9\n" + body)
    wrong_cookie = _extract(
        tmp_path / "c", "m.py", b"# coding: no-such-codec\n" + body,
    )
    utf8_cookie = _extract(
        tmp_path / "d", "m.py", b"# coding: utf-8\n" + body,
    )

    assert cookie.status == "ok"
    assert ("function", "m.py.f", 2, 3) in _shape(cookie)
    for refused in (no_cookie, wrong_cookie, utf8_cookie):
        assert refused.status == "decode_error_fail_closed"
        assert not refused.entities


@pytest.mark.parametrize(("rel", "raw"), [
    (PHP_REL, "<?php\nfunction f() {}\n".encode("utf-16")),
    (CPP_REL, b"int f() {}\n\xe9\x00\n"),
    ("db/s.sql", "CREATE TABLE t (a int);\n".encode("utf-16")),
    ("app/main.go", b"package main\n// \xe9\x00\n"),
    ("m.py", b"# coding: latin-1\nx = '\xe9\x00'\n"),
])
def test_undecodable_content_with_nul_fails_closed(
    tmp_path: Path, rel: str, raw: bytes,
) -> None:
    extraction = _extract(tmp_path, rel, raw)

    assert extraction.status == "decode_error_fail_closed"
    assert not extraction.entities


def test_utf8_takes_the_strict_path_with_identical_result(tmp_path: Path) -> None:
    raw = f"<?php\n// {CYR}\nfunction legacy_fn($a) {{\n    return $a;\n}}\n".encode()
    extraction = _extract(tmp_path, PHP_REL, raw)

    assert sgast.decode_source_text(raw) == raw.decode("utf-8")
    assert extraction.status == "ok"
    assert ("function", "src/legacy.php::legacy_fn", 3, 5) in _shape(extraction)


def _write_repo(root: Path) -> None:
    root.mkdir(parents=True)
    bootstrap_repository(root, repo_name="legacy_encoding_nf03107")
    for rel, raw in ((PHP_REL, PHP_RAW), (CPP_REL, CPP_RAW)):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        # Settled long ago, as real files are: the literal index then answers for
        # them. A file younger than its racy window is always read, which hid that
        # the index stored these two without their words (NF-2026-03307).
        os.utime(target, (1_700_000_000, 1_700_000_000))


def _rows(root: Path, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@pytest.fixture
def one_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sg, "_source_graph_extract_workers", lambda *a, **k: 1)


def test_end_to_end_modes_serve_legacy_files(
    tmp_path: Path, one_process: None,
) -> None:
    root = tmp_path / "repo"
    _write_repo(root)
    sg.build_index(root, incremental=False)

    statuses = {
        row["file_path"]: row["status"]
        for row in _rows(root, "SELECT file_path, status FROM files")
        if row["file_path"] in (PHP_REL, CPP_REL)
    }
    assert statuses == {PHP_REL: "ok", CPP_REL: "ok"}

    (php,) = sg.body_query(root, "legacy_fn")["matches"]
    assert php["freshness"]["state"] == "fresh"
    assert (php["line_start"], php["line_end"]) == (3, 6)
    assert php["source"].splitlines()[0] == "function legacy_fn($a) {"
    assert php["source"].splitlines()[-1] == "}"
    assert len(php["source"].splitlines()) == 4

    (cpp,) = sg.function_query(root, "legacy_helper")["matches"]
    assert (cpp["line_start"], cpp["line_end"]) == (2, 5)
    assert cpp["source"].splitlines()[0] == "int legacy_helper(int x) {"
    assert "return x + 1;" in cpp["source"]

    window = sg.file_query(root, PHP_REL, line_range=(3, 6))
    preview = window["contexts"][0]["source_preview"]
    assert "function legacy_fn($a) {" in preview.splitlines()
    assert window["contexts"][0]["source_preview_line_start"] <= 3

    # The C++ file holds "return" too; only the second term proves it absent there.
    for term, line, pruned in (("return $a;", 5, 0), (r"re:legacy_fn\(\$\w\)", 3, 1)):
        reply = sg.bodygrep_query(root, term)
        hits = reply["matches"]
        assert [(m["file_path"], m["line_start"]) for m in hits] == [(PHP_REL, line)], reply
        assert (reply["literal_index"], reply["literal_index_pruned"]) == ("used", pruned)


def test_decode_error_row_is_retried_without_build_revision_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, one_process: None,
) -> None:
    root = tmp_path / "repo"
    _write_repo(root)
    with monkeypatch.context() as old:
        old.setattr(sgast, "decode_source_text", lambda raw: raw.decode("utf-8"))
        sg.build_index(root, incremental=False)
    sql = "SELECT status, source_hash, build_revision FROM files WHERE file_path=?"
    (before,) = _rows(root, sql, (PHP_REL,))
    assert before["status"] == "decode_error_fail_closed"
    assert not _rows(root, "SELECT 1 FROM entities WHERE file_path=?", (PHP_REL,))

    sg.build_index(root, incremental=True)  # same bytes, same BUILD_REVISION

    (after,) = _rows(root, sql, (PHP_REL,))
    assert after["status"] == "ok"
    assert after["source_hash"] == before["source_hash"]
    assert after["build_revision"] == before["build_revision"] == sg.BUILD_REVISION
    assert _rows(
        root, "SELECT 1 FROM entities WHERE file_path=? AND name='legacy_fn'",
        (PHP_REL,),
    )
