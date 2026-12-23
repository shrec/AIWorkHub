"""NF-2026-00463: a fresh ``validation_replay@v1`` card never launches a provider.

A read-only ``validation_replay`` card (work_kind ``replay``, empty
``allowed_writes``, no mandatory outputs) only re-runs its declared validators
on the current head. It has no retained predecessor, so the task store never
mints the hash-pinned replay grant and ``launch_isolated`` started a provider
worker for deterministic work. The launcher's replay-grant seam now selects the
existing validation-only replay lane for such a card, provisions it without a
predecessor and records ``provider_launched: false``; the finalizer accepts the
no-delta replay so a green run ends ``review_ready`` and a red one
``validation_failed``.

Fail closed throughout: a look-alike card without authenticated template
provenance, a writable or predecessor-carrying card and a card holding a real
replay grant all keep their existing route.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import (  # noqa: E402
    process_launcher,
    process_launcher_ext19,
    task_templates,
    toolchain_authority,
)

_TASK_ID = "TASK_NF00463"
_RUNNER = "claude_worker_nf00463"
_TOPIC = "replay_card_provider_free"
_REQUEST_ID = "nf00463-replay-request-1"
_TEST_PATH = "tests/test_sample_nf00463.py"


def _template_card(**overrides: Any) -> dict[str, Any]:
    """A card exactly as ``create_task`` stores a ``validation_replay`` template."""

    expanded = task_templates.expand_template("validation_replay", test_paths=[_TEST_PATH])
    card: dict[str, Any] = {
        **expanded,
        "task_id": _TASK_ID,
        "runner": _RUNNER,
        "topic": _TOPIC,
        "claim_epoch": 1,
    }
    card["template_provenance"] = dict(
        task_templates.template_provenance_payload(
            expanded, classification_reason="nf00463_regression"
        )
    )
    card.update(overrides)
    return card


def test_template_card_is_read_only_replay_with_declared_validation() -> None:
    card = _template_card()

    assert card["template_id"] == "validation_replay"
    assert card["read_only"] is True
    assert card["allowed_writes"] == []
    assert card["required_outputs"] == []
    assert card["validation"], "the template must declare validators to replay"
    assert task_templates.authenticated_template_name(card) == "validation_replay"


def test_fresh_template_card_selects_the_provider_free_replay_lane() -> None:
    grant = process_launcher._validation_only_replay_authorization(_template_card(), _TASK_ID)

    assert process_launcher_ext19.is_fresh_grant(grant)
    assert grant["task_id"] == _TASK_ID
    assert grant["predecessor_request_id"] == ""
    assert grant["changed_path_hashes"] == {}


def test_recovered_card_with_empty_predecessor_still_selects_the_lane() -> None:
    card = _template_card(
        rework_predecessor={"request_id": "nf00463-pred", "changed_path_hashes": {}}
    )

    grant = process_launcher._validation_only_replay_authorization(card, _TASK_ID)

    assert process_launcher_ext19.is_fresh_grant(grant)


def _drop_provenance(card: dict[str, Any]) -> None:
    card.pop("template_provenance")


def _forge_validation(card: dict[str, Any]) -> None:
    card["validation"] = [f"{sys.executable} -c pass"]


def _writable(card: dict[str, Any]) -> None:
    card["read_only"] = False


def _with_writes(card: dict[str, Any]) -> None:
    card["allowed_writes"] = [_TEST_PATH]


def _sealed_predecessor(card: dict[str, Any]) -> None:
    card["rework_predecessor"] = {
        "request_id": "nf00463-pred",
        "changed_path_hashes": {_TEST_PATH: "a" * 64},
    }


def _other_kind(card: dict[str, Any]) -> None:
    card["work_kind"] = "bugfix"


@pytest.mark.parametrize(
    "mutate",
    [
        _drop_provenance,
        _forge_validation,
        _writable,
        _with_writes,
        _sealed_predecessor,
        _other_kind,
    ],
    ids=[
        "no_provenance",
        "forged_validation",
        "not_read_only",
        "has_writes",
        "sealed_predecessor",
        "other_work_kind",
    ],
)
def test_look_alike_cards_keep_their_existing_route(
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    card = _template_card()
    mutate(card)

    assert process_launcher._validation_only_replay_authorization(card, _TASK_ID) is None


def test_real_replay_grant_is_still_returned_by_its_owner() -> None:
    digest = "b" * 64
    grant = {
        "task_id": _TASK_ID,
        "actor": process_launcher.core.CODEX_RUNNER,
        "predecessor_request_id": "nf00463-pred",
        "changed_path_hashes": {_TEST_PATH: digest},
        "next_claim_epoch": 1,
        "one_episode_binding": True,
    }
    card = _template_card(
        validation_only_replay_authorization=dict(grant),
        rework_predecessor={
            "request_id": "nf00463-pred",
            "changed_path_hashes": {_TEST_PATH: digest},
        },
    )

    resolved = process_launcher._validation_only_replay_authorization(card, _TASK_ID)

    assert resolved == grant
    assert not process_launcher_ext19.is_fresh_grant(resolved)


def test_fresh_replay_without_runnable_validation_refuses_not_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        task_templates, "authenticated_template_name", lambda _card: "validation_replay"
    )
    with pytest.raises(
        process_launcher.LaunchRejected, match="fresh_validation_replay_validation_missing"
    ):
        process_launcher._validation_only_replay_authorization(
            _template_card(validation=[]), _TASK_ID
        )
    with pytest.raises(
        process_launcher.LaunchRejected, match="fresh_validation_replay_task_mismatch"
    ):
        process_launcher._validation_only_replay_authorization(
            _template_card(task_id="OTHER_TASK"), _TASK_ID
        )


def test_committed_binding_leaves_real_grants_untouched(tmp_path: Path) -> None:
    real = {"task_id": _TASK_ID, "predecessor_request_id": "p"}
    assert process_launcher_ext19.bind_committed_grant(real, {}, _REQUEST_ID, tmp_path) is real
    assert process_launcher_ext19.bind_committed_grant(None, {}, _REQUEST_ID, tmp_path) is None
    fresh = process_launcher_ext19.fresh_replay_authorization(_template_card(), _TASK_ID)
    bound = process_launcher_ext19.bind_committed_grant(
        fresh, {"claim_epoch": 4}, _REQUEST_ID, tmp_path
    )
    assert bound == {
        **(fresh or {}),
        "next_claim_epoch": 4,
        "request_id": _REQUEST_ID,
        "repo": str(tmp_path.resolve()),
    }


class _FakeManager:
    """The ``ProcessManager`` surface ``_launch_validation_only_replay`` uses.

    ``_validation_replay_predecessor_mcp_receipt`` is the REAL method: a fresh
    replay must return before it reads any predecessor ledger (this fake has
    none), so a fresh card can never die ``..._terminal_event_missing``.
    """

    _validation_replay_predecessor_mcp_receipt = (
        process_launcher.ProcessManager._validation_replay_predecessor_mcp_receipt
    )

    def __init__(self, repo: Path, process_dir: Path) -> None:
        self.repo = repo
        self.process_dir = process_dir
        self.events: list[dict[str, Any]] = []
        self.reservations: list[dict[str, Any]] = []

    @contextlib.contextmanager
    def _launch_reservation(self, reservation: dict[str, Any]):
        self.reservations.append(dict(reservation))
        yield

    def _terminal_authority_grant_path(self, request_id: str) -> Path:
        return self.process_dir / f"{request_id}.grant.json"

    def _terminal_authority_key(self) -> bytes:
        return b"t" * 32

    def _append_event(self, event: dict[str, Any]) -> None:
        self.events.append(dict(event))

    def _blocked(self, task_id, runner, topic, adapter_id, reason, **kwargs):
        return {
            "ok": False,
            "task_id": task_id,
            "blocked_reason": reason,
            "state": kwargs.get("state"),
        }


class _SyncThread:
    """Run the finalizer hand-off inline so the test observes it deterministically."""

    def __init__(self, *, target, args=(), name="", daemon=None) -> None:
        self._target = target
        self._args = args

    def start(self) -> None:
        self._target(*self._args)


@pytest.fixture
def fresh_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace_path = tmp_path / "replay-worktree"
    workspace_path.mkdir()
    workspace = SimpleNamespace(
        request_id=_REQUEST_ID,
        repo=repo,
        path=workspace_path,
        home=tmp_path / "replay-home",
        allowed_writes=(),
        as_metadata=lambda: {"request_id": _REQUEST_ID, "path": str(workspace_path)},
    )
    state = SimpleNamespace(
        workspace_cards=[], failures=[], finalized=[], committed_overrides={}
    )

    def _create_workspace(_repo, _request_id, card, _adapter_id):
        state.workspace_cards.append(dict(card))
        return workspace

    def _write_json(path: Path, payload: Any) -> None:
        Path(path).write_text(json.dumps(payload), encoding="utf-8")

    def _touch(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def _claim(*_a: Any, **_k: Any) -> dict[str, Any]:
        committed = {k: v for k, v in state.launch_card.items() if k != "request_id"}
        committed.update({
            "claim_epoch": 2,
            "status": "processing",
            "worker_status": "claimed",
            "claimed_by": _RUNNER,
            "launch_request_id": _REQUEST_ID,
            **state.committed_overrides,
        })
        return {"ok": True, "returncode": 0, "stdout": json.dumps(committed), "stderr": ""}

    monkeypatch.setattr(process_launcher, "create_workspace", _create_workspace)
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
        process_launcher.task_engine,
        "mark_launch_failed",
        lambda *_a, reason, **_k: state.failures.append(reason),
    )
    monkeypatch.setattr(process_launcher.task_engine, "contention_deferral", lambda _c: {})
    monkeypatch.setattr(
        toolchain_authority,
        "finalize_validation_replay",
        lambda manager, request_id, code: state.finalized.append((request_id, code)),
    )
    monkeypatch.setattr(threading, "Thread", _SyncThread)
    state.manager = _FakeManager(repo, tmp_path / "processes")
    state.repo = repo
    return state


def _launch(state: SimpleNamespace, card: dict[str, Any]) -> dict[str, Any]:
    state.launch_card = dict(card)
    authorization = process_launcher._validation_only_replay_authorization(card, _TASK_ID)
    assert authorization is not None
    return process_launcher.ProcessManager._launch_validation_only_replay(
        state.manager,
        task_id=_TASK_ID,
        runner=_RUNNER,
        topic=_TOPIC,
        adapter_id="claude_cli",
        model=None,
        timeout_seconds=30,
        card=dict(card),
        authorization=authorization,
        request_id=_REQUEST_ID,
        preflight_card=dict(card),
    )


@pytest.mark.parametrize(
    "predecessor",
    [None, {"request_id": "nf00463-pred", "changed_path_hashes": {}}],
    ids=["fresh", "recovered_empty_predecessor"],
)
def test_fresh_replay_launch_is_provider_free_and_records_its_contract(
    fresh_replay: SimpleNamespace, predecessor: dict[str, Any] | None
) -> None:
    card = _template_card()
    if predecessor is not None:
        card["rework_predecessor"] = predecessor

    launched = _launch(fresh_replay, card)

    assert launched["ok"] is True, launched.get("blocked_reason")
    assert launched["provider_launched"] is False
    assert launched["execution_mode"] == "validation_only_replay"
    assert launched["sandbox_backend"] == "deterministic_validation"
    assert fresh_replay.failures == []
    assert fresh_replay.finalized == [(_REQUEST_ID, 0)]
    assert [r["provider_launched"] for r in fresh_replay.manager.reservations] == [False]
    # Nothing to materialize: the workspace is provisioned without a predecessor.
    assert all("rework_predecessor" not in c for c in fresh_replay.workspace_cards)

    metadata = json.loads(
        (fresh_replay.manager.process_dir / f"{_REQUEST_ID}.request.json").read_text(
            encoding="utf-8"
        )
    )
    assert metadata["execution_mode"] == "validation_only_replay"
    assert metadata["provider_launched"] is False
    assert metadata["token_budget"] is None
    assert metadata["rework_predecessor"] == {}
    assert metadata["validation"] == card["validation"]
    assert metadata["read_only"] is True
    assert metadata["allowed_writes"] == []
    assert metadata["required_outputs"] == []
    # No worker ran, so no MCP evidence is required or inherited.
    assert metadata["project_context"] is None
    assert metadata["worker_mcp"] == {}
    grant = metadata["validation_only_replay_authorization"]
    assert process_launcher_ext19.is_fresh_grant(grant)
    assert grant["request_id"] == _REQUEST_ID
    assert grant["next_claim_epoch"] == 2 == metadata["claim_epoch"]
    assert grant["repo"] == str(fresh_replay.repo.resolve())
    running = [e for e in fresh_replay.manager.events if e.get("state") == "running"]
    assert len(running) == 1
    assert running[0]["provider_launched"] is False
    assert running[0]["pid"] == 0


def test_committed_card_that_gained_a_sealed_predecessor_is_refused(
    fresh_replay: SimpleNamespace,
) -> None:
    fresh_replay.committed_overrides = {
        "rework_predecessor": {
            "request_id": "nf00463-pred",
            "changed_path_hashes": {_TEST_PATH: "c" * 64},
        }
    }

    launched = _launch(fresh_replay, _template_card())

    assert launched["ok"] is False
    assert "validation_only_replay_committed_grant_mismatch" in launched["blocked_reason"]
    assert fresh_replay.finalized == []
    assert fresh_replay.failures and all(
        "validation_only_replay_committed_grant_mismatch" in r for r in fresh_replay.failures
    )


def _finalizer_manager(tmp_path: Path, repo: Path) -> process_launcher.ProcessManager:
    def show(task_id: str) -> dict[str, Any]:
        card = {
            "task_id": "TASK_NF00463_FINAL",
            "runner": _RUNNER,
            "topic": _TOPIC,
            "status": "processing",
            "worker_status": "claimed",
            "claimed_by": _RUNNER,
            "read_only": True,
            "allowed_writes": [],
            "required_outputs": [],
            "priority": "high",
        }
        assert task_id == card["task_id"]
        return {"returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    return process_launcher.ProcessManager(
        repo=repo,
        process_log_path=tmp_path / "events.jsonl",
        process_dir=tmp_path / "processes",
        show_task=show,
        collision_guard=lambda **_: {
            "returncode": 0,
            "stdout": '{"collision_free":true}',
            "stderr": "",
        },
        adapter_builder=lambda **_: SimpleNamespace(
            argv=[sys.executable, "-c", "pass"], cwd=str(repo), launchable=True, reason=""
        ),
        isolation_enabled=False,
    )


def test_finalize_fresh_replay_green_is_review_ready_and_red_is_validation_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real finalizer: a fresh replay has a grant, no predecessor and no
    repository delta. Its declared validators run provider-free; green ends
    ``review_ready`` with the validation rows recorded on the card, red ends
    ``validation_failed`` -- never the ``no_effect`` worker failure an ordinary
    zero-delta code attempt gets.
    """
    from aiworkhub import worker_workspace

    monkeypatch.setenv(process_launcher.ALLOW_LAUNCH_ENV, "1")
    monkeypatch.setenv(process_launcher.ALLOW_WRITES_ENV, "1")
    # Never let a stray git call discover the host repository above tmp_path.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.setattr(
        process_launcher.claude_auth,
        "auth_status",
        lambda: {"launchable": True, "blocker_reason": ""},
    )
    task_id = "TASK_NF00463_FINAL"
    repo = tmp_path / "repo"
    repo.mkdir()
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "README.md").write_text("current head\n", encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    workspace = worker_workspace.WorkerWorkspace(
        request_id="req-fresh-replay",
        repo=repo,
        path=workspace_dir,
        home=home_dir,
        allowed_writes=(),
        parent_baseline={},
        workspace_baseline={},
    )
    manager = _finalizer_manager(tmp_path, repo)
    monkeypatch.setattr(process_launcher, "promote", lambda *a, **k: [], raising=False)
    monkeypatch.setattr(process_launcher.core, "mark_review", lambda *a, **k: {"ok": True})
    # A fresh current-head replay has no repository delta. The git-backed scope
    # walk is pinned to that empty delta so the finalizer contract under test is
    # observed identically on every host (POSIX and Windows, sandboxed or not).
    scope_calls: list[str] = []

    def fake_enforce_scope(scoped_workspace, **_kwargs):
        scope_calls.append(str(scoped_workspace.request_id))
        return []

    monkeypatch.setattr(process_launcher, "enforce_scope", fake_enforce_scope)
    command = f"{sys.executable} -m pytest -q {_TEST_PATH}"
    outcome = {"red": False}
    declared_runs: list[list[str]] = []

    def fake_declared_validations(_workspace, card_metadata, _route_metadata):
        declared_runs.append(list(card_metadata.get("validation") or []))
        if outcome["red"]:
            raise worker_workspace.ValidationRunError(
                "validation_failed:pytest:rc=1:stdout=:stderr=",
                [{"command": command, "returncode": 1}],
            )
        return [{"command": command, "returncode": 0}]

    monkeypatch.setattr(process_launcher, "_run_declared_validations", fake_declared_validations)
    monkeypatch.setattr(
        process_launcher,
        "_run_full_snapshot_validations",
        lambda *_a, **_k: pytest.fail("a zero-delta replay has no candidate snapshot"),
    )
    review_calls: list[dict[str, Any]] = []

    def fake_review_terminal_exact(
        _metadata, substatus, *, request_id, error="", evidence=None, notify_manager=True
    ):
        review_calls.append(
            {"request_id": request_id, "substatus": substatus, "evidence": evidence or {}}
        )
        return {"ok": True, "returncode": 0, "stdout": "{}", "stderr": ""}

    monkeypatch.setattr(manager, "_review_terminal_exact", fake_review_terminal_exact)
    failure_calls: list[dict[str, Any]] = []

    def fake_terminal_failure_exact(_metadata, substatus, *, request_id, **_kwargs):
        failure_calls.append({"request_id": request_id, "substatus": substatus})
        return {"ok": True, "returncode": 0, "stdout": "{}", "stderr": ""}

    monkeypatch.setattr(manager, "_terminal_failure_exact", fake_terminal_failure_exact)

    def _run(request_id: str) -> dict[str, Any]:
        stdout_path = tmp_path / f"{request_id}.stdout.log"
        stderr_path = tmp_path / f"{request_id}.stderr.log"
        stdout_path.write_text("", encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")
        status_path = tmp_path / f"{request_id}.supervisor.json"
        metadata_path = tmp_path / f"{request_id}.request.json"
        worker_workspace.write_json_0600(status_path, {"state": "exited", "exit_code": 0})
        grant = process_launcher_ext19.bind_committed_grant(
            process_launcher_ext19.fresh_replay_authorization(
                _template_card(task_id=task_id), task_id
            ),
            {"claim_epoch": 3},
            request_id,
            repo,
        )
        metadata = {
            "schema_id": "aiworkhub.task_mcp.isolated_request.v1",
            "request_id": request_id,
            "task_id": task_id,
            "runner": _RUNNER,
            "topic": _TOPIC,
            "adapter_id": "claude_cli",
            "model": None,
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "supervisor_status_path": str(status_path),
            "cancel_path": str(tmp_path / f"{request_id}.cancel.json"),
            "prompt_sha256": "0" * 64,
            "project_context": None,
            "project_context_delivery": {"injected": False},
            "worker_mcp": {},
            "sandbox_backend": "deterministic_validation",
            "validation": [command],
            "work_kind": "generic",
            "read_only": True,
            "allowed_writes": [],
            "required_outputs": [],
            "allow_empty_required_outputs": [],
            "allow_unchanged_required_outputs": [],
            "external_readonly_dirs": [],
            "workspace": workspace.as_metadata(),
            "claim_epoch": 3,
            "rework_predecessor": {},
            "validation_only_replay_authorization": grant,
            "execution_mode": "validation_only_replay",
            "provider_launched": False,
            "token_budget": None,
        }
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        manager._append_event({
            "request_id": request_id,
            "task_id": task_id,
            "runner": _RUNNER,
            "topic": _TOPIC,
            "adapter_id": "claude_cli",
            "state": "running",
            "pid": 0,
            "metadata_path": str(metadata_path),
            "supervisor_status_path": str(status_path),
            "stdout_path": str(stdout_path),
            "stderr_path": str(stderr_path),
            "execution_mode": "validation_only_replay",
            "provider_launched": False,
        })
        return manager._finalize_isolated_request(request_id, supervisor_returncode=0)

    green = _run("req-fresh-replay-green")
    assert green["state"] == "review_ready", green.get("error")
    assert green["changed_paths"] == []
    assert failure_calls == []
    call = next(c for c in review_calls if c["request_id"] == "req-fresh-replay-green")
    assert call["substatus"] == "review_ready"
    assert [row["returncode"] for row in call["evidence"]["validation"]] == [0]
    assert call["evidence"]["worker_mcp_gate"]["gated"] is False

    outcome["red"] = True
    red = _run("req-fresh-replay-red")
    assert red["state"] == "validation_failed", red.get("error")
    assert "no_effect" not in str(red.get("error") or "")
    # A red declared validation is a validation verdict, not an operational
    # failure: it is recorded on the card through the review ledger with its
    # validation rows, exactly like any other ``validation_failed`` attempt.
    assert failure_calls == []
    red_call = next(c for c in review_calls if c["request_id"] == "req-fresh-replay-red")
    assert red_call["substatus"] == "validation_failed"
    assert [row["returncode"] for row in red_call["evidence"]["validation"]] == [1]
    assert [c["substatus"] for c in review_calls] == ["review_ready", "validation_failed"]
    assert declared_runs == [[command], [command]]
    # The finalizer still walked the workspace scope for both runs; only the
    # git transport underneath it was pinned to the empty fresh-replay delta.
    assert len(scope_calls) >= 2
    assert set(scope_calls) == {"req-fresh-replay"}
