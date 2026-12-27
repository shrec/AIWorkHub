"""A diff shows the request's own change, and only the files the query names."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiworkhub import tree_baseline_projection
from aiworkhub import source_graph_diff as sgd
from tests.test_source_graph_diff import REQUEST_ID, _candidate
from tests.test_source_graph_diff import repo as repo  # noqa: PLC0414 -- pytest fixture

OWN = {"src/pkg/mod.py", "src/pkg/new.py", "src/pkg/old.py", "src/pkg/renamed.py"}


def _paths(result: dict) -> set[str]:
    return {row["path"] for row in result["files"]}


def _record(root: Path, workspace: dict) -> Path:
    path = tree_baseline_projection.request_metadata_path(
        tree_baseline_projection.default_process_dir(root), REQUEST_ID
    )
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"request_id": REQUEST_ID, "workspace": workspace}), "utf-8")
    return path


def test_a_file_seeded_at_launch_is_not_shown_as_the_candidates(repo: Path) -> None:
    _path, metadata = _candidate(repo)
    assert _paths(sgd.diff_registered_worktree(repo, REQUEST_ID)) == OWN | {".gitignore"}
    record = _record(repo, metadata)
    assert _paths(sgd.diff_registered_worktree(repo, REQUEST_ID)) == OWN
    # A record that names another worktree, or none that parses, is not used.
    _record(repo, {**metadata, "path": str(repo)})
    assert ".gitignore" in _paths(sgd.diff_registered_worktree(repo, REQUEST_ID))
    record.write_text("{", "utf-8")
    assert ".gitignore" in _paths(sgd.diff_registered_worktree(repo, REQUEST_ID))


@pytest.mark.parametrize(("query", "expected"), [
    ("src/pkg/mod.py", {"src/pkg/mod.py"}),
    ("mod.py, new.py", {"src/pkg/mod.py", "src/pkg/new.py"}),
    ("hunks src\\pkg\\mod.py", {"src/pkg/mod.py"}),
    ("src/pkg/", OWN),
    # Either side names a rename, and it stays one.
    ("src/pkg/moved.py", {"src/pkg/renamed.py"}),
    ("src/pkg/absent.py", set()),
    ("od.py", OWN),
    ("hunks", OWN),
    ("", OWN),
])
def test_a_query_that_names_changed_files_limits_the_diff(
    repo: Path, query: str, expected: set[str]
) -> None:
    _path, metadata = _candidate(repo)
    result = sgd.diff_registered_worktree(
        repo, REQUEST_ID, workspace_metadata=metadata, query=query
    )
    assert _paths(result) == expected
    assert {row["path"] for key in ("symbols", "hunks") for row in result[key]} <= expected
    if expected == OWN and "/" not in query:
        assert "path_filter" not in result
    else:
        assert result["path_filter"]["files"] == len(expected)
        assert result["path_filter"]["of"] == len(OWN)
    if query == "src/pkg/moved.py":
        assert result["files"][0]["status"] == "renamed"
