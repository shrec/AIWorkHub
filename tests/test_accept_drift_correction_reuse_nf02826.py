"""NF-2026-02826: declared rows carry over a correction plus canonical drift.

Canonical commits that landed between finalization and accept, together with a
manager correction, matched neither the correction proof nor the HEAD-move proof,
so every declared row ran again.  One proof over drift, correction and candidate
now keeps exactly the finalizer rows none of those lines reach; any doubt runs
every row.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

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
CHANGED = ["pkg/mod.py"]
CARD = {
    "allowed_writes": CHANGED,
    # In the validation closure, so a drift of it moves the combined-tree identity.
    "read_first": ["pkg/util.py"],
    "immutable_inputs": [],
    "required_outputs": [],
    "validation": COMMANDS,
}
MODULE = (
    "def f():\n    return 1\n\n\n"
    "def g():\n    return 2\n\n\n"
    "def unused():\n    return 3\n"
)
CANDIDATE = MODULE.replace("    return 3\n", "    return 30\n")
CORRECTED = MODULE.replace("    return 3\n", "    return 31\n")
UTIL = "def helper():\n    return 5\n\n\ndef spare():\n    return 6\n"
UTIL_SPARE_MOVED = UTIL.replace("    return 6\n", "    return 7\n")
UTIL_HELPER_MOVED = UTIL.replace("    return 5\n", "    value = 5\n    return value\n")
F_REWRITTEN = ("    return 1\n", "    value = 1\n    return value\n")
MAPPED = {
    "pkg/__init__.py": "",
    "pkg/mod.py": MODULE,
    "pkg/util.py": UTIL,
    "tests/test_f.py": "from pkg.mod import f\n\n\ndef test_f():\n    assert f() == 1\n",
    "tests/test_g.py": (
        "from pkg.mod import g\nfrom pkg.util import helper\n\n\n"
        "def test_g():\n    assert g() == 2 and helper() == 5\n"
    ),
}
KEY = validation.SEMANTIC_ROW_REUSE_KEY
SNAPSHOT = "full_validation_snapshot"


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return completed.stdout.strip()


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _write_map(repo: Path) -> None:
    row = {"reads": [], "children": [], "incomplete": False}
    payload = {
        "schema_id": impact.SCHEMA_ID,
        impact.RECORDED_COMMIT_KEY: _git(repo, "rev-parse", "HEAD"),
        "objects": [
            "pkg/mod.py::f", "pkg/mod.py::g", "pkg/util.py::helper",
            "tests/test_f.py::test_f", "tests/test_g.py::test_g",
        ],
        "tests": {
            "tests/test_f.py::test_f": {"file": "tests/test_f.py", "code": [0, 3], **row},
            "tests/test_g.py::test_g": {"file": "tests/test_g.py", "code": [1, 2, 4], **row},
        },
        "digests": {
            path: impact.content_digest(text.encode("utf-8")) for path, text in MAPPED.items()
        },
        "import_time": [],
        "import_reads": {},
    }
    _write(
        repo,
        (impact.map_directory(repo) / impact.MAP_FILE_NAME).relative_to(repo).as_posix(),
        json.dumps(payload),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "AIWorkHub Test")
    _git(root, "config", "core.autocrlf", "false")
    # The recorder map is runtime state, never an uncommitted canonical path.
    for relative, text in {**MAPPED, ".gitignore": ".aiworkhub/\n"}.items():
        _write(root, relative, text)
    _git(root, "add", ".")
    _git(root, "commit", "-m", "base")
    _write_map(root)
    return root


@pytest.fixture()
def workspace(repo: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AIWORKHUB_WORKTREE_ROOT", str(tmp_path / "worktrees"))
    ws = create_workspace(repo, "drift-correction", CARD, "validation")
    _write(ws.path, "pkg/mod.py", CANDIDATE)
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


def _run(workspace, reuse=None):
    """The declared run; ``calls[0]`` is what it executed (later calls are neighbours)."""
    runner = _Runner()
    rows, snapshot = validation.run_full_snapshot_validations(
        workspace, CARD, {}, CHANGED,
        create_snapshot=create_combined_validation_workspace,
        cleanup_workspace=cleanup_workspace,
        run_validations=runner,
        route_resolver=_route,
        baseline_comparer=lambda *a, **k: [],
        reuse=reuse,
    )
    return runner.calls, rows, snapshot


def _finalize(workspace):
    """The terminal review a real finalizer run on today's canonical records."""
    _calls, rows, snapshot = _run(workspace)
    assert snapshot["validations_all_passed"] is True
    return {"evidence": {"validation": rows, "quality_gate": {SNAPSHOT: snapshot}}}


