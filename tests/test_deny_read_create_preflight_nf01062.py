"""NF-2026-01062: task_create refuses a deny_read glob the launch would refuse.

The create path runs the launch's own bounded deny_read scan read-only over
the canonical working tree, so a glob that could match beneath a directory
link resolving outside it is refused at create with the launch's code
``deny_read_unenforceable_link:<rel>`` plus a hint naming the link.  On
Windows the link is a junction (``_winapi.CreateJunction``, no privilege
needed), elsewhere a directory symlink; no case is skipped.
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
_PASSED = "nf01062_read_surface_accepted"


def _dir_link(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.csv").write_text("s\n", encoding="utf-8")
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
    return root, outside


def _create(deny_read: list[str]) -> dict:
    return core.create_task(
        task_id="nf01062-probe",
        title="probe",
        runner=core.CODEX_RUNNER,
        topic="aiworkhub",
        objective="probe deny_read create preflight",
        acceptance=["probe"],
        allowed_writes=["src/app.py"],
        deny_read=deny_read,
    )


def test_glob_beneath_outside_link_is_refused_at_create(repo):
    root, outside = repo
    _dir_link(outside, root / "data" / "dictionary")
    result = _create(["data/dictionary/*.csv"])
    assert result["ok"] is False and result["returncode"] == 2
    assert result["stderr"] == "deny_read_unenforceable_link:data/dictionary"
    assert "'data/dictionary'" in result["deny_read_hint"]
    # A basename glob (matches at any depth) is refused the same way.
    result = _create(["*.csv"])
    assert result["stderr"] == "deny_read_unenforceable_link:data/dictionary"
    # The launch-time scan over the same tree gives the identical code.
    with pytest.raises(lrr.SandboxVisibilityError) as info:
        lrr.scan_deny_read([root], ["data/dictionary/*.csv"])
    assert str(info.value) == result["stderr"]


def test_same_glob_without_the_link_is_accepted(repo):
    root, _outside = repo
    (root / "data" / "dictionary").mkdir()
    (root / "data" / "dictionary" / "terms.csv").write_text("t\n", encoding="utf-8")
    result = _create(["data/dictionary/*.csv"])
    assert result["stderr"] == _PASSED
    assert "deny_read_hint" not in result


def test_glob_that_cannot_match_beneath_the_link_is_accepted(repo):
    root, outside = repo
    _dir_link(outside, root / "data" / "dictionary")
    result = _create(["src/*.pem", "data/[!d]*/x.csv"])
    assert result["stderr"] == _PASSED


def test_other_scan_failures_surface_at_create_with_their_code(repo, monkeypatch):
    root, _outside = repo
    for name in ("a.env", "b.env"):
        (root / "src" / name).write_text("E\n", encoding="utf-8")
    scan = lrr.scan_deny_read

    def capped(roots, globs, **kwargs):
        return scan(roots, globs, **{**kwargs, "max_files": 1})

    monkeypatch.setattr(lrr, "scan_deny_read", capped)
    result = _create(["*.env"])
    assert result["stderr"] == "deny_read_refused:too_many_denied_files:>1"
    # NF-2026-03388: the refusal now names the pattern and the way out.
    assert "'*.env'" in result["deny_read_hint"] and "dir/**" in result["deny_read_hint"]


def test_empty_deny_read_runs_no_scan(repo, monkeypatch):
    monkeypatch.setattr(
        lrr, "scan_deny_read", lambda *_a, **_k: pytest.fail("no deny_read, no scan")
    )
    assert _create([])["stderr"] == _PASSED