"""NF-2026-02524: finish a review-first card whose candidate was landed by hand.

Measured on a hosted project (hub 0.13.31): request 22ef5fa2's candidate was
committed to canonical by the manager, after which nothing could finish the
card -- ``core.mark_done`` answered ``agent_accept_review_required``, the
accepted-outcome receipt could never match a hand commit, ``task_supersede``
refused ``superseded_live_dependents``, and the dependent card never became
ready.

``aiworkhub_agent_accept_review(hand_promotion={commit_sha, reason})`` is the
hub transition for that case. These tests drive the real
``process_launcher_accept_review.accept_review`` over NF-2026-01436's accept
environment (imported, not restated) with a REAL git repository and the real,
unmodified ``task_engine`` guard and dependency predicate:

* a hand commit inside ``allowed_writes`` finishes the card with a receipt
  carrying ``hand_promotion``, the same ``accepted`` retention state a normal
  accept leaves, and the ``depends_on`` dependent turns ready in the plan
  snapshot with no supersede;
* every refusal -- path outside allowed_writes, commit not on canonical or an
  unsafe oid, canonical dirty, combined with a manager correction, empty
  reason -- leaves card, request and canonical tree unchanged;
* a receipt without ``hand_promotion`` validates as before, and a tampered one
  fails ``task_engine._validate_accepted_outcome_receipt``.
"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core as real_core,
    process_launcher,
    process_launcher_accept_review,
    process_launcher_acceptance,
    sdlc_attribution,
    task_engine,
    task_plan,
    task_store,
)
from aiworkhub.worker_workspace import WorkspaceError  # noqa: E402

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402

TARGET = _nf01436.TARGET
OUTSIDE = _nf01436.OUTSIDE
TASK_ID = _nf01436.TASK_ID
REQUEST_ID = _nf01436.REQUEST_ID
RUNNER = _nf01436.RUNNER
TOPIC = _nf01436.TOPIC
LAUNCH = "def widget():\n    return 1\n"
# The bytes the manager committed by hand: the sealed candidate itself.
LANDED = _nf01436.CANDIDATE
REASON = "landed by hand after the combined-tree accept stalled on a lock"
DEPENDENT_ID = "TASK_NF02524_DEPENDENT"


def _git(repo: Path, *args: str) -> str:
    """One argv git call with a fixed identity and no newline translation."""
    result = subprocess.run(
        [
            "git",
            "-c", "core.autocrlf=false",
            "-c", "user.name=nf02524",
            "-c", "user.email=nf02524@example.invalid",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (args, result.returncode, result.stderr[-2000:])
    return result.stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for relative, text in files.items():
        _write(repo, relative, text)
        _git(repo, "add", "--", relative)
    _git(repo, "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return _make_env(tmp_path, monkeypatch)


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    findings: list[dict] | None = None,
    dispositions: list[dict] | None = None,
) -> SimpleNamespace:
    """NF-2026-01436's accept environment over a real git repository.

    The bound correctness reviewer reports no finding unless ``findings`` says
    otherwise, so the hand branch's reviewer fold (the writable accept's own)
    clears. The accepting manager is verified through ``core.manager_bootstrap``
    exactly as for a manager correction, so the receipt's ``actor`` is
    ``claude:sess-nf01436``. The sealed ``base_oid`` is the repository's real
    base commit, in the launcher's card and the task store's alike.
    """
    manager = _nf01436._accept_env(
        tmp_path,
        monkeypatch,
        findings=[] if findings is None else findings,
        dispositions=[] if dispositions is None else dispositions,
    )
    repo = manager.repo
    _git(repo, "init", "-q")
    base = _commit(repo, {TARGET: LAUNCH}, "base")
    card = manager.cards[TASK_ID]
    card["terminal_review"]["evidence"]["workspace"]["base_oid"] = base
    _readiness, db_path = task_store._require_ready(repo)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET card_json = ? WHERE task_id = ?", (json.dumps(card), TASK_ID)
        )
    assert task_store.get_task(repo, TASK_ID)["terminal_review"]["evidence"]["workspace"][
        "base_oid"
    ] == base
    return SimpleNamespace(manager=manager, repo=repo, base=base)


def _accept(env: SimpleNamespace, **kwargs) -> dict:
    """The production hand-promotion entry the MCP tool calls."""
    return process_launcher_accept_review.accept_review_hand_promotion(
        env.manager, REQUEST_ID, TASK_ID, **kwargs
    )


def _dependent_card() -> dict:
    return {
        "task_id": DEPENDENT_ID,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": "pending",
        "worker_status": "pending",
        "allowed_writes": ["src/demo/dependent.py"],
        "depends_on": [TASK_ID],
    }


def _ready(repo: Path) -> list[str]:
    """The plan snapshot's ready set, judged by the launch gate's own predicate."""

    def refusal(dependency_id: str) -> str | None:
        dependency = task_store.get_task(repo, dependency_id)
        return task_engine.dependency_acceptance_refusal(repo, dependency_id, dependency) or None

    snapshot = task_plan.build_snapshot(
        [task_store.get_task(repo, TASK_ID), _dependent_card()],
        dependency_refusal=refusal,
    )
    return list(snapshot["ready"])


def _observed(env: SimpleNamespace) -> tuple:
    """Card, request ledger, canonical HEAD and bytes, and retention events."""
    card = task_store.get_task(env.repo, TASK_ID)
    return (
        json.dumps(card, sort_keys=True, default=str),
        json.dumps(env.manager.events, sort_keys=True),
        _git(env.repo, "rev-parse", "HEAD"),
        _git(env.repo, "status", "--porcelain", "--", "src"),
        (env.repo / TARGET).read_bytes(),
        len(env.manager.retention_events),
    )


def _assert_refused_unchanged(env: SimpleNamespace, before: tuple, result: dict, error: str) -> None:
    assert result["ok"] is False
    assert result["error"] == error
    assert result["request_id"] == REQUEST_ID and result["task_id"] == TASK_ID
    assert _observed(env) == before
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("review", "review")
    assert "accept_evidence" not in card
    assert env.manager.retention_events == []
    assert DEPENDENT_ID not in _ready(env.repo)


# ---------------------------------------------------------------------------
# Success: the card finishes and its dependent becomes ready, no supersede.
# ---------------------------------------------------------------------------
def test_hand_commit_finishes_the_card_and_readies_its_dependent(env: SimpleNamespace) -> None:
    assert DEPENDENT_ID not in _ready(env.repo)
    assert not real_core._card_dependencies_have_accepted_outcomes(
        _dependent_card(), {}, root=env.repo
    )
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    head_before = _git(env.repo, "rev-parse", "HEAD")

    # An abbreviated sha is resolved to the full commit the receipt records.
    result = _accept(env, hand_promotion={"commit_sha": hand_sha[:12], "reason": REASON})

    assert result["ok"] is True, result
    expected_record = {
        "commit_sha": hand_sha,
        "reason": REASON,
        # The verified manager (provider:session), as for a manager correction.
        "actor": "claude:sess-nf01436",
        "commit_paths": [TARGET],
    }
    assert result["hand_promotion"] == expected_record
    assert result["promoted_paths"] == [TARGET]
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")
    assert card["accepted_request_id"] == REQUEST_ID
    receipt = card["accept_evidence"]["accepted_outcome_receipt"]
    assert receipt == result["accepted_outcome_receipt"]
    assert receipt["hand_promotion"] == expected_record
    assert receipt["promoted_paths"] == [TARGET]
    assert receipt["changed_path_hashes"] == {
        TARGET: sdlc_attribution.commit_path_sha256(env.repo, hand_sha, TARGET)
    }
    assert "manager_correction" not in receipt and "promotion_merge" not in receipt
    # Nothing was promoted or committed: the hand commit is still HEAD.
    assert env.manager.promoted == []
    assert _git(env.repo, "rev-parse", "HEAD") == head_before
    # The same accepted retention state a normal accept leaves.
    payload, disposition = env.manager.retention_events[-1]
    assert disposition == "removed"
    assert payload["state"] == "accepted" and payload["accepted"] is True
    assert payload["hand_promotion"] == expected_record
    assert payload["accepted_outcome_receipt"] == receipt
    assert payload["promoted_paths"] == [TARGET]
    # The dependent is ready, through the same predicate the launch gate uses.
    assert DEPENDENT_ID in _ready(env.repo)
    assert real_core._card_dependencies_have_accepted_outcomes(
        _dependent_card(), {}, root=env.repo
    )
    # A retry of the same request is idempotent and re-finishes nothing.
    retry = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})
    assert retry["ok"] is True and retry["already_accepted"] is True
    assert retry["accepted_outcome_receipt"] == receipt
    assert len(env.manager.retention_events) == 1


# ---------------------------------------------------------------------------
# Refusals: card, request and canonical tree all unchanged.
# ---------------------------------------------------------------------------
def test_path_outside_allowed_writes_is_refused(env: SimpleNamespace) -> None:
    hand_sha = _commit(env.repo, {TARGET: LANDED, OUTSIDE: "x = 1\n"}, "wider hand commit")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(
        env, before, result, f"hand_promotion_path_outside_allowed_writes:{OUTSIDE}"
    )


def test_commit_not_an_ancestor_of_head_is_refused(env: SimpleNamespace) -> None:
    _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    # A real commit object that canonical HEAD never reached.
    side = _git(env.repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "side")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": side, "reason": REASON})

    _assert_refused_unchanged(env, before, result, "hand_promotion_commit_not_on_canonical")


@pytest.mark.parametrize(
    "commit_sha",
    ["", "HEAD", "--all", "HEAD~1..HEAD", "abc", "g" * 40, "0" * 40, 12345],
)
def test_unsafe_or_unknown_oid_is_refused(env: SimpleNamespace, commit_sha: object) -> None:
    _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": commit_sha, "reason": REASON})

    _assert_refused_unchanged(env, before, result, "hand_promotion_commit_not_on_canonical")


def test_canonical_bytes_differing_from_head_are_refused(env: SimpleNamespace) -> None:
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    _write(env.repo, TARGET, LANDED + "# uncommitted edit\n")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(env, before, result, f"hand_promotion_canonical_dirty:{TARGET}")


def test_hand_promotion_with_manager_correction_is_refused(env: SimpleNamespace) -> None:
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    result = _accept(
        env,
        hand_promotion={"commit_sha": hand_sha, "reason": REASON},
        manager_correction=_nf01436._correction_payload(),
    )

    _assert_refused_unchanged(env, before, result, "hand_promotion_with_manager_correction")


@pytest.mark.parametrize("reason", ["", "   ", None, "missing"])
def test_empty_reason_is_refused(env: SimpleNamespace, reason: object) -> None:
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)
    payload: dict = {"commit_sha": hand_sha}
    if reason != "missing":
        payload["reason"] = reason

    result = _accept(env, hand_promotion=payload)

    _assert_refused_unchanged(env, before, result, "hand_promotion_reason_required")


# ---------------------------------------------------------------------------
# Receipts: unchanged without the field; a tampered one fails validation.
# ---------------------------------------------------------------------------
def test_receipt_without_hand_promotion_validates_exactly_as_before(tmp_path: Path) -> None:
    repo = _nf01436._promoted_repo(tmp_path, "plain", _nf01436.CANDIDATE)
    receipt = process_launcher_acceptance.accepted_outcome_receipt(
        repo,
        task_id=TASK_ID,
        request_id=REQUEST_ID,
        claim_epoch=_nf01436.CLAIM_EPOCH,
        base_oid=_nf01436.BASE_OID,
        promoted_paths=[TARGET],
        changed_path_hashes={TARGET: _nf01436.CANDIDATE_DIGEST},
        attempt_artifact_manifest=_nf01436._manifest(),
    )
    assert "hand_promotion" not in receipt
    card = _nf01436._receipt_card(repo)

    assert task_engine._validate_accepted_outcome_receipt(
        repo, card, TASK_ID, REQUEST_ID, receipt
    ) == (receipt, "")
    # The pre-existing error strings are unchanged for a receipt without it.
    assert task_engine._validate_accepted_outcome_receipt(
        repo, card, TASK_ID, REQUEST_ID, {**receipt, "extra": 1}
    ) == (None, "accepted_outcome_receipt_malformed")
    assert task_engine._validate_accepted_outcome_receipt(
        repo, card, TASK_ID, REQUEST_ID, {**receipt, "receipt_id": "sha256:" + "0" * 64}
    ) == (None, "accepted_outcome_receipt_id_mismatch")


def _accepted(env: SimpleNamespace) -> tuple[dict, dict]:
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})
    assert result["ok"] is True, result
    card = task_store.get_task(env.repo, TASK_ID)
    return card, card["accept_evidence"]["accepted_outcome_receipt"]


def _validate(env: SimpleNamespace, card: dict, receipt: dict, **kwargs) -> tuple:
    return task_engine._validate_accepted_outcome_receipt(
        env.repo, card, TASK_ID, REQUEST_ID, receipt, **kwargs
    )


def test_hand_promoted_receipt_validates_with_and_without_canonical_bytes(
    env: SimpleNamespace,
) -> None:
    card, receipt = _accepted(env)

    assert _validate(env, card, receipt) == (receipt, "")
    assert _validate(env, card, receipt, require_canonical_bytes=False) == (receipt, "")


def test_tampered_hand_promotion_fails_validation(env: SimpleNamespace) -> None:
    card, receipt = _accepted(env)

    tampered = copy.deepcopy(receipt)
    tampered["hand_promotion"]["reason"] = "a different story"
    assert _validate(env, card, tampered) == (None, "accepted_outcome_receipt_id_mismatch")
    assert _validate(env, card, tampered, require_canonical_bytes=False) == (
        None, "accepted_outcome_receipt_id_mismatch",
    )


@pytest.mark.parametrize(
    "mutate",
    [
        lambda hand: hand.update(commit_paths=[TARGET, OUTSIDE]),
        lambda hand: hand.update(commit_paths=[]),
        lambda hand: hand.update(commit_sha="HEAD"),
        lambda hand: hand.update(actor=""),
        lambda hand: hand.update(reason="  "),
        lambda hand: hand.update(extra="x"),
        lambda hand: hand.pop("actor"),
    ],
)
def test_resigned_malformed_hand_promotion_fails_validation(env: SimpleNamespace, mutate) -> None:
    card, receipt = _accepted(env)
    tampered = copy.deepcopy(receipt)
    mutate(tampered["hand_promotion"])

    assert _validate(env, card, _nf01436._resign(tampered)) == (
        None, "accepted_outcome_receipt_hand_promotion_malformed",
    )


def test_hand_promotion_path_outside_the_cards_allowed_writes_fails_validation(
    env: SimpleNamespace,
) -> None:
    card, receipt = _accepted(env)
    narrowed = {**card, "allowed_writes": ["src/elsewhere/*.py"]}

    assert _validate(env, narrowed, receipt) == (
        None, "accepted_outcome_receipt_hand_promotion_malformed",
    )


def test_hand_promotion_never_combines_with_the_other_optional_objects(
    env: SimpleNamespace,
) -> None:
    card, receipt = _accepted(env)
    with_correction = _nf01436._resign(
        {**receipt, "manager_correction": {"patch_sha256": "0" * 64}}
    )
    validated, error = _validate(env, card, with_correction)
    assert validated is None and error.endswith("_malformed")

    with pytest.raises(WorkspaceError, match="hand_promotion_exclusive"):
        process_launcher_acceptance.accepted_outcome_receipt(
            env.repo,
            task_id=TASK_ID,
            request_id=REQUEST_ID,
            claim_epoch=_nf01436.CLAIM_EPOCH,
            base_oid=_nf01436.BASE_OID,
            promoted_paths=[TARGET],
            changed_path_hashes=receipt["changed_path_hashes"],
            attempt_artifact_manifest=_nf01436._manifest(),
            hand_promotion=receipt["hand_promotion"],
            promotion_merge={"paths": [TARGET]},
        )


# ---------------------------------------------------------------------------
# Surface: one optional parameter on the existing tool, no new tool name.
# ---------------------------------------------------------------------------
def test_accept_review_tool_gains_hand_promotion_without_a_new_tool() -> None:
    from aiworkhub import server

    tool = server.aiworkhub_agent_accept_review
    assert inspect.signature(tool).parameters["hand_promotion"].default is None
    doc = inspect.getdoc(tool) or ""
    assert "hand_promotion:" in doc
    for refusal in (
        "hand_promotion_reason_required",
        "hand_promotion_with_manager_correction",
        "hand_promotion_commit_not_on_canonical",
        "hand_promotion_path_outside_allowed_writes",
        "hand_promotion_canonical_dirty",
    ):
        assert refusal in doc
    assert not [
        name for name in dir(server)
        if name.startswith("aiworkhub_") and "hand_promotion" in name
    ]


def test_delegation_signature_is_untouched_and_the_payload_never_leaks() -> None:
    """The pinned ``ProcessManager.accept_review`` delegation is not widened."""
    assert str(inspect.signature(process_launcher.ProcessManager.accept_review)) == str(
        inspect.signature(process_launcher_accept_review.accept_review)
    )
    assert "hand_promotion" not in inspect.signature(
        process_launcher_accept_review.accept_review
    ).parameters
    # A missing payload is refused by name and nothing is left set afterwards.
    assert process_launcher_accept_review.accept_review_hand_promotion(
        object(), REQUEST_ID, TASK_ID, hand_promotion=None
    ) == {
        "ok": False,
        "error": "hand_promotion_invalid:missing",
        "request_id": REQUEST_ID,
        "task_id": TASK_ID,
    }
    assert process_launcher_accept_review._HAND_PROMOTION_PAYLOAD.get() is None


@pytest.mark.parametrize(
    ("payload", "correction", "error"),
    [
        ({"commit_sha": "0" * 40, "reason": ""}, None, "hand_promotion_reason_required"),
        ({"commit_sha": "0" * 40, "reason": REASON}, {"patch": ""},
         "hand_promotion_with_manager_correction"),
        ({"commit_sha": "0" * 40, "reason": REASON, "x": 1}, None, "hand_promotion_invalid:keys"),
    ],
)
def test_payload_refusals_need_no_state_and_reset_the_payload(
    payload: dict, correction: dict | None, error: str
) -> None:
    # ``object()`` has no manager collaborator at all: the refusal reads nothing.
    result = process_launcher_accept_review.accept_review_hand_promotion(
        object(), REQUEST_ID, TASK_ID, hand_promotion=payload, manager_correction=correction
    )

    assert result == {"ok": False, "error": error, "request_id": REQUEST_ID, "task_id": TASK_ID}
    assert process_launcher_accept_review._HAND_PROMOTION_PAYLOAD.get() is None


# ---------------------------------------------------------------------------
# Review rework: one test per confirmed defect.
# ---------------------------------------------------------------------------
def test_crlf_checkout_is_clean_and_a_real_edit_is_still_refused(env: SimpleNamespace) -> None:
    """Cleanliness is git's own clean filter, not a raw byte compare (item 1)."""
    _git(env.repo, "config", "core.autocrlf", "true")
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    crlf = LANDED.replace("\n", "\r\n")
    _write(env.repo, TARGET, crlf + "# a real edit\r\n")
    before = _observed(env)

    refused = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(env, before, refused, f"hand_promotion_canonical_dirty:{TARGET}")

    _write(env.repo, TARGET, crlf)
    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    assert result["ok"] is True, result
    card = task_store.get_task(env.repo, TASK_ID)
    receipt = card["accept_evidence"]["accepted_outcome_receipt"]
    # The on-disk digest is recorded, and re-binds against canonical bytes.
    assert receipt["changed_path_hashes"] == {
        TARGET: hashlib.sha256(crlf.encode("utf-8")).hexdigest()
    }
    assert _validate(env, card, receipt) == (receipt, "")