def _drift(repo: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        _write(repo, relative, text)
    _git(repo, "add", *files)
    _git(repo, "commit", "-m", "peer")


def _correct(workspace, repo: Path, terminal, corrected: str = CORRECTED):
    """What the accept hands the declared run after writing ``corrected``."""
    target = workspace.path / "pkg" / "mod.py"
    identity = validation.combined_tree_identity(
        workspace, CARD, {}, CHANGED, route_resolver=_route
    )
    originals = {"pkg/mod.py": target.read_bytes()}
    _write(workspace.path, "pkg/mod.py", corrected)
    return accept_review._finalizer_validation_reuse(
        terminal,
        correction_record={"paths": CHANGED},
        workspace=workspace,
        card=CARD,
        changed=CHANGED,
        pre_correction_identity=identity,
        correction_originals=originals,
        canonical_root=repo,
    )


def _verdicts(reuse) -> list[str]:
    assert reuse[KEY]["trigger"] == "drift_plus_correction"
    return [entry["decision"] for entry in reuse[KEY]["decisions"]]


def _reasons(reuse) -> set[str]:
    return {entry["reason"] for entry in reuse[KEY]["decisions"]}


# --- rows no moved line reaches are carried over ---------------------------------


def test_unreached_rows_carry_over_and_are_not_executed(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    reuse = _correct(workspace, repo, terminal)
    assert _verdicts(reuse) == ["reused", "reused"]
    assert SNAPSHOT not in reuse  # never mistaken for a whole-tree record

    calls, rows, snapshot = _run(workspace, reuse)
    assert not any(command in COMMANDS for call in calls for command in call)
    assert [row["command"] for row in rows] == COMMANDS
    assert all(row["semantic_reuse"] is True for row in rows)
    evidence = snapshot[validation.SEMANTIC_EVIDENCE_KEY]
    assert evidence["trigger"] == "drift_plus_correction"
    digests = {entry["selector_digest"] for entry in evidence["decisions"]}
    assert len(digests) == 1 and len(digests.pop()) == 64


# --- a row any moved line reaches runs again --------------------------------------


def test_drift_on_an_executed_function_reruns_exactly_that_row(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_HELPER_MOVED})
    reuse = _correct(workspace, repo, terminal)
    assert _verdicts(reuse) == ["reused", "rerun"]
    calls, rows, _snapshot = _run(workspace, reuse)
    assert calls[0] == [CMD_G]
    assert [row.get("semantic_reuse", False) for row in rows] == [True, False]


def test_a_corrected_function_reruns_its_row(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    reuse = _correct(workspace, repo, terminal, CORRECTED.replace(*F_REWRITTEN))
    assert _verdicts(reuse) == ["rerun", "reused"]


def test_a_candidate_function_reruns_its_row(workspace, repo) -> None:
    # The correction leaves f alone, but the recorder never saw the candidate's f.
    _write(workspace.path, "pkg/mod.py", CANDIDATE.replace(*F_REWRITTEN))
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    reuse = _correct(workspace, repo, terminal, CORRECTED.replace(*F_REWRITTEN))
    assert _verdicts(reuse) == ["rerun", "reused"]


def test_a_correction_restoring_canonical_lines_reruns_their_row(workspace, repo) -> None:
    # f is back to its canonical bytes, so the diff from the finalizer's commit no
    # longer shows it; the finalizer's f row still ran the candidate's other bytes.
    _write(workspace.path, "pkg/mod.py", CANDIDATE.replace(*F_REWRITTEN))
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    assert _verdicts(_correct(workspace, repo, terminal)) == ["rerun", "reused"]


# --- fail closed -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("drift", "reason"),
    [
        ({"pkg/other.py": "def h():\n    return 5\n"}, "unmapped_changed_path:pkg/other.py"),
        ({"docs/readme.md": "moved\n"}, "non_python_changed_path:docs/readme.md"),
    ],
)
def test_an_unmapped_drift_path_reruns_every_row(workspace, repo, drift, reason) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED, **drift})
    reuse = _correct(workspace, repo, terminal)
    assert _verdicts(reuse) == ["rerun", "rerun"] and _reasons(reuse) == {reason}
    assert _run(workspace, reuse)[0][0] == COMMANDS


