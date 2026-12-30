"""Audit of manager_loop's session store, event log, handoff ledger and restart brief.

Each ``test_audit_*`` test asserts the CORRECT behaviour of one defect (NF-2026-03397) and has a
passing ``control`` twin with the same setup and a neighbouring input that already works.
The remaining tests pin branches no other test covers. Everything runs under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import manager_loop as ml
from aiworkhub import platform_io

REPO_ID = "repo_audit_manager_loop_store"
SID = "session-0001"
DASH = "\u2014"
GEORGIAN = "\u10d0"
STAMP = "2026-01-01T00:00:00+00:00"


def _event(text: str, kind: str = "assistant_text", turn: int = 1) -> dict[str, Any]:
    return {"type": kind, "turn": turn, "payload": {"text": text}}


def _texts(store: ml.SessionStore) -> list[str]:
    return [item["payload"]["text"] for item in store.events(SID)]


def _seqs(store: ml.SessionStore) -> list[int]:
    return [item["seq"] for item in store.events(SID)]


def _session(**fields: Any) -> ml.ManagerSession:
    base: dict[str, Any] = {
        "session_id": SID, "repo_id": REPO_ID, "backend_id": "", "model": "",
        "status": "active", "created_at": STAMP,
    }
    return ml.ManagerSession(**{**base, **fields})


def _decisions(count: int) -> list[str]:
    return [f"D-{n}: decision {n} {DASH} why: reason {n} [ev:e{n}]" for n in range(1, count + 1)]


def _mechanical(store: ml.SessionStore, user_text: str) -> str:
    """The handoff the orchestrator writes when no model can: the real method, a store-only self."""
    store.append_event(SID, _event(user_text, kind="user_message"))
    owner = SimpleNamespace(store=store)
    return ml.ManagerOrchestrator._mechanical_handoff(owner, _session(), "context_fill", "fixture")


# --- 1. a lost or duplicated event when two writers share one log -------------------------


def _other_writer_before(monkeypatch: pytest.MonkeyPatch, name: str, writer: Any, text: str) -> None:
    """Run ``writer.append_event(text)`` once, at the first call of ``ml.<name>`` by the store under test."""
    real = getattr(ml, name)
    fired: list[bool] = []

    def hooked(*args: Any) -> Any:
        if not fired:
            fired.append(True)
            writer.append_event(SID, _event(text))
        return real(*args)

    monkeypatch.setattr(ml, name, hooked)


def test_audit_compaction_keeps_an_event_a_second_writer_appended_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat_seat = ml.SessionStore(tmp_path, REPO_ID, max_events=4)
    dashboard = ml.SessionStore(tmp_path, REPO_ID)
    for name in ("e1", "e2", "e3"):
        chat_seat.append_event(SID, _event(name))
    _other_writer_before(monkeypatch, "_publish", dashboard, "from-dashboard")

    chat_seat.append_event(SID, _event("from-chat-seat"))  # seq 4: compacts

    assert {"from-chat-seat", "from-dashboard"} <= set(_texts(chat_seat))


def test_control_compaction_keeps_an_event_a_second_writer_appends_afterwards(tmp_path: Path) -> None:
    chat_seat = ml.SessionStore(tmp_path, REPO_ID, max_events=4)
    dashboard = ml.SessionStore(tmp_path, REPO_ID)
    for name in ("e1", "e2", "e3"):
        chat_seat.append_event(SID, _event(name))

    chat_seat.append_event(SID, _event("from-chat-seat"))
    dashboard.append_event(SID, _event("from-dashboard"))

    assert {"from-chat-seat", "from-dashboard"} <= set(_texts(chat_seat))
    assert _seqs(chat_seat)[-2:] == [4, 5]


def test_audit_two_writers_never_share_a_seq(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chat_seat = ml.SessionStore(tmp_path, REPO_ID)
    dashboard = ml.SessionStore(tmp_path, REPO_ID)
    for name in ("e1", "e2", "e3"):
        chat_seat.append_event(SID, _event(name))
    _other_writer_before(monkeypatch, "_ends_with_newline", dashboard, "from-dashboard")

    chat_seat.append_event(SID, _event("from-chat-seat"))

    seqs = _seqs(chat_seat)
    assert len(seqs) == len(set(seqs)), seqs


def test_control_two_writers_taking_turns_never_share_a_seq(tmp_path: Path) -> None:
    chat_seat = ml.SessionStore(tmp_path, REPO_ID)
    dashboard = ml.SessionStore(tmp_path, REPO_ID)
    for name in ("e1", "e2", "e3"):
        chat_seat.append_event(SID, _event(name))

    chat_seat.append_event(SID, _event("from-chat-seat"))
    dashboard.append_event(SID, _event("from-dashboard"))

    assert _seqs(chat_seat) == [1, 2, 3, 4, 5]


# --- 3. a text that breaks a bound or a reader ---------------------------------------------


def test_audit_a_lone_surrogate_in_a_reply_is_still_logged(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)

    store.append_event(SID, _event("half an emoji: \ud83d"))

    assert len(store.events(SID)) == 1


def test_control_a_whole_emoji_in_a_reply_is_logged_and_read_back(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)

    store.append_event(SID, _event("a whole emoji: \U0001f600"))

    assert _texts(store) == ["a whole emoji: \U0001f600"]


# --- 4. text read as ledger structure --------------------------------------------------------

PASTED = "plan\ndecisions:\nD-1: old plan\nD-2: new plan (supersedes D-1)"


def test_audit_a_pasted_owner_message_does_not_become_ledger_structure(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)
    handoff = _mechanical(store, PASTED)

    stored = ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES)

    assert stored == handoff
    assert "D-1: old plan" in stored


def test_control_the_same_owner_words_on_one_line_stay_in_the_handoff(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)
    handoff = _mechanical(store, " ".join(PASTED.split("\n")))

    stored = ml._fit_handoff(handoff, ml.MAX_HANDOFF_BYTES)

    assert ml._parse_ledger(handoff) is None
    assert stored == handoff and "D-1: old plan" in stored


def test_audit_a_long_preamble_does_not_cost_the_decisions() -> None:
    decisions = _decisions(3)
    handoff = "\n".join(["Preamble " + "p" * 600, "decisions:", *decisions, "open:", "- x"])

    cut = ml._fit_handoff(handoff, 400)

    assert len(cut.encode("utf-8")) <= 400
    assert all(line in cut for line in decisions)


def test_control_a_short_preamble_keeps_the_decisions_under_the_same_limit() -> None:
    decisions = _decisions(3)
    handoff = "\n".join(["Preamble " + "p" * 20, "decisions:", *decisions, "open:", "- x"])

    cut = ml._fit_handoff(handoff, 400)

    assert len(cut.encode("utf-8")) <= 400
    assert all(line in cut for line in decisions)


# --- 6. work repeated for no reason ------------------------------------------------------------


def _parsed_lines_for_one_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: int
) -> int:
    store = ml.SessionStore(tmp_path, REPO_ID)
    for index in range(existing):
        store.append_event(SID, _event(f"event {index}"))
    parsed: list[int] = []
    real = ml._parsed

    def counting(lines: Any) -> list[dict[str, Any]]:
        lines = list(lines)
        parsed.append(len(lines))
        return real(lines)

    monkeypatch.setattr(ml, "_parsed", counting)
    store.append_event(SID, _event("the one measured"))
    return sum(parsed)


def test_audit_an_append_parses_only_the_last_line_for_its_seq(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _parsed_lines_for_one_append(tmp_path, monkeypatch, existing=400) <= 8


def test_control_an_append_to_a_short_log_parses_few_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _parsed_lines_for_one_append(tmp_path, monkeypatch, existing=3) <= 8


# --- branches no other test covers ---------------------------------------------------------------


def test_a_georgian_reply_over_the_line_cap_is_cut_marked_and_read_back(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)
    text = GEORGIAN * 30_000  # 90 000 bytes in UTF-8, six escaped characters each on the line

    record = store.append_event(SID, _event(text))

    log = (tmp_path / "events" / f"{SID}.jsonl").read_bytes()
    assert len(log.rstrip(b"\n")) <= ml.MAX_EVENT_LINE_BYTES
    kept = record["payload"]["text"]
    assert record["payload"]["truncated"] is True and record["payload"]["original_bytes"] == 90_000
    assert kept.startswith(GEORGIAN * 100) and kept.endswith("[truncated]")
    assert store.events(SID)[-1] == record


def test_clip_and_keep_tail_never_split_a_multibyte_character() -> None:
    text = GEORGIAN * 50  # three bytes each
    clipped = ml._clip(text, 50)
    tail = ml.keep_tail(text, 50)

    assert len(clipped.encode("utf-8")) <= 50 and clipped.endswith("[truncated]")
    assert len(tail.encode("utf-8")) <= 50 and set(tail) == {GEORGIAN}


def test_a_brief_with_georgian_text_stays_within_its_byte_budget() -> None:
    wide = GEORGIAN * 40
    handoff = "\n".join(["decisions:", *[f"D-{n}: {wide}" for n in range(1, 30)], "archive:", "- t"])
    builder = ml.BriefBuilder(
        open_cards=lambda: GEORGIAN * 500, state=lambda: "s", context=lambda: "c", rules=lambda: "r",
        max_bytes=1024,
    )

    brief = builder.build(handoff)

    assert len(brief.encode("utf-8")) <= 1024
    assert brief.encode("utf-8").decode("utf-8") == brief and "D-1:" in brief


def test_compaction_after_a_torn_tail_leaves_every_line_whole(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID, max_events=3)
    for name in ("a", "b"):
        store.append_event(SID, _event(name))
    log = tmp_path / "events" / f"{SID}.jsonl"
    with log.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write('{"payload": {"text": "half')

    store.append_event(SID, _event("c"))  # seq 3 compacts

    assert [json.loads(line)["seq"] for line in log.read_text(encoding="utf-8").splitlines()] == [1, 2, 3]
    assert store.seq_range(SID) == (1, 3)


def test_seq_range_reports_the_dropped_head_after_compaction(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID, max_events=3)
    for index in range(7):
        store.append_event(SID, _event(str(index)))

    assert store.seq_range(SID) == (4, 7)  # compacted at 3 and 6, then 7 appended
    assert store.seq_range("session-0002") == (0, 0)


def test_one_unreadable_session_record_is_skipped_by_readable_sessions_and_named_by_sessions(
    tmp_path: Path,
) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)
    store.save(_session())
    (tmp_path / "sessions" / "session-0002.json").write_text("", encoding="utf-8")

    assert [item.session_id for item in store.readable_sessions()] == [SID]
    with pytest.raises(ValueError):
        store.sessions()


def test_a_v1_session_record_loads_and_is_rewritten_as_v2(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)
    path = tmp_path / "sessions" / f"{SID}.json"
    path.parent.mkdir(parents=True)
    legacy = {**_session(backend_id="b", model="m").to_json(), "schema_id": ml.LEGACY_SCHEMA_ID}
    path.write_text(json.dumps(legacy), encoding="utf-8")

    (loaded,) = store.sessions()
    store.save(loaded)

    assert loaded.backend_id == "b"
    assert json.loads(path.read_text(encoding="utf-8"))["schema_id"] == ml.SCHEMA_ID


def test_manager_authority_names_each_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiworkhub import manager_ai_tools

    context = SimpleNamespace(authority_repo=str(tmp_path))
    monkeypatch.setattr(manager_ai_tools, "_manager_context", lambda: (context, {}))

    assert ml._manager_authority(tmp_path) == Path(tmp_path)
    with pytest.raises(ml.ManagerLoopError, match="manager_authority_mismatch"):
        ml._manager_authority(tmp_path / "other")
    with pytest.raises(ml.ManagerLoopError, match="manager_repo_unbound"):
        ml._manager_authority(None)
    monkeypatch.setattr(manager_ai_tools, "_manager_context", lambda: (None, {"error": "no_identity"}))
    with pytest.raises(ml.ManagerLoopError, match="no_identity"):
        ml._manager_authority(tmp_path)


# --- the cross-process event lock (NF-2026-03397) -----------------------------------------------


def _event_lock_file(tmp_path: Path) -> Path:
    return tmp_path / "events" / f"{SID}.lock"


def test_two_writers_appending_while_the_log_compacts_never_share_a_seq(tmp_path: Path) -> None:
    issued: list[list[int]] = [[], []]

    def writer(index: int) -> None:
        # Separate store, separate lock handle: the same contention two processes would have.
        store = ml.SessionStore(tmp_path, REPO_ID, max_events=50, event_lock_wait=60.0)
        for number in range(200):
            issued[index].append(store.append_event(SID, _event(f"w{index}-{number}"))["seq"])

    threads = [threading.Thread(target=writer, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(issued[0] + issued[1]) == list(range(1, 401))
    assert all(own == sorted(own) for own in issued)
    logged = _seqs(ml.SessionStore(tmp_path, REPO_ID))
    assert logged == sorted(set(logged)) and logged[-1] == 400


def test_a_lock_held_past_the_wait_still_lets_the_event_through(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID, event_lock_wait=0.2)
    holder = platform_io.open_lock_file(_event_lock_file(tmp_path))
    platform_io.lock_fd(holder, blocking=False)
    try:
        record = store.append_event(SID, _event("through"))
    finally:
        platform_io.unlock_fd(holder)
        os.close(holder)

    assert record["seq"] == 1
    assert _texts(store) == ["through"]


def test_the_event_lock_is_not_the_turn_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID, event_lock_wait=0.0)  # one attempt, no wait
    acquired: list[int | None] = []
    real = ml._lock_within

    def spy(path: Path, wait: float) -> int | None:
        acquired.append(real(path, wait))
        return acquired[-1]

    monkeypatch.setattr(ml, "_lock_within", spy)
    turn = platform_io.open_lock_file(store.lock_path)
    platform_io.lock_fd(turn, blocking=False)
    try:
        store.append_event(SID, _event("during the turn"))
    finally:
        platform_io.unlock_fd(turn)
        os.close(turn)

    assert len(acquired) == 1 and acquired[0] is not None  # the event lock was free while the turn ran
    assert _texts(store) == ["during the turn"]


def test_a_lone_surrogate_is_stored_replaced_and_the_log_stays_valid_utf8(tmp_path: Path) -> None:
    store = ml.SessionStore(tmp_path, REPO_ID)

    store.append_event(SID, _event("half an emoji: \ud83d"))

    raw = (tmp_path / "events" / f"{SID}.jsonl").read_bytes()
    assert json.loads(raw.decode("utf-8"))["payload"]["text"] == "half an emoji: ?"
