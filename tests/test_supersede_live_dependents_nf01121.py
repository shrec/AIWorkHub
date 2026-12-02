"""NF-2026-01121: supersede without a replacement refuses while live cards depend on it.

Superseding a card with no ``by`` while pending/processing/review cards list
it in ``depends_on`` used to archive it anyway, and the plan then turned every
such dependent into the permanent blocker
``__superseded_dependency_without_replacement__``. ``core.supersede_task`` now
refuses with ``superseded_live_dependents:<ids>`` and changes nothing; with
``by`` the behaviour (and every existing error string) is unchanged.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, task_plan, task_store  # noqa: E402

_LIVE_SHAPES = {
    "pending": ("pending", "unclaimed"),
    "processing": ("processing", "claimed"),
    "review": ("review", "review"),
}


def _insert_card(repo: Path, task_id: str, *, status: str = "pending",
                 worker_status: str = "unclaimed", depends_on: list[str] | None = None,
                 archived_at: str = "", **extra) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card = {
        "task_id": task_id,
        "runner": "codex_a",
        "topic": "coding",
        "allowed_writes": [],
        "depends_on": list(depends_on or []),
        "priority": "",
        "status": status,
        "worker_status": worker_status,
        **extra,
    }
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, ?)",
            (
                task_id, "codex_a", "coding", status, worker_status, json.dumps(card),
                "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", archived_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *args, **kwargs: None)
    return core.repo_root()


def _cards(repo: Path) -> dict[str, dict]:
    return {str(c["task_id"]): c for c in task_store.list_task_cards(repo, limit=5000)}


def _assert_still_live(repo: Path, task_id: str) -> None:
    card = task_store.get_task(repo, task_id)
    assert card is not None
    assert task_plan.lifecycle_state(card) != "archived"
    assert not str(card.get("archived_at") or "")
    assert str(card.get("archive_operation") or "") != "superseded"


@pytest.mark.parametrize("state", sorted(_LIVE_SHAPES))
def test_supersede_without_by_refuses_live_dependent(repo, state):
    status, worker_status = _LIVE_SHAPES[state]
    _insert_card(repo, "X")
    _insert_card(repo, "dep-live", status=status, worker_status=worker_status,
                 depends_on=["X"])
    assert task_plan.lifecycle_state(_cards(repo)["dep-live"]) == state

    result = core.supersede_task("X", reason="stale")

    assert result["ok"] is False, result
    assert result["returncode"] == 2
    assert result["stderr"].startswith("superseded_live_dependents:dep-live")
    assert "by=" in result["stderr"]
    _assert_still_live(repo, "X")


def test_refusal_names_every_live_dependent_sorted(repo):
    _insert_card(repo, "X")
    _insert_card(repo, "dep-b", depends_on=["X"])
    _insert_card(repo, "dep-a", status="processing", worker_status="claimed",
                 depends_on=["other", "X"])
    _insert_card(repo, "dep-done", status="finished", worker_status="done",
                 depends_on=["X"])
    _insert_card(repo, "other")

    result = core.supersede_task("X", reason="stale")

    assert result["ok"] is False
    head = result["stderr"].split(";", 1)[0]
    assert head == "superseded_live_dependents:dep-a,dep-b"
    _assert_still_live(repo, "X")


def test_supersede_without_by_and_no_dependents_archives(repo):
    _insert_card(repo, "X")

    result = core.supersede_task("X", reason="stale")

    assert result["ok"] is True, result
    assert result["returncode"] == 0
    assert json.loads(result["stdout"])["archive_operation"] == "superseded"


def test_supersede_without_by_ignores_done_and_archived_dependents(repo):
    _insert_card(repo, "X")
    _insert_card(repo, "dep-done", status="finished", worker_status="done",
                 depends_on=["X"])
    _insert_card(repo, "dep-archived", status="archived", worker_status="done",
                 depends_on=["X"], archived_at="2026-01-02T00:00:00+00:00")

    result = core.supersede_task("X", reason="stale")

    assert result["ok"] is True, result
    archived = task_store.get_task(repo, "X")
    assert archived["archive_operation"] == "superseded"


def test_supersede_with_by_and_live_dependents_rebinds_through_plan(repo):
    _insert_card(repo, "X")
    _insert_card(repo, "Y")
    _insert_card(repo, "dep-live", depends_on=["X"])

    result = core.supersede_task("X", reason="replaced", by="Y")

    assert result["ok"] is True, result
    cards = _cards(repo)
    assert cards["X"]["superseded_by"] == "Y"
    resolved, chain, error = task_plan.resolve_superseded_dependency("X", cards)
    assert (resolved, chain, error) == ("Y", ["X"], None)


@pytest.mark.parametrize(
    ("by", "expected"),
    [
        ("X", "superseded_replacement_self_reference"),
        ("missing", "superseded_replacement_task_not_found:missing"),
    ],
)
def test_by_validation_error_strings_unchanged(repo, by, expected):
    _insert_card(repo, "X")
    _insert_card(repo, "dep-live", depends_on=["X"])

    result = core.supersede_task("X", reason="replaced", by=by)

    assert result["ok"] is False
    assert result["returncode"] == 2
    assert result["stderr"] == expected
    _assert_still_live(repo, "X")


def test_by_cycle_error_string_unchanged(repo):
    _insert_card(repo, "X")
    _insert_card(repo, "Y", depends_on=["X"])

    result = core.supersede_task("X", reason="replaced", by="Y")

    assert result["ok"] is False
    assert result["returncode"] == 2
    assert result["stderr"].startswith("superseded_replacement_cycle_detected:")
    assert "Y" in result["stderr"].split(":", 1)[1].split(",")
    _assert_still_live(repo, "X")


def test_supersede_blocker_is_pure_and_ignores_self_and_malformed_depends_on():
    card = {"task_id": "X", "status": "pending", "depends_on": ["X"]}
    cards = {
        "X": card,
        "odd": {"task_id": "odd", "status": "pending", "depends_on": "X"},
        "done": {"task_id": "done", "status": "finished", "depends_on": ["X"]},
    }
    snapshot = json.dumps(cards, sort_keys=True)

    assert task_plan.supersede_blocker(cards, "X", card, "") is None
    assert json.dumps(cards, sort_keys=True) == snapshot

    cards["live"] = {"task_id": "live", "status": "blocked", "depends_on": [" X "]}
    blocker = task_plan.supersede_blocker(cards, "X", card, "")
    assert blocker is not None
    assert blocker.startswith("superseded_live_dependents:live;")
    assert task_plan.supersede_blocker(cards, "X", card, "bad id!") == (
        "invalid_dependency_id:bad id!"
    )
