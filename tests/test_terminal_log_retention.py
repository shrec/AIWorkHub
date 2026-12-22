from __future__ import annotations

import gc
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from aiworkhub import task_store, terminal_log_retention


# A fixed far-future reference clock. Retention-age cutoffs derive from
# ``terminal_log_retention.now_utc()``, so freezing it here makes every
# just-written file (real mtime) already older than ``logs_days`` without ever
# mutating filesystem timestamps (os.utime is denied in the outer validation
# sandbox).
_FROZEN_NOW = datetime(2035, 1, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _freeze_retention_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal_log_retention, "now_utc", lambda: _FROZEN_NOW)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    readiness = task_store.storage_readiness(repo)
    now = "2026-01-01T00:00:00+00:00"
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,created_at,updated_at,completed_at,origin_thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("TASK_DONE", "runner", "topic", "finished", "done", "{}", now, now, now, "thread"),
        )
        conn.execute(
            "INSERT INTO tasks(task_id,runner,topic,status,worker_status,card_json,created_at,updated_at,origin_thread_id) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("TASK_REVIEW", "runner", "topic", "review", "review", "{}", now, now, "thread"),
        )
        conn.commit()
    finally:
        conn.close()
    return repo


def _run(repo: Path, request_id: str, task_id: str) -> None:
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    for suffix in terminal_log_retention._OWNED_SUFFIXES:
        path = process_root / f"{request_id}{suffix}"
        path.write_text(f"{request_id}\n", encoding="utf-8")
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "request_id": request_id,
            "task_id": task_id,
            "runner": "runner",
            "topic": "topic",
            "adapter_id": "codex_cli",
            "state": "exited",
            "finished_at": "2026-01-01T00:00:00+00:00",
        }) + "\n")
    ok, reason = task_store.append_usage_capture_event(
        repo,
        task_id,
        "runner",
        {
            "source": "task_mcp_launcher",
            "note": f"task_mcp_request:{request_id}",
            "usage_observed": False,
            "telemetry_reason": "provider_usage_report_not_observed",
        },
    )
    assert ok, reason


def test_preview_expires_all_old_finished_runs_and_protects_nonterminal_task(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(11):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")
    _run(repo, "f" * 32, "TASK_REVIEW")

    result = terminal_log_retention.preview(repo)

    assert result["dry_run"] is True
    assert result["repository_scoped"] is True
    assert result["candidate_count"] == 11
    assert {row["request_id"] for row in result["candidates"]} == {
        f"{index + 1:032x}" for index in range(11)
    }
    assert result["protected_count"] == 1
    assert (repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH).is_file()


def test_preview_classification_is_unchanged_by_a_dropped_packet_field(
    tmp_path: Path,
) -> None:
    """NF-2026-00637: dropping ``packet`` from the retained projection must not
    change any observable candidate/protected decision -- only the retained
    ledger's byte size changes."""

    repo = _repo(tmp_path)
    request_id = "1" * 32
    _run(repo, request_id, "TASK_DONE")
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "request_id": request_id,
                    "task_id": "TASK_DONE",
                    "runner": "runner",
                    "topic": "topic",
                    "adapter_id": "codex_cli",
                    "state": "exited",
                    "finished_at": "2026-01-01T00:00:00+00:00",
                    "packet": "p" * 8192,
                }
            )
            + "\n"
        )

    result = terminal_log_retention.preview(repo)

    assert result["candidate_count"] == 1
    assert {row["request_id"] for row in result["candidates"]} == {request_id}
    assert result["protected_count"] == 0


