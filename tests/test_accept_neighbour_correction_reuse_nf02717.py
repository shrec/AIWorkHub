"""NF-2026-02717: an accept carrying a manager correction reuses the finalizer's green
neighbour run for every test the corrected paths cannot reach.

Measured: needfix-NF-2026-02710 spent neighbour_tests.inline=2076 s of a 2237 s accept
re-running the whole selection for a one-line correction. Two stacked causes: across a
correction the accept handed the neighbour stage a reuse mapping with no
``full_validation_snapshot`` (only per-row semantic reuse), and partial reuse declined
any candidate digest change. Git is a canned fake (NF-2026-01044) and the pytest runner
a stand-in recording which tests it was asked to run.
"""

from __future__ import annotations

import ast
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
_NEW = "tests/test_new.py"
_CAND = "src/pkg/cand.py"
_TESTS = (_ALPHA, _BETA, _GAMMA)
_SELECTION = neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=12)
_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}
_RED = {"returncode": 1, "timed_out": False, "stdout_tail": "boom"}
_REQUEST = "req-1"
_OID = "b" * 40
# The finalized candidate, then the manager correction: one line of it, one new test.
_FINALIZED = (_CAND,)
_CORRECTED = (_CAND, _NEW)

_FILES = {
    "pyproject.toml": "",
    "docs/readme.md": "docs\n",
    "src/pkg/__init__.py": "",
    _CAND: "C = 1\n",
    "src/pkg/beta.py": "B = 1\n",
    _ALPHA: "from pkg import cand\n\n\ndef test_a():\n    assert cand.C\n",
    _BETA: "from pkg import beta\n\n\ndef test_b():\n    assert beta.B\n",
    _GAMMA: "def test_g():\n    assert True\n",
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


@pytest.fixture(autouse=True)
def git(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """``worker_workspace._run`` answering rev-parse of ``_OID`` and an empty diff."""
    calls: list[list[str]] = []

    def fake(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        calls.append(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"]:
            oid = argv[4].removesuffix("^{commit}")
            known = oid == _OID
            return SimpleNamespace(returncode=0 if known else 1, stdout=oid if known else "")
        if argv[:2] == ["git", "diff"]:
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(f"unexpected git argv: {argv}")

    monkeypatch.setattr(neighbours._workspace, "_run", fake)
    return calls


def _finalizer_snapshot(tree: Path | None, *, passed: Any = True) -> dict[str, Any]:
    """The finalizer's snapshot of the uncorrected candidate, digests taken from ``tree``."""
    record: dict[str, Any] = {"selected": list(_TESTS), "command": "c", "passed": passed}
    if tree is not None:
        record[neighbours.CANDIDATE_DIGESTS_KEY] = neighbours.candidate_digests(tree, _FINALIZED)
    return {
        "request_id": _REQUEST,
        "snapshot_base_oid": _OID,
        "combined_tree": {"merged_paths": {}, "canonical_delta_paths": []},
        "tree_identity_sha256": "id-1",
        "neighbour_tests": record,
    }


def _reuse(tree: Path | None, **kwargs: Any) -> dict[str, Any]:
    return {
        "full_validation_snapshot": _finalizer_snapshot(tree, **kwargs),
        "validations": [{"command": "x", "returncode": 0, "timed_out": False}],
    }


def _correct(tree: Path) -> None:
    """The manager correction: one line of the candidate module and a new test file."""
    _write(tree, _CAND, "C = 2\n")
    _write(tree, _NEW, "def test_new():\n    assert True\n")


class _Runner:
    def __init__(self, row: dict[str, Any] = _GREEN) -> None:
        self.row = row
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        return [{"command": command, **self.row}]

    def ran(self) -> set[str]:
        if not self.commands:
            return set()
        assert len(self.commands) == 1
        return {token for token in self.commands[0].split() if token.startswith("tests/")}


def _accept(
    tree: Path,
    reuse: Any,
    *,
    corrected: Any = _CORRECTED,
    candidate: Any = _CORRECTED,
    selection: neighbours.NeighbourSelection = _SELECTION,
    runner: _Runner | None = None,
) -> tuple[dict[str, Any], _Runner]:
    """The accept site's inline ``run_neighbour_tests`` on the corrected union tree."""
    runner = runner or _Runner()
    evidence = neighbours.run_neighbour_tests(
        selection, _CARD, run=runner,
        workspace=SimpleNamespace(repo=tree, path=tree, base_oid=_OID), route_metadata={},
        finalization_reuse=reuse,
        combined_tree={"merged_paths": {}, "canonical_delta_paths": []},
        request_id=_REQUEST, candidate_paths=candidate, corrected_paths=corrected,
    )
    return evidence, runner


def _assert_full_run(evidence: dict[str, Any], runner: _Runner, cause: str) -> None:
    assert runner.ran() == set(_TESTS)
    assert "reused_from" not in evidence
    assert neighbours.CORRECTED_PATHS_KEY not in evidence
    declined = evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY]
    assert declined.startswith(cause), declined


# --- the reproduction ------------------------------------------------------------------


def test_a_correction_reruns_only_the_tests_its_paths_reach(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    selection = neighbours.NeighbourSelection(tests=(*_TESTS, _NEW), reason="", limit=12)
    evidence, runner = _accept(tree, reuse, selection=selection)
    # Before the fix every selected test re-ran (candidate_delta_changed).
    assert runner.ran() == {_ALPHA, _NEW}
    assert evidence["reused_from"] == neighbours.PARTIAL_REUSE_SOURCE
    assert evidence["reused_tests"] == [_BETA, _GAMMA]
    assert evidence["rerun_tests"] == [_ALPHA, _NEW]
    assert evidence["passed"] is True and evidence["selected"] == [*_TESTS, _NEW]
    assert evidence[neighbours.CORRECTED_PATHS_KEY] == sorted(_CORRECTED)
    assert evidence[neighbours.RERUN_TEST_REASONS_KEY] == {
        _ALPHA: neighbours.RERUN_REASON_CLOSURE,
        _NEW: neighbours.RERUN_REASON_NOT_PROVEN,
    }
    assert evidence[neighbours.REUSED_RECORD_KEY] == {
        "request_id": _REQUEST,
        "tree_identity_sha256": "id-1",
        "snapshot_base_oid": _OID,
        "selected_count": len(_TESTS),
    }
    assert set(evidence["changed_paths"]) == set(_CORRECTED)


def test_a_correction_no_selected_test_reaches_reuses_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    selection = neighbours.NeighbourSelection(tests=(_BETA, _GAMMA), reason="", limit=12)
    reuse["full_validation_snapshot"]["neighbour_tests"]["selected"] = [_BETA, _GAMMA]
    evidence, runner = _accept(tree, reuse, selection=selection)
    assert runner.commands == []
    assert evidence["reused_tests"] == [_BETA, _GAMMA] and evidence["rerun_tests"] == []
    assert evidence["passed"] is True and evidence[neighbours.RERUN_TEST_REASONS_KEY] == {}


def test_a_text_tier_test_reruns_with_a_named_reason(tree: Path) -> None:
    # The corrected module is in the candidate's own closure: the referencing tier re-runs.
    reuse = _reuse(tree)
    _correct(tree)
    selection = neighbours.NeighbourSelection(
        tests=_TESTS, reason="", limit=12, referencing=(_GAMMA,)
    )
    evidence, runner = _accept(tree, reuse, selection=selection)
    assert runner.ran() == {_ALPHA, _GAMMA}
    assert evidence["reused_tests"] == [_BETA]
    assert evidence[neighbours.RERUN_TEST_REASONS_KEY] == {
        _ALPHA: neighbours.RERUN_REASON_CLOSURE,
        _GAMMA: neighbours.RERUN_REASON_CANDIDATE_CLOSURE,
    }


def test_a_red_rerun_after_a_correction_still_refuses(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    with pytest.raises(WorkspaceError) as caught:
        _accept(tree, reuse, runner=_Runner(_RED))
    assert str(caught.value).startswith(neighbours.NEIGHBOUR_FAILURE_PREFIX)


# --- fail closed -----------------------------------------------------------------------


def test_a_red_recorded_neighbour_run_is_never_reused(tree: Path) -> None:
    reuse = _reuse(tree, passed=False)
    _correct(tree)
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, "no_green_finalization_record")


def test_missing_recorded_candidate_digests_rerun_everything(tree: Path) -> None:
    reuse = _reuse(None)
    _correct(tree)
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, "candidate_delta_changed:finalization_digests_missing")


def test_an_unknown_recorded_digest_reruns_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    reuse["full_validation_snapshot"]["neighbour_tests"][neighbours.CANDIDATE_DIGESTS_KEY] = {
        _CAND: None
    }
    _correct(tree)
    evidence, runner = _accept(tree, reuse)
    _assert_full_run(evidence, runner, "finalization_record_unreadable:candidate_digests")


def test_a_candidate_change_outside_the_correction_reruns_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    evidence, runner = _accept(tree, reuse, corrected=(_NEW,))
    _assert_full_run(evidence, runner, "candidate_delta_changed:outside_correction:")
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY].endswith(_CAND)


def test_an_unmappable_corrected_path_reruns_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    corrected = (*_CORRECTED, "docs/readme.md")
    evidence, runner = _accept(tree, reuse, corrected=corrected)
    _assert_full_run(evidence, runner, "unmapped_path:docs/readme.md")


def test_a_corrected_path_deleted_from_the_tree_reruns_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    evidence, runner = _accept(tree, reuse, corrected=(*_CORRECTED, "src/pkg/gone.py"))
    _assert_full_run(evidence, runner, "deleted_path:src/pkg/gone.py")


def test_a_non_canonical_corrected_path_reruns_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    evidence, runner = _accept(tree, reuse, corrected=(*_CORRECTED, "../escape.py"))
    _assert_full_run(evidence, runner, "candidate_delta_changed:correction_unreadable:")


# --- without a correction nothing changes ----------------------------------------------


def test_without_a_correction_a_changed_candidate_still_runs_everything(tree: Path) -> None:
    reuse = _reuse(tree)
    _correct(tree)
    evidence, runner = _accept(tree, reuse, corrected=None)
    _assert_full_run(evidence, runner, "candidate_delta_changed")
    assert evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY] == "candidate_delta_changed"


def test_without_a_correction_an_unchanged_candidate_reuses_without_new_fields(
    tree: Path,
) -> None:
    evidence, runner = _accept(tree, _reuse(tree), corrected=None, candidate=_FINALIZED)
    assert runner.commands == [] and evidence["reused_tests"] == list(_TESTS)
    for key in (
        neighbours.CORRECTED_PATHS_KEY,
        neighbours.RERUN_TEST_REASONS_KEY,
        neighbours.REUSED_RECORD_KEY,
    ):
        assert key not in evidence


# --- the accept site hands the neighbour stage the finalizer's record ------------------


def _terminal(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {
        "evidence": {
            "validation": [{"command": "x", "returncode": 0, "timed_out": False}],
            "quality_gate": {"full_validation_snapshot": snapshot},
        }
    }


def test_a_correction_hands_the_neighbour_stage_the_finalizer_record(tree: Path) -> None:
    snapshot = _finalizer_snapshot(tree)
    terminal = _terminal(snapshot)
    record = {"paths": [_CAND, _NEW], "created_paths": [_NEW]}
    # Across a correction the accept's own validation reuse is None: every row runs.
    corrected = accept_review._finalizer_validation_reuse(terminal, correction_record=record)
    assert corrected is None
    handed = accept_review._neighbour_finalization_reuse(terminal, corrected, record)
    assert handed is not None and handed["full_validation_snapshot"] == snapshot
    # Without a correction the accept's own validation reuse is handed on unchanged.
    own = accept_review._finalizer_validation_reuse(terminal, correction_record=None)
    assert own is not None
    assert accept_review._neighbour_finalization_reuse(terminal, own, None) is own


def test_correction_paths_union_every_touched_path() -> None:
    record = {
        "paths": ["src/b.py", "src/a.py"],
        accept_review.CREATED_PATHS_KEY: ["tests/test_new.py"],
        accept_review.DELETED_PATHS_KEY: ["src/old.py"],
    }
    assert accept_review._correction_paths(record) == [
        "src/a.py", "src/b.py", "src/old.py", "tests/test_new.py",
    ]
    assert accept_review._correction_paths(None) is None


def test_accept_site_passes_the_correction_to_the_inline_neighbour_run() -> None:
    module = ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))
    fn = next(
        node for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    [call] = [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith(".run_neighbour_tests")
    ]
    keywords = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    assert keywords["finalization_reuse"] == (
        "_neighbour_finalization_reuse(terminal_review, validation_reuse, correction_record)"
    )
    assert keywords["corrected_paths"] == "_correction_paths(correction_record)"
    # Exact reuse and the red refusal still read the accept's own validation reuse.
    [stage] = [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("accept_neighbour_stage")
    ]
    assert [ast.unparse(arg) for arg in stage.args][1] == "validation_reuse"
