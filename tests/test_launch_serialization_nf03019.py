"""NF-2026-03019: launch serializes cards whose SOURCE write scopes overlap.

A pending worktree card whose source ``allowed_writes`` overlap a processing or
review worktree card is not started: preflight adds the overlapping cards to its
``depends_on`` and refuses with ``serialized_behind:<ids>`` before any claim,
and dependency autolaunch starts it once they are accepted.  An explicit
``parallel_overlap=True`` launch runs in parallel with ``merge_risks`` reported,
an overlap confined to test/doc paths stays advisory, and an edge that would
close a dependency cycle is never added.
"""

from __future__ import annotations

import inspect
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    core,
    dependency_autolaunch,
    launch_phase_timing,
    process_launcher,
    task_store,
)

RUNNER = "codex_a"
TOPIC = "coding"
ADAPTER = "claude_cli"
NOW = "2026-01-01T00:00:00+00:00"


def _db(repo: Path) -> Path:
    _readiness, db_path = task_store._require_ready(repo)
    return Path(db_path)


def _insert_card(repo, task_id, *, status="pending", worker_status="unclaimed",
                 allowed_writes=None, depends_on=None, **extra):
    card = {
        "task_id": task_id, "runner": RUNNER, "topic": TOPIC,
        "allowed_writes": allowed_writes or [], "depends_on": depends_on or [],
        "priority": "", "status": status, "worker_status": worker_status, **extra,
    }
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
            "objective, card_json, created_at, updated_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, '', '', ?, ?, ?, '')",
            (task_id, RUNNER, TOPIC, status, worker_status, json.dumps(card), NOW, NOW),
        )
        conn.commit()
    finally:
        conn.close()


def _launched(repo, task_id, paths, *, status="processing", depends_on=None):
    """A launched worktree card (it carries a launch request id)."""
    _insert_card(
        repo, task_id, status=status, worker_status="claimed",
        launch_request_id=f"request-{task_id}", allowed_writes=paths,
        depends_on=depends_on,
    )


def _card(repo, task_id) -> dict[str, Any]:
    conn = sqlite3.connect(_db(repo))
    try:
        row = conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    finally:
        conn.close()
    return json.loads(row[0])


def _events(repo, task_id, event) -> list[dict[str, Any]]:
    conn = sqlite3.connect(_db(repo))
    try:
        rows = conn.execute(
            "SELECT payload_json FROM task_events WHERE task_id=? AND event=?", (task_id, event)
        ).fetchall()
    finally:
        conn.close()
    return [json.loads(row[0]) for row in rows]


def _accept(repo, task_id):
    card = _card(repo, task_id)
    card.update(status="finished", worker_status="done")
    conn = sqlite3.connect(_db(repo))
    try:
        conn.execute(
            "UPDATE tasks SET status='finished', worker_status='done', card_json=? WHERE task_id=?",
            (json.dumps(card), task_id),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def repo(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    task_store.initialize_repository(root)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.delenv("AIWORKHUB_REPO", raising=False)
    launch_phase_timing.COLLISION_GUARD_CACHE.clear()
    yield root
    launch_phase_timing.COLLISION_GUARD_CACHE.clear()


class _Snapshot:
    available = True
    missing: tuple[Any, ...] = ()


class _Toolchain:
    def evaluate(self, card: dict[str, Any]) -> _Snapshot:
        return _Snapshot()

    def repair(self, snapshot: _Snapshot) -> bool:
        return False


@pytest.fixture
def manager(repo, tmp_path, monkeypatch) -> process_launcher.ProcessManager:
    """A real ProcessManager over the real task DB that stops right after preflight."""

    def stop_after_preflight(*_args: Any, **_kwargs: Any) -> Any:
        raise process_launcher.LaunchRejected("stop_after_preflight")

    def show_task(task_id: str) -> dict[str, Any]:
        try:
            card = _card(repo, task_id)
        except TypeError:
            return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "_validate_scope", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "_validate_required_outputs_contract", lambda *a, **k: None)
    monkeypatch.setattr(process_launcher, "identical_relaunch_refusal", lambda *a, **k: None)
    monkeypatch.setattr(core, "task_card_path_conflicts", lambda *a, **k: [])
    monkeypatch.setattr(
        process_launcher.repo_policy, "validate_launch", lambda *a, **k: {"ok": True}
    )
    monkeypatch.setattr(
        process_launcher._toolchain_authority,
        "authority_receipt",
        lambda snapshot, card: {"fake_receipt": True},
    )
    monkeypatch.setattr(process_launcher, "validate_workforce_identity", stop_after_preflight)
    monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "proc" / "events.jsonl",
        process_dir=tmp_path / "proc",
        show_task=show_task,
        isolation_enabled=False,
        toolchain_authority=_Toolchain(),  # type: ignore[arg-type]
    )


