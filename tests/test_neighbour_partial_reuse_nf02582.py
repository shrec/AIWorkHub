"""NF-2026-02582: partial reuse of a green finalization neighbour run at accept.

The behaviour tests never need native git (NF-2026-01044 skips it in the
AppContainer lane): ``worker_workspace._run`` is replaced by a fake that answers
exactly ``git rev-parse --verify --quiet <oid>^{commit}`` and ``git diff
--name-status -z --no-renames A B`` from canned data, and the accept tree is plain
files under ``tmp_path``. Only the pytest runner is a stand-in too, recording which
tests it was asked to run. A few real-git integration cases stay behind the
NF-2026-01044 probe.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub.worker_workspace import WorkspaceError

_ALPHA = "tests/test_alpha.py"
_BETA = "tests/test_beta.py"
_GAMMA = "tests/test_gamma.py"
_DELTA = "tests/pkgd/test_delta.py"
_TESTS = (_ALPHA, _BETA)
_SELECTION = neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12)
_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}
_RED = {"returncode": 1, "timed_out": False, "stdout_tail": "boom"}
_REQUEST = "req-1"
_CANDIDATE = ("src/pkg/cand.py",)
_FIN = "a" * 40
_ACC = "b" * 40

_FILES = {
    "pyproject.toml": "",
    "docs/readme.md": "docs\n",
    "src/pkg/__init__.py": "",
    "src/pkg/helper.py": "H = 1\n",
    "src/pkg/alpha.py": "from pkg import helper\n\nA = helper.H\n",
    "src/pkg/beta.py": "B = 1\n",
    "src/pkg/spare.py": "S = 1\n",
    "src/pkg/cand.py": "C = 1\n",
    _ALPHA: "from pkg import alpha\n\n\ndef test_a():\n    assert alpha.A\n",
    _BETA: "from pkg import beta\n\n\ndef test_b():\n    assert beta.B\n",
    _GAMMA: "def test_g():\n    assert True\n",
    # A package __init__ of a test whose own imports reach a module (item 4).
    "tests/pkgd/__init__.py": "from pkg import spare  # noqa: F401\n",
    _DELTA: "def test_d():\n    assert True\n",
}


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
    """``worker_workspace._run`` for the two git shapes partial reuse issues."""

    def __init__(self) -> None:
        self.known = {_FIN, _ACC}
        self.diff: list[tuple[str, str]] = []
        self.diff_returncode = 0
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        self.calls.append(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"] and len(argv) == 5:
            oid = argv[4].removesuffix("^{commit}")
            if oid in self.known:
                return SimpleNamespace(returncode=0, stdout=oid + "\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if argv[:5] == ["git", "diff", "--name-status", "-z", "--no-renames"] and len(argv) == 7:
            out = "".join(f"{status}\x00{path}\x00" for status, path in self.diff)
            return SimpleNamespace(returncode=self.diff_returncode, stdout=out, stderr="")
        raise AssertionError(f"unexpected git argv: {argv}")

    def diffs(self) -> list[list[str]]:
        return [call for call in self.calls if call[1] == "diff"]


@pytest.fixture()
def git(monkeypatch: pytest.MonkeyPatch) -> _Git:
    fake = _Git()
    monkeypatch.setattr(neighbours._workspace, "_run", fake)
    return fake


def _reuse(
    tree: Path | None,
    base_oid: Any = _FIN,
    *,
    selected: tuple[str, ...] = _TESTS,
    passed: Any = True,
    request_id: str = _REQUEST,
    delta: Any = (),
    candidate: tuple[str, ...] = _CANDIDATE,
    **extra: Any,
) -> dict[str, Any]:
    """The finalizer receipt; candidate digests are taken from ``tree`` as it is now."""
    combined: dict[str, Any] = {"merged_paths": {}}
    if delta is not None:
        combined["canonical_delta_paths"] = list(delta)
    record: dict[str, Any] = {
        "selected": list(selected), "command": "c", "passed": passed,
    }
    if tree is not None:
        record[neighbours.CANDIDATE_DIGESTS_KEY] = neighbours.candidate_digests(tree, candidate)
    record.update(extra)
    return {
        "full_validation_snapshot": {
            "request_id": request_id,
            "snapshot_base_oid": base_oid,
            "combined_tree": combined,
            "tree_identity_sha256": "id-1",
            "neighbour_tests": record,
        },
        "validations": [{"command": "x", "returncode": 0, "timed_out": False}],
    }


class _Runner:
    def __init__(self, row: dict[str, Any] = _GREEN) -> None:
        self.row = row
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        return [{"command": command, **self.row}]


def _accept(
    tree: Path,
    reuse: Any,
    *,
    selection: neighbours.NeighbourSelection = _SELECTION,
    accept_oid: Any = _ACC,
    delta: Any = (),
    runner: _Runner | None = None,
    candidate: Any = _CANDIDATE,
) -> tuple[dict[str, Any], _Runner]:
    """The accept's ``run_neighbour_tests`` call on a union tree at ``accept_oid``."""
    runner = runner or _Runner()
    workspace = SimpleNamespace(repo=tree, path=tree, base_oid=accept_oid)
    combined = {"merged_paths": {}} if delta is None else {"canonical_delta_paths": list(delta)}
    evidence = neighbours.run_neighbour_tests(
        selection, _CARD, run=runner, workspace=workspace, route_metadata={},
        finalization_reuse=reuse, combined_tree=combined, request_id=_REQUEST,
        candidate_paths=candidate,
    )
    return evidence, runner


