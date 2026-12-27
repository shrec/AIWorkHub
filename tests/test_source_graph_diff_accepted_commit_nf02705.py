"""NF-2026-02705: Source Graph diff of an accepted request is served from git.

An accepted request's worktree is reclaimed.  Its change is then the git diff
``base_oid..accept_commit`` over the promoted paths, stamped
``authority_state: accepted_commit``; every other gone state keeps a refusal
that names the state.  The accept commit is made by the real
``accept_commit.commit_promoted`` and the card is seeded through the task
store's own writer, so neither the trailers nor the card shape are restated.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _taskdb_compat import upsert_card

from aiworkhub import accept_commit, task_store
from aiworkhub import source_graph_diff as sgd
from aiworkhub.sdlc_deploy_proof import scrubbed_git_env

pytestmark = pytest.mark.usefixtures("native_git_cwd_or_skip")

TASK_ID = "nf02705-accepted-task"
REQUEST_ID = "req_nf02705_0001"
REJECTED_TASK_ID = "nf02705-rejected-task"
REJECTED_REQUEST_ID = "req_nf02705_0002"
NO_COMMIT_TASK_ID = "nf02705-no-commit-task"
NO_COMMIT_REQUEST_ID = "req_nf02705_0003"
LIVE_REQUEST_ID = "req_nf02705_0004"
PROMOTED = ["src/pkg/mod.py", "src/pkg/new.py"]
MOD_BASE = "def changed_fn():\n    return 1\n"
MOD_ACCEPTED = "def changed_fn():\n    return 2\n"
MOD_LATER = "def changed_fn():\n    return 3\n"
CARD_FOR_COMMIT = {
    "task_id": TASK_ID, "title": "Accepted candidate", "topic": "nf02705",
    "work_kind": "feature", "status": "finished", "worker_status": "done",
}


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        env=scrubbed_git_env(), check=False,
    )
    assert completed.returncode == 0, (args, completed.stderr)
    return completed.stdout


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _card(
    task_id: str, request_id: str, *, status: str, accepted: bool, base_oid: str,
    worker_status: str = "done",
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": task_id, "runner": "worker", "topic": "nf02705", "mode": "edit",
        "status": status, "worker_status": worker_status,
        "terminal_review": {"evidence": {
            "request_identity": {"request_id": request_id},
            "changed_paths": list(PROMOTED),
            "workspace": {"base_oid": base_oid},
        }},
    }
    if accepted:
        card["accepted_request_id"] = request_id
    return card


def _seed(root: Path, card: dict[str, Any]) -> None:
    con = sqlite3.connect(str(task_store.canonical_db_path(root)))
    con.row_factory = sqlite3.Row
    try:
        upsert_card(con, card)
    finally:
        con.close()


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    for key, value in (
        ("user.name", "AIWorkHub Test"), ("user.email", "test@aiworkhub.invalid"),
        ("commit.gpgsign", "false"), ("core.autocrlf", "false"),
    ):
        _git(root, "config", key, value)
    _write(root, ".gitignore", "__pycache__/\n.aiworkhub/\n")
    _write(root, "src/pkg/mod.py", MOD_BASE)
    _write(root, "src/pkg/other.py", "def other():\n    return 'untouched'\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    assert task_store.initialize_repository(root)["ok"]
    return root


@pytest.fixture()
def accepted(repo: Path) -> dict[str, str]:
    """An accepted request: promoted, committed by accept_commit, then moved past."""
    base_oid = _git(repo, "rev-parse", "HEAD").strip()
    snapshot = accept_commit.snapshot_before_accept(repo, auto_commit=True)
    _write(repo, "src/pkg/mod.py", MOD_ACCEPTED)
    _write(repo, "src/pkg/new.py", "def fresh():\n    return 'added'\n")
    commit = accept_commit.commit_promoted(
        snapshot, {"ok": True, "promoted_paths": list(PROMOTED)}, CARD_FOR_COMMIT,
        task_id=TASK_ID, request_id=REQUEST_ID,
    )
    assert commit["state"] == accept_commit.STATE_COMMITTED, commit
    accept_sha = commit["sha"]
    # Canonical moved on: a later edit of a promoted path and an unrelated file.
    _write(repo, "src/pkg/mod.py", MOD_LATER)
    _write(repo, "src/pkg/later.py", "def later():\n    return 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "later work")
    _seed(repo, _card(TASK_ID, REQUEST_ID, status="finished", accepted=True, base_oid=base_oid))
    return {"base_oid": base_oid, "accept_commit": accept_sha}


def _hunk_text(result: dict[str, Any]) -> str:
    return "".join(hunk["text"] for hunk in result["hunks"])


def test_accepted_request_is_diffed_from_git_over_the_promoted_paths(
    repo: Path, accepted: dict[str, str]
) -> None:
    result = sgd.diff_registered_worktree(repo, REQUEST_ID)

    assert result["schema_id"] == sgd.SCHEMA_ID
    assert result["authority_state"] == "accepted_commit"
    assert result["request_id"] == REQUEST_ID
    assert result["accept_commit"] == accepted["accept_commit"]
    assert result["base_oid"] == accepted["base_oid"]
    # No worktree exists for this request: git is the only source.
    assert not (repo / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID).exists()
    files = {row["path"]: row["status"] for row in result["files"]}
    assert files == {"src/pkg/mod.py": "modified", "src/pkg/new.py": "added"}
    text = _hunk_text(result)
    # base..accept: the accepted bytes, not the later canonical edit.
    assert "-    return 1" in text and "+    return 2" in text
    assert "return 3" not in text and "later" not in text
    symbols = {(row["path"], row["symbol"]): row["change"] for row in result["symbols"]}
    assert symbols[("src/pkg/mod.py", "changed_fn")] == "modified"
    assert ("src/pkg/new.py", "fresh") not in symbols  # its hunk is the whole file
    assert result["truncated"] is False and result["next_cursor"] is None


def test_accepted_request_pages_with_a_cursor_and_refuses_a_stale_one(
    repo: Path, accepted: dict[str, str]
) -> None:
    whole = sgd.diff_registered_worktree(repo, REQUEST_ID, byte_budget=10**7)
    first = sgd.diff_registered_worktree(repo, REQUEST_ID, byte_budget=700)
    assert first["truncated"] is True and first["next_cursor"]
    assert first["authority_state"] == "accepted_commit"

    pieces: list[str] = []
    page = first
    for _ in range(200):
        pieces.append(_hunk_text(page))
        if not page["next_cursor"]:
            break
        page = sgd.diff_registered_worktree(
            repo, REQUEST_ID, byte_budget=700, cursor=page["next_cursor"]
        )
    assert page["next_cursor"] is None
    assert page["authority_state"] == "accepted_commit"
    assert "".join(pieces) == _hunk_text(whole)
    assert page["fingerprint"] == whole["fingerprint"]

    prefix, index, offset, _fingerprint = first["next_cursor"].split(":")
    stale = f"{prefix}:{index}:{offset}:{'0' * 16}"
    with pytest.raises(sgd.SourceGraphDiffError, match="^cursor_stale$"):
        sgd.diff_registered_worktree(repo, REQUEST_ID, byte_budget=700, cursor=stale)


def test_accepted_request_refuses_a_conflicting_base_oid(
    repo: Path, accepted: dict[str, str]
) -> None:
    with pytest.raises(sgd.SourceGraphDiffError, match="^base_oid_mismatch$"):
        sgd.diff_registered_worktree(repo, REQUEST_ID, base_oid="0" * 40)
    ok = sgd.diff_registered_worktree(repo, REQUEST_ID, base_oid=accepted["base_oid"])
    assert ok["authority_state"] == "accepted_commit"


def test_gone_request_that_was_never_accepted_names_its_state(
    repo: Path, accepted: dict[str, str]
) -> None:
    # ``task_store.canonical_status`` reads any ``worker_status: done`` card as
    # ``finished``, so a never-accepted card must not claim to be done.
    _seed(repo, _card(
        REJECTED_TASK_ID, REJECTED_REQUEST_ID, status="blocked", accepted=False,
        base_oid=accepted["base_oid"], worker_status="blocked",
    ))

    with pytest.raises(sgd.SourceGraphDiffError, match="^worktree_not_registered:blocked$"):
        sgd.diff_registered_worktree(repo, REJECTED_REQUEST_ID)
    with pytest.raises(sgd.SourceGraphDiffError, match="^worktree_not_registered:unknown$"):
        sgd.diff_registered_worktree(repo, "req_nf02705_never")
    with pytest.raises(sgd.SourceGraphDiffError, match="^worktree_not_registered:blocked$"):
        sgd.registered_worktree(repo, REJECTED_REQUEST_ID)


def test_rejected_request_whose_worker_finished_is_never_reported_finished(
    repo: Path, accepted: dict[str, str]
) -> None:
    # Seeded as a reject leaves it: the worker is done, the request never accepted.
    _seed(repo, _card(
        REJECTED_TASK_ID, REJECTED_REQUEST_ID, status="finished", accepted=False,
        base_oid=accepted["base_oid"], worker_status="done",
    ))

    with pytest.raises(sgd.SourceGraphDiffError, match="^worktree_not_registered:not_accepted$"):
        sgd.diff_registered_worktree(repo, REJECTED_REQUEST_ID)
    with pytest.raises(sgd.SourceGraphDiffError, match="^worktree_not_registered:not_accepted$"):
        sgd.registered_worktree(repo, REJECTED_REQUEST_ID)


def test_accepted_card_sealed_for_another_request_is_refused_not_served(
    repo: Path, accepted: dict[str, str]
) -> None:
    card = _card(
        TASK_ID, REQUEST_ID, status="finished", accepted=True, base_oid=accepted["base_oid"]
    )
    card["terminal_review"]["evidence"]["request_identity"] = {"request_id": "req_nf02705_other"}
    _seed(repo, card)

    with pytest.raises(
        sgd.SourceGraphDiffError, match="^worktree_not_registered:accepted_evidence_invalid$"
    ):
        sgd.diff_registered_worktree(repo, REQUEST_ID)


def test_card_scan_cap_is_named_when_no_scanned_card_matches(
    repo: Path, accepted: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(repo, _card(
        REJECTED_TASK_ID, REJECTED_REQUEST_ID, status="blocked", accepted=False,
        base_oid=accepted["base_oid"], worker_status="blocked",
    ))
    monkeypatch.setattr(sgd, "_CARD_SCAN_LIMIT", 1)

    with pytest.raises(
        sgd.SourceGraphDiffError, match="^worktree_not_registered:card_scan_limit_reached$"
    ):
        sgd.diff_registered_worktree(repo, "req_nf02705_never")


def test_accepted_card_without_an_accept_commit_is_refused_not_served(
    repo: Path, accepted: dict[str, str]
) -> None:
    _seed(repo, _card(
        NO_COMMIT_TASK_ID, NO_COMMIT_REQUEST_ID, status="finished", accepted=True,
        base_oid=accepted["base_oid"],
    ))

    with pytest.raises(
        sgd.SourceGraphDiffError, match="^worktree_not_registered:accepted_without_commit$"
    ):
        sgd.diff_registered_worktree(repo, NO_COMMIT_REQUEST_ID)


def test_registered_worktree_is_served_exactly_as_before(repo: Path) -> None:
    path = repo / ".aiworkhub" / "runtime" / "worktrees" / LIVE_REQUEST_ID / "worktree"
    path.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-q", "--detach", str(path), "HEAD")
    _write(path, "src/pkg/mod.py", MOD_ACCEPTED)
    # A same-id accepted card must not take precedence over a live worktree.
    _seed(repo, _card(
        "nf02705-live-task", LIVE_REQUEST_ID, status="finished", accepted=True,
        base_oid=_git(repo, "rev-parse", "HEAD").strip(),
    ))

    result = sgd.diff_registered_worktree(repo, LIVE_REQUEST_ID)

    assert "authority_state" not in result and "accept_commit" not in result
    assert result["request_id"] == LIVE_REQUEST_ID
    assert result["base_oid"] == _git(repo, "rev-parse", "HEAD").strip()
    assert {row["path"]: row["status"] for row in result["files"]} == {
        "src/pkg/mod.py": "modified"
    }
    assert sgd.registered_worktree(repo, LIVE_REQUEST_ID)[1] == path.resolve()
