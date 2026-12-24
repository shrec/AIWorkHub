"""NF-2026-02667: a high-risk accept reuses per-test finalization verdicts.

Measured on needfix-NF-2026-02669 / 02661: every high-risk accept declines deferral
and runs the NF-2026-02582 partial plan inline, which re-ran 267/267 and 259/259 of a
structural, ``file_fallback`` selection. The plan now names why each test re-ran
(``rerun_reasons``); the referencing and reach tiers re-run only when their closure or
their own text touches a changed path, and a node id whose file the record ran whole
is proven by it. Native git is never needed: ``worker_workspace._run`` answers the two
git shapes from canned data, and the pytest runner is a stand-in.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import auto_accept_lane, completion_inbox, process_launcher, quality_evidence
from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub import process_launcher_validation as launcher_validation
from aiworkhub import quality_reviewer

_REQUEST = "req-02667"
_CANDIDATE = ("src/pkg/cand.py",)
_FIN = "a" * 40
_ACC = "b" * 40
_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}

_RANKED = "tests/test_ranked.py"
_DIRECT = "tests/test_direct.py"
_INVARIANT = "tests/test_inv.py"
_REF_QUIET = "tests/test_ref_quiet.py"
_REF_IMPORTS = "tests/test_ref_imports.py"
_REF_NAMES = "tests/test_ref_names.py"
_REF_WALKS = "tests/test_ref_walks.py"
_REACH = "tests/test_reach.py::test_x"
_CHANGED = "src/pkg/other.py"

_FILES = {
    "pyproject.toml": "",
    "docs/readme.md": "docs\n",
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": "K = 1\n",
    "src/pkg/cand.py": "from pkg import core\n\nC = core.K\n",
    _CHANGED: "O = 1\n",
    _RANKED: "from pkg import cand\n\n\ndef test_r():\n    assert cand.C\n",
    _DIRECT: "from pkg import cand\n\n\ndef test_d():\n    assert cand.C\n",
    _INVARIANT: "def test_i():\n    assert True\n",
    # Selected for naming the candidate by path; nothing of it touches the change.
    _REF_QUIET: 'from pkg import core\n\nPATH = "src/pkg/cand.py"\n\n\ndef test_q():\n'
    "    assert core.K\n",
    _REF_IMPORTS: "from pkg import other\n\n\ndef test_o():\n    assert other.O\n",
    _REF_NAMES: 'MODULE = "src/pkg/other.py"\n\n\ndef test_n():\n    assert MODULE\n',
    _REF_WALKS: "from pathlib import Path\n\n\ndef test_w():\n"
    '    assert list(Path("src").glob("*")) is not None\n',
    "tests/test_reach.py": "from pkg import cand\n\n\ndef test_x():\n    assert cand.C\n",
    "tests/test_node.py": "def test_n():\n    assert True\n\n\ndef test_m():\n    assert True\n",
    "tests/test_part.py": "def test_p():\n    assert True\n\n\ndef test_o():\n    assert True\n",
}

_REFERENCING = (_REF_QUIET, _REF_IMPORTS, _REF_NAMES, _REF_WALKS)
# The 02669/02661 shape: structural lane, file-level fallback, most entries in the
# non-import tiers, a direct importer appended last.
_SELECTION = neighbours.NeighbourSelection(
    tests=(_RANKED, _INVARIANT, *_REFERENCING, _REACH, _DIRECT),
    reason="",
    limit=12,
    invariant=(_INVARIANT,),
    referencing=_REFERENCING,
    reach=(_REACH,),
    direct=(_DIRECT,),
    direct_added=1,
    selection_mode="file_fallback",
    fallback_reasons=({"path": "src/pkg/cand.py", "reason": "module_level"},),
    lane=neighbours.LANE_STRUCTURAL,
    lane_reason="impact_map_candidate_tree_incomplete:.gitattributes",
)


def _write(root: Path, relative: str, text: str) -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for relative, text in _FILES.items():
        _write(root, relative, text)
    return root


class _Git:
    """``worker_workspace._run`` for the rev-parse and diff calls partial reuse issues."""

    def __init__(self) -> None:
        self.diff: list[tuple[str, str]] = [("M", _CHANGED)]

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"] and len(argv) == 5:
            oid = argv[4].removesuffix("^{commit}")
            known = oid in {_FIN, _ACC}
            return SimpleNamespace(
                returncode=0 if known else 1, stdout=oid + "\n" if known else "", stderr=""
            )
        if argv[:5] == ["git", "diff", "--name-status", "-z", "--no-renames"] and len(argv) == 7:
            out = "".join(f"{status}\x00{path}\x00" for status, path in self.diff)
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        raise AssertionError(f"unexpected git argv: {argv}")


@pytest.fixture()
def git(monkeypatch: pytest.MonkeyPatch) -> _Git:
    fake = _Git()
    monkeypatch.setattr(neighbours._workspace, "_run", fake)
    return fake


class _Runner:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        return [{"command": command, **_GREEN}]

    def ran(self) -> set[str]:
        assert len(self.commands) == 1
        return {token for token in self.commands[0].split() if token.startswith("tests/")}


def _finalizer_reuse(tree: Path, selected: tuple[str, ...]) -> dict[str, Any]:
    """A green finalization record of this request, its HEAD-moved closure uncovered."""
    record = {
        "selected": list(selected), "command": "c", "passed": True,
        "closure_covers_selected": False,
        neighbours.CANDIDATE_DIGESTS_KEY: neighbours.candidate_digests(tree, _CANDIDATE),
    }
    return {
        "full_validation_snapshot": {
            "request_id": _REQUEST,
            "snapshot_base_oid": _FIN,
            "combined_tree": {"canonical_delta_paths": []},
            "tree_identity_sha256": "id-1",
            "neighbour_tests": record,
        },
        "validations": [{"command": "x", "returncode": 0, "timed_out": False}],
    }


def _high_risk_accept(
    tree: Path,
    reuse: dict[str, Any],
    selection: neighbours.NeighbourSelection = _SELECTION,
) -> tuple[dict[str, Any], _Runner]:
    """The accept's neighbour stage at risk tier high: HEAD moved, so exact reuse misses
    and the selection runs once inline, its partial plan re-running only what it must."""
    runner = _Runner()
    workspace = SimpleNamespace(repo=tree, path=tree, base_oid=_ACC)
    combined = {"canonical_delta_paths": []}
    union = {
        "full_validation_snapshot": reuse["full_validation_snapshot"],
        "tree_identity_receipt": {"head_moved": True},
    }
    assert neighbours.reused_finalization_neighbours(reuse, union, selection) is None
    evidence = neighbours.run_neighbour_tests(
        selection, _CARD, run=runner, workspace=workspace, route_metadata={},
        finalization_reuse=reuse, combined_tree=combined, request_id=_REQUEST,
        candidate_paths=_CANDIDATE,
    )
    return dict(evidence), runner


def _row(*paths: str) -> dict[str, Any]:
    return {"count": len(paths), "paths": list(paths)}


# --- the 02669/02661 shape ------------------------------------------------------------


def test_high_risk_accept_reuses_tests_outside_the_delta(tree: Path, git: _Git) -> None:
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, _SELECTION.tests))
    # NF-2026-03118: high risk runs inline; the partial plan re-runs only what it must.
    assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE
    assert evidence["lane"] == neighbours.LANE_STRUCTURAL
    assert evidence["selection_mode"] == "file_fallback"
    rerun = {_INVARIANT, _REF_IMPORTS, _REF_NAMES, _REF_WALKS}
    assert runner.ran() == rerun
    assert set(evidence["rerun_tests"]) == rerun
    assert evidence["reused_tests"] == [_RANKED, _REF_QUIET, _REACH, _DIRECT]
    assert evidence["reused_count"] == 4 and evidence["rerun_count"] == 4
    assert evidence["passed"] is True
    # Each re-run test is counted under exactly one reason.
    assert evidence["rerun_reasons"] == {
        "closure_intersects_changed": _row(_REF_IMPORTS),
        "forced:invariant": _row(_INVARIANT),
        "text_names_changed": _row(_REF_NAMES),
        "text_scans_tree": _row(_REF_WALKS),
    }
    assert sum(row["count"] for row in evidence["rerun_reasons"].values()) == len(rerun)


def test_a_delta_inside_every_closure_still_reruns_everything(tree: Path, git: _Git) -> None:
    # Item 2(c): a change every selected test really imports is a correct full re-run.
    selection = neighbours.NeighbourSelection(
        tests=(_RANKED, _REF_QUIET, _REACH, _DIRECT), reason="", limit=12,
        referencing=(_REF_QUIET,), reach=(_REACH,), direct=(_DIRECT,), direct_added=1,
        selection_mode="file_fallback", lane=neighbours.LANE_STRUCTURAL,
    )
    git.diff = [("M", "src/pkg/core.py")]
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, selection.tests), selection)
    assert runner.ran() == set(selection.tests)
    assert evidence["reused_count"] == 0 and evidence["rerun_count"] == 4
    assert evidence["rerun_reasons"] == {
        "closure_intersects_changed": {"count": 4, "paths": list(selection.tests)},
    }


def test_a_test_loading_the_candidate_by_path_reruns_on_its_imports(
    tree: Path, git: _Git
) -> None:
    # cand.py imports core.py; a test that loads cand.py by path has no static edge to
    # either, and its text names cand, never core: it must still re-run.
    loader = "tests/test_ref_loads.py"
    _write(
        tree, loader,
        "import importlib.util\n\n\ndef test_l():\n"
        '    spec = importlib.util.spec_from_file_location("c", "src/pkg/cand.py")\n'
        "    assert spec is not None\n",
    )
    selection = neighbours.NeighbourSelection(
        tests=(_RANKED, loader), reason="", limit=12, referencing=(loader,),
        selection_mode="file_fallback", lane=neighbours.LANE_STRUCTURAL,
    )
    git.diff = [("M", "src/pkg/core.py")]
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, selection.tests), selection)
    assert runner.ran() == {_RANKED, loader}
    assert evidence["rerun_reasons"] == {
        "closure_intersects_changed": _row(_RANKED),
        "text_loads_dynamically": _row(loader),
    }


def test_a_node_id_is_proven_by_its_file_run_whole(tree: Path, git: _Git) -> None:
    selection = neighbours.NeighbourSelection(
        tests=("tests/test_node.py::test_n", "tests/test_part.py"), reason="", limit=12,
        selection_mode="file_fallback", lane=neighbours.LANE_STRUCTURAL,
    )
    # Finalization ran test_node.py whole but only one node of test_part.py.
    reuse = _finalizer_reuse(tree, ("tests/test_node.py", "tests/test_part.py::test_p"))
    evidence, runner = _high_risk_accept(tree, reuse, selection)
    assert evidence["reused_tests"] == ["tests/test_node.py::test_n"]
    assert runner.ran() == {"tests/test_part.py"}
    assert evidence["rerun_reasons"] == {"not_proven": _row("tests/test_part.py")}


def test_an_unreadable_or_partial_text_reruns_its_tier_entry(
    tree: Path, git: _Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fail closed: a test read only in part cannot be proven not to name the change.
    monkeypatch.setattr(neighbours, "REFERENCING_SCAN_MAX_BYTES", 8)
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, _SELECTION.tests))
    unknown = {_REF_QUIET, _REF_NAMES, _REF_WALKS, _REACH}
    assert runner.ran() == {_INVARIANT, _REF_IMPORTS, *unknown}
    assert evidence["rerun_reasons"]["text_unreadable"]["count"] == len(unknown)
    assert evidence["reused_tests"] == [_RANKED, _DIRECT]


@pytest.mark.parametrize(
    ("status", "path", "text", "cause"),
    [
        ("M", "pyproject.toml", "# changed\n", "config_changed:pyproject.toml"),
        ("M", "tests/conftest.py", "# changed\n", "config_changed:tests/conftest.py"),
        ("M", "docs/readme.md", "changed\n", "unmapped_path:docs/readme.md"),
        ("D", "src/pkg/gone.py", None, "deleted_path:src/pkg/gone.py"),
    ],
    ids=["config", "conftest", "unmapped", "deleted"],
)
def test_doubtful_changes_still_run_the_full_selection(
    tree: Path, git: _Git, status: str, path: str, text: str | None, cause: str
) -> None:
    if text is not None:
        _write(tree, path, text)
    git.diff = [(status, path), ("M", _CHANGED)]
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, _SELECTION.tests))
    # An unnarrowable drift re-runs the whole selection inline.
    assert runner.ran() == set(_SELECTION.tests)
    assert "rerun_reasons" not in evidence
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == cause


def test_plan_fields_without_reasons_report_none() -> None:
    plan = {
        "rerun": [], "reused": [_RANKED], "changed": [],
        "finalization_base_oid": _FIN, "accept_base_oid": _ACC,
    }
    assert neighbours._plan_fields(plan)["rerun_reasons"] == {}


# --- closure_covers_selected on node ids ----------------------------------------------


def test_closure_covers_selected_compares_the_file_part_of_a_node_id() -> None:
    module = ast.parse(Path(launcher_validation.__file__).read_text(encoding="utf-8"))
    [value] = [
        node.value
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0]) == "neighbours['closure_covers_selected']"
    ]
    assert "str(test).split('::', 1)[0] in closure" in ast.unparse(value)


# --- a certain reviewer refusal before the neighbour stage ----------------------------


def test_a_lens_whose_bounded_reread_exists_is_exhausted() -> None:
    bound = quality_reviewer.MAX_SUPPLEMENTAL_INSPECTION_ROUNDS
    spent = [{"lens": "correctness"} for _ in range(bound + 1)]
    owed = [{"lens": "security"} for _ in range(bound)]
    assert accept_review.supplemental_rounds_exhausted([*spent, *owed]) == {"correctness"}
    assert accept_review.supplemental_rounds_exhausted([]) == set()


def test_a_certain_refusal_is_the_folds_blocker_of_an_exhausted_blind_lens() -> None:
    bound = quality_reviewer.MAX_SUPPLEMENTAL_INSPECTION_ROUNDS
    spent = [{"lens": "correctness"} for _ in range(bound + 1)]
    blind = {
        "kind": "reviewer_could_not_inspect", "lens": "correctness",
        "error": "reviewer_could_not_inspect:correctness",
    }
    other = {"kind": "reviewer_could_not_inspect", "lens": "security", "error": "x"}
    assert accept_review.certain_blind_refusal([other, blind], spent) == blind["error"]
    # A lens that still has its round goes to the gate, which may launch it.
    owed = [{"lens": "correctness"} for _ in range(bound)]
    assert accept_review.certain_blind_refusal([blind], owed) == ""
    assert accept_review.certain_blind_refusal([], spent) == ""


def _accept_review_ast() -> ast.Module:
    return ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))


def test_the_neighbour_stage_is_skipped_on_a_certain_refusal() -> None:
    module = _accept_review_ast()
    [assigned] = [
        node.value
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0]) == "neighbour_skip_reason"
    ]
    # NF-2026-01189: a blind lens the correction's repaired gate check may clear is exempt.
    assert ast.unparse(assigned) == (
        "certain_blind_refusal(accept_fold['blockers'], reviewers,"
        " exempt_lenses=correction_clearable_blind_lenses("
        "reviewers, reviewer_request_ids, correction_cleared_gate_checks))"
    )
    [skip] = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "neighbour_skip_reason"
        and "reused_finalization_neighbours(" in ast.unparse(node)
    ]
    assert "'skipped': True" in ast.unparse(skip.body[0])
    assert "'neighbour_stage_path': 'skipped_certain_refusal'" in ast.unparse(skip.body[0])
    assert "reused_finalization_neighbours(" in ast.unparse(skip.orelse[0])


def test_a_gate_that_passes_after_a_skip_refuses() -> None:
    module = _accept_review_ast()
    guards = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "neighbour_skip_reason"
        and isinstance(node.body[0], ast.Raise)
    ]
    assert len(guards) == 1
    assert "'neighbour_tests_skipped:'" in ast.unparse(guards[0].body[0])


# --- manager correction: the candidate reached by a dotted string ---------------------


def test_a_test_patching_the_candidate_by_name_reruns_on_its_imports(
    tree: Path, git: _Git
) -> None:
    # monkeypatch.setattr("pkg.cand.C", ...) imports cand.py, which imports core.py;
    # neither the test's static closure nor its text reaches core.py.
    patcher = "tests/test_ref_patches.py"
    _write(tree, patcher, 'def test_p(monkeypatch):\n    monkeypatch.setattr("pkg.cand.C", 2)\n')
    selection = neighbours.NeighbourSelection(
        tests=(_RANKED, patcher), reason="", limit=12, referencing=(patcher,),
        selection_mode="file_fallback", lane=neighbours.LANE_STRUCTURAL,
    )
    git.diff = [("M", "src/pkg/core.py")]
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, selection.tests), selection)
    assert runner.ran() == {_RANKED, patcher}
    assert evidence["rerun_reasons"] == {
        "closure_intersects_changed": _row(_RANKED),
        "candidate_closure_intersects_changed": _row(patcher),
    }


# --- NF-2026-03118: an accept has exactly two neighbour paths -------------------------

# The removed background sweep's names are assembled, never spelled, so no file names them.
_HOLD_KEY = "_".join(("auto", "accept", "hold"))
_SWEEP_DIR = "_".join(("post", "accept", "neighbour", "sweep"))


def _exact_reuse(
    tree: Path, selection: neighbours.NeighbourSelection
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A green finalization record of this tree and selection, and the union reusing it."""
    reuse = _finalizer_reuse(tree, selection.tests)
    union = {
        "full_validation_snapshot": reuse["full_validation_snapshot"],
        "tree_identity_receipt": {"head_moved": False},
    }
    return reuse, union


