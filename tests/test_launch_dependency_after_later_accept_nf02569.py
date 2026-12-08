"""NF-2026-02569: a later accept that edits a dependency's promoted file must not un-accept it.

Dependency readiness (``core._card_dependencies_have_accepted_outcomes``) used
to re-hash every promoted path in TODAY's canonical tree, so once a later
accepted card rewrote a file that A promoted, A was refused forever with
``accepted_outcome_receipt_canonical_hash_mismatch`` and every ``B depends_on
[A]`` launch failed ``dependency_not_done:A``. Readiness now validates A's
receipt against A's own sealed evidence; the accept-time check is unchanged.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, launch_dependency_gate, process_launcher, task_engine  # noqa: E402

RUNNER = "runner_x"
TOPIC = "topic_x"
PROMOTED = "src/promoted_by_a.txt"
BASE_OID = "b" * 40
CLAIM_EPOCH = 2
A_BYTES = b"written by A\n"
LATER_BYTES = b"rewritten by a later accepted card\n"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sign(unsigned: dict[str, Any]) -> dict[str, Any]:
    """Recompute ``repository_revision`` and ``receipt_id`` from the receipt's own fields."""
    body = {key: value for key, value in unsigned.items() if key != "receipt_id"}
    body["repository_revision"] = "sha256:" + task_engine._canonical_json_hash(
        {"base_oid": body["base_oid"], "changed_path_hashes": body["changed_path_hashes"]}
    )
    return {**body, "receipt_id": "sha256:" + task_engine._canonical_json_hash(body)}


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


def _accepted_a(repo: Path) -> dict[str, Any]:
    """Card A as ``accept_review`` leaves it: canonical holds the promoted bytes."""
    target = repo / PROMOTED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(A_BYTES)
    hashes = {PROMOTED: _sha(A_BYTES)}
    manifest = {"schema_id": "test.attempt_artifact_manifest", "files": [PROMOTED]}
    receipt = _sign({
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": "A",
        "request_id": "req-a",
        "claim_epoch": CLAIM_EPOCH,
        "base_oid": BASE_OID,
        "promoted_paths": [PROMOTED],
        "changed_path_hashes": dict(hashes),
        "attempt_artifact_manifest_id": task_engine._canonical_json_hash(manifest),
    })
    return _card(
        "A",
        status="finished",
        worker_status="done",
        claim_epoch=CLAIM_EPOCH,
        allowed_writes=[PROMOTED],
        terminal_review={
            "evidence": {
                "changed_paths": [PROMOTED],
                "changed_path_hashes": dict(hashes),
                "attempt_artifact_manifest": manifest,
                "workspace": {"base_oid": BASE_OID},
            }
        },
        accept_evidence={"accepted_outcome_receipt": receipt},
    )


def _later_accept_rewrites(repo: Path) -> None:
    (repo / PROMOTED).write_bytes(LATER_BYTES)


def _later_accept_deletes(repo: Path) -> None:
    (repo / PROMOTED).unlink()


class _Store:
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
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    # core's predicate judges dependencies against repo_root(); pin it here.
    monkeypatch.setattr(core, "repo_root", lambda: root)
    return root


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
        process_dir=repo.parent / "proc",
        show_task=store,
        isolation_enabled=False,
    )


def test_accept_time_validation_is_unchanged(repo: Path) -> None:
    a = _accepted_a(repo)
    receipt = a["accept_evidence"]["accepted_outcome_receipt"]

    validated, reason = task_engine._validate_accepted_outcome_receipt(
        repo, a, "A", "req-a", receipt
    )
    assert validated == receipt and reason == ""

    _later_accept_rewrites(repo)
    # The accept path still demands live canonical bytes equal the promotion.
    assert task_engine._validate_accepted_outcome_receipt(
        repo, a, "A", "req-a", receipt
    ) == (None, "accepted_outcome_receipt_canonical_hash_mismatch")
    # Dependency readiness judges A's own sealed evidence instead.
    assert task_engine.dependency_acceptance_refusal(repo, "A", a) == ""


@pytest.mark.parametrize("later_accept", [_later_accept_rewrites, _later_accept_deletes])
def test_dependent_launches_after_later_accept_changed_promoted_file(
    repo: Path, downstream: list[str], later_accept: Callable[[Path], None]
) -> None:
    a = _accepted_a(repo)
    b = _card("B", depends_on=["A"])
    later_accept(repo)

    assert core._card_dependencies_have_accepted_outcomes(b, {"A": a}) is True
    assert launch_dependency_gate.first_unaccepted(b, {"A": a}.get) is None
    with pytest.raises(_GateReached):
        _manager(repo, _Store({"A": a, "B": b}))._preflight_card(
            "B", RUNNER, TOPIC, "adapter_x"
        )
    assert downstream == ["B"]


