"""NF-2026-01032: convert never adopts an unrelated card holding a reused id.

Measured 2026-11-28: NF-2026-01030 derived ``needfix-NF-2026-01030``, an id an
unrelated card had held (accepted and archived 2026-10-09) since a shared-DB id
remap. The read-time reconcile linked the NeedFix to that old card and the
janitor then archived the NeedFix as ``janitor:task_accepted`` -- the fix never
launched. A card accepted before the NeedFix existed is now a collision, never
an adoption, and never retires the NeedFix through an adopted link.
"""

from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

import pytest

from aiworkhub import needfix_store

_TERMINAL = frozenset({"finished", "archived"})


@pytest.fixture
def init() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        needfix_store.initialize_repository(root)
        yield root


class _FakeTaskStore:
    """Minimal task store: refuses a terminal id like the canonical store."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.create_calls: list[str] = []

    def create_task(self, card: Mapping[str, Any]) -> dict[str, Any]:
        task_id = str(card["task_id"])
        self.create_calls.append(task_id)
        existing = self.cards.get(task_id)
        if existing is not None and existing["status"] in _TERMINAL:
            return {
                "ok": False,
                "receipt_state": "existing_terminal",
                "task_id": task_id,
                "error": f"task {task_id} already exists and is terminal",
            }
        self.cards[task_id] = {
            "task_id": task_id,
            "status": "review",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        return {"ok": True, "task_id": task_id}

    def get(self, task_id: str) -> Mapping[str, Any] | None:
        return self.cards.get(task_id)

    def accept(self, task_id: str) -> None:
        self.cards[task_id].update(
            status="finished",
            accepted_at=datetime.now(timezone.utc).isoformat(),
            accepted_request_id=f"req-{task_id}",
        )


def _status(card: Mapping[str, Any]) -> str:
    return str(card["status"])


def _accepted_needfix(root: Path, title: str) -> dict[str, Any]:
    rec = needfix_store.add_needfix(root, title=title, description="d", status="accepted")
    return needfix_store.get_needfix(root, rec["id"])


def _plant_old_accepted_card(store: _FakeTaskStore, task_id: str, nf_created_at: str) -> None:
    born = datetime.fromisoformat(nf_created_at)
    store.cards[task_id] = {
        "task_id": task_id,
        "status": "finished",
        "created_at": (born - timedelta(days=50)).isoformat(),
        "accepted_at": (born - timedelta(days=49)).isoformat(),
        "accepted_request_id": "req-unrelated-old-card",
    }


def _event_names(root: Path, needfix_id: str) -> list[str]:
    return [e["event"] for e in needfix_store.list_events(root, needfix_id, limit=50)]


def _janitor(root: Path, store: _FakeTaskStore) -> dict[str, int]:
    return needfix_store.janitor_bookkeeping(
        root,
        get_task_fn=store.get,
        canonical_status_fn=_status,
        task_has_local_history_fn=lambda task_id: task_id in store.cards,
    )


def test_reused_id_is_not_adopted_and_janitor_waits_for_new_card(init: Path) -> None:
    store = _FakeTaskStore()
    nf = _accepted_needfix(init, "reused derived id")
    nfid = nf["id"]
    reused_id = needfix_store.successor_task_id(nfid, 0)
    _plant_old_accepted_card(store, reused_id, nf["created_at"])

    reconciled = needfix_store.reconcile_unlinked_needfix(
        init, get_task_fn=store.get, canonical_status_fn=_status
    )
    assert reconciled["newly_linked_count"] == 0
    row = needfix_store.get_needfix(init, nfid)
    assert row["status"] == "accepted" and row["converted_task_id"] is None
    assert "existing_task_link_claimed" not in _event_names(init, nfid)

    converted = needfix_store.convert_needfix(init, nfid, store.create_task)
    new_id = needfix_store.successor_task_id(nfid, 1)
    assert new_id != reused_id
    assert converted["converted_task_id"] == new_id
    assert converted["already_converted"] is False
    assert store.create_calls == [reused_id, new_id]
    row = needfix_store.get_needfix(init, nfid)
    assert row["status"] == "task_created" and row["converted_task_id"] == new_id
    assert store.cards[reused_id]["accepted_request_id"] == "req-unrelated-old-card"

    # The old accepted card never retires the NeedFix; the new live card does not yet.
    summary = _janitor(init, store)
    assert summary["archived"] == 0
    assert needfix_store.get_needfix(init, nfid)["status"] == "task_created"

    store.accept(new_id)
    summary = _janitor(init, store)
    assert summary["archived"] == 1
    assert needfix_store.get_needfix(init, nfid)["status"] == "archived"
    assert _event_names(init, nfid)[0] == "archived"


def test_janitor_never_archives_from_card_older_than_needfix(init: Path) -> None:
    store = _FakeTaskStore()
    nf = _accepted_needfix(init, "already mislinked before the fix")
    nfid = nf["id"]
    reused_id = needfix_store.successor_task_id(nfid, 0)
    _plant_old_accepted_card(store, reused_id, nf["created_at"])
    # The pre-fix state from the incident: an explicit link to the old card.
    needfix_store.link_existing_task(init, nfid, reused_id, store.get, _status)
    assert needfix_store.get_needfix(init, nfid)["converted_task_id"] == reused_id

    summary = _janitor(init, store)

    assert summary == {"scanned": 1, "archived": 0, "reopened": 0, "skipped": 1}
    row = needfix_store.get_needfix(init, nfid)
    assert row["status"] == "task_created" and row["converted_task_id"] == reused_id
    assert "archived" not in _event_names(init, nfid)


def test_card_from_same_needfix_is_reused_not_duplicated(init: Path) -> None:
    store = _FakeTaskStore()
    nf = _accepted_needfix(init, "legitimate own card")
    nfid = nf["id"]
    own_id = needfix_store.successor_task_id(nfid, 0)
    # Created from THIS NeedFix's life (after it), e.g. by a lost-ack convert.
    assert store.create_task({"task_id": own_id})["ok"] is True

    reconciled = needfix_store.reconcile_unlinked_needfix(
        init, get_task_fn=store.get, canonical_status_fn=_status
    )
    assert reconciled["newly_linked_count"] == 1
    assert reconciled["newly_linked"][0]["converted_task_id"] == own_id

    again = needfix_store.convert_needfix(init, nfid, store.create_task)
    assert again["converted_task_id"] == own_id
    assert again["already_converted"] is True
    assert store.create_calls == [own_id]
    assert sorted(store.cards) == [own_id]

    store.accept(own_id)
    assert _janitor(init, store)["archived"] == 1
    assert needfix_store.get_needfix(init, nfid)["status"] == "archived"


def test_idempotent_reconvert_keeps_one_card(init: Path) -> None:
    store = _FakeTaskStore()
    nfid = _accepted_needfix(init, "convert twice")["id"]
    first = needfix_store.convert_needfix(init, nfid, store.create_task)
    second = needfix_store.convert_needfix(init, nfid, store.create_task)
    assert first["converted_task_id"] == second["converted_task_id"]
    assert first["converted_task_id"] == needfix_store.successor_task_id(nfid, 0)
    assert second["already_converted"] is True
    assert len(store.create_calls) == 1


def test_card_naming_other_needfix_is_foreign_even_without_timestamps() -> None:
    foreign = needfix_store._card_foreign_to_needfix_life
    card = {"task_id": "needfix-NF-2026-00001", "needfix_id": "NF-2025-00001"}
    assert foreign(card, "NF-2026-00001", None) is True
    own = {"task_id": "needfix-NF-2026-00001", "needfix_id": "NF-2026-00001"}
    assert foreign(own, "NF-2026-00001", None) is False
    nf_born = "2026-11-28T08:29:00+00:00"
    assert foreign({"task_id": "x"}, "NF-2026-00001", nf_born) is False
    accepted_before = {"task_id": "x", "accepted_at": "2026-10-09T00:00:00Z"}
    assert foreign(accepted_before, "NF-2026-00001", nf_born) is True
    accepted_after = {"task_id": "x", "accepted_at": "2026-11-29T00:00:00Z"}
    assert foreign(accepted_after, "NF-2026-00001", nf_born) is False
    # created_at alone never refuses: synthetic/narrow cards carry no faithful one.
    created_before = {"task_id": "x", "created_at": "2026-01-01T00:00:00Z"}
    assert foreign(created_before, "NF-2026-00001", nf_born) is False


def test_janitor_still_retires_converted_card_with_backdated_acceptance(init: Path) -> None:
    # A card convert created for this NeedFix is trusted even when its recorded
    # accepted_at predates the NeedFix (synthetic or clock-skewed timestamps).
    store = _FakeTaskStore()
    nf = _accepted_needfix(init, "converted then accepted")
    nfid = nf["id"]
    task_id = needfix_store.convert_needfix(init, nfid, store.create_task)["converted_task_id"]
    store.cards[task_id].update(status="finished", accepted_at="2026-01-01T00:00:00+00:00")
    assert _janitor(init, store)["archived"] == 1
    assert needfix_store.get_needfix(init, nfid)["status"] == "archived"
