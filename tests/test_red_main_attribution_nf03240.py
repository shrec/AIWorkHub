"""NF-2026-03240: a test already red on the HEAD the rows were validated on is the base's.

Before this fix every base replay pinned the card's claim commit, so a test that turned red on
main after the claim was replayed on the old, green commit and blamed on the candidate.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_failure_cause,
    host_validation_stage as hvs,
    task_store,
    validation_auto_rework as auto,
    validation_base_triage as vbt,
    worker_materialize,
    worker_workspace as ww,
)
from aiworkhub import process_launcher_validation as plv  # noqa: E402

_REQ = "req-red-main-0001"
_TASK = "TASK_RED_MAIN"
_CMD = "python -m pytest -q tests/test_x.py"
_ADAPTER = "claude_cli"
_RED_TAIL = "FAILED tests/test_x.py::test_a - AssertionError\n========== 1 failed in 0.1s ==========\n"
_GREEN_TAIL = "========== 1 passed in 0.1s ==========\n"
_CARD = {"task_id": _TASK, "runner": "claude", "topic": "t", "validation_roles": ["reproduction"]}


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def claim_and_head(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose claim commit has the test green and whose HEAD has it red (main moved)."""
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "ci@example.invalid")
    _git(repo, "config", "user.name", "ci")
    test_file = repo / "tests" / "test_x.py"
    test_file.write_text("def test_a():\n    assert True\n", encoding="utf-8")
    _git(repo, "add", "tests/test_x.py")
    _git(repo, "commit", "-q", "-m", "claim")
    claim = _git(repo, "rev-parse", "HEAD")
    test_file.write_text("def test_a():\n    assert False\n", encoding="utf-8")
    _git(repo, "add", "tests/test_x.py")
    _git(repo, "commit", "-q", "-m", "main turns red")
    return repo, claim, _git(repo, "rev-parse", "HEAD")


class _Replay:
    """Stands in for run_base: the command is red exactly on ``red_oids``; records each replay."""

    def __init__(self, red_oids: set[str]) -> None:
        self.red_oids = red_oids
        self.replays: list[str] = []

    def __call__(self, repo, card, adapter_id, base_oid, commands):
        self.replays.append(base_oid)
        red = base_oid in self.red_oids
        return [
            {
                "declared_command": command,
                "returncode": 1 if red else 0,
                "stdout_tail": _RED_TAIL if red else _GREEN_TAIL,
                "stderr_tail": "",
            }
            for command in commands
        ]


def _install_replay(monkeypatch: pytest.MonkeyPatch, red_oids: set[str]):
    """Replace the base run and record the base oid every triage is asked to judge on."""
    replay = _Replay(red_oids)
    real_triage = vbt.triage
    judged: list[str] = []

    def recording_triage(repo, **kwargs):
        judged.append(kwargs["base_oid"])
        return real_triage(repo, **kwargs)

    monkeypatch.setattr(vbt, "run_base", replay)
    monkeypatch.setattr(vbt, "triage", recording_triage)
    return replay, judged


def _candidate_row() -> dict:
    return {"declared_command": _CMD, "returncode": 1, "stdout_tail": _RED_TAIL, "stderr_tail": ""}


def _evidence(validated_oid: str | None, identity_oid: str) -> dict:
    evidence: dict = {
        "request_id": _REQ,
        "validation": [_candidate_row()],
        "request_identity": {"request_id": _REQ, "base_oid": identity_oid},
    }
    if validated_oid is not None:
        evidence[vbt.VALIDATED_OID_FIELD] = validated_oid
    return evidence


def test_resolver_uses_a_recorded_commit_and_falls_back_otherwise(claim_and_head):
    repo, claim, head = claim_and_head
    assert vbt.resolve_replay_oid(repo, head, claim) == head
    assert vbt.resolve_replay_oid(repo, claim, head) == claim
    assert vbt.resolve_replay_oid(repo, None, claim) == claim
    assert vbt.resolve_replay_oid(repo, "", claim) == claim
    assert vbt.resolve_replay_oid(repo, "d" * 40, claim) == claim  # not a commit in this repo
    assert vbt.resolve_replay_oid(repo, "-" + head[1:], claim) == claim  # option-shaped, not hex


