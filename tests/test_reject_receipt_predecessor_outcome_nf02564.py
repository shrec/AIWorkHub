"""NF-2026-02564: a reject receipt names its predecessor-resolution outcome.

Measured on a hosted project (2026-12-08/09): rejecting a 39-file
validation_failed candidate reported ``predecessor_changed_paths_count`` 0 with
no reason, and the rework silently started from clean HEAD.  The candidate had
no ``rework_delta`` descriptor, so ``reject_review`` discarded its retained
worktree even though every changed path still hashed to the sealed map.

Every test drives the real ``core.reject_review`` and projects the receipt with
``server._reject_review_receipt_fields`` -- the exact fields the MCP reject
tool returns.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import core, server, task_store, worker_workspace  # noqa: E402

NOW = "2026-12-09T00:00:00+00:00"
CLAIM_EPOCH = 4
REASON = "repair the failing validation"
FILES = {
    "docs/three.md": b"# three\n",
    "src/one.py": b"one = 1\n",
    "src/two.py": b"two = 2\n",
}
RECEIPT_KEYS = {
    "to",
    "reason_identity",
    "failure_category",
    "failure_category_source",
    "request_id",
    "claim_epoch",
    "prior_episode",
    "predecessor_changed_paths_count",
    "predecessor_workspace_reused",
    "rework_delta_reuse_error",
    "residual_identities_count",
}


def _db(root: Path) -> Path:
    return task_store.storage_readiness(root).canonical_db


def _insert(root: Path, task_id: str, card: dict) -> None:
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, "claude_coding", "coding", "solo", "review", "review", "normal",
             "obj", json.dumps(card), NOW, NOW, "claude_coding"),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def coord(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    # The retained worktree must sit under this repository's own runtime root.
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    tok = tmp_path / "coordinator.token"
    # Created owner-only at open time, so no chmod is needed on any platform.
    fd = os.open(tok, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("coord-token\n")
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(tok))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    return root


def _validation_failed_card(root: Path, task_id: str, request_id: str) -> tuple[dict, Path]:
    """A validation_failed review with a retained worktree and no descriptor."""
    worktree = (
        worker_workspace.configured_runtime_root(root) / "worktrees" / request_id / "worktree"
    )
    for relative, data in FILES.items():
        target = worktree / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    workspace = {
        "request_id": request_id,
        "task_id": task_id,
        "repo": str(root),
        "path": str(worktree),
        "home": str(worktree.parent / "home"),
        "allowed_writes": sorted(FILES),
        "parent_baseline": {},
        "workspace_baseline": {},
    }
    card = {
        "claim_epoch": CLAIM_EPOCH,
        "allowed_writes": sorted(FILES),
        "terminal_review": {
            "claim_epoch": CLAIM_EPOCH,
            "substatus": "validation_failed",
            "request_id": request_id,
            "evidence": {
                "request_identity": {"request_id": request_id, "task_id": task_id},
                "workspace": workspace,
                "changed_paths": sorted(FILES),
                "changed_path_hashes": {
                    relative: hashlib.sha256(data).hexdigest()
                    for relative, data in FILES.items()
                },
            },
        },
    }
    return card, worktree


def _reject(task_id: str, to: str = "pending") -> tuple[dict, dict, dict]:
    res = core.reject_review(task_id, REASON, to=to)
    assert res["ok"] is True, res
    card = json.loads(res["stdout"])
    receipt = server._reject_review_receipt_fields(card, task_id=task_id, reason=REASON, to=to)
    return res, card, receipt


def test_validation_failed_without_descriptor_reuses_its_retained_worktree(coord):
    task_id = "T_VF_REUSE_NF02564"
    request_id = "1" * 32
    card, _worktree = _validation_failed_card(coord, task_id, request_id)
    _insert(coord, task_id, card)

    res, persisted, receipt = _reject(task_id)

    assert set(receipt) == RECEIPT_KEYS
    assert receipt["predecessor_changed_paths_count"] == len(FILES)
    assert receipt["predecessor_workspace_reused"] is True
    assert receipt["rework_delta_reuse_error"] is None
    assert "rework_delta_recovery" not in res
    feedback = persisted["review_feedback"]
    assert feedback["predecessor_changed_paths"] == sorted(FILES)
    assert feedback["predecessor_workspace_reused"] is True
    assert feedback["rework_delta_reuse_error"] is None

    # The relaunch starts from that workspace: the pinned predecessor carries an
    # authenticated delta whose materialized bytes are the retained candidate's.
    predecessor = persisted["rework_predecessor"]
    assert predecessor["request_id"] == request_id
    assert predecessor["terminal_substatus"] == "validation_failed"
    assert predecessor["changed_path_hashes"] == card["terminal_review"]["evidence"][
        "changed_path_hashes"
    ]
    assert worker_workspace.has_verified_rework_delta(predecessor, authority_repo=coord)
    successor = coord / "successor-worktree"
    successor.mkdir()
    seeded = worker_workspace.materialize_rework_delta_artifact(
        artifact=predecessor["delta_artifact"],
        authority_repo=coord,
        request_id=predecessor["request_id"],
        task_id=predecessor["task_id"],
        claim_epoch=predecessor["claim_epoch"],
        worktree=successor,
        expected_path_hashes=predecessor["changed_path_hashes"],
        allowed_writes=tuple(sorted(FILES)),
    )
    assert sorted(seeded) == sorted(FILES)
    for relative, data in FILES.items():
        assert (successor / relative).read_bytes() == data


def _mutate_one_byte(worktree: Path) -> None:
    target = worktree / "src" / "two.py"
    target.write_bytes(target.read_bytes().replace(b"2", b"3"))


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda worktree: shutil.rmtree(worktree), id="worktree_removed"),
        pytest.param(_mutate_one_byte, id="hash_mismatch"),
    ],
)
def test_unusable_retained_worktree_resets_to_head_and_names_the_error(coord, damage):
    task_id = "T_VF_RESET_NF02564"
    request_id = "2" * 32
    card, worktree = _validation_failed_card(coord, task_id, request_id)
    damage(worktree)
    _insert(coord, task_id, card)

    res, persisted, receipt = _reject(task_id)

    assert set(receipt) == RECEIPT_KEYS
    assert receipt["predecessor_changed_paths_count"] == 0
    assert receipt["predecessor_workspace_reused"] is False
    assert receipt["rework_delta_reuse_error"] == "rework_delta_descriptor_missing"
    assert res["rework_delta_recovery"] == {
        "schema_id": "aiworkhub.rework_delta_recovery.v1",
        "state": "discarded_untrusted_delta",
        "reason": "rework_delta_descriptor_missing",
        "predecessor_request_id": request_id,
    }
    # Today's reset-to-HEAD behaviour is kept: nothing is pinned for reuse.
    assert "rework_predecessor" not in persisted
    assert persisted["review_feedback"]["predecessor_changed_paths"] == []


def test_review_ready_reject_keeps_its_receipt_values_plus_the_outcome(coord):
    task_id = "T_RR_NF02564"
    request_id = "review-request-nf02564"
    workspace = {
        "request_id": request_id,
        "repo": str(coord),
        "path": f"/tmp/aiworkhub-worktrees/{request_id}/worktree",
        "home": f"/tmp/aiworkhub-worktrees/{request_id}/home",
        "allowed_writes": ["out/result.txt"],
        "parent_baseline": {},
        "workspace_baseline": {},
    }
    _insert(coord, task_id, {
        "allowed_writes": ["out/result.txt"],
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {"request_id": request_id},
                "workspace": workspace,
                "changed_path_hashes": {"out/result.txt": "a" * 64},
            },
        },
    })

    res, persisted, receipt = _reject(task_id)

    assert set(receipt) == RECEIPT_KEYS
    assert receipt["to"] == "pending"
    assert receipt["request_id"] == request_id
    assert receipt["reason_identity"] == {
        "bytes": len(REASON.encode("utf-8")),
        "sha256": hashlib.sha256(REASON.encode("utf-8")).hexdigest(),
        "truncated": False,
    }
    assert receipt["predecessor_changed_paths_count"] == 1
    assert receipt["residual_identities_count"] == 0
    assert receipt["predecessor_workspace_reused"] is True
    assert receipt["rework_delta_reuse_error"] is None
    assert "rework_delta_recovery" not in res
    assert persisted["rework_predecessor"]["request_id"] == request_id


def test_retired_card_reject_reports_no_reuse_and_no_error(coord):
    task_id = "T_RETIRED_NF02564"
    request_id = "3" * 32
    card, _worktree = _validation_failed_card(coord, task_id, request_id)
    _insert(coord, task_id, card)

    _res, persisted, receipt = _reject(task_id, to="archived")

    assert set(receipt) == RECEIPT_KEYS
    assert receipt["predecessor_changed_paths_count"] == 0
    assert receipt["predecessor_workspace_reused"] is False
    assert receipt["rework_delta_reuse_error"] is None
    assert "predecessor_workspace_reused" not in persisted["review_feedback"]


def test_legacy_feedback_without_the_outcome_projects_fail_closed(coord):
    card = {
        "review_feedback": {
            "schema_id": "aiworkhub.rework_feedback_delta.v1",
            "predecessor_changed_paths": ["a.py"],
            "residual_identities": [],
            "predecessor_workspace_reused": "yes",
            "rework_delta_reuse_error": 7,
        }
    }

    receipt = server._reject_review_receipt_fields(
        card, task_id="T_LEGACY_NF02564", reason="r", to="pending"
    )

    assert receipt["predecessor_changed_paths_count"] == 1
    assert receipt["predecessor_workspace_reused"] is False
    assert receipt["rework_delta_reuse_error"] is None
