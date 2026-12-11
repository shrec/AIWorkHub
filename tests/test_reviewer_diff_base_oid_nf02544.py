"""NF-2026-02544: reviewer source_evidence diffs against the recorded base_oid.

A candidate launched at commit B must be diffed against B, not against the
canonical working tree: canonical commits that landed after B are not the
candidate's deletions.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher, source_graph_diff
from aiworkhub.worker_workspace import WorkspaceError

ProcessManager = process_launcher.ProcessManager

BASE_F = b"def base_one():\n    return 1\n\n\ndef base_two():\n    return 2\n"
CANDIDATE_F = b"def base_one():\n    return 1\n\n\ndef base_two():\n    return 22\n"
CANONICAL_F = b"def added_later():\n    return 0\n\n\n" + BASE_F
BASE_K = b"def keep():\n    return 'k'\n"
CANDIDATE_K = b"def keep():\n    return 'kk'\n"
CANDIDATE_G = b"def new_in_candidate():\n    return 3\n"
CANONICAL_G = b"def canonical_g():\n    return 4\n"
CANDIDATE_H = b"def brand_new():\n    return 5\n"


def _git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "-c", "core.autocrlf=false",
            "-c", "user.name=nf02544",
            "-c", "user.email=nf02544@example.invalid",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, (args, completed.stderr.decode("utf-8", "replace"))
    return completed.stdout.decode("utf-8").strip()


def _write(root: Path, relative: str, data: bytes) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


@pytest.fixture()
def drifted(tmp_path: Path) -> SimpleNamespace:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, "f.py", BASE_F)
    _write(repo, "k.py", BASE_K)
    _git(repo, "add", "f.py", "k.py")
    _git(repo, "commit", "-q", "-m", "base")
    base_oid = _git(repo, "rev-parse", "HEAD")
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "--detach", str(worktree), base_oid)
    # The candidate's own work, done at B.
    _write(worktree, "f.py", CANDIDATE_F)
    _write(worktree, "k.py", CANDIDATE_K)
    _write(worktree, "g.py", CANDIDATE_G)
    _write(worktree, "h.py", CANDIDATE_H)
    # Canonical HEAD advances after the candidate was launched.
    _write(repo, "f.py", CANONICAL_F)
    _write(repo, "g.py", CANONICAL_G)
    _git(repo, "add", "f.py", "g.py")
    _git(repo, "commit", "-q", "-m", "canonical moved")
    manager = SimpleNamespace(
        repo=str(repo),
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=ProcessManager._QUALITY_REVIEW_SOURCE_CONTEXT_LINES,
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_MAX_BYTES,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES,
    )
    changed = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in (
            ("f.py", CANDIDATE_F),
            ("g.py", CANDIDATE_G),
            ("h.py", CANDIDATE_H),
            ("k.py", CANDIDATE_K),
        )
    }
    return SimpleNamespace(
        repo=repo, worktree=worktree, base_oid=base_oid, manager=manager, changed=changed
    )


def _evidence(drifted: SimpleNamespace, workspace: Any) -> dict[str, dict[str, Any]]:
    return ProcessManager._quality_review_source_evidence(
        drifted.manager, workspace, drifted.changed
    )


def _body(row: dict[str, Any]) -> list[str]:
    return [line for line in row["excerpt"].splitlines() if not line.startswith("@@")]


def test_canonical_commit_after_base_is_not_a_candidate_deletion(
    drifted: SimpleNamespace,
) -> None:
    workspace = SimpleNamespace(path=str(drifted.worktree), base_oid=drifted.base_oid)
    row = _evidence(drifted, workspace)["f.py"]

    removed = [line for line in _body(row) if line.startswith("-")]
    assert not [line for line in removed if "added_later" in line]
    assert removed == ["-    return 2"]
    assert "+    return 22" in _body(row)
    # Baseline line numbers refer to f.py at B (line 6), not canonical (line 10).
    assert len(row["segments"]) == 1
    segment = row["segments"][0]
    assert segment["kind"] == "replace"
    assert (segment["baseline_start_line"], segment["baseline_end_line"]) == (6, 6)
    assert (segment["changed_start_line"], segment["changed_end_line"]) == (6, 6)
    assert row["diff_complete"] is True
    assert row.get("base_drift") is True


def test_path_absent_at_base_diffs_against_empty_baseline(
    drifted: SimpleNamespace,
) -> None:
    with_base = _evidence(
        drifted, SimpleNamespace(path=str(drifted.worktree), base_oid=drifted.base_oid)
    )
    without_base = _evidence(drifted, SimpleNamespace(path=str(drifted.worktree)))

    # g.py exists in canonical but not at B: the whole candidate file is '+'.
    g_row = with_base["g.py"]
    assert _body(g_row) and all(line.startswith("+") for line in _body(g_row))
    assert [segment["kind"] for segment in g_row["segments"]] == ["insert"]
    assert g_row.get("base_drift") is True
    # h.py is new everywhere: identical to today's new-file evidence.
    assert with_base["h.py"] == without_base["h.py"]
    assert all(line.startswith("+") for line in _body(with_base["h.py"]))


def test_undrifted_path_with_base_oid_is_byte_identical(
    drifted: SimpleNamespace,
) -> None:
    with_base = _evidence(
        drifted, SimpleNamespace(path=str(drifted.worktree), base_oid=drifted.base_oid)
    )
    without_base = _evidence(drifted, SimpleNamespace(path=str(drifted.worktree)))
    assert with_base["k.py"] == without_base["k.py"]
    assert "base_drift" not in with_base["k.py"]


def test_workspace_without_base_oid_keeps_canonical_baseline(
    drifted: SimpleNamespace,
) -> None:
    row = _evidence(drifted, SimpleNamespace(path=str(drifted.worktree)))["f.py"]
    # Legacy behaviour, unchanged: the canonical working tree is the baseline.
    assert "-def added_later():" in _body(row)
    assert "base_drift" not in row


def test_unreadable_base_fails_closed(drifted: SimpleNamespace) -> None:
    workspace = SimpleNamespace(path=str(drifted.worktree), base_oid="0" * 40)
    with pytest.raises(WorkspaceError, match=r"^quality_review_base_unreadable:"):
        _evidence(drifted, workspace)


def test_recorded_parent_baseline_outranks_base_oid(drifted: SimpleNamespace) -> None:
    # Every changed path has an accept-merge ancestor recorded, so the
    # (unreadable) base_oid is never consulted and no git is started.
    workspace = SimpleNamespace(
        path=str(drifted.worktree),
        base_oid="0" * 40,
        parent_baseline={name: None for name in drifted.changed},
    )
    evidence = _evidence(drifted, workspace)
    assert all(line.startswith("+") for line in _body(evidence["f.py"]))


# Git-free twins of the tests above.  They run the same builder seam inside
# the validation lane, where the NF-2026-01044 probe skips every native-git
# fixture: ``source_graph_diff._base_blobs`` -- the one batched read of every
# baseline at ``base_oid`` -- is replaced by an in-memory map, and the
# candidate worktree and canonical tree are plain directories (no git).

FAKE_BASE_OID = "b" * 40
# {path: blob at base_oid}; None means the path is absent at the base.
FAKE_BASE_BLOBS: dict[str, bytes | None] = {
    "f.py": BASE_F,
    "g.py": None,
    "h.py": None,
    "k.py": BASE_K,
}


@pytest.fixture()
def fake_drifted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    repo = tmp_path / "canonical"
    worktree = tmp_path / "wt"
    # Canonical working tree after HEAD moved past the base.
    _write(repo, "f.py", CANONICAL_F)
    _write(repo, "g.py", CANONICAL_G)
    _write(repo, "k.py", BASE_K)
    # The candidate's own work, done at the base.
    _write(worktree, "f.py", CANDIDATE_F)
    _write(worktree, "g.py", CANDIDATE_G)
    _write(worktree, "h.py", CANDIDATE_H)
    _write(worktree, "k.py", CANDIDATE_K)
    calls: list[tuple[Path, str, list[str]]] = []
    state = SimpleNamespace(unreadable=False)

    def fake_base_blobs(
        worktree_arg: Path, base_oid: str, relatives: Any
    ) -> dict[str, bytes | None]:
        calls.append((Path(worktree_arg), base_oid, list(relatives)))
        if state.unreadable:
            raise source_graph_diff.SourceGraphDiffError("git_cat_file_failed")
        return {relative: FAKE_BASE_BLOBS[relative] for relative in relatives}

    monkeypatch.setattr(source_graph_diff, "_base_blobs", fake_base_blobs)
    manager = SimpleNamespace(
        repo=str(repo),
        _QUALITY_REVIEW_SOURCE_CONTEXT_LINES=ProcessManager._QUALITY_REVIEW_SOURCE_CONTEXT_LINES,
        _QUALITY_REVIEW_SOURCE_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_MAX_BYTES,
        _QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES=ProcessManager._QUALITY_REVIEW_SOURCE_TOTAL_MAX_BYTES,
    )
    changed = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in (
            ("f.py", CANDIDATE_F),
            ("g.py", CANDIDATE_G),
            ("h.py", CANDIDATE_H),
            ("k.py", CANDIDATE_K),
        )
    }
    return SimpleNamespace(
        repo=repo,
        worktree=worktree,
        base_oid=FAKE_BASE_OID,
        manager=manager,
        changed=changed,
        calls=calls,
        state=state,
    )


def _fake_workspace(fake: SimpleNamespace, **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(path=str(fake.worktree), base_oid=fake.base_oid, **extra)


def test_git_free_canonical_commit_after_base_is_not_a_candidate_deletion(
    fake_drifted: SimpleNamespace,
) -> None:
    row = _evidence(fake_drifted, _fake_workspace(fake_drifted))["f.py"]

    removed = [line for line in _body(row) if line.startswith("-")]
    assert not [line for line in removed if "added_later" in line]
    assert removed == ["-    return 2"]
    assert "+    return 22" in _body(row)
    # Baseline line numbers refer to f.py at the base (line 6), not canonical (10).
    assert len(row["segments"]) == 1
    segment = row["segments"][0]
    assert segment["kind"] == "replace"
    assert (segment["baseline_start_line"], segment["baseline_end_line"]) == (6, 6)
    assert (segment["changed_start_line"], segment["changed_end_line"]) == (6, 6)
    assert row["diff_complete"] is True
    assert row.get("base_drift") is True
    # One batched read of every changed path at base_oid, from the worktree.
    assert fake_drifted.calls == [
        (fake_drifted.worktree, FAKE_BASE_OID, ["f.py", "g.py", "h.py", "k.py"])
    ]


def test_git_free_path_absent_at_base_diffs_against_empty_baseline(
    fake_drifted: SimpleNamespace,
) -> None:
    with_base = _evidence(fake_drifted, _fake_workspace(fake_drifted))
    without_base = _evidence(fake_drifted, SimpleNamespace(path=str(fake_drifted.worktree)))

    # g.py exists in canonical but not at the base: the whole candidate file is '+'.
    g_row = with_base["g.py"]
    assert _body(g_row) and all(line.startswith("+") for line in _body(g_row))
    assert [segment["kind"] for segment in g_row["segments"]] == ["insert"]
    assert g_row.get("base_drift") is True
    # h.py is new everywhere: identical to today's new-file evidence.
    assert with_base["h.py"] == without_base["h.py"]
    assert all(line.startswith("+") for line in _body(with_base["h.py"]))


def test_git_free_undrifted_path_with_base_oid_is_byte_identical(
    fake_drifted: SimpleNamespace,
) -> None:
    with_base = _evidence(fake_drifted, _fake_workspace(fake_drifted))
    without_base = _evidence(fake_drifted, SimpleNamespace(path=str(fake_drifted.worktree)))
    assert with_base["k.py"] == without_base["k.py"]
    assert "base_drift" not in with_base["k.py"]


def test_git_free_workspace_without_base_oid_keeps_canonical_baseline(
    fake_drifted: SimpleNamespace,
) -> None:
    row = _evidence(fake_drifted, SimpleNamespace(path=str(fake_drifted.worktree)))["f.py"]
    # Legacy behaviour, unchanged: the canonical working tree is the baseline.
    assert "-def added_later():" in _body(row)
    assert "base_drift" not in row
    # No base_oid: the base read is never attempted.
    assert fake_drifted.calls == []


def test_git_free_unreadable_base_fails_closed(fake_drifted: SimpleNamespace) -> None:
    fake_drifted.state.unreadable = True
    with pytest.raises(WorkspaceError, match=r"^quality_review_base_unreadable:"):
        _evidence(fake_drifted, _fake_workspace(fake_drifted))
    assert len(fake_drifted.calls) == 1


def test_git_free_recorded_parent_baseline_outranks_base_oid(
    fake_drifted: SimpleNamespace,
) -> None:
    # Every changed path has an accept-merge ancestor recorded, so the base
    # read is never consulted even though it would fail.
    fake_drifted.state.unreadable = True
    workspace = _fake_workspace(
        fake_drifted, parent_baseline={name: None for name in fake_drifted.changed}
    )
    evidence = _evidence(fake_drifted, workspace)
    assert all(line.startswith("+") for line in _body(evidence["f.py"]))
    assert fake_drifted.calls == []
