"""NF-2026-02502: ``deny_read`` globs keep Source Graph away from tracked secrets.

``.aiworkhub/config/source_graph.json`` may list ``deny_read`` globs for
tracked files no agent may open (a blind-gold evaluation set). Every Source
Graph read path consults one predicate before it opens a file: bodygrep skips
and counts, file and body modes refuse by rule name, and indexing never stores
a denied body. An empty or missing list changes nothing.
"""

from __future__ import annotations

import builtins
import json
import os
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

LITERAL = "NF02502_BLIND_GOLD_LITERAL"
CONTROL = "NF02502_CONTROL_LITERAL"
GOLD = "secret/gold.jsonl"
STALE = "secret/stale_gold.py"
RULE = "secret/**"
APP = "src/app.py"


class SecretRead(BaseException):
    """Raised by the tripwire; BaseException so no ``except OSError`` can swallow it."""


def _write_policy(root: Path, deny_read: list[str] | None) -> None:
    payload: dict[str, object] = {
        "schema_id": sg.POLICY_SCHEMA_ID,
        "revision": 1,
        "exclude_dirs": [],
        "exclude_globs": [],
        "disabled_languages": [],
    }
    if deny_read is not None:
        payload["deny_read"] = deny_read
    config = sg.ignore_config_path(root)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _make_repo(
    tmp_path: Path, *, deny_read: list[str] | None, policy_before_index: bool = True,
) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    bootstrap_repository(root, repo_name="deny_read")
    files = {
        GOLD: f'{{"answer": "{LITERAL}"}}\n',
        STALE: f"GOLD = '{LITERAL}'\n",
        APP: f"def app():\n    return '{CONTROL}'\n",
    }
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    if policy_before_index:
        _write_policy(root, deny_read)
    sg.build_index(root, incremental=False)
    if not policy_before_index:
        _write_policy(root, deny_read)
    return root


def _install_tripwire(monkeypatch, marker: str) -> list[str]:
    """Make every file-open primitive raise for a path ending in ``marker``."""

    tripped: list[str] = []

    def guard(target) -> None:
        try:
            text = os.fspath(target)
        except TypeError:
            return
        if isinstance(text, bytes):
            text = os.fsdecode(text)
        if str(text).replace("\\", "/").endswith(marker):
            tripped.append(str(text))
            raise SecretRead(str(text))

    real_open = builtins.open
    real_os_open = os.open
    real_path_open = Path.open
    real_read_bytes = Path.read_bytes
    real_read_text = Path.read_text

    def fake_open(file, *args, **kwargs):
        guard(file)
        return real_open(file, *args, **kwargs)

    def fake_os_open(path, *args, **kwargs):
        guard(path)
        return real_os_open(path, *args, **kwargs)

    def fake_path_open(self, *args, **kwargs):
        guard(self)
        return real_path_open(self, *args, **kwargs)

    def fake_read_bytes(self):
        guard(self)
        return real_read_bytes(self)

    def fake_read_text(self, *args, **kwargs):
        guard(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(os, "open", fake_os_open)
    monkeypatch.setattr(Path, "open", fake_path_open)
    monkeypatch.setattr(Path, "read_bytes", fake_read_bytes)
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    return tripped


def test_unscoped_bodygrep_skips_denied_path_and_counts_it(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])

    page = sg.bodygrep_query(root, LITERAL)
    assert page["matches"] == []
    assert page["result_state"] == "complete"
    assert page["denied_paths_skipped"] >= 1
    # The reply echoes the query term, but never a denied path or its content.
    assert "secret/" not in json.dumps(page)
    assert '"answer"' not in json.dumps(page)

    control = sg.bodygrep_query(root, CONTROL)
    assert [row["file_path"] for row in control["matches"]] == [APP]
    assert control["denied_paths_skipped"] >= 1


def test_denied_path_is_never_indexed(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])

    indexed = {path.relative_to(root).as_posix() for path in sg.iter_source_files(root)}
    assert APP in indexed
    assert not {GOLD, STALE} & indexed


