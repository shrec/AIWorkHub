"""NF-2026-02633: the dependency gate follows ``superseded_by`` to the accepted successor.

A capped card archived by a supersede carries no ``accept_evidence``; its
continuation successor ``A-c1`` does. ``B depends_on [A]`` must launch once the
successor holds a valid receipt (judged under the successor's OWN id) and must
fail closed for every other shape of the chain.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parents[0] / "src"
for _path in (str(_SRC), str(_TESTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from aiworkhub import core, task_engine, task_store  # noqa: E402
from test_launch_dependency_repo_root_nf02550 import _accepted_predecessor, _card  # noqa: E402

ARCHIVED_AT = "2026-01-01T00:00:00+00:00"


def _archived(task_id: str, superseded_by: str = "", **extra: Any) -> dict[str, Any]:
    return _card(
        task_id,
        status="superseded",
        archived_at=ARCHIVED_AT,
        superseded_by=superseded_by,
        **extra,
    )


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    cards: dict[str, dict[str, Any]] = {}

    def fake_get_task(root: Any, task_id: str, **_kw: Any) -> dict[str, Any] | None:
        return cards.get(task_id)

    monkeypatch.setattr(task_store, "get_task", fake_get_task)
    return cards


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    return root


def test_archived_superseded_resolves_to_accepted_successor(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    store["A"] = _archived("A", "A-c1")
    store["A-c1"] = _accepted_predecessor(repo, "A-c1")

    assert task_engine.dependency_acceptance_refusal(repo, "A", store["A"]) == ""
    assert core._card_dependencies_have_accepted_outcomes(
        {"depends_on": ["A"]}, {}, root=repo
    ) is True


def test_chain_of_two_successors_resolves(repo: Path, store: dict[str, dict[str, Any]]) -> None:
    store["A"] = _archived("A", "A-c1")
    store["A-c1"] = _archived("A-c1", "A-c2")
    store["A-c2"] = _accepted_predecessor(repo, "A-c2")

    assert task_engine.dependency_acceptance_refusal(repo, "A", store["A"]) == ""


def test_pending_successor_is_refused_by_name(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    store["A"] = _archived("A", "A-c1")
    store["A-c1"] = _card("A-c1")

    refusal = task_engine.dependency_acceptance_refusal(repo, "A", store["A"])
    assert refusal.startswith("dependency_superseded:A-c1:")
    assert core._card_dependencies_have_accepted_outcomes(
        {"depends_on": ["A"]}, {}, root=repo
    ) is False


def test_successor_receipt_is_bound_to_successor_id(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    # A receipt minted for another card must not satisfy the successor.
    other = _accepted_predecessor(repo, "other")
    stolen = _accepted_predecessor(repo, "A-c1")
    stolen["accept_evidence"] = other["accept_evidence"]
    store["A"] = _archived("A", "A-c1")
    store["A-c1"] = stolen

    refusal = task_engine.dependency_acceptance_refusal(repo, "A", store["A"])
    assert refusal.startswith("dependency_superseded:A-c1:")
    assert refusal != ""


def test_cycle_is_refused(repo: Path, store: dict[str, dict[str, Any]]) -> None:
    store["A"] = _archived("A", "A2")
    store["A2"] = _archived("A2", "A")

    refusal = task_engine.dependency_acceptance_refusal(repo, "A", store["A"])
    assert refusal == "dependency_superseded:A:cycle"


def test_self_supersede_is_refused(repo: Path, store: dict[str, dict[str, Any]]) -> None:
    store["A"] = _archived("A", "A")

    assert task_engine.dependency_acceptance_refusal(
        repo, "A", store["A"]
    ) == "dependency_superseded:A:cycle"


def test_unknown_successor_is_refused(repo: Path, store: dict[str, dict[str, Any]]) -> None:
    store["A"] = _archived("A", "ghost")

    assert task_engine.dependency_acceptance_refusal(
        repo, "A", store["A"]
    ) == "dependency_superseded:ghost:unknown"


def test_unreadable_successor_is_refused(
    repo: Path, store: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    store["A"] = _archived("A", "A-c1")

    def broken(root: Any, task_id: str, **_kw: Any) -> dict[str, Any] | None:
        raise task_store.TaskStoreError("boom")

    monkeypatch.setattr(task_store, "get_task", broken)
    assert task_engine.dependency_acceptance_refusal(
        repo, "A", store["A"]
    ) == "dependency_superseded:A-c1:unreadable"


def test_hop_overflow_is_refused(repo: Path, store: dict[str, dict[str, Any]]) -> None:
    hops = 12
    store["A"] = _archived("A", "H1")
    for index in range(1, hops):
        store[f"H{index}"] = _archived(f"H{index}", f"H{index + 1}")
    store[f"H{hops}"] = _accepted_predecessor(repo, f"H{hops}")

    refusal = task_engine.dependency_acceptance_refusal(repo, "A", store["A"])
    assert refusal.startswith("dependency_superseded:") and refusal.endswith(":hop_limit")


def test_archived_superseded_without_successor_stays_refused(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    store["A"] = _archived("A", "")

    assert task_engine.dependency_acceptance_refusal(
        repo, "A", store["A"]
    ) == "dependency_not_finished:archived"


def test_archived_without_accept_or_supersede_stays_refused(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    store["A"] = _card("A", status="pending", archived_at=ARCHIVED_AT)

    assert task_engine.dependency_acceptance_refusal(
        repo, "A", store["A"]
    ) == "dependency_not_finished:archived"


def test_archived_with_own_accept_keeps_its_own_receipt(
    repo: Path, store: dict[str, dict[str, Any]]
) -> None:
    # NF-2026-02580: the card's own accept wins; superseded_by is not consulted.
    a = _accepted_predecessor(repo, "A")
    a["archived_at"] = ARCHIVED_AT
    a["superseded_by"] = "ghost"
    store["A"] = a

    assert task_engine.dependency_acceptance_refusal(repo, "A", a) == ""
