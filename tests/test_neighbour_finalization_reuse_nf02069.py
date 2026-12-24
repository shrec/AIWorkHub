"""NF-2026-02069: neighbours run at finalization with an explicit width; accept reuses them."""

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
from aiworkhub import process_launcher_validation as validation
from aiworkhub import quality_reviewer
from aiworkhub.worker_workspace import WorkspaceError

_DECLARED = "python -m pytest tests/test_declared.py -q"
_AUTHORITY = {"allowed_writes": ["src/aiworkhub/engine.py"], "validation": [_DECLARED]}
_CANDIDATE = ["src/aiworkhub/engine.py"]
_TESTS = ("tests/test_b.py", "tests/test_a.py")
_SELECTION = neighbours.NeighbourSelection(
    tests=_TESTS, reason="", limit=12,
    production_paths=("src/aiworkhub/engine.py",), related_count=2,
)
_GREEN = {"returncode": 0, "timed_out": False, "stdout_tail": "2 passed"}
_RED = {"returncode": 1, "timed_out": False, "stdout_tail": "boom"}


def _cores(monkeypatch: pytest.MonkeyPatch, count: int | None) -> None:
    from aiworkhub import host_heavy_slots, parallelism, platform_io

    monkeypatch.setattr(neighbours.os, "cpu_count", lambda: count)
    # NF-2026-02434: the width is also bounded by the host's cores and memory;
    # pin both so the result does not depend on the machine running the test.
    monkeypatch.setattr(parallelism, "get_cpu_capacity", lambda: count or 1)
    monkeypatch.setattr(platform_io, "available_memory_bytes", lambda *a, **k: 1 << 40)
    # NF-2026-02617: unmeasured host CPU keeps the fixed per-run width.
    monkeypatch.setattr(host_heavy_slots, "run_cpu_busy", lambda *a, **k: None)


# --- the explicit width ---------------------------------------------------------------


def _files(count: int) -> list[str]:
    return [f"tests/test_n{index:02d}.py" for index in range(count)]


@pytest.mark.parametrize(
    ("cores", "files", "width"),
    [
        (16, 12, 4), (16, 20, 4), (16, 3, 3),
        (4, 12, 2), (4, 1, 1),
        (1, 12, 1), (None, 12, 1), (2, 12, 1), (8, 12, 2),
    ],
)
def test_width_is_slot_core_budget_capped_by_files(
    monkeypatch: pytest.MonkeyPatch, cores: int | None, files: int, width: int
) -> None:
    _cores(monkeypatch, cores)
    tests = _files(files)
    assert neighbours.neighbour_width(tests) == width
    command = neighbours.neighbour_command(tests)
    assert command == (
        f"python -m pytest -n {width} -rfEs --rootdir=. --config-file=pyproject.toml "
        + " ".join(tests)
        + " -q"
    )
    assert command.count(" -n ") == 1


def test_width_counts_distinct_files_not_node_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    _cores(monkeypatch, 16)
    nodes = ["tests/test_a.py::test_x", "tests/test_a.py::test_y", "tests/test_b.py"]
    assert neighbours.neighbour_width(nodes) == 2


def test_cores_are_sampled_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    tests = _files(12)
    _cores(monkeypatch, 16)
    assert " -n 4 " in neighbours.neighbour_command(tests)
    _cores(monkeypatch, 4)
    assert " -n 2 " in neighbours.neighbour_command(tests)


def test_serial_keeps_n_zero_and_no_second_width(monkeypatch: pytest.MonkeyPatch) -> None:
    _cores(monkeypatch, 16)
    command = neighbours.neighbour_command(list(_TESTS), serial=True)
    assert command == (
        "python -m pytest -n 0 -rfEs --rootdir=. --config-file=pyproject.toml"
        " tests/test_b.py tests/test_a.py -q"
    )
    assert command.count("-n ") == 1


# --- finalization -----------------------------------------------------------------------


