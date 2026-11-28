"""NF-2026-01036: a stale literal read_first must not block reviewer prep."""

from __future__ import annotations

from pathlib import Path

import pytest

from aiworkhub import worker_workspace


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "real.py").write_text("x = 1\n", encoding="utf-8")
    return repo


def _symlink_or_skip(target: str, link: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")


def test_literal_read_first_absent_from_canonical_and_candidate_is_skipped(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)

    assert worker_workspace.quality_review_read_only_input_paths(
        repo,
        read_first=["docs/stale_removed.md", "src/real.py"],
        candidate_changed_paths=["src/other.py"],
    ) == ["src/real.py"]
    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["docs/stale_removed.md"]
    ) == []


def test_missing_glob_declaration_keeps_expansion_semantics(tmp_path: Path) -> None:
    repo = _repo(tmp_path)

    assert worker_workspace.quality_review_read_only_input_paths(
        repo, read_first=["src/*.py", "docs/*.md"]
    ) == ["src/real.py"]


def test_symlink_declaration_still_raises(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _symlink_or_skip("real.py", repo / "src" / "link.py")

    with pytest.raises(
        worker_workspace.WorkspaceError, match="symlink_path_component_forbidden"
    ):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=["src/link.py", "src/real.py"]
        )


def test_symlinked_directory_component_still_raises_when_target_missing(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    _symlink_or_skip(str(repo / "src"), repo / "linked_dir")

    with pytest.raises(
        worker_workspace.WorkspaceError, match="symlink_path_component_forbidden"
    ):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=["linked_dir/absent.py"]
        )


@pytest.mark.parametrize("declaration", ["../outside.md", "/absolute.md"])
def test_outside_relative_declaration_still_raises(
    tmp_path: Path, declaration: str
) -> None:
    repo = _repo(tmp_path)

    with pytest.raises(worker_workspace.WorkspaceError):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=[declaration]
        )


def test_outside_absolute_declaration_still_raises(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    outside = tmp_path / "outside.md"
    outside.write_text("outside\n", encoding="utf-8")

    with pytest.raises(worker_workspace.WorkspaceError, match="path_escapes_workspace"):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=[str(outside)]
        )
    with pytest.raises(worker_workspace.WorkspaceError, match="path_escapes_workspace"):
        worker_workspace.quality_review_read_only_input_paths(
            repo, read_first=[str(tmp_path / "absent_outside.md")]
        )
