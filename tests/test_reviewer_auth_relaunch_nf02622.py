"""NF-2026-02622: a transient Claude OAuth refresh failure no longer strands a card.

Measured: a reviewer launch failed four times with "OAuth session expired and
could not be refreshed" while a host ``claude -p`` probe a minute later
succeeded, and the same-id reviewer relaunch was refused
(``card_scoped_claim_start_ineligible:blocked``).  Three behaviours are pinned:

1. a host probe that is not launchable is re-probed within a bounded budget
   before ``host_auth_not_launchable`` is recorded, then the launch retries once;
2. concurrent refreshes take turns on one lock file under the repository's
   ``.aiworkhub/runtime`` (never outside it);
3. a reviewer card that ended ``launch_failed`` with an auth classification is
   requeued under the SAME card id; every other blocked card stays refused.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    claude_auth,
    core,
    platform_io,
    process_launcher,
    reviewer_launch_refusal,
    worker_workspace,
)

_SECRET = "sk-ant-oat01-SECRET-DO-NOT-LOG"
_NOT_LAUNCHABLE = {
    "ok": False,
    "authenticated": False,
    "launchable": False,
    "status": "authentication_required",
    "blocker_reason": "claude_authentication_required",
}
_LAUNCHABLE = {
    "ok": True,
    "authenticated": True,
    "launchable": True,
    "status": "ready",
    "blocker_reason": "",
}
_AUTH_REASON = claude_auth.RUNTIME_AUTH_FAILURE_REASON
_RUNNER = "claude_opus-5"
_REVIEWER = "quality-review-NF-2026-02622-r1"


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A throwaway repository: every lock file stays inside it."""
    root = tmp_path / "repo"
    (root / ".aiworkhub").mkdir(parents=True)
    (root / ".aiworkhub" / "project.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(root))
    monkeypatch.setenv(
        "AIWORKHUB_CLAUDE_AUTH_STATE_FILE", str(tmp_path / "claude_auth_failure.json")
    )
    monkeypatch.setattr(claude_auth, "_runtime_failures", {})
    monkeypatch.setattr(claude_auth, "_cache", {})
    return root


def _probes(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]) -> list[str]:
    seen: list[str] = []

    def probe(path: str, timeouts: Any = None) -> dict[str, Any]:
        seen.append(path)
        return dict(answers[min(len(seen), len(answers)) - 1])

    monkeypatch.setattr(claude_auth, "_probe_auth_status", probe)
    return seen


def _refresh(**kwargs: Any) -> dict[str, Any]:
    return claude_auth.refresh_subscription_session_for_retry(sys.executable, **kwargs)


# ── (1) bounded re-probe ────────────────────────────────────────────────────


def test_not_launchable_then_launchable_reprobe_is_a_launch_not_a_skip(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_NOT_LAUNCHABLE, _LAUNCHABLE])
    sleeps: list[float] = []
    result = _refresh(sleep=sleeps.append)
    assert result["launchable"] is True
    assert result["probe_attempts"] == 2 and len(seen) == 2
    assert sleeps == [claude_auth.REFRESH_REPROBE_BACKOFF_SECONDS[0]]


def test_every_probe_failing_is_bounded_and_names_the_last_cause(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_NOT_LAUNCHABLE])
    sleeps: list[float] = []
    result = _refresh(sleep=sleeps.append)
    assert result["launchable"] is False
    assert len(seen) == claude_auth.REFRESH_REPROBE_MAX_PROBES == 3
    assert sum(sleeps) <= claude_auth.REFRESH_REPROBE_DEADLINE_SECONDS
    assert (
        claude_auth.host_not_launchable_skip_reason(result)
        == "host_auth_not_launchable:claude_authentication_required"
    )


