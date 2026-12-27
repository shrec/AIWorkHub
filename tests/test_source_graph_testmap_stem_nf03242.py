"""NF-2026-03242: the module's own test is found in repositories with >1000 test paths."""

from __future__ import annotations

import sqlite3

import pytest

from aiworkhub import source_graph_insights as insights


def _conn(paths: list[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE files (file_path TEXT)")
    conn.execute(
        "CREATE TABLE edges (kind TEXT, dst_qualname TEXT, src_qualname TEXT, "
        "file_path TEXT, dst_name TEXT, line INTEGER, evidence_label TEXT, "
        "confidence REAL)"
    )
    conn.executemany("INSERT INTO files VALUES (?)", [(path,) for path in paths])
    return conn


def _filler(count: int) -> list[str]:
    return [f"tests/test_aaa_{index:05d}.py" for index in range(count)]


def _run(paths: list[str], source: str, limit: int = 50) -> list[dict[str, object]]:
    return insights.test_candidates(_conn(paths), [source], [], limit=limit)


def test_late_alphabet_module_gets_its_exactly_named_test_beyond_1000_paths() -> None:
    paths = [*_filler(1500), "src/zeta_module.py", "tests/test_zeta_module.py"]
    rows = _run(paths, "src/zeta_module.py")
    assert [row["file_path"] for row in rows] == ["tests/test_zeta_module.py"]
    assert rows[0]["reasons"] == ["path_stem_match"]


@pytest.mark.parametrize(
    "name",
    [
        "tests/test_zeta_module.py",
        "tests/zeta_module_test.go",
        "web/zeta_module.test.ts",
        "web/zeta_module.spec.ts",
    ],
)
def test_every_exact_name_form_outranks_a_substring_only_test(name: str) -> None:
    paths = [*_filler(1200), "tests/test_zeta_module_extra_cases.py", name]
    rows = _run(paths, "src/zeta_module.py")
    assert rows[0]["file_path"] == name
    assert {row["file_path"] for row in rows} == {name, "tests/test_zeta_module_extra_cases.py"}
    assert rows[0]["score"] > rows[1]["score"]


def test_underscore_in_stem_is_not_a_wildcard() -> None:
    paths = [*_filler(1200), "tests/test_zetaXmodule.py", "tests/test_zeta_module.py"]
    rows = _run(paths, "src/zeta_module.py")
    assert [row["file_path"] for row in rows] == ["tests/test_zeta_module.py"]


def test_percent_in_stem_is_not_a_wildcard() -> None:
    paths = ["tests/test_ab%cd.py", "tests/test_abXXcd.py"]
    rows = _run(paths, "src/ab%cd.py")
    assert [row["file_path"] for row in rows] == ["tests/test_ab%cd.py"]


def test_result_cap_applies_to_the_returned_rows() -> None:
    paths = [f"tests/test_widget_{index:03d}.py" for index in range(40)]
    paths.append("tests/test_widget.py")
    rows = _run(paths, "src/widget.py", limit=5)
    assert len(rows) == 5
    assert rows[0]["file_path"] == "tests/test_widget.py"


def test_small_repository_candidate_set_matches_the_substring_rule() -> None:
    paths = [
        "tests/test_zeta_module.py",
        "tests/test_zeta_module_more.py",
        "docs/spec_zeta_module.md",
        "tests/test_other.py",
        "tests/test_ze.py",
    ]
    rows = _run(paths, "src/zeta_module.py")
    assert {row["file_path"] for row in rows} == {
        "tests/test_zeta_module.py",
        "tests/test_zeta_module_more.py",
        "docs/spec_zeta_module.md",
    }
