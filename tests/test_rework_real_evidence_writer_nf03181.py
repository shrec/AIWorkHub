"""NF-2026-03181: rework recovery accepts what the REAL evidence writer records.

The candidate identity is produced by ``retained_candidate_identity_evidence``
(never hand-built), recorded by ``mark_terminal_failure`` and replayed by
``recover_blocked_rework``.  The writer lists every changed path, labels a
deleted path ``deleted`` and keeps refusing malformed or contradicting rows.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

from aiworkhub import process_launcher_evidence as ple
from aiworkhub import task_store


def _load(name: str, filename: str) -> Any:
    path = Path(__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rework = _load("_rework_nf03181_helpers", "test_blocked_rework_recovery.py")

TASK_ID = "BLOCKED_REAL_WRITER_NF03181"
REQUEST_ID = "e" * 32
RUNNER = "codex_worker_test"
TOPIC = "aiworkhub_blocked_rework_recovery"
FEEDBACK = "NeedFix: replay the candidate the real writer recorded"
REFUSED = "retained_terminal_candidate_identity_invalid:authority_hashes"

PY = "src/aiworkhub/task_store.py"
PY_GONE = "src/aiworkhub/retired_module.py"
MD = "docs/retained_note.md"
SH_OLD = "scripts/old_tool.sh"
SH_NEW = "scripts/new_tool.sh"
BASE = b"baseline\n"
CAND = b"retained candidate\n"

# path -> (baseline bytes or None for an added path, candidate bytes or None for a deleted path)
Files = dict[str, tuple[bytes | None, bytes | None]]
CASES: dict[str, Files] = {
    "py_only": {PY: (BASE, CAND)},
    "py_and_md": {PY: (BASE, CAND), MD: (BASE, CAND)},
    "md_only": {MD: (BASE, CAND)},
    "py_modified_and_py_deleted": {PY: (BASE, CAND), PY_GONE: (b"retired\n", None)},
    "sh_moved": {SH_OLD: (b"#!/bin/sh\n", None), SH_NEW: (None, b"#!/bin/sh\n")},
}


def _write(root: Path, path: str, data: bytes) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def _real_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: Files
) -> tuple[Path, dict[str, Any]]:
    repo = rework._setup_repo(tmp_path)
    candidate_root = repo / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID / "worktree"
    parent_baseline: dict[str, str | None] = {}
    for path, (base, cand) in files.items():
        # An added path is recorded as absent (None) in the parent baseline.
        parent_baseline[path] = None
        if base is not None:
            _write(repo, path, base)
            parent_baseline[path] = "file:664:" + hashlib.sha256(base).hexdigest()
        if cand is not None:
            _write(candidate_root, path, cand)
    allowed = list(files)
    workspace = SimpleNamespace(
        path=candidate_root,
        parent_baseline=parent_baseline,
        repo=repo,
        allowed_writes=allowed,
        base_oid="b" * 40,
    )
    monkeypatch.setattr(
        ple,
        "card_workspace_metadata",
        lambda ws: {
            "request_id": REQUEST_ID,
            "repo": str(ws.repo),
            "path": str(ws.path),
            "allowed_writes": list(ws.allowed_writes),
            "parent_baseline": dict(ws.parent_baseline),
            "base_oid": ws.base_oid,
        },
    )
    metadata = {"task_id": TASK_ID, "runner": RUNNER, "topic": TOPIC, "claim_epoch": 1}
    evidence = ple.retained_candidate_identity_evidence(
        workspace, metadata, REQUEST_ID, allowed, "processing"
    )
    assert evidence, "the real writer produced no identity"
    evidence["required_outputs"] = []
    evidence["changed_paths"] = list(allowed)
    return repo, evidence


def _set_rows(evidence: dict[str, Any], rows: Any) -> None:
    """Replace the authority rows in both places the checker compares."""
    authority = copy.deepcopy(evidence["python_candidate_authority"])
    authority["sources"] = rows
    evidence["python_candidate_authority"] = authority
    evidence["workspace"]["python_candidate_authority"] = copy.deepcopy(authority)


def _rows(evidence: dict[str, Any]) -> list[dict[str, Any]]:
    return copy.deepcopy(evidence["python_candidate_authority"]["sources"])


def _block(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Files,
    edit: Callable[[dict[str, Any]], None] | None = None,
) -> Path:
    repo, evidence = _real_evidence(tmp_path, monkeypatch, files)
    if edit is not None:
        edit(evidence)
    rework._insert_processing_task(
        repo, TASK_ID, request_id=REQUEST_ID, allowed_writes=list(files)
    )
    assert task_store.mark_terminal_failure(
        repo, TASK_ID, runner=RUNNER, substatus="finalize_failed",
        evidence=evidence, request_id=REQUEST_ID, claim_epoch=1,
    ) == (True, "blocked")
    return repo


def _recover(repo: Path) -> tuple[bool, str]:
    return task_store.recover_blocked_rework(
        repo, TASK_ID, actor="coordinator", feedback_reason=FEEDBACK
    )


@pytest.mark.parametrize("case", list(CASES))
def test_real_writer_candidate_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo = _block(tmp_path, monkeypatch, CASES[case])
    assert _recover(repo) == (True, "recovered")
    card = rework._get_card(repo, TASK_ID)
    assert card["status"] == "pending"
    assert set(card["rework_predecessor"]["changed_path_hashes"]) == set(CASES[case])


def test_writer_labels_a_deleted_path_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, evidence = _real_evidence(tmp_path, monkeypatch, CASES["sh_moved"])
    rows = {row["path"]: row for row in _rows(evidence)}
    assert rows[SH_OLD]["state"] == "deleted"
    assert rows[SH_OLD]["bytes_sha256"] is None
    assert rows[SH_NEW]["state"] == "added"
    assert isinstance(rows[SH_NEW]["bytes_sha256"], str)


def test_old_label_deleted_row_still_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def old_label(evidence: dict[str, Any]) -> None:
        rows = _rows(evidence)
        for row in rows:
            if row["bytes_sha256"] is None:
                row["state"] = "modified"
        _set_rows(evidence, rows)

    repo = _block(tmp_path, monkeypatch, CASES["py_modified_and_py_deleted"], old_label)
    assert _recover(repo) == (True, "recovered")


def _refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files: Files,
    edit: Callable[[dict[str, Any]], None],
) -> None:
    repo = _block(tmp_path, monkeypatch, files, edit)
    assert _recover(repo) == (False, REFUSED)
    assert rework._get_card(repo, TASK_ID)["status"] == "blocked"


def test_non_python_row_with_a_different_hash_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def tamper(evidence: dict[str, Any]) -> None:
        rows = _rows(evidence)
        for row in rows:
            if row["path"] == MD:
                row["bytes_sha256"] = "d" * 64
        _set_rows(evidence, rows)

    _refused(tmp_path, monkeypatch, CASES["py_and_md"], tamper)


def test_missing_python_row_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def drop_py(evidence: dict[str, Any]) -> None:
        _set_rows(evidence, [row for row in _rows(evidence) if row["path"] != PY])

    _refused(tmp_path, monkeypatch, CASES["py_and_md"], drop_py)


def test_row_for_an_unchanged_path_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add_unchanged(evidence: dict[str, Any]) -> None:
        extra = {"path": "docs/not_changed.md", "state": "deleted", "bytes_sha256": None}
        _set_rows(evidence, [*_rows(evidence), extra])

    _refused(tmp_path, monkeypatch, CASES["md_only"], add_unchanged)


def test_malformed_row_in_a_markdown_only_candidate_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def malform(evidence: dict[str, Any]) -> None:
        _set_rows(evidence, ["not a row"])

    _refused(tmp_path, monkeypatch, CASES["md_only"], malform)


def test_deleted_row_that_carries_a_digest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def digest_on_deleted(evidence: dict[str, Any]) -> None:
        rows = _rows(evidence)
        for row in rows:
            if row["path"] == SH_OLD:
                row["bytes_sha256"] = "d" * 64
        _set_rows(evidence, rows)

    _refused(tmp_path, monkeypatch, CASES["sh_moved"], digest_on_deleted)
