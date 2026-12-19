"""NF-2026-02843: a validation-only replay binds the newest review_ready candidate.

The card keeps an older failed predecessor (its sealed delta reused) while a
later request reached review_ready.  The replay must name that later request and
its hashes, prove its bytes from the live worktree or the newest quarantined
copy, and leave the card untouched when it cannot.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import test_blocked_rework_recovery as recovery
from aiworkhub import core, process_launcher, task_store

NEW_REQUEST = recovery._NF1519_REQUEST
OLD_REQUEST = "6" * 32
PATHS = recovery._NF919_PATHS
UNVERIFIED = "validation_only_replay_candidate_bytes_unverified"


def _worktree(repo: Path, request_id: str) -> Path:
    return repo / ".aiworkhub" / "runtime" / "worktrees" / request_id / "worktree"


def _write_tree(worktree: Path, text: str) -> None:
    for path in PATHS:
        target = worktree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.format(path=path).encode())


def _rewrite_events(repo: Path, task_id: str, request_id: str, **changes: object) -> None:
    """Apply ``changes`` to the payload of every event of ``request_id``.

    ``event`` renames the event itself instead of entering its payload.
    """
    event = changes.pop("event", None)
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT rowid, event, payload_json FROM task_events WHERE task_id=? "
            "AND event IN ('terminal_failure', 'terminal_review')",
            (task_id,),
        ).fetchall()
        matched = 0
        for rowid, name, payload_json in rows:
            payload = json.loads(payload_json)
            if payload.get("request_id") != request_id:
                continue
            payload.update(changes)
            conn.execute(
                "UPDATE task_events SET event=?, payload_json=? WHERE rowid=?",
                (event or name, json.dumps(payload), rowid),
            )
            matched += 1
        conn.commit()
    finally:
        conn.close()
    assert matched == 1


def _blocked_card(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    review_epoch: int = 7,
    delta: bool = True,
) -> tuple[Path, str, dict[str, object], dict[str, str]]:
    """Epoch-6 validation_failed predecessor plus a review_ready candidate."""
    monkeypatch.delenv(process_launcher.PROCESS_LOG_ENV, raising=False)
    monkeypatch.delenv(process_launcher.PROCESS_DIR_ENV, raising=False)
    repo, task_id, pinned, hashes, _descriptor = recovery._nf1519_blocked_review(
        tmp_path, monkeypatch, review_epoch=review_epoch, delta=delta
    )
    assert (pinned["request_id"], pinned["claim_epoch"]) == (OLD_REQUEST, 6)
    _rewrite_events(repo, task_id, OLD_REQUEST, substatus="validation_failed")
    return repo, task_id, pinned, hashes


def _quarantine(
    repo: Path,
    text: str = "epoch 7 reviewed fix {path}\n",
    *,
    request_id: str = NEW_REQUEST,
) -> Path:
    """Quarantine one copy of a candidate through the owning helper."""
    worktree = _worktree(repo, request_id)
    _write_tree(worktree, text)
    return process_launcher.quarantine_review_workspace(
        process_launcher._process_log_path(repo),
        request_id=request_id,
        path=worktree,
        home=worktree.parent / "home",
    )


def _replay(repo: Path, task_id: str) -> tuple[bool, str]:
    return task_store.recover_blocked_rework(
        repo,
        task_id,
        actor="coordinator",
        feedback_reason="replay the declared validation",
        validation_only_replay=True,
    )


def _assert_bound(
    repo: Path, task_id: str, request_id: str, hashes: object
) -> dict[str, object]:
    card = recovery._get_card(repo, task_id)
    for key in ("validation_only_replay_lineage", "validation_only_replay_authorization"):
        assert card[key]["predecessor_request_id"] == request_id
        assert card[key]["changed_path_hashes"] == hashes
    assert card["rework_predecessor"]["request_id"] == request_id
    assert card["rework_predecessor"]["changed_path_hashes"] == hashes
    assert card["recovery_predecessor"]["request_id"] == request_id
    return card


def test_replay_binds_newer_review_ready_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, task_id, pinned, hashes = _blocked_card(tmp_path, monkeypatch)
    _write_tree(_worktree(repo, NEW_REQUEST), "epoch 7 reviewed fix {path}\n")
    assert hashes != pinned["changed_path_hashes"]

    assert _replay(repo, task_id) == (True, "recovered")

    card = _assert_bound(repo, task_id, NEW_REQUEST, hashes)
    assert card["claim_epoch"] == 8
    assert card["recovery_predecessor"]["terminal_claim_epoch"] == 7
    assert card["recovery_predecessor"]["terminal_substatus"] == "review_ready"
    assert "candidate_bytes_source" not in card["recovery_predecessor"]


@pytest.mark.parametrize("case", ["equal_epoch", "no_candidate_evidence"])
def test_review_that_does_not_supersede_keeps_retained_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, task_id, pinned, _hashes = _blocked_card(
        tmp_path, monkeypatch, review_epoch=6 if case == "equal_epoch" else 7
    )
    if case == "no_candidate_evidence":
        _rewrite_events(repo, task_id, NEW_REQUEST, evidence={})
    # The retained predecessor stays replayable: its bytes are live and its own
    # older terminal record is in the review history.
    _write_tree(_worktree(repo, OLD_REQUEST), "epoch 6 timed-out candidate {path}\n")
    _rewrite_events(repo, task_id, OLD_REQUEST, event="terminal_review")

    assert _replay(repo, task_id) == (True, "recovered")

    _assert_bound(repo, task_id, OLD_REQUEST, pinned["changed_path_hashes"])


def test_collected_worktree_uses_matching_quarantine_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, task_id, _pinned, hashes = _blocked_card(tmp_path, monkeypatch)
    copy = _quarantine(repo)
    assert not _worktree(repo, NEW_REQUEST).exists()

    assert _replay(repo, task_id) == (True, "recovered")

    card = _assert_bound(repo, task_id, NEW_REQUEST, hashes)
    assert card["recovery_predecessor"]["candidate_bytes_source"] == str(
        (copy / "worktree").resolve()
    )


@pytest.mark.parametrize(
    "case", ["one_path_differs", "one_path_missing", "newest_copy_differs", "no_copy"]
)
def test_unverified_quarantine_bytes_refuse_and_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo, task_id, _pinned, _hashes = _blocked_card(tmp_path, monkeypatch)
    if case != "no_copy":
        copy = _quarantine(repo)
        if case == "one_path_differs":
            (copy / "worktree" / PATHS[-1]).write_bytes(b"half-corrected\n")
        elif case == "one_path_missing":
            (copy / "worktree" / PATHS[-1]).unlink()
        else:
            # A matching older copy never stands in for the newest one.
            assert _quarantine(repo, "half-corrected {path}\n").name == f"{NEW_REQUEST}.1"
    before = recovery._nf919_state(repo, task_id)

    assert _replay(repo, task_id) == (False, UNVERIFIED)

    assert recovery._nf919_state(repo, task_id) == before


def test_deltaless_review_binds_from_matching_quarantine_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No sealed delta and no worktree: the quarantined copy is the only proof."""
    repo, task_id, _pinned, hashes = _blocked_card(tmp_path, monkeypatch, delta=False)
    copy = _quarantine(repo)

    assert _replay(repo, task_id) == (True, "recovered")

    card = _assert_bound(repo, task_id, NEW_REQUEST, hashes)
    assert card["recovery_predecessor"]["candidate_bytes_source"] == str(
        (copy / "worktree").resolve()
    )
    assert card["rework_predecessor"]["workspace"]["path"] == str(
        _worktree(repo, NEW_REQUEST)
    )


