"""NF-2026-02572: manager_correction accepts a uniform-CRLF target.

The hunks are written with LF. A target whose every ``\\n`` is preceded by
``\\r`` is matched LF-normalized and re-encoded CRLF, so the corrected bytes,
the corrected digest and the returned texts are what the file really holds. A
target mixing endings still refuses, by name; created files are unaffected.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_accept_review as par,
)

TARGET = "src/pkg/mod.py"
NEW_TARGET = "src/pkg/new.py"
FINDING = "reviewer:correctness:F1"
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
PATCH = (
    f"--- a/{TARGET}\n+++ b/{TARGET}\n@@ -1,3 +1,3 @@\n alpha\n-beta\n+BETA\n gamma\n"
)
CREATE_PATCH = f"--- /dev/null\n+++ b/{NEW_TARGET}\n@@ -0,0 +1,2 @@\n+one\n+two\n"


class _Manager:
    def __init__(self, repo: Path) -> None:
        self.repo = repo


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    original: bytes,
    patch: str,
    *,
    allowed: list[str] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, str], str, Path]:
    repo = (tmp_path / "repo").resolve()
    repo.mkdir()
    worktree = (tmp_path / "worktree").resolve()
    (worktree / "src" / "pkg").mkdir(parents=True)
    candidate = worktree / TARGET
    candidate.write_bytes(original)
    monkeypatch.setattr(
        process_launcher.core,
        "manager_bootstrap",
        lambda: {
            "role": "manager",
            "repo": str(repo),
            "manager_route": {"provider": "claude", "session_id": "s-1"},
        },
    )
    writes = allowed if allowed is not None else [TARGET]
    card = {
        "task_id": "T-1",
        "risk_tier": "low",
        "allowed_writes": writes,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"changed_paths": [TARGET]},
        },
    }
    workspace = process_launcher.WorkerWorkspace.from_metadata(
        {
            "request_id": "R-1",
            "repo": str(repo),
            "path": str(worktree),
            "home": str(tmp_path / "home"),
            "allowed_writes": writes,
            "parent_baseline": {},
        }
    )
    record, texts, reason = par.validate_manager_correction(
        _Manager(repo),
        {"patch": patch, "finding_ids": [FINDING], "reason": "fix"},
        card=card,
        workspace=workspace,
        changed=[TARGET],
        reviewers=REVIEWERS,
        reviewer_request_ids=None,
        finding_dispositions=CONFIRMED,
        core=process_launcher.core,
        path_cls=Path,
    )
    return record, texts, reason, candidate


def test_uniform_crlf_target_accepts_lf_hunk_and_stays_crlf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original = b"alpha\r\nbeta\r\ngamma\r\n"
    expected = b"alpha\r\nBETA\r\ngamma\r\n"

    record, texts, reason, candidate = _validate(monkeypatch, tmp_path, original, PATCH)

    assert reason == ""
    assert record is not None
    corrected = texts[TARGET].encode("utf-8")
    assert corrected == expected
    assert corrected.count(b"\r\n") == corrected.count(b"\n") == 3
    assert record["corrected_path_hashes"] == {TARGET: _sha(expected)}
    # candidate_bytes keeps the raw CRLF preimage; the file itself is untouched.
    assert record["candidate_path_hashes"] == {TARGET: _sha(original)}
    assert candidate.read_bytes() == original
    json.dumps(record)


def test_mixed_endings_target_refuses_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original = b"alpha\r\nbeta\ngamma\r\n"

    record, texts, reason, candidate = _validate(monkeypatch, tmp_path, original, PATCH)

    assert record is None and texts == {}
    assert reason == f"patch_target_line_endings_mixed:{TARGET}"
    assert "unsupported" not in reason
    assert candidate.read_bytes() == original


def test_lf_target_is_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    original = b"alpha\nbeta\ngamma\n"

    record, texts, reason, _candidate = _validate(monkeypatch, tmp_path, original, PATCH)

    assert reason == "" and record is not None
    assert texts[TARGET].encode("utf-8") == b"alpha\nBETA\ngamma\n"
    assert record["corrected_path_hashes"] == {TARGET: _sha(b"alpha\nBETA\ngamma\n")}


def test_created_file_stays_lf_beside_a_crlf_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    original = b"alpha\r\nbeta\r\ngamma\r\n"

    record, texts, reason, _candidate = _validate(
        monkeypatch,
        tmp_path,
        original,
        PATCH + CREATE_PATCH,
        allowed=[TARGET, NEW_TARGET],
    )

    assert reason == "" and record is not None
    assert texts[TARGET].encode("utf-8") == b"alpha\r\nBETA\r\ngamma\r\n"
    assert texts[NEW_TARGET] == "one\ntwo\n"
    assert record["corrected_path_hashes"][NEW_TARGET] == _sha(b"one\ntwo\n")