def _launch(mgr, task_id="candidate", **kwargs) -> dict[str, Any]:
    return mgr.launch(
        task_id=task_id, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER, model="model_x",
        **kwargs,
    )


# -- the verdict -------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "advisory"),
    [
        ("tests/test_x.py", True),
        ("tests", True),
        ("src/pkg/tests/helpers.py", True),
        ("test_root_module.py", True),
        ("src/pkg/conftest.py", True),
        ("docs/guide.md", True),
        ("docs/assets/diagram.svg", True),
        ("README.md", True),
        ("CLAUDE.md", True),
        ("src/aiworkhub/launch_phase_timing.py", False),
        ("src", False),
        ("eval/result.json", False),
        ("", False),
    ],
)
def test_advisory_overlap_path_keeps_only_tests_and_docs_advisory(path, advisory):
    assert launch_phase_timing.advisory_overlap_path(path) is advisory


def test_collision_report_names_source_overlaps_only(repo):
    _launched(repo, "source_owner", ["src/shared.py", "tests/test_shared.py"])
    _launched(repo, "test_owner", ["tests/test_shared.py"], status="review")
    _launched(repo, "doc_owner", ["docs/shared.md"])
    _insert_card(repo, "pending_owner", allowed_writes=["src/shared.py"])
    _insert_card(
        repo, "candidate",
        allowed_writes=["src/shared.py", "tests/test_shared.py", "docs/shared.md"],
    )

    result = core.launch_collision_guard(task_id="candidate", print_json=True)
    payload = json.loads(result["stdout"])

    assert result["ok"] is True
    assert payload["serialize_behind"] == ["source_owner"]
    # Every processing/review overlap is still a merge risk; pending is neither.
    assert [risk["task_id"] for risk in payload["merge_risks"]] == [
        "doc_owner", "source_owner", "test_owner",
    ]


def test_directory_scope_over_a_test_file_is_advisory(repo):
    _launched(repo, "owner", ["tests/test_shared.py"])
    # The non-glob collision overlap reads a directory scope by its trailing
    # slash (core._paths_overlap); a bare "tests" names no directory there.
    _insert_card(repo, "candidate", allowed_writes=["tests/"])

    payload = json.loads(core.launch_collision_guard(task_id="candidate", print_json=True)["stdout"])

    assert payload["serialize_behind"] == []
    assert [risk["task_id"] for risk in payload["merge_risks"]] == ["owner"]


# -- the launch ----------------------------------------------------------------


def test_source_overlap_serializes_adds_depends_on_and_starts_no_worker(repo, manager):
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    result = _launch(manager)

    assert result["ok"] is False
    assert result["blocked_reason"] == "serialized_behind:owner"
    assert result["serialized_behind"] == ["owner"]
    assert result["serialization"]["outcome"] == "serialized_behind"
    assert result["serialization"]["blocking_task_ids"] == ["owner"]
    assert result["serialization"]["worker_started"] is False
    assert "parallel_overlap=true" in result["serialization"]["override"]
    card = _card(repo, "candidate")
    assert card["depends_on"] == ["owner"]
    # Refused before claim: the card stays pending and unclaimed.
    assert (card["status"], card["worker_status"]) == ("pending", "unclaimed")
    assert _events(repo, "candidate", "launch_serialized")[0]["serialized_behind"] == ["owner"]


def test_review_card_also_serializes(repo, manager):
    _launched(repo, "reviewed", ["src/shared.py"], status="review")
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    result = _launch(manager)

    assert result["blocked_reason"] == "serialized_behind:reviewed"
    assert _card(repo, "candidate")["depends_on"] == ["reviewed"]


