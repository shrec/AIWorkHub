"""NF-2026-02797: semantic row reuse narrows the declared full CTest row.

A HEAD move or a manager correction used to rerun a CTest row in full. When the
row is the project's declared ``full_test_command``, its earlier run passed and
``native_test_impact.plan_native`` maps the changed delta completely, only the
plan's affected commands run -- under the declared row's name, the receipt
recording what ran and why. Anything the plan cannot prove runs the full row.
No cmake or ctest binary is needed: a stand-in runner records the commands.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import native_test_impact as native
from aiworkhub import process_launcher_validation as validation
from aiworkhub.repository_state import PROJECT_MANIFEST_REL

FULL = "ctest --test-dir build --output-on-failure"
TARGET = "ctest --test-dir build --output-on-failure -R ^{target}$"
PREPARE = "cmake --build build"
MATH = TARGET.replace("{target}", "test_math")
BINDINGS = TARGET.replace("{target}", "test_bindings")
PYCMD = "python -m pytest -q tests/test_f.py"
COMMANDS = [PYCMD, FULL]
SECTION = {
    "full_test_command": FULL,
    "target_test_command": TARGET,
    "prepare_commands": [PREPARE],
    "mapping": [
        {"paths": ["src/math/**"], "targets": ["test_math"]},
        {"paths": ["pkg/**"], "targets": ["test_bindings"]},
    ],
}
KEY = validation.SEMANTIC_ROW_REUSE_KEY
UNPROVEN = {"ok": False, "reason": "non_python_changed_path:src/math/add.cpp"}


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return completed.stdout.strip()


def _prior(commands=COMMANDS):
    return [{"command": command, "returncode": 0, "timed_out": False} for command in commands]


def _project(root: Path, manifest) -> None:
    target = root / PROJECT_MANIFEST_REL
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(manifest), encoding="utf-8")


FILES = {
    "src/math/add.cpp": "int add(int a, int b) { return a + b; }\n",
    "pkg/__init__.py": "",
    "pkg/mod.py": "def f():\n    return 1\n",
    "tests/test_f.py": "from pkg.mod import f\n\n\ndef test_f():\n    assert f() == 1\n",
    "data/x.bin": "raw\n",
}
# The canonical HEAD the git-free tree reports; the git fixture has a real one.
PINNED_HEAD = "c" * 40


def _tree(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for relative, text in FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _project(root, {"test_impact": SECTION})
    return root


@pytest.fixture()
def repo(tmp_path: Path, monkeypatch) -> Path:
    """A git-free tree whose canonical ``HEAD`` reads as :data:`PINNED_HEAD`."""
    monkeypatch.setattr(
        validation._worker_workspace, "_run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=PINNED_HEAD + "\n", stderr=""),
    )
    return _tree(tmp_path)


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    root = _tree(tmp_path)
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "AIWorkHub Test")
    _git(root, "config", "core.autocrlf", "false")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    return root


def _head(repo: Path) -> str:
    return PINNED_HEAD if not (repo / ".git").exists() else _git(repo, "rev-parse", "HEAD")


def test_an_unknown_canonical_head_never_narrows(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        validation._worker_workspace, "_run",
        lambda *_a, **_k: SimpleNamespace(returncode=128, stdout="", stderr="fatal"),
    )
    proof = _native(repo, ["src/math/add.cpp"])
    assert proof["ok"] is False and proof["reason"] == "canonical_head_unknown"
    assert proof["commands"] == [FULL]


def _native(repo: Path, paths, commands=COMMANDS, **kwargs):
    return validation._semantic_native_proof(
        repo, commands, paths, worktree=None, worktree_paths=(), **kwargs
    )


class _Runner:
    def __init__(self, failing: frozenset[str] = frozenset()) -> None:
        self.calls: list[list[str]] = []
        self.failing = failing

    def __call__(self, _workspace, commands, **_route):
        self.calls.append(list(commands))
        rows = [
            {"command": c, "returncode": 1 if c in self.failing else 0, "timed_out": False}
            for c in commands
        ]
        if any(row["returncode"] for row in rows):
            raise validation.ValidationRunError("validation_failed:stand_in", rows)
        return rows


def _run(proven, selections, runner, *, commands=COMMANDS, comparer=None):
    stub = SimpleNamespace(request_id="r", repo=None, path=None)
    return validation._run_declared_incrementally(
        stub, {}, {}, commands, None,
        lambda: validation.run_declared_validations(
            stub, {"validation": commands}, {}, run_validations=runner,
            route_resolver=lambda _metadata: {},
            baseline_comparer=comparer or (lambda *a, **k: []),
        ),
        proven,
        selections,
    )


def _carried(block, identity):
    proven, evidence = validation._semantic_proven_rows(block, COMMANDS, identity)
    return proven, evidence, validation._native_row_selections(evidence)


# --- the narrowed run --------------------------------------------------------------


def test_a_mapped_cpp_change_runs_only_the_affected_ctest_commands(repo: Path) -> None:
    proof = _native(repo, ["src/math/add.cpp"])
    assert proof["ok"] is True and proof["commands"] == [FULL]
    assert proof["executed_commands"] == [PREPARE, MATH]
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move", native=proof
    )
    decisions = block[KEY]["decisions"]
    # The pytest row keeps its own proof's verdict, byte for byte.
    assert (decisions[0]["decision"], decisions[0]["reason"]) == (
        "rerun", "non_python_changed_path:src/math/add.cpp",
    )
    assert (decisions[1]["decision"], decisions[1]["reason"]) == (
        "rerun", "native_selection:compile_commands",
    )
    assert decisions[1]["command"] == FULL
    assert decisions[1][validation.NATIVE_EXECUTED_COMMANDS_KEY] == [PREPARE, MATH]
    assert decisions[1]["native_test_impact"]["entries"] == [
        {"label": "test_math", "commands": [PREPARE, MATH]}
    ]

    identity = SimpleNamespace(head_oid=_head(repo), canonical=None)
    proven, evidence, selections = _carried(block, identity)
    assert proven == {} and list(selections) == [1]
    runner = _Runner()
    rows = _run(proven, selections, runner)

    assert runner.calls == [[PYCMD, PREPARE, MATH]]
    assert [row["command"] for row in rows] == COMMANDS  # identified by the DECLARED command
    receipt = rows[1][validation.NATIVE_ROW_SELECTION_KEY]
    assert receipt["declared_command"] == FULL
    assert receipt["executed_commands"] == [PREPARE, MATH]
    assert receipt["selection_method"] == "compile_commands"
    assert receipt["native_test_impact"]["method"] == "compile_commands"
    assert receipt["complete"] is True
    assert [item["command"] for item in receipt["executed"]] == [PREPARE, MATH]
    assert validation.NATIVE_ROW_SELECTION_KEY not in rows[0]
    assert evidence["decisions"][1]["reason"] == "native_selection:compile_commands"
    assert validation._DECLARED_COMMAND_SUBSET.get() is None
    assert validation._NATIVE_ROW_SELECTIONS.get() is None


def test_a_reused_pytest_row_leaves_only_the_narrowed_commands_to_run(repo: Path) -> None:
    proof = _native(repo, ["src/math/add.cpp"])
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move", native=proof
    )
    identity = SimpleNamespace(head_oid=_head(repo), canonical=None)
    _proven, _evidence, selections = _carried(block, identity)
    runner = _Runner()
    rows = _run({0: {**_prior()[0], "semantic_reuse": True}}, selections, runner)
    assert runner.calls == [[PREPARE, MATH]]
    assert rows[0]["semantic_reuse"] is True
    assert rows[1]["command"] == FULL and rows[1]["returncode"] == 0


def test_a_failing_narrowed_command_fails_the_declared_row(repo: Path) -> None:
    proof = _native(repo, ["src/math/add.cpp"])
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move", native=proof
    )
    _proven, _evidence, selections = _carried(
        block, SimpleNamespace(head_oid=_head(repo), canonical=None)
    )

    def comparer(_workspace, _authority, _metadata, rows):
        raise validation.ValidationRunError("validation_failed:stand_in", rows)

    with pytest.raises(validation.ValidationRunError) as caught:
        _run({}, selections, _Runner(failing=frozenset({MATH})), comparer=comparer)
    rows = caught.value.results
    assert [row["command"] for row in rows] == COMMANDS
    assert rows[1]["returncode"] == 1
    assert rows[1][validation.NATIVE_ROW_SELECTION_KEY]["executed"][1] == {
        "command": MATH, "returncode": 1, "timed_out": False,
    }


def test_the_prepare_chained_full_row_is_narrowed_too(repo: Path) -> None:
    chained = f"{PREPARE} && {FULL}"
    commands = [PYCMD, chained]
    proof = _native(repo, ["src/math/add.cpp"], commands=commands)
    assert proof["commands"] == [chained]
    decisions = validation.semantic_row_decisions(
        commands, _prior(commands), UNPROVEN, native=proof
    )
    assert decisions[1][validation.NATIVE_EXECUTED_COMMANDS_KEY] == [PREPARE, MATH]


def test_a_plan_proving_no_affected_test_carries_the_earlier_row_over(
    repo: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        native, "plan_native",
        lambda *_a, **_k: native.NativePlan(
            native.METHOD_COMPILE_COMMANDS, "",
            ({"path": "src/math/add.cpp", "method": native.METHOD_COMPILE_COMMANDS},),
        ),
    )
    proof = _native(repo, ["src/math/add.cpp"])
    assert proof["ok"] is True and proof["executed_commands"] == []
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move", native=proof
    )
    assert (block[KEY]["decisions"][1]["decision"], block[KEY]["decisions"][1]["reason"]) == (
        "reused", "native_no_affected_test",
    )
    proven, _evidence, selections = _carried(
        block, SimpleNamespace(head_oid=_head(repo), canonical=None)
    )
    assert list(proven) == [1] and proven[1]["semantic_reuse"] is True and selections == {}
    runner = _Runner()
    rows = _run(proven, selections, runner)
    assert runner.calls == [[PYCMD]]
    assert rows[1]["command"] == FULL and rows[1]["semantic_reuse"] is True


# --- fail closed to the unchanged full row -------------------------------------------


def _full_row_reason(proof, commands=COMMANDS, prior=None):
    decisions = validation.semantic_row_decisions(
        commands, _prior(commands) if prior is None else prior, UNPROVEN, native=proof
    )
    entry = decisions[-1]
    assert entry["decision"] == "rerun"
    assert validation.NATIVE_EXECUTED_COMMANDS_KEY not in entry
    return entry["reason"]


def test_an_unmapped_path_runs_the_full_row(repo: Path) -> None:
    proof = _native(repo, ["src/math/add.cpp", "data/x.bin"])
    assert proof["ok"] is False
    assert _full_row_reason(proof).startswith(
        "native_selection_refused:native_plan_unproven:full_fallback:"
    )


def test_an_unmapped_python_path_is_no_exception(repo: Path) -> None:
    _project(repo, {"test_impact": {**SECTION, "mapping": SECTION["mapping"][:1]}})
    proof = _native(repo, ["src/math/add.cpp", "pkg/mod.py"])
    assert _full_row_reason(proof).startswith(
        "native_selection_refused:native_plan_unproven:full_fallback:"
    )


@pytest.mark.parametrize(
    "manifest", [{}, {"name": "no test_impact"}, {"test_impact": {**SECTION, "bogus": 1}}]
)
def test_no_or_a_malformed_declaration_leaves_the_row_as_before(repo: Path, manifest) -> None:
    if manifest:
        _project(repo, manifest)
    else:
        (repo / PROJECT_MANIFEST_REL).unlink()
    proof = _native(repo, ["src/math/add.cpp"])
    assert proof["ok"] is False and proof["commands"] == []
    # Exactly today's decision: the pytest selector's refusal, no native word in it.
    assert validation.semantic_row_decisions(COMMANDS, _prior(), UNPROVEN, native=proof) == (
        validation.semantic_row_decisions(COMMANDS, _prior(), UNPROVEN)
    )


def test_a_refused_plan_runs_the_full_row(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        native, "plan_native",
        lambda *_a, **_k: native.NativePlan(native.METHOD_COMPILE_COMMANDS, "", refused=True),
    )
    assert _full_row_reason(_native(repo, ["src/math/add.cpp"])).startswith(
        "native_selection_refused:native_plan_unproven:"
    )


def test_a_selector_error_runs_the_full_row(repo: Path, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(native, "plan_native", boom)
    assert _full_row_reason(_native(repo, ["src/math/add.cpp"])) == (
        "native_selection_refused:selector_error:RuntimeError"
    )


def test_an_unconfined_path_runs_the_full_row(repo: Path) -> None:
    assert _full_row_reason(_native(repo, ["src/math/add.cpp", "../escape.cpp"])) == (
        "native_selection_refused:changed_path_unconfined:../escape.cpp"
    )


def test_a_red_prior_row_runs_the_full_row(repo: Path) -> None:
    prior = [_prior()[0], {"command": FULL, "returncode": 2, "timed_out": False}]
    assert _full_row_reason(_native(repo, ["src/math/add.cpp"]), prior=prior) == (
        "no_passing_prior_row"
    )


def test_any_other_command_is_never_narrowed(repo: Path) -> None:
    commands = [PYCMD, "ctest --test-dir build"]
    proof = _native(repo, ["src/math/add.cpp"], commands=commands)
    assert proof["commands"] == []
    # Not the native proof's row: the pytest proof's refusal decides it, as before.
    assert _full_row_reason(proof, commands=commands) == UNPROVEN["reason"]
    proved = {**UNPROVEN, "ok": True, "selected": [], "changed_paths": [],
              "recorded_tests": ["tests/test_f.py"], "selector_digest": "d" * 64}
    decisions = validation.semantic_row_decisions(
        commands, _prior(commands), proved, native=proof
    )
    assert (decisions[1]["decision"], decisions[1]["reason"]) == ("rerun", "not_plain_pytest")


@pytest.mark.parametrize(
    "identity",
    [
        None,
        SimpleNamespace(head_oid="0" * 40, canonical=None),
        "pinned_canonical_mismatch",
    ],
)
def test_a_canonical_moved_after_the_proof_runs_the_full_row(repo: Path, identity) -> None:
    pin = {}
    if identity == "pinned_canonical_mismatch":
        pin = {"identity": SimpleNamespace(canonical="a" * 64)}
        identity = SimpleNamespace(head_oid=_head(repo), canonical="b" * 64)
    proof = _native(repo, ["src/math/add.cpp"], **pin)
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move", native=proof
    )
    proven, evidence, selections = _carried(block, identity)
    assert proven == {} and selections == {}
    assert evidence["decisions"][1]["reason"] == "canonical_moved_since_proof"
    assert validation.NATIVE_EXECUTED_COMMANDS_KEY not in evidence["decisions"][1]
    runner = _Runner()
    rows = _run(proven, selections, runner)
    assert runner.calls == [COMMANDS]
    assert validation.NATIVE_ROW_SELECTION_KEY not in rows[1]


def test_a_reused_native_row_is_voided_by_a_moved_canonical(repo: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        native, "plan_native",
        lambda *_a, **_k: native.NativePlan(native.METHOD_COMPILE_COMMANDS, ""),
    )
    block = validation.semantic_row_reuse(
        COMMANDS, _prior(), UNPROVEN, trigger="head_move",
        native=_native(repo, ["src/math/add.cpp"]),
    )
    proven, evidence, _selections = _carried(
        block, SimpleNamespace(head_oid="0" * 40, canonical=None)
    )
    assert proven == {}
    assert evidence["decisions"][1]["reason"] == "canonical_moved_since_proof"


# --- through the HEAD-move entry point: a mixed Python and C++ delta ------------------


def test_head_move_with_a_mixed_delta_decides_each_row_by_its_own_proof(
    git_repo: Path,
) -> None:
    repo = git_repo
    base = _head(repo)
    (repo / "src/math/add.cpp").write_text("int add(int a, int b) { return b + a; }\n")
    (repo / "pkg/mod.py").write_text("def f():\n    return 1 + 0\n")
    _git(repo, "commit", "-am", "move")
    owner = SimpleNamespace(request_id="head-move", path=repo, repo=repo)
    block = validation.head_move_semantic_reuse(
        repo, {"validation": COMMANDS}, _prior(), pinned_head=base,
        drift={"src/math/add.cpp", "pkg/mod.py"}, workspace=owner, changed=(),
    )
    decisions = block[KEY]["decisions"]
    assert decisions[0]["decision"] == "rerun"
    assert decisions[0]["reason"] == "non_python_changed_path:src/math/add.cpp"
    assert decisions[1]["reason"] == "native_selection:compile_commands"
    assert decisions[1][validation.NATIVE_EXECUTED_COMMANDS_KEY] == [PREPARE, BINDINGS, MATH]
    assert decisions[1][validation._NATIVE_PIN_HEAD_KEY] == _head(repo)


def test_head_move_plans_drift_and_candidate_paths_with_their_deletions(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(validation, "_head_move_proof", lambda *_a, **_k: dict(UNPROVEN))
    seen: list[tuple[list[str], list[str], list[str]]] = []
    real = native.plan_native

    def spy(root, paths, recorded=(), deleted=()):
        seen.append((list(paths), list(recorded), list(deleted)))
        return real(root, paths, recorded, deleted)

    monkeypatch.setattr(native, "plan_native", spy)
    worktree = tmp_path / "worktree"
    (worktree / "pkg").mkdir(parents=True)
    (worktree / "pkg" / "mod.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    owner = SimpleNamespace(request_id="head-move", path=worktree, repo=repo)
    block = validation.head_move_semantic_reuse(
        repo, {"validation": COMMANDS}, _prior(), pinned_head=PINNED_HEAD,
        drift={"src/math/add.cpp"}, workspace=owner,
        changed=["pkg/mod.py", "src/math/gone.cpp"],
    )
    # Drift is judged on canonical, the candidate on the worktree that runs it.
    assert seen == [
        (["pkg/mod.py", "src/math/add.cpp", "src/math/gone.cpp"], [], ["src/math/gone.cpp"])
    ]
    decisions = block[KEY]["decisions"]
    assert decisions[0]["reason"] == UNPROVEN["reason"]
    assert decisions[1][validation.NATIVE_EXECUTED_COMMANDS_KEY] == [PREPARE, BINDINGS, MATH]
    assert decisions[1][validation._NATIVE_PIN_HEAD_KEY] == PINNED_HEAD


def test_a_pytest_full_test_command_stays_its_own_proofs(repo: Path) -> None:
    _project(repo, {"test_impact": {**SECTION, "full_test_command": PYCMD}})
    proof = _native(repo, ["src/math/add.cpp"])
    assert proof["ok"] is True and proof["commands"] == [PYCMD]
    proved = {**UNPROVEN, "ok": True, "selected": [], "changed_paths": ["pkg/mod.py"],
              "recorded_tests": ["tests/test_f.py"], "selector_digest": "d" * 64}
    for pytest_proof in (UNPROVEN, proved):
        assert validation.semantic_row_decisions(
            COMMANDS, _prior(), pytest_proof, native=proof
        ) == validation.semantic_row_decisions(COMMANDS, _prior(), pytest_proof)


def test_a_separate_prepare_row_reruns_while_the_full_row_is_narrowed(repo: Path) -> None:
    commands = [PYCMD, PREPARE, FULL]
    proof = _native(repo, ["src/math/add.cpp"], commands=commands)
    assert proof["commands"] == [FULL]
    decisions = validation.semantic_row_decisions(
        commands, _prior(commands), UNPROVEN, native=proof
    )
    assert [(entry["decision"], entry["reason"]) for entry in decisions] == [
        ("rerun", UNPROVEN["reason"]),
        ("rerun", UNPROVEN["reason"]),
        ("rerun", "native_selection:compile_commands"),
    ]
    assert validation.NATIVE_EXECUTED_COMMANDS_KEY not in decisions[1]
    assert decisions[2][validation.NATIVE_EXECUTED_COMMANDS_KEY] == [PREPARE, MATH]
