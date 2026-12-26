"""NF-2026-02819: aiworkhub_manager_correction_prepare builds the correction patch.

Line-range edits read from the sealed candidate frame (sealed worktree for a
candidate-changed path, canonical otherwise) compose into ONE unified diff that
accept's own applier reproduces byte-exactly; ``run_validation`` dry-runs the
card's rows on an isolated copy that is gone afterwards.
"""

from __future__ import annotations

import hashlib
import inspect
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    host_validation_stage,
    manager_correction_patch as mcp_patch,
    mcp_tool_metadata,
    source_graph_diff,
)

_REQUEST = "9c3b154f9a4a48c6bcde738d47e477ce"
_TOOL = "aiworkhub_manager_correction_prepare"


def _write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _digest(root: Path) -> str:
    """Every file under ``root`` except git and runtime state, as one sha256."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if relative.startswith((".git", ".aiworkhub")) or not path.is_file():
            continue
        digest.update(relative.encode("utf-8") + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


@pytest.fixture()
def frame(tmp_path: Path) -> mcp_patch.SealedFrame:
    """Canonical repo plus a sparse sealed worktree that changed ``src/a.py`` only.

    The repo is not a git checkout, so a dry run lists it with the named walk.
    """
    repo = tmp_path / "repo"
    _write(repo / "src" / "a.py", "one\ntwo\nthree\n")
    _write(repo / "src" / "b.py", "x\ny\nz\n")
    _write(repo / "src" / "__pycache__" / "a.cpython-312.pyc", b"\0cache")
    sealed = tmp_path / "sealed"
    _write(sealed / "src" / "a.py", "one\nTWO\nthree\nfour\n")
    return mcp_patch.SealedFrame(repo, sealed, frozenset({"src/a.py"}))


def _accept_reader(frame: mcp_patch.SealedFrame):
    """Accept's preimage rule: sealed bytes for a candidate path, canonical otherwise."""

    def _read(relative: str) -> str:
        root = frame.sealed_root if relative in frame.changed else frame.repo_root
        return (root / relative).read_bytes().decode("utf-8").replace("\r\n", "\n")

    return _read


def test_two_edits_in_two_files_compose_one_diff_accept_applies_byte_exactly(frame) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 2, "end": 2, "replacement": "two-fixed\n",
         "expected_first_line": "TWO", "expected_last_line": "TWO"},
        {"path": "src/b.py", "start": 3, "end": 3, "replacement": "zed\n",
         "expected_first_line": "z"},
    ])
    patch = prepared["patch"]
    assert prepared["patch_sha256"] == host_validation_stage.manager_correction_digest(patch)
    assert patch.count("--- a/") == 2 and patch.count("+++ b/") == 2
    assert prepared["paths"] == ["src/a.py", "src/b.py"]
    assert prepared["created"] == [] and prepared["deleted"] == []
    assert prepared["paths_outside_candidate"] == ["src/b.py"]
    # The applier accept's validate step runs, reading accept's frame.
    texts = mcp_patch.corrected_candidate_changes(
        patch, _accept_reader(frame), read_created=lambda relative: ""
    ).texts
    assert texts == {"src/a.py": "one\ntwo-fixed\nthree\nfour\n", "src/b.py": "x\ny\nzed\n"}


def test_several_edits_in_one_file_insert_delete_and_replace(frame) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 4, "end": 4, "replacement": ""},
        {"path": "src/a.py", "start": 1, "end": 1, "replacement": "zero\none\n"},
        {"path": "src/a.py", "start": 2, "end": 3, "replacement": "middle\n"},
    ])
    texts = mcp_patch.corrected_candidate_texts(prepared["patch"], _accept_reader(frame))
    assert texts == {"src/a.py": "zero\none\nmiddle\n"}


def test_the_patch_applies_to_a_stage_tree_byte_exactly(frame, tmp_path: Path) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 3, "end": 3, "replacement": "THREE\n"},
    ])
    tree = tmp_path / "tree"
    _write(tree / "src" / "a.py", (frame.sealed_root / "src" / "a.py").read_bytes())
    _write(tree / "src" / "b.py", (frame.repo_root / "src" / "b.py").read_bytes())
    changed = host_validation_stage.apply_correction_to_tree(
        tree, prepared["patch"], candidate_root=frame.sealed_root
    )
    assert changed == ["src/a.py"]
    assert (tree / "src" / "a.py").read_bytes() == b"one\nTWO\nTHREE\nfour\n"