def test_preview_is_paginated_but_digest_covers_full_candidate_set(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(75):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")

    first = terminal_log_retention.preview(repo, limit=20)
    second = terminal_log_retention.preview(repo, cursor=20, limit=20)
    summary = terminal_log_retention.preview(repo, include_candidates=False)

    assert first["candidate_count"] == 75
    assert first["candidate_total"] == 75
    assert first["returned_count"] == 20
    assert first["next_cursor"] == 20
    assert second["cursor"] == 20
    assert second["returned_count"] == 20
    assert first["preview_digest"] == second["preview_digest"]
    assert "candidates" not in summary
    assert summary["candidate_total"] == 75


def test_latest_rows_uses_incremental_ledger_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path)
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{}\n", encoding="utf-8")
    request_id = "a" * 32
    projected = {
        request_id: {"request_id": request_id, "state": "exited"},
        "not-a-request": {"request_id": "not-a-request", "state": "exited"},
    }
    def _fake_latest_events(_path, *, drop_fields=(), keep_fields=()):
        assert drop_fields == (), "retention folds a keep_fields projection"
        assert set(keep_fields) >= {
            "request_id", "task_id", "runner", "state",
            "adapter_id", "topic", "model", "finished_at",
        }, "every field the retention callers read must be kept"
        return projected

    monkeypatch.setattr(
        terminal_log_retention.process_event_ledger,
        "latest_events",
        _fake_latest_events,
    )
    monkeypatch.setattr(
        terminal_log_retention.process_event_ledger,
        "iter_events",
        lambda _path: (_ for _ in ()).throw(AssertionError("full replay used")),
    )

    assert terminal_log_retention._latest_rows(repo) == {
        request_id: projected[request_id]
    }


