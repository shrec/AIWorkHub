"""NF-2026-02799: a killed manager-correction accept never quarantines its card.

An accept carrying a ``manager_correction`` writes the corrected bytes into the
retained review worktree before validation. A server restart mid-validation
kills the process, so the in-memory ``_CorrectionRestoreGuard`` never runs and
the worktree keeps the CORRECTED bytes; retention GC then compared them with
the sealed hashes and quarantined the card as ``review_workspace_hash_mismatch``.

These tests drive the real ``accept_review`` (NF-2026-01436/02543 fixtures),
capture the exact on-disk state at the moment of the kill (corrected worktree
bytes plus the on-disk correction journal), reinstate it after the in-process
unwind, and run the real review-workspace verification. They also pin that
``recover_blocked_rework`` names the specific ``SuccessfulReworkRecoveryError``.
No native git or chmod is used; the one link test makes a directory symlink
(or, where Windows refuses it, a junction) and skips only when neither can be made.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
_SRC = _TESTS.parent / "src"
for _entry in (str(_SRC), str(_TESTS)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import test_accept_correction_restore_nf02543 as nf02543  # noqa: E402
import test_accept_with_manager_correction_nf01436 as nf01436  # noqa: E402

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_accept_review,
    process_launcher_acceptance,
    process_launcher_ext4,
    process_launcher_workspace_gc,
    successful_rework_recovery,
    task_store,
)

RESTORED = "review_workspace_restored_after_interrupted_correction"
MISMATCH = "review_workspace_hash_mismatch"


class _SimulatedKill(BaseException):
    """Stands in for the server restart; nothing after it is trusted to run."""


def _journal(manager: Any) -> Path:
    return process_launcher_ext4.journal_path(manager.process_dir, nf01436.REQUEST_ID)


def _verify(manager: Any, tmp_path: Path) -> tuple[bool, str]:
    """The real retention-GC verification of the retained review workspace."""
    metadata_workspace = nf01436._FakeWorkspace(
        repo=manager.repo,
        request_id=nf01436.REQUEST_ID,
        path=tmp_path / "workspace",
        home=tmp_path / "workspace_home",
    )
    return process_launcher.ProcessManager._retained_review_workspace_integrity(
        manager, manager.cards[nf01436.TASK_ID], nf01436.REQUEST_ID, metadata_workspace
    )


def _killed_accept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, dict[str, Any]]:
    """Run a correction accept, kill it after the corrected bytes landed.

    ``canonical_preimages`` is the first step after the correction write. The
    snapshot taken there is the on-disk state a SIGKILL leaves; it is written
    back after the in-process unwind, which a real kill never performs.
    """
    manager = nf02543._env(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    snapshot: dict[str, Any] = {}

    def _kill(*_args: Any, **_kwargs: Any) -> Any:
        journal = _journal(manager)
        assert journal.is_file(), "journal must exist before the kill point"
        snapshot["journal"] = journal.read_bytes()
        snapshot["target"] = (workspace / nf01436.TARGET).read_bytes()
        snapshot["neighbour"] = (workspace / nf02543.NEIGHBOUR).read_bytes()
        raise _SimulatedKill("server_restart_mid_validation")

    real_canonical_preimages = process_launcher_acceptance.canonical_preimages
    monkeypatch.setattr(process_launcher_acceptance, "canonical_preimages", _kill)
    with pytest.raises(_SimulatedKill):
        nf01436._accept(manager, manager_correction=nf02543._correction())
    # The corrected bytes really were in the worktree when the kill hit.
    assert snapshot["target"] == nf01436.CORRECTED.encode("utf-8")
    assert snapshot["neighbour"] == nf02543.NEW
    # The in-process unwind restored and deleted the journal (the guard ran).
    assert not _journal(manager).exists()
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
    monkeypatch.setattr(
        process_launcher_acceptance, "canonical_preimages", real_canonical_preimages
    )
    return manager, snapshot


def _reinstate_kill_state(
    manager: Any, snapshot: dict[str, Any], *, journal: bytes | None
) -> Path:
    """Put back the bytes a killed accept leaves: corrected worktree + journal."""
    workspace = manager.workspace_path
    (workspace / nf01436.TARGET).write_bytes(snapshot["target"])
    (workspace / nf02543.NEIGHBOUR).parent.mkdir(parents=True, exist_ok=True)
    (workspace / nf02543.NEIGHBOUR).write_bytes(snapshot["neighbour"])
    path = _journal(manager)
    if journal is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(journal)
    return path


def test_killed_correction_accept_restores_from_journal_and_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    journal = _reinstate_kill_state(manager, snapshot, journal=snapshot["journal"])

    assert _verify(manager, tmp_path) == (True, RESTORED)

    # The worktree equals the sealed candidate; seeded paths are gone again.
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
    assert not (workspace / nf02543.NEIGHBOUR).exists()
    assert not (workspace / nf02543.NEIGHBOUR).parent.exists()
    assert not journal.exists()
    assert manager.promoted == []
    # Idempotent: the next verification is the ordinary one.
    assert _verify(manager, tmp_path) == (True, "review_workspace_verified")


def test_tampered_worktree_still_mismatches_and_keeps_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    journal = _reinstate_kill_state(manager, snapshot, journal=snapshot["journal"])
    tampered = b"def widget():\n    return 2\n"
    (workspace / nf01436.TARGET).write_bytes(tampered)

    assert _verify(manager, tmp_path) == (False, MISMATCH)

    assert (workspace / nf01436.TARGET).read_bytes() == tampered
    assert journal.is_file()


def test_missing_journal_still_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    _reinstate_kill_state(manager, snapshot, journal=None)

    assert _verify(manager, tmp_path) == (False, MISMATCH)
    assert (manager.workspace_path / nf01436.TARGET).read_bytes() == snapshot["target"]


@pytest.mark.parametrize("damage", ["pre_image", "not_json", "other_request"])
def test_corrupt_journal_still_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    payload = json.loads(snapshot["journal"].decode("utf-8"))
    if damage == "pre_image":
        entry = payload["entries"][nf01436.TARGET]
        entry["pre_b64"] = base64.b64encode(b"forged original\n").decode("ascii")
        raw = json.dumps(payload).encode("utf-8")
    elif damage == "not_json":
        raw = b"{truncated"
    else:
        payload["request_id"] = "req-someone-else"
        raw = json.dumps(payload).encode("utf-8")
    _reinstate_kill_state(manager, snapshot, journal=raw)

    assert _verify(manager, tmp_path) == (False, MISMATCH)
    assert (manager.workspace_path / nf01436.TARGET).read_bytes() == snapshot["target"]


def test_journal_written_before_first_corrected_byte_and_deleted_on_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = nf02543._env(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    real = process_launcher_ext4.write_journal
    written: list[Path] = []

    def _spy(*args: Any, **kwargs: Any) -> Path:
        # No corrected byte has landed yet.
        assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
        path = real(*args, **kwargs)
        written.append(path)
        return path

    monkeypatch.setattr(process_launcher_ext4, "write_journal", _spy)

    accepted = nf01436._accept(manager, manager_correction=nf02543._correction())

    assert accepted["ok"] is True, accepted.get("error")
    assert written == [_journal(manager)]
    assert not written[0].exists()
    assert (manager.repo / nf01436.TARGET).read_text(encoding="utf-8") == nf01436.CORRECTED


def test_refused_accept_restores_and_deletes_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = nf02543._env(
        tmp_path, monkeypatch, gate_passed=False, gate_blocking_checks=["forced-gate"]
    )

    refused = nf01436._accept(manager, manager_correction=nf02543._correction())

    assert refused["ok"] is False
    assert not _journal(manager).exists()
    workspace = manager.workspace_path
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")


def test_unsafe_request_id_is_refused_by_name(tmp_path: Path) -> None:
    with pytest.raises(process_launcher_ext4.CorrectionJournalError) as caught:
        process_launcher_ext4.journal_path(tmp_path, "../escape")
    assert str(caught.value) == "correction_journal_request_id_invalid"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (
            successful_rework_recovery.SuccessfulReworkRecoveryError(
                "successful_rework_manifest_mismatch"
            ),
            "successful_rework_manifest_mismatch",
        ),
        (
            successful_rework_recovery.SuccessfulReworkRecoveryError(
                "successful_rework_content_too_large"
            ),
            "successful_rework_content_too_large",
        ),
        (OSError("disk"), "successful_rework_artifacts_invalid"),
    ],
)
def test_recover_blocked_rework_names_the_specific_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raised: BaseException, expected: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]

    def _refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise raised

    monkeypatch.setattr(successful_rework_recovery, "prepare_blocked_recovery", _refuse)

    assert task_store.recover_blocked_rework(repo, "TASK_NF02799") == (False, expected)


IN_FLIGHT = "review_workspace_accept_in_flight"


def test_live_accept_in_flight_keeps_corrected_bytes_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GC never restores under a running accept that already wrote its correction."""
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    workspace = manager.workspace_path
    journal = _reinstate_kill_state(manager, snapshot, journal=snapshot["journal"])

    with process_launcher_accept_review._accept_in_flight_marker(
        manager, nf01436.TASK_ID, nf01436.REQUEST_ID
    ) as claim:
        assert claim.refusal is None
        assert _verify(manager, tmp_path) == (True, IN_FLIGHT)
        # Nothing rewritten, nothing removed, the journal kept for the accept.
        assert (workspace / nf01436.TARGET).read_bytes() == snapshot["target"]
        assert (workspace / nf02543.NEIGHBOUR).read_bytes() == snapshot["neighbour"]
        assert journal.is_file()

    # The marker is gone (holder finished or proven dead): restore as before.
    assert _verify(manager, tmp_path) == (True, RESTORED)
    assert (workspace / nf01436.TARGET).read_bytes() == nf01436.CANDIDATE.encode("utf-8")
    assert not journal.exists()