@pytest.mark.parametrize(
    ("edits", "reason"),
    [
        ([{"path": "src/a.py", "start": 4, "end": 5, "replacement": "x\n"}],
         "edit_range_out_of_bounds:src/a.py:4-5:lines=4"),
        ([{"path": "src/a.py", "start": 0, "end": 1, "replacement": "x\n"}],
         "edit_range_out_of_bounds:src/a.py:0-1:lines=4"),
        ([{"path": "src/a.py", "start": 2, "end": 2, "replacement": "x\n",
           "expected_first_line": "two"}],
         "edit_expected_first_line_mismatch:src/a.py:2"),
        ([{"path": "src/a.py", "start": 1, "end": 2, "replacement": "x\n",
           "expected_last_line": "three"}],
         "edit_expected_last_line_mismatch:src/a.py:2"),
        ([{"path": "src/a.py", "start": 1, "end": 2, "replacement": "x\n"},
          {"path": "src/a.py", "start": 2, "end": 3, "replacement": "y\n"}],
         "edits_overlap:src/a.py:1-2:2-3"),
        ([{"path": "src/a.py", "start": 2, "end": 2, "replacement": "TWO\n"}],
         "patch_changes_nothing:src/a.py"),
        ([{"path": "src/missing.py", "start": 1, "end": 1, "replacement": "x\n"}],
         "patch_target_missing:src/missing.py"),
        ([{"path": "../escape.py", "start": 1, "end": 1, "replacement": "x\n"}],
         "patch_path_invalid"),
        ([], "edits_empty"),
        ([{"path": "src/a.py", "start": 1, "end": 1, "replacement": "x", "fuzz": 1}],
         "edit_unknown_field:0:fuzz"),
    ],
)
def test_bad_edits_are_refused_by_name_and_nothing_is_written(frame, edits, reason) -> None:
    before = (_digest(frame.repo_root), _digest(frame.sealed_root))
    with pytest.raises(mcp_patch.ManagerCorrectionError) as refused:
        mcp_patch.build_correction_patch(frame, edits)
    assert str(refused.value) == reason
    assert (_digest(frame.repo_root), _digest(frame.sealed_root)) == before


def test_unchanged_path_anchors_on_canonical_and_changed_path_on_sealed(frame) -> None:
    sealed_edit = {"path": "src/a.py", "start": 2, "end": 2, "replacement": "2\n",
                   "expected_first_line": "TWO"}
    assert mcp_patch.build_correction_patch(frame, [sealed_edit])["paths"] == ["src/a.py"]
    # The same path read as NOT candidate-changed anchors on canonical's "two".
    canonical_frame = frame._replace(changed=frozenset())
    with pytest.raises(mcp_patch.ManagerCorrectionError, match="first_line_mismatch"):
        mcp_patch.build_correction_patch(canonical_frame, [sealed_edit])
    prepared = mcp_patch.build_correction_patch(
        canonical_frame, [{**sealed_edit, "expected_first_line": "two"}]
    )
    texts = mcp_patch.corrected_candidate_texts(
        prepared["patch"], _accept_reader(canonical_frame)
    )
    assert texts == {"src/a.py": "one\n2\nthree\n"}


def test_crlf_target_is_matched_lf_normalised_like_accept(frame) -> None:
    _write(frame.repo_root / "src" / "crlf.py", b"a\r\nb\r\nc\r\n")
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/crlf.py", "start": 2, "end": 2, "replacement": "B\r\n",
         "expected_first_line": "b"},
    ])
    texts = mcp_patch.corrected_candidate_texts(prepared["patch"], _accept_reader(frame))
    assert texts == {"src/crlf.py": "a\nB\nc\n"}
    _write(frame.repo_root / "src" / "mixed.py", b"a\r\nb\nc\r\n")
    with pytest.raises(mcp_patch.ManagerCorrectionError, match="line_endings_mixed"):
        mcp_patch.build_correction_patch(
            frame, [{"path": "src/mixed.py", "start": 1, "end": 1, "replacement": "A\n"}]
        )


def test_a_created_file_is_a_dev_null_entry_inside_allowed_writes(frame) -> None:
    edit = {"path": "tests/test_new.py", "start": 0, "end": 0, "replacement": "def test():\n    pass"}
    prepared = mcp_patch.build_correction_patch(frame, [edit], allowed_writes=["tests/*.py"])
    assert prepared["created"] == ["tests/test_new.py"]
    assert prepared["paths_outside_candidate"] == []
    assert prepared["patch"].startswith("--- /dev/null\n+++ b/tests/test_new.py\n@@ -0,0 +1,2 @@\n")
    changes = mcp_patch.corrected_candidate_changes(
        prepared["patch"], _accept_reader(frame), read_created=lambda relative: ""
    )
    assert changes.texts == {"tests/test_new.py": "def test():\n    pass\n"}
    with pytest.raises(mcp_patch.ManagerCorrectionError, match="path_outside_allowed_writes"):
        mcp_patch.build_correction_patch(frame, [edit], allowed_writes=["src/*.py"])


