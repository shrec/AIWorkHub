"""NF-2026-02999: read_first existence preflight and read_first_remove.

1. ``create_task`` refuses a read_first entry whose path (before an optional
   ``:N`` / ``:N-M`` suffix) is not in the repository, names it, and writes no
   card; existing paths with or without a suffix still create the card.
2. The check is one shared function (``toolchain_authority.read_first_missing_entries``).
3. ``task_amend_pending(read_first_remove=[...])`` removes exactly the named
   entries from a pending card, refuses an entry not on the card by name, and
   refuses a non-pending card like every other amend field.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, core_task_create, manager_card_amend, task_store  # noqa: E402
from aiworkhub import toolchain_authority  # noqa: E402

TEST_FILE = "tests/test_widget.py"
VALIDATION = f"pytest -q {TEST_FILE}"


@pytest.fixture
def manager_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / TEST_FILE).write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("one\ntwo\nthree\n", encoding="utf-8")
    task_store.initialize_repository(root)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {"provider": "claude", "session_id": "SESSION-A", "route_state": "verified"},
    )
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *a, **k: None)
    monkeypatch.setattr(core, "_verify_coordinator_capability", lambda _runner: (True, "test_route"))
    return root


def _insert_card(repo: Path, task_id: str, **overrides: Any) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": "claude-worker",
        "topic": "coding",
        "status": "pending",
        "worker_status": "unclaimed",
        "objective": "do the thing",
        "allowed_writes": ["src/widget.py"],
        "read_first": [],
        "forbidden": [],
        "validation": [VALIDATION],
        "validation_roles": ["generic"],
        "work_kind": "generic",
        "history": [{"event": "created"}],
    }
    card.update(overrides)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at, started_at, claimed_by) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?)",
            (
                task_id, card["runner"], card["topic"], card["status"], card["worker_status"],
                json.dumps(card), "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00",
                str(overrides.get("archived_at") or ""), overrides.get("started_at"),
                overrides.get("claimed_by"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _stored(repo: Path, task_id: str) -> dict[str, Any]:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    assert row is not None
    return json.loads(row[0])


def _card_exists(repo: Path, task_id: str) -> bool:
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT 1 FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone() is not None
    finally:
        conn.close()


def _create(task_id: str, read_first: list[str]) -> dict[str, Any]:
    return core_task_create.create_task(
        task_id,
        "read_first preflight",
        "claude_opus-5",
        "coding",
        "do the thing",
        ["it works"],
        ["src/widget.py"],
        validation=[VALIDATION],
        read_first=read_first,
        required_outputs=["src/widget.py"],
        callback_required=False,
        custom_template_escape="audited_custom_unclassified",
    )


# ------------------------------------------------------- the shared check


def test_missing_entries_strip_suffix_and_name_only_absent_paths(manager_repo: Path) -> None:
    entries = [
        "docs/notes.md",
        "docs/notes.md:2",
        "docs/notes.md:1-3",
        "docs/gone.md",
        "docs/gone.md:7-9",
        "../outside.md",
        "/abs/elsewhere.md",
    ]
    assert toolchain_authority.read_first_missing_entries(manager_repo, entries) == (
        "docs/gone.md",
        "docs/gone.md:7-9",
        "../outside.md",
        "/abs/elsewhere.md",
    )
    assert toolchain_authority.read_first_missing_entries(manager_repo, []) == ()


# ------------------------------------------------------------ 1. creation


def test_create_refuses_a_missing_read_first_path_and_writes_no_card(manager_repo: Path) -> None:
    result = _create("RF_MISSING", ["docs/notes.md", "docs/gone.md:3-5"])

    assert result["ok"] is False
    assert "read_first_path_missing:docs/gone.md:3-5" in json.dumps(result)
    assert result["read_first_missing"] == ["docs/gone.md:3-5"]
    assert not _card_exists(manager_repo, "RF_MISSING")


@pytest.mark.parametrize(
    "entries", [["docs/notes.md"], ["docs/notes.md:2"], ["docs/notes.md:1-3"], []]
)
def test_create_still_accepts_existing_paths_with_or_without_suffix(
    manager_repo: Path, entries: list[str]
) -> None:
    result = _create("RF_PRESENT", entries)

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]
    # An omitted read_first is stored as the classified template's own list
    # (core_task_create.py, NF-2026-03091): the card's production write path.
    expected = entries or ["src/widget.py"]
    assert _stored(manager_repo, "RF_PRESENT")["read_first"] == expected


def test_missing_entries_exempt_paths_the_card_writes(manager_repo: Path) -> None:
    # Templates derive read_first from the card's own production/test paths;
    # a path the card's allowed_writes covers (exact or glob) is created by it.
    entries = ["src/new_mod.py", "src/new_mod.py:1-4", "tests/test_new.py", "src/other.py"]
    assert toolchain_authority.read_first_missing_entries(
        manager_repo, entries, ["src/new_mod.py", "tests/test_*.py"]
    ) == ("src/other.py",)


@pytest.mark.parametrize("entries", [["src/widget.py"], ["docs/notes.md", "src/widget.py:1-3"]])
def test_create_accepts_a_new_read_first_path_in_allowed_writes(
    manager_repo: Path, entries: list[str]
) -> None:
    assert not (manager_repo / "src" / "widget.py").exists()

    result = _create("RF_CREATES", entries)

    assert result.get("ok") is True, json.dumps(result, default=str)[:1500]
    assert _stored(manager_repo, "RF_CREATES")["read_first"] == entries


def test_create_refuses_a_missing_path_outside_allowed_writes(manager_repo: Path) -> None:
    result = _create("RF_OUTSIDE", ["src/widget.py", "src/other.py"])

    assert result["ok"] is False
    assert "read_first_path_missing:src/other.py" in json.dumps(result)
    assert result["read_first_missing"] == ["src/other.py"]
    assert not _card_exists(manager_repo, "RF_OUTSIDE")


# ------------------------------------------------------ 2. read_first_remove


def test_remove_drops_exactly_the_named_entries_and_reports_them(manager_repo: Path) -> None:
    _insert_card(
        manager_repo, "RM_1",
        read_first=["docs/notes.md", "docs/bad.md", "docs/notes.md:2"],
    )

    result = manager_card_amend.amend_pending("RM_1", read_first_remove=["docs/bad.md"])

    assert result["ok"] is True, result
    assert result["state"] == "amended"
    assert result["fields"] == ["read_first"]
    assert result["read_first_removed"] == ["docs/bad.md"]
    assert result["read_first_added"] == []
    card = _stored(manager_repo, "RM_1")
    # Exact-string removal: the same file's other spelling stays.
    assert card["read_first"] == ["docs/notes.md", "docs/notes.md:2"]
    assert card["history"][-1]["event"] == task_store.CARD_AMENDED_PENDING_EVENT
    assert card["history"][-1]["fields"] == ["read_first"]


def test_remove_and_add_in_one_call(manager_repo: Path) -> None:
    _insert_card(manager_repo, "RM_2", read_first=["docs/bad.md"])

    result = manager_card_amend.amend_pending(
        "RM_2", read_first=["docs/notes.md"], read_first_remove=["docs/bad.md"]
    )

    assert result["ok"] is True, result
    assert result["read_first_removed"] == ["docs/bad.md"]
    assert result["read_first_added"] == ["docs/notes.md"]
    assert _stored(manager_repo, "RM_2")["read_first"] == ["docs/notes.md"]


def test_remove_of_an_entry_not_on_the_card_is_refused_by_name_and_changes_nothing(
    manager_repo: Path,
) -> None:
    _insert_card(manager_repo, "RM_3", read_first=["docs/notes.md"])
    before = _stored(manager_repo, "RM_3")

    result = manager_card_amend.amend_pending(
        "RM_3", read_first_remove=["docs/notes.md", "docs/absent.md"]
    )

    assert result["ok"] is False
    assert (
        "task_amend_pending_refused:read_first_remove_not_on_card:docs/absent.md"
        in json.dumps(result)
    )
    assert _stored(manager_repo, "RM_3") == before


def test_store_refuses_a_remove_the_card_no_longer_carries(manager_repo: Path) -> None:
    _insert_card(manager_repo, "RM_4", read_first=["docs/notes.md"])

    ok, reason, _detail = task_store.amend_pending_card(
        manager_repo, "RM_4", actor="manager", read_first_remove=["docs/other.md"]
    )

    assert (ok, reason) == (False, "read_first_remove_not_on_card:docs/other.md")
    assert _stored(manager_repo, "RM_4")["read_first"] == ["docs/notes.md"]


@pytest.mark.parametrize(
    ("overrides", "refusal"),
    [
        ({"status": "processing", "worker_status": "claimed"}, "card_claimed"),
        ({"launch_request_id": "REQ-1"}, "card_already_launched"),
    ],
)
def test_remove_on_a_non_pending_card_is_refused_like_other_fields(
    manager_repo: Path, overrides: dict[str, Any], refusal: str
) -> None:
    _insert_card(manager_repo, "RM_5", read_first=["docs/bad.md"], **overrides)
    before = _stored(manager_repo, "RM_5")

    result = manager_card_amend.amend_pending("RM_5", read_first_remove=["docs/bad.md"])

    assert result["ok"] is False
    assert f"task_amend_pending_refused:{refusal}" in json.dumps(result)
    assert _stored(manager_repo, "RM_5") == before


def test_read_first_additions_stay_add_only(manager_repo: Path) -> None:
    _insert_card(manager_repo, "RM_6", read_first=["docs/notes.md"])

    result = manager_card_amend.amend_pending("RM_6", read_first=["docs/notes.md:2"])

    assert result["ok"] is True, result
    assert result["read_first_removed"] == []
    assert _stored(manager_repo, "RM_6")["read_first"] == ["docs/notes.md", "docs/notes.md:2"]