def test_unreadable_accept_marker_keeps_corrected_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    journal = _reinstate_kill_state(manager, snapshot, journal=snapshot["journal"])
    marker = process_launcher_accept_review._accept_in_flight_path(
        manager, nf01436.TASK_ID, nf01436.REQUEST_ID
    )
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_bytes(b"{not a marker")

    # Unknown holder is never proof of absence: keep the bytes (fail closed).
    assert _verify(manager, tmp_path) == (True, IN_FLIGHT)
    assert (manager.workspace_path / nf01436.TARGET).read_bytes() == snapshot["target"]
    assert journal.is_file()


def _link_dir(link: Path, target: Path) -> bool:
    """A directory symlink, or a junction where Windows refuses the symlink."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    try:
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, OSError):
        return False
    return True


def _one_file_journal(tmp_path: Path, root: Path, created: list[str]) -> tuple[Path, dict, dict]:
    """A killed correction of ``a.txt`` (orig -> new) plus ``created`` entries."""
    process_dir = tmp_path / "process"
    request_id = "req-nf02799-link"
    original, corrected = b"orig\n", b"new\n"
    (root / "a.txt").write_bytes(original)
    stored = process_launcher_ext4._hashes(root, ["a.txt"])
    (root / "a.txt").write_bytes(corrected)
    observed = process_launcher_ext4._hashes(root, ["a.txt"])
    path = process_launcher_ext4.journal_path(process_dir, request_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema_id": process_launcher_ext4.SCHEMA_ID,
                "request_id": request_id,
                "workspace": str(root),
                "entries": {
                    "a.txt": {
                        "pre_b64": base64.b64encode(original).decode("ascii"),
                        "pre_sha256": hashlib.sha256(original).hexdigest(),
                        "post_sha256": hashlib.sha256(corrected).hexdigest(),
                    }
                },
                "created": created,
            }
        ),
        encoding="utf-8",
    )
    return process_dir, stored, observed


def test_created_path_through_link_outside_worktree_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "worktree"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_bytes(b"keep me\n")
    if not _link_dir(root / "link", outside):
        pytest.skip("platform refuses directory symlink and junction creation")
    process_dir, stored, observed = _one_file_journal(tmp_path, root, ["link/victim.txt"])

    verdict = process_launcher_ext4.recover_interrupted_correction(
        process_dir, "req-nf02799-link", root, stored, observed
    )

    assert verdict == (False, MISMATCH)
    assert victim.read_bytes() == b"keep me\n"
    assert (root / "a.txt").read_bytes() == b"new\n"


def test_same_journal_without_escaping_created_path_restores(tmp_path: Path) -> None:
    """Control for the link test: the refusal is the containment check alone."""
    root = tmp_path / "worktree"
    root.mkdir()
    (root / "made.txt").write_bytes(b"seeded\n")
    process_dir, stored, observed = _one_file_journal(tmp_path, root, ["made.txt"])

    verdict = process_launcher_ext4.recover_interrupted_correction(
        process_dir, "req-nf02799-link", root, stored, observed
    )

    assert verdict == (True, RESTORED)
    assert (root / "a.txt").read_bytes() == b"orig\n"
    assert not (root / "made.txt").exists()


class _GcManager:
    """The ``ProcessManager`` surface ``gc_finalized_workspace`` touches."""

    def __init__(self, repo: Path, process_dir: Path, events: dict[str, dict[str, Any]]) -> None:
        self.repo = repo.resolve()
        self.process_dir = process_dir
        self.process_log_path = process_dir / "process-events.jsonl"
        self._lock = threading.Lock()
        self._events = events
        self.retention: list[tuple[dict[str, Any], str]] = []

    def _active_request_ids(self, _events: dict[str, Any]) -> set[str]:
        return set()

    def _request_lock(self, _request_id: str) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        return [self._events[request_id]]

    def _show_task(self, task_id: str) -> dict[str, Any]:
        return {"task_id": task_id}

    def _gc_disposition(
        self, _card: dict[str, Any], _request_id: str, *, repo: Path, process_state: str
    ) -> tuple[bool, str]:
        return True, "task_done"

    def _retention_event(self, event: dict[str, Any], *, disposition: str) -> None:
        self.retention.append((event, disposition))


def test_gc_release_discards_journal_and_keeps_retained_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    process_dir = tmp_path / "process"
    released, retained = "req-nf02799-released", "req-nf02799-retained"
    dead_pids = {101}
    events: dict[str, dict[str, Any]] = {}
    for pid, request_id in ((101, released), (202, retained)):
        metadata = tmp_path / f"{request_id}.json"
        metadata.write_text(
            json.dumps(
                {
                    "workspace": {
                        "repo": str(repo),
                        "path": str(tmp_path / f"{request_id}-wt"),
                        "home": str(tmp_path / f"{request_id}-home"),
                        "request_id": request_id,
                    }
                }
            ),
            encoding="utf-8",
        )
        events[request_id] = {
            "state": sorted(process_launcher.GC_CANDIDATE_PROCESS_STATES)[0],
            "workspace_retained": True,
            "metadata_path": str(metadata),
            "task_id": "TASK_NF02799",
            "runner": "codex",
            "pid": pid,
            "pid_start_ticks": None,
            "retention_rule_version": process_launcher.WORKTREE_RETENTION_RULE_VERSION,
        }
        journal = process_launcher_ext4.journal_path(process_dir, request_id)
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_bytes(b"{}")
    cleaned: list[Path] = []
    monkeypatch.setattr(process_launcher, "split_lifecycle_tail", lambda rows: (rows[-1], []))
    monkeypatch.setattr(process_launcher, "superseded_reason", lambda *_args: None)
    monkeypatch.setattr(process_launcher, "_parse_card", lambda result, _task_id: result)
    monkeypatch.setattr(
        process_launcher, "_process_proven_dead", lambda pid, _ticks: pid in dead_pids
    )
    monkeypatch.setattr(
        process_launcher, "assert_gc_safe_workspace_shape", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        process_launcher, "cleanup_workspace", lambda _repo, path, _home: cleaned.append(path)
    )
    monkeypatch.setattr(
        process_launcher, "record_review_workspace_retention_audit", lambda *_a, **_k: None
    )
    monkeypatch.setattr(process_launcher, "_canonical_task_status", lambda _card: "done")
    manager = _GcManager(repo, process_dir, events)

    kept = process_launcher_workspace_gc.gc_finalized_workspace(manager, retained, events[retained])
    gone = process_launcher_workspace_gc.gc_finalized_workspace(manager, released, events[released])

    assert kept == {"request_id": retained, "gc": False, "reason": "process_not_proven_dead"}
    assert gone == {"request_id": released, "gc": True, "reason": "task_done"}
    assert cleaned == [tmp_path / f"{released}-wt"]
    assert not process_launcher_ext4.journal_path(process_dir, released).exists()
    assert process_launcher_ext4.journal_path(process_dir, retained).is_file()


def test_discard_request_journal_never_raises_on_unsafe_id(tmp_path: Path) -> None:
    assert process_launcher_ext4.discard_request_journal(tmp_path, "../escape") is True


@pytest.mark.parametrize(("holder", "expected"), [("live", IN_FLIGHT), ("dead", RESTORED)])
def test_foreign_accept_marker_decides_by_holder_liveness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: str, expected: str
) -> None:
    """Another server's accept is seen only through its marker FILE.

    No in-process claim exists here, so the verdict comes from the marker on
    disk: a live holder keeps the corrected bytes, a holder proven dead lets
    the journal restore them.
    """
    manager, snapshot = _killed_accept(tmp_path, monkeypatch)
    journal = _reinstate_kill_state(manager, snapshot, journal=snapshot["journal"])
    marker = process_launcher_accept_review._accept_in_flight_path(
        manager, nf01436.TASK_ID, nf01436.REQUEST_ID
    )
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "schema_id": process_launcher_accept_review.ACCEPT_IN_FLIGHT_SCHEMA_ID,
                "task_id": nf01436.TASK_ID,
                "request_id": nf01436.REQUEST_ID,
                "pid": 424242,
                "pid_start_ticks": 1,
                "started_at": "2026-12-17T00:00:00Z",
                "server_version": "foreign",
                "phase": "validating",
                "updated_at": "2026-12-17T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        process_launcher_accept_review,
        "_accept_marker_holder",
        lambda _marker, *, held_here: holder,
    )

    assert _verify(manager, tmp_path) == (True, expected)
    target = (manager.workspace_path / nf01436.TARGET).read_bytes()
    if holder == "live":
        assert target == snapshot["target"]
        assert journal.is_file()
    else:
        assert target == nf01436.CANDIDATE.encode("utf-8")
        assert not journal.exists()
