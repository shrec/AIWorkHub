"""NF-2026-01018: a host job on a sealed candidate, and the accept gate that waits for it.

The candidate resolver, the overlay, the step engine, the gate and the task
store are real. Only the git touch points (``plain_repo``), the process manager
and the accept commit are substituted.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

# One fixture owner: the engine fixtures of the NF-2026-02500 suite.
from test_host_job_nf02500 import PY, _git, _run, _start, db, plain_repo, repo  # noqa: E402,F401

from aiworkhub import (  # noqa: E402
    accept_commit,
    core,
    host_job,
    process_launcher,
    process_launcher_accept_review,
    server,
    task_store,
    worker_workspace,
)

REQUEST_ID = "c" * 32
TASK_ID = "NF-CANDIDATE-GATE"


class _Candidate:
    """One review card whose sealed worktree the tests edit and re-seal."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        base = self.root / ".aiworkhub" / "runtime" / "worktrees" / REQUEST_ID
        self.worktree = base / "worktree"
        self.worktree.mkdir(parents=True)
        (base / "home").mkdir()
        self.accepts: list[str] = []
        self.during_validation: Any = lambda: None
        self.card: dict[str, Any] = {
            "task_id": TASK_ID,
            "status": "review",
            "worker_status": "review",
            "terminal_substatus": "review_ready",
            "terminal_review": {"evidence": {
                "workspace": {
                    "request_id": REQUEST_ID, "repo": str(self.root), "path": str(self.worktree),
                    "home": str(base / "home"), "allowed_writes": ["version.txt"],
                    "parent_baseline": {},
                },
            }},
        }

    def seal(self, files: dict[str, str | None]) -> None:
        hashes: dict[str, str | None] = {}
        for name, text in files.items():
            if text is None:
                hashes[name] = None
                continue
            (self.worktree / name).write_bytes(text.encode("utf-8"))
            hashes[name] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.card["terminal_review"]["evidence"]["changed_path_hashes"] = hashes

    def digest(self) -> str:
        return host_job.review_candidate_identity(TASK_ID, repo=self.root)["candidate_sha256"]

    # What ``process_launcher.default_manager()`` is asked for here.
    @property
    def repo(self) -> Path:
        return self.root

    def _request_events(self, request_id: str) -> list[dict[str, Any]]:
        known = request_id == REQUEST_ID
        return [{"task_id": TASK_ID, "state": self.card["terminal_substatus"]}] if known else []

    def _show_task(self, _task_id: str) -> dict[str, Any]:
        return {"returncode": 0, "stdout": json.dumps(self.card)}

    def accept_review(self, request_id: str, task_id: str, **_kwargs: Any) -> dict[str, Any]:
        self.during_validation()
        refusal = process_launcher_accept_review.promotion_section_enter()
        if refusal is not None:
            return {**refusal, "request_id": request_id, "task_id": task_id}
        self.accepts.append(request_id)
        return {"ok": True, "request_id": request_id, "task_id": task_id,
                "promoted_paths": ["version.txt"]}


def _install(root: Path, monkeypatch: pytest.MonkeyPatch) -> _Candidate:
    assert task_store.initialize_repository(root)["ok"]
    made = _Candidate(root)
    made.seal({"version.txt": "candidate\n"})
    monkeypatch.setattr(process_launcher, "default_manager", lambda: made)
    monkeypatch.setattr(task_store, "get_task", lambda _root, _task_id, **_kw: dict(made.card))
    monkeypatch.setattr(core, "repo_root", lambda: made.root)
    return made


@pytest.fixture
def candidate(plain_repo: Path, monkeypatch: pytest.MonkeyPatch) -> _Candidate:  # noqa: F811
    monkeypatch.setattr(host_job, "_canonical_delta", lambda _root: [])
    return _install(plain_repo, monkeypatch)


