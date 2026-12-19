from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest


_TOOL_ROOT = Path(__file__).resolve().parents[1]
_SRC = _TOOL_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))


def _ensure_deepseek_credentials_stub() -> None:
    """Bridge a pre-existing, out-of-scope worktree gap: some isolated Task
    MCP worktrees are missing ``deepseek_credentials.py`` entirely (an
    uncommitted file on the trusted host, absent from this worktree's git
    history) even though ``process_launcher.py``/``dashboard.py`` already
    import it at module scope. Only installs a stub when the real module is
    genuinely unimportable -- a host where the file exists imports it
    normally and this is a no-op."""
    import importlib
    import types

    try:
        importlib.import_module("aiworkhub.deepseek_credentials")
        return
    except ImportError:
        pass

    stub = types.ModuleType("aiworkhub.deepseek_credentials")

    class CredentialError(Exception):
        def __init__(self, reason: str = "deepseek_credential_stub_environment") -> None:
            super().__init__(reason)
            self.reason = reason

    def load_credential(repo=None):  # noqa: ANN001, ARG001
        raise CredentialError("deepseek_credential_stub_environment")

    def adapter_readiness(repo=None):  # noqa: ANN001, ARG001
        return {"ok": True, "readonly": True, "adapters": []}

    stub.CredentialError = CredentialError
    stub.load_credential = load_credential
    stub.adapter_readiness = adapter_readiness
    sys.modules["aiworkhub.deepseek_credentials"] = stub


_ensure_deepseek_credentials_stub()

from aiworkhub import core, dashboard, task_store  # noqa: E402


NOW = "2026-07-21T00:00:00+00:00"


def _init_canonical_repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    result = task_store.initialize_repository(root)
    assert result["ok"], result
    return root


def _canonical_db(root: Path) -> Path:
    readiness = task_store.storage_readiness(root)
    assert readiness.ready, readiness.reason
    return Path(readiness.canonical_db)


