"""A red post-land suite run wakes the manager with the failing tests (NF-2026-03381)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import callback_store, needfix_store, post_land_bisect  # noqa: E402
from aiworkhub import post_land_suite as pls  # noqa: E402
from aiworkhub import recent_accept_clobber, task_store  # noqa: E402

THREAD = "thread-1"


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _commit(repo: Path, name: str, task: str | None = None) -> str:
    (repo / name).write_text(name + "\n", encoding="utf-8")
    _git(repo, "add", name)
    message = ["-m", f"add {name}"]
    if task:
        message += ["-m", f"{recent_accept_clobber.TASK_TRAILER}: {task}\n"
                          f"{recent_accept_clobber.REQUEST_TRAILER}: req-{task}"]
    _git(repo, "commit", "-q", *message)
    return _git(repo, "rev-parse", "HEAD")


def _insert_task(conn, task_id: str) -> None:
    now = callback_store.utc_now()
    card = {
        "schema_id": "aiworkhub.machine_task_card.v1", "task_id": task_id, "status": "review",
        "worker_status": "review", "runner": "r", "topic": "t", "origin_thread_id": THREAD,
        "coordinator_provider": "codex", "terminal_substatus": "review_ready", "claim_epoch": 0,
    }
    conn.execute(
        "INSERT INTO tasks(task_id, runner, topic, status, worker_status, priority, "
        "objective, card_json, created_at, updated_at, origin_thread_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (task_id, "r", "t", "review", "review", "high", "", json.dumps(card, sort_keys=True), now, now, THREAD),
    )
    conn.commit()


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    # The job step runs without the server's environment; nothing here may need it.
    for name in [n for n in os.environ if n.upper().startswith("AIWORKHUB_")]:
        monkeypatch.delenv(name)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    db_path = tmp_path / "task_queue.sqlite"
    conn = callback_store.open_db(db_path)
    callback_store.init_db(conn)
    cards: dict[str, dict] = {}
    roots: list[object] = []
    needfixes: list[dict] = []
    original_connection = pls._wake_connection

    monkeypatch.setattr(pls, "_wake_connection", lambda root: roots.append(root) or callback_store.open_db(db_path))
    monkeypatch.setattr(task_store, "get_task", lambda root, task_id, **_kw: cards.get(task_id))
    monkeypatch.setattr(task_store, "storage_readiness", lambda _root: SimpleNamespace(ready=False, repo_id=""))
    monkeypatch.setattr(
        needfix_store, "add_needfix",
        lambda _root, **kwargs: needfixes.append(kwargs) or {"id": f"NF-T-{len(needfixes)}"},
    )

    def add_card(task_id: str) -> None:
        _insert_task(conn, task_id)
        cards[task_id] = {"task_id": task_id, "origin_thread_id": THREAD, "coordinator_provider": "codex"}

    def rows(task_id: str):
        return conn.execute(
            "SELECT transition, episode_id, event_id, request_id, state FROM callback_outbox "
            "WHERE task_id=? ORDER BY outbox_id", (task_id,),
        ).fetchall()

    yield SimpleNamespace(repo=repo, conn=conn, add_card=add_card, rows=rows, roots=roots,
                          needfixes=needfixes, original_connection=original_connection)
    conn.close()


def _finalize(env, commit: str, previous_commit: str | None, failed: list[str], *, state: str = "failed",
              commands=None) -> dict:
    """What the job's last step does: finalize the run with the real seam."""
    run_rec = {
        "commit": commit, "tree_id": _git(env.repo, "rev-parse", f"{commit}^{{tree}}"),
        "previous_commit": previous_commit, "started_at": "t",
        "commands": commands or [{"name": "suite", "argv": ["x"]}],
    }
    pls._write_json(pls.run_dir(env.repo) / pls.RUN_FILE, run_rec)
    cstate = pls._new_command_state()
    cstate.update(state=state, failed_ids=list(failed), failed_chunks=1 if failed else 0, chunks=[[]], done=1)
    progress = {"commands": {"suite": cstate}}
    return pls._finalize(env.repo, run_rec, progress, pls._name_guilty)