def test_absent_field_runs_no_git(claim_and_head, monkeypatch):
    repo, claim, _head = claim_and_head

    def refuse(*_args, **_kwargs):
        raise AssertionError("no git call without a recorded oid")

    monkeypatch.setattr(vbt.subprocess, "run", refuse)
    assert vbt.resolve_replay_oid(repo, None, claim) == claim


def test_red_on_the_validated_head_is_base_failed_not_the_candidates(claim_and_head, monkeypatch):
    repo, claim, head = claim_and_head
    replay, judged = _install_replay(monkeypatch, {head})
    triage = vbt.triage(
        repo,
        card=_CARD,
        base_oid=vbt.resolve_replay_oid(repo, head, claim),
        adapter_id=_ADAPTER,
        commands=[_CMD],
        candidate_rows={_CMD: _candidate_row()},
    )
    assert triage["outcome"] == vbt.BASE_FAILED
    assert replay.replays == [head]
    assert judged == [head]


def test_green_on_the_validated_head_keeps_the_failure_on_the_candidate(claim_and_head, monkeypatch):
    repo, claim, head = claim_and_head
    # Red only on the claim commit: the validated HEAD is green, so the candidate owns the failure.
    replay, _judged = _install_replay(monkeypatch, {claim})
    triage = vbt.triage(
        repo,
        card=_CARD,
        base_oid=vbt.resolve_replay_oid(repo, head, claim),
        adapter_id=_ADAPTER,
        commands=[_CMD],
        candidate_rows={_CMD: _candidate_row()},
    )
    assert triage["outcome"] == vbt.BASE_PASSED
    assert replay.replays == [head]


def test_auto_return_replays_on_the_validated_head(claim_and_head, monkeypatch):
    repo, claim, head = claim_and_head
    replay, judged = _install_replay(monkeypatch, {head})
    card = {**_CARD, "terminal_review": {"evidence": _evidence(head, claim)}}
    triage, _packet = auto._base_triage(repo, card, {"adapter_id": _ADAPTER})
    assert triage["outcome"] == vbt.BASE_FAILED
    assert judged == [head]
    assert replay.replays == [head]


def test_auto_return_without_the_field_replays_on_the_claim(claim_and_head, monkeypatch):
    repo, claim, head = claim_and_head
    replay, judged = _install_replay(monkeypatch, {head})
    card = {**_CARD, "terminal_review": {"evidence": _evidence(None, claim)}}
    triage, _packet = auto._base_triage(repo, card, {"adapter_id": _ADAPTER})
    assert judged == [claim]
    assert replay.replays == [claim]
    assert triage["outcome"] == vbt.BASE_PASSED


def test_accept_failure_cause_replays_on_the_validated_head(claim_and_head, monkeypatch):
    repo, claim, head = claim_and_head
    replay, judged = _install_replay(monkeypatch, {head})
    card = {**_CARD, "terminal_review": {"evidence": _evidence(head, claim)}}
    monkeypatch.setattr(task_store, "get_task", lambda _repo, _task_id: card)
    manager = SimpleNamespace(repo=repo, _request_events=lambda _rid: [{"adapter_id": _ADAPTER}])
    summary = accept_failure_cause._base_triage(manager, _REQ, _TASK, [_CMD], [_candidate_row()])
    assert summary is not None and summary["outcome"] == vbt.BASE_FAILED
    assert judged == [head]
    assert replay.replays == [head]


