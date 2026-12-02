"""NF-2026-01103: a measured manager correction survives the receipt binding.

NF-2026-02304 lets a ``manager_correction`` carry ``finding_ids=[]`` when a
valid ``manager_measured`` {command, failing_output} is given; the accept path
records its digest as ``manager_measured_sha256``. The post-promotion receipt
binding (``process_launcher_acceptance._correction_mismatch_field``) still
returned ``finding_ids`` for every empty list, so each measured correction
failed with ``manager_correction_receipt_mismatch:finding_ids`` (measured in a
hosted project 2026-12-02).

The end-to-end cases reuse -- by import, not by copy -- the fixture of
``tests/test_accept_with_manager_correction_nf01436.py``: the real
``process_launcher_accept_review.accept_review`` against a real ``task_store``
and the real, unmodified ``task_engine.accept_review`` guard.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _entry in (_SRC, _TESTS):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from aiworkhub import (  # noqa: E402
    process_launcher_accept_review,
    process_launcher_acceptance,
    task_engine,
    task_store,
)
from aiworkhub.worker_workspace import WorkspaceError  # noqa: E402

# The single owner of the accept fixture; only helpers and constants are read
# from it, so pytest never collects its tests a second time from this module.
_base = importlib.import_module("test_accept_with_manager_correction_nf01436")

TARGET = _base.TARGET
CANDIDATE_DIGEST = _base.CANDIDATE_DIGEST
CORRECTED_DIGEST = _base.CORRECTED_DIGEST

MEASURED = {
    "command": "python -m pytest -q tests/test_widget.py",
    "failing_output": "E   duplicate test def: test_widget shadows the first body",
}
MEASURED_SHA256, _MEASURED_REASON = process_launcher_accept_review.manager_measured_digest(
    MEASURED
)
_ABSENT = object()


def test_measured_fixture_is_a_valid_manager_measured_object() -> None:
    assert set(MEASURED) == set(process_launcher_accept_review.MANAGER_MEASURED_FIELDS)
    assert _MEASURED_REASON == ""
    assert len(MEASURED_SHA256) == 64


# ---------------------------------------------------------------------------
# (1) end to end: manager_measured + finding_ids=[] accepts.
# ---------------------------------------------------------------------------
def test_measured_correction_with_empty_finding_ids_accepts_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A measured correction names no finding and lifts no reviewer blocker, so
    # the reviewer reports none: the only thing under test is the correction.
    manager = _base._accept_env(tmp_path, monkeypatch, findings=[], dispositions=[])

    result = _base._accept(
        manager,
        manager_correction={
            "patch": _base._patch(),
            "finding_ids": [],
            "manager_measured": dict(MEASURED),
            "reason": "manager measured the duplicate test def failing",
        },
    )

    assert result.get("ok") is True, result.get("error")
    assert result["promoted_paths"] == [TARGET]
    assert (manager.repo / TARGET).read_text(encoding="utf-8") == _base.CORRECTED

    receipt = result["accepted_outcome_receipt"]
    correction = receipt["manager_correction"]
    assert correction["finding_ids"] == []
    assert correction["manager_measured_sha256"] == MEASURED_SHA256
    assert correction["candidate_path_hashes"] == {TARGET: CANDIDATE_DIGEST}
    assert correction["corrected_path_hashes"] == {TARGET: CORRECTED_DIGEST}

    card = task_store.get_task(manager.repo, _base.TASK_ID)
    assert card["status"] == "finished"
    assert (
        card["accept_evidence"]["accepted_outcome_receipt"]["manager_correction"]
        == correction
    )


# ---------------------------------------------------------------------------
# (2) end to end: empty finding_ids WITHOUT manager_measured still refuses.
# ---------------------------------------------------------------------------
def test_empty_finding_ids_without_manager_measured_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _base._accept_env(tmp_path, monkeypatch, findings=[], dispositions=[])

    result = _base._accept(
        manager,
        manager_correction={"patch": _base._patch(), "finding_ids": []},
    )

    assert result["ok"] is False
    assert result["error"] == "manager_correction_invalid:finding_ids_empty"
    assert result["promoted_paths"] == []
    assert manager.promoted == []
    assert not (manager.repo / TARGET).exists()
    assert task_store.get_task(manager.repo, _base.TASK_ID)["status"] == "review"


# ---------------------------------------------------------------------------
# The receipt binding itself (process_launcher_acceptance), without the guard.
# ---------------------------------------------------------------------------
def _record(**overrides: object) -> dict:
    record: dict = {
        "patch_sha256": hashlib.sha256(_base._patch().encode("utf-8")).hexdigest(),
        "finding_ids": [],
        "paths": [TARGET],
        "candidate_path_hashes": {TARGET: CANDIDATE_DIGEST},
        "corrected_path_hashes": {TARGET: CORRECTED_DIGEST},
        "reason": "measured",
        "manager_measured_sha256": MEASURED_SHA256,
    }
    record.update(overrides)
    return {key: value for key, value in record.items() if value is not _ABSENT}


def test_binding_accepts_empty_finding_ids_with_a_measured_digest() -> None:
    process_launcher_acceptance.verify_manager_correction_candidate(
        _record(), {TARGET: CORRECTED_DIGEST}
    )


@pytest.mark.parametrize(
    "overrides, field",
    [
        pytest.param({"manager_measured_sha256": _ABSENT}, "finding_ids", id="no_digest"),
        pytest.param(
            {"manager_measured_sha256": "g" * 64}, "manager_measured_sha256", id="not_hex"
        ),
        pytest.param(
            {"manager_measured_sha256": "a" * 63}, "manager_measured_sha256", id="short"
        ),
        pytest.param(
            {"manager_measured_sha256": "sha256:" + "a" * 64},
            "manager_measured_sha256",
            id="prefixed",
        ),
        pytest.param(
            {"manager_measured_sha256": ""}, "manager_measured_sha256", id="empty"
        ),
    ],
)
def test_binding_refuses_empty_finding_ids_without_a_valid_digest(
    overrides: dict, field: str
) -> None:
    with pytest.raises(WorkspaceError) as caught:
        process_launcher_acceptance.verify_manager_correction_candidate(
            _record(**overrides), {TARGET: CORRECTED_DIGEST}
        )
    assert str(caught.value) == (
        f"{process_launcher_acceptance.MANAGER_CORRECTION_RECEIPT_MISMATCH}:{field}"
    )


def test_receipt_identity_keeps_manager_measured_sha256(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / TARGET).parent.mkdir(parents=True)
    (repo / TARGET).write_bytes(_base.CORRECTED.encode("utf-8"))

    def _receipt(correction: dict) -> dict:
        return process_launcher_acceptance.accepted_outcome_receipt(
            repo,
            task_id=_base.TASK_ID,
            request_id=_base.REQUEST_ID,
            claim_epoch=_base.CLAIM_EPOCH,
            base_oid=_base.BASE_OID,
            promoted_paths=[TARGET],
            changed_path_hashes={TARGET: CORRECTED_DIGEST},
            attempt_artifact_manifest=_base._manifest(),
            manager_correction=correction,
        )

    receipt = _receipt(_record())
    assert receipt["schema_id"] == task_engine.ACCEPTED_OUTCOME_RECEIPT_SCHEMA
    correction = receipt["manager_correction"]
    assert correction["finding_ids"] == []
    assert correction["manager_measured_sha256"] == MEASURED_SHA256
    # ``receipt_id`` covers the measured digest.
    unsigned = {key: value for key, value in receipt.items() if key != "receipt_id"}
    assert receipt["receipt_id"] == "sha256:" + hashlib.sha256(
        json.dumps(
            unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()

    # Without a measured digest the receipt identity is the six fields, unchanged.
    plain = _receipt(
        _record(finding_ids=[_base.FINDING_ID], manager_measured_sha256=_ABSENT)
    )
    assert "manager_measured_sha256" not in plain["manager_correction"]


# ---------------------------------------------------------------------------
# The accepted-outcome receipt validator (task_engine._manager_correction_shape)
# agrees with the binding: empty finding_ids iff a bare 64-hex measured digest.
# ---------------------------------------------------------------------------
def _measured_receipt(repo: Path) -> dict:
    return _base._corrected_receipt(
        repo, finding_ids=[], manager_measured_sha256=MEASURED_SHA256
    )


def test_validate_receipt_accepts_empty_finding_ids_with_a_measured_digest(
    tmp_path: Path,
) -> None:
    repo = _base._promoted_repo(tmp_path, "measured", _base.CORRECTED)
    receipt = _measured_receipt(repo)

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo, _base._receipt_card(repo), _base.TASK_ID, _base.REQUEST_ID, receipt
    )

    assert error == ""
    assert validated["manager_correction"]["finding_ids"] == []
    assert validated["manager_correction"]["manager_measured_sha256"] == MEASURED_SHA256


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"manager_measured_sha256": _ABSENT}, id="empty_ids_no_digest"),
        pytest.param({"manager_measured_sha256": "g" * 64}, id="digest_not_hex"),
        pytest.param({"manager_measured_sha256": "a" * 63}, id="digest_short"),
        pytest.param(
            {"manager_measured_sha256": "sha256:" + "a" * 64}, id="digest_prefixed"
        ),
        pytest.param({"manager_measured_sha256": ""}, id="digest_empty"),
        pytest.param({"manager_measured_sha256": None}, id="digest_null"),
    ],
)
def test_validate_receipt_refuses_a_malformed_measured_correction(
    tmp_path: Path, overrides: dict
) -> None:
    repo = _base._promoted_repo(tmp_path, "tampered", _base.CORRECTED)
    receipt = _measured_receipt(repo)
    correction = {**receipt["manager_correction"], **overrides}
    correction = {key: value for key, value in correction.items() if value is not _ABSENT}
    tampered = _base._resign({**receipt, "manager_correction": correction})

    validated, error = task_engine._validate_accepted_outcome_receipt(
        repo, _base._receipt_card(repo), _base.TASK_ID, _base.REQUEST_ID, tampered
    )

    assert validated is None
    assert error == "accepted_outcome_receipt_manager_correction_malformed"
