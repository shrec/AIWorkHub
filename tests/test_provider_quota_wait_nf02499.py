"""NF-2026-02499: a recoverable provider quota refusal parks the card until the
reported reset (``transient_retry.kind == quota_wait``) and auto-resumes.

Measured: four Claude cards hit a weekly usage limit (429 usage_limit_reached,
"resets 4pm (UTC)"), spent the three-attempt transient budget inside ~7 minutes,
fell through to blocked/launch_failed and sat ~16.5 h until a manager requeued
each one by hand.  These tests pin the quota wait that replaces that path.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

autolaunch = importlib.import_module("aiworkhub.dependency_autolaunch")
hub_resource_queue = importlib.import_module("aiworkhub.hub_resource_queue")
provider_failures = importlib.import_module("aiworkhub.process_launcher_provider_failures")
task_store = importlib.import_module("aiworkhub.task_store")

# The reported reset ("resets 4pm (UTC)") and the instant the refusal arrived.
RESET = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
REFUSED_AT = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)
JITTER = timedelta(seconds=task_store.QUOTA_WAIT_JITTER_MAX_SECONDS)
# NF-2026-02996: the first refusal's park is capped, whatever reset it reports.
FIRST_PARK = REFUSED_AT + timedelta(seconds=task_store.QUOTA_FIRST_PARK_MAX_S)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    return repo


def _db(root: Path) -> Path:
    return task_store.storage_readiness(root).canonical_db


def _insert_processing_card(
    root: Path,
    task_id: str,
    *,
    runner: str,
    topic: str = "task_mcp",
    attempts: int = 0,
    request_id: str = "",
    extra: dict | None = None,
) -> None:
    """A card already claimed and running, exactly as a real launch leaves it."""
    stamp = "2026-12-01T00:00:00+00:00"
    card = {
        "task_id": task_id,
        "runner": runner,
        "topic": topic,
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": runner,
        "adapter": "claude_cli",
        "model": "claude-opus-5-5",
        "origin_thread_id": f"thread_{task_id.lower()}",
        "coordinator_provider": "codex",
        "transient_retry_attempts": attempts,
        "claim_epoch": 2,
        **({"launch_request_id": request_id} if request_id else {}),
        **(extra or {}),
    }
    conn = sqlite3.connect(_db(root))
    try:
        conn.execute(
            "INSERT INTO tasks (task_id, runner, topic, status, worker_status, "
            "claimed_by, card_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_id, runner, topic, "processing", "claimed", runner,
             json.dumps(card, sort_keys=True), stamp, stamp),
        )
        conn.commit()
    finally:
        conn.close()


def _card(root: Path, task_id: str) -> dict:
    conn = sqlite3.connect(_db(root))
    try:
        row = conn.execute(
            "SELECT status, worker_status, card_json FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
    finally:
        conn.close()
    card = json.loads(row[2])
    card["_status"], card["_worker_status"] = row[0], row[1]
    return card


def _reclaim(root: Path, task_id: str, runner: str) -> None:
    """The relaunch claim: the parked card is running again, card untouched."""
    conn = sqlite3.connect(_db(root))
    try:
        card = json.loads(
            conn.execute("SELECT card_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]
        )
        card.update(status="processing", worker_status="claimed", claimed_by=runner)
        conn.execute(
            "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=?, "
            "card_json=? WHERE task_id=?",
            (runner, json.dumps(card, sort_keys=True), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _park(
    root: Path,
    task_id: str,
    runner: str,
    *,
    refusal_kind: str = "quota_exhausted",
    reset_at: str = "",
    retry_after_seconds: int | None = None,
    provider: str = "claude",
    now: datetime = REFUSED_AT,
    request_id: str = "",
) -> tuple[bool, str]:
    return task_store.mark_transient_retry(
        root,
        task_id,
        runner=runner,
        reason="provider_429_usage_limit_reached",
        request_id=request_id,
        refusal_kind=refusal_kind,
        reset_at=reset_at,
        retry_after_seconds=retry_after_seconds,
        provider=provider,
        now=now,
    )


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _quota_events(root: Path) -> list[dict]:
    conn = sqlite3.connect(_db(root))
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM provider_quota_events ORDER BY event_id")
        ]
    finally:
        conn.close()


def _callback_outbox_rows(root: Path) -> int:
    conn = sqlite3.connect(_db(root))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM callback_outbox").fetchone()[0])
    except sqlite3.OperationalError as exc:
        assert "no such table" in str(exc)
        return 0
    finally:
        conn.close()


def _fake_launch(root: Path, calls: list[tuple[str, str, str]]):
    """``core.claim_start_exact``'s compare-and-update, as the nf01438 tests use."""

    def launch(task_id: str, runner: str, topic: str, request_id: str) -> dict:
        calls.append((task_id, runner, topic))
        conn = sqlite3.connect(_db(root))
        try:
            cur = conn.execute(
                "UPDATE tasks SET status='processing', worker_status='claimed', claimed_by=? "
                "WHERE task_id=? AND runner=? AND topic=? AND status='pending' "
                "AND worker_status='unclaimed'",
                (runner, task_id, runner, topic),
            )
            conn.commit()
            return {"ok": cur.rowcount == 1}
        finally:
            conn.close()

    return launch


