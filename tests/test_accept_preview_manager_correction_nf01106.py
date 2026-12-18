"""NF-2026-01106: accept_preview evaluates an optional manager_correction.

A manager used to learn that a correction was invalid -- out of scope, a stale
hunk, an unconfirmed finding -- only from a full accept_review run. The preview
now runs the same ``validate_manager_correction`` read-only and reports the
verdict under ``manager_correction`` with accept's exact refusal string; a
preview without a correction is unchanged.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    core,
    process_launcher,
    process_launcher_accept_review as par,
    quality_evidence,
    review_orchestrator,
    server,
    task_store,
)

TARGET = "src/pkg/mod.py"
ORIGINAL = "alpha\nbeta\ngamma\n"
CORRECTED = "alpha\nBETA\ngamma\n"
FINDING = "reviewer:correctness:F1"
PATCH = f"--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
REVIEWERS = [
    {
        "task_id": "QR-C",
        "lens": "correctness",
        "request_id": "rq-c",
        "state": "review_ready",
        "usable": True,
        "running": False,
        "receipt": {
            "report": {
                "lens": "correctness",
                "findings": [{"id": "F1", "disposition": "defect", "severity": "low"}],
            }
        },
    }
]
CONFIRMED = [
    {"reviewer_request_id": "rq-c", "finding_id": FINDING, "disposition": "confirmed"}
]
DISMISSED = [{**CONFIRMED[0], "disposition": "dismissed"}]


class _Manager:
    def __init__(self, repo: Path, card: dict[str, Any]) -> None:
        self.repo = repo
        self._card = card

    def _show_task(self, task_id: str) -> dict[str, Any]:
        return {"returncode": 0, "stdout": json.dumps(self._card)}

    def _context_write_intent_snapshot(self, request_id: str) -> dict[str, Any]:
        return {"ok": True, "counts": {"pending": 0}}


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    dispositions: list[dict[str, Any]] | None = None,
    workspace: bool = True,
) -> tuple[_Manager, list[dict[str, Any]], Path]:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    worktree = (tmp_path / "worktree").resolve()
    (worktree / "src" / "pkg").mkdir(parents=True)
    candidate = worktree / TARGET
    candidate.write_bytes(ORIGINAL.encode("utf-8"))
    evidence: dict[str, Any] = {"changed_paths": [TARGET]}
    if workspace:
        evidence["workspace"] = {
            "request_id": "R-1",
            "repo": str(repo),
            "path": str(worktree),
            "home": str(tmp_path / "home"),
            "allowed_writes": [TARGET],
            "parent_baseline": {},
        }
    card = {
        "task_id": "T-1",
        "risk_tier": "low",
        "allowed_writes": [TARGET],
        "terminal_review": {"substatus": "review_ready", "evidence": evidence},
    }
    manager = _Manager(repo, card)
    folds: list[dict[str, Any]] = []

    def _verdict(_self: Any, **kwargs: Any) -> dict[str, Any]:
        folds.append(kwargs)
        return {"blockers": []}

    rows = CONFIRMED if dispositions is None else dispositions
    monkeypatch.setattr(par, "accept_in_flight", lambda *_a, **_k: None)
    monkeypatch.setattr(par, "accept_reviewer_rows", lambda *_a, **_k: (REVIEWERS, []))
    monkeypatch.setattr(par, "bound_finding_dispositions", lambda *_a, **_k: list(rows))
    monkeypatch.setattr(par, "_target_candidate_sha256", lambda _card: "")
    monkeypatch.setattr(par, "_sealed_receipt_sha256", lambda _rows: {})
    monkeypatch.setattr(par, "queued_reviewer_actions", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "accept_reviewer_verdict", _verdict)
    monkeypatch.setattr(par, "module_size_ratchet_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "accept_gate_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(par, "_base_ci_advisory", lambda _repo: {"state": "stub"})
    monkeypatch.setattr(
        quality_evidence, "repository_requires_explicit_human_approval", lambda _r: False
    )
    monkeypatch.setattr(
        process_launcher.core,
        "manager_bootstrap",
        lambda: {
            "role": "manager",
            "repo": str(repo),
            "manager_route": {"provider": "claude", "session_id": "s-1"},
        },
    )
    for name in ("create_combined_validation_workspace", "promote", "enforce_scope"):
        monkeypatch.setattr(
            process_launcher,
            name,
            lambda *a, _n=name, **k: (_ for _ in ()).throw(AssertionError(_n + "_must_not_run")),
        )
    return manager, folds, candidate


def _direct_reason(manager: _Manager, correction: Any, dispositions: list[dict[str, Any]]) -> str:
    """What validate_manager_correction says when accept_review calls it."""
    card = manager._card
    workspace = process_launcher.WorkerWorkspace.from_metadata(
        card["terminal_review"]["evidence"]["workspace"]
    )
    record, _texts, reason = par.validate_manager_correction(
        manager,
        correction,
        card=card,
        workspace=workspace,
        changed=[TARGET],
        reviewers=REVIEWERS,
        reviewer_request_ids=None,
        finding_dispositions=dispositions,
        core=process_launcher.core,
        path_cls=Path,
    )
    assert record is None
    return reason


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_valid_correction_reports_ok_and_mutates_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager, folds, candidate = _setup(monkeypatch, tmp_path)
    card_before = copy.deepcopy(manager._card)
    correction = {"patch": PATCH, "finding_ids": [FINDING], "reason": "fix beta"}

    preview = par.accept_preview(manager, "R-1", "T-1", manager_correction=correction)

    assert preview["ok"] is True and preview["evaluated"] is True
    report = preview["manager_correction"]
    assert report["ok"] is True and report["error"] == ""
    assert report["paths"] == [TARGET]
    assert report["finding_ids"] == [FINDING]
    assert report["candidate_path_hashes"] == {TARGET: _sha(ORIGINAL)}
    assert report["corrected_path_hashes"] == {TARGET: _sha(CORRECTED)}
    assert report["patch_sha256"] == _sha(PATCH)
    assert report["actor"] == "claude:s-1"
    assert "manager_correction_invalid" not in [row["kind"] for row in preview["blockers"]]
    # The validated record reaches the fold, exactly as accept_review hands it.
    assert folds[-1]["manager_correction"]["patch_sha256"] == _sha(PATCH)
    # Read-only: candidate bytes, card and the correction object are untouched,
    # and the corrected text itself is never returned.
    assert candidate.read_bytes() == ORIGINAL.encode("utf-8")
    assert manager._card == card_before
    assert correction == {"patch": PATCH, "finding_ids": [FINDING], "reason": "fix beta"}
    assert "BETA" not in json.dumps({k: v for k, v in report.items() if k != "patch_sha256"})


@pytest.mark.parametrize(
    ("correction", "dispositions", "prefix"),
    [
        ({"patch": "", "finding_ids": [FINDING]}, CONFIRMED, "manager_correction_invalid:patch_empty"),
        ({"patch": PATCH, "finding_ids": [FINDING], "extra": 1}, CONFIRMED,
         "manager_correction_invalid:unknown_field:extra"),
        ({"patch": PATCH, "finding_ids": ["reviewer:correctness:NOPE"]}, CONFIRMED,
         "manager_correction_invalid:finding_not_found:reviewer:correctness:NOPE"),
        ({"patch": PATCH, "finding_ids": [FINDING]}, DISMISSED,
         f"manager_correction_invalid:finding_dismissed:{FINDING}"),
        ({"patch": PATCH.replace(TARGET, "docs/other.md"), "finding_ids": [FINDING]}, CONFIRMED,
         "manager_correction_invalid:path_outside_allowed_writes:docs/other.md"),
        ({"patch": PATCH.replace("-beta", "-stale"), "finding_ids": [FINDING]}, CONFIRMED,
         "manager_correction_invalid:patch_"),
    ],
    ids=["empty", "unknown_field", "not_found", "dismissed", "out_of_scope", "stale_hunk"],
)
def test_invalid_correction_names_accepts_own_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    correction: dict[str, Any],
    dispositions: list[dict[str, Any]],
    prefix: str,
) -> None:
    manager, folds, candidate = _setup(monkeypatch, tmp_path, dispositions=dispositions)
    card_before = copy.deepcopy(manager._card)

    preview = par.accept_preview(manager, "R-1", "T-1", manager_correction=correction)

    report = preview["manager_correction"]
    expected = par.manager_correction_refusal_error(
        _direct_reason(manager, correction, dispositions)
    )
    assert report["ok"] is False
    assert report["error"] == expected and expected.startswith(prefix)
    assert preview["blocked"] is True
    blocker = next(row for row in preview["blockers"] if row["kind"] == "manager_correction_invalid")
    assert blocker["error"] == expected
    assert "manager_correction_invalid" in par.ACCEPT_BLOCKER_KINDS
    # An invalid correction never reaches the fold and changes nothing.
    assert "manager_correction" not in folds[-1]
    assert candidate.read_bytes() == ORIGINAL.encode("utf-8")
    assert manager._card == card_before


def test_undisposed_finding_is_reported_as_implicitly_confirmed_and_not_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager, folds, _candidate = _setup(monkeypatch, tmp_path, dispositions=[])

    def _must_not_write(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a preview must not write a disposition")

    for name in ("dispose_review_finding", "confirm_corrected_findings"):
        monkeypatch.setattr(review_orchestrator.ReviewOrchestrator, name, _must_not_write)

    preview = par.accept_preview(
        manager, "R-1", "T-1", manager_correction={"patch": PATCH, "finding_ids": [FINDING]}
    )

    report = preview["manager_correction"]
    assert report["ok"] is True, report
    assert report["implicitly_confirmed_finding_ids"] == [FINDING]
    assert preview["blocked"] is False
    # No stored row is invented for the fold; it reads the validated record.
    assert "finding_dispositions" not in folds[-1]
    assert folds[-1]["manager_correction"]["implicitly_confirmed_finding_ids"] == [FINDING]


def test_refusal_error_is_the_one_accept_review_uses() -> None:
    assert par.manager_correction_refusal_error("patch_empty") == (
        "manager_correction_invalid:patch_empty"
    )
    row_error = f"{par.VALIDATION_ROW_NOT_FAILED_ERROR}3"
    assert par.manager_correction_refusal_error(row_error) == row_error
    # accept_review resolves it as a declared global (the seam test keeps the
    # declaration equal to the body's free names), so both surfaces share it.
    assert "manager_correction_refusal_error" in par.ACCEPT_REVIEW_LOCAL_NAMES
    assert "manager_correction_refusal_error(" in inspect.getsource(par.accept_review)


def test_unresolvable_workspace_fails_closed_with_accepts_string(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager, folds, _candidate = _setup(monkeypatch, tmp_path, workspace=False)

    preview = par.accept_preview(
        manager, "R-1", "T-1", manager_correction={"patch": PATCH, "finding_ids": [FINDING]}
    )

    assert preview["manager_correction"] == {
        "ok": False,
        "error": "evidence_workspace_missing",
        "reason": "evidence_workspace_missing",
    }
    assert preview["blocked"] is True
    assert "manager_correction" not in folds[-1]


def test_preview_without_correction_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager, folds, _candidate = _setup(monkeypatch, tmp_path)

    plain = par.accept_preview(manager, "R-1", "T-1")
    explicit_none = par.accept_preview(manager, "R-1", "T-1", manager_correction=None)

    assert "manager_correction" not in plain
    assert json.dumps(plain, sort_keys=True) == json.dumps(explicit_none, sort_keys=True)
    assert plain["blocked"] is False
    assert all("manager_correction" not in kwargs for kwargs in folds)


# --- the MCP tool ------------------------------------------------------------

TASK_ID = "NF01106-TASK"
REVIEW_REQUEST = "req-review-nf01106"


class _FakeManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def accept_preview(self, request_id: str, task_id: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"request_id": request_id, "task_id": task_id, **kwargs})
        return {"ok": True, "blocked": False}


@pytest.fixture
def fake_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _FakeManager:
    fake = _FakeManager()
    card = {
        "task_id": TASK_ID,
        "launch_request_id": "req-launch-nf01106",
        "terminal_review": {"evidence": {"request_identity": {"request_id": REVIEW_REQUEST}}},
    }
    monkeypatch.setattr(process_launcher, "default_manager", lambda: fake)
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(task_store, "get_task_events", lambda *_a, **_k: [])
    monkeypatch.setattr(
        task_store, "get_task", lambda _root, task_id: card if task_id == TASK_ID else None
    )
    return fake


def test_tool_exposes_manager_correction_with_a_none_default() -> None:
    parameters = inspect.signature(server.aiworkhub_agent_accept_preview).parameters
    assert parameters["manager_correction"].default is None
    assert "manager_correction:" in (server.aiworkhub_agent_accept_preview.__doc__ or "")


def test_tool_forwards_manager_correction(fake_manager: _FakeManager) -> None:
    correction = {"patch": PATCH, "finding_ids": [FINDING]}

    server.aiworkhub_agent_accept_preview(task_id=TASK_ID, manager_correction=correction)
    server.aiworkhub_agent_accept_preview(task_id=TASK_ID)

    assert [call["request_id"] for call in fake_manager.calls] == [REVIEW_REQUEST] * 2
    assert fake_manager.calls[0]["manager_correction"] == correction
    assert fake_manager.calls[1]["manager_correction"] is None