def test_file_and_body_modes_refuse_denied_target_naming_rule(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])
    expected = f"source_graph_deny_read:{RULE}"

    for target in (GOLD, f"{GOLD}:1-1", f"./{GOLD}", str(root / GOLD)):
        with pytest.raises(sg.SourceGraphError, match=expected.replace("*", r"\*")):
            sg.file_query(root, target)
    with pytest.raises(sg.SourceGraphError, match=expected.replace("*", r"\*")):
        sg.file_query(root, GOLD, line_range=(1, 1))

    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        with pytest.raises(sg.SourceGraphError, match=expected.replace("*", r"\*")):
            sg.body_matches(conn, root, "answer", 1, GOLD)
    finally:
        conn.close()
    with pytest.raises(sg.SourceGraphError, match=expected.replace("*", r"\*")):
        sg.bodygrep_query(root, LITERAL, target=GOLD)


def test_denied_file_is_never_opened_by_bodygrep_file_or_slice(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=[RULE])
    tripped = _install_tripwire(monkeypatch, GOLD)

    page = sg.bodygrep_query(root, LITERAL)
    assert page["matches"] == [] and page["denied_paths_skipped"] >= 1
    with pytest.raises(sg.SourceGraphError):
        sg.file_query(root, GOLD)
    with pytest.raises(sg.SourceGraphError):
        sg.file_query(root, f"{GOLD}:1-2")
    with pytest.raises(sg.SourceGraphError):
        sg.file_query(root, GOLD, line_range=(1, 1))
    for mode in ("slice", "focus"):
        payload = sg._query_payload(root, mode, "gold", 8)
        assert LITERAL not in json.dumps(payload)
    assert tripped == []


def test_row_indexed_before_the_deny_list_is_skipped_without_an_open(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=[RULE], policy_before_index=False)
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        stale_rows = conn.execute(
            "SELECT 1 FROM files WHERE file_path=?", (STALE,),
        ).fetchall()
        assert stale_rows, "the pre-policy index must still hold the denied row"
        tripped = _install_tripwire(monkeypatch, STALE)
        # Warm cache or not, a denied row is decided before any stat, cache or open.
        page = sg.bodygrep_query(root, LITERAL)
        assert page["matches"] == []
        assert page["result_state"] == "complete"
        assert page["denied_paths_skipped"] >= 1
        assert sg.body_matches(conn, root, "GOLD", 5)[0] == []
        for mode in ("slice", "focus"):
            payload = sg._query_payload(root, mode, "stale_gold", 8)
            assert LITERAL not in json.dumps(payload)
        with pytest.raises(sg.SourceGraphError):
            sg.file_query(root, STALE)
        assert sg._source_snippet(root, {"file_path": STALE, "line_start": 1, "line_end": 1}) == ""
        assert sg._bounded_file_preview(root, STALE, max_bytes=64) == {}
        assert sg._ranged_file_preview(root, STALE, (1, 1)) == {}
        assert sg._disk_extraction(root, STALE) is None
        assert sg._disk_source_hash(root, STALE) is None
    finally:
        conn.close()
    assert tripped == []


def test_empty_or_missing_deny_read_keeps_results_identical(tmp_path):
    root = _make_repo(tmp_path, deny_read=None)

    def sample() -> dict[str, object]:
        page = sg.bodygrep_query(root, CONTROL)
        page.pop("cache_hits", None)
        page.pop("bytes_scanned", None)
        return page

    missing = sample()
    _write_policy(root, [])
    empty = sample()

    assert "denied_paths_skipped" not in missing
    assert empty == missing
    assert [row["file_path"] for row in empty["matches"]] == [APP]
    assert sg.load_ignore_policy(root).deny_read == ()
    assert "deny_read" not in sg.source_graph_policy_view(root)
    assert sg.file_query(root, APP)["candidate_files"] == [APP]


def test_policy_update_round_trips_deny_read(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])

    sg.update_language_policy(root, language_changes={"python": True}, expected_revision=1)

    assert sg.load_ignore_policy(root).deny_read == (RULE,)
    assert sg.source_graph_policy_view(root)["deny_read"] == [RULE]


def test_invalid_deny_read_fails_closed(tmp_path):
    root = _make_repo(tmp_path, deny_read=None)
    _write_policy(root, ["/etc/passwd"])

    with pytest.raises(sg.SourceGraphError, match="deny_read_must_be_relative"):
        sg.load_ignore_policy(root)
    with pytest.raises(sg.SourceGraphError):
        sg.bodygrep_query(root, CONTROL)
    with pytest.raises(sg.SourceGraphError):
        sg.file_query(root, APP)