def _last(env) -> dict:
    return json.loads((pls.run_dir(env.repo) / pls.LAST_FILE).read_text(encoding="utf-8"))


def test_a_red_run_with_a_new_failure_enqueues_one_callback_and_finalizing_again_none(env):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-2")
    env.add_card("T-1")
    env.add_card("T-2")
    _finalize(env, first, None, ["tests/test_a.py::test_x"])
    env.needfixes.clear()
    _finalize(env, second, first, ["tests/test_a.py::test_x", "tests/test_b.py::test_y"])
    (member,) = env.rows("T-2")
    assert member["transition"] == "blocked" and member["state"] == "pending"
    assert member["episode_id"].startswith(callback_store.DECISION_OUTCOME_EPISODE_PREFIX)
    assert member["request_id"] == f"{second}:{_git(env.repo, 'rev-parse', f'{second}^{{tree}}')}"
    facts = member["event_id"]
    assert "tests/test_b.py::test_y" in facts and f"{first[:12]}..{second[:12]}" in facts
    assert "tests/test_a.py::test_x" not in facts, "an old failure is not news"
    assert _last(env)["wake"] == {"sent": True, "task_id": "T-2", "reason": "enqueued"}
    _finalize(env, second, first, ["tests/test_a.py::test_x", "tests/test_b.py::test_y"])
    assert len(env.rows("T-2")) == 1, "finalizing the same run again never wakes twice"
    assert env.needfixes == []


def test_the_first_run_files_one_needfix_and_wakes_the_manager(env):
    only = _commit(env.repo, "a.py", "T-1")
    env.add_card("T-1")
    _finalize(env, only, None, ["tests/test_b.py::test_y", "tests/test_a.py::test_x"])
    (needfix,) = env.needfixes
    assert needfix["title"] == "post-land suite: first run is red, 2 test(s)"
    assert only[:12] not in needfix["title"], "the title blames no commit"
    assert "- tests/test_a.py::test_x" in needfix["description"]
    (member,) = env.rows("T-1")
    assert "first-run" in member["event_id"] and "needfix: NF-T-1" in member["event_id"]
    assert "tests/test_a.py::test_x; tests/test_b.py::test_y" in member["event_id"]
    wake = _last(env)["wake"]
    assert wake["sent"] is True and wake["task_id"] == "T-1" and wake["needfix_id"] == "NF-T-1"


def test_only_the_previous_runs_failures_or_a_green_run_send_nothing(env):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-2")
    third = _commit(env.repo, "c.py", "T-3")
    for task in ("T-1", "T-2", "T-3"):
        env.add_card(task)
    _finalize(env, first, None, ["tests/test_a.py::test_x"])
    _finalize(env, second, first, ["tests/test_a.py::test_x"])
    assert env.rows("T-2") == []
    assert _last(env)["wake"] == {"sent": False, "task_id": None, "reason": "no_new_failures"}
    _finalize(env, third, second, [], state="passed")
    assert env.rows("T-3") == []


def test_a_pending_review_callback_of_the_same_card_is_delivered_beside_the_wake(env):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-2")
    env.add_card("T-2")
    assert callback_store.enqueue_callback(env.conn, "T-2", THREAD, "review_ready", provider="codex")
    _finalize(env, second, first, ["tests/test_b.py::test_y"])
    assert [r["transition"] for r in env.rows("T-2")] == ["review_ready", "blocked"]
    batch = callback_store.claim_pending_callback_batch(
        env.conn, lease_seconds=60, provider="codex", origin_thread_id=THREAD
    )
    members = {m["transition"]: m for m in batch["members"]}
    assert set(members) == {"review_ready", "blocked"}
    assert "tests/test_b.py::test_y" in members["blocked"]["event_id"]


def test_the_wake_names_the_range_the_ids_and_the_place_with_all_of_them(env):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-1")
    env.add_card("T-1")
    ids = [f"tests/test_n.py::test_{n:02d}" for n in range(25)]
    _finalize(env, second, first, ids)
    (member,) = env.rows("T-1")
    facts = member["event_id"]
    assert f"{first[:12]}..{second[:12]}" in facts
    assert all(node in facts for node in ids[:20]) and ids[20] not in facts
    assert "+5 not shown" in facts and "(25)" in facts
    assert "/".join((*pls.RUNTIME_PARTS, pls.LAST_FILE)) in facts


