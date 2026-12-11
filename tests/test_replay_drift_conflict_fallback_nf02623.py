"""NF-2026-02623: a replay whose rebase conflicts with canonical falls back to a provider rework.

Measured: a pending card holding a validation-only replay grant always launched
through the replay lane, whose base-drift rebase has no worker to show a notice
to, so a regular-file content conflict was a ``blocked`` refusal with
``provider_launched`` false and the card stayed pending forever.  Now that
content conflict (and only that one) drops the grant, audited as
``replay_base_conflict:<paths>``, and the SAME launch call runs the ordinary
provider rework, whose rebase writes the NF-2026-02165 notice.  Fixtures are
those of the NF-2026-02165 (git drift) and NF-2026-02189 (task store) suites.
"""
from __future__ import annotations

import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aiworkhub import process_launcher, worker_workspace
from aiworkhub.process_launcher_launch_isolated import launch_isolated
from test_infra_reject_auto_replay_nf02189 import (  # noqa: F401  (fixtures are used by name)
    _RUNNER,
    _TOPIC,
    _card,
    _connect,
    _events,
    _patch_card,
    _retained_review,
    _row,
    nf1112_coord,
)
from test_rework_base_drift_conflict_nf02165 import (  # noqa: F401  (fixtures are used by name)
    OTHER,
    RESULT,
    _bytes,
    _notice,
    _seed,
    repo,
)

_GRANT = {"task_id": "NF02623", "request_id": "e" * 32, "one_episode_binding": True}
_CONFLICT_RECEIPT = {
    "ok": False,
    "state": "replay_base_conflict",
    "replay_base_conflict_paths": [RESULT],
    "provider_launched": False,
}
_PROVIDER_RECEIPT = {"ok": True, "state": "running", "provider_launched": True}


@pytest.fixture
def launch_seams(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_launcher, "launch_gates_open", lambda: True)
    monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *_a: None)
    monkeypatch.setattr(
        process_launcher,
        "_validation_only_replay_authorization",
        lambda card, _task_id: card.get("validation_only_replay_authorization"),
    )