def test_is_denied_matches_ancestor_directories_and_leaves_other_paths_alone(tmp_path):
    root = _make_repo(tmp_path, deny_read=["secret/**", "**/*.gold"])

    assert sg.is_denied(root, "secret/gold.jsonl")
    assert sg.is_denied(root, "secret/deep/nested/file.txt")
    assert sg.is_denied(root, "data/answers.gold")
    assert sg.denied_rule(root, "secret/gold.jsonl") == "secret/**"
    assert not sg.is_denied(root, APP)
    assert not sg.is_denied(root, "secretary/notes.txt")


def _is_deny_refusal(exc: BaseException) -> bool:
    return f"{sg.DENY_READ_ERROR_PREFIX}:" in str(exc)


@pytest.mark.parametrize(
    "target",
    ["src/../secret/gold.jsonl", "./src/../secret/gold.jsonl", "src/./../secret/gold.jsonl"],
)
def test_dotdot_target_is_judged_after_normalization(tmp_path, monkeypatch, target):
    root = _make_repo(tmp_path, deny_read=[RULE])
    tripped = _install_tripwire(monkeypatch, GOLD)

    assert sg.denied_rule(root, target) == RULE
    with pytest.raises(sg.SourceGraphError, match=r"source_graph_deny_read:secret/\*\*"):
        sg.file_query(root, target)
    assert sg._bounded_file_preview(root, target, max_bytes=64) == {}
    assert sg._ranged_file_preview(root, target, (1, 1)) == {}
    assert sg._disk_source_hash(root, target) is None
    assert sg._disk_extraction(root, target) is None
    assert sg._source_snippet(root, {"file_path": target, "line_start": 1, "line_end": 1}) == ""
    assert tripped == []


def test_path_outside_the_repository_is_never_readable(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")

    for target in ("../outside.txt", "src/../../outside.txt", str(outside)):
        assert sg.denied_rule(root, target) == sg.DENY_READ_OUTSIDE_ROOT_RULE
        assert sg._bounded_file_preview(root, target, max_bytes=64) == {}
    # An absolute path inside the repository is judged on its real relative path.
    assert sg.denied_rule(root, str(root / GOLD)) == RULE
    assert sg.denied_rule(root, str(root / APP)) is None


def test_symlink_into_the_denied_tree_is_never_followed(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=None)
    alias = "src/alias.py"
    try:
        os.symlink(os.path.join("..", "secret", "stale_gold.py"), root / alias)
    except (OSError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f"os.symlink unavailable: {exc}")
    # Indexed while no deny list existed, then the list is declared.
    sg.build_index(root, incremental=False)
    _write_policy(root, [RULE])

    assert sg.denied_rule(root, alias) == RULE
    indexed = {path.relative_to(root).as_posix() for path in sg.iter_source_files(root)}
    assert alias not in indexed and APP in indexed
    with pytest.raises(sg.SourceGraphError, match=r"source_graph_deny_read:secret/\*\*"):
        sg.file_query(root, alias)
    assert sg._bounded_file_preview(root, alias, max_bytes=256) == {}
    assert sg._ranged_file_preview(root, alias, (1, 1)) == {}
    assert sg._disk_source_hash(root, alias) is None
    page = sg.bodygrep_query(root, LITERAL)
    assert page["matches"] == []
    assert LITERAL not in json.dumps(page).replace(f'"{LITERAL}"', "")
    for mode in ("slice", "focus"):
        assert LITERAL not in json.dumps(sg._query_payload(root, mode, "GOLD", 8))


def test_index_build_skips_symlink_into_denied_tree(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])
    alias = "src/alias.py"
    try:
        os.symlink(os.path.join("..", "secret", "stale_gold.py"), root / alias)
    except (OSError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f"os.symlink unavailable: {exc}")
    sg.build_index(root, incremental=False)

    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        assert conn.execute(
            "SELECT 1 FROM files WHERE file_path=?", (alias,),
        ).fetchone() is None
    finally:
        conn.close()


@pytest.mark.parametrize("pattern", ["./../secret/**", "a/../../x", "..\\x", "\\x", "C:/x"])
def test_deny_read_pattern_must_be_plain_relative(tmp_path, pattern):
    root = tmp_path / "repo"
    root.mkdir()
    _write_policy(root, [pattern])

    with pytest.raises(sg.SourceGraphError, match="deny_read_must_be_relative"):
        sg.load_ignore_policy(root)


