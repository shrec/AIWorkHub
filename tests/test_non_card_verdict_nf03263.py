"""NF-2026-03263: a fix over lines no accepted card wrote stores the proven negative verdict.

Real git and a real canonical store throughout (nothing stubs blame). The one
verdict this file pins is the write-once ``attribution_json`` with state
``non_card_change``: it is written only when every blamed line is PROVEN
unexplained by any accepted card. A git failure, an undecided commit or an
ambiguous match keeps the ``no_receipt`` unknown reason and writes nothing.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from aiworkhub import (
    defect_attribution,
    needfix_store,
    sdlc_attribution,
    sdlc_outcome_metrics,
    task_store,
)

REPOSITORY_ID = "repo_non_card_verdict_fixture"

LEGACY = "src/pkg/legacy.py"
OLD_NAME = "src/pkg/old_name.py"
ALPHA = "src/pkg/alpha.py"


# --------------------------------------------------------------------------
# fixture plumbing: a real repository, a real store, real receipts
# --------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_PREFIX",
    ):
        env.pop(key, None)
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        cwd=str(repo), capture_output=True, env=env, timeout=60,
    )
    if result.returncode != 0:
        # Name git's own words: a bare CalledProcessError hides why git refused.
        raise RuntimeError(
            f"git {' '.join(args)} exited {result.returncode}: "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout.decode().strip()


def _digest(payload) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _write(repo: Path, relative: str, lines: list[str]) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def _commit(repo: Path, message: str, *relatives: str) -> str:
    _git(repo, "add", "--", *relatives)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _new_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    needfix_store.initialize_repository(repo)
    _git(repo, "init")
    _git(repo, "config", "user.email", "fixture@example.com")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    # No background gc/maintenance may hold index.lock or repack under a later call.
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "maintenance.auto", "false")
    return repo


def _seal(repo: Path, task_id: str, request_id: str, base_oid: str, paths: list[str]) -> dict:
    """A receipt over the bytes ``paths`` hold on disk right now."""
    promoted = sorted(set(paths))
    hashes = {
        relative: hashlib.sha256((repo / relative).read_bytes()).hexdigest()
        for relative in promoted
    }
    receipt = {
        "schema_id": needfix_store.ACCEPTED_OUTCOME_RECEIPT_SCHEMA_ID,
        "task_id": task_id,
        "request_id": request_id,
        "claim_epoch": 1,
        "base_oid": base_oid,
        "promoted_paths": promoted,
        "changed_path_hashes": hashes,
        "attempt_artifact_manifest_id": _digest({"artifacts": ["metadata.json"]}),
        "repository_revision": "sha256:" + _digest(
            {"base_oid": base_oid, "changed_path_hashes": hashes}
        ),
    }
    receipt["receipt_id"] = "sha256:" + _digest(receipt)
    return receipt


def _insert_accepted_card(repo: Path, task_id: str, request_id: str, receipt: dict) -> None:
    card = {
        "runner": "fixture_runner",
        "topic": "coding",
        "risk_tier": "low",
        "status": "finished",
        "claim_epoch": receipt["claim_epoch"],
        "accepted_request_id": request_id,
        "accept_evidence": {"accepted_outcome_receipt": receipt},
    }
    now = "2026-09-01T00:00:00+00:00"
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, claimed_by, claimed_at, "
            "started_at, origin_thread_id) VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, ?)",
            (
                task_id, "fixture_runner", "coding", "finished", "finished",
                json.dumps(card), now, now, "fixture_runner", now, now, f"thread-{task_id}",
            ),
        )
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES (?, 'accept_review', 'fixture_runner', ?, ?)",
            (
                task_id,
                json.dumps({"request_id": request_id, "accepted_outcome_receipt": receipt}),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _accept(repo: Path, name: str, base_oid: str, paths: list[str]) -> str:
    task_id = f"FIXTURE_{name.upper()}"
    request_id = f"req-{name}"
    _insert_accepted_card(repo, task_id, request_id, _seal(repo, task_id, request_id, base_oid, paths))
    return task_id


def _needfix_for(repo: Path, title: str, task_id: str) -> str:
    record = needfix_store.capture_proposal(
        repo, title=title, description=f"{title} -- fixture", evidence={"origin": "fixture"},
    )
    needfix_id = record["id"]
    needfix_store.triage_needfix(repo, needfix_id)
    needfix_store.accept_needfix(repo, needfix_id)
    needfix_store.link_existing_task(
        repo, needfix_id, task_id,
        lambda wanted: task_store.get_task(repo, wanted),
        task_store.canonical_status,
    )
    return needfix_id


def _attribution_of(repo: Path, needfix_id: str):
    return needfix_store.get_needfix(repo, needfix_id)["attribution_json"]


@pytest.fixture
def pre_card_fix(tmp_path: Path) -> dict:
    """A fix whose deleted line was written before any accepted card existed.

    c0 legacy.py (nobody's card)   c1 alpha.py -> card X
    c2 legacy.py line 1 rewritten  -> card F, the fix; line 1 blames c0
    """
    repo = _new_repo(tmp_path)
    _write(repo, LEGACY, ["legacy one", "legacy two", "legacy three"])
    commit_0 = _commit(repo, "base", LEGACY)

    _write(repo, ALPHA, ["alpha one", "alpha two"])
    commit_x = _commit(repo, "card X", ALPHA)
    task_x = _accept(repo, "x", commit_0, [ALPHA])

    _write(repo, LEGACY, ["legacy one fixed", "legacy two", "legacy three"])
    commit_f = _commit(repo, "card F", LEGACY)
    task_f = _accept(repo, "f", commit_x, [LEGACY])
    return {
        "repo": repo,
        "commit_0": commit_0,
        "commit_x": commit_x,
        "commit_f": commit_f,
        "task_x": task_x,
        "needfix": _needfix_for(repo, "legacy one was wrong", task_f),
    }


# --------------------------------------------------------------------------
# the proven verdict
# --------------------------------------------------------------------------

def test_a_fix_over_pre_card_lines_stores_the_non_card_verdict_once(pre_card_fix: dict) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.NON_CARD
    assert result.attributed is False
    assert result.caused_by is None
    assert result.written is True
    assert result.unexplained_lines == 1
    assert _attribution_of(repo, needfix_id) == {
        "schema_id": needfix_store.ATTRIBUTION_SCHEMA_ID,
        "state": "non_card_change",
        "method": "szz_blame_v1",
        "fix_commit": pre_card_fix["commit_f"],
        "introducing_commits": [pre_card_fix["commit_0"]],
        "evidence": {"unexplained_lines": 1},
    }
    assert needfix_store.get_needfix(repo, needfix_id)["caused_by"] is None


def test_outcome_metrics_count_the_stored_verdict_as_non_card(pre_card_fix: dict) -> None:
    repo = pre_card_fix["repo"]
    before = sdlc_outcome_metrics.read_repository_metrics(
        repo, repository_id=REPOSITORY_ID, limit=50
    )["escaped_defect_attribution"]
    assert before["non_card"] == 0

    sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, pre_card_fix["needfix"])

    after = sdlc_outcome_metrics.read_repository_metrics(
        repo, repository_id=REPOSITORY_ID, limit=50
    )["escaped_defect_attribution"]
    assert after["non_card"] == 1
    assert after["numerator"] == 0


def test_a_second_run_writes_nothing_new(pre_card_fix: dict) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]
    first = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)
    stored = _attribution_of(repo, needfix_id)

    second = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert first.written is True
    assert second.reason == sdlc_attribution.NON_CARD
    assert second.written is False
    assert _attribution_of(repo, needfix_id) == stored


def test_write_false_decides_but_writes_nothing(pre_card_fix: dict) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id, write=False)

    assert result.reason == sdlc_attribution.NON_CARD
    assert result.written is False
    assert _attribution_of(repo, needfix_id) is None
    assert needfix_store.get_needfix(repo, needfix_id)["caused_by"] is None


def test_attribute_all_counts_non_card_apart_from_unknown(pre_card_fix: dict) -> None:
    report = sdlc_attribution.attribute_all(pre_card_fix["repo"], REPOSITORY_ID)

    assert report.considered == 1
    assert report.non_card == 1
    assert report.attributed == 0
    assert report.unknown == 0
    assert report.written == 1
    assert report.unknown_by_reason == {}
    assert _attribution_of(pre_card_fix["repo"], pre_card_fix["needfix"]) is not None


# --------------------------------------------------------------------------
# anything short of proof keeps the unknown reason and writes nothing
# --------------------------------------------------------------------------

def _assert_nothing_written(repo: Path, needfix_id: str) -> None:
    row = needfix_store.get_needfix(repo, needfix_id)
    assert row["attribution_json"] is None
    assert row["caused_by"] is None


def test_a_blame_failure_writes_nothing(pre_card_fix: dict, monkeypatch) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]
    monkeypatch.setattr(sdlc_attribution, "blamed_commits", lambda *args, **kwargs: None)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.UNKNOWN_GIT_UNAVAILABLE
    assert result.written is False
    _assert_nothing_written(repo, needfix_id)


def test_a_path_unreadable_at_the_blamed_commit_is_undecided(
    pre_card_fix: dict, monkeypatch
) -> None:
    """``commit_path_sha256`` answers None for 'absent' and for 'git failed' alike."""
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]
    real = sdlc_attribution.commit_path_sha256
    blamed = pre_card_fix["commit_0"]

    def unreadable(repo_root, commit, path):
        return None if commit == blamed else real(repo_root, commit, path)

    monkeypatch.setattr(sdlc_attribution, "commit_path_sha256", unreadable)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    _assert_nothing_written(repo, needfix_id)


def test_a_rename_before_the_blamed_commit_is_undecided(tmp_path: Path) -> None:
    """Blame follows a rename, so the blamed commit holds the file under another name."""
    repo = _new_repo(tmp_path)
    _write(repo, OLD_NAME, ["legacy one", "legacy two", "legacy three"])
    commit_0 = _commit(repo, "base", OLD_NAME)
    _write(repo, ALPHA, ["alpha one", "alpha two"])
    commit_x = _commit(repo, "card X", ALPHA)
    _accept(repo, "x", commit_0, [ALPHA])
    _git(repo, "mv", OLD_NAME, LEGACY)
    # `git mv` already staged both sides of the rename; the old path is gone
    # from the index and the tree, so naming it to `git add` is a pathspec error.
    commit_rename = _commit(repo, "rename", LEGACY)
    _write(repo, LEGACY, ["legacy one fixed", "legacy two", "legacy three"])
    _commit(repo, "card F", LEGACY)
    task_f = _accept(repo, "f", commit_rename, [LEGACY])
    needfix_id = _needfix_for(repo, "legacy one was wrong", task_f)
    assert commit_x != commit_rename

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    _assert_nothing_written(repo, needfix_id)


def test_a_holding_commit_walk_that_fails_is_undecided(tmp_path: Path, monkeypatch) -> None:
    """A card matches the blamed bytes but git cannot say where it first landed."""
    repo = _new_repo(tmp_path)
    _write(repo, LEGACY, ["legacy one", "legacy two", "legacy three"])
    commit_z = _commit(repo, "card Z", LEGACY)
    _accept(repo, "z", commit_z, [LEGACY])
    _write(repo, LEGACY, ["legacy one fixed", "legacy two", "legacy three"])
    _commit(repo, "card F", LEGACY)
    task_f = _accept(repo, "f", commit_z, [LEGACY])
    needfix_id = _needfix_for(repo, "legacy one was wrong", task_f)

    real = sdlc_attribution.AcceptedCatalog.holding_commit

    def holding(self, card, *args, stop_at=None, **kwargs):
        if stop_at is not None:
            return None, sdlc_attribution.GIT_UNAVAILABLE
        return real(self, card, *args, stop_at=stop_at, **kwargs)

    monkeypatch.setattr(sdlc_attribution.AcceptedCatalog, "holding_commit", holding)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    _assert_nothing_written(repo, needfix_id)


def test_a_row_that_already_has_a_cause_is_left_alone(pre_card_fix: dict) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]
    catalog = sdlc_attribution.load_accepted_catalog(repo, REPOSITORY_ID)
    card_x = catalog.card_for_task(pre_card_fix["task_x"])
    assert card_x is not None
    needfix_store.update_needfix(
        repo, needfix_id, caused_by=card_x.identity,
        repository_id=REPOSITORY_ID, verify_accepted_outcome=catalog.verify_accepted_outcome,
    )

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    assert _attribution_of(repo, needfix_id) is None
    assert needfix_store.get_needfix(repo, needfix_id)["caused_by"] == dict(card_x.identity)


def test_a_row_that_already_has_a_verdict_is_left_alone(pre_card_fix: dict) -> None:
    repo, needfix_id = pre_card_fix["repo"], pre_card_fix["needfix"]
    recorded = {
        "schema_id": needfix_store.ATTRIBUTION_SCHEMA_ID,
        "state": "non_card_change",
        "method": "szz_blame_v1",
        "fix_commit": "a" * 40,
        "introducing_commits": ["b" * 40],
        "evidence": {"unexplained_lines": 9},
    }
    needfix_store.update_needfix(repo, needfix_id, attribution_json=recorded)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.written is False
    assert _attribution_of(repo, needfix_id) == recorded


# --------------------------------------------------------------------------
# a card-explained line still names its card
# --------------------------------------------------------------------------

def test_a_mixed_fix_is_attributed_to_the_card_and_stores_no_verdict(tmp_path: Path) -> None:
    repo = _new_repo(tmp_path)
    _write(repo, LEGACY, ["legacy one", "legacy two"])
    commit_0 = _commit(repo, "base", LEGACY)
    _write(repo, ALPHA, ["alpha one", "alpha two"])
    commit_a = _commit(repo, "card A", ALPHA)
    task_a = _accept(repo, "a", commit_0, [ALPHA])
    _write(repo, LEGACY, ["legacy one fixed", "legacy two"])
    _write(repo, ALPHA, ["alpha one fixed", "alpha two"])
    _commit(repo, "card F", LEGACY, ALPHA)
    task_f = _accept(repo, "f", commit_a, [LEGACY, ALPHA])
    needfix_id = _needfix_for(repo, "both were wrong", task_f)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.reason == sdlc_attribution.ATTRIBUTED
    assert result.unexplained_lines == 1
    assert result.blamed_lines == {f"{task_a}:req-a": 1}
    assert _attribution_of(repo, needfix_id) is None
    assert needfix_store.get_needfix(repo, needfix_id)["caused_by"] is not None


# --------------------------------------------------------------------------
# the dead decision code is gone
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["attribute_needfix", "attribute_many", "_majority"])
def test_defect_attribution_no_longer_decides_anything(name: str) -> None:
    assert not hasattr(defect_attribution, name)


def test_defect_attribution_keeps_the_blame_helpers_reviewer_eval_uses() -> None:
    for name in ("blame_fix", "blamed_line_ranges", "_deleted_modified_src_lines"):
        assert callable(getattr(defect_attribution, name))
    assert "only" in (defect_attribution.__doc__ or "")


def test_close_for_accepted_task_has_no_attribution_parameters() -> None:
    parameters = set(inspect.signature(needfix_store.close_for_accepted_task).parameters)

    assert parameters == {"repo_root", "task_id", "accepted_request_id"}


def test_the_backfill_script_is_deleted() -> None:
    root = Path(__file__).resolve().parent.parent
    assert not (root / "scripts" / "needfix_attribution_backfill.py").exists()


# --------------------------------------------------------------------------
# the same decisions with the git seams stubbed, so they run where native git
# cannot (the AppContainer validation lane skips every real-git test above)
# --------------------------------------------------------------------------

FIX_COMMIT = "c" * 40
BLAMED_COMMIT = "a" * 40


@pytest.fixture
def seamed(tmp_path: Path, monkeypatch) -> dict:
    """Real stores and receipts; git answers come from the stubs below."""
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    needfix_store.initialize_repository(repo)
    _write(repo, ALPHA, ["alpha one"])
    _accept(repo, "x", "1" * 40, [ALPHA])
    _write(repo, LEGACY, ["legacy one fixed"])
    task_f = _accept(repo, "f", "2" * 40, [LEGACY])
    needfix_id = _needfix_for(repo, "legacy one was wrong", task_f)

    monkeypatch.setattr(sdlc_attribution, "deleted_preimage_ranges", lambda *a, **k: [(1, 1)])
    monkeypatch.setattr(sdlc_attribution, "blamed_commits", lambda *a, **k: [BLAMED_COMMIT])
    # Readable bytes at the blamed commit that no card's receipt carries.
    monkeypatch.setattr(sdlc_attribution, "commit_path_sha256", lambda *a, **k: "f" * 64)
    monkeypatch.setattr(
        sdlc_attribution.AcceptedCatalog, "holding_commit",
        lambda self, card, *a, **k: (FIX_COMMIT, ""),
    )
    return {"repo": repo, "needfix": needfix_id}


def test_seamed_proven_unexplained_line_stores_the_verdict_once(seamed: dict) -> None:
    repo, needfix_id = seamed["repo"], seamed["needfix"]

    first = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)
    second = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert first.reason == sdlc_attribution.NON_CARD
    assert first.written is True
    assert first.caused_by is None
    assert second.reason == sdlc_attribution.NON_CARD
    assert second.written is False
    assert _attribution_of(repo, needfix_id) == {
        "schema_id": needfix_store.ATTRIBUTION_SCHEMA_ID,
        "state": "non_card_change",
        "method": "szz_blame_v1",
        "fix_commit": FIX_COMMIT,
        "introducing_commits": [BLAMED_COMMIT],
        "evidence": {"unexplained_lines": 1},
    }
    assert needfix_store.get_needfix(repo, needfix_id)["caused_by"] is None


def test_seamed_write_false_writes_nothing(seamed: dict) -> None:
    repo, needfix_id = seamed["repo"], seamed["needfix"]

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id, write=False)

    assert result.reason == sdlc_attribution.NON_CARD
    assert result.written is False
    _assert_nothing_written(repo, needfix_id)


def test_seamed_attribute_all_counts_non_card_apart_from_unknown(seamed: dict) -> None:
    report = sdlc_attribution.attribute_all(seamed["repo"], REPOSITORY_ID)

    assert (report.considered, report.non_card, report.attributed, report.unknown) == (1, 1, 0, 0)
    assert report.written == 1
    assert report.unknown_by_reason == {}


def test_seamed_unreadable_blamed_path_is_undecided(seamed: dict, monkeypatch) -> None:
    monkeypatch.setattr(sdlc_attribution, "commit_path_sha256", lambda *a, **k: None)

    result = sdlc_attribution.attribute_needfix(seamed["repo"], REPOSITORY_ID, seamed["needfix"])

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    _assert_nothing_written(seamed["repo"], seamed["needfix"])


def test_seamed_blame_failure_keeps_git_unavailable(seamed: dict, monkeypatch) -> None:
    monkeypatch.setattr(sdlc_attribution, "blamed_commits", lambda *a, **k: None)

    result = sdlc_attribution.attribute_needfix(seamed["repo"], REPOSITORY_ID, seamed["needfix"])

    assert result.reason == sdlc_attribution.UNKNOWN_GIT_UNAVAILABLE
    assert result.written is False
    _assert_nothing_written(seamed["repo"], seamed["needfix"])


def test_seamed_a_blamed_commit_that_is_not_an_object_id_is_refused(
    seamed: dict, monkeypatch
) -> None:
    monkeypatch.setattr(sdlc_attribution, "blamed_commits", lambda *a, **k: ["not-a-commit"])

    result = sdlc_attribution.attribute_needfix(seamed["repo"], REPOSITORY_ID, seamed["needfix"])

    assert result.reason == sdlc_attribution.UNKNOWN_NO_RECEIPT
    assert result.written is False
    _assert_nothing_written(seamed["repo"], seamed["needfix"])


def test_seamed_a_row_with_a_verdict_is_left_alone(seamed: dict) -> None:
    repo, needfix_id = seamed["repo"], seamed["needfix"]
    recorded = {
        "schema_id": needfix_store.ATTRIBUTION_SCHEMA_ID,
        "state": "non_card_change",
        "method": "szz_blame_v1",
        "fix_commit": "d" * 40,
        "introducing_commits": ["b" * 40],
        "evidence": {"unexplained_lines": 9},
    }
    needfix_store.update_needfix(repo, needfix_id, attribution_json=recorded)

    result = sdlc_attribution.attribute_needfix(repo, REPOSITORY_ID, needfix_id)

    assert result.written is False
    assert _attribution_of(repo, needfix_id) == recorded
