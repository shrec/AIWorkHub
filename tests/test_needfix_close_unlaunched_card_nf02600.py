"""NF-2026-02600: a ``task_created`` NeedFix whose card was never launched closes in one call.

``duplicate`` and ``resolve_verified`` both refused ``task_created``.  With the
card retirer injected they now archive the pristine pending card and close the
NeedFix together; a launched, claimed or processing card keeps refusing, and a
refusal leaves both the NeedFix and the card untouched.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import core_needfix, needfix_store, task_store

TASK_ID = "needfix-card-nf02600"


@pytest.fixture
def repo_root() -> Path:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        assert needfix_store.initialize_repository(root)["initialized"] is True
        yield root


def _task_created(repo: Path, task_id: str = TASK_ID, title: str = "covered") -> str:
    rec = needfix_store.capture_proposal(repo, title=title, description=title)
    needfix_store.triage_needfix(repo, rec["id"])
    needfix_store.accept_needfix(repo, rec["id"])
    needfix_store.update_needfix(
        repo,
        rec["id"],
        readiness_score=100,
        evidence={"verified": "landed fix covers this card"},
        evidence_refs=["note:landed-fix"],
    )
    conn = sqlite3.connect(str(repo.joinpath(*needfix_store.NEEDFIX_DB_REL)))
    try:
        conn.execute(
            "UPDATE needfix SET status = 'task_created', converted_task_id = ? WHERE id = ?",
            (task_id, rec["id"]),
        )
        conn.commit()
    finally:
        conn.close()
    return rec["id"]


def _parent(repo: Path) -> str:
    return needfix_store.capture_proposal(repo, title="parent", description="parent")["id"]


def _events(repo: Path, nf_id: str) -> list[tuple[str, dict[str, Any]]]:
    conn = sqlite3.connect(str(repo.joinpath(*needfix_store.NEEDFIX_DB_REL)))
    try:
        rows = conn.execute(
            "SELECT event, detail_json FROM needfix_events WHERE needfix_id = ? ORDER BY rowid",
            (nf_id,),
        ).fetchall()
    finally:
        conn.close()
    return [(kind, json.loads(detail or "{}")) for kind, detail in rows]


def _pristine() -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "status": "pending",
        "worker_status": "unclaimed",
        "history": [{"event": "created"}],
    }


def _claimed() -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": "worker",
        "claimed_at": "2026-01-01T00:00:00+00:00",
        "history": [{"event": "created"}, {"event": "claimed"}],
    }


class _Tasks:
    """Fake queue: the real status/pristine predicates, a recording archive."""

    canonical_status = staticmethod(task_store.canonical_status)
    is_pristine_pending_card = staticmethod(task_store.is_pristine_pending_card)

    def __init__(self, card: dict[str, Any] | None, archive_result=(True, "archived")) -> None:
        self.card = card
        self.archive_result = archive_result
        self.archived: list[str] = []

    def get_task(self, _root, task_id):
        return dict(self.card) if self.card is not None and task_id == TASK_ID else None

    def archive_task(self, _root, task_id, **_kwargs):
        if self.archive_result[0]:
            self.archived.append(task_id)
        return self.archive_result


def _retirer(repo: Path, tasks: _Tasks):
    def retire(task_id: str, reason: str):
        return core_needfix.retire_unlaunched_card(
            repo, task_id, reason, task_store=tasks, ns=needfix_store,
            close_requests=lambda _tid: {"never_launched_closed": ["req-1"]},
        )

    return retire


def test_resolve_verified_closes_task_created_and_archives_unlaunched_card(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)
    tasks = _Tasks(_pristine())

    result = needfix_store.resolve_verified_needfix(
        repo_root, nf_id, resolution_note="covered by landed fix",
        retire_card_fn=_retirer(repo_root, tasks),
    )

    assert result["status"] == "resolved"
    assert tasks.archived == [TASK_ID]
    retired = result["transition"]["retired_card"]
    assert retired["task_id"] == TASK_ID and retired["operation"] == "archived"
    assert retired["never_launched_closed"] == "req-1"
    assert result["transition"]["status_before"] == "task_created"
    kind, detail = _events(repo_root, nf_id)[-1]
    assert kind == "manager_verified_resolved"
    assert detail["prior_status"] == "task_created"
    assert detail["retired_card"]["task_id"] == TASK_ID
    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "resolved"


def test_duplicate_closes_task_created_and_archives_unlaunched_card(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)
    parent_id = _parent(repo_root)
    tasks = _Tasks(_pristine())

    result = needfix_store.mark_duplicate(
        repo_root, nf_id, parent_id, reason="covered",
        retire_card_fn=_retirer(repo_root, tasks),
    )

    assert result["status"] == "duplicate"
    assert result["duplicate_parent_id"] == parent_id
    assert tasks.archived == [TASK_ID]
    assert result["transition"]["retired_card"]["task_id"] == TASK_ID
    assert _events(repo_root, nf_id)[-1][0] == "marked_duplicate"


@pytest.mark.parametrize("action", ["resolve_verified", "duplicate"])
@pytest.mark.parametrize("card", [_claimed(), {**_pristine(), "launch_request_id": "req-9"}])
def test_launched_or_claimed_card_refuses_and_leaves_both_untouched(
    repo_root: Path, action: str, card: dict[str, Any]
) -> None:
    nf_id = _task_created(repo_root)
    parent_id = _parent(repo_root)
    tasks = _Tasks(card)
    before = len(_events(repo_root, nf_id))

    with pytest.raises(needfix_store.NeedFixConflictError) as info:
        if action == "duplicate":
            needfix_store.mark_duplicate(
                repo_root, nf_id, parent_id, retire_card_fn=_retirer(repo_root, tasks)
            )
        else:
            needfix_store.resolve_verified_needfix(
                repo_root, nf_id, resolution_note="covered",
                retire_card_fn=_retirer(repo_root, tasks),
            )

    assert "needfix_close_unlaunched_card_not_unlaunched" in str(info.value)
    assert tasks.archived == []
    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "task_created"
    assert len(_events(repo_root, nf_id)) == before


def test_archive_refusal_rolls_the_needfix_back(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)
    tasks = _Tasks(_pristine(), archive_result=(False, "archive_processing_forbidden"))

    with pytest.raises(needfix_store.NeedFixConflictError) as info:
        needfix_store.resolve_verified_needfix(
            repo_root, nf_id, resolution_note="covered",
            retire_card_fn=_retirer(repo_root, tasks),
        )

    assert "archive_processing_forbidden" in str(info.value)
    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "task_created"


def test_card_shared_with_another_open_needfix_refuses(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)
    _task_created(repo_root, title="second holder of the same card")
    tasks = _Tasks(_pristine())

    with pytest.raises(needfix_store.NeedFixConflictError) as info:
        needfix_store.resolve_verified_needfix(
            repo_root, nf_id, resolution_note="covered",
            retire_card_fn=_retirer(repo_root, tasks),
        )

    assert f"needfix_close_unlaunched_card_shared:{TASK_ID}:" in str(info.value)
    assert tasks.archived == []
    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "task_created"


def test_default_without_retirer_still_refuses_task_created(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)
    parent_id = _parent(repo_root)

    with pytest.raises(needfix_store.NeedFixConflictError):
        needfix_store.resolve_verified_needfix(repo_root, nf_id, resolution_note="covered")
    with pytest.raises(needfix_store.NeedFixConflictError):
        needfix_store.mark_duplicate(repo_root, nf_id, parent_id)

    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "task_created"


def test_missing_card_refuses(repo_root: Path) -> None:
    nf_id = _task_created(repo_root)

    with pytest.raises(needfix_store.NeedFixConflictError) as info:
        needfix_store.resolve_verified_needfix(
            repo_root, nf_id, resolution_note="covered",
            retire_card_fn=_retirer(repo_root, _Tasks(None)),
        )

    assert "needfix_close_unlaunched_card_not_found" in str(info.value)
    assert needfix_store.get_needfix(repo_root, nf_id)["status"] == "task_created"


def test_core_wrappers_inject_the_card_retirer() -> None:
    assert callable(core_needfix._unlaunched_card_retirer())
