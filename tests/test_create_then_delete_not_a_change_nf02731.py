"""NF-2026-02731: a path created and deleted in one attempt is not a change.

Origin.  Every absent row that reaches the seal is hashed ``None`` (a sealed
deletion) by ``process_launcher_acceptance.changed_path_hashes``, and nothing
asked whether the pinned base ever had the path.  ``changed_paths`` folds only
``workspace_baseline`` rows by hash; every other row Git (or any producer)
hands it was taken as a delta.  Git's own ``diff <base>`` is expected not to
list an index-only entry whose file is gone (diff-index skips it); the real-Git
variants below -- plain untracked, intent-to-add, staged, ``git mv`` then
delete, rename then delete -- run through the real ``changed_paths`` and fail
with the measured Git rows if that ever changes.  The fix is one batched base
probe at the shared seal point (``changed_paths``): an absent row the base
lacks is dropped and recorded as ``net_noop_absent_at_base_and_candidate``;
``test_seal_point_drop_*`` drives that with a recorded Git stand-in.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiworkhub import evidence_instruments, process_launcher_acceptance as acceptance
from aiworkhub import worker_workspace as ww

CREATED = "tests/x.py"
RENAMED = "tests/y.py"
DOOMED = "doomed.py"
SEEDED = "tests/seeded.py"
BODY = b"def test_x():\n    assert True\n"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "core.autocrlf=false", *args],
        cwd=root, check=False, capture_output=True, text=True,
    )
    assert result.returncode == 0, (args, result.stderr)
    return result


def _workspace(tmp_path: Path, **extra) -> ww.WorkerWorkspace:
    root = tmp_path / "wt"
    (root / "tests").mkdir(parents=True)
    (root / DOOMED).write_bytes(BODY)
    (root / "tests" / "test_base.py").write_bytes(BODY)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    return ww.WorkerWorkspace(
        request_id="req-nf02731", repo=root, path=root, home=root,
        allowed_writes=(CREATED, DOOMED), parent_baseline={},
        workspace_baseline={}, **extra,
    )


def _raw_git_rows(root: Path) -> set[str]:
    tracked = _git(root, "diff", "--name-only", "--no-renames", "-z", "HEAD").stdout
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout
    return {row for row in (tracked + others).split("\x00") if row}


def _create_then_delete(root: Path, variant: str) -> None:
    target = root / CREATED
    target.write_bytes(BODY)
    if variant == "intent_to_add":
        _git(root, "add", "-N", CREATED)
    elif variant == "staged":
        _git(root, "add", CREATED)
    elif variant == "git_mv_then_delete":
        _git(root, "add", CREATED)
        _git(root, "mv", CREATED, RENAMED)
        target = root / RENAMED
    elif variant == "rename_then_delete":
        target.rename(root / RENAMED)
        target = root / RENAMED
    target.unlink()


VARIANTS = ("plain", "intent_to_add", "staged", "git_mv_then_delete", "rename_then_delete")


@pytest.mark.parametrize("variant", VARIANTS)
def test_create_then_delete_is_dropped_base_deletion_kept(
    tmp_path: Path, variant: str
) -> None:
    workspace = _workspace(tmp_path)
    _create_then_delete(workspace.path, variant)
    (workspace.path / DOOMED).unlink()
    raw = _raw_git_rows(workspace.path)  # the measured Git rows for this variant

    changed = ww.changed_paths(workspace)
    assert changed == [DOOMED], raw
    assert set(workspace.net_noop_drops) <= {CREATED, RENAMED}, raw
    assert set(workspace.net_noop_drops.values()) <= {ww.NET_NOOP_ABSENT_REASON}
    hashes = acceptance.changed_path_hashes(workspace, changed)
    assert hashes == {DOOMED: None}
    audit = evidence_instruments.review_evidence_audit(
        workspace.repo, workspace.path, changed_paths=changed,
        stored_hashes=hashes, required_outputs=[],
    )
    assert audit["blocking"] is False, audit["blockers"]
    assert audit["changed_paths_verified"] == [{"path": DOOMED, "deleted": True}]


def test_dirty_at_seed_path_deleted_by_worker_is_still_a_change(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    (workspace.path / SEEDED).write_bytes(BODY)  # seeded, never at base
    seeded = ww.WorkerWorkspace(
        **{**_fields(workspace), "workspace_baseline": {SEEDED: ww._hash_path(workspace.path / SEEDED)}}
    )
    (seeded.path / SEEDED).unlink()

    assert ww.changed_paths(seeded) == [SEEDED]
    assert acceptance.changed_path_hashes(seeded, [SEEDED]) == {SEEDED: None}
    assert seeded.net_noop_drops == {}


def _fields(workspace: ww.WorkerWorkspace) -> dict:
    return {name: getattr(workspace, name) for name in ww.WorkerWorkspace.__dataclass_fields__}


INHERITED = "tests/inherited.py"


def _git_stand_in(calls: list, *, cat_file_rc: int = 0):
    """Records every argv; answers like Git for a base that holds only DOOMED."""

    def run(argv, *, cwd, timeout=120, phase="", input_text=None, text=True):
        calls.append((list(argv), input_text))
        if argv[:2] == ["git", "diff"]:
            rows = (DOOMED, CREATED, RENAMED, SEEDED, INHERITED)
            return subprocess.CompletedProcess(argv, 0, "\x00".join(rows) + "\x00", "")
        if argv[:2] == ["git", "ls-files"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["git", "cat-file", "--batch-check"]:
            out = "".join(
                f"{'b' * 40} blob 10\n" if spec.endswith(":" + DOOMED) else f"{spec} missing\n"
                for spec in (input_text or "").splitlines()
            )
            return subprocess.CompletedProcess(argv, cat_file_rc, out, "")
        raise AssertionError(f"unexpected git call: {argv}")

    return run


def _stub_workspace(tmp_path: Path) -> ww.WorkerWorkspace:
    root = tmp_path / "wt"
    (root / "tests").mkdir(parents=True)
    return ww.WorkerWorkspace(
        request_id="req-nf02731", repo=root, path=root, home=root,
        allowed_writes=(CREATED, DOOMED, SEEDED, INHERITED),
        parent_baseline={},  # inherited path absent in parent_baseline
        workspace_baseline={SEEDED: "f" * 64, INHERITED: "e" * 64},
        inherited_rework_paths=(INHERITED,),
    )


def test_seal_point_drop_is_one_batched_probe_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list = []
    monkeypatch.setattr(ww, "_run", _git_stand_in(calls))
    workspace = _stub_workspace(tmp_path)

    changed = ww.changed_paths(workspace)

    # Base deletion and dirty-at-seed deletion stay; created->deleted and
    # created->renamed->deleted rows (absent at base) and the inherited path
    # absent in parent_baseline are not changes.
    assert changed == sorted([DOOMED, SEEDED])
    probes = [(argv, stdin) for argv, stdin in calls if argv[:2] == ["git", "cat-file"]]
    assert len(probes) == 1
    assert probes[0][1] == "".join(f"HEAD:{p}\n" for p in sorted([CREATED, DOOMED, RENAMED]))
    expected = {CREATED: ww.NET_NOOP_ABSENT_REASON, RENAMED: ww.NET_NOOP_ABSENT_REASON}
    assert workspace.net_noop_drops == expected
    metadata = workspace.as_metadata()
    assert metadata["net_noop_drops"] == expected  # carried by review_ready "workspace"
    assert ww.WorkerWorkspace.from_metadata(metadata).net_noop_drops == expected

    hashes = acceptance.changed_path_hashes(workspace, changed)
    assert hashes == {DOOMED: None, SEEDED: None}
    audit = evidence_instruments.review_evidence_audit(
        workspace.repo, workspace.path, changed_paths=changed,
        stored_hashes=hashes, required_outputs=[],
    )
    assert audit["blocking"] is False, audit["blockers"]
    assert audit["changed_paths_verified"] == [
        {"path": DOOMED, "deleted": True}, {"path": SEEDED, "deleted": True},
    ]


def test_unreadable_base_probe_drops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ww, "_run", _git_stand_in([], cat_file_rc=128))
    workspace = _stub_workspace(tmp_path)

    assert ww.changed_paths(workspace) == sorted([CREATED, DOOMED, RENAMED, SEEDED])
    assert workspace.net_noop_drops == {}
    assert "net_noop_drops" not in workspace.as_metadata()


# NF-2026-03100: a zero-byte placeholder the hub created for an allowed_writes
# path the repository never had is judged against parent_baseline when absent.
PLACEHOLDER = "src/placeholder.py"


def _timeout(*_args, **_kwargs):
    raise ww.GitCommandTimeout(
        phase="workspace_scope", argv=["git", "diff"], cwd=Path("."),
        timeout=1.0, pid=0, tree_terminated=True,
    )


def _quiet_git(argv, **_kwargs):
    """Git answers an empty diff/untracked listing: the placeholder is no Git row."""
    return subprocess.CompletedProcess(argv, 0, "", "")


def _placeholder_workspace(tmp_path: Path, parent: str | None, *, with_manifest: bool):
    root = tmp_path / "wt"
    (root / "src").mkdir(parents=True)
    (root / PLACEHOLDER).write_bytes(b"")  # the hub's placeholder
    workspace = ww.WorkerWorkspace(
        request_id="req-nf03100", repo=root, path=root, home=root,
        allowed_writes=(PLACEHOLDER,), parent_baseline={PLACEHOLDER: parent},
        workspace_baseline={PLACEHOLDER: ww._hash_path(root / PLACEHOLDER)},
    )
    if with_manifest:
        workspace = ww.WorkerWorkspace(
            **{**_fields(workspace), "tree_baseline": ww._worktree_manifest(root)}
        )
    return workspace


@pytest.fixture(params=("git", "manifest"))
def _path_kind(request, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ww, "_run", _timeout if request.param == "manifest" else _quiet_git)
    return request.param


def test_deleted_hub_placeholder_is_not_a_change(tmp_path: Path, _path_kind: str) -> None:
    workspace = _placeholder_workspace(tmp_path, None, with_manifest=_path_kind == "manifest")
    (workspace.path / PLACEHOLDER).unlink()

    assert ww.changed_paths(workspace) == []
    assert acceptance.changed_path_hashes(workspace, []) == {}


def test_untouched_placeholder_is_not_a_change_and_filled_one_is(
    tmp_path: Path, _path_kind: str
) -> None:
    workspace = _placeholder_workspace(tmp_path, None, with_manifest=_path_kind == "manifest")
    assert ww.changed_paths(workspace) == []

    (workspace.path / PLACEHOLDER).write_bytes(BODY)
    assert ww.changed_paths(workspace) == [PLACEHOLDER]


def test_parent_hash_path_deleted_by_candidate_is_still_a_deletion(
    tmp_path: Path, _path_kind: str
) -> None:
    workspace = _placeholder_workspace(tmp_path, "f" * 64, with_manifest=_path_kind == "manifest")
    (workspace.path / PLACEHOLDER).unlink()

    changed = ww.changed_paths(workspace)
    assert changed == [PLACEHOLDER]
    assert acceptance.changed_path_hashes(workspace, changed) == {PLACEHOLDER: None}
