"""NF-2026-02821: batch finding dispose, and implicit confirmation at accept.

* One ``aiworkhub_manager_review_finding_dispose`` call with ``findings`` stores
  the receipts the same single calls would, and a refused item fails alone.
* ``accept_review`` with a ``manager_correction`` naming an undisposed finding
  records that finding ``confirmed`` itself; a dismissed one is refused and
  nothing is written; ``accept_preview`` only lists the ids.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

for _path in (Path(__file__).resolve().parent, Path(__file__).resolve().parents[1] / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import test_accept_with_manager_correction_nf01436 as nf01436  # noqa: E402

from aiworkhub import process_launcher, review_orchestrator, server  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402
from aiworkhub import quality_evidence as qe  # noqa: E402

TARGET_TASK = "TARGET"
TARGET_REQUEST = "target-request"
REVIEWER_REQUEST = "review-req-1"
IDS = [f"reviewer:correctness:finding-{index}" for index in (1, 2, 3)]
COUNTER_REQUIRED = "review_finding_disposition_counter_evidence_required"
# Captured before ``nf01436._accept_env`` pins it to a constant digest.
_REAL_RECEIPT_SHA256 = par._receipt_sha256


# --------------------------------------------------------------------------
# (1) batch dispose, over the real ProcessManager.dispose_review_finding
# --------------------------------------------------------------------------
class _Manager:
    """Only the collaborators the real dispose path reads."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo
        self.calls: list[dict[str, Any]] = []

    def _show_task(self, _task_id: str) -> str:
        return "{}"

    def dispose_review_finding(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return process_launcher.ProcessManager.dispose_review_finding(self, **kwargs)


def _reviewer_receipt() -> dict[str, Any]:
    severities = (qe.SEVERITY_LOW, qe.SEVERITY_MEDIUM, qe.SEVERITY_HIGH)
    return {
        "target": {"request_id": TARGET_REQUEST, "task_id": TARGET_TASK},
        "reviewer": {"request_id": REVIEWER_REQUEST, "task_id": "QR"},
        "report": {
            "lens": qe.LENS_CORRECTNESS,
            "findings": [
                {"id": f"finding-{index}", "severity": severity, "disposition": "defect"}
                for index, severity in enumerate(severities, start=1)
            ],
        },
    }


@pytest.fixture
def new_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A factory: each call installs a manager over its own empty receipt store."""
    card = {
        "task_id": TARGET_TASK,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {
                    "task_id": TARGET_TASK, "request_id": TARGET_REQUEST, "claim_epoch": 3,
                },
                "attempt_artifact_manifest": {"manifest_sha256": "d" * 64},
                "changed_path_hashes": {"src/demo.py": "a" * 64},
            },
        },
    }
    rows = [{"request_id": REVIEWER_REQUEST, "usable": True, "receipt": _reviewer_receipt()}]
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _tid: card)
    monkeypatch.setattr(par, "reviewer_evidence", lambda *_a, **_k: rows)
    monkeypatch.setattr(process_launcher.core, "writes_allowed", lambda: True)
    monkeypatch.setattr(
        review_orchestrator, "canonical_review_db", lambda m: m.repo / "review.sqlite3"
    )

    def _install(name: str) -> _Manager:
        repo = (tmp_path / name).resolve()
        repo.mkdir()
        manager = _Manager(repo)
        monkeypatch.setattr(
            process_launcher.core,
            "manager_bootstrap",
            lambda: {
                "role": "manager",
                "repo": str(repo),
                "manager_route": {"provider": "codex", "thread_id": "thread-1"},
            },
        )
        monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
        return manager

    return _install


def _stored(manager: _Manager) -> dict[str, dict[str, Any]]:
    """Stored receipts by finding id, without the two time-dependent fields."""
    rows = review_orchestrator.ReviewOrchestrator(
        manager, db_path=manager.repo / "review.sqlite3"
    ).review_finding_dispositions(task_id=TARGET_TASK, request_id=TARGET_REQUEST)
    return {
        row["finding_id"]: {
            key: value
            for key, value in row.items()
            if key not in {"decided_at", "receipt_sha256"}
        }
        for row in rows
    }


def _call(**kwargs: Any) -> dict[str, Any]:
    return server.aiworkhub_manager_review_finding_dispose(
        task_id=TARGET_TASK,
        request_id=TARGET_REQUEST,
        **{"reviewer_request_id": REVIEWER_REQUEST, **kwargs},
    )


def _items() -> list[dict[str, Any]]:
    return [
        {"finding_id": IDS[0], "disposition": "dismissed", "counter_evidence": "measured: dead"},
        {"finding_id": IDS[1], "disposition": "confirmed", "reason": "real"},
        {"finding_id": IDS[2], "disposition": "confirmed"},
    ]


def test_a_batch_of_three_stores_the_receipts_of_three_single_calls(new_manager) -> None:
    singles = new_manager("singles")
    for item in _items():
        assert _call(**item)["ok"] is True

    batch = new_manager("batch")
    reply = _call(findings=_items())

    assert reply["ok"] is True and reply["failed"] == 0
    assert [row["finding_id"] for row in reply["results"]] == IDS
    assert set(_stored(batch)) == set(IDS)
    assert _stored(batch) == _stored(singles)


def test_an_item_without_counter_evidence_fails_alone_with_the_single_error(new_manager) -> None:
    bad = {"finding_id": IDS[0], "disposition": "dismissed"}
    new_manager("single")
    single = _call(**bad)
    assert single == {"ok": False, "error": COUNTER_REQUIRED}

    batch = new_manager("batch")
    reply = _call(findings=[bad, *_items()[1:]])

    assert reply["ok"] is False and reply["failed"] == 1
    assert reply["results"][0] == single
    assert [row["ok"] for row in reply["results"]] == [False, True, True]
    assert set(_stored(batch)) == set(IDS[1:])


def test_a_high_dismissal_in_a_batch_still_needs_a_citation(new_manager) -> None:
    manager = new_manager("high")
    reply = _call(
        findings=[{"finding_id": IDS[2], "disposition": "dismissed", "counter_evidence": "no"}]
    )
    assert reply["results"][0]["error"] == (
        "review_finding_disposition_contract_citation_required"
    )
    assert _stored(manager) == {}


def test_malformed_and_raising_items_fail_alone(new_manager) -> None:
    manager = new_manager("malformed")
    real = manager.dispose_review_finding

    def _flaky(**kwargs: Any) -> dict[str, Any]:
        if kwargs["finding_id"] == "boom":
            raise RuntimeError("secret detail")
        return real(**kwargs)

    manager.dispose_review_finding = _flaky  # type: ignore[method-assign]
    reply = _call(
        findings=[
            "not-an-object",
            {"finding_id": IDS[0], "disposition": "confirmed", "severity": "low"},
            {"finding_id": IDS[0], "disposition": "confirmed", "reason": 7},
            {"disposition": "confirmed"},
            {"finding_id": IDS[0]},
            {"finding_id": "boom", "disposition": "confirmed"},
            {"finding_id": IDS[1], "disposition": "confirmed", "reason": None},
        ]
    )
    assert [row.get("error", "") for row in reply["results"]] == [
        "batch_item_not_an_object",
        "batch_item_unknown_field:severity",
        "batch_item_field_not_a_string:reason",
        "review_finding_disposition_finding_id_required",
        "review_finding_disposition_disposition_required",
        "batch_item_failed:RuntimeError",
        "",
    ]
    assert reply["failed"] == 6
    assert set(_stored(manager)) == {IDS[1]}


def test_an_item_may_name_its_own_reviewer_request(new_manager) -> None:
    manager = new_manager("own-reviewer")
    reply = _call(
        reviewer_request_id="some-other-reviewer",
        findings=[
            {**_items()[1], "reviewer_request_id": REVIEWER_REQUEST},
            _items()[2],
        ],
    )
    assert [call["reviewer_request_id"] for call in manager.calls] == [
        REVIEWER_REQUEST, "some-other-reviewer",
    ]
    assert [row["ok"] for row in reply["results"]] == [True, False]


def test_the_batch_shape_is_refused_before_anything_is_written(new_manager) -> None:
    manager = new_manager("shape")
    item = _items()[1]
    too_large = _call(findings=[item] * 33)
    assert too_large["ok"] is False and too_large["error"] == "batch_too_large"
    assert _call(findings=[])["error"] == "batch_empty"
    assert _call(findings=[item], finding_id=IDS[0], disposition="confirmed")["error"] == (
        "batch_top_level_fields_set:disposition,finding_id"
    )
    assert _call(findings=[item], reason="dropped silently?")["error"] == (
        "batch_top_level_fields_set:reason"
    )
    assert manager.calls == []
    # The cap itself is admitted; a replayed item is idempotent.
    assert _call(findings=[item] * 32)["ok"] is True


def test_a_single_call_still_requires_and_binds_its_own_fields(new_manager) -> None:
    manager = new_manager("single-contract")
    assert _call(disposition="confirmed")["error"] == (
        "review_finding_disposition_finding_id_required"
    )
    assert _call(finding_id=IDS[0])["error"] == (
        "review_finding_disposition_disposition_required"
    )
    assert manager.calls == []
    parameters = inspect.signature(server.aiworkhub_manager_review_finding_dispose).parameters
    assert {
        name for name, p in parameters.items() if p.default is inspect.Parameter.empty
    } == {"task_id", "request_id", "reviewer_request_id"}
    assert parameters["findings"].default is None


# --------------------------------------------------------------------------
# (2) implicit confirmation, over the real accept_review
# --------------------------------------------------------------------------
def _env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[Any, dict[str, Any]]:
    """nf01436's accept, but with NO seeded row and the real receipt store."""
    build_card = nf01436._reviewer_card

    def _bound_card(findings: list[dict]) -> dict:
        card = build_card(findings)
        card["terminal_review"]["evidence"]["quality_review_receipt"].update(
            target={"task_id": nf01436.TASK_ID, "request_id": nf01436.REQUEST_ID},
            reviewer={"task_id": nf01436.QR_TASK_ID, "request_id": nf01436.QR_REQUEST_ID},
        )
        return card

    monkeypatch.setattr(nf01436, "_reviewer_card", _bound_card)
    monkeypatch.setattr(nf01436, "_seed_manager_confirmation", lambda _manager: None)
    manager = nf01436._accept_env(tmp_path, monkeypatch, dispositions=[], **kwargs)
    monkeypatch.setattr(par, "_receipt_sha256", _REAL_RECEIPT_SHA256)
    manager.review_finding_dispositions = lambda task_id, request_id: (
        par.review_finding_dispositions(manager, task_id, request_id)
    )
    evidence = manager.cards[nf01436.QR_TASK_ID]["terminal_review"]["evidence"]
    return manager, evidence["quality_review_receipt"]


def _rows(manager: Any, table: str = "review_orchestrator_finding_dispositions") -> list[dict]:
    db_path = review_orchestrator.canonical_review_db(manager)
    assert db_path is not None
    with closing(sqlite3.connect(db_path)) as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if exists is None:
            return []
        return [
            json.loads(row[0])
            for row in conn.execute(f"SELECT receipt_json FROM {table} ORDER BY finding_id")
        ]


def _assert_implicit_confirmation(row: dict[str, Any]) -> None:
    assert row["finding_id"] == nf01436.FINDING_ID
    assert row["reviewer_request_id"] == nf01436.QR_REQUEST_ID
    assert row["disposition"] == "confirmed"
    assert row["reason"] == "confirmed_by_manager_correction"
    assert row["actor"] == "claude:sess-nf01436"


def test_accept_confirms_the_undisposed_finding_the_correction_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(tmp_path, monkeypatch)
    assert _rows(manager) == []

    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())

    assert result["ok"] is True, result.get("error")
    assert (manager.repo / nf01436.TARGET).read_text(encoding="utf-8") == nf01436.CORRECTED
    # The landed accept supersedes the confirmation exactly as it supersedes a
    # manager's own, so the confirmation is kept verbatim in the history.
    (current,) = _rows(manager)
    assert current["disposition"] == "fixed_by_correction"
    (confirmed,) = _rows(manager, "review_orchestrator_finding_disposition_history")
    _assert_implicit_confirmation(confirmed)
    # The internal field never enters the accepted-outcome receipt.
    correction = result["accepted_outcome_receipt"]["manager_correction"]
    assert "implicitly_confirmed_finding_ids" not in correction


