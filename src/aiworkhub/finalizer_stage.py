"""NF-2026-02604: bounded read and human rendering of the finalizer's optional sub-stage.

Extracted from ``process_launcher`` (NF-2026-01729 size ratchet); ``process_launcher``
re-imports every name here, so ``process_launcher.<name>`` keeps resolving.
"""

from __future__ import annotations

import time
from typing import Any

from . import finalize_retry_dispatch

FINALIZER_COMMAND_MAX_CHARS = 200
FINALIZER_PROGRESS_MAX_TOTAL = 10_000
FINALIZER_PROGRESS_MAX_SECONDS = 10_000_000.0


def _bounded_finalization_stage(raw: dict[str, Any]) -> dict[str, Any]:
    """The optional sub-stage fields, each type/range-bounded, else ``{}``.

    The stage comes from a fixed set only (an unknown one is dropped, never
    echoed); without a known stage no other stage field is kept.
    """
    stage = raw.get("stage")
    if not isinstance(stage, str) or stage not in finalize_retry_dispatch.FINALIZER_STAGES:
        return {}
    fields: dict[str, Any] = {"stage": stage}
    for key in ("stage_total", "slots_held"):
        value = raw.get(key)
        if type(value) is int and 0 <= value <= FINALIZER_PROGRESS_MAX_TOTAL:
            fields[key] = value
    wait = raw.get("slot_wait_seconds")
    if type(wait) in (int, float) and 0 <= wait <= FINALIZER_PROGRESS_MAX_SECONDS:
        fields["slot_wait_seconds"] = round(wait, 1) + 0
    return fields


def _format_stage_seconds(seconds: float) -> str:
    """``45s`` under a minute, else whole minutes (``9m``)."""
    return f"{int(seconds)}s" if seconds < 60 else f"{int(seconds // 60)}m"


def _format_finalization_stage(bounded: dict[str, Any]) -> str:
    """The human sub-stage of an already-bounded progress record, else ``""``."""
    stage = bounded.get("stage")
    total = bounded.get("stage_total")
    held = bounded.get("slots_held")
    wait = bounded.get("slot_wait_seconds")
    if stage == finalize_retry_dispatch.FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT:
        parts = ["neighbours waiting for host slot"]
        if held is not None and total:
            parts.append(f"({held}/{total} held)")
        if wait is not None:
            parts.append(_format_stage_seconds(wait))
        return " ".join(parts)
    if stage == finalize_retry_dispatch.FINALIZER_STAGE_NEIGHBOURS_RUNNING:
        text = f"neighbours running {total} tests" if total else "neighbours running"
        if wait:
            text += f" (waited {_format_stage_seconds(wait)} for host slot)"
        return text
    if stage == finalize_retry_dispatch.FINALIZER_STAGE_BASE_RED_RERUN:
        return f"base-red rerun of {total} tests" if total else "base-red rerun"
    return ""


def _bounded_finalization_progress(raw: Any) -> dict[str, Any]:
    """Whitelisted, size-bounded copy of a finalizer progress record, else ``{}``."""
    if not isinstance(raw, dict):
        return {}
    phase, total, elapsed = (raw.get(key) for key in ("phase", "total", "elapsed_seconds"))
    if (
        not isinstance(phase, str)
        or type(total) is not int or not 0 <= total <= FINALIZER_PROGRESS_MAX_TOTAL
        or type(elapsed) not in (int, float)
        or not 0 <= elapsed <= FINALIZER_PROGRESS_MAX_SECONDS
    ):
        return {}
    kept: list[str] = []
    for char in phase:
        if char.isprintable():
            kept.append(char)
            if len(kept) == FINALIZER_COMMAND_MAX_CHARS:
                break
    if not kept:
        return {}
    return {
        "phase": "".join(kept),
        "total": total,
        "elapsed_seconds": round(elapsed, 1) + 0,
        **_bounded_finalization_stage(raw),
    }


def format_finalization_progress(progress: Any) -> str:
    """``validating N command(s), Ts`` plus `` · <stage>`` when one is known, else ``""``."""
    bounded = _bounded_finalization_progress(progress)
    if not bounded:
        return ""
    text = f"{bounded['phase']} {bounded['total']} command(s), {bounded['elapsed_seconds']}s"
    stage = _format_finalization_stage(bounded)
    return f"{text} · {stage}" if stage else text


class StageState:
    """The finalizer heartbeat's optional sub-stage; the heartbeat's guard serialises every call."""

    def __init__(self) -> None:
        self.stage = ""
        self.total = 0
        self.started = time.monotonic()
        self.slots_held: int | None = None
        self.slot_wait_seconds: float | None = None

    def set(
        self, stage: str, total: int = 0, *,
        slots_held: int | None = None, slot_wait_seconds: float | None = None,
    ) -> None:
        """Set (``""`` clears) the sub-stage; its clock restarts only when the stage changes."""
        if stage != self.stage:
            self.started = time.monotonic()
        self.stage, self.total, self.slots_held = stage, total, slots_held
        self.slot_wait_seconds = (
            None if slot_wait_seconds is None else round(float(slot_wait_seconds), 1)
        )

    def clear(self) -> None:
        self.set("")

    def fields(self, now: float) -> dict[str, Any]:
        """The published sub-stage fields at monotonic ``now``, ``{}`` while no stage is set."""
        if not self.stage:
            return {}
        fields: dict[str, Any] = {"stage": self.stage, "stage_total": self.total}
        if self.stage == finalize_retry_dispatch.FINALIZER_STAGE_NEIGHBOURS_WAITING_SLOT:
            # Still blocked in the slot wait: only the heartbeat thread beats.
            fields["slot_wait_seconds"] = round(now - self.started, 1)
        elif self.slot_wait_seconds is not None:
            fields["slot_wait_seconds"] = self.slot_wait_seconds
        if self.slots_held is not None:
            fields["slots_held"] = self.slots_held
        return fields