def test_the_subject_card_is_the_guilty_commits_then_the_tested_then_the_newest_in_range(env, monkeypatch):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-2")
    third = _commit(env.repo, "c.py")  # no trailer: the newest commit with a card is the second
    fourth = _commit(env.repo, "d.py", "T-GONE")  # a trailer whose card does not exist
    env.add_card("T-1")
    env.add_card("T-2")
    _finalize(env, fourth, first, ["tests/test_x.py::test_x"])
    assert [r["transition"] for r in env.rows("T-2")] == ["blocked"], (third, "newest card in the range")

    cmds = [{"name": "suite", "argv": ["x"], "files": ["tests/*.py"]}]
    guilty = {"guilty": ["x", {"sha": first, "task_id": "T-1", "needfix_id": "NF-9", "failing_ids": ["n"]}]}
    monkeypatch.setattr(post_land_bisect, "attribute", lambda *_a, **_kw: guilty)
    fifth = _commit(env.repo, "e.py", "T-2")
    _finalize(env, fifth, fourth, ["tests/test_y.py::test_y"], commands=cmds)
    (member,) = env.rows("T-1")
    assert f"guilty: {first[:12]} NF-9" in member["event_id"]
    assert _last(env)["wake"]["task_id"] == "T-1"
    assert _last(env)["bisect"]["suite"] == guilty


def test_no_card_means_no_wake_and_the_first_runs_needfix_stays(env):
    only = _commit(env.repo, "a.py")
    _finalize(env, only, None, ["tests/test_a.py::test_x"])
    assert _last(env)["wake"] == {"sent": False, "task_id": None, "reason": "no_subject_card",
                                  "needfix_id": "NF-T-1"}
    assert len(env.needfixes) == 1


def test_an_error_while_waking_leaves_the_run_finished_and_is_recorded(env, monkeypatch):
    only = _commit(env.repo, "a.py", "T-1")
    env.add_card("T-1")

    def boom(*_args, **_kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(callback_store, "enqueue_callback", boom)
    record = _finalize(env, only, None, ["tests/test_a.py::test_x"])
    assert record["state"] == "failed"
    last = _last(env)
    assert last["state"] == "failed" and last["commit"] == only
    assert last["wake"]["sent"] is False and last["wake"]["task_id"] == "T-1"
    assert last["wake"]["reason"] == "wake_failed" and last["wake"]["error"] == "RuntimeError"


def test_a_failing_bisect_does_not_stop_the_wake(env, monkeypatch):
    first = _commit(env.repo, "a.py", "T-1")
    second = _commit(env.repo, "b.py", "T-1")
    env.add_card("T-1")

    def broken(*_args, **_kwargs):
        raise ValueError("no")

    monkeypatch.setattr(post_land_bisect, "attribute", broken)
    cmds = [{"name": "suite", "argv": ["x"], "files": ["tests/*.py"]}]
    _finalize(env, second, first, ["tests/test_a.py::test_x"], commands=cmds)
    assert len(env.rows("T-1")) == 1
    assert _last(env)["wake"]["sent"] is True and _last(env)["wake"]["bisect_error"] == "ValueError"


def test_the_wake_needs_no_server_environment_only_the_explicit_root(env, monkeypatch):
    monkeypatch.setattr(os, "environ", dict(os.environ))
    os.environ["AIWORKHUB_REPO_ROOT"] = "elsewhere"
    pls._leave_server_environment()
    assert not [n for n in os.environ if n.upper().startswith("AIWORKHUB_")]
    only = _commit(env.repo, "a.py", "T-1")
    env.add_card("T-1")
    _finalize(env, only, None, ["tests/test_a.py::test_x"])
    assert env.roots == [env.repo] and len(env.rows("T-1")) == 1

    seen: list[object] = []
    monkeypatch.setattr(task_store, "canonical_db_path", lambda root: seen.append(root) or "db-path")
    monkeypatch.setattr(task_store, "_connect", lambda path: ("connection", path))
    assert env.original_connection(env.repo) == ("connection", "db-path") and seen == [env.repo]