def test_reprobe_stops_when_the_next_wait_would_pass_the_deadline(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_NOT_LAUNCHABLE])
    readings = iter([0.0])

    def slow_clock() -> float:  # the start reads 0 s; every later reading is 58 s
        return next(readings, 58.0)

    sleeps: list[float] = []
    result = _refresh(sleep=sleeps.append, clock=slow_clock)
    assert result["launchable"] is False
    assert len(seen) == 1 and sleeps == []


def test_a_launchable_first_probe_never_sleeps(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_LAUNCHABLE])
    sleeps: list[float] = []
    assert _refresh(sleep=sleeps.append)["launchable"] is True
    assert len(seen) == 1 and sleeps == []


def test_default_sleep_is_resolved_at_call_time(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    _probes(monkeypatch, [_NOT_LAUNCHABLE, _LAUNCHABLE])
    slept: list[float] = []
    monkeypatch.setattr(claude_auth.time, "sleep", slept.append)
    assert _refresh()["launchable"] is True
    assert slept == [claude_auth.REFRESH_REPROBE_BACKOFF_SECONDS[0]]


def test_retry_launches_once_after_a_later_probe_succeeds(
    monkeypatch: pytest.MonkeyPatch, repo: Path, tmp_path: Path
) -> None:
    """The real retry path reaches the relaunch instead of recording a skip."""
    _probes(monkeypatch, [_NOT_LAUNCHABLE, _LAUNCHABLE])
    monkeypatch.setattr(claude_auth.time, "sleep", lambda _s: None)
    monkeypatch.setattr(claude_auth.shutil, "which", lambda _n: sys.executable)

    class Reached(Exception):
        pass

    def relaunch(_home: Any) -> dict[str, Any]:
        raise Reached

    monkeypatch.setattr(worker_workspace, "refresh_claude_credential_projection", relaunch)
    metadata = {
        "task_id": "needfix-NF-2026-02622",
        "runner": _RUNNER,
        "topic": "quality_review",
        "adapter_id": "claude_cli",
        "worker_argv": ["claude", "-p"],
        "worker_cwd": str(tmp_path),
    }
    failure = {"http_status": 401, "error_code": "authentication_failed", "session_id": "s"}
    manager = object.__new__(process_launcher.ProcessManager)
    with pytest.raises(Reached):
        manager._retry_claude_auth_refresh(
            request_id="r" * 32,
            metadata_path=tmp_path / "request.json",
            metadata=metadata,
            workspace=SimpleNamespace(home=tmp_path),
            provider_launch_failure=failure,
        )
    assert claude_auth.RETRY_SKIPPED_KEY not in metadata


# ── (2) serialized refresh ──────────────────────────────────────────────────


def test_lock_file_lives_under_the_repository_runtime_dir(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    _probes(monkeypatch, [_LAUNCHABLE])
    result = _refresh()
    assert result["refresh_lock"] == claude_auth.REFRESH_LOCK_REPO
    lock = repo / ".aiworkhub" / "runtime" / claude_auth.REFRESH_LOCK_FILENAME
    assert lock.is_file()
    assert (repo / ".aiworkhub" / "runtime").resolve() in lock.resolve().parents


def test_concurrent_refreshes_take_turns(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    active = [0]
    peak = [0]
    guard = threading.Lock()

    def probe(_path: str, timeouts: Any = None) -> dict[str, Any]:
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with guard:
            active[0] -= 1
        return dict(_LAUNCHABLE)

    monkeypatch.setattr(claude_auth, "_probe_auth_status", probe)
    results: list[dict[str, Any]] = []
    threads = [
        threading.Thread(target=lambda: results.append(_refresh())) for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 3 and all(r["launchable"] is True for r in results)
    assert peak[0] == 1, "two refreshes ran at once"


def test_lock_timeout_declines_with_a_named_reason(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_LAUNCHABLE])

    def stuck(_fd: int, *, blocking: bool) -> None:
        raise platform_io.AdvisoryLockTimeout("held elsewhere")

    monkeypatch.setattr(platform_io, "lock_fd", stuck)
    result = _refresh()
    assert result["launchable"] is False and seen == []
    assert result["blocker_reason"] == claude_auth.REFRESH_LOCK_TIMEOUT_REASON
    assert (
        claude_auth.host_not_launchable_skip_reason(result)
        == "host_auth_not_launchable:claude_auth_refresh_lock_timeout"
    )


def test_unusable_lock_declines_instead_of_refreshing_unserialized(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    seen = _probes(monkeypatch, [_LAUNCHABLE])
    (repo / ".aiworkhub" / "runtime").write_text("a file, not a directory", encoding="utf-8")
    result = _refresh()
    assert result["launchable"] is False and seen == []
    assert result["blocker_reason"].startswith(claude_auth.REFRESH_LOCK_UNAVAILABLE_REASON + ":")


def test_no_repository_is_a_named_process_local_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path / "not-a-repo"))
    monkeypatch.chdir(tmp_path)
    _probes(monkeypatch, [_LAUNCHABLE])
    assert _refresh()["refresh_lock"] == claude_auth.REFRESH_LOCK_PROCESS_LOCAL


def test_no_secret_reaches_the_result_the_skip_or_the_lock(
    monkeypatch: pytest.MonkeyPatch, repo: Path, tmp_path: Path
) -> None:
    monkeypatch.setenv(claude_auth.ENV_OAUTH_TOKEN_VAR, _SECRET)
    _probes(monkeypatch, [_NOT_LAUNCHABLE])
    monkeypatch.setattr(claude_auth.time, "sleep", lambda _s: None)
    result = _refresh()
    reason = claude_auth.host_not_launchable_skip_reason(result)
    metadata: dict[str, Any] = {}
    claude_auth.record_retry_skip(
        tmp_path / "request.json", metadata, reason, lambda p, d: Path(p).write_text(json.dumps(d))
    )
    lock = repo / ".aiworkhub" / "runtime" / claude_auth.REFRESH_LOCK_FILENAME
    blobs = [json.dumps(result), json.dumps(metadata), lock.read_text(errors="replace")]
    assert all(_SECRET not in blob for blob in blobs)


# ── (3) same-id reviewer relaunch ───────────────────────────────────────────


def _blocked_reviewer(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": _REVIEWER,
        "runner": _RUNNER,
        "topic": "quality_review",
        "status": "blocked",
        "worker_status": "launch_failed",
        "terminal_substatus": "launch_failed",
        "blocker_reason": _AUTH_REASON,
        "launch_request_id": "req-1",
        "claimed_by": _RUNNER,
    }
    card.update(overrides)
    return card


def _claim_gate(monkeypatch: pytest.MonkeyPatch, card: dict[str, Any]) -> dict[str, Any]:
    monkeypatch.setattr(core, "_live_card", lambda _task_id: (card, None))
    return core._check_card_scoped_write_authority(
        ["claim-start", _REVIEWER], _RUNNER, card["topic"]
    )


def test_auth_launch_failed_reviewer_claim_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for reason in sorted(claude_auth.TYPED_AUTH_FAILURE_REASONS):
        verdict = _claim_gate(monkeypatch, _blocked_reviewer(blocker_reason=reason))
        assert verdict == {
            "allowed": True,
            "reason": reviewer_launch_refusal.REVIEWER_AUTH_RELAUNCH_ALLOWED_REASON,
        }


@pytest.mark.parametrize(
    "overrides",
    [
        {"blocker_reason": "provider_rate_limited"},
        {"blocker_reason": ""},
        {"worker_status": "blocked", "terminal_substatus": "worker_failed"},
        {"terminal_substatus": "timed_out"},
        {"topic": "needfix_conversion"},
        {"claimed_by": "someone_else"},
    ],
)
def test_every_other_blocked_card_keeps_the_unchanged_refusal(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any]
) -> None:
    card = _blocked_reviewer(**overrides)
    assert reviewer_launch_refusal.reviewer_auth_relaunch_refusal(card) != ""
    assert _claim_gate(monkeypatch, card) == {
        "allowed": False,
        "reason": "card_scoped_claim_start_ineligible:blocked",
    }


def test_the_pending_claim_path_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    card = _blocked_reviewer(status="pending", worker_status="unclaimed", claimed_by="")
    assert _claim_gate(monkeypatch, card) == {
        "allowed": True,
        "reason": "card_scoped_claim_start_allowed",
    }


def test_relaunch_requeues_the_same_card_id_through_retry_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def retry(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"ok": True}

    monkeypatch.setattr(core, "_live_card", lambda _t: (_blocked_reviewer(), None))
    monkeypatch.setattr(core, "retry_terminal_task", retry)
    assert reviewer_launch_refusal.relaunch_auth_failed_reviewer_card(_REVIEWER) == {"ok": True}
    (args, kwargs), = calls
    assert args == (_REVIEWER, "req-1", "launch_failed")
    assert kwargs["topic"] == "quality_review" and kwargs.get("automatic") is not True


def test_relaunch_refuses_an_ineligible_card_with_its_named_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        core,
        "_live_card",
        lambda _t: (_blocked_reviewer(blocker_reason="provider_rate_limited"), None),
    )
    monkeypatch.setattr(
        core, "retry_terminal_task", lambda *a, **k: pytest.fail("must not requeue")
    )
    reply = reviewer_launch_refusal.relaunch_auth_failed_reviewer_card(_REVIEWER)
    assert reply["ok"] is False
    assert "reviewer_auth_relaunch_not_auth_classified" in json.dumps(reply)