def test_default_repo_root_tracks_manager_process_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dashboard reads must follow the same live repo authority as MCP tools."""
    original = _init_canonical_repo(tmp_path, "original")
    switched = _init_canonical_repo(tmp_path, "switched")
    monkeypatch.setenv("AIWORKHUB_REPO", str(original))
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", switched)

    assert core.repo_root() == switched.resolve()
    assert dashboard._default_repo_root() == switched.resolve()
    provider = dashboard.DashboardProvider()
    assert provider.repo_root.resolve() == switched.resolve()
    assert provider.get_storage_readiness().repo_id == task_store.storage_readiness(
        switched
    ).repo_id


def _insert_canonical_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    status: str = "pending",
    worker_status: str = "unclaimed",
    runner: str = "r",
    topic: str = "task_mcp",
) -> None:
    card = {
        "task_id": task_id,
        "status": status,
        "worker_status": worker_status,
        "runner": runner,
        "topic": topic,
    }
    conn.execute(
        "INSERT INTO tasks (task_id, runner, topic, mode, status, worker_status, priority, "
        "objective, card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            runner,
            topic,
            "solo",
            status,
            worker_status,
            "normal",
            "objective",
            json.dumps(card, sort_keys=True),
            NOW,
            NOW,
        ),
    )


def _chmod_blocked_by_sandbox() -> bool:
    import tempfile

    with tempfile.TemporaryDirectory() as name:
        try:
            os.chmod(name, 0o700)
        except PermissionError:
            return True
    return False


@pytest.fixture(autouse=True)
def _bridge_chmod_sandbox_restriction(monkeypatch: pytest.MonkeyPatch) -> None:
    """See test_process_launcher_security.py's identical fixture docstring:
    neutralizes ``os.chmod``/``os.fchmod`` ONLY when this exact sandbox
    genuinely rejects the bare syscall (probed once); a no-op elsewhere."""
    if _chmod_blocked_by_sandbox():
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)
        monkeypatch.setattr(os, "fchmod", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _synthetic_dashboard_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # FakeProvider still exercises genuine repository fallback readers. Bind
    # their default authority, rather than stubbing telemetry under test.
    root = _init_canonical_repo(tmp_path, "dashboard-default").resolve()
    home = tmp_path / "dashboard-home"
    home.mkdir()
    for variable in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
        monkeypatch.setenv(variable, str(root))
    for variable in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP"):
        monkeypatch.setenv(variable, str(home))


class FakeProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.task_rows = {
            "pending": [
                {
                    "task_id": "TASK_PENDING_B12_V1",
                    "status": "pending",
                    "topic": "imagery",
                    "runner": "runner_a_b12",
                }
            ],
            "processing": [
                {
                    "task_id": "TASK_STALE_B13_V1",
                    "status": "processing",
                    "topic": "mapping",
                    "runner": "runner_b_b12",
                }
            ],
            "review": [
                {
                    "task_id": "TASK_REVIEW_B12_V1",
                    "status": "review",
                    "topic": "imagery",
                    "runner": "runner_a_b12",
                }
            ],
            "blocked": [
                {
                    "task_id": "TASK_BLOCKED_B12_V1",
                    "status": "blocked",
                    "topic": "routing",
                    "runner": "runner_c_b12",
                }
            ],
            "finished": [],
            "archived": [],
        }
        self.cards = {
            "TASK_PENDING_B12_V1": {
                "task_id": "TASK_PENDING_B12_V1",
                "status": "pending",
                "topic": "imagery",
                "runner": "runner_a_b12",
                "objective": "Prepare imagery fixtures",
                "allowed_writes": ["fixtures/imagery.json"],
            },
            "TASK_REVIEW_B12_V1": {
                "task_id": "TASK_REVIEW_B12_V1",
                "status": "review",
                "topic": "imagery",
                "runner": "runner_a_b12",
                "objective": "Review imagery fixtures",
                "validation_status": "PASS",
                "result": {"tests": "passed"},
            },
        }

    def list_tasks(self, status: str):
        self.calls.append(("list_tasks", status))
        return [dict(row) for row in self.task_rows[status]]

    def get_task(self, task_id: str):
        self.calls.append(("get_task", task_id))
        card = self.cards.get(task_id)
        return dict(card) if card else None

    def get_completion_inbox(self):
        self.calls.append(("get_completion_inbox", None))
        return {
            "review_queue": [
                {
                    "task_id": "TASK_REVIEW_B12_V1",
                    "runner": "runner_a_b12",
                    "topic": "imagery",
                    "priority": "high",
                    "objective": "Review imagery fixtures",
                    "validation_status": "PASS",
                    "updated_at": "2026-07-10T10:00:00+00:00",
                }
            ],
            "stale_processing": [
                {
                    "task_id": "TASK_STALE_B13_V1",
                    "runner": "runner_b_b12",
                    "topic": "mapping",
                    "stale_hours": 31.5,
                    "last_activity_at": "2026-07-09T02:00:00+00:00",
                }
            ],
            "runner_mismatch_warnings": [
                {
                    "task_id": "TASK_STALE_B13_V1",
                    "runner": "runner_b_b12",
                    "topic": "mapping",
                    "warning": "RUNNER_TASK_BATCH_MISMATCH",
                }
            ],
            "latest_validation_facts": [
                {
                    "task_id": "TASK_STALE_B13_V1",
                    "lifecycle_state": "processing",
                    "validation_status": "FAIL",
                    "validation_error": "worker heartbeat expired",
                    "last_activity_at": "2026-07-09T02:00:00+00:00",
                }
            ],
            "read_errors": [],
        }

    def get_cost_ledger(self):
        self.calls.append(("get_cost_ledger", None))
        return {
            "aggregates": {
                "by_runner": {
                    "runner_a_b12": {
                        "records": 2,
                        "input_tokens": 100,
                        "output_tokens": 40,
                        "total_tokens": 140,
                        "cost_usd": 0.03,
                    },
                    "runner_b_b12": {
                        "records": 1,
                        "input_tokens": 20,
                        "output_tokens": 10,
                        "total_tokens": 30,
                        "cost_usd": 0.01,
                    },
                }
            },
            "source_status": {"usage_report_ok": True, "launch_log_ok": True},
        }

    def get_collision_report(self):
        self.calls.append(("get_collision_report", None))
        return {
            "collision_free": False,
            "active_cards": 4,
            "collision_count": 1,
            "file_collisions": [
                {
                    "file": "fixtures/imagery.json",
                    "conflicting_tasks": ["TASK_PENDING_B12_V1", "TASK_REVIEW_B12_V1"],
                }
            ],
        }

    def get_agent_processes(self):
        self.calls.append(("get_agent_processes", None))
        return {
            "ok": True,
            "total_requests": 1,
            "processes": [{
                "request_id": "run-1",
                "task_id": "TASK_REVIEW_B12_V1",
                "runner": "runner_a_b12",
                "topic": "imagery",
                "adapter_id": "claude_cli",
                "state": "review_ready",
                "exit_code": 0,
            }],
        }

    def get_callback_bridge_health(self):
        self.calls.append(("get_callback_bridge_health", None))
        return {
            "total": 3,
            "by_state": {"pending": 0, "inflight": 1, "delivered": 2, "dead_letter": 0, "superseded": 0},
            "bound_task_count": 3,
            "unbound_task_count": 0,
            "last_delivered_task_id": "TASK_REVIEW_B12_V1",
            "last_delivered_transition": "review_ready",
            "last_delivered_at": "2026-07-15T00:00:00+00:00",
            "last_dead_letter_task_id": "",
            "last_dead_letter_transition": "",
            "last_dead_letter_at": "",
            "last_dead_letter_error": "",
            "batches": {
                "total": 1,
                "by_state": {"pending": 0, "inflight": 1, "delivered": 0, "dead_letter": 0, "superseded": 0},
                "inflight_batch_member_count": 3,
                "oldest_pending_batch_age_seconds": 0.0,
                "last_dead_letter_batch_member_count": 0,
                "last_dead_letter_batch_at": "",
                "last_dead_letter_batch_error": "",
            },
        }

    def get_manager_decision_counts(self):
        self.calls.append(("get_manager_decision_counts", None))
        return {"accepted": 7, "rejected": 2, "total": 9}


class PartiallyFailingProvider(FakeProvider):
    def list_tasks(self, status: str):
        if status == "processing":
            raise TimeoutError("processing read timed out")
        return super().list_tasks(status)

    def get_completion_inbox(self):
        raise RuntimeError("completion inbox unavailable")

    def get_cost_ledger(self):
        raise RuntimeError("usage source unavailable")


def test_build_snapshot_combines_read_sources_and_operational_summaries():
    provider = FakeProvider()

    snapshot = dashboard.build_snapshot(provider)

    assert snapshot["readonly"] is True
    assert snapshot["health"] == {"ok": True, "degraded": False, "provider_error_count": 0}
    assert snapshot["status_counts"] == {
        "pending": 1,
        "processing": 1,
        "review": 1,
        "blocked": 1,
        "finished": 0,
        "archived": 0,
        "stale": 1,
        "active": 3,
    }
    assert snapshot["outcome_counts"] == {
        "accepted": 7,
        "rejected": 2,
        "archived": 0,
        "superseded": 0,
        "finished": 0,
    }
    assert snapshot["tasks"]["processing"][0]["stale"] is True
    assert snapshot["tasks"]["processing"][0]["validation_status"] == "FAIL"
    assert snapshot["tasks"]["review"][0]["objective"] == "Review imagery fixtures"
    assert snapshot["cost_usage"]["totals"]["total_tokens"] == 170
    assert snapshot["cost_usage"]["totals"]["cost_usd"] == pytest.approx(0.04)
    assert snapshot["warnings"]["collisions"][0]["file"] == "fixtures/imagery.json"
    assert snapshot["warnings"]["runner_mismatches"][0]["task_id"] == "TASK_STALE_B13_V1"
    assert snapshot["agent_processes"]["processes"][0]["state"] == "review_ready"
    assert snapshot["callback_bridge_health"]["batches"]["inflight_batch_member_count"] == 3
    assert snapshot["callback_bridge_health"]["by_state"]["inflight"] == 1
    assert "project_context_telemetry" in snapshot

    topic_stats = {row["name"]: row for row in snapshot["summaries"]["topics"]}
    assert topic_stats["imagery"]["total"] == 2
    assert topic_stats["mapping"]["stale"] == 1
    # Independent status reads run concurrently; completion/call order is not
    # a contract, while the exact requested status set remains deterministic.
    assert sorted(call for call in provider.calls if call[0] == "list_tasks") == sorted([
        ("list_tasks", "pending"),
        ("list_tasks", "processing"),
        ("list_tasks", "review"),
        ("list_tasks", "blocked"),
        ("list_tasks", "finished"),
        ("list_tasks", "archived"),
    ])


def test_summary_snapshot_skips_full_webview_reads_without_changing_counts():
    full_provider = FakeProvider()
    summary_provider = FakeProvider()

    full = dashboard.build_snapshot(full_provider)
    summary = dashboard.build_snapshot(summary_provider, summary_only=True)

    assert summary["status_counts"] == full["status_counts"]
    assert summary["outcome_counts"] == full["outcome_counts"]
    assert summary["row_counts"] == full["row_counts"]
    assert summary["warnings"] == full["warnings"]
    assert summary["health"] == full["health"]
    called = {name for name, _argument in summary_provider.calls}
    assert "get_cost_ledger" not in called
    assert "get_agent_processes" not in called
    assert "get_callback_bridge_health" not in called
    assert summary["cost_usage"] == {}
    assert summary["agent_processes"] == {}


@pytest.mark.parametrize("malformed", ["n/a", "NaN", "Infinity", float("inf")])
def test_malformed_numeric_telemetry_does_not_blank_healthy_fields(malformed):
    compact = dashboard._compact_ai_infra({  # noqa: SLF001
        "usage": {
            "input_tokens": 12,
            "output_tokens": "bad",
            "observed_model": "provider/model",
            "model_observed": True,
            "usage_observed": True,
            "cost_usd": malformed,
            "cost_observed": True,
        }
    })

    assert compact["usage"]["input_tokens"] == 12
    assert compact["usage"]["output_tokens"] == 0
    assert compact["usage"]["observed_model"] == "provider/model"
    assert compact["usage"]["cost_usd"] == 0.0
    assert compact["usage"]["cost_observed"] is False

    totals = dashboard._cost_totals({  # noqa: SLF001
        "aggregates": {"by_runner": {
            "healthy": {"records": 1, "total_tokens": 12, "cost_usd": 0.25},
            "malformed": {
                "records": "bad",
                "total_tokens": float("inf"),
                "cost_usd": malformed,
            },
        }}
    })
    assert totals["records"] == 1
    assert totals["total_tokens"] == 12
    assert totals["cost_usd"] == 0.25


def test_project_context_telemetry_uses_latest_run_per_task():
    report = {
        "processes": [
            {
                "task_id": "TASK_A",
                "ai_infra_context": {
                    "session_current_state": {"requested": True, "executed": True, "hit_count": 8, "bytes": 1200},
                    "ai_memory": {"requested": True, "executed": True, "hit_count": 3, "bytes": 400},
                    "kb": {"requested": True, "executed": True, "hit_count": 2, "bytes": 300},
                },
            },
            {"task_id": "TASK_A", "ai_infra_context": {"ai_memory": {"hit_count": 99}}},
            {
                "task_id": "TASK_B",
                "ai_infra_context": {
                    "session_current_state": {"requested": True, "executed": True, "hit_count": 4, "bytes": 600},
                    "ai_memory": {"requested": True, "executed": True, "hit_count": 0, "bytes": 0},
                    "kb": {"requested": True, "executed": False, "hit_count": 0, "bytes": 0, "degraded_reason": "unavailable"},
                },
            },
        ]
    }
    telemetry = dashboard._project_context_telemetry(report)  # noqa: SLF001
    assert telemetry["observed_tasks"] == 2
    assert telemetry["session_current_state"]["hit_count"] == 12
    assert telemetry["ai_memory"]["hit_count"] == 3
    assert telemetry["kb"]["degraded_tasks"] == 1


def test_callback_bridge_health_batch_stats_never_expose_full_thread_id(tmp_path, monkeypatch):
    """B402: real end-to-end proof (not a mocked provider) that a live
    inflight batch's origin_thread_id never reaches the dashboard -- only
    redacted counts/ages, via the REAL canonical DashboardProvider/task_store
    stack, not FakeProvider."""
    root = _init_canonical_repo(tmp_path)
    conn = sqlite3.connect(_canonical_db(root))
    thread_id = "11111111-2222-4333-8444-555555555555"
    batch_id = "batch-redacted-health"
    for i in range(3):
        task_id = f"REAL_BATCH_{i}"
        _insert_canonical_task(
            conn, task_id, status="review", worker_status="review"
        )
        conn.execute(
            "INSERT INTO callback_outbox "
            "(task_id, origin_thread_id, episode_id, batch_id, transition, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'review_ready', 'inflight', ?, ?)",
            (task_id, thread_id, f"episode-{i}", batch_id, NOW, NOW),
        )
    conn.execute(
        "INSERT INTO callback_batches "
        "(batch_id, origin_thread_id, state, created_at, updated_at) "
        "VALUES (?, ?, 'inflight', ?, ?)",
        (batch_id, thread_id, NOW, NOW),
    )
    conn.commit()
    conn.close()

    provider = dashboard.DashboardProvider(repo_root=root)
    health = provider.get_callback_bridge_health()
    serialized = json.dumps(health)
    assert thread_id not in serialized
    assert health["batches"]["by_state"]["inflight"] == 1
    assert health["batches"]["inflight_batch_member_count"] == 3
    assert health["bound_task_count"] == 3
    assert health["backlog_count"] == 3
    assert health["attempts_total"] == 0
    assert health["retry_count"] == 0
    assert health["oldest_pending_at"] == NOW
    assert health["last_delivered_at"] == ""

    snapshot = dashboard.build_snapshot(provider)
    assert thread_id not in json.dumps(snapshot)
    assert snapshot["callback_bridge_health"]["batches"]["inflight_batch_member_count"] == 3


def test_callback_bridge_health_does_not_project_historical_dead_letter_as_current(tmp_path):
    root = _init_canonical_repo(tmp_path, "callback-current-truth")
    conn = sqlite3.connect(_canonical_db(root))
    conn.row_factory = sqlite3.Row
    _insert_canonical_task(conn, "OLD_FAILURE", status="blocked")
    _insert_canonical_task(conn, "NEW_SUCCESS", status="finished")
    conn.execute(
        "INSERT INTO callback_outbox "
        "(task_id, origin_thread_id, transition, episode_id, state, "
        "created_at, updated_at, last_error) VALUES (?,?,?,?,?,?,?,?)",
        (
            "OLD_FAILURE", "019f-old", "validation_failed", "1",
            "dead_letter", "2026-08-06T00:00:00+00:00",
            "2026-08-06T00:00:00+00:00", "direct app-server input is not allowed",
        ),
    )
    conn.execute(
        "INSERT INTO callback_outbox "
        "(task_id, origin_thread_id, transition, episode_id, state, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (
            "NEW_SUCCESS", "019f-current", "review_ready", "1",
            "delivered", "2026-08-09T00:00:00+00:00", "2026-08-09T00:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()

    health = task_store.callback_bridge_health(root)
    assert health["by_state"]["dead_letter"] == 1
    assert health["last_dead_letter_error"] == "direct app-server input is not allowed"
    assert health["current_delivery_status"] == "healthy"
    assert health["current_delivery_error"] == ""
    assert health["recovered_after_last_dead_letter"] is True

    conn = sqlite3.connect(_canonical_db(root))
    conn.execute(
        "INSERT INTO callback_outbox "
        "(task_id, origin_thread_id, transition, episode_id, state, "
        "created_at, updated_at, last_error) VALUES (?,?,?,?,?,?,?,?)",
        (
            "OLD_FAILURE", "019f-current", "validation_failed", "2",
            "dead_letter", "2026-08-10T00:00:00+00:00",
            "2026-08-10T00:00:00+00:00", "new current failure",
        ),
    )
    conn.commit()
    conn.close()

    degraded = task_store.callback_bridge_health(root)
    assert degraded["current_delivery_status"] == "degraded"
    assert degraded["current_delivery_error"] == "new current failure"
    assert degraded["recovered_after_last_dead_letter"] is False


def test_exact_status_counts_reports_totals_past_default_task_limit(tmp_path, monkeypatch):
    """B455: authoritative finished cards can exceed DEFAULT_TASK_LIMIT
    (500). exact_status_counts must report the true total via one narrow
    SQLite aggregate over (archived_at, status, worker_status) -- never by
    fetching/rendering the finished row list -- and build_snapshot's
    status_counts/row_counts must reflect that exact total even though task
    rows stay bounded. A real canonical task store, not a mocked provider."""
    root = _init_canonical_repo(tmp_path)
    db_path = _canonical_db(root)
    with sqlite3.connect(db_path) as conn:
        for i in range(501):
            _insert_canonical_task(
                conn,
                f"FINISHED_B455_{i}",
                status="finished",
                worker_status="done",
            )
        _insert_canonical_task(conn, "PENDING_B455_0")
        before_total = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
    assert before_total == 502

    counts = dashboard.exact_status_counts(root)
    assert counts["finished"] == 501
    assert counts["finished"] > dashboard.DEFAULT_TASK_LIMIT
    assert counts["pending"] == 1
    assert sum(counts.values()) == 502

    class ExactOnlyProvider(FakeProvider):
        def get_exact_status_counts(self):
            return dashboard.exact_status_counts(root)

    snapshot = dashboard.build_snapshot(ExactOnlyProvider())
    assert snapshot["status_counts"]["finished"] == 501
    assert snapshot["status_counts"]["finished"] > dashboard.DEFAULT_TASK_LIMIT
    assert snapshot["row_counts"]["finished"] == {"returned": 0, "exact": 501, "truncated": True}
    assert snapshot["row_counts"]["archived"] == {"returned": 0, "exact": 0, "truncated": False}
    assert snapshot["status_counts"]["active"] == (
        snapshot["status_counts"]["pending"]
        + snapshot["status_counts"]["processing"]
        + snapshot["status_counts"]["review"]
    )

    # A pure read: the snapshot build must never mutate the queue.
    with sqlite3.connect(db_path) as conn:
        assert int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]) == before_total


def test_snapshot_isolates_provider_failures_without_hiding_healthy_groups():
    snapshot = dashboard.build_snapshot(PartiallyFailingProvider())

    assert snapshot["health"]["degraded"] is True
    assert snapshot["status_counts"]["processing"] == 0
    assert snapshot["status_counts"]["pending"] == 1
    assert snapshot["status_counts"]["blocked"] == 1
    assert snapshot["completion_inbox"] == {}
    assert snapshot["cost_usage"]["totals"]["available"] is False
    assert {error["source"] for error in snapshot["errors"]} >= {
        "tasks.processing",
        "completion_inbox",
        "cost_ledger",
    }


class _TransientExactCountsProvider(FakeProvider):
    """exact_status_counts fails once, then succeeds on retry."""

    def __init__(self):
        super().__init__()
        self._attempt = 0

    def get_exact_status_counts(self) -> dict[str, int]:
        self._attempt += 1
        if self._attempt == 1:
            raise OSError("database is locked (transient)")
        return {"pending": 3, "processing": 0, "review": 0,
                "blocked": 1, "finished": 0, "archived": 0,
                "superseded": 0, "stale": 0}


def test_exact_status_counts_recovers_from_transient_read_source_failure():
    """exact_status_counts retries once: transient lock/timeout
    should not degrade the snapshot or produce partial counts."""
    snapshot = dashboard.build_snapshot(_TransientExactCountsProvider())

    assert snapshot["health"]["degraded"] is False
    assert not snapshot["errors"]
    # Counts come from the successful retry, not bounded list_tasks.
    assert snapshot["status_counts"]["pending"] == 3
    assert snapshot["status_counts"]["blocked"] == 1
    assert snapshot["status_counts"]["finished"] == 0
    # Verify row_counts reflect exact source totals, not bounded list fallback.
    assert snapshot["row_counts"]["pending"]["exact"] == 3
    assert snapshot["row_counts"]["blocked"]["exact"] == 1


def test_snapshot_health_healthy_when_superseded_rows_exist(tmp_path, monkeypatch):
    """Dashboard snapshot health remains healthy when persisted superseded
    rows exist, the superseded exact count is exposed as its own bucket, and
    superseded is not folded into pending, active, processing, review, or
    finished counts."""
    root = _init_canonical_repo(tmp_path)
    db_path = _canonical_db(root)
    with sqlite3.connect(db_path) as conn:
        _insert_canonical_task(
            conn, "TASK_SUPERSEDED_NF159",
            status="superseded", worker_status="superseded",
        )

    class SupersededSnapshotProvider(FakeProvider):
        def get_exact_status_counts(self):
            return dashboard.exact_status_counts(root)

    snapshot = dashboard.build_snapshot(SupersededSnapshotProvider())

    assert snapshot["health"] == {"ok": True, "degraded": False, "provider_error_count": 0}
    assert not snapshot["errors"]
    assert snapshot["status_counts"]["superseded"] == 1
    # Superseded must not be folded into active or any lifecycle bucket.
    assert snapshot["status_counts"]["pending"] == 0
    assert snapshot["status_counts"]["processing"] == 0
    assert snapshot["status_counts"]["review"] == 0
    assert snapshot["status_counts"]["finished"] == 0
    assert snapshot["status_counts"]["active"] == 0


class _PersistentExactCountsProvider(FakeProvider):
    """exact_status_counts fails on both attempts."""

    def __init__(self):
        super().__init__()
        self._attempt = 0

    def get_exact_status_counts(self) -> dict[str, int]:
        self._attempt += 1
        raise RuntimeError("persistent storage unavailable")


def test_exact_status_counts_persistent_failure_stays_degraded():
    """Persistent exact_status_counts failure degrades truthfully
    and falls back to bounded task_limit counts."""
    snapshot = dashboard.build_snapshot(_PersistentExactCountsProvider())

    assert snapshot["health"]["degraded"] is True
    assert any(
        e["source"] == "exact_status_counts"
        for e in snapshot["errors"]
    )
    # Bounded counts from list_tasks, not fabricated.
    assert snapshot["status_counts"]["pending"] == 1
    assert snapshot["status_counts"]["blocked"] == 1
    assert snapshot["status_counts"]["finished"] == 0


def test_read_efficiency_telemetry_separates_observed_from_unobserved_tasks():
    process_report = {
        "processes": [
            {
                "task_id": "TASK_A",
                "adapter_id": "codex_cli",
                "ai_infra_context": {
                    "read_efficiency": {
                        "schema_id": "aiworkhub.provider_read_efficiency.v2",
                        "evidence_observed": True,
                        "provider_records_scanned": 12,
                        "recognized_read_events": 4,
                        "recognized_source_graph_events": 1,
                        "total_reads": 4,
                        "bounded_reads": 3,
                        "unbounded_reads": 1,
                        "exact_rereads": 1,
                        "read_bytes_observed": 3,
                        "total_read_bytes": 900,
                        "bounded_read_bytes": 600,
                        "unbounded_read_bytes": 300,
                    },
                },
            },
            {
                "task_id": "TASK_B",
                "adapter_id": "vscode_lm",
                "ai_infra_context": {
                    "read_efficiency": {"evidence_observed": False},
                },
            },
        ],
    }

    report = dashboard._read_efficiency_telemetry(process_report)

    assert report["observed_tasks"] == 2
    assert report["evidence_observed_tasks"] == 1
    assert report["evidence_unobserved_tasks"] == 1
    assert report["total_reads"] == 4
    assert report["bounded_read_rate"] == 75.0
    assert report["exact_reread_rate"] == 25.0
    assert report["read_byte_coverage_rate"] == 75.0
    assert report["total_read_bytes"] == 900
    assert report["by_adapter"]["vscode_lm"]["evidence_observed_tasks"] == 0


def test_read_efficiency_telemetry_excludes_legacy_codex_double_count_rows():
    process_report = {
        "processes": [
            {
                "task_id": "LEGACY",
                "adapter_id": "codex_cli",
                "ai_infra_context": {
                    "read_efficiency": {
                        "schema_id": "aiworkhub.provider_read_efficiency.v1",
                        "evidence_observed": True,
                        "total_reads": 2,
                        "unknown_repetitions": 1,
                    },
                },
            },
            {
                "task_id": "CURRENT",
                "adapter_id": "codex_cli",
                "ai_infra_context": {
                    "read_efficiency": {
                        "schema_id": "aiworkhub.provider_read_efficiency.v2",
                        "evidence_observed": True,
                        "total_reads": 1,
                        "bounded_reads": 1,
                    },
                },
            },
        ],
    }

    report = dashboard._read_efficiency_telemetry(process_report)

    assert report["schema_id"] == "aiworkhub.read_efficiency.telemetry.v2"
    assert report["evidence_observed_tasks"] == 1
    assert report["legacy_evidence_tasks"] == 1
    assert report["total_reads"] == 1
    assert report["unknown_repetitions"] == 0
    assert report["by_adapter"]["codex_cli"]["legacy_evidence_tasks"] == 1


def test_compact_ai_infra_keeps_only_path_free_read_aggregates():
    compact = dashboard._compact_ai_infra({
        "read_efficiency": {
            "schema_id": "aiworkhub.provider_read_efficiency.v2",
            "evidence_observed": True,
            "provider_records_scanned": 4,
            "recognized_read_events": 2,
            "total_reads": 2,
            "bounded_reads": 1,
            "total_read_bytes": 123,
            "events": [{"path": "/secret/repository/file.py"}],
            "recommendations": ["raw provider detail"],
            "measurement_label": "observed",
        },
    })

    assert compact["read_efficiency"]["total_reads"] == 2
    assert compact["read_efficiency"]["schema_id"] == "aiworkhub.provider_read_efficiency.v2"
    assert compact["read_efficiency"]["total_read_bytes"] == 123
    serialized = json.dumps(compact, sort_keys=True)
    assert "/secret/repository/file.py" not in serialized
    assert "raw provider detail" not in serialized


def test_compact_ai_infra_keeps_only_path_free_semantic_edit_aggregates():
    compact = dashboard._compact_ai_infra({
        "semantic_edit": {
            "schema_id": "aiworkhub.semantic_edit_runtime_evidence.v1",
            "observed": True,
            "file_count": 1,
            "range_count": 2,
            "file_bytes": 8_453,
            "old_region_bytes": 112,
            "replacement_bytes": 91,
            "model_reemitted_old_bytes": 0,
            "path": "/secret/repository/file.py",
            "replacement": "secret source text",
            "token_savings_claimed": True,
        },
    })

    evidence = compact["semantic_edit"]
    assert evidence["file_bytes"] == 8_453
    assert evidence["range_count"] == 2
    assert evidence["token_savings_claimed"] is False
    serialized = json.dumps(compact, sort_keys=True)
    assert "/secret/repository/file.py" not in serialized
    assert "secret source text" not in serialized


def test_production_provider_uses_only_existing_read_paths(monkeypatch, tmp_path):
    calls = []
    root = _init_canonical_repo(tmp_path)

    def fake_list_tasks(repo_root, status="pending", limit=80):
        calls.append(("task_store.list_tasks", repo_root, status, limit))
        if status is None:
            # get_cost_ledger scans the full task store with status=None.
            return []
        return [{
            "task_id": f"TASK_{status.upper()}_B12_V1",
            "status": status,
            "topic": "imagery",
            "runner": "runner_a_b12",
        }]

    def fake_get_task(repo_root, task_id):
        calls.append(("task_store.get_task", repo_root, task_id))
        return {"task_id": task_id}

    def fake_cost_ledger(*, repo_root, include_tasks, shared_read_only=False, persist=False):
        assert shared_read_only is True  # NF-2026-02274: dashboard opts in to the shared view
        assert persist is True  # NF-2026-02346: dashboard reader persists the ledger
        calls.append(("cost_ledger.build_cost_ledger", repo_root, include_tasks))
        return {
            "schema_id": "aiworkhub.cost_ledger.v1",
            "aggregates": {
                "by_runner": {
                    "runner_a": {"total_tokens": 123, "cost_usd": 0.5},
                },
            },
            "source_status": {"launch_log_ok": True},
        }

    def forbidden_legacy_provider(*_args, **_kwargs):
        raise AssertionError("canonical dashboard must not call a legacy provider")

    monkeypatch.setattr(dashboard.task_store, "list_tasks", fake_list_tasks)
    monkeypatch.setattr(dashboard.task_store, "get_task", fake_get_task)
    monkeypatch.setattr(
        dashboard.completion_inbox, "build_completion_inbox", forbidden_legacy_provider
    )
    monkeypatch.setattr(dashboard.cost_ledger, "build_cost_ledger", fake_cost_ledger)
    monkeypatch.setattr(dashboard.core, "collision_guard", forbidden_legacy_provider)

    provider = dashboard.DashboardProvider(
        task_limit=25, stale_processing_hours=6, repo_root=root
    )
    assert provider.list_tasks("pending")[0]["task_id"] == "TASK_PENDING_B12_V1"
    assert provider.get_task("TASK_PENDING_B12_V1") == {"task_id": "TASK_PENDING_B12_V1"}
    assert provider.get_completion_inbox()["review_queue"][0]["task_id"] == "TASK_REVIEW_B12_V1"
    ledger = provider.get_cost_ledger()
    assert ledger["aggregates"]["by_runner"]["runner_a"]["total_tokens"] == 123
    assert ledger["schema_id"] == "aiworkhub.dashboard.canonical_cost_ledger.v1"
    assert provider.get_collision_report()["collision_free"] is True

    assert ("task_store.list_tasks", root, "pending", 25) in calls
    assert ("task_store.get_task", root, "TASK_PENDING_B12_V1") in calls
    assert ("cost_ledger.build_cost_ledger", root, True) in calls
    assert all(
        call[0].startswith("task_store.")
        or call[0] == "cost_ledger.build_cost_ledger"
        for call in calls
    )


def test_process_run_reader_uses_latest_allowlisted_events_without_manager_side_effects(
    tmp_path,
    monkeypatch,
):
    process_log = tmp_path / "process_events.jsonl"
    events = [
        {
            "schema_id": "aiworkhub.task_mcp.process_event.v1",
            "timestamp": "2026-07-10T10:00:00+00:00",
            "request_id": "run-1",
            "task_id": "TASK_REVIEW_B12_V1",
            "runner": "runner_a_b12",
            "topic": "imagery",
            "adapter_id": "claude_cli",
            "state": "running",
            "started_at": "2026-07-10T10:00:00+00:00",
            "secret_environment": "must-not-be-exposed",
        },
        {
            "schema_id": "aiworkhub.task_mcp.process_event.v1",
            "timestamp": "2026-07-10T10:05:00+00:00",
            "request_id": "run-1",
            "state": "review_ready",
            "exit_code": 0,
            "finished_at": "2026-07-10T10:05:00+00:00",
        },
    ]
    process_log.write_text(
        "\n".join([*(json.dumps(event) for event in events), "not-json"]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(dashboard.process_launcher.PROCESS_LOG_ENV, str(process_log))

    def fail_default_manager():
        raise AssertionError("dashboard process reads must not construct ProcessManager")

    monkeypatch.setattr(dashboard.process_launcher, "default_manager", fail_default_manager)
    report = dashboard.DashboardProvider().get_agent_processes()

    assert report["readonly"] is True
    assert report["source"] == "process_event_log"
    assert report["total_requests"] == 1
    assert report["invalid_records"] == 1
    assert report["processes"] == [{
        "request_id": "run-1",
        "task_id": "TASK_REVIEW_B12_V1",
        "runner": "runner_a_b12",
        "topic": "imagery",
        "adapter_id": "claude_cli",
        "state": "review_ready",
        "started_at": "2026-07-10T10:00:00+00:00",
        "timestamp": "2026-07-10T10:05:00+00:00",
        "exit_code": 0,
        "finished_at": "2026-07-10T10:05:00+00:00",
    }]


def test_agent_processes_expose_derived_liveness_never_the_raw_status_path(tmp_path, monkeypatch):
    """B412: a running request whose supervisor heartbeat file is present
    surfaces bounded, derived liveness fields (state/ages/model/runtime) --
    but the dashboard never exposes the raw status file PATH itself,
    matching the existing policy of never exposing stdout_path/stderr_path."""
    process_log = tmp_path / "process_events.jsonl"
    status_path = tmp_path / "req-1.supervisor.json"
    now = time.time()
    fd = os.open(status_path, os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({
            "state": "running",
            "heartbeat_at_epoch": now - 1.0,
            "last_output_change_epoch": now - 2.0,
            "started_at_epoch": now - 30.0,
            "heartbeat_seq": 5,
            "child_pid": os.getpid(),
            "child_pid_start_ticks": dashboard.process_launcher._pid_start_ticks(os.getpid()),
        }, fh)

    own_ticks = dashboard.process_launcher._pid_start_ticks(os.getpid())
    events = [{
        "schema_id": "aiworkhub.task_mcp.process_event.v1",
        "timestamp": "2026-07-10T10:00:00+00:00",
        "request_id": "req-1",
        "task_id": "TASK_LIVE_B412_V1",
        "runner": "runner_a_b12",
        "topic": "coding",
        "adapter_id": "claude_cli",
        "model": "claude-sonnet-5",
        "state": "running",
        "pid": os.getpid(),
        "pid_start_ticks": own_ticks,
        "started_at": "2026-07-10T10:00:00+00:00",
        "supervisor_status_path": str(status_path),
    }]
    process_log.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    monkeypatch.setenv(dashboard.process_launcher.PROCESS_LOG_ENV, str(process_log))

    report = dashboard.read_process_runs()
    row = report["processes"][0]
    assert row["liveness_state"] == "alive"
    assert row["supervisor_alive"] is True
    assert row["child_alive"] is True
    assert row["heartbeat_seq"] == 5
    assert row["heartbeat_age_seconds"] == pytest.approx(1.0, abs=0.5)
    assert "last_activity_at" in row
    assert "supervisor_status_path" not in row
    assert "metadata_path" not in row


def test_terminal_review_ready_process_is_not_mislabeled_lost(tmp_path, monkeypatch):
    process_log = tmp_path / "process_events.jsonl"
    status_path = tmp_path / "req-terminal.supervisor.json"
    status_path.write_text(
        json.dumps({
            "state": "exited",
            "heartbeat_at_epoch": time.time() - 30.0,
            "child_pid": 99999999,
        }),
        encoding="utf-8",
    )
    status_path.chmod(0o600)
    events = [
        {
            "request_id": "req-terminal",
            "task_id": "TASK_TERMINAL_REVIEW_V1",
            "state": "running",
            "supervisor_status_path": str(status_path),
            "pid": 99999999,
            "timestamp": "2026-07-10T10:00:00+00:00",
        },
        {
            "request_id": "req-terminal",
            "task_id": "TASK_TERMINAL_REVIEW_V1",
            "state": "review_ready",
            "exit_code": 0,
            "finished_at": "2026-07-10T10:05:00+00:00",
            "timestamp": "2026-07-10T10:05:00+00:00",
        },
    ]
    process_log.write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(dashboard.process_launcher.PROCESS_LOG_ENV, str(process_log))

    row = dashboard.read_process_runs()["processes"][0]
    assert row["state"] == "review_ready"
    assert row["exit_code"] == 0
    assert "liveness_state" not in row
    assert "process_alive" not in row
    assert "observed_state" not in row


def test_task_rows_receive_last_activity_and_liveness_from_process_report(monkeypatch):
    """B412: the Activity column must show a real timestamp -- not
    "Unknown" -- for a task actively driven by an isolated worker, sourced
    from the bounded process-liveness report, not from raw process
    existence."""

    class LiveProvider(FakeProvider):
        def get_agent_processes(self):
            return {
                "ok": True,
                "total_requests": 1,
                "processes": [{
                    "request_id": "req-live",
                    "task_id": "TASK_STALE_B13_V1",
                    "state": "running",
                    "model": "claude-sonnet-5",
                    "liveness_state": "quiet",
                    "heartbeat_age_seconds": 2.0,
                    "activity_age_seconds": 1200.0,
                    "supervisor_alive": True,
                    "child_alive": True,
                    "runtime_seconds": 300.0,
                    "last_activity_at": "2026-07-15T14:00:00+00:00",
                }],
            }

    snapshot = dashboard.build_snapshot(LiveProvider())
    processing_row = snapshot["tasks"]["processing"][0]
    assert processing_row["task_id"] == "TASK_STALE_B13_V1"
    assert processing_row["liveness_state"] == "quiet"
    assert processing_row["supervisor_alive"] is True
    assert processing_row["runtime_seconds"] == 300.0
    # last_activity_at from the more-specific completion_inbox fact
    # (latest_validation_facts) is preserved, not clobbered by the
    # process-liveness merge.
    assert processing_row["last_activity_at"] == "2026-07-09T02:00:00+00:00"


def test_task_row_uses_newest_retry_instead_of_older_launch_failure():
    groups = {
        "processing": [{"task_id": "TASK_RETRY", "status": "processing"}],
    }
    dashboard._merge_process_liveness_into_tasks(
        groups,
        {
            "processes": [
                {
                    "request_id": "new-request",
                    "task_id": "TASK_RETRY",
                    "state": "running",
                    "liveness_state": "alive",
                    "supervisor_alive": True,
                },
                {
                    "request_id": "old-request",
                    "task_id": "TASK_RETRY",
                    "state": "launch_failed",
                    "liveness_state": "lost",
                    "supervisor_alive": False,
                },
            ],
        },
    )

    assert groups["processing"][0]["liveness_state"] == "alive"
    assert groups["processing"][0]["supervisor_alive"] is True


def test_task_row_exposes_structured_provider_root_error_without_secrets():
    class FailedProvider(FakeProvider):
        def get_agent_processes(self):
            return {
                "ok": True,
                "processes": [{
                    "task_id": "TASK_PENDING_B12_V1",
                    "state": "launch_failed",
                    "adapter_id": "claude_cli",
                    "model": "claude-sonnet-5",
                    "blocked_reason": (
                        "401 authentication_failed token=super-secret-provider-token"
                    ),
                }],
            }

    snapshot = dashboard.build_snapshot(FailedProvider())
    row = snapshot["tasks"]["pending"][0]
    terminal = row["provider_terminal"]
    assert terminal["state"] == "launch_failed"
    assert terminal["category"] == "provider_authentication_failed"
    assert terminal["retryable"] is True
    assert terminal["recommended_action"] == "repair_provider_authentication_then_retry"
    assert terminal["adapter_id"] == "claude_cli"
    assert "super-secret-provider-token" not in json.dumps(terminal)


def test_validation_failed_terminal_recommends_residual_rework():
    terminal = dashboard._provider_terminal_status({
        "state": "validation_failed",
        "reason": "focused validation failed",
    })

    assert terminal["retryable"] is True
    assert terminal["recommended_action"] == "reject_review_to_residual_rework"


def test_task_detail_uses_actual_process_model_and_adapter():
    class ModelProvider(FakeProvider):
        def get_agent_processes(self):
            return {
                "ok": True,
                "processes": [{
                    "task_id": "TASK_PENDING_B12_V1",
                    "model": "deepseek-v4-pro",
                    "adapter_id": "deepseek_copilot_cli",
                }],
            }

    detail = dashboard.build_task_detail("TASK_PENDING_B12_V1", ModelProvider())
    assert detail is not None
    assert detail["task"]["model"] == "deepseek-v4-pro"
    assert detail["task"]["adapter_id"] == "deepseek_copilot_cli"


def test_task_detail_builds_bounded_portable_review_evidence_bundle():
    class EvidenceProvider:
        def get_task(self, task_id):
            assert task_id == "TASK_REVIEW_EVIDENCE_B13_V1"
            return {
                "task_id": task_id,
                "status": "review",
                "worker_status": "review",
                "completion_summary": (
                    "validated /home/owner/private/result.json token=super-secret-value "
                    "Authorization: Bearer sk-or-v1-abc123def456"
                ),
                "artifacts": [
                    "eval/evidence.json",
                    "/home/owner/private/raw-output.json",
                ],
                "terminal_review": {
                    "substatus": "review_ready",
                    "evidence": {
                        "changed_paths": ["src/aiworkhub/dashboard.py"],
                        "changed_path_hashes": {"src/aiworkhub/dashboard.py": "a" * 64},
                        "promoted_paths": ["src/aiworkhub/dashboard.py"],
                        "validation": [
                            {
                                "command": "python /home/owner/private/check.py",
                                "ok": True,
                                "returncode": 0,
                                "summary": "passed password=hunter2",
                            }
                        ],
                        "required_outputs": [
                            {
                                "path": "eval/evidence.json",
                                "sha256": "b" * 64,
                                "bytes": 42,
                            },
                            {
                                "path": "credential: nf167-secret-value-xyz123/result.json",
                                "sha256": "c" * 64,
                                "bytes": 99,
                            },
                            {
                                "path": "Authorization: Bearer nf167-bearer-secret-token/result.json",
                                "sha256": "d" * 64,
                                "bytes": 101,
                            },
                        ],
                        "quality_gate": {
                            "schema_id": "aiworkhub.completion_quality_gate.v1",
                            "passed": False,
                            "blocking_checks": ["reviewer:security:unsafe-path"],
                            "checks": [
                                {
                                    "check_id": "tests",
                                    "kind": "test",
                                    "status": "passed",
                                    "summary": "focused suite passed",
                                }
                            ],
                            "quality_verdict": {
                                "schema_id": "aiworkhub.quality_verdict.v2",
                                "status": "unverified",
                                "passed": False,
                                "refine_required": True,
                                "risk_profile": {"effective_tier": "high"},
                                "blocking_evidence": ["reviewer:security:unsafe-path"],
                                "lenses": [
                                    {
                                        "lens": "security",
                                        "status": "failed",
                                        "evidence_ids": ["security-scan"],
                                        "finding_ids": ["reviewer:security:unsafe-path"],
                                    }
                                ],
                            },
                        },
                        "error": "",
                    },
                },
            }

        def get_agent_processes(self):
            return {
                "ok": True,
                "processes": [
                    {
                        "task_id": "TASK_REVIEW_EVIDENCE_B13_V1",
                        "state": "completed",
                        "exit_code": 0,
                        "stdout_path": "/home/owner/private/stdout.jsonl",
                        "stderr_path": "/home/owner/private/stderr.log",
                        "usage": {"input_tokens": 12, "output_tokens": 5},
                    }
                ],
            }

        def get_task_events(self, task_id):
            assert task_id == "TASK_REVIEW_EVIDENCE_B13_V1"
            return [
                {
                    "event": "terminal_review",
                    "runner": "runner_b13",
                    "created_at": "2026-07-30T13:00:00+00:00",
                    "payload": json.dumps(
                        {
                            "from_state": "processing",
                            "to_state": "review",
                            "reason": "ready /home/owner/private/task.json",
                        }
                    ),
                }
            ]

    detail = dashboard.build_task_detail(
        "TASK_REVIEW_EVIDENCE_B13_V1", EvidenceProvider()
    )
    assert detail is not None
    bundle = detail["task"]["review_evidence_bundle"]
    assert bundle["schema_id"] == "aiworkhub.review_evidence_bundle.v1"
    assert bundle["terminal"]["substatus"] == "review_ready"
    assert bundle["diff"]["changed_paths"] == ["src/aiworkhub/dashboard.py"]
    assert bundle["tests"][0]["ok"] is True
    assert bundle["tests"][0]["command"] == "python <host-path>"
    assert bundle["tests"][0]["summary"] == "passed password=<redacted>"
    assert bundle["required_outputs"][0]["bytes"] == 42
    quality = detail["task"]["quality_gate"]
    assert quality["passed"] is False
    assert quality["quality_verdict"] == {
        "schema_id": "aiworkhub.quality_verdict.v2",
        "status": "unverified",
        "passed": False,
        "refine_required": True,
        "risk_tier": "high",
        "blocking_evidence": ["reviewer:security:unsafe-path"],
        "lenses": [
            {
                "lens": "security",
                "status": "failed",
                "evidence_count": 1,
                "finding_count": 1,
            }
        ],
    }
    assert bundle["artifacts"] == [
        "eval/evidence.json",
        "<host-path>/raw-output.json",
    ]
    assert bundle["approvals"][0] == {
        "event": "terminal_review",
        "timestamp": "2026-07-30T13:00:00+00:00",
        "actor": "runner_b13",
        "from_state": "processing",
        "to_state": "review",
        "reason": "ready <host-path>",
    }
    serialized = json.dumps(bundle, sort_keys=True)
    assert "/home/owner" not in serialized
    assert "super-secret-value" not in serialized
    assert "sk-or-v1-abc123def456" not in serialized
    assert "hunter2" not in serialized
    assert "nf167-secret-value-xyz123" not in serialized
    assert "nf167-bearer-secret-token" not in serialized
    assert "stdout_path" not in serialized
    assert "stderr_path" not in serialized


def test_task_detail_review_evidence_preserves_explicit_validation_truth():
    class TruthProvider:
        def get_task(self, task_id):
            assert task_id == "TASK_TRUTH_B13_V1"
            return {
                "task_id": task_id,
                "status": "review",
                "worker_status": "review",
                "terminal_review": {
                    "substatus": "review_ready",
                    "evidence": {
                        "validation": [
                            {"command": "ok-true", "ok": True, "returncode": 1},
                            {"command": "ok-false", "ok": False, "returncode": 0},
                            {"command": "passed-true", "passed": True, "returncode": 1},
                            {"command": "passed-false", "passed": False, "returncode": 0},
                            {"command": "rc-zero", "returncode": 0},
                            {"command": "rc-nonzero", "returncode": 2},
                            {"command": "timed-out", "returncode": None, "timed_out": True},
                            {
                                "command": "launch-failed",
                                "returncode": None,
                                "timed_out": False,
                                "launch_error": "FileNotFoundError",
                            },
                        ],
                    },
                },
            }

        def get_agent_processes(self):
            return {"ok": True, "processes": []}

        def get_task_events(self, task_id):
            return []

    detail = dashboard.build_task_detail("TASK_TRUTH_B13_V1", TruthProvider())
    assert detail is not None
    tests = detail["task"]["review_evidence_bundle"]["tests"]
    by_command = {row["command"]: row for row in tests}
    assert by_command["ok-true"]["ok"] is True
    assert by_command["ok-false"]["ok"] is False
    assert by_command["passed-true"]["ok"] is True
    assert by_command["passed-false"]["ok"] is False
    assert by_command["rc-zero"]["ok"] is True
    assert by_command["rc-nonzero"]["ok"] is False
    assert by_command["timed-out"]["ok"] is False
    assert by_command["launch-failed"]["ok"] is False
    assert all(row["history"] is False for row in tests)


def test_task_detail_review_evidence_binds_current_request_and_labels_history():
    class HistoryProvider:
        def get_task(self, task_id):
            assert task_id == "TASK_HISTORY_B13_V1"
            return {
                "task_id": task_id,
                "status": "review",
                "worker_status": "review",
                "terminal_review": {
                    "substatus": "review_ready",
                    "evidence": {
                        "request_identity": {
                            "request_id": "req-current",
                            "task_id": task_id,
                            "runner": "runner-current",
                            "topic": "topic-current",
                        },
                        "validation": [{"command": "current-check", "returncode": 0}],
                    },
                },
            }

        def get_agent_processes(self):
            return {"ok": True, "processes": []}

        def get_task_events(self, task_id):
            return [
                {
                    "event": "terminal_review",
                    "runner": "runner-pred",
                    "created_at": "2026-07-30T12:00:00+00:00",
                    "payload": json.dumps(
                        {
                            "substatus": "validation_failed",
                            "evidence": {
                                "request_identity": {
                                    "request_id": "req-pred",
                                    "task_id": task_id,
                                },
                                "validation": [
                                    {"command": "pred-check", "returncode": 1}
                                ],
                            },
                        }
                    ),
                }
            ]

    detail = dashboard.build_task_detail("TASK_HISTORY_B13_V1", HistoryProvider())
    assert detail is not None
    bundle = detail["task"]["review_evidence_bundle"]
    assert bundle["request_identity"]["request_id"] == "req-current"
    assert bundle["request_identity"]["runner"] == "runner-current"
    assert bundle["tests"][0]["ok"] is True
    assert bundle["tests"][0]["history"] is False
    assert len(bundle["tests"]) == 1
    assert len(bundle["validation_history"]) == 1
    history = bundle["validation_history"][0]
    assert history["command"] == "pred-check"
    assert history["ok"] is False
    assert history["history"] is True
    assert history["request_id"] == "req-pred"


def test_task_detail_prefers_verified_reviewer_findings_over_terminal_prose():
    class ReviewerEvidenceProvider:
        def get_task(self, task_id):
            assert task_id == "REVIEW_TASK_TRUTH_B13_V1"
            return {
                "task_id": task_id,
                "status": "review",
                "worker_status": "review",
                "completion_summary": (
                    "Security review completed. No code changes required."
                ),
                "terminal_review": {
                    "substatus": "review_ready",
                    "evidence": {
                        "quality_review_receipt": {
                            "schema_id": "aiworkhub.quality_reviewer_receipt.v1",
                            "authority": {
                                "process_identity_verified": True,
                                "audit_verified": True,
                                "terminal_state": "review_ready",
                            },
                            "report": {
                                "lens": "security",
                                "read_only": True,
                                "can_mutate_repo": False,
                                "findings": [
                                    {"severity": "low"},
                                    {"severity": "low"},
                                ],
                            },
                        }
                    },
                },
            }

        def get_agent_processes(self):
            return {"ok": True, "processes": []}

        def get_task_events(self, task_id):
            return []

    detail = dashboard.build_task_detail(
        "REVIEW_TASK_TRUTH_B13_V1", ReviewerEvidenceProvider()
    )
    assert detail is not None
    logs = detail["task"]["review_evidence_bundle"]["logs"]
    assert logs["result_summary_source"] == "verified_quality_review_receipt"
    expected = "Verified security review: 2 findings (low: 2). Refinement required."
    assert logs["result_summary"] == expected
    assert logs["quality_review"] == {
        "source": "verified_quality_review_receipt",
        "text": expected,
        "lens": "security",
        "finding_count": 2,
        "severity_counts": {"critical": 0, "high": 0, "medium": 0, "low": 2},
        "refinement_required": True,
        "blocking_finding_count": 0,
    }
    assert "No code changes required" not in json.dumps(logs)


def _write_protocol_alert_record(root: Path, *, count: int, reason: str) -> None:
    alert_dir = root / ".aiworkhub" / "runtime"
    alert_dir.mkdir(parents=True, exist_ok=True)
    (alert_dir / "mcp_protocol_alerts.json").write_text(
        json.dumps({
            "schema_id": "aiworkhub.mcp_control_plane.protocol_alert.v1",
            "count": count,
            "latest": {
                "method": "thread/resume",
                "request_id": None,
                "repo_identity": root.name,
                "boundary": "app_server_mux_sideband",
                "reason": reason,
                "timestamp": NOW,
            },
        }),
        encoding="utf-8",
    )


def test_protocol_alert_telemetry_empty_without_repo_root():
    telemetry = dashboard._protocol_alert_telemetry(None)
    assert telemetry == {
        "schema_id": "aiworkhub.mcp_control_plane.protocol_alert_telemetry.v1",
        "alert_count": 0,
        "latest_method": None,
        "latest_boundary": None,
        "latest_reason": None,
        "latest_timestamp": None,
    }


def test_protocol_alert_telemetry_empty_when_no_durable_record_yet(tmp_path):
    telemetry = dashboard._protocol_alert_telemetry(tmp_path)
    assert telemetry["alert_count"] == 0
    assert telemetry["latest_reason"] is None


def test_protocol_alert_telemetry_defaults_safely_on_malformed_record(tmp_path):
    alert_dir = tmp_path / ".aiworkhub" / "runtime"
    alert_dir.mkdir(parents=True)
    (alert_dir / "mcp_protocol_alerts.json").write_text("{not json", encoding="utf-8")

    telemetry = dashboard._protocol_alert_telemetry(tmp_path)

    assert telemetry["alert_count"] == 0
    assert telemetry["latest_reason"] is None


def test_protocol_alert_telemetry_reports_truthful_count_and_latest_reason(tmp_path):
    _write_protocol_alert_record(tmp_path, count=4, reason="invalid_params:empty_string")

    telemetry = dashboard._protocol_alert_telemetry(tmp_path)

    assert telemetry["alert_count"] == 4
    assert telemetry["latest_method"] == "thread/resume"
    assert telemetry["latest_boundary"] == "app_server_mux_sideband"
    assert telemetry["latest_reason"] == "invalid_params:empty_string"
    assert telemetry["latest_timestamp"] == NOW


def test_build_snapshot_includes_protocol_alert_telemetry_for_ready_repo(tmp_path):
    root = _init_canonical_repo(tmp_path, "protocol-alert-repo")
    provider = dashboard.DashboardProvider(repo_root=root)

    snapshot = dashboard.build_snapshot(provider)
    assert snapshot["protocol_alert_telemetry"]["alert_count"] == 0

    _write_protocol_alert_record(root, count=2, reason="invalid_params:non_object:list")

    snapshot = dashboard.build_snapshot(provider)
    telemetry = snapshot["protocol_alert_telemetry"]
    assert telemetry["alert_count"] == 2
    assert telemetry["latest_reason"] == "invalid_params:non_object:list"
    assert telemetry["latest_boundary"] == "app_server_mux_sideband"


def _rules_manifest_mapping() -> dict:
    from aiworkhub import development_rules as dr

    return {
        "schema": dr.SCHEMA_ID,
        "schema_version": dr.SCHEMA_VERSION,
        "languages": ["python"],
        "rules": [
            {
                "id": "forbidden_pattern_rule",
                "kind": "forbidden_pattern",
                "applicability": {},
                "forbid": ["eval_usage"],
                "payload": {"severity": "error", "rationale_id": "security_risk"},
            },
            {
                "id": "coding_convention_rule",
                "kind": "coding_convention",
                "applicability": {"paths": ["src/**/*.py"]},
                "payload": {"guideline_ids": ["naming_snake_case"], "severity": "warning"},
            },
        ],
    }


def _skill_mapping(**overrides: object) -> dict:
    data = {
        "identity": "commit-msg-check",
        "version": "1.0.0",
        "scope": "repository",
        "task_family": "commit",
        "path_or_symbol": "src/aiworkhub/skill_registry.py",
        "risk": "medium",
        "stage": "post-edit",
        "triggers": ["commit"],
        "confidence": 0.9,
    }
    data.update(overrides)
    return data


def _echo_recipe():
    from aiworkhub import tool_recipes as tr

    return tr.Recipe(id="echo-tool", version="1.0.0", argv=(tr.lit("echo"),))


class _FoundationProvider(FakeProvider):
    def __init__(self, **inputs: object) -> None:
        super().__init__()
        self._inputs = inputs

    def get_development_rules_projection_input(self):
        if "development_rules" not in self._inputs:
            raise AttributeError("development_rules")
        return self._inputs["development_rules"]

    def get_skills_projection_input(self):
        if "skills" not in self._inputs:
            raise AttributeError("skills")
        return self._inputs["skills"]

    def get_tool_recipes_projection_input(self):
        if "tool_recipes" not in self._inputs:
            raise AttributeError("tool_recipes")
        return self._inputs["tool_recipes"]


def test_fake_provider_snapshot_does_not_read_owner_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_root = (tmp_path / "dashboard-default").resolve()
    original_root_reader = core.repo_root
    root_reads: list[Path] = []

    def guarded_root_reader() -> Path:
        # Refuse before resolving or reading an inherited owner authority.
        for variable in ("AIWORKHUB_REPO_ROOT", "AIWORKHUB_REPO"):
            assert os.environ.get(variable) == str(expected_root), variable
        root = original_root_reader()
        assert root == expected_root
        root_reads.append(root)
        return root

    monkeypatch.setattr(core, "repo_root", guarded_root_reader)
    snapshot = dashboard.build_snapshot(FakeProvider())
    assert len(root_reads) >= 4
    for key in ("development_rules", "skills", "tool_recipes"):
        assert snapshot[key]["state"] == "not_wired"


def test_coding_foundation_default_snapshot_is_not_wired() -> None:
    snapshot = dashboard.build_snapshot(FakeProvider())
    for key in ("development_rules", "skills", "tool_recipes"):
        projection = snapshot[key]
        assert projection["state"] == "not_wired"
        assert projection["availability"] == "not_wired"
        assert "declared_rule_count" not in projection
        assert "registry_count" not in projection
        assert projection["ownership"] == "full"


def test_dashboard_provider_projects_repository_development_rules(tmp_path) -> None:
    manifest_path = tmp_path / ".aiworkhub" / "config" / "development_rules.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(json.dumps(_rules_manifest_mapping()), encoding="utf-8")

    provider = dashboard.DashboardProvider(repo_root=tmp_path)
    rules = dashboard._coding_foundation_projections(
        provider, ownership="full"
    )["development_rules"]
    assert rules["state"] == "measured"
    assert rules["availability"] == "available"
    assert rules["declared_rule_count"] == 2
    assert rules["resolved_rule_count"] == 1
    assert rules["violation_evidence_state"] == "no_sample"


def test_development_rules_full_projection_carries_bounded_rule_rows() -> None:
    provider = _FoundationProvider(
        development_rules={
            "manifest": _rules_manifest_mapping(),
            "resolve": {"language": "python"},
        }
    )
    rules = dashboard._coding_foundation_projections(provider, ownership="full")[
        "development_rules"
    ]
    assert rules["state"] == "measured"
    assert rules["rules_total"] == 2
    assert rules["rules_truncated"] is False
    assert rules["manifest_path"] == ".aiworkhub/config/development_rules.json"
    assert rules["languages"] == ["python"]
    rows = {row["id"]: row for row in rules["rules"]}
    assert set(rows) == {"forbidden_pattern_rule", "coding_convention_rule"}
    forbidden = rows["forbidden_pattern_rule"]
    assert forbidden["severity"] == "error"
    assert forbidden["kind"] == "forbidden_pattern"
    assert forbidden["title"]
    assert forbidden["applicable"] is True
    convention = rows["coding_convention_rule"]
    assert convention["severity"] == "warning"
    assert convention["paths"] == "src/**/*.py"
    assert convention["applicable"] is False
    # Violation evidence was never supplied: it is not measured, and the
    # projection must not say 0 violations in its place.
    assert rules["violation_evidence_state"] == "no_sample"
    assert "violation_count" not in rules
    assert rules["quality_checks"] == []


def test_development_rules_summary_projection_carries_no_rule_rows() -> None:
    provider = _FoundationProvider(
        development_rules={"manifest": _rules_manifest_mapping()}
    )
    rules = dashboard._coding_foundation_projections(provider, ownership="summary")[
        "development_rules"
    ]
    assert rules["state"] == "measured"
    assert rules["declared_rule_count"] == 2
    for key in (
        "rules",
        "rules_total",
        "rules_truncated",
        "languages",
        "quality_checks",
        "manifest_path",
    ):
        assert key not in rules


def _forbidden_pattern_rules(count: int) -> list[dict]:
    return [
        {
            "id": f"rule_{index:03d}",
            "kind": "forbidden_pattern",
            "applicability": {},
            "forbid": [f"pattern_{index:03d}"],
            "payload": {"severity": "error", "rationale_id": "security_risk"},
        }
        for index in range(count)
    ]


def test_development_rules_rows_are_bounded_with_exact_total() -> None:
    limit = dashboard._SKILL_RECORD_ROW_LIMIT
    manifest = _rules_manifest_mapping()
    manifest["rules"] = _forbidden_pattern_rules(limit + 3)
    rules = dashboard._coding_foundation_projections(
        _FoundationProvider(development_rules={"manifest": manifest}),
        ownership="full",
    )["development_rules"]
    assert rules["rules_total"] == limit + 3
    assert rules["declared_rule_count"] == limit + 3
    assert len(rules["rules"]) == limit
    assert rules["rules_truncated"] is True


def test_development_rules_window_lists_more_than_the_panel_bound() -> None:
    manifest = _rules_manifest_mapping()
    manifest["rules"] = _forbidden_pattern_rules(20)
    rules = dashboard._coding_foundation_projections(
        _FoundationProvider(development_rules={"manifest": manifest}),
        ownership="full",
    )["development_rules"]
    assert len(rules["rules"]) == 20
    assert rules["rules_total"] == 20
    assert rules["rules_truncated"] is False

    languages = [f"language_{index:02d}" for index in range(11)]
    manifest = _rules_manifest_mapping()
    manifest["languages"] = languages
    rules = dashboard._coding_foundation_projections(
        _FoundationProvider(development_rules={"manifest": manifest}),
        ownership="full",
    )["development_rules"]
    assert rules["languages"] == languages
    assert rules["languages_total"] == 11


def test_development_rules_absent_manifest_is_no_sample_with_reason(tmp_path) -> None:
    provider = dashboard.DashboardProvider(repo_root=tmp_path)
    for ownership in ("full", "summary"):
        rules = dashboard._coding_foundation_projections(
            provider, ownership=ownership
        )["development_rules"]
        assert rules["state"] == "no_sample"
        assert rules["reason"] == "manifest_absent"
        assert rules["manifest_path"] == ".aiworkhub/config/development_rules.json"
        assert "declared_rule_count" not in rules
        assert "rules" not in rules


def test_development_rules_plain_none_input_stays_unexplained_no_sample() -> None:
    rules = dashboard._coding_foundation_projections(
        _FoundationProvider(development_rules=None), ownership="full"
    )["development_rules"]
    assert rules["state"] == "no_sample"
    assert "reason" not in rules
    assert "manifest_path" not in rules


def test_coding_foundation_positive_measured_projections() -> None:
    provider = _FoundationProvider(
        development_rules={
            "manifest": _rules_manifest_mapping(),
            "resolve": {"language": "python"},
            "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
        },
        skills={
            "records": [
                _skill_mapping(),
                _skill_mapping(
                    identity="review-gate",
                    version="1.1.0",
                    lifecycle_state="active",
                ),
            ],
            "selections": [{"identity": "review-gate"}],
            "invocations": [{"identity": "review-gate", "result": "ok"}],
            "outcomes": [{"identity": "review-gate", "outcome": "accepted"}],
            "selection_denominator": 4,
            "invocation_denominator": 4,
            "outcome_denominator": 4,
        },
        tool_recipes={
            "recipes": [_echo_recipe()],
            "receipts": [
                {
                    "recipe_id": "echo-tool",
                    "version": "1.0.0",
                    "cache_eligible": False,
                    "context_bytes": 12,
                }
            ],
        },
    )

    snapshot = dashboard.build_snapshot(provider)
    rules = snapshot["development_rules"]
    assert rules["state"] == "measured"
    assert rules["availability"] == "available"
    assert rules["version"] == "1.0.0"
    assert isinstance(rules["digest_prefix"], str)
    assert len(rules["digest_prefix"]) == 12
    assert len(rules["digest_prefix"]) < 64
    assert rules["declared_rule_count"] == 2
    assert rules["resolved_rule_count"] == 1
    assert rules["violation_evidence_state"] == "measured"
    assert rules["violations"][0]["rule_id"] == "forbidden_pattern_rule"

    skills = snapshot["skills"]
    assert skills["state"] == "measured"
    assert skills["lifecycle"] == {"proposed": 1, "active": 1, "retired": 0}
    assert skills["selection"]["state"] == "measured"
    assert skills["selection"]["count"] == 1
    assert skills["selection"]["denominator"] == 4
    assert skills["invocation"]["state"] == "measured"
    assert skills["outcome"]["state"] == "measured"

    recipes = snapshot["tool_recipes"]
    assert recipes["state"] == "measured"
    assert recipes["registry_count"] == 1
    assert recipes["discovery_count"] == 1
    assert recipes["invocation"]["state"] == "measured"
    assert recipes["cache"]["state"] == "measured"
    assert recipes["cache"]["ineligible_count"] == 1
    assert recipes["context"]["state"] == "unknown"

def test_coding_foundation_malformed_inputs_are_invalid() -> None:
    provider = _FoundationProvider(
        development_rules={"manifest": {"schema": "nope"}},
        skills={"records": [{"identity": 1}]},
        tool_recipes={"recipes": ["not-a-recipe"]},
    )
    snapshot = dashboard.build_snapshot(provider)
    assert snapshot["development_rules"]["state"] == "invalid"
    assert "declared_rule_count" not in snapshot["development_rules"]
    assert snapshot["skills"]["state"] == "invalid"
    assert "lifecycle" not in snapshot["skills"]
    assert snapshot["tool_recipes"]["state"] == "invalid"
    assert "registry_count" not in snapshot["tool_recipes"]


def test_coding_foundation_unavailable_is_not_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dashboard, "_load_development_rules_api", lambda: None)
    monkeypatch.setattr(dashboard, "_load_skill_registry_api", lambda: None)
    monkeypatch.setattr(dashboard, "_load_tool_recipes_api", lambda: None)
    provider = _FoundationProvider(
        development_rules={"manifest": _rules_manifest_mapping()},
        skills={"records": [_skill_mapping()]},
        tool_recipes={"recipes": [_echo_recipe()]},
    )
    snapshot = dashboard.build_snapshot(provider)
    for key in ("development_rules", "skills", "tool_recipes"):
        assert snapshot[key]["state"] == "unavailable"
        assert snapshot[key]["availability"] == "unavailable"
        assert 0 not in snapshot[key].values()


def test_coding_foundation_no_sample_and_unknown_denominators() -> None:
    provider = _FoundationProvider(
        development_rules={"manifest": _rules_manifest_mapping(), "violations": "unknown"},
        skills={
            "records": [_skill_mapping()],
            "selections": "unknown",
            "invocation_denominator": "unknown",
        },
        tool_recipes={"recipes": [_echo_recipe()], "receipts": "unknown"},
    )
    snapshot = dashboard.build_snapshot(provider)
    assert snapshot["development_rules"]["state"] == "measured"
    assert snapshot["development_rules"]["violation_evidence_state"] == "unknown"
    assert "violation_count" not in snapshot["development_rules"]
    assert snapshot["skills"]["selection"]["state"] == "unknown"
    assert snapshot["skills"]["selection"]["denominator"] == "unknown"
    assert snapshot["skills"]["invocation"]["state"] == "no_sample"
    assert snapshot["skills"]["outcome"]["state"] == "no_sample"
    assert snapshot["tool_recipes"]["invocation"]["state"] == "unknown"
    assert snapshot["tool_recipes"]["cache"]["denominator"] == "unknown"
    assert snapshot["tool_recipes"]["context"]["state"] == "unknown"


def test_coding_foundation_partial_summary_does_not_erase_rich_evidence() -> None:
    full_provider = _FoundationProvider(
        development_rules={
            "manifest": _rules_manifest_mapping(),
            "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
        },
        skills={
            "records": [_skill_mapping()],
            "selections": [{"identity": "commit-msg-check"}],
            "selection_denominator": 3,
        },
        tool_recipes={
            "recipes": [_echo_recipe()],
            "receipts": [
                {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
            ],
        },
    )
    full = dashboard.build_snapshot(full_provider)
    assert full["development_rules"]["violations"]
    assert full["skills"]["selection"]["items"]
    assert full["tool_recipes"]["receipts"]

    summary_provider = _FoundationProvider(
        development_rules={"manifest": _rules_manifest_mapping()},
        skills={"records": [_skill_mapping()]},
        tool_recipes={"recipes": [_echo_recipe()]},
    )
    summary = dashboard.build_snapshot(summary_provider, summary_only=True)
    assert summary["development_rules"]["ownership"] == "summary"
    assert "violations" not in summary["development_rules"]
    assert "items" not in summary["skills"]["selection"]
    assert "receipts" not in summary["tool_recipes"]

    merged = dashboard.build_snapshot(
        summary_provider, summary_only=True, previous=full
    )
    assert merged["development_rules"]["ownership"] == "full"
    assert merged["development_rules"]["violations"][0]["rule_id"] == "forbidden_pattern_rule"
    assert merged["skills"]["selection"]["items"][0]["identity"] == "commit-msg-check"
    assert merged["tool_recipes"]["receipts"][0]["recipe_id"] == "echo-tool"
    assert merged["development_rules"]["violation_evidence_state"] == "measured"
    assert merged["development_rules"]["violation_count"] == 1
    assert merged["skills"]["selection"]["state"] == "measured"
    assert merged["skills"]["selection"]["count"] == 1
    assert merged["skills"]["selection"]["denominator"] == 3
    assert merged["tool_recipes"]["invocation"]["state"] == "measured"
    assert merged["tool_recipes"]["invocation"]["count"] == 1


def test_coding_foundation_summary_keeps_rules_state_with_violations() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
            }
        )
    )
    merged = dashboard.build_snapshot(
        _FoundationProvider(development_rules={"manifest": _rules_manifest_mapping()}),
        summary_only=True,
        previous=full,
    )
    rules = merged["development_rules"]
    assert rules["violations"]
    assert rules["violation_evidence_state"] == "measured"
    assert rules["violation_count"] == len(full["development_rules"]["violations"])
    assert rules["violation_evidence_state"] not in {"no_sample", "unknown", "invalid"}


def test_coding_foundation_summary_keeps_skills_state_with_items() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            }
        )
    )
    merged = dashboard.build_snapshot(
        _FoundationProvider(skills={"records": [_skill_mapping()]}),
        summary_only=True,
        previous=full,
    )
    selection = merged["skills"]["selection"]
    assert selection["items"]
    assert selection["state"] == "measured"
    assert selection["count"] == 1
    assert selection["denominator"] == 3
    assert selection["state"] not in {"no_sample", "unknown", "invalid"}


def test_coding_foundation_summary_keeps_recipes_state_with_receipts() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            }
        )
    )
    merged = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [_echo_recipe()]}),
        summary_only=True,
        previous=full,
    )
    recipes = merged["tool_recipes"]
    assert recipes["receipts"]
    assert recipes["invocation"]["state"] == "measured"
    assert recipes["invocation"]["count"] == 1
    assert recipes["invocation"]["state"] not in {"no_sample", "unknown", "invalid"}
    assert recipes["invocation"]["items"]


def test_coding_foundation_oversized_and_secret_fields_are_bounded() -> None:
    secret_digest = "ab" * 32
    oversized = [
        {
            "rule_id": f"rule-{index}",
            "token": "secret=super-secret-value",
            "path": "/home/owner/hidden/file.py",
            "digest": secret_digest,
        }
        for index in range(20)
    ]
    provider = _FoundationProvider(
        development_rules={
            "manifest": _rules_manifest_mapping(),
            "violations": oversized,
        },
        skills={
            "records": [_skill_mapping()],
            "selections": oversized,
            "selection_denominator": True,
        },
        tool_recipes={
            "recipes": [_echo_recipe()],
            "receipts": oversized,
        },
    )
    snapshot = dashboard.build_snapshot(provider)
    rules = snapshot["development_rules"]
    assert rules["violations_truncated"] is True
    assert len(rules["violations"]) == dashboard._PROJECTION_LIST_LIMIT
    assert rules["returned_count"] == dashboard._PROJECTION_LIST_LIMIT
    assert rules["violation_count"] == "unknown"
    leaked = json.dumps(snapshot)
    assert "super-secret-value" not in leaked
    assert "/home/owner/hidden/file.py" not in leaked
    assert secret_digest not in leaked
    selection = snapshot["skills"]["selection"]
    assert selection["denominator"] == "unknown"
    assert selection["truncated"] is True
    assert selection["returned_count"] == dashboard._PROJECTION_LIST_LIMIT
    assert selection["count"] == "unknown"
    recipes = snapshot["tool_recipes"]
    assert recipes["receipts_truncated"] is True
    assert recipes["invocation"]["returned_count"] == dashboard._PROJECTION_LIST_LIMIT
    assert recipes["invocation"]["count"] == "unknown"

    mixed = list(oversized)
    mixed[0] = "not-a-row"
    unknown_snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": mixed,
            },
            skills={
                "records": [_skill_mapping()],
                "selections": mixed,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": mixed,
            },
        )
    )
    assert unknown_snapshot["development_rules"]["violation_count"] == "unknown"
    assert unknown_snapshot["development_rules"]["returned_count"] == 7
    assert unknown_snapshot["skills"]["selection"]["count"] == "unknown"
    assert unknown_snapshot["skills"]["selection"]["returned_count"] == 7
    assert unknown_snapshot["tool_recipes"]["invocation"]["count"] == "unknown"
    assert unknown_snapshot["tool_recipes"]["invocation"]["returned_count"] == 7


def test_coding_foundation_structured_credential_fields_redacted() -> None:
    plaintext = {
        "token": "structured-token-secret-xyz",
        "access_token": "structured-access-token-xyz",
        "apiKey": "structured-camel-apikey-xyz",
        "api_key": "structured-snake-apikey-xyz",
        "authorization": "plain-authorization-header-xyz",
        "password": "structured-password-secret-xyz",
        "secret": "structured-secret-value-xyz",
        "credential": "structured-credential-value-xyz",
        "note": "Authorization: Bearer inline-bearer-secret-xyz",
        "rule_id": "keep-rule-id",
        "identity": "keep-identity",
        "version": "1.2.3",
    }
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [plaintext],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [plaintext],
                "invocations": [plaintext],
                "outcomes": [plaintext],
                "selection_denominator": True,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [plaintext],
            },
        )
    )
    leaked = json.dumps(snapshot)
    for secret in (
        "structured-token-secret-xyz",
        "structured-access-token-xyz",
        "structured-camel-apikey-xyz",
        "structured-snake-apikey-xyz",
        "plain-authorization-header-xyz",
        "structured-password-secret-xyz",
        "structured-secret-value-xyz",
        "structured-credential-value-xyz",
        "inline-bearer-secret-xyz",
        "Bearer inline-bearer-secret-xyz",
    ):
        assert secret not in leaked
    rules_item = snapshot["development_rules"]["violations"][0]
    skills_item = snapshot["skills"]["selection"]["items"][0]
    recipes_item = snapshot["tool_recipes"]["receipts"][0]
    for item in (rules_item, skills_item, recipes_item):
        assert item["token"] == dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
        assert item["api_key"] == dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
        assert item["authorization"] == dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
        assert item["password"] == dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
        assert item["rule_id"] == "keep-rule-id"
        assert item["identity"] == "keep-identity"
        assert item["version"] == "1.2.3"


def test_coding_foundation_access_key_fields_redacted_from_serialized_snapshot() -> None:
    plaintext = {
        "secret_access_key": "structured-secret-access-key-xyz",
        "aws_secret_access_key": "structured-aws-secret-access-key-xyz",
        "access_key": "structured-access-key-xyz",
        "s3_access_key": "structured-s3-access-key-xyz",
        "rule_id": "keep-rule-id",
        "identity": "keep-identity",
        "cache_key": "keep-cache-key",
        "access_id": "keep-access-id",
    }
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [plaintext],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [plaintext],
                "invocations": [plaintext],
                "outcomes": [plaintext],
                "selection_denominator": True,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [plaintext],
            },
        )
    )
    leaked = json.dumps(snapshot)
    for secret in (
        "structured-secret-access-key-xyz",
        "structured-aws-secret-access-key-xyz",
        "structured-access-key-xyz",
        "structured-s3-access-key-xyz",
    ):
        assert secret not in leaked
    rules_item = snapshot["development_rules"]["violations"][0]
    skills_item = snapshot["skills"]["selection"]["items"][0]
    recipes_item = snapshot["tool_recipes"]["receipts"][0]
    marker = dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
    for item in (rules_item, skills_item, recipes_item):
        assert item["secret_access_key"] == marker
        assert item["aws_secret_access_key"] == marker
        assert item["access_key"] == marker
        assert item["s3_access_key"] == marker
        assert item["rule_id"] == "keep-rule-id"
        assert item["identity"] == "keep-identity"
        assert item["cache_key"] == "keep-cache-key"
        assert item["access_id"] == "keep-access-id"


def test_coding_foundation_compound_assignment_secrets_redacted_from_serialized_snapshot() -> None:
    secrets = (
        ("private_key", "compound-private-key-xyz"),
        ("client_secret", "compound-client-secret-xyz"),
        ("id_token", "compound-id-token-xyz"),
        ("refresh_token", "compound-refresh-token-xyz"),
        ("aws_secret_access_key", "compound-aws-secret-access-key-xyz"),
    )
    rows = [
        {
            "note": f"{name}={value}",
            "message": f"{name}:{value}",
            "rule_id": "keep-rule-id",
        }
        for name, value in secrets
    ]
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": rows,
            },
            skills={
                "records": [_skill_mapping()],
                "selections": rows,
                "invocations": rows,
                "outcomes": rows,
                "selection_denominator": True,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": rows,
            },
        )
    )
    leaked = json.dumps(snapshot)
    for _name, value in secrets:
        assert value not in leaked
    rules_items = snapshot["development_rules"]["violations"]
    skills_items = snapshot["skills"]["selection"]["items"]
    recipes_items = snapshot["tool_recipes"]["receipts"]
    for items in (rules_items, skills_items, recipes_items):
        assert len(items) == len(secrets)
        for item, (name, _value) in zip(items, secrets, strict=True):
            assert item["note"] == f"{name}=<redacted>"
            assert item["message"] == f"{name}:<redacted>"
            assert item["rule_id"] == "keep-rule-id"


def test_coding_foundation_labeled_and_0x_digest_fields_are_prefixed() -> None:
    hex64 = "ab" * 32
    labeled = f"sha256:{hex64}"
    hex_0x = f"0x{hex64}"
    plaintext = {
        "digest": labeled,
        "sha256": hex_0x,
        "recipe_digest": labeled,
        "hash": labeled,
        "rule_id": "keep-rule-id",
    }
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [plaintext],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [plaintext],
                "selection_denominator": True,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [plaintext],
            },
        )
    )
    leaked = json.dumps(snapshot)
    assert labeled not in leaked
    assert hex_0x not in leaked
    assert hex64 not in leaked
    assert f'"hash": "{labeled}"' not in leaked
    assert f'"hash": "{hex_0x}"' not in leaked
    assert f'"hash": "{hex64}"' not in leaked
    rules_item = snapshot["development_rules"]["violations"][0]
    skills_item = snapshot["skills"]["selection"]["items"][0]
    recipes_item = snapshot["tool_recipes"]["receipts"][0]
    expected_labeled = dashboard._digest_prefix(labeled)
    expected_0x = dashboard._digest_prefix(hex_0x)
    assert expected_labeled is not None
    assert expected_0x is not None
    assert len(expected_labeled) <= dashboard._DIGEST_PREFIX_LEN
    assert len(expected_0x) <= dashboard._DIGEST_PREFIX_LEN
    assert dashboard._projection_string(labeled) == expected_labeled
    assert dashboard._projection_string(hex_0x) == expected_0x
    assert dashboard._projection_string("keep-rule-id") == "keep-rule-id"
    for item in (rules_item, skills_item, recipes_item):
        assert item["digest"] == expected_labeled
        assert item["sha256"] == expected_0x
        assert item["recipe_digest"] == expected_labeled
        assert item["hash"] == expected_labeled
        assert item["rule_id"] == "keep-rule-id"
        assert hex64 not in item["digest"]
        assert hex64 not in item["sha256"]
        assert hex64 not in item["recipe_digest"]
        assert hex64 not in item["hash"]
        assert labeled not in item["hash"]
        assert hex_0x not in item["hash"]

def test_coding_foundation_summary_zero_or_different_counts_keep_prior_governing() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            },
        )
    )
    zero = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={"manifest": _rules_manifest_mapping(), "violations": []},
            skills={"records": [_skill_mapping()], "selections": []},
            tool_recipes={"recipes": [_echo_recipe()], "receipts": []},
        ),
        summary_only=True,
        previous=full,
    )
    assert zero["development_rules"]["violations"][0]["rule_id"] == "forbidden_pattern_rule"
    assert zero["development_rules"]["violation_count"] == 1
    assert zero["development_rules"]["violation_evidence_state"] == "measured"
    assert zero["skills"]["selection"]["items"][0]["identity"] == "commit-msg-check"
    assert zero["skills"]["selection"]["count"] == 1
    assert zero["skills"]["selection"]["denominator"] == 3
    assert zero["tool_recipes"]["receipts"][0]["recipe_id"] == "echo-tool"
    assert zero["tool_recipes"]["invocation"]["count"] == 1
    assert zero["tool_recipes"]["invocation"]["state"] == "measured"

    different = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [
                    {"rule_id": "a", "result": "fail"},
                    {"rule_id": "b", "result": "fail"},
                ],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "a"}, {"identity": "b"}],
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "a", "cache_eligible": True, "context_bytes": 1},
                    {"recipe_id": "b", "cache_eligible": False, "context_bytes": 2},
                ],
            },
        ),
        summary_only=True,
        previous=full,
    )
    assert different["development_rules"]["violation_count"] == 1
    assert len(different["development_rules"]["violations"]) == 1
    assert different["skills"]["selection"]["count"] == 1
    assert len(different["skills"]["selection"]["items"]) == 1
    assert different["tool_recipes"]["invocation"]["count"] == 1
    assert len(different["tool_recipes"]["receipts"]) == 1


def test_coding_foundation_summary_unavailable_or_no_sample_keeps_prior_governing() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            },
        )
    )
    for key, rich_path in (
        ("development_rules", ("violations",)),
        ("skills", ("selection", "items")),
        ("tool_recipes", ("receipts",)),
    ):
        prior = full[key]
        assert prior["state"] == "measured"
        assert dashboard._mapping_has_rich_evidence(prior), sorted(prior)
        assert "state" in dashboard._TOP_LEVEL_EVIDENCE_GOVERNING_KEYS
        assert dashboard._should_preserve_governing("state", prior)
        for state in ("unavailable", "no_sample"):
            current = {
                "schema_id": prior["schema_id"],
                "state": state,
                "ownership": "summary",
                "availability": state,
            }
            merged = dashboard._merge_coding_foundation_projection(prior, current)
            assert merged["state"] == "measured"
            assert merged["availability"] == "available"
            assert merged["ownership"] == "full"
            cursor: object = merged
            for part in rich_path:
                assert isinstance(cursor, dict)
                cursor = cursor[part]
            assert cursor


def test_coding_foundation_summary_keeps_measured_semantic_edit_coverage() -> None:
    measured = dashboard._semantic_edit_coverage_projection(
        {
            "schema_id": "aiworkhub.semantic_edit_coverage.kpi.v1",
            "bounded_runs": 2,
            "measured_runs": 1,
            "unmeasured_runs": 1,
        },
        ownership="full",
    )
    assert measured["state"] == "measured"
    assert dashboard._mapping_has_rich_evidence(measured) is False
    full = dashboard.build_snapshot(_FoundationProvider())
    full["semantic_edit_coverage"] = measured
    summary = dashboard.build_snapshot(
        _FoundationProvider(), summary_only=True, previous=full
    )
    coverage = summary["semantic_edit_coverage"]
    assert coverage["state"] == "measured"
    assert coverage["ownership"] == "full"
    assert coverage["measured_runs"] == 1
    assert coverage["bounded_runs"] == 2
    assert coverage["unmeasured_runs"] == 1


def test_coding_foundation_projection_items_bound_inspection_and_invalid_rows() -> None:
    class _InspectedList(list):
        def __init__(self, rows: list) -> None:
            super().__init__(rows)
            self.inspected = 0

        def __iter__(self):
            for row in list.__iter__(self):
                self.inspected += 1
                yield row

    huge = _InspectedList([{"rule_id": f"rule-{index}"} for index in range(10_000)])
    items, truncated, total = dashboard._bounded_projection_items(huge)
    assert truncated is True
    assert len(items) == dashboard._PROJECTION_LIST_LIMIT
    assert total == "unknown"
    assert huge.inspected <= dashboard._PROJECTION_LIST_LIMIT

    empty_ok = [{}, {"rule_id": "ok"}, "nope"]
    items, truncated, total = dashboard._bounded_projection_items(empty_ok)
    assert items == [{"rule_id": "ok"}]
    assert truncated is False
    assert total == "unknown"

    empty, empty_truncated, empty_total = dashboard._bounded_projection_items([])
    assert empty == []
    assert empty_truncated is False
    assert empty_total == 0

    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": _InspectedList(
                    [{"rule_id": f"rule-{index}"} for index in range(10_000)]
                ),
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [{}, {"identity": "ok"}],
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [{}, {"recipe_id": "echo-tool"}],
            },
        )
    )
    assert snapshot["development_rules"]["violation_count"] == "unknown"
    assert snapshot["skills"]["selection"]["count"] == "unknown"
    assert snapshot["tool_recipes"]["invocation"]["count"] == "unknown"
    assert snapshot["development_rules"]["violations"]
    assert snapshot["skills"]["selection"]["items"] == [{"identity": "ok"}]
    assert snapshot["tool_recipes"]["receipts"] == [{"recipe_id": "echo-tool"}]


def test_cross_sibling_summary_full_evidence_merge_regression() -> None:
    full_selection = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            }
        )
    )
    assert full_selection["skills"]["selection"]["items"]
    assert full_selection["skills"]["invocation"]["state"] == "no_sample"
    invocation_summary = _FoundationProvider(
        skills={
            "records": [_skill_mapping()],
            "invocations": [{"identity": "review-gate", "result": "ok"}],
            "invocation_denominator": 5,
        }
    )
    current_invocation = dashboard.build_snapshot(
        invocation_summary, summary_only=True
    )
    assert current_invocation["skills"]["invocation"]["state"] == "measured"
    assert current_invocation["skills"]["invocation"]["denominator"] == 5
    merged = dashboard.build_snapshot(
        invocation_summary, summary_only=True, previous=full_selection
    )
    assert merged["skills"]["selection"]["items"][0]["identity"] == "commit-msg-check"
    assert merged["skills"]["selection"]["state"] == "measured"
    assert merged["skills"]["selection"]["count"] == 1
    assert merged["skills"]["selection"]["denominator"] == 3
    assert merged["skills"]["invocation"]["state"] == "measured"
    assert merged["skills"]["invocation"]["count"] == 1
    assert merged["skills"]["invocation"]["denominator"] == 5
    assert "items" not in merged["skills"]["invocation"]

    full_invocation = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "invocations": [{"identity": "review-gate", "result": "ok"}],
                "invocation_denominator": 4,
            }
        )
    )
    selection_summary = _FoundationProvider(
        skills={
            "records": [_skill_mapping()],
            "selections": [{"identity": "commit-msg-check"}],
            "selection_denominator": 5,
        }
    )
    merged = dashboard.build_snapshot(
        selection_summary, summary_only=True, previous=full_invocation
    )
    assert merged["skills"]["invocation"]["items"][0]["identity"] == "review-gate"
    assert merged["skills"]["invocation"]["state"] == "measured"
    assert merged["skills"]["invocation"]["denominator"] == 4
    assert merged["skills"]["selection"]["state"] == "measured"
    assert merged["skills"]["selection"]["count"] == 1
    assert merged["skills"]["selection"]["denominator"] == 5

    full_outcome = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "outcomes": [{"identity": "review-gate", "outcome": "accepted"}],
                "outcome_denominator": 2,
            }
        )
    )
    merged = dashboard.build_snapshot(
        invocation_summary, summary_only=True, previous=full_outcome
    )
    assert merged["skills"]["outcome"]["items"][0]["identity"] == "review-gate"
    assert merged["skills"]["outcome"]["state"] == "measured"
    assert merged["skills"]["outcome"]["denominator"] == 2
    assert merged["skills"]["invocation"]["state"] == "measured"
    assert merged["skills"]["invocation"]["denominator"] == 5
    merged = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "outcomes": [{"identity": "review-gate", "outcome": "accepted"}],
                "outcome_denominator": 5,
            }
        ),
        summary_only=True,
        previous=full_selection,
    )
    assert merged["skills"]["selection"]["items"][0]["identity"] == "commit-msg-check"
    assert merged["skills"]["selection"]["denominator"] == 3
    assert merged["skills"]["outcome"]["state"] == "measured"
    assert merged["skills"]["outcome"]["denominator"] == 5

    prior_recipes = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "full",
        "receipts": [{"recipe_id": "echo-tool"}],
        "invocation": {
            "state": "measured",
            "count": 1,
            "items": [{"recipe_id": "echo-tool"}],
        },
        "cache": {"state": "no_sample"},
        "context": {"state": "no_sample"},
    }
    current_recipes = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "summary",
        "invocation": {"state": "no_sample"},
        "cache": {"state": "measured", "eligible_count": 1, "ineligible_count": 0},
        "context": {"state": "measured", "receipt_count": 1},
    }
    merged_recipes = dashboard._merge_coding_foundation_projection(
        prior_recipes, current_recipes
    )
    assert merged_recipes["receipts"] == [{"recipe_id": "echo-tool"}]
    assert merged_recipes["invocation"]["state"] == "measured"
    assert merged_recipes["invocation"]["count"] == 1
    assert merged_recipes["invocation"]["items"] == [{"recipe_id": "echo-tool"}]
    assert merged_recipes["cache"] == {
        "state": "measured",
        "eligible_count": 1,
        "ineligible_count": 0,
    }
    assert merged_recipes["context"] == {"state": "measured", "receipt_count": 1}

    prior_cache_only = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "full",
        "receipts": [{"recipe_id": "echo-tool"}],
        "invocation": {"state": "no_sample"},
        "cache": {"state": "measured", "eligible_count": 1, "ineligible_count": 0},
        "context": {"state": "no_sample"},
    }
    current_invocation_only = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "summary",
        "invocation": {"state": "measured", "count": 1, "denominator": 5},
    }
    merged_recipes = dashboard._merge_coding_foundation_projection(
        prior_cache_only, current_invocation_only
    )
    assert merged_recipes["receipts"] == [{"recipe_id": "echo-tool"}]
    assert merged_recipes["invocation"] == {
        "state": "measured",
        "count": 1,
        "denominator": 5,
    }
    assert merged_recipes["cache"] == {
        "state": "measured",
        "eligible_count": 1,
        "ineligible_count": 0,
    }


def test_coding_foundation_default_provider_is_wired_no_sample(tmp_path: Path) -> None:
    root = _init_canonical_repo(tmp_path)
    provider = dashboard.DashboardProvider(repo_root=root)
    assert provider.get_development_rules_projection_input() is None
    skills = provider.get_skills_projection_input()
    assert len(list(skills)) == 0
    recipes = provider.get_tool_recipes_projection_input()
    # Init Repo seeds the universal recipe catalogue on purpose (NF-2026-02873).
    # The registry must be exactly what initialization seeds from -- the same
    # ``_universal_and_library`` plan, which for a fresh repository without a
    # tools/ library is the universal entries -- and no run exists, so the
    # ``receipts`` key is absent rather than an empty list claiming a zero.
    from aiworkhub import manager_recipe_tools

    seeded, _eligible, _library, _refused = manager_recipe_tools._universal_and_library(root)
    seeded_ids = sorted(recipe.id for recipe in seeded)
    assert seeded_ids, "Init Repo must seed a non-empty universal catalogue"
    assert sorted(recipe.id for recipe in recipes["registry"]) == seeded_ids
    assert "receipts" not in recipes
    snapshot = dashboard.build_snapshot(provider)
    for key in ("development_rules", "skills"):
        projection = snapshot[key]
        assert projection["state"] == "no_sample"
        assert projection["availability"] == "no_sample"
        assert projection["state"] != "not_wired"
    # tool_recipes: the seeded catalogue is a measured registry in which every
    # recipe is unused (no receipts, no run), so the run-derived invocation and
    # context evidence stays no_sample while the registry itself is measured.
    recipes_projection = snapshot["tool_recipes"]
    assert recipes_projection["state"] == "measured"
    assert recipes_projection["state"] != "not_wired"
    assert recipes_projection["invocation"]["state"] == "no_sample"
    assert recipes_projection["context"]["state"] == "no_sample"
    assert recipes["usage_totals"]["used_count"] == 0
    assert recipes["usage_totals"]["registered_count"] == len(seeded_ids)


def test_coding_foundation_projects_real_invocation_receipt_and_cache_decision() -> None:
    from aiworkhub import tool_recipes as tr

    recipe = _echo_recipe()
    receipt = tr.build_receipt(tr.validate_invocation(recipe, {}))
    decision = tr.cache_eligibility(recipe)
    assert isinstance(receipt, tr.InvocationReceipt)
    assert isinstance(decision, tr.CacheDecision)
    assert decision.eligible is False
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [recipe], "receipts": [receipt]})
    )
    recipes = snapshot["tool_recipes"]
    assert recipes["invocation"]["state"] == "measured"
    assert recipes["invocation"]["count"] == 1
    assert recipes["receipts"][0]["recipe_id"] == "echo-tool"
    assert isinstance(recipes["receipts"][0].get("digest_prefix"), str)
    assert recipes["cache"]["state"] == "measured"
    assert recipes["cache"]["eligible_count"] == 0
    assert recipes["cache"]["ineligible_count"] == 1
    assert recipes["context"]["state"] == "unknown"
    assert "receipt_count" not in recipes["context"]


def test_coding_foundation_invalid_only_receipts_stay_unknown() -> None:
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            tool_recipes={"recipes": [_echo_recipe()], "receipts": [{}, ""]}
        )
    )
    recipes = snapshot["tool_recipes"]
    assert recipes["invocation"]["count"] == "unknown"
    assert recipes["cache"]["state"] == "unknown"
    assert recipes["context"]["state"] == "unknown"
    assert "eligible_count" not in recipes["cache"]
    assert "ineligible_count" not in recipes["cache"]
    assert "receipt_count" not in recipes["context"]


def test_coding_foundation_exact_empty_receipts_are_measured_zero() -> None:
    empty = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [_echo_recipe()], "receipts": []})
    )
    recipes = empty["tool_recipes"]
    assert recipes["invocation"]["state"] == "measured"
    assert recipes["invocation"]["count"] == 0
    assert recipes["cache"] == {
        "state": "measured",
        "eligible_count": 0,
        "ineligible_count": 0,
    }
    assert recipes["context"] == {"state": "measured", "receipt_count": 0}
    missing = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [_echo_recipe()]})
    )
    assert missing["tool_recipes"]["invocation"]["state"] == "no_sample"
    assert missing["tool_recipes"]["cache"]["state"] == "no_sample"
    assert missing["tool_recipes"]["context"]["state"] == "no_sample"


def test_coding_foundation_full_to_summary_keeps_nested_cache_context_coherent() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            }
        )
    )
    assert full["tool_recipes"]["cache"]["state"] == "measured"
    assert full["tool_recipes"]["cache"]["eligible_count"] == 0
    assert full["tool_recipes"]["cache"]["ineligible_count"] == 1
    assert full["tool_recipes"]["context"]["state"] == "unknown"
    assert full["tool_recipes"]["receipts"]
    summary = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [_echo_recipe()]}),
        summary_only=True,
    )
    assert summary["tool_recipes"]["cache"]["state"] == "no_sample"
    assert summary["tool_recipes"]["context"]["state"] == "no_sample"
    assert "receipts" not in summary["tool_recipes"]
    merged = dashboard.build_snapshot(
        _FoundationProvider(tool_recipes={"recipes": [_echo_recipe()]}),
        summary_only=True,
        previous=full,
    )
    recipes = merged["tool_recipes"]
    assert recipes["receipts"][0]["recipe_id"] == "echo-tool"
    assert recipes["cache"] == {
        "state": "measured",
        "eligible_count": 0,
        "ineligible_count": 1,
    }
    assert recipes["context"]["state"] == "unknown"
    assert "eligible_count" not in recipes["context"]
    prior_unit = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "full",
        "receipts": [{"recipe_id": "echo-tool"}],
        "invocation": {
            "state": "measured",
            "count": 1,
            "items": [{"recipe_id": "echo-tool"}],
        },
        "cache": {"state": "measured", "eligible_count": 1, "ineligible_count": 0},
        "context": {"state": "unknown", "denominator": "unknown"},
    }
    current_unit = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "summary",
        "invocation": {"state": "no_sample"},
        "cache": {"state": "no_sample"},
        "context": {"state": "no_sample"},
    }
    merged_unit = dashboard._merge_coding_foundation_projection(prior_unit, current_unit)
    assert merged_unit["receipts"] == [{"recipe_id": "echo-tool"}]
    assert merged_unit["cache"] == {
        "state": "measured",
        "eligible_count": 1,
        "ineligible_count": 0,
    }
    assert merged_unit["context"] == {"state": "unknown", "denominator": "unknown"}
    assert merged_unit["invocation"]["state"] == "measured"


def test_coding_foundation_full_to_summary_empty_receipts_stay_atomic() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            }
        )
    )
    prior = full["tool_recipes"]
    assert prior["receipts"]
    assert prior["invocation"]["state"] == "measured"
    assert prior["invocation"]["count"] == 1
    assert prior["cache"] == {
        "state": "measured",
        "eligible_count": 0,
        "ineligible_count": 1,
    }
    assert prior["context"]["state"] == "unknown"
    empty_summary_provider = _FoundationProvider(
        tool_recipes={"recipes": [_echo_recipe()], "receipts": []}
    )
    summary = dashboard.build_snapshot(empty_summary_provider, summary_only=True)
    assert "receipts" not in summary["tool_recipes"]
    assert summary["tool_recipes"]["invocation"] == {
        "state": "measured",
        "count": 0,
        "returned_count": 0,
    }
    assert summary["tool_recipes"]["cache"] == {
        "state": "measured",
        "eligible_count": 0,
        "ineligible_count": 0,
    }
    assert summary["tool_recipes"]["context"] == {"state": "measured", "receipt_count": 0}
    merged = dashboard.build_snapshot(
        empty_summary_provider, summary_only=True, previous=full
    )
    recipes = merged["tool_recipes"]
    assert recipes["receipts"][0]["recipe_id"] == "echo-tool"
    assert recipes["invocation"]["state"] == prior["invocation"]["state"]
    assert recipes["invocation"]["count"] == prior["invocation"]["count"]
    assert recipes["cache"] == prior["cache"]
    assert recipes["context"] == prior["context"]
    assert recipes["invocation"]["count"] == len(recipes["receipts"])
    current_empty = {
        "schema_id": dashboard._PROJECTION_SCHEMA_IDS["tool_recipes"],
        "state": "measured",
        "availability": "available",
        "ownership": "summary",
        "receipts": [],
        "invocation": {"state": "measured", "count": 0},
        "cache": {"state": "measured", "eligible_count": 0, "ineligible_count": 0},
        "context": {"state": "measured", "receipt_count": 0},
    }
    replaced = dashboard._merge_coding_foundation_projection(prior, current_empty)
    assert "receipts" not in replaced
    assert replaced["invocation"] == {"state": "measured", "count": 0}
    assert replaced["cache"] == {
        "state": "measured",
        "eligible_count": 0,
        "ineligible_count": 0,
    }
    assert replaced["context"] == {"state": "measured", "receipt_count": 0}


def test_coding_foundation_resolve_uses_raw_hex_and_long_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hex_path = "0123456789abcdef0123456789abcdef"
    long_path = "src/" + ("seg" * 40) + "/module.py"
    assert len(hex_path) == 32
    assert all(character in "0123456789abcdef" for character in hex_path)
    assert len(long_path) > 120
    assert dashboard._projection_string(hex_path, 120) != hex_path
    assert dashboard._projection_string(long_path, 120) != long_path
    real = dashboard._load_development_rules_api()
    assert real is not None

    class _Resolved:
        def __init__(self, count: int) -> None:
            self.rules = (None,) * count

    class _Api:
        parse_manifest = staticmethod(real.parse_manifest)
        canonical_digest = staticmethod(real.canonical_digest)

        @staticmethod
        def resolve(manifest, **kwargs):  # noqa: ANN001, ARG004
            path = kwargs.get("path")
            if path == hex_path:
                return _Resolved(1)
            if path == long_path:
                return _Resolved(2)
            return _Resolved(0)

    monkeypatch.setattr(dashboard, "_load_development_rules_api", lambda: _Api)
    hex_snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "resolve": {"path": hex_path},
            }
        )
    )
    assert hex_snapshot["development_rules"]["resolved_rule_count"] == 1
    long_snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "resolve": {"path": long_path},
            }
        )
    )
    assert long_snapshot["development_rules"]["resolved_rule_count"] == 2


class _InspectedPrimary(list):
    def __init__(self, rows: list) -> None:
        super().__init__(rows)
        self.inspected = 0

    def __iter__(self):
        for row in list.__iter__(self):
            self.inspected += 1
            yield row


def test_coding_foundation_primary_skills_and_recipes_cap_inspection() -> None:
    from aiworkhub import tool_recipes as tr

    skill_rows = _InspectedPrimary(
        [
            _skill_mapping(identity=f"skill-{index}", version="1.0.0")
            for index in range(20)
        ]
    )
    recipe_rows = _InspectedPrimary(
        [
            tr.Recipe(id=f"echo-{index}", version="1.0.0", argv=(tr.lit("echo"),))
            for index in range(20)
        ]
    )
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            skills={"records": skill_rows},
            tool_recipes={"recipes": recipe_rows},
        )
    )
    skills = snapshot["skills"]
    assert skills["state"] == "measured"
    assert skills["truncated"] is True
    assert skills["returned_count"] == dashboard._PROJECTION_LIST_LIMIT
    # NF-2026-00668: the bound is on the ITEMS, not on the count. These rows
    # know their own length, so the panel says 20 while returning 8 -- it used
    # to say "unknown" about a number it had already been handed.
    assert skills["count"] == 20
    assert skill_rows.inspected <= dashboard._PROJECTION_LIST_LIMIT
    recipes = snapshot["tool_recipes"]
    assert recipes["state"] == "measured"
    assert recipes["truncated"] is True
    assert recipes["returned_count"] == dashboard._PROJECTION_LIST_LIMIT
    assert recipes["count"] == 20
    assert recipes["registry_count"] == 20
    # And the count costs nothing: a trusted length is decisive on its own, so
    # this path still never reads an element past the bound.
    assert recipe_rows.inspected <= dashboard._PROJECTION_LIST_LIMIT


def test_coding_foundation_empty_skill_registry_keeps_measured_nested_evidence() -> None:
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [],
                "selections": [{"identity": "commit-msg-check"}],
                "invocations": [{"identity": "commit-msg-check", "result": "ok"}],
                "outcomes": [{"identity": "commit-msg-check", "outcome": "accepted"}],
                "selection_denominator": 3,
            }
        )
    )
    skills = snapshot["skills"]
    assert skills["state"] == "measured"
    assert skills["availability"] == "available"
    assert skills["state"] != "no_sample"
    assert skills["selection"]["state"] == "measured"
    assert skills["invocation"]["state"] == "measured"
    assert skills["outcome"]["state"] == "measured"
    assert skills["selection"]["count"] == 1
    assert "lifecycle" not in skills


def test_coding_foundation_cache_eligible_echo_matches_recomputed_section() -> None:
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            }
        )
    )
    recipes = snapshot["tool_recipes"]
    assert recipes["cache"]["state"] == "measured"
    assert recipes["cache"]["eligible_count"] == 0
    assert recipes["cache"]["ineligible_count"] == 1
    echoed = [item.get("cache_eligible") for item in recipes["receipts"]]
    assert True not in echoed
    assert echoed == [False]
    assert recipes["cache"]["eligible_count"] == sum(1 for flag in echoed if flag is True)
    assert recipes["cache"]["ineligible_count"] == sum(
        1 for flag in echoed if flag is False
    )


class _NotReadyReadiness:
    ready = False
    reason = "uninitialized"
    repo_id = "not-ready"


class _NotReadyProvider(_FoundationProvider):
    def get_storage_readiness(self) -> _NotReadyReadiness:
        return _NotReadyReadiness()


def test_coding_foundation_measured_full_survives_storage_not_ready() -> None:
    full = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [{"rule_id": "forbidden_pattern_rule", "result": "fail"}],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            },
        )
    )
    assert full["development_rules"]["violations"]
    assert full["skills"]["selection"]["items"]
    assert full["tool_recipes"]["receipts"]
    assert hasattr(_NotReadyProvider(), "get_development_rules_projection_input")
    assert hasattr(_NotReadyProvider(), "get_skills_projection_input")
    assert hasattr(_NotReadyProvider(), "get_tool_recipes_projection_input")

    not_ready = dashboard.build_snapshot(_NotReadyProvider(), previous=full)
    for key in ("development_rules", "skills", "tool_recipes"):
        projection = not_ready[key]
        assert projection["state"] == "unavailable"
        assert projection["availability"] == "unavailable"
        assert projection["reason"] == "storage_not_ready"
        assert projection["state"] != "not_wired"
        assert projection["availability"] != "not_wired"
    assert not_ready["development_rules"]["violations"][0]["rule_id"] == "forbidden_pattern_rule"
    assert not_ready["skills"]["selection"]["items"][0]["identity"] == "commit-msg-check"
    assert not_ready["tool_recipes"]["receipts"][0]["recipe_id"] == "echo-tool"


def test_coding_foundation_truncated_skills_omit_prefix_lifecycle() -> None:
    rows = [
        _skill_mapping(identity=f"skill-{index}", version="1.0.0")
        for index in range(dashboard._PROJECTION_LIST_LIMIT)
    ]
    rows.append(_skill_mapping(identity="retired-late", lifecycle_state="retired"))
    snapshot = dashboard.build_snapshot(_FoundationProvider(skills={"records": rows}))
    skills = snapshot["skills"]
    assert skills["truncated"] is True
    # NF-2026-00668: how many there are is knowable and reported exactly; how
    # they are DISTRIBUTED is not, because the 9th record -- the only retired
    # one -- is past the bound. The two facts get different answers.
    assert skills["count"] == dashboard._PROJECTION_LIST_LIMIT + 1
    lifecycle = skills.get("lifecycle")
    assert lifecycle is None or lifecycle.get("state") == "unknown"
    if isinstance(lifecycle, dict):
        assert lifecycle.get("retired") != 0


def test_coding_foundation_summary_two_records_keeps_nested_rich_atomic_counts() -> None:
    from aiworkhub import tool_recipes as tr

    full = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [_skill_mapping()],
                "selections": [{"identity": "commit-msg-check"}],
                "selection_denominator": 3,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [
                    {"recipe_id": "echo-tool", "cache_eligible": True, "context_bytes": 4}
                ],
            },
        )
    )
    assert full["skills"]["returned_count"] == 1
    assert full["tool_recipes"]["returned_count"] == 1
    merged = dashboard.build_snapshot(
        _FoundationProvider(
            skills={
                "records": [
                    _skill_mapping(),
                    _skill_mapping(
                        identity="review-gate",
                        version="1.1.0",
                        lifecycle_state="active",
                    ),
                ]
            },
            tool_recipes={
                "recipes": [
                    _echo_recipe(),
                    tr.Recipe(id="echo-2", version="1.0.0", argv=(tr.lit("echo"),)),
                ]
            },
        ),
        summary_only=True,
        previous=full,
    )
    skills = merged["skills"]
    assert skills["returned_count"] == 2
    assert skills["count"] == 2
    assert skills["lifecycle"] == {"proposed": 1, "active": 1, "retired": 0}
    assert skills["selection"]["items"][0]["identity"] == "commit-msg-check"
    recipes = merged["tool_recipes"]
    assert recipes["returned_count"] == 2
    assert recipes["count"] == 2
    assert recipes["registry_count"] == 2
    assert recipes["receipts"][0]["recipe_id"] == "echo-tool"


def test_coding_foundation_secret_key_variants_redacted_from_serialized_snapshot() -> None:
    plaintext = {
        "secret_key": "structured-secret-key-xyz",
        "SECRET_KEY": "structured-SECRET-KEY-xyz",
        "secret-key": "structured-secret-hyphen-key-xyz",
        "cache_key": "keep-cache-key",
        "rule_id": "keep-rule-id",
        "identity": "keep-identity",
        "note": "secret_key=free-text-secret-key-xyz",
        "message": "SECRET_KEY:free-text-SECRET-KEY-xyz",
        "detail": "secret-key=free-text-secret-hyphen-xyz",
        "cache_note": "cache_key=keep-cache-assignment",
    }
    snapshot = dashboard.build_snapshot(
        _FoundationProvider(
            development_rules={
                "manifest": _rules_manifest_mapping(),
                "violations": [plaintext],
            },
            skills={
                "records": [_skill_mapping()],
                "selections": [plaintext],
                "invocations": [plaintext],
                "outcomes": [plaintext],
                "selection_denominator": True,
            },
            tool_recipes={
                "recipes": [_echo_recipe()],
                "receipts": [plaintext],
            },
        )
    )
    leaked = json.dumps(snapshot)
    for secret in (
        "structured-secret-key-xyz",
        "structured-SECRET-KEY-xyz",
        "structured-secret-hyphen-key-xyz",
        "free-text-secret-key-xyz",
        "free-text-SECRET-KEY-xyz",
        "free-text-secret-hyphen-xyz",
    ):
        assert secret not in leaked
    assert "keep-cache-key" in leaked
    assert "keep-cache-assignment" in leaked
    rules_item = snapshot["development_rules"]["violations"][0]
    skills_item = snapshot["skills"]["selection"]["items"][0]
    recipes_item = snapshot["tool_recipes"]["receipts"][0]
    marker = dashboard._CREDENTIAL_FIELD_REDACTION_MARKER
    for item in (rules_item, skills_item, recipes_item):
        assert item["secret_key"] == marker
        assert item["SECRET_KEY"] == marker
        assert item["secret-key"] == marker
        assert item["cache_key"] == "keep-cache-key"
        assert item["rule_id"] == "keep-rule-id"
        assert item["identity"] == "keep-identity"
        assert item["note"] == "secret_key=<redacted>"
        assert item["message"] == "SECRET_KEY:<redacted>"
        assert item["detail"] == "secret-key=<redacted>"
        assert item["cache_note"] == "cache_key=keep-cache-assignment"


def test_coding_foundation_primary_collection_generator_limit_and_misleading_len() -> None:
    limit = dashboard._PROJECTION_LIST_LIMIT
    exact = dashboard._bounded_primary_collection(iter(range(limit)))
    assert exact is not None
    items, truncated, total = exact
    assert items == list(range(limit))
    assert truncated is False
    assert total == limit

    oversized = dashboard._bounded_primary_collection(iter(range(limit + 1)))
    assert oversized is not None
    items, truncated, total = oversized
    assert items == list(range(limit))
    assert truncated is True
    assert total == "unknown"

    class _ShortLen:
        def __len__(self) -> int:
            return limit

        def __iter__(self):
            yield from range(limit + 1)

    class _LongLen:
        def __len__(self) -> int:
            return limit + 5

        def __iter__(self):
            yield from range(limit)

    class _LieList(list):
        def __len__(self) -> int:
            return 3

    short = dashboard._bounded_primary_collection(_ShortLen())
    assert short is not None
    items, truncated, total = short
    assert items == list(range(limit))
    assert truncated is True
    assert total == "unknown"

    long = dashboard._bounded_primary_collection(_LongLen())
    assert long is not None
    items, truncated, total = long
    assert items == list(range(limit))
    assert truncated is False
    assert total == limit

    lie_list = dashboard._bounded_primary_collection(_LieList(range(limit)))
    assert lie_list is not None
    items, truncated, total = lie_list
    assert items == list(range(limit))
    assert truncated is False
    assert total == limit

def test_bounded_primary_collection_keeps_an_authoritative_length(monkeypatch) -> None:
    """NF-2026-00668: the bound is on the items read, not on the count reported.

    A collection over the limit reported ``count: "unknown"`` even when its size
    had already been measured -- for a plain list, on the line above; for a
    ``RecipeRegistry`` or ``SkillRegistry``, never, because the ``__len__`` they
    expose was consulted only for lists and tuples. The operator was told there
    are recipes and, at the same time, that how many was unknowable.
    """

    from aiworkhub.skill_registry import SkillRegistry
    from aiworkhub.tool_recipes import Recipe, RecipeRegistry, lit

    limit = dashboard._PROJECTION_LIST_LIMIT

    over = dashboard._bounded_primary_collection(list(range(limit + 7)))
    assert over is not None
    items, truncated, total = over
    assert items == list(range(limit))
    assert truncated is True
    assert total == limit + 7

    over_tuple = dashboard._bounded_primary_collection(tuple(range(limit + 7)))
    assert over_tuple is not None
    assert over_tuple[1] is True
    assert over_tuple[2] == limit + 7

    # The registries this was found on: a real one, not a stand-in, because the
    # rule is that the ``__len__`` be one this package defines.
    registry = RecipeRegistry(
        Recipe(id=f"echo-{index}", version="1.0.0", argv=(lit("echo"),))
        for index in range(limit + 7)
    )
    bounded = dashboard._bounded_primary_collection(registry)
    assert bounded is not None
    items, truncated, total = bounded
    assert len(items) == limit
    assert truncated is True
    assert total == limit + 7
    assert dashboard._declared_length(registry) == limit + 7
    assert dashboard._declared_length(SkillRegistry()) == 0


def test_bounded_primary_collection_refuses_a_length_it_cannot_afford() -> None:
    """A count is only worth having if asking for it is free and it is true.

    Two separate refusals. A ``__len__`` this package did not define may do
    anything at all when called -- a query, a directory walk, draining the very
    iterator about to be read -- so it is not asked. And a length that is asked
    for is still checked against the items the bounded read saw, so a number
    that contradicts them is discarded rather than reported.
    """

    limit = dashboard._PROJECTION_LIST_LIMIT

    class _ExpensiveLen:
        """A foreign ``__len__``: correct, and never called."""

        def __init__(self) -> None:
            self.len_calls = 0

        def __len__(self) -> int:
            self.len_calls += 1
            return limit + 7

        def __iter__(self):
            yield from range(limit + 7)

    foreign = _ExpensiveLen()
    bounded = dashboard._bounded_primary_collection(foreign)
    assert bounded is not None
    assert bounded[1] is True
    assert bounded[2] == "unknown"
    assert foreign.len_calls == 0
    assert dashboard._declared_length(foreign) is None

    class _NotAnInt(list):
        def __len__(self):  # type: ignore[override]
            raise RuntimeError("counting is expensive here")

    assert dashboard._declared_length(_NotAnInt()) is None

def test_a_trusted_length_is_still_checked_against_what_was_read() -> None:
    """Cheap to ask is not the same as true, so the answer is verified.

    ``list.__len__`` is trusted because calling it is free, but a subclass may
    still iterate something other than what it counts. The declared number is
    used only if the bounded read agrees with it, and otherwise the read wins --
    reporting 15 while handing back 3 items would be a worse lie than "unknown".
    """

    limit = dashboard._PROJECTION_LIST_LIMIT

    class _YieldsFewer(list):
        def __iter__(self):
            return iter(list.__getitem__(self, slice(0, 3)))

    class _YieldsMore(list):
        def __iter__(self):
            return iter(range(limit + 7))

    fewer = dashboard._bounded_primary_collection(_YieldsFewer(range(limit + 7)))
    assert fewer is not None
    items, truncated, total = fewer
    assert len(items) == 3
    assert truncated is False
    assert total == 3

    more = dashboard._bounded_primary_collection(_YieldsMore(range(2)))
    assert more is not None
    items, truncated, total = more
    assert len(items) == limit
    assert truncated is True
    assert total == "unknown"

def test_bounded_primary_collection_never_reads_past_the_bound() -> None:
    """The count must not cost a read: the bound is why this function exists."""

    limit = dashboard._PROJECTION_LIST_LIMIT

    class _Counted(list):
        def __init__(self, rows) -> None:
            super().__init__(rows)
            self.inspected = 0

        def __iter__(self):
            for row in list.__iter__(self):
                self.inspected += 1
                yield row

    rows = _Counted(range(limit + 7))
    bounded = dashboard._bounded_primary_collection(rows)
    assert bounded is not None
    assert bounded[1] is True
    assert bounded[2] == limit + 7
    assert rows.inspected == limit


def test_a_truncated_registry_reports_its_size_but_not_its_shape() -> None:
    """The count is knowable above the bound; a breakdown of it is not."""

    from aiworkhub.tool_recipes import Recipe, RecipeRegistry, lit

    limit = dashboard._PROJECTION_LIST_LIMIT
    registry = RecipeRegistry(
        Recipe(id=f"echo-{index:02d}", version="1.0.0", argv=(lit("echo"),))
        for index in range(limit + 7)
    )

    projected = dashboard._project_tool_recipes(
        registry, ownership="full", input_state="present"
    )

    assert projected["state"] == "measured"
    assert projected["availability"] == "available"
    assert projected["truncated"] is True
    assert projected["returned_count"] == limit
    assert projected["count"] == limit + 7
    assert projected["registry_count"] == limit + 7
    # Discovery ran over the 8 recipes that were read, not the 15 that exist, so
    # it reports nothing rather than a number that would read as a total.
    assert "discovery_count" not in projected

# ---------------------------------------------------------------------------
# Work-card outcome accounting (reviewer children, per-card counting, honest
# denominators).
#
# Regression: ``outcome_counts`` counts decision EVENTS across EVERY topic, so
# reviewer-child tasks (``topic='quality_review'``) landed in the same
# acceptance numerator as delivered work, and one card rejected N times
# contributed N data points. On the canonical store that made a change in how
# reviewer children were closed look like an acceptance collapse.
# ---------------------------------------------------------------------------


def _seed_decision_store(repo: Path, cards) -> None:
    """Create a canonical store with ``(task_id, topic, [events])`` cards.

    Each event is ``(event, payload_json)`` and is appended in order, so the
    highest ``event_id`` for a task is its latest decision.
    """
    task_store.initialize_repository(repo)
    _readiness, db_path = task_store._require_ready(repo)
    now = "2026-08-31T00:00:00+00:00"
    conn = sqlite3.connect(db_path)
    try:
        for task_id, topic, events in cards:
            card = {"task_id": task_id, "runner": "codex_worker", "topic": topic}
            conn.execute(
                "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
                "priority, objective, card_json, created_at, updated_at, claimed_by, "
                "claimed_at, started_at) "
                "VALUES (?, 'codex_worker', ?, 'finished', 'done', '', '', ?, ?, ?, '', '', '')",
                (task_id, topic, json.dumps(card), now, now),
            )
            for event, payload in events:
                conn.execute(
                    "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
                    "VALUES (?, ?, 'codex', ?, ?)",
                    (task_id, event, payload, now),
                )
        conn.commit()
    finally:
        conn.close()


def test_work_card_outcomes_exclude_reviewer_children_from_the_work_series(tmp_path: Path):
    """A reviewer child's accept_review must never inflate work acceptance.

    Reviewer children here are accepted 2/2 and work cards 1/2. Mixing them
    reads as 75% acceptance; the work series must read 50% and the reviewer
    children must still be visible as their own labelled series.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            ("TASK_WORK_ACCEPTED", "task_mcp", [("accept_review", "{}")]),
            ("TASK_WORK_REJECTED", "task_mcp", [("reject_review", '{"to":"pending"}')]),
            ("TASK_REVIEWER_A", "quality_review", [("accept_review", "{}")]),
            ("TASK_REVIEWER_B", "quality_review", [("accept_review", "{}")]),
        ],
    )
    provider = dashboard.DashboardProvider(repo_root=repo)

    counts = provider.get_work_card_decision_counts()

    assert counts["measured"] is True
    assert counts["work_cards"] == {"accepted": 1, "rejected": 1}
    assert counts["reviewer_children"] == {"accepted": 2, "rejected": 0}

    projection = dashboard._work_card_outcome_projection(counts)
    # The numerator and denominator both exclude reviewer children.
    assert projection["work_cards"]["accepted"] == 1
    assert projection["work_cards"]["decided"] == 2
    assert projection["work_cards"]["acceptance_rate"] == 50.0
    # ... and the reviewer children are not lost, only separated.
    assert projection["reviewer_children"]["accepted"] == 2
    assert projection["reviewer_children"]["decided"] == 2
    assert projection["excluded_topics"] == ["quality_review"]
    # The mixed figure the old accounting produced (3/4 = 75%) appears nowhere
    # in the work-card series.
    assert projection["work_cards"]["accepted"] != 3
    assert projection["work_cards"]["acceptance_rate"] != 75.0