def test_every_accept_parameter_reaches_the_one_accept(monkeypatch: pytest.MonkeyPatch) -> None:
    """No accept parameter is silently dropped for a hand promotion (item 2)."""
    import ast
    import textwrap

    from aiworkhub import server

    passed = {
        "confirm_destructive_change": True,
        "requested_risk_tier": "high",
        "risk_signals": ["manager_signal"],
        "reviewer_reports": [{"lens": "correctness"}],
        "reviewer_request_ids": ["rq-named"],
        "confirm_high_risk": True,
    }
    payload = {"commit_sha": "0" * 40, "reason": REASON}
    seen: dict = {}

    def _record(self, request_id, task_id, **kwargs):
        seen.update(kwargs, payload=process_launcher_accept_review._HAND_PROMOTION_PAYLOAD.get())
        return {"ok": False, "error": "recorded"}

    monkeypatch.setattr(process_launcher_accept_review, "accept_review", _record)
    process_launcher_accept_review.accept_review_hand_promotion(
        object(), REQUEST_ID, TASK_ID, hand_promotion=payload, **passed
    )
    assert seen == {**passed, "manager_correction": None, "payload": payload}

    # The MCP tool hands every one of them to that entry.
    tool = inspect.unwrap(server.aiworkhub_agent_accept_review)
    tree = ast.parse(textwrap.dedent(inspect.getsource(tool)))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "accept_review_hand_promotion"
    ]
    assert len(calls) == 1
    assert {keyword.arg for keyword in calls[0].keywords} == {
        *passed, "hand_promotion", "manager_correction",
    }