class _Snapshot:
    """Fake run_full_snapshot_validations collaborators; records every call."""

    def __init__(self, tmp_path: Path, *, declared: dict[str, Any], neighbour: Any) -> None:
        self.workspace = SimpleNamespace(
            request_id="req-1", repo=tmp_path / "repo", base_oid="b" * 40,
            path=tmp_path / "ws", home=tmp_path / "home",
        )
        self.snapshot = SimpleNamespace(
            request_id="req-1", repo=tmp_path / "repo", base_oid="s" * 40,
            path=tmp_path / "snap", home=tmp_path / "snap-home",
        )
        self.declared = declared
        self.neighbour = neighbour
        self.runs: list[tuple[Any, list[str]]] = []
        self.cleaned = 0

    def create(self, _workspace: Any, _authority: Any, _candidate: Any) -> Any:
        return self.snapshot, {"merged_paths": {}}

    def cleanup(self, *_args: Any) -> None:
        self.cleaned += 1

    def run_validations(self, workspace: Any, commands: list[str], **_route: Any) -> Any:
        self.runs.append((workspace, list(commands)))
        if commands == [_DECLARED]:
            return [{"command": _DECLARED, **self.declared}]
        if isinstance(self.neighbour, BaseException):
            raise self.neighbour
        return [{"command": commands[0], **self.neighbour}]

    def call(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return validation.run_full_snapshot_validations(
            self.workspace, _AUTHORITY, {}, _CANDIDATE,
            create_snapshot=self.create,
            cleanup_workspace=self.cleanup,
            run_validations=self.run_validations,
            route_resolver=lambda _metadata: {},
            baseline_comparer=lambda *_a, **_k: [],
        )


class _Select:
    def __init__(self, selection: neighbours.NeighbourSelection) -> None:
        self.selection = selection
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, repo: Any, changed: Any, commands: Any, **_kw: Any) -> Any:
        self.calls.append((repo, list(changed), list(commands)))
        return self.selection


@pytest.fixture()
def select(monkeypatch: pytest.MonkeyPatch) -> _Select:
    _cores(monkeypatch, 16)
    fake = _Select(_SELECTION)
    monkeypatch.setattr(neighbours, "select_neighbour_tests", fake)
    return fake


def test_green_finalization_records_neighbour_evidence_in_the_snapshot(
    tmp_path: Path, select: _Select
) -> None:
    fake = _Snapshot(tmp_path, declared=_GREEN, neighbour=_GREEN)
    # NF-2026-01001: the pin names the snapshot tree's own config file.
    fake.snapshot.path.mkdir()
    (fake.snapshot.path / "pyproject.toml").write_text("", encoding="utf-8")
    rows, record = fake.call()
    assert rows[0]["command"] == _DECLARED
    assert record["validations_all_passed"] is True
    evidence = record["neighbour_tests"]
    assert evidence["passed"] is True
    assert evidence["selected"] == list(_TESTS)
    # NF-2026-02740: the finalization run no longer loads the test-impact recorder.
    assert evidence["command"] == (
        "python -m pytest -n 2 -rfEs"
        " --rootdir=. --config-file=pyproject.toml tests/test_b.py tests/test_a.py -q"
    )
    assert isinstance(evidence["duration_seconds"], float)
    assert "neighbour_flaky_rerun" not in evidence
    # Selected against the canonical repo, run once in the same snapshot, same runner.
    assert select.calls == [(fake.workspace.repo, _CANDIDATE, [_DECLARED])]
    assert [(ws, cmds) for ws, cmds in fake.runs] == [
        (fake.snapshot, [_DECLARED]), (fake.snapshot, [evidence["command"]]),
    ]
    assert fake.cleaned == 1


def test_failed_declared_validation_runs_no_neighbours(
    tmp_path: Path, select: _Select
) -> None:
    fake = _Snapshot(tmp_path, declared=_RED, neighbour=_GREEN)
    _rows, record = fake.call()
    assert record["validations_all_passed"] is False
    assert "neighbour_tests" not in record
    assert select.calls == [] and len(fake.runs) == 1


