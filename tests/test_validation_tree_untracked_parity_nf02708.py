"""NF-2026-02708: validation and sweep trees keep canonical's git state.

A canonical-untracked, non-ignored file that is not part of the candidate delta
never becomes an index entry (nor a HEAD entry) of the combined validation tree
(the hub validation and finalizer trees share that builder) or of the sweep base
tree: ``git ls-files`` membership and the ``git show HEAD:<path>`` exit status
are the canonical ones.  Only the candidate's own added file is indexed
(intent-to-add in a prepared tree, NF-2026-02448).  A post-accept sweep whose
base_red is explained only by a canonical-untracked path is ``environment``,
never ``red_on_canonical_head``, and so never holds auto-accept -- but only when a
rerun of the base_red nodes with canonical's bytes seeded (on disk, unindexed)
is green; a seeded rerun still red or raising keeps the red and its hold.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as ant
from aiworkhub import post_accept_neighbour_sweep as sweep
from aiworkhub import worker_workspace as ww

UNTRACKED = "notes/owner_scratch.txt"
ADDED = "added.txt"
CARD = {
    "allowed_writes": [ADDED],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
}
NODE = "tests/test_census.py::test_reads_head_copy"
RERUN_KEY = sweep.BASE_RED_CANONICAL_UNTRACKED_RERUN_KEY


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _ls_files(tree: Path) -> list[str]:
    raw = _git(tree, "ls-files", "-z").stdout.decode("utf-8")
    return sorted(item for item in raw.split("\x00") if item)


def _git_state(tree: Path) -> tuple[bool, int]:
    """(``git ls-files`` lists the untracked file, ``git show HEAD:<it>`` exit status)."""
    shown = _git(tree, "show", f"HEAD:{UNTRACKED}", check=False).returncode
    return UNTRACKED in _ls_files(tree), shown


def _status_lines(tree: Path) -> set[str]:
    raw = _git(tree, "status", "--porcelain", "--untracked-files=all").stdout.decode("utf-8")
    return {line for line in raw.splitlines() if line}


def _repo(tmp_path: Path, monkeypatch) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "AIWorkHub Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    # Owner data on canonical: untracked and not ignored.
    (repo / "notes").mkdir()
    (repo / UNTRACKED).write_text("owner data\n", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    return repo


def _cleanup(tree: ww.WorkerWorkspace) -> None:
    ww.cleanup_workspace(tree.repo, tree.path, tree.home)


def _candidate(repo: Path, request_id: str) -> ww.WorkerWorkspace:
    candidate = ww.create_workspace(repo, request_id, CARD, "validation")
    (candidate.path / ADDED).write_text("added\n", encoding="utf-8")
    return candidate


def test_canonical_baseline_state(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    assert _git_state(repo) == (False, 128)
    assert f"?? {UNTRACKED}" in _status_lines(repo)


def test_combined_tree_keeps_the_canonical_untracked_file_out_of_index_and_head(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    candidate = _candidate(repo, "candidate_request")
    try:
        combined, record = ww.create_combined_validation_workspace(candidate, CARD, [ADDED])
        try:
            state = _git_state(combined.path)
            listed = _ls_files(combined.path)
            on_disk = (combined.path / UNTRACKED).read_text(encoding="utf-8")
            status = _status_lines(combined.path)
            changed = ww.changed_paths(combined)
        finally:
            _cleanup(combined)
    finally:
        _cleanup(candidate)
    assert state == canonical
    # On disk exactly as canonical has it, and untracked there as on canonical.
    assert on_disk == "owner data\n"
    assert f"?? {UNTRACKED}" in status
    assert UNTRACKED in record["canonical_delta_paths"]
    # The candidate's own new file is the only path added to the tree's index.
    assert ADDED in listed
    assert set(listed) - set(_ls_files(repo)) == {ADDED}
    assert changed == [ADDED]


def test_sweep_base_tree_keeps_canonical_git_state(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    anchor = SimpleNamespace(repo=repo, allowed_writes=())
    with ant.base_commit_workspace(anchor, CARD) as base:
        state = _git_state(Path(base.path))
        listed = _ls_files(Path(base.path))
    assert state == canonical
    assert listed == _ls_files(repo)


def test_prepared_tree_intent_to_adds_only_the_candidates_own_file(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    canonical = _git_state(repo)
    tree = _candidate(repo, "prepared_request")
    try:
        # The canonical-untracked file sits on disk, as an overlay would leave it.
        (tree.path / "notes").mkdir(exist_ok=True)
        (tree.path / UNTRACKED).write_bytes((repo / UNTRACKED).read_bytes())
        tree, _receipt = ww.prepare_validation_tree(tree, [ADDED], prefix="test_tree_")
        status = _status_lines(tree.path)
        state = _git_state(tree.path)
    finally:
        _cleanup(tree)
    assert f" A {ADDED}" in status  # intent-to-add: indexed, no content staged
    assert f"?? {UNTRACKED}" in status
    assert state == canonical


def _base_red_evidence(tail: str, nodes: list[str] | None = None) -> dict[str, Any]:
    row = {"returncode": 1, "stdout_tail": tail, "stderr_tail": ""}
    return {
        "passed": True,
        "sweep_head": "0" * 40,
        "validation": [row],
        "base_red": {"nodes": list(nodes or [NODE]), "validation": [row]},
    }


def _git_show_tail(path: str, *, on_disk: bool = False) -> str:
    """git's own message: "exists on disk" only when the file is on the tree's disk."""
    fatal = (
        f"fatal: path '{path}' exists on disk, but not in 'HEAD'" if on_disk
        else f"fatal: path '{path}' does not exist in 'HEAD'"
    )
    return (
        f"FAILED {NODE} - subprocess.CalledProcessError: Command "
        f"'['git', 'show', 'HEAD:{path}']' returned non-zero exit status 128.\n"
        f"{fatal}\n"
    )


def _head_tree(repo: Path, where: Path) -> Path:
    """A checkout of canonical HEAD without the untracked file, as the sweep base has."""
    _git(repo, "worktree", "add", "-q", "--detach", str(where), "HEAD")
    return where


def test_base_red_explained_only_by_a_canonical_untracked_path_is_named(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    tree = _head_tree(repo, tmp_path / "base_tree")
    explain = sweep.canonical_untracked_explanation
    try:
        assert explain(repo, tree, _base_red_evidence(_git_show_tail(UNTRACKED))) == [UNTRACKED]
        # A tracked path, an unnamed node or no git-state failure explains nothing.
        assert explain(repo, tree, _base_red_evidence(_git_show_tail("base.txt"))) == []
        other = "tests/test_x.py::test_y"
        assert explain(
            repo, tree, _base_red_evidence(_git_show_tail(UNTRACKED), [NODE, other])
        ) == []
        assert explain(
            repo, tree, _base_red_evidence(f"FAILED {NODE} - AssertionError: 1 != 2\n")
        ) == []
        # A second node whose own failure is a real assertion is never excused.
        mixed = _git_show_tail(UNTRACKED) + f"FAILED {other} - AssertionError: 1 != 2\n"
        assert explain(repo, tree, _base_red_evidence(mixed, [NODE, other])) == []
        assert explain(repo, tree, {"passed": True}) == []
        assert explain(repo, None, _base_red_evidence(_git_show_tail(UNTRACKED))) == []
        # Same git state as canonical (on disk, unindexed): the failure would be
        # canonical's own, so nothing explains it.
        (tree / "notes").mkdir(exist_ok=True)
        (tree / UNTRACKED).write_bytes((repo / UNTRACKED).read_bytes())
        on_disk = _base_red_evidence(_git_show_tail(UNTRACKED, on_disk=True))
        assert explain(repo, tree, on_disk) == []
    finally:
        _git(repo, "worktree", "remove", "--force", str(tree), check=False)


def test_execute_detailed_classifies_the_explained_base_red_as_environment() -> None:
    explained = _base_red_evidence(_git_show_tail(UNTRACKED))
    explained[sweep.BASE_RED_CANONICAL_UNTRACKED_KEY] = [UNTRACKED]
    status, failed, cause, _evidence, _complete, _tail, _text = sweep._execute_detailed(
        lambda _tests: explained, (NODE,)
    )
    assert (status, failed, cause) == (
        sweep.STATUS_ENVIRONMENT, [NODE], sweep.CAUSE_BASE_RED_CANONICAL_UNTRACKED
    )
    plain = _base_red_evidence(f"FAILED {NODE} - AssertionError\n")
    status, failed, cause, _evidence, _complete, _tail, _text = sweep._execute_detailed(
        lambda _tests: plain, (NODE,)
    )
    assert (status, failed, cause) == (sweep.STATUS_RED, [NODE], "red_on_canonical_head")


HEAD_OID = "a" * 40


def _explained_sweep(repo: Path) -> dict[str, Any]:
    explained = _base_red_evidence(_git_show_tail(UNTRACKED))
    explained["sweep_head"] = HEAD_OID
    explained[sweep.BASE_RED_CANONICAL_UNTRACKED_KEY] = [UNTRACKED]
    return sweep.run_sweep(repo, execute=lambda _tests: explained, contains=lambda *_a: True)


def _enqueue(repo: Path, request_id: str) -> None:
    sweep.enqueue(
        repo, request_id=request_id, task_id="", canonical_head=HEAD_OID,
        promoted_commit=HEAD_OID, changed_paths=(), tests=[NODE], caused_by=[],
    )


def test_environment_sweep_never_holds_auto_accept(tmp_path: Path) -> None:
    repo = tmp_path / "queue_repo"
    repo.mkdir()
    _enqueue(repo, "req-1")
    result = _explained_sweep(repo)
    assert result["status"] == sweep.STATUS_ENVIRONMENT
    assert result["cause"] == sweep.CAUSE_BASE_RED_CANONICAL_UNTRACKED
    assert result["hold"] is False
    assert not sweep.hold_path(repo).exists()
    assert result["attempt_count"] == 1  # an explained environment is not rerun
    assert result["drained_count"] == 1


def test_environment_sweep_releases_the_hold_whose_recheck_it_drained(tmp_path: Path) -> None:
    repo = tmp_path / "queue_repo"
    repo.mkdir()
    recheck = f"{sweep.RECHECK_REQUEST_ID}:earlier"
    _enqueue(repo, recheck)
    assert sweep._write_hold(
        repo, sweep.STATUS_RED, "earlier", "evidence.json", [NODE], [],
        clear_requires=[recheck], cause="red_on_canonical_head",
    ) == ""
    assert sweep.hold_path(repo).exists()
    result = _explained_sweep(repo)
    assert result["status"] == sweep.STATUS_ENVIRONMENT
    assert result["hold"] is False
    assert not sweep.hold_path(repo).exists()


def _seeded_execute(
    repo: Path, monkeypatch, seeded_outcome: str
) -> tuple[Any, list[dict[str, Any]]]:
    """``_neighbour_execute`` over the real sweep base tree with a fake ``run``.

    The fake run is red -- a base_red naming ``git show HEAD:<untracked>`` -- while the
    untracked file is absent from the base tree's disk. Once it is there,
    ``seeded_outcome`` decides: ``green`` passes, ``red`` stays red (a test that calls
    ``git show HEAD:<path>`` unconditionally, red on canonical too), ``raise`` raises.
    """
    calls: list[dict[str, Any]] = []

    def run(workspace: Any, _card: Any, _route: Any) -> list[dict[str, Any]]:
        tree = Path(workspace.path)
        seeded = (tree / UNTRACKED).is_file()
        calls.append({"seeded": seeded, "indexed": UNTRACKED in _ls_files(tree)})
        if seeded and seeded_outcome == "raise":
            raise RuntimeError("neighbour_tests_failed")
        return [{"returncode": 0 if seeded and seeded_outcome == "green" else 1}]

    def run_neighbour_tests(selection: Any, card: Any, *, run: Any, workspace: Any, **_kw: Any):
        rows = run(workspace, card, {})
        if rows[0]["returncode"] == 0:
            return {"passed": True, "validation": rows}
        evidence = _base_red_evidence(_git_show_tail(UNTRACKED), list(selection.tests))
        evidence["sweep_head"] = HEAD_OID
        return evidence

    monkeypatch.setattr(ant, "run_neighbour_tests", run_neighbour_tests)
    return sweep._neighbour_execute(repo, CARD, run, {}), calls


def _sweep_queue(tmp_path: Path) -> Path:
    queue = tmp_path / "queue_repo"
    queue.mkdir()
    _enqueue(queue, "req-1")
    return queue


def test_seeded_rerun_green_proves_environment_and_never_holds(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    execute, calls = _seeded_execute(repo, monkeypatch, "green")
    evidence = execute((NODE,))
    assert evidence[sweep.BASE_RED_CANONICAL_UNTRACKED_KEY] == [UNTRACKED]
    assert evidence[RERUN_KEY] == {"passed": True, "nodes": [NODE]}
    # Red on the clean HEAD checkout; green once canonical's bytes sit on disk,
    # never indexed -- exactly canonical's git state.
    assert calls == [{"seeded": False, "indexed": False}, {"seeded": True, "indexed": False}]
    assert _git_state(repo) == (False, 128)  # canonical untouched
    queue = _sweep_queue(tmp_path)
    result = sweep.run_sweep(queue, execute=execute, contains=lambda *_a: True)
    assert result["status"] == sweep.STATUS_ENVIRONMENT
    assert result["cause"] == sweep.CAUSE_BASE_RED_CANONICAL_UNTRACKED
    assert result["hold"] is False
    assert not sweep.hold_path(queue).exists()


def test_seeded_rerun_still_red_stays_red_on_canonical_head_and_holds(
    tmp_path: Path, monkeypatch
) -> None:
    repo = _repo(tmp_path, monkeypatch)
    execute, calls = _seeded_execute(repo, monkeypatch, "red")
    evidence = execute((NODE,))
    assert sweep.BASE_RED_CANONICAL_UNTRACKED_KEY not in evidence
    assert evidence[RERUN_KEY] == {"passed": False, "nodes": [NODE]}
    assert evidence["base_red"]["nodes"] == [NODE]  # the original evidence stands
    assert calls[1] == {"seeded": True, "indexed": False}
    status, failed, cause, _evidence, _complete, _tail, _text = sweep._execute_detailed(
        lambda _tests: evidence, (NODE,)
    )
    assert (status, failed, cause) == (sweep.STATUS_RED, [NODE], "red_on_canonical_head")
    queue = _sweep_queue(tmp_path)
    result = sweep.run_sweep(queue, execute=execute, contains=lambda *_a: True)
    assert result["status"] == sweep.STATUS_RED
    assert result["cause"] == "red_on_canonical_head"
    assert result["hold"] is True
    assert sweep.hold_path(queue).exists()


def test_seeded_rerun_that_raises_leaves_the_red_unexcused(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    execute, _calls = _seeded_execute(repo, monkeypatch, "raise")
    evidence = execute((NODE,))
    assert sweep.BASE_RED_CANONICAL_UNTRACKED_KEY not in evidence
    assert evidence[RERUN_KEY] == {"passed": False, "nodes": [NODE]}
    assert evidence["base_red"]["nodes"] == [NODE]
    status, _failed, cause, _evidence, _complete, _tail, _text = sweep._execute_detailed(
        lambda _tests: evidence, (NODE,)
    )
    assert (status, cause) == (sweep.STATUS_RED, "red_on_canonical_head")


def _unseeded_execute(repo: Path, monkeypatch, path: str) -> tuple[dict[str, Any], list]:
    monkeypatch.setattr(sweep, "canonical_untracked_explanation", lambda *_a: [path])
    execute, calls = _seeded_execute(repo, monkeypatch, "green")
    return execute((NODE,)), calls


def test_seed_path_escaping_the_trees_fails_closed(tmp_path: Path, monkeypatch) -> None:
    # A seed path leaving the repo or the base tree is never read or written.
    repo = _repo(tmp_path, monkeypatch)
    (tmp_path / "escape.txt").write_text("outside\n", encoding="utf-8")
    evidence, calls = _unseeded_execute(repo, monkeypatch, "../escape.txt")
    assert sweep.BASE_RED_CANONICAL_UNTRACKED_KEY not in evidence
    assert evidence[RERUN_KEY] == {"passed": False, "nodes": [NODE]}
    assert len(calls) == 1  # the seeded rerun never ran


def test_symlinked_seed_source_is_never_followed(tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path, monkeypatch)
    (tmp_path / "secret.txt").write_text("outside\n", encoding="utf-8")
    try:
        (repo / "notes" / "link.txt").symlink_to(tmp_path / "secret.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this host")
    evidence, calls = _unseeded_execute(repo, monkeypatch, "notes/link.txt")
    assert sweep.BASE_RED_CANONICAL_UNTRACKED_KEY not in evidence
    assert evidence[RERUN_KEY] == {"passed": False, "nodes": [NODE]}
    assert len(calls) == 1
