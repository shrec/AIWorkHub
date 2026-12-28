"""NF-2026-03293: post-land bisect attributes red test ids to their guilty commit.

Commits are real (a temporary git repository). The per-id verdicts come from a
fake ``run_ids`` keyed by commit index, so the search is exercised without any
test process. ``run_ids_in_tree`` is the one test that runs pytest, in a real
detached worktree.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import needfix_store, post_land_bisect, posix_card_replay, task_store


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _repo(tmp_path: Path, messages: list[str]) -> tuple[Path, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    shas: list[str] = []
    for message in messages:
        _git(repo, "commit", "-q", "--allow-empty", "-m", message)
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return repo, shas


def _plain(count: int) -> list[str]:
    return [f"c{index}" for index in range(count)]


def _runner(shas: list[str], status_of, calls: list[tuple[str, tuple[str, ...]]]):
    index_of = {sha: index for index, sha in enumerate(shas)}

    def run_ids(commit: str, ids):
        calls.append((commit, tuple(ids)))
        return {node: status_of(node, index_of[commit]) for node in ids}

    return run_ids


def _filer_recorder(filed: list[dict]):
    def file_needfix(info):
        filed.append(dict(info))
        return {"ok": True, "id": f"NF-TEST-{len(filed)}"}

    return file_needfix


def _red_from_status(red_from: dict[str, int]):
    """Passed before the guilty index, failed from it on, for each id."""

    def status_of(node: str, index: int) -> str:
        return "failed" if index >= red_from[node] else "passed"

    return status_of


def _attribute_two_guilty(tmp_path: Path, width: int):
    repo, shas = _repo(tmp_path, _plain(16))
    red_from = {f"tests/test_a.py::test_{n}": 5 for n in range(width)}
    red_from["tests/test_b.py::test_x"] = 11
    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[15],
        failed_ids=list(red_from),
        run_ids=_runner(shas, _red_from_status(red_from), calls),
        file_needfix=_filer_recorder(filed),
    )
    return report, shas, red_from, calls, filed


def test_two_guilty_commits_in_sixteen_are_attributed_to_their_own_commit(tmp_path):
    report, shas, red_from, _calls, filed = _attribute_two_guilty(tmp_path, width=3)

    guilty = {entry["sha"]: entry["failing_ids"] for entry in report["guilty"]}
    assert guilty == {
        shas[5]: sorted(node for node, index in red_from.items() if index == 5),
        shas[11]: ["tests/test_b.py::test_x"],
    }
    assert report["unresolved"] == []
    assert report["already_red"] == []
    assert report["load_dependent"] == []
    assert len(filed) == 2


@pytest.mark.parametrize("width", [3, 30])
def test_runs_grow_with_log_of_range_not_with_id_count(tmp_path, width):
    report, _shas, _red_from, calls, _filed = _attribute_two_guilty(tmp_path, width=width)

    assert report["run_ids_calls"] == len(calls)
    # 2 gates (bad, good) + 2 * log2(16) bisection rounds for two guilty commits.
    assert report["run_ids_calls"] <= 2 + 2 * 4
    assert report["run_ids_calls"] == 9


def test_id_green_when_rerun_alone_is_load_dependent_with_no_needfix(tmp_path):
    repo, shas = _repo(tmp_path, _plain(4))
    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[3],
        failed_ids=["tests/test_flaky.py::test_f"],
        run_ids=_runner(shas, lambda node, index: "passed", calls),
        file_needfix=_filer_recorder(filed),
    )

    assert report["load_dependent"] == ["tests/test_flaky.py::test_f"]
    assert report["guilty"] == []
    assert filed == []


def test_id_already_red_on_good_commit_is_not_attributed(tmp_path):
    repo, shas = _repo(tmp_path, _plain(6))
    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[5],
        failed_ids=["tests/test_old.py::test_o"],
        run_ids=_runner(shas, lambda node, index: "failed", calls),
        file_needfix=_filer_recorder(filed),
    )

    assert report["already_red"] == ["tests/test_old.py::test_o"]
    assert report["guilty"] == []
    assert filed == []


def test_test_arriving_in_range_and_red_from_first_commit_is_attributed_to_it(tmp_path):
    repo, shas = _repo(tmp_path, _plain(12))
    node = "tests/test_new.py::test_n"

    def status_of(name, index):
        return "missing" if index < 7 else "failed"

    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[11],
        failed_ids=[node],
        run_ids=_runner(shas, status_of, calls),
        file_needfix=_filer_recorder(filed),
    )

    assert [entry["sha"] for entry in report["guilty"]] == [shas[7]]
    assert report["guilty"][0]["failing_ids"] == [node]
    assert report["already_red"] == []


def test_unknown_on_good_commit_is_unresolved_with_reason_and_no_attribution(tmp_path):
    repo, shas = _repo(tmp_path, _plain(16))
    node = "tests/test_u.py::test_u"

    def status_of(name, index):
        return "unknown" if index == 0 else "failed"

    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[15],
        failed_ids=[node],
        run_ids=_runner(shas, status_of, calls),
        file_needfix=_filer_recorder(filed),
    )

    assert report["guilty"] == []
    assert report["unresolved"] == [
        {"range": [shas[0], shas[15]], "reason": "good_commit_unknown", "ids": [node]}
    ]
    assert filed == []


def test_unknown_at_midpoint_and_neighbours_reports_remaining_range(tmp_path):
    repo, shas = _repo(tmp_path, _plain(16))
    node = "tests/test_m.py::test_m"

    def status_of(name, index):
        if index in (6, 7, 8):
            return "unknown"
        return "failed" if index >= 5 else "passed"

    calls: list[tuple[str, tuple[str, ...]]] = []
    filed: list[dict] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[15],
        failed_ids=[node],
        run_ids=_runner(shas, status_of, calls),
        file_needfix=_filer_recorder(filed),
    )

    assert report["guilty"] == []
    assert report["unresolved"] == [
        {"range": [shas[1], shas[15]], "reason": "unknown_at_midpoint", "ids": [node]}
    ]


def test_more_ids_than_max_is_unresolved_and_runs_nothing(tmp_path):
    repo, shas = _repo(tmp_path, _plain(4))
    calls: list[tuple[str, tuple[str, ...]]] = []
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit=shas[3],
        failed_ids=["a::1", "a::2", "a::3"],
        run_ids=_runner(shas, lambda node, index: "failed", calls),
        file_needfix=_filer_recorder([]),
        max_ids=2,
    )

    assert calls == []
    assert report["unresolved"] == [
        {"range": [shas[0], shas[3]], "reason": "max_ids_exceeded", "ids": ["a::1", "a::2", "a::3"]}
    ]


def test_needfix_carries_trailer_identity_and_stable_title_per_guilty_commit(tmp_path, monkeypatch):
    messages = _plain(16)
    messages[5] = "land T-5\n\nAIWorkHub-Task: T-5\nAIWorkHub-Request: R-5\n"
    repo, shas = _repo(tmp_path, messages)
    red_from = {"tests/test_a.py::test_a": 5, "tests/test_b.py::test_b": 11}
    calls: list[tuple[str, tuple[str, ...]]] = []
    added: list[dict] = []

    def add_needfix(repo_root, **kwargs):
        added.append(dict(kwargs))
        return {"id": f"NF-TEST-{len(added)}"}

    monkeypatch.setattr(task_store, "storage_readiness", lambda root: SimpleNamespace(ready=True, repo_id="repo_t"))
    monkeypatch.setattr(
        posix_card_replay,
        "_accepted_identity",
        lambda root, repo_id, task_id, request_id: {"task_id": task_id, "request_id": request_id},
    )
    monkeypatch.setattr(needfix_store, "add_needfix", add_needfix)

    kwargs = dict(
        good_commit=shas[0],
        bad_commit=shas[15],
        failed_ids=list(red_from),
        run_ids=_runner(shas, _red_from_status(red_from), calls),
    )
    first = post_land_bisect.attribute(repo, **kwargs)
    second = post_land_bisect.attribute(repo, **kwargs)

    by_sha = {entry["sha"]: entry for entry in first["guilty"]}
    assert by_sha[shas[5]]["task_id"] == "T-5"
    assert by_sha[shas[11]]["task_id"] is None
    assert [entry["needfix_id"] for entry in first["guilty"]] == ["NF-TEST-1", "NF-TEST-2"]
    assert added[0]["caused_by"] == {"task_id": "T-5", "request_id": "R-5"}
    assert added[1]["caused_by"] is None
    assert all(call["scope"] == post_land_bisect.SCOPE for call in added)
    # A repeated run files the same title and description, so the store dedupes it.
    assert [call["title"] for call in added[:2]] == [call["title"] for call in added[2:]]
    assert [call["description"] for call in added[:2]] == [call["description"] for call in added[2:]]
    assert second["guilty"][0]["sha"] == shas[5]


def test_missing_commit_is_unresolved_and_never_guessed(tmp_path):
    repo, shas = _repo(tmp_path, _plain(3))
    report = post_land_bisect.attribute(
        repo,
        good_commit=shas[0],
        bad_commit="0" * 40,
        failed_ids=["tests/test_x.py::test_x"],
        run_ids=_runner(shas, lambda node, index: "failed", []),
        file_needfix=_filer_recorder([]),
    )

    assert report["guilty"] == []
    assert len(report["unresolved"]) == 1
    assert report["unresolved"][0]["ids"] == ["tests/test_x.py::test_x"]
    assert report["run_ids_calls"] == 0


def _worktree_entries(repo: Path) -> list[str]:
    return [line for line in _git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]


def _leftover_trees(repo: Path) -> list[Path]:
    base = repo / ".aiworkhub" / "runtime" / "worktrees"
    if not base.exists():
        return []
    return [path for path in base.rglob("*") if path.name in {"worktree", "home"}]


FAKE_PYTEST = r'''"""Stand-in for pytest in the post-land bisect test: stdlib only, pytest's own wording."""
import os
import re
import sys

