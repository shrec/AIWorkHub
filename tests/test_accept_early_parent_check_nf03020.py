"""Accept refuses a certain promotion conflict before any validation (NF-2026-03020).

Promotion's parent-drift and three-way merge decision is cheap and certain, but it
used to run only inside promotion, after minutes of combined-tree validation.  The
accept path now runs that same decision (``promotion_merge.refuse_promotion_conflicts``
through ``_promotion_conflict_refusal``) first.  Each case below compares the early
reply with the reply the real promotion route gives on the same fixture, so the two
can never drift into two conflict rules.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from aiworkhub import process_launcher  # noqa: E402
from aiworkhub import process_launcher_accept_review as accept_review  # noqa: E402
from aiworkhub import worker_workspace as ww  # noqa: E402
from aiworkhub.promotion_conflict_detail import promotion_conflict_reply  # noqa: E402

BASE_TEXT = b"alpha\nbravo\ncharlie\ndelta\necho\nfoxtrot\n"
BASE_OTHER = b"other-base\n"
CHANGED = ["other.txt", "shared.txt"]


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "shared.txt").write_bytes(BASE_TEXT)
    (root / "other.txt").write_bytes(BASE_OTHER)
    _git(root, "add", "shared.txt", "other.txt")
    _git(root, "commit", "-qm", "base")
    return root


def _make_workspace(
    monkeypatch, tmp_path: Path, repo: Path, name: str
) -> ww.WorkerWorkspace:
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
    return ww.create_workspace(repo, name, {"allowed_writes": list(CHANGED)}, "test")


def _promote_at_accept(workspace: ww.WorkerWorkspace, changed: list[str]) -> list[str]:
    """The exact promotion route accept takes (``_promote_accepted_candidate``)."""
    manager = SimpleNamespace(_refuse_backwards_version_promotion=lambda w, c: None)
    return process_launcher.ProcessManager._promote_accepted_candidate(
        manager, workspace, changed
    )


def _promotion_reply(workspace: ww.WorkerWorkspace, changed: list[str]) -> dict:
    with pytest.raises(ww.WorkspaceError) as caught:
        _promote_at_accept(workspace, changed)
    reply = promotion_conflict_reply(str(caught.value))
    assert reply is not None, str(caught.value)
    return reply


def _canonical(repo: Path) -> dict[str, bytes]:
    return {rel: (repo / rel).read_bytes() for rel in CHANGED}


def test_overlapping_edit_is_refused_early_with_promotions_merge_conflict(
    monkeypatch, tmp_path, repo
):
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf3020A1")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf3020B1")
    (ws_a.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"bravo\n", b"bravo_A\n"))
    (ws_b.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"bravo\n", b"bravo_B\n"))
    (ws_b.path / "other.txt").write_bytes(b"other_B\n")
    _promote_at_accept(ws_a, ["shared.txt"])
    before = _canonical(repo)

    early = accept_review._promotion_conflict_refusal(ws_b, CHANGED)

    assert early is not None
    assert early["error"].startswith("promotion_merge_conflict:shared.txt:conflicts=")
    assert early["error_class"] == "promotion_conflict"
    assert [entry["path"] for entry in early["promotion_conflicts"]] == ["shared.txt"]
    assert _canonical(repo) == before  # the dry run wrote nothing
    assert early == _promotion_reply(ws_b, CHANGED)
    assert _canonical(repo) == before


def test_legacy_workspace_is_refused_early_with_parent_changed_since_launch(
    monkeypatch, tmp_path, repo
):
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf3020A2")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf3020B2")
    (ws_a.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"bravo\n", b"bravo_A\n"))
    (ws_b.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"delta\n", b"delta_B\n"))
    _promote_at_accept(ws_a, ["shared.txt"])
    legacy = replace(ws_b, parent_baseline_blob={})
    before = _canonical(repo)

    early = accept_review._promotion_conflict_refusal(legacy, ["shared.txt"])

    assert early is not None
    assert early["error"].startswith("parent_changed_since_launch:shared.txt:")
    assert [entry["path"] for entry in early["promotion_conflicts"]] == ["shared.txt"]
    assert _canonical(repo) == before
    assert early == _promotion_reply(legacy, ["shared.txt"])


def test_disjoint_hunk_change_passes_early_and_still_merges_at_promotion(
    monkeypatch, tmp_path, repo
):
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf3020A3")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf3020B3")
    a_bytes = BASE_TEXT.replace(b"bravo\n", b"bravo_A\n")
    (ws_a.path / "shared.txt").write_bytes(a_bytes)
    (ws_b.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"delta\n", b"delta_B\n"))
    (ws_b.path / "other.txt").write_bytes(b"other_B\n")
    _promote_at_accept(ws_a, ["shared.txt"])
    before = _canonical(repo)

    assert accept_review._promotion_conflict_refusal(ws_b, CHANGED) is None
    assert _canonical(repo) == before

    assert _promote_at_accept(ws_b, CHANGED) == CHANGED
    assert (repo / "shared.txt").read_bytes() == a_bytes.replace(b"delta\n", b"delta_B\n")
    assert (repo / "other.txt").read_bytes() == b"other_B\n"


def test_a_noop_candidate_path_over_a_moved_parent_is_not_refused(
    monkeypatch, tmp_path, repo
):
    """``promote_merged`` drops a path the candidate left at its base; so does the check."""
    ws_a = _make_workspace(monkeypatch, tmp_path, repo, "nf3020A4")
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf3020B4")
    (ws_a.path / "shared.txt").write_bytes(BASE_TEXT.replace(b"bravo\n", b"bravo_A\n"))
    _promote_at_accept(ws_a, ["shared.txt"])

    assert accept_review._promotion_conflict_refusal(ws_b, ["shared.txt"]) is None
    assert _promote_at_accept(ws_b, ["shared.txt"]) == []


def test_a_non_conflict_promotion_error_propagates_unchanged(
    monkeypatch, tmp_path, repo
):
    ws_b = _make_workspace(monkeypatch, tmp_path, repo, "nf3020B5")
    (ws_b.path / "unlisted.txt").write_bytes(b"outside scope\n")

    with pytest.raises(ww.WorkspaceError, match=r"^promotion_scope_violation:unlisted\.txt$"):
        accept_review._promotion_conflict_refusal(ws_b, ["unlisted.txt"])
    with pytest.raises(ww.WorkspaceError, match=r"^promotion_scope_violation:unlisted\.txt$"):
        _promote_at_accept(ws_b, ["unlisted.txt"])


def test_an_object_that_is_not_a_worker_workspace_leaves_the_decision_to_promotion():
    assert accept_review._promotion_conflict_refusal(SimpleNamespace(), ["a.txt"]) is None


def _accept_review_calls() -> dict[str, list[int]]:
    tree = ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))
    body = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    calls: dict[str, list[int]] = {}
    for node in ast.walk(body):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.setdefault(node.func.id, []).append(node.lineno)
    return calls


def test_the_early_check_runs_after_the_correction_and_before_any_validation():
    """Placed after corrected bytes land and before every validation call site."""
    calls = _accept_review_calls()
    (early_line,) = calls["_promotion_conflict_refusal"]
    assert max(calls["write_corrected_candidate"]) < early_line
    assert max(calls["widen_workspace_for_created"]) < early_line
    for validation in (
        "_select_neighbour_tests",
        "_validate_combined_tree",
        "_declared_validation_at_accept",
    ):
        assert calls[validation], validation
        assert early_line < min(calls[validation]), validation
