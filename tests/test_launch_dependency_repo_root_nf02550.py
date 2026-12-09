"""NF-2026-02550: one accepted-dependency predicate, bound to the launching repo.

A finished predecessor with a valid ``accepted_outcome_receipt`` in a HOSTED
repository (launching repo != ``core.repo_root()``) was refused as
``dependency_not_done`` at launch and in the dependency-autolaunch reconcile
(which launches through the same preflight), while ``task_plan`` reported
``dependency_blocked_count`` 0.  Root cause: the dependency was judged against
``core.repo_root()`` instead of the launching repository.  The fix binds the
one predicate (``task_engine.dependency_acceptance_refusal``, NF-2026-02569)
to the launching repo and hands the plan snapshot the same bound predicate.

The receipts below are REAL (no validator stub) so the validator judges the
card it is handed.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    dependency_autolaunch,
    launch_dependency_gate,
    process_launcher,
    task_engine,
    task_plan,
    task_store,
)

RUNNER = "runner_x"
TOPIC = "topic_x"


def _card(task_id: str, **extra: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "pending",
        "worker_status": "unclaimed",
        "allowed_writes": [f"out/{task_id}.txt"],
    }
    card.update(extra)
    return card


def _accepted_predecessor(repo: Path, task_id: str = "A") -> dict[str, Any]:
    """A finished card whose receipt validates against ``repo`` and only ``repo``."""
    rel = f"out/{task_id}.txt"
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"accepted outcome\n")
    hashes = {rel: hashlib.sha256(target.read_bytes()).hexdigest()}
    manifest = {"attempt": 1, "task_id": task_id}
    base_oid = "b" * 40
    unsigned = {
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": task_id,
        "request_id": f"req-{task_id}",
        "claim_epoch": 1,
        "base_oid": base_oid,
        "promoted_paths": [rel],
        "changed_path_hashes": hashes,
        "attempt_artifact_manifest_id": task_engine._canonical_json_hash(manifest),
        "repository_revision": "sha256:"
        + task_engine._canonical_json_hash(
            {"base_oid": base_oid, "changed_path_hashes": hashes}
        ),
    }
    receipt = {
        **unsigned,
        "receipt_id": "sha256:" + task_engine._canonical_json_hash(unsigned),
    }
    return _card(
        task_id,
        status="finished",
        worker_status="done",
        claim_epoch=1,
        terminal_review={
            "evidence": {
                "changed_paths": [rel],
                "changed_path_hashes": hashes,
                "attempt_artifact_manifest": manifest,
                "workspace": {"base_oid": base_oid},
            }
        },
        accept_evidence={"accepted_outcome_receipt": receipt},
    )


class _Store:
    """Injectable ``show_task`` returning the FULL stored card."""

    def __init__(self, cards: dict[str, dict[str, Any]]) -> None:
        self.cards = cards

    def __call__(self, task_id: str) -> dict[str, Any]:
        card = self.cards.get(task_id)
        if card is None:
            return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}


class _GateReached(Exception):
    pass


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """(hosted launching repo, unrelated ``core.repo_root()``)."""
    hosted = tmp_path / "hosted"
    foreign = tmp_path / "foreign"
    hosted.mkdir()
    foreign.mkdir()
    # The process's real ``core.repo_root()`` is never the tmp hosted repo, so
    # the pre-fix ambient lookup reproduces without patching it (patching it
    # would also redirect unrelated config reads in the preflight).
    assert Path(core.repo_root()).resolve() != hosted.resolve()
    return hosted, foreign


@pytest.fixture
def downstream(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reached: list[str] = []

    def fake_validate_scope(repo: Path, card: dict[str, Any]) -> None:
        reached.append(str(card.get("task_id")))
        raise _GateReached()

    monkeypatch.setattr(process_launcher, "_validate_scope", fake_validate_scope)
    return reached


def _manager(repo: Path, store: _Store) -> process_launcher.ProcessManager:
    return process_launcher.ProcessManager(
        repo=repo,
        process_dir=repo / "proc",
        show_task=store,
        isolation_enabled=False,
    )


def test_hosted_accepted_predecessor_passes_launch_preflight(
    repos: tuple[Path, Path], downstream: list[str]
) -> None:
    hosted, _foreign = repos
    a = _accepted_predecessor(hosted)
    b = _card("B", depends_on=["A"])
    mgr = _manager(hosted, _Store({"A": a, "B": b}))

    with pytest.raises(_GateReached):
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    assert downstream == ["B"]


def test_predicate_is_bound_to_the_launching_repo(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    hosted, foreign = repos
    a = _accepted_predecessor(hosted)
    b = _card("B", depends_on=["A"])
    stores: dict[Path, dict[str, dict[str, Any]]] = {hosted.resolve(): {"A": a}}
    lookups: list[Path] = []

    def get_task(root: Path, task_id: str) -> dict[str, Any] | None:
        lookups.append(Path(root).resolve())
        return stores.get(Path(root).resolve(), {}).get(task_id)

    monkeypatch.setattr(task_store, "get_task", get_task)

    # The store fallback reads ONLY the bound repository: the same predecessor
    # is accepted in the hosted repo and unknown in an unrelated one, which is
    # exactly the pre-fix ambient ``core.repo_root()`` refusal.
    assert core._card_dependencies_have_accepted_outcomes(b, {}, root=hosted) is True
    assert core._card_dependencies_have_accepted_outcomes(b, {}, root=foreign) is False
    assert lookups == [hosted.resolve(), foreign.resolve()]
    # The plan predicate is bound the same way and names its sub-check.
    assert launch_dependency_gate.dependency_refusal_for_plan(hosted)("A") is None
    assert launch_dependency_gate.dependency_refusal_for_plan(foreign)("A") == (
        "dependency_not_done:A:dependency_unreadable"
    )

    seen: list[tuple[Path, str, bool]] = []
    real = task_engine.dependency_acceptance_refusal

    def spy(repo: Path, dependency_id: str, dependency: Any) -> str:
        seen.append((Path(repo), dependency_id, "accept_evidence" in dependency))
        return real(repo, dependency_id, dependency)

    monkeypatch.setattr(task_engine, "dependency_acceptance_refusal", spy)
    launch_dependency_gate.refuse_unaccepted_dependency(
        b, _Store({"A": a, "B": b}), RuntimeError, repo=hosted
    )
    # Judged once, against the launching repo, on the full stored card.
    assert seen == [(hosted, "A", True)]


def _legacy(card: dict[str, Any]) -> None:
    card.pop("accept_evidence")


def _forged(card: dict[str, Any]) -> None:
    card["accept_evidence"]["accepted_outcome_receipt"]["receipt_id"] = "sha256:" + "0" * 64


def _processing(card: dict[str, Any]) -> None:
    card.update(status="processing", worker_status="claimed")


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        # Legacy accepted card without a receipt: fail closed, by name.
        (_legacy, "accepted_outcome_receipt_missing"),
        (_forged, "accepted_outcome_receipt_id_mismatch"),
        (_processing, "dependency_not_finished:processing"),
    ],
)
def test_refusal_names_its_sub_check(
    repos: tuple[Path, Path],
    downstream: list[str],
    mutate: Any,
    expected: str,
) -> None:
    hosted, _foreign = repos
    a = _accepted_predecessor(hosted)
    mutate(a)
    b = _card("B", depends_on=["A"])
    mgr = _manager(hosted, _Store({"A": a, "B": b}))

    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    # The refusal token stays exact (NF-2026-02569 transient reason); the
    # failing sub-check is named beside it.
    assert str(excinfo.value) == "dependency_not_done:A"
    assert excinfo.value.diagnostic == {
        "dependency_id": "A",
        "dependency_refusal_reason": expected,
    }
    assert downstream == []


def test_unreadable_dependency_names_its_sub_check(
    repos: tuple[Path, Path], downstream: list[str]
) -> None:
    hosted, _foreign = repos
    b = _card("B", depends_on=["GHOST"])
    mgr = _manager(hosted, _Store({"B": b}))

    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")

    assert str(excinfo.value) == "dependency_not_done:GHOST"
    assert excinfo.value.diagnostic == {
        "dependency_id": "GHOST",
        "dependency_refusal_reason": "dependency_unreadable",
    }
    assert downstream == []


def test_dependency_refusal_stays_a_transient_autolaunch_denial() -> None:
    # The reconcile launches through the same preflight; both the launch token
    # and the plan's sub-check form classify as transient ``dependency_not_done``.
    for reason in (
        "dependency_not_done:A",
        "dependency_not_done:A:accepted_outcome_receipt_missing",
        "dependency_not_done:A:dependency_not_finished:processing",
    ):
        token = dependency_autolaunch._reason_token(reason)
        assert token == "dependency_not_done"
        assert token in dependency_autolaunch.TRANSIENT_DENIAL_REASONS


@pytest.mark.parametrize("with_receipt", [True, False])
def test_launch_gate_and_plan_snapshot_agree(
    repos: tuple[Path, Path],
    downstream: list[str],
    monkeypatch: pytest.MonkeyPatch,
    with_receipt: bool,
) -> None:
    hosted, _foreign = repos
    a = _accepted_predecessor(hosted)
    if not with_receipt:
        a.pop("accept_evidence")
    b = _card("B", depends_on=["A"])

    # Launch preflight verdict.
    mgr = _manager(hosted, _Store({"A": a, "B": b}))
    if with_receipt:
        with pytest.raises(_GateReached):
            mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")
        launch_blocked = 0
    else:
        with pytest.raises(process_launcher.LaunchRejected):
            mgr._preflight_card("B", RUNNER, TOPIC, "adapter_x")
        launch_blocked = 1

    # Plan snapshot verdict, through core's real snapshot entry point.  The
    # summary rows deliberately omit accept_evidence/terminal_review; the
    # predicate must judge the FULL stored card of the bound repository.
    summary_a = {k: v for k, v in a.items() if k not in {"accept_evidence", "terminal_review"}}
    monkeypatch.setattr(core, "repo_root", lambda: hosted)
    monkeypatch.setattr(core, "_summary_cards_for_plan", lambda: [summary_a, dict(b)])
    full = {"A": a, "B": b}
    monkeypatch.setattr(
        task_store, "get_task", lambda root, task_id: full.get(task_id) if Path(root) == hosted else None
    )
    snapshot = core.task_plan_snapshot()

    assert snapshot["dependency_blocked_count"] == launch_blocked
    assert ("B" in snapshot["ready"]) is (launch_blocked == 0)


def test_build_snapshot_without_predicate_keeps_lifecycle_semantics() -> None:
    a = _card("A", status="finished", worker_status="done")
    b = _card("B", depends_on=["A"])
    assert task_plan.build_snapshot([a, b])["dependency_blocked_count"] == 0
    refused = task_plan.build_snapshot(
        [a, b], dependency_refusal=lambda _dep_id: "missing_receipt"
    )
    assert refused["dependency_blocked_count"] == 1
    assert refused["dependency_blocked_task_ids"] == ["B"]
    assert "B" not in refused["ready"]
