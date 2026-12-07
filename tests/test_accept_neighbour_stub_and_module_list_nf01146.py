"""NF-2026-01146: accept neighbour selection for the three 0.13.26 release-cut misses.

Measured on fixture repositories that copy the shape of each commit named in the NeedFix.
The worker sandbox cannot read those commits (its worktree has no .git), so the before and
after text of each diff is written out below. Each test disables the one predicate under
test to pin the tier that dropped the file, then asserts the fixed selection.

* Case A (ef30f5cc, 881cf367): aiworkhub_task_reject_review changed its call to
  _automatic_validation_replay (new feedback_reason= keyword). The test that stubs the callee
  by name binds server. Missed by the reach tier: only the call site changed, not the callee's
  definition, so no changed name spelled the stub and no reach site existed. The file was then
  owned by the direct tier (it binds server, a hub module) and cut at DIRECT_IMPORTER_CAP.
  Fixed by call_site_names, which adds the callee whose call-site argument list changed, and by
  the reach tier taking direct hits that name a change, so the direct cap no longer decides them.
* Case B (e997c208): quality_evidence.evaluate_behavioral_gate gained a call to
  validation_role_parts(role). A test that binds process_launcher stubs
  normalize_behavioral_contract by string name. Missed by the reach tier: the stubbed name is
  neither redefined nor a changed call site; it is the same-module callee of the changed
  evaluate_behavioral_gate, so no changed name spelled it. Fixed by call_site_names' rule for
  same-module callers and callees of a changed definition.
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

import pytest

from aiworkhub import accept_neighbour_direct as direct
from aiworkhub import accept_neighbour_tests as neighbours

SERVER = "src/aiworkhub/server.py"
QUALITY = "src/aiworkhub/quality_evidence.py"
LAUNCHER = "src/aiworkhub/process_launcher.py"
PROVISIONING = "src/aiworkhub/worker_runtime_provisioning.py"
WORKER_WORKSPACE = "src/aiworkhub/worker_workspace.py"
TEST_A = "tests/test_validation_env_replay_recover_nf02253.py"
TEST_B = "tests/test_gate_stub_by_name_nf01146.py"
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

QUALITY_BEFORE = (
    "def normalize_behavioral_contract(work_kind, commands, roles):\n"
    "    return work_kind, list(commands)\n"
    "\n"
    "\n"
    "def evaluate_behavioral_gate(work_kind, commands, roles):\n"
    "    contract = normalize_behavioral_contract(work_kind, commands, roles)\n"
    "    return {'contract': contract}\n"
)
QUALITY_AFTER = (
    "def validation_role_parts(role):\n"
    "    return str(role).split('.')\n"
    "\n"
    "\n"
    "def normalize_behavioral_contract(work_kind, commands, roles):\n"
    "    return work_kind, list(commands)\n"
    "\n"
    "\n"
    "def evaluate_behavioral_gate(work_kind, commands, roles):\n"
    "    contract = normalize_behavioral_contract(work_kind, commands, roles)\n"
    "    return {'contract': contract, 'parts': [validation_role_parts(r) for r in roles]}\n"
)
LAUNCHER_TEXT = (
    "from .quality_evidence import normalize_behavioral_contract\n"
    "\n"
    "\n"
    "def launch():\n"
    "    return normalize_behavioral_contract('code', [], [])\n"
)
TEST_B_TEXT = (
    "from aiworkhub import process_launcher\n"
    "\n"
    "\n"
    "def test_gate_stub_by_name(monkeypatch):\n"
    "    monkeypatch.setattr(process_launcher, 'normalize_behavioral_contract',"
    " lambda *_a: ('code', []))\n"
    "    assert process_launcher.launch() == ('code', [])\n"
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


@pytest.fixture
def structural_lanes_off(monkeypatch):
    """No recorded impact map and no testmap: only the tiers under test decide."""
    monkeypatch.setattr(neighbours, "_impact_lane", lambda *_a, **_k: (None, "fixture"))
    monkeypatch.setattr(
        neighbours,
        "_select",
        lambda *_a, **_k: neighbours._empty(
            "fixture: no testmap", neighbours.DEFAULT_NEIGHBOUR_LIMIT
        ),
    )


def test_case_a_callee_with_changed_call_site_is_reached(tmp_path, structural_lanes_off):
    selection = _selection(
        tmp_path,
        {SERVER: SERVER_BEFORE, TEST_A: TEST_A_TEXT},
        {SERVER: SERVER_AFTER},
    )
    # NF-2026-02540: the stub site lies inside the test node, so the node id is appended.
    node = f"{TEST_A}::test_reject_review_replays_validation"
    assert node in selection.tests
    assert node in selection.reach


def test_case_a_measured_miss_without_call_site_names(tmp_path, monkeypatch, structural_lanes_off):
    # Without the call-site rule the reach tier finds no site, so the direct tier keeps the file
    # only while DIRECT_IMPORTER_CAP has room. Both steps are pinned here.
    monkeypatch.setattr(direct, "call_site_names", lambda *_a: frozenset())
    before = {SERVER: SERVER_BEFORE, TEST_A: TEST_A_TEXT}
    selection = _selection(tmp_path, before, {SERVER: SERVER_AFTER})
    assert TEST_A not in selection.reach
    assert TEST_A in selection.direct
    monkeypatch.setattr(direct, "DIRECT_IMPORTER_CAP", 0)
    selection = _selection(tmp_path, before, {SERVER: SERVER_AFTER})
    assert TEST_A not in selection.tests


def test_case_b_same_module_callee_of_changed_gate_is_reached(tmp_path, structural_lanes_off):
    selection = _selection(
        tmp_path,
        {QUALITY: QUALITY_BEFORE, LAUNCHER: LAUNCHER_TEXT, TEST_B: TEST_B_TEXT},
        {QUALITY: QUALITY_AFTER},
    )
    assert f"{TEST_B}::test_gate_stub_by_name" in selection.reach  # NF-2026-02540: node level


def test_case_b_measured_miss_without_caller_callee_names(
    tmp_path, monkeypatch, structural_lanes_off
):
    monkeypatch.setattr(direct, "call_site_names", lambda *_a: frozenset())
    selection = _selection(
        tmp_path,
        {QUALITY: QUALITY_BEFORE, LAUNCHER: LAUNCHER_TEXT, TEST_B: TEST_B_TEXT},
        {QUALITY: QUALITY_AFTER},
    )
    assert TEST_B not in selection.tests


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


def test_call_site_names_ignore_attribute_calls_on_objects():
    """NF-2026-01146 (over-selection): call_site_names keeps only module-bound callees.

    Tier: the call-site rule in accept_neighbour_direct (reach tier input). A changed def that adds
    ``items.append(x)`` and ``json.dumps(y)`` must not add ``append`` or ``dumps`` to the reach
    names, since those match every object's method and would fill REACH_CAP. The same-module
    callee ``helper`` whose argument list changed still counts.
    """
    old = (
        "import json\n\n\ndef helper(a, flag=False):\n    return a\n\n\n"
        "def target(items, x, y):\n    return helper(x)\n"
    )
    new = (
        "import json\n\n\ndef helper(a, flag=False):\n    return a\n\n\n"
        "def target(items, x, y):\n    items.append(x)\n    json.dumps(y)\n"
        "    return helper(x, flag=True)\n"
    )
    names, problem = direct.changed_symbols(old, new)
    assert problem == ""
    assert "append" not in names and "dumps" not in names
    assert "helper" in names
