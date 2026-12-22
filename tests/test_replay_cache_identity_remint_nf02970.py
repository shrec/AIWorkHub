"""NF-2026-02970: a validation-only replay re-mints a cache_identity-only drift.

``cache_identity`` folds in the canonical ``.git/index`` mtime/size, which
parallel accepts move between ``task_reject_review validation_only=true`` and
the provider-free replay launch. The launch used the plain
``verify_authority_receipt`` and so ended ``launch_failed`` with
``receipt_cache_identity_mismatch`` although nothing the receipt attests had
changed. It now routes through ``reverify_cache_identity_drift`` (as the first
finalization does, NF-2026-02546): only a cache_identity-only drift is
re-minted and recorded; tamper codes and executable drift still refuse.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import process_launcher, toolchain_authority  # noqa: E402

_CACHE = toolchain_authority.RECEIPT_CACHE_IDENTITY_DRIFT_CODE
_EXEC = "validation_toolchain_authority_executable_identity_drift"
_REQUEST_ID = "nf02970-replay-request-1"
_PREDECESSOR_ID = "nf02970-predecessor-1"
_TASK_ID = "TASK_NF02970"
_RUNNER = "claude_worker_nf02970"
_TOPIC = "validation_replay"
_DIGEST = "a" * 64
_AUTHORIZATION = {
    "task_id": _TASK_ID,
    "actor": "codex",
    "predecessor_request_id": _PREDECESSOR_ID,
    "changed_path_hashes": {"out/result.json": _DIGEST},
    "next_claim_epoch": 2,
    "one_episode_binding": True,
}


def _claim_card() -> dict[str, Any]:
    return {
        "task_id": _TASK_ID,
        "runner": _RUNNER,
        "topic": _TOPIC,
        "request_id": _REQUEST_ID,
        "claim_epoch": 2,
        "validation": [f"{sys.executable} -m compileall -q src"],
        "read_first": [],
        "allowed_writes": ["out/result.json"],
        "required_outputs": ["out/result.json"],
        "rework_predecessor": {
            "request_id": _PREDECESSOR_ID,
            "changed_path_hashes": {"out/result.json": _DIGEST},
        },
    }


def _touch_canonical_index(repo: Path) -> None:
    """A parallel accept rewrote the canonical index (size change, no utime)."""
    with (repo / ".git" / "index").open("ab") as handle:
        handle.write(b"-accepted-elsewhere")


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
    monkeypatch.setenv("AIWORKHUB_TOOLCHAIN_AUTHORITY_HMAC_KEY", "hex:" + ("7a" * 32))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "index").write_bytes(b"DIRC-before")
    card = _claim_card()
    authority = toolchain_authority.ToolchainAuthority(
        repo, capability_probe=lambda _repo, _card: ()
    )
    receipt = toolchain_authority.authority_receipt(authority.evaluate(card), card)
    launch_card = {**card, toolchain_authority.RECEIPT_CARD_KEY: receipt}

    committed = {k: v for k, v in card.items() if k != "request_id"}
    committed.update({
        "status": "processing",
        "worker_status": "claimed",
        "claimed_by": _RUNNER,
        "launch_request_id": _REQUEST_ID,
    })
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
    monkeypatch.setattr(
        process_launcher.task_engine,
        "claim_start_exact",
        lambda *_a, **_k: {"ok": True, "returncode": 0, "stdout": json.dumps(committed), "stderr": ""},
    )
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
    manager = _FakeManager(repo, tmp_path / "processes")
    return SimpleNamespace(
        repo=repo,
        card=card,
        receipt=receipt,
        launch_card=launch_card,
        manager=manager,
        failures=failures,
    )


def _launch(replay: SimpleNamespace) -> dict[str, Any]:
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
    )


def _metadata(replay: SimpleNamespace) -> dict[str, Any]:
    path = replay.manager.process_dir / f"{_REQUEST_ID}.request.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_unfixed_launch_check_refuses_after_index_moved(
    replay: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduction: the plain verification the launch used refuses the drift."""
    _touch_canonical_index(replay.repo)
    with pytest.raises(ValueError, match=_CACHE):
        toolchain_authority.verify_authority_receipt(replay.receipt, replay.repo, replay.card)

    # The unfixed launch path: plain verification, no re-mint.
    monkeypatch.setattr(
        toolchain_authority,
        "reverify_cache_identity_drift",
        lambda receipt, repo, card: (
            toolchain_authority.verify_authority_receipt(receipt, repo, card),
            {},
        ),
    )
    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["state"] == "launch_failed"
    assert launched["blocked_reason"] == _CACHE
    assert replay.failures == [f"validation_only_replay_launch_failed:{_CACHE}"]


