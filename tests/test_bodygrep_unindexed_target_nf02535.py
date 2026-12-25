"""NF-2026-02535: bodygrep on an on-disk but unindexed target is never "complete"."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as worker_tools
from aiworkhub.repository_state import bootstrap_repository

LITERAL = "needle_literal_nf02535"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "field"
    root.mkdir()
    bootstrap_repository(root, repo_name="field")
    (root / "scripts").mkdir()
    (root / "scripts" / "tool.py").write_text("def cmd_run():\n    return 1\n", encoding="utf-8")
    # Excluded suffixes (.txt, .log): on disk, holding the literal, never indexed.
    (root / "notes.txt").write_text(f"plain notes {LITERAL}\n", encoding="utf-8")
    (root / "logs").mkdir()
    (root / "logs" / "a.txt").write_text(f"{LITERAL}\n", encoding="utf-8")
    (root / "logs" / "b.log").write_text(f"{LITERAL}\n", encoding="utf-8")
    sg.build_index(root, incremental=False)
    return root


def _assert_unsupported(page: dict) -> None:
    assert page["result_state"] == "unsupported_target"
    assert page["result_state"] != "complete"
    assert page["files_scanned"] == 0
    assert page["matches"] == []
    assert page["next_cursor"] is None
    assert page["scan_truncated"] is False


def test_excluded_file_target_is_searched_from_disk(repo):
    # NF-2026-03170: a NAMED excluded file is searched under the normal caps and reply
    # shape (it was unsupported_target); only the repository-wide scan leaves it out.
    page = sg.bodygrep_query(repo, LITERAL, target="notes.txt")

    assert page["result_state"] == "complete"
    assert page["target_scope"] == "not_indexed"
    assert page["files_scanned"] == 1
    assert [(m["file_path"], m["line_start"]) for m in page["matches"]] == [("notes.txt", 1)]
    assert page["next_cursor"] is None
    assert "fallback" not in page
    unscoped = sg.bodygrep_query(repo, LITERAL)
    assert "target_scope" not in unscoped
    assert all(m["file_path"] != "notes.txt" for m in unscoped["matches"])
    # The file-mode reason for the same path is unchanged.
    assert sg.file_query(repo, "notes.txt")["reason"] == "excluded_by_policy"


def test_directory_target_with_only_excluded_files_is_searched(repo):
    # NF-2026-03170: naming the folder searches it from disk (it was unsupported_target).
    page = sg.bodygrep_query(repo, LITERAL, target="logs")

    assert page["result_state"] == "complete"
    assert page["target_scope"] == "not_indexed"
    assert page["files_scanned"] == 2
    assert sorted((m["file_path"], m["line_start"]) for m in page["matches"]) == [
        ("logs/a.txt", 1), ("logs/b.log", 1),
    ]
    assert page["next_cursor"] is None
    assert page["target"] == "logs"


def test_on_disk_indexable_file_not_yet_indexed_is_unsupported(repo):
    (repo / "scripts" / "fresh.py").write_text(f"# {LITERAL}\n", encoding="utf-8")

    page = sg.bodygrep_query(repo, LITERAL, target="scripts/fresh.py")

    _assert_unsupported(page)
    assert page["reason"] == "not_yet_indexed"
    assert page["exists_on_disk"] is True
    file_mode = sg.file_query(repo, "scripts/fresh.py")
    assert file_mode["reason"] == "not_yet_indexed"
    assert "bounded Read" in page["fallback"]


def test_page_level_state_is_not_rewritten_by_continuation(repo):
    # NF-2026-03170: a named excluded file is searched, and the continuation wrapper keeps
    # the page's own marker; the unsupported page stays unsupported (fresh.py below).
    page = sg._bodygrep_query_page(repo, LITERAL, target="notes.txt")
    assert [m["file_path"] for m in page["matches"]] == ["notes.txt"]
    assert page["target_scope"] == "not_indexed"
    through = sg.bodygrep_query(repo, LITERAL, target="notes.txt")
    assert through["result_state"] == "complete"
    assert through["target_scope"] == "not_indexed"
    assert through["pages_scanned"] == 1
    json.dumps(through)
    (repo / "scripts" / "fresh.py").write_text(f"# {LITERAL}\n", encoding="utf-8")
    unsupported = sg.bodygrep_query(repo, LITERAL, target="scripts/fresh.py")
    assert unsupported["result_state"] == "unsupported_target"
    assert unsupported["pages_scanned"] == 1
    assert "target_scope" not in unsupported


def test_indexed_target_with_zero_hits_still_complete(repo):
    page = sg.bodygrep_query(repo, "absent_literal_zzz_nf02535", target="scripts/tool.py")

    assert page["result_state"] == "complete"
    assert page["files_scanned"] == 1
    assert page["matches"] == []
    assert "fallback" not in page


def test_indexed_directory_with_zero_hits_still_complete(repo):
    page = sg.bodygrep_query(repo, "absent_literal_zzz_nf02535", target="scripts")

    assert page["result_state"] == "complete"
    assert page["files_scanned"] == 1


def test_nonexistent_target_still_raises_target_not_found(repo):
    with pytest.raises(sg.SourceGraphError, match="target_not_found:nope/missing.txt"):
        sg.bodygrep_query(repo, LITERAL, target="nope/missing.txt")


def _stub_engine(hit_targets: set[str], seen: list[str | None]) -> SimpleNamespace:
    def bodygrep_query(repo_root, query, budget, *, target=None, match_kind="literal", **_):
        seen.append(target)
        if target in hit_targets:
            return {"matches": [{"file_path": "src/x.py", "line_start": 1}]}
        return {"matches": [], "result_state": "unsupported_target"}

    return SimpleNamespace(
        SourceGraphError=sg.SourceGraphError,
        _query_tokens=lambda text: text.split(),
        bodygrep_query=bodygrep_query,
    )


def _cascade(engine, *, targets, primary_payload):
    return worker_tools._source_graph_zero_hit_fallback(
        SimpleNamespace(source_graph_targets=targets),
        engine, Path("."),
        mode="bodygrep", query="two words", scope="notes.txt", budget=8,
        unscoped_payload={}, primary_payload=primary_payload,
    )


def test_cascade_control_still_falls_back_without_an_unsupported_primary():
    # The stub engine really can produce fallback hits: the next tests are not vacuous.
    seen: list[str | None] = []
    result = _cascade(
        _stub_engine({"notes.txt"}, seen), targets=(), primary_payload={"matches": []},
    )
    assert result is not None
    assert result[1].startswith("bodygrep_")


def test_cascade_treats_unsupported_primary_page_as_terminal():
    seen: list[str | None] = []
    primary = {"matches": [], "result_state": "unsupported_target"}

    result = _cascade(_stub_engine({"src"}, seen), targets=("src",), primary_payload=primary)

    assert result is None
    assert seen == []  # no token or declared-target scan ran at all


def test_cascade_unsupported_requested_scope_is_not_masked_by_declared_targets():
    seen: list[str | None] = []

    result = _cascade(_stub_engine({"src"}, seen), targets=("src",), primary_payload=None)

    assert result is None
    assert seen == ["notes.txt"]  # the unsupported requested scope ended the cascade


def test_directory_walk_is_bounded_by_visited_entries(repo, monkeypatch):
    # Empty directories count too: a file-free tree must not be walked whole.
    helper = sg.sgbodygrepmiss
    for index in range(20):
        (repo / "hollow" / f"d{index:02d}").mkdir(parents=True)
    steps: list[str] = []
    real_walk = helper.os.walk

    def counting_walk(top, *args, **kwargs):
        for step in real_walk(top, *args, **kwargs):
            steps.append(step[0])
            yield step

    monkeypatch.setattr(helper, "_BODYGREP_DIRECTORY_MISS_SAMPLE", 5)
    monkeypatch.setattr(helper.os, "walk", counting_walk)
    fields = helper._directory_miss_fields(repo, "hollow")

    assert fields["reason"] == "no_indexed_files_under_target"
    assert len([step for step in steps if "hollow" in step]) == 5


def test_target_outside_the_repository_is_never_walked(repo):
    (repo.parent / "outside").mkdir()
    (repo.parent / "outside" / "secret.txt").write_text(LITERAL, encoding="utf-8")

    fields = sg.sgbodygrepmiss._unsupported_target_fields(repo, "../outside")

    assert fields["reason"] == "target_outside_repository"
    assert "files_sampled" not in fields
    assert "inside the repository" in fields["fallback"]


def test_other_target_kind_still_names_a_fallback(repo):
    fields = sg.sgbodygrepmiss._unsupported_target_fields(repo, "neither-file-nor-dir")

    assert fields["reason"] == "unsupported_target_kind"
    assert "bounded Read" in fields["fallback"]