# --- (1) a recoverable refusal with a reported reset parks the card -------- #


def test_reported_reset_parks_card_until_reset_plus_bounded_jitter(tmp_path):
    root = _init_repo(tmp_path)
    predecessor = {"request_id": "req-0", "claim_epoch": 1, "overlay_sha256": "ab" * 32}
    _insert_processing_card(
        root, "Q1", runner="runner_q1", attempts=1, request_id="req-1",
        extra={"rework_predecessor": predecessor},
    )

    ok, state = _park(
        root, "Q1", "runner_q1", reset_at="2026-12-07T16:00:00Z", request_id="req-1",
    )

    assert (ok, state) == (True, "pending")
    card = _card(root, "Q1")
    assert (card["_status"], card["_worker_status"]) == ("pending", "unclaimed")
    resume = _instant(card["retry_not_before"])
    # NF-2026-02996: the first refusal parks at most QUOTA_FIRST_PARK_MAX_S,
    # never straight to a reset hours ahead; the reported reset is still kept.
    assert FIRST_PARK <= resume <= FIRST_PARK + JITTER < RESET
    transient = card["transient_retry"]
    assert transient["kind"] == task_store.QUOTA_WAIT_KIND == "quota_wait"
    assert transient["resume_at"] == card["retry_not_before"]
    assert transient["provider"] == "claude"
    assert transient["refusal_kind"] == "quota_exhausted"
    assert _instant(transient["reset_at"]) == RESET
    assert transient["reset_reported"] is True
    # The count budget is untouched: a quota wait is not a failed attempt.
    assert card["transient_retry_attempts"] == 1
    assert transient["count_attempts"] == 1
    # Task identity, runner and the rework predecessor carry exactly as before;
    # the carry derivation was never refused for budget.
    assert card["task_id"] == "Q1" and card["runner"] == "runner_q1"
    assert card["rework_predecessor"] == predecessor
    assert transient["predecessor_carry"] != "transient_retry_budget_exhausted"
    assert "blocker_reason" not in card and "terminal_substatus" not in card


def test_quota_wait_spends_no_count_budget_even_when_budget_is_spent(tmp_path):
    root = _init_repo(tmp_path)
    budget = task_store.TRANSIENT_RETRY_BUDGET
    _insert_processing_card(root, "Q2", runner="runner_q2", attempts=budget)

    ok, state = _park(root, "Q2", "runner_q2", reset_at="2026-12-07T16:00:00Z")

    assert (ok, state) == (True, "pending")
    card = _card(root, "Q2")
    assert card["transient_retry_attempts"] == budget
    # Still inside the shape the transient-retry reconciler selects on.
    assert autolaunch._transient_retry_state(card) == (budget, budget)


def test_retry_after_without_reset_at_parks_for_retry_after_plus_jitter(tmp_path):
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "Q3", runner="runner_q3")

    ok, _ = _park(root, "Q3", "runner_q3", refusal_kind="rate_limited", retry_after_seconds=900)

    assert ok
    resume = _instant(_card(root, "Q3")["retry_not_before"])
    window = REFUSED_AT + timedelta(seconds=900)
    assert window <= resume <= window + JITTER


