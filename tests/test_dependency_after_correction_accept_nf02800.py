"""NF-2026-02800: a correction-accepted ``validation_failed`` card counts as done.

Card D stopped at ``validation_failed``; the manager then accepted it through a
``manager_correction`` (``correction_origin == "validation_failed"``) on the
REAL ``task_engine.accept_review`` path. The sealed ``validation_failed``
evidence omits the attempt-artifact manifest, so the accept transaction
validated the receipt against the sealed evidence PLUS the launcher-verified
manifest passed in ``evidence`` (persisted as ``accept_evidence``).

Before the fix the readiness predicate re-validated the same receipt against
the STORED ``terminal_review.evidence`` alone, so the sub-check
``_validate_accepted_outcome_receipt`` refused D with
``accepted_outcome_receipt_sealed_evidence_missing`` (no sealed manifest), and
the launch gate, the plan snapshot and autolaunch all kept D's dependents
blocked. ``aiworkhub_task_show`` brief/summary likewise kept rendering the
accepted card as its ``validation_failed_packet``.

Everything here is pure Python plus SQLite: no native git, no POSIX-only call.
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
    core,
    launch_dependency_gate,
    server,
    task_engine,
    task_store,
    validation_failed_packet,
)

RUNNER = "runner_x"
TOPIC = "topic_x"
REQUEST = "req-d"
PROMOTED = "src/promoted_by_d.txt"
BASE_OID = "b" * 40
CANDIDATE_BYTES = b"candidate written by D\n"
CORRECTED_BYTES = b"candidate corrected by the manager\n"
MANIFEST = {"schema_id": "test.attempt_artifact_manifest", "files": [PROMOTED]}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sign(unsigned: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in unsigned.items() if key not in {"receipt_id", "repository_revision"}}
    body["repository_revision"] = "sha256:" + task_engine._canonical_json_hash(
        {"base_oid": body["base_oid"], "changed_path_hashes": body["changed_path_hashes"]}
    )
    return {**body, "receipt_id": "sha256:" + task_engine._canonical_json_hash(body)}


def _correction(*, origin: bool = True) -> dict[str, Any]:
    correction: dict[str, Any] = {
        "patch_sha256": "a" * 64,
        "finding_ids": ["validation:1"],
        "paths": [PROMOTED],
        "candidate_path_hashes": {PROMOTED: _sha(CANDIDATE_BYTES)},
        "corrected_path_hashes": {PROMOTED: _sha(CORRECTED_BYTES)},
        "reason": "manager fixed the failing assertion",
    }
    if origin:
        correction["correction_origin"] = task_engine.VALIDATION_FAILED_CORRECTION_ORIGIN
    return correction


def _receipt(*, origin: bool = True) -> dict[str, Any]:
    return _sign({
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": "D",
        "request_id": REQUEST,
        "claim_epoch": 1,
        "base_oid": BASE_OID,
        "promoted_paths": [PROMOTED],
        "changed_path_hashes": {PROMOTED: _sha(CORRECTED_BYTES)},
        "attempt_artifact_manifest_id": task_engine._canonical_json_hash(MANIFEST),
        "manager_correction": _correction(origin=origin),
    })


def _red_card() -> dict[str, Any]:
    """Card D as the launcher leaves it after a ``validation_failed`` attempt."""
    return {
        "task_id": "D",
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "review",
        "worker_status": "review",
        "claim_epoch": 1,
        "allowed_writes": [PROMOTED],
        "depends_on": [],
        "terminal_review": {
            "substatus": "validation_failed",
            "request_id": REQUEST,
            "evidence": {
                "request_identity": {"request_id": REQUEST},
                "changed_paths": [PROMOTED],
                "changed_path_hashes": {PROMOTED: _sha(CANDIDATE_BYTES)},
                "workspace": {"base_oid": BASE_OID},
                "validation": [
                    {
                        "command": "python -m pytest -q tests/test_d.py",
                        "returncode": 1,
                        "stdout_tail": "FAILED tests/test_d.py::test_d - AssertionError\n",
                    }
                ],
            },
        },
    }


def _insert(repo: Path, card: dict[str, Any]) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    stamp = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at, claimed_by) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '', ?)",
            (
                card["task_id"], card["runner"], card["topic"], card["status"],
                card["worker_status"], json.dumps(card), stamp, stamp, RUNNER,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _rewrite(repo: Path, card: dict[str, Any], **columns: str) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    assignments = ", ".join(["card_json=?"] + [f"{name}=?" for name in columns])
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            f"UPDATE tasks SET {assignments} WHERE task_id=?",
            (json.dumps(card, sort_keys=True), *columns.values(), card["task_id"]),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    _insert(root, _red_card())
    return root


def _accept(repo: Path, *, receipt: dict[str, Any] | None = None) -> dict[str, Any]:
    """Accept D with a manager correction through the real accept receipt path."""
    target = repo / PROMOTED
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(CORRECTED_BYTES)
    result = task_engine.accept_review(
        repo, "D", runner=RUNNER, topic=TOPIC, request_id=REQUEST,
        evidence={"attempt_artifact_manifest": dict(MANIFEST)},
        accepted_outcome_receipt=receipt if receipt is not None else _receipt(),
    )
    assert result["ok"] is True, result
    stored = task_store.get_task(repo, "D")
    assert stored is not None
    return stored


def _dependent() -> dict[str, Any]:
    return {"task_id": "B", "runner": RUNNER, "topic": TOPIC, "depends_on": ["D"]}


def _gate_refusal(repo: Path) -> BaseException | None:
    class _Refused(Exception):
        pass

    def show(task_id: str) -> dict[str, Any]:
        card = task_store.get_task(repo, task_id)
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    try:
        launch_dependency_gate.refuse_unaccepted_dependency(
            _dependent(), show, lambda reason: _Refused(reason), repo=repo
        )
    except _Refused as exc:
        return exc
    return None


def _all_judges(repo: Path) -> tuple[str, BaseException | None, str | None, bool]:
    stored = task_store.get_task(repo, "D")
    return (
        task_engine.dependency_acceptance_refusal(repo, "D", stored),
        _gate_refusal(repo),
        launch_dependency_gate.dependency_refusal_for_plan(repo)("D"),
        core._card_dependencies_have_accepted_outcomes(_dependent(), {"D": stored}, root=repo),
    )


def test_correction_accepted_validation_failed_dependency_is_satisfied(repo: Path) -> None:
    stored = _accept(repo)

    receipt = stored["accept_evidence"]["accepted_outcome_receipt"]
    assert "manager_correction" in receipt
    assert stored["terminal_review"]["substatus"] == "validation_failed"
    assert "attempt_artifact_manifest" not in stored["terminal_review"]["evidence"]
    assert stored["accept_evidence"]["attempt_artifact_manifest"] == MANIFEST
    assert task_store.canonical_status(stored) == "finished"

    reason, gate, plan, core_ok = _all_judges(repo)
    assert reason == "", f"correction-accepted D refused: {reason}"
    assert gate is None, getattr(gate, "diagnostic", None)
    assert plan is None
    assert core_ok is True


def test_archived_after_correction_accept_stays_satisfied(repo: Path) -> None:
    stored = _accept(repo)
    _rewrite(repo, stored, archived_at="2026-02-01T00:00:00+00:00")

    reason, gate, plan, core_ok = _all_judges(repo)
    assert task_store.canonical_status(task_store.get_task(repo, "D")) == "archived"
    assert (reason, gate, plan, core_ok) == ("", None, None, True)


def test_unaccepted_red_card_is_still_refused_with_exact_string(repo: Path) -> None:
    reason, gate, plan, core_ok = _all_judges(repo)

    assert reason == "dependency_not_finished:review"
    assert gate is not None and str(gate) == "dependency_not_done:D"
    assert getattr(gate, "diagnostic")["dependency_refusal_reason"] == reason
    assert plan == f"dependency_not_done:D:{reason}"
    assert core_ok is False


def _tamper_manifest(card: dict[str, Any]) -> None:
    card["accept_evidence"]["attempt_artifact_manifest"] = {"schema_id": "forged"}


def _drop_manifest(card: dict[str, Any]) -> None:
    del card["accept_evidence"]["attempt_artifact_manifest"]


def _drop_correction_origin(card: dict[str, Any]) -> None:
    card["accept_evidence"]["accepted_outcome_receipt"] = _receipt(origin=False)


def _drop_receipt(card: dict[str, Any]) -> None:
    del card["accept_evidence"]["accepted_outcome_receipt"]


def _receipt_of_another_task(card: dict[str, Any]) -> None:
    receipt = dict(card["accept_evidence"]["accepted_outcome_receipt"])
    receipt["task_id"] = "OTHER"
    card["accept_evidence"]["accepted_outcome_receipt"] = _sign(receipt)


@pytest.mark.parametrize(
    ("corrupt", "expected"),
    [
        (_tamper_manifest, "accepted_outcome_receipt_identity_mismatch"),
        (_drop_manifest, "accepted_outcome_receipt_sealed_evidence_missing"),
        (_drop_correction_origin, "accepted_outcome_receipt_sealed_evidence_missing"),
        (_drop_receipt, "accepted_outcome_receipt_missing"),
        (_receipt_of_another_task, "accepted_outcome_receipt_identity_mismatch"),
    ],
)
def test_correction_accept_does_not_launder_unproven_evidence(
    repo: Path, corrupt: Any, expected: str
) -> None:
    stored = _accept(repo)
    corrupt(stored)
    _rewrite(repo, stored)

    reason, gate, plan, core_ok = _all_judges(repo)
    assert reason == expected
    assert gate is not None and str(gate) == "dependency_not_done:D"
    assert getattr(gate, "diagnostic")["dependency_refusal_reason"] == expected
    assert plan == f"dependency_not_done:D:{expected}"
    assert core_ok is False


@pytest.mark.parametrize("detail", ["brief", "summary"])
def test_task_show_renders_the_accepted_card_not_its_packet(repo: Path, detail: str) -> None:
    red = server.aiworkhub_task_show("D", detail=detail)
    assert red["detail"] == "validation_failed_packet"

    _accept(repo)
    shown = server.aiworkhub_task_show("D", detail=detail)

    assert shown["detail"] == detail
    rendered = json.loads(shown["stdout"])
    assert rendered["task_id"] == "D"
    assert "schema_id" not in rendered


def test_packet_predicate_keeps_red_and_unaccepted_finished_cards() -> None:
    red = _red_card()
    assert validation_failed_packet.build_packet(red) is not None
    finished_without_accept = {**red, "status": "finished", "worker_status": "done"}
    assert validation_failed_packet.build_packet(finished_without_accept) is not None
    accepted = {**finished_without_accept, "accept_evidence": {}}
    assert validation_failed_packet.build_packet(accepted) is None
    archived = {**red, "archived_at": "2026-02-01T00:00:00+00:00", "accept_evidence": {}}
    assert validation_failed_packet.build_packet(archived) is None