def _ran(runner: _Runner) -> set[str]:
    assert len(runner.commands) == 1
    return {token for token in runner.commands[0].split() if token.startswith("tests/")}


def _assert_full_run(
    evidence: dict[str, Any], runner: _Runner, cause: str, tests: tuple[str, ...] = _TESTS
) -> None:
    assert _ran(runner) == set(tests)
    assert "reused_from" not in evidence
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY].startswith(cause), evidence[
        neighbours.PARTIAL_REUSE_DECLINED_KEY
    ]


# --- reuse and re-run by closure ------------------------------------------------------


def test_change_outside_every_closure_reuses_every_test(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    assert runner.commands == []
    assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE == "finalization_partial"
    assert evidence["reused_tests"] == list(_TESTS) and evidence["rerun_tests"] == []
    assert evidence["selected"] == list(_TESTS) and evidence["passed"] is True
    assert evidence["changed_paths"] == ["src/pkg/spare.py"]
    assert evidence["finalization_base_oid"] == _FIN
    assert evidence["accept_base_oid"] == _ACC
    assert git.diffs() == [["git", "diff", "--name-status", "-z", "--no-renames", _FIN, _ACC]]


def test_same_base_and_no_overlay_reuses_without_a_diff(tree: Path, git: _Git) -> None:
    evidence, runner = _accept(tree, _reuse(tree, _ACC))
    assert runner.commands == [] and git.diffs() == []
    assert evidence["reused_tests"] == list(_TESTS) and evidence["changed_path_count"] == 0


def test_change_in_a_closure_reruns_only_that_test(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/beta.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    assert _ran(runner) == {_BETA}
    assert evidence["rerun_tests"] == [_BETA] and evidence["reused_tests"] == [_ALPHA]
    assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE
    assert evidence["selected"] == list(_TESTS) and evidence["passed"] is True
    assert evidence["validation"][0]["returncode"] == 0


def test_change_to_a_transitively_imported_module_reruns_its_test(
    tree: Path, git: _Git
) -> None:
    git.diff = [("M", "src/pkg/helper.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    assert _ran(runner) == {_ALPHA}
    assert evidence["reused_tests"] == [_BETA]


def test_change_to_the_test_file_itself_reruns_it(tree: Path, git: _Git) -> None:
    git.diff = [("M", _BETA)]
    _evidence, runner = _accept(tree, _reuse(tree))
    assert _ran(runner) == {_BETA}


def test_a_package_init_import_of_a_test_is_followed(tree: Path, git: _Git) -> None:
    # tests/pkgd/__init__.py imports pkg.spare; the test file itself imports nothing.
    selection = neighbours.NeighbourSelection(tests=(*_TESTS, _DELTA), reason="", limit=12)
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(
        tree, _reuse(tree, selected=(*_TESTS, _DELTA)), selection=selection
    )
    assert _ran(runner) == {_DELTA}
    assert evidence["reused_tests"] == list(_TESTS) and evidence["rerun_tests"] == [_DELTA]


def test_the_closure_reaches_a_fixpoint_through_package_inits(tree: Path) -> None:
    closure = neighbours._test_input_closure(tree, _DELTA)
    expected = {_DELTA, "tests/pkgd/__init__.py", "src/pkg/spare.py", "src/pkg/__init__.py"}
    assert expected <= closure
    assert "src/pkg/beta.py" not in closure


def test_a_test_new_to_the_accept_selection_reruns(tree: Path, git: _Git) -> None:
    selection = neighbours.NeighbourSelection(tests=(*_TESTS, _GAMMA), reason="", limit=12)
    evidence, runner = _accept(tree, _reuse(tree), selection=selection)
    assert _ran(runner) == {_GAMMA}
    assert evidence["reused_tests"] == list(_TESTS) and evidence["rerun_tests"] == [_GAMMA]
    assert evidence["selected"] == [*_TESTS, _GAMMA]


def test_an_accept_canonical_overlay_counts_as_changed(tree: Path, git: _Git) -> None:
    _evidence, runner = _accept(tree, _reuse(tree), delta=["src/pkg/alpha.py"])
    assert _ran(runner) == {_ALPHA}


def test_a_finalization_canonical_overlay_counts_as_changed(tree: Path, git: _Git) -> None:
    _evidence, runner = _accept(tree, _reuse(tree, delta=["src/pkg/beta.py"]))
    assert _ran(runner) == {_BETA}


def test_a_backslash_changed_path_is_normalised_not_refused(tree: Path, git: _Git) -> None:
    _evidence, runner = _accept(tree, _reuse(tree), delta=["src\\pkg\\beta.py"])
    assert _ran(runner) == {_BETA}


def _tiered(tier: str, entry: str) -> neighbours.NeighbourSelection:
    return neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12, **{tier: (entry,)})


@pytest.mark.parametrize("tier", ["invariant", "contract_gate", "contract_tier"])
def test_non_import_tiers_always_rerun(tree: Path, git: _Git, tier: str) -> None:
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree), selection=_tiered(tier, _ALPHA))
    assert _ran(runner) == {_ALPHA}
    assert evidence["reused_tests"] == [_BETA]
    assert evidence["rerun_reasons"] == {f"forced:{tier}": {"count": 1, "paths": [_ALPHA]}}


_TEXT_TIERS = [
    ("referencing", _ALPHA),
    ("reach", _ALPHA + "::test_a"),
    ("reach_folded", "tests\\test_alpha.py"),
]


@pytest.mark.parametrize(("tier", "entry"), _TEXT_TIERS)
def test_text_tiers_rerun_when_their_text_names_a_change(
    tree: Path, git: _Git, tier: str, entry: str
) -> None:
    # NF-2026-02667: the test loads spare.py by path; its imports never reach it.
    _write(tree, _ALPHA, _FILES[_ALPHA] + '\nSPARE = "src/pkg/spare.py"\n')
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree), selection=_tiered(tier, entry))
    assert _ran(runner) == {_ALPHA}
    assert evidence["reused_tests"] == [_BETA]
    assert evidence["rerun_reasons"] == {"text_names_changed": {"count": 1, "paths": [_ALPHA]}}