def _high_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """A profile demanding explicit approval, through the accept's own seam."""
    monkeypatch.setattr(
        process_launcher.quality_evidence,
        "resolve_risk_profile",
        lambda *a, **k: {
            "effective_tier": "high",
            "required_reviewer_lenses": [_nf01436.quality_evidence.LENS_CORRECTNESS],
            "combined_tree_required": False,
            "explicit_human_approval_required": True,
        },
    )


def test_high_tier_without_confirm_high_risk_is_refused(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The accept's risk-tier gate applies to a hand commit (item 3)."""
    _high_tier(monkeypatch)
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    refused = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(env, before, refused, "explicit_human_approval_missing")
    assert refused["effective_risk_tier"] == "high"

    confirmed = _accept(
        env, hand_promotion={"commit_sha": hand_sha, "reason": REASON}, confirm_high_risk=True
    )
    assert confirmed["ok"] is True, confirmed


def test_undisposed_blocking_finding_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open blocking finding refuses a hand commit as it refuses an accept (item 3)."""
    env = _make_env(tmp_path, monkeypatch, findings=[_nf01436._blocking_finding()])
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    assert result["ok"] is False, result
    assert result["accept_blockers"], result
    assert _nf01436.BLOCKING_FINDING_ID in json.dumps(result["accept_blockers"])
    _assert_refused_unchanged(env, before, result, str(result["accept_blockers"][0]["error"]))


def test_unverified_manager_is_refused_before_anything_is_written(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unverified manager is refused, never recorded as an actor (item 4)."""

    def _no_route() -> dict:
        raise RuntimeError("no manager route")

    monkeypatch.setattr(process_launcher.core, "manager_bootstrap", _no_route)
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(
        env, before, result, "hand_promotion_manager_unverified:manager_identity_unverified"
    )


def test_the_requests_own_base_commit_is_refused(env: SimpleNamespace) -> None:
    """A commit at or before the request's base cannot carry its candidate (item 5)."""
    _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": env.base, "reason": REASON})

    _assert_refused_unchanged(env, before, result, "hand_promotion_commit_not_after_base")


def test_a_missing_base_oid_fails_closed(env: SimpleNamespace) -> None:
    """No readable base, no ancestry proof: refused (item 5)."""
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    env.manager.cards[TASK_ID]["terminal_review"]["evidence"]["workspace"]["base_oid"] = ""
    before = _observed(env)

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    _assert_refused_unchanged(env, before, result, "hand_promotion_base_oid_unreadable")


def test_cleanup_oserror_still_records_the_accepted_retention_event(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A locked worktree (OSError) never skips the retention event (item 6)."""

    def _locked(*_args, **_kwargs) -> None:
        raise PermissionError("worktree locked")

    monkeypatch.setattr(process_launcher, "cleanup_workspace", _locked)
    hand_sha = _commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")

    result = _accept(env, hand_promotion={"commit_sha": hand_sha, "reason": REASON})

    assert result["ok"] is True, result
    assert "worktree locked" in result["cleanup_error"]
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")
    payload, disposition = env.manager.retention_events[-1]
    assert disposition == "retained_in_place"
    assert payload["state"] == "accepted" and payload["accepted"] is True
    assert payload["cleanup_error"] == result["cleanup_error"]
