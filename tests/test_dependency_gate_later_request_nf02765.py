"""NF-2026-02765: an ACCEPTED dependency stays satisfied after a later request.

Card D was accepted by request ``req-d`` (receipt in ``accept_evidence``). A
later request ``req-d2`` then re-claimed it (an auto-returned retry whose
terminal state is ``validation_failed``): the card left ``finished`` and its
``terminal_review`` now holds req-d2's packet. The launch gate, the plan
snapshot's ``dependency_refusal`` and ``core._card_dependencies_have_accepted_outcomes``
must all judge D by its accepted outcome through the one predicate
``task_engine.dependency_acceptance_refusal``, never by the latest packet.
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

from aiworkhub import core, launch_dependency_gate, task_engine  # noqa: E402

RUNNER = "runner_x"
TOPIC = "topic_x"
PROMOTED = "src/promoted_by_d.txt"
BASE_OID = "b" * 40
D_BYTES = b"written by D\n"


def _sign(unsigned: dict[str, Any]) -> dict[str, Any]:
    body = {key: value for key, value in unsigned.items() if key != "receipt_id"}
    body["repository_revision"] = "sha256:" + task_engine._canonical_json_hash(
        {"base_oid": body["base_oid"], "changed_path_hashes": body["changed_path_hashes"]}
    )
    return {**body, "receipt_id": "sha256:" + task_engine._canonical_json_hash(body)}


def _accepted_d() -> dict[str, Any]:
    """Card D exactly as ``accept_review`` leaves it."""
    hashes = {PROMOTED: hashlib.sha256(D_BYTES).hexdigest()}
    manifest = {"schema_id": "test.attempt_artifact_manifest", "files": [PROMOTED]}
    receipt = _sign({
        "schema_id": task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA,
        "task_id": "D",
        "request_id": "req-d",
        "claim_epoch": 1,
        "base_oid": BASE_OID,
        "promoted_paths": [PROMOTED],
        "changed_path_hashes": dict(hashes),
        "attempt_artifact_manifest_id": task_engine._canonical_json_hash(manifest),
    })
    return {
        "task_id": "D",
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "finished",
        "worker_status": "done",
        "claim_epoch": 1,
        "allowed_writes": [PROMOTED],
        "accepted_request_id": "req-d",
        "terminal_review": {
            "substatus": "review_ready",
            "request_id": "req-d",
            "evidence": {
                "request_identity": {"request_id": "req-d"},
                "changed_paths": [PROMOTED],
                "changed_path_hashes": dict(hashes),
                "attempt_artifact_manifest": manifest,
                "workspace": {"base_oid": BASE_OID},
            },
        },
        "accept_evidence": {"accepted_outcome_receipt": receipt},
    }


def _later_failed_request(card: dict[str, Any], *, status: str = "review") -> dict[str, Any]:
    """The same card after req-d2 re-claimed it and failed validation."""
    card = json.loads(json.dumps(card))
    card["status"] = status
    card["worker_status"] = status
    card["claim_epoch"] = 2
    card["prior_auto_returns"] = 1
    card["terminal_review"] = {
        "substatus": "validation_failed",
        "request_id": "req-d2",
        "claim_epoch": 2,
        "evidence": {
            "request_identity": {"request_id": "req-d2"},
            "changed_paths": ["src/other.txt"],
            "changed_path_hashes": {"src/other.txt": "0" * 64},
            "workspace": {"base_oid": "c" * 40},
        },
    }
    return card


def _dependent() -> dict[str, Any]:
    return {"task_id": "B", "runner": RUNNER, "topic": TOPIC, "depends_on": ["D"]}


def _gate_refusal(repo: Path, dependency: dict[str, Any]) -> BaseException | None:
    class _Refused(Exception):
        pass

    def show(task_id: str) -> dict[str, Any]:
        return {"returncode": 0, "stdout": json.dumps(dependency), "stderr": ""}

    try:
        launch_dependency_gate.refuse_unaccepted_dependency(
            _dependent(), show, lambda reason: _Refused(reason), repo=repo
        )
    except _Refused as exc:
        return exc
    return None


def _plan_refusal(
    repo: Path, dependency: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> str | None:
    monkeypatch.setattr(
        launch_dependency_gate.task_store, "get_task", lambda root, task_id: dependency
    )
    return launch_dependency_gate.dependency_refusal_for_plan(repo)("D")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(core, "repo_root", lambda: root)
    return root


def test_accepted_dependency_alone_is_satisfied(repo: Path) -> None:
    assert task_engine.dependency_acceptance_refusal(repo, "D", _accepted_d()) == ""


@pytest.mark.parametrize("status", ["review", "pending", "processing", "finished"])
def test_gate_plan_and_core_agree_after_later_failed_request(
    repo: Path, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    dependency = _later_failed_request(_accepted_d(), status=status)

    reason = task_engine.dependency_acceptance_refusal(repo, "D", dependency)
    assert reason == "", f"accepted D refused after a later request: {reason}"
    assert _gate_refusal(repo, dependency) is None
    assert _plan_refusal(repo, dependency, monkeypatch) is None
    assert core._card_dependencies_have_accepted_outcomes(
        _dependent(), {"D": dependency}, root=repo
    ) is True


def _unaccepted_pending() -> dict[str, Any]:
    card = _accepted_d()
    for key in ("accept_evidence", "accepted_request_id"):
        del card[key]
    card["status"] = "pending"
    card["worker_status"] = "unclaimed"
    return card


def test_unaccepted_dependency_is_still_refused_with_unchanged_string(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dependency = _unaccepted_pending()

    exc = _gate_refusal(repo, dependency)
    assert exc is not None and str(exc) == "dependency_not_done:D"
    assert getattr(exc, "diagnostic")["dependency_refusal_reason"] == (
        "dependency_not_finished:pending"
    )
    assert _plan_refusal(repo, dependency, monkeypatch) == (
        "dependency_not_done:D:dependency_not_finished:pending"
    )
    assert core._card_dependencies_have_accepted_outcomes(
        _dependent(), {"D": dependency}, root=repo
    ) is False


def _forged_receipt_id(card: dict[str, Any]) -> None:
    card["accept_evidence"]["accepted_outcome_receipt"]["receipt_id"] = "sha256:" + "0" * 64


def _tampered_hashes(card: dict[str, Any]) -> None:
    receipt = card["accept_evidence"]["accepted_outcome_receipt"]
    receipt["changed_path_hashes"] = {PROMOTED: "1" * 64}


def _receipt_of_another_request(card: dict[str, Any]) -> None:
    card["accepted_request_id"] = "req-other"


def _no_accepted_request_id(card: dict[str, Any]) -> None:
    del card["accepted_request_id"]


@pytest.mark.parametrize(
    ("corrupt", "reason"),
    [
        (_forged_receipt_id, "accepted_outcome_receipt_id_mismatch"),
        (_tampered_hashes, "accepted_outcome_receipt_revision_mismatch"),
        (_receipt_of_another_request, "dependency_not_finished:review"),
        (_no_accepted_request_id, "dependency_not_finished:review"),
    ],
)
def test_later_request_does_not_launder_an_unproven_accept(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt: Callable[[dict[str, Any]], None],
    reason: str,
) -> None:
    dependency = _later_failed_request(_accepted_d())
    corrupt(dependency)

    assert task_engine.dependency_acceptance_refusal(repo, "D", dependency) == reason
    exc = _gate_refusal(repo, dependency)
    assert exc is not None and str(exc) == "dependency_not_done:D"
    assert getattr(exc, "diagnostic")["dependency_refusal_reason"] == reason
    assert _plan_refusal(repo, dependency, monkeypatch) == f"dependency_not_done:D:{reason}"
