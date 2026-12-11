"""NF-2026-02543: a correction's amended outside path never outlives a refused accept.

Measured 2026-12-07 (request 470d2161): a manager correction with an
``allowed_writes_amendment`` named a path outside the sealed candidate. After a
non-promoting accept the retained worktree kept that path with the CORRECTED
bytes; every retry with the byte-identical patch then refused
``manager_correction_invalid:patch_context_mismatch`` while ``accept_preview``
said ok, because accept decided "in candidate" from LIVE git scope (which the
leftover bytes widened) and read the preimage from the worktree.

These tests drive the real ``accept_review`` through the NF-2026-01436 fixture
with a LIVE scope stub (a worktree path whose bytes differ from canonical is
reported changed, as ``enforce_scope`` does), and pin:

* every non-promoting exit after seeding/writing -- here an exception after the
  corrected bytes landed, and a quality-gate refusal -- leaves the amended path
  at its canonical bytes, or absent when seeding created it;
* a worktree ALREADY holding the corrected bytes (the incident state) validates
  from the sealed set and restores to canonical, so the identical patch accepts
  on retry and preview and accept agree.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _entry in (str(_SRC), str(_TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import test_accept_with_manager_correction_nf01436 as nf01436  # noqa: E402

from aiworkhub import core, process_launcher, process_launcher_acceptance  # noqa: E402
from aiworkhub import process_launcher_accept_review as par  # noqa: E402

NEIGHBOUR = "tests/amended_nf02543/test_neighbour.py"
OLD = b"assert old\n"
NEW = b"assert new\n"
FORCED = "forced_non_promoting_exit_nf02543"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _correction() -> dict[str, Any]:
    return {
        "patch": nf01436._patch()
        + f"--- a/{NEIGHBOUR}\n+++ b/{NEIGHBOUR}\n@@ -1 +1 @@\n-assert old\n+assert new\n",
        "finding_ids": [nf01436.FINDING_ID],
        "reason": "the accept revalidation showed the neighbour test red",
        "allowed_writes_amendment": [NEIGHBOUR],
    }


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env: Any) -> Any:
    manager = nf01436._accept_env(tmp_path, monkeypatch, **env)
    (manager.repo / NEIGHBOUR).parent.mkdir(parents=True, exist_ok=True)
    (manager.repo / NEIGHBOUR).write_bytes(OLD)
    monkeypatch.setattr(core, "repo_root", lambda: manager.repo)
    workspace = tmp_path / "workspace"

    def _live_scope(*_args: Any, **_kwargs: Any) -> list[str]:
        # What git reports: the candidate, plus the amended path whenever the
        # retained worktree holds bytes that differ from canonical.
        changed = [nf01436.TARGET]
        copy = workspace / NEIGHBOUR
        if copy.is_file() and copy.read_bytes() != (manager.repo / NEIGHBOUR).read_bytes():
            changed.append(NEIGHBOUR)
        return sorted(changed)

    monkeypatch.setattr(process_launcher, "enforce_scope", _live_scope)
    manager.workspace_path = workspace
    return manager


def _fail_once_after_write(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Raise once from the step right after the corrected bytes were written.

    ``canonical_preimages`` runs after the correction write and before any
    canonical byte; before NF-2026-02543 its handler caught only
    OSError/WorkspaceError, so any other exception skipped every restore.
    """
    real = process_launcher_acceptance.canonical_preimages
    calls: list[int] = []

    def _canonical_preimages(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError(FORCED)
        return real(*args, **kwargs)

    monkeypatch.setattr(process_launcher_acceptance, "canonical_preimages", _canonical_preimages)
    return calls


def test_exception_after_write_removes_seeded_path_and_retry_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _env(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    calls = _fail_once_after_write(monkeypatch)
    assert not (workspace / NEIGHBOUR).exists()

    with pytest.raises(RuntimeError, match=FORCED):
        nf01436._accept(manager, manager_correction=_correction())

    assert calls == [1]
    # Seeding created the amended path; the one guard removed it again, and the
    # sealed candidate path is back at its sealed bytes.
    assert not (workspace / NEIGHBOUR).exists()
    assert not (workspace / NEIGHBOUR).parent.exists()
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
    assert (manager.repo / NEIGHBOUR).read_bytes() == OLD
    assert manager.promoted == []

    retry = nf01436._accept(manager, manager_correction=_correction())

    assert retry["ok"] is True, retry.get("error")
    assert sorted(retry["promoted_paths"]) == sorted([nf01436.TARGET, NEIGHBOUR])
    assert (manager.repo / NEIGHBOUR).read_bytes() == NEW
    assert (manager.repo / nf01436.TARGET).read_text(encoding="utf-8") == nf01436.CORRECTED


def test_polluted_worktree_validates_from_sealed_set_and_restores_to_canonical(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _env(
        tmp_path, monkeypatch, gate_passed=False, gate_blocking_checks=["forced-gate"]
    )
    workspace = manager.workspace_path
    # The incident state: an earlier non-promoting accept left the amended path
    # holding the CORRECTED bytes in the retained worktree.
    (workspace / NEIGHBOUR).parent.mkdir(parents=True, exist_ok=True)
    (workspace / NEIGHBOUR).write_bytes(NEW)
    assert process_launcher.enforce_scope() == sorted([nf01436.TARGET, NEIGHBOUR])

    preview = par.accept_preview(
        manager, nf01436.REQUEST_ID, nf01436.TASK_ID, manager_correction=_correction()
    )
    assert preview["manager_correction"]["ok"] is True, preview["manager_correction"]

    refused = nf01436._accept(manager, manager_correction=_correction())

    # Same verdict as the preview: the correction validated and the accept went
    # on to the gate, which refused; no patch_context_mismatch.
    assert refused["ok"] is False
    assert "manager_correction_invalid" not in refused["error"], refused["error"]
    assert refused["error"].startswith("revalidation_failed:quality_gate_failed:")
    assert "correction_restore_failed" not in refused["error"]
    # The amended path now equals canonical, the sealed path its sealed bytes.
    assert _sha((workspace / NEIGHBOUR).read_bytes()) == _sha(
        (manager.repo / NEIGHBOUR).read_bytes()
    )
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
    assert process_launcher.enforce_scope() == [nf01436.TARGET]

    monkeypatch.setattr(process_launcher, "quality_evidence", nf01436._fake_quality_evidence())
    retry = nf01436._accept(manager, manager_correction=_correction())

    assert retry["ok"] is True, retry.get("error")
    assert (manager.repo / NEIGHBOUR).read_bytes() == NEW


def test_sealed_correction_candidate_reads_only_sealed_evidence() -> None:
    evidence = {
        "changed_paths": ["b.py", "a.py"],
        "changed_path_hashes": {"a.py": "1" * 64, "c.py": "2" * 64},
    }
    assert par.sealed_correction_candidate(evidence) == ["a.py", "b.py", "c.py"]
    # Malformed or absent fields add nothing: fail closed to an empty set.
    assert par.sealed_correction_candidate({"changed_paths": "a.py"}) == []
    assert par.sealed_correction_candidate({}) == []


def test_restore_guard_restores_once_unless_disarmed_and_never_suppresses(
    tmp_path: Path,
) -> None:
    from aiworkhub import manager_card_amend

    workspace = type("_Ws", (), {"path": tmp_path})()
    target = tmp_path / "f.txt"
    target.write_bytes(NEW)
    originals = manager_card_amend.CorrectionOriginals()
    originals["f.txt"] = OLD

    guard = par._CorrectionRestoreGuard()
    guard.arm(workspace, originals)
    with pytest.raises(KeyError):
        with guard:
            raise KeyError("boom")
    assert target.read_bytes() == OLD and guard.failed == []

    target.write_bytes(NEW)
    guard = par._CorrectionRestoreGuard()
    guard.arm(workspace, originals)
    guard.disarm()
    with guard:
        pass
    assert target.read_bytes() == NEW


def test_restore_guard_never_drops_a_failed_restore(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A directory where the file was: the final restore cannot write it.
    workspace = type("_Ws", (), {"path": tmp_path})()
    (tmp_path / "f.txt").mkdir()
    originals = {"f.txt": OLD}

    guard = par._CorrectionRestoreGuard()
    guard.arm(workspace, originals)
    with pytest.raises(KeyError) as raised:
        with guard:
            raise KeyError("boom")
    assert guard.failed == ["f.txt"]
    assert "correction_restore_failed:f.txt" in getattr(raised.value, "__notes__", [])

    guard = par._CorrectionRestoreGuard()
    guard.arm(workspace, originals)
    with guard:
        pass
    assert "correction_restore_failed:f.txt" in capsys.readouterr().err


def test_canonical_preimage_mismatch_refuses_by_name(tmp_path: Path) -> None:
    from aiworkhub import manager_card_amend

    repo = tmp_path / "repo"
    root = tmp_path / "ws"
    (repo / "tests").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (repo / "tests" / "n.py").write_bytes(OLD)
    (root / "tests" / "n.py").write_bytes(NEW)
    record = {
        "paths_outside_candidate": ["tests/n.py"],
        manager_card_amend.CANONICAL_PREIMAGE_KEY: {"tests/n.py": _sha(OLD)},
    }
    originals = manager_card_amend.CorrectionOriginals()
    originals.save_canonical_preimages(record, root, repo)
    # The worktree's leftover bytes are never taken as the original.
    assert originals["tests/n.py"] == OLD

    stale = manager_card_amend.CorrectionOriginals()
    (repo / "tests" / "n.py").write_bytes(b"moved\n")
    with pytest.raises(manager_card_amend.AmendedPathCanonicalChanged):
        stale.save_canonical_preimages(record, root, repo)
    assert "tests/n.py" not in stale
