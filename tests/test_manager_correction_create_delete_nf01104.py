"""NF-2026-01104: a manager correction may create and delete files.

Before this, ``_manager_correction_path`` refused every ``/dev/null`` header, so
a manager could not add a missing test file or remove a stray one in a
correction. These tests pin the extended contract:

* a ``--- /dev/null`` entry inside the card's ``allowed_writes`` creates the
  file in the corrected candidate and it is PROMOTED on accept, with the real
  ``task_engine`` receipt guard admitting it as an unsealed (amended) path;
* a ``+++ /dev/null`` entry removes a candidate file only with
  ``confirm_destructive_change=true`` (it is then promoted, its receipt
  corrected digest ``None``) and is otherwise refused by name;
* a created path outside ``allowed_writes`` is still refused; and
* the modify-only applier keeps refusing create/delete exactly as before.

The accept-level tests reuse the NF-2026-01436 environment (real task store,
real ``task_engine.accept_review`` guard), loaded by path so this file does not
depend on how the test directory is put on ``sys.path``.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    manager_card_amend,
    manager_correction_patch,
    process_launcher_accept_review,
    task_engine,
    task_store,
)


def _load_base():
    path = Path(__file__).with_name("test_accept_with_manager_correction_nf01436.py")
    spec = importlib.util.spec_from_file_location("_nf01104_base_nf01436", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


base = _load_base()

NEW_PATH = "src/demo/test_widget_extra.py"
NEW_TEXT = "def test_widget_extra():\n    assert True\n"
NEW_DIGEST = hashlib.sha256(NEW_TEXT.encode("utf-8")).hexdigest()
EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()


def _create_patch(path: str = NEW_PATH) -> str:
    return (
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_widget_extra():\n"
        "+    assert True\n"
    )


def _delete_patch(path: str = base.TARGET, *, keep_last: bool = False) -> str:
    lines = base.CANDIDATE.splitlines()
    removed = lines[:-1] if keep_last else lines
    body = "".join(f"-{line}\n" for line in removed)
    if keep_last:
        body += f" {lines[-1]}\n"
    old_count = len(lines)
    new_count = 1 if keep_last else 0
    return (
        f"--- a/{path}\n"
        "+++ /dev/null\n"
        f"@@ -1,{old_count} +{new_count},{new_count} @@\n"
        + body
    )


def _widen_card_scope(manager, extra: str) -> None:
    """Add ``extra`` to the target card's allowed_writes, in the stub AND the store."""
    card = manager.cards[base.TASK_ID]
    card["allowed_writes"] = [*card["allowed_writes"], extra]
    _readiness, db_path = task_store._require_ready(manager.repo)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            "UPDATE tasks SET card_json=? WHERE task_id=?",
            (json.dumps(card), base.TASK_ID),
        )


def _workspace_path(manager) -> Path:
    return Path(
        manager.cards[base.TASK_ID]["terminal_review"]["evidence"]["workspace"]["path"]
    )


# ---------------------------------------------------------------------------
# The applier.
# ---------------------------------------------------------------------------
def test_modify_only_applier_still_refuses_create_and_delete() -> None:
    for patch_text in (_create_patch(), _delete_patch()):
        with pytest.raises(manager_correction_patch.ManagerCorrectionError) as excinfo:
            process_launcher_accept_review.corrected_candidate_texts(
                patch_text, lambda relative: base.CANDIDATE
            )
        assert str(excinfo.value) == "patch_file_create_or_delete_unsupported"
    # The re-exported names are the owner module's, not copies.
    assert (
        process_launcher_accept_review.ManagerCorrectionError
        is manager_correction_patch.ManagerCorrectionError
    )
    assert (
        process_launcher_accept_review.corrected_candidate_texts
        is manager_correction_patch.corrected_candidate_texts
    )


def test_changes_applier_creates_deletes_and_modifies() -> None:
    created_calls: list[str] = []

    def _read_created(relative: str) -> str:
        created_calls.append(relative)
        return ""

    changes = manager_correction_patch.corrected_candidate_changes(
        base._patch() + _create_patch(),
        lambda relative: base.CANDIDATE,
        read_created=_read_created,
    )
    assert changes.texts == {base.TARGET: base.CORRECTED, NEW_PATH: NEW_TEXT}
    assert changes.created == (NEW_PATH,)
    assert changes.deleted == ()
    assert created_calls == [NEW_PATH]

    deleted = manager_correction_patch.corrected_candidate_changes(
        _delete_patch(), lambda relative: base.CANDIDATE, read_created=_read_created
    )
    assert deleted.texts == {}
    assert deleted.deleted == (base.TARGET,)

    # A modify-only patch reads exactly as the modify-only applier does.
    assert manager_correction_patch.corrected_candidate_changes(
        base._patch(), lambda relative: base.CANDIDATE, read_created=_read_created
    ).texts == process_launcher_accept_review.corrected_candidate_texts(
        base._patch(), lambda relative: base.CANDIDATE
    )