_MODE_CALLS = {
    "bundle_explore": lambda root: sg.bundle(root, "explore", "GOLD"),
    "bundle_bugfix": lambda root: sg.bundle(root, "bugfix", "stale_gold GOLD"),
    "bundle_audit": lambda root: sg.bundle(root, "audit", "GOLD"),
    "context_path": lambda root: sg.context_query(root, STALE),
    "context_line": lambda root: sg.context_query(root, f"{STALE}:1"),
    "context_term": lambda root: sg.context_query(root, "GOLD"),
    "focus": lambda root: sg.focus(root, "GOLD"),
    "slice": lambda root: sg.slice_(root, "GOLD"),
    "slice_target": lambda root: sg.slice_(root, "GOLD", target=STALE),
    "bundle_path_query": lambda root: sg.bundle(root, "explore", STALE),
    "focus_path_query": lambda root: sg.focus(root, STALE),
    "slice_path_query": lambda root: sg.slice_(root, STALE),
}


def test_denied_count_is_walked_once_per_query_not_per_cursor_page(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=[RULE])
    for index in range(3):
        extra = root / "src" / f"extra_{index}.py"
        extra.write_text(f"X = '{CONTROL}'\n", encoding="utf-8")
    sg.build_index(root, incremental=False)

    first = sg.bodygrep_query(root, CONTROL, 1)
    assert first["denied_paths_skipped"] >= 1
    assert first.get("next_cursor")

    def no_walk(*_args, **_kwargs):
        raise AssertionError("a continuation page re-walked the tree")

    monkeypatch.setattr(sg, "_count_denied_paths", no_walk)
    second = sg.bodygrep_query(root, CONTROL, 1, cursor=first["next_cursor"])
    assert second["matches"]
    assert "denied_paths_skipped" not in second


@pytest.mark.parametrize("mode", sorted(_MODE_CALLS))
def test_every_mode_keeps_a_pre_policy_denied_row_out_of_the_reply(tmp_path, monkeypatch, mode):
    # The row was indexed before the deny list existed, so only the read paths stand guard.
    root = _make_repo(tmp_path, deny_read=[RULE], policy_before_index=False)
    stale_notes: list[str] = []
    real_notify = sg.notify_stale_read

    def record_notify(repo_root, file_path, *args, **kwargs):
        stale_notes.append(str(file_path))
        return real_notify(repo_root, file_path, *args, **kwargs)

    monkeypatch.setattr(sg, "notify_stale_read", record_notify)
    tripped = _install_tripwire(monkeypatch, STALE)

    try:
        reply = _MODE_CALLS[mode](root)
    except sg.SourceGraphError as exc:
        assert _is_deny_refusal(exc), exc
    else:
        text = json.dumps(reply)
        assert STALE not in text
        assert LITERAL not in text
    assert tripped == []
    assert not [note for note in stale_notes if note.startswith("secret/")]


def test_body_materialize_decides_deny_before_freshness(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=[RULE], policy_before_index=False)
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        row = conn.execute(
            "SELECT * FROM entities WHERE file_path=? LIMIT 1", (STALE,),
        ).fetchone()
        assert row is not None

        def no_freshness(*_args, **_kwargs):
            raise AssertionError("freshness computed for a denied row")

        monkeypatch.setattr(sg, "_file_freshness_state", no_freshness)
        result = sg._body_materialize(conn, root, row)
    finally:
        conn.close()
    assert result["source"] == ""
    assert "indexed_source_hash" not in json.dumps(result)


def test_denied_count_cap_is_reported(tmp_path, monkeypatch):
    root = _make_repo(tmp_path, deny_read=[RULE])

    page = sg.bodygrep_query(root, CONTROL)
    assert page["denied_paths_skipped"] >= 1
    assert "denied_paths_skipped_capped" not in page

    monkeypatch.setattr(sg, "DENY_READ_COUNT_FILE_CAP", 1)
    capped = sg.bodygrep_query(root, CONTROL)
    assert capped["denied_paths_skipped_capped"] is True
    assert sg._count_denied_paths(root, (RULE,))[1] is True


def test_policy_edit_between_calls_is_observed_and_no_module_cache_exists(tmp_path):
    root = _make_repo(tmp_path, deny_read=[RULE])

    assert sg._deny_read_globs(root) == (RULE,)
    assert sg.is_denied(root, GOLD)
    # A same-size edit is seen even when the mtime does not move.
    _write_policy(root, ["secreT/**"])
    assert sg._deny_read_globs(root) == ("secreT/**",)
    _write_policy(root, ["other/**"])
    assert sg._deny_read_globs(root) == ("other/**",)
    assert not sg.is_denied(root, GOLD)
    for name in ("_DENY_READ_CACHE", "_DENY_READ_CACHE_LOCK", "_DENY_READ_CACHE_MAX"):
        assert not hasattr(sg, name), name