def _commands() -> list[str]:
    return [
        "python -m pytest -q tests/test_ok.py",
        "python -m pytest -q tests/test_bad.py",
    ]


def test_dry_run_reports_each_row_and_leaves_no_copy_and_no_write(frame) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 2, "end": 2, "replacement": "two-fixed\n"},
    ])
    before = (_digest(frame.repo_root), _digest(frame.sealed_root))
    seen: list[Path] = []

    def runner(argv, cwd) -> dict[str, Any]:
        tree = Path(cwd)
        seen.append(tree)
        assert (tree / "src" / "a.py").read_text(encoding="utf-8") == "one\ntwo-fixed\nthree\nfour\n"
        assert (tree / "src" / "b.py").read_text(encoding="utf-8") == "x\ny\nz\n"
        assert not (tree / "src" / "__pycache__").exists()
        passed = argv[-1].endswith("test_ok.py")
        return {"returncode": 0 if passed else 1, "stdout_tail": "out", "stderr_tail": "",
                "failed_tests": [] if passed else ["FAILED tests/test_bad.py::test_x"]}

    result = mcp_patch.dry_run_correction(
        frame, _REQUEST, prepared["patch"], prepared["patch_sha256"],
        commands=_commands(), runner=runner,
    )
    assert result["source"] == "canonical_plus_sealed_overlay"
    assert result["listing"] == "walk" and result["copied_files"] == 2
    assert [row["passed"] for row in result["rows"]] == [True, False]
    assert result["rows"][1]["failed_tests"] == ["FAILED tests/test_bad.py::test_x"]
    assert result["ok"] is False and result["passed"] == 1 and result["failed"] == 1
    expected_copy = (
        frame.repo_root / mcp_patch.CORRECTION_DRY_RUNS_RELATIVE / _REQUEST
        / prepared["patch_sha256"]
    )
    assert seen and all(path == expected_copy / "tree" for path in seen)
    assert result["copy_removed"] is True and not expected_copy.exists()
    assert not expected_copy.parent.exists()
    assert (_digest(frame.repo_root), _digest(frame.sealed_root)) == before


def test_dry_run_survives_a_concurrent_run_removing_the_shared_parent(frame, monkeypatch) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 2, "end": 2, "replacement": "two-fixed\n"},
    ])
    real_mkdir = Path.mkdir
    raced: list[Path] = []

    def racing_mkdir(self, *args, **kwargs):
        # Another dry run's finally rmdirs the empty shared parent just before the claim.
        if self.name == prepared["patch_sha256"] and not raced:
            raced.append(self)
            self.parent.rmdir()
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    result = mcp_patch.dry_run_correction(
        frame, _REQUEST, prepared["patch"], prepared["patch_sha256"],
        commands=["python -m pytest -q tests/test_ok.py"],
        runner=lambda argv, cwd: {"returncode": 0, "stdout_tail": "", "stderr_tail": "",
                                  "failed_tests": []},
    )
    assert raced, "the race was not simulated"
    assert result["ok"] is True and result["passed"] == 1, result
    assert result["copy_removed"] is True


def test_dry_run_without_declared_rows_is_not_a_pass(frame) -> None:
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/b.py", "start": 1, "end": 1, "replacement": "X\n"},
    ])
    result = mcp_patch.dry_run_correction(
        frame, _REQUEST, prepared["patch"], prepared["patch_sha256"], commands=[],
    )
    assert result == {"ok": False, "error": "validation_rows_absent", "rows": []}


def test_prepare_returns_the_patch_and_the_dry_run(frame, monkeypatch) -> None:
    monkeypatch.setattr(mcp_patch, "sealed_frame", lambda repo, request_id, task_id: frame)
    card = {"allowed_writes": ["src/*.py"], "validation": _commands()[:1]}
    monkeypatch.setattr(host_validation_stage, "task_card", lambda repo, task_id: card)
    edits = [{"path": "src/a.py", "start": 2, "end": 2, "replacement": "two-fixed\n"}]
    reply = mcp_patch.prepare_manager_correction(
        frame.repo_root, _REQUEST, edits, run_validation=True, task_id="TASK-1",
        runner=lambda argv, cwd: {"returncode": 0},
    )
    assert reply["ok"] is True and reply["paths"] == ["src/a.py"]
    assert reply["patch_sha256"] == host_validation_stage.manager_correction_digest(reply["patch"])
    assert reply["validation"]["ok"] is True
    assert [row["passed"] for row in reply["validation"]["rows"]] == [True]
    refused = mcp_patch.prepare_manager_correction(frame.repo_root, _REQUEST, edits, task_id="")
    assert refused["ok"] is False and refused["error"] == "task_id_unknown"