def _route(
    card: Any, *, requeue_reply: dict[str, Any] | None = None, stderr: str | None = None
) -> tuple[str, list[str]]:
    requeued: list[str] = []

    def requeue(task_id: str) -> dict[str, Any]:
        requeued.append(task_id)
        return requeue_reply or {"ok": True}

    refusal = reviewer_launch_refusal.auth_relaunch_requeue_refusal(
        {"ok": False, "stderr": stderr or f"task_already_exists:{_REVIEWER}"},
        reviewer_task_id=_REVIEWER,
        read_card=lambda _t: card,
        read_errors=(LookupError,),
        ineligible=reviewer_launch_refusal.reviewer_auth_relaunch_refusal,
        requeue=requeue,
    )
    return refusal, requeued


def test_reviewer_launch_routes_the_auth_card_to_a_requeue() -> None:
    refusal, requeued = _route(_blocked_reviewer())
    assert refusal == "" and requeued == [_REVIEWER]


def test_reviewer_launch_leaves_other_cards_to_the_named_disposition() -> None:
    refusal, requeued = _route(_blocked_reviewer(blocker_reason="provider_rate_limited"))
    assert refusal == "" and requeued == []
    refusal, requeued = _route(_blocked_reviewer(), stderr="task_already_exists:other")
    assert refusal == "" and requeued == []


def test_a_declined_requeue_is_a_named_refusal() -> None:
    refusal, requeued = _route(
        _blocked_reviewer(),
        requeue_reply={"ok": False, "stderr": "terminal_retry_request_mismatch"},
    )
    assert requeued == [_REVIEWER]
    assert refusal == "quality_review_auth_relaunch_failed:terminal_retry_request_mismatch"


def test_relaunch_reason_names_the_launch_error_when_blocker_reason_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    card = _blocked_reviewer(blocker_reason=None, launch_error=_AUTH_REASON)
    monkeypatch.setattr(core, "_live_card", lambda _t: (card, None))
    monkeypatch.setattr(
        core, "retry_terminal_task", lambda *a, **k: calls.append(k) or {"ok": True}
    )
    assert reviewer_launch_refusal.relaunch_auth_failed_reviewer_card(_REVIEWER) == {"ok": True}
    assert calls[0]["reason"] == f"reviewer_auth_relaunch:{_AUTH_REASON}"
