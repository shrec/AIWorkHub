"""NF-2026-02665: a validation-only replay of identical bytes is the same candidate.

Measured on a hosted project (0.13.34): ``task_reject_review
validation_only=true`` keeps the candidate's exact bytes under a new request; a
fresh reviewer writes the same report and accept refused the lens with
``reviewer_report_constant_across_candidates`` because the predecessor request
counted as "another candidate". These pin:

* a sealed report whose ``inspected_files`` are bound to THIS candidate's
  ``changed_path_hashes`` is never another candidate's digest;
* the NF-2026-01056 rule is unchanged for DIFFERENT bytes: the same report body
  over other bytes stays blind;
* both accept callers hand the store read the candidate hashes.
"""

from __future__ import annotations

import ast
import inspect
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from aiworkhub import process_launcher_accept_review as accept
from aiworkhub import quality_evidence as qe

PROVIDER = "deepseek_copilot_cli"
HASHES = {"src/app.py": "a" * 64, "src/util.py": "b" * 64}
CHANGED_HASHES = {"src/app.py": "a" * 64, "src/util.py": "d" * 64}


def _report(inspected: dict[str, str]) -> dict[str, Any]:
    return {
        "lens": qe.LENS_CORRECTNESS,
        "provider": PROVIDER,
        "read_only": True,
        "can_mutate_repo": False,
        "findings": [],
        "observations": ["read the loop bound in src/app.py; no defect"],
        qe.REVIEWER_INSPECTED_FILES_KEY: [
            {"path": path, "sha256": digest} for path, digest in inspected.items()
        ],
    }


def _sealed_card(task_id: str, request_id: str, report: dict[str, Any]) -> dict[str, Any]:
    return {
        "terminal_review": {
            "evidence": {
                "quality_review_receipt": {
                    "target": {"task_id": task_id, "request_id": request_id},
                    "report": report,
                }
            }
        }
    }


def test_replay_of_identical_bytes_with_identical_report_is_not_blind() -> None:
    predecessor = _report(HASHES)
    replay_report = {**_report(HASHES), "reviewer_request_id": "req-fresh"}
    cards = [_sealed_card("TASK", "replay-1", dict(predecessor))]

    digests = qe.other_candidate_report_digests(
        cards,
        current_candidates={"TASK:replay-2"},
        candidate_changed_path_hashes=HASHES,
    )

    assert digests == {}
    assert qe.reviewer_report_blind_reasons(
        replay_report,
        candidate_changed_path_hashes=HASHES,
        other_candidate_digests=digests,
    ) == ()
    assert qe.blind_reviewer_lenses(
        [replay_report],
        candidate_changed_path_hashes=HASHES,
        other_candidate_digests=digests,
    ) == set()


def test_without_candidate_hashes_the_request_identity_rule_is_unchanged() -> None:
    """The pre-fix measurement: identity alone calls the replay "other"."""

    report = _report(HASHES)
    digests = qe.other_candidate_report_digests(
        [_sealed_card("TASK", "replay-1", dict(report))],
        current_candidates={"TASK:replay-2"},
    )

    assert qe.reviewer_report_blind_reasons(
        report, other_candidate_digests=digests
    ) == (qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES,)


def test_identical_report_over_different_bytes_is_still_blind() -> None:
    """NF-2026-01056 intent: one report pasted over DIFFERENT bytes stays blind."""

    constant = _report(HASHES)
    digests = qe.other_candidate_report_digests(
        [_sealed_card("OTHER_TASK", "other-request", dict(constant))],
        current_candidates={"TASK:this-request"},
        candidate_changed_path_hashes=CHANGED_HASHES,
    )

    assert digests == {PROVIDER: frozenset({qe.reviewer_report_body_digest(constant)})}
    reasons = qe.reviewer_report_blind_reasons(
        constant,
        candidate_changed_path_hashes=CHANGED_HASHES,
        other_candidate_digests=digests,
    )
    assert qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES in reasons


