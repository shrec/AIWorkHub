"""NF-2026-01146: accept neighbour selection for the 0.13.26 release-cut misses.

Measured on fixture repositories that copy the shape of each commit named in the NeedFix.
The worker sandbox cannot read those commits (its worktree has no .git), so the before and
after text of each diff is written out below.

* Case A (ef30f5cc, 881cf367): aiworkhub_task_reject_review changed its call to
  _automatic_validation_replay (new feedback_reason= keyword). The test that stubs the callee
  by name binds server, so the direct tier runs it whole while DIRECT_IMPORTER_CAP has room.
* Case C (4b53962f, e667bcdc): worker_runtime_provisioning.py and validation_row_env.py were added.
  Their importers, worker_workspace.py and validation_runner.py, load them lazily and are not
  changed. tests/test_worker_workspace.py copies module file names as literals and was not
  selected. Missed by the referencing tier: its stems were the changed modules only. Fixed by
  _added_importer_stems, which adds the importers of an added module to those stems.

Limits: the selector sees import statements in any scope (ast.Import and ast.ImportFrom). A
module loaded by string through __import__ or importlib is not seen; that is a known ceiling.
Host-only skips: a selected neighbour that every row skipped is named as skipped_neighbours and
is never counted in passed_neighbours.
"""

from __future__ import annotations

from pathlib import Path

from aiworkhub import accept_neighbour_direct as direct
from aiworkhub import accept_neighbour_tests as neighbours

SERVER = "src/aiworkhub/server.py"
PROVISIONING = "src/aiworkhub/worker_runtime_provisioning.py"
WORKER_WORKSPACE = "src/aiworkhub/worker_workspace.py"
TEST_A = "tests/test_validation_env_replay_recover_nf02253.py"
TEST_C = "tests/test_worker_workspace.py"
HOST_ONLY = "tests/test_host_only_nf01146.py"

SERVER_BEFORE = (
    "def _automatic_validation_replay(*_args, **_kwargs):\n"
    "    return {}\n"
    "\n"
    "\n"
    "def aiworkhub_task_reject_review(task_id, reason):\n"
    "    return _automatic_validation_replay(task_id)\n"
)
SERVER_AFTER = SERVER_BEFORE.replace(
    "_automatic_validation_replay(task_id)",
    "_automatic_validation_replay(task_id, feedback_reason=reason)",
)
TEST_A_TEXT = (  # stubs the callee only: it never names the changed reject_review function
    "from aiworkhub import server\n"
    "\n"
    "\n"
    "def test_reject_review_replays_validation(monkeypatch):\n"
    "    monkeypatch.setattr(server, '_automatic_validation_replay', lambda *_a, **_k: {})\n"
)

# The importer loads the added module lazily, so it is unchanged and the root tree is valid.
WORKER_WORKSPACE_TEXT = (
    "def load():\n"
    "    from . import worker_runtime_provisioning\n"
    "    return worker_runtime_provisioning.VALUE\n"
)
TEST_C_TEXT = (
    "_MODULES = (\n"
    "    'worker_workspace.py',\n"
    "    'validation_runner.py',\n"
    ")\n"
    "\n"
    "\n"
    "def test_commit_package_names():\n"
    "    assert _MODULES\n"
)


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _trees(tmp_path: Path, before: dict[str, str], after: dict[str, str]) -> tuple[Path, Path]:
    """The root tree (``before``) and the candidate tree (``before`` with ``after`` applied)."""
    root = tmp_path / "root"
    candidate = tmp_path / "candidate"
    for relative, text in before.items():
        _write(root, relative, text)
    for relative, text in {**before, **after}.items():
        _write(candidate, relative, text)
    return root, candidate


def _selection(tmp_path: Path, before: dict[str, str], after: dict[str, str]):
    root, candidate = _trees(tmp_path, before, after)
    return neighbours.select_neighbour_tests(root, list(after), [], candidate_root=candidate)


def test_case_a_the_stubbing_test_runs_as_a_direct_importer(tmp_path, monkeypatch):
    # It binds server, so the direct tier selects it whole while DIRECT_IMPORTER_CAP has
    # room. Both steps are pinned here.
    before = {SERVER: SERVER_BEFORE, TEST_A: TEST_A_TEXT}
    selection = _selection(tmp_path / "a", before, {SERVER: SERVER_AFTER})
    assert TEST_A in selection.direct
    assert TEST_A in selection.tests
    monkeypatch.setattr(direct, "DIRECT_IMPORTER_CAP", 0)
    selection = _selection(tmp_path / "b", before, {SERVER: SERVER_AFTER})
    assert TEST_A not in selection.tests


def test_case_c_importer_of_added_module_is_referencing(tmp_path):
    root, candidate = _trees(
        tmp_path,
        {WORKER_WORKSPACE: WORKER_WORKSPACE_TEXT, TEST_C: TEST_C_TEXT},
        {PROVISIONING: "VALUE = 1\n"},
    )
    selection = neighbours.NeighbourSelection(tests=(), reason="", limit=12)
    result = neighbours._with_referencing(
        root, selection, [PROVISIONING], [], candidate_root=candidate
    )
    assert TEST_C in result.referencing


def test_case_c_measured_miss_without_importer_stems(tmp_path, monkeypatch):
    monkeypatch.setattr(neighbours, "_added_importer_stems", lambda *_a, **_k: set())
    root, candidate = _trees(
        tmp_path,
        {WORKER_WORKSPACE: WORKER_WORKSPACE_TEXT, TEST_C: TEST_C_TEXT},
        {PROVISIONING: "VALUE = 1\n"},
    )
    selection = neighbours.NeighbourSelection(tests=(), reason="", limit=12)
    result = neighbours._with_referencing(
        root, selection, [PROVISIONING], [], candidate_root=candidate
    )
    assert TEST_C not in result.referencing


def test_host_only_skipped_neighbour_is_named_not_passed():
    """NF-2026-01146 (c): an unchanged neighbour every row skipped for a host-only reason is named.

    Tier: the skip rule in _record_unexecuted, applied after the selection (no selection miss).
    The lane prints ``SKIPPED [n] <path>:<line>: requires host AppContainer`` for such a file,
    so it lands in skipped_neighbours and is never counted in passed_neighbours.
    """
    selection = neighbours.NeighbourSelection(tests=(HOST_ONLY,), reason="", limit=12)
    host = {
        "stdout_tail": f"SKIPPED [3] {HOST_ONLY}:6: requires host AppContainer\n",
        "pytest_outcomes": {"passed": 0, "failed": 0, "skipped": 3},
    }
    evidence = neighbours._record_unexecuted({}, selection, [host], None)
    assert [row["test"] for row in evidence["skipped_neighbours"]] == [HOST_ONLY]
    assert evidence["passed_neighbours"] == []


def test_platform_skip_of_unchanged_neighbour_keeps_todays_reading():
    """NF-2026-01146 (c): a platform skip ("requires Windows") is not a host-only skip.

    Tier: the skip rule in _record_unexecuted. The unchanged file is neither named in
    skipped_neighbours nor held out of passed_neighbours, so today's reading stands.
    """
    selection = neighbours.NeighbourSelection(tests=(HOST_ONLY,), reason="", limit=12)
    windows = {
        "stdout_tail": f"SKIPPED [3] {HOST_ONLY}:6: requires Windows\n",
        "pytest_outcomes": {"passed": 0, "failed": 0, "skipped": 3},
    }
    evidence = neighbours._record_unexecuted({}, selection, [windows], None)
    assert "skipped_neighbours" not in evidence
    assert "passed_neighbours" not in evidence