def test_a_later_gate_refusal_keeps_the_confirmation_and_a_retry_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(
        tmp_path, monkeypatch, gate_passed=False, gate_blocking_checks=["x"]
    )
    refused = nf01436._accept(manager, manager_correction=nf01436._correction_payload())
    assert refused["ok"] is False and "quality_gate_failed" in refused["error"]
    (confirmed,) = _rows(manager)
    _assert_implicit_confirmation(confirmed)

    monkeypatch.setattr(process_launcher, "quality_evidence", nf01436._fake_quality_evidence())
    retry = nf01436._accept(manager, manager_correction=nf01436._correction_payload())
    assert retry["ok"] is True, retry.get("error")


def test_a_dismissed_finding_is_refused_and_nothing_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, receipt = _env(tmp_path, monkeypatch)
    dismissed = review_orchestrator.ReviewOrchestrator(
        manager, db_path=review_orchestrator.canonical_review_db(manager)
    ).dispose_review_finding(
        task_id=nf01436.TASK_ID,
        request_id=nf01436.REQUEST_ID,
        reviewer_request_id=nf01436.QR_REQUEST_ID,
        finding_id=nf01436.FINDING_ID,
        disposition="dismissed",
        counter_evidence="measured: not a duplicate",
        reason="",
        actor="claude:sess-nf01436",
        reviewer_receipt=receipt,
        candidate_sha256=nf01436.CANDIDATE_SHA,
    )
    assert dismissed["ok"] is True, dismissed
    before = _rows(manager)

    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())

    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_invalid:finding_dismissed:{nf01436.FINDING_ID}"
    )
    assert _rows(manager) == before
    assert _rows(manager, "review_orchestrator_finding_disposition_history") == []
    assert manager.promoted == []