def test_host_base_pins_one_replay_to_the_head_the_candidate_validated_on(
    claim_and_head, monkeypatch, tmp_path
):
    repo, claim, head = claim_and_head
    combined = SimpleNamespace(
        repo=repo,
        path=tmp_path / "combined",
        home=tmp_path / "combined_home",
        base_oid=head,
        allowed_writes=("tests/test_x.py",),
    )
    monkeypatch.setattr(
        ww,
        "create_combined_validation_workspace",
        lambda *_a, **_kw: (combined, {"workspace_prepare": {"status": "succeeded"}}),
    )
    pinned: list[str] = []

    def create_workspace(repo_, _name, _card, _role, *, pinned_base_oid=None):
        pinned.append(pinned_base_oid)
        return SimpleNamespace(
            repo=Path(repo_),
            path=tmp_path / "base",
            home=tmp_path / "base_home",
            base_oid=pinned_base_oid,
            allowed_writes=(),
        )

    monkeypatch.setattr(ww, "create_workspace", create_workspace)
    monkeypatch.setattr(worker_materialize, "expand_full_tree", lambda *_a, **_kw: {"mode": "full"})
    monkeypatch.setattr(hvs, "host_runner", lambda tree, root: hvs.HostRunner(tree, root))
    workspace = SimpleNamespace(
        repo=repo, path=repo, base_oid=claim, allowed_writes=("tests/test_x.py",)
    )
    ops = hvs.workspace_tree_ops(
        workspace, _CARD, ["tests/test_x.py"], state_dir=hvs.stage_dir(repo, _REQ)
    )
    candidate = ops.build_candidate()
    assert candidate.record[vbt.VALIDATED_OID_FIELD] == head
    base = ops.build_base()
    assert pinned == [head]  # exactly one base workspace, on the validated HEAD
    assert base.record["base_oid"] == head


def test_the_recorded_stage_result_carries_the_validated_head_to_the_auto_return(
    claim_and_head, monkeypatch, tmp_path
):
    """Record -> stage result file -> evidence reader -> replay: no evidence is hand-built with the oid."""
    repo, claim, head = claim_and_head
    replay, judged = _install_replay(monkeypatch, {head})
    combined = SimpleNamespace(
        repo=repo,
        path=tmp_path / "combined",
        home=tmp_path / "combined_home",
        base_oid=head,
        allowed_writes=("tests/test_x.py",),
    )
    monkeypatch.setattr(
        ww,
        "create_combined_validation_workspace",
        lambda *_a, **_kw: (combined, {"workspace_prepare": {"status": "succeeded"}}),
    )
    monkeypatch.setattr(hvs, "host_runner", lambda tree, root: hvs.HostRunner(tree, root))
    workspace = SimpleNamespace(
        repo=repo, path=repo, base_oid=claim, allowed_writes=("tests/test_x.py",)
    )
    ops = hvs.workspace_tree_ops(
        workspace, _CARD, ["tests/test_x.py"], state_dir=hvs.stage_dir(repo, _REQ)
    )
    record = ops.build_candidate().record
    directory = hvs.stage_dir(repo, _REQ)
    directory.mkdir(parents=True, exist_ok=True)
    hvs._write_json(
        directory / hvs.RESULT_FILE,
        {"request_id": _REQ, "tree": {"path": str(combined.path), "record": record}},
    )
    card = {**_CARD, "terminal_review": {"evidence": _evidence(None, claim)}}
    triage, _packet = auto._base_triage(repo, card, {"adapter_id": _ADAPTER})
    assert triage["outcome"] == vbt.BASE_FAILED
    assert judged == [head]
    assert replay.replays == [head]


# NF-2026-03400: a sandbox run (no host stage) records the combined tree's HEAD on its failure.


def _combined_tree_failure(tmp_path: Path, monkeypatch, snapshot) -> tuple[ww.ValidationRunError, list]:
    """Run the real run_full_snapshot_validations over a red combined tree; return what it raised."""
    monkeypatch.setattr(plv, "combined_tree_identity", lambda *_a, **_k: None)
    workspace = SimpleNamespace(
        request_id=_REQ,
        repo=tmp_path / "repo",
        base_oid="c" * 40,
        path=tmp_path / "worktree",
        home=tmp_path / "home",
    )
    cleaned: list = []
    red_row = {**_candidate_row(), "command": _CMD}

    def run_validations(_workspace, _commands, **_route):
        raise ww.ValidationRunError("validation_failed:red", [dict(red_row)])

    def baseline_comparer(*_a, **_k):
        raise ww.WorkspaceError("baseline_unavailable")

    with pytest.raises(ww.ValidationRunError) as caught:
        plv.run_full_snapshot_validations(
            workspace,
            {"validation": [_CMD]},
            {},
            ["tests/test_x.py"],
            create_snapshot=lambda *_a: (snapshot, {"merged_paths": {}}),
            cleanup_workspace=lambda *a, **_k: cleaned.append(a),
            run_validations=run_validations,
            route_resolver=lambda _metadata: {},
            baseline_comparer=baseline_comparer,
        )
    return caught.value, cleaned