@pytest.mark.parametrize(
    "patch_text, reason",
    [
        pytest.param(
            _delete_patch(keep_last=True),
            f"patch_delete_incomplete:{base.TARGET}",
            id="delete_must_remove_every_line",
        ),
        pytest.param(
            "--- /dev/null\n+++ /dev/null\n@@ -0,0 +1,1 @@\n+x\n",
            "patch_path_invalid",
            id="both_sides_dev_null",
        ),
        pytest.param(
            "--- /dev/null\n+++ b/new.py\n@@ -1,1 +1,1 @@\n-x\n+y\n",
            "patch_hunk_out_of_range",
            id="create_hunk_must_start_from_empty",
        ),
        pytest.param(
            _create_patch() + _create_patch(),
            "patch_duplicate_file",
            id="create_twice",
        ),
    ],
)
def test_changes_applier_refuses_by_name(patch_text: str, reason: str) -> None:
    with pytest.raises(manager_correction_patch.ManagerCorrectionError) as excinfo:
        manager_correction_patch.corrected_candidate_changes(
            patch_text,
            lambda relative: base.CANDIDATE,
            read_created=lambda relative: "",
        )
    assert str(excinfo.value) == reason


def test_write_and_restore_create_and_delete(tmp_path: Path) -> None:
    root = tmp_path / "accept_tree"
    (root / "src" / "demo").mkdir(parents=True)
    (root / base.TARGET).write_bytes(base.CANDIDATE.encode("utf-8"))
    created_rel = "src/fresh/dir/test_new.py"
    record = {
        "paths": [created_rel],
        manager_correction_patch.CREATED_PATHS_KEY: [created_rel],
        manager_correction_patch.DELETED_PATHS_KEY: [base.TARGET],
    }
    originals = manager_card_amend.CorrectionOriginals()

    manager_correction_patch.write_corrected_candidate(
        root, record, {created_rel: NEW_TEXT}, originals
    )

    # The corrected candidate: the new file exists, the deleted one is gone.
    assert (root / created_rel).read_text(encoding="utf-8") == NEW_TEXT
    assert not (root / base.TARGET).exists()
    assert originals[base.TARGET] == base.CANDIDATE.encode("utf-8")

    failed = process_launcher_accept_review._restore_correction_originals(
        SimpleNamespace(path=root), originals
    )

    # A non-promoting exit restores the sealed candidate exactly.
    assert failed == []
    assert (root / base.TARGET).read_bytes() == base.CANDIDATE.encode("utf-8")
    assert not (root / created_rel).exists()
    assert not (root / "src" / "fresh").exists()


# ---------------------------------------------------------------------------
# Accept: a created file is promoted and receipted.
# ---------------------------------------------------------------------------
def test_created_file_inside_allowed_writes_is_promoted_on_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = base._accept_env(tmp_path, monkeypatch)
    _widen_card_scope(manager, NEW_PATH)
    patch_text = base._patch() + _create_patch()

    result = base._accept(
        manager,
        manager_correction={
            "patch": patch_text,
            "finding_ids": [base.FINDING_ID],
            "reason": "dropped the duplicate def and added the missing test file",
        },
    )

    assert result["ok"] is True, result.get("error")
    assert result["promoted_paths"] == sorted([base.TARGET, NEW_PATH])
    assert (manager.repo / NEW_PATH).read_text(encoding="utf-8") == NEW_TEXT
    assert (manager.repo / base.TARGET).read_text(encoding="utf-8") == base.CORRECTED

    receipt = result["accepted_outcome_receipt"]
    assert receipt["changed_path_hashes"] == {
        base.TARGET: base.CORRECTED_DIGEST,
        NEW_PATH: NEW_DIGEST,
    }
    correction = receipt["manager_correction"]
    assert correction["paths"] == sorted([base.TARGET, NEW_PATH])
    assert correction["candidate_path_hashes"] == {
        base.TARGET: base.CANDIDATE_DIGEST,
        NEW_PATH: EMPTY_DIGEST,
    }
    assert correction["corrected_path_hashes"] == {
        base.TARGET: base.CORRECTED_DIGEST,
        NEW_PATH: NEW_DIGEST,
    }
    # The unsealed created path is admitted the way an amended path is.
    assert correction["amended_paths"] == [NEW_PATH]
    assert correction["patch_sha256"] == hashlib.sha256(
        patch_text.encode("utf-8")
    ).hexdigest()

    # The real task_engine guard validated and persisted the receipt.
    card = task_store.get_task(manager.repo, base.TASK_ID)
    assert card["status"] == "finished"
    assert card["accept_evidence"]["accepted_outcome_receipt"]["manager_correction"] == (
        correction
    )


