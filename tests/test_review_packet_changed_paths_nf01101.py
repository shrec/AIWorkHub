"""NF-2026-01101: a review packet never drops diff.changed_paths.

A packet over its byte bound used to empty ``diff.changed_paths`` while
``diff.changed_path_count`` kept the real count, so a manager or reviewer read
"6 changed paths" next to an empty list. ``changed_paths`` is no longer in the
drop order; a packet that cannot fit names ``diff.changed_paths`` as its
irreducible section instead. On the reviewer side, a launch whose sealed
``changed_path_hashes`` are non-empty but whose packet carries no changed path
is refused with ``reviewer_packet_changed_paths_empty`` before any provider
starts. The builders cannot produce that packet today, so the guard is pinned
by feeding the empty-list case in directly.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from aiworkhub import (  # noqa: E402
    completion_inbox,
    process_launcher,
    process_launcher_quality_reviewer,
    quality_reviewer,
)

_STUB_CI = {"state": "unavailable", "reason": "stubbed", "warnings": []}
_EMPTY = "reviewer_packet_changed_paths_empty"


def _paths(count: int, width: int = 0) -> list[str]:
    pad = "p" * width
    return [f"src/aiworkhub/mod_{i}{pad}.py" for i in range(count)]


def _card(paths: list[str]) -> dict:
    return {
        "task_id": "T-1",
        "runner": "claude_coding",
        "topic": "coding",
        "status": "review",
        "terminal_review": {
            "substatus": "review_ready",
            "evidence": {
                "request_identity": {"request_id": "R-1", "task_id": "T-1"},
                "changed_paths": list(paths),
                "changed_path_hashes": {path: "a" * 64 for path in paths},
                "validation": [
                    {"declared_command": "pytest tests/test_mod.py",
                     "returncode": 0, "stdout_tail": "x" * 1900},
                ],
                "quality_gate": {
                    "passed": True,
                    "blocking_checks": [],
                    "review_risk_profile": {
                        "effective_tier": "medium",
                        "required_reviewer_lenses": ["correctness"],
                    },
                    "checks": [
                        {"check_id": f"c{i}", "kind": "lint", "status": "passed",
                         "command": "ruff", "summary": "ok"}
                        for i in range(20)
                    ],
                    "quality_verdict": {},
                },
            },
        },
    }


def _reports(count: int) -> list[dict]:
    return [
        {
            "lens": "correctness",
            "reviewer_request_id": "RV-1",
            "findings": [
                {"id": f"F-{i:02d}", "severity": "medium", "disposition": "defect",
                 "category": "general", "summary": f"finding {i:02d}",
                 "evidence": f"src/aiworkhub/mod_{i}.py:{i + 10}"}
                for i in range(count)
            ],
        }
    ]


def _preview() -> dict:
    return {
        "evaluated": True,
        "blocked": False,
        "blockers": [],
        "reviewer_request_ids": ["RV-1"],
        "reviewer_request_id_source": "bound_children",
        "per_lens": [{"lens": "correctness", "task_id": "TR-1", "request_id": "RV-1",
                      "state": "review_ready", "usable": True, "required": True,
                      "selected": True}],
        "base_ci": dict(_STUB_CI),
    }


def _packet(paths: list[str], *, findings: int = 3, **kwargs) -> dict:
    return completion_inbox.review_packet(
        "R-1", card=_card(paths), task_id="T-1", accept_preview=_preview(),
        reviewer_reports=_reports(findings), **kwargs,
    )


def test_changed_paths_is_not_a_declared_drop_and_is_irreducible():
    assert "changed_paths" not in completion_inbox._PACKET_DROP_ORDER
    assert "diff.changed_paths" in completion_inbox._PACKET_IRREDUCIBLE_SECTIONS
    # The removed drop is now a no-op, never an emptying of the list.
    packet = {"diff": {"changed_paths": ["a.py"]}}
    assert completion_inbox._packet_drop(packet, "changed_paths") is False
    assert packet["diff"]["changed_paths"] == ["a.py"]


@pytest.mark.parametrize("max_bytes", [1_000, 2_000, 4_000, 6_000])
def test_truncation_keeps_the_full_changed_path_list(max_bytes):
    paths = _paths(40)
    full = _packet(paths)
    assert full["truncation"]["dropped_sections"] == []
    packet = _packet(paths, max_bytes=max_bytes)
    truncation = packet["truncation"]
    # The bound really forced truncation.
    assert truncation["dropped_sections"], truncation
    assert "changed_paths" not in truncation["dropped_sections"]
    diff = packet["diff"]
    assert diff["changed_path_count"] == len(paths) > 0
    assert diff["changed_paths"] == paths
    assert diff["changed_paths"] == full["diff"]["changed_paths"]


def test_an_unfittable_packet_names_changed_paths_instead_of_emptying_it():
    paths = _paths(150, width=240)
    packet = _packet(paths, findings=1, max_bytes=2_000)
    truncation = packet["truncation"]
    assert truncation["within_bound"] is False
    assert truncation["irreducible_section"] == "diff.changed_paths"
    assert "changed_paths" not in truncation["dropped_sections"]
    assert packet["diff"]["changed_path_count"] == len(paths)
    assert packet["diff"]["changed_paths"] == paths


def test_refusal_helper_fails_closed_only_on_a_blind_packet():
    sealed = {"src/a.py": "a" * 64}
    rows = [{"path": "src/a.py", "sha256": "a" * 64}]
    assert quality_reviewer.REVIEWER_PACKET_CHANGED_PATHS_EMPTY == _EMPTY
    refuse = quality_reviewer.reviewer_packet_changed_paths_refusal
    assert refuse(sealed, {"candidate": {"changed_paths": []}}) == _EMPTY
    assert refuse(sealed, {"candidate": {}}) == _EMPTY
    assert refuse(sealed, {}) == _EMPTY
    assert refuse(sealed, None) == _EMPTY
    assert refuse(sealed, {"candidate": {"changed_paths": rows}}) is None
    # No sealed hashes: nothing to compare against, the builder refuses that.
    assert refuse({}, {"candidate": {"changed_paths": []}}) is None


def test_the_real_builder_cannot_produce_an_empty_path_list():
    packet = quality_reviewer.build_review_packet(
        request_id="R-1", task_id="T-1", claim_epoch=1, worker_provider="claude",
        changed_path_hashes={"src/a.py": "a" * 64, "src/b.py": "b" * 64},
    )
    assert [row["path"] for row in packet["candidate"]["changed_paths"]] == [
        "src/a.py", "src/b.py",
    ]
    assert quality_reviewer.reviewer_packet_changed_paths_refusal(
        {"src/a.py": "a" * 64, "src/b.py": "b" * 64}, packet
    ) is None
    with pytest.raises(quality_reviewer.ReviewerEvidenceError):
        quality_reviewer.build_review_packet(
            request_id="R-1", task_id="T-1", claim_epoch=1, worker_provider="claude",
            changed_path_hashes={},
        )


def test_seam_names_include_quality_reviewer():
    assert "quality_reviewer" in process_launcher_quality_reviewer.PREPARED_QUALITY_REVIEW_SEAM_NAMES


def _manager(prepared: dict, calls: list[str]) -> process_launcher.ProcessManager:
    manager = process_launcher.ProcessManager.__new__(process_launcher.ProcessManager)

    def _build(target_request_id, target_task_id, progress=None):
        calls.append(target_request_id)
        return {"ok": True, "prepared": prepared}

    manager._build_quality_review_packet = _build
    return manager


def test_preparation_refuses_a_packet_with_no_changed_paths():
    calls: list[str] = []
    prepared = {
        "worker_adapter_id": "claude_coding",
        "workspace": object(),
        "changed_hashes": {"src/a.py": "a" * 64},
        "read_only_input_paths": [],
        "packet": {"candidate": {"changed_paths": []}},
    }
    manager = _manager(prepared, calls)
    result = manager._prepared_quality_review("R-EMPTY", "T-1")
    assert result == {"ok": False, "error": _EMPTY}
    assert calls == ["R-EMPTY"]
    # Nothing was cached, so no later lens can launch on it either.
    assert ("R-EMPTY", "T-1") not in manager.__dict__.get("_quality_review_prepared", {})


def test_launch_owner_fails_the_attempt_before_any_provider_start(monkeypatch):
    # The reserved launch owner fails on a refused preparation and returns
    # before independence, lens packet or isolated launch run.
    calls: list[str] = []
    prepared = {
        "worker_adapter_id": "claude_coding",
        "workspace": object(),
        "changed_hashes": {"src/a.py": "a" * 64},
        "read_only_input_paths": [],
        "packet": {"candidate": {"changed_paths": []}},
    }
    manager = _manager(prepared, calls)
    failures: list[str] = []
    started: list[str] = []
    monkeypatch.setattr(
        quality_reviewer, "build_lens_packet",
        lambda *a, **k: started.append("lens_packet") or {},
    )
    manager._reviewer_reservation_still_held = lambda request_id: True
    manager._publish_reviewer_progress = lambda *a, **k: None
    manager._terminalize_reviewer_attempt = (
        lambda *a, reason="", **k: failures.append(reason)
    )
    manager._launch_reserved_quality_reviewer(
        request_id="RQ-1", target_request_id="R-EMPTY2", target_task_id="T-1",
        reviewer_task_id="TR-1", runner="claude_review", adapter_id="claude",
        lens="correctness", model=None, timeout_seconds=60,
    )
    assert calls == ["R-EMPTY2"]
    assert failures == ["quality_review_preparation_failed:" + _EMPTY]
    assert started == []


def test_a_normal_preparation_is_unchanged():
    calls: list[str] = []
    prepared = {
        "worker_adapter_id": "claude_coding",
        "workspace": object(),
        "changed_hashes": {"src/a.py": "a" * 64},
        "read_only_input_paths": [],
        "packet": {"candidate": {"changed_paths": [{"path": "src/a.py", "sha256": "a" * 64}]}},
    }
    manager = _manager(prepared, calls)
    result = manager._prepared_quality_review("R-OK", "T-1")
    assert result == {"ok": True, "prepared": prepared}
    assert manager.__dict__["_quality_review_prepared"][("R-OK", "T-1")] is prepared