def _missing_receipt(a: dict[str, Any]) -> None:
    del a["accept_evidence"]


def _forged_receipt_id(a: dict[str, Any]) -> None:
    a["accept_evidence"]["accepted_outcome_receipt"]["receipt_id"] = "sha256:" + "0" * 64


def _tampered_changed_path_hashes(a: dict[str, Any]) -> None:
    # Self-consistent forgery: revision and receipt_id are recomputed, so only
    # the binding to A's sealed evidence can catch it.
    receipt = a["accept_evidence"]["accepted_outcome_receipt"]
    receipt["changed_path_hashes"] = {PROMOTED: _sha(LATER_BYTES)}
    a["accept_evidence"]["accepted_outcome_receipt"] = _sign(receipt)


def _sealed_set_disagrees_with_hashes(a: dict[str, Any]) -> None:
    # Sealed evidence and receipt agree on hashes for a path that is not in the
    # promoted set: the promoted-set binding still refuses it.
    extra = "src/unpromoted.txt"
    sealed = a["terminal_review"]["evidence"]
    sealed["changed_path_hashes"] = {**sealed["changed_path_hashes"], extra: _sha(b"x")}
    receipt = a["accept_evidence"]["accepted_outcome_receipt"]
    receipt["changed_path_hashes"] = dict(sealed["changed_path_hashes"])
    a["accept_evidence"]["accepted_outcome_receipt"] = _sign(receipt)


def _not_finished(a: dict[str, Any]) -> None:
    a["status"] = "processing"
    a["worker_status"] = "claimed"


@pytest.mark.parametrize(
    ("corrupt", "reason"),
    [
        (_missing_receipt, "accepted_outcome_receipt_missing"),
        (_forged_receipt_id, "accepted_outcome_receipt_id_mismatch"),
        (_tampered_changed_path_hashes, "accepted_outcome_receipt_identity_mismatch"),
        (_sealed_set_disagrees_with_hashes, "accepted_outcome_receipt_promoted_set_mismatch"),
        (_not_finished, "dependency_not_finished:processing"),
    ],
)
def test_unaccepted_dependency_is_still_refused(
    repo: Path,
    downstream: list[str],
    corrupt: Callable[[dict[str, Any]], None],
    reason: str,
) -> None:
    a = _accepted_a(repo)
    corrupt(a)
    b = _card("B", depends_on=["A"])
    _later_accept_rewrites(repo)

    assert core._card_dependencies_have_accepted_outcomes(b, {"A": a}) is False
    assert task_engine.dependency_acceptance_refusal(repo, "A", a) == reason
    with pytest.raises(process_launcher.LaunchRejected) as excinfo:
        _manager(repo, _Store({"A": a, "B": b}))._preflight_card(
            "B", RUNNER, TOPIC, "adapter_x"
        )
    assert str(excinfo.value) == "dependency_not_done:A"
    assert excinfo.value.diagnostic == {
        "dependency_id": "A",
        "dependency_refusal_reason": reason,
    }
    assert downstream == []


def test_launch_reply_names_the_inner_refusal_reason(
    repo: Path, downstream: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *a, **k: None)
    a = _accepted_a(repo)
    _forged_receipt_id(a)
    b = _card("B", depends_on=["A"])
    mgr = _manager(repo, _Store({"A": a, "B": b}))

    def no_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("provider process must not be spawned")

    monkeypatch.setattr(mgr, "_popen", no_spawn, raising=False)

    result = mgr._launch_direct_for_tests(
        task_id="B", runner=RUNNER, topic=TOPIC, adapter_id="adapter_x"
    )

    assert result["ok"] is False
    assert result["state"] == "blocked"
    assert result["blocked_reason"] == "dependency_not_done:A"
    assert result["diagnostic"] == {
        "dependency_id": "A",
        "dependency_refusal_reason": "accepted_outcome_receipt_id_mismatch",
    }
    assert downstream == []


@pytest.mark.parametrize(
    ("depends_on", "blocking", "reason"),
    [
        ("A", launch_dependency_gate.MALFORMED_DEPENDS_ON, "malformed_depends_on"),
        ([" "], launch_dependency_gate.BLANK_DEPENDENCY_ID, "blank_dependency_id"),
        (["GHOST"], "GHOST", "dependency_unreadable"),
    ],
)
def test_gate_names_placeholder_and_unreadable_reasons(
    repo: Path, depends_on: Any, blocking: str, reason: str
) -> None:
    b = _card("B", depends_on=depends_on)
    with pytest.raises(RuntimeError) as excinfo:
        launch_dependency_gate.refuse_unaccepted_dependency(
            b, _Store({"B": b}), RuntimeError
        )
    assert str(excinfo.value) == f"dependency_not_done:{blocking}"
    assert getattr(excinfo.value, "diagnostic") == {
        "dependency_id": blocking,
        "dependency_refusal_reason": reason,
    }
