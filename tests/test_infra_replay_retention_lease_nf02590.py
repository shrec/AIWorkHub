"""NF-2026-02590: lease the replay predecessor against retention GC, and fall
back to the sealed rebuild or an ordinary relaunch when its workspace is gone.

The race: an infrastructure (or validation_only) reject queues the storage
janitor while ``server._automatic_validation_replay`` hashes the pinned
predecessor's retained bytes.  ``_gc_disposition`` collected that predecessor
as soon as its delta was sealed, so the replay read a half-deleted worktree
and refused ``validation_only_replay_candidate_invalid:read_failed``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from aiworkhub import (  # noqa: E402
    core,
    launch_replay_guard,
    process_launcher,
    server,
    task_store,
    worker_workspace,
    workspace_cleanup_retry,
)
from test_infra_reject_auto_replay_nf02189 import (  # noqa: E402,F401  (fixtures used by name)
    _REPLAY_REQUEST,
    _Manager,
    _card,
    _events,
    _reject,
    _retained_review,
    _row,
    manager,
    nf1112_coord,
)
from test_blocked_rework_recovery import _NF1112_PATH, _NF1112_REQUEST  # noqa: E402
from test_validation_replay_sealed_delta_nf01655 import (  # noqa: E402,F401  (fixture used by name)
    CANDIDATE,
    CANDIDATE_HASH,
    CLAIM_EPOCH,
    OUTPUT,
    PREDECESSOR,
    TASK_ID,
    _blocked_replay,
    _pin_delta,
    _predecessor,
    _seal_delta,
    _store_card,
    repo,
)

_GC = process_launcher.ProcessManager._gc_disposition
_LEASED = (False, "infra_replay_pending")
_SEALED = (True, "sealed_rework_delta")
_PROVIDER_RUN = {"ok": True, "request_id": _REPLAY_REQUEST, "provider_launched": True}


def _infra_rejection(to: str, **overrides: Any) -> dict[str, Any]:
    return {
        "to": to,
        "failure_category": "validation_environment",
        "request_id": PREDECESSOR,
        **overrides,
    }


def _grant(predecessor_request_id: str) -> dict[str, Any]:
    return {
        "task_id": TASK_ID,
        "one_episode_binding": True,
        "predecessor_request_id": predecessor_request_id,
    }


def _status(status: str) -> dict[str, Any]:
    return {"status": status, "worker_status": status}


@pytest.fixture
def sealed_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, dict[str, Any]]:
    """A pinned predecessor whose rework delta is sealed and authenticated.

    The lease is decided before any worktree is read, so no git worktree is
    provisioned: the predecessor only records where it would be.
    """
    monkeypatch.delenv(worker_workspace.RUNTIME_ROOT_ENV, raising=False)
    root = (tmp_path / "sealed").resolve()
    root.mkdir()
    predecessor: dict[str, Any] = {
        "schema_id": "aiworkhub.rework_predecessor.v1",
        "request_id": PREDECESSOR,
        "task_id": TASK_ID,
        "claim_epoch": CLAIM_EPOCH,
        "workspace": {
            "request_id": PREDECESSOR,
            "repo": str(root),
            "path": str(tmp_path / "worktrees" / PREDECESSOR / "worktree"),
        },
        "changed_path_hashes": {OUTPUT: CANDIDATE_HASH},
    }
    _pin_delta(predecessor, _seal_delta(root, {OUTPUT: CANDIDATE}))
    assert worker_workspace.has_verified_rework_delta(predecessor, authority_repo=root)
    # Today's disposition for the same predecessor with no replay pending.
    assert _GC({**_status("blocked"), "rework_predecessor": predecessor}, PREDECESSOR,
               repo=root) == _SEALED
    return root, predecessor


# --- FIX 1: the retention lease -------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({**_status("blocked"), "rejection_disposition": _infra_rejection("blocked")},
                     id="blocked_validation_environment"),
        pytest.param({**_status("pending"), "rejection_disposition": _infra_rejection(
            "pending", failure_category="base_drift")}, id="pending_base_drift"),
        pytest.param({**_status("blocked"), "rejection_disposition": _infra_rejection(
            "blocked", failure_category="provider_runtime", validation_only=True)},
                     id="blocked_validation_only"),
        pytest.param({**_status("pending"), "validation_only_replay_authorization": _grant(
            PREDECESSOR)}, id="pending_grant"),
        pytest.param({**_status("processing"), "validation_only_replay_authorization": _grant(
            PREDECESSOR)}, id="processing_grant"),
    ],
)
def test_a_pending_replay_leases_its_sealed_predecessor(
    sealed_predecessor: tuple[Path, dict[str, Any]], fields: dict[str, Any]
) -> None:
    root, predecessor = sealed_predecessor
    card = {**fields, "rework_predecessor": predecessor}

    assert _GC(card, PREDECESSOR, repo=root) == _LEASED


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param(_status("blocked"), id="no_rejection"),
        pytest.param({**_status("blocked"), "rejection_disposition": _infra_rejection(
            "blocked", failure_category="provider_runtime")}, id="non_infra_category"),
        pytest.param({**_status("blocked"), "rejection_disposition": _infra_rejection(
            "blocked", request_id="f" * 32)}, id="rejection_names_another_request"),
        pytest.param({**_status("review"), "rejection_disposition": _infra_rejection("review")},
                     id="review"),
        pytest.param({**_status("finished"), "rejection_disposition": _infra_rejection(
            "finished")}, id="finished"),
        pytest.param({**_status("archived"), "rejection_disposition": _infra_rejection(
            "archived")}, id="archived"),
        pytest.param({**_status("processing"), "validation_only_replay_authorization": _grant(
            "f" * 32)}, id="grant_names_another_request"),
        pytest.param({**_status("blocked"), "validation_only_replay_authorization": _grant(
            PREDECESSOR)}, id="grant_on_a_blocked_card"),
    ],
)
def test_without_a_pending_replay_the_sealed_predecessor_is_still_collected(
    sealed_predecessor: tuple[Path, dict[str, Any]], fields: dict[str, Any]
) -> None:
    root, predecessor = sealed_predecessor

    assert _GC({**fields, "rework_predecessor": predecessor}, PREDECESSOR, repo=root) == _SEALED


# --- FIX 2: the fallback when the workspace is gone -----------------------------


def _spy_recoveries(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    recover = core.recover_blocked_rework

    def spying(task_id: str, **kwargs: Any) -> dict[str, Any]:
        result = recover(task_id, **kwargs)
        calls.append({**kwargs, "result_ok": result.get("ok")})
        return result

    monkeypatch.setattr(core, "recover_blocked_rework", spying)
    return calls


def _candidate(repo: Path) -> Path:
    return (
        repo / ".aiworkhub" / "runtime" / "worktrees" / _NF1112_REQUEST / "worktree"
    ).joinpath(*_NF1112_PATH.split("/"))


def _assert_relaunched(
    repo: Path, task_id: str, manager: _Manager, replay: dict[str, Any], refusal: str
) -> None:
    assert replay["attempted"] is True
    assert replay["succeeded"] is True
    assert replay["reason"].startswith("ordinary_relaunch_after_missing_workspace:")
    assert refusal in replay["reason"]
    assert replay["request_id"] == _REPLAY_REQUEST
    assert manager.launch_calls == [{"task_id": task_id}]
    card = _card(repo, task_id)
    assert _row(repo, task_id)["status"] == "pending"
    assert card["rework_predecessor"]["request_id"] == _NF1112_REQUEST
    assert "validation_only_replay_authorization" not in card


@pytest.mark.parametrize("to", ["blocked", "pending"])
def test_a_missing_candidate_falls_back_to_an_ordinary_relaunch(
    nf1112_coord: Path, manager: _Manager, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    task_id = f"NF02590_MISSING_CANDIDATE_{to}".upper()
    _retained_review(nf1112_coord, task_id)
    candidate = _candidate(nf1112_coord)
    candidate.unlink()
    assert candidate.parent.is_dir()  # the request directory is still present
    manager.on_launch = lambda **_kwargs: dict(_PROVIDER_RUN)
    calls = _spy_recoveries(monkeypatch)

    reply = _reject(task_id, to=to, failure_category="validation_environment")

    refusal = f"validation_only_replay_candidate_invalid:absent_expected_present:{_NF1112_PATH}"
    _assert_relaunched(nf1112_coord, task_id, manager, reply["automatic_validation_replay"],
                       refusal)
    replays = [call for call in calls if call.get("validation_only_replay") is True]
    ordinary = [call for call in calls if not call.get("validation_only_replay")]
    assert len(replays) == 2  # the first refusal and the one fresh-preimage retry
    assert all(call["result_ok"] is False for call in replays)
    if to == "blocked":
        (recovered,) = ordinary
        assert recovered["result_ok"] is True
        assert f"; validation_only_replay_workspace_missing:{refusal}" in (
            recovered["feedback_reason"]
        )
        (event,) = _events(nf1112_coord, task_id, "blocked_rework_recovery")
        assert event["transition"] == "blocked->pending"
        assert not event.get("validation_only_replay")
    else:
        assert ordinary == []
        assert _events(nf1112_coord, task_id, "blocked_rework_recovery") == []


@pytest.mark.parametrize("to", ["blocked", "pending"])
def test_a_collected_workspace_without_a_rebuild_falls_back_to_an_ordinary_relaunch(
    nf1112_coord: Path, manager: _Manager, to: str
) -> None:
    """The whole request directory is gone and this fixture's delta cannot be
    rebuilt, so the refusal is ``workspace_invalid`` on a path that is no
    longer a directory."""
    task_id = f"NF02590_COLLECTED_{to}".upper()
    _retained_review(nf1112_coord, task_id)
    request_dir = _candidate(nf1112_coord).parents[len(_NF1112_PATH.split("/"))]
    assert request_dir.name == _NF1112_REQUEST
    for path in sorted(request_dir.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    request_dir.rmdir()
    manager.on_launch = lambda **_kwargs: dict(_PROVIDER_RUN)

    reply = _reject(task_id, to=to, failure_category="validation_environment")

    _assert_relaunched(nf1112_coord, task_id, manager, reply["automatic_validation_replay"],
                       "validation_only_replay_workspace_invalid")


@pytest.mark.parametrize("to", ["blocked", "pending"])
def test_a_tampered_candidate_keeps_the_fail_closed_reply(
    nf1112_coord: Path, manager: _Manager, monkeypatch: pytest.MonkeyPatch, to: str
) -> None:
    task_id = f"NF02590_TAMPERED_{to}".upper()
    _retained_review(nf1112_coord, task_id)
    _candidate(nf1112_coord).write_bytes(b"tampered\n")
    calls = _spy_recoveries(monkeypatch)

    reply = _reject(task_id, to=to, failure_category="validation_environment")

    replay = reply["automatic_validation_replay"]
    assert replay["succeeded"] is False
    assert replay["request_id"] is None
    assert replay["reason"].startswith("recovery_refused:")
    assert "hash_mismatch" in replay["reason"]
    assert len(calls) == 1  # no retry, no ordinary recovery
    assert manager.launch_calls == []
    assert _row(nf1112_coord, task_id)["status"] == to


def test_ordinary_relaunch_refused_leaves_the_card_where_it_is(
    nf1112_coord: Path, manager: _Manager
) -> None:
    task_id = "NF02590_RELAUNCH_REFUSED"
    _retained_review(nf1112_coord, task_id)
    _candidate(nf1112_coord).unlink()
    manager.on_launch = lambda **_kwargs: {"ok": False, "blocked_reason": "launch_disabled"}

    reply = _reject(task_id, to="pending", failure_category="validation_environment")

    replay = reply["automatic_validation_replay"]
    assert replay["succeeded"] is False
    assert replay["reason"] == "ordinary_relaunch_refused:launch_refused:launch_disabled"
    assert manager.launch_calls == [{"task_id": task_id}]
    assert _row(nf1112_coord, task_id)["status"] == "pending"
    assert _card(nf1112_coord, task_id)["rework_predecessor"]["request_id"] == _NF1112_REQUEST


# --- the sealed rebuild when the janitor already finished -----------------------


@pytest.fixture
def coordinator_repo(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, _Manager]:
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo))
    monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
    monkeypatch.setenv(process_launcher.PROCESS_LOG_ENV, str(tmp_path / "processes.jsonl"))
    monkeypatch.setenv(process_launcher.PROCESS_DIR_ENV, str(tmp_path / "processes"))
    token = tmp_path / "coordinator.token"
    fd = os.open(token, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write("coord-token\n")
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN_FILE", str(token))
    monkeypatch.setenv("BITNN_TASKCTL_COORDINATOR_TOKEN", "coord-token")
    fake = _Manager()
    monkeypatch.setattr(process_launcher, "default_manager", lambda: fake)
    return repo, fake


def _infra_rejected_blocked(repo: Path, predecessor: dict[str, Any]) -> dict[str, Any]:
    _blocked_replay(repo, predecessor)
    card = task_store.get_task(repo, TASK_ID)
    assert card is not None
    card["rejection_disposition"] = _infra_rejection("blocked")
    _store_card(repo, card)
    stored = task_store.get_task(repo, TASK_ID)
    assert stored is not None
    return stored


def _assert_replay_started(repo: Path, fake: _Manager, replay: dict[str, Any]) -> None:
    assert replay == {
        "attempted": True,
        "succeeded": True,
        "reason": "validation_only_replay_started:validation_environment",
        "request_id": _REPLAY_REQUEST,
    }
    assert fake.launch_calls == [{"task_id": TASK_ID}]
    card = task_store.get_task(repo, TASK_ID)
    assert card is not None and card["status"] == "pending"
    grant = launch_replay_guard.validation_only_replay_authorization(card, TASK_ID)
    assert grant is not None and grant["predecessor_request_id"] == PREDECESSOR


def test_a_collected_request_directory_replays_through_the_sealed_rebuild(
    coordinator_repo: tuple[Path, _Manager],
) -> None:
    repo, fake = coordinator_repo
    predecessor = _predecessor(repo)  # retention already collected it
    card = _infra_rejected_blocked(repo, predecessor)

    replay = server._automatic_validation_replay(TASK_ID, "validation_environment", card)

    _assert_replay_started(repo, fake, replay)


def test_the_retry_picks_up_the_rebuild_once_the_janitor_finished(
    coordinator_repo: tuple[Path, _Manager], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, fake = coordinator_repo
    predecessor = _predecessor(repo, collected=False)
    card = _infra_rejected_blocked(repo, predecessor)
    workspace = predecessor["workspace"]
    worktree = Path(workspace["path"])
    calls: list[str] = []
    recover = core.recover_blocked_rework

    original_os_open = os.open

    def mid_delete_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        # The janitor is mid-delete: the candidate can no longer be read.
        if os.fspath(path).replace("\\", "/").endswith(f"/{PREDECESSOR}/worktree/{OUTPUT}"):
            raise OSError("candidate removed by the storage janitor")
        return original_os_open(path, flags, *args, **kwargs)

    def racing_janitor(task_id: str, **kwargs: Any) -> dict[str, Any]:
        if not calls:
            with monkeypatch.context() as janitor:
                janitor.setattr(task_store.os, "open", mid_delete_open)
                result = recover(task_id, **kwargs)
        else:
            result = recover(task_id, **kwargs)
        calls.append(str(result.get("stderr") or "ok"))
        if len(calls) == 1:
            # ... and then finishes, removing the whole request directory.  It
            # passed its live-candidate hold before the reject named the
            # predecessor, so the hold no longer stops it.
            with monkeypatch.context() as finished:
                finished.setattr(workspace_cleanup_retry, "live_candidate_hold", lambda *_a: "")
                worker_workspace.cleanup_workspace(repo, worktree, Path(workspace["home"]))
            assert not worktree.exists()
        return result

    monkeypatch.setattr(core, "recover_blocked_rework", racing_janitor)

    replay = server._automatic_validation_replay(TASK_ID, "validation_environment", card)

    assert len(calls) == 2
    assert (
        f"validation_only_replay_candidate_invalid:read_failed:OSError:errno=None:{OUTPUT}"
        in calls[0]
    )
    _assert_replay_started(repo, fake, replay)