def test_serialization_keeps_existing_dependencies_in_order(repo):
    _launched(repo, "reviewed", ["src/shared.py"], status="review")
    _insert_card(
        repo, "candidate", allowed_writes=["src/shared.py"], depends_on=["accepted_dep"]
    )

    outcome = dependency_autolaunch.add_launch_serialization(repo, "candidate", ["reviewed"])

    assert outcome["added"] == ["reviewed"]
    assert _card(repo, "candidate")["depends_on"] == ["accepted_dep", "reviewed"]


def test_serialized_card_is_autolaunched_after_the_blocker_is_accepted(repo, manager):
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])
    assert _launch(manager)["blocked_reason"] == "serialized_behind:owner"
    launched: list[str] = []

    def fake_launch(task_id: str, runner: str, topic: str, request_id: str) -> dict[str, Any]:
        launched.append(task_id)
        return {"ok": True, "process_started": True, "request_id": request_id}

    waiting = dependency_autolaunch.reconcile(repo, trigger_task_id="", launch=fake_launch)
    assert launched == []
    assert {"task_id": "candidate", "reason": "waiting_dependencies",
            "dependencies": ["owner"]} in waiting["delayed"]

    _accept(repo, "owner")
    outcome = dependency_autolaunch.reconcile(repo, trigger_task_id="owner", launch=fake_launch)

    assert launched == ["candidate"]
    assert [entry["task_id"] for entry in outcome["launched"]] == ["candidate"]


def test_explicit_parallel_overlap_launches_in_parallel_with_merge_risks(repo, manager):
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    result = _launch(manager, parallel_overlap=True)

    # It went past preflight: the fake stop is the first post-preflight step.
    assert result["blocked_reason"] == "stop_after_preflight"
    assert "serialized_behind" not in result
    assert result["merge_risks"] == [
        {"task_id": "owner", "lifecycle": "processing", "paths": ["src/shared.py"]}
    ]
    assert _card(repo, "candidate")["depends_on"] == []
    assert _events(repo, "candidate", "launch_serialized") == []


def test_the_override_is_scoped_to_the_card_that_asked_for_it(repo, manager):
    # NF-2026-03210: the choice stays with the card that made it, so its own
    # relaunch is not serialized; another card (or one that never asked) is.
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])
    _insert_card(repo, "bystander", allowed_writes=["src/shared.py"])

    assert _launch(manager, parallel_overlap=True)["blocked_reason"] == "stop_after_preflight"
    assert _launch(manager)["blocked_reason"] == "stop_after_preflight"
    assert _launch(manager, "bystander")["blocked_reason"] == "serialized_behind:owner"


def test_test_or_doc_only_overlap_launches_in_parallel(repo, manager):
    _launched(repo, "owner", ["tests/test_shared.py", "docs/shared.md", "src/other.py"])
    _insert_card(repo, "candidate", allowed_writes=["tests/test_shared.py", "docs/shared.md"])

    result = _launch(manager)

    assert result["blocked_reason"] == "stop_after_preflight"
    assert [risk["task_id"] for risk in result["merge_risks"]] == ["owner"]
    assert _card(repo, "candidate")["depends_on"] == []


def test_pending_overlap_never_serializes(repo, manager):
    _insert_card(repo, "other", allowed_writes=["src/shared.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    assert _launch(manager)["blocked_reason"] == "stop_after_preflight"
    assert _card(repo, "candidate")["depends_on"] == []


def test_an_edge_that_would_close_a_cycle_is_never_added(repo, manager):
    _launched(repo, "owner", ["src/shared.py"], depends_on=["candidate"])
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])

    result = _launch(manager)

    assert result["ok"] is False
    assert result["blocked_reason"] == "serialization_cycle:owner"
    assert result["serialization"]["outcome"] == "serialization_cycle"
    assert result["serialization"]["depends_on_added"] == []
    assert _card(repo, "candidate")["depends_on"] == []


def test_a_transitive_cycle_is_detected_and_other_blockers_still_serialize(repo):
    _launched(repo, "cyclic", ["src/a.py"], depends_on=["middle"])
    _insert_card(repo, "middle", depends_on=["candidate"])
    _launched(repo, "plain", ["src/b.py"])
    _insert_card(repo, "candidate", allowed_writes=["src/a.py", "src/b.py"])

    outcome = dependency_autolaunch.add_launch_serialization(repo, "candidate", ["cyclic", "plain"])

    assert outcome["ok"] is True
    assert outcome["added"] == ["plain"]
    assert outcome["cyclic"] == ["cyclic"]
    assert _card(repo, "candidate")["depends_on"] == ["plain"]


