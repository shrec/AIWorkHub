"""NF-2026-02537: batch terminal retry with relaunch, and the bootstrap quota gauge.

Measured 2026-12-05/06 on a hosted project: four cards parked by a weekly quota
limit needed eight calls to requeue (four ``task_retry_terminal`` plus four
``agent_launch_task``), and the manager could not see the quota state at
startup.  These tests pin the one-call batch and the bootstrap summary.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import hub_resource_queue, retry_terminal_batch, server, task_store  # noqa: E402

_JOIN_SECONDS = 30.0
_LOCK_PROBE_SECONDS = 5.0
_GOOD = ("NF02537_A", "NF02537_B", "NF02537_C")
_BAD = "NF02537_BAD"


def _card(task_id: str) -> dict:
    return {
        "task_id": task_id,
        "status": "pending",
        "worker_status": "unclaimed",
        "runner": "claude_opus-5",
        "topic": "aiworkhub",
    }


def _requeued(task_id: str, request_id: str, substatus: str) -> dict:
    return {
        "ok": True,
        "returncode": 0,
        "command": ["retry-terminal", task_id],
        "stdout": json.dumps(_card(task_id)),
        "stderr": "",
        "retried_request_id": request_id,
        "terminal_substatus": substatus,
    }


def _mismatch(request_id: str) -> dict:
    # The exact shape core._lifecycle_error returns for a wrong request id.
    return {
        "ok": False,
        "returncode": 126,
        "command": [],
        "stdout": "",
        "stderr": f"terminal_retry_request_mismatch:expected=req-real:got={request_id}",
    }


class _FakeCore:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def retry_terminal_task(self, **kwargs: object) -> dict:
        self.calls.append(dict(kwargs))
        task_id = str(kwargs["task_id"])
        if task_id == _BAD:
            return _mismatch(str(kwargs["request_id"]))
        return _requeued(task_id, str(kwargs["request_id"]), str(kwargs["terminal_substatus"]))


class _FakeLauncher:
    """Stands in for _launch_task_internal; proves the lifecycle lock is free."""

    def __init__(self, refuse: frozenset[str] = frozenset()) -> None:
        self.calls: list[dict] = []
        self.lifecycle_lock_free: list[bool] = []
        self.refuse = refuse

    def __call__(self, **kwargs: object) -> dict:
        self.calls.append(dict(kwargs))
        self.lifecycle_lock_free.append(_lifecycle_lock_free_elsewhere())
        task_id = str(kwargs["task_id"])
        if task_id in self.refuse:
            return {
                "ok": False,
                "blocked_reason": "dual_gate_closed: require AIWORKHUB_ALLOW_LAUNCH=1 and AIWORKHUB_ALLOW_WRITES=1",
            }
        return {
            "ok": True,
            "request_id": f"req-launch-{task_id}",
            "task_id": task_id,
            "state": "starting",
            "command": ["claude", "--long-argv"],
        }


def _lifecycle_lock_free_elsewhere() -> bool:
    """True when another thread can take the lifecycle lock right now."""

    outcome: list[bool] = []

    def probe() -> None:
        got = server._TASK_LIFECYCLE_WRITE_LOCK.acquire(timeout=_LOCK_PROBE_SECONDS)
        if got:
            server._TASK_LIFECYCLE_WRITE_LOCK.release()
        outcome.append(got)

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(_LOCK_PROBE_SECONDS + 5)
    return outcome == [True]


def _items() -> list[dict]:
    rows = [
        {"task_id": task_id, "request_id": f"req-{task_id}", "terminal_substatus": "launch_failed"}
        for task_id in _GOOD
    ]
    rows.insert(2, {"task_id": _BAD, "request_id": "req-wrong", "terminal_substatus": "launch_failed"})
    return rows


@pytest.fixture()
def fake_core(monkeypatch) -> _FakeCore:
    fake = _FakeCore()
    monkeypatch.setattr(server.core, "retry_terminal_task", fake.retry_terminal_task)
    return fake


def _call_in_thread(**kwargs: object) -> dict:
    """Run the tool off-thread so a self-deadlock fails the test instead of hanging it."""

    box: dict[str, object] = {}

    def run() -> None:
        try:
            box["reply"] = server.aiworkhub_task_retry_terminal(**kwargs)
        except BaseException as exc:  # noqa: BLE001 -- reported below
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_JOIN_SECONDS)
    assert not thread.is_alive(), "batch retry with relaunch hung (lock self-deadlock)"
    assert "error" not in box, box.get("error")
    reply = box["reply"]
    assert isinstance(reply, dict)
    return reply


# --- the acceptance scenario ------------------------------------------------ #


def test_three_terminal_cards_requeue_and_launch_in_one_call_and_one_bad_item_errors(
    monkeypatch, fake_core
) -> None:
    launcher = _FakeLauncher()
    monkeypatch.setattr(server, "_launch_task_internal", launcher)

    reply = _call_in_thread(items=_items(), relaunch=True)

    assert reply["schema_id"] == retry_terminal_batch.SCHEMA_ID
    assert reply["count"] == 4
    assert reply["ok_count"] == 3
    assert reply["launched_count"] == 3
    assert reply["ok"] is False  # not every item requeued
    rows = reply["items"]
    assert [row["task_id"] for row in rows] == [_GOOD[0], _GOOD[1], _BAD, _GOOD[2]]

    for row in (rows[0], rows[1], rows[3]):
        assert row["ok"] is True
        assert row["schema_id"] == "aiworkhub.retry_terminal_receipt.v1"
        assert row["status"] == "pending"
        assert row["launch"] == {
            "ok": True,
            "request_id": f"req-launch-{row['task_id']}",
            "state": "starting",
        }
    bad = rows[2]
    assert bad == {"task_id": _BAD, "ok": False, "error": bad["error"]}
    assert "launch" not in bad

    # Launched exactly the requeued cards, in order, with the derived identity.
    assert [call["task_id"] for call in launcher.calls] == list(_GOOD)
    for call in launcher.calls:
        assert call.get("runner") is None
        assert call.get("adapter_id") is None
        assert call.get("topic") is None
        assert call.get("model") is None
    # Every launch ran with the lifecycle lock released (NF-2026-02573).
    assert launcher.lifecycle_lock_free == [True, True, True]
    # Each item ran through core.retry_terminal_task with its own arguments.
    assert [call["task_id"] for call in fake_core.calls] == [_GOOD[0], _GOOD[1], _BAD, _GOOD[2]]


def test_a_bad_items_error_is_the_exact_single_card_refusal(fake_core) -> None:
    batch = server.aiworkhub_task_retry_terminal(items=_items())
    single = server.aiworkhub_task_retry_terminal(
        task_id=_BAD, request_id="req-wrong", terminal_substatus="launch_failed"
    )

    assert single["ok"] is False
    bad = [row for row in batch["items"] if row["task_id"] == _BAD][0]
    assert bad["error"] == single["stderr"]
    assert batch["relaunch"] is False and "launched_count" not in batch
    assert all("launch" not in row for row in batch["items"])


def test_each_ok_row_is_the_single_card_receipt(fake_core) -> None:
    item = _items()[0]
    batch = server.aiworkhub_task_retry_terminal(items=[item])
    single = server.aiworkhub_task_retry_terminal(**item)

    assert batch["items"] == [single]
    assert batch["ok"] is True and batch["ok_count"] == batch["count"] == 1


def test_a_launch_refusal_never_undoes_the_requeue(monkeypatch, fake_core) -> None:
    launcher = _FakeLauncher(refuse=frozenset({_GOOD[1]}))
    monkeypatch.setattr(server, "_launch_task_internal", launcher)
    items = [item for item in _items() if item["task_id"] != _BAD]

    reply = _call_in_thread(items=items, relaunch=True)

    assert reply["ok"] is True and reply["ok_count"] == 3
    assert reply["launched_count"] == 2
    refused = reply["items"][1]
    assert refused["ok"] is True and refused["status"] == "pending"
    assert refused["launch"]["ok"] is False
    assert refused["launch"]["error"].startswith("dual_gate_closed")
    # The launcher was still asked for the next card.
    assert [call["task_id"] for call in launcher.calls] == list(_GOOD)


def test_a_raising_launcher_and_a_raising_retry_are_rows_not_failures(monkeypatch) -> None:
    def retry(**kwargs: object) -> dict:
        if kwargs["task_id"] == _GOOD[0]:
            raise RuntimeError("boom")
        return _requeued(str(kwargs["task_id"]), "r", "launch_failed")

    def launch(**_kwargs: object) -> dict:
        raise RuntimeError("launch boom")

    monkeypatch.setattr(server.core, "retry_terminal_task", retry)
    monkeypatch.setattr(server, "_launch_task_internal", launch)
    items = [item for item in _items() if item["task_id"] != _BAD]

    reply = _call_in_thread(items=items, relaunch=True)

    assert reply["items"][0] == {
        "task_id": _GOOD[0],
        "ok": False,
        "error": "retry_terminal_raised:RuntimeError",
    }
    for row in reply["items"][1:]:
        assert row["ok"] is True
        assert row["launch"] == {"ok": False, "error": "relaunch_raised:RuntimeError"}


# --- fail closed: shape and target refusals --------------------------------- #


def _item(task_id: str = "T1") -> dict:
    return {"task_id": task_id, "request_id": "req-1", "terminal_substatus": "timed_out"}


@pytest.mark.parametrize(
    ("items", "error"),
    [
        ("not-a-list", retry_terminal_batch.ITEMS_NOT_LIST),
        ({"task_id": "T1"}, retry_terminal_batch.ITEMS_NOT_LIST),
        ([], retry_terminal_batch.ITEMS_EMPTY),
        ([_item(f"T{i}") for i in range(26)], retry_terminal_batch.ITEMS_TOO_MANY),
        ([_item(), "x"], retry_terminal_batch.ITEM_NOT_OBJECT),
        ([{"task_id": "T1", "request_id": "r"}], retry_terminal_batch.ITEM_FIELD_MISSING),
        ([{**_item(), "request_id": "  "}], retry_terminal_batch.ITEM_FIELD_MISSING),
        ([{**_item(), "request_id": 7}], retry_terminal_batch.ITEM_FIELD_MISSING),
        ([{**_item(), "runner": "codex"}], retry_terminal_batch.ITEM_FIELD_UNKNOWN),
        ([_item("T1"), _item("T2"), _item("T1")], retry_terminal_batch.ITEM_DUPLICATE_TASK_ID),
    ],
)
def test_an_invalid_batch_shape_is_refused_before_any_item_runs(
    monkeypatch, fake_core, items, error
) -> None:
    launcher = _FakeLauncher()
    monkeypatch.setattr(server, "_launch_task_internal", launcher)

    reply = server.aiworkhub_task_retry_terminal(items=items, relaunch=True)

    assert reply["ok"] is False
    assert reply["error"] == error
    assert fake_core.calls == []
    assert launcher.calls == []


def test_twenty_five_distinct_items_are_accepted(fake_core) -> None:
    reply = server.aiworkhub_task_retry_terminal(
        items=[_item(f"T{i:02d}") for i in range(retry_terminal_batch.MAX_ITEMS)]
    )
    assert reply["count"] == reply["ok_count"] == retry_terminal_batch.MAX_ITEMS


def test_too_many_names_the_limit(fake_core) -> None:
    reply = server.aiworkhub_task_retry_terminal(items=[_item(f"T{i}") for i in range(26)])
    assert reply["limit"] == 25 and reply["got"] == 26


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"task_id": "T1", "items": [_item()]}, retry_terminal_batch.TARGET_AMBIGUOUS),
        ({"request_id": "r", "items": [_item()]}, retry_terminal_batch.TARGET_AMBIGUOUS),
        ({}, retry_terminal_batch.TARGET_MISSING),
        ({"request_id": "r", "terminal_substatus": "timed_out"}, retry_terminal_batch.TARGET_MISSING),
        (
            {"task_id": "T1", "request_id": "r", "terminal_substatus": "timed_out", "relaunch": True},
            retry_terminal_batch.RELAUNCH_REQUIRES_ITEMS,
        ),
    ],
)
def test_both_or_neither_target_form_is_refused_by_name(fake_core, kwargs, error) -> None:
    reply = server.aiworkhub_task_retry_terminal(**kwargs)
    assert reply["ok"] is False
    assert reply["error"] == error
    assert fake_core.calls == []


def test_the_single_card_call_still_holds_the_lifecycle_lock(monkeypatch) -> None:
    observed: list[bool] = []

    def retry(**kwargs: object) -> dict:
        observed.append(_lifecycle_lock_free_elsewhere())
        return _requeued(str(kwargs["task_id"]), "r", "timed_out")

    monkeypatch.setattr(server.core, "retry_terminal_task", retry)
    server.aiworkhub_task_retry_terminal(
        task_id="T1", request_id="r", terminal_substatus="timed_out"
    )
    server.aiworkhub_task_retry_terminal(items=[_item()])
    assert observed == [False, False]


# --- the bootstrap provider quota summary ----------------------------------- #


def _gauge(*, parked_total: int, providers: list[dict]) -> dict:
    return {
        "schema_id": task_store.PROVIDER_QUOTA_GAUGE_SCHEMA_ID,
        "ok": True,
        "providers": providers,
        "parked_total": parked_total,
        "truncated": False,
    }


def _provider_row(name: str, parked: int, kind: str = "quota_exhausted") -> dict:
    return {
        "provider": name,
        "last_refusal_at": "2026-12-05T00:30:00+00:00" if kind else "",
        "refusal_kind": kind,
        "reset_at": "2026-12-07T16:00:00+00:00",
        "last_event_id": 3,
        "event_parked_total": 4,
        "parked_count": parked,
        "next_resume_at": "2026-12-07T16:00:42+00:00" if parked else "",
    }


def _bootstrap_reply() -> dict:
    return {
        "ok": True,
        "schema_id": "aiworkhub.manager_bootstrap.v2",
        "role": "manager",
        "contract_delivered": False,
        "contract_sha256": "f" * 64,
        "task_health": {"pending": 0},
    }


@pytest.fixture()
def bootstrap(monkeypatch, tmp_path):
    monkeypatch.setattr(
        server.core, "manager_bootstrap", lambda **_kwargs: json.loads(json.dumps(_bootstrap_reply()))
    )
    monkeypatch.setattr(server.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(hub_resource_queue, "default_db_path", lambda _root: tmp_path / "db.sqlite")

    def set_gauge(gauge: object) -> None:
        def fake(_path: object) -> dict:
            if isinstance(gauge, Exception):
                raise gauge
            return gauge  # type: ignore[return-value]

        monkeypatch.setattr(hub_resource_queue.task_store, "provider_quota_gauge", fake)

    return set_gauge


def test_bootstrap_carries_the_compact_quota_summary_when_a_card_is_parked(bootstrap) -> None:
    bootstrap(_gauge(parked_total=4, providers=[_provider_row("claude", 4)]))

    for reply in (
        server.aiworkhub_manager_bootstrap(),
        server.aiworkhub_manager_bootstrap(include_diagnostics=True),
    ):
        summary = reply["provider_quota"]
        assert summary["schema_id"] == hub_resource_queue.BOOTSTRAP_QUOTA_SCHEMA_ID
        assert summary["parked_total"] == 4
        assert summary["providers"] == [
            {
                "provider": "claude",
                "reset_at": "2026-12-07T16:00:00+00:00",
                "parked_count": 4,
                "next_resume_at": "2026-12-07T16:00:42+00:00",
            }
        ]
        assert summary["detail_request"] == {"tool": "aiworkhub_manager_resource_status"}


def test_bootstrap_carries_the_summary_for_a_refusal_with_nothing_parked(bootstrap) -> None:
    bootstrap(_gauge(parked_total=0, providers=[_provider_row("codex", 0, "rate_limited")]))
    summary = server.aiworkhub_manager_bootstrap()["provider_quota"]
    assert summary["parked_total"] == 0
    assert [row["provider"] for row in summary["providers"]] == ["codex"]


def test_bootstrap_without_parked_cards_or_refusals_is_unchanged(bootstrap, monkeypatch) -> None:
    bootstrap(_gauge(parked_total=0, providers=[]))
    with_hook = server.aiworkhub_manager_bootstrap()
    assert "provider_quota" not in with_hook

    monkeypatch.setattr(server, "_with_bootstrap_provider_quota", lambda reply: reply)
    assert server.aiworkhub_manager_bootstrap() == with_hook


@pytest.mark.parametrize(
    "gauge",
    [
        OSError("disk gone"),
        task_store.TaskStoreError("store unreadable"),
        {"schema_id": "x", "ok": False, "error": "OperationalError:locked"},
        "not-a-dict",
    ],
)
def test_a_gauge_failure_attaches_nothing_and_never_fails_bootstrap(bootstrap, gauge) -> None:
    bootstrap(gauge)
    reply = server.aiworkhub_manager_bootstrap()
    assert reply["ok"] is True
    assert "provider_quota" not in reply


def test_a_repo_root_failure_attaches_nothing(bootstrap, monkeypatch) -> None:
    bootstrap(_gauge(parked_total=1, providers=[_provider_row("claude", 1)]))

    def boom() -> Path:
        raise RuntimeError("no repo")

    monkeypatch.setattr(server.core, "repo_root", boom)
    assert "provider_quota" not in server.aiworkhub_manager_bootstrap()


def test_the_summary_on_a_real_empty_store_is_absent(tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    assert hub_resource_queue.bootstrap_quota_summary(repo) is None