def test_three_cards_on_one_reset_window_enqueue_exactly_one_callback(tmp_path):
    root = _init_repo(tmp_path)
    for index, task_id in enumerate(("QA", "QB", "QC")):
        _insert_processing_card(root, task_id, runner=f"runner_{task_id.lower()}")
        ok, _ = _park(
            root, task_id, f"runner_{task_id.lower()}",
            reset_at="2026-12-07T16:00:00Z",
            now=REFUSED_AT + timedelta(minutes=17 * index),
        )
        assert ok

    events = _quota_events(root)
    assert len(events) == 1
    [event] = events
    assert event["provider"] == "claude"
    assert event["callback_state"] == "pending"
    assert json.loads(event["task_ids_json"]) == ["QA", "QB", "QC"]
    assert event["parked_total"] == 3
    assert {
        _card(root, task_id)["transient_retry"]["quota_event_id"] for task_id in ("QA", "QB", "QC")
    } == {event["event_id"]}
    # No per-card manager wake: the auto-resume owes nothing until review/failure.
    assert _callback_outbox_rows(root) == 0

    # A different provider, or a different reset window, is its own event.
    _insert_processing_card(root, "QD", runner="runner_qd")
    _park(root, "QD", "runner_qd", reset_at="2026-12-07T16:00:00Z", provider="codex")
    _insert_processing_card(root, "QE", runner="runner_qe")
    _park(root, "QE", "runner_qe", reset_at="2026-12-08T16:00:00Z")
    assert len(_quota_events(root)) == 3


# --- (2) the reconciler resumes the parked card at, never before, resume_at - #


def test_fake_clock_past_resume_at_relaunches_the_same_card_never_before(tmp_path, monkeypatch):
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "Q4", runner="runner_q4", topic="task_mcp")
    _park(root, "Q4", "runner_q4", reset_at="2026-12-07T16:00:00Z")
    resume = _instant(_card(root, "Q4")["retry_not_before"])

    calls: list[tuple[str, str, str]] = []
    clock = {"now": resume - timedelta(seconds=1)}
    monkeypatch.setattr(autolaunch, "_now", lambda: clock["now"].isoformat())

    early = autolaunch.reconcile_transient_due(root, launch=_fake_launch(root, calls))
    assert calls == []
    assert early["launched"] == []
    [delayed] = [row for row in early["delayed"] if row["task_id"] == "Q4"]
    assert delayed["reason"] == "transient_retry_not_due"
    assert _card(root, "Q4")["_status"] == "pending"

    clock["now"] = resume + timedelta(seconds=1)
    due = autolaunch.reconcile_transient_due(root, launch=_fake_launch(root, calls))

    assert calls == [("Q4", "runner_q4", "task_mcp")]
    assert [row["task_id"] for row in due["launched"]] == ["Q4"]
    card = _card(root, "Q4")
    assert (card["_status"], card["_worker_status"]) == ("processing", "claimed")
    # Same task, same runner/adapter/model: nothing about the route changed.
    assert (card["task_id"], card["runner"]) == ("Q4", "runner_q4")
    assert (card["adapter"], card["model"]) == ("claude_cli", "claude-opus-5-5")


# --- (3) no reported window: bounded exponential backoff, never terminal ---- #