@pytest.mark.parametrize(("tier", "entry"), _TEXT_TIERS)
def test_text_tiers_reuse_when_closure_and_text_miss_the_change(
    tree: Path, git: _Git, tier: str, entry: str
) -> None:
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree), selection=_tiered(tier, entry))
    assert runner.commands == []
    assert evidence["reused_tests"] == list(_TESTS) and evidence["rerun_reasons"] == {}


@pytest.mark.parametrize("tier", ["invariant", "referencing"])
def test_an_unchanged_tree_forces_no_tier(tree: Path, git: _Git, tier: str) -> None:
    evidence, runner = _accept(tree, _reuse(tree, _ACC), selection=_tiered(tier, _ALPHA))
    assert runner.commands == [] and evidence["reused_tests"] == list(_TESTS)


def test_a_recorded_unproven_test_reruns(tree: Path, git: _Git) -> None:
    reuse = _reuse(tree, unexecuted=[{"test": "tests\\test_beta.py", "nodes": [], "reasons": []}])
    evidence, runner = _accept(tree, reuse)
    assert _ran(runner) == {_BETA} and evidence["reused_tests"] == [_ALPHA]


def test_a_red_partial_rerun_refuses_the_accept(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/beta.py")]
    with pytest.raises(WorkspaceError) as caught:
        _accept(tree, _reuse(tree), runner=_Runner(_RED))
    assert str(caught.value).startswith(neighbours.NEIGHBOUR_FAILURE_PREFIX)


# --- the subset verdict is never overwritten ------------------------------------------


_PLAN = {
    "rerun": [_BETA], "reused": [_ALPHA], "changed": ["src/pkg/beta.py"],
    "finalization_base_oid": _FIN, "accept_base_oid": _ACC,
}


@pytest.mark.parametrize(
    ("ran", "passed"),
    [(None, True), ({"passed": True}, True), ({"passed": False}, False), ({}, False)],
    ids=["all_reused", "green_subset", "red_subset", "no_verdict"],
)
def test_partial_evidence_keeps_the_subset_verdict(ran: Any, passed: bool) -> None:
    evidence = neighbours._partial_evidence(_SELECTION, _PLAN, ran)
    assert evidence["passed"] is passed
    assert evidence["reused_tests"] == [_ALPHA] and evidence["rerun_tests"] == [_BETA]


# --- the candidate itself must be the one finalization ran ----------------------------


def test_a_candidate_changed_since_finalization_runs_everything(tree: Path, git: _Git) -> None:
    reuse = _reuse(tree)
    _write(tree, "src/pkg/cand.py", "C = 2\n")  # a manager correction, same request_id
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, "candidate_delta_changed")
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == "candidate_delta_changed"


