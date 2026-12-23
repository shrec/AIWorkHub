"""NF-2026-03116: C-family extractors stay linear and exact on comment-heavy files.

``_mask_c_family_non_code`` leaves whitespace runs where comments were. Two
defects followed: the C++ function pattern backtracked over those runs, and
every ``(?m)^\\s*`` pattern started its match on the first blank or masked
comment line above a declaration (wrong ``line_start`` and signature).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aiworkhub import source_graph_ast as sga

BUILD_REVISION = "nf03116"


def _extract(tmp_path: Path, name: str, text: str) -> sga.FileExtraction:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8", newline="\n")
    return sga.extract_file(tmp_path, path, build_revision=BUILD_REVISION)


def _entity(extraction: sga.FileExtraction, kind: str, name: str) -> sga.Entity:
    rows = [row for row in extraction.entities if row.kind == kind and row.name == name]
    assert len(rows) == 1, [(row.kind, row.name) for row in extraction.entities]
    return rows[0]


@pytest.mark.wall_clock_bound
def test_cpp_long_masked_comment_runs_extract_quickly(tmp_path: Path) -> None:
    from conftest import wall_clock_scale

    comments = "// CHECK: call void\n" * 400
    text = "int a\n" + comments + "b\n" + comments + "= 1;\nint main() {\n}\n"

    started = time.perf_counter()
    extraction = _extract(tmp_path, "heavy.cpp", text)
    elapsed = time.perf_counter() - started

    assert elapsed < 2.0 * wall_clock_scale()
    main = _entity(extraction, "function", "main")
    assert (main.line_start, main.line_end) == (804, 805)


def test_go_function_under_comment_lines_keeps_line_and_signature(tmp_path: Path) -> None:
    text = "package a\n" + "// note\n" * 500 + "func F() {\n}\n"

    extraction = _extract(tmp_path, "a.go", text)

    function = _entity(extraction, "function", "F")
    assert function.line_start == 502
    assert function.signature.startswith("func F()")
    assert "note" not in function.signature
    assert "//" not in function.signature


def test_cpp_include_and_typescript_function_report_their_own_line(tmp_path: Path) -> None:
    cpp = _extract(tmp_path, "inc.cpp", "int a;\n\n\n#include <x>\n")
    include = _entity(cpp, "import", "x")
    assert include.line_start == 4

    ts = _extract(tmp_path, "f.ts", "const a = 1;\n\n\nfunction F() {\n}\n")
    function = _entity(ts, "function", "F")
    assert function.line_start == 4


def test_cpp_method_with_block_comments_between_tokens(tmp_path: Path) -> None:
    text = (
        "struct Widget {\n"
        "    int /* a */ run /* b */ ( /* c */ int x ) /* d */ {\n"
        "        helper(x);\n"
        "    }\n"
        "};\n"
    )

    extraction = _extract(tmp_path, "widget.cpp", text)

    method = _entity(extraction, "method", "run")
    assert method.qualname.endswith("Widget::run")
    assert (method.line_start, method.line_end) == (2, 4)
    defines = [
        edge for edge in extraction.edges
        if edge.kind == "defines" and edge.dst_qualname == method.qualname
    ]
    assert len(defines) == 1
    assert defines[0].src_qualname != extraction.file_path
    calls = [
        edge for edge in extraction.edges
        if edge.kind == "calls" and edge.src_qualname == method.qualname
    ]
    assert [(edge.dst_name, edge.line) for edge in calls] == [("helper", 3)]


def test_collapse_whitespace_maps_every_visible_character_back() -> None:
    text = "   a  b\t\n c    d \n\n"

    collapsed, original_offset = sga._collapse_whitespace(text)

    assert len(collapsed) < len(text)
    assert "".join(collapsed.split()) == "".join(text.split())
    assert not any(
        left.isspace() and right.isspace()
        for left, right in zip(collapsed, collapsed[1:])
    )
    visible = [index for index, char in enumerate(collapsed) if not char.isspace()]
    assert len(visible) == 4
    for index in visible:
        assert text[original_offset(index)] == collapsed[index]
