"""NF-2026-02722: a destination granted to a live card is never granted to a second card.

Two cards created close together for one near-limit module were both granted
``<stem>_ext2.py``; both workers created it with different content and the second
candidate collided add/add on promotion. ``module_destination_grants`` now takes the
names other non-terminal cards hold (their granted paths, plus their not-yet-existing
``src/aiworkhub`` write paths) as already taken, and ``create_task`` passes them in.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
for _path in (_TESTS.parent / "src", _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from aiworkhub import card_contract_advice as advice  # noqa: E402
from aiworkhub import task_store  # noqa: E402

# The owner of the create fixtures; reused, never copied.
create_base = importlib.import_module("test_card_contract_advice_nf01669")
coord_repo = create_base.coord_repo

KEY = advice.MODULE_DESTINATION_GRANTS_KEY
NEAR = "src/aiworkhub/near.py"
EXT = "src/aiworkhub/near_ext.py"
EXT2 = "src/aiworkhub/near_ext2.py"
EXT3 = "src/aiworkhub/near_ext3.py"
ROOMY = "src/aiworkhub/roomy.py"
CEILING = 1000


def _seed(root: Path) -> None:
    """``near.py`` is near its ceiling and ``near_ext.py`` already exists on disk."""
    create_base._write_ratchet(root, CEILING)
    create_base._write(root / NEAR, create_base._lines(900))
    create_base._write(root / ROOMY, create_base._lines(10))
    create_base._write(root / EXT, "x = 1\n")


def _granted(res: dict[str, Any]) -> list[str]:
    assert res["ok"] is True, res
    return [grant["granted_path"] for grant in res.get(KEY, [])]


def _archive(root: Path, task_id: str) -> None:
    db_path = task_store._db_path_for(root, None)
    with sqlite3.connect(str(db_path)) as conn:
        cur = conn.execute(
            "UPDATE tasks SET archived_at=? WHERE task_id=?",
            ("2026-12-16T00:00:00+00:00", task_id),
        )
        assert cur.rowcount == 1
    stored = task_store.get_task(root, task_id)
    assert stored is not None
    assert task_store.canonical_status(stored) == "archived"


# --- module_destination_grants ---------------------------------------------------------------


def test_names_taken_elsewhere_are_skipped(tmp_path: Path) -> None:
    create_base._write_ratchet(tmp_path, CEILING)
    create_base._write(tmp_path / NEAR, create_base._lines(900))

    assert [g["granted_path"] for g in advice.module_destination_grants(tmp_path, [NEAR])] == [EXT]
    taken = [EXT, "src/aiworkhub/near_ext2.py"]
    grants = advice.module_destination_grants(tmp_path, [NEAR], taken)
    assert [g["granted_path"] for g in grants] == [EXT3]


@pytest.mark.parametrize("taken", [None, "x", 7, [None, 3, ""], {EXT}], ids=str)
def test_malformed_taken_names_change_nothing(tmp_path: Path, taken: Any) -> None:
    create_base._write_ratchet(tmp_path, CEILING)
    create_base._write(tmp_path / NEAR, create_base._lines(900))

    grants = advice.module_destination_grants(tmp_path, [NEAR], taken)

    assert [g["granted_path"] for g in grants] == [EXT]


# --- create_task -----------------------------------------------------------------------------


def test_a_second_card_for_the_same_module_gets_the_next_free_name(coord_repo: Path) -> None:
    _seed(coord_repo)

    first = create_base._create(task_id="T_FIRST")
    second = create_base._create(task_id="T_SECOND")

    assert _granted(first) == [EXT2]
    assert _granted(second) == [EXT3]
    assert json.loads(second["stdout"])["allowed_writes"] == [NEAR, EXT3]


def test_a_terminal_card_releases_its_name(coord_repo: Path) -> None:
    _seed(coord_repo)
    assert _granted(create_base._create(task_id="T_FIRST")) == [EXT2]
    _archive(coord_repo, "T_FIRST")

    second = create_base._create(task_id="T_SECOND")

    assert _granted(second) == [EXT2]
    assert not (coord_repo / EXT2).exists()


def test_a_retry_of_the_same_card_keeps_its_own_grant(coord_repo: Path) -> None:
    _seed(coord_repo)
    assert _granted(create_base._create(task_id="T_FIRST")) == [EXT2]

    retry = create_base._create(task_id="T_FIRST")

    assert retry["ok"] is True, retry
    assert retry["receipt_state"] == "existing_identical"
    assert _granted(retry) == [EXT2]


def test_a_new_module_named_by_an_open_card_is_taken(coord_repo: Path) -> None:
    _seed(coord_repo)
    opened = create_base._create(
        task_id="T_WRITER", allowed_writes=[ROOMY, EXT2], required_outputs=[ROOMY]
    )
    assert opened["ok"] is True, opened

    assert advice._live_card_destination_names(coord_repo) == [EXT2]
    assert advice._live_card_destination_names(coord_repo, "T_WRITER") == []
    assert _granted(create_base._create(task_id="T_SECOND")) == [EXT3]
    # Once that card is terminal and the file is still absent, the name is free again;
    # T_SECOND is still open, so only its own grant stays taken.
    _archive(coord_repo, "T_WRITER")
    assert advice._live_card_destination_names(coord_repo) == [EXT3]
    assert _granted(create_base._create(task_id="T_THIRD")) == [EXT2]


def test_an_existing_file_in_an_open_cards_writes_is_not_a_taken_name(coord_repo: Path) -> None:
    _seed(coord_repo)
    assert create_base._create(task_id="T_ROOMY", allowed_writes=[ROOMY], required_outputs=[ROOMY])["ok"]

    assert advice._live_card_destination_names(coord_repo) == []


def test_an_unreadable_card_store_falls_back_and_never_blocks_creation(
    coord_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(coord_repo)
    assert _granted(create_base._create(task_id="T_FIRST")) == [EXT2]

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("card store unreadable")

    monkeypatch.setattr(task_store, "list_task_cards", _boom)

    assert advice._live_card_destination_names(coord_repo) == []
    # Today's behaviour: the disk-only choice, so the second card repeats EXT2.
    assert _granted(create_base._create(task_id="T_SECOND")) == [EXT2]