def _neighbour_stage(
    tree: Path,
    selection: neighbours.NeighbourSelection,
    reuse: dict[str, Any] | None,
    union: dict[str, Any] | None,
) -> tuple[dict[str, Any], _Runner]:
    """The accept's stage as accept_review writes it: exact reuse, else one inline run."""
    runner = _Runner()
    exact = neighbours.reused_finalization_neighbours(reuse, union, selection)
    if exact is not None:
        return {**dict(exact), "neighbour_stage_path": "reused_finalization_exact"}, runner
    inline = neighbours.run_neighbour_tests(
        selection, _CARD, run=runner,
        workspace=SimpleNamespace(repo=tree, path=tree, base_oid=_ACC), route_metadata={},
        finalization_reuse=reuse, combined_tree={"canonical_delta_paths": []},
        request_id=_REQUEST, candidate_paths=_CANDIDATE,
    )
    return {**dict(inline), "neighbour_stage_path": "inline"}, runner


def test_an_exact_finalization_record_is_reused_and_nothing_runs(tree: Path) -> None:
    reuse, union = _exact_reuse(tree, _SELECTION)
    evidence, runner = _neighbour_stage(tree, _SELECTION, reuse, union)
    assert evidence["neighbour_stage_path"] == "reused_finalization_exact"
    assert evidence["reused_from"] == neighbours.FINALIZATION_REUSE_SOURCE
    assert evidence["passed"] is True
    assert runner.commands == []