# ---------------------------------------------------------------------------
# Accept: every refusal is named and leaves the sealed candidate untouched.
# ---------------------------------------------------------------------------
def _assert_nothing_happened(manager) -> None:
    assert manager.promoted == []
    assert not (manager.repo / base.TARGET).exists()
    assert not (manager.repo / NEW_PATH).exists()
    workspace_path = _workspace_path(manager)
    assert (workspace_path / base.TARGET).read_text(encoding="utf-8") == base.CANDIDATE
    assert task_store.get_task(manager.repo, base.TASK_ID)["status"] == "review"


def test_created_file_outside_allowed_writes_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = base._accept_env(tmp_path, monkeypatch)

    result = base._accept(
        manager,
        manager_correction={
            "patch": base._patch() + _create_patch(),
            "finding_ids": [base.FINDING_ID],
        },
    )

    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_invalid:path_outside_allowed_writes:{NEW_PATH}"
    )
    assert result["promoted_paths"] == []
    assert not (_workspace_path(manager) / NEW_PATH).exists()
    _assert_nothing_happened(manager)


def test_created_file_over_existing_bytes_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = base._accept_env(tmp_path, monkeypatch)
    _widen_card_scope(manager, NEW_PATH)
    stray = _workspace_path(manager) / NEW_PATH
    stray.write_text("already here\n", encoding="utf-8")

    result = base._accept(
        manager,
        manager_correction={
            "patch": base._patch() + _create_patch(),
            "finding_ids": [base.FINDING_ID],
        },
    )

    assert result["ok"] is False
    assert result["error"] == (
        f"manager_correction_invalid:patch_create_target_exists:{NEW_PATH}"
    )
    assert stray.read_text(encoding="utf-8") == "already here\n"
    _assert_nothing_happened(manager)


def test_delete_without_destructive_confirmation_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = base._accept_env(tmp_path, monkeypatch)

    result = base._accept(
        manager,
        manager_correction={"patch": _delete_patch(), "finding_ids": [base.FINDING_ID]},
    )

    assert result["ok"] is False
    assert result["error"] == (
        "manager_correction_invalid:"
        f"patch_delete_requires_confirm_destructive_change:{base.TARGET}"
    )
    assert result["promoted_paths"] == []
    _assert_nothing_happened(manager)


