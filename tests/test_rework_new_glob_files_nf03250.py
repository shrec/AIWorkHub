"""NF-2026-03250: a file a candidate created under a seeded glob is recorded absent.

``retained_terminal_rework_predecessor`` refused every retained candidate whose
changed path was missing from ``parent_baseline``, so a sound candidate with
new files could not be recovered.  A missing path now counts as recorded
absent only when it matches the seeded ``allowed_writes`` AND git proved,
before the write lease, that ``base_oid`` holds nothing there.  The gate sits
before every filesystem check, so the validator is driven with synthetic
evidence and the refusal reason after it (``..._workspace_invalid``, the repo
is deliberately absent) proves the baseline gate admitted the candidate.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from aiworkhub import task_store

REQUEST_ID = "d" * 32
BASELINE_INVALID = "retained_terminal_candidate_baseline_invalid"
PAST_BASELINE = "retained_terminal_candidate_workspace_invalid"
BASE_OID = "b" * 40
NEW_PATH = "src/pkg/mod_new.py"
OLD_PATH = "src/pkg/mod_old.py"
ALLOWED = ["src/pkg/*.py"]


def _review(tmp_path: Path, changed: list[str], recorded: list[str], allowed: list[str]):
    baseline = {path: "file:664:" + "0" * 64 for path in recorded}
    digests = {path: "1" * 64 for path in changed}
    authority = {
        "schema_id": "aiworkhub.python_candidate_authority.v1",
        "sources": [
            {"path": path, "state": "modified", "bytes_sha256": digests[path]}
            for path in changed
        ],
    }
    missing_repo = str(tmp_path / "absent-authority-repo")
    workspace = {
        "request_id": REQUEST_ID,
        "repo": missing_repo,
        "path": str(tmp_path / "absent-worktree"),
        "allowed_writes": list(allowed),
        "parent_baseline": baseline,
        "base_oid": BASE_OID,
        "python_candidate_authority": authority,
    }
    identity = {
        "request_id": REQUEST_ID,
        "task_id": "NF03250_TASK",
        "runner": "codex_worker_test",
        "topic": "rework_recovery",
        "repo": missing_repo,
        "claim_epoch": 1,
        "allowed_writes": list(allowed),
        "parent_baseline": baseline,
        "base_oid": BASE_OID,
    }
    review = {
        "request_id": REQUEST_ID,
        "claim_epoch": 1,
        "evidence": {
            "changed_paths": list(changed),
            "changed_path_hashes": digests,
            "request_identity": identity,
            "workspace": workspace,
            "python_candidate_authority": authority,
        },
    }
    card = {
        "runner": "codex_worker_test",
        "topic": "rework_recovery",
        "claim_epoch": 1,
        "launch_request_id": REQUEST_ID,
        "allowed_writes": list(allowed),
    }
    return card, review


def _validate(
    tmp_path: Path,
    changed: list[str],
    recorded: list[str],
    proof: dict[tuple[str, str], str],
    allowed: list[str] | None = None,
    event: str = "terminal_review",
) -> str:
    card, review = _review(tmp_path, changed, recorded, ALLOWED if allowed is None else allowed)
    descriptor, reason = task_store.retained_terminal_rework_predecessor(
        tmp_path,
        "NF03250_TASK",
        card,
        terminal_event=event,
        terminal_review=review,
        terminal_runner="codex_worker_test",
        committed_drift_proof=proof,
    )
    assert descriptor is None
    return reason


def _absent_proof(path: str) -> dict[tuple[str, str], str]:
    return {task_store._absent_at_base_key(BASE_OID, path): task_store._ABSENT_AT_BASE}


def test_new_glob_file_with_absent_proof_passes_baseline_gate(tmp_path: Path) -> None:
    reason = _validate(tmp_path, [NEW_PATH], [], _absent_proof(NEW_PATH))
    assert reason == PAST_BASELINE


def test_new_glob_file_passes_on_both_terminal_events(tmp_path: Path) -> None:
    for event in ("terminal_failure", "terminal_review"):
        reason = _validate(
            tmp_path, [NEW_PATH], [], _absent_proof(NEW_PATH), event=event
        )
        assert reason == PAST_BASELINE


def test_missing_path_without_absent_proof_is_still_refused(tmp_path: Path) -> None:
    # A path that exists at base_oid (or an unreadable base) yields no proof.
    assert _validate(tmp_path, [NEW_PATH], [], {}) == BASELINE_INVALID


def test_proof_for_another_path_or_base_does_not_admit(tmp_path: Path) -> None:
    other_path = _absent_proof(OLD_PATH)
    assert _validate(tmp_path, [NEW_PATH], [], other_path) == BASELINE_INVALID
    other_base = {
        task_store._absent_at_base_key("c" * 40, NEW_PATH): task_store._ABSENT_AT_BASE
    }
    assert _validate(tmp_path, [NEW_PATH], [], other_base) == BASELINE_INVALID


def test_path_outside_allowed_writes_is_still_refused(tmp_path: Path) -> None:
    reason = _validate(
        tmp_path, [NEW_PATH], [], _absent_proof(NEW_PATH), allowed=["tests/*.py"]
    )
    assert reason != PAST_BASELINE


def test_recorded_path_beside_a_new_one_keeps_the_map_authoritative(tmp_path: Path) -> None:
    reason = _validate(tmp_path, [OLD_PATH, NEW_PATH], [OLD_PATH], _absent_proof(NEW_PATH))
    assert reason == PAST_BASELINE
    assert _validate(tmp_path, [OLD_PATH, NEW_PATH], [OLD_PATH], {}) == BASELINE_INVALID


def test_is_new_glob_path_requires_missing_and_seeded_scope() -> None:
    baseline = {OLD_PATH: "file:1:" + "0" * 64}
    assert task_store._is_new_glob_path(NEW_PATH, baseline, ALLOWED) is True
    assert task_store._is_new_glob_path(OLD_PATH, baseline, ALLOWED) is False
    assert task_store._is_new_glob_path(NEW_PATH, baseline, ["docs/*.md"]) is False
    assert task_store._is_new_glob_path(NEW_PATH, baseline, None) is False


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def test_absent_at_base_oid_reads_git(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src" / "pkg").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / OLD_PATH).write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "--", OLD_PATH)
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    assert task_store._absent_at_base_oid(repo, base, NEW_PATH) is True
    assert task_store._absent_at_base_oid(repo, base, OLD_PATH) is False
    # A directory that exists at base holds content, so it is not absent.
    assert task_store._absent_at_base_oid(repo, base, "src/pkg") is False
    # A base that cannot be read keeps the existing refusal: never absent.
    assert task_store._absent_at_base_oid(repo, "f" * 40, NEW_PATH) is False