def test_cache_identity_only_drift_launches_and_records_remint(
    replay: SimpleNamespace,
) -> None:
    _touch_canonical_index(replay.repo)
    with pytest.raises(ValueError, match=_CACHE):
        toolchain_authority.verify_authority_receipt(replay.receipt, replay.repo, replay.card)

    launched = _launch(replay)

    assert launched["ok"] is True, launched.get("blocked_reason")
    assert launched["execution_mode"] == "validation_only_replay"
    assert launched["provider_launched"] is False
    assert replay.failures == []
    metadata = _metadata(replay)
    fresh = metadata[toolchain_authority.RECEIPT_CARD_KEY]
    assert toolchain_authority.verify_authority_receipt(fresh, replay.repo, metadata)
    assert fresh["executables"] == replay.receipt["executables"]
    fact = metadata[toolchain_authority.RECEIPT_REFRESH_FACT_KEY]
    assert fact["refreshed_code"] == _CACHE
    assert fact["previous_cache_identity"] == replay.receipt["cache_identity"]
    assert fact["cache_identity"] != fact["previous_cache_identity"]


def test_clean_receipt_launches_without_refresh_fact(replay: SimpleNamespace) -> None:
    launched = _launch(replay)

    assert launched["ok"] is True, launched.get("blocked_reason")
    metadata = _metadata(replay)
    assert toolchain_authority.RECEIPT_REFRESH_FACT_KEY not in metadata
    assert toolchain_authority.verify_authority_receipt(
        metadata[toolchain_authority.RECEIPT_CARD_KEY], replay.repo, metadata
    )


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        (
            toolchain_authority._RECEIPT_MAC_KEY,
            "0" * 64,
            "validation_toolchain_authority_receipt_mac_mismatch",
        ),
        (
            "request_id",
            "forged-request",
            "validation_toolchain_authority_receipt_request_id_mismatch",
        ),
    ],
)
def test_tampered_receipt_still_refuses_with_original_code(
    replay: SimpleNamespace, field: str, value: str, code: str
) -> None:
    _touch_canonical_index(replay.repo)
    replay.launch_card[toolchain_authority.RECEIPT_CARD_KEY] = {
        **replay.receipt,
        field: value,
    }

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["state"] == "launch_failed"
    assert launched["blocked_reason"] == code
    assert not (replay.manager.process_dir / f"{_REQUEST_ID}.request.json").exists()


def test_executable_drift_still_refuses_after_index_moved(
    replay: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch_canonical_index(replay.repo)
    monkeypatch.setattr(
        toolchain_authority.ToolchainAuthority,
        "_executable_identities_match",
        lambda self, snapshot: False,
    )

    launched = _launch(replay)

    assert launched["ok"] is False
    assert launched["state"] == "launch_failed"
    assert launched["blocked_reason"] == _EXEC
    assert replay.failures == [f"validation_only_replay_launch_failed:{_EXEC}"]


def test_refresh_fact_key_is_the_finalization_key() -> None:
    """One key for the re-mint fact at launch and at first finalization."""
    assert toolchain_authority.RECEIPT_REFRESH_FACT_KEY == "toolchain_authority_receipt_refresh"