def test_work_card_outcomes_count_one_card_once_not_once_per_reject_event(tmp_path: Path):
    """A card rejected 46 times is one card, not 46 data points."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            (
                "TASK_RETRIED",
                "task_mcp",
                [("reject_review", '{"to":"pending"}')] * 46,
            ),
            ("TASK_ACCEPTED", "task_mcp", [("accept_review", "{}")]),
        ],
    )
    provider = dashboard.DashboardProvider(repo_root=repo)

    counts = provider.get_work_card_decision_counts()

    # Per distinct card: two cards decided, one accepted.
    assert counts["work_cards"] == {"accepted": 1, "rejected": 1}
    # The same population under the old per-event rule, retained so the
    # payload can state its own inflation instead of hiding it.
    assert counts["work_card_events"] == {"accepted": 1, "rejected": 46}

    projection = dashboard._work_card_outcome_projection(counts)
    assert projection["work_cards"]["decided"] == 2
    assert projection["work_cards"]["acceptance_rate"] == 50.0
    assert projection["work_cards"]["counting_unit"] == "distinct_card_latest_decision"
    assert projection["work_card_events"]["decided"] == 47
    assert projection["work_card_events"]["counting_unit"] == "decision_event"
    # 47 events over 2 cards: the per-event denominator was 23.5x too large.
    assert projection["event_to_card_multiplier"] == 23.5


def test_work_card_outcomes_use_the_latest_decision_per_card(tmp_path: Path):
    """A card rejected then finally accepted counts once, as accepted."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            (
                "TASK_REWORKED",
                "task_mcp",
                [
                    ("reject_review", '{"to":"pending"}'),
                    ("reject_review", '{"to":"pending"}'),
                    ("accept_review", "{}"),
                ],
            ),
        ],
    )
    provider = dashboard.DashboardProvider(repo_root=repo)

    counts = provider.get_work_card_decision_counts()

    assert counts["work_cards"] == {"accepted": 1, "rejected": 0}
    assert counts["work_card_events"] == {"accepted": 1, "rejected": 2}


