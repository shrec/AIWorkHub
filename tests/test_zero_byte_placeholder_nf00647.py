"""NF-2026-00647: planned new outputs are outputs to create, never inputs.

A card that legitimately creates a new module lists it in ``required_outputs``
(and template expansion lists it in ``read_first``). Provisioning used to seed
the absent path as a zero-byte placeholder and the Source Graph targets used to
demand it indexed, so the card was unwinnable (declared_input_unindexed, then
required_output_zero_bytes/unchanged). These tests pin the fixed contract.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import process_launcher_ext14, project_context, task_templates
from aiworkhub import worker_workspace

NEW_MODULE = "pkg/new_module.py"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "parent"
    (root / "read").mkdir(parents=True)
    (root / "out").mkdir()
    (root / "read" / "input.txt").write_text("input-v1\n", encoding="utf-8")
    (root / "out" / "result.txt").write_text("result-v1\n", encoding="utf-8")
    return root


def _repo(tmp_path: Path) -> Path:
    root = _tree(tmp_path)
    init = _git(root, "init", "-q")
    if init.returncode != 0 and "current working directory" in init.stderr:
        # Same condition conftest's native_git_cwd_or_skip guards (AppContainer).
        pytest.skip("native git cannot read its working directory in this sandbox")
    assert init.returncode == 0, init.stderr
    assert _git(root, "config", "user.email", "tests@example.invalid").returncode == 0
    assert _git(root, "config", "user.name", "Task MCP Tests").returncode == 0
    assert _git(root, "add", "read/input.txt", "out/result.txt").returncode == 0
    assert _git(root, "commit", "-qm", "fixture").returncode == 0
    return root


def _card() -> dict[str, list[str]]:
    return {
        "allowed_writes": ["out/result.txt", NEW_MODULE],
        "required_outputs": ["out/result.txt", NEW_MODULE],
        "read_first": ["read/input.txt", "out/result.txt:1-2", NEW_MODULE],
    }


def test_planned_output_paths_is_exactly_absent_required_outputs(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "dir_output").mkdir()
    card = {
        "required_outputs": [
            "out/result.txt",
            NEW_MODULE,
            "./" + NEW_MODULE,
            "dir_output",
            "out/*.bin",
            "../escape.py",
            "/abs/path.py",
            "",
            7,
        ]
    }
    assert task_templates.planned_output_paths(card, tmp_path) == [NEW_MODULE]
    assert task_templates.planned_output_paths({}, tmp_path) == []
    assert task_templates.planned_output_paths({"required_outputs": "x"}, tmp_path) == []


def test_split_read_first_drops_only_planned_outputs(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "result.txt").write_text("x\n", encoding="utf-8")
    inputs, planned = task_templates.split_read_first(_card(), tmp_path)
    # Existing read_first entries keep their order and line-range suffix.
    assert inputs == ["read/input.txt", "out/result.txt:1-2"]
    assert planned == [NEW_MODULE]
    # An absent path that is NOT a required output stays a declared input.
    card = {"read_first": ["missing/input.txt"], "required_outputs": []}
    assert task_templates.split_read_first(card, tmp_path) == (["missing/input.txt"], [])


def test_expand_template_marks_outputs_to_create_without_changing_digest(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "existing.py").write_text("X = 1\n", encoding="utf-8")
    kwargs = {
        "production_paths": ["src/existing.py", "src/brand_new.py"],
        "test_paths": ["tests/test_brand_new.py"],
    }
    plain = task_templates.expand_template("bugfix_with_regression", **kwargs)
    marked = task_templates.expand_template(
        "bugfix_with_regression", repo_root=tmp_path, **kwargs
    )
    assert "outputs_to_create" not in plain
    assert marked["outputs_to_create"] == ["src/brand_new.py", "tests/test_brand_new.py"]
    # Additive only: every authenticated field and the contract digest agree.
    assert {k: v for k, v in marked.items() if k != "outputs_to_create"} == plain
    assert task_templates.expanded_contract_digest(
        marked
    ) == task_templates.expanded_contract_digest(plain)


def test_source_graph_targets_never_demand_a_planned_output(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    targets = project_context._derive_targets(_card(), repo)
    assert NEW_MODULE not in targets
    assert targets == ["read/input.txt", "out/result.txt"]
    # Without a repo root nothing is filtered (pure derivation unchanged).
    assert NEW_MODULE in project_context._derive_targets(_card())


def test_launcher_metadata_records_outputs_to_create(tmp_path: Path) -> None:
    repo = _tree(tmp_path)
    assert process_launcher_ext14.outputs_to_create_metadata(_card(), repo) == {
        "read_first_inputs": ["read/input.txt", "out/result.txt:1-2"],
        "outputs_to_create": [NEW_MODULE],
    }


def test_absent_required_output_is_not_seeded_and_creation_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The original unwinnable card: absent required output in read_first."""
    repo = _repo(tmp_path)
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "worktrees"))
    card = {
        "allowed_writes": ["out/result.txt", NEW_MODULE, "out/extra.txt", "root_new.py"],
        "required_outputs": ["out/result.txt", NEW_MODULE, "root_new.py"],
        "read_first": ["read/input.txt", "out/result.txt", NEW_MODULE],
    }
    workspace = worker_workspace.create_workspace(repo, "nf00647-new", card, "validation")
    try:
        new_path = workspace.path / NEW_MODULE
        # No zero-byte placeholder; only the parent exists so it can be created.
        assert not new_path.exists() and not new_path.is_symlink()
        assert new_path.parent.is_dir()
        # Landlock cannot create in the root, so that output keeps a placeholder.
        assert (workspace.path / "root_new.py").is_file()
        assert NEW_MODULE not in workspace.workspace_baseline or (
            workspace.workspace_baseline[NEW_MODULE] is None
        )
        # Existing read_first inputs are still materialized exactly as before.
        assert (workspace.path / "read" / "input.txt").read_text(encoding="utf-8") == (
            "input-v1\n"
        )
        # A non-required allowed path keeps its (filtered) placeholder.
        assert (workspace.path / "out" / "extra.txt").is_file()
        # Before creation the failure is "missing", never zero_bytes/unchanged.
        with pytest.raises(worker_workspace.WorkspaceError, match="required_output_missing"):
            worker_workspace.validate_required_outputs(workspace, [NEW_MODULE])
        new_path.write_bytes(b"VALUE = 1\n")
        records = worker_workspace.validate_required_outputs(workspace, [NEW_MODULE])
        rows = [row for row in records if row.get("path") == NEW_MODULE]
        assert len(rows) == 1 and rows[0].get("bytes") == len(b"VALUE = 1\n")
    finally:
        worker_workspace.cleanup_workspace(repo, workspace.path, workspace.home)