def test_an_uncommitted_peer_path_counts_as_drift(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _write(repo, "pkg/util.py", UTIL_HELPER_MOVED)
    assert _verdicts(_correct(workspace, repo, terminal)) == ["reused", "rerun"]


def test_drift_on_a_candidate_path_reruns_every_row(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/mod.py": MODULE.replace("    return 2\n", "    return 22\n")})
    reuse = _correct(workspace, repo, terminal)
    # Either the merged candidate is no longer the recorded one, or the overlap refuses.
    assert reuse is None or _verdicts(reuse) == ["rerun", "rerun"]


def test_a_selector_error_reruns_every_row(workspace, repo, monkeypatch) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})

    def boom(*_args, **_kwargs):
        raise RuntimeError("selector broke")

    monkeypatch.setattr(impact, "select_tests", boom)
    reuse = _correct(workspace, repo, terminal)
    assert _verdicts(reuse) == ["rerun", "rerun"]
    assert _reasons(reuse) == {"selector_error:RuntimeError"}


def _red_row(evidence) -> None:
    evidence["validation"][0]["returncode"] = 1


def _no_record(evidence) -> None:
    del evidence["quality_gate"]


def _no_base(evidence) -> None:
    del evidence["quality_gate"][SNAPSHOT]["snapshot_base_oid"]


def _other_run_inputs(evidence) -> None:
    evidence["quality_gate"][SNAPSHOT]["tree_identity_run_inputs_sha256"] = "0" * 64


def _dirty_canonical(evidence) -> None:
    evidence["quality_gate"][SNAPSHOT]["combined_tree"]["canonical_delta_paths"] = ["pkg/util.py"]


@pytest.mark.parametrize(
    "spoil", [_red_row, _no_record, _no_base, _other_run_inputs, _dirty_canonical]
)
def test_an_unusable_finalizer_record_is_the_full_run(workspace, repo, spoil) -> None:
    terminal = json.loads(json.dumps(_finalize(workspace)))
    spoil(terminal["evidence"])
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    assert _correct(workspace, repo, terminal) is None


def test_canonical_moving_after_the_proof_voids_it(workspace, repo) -> None:
    terminal = _finalize(workspace)
    _drift(repo, {"pkg/util.py": UTIL_SPARE_MOVED})
    reuse = _correct(workspace, repo, terminal)
    assert _verdicts(reuse) == ["reused", "reused"]
    _drift(repo, {"pkg/util.py": UTIL_HELPER_MOVED})
    calls, rows, snapshot = _run(workspace, reuse)
    assert calls[0] == COMMANDS
    assert not any(row.get("semantic_reuse") for row in rows)
    decisions = snapshot[validation.SEMANTIC_EVIDENCE_KEY]["decisions"]
    assert {entry["reason"] for entry in decisions} == {"canonical_moved_since_proof"}


# --- the existing correction-only proof is tried first -------------------------------


def test_without_drift_the_correction_proof_still_decides(workspace, repo) -> None:
    terminal = _finalize(workspace)
    reuse = _correct(workspace, repo, terminal)
    assert reuse[KEY]["trigger"] == "manager_correction"
    assert [entry["decision"] for entry in reuse[KEY]["decisions"]] == ["reused", "reused"]


# --- git-free: the composition and the guards, on stand-in proofs ---------------------


def _stub_proof(selected, changed, digest, recorded=("tests/test_f.py", "tests/test_g.py")):
    return {
        "ok": True, "reason": "selector_proved", "selected": list(selected),
        "changed_paths": list(changed), "recorded_tests": list(recorded),
        "selector_digest": digest,
    }