def test_work_card_outcomes_count_review_archival_but_not_lifecycle_archival(tmp_path: Path):
    """Only ``reject_review:`` archival is a quality judgment.

    Matches ``task_store.latest_manager_decisions``: a plain lifecycle
    archive/supersede is not a rejection and must not enter the denominator.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            ("TASK_REVIEW_ARCHIVED", "task_mcp", [("archived", '{"reason":"reject_review:no"}')]),
            ("TASK_TIDY_ARCHIVED", "task_mcp", [("archived", '{"reason":"dashboard cleanup"}')]),
            (
                "TASK_SUPERSEDED",
                "task_mcp",
                [("superseded", '{"reason":"replaced by newer card"}')],
            ),
        ],
    )
    provider = dashboard.DashboardProvider(repo_root=repo)

    counts = provider.get_work_card_decision_counts()

    assert counts["work_cards"] == {"accepted": 0, "rejected": 1}


def test_work_card_outcomes_report_a_card_with_no_task_row_as_unknown_topic(tmp_path: Path):
    """A decision whose card row is gone has no establishable population.

    It must not be silently counted as delivered work.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(repo, [("TASK_WORK", "task_mcp", [("accept_review", "{}")])])
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO task_events(task_id, event, runner, payload_json, created_at) "
            "VALUES ('TASK_VANISHED', 'accept_review', 'codex', '{}', '2026-08-31T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    counts = dashboard.DashboardProvider(repo_root=repo).get_work_card_decision_counts()

    assert counts["work_cards"] == {"accepted": 1, "rejected": 0}
    assert counts["unknown_topic_cards"] == {"accepted": 1, "rejected": 0}