# -- the boundaries --------------------------------------------------------------


def _collision(ids):
    return {"returncode": 0, "stdout": json.dumps({"serialize_behind": ids})}


def test_an_attach_to_its_own_claim_or_a_reserved_launch_never_serializes(repo):
    _launched(repo, "owner", ["src/shared.py"])
    _launched(repo, "candidate", ["src/shared.py"])
    claimed = _card(repo, "candidate")

    launch_phase_timing.serialize_behind_overlap(repo, "candidate", claimed, _collision(["owner"]))
    pending = {**claimed, "status": "pending", "worker_status": "unclaimed"}
    launch_phase_timing.serialize_behind_overlap(
        repo, "candidate", pending, _collision(["owner"]), reserved=True
    )

    assert _card(repo, "candidate")["depends_on"] == []


def test_a_validation_only_replay_never_serializes(repo):
    _launched(repo, "owner", ["src/shared.py"])
    _insert_card(
        repo, "candidate", allowed_writes=["src/shared.py"],
        validation_only_replay_authorization={"one_episode_binding": True},
    )

    launch_phase_timing.serialize_behind_overlap(
        repo, "candidate", _card(repo, "candidate"), _collision(["owner"])
    )

    assert _card(repo, "candidate")["depends_on"] == []


def test_an_unreadable_verdict_refuses_instead_of_reading_as_no_overlap(repo):
    _insert_card(repo, "candidate", allowed_writes=["src/shared.py"])
    card = _card(repo, "candidate")

    with pytest.raises(process_launcher.LaunchRejected, match="serialization_verdict_unreadable"):
        launch_phase_timing.serialize_behind_overlap(
            repo, "candidate", card, {"returncode": 0, "stdout": "not json"}
        )
    with pytest.raises(process_launcher.LaunchRejected, match="serialization_verdict_unreadable"):
        launch_phase_timing.serialize_behind_overlap(
            repo, "candidate", card, {"returncode": 0, "stdout": '{"serialize_behind": [7]}'}
        )


def test_serialization_refusals_back_off_as_transient_in_autolaunch():
    for reason in (
        "serialized_behind:owner",
        "serialization_cycle:owner",
        "serialization_unrecorded:card_not_pending",
        "serialization_verdict_unreadable:invalid_json",
    ):
        assert dependency_autolaunch.classify_denial(reason) == "transient", reason


def test_parallel_overlap_is_an_explicit_launch_parameter_defaulting_to_serialize():
    parameter = inspect.signature(process_launcher.ProcessManager.launch).parameters[
        launch_phase_timing.PARALLEL_OVERLAP_PARAMETER
    ]
    assert parameter.default is False


# -- git-ignored build output (NF-2026-03161) ---------------------------------------


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


@pytest.fixture
def git_repo(repo) -> Path:
    """The fixture repository made a real git repository that ignores ``/out/``."""
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("/out/\n", encoding="utf-8")
    return repo


def test_collision_report_names_the_regions_each_blocker_shares(repo):
    _launched(repo, "owner", ["out/**", "src/shared.py", "tests/test_shared.py"])
    _insert_card(
        repo, "candidate",
        allowed_writes=["out/**", "src/shared.py", "tests/test_shared.py"],
    )

    payload = json.loads(core.launch_collision_guard(task_id="candidate", print_json=True)["stdout"])

    assert payload[launch_phase_timing.SERIALIZE_REGIONS_KEY] == {
        "owner": ["out/**", "src/shared.py"]
    }


@pytest.mark.parametrize(
    ("region", "directory"),
    [
        ("out/**", "out"),
        ("out/gnu/*.o", "out/gnu"),
        ("out/foo*", "out"),
        ("out/[ab]/x", "out"),
        ("out", "out"),
        ("out/", "out"),
        ("build/cmake-cache", "build/cmake-cache"),
        ("**/*.py", ""),
        ("*.py", ""),
        ("out*", ""),
        ("", ""),
    ],
)
def test_region_directory_cuts_at_the_first_glob_then_the_last_slash(region, directory):
    assert launch_phase_timing._region_directory(region) == directory


