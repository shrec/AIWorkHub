"""NF-2026-03332: a finished accept that still runs its follow-up steps says so.

Once the accept has decided and released its in-flight marker, the job still
runs callbacks, the git commit and dependents. A heartbeat that saw a reported
phase and now finds no marker records stage ``finishing``; the validating reply
then answers phase ``finishing`` with a hint of its own, state unchanged. A job
whose phases were never seen, or whose probe raises, stays ``unreported``. A
hand promotion books its steps under the accept's phase names.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import accept_job  # noqa: E402
from aiworkhub import host_validation_stage as hvs  # noqa: E402
from aiworkhub.process_launcher_accept_review import accept_phases_recorded  # noqa: E402

import test_accept_job_heartbeat_nf02994 as _hb  # noqa: E402
import test_hand_promotion_lesson_nf03327 as _hand  # noqa: E402
from test_accept_job_heartbeat_nf02994 import _card_seams  # noqa: E402,F401 -- autouse fixture

PHASE = "combined_tree_gate"
MARKER = {"ok": False, "error": "accept_in_progress", "phase": PHASE, "updated_at": "2026-01-01T00:00:00+00:00"}


def _scripted(*steps: Any) -> Callable[[], Any]:
    """A probe answering each step in turn (an exception is raised), the last one forever."""
    remaining = list(steps)

    def _probe() -> Any:
        step = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(step, BaseException):
            raise step
        return step

    return _probe


def _beats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe: Callable[[], Any], count: int) -> Path:
    directory = _hb._start_unrun(tmp_path, monkeypatch)
    beat = accept_job._Heartbeat(directory, _hb._record(directory)["token"], probe)
    for _ in range(count):
        assert beat.beat() is True
    return directory


def _read(tmp_path: Path, probe: Callable[[], Any]) -> dict[str, Any]:
    reply = accept_job.peek(tmp_path, _hb.REQUEST_ID, _hb.TASK_ID, probe)
    assert reply is not None
    return reply


def test_named_constants() -> None:
    assert accept_job.STAGE_FINISHING == "finishing"
    assert accept_job.STAGE_FINISHING != accept_job.STAGE_UNREPORTED
    assert "success" not in accept_job.FINISHING_HINT and "accepted" not in accept_job.FINISHING_HINT
    assert "accept_outcome" in accept_job.FINISHING_HINT and "same parameters" not in accept_job.FINISHING_HINT


def test_a_marker_gone_after_a_seen_phase_reads_as_finishing(tmp_path, monkeypatch):
    probe = _scripted(None, MARKER, None)
    directory = _beats(tmp_path, monkeypatch, probe, 3)

    assert _hb._record(directory)["progress"]["stage"] == accept_job.STAGE_FINISHING
    reply = _read(tmp_path, lambda: None)
    assert reply["state"] == accept_job.STATE_VALIDATING
    assert reply["ok"] is True
    assert reply["phase"] == accept_job.STAGE_FINISHING
    assert reply["hint"] == accept_job.FINISHING_HINT
    assert reply["progress"]["stage"] == accept_job.STAGE_FINISHING


def test_a_marker_present_again_wins_over_finishing(tmp_path, monkeypatch):
    directory = _beats(tmp_path, monkeypatch, _scripted(MARKER, None), 2)
    assert _hb._record(directory)["progress"]["stage"] == accept_job.STAGE_FINISHING

    reply = _read(tmp_path, lambda: MARKER)
    assert reply["phase"] == PHASE
    assert reply["hint"] == accept_job.VALIDATING_HINT

    beat = accept_job._Heartbeat(directory, _hb._record(directory)["token"], lambda: MARKER)
    assert beat.beat() is True
    assert _hb._record(directory)["progress"]["stage"] == PHASE


def test_a_job_whose_phases_were_never_seen_stays_unreported(tmp_path, monkeypatch):
    directory = _beats(tmp_path, monkeypatch, _scripted(None), 3)

    assert _hb._record(directory)["progress"]["stage"] == accept_job.STAGE_UNREPORTED
    reply = _read(tmp_path, lambda: None)
    assert reply["state"] == accept_job.STATE_VALIDATING
    assert reply["phase"] == accept_job.STAGE_UNREPORTED
    assert reply["hint"] == accept_job.VALIDATING_HINT


def test_a_probe_that_raises_stays_unreported_even_after_a_seen_phase(tmp_path, monkeypatch):
    directory = _beats(
        tmp_path, monkeypatch, _scripted(MARKER, OSError("marker unreadable")), 2
    )

    assert _hb._record(directory)["progress"]["stage"] == accept_job.STAGE_UNREPORTED
    reply = _read(tmp_path, lambda: None)
    assert reply["phase"] == accept_job.STAGE_UNREPORTED
    assert reply["hint"] == accept_job.VALIDATING_HINT
    assert accept_job._probe_stage(lambda: (_ for _ in ()).throw(OSError("x")), phase_seen=True) == (
        accept_job.STAGE_UNREPORTED,
        None,
    )


def test_a_marker_without_a_phase_is_not_a_seen_phase(tmp_path, monkeypatch):
    bare = {"ok": False, "error": "accept_in_progress"}
    directory = _beats(tmp_path, monkeypatch, _scripted(bare, None), 2)

    assert _hb._record(directory)["progress"]["stage"] == accept_job.STAGE_UNREPORTED


def test_hand_promotion_books_its_steps_under_the_accept_phase_names(tmp_path, monkeypatch):
    with accept_phases_recorded() as phases:
        result, _captured = _hand._drive_accept_hand_promotion(tmp_path, monkeypatch)

    # Result and refusal are what they were: the finalize refusal of the driver.
    assert result["ok"] is False
    assert result["error"].startswith("hand_promotion_finalize_failed:captured"), result
    assert set(phases) >= {
        "promotion_lock_wait",
        "hand_promotion_verify",
        "review_gate",
        "acceptance_evidence_record",
        "accepted_outcome_receipt",
        "card_finalize",
    }
    # A refused accept reports exactly the phases it reached.
    assert "needfix_closure" not in phases and "retention_event" not in phases
    assert all(seconds >= 0.0 for seconds in phases.values())


def test_hand_promotion_without_a_recorder_runs_untimed(tmp_path, monkeypatch):
    result, captured = _hand._drive_accept_hand_promotion(tmp_path, monkeypatch)

    assert result["error"].startswith("hand_promotion_finalize_failed:captured"), result
    assert "acceptance_evidence_record" in captured
    assert hvs is not None