def test_work_card_outcomes_report_unmeasured_as_unknown_never_as_zero():
    """An absent provider must not read as "no work was accepted"."""
    projection = dashboard._work_card_outcome_projection(None)

    assert projection["measured"] is False
    assert projection["reason"] == "provider_unavailable"
    assert projection["absent_metrics_are_unknown_not_zero"] is True
    for series in ("work_cards", "reviewer_children", "unknown_topic_cards", "work_card_events"):
        assert projection[series]["accepted"] is None
        assert projection[series]["rejected"] is None
        assert projection[series]["decided"] is None
        assert projection[series]["acceptance_rate"] is None
        assert projection[series]["acceptance_rate_available"] is False
    assert projection["event_to_card_multiplier"] is None


def test_work_card_outcomes_distinguish_a_zero_rate_from_an_absent_rate():
    """Nothing decided is unknown; everything rejected is a measured 0%."""
    nothing_decided = dashboard._work_card_outcome_projection(
        {"measured": True, "work_cards": {"accepted": 0, "rejected": 0}}
    )
    assert nothing_decided["measured"] is True
    assert nothing_decided["work_cards"]["decided"] == 0
    assert nothing_decided["work_cards"]["acceptance_rate"] is None
    assert nothing_decided["work_cards"]["acceptance_rate_available"] is False

    all_rejected = dashboard._work_card_outcome_projection(
        {"measured": True, "work_cards": {"accepted": 0, "rejected": 4}}
    )
    assert all_rejected["work_cards"]["acceptance_rate"] == 0.0
    assert all_rejected["work_cards"]["acceptance_rate_available"] is True


