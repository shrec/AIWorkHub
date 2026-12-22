"""NF-2026-02460: refusals must teach the caller how to correct the call."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from aiworkhub import context_writes, needfix_store

_EXPECTED_ACTIONS = "amend,checkpoint,close,event,handoff,redact,start,state"


def test_invalid_session_action_keeps_code_and_lists_sorted_valid_actions(tmp_path: Path) -> None:
    actor = {
        "role": "manager",
        "actor_id": "tester",
        "provider": "test",
        "session_id": "session-1",
    }
    with pytest.raises(context_writes.ContextWriteError) as excinfo:
        context_writes.session_write(
            tmp_path,
            actor=actor,
            action="bogus",  # type: ignore[arg-type]
            topic="topic",
            content="content",
            idempotency_key="nf02460-key-0001",
            provenance="test",
        )
    text = str(excinfo.value)
    assert text.startswith("invalid_session_action")
    assert text == f"invalid_session_action:expected one of {_EXPECTED_ACTIONS}"
    for action in get_args(context_writes.SessionAction):
        assert action in text.split("expected one of ", 1)[1].split(",")


def test_resolve_verified_refusal_names_reason_parameter(tmp_path: Path) -> None:
    with pytest.raises(needfix_store.NeedFixValidationError) as excinfo:
        needfix_store.resolve_verified_needfix(tmp_path, "NF-2026-00000", resolution_note="  ")
    text = str(excinfo.value)
    assert text.startswith("resolution_note is required for manager-verified resolution")
    assert "`reason`" in text
    assert "aiworkhub_needfix_transition" in text
