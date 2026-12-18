"""NF-2026-02812: re-running sealed bytes after a manager validation amend.

A correct delta failed only because the card's manager-authored declared
validation was incomplete. After the manager amended it, (1) a provider
relaunch reproducing the unchanged delta was refused ``rework_no_delta`` and
(2) ``recover_blocked_rework(validation_only_replay=True)`` was refused
``validation_only_replay_predecessor_gate_missing``.

What is locked here:

* a byte-exact reproduction whose declared validation differs from the one
  recorded in the predecessor's own request packet mints no refusal;
* the same reproduction under UNCHANGED validation is still refused;
* an absent, unreadable, oversized, malformed or mis-bound predecessor packet
  is no amendment and keeps the refusal;
* after an amend, core admits a validation-only replay when the rejection
  disposition pins exactly the sealed hashes and the rejected request's
  terminal event recorded the gate; mismatched hashes, a missing gate or
  unchanged validation still refuse with the same reason code;
* the launcher mirrors that rule and still authenticates the gate;
* the finalizer measures the worker MCP gate before the required-output gate,
  so a terminal raised there keeps the gate on its process event.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher as pl  # noqa: E402
from aiworkhub import process_launcher_evidence as evidence  # noqa: E402
from aiworkhub import process_launcher_ext7 as ext7  # noqa: E402
from aiworkhub.process_launcher_acceptance import (  # noqa: E402
    changed_path_hashes,
)

from test_rework_no_delta_nf1370 import (  # noqa: E402
    _PREDECESSOR,
    _call_lines,
    _finalizer,
    _metadata,
    _seed_rework_workspace,
)
from test_blocked_rework_recovery import (  # noqa: E402,F401 - fixture import
    _get_card,
    _nf919_state,
    _nf1112_insert,
    nf1112_coord,
)

_PREDECESSOR_REQUEST_ID = "nf1370-predecessor"
_TASK_ID = "AIWORKHUB_NF1370"
_ORIGINAL = ["python -m pytest -q tests/test_alpha.py"]
_AMENDED = ["python -m pytest -q tests/test_alpha.py tests/test_beta.py"]
_ABSENT = object()


def _write_packet(process_dir: Path, request_id: str, packet) -> Path:
    process_dir.mkdir(parents=True, exist_ok=True)
    path = process_dir / f"{request_id}.request.json"
    if isinstance(packet, (bytes, str)):
        path.write_bytes(packet if isinstance(packet, bytes) else packet.encode("utf-8"))
    else:
        path.write_text(json.dumps(packet), encoding="utf-8")
    return path


def _packet(request_id: str, task_id: str, validation) -> dict:
    packet = {
        "schema_id": "aiworkhub.task_mcp.isolated_request.v1",
        "request_id": request_id,
        "task_id": task_id,
    }
    if validation is not _ABSENT:
        packet["validation"] = validation
    return packet


def _reproduction(tmp_path: Path, *, current=_AMENDED, recorded=_ORIGINAL, packet=None):
    workspace = _seed_rework_workspace(tmp_path, _PREDECESSOR)
    changed = sorted(_PREDECESSOR)
    sealed = changed_path_hashes(workspace, changed)
    assert set(sealed) == set(changed)
    metadata = _metadata(workspace, sealed)
    process_dir = tmp_path / "processes"
    metadata["request_id"] = "nf02812-successor"
    metadata["metadata_path"] = str(process_dir / "nf02812-successor.request.json")
    if current is not _ABSENT:
        metadata["validation"] = current
    if packet is None:
        packet = _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, recorded)
    if packet is not _ABSENT:
        _write_packet(process_dir, _PREDECESSOR_REQUEST_ID, packet)
    return workspace, metadata, changed


def _refuse(workspace, metadata, changed, *, replay: bool = False) -> str:
    return evidence.rework_no_delta_refusal(
        workspace, metadata, changed, validation_only_replay=replay
    )


def _refused(refusal: str) -> bool:
    return refusal.startswith(evidence.REWORK_NO_DELTA + ":")


# --------------------------------------------------------------------------- #
# part (a): rework_no_delta after a validation amend
# --------------------------------------------------------------------------- #


def test_amended_validation_reproduction_is_not_refused(tmp_path):
    workspace, metadata, changed = _reproduction(tmp_path)

    assert _refuse(workspace, metadata, changed) == ""

    # Contrast on the SAME bytes: the validation the predecessor ran with.
    metadata["validation"] = list(_ORIGINAL)
    assert _refused(_refuse(workspace, metadata, changed))


def test_unchanged_validation_reproduction_is_still_refused(tmp_path):
    workspace, metadata, changed = _reproduction(
        tmp_path, current=list(_ORIGINAL), recorded=list(_ORIGINAL)
    )

    refusal = _refuse(workspace, metadata, changed)
    assert _refused(refusal)
    for relative in changed:
        assert relative in refusal


@pytest.mark.parametrize(
    "packet",
    [
        _ABSENT,  # no predecessor packet at all
        b"{not json",
        b"\xff\xfe\x00garbage",
        "[]",
        _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, _ABSENT),
        _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, None),
        _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, "python -m pytest"),
        _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, ["", "python -m pytest"]),
        _packet(_PREDECESSOR_REQUEST_ID, _TASK_ID, [7]),
        _packet("some-other-request", _TASK_ID, _ORIGINAL),
        _packet(_PREDECESSOR_REQUEST_ID, "ANOTHER_TASK", _ORIGINAL),
    ],
    ids=[
        "absent", "not_json", "not_utf8", "not_object", "no_validation",
        "null_validation", "string_validation", "blank_command",
        "non_str_command", "other_request", "other_task",
    ],
)
def test_absent_or_unreadable_predecessor_validation_keeps_the_refusal(
    tmp_path, packet
):
    workspace, metadata, changed = _reproduction(tmp_path, packet=packet)

    assert _refused(_refuse(workspace, metadata, changed))


@pytest.mark.parametrize("current", [_ABSENT, None, "python -m pytest", [""], [3]])
def test_unreadable_current_validation_keeps_the_refusal(tmp_path, current):
    workspace, metadata, changed = _reproduction(tmp_path, current=current)

    assert _refused(_refuse(workspace, metadata, changed))


def test_oversized_predecessor_packet_is_refused_unread(tmp_path, monkeypatch):
    workspace, metadata, changed = _reproduction(tmp_path)
    assert _refuse(workspace, metadata, changed) == ""

    monkeypatch.setattr(ext7, "MAX_REQUEST_PACKET_BYTES", 16)
    assert _refused(_refuse(workspace, metadata, changed))


@pytest.mark.parametrize(
    "request_id", ["../escape", "a/b", "a\\b", "C:evil", "", "   ", None, 7]
)
def test_an_unsafe_predecessor_request_id_is_never_read(tmp_path, request_id):
    workspace, metadata, changed = _reproduction(tmp_path)
    metadata["rework_predecessor"]["request_id"] = request_id

    assert _refused(_refuse(workspace, metadata, changed))


def test_the_predecessor_is_located_through_the_record_that_seals_the_bytes(
    tmp_path,
):
    """A sibling field naming another request's packet exempts nothing."""
    workspace, metadata, changed = _reproduction(
        tmp_path, current=list(_ORIGINAL), recorded=list(_ORIGINAL)
    )
    _write_packet(
        tmp_path / "processes", "decoy", _packet("decoy", _TASK_ID, ["other"])
    )
    metadata["recovery_predecessor"] = {"request_id": "decoy"}
    metadata["rejection_disposition"] = {"request_id": "decoy"}

    assert _refused(_refuse(workspace, metadata, changed))