def test_confirmed_delete_is_promoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed deletion is promoted: canonical loses the file, the receipt
    binds it to a ``None`` corrected digest, and the task_engine verifier
    accepts that receipt against the canonical tree."""
    manager = base._accept_env(tmp_path, monkeypatch)
    # Canonical holds the sealed bytes first, so its absence afterwards proves
    # promotion unlinked it rather than never writing it.
    (manager.repo / base.TARGET).parent.mkdir(parents=True, exist_ok=True)
    (manager.repo / base.TARGET).write_bytes(base.CANDIDATE.encode("utf-8"))
    sealed_card = task_store.get_task(manager.repo, base.TASK_ID)
    patch_text = _delete_patch()

    result = base._accept(
        manager,
        confirm_destructive_change=True,
        manager_correction={"patch": patch_text, "finding_ids": [base.FINDING_ID]},
    )

    assert result["ok"] is True, result.get("error")
    assert base.TARGET in result["promoted_paths"]
    assert not (manager.repo / base.TARGET).exists()
    assert not (_workspace_path(manager) / base.TARGET).exists()

    receipt = result["accepted_outcome_receipt"]
    assert receipt["changed_path_hashes"][base.TARGET] is None
    correction = receipt["manager_correction"]
    assert correction["paths"] == [base.TARGET]
    assert correction["candidate_path_hashes"] == {base.TARGET: base.CANDIDATE_DIGEST}
    assert correction["corrected_path_hashes"] == {base.TARGET: None}
    assert "amended_paths" not in correction
    assert correction["patch_sha256"] == hashlib.sha256(
        patch_text.encode("utf-8")
    ).hexdigest()

    # The real task_engine guard admitted and persisted it ...
    card = task_store.get_task(manager.repo, base.TASK_ID)
    assert card["status"] == "finished"
    assert card["accept_evidence"]["accepted_outcome_receipt"] == receipt
    # ... and the verifier, driven directly, accepts it against canonical.
    validated, error = task_engine._validate_accepted_outcome_receipt(
        manager.repo, sealed_card, base.TASK_ID, receipt["request_id"], receipt
    )
    assert error == ""
    assert validated == receipt


# ---------------------------------------------------------------------------
# The receipt shape: ``None`` is an absent path, never a no-op.
# ---------------------------------------------------------------------------
_SEALED = "src/demo/sealed.py"
_CREATED = "src/demo/created.py"


def _shape(**overrides):
    correction = {
        "patch_sha256": "b" * 64,
        "finding_ids": [base.FINDING_ID],
        "paths": [_SEALED],
        "candidate_path_hashes": {_SEALED: "a" * 64},
        "corrected_path_hashes": {_SEALED: None},
        "reason": "",
        **overrides,
    }
    return task_engine._manager_correction_shape(
        correction, [_SEALED], {_SEALED: "a" * 64}
    )


def test_shape_admits_none_for_deleted_and_created_paths() -> None:
    # A deleted sealed path: corrected ``None``.
    assert _shape() == ({_SEALED: None}, "")
    # A created (amended) path: candidate ``None``, absent at baseline.
    assert _shape(
        paths=sorted([_SEALED, _CREATED]),
        candidate_path_hashes={_SEALED: "a" * 64, _CREATED: None},
        corrected_path_hashes={_SEALED: "c" * 64, _CREATED: "d" * 64},
        amended_paths=[_CREATED],
    ) == ({_SEALED: "c" * 64, _CREATED: "d" * 64}, "")


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param(
            {"candidate_path_hashes": {_SEALED: None}}, id="sealed_none_none"
        ),
        pytest.param(
            {
                "paths": sorted([_SEALED, _CREATED]),
                "candidate_path_hashes": {_SEALED: "a" * 64, _CREATED: None},
                "corrected_path_hashes": {_SEALED: "c" * 64, _CREATED: None},
                "amended_paths": [_CREATED],
            },
            id="created_none_none",
        ),
        pytest.param(
            {
                "paths": sorted([_SEALED, _CREATED]),
                "candidate_path_hashes": {_SEALED: "a" * 64, _CREATED: "e" * 64},
                "corrected_path_hashes": {_SEALED: "c" * 64, _CREATED: None},
                "amended_paths": [_CREATED],
            },
            id="amended_path_cannot_be_deleted",
        ),
    ],
)
def test_shape_refuses_none_on_both_sides_or_the_wrong_side(overrides) -> None:
    assert _shape(**overrides) == (
        None,
        "accepted_outcome_receipt_manager_correction_malformed",
    )


# ---------------------------------------------------------------------------
# Path aliases and planted links.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("header", ["b/src/./x.py", "b/src//x.py", "b/src/x.py/"])
def test_dot_and_empty_segments_are_refused(header: str) -> None:
    with pytest.raises(
        manager_correction_patch.ManagerCorrectionError, match="patch_path_invalid"
    ):
        manager_correction_patch._manager_correction_path(header)


def test_create_refuses_an_intermediate_directory_link(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "src").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")

    with pytest.raises(
        manager_correction_patch.ManagerCorrectionError, match="patch_path_invalid"
    ):
        manager_correction_patch.write_corrected_candidate(
            root,
            {
                "paths": ["src/new.py"],
                manager_correction_patch.CREATED_PATHS_KEY: ["src/new.py"],
            },
            {"src/new.py": "x\n"},
            {},
        )
    assert not (outside / "new.py").exists()


def test_delete_refuses_an_intermediate_directory_link(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "old.py").write_text("keep\n")
    try:
        (root / "src").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable here: {exc}")

    with pytest.raises(
        manager_correction_patch.ManagerCorrectionError, match="patch_path_invalid"
    ):
        manager_correction_patch.write_corrected_candidate(
            root,
            {
                "paths": ["src/old.py"],
                manager_correction_patch.DELETED_PATHS_KEY: ["src/old.py"],
            },
            {},
            {},
        )
    assert (outside / "old.py").read_text() == "keep\n"
