"""NF-2026-02893: a compacted Claude CLI session is handed its own mechanical ledger.

Such a session never records a manager-loop handoff, so its brief used to say
"(none: ...)". The ledger is built from the canonical stores, for that session
only; every list is bounded, and a store or a write that fails is named.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    accept_commit,
    accept_job,
    callback_store,
    compact_rehydrate,
    context_writes,
    learning_commit_store,
    manager_loop,
    repository_state,
    storage_registry,
    task_store,
    tool_guard_hook,
)
from aiworkhub.sdlc_deploy_proof import scrubbed_git_env  # noqa: E402

SESSION_A = "019f5097-6dbe-7172-870a-945afc5f3bfa"
SESSION_B = "6aae1ea7-5226-400c-b398-aa1e4ea491ed"
NOW = "2026-12-12T00:00:00+00:00"
GIT_LOG_FILE = "seeded-git-log.txt"
_REAL_GIT = accept_commit._git


@pytest.fixture(autouse=True)
def _no_host_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    # The content contract, not the speed of a loaded test host.
    monkeypatch.setattr(compact_rehydrate, "LEDGER_BUDGET_SECONDS", 120.0, raising=False)


@pytest.fixture(autouse=True)
def _fenced_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No git here, the hook's child included, ever discovers the real repository or its config."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))


@pytest.fixture(autouse=True)
def _seeded_git_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """``git log`` answers with the seeded commits; one test below runs the real git."""

    def log(
        root: Path, *args: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "log" and timeout is not None and timeout > 0
        seeded = root / GIT_LOG_FILE
        return subprocess.CompletedProcess(
            args, 0, seeded.read_bytes() if seeded.is_file() else b"", b""
        )

    monkeypatch.setattr(accept_commit, "_git", log)


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        cwd=str(repo),
        env=scrubbed_git_env(),
        check=False,
    )
    assert done.returncode == 0, (args, done.stderr)
    return done.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"] is True
    return repo


def test_accept_commits_are_found_by_their_request_trailer_in_a_real_git_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(accept_commit, "_git", _REAL_GIT)
    _git(tmp_path, "init", "-q")
    for key, value in (
        ("user.name", "AIWorkHub Test"),
        ("user.email", "test@aiworkhub.invalid"),
        ("commit.gpgsign", "false"),
    ):
        _git(tmp_path, "config", key, value)
    for task_id in ("mine", "foreign"):
        message = f"Land it\n\nAIWorkHub-Task: {task_id}\nAIWorkHub-Request: req-{task_id}\n"
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", message)
    decisions = [
        {"decision": decision, "task_id": task_id, "request_id": f"req-{task_id}"}
        for decision, task_id in (
            ("accepted", "mine"), ("rejected", "foreign"), ("accepted", "uncommitted"),
        )
    ]

    lines, note = compact_rehydrate._accept_commits(tmp_path, decisions, time.monotonic() + 120)

    assert len(lines) == 1
    assert lines[0].startswith(f"- {_git(tmp_path, 'rev-parse', 'HEAD~1')[:12]} 2")
    assert lines[0].endswith("Z mine")
    assert note.startswith("1 accepted without one ")


def _card(repo: Path, task_id: str, origin: str, status: str = "processing") -> None:
    _readiness, db_path = task_store._require_ready(repo)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, objective, "
            "card_json, created_at, updated_at, claimed_by, claimed_at, started_at, origin_thread_id) "
            "VALUES (?, 'codex_worker_b891', 'task_mcp', ?, 'unclaimed', '', '', ?, ?, ?, '', '', '', ?)",
            (task_id, status, json.dumps({"task_id": task_id}), NOW, NOW, origin),
        )
        conn.commit()


def _decide(repo: Path, session: str, task_id: str, decision: str = "accepted") -> None:
    """The session document ``record_decision_event`` writes, through the same write path."""

    content = {
        "schema_id": learning_commit_store.DECISION_EVENT_SCHEMA_ID,
        "decision": decision,
        "task_id": task_id,
        "request_id": f"req-{task_id}",
        "changed_path_count": 3,
        "failure_category": "",
        "recorded_at": NOW,
    }
    context_writes.session_write(
        repo,
        actor={
            "role": "manager",
            "actor_id": session,
            "task_id": task_id,
            "provider": "claude",
            "session_id": session,
        },
        action="event",
        topic=learning_commit_store.DECISION_EVENT_TOPIC,
        content=json.dumps(content),
        idempotency_key=f"nf02893-{task_id}",
        provenance=learning_commit_store.DECISION_EVENT_PROVENANCE[decision],
    )


def _lease(
    repo: Path,
    session: str,
    batch_id: str,
    task_id: str,
    expires_at: str = "2099-01-01T00:00:00+00:00",
) -> None:
    _readiness, db_path = task_store._require_ready(repo)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        callback_store._ensure_callback_outbox_table(conn)
        callback_store._ensure_callback_batches_table(conn)
        conn.execute(
            "INSERT INTO callback_batches(batch_id, provider, origin_thread_id, state, created_at, "
            "updated_at, lease_id, lease_expires_at) "
            "VALUES (?, 'claude', ?, 'inflight', ?, ?, 'lease', ?)",
            (batch_id, session, NOW, NOW, expires_at),
        )
        conn.execute(
            "INSERT INTO callback_outbox(task_id, provider, origin_thread_id, transition, state, "
            "batch_id, created_at, updated_at) "
            "VALUES (?, 'claude', ?, 'review_ready', 'inflight', ?, ?, ?)",
            (task_id, session, batch_id, NOW, NOW),
        )
        conn.commit()


def _job_result(repo: Path, task_id: str, outcome: dict[str, object]) -> None:
    directory = accept_job.job_dir(repo, f"req-{task_id}", task_id)
    directory.mkdir(parents=True)
    (directory / accept_job.hvs.RESULT_FILE).write_text(
        json.dumps(
            {
                "schema_id": accept_job.RESULT_SCHEMA_ID,
                "task_id": task_id,
                "finished_at": NOW,
                "outcome": outcome,
            }
        ),
        encoding="utf-8",
    )


def _accept_commit(repo: Path, task_id: str) -> str:
    """One accept commit in the seeded ``git log`` output that ``_seeded_git_log`` answers with."""

    sha = hashlib.sha256(task_id.encode()).hexdigest()[:40]
    with (repo / GIT_LOG_FILE).open("a", encoding="utf-8") as handle:
        handle.write(f"{sha}\x1f{NOW}\x1freq-{task_id}\n")
    return sha[:12]


def _seed(repo: Path, session: str, tag: str) -> str:
    """One row of every ledger source for ``session``; returns its commit."""

    _card(repo, f"card-{tag}", session)
    _decide(repo, session, f"accepted-{tag}")
    _decide(repo, session, f"rejected-{tag}", "rejected")
    _lease(repo, session, f"batch-{tag}", f"card-{tag}")
    _job_result(repo, f"accepted-{tag}", {"ok": True, "commit": {"state": "committed"}})
    return _accept_commit(repo, f"accepted-{tag}")


def _brief(repo: Path, session: str) -> str:
    return compact_rehydrate.build_brief(repo, max_bytes=8192, origin_session=session)


def _section(brief: str, title: str) -> str:
    return ("\n" + brief).split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def _ledgers(repo: Path) -> Path:
    runtime = repository_state.inspect_repository(repo).runtime_path
    return runtime / compact_rehydrate.LEDGER_DIRNAME


def test_a_session_without_a_handoff_gets_its_own_ledger_and_no_other_sessions_rows(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    commit_a = _seed(repo, SESSION_A, "aaa")
    commit_b = _seed(repo, SESSION_B, "foreign")

    brief = _brief(repo, SESSION_A)

    handoff = _section(brief, "handoff")
    assert "(none:" not in handoff
    assert "accept/reject decisions: 2 (2 shown, 0 left out)" in handoff
    assert "- accepted accepted-aaa 2026-12-12T00:00:00Z" in handoff
    assert "- rejected rejected-aaa 2026-12-12T00:00:00Z" in handoff
    assert "- [processing] card-aaa" in handoff
    assert "- batch-aaa leased until 2099-01-01T00:00:00Z cards=1: card-aaa" in handoff
    assert "- accepted-aaa 2026-12-12T00:00:00Z landed commit=committed" in handoff
    assert f"- {commit_a} " in handoff
    context = _section(brief, "context")
    assert manager_loop.COMPACTION_CONTEXT_NOTE in context
    assert "- accepted accepted-aaa request=req-accepted-aaa paths=3" in context
    for text in (handoff, context):
        assert "foreign" not in text
        assert commit_b not in text
    assert "unavailable" not in handoff


def test_each_list_is_bounded_and_says_how_many_rows_were_left_out(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    count = compact_rehydrate.MAX_LEDGER_ITEMS + 2
    for index in range(count):
        _seed(repo, SESSION_A, f"n{index}-{'x' * 150}")

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    shown = compact_rehydrate.MAX_LEDGER_ITEMS
    for label, total in (
        ("accept/reject decisions", 2 * count),
        ("cards launched", count),
        ("callback leases in flight", count),
        ("accept-job results since the session start", count),
        ("commits through accept", count),
    ):
        assert f"{label}: {total} ({shown} shown, {total - shown} left out)" in handoff
    assert all(
        len(line) <= compact_rehydrate.MAX_LEDGER_LINE_CHARS for line in handoff.splitlines()
    )


def test_an_unreadable_store_is_named_and_the_other_lists_still_render(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, SESSION_A, "aaa")
    registry = storage_registry.load_storage_registry(repo)
    path = storage_registry.resolve_database_path(registry, "transcript")
    path.write_bytes(b"not a database" * 400)

    brief = _brief(repo, SESSION_A)

    handoff = _section(brief, "handoff")
    assert "accept/reject decisions: unavailable: DatabaseError" in handoff
    assert "commits through accept: 0; incomplete: decisions unavailable" in handoff
    assert "- [processing] card-aaa" in handoff
    assert "## rules" in brief


def test_a_spent_time_budget_is_named_and_the_brief_still_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _seed(repo, SESSION_A, "aaa")
    monkeypatch.setattr(compact_rehydrate, "LEDGER_BUDGET_SECONDS", -1.0)

    brief = _brief(repo, SESSION_A)

    assert "cards launched: unavailable: TimeoutError: ledger_time_budget_spent" in brief
    assert "## rules" in brief


def test_a_failed_ledger_write_is_named_and_the_rows_still_render(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, SESSION_A, "aaa")
    _ledgers(repo).parent.mkdir(parents=True, exist_ok=True)
    _ledgers(repo).write_text("a file where the directory belongs", encoding="utf-8")

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    assert "ledger write unavailable: " in handoff
    assert "- accepted accepted-aaa" in handoff


def test_a_fresh_manager_loop_handoff_wins_and_writes_no_ledger(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _seed(repo, SESSION_A, "aaa")
    store = manager_loop.SessionStore.for_repository(repository_state.inspect_repository(repo))
    store.save_handoff(SESSION_A, "open: recorded handoff")

    brief = _brief(repo, SESSION_A)

    assert _section(brief, "handoff") == "open: recorded handoff"
    assert _section(brief, "context").strip() == manager_loop.COMPACTION_CONTEXT_NOTE
    assert not _ledgers(repo).exists()


def test_accept_results_are_listed_since_the_sessions_own_last_compaction(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for task_id in ("card-old", "card-new"):
        _card(repo, task_id, SESSION_A)
    _job_result(repo, "card-old", {"ok": True})
    assert "- card-old 2026-12-12T00:00:00Z landed" in _section(_brief(repo, SESSION_A), "handoff")
    _brief(repo, SESSION_B)  # another session's compaction moves nothing for this one
    _job_result(repo, "card-new", {"ok": False, "error": "validation_failed"})

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    assert "- card-new 2026-12-12T00:00:00Z refused: validation_failed" in handoff
    assert "- card-old 2026-12-12T00:00:00Z landed" not in handoff
    assert "accept-job results since the session start" not in handoff


def test_ledger_files_are_per_session_and_their_number_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    monkeypatch.setattr(compact_rehydrate, "MAX_LEDGER_FILES", 2)
    for index in range(4):
        _brief(repo, f"session-{index:08d}")

    _brief(repo, SESSION_A)

    names = {path.name for path in _ledgers(repo).iterdir()}
    assert len(names) == 2
    assert f"{SESSION_A}.json" in names
    record = json.loads((_ledgers(repo) / f"{SESSION_A}.json").read_text(encoding="utf-8"))
    assert record["session_id"] == SESSION_A


@pytest.mark.parametrize("source", ["_accept_results", "_launched_cards"])
def test_a_result_the_last_ledger_could_not_read_is_listed_by_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    repo = _repo(tmp_path)
    _card(repo, "card-old", SESSION_A)
    _job_result(repo, "card-old", {"ok": True})
    state = repository_state.inspect_repository(repo)
    original = getattr(compact_rehydrate, source)
    calls: list[str] = []

    def fails_once(*args: object) -> object:
        calls.append(source)
        if len(calls) == 1:
            raise TimeoutError("ledger_time_budget_spent")
        return original(*args)

    monkeypatch.setattr(compact_rehydrate, source, fails_once)
    landed = "- card-old 2026-12-12T00:00:00Z landed"

    first, _ = compact_rehydrate.session_ledger(state, SESSION_A)
    second, _ = compact_rehydrate.session_ledger(state, SESSION_A)
    third, _ = compact_rehydrate.session_ledger(state, SESSION_A)

    assert "unavailable: TimeoutError" in first
    assert landed not in first
    assert landed in second
    assert landed not in third  # read completely, so the cutoff moved


def test_a_failed_read_carries_an_earlier_cutoff_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    state = repository_state.inspect_repository(repo)
    path = _ledgers(repo) / f"{SESSION_A}.json"
    compact_rehydrate.session_ledger(state, SESSION_A)
    before = json.loads(path.read_text(encoding="utf-8"))
    assert before["results_read_to"] == before["written_at"]
    cutoff = "2026-01-01T00:00:00+00:00"  # apart from any clock reading of this test
    path.write_text(json.dumps({**before, "results_read_to": cutoff}), encoding="utf-8")

    def fails(*_args: object) -> object:
        raise TimeoutError("ledger_time_budget_spent")

    monkeypatch.setattr(compact_rehydrate, "_accept_results", fails)
    compact_rehydrate.session_ledger(state, SESSION_A)
    after = json.loads(path.read_text(encoding="utf-8"))

    assert after["results_read_to"] == cutoff
    assert after["written_at"] != cutoff


def test_an_unreadable_result_without_a_card_is_counted(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _card(repo, "card-aaa", SESSION_A)
    _job_result(repo, "card-foreign", {"ok": True})  # readable, another card: stays silent
    directory = accept_job.job_dir(repo, "req-garbage", "garbage")
    directory.mkdir(parents=True)
    for name in (accept_job.hvs.RESULT_FILE, accept_job.JOB_FILE):
        (directory / name).write_text("{garbage", encoding="utf-8")

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    assert (
        "accept-job results since the session start: 0; "
        "1 unreadable results not attributed to a card"
    ) in handoff
    assert "card-foreign" not in handoff


def test_a_failed_pruning_is_not_reported_as_a_failed_ledger_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    _card(repo, "card-aaa", SESSION_A)
    _brief(repo, SESSION_B)
    monkeypatch.setattr(compact_rehydrate, "MAX_LEDGER_FILES", 1)
    stale = _ledgers(repo) / f"{SESSION_B}.json"
    unlink = Path.unlink

    def denied(self: Path, missing_ok: bool = False) -> None:
        if self.name == stale.name:
            raise PermissionError("in use")
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", denied)

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    assert "ledger write" not in handoff
    assert "old ledgers not pruned, unavailable: PermissionError: in use" in handoff
    assert (_ledgers(repo) / f"{SESSION_A}.json").is_file()
    assert stale.is_file()


def test_a_lease_is_live_only_when_its_expiry_says_so(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for batch_id, expires_at in (
        ("batch-invalid", "not a time"),
        ("batch-past", "2020-01-01T00:00:00+00:00"),
    ):
        _lease(repo, SESSION_A, batch_id, f"card-{batch_id}", expires_at)

    handoff = _section(_brief(repo, SESSION_A), "handoff")

    assert "- batch-invalid lease expiry unknown cards=1: card-batch-invalid" in handoff
    assert "- batch-past expired 2020-01-01T00:00:00Z cards=1: card-batch-past" in handoff
    assert "leased until" not in handoff


def test_the_compact_hook_carries_the_ledger_within_its_output_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    _seed(repo, SESSION_A, "aaa")
    payload = json.dumps({"session_id": SESSION_A}).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(repo))
    monkeypatch.setattr(tool_guard_hook, "REHYDRATE_TIMEOUT_SECONDS", 120.0)

    assert tool_guard_hook.main(["--reminder"]) == 0

    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "## handoff\n" + compact_rehydrate.LEDGER_HEADING in context
    assert len(context.encode("utf-8")) <= tool_guard_hook.REHYDRATE_MAX_BYTES
    assert (_ledgers(repo) / f"{SESSION_A}.json").is_file()


def test_the_decision_schema_id_is_its_owners() -> None:
    assert (
        compact_rehydrate.DECISION_EVENT_SCHEMA_ID == learning_commit_store.DECISION_EVENT_SCHEMA_ID
    )