def test_partial_inspected_list_over_different_bytes_stays_other() -> None:
    """A report naming only the unchanged file is not proof of identical bytes.

    The other candidate's bytes differ in ``src/util.py``; its sealed report
    lists only ``src/app.py`` (equal in both). Every listed hash matches this
    candidate, but the list does not cover it, so the digest is still collected
    and the same body over this candidate stays blind.
    """

    partial = _report({"src/app.py": HASHES["src/app.py"]})
    digests = qe.other_candidate_report_digests(
        [_sealed_card("OTHER_TASK", "other-request", dict(partial))],
        current_candidates={"TASK:this-request"},
        candidate_changed_path_hashes=HASHES,
    )

    assert digests == {PROVIDER: frozenset({qe.reviewer_report_body_digest(partial)})}
    assert qe.REVIEWER_BLIND_CONSTANT_ACROSS_CANDIDATES in qe.reviewer_report_blind_reasons(
        partial,
        candidate_changed_path_hashes=HASHES,
        other_candidate_digests=digests,
    )


def test_report_without_inspected_files_is_never_treated_as_same_bytes() -> None:
    """No inspected list is no evidence of identical bytes: it stays other."""

    report = _report(HASHES)
    del report[qe.REVIEWER_INSPECTED_FILES_KEY]

    digests = qe.other_candidate_report_digests(
        [("OTHER_TASK:other-request", report)],
        current_candidates={"TASK:this-request"},
        candidate_changed_path_hashes=HASHES,
    )

    assert digests == {PROVIDER: frozenset({qe.reviewer_report_body_digest(report)})}


def test_store_read_skips_the_identical_bytes_predecessor(monkeypatch, tmp_path: Path) -> None:
    from aiworkhub import task_store

    db = tmp_path / "tasks.sqlite"
    same = _report(HASHES)
    different = {**_report(CHANGED_HASHES), "observations": ["other bytes"]}
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE tasks (topic TEXT, card_json TEXT)")
        conn.executemany(
            "INSERT INTO tasks VALUES ('quality_review', ?)",
            [
                (json.dumps(_sealed_card("TASK", "replay-1", same)),),
                (json.dumps(_sealed_card("OTHER_TASK", "other-request", different)),),
            ],
        )
    conn.close()
    monkeypatch.setattr(task_store, "_require_ready", lambda repo: (None, db))
    monkeypatch.setattr(
        task_store, "_connect", lambda path, readonly=True: sqlite3.connect(path)
    )

    digests = qe.store_other_candidate_report_digests(
        None,
        current_candidates={"TASK:replay-2"},
        providers=[PROVIDER],
        candidate_changed_path_hashes=HASHES,
    )

    assert digests == {PROVIDER: frozenset({qe.reviewer_report_body_digest(different)})}


def test_accept_reviewer_verdict_passes_the_sealed_candidate_hashes(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    def _capture(repo: Any, **kwargs: Any) -> dict[str, frozenset[str]]:
        seen.append(kwargs)
        return {}

    monkeypatch.setattr(accept, "_store_other_candidate_report_digests", _capture)

    accept.accept_reviewer_verdict(
        SimpleNamespace(repo=None),
        task_id="TASK",
        request_id="replay-2",
        reviewers=[],
        reviewer_request_ids=None,
        risk_profile={},
        terminal_substatus="review_ready",
        candidate_changed_path_hashes=HASHES,
    )

    assert len(seen) == 1
    assert seen[0]["candidate_changed_path_hashes"] == HASHES
    assert "TASK:replay-2" in seen[0]["current_candidates"]


def test_every_accept_digest_read_passes_the_candidate_hashes() -> None:
    """Both accept callers (preview verdict and the accept fold) bind the bytes."""

    tree = ast.parse(inspect.getsource(accept))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_store_other_candidate_report_digests"
    ]

    assert len(calls) == 2
    for call in calls:
        assert "candidate_changed_path_hashes" in {kw.arg for kw in call.keywords}