def test_policy_enforcement_deletes_decided_output_without_a_batch(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    request_id = "1" * 32
    _run(repo, request_id, "TASK_DONE")

    result = terminal_log_retention.enforce(repo)

    assert result["status"] == "completed"
    assert result["deleted"] == 1
    assert result["deleted_files"] == 4
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    assert not (process_root / f"{request_id}.stdout.log").exists()
    assert terminal_log_retention.list_batches(repo)["count"] == 0


def test_preview_accounts_for_orphan_request_files_and_legacy_store(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    orphan_id = "a" * 32
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    orphan = process_root / f"{orphan_id}.stdout.log"
    orphan.write_bytes(b"o" * 3072)
    legacy = repo / terminal_log_retention.LEGACY_PROCESS_FILES_RELATIVE_PATH
    legacy.mkdir(parents=True)
    (legacy / "old.stdout.log").write_bytes(b"l" * 4096)

    result = terminal_log_retention.preview(repo)

    assert result["orphan_file_count"] == 1
    assert result["orphan_file_bytes"] == 3072
    assert result["legacy_current_bytes"] >= 4096
    assert result["legacy_status"] == "present_unmanaged"
    assert result["current_bytes"] >= 7168
    # The aged orphan is a candidate; the legacy store stays protected.
    assert result["candidate_count"] == 1
    assert result["protected_count"] == 1


def test_preview_expresses_orphan_age_without_mtime_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    orphan_id = "b" * 32
    orphan_path = process_root / f"{orphan_id}.stdout.log"
    orphan_path.write_bytes(b"old")

    # An aged orphan (mtime well before the frozen cutoff) is a deletion candidate.
    aged = terminal_log_retention.preview(repo)
    assert aged["candidate_count"] == 1
    assert {row["request_id"] for row in aged["candidates"]} == {orphan_id}
    assert aged["protected_count"] == 0

    # A recent orphan (clock pinned at real write time) is protected with the
    # retention-age-not-met reason instead.
    monkeypatch.setattr(
        terminal_log_retention, "now_utc", lambda: datetime.now(timezone.utc)
    )
    recent = terminal_log_retention.preview(repo)
    assert recent["candidate_count"] == 0
    assert {row["reason"] for row in recent["protected"]} == {
        "orphan_retention_age_not_met"
    }


def test_aged_legacy_store_is_protected_without_usage_receipts(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    legacy = repo / "logs" / "processes"
    legacy.mkdir(parents=True)
    payload = legacy / "old.stdout.log"
    payload.write_bytes(b"legacy" * 1024)

    preview = terminal_log_retention.preview(repo)
    assert preview["legacy_candidate"] is None
    assert preview["candidate_count"] == 0
    assert preview["protected_count"] == 1
    assert payload.read_bytes() == b"legacy" * 1024


def test_usage_capture_backfill_is_idempotent_and_unblocks_retention(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    request_id = "d" * 32
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    for suffix in terminal_log_retention._OWNED_SUFFIXES:
        path = process_root / f"{request_id}{suffix}"
        path.write_text(
            '{"type":"result","usage":{"input_tokens":7,"output_tokens":3}}\n'
            if suffix == ".stdout.log" else "run\n",
            encoding="utf-8",
        )
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "TASK_DONE",
        "runner": "runner",
        "topic": "topic",
        "adapter_id": "codex_cli",
        "model": "codex",
        "state": "exited",
    }) + "\n", encoding="utf-8")

    before = terminal_log_retention.preview(repo)
    assert before["candidate_count"] == 0
    assert before["protected_count"] == 1

    first = terminal_log_retention.backfill_usage_capture(repo, confirm=True)
    second = terminal_log_retention.backfill_usage_capture(repo, confirm=True)
    assert first["recorded"] == 1
    assert second["recorded"] == 0
    assert second["already_recorded"] == 1

    after = terminal_log_retention.preview(repo)
    assert after["candidate_count"] == 1
    usage = task_store.list_usage_events(repo)
    assert usage[0]["total_tokens"] == 10


def test_usage_capture_backfill_records_the_attempt_time_not_the_backfill_instant(
    tmp_path: Path,
) -> None:
    """retries-5: the backfill row's created_at is the backfill instant, so the
    payload carries attempt_recorded_at from the run's own evidence -- the
    supervisor's finished epoch, else the ledger row's finished_at, else the
    claim_start event for that exact request -- and is empty when none exist."""
    repo = _repo(tmp_path)
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    cases = {
        "a" * 32: {"supervisor": {"state": "exited", "exit_code": 0, "finished_at_epoch": 1754182800.5}, "finished_at": "2026-08-03T02:00:00+00:00"},
        "b" * 32: {"supervisor": {"state": "exited", "exit_code": 0}, "finished_at": "2026-08-03T02:00:00+00:00"},
        "c" * 32: {"supervisor": "not-json", "finished_at": ""},
        "d" * 32: {"supervisor": "not-json", "finished_at": ""},
    }
    with ledger.open("a", encoding="utf-8") as handle:
        for request_id, spec in cases.items():
            for suffix in terminal_log_retention._OWNED_SUFFIXES:
                path = process_root / f"{request_id}{suffix}"
                if suffix == ".stdout.log":
                    path.write_text(
                        '{"type":"result","usage":{"input_tokens":7,"output_tokens":3}}\n',
                        encoding="utf-8",
                    )
                elif suffix == ".supervisor.json":
                    supervisor = spec["supervisor"]
                    path.write_text(
                        json.dumps(supervisor) if isinstance(supervisor, dict) else supervisor,
                        encoding="utf-8",
                    )
                else:
                    path.write_text("run\n", encoding="utf-8")
            row = {
                "request_id": request_id,
                "task_id": "TASK_DONE",
                "runner": "runner",
                "topic": "topic",
                "adapter_id": "codex_cli",
                "model": "codex",
                "state": "exited",
            }
            if spec["finished_at"]:
                row["finished_at"] = spec["finished_at"]
            handle.write(json.dumps(row) + "\n")
    readiness = task_store.storage_readiness(repo)
    conn = sqlite3.connect(readiness.canonical_db)
    try:
        conn.execute(
            "INSERT INTO task_events(task_id,event,runner,payload_json,created_at) "
            "VALUES(?,?,?,?,?)",
            (
                "TASK_DONE", "claim_start", "runner",
                json.dumps({"runner": "runner", "topic": "topic", "request_id": "c" * 32}),
                "2026-08-03T01:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    result = terminal_log_retention.backfill_usage_capture(repo, confirm=True)

    assert result["recorded"] == 4
    recorded = {
        event["note"].removeprefix("task_mcp_request:"): event
        for event in task_store.list_usage_events(repo)
    }
    assert recorded["a" * 32]["attempt_recorded_at"] == datetime.fromtimestamp(
        1754182800.5, tz=timezone.utc
    ).isoformat()
    assert recorded["b" * 32]["attempt_recorded_at"] == "2026-08-03T02:00:00+00:00"
    assert recorded["c" * 32]["attempt_recorded_at"] == "2026-08-03T01:00:00+00:00"
    assert recorded["d" * 32]["attempt_recorded_at"] == ""
    for event in recorded.values():
        assert event["total_tokens"] == 10
        assert event["created_at"] != event["attempt_recorded_at"]


def test_terminal_log_quarantine_restore_and_explicit_purge_gate(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(11):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")
    preview = terminal_log_retention.preview(repo)

    moved = terminal_log_retention.quarantine(
        repo, preview_digest=preview["preview_digest"], confirm=True
    )

    assert moved["quarantined"] == 44
    request_id = preview["candidates"][0]["request_id"]
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    assert not (process_root / f"{request_id}.stdout.log").exists()
    assert (repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH).is_file()
    batches = terminal_log_retention.list_batches(repo)
    assert batches["count"] == 1

    with pytest.raises(terminal_log_retention.TerminalLogRetentionError, match="retention_undo_window_active"):
        terminal_log_retention.purge(repo, batch_id=moved["batch_id"], confirm=True)
    restored = terminal_log_retention.restore(repo, batch_id=moved["batch_id"], confirm=True)
    assert restored["restored"] == 44
    assert (process_root / f"{request_id}.stdout.log").is_file()


def test_quarantine_publishes_manifest_a_constant_number_of_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF-2026-00642: the manifest is rewritten+fsynced a bounded, constant
    number of times per batch -- never once per candidate."""

    def _write_count_for(n: int) -> int:
        case_root = tmp_path / f"case-{n}"
        case_root.mkdir()
        repo = _repo(case_root)
        for index in range(n):
            _run(repo, f"{index + 1:032x}", "TASK_DONE")
        preview = terminal_log_retention.preview(repo)
        assert preview["candidate_count"] == n

        calls: list[Path] = []
        real_atomic_json = terminal_log_retention._atomic_json

        def counted(path: Path, value: object) -> None:
            calls.append(path)
            real_atomic_json(path, value)

        with monkeypatch.context() as patch:
            patch.setattr(terminal_log_retention, "_atomic_json", counted)
            result = terminal_log_retention.quarantine(
                repo, preview_digest=preview["preview_digest"], confirm=True
            )
        assert result["quarantined"] == n * 4
        return len(calls)

    small = _write_count_for(3)
    large = _write_count_for(40)

    assert small == 2
    assert large == 2


def test_terminal_log_quarantine_accepts_zero_byte_stream(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(11):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")
    preview = terminal_log_retention.preview(repo)
    request_id = preview["candidates"][0]["request_id"]
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    empty_stream = process_root / f"{request_id}.stderr.log"
    empty_stream.write_bytes(b"")

    preview = terminal_log_retention.preview(repo)
    moved = terminal_log_retention.quarantine(
        repo, preview_digest=preview["preview_digest"], confirm=True
    )

    assert moved["quarantined"] == 44
    assert not empty_stream.exists()
    batch = (
        repo
        / terminal_log_retention.QUARANTINE_RELATIVE_PATH
        / moved["batch_id"]
    )
    assert (batch / request_id / empty_stream.name).is_file()


def test_enforce_purges_expired_batch_beyond_bounded_ui_window(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    quarantine = repo / terminal_log_retention.QUARANTINE_RELATIVE_PATH
    quarantine.mkdir(parents=True, exist_ok=True)
    repo_id = terminal_log_retention._repo_id(repo)

    def write_batch(batch_id: str, deadline: str) -> Path:
        batch = quarantine / batch_id
        batch.mkdir()
        (batch / "payload.log").write_text("x", encoding="utf-8")
        terminal_log_retention._atomic_json(
            batch / terminal_log_retention.MANIFEST_NAME,
            {
                "schema_id": terminal_log_retention.SCHEMA_ID,
                "repo_id": repo_id,
                "batch_id": batch_id,
                "created_at": "2034-01-01T00:00:00+00:00",
                "restore_deadline": deadline,
                # Operator batches keep their deadline; source-less ones are swept early.
                "source": "manual",
                "status": "quarantined",
                "quarantined_bytes": 1,
                "items": [
                    {
                        "request_id": "a" * 32,
                        "state": "quarantined",
                        "files": [],
                    }
                ],
            },
        )
        return batch

    expired = write_batch(
        "l20200101T000000-000000000000", "2030-01-01T00:00:00+00:00"
    )
    for index in range(100):
        write_batch(
            f"l20340101T000000-{index:012x}", "2040-01-01T00:00:00+00:00"
        )

    # The operator-facing listing is deliberately bounded and cannot see the
    # older entry. Automatic enforcement must still scan every deadline.
    listed = terminal_log_retention.list_batches(repo)
    assert listed["count"] == 100
    assert all(row["batch_id"] != expired.name for row in listed["batches"])

    result = terminal_log_retention.enforce(repo)

    assert result["purged_batches"] == 1
    assert result["purged_bytes"] == 1
    assert result["next_deadline"] == "2040-01-01T00:00:00+00:00"
    assert not expired.exists()


def test_stale_preview_and_symlink_swap_fail_closed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(11):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")
    preview = terminal_log_retention.preview(repo)
    request_id = preview["candidates"][0]["request_id"]
    target = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH / f"{request_id}.stdout.log"
    target.unlink()
    try:
        target.symlink_to(repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH)
    except OSError as exc:
        # The AppContainer validation lane lacks the symlink privilege
        # (WinError 1314); the content-swap test below drives the same
        # stale-preview refusal without it.
        pytest.skip(f"symlink privilege unavailable: {exc}")

    with pytest.raises(terminal_log_retention.TerminalLogRetentionError, match="terminal_log_preview_stale"):
        terminal_log_retention.quarantine(
            repo, preview_digest=preview["preview_digest"], confirm=True
        )


def test_stale_preview_after_content_swap_fails_closed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for index in range(11):
        _run(repo, f"{index + 1:032x}", "TASK_DONE")
    preview = terminal_log_retention.preview(repo)
    request_id = preview["candidates"][0]["request_id"]
    target = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH / f"{request_id}.stdout.log"
    target.write_bytes(target.read_bytes() + b"swapped after preview\n")

    with pytest.raises(terminal_log_retention.TerminalLogRetentionError, match="terminal_log_preview_stale"):
        terminal_log_retention.quarantine(
            repo, preview_digest=preview["preview_digest"], confirm=True
        )


# --- S1 janitor C3: decided logs are deleted directly ------------------------


def _process_names(repo: Path) -> set[str]:
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    return {path.name for path in process_root.iterdir() if path.is_file()}


def _quarantine_entries(repo: Path) -> list[str]:
    qroot = repo / terminal_log_retention.QUARANTINE_RELATIVE_PATH
    return sorted(path.name for path in qroot.iterdir()) if qroot.exists() else []


def test_enforce_deletes_decided_logs_and_keeps_review_task_logs(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    done_id = "1" * 32
    review_id = "2" * 32
    _run(repo, done_id, "TASK_DONE")
    _run(repo, review_id, "TASK_REVIEW")

    result = terminal_log_retention.enforce(repo)

    assert result["status"] == "completed"
    assert result["deleted"] == 1
    assert result["deleted_files"] == len(terminal_log_retention._OWNED_SUFFIXES)
    assert result["delete_errors"] == []
    names = _process_names(repo)
    assert not any(name.startswith(done_id) for name in names)
    assert {
        f"{review_id}{suffix}" for suffix in terminal_log_retention._OWNED_SUFFIXES
    } <= names
    # Deleted directly: no quarantine batch is opened.
    assert _quarantine_entries(repo) == []


def test_enforce_backfills_uncaptured_usage_then_deletes_in_the_same_pass(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    request_id = "d" * 32
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    for suffix in terminal_log_retention._OWNED_SUFFIXES:
        (process_root / f"{request_id}{suffix}").write_text(
            '{"type":"result","usage":{"input_tokens":7,"output_tokens":3}}\n'
            if suffix == ".stdout.log" else "run\n",
            encoding="utf-8",
        )
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({
        "request_id": request_id,
        "task_id": "TASK_DONE",
        "runner": "runner",
        "topic": "topic",
        "adapter_id": "codex_cli",
        "model": "codex",
        "state": "exited",
    }) + "\n", encoding="utf-8")

    result = terminal_log_retention.enforce(repo)

    assert result["usage_backfill"]["recorded"] == 1
    assert result["deleted"] == 1
    assert _process_names(repo) == set()
    assert task_store.list_usage_events(repo)[0]["total_tokens"] == 10


def test_enforce_deletes_only_aged_orphans_and_never_the_legacy_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    orphan = process_root / f"{'b' * 32}.stdout.log"
    orphan.write_bytes(b"orphan")
    legacy = repo / "logs" / "processes" / "old.stdout.log"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")

    # Younger than logs_days (clock pinned at real write time): kept.
    with monkeypatch.context() as patch:
        patch.setattr(
            terminal_log_retention, "now_utc", lambda: datetime.now(timezone.utc)
        )
        young = terminal_log_retention.enforce(repo)
    assert young["deleted"] == 0
    assert orphan.is_file()

    # Older than logs_days (frozen far-future clock): deleted.
    aged = terminal_log_retention.enforce(repo)
    assert aged["deleted"] == 1
    assert not orphan.exists()
    assert legacy.read_bytes() == b"legacy"


def _write_log_batch(repo: Path, batch_id: str, *, deadline: str, source: str | None) -> Path:
    batch = repo / terminal_log_retention.QUARANTINE_RELATIVE_PATH / batch_id
    (batch / ("a" * 32)).mkdir(parents=True)
    (batch / ("a" * 32) / f"{'a' * 32}.stdout.log").write_text("x", encoding="utf-8")
    manifest: dict[str, object] = {
        "schema_id": terminal_log_retention.SCHEMA_ID,
        "repo_id": terminal_log_retention._repo_id(repo),
        "batch_id": batch_id,
        "created_at": "2034-01-01T00:00:00+00:00",
        "restore_deadline": deadline,
        "status": "quarantined",
        "quarantined_bytes": 1,
        "items": [{"request_id": "a" * 32, "state": "quarantined", "files": []}],
    }
    if source is not None:
        manifest["source"] = source
    (batch / terminal_log_retention.MANIFEST_NAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return batch


def test_enforce_purges_sourceless_batch_early_and_keeps_manual_batch(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    automatic = _write_log_batch(
        repo, "l20340101T000000-00000000000a",
        deadline="2040-01-01T00:00:00+00:00", source=None,
    )
    manual = _write_log_batch(
        repo, "l20340101T000000-00000000000b",
        deadline="2040-01-01T00:00:00+00:00", source="manual",
    )

    result = terminal_log_retention.enforce(repo)

    assert result["purged_batches"] == 1
    assert not automatic.exists()
    assert manual.is_dir()
    assert result["next_deadline"] == "2040-01-01T00:00:00+00:00"


def test_operator_quarantine_stamps_manual_source(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _run(repo, "1" * 32, "TASK_DONE")
    preview = terminal_log_retention.preview(repo)

    moved = terminal_log_retention.quarantine(
        repo, preview_digest=preview["preview_digest"], confirm=True
    )

    batch = repo / terminal_log_retention.QUARANTINE_RELATIVE_PATH / moved["batch_id"]
    manifest = json.loads((batch / terminal_log_retention.MANIFEST_NAME).read_text())
    assert manifest["source"] == "manual"


def test_pool_size_one_and_default_pool_delete_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _sweep(case: str, workers: int) -> tuple[dict[str, object], set[str]]:
        case_root = tmp_path / case
        case_root.mkdir()
        repo = _repo(case_root)
        for index in range(6):
            _run(repo, f"{index + 1:032x}", "TASK_DONE")
        _run(repo, "f" * 32, "TASK_REVIEW")
        with monkeypatch.context() as patch:
            patch.setattr(terminal_log_retention, "_delete_worker_count", lambda: workers)
            result = terminal_log_retention.enforce(repo)
        summary = {
            key: result[key]
            for key in ("deleted", "deleted_files", "deleted_bytes", "delete_errors")
        }
        return summary, _process_names(repo)

    sequential = _sweep("sequential", 1)
    pooled = _sweep("pooled", 4)

    assert sequential == pooled
    assert sequential[0]["deleted"] == 6
    assert terminal_log_retention._delete_worker_count() >= 1


# --- NF-2026-01360: relaunch files age out with their run ---------------------


def _relaunch_names(request_id: str) -> set[str]:
    # Exact names: process_launcher_launch_isolated.relaunch_input_paths and the
    # ``<rid>.attempt1<suffix>`` rotation in _retry_claude_auth_refresh.
    return {
        f"{request_id}.prompt",
        f"{request_id}.relaunch-spec.json",
        f"{request_id}.attempt1.stdout.log",
        f"{request_id}.attempt1.stderr.log",
        f"{request_id}.attempt1.supervisor.json",
    }


def test_enforce_deletes_relaunch_files_with_the_decided_run(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    done_id = "1" * 32
    review_id = "2" * 32
    _run(repo, done_id, "TASK_DONE")
    _run(repo, review_id, "TASK_REVIEW")
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    for name in _relaunch_names(done_id) | _relaunch_names(review_id):
        (process_root / name).write_text("relaunch\n", encoding="utf-8")
    # Similar names no run owns: never inventoried, never deleted.
    lookalikes = {
        f"{done_id}.attempt2.stdout.log",
        f"{done_id}.prompt.bak",
        f"{done_id[:-1]}.prompt",
    }
    for name in lookalikes:
        (process_root / name).write_text("other\n", encoding="utf-8")

    result = terminal_log_retention.enforce(repo)

    assert result["status"] == "completed"
    assert result["deleted"] == 1
    assert result["deleted_files"] == len(terminal_log_retention._OWNED_SUFFIXES) + len(
        _relaunch_names(done_id)
    )
    assert result["delete_errors"] == []
    names = _process_names(repo)
    assert not any(name.startswith(done_id) and name not in lookalikes for name in names)
    assert _relaunch_names(review_id) <= names
    assert lookalikes <= names


# --- NF-2026-01362: the enforcement lock is per repository --------------------


def test_enforce_lock_is_scoped_to_one_repository(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    repo_a = _repo(tmp_path / "a")
    repo_b = _repo(tmp_path / "b")
    _run(repo_b, "1" * 32, "TASK_DONE")

    holder = terminal_log_retention._repository_enforcement_lock(repo_a.resolve())
    assert holder.lock.acquire(blocking=False)
    try:
        assert terminal_log_retention.enforce(repo_a)["status"] == "already_running"
        other = terminal_log_retention.enforce(repo_b)
        assert other["status"] == "completed"
        assert other["deleted"] == 1
        assert terminal_log_retention.enforce(repo_a)["status"] == "already_running"
    finally:
        holder.lock.release()

    assert terminal_log_retention.enforce(repo_a)["status"] == "completed"
    # The map holds an entry only while someone references it.
    del holder
    gc.collect()
    assert str(repo_a.resolve()) not in terminal_log_retention._enforcement_locks
    assert str(repo_b.resolve()) not in terminal_log_retention._enforcement_locks


# --- NF-2026-02978: every per-request launcher file ages out with its run -----

# The exact names the launcher writes beside a request's logs, each taken from
# its writer: ``cancel_path``, ``spec_path`` and the bridge ``stderr_path`` /
# read-layer ``plan_path`` in process_launcher_launch_isolated,
# ``_terminal_authority_grant_path`` in process_launcher, plus the owned
# ``MARKER_SUFFIX`` and ``PRE_PROVIDER_FAILURE_SUFFIX`` constants (asserted below).
_LAUNCHER_FILE_SUFFIXES = (
    ".worker-mcp.stderr.log",
    ".cancel.json",
    ".pre_provider_failure.json",
    ".terminal-authority.json",
    ".supervisor-spec.json",
    ".read-layer.json",
    ".reserved-cancel.json",
)
# ``<rid>.resume-miss<suffix>`` and ``<rid>.attempt1.cancel.json`` rotations.
_ROTATED_FILE_SUFFIXES = (
    ".resume-miss.supervisor.json",
    ".resume-miss.stdout.log",
    ".resume-miss.stderr.log",
    ".resume-miss.cancel.json",
    ".attempt1.cancel.json",
)


def _launcher_names(request_id: str) -> set[str]:
    return {f"{request_id}{suffix}" for suffix in _LAUNCHER_FILE_SUFFIXES + _ROTATED_FILE_SUFFIXES}


def test_owned_request_id_matches_every_launcher_written_suffix() -> None:
    request_id = "a1" * 16
    for suffix in _LAUNCHER_FILE_SUFFIXES + _ROTATED_FILE_SUFFIXES:
        assert terminal_log_retention._owned_request_id(f"{request_id}{suffix}") == request_id
    # The ``.stderr.log`` suffix must not swallow a name whose stem is not an id.
    for lookalike in (
        f"{request_id}.worker-mcp.stdout.log",
        f"{request_id}.cancel.json.bak",
        f"{request_id[:-1]}.cancel.json",
        f"{request_id}.attempt2.cancel.json",
        f"{request_id}.resume-miss.request.json",
        "worker-mcp.stderr.log",
    ):
        assert terminal_log_retention._owned_request_id(lookalike) == ""


def test_launcher_suffixes_equal_the_owning_writers() -> None:
    from aiworkhub import process_launcher_ext12
    from aiworkhub.recipes import request_log_tail

    owned = set(terminal_log_retention._ALL_OWNED_SUFFIXES)
    assert process_launcher_ext12.MARKER_SUFFIX in owned
    assert request_log_tail.PRE_PROVIDER_FAILURE_SUFFIX in owned
    assert set(_LAUNCHER_FILE_SUFFIXES + _ROTATED_FILE_SUFFIXES) <= owned
    # Nothing is invented: the launcher-written set is exactly the declared one.
    assert set(terminal_log_retention._LAUNCHER_SUFFIXES) == set(_LAUNCHER_FILE_SUFFIXES)


def test_enforce_deletes_launcher_files_with_the_decided_run(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    done_id = "3" * 32
    review_id = "4" * 32
    _run(repo, done_id, "TASK_DONE")
    _run(repo, review_id, "TASK_REVIEW")
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    for name in _launcher_names(done_id) | _launcher_names(review_id):
        (process_root / name).write_text("launcher\n", encoding="utf-8")
    lookalikes = {
        f"{done_id}.worker-mcp.stdout.log",
        f"{done_id}.cancel.json.bak",
        f"{done_id[:-1]}.cancel.json",
    }
    for name in lookalikes:
        (process_root / name).write_text("other\n", encoding="utf-8")

    result = terminal_log_retention.enforce(repo)

    assert result["status"] == "completed"
    assert result["deleted"] == 1
    assert result["deleted_files"] == len(terminal_log_retention._OWNED_SUFFIXES) + len(
        _launcher_names(done_id)
    )
    assert result["delete_errors"] == []
    names = _process_names(repo)
    assert not any(name.startswith(done_id) and name not in lookalikes for name in names)
    # An undecided (review) run keeps every one of its files.
    assert _launcher_names(review_id) <= names
    assert lookalikes <= names


def test_enforce_keeps_launcher_files_of_a_run_with_no_terminal_event(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    live_id = "5" * 32
    process_root = repo / terminal_log_retention.PROCESS_FILES_RELATIVE_PATH
    process_root.mkdir(parents=True, exist_ok=True)
    ledger = repo / terminal_log_retention.PROCESS_LOG_RELATIVE_PATH
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps({
            "request_id": live_id,
            "task_id": "TASK_DONE",
            "runner": "runner",
            "topic": "topic",
            "adapter_id": "codex_cli",
            "state": "running",
        }) + "\n",
        encoding="utf-8",
    )
    kept = _launcher_names(live_id) | {
        f"{live_id}{suffix}" for suffix in terminal_log_retention._OWNED_SUFFIXES
    }
    for name in kept:
        (process_root / name).write_text("live\n", encoding="utf-8")

    result = terminal_log_retention.enforce(repo)

    assert result["deleted"] == 0
    assert kept <= _process_names(repo)
