"""NF-2026-02891: compaction summaries are system events; oversized messages are clipped."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from aiworkhub import context_capture, context_graph, feature_settings, task_store

_PREFIX = "This session is being continued from a previous conversation that ran out of context."


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert task_store.initialize_repository(repo)["ok"]
    result = feature_settings.update(
        repo,
        changes={"context_graph": True},
        expected_revision=feature_settings.load(repo)["revision"],
    )
    assert result["features"]["context_graph"] is True
    return repo


def _record(uuid: str, text: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "uuid": uuid,
        "sessionId": "sess-1",
        "timestamp": "2026-08-18T00:00:00Z",
        "message": {"role": "user", "content": text},
        **extra,
    }


def test_extract_classifies_summary_by_prefix_and_by_flag() -> None:
    by_prefix = context_capture.extract_claude_completed_message(
        _record("c1", f"{_PREFIX} zebrasummary")
    )
    by_flag = context_capture.extract_claude_completed_message(
        _record("c2", "no prefix here", isCompactSummary=True)
    )
    plain = context_capture.extract_claude_completed_message(_record("c3", "ordinary"))
    assert by_prefix is not None and by_flag is not None and plain is not None
    for message in (by_prefix, by_flag):
        assert message.event_type == "compaction_summary"
        assert message.role == "system"
    assert plain.event_type == "chat_message"
    assert plain.role == "user"


def test_summary_is_hidden_from_default_search_but_reachable_by_range(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    records = [
        _record("o1", "ownerword real owner message"),
        _record("c1", f"{_PREFIX} ownerword ownerword ownerword", isCompactSummary=True),
    ]
    summary = context_capture.capture_claude_records(repo, records)
    assert summary["captured"] == 2

    hits = context_graph.search(repo, "ownerword")
    assert [hit["source_ref"] for hit in hits["results"]] == ["claude_transcript:o1"]

    typed = context_graph.search(repo, "ownerword", event_types=["compaction_summary"])
    assert [hit["source_ref"] for hit in typed["results"]] == ["claude_transcript:c1"]

    owner_id = hits["results"][0]["event_id"]
    window = context_graph.get_range(
        repo, thread_id="sess-1", around_event_id=owner_id, before=0, after=5
    )
    events = {event["source_ref"]: event for event in window["events"]}
    assert events["claude_transcript:c1"]["event_type"] == "compaction_summary"
    assert events["claude_transcript:c1"]["role"] == "system"


def test_oversized_message_is_clipped_with_marker_and_digest(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    cap = context_capture.MAX_CAPTURE_CONTENT_BYTES
    text = "bigword " + "é" * cap
    full_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()

    message = context_capture.extract_claude_completed_message(_record("big1", text))
    assert message is not None
    assert message.truncated is True
    assert len(message.content.encode("utf-8")) <= cap
    assert message.full_content_sha256 == full_sha

    summary = context_capture.capture_claude_records(repo, [_record("big1", text)])
    assert summary["captured"] == 1 and summary["skipped"] == 0

    hit = context_graph.search(repo, "bigword")["results"][0]
    stored = context_graph.get_range(
        repo,
        thread_id="sess-1",
        around_event_id=hit["event_id"],
        before=0,
        after=0,
    )["events"][0]
    assert len(stored["content"].encode("utf-8")) <= cap
    metadata = stored.get("metadata")
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    if metadata is not None:
        assert metadata["truncated"] is True
        assert metadata["full_content_sha256"] == full_sha