def test_no_window_backs_off_60_120_240_capped_at_3600_and_stays_pending(tmp_path):
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "Q5", runner="runner_q5")

    now = REFUSED_AT
    delays: list[int] = []
    for _ in range(8):
        ok, state = _park(root, "Q5", "runner_q5", now=now)
        assert (ok, state) == (True, "pending")
        card = _card(root, "Q5")
        resume = _instant(card["retry_not_before"])
        delays.append(int((resume - now).total_seconds()))
        assert card["transient_retry"]["reset_reported"] is False
        assert card["transient_retry_attempts"] == 0
        now = resume
        _reclaim(root, "Q5", "runner_q5")

    assert delays == [60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert [task_store.quota_wait_backoff_seconds(n) for n in range(3)] == [60, 120, 240]


def test_quota_wait_past_the_eight_day_bound_falls_through_to_terminal(tmp_path):
    root = _init_repo(tmp_path)
    started = REFUSED_AT - timedelta(seconds=task_store.QUOTA_WAIT_MAX_TOTAL_SECONDS)
    _insert_processing_card(
        root, "Q6", runner="runner_q6",
        extra={
            "transient_retry": {
                "schema_id": "aiworkhub.transient_retry.v1",
                "kind": "quota_wait",
                "attempts": 1,
                "budget": 3,
                "quota_wait_started_at": started.isoformat(),
                "no_window_waits": 9,
            }
        },
    )

    ok, state = _park(root, "Q6", "runner_q6")

    assert (ok, state) == (False, "quota_wait_window_exhausted")
    # Untouched, so the caller's ordinary terminal path still runs.
    assert _card(root, "Q6")["_status"] == "processing"


# --- (4) non-recoverable and non-quota transients keep today's behaviour --- #


def test_credential_rejected_is_never_a_quota_wait():
    assert task_store.quota_wait_refusal_kind("credential_rejected") == ""
    assert task_store.quota_wait_refusal_kind("balance_exhausted") == ""
    assert task_store.quota_wait_refusal_kind("") == ""
    assert task_store.quota_wait_refusal_kind("session_limit") == "session_limit"
    assert provider_failures.quota_wait_evidence(
        {"refusal_kind": "credential_rejected"},
        disposition={"failure_class": "credential", "evidence": "provider_code=invalid_grant"},
        metadata={"runner": "runner_x"},
    ) == {}


def test_credential_rejected_kind_keeps_the_count_budget_and_goes_terminal(tmp_path):
    root = _init_repo(tmp_path)
    _insert_processing_card(
        root, "Q7", runner="runner_q7", attempts=task_store.TRANSIENT_RETRY_BUDGET,
    )
    ok, state = _park(root, "Q7", "runner_q7", refusal_kind="credential_rejected")
    assert (ok, state) == (False, "transient_retry_budget_exhausted")
    assert _card(root, "Q7")["_status"] == "processing"
    assert _quota_events(root) == [] if _has_events_table(root) else True


def _has_events_table(root: Path) -> bool:
    conn = sqlite3.connect(_db(root))
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_quota_events'"
        ).fetchone() is not None
    finally:
        conn.close()


def test_non_quota_503_keeps_the_three_attempt_budget(tmp_path):
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "Q8", runner="runner_q8")
    for expected in range(1, task_store.TRANSIENT_RETRY_BUDGET + 1):
        ok, state = task_store.mark_transient_retry(
            root, "Q8", runner="runner_q8", reason="provider_503_unavailable",
        )
        assert (ok, state) == (True, "pending")
        card = _card(root, "Q8")
        assert card["transient_retry_attempts"] == expected
        assert "kind" not in card["transient_retry"]
        _reclaim(root, "Q8", "runner_q8")
    ok, state = task_store.mark_transient_retry(
        root, "Q8", runner="runner_q8", reason="provider_503_unavailable",
    )
    assert (ok, state) == (False, "transient_retry_budget_exhausted")


def test_launcher_evidence_prefers_sealed_window_and_reads_tail_only_after_a_429(tmp_path):
    runtime_adapters = importlib.import_module("aiworkhub.runtime_adapters")
    family = str(runtime_adapters.route_family("claude_cli") or "")
    expected_provider = family if family and family != "unknown" else "claude_cli"
    sealed = provider_failures.quota_wait_evidence(
        {"refusal_kind": "session_limit", "reset_at": "2026-12-07T16:00:00Z"},
        disposition={"evidence": "provider_status=429"},
        metadata={"runner": "claude_opus-5", "adapter": "claude_cli"},
    )
    assert sealed == {
        "refusal_kind": "session_limit",
        "reset_at": "2026-12-07T16:00:00Z",
        "retry_after_seconds": None,
        # Keyed on the adapter's route family, not the runner, so cards on
        # different runners of one provider account share one quota event.
        "provider": expected_provider,
    }

    stdout = tmp_path / "stdout.log"
    stdout.write_text(
        "429 You've hit your session limit. Your limit resets at 2026-08-18T18:00:00Z\n",
        encoding="utf-8",
    )
    metadata = {"runner": "runner_x", "stdout_path": str(stdout), "stderr_path": ""}
    from_tail = provider_failures.quota_wait_evidence(
        None, disposition={"evidence": "provider_status=429"}, metadata=metadata,
    )
    assert from_tail["refusal_kind"] == "session_limit"
    assert from_tail["reset_at"] == "2026-08-18T18:00:00Z"
    assert from_tail["provider"] == "runner_x"
    # The same tail behind a non-429 transient verdict is not read at all.
    assert provider_failures.quota_wait_evidence(
        None, disposition={"evidence": "provider_status=503"}, metadata=metadata,
    ) == {}


