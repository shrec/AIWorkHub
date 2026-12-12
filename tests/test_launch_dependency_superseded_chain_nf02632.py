"""NF-2026-02632: the launch gate follows the superseded chain like the plan.

Two dependency judges disagreed on a dependent of a continued (``-c<N>``) or
superseded card:

* ``task_plan.build_snapshot`` rewrote an archived superseded predecessor to
  its successor, while ``launch_dependency_gate.first_unaccepted`` judged the
  RAW id (archived, never accepted) and refused ``dependency_not_done`` forever;
* when the successor was itself accepted and later archived, the shared
  resolver stopped with ``__archived_dependency_not_superseded__`` so both
  judges refused although the work had landed.

Both now walk the one resolver (``task_plan.resolve_superseded_dependency``)
and judge the RESOLVED card with the unchanged acceptance predicate.  Cards
are real ``task_store`` rows in a tmp repository; receipts are real (no
validator stub).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    launch_dependency_gate,
    process_launcher,
    task_engine,
    task_plan,
    task_store,
)

NOW = "2026-12-12T00:00:00+00:00"
RUNNER = "claude_coding"
TOPIC = "coding"
PRED = "needfix-NF-2026-90502"
SUCC = "needfix-NF-2026-90502-c1"
DEPENDENT = "needfix-NF-2026-90535"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    return root


def _insert(root: Path, task_id: str, *, status: str, worker_status: str,
            card: dict[str, Any] | None = None) -> None:
    payload = {"allowed_writes": [f"out/{task_id}.txt"], **(card or {})}
    readiness = task_store.storage_readiness(root)
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, RUNNER, TOPIC, "solo", status, worker_status, "normal",
             "obj", json.dumps(payload), NOW, NOW, None),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_accepted(root: Path, task_id: str, *, with_receipt: bool = True) -> None:
    """A finished card whose accepted-outcome receipt validates against ``root``."""
    rel = f"out/{task_id}.txt"
    target = root / rel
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
    receipt = {**unsigned, "receipt_id": "sha256:" + task_engine._canonical_json_hash(unsigned)}
    card: dict[str, Any] = {
        "claim_epoch": 1,
        "terminal_review": {
            "evidence": {
                "changed_paths": [rel],
                "changed_path_hashes": hashes,
                "attempt_artifact_manifest": manifest,
                "workspace": {"base_oid": base_oid},
            }
        },
    }
    if with_receipt:
        card["accept_evidence"] = {"accepted_outcome_receipt": receipt}
    _insert(root, task_id, status="finished", worker_status="done", card=card)


def _archive(root: Path, task_id: str, *, superseded_by: str = "") -> None:
    if superseded_by:
        ok, state = task_store.archive_task(
            root, task_id, actor="test", reason=f"superseded_by:{superseded_by}",
            operation="superseded", superseded_by=superseded_by,
        )
    else:
        ok, state = task_store.archive_task(root, task_id, actor="test", reason="closed")
    assert ok, state


def _dependent(root: Path, *depends_on: str) -> dict[str, Any]:
    _insert(root, DEPENDENT, status="pending", worker_status="unclaimed",
            card={"depends_on": list(depends_on)})
    card = task_store.get_task(root, DEPENDENT)
    assert card is not None
    return card


def _show_task(root: Path):
    def show(task_id: str) -> dict[str, Any]:
        card = task_store.get_task(root, task_id)
        if card is None:
            return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    return show


def _load(root: Path):
    return lambda task_id: task_store.get_task(root, task_id) or {}


def _launch_refusal(root: Path, card: dict[str, Any]) -> RuntimeError | None:
    try:
        launch_dependency_gate.refuse_unaccepted_dependency(
            card, _show_task(root), RuntimeError, repo=root
        )
    except RuntimeError as exc:
        return exc
    return None


def _snapshot(root: Path) -> dict[str, Any]:
    return task_plan.build_snapshot(
        task_store.list_task_cards(root, limit=5000),
        dependency_refusal=launch_dependency_gate.dependency_refusal_for_plan(root),
    )


def _assert_judges_agree(root: Path, card: dict[str, Any], *, launches: bool) -> None:
    first = launch_dependency_gate.first_unaccepted(card, _load(root), repo=root)
    snapshot = _snapshot(root)
    if launches:
        assert first is None
        assert _launch_refusal(root, card) is None
        assert DEPENDENT not in snapshot["dependency_blocked_task_ids"]
        assert DEPENDENT in snapshot["ready"]
    else:
        # The refusal string names the RAW depends_on id, never the successor.
        assert first == PRED
        exc = _launch_refusal(root, card)
        assert exc is not None and str(exc) == f"dependency_not_done:{PRED}"
        assert DEPENDENT in snapshot["dependency_blocked_task_ids"]
        assert DEPENDENT not in snapshot["ready"]


# --- (a) superseded -> accepted successor -------------------------------------


def test_superseded_dependency_with_accepted_successor_launches(repo: Path) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC)
    _archive(repo, PRED, superseded_by=SUCC)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=True)
    snapshot = _snapshot(repo)
    assert snapshot["dependency_replacements"][DEPENDENT][PRED] == {
        "chain": [PRED],
        "resolved_to": SUCC,
    }


def test_superseded_dependency_passes_the_real_launch_preflight(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC)
    _archive(repo, PRED, superseded_by=SUCC)
    _dependent(repo, PRED)
    reached: list[str] = []

    class _GateReached(Exception):
        pass

    def fake_validate_scope(_repo: Path, card: dict[str, Any]) -> None:
        reached.append(str(card.get("task_id")))
        raise _GateReached()

    monkeypatch.setattr(process_launcher, "_validate_scope", fake_validate_scope)
    mgr = process_launcher.ProcessManager(
        repo=repo,
        process_dir=repo / "proc",
        show_task=_show_task(repo),
        isolation_enabled=False,
    )
    with pytest.raises(_GateReached):
        mgr._preflight_card(DEPENDENT, RUNNER, TOPIC, "adapter_x")
    assert reached == [DEPENDENT]


def test_superseded_dependency_with_receiptless_successor_is_refused_by_both(
    repo: Path,
) -> None:
    # NF-2026-02550 legacy rule: finished without accepted_outcome_receipt
    # fails closed, through the chain too.
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC, with_receipt=False)
    _archive(repo, PRED, superseded_by=SUCC)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic") == {
        "dependency_id": PRED,
        "dependency_refusal_reason": "accepted_outcome_receipt_missing",
        "resolved_dependency_id": SUCC,
        "superseded_chain": [PRED],
    }


# --- (b) superseded -> successor accepted, then archived ----------------------


def test_superseded_dependency_with_archived_after_accept_successor_launches(
    repo: Path,
) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC)
    _archive(repo, PRED, superseded_by=SUCC)
    _archive(repo, SUCC)
    stored = task_store.get_task(repo, SUCC)
    assert stored is not None and stored["status"] == "archived"
    assert stored["worker_status"] == "done" and stored.get("accept_evidence")
    card = _dependent(repo, PRED)

    assert task_plan.resolve_superseded_dependency(
        PRED, {c["task_id"]: c for c in task_store.list_task_cards(repo, limit=5000)}
    ) == (SUCC, [PRED], None)
    _assert_judges_agree(repo, card, launches=True)
    snapshot = _snapshot(repo)
    assert DEPENDENT not in snapshot["dependency_resolution_errors"]
    assert not any(
        "__archived_dependency_not_superseded__" in blocker
        for blockers in snapshot["blockers"].values()
        for blocker in blockers
    )


def test_archived_after_landing_successor_without_receipt_is_refused_by_both(
    repo: Path,
) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC, with_receipt=False)
    _archive(repo, PRED, superseded_by=SUCC)
    _archive(repo, SUCC)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    assert _snapshot(repo)["blockers"][DEPENDENT] == [SUCC]
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic")["dependency_refusal_reason"] == (
        "dependency_not_finished:archived"
    )


# --- (c) superseded -> unaccepted successor ----------------------------------


@pytest.mark.parametrize(
    ("status", "worker_status", "reason"),
    [
        ("pending", "unclaimed", "dependency_not_finished:pending"),
        ("processing", "claimed", "dependency_not_finished:processing"),
    ],
)
def test_superseded_dependency_with_unaccepted_successor_is_refused(
    repo: Path, status: str, worker_status: str, reason: str
) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert(repo, SUCC, status=status, worker_status=worker_status)
    _archive(repo, PRED, superseded_by=SUCC)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    assert _snapshot(repo)["blockers"][DEPENDENT] == [SUCC]
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic") == {
        "dependency_id": PRED,
        "dependency_refusal_reason": reason,
        "resolved_dependency_id": SUCC,
        "superseded_chain": [PRED],
    }


# --- (d) broken chains fail closed -------------------------------------------


def test_superseded_dependency_with_missing_successor_is_refused(repo: Path) -> None:
    ghost = "needfix-NF-2026-90502-c9"
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _archive(repo, PRED, superseded_by=ghost)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    assert _snapshot(repo)["blockers"][DEPENDENT] == [
        f"__superseded_replacement_not_found__:{ghost}"
    ]
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic") == {
        "dependency_id": PRED,
        "dependency_refusal_reason": "__superseded_replacement_not_found__",
        "resolved_dependency_id": None,
        "superseded_chain": [PRED],
    }


def test_superseded_cycle_is_refused(repo: Path) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert(repo, SUCC, status="pending", worker_status="unclaimed")
    _archive(repo, PRED, superseded_by=SUCC)
    _archive(repo, SUCC, superseded_by=PRED)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    assert _snapshot(repo)["blockers"][DEPENDENT] == [
        f"__superseded_replacement_cycle__:{PRED}"
    ]
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic")["dependency_refusal_reason"] == (
        "__superseded_replacement_cycle__"
    )
    assert getattr(exc, "diagnostic")["superseded_chain"] == [PRED, SUCC]


# --- (e) archived without landing stays refused ------------------------------


def test_archived_never_landed_dependency_is_still_refused_by_both(repo: Path) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _archive(repo, PRED)
    card = _dependent(repo, PRED)

    _assert_judges_agree(repo, card, launches=False)
    assert _snapshot(repo)["blockers"][DEPENDENT] == [
        f"__archived_dependency_not_superseded__:{PRED}"
    ]
    exc = _launch_refusal(repo, card)
    assert getattr(exc, "diagnostic") == {
        "dependency_id": PRED,
        "dependency_refusal_reason": "__archived_dependency_not_superseded__",
        "resolved_dependency_id": None,
        "superseded_chain": [PRED],
    }


# --- resolver contract (pure) -------------------------------------------------


def _archived(task_id: str, **extra: Any) -> dict[str, Any]:
    return {"task_id": task_id, "status": "archived", "archived_at": NOW, **extra}


def test_resolver_stops_at_a_landed_archive_and_keeps_every_other_error() -> None:
    landed = _archived(SUCC, worker_status="done", archive_operation="archived")
    superseded = _archived(PRED, worker_status="unclaimed", archive_operation="superseded",
                           superseded_by=SUCC)
    resolve = task_plan.resolve_superseded_dependency

    assert resolve(PRED, {PRED: superseded, SUCC: landed}) == (SUCC, [PRED], None)
    assert resolve(SUCC, {SUCC: landed}) == (SUCC, [], None)
    abandoned = {**landed, "worker_status": "review"}
    assert resolve(PRED, {PRED: superseded, SUCC: abandoned}) == (
        None, [PRED, SUCC], f"__archived_dependency_not_superseded__:{SUCC}"
    )
    assert resolve(PRED, {PRED: superseded}) == (
        None, [PRED], f"__superseded_replacement_not_found__:{SUCC}"
    )


def test_lazy_loading_visits_only_the_chain(repo: Path) -> None:
    _insert(repo, PRED, status="pending", worker_status="unclaimed")
    _insert_accepted(repo, SUCC)
    _archive(repo, PRED, superseded_by=SUCC)
    card = _dependent(repo, PRED)
    _insert(repo, "needfix-NF-2026-90999", status="pending", worker_status="unclaimed")
    loads: list[str] = []

    def load(task_id: str) -> dict[str, Any]:
        loads.append(task_id)
        return task_store.get_task(repo, task_id) or {}

    assert launch_dependency_gate.first_unaccepted(card, load, repo=repo) is None
    assert loads == [PRED, SUCC]