def test_empty_selection_runs_no_neighbours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, select: _Select
) -> None:
    select.selection = neighbours.NeighbourSelection(tests=(), reason="no_related_tests", limit=12)
    fake = _Snapshot(tmp_path, declared=_GREEN, neighbour=_GREEN)
    _rows, record = fake.call()
    assert "neighbour_tests" not in record
    assert len(select.calls) == 1 and len(fake.runs) == 1


_NAMED_RED = {
    "returncode": 1,
    "timed_out": False,
    "stdout_tail": "FAILED tests/test_a.py::test_x - AssertionError: boom",
    "pytest_failure_digest": {
        "failures": [{"test": "tests/test_a.py::test_x", "kind": "failed", "message": "boom"}],
        "omitted": 0,
    },
}


@pytest.mark.parametrize(
    ("neighbour", "kind"),
    [
        (_NAMED_RED, neighbours.FAILURE_KIND_TEST),
        # A red run naming no failed test is no test verdict (NF-2026-02436 rework).
        (_RED, neighbours.FAILURE_KIND_UNRUNNABLE),
        (WorkspaceError("validation_environment_blocked:x"), neighbours.FAILURE_KIND_UNRUNNABLE),
        (RuntimeError("runner crashed"), neighbours.FAILURE_KIND_UNRUNNABLE),
    ],
    ids=["red_rows_named", "red_rows_unnamed", "workspace_error", "unexpected_error"],
)
def test_red_or_erroring_neighbours_are_recorded_then_routed(
    tmp_path: Path, select: _Select, neighbour: Any, kind: str
) -> None:
    # NF-2026-02436: recorded by run_finalization_neighbours, then raised by the
    # finalization so the card never reaches review_ready on a red run.
    fake = _Snapshot(tmp_path, declared=_GREEN, neighbour=neighbour)
    with pytest.raises(WorkspaceError) as caught:
        fake.call()
    is_test_verdict = isinstance(caught.value, validation.ValidationRunError)
    assert is_test_verdict is (kind == neighbours.FAILURE_KIND_TEST)
    prefix = (
        "validation_failed:" + neighbours.FINALIZATION_FAILURE_PREFIX
        if is_test_verdict else neighbours.FINALIZATION_UNRUNNABLE_PREFIX
    )
    assert str(caught.value).startswith(prefix)
    assert f'"failure_kind": "{kind}"' in str(caught.value)
    assert fake.cleaned == 1


# --- accept-time reuse -------------------------------------------------------------------


def _finalizer_record(**neighbour: Any) -> dict[str, Any]:
    evidence = {"selected": list(_TESTS), "command": "c", "passed": True, **neighbour}
    return {
        "schema_id": "aiworkhub.full_validation_snapshot.v1",
        "request_id": "req-1",
        "source_base_oid": "b" * 40,
        "tree_identity_sha256": "id-1",
        "validations_all_passed": True,
        "neighbour_tests": evidence,
    }


def _terminal(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "evidence": {
            "validation": [{"command": _DECLARED, "returncode": 0, "timed_out": False}],
            "quality_gate": {"full_validation_snapshot": record},
        }
    }


def _union(monkeypatch: pytest.MonkeyPatch, identity: str, reuse: Any) -> tuple[Any, list[int]]:
    """The accept's union decision, through the real run_union_validations_once."""
    monkeypatch.setattr(validation, "combined_tree_identity", lambda *a, **k: identity)
    ran: list[int] = []

    def run_declared() -> list[dict[str, Any]]:
        ran.append(1)
        return [{"command": _DECLARED, "returncode": 0, "timed_out": False}]

    workspace = SimpleNamespace(request_id="req-1", repo="repo", base_oid="b" * 40)
    _rows, union_reuse = validation.run_union_validations_once(
        workspace, _AUTHORITY, {}, _CANDIDATE,
        combined_tree={"merged_paths": {}}, snapshot_base_oid="s" * 40,
        run_declared=run_declared, route_resolver=lambda _m: {}, reuse=reuse,
    )
    return union_reuse, ran