def test_real_claude_429_result_stream_becomes_a_rate_limited_quota_wait(tmp_path):
    """The Claude CLI's own terminal envelope (r4's ``CLAUDE_RATE_LIMITED``).

    It carries ``api_error_status: 429`` and no prose at all, so no window can be
    read from it: the launcher must still take the quota wait (bounded backoff)
    rather than spend the three-attempt budget in minutes.
    """
    tfc = importlib.import_module("aiworkhub.terminal_failure_classification")
    claude_rate_limited = (
        '{"type":"result","subtype":"success","is_error":true,"api_error_status":429,'
        '"terminal_reason":"api_error"}'
    )
    stdout = tmp_path / "stdout.log"
    stdout.write_text(claude_rate_limited + "\n", encoding="utf-8")
    disposition = tfc.failure_disposition(stdout_tail=claude_rate_limited)
    assert disposition["failure_class"] == tfc.FAILURE_CLASS_TRANSIENT
    assert disposition["evidence"] == "provider_status=429"

    evidence = provider_failures.quota_wait_evidence(
        None,
        disposition=disposition,
        metadata={"runner": "claude_opus-5", "stdout_path": str(stdout), "stderr_path": ""},
    )

    assert task_store.quota_wait_refusal_kind(evidence["refusal_kind"]) == evidence["refusal_kind"]
    assert evidence["refusal_kind"]


def test_launcher_evidence_never_turns_a_named_non_recoverable_429_into_a_wait():
    assert provider_failures.quota_wait_evidence(
        {"refusal_kind": "balance_exhausted"},
        disposition={"evidence": "provider_status=429"},
        metadata={"runner": "runner_x"},
    ) == {}


def test_stale_reported_reset_falls_back_to_the_bounded_backoff(tmp_path):
    """A reset already in the past (e.g. a mis-parsed "resets 4pm") must not
    relaunch every few seconds: it is treated as no reported window."""
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "Q9", runner="runner_q9")
    stale = (REFUSED_AT - timedelta(hours=3)).isoformat()

    ok, _ = _park(root, "Q9", "runner_q9", reset_at=stale)

    assert ok
    card = _card(root, "Q9")
    assert _instant(card["retry_not_before"]) - REFUSED_AT == timedelta(seconds=60)
    assert card["transient_retry"]["reset_reported"] is False
    assert card["transient_retry"]["reset_at"] == ""

    _insert_processing_card(root, "Q10", runner="runner_q10")
    ok, _ = _park(root, "Q10", "runner_q10", retry_after_seconds=0)
    assert ok
    assert _instant(_card(root, "Q10")["retry_not_before"]) - REFUSED_AT == timedelta(seconds=60)


# --- (5) the provider quota gauge on aiworkhub_manager_resource_status ----- #


def test_resource_status_reports_the_provider_quota_gauge(tmp_path):
    root = _init_repo(tmp_path)
    for task_id in ("G1", "G2"):
        _insert_processing_card(root, task_id, runner=f"runner_{task_id.lower()}")
        _park(root, task_id, f"runner_{task_id.lower()}", reset_at="2026-12-07T16:00:00Z")
    _insert_processing_card(root, "G3", runner="runner_g3")
    _park(root, "G3", "runner_g3", refusal_kind="rate_limited", provider="codex")

    reply = hub_resource_queue.status_reply(root)

    assert reply["ok"] is True
    gauge = reply["provider_quota"]
    assert gauge["ok"] is True
    assert gauge["schema_id"] == task_store.PROVIDER_QUOTA_GAUGE_SCHEMA_ID
    assert gauge["parked_total"] == 3
    by_provider = {row["provider"]: row for row in gauge["providers"]}
    claude = by_provider["claude"]
    assert claude["parked_count"] == 2
    assert claude["refusal_kind"] == "quota_exhausted"
    assert _instant(claude["reset_at"]) == RESET
    assert _instant(claude["last_refusal_at"]) == REFUSED_AT
    assert FIRST_PARK <= _instant(claude["next_resume_at"]) <= FIRST_PARK + JITTER
    codex = by_provider["codex"]
    assert codex["parked_count"] == 1
    assert codex["refusal_kind"] == "rate_limited"
    assert codex["reset_at"] == ""

    # A relaunched card is no longer parked; the refusal history stays.
    _reclaim(root, "G1", "runner_g1")
    claude_after = {
        row["provider"]: row for row in hub_resource_queue.status_reply(root)["provider_quota"]["providers"]
    }["claude"]
    assert claude_after["parked_count"] == 1
    assert claude_after["refusal_kind"] == "quota_exhausted"