def test_a_different_candidate_path_set_runs_everything(tree: Path, git: _Git) -> None:
    evidence, runner = _accept(tree, _reuse(tree), candidate=(*_CANDIDATE, "src/pkg/spare.py"))
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == "candidate_delta_changed"
    _assert_full_run(evidence, runner, "candidate_delta_changed")


def test_no_recorded_candidate_digests_runs_everything(tree: Path, git: _Git) -> None:
    evidence, runner = _accept(tree, _reuse(None))
    _assert_full_run(evidence, runner, "candidate_delta_changed:finalization_digests_missing")


def test_no_accept_candidate_paths_runs_everything(tree: Path, git: _Git) -> None:
    evidence, runner = _accept(tree, _reuse(tree), candidate=None)
    _assert_full_run(evidence, runner, "candidate_delta_changed:accept_paths_missing")


def test_candidate_digests_name_a_deleted_path_and_refuse_a_directory(tree: Path) -> None:
    digests = neighbours.candidate_digests(tree, ["src/pkg/cand.py", "src/pkg/gone.py"])
    assert digests["src/pkg/gone.py"] == "deleted" and len(digests["src/pkg/cand.py"]) == 64
    with pytest.raises(neighbours._PartialReuseDeclined):
        neighbours.candidate_digests(tree, ["src/pkg"])
    assert neighbours._recorded_candidate_digests(None, _CANDIDATE) is None


