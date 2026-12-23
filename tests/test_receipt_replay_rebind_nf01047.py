"""NF-2026-01047: hand-recoverable receipt mismatches no longer fail a replay.

(1) The first validation-only replay launch after
``recover_blocked_rework(validation_only_replay=true)`` was refused with
``receipt_card_identity_mismatch`` (provider_launched=false): the launch
preflight minted the receipt over the card it read, ``claim_start_exact``
committed a card hashing differently, and only a second recover+launch, whose
preflight read the committed card, succeeded. The launch now re-binds the
receipt to the committed card the way ``rebind_authority_receipt`` does, after
full verification against the card it was minted for.

(2) The receipt PATH fingerprint hashed each process's raw ``PATH`` bytes, so a
byte-different spelling of the same search order (trailing separator, repeated
directory) failed finalization with ``path_mismatch``. It now hashes the
normalized search order; a real PATH change still refuses.

Fail closed throughout: a forged receipt, an executable drift, changed
validation commands and an added PATH directory all still refuse.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher, toolchain_authority  # noqa: E402

_CARD_IDENTITY = toolchain_authority.RECEIPT_CARD_IDENTITY_DRIFT_CODE
_WRAPPED = f"{toolchain_authority.RECEIPT_REFRESH_REQUIRED_PREFIX}:{_CARD_IDENTITY}"
_PATH = "validation_toolchain_authority_receipt_path_mismatch"
_EXEC = "validation_toolchain_authority_executable_identity_drift"
_REQUEST_ID = "nf01047-replay-request-1"
_PREDECESSOR_ID = "nf01047-predecessor-1"
_TASK_ID = "TASK_NF01047"
_RUNNER = "claude_worker_nf01047"
_TOPIC = "replay_receipts"
_DIGEST = "b" * 64
_AUTHORIZATION = {
    "task_id": _TASK_ID,
    "actor": "codex",
    "predecessor_request_id": _PREDECESSOR_ID,
    "changed_path_hashes": {"out/result.json": _DIGEST},
    "next_claim_epoch": 2,
    "one_episode_binding": True,
}


def _preflight_card() -> dict[str, Any]:
    """The card the launch preflight read and minted the receipt over."""
    return {
        "task_id": _TASK_ID,
        "runner": _RUNNER,
        "topic": _TOPIC,
        "request_id": _REQUEST_ID,
        "claim_epoch": 1,
        "validation": [f"{sys.executable} -m compileall -q src"],
        "read_first": [],
        "allowed_writes": ["out/result.json"],
        "required_outputs": ["out/result.json"],
        "rework_predecessor": {
            "request_id": _PREDECESSOR_ID,
            "changed_path_hashes": {"out/result.json": _DIGEST},
        },
    }


def _committed_after_recover(preflight: dict[str, Any]) -> dict[str, Any]:
    """The card ``claim_start_exact`` commits: the recover's mutation landed."""
    committed = {k: v for k, v in preflight.items() if k != "request_id"}
    committed.update({
        "claim_epoch": 2,
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": _RUNNER,
        "launch_request_id": _REQUEST_ID,
        "rework_predecessor": {
            **preflight["rework_predecessor"],
            "validation_only_replay": True,
        },
    })
    return committed


class _FakeManager:
    """The ``ProcessManager`` surface ``_launch_validation_only_replay`` uses."""

    def __init__(self, repo: Path, process_dir: Path) -> None:
        self.repo = repo
        self.process_dir = process_dir
        self.events: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def _launch_reservation(self, _reservation: dict[str, Any]):
        yield

    def _validation_replay_predecessor_mcp_receipt(self, *_args: Any) -> None:
        return None

    def _terminal_authority_grant_path(self, request_id: str) -> Path:
        return self.process_dir / f"{request_id}.grant.json"

    def _terminal_authority_key(self) -> bytes:
        return b"t" * 32

    def _append_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    def _blocked(self, task_id, runner, topic, adapter_id, reason, **kwargs):
        return {
            "ok": False,
            "task_id": task_id,
            "blocked_reason": reason,
            "state": kwargs.get("state"),
        }


