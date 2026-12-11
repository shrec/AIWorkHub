"""NF-2026-02591: reject/accept receipts fold needfix scope_files.

``draft_from_review_evidence`` stays the full, filing-ready draft. Only the
receipt copy is folded to ``{count, sha256, first_n}`` by
``fold_draft_for_receipt``, which is pure and total.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    core,
    needfix_store,
    process_launcher_accept_review,
    task_store,
)

NOW = "2026-07-20T00:00:00+00:00"
SESSION_ID = "019f5097-6dbe-7172-870a-945afc5f3bfa"
LIMIT = 12000


def _compact(value) -> int:
    return len(json.dumps(value, separators=(",", ":")).encode("utf-8"))


def _paths(n: int = 74) -> list[str]:
    # Deliberately unsorted so the sorted() contract is observable.
    return [f"src/aiworkhub/generated/module_{(i * 31) % n:03d}_{'x' * 40}.py" for i in range(n)]


def _card(task_id: str = "T-FOLD", request_id: str = "R-FOLD", n_paths: int = 74) -> dict:
    findings = [
        {"id": f"F-{i}", "severity": "high", "disposition": "defect",
         "category": "general", "summary": f"defect number {i}",
         "evidence": "no location is given here"}
        for i in range(5)
    ]
    return {
        "task_id": task_id,
        "runner": "claude_coding",
        "topic": "coding",
        "status": "review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "error": "quality_gate_failed",
                "request_identity": {"request_id": request_id, "task_id": task_id},
                "changed_paths": _paths(n_paths),
                "quality_gate": {
                    "passed": False,
                    "checks": [],
                    "quality_verdict": {
                        "reviewer_reports": [{"lens": "correctness", "findings": findings}],
                    },
                },
            },
        },
    }


def _canonical_sha(paths) -> str:
    canonical = json.dumps(sorted(paths), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setenv("AIWORKHUB_REPO", str(root))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    token = tmp_path / "coordinator.token"
    token.write_text("coord-token\n", encoding="utf-8")
    os.chmod(token, stat.S_IRUSR | stat.S_IWUSR)
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)
    monkeypatch.setattr(
        core,
        "_codex_manager_identity",
        lambda: {"provider": "codex", "session_id": SESSION_ID, "thread_id": SESSION_ID},
    )
    return root


def _insert_review_card(root: Path, card: dict) -> None:
    readiness = task_store.storage_readiness(root)
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks (task_id,runner,topic,mode,status,worker_status,priority,"
            "objective,card_json,created_at,updated_at,claimed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (card["task_id"], card["runner"], card["topic"], "solo", "review", "review",
             "normal", "obj", json.dumps(card), NOW, NOW, card["runner"]),
        )
        conn.commit()
    finally:
        conn.close()


def test_reject_review_receipt_folds_needfix_candidates(repo):
    card = _card()
    _insert_review_card(repo, card)
    result = core.reject_review("T-FOLD", "defects found", to="pending")
    assert result["ok"] is True, result

    draft = result["needfix_candidates"]
    assert _compact(draft) <= LIMIT
    assert draft["ok"] is True
    assert draft["candidate_count"] == 5
    assert draft["scope_files_folded"] is True
    assert {row["source"] for row in draft["candidates"]} == {"reviewer_finding"}

    paths = card["terminal_review"]["evidence"]["changed_paths"]
    for row in draft["candidates"]:
        assert set(row["scope_files"]) == {"count", "sha256", "first_n"}
        assert row["scope_files"]["count"] == 74
        assert row["scope_files"]["sha256"] == _canonical_sha(paths)
        assert row["scope_files"]["first_n"] == sorted(paths)[:8]

    raw = needfix_store.draft_from_review_evidence(card, request_id="R-FOLD")
    assert _compact(raw) > LIMIT
    assert all(len(row["scope_files"]) == 74 for row in raw["candidates"])
    assert raw["candidate_count"] == draft["candidate_count"]
    assert raw["ok"] == draft["ok"]
    assert "scope_files_folded" not in raw


def test_fold_identity_matches_core_evidence_identity():
    paths = _paths()
    draft = needfix_store.draft_from_review_evidence(_card(), request_id="R")
    folded = needfix_store.fold_draft_for_receipt(draft)
    _size, digest = core._evidence_identity(sorted(paths))
    assert folded["candidates"][0]["scope_files"]["sha256"] == digest


def test_fold_synthetic_five_by_seventy_four_fits_the_receipt_limit():
    paths = _paths()
    draft = {
        "ok": True,
        "candidate_count": 5,
        "truncated": False,
        "sources": ["reviewer_finding"],
        "candidates": [
            {"source": "reviewer_finding", "title": f"t{i}", "scope_files": list(paths),
             "evidence": {"finding_id": f"F-{i}"}}
            for i in range(5)
        ],
    }
    assert _compact(draft) > LIMIT
    folded = needfix_store.fold_draft_for_receipt(draft)
    assert _compact(folded) <= LIMIT
    assert folded["ok"] is True
    assert folded["candidate_count"] == 5
    assert folded["sources"] == ["reviewer_finding"]
    assert folded["scope_files_folded"] is True
    assert len(draft["candidates"][0]["scope_files"]) == 74  # input untouched


def _find_assign(node: ast.AST, name: str) -> list[ast.Assign]:
    return [
        stmt for stmt in ast.walk(node)
        if isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == name
    ]


def _dotted(call: ast.AST) -> str:
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
    ):
        return f"{call.func.value.id}.{call.func.attr}"
    return ""


def test_accept_review_folds_the_single_draft_call():
    source = Path(process_launcher_accept_review.__file__).read_text(encoding="utf-8")
    func = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    assigns = _find_assign(func, "surviving_findings")
    assert len(assigns) == 1
    outer = assigns[0].value
    assert _dotted(outer) == "_needfix_store.fold_draft_for_receipt"
    assert len(outer.args) == 1 and not outer.keywords
    assert _dotted(outer.args[0]) == "_needfix_store.draft_from_review_evidence"
    calls = [_dotted(c) for c in ast.walk(func)]
    assert calls.count("_needfix_store.fold_draft_for_receipt") == 1
    assert calls.count("_needfix_store.draft_from_review_evidence") == 1
    reply = next(
        a for a in _find_assign(func, "accepted_reply") if isinstance(a.value, ast.Dict)
    )
    mapping = {
        k.value: v.id
        for k, v in zip(reply.value.keys, reply.value.values)
        if isinstance(k, ast.Constant) and isinstance(v, ast.Name)
    }
    assert mapping["needfix_candidates"] == "surviving_findings"


@pytest.mark.parametrize("value", [[], None, "draft", 7, (), {}])
def test_fold_passes_non_drafts_through_unchanged(value):
    original = copy.deepcopy(value)
    assert needfix_store.fold_draft_for_receipt(value) == original


@pytest.mark.parametrize("candidates", [None, "x", {"a": 1}, 3])
def test_fold_leaves_drafts_with_non_list_candidates_unchanged(candidates):
    draft = {"ok": True, "candidates": candidates}
    before = copy.deepcopy(draft)
    out = needfix_store.fold_draft_for_receipt(draft)
    assert out == before
    assert "scope_files_folded" not in out
    assert draft == before


def test_fold_is_total_and_pure_on_malformed_candidates():
    draft = {
        "ok": True,
        "candidates": [
            "not-a-mapping",
            None,
            {"scope_files": None},
            {"scope_files": "src/a.py"},
            {"scope_files": ["b.py", "a.py"]},
            {"scope_files": ["b.py", 3, None]},
            {"scope_files": []},
        ],
    }
    before = copy.deepcopy(draft)
    out = needfix_store.fold_draft_for_receipt(draft)
    assert draft == before
    assert out is not draft
    assert out["scope_files_folded"] is True
    rows = out["candidates"]
    assert rows[0] == "not-a-mapping" and rows[1] is None
    assert rows[2] == {"scope_files": None}
    assert rows[3] == {"scope_files": "src/a.py"}
    assert rows[4]["scope_files"] == {
        "count": 2, "sha256": _canonical_sha(["a.py", "b.py"]), "first_n": ["a.py", "b.py"],
    }
    assert rows[5]["scope_files"]["count"] == 3
    assert rows[6]["scope_files"]["count"] == 0
    assert rows[6]["scope_files"]["first_n"] == []


def test_manager_needfix_draft_still_returns_full_lists():
    raw = needfix_store.draft_from_review_evidence(_card(), request_id="R-FOLD")
    for row in raw["candidates"]:
        assert isinstance(row["scope_files"], list)
        assert len(row["scope_files"]) == 74