def _snapshot(tmp_path: Path, head: str) -> SimpleNamespace:
    return SimpleNamespace(
        base_oid=head, repo=tmp_path / "repo", path=tmp_path / "snap", home=tmp_path / "snap-home"
    )


def test_a_red_combined_tree_run_raises_the_same_error_carrying_the_validated_head(
    claim_and_head, monkeypatch, tmp_path
):
    _repo, _claim, head = claim_and_head
    exc, cleaned = _combined_tree_failure(tmp_path, monkeypatch, _snapshot(tmp_path, head))
    assert exc.results and exc.results[0]["command"] == _CMD  # rows are untouched
    assert "baseline_comparison_failed" in str(exc)  # text is untouched
    assert plv.validated_base_evidence(exc) == {vbt.VALIDATED_OID_FIELD: head}
    assert len(cleaned) == 1  # the combined tree is still cleaned up


def test_a_snapshot_with_an_empty_base_oid_adds_no_field_and_no_new_error(monkeypatch, tmp_path):
    exc, _cleaned = _combined_tree_failure(tmp_path, monkeypatch, _snapshot(tmp_path, ""))
    assert not hasattr(exc, vbt.VALIDATED_OID_FIELD)
    assert plv.validated_base_evidence(exc) == {}


def test_tagging_a_double_without_a_base_oid_never_raises():
    exc = ww.WorkspaceError("x")
    plv._tag_validated_base(exc, SimpleNamespace())  # the run's own reads of base_oid are not this helper's
    assert plv.validated_base_evidence(exc) == {}


def test_a_failure_that_did_not_come_from_the_combined_tree_adds_no_field():
    assert plv.validated_base_evidence(ww.WorkspaceError("quality_gate_blocked")) == {}
    assert plv.validated_base_evidence(ww.ValidationRunError("validation_failed:x", [])) == {}


def test_the_finalizer_adds_the_field_before_the_auto_return_plans():
    source = (_SRC / "aiworkhub" / "process_launcher.py").read_text(encoding="utf-8")
    wired = source.index("validated_base_evidence(exc)")
    assert wired < source.index("validation_auto_rework.plan(self.repo, metadata, terminal_state")
    assert source.count("validated_base_evidence(") == 1


def test_red_on_the_validated_head_is_base_failed_when_the_oid_came_from_the_run(
    claim_and_head, monkeypatch, tmp_path
):
    repo, claim, head = claim_and_head
    exc, _cleaned = _combined_tree_failure(tmp_path, monkeypatch, _snapshot(tmp_path, head))
    replay, judged = _install_replay(monkeypatch, {head})
    evidence = {**_evidence(None, claim), **plv.validated_base_evidence(exc)}
    card = {**_CARD, "terminal_review": {"evidence": evidence}}
    triage, _packet = auto._base_triage(repo, card, {"adapter_id": _ADAPTER})
    assert triage["outcome"] == vbt.BASE_FAILED
    assert judged == [head]
    assert replay.replays == [head]


def test_green_on_the_validated_head_stays_the_candidates_when_the_oid_came_from_the_run(
    claim_and_head, monkeypatch, tmp_path
):
    repo, claim, head = claim_and_head
    exc, _cleaned = _combined_tree_failure(tmp_path, monkeypatch, _snapshot(tmp_path, head))
    replay, judged = _install_replay(monkeypatch, {claim})
    evidence = {**_evidence(None, claim), **plv.validated_base_evidence(exc)}
    card = {**_CARD, "terminal_review": {"evidence": evidence}}
    triage, _packet = auto._base_triage(repo, card, {"adapter_id": _ADAPTER})
    assert triage["outcome"] == vbt.BASE_PASSED
    assert judged == [head]
    assert replay.replays == [head]
