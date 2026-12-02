"""NF-2026-01119: ``forbidden`` restricts writes only; it never shapes a tree.

NF-2026-02237 turned ``card.forbidden`` into a materialization exclusion once
``materialize``/``checkout`` was in effect.  A hosted card with
``forbidden=['src/**']`` and ``checkout='full'`` then lost ``src/`` from the
worker tree and the candidate validation tree, and cmake failed on the missing
``add_subdirectory`` source.  ``forbidden`` now only means "the worker may not
write here", which the existing write-scope check enforces; the worker,
combined validation and snapshot trees are the full tree.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import worker_materialize, worker_workspace  # noqa: E402

FILES = {
    "CMakeLists.txt": "add_subdirectory(src/cpu)\n",
    "src/cpu/CMakeLists.txt": "add_library(cpu kernel.c)\n",
    "src/cpu/kernel.c": "int kernel(void) { return 1; }\n",
    "README.md": "readme\n",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "a@b.c")
    _git(repo, "config", "user.name", "tester")
    files = dict(FILES)
    files[".gitignore"] = ".aiworkhub/runtime/\n"
    for relative, text in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo


def _card(**extra) -> dict:
    # allowed_writes deliberately outside the forbidden glob: no overlap.
    return {
        "allowed_writes": ["README.md"],
        "required_outputs": [],
        "read_first": [],
        "immutable_inputs": [],
        "checkout": "full",
        "forbidden": ["src/**"],
        **extra,
    }


@pytest.fixture
def workspaces():
    created: list = []
    yield created
    for workspace in created:
        worker_workspace.cleanup_workspace(workspace.repo, workspace.path, workspace.home)


def _create(repo: Path, request_id: str, card: dict, created: list):
    workspace = worker_workspace.create_workspace(repo, request_id, card, "validation")
    created.append(workspace)
    return workspace


def test_full_checkout_materializes_forbidden_src(tmp_path, workspaces):
    repo = _repo(tmp_path)
    workspace = _create(repo, "req-nf01119-full", _card(), workspaces)
    for relative in FILES:
        assert (workspace.path / relative).is_file(), relative
    assert worker_workspace.changed_paths(workspace) == []


def test_combined_validation_tree_contains_forbidden_src(tmp_path, workspaces):
    repo = _repo(tmp_path)
    card = _card()
    source = _create(repo, "req-nf01119-src", card, workspaces)
    (source.path / "README.md").write_text("changed\n", encoding="utf-8")
    combined, _info = worker_workspace.create_combined_validation_workspace(
        source, card, ["README.md"]
    )
    workspaces.append(combined)
    assert (combined.path / "src/cpu/CMakeLists.txt").is_file()
    assert (combined.path / "src/cpu/kernel.c").is_file()
    assert (combined.path / "README.md").read_text(encoding="utf-8") == "changed\n"


def test_write_under_forbidden_path_is_still_refused(tmp_path, workspaces):
    repo = _repo(tmp_path)
    workspace = _create(repo, "req-nf01119-scope", _card(), workspaces)
    (workspace.path / "README.md").write_text("ok\n", encoding="utf-8")
    assert worker_workspace.enforce_scope(workspace) == ["README.md"]
    (workspace.path / "src/cpu/kernel.c").write_text("int x;\n", encoding="utf-8")
    with pytest.raises(
        worker_workspace.WorkspaceError, match="scope_violation:src/cpu/kernel.c"
    ):
        worker_workspace.enforce_scope(workspace)


def test_full_tree_expansion_ignores_forbidden(tmp_path):
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    worker_materialize.expand_full_tree(
        tmp_path, _card(), tmp_path, run=fake_run, timeout=5, failure=RuntimeError
    )
    assert calls == [["git", "sparse-checkout", "disable"]]


def test_policy_has_no_forbidden_shaping(tmp_path):
    policy = worker_materialize.checkout_policy(_card(), tmp_path)
    assert policy == worker_materialize.CheckoutPolicy((), "full")
    assert policy.sparse_patterns(["/README.md"]) == ["/*"]
    for dead in ("drop_forbidden", "negative_patterns", "forbidden"):
        assert not hasattr(policy, dead), dead
    assert not hasattr(worker_materialize, "_forbidden_paths")
    assert not hasattr(worker_materialize, "MAX_FORBIDDEN_REMOVALS")


def test_snapshot_tree_step_keeps_forbidden_src(tmp_path):
    tree = tmp_path / "tree"
    (tree / "src" / "cpu").mkdir(parents=True)
    (tree / "src" / "cpu" / "kernel.c").write_text("int k;\n", encoding="utf-8")
    policy = worker_materialize.checkout_policy(_card(), tmp_path)
    assert policy.remove_forbidden(tree, failure=RuntimeError) == []
    assert (tree / "src" / "cpu" / "kernel.c").read_text(encoding="utf-8") == "int k;\n"