def test_work_card_outcomes_state_which_population_they_exclude():
    """A series that excludes a population must say so in the payload."""
    projection = dashboard._work_card_outcome_projection(
        {"measured": True, "work_cards": {"accepted": 1, "rejected": 1}}
    )

    assert projection["schema_id"] == "aiworkhub.dashboard.work_card_outcomes.v1"
    assert projection["excluded_topics"] == ["quality_review"]
    assert "quality_review" in projection["population_note"]
    assert "never folded into the" in projection["population_note"]
    assert projection["work_cards"]["counting_unit"] == "distinct_card_latest_decision"


def test_work_card_outcomes_name_the_distorted_fields_they_correct():
    """The correction is additive, so the payload names what it corrects.

    ``outcome_counts`` and the KPI headline keep their existing per-event,
    all-topic definitions; those definitions are declared here rather than
    changed underneath their consumers.
    """
    projection = dashboard._work_card_outcome_projection(
        {"measured": True, "work_cards": {"accepted": 1, "rejected": 1}},
        event_counted_outcomes={"accepted": 870, "rejected": 2685},
    )
    distortions = projection["related_field_distortions"]

    assert distortions["outcome_counts.accepted"] == {
        "counting_unit": "decision_event",
        "population": "all_topics_including_reviewer_children",
        "value": 870,
        "corrected_by": "work_card_outcomes.work_cards.accepted",
    }
    assert distortions["outcome_counts.rejected"]["value"] == 2685
    headline = distortions["kpi_analytics.headline.manager_acceptance_rate"]
    assert headline["counting_unit"] == "decision_event"
    assert headline["corrected_by"] == "work_card_outcomes.work_cards.acceptance_rate"


def test_snapshot_carries_work_card_outcomes_without_changing_outcome_counts():
    """The new series ships alongside; the old field is untouched."""
    provider = FakeProvider()

    snapshot = dashboard.build_snapshot(provider)

    # Unchanged: same five keys, same per-event numbers as before this fix.
    assert snapshot["outcome_counts"] == {
        "accepted": 7,
        "rejected": 2,
        "archived": 0,
        "superseded": 0,
        "finished": 0,
    }
    # FakeProvider has no ``get_work_card_decision_counts``, so the honest
    # answer is "unknown", not "zero accepted work cards".
    work_cards = snapshot["work_card_outcomes"]
    assert work_cards["measured"] is False
    assert work_cards["work_cards"]["accepted"] is None
    assert work_cards["related_field_distortions"]["outcome_counts.accepted"]["value"] == 7


def test_summary_and_full_snapshots_agree_on_work_card_outcomes():
    full = dashboard.build_snapshot(FakeProvider())
    summary = dashboard.build_snapshot(FakeProvider(), summary_only=True)

    assert summary["work_card_outcomes"] == full["work_card_outcomes"]


def test_storage_not_ready_snapshot_reports_work_card_outcomes_as_unmeasured():
    """Zero task counts are a fail-closed contract; zero accepts is not."""

    class _NotReady:
        ready = False
        reason = "canonical_database_missing"
        repo_id = ""

    class _Provider(FakeProvider):
        def get_storage_readiness(self):
            return _NotReady()

    snapshot = dashboard.build_snapshot(_Provider())

    assert snapshot["outcome_counts"]["accepted"] == 0
    work_cards = snapshot["work_card_outcomes"]
    assert work_cards["measured"] is False
    assert work_cards["reason"] == "storage_not_ready"
    assert work_cards["work_cards"]["accepted"] is None
    assert work_cards["absent_metrics_are_unknown_not_zero"] is True


def test_work_card_decision_counts_report_unready_storage_as_unmeasured(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()

    counts = dashboard.DashboardProvider(repo_root=repo).get_work_card_decision_counts()

    assert counts["measured"] is False
    assert counts.get("reason")


def test_work_card_decision_counts_never_write_to_the_canonical_store(tmp_path: Path):
    """The reader is read-only at the engine level, not only by convention."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(repo, [("TASK_WORK", "task_mcp", [("accept_review", "{}")])])
    provider = dashboard.DashboardProvider(repo_root=repo)
    provider.get_work_card_decision_counts()

    conn = dashboard.sqlite_readonly.connect_readonly(task_store.canonical_db_path(repo))
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM task_events")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# history_series: the canonical-store history a charts page renders.
#
# ``kpi_analytics`` is computed over the LIVE PROCESS REPORT -- its own window
# reports ``observed_runs: 37`` and ``truncated: true`` -- while the canonical
# store holds 6,232 terminal outcomes across 43 distinct days. Without this
# key a charts page draws 37 runs instead of 44 days.
# ---------------------------------------------------------------------------


def test_snapshot_ships_a_history_series_key(tmp_path: Path):
    """The new top-level key is present and measured from the store."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            ("TASK_WORK", "task_mcp", [("accept_review", "{}")]),
            ("TASK_REVIEWER", "quality_review", [("accept_review", "{}")]),
        ],
    )
    provider = dashboard.DashboardProvider(repo_root=repo)

    snapshot = dashboard.build_snapshot(provider)

    history = snapshot["history_series"]
    assert history["measured"] is True
    assert history["schema_id"] == "aiworkhub.dashboard.history_series.v1"
    # The reviewer child is separated here exactly as in work_card_outcomes.
    totals = history["daily_decisions"]["totals"]
    assert totals["work_card"]["accepted"] == 1
    assert totals["reviewer_child"]["accepted"] == 1