def test_without_metadata_path_the_env_process_dir_is_used(tmp_path, monkeypatch):
    workspace, metadata, changed = _reproduction(tmp_path)
    del metadata["metadata_path"]
    monkeypatch.setenv(pl.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    assert _refuse(workspace, metadata, changed) == ""

    monkeypatch.setenv(pl.PROCESS_DIR_ENV, str(tmp_path / "elsewhere"))
    assert _refused(_refuse(workspace, metadata, changed))


def test_a_real_delta_and_replay_semantics_are_unchanged(tmp_path):
    workspace, metadata, changed = _reproduction(
        tmp_path, current=list(_ORIGINAL), recorded=list(_ORIGINAL)
    )
    assert _refuse(workspace, metadata, changed, replay=True) == ""
    first = workspace.path / changed[0]
    first.write_text(first.read_text(encoding="utf-8") + "# edit\n", encoding="utf-8")
    assert _refuse(workspace, metadata, changed) == ""


def test_the_exemption_is_documented_beside_the_others():
    doc = evidence.rework_no_delta_refusal.__doc__ or ""
    for marker in ("NF-2026-01405", "NF-2026-01555", "NF-2026-01797",
                   "NF-2026-01952", "NF-2026-02812"):
        assert marker in doc
    assert doc.index("NF-2026-01952") < doc.index("NF-2026-02812")


# --------------------------------------------------------------------------- #
# part (b): the amended validation-only replay gate (one shared definition)
# --------------------------------------------------------------------------- #

_P = "e" * 32
_R = "f" * 32
_PATH = "src/aiworkhub/alpha.py"
_SEALED = {_PATH: hashlib.sha256(b"candidate\n").hexdigest()}
_GATE = {
    "gated": True,
    "satisfied": True,
    "task_type": "code",
    "project_context_required": True,
    "required_tools": ["source_graph"],
    "verification": {"ok": True},
}


def _replay_card(task_id: str, *, disposition_hashes=None, validation=None) -> dict:
    return {
        "task_id": task_id,
        "topic": "coding",
        "status": "blocked",
        "worker_status": "blocked",
        "claim_epoch": 2,
        "validation": list(validation if validation is not None else _AMENDED),
        "project_context": {"task_type": "code", "required": True},
        "rework_predecessor": {
            "schema_id": "aiworkhub.rework_predecessor.v1",
            "request_id": _P,
            "changed_path_hashes": dict(_SEALED),
        },
        "rejection_disposition": {
            "schema_id": evidence.REJECTION_DISPOSITION_SCHEMA_ID,
            "failure_category": "candidate_code",
            "request_id": _R,
            "changed_path_hashes": dict(
                _SEALED if disposition_hashes is None else disposition_hashes
            ),
        },
    }


def _events(task_id: str, *, gate: bool = True) -> dict[str, list[dict]]:
    terminal = "review_ready"
    assert terminal in pl.TERMINAL_PROCESS_STATES
    rejected = {"request_id": _R, "task_id": task_id, "state": terminal}
    if gate:
        rejected["worker_mcp_gate"] = dict(_GATE)
    return {
        _P: [{"request_id": _P, "task_id": task_id, "state": terminal}],
        _R: [rejected],
    }


def _amended_gate(tmp_path: Path, card: dict, events: dict, task_id: str):
    return ext7.amended_replay_gate(
        card,
        task_id=task_id,
        predecessor_request_id=_P,
        process_dir=tmp_path / "processes",
        request_events=lambda rid: events.get(rid, []),
        terminal_states=pl.TERMINAL_PROCESS_STATES,
    )


def test_amended_replay_gate_admits_only_pinned_bytes_with_a_recorded_gate(tmp_path):
    task_id = "NF02812_UNIT"
    _write_packet(tmp_path / "processes", _P, _packet(_P, task_id, _ORIGINAL))
    card = _replay_card(task_id)

    assert _amended_gate(tmp_path, card, _events(task_id), task_id) == _GATE
    # Missing gate evidence admits nothing.
    assert _amended_gate(tmp_path, card, _events(task_id, gate=False), task_id) is None
    # A gate recorded for another task admits nothing.
    assert _amended_gate(tmp_path, card, _events("OTHER"), task_id) is None
    # Mismatched, empty or malformed disposition hashes admit nothing.
    for hashes in ({_PATH: "0" * 64}, {}, {_PATH: ""}, {"other.py": _SEALED[_PATH]}):
        mismatched = _replay_card(task_id, disposition_hashes=hashes)
        assert _amended_gate(tmp_path, mismatched, _events(task_id), task_id) is None
    # Unchanged validation is no amendment.
    unchanged = _replay_card(task_id, validation=_ORIGINAL)
    assert _amended_gate(tmp_path, unchanged, _events(task_id), task_id) is None
    # A wrong-schema disposition admits nothing.
    wrong = _replay_card(task_id)
    wrong["rejection_disposition"]["schema_id"] = "aiworkhub.rejection_disposition.v0"
    assert _amended_gate(tmp_path, wrong, _events(task_id), task_id) is None


def _append_events(log: Path, events: dict[str, list[dict]]) -> None:
    with log.open("a", encoding="utf-8") as handle:
        for rows in events.values():
            for row in rows:
                handle.write(json.dumps(row) + "\n")


def _recover(task_id: str):
    from aiworkhub import core

    return core.recover_blocked_rework(
        task_id, feedback_reason="replay validation", validation_only_replay=True,
    )


@pytest.mark.parametrize(
    "variant", ["admitted", "mismatched_hashes", "gate_missing", "unchanged_validation"]
)
def test_recover_blocked_rework_after_validation_amend(nf1112_coord, variant):
    repo = nf1112_coord
    tmp_path = repo.parent
    task_id = f"NF02812_{variant.upper()}"
    _write_packet(tmp_path / "processes", _P, _packet(_P, task_id, _ORIGINAL))
    _append_events(
        tmp_path / "processes.jsonl",
        _events(task_id, gate=variant != "gate_missing"),
    )
    card = _replay_card(
        task_id,
        disposition_hashes=(
            {_PATH: "0" * 64} if variant == "mismatched_hashes" else None
        ),
        validation=_ORIGINAL if variant == "unchanged_validation" else None,
    )
    _nf1112_insert(repo, task_id, status="blocked", card=card)
    before = _nf919_state(repo, task_id)

    result = _recover(task_id)

    if variant == "admitted":
        assert result.get("reason") != "validation_only_replay_predecessor_gate_missing"
        assert "validation_only_replay_predecessor_gate_missing" not in str(
            result.get("stderr") or ""
        )
        return
    assert result["ok"] is False, result
    assert result["reason"] == "validation_only_replay_predecessor_gate_missing"
    assert _nf919_state(repo, task_id) == before
    assert _get_card(repo, task_id)["status"] == "blocked"


def _launcher_receipt(tmp_path: Path, card: dict, events: dict, task_id: str):
    manager = SimpleNamespace(
        _request_events=lambda rid: list(events.get(rid, [])),
        process_dir=tmp_path / "processes",
        repo=tmp_path,
    )
    authorization = {
        "predecessor_request_id": _P,
        "changed_path_hashes": dict(_SEALED),
        "next_claim_epoch": 3,
        "request_id": "1" * 32,
        "repo": str(tmp_path.resolve()),
    }
    return pl.ProcessManager._validation_replay_predecessor_mcp_receipt(
        manager, card, authorization, task_id
    )


def test_the_launcher_mirrors_the_amended_replay_rule(tmp_path):
    task_id = "NF02812_LAUNCH"
    _write_packet(tmp_path / "processes", _P, _packet(_P, task_id, _ORIGINAL))

    receipt = _launcher_receipt(tmp_path, _replay_card(task_id), _events(task_id), task_id)
    assert receipt is not None
    assert receipt["predecessor_request_id"] == _P
    assert receipt["worker_mcp_gate"]["satisfied"] is True
    assert receipt["worker_mcp_gate"]["verification"] == {"ok": True}

    # Unchanged validation, missing gate and mismatched hashes still fail closed.
    for card, events in (
        (_replay_card(task_id, validation=_ORIGINAL), _events(task_id)),
        (_replay_card(task_id), _events(task_id, gate=False)),
        (_replay_card(task_id, disposition_hashes={_PATH: "0" * 64}), _events(task_id)),
    ):
        with pytest.raises(pl.LaunchRejected):
            _launcher_receipt(tmp_path, card, events, task_id)


def test_the_launcher_still_authenticates_an_amended_gate(tmp_path):
    task_id = "NF02812_UNSATISFIED"
    _write_packet(tmp_path / "processes", _P, _packet(_P, task_id, _ORIGINAL))
    events = _events(task_id)
    events[_R][0]["worker_mcp_gate"] = dict(_GATE, satisfied=False, reason="missing")

    with pytest.raises(pl.LaunchRejected, match="worker_mcp_gate_unsatisfied"):
        _launcher_receipt(tmp_path, _replay_card(task_id), events, task_id)


def test_the_finalizer_measures_the_gate_before_the_required_output_gate():
    """Root fix: a required-output terminal no longer drops worker_mcp_gate."""
    finalizer = _finalizer()
    gate = _call_lines(finalizer, "_worker_mcp_live_call_gate")
    validated = _call_lines(finalizer, "validate_required_outputs")
    assert gate and len(validated) == 1
    # No gate is measured after the required-output gate any more, and the
    # finalization-path measurement sits immediately before it.
    assert [line for line in gate if line > validated[0]] == []
    assert validated[0] - max(gate) <= 3