def test_a_correction_refused_for_another_reason_confirms_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(tmp_path, monkeypatch)
    result = nf01436._accept(
        manager,
        manager_correction={
            "patch": nf01436._patch(nf01436.OUTSIDE), "finding_ids": [nf01436.FINDING_ID],
        },
    )
    assert "path_outside_allowed_writes" in result["error"]
    assert _rows(manager) == []


def test_a_confirmation_that_cannot_be_recorded_refuses_the_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        review_orchestrator.ReviewOrchestrator,
        "dispose_review_finding",
        lambda *_a, **_k: {"ok": False, "error": "database is locked"},
    )
    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())
    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_confirmation_failed:{nf01436.FINDING_ID}:database is locked"
    )
    assert manager.promoted == []


def _store_dismissal(manager: Any, receipt: dict[str, Any], candidate_sha256: str) -> None:
    stored = review_orchestrator.ReviewOrchestrator(
        manager, db_path=review_orchestrator.canonical_review_db(manager)
    ).dispose_review_finding(
        task_id=nf01436.TASK_ID,
        request_id=nf01436.REQUEST_ID,
        reviewer_request_id=nf01436.QR_REQUEST_ID,
        finding_id=nf01436.FINDING_ID,
        disposition="dismissed",
        counter_evidence="measured: not a duplicate",
        reason="",
        actor="claude:sess-nf01436",
        reviewer_receipt=receipt,
        candidate_sha256=candidate_sha256,
    )
    assert stored["ok"] is True, stored