def _accept_neighbours(finalizer_reuse: Any, union_reuse: Any) -> tuple[Any, list[int]]:
    """Mirror of the accept call site: reuse first, else run_neighbour_tests."""
    calls: list[int] = []

    def run(_ws: Any, _authority: Any, _meta: Any) -> list[dict[str, Any]]:
        calls.append(1)
        return [{"command": "x", "returncode": 0, "timed_out": False}]

    evidence = neighbours.reused_finalization_neighbours(
        finalizer_reuse, union_reuse, _SELECTION
    ) or neighbours.run_neighbour_tests(
        _SELECTION, _AUTHORITY, run=run, workspace="union", route_metadata={}
    )
    return evidence, calls


def test_matching_identity_and_selection_reuses_finalization_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = _finalizer_record()
    finalizer_reuse = accept_review._finalizer_validation_reuse(
        _terminal(record), correction_record=None
    )
    union_reuse, ran = _union(monkeypatch, "id-1", finalizer_reuse)
    assert ran == []  # the declared validations were reused too
    evidence, calls = _accept_neighbours(finalizer_reuse, union_reuse)
    assert calls == []
    assert evidence["reused_from"] == "finalization"
    assert evidence["selected"] == list(_TESTS) and evidence["passed"] is True


def test_differing_identity_runs_neighbours(monkeypatch: pytest.MonkeyPatch) -> None:
    finalizer_reuse = accept_review._finalizer_validation_reuse(
        _terminal(_finalizer_record()), correction_record=None
    )
    union_reuse, ran = _union(monkeypatch, "id-2", finalizer_reuse)
    assert ran == [1]
    evidence, calls = _accept_neighbours(finalizer_reuse, union_reuse)
    assert calls == [1] and "reused_from" not in evidence


@pytest.mark.parametrize(
    "record",
    [
        {**_finalizer_record(), "neighbour_tests": None},
        {key: value for key, value in _finalizer_record().items() if key != "neighbour_tests"},
        _finalizer_record(passed=False),
        _finalizer_record(passed="true"),
        _finalizer_record(selected=["tests/test_a.py", "tests/test_b.py"]),
        _finalizer_record(selected=["tests/test_b.py"]),
    ],
    ids=["none", "missing", "red", "not_strict_true", "reordered", "subset"],
)
def test_missing_red_or_different_selection_runs_neighbours(
    monkeypatch: pytest.MonkeyPatch, record: dict[str, Any]
) -> None:
    finalizer_reuse = accept_review._finalizer_validation_reuse(
        _terminal(record), correction_record=None
    )
    union_reuse, ran = _union(monkeypatch, "id-1", finalizer_reuse)
    assert ran == []
    evidence, calls = _accept_neighbours(finalizer_reuse, union_reuse)
    assert calls == [1] and "reused_from" not in evidence


def test_manager_correction_runs_neighbours(monkeypatch: pytest.MonkeyPatch) -> None:
    finalizer_reuse = accept_review._finalizer_validation_reuse(
        _terminal(_finalizer_record()), correction_record={"paths": _CANDIDATE}
    )
    assert finalizer_reuse is None
    union_reuse, ran = _union(monkeypatch, "id-1", finalizer_reuse)
    assert ran == [1]
    evidence, calls = _accept_neighbours(finalizer_reuse, union_reuse)
    assert calls == [1] and "reused_from" not in evidence


def test_empty_accept_selection_never_reuses() -> None:
    reuse = {"full_validation_snapshot": _finalizer_record(), "validations": []}
    empty = neighbours.NeighbourSelection(tests=(), reason="x", limit=12)
    assert neighbours.reused_finalization_neighbours(reuse, dict(reuse), empty) is None