def test_snapshot_history_series_does_not_change_existing_key_shapes(tmp_path: Path):
    """The VS Code webview renders the existing keys; they must not move."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(repo, [("TASK_WORK", "task_mcp", [("accept_review", "{}")])])
    provider = dashboard.DashboardProvider(repo_root=repo)

    snapshot = dashboard.build_snapshot(provider)

    # Every key the extension already consumes is still present, and the two
    # decision series that existed before keep their exact shapes.
    for key in (
        "status_counts",
        "outcome_counts",
        "work_card_outcomes",
        "kpi_analytics",
        "cost_usage",
        "tasks",
        "row_counts",
    ):
        assert key in snapshot, key
    assert set(snapshot["outcome_counts"]) == {
        "accepted",
        "rejected",
        "archived",
        "superseded",
        "finished",
    }
    assert snapshot["work_card_outcomes"]["schema_id"] == (
        "aiworkhub.dashboard.work_card_outcomes.v1"
    )


def test_snapshot_history_series_is_unmeasured_when_the_provider_cannot_supply_it():
    """FakeProvider has no ``get_history_series``; that is unknown, not empty."""
    snapshot = dashboard.build_snapshot(FakeProvider())

    history = snapshot["history_series"]
    assert history["measured"] is False
    assert history["reason"] == "provider_unavailable"
    assert history["absent_metrics_are_unknown_not_zero"] is True
    # An empty history would read as "the system did no work".
    assert history["window"]["observed_days"] is None


def test_snapshot_history_series_is_unmeasured_when_storage_is_not_ready():
    snapshot = dashboard.build_snapshot(_NotReadyProvider())

    history = snapshot["history_series"]
    assert history["measured"] is False
    assert history["reason"] == "storage_not_ready"
    assert history["daily_outcomes"]["measured"] is False


def test_snapshot_history_series_rejects_a_provider_reported_unmeasured_payload():
    """A provider that answers ``measured: False`` is not rendered as data."""

    class _UnmeasuredHistoryProvider(FakeProvider):
        def get_history_series(self):
            return {"measured": False, "reason": "store_unreadable:OperationalError"}

    snapshot = dashboard.build_snapshot(_UnmeasuredHistoryProvider())

    assert snapshot["history_series"]["measured"] is False
    assert snapshot["history_series"]["reason"] == "store_unreadable:OperationalError"


def test_provider_history_series_never_counts_a_reviewer_child_as_work(tmp_path: Path):
    """The exclusion that cost a full engineering day, asserted at the provider.

    529 of 870 lifetime accepts were reviewer children. Summing them into the
    work numerator manufactured an acceptance collapse that never happened.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(
        repo,
        [
            ("TASK_WORK_OK", "task_mcp", [("accept_review", "{}")]),
            ("TASK_WORK_NO", "task_mcp", [("reject_review", "{}")]),
            ("TASK_REVIEWER_A", "quality_review", [("accept_review", "{}")]),
            ("TASK_REVIEWER_B", "quality_review", [("accept_review", "{}")]),
        ],
    )

    history = dashboard.DashboardProvider(repo_root=repo).get_history_series()

    totals = history["daily_decisions"]["totals"]
    assert totals["work_card"] == {
        "accepted": 1,
        "rejected": 1,
        "decided": 2,
        "acceptance_rate": 0.5,
    }
    assert totals["reviewer_child"]["accepted"] == 2
    # The mixed 3/4 = 75% figure appears in no work-card series.
    assert totals["work_card"]["accepted"] != 3
    assert totals["work_card"]["acceptance_rate"] != 0.75
    # ... and every other work-card series excludes them too.
    work_decided = sum(
        row["decided"] for row in history["model_outcomes"]["work_card"]["runners"]
    )
    assert work_decided == 2
    assert history["retry_economics"]["rejection_depth"]["by_population"][
        "reviewer_child"
    ]["0"]["cards"] == 2


def test_provider_history_series_reaches_more_history_than_kpi_analytics(tmp_path: Path):
    """The gap this key closes, asserted directly.

    ``kpi_analytics`` is bounded to the live process report; the history
    series reads the canonical store, so it sees days the process report
    never held.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    _readiness, db_path = task_store._require_ready(repo)
    conn = sqlite3.connect(db_path)
    try:
        for index in range(12):
            day = f"2026-08-{index + 1:02d}"
            created = f"{day}T00:00:00+00:00"
            conn.execute(
                "INSERT INTO tasks(task_id, runner, topic, status, worker_status, "
                "priority, objective, card_json, created_at, updated_at) "
                "VALUES (?, 'codex_worker', 'task_mcp', 'finished', 'done', '', "
                "'', '{}', ?, ?)",
                (f"T{index}", created, created),
            )
            conn.execute(
                "INSERT INTO task_events(task_id, event, runner, payload_json, "
                "created_at) VALUES (?, 'terminal_review', 'codex', ?, ?)",
                (f"T{index}", '{"substatus": "review_ready"}', created),
            )
        conn.commit()
    finally:
        conn.close()

    history = dashboard.DashboardProvider(repo_root=repo).get_history_series()

    assert history["window"]["observed_days"] == 12
    assert history["daily_outcomes"]["day_count"] == 12
    assert history["terminal_composition"]["events"] == 12
    assert history["terminal_composition"]["baseline"]["events"] == 12


def test_provider_history_series_never_writes_to_the_canonical_store(tmp_path: Path):
    """Read-only at the engine level, not only by convention."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_decision_store(repo, [("TASK_WORK", "task_mcp", [("accept_review", "{}")])])
    db_path = task_store.canonical_db_path(repo)
    before = Path(db_path).read_bytes()

    dashboard.DashboardProvider(repo_root=repo).get_history_series()

    assert Path(db_path).read_bytes() == before


def _opencode_settings_preflight() -> dict:
    return {
        "providers": [
            {
                "adapter_id": "opencode_cli",
                "launchable": True,
                "status": "ready",
                "provider_observed_models": [
                    "opencode/glm-4.5-free",
                    "openai/gpt-4o",
                    "opencode/glm-4.5-free",
                ],
                "observed_models": ["opencode/glm-4.5-free"],
            }
        ]
    }


def test_model_policy_exposes_opencode_identities_from_catalog_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import dashboard_mcp_app, repo_policy, vscode_lm_bridge, workforce_catalog

    root = _init_canonical_repo(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        vscode_lm_bridge,
        "bridge_readiness",
        lambda *_args, **_kwargs: {
            "launchable": False,
            "blocker_reason": "",
            "observed_models": [],
        },
    )
    listing_calls: list[str] = []
    monkeypatch.setattr(
        repo_policy,
        "_list_opencode_models",
        lambda *_args, **_kwargs: listing_calls.append("cli") or ["should-not-run"],
    )
    preflight = _opencode_settings_preflight()
    monkeypatch.setattr(
        dashboard_mcp_app,
        "_settings_preflight_snapshot",
        lambda _root: preflight,
    )

    viewed = dashboard_mcp_app.settings_view()["model_policy"]
    catalog = workforce_catalog.build_catalog(
        root, cards=[], process_rows=[], preflight=preflight,
    )
    policy_models = [
        row["model"]
        for row in viewed["catalog"]["workers"]
        if row.get("discovered_from_opencode") or row.get("adapter") == "opencode_cli"
    ]
    catalog_models = [
        row["model"]
        for row in catalog["workers"]
        if row.get("discovered_from_opencode")
    ]
    assert viewed["catalog"]["opencode_discovered_model_count"] >= 2
    assert policy_models
    seed_opencode_models = {
        row["model"]
        for row in workforce_catalog.DEFAULT_WORKERS
        if row["adapter_id"] == "opencode_cli"
    }
    assert set(policy_models) == set(catalog_models) | seed_opencode_models
    assert "opencode/glm-4.5-free" in policy_models
    assert "openai/gpt-4o" in policy_models
    assert listing_calls == []
    paid = next(row for row in viewed["catalog"]["workers"] if row["model"] == "openai/gpt-4o")
    free = next(
        row for row in viewed["catalog"]["workers"] if row["model"] == "opencode/glm-4.5-free"
    )
    assert paid["inventory_only"] is True
    assert paid["effective_enabled"] is False
    assert free["effective_enabled"] is True
    assert "free" not in paid
    assert paid.get("access_observed") is None
    assert paid.get("round_trip_observed") is None


def test_model_policy_keeps_disabled_opencode_routes_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import dashboard_mcp_app, model_settings, vscode_lm_bridge

    root = _init_canonical_repo(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        vscode_lm_bridge,
        "bridge_readiness",
        lambda *_args, **_kwargs: {
            "launchable": False,
            "blocker_reason": "",
            "observed_models": [],
        },
    )
    model_settings.update(root, provider="opencode", enabled=False, expected_revision=0)
    viewed = dashboard_mcp_app._model_policy_view(
        root, preflight=_opencode_settings_preflight(),
    )
    rows = [
        row for row in viewed["catalog"]["workers"]
        if row.get("discovered_from_opencode")
    ]
    assert rows
    assert all(row["effective_enabled"] is False for row in rows)
    assert {row["model"] for row in rows} >= {"opencode/glm-4.5-free", "openai/gpt-4o"}


def test_settings_view_uses_shared_catalog_preflight_without_hook_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import dashboard_mcp_app, repo_policy, vscode_lm_bridge, workforce_catalog

    root = _init_canonical_repo(tmp_path)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(
        vscode_lm_bridge,
        "bridge_readiness",
        lambda *_args, **_kwargs: {
            "launchable": False,
            "blocker_reason": "",
            "observed_models": [],
        },
    )
    listing_calls: list[str] = []
    monkeypatch.setattr(
        repo_policy,
        "_list_opencode_models",
        lambda *_args, **_kwargs: listing_calls.append("cli") or ["should-not-run"],
    )
    preflight = _opencode_settings_preflight()
    before = dashboard_mcp_app.settings_view()["model_policy"]
    assert before["catalog"]["opencode_discovered_model_count"] == 0
    workforce_catalog.build_catalog(
        root, cards=[], process_rows=[], preflight=preflight,
    )
    viewed = dashboard_mcp_app.settings_view()["model_policy"]
    catalog_models = workforce_catalog.opencode_identities_from_preflight(preflight)
    policy_models = [
        row["model"]
        for row in viewed["catalog"]["workers"]
        if row.get("discovered_from_opencode") or row.get("adapter") == "opencode_cli"
    ]
    assert viewed["catalog"]["opencode_discovered_model_count"] == len(catalog_models)
    seed_opencode_models = {
        row["model"]
        for row in workforce_catalog.DEFAULT_WORKERS
        if row["adapter_id"] == "opencode_cli"
    }
    assert set(policy_models) == set(catalog_models) | seed_opencode_models
    assert "opencode/glm-4.5-free" in policy_models
    assert "openai/gpt-4o" in policy_models
    assert listing_calls == []


# ---------------------------------------------------------------------------
# NF-2026-01399: the Skills WINDOW projection.
#
# The panel could say only "0 injectable · 2 accepted · 2 actors", which
# answers none of the questions an owner asks. These cover the per-record
# ``records`` list that answers them, and -- just as importantly -- that the
# summary projection every refresh builds did not change by one key or one
# number to get it.
# ---------------------------------------------------------------------------


def _skill_record(**overrides: object):
    from aiworkhub import skill_registry as sr

    data: dict = {
        "identity": "commit-msg-check",
        "version": "1.0.0",
        "scope": "repository",
        "task_family": "commit",
        "path_or_symbol": "src/aiworkhub/skill_registry.py",
        "risk": "medium",
        "stage": "post-edit",
        "triggers": ["commit"],
        "confidence": 0.9,
        "procedure_steps": ["Reject <img onerror=alert(1)> in a commit message"],
    }
    data.update(overrides)
    return sr.SkillRecord.from_mapping(data)


def _skill_evidence(actor_id: str, outcome: str = "accepted") -> dict:
    return {
        "source": f"file:{actor_id}.json",
        "outcome": outcome,
        "authority": "worker",
        "actor_id": actor_id,
        "note": "",
    }


class _SkillWindowProvider(_FoundationProvider):
    """``_FoundationProvider``'s cheap fakes plus the REAL per-record reader.

    ``get_skill_ownership_rows`` is bound straight off ``DashboardProvider``,
    so the row material under test comes from the production producer rather
    than from a second implementation written for the test.
    """

    get_skill_ownership_rows = dashboard.DashboardProvider.get_skill_ownership_rows

    def __init__(self, registry: object, repo_root: Path) -> None:
        super().__init__(skills=registry)
        self.repo_root = repo_root


def _install_skill_window_store(
    monkeypatch: pytest.MonkeyPatch,
    repo_root: Path,
    records: list,
    receipts: list,
    counts: dict,
) -> _SkillWindowProvider:
    """Install ONE fixture skills store over the real store's page readers.

    Only the three bounded DB readers are replaced, so ``load_registry`` and
    ``activation_supported`` -- the owners of the two-independent-actor
    demotion -- still run for real against the fixture rows. A fixture that
    stubbed the demotion too could not tell a stored lifecycle from an
    effective one, which is one of the facts the window exists to show.
    """
    from aiworkhub import skill_registry_store as store

    monkeypatch.setattr(store, "list_records", lambda _root, **_kwargs: list(records))
    monkeypatch.setattr(store, "list_selections", lambda _root, **_kwargs: list(receipts))
    monkeypatch.setattr(store, "injection_counts", lambda _root, **_kwargs: dict(counts))
    return _SkillWindowProvider(store.load_registry(repo_root), repo_root)


def _skill_window_fixture(
    monkeypatch: pytest.MonkeyPatch, repo_root: Path
) -> _SkillWindowProvider:
    """A proposed record with ONE actor, an active injectable record injected
    into two cards, one ``mined.*`` proposal, and a RETIRED record whose
    evidence also rests on one actor."""
    proposed = _skill_record(evidence=[_skill_evidence("worker.glm.5.3")])
    active = _skill_record(
        identity="ratchet-guard",
        version="2.0.0",
        lifecycle_state="active",
        procedure_steps=["Lower the ratchet, never raise it"],
        avoid_rules=["never raise the ceiling"],
        evidence=[_skill_evidence("worker.a"), _skill_evidence("worker.b")],
    )
    mined = _skill_record(
        identity="mined.dashboard-projection",
        version="0.1.0",
        procedure_steps=[],
        evidence=[_skill_evidence("worker.a"), _skill_evidence("worker.b")],
    )
    retired = _skill_record(
        identity="retired-skill",
        version="1.0.0",
        lifecycle_state="retired",
        evidence=[_skill_evidence("worker.glm.5.3")],
    )
    receipts = [
        {
            "task_id": "CARD_A",
            "request_id": "r1",
            "created_at": "2026-10-07T10:00:00Z",
            "selected_count": 1,
            "injected_count": 1,
            "skills": [{"identity": "ratchet-guard", "version": "2.0.0"}],
        },
        {
            "task_id": "CARD_B",
            "request_id": "r2",
            "created_at": "2026-10-08T11:00:00Z",
            "selected_count": 1,
            "injected_count": 1,
            "skills": [{"identity": "ratchet-guard", "version": "2.0.0"}],
        },
        # Selected but NOT injected: the window must not report this as a use.
        {
            "task_id": "CARD_C",
            "request_id": "r3",
            "created_at": "2026-10-06T09:00:00Z",
            "selected_count": 1,
            "injected_count": 0,
            "skills": [{"identity": "mined.dashboard-projection", "version": "0.1.0"}],
        },
    ]
    return _install_skill_window_store(
        monkeypatch,
        repo_root,
        [proposed, active, mined, retired],
        receipts,
        {"ratchet-guard@2.0.0": {"injected_cards": 2, "injected_requests": 2}},
    )


def test_skills_window_rows_report_lifecycle_reason_and_injection_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _skill_window_fixture(monkeypatch, tmp_path)
    # ``_coding_foundation_projections`` is the step ``build_snapshot``
    # delegates these four panels to, and it is where the full/summary
    # ownership gate lives, so it is the subject rather than a shortcut.
    skills = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]

    assert skills["state"] == "measured"
    assert skills["records_total"] == 4
    assert skills["records_truncated"] is False
    assert skills["records_injected_card_count"] == 2
    rows = {row["identity"]: row for row in skills["records"]}
    assert set(rows) == {
        "commit-msg-check",
        "ratchet-guard",
        "mined.dashboard-projection",
        "retired-skill",
    }

    waiting = rows["commit-msg-check"]
    assert waiting["version"] == "1.0.0"
    assert waiting["mined"] is False
    assert waiting["stored_lifecycle"] == "proposed"
    assert waiting["effective_lifecycle"] == "proposed"
    assert waiting["injectable"] is False
    assert waiting["injectable_reason"] == "activation_evidence_below_two_distinct_actors"
    assert waiting["accepted_actor_ids"] == ["worker.glm.5.3"]
    assert waiting["evidence_by_outcome"] == {"accepted": 1, "negative": 0}
    assert waiting["what_it_does"] == "Reject <img onerror=alert(1)> in a commit message"
    assert waiting["procedure_steps"] == [
        "Reject <img onerror=alert(1)> in a commit message"
    ]
    assert waiting["vocabulary"]["task_family"] == "commit"
    assert waiting["vocabulary"]["stage"] == "post-edit"
    assert waiting["vocabulary"]["risk"] == "medium"
    assert waiting["vocabulary"]["triggers"] == ["commit"]
    assert len(waiting["evidence"]) == 1
    assert waiting["evidence"][0]["outcome"] == "accepted"
    assert waiting["evidence"][0]["actor_id"] == "worker.glm.5.3"
    assert waiting["evidence"][0]["source"] == "file:worker.glm.5.3.json"
    # Never selected and never injected reads as zero, not as a timestamp.
    assert waiting["injection_count"] == 0
    assert waiting["injected_cards"] == 0
    assert waiting["selection_count"] == 0
    assert waiting["last_injected_at"] == ""
    assert waiting["last_selected_at"] == ""

    reaching = rows["ratchet-guard"]
    assert reaching["stored_lifecycle"] == "active"
    assert reaching["effective_lifecycle"] == "active"
    assert reaching["injectable"] is True
    assert reaching["injectable_reason"] == ""
    assert reaching["accepted_actor_ids"] == ["worker.a", "worker.b"]
    assert reaching["avoid_rules"] == ["never raise the ceiling"]
    assert reaching["injection_count"] == 2
    assert reaching["injected_cards"] == 2
    assert reaching["selection_count"] == 2
    # The newest receipt wins, and ``created_at`` is this store's own UTC
    # ISO-8601 stamp, so the latest string IS the latest moment.
    assert reaching["last_injected_at"] == "2026-10-08T11:00:00Z"
    assert reaching["last_selected_at"] == "2026-10-08T11:00:00Z"

    mined = rows["mined.dashboard-projection"]
    assert mined["mined"] is True
    assert mined["injectable"] is False
    assert mined["injectable_reason"] == "lifecycle_state_is_proposed_not_active"
    assert mined["what_it_does"] == ""
    assert mined["procedure_steps"] == []
    # Selected once, injected never: the two are counted separately.
    assert mined["selection_count"] == 1
    assert mined["last_selected_at"] == "2026-10-06T09:00:00Z"
    assert mined["injection_count"] == 0
    assert mined["injected_cards"] == 0
    assert mined["last_injected_at"] == ""

    retired = rows["retired-skill"]
    # The demotion targets ACTIVE and nothing else. ``activation_supported`` is
    # an EVIDENCE predicate, which this one-actor record fails, and reporting a
    # retired record as proposed would read as a skill still waiting for the
    # evidence it was deliberately taken out of service despite.
    assert retired["stored_lifecycle"] == "retired"
    assert retired["effective_lifecycle"] == "retired"
    assert retired["injectable"] is False


def test_skills_window_summary_is_byte_identical_and_reads_no_per_record_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _skill_window_fixture(monkeypatch, tmp_path)
    ownership_reads: list[str] = []
    original = dashboard._skill_ownership_rows
    monkeypatch.setattr(
        dashboard,
        "_skill_ownership_rows",
        lambda target: ownership_reads.append("read") or original(target),
    )

    summary = dashboard._coding_foundation_projections(provider, ownership="summary")[
        "skills"
    ]
    # The refresh hot path never even asks for the rows, so it cannot pay for
    # them.
    assert ownership_reads == []
    # ``_project_skills`` without ``ownership_rows`` IS the pre-change
    # behaviour, so this is the before/after comparison and not a restatement.
    baseline = dashboard._project_skills(
        provider.get_skills_projection_input(),
        ownership="summary",
        input_state="present",
    )
    assert json.dumps(summary, sort_keys=True) == json.dumps(baseline, sort_keys=True)
    assert [key for key in summary if key.startswith("records")] == []

    full = dashboard._coding_foundation_projections(provider, ownership="full")["skills"]
    assert ownership_reads == ["read"]
    assert full["records_total"] == 4
    for key in ("count", "lifecycle", "injectable_count", "accepted_evidence_count",
                "distinct_actor_count", "active_non_injectable_reasons"):
        assert full[key] == baseline[key], key


def test_skills_window_demotes_unverified_active_and_discloses_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stored ACTIVE on one actor's evidence: the store serves it as proposed,
    # and reporting only the stored value is how a record reads as active while
    # no worker could ever receive it.
    unverified = _skill_record(
        identity="self-certified",
        version="3.0.0",
        lifecycle_state="active",
        evidence=[_skill_evidence("worker.only")],
    )
    verified = _skill_record(
        identity="ratchet-guard",
        version="2.0.0",
        lifecycle_state="active",
        evidence=[_skill_evidence("worker.a"), _skill_evidence("worker.b")],
    )
    third = _skill_record(identity="third-skill", version="1.0.0")
    provider = _install_skill_window_store(
        monkeypatch, tmp_path, [unverified, verified, third], [], {}
    )

    skills = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]
    rows = {row["identity"]: row for row in skills["records"]}
    assert rows["self-certified"]["stored_lifecycle"] == "active"
    assert rows["self-certified"]["effective_lifecycle"] == "proposed"
    assert rows["self-certified"]["injectable"] is False
    assert rows["ratchet-guard"]["effective_lifecycle"] == "active"
    assert skills["records_injected_card_count"] == 0

    monkeypatch.setattr(dashboard, "_SKILL_RECORD_ROW_LIMIT", 2)
    bounded = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]
    assert len(bounded["records"]) == 2
    assert bounded["records_truncated"] is True
    # Over the bound the page is NOT published as the population.
    assert bounded["records_total"] == "unknown"


def test_skills_window_absent_without_the_per_record_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _skill_window_fixture(monkeypatch, tmp_path)

    monkeypatch.setattr(_SkillWindowProvider, "get_skill_ownership_rows", None)
    skills = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]
    # Absent rows must leave the aggregate line intact rather than publish an
    # empty list, which the window would render as "no skills yet".
    assert "records" not in skills
    assert "records_state" not in skills
    assert skills["state"] == "measured"
    assert skills["count"] == 4

    monkeypatch.setattr(
        _SkillWindowProvider,
        "get_skill_ownership_rows",
        lambda self: (_ for _ in ()).throw(RuntimeError("store_unreadable")),
    )
    degraded = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]
    assert "records" not in degraded
    assert degraded["count"] == 4
    # A store that RAISED is not a store that was never asked. The window is
    # told which it is looking at instead of being handed a silent ``None``.
    assert degraded["records_state"] == "unreadable"
    assert degraded["records_degraded_reason"] == "RuntimeError: store_unreadable"