def _pending_with_grant(coord: Path, task_id: str, *, status: str = "pending") -> None:
    """A retained review card turned into the pending card a replay grant rides on."""
    _retained_review(coord, task_id)
    _patch_card(coord, task_id, validation_only_replay_authorization=dict(_GRANT))
    conn = _connect(coord)
    try:
        conn.execute(
            "UPDATE tasks SET status=?, worker_status='unclaimed', claimed_by=NULL "
            "WHERE task_id=?",
            (status, task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _manager(coord: Path, replay: Any, provider: Any) -> SimpleNamespace:
    return SimpleNamespace(
        repo=coord,
        _preflight_card=lambda task_id, *_a, **_k: _card(coord, task_id),
        _with_dependency_inputs=lambda card: card,
        _launch_validation_only_replay=replay,
        _launch_isolated=provider,
        _blocked=lambda _t, _r, _p, _a, reason, **_k: {
            "ok": False,
            "state": "blocked",
            "blocked_reason": reason,
        },
    )


def _launch(manager: SimpleNamespace, task_id: str) -> dict[str, Any]:
    return launch_isolated(
        manager,
        task_id=task_id,
        runner=_RUNNER,
        topic=_TOPIC,
        adapter_id="claude_cli",
        model=None,
        owner_prompt="",
        timeout_seconds=600,
    )


def test_reproduction_conflicting_replay_launches_a_provider_rework(
    nf1112_coord: Path, launch_seams: None
) -> None:
    task_id = "NF02623_REPRODUCTION"
    _pending_with_grant(nf1112_coord, task_id)
    provider_calls: list[dict[str, Any]] = []

    def provider(**kwargs: Any) -> dict[str, Any]:
        # The provider launch sees the card WITHOUT the grant, so the notice path is on.
        assert "validation_only_replay_authorization" not in _card(nf1112_coord, task_id)
        provider_calls.append(kwargs)
        return dict(_PROVIDER_RECEIPT)

    manager = _manager(nf1112_coord, lambda **_k: dict(_CONFLICT_RECEIPT), provider)

    receipt = _launch(manager, task_id)

    assert len(provider_calls) == 1
    assert receipt["provider_launched"] is True
    assert receipt["replay_fallback"] == "provider_rework"
    assert receipt["replay_base_conflict_paths"] == [RESULT]
    assert receipt["replay_grant_dropped"] == f"replay_base_conflict:{RESULT}"
    assert "validation_only_replay_authorization" not in _card(nf1112_coord, task_id)
    assert _row(nf1112_coord, task_id)["status"] == "pending"
    (audit,) = _events(nf1112_coord, task_id, "replay_base_conflict")
    assert audit["reason"] == f"replay_base_conflict:{RESULT}"
    assert audit["consumed_authorization"] == _GRANT


def test_a_clean_replay_stays_validation_only(
    nf1112_coord: Path, launch_seams: None
) -> None:
    task_id = "NF02623_CLEAN"
    _pending_with_grant(nf1112_coord, task_id)
    started = {"ok": True, "execution_mode": "validation_only_replay", "provider_launched": False}
    manager = _manager(
        nf1112_coord,
        lambda **_k: dict(started),
        lambda **_k: pytest.fail("a clean replay must not launch a provider"),
    )

    assert _launch(manager, task_id) == started
    assert _card(nf1112_coord, task_id)["validation_only_replay_authorization"] == _GRANT
    assert _events(nf1112_coord, task_id, "replay_base_conflict") == []


def test_a_non_conflict_refusal_keeps_the_grant_and_fails_closed(
    nf1112_coord: Path, launch_seams: None
) -> None:
    task_id = "NF02623_REFUSED"
    _pending_with_grant(nf1112_coord, task_id)
    refused = {"ok": False, "state": "blocked", "blocked_reason": "rework_base_drift:a/b"}
    manager = _manager(
        nf1112_coord,
        lambda **_k: dict(refused),
        lambda **_k: pytest.fail("a hard refusal must not fall back to a provider"),
    )

    assert _launch(manager, task_id) == refused
    assert _card(nf1112_coord, task_id)["validation_only_replay_authorization"] == _GRANT
    assert _events(nf1112_coord, task_id, "replay_base_conflict") == []


def test_a_grant_drop_the_store_refuses_fails_closed_without_a_provider(
    nf1112_coord: Path, launch_seams: None
) -> None:
    task_id = "NF02623_DROP_REFUSED"
    _pending_with_grant(nf1112_coord, task_id, status="blocked")
    manager = _manager(
        nf1112_coord,
        lambda **_k: dict(_CONFLICT_RECEIPT),
        lambda **_k: pytest.fail("no provider launch after a refused grant drop"),
    )

    receipt = _launch(manager, task_id)

    assert receipt["state"] == "blocked"
    assert receipt["blocked_reason"] == "replay_base_conflict_card_not_pending"
    assert _card(nf1112_coord, task_id)["validation_only_replay_authorization"] == _GRANT
    assert _events(nf1112_coord, task_id, "replay_base_conflict") == []


def _replay_stub(tmp_path: Path, repo_path: Path, blocked: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        repo=repo_path,
        process_dir=tmp_path / "process",
        _validation_replay_predecessor_mcp_receipt=lambda *_a: None,
        _launch_reservation=lambda _payload: contextlib.nullcontext(),
        _blocked=lambda _t, _r, _p, _a, reason, **_k: blocked.append(reason)
        or {"ok": False, "state": "blocked", "blocked_reason": reason},
    )


def _capture_rework_card(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    real = worker_workspace.create_workspace

    def spy(repo_path: Path, request_id: str, card: dict[str, Any], *args: Any) -> Any:
        if "rework_predecessor" in card:
            cards.append(dict(card))
        return real(repo_path, request_id, card, *args)

    monkeypatch.setattr(worker_workspace, "create_workspace", spy)
    return cards


def _replay(stub: SimpleNamespace, card: dict[str, Any]) -> dict[str, Any]:
    return process_launcher.ProcessManager._launch_validation_only_replay(
        stub,
        task_id="NF02623",
        runner=_RUNNER,
        topic=_TOPIC,
        adapter_id="claude_cli",
        model=None,
        timeout_seconds=600,
        card={**card, "validation_only_replay_authorization": dict(_GRANT)},
        authorization=dict(_GRANT),
        request_id="a" * 32,
    )


def test_a_real_content_conflict_hands_the_launch_back_with_its_paths(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = _capture_rework_card(monkeypatch)
    candidates = {RESULT: _bytes(line1="predecessor-1\n"), OTHER: _bytes(line1="predecessor-1\n")}
    canonical = {RESULT: _bytes(line1="canonical-1\n"), OTHER: _bytes(line8="canonical-8\n")}
    # The provider rework of this very card (no grant) shows the worker the notice.
    successor = _seed(repo, tmp_path, candidates, canonical, sealed=True)
    try:
        assert _notice(successor)["paths"] == [RESULT]
    finally:
        worker_workspace.cleanup_workspace(repo, successor.path, successor.home)
    blocked: list[str] = []

    receipt = _replay(_replay_stub(tmp_path, repo, blocked), cards[-1])

    assert receipt["state"] == "replay_base_conflict"
    assert receipt["replay_base_conflict_paths"] == [RESULT]
    assert receipt["provider_launched"] is False
    assert blocked == []


def test_a_real_symlink_drift_still_fails_closed(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards = _capture_rework_card(monkeypatch)
    with pytest.raises(worker_workspace.WorkspaceError):
        _seed(
            repo,
            tmp_path,
            {RESULT: _bytes(line1="predecessor-1\n")},
            {RESULT: b"line-1\n"},
            sealed=True,
            canonical_mode="120000",
        )
    blocked: list[str] = []

    receipt = _replay(_replay_stub(tmp_path, repo, blocked), cards[-1])

    assert receipt["state"] == "blocked"
    assert "replay_base_conflict_paths" not in receipt
    assert blocked == [f"rework_base_drift:{RESULT}"]