@pytest.fixture()
def stand_in(monkeypatch, tmp_path: Path):
    """``decide(**changes)`` over stubbed proofs, drift and finalizer record."""
    from types import SimpleNamespace

    base, head = "a" * 40, "b" * 40
    state = {
        "moved": _stub_proof([], ["pkg/util.py"], "1" * 64),
        "corrected": _stub_proof([], ["pkg/mod.py"], "2" * 64),
        "committed": frozenset({"pkg/util.py"}),
        "asked": [],
    }
    record = {
        "request_id": "r", "source_base_oid": base, "validations_all_passed": True,
        "snapshot_base_oid": base, "tree_identity_head_oid": base,
        "tree_identity_run_inputs_sha256": "c" * 64,
        "combined_tree": {"canonical_delta_paths": []},
    }

    def moved(_workspace, _repo, pinned, drift, candidate):
        state["asked"].append((pinned, sorted(drift), sorted(candidate)))
        if isinstance(state["moved"], Exception):
            raise state["moved"]
        return state["moved"]

    monkeypatch.setattr(validation, "_head_move_proof", moved)
    monkeypatch.setattr(validation, "_correction_proof", lambda *a, **k: state["corrected"])
    monkeypatch.setattr(validation, "committed_delta_paths", lambda *a, **k: state["committed"])
    monkeypatch.setattr(
        validation._worker_workspace, "_canonical_worktree_delta_paths", lambda _repo: []
    )
    identity = validation.TreeIdentity(
        "d" * 64, key=validation.CLOSURE_KEY, head_oid=head,
        run_inputs="c" * 64, canonical="e" * 64,
    )

    def decide(*, rows=None, **changes):
        passed = [{"command": c, "returncode": 0, "timed_out": False} for c in COMMANDS]
        return validation.drift_correction_semantic_reuse(
            SimpleNamespace(request_id="r", base_oid=base), CARD,
            {SNAPSHOT: {**record, **changes}, "validations": passed if rows is None else rows},
            identity=identity, candidate=CHANGED, correction_paths=["pkg/extra.py"],
            originals={}, canonical_root=tmp_path,
        )

    return SimpleNamespace(state=state, decide=decide, identity=identity, base=base)


def test_one_proof_covers_drift_candidate_and_correction(stand_in) -> None:
    reuse = stand_in.decide()
    assert _verdicts(reuse) == ["reused", "reused"]
    assert stand_in.state["asked"] == [
        (stand_in.base, ["pkg/util.py"], ["pkg/extra.py", "pkg/mod.py"])
    ]


@pytest.mark.parametrize(
    ("side", "verdicts"), [("moved", ["rerun", "reused"]), ("corrected", ["rerun", "reused"])]
)
def test_a_test_either_proof_selects_reruns_its_row(stand_in, side, verdicts) -> None:
    stand_in.state[side] = _stub_proof(["tests/test_f.py::test_f"], ["pkg/util.py"], "3" * 64)
    assert _verdicts(stand_in.decide()) == verdicts


@pytest.mark.parametrize("side", ["moved", "corrected"])
def test_either_proof_unproven_reruns_every_row(stand_in, side) -> None:
    stand_in.state[side] = {"ok": False, "reason": "unmapped_changed_path:x.py"}
    reuse = stand_in.decide()
    assert _verdicts(reuse) == ["rerun", "rerun"]
    assert _reasons(reuse) == {"unmapped_changed_path:x.py"}


def test_a_raising_proof_reruns_every_row(stand_in) -> None:
    stand_in.state["moved"] = RuntimeError("broke")
    reuse = stand_in.decide()
    assert _verdicts(reuse) == ["rerun", "rerun"]
    assert _reasons(reuse) == {"selector_error:RuntimeError"}


@pytest.mark.parametrize(
    "changes",
    [
        {"rows": []},
        {"rows": [{"command": CMD_F, "returncode": 1}, {"command": CMD_G, "returncode": 0}]},
        {"validations_all_passed": False},
        {"request_id": "other"},
        {"snapshot_base_oid": None},
        {"snapshot_base_oid": "--output=x"},
        {"tree_identity_head_oid": "f" * 40},
        {"tree_identity_run_inputs_sha256": None},
        {"combined_tree": {}},
        {"combined_tree": {"canonical_delta_paths": ["pkg/util.py"]}},
    ],
)
def test_an_unknown_finalizer_tree_proves_nothing(stand_in, changes) -> None:
    assert stand_in.decide(**changes) is None


@pytest.mark.parametrize("committed", [None, frozenset()])
def test_unknown_or_absent_drift_proves_nothing(stand_in, committed) -> None:
    stand_in.state["committed"] = committed
    assert stand_in.decide() is None


def test_a_block_holds_only_on_the_canonical_it_was_proven_on(stand_in) -> None:
    reuse = stand_in.decide()
    proven, _evidence = validation._semantic_proven_rows(reuse, COMMANDS, stand_in.identity)
    assert sorted(proven) == [0, 1]
    assert all(row["semantic_reuse"] is True for row in proven.values())
    moved = validation.TreeIdentity(
        "d" * 64, key=validation.CLOSURE_KEY, head_oid="b" * 40, canonical="0" * 64
    )
    for identity in (moved, None):
        proven, evidence = validation._semantic_proven_rows(reuse, COMMANDS, identity)
        assert proven == {}
        assert {e["reason"] for e in evidence["decisions"]} == {"canonical_moved_since_proof"}
