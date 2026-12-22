"""NF-2026-01200 / NF-2026-01115: review packet worker_result and uncut finding text.

A candidate with empty changed_paths carries a bounded ``worker_result`` read by
the launcher's own result-line reader. Finding summaries are carried whole; the
drop order and the per-row ``*_clipped`` marks are the only ways they shrink.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import ci_status, completion_inbox, core, process_launcher

REQUEST_ID = "req-01200"
TASK_ID = "needfix-NF-01200"


def _card(changed_paths: list[str]) -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "status": "review",
        "terminal_substatus": "review_ready",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {"changed_paths": changed_paths},
        },
    }


def _stdout(tmp_path: Path, result_text: str) -> Path:
    path = tmp_path / "stdout.log"
    lines = [
        json.dumps({"type": "assistant", "message": "working"}),
        json.dumps(
            {"type": "result", "subtype": "success", "is_error": False, "result": result_text}
        ),
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        ci_status, "base_ci_section", lambda _root: {"state": "unavailable", "warnings": []}
    )
    monkeypatch.setattr(completion_inbox, "_packet_steering_section", lambda _rid: None)


def _process_row(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None) -> None:
    monkeypatch.setattr(
        process_launcher, "_latest_process_row_for_task", lambda _task, _repo: row
    )


def _packet(changed_paths: list[str], **kwargs: Any) -> dict[str, Any]:
    packet = completion_inbox.review_packet(
        REQUEST_ID, card=_card(changed_paths), task_id=TASK_ID, **kwargs
    )
    assert packet["ok"] is True
    return packet


def test_empty_changed_paths_carries_bounded_worker_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stdout = _stdout(tmp_path, "Nothing to change: the helper already exists.")
    _process_row(monkeypatch, {"request_id": REQUEST_ID, "stdout_path": str(stdout)})

    section = _packet([])["worker_result"]

    assert section["state"] == "present"
    assert section["result"] == "Nothing to change: the helper already exists."
    assert section["result_clipped"] is False
    assert section["subtype"] == "success"
    assert section["is_error"] is False


def test_worker_result_reuses_the_launcher_reader_and_marks_a_cut(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    long_text = "x" * (completion_inbox._PACKET_WORKER_RESULT_CHARS + 500)
    stdout = _stdout(tmp_path, long_text)
    _process_row(monkeypatch, {"request_id": REQUEST_ID, "stdout_path": str(stdout)})
    seen: list[Path] = []
    real = process_launcher._worker_result_line

    def spy(path: Path) -> dict[str, Any]:
        seen.append(path)
        return real(path)

    monkeypatch.setattr(process_launcher, "_worker_result_line", spy)

    section = _packet([])["worker_result"]

    assert seen == [stdout]
    assert len(section["result"]) == completion_inbox._PACKET_WORKER_RESULT_CHARS
    assert section["result_clipped"] is True
    assert section["result_chars"] == len(long_text)


def test_worker_result_names_why_it_is_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _process_row(monkeypatch, None)
    assert _packet([])["worker_result"] == {
        "state": "absent",
        "reason": "no_process_row_for_task",
    }

    _process_row(monkeypatch, {"request_id": "other", "stdout_path": "x"})
    assert _packet([])["worker_result"]["reason"] == "latest_process_row_is_another_request"

    empty = tmp_path / "empty.log"
    empty.write_text("not json\n", encoding="utf-8")
    _process_row(monkeypatch, {"request_id": REQUEST_ID, "stdout_path": str(empty)})
    assert _packet([])["worker_result"]["reason"] == "no_result_line_in_stdout"


def test_candidate_with_changed_paths_has_no_worker_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    stdout = _stdout(tmp_path, "done")
    _process_row(monkeypatch, {"request_id": REQUEST_ID, "stdout_path": str(stdout)})

    assert "worker_result" not in _packet(["src/a.py"])


def _reports(summary: str, count: int = 1) -> list[dict[str, Any]]:
    return [
        {
            "lens": "correctness",
            "reviewer_request_id": "rr-1",
            "findings": [
                {
                    "id": f"F{i}",
                    "severity": "high",
                    "disposition": "defect",
                    "category": "logic",
                    "summary": summary,
                    "evidence": f"src/mod_{i}.py:{i + 1} evidence",
                }
                for i in range(count)
            ],
        }
    ]


def test_finding_summary_is_not_cut_at_600_chars() -> None:
    summary = "s" * 1500
    packet = _packet(["src/a.py"], reviewer_reports=_reports(summary))

    finding = packet["review"]["findings"][0]
    assert finding["summary"] == summary
    assert "summary_clipped" not in finding
    assert packet["truncation"]["within_bound"] is True
    assert packet["truncation"]["dropped_sections"] == []


def test_summary_past_the_safety_cap_is_marked() -> None:
    summary = "s" * (completion_inbox._PACKET_FINDING_TEXT_CHARS + 10)
    packet = _packet(["src/a.py"], reviewer_reports=_reports(summary))

    finding = packet["review"]["findings"][0]
    assert len(finding["summary"]) == completion_inbox._PACKET_FINDING_TEXT_CHARS
    assert finding["summary_clipped"] is True
    call = packet["decision"]["dispose_calls"][0]
    assert len(call["summary"]) == 200
    assert call["summary_clipped"] is True


def test_dispose_call_summary_cut_is_marked_and_short_one_is_not() -> None:
    long_packet = _packet(["src/a.py"], reviewer_reports=_reports("t" * 500))
    short_packet = _packet(["src/a.py"], reviewer_reports=_reports("t" * 50))

    assert long_packet["decision"]["dispose_calls"][0]["summary_clipped"] is True
    assert "summary_clipped" not in short_packet["decision"]["dispose_calls"][0]


def test_bound_shrinks_prose_last_and_marks_every_cut_row() -> None:
    reports = _reports("p" * 3000, count=8)
    packet = _packet(["src/a.py"], reviewer_reports=reports, max_bytes=20_000)

    findings = packet["review"]["findings"]
    assert [row["id"] for row in findings] == [f"F{i}" for i in range(8)]
    assert all(row["summary_clipped"] is True for row in findings)
    assert all(row["summary"].endswith("…") for row in findings)
    assert "reviewer_findings_prose" in packet["truncation"]["dropped_sections"]
    assert packet["truncation"]["within_bound"] is True
    assert packet["encoded_bytes"] <= 20_000


def test_unreachable_bound_stays_marked_not_silent() -> None:
    packet = _packet(["src/a.py"], reviewer_reports=_reports("p" * 3000, count=8), max_bytes=500)

    assert packet["truncation"]["within_bound"] is False
    assert packet["truncation"]["irreducible_section"]
    assert all(row["summary_clipped"] is True for row in packet["review"]["findings"])
