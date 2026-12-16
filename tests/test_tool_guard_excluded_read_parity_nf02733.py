"""NF-2026-02733: guard R8 opens the bounded Read for every Source Graph exclusion kind."""

from __future__ import annotations

import ast
import inspect
import json
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

from aiworkhub import source_graph, tool_guard_hook  # noqa: E402

_WORKTREE_LINK = {".scratch/s1/wt/.git": "gitdir: /main/.git/worktrees/wt\n"}

# (policy additions, extra files, excluded scratch file, rule_kind, rule)
_CASES = {
    "suffix": ({}, {}, ".scratch/s1/notes.txt", "suffix", ".txt"),
    "no_suffix": ({}, {}, ".scratch/s1/NOTES", "suffix", "<none>"),
    "language": (
        {"disabled_languages": ["python"]}, {}, ".scratch/s1/probe.py", "language", "python",
    ),
    "configured_directory": (
        {"exclude_dirs": ["vendored"]}, {}, ".scratch/s1/vendored/probe.py", "directory", "vendored",
    ),
    "builtin_directory": ({}, {}, ".scratch/s1/build/probe.py", "directory", "build"),
    "egg_info": ({}, {}, ".scratch/s1/pkg.egg-info/probe.py", "directory", "pkg.egg-info"),
    "nested_worktree": (
        {}, _WORKTREE_LINK, ".scratch/s1/wt/probe.py", "directory", "nested_linked_worktree",
    ),
    "file_glob": (
        {"exclude_globs": [".scratch/*/*_gen.py"]}, {}, ".scratch/s1/a_gen.py",
        "glob", ".scratch/*/*_gen.py",
    ),
    "directory_glob": (
        {"exclude_globs": [".scratch/*/ov"]}, {}, ".scratch/s1/ov/probe.py",
        "glob", ".scratch/*/ov",
    ),
}


def _put(root: Path, rel: str, text: str = "x = 1\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _repo(tmp_path: Path, additions: dict[str, object]) -> Path:
    """A repository whose policy file both Source Graph and the guard accept."""
    root = tmp_path / "repo"
    policy = {
        "schema_id": source_graph.POLICY_SCHEMA_ID,
        "revision": 1,
        "include_roots": [".scratch"],
        **additions,
    }
    _put(root, ".aiworkhub/config/source_graph.json", json.dumps(policy))
    return root.resolve()


def _read_rule(root: Path, rel: str, **extra: object) -> str | None:
    verdict = tool_guard_hook.decide("Read", {"file_path": str(root / rel), **extra}, root)
    return None if verdict is None else verdict[0]


@pytest.mark.parametrize("case", _CASES)
def test_bounded_read_is_allowed_when_source_graph_answers_excluded(
    tmp_path: Path, case: str
) -> None:
    additions, extra_files, rel, kind, rule = _CASES[case]
    root = _repo(tmp_path, additions)
    for name, text in extra_files.items():
        _put(root, name, text)
    _put(root, rel)

    miss = source_graph._file_miss_fields(root, rel, None)
    assert (miss["reason"], miss["rule_kind"], miss["rule"]) == ("excluded_by_policy", kind, rule)
    policy = tool_guard_hook.load_index_policy(root)
    assert tool_guard_hook.policy_exclusion(policy, rel, root) == (kind, rule)

    assert _read_rule(root, rel, limit=20) is None
    assert _read_rule(root, rel, offset=1, limit=20) is None
    # Only a glob matching the file itself also opens an unbounded Read.
    assert _read_rule(root, rel) == (None if case == "file_glob" else "R8")
    for tool in ("Edit", "Write"):
        verdict = tool_guard_hook.decide(tool, {"file_path": str(root / rel)}, root)
        assert verdict is not None and verdict[0] == "R8", tool


def test_a_glob_excluded_copy_stays_readable_without_a_limit(tmp_path: Path) -> None:
    root = _repo(tmp_path, {"exclude_globs": [".scratch/*/ov/**"]})
    rel = ".scratch/s1/ov/notes.txt"
    _put(root, rel)

    assert _read_rule(root, rel) is None


@pytest.mark.parametrize("limit", [None, 0, -1, True, "20"])
def test_a_read_without_a_positive_integer_limit_is_not_bounded(
    tmp_path: Path, limit: object
) -> None:
    root = _repo(tmp_path, {})
    _put(root, ".scratch/s1/notes.txt")

    assert _read_rule(root, ".scratch/s1/notes.txt", limit=limit) == "R8"


def test_a_non_excluded_scratch_file_is_still_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path, {})
    rel = ".scratch/s1/probe.py"
    _put(root, rel)

    assert source_graph._file_miss_fields(root, rel, None)["reason"] != "excluded_by_policy"
    assert _read_rule(root, rel, limit=20) == "R8"


def test_a_missing_file_is_not_found_and_stays_denied(tmp_path: Path) -> None:
    root = _repo(tmp_path, {})
    rel = ".scratch/s1/gone.txt"
    (root / ".scratch" / "s1").mkdir(parents=True)

    assert source_graph._file_miss_fields(root, rel, None)["reason"] == "not_found"
    assert _read_rule(root, rel, limit=20) == "R8"


def test_the_fallback_names_lines_mode_before_the_bounded_read(tmp_path: Path) -> None:
    root = _repo(tmp_path, {})
    rel = ".scratch/s1/notes.txt"
    _put(root, rel)

    fallback = source_graph._file_miss_fields(root, rel, None)["fallback"]

    assert f"mode=\"lines\" target='{rel}'" in fallback
    assert fallback.index('mode="lines"') < fallback.index("a bounded Read")


def test_the_cases_cover_every_rule_kind_the_one_decision_returns() -> None:
    assert source_graph._policy_exclusion is tool_guard_hook.policy_exclusion
    tree = ast.parse(inspect.getsource(tool_guard_hook.policy_exclusion))
    returned = {
        node.value.elts[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple)
    }

    assert returned == {case[3] for case in _CASES.values()}
