"""NF-2026-02506: SQL DDL becomes table/column/index/trigger/view entities.

SQL used to be file evidence only, so a schema dump was one entity and no
edges. These tests pin the bounded DDL scanner, mysqldump conditional-comment
unwrapping, statement splitting around ``;`` in strings/comments, the trigger
edge to its ON table and the registry capability.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_ast as sgast
from aiworkhub import source_graph_languages as languages
from aiworkhub.repository_state import bootstrap_repository

SQL_REL = "schema/dump.sql"

# 1-based line numbers below are asserted per entity; keep one statement
# boundary per comment so the numbers stay auditable.
DUMP_LINES = [
    "-- MySQL dump 10.13; schema only",                                         # 1
    "/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;",       # 2
    "",                                                                        # 3
    "DROP TABLE IF EXISTS `users`;",                                           # 4
    "CREATE TABLE `users` (",                                                  # 5
    "  `id` int NOT NULL AUTO_INCREMENT,",                                     # 6
    "  `email` varchar(255) NOT NULL DEFAULT 'a;b',",                          # 7
    "  `balance` decimal(10,2) DEFAULT NULL, -- trailing; comment",            # 8
    "  PRIMARY KEY (`id`),",                                                   # 9
    "  UNIQUE KEY `email_uq` (`email`)",                                       # 10
    ") ENGINE=InnoDB;",                                                        # 11
    "",                                                                        # 12
    "/* standalone; block comment */",                                         # 13
    "CREATE TABLE `orders` (",                                                 # 14
    "  `id` int NOT NULL,",                                                    # 15
    "  `user_id` int NOT NULL COMMENT 'owner; see users',",                    # 16
    "  `total` decimal(10,2) NOT NULL,",                                       # 17
    "  PRIMARY KEY (`id`)",                                                    # 18
    ") ENGINE=InnoDB;",                                                        # 19
    "",                                                                        # 20
    "CREATE TABLE `audit_log` (",                                              # 21
    "  `id` int NOT NULL,",                                                    # 22
    "  `note` text",                                                           # 23
    ") ENGINE=InnoDB;",                                                        # 24
    "",                                                                        # 25
    "DELIMITER ;;",                                                            # 26
    "/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ "
    "/*!50003 TRIGGER `orders_audit` AFTER INSERT ON `orders` "
    "FOR EACH ROW BEGIN",                                                      # 27
    "  INSERT INTO audit_log (id, note) VALUES (NEW.id, 'new; order');",       # 28
    "END */;;",                                                                # 29
    "DELIMITER ;",                                                             # 30
]
DUMP = "\n".join(DUMP_LINES) + "\n"


def _extract(tmp_path: Path, text: str, rel: str = SQL_REL) -> sgast.FileExtraction:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return sgast.extract_file(tmp_path, target, build_revision="sql-test")


def _spans(extraction: sgast.FileExtraction, kind: str) -> dict[str, tuple[int, int]]:
    return {
        entity.qualname: (entity.line_start, entity.line_end)
        for entity in extraction.entities if entity.kind == kind
    }


def test_dump_yields_table_column_index_trigger_entities_with_exact_lines(
    tmp_path: Path,
) -> None:
    extraction = _extract(tmp_path, DUMP)

    assert extraction.status == "ok"
    assert extraction.language == "sql"
    assert _spans(extraction, "table") == {
        "users": (5, 11), "orders": (14, 19), "audit_log": (21, 24),
    }
    assert _spans(extraction, "column") == {
        "users.id": (6, 6), "users.email": (7, 7), "users.balance": (8, 8),
        "orders.id": (15, 15), "orders.user_id": (16, 16), "orders.total": (17, 17),
        "audit_log.id": (22, 22), "audit_log.note": (23, 23),
    }
    assert _spans(extraction, "index") == {"users.index.email_uq": (10, 10)}
    assert _spans(extraction, "trigger") == {"orders_audit": (27, 29)}
    assert {entity.extractor for entity in extraction.entities} == {
        sgast.SQL_LEXICAL_EXTRACTOR_ID,
    }
    assert all(entity.evidence_label == sgast.EXTRACTED for entity in extraction.entities)


def test_trigger_has_edge_to_its_on_table(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, DUMP)

    edges = [edge for edge in extraction.edges if edge.src_qualname == "orders_audit"]
    assert len(edges) == 1
    edge = edges[0]
    assert (edge.kind, edge.dst_name, edge.dst_qualname) == ("references", "orders", "orders")
    assert edge.line == 27
    assert edge.evidence_label == sgast.EXTRACTED
    defines = {
        (edge.src_qualname, edge.dst_qualname)
        for edge in extraction.edges if edge.kind == "defines"
    }
    assert ("users", "users.email") in defines
    assert ("users", "users.index.email_uq") in defines


def test_trigger_on_unknown_table_is_inferred_without_target(tmp_path: Path) -> None:
    extraction = _extract(
        tmp_path,
        "CREATE TRIGGER trg BEFORE UPDATE ON ghost FOR EACH ROW SET NEW.a = 1;\n",
    )

    (edge,) = extraction.edges
    assert (edge.kind, edge.src_qualname, edge.dst_name) == ("references", "trg", "ghost")
    assert edge.dst_qualname is None
    assert edge.evidence_label == sgast.INFERRED


def test_semicolons_in_strings_and_comments_do_not_split_statements(
    tmp_path: Path,
) -> None:
    extraction = _extract(tmp_path, (
        "CREATE TABLE a (x text DEFAULT 'p;q'); -- c;d\n"
        "/* e;f */ CREATE TABLE b (\n"
        "  y int COMMENT 'k;l' -- m;n\n"
        ");\n"
    ))

    assert _spans(extraction, "table") == {"a": (1, 1), "b": (2, 4)}
    assert _spans(extraction, "column") == {"a.x": (1, 1), "b.y": (3, 3)}


def test_alter_index_view_and_constraints(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "CREATE TABLE t (\n"
        "  a int\n"
        ");\n"
        "ALTER TABLE t ADD COLUMN b int, ADD KEY k_b (b);\n"
        "CREATE UNIQUE INDEX ux_a ON t (a);\n"
        "CREATE VIEW v AS SELECT a FROM t;\n"
        "ALTER TABLE t ADD CONSTRAINT fk FOREIGN KEY (a) REFERENCES u (id);\n"
    ))

    assert _spans(extraction, "table") == {"t": (1, 3)}
    assert _spans(extraction, "column") == {"t.a": (2, 2), "t.b": (4, 4)}
    assert _spans(extraction, "index") == {
        "t.index.k_b": (4, 4), "t.index.ux_a": (5, 5),
    }
    assert _spans(extraction, "view") == {"v": (6, 6)}
    assert not [e for e in extraction.entities if e.name in {"fk", "u"}]
    refs = [e for e in extraction.edges if e.kind == "references"]
    assert [(e.src_qualname, e.dst_qualname) for e in refs] == [("t.index.ux_a", "t")]


def test_mysqldump_view_wrappers_parse(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "/*!50001 CREATE ALGORITHM=UNDEFINED */\n"
        "/*!50013 DEFINER=`root`@`localhost` SQL SECURITY DEFINER */\n"
        "/*!50001 VIEW `active_users` AS select 1 AS `one` */;\n"
    ))

    assert _spans(extraction, "view") == {"active_users": (1, 3)}


def test_registry_reports_symbol_level_sql_and_keeps_34_families(tmp_path: Path) -> None:
    rows = {row["id"]: row for row in languages.public_registry()}

    # NF-2026-02527 added the 35th family (cmake); the node id keeps "34" because the card validation names it.
    assert len(rows) == 35
    assert rows["sql"]["capability"] == "semantic_lexical"
    assert rows["sql"]["active_capability"] == "semantic_lexical"
    assert sgast.expected_extractor_ids(tmp_path / "x.sql") == frozenset({
        sgast.SQL_LEXICAL_EXTRACTOR_ID,
    })


def test_oversized_sql_keeps_file_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sgast.sql_ddl, "MAX_SQL_BYTES", 16)
    extraction = _extract(tmp_path, "CREATE TABLE t (a int);\n" * 4)

    assert extraction.status == "file_evidence_only"
    assert [entity.kind for entity in extraction.entities] == ["file"]
    assert sgast.expected_extractor_ids(tmp_path / SQL_REL) == frozenset({
        sgast.FILE_EVIDENCE_EXTRACTOR_ID,
    })


def test_non_utf8_sql_is_extracted_with_replacement_characters(tmp_path: Path) -> None:
    target = tmp_path / "bad.sql"
    target.write_bytes(b"CREATE TABLE t (a int); -- \xff\xfe\n")

    extraction = sgast.extract_file(tmp_path, target, build_revision="sql-test")

    assert extraction.status == "ok"
    assert _spans(extraction, "table") == {"t": (1, 1)}


def test_undecodable_sql_with_nul_still_fails_closed(tmp_path: Path) -> None:
    target = tmp_path / "bad.sql"
    target.write_bytes("CREATE TABLE t (a int);\n".encode("utf-16"))

    extraction = sgast.extract_file(tmp_path, target, build_revision="sql-test")

    assert extraction.status == "decode_error_fail_closed"
    assert not extraction.entities


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("sql_ddl_nf02506") / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="sql_ddl_nf02506")
    target = root / SQL_REL
    target.parent.mkdir(parents=True)
    target.write_text(DUMP, encoding="utf-8")
    sg.build_index(root, incremental=False)
    return root


def test_index_persists_ddl_entities_with_line_spans(repo: Path) -> None:
    conn = sg.connect(sg.resolve_db_path(repo), read_only=True)
    try:
        rows = conn.execute(
            "SELECT kind, qualname, line_start, line_end FROM entities "
            "WHERE file_path = ? AND kind IN ('table', 'trigger', 'index')",
            (SQL_REL,),
        ).fetchall()
    finally:
        conn.close()

    assert {
        (row["kind"], row["qualname"], row["line_start"], row["line_end"])
        for row in rows
    } == {
        ("table", "users", 5, 11), ("table", "orders", 14, 19),
        ("table", "audit_log", 21, 24), ("trigger", "orders_audit", 27, 29),
        ("index", "users.index.email_uq", 10, 10),
    }


def test_symbols_mode_lists_ddl_entities(repo: Path) -> None:
    payload = sg.analytics_query(
        repo, "symbols", "users orders audit_log orders_audit email_uq", 64,
        target="schema",
    )

    kinds = {str(row["name"]): str(row["kind"]) for row in payload["symbols"]}
    assert kinds == {
        "users": "table", "orders": "table", "audit_log": "table",
        "orders_audit": "trigger", "email_uq": "index",
    }


def test_body_mode_returns_exactly_the_create_table_statement(repo: Path) -> None:
    payload = sg.body_query(repo, "orders", 16)

    (match,) = payload["matches"]
    assert match["kind"] == "table"
    assert (match["line_start"], match["line_end"]) == (14, 19)
    assert match["source"] == "\n".join(DUMP_LINES[13:19])
    assert match["source"].startswith("CREATE TABLE `orders` (")
    assert match["source"].endswith(") ENGINE=InnoDB;")


def test_tsql_hash_temp_table_is_not_a_comment(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, "CREATE TABLE #tmp (id int);\n")

    assert _spans(extraction, "table") == {"#tmp": (1, 1)}
    assert _spans(extraction, "column") == {"#tmp.id": (1, 1)}


def test_postgres_hash_operator_does_not_swallow_the_semicolon(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "SELECT a #>> '{b}' FROM t; CREATE TABLE u (id int);\n"
    ))

    assert _spans(extraction, "table") == {"u": (1, 1)}


def test_hash_followed_by_whitespace_is_still_a_line_comment(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "# note; CREATE TABLE ghost (id int);\n"
        "CREATE TABLE real_t (id int);\n"
    ))

    assert _spans(extraction, "table") == {"real_t": (2, 2)}


def test_double_dash_without_space_is_a_line_comment(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, "--note\nCREATE TABLE t(a int);\n")

    assert _spans(extraction, "table") == {"t": (2, 2)}
    assert _spans(extraction, "column") == {"t.a": (2, 2)}


def test_double_dash_comment_hides_semicolon_and_apostrophe(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "--it's; CREATE TABLE ghost (id int);\n"
        "CREATE TABLE real_t (id int);\n"
    ))

    assert _spans(extraction, "table") == {"real_t": (2, 2)}


def test_backslash_is_not_an_escape_in_plain_single_quoted_strings(
    tmp_path: Path,
) -> None:
    extraction = _extract(tmp_path, (
        "INSERT INTO x VALUES ('C:\\\\'); CREATE TABLE u(a int);\n"
    ))

    assert _spans(extraction, "table") == {"u": (1, 1)}


def test_backslash_escapes_quote_inside_postgres_e_string(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "INSERT INTO x VALUES (E'it\\'s; ok'); CREATE TABLE u(a int);\n"
    ))

    assert _spans(extraction, "table") == {"u": (1, 1)}


def test_tsql_trigger_order_has_edge_to_its_table(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "CREATE TABLE dbo.t (a int);\n"
        "CREATE TRIGGER trg ON dbo.t AFTER INSERT AS SELECT 1;\n"
    ))

    assert _spans(extraction, "trigger") == {"trg": (2, 2)}
    (edge,) = [e for e in extraction.edges if e.src_qualname == "trg"]
    assert (edge.kind, edge.dst_name, edge.dst_qualname) == ("references", "t", "t")


def test_columns_named_key_or_index_are_columns_not_indexes(tmp_path: Path) -> None:
    extraction = _extract(tmp_path, (
        "CREATE TABLE kv (\n"
        "  key varchar(64) NOT NULL,\n"
        "  index enum('a','b'),\n"
        "  KEY k_key (key)\n"
        ");\n"
    ))

    assert _spans(extraction, "column") == {"kv.key": (2, 2), "kv.index": (3, 3)}
    assert _spans(extraction, "index") == {"kv.index.k_key": (4, 4)}


def test_tsql_database_scoped_trigger_has_no_table_edge(tmp_path: Path) -> None:
    extraction = _extract(
        tmp_path, "CREATE TRIGGER ddl_guard ON DATABASE FOR DROP_TABLE AS PRINT 'no';\n",
    )

    assert _spans(extraction, "trigger") == {"ddl_guard": (1, 1)}
    assert not [e for e in extraction.edges if e.kind == "references"]