def test_deltaless_review_with_tampered_quarantine_copy_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, task_id, _pinned, _hashes = _blocked_card(tmp_path, monkeypatch, delta=False)
    copy = _quarantine(repo)
    (copy / "worktree" / PATHS[-1]).write_bytes(b"half-corrected\n")
    before = recovery._nf919_state(repo, task_id)

    assert _replay(repo, task_id) == (False, UNVERIFIED)

    assert recovery._nf919_state(repo, task_id) == before


@pytest.mark.parametrize("event", ["terminal_failure", "terminal_review"])
@pytest.mark.parametrize("matches", [True, False])
def test_retained_predecessor_uses_only_a_matching_quarantine_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: str, matches: bool
) -> None:
    """Nothing supersedes; the same crash quarantined the predecessor itself."""
    repo, task_id, pinned, _hashes = _blocked_card(
        tmp_path, monkeypatch, review_epoch=6
    )
    _rewrite_events(repo, task_id, OLD_REQUEST, event=event)
    copy = _quarantine(
        repo,
        "epoch 6 timed-out candidate {path}\n" if matches else "half-corrected {path}\n",
        request_id=OLD_REQUEST,
    )
    assert not _worktree(repo, OLD_REQUEST).exists()
    before = recovery._nf919_state(repo, task_id)

    if not matches:
        assert _replay(repo, task_id) == (False, UNVERIFIED)
        assert recovery._nf919_state(repo, task_id) == before
        return
    assert _replay(repo, task_id) == (True, "recovered")

    card = _assert_bound(repo, task_id, OLD_REQUEST, pinned["changed_path_hashes"])
    assert card["recovery_predecessor"]["candidate_bytes_source"] == str(
        (copy / "worktree").resolve()
    )


