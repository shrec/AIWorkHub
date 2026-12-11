"""NF-2026-02615: an honest toolchain receipt drift re-enters finalization once.

Measured: a canonical commit landed while validation-only replays were in
flight, so each replay's finalizer verified a launch receipt whose
``cache_identity`` no longer matched and failed with
``validation_toolchain_authority_receipt_cache_identity_mismatch`` -- a
``RECEIPT_DRIFT_CODES`` member. The card went finalize_failed -> blocked and
only a manual ``retry_finalization`` (provider not relaunched) moved it on.

These tests drive the real ``ProcessManager`` finalize entry points with a
finalizer stub that runs the REAL receipt verification against the on-disk
request metadata, so the first validation still checks the launch receipt
(the TOCTOU binding) and only its drift outcome is retried -- through the
existing ``retry_finalization`` machinery, at most once per request.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    finalize_retry_dispatch,
    process_launcher,
    terminal_failure_classification,
    toolchain_authority,
    worker_workspace,
)

_REQUEST_ID = "c" * 32
_TASK_ID = "TASK_NF02615"
_RUNNER = "claude_worker_nf02615"
_TOPIC = "needfix_conversion"
_ADAPTER = "vscode_lm"
_CACHE_DRIFT = "validation_toolchain_authority_receipt_cache_identity_mismatch"
_MAC = "validation_toolchain_authority_receipt_mac_mismatch"
_REQUEST_ID_MISMATCH = "validation_toolchain_authority_receipt_request_id_mismatch"
# Test-side bound on waiting for the detached retry; never a product deadline.
_BOUND_SECONDS = 30.0


@pytest.fixture(autouse=True)
def _isolated_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv(
        "AIWORKHUB_AUDIT_LOG_PATH",
        str(tmp_path / "isolated-runtime" / "process_logs" / "audit.jsonl"),
    )
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("6b" * 32))
    monkeypatch.setattr(
        process_launcher.storage_retention,
        "schedule_repository_cleanup",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(finalize_retry_dispatch, "SETTLE_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(finalize_retry_dispatch, "ADMISSION_WAIT_SECONDS", 300.0)
    yield
    assert _wait_idle(), "a dispatched retry outlived its test"


def _wait_idle() -> bool:
    deadline = time.monotonic() + _BOUND_SECONDS
    while finalize_retry_dispatch.in_flight(_REQUEST_ID):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _plan(argv, repo):
    def build(**_):
        return SimpleNamespace(argv=list(argv), cwd=str(repo), launchable=True, reason="")

    return build


def _harness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    drift_on_calls: tuple[int, ...] = (1,),
    minted_for=None,
    forge: bool = False,
    prefixed: bool = False,
):
    """A retained, exited request whose launch receipt drifts at finalization.

    ``drift_on_calls`` names the finalizer calls (1-based) before which a
    canonical commit moves the cache identity -- exactly the measured race.
    """
    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    monkeypatch.setattr(
        process_launcher.claude_auth,
        "auth_status",
        lambda: {"launchable": True, "blocker_reason": ""},
    )
    generation = [0]
    original_identity = toolchain_authority.ToolchainAuthority._cache_identity

    def drifting_identity(self, registry, card):
        identity, metadata, path = original_identity(self, registry, card)
        if not generation[0]:
            return identity, metadata, path
        moved = hashlib.sha256(f"{identity}:commit:{generation[0]}".encode()).hexdigest()
        return moved, metadata, path

    monkeypatch.setattr(
        toolchain_authority.ToolchainAuthority, "_cache_identity", drifting_identity
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    card = {"task_id": _TASK_ID, "runner": _RUNNER, "topic": _TOPIC, "status": "blocked"}
    manager = process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=lambda _task_id: {"returncode": 0, "stdout": json.dumps(card), "stderr": ""},
        collision_guard=lambda **_: {
            "returncode": 0,
            "stdout": '{"collision_free":true}',
            "stderr": "",
        },
        adapter_builder=_plan([sys.executable, "-c", "pass"], repo),
        isolation_enabled=False,
    )
    manager._toolchain_authority = toolchain_authority.ToolchainAuthority(
        manager.repo, capability_probe=lambda *_: ()
    )

    worktree_root = tmp_path / "worktrees"
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(worktree_root))
    workspace_path = worktree_root / _REQUEST_ID / "worktree"
    home_path = worktree_root / _REQUEST_ID / "home"
    workspace_path.mkdir(parents=True)
    home_path.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id=_REQUEST_ID,
        repo=manager.repo,
        path=workspace_path,
        home=home_path,
        allowed_writes=("out/result.json",),
        parent_baseline={},
        workspace_baseline={},
    )
    status_path = manager.process_dir / f"{_REQUEST_ID}.supervisor.json"
    metadata_path = manager.process_dir / f"{_REQUEST_ID}.request.json"
    worker_workspace.write_json_0600(status_path, {"state": "exited", "exit_code": 0})
    metadata = {
        "request_id": _REQUEST_ID,
        "task_id": _TASK_ID,
        "runner": _RUNNER,
        "topic": _TOPIC,
        "adapter_id": _ADAPTER,
        "execution_mode": "validation_only_replay",
        "supervisor_status_path": str(status_path),
        "workspace": workspace.as_metadata(),
        "validation": [f"{sys.executable} -m compileall -q src"],
        "allowed_writes": ["out/result.json"],
    }
    minted_card = minted_for(metadata) if minted_for else metadata
    receipt = toolchain_authority.authority_receipt(
        manager._toolchain_authority.evaluate(minted_card), minted_card
    )
    if forge:
        receipt["receipt_mac"] = "0" * 64
    metadata[toolchain_authority.RECEIPT_CARD_KEY] = receipt
    worker_workspace.write_json_0600(metadata_path, metadata)

    identity = {
        "request_id": _REQUEST_ID,
        "task_id": _TASK_ID,
        "runner": _RUNNER,
        "topic": _TOPIC,
        "adapter_id": _ADAPTER,
        "metadata_path": str(metadata_path),
        "supervisor_status_path": str(status_path),
    }
    calls: list[dict] = []

    def finalize(request_id_arg, supervisor_returncode=None, **_kwargs):
        assert request_id_arg == _REQUEST_ID
        calls.append(manager._request_events(request_id_arg)[-1] if calls else {})
        if len(calls) in drift_on_calls:
            generation[0] += 1  # a canonical commit lands mid-finalization
        on_disk = json.loads(metadata_path.read_text(encoding="utf-8"))
        try:
            # The finalizer's own full receipt verification (the TOCTOU binding).
            toolchain_authority.verify_authority_receipt(
                on_disk[toolchain_authority.RECEIPT_CARD_KEY], manager.repo, on_disk
            )
        except ValueError as exc:
            authority = terminal_failure_classification.terminal_event_authority(
                state="finalize_failed", exit_code=0, error=str(exc)
            )
            if prefixed:  # NF-2026-02546's first-finalization wrapper, carried verbatim
                authority["error"] = f"{toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX}:{exc}"
            return manager._append_event({
                **identity,
                **authority,
                "state": "finalize_failed",
                "workspace_retained": True,
            })
        return manager._append_event({
            **identity,
            "state": "review_ready",
            "workspace_retained": True,
            "error": "",
        })

    monkeypatch.setattr(manager, "_finalize_isolated_request", finalize)
    transitions: list = []
    monkeypatch.setattr(
        process_launcher.task_engine,
        "retry_finalize_failed",
        lambda *args, **kwargs: transitions.append((args, kwargs)) or {"ok": True, "stderr": ""},
    )
    outcomes: list = []
    monkeypatch.setattr(
        process_launcher.validation_auto_rework,
        "after_finalize",
        lambda _manager, result: outcomes.append(dict(result or {})),
    )
    return SimpleNamespace(
        manager=manager,
        metadata_path=metadata_path,
        receipt=receipt,
        calls=calls,
        transitions=transitions,
        outcomes=outcomes,
    )


def _events(harness) -> list[dict]:
    return harness.manager._request_events(_REQUEST_ID)


# --------------------------------------------------------------------------- #
# reproduction: the first finalization still verifies the launch receipt
# --------------------------------------------------------------------------- #


def test_reproduction_cache_identity_drift_blocks_the_card_without_the_refresh(
    monkeypatch, tmp_path
):
    harness = _harness(monkeypatch, tmp_path)
    # Pre-fix behaviour: nothing re-enters finalization after the drift.
    monkeypatch.setattr(
        toolchain_authority, "auto_refresh_drifted_receipt", lambda _manager, event: event
    )
    before = harness.metadata_path.read_bytes()

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)

    assert event["state"] == "finalize_failed"
    assert toolchain_authority.finalization_receipt_drift_code(event) == _CACHE_DRIFT
    assert len(harness.calls) == 1
    assert harness.transitions == []
    assert harness.metadata_path.read_bytes() == before
    assert _events(harness)[-1]["state"] == "finalize_failed"


# --------------------------------------------------------------------------- #
# the one automatic refresh
# --------------------------------------------------------------------------- #


def test_drift_only_failure_remints_and_reaches_review_ready_without_a_manager(
    monkeypatch, tmp_path
):
    harness = _harness(monkeypatch, tmp_path)

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)
    assert _wait_idle()

    assert event["state"] == "finalize_failed"
    assert event["toolchain_authority_receipt_auto_refresh_result"]["request_id"] == _REQUEST_ID
    assert len(harness.calls) == 2
    assert _events(harness)[-1]["state"] == "review_ready"
    # Exactly one card transition, attributed to the system actor, never a manager.
    assert len(harness.transitions) == 1
    args, kwargs = harness.transitions[0]
    assert args[1:4] == (_TASK_ID, _RUNNER, _REQUEST_ID)
    assert kwargs["actor"] == toolchain_authority.AUTO_RECEIPT_REFRESH_ACTOR
    assert kwargs["host_lane"] is False

    # The re-entered finalize ran on a re-minted receipt, still fully verified.
    finalizing = harness.calls[1]
    assert finalizing["state"] == "finalizing"
    assert finalizing["finalization_retry_provider_launched"] is False
    assert finalizing["toolchain_authority_receipt_refreshed"] == _CACHE_DRIFT
    record = finalizing[toolchain_authority.RECEIPT_REFRESH_EVENT_KEY]
    refreshed = json.loads(harness.metadata_path.read_text(encoding="utf-8"))[
        toolchain_authority.RECEIPT_CARD_KEY
    ]
    assert record["drift_code"] == _CACHE_DRIFT
    assert record["automatic"] is True
    assert record["at"]
    assert record["previous_receipt_sha256"] == toolchain_authority.receipt_digest(harness.receipt)
    assert record["refreshed_receipt_sha256"] == toolchain_authority.receipt_digest(refreshed)
    assert record["previous_receipt_sha256"] != record["refreshed_receipt_sha256"]
    assert toolchain_authority.automatic_receipt_refreshes(_events(harness)) == 1


def test_validation_only_replay_entry_point_also_refreshes_once(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path)

    event = toolchain_authority.finalize_validation_replay(harness.manager, _REQUEST_ID, 0)
    assert _wait_idle()

    assert event["state"] == "finalize_failed"
    assert len(harness.calls) == 2
    assert len(harness.transitions) == 1
    assert _events(harness)[-1]["state"] == "review_ready"


def test_a_receipt_refresh_required_prefixed_drift_is_auto_refreshed_once(monkeypatch, tmp_path):
    # NF-2026-02546 raises refreshable drift at first finalization with this prefix.
    harness = _harness(monkeypatch, tmp_path, prefixed=True)

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)
    assert _wait_idle()

    prefix = toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX
    assert event["error"] == f"{prefix}:{_CACHE_DRIFT}"
    assert toolchain_authority.finalization_receipt_drift_code(event) == _CACHE_DRIFT
    assert event[toolchain_authority.AUTO_REFRESH_RESULT_KEY]["request_id"] == _REQUEST_ID
    assert len(harness.calls) == 2 and len(harness.transitions) == 1
    assert harness.calls[1][toolchain_authority.RECEIPT_REFRESH_EVENT_KEY]["drift_code"] == _CACHE_DRIFT
    assert toolchain_authority.automatic_receipt_refreshes(_events(harness)) == 1
    assert _events(harness)[-1]["state"] == "review_ready"


def test_raising_refresh_is_reported_on_the_terminal_event_never_replayed(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path)

    def raising_retry(*_args, **_kwargs):
        raise OSError("retry store unavailable")

    monkeypatch.setattr(harness.manager, "retry_finalization", raising_retry)

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)

    assert event["state"] == "finalize_failed"
    assert event[toolchain_authority.AUTO_REFRESH_ERROR_KEY].startswith("OSError:")
    assert toolchain_authority.AUTO_REFRESH_RESULT_KEY not in event
    assert len(harness.calls) == 1
    assert harness.transitions == []
    assert _events(harness)[-1]["state"] == "finalize_failed"


def test_a_second_drift_blocks_the_card_as_before(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, drift_on_calls=(1, 2))

    harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)
    assert _wait_idle()

    assert len(harness.calls) == 2
    assert len(harness.transitions) == 1
    latest = _events(harness)[-1]
    assert latest["state"] == "finalize_failed"
    assert toolchain_authority.finalization_receipt_drift_code(latest) == _CACHE_DRIFT
    assert toolchain_authority.automatic_receipt_refreshes(_events(harness)) == 1
    # The bound is durable: no further automatic re-entry for this request.
    assert toolchain_authority.auto_refresh_drifted_receipt(harness.manager, latest) is latest
    refused = harness.manager.retry_finalization(
        _REQUEST_ID, _TASK_ID, auto_receipt_refresh=True
    )
    assert refused["ok"] is False
    assert refused["error"] == "toolchain_receipt_auto_refresh_refused:limit_reached"
    assert len(harness.calls) == 2 and len(harness.transitions) == 1


# --------------------------------------------------------------------------- #
# tamper / corruption / unavailable preflight never auto-refresh
# --------------------------------------------------------------------------- #


def test_a_forged_receipt_that_also_drifted_is_refused_before_any_transition(
    monkeypatch, tmp_path
):
    # The full check reports the drift first; the refresh still judges the MAC.
    harness = _harness(monkeypatch, tmp_path, forge=True)
    before = harness.metadata_path.read_bytes()

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)
    assert _wait_idle()

    assert event["toolchain_authority_receipt_auto_refresh_result"] == {
        "ok": False,
        "request_id": _REQUEST_ID,
        "task_id": _TASK_ID,
        "error": "finalization_retry_toolchain_receipt_invalid:" + _MAC,
    }
    assert len(harness.calls) == 1
    assert harness.transitions == []
    assert harness.metadata_path.read_bytes() == before
    assert _events(harness)[-1]["state"] == "finalize_failed"


def test_a_mac_only_forgery_never_triggers_the_refresh(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, forge=True, drift_on_calls=())
    before = harness.metadata_path.read_bytes()

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)

    assert event["state"] == "finalize_failed"
    assert toolchain_authority.finalization_receipt_drift_code(event) == ""
    assert "toolchain_authority_receipt_auto_refresh_result" not in event
    assert len(harness.calls) == 1 and harness.transitions == []
    assert harness.metadata_path.read_bytes() == before


def test_a_request_id_mismatch_never_triggers_the_refresh(monkeypatch, tmp_path):
    harness = _harness(
        monkeypatch,
        tmp_path,
        minted_for=lambda metadata: {**metadata, "request_id": "f" * 32},
    )
    before = harness.metadata_path.read_bytes()

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)

    assert event["state"] == "finalize_failed"
    assert event["error"] == f"finalize_failed:{_REQUEST_ID_MISMATCH}:exit_code=0"
    assert "toolchain_authority_receipt_auto_refresh_result" not in event
    assert len(harness.calls) == 1 and harness.transitions == []
    assert harness.metadata_path.read_bytes() == before


def test_an_unavailable_fresh_preflight_still_blocks(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path)
    harness.manager._toolchain_authority = toolchain_authority.ToolchainAuthority(
        harness.manager.repo,
        capability_probe=lambda *_: ("executable:/missing/aiworkhub-nf02615-tool",),
    )
    before = harness.metadata_path.read_bytes()

    event = harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)
    assert _wait_idle()

    result = event["toolchain_authority_receipt_auto_refresh_result"]
    assert result["ok"] is False
    assert result["error"].startswith("finalization_retry_toolchain_unavailable:")
    assert len(harness.calls) == 1 and harness.transitions == []
    assert harness.metadata_path.read_bytes() == before
    assert _events(harness)[-1]["state"] == "finalize_failed"


def test_the_automatic_flag_refuses_a_non_drift_failure(monkeypatch, tmp_path):
    harness = _harness(monkeypatch, tmp_path, forge=True, drift_on_calls=())
    harness.manager._finalize_after_process_exit(_REQUEST_ID, 0)

    refused = harness.manager.retry_finalization(
        _REQUEST_ID, _TASK_ID, auto_receipt_refresh=True
    )

    assert refused["error"] == "toolchain_receipt_auto_refresh_refused:not_receipt_drift"
    assert len(harness.calls) == 1 and harness.transitions == []


# --------------------------------------------------------------------------- #
# the drift matcher is exact
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("code", sorted(toolchain_authority.RECEIPT_DRIFT_CODES))
def test_every_drift_code_is_recognised_in_the_classifier_shape(code):
    classified = terminal_failure_classification.terminal_event_authority(
        state="finalize_failed", exit_code=0, error=code
    )["error"]
    prefixed = f"{toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX}:{code}"
    wrapped = f"finalize_failed:{prefixed}:exit_code=0"
    for error in (code, "finalize_failed:" + code, classified, prefixed, wrapped):
        event = {"state": "finalize_failed", "error": error}
        assert toolchain_authority.finalization_receipt_drift_code(event) == code


def test_the_classified_refresh_required_diagnostic_is_recognised_by_its_prefix():
    prefix = toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX
    classified = terminal_failure_classification.terminal_event_authority(
        state="finalize_failed", exit_code=0, error=f"{prefix}:{_CACHE_DRIFT}"
    )["error"]
    event = {"state": "finalize_failed", "error": classified}
    assert toolchain_authority.finalization_receipt_drift_code(event) == prefix


@pytest.mark.parametrize(
    "event",
    [
        {"state": "finalize_failed", "error": f"finalize_failed:{_MAC}:exit_code=0"},
        {"state": "finalize_failed", "error": f"finalize_failed:{_REQUEST_ID_MISMATCH}:exit_code=0"},
        {"state": "finalize_failed", "error": "validation_toolchain_authority_receipt_schema"},
        {"state": "finalize_failed", "error": "validation_toolchain_authority_secret_unavailable:x"},
        {
            "state": "finalize_failed",
            "error": "finalizer_retries_exhausted:attempt=1:" + _CACHE_DRIFT,
        },
        {
            "state": "finalize_failed",
            "error": f"finalize_failed:{_CACHE_DRIFT}:exit_code=0:extra",
        },
        {"state": "validation_failed", "error": "validation_failed:" + _CACHE_DRIFT},
        {"state": "finalize_failed", "error": ""},
        {"state": "finalize_failed"},
    ],
    ids=[
        "mac",
        "request-id",
        "schema",
        "secret",
        "chained",
        "trailing-text",
        "other-state",
        "empty",
        "missing",
    ],
)
def test_tamper_and_non_drift_failures_are_never_matched(event):
    assert toolchain_authority.finalization_receipt_drift_code(event) == ""


def test_receipt_digest_is_canonical_and_absent_receipt_is_empty():
    assert toolchain_authority.receipt_digest(None) == ""
    assert toolchain_authority.receipt_digest({"b": 1, "a": 2}) == (
        toolchain_authority.receipt_digest({"a": 2, "b": 1})
    )


def test_adopt_refreshed_receipt_records_both_digests_and_swaps_the_receipt():
    key = toolchain_authority.RECEIPT_CARD_KEY
    card = {key: {"old": 1}}
    assert toolchain_authority.adopt_refreshed_receipt(card, "", None, True, "t0") == {}
    assert card == {key: {"old": 1}}

    fields = toolchain_authority.adopt_refreshed_receipt(card, _CACHE_DRIFT, {"new": 2}, True, "t1")

    assert fields == {
        toolchain_authority.RECEIPT_REFRESH_EVENT_KEY: {
            "drift_code": _CACHE_DRIFT,
            "previous_receipt_sha256": toolchain_authority.receipt_digest({"old": 1}),
            "refreshed_receipt_sha256": toolchain_authority.receipt_digest({"new": 2}),
            "automatic": True,
            "at": "t1",
        }
    }
    assert card == {key: {"new": 2}}


def test_require_drift_refuses_a_receipt_that_did_not_drift(tmp_path):
    authority = toolchain_authority.ToolchainAuthority(tmp_path, capability_probe=lambda *_: ())
    assert toolchain_authority.refresh_drifted_receipt(None, tmp_path, {}, authority) == (None, "")
    with pytest.raises(ValueError, match="toolchain_receipt_auto_refresh_refused:receipt_not_drifted"):
        toolchain_authority.refresh_drifted_receipt(
            None, tmp_path, {}, authority, require_drift=True
        )


def test_auto_refresh_refusal_names_its_cause():
    drift = {"state": "finalize_failed", "error": f"finalize_failed:{_CACHE_DRIFT}:exit_code=0"}
    record = {toolchain_authority.RECEIPT_REFRESH_EVENT_KEY: {"automatic": True}}
    assert toolchain_authority.auto_refresh_refusal(drift, [drift]) == ""
    assert toolchain_authority.auto_refresh_refusal(drift, [record, drift]) == (
        "toolchain_receipt_auto_refresh_refused:limit_reached"
    )
    assert toolchain_authority.auto_refresh_refusal({"state": "finalize_failed"}, []) == (
        "toolchain_receipt_auto_refresh_refused:not_receipt_drift"
    )