def test_gauge_on_a_store_with_no_quota_history_is_an_empty_ok_gauge(tmp_path):
    root = _init_repo(tmp_path)
    gauge = hub_resource_queue.status_reply(root)["provider_quota"]
    assert gauge["ok"] is True
    assert gauge["providers"] == [] and gauge["parked_total"] == 0


# --- (6) the one manager notice per quota event is delivered exactly once --- #


callback_store = importlib.import_module("aiworkhub.callback_store")
manager_callback_watch = importlib.import_module("aiworkhub.manager_callback_watch")


def _connect(root: Path):
    return lambda: sqlite3.connect(_db(root))


def _event_states(root: Path) -> list[str]:
    return [event["callback_state"] for event in _quota_events(root)]


def test_one_reset_window_delivers_one_quota_event_exactly_once(tmp_path):
    root = _init_repo(tmp_path)
    for index, task_id in enumerate(("W1", "W2")):
        _insert_processing_card(root, task_id, runner=f"runner_{task_id.lower()}")
        ok, _ = _park(
            root, task_id, f"runner_{task_id.lower()}",
            reset_at="2026-12-07T16:00:00Z",
            now=REFUSED_AT + timedelta(minutes=5 * index),
        )
        assert ok

    timeouts: list[int] = []

    def wait(ok: bool):
        def _wait(timeout_seconds: int, ack_batch_id: str, ack_lease_id: str) -> dict:
            timeouts.append(timeout_seconds)
            return {"ok": ok, "status": "timeout_no_callback" if ok else "refused"}
        return _wait

    # A refused (unverified) wait never consumes the notice.
    refused = callback_store.callback_wait_with_quota_events(
        wait(False), _connect(root), 240,
    )
    assert "quota_events" not in refused
    assert _event_states(root) == ["pending"]

    first = callback_store.callback_wait_with_quota_events(wait(True), _connect(root), 240)

    # A pending event answers the woken manager at once, not after 240 s.
    assert timeouts[-1] == callback_store.QUOTA_EVENT_WAKE_TIMEOUT_SECONDS
    assert first["status"] == "timeout_no_callback"
    [event] = first["quota_events"]
    assert event["provider"] == "claude"
    assert event["refusal_kind"] == "quota_exhausted"
    assert _instant(event["reset_at"]) == RESET
    assert event["task_ids"] == ["W1", "W2"]
    assert event["parked_total"] == 2
    assert _event_states(root) == ["delivered"]

    # A later card on the same window joins the event but never re-arms it.
    _insert_processing_card(root, "W3", runner="runner_w3")
    ok, _ = _park(
        root, "W3", "runner_w3", reset_at="2026-12-07T16:00:00Z",
        now=REFUSED_AT + timedelta(hours=1),
    )
    assert ok
    [row] = _quota_events(root)
    assert json.loads(row["task_ids_json"]) == ["W1", "W2", "W3"]
    assert row["callback_state"] == "delivered"

    second = callback_store.callback_wait_with_quota_events(wait(True), _connect(root), 240)
    assert "quota_events" not in second
    assert timeouts[-1] == 240
    assert callback_store.claim_pending_quota_events(sqlite3.connect(_db(root))) == []
    # Still no per-card terminal callback rows.
    assert _callback_outbox_rows(root) == 0