@pytest.mark.parametrize("variant", ["red_record", "other_selection", "head_moved", "no_record"])
def test_anything_else_runs_the_selection_once_inline(
    tree: Path, git: _Git, variant: str
) -> None:
    reuse: dict[str, Any] | None
    union: dict[str, Any] | None
    reuse, union = _exact_reuse(tree, _SELECTION)
    record = reuse["full_validation_snapshot"]["neighbour_tests"]
    if variant == "red_record":
        record["passed"] = False
    elif variant == "other_selection":
        record["selected"] = [_RANKED]
    elif variant == "head_moved":
        union["tree_identity_receipt"] = {"head_moved": True}
    else:
        reuse, union = None, None
    evidence, runner = _neighbour_stage(tree, _SELECTION, reuse, union)
    assert evidence["neighbour_stage_path"] == "inline"
    assert len(runner.commands) == 1  # one run, never a queue
    if variant in {"red_record", "no_record"}:
        # Nothing green to narrow from: the whole selection runs.
        assert runner.ran() == set(_SELECTION.tests)
    else:
        # The green record narrows the inline run to what changed since finalization.
        assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE
        assert runner.ran() == set(evidence["rerun_tests"])


def test_a_selection_with_deferred_tests_queues_nothing_after_the_promotion(
    tree: Path, git: _Git
) -> None:
    selection = neighbours.NeighbourSelection(
        tests=(_RANKED,), reason="", limit=1, deferred_tests=(_DIRECT,),
    )
    evidence, runner = _neighbour_stage(tree, selection, None, None)
    assert evidence["neighbour_stage_path"] == "inline"
    assert runner.ran() == {_RANKED}  # the budget-deferred test is neither run nor queued
    assert not (tree / ".aiworkhub" / "runtime" / _SWEEP_DIR).exists()
    source = Path(accept_review.__file__).read_text(encoding="utf-8")
    assert "neighbour_sweep" not in source
    assert "after_promotion(" not in source