def test_an_unbound_dismissal_is_never_superseded_by_the_implicit_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, receipt = _env(tmp_path, monkeypatch)
    other_candidate = "e" * 64
    assert other_candidate != nf01436.CANDIDATE_SHA
    _store_dismissal(manager, receipt, other_candidate)
    before = _rows(manager)

    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())

    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_confirmation_failed:{nf01436.FINDING_ID}:finding_dismissed"
    )
    assert _rows(manager) == before
    assert _rows(manager, "review_orchestrator_finding_disposition_history") == []
    assert manager.promoted == []


def test_an_unreadable_store_refuses_and_leaves_the_stored_dismissal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, receipt = _env(tmp_path, monkeypatch)
    _store_dismissal(manager, receipt, nf01436.CANDIDATE_SHA)
    before = _rows(manager)
    real = review_orchestrator._side_table_connection

    def _unreadable(db_path: Any, *, readonly: bool = False) -> Any:
        if readonly:
            raise sqlite3.OperationalError("disk I/O error")
        return real(db_path, readonly=readonly)

    # Only reads fail: a write would still succeed, so the guard alone refuses.
    monkeypatch.setattr(review_orchestrator, "_side_table_connection", _unreadable)
    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())

    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_confirmation_failed:{nf01436.FINDING_ID}"
        ":disposition_store_unreadable"
    )
    assert _rows(manager) == before
    assert _rows(manager, "review_orchestrator_finding_disposition_history") == []
    assert manager.promoted == []


