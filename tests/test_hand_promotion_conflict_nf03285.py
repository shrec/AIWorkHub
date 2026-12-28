"""NF-2026-03285: a hand merge finishes a ``promotion_conflict`` card.

A candidate the finalizer could not merge reaches review with
``terminal_review.substatus == promotion_conflict`` and its declared validations
never run. The manager lands it by hand, but ``agent_accept_review(hand_promotion)``
refused with ``terminal_substatus_not_review_ready:promotion_conflict``.

These tests drive the real ``accept_review_hand_promotion`` over NF-2026-02524's
accept environment (a real git repository and the real ``task_engine``):

* a hand commit that covers the candidate paths and whose declared commands are
  green finishes the card; the dependent card becomes ready;
* a red command, a path that never landed, a critical tier and a high tier
  without ``confirm_high_risk`` each refuse by name and leave the card in review;
* every other non-ready substatus keeps its refusal text, and a
  ``promotion_conflict`` refusal without ``hand_promotion`` names the tool arg;
* a ``review_ready`` hand promotion runs no declared command;
* ONE predicate (``task_engine.hand_promotion_admits_substatus``) is consulted by
  all four refusal places.

Only the proof worktree and the command runner are replaced; coverage, the review
gate, the receipt and the dependency predicate are production code.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_accept_review,
    task_engine,
    task_store,
    worker_materialize,
    worker_workspace,
)

import test_accept_with_manager_correction_nf01436 as _nf01436  # noqa: E402
import test_hand_promotion_accept_nf02524 as _hp  # noqa: E402

TARGET = _hp.TARGET
TASK_ID = _hp.TASK_ID
REQUEST_ID = _hp.REQUEST_ID
LANDED = _hp.LANDED
REASON = _hp.REASON
COMMAND = "python -m pytest -q tests/test_demo.py"
EXTRA = "src/demo/extra.py"
EXTRA_BYTES = "EXTRA = 1\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _persist(env: SimpleNamespace) -> None:
    card = env.manager.cards[TASK_ID]
    _readiness, db_path = task_store._require_ready(env.repo)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET card_json = ? WHERE task_id = ?", (json.dumps(card), TASK_ID)
        )


def _conflict_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    substatus: str = "promotion_conflict",
    validation: tuple[str, ...] = (COMMAND,),
    with_reviewer: bool = False,
) -> SimpleNamespace:
    """The accept env, with the card as a finalizer leaves a promotion conflict."""
    env = _hp._make_env(tmp_path, monkeypatch)
    manager = env.manager
    card = manager.cards[TASK_ID]
    terminal = card["terminal_review"]
    terminal["substatus"] = substatus
    evidence = terminal["evidence"]
    if substatus != "review_ready":
        # The sealed evidence of a conflict has no manifest, validation or gate;
        # the manifest lives only on the finalization event.
        manager.events[REQUEST_ID][0]["attempt_artifact_manifest"] = evidence.pop(
            "attempt_artifact_manifest"
        )
        evidence["validation"] = []
        evidence["quality_gate"] = None
        card["deterministic_verification"] = {
            "applicable": True,
            "pass": False,
            "claim_epoch": _nf01436.CLAIM_EPOCH,
            "reason": "known_failure_substatus",
        }
    if validation:
        card["validation"] = list(validation)
    if not with_reviewer:
        # Reviewers are bound through the task store (the reviewer card names its
        # target), not the ledger: drop the card too, so none can be bound at all.
        manager.events.pop(_nf01436.QR_REQUEST_ID, None)
        manager.cards.pop(_nf01436.QR_TASK_ID, None)
        manager.dispositions.clear()
        _readiness, db_path = task_store._require_ready(env.repo)
        with closing(sqlite3.connect(db_path)) as conn, conn:
            conn.execute("DELETE FROM tasks WHERE task_id = ?", (_nf01436.QR_TASK_ID,))
    _persist(env)
    return env


def _proof_tree(
    env: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    run=None,
) -> SimpleNamespace:
    """Record (and fake) the detached proof tree and the command runner."""
    calls = SimpleNamespace(create=[], expand=[], run=[], cleanup=[])
    proof_path = tmp_path / "proof_tree"
    proof_home = tmp_path / "proof_home"

    def create(repo, request_id, card, mode, *args, **kwargs):
        calls.create.append((request_id, mode))
        return SimpleNamespace(
            repo=env.repo, request_id=request_id, path=proof_path, home=proof_home
        )

    def expand(path, card, repo, **kwargs):
        calls.expand.append(Path(path))

    def runner(workspace, authority, metadata):
        calls.run.append(Path(workspace.path))
        if run is not None:
            return run(workspace, authority, metadata)
        return [{"command": COMMAND, "returncode": 0, "stdout_tail": "1 passed"}]

    def cleanup(repo, path, home):
        calls.cleanup.append(Path(path))

    monkeypatch.setattr(worker_workspace, "create_workspace", create)
    monkeypatch.setattr(worker_materialize, "expand_full_tree", expand)
    monkeypatch.setattr(process_launcher, "_run_declared_validations", runner)
    monkeypatch.setattr(process_launcher, "cleanup_workspace", cleanup)
    calls.proof_path = proof_path
    return calls


def _set_tier(monkeypatch: pytest.MonkeyPatch, tier: str) -> None:
    # Mirrors ``quality_evidence._RISK_PROFILES``: high and critical both require
    # explicit human approval, which is what ``confirm_high_risk`` clears at high.
    monkeypatch.setattr(
        process_launcher.quality_evidence,
        "resolve_risk_profile",
        lambda *a, **k: {
            "effective_tier": tier,
            "required_reviewer_lenses": [],
            "combined_tree_required": False,
            "explicit_human_approval_required": tier in ("high", "critical"),
        },
    )


def _hand(env: SimpleNamespace) -> dict:
    sha = _hp._commit(env.repo, {TARGET: LANDED}, "manager lands the candidate by hand")
    return {"commit_sha": sha, "reason": REASON}


# ---------------------------------------------------------------------------
# Success.
# ---------------------------------------------------------------------------
def test_promotion_conflict_hand_merge_finishes_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    assert _hp.DEPENDENT_ID not in _hp._ready(env.repo)
    hand = _hand(env)

    result = _hp._accept(env, hand_promotion=hand)

    assert result["ok"] is True, result
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("finished", "done")
    evidence = card["accept_evidence"]
    assert evidence["review_basis"] == "manager_hand_merge"
    assert [row["command"] for row in evidence["validation"]] == [COMMAND]
    assert evidence["accepted_outcome_receipt"]["hand_promotion"]["commit_sha"] == hand["commit_sha"]
    # Proof ran on a detached "validation" tree with the union2 id shape, and it was removed.
    assert len(proof.create) == 1 and proof.create[0][1] == "validation"
    assert proof.create[0][0].startswith("union2_")
    assert proof.run == [proof.proof_path] and proof.proof_path in proof.cleanup
    # The dependent card is ready, through the launch gate's own predicate.
    assert _hp.DEPENDENT_ID in _hp._ready(env.repo)


def test_conflict_without_declared_command_passes_without_a_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch, validation=())
    proof = _proof_tree(env, tmp_path, monkeypatch)

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is True, result
    assert proof.create == [] and proof.run == []
    evidence = task_store.get_task(env.repo, TASK_ID)["accept_evidence"]
    assert evidence["review_basis"] == "manager_hand_merge" and evidence["validation"] == []


def test_path_already_holding_the_sealed_bytes_at_head_counts_as_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    _proof_tree(env, tmp_path, monkeypatch)
    _hp._commit(env.repo, {EXTRA: EXTRA_BYTES}, "an earlier merge already landed one path")
    sealed = env.manager.cards[TASK_ID]["terminal_review"]["evidence"]
    sealed["changed_path_hashes"][EXTRA] = _sha(EXTRA_BYTES)
    sealed["changed_paths"].append(EXTRA)
    _persist(env)

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is True, result


# ---------------------------------------------------------------------------
# Refusals leave the card in review.
# ---------------------------------------------------------------------------
def test_red_declared_command_is_refused_and_the_tree_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)

    def red(workspace, authority, metadata):
        raise worker_workspace.ValidationRunError(
            "validation_failed",
            [{"command": COMMAND, "returncode": 1, "stdout_tail": "FAILED test_demo", "stderr_tail": ""}],
        )

    proof = _proof_tree(env, tmp_path, monkeypatch, run=red)
    hand = _hand(env)
    before = _hp._observed(env)

    result = _hp._accept(env, hand_promotion=hand)

    _hp._assert_refused_unchanged(
        env, before, result, f"hand_promotion_validation_failed:{COMMAND}"
    )
    assert "FAILED test_demo" in result["validation_output_tail"]
    assert proof.cleanup == [proof.proof_path]


def test_candidate_path_that_did_not_land_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    sealed = env.manager.cards[TASK_ID]["terminal_review"]["evidence"]
    sealed["changed_path_hashes"][EXTRA] = _sha(EXTRA_BYTES)
    sealed["changed_paths"].append(EXTRA)
    _persist(env)
    hand = _hand(env)
    before = _hp._observed(env)

    result = _hp._accept(env, hand_promotion=hand)

    _hp._assert_refused_unchanged(
        env, before, result, f"hand_promotion_candidate_path_not_landed:{EXTRA}"
    )
    assert proof.create == [] and proof.run == []


def test_critical_tier_is_refused_even_with_confirm_high_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    _set_tier(monkeypatch, "critical")
    hand = _hand(env)
    before = _hp._observed(env)

    result = _hp._accept(env, hand_promotion=hand, confirm_high_risk=True)

    assert result["ok"] is False
    assert any(
        row["kind"] == "hand_promotion_critical_tier_refused" for row in result["accept_blockers"]
    ), result
    assert _hp._observed(env) == before
    assert proof.run == []


def test_high_tier_needs_confirm_high_risk_and_then_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    _set_tier(monkeypatch, "high")
    hand = _hand(env)
    before = _hp._observed(env)

    refused = _hp._accept(env, hand_promotion=hand)

    assert refused["ok"] is False
    assert not any(
        row["kind"] == "hand_promotion_critical_tier_refused"
        for row in refused["accept_blockers"]
    )
    assert refused["effective_risk_tier"] == "high"
    assert _hp._observed(env) == before and proof.run == []

    accepted = _hp._accept(env, hand_promotion=hand, confirm_high_risk=True)

    assert accepted["ok"] is True, accepted
    card = task_store.get_task(env.repo, TASK_ID)
    assert card["accept_evidence"]["review_basis"] == "manager_hand_merge"


# ---------------------------------------------------------------------------
# Unchanged behaviour.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("substatus", ["validation_failed", "worker_failed", "blocked"])
def test_other_non_ready_substatus_keeps_its_refusal_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, substatus: str
) -> None:
    env = _conflict_env(tmp_path, monkeypatch, substatus=substatus)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    hand = _hand(env)

    plain = process_launcher_accept_review.accept_review(env.manager, REQUEST_ID, TASK_ID)
    with_hand = _hp._accept(env, hand_promotion=hand)

    assert plain["ok"] is False and with_hand["ok"] is False
    assert plain["error"].startswith(f"terminal_substatus_not_review_ready:{substatus}")
    assert with_hand["error"] == plain["error"]
    assert "next" not in plain and "next" not in with_hand
    assert proof.create == [] and proof.run == []
    card = task_store.get_task(env.repo, TASK_ID)
    assert (card["status"], card["worker_status"]) == ("review", "review")


def test_conflict_refusal_without_hand_promotion_names_the_argument(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    _proof_tree(env, tmp_path, monkeypatch)

    result = process_launcher_accept_review.accept_review(env.manager, REQUEST_ID, TASK_ID)

    assert result["ok"] is False
    assert result["error"].startswith("terminal_substatus_not_review_ready:promotion_conflict")
    assert "hand_promotion" in result["next"]
    assert "aiworkhub_task_reject_review" in result["next"]


def test_review_ready_hand_promotion_runs_no_declared_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _hp._make_env(tmp_path, monkeypatch)
    env.manager.cards[TASK_ID]["validation"] = [COMMAND]
    _persist(env)

    def forbidden(*args, **kwargs):
        raise AssertionError("a review_ready hand promotion must run no declared command")

    monkeypatch.setattr(worker_workspace, "create_workspace", forbidden)
    monkeypatch.setattr(worker_materialize, "expand_full_tree", forbidden)
    monkeypatch.setattr(process_launcher, "_run_declared_validations", forbidden)

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is True, result
    evidence = task_store.get_task(env.repo, TASK_ID)["accept_evidence"]
    assert "review_basis" not in evidence and "validation" not in evidence


def test_review_ready_card_still_needs_its_reviewer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch, substatus="review_ready", validation=())

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is False
    assert "required_reviewer_missing" in json.dumps(result)


# ---------------------------------------------------------------------------
# One predicate for the four refusal places.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("substatus", "hand_promotion", "expected"),
    [
        ("promotion_conflict", {"commit_sha": "a" * 40, "reason": "r"}, True),
        ("promotion_conflict", None, False),
        ("promotion_conflict", {}, False),
        ("promotion_conflict", "x", False),
        ("review_ready", {"commit_sha": "a" * 40}, False),
        ("validation_failed", {"commit_sha": "a" * 40}, False),
        ("", {"commit_sha": "a" * 40}, False),
        (None, {"commit_sha": "a" * 40}, False),
    ],
)
def test_predicate_admits_exactly_promotion_conflict_with_hand_promotion(
    substatus: object, hand_promotion: object, expected: bool
) -> None:
    assert task_engine.hand_promotion_admits_substatus(substatus, hand_promotion) is expected


def test_all_four_refusal_places_consult_the_one_predicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    _proof_tree(env, tmp_path, monkeypatch)
    real = task_engine.hand_promotion_admits_substatus
    sites: set[tuple[str, str]] = set()

    def spy(substatus, hand_promotion):
        frame = sys._getframe(1)
        sites.add((Path(frame.f_code.co_filename).name, frame.f_code.co_name))
        return real(substatus, hand_promotion)

    monkeypatch.setattr(task_engine, "hand_promotion_admits_substatus", spy)

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is True, result
    assert {
        ("process_launcher_accept_review.py", "accept_review"),
        ("process_launcher_accept_review.py", "fold_accept_blockers"),
        ("task_engine.py", "accept_review"),
    } <= sites, sites


def test_a_false_predicate_closes_the_launcher_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _conflict_env(tmp_path, monkeypatch)
    proof = _proof_tree(env, tmp_path, monkeypatch)
    monkeypatch.setattr(task_engine, "hand_promotion_admits_substatus", lambda *a: False)

    result = _hp._accept(env, hand_promotion=_hand(env))

    assert result["ok"] is False
    assert result["error"].startswith("terminal_substatus_not_review_ready:promotion_conflict")
    assert proof.run == []
