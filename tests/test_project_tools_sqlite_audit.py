"""Read-only SQLite audit project tools: sqlite_index_audit and sqlite_explain."""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from aiworkhub import project_tools
from aiworkhub import tool_recipes as tr

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
PEEK = TOOLS / "sqlite_peek.py"
AUDIT = TOOLS / "sqlite_index_audit.py"
EXPLAIN = TOOLS / "sqlite_explain.py"

SCHEMA = (
    "CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, c INTEGER, d INTEGER, code TEXT UNIQUE, e TEXT)",
    "CREATE TABLE other (x INTEGER)",
    # prefix-redundant: ix_a is a strict prefix of ix_ab
    "CREATE INDEX ix_a ON t(a)",
    "CREATE INDEX ix_ab ON t(a, b)",
    # duplicate pair
    "CREATE INDEX ix_d1 ON t(d)",
    "CREATE INDEX ix_d2 ON t(d)",
    # unique indexes enforce a constraint and are never prefix-redundant
    "CREATE UNIQUE INDEX ux_b ON t(b)",
    "CREATE INDEX ix_bc ON t(b, c)",
    "CREATE INDEX ix_code_c ON t(code, c)",
    # ix_c/ix_c_part share a column list (a duplicate group); a partial index never covers a prefix
    "CREATE INDEX ix_c ON t(c)",
    "CREATE INDEX ix_c_part ON t(c) WHERE c > 0",
    "CREATE INDEX ix_ca_part ON t(c, a) WHERE a > 0",
    # same column, different order or collation: neither duplicates nor prefixes
    "CREATE INDEX ix_e ON t(e)",
    "CREATE INDEX ix_e_desc ON t(e DESC)",
    "CREATE INDEX ix_e_nocase ON t(e COLLATE NOCASE)",
)

PEEK_REFUSED = (
    "DELETE FROM t",
    "DROP TABLE t",
    "WITH x AS (SELECT 1) INSERT INTO t (a) VALUES (99)",
    "SELECT 1; DELETE FROM t",
    "PRAGMA user_version = 5",
)


