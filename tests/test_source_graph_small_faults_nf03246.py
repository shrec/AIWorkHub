"""NF-2026-03246/03247/03248: three small Source Graph faults.

* leaked ``.build-result.<token>.json`` and ``.build-process.json.<x>.tmp`` files
  are reaped by the same age-gated reaper as the ``..build-result`` tmp files;
* a ``symbols`` answer that is already complete reports ``truncated: false``;
* removing the dead self-method resolver left the Python self-call edges alone.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub.repository_state import bootstrap_repository

MAX_AGE = sg.SOURCE_GRAPH_BUILD_RESULT_TMP_MAX_AGE_SECONDS

LEAKED = (
    ".build-result.0123abcd.json",
    ".build-process.json.9f8e7d.tmp",
    "..build-result.0123abcd.json.77aa.tmp",
)
KEPT_ALWAYS = ("build-process.json", "build-process.lock")


def _touch(directory: Path, names: tuple[str, ...]) -> dict[str, float]:
    mtimes: dict[str, float] = {}
    for name in names:
        path = directory / name
        path.write_text("{}", encoding="utf-8")
        mtimes[name] = path.stat().st_mtime
    return mtimes


def test_reaper_removes_old_leaked_build_files_and_keeps_identity_files(tmp_path: Path) -> None:
    canonical = tmp_path / "source-graph.sqlite"
    mtimes = _touch(tmp_path, LEAKED + KEPT_ALWAYS)

    sg._reap_stale_build_result_tmp(canonical, now=max(mtimes.values()) + MAX_AGE + 10)

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(KEPT_ALWAYS)


def test_reaper_keeps_young_files(tmp_path: Path) -> None:
    canonical = tmp_path / "source-graph.sqlite"
    mtimes = _touch(tmp_path, LEAKED + KEPT_ALWAYS)

    sg._reap_stale_build_result_tmp(canonical, now=max(mtimes.values()) + 1)

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(LEAKED + KEPT_ALWAYS)


def _function_repo(root: Path, count: int) -> Path:
    root.mkdir()
    bootstrap_repository(root, repo_name="small_faults")
    body = "".join(f"def fn_{i:02d}():\n    return {i}\n\n\n" for i in range(count))
    (root / "pkg").mkdir()
    (root / "pkg" / "m.py").write_text(body, encoding="utf-8")
    sg.build_index(root, incremental=False)
    return root


def _page(repo: Path, budget: int, cursor: str | None = None) -> dict:
    return sg.analytics_query(
        repo, "symbols", "NoSuchSymbolAnywhere", budget, target="pkg", cursor=cursor
    )


def test_symbols_result_of_exactly_the_page_size_is_not_truncated(tmp_path: Path) -> None:
    repo = _function_repo(tmp_path / "exact", 6)

    payload = _page(repo, 6)

    assert len(payload["symbols"]) == 6
    assert payload["truncated"] is False
    assert payload["next_cursor"] is None


def test_symbols_one_row_more_than_the_page_truncates_with_a_one_row_page(tmp_path: Path) -> None:
    repo = _function_repo(tmp_path / "plus_one", 7)

    first = _page(repo, 6)
    assert len(first["symbols"]) == 6
    assert first["truncated"] is True
    assert first["next_cursor"]

    second = _page(repo, 6, cursor=first["next_cursor"])
    assert len(second["symbols"]) == 1
    assert second["truncated"] is False
    assert second["next_cursor"] is None
    seen = {row["name"] for row in first["symbols"]} | {row["name"] for row in second["symbols"]}
    assert seen == {f"fn_{i:02d}" for i in range(7)}


def test_rows_trimmed_by_the_byte_cap_still_report_truncated(tmp_path: Path) -> None:
    repo = _function_repo(tmp_path / "bytecap", 30)
    # A one-row page has a 512-byte cap, below what one metrics row serializes to.
    payload = _page(repo, 1)

    assert payload["truncated"] is True


def test_self_method_call_edges_are_unchanged(tmp_path: Path) -> None:
    root = tmp_path / "selfcalls"
    root.mkdir()
    bootstrap_repository(root, repo_name="self_calls")
    (root / "pkg").mkdir()
    (root / "pkg" / "w.py").write_text(
        "class Worker:\n"
        "    def helper(self):\n"
        "        return 1\n"
        "\n"
        "    def run(self):\n"
        "        return self.helper()\n",
        encoding="utf-8",
    )
    sg.build_index(root, incremental=False)

    conn = sg.connect(sg.resolve_db_path(root), read_only=True)
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                "SELECT src_qualname, dst_name, dst_qualname, evidence_label "
                "FROM edges WHERE kind='calls' AND dst_name='helper'"
            )
        ]
    finally:
        conn.close()

    assert len(rows) == 1, json.dumps(rows)
    assert rows[0]["src_qualname"].endswith(".Worker.run")
    assert rows[0]["dst_qualname"].endswith(".Worker.helper")


def test_dead_self_method_resolver_is_gone() -> None:
    from aiworkhub import source_graph_cross_file as cross_file

    assert not hasattr(sg, "_resolve_python_self_method_calls")
    assert not hasattr(cross_file, "_resolve_python_self_method_calls")
    assert "_resolve_python_self_method_calls" not in cross_file.MOVED_NAMES
    assert not hasattr(cross_file, "RESOLVE_PYTHON_SELF_METHOD_CALLS_SEAM_NAMES")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