FILE = "tests/test_x.py"


def main(ids):
    with open(FILE, encoding="utf-8") as handle:
        source = handle.read()
    functions = {}
    for block in re.split(r"^(?=def )", source, flags=re.MULTILINE):
        match = re.match(r"def (\w+)\(", block)
        if match:
            functions[match.group(1)] = block
    missing = []
    for node in ids:
        path, _sep, name = node.partition("::")
        if path != FILE or name not in functions:
            missing.append(f"ERROR: not found: {os.path.abspath(path)}::{name}")
    if missing:
        print("\n".join(missing))
        return 4
    failed = [node for node in ids if "assert False" in functions[node.partition("::")[2]]]
    if failed:
        for node in failed:
            print(f"FAILED {node} - assert False")
        print(f"{len(failed)} failed, {len(ids) - len(failed)} passed in 0.01s")
        return 1
    print(f"{len(ids)} passed in 0.01s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''


@pytest.fixture
def three_commit_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tests").mkdir()
    test_file = repo / "tests" / "test_x.py"
    test_file.write_text("def test_a():\n    assert True\n\n\ndef test_b():\n    assert True\n", encoding="utf-8")
    (repo / "fake_pytest.py").write_text(FAKE_PYTEST, encoding="utf-8")
    _git(repo, "add", "fake_pytest.py", "tests/test_x.py")
    _git(repo, "commit", "-q", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    test_file.write_text("def test_a():\n    assert True\n\n\ndef test_b():\n    assert False\n", encoding="utf-8")
    _git(repo, "commit", "-q", "-am", "two")
    second = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("unrelated\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "three")
    third = _git(repo, "rev-parse", "HEAD")
    return repo, first, second, third


def test_run_ids_in_tree_real_repo_three_commits_and_no_worktree_left(three_commit_repo):
    repo, first, second, third = three_commit_repo
    argv = [sys.executable, "fake_pytest.py"]
    ids = [
        "tests/test_x.py::test_a",
        "tests/test_x.py::test_b",
        "tests/test_x.py::test_nope",
        "tests/gone.py::test_z",
    ]
    before = _worktree_entries(repo)

    assert post_land_bisect.run_ids_in_tree(repo, first, ids, argv, 120) == {
        "tests/gone.py::test_z": "missing",
        "tests/test_x.py::test_a": "passed",
        "tests/test_x.py::test_b": "passed",
        "tests/test_x.py::test_nope": "missing",
    }
    assert post_land_bisect.run_ids_in_tree(repo, second, ids, argv, 120)["tests/test_x.py::test_b"] == "failed"
    assert post_land_bisect.run_ids_in_tree(repo, third, ids, argv, 120)["tests/test_x.py::test_b"] == "failed"
    assert _worktree_entries(repo) == before
    assert _leftover_trees(repo) == []


def test_run_ids_in_tree_unstartable_command_is_unknown_and_leaves_no_tree(three_commit_repo, tmp_path):
    repo, first, _second, _third = three_commit_repo
    missing_binary = str(tmp_path / "no-such-validator-binary")
    before = _worktree_entries(repo)

    result = post_land_bisect.run_ids_in_tree(
        repo, first, ["tests/test_x.py::test_a"], [missing_binary], 30
    )

    assert result == {"tests/test_x.py::test_a": "unknown"}
    assert _worktree_entries(repo) == before
    assert _leftover_trees(repo) == []


def test_run_ids_in_tree_never_uses_a_shell(three_commit_repo, monkeypatch):
    repo, first, _second, _third = three_commit_repo
    seen: list[tuple[object, object]] = []
    real_popen = subprocess.Popen

    def recording(argv, **kwargs):
        seen.append((argv, kwargs.get("shell", False)))
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", recording)
    post_land_bisect.run_ids_in_tree(
        repo, first, ["tests/test_x.py::test_a"],
        [sys.executable, "fake_pytest.py"], 120,
    )

    assert seen
    assert all(shell is False for _argv, shell in seen)
    assert any(isinstance(argv, list) and argv[0] == sys.executable for argv, _shell in seen)