def test_accept_site_tries_reuse_before_running() -> None:
    # NF-2026-03118: the accept site tries exact reuse of both records and the selection
    # first, and only when it misses makes today's ``run_neighbour_tests`` call inline.
    tree = ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))
    fn = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "accept_review"
    )
    [exact] = [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("reused_finalization_neighbours")
    ]
    assert [ast.unparse(arg) for arg in exact.args] == [
        "validation_reuse", "union_validation_reuse", "neighbour_selection",
    ]
    [inline] = [
        node for node in ast.walk(fn)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).endswith("run_neighbour_tests")
    ]
    assert (exact.lineno, exact.col_offset) < (inline.lineno, inline.col_offset)


# --- NF-2026-03124: kept-behaviour tests moved from the deleted partial-reuse files ----
# An accept's neighbour stage either reuses an exact green finalization record or runs
# the whole selection once; nothing narrows the run to a subset.

_STAGE_CARD = {"allowed_writes": [], "validation": ["python -m pytest tests/test_declared.py -q"]}
_STAGE_TESTS = ("tests/test_ranked.py", "tests/test_inv.py", "tests/test_direct.py")
_STAGE_SELECTION = neighbours.NeighbourSelection(
    tests=_STAGE_TESTS, reason="", limit=12, invariant=("tests/test_inv.py",),
    direct=("tests/test_direct.py",), direct_added=1, lane=neighbours.LANE_STRUCTURAL,
)


@pytest.fixture()
def stage_tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    for relative in (*_STAGE_TESTS, "tests/test_declared.py"):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    return root


class _StageRunner:
    def __init__(self) -> None:
        self.commands: list[str] = []

    def __call__(self, _ws: Any, authority: Any, _meta: Any) -> list[dict[str, Any]]:
        [command] = authority["validation"]
        self.commands.append(command)
        return [{"command": command, **_GREEN}]

    def ran(self) -> set[str]:
        assert len(self.commands) == 1  # one run, never a queue or a subset
        return {token for token in self.commands[0].split() if token.startswith("tests/")}


def _exact_reuse(selected: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, Any]]:
    """A green finalization record of this tree and selection, and the union reusing it."""
    reuse = {
        "full_validation_snapshot": {
            "request_id": "req-03124",
            "tree_identity_sha256": "id-1",
            "neighbour_tests": {
                "selected": list(selected), "command": "c", "passed": True,
                "closure_covers_selected": False,
            },
        },
        "validations": [{"command": "x", "returncode": 0, "timed_out": False}],
    }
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
) -> tuple[dict[str, Any], _StageRunner]:
    """The accept's stage as accept_review writes it: exact reuse, else one inline run."""
    runner = _StageRunner()
    exact = neighbours.reused_finalization_neighbours(reuse, union, selection)
    if exact is not None:
        return {**dict(exact), "neighbour_stage_path": "reused_finalization_exact"}, runner
    inline = neighbours.run_neighbour_tests(
        selection, _STAGE_CARD, run=runner,
        workspace=SimpleNamespace(repo=tree, path=tree, base_oid="b" * 40), route_metadata={},
    )
    return {**dict(inline), "neighbour_stage_path": "inline"}, runner


def test_an_exact_finalization_record_is_reused_and_nothing_runs(stage_tree: Path) -> None:
    reuse, union = _exact_reuse(_STAGE_SELECTION.tests)
    evidence, runner = _neighbour_stage(stage_tree, _STAGE_SELECTION, reuse, union)
    assert evidence["neighbour_stage_path"] == "reused_finalization_exact"
    assert evidence["reused_from"] == neighbours.FINALIZATION_REUSE_SOURCE
    assert evidence["passed"] is True
    assert runner.commands == []


