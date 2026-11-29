"""NF-2026-01041: file mode on a file added after the index was built.

Measured: right after an accept promoted a NEW file into canonical, file mode
for that path with window 526-545 answered ``found:false reason:not_found
exists_on_disk:false`` although the file existed.

Root cause (reproduced by ``test_window_on_the_target_of_a_new_file``): a
``path:START-END`` target was split into path + window only when the base path
was already indexed. For a file the index has not seen yet the window stayed
glued to the path, so ``_file_miss_fields`` probed ``<path>:526-545`` on disk,
found nothing, and answered not_found. The repo root and the target
normalisation (``./``, backslashes, in-repo absolute paths) were already right;
the START-END window being read as part of the path was the bug. Now the window
is split off whenever the suffixed spelling is not itself a file on disk, so
the miss check sees the real path and answers not_yet_indexed with the window.
"""

from pathlib import Path

import pytest

from aiworkhub import source_graph as sg
from aiworkhub import worker_ai_tools_mcp as wtm
from aiworkhub.repository_state import bootstrap_repository


LINES = [f"VALUE_{i:04d} = {i}" for i in range(1, 601)]
NEW = "pkg/new_file.py"


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "hosted"
    root.mkdir()
    bootstrap_repository(root, repo_name="hosted")
    (root / "pkg").mkdir()
    (root / "pkg" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    sg.build_index(root, incremental=False)
    # Added after the build: the index has no row for it.
    (root / NEW).write_bytes(("\n".join(LINES) + "\n").encode("utf-8"))
    return root


def _assert_new_file_answer(payload: dict) -> None:
    assert payload["found"] is False, payload
    assert payload["reason"] == "not_yet_indexed", payload
    assert payload["exists_on_disk"] is True, payload
    assert payload["source_preview_line_start"] == 526
    assert payload["source_preview_line_end"] == 545
    assert payload["source_preview"].splitlines() == LINES[525:545]


def test_window_on_the_target_of_a_new_file(repo: Path) -> None:
    """The measured failure: the window rode on the path and read as not_found."""

    _assert_new_file_answer(sg.file_query(repo, f"{NEW}:526-545", 64))


@pytest.mark.parametrize(
    "spelling", [NEW, f"./{NEW}", NEW.replace("/", "\\"), "absolute"],
)
def test_new_file_with_a_window_is_never_not_found(repo: Path, spelling: str) -> None:
    target = str(repo / NEW) if spelling == "absolute" else spelling
    _assert_new_file_answer(sg.file_query(repo, target, 64, line_range=(526, 545)))


def test_new_file_without_a_window_is_not_yet_indexed(repo: Path) -> None:
    payload = sg.file_query(repo, NEW, 64)
    assert payload["reason"] == "not_yet_indexed"
    assert payload["exists_on_disk"] is True


@pytest.mark.parametrize(
    "call",
    [
        lambda root: sg.file_query(root, "pkg/missing.py", 64, line_range=(526, 545)),
        lambda root: sg.file_query(root, "pkg/missing.py:526-545", 64),
        lambda root: sg.file_query(root, "pkg/missing.py", 64),
    ],
)
def test_truly_missing_path_is_still_not_found(repo: Path, call) -> None:
    payload = call(repo)
    assert payload["found"] is False
    assert payload["reason"] == "not_found"
    assert payload["exists_on_disk"] is False


def test_indexed_file_window_on_the_target_is_unchanged(repo: Path) -> None:
    payload = sg.file_query(repo, "pkg/old.py:1-1", 64)
    assert payload["contexts"][0]["source_preview"].splitlines() == ["OLD = 1"]


def test_worker_file_mode_on_a_new_file_is_never_not_found(repo: Path) -> None:
    ctx = wtm.WorkerToolContext(
        task_id="nf01041-task", runner="test", topic="nf01041",
        request_id="nf01041-request", repo=repo, authority_repo=repo,
        source_graph_targets=(NEW,), allowed_writes=(NEW,),
        session_topic="nf01041", audit_ledger_path=None,
        audit_hmac_key_path=None, rework_overlay_packet=None,
    )
    for target, query in ((NEW, "526-545"), (f"{NEW}:526-545", f"{NEW}:526-545")):
        reply = str(wtm.source_graph_query(
            ctx, mode="file", target=target, query=query,
            workflow_stage="implementation", compact_replay=False,
        ))
        assert "not_found" not in reply, reply[:3000]
        assert "VALUE_0526" in reply or "not_yet_indexed" in reply, reply[:3000]