_KEPT_EDGE = {"src_qualname": "src/app.py::app", "test_file": "tests/test_app.py", "kind": "calls"}


@pytest.mark.parametrize(
    "row",
    [
        {"src_qualname": "secret/stale_gold.py::GOLD", "kind": "calls"},
        {"dst_qualname": "secret/stale_gold.py::GOLD", "kind": "calls"},
        {"test_file": "secret/test_gold.py", "kind": "testmap"},
        {"test_path": "secret/test_gold.py", "kind": "testmap"},
        {"source_file": "secret/gold.jsonl", "kind": "impact"},
    ],
)
def test_edge_and_testmap_row_under_a_denied_dir_is_dropped(row):
    globs = (RULE,)

    assert sg._drop_denied_rows([row, _KEPT_EDGE], globs) == [_KEPT_EDGE]
    assert sg._deny_scrub_payload({"edges": [row, _KEPT_EDGE]}, globs) == {"edges": [_KEPT_EDGE]}
    assert sg._drop_denied_rows([row], ()) == [row]


def test_file_glob_denies_symbol_rows_of_that_file():
    globs = ("src/secret_mod.py",)
    kept = {"qualname": "src/app.py.app", "file_path": APP}
    rows = [
        {"qualname": "src/secret_mod.py.Gold.answer", "name": "answer"},
        {"qualname": "src/secret_mod.py::Gold::answer~2", "name": "answer"},
        {"src_qualname": APP + ".app", "dst_qualname": "src/secret_mod.py.gold"},
        {"qualname": "src/secret_mod.py:12"},
        kept,
    ]

    assert sg._deny_qualname_rule("src/secret_mod.py.Gold.answer", globs) == globs[0]
    assert sg._deny_qualname_rule("src/secret_mod.py::Gold::answer~2", globs) == globs[0]
    assert sg._deny_qualname_rule("src/secret_mod.pyc.x", globs) is None
    assert sg._drop_denied_rows(rows, globs) == [kept]
    assert sg._deny_scrub_payload({"symbols": rows}, globs) == {"symbols": [kept]}


def test_dict_value_naming_a_denied_path_is_scrubbed():
    globs = (RULE,)
    payload = {
        "target": GOLD,
        "query": "gold",
        "kind": "file",
        "nested": {"hint": "secret/deep/x.py:3-4", "symbol": "secret/x.py::f", "keep": APP},
    }

    assert sg._deny_scrub_payload(payload, globs) == {
        "query": "gold",
        "kind": "file",
        "nested": {"keep": APP},
    }
    assert sg._deny_scrub_payload(payload, ()) is payload


def test_list_items_and_dict_keys_naming_a_denied_symbol_are_scrubbed():
    # Under a FILE glob a symbol qualname in a list or a key is judged as a qualname, not lexically.
    globs = ("src/secret_mod.py",)
    payload = {
        "symbols": ["src/secret_mod.py.Gold.answer", "src/secret_mod.py::gold", APP + ".app"],
        "src/secret_mod.py.Gold": 1,
        APP + ".app": 2,
    }

    assert sg._deny_scrub_payload(payload, globs) == {"symbols": [APP + ".app"], APP + ".app": 2}


def test_real_indexed_qualnames_resolve_to_their_file(tmp_path):
    # Pins the qualname separator to what the indexer actually writes, not a guess.
    root = _make_repo(tmp_path, deny_read=None)
    module = "src/secret_mod.py"
    (root / module).write_text(
        "class Gold:\n    def answer(self):\n        return 1\n\n\ndef gold():\n    return 2\n",
        encoding="utf-8",
    )
    sg.build_index(root, incremental=False)
    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        rows = [
            {"qualname": str(row["qualname"]), "file_path": str(row["file_path"])}
            for row in conn.execute(
                "SELECT qualname, file_path FROM entities WHERE file_path=?", (module,),
            ).fetchall()
            if row["qualname"]
        ]
    finally:
        conn.close()

    assert [row for row in rows if row["qualname"] != module], rows
    assert {sg._deny_qualname_rule(row["qualname"], (module,)) for row in rows} == {module}, rows
    qualname_only = [{"qualname": row["qualname"]} for row in rows]
    assert sg._drop_denied_rows(qualname_only, (module,)) == []
    assert sg._drop_denied_rows(qualname_only, ("src/other.py",)) == qualname_only
