"""NF-2026-02607: a finalization replay resumes the neighbour stage from its red record.

A validation-only replay / finalization retry of the same candidate re-runs only the
nodes the prior red record charged plus the tests whose inputs changed since that
record; any doubt runs the full selection and names why under
``partial_reuse_declined``. Native git is never needed: ``worker_workspace._run`` is a
fake answering exactly the ``rev-parse`` and ``diff`` shapes the plan issues, the tree
is plain files under ``tmp_path`` and the pytest runner is a stand-in recording which
tests it was asked to run.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import accept_neighbour_tests as neighbours
from aiworkhub.worker_workspace import WorkspaceError

_TESTS = tuple(f"tests/test_n{index}.py" for index in range(6))
_FAILED = ["tests/test_n0.py::test_a", "tests/test_n2.py::test_a", "tests/test_n4.py::test_a"]
_SELECTION = neighbours.NeighbourSelection(tests=_TESTS, reason="", limit=len(_TESTS))
_DECLARED = "python -m pytest tests/test_declared.py -q"
_CARD = {"allowed_writes": [], "validation": [_DECLARED], "task_id": "t-1"}
_REQUEST = "req-1"
_CANDIDATE = ("src/pkg/cand.py",)
_PRIOR_OID = "a" * 40
_NOW_OID = "b" * 40
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "1 passed"}


def _files() -> dict[str, str]:
    files = {
        "pyproject.toml": "",
        "src/pkg/__init__.py": "",
        "src/pkg/cand.py": "C = 1\n",
    }
    for index, test in enumerate(_TESTS):
        files[f"src/pkg/m{index}.py"] = f"V = {index}\n"
        files[test] = f"from pkg import m{index}\n\n\ndef test_a():\n    assert m{index}.V >= 0\n"
    return files


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for relative, text in _files().items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return root


class _Git:
    """``worker_workspace._run`` for the rev-parse and diff calls the plan issues."""

    def __init__(self) -> None:
        self.diff: list[tuple[str, str]] = []
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        argv = list(argv)
        self.calls.append(argv)
        if argv[:4] == ["git", "rev-parse", "--verify", "--quiet"] and len(argv) == 5:
            oid = argv[4].removesuffix("^{commit}")
            known = oid in {_PRIOR_OID, _NOW_OID}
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
    monkeypatch.setattr(neighbours, "select_neighbour_tests", lambda *_a, **_k: _SELECTION)
    monkeypatch.setattr(neighbours, "record_impact_shard", lambda *_a, **_k: {"path": None})
    monkeypatch.setattr(neighbours, "discard_impact_shard", lambda *_a, **_k: {"path": None})

    @contextmanager
    def no_base(_workspace: Any, _card: Any) -> Iterator[Any]:
        raise WorkspaceError("no_base_in_this_test")
        yield  # pragma: no cover

    monkeypatch.setattr(neighbours, "base_commit_workspace", no_base)
    return fake


class _Runner:
    """The neighbour runner: red for the nodes in ``red``, green otherwise."""

    def __init__(self, red: frozenset[str] = frozenset(), *, unnamed: int = 0) -> None:
        self.red = red
        self.unnamed = unnamed  # red nodes the totals count but no summary line names
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        tests = _tokens(command)
        failed = [test for test in tests if test in self.red]
        if not failed:
            return [{"command": command, **_GREEN}]
        lines = [f"FAILED {test} - assert 0" for test in failed]
        red = len(failed) + self.unnamed
        totals = f"{red} failed, {max(0, len(tests) - red)} passed in 0.10s"
        return [{
            "command": command, "returncode": 1, "timed_out": False,
            "stdout_tail": "\n".join([*lines, f"==== {totals} ===="]) + "\n",
        }]


def _tokens(command: str) -> list[str]:
    return [token for token in command.split() if token.startswith("tests/")]


def _ran(runner: _Runner) -> set[str]:
    assert len(runner.commands) == 1, runner.commands
    return set(_tokens(runner.commands[0]))


def _prior(
    tree: Path,
    *,
    failed: list[Any] | None = None,
    request_id: str = _REQUEST,
    **record: Any,
) -> dict[str, Any]:
    """A prior finalization reuse whose neighbour record is red on ``tree`` as it is now."""
    names = list(_FAILED if failed is None else failed)
    neighbour: dict[str, Any] = {
        "selected": list(_TESTS),
        "passed": False,
        "failure_kind": neighbours.FAILURE_KIND_TEST,
        "failed": names,
        "failed_count": len(names),
        "base_red": False,
        "validation": [{"command": "c", "returncode": 1, "timed_out": False}],
        neighbours.CANDIDATE_DIGESTS_KEY: neighbours.candidate_digests(tree, _CANDIDATE),
        neighbours.RED_RESUME_BASIS_KEY: {"complete": True},
    }
    neighbour.update(record)
    return {
        "full_validation_snapshot": {
            "request_id": request_id,
            "snapshot_base_oid": _PRIOR_OID,
            "combined_tree": {"canonical_delta_paths": []},
            "neighbour_tests": neighbour,
        },
    }


def _finalize(
    tree: Path, prior: Any, runner: _Runner, *, base_oid: str = _PRIOR_OID
) -> dict[str, Any]:
    workspace = SimpleNamespace(repo=tree, path=tree, base_oid=base_oid)
    evidence = neighbours.run_finalization_neighbours(
        tree, list(_CANDIDATE), _CARD, [_DECLARED], run=runner, workspace=workspace,
        route_metadata={}, request_id=_REQUEST,
        prior=prior, combined_tree={"canonical_delta_paths": []},
    )
    assert evidence is not None
    return evidence


# --- resume ------------------------------------------------------------------------


def test_unchanged_candidate_and_tree_runs_only_the_three_failed_nodes(
    tree: Path, git: _Git
) -> None:
    runner = _Runner()
    evidence = _finalize(tree, _prior(tree), runner)
    assert _ran(runner) == set(_FAILED)
    assert evidence["passed"] is True
    assert evidence["reused_from"] == neighbours.RED_RESUME_SOURCE
    assert evidence["rerun_tests"] == _FAILED and evidence["rerun_count"] == 3
    assert evidence["reused_tests"] == [_TESTS[1], _TESTS[3], _TESTS[5]]
    assert evidence["reused_count"] == 3 and evidence["resumed_failed"] == _FAILED
    assert evidence["selected"] == list(_TESTS)
    assert evidence["changed_path_count"] == 0
    assert neighbours.PARTIAL_REUSE_DECLINED_KEY not in evidence
    # NF-2026-02740: finalization records no impact shard; the post-accept sweep does.
    shard = evidence[neighbours.IMPACT_SHARD_KEY]
    assert shard["reason"] == "not_recorded:post_accept_sweep"
    assert [call for call in git.calls if call[1] == "diff"] == []


def test_a_changed_input_pulls_its_dependent_test_back(tree: Path, git: _Git) -> None:
    git.diff = [("M", "src/pkg/m1.py")]
    runner = _Runner()
    evidence = _finalize(tree, _prior(tree), runner, base_oid=_NOW_OID)
    assert _ran(runner) == {*_FAILED, _TESTS[1]}
    assert evidence["rerun_tests"] == [_FAILED[0], _TESTS[1], _FAILED[1], _FAILED[2]]
    assert evidence["reused_tests"] == [_TESTS[3], _TESTS[5]]
    assert evidence["changed_paths"] == ["src/pkg/m1.py"]
    assert evidence["finalization_base_oid"] == _PRIOR_OID
    assert evidence["accept_base_oid"] == _NOW_OID


def test_a_changed_input_of_a_failed_test_reruns_that_whole_file(
    tree: Path, git: _Git
) -> None:
    git.diff = [("M", "src/pkg/m2.py")]
    runner = _Runner()
    evidence = _finalize(tree, _prior(tree), runner, base_oid=_NOW_OID)
    assert _ran(runner) == {_FAILED[0], _TESTS[2], _FAILED[2]}
    assert evidence["reused_count"] == 3


def test_a_red_subset_stays_red_and_its_record_resumes_again(tree: Path, git: _Git) -> None:
    runner = _Runner(red=frozenset({_FAILED[0]}))
    record = _finalize(tree, _prior(tree), runner)
    assert record["passed"] is False
    assert record["failure_kind"] == neighbours.FAILURE_KIND_TEST
    assert record["failed"] == [_FAILED[0]] and record["failed_count"] == 1
    assert record["reused_from"] == neighbours.RED_RESUME_SOURCE
    assert record["rerun_count"] == 3 and record["reused_count"] == 3
    assert record[neighbours.CANDIDATE_DIGESTS_KEY] == neighbours.candidate_digests(
        tree, _CANDIDATE
    )
    assert record[neighbours.RED_RESUME_BASIS_KEY]["complete"] is True
    # The record it left resumes the next replay from exactly its one red node.
    again = _Runner()
    prior = _prior(tree)
    prior["full_validation_snapshot"]["neighbour_tests"] = record
    evidence = _finalize(tree, prior, again)
    assert _ran(again) == {_FAILED[0]}
    assert evidence["passed"] is True and evidence["reused_count"] == len(_TESTS) - 1


def test_a_full_red_run_records_a_complete_basis(tree: Path, git: _Git) -> None:
    record = _finalize(tree, None, _Runner(red=frozenset({_TESTS[0]})))
    assert record["passed"] is False and record["failed"] == [_TESTS[0]]
    assert record[neighbours.RED_RESUME_BASIS_KEY]["complete"] is True
    assert neighbours.PARTIAL_REUSE_DECLINED_KEY not in record  # no resume was asked


def test_red_totals_over_the_named_nodes_record_an_incomplete_basis(
    tree: Path, git: _Git
) -> None:
    # The full run's tail names 1 failed node, its totals count 3: two red nodes are
    # unnamed, so nothing it did not name may be reused as green.
    record = _finalize(tree, None, _Runner(red=frozenset({_TESTS[0]}), unnamed=2))
    assert record["passed"] is False
    assert record[neighbours.RED_RESUME_BASIS_KEY] == {"complete": False}
    prior = _prior(tree)
    prior["full_validation_snapshot"]["neighbour_tests"] = record
    runner = _Runner()
    _assert_full_run(_finalize(tree, prior, runner), runner, "prior_red_failed_truncated")


def test_files_the_red_run_skipped_or_never_ran_rerun_whole(tree: Path, git: _Git) -> None:
    basis = {
        "complete": True,
        "skipped_neighbours": [{"test": _TESTS[3], "nodes": [], "reasons": ["host only"]}],
        "unexecuted_unknown": [_TESTS[5]],
    }
    runner = _Runner()
    evidence = _finalize(tree, _prior(tree, **{neighbours.RED_RESUME_BASIS_KEY: basis}), runner)
    assert _ran(runner) == {*_FAILED, _TESTS[3], _TESTS[5]}
    assert evidence["reused_tests"] == [_TESTS[1]]


# --- any doubt: the full selection, naming why ----------------------------------------


def _assert_full_run(evidence: dict[str, Any], runner: _Runner, cause: str) -> None:
    assert _ran(runner) == set(_TESTS)
    assert "reused_from" not in evidence
    declined = evidence[neighbours.PARTIAL_REUSE_DECLINED_KEY]
    assert declined.startswith(cause), declined


def test_a_candidate_digest_mismatch_runs_everything(tree: Path, git: _Git) -> None:
    prior = _prior(tree)
    (tree / _CANDIDATE[0]).write_text("C = 2\n", encoding="utf-8")
    runner = _Runner()
    _assert_full_run(_finalize(tree, prior, runner), runner, "candidate_delta_changed")


@pytest.mark.parametrize(
    ("change", "cause"),
    [
        (lambda prior: prior.update(full_validation_snapshot={"request_id": _REQUEST}),
         "no_prior_neighbour_record"),
        (lambda prior: prior.clear(), "no_prior_neighbour_record"),
        (lambda prior: _record(prior).update(passed=True), "prior_record_not_red"),
        (lambda prior: _record(prior).update(failure_kind=neighbours.FAILURE_KIND_UNRUNNABLE),
         "prior_red_not_a_test_verdict:unrunnable"),
        (lambda prior: _record(prior).update(failed_count=25), "prior_red_failed_truncated:3/25"),
        (lambda prior: _record(prior).pop("failed_count"), "prior_red_failed_count_missing"),
        (lambda prior: _record(prior).update(failed=[]), "prior_red_names_no_failed_node"),
        (lambda prior: _record(prior).update(failed=["no node id"], failed_count=1),
         "failed_node_unparseable:no node id"),
        (lambda prior: _record(prior).update(
            failed=["tests/test_other.py::test_a"], failed_count=1),
         "failed_node_outside_selection:tests/test_other.py::test_a"),
        (lambda prior: _record(prior).update(
            validation=[{"command": "c", "returncode": 1, "timed_out": True}]),
         "prior_red_timed_out"),
        (lambda prior: _record(prior).pop(neighbours.CANDIDATE_DIGESTS_KEY),
         "candidate_delta_changed:finalization_digests_missing"),
        (lambda prior: prior["full_validation_snapshot"].update(request_id="req-other"),
         "finalization_record_of_another_request"),
        (lambda prior: prior["full_validation_snapshot"].update(snapshot_base_oid="c" * 40),
         "base_oid_unresolvable:prior_red"),
        (lambda prior: _record(prior).pop(neighbours.RED_RESUME_BASIS_KEY),
         "prior_red_incomplete"),
        (lambda prior: _record(prior).update({neighbours.RED_RESUME_BASIS_KEY: {"complete": False}}),
         "prior_red_incomplete"),
    ],
)
def test_any_doubt_runs_the_full_selection_with_a_named_reason(
    tree: Path, git: _Git, change: Any, cause: str
) -> None:
    prior = _prior(tree)
    change(prior)
    runner = _Runner()
    _assert_full_run(_finalize(tree, prior, runner), runner, cause)


def _record(prior: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = prior["full_validation_snapshot"]["neighbour_tests"]
    return record


def test_a_declined_red_run_still_names_why(tree: Path, git: _Git) -> None:
    prior = _prior(tree)
    _record(prior)["failed_count"] = 25
    runner = _Runner(red=frozenset({_TESTS[0]}))
    record = _finalize(tree, prior, runner)
    assert record["passed"] is False
    assert record[neighbours.PARTIAL_REUSE_DECLINED_KEY] == "prior_red_failed_truncated:3/25"
    assert "reused_from" not in record


# --- the launcher finds the prior record where the proven rows come from ---------------


def test_prior_neighbour_reuse_needs_a_neighbour_record() -> None:
    reuse = {"full_validation_snapshot": {"neighbour_tests": {"passed": False}}}
    assert neighbours.prior_neighbour_reuse(reuse) is reuse
    assert neighbours.prior_neighbour_reuse(None) is None
    assert neighbours.prior_neighbour_reuse({"full_validation_snapshot": {}}) is None
    assert neighbours.prior_neighbour_reuse({"validations": []}) is None


def test_the_launcher_hands_the_prior_reuse_and_snapshot_tree_to_the_neighbours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import process_launcher_validation as validation

    seen: list[dict[str, Any]] = []

    def fake_neighbours(*_args: Any, **kwargs: Any) -> None:
        seen.append(kwargs)

    monkeypatch.setattr(neighbours, "run_finalization_neighbours", fake_neighbours)
    workspace = SimpleNamespace(
        request_id=_REQUEST, repo=tmp_path / "repo", base_oid=_NOW_OID,
        path=tmp_path / "ws", home=tmp_path / "home",
    )
    snapshot = SimpleNamespace(
        request_id=_REQUEST, repo=tmp_path / "repo", base_oid=_NOW_OID,
        path=tmp_path / "snap", home=tmp_path / "snap-home",
    )
    combined = {"merged_paths": {}, "canonical_delta_paths": []}

    def call(reuse: Any) -> dict[str, Any]:
        validation.run_full_snapshot_validations(
            workspace, {"allowed_writes": list(_CANDIDATE), "validation": [_DECLARED]}, {},
            list(_CANDIDATE),
            create_snapshot=lambda *_a: (snapshot, combined),
            cleanup_workspace=lambda *_a: None,
            run_validations=lambda _ws, commands, **_k: [{"command": commands[0], **_GREEN}],
            route_resolver=lambda _metadata: {},
            baseline_comparer=lambda *_a, **_k: [],
            reuse=reuse,
        )
        return seen.pop()

    reuse = {"full_validation_snapshot": {"request_id": _REQUEST, "neighbour_tests": {}}}
    handed = call(reuse)
    assert handed["prior"] is reuse and handed["combined_tree"] is combined
    assert handed["workspace"] is snapshot
    # No prior record: the call keeps its old shape, so a stand-in keeps working.
    plain = call(None)
    assert "prior" not in plain and "combined_tree" not in plain


# --- performance metric: nodes a red replay re-runs, baseline vs delta ----------------


def _emit_metric(request: pytest.FixtureRequest, role: str, value: int) -> None:
    """One ``AIWORKHUB_METRIC`` line, relayed by conftest's ``aiworkhub_metric``.

    NF-2026-01823: a print in an xdist worker never reaches the controller's stdout,
    so the line travels as a user property and the controller prints it once. A tree
    without that conftest relay (a sparse checkout) prints it directly instead, which
    reaches stdout only in a run without xdist workers -- the gate then finds no line.
    """
    payload = {
        "metric": "finalization_replay_neighbour_nodes_rerun",
        "unit": "nodes",
        "value": float(value),
        "direction": "lower",
        "max_regression_percent": 0,
        "role": role,
    }
    line = f"AIWORKHUB_METRIC:{json.dumps(payload, sort_keys=True)}"
    try:
        record = request.getfixturevalue("aiworkhub_metric")
    except pytest.FixtureLookupError:
        capsys = request.getfixturevalue("capsys")
        with capsys.disabled():
            print(line)
        return
    record(line)


def test_metric_baseline_full_selection_rerun(
    tree: Path, git: _Git, request: pytest.FixtureRequest
) -> None:
    # The same red replay (unchanged candidate and tree, 3 of 6 nodes red) through the
    # pre-change call shape: no prior red record handed over, so the whole selection runs.
    runner = _Runner()
    evidence = _finalize(tree, None, runner)
    rerun = _ran(runner)
    assert rerun == set(_TESTS)
    assert "reused_from" not in evidence
    _emit_metric(request, "baseline", len(rerun))


def test_metric_delta_red_resume(
    tree: Path, git: _Git, request: pytest.FixtureRequest
) -> None:
    runner = _Runner()
    evidence = _finalize(tree, _prior(tree), runner)
    rerun = _ran(runner)
    assert rerun == set(_FAILED)
    assert evidence["reused_from"] == neighbours.RED_RESUME_SOURCE
    assert evidence["rerun_count"] == len(_FAILED) < len(_TESTS)
    _emit_metric(request, "delta", len(rerun))