def test_a_carried_reviewers_undisposed_finding_is_refused_by_preview_and_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(tmp_path, monkeypatch)
    real_rows = par.reviewer_evidence

    # The reviewer is bound to the predecessor only: this request has none of
    # its own, and the carry hands its row over with the marker it always sets.
    def _carried(
        self: Any, _card: Any, task_id: str, request_id: str, *_a: Any
    ) -> list[dict]:
        return [
            {**row, "carried_from_request_id": "predecessor-request"}
            for row in real_rows(self, task_id, request_id)
        ]

    monkeypatch.setattr(par, "carried_reviewer_evidence", _carried)
    monkeypatch.setattr(par, "reviewer_evidence", lambda *_a, **_k: [])
    expected = (
        "manager_correction_invalid:finding_requires_explicit_confirmation:"
        f"{nf01436.FINDING_ID}"
    )

    preview = par.accept_preview(
        manager,
        nf01436.REQUEST_ID,
        nf01436.TASK_ID,
        manager_correction=nf01436._correction_payload(),
    )
    assert preview["blocked"] is True
    assert preview["manager_correction"]["ok"] is False
    assert preview["manager_correction"]["error"] == expected

    result = nf01436._accept(manager, manager_correction=nf01436._correction_payload())
    assert result["ok"] is False
    assert result["error"] == expected
    assert _rows(manager) == []
    assert manager.promoted == []


def test_preview_lists_the_ids_predicts_the_lift_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, _receipt = _env(tmp_path, monkeypatch)

    preview = par.accept_preview(
        manager,
        nf01436.REQUEST_ID,
        nf01436.TASK_ID,
        manager_correction=nf01436._correction_payload(),
    )

    report = preview["manager_correction"]
    assert report["ok"] is True, report
    assert report["implicitly_confirmed_finding_ids"] == [nf01436.FINDING_ID]
    assert "refinement_required" not in [row["kind"] for row in preview["blockers"]]
    assert _rows(manager) == []


def test_the_blocker_fold_lifts_only_the_implicitly_confirmed_id() -> None:
    row = nf01436._reviewer_row([nf01436._low_finding()])
    named = {"finding_ids": [nf01436.FINDING_ID]}
    implicit = {**named, "implicitly_confirmed_finding_ids": [nf01436.FINDING_ID]}

    assert par._refinement_blockers([row], manager_correction=implicit) == []
    # Named but neither stored nor implicitly confirmed: still blocks.
    assert len(par._refinement_blockers([row], manager_correction=named)) == 1
    # A stored dismissal of another kind never becomes a confirmation.
    stored = [nf01436._disposition(disposition="accepted_nonblocking")]
    assert len(
        par._refinement_blockers(
            [row], finding_dispositions=stored, manager_correction=implicit
        )
    ) == 1


def test_confirm_corrected_findings_never_confirms_a_critical_finding(tmp_path: Path) -> None:
    receipt = _reviewer_receipt()
    receipt["report"]["findings"][0]["severity"] = qe.SEVERITY_CRITICAL
    driver = review_orchestrator.ReviewOrchestrator(
        SimpleNamespace(repo=tmp_path), db_path=tmp_path / "review.sqlite3"
    )
    assert driver.confirm_corrected_findings(
        task_id=TARGET_TASK,
        request_id=TARGET_REQUEST,
        findings=[
            {
                "finding_id": IDS[0],
                "reviewer_request_id": REVIEWER_REQUEST,
                "reviewer_receipt": receipt,
            }
        ],
        actor="codex:thread-1",
        candidate_sha256="c" * 64,
    ) == {
        "ok": False,
        "error": "review_finding_disposition_blocking_severity",
        "finding_id": IDS[0],
    }


def test_a_dismissed_later_finding_writes_no_earlier_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = review_orchestrator.ReviewOrchestrator(
        SimpleNamespace(repo=tmp_path), db_path=tmp_path / "review.sqlite3"
    )
    stored = {IDS[0]: None, IDS[1]: "dismissed"}
    written: list[str] = []
    monkeypatch.setattr(
        driver, "_current_finding_disposition", lambda _req, _rev, fid: stored[fid]
    )
    monkeypatch.setattr(
        driver,
        "dispose_review_finding",
        lambda **kwargs: written.append(kwargs["finding_id"]) or {"ok": True},
    )
    findings = [
        {"finding_id": fid, "reviewer_request_id": REVIEWER_REQUEST, "reviewer_receipt": {}}
        for fid in IDS[:2]
    ]
    assert driver.confirm_corrected_findings(
        task_id=TARGET_TASK,
        request_id=TARGET_REQUEST,
        findings=findings,
        actor="codex:thread-1",
        candidate_sha256="c" * 64,
    ) == {"ok": False, "error": "finding_dismissed", "finding_id": IDS[1]}
    assert written == []  # the guard pass refused before the first write