def test_the_accept_has_exactly_two_neighbour_paths() -> None:
    module = _accept_review_ast()
    paths = {
        value.value
        for node in ast.walk(module)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "neighbour_stage_path"
        and isinstance(value, ast.Constant)
    }
    assert paths == {"skipped_certain_refusal", "reused_finalization_exact", "inline"}
    [skip] = [
        node
        for node in ast.walk(module)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "neighbour_skip_reason"
        and "reused_finalization_neighbours(" in ast.unparse(node)
    ]
    [stage] = skip.orelse
    assert isinstance(stage, ast.With)
    assert ast.unparse(stage.items[0].context_expr) == "accept_phase('neighbour_tests')"
    text = ast.unparse(stage)
    assert (
        "accept_neighbour_tests.reused_finalization_neighbours("
        "validation_reuse, union_validation_reuse, neighbour_selection)"
    ) in text
    assert text.count("accept_neighbour_tests.run_neighbour_tests(") == 1
    assert [ast.unparse(node.test) for node in ast.walk(stage) if isinstance(node, ast.If)] == [
        "exact is not None"
    ]


# --- NF-2026-03118: a stale hold file of an older version holds nothing ---------------


def _lane_packet() -> dict[str, Any]:
    """The clean low-risk packet of tests/test_auto_accept_lane_nf02103.py."""
    return {
        "ok": True,
        "risk": {"effective_tier": "low", "required_reviewer_lenses": ["correctness"]},
        "gates": {
            "quality_gate_passed": True,
            "worker_mcp_gate": {
                "present": True, "gated": True, "satisfied": True,
                "receipt_conformance_blocking": False,
            },
            "destructive_diff_checks": [{"check_id": "deleted_tests", "status": "passed"}],
        },
        "review": {
            "lenses": [{
                "lens": "correctness", "usable": True, "required": True, "selected": True,
                "finding_count": 0, "observation_count": 0,
            }],
            "findings": [],
            "observations": [],
            "refine_required": False,
        },
        "accept_preview": {"evaluated": True, "blocked": False, "blockers": []},
        "truncation": {"dropped_sections": []},
        "diff": {"changed_path_count": 2},
        auto_accept_lane.PACKET_AUTO_SCOPE_TESTS: [],
    }


