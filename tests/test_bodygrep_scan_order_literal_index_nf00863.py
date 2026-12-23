"""NF-2026-00863: one unscoped bodygrep call is complete -- code first, artifacts
last, and a persistent digest-keyed literal index that skips files which
provably cannot hold the literal (fail closed: never a false zero).
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph as sg  # noqa: E402
from aiworkhub import source_graph_literal_index as sgli  # noqa: E402
from aiworkhub.repository_state import bootstrap_repository  # noqa: E402

_TERM = "nf00863onlyinsrcliteral"


@pytest.fixture(autouse=True)
def _fresh_cache():
    sg._bodygrep_cache_clear()
    yield
    sg._bodygrep_cache_clear()


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    # NF-2026-02555: a file whose mtime is inside the racy-stat window is never
    # pruned or cached on its stat alone; these fixtures model settled files.
    settled = time.time_ns() - 3600 * 1_000_000_000
    os.utime(path, ns=(settled, settled))


def _new_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    bootstrap_repository(repo, repo_name=name)
    return repo


def _indexed_paths(repo: Path) -> list[str]:
    with closing(sqlite3.connect(str(sg.resolve_db_path(repo)))) as conn:
        return sorted(str(row[0]) for row in conn.execute("SELECT file_path FROM files"))


def _discard_index(repo: Path) -> Path:
    index_db = sg.bodygrep_literal_index_path(repo)
    for suffix in ("", "-wal", "-shm"):
        Path(str(index_db) + suffix).unlink(missing_ok=True)
    return index_db


# ---------------------------------------------------------------------------
# Scan order
# ---------------------------------------------------------------------------

def test_rank_orders_code_tests_docs_config_other_artifacts() -> None:
    ordered = [
        "src/app.py",
        "tests/test_app.py",
        "docs/guide.md",
        "config/settings.yaml",
        "LICENSE",
        "aaa_artifacts/out.jsonl",
    ]
    ranks = [sg._bodygrep_scan_tier(path) for path in ordered]
    assert ranks == sorted(ranks) and len(set(ranks)) == len(ranks)
    # Build output, generated trees and data under fixture dirs rank last too.
    artifact = sg.BODYGREP_ARTIFACT_RANK
    for path in (
        "bin/Debug/App.xml", "obj/x.cs", "dist/bundle.js", "node_modules/a/i.js",
        "build/gen.py", "pkg/fixtures/sample.json", "reports/run.csv",
    ):
        assert sg._bodygrep_scan_tier(path) >= artifact, path
    # Vendored code stays after every first-party non-artifact class.
    assert sg._bodygrep_scan_tier("third_party/lib/x.c") > sg._bodygrep_scan_tier("LICENSE")
    # Code inside a fixtures dir keeps its class; a test-named file is a test.
    assert sg._bodygrep_scan_tier("tests/fixtures/helper.py") == sg.BODYGREP_CLASS_TESTS
    assert sg._bodygrep_scan_tier("src/pkg/widget_test.go") == sg.BODYGREP_CLASS_TESTS


_RANKED_FILES = (
    "src/app.py",
    "src/util.py",
    "tests/test_app.py",
    "README.md",
    "docs/guide.md",
    "config/settings.yaml",
    "aaa_artifacts/out.jsonl",
    "pkg/fixtures/sample.json",
)


def _ranked_repo(tmp_path: Path) -> Path:
    repo = _new_repo(tmp_path, "ranked")
    for path in _RANKED_FILES:
        if path.endswith(".jsonl"):
            text = f'{{"a": "{_TERM}"}}\n{{"b": "{_TERM}"}}\n'
        elif path.endswith(".json"):
            text = f'{{\n  "a": "{_TERM}",\n  "b": "{_TERM}"\n}}\n'
        elif path.endswith(".yaml"):
            text = f"a: {_TERM}\nb: {_TERM}\n"
        elif path.endswith(".md"):
            text = f"# {_TERM}\n\n{_TERM}\n"
        else:
            text = f"A = '{_TERM}'\nB = '{_TERM}'\n"
        _write(repo / path, text)
    sg.build_index(repo, incremental=False)
    return repo


def test_cursor_pages_the_ranked_order_without_skipping_or_duplicating(tmp_path: Path) -> None:
    repo = _ranked_repo(tmp_path)
    assert set(_RANKED_FILES) <= set(_indexed_paths(repo))

    rows: list[tuple[str, int]] = []
    cursor: str | None = None
    for _ in range(64):
        page = sg._bodygrep_query_page(repo, _TERM, 1, cursor=cursor)
        rows.extend((row["file_path"], row["line_start"]) for row in page["matches"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert cursor is None, "paging did not finish"

    assert len(rows) == len(set(rows)), "a row was returned twice"
    files_in_order = list(dict.fromkeys(path for path, _ in rows))
    assert files_in_order == list(_RANKED_FILES)
    # Every file holds the literal on exactly two lines, and each is returned once.
    assert len(rows) == 2 * len(_RANKED_FILES)

    # One call returns the same rows in the same ranked order.
    sg._bodygrep_cache_clear()
    whole = sg.bodygrep_query(repo, _TERM, budget=64)
    assert [(row["file_path"], row["line_start"]) for row in whole["matches"]] == rows
    assert whole["result_state"] == "complete"


# ---------------------------------------------------------------------------
# One unscoped call on a large tree whose artifacts sort before src/
# ---------------------------------------------------------------------------

_BULK_ARTIFACTS = 2960
_SRC_FILES = 40
_HIT_FILE = f"src/core_{_SRC_FILES - 1:03d}.py"


def _large_repo(tmp_path: Path) -> Path:
    repo = _new_repo(tmp_path, "large")
    filler = "<item>artifact filler</item>\n"
    for index in range(_BULK_ARTIFACTS):
        _write(repo / "aaa_artifacts" / f"build_{index:04d}.xml", "<r>\n" + filler * 4 + "</r>\n")
    # Large, repetitive data artifacts that also sort before src/.
    for index in range(4):
        _write(
            repo / "aaa_artifacts" / f"dump_{index}.jsonl",
            '{"kind": "filler", "value": "artifact"}\n' * 20000,
        )
    _write(repo / "bin" / "Debug" / "App.xml", "<doc>" + filler * 64 + "</doc>\n")
    for index in range(_SRC_FILES):
        text = f"def core_{index}():\n    return {index}\n"
        if index == _SRC_FILES - 1:
            text += f"VALUE = {_TERM!r}\n"
        _write(repo / "src" / f"core_{index:03d}.py", text)
    sg.build_index(repo, incremental=False)
    return repo


def test_one_unscoped_call_on_a_large_artifact_heavy_tree_is_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One test, one build: indexing ~3000 files dominates this module's runtime.
    repo = _large_repo(tmp_path)
    indexed = _indexed_paths(repo)
    assert len(indexed) >= 3000
    artifacts = [path for path in indexed if path.startswith("aaa_artifacts/")]
    assert len(artifacts) == _BULK_ARTIFACTS + 4
    default_file_cap = max(64, min(4000, 64 * 32))
    # A path-ordered walk at the default budget would stop inside the artifacts.
    assert sorted(indexed).index(_HIT_FILE) > default_file_cap

    # With the literal index: one call at the default budget, complete.
    result = sg.bodygrep_query(repo, _TERM)
    assert [row["file_path"] for row in result["matches"]] == [_HIT_FILE]
    assert result["result_state"] == "complete"
    assert result["scan_truncated"] is False
    assert result["next_cursor"] is None
    assert result["literal_index"] == sgli.STATUS_USED
    assert result["literal_index_pruned"] >= _BULK_ARTIFACTS
    assert result["pages_scanned"] == 1

    # A genuinely absent literal is a complete zero, not a capped one.
    absent = sg.bodygrep_query(repo, "nf00863nosuchliteralanywhere")
    assert absent["matches"] == []
    assert absent["result_state"] == "complete"

    # Without the index, code is scanned first: a 64-file cap (budget 1), far
    # below the artifacts sorting first, still returns the src/ hit on page one.
    monkeypatch.setattr(sg, "BODYGREP_LITERAL_INDEX_ENABLED", False)
    sg._bodygrep_cache_clear()
    page = sg._bodygrep_query_page(repo, _TERM, 1)
    assert [row["file_path"] for row in page["matches"]] == [_HIT_FILE]
    assert page["literal_index"] == sgli.STATUS_DISABLED
    assert page["files_scanned"] == _SRC_FILES

    # ...and the default budget without the index names its truncation honestly.
    sg._bodygrep_cache_clear()
    monkeypatch.setattr(sg, "BODYGREP_EXTRA_PAGES", 0)
    capped = sg.bodygrep_query(repo, _TERM)
    assert [row["file_path"] for row in capped["matches"]] == [_HIT_FILE]
    assert capped["result_state"] == "incomplete"
    assert capped["next_cursor"]


# ---------------------------------------------------------------------------
# Incremental, digest-keyed refresh
# ---------------------------------------------------------------------------

_OLD = "nf00863oldliteral"
_NEW = "nf00863replacementliteralvalue"


def _small_repo(tmp_path: Path) -> Path:
    repo = _new_repo(tmp_path, "small")
    for index in range(6):
        text = f"def probe_{index}():\n    return {index}\n"
        if index == 2:
            text += f"MARK = {_OLD!r}\n"
        _write(repo / "src" / f"m_{index}.py", text)
    sg.build_index(repo, incremental=False)
    return repo


def test_changed_file_is_the_only_one_reindexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _small_repo(tmp_path)
    index_db = sg.bodygrep_literal_index_path(repo)
    before = {path: digest for path, digest, _ in sgli.dump_rows(index_db)}
    assert "src/m_2.py" in before

    changed = repo / "src" / "m_2.py"
    changed.write_text(
        changed.read_text(encoding="utf-8").replace(_OLD, _NEW), encoding="utf-8",
    )

    # Before any refresh the stale row proves nothing about the changed file:
    # it is read, so the new literal is found (fail closed).
    stale = sg.bodygrep_query(repo, _NEW)
    assert [row["file_path"] for row in stale["matches"]] == ["src/m_2.py"]

    report = sg.refresh_bodygrep_literal_index(repo)
    assert report.reindexed == ("src/m_2.py",)
    after = {path: digest for path, digest, _ in sgli.dump_rows(index_db)}
    assert after["src/m_2.py"] != before["src/m_2.py"]
    assert {p: d for p, d in after.items() if p != "src/m_2.py"} == {
        p: d for p, d in before.items() if p != "src/m_2.py"
    }

    sg._bodygrep_cache_clear()
    found = sg.bodygrep_query(repo, _NEW)
    assert [row["file_path"] for row in found["matches"]] == ["src/m_2.py"]
    assert found["literal_index"] == sgli.STATUS_USED
    assert found["literal_index_pruned"] >= 5
    assert found["result_state"] == "complete"

    gone = sg.bodygrep_query(repo, _OLD)
    assert gone["matches"] == []
    assert gone["result_state"] == "complete"

    # Same bytes rewritten: at most a restamp, never a re-index.
    same = repo / "src" / "m_4.py"
    same.write_bytes(same.read_bytes())
    again = sg.refresh_bodygrep_literal_index(repo)
    assert again.reindexed == ()

    # In production the refresh runs after every build: an incremental build
    # after one more edit re-indexes only that file (the sidecar survives the
    # staged publish of the graph database).
    recorded: list[sgli.RefreshReport] = []
    real_refresh = sg.refresh_bodygrep_literal_index

    def recording_refresh(root: Path) -> sgli.RefreshReport:
        report = real_refresh(root)
        recorded.append(report)
        return report

    monkeypatch.setattr(sg, "refresh_bodygrep_literal_index", recording_refresh)
    changed.write_text(
        changed.read_text(encoding="utf-8") + "EXTRA = 1\n", encoding="utf-8",
    )
    sg.build_index(repo)
    assert [report.reindexed for report in recorded] == [("src/m_2.py",)]


def test_parallel_refresh_writes_the_same_rows_as_sequential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _small_repo(tmp_path)
    index_db = sg.bodygrep_literal_index_path(repo)
    sequential = sgli.dump_rows(index_db)
    assert sequential

    _discard_index(repo)
    monkeypatch.setattr(sgli, "PARALLEL_MIN_FILES", 1)
    monkeypatch.setattr(sgli, "worker_count", lambda: 2)
    report = sg.refresh_bodygrep_literal_index(repo)
    # The pool ran, or the fallback is named -- never a silent sequential run.
    assert report.parallelism == "process_pool:2" or report.parallelism.startswith(
        "sequential_fallback:"
    ), report.parallelism
    assert sgli.dump_rows(index_db) == sequential


def test_vocabulary_probe_is_sound_for_casefolded_unicode() -> None:
    words = sgli.vocabulary("Grüße an STRASSE und KKelvin\n".encode("utf-8"))
    for needle in ("grüße", "STRASSE", "kkelvin", "an strasse"):
        folded = needle.casefold()
        assert all(run in words for run in sgli.needle_runs(folded)), needle
    assert not all(run in words for run in sgli.needle_runs("absentword"))
    # Undecodable bytes hold no runs: the scan skips such a file as well.
    assert sgli.vocabulary(b"\xff\xfe\x00bad") == b""


# ---------------------------------------------------------------------------
# Missing or corrupt index: full-scan fallback, never a false zero
# ---------------------------------------------------------------------------

def _late_hit_repo(tmp_path: Path) -> Path:
    repo = _new_repo(tmp_path, "fallback")
    for index in range(300):
        _write(repo / "pkg" / f"f_{index:03d}.py", f"def f_{index}():\n    return {index}\n")
    _write(repo / "zz_late" / "hit.py", f"VALUE = {_TERM!r}\n")
    sg.build_index(repo, incremental=False)
    return repo


def test_missing_or_corrupt_index_falls_back_to_the_full_scan(tmp_path: Path) -> None:
    repo = _late_hit_repo(tmp_path)
    warm = sg.bodygrep_query(repo, _TERM, budget=8)
    assert warm["literal_index"] == sgli.STATUS_USED
    assert [row["file_path"] for row in warm["matches"]] == ["zz_late/hit.py"]

    index_db = _discard_index(repo)
    sg._bodygrep_cache_clear()
    # Budget 64 (a 2048-file cap) covers all 301 files in one full-scan page, so
    # the fallback is checked without the time-bounded page continuation.
    missing = sg.bodygrep_query(repo, _TERM, budget=64)
    assert missing["literal_index"] == sgli.STATUS_MISSING
    assert missing["literal_index_pruned"] == 0
    assert missing["files_scanned"] >= 301
    assert [row["file_path"] for row in missing["matches"]] == ["zz_late/hit.py"]

    index_db.write_bytes(b"this is not a sqlite database at all\n" * 64)
    sg._bodygrep_cache_clear()
    corrupt = sg.bodygrep_query(repo, _TERM, budget=64)
    assert corrupt["literal_index"] == sgli.STATUS_CORRUPT
    assert corrupt["literal_index_pruned"] == 0
    assert [row["file_path"] for row in corrupt["matches"]] == ["zz_late/hit.py"]

    # A capped zero over a corrupt index is still named incomplete, never complete.
    sg._bodygrep_cache_clear()
    capped = sg._bodygrep_query_page(repo, "nf00863nosuchliteral", 1)
    assert capped["matches"] == [] and capped["scan_truncated"] is True
    assert capped["next_cursor"]

    # The next refresh discards the corrupt file and rebuilds it.
    report = sg.refresh_bodygrep_literal_index(repo)
    assert report.status == "rebuilt_after_corruption"
    sg._bodygrep_cache_clear()
    rebuilt = sg.bodygrep_query(repo, _TERM, budget=8)
    assert rebuilt["literal_index"] == sgli.STATUS_USED
    assert [row["file_path"] for row in rebuilt["matches"]] == ["zz_late/hit.py"]