def test_pending_quota_event_alone_wakes_the_watch(tmp_path, capsys):
    root = _init_repo(tmp_path)
    _insert_processing_card(root, "W4", runner="runner_w4")
    assert _park(root, "W4", "runner_w4", reset_at="2026-12-07T16:00:00Z")[0]
    assert _callback_outbox_rows(root) == 0
    [event] = _quota_events(root)

    argv = [
        "--repo", str(root), "--provider", "claude",
        "--origin-thread-id", "thread_manager", "--timeout", "1", "--poll-interval", "0.05",
    ]
    assert manager_callback_watch.main(argv) == manager_callback_watch.EXIT_PENDING
    emitted = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert emitted[-1]["status"] == "callback_pending"
    assert emitted[-1]["quota_events_pending"] == [event["event_id"]]
    assert emitted[-1]["members"] == []

    # Peek is read-only: the event is still pending for the claim.
    assert _event_states(root) == ["pending"]
    conn = sqlite3.connect(_db(root))
    try:
        assert callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id="thread_manager", include_seed=False,
        ) == {"batch_id": "", "members": [], "quota_events_pending": [event["event_id"]]}
        assert [e["event_id"] for e in callback_store.claim_pending_quota_events(conn)] == [
            event["event_id"]
        ]
        # Once delivered, nothing is left to wake on.
        assert callback_store.peek_claimable_callback(
            conn, provider="claude", origin_thread_id="thread_manager", include_seed=False,
        ) is None
    finally:
        conn.close()


def test_retry_after_refusals_ninety_seconds_apart_join_one_event(tmp_path):
    root = _init_repo(tmp_path)
    for offset, task_id in ((0, "RA1"), (90, "RA2")):
        _insert_processing_card(root, task_id, runner=f"runner_{task_id.lower()}")
        ok, _ = _park(
            root, task_id, f"runner_{task_id.lower()}",
            refusal_kind="rate_limited", retry_after_seconds=60,
            now=REFUSED_AT + timedelta(seconds=offset),
        )
        assert ok

    [event] = _quota_events(root)
    assert event["window_key"] == "retry_after"
    assert event["parked_total"] == 2
    assert json.loads(event["task_ids_json"]) == ["RA1", "RA2"]

    # Past both the window and QUOTA_EVENT_COALESCE_SECONDS since the last
    # refusal, a new retry-after refusal is a new event.
    later = REFUSED_AT + timedelta(seconds=90 + task_store.QUOTA_EVENT_COALESCE_SECONDS + 1)
    _insert_processing_card(root, "RA3", runner="runner_ra3")
    assert _park(
        root, "RA3", "runner_ra3", refusal_kind="rate_limited", retry_after_seconds=60, now=later,
    )[0]
    assert [row["parked_total"] for row in _quota_events(root)] == [2, 1]


def test_mcp_callback_wait_tools_carry_the_quota_event(tmp_path, monkeypatch):
    """The MCP surface itself, not only the helper: both wait tools deliver it."""
    server = importlib.import_module("aiworkhub.server")
    core = importlib.import_module("aiworkhub.core")
    root = _init_repo(tmp_path)
    for task_id in ("M1", "M2"):
        _insert_processing_card(root, task_id, runner=f"runner_{task_id.lower()}")
        assert _park(root, task_id, f"runner_{task_id.lower()}", reset_at="2026-12-07T16:00:00Z")[0]

    def fake_wait(timeout_seconds, ack_batch_id="", ack_lease_id=""):
        return {"ok": True, "status": "timeout_no_callback", "waited_seconds": timeout_seconds}

    monkeypatch.setattr(core, "claude_callback_wait", fake_wait)
    monkeypatch.setattr(core.manager_mailbox, "manager_callback_wait", fake_wait)
    monkeypatch.setattr(core, "_canonical_connect", _connect(root))

    first = server.aiworkhub_claude_callback_wait(240)
    [event] = first["quota_events"]
    assert event["task_ids"] == ["M1", "M2"] and event["parked_total"] == 2
    assert first["waited_seconds"] == callback_store.QUOTA_EVENT_WAKE_TIMEOUT_SECONDS
    # Delivered once: the other wait tool on the same hub gets nothing more.
    second = server.aiworkhub_manager_callback_wait(240)
    assert "quota_events" not in second and second["waited_seconds"] == 240

    _insert_processing_card(root, "M3", runner="runner_m3")
    assert _park(root, "M3", "runner_m3", reset_at="2026-12-08T16:00:00Z")[0]
    third = server.aiworkhub_manager_callback_wait(240)
    assert [e["task_ids"] for e in third["quota_events"]] == [["M3"]]