def test_sharing_only_git_ignored_build_output_launches_in_parallel(git_repo, manager):
    _launched(git_repo, "owner", ["out/**"])
    _insert_card(git_repo, "candidate", allowed_writes=["out/**"])

    result = _launch(manager)

    assert result["blocked_reason"] == "stop_after_preflight"
    assert "serialized_behind" not in result
    assert result["merge_risks"] == [
        {"task_id": "owner", "lifecycle": "processing", "paths": ["out/**"]}
    ]
    assert _card(git_repo, "candidate")["depends_on"] == []


def test_an_exact_ignored_directory_without_a_glob_is_build_output(git_repo, manager):
    _launched(git_repo, "owner", ["out"])
    _insert_card(git_repo, "candidate", allowed_writes=["out"])

    assert _launch(manager)["blocked_reason"] == "stop_after_preflight"
    assert _card(git_repo, "candidate")["depends_on"] == []


def test_a_shared_source_file_still_serializes_beside_ignored_output(git_repo, manager):
    _launched(git_repo, "owner", ["out/**", "src/shared.py"])
    _insert_card(git_repo, "candidate", allowed_writes=["out/**", "src/shared.py"])

    result = _launch(manager)

    assert result["blocked_reason"] == "serialized_behind:owner"
    assert _card(git_repo, "candidate")["depends_on"] == ["owner"]


def test_a_leading_glob_stays_source_even_in_an_ignoring_repository(git_repo, manager):
    _launched(git_repo, "owner", ["**/*.py"])
    _insert_card(git_repo, "candidate", allowed_writes=["**/*.py"])

    assert _launch(manager)["blocked_reason"] == "serialized_behind:owner"


def test_ignored_directory_with_a_tracked_file_beneath_it_still_serializes(git_repo, manager):
    (git_repo / "out").mkdir()
    (git_repo / "out" / "keep.txt").write_text("tracked\n", encoding="utf-8")
    _git(git_repo, "add", "-f", "out/keep.txt")
    _launched(git_repo, "owner", ["out/**"])
    _insert_card(git_repo, "candidate", allowed_writes=["out/**"])

    assert _launch(manager)["blocked_reason"] == "serialized_behind:owner"
    assert _card(git_repo, "candidate")["depends_on"] == ["owner"]


def test_outside_a_git_repository_ignored_output_still_serializes(repo, manager):
    _launched(repo, "owner", ["out/**"])
    _insert_card(repo, "candidate", allowed_writes=["out/**"])

    assert _launch(manager)["blocked_reason"] == "serialized_behind:owner"
    assert _card(repo, "candidate")["depends_on"] == ["owner"]


def test_git_that_cannot_answer_keeps_the_blocker(git_repo, monkeypatch):
    from aiworkhub import worker_workspace_appcontainer_cmake as cmake

    monkeypatch.setattr(cmake, "_git", lambda *a, **k: None)
    _insert_card(git_repo, "candidate", allowed_writes=["out/**"])
    collision = {
        "returncode": 0,
        "stdout": json.dumps(
            {"serialize_behind": ["owner"], "serialize_regions": {"owner": ["out/**"]}}
        ),
    }
    _launched(git_repo, "owner", ["out/**"])

    with pytest.raises(process_launcher.LaunchRejected, match="serialized_behind:owner"):
        launch_phase_timing.serialize_behind_overlap(
            git_repo, "candidate", _card(git_repo, "candidate"), collision
        )


@pytest.mark.parametrize(
    "regions",
    [None, [], {}, {"owner": []}, {"owner": [""]}, {"owner": [7]}, {"owner": "out/**"}],
)
def test_missing_or_malformed_regions_keep_the_blocker(git_repo, regions):
    _launched(git_repo, "owner", ["out/**"])
    _insert_card(git_repo, "candidate", allowed_writes=["out/**"])
    report: dict[str, Any] = {"serialize_behind": ["owner"]}
    if regions is not None:
        report["serialize_regions"] = regions

    with pytest.raises(process_launcher.LaunchRejected, match="serialized_behind:owner"):
        launch_phase_timing.serialize_behind_overlap(
            git_repo, "candidate", _card(git_repo, "candidate"),
            {"returncode": 0, "stdout": json.dumps(report)},
        )