def test_the_finalization_record_carries_the_candidate_digests(
    tree: Path, git: _Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *_a, **_k: _SELECTION)
    monkeypatch.setattr(neighbours, "relay_missing_in_candidate", lambda _root: "")
    record = neighbours.run_finalization_neighbours(
        tree, iter(_CANDIDATE), _CARD, [], run=_Runner(),
        workspace=SimpleNamespace(repo=tree, path=tree, base_oid=_FIN),
        route_metadata={}, candidate_root=tree,
    )
    assert record is not None and record["passed"] is True
    assert record[neighbours.CANDIDATE_DIGESTS_KEY] == neighbours.candidate_digests(
        tree, _CANDIDATE
    )
    reuse = _reuse(tree)
    reuse["full_validation_snapshot"]["neighbour_tests"] = record
    evidence, runner = _accept(tree, reuse)
    assert runner.commands == [] and evidence["reused_tests"] == list(_TESTS)


# --- path normalisation ----------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["./src/pkg/spare.py", "src//pkg/spare.py", "src/pkg/../pkg/spare.py", "src/pkg/",
     "/src/pkg/spare.py", "../src/pkg/spare.py", "C:/src/pkg/spare.py", ""],
    ids=["dot", "double_slash", "dotdot", "trailing", "absolute", "parent", "drive", "empty"],
)
def test_a_non_canonical_changed_path_runs_everything(tree: Path, git: _Git, path: str) -> None:
    evidence, runner = _accept(tree, _reuse(tree), delta=[path])
    _assert_full_run(evidence, runner, f"non_canonical_path:{path}")


def test_a_non_canonical_path_from_git_runs_everything(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/./spare.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "non_canonical_path:src/pkg/./spare.py")


def test_recorded_backslash_entries_are_normalised(tree: Path, git: _Git) -> None:
    reuse = _reuse(tree, selected=("tests\\test_alpha.py", "tests\\test_beta.py"))
    evidence, runner = _accept(tree, reuse)
    assert runner.commands == [] and evidence["reused_tests"] == list(_TESTS)


@pytest.mark.parametrize(
    "field",
    ["selected", "unexecuted"],
)
def test_a_non_canonical_recorded_entry_runs_everything(
    tree: Path, git: _Git, field: str
) -> None:
    bad = "./tests/test_alpha.py"
    if field == "selected":
        reuse = _reuse(tree, selected=(bad, _BETA))
    else:
        reuse = _reuse(tree, unexecuted=[{"test": bad, "nodes": [], "reasons": []}])
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, "finalization_record_unreadable:non_canonical_entry")


@pytest.mark.parametrize(("casefold", "rerun"), [(True, set()), (False, {_ALPHA})])
def test_windows_paths_compare_case_insensitively(
    tree: Path, git: _Git, monkeypatch: pytest.MonkeyPatch, casefold: bool, rerun: set[str]
) -> None:
    monkeypatch.setattr(neighbours, "_CASEFOLD_PATHS", casefold)
    reuse = _reuse(tree, selected=("TESTS/Test_Alpha.py", _BETA))
    evidence, runner = _accept(tree, reuse)
    assert (_ran(runner) if runner.commands else set()) == rerun
    assert evidence["reused_tests"] == [test for test in _TESTS if test not in rerun]


# --- every doubt runs the full selection ----------------------------------------------


@pytest.mark.parametrize(
    ("reuse", "cause"),
    [
        (None, "no_green_finalization_record"),
        ({"full_validation_snapshot": {"request_id": _REQUEST}}, "no_green_finalization_record"),
        ("red", "no_green_finalization_record"),
        ("other_request", "finalization_record_of_another_request"),
    ],
    ids=["absent", "no_neighbour_record", "red", "other_request"],
)
def test_no_green_record_for_this_request_runs_everything(
    tree: Path, git: _Git, reuse: Any, cause: str
) -> None:
    if reuse == "red":
        reuse = _reuse(tree, passed=False)
    elif reuse == "other_request":
        reuse = _reuse(tree, request_id="req-2")
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, cause)