def _database(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        conn.executemany(
            "INSERT INTO t (a, b, c, d, code) VALUES (?, ?, ?, ?, ?)",
            [(i % 5, i, i % 3, i % 4, f"k{i}") for i in range(20)],
        )
        conn.executemany("INSERT INTO other VALUES (?)", [(i,) for i in range(7)])
        conn.commit()
    return path


def _snapshot(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(directory.iterdir())
    }


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _json(*args: str) -> dict:
    result = _run(*args)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"_tool_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _token(token) -> str:
    return token.text if hasattr(token, "text") else f"${token.param}"


def test_index_audit_reports_tables_indexes_duplicates_and_prefixes(tmp_path):
    db = _database(tmp_path / "audit.db")
    before = _snapshot(tmp_path)

    report = _json(str(AUDIT), str(db))

    assert _snapshot(tmp_path) == before
    assert report["tables"] == [{"name": "other", "rows": 7}, {"name": "t", "rows": 20}]
    assert report["tables_truncated"] is False
    assert report["indexes"]["other"] == []
    by_name = {entry["name"]: entry for entry in report["indexes"]["t"]}
    assert [entry["name"] for entry in report["indexes"]["t"]] == sorted(by_name)
    assert set(by_name) == {
        "ix_a",
        "ix_ab",
        "ix_bc",
        "ix_c",
        "ix_c_part",
        "ix_ca_part",
        "ix_code_c",
        "ix_d1",
        "ix_d2",
        "ix_e",
        "ix_e_desc",
        "ix_e_nocase",
        "sqlite_autoindex_t_1",
        "ux_b",
    }
    assert by_name["ix_ab"] == {
        "name": "ix_ab",
        "columns": ["a", "b"],
        "unique": False,
        "partial": False,
        "origin": "c",
    }
    assert by_name["sqlite_autoindex_t_1"] == {
        "name": "sqlite_autoindex_t_1",
        "columns": ["code"],
        "unique": True,
        "partial": False,
        "origin": "u",
    }
    assert by_name["ux_b"]["unique"] is True and by_name["ux_b"]["origin"] == "c"
    assert by_name["ix_ca_part"]["columns"] == ["c", "a"]
    assert by_name["ix_ca_part"]["partial"] is True

    assert report["duplicate_groups"] == [
        {"table": "t", "columns": ["c"], "indexes": ["ix_c", "ix_c_part"]},
        {"table": "t", "columns": ["d"], "indexes": ["ix_d1", "ix_d2"]},
    ]
    assert report["prefix_redundant"] == [
        {"table": "t", "index": "ix_a", "columns": ["a"], "covered_by": ["ix_ab"]}
    ]
    # Same column, different DESC flag or collation: neither duplicate nor prefix.
    ordered = {"ix_e", "ix_e_desc", "ix_e_nocase"}
    assert by_name["ix_e_desc"]["columns"] == ["e"] and by_name["ix_e_nocase"]["columns"] == ["e"]
    assert not any(ordered & set(group["indexes"]) for group in report["duplicate_groups"])
    assert not any(
        entry["index"] in ordered or ordered & set(entry["covered_by"])
        for entry in report["prefix_redundant"]
    )
    assert report["has_stat1"] is False

    with closing(sqlite3.connect(db)) as conn:
        conn.execute("ANALYZE")
        conn.commit()
    analyzed = _json(str(AUDIT), str(db))
    assert analyzed["has_stat1"] is True
    assert [table["name"] for table in analyzed["tables"]] == ["other", "t"]


def test_index_audit_refusals_are_json_with_a_named_cause(tmp_path):
    missing = _run(str(AUDIT), str(tmp_path / "absent.db"))
    assert missing.returncode == 1
    assert json.loads(missing.stdout)["error"] == "unreadable"

    usage = _run(str(AUDIT))
    assert usage.returncode == 2
    assert json.loads(usage.stdout)["error"] == "usage"

    garbage = tmp_path / "garbage.db"
    garbage.write_bytes(b"not a database at all, just some bytes" * 4)
    broken = _run(str(AUDIT), str(garbage))
    assert broken.returncode == 1
    assert json.loads(broken.stdout)["error"] == "sqlite_error"


def test_explain_tells_scan_from_search_and_times_one_capped_execution(tmp_path):
    db = _database(tmp_path / "explain.db")
    before = _snapshot(tmp_path)

    search = _json(str(EXPLAIN), str(db), "SELECT * FROM t WHERE a = 3")
    assert search["full_scan"] == []
    assert any(row["detail"].startswith("SEARCH ") for row in search["plan"])
    assert all(set(row) == {"id", "parent", "detail"} for row in search["plan"])
    assert search["rows_fetched"] == 4 and search["rows_truncated"] is False
    assert isinstance(search["elapsed_ms"], float) and search["elapsed_ms"] >= 0

    scan = _json(str(EXPLAIN), str(db), "SELECT * FROM other WHERE x = 3;")
    assert len(scan["full_scan"]) == 1
    assert scan["full_scan"][0].startswith("SCAN ") and "other" in scan["full_scan"][0]
    assert scan["sql"] == "SELECT * FROM other WHERE x = 3"
    assert scan["rows_fetched"] == 1

    capped = _json(
        str(EXPLAIN),
        str(db),
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 1500) "
        "SELECT i FROM n",
    )
    assert capped["rows_fetched"] == 1000 and capped["rows_truncated"] is True

    assert _snapshot(tmp_path) == before


def test_explain_full_scan_rule_ignores_index_scans():
    explain = _load(EXPLAIN)
    assert explain.full_scans(
        [
            "SCAN t",
            "SCAN TABLE index_log",
            "SCAN t USING INDEX ix_a",
            "SCAN t USING COVERING INDEX ix_ab",
            "SEARCH t USING INDEX ix_a (a=?)",
        ]
    ) == ["SCAN t", "SCAN TABLE index_log"]