def test_dry_run_copies_a_ready_host_stage_tree_and_never_writes_it(
    frame, tmp_path: Path, monkeypatch
) -> None:
    host = tmp_path / "host_tree"
    _write(host / "src" / "a.py", (frame.sealed_root / "src" / "a.py").read_bytes())
    _write(host / "src" / "b.py", "x\ny\nz\n")
    _write(host / "src" / "only_in_host.py", "h\n")
    monkeypatch.setattr(
        host_validation_stage, "candidate_tree",
        lambda repo, request_id: {"ready": True, "path": str(host)},
    )
    prepared = mcp_patch.build_correction_patch(frame, [
        {"path": "src/a.py", "start": 4, "end": 4, "replacement": "FOUR\n"},
    ])
    before = (_digest(host), _digest(frame.repo_root), _digest(frame.sealed_root))

    def runner(argv, cwd) -> dict[str, Any]:
        tree = Path(cwd)
        assert (tree / "src" / "only_in_host.py").is_file()
        assert (tree / "src" / "a.py").read_bytes() == b"one\nTWO\nthree\nFOUR\n"
        return {"returncode": 0}

    result = mcp_patch.dry_run_correction(
        frame, _REQUEST, prepared["patch"], prepared["patch_sha256"],
        commands=_commands()[:1], runner=runner,
    )
    assert result["source"] == "host_stage_tree" and result["ok"] is True
    assert result["copy_removed"] is True
    assert (_digest(host), _digest(frame.repo_root), _digest(frame.sealed_root)) == before


def test_tool_is_manager_callable_with_an_approval_class_and_a_confirm_gate() -> None:
    from aiworkhub import server

    entry = mcp_tool_metadata.MCP_TOOL_PROFILES[_TOOL]
    assert entry == {mcp_tool_metadata.MCP_PROFILE_MANAGER: mcp_tool_metadata.MCP_VISIBILITY_CALLABLE}
    assert mcp_tool_metadata.TOOL_APPROVAL_CLASS[_TOOL] == "security_sensitive_change"
    function = getattr(server, _TOOL)
    assert list(inspect.signature(function).parameters) == [
        "request_id", "edits", "run_validation", "confirm", "workspace", "include_patch",
    ]
    reply = function(_REQUEST, [], run_validation=True)
    assert reply == {"ok": False, "request_id": _REQUEST, "error": "dry_run_requires_confirm"}


def test_server_wrapper_resolves_the_task_and_returns_the_patch(frame, monkeypatch) -> None:
    from aiworkhub import core, process_launcher, server

    class _Manager:
        def status(self, request_id: str) -> dict[str, Any]:
            return {"ok": True, "request_id": request_id, "task_id": "TASK-7"}

    seen: dict[str, str] = {}

    def _frame(repo, request_id, task_id):
        seen["task_id"] = task_id
        return frame

    monkeypatch.setattr(process_launcher, "default_manager", lambda: _Manager())
    monkeypatch.setattr(core, "repo_root", lambda: frame.repo_root)
    monkeypatch.setattr(mcp_patch, "sealed_frame", _frame)
    monkeypatch.setattr(
        host_validation_stage, "task_card", lambda repo, task_id: {"allowed_writes": ["src/*.py"]}
    )
    reply = server.aiworkhub_manager_correction_prepare(
        _REQUEST, [{"path": "src/b.py", "start": 2, "end": 2, "replacement": "Y\n"}]
    )
    assert seen == {"task_id": "TASK-7"}
    assert reply["ok"] is True and reply["paths"] == ["src/b.py"]
    assert reply["patch"] == "--- a/src/b.py\n+++ b/src/b.py\n@@ -2,1 +2,1 @@\n-y\n+Y\n"
    assert reply["patch_sha256"] == host_validation_stage.manager_correction_digest(reply["patch"])


def test_source_graph_diff_lists_a_created_file_with_its_hunks(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    _write(tmp_path / "old" / "kept.py", "same\n")
    _write(tmp_path / "new" / "kept.py", "same\n")
    _write(tmp_path / "new" / "pkg" / "created.py", "hello\nworld\n")
    page = source_graph_diff.diff_directories(tmp_path, "old", "new")
    rows = {row["path"]: row for row in page["files"]}
    assert list(rows) == ["pkg/created.py"]
    assert rows["pkg/created.py"]["status"] == "added"
    hunks = [hunk for hunk in page["hunks"] if hunk["path"] == "pkg/created.py"]
    assert hunks and hunks[0]["header"].startswith("@@ -0,0 +1,2 @@")
    assert "+hello\n" in hunks[0]["text"] and "+world\n" in hunks[0]["text"]