@pytest.mark.parametrize("variant", ["red_record", "other_selection", "head_moved", "no_record"])
def test_anything_else_runs_the_whole_selection_once_inline(
    stage_tree: Path, variant: str
) -> None:
    reuse: dict[str, Any] | None
    union: dict[str, Any] | None
    reuse, union = _exact_reuse(_STAGE_SELECTION.tests)
    record = reuse["full_validation_snapshot"]["neighbour_tests"]
    if variant == "red_record":
        record["passed"] = False
    elif variant == "other_selection":
        record["selected"] = ["tests/test_ranked.py"]
    elif variant == "head_moved":
        union["tree_identity_receipt"] = {"head_moved": True}
    else:
        reuse, union = None, None
    evidence, runner = _neighbour_stage(stage_tree, _STAGE_SELECTION, reuse, union)
    assert evidence["neighbour_stage_path"] == "inline"
    assert runner.ran() == set(_STAGE_SELECTION.tests)
    assert evidence["selected"] == list(_STAGE_SELECTION.tests)
    assert "reused_from" not in evidence


def test_a_selection_with_deferred_tests_queues_nothing_after_the_promotion(
    stage_tree: Path,
) -> None:
    selection = neighbours.NeighbourSelection(
        tests=("tests/test_ranked.py",), reason="", limit=1,
        deferred_tests=("tests/test_direct.py",),
    )
    evidence, runner = _neighbour_stage(stage_tree, selection, None, None)
    assert evidence["neighbour_stage_path"] == "inline"
    assert runner.ran() == {"tests/test_ranked.py"}  # the deferred test is neither run nor queued
    assert not (stage_tree / ".aiworkhub" / "runtime" / _SWEEP_DIR).exists()
    source = Path(accept_review.__file__).read_text(encoding="utf-8")
    assert "neighbour_sweep" not in source
    assert "after_promotion(" not in source


def _accept_review_ast() -> ast.Module:
    return ast.parse(Path(accept_review.__file__).read_text(encoding="utf-8"))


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
    # The inline run hands the stage nothing a subset could be planned from.
    [inline] = [
        node for node in ast.walk(stage)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == "accept_neighbour_tests.run_neighbour_tests"
    ]
    assert sorted(keyword.arg or "" for keyword in inline.keywords) == [
        "route_metadata", "run", "workspace",
    ]


def test_closure_covers_selected_compares_the_file_part_of_a_node_id() -> None:
    module = ast.parse(Path(validation.__file__).read_text(encoding="utf-8"))
    [value] = [
        node.value
        for node in ast.walk(module)
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0]) == "neighbours['closure_covers_selected']"
    ]
    assert "str(test).split('::', 1)[0] in closure" in ast.unparse(value)


def test_the_sparse_tree_closure_reaches_a_fixpoint_through_package_inits(
    tmp_path: Path,
) -> None:
    files = {
        "src/pkg/__init__.py": "",
        "src/pkg/spare.py": "S = 1\n",
        "src/pkg/beta.py": "B = 1\n",
        "tests/pkgd/__init__.py": "from pkg import spare  # noqa: F401\n",
        "tests/pkgd/test_delta.py": "def test_d():\n    assert True\n",
    }
    for relative, text in files.items():
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    closure = neighbours._test_input_closure(tmp_path, "tests/pkgd/test_delta.py")
    expected = {
        "tests/pkgd/test_delta.py", "tests/pkgd/__init__.py", "src/pkg/spare.py",
        "src/pkg/__init__.py",
    }
    assert expected <= closure
    assert "src/pkg/beta.py" not in closure
    with pytest.raises(ValueError, match="closure_unavailable:tests/missing.py:missing"):
        neighbours._test_input_closure(tmp_path, "tests/missing.py")


# --- a certain reviewer refusal before the neighbour stage (NF-2026-02667) -------------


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


# --- NF-2026-03118: a stale hold file of an older version holds nothing ---------------

# The removed background sweep's names are assembled, never spelled, so no file names them.
_HOLD_KEY = "_".join(("auto", "accept", "hold"))
_SWEEP_DIR = "_".join(("post", "accept", "neighbour", "sweep"))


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
