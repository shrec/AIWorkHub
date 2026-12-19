"""Promotion honours merge=union and drops base-restored paths (NF-2026-02452)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from aiworkhub import promotion_merge  # noqa: E402
from aiworkhub import worker_workspace as ww  # noqa: E402

BASE = b"# index\n\n- entry one\n"
BLOCK_A = b"\n## Block A\n- from card A\n"
BLOCK_B = b"\n## Block B\n- from card B\n"
EDIT_A = BASE.replace(b"entry one", b"entry one, card A")
EDIT_B = BASE.replace(b"entry one", b"entry one, card B")
ALLOWED = ["KNOWLEDGE.md", "other.txt"]


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)


def _make_repo(root: Path, attributes: bytes | None) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "KNOWLEDGE.md").write_bytes(BASE)
    (root / "other.txt").write_bytes(b"other-base\n")
    tracked = ["KNOWLEDGE.md", "other.txt"]
    if attributes is not None:
        (root / ".gitattributes").write_bytes(attributes)
        tracked.append(".gitattributes")
    _git(root, "add", *tracked)
    _git(root, "commit", "-qm", "base")
    return root


@pytest.fixture
def union_repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "repo", b"KNOWLEDGE.md merge=union\n")


@pytest.fixture
def plain_repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path / "repo", None)


def _make_workspace(monkeypatch, tmp_path: Path, repo: Path, name: str):
    monkeypatch.setattr(ww, "configured_worktree_root", lambda r: tmp_path / "worktrees")
    monkeypatch.setattr(ww, "chmod_path", lambda path, mode: None)
    monkeypatch.setattr(ww, "_refuse_if_promotion_in_flight", lambda r: None)
    monkeypatch.setattr(
        ww,
        "_credential_home",
        lambda home, adapter, r: home.mkdir(parents=True, exist_ok=True),
    )
    monkeypatch.setattr(ww, "provision_isolated_task_queue_db", lambda r, home: None)
    monkeypatch.setattr(ww, "seal_worker_contract_packet", lambda workspace, card: None)
    return ww.create_workspace(repo, name, {"allowed_writes": ALLOWED}, "test")


def _two_appenders(monkeypatch, tmp_path, repo):
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf2452aA")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf2452aB")
    (ws_a.path / "KNOWLEDGE.md").write_bytes(BASE + BLOCK_A)
    (ws_b.path / "KNOWLEDGE.md").write_bytes(BASE + BLOCK_B)
    assert ww.promote(ws_a, ["KNOWLEDGE.md"]) == ["KNOWLEDGE.md"]
    return ws_b


def test_merge_union_attribute_keeps_both_appended_blocks(monkeypatch, tmp_path, union_repo):
    ws_b = _two_appenders(monkeypatch, tmp_path, union_repo)

    merges = promotion_merge.plan_merges(ws_b, ["KNOWLEDGE.md"])
    assert BASE + BLOCK_A in merges["KNOWLEDGE.md"]
    assert BLOCK_B in merges["KNOWLEDGE.md"]

    assert promotion_merge.promote_merged(ws_b, ["KNOWLEDGE.md"]) == ["KNOWLEDGE.md"]
    final = (union_repo / "KNOWLEDGE.md").read_bytes()
    assert BLOCK_A in final and BLOCK_B in final
    assert b"<<<<<<<" not in final


def _two_editors_of_one_line(monkeypatch, tmp_path, repo):
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf2452cA")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf2452cB")
    (ws_a.path / "KNOWLEDGE.md").write_bytes(EDIT_A)
    (ws_b.path / "KNOWLEDGE.md").write_bytes(EDIT_B)
    assert ww.promote(ws_a, ["KNOWLEDGE.md"]) == ["KNOWLEDGE.md"]
    return ws_b


def test_without_union_attribute_two_appended_blocks_still_merge(
    monkeypatch, tmp_path, plain_repo
):
    ws_b = _two_appenders(monkeypatch, tmp_path, plain_repo)

    assert promotion_merge.promote_merged(ws_b, ["KNOWLEDGE.md"]) == ["KNOWLEDGE.md"]
    assert (plain_repo / "KNOWLEDGE.md").read_bytes() == BASE + BLOCK_A + BLOCK_B


def test_without_union_attribute_overlapping_edits_still_conflict(
    monkeypatch, tmp_path, plain_repo
):
    ws_b = _two_editors_of_one_line(monkeypatch, tmp_path, plain_repo)

    with pytest.raises(
        ww.WorkspaceError, match=r"promotion_merge_conflict:KNOWLEDGE.md:conflicts=\d+"
    ):
        promotion_merge.promote_merged(ws_b, ["KNOWLEDGE.md"])
    assert (plain_repo / "KNOWLEDGE.md").read_bytes() == EDIT_A


def test_failed_check_attr_fails_closed(monkeypatch, tmp_path, union_repo):
    ws_b = _two_editors_of_one_line(monkeypatch, tmp_path, union_repo)
    assert promotion_merge._merge_attribute_is_union(
        ws_b.home, union_repo, "KNOWLEDGE.md"
    )
    assert not promotion_merge._merge_attribute_is_union(
        ws_b.home, tmp_path / "missing-repo", "KNOWLEDGE.md"
    )
    monkeypatch.setattr(promotion_merge, "_merge_attribute_is_union", lambda *a: False)

    with pytest.raises(ww.WorkspaceError, match=r"promotion_merge_conflict:KNOWLEDGE.md"):
        promotion_merge.plan_merges(ws_b, ["KNOWLEDGE.md"])
    assert (union_repo / "KNOWLEDGE.md").read_bytes() == EDIT_A


def test_path_restored_to_base_bytes_is_dropped_not_unmaterialized(
    monkeypatch, tmp_path, union_repo
):
    ws_a = _make_workspace(monkeypatch, tmp_path, union_repo, "nf2452bA")
    ws_b = _make_workspace(monkeypatch, tmp_path, union_repo, "nf2452bB")
    (ws_a.path / "KNOWLEDGE.md").write_bytes(BASE + BLOCK_A)
    ww.promote(ws_a, ["KNOWLEDGE.md"])
    # ws_b keeps KNOWLEDGE.md at its base bytes and changes only other.txt.
    (ws_b.path / "other.txt").write_bytes(b"other-B\n")

    combined, report = ww.create_combined_validation_workspace(
        ws_b, {"allowed_writes": ALLOWED}, ["KNOWLEDGE.md", "other.txt"]
    )
    try:
        assert report["candidate_paths"] == ["other.txt"]
        assert "KNOWLEDGE.md" not in report["merged_paths"]
        assert (combined.path / "KNOWLEDGE.md").read_bytes() == BASE + BLOCK_A
    finally:
        ww.cleanup_workspace(union_repo, combined.path, combined.home)

    promoted = promotion_merge.promote_merged(ws_b, ["KNOWLEDGE.md", "other.txt"])
    assert promoted == ["other.txt"]
    assert (union_repo / "KNOWLEDGE.md").read_bytes() == BASE + BLOCK_A