@pytest.fixture
def replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("4d" * 32))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "index").write_bytes(b"DIRC-nf01047")
    preflight = _preflight_card()
    authority = toolchain_authority.ToolchainAuthority(
        repo, capability_probe=lambda _repo, _card: ()
    )
    receipt = toolchain_authority.authority_receipt(authority.evaluate(preflight), preflight)
    preflight[toolchain_authority.RECEIPT_CARD_KEY] = receipt
    # ``_launch_isolated`` hands the replay the dependency-widened copy.
    launch_card = {**preflight, "immutable_inputs": ["dep/output.json"]}
    state = SimpleNamespace(committed=_committed_after_recover(preflight))

    workspace_path = tmp_path / "replay-worktree"
    workspace_path.mkdir()
    workspace = SimpleNamespace(
        request_id=_REQUEST_ID,
        repo=repo,
        path=workspace_path,
        home=tmp_path / "replay-home",
        allowed_writes=("out/result.json",),
        as_metadata=lambda: {"request_id": _REQUEST_ID, "path": str(workspace_path)},
    )
    failures: list[str] = []

    def _write_json(path: Path, payload: Any) -> None:
        Path(path).write_text(json.dumps(payload), encoding="utf-8")

    def _touch(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def _claim(*_a: Any, **_k: Any) -> dict[str, Any]:
        stdout = json.dumps(
            {k: v for k, v in state.committed.items() if k != toolchain_authority.RECEIPT_CARD_KEY}
        )
        return {"ok": True, "returncode": 0, "stdout": stdout, "stderr": ""}

    monkeypatch.setattr(process_launcher, "create_workspace", lambda *_a, **_k: workspace)
    monkeypatch.setattr(
        process_launcher._worker_workspace, "prepare_worker_tree", lambda *_a, **_k: None
    )
    monkeypatch.setattr(process_launcher, "build_residual_contract_manifest", lambda *_a, **_k: {})
    monkeypatch.setattr(process_launcher, "_path_manifest", lambda *_a, **_k: {})
    monkeypatch.setattr(process_launcher, "chmod_path", lambda *_a, **_k: None)
    monkeypatch.setattr(process_launcher, "_touch_0600", _touch)
    monkeypatch.setattr(process_launcher, "write_json_0600", _write_json)
    monkeypatch.setattr(process_launcher, "_write_terminal_authority_grant", lambda *_a, **_k: None)
    monkeypatch.setattr(process_launcher.task_engine, "claim_start_exact", _claim)
    monkeypatch.setattr(
        process_launcher,
        "_committed_claim_card",
        lambda claim, **_k: json.loads(claim["stdout"]),
    )
    monkeypatch.setattr(
        process_launcher,
        "_validation_only_replay_authorization",
        lambda _card, _task_id: {
            **_AUTHORIZATION,
            "next_claim_epoch": 2,
            "request_id": _REQUEST_ID,
            "repo": str(repo.resolve()),
        },
    )
    monkeypatch.setattr(
        process_launcher.task_engine,
        "mark_launch_failed",
        lambda *_a, reason, **_k: failures.append(reason),
    )
    monkeypatch.setattr(process_launcher.task_engine, "contention_deferral", lambda _c: {})
    monkeypatch.setattr(toolchain_authority, "finalize_validation_replay", lambda *_a: None)
    return SimpleNamespace(
        repo=repo,
        preflight=preflight,
        receipt=receipt,
        launch_card=launch_card,
        state=state,
        manager=_FakeManager(repo, tmp_path / "processes"),
        failures=failures,
    )


def _launch(replay: SimpleNamespace, **extra: Any) -> dict[str, Any]:
    return process_launcher.ProcessManager._launch_validation_only_replay(
        replay.manager,
        task_id=_TASK_ID,
        runner=_RUNNER,
        topic=_TOPIC,
        adapter_id="claude_cli",
        model=None,
        timeout_seconds=30,
        card=dict(replay.launch_card),
        authorization=dict(_AUTHORIZATION),
        request_id=_REQUEST_ID,
        preflight_card=dict(replay.preflight),
        **extra,
    )


def _metadata_path(replay: SimpleNamespace) -> Path:
    return replay.manager.process_dir / f"{_REQUEST_ID}.request.json"


def _claim_card(replay: SimpleNamespace) -> dict[str, Any]:
    return {**replay.state.committed, "request_id": _REQUEST_ID}


def test_reproduction_committed_card_no_longer_matches_the_minted_receipt(
    replay: SimpleNamespace,
) -> None:
    """The pre-fix launch check: the receipt verifies for its own card only."""
    assert toolchain_authority.verify_authority_receipt(
        replay.receipt, replay.repo, replay.preflight
    )
    with pytest.raises(ValueError) as caught:
        toolchain_authority.reverify_cache_identity_drift(
            replay.receipt, replay.repo, _claim_card(replay)
        )
    assert str(caught.value) == _WRAPPED


def test_unfixed_launch_path_refuses_the_first_replay_after_recover(
    replay: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduction: the pre-fix launch verified only against the claim card."""
    monkeypatch.setattr(
        toolchain_authority,
        "reverify_replay_launch_receipt",
        lambda receipt, repo, card, _minted=None: (
            toolchain_authority.reverify_cache_identity_drift(receipt, repo, card)
        ),
    )

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["state"] == "launch_failed"
    assert launched["blocked_reason"] == _WRAPPED
    assert replay.failures == [f"validation_only_replay_launch_failed:{_WRAPPED}"]
    assert not _metadata_path(replay).exists()


def test_first_replay_launch_after_recover_rebinds_and_launches(
    replay: SimpleNamespace,
) -> None:
    launched = _launch(replay)

    assert launched["ok"] is True, launched.get("blocked_reason")
    assert launched["provider_launched"] is False
    assert replay.failures == []
    metadata = json.loads(_metadata_path(replay).read_text(encoding="utf-8"))
    # The finalizer's own check passes on the metadata it will read.
    assert toolchain_authority.verify_authority_receipt(
        metadata[toolchain_authority.RECEIPT_CARD_KEY], replay.repo, metadata
    )
    fact = metadata[toolchain_authority.RECEIPT_REFRESH_FACT_KEY]
    assert fact["refreshed_code"] == _CARD_IDENTITY
    assert fact["previous_card_identity"] == replay.receipt["card_identity"]
    assert fact["card_identity"] != replay.receipt["card_identity"]


def test_rebound_receipt_verifies_for_the_committed_claim_card(
    replay: SimpleNamespace,
) -> None:
    claim = _claim_card(replay)
    rebound, fact = toolchain_authority.reverify_replay_launch_receipt(
        replay.receipt, replay.repo, claim, replay.preflight
    )

    assert rebound is not None
    assert toolchain_authority.verify_authority_receipt(rebound, replay.repo, claim)
    assert rebound["executables"] == replay.receipt["executables"]
    assert fact["refreshed_code"] == _CARD_IDENTITY


def test_unchanged_card_is_returned_without_a_rebind(replay: SimpleNamespace) -> None:
    receipt, fact = toolchain_authority.reverify_replay_launch_receipt(
        replay.receipt, replay.repo, replay.preflight, replay.preflight
    )
    assert receipt == replay.receipt
    assert fact == {}


def test_without_the_minting_card_the_drift_still_refuses(replay: SimpleNamespace) -> None:
    with pytest.raises(ValueError) as caught:
        toolchain_authority.reverify_replay_launch_receipt(
            replay.receipt, replay.repo, _claim_card(replay), None
        )
    assert str(caught.value) == _WRAPPED


def test_changed_validation_commands_still_refuse(replay: SimpleNamespace) -> None:
    replay.state.committed["validation"] = [f"{sys.executable} -m compileall -q tests"]

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["blocked_reason"] == _WRAPPED
    assert not _metadata_path(replay).exists()


def test_forged_receipt_still_refuses(replay: SimpleNamespace) -> None:
    replay.preflight[toolchain_authority.RECEIPT_CARD_KEY] = {
        **replay.receipt,
        "receipt_mac": "0" * 64,
    }
    replay.launch_card = {
        **replay.launch_card,
        toolchain_authority.RECEIPT_CARD_KEY: replay.preflight[
            toolchain_authority.RECEIPT_CARD_KEY
        ],
    }

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["blocked_reason"] == _CARD_IDENTITY
    assert not _metadata_path(replay).exists()


def test_executable_drift_still_refuses(
    replay: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        toolchain_authority.ToolchainAuthority,
        "_executable_identities_match",
        staticmethod(lambda _snapshot: False),
    )

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["blocked_reason"] == _EXEC
    assert not _metadata_path(replay).exists()


def _minted_under_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_value: str
) -> tuple[dict[str, object], dict[str, Any], Path]:
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("5e" * 32))
    monkeypatch.setenv("PATH", path_value)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "index").write_bytes(b"DIRC-nf01047-path")
    card = _preflight_card()
    authority = toolchain_authority.ToolchainAuthority(
        repo, capability_probe=lambda _repo, _card: ()
    )
    return toolchain_authority.authority_receipt(authority.evaluate(card), card), card, repo


def test_same_search_order_spelled_differently_still_verifies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = tmp_path / "toolbin"
    extra.mkdir()
    original = os.environ.get("PATH", "")
    receipt, card, repo = _minted_under_path(
        tmp_path, monkeypatch, original + os.pathsep + str(extra)
    )
    # Another process: trailing separator and a repeated directory.
    monkeypatch.setenv(
        "PATH",
        original + os.pathsep + str(extra) + os.sep + os.pathsep + str(extra),
    )

    assert toolchain_authority.verify_authority_receipt(receipt, repo, card)


def test_added_path_directory_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = tmp_path / "toolbin"
    extra.mkdir()
    original = os.environ.get("PATH", "")
    receipt, card, repo = _minted_under_path(tmp_path, monkeypatch, original)
    monkeypatch.setenv("PATH", str(extra) + os.pathsep + original)

    with pytest.raises(ValueError, match=_PATH):
        toolchain_authority.verify_authority_receipt(receipt, repo, card)


def test_reordered_path_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    original = os.environ.get("PATH", "")
    receipt, card, repo = _minted_under_path(
        tmp_path, monkeypatch, os.pathsep.join([str(first), str(second), original])
    )
    monkeypatch.setenv("PATH", os.pathsep.join([str(second), str(first), original]))

    with pytest.raises(ValueError, match=_PATH):
        toolchain_authority.verify_authority_receipt(receipt, repo, card)


@pytest.mark.parametrize(
    ("raw", "expected_len"),
    [
        (os.pathsep.join(["alpha", "beta", "alpha"]), 2),
        (os.pathsep.join(["alpha" + os.sep, "alpha"]), 1),
    ],
)
def test_normalized_path_entries_keep_order_and_drop_lexical_noise(
    raw: str, expected_len: int
) -> None:
    entries = toolchain_authority._normalized_path_entries(raw)
    assert len(entries) == expected_len
    assert entries[0] == os.path.normcase(os.path.normpath("alpha"))