def test_explain_refuses_writes_and_never_changes_the_database(tmp_path):
    db = _database(tmp_path / "refuse.db")
    before = _snapshot(tmp_path)

    for statement in (*PEEK_REFUSED, "EXPLAIN SELECT 1", "ATTACH DATABASE 'x.db' AS x"):
        result = _run(str(EXPLAIN), str(db), statement)
        assert result.returncode == 2, (statement, result.stdout, result.stderr)
        assert json.loads(result.stdout)["error"] == "refused", statement

    usage = _run(str(EXPLAIN), str(db))
    assert usage.returncode == 2 and json.loads(usage.stdout)["error"] == "usage"
    missing = _run(str(EXPLAIN), str(tmp_path / "absent.db"), "SELECT 1")
    assert missing.returncode == 1 and json.loads(missing.stdout)["error"] == "unreadable"

    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "absent.db").exists()
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 20


def test_explain_applies_the_sqlite_peek_statement_rule():
    peek, explain = _load(PEEK), _load(EXPLAIN)
    assert explain._READ_ONLY_RE.pattern == peek._READ_ONLY_RE.pattern
    assert explain._READ_ONLY_RE.flags == peek._READ_ONLY_RE.flags
    assert explain._ALLOWED_ACTIONS == peek._ALLOWED_ACTIONS


def test_tools_are_standalone_stdlib_scripts():
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for path in (AUDIT, EXPLAIN):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module, path
                modules.add(node.module.split(".")[0])
        assert modules <= allowed, (path, modules - allowed)
        assert "?mode=ro" in path.read_text(encoding="utf-8")


def test_project_tools_scan_registers_both_tools_with_declared_params():
    recipes, refused = project_tools.scan(REPO)
    by_id = {recipe.id: recipe for recipe in recipes}

    assert "tools/sqlite_index_audit.py" not in refused
    assert "tools/sqlite_explain.py" not in refused
    audit = by_id["project.sqlite_index_audit"]
    explain = by_id["project.sqlite_explain"]
    assert [(p.name, p.type) for p in audit.parameters] == [("db", tr.ParamType.PATH)]
    assert [(p.name, p.type) for p in explain.parameters] == [
        ("db", tr.ParamType.PATH),
        ("sql", tr.ParamType.STR),
    ]
    assert [_token(t) for t in audit.argv] == ["python", "tools/sqlite_index_audit.py", "$db"]
    assert [_token(t) for t in explain.argv] == [
        "python",
        "tools/sqlite_explain.py",
        "$db",
        "$sql",
    ]
    paths = project_tools.library_paths(REPO)
    assert "tools/sqlite_index_audit.py" in paths and "tools/sqlite_explain.py" in paths


def test_index_audit_survives_a_table_whose_count_fails(tmp_path):
    db = tmp_path / "ghost.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE real (x INTEGER)")
        conn.execute("INSERT INTO real VALUES (1)")
        conn.commit()
        conn.execute("PRAGMA writable_schema = ON")
        conn.execute(
            "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) "
            "VALUES ('table', 'ghost', 'ghost', 0, "
            "'CREATE VIRTUAL TABLE ghost USING aiworkhub_no_such_module(x)')"
        )
        conn.commit()
    before = _snapshot(tmp_path)

    report = _json(str(AUDIT), str(db))

    assert _snapshot(tmp_path) == before
    ghost, real = report["tables"]
    assert ghost["name"] == "ghost" and ghost["rows"] is None
    assert isinstance(ghost["error"], str) and ghost["error"]
    assert real == {"name": "real", "rows": 1}
    assert report["indexes"]["ghost"] == []


def test_explain_bindings_error_is_not_a_refusal(tmp_path):
    db = _database(tmp_path / "bind.db")

    result = _run(str(EXPLAIN), str(db), "SELECT * FROM t WHERE a = ?")

    payload = json.loads(result.stdout)
    assert payload["error"] != "refused", payload
    assert payload["error"] == "sqlite_error" and result.returncode == 1, payload
