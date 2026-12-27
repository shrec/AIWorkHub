"""NF-2026-03221: a manager correction is edited in a copy and passed by path.

``patch_path`` stands in for ``patch`` (read once, byte-exact, before any
consumer), and ``aiworkhub_manager_correction_prepare`` opens an editable copy,
turns what was edited into ONE stored patch and discards the copy. Fixtures are
those of the NF-2026-02819 tests.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import host_validation_stage, manager_correction_patch as mcp_patch  # noqa: E402

# Reuse the NF-2026-02819 fixtures by path, whatever the test import mode is.
_FIXTURE_FILE = Path(__file__).with_name("test_manager_correction_prepare_nf02819.py")
_SPEC = importlib.util.spec_from_file_location("_nf02819_fixtures", _FIXTURE_FILE)
assert _SPEC is not None and _SPEC.loader is not None
_FX = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _FX
_SPEC.loader.exec_module(_FX)
frame = _FX.frame
_write = _FX._write
_REQUEST = _FX._REQUEST
_Refusal = mcp_patch.ManagerCorrectionError

_SEALED_A = b"one\nTWO\nthree\nfour\n"
_EXPECTED = {
    "src/a.py": b"zero\none\nTWO\nthree\nfour\nfive\n",
    "src/nonl.py": b"p\nQ",
    "src/crlf.py": b"a\r\nB\r\nc\r\n",
    "src/new.py": b"hello\n",
}
_CRLF_PATCH = "--- a/src/b.py\r\n+++ b/src/b.py\r\n@@ -2,1 +2,1 @@\r\n-y\r\n+Y\r\n"


def _resolve(repo: Path, **fields: Any) -> Any:
    return mcp_patch.resolve_patch_path(repo, {"finding_ids": [], "reason": "r", **fields})


def _refusal(repo: Path, **fields: Any) -> str:
    with pytest.raises(_Refusal) as caught:
        _resolve(repo, **fields)
    return str(caught.value)


# ---------------------------------------------------------------- patch_path


def test_a_crlf_patch_is_byte_identical_after_resolution(tmp_path: Path) -> None:
    _write(tmp_path / ".scratch" / "p.patch", _CRLF_PATCH.encode("utf-8"))
    digest = host_validation_stage.manager_correction_digest(_CRLF_PATCH)
    for root in (".scratch", ".aiworkhub/runtime"):
        _write(tmp_path / root / "q.patch", _CRLF_PATCH.encode("utf-8"))
        got = _resolve(tmp_path, patch_path=f"{root}/q.patch", patch_sha256=digest)
        assert got == {"patch": _CRLF_PATCH, "finding_ids": [], "reason": "r"}
        assert host_validation_stage.manager_correction_digest(got["patch"]) == digest


def test_a_correction_without_patch_path_is_returned_as_it_is(tmp_path: Path) -> None:
    typed = {"patch": "typed", "finding_ids": [], "reason": "r"}
    assert mcp_patch.resolve_patch_path(tmp_path, typed) is typed
    assert mcp_patch.resolve_patch_path(tmp_path, None) is None


@pytest.mark.parametrize(
    "raw",
    ["src/a.py", "/etc/passwd", ".scratch/../src/a.py", ".scratch\\..\\src\\a.py", "C:/x.patch",
     ".scratch/C:evil.patch", ".scratch//p.patch", ".scratch/./p.patch", "", 7],
)
def test_a_path_outside_the_two_roots_is_not_allowed(tmp_path: Path, raw: Any) -> None:
    _write(tmp_path / "src" / "a.py", "x\n")
    assert _refusal(tmp_path, patch_path=raw) == "patch_path_not_allowed"


def test_a_symlink_out_of_the_roots_is_not_allowed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    _write(outside / "p.patch", "--- a/x\n")
    (tmp_path / ".scratch").mkdir()
    try:
        os.symlink(outside / "p.patch", tmp_path / ".scratch" / "file.patch")
        os.symlink(outside, tmp_path / ".scratch" / "dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this platform or account cannot create symlinks")
    assert _refusal(tmp_path, patch_path=".scratch/file.patch") == "patch_path_not_allowed"
    assert _refusal(tmp_path, patch_path=".scratch/dir/p.patch") == "patch_path_not_allowed"


def test_a_missing_or_non_file_path_is_not_found(tmp_path: Path) -> None:
    (tmp_path / ".scratch" / "folder").mkdir(parents=True)
    assert _refusal(tmp_path, patch_path=".scratch/absent.patch") == "patch_path_not_found"
    assert _refusal(tmp_path, patch_path=".scratch/folder") == "patch_path_not_found"


def test_a_file_over_the_patch_limit_is_too_large(tmp_path: Path) -> None:
    limit = mcp_patch.MAX_MANAGER_CORRECTION_PATCH_BYTES
    _write(tmp_path / ".scratch" / "ok.patch", b"x" * limit)
    _write(tmp_path / ".scratch" / "big.patch", b"x" * (limit + 1))
    assert _resolve(tmp_path, patch_path=".scratch/ok.patch")["patch"] == "x" * limit
    assert _refusal(tmp_path, patch_path=".scratch/big.patch") == "patch_path_too_large:max_bytes=1048576"


def test_a_file_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    _write(tmp_path / ".scratch" / "bad.patch", b"--- a/x\n\xff\xfe\n")
    assert _refusal(tmp_path, patch_path=".scratch/bad.patch") == "patch_path_not_utf8"


def test_patch_and_patch_path_together_are_refused(tmp_path: Path) -> None:
    _write(tmp_path / ".scratch" / "p.patch", "--- a/x\n")
    assert _refusal(tmp_path, patch="typed", patch_path=".scratch/p.patch") == "patch_and_patch_path"


def test_a_patch_sha256_that_differs_from_the_file_is_refused(tmp_path: Path) -> None:
    _write(tmp_path / ".scratch" / "p.patch", "--- a/x\n")
    assert _refusal(tmp_path, patch_path=".scratch/p.patch", patch_sha256="0" * 64) == "patch_path_changed"


# ------------------------------------------------------- accept_preview wiring


def _preview(monkeypatch, repo: Path, manager_correction: Any) -> tuple[dict[str, Any], list[Any]]:
    from aiworkhub import core, host_job, process_launcher, server

    seen: list[Any] = []

    class _Manager:
        def accept_preview(self, request_id: str, task_id: str, **kwargs: Any) -> dict[str, Any]:
            seen.append(kwargs["manager_correction"])
            return {"ok": True, "blocked": False, "blockers": []}

    monkeypatch.setattr(process_launcher, "default_manager", lambda: _Manager())
    monkeypatch.setattr(core, "repo_root", lambda: repo)
    monkeypatch.setattr(host_job, "gate_refusal", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        server, "_request_id_for_tool", lambda request_id, task_id, **kwargs: (request_id, "request_id", None)
    )
    reply = server.aiworkhub_agent_accept_preview(
        request_id=_REQUEST, task_id="TASK-7", manager_correction=manager_correction
    )
    return reply, seen


def test_accept_preview_through_patch_path_answers_as_through_patch(tmp_path, monkeypatch) -> None:
    _write(tmp_path / ".scratch" / "p.patch", _CRLF_PATCH.encode("utf-8"))
    digest = host_validation_stage.manager_correction_digest(_CRLF_PATCH)
    typed = {"patch": _CRLF_PATCH, "finding_ids": [], "reason": "r"}
    by_path = {"patch_path": ".scratch/p.patch", "patch_sha256": digest, "finding_ids": [], "reason": "r"}
    reply_typed, seen_typed = _preview(monkeypatch, tmp_path, typed)
    reply_path, seen_path = _preview(monkeypatch, tmp_path, by_path)
    assert reply_path == reply_typed
    assert seen_path == seen_typed == [typed]


def test_accept_preview_names_a_patch_path_refusal_and_calls_nothing(tmp_path, monkeypatch) -> None:
    reply, seen = _preview(
        monkeypatch, tmp_path, {"patch_path": "src/a.py", "finding_ids": [], "reason": "r"}
    )
    assert reply == {
        "ok": False, "error": "patch_path_not_allowed", "request_id": _REQUEST, "task_id": "TASK-7",
    }
    assert seen == []


# ------------------------------------------------------------- the editable copy


@pytest.fixture()
def corr(frame, monkeypatch):
    """The NF-2026-02819 frame plus a CRLF, a no-final-newline and an untouched file."""
    _write(frame.repo_root / "src" / "c.py", b"m\nn\n")
    _write(frame.repo_root / "src" / "crlf.py", b"a\r\nb\r\n")
    _write(frame.repo_root / "src" / "nonl.py", b"p\nq")
    card: dict[str, Any] = {"allowed_writes": ["src/*.py"]}
    monkeypatch.setattr(mcp_patch, "sealed_frame", lambda repo, request_id, task_id: frame)
    monkeypatch.setattr(host_validation_stage, "task_card", lambda repo, task_id: card)

    def run(**kwargs: Any) -> dict[str, Any]:
        return mcp_patch.prepare_manager_correction(frame.repo_root, _REQUEST, task_id="TASK-7", **kwargs)

    parent = frame.repo_root / mcp_patch.CORRECTIONS_RELATIVE / _REQUEST
    return SimpleNamespace(run=run, card=card, frame=frame, parent=parent, tree=parent / "tree")


def _edit_copy(tree: Path) -> None:
    assert (tree / "src" / "a.py").read_bytes() == _SEALED_A  # the copy carries the sealed bytes
    for relative, data in _EXPECTED.items():
        _write(tree / relative, data)
    _write(tree / "src" / "__pycache__" / "new.cpython-312.pyc", b"\0cache")
    _write(tree / ".pytest_cache" / "v" / "cache" / "lastfailed", "{}")


def test_open_patch_discard_round_on_a_small_sealed_candidate(corr, tmp_path: Path) -> None:
    opened = corr.run(workspace="open")
    assert opened["ok"] is True and opened["reused"] is False
    assert opened["copy_path"] == f".aiworkhub/runtime/corrections/{_REQUEST}/tree"
    assert opened["source"] and opened["copied_files"]
    assert (corr.parent / "baseline.json").is_file()

    _edit_copy(corr.tree)
    reply = corr.run(workspace="patch")
    assert reply["ok"] is True and "patch" not in reply
    assert reply["paths"] == ["src/a.py", "src/crlf.py", "src/new.py", "src/nonl.py"]
    assert reply["created"] == ["src/new.py"]
    assert reply["paths_outside_candidate"] == ["src/crlf.py", "src/nonl.py"]  # a created file is not one
    assert reply["hunks"] >= 5
    stored = corr.frame.repo_root / reply["patch_path"]
    assert reply["patch_path"] == f".aiworkhub/runtime/corrections/{_REQUEST}/{reply['patch_sha256']}.patch"
    assert reply["patch_bytes"] == stored.stat().st_size
    patch = stored.read_bytes().decode("utf-8")
    assert reply["patch_sha256"] == host_validation_stage.manager_correction_digest(patch)
    assert "__pycache__" not in patch and ".pytest_cache" not in patch
    # Everything allowed by the card: the ready object has no amendment.
    assert reply["manager_correction"] == {
        "patch_path": reply["patch_path"], "patch_sha256": reply["patch_sha256"],
        "finding_ids": [], "reason": "",
    }
    # The ready object resolves to exactly the stored text.
    resolved = mcp_patch.resolve_patch_path(corr.frame.repo_root, reply["manager_correction"])
    assert resolved["patch"] == patch and "patch_path" not in resolved
    # Accept's own applier turns the patch into the edited bytes, CRLF and missing
    # final newline kept, an insertion before the first and after the last line.
    stage = tmp_path / "stage"
    for name in ("b.py", "c.py", "crlf.py", "nonl.py"):
        _write(stage / "src" / name, (corr.frame.repo_root / "src" / name).read_bytes())
    _write(stage / "src" / "a.py", _SEALED_A)
    changed = host_validation_stage.apply_correction_to_tree(
        stage, patch, candidate_root=corr.frame.sealed_root
    )
    assert sorted(changed) == sorted(_EXPECTED)
    for relative, data in _EXPECTED.items():
        assert (stage / relative).read_bytes() == data
    assert (stage / "src" / "c.py").read_bytes() == b"m\nn\n"

    again = corr.run(workspace="patch", include_patch=True)
    assert again["patch"] == patch and again["patch_sha256"] == reply["patch_sha256"]

    assert corr.run(workspace="discard") == {
        "schema_id": mcp_patch.CORRECTION_PREPARE_SCHEMA_ID, "request_id": _REQUEST,
        "ok": True, "discarded": True,
    }
    assert not corr.parent.exists()


def test_the_amendment_names_paths_outside_the_cards_allowed_writes(corr) -> None:
    # A created file must be inside allowed_writes; an existing canonical one needs an amendment.
    corr.card["allowed_writes"] = ["src/a.py", "src/new.py"]
    corr.run(workspace="open")
    _edit_copy(corr.tree)
    reply = corr.run(workspace="patch")
    assert reply["manager_correction"]["allowed_writes_amendment"] == ["src/crlf.py", "src/nonl.py"]
    corr.card["allowed_writes"] = ["src/a.py"]
    refused = corr.run(workspace="patch")
    assert refused["ok"] is False and refused["error"] == "path_outside_allowed_writes:src/new.py"


def test_a_second_open_keeps_the_edits(corr) -> None:
    first = corr.run(workspace="open")
    _edit_copy(corr.tree)
    second = corr.run(workspace="open")
    assert second["reused"] is True and second["copy_path"] == first["copy_path"]
    assert second["source"] == first["source"] and second["copied_files"] == first["copied_files"]
    assert (corr.tree / "src" / "a.py").read_bytes() == _EXPECTED["src/a.py"]
    assert (corr.tree / "src" / "new.py").is_file()


def test_a_deleted_file_is_refused_by_name(corr) -> None:
    corr.run(workspace="open")
    (corr.tree / "src" / "b.py").unlink()
    reply = corr.run(workspace="patch")
    assert reply["ok"] is False and reply["error"] == "deletion_not_supported:src/b.py"
    assert not list(corr.parent.glob("*.patch"))


def test_an_untouched_or_unopened_copy_has_nothing_to_patch(corr) -> None:
    assert corr.run(workspace="patch")["error"] == "workspace_not_open"
    corr.run(workspace="open")
    _write(corr.tree / "src" / "__pycache__" / "x.pyc", b"\0")
    assert corr.run(workspace="patch")["error"] == "workspace_unchanged"


def test_only_a_cache_file_added_is_no_patch(corr) -> None:
    corr.run(workspace="open")
    _write(corr.tree / ".pytest_cache" / "README", "cache")
    assert corr.run(workspace="patch")["error"] == "workspace_unchanged"


def test_discard_refuses_a_bad_id_and_touches_only_its_own_folder(corr) -> None:
    corr.run(workspace="open")
    sibling = corr.frame.repo_root / mcp_patch.CORRECTIONS_RELATIVE / "other-request"
    _write(sibling / "keep.txt", "keep")
    for bad in ("../" + _REQUEST, "a/b", "..", "", "x" * 129):
        reply = mcp_patch.prepare_manager_correction(corr.frame.repo_root, bad, workspace="discard")
        assert reply["ok"] is False and reply["error"] == "request_id_invalid"
    assert corr.tree.is_dir() and (sibling / "keep.txt").is_file()
    assert corr.run(workspace="discard")["discarded"] is True
    assert (sibling / "keep.txt").is_file()
    assert corr.run(workspace="discard")["discarded"] is False  # nothing left to remove


def test_an_unknown_workspace_mode_and_edits_with_a_workspace_are_refused(corr) -> None:
    assert corr.run(workspace="remove")["error"] == "workspace_invalid"
    edit = {"path": "src/b.py", "start": 2, "end": 2, "replacement": "Y\n"}
    assert corr.run(workspace="open", edits=[edit])["error"] == "edits_with_workspace"
    assert corr.run()["error"] == "edits_empty"  # no workspace and no edits: a named refusal


def test_an_old_sibling_copy_is_removed_on_open(corr) -> None:
    root = corr.frame.repo_root / mcp_patch.CORRECTIONS_RELATIVE
    old, fresh = root / "old-request", root / "fresh-request"
    for folder in (old, fresh):
        _write(folder / "baseline.json", "{}")
    stale = os.stat(old).st_mtime - mcp_patch.CORRECTION_WORKSPACE_MAX_AGE_SECONDS - 3600
    for path in (old / "baseline.json", old):
        os.utime(path, (stale, stale))
    opened = corr.run(workspace="open")
    assert opened["expired_removed"] == 1
    assert not old.exists() and fresh.is_dir() and corr.tree.is_dir()


def test_the_server_tool_opens_patches_and_returns_the_text_only_on_request(corr, monkeypatch) -> None:
    from aiworkhub import core, process_launcher, server

    class _Manager:
        def status(self, request_id: str) -> dict[str, Any]:
            return {"ok": True, "request_id": request_id, "task_id": "TASK-7"}

    monkeypatch.setattr(process_launcher, "default_manager", lambda: _Manager())
    monkeypatch.setattr(core, "repo_root", lambda: corr.frame.repo_root)
    assert server.aiworkhub_manager_correction_prepare(_REQUEST, workspace="open")["ok"] is True
    _write(corr.tree / "src" / "c.py", b"m\nN\n")
    plain = server.aiworkhub_manager_correction_prepare(_REQUEST, workspace="patch")
    full = server.aiworkhub_manager_correction_prepare(_REQUEST, workspace="patch", include_patch=True)
    assert "patch" not in plain and plain["paths"] == ["src/c.py"]
    assert full["patch"] == "--- a/src/c.py\n+++ b/src/c.py\n@@ -2,1 +2,1 @@\n-n\n+N\n"
    assert full["manager_correction"] == plain["manager_correction"]
    assert server.aiworkhub_manager_correction_prepare(_REQUEST, workspace="discard")["discarded"] is True