@pytest.mark.parametrize(
    ("finalization", "accept", "cause"),
    [
        (None, _ACC, "base_oid_missing:finalization"),
        ("", _ACC, "base_oid_missing:finalization"),
        ("f" * 40, _ACC, "base_oid_unresolvable:finalization"),
        ("HEAD", _ACC, "base_oid_unresolvable:finalization"),
        (_FIN, "", "base_oid_missing:accept"),
        (_FIN, "e" * 40, "base_oid_unresolvable:accept"),
    ],
    ids=["fin_none", "fin_empty", "fin_unknown", "fin_not_hex", "acc_empty", "acc_unknown"],
)
def test_a_missing_or_unresolvable_base_runs_everything(
    tree: Path, git: _Git, finalization: Any, accept: Any, cause: str
) -> None:
    evidence, runner = _accept(tree, _reuse(tree, finalization), accept_oid=accept)
    _assert_full_run(evidence, runner, cause)


def test_a_failing_git_runs_everything(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("git unavailable")

    monkeypatch.setattr(neighbours._workspace, "_run", broken)
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "base_oid_unresolvable:finalization:OSError")


def test_a_failing_diff_runs_everything(tree: Path, git: _Git) -> None:
    git.diff_returncode = 128
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "base_diff_failed")


@pytest.mark.parametrize(
    "path",
    ["conftest.py", "tests/conftest.py", "pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"],
)
def test_a_changed_pytest_config_runs_everything(tree: Path, git: _Git, path: str) -> None:
    _write(tree, path, "# changed\n")
    git.diff = [("M", path)]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, f"config_changed:{path}")


def test_an_unmappable_changed_path_runs_everything(tree: Path, git: _Git) -> None:
    git.diff = [("M", "docs/readme.md")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "unmapped_path:docs/readme.md")


def test_a_deleted_module_runs_everything(tree: Path, git: _Git) -> None:
    (tree / "src/pkg/spare.py").unlink()
    git.diff = [("D", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "deleted_path:src/pkg/spare.py")


def test_an_unknown_canonical_overlay_runs_everything(tree: Path, git: _Git) -> None:
    evidence, runner = _accept(tree, _reuse(tree, delta=None))
    _assert_full_run(evidence, runner, "canonical_delta_unknown:finalization")
    evidence, runner = _accept(tree, _reuse(tree), delta=None)
    _assert_full_run(evidence, runner, "canonical_delta_unknown:accept")


def test_a_selected_test_whose_closure_cannot_be_computed_runs_everything(
    tree: Path, git: _Git
) -> None:
    # A relative import with no target is repository-local and unresolvable.
    _write(tree, "src/pkg/beta.py", "from .missing import M\n\nB = 1\n")
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "closure_unavailable:tests/test_beta.py:")