def _inbox_card() -> dict[str, Any]:
    return {
        "task_id": "T-HOLD", "runner": "claude_worker_b1", "topic": "task_mcp",
        "status": "review", "risk_tier": "low", "claim_epoch": 1,
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {
                    "request_id": "R-HOLD", "task_id": "T-HOLD",
                    "runner": "claude_worker_b1", "topic": "task_mcp",
                },
                "changed_paths": ["src/aiworkhub/service.py"],
                "validation": [],
            },
        },
    }


class _Manager:
    def __init__(self, repo: Path, card: dict[str, Any]) -> None:
        self.repo = repo
        self._card = card

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return self._card

    def _context_write_intent_snapshot(self, _request_id: str) -> dict[str, Any]:
        return {"ok": True, "counts": {"pending": 0}}


def _seam_preview(monkeypatch: pytest.MonkeyPatch, card: dict[str, Any]) -> None:
    """Stub only the collaborators that read the review ledger; the preview is real."""
    module = accept_review
    monkeypatch.setattr(process_launcher, "_parse_card", lambda _raw, _task: card)
    monkeypatch.setattr(module, "accept_in_flight", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "accept_reviewer_rows", lambda *_a, **_k: ([], []))
    monkeypatch.setattr(module, "bound_finding_dispositions", lambda *_a, **_k: {})
    monkeypatch.setattr(module, "_disposition_candidate_sha256", lambda *_a, **_k: "")
    monkeypatch.setattr(module, "queued_reviewer_actions", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "accept_gate_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "module_size_ratchet_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(module, "_base_ci_advisory", lambda _repo: {})
    monkeypatch.setattr(
        module, "accept_reviewer_verdict",
        lambda *_a, **_k: {"blockers": [], "lenses": [], "refine_required": False},
    )
    monkeypatch.setattr(
        quality_evidence, "repository_requires_explicit_human_approval", lambda _repo: False
    )


def test_a_stale_hold_file_of_an_older_version_holds_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    card = _inbox_card()
    _seam_preview(monkeypatch, card)
    manager = _Manager(tmp_path, card)
    clear = accept_review.accept_preview(manager, "R-HOLD", "T-HOLD")
    stale = tmp_path / ".aiworkhub" / "runtime" / _SWEEP_DIR / f"{_HOLD_KEY}.json"
    stale.parent.mkdir(parents=True)
    stale.write_text(
        json.dumps({"held": True, "status": "red", "reason": f"{_SWEEP_DIR}_red"}),
        encoding="utf-8",
    )
    held = accept_review.accept_preview(manager, "R-HOLD", "T-HOLD")
    assert held["evaluated"] is True
    assert _HOLD_KEY not in clear and _HOLD_KEY not in held
    assert held["blocked"] is False and held["blocked"] == clear["blocked"]
    assert held["blockers"] == clear["blockers"] == []
    # The review packet no longer projects the key, and the lane no longer reads it.
    section = completion_inbox.review_packet(
        "R-HOLD", card=card, task_id="T-HOLD",
        accept_preview={**held, _HOLD_KEY: {"kind": "x", "error": "y"}},
    )["accept_preview"]
    assert _HOLD_KEY not in section
    packet = _lane_packet()
    packet["accept_preview"] = section
    assert auto_accept_lane.eligibility(packet) == (True, [])
    packet["accept_preview"] = {**section, _HOLD_KEY: "garbage"}
    assert auto_accept_lane.eligibility(packet) == (True, [])
