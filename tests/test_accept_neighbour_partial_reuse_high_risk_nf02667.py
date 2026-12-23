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
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import post_accept_neighbour_sweep as sweep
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


class _Rechecked:
    """NF-2026-02734: what a high-risk accept with a green record re-checks.

    The plan's re-run set is queued for the post-accept sweep; nothing runs inline.
    """

    def __init__(self, runner: _Runner, evidence: dict[str, Any]) -> None:
        self.runner = runner
        self.evidence = evidence

    def ran(self) -> set[str]:
        assert self.runner.commands == []  # no inline neighbour run at accept
        assert self.evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
        return set(self.evidence[sweep.QUEUED_TESTS_KEY])


def _high_risk_accept(
    tree: Path,
    reuse: dict[str, Any],
    selection: neighbours.NeighbourSelection = _SELECTION,
) -> tuple[dict[str, Any], _Rechecked]:
    """The accept's neighbour stage at risk tier high: exact reuse misses, the green
    record is reused (NF-2026-02734) and the plan's re-run set is queued."""
    runner = _Runner()
    workspace = SimpleNamespace(repo=tree, path=tree, base_oid=_ACC)
    combined = {"canonical_delta_paths": []}
    union = {
        "full_validation_snapshot": reuse["full_validation_snapshot"],
        "tree_identity_receipt": {"head_moved": True},
    }
    evidence = sweep.accept_neighbour_stage(
        selection, reuse, union,
        inline=lambda: neighbours.run_neighbour_tests(
            selection, _CARD, run=runner, workspace=workspace, route_metadata={},
            finalization_reuse=reuse, combined_tree=combined, request_id=_REQUEST,
            candidate_paths=_CANDIDATE,
        ),
        combined_tree=combined, workspace=workspace, request_id=_REQUEST,
        task_id="needfix-NF-2026-02667", candidate_paths=_CANDIDATE,
        risk_tier="high", repo=tree,
    )
    return evidence, _Rechecked(runner, evidence)


def _row(*paths: str) -> dict[str, Any]:
    return {"count": len(paths), "paths": list(paths)}


# --- the 02669/02661 shape ------------------------------------------------------------


def test_high_risk_accept_reuses_tests_outside_the_delta(tree: Path, git: _Git) -> None:
    evidence, runner = _high_risk_accept(tree, _finalizer_reuse(tree, _SELECTION.tests))
    # NF-2026-02734: high risk reuses the green record; the re-run set is queued.
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED
    assert sweep.DEFERRAL_DECLINED_KEY not in evidence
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
    # NF-2026-02734: an unnarrowable drift queues the whole selection for the sweep.
    assert runner.ran() == set(_SELECTION.tests)
    assert evidence["reused_from"] == neighbours.FINALIZATION_REUSE_SOURCE
    assert "rerun_reasons" not in evidence
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == cause
    assert evidence[sweep.PATH_KEY] == sweep.PATH_DEFERRED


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
        and "accept_neighbour_stage(" in ast.unparse(node)
    ]
    assert "'skipped': True" in ast.unparse(skip.body[0])
    assert "_sweep.accept_neighbour_stage(" in ast.unparse(skip.orelse[0])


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