def test_a_selected_test_missing_from_the_tree_runs_everything(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/spare.py")]
    gone = "tests/test_gone.py"
    selection = neighbours.NeighbourSelection(tests=(*_TESTS, gone), reason="", limit=12)
    evidence, runner = _accept(tree, _reuse(tree, selected=(*_TESTS, gone)), selection=selection)
    assert len(runner.commands) == 1 and gone in runner.commands[0]
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == f"closure_unavailable:{gone}:missing"


def test_a_closure_over_the_bound_runs_everything(
    tree: Path, git: _Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "MAX_PARTIAL_CHANGED_PATHS", 3)
    git.diff = [("M", "src/pkg/spare.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, f"closure_over_limit:{_ALPHA}:")


def test_changed_paths_over_the_bound_run_everything(
    tree: Path, git: _Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(neighbours, "MAX_PARTIAL_CHANGED_PATHS", 1)
    git.diff = [("M", "src/pkg/spare.py"), ("M", "src/pkg/helper.py")]
    evidence, runner = _accept(tree, _reuse(tree))
    _assert_full_run(evidence, runner, "changed_paths_over_limit:2>1")


def test_without_a_combined_tree_nothing_changes(tree: Path, git: _Git) -> None:
    runner = _Runner()
    workspace = SimpleNamespace(repo=tree, path=tree, base_oid=_ACC)
    evidence = neighbours.run_neighbour_tests(
        _SELECTION, _CARD, run=runner, workspace=workspace, route_metadata={},
    )
    assert _ran(runner) == set(_TESTS) and git.calls == []
    assert neighbours.PARTIAL_REUSE_DECLINED_KEY not in evidence
    assert "reused_from" not in evidence


# --- the accept site -----------------------------------------------------------------


def test_accept_site_passes_the_partial_reuse_inputs() -> None:
    tree = ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))
    fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    calls = [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(".run_neighbour_tests")
    ]
    # NF-2026-02734: the stage's ``run_subset`` runner is built by
    # ``_sweep.subset_runner``, so the accept site keeps exactly one inline call.
    [call] = [
        node for node in calls
        if any(kw.arg == "finalization_reuse" for kw in node.keywords)
    ]
    assert len(calls) == 1
    keywords = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    # NF-2026-02717: ``validation_reuse`` itself without a correction; across one the
    # finalizer's own record, with the corrected paths counting as changed.
    assert keywords["finalization_reuse"] == (
        "_neighbour_finalization_reuse(terminal_review, validation_reuse, correction_record)"
    )
    assert keywords["corrected_paths"] == "_correction_paths(correction_record)"
    assert keywords["combined_tree"] == "combined_tree"
    assert keywords["request_id"] == "getattr(workspace, 'request_id', None)"
    assert keywords["workspace"] == "union_workspace"
    assert keywords["candidate_paths"] == "changed"


# --- real git (skipped where native git cannot read its cwd, NF-2026-01044) ------------


def _real_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ).stdout.strip()


_NATIVE_GIT_CWD_SKIP = (
    "NF-2026-01044: native git cannot read its cwd inside the AppContainer "
    "validation lane; host/CI run it"
)


@pytest.fixture()
def repo(tree: Path, request: pytest.FixtureRequest) -> Path:
    try:  # the shared session probe, where the repository conftest provides it
        request.getfixturevalue("native_git_cwd_or_skip")
    except pytest.FixtureLookupError:
        pass  # a checkout without it: the measured cwd failure below decides
    try:
        _real_git(tree, "init", "-q")
    except subprocess.CalledProcessError as exc:
        if "current working directory" in str(exc.stderr or "").casefold():
            pytest.skip(_NATIVE_GIT_CWD_SKIP)
        raise
    _real_git(tree, "config", "user.email", "test@example.com")
    _real_git(tree, "config", "user.name", "AIWorkHub Test")
    _real_git(tree, "config", "core.autocrlf", "false")
    _real_git(tree, "add", "-A")
    _real_git(tree, "commit", "-q", "-m", "base")
    return tree


def _commit(repo: Path, relative: str, text: str) -> str:
    _write(repo, relative, text)
    _real_git(repo, "add", "-A")
    _real_git(repo, "commit", "-q", "-m", relative)
    return _real_git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("changed", "rerun"), [("src/pkg/spare.py", set()), ("src/pkg/beta.py", {_BETA})]
)
def test_real_git_diff_drives_the_rerun(repo: Path, changed: str, rerun: set[str]) -> None:
    finalization = _real_git(repo, "rev-parse", "HEAD")
    accept = _commit(repo, changed, "X = 2\n")
    evidence, runner = _accept(repo, _reuse(repo, finalization), accept_oid=accept)
    assert (_ran(runner) if runner.commands else set()) == rerun
    assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE
    assert evidence["changed_paths"] == [changed]
