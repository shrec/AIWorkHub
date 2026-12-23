"""NF-2026-01072: create-time deny_read validation refuses what launch refuses.

An ABSOLUTE in-repo directory link (symlink, or a junction on Windows) resolves
inside the canonical repo, so the create-time scan used to follow it.  The
launch scans a fresh worktree where the same stored target names the canonical
repo, i.e. a path outside the worktree, and refused with
``deny_read_unenforceable_link`` after the card was claimed.  Create now refuses
it with the same code and hint; a relative in-repo link keeps passing.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from aiworkhub import core
from aiworkhub import linux_read_roots as lrr
from aiworkhub import worker_materialize

# Raised by the create step right after the read-surface validation, so a
# create that reaches it proves deny_read was accepted, without a state DB.
_PASSED = "nf01072_read_surface_accepted"


def _absolute_dir_link(target: Path, link: Path) -> None:
    """Junction on Windows (no privilege needed), absolute symlink elsewhere."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def _relative_dir_link(target: Path, link: Path) -> None:
    stored = os.path.relpath(target, link.parent)
    try:
        os.symlink(stored, link, target_is_directory=True)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"relative directory symlink unavailable: {exc}")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "data" / "real").mkdir(parents=True)
    (root / "data" / "real" / "terms.csv").write_text("t\n", encoding="utf-8")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "_live_manager_identity", lambda: {"manager": "test"})
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *_a, **_k: None)
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda *_a, **_k: (True, "")
    )
    monkeypatch.setattr(core, "resolve_create_time_runner", lambda runner: (runner, None))

    def accepted(*_a, **_k):
        raise ValueError(_PASSED)

    monkeypatch.setattr(worker_materialize, "validate_card_checkout", accepted)
    return root


def _create(deny_read: list[str]) -> dict:
    return core.create_task(
        task_id="nf01072-probe",
        title="probe",
        runner=core.CODEX_RUNNER,
        topic="aiworkhub",
        objective="probe deny_read create parity",
        acceptance=["probe"],
        allowed_writes=["src/app.py"],
        deny_read=deny_read,
    )


def test_absolute_in_repo_link_is_refused_at_create_like_launch(repo, tmp_path):
    _absolute_dir_link(repo / "data" / "real", repo / "data" / "dictionary")
    result = _create(["data/dictionary/*.csv"])
    assert result["ok"] is False and result["returncode"] == 2
    assert result["stderr"] == "deny_read_unenforceable_link:data/dictionary"
    assert "'data/dictionary'" in result["deny_read_hint"]
    # A basename glob (matches at any depth) is refused the same way.
    assert _create(["*.csv"])["stderr"] == result["stderr"]
    # Launch: a fresh worktree keeps the stored absolute target (the canonical
    # repo), which is outside that worktree.
    worktree = tmp_path / "worktree"
    (worktree / "data" / "real").mkdir(parents=True)
    (worktree / "data" / "real" / "terms.csv").write_text("t\n", encoding="utf-8")
    _absolute_dir_link(repo / "data" / "real", worktree / "data" / "dictionary")
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([worktree], ["data/dictionary/*.csv"], link_roots=[worktree])
    assert str(info.value) == result["stderr"]


def test_relative_in_repo_link_keeps_passing(repo, tmp_path):
    _relative_dir_link(repo / "data" / "real", repo / "data" / "dictionary")
    assert _create(["data/dictionary/*.csv"])["stderr"] == _PASSED
    # Launch: the checkout re-creates the relative link inside the worktree.
    worktree = tmp_path / "worktree"
    (worktree / "data" / "real").mkdir(parents=True)
    (worktree / "data" / "real" / "terms.csv").write_text("t\n", encoding="utf-8")
    _relative_dir_link(worktree / "data" / "real", worktree / "data" / "dictionary")
    denied, _ = lrr.scan_deny_read(
        [worktree], ["data/dictionary/*.csv"], link_roots=[worktree]
    )
    assert denied and all(path.endswith("terms.csv") for path in denied)


def test_glob_that_cannot_match_beneath_absolute_link_is_accepted(repo):
    _absolute_dir_link(repo / "data" / "real", repo / "data" / "dictionary")
    assert _create(["src/*.pem", "data/[!d]*/x.csv"])["stderr"] == _PASSED


def test_scan_follows_absolute_link_unless_fresh_worktree(repo):
    _absolute_dir_link(repo / "data" / "real", repo / "data" / "dictionary")
    globs = ["data/dictionary/*.csv"]
    denied, _ = lrr.scan_deny_read([repo], globs)
    assert denied and all(path.endswith("terms.csv") for path in denied)
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([repo], globs, fresh_worktree=True)
    assert str(info.value) == "deny_read_unenforceable_link:data/dictionary"


def test_relative_link_to_an_absolute_link_is_refused(repo):
    _absolute_dir_link(repo / "data" / "real", repo / "data" / "dictionary")
    _relative_dir_link(repo / "data" / "dictionary", repo / "data" / "alias")
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([repo], ["data/alias/*.csv"], fresh_worktree=True)
    assert str(info.value).startswith("deny_read_unenforceable_link:data/")