def test_skills_window_credits_injection_only_to_a_wholly_injected_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``injected_count`` is a RECEIPT-level number: it says how MANY of the
    # listed skills the packet carried, never WHICH. Crediting it to every
    # listed skill reported a use for a skill the worker may never have seen.
    first = _skill_record(identity="first-skill", version="1.0.0")
    second = _skill_record(identity="second-skill", version="1.0.0")
    provider = _install_skill_window_store(
        monkeypatch,
        tmp_path,
        [first, second],
        [
            {
                "task_id": "CARD_PARTIAL",
                "request_id": "r1",
                "created_at": "2026-10-08T12:00:00Z",
                "selected_count": 2,
                "injected_count": 1,
                "skills": [
                    {"identity": "first-skill", "version": "1.0.0"},
                    {"identity": "second-skill", "version": "1.0.0"},
                ],
            }
        ],
        {},
    )

    skills = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]
    rows = {row["identity"]: row for row in skills["records"]}

    for identity in ("first-skill", "second-skill"):
        # Selection IS measured per listed skill, so it still counts.
        assert rows[identity]["selection_count"] == 1, identity
        assert rows[identity]["last_selected_at"] == "2026-10-08T12:00:00Z", identity
        # Injection is not. A partially injected receipt names nobody, so it
        # advances neither count nor anybody's last-injected timestamp.
        assert rows[identity]["injection_count"] == 0, identity
        assert rows[identity]["last_injected_at"] == "", identity


def test_skills_window_bounds_the_accepted_actor_ids_it_reports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The window prints the LENGTH of this list as the actor count, so it takes
    # the same per-row bound every other row list takes.
    actor_ids = [f"worker.gen{index:02d}" for index in range(1, 11)]
    crowded = _skill_record(
        identity="crowded-evidence",
        version="1.0.0",
        evidence=[_skill_evidence(actor_id) for actor_id in actor_ids],
    )
    provider = _install_skill_window_store(monkeypatch, tmp_path, [crowded], [], {})

    skills = dashboard._coding_foundation_projections(provider, ownership="full")[
        "skills"
    ]

    assert len(actor_ids) > dashboard._PROJECTION_LIST_LIMIT
    assert skills["records"][0]["accepted_actor_ids"] == (
        actor_ids[: dashboard._PROJECTION_LIST_LIMIT]
    )


def test_skills_window_skips_an_unprojectable_entry_and_discloses_the_skip() -> None:
    # One unreadable record is one missing row, never a missing window.
    api = dashboard._load_skill_registry_api()
    readable = {
        "record": _skill_record(identity="readable-skill", version="1.0.0"),
        "stored_lifecycle": "proposed",
        "effective_lifecycle": "proposed",
    }
    unreadable = {
        "record": None,
        "stored_lifecycle": "proposed",
        "effective_lifecycle": "proposed",
    }

    projected = dashboard._project_skill_rows(
        api,
        {
            "rows": [readable, unreadable],
            "truncated": False,
            "injected_card_count": 0,
        },
    )

    assert [row["identity"] for row in projected["records"]] == ["readable-skill"]
    # The published rows are no longer the whole page, so every number derived
    # from them is a lower bound and is disclosed as one.
    assert projected["records_truncated"] is True
    assert projected["records_total"] == "unknown"


def test_skills_window_reads_a_real_store_through_its_public_writer(
    tmp_path: Path,
) -> None:
    """No doubles: the real readers are driven with the real keywords.

    Every fixture above replaces the three page readers with lambdas that
    swallow ``**kwargs``, so none of them can fail when a reader's keyword
    moves. This one writes a temporary store through its OWN public writers and
    then calls the production reader, which is the only way the keywords at the
    call site are checked against the signatures that answer them.
    """
    from aiworkhub import skill_registry_store as store

    store.put_record(tmp_path, _skill_record(identity="real-skill", version="1.0.0"))
    store.record_selection(
        tmp_path,
        task_id="CARD_REAL",
        request_id="req-1",
        packet={"skills": [{"identity": "real-skill", "version": "1.0.0"}]},
    )
    provider = _SkillWindowProvider(store.load_registry(tmp_path), tmp_path)

    material = provider.get_skill_ownership_rows()

    assert material is not None
    assert [entry["record"].identity for entry in material["rows"]] == ["real-skill"]
    assert material["truncated"] is False
    assert material["injected_card_count"] == 1
    row = material["rows"][0]
    assert row["stored_lifecycle"] == "proposed"
    assert row["effective_lifecycle"] == "proposed"
    assert row["selection_count"] == 1
    assert row["injection_count"] == 1
    assert row["injected_cards"] == 1
    assert row["last_injected_at"] == row["last_selected_at"] != ""


# ---------------------------------------------------------------------------
# NF-2026-01424: the Tool Recipes WINDOW. The panel reported "29 recipes" over
# one aggregate line and could not say which recipe does what, how often each
# ran, by whom or when. These tests pin the per-recipe rows behind that, on
# exactly the pattern NF-2026-01399 established for the Skills window.
# ---------------------------------------------------------------------------


def _window_recipe(recipe_id, version="1.0.0", **overrides):
    """One registrable manifest, with the contract fields the window renders."""
    from aiworkhub import tool_recipes as tr

    fields = {
        "purpose": "",
        "task_kind": tr.TaskKind.TEST,
        "risk_class": tr.RiskClass.MEDIUM,
        "platforms": (),
        "argv": (tr.lit("echo"),),
    }
    fields.update(overrides)
    return tr.Recipe(id=recipe_id, version=version, **fields)


def _window_usage_row(recipe_id: str, version: str, **overrides: object) -> dict:
    row: dict = {
        "recipe_id": recipe_id,
        "version": version,
        "runs": 9,
        "distinct_actors": 2,
        "attributed_runs": 7,
        "unattributed_runs": 2,
        "first_run": "2026-10-01T08:00:00Z",
        "last_run": "2026-10-07T12:00:00Z",
        "returned_digest_bytes": 0,
        "exit_distribution": {"completed:0": 8, "completed:1": 1},
    }
    row.update(overrides)
    return row


def _window_recipe_payload(recipes: list, usage: list, **extra: object) -> dict:
    registered = {(recipe.id, recipe.version) for recipe in recipes}
    used = {(row["recipe_id"], row["version"]) for row in usage}

    def measured(field: str) -> int:
        # One fixture deliberately carries an unreadable count, so the
        # repository totals sum only what the store could actually have
        # emitted rather than failing on the row under test.
        return sum(row[field] for row in usage if isinstance(row.get(field), int))

    payload: dict = {
        "recipes": list(recipes),
        "usage": list(usage),
        "usage_totals": {
            "runs": measured("runs"),
            "distinct_actors": 2 if usage else 0,
            "attributed_runs": measured("attributed_runs"),
            "unattributed_runs": measured("unattributed_runs"),
            "registered_count": len(registered),
            "used_count": len(used & registered),
            "unregistered_used_count": len(used - registered),
        },
    }
    payload.update(extra)
    return payload


def _conditional_seed_recipe():
    from aiworkhub import manager_recipe_tools

    # Read the id off the module that OWNS the conditional seed list rather
    # than restating one here, so a renamed recipe moves this test with it.
    assert manager_recipe_tools.CONDITIONAL_RECIPES
    return manager_recipe_tools.CONDITIONAL_RECIPES[0]


def test_tool_recipes_window_rows_join_the_registry_with_its_usage() -> None:
    conditional = _conditional_seed_recipe()
    canonical = _window_recipe(
        "aiworkhub.git.status",
        purpose="Report <img src=x onerror=alert(1)> worktree status",
        platforms=("linux", "win32"),
    )
    mined = _window_recipe("mined.legacy-probe", version="0.9.0")
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            [canonical, conditional, mined],
            [_window_usage_row(canonical.id, canonical.version)],
        )
    )

    # ``_coding_foundation_projections`` is the step ``build_snapshot``
    # delegates these panels to, and it is where the full/summary ownership
    # gate lives, so it is the subject rather than a shortcut.
    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    assert recipes["state"] == "measured"
    assert recipes["records_total"] == 3
    assert recipes["records_truncated"] is False
    # Registry order, which ``list_recipes`` makes stable across refreshes.
    assert [row["id"] for row in recipes["records"]] == [
        canonical.id,
        conditional.id,
        mined.id,
    ]
    rows = {row["id"]: row for row in recipes["records"]}

    used = rows[canonical.id]
    assert used["status"] == "used"
    assert used["version"] == "1.0.0"
    assert used["origin"] == "canonical"
    assert used["purpose"] == "Report <img src=x onerror=alert(1)> worktree status"
    assert used["task_kind"] == canonical.task_kind.value
    assert used["risk_class"] == canonical.risk_class.value
    assert used["platforms"] == ["linux", "win32"]
    assert used["runs"] == 9
    assert used["distinct_actors"] == 2
    assert used["attributed_runs"] == 7
    assert used["unattributed_runs"] == 2
    assert used["first_run_at"] == "2026-10-01T08:00:00Z"
    assert used["last_run_at"] == "2026-10-07T12:00:00Z"
    assert used["exit_distribution"] == {"completed:0": 8, "completed:1": 1}

    # A registered recipe with no usage row has run zero times, and that is the
    # actionable state rather than an omission.
    for identity in (conditional.id, mined.id):
        never = rows[identity]
        assert never["status"] == "never_used", identity
        assert never["runs"] == 0, identity
        assert never["distinct_actors"] == 0, identity
        assert never["attributed_runs"] == 0, identity
        assert never["unattributed_runs"] == 0, identity
        assert never["first_run_at"] == "", identity
        assert never["last_run_at"] == "", identity
        assert never["exit_distribution"] == {}, identity

    # Origin is read off the owning list and the miner's id prefix, never
    # stored twice and allowed to disagree with them.
    assert rows[conditional.id]["origin"] == "conditional"
    assert rows[mined.id]["origin"] == "mined"


def test_tool_recipes_window_rows_disclose_their_own_bound() -> None:
    # One recipe past the bound, with usage carried, so the projection builds
    # rows and then has to say that what it published is a page rather than the
    # population. 200 rows reading as "the whole registry" would be a new way to
    # hide the same thing the aggregate line hid.
    registry = [
        _window_recipe(f"aiworkhub.probe.{index:03d}")
        for index in range(dashboard._SKILL_RECORD_ROW_LIMIT + 1)
    ]
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            registry,
            [_window_usage_row(registry[0].id, registry[0].version)],
        )
    )

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    assert len(recipes["records"]) == dashboard._SKILL_RECORD_ROW_LIMIT
    assert recipes["records_truncated"] is True
    # Not the length of the page it read: once rows are dropped the total is
    # unknown, exactly as the Skills window reports it.
    assert recipes["records_total"] == "unknown"
    assert recipes["records"][0]["id"] == registry[0].id
    assert recipes["records"][0]["status"] == "used"


def test_tool_recipes_window_keeps_an_unregistered_usage_row() -> None:
    # A receipt outlives the version it records, so a usage row whose manifest
    # is gone is published as ``unregistered`` rather than silently dropped.
    registered = _window_recipe("aiworkhub.git.status")
    gone = _window_usage_row("aiworkhub.git.status", "0.1.0", runs=4)
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            [registered],
            [_window_usage_row(registered.id, registered.version), gone],
        )
    )

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    assert [(row["id"], row["version"], row["status"]) for row in recipes["records"]] == [
        ("aiworkhub.git.status", "1.0.0", "used"),
        ("aiworkhub.git.status", "0.1.0", "unregistered"),
    ]
    orphan = recipes["records"][1]
    assert orphan["runs"] == 4
    assert orphan["unattributed_runs"] == 2
    # The manifest that held the contract is gone, so those fields are empty
    # rather than invented.
    assert orphan["purpose"] == ""
    assert orphan["task_kind"] == ""
    assert orphan["risk_class"] == ""
    assert orphan["platforms"] == []
    assert orphan["origin"] == "canonical"
    assert recipes["records_total"] == 2
    assert recipes["records_truncated"] is False


def test_tool_recipes_window_skips_an_unprojectable_usage_row() -> None:
    # One unreadable row is one missing row, never a missing window -- and the
    # published rows are then a lower bound, disclosed as one.
    registered = _window_recipe("aiworkhub.git.status")
    broken = _window_usage_row("aiworkhub.git.status", "0.1.0", runs="many")
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            [registered],
            [_window_usage_row(registered.id, registered.version), broken],
        )
    )

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    assert [row["id"] for row in recipes["records"]] == ["aiworkhub.git.status"]
    assert recipes["records"][0]["status"] == "used"
    assert recipes["records_truncated"] is True
    assert recipes["records_total"] == "unknown"


def test_tool_recipes_window_discloses_an_unreadable_usage_entry() -> None:
    # A usage entry whose identity cannot be read -- a non-string ``recipe_id``,
    # or an element that is not a mapping at all -- is skipped, and the rows it
    # leaves behind are then a lower bound rather than the population. Dropping
    # measured runs in silence is the exact defect this window exists to
    # remove, so it must not reappear one level down from the aggregate line.
    registered = _window_recipe("aiworkhub.git.status")
    readable = _window_usage_row(registered.id, registered.version)
    payload = _window_recipe_payload([registered], [readable])
    payload["usage"] = [readable, {"recipe_id": 7, "version": "1.0.0"}, "x"]
    provider = _FoundationProvider(tool_recipes=payload)

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    # One unreadable entry is one missing row, never a missing window.
    assert [(row["id"], row["status"]) for row in recipes["records"]] == [
        ("aiworkhub.git.status", "used")
    ]
    assert recipes["records_truncated"] is True
    assert recipes["records_total"] == "unknown"


def test_tool_recipes_window_never_calls_a_bounded_out_recipe_unregistered() -> None:
    # Registration is a property of the whole registry, not of the page of rows
    # published. With headroom inside the page opened by a manifest this
    # projection cannot read, a usage row for a recipe registered just PAST the
    # bound must still be bounded out -- publishing it as ``unregistered`` with
    # empty contract fields would be the window inventing a deleted manifest
    # out of its own display bound. Driven at the projection directly because
    # ``RecipeRegistry`` refuses a non-``Recipe`` entry, so the whole-snapshot
    # path can never carry an unreadable manifest this far.
    class _UnreadableManifest:
        id = 7
        version = "1.0.0"

    registry: list = [
        _window_recipe(f"aiworkhub.probe.{index:03d}")
        for index in range(dashboard._SKILL_RECORD_ROW_LIMIT + 1)
    ]
    beyond = registry[dashboard._SKILL_RECORD_ROW_LIMIT]
    registry[0] = _UnreadableManifest()

    rows = dashboard._project_recipe_rows(
        {
            "recipes": registry,
            "usage": [_window_usage_row(beyond.id, beyond.version)],
        }
    )

    assert [row for row in rows["records"] if row["status"] == "unregistered"] == []
    assert all(row["id"] != beyond.id for row in rows["records"])
    # The page is short by the manifest it could not read, and says so.
    assert len(rows["records"]) == dashboard._SKILL_RECORD_ROW_LIMIT - 1
    assert rows["records_truncated"] is True
    assert rows["records_total"] == "unknown"


def test_tool_recipes_window_bounds_rows_and_the_exit_distribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipes_in = [_window_recipe(f"aiworkhub.probe-{index}") for index in range(3)]
    crowded = {f"completed:{code}": 1 for code in range(12)}
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            recipes_in,
            [
                _window_usage_row(
                    recipes_in[0].id, recipes_in[0].version, exit_distribution=crowded
                )
            ],
        )
    )

    projected = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]
    distribution = projected["records"][0]["exit_distribution"]
    assert len(crowded) > dashboard._PROJECTION_LIST_LIMIT
    assert len(distribution) == dashboard._PROJECTION_LIST_LIMIT
    # Bounded in the store's own sorted cell order, so the bound falls in the
    # same place on every refresh.
    assert list(distribution) == sorted(crowded)[: dashboard._PROJECTION_LIST_LIMIT]

    monkeypatch.setattr(dashboard, "_SKILL_RECORD_ROW_LIMIT", 2)
    bounded = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]
    assert len(bounded["records"]) == 2
    assert bounded["records_truncated"] is True
    # Over the bound the page is NOT published as the population.
    assert bounded["records_total"] == "unknown"


def test_tool_recipes_window_summary_is_byte_identical_and_reads_no_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered = _window_recipe("aiworkhub.git.status")
    provider = _FoundationProvider(
        tool_recipes=_window_recipe_payload(
            [registered], [_window_usage_row(registered.id, registered.version)]
        )
    )
    row_reads: list[str] = []
    original = dashboard._project_recipe_rows
    monkeypatch.setattr(
        dashboard,
        "_project_recipe_rows",
        lambda mapping: row_reads.append("read") or original(mapping),
    )

    summary = dashboard._coding_foundation_projections(provider, ownership="summary")[
        "tool_recipes"
    ]
    # The refresh hot path never even asks for the rows, so it cannot pay for
    # them and cannot change what it publishes.
    assert row_reads == []
    assert [key for key in summary if key.startswith("records")] == []

    full = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]
    assert row_reads == ["read"]
    assert full["records_total"] == 1
    # Every aggregate the panel reports is the same number under both
    # ownerships, so the header card reads identically before and after.
    for key in ("schema_id", "state", "availability", "count", "registry_count"):
        assert full[key] == summary[key], key
    for key in (
        "state",
        "registered_count",
        "used_count",
        "unused_count",
        "run_count",
        "distinct_actor_count",
        "attributed_run_count",
        "unattributed_run_count",
    ):
        assert full["usage"][key] == summary["usage"][key], key

    # And the summary path cannot reach the new field AT ALL: the row read is
    # gated on full ownership. Denying the read outright proves it -- a summary
    # that touched it fails here instead of quietly publishing a changed
    # payload -- and the payload it then produces is byte-identical.
    monkeypatch.setattr(
        dashboard,
        "_project_recipe_rows",
        lambda mapping: pytest.fail("summary ownership must never read per-recipe rows"),
    )
    denied = dashboard._coding_foundation_projections(provider, ownership="summary")[
        "tool_recipes"
    ]
    assert json.dumps(denied, sort_keys=True) == json.dumps(summary, sort_keys=True)


def test_tool_recipes_window_absent_without_usage_keeps_the_aggregate_line() -> None:
    registered = _window_recipe("aiworkhub.git.status")
    provider = _FoundationProvider(tool_recipes={"recipes": [registered]})

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    # The registry alone cannot say what RAN, so zero-count rows are not
    # invented: the window keeps the aggregate line, which says so itself.
    assert "records" not in recipes
    assert recipes["state"] == "measured"
    assert recipes["count"] == 1
    assert recipes["usage"]["state"] == "unknown"


def test_tool_recipes_window_store_usage_failure_degrades_like_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import tool_recipes_store as store

    store.put_recipe(tmp_path, _window_recipe("aiworkhub.git.status"))

    def refuse(*_args: object, **_kwargs: object) -> list:
        raise store.ToolRecipeStoreUnsupportedError("json1 is unavailable")

    monkeypatch.setattr(store, "usage_by_recipe", refuse)
    provider = dashboard.DashboardProvider(repo_root=tmp_path)

    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    # Exactly today's degradation: the panel keeps its registry count, the
    # usage section reports unknown, and no rows are published off a read that
    # failed. The refresh itself does not fail.
    assert recipes["state"] == "measured"
    assert recipes["count"] == 1
    assert recipes["usage"]["state"] == "unknown"
    assert "records" not in recipes


def test_tool_recipes_window_reads_a_real_store_through_its_public_writers(
    tmp_path: Path,
) -> None:
    """No doubles: the real writers feed the real readers.

    Every fixture above hands the projection a usage mapping it wrote itself,
    so none of them check that the keys the rows read are the keys
    ``usage_by_recipe`` actually emits. This one writes a temporary store
    through its OWN public writers and then compares the projected row against
    that function's output.
    """
    from aiworkhub import tool_recipes as tr
    from aiworkhub import tool_recipes_store as store

    ran = _window_recipe("aiworkhub.git.status", purpose="Report worktree status")
    idle = _window_recipe("aiworkhub.git.diff")
    never = _window_recipe("mined.legacy-probe", version="0.9.0")
    for recipe in (ran, idle, never):
        store.put_recipe(tmp_path, recipe)
    validated = tr.validate_invocation(ran, {})
    # Two receipts, one attributed and one not, so the row has to report the
    # attributed/unattributed split rather than a single total.
    store.put_receipt(
        tmp_path,
        tr.build_receipt(
            validated,
            actor=tr.ActorIdentity(
                kind=tr.ACTOR_KIND_MANAGER,
                provider="claude",
                session_id="session-1",
            ),
            returned_digest_bytes=4,
        ),
    )
    store.put_receipt(tmp_path, tr.build_receipt(validated, returned_digest_bytes=9))
    usage = store.usage_by_recipe(tmp_path)
    assert [row["recipe_id"] for row in usage] == [ran.id]

    provider = dashboard.DashboardProvider(repo_root=tmp_path)
    recipes = dashboard._coding_foundation_projections(provider, ownership="full")[
        "tool_recipes"
    ]

    rows = {row["id"]: row for row in recipes["records"]}
    assert set(rows) == {ran.id, idle.id, never.id}
    assert recipes["records_total"] == 3
    assert recipes["records_truncated"] is False

    row = rows[ran.id]
    measured = usage[0]
    assert row["status"] == "used"
    assert row["purpose"] == "Report worktree status"
    assert row["task_kind"] == ran.task_kind.value
    assert row["risk_class"] == ran.risk_class.value
    # Receipt-level and exactly the store's own numbers: two runs, one of them
    # attributable to one distinct actor.
    assert row["runs"] == measured["runs"] == 2
    assert row["distinct_actors"] == measured["distinct_actors"] == 1
    assert row["attributed_runs"] == measured["attributed_runs"] == 1
    assert row["unattributed_runs"] == measured["unattributed_runs"] == 1
    assert row["first_run_at"] == measured["first_run"] != ""
    assert row["last_run_at"] == measured["last_run"] != ""
    assert row["exit_distribution"] == measured["exit_distribution"]
    assert row["exit_distribution"] == {tr.EXIT_STATUS_NOT_EXECUTED: 2}

    for identity in (idle.id, never.id):
        assert rows[identity]["status"] == "never_used", identity
        assert rows[identity]["runs"] == 0, identity
        assert rows[identity]["distinct_actors"] == 0, identity
        assert rows[identity]["last_run_at"] == "", identity
