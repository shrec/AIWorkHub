"""NF-2026-02507: configured cross-language rules link PHP, template JSON and SQL.

Fixture: a PHP API method calls ``CallSelect("tpl")``; ``templates/tpl.json``
holds a ``Query`` array with SELECT/REPLACE text; ``schema.sql`` creates the
table. Without ``cross_language_rules`` impact/calls on the table or template
return no cross-language user (the reproduction); with the rules they return
the template (``sql_read``/``sql_write``) and the PHP method
(``call_literal``).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import source_graph_sql as sgsql
from aiworkhub import source_graph_xlang as sgxlang
from aiworkhub.repository_state import bootstrap_repository

PHP = (
    "<?php\n"
    "class TemplateApi\n"
    "{\n"
    "    public function listTemplates()\n"
    "    {\n"
    "        return $this->db->CallSelect(\"tpl\");\n"
    "    }\n"
    "\n"
    "    public function missingTemplate()\n"
    "    {\n"
    "        return $this->db->CallSelect('nope');\n"
    "    }\n"
    "}\n"
)
TEMPLATE = json.dumps({
    "Name": "SELECT * FROM tpl_items",
    "Query": [
        "SELECT id, title FROM `shop`.`Tpl_Items` WHERE id = ?",
        "REPLACE INTO tpl_items (id, title) VALUES (?, ?)",
    ],
}, indent=2) + "\n"
SCHEMA = (
    "CREATE TABLE `tpl_items` (\n"
    "  `id` INT NOT NULL,\n"
    "  `title` VARCHAR(64)\n"
    ");\n"
)
RULES: list[dict[str, Any]] = [
    {
        "kind": "call_literal",
        "languages": ["php"],
        "files": ["api/*.php"],
        "functions": ["CallSelect"],
        "target": "templates/{0}.json",
    },
    {"kind": "sql_in_json", "files": ["templates/*.json"]},
]


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _write_rules(repo: Path, rules: Any) -> None:
    path = sg.ignore_config_path(repo)
    payload: dict[str, Any] = {}
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
    revision = payload.get("revision")
    if payload.get("schema_id") != sg.POLICY_SCHEMA_ID or not isinstance(revision, int) or revision < 1:
        revision = 1
    payload.update(schema_id=sg.POLICY_SCHEMA_ID, revision=revision)
    if rules is None:
        payload.pop("cross_language_rules", None)
    else:
        payload["cross_language_rules"] = rules
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _repo(tmp_path: Path, name: str, rules: Any = RULES) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    bootstrap_repository(repo, repo_name=name)
    _write(repo, "api/Api.php", PHP)
    _write(repo, "templates/tpl.json", TEMPLATE)
    _write(repo, "schema.sql", SCHEMA)
    if rules is not None:
        _write_rules(repo, rules)
    return repo


def _rule_edges(repo: Path) -> list[dict[str, Any]]:
    conn = sg.connect(sg.resolve_db_path(repo), read_only=True)
    try:
        rows = conn.execute(
            "SELECT id, file_path, src_qualname, dst_name, dst_qualname, line, extractor "
            f"FROM edges WHERE extractor IN {sgxlang.extractor_sql_list()} "
            "ORDER BY file_path, line, extractor"
        ).fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _state(repo: Path) -> dict[str, Any] | None:
    conn = sg.connect(sg.resolve_db_path(repo), read_only=True)
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (sgxlang.STATE_META_KEY,),
        ).fetchone()
    finally:
        conn.close()
    return None if row is None else json.loads(row[0])


@pytest.fixture()
def scan_jobs(monkeypatch) -> list[list[str]]:
    """Record the files each rule pass scans (the only rule-file reads)."""

    calls: list[list[str]] = []
    original = sgxlang.run_scan_jobs

    def recording(jobs, **kwargs):
        calls.append([job[1] for job in jobs])
        return original(jobs, **kwargs)

    monkeypatch.setattr(sgxlang, "run_scan_jobs", recording)
    return calls


def _incoming(payload: dict[str, Any]) -> list[dict[str, Any]]:
    return list(payload.get("incoming_calls") or [])


# ---------------------------------------------------------------------------
# reproduction / no-config contract
# ---------------------------------------------------------------------------


def test_without_rules_no_cross_language_users_and_no_rule_reads(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "plain", rules=None)
    sg.build_index(repo, incremental=False)
    table_impact = sg.impact(repo, "tpl_items")
    template_impact = sg.impact(repo, "templates/tpl.json")
    calls = sg.analytics_query(repo, "calls", "tpl_items")
    assert not [e for e in _incoming(table_impact) if e.get("caller_file") == "templates/tpl.json"]
    assert not [e for e in _incoming(template_impact) if e.get("caller_file") == "api/Api.php"]
    assert _incoming(calls) == []
    assert _rule_edges(repo) == []
    assert _state(repo) is None
    assert scan_jobs == []
    for payload in (table_impact, template_impact, calls):
        assert "link_kind" not in json.dumps(payload)


def test_no_matching_rules_keep_impact_and_calls_output_identical(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "same", rules=None)
    sg.build_index(repo, incremental=True)
    before = [
        sg.impact(repo, "tpl_items"),
        sg.impact(repo, "templates/tpl.json"),
        sg.analytics_query(repo, "calls", "listTemplates"),
        sg.analytics_query(repo, "calls", "tpl_items"),
    ]
    assert scan_jobs == []
    _write_rules(repo, [
        {"kind": "sql_in_json", "files": ["elsewhere/*.json"]},
        {
            "kind": "call_literal", "languages": ["php"], "files": ["elsewhere/*.php"],
            "functions": ["CallSelect"], "target": "templates/{0}.json",
        },
    ])
    sg.build_index(repo, incremental=True)
    after = [
        sg.impact(repo, "tpl_items"),
        sg.impact(repo, "templates/tpl.json"),
        sg.analytics_query(repo, "calls", "listTemplates"),
        sg.analytics_query(repo, "calls", "tpl_items"),
    ]
    assert _rule_edges(repo) == []
    assert after == before
    # Removing the rules drops the state again and leaves zero rule edges.
    _write_rules(repo, None)
    sg.build_index(repo, incremental=True)
    assert _state(repo) is None
    assert _rule_edges(repo) == []


# ---------------------------------------------------------------------------
# the linked fixture
# ---------------------------------------------------------------------------


def test_calls_and_impact_on_table_list_template_sql_links(tmp_path):
    repo = _repo(tmp_path, "linked")
    sg.build_index(repo, incremental=False)
    calls = sg.analytics_query(repo, "calls", "tpl_items")
    assert calls["query_symbol"]["resolution"] == "exact_symbol_match"
    callers = {
        (edge["caller_file"], edge["link_kind"]) for edge in _incoming(calls)
    }
    assert callers == {
        ("templates/tpl.json", "sql_read"), ("templates/tpl.json", "sql_write"),
    }
    impact = sg.impact(repo, "tpl_items")
    linked = {
        edge.get("link_kind") for edge in _incoming(impact)
        if edge.get("caller_file") == "templates/tpl.json"
    }
    assert linked == {"sql_read", "sql_write"}


def test_impact_on_template_lists_the_php_method(tmp_path):
    repo = _repo(tmp_path, "template")
    sg.build_index(repo, incremental=False)
    impact = sg.impact(repo, "templates/tpl.json")
    php = [e for e in _incoming(impact) if e.get("caller_file") == "api/Api.php"]
    assert len(php) == 1, impact
    assert php[0]["link_kind"] == "call_literal"
    assert "listTemplates" in php[0]["caller_symbol"]
    assert php[0]["dst_qualname"] == "templates/tpl.json"
    # The missing template never yields an edge, bound or unbound.
    assert not [e for e in _rule_edges(repo) if "nope" in e["dst_name"]]
    assert all(edge["dst_qualname"] for edge in _rule_edges(repo))


def test_rule_edges_are_not_cross_language_degradation(tmp_path):
    repo = _repo(tmp_path, "health")
    sg.build_index(repo, incremental=False)
    db_path = sg.resolve_db_path(repo)
    conn = sg.connect(db_path, read_only=True)
    try:
        scorecard = sg._index_quality_scorecard(conn, db_path, finished_at="t")
    finally:
        conn.close()
    assert "cross_language_edges_present" not in scorecard["degraded_reasons"]
    assert scorecard["edges"]["cross_language"] == 0
    assert scorecard["edges"]["cross_language_rule_links"] == 3
    extractors = sorted(edge["extractor"] for edge in _rule_edges(repo))
    assert extractors == sorted([
        sgxlang.CALL_LITERAL_EXTRACTOR,
        sgxlang.SQL_READ_EXTRACTOR,
        sgxlang.SQL_WRITE_EXTRACTOR,
    ])


def test_ambiguous_table_inserts_no_edge_until_unique_again(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "ambiguous")
    sg.build_index(repo, incremental=True)
    assert {e["extractor"] for e in _rule_edges(repo)} >= {sgxlang.SQL_READ_EXTRACTOR}
    _write(repo, "legacy/schema_copy.sql", SCHEMA)
    sg.build_index(repo, incremental=True)
    edges = _rule_edges(repo)
    assert [e["extractor"] for e in edges] == [sgxlang.CALL_LITERAL_EXTRACTOR]
    (repo / "legacy/schema_copy.sql").unlink()
    sg.build_index(repo, incremental=True)
    assert len(_rule_edges(repo)) == 3


# ---------------------------------------------------------------------------
# incremental behaviour
# ---------------------------------------------------------------------------


def test_changing_one_template_rewrites_only_its_rule_edges(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "incremental")
    sg.build_index(repo, incremental=True)
    before = _rule_edges(repo)
    php_before = [e for e in before if e["file_path"] == "api/Api.php"]
    assert len(php_before) == 1
    scan_jobs.clear()

    _write(repo, "templates/tpl.json", json.dumps({
        "Query": ["UPDATE tpl_items SET title = ? WHERE id = ?"],
    }, indent=2) + "\n")
    sg.build_index(repo, incremental=True)
    assert scan_jobs == [["templates/tpl.json"]]
    after = _rule_edges(repo)
    assert [e for e in after if e["file_path"] == "api/Api.php"] == php_before
    template = [e for e in after if e["file_path"] == "templates/tpl.json"]
    assert [e["extractor"] for e in template] == [sgxlang.SQL_WRITE_EXTRACTOR]
    assert _state(repo)["mode"] == "incremental"

    # The single-file index path runs the same scoped rule pass.
    scan_jobs.clear()
    text = json.dumps({"Query": ["SELECT 1 FROM tpl_items"]}, indent=2) + "\n"
    _write(repo, "templates/tpl.json", text)
    sg.index_file(repo, "templates/tpl.json", hashlib.sha256(text.encode("utf-8")).hexdigest())
    assert scan_jobs == [["templates/tpl.json"]]
    edges = _rule_edges(repo)
    assert [e for e in edges if e["file_path"] == "api/Api.php"] == php_before
    assert [
        e["extractor"] for e in edges if e["file_path"] == "templates/tpl.json"
    ] == [sgxlang.SQL_READ_EXTRACTOR]


def test_unrelated_change_scans_no_rule_file(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "unrelated")
    _write(repo, "py/app.py", "def entry():\n    return 1\n")
    sg.build_index(repo, incremental=True)
    before = _rule_edges(repo)
    scan_jobs.clear()
    _write(repo, "py/app.py", "def entry():\n    return 2\n")
    sg.build_index(repo, incremental=True)
    assert scan_jobs == []
    assert _rule_edges(repo) == before


def test_a_file_the_last_pass_could_not_read_is_retried_without_an_edit(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "retry")
    scan = sgxlang.scan_file

    def locked(job):
        return (job[1], "unreadable", ()) if job[1] == "templates/tpl.json" else scan(job)

    with monkeypatch.context() as patch:
        patch.setattr(sgxlang, "scan_file", locked)
        sg.build_index(repo, incremental=True)
    assert _state(repo)["retry_files"] == ["templates/tpl.json"]
    assert [e["extractor"] for e in _rule_edges(repo)] == [sgxlang.CALL_LITERAL_EXTRACTOR]

    sg.build_index(repo, incremental=True)
    assert len(_rule_edges(repo)) == 3
    assert _state(repo)["retry_files"] == []


def test_a_rule_file_reached_through_a_link_is_never_read(tmp_path):
    outside = tmp_path / "outside"
    _write(outside, "tpl.json", TEMPLATE)
    repo = tmp_path / "linked_dir"
    repo.mkdir()
    link = repo / "templates"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    specs = ((0, sgxlang.RULE_SQL_IN_JSON, ()),)
    assert sgxlang.scan_file((str(repo), "templates/tpl.json", specs)) == (
        "templates/tpl.json", "unsafe_path", (),
    )
    assert sgxlang.scan_file((str(outside), "tpl.json", specs))[1] == "ok"


def test_rule_digest_change_forces_full_recompute(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "digest")
    sg.build_index(repo, incremental=True)
    first = _state(repo)
    assert first is not None and first["mode"] == "full"
    scan_jobs.clear()
    sg.build_index(repo, incremental=True)
    assert scan_jobs == []

    changed_rules = json.loads(json.dumps(RULES))
    changed_rules[0]["functions"] = ["CallSelect", "CallOther"]
    _write_rules(repo, changed_rules)
    sg.build_index(repo, incremental=True)
    assert scan_jobs == [["api/Api.php", "templates/tpl.json"]]
    second = _state(repo)
    assert second["mode"] == "full" and second["digest"] != first["digest"]
    assert len(_rule_edges(repo)) == 3


def test_pool_and_inline_scans_write_identical_edges(tmp_path, monkeypatch):
    inline = _repo(tmp_path, "inline")
    sg.build_index(inline, incremental=False)
    monkeypatch.setattr(sgxlang, "POOL_MIN_FILES", 1)
    pooled = _repo(tmp_path, "pooled")
    sg.build_index(pooled, incremental=False)

    def comparable(repo: Path) -> list[tuple[Any, ...]]:
        return [
            (e["file_path"], e["src_qualname"], e["dst_qualname"], e["line"], e["extractor"])
            for e in _rule_edges(repo)
        ]

    assert comparable(pooled) == comparable(inline)
    assert _state(pooled)["scan"]["backend"] in {
        "process_pool", "sequential", "sequential_fallback",
    }


# ---------------------------------------------------------------------------
# config validation
# ---------------------------------------------------------------------------


def _call_rule(**overrides: Any) -> dict[str, Any]:
    rule = dict(RULES[0])
    rule.update(overrides)
    return rule


@pytest.mark.parametrize("rules", [
    {"kind": "sql_in_json", "files": ["templates/*.json"]},
    [{"kind": "string_pair", "files": ["api/*.php"]}],
    [_call_rule(files=["/abs/*.php"])],
    [_call_rule(files=["../outside/*.php"])],
    [_call_rule(files=["api/../../x.php"])],
    [_call_rule(files=["C:/repo/*.php"])],
    [_call_rule(files=["api\\x.php"])],
    [_call_rule(files="api/*.php")],
    [_call_rule(functions=[1])],
    [_call_rule(functions=["Call.*"])],
    [_call_rule(languages=["no_such_language"])],
    [_call_rule(target="templates/tpl.json")],
    [_call_rule(target="/templates/{0}.json")],
    [_call_rule(target="../{0}.json")],
    [_call_rule(regex="CallSelect\\(")],
    [{"kind": "call_literal", "files": ["api/*.php"]}],
    ["sql_in_json"],
    [{"kind": "sql_in_json", "files": ["t/*.json"]}] * (sgxlang.MAX_RULES + 1),
])
def test_malformed_rules_fail_closed(tmp_path, rules):
    repo = tmp_path / "bad"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="bad")
    _write_rules(repo, rules)
    with pytest.raises(sg.SourceGraphError, match="source_graph_ignore_invalid"):
        sg.load_ignore_policy(repo)


def test_max_rules_is_accepted_and_language_switch_keeps_rules(tmp_path):
    repo = tmp_path / "keep"
    repo.mkdir()
    bootstrap_repository(repo, repo_name="keep")
    many = [{"kind": "sql_in_json", "files": [f"t{index}/*.json"]} for index in range(sgxlang.MAX_RULES)]
    _write_rules(repo, many)
    assert len(sg.load_ignore_policy(repo).cross_language_rules) == sgxlang.MAX_RULES

    _write_rules(repo, RULES)
    policy = sg.load_ignore_policy(repo)
    assert [rule.to_payload() for rule in policy.cross_language_rules] == RULES
    sg.update_language_policy(
        repo, language_changes={"php": True}, expected_revision=policy.revision,
    )
    reloaded = sg.load_ignore_policy(repo)
    assert reloaded.revision == policy.revision + 1
    assert reloaded.cross_language_rules == policy.cross_language_rules
    on_disk = json.loads(sg.ignore_config_path(repo).read_text(encoding="utf-8"))
    assert on_disk["cross_language_rules"] == RULES


# ---------------------------------------------------------------------------
# SQL reference extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("sql", "expected"), [
    ("SELECT a FROM `db`.`Orders` o JOIN items i ON i.id = o.item",
     (("read", "Orders"), ("read", "items"))),
    ("REPLACE INTO tpl (a) VALUES (?)", (("write", "tpl"),)),
    ("SELECT REPLACE(name, 'a', 'b') FROM tpl", (("read", "tpl"),)),
    ("INSERT INTO log (a) VALUES (1) ON DUPLICATE KEY UPDATE a = 2", (("write", "log"),)),
    ("DELETE FROM sessions WHERE id = ?", (("write", "sessions"),)),
    ("UPDATE accounts SET x = 'FROM fake' WHERE id = 1", (("write", "accounts"),)),
    ("SELECT * FROM t FOR UPDATE", (("read", "t"),)),
    ("not sql at all", ()),
])
def test_sql_table_refs(sql, expected):
    assert sgsql.extract_sql_table_refs(sql) == expected


# ---------------------------------------------------------------------------
# review round: same-line links, name collisions, precise widening
# ---------------------------------------------------------------------------


def test_impact_keeps_read_and_write_of_one_minified_template_line(tmp_path):
    repo = _repo(tmp_path, "minified")
    _write(repo, "templates/tpl.json", json.dumps({"Query": [
        "SELECT id FROM tpl_items", "REPLACE INTO tpl_items (id) VALUES (?)",
    ]}))
    sg.build_index(repo, incremental=False)
    impact = sg.impact(repo, "tpl_items")
    kinds = {
        edge.get("link_kind") for edge in _incoming(impact)
        if edge.get("caller_file") == "templates/tpl.json"
    }
    assert kinds == {"sql_read", "sql_write"}


def test_same_named_function_still_wins_without_rules(tmp_path):
    repo = _repo(tmp_path, "collide", rules=None)
    _write(repo, "py/store.py", "def tpl_items():\n    return []\n\n\ndef use():\n    return tpl_items()\n")
    sg.build_index(repo, incremental=False)
    calls = sg.analytics_query(repo, "calls", "tpl_items")
    assert calls["query_symbol"]["resolution"] == "exact_symbol_match"
    assert calls["query_symbol"]["file_path"] == "py/store.py"
    impact = sg.impact(repo, "tpl_items")
    assert impact["query_symbol"]["resolution"] == "exact_symbol_match"
    assert "link_kind" not in json.dumps([calls, impact])


def test_comment_only_schema_edit_scans_no_template(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "schema_comment")
    sg.build_index(repo, incremental=True)
    before = _rule_edges(repo)
    scan_jobs.clear()
    _write(repo, "schema.sql", "-- the template table\n" + SCHEMA)
    sg.build_index(repo, incremental=True)
    assert scan_jobs == []
    assert [
        (e["file_path"], e["dst_qualname"], e["extractor"]) for e in _rule_edges(repo)
    ] == [(e["file_path"], e["dst_qualname"], e["extractor"]) for e in before]


def test_unreferenced_template_scans_alone_and_named_one_binds(tmp_path, scan_jobs):
    repo = _repo(tmp_path, "templates")
    sg.build_index(repo, incremental=True)
    assert _state(repo)["unresolved_targets"] == ["templates/nope.json"]
    scan_jobs.clear()
    _write(repo, "templates/other.json", json.dumps({"Query": ["SELECT 1"]}) + "\n")
    sg.build_index(repo, incremental=True)
    assert scan_jobs == [["templates/other.json"]]

    scan_jobs.clear()
    _write(repo, "templates/nope.json", json.dumps({"Query": ["SELECT 2"]}) + "\n")
    sg.build_index(repo, incremental=True)
    assert scan_jobs == [["api/Api.php", "templates/nope.json"]]
    targets = {
        e["dst_qualname"] for e in _rule_edges(repo)
        if e["extractor"] == sgxlang.CALL_LITERAL_EXTRACTOR
    }
    assert targets == {"templates/tpl.json", "templates/nope.json"}
    assert _state(repo)["unresolved_targets"] == []


def test_remove_file_drops_rule_edges_aimed_at_the_template(tmp_path):
    repo = _repo(tmp_path, "remove")
    sg.build_index(repo, incremental=True)
    assert any(e["dst_qualname"] == "templates/tpl.json" for e in _rule_edges(repo))
    (repo / "templates/tpl.json").unlink()
    sg.remove_file(repo, "templates/tpl.json")
    assert _rule_edges(repo) == []
    assert "templates/tpl.json" in _state(repo)["unresolved_targets"]