@pytest.mark.parametrize("payload", ["{", "[]"])
def test_unreadable_newest_review_refuses_instead_of_binding_stale_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str
) -> None:
    repo, task_id, _pinned, _hashes = _blocked_card(tmp_path, monkeypatch)
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        changed = conn.execute(
            "UPDATE task_events SET payload_json=? WHERE rowid=(SELECT MAX(rowid) "
            "FROM task_events WHERE task_id=? AND event='terminal_review')",
            (payload, task_id),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    assert changed == 1
    before = recovery._nf919_state(repo, task_id)
    unreadable = "validation_replay_superseding_review_unreadable"

    assert _replay(repo, task_id) == (False, unreadable)

    assert recovery._nf919_state(repo, task_id) == before
    with pytest.raises(task_store.TaskStoreError, match=unreadable):
        task_store.validation_replay_bound_request_id(
            repo, task_id, recovery._get_card(repo, task_id)
        )


def test_newest_quarantine_copy_is_the_last_written_not_the_highest_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention can free the bare name, which the next quarantine reuses."""
    repo, task_id, _pinned, hashes = _blocked_card(tmp_path, monkeypatch)
    expired = _quarantine(repo, "expired {path}\n")
    older = _quarantine(repo, "half-corrected {path}\n")
    shutil.rmtree(expired)
    newest = _quarantine(repo)
    assert newest == expired
    # The filesystem clock may not have ticked since the older copy was moved.
    tick = newest / "tick"
    while newest.stat().st_mtime_ns <= older.stat().st_mtime_ns:
        tick.touch()
        tick.unlink()

    assert _replay(repo, task_id) == (True, "recovered")

    _assert_bound(repo, task_id, NEW_REQUEST, hashes)


@pytest.mark.parametrize(
    ("review_epoch", "bound"), [(7, NEW_REQUEST), (6, OLD_REQUEST)]
)
@pytest.mark.parametrize("gated", [NEW_REQUEST, OLD_REQUEST])
def test_core_gate_checks_the_request_the_store_binds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    review_epoch: int,
    bound: str,
    gated: str,
) -> None:
    repo, task_id, _pinned, _hashes = _blocked_card(
        tmp_path, monkeypatch, review_epoch=review_epoch
    )
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    log = tmp_path / "processes.jsonl"
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(log))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    rows = []
    for request_id in (OLD_REQUEST, NEW_REQUEST):
        row: dict[str, object] = {
            "request_id": request_id,
            "task_id": task_id,
            "state": "review_ready",
        }
        if request_id == gated:
            row["worker_mcp_gate"] = {"gated": True, "satisfied": True}
        rows.append(json.dumps(row) + "\n")
    log.write_text("".join(rows), encoding="utf-8")
    card = {
        **recovery._get_card(repo, task_id),
        "project_context": {"task_type": "code", "required": True},
    }

    assert task_store.validation_replay_bound_request_id(repo, task_id, card) == bound
    assert core._validation_replay_predecessor_gate_missing(card, task_id=task_id) is (
        gated != bound
    )