@pytest.fixture
def accept(candidate: _Candidate, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(server, "_accept_in_flight_refusal", lambda *_a: None)
    monkeypatch.setattr(accept_commit, "snapshot_before_accept", lambda _root, auto_commit: object())
    monkeypatch.setattr(
        accept_commit, "commit_promoted",
        lambda *_a, **_k: {"state": "committed", "sha": "0" * 40, "paths": []},
    )
    monkeypatch.setattr(core, "schedule_posix_replay_after_accept", lambda *_a, **_k: {})

    def call(**kwargs: Any) -> dict[str, Any]:
        return server.aiworkhub_agent_accept_review(request_id=REQUEST_ID, task_id=TASK_ID, **kwargs)

    return call


def _gate(candidate: _Candidate, db: Path, step: str = "build", **kwargs: Any) -> dict[str, Any]:  # noqa: F811
    return _start(candidate.root, db, [_run(step)], candidate=REQUEST_ID, gate=True, **kwargs)


def _refused(candidate: _Candidate, db: Path, /, **kwargs: Any) -> str:  # noqa: F811
    """The refusal of one start, which must leave neither a job nor a tree."""
    options = {"steps": [_run("build")], "candidate": REQUEST_ID, **kwargs}
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.start(candidate.root, options.pop("steps"), db_path=db, spawn=False, **options)
    assert host_job.list_jobs(candidate.root)["total"] == 0
    assert not list(candidate.worktree.parent.parent.glob(f"{host_job.TREE_PREFIX}*/worktree"))
    assert not host_job.gate_registered(candidate.root, TASK_ID)
    return str(caught.value)


# --- the candidate tree -----------------------------------------------------------


def test_job_runs_on_the_sealed_candidate_composed_over_canonical(
    candidate: _Candidate, db: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    base_tree = host_job._create_tree

    def tree_with_deleted_file(root: Path, job_id: str, oid: str) -> Path:
        tree = base_tree(root, job_id, oid)
        (tree / "gone.txt").write_text("canonical", encoding="utf-8")
        return tree

    monkeypatch.setattr(host_job, "_create_tree", tree_with_deleted_file)
    # Canonical's uncommitted delta: a file of its own, and the path the candidate changes.
    (candidate.root / "delta.txt").write_text("uncommitted", encoding="utf-8")
    monkeypatch.setattr(host_job, "_canonical_delta", lambda _root: ["delta.txt", "version.txt"])
    candidate.seal({"version.txt": "candidate\n", "added.txt": "new\n", "gone.txt": None})

    reply = _start(candidate.root, db, [_run("build")], candidate=REQUEST_ID, outputs=["built.txt"])
    tree = Path(reply["tree"])
    assert reply["candidate"]["candidate_sha256"] == candidate.digest()
    assert (tree / "added.txt").read_bytes() == b"new\n"
    assert (tree / "delta.txt").read_text() == "uncommitted"
    assert not (tree / "gone.txt").exists()

    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED, record.get("error")
    # The step read the candidate's bytes, and canonical kept its own.
    assert (tree / "built.txt").read_text() == "candidate\n"
    assert (candidate.root / "version.txt").read_text() == "v1\n"
    # Without gate=True nothing is registered and accept is not held.
    assert host_job.host_check_refusal(TASK_ID) is None


def test_real_git_tree_carries_the_candidate_and_the_uncommitted_delta(
    repo: Path, db: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    made = _install(repo, monkeypatch)
    (repo / "job.py").write_text("print('uncommitted canonical')\n", encoding="utf-8")
    reply = _start(repo, db, [_run("build")], candidate=REQUEST_ID)
    tree = Path(reply["tree"])
    assert reply["pinned_commit"] == _git(repo, "rev-parse", "HEAD")
    assert (tree / "version.txt").read_bytes() == b"candidate\n"
    assert "uncommitted canonical" in (tree / "job.py").read_text()
    assert reply["candidate"]["candidate_sha256"] == made.digest()


def test_unknown_drifted_or_not_review_ready_request_is_refused(
    candidate: _Candidate, db: Path  # noqa: F811
) -> None:
    prefix = "host_job_candidate_refused:"
    assert _refused(candidate, db, candidate="d" * 32) == prefix + "candidate_request_not_found"
    assert _refused(candidate, db, candidate=" ") == prefix + "request_id_required"
    # The Source Graph resolver reads a validation_failed candidate; this gate must not.
    candidate.card["terminal_substatus"] = "validation_failed"
    assert _refused(candidate, db, gate=True) == prefix + "candidate_not_review_ready"
    candidate.card["terminal_substatus"] = "review_ready"
    (candidate.worktree / "version.txt").write_bytes(b"drifted\n")
    assert _refused(candidate, db, gate=True) == prefix + "candidate_hashes_drifted"


def test_bytes_that_drift_while_they_are_copied_are_refused(
    candidate: _Candidate, db: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    real = worker_workspace._overlay_regular_path

    def racing(source: Path, target: Path, relative: str) -> None:
        (Path(source) / relative).write_bytes(b"changed after the resolver's check\n")
        real(source, target, relative)

    monkeypatch.setattr(worker_workspace, "_overlay_regular_path", racing)
    assert _refused(candidate, db, gate=True) == "host_job_candidate_drifted:version.txt"


def test_contradictory_options_are_refused_by_name(candidate: _Candidate, db: Path) -> None:  # noqa: F811
    promote = [_run("build"), {"name": "p", "kind": "promote", "paths": ["built.txt"]}]
    cases: list[tuple[dict[str, Any], str]] = [
        ({"candidate": None, "gate": True}, "host_job_gate_and_outputs_need_candidate"),
        ({"candidate": None, "outputs": ["a"]}, "host_job_gate_and_outputs_need_candidate"),
        ({"commit": "main"}, "host_job_candidate_excludes_commit"),
        ({"steps": promote, "promote_allowed": ["*"]}, "host_job_candidate_cannot_promote"),
        ({"outputs": ["../x"]}, "host_job_output_path_outside_tree"),
        ({"outputs": ["a"] * (host_job.MAX_OUTPUTS + 1)}, "host_job_outputs_invalid"),
    ]
    for kwargs, reason in cases:
        assert _refused(candidate, db, **kwargs).split(":")[0] == reason, kwargs


# --- evidence ------------------------------------------------------------------------


def test_receipt_and_outputs_are_filed_on_the_candidate_and_shown_by_status(
    candidate: _Candidate, db: Path  # noqa: F811
) -> None:
    reply = _gate(candidate, db, outputs=["built.txt"])
    host_job.run_job(reply["record_path"])
    brief = host_job.status_reply(candidate.root, reply["job_id"])
    assert brief["gate"] is True and brief["candidate"]["request_id"] == REQUEST_ID
    (output,) = brief["candidate_outputs"]
    assert output["path"] == "built.txt"
    assert output["sha256"] == hashlib.sha256(Path(output["stored_path"]).read_bytes()).hexdigest()
    assert not Path(output["stored_path"]).is_relative_to(Path(reply["tree"]))  # outlives the tree

    evidence = brief["candidate_evidence"]
    assert evidence["state"] == "attached", evidence
    receipt = host_job.receipt_path(candidate.root, reply["job_id"]).read_bytes()
    assert evidence["receipt"]["sha256"] == hashlib.sha256(receipt).hexdigest()
    assert json.loads(receipt)["candidate_outputs"] == brief["candidate_outputs"]

    conn = core._canonical_connect(readonly=True, repo=candidate.root)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=?",
            (TASK_ID, host_job.HOST_JOB_EVIDENCE_EVENT),
        ).fetchall()
    finally:
        conn.close()
    (payload,) = [json.loads(row[0]) for row in rows]
    assert payload["candidate_sha256"] == candidate.digest() and payload["job_id"] == reply["job_id"]
    assert payload["outputs"] == brief["candidate_outputs"]


def test_a_missing_output_or_a_rewritten_candidate_is_never_green(
    candidate: _Candidate, db: Path  # noqa: F811
) -> None:
    record = host_job.run_job(_gate(candidate, db, outputs=["absent.bin"])["record_path"])
    assert record["state"] == host_job.STATE_FAILED
    assert record["error"] == "host_job_output_missing:absent.bin"

    candidate.seal({
        "version.txt": "candidate\n",
        "tamper.py": "open('version.txt', 'w').write('other bytes')\n",
    })
    steps = [{"name": "tamper", "argv": [PY, "tamper.py"]}]
    reply = _start(candidate.root, db, steps, candidate=REQUEST_ID, gate=True)
    record = host_job.run_job(reply["record_path"])
    assert record["rows"][-1]["rc"] == 0 and record["state"] == host_job.STATE_FAILED
    assert record["error"] == "host_job_candidate_tree_changed:version.txt"
    assert host_job.host_check_refusal(TASK_ID)["error"] == host_job.HOST_CHECK_FAILED


# --- the accept gate --------------------------------------------------------------------


def test_accept_is_blocked_while_pending_then_allowed_once_green(
    candidate: _Candidate, accept: Any, db: Path  # noqa: F811
) -> None:
    reply = _gate(candidate, db)
    blocked = accept()
    assert blocked["ok"] is False and blocked["error"] == "host_check_pending"
    assert blocked["job_id"] == reply["job_id"] and blocked["request_id"] == REQUEST_ID
    assert accept(detach=True)["error"] == "host_check_pending"
    assert candidate.accepts == []

    host_job.run_job(reply["record_path"])
    allowed = accept()
    assert allowed["ok"] is True, allowed
    assert candidate.accepts == [REQUEST_ID]


def test_a_red_job_blocks_until_a_retry_is_green(
    candidate: _Candidate, accept: Any, db: Path  # noqa: F811
) -> None:
    host_job.run_job(_gate(candidate, db, "fail")["record_path"])
    blocked = accept()
    assert blocked["error"] == "host_check_failed" and blocked["detail"] == "failed:fail"
    host_job.run_job(_gate(candidate, db)["record_path"])
    assert accept()["ok"] is True and candidate.accepts == [REQUEST_ID]


def test_a_new_candidate_digest_invalidates_the_green_result(
    candidate: _Candidate, accept: Any, db: Path  # noqa: F811
) -> None:
    host_job.run_job(_gate(candidate, db)["record_path"])
    assert host_job.host_check_refusal(TASK_ID) is None

    candidate.seal({"version.txt": "reworked\n"})
    blocked = accept()
    assert blocked["error"] == "host_check_pending"
    assert blocked["detail"] == "no_host_check_on_this_candidate"
    assert candidate.accepts == []

    host_job.run_job(_gate(candidate, db)["record_path"])
    assert accept()["ok"] is True


def test_a_gate_started_during_validation_still_holds_the_promotion(
    candidate: _Candidate, accept: Any, db: Path  # noqa: F811
) -> None:
    candidate.during_validation = lambda: _gate(candidate, db)
    blocked = accept()
    assert blocked["ok"] is False and blocked["error"] == "host_check_pending"
    assert candidate.accepts == []
    assert server._CANONICAL_SECTION_SINCE == {}


def test_a_green_check_does_not_cover_corrected_bytes(
    candidate: _Candidate, accept: Any, db: Path  # noqa: F811
) -> None:
    host_job.run_job(_gate(candidate, db)["record_path"])
    blocked = accept(manager_correction={"patch": "x"})
    assert blocked["error"] == "host_check_failed"
    assert blocked["detail"] == "manager_correction_bytes_not_measured"
    assert candidate.accepts == []


def test_the_auto_accept_lane_scope_is_held_by_the_same_gate(
    candidate: _Candidate, db: Path  # noqa: F811
) -> None:
    reply = _gate(candidate, db)
    with pytest.raises(server.HostCheckRefused, match="host_check_pending"):
        with server._TaskAcceptScope(TASK_ID):
            raise AssertionError("the lane must not accept")
    assert server._ACCEPTING_TASK_IDS == {} and server._CANONICAL_SECTION_SINCE == {}
    assert server._TASK_ACCEPT_CARD_LOCKS == {}
    host_job.run_job(reply["record_path"])
    with server._TaskAcceptScope(TASK_ID):
        pass


def test_accept_preview_names_the_host_check(
    candidate: _Candidate, db: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    reply = {"ok": True, "blocked": False, "blockers": []}
    manager = SimpleNamespace(accept_preview=lambda *_a, **_k: dict(reply))
    _gate(candidate, db)
    monkeypatch.setattr(process_launcher, "default_manager", lambda: manager)
    preview = server.aiworkhub_agent_accept_preview(request_id=REQUEST_ID, task_id=TASK_ID)
    assert preview["blocked"] is True
    assert [row["kind"] for row in preview["blockers"]] == ["host_check_pending"]


def test_unreadable_gate_state_refuses(candidate: _Candidate, db: Path) -> None:  # noqa: F811
    reply = _gate(candidate, db)
    host_job.run_job(reply["record_path"])
    (registration,) = host_job._gate_files(candidate.root, TASK_ID)
    kept = registration.read_bytes()
    registration.write_text("not json", encoding="utf-8")
    assert host_job.host_check_refusal(TASK_ID)["error"] == "host_check_failed"
    registration.write_bytes(kept)
    assert host_job.host_check_refusal(TASK_ID) is None
    Path(reply["record_path"]).unlink()
    assert host_job.host_check_refusal(TASK_ID)["error"] == "host_check_failed"


def test_a_gating_job_cannot_resume_past_the_step_that_failed(
    candidate: _Candidate, db: Path  # noqa: F811
) -> None:
    steps = [_run("build"), _run("check", argv=[PY, "job.py", "fail"]), _run("after")]
    reply = _start(candidate.root, db, steps, candidate=REQUEST_ID, gate=True)
    host_job.run_job(reply["record_path"])
    with pytest.raises(host_job.HostJobError) as caught:
        host_job.start(candidate.root, resume_job_id=reply["job_id"], resume_from="after", spawn=False)
    assert caught.value.reason == "host_job_gate_resume_skips_steps"
    resumed = host_job.start(
        candidate.root, resume_job_id=reply["job_id"], resume_from="check", spawn=False
    )
    assert resumed["attempt"] == 2
    assert host_job.host_check_refusal(TASK_ID)["error"] == "host_check_pending"


def test_tool_forwards_candidate_gate_and_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(host_job, "start_reply", lambda _root, **kwargs: seen.update(kwargs) or {})
    server.aiworkhub_manager_host_job_start(
        steps=[], candidate=REQUEST_ID, gate=True, outputs=["a.log"]
    )
    assert (seen["candidate"], seen["gate"], seen["outputs"]) == (REQUEST_ID, True, ["a.log"])
