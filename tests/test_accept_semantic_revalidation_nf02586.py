"""NF-2026-02586: accept re-validation consults the test-impact selector per row.

A HEAD move or a manager correction re-runs only the declared pytest rows whose
tests the selector picks for the changed lines; everything it cannot prove runs
the row as before, and each decision is recorded with its reason and digest.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import process_launcher_accept_review as accept_review
from aiworkhub import process_launcher_validation as validation
from aiworkhub import test_impact_select as impact
from aiworkhub.worker_workspace import (
    cleanup_workspace,
    create_combined_validation_workspace,
    create_workspace,
)

CMD_F = "python -m pytest -q tests/test_f.py"
CMD_G = "python -m pytest -q tests/test_g.py"
COMMANDS = [CMD_F, CMD_G]
CARD = {
    "allowed_writes": ["pkg/mod.py"],
    "read_first": [],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": COMMANDS,
}
MODULE = (
    "def f():\n    return 1\n\n\n"
    "def g():\n    return 2\n\n\n"
    "def unused():\n    return 3\n"
)
FILES = {
    "pkg/__init__.py": "",
    "pkg/mod.py": MODULE,
    # Mapped, executed by no recorded test: a drift target unrelated to any row.
    "pkg/util.py": "def helper():\n    return 5\n\n\ndef spare():\n    return 6\n",
    "tests/test_f.py": "from pkg.mod import f\n\n\ndef test_f():\n    assert f() == 1\n",
    "tests/test_g.py": "from pkg.mod import g\n\n\ndef test_g():\n    assert g() == 2\n",
}
KEY = validation.SEMANTIC_ROW_REUSE_KEY


def _prior(commands=COMMANDS):
    return [{"command": command, "returncode": 0, "timed_out": False} for command in commands]


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return completed.stdout.strip()


def _write_map(repo: Path, recorded_commit: str) -> Path:
    objects = ["pkg/mod.py::f", "pkg/mod.py::g", "tests/test_f.py::test_f", "tests/test_g.py::test_g"]
    row = {"reads": [], "children": [], "incomplete": False}
    payload = {
        "schema_id": impact.SCHEMA_ID,
        impact.RECORDED_COMMIT_KEY: recorded_commit,
        "objects": objects,
        "tests": {
            "tests/test_f.py::test_f": {"file": "tests/test_f.py", "code": [0, 2], **row},
            "tests/test_g.py::test_g": {"file": "tests/test_g.py", "code": [1, 3], **row},
        },
        "digests": {
            path: impact.content_digest(text.encode("utf-8")) for path, text in FILES.items()
        },
        "import_time": [],
        "import_reads": {},
    }
    target = impact.map_directory(repo) / impact.MAP_FILE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "AIWorkHub Test")
    _git(root, "config", "core.autocrlf", "false")
    for relative, text in FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    _write_map(root, _git(root, "rev-parse", "HEAD"))
    return root


def _commit_module(repo: Path, text: str, relative: str = "pkg/mod.py") -> None:
    (repo / relative).write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "commit", "-am", "move")


def _head_move(repo: Path, drift, commands=COMMANDS, prior=None, *, workspace=None, changed=()):
    """``changed=()`` with a stand-in workspace: a drift-only move, no candidate bytes."""
    base = _git(repo, "rev-parse", "HEAD")
    owner = workspace if workspace is not None else SimpleNamespace(
        request_id="head-move", path=repo, repo=repo
    )
    return base, lambda: validation.head_move_semantic_reuse(
        repo, {"validation": commands}, _prior(commands) if prior is None else prior,
        pinned_head=base, drift=drift, workspace=owner, changed=changed,
    )[KEY]["decisions"]


def _verdicts(decisions):
    return [entry["decision"] for entry in decisions]


# --- HEAD move -----------------------------------------------------------------


def test_head_move_on_lines_no_test_executes_reuses_every_row(repo: Path) -> None:
    _base, decide = _head_move(repo, {"pkg/mod.py"})
    _commit_module(repo, MODULE.replace("    return 3\n", "    value = 3\n    return value\n"))
    decisions = decide()
    assert _verdicts(decisions) == ["reused", "reused"]
    assert {entry["reason"] for entry in decisions} == {"no_selected_test_in_row"}
    digests = {entry["selector_digest"] for entry in decisions}
    assert len(digests) == 1 and len(next(iter(digests))) == 64
    assert [entry["command"] for entry in decisions] == COMMANDS


def test_head_move_on_an_executed_function_reruns_exactly_that_row(repo: Path) -> None:
    _base, decide = _head_move(repo, {"pkg/mod.py"})
    _commit_module(repo, MODULE.replace("    return 2\n", "    value = 2\n    return value\n"))
    decisions = decide()
    assert _verdicts(decisions) == ["reused", "rerun"]
    assert decisions[1]["reason"].startswith("selected_tests_in_row:1:tests/test_g.py")


def test_head_move_on_a_row_test_file_reruns_that_row(repo: Path) -> None:
    _base, decide = _head_move(repo, {"tests/test_f.py"})
    (repo / "tests" / "test_f.py").write_text(
        FILES["tests/test_f.py"] + "\n\ndef test_more():\n    assert True\n",
        encoding="utf-8", newline="\n",
    )
    _git(repo, "commit", "-am", "move")
    assert _verdicts(decide()) == ["rerun", "reused"]


def test_head_move_never_reuses_a_row_whose_test_file_the_map_never_recorded(repo: Path) -> None:
    (repo / "tests" / "test_h.py").write_text(
        "from pkg.mod import unused\n\n\ndef test_h():\n    assert unused() == 3\n",
        encoding="utf-8", newline="\n",
    )
    _git(repo, "add", "tests/test_h.py")
    _git(repo, "commit", "-m", "unrecorded test")
    # Recorded at this commit, still without any row for tests/test_h.py.
    _write_map(repo, _git(repo, "rev-parse", "HEAD"))
    commands = [CMD_F, "python -m pytest -q tests/test_h.py"]
    _base, decide = _head_move(repo, {"pkg/mod.py"}, commands=commands)
    _commit_module(repo, MODULE.replace("    return 3\n", "    return 4\n"))
    decisions = decide()
    assert _verdicts(decisions) == ["reused", "rerun"]
    # Either the selector picks the unmapped module itself or the row guard refuses it.
    assert decisions[1]["reason"] in {
        "row_test_unrecorded:tests/test_h.py",
        "selected_tests_in_row:1:tests/test_h.py",
    }


# --- fail closed: one test per fallback ------------------------------------------


def _moved_unused(repo: Path):
    _base, decide = _head_move(repo, {"pkg/mod.py"})
    _commit_module(repo, MODULE.replace("    return 3\n", "    return 4\n"))
    return decide


def test_full_suite_required_reruns_every_row(repo: Path, monkeypatch) -> None:
    decide = _moved_unused(repo)
    monkeypatch.setattr(
        impact, "select_tests",
        lambda *a, **k: impact.Selection(True, ("global_invalidator:conftest.py",), {}, ("pkg/mod.py",)),
    )
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "full_suite_required:global_invalidator:conftest.py"


def test_missing_recorder_map_reruns_every_row(repo: Path) -> None:
    decide = _moved_unused(repo)
    (impact.map_directory(repo) / impact.MAP_FILE_NAME).unlink()
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "recorder_map_unavailable:map_missing"


def test_unmapped_changed_path_reruns_every_row(repo: Path) -> None:
    _base, decide = _head_move(repo, {"pkg/other.py"})
    (repo / "pkg" / "other.py").write_text("def h():\n    return 5\n", encoding="utf-8")
    _git(repo, "add", "pkg/other.py")
    _git(repo, "commit", "-m", "move")
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "unmapped_changed_path:pkg/other.py"


def test_non_python_changed_path_reruns_every_row(repo: Path) -> None:
    _base, decide = _head_move(repo, {"docs/readme.md"})
    (repo / "docs").mkdir()
    (repo / "docs" / "readme.md").write_text("moved\n", encoding="utf-8")
    _git(repo, "add", "docs/readme.md")
    _git(repo, "commit", "-m", "move")
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "non_python_changed_path:docs/readme.md"


def test_non_pytest_row_reruns_that_row(repo: Path) -> None:
    commands = [CMD_F, "python -c \"print('probe')\""]
    _base, decide = _head_move(repo, {"pkg/mod.py"}, commands=commands)
    _commit_module(repo, MODULE.replace("    return 3\n", "    return 4\n"))
    decisions = decide()
    assert _verdicts(decisions) == ["reused", "rerun"]
    assert decisions[1]["reason"] == "not_plain_pytest"


def test_selector_exception_reruns_every_row(repo: Path, monkeypatch) -> None:
    decide = _moved_unused(repo)

    def boom(*_args, **_kwargs):
        raise RuntimeError("selector broke")

    monkeypatch.setattr(impact, "select_tests", boom)
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "selector_error:RuntimeError"


def test_failed_prior_row_is_never_reused(repo: Path) -> None:
    prior = _prior()
    prior[0] = {**prior[0], "returncode": 1}
    _base, decide = _head_move(repo, {"pkg/mod.py"}, prior=prior)
    _commit_module(repo, MODULE.replace("    return 3\n", "    return 4\n"))
    assert [entry["reason"] for entry in decide()] == [
        "no_passing_prior_row", "no_selected_test_in_row",
    ]


@pytest.mark.parametrize(
    ("command", "targets"),
    [
        (CMD_F, ("tests/test_f.py",)),
        ("pytest tests", ("tests",)),
        ("python -m pytest -q", None),
        ("python -m pytest -k f tests/test_f.py", None),
        ("python tools/run.py pytest tests/test_f.py", None),
        ("python -m pytest --pyargs aiworkhub", None),
    ],
)
def test_only_plain_pytest_rows_have_targets(command, targets) -> None:
    assert validation.semantic_row_targets(command) == targets


# --- the narrowed run and its evidence -------------------------------------------


def _proof(selected):
    return {
        "ok": True,
        "reason": "selector_proved",
        "selected": list(selected),
        "changed_paths": ["pkg/mod.py"],
        "recorded_tests": ["tests/test_f.py", "tests/test_g.py"],
        "selector_digest": "d" * 64,
    }


@pytest.fixture()
def workspace(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    ws = create_workspace(repo, "semantic-request", CARD, "validation")
    (ws.path / "pkg" / "mod.py").write_text(
        MODULE.replace("    return 3\n", "    return 30\n"), encoding="utf-8", newline="\n"
    )
    yield ws
    cleanup_workspace(ws.repo, ws.path, ws.home)


class _Runner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, _workspace, commands, **_route):
        self.calls.append(list(commands))
        return [{"command": c, "returncode": 0, "timed_out": False} for c in commands]


def _route(metadata):
    return {"backend": metadata.get("backend")}


# --- git-free: decisions, the carried-over block and the narrowed merge ------------


@pytest.mark.parametrize(
    ("proof", "prior", "commands", "expected"),
    [
        ({"ok": False, "reason": "map_missing"}, None, COMMANDS,
         [("rerun", "map_missing"), ("rerun", "map_missing")]),
        (_proof([]), [{"command": CMD_F, "returncode": 2}, None], COMMANDS,
         [("rerun", "no_passing_prior_row"), ("rerun", "no_passing_prior_row")]),
        (_proof([]), None, [CMD_F, "python -c pass"],
         [("reused", "no_selected_test_in_row"), ("rerun", "not_plain_pytest")]),
        ({**_proof([]), "changed_paths": ["tests/test_g.py"]}, None, COMMANDS,
         [("reused", "no_selected_test_in_row"), ("rerun", "row_test_path_changed:tests/test_g.py")]),
        (_proof(["tests/test_f.py"]), None, COMMANDS,
         [("rerun", "selected_tests_in_row:1:tests/test_f.py"), ("reused", "no_selected_test_in_row")]),
        (_proof([]), [], COMMANDS,
         [("rerun", "prior_rows_misaligned"), ("rerun", "prior_rows_misaligned")]),
        # A test file the map never recorded can never be selected: no evidence, no reuse.
        ({**_proof([]), "recorded_tests": ["tests/test_f.py"]}, None, COMMANDS,
         [("reused", "no_selected_test_in_row"), ("rerun", "row_test_unrecorded:tests/test_g.py")]),
        (_proof([]), None, [CMD_F, "python -m pytest -q tests/test_new.py"],
         [("reused", "no_selected_test_in_row"), ("rerun", "row_test_unrecorded:tests/test_new.py")]),
        # A directory target never counts as recorded: it may collect an unrecorded file.
        (_proof([]), None, ["pytest tests/unit", "pytest tests"],
         [("rerun", "row_test_unrecorded:tests/unit"), ("rerun", "row_test_unrecorded:tests")]),
        ({key: value for key, value in _proof([]).items() if key != "recorded_tests"}, None,
         COMMANDS, [("rerun", "recorded_tests_unknown"), ("rerun", "recorded_tests_unknown")]),
    ],
)
def test_row_decisions(proof, prior, commands, expected) -> None:
    decisions = validation.semantic_row_decisions(
        commands, _prior(commands) if prior is None else prior, proof
    )
    assert [(entry["decision"], entry["reason"]) for entry in decisions] == expected
    assert [entry["index"] for entry in decisions] == list(range(len(commands)))


def test_a_misaligned_or_red_block_carries_nothing_over() -> None:
    block = validation.semantic_row_reuse(COMMANDS, _prior(), _proof([]), trigger="head_move")
    assert len(validation._semantic_proven_rows(block, COMMANDS)[0]) == 2
    proven, evidence = validation._semantic_proven_rows(block, [CMD_F])
    assert proven == {} and _verdicts(evidence["decisions"]) == ["rerun"]
    red = json.loads(json.dumps(block))
    red[KEY]["rows"][0]["returncode"] = 1
    proven, evidence = validation._semantic_proven_rows(red, COMMANDS)
    assert list(proven) == [1]
    assert evidence["decisions"][0]["reason"] == "semantic_reuse_misaligned"
    assert validation._semantic_proven_rows({"validations": []}, COMMANDS) == ({}, None)


def test_proven_rows_narrow_the_declared_run_and_merge_in_order() -> None:
    from types import SimpleNamespace

    runner = _Runner()
    stub = SimpleNamespace(request_id="r", repo=None)
    proven = {0: {"command": CMD_F, "returncode": 0, "semantic_reuse": True}}
    rows = validation._run_declared_incrementally(
        stub, {}, {}, COMMANDS, None,
        lambda: validation.run_declared_validations(
            stub, {"validation": COMMANDS}, {}, run_validations=runner,
            route_resolver=_route, baseline_comparer=lambda *a, **k: [],
        ),
        proven,
    )
    assert runner.calls == [[CMD_G]]
    assert [row["command"] for row in rows] == COMMANDS
    assert rows[0]["semantic_reuse"] is True and "semantic_reuse" not in rows[1]
    assert validation._DECLARED_COMMAND_SUBSET.get() is None


def test_full_snapshot_runs_only_rerun_rows_and_records_decisions(workspace) -> None:
    reuse = validation.semantic_row_reuse(
        COMMANDS, _prior(), _proof(["tests/test_g.py::test_g"]), trigger="head_move"
    )
    runner = _Runner()
    rows, snapshot = validation.run_full_snapshot_validations(
        workspace, CARD, {}, ["pkg/mod.py"],
        create_snapshot=create_combined_validation_workspace,
        cleanup_workspace=cleanup_workspace,
        run_validations=runner,
        route_resolver=_route,
        baseline_comparer=lambda *a, **k: [],
        reuse=reuse,
    )
    # Later calls, if any, are finalization neighbours on the same runner.
    assert runner.calls[0] == [CMD_G]
    assert rows[0]["semantic_reuse"] is True and rows[0]["semantic_selector_digest"] == "d" * 64
    assert "semantic_reuse" not in rows[1]
    evidence = snapshot[validation.SEMANTIC_EVIDENCE_KEY]
    assert evidence["trigger"] == "head_move"
    assert [(e["decision"], e["reason"]) for e in evidence["decisions"]] == [
        ("reused", "no_selected_test_in_row"),
        ("rerun", "selected_tests_in_row:1:tests/test_g.py::test_g"),
    ]
    assert "reused" not in snapshot  # never mistaken for a whole-tree reuse


def test_union_run_runs_only_rerun_rows(workspace) -> None:
    reuse = validation.semantic_row_reuse(
        COMMANDS, _prior(), _proof(["tests/test_f.py::test_f"]), trigger="head_move"
    )
    runner = _Runner()
    rows, record = validation.run_union_validations_once(
        workspace, CARD, {}, ["pkg/mod.py"],
        combined_tree={},
        snapshot_base_oid=workspace.base_oid,
        run_declared=lambda: validation.run_declared_validations(
            workspace, CARD, {}, run_validations=runner,
            route_resolver=_route, baseline_comparer=lambda *a, **k: [],
        ),
        route_resolver=_route,
        reuse=reuse,
    )
    assert runner.calls == [[CMD_F]]
    assert [row.get("semantic_reuse", False) for row in rows] == [False, True]
    assert record is not None
    decisions = record["full_validation_snapshot"][validation.SEMANTIC_EVIDENCE_KEY]["decisions"]
    assert _verdicts(decisions) == ["rerun", "reused"]


def test_every_row_rerun_runs_the_whole_contract(workspace) -> None:
    reuse = validation.semantic_row_reuse(
        COMMANDS, _prior(), {"ok": False, "reason": "full_suite_required:x"}, trigger="head_move"
    )
    runner = _Runner()
    validation.run_full_snapshot_validations(
        workspace, CARD, {}, ["pkg/mod.py"],
        create_snapshot=create_combined_validation_workspace,
        cleanup_workspace=cleanup_workspace,
        run_validations=runner,
        route_resolver=_route,
        baseline_comparer=lambda *a, **k: [],
        reuse=reuse,
    )
    assert runner.calls == [COMMANDS]


# --- manager correction ------------------------------------------------------------


def _terminal(workspace, identity):
    return {
        "evidence": {
            "validation": _prior(),
            "quality_gate": {
                "full_validation_snapshot": {
                    "request_id": workspace.request_id,
                    "source_base_oid": workspace.base_oid,
                    "tree_identity_sha256": str(identity),
                    "validations_all_passed": True,
                }
            },
        }
    }


def _correct(workspace, repo: Path, corrected: str, *, identity=None):
    target = workspace.path / "pkg" / "mod.py"
    pre_identity = validation.combined_tree_identity(
        workspace, CARD, {}, ["pkg/mod.py"], route_resolver=_route
    )
    originals = {"pkg/mod.py": target.read_bytes()}
    terminal = _terminal(workspace, pre_identity)
    target.write_text(corrected, encoding="utf-8", newline="\n")
    return accept_review._finalizer_validation_reuse(
        terminal,
        correction_record={"paths": ["pkg/mod.py"]},
        workspace=workspace,
        card=CARD,
        changed=["pkg/mod.py"],
        pre_correction_identity=pre_identity if identity is None else identity,
        correction_originals=originals,
        canonical_root=repo,
    )


def test_correction_on_lines_no_test_executes_reuses_the_finalizer_rows(workspace, repo) -> None:
    reuse = _correct(workspace, repo, MODULE.replace("    return 3\n", "    return 31\n"))
    assert reuse is not None and "full_validation_snapshot" not in reuse
    block = reuse[KEY]
    assert block["trigger"] == "manager_correction"
    assert _verdicts(block["decisions"]) == ["reused", "reused"]


def test_correction_on_an_executed_function_reruns_the_affected_row(workspace, repo) -> None:
    reuse = _correct(workspace, repo, MODULE.replace("    return 3\n", "    return 30\n").replace(
        "    return 2\n", "    value = 2\n    return value\n"
    ))
    assert _verdicts(reuse[KEY]["decisions"]) == ["reused", "rerun"]


def test_correction_from_another_tree_never_reuses(workspace, repo) -> None:
    assert _correct(
        workspace, repo, MODULE.replace("    return 3\n", "    return 31\n"), identity="0" * 64
    ) is None


def test_correction_without_a_pre_correction_identity_never_reuses() -> None:
    terminal = {
        "evidence": {
            "validation": _prior(),
            "quality_gate": {"full_validation_snapshot": {"tree_identity_sha256": "ab"}},
        }
    }
    assert accept_review._finalizer_validation_reuse(
        terminal, correction_record={"paths": ["pkg/mod.py"]}
    ) is None


def test_correction_on_g_after_a_candidate_change_to_f_in_the_same_file_reruns_g(
    workspace, repo
) -> None:
    # The map is recorded on canonical; the candidate moved f (shifting g's lines)
    # and the correction changes g in the same file: the selector classifies the
    # correction by function from the candidate blob, so test_g is selected.
    candidate = MODULE.replace("    return 1\n", "    value = 1\n    return value\n")
    (workspace.path / "pkg" / "mod.py").write_text(candidate, encoding="utf-8", newline="\n")
    reuse = _correct(workspace, repo, candidate.replace("    return 2\n", "    return 22\n"))
    decisions = reuse[KEY]["decisions"]
    assert decisions[1]["decision"] == "rerun"
    assert decisions[1]["reason"].startswith("selected_tests_in_row:1:tests/test_g.py")


# --- HEAD move over the combined (canonical + candidate) tree ----------------------

UTIL_MOVED = FILES["pkg/util.py"].replace("    return 6\n", "    return 7\n")


def test_head_move_reruns_the_row_covering_a_candidate_changed_function(workspace, repo) -> None:
    # The candidate changed f; canonical drifted only in code no test executes.  The
    # rows ran on canonical plus the candidate, so the f row is not proven unaffected.
    (workspace.path / "pkg" / "mod.py").write_text(
        MODULE.replace("    return 1\n", "    value = 1\n    return value\n"),
        encoding="utf-8", newline="\n",
    )
    _base, decide = _head_move(
        repo, {"pkg/util.py"}, workspace=workspace, changed=["pkg/mod.py"]
    )
    _commit_module(repo, UTIL_MOVED, "pkg/util.py")
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "reused"]
    assert decisions[0]["reason"].startswith("selected_tests_in_row:1:tests/test_f.py")
    assert decisions[1]["reason"] == "no_selected_test_in_row"


def test_head_move_without_candidate_overlap_reuses_the_row(workspace, repo) -> None:
    # The fixture's candidate changes only ``unused``: the same drift reuses both rows.
    _base, decide = _head_move(
        repo, {"pkg/util.py"}, workspace=workspace, changed=["pkg/mod.py"]
    )
    _commit_module(repo, UTIL_MOVED, "pkg/util.py")
    decisions = decide()
    assert _verdicts(decisions) == ["reused", "reused"]
    assert {entry["reason"] for entry in decisions} == {"no_selected_test_in_row"}


def test_head_move_on_a_candidate_path_reruns_every_row(workspace, repo) -> None:
    _base, decide = _head_move(
        repo, {"pkg/mod.py"}, workspace=workspace, changed=["pkg/mod.py"]
    )
    _commit_module(repo, MODULE.replace("    return 3\n", "    return 4\n"))
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "candidate_path_drifted:pkg/mod.py"


def test_head_move_combined_tree_failure_reruns_every_row(workspace, repo, monkeypatch) -> None:
    _base, decide = _head_move(
        repo, {"pkg/util.py"}, workspace=workspace, changed=["pkg/mod.py"]
    )
    _commit_module(repo, UTIL_MOVED, "pkg/util.py")

    def broken(*_args, **_kwargs):
        raise validation.WorkspaceError("semantic_commit_failed:write-tree:128")

    monkeypatch.setattr(validation, "_semantic_commit", broken)
    decisions = decide()
    assert _verdicts(decisions) == ["rerun", "rerun"]
    assert decisions[0]["reason"] == "combined_tree_unavailable:WorkspaceError"
