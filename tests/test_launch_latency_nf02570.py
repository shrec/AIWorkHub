"""NF-2026-02570: launch pre-claim phase timings and the incremental collision guard.

``aiworkhub_agent_launch_task`` spent 1-9 minutes before ``claim_start``.  These
tests pin three things, all with a counting clock (one tick per unit of fake
work, never wall time):

* every launch reply carries ``launch_phase_timings`` with a named entry per
  pre-claim phase and a total, and the launch's lifecycle event persists the
  same object;
* with many pending cards whose scopes overlap the candidate, the collision
  guard is the dominant pre-claim phase (it is the only one whose work grows
  with the active card set);
* the collision verdict is reused while a digest of its exact inputs is
  unchanged, recomputed when any input changes (fail closed), never cached
  for an undescribable input or an error, and identical with and without the
  cache.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import core, launch_phase_timing, process_launcher  # noqa: E402

REPLY_KEY = launch_phase_timing.REPLY_KEY
RUNNER = "runner_x"
TOPIC = "topic_x"
ADAPTER = "adapter_x"
CANDIDATE = "T-candidate"
SHARED = ["src/shared/a.py", "src/shared/b.py", "src/shared/"]
PENDING_COUNT = 40
PREFLIGHT_PHASES = {
    "launch_identity",
    "card_read",
    "dependency_gate",
    "scope_contract",
    "repo_policy",
    "toolchain_authority",
    "relaunch_refusal",
    "collision_guard",
}


class _Clock:
    """Counting clock: advances only when fake work ticks it."""

    def __init__(self) -> None:
        self.ticks = 0.0

    def __call__(self) -> float:
        return self.ticks

    def tick(self, units: int = 1) -> None:
        self.ticks += units


def _card(
    task_id: str,
    *,
    status: str = "pending",
    worker_status: str = "unclaimed",
    writes: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    card: dict[str, Any] = {
        "task_id": task_id,
        "runner": RUNNER,
        "topic": TOPIC,
        "status": status,
        "worker_status": worker_status,
        "allowed_writes": list(writes if writes is not None else [f"out/{task_id}.txt"]),
    }
    card.update(extra)
    return card


def _many_pending_cards() -> list[dict[str, Any]]:
    cards = [_card(CANDIDATE, writes=list(SHARED))]
    for index in range(PENDING_COUNT):
        cards.append(
            _card(
                f"T-pending-{index:03d}",
                writes=[SHARED[0], SHARED[1], f"src/shared/own_{index}.py"],
            )
        )
    return cards


class _Snapshot:
    available = True
    missing: tuple[Any, ...] = ()


class _Toolchain:
    def __init__(self, clock: _Clock) -> None:
        self.clock = clock

    def evaluate(self, card: dict[str, Any]) -> _Snapshot:
        self.clock.tick()
        return _Snapshot()

    def repair(self, snapshot: _Snapshot) -> bool:
        return False


class _World:
    """A repo with many pending cards, every pre-claim step a counting fake."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.clock = _Clock()
        self.cards = _many_pending_cards()
        self.overlap_calls = 0
        self.compute_calls = 0
        real_overlap = core._paths_overlap
        real_compute = launch_phase_timing._compute_launch_collision_report

        def counting_overlap(left: str, right: str, *, glob_aware: bool) -> bool:
            self.overlap_calls += 1
            self.clock.tick()
            return real_overlap(left, right, glob_aware=glob_aware)

        def counting_compute(*args: Any, **kwargs: Any) -> dict[str, Any]:
            self.compute_calls += 1
            return real_compute(*args, **kwargs)

        def read_cards() -> list[dict[str, Any]]:
            # Each read is a fresh decode, exactly like the SQL scan.
            return json.loads(json.dumps(self.cards))

        def one_unit(result: Any = None) -> Any:
            def fake(*_args: Any, **_kwargs: Any) -> Any:
                self.clock.tick()
                return result

            return fake

        def stop_after_preflight(*_args: Any, **_kwargs: Any) -> Any:
            raise process_launcher.LaunchRejected("stop_after_preflight")

        monkeypatch.setattr(core, "_paths_overlap", counting_overlap)
        monkeypatch.setattr(core, "_active_cards_for_collision_guard", read_cards)
        monkeypatch.setattr(core, "repo_root", lambda: tmp_path)
        monkeypatch.setattr(core, "task_card_path_conflicts", one_unit([]))
        monkeypatch.setattr(
            launch_phase_timing, "_compute_launch_collision_report", counting_compute
        )
        monkeypatch.setattr(launch_phase_timing, "CLOCK", self.clock)
        monkeypatch.setattr(process_launcher, "_validate_adapter_identity", lambda *a, **k: None)
        monkeypatch.setattr(process_launcher, "_validate_scope", one_unit())
        monkeypatch.setattr(process_launcher, "_validate_required_outputs_contract", one_unit())
        monkeypatch.setattr(process_launcher, "identical_relaunch_refusal", one_unit(None))
        monkeypatch.setattr(
            process_launcher.repo_policy, "validate_launch", one_unit({"ok": True})
        )
        monkeypatch.setattr(
            process_launcher._toolchain_authority,
            "authority_receipt",
            lambda snapshot, card: {"fake_receipt": True},
        )
        # The direct test path's first step after preflight: stop there.
        monkeypatch.setattr(process_launcher, "validate_workforce_identity", stop_after_preflight)
        monkeypatch.setenv("AIWORKHUB_ALLOW_LAUNCH", "1")
        monkeypatch.setenv("AIWORKHUB_ALLOW_WRITES", "1")
        launch_phase_timing.COLLISION_GUARD_CACHE.clear()

    def show_task(self, task_id: str) -> dict[str, Any]:
        self.clock.tick()
        for card in self.cards:
            if card["task_id"] == task_id:
                return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}
        return {"ok": False, "returncode": 1, "stdout": "", "stderr": "not_found"}

    def manager(self) -> process_launcher.ProcessManager:
        return process_launcher.ProcessManager(
            repo=self.tmp_path,
            process_log_path=self.tmp_path / "proc" / "events.jsonl",
            process_dir=self.tmp_path / "proc",
            show_task=self.show_task,
            isolation_enabled=False,
            toolchain_authority=_Toolchain(self.clock),  # type: ignore[arg-type]
        )

    def launch(self, mgr: process_launcher.ProcessManager) -> dict[str, Any]:
        return mgr.launch(
            task_id=CANDIDATE, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER, model="model_x"
        )


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    built = _World(tmp_path, monkeypatch)
    yield built
    launch_phase_timing.COLLISION_GUARD_CACHE.clear()


def _persisted_timings(
    mgr: process_launcher.ProcessManager, request_id: str, state: str = "blocked"
) -> Any:
    rows = [
        event
        for event in mgr._request_events(request_id)
        if event.get("state") == state
    ]
    assert rows, f"the launch must persist a {state} lifecycle event"
    return rows[-1].get(REPLY_KEY)


def test_reply_and_event_carry_named_timings_and_collision_guard_dominates(
    world: _World,
) -> None:
    mgr = world.manager()

    result = world.launch(mgr)

    assert result["ok"] is False
    assert result["blocked_reason"] == "stop_after_preflight"
    timings = result[REPLY_KEY]
    assert timings["schema_id"] == launch_phase_timing.SCHEMA_ID
    assert list(timings["phases"]) == list(launch_phase_timing.PRE_CLAIM_PHASES)
    reached = {name: value for name, value in timings["phases"].items() if value is not None}
    assert set(reached) == PREFLIGHT_PHASES
    # A phase the launch never reached is None, never 0.
    assert timings["phases"]["project_context"] is None
    assert timings["phases"]["adapter_plan_and_claim"] is None
    assert timings["claim_reached"] is False
    assert timings["total_seconds"] == pytest.approx(
        sum(reached.values()) + timings["unattributed_seconds"]
    )
    # Per-card-only phases cost what their own card costs.
    assert timings["phases"]["card_read"] == 1
    assert timings["phases"]["dependency_gate"] == 0
    assert timings["phases"]["scope_contract"] == 3
    assert timings["phases"]["repo_policy"] == 1
    assert timings["phases"]["toolchain_authority"] == 1
    assert timings["phases"]["relaunch_refusal"] == 1
    # The collision guard's work grows with the active card set and dominates.
    assert world.overlap_calls > PENDING_COUNT
    assert timings["phases"]["collision_guard"] == world.overlap_calls
    assert timings["dominant_phase"] == "collision_guard"
    others = sum(value for name, value in reached.items() if name != "collision_guard")
    assert timings["phases"]["collision_guard"] > others
    assert timings["collision_guard_cache"] == {"hits": 0, "misses": 1, "uncacheable": 0}
    # The lifecycle event persists the same object the reply carries.
    assert _persisted_timings(mgr, result["request_id"]) == timings


def test_unchanged_inputs_reuse_the_verdict_and_changed_inputs_recompute(
    world: _World,
) -> None:
    mgr = world.manager()

    world.launch(mgr)
    # Preflight missed once; the post-launch merge-risk read reused it.
    assert world.compute_calls == 1
    overlaps_after_first = world.overlap_calls

    second = world.launch(mgr)
    assert world.compute_calls == 1
    assert world.overlap_calls == overlaps_after_first
    assert second[REPLY_KEY]["collision_guard_cache"] == {
        "hits": 1,
        "misses": 0,
        "uncacheable": 0,
    }
    assert second[REPLY_KEY]["phases"]["collision_guard"] == 0
    assert second["blocked_reason"] == "stop_after_preflight"

    # Fail closed: any keyed input change runs the full check again.
    world.cards[5]["allowed_writes"] = [SHARED[0], "docs/new.md"]
    world.launch(mgr)
    assert world.compute_calls == 2

    world.cards.append(_card("T-other", writes=["elsewhere/x.py"]))
    world.launch(mgr)
    assert world.compute_calls == 3

    world.cards[-1].update(status="processing", worker_status="claimed")
    world.launch(mgr)
    assert world.compute_calls == 4

    world.cards[0]["allowed_writes"] = [SHARED[0]]
    world.launch(mgr)
    assert world.compute_calls == 5

    # And an unchanged repeat is a hit again.
    world.launch(mgr)
    assert world.compute_calls == 5
    stats = launch_phase_timing.COLLISION_GUARD_CACHE.stats()
    assert stats["entries"] <= stats["max_entries"]


def test_undescribable_input_and_errors_are_never_cached(world: _World) -> None:
    odd = _card("T-odd")
    odd["allowed_writes"] = "src/shared/a.py"  # not a list: no digest describes it
    world.cards.append(odd)

    first = core.launch_collision_guard(task_id=CANDIDATE, print_json=True)
    second = core.launch_collision_guard(task_id=CANDIDATE, print_json=True)

    assert first == second
    assert world.compute_calls == 2
    stats = launch_phase_timing.COLLISION_GUARD_CACHE.stats()
    assert stats["uncacheable"] == 2
    assert stats["entries"] == 0

    missing = core.launch_collision_guard(task_id="T-missing", print_json=True)
    assert missing["ok"] is False
    assert missing["stderr"] == "collision_candidate_not_found:T-missing"
    assert world.compute_calls == 2
    assert launch_phase_timing.COLLISION_GUARD_CACHE.stats()["entries"] == 0


def _verdict_fixture() -> list[dict[str, Any]]:
    return [
        _card(CANDIDATE, writes=["src/shared/a.py", "src/pkg/", "docs/*.md"]),
        _card(
            "owner-inplace",
            status="processing",
            worker_status="claimed",
            writes=["src/shared/a.py"],
        ),
        _card(
            "launched",
            status="processing",
            worker_status="claimed",
            writes=["src/pkg/mod.py"],
            launch_request_id="req-1",
        ),
        _card(
            "in-review",
            status="review",
            worker_status="review",
            writes=["src/pkg/"],
            launch_request_id="req-2",
        ),
        _card("review-inplace", status="review", worker_status="review", writes=["src/pkg/x.py"]),
        _card("pending-overlap", writes=["src/shared/a.py"]),
        _card("glob", writes=["docs/*.md"]),
        _card("disjoint", status="processing", worker_status="claimed", writes=["other/z.py"]),
    ]


@pytest.mark.parametrize(
    "task_id", [CANDIDATE, "owner-inplace", "launched", "pending-overlap", "glob"]
)
@pytest.mark.parametrize("print_json", [True, False])
def test_verdicts_are_identical_with_and_without_the_cache(
    world: _World, monkeypatch: pytest.MonkeyPatch, task_id: str, print_json: bool
) -> None:
    world.cards = _verdict_fixture()
    cache = launch_phase_timing.COLLISION_GUARD_CACHE

    monkeypatch.setattr(cache, "enabled", False)
    full = core.launch_collision_guard(task_id=task_id, print_json=print_json)
    full_again = core.launch_collision_guard(task_id=task_id, print_json=print_json)
    monkeypatch.setattr(cache, "enabled", True)
    miss = core.launch_collision_guard(task_id=task_id, print_json=print_json)
    hit = core.launch_collision_guard(task_id=task_id, print_json=print_json)

    assert full == full_again == miss == hit
    assert world.compute_calls == 3
    stats = cache.stats()
    assert (stats["hits"], stats["misses"], stats["uncacheable"]) == (1, 1, 2)
    if task_id == CANDIDATE and print_json:
        payload = json.loads(full["stdout"])
        assert full["returncode"] == 1
        assert {b["task_id"] for b in payload["blockers"]} >= {"owner-inplace"}
        assert {r["task_id"] for r in payload["merge_risks"]} >= {"launched", "in-review"}


def test_recorder_freezes_at_claim_and_annotates_only_the_launch_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(launch_phase_timing, "CLOCK", clock)
    launch_phase_timing.lap("card_read")  # no recorder: a no-op
    with pytest.raises(ValueError, match="unknown_launch_phase"):
        launch_phase_timing.lap("not_a_phase")

    with launch_phase_timing.recording("T1") as recorder:
        clock.tick(2)
        launch_phase_timing.lap("card_read")
        clock.tick(5)
        launch_phase_timing.lap("project_context")
        starting = launch_phase_timing.annotate_event({"task_id": "T1", "state": "starting"})
        other = launch_phase_timing.annotate_event({"task_id": "T2", "state": "blocked"})
        notice = launch_phase_timing.annotate_event(
            {"task_id": "T1", "event_kind": "runtime_notice"}
        )
        clock.tick(3)
        launch_phase_timing.mark_claim()
        clock.tick(100)
        launch_phase_timing.lap("card_read")  # after the claim: ignored
        running = launch_phase_timing.annotate_event({"task_id": "T1", "state": "running"})

    assert launch_phase_timing.active() is None
    assert REPLY_KEY not in starting
    assert REPLY_KEY not in other
    assert REPLY_KEY not in notice
    report = running[REPLY_KEY]
    assert report["claim_reached"] is True
    assert report["phases"]["card_read"] == 2
    assert report["phases"]["project_context"] == 5
    assert report["phases"]["adapter_plan_and_claim"] == 3
    assert report["phases"]["launch_reservation"] is None
    assert report["total_seconds"] == 10
    assert report["dominant_phase"] == "project_context"
    assert launch_phase_timing.attach({}, recorder)[REPLY_KEY] == report


def test_server_launch_reply_carries_the_timings(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import server

    mgr = world.manager()
    monkeypatch.setattr(process_launcher, "default_manager", lambda: mgr)

    reply = server._launch_task_internal(
        task_id=CANDIDATE, runner=RUNNER, topic=TOPIC, adapter_id=ADAPTER, model="model_x"
    )

    timings = reply[REPLY_KEY]
    assert list(timings["phases"]) == list(launch_phase_timing.PRE_CLAIM_PHASES)
    assert timings["dominant_phase"] == "collision_guard"
    assert _persisted_timings(mgr, reply["request_id"]) == timings


class _ClaimEngine:
    """``task_engine`` whose claim commits a verifiable card; the rest is real."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.claims: list[str] = []
        self.failed: list[str] = []
        self._real = process_launcher.task_engine

    def claim_start_exact(
        self, _repo: Any, task_id: str, runner: str, topic: str, *, request_id: str
    ) -> dict[str, Any]:
        self.world.clock.tick()
        self.claims.append(request_id)
        card = {
            **_card(task_id, writes=list(SHARED)),
            "runner": runner,
            "topic": topic,
            "status": "processing",
            "worker_status": "claimed",
            "launch_request_id": request_id,
            "claim_epoch": 1,
        }
        return {"ok": True, "returncode": 0, "stdout": json.dumps(card), "stderr": ""}

    def mark_launch_failed(self, *_args: Any, reason: str, **_kwargs: Any) -> dict[str, Any]:
        self.failed.append(reason)
        return {"ok": True}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _isolated_manager_through_claim(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> tuple[process_launcher.ProcessManager, _ClaimEngine]:
    """A real isolated launch to ``claim_start_exact``; it stops right after.

    Only leaf work is faked.  Every collaborator that carries a phase mark --
    ``_with_dependency_inputs``, ``_launch_project_context``,
    ``_launch_reservation``, ``_provision_worker_mcp_runtime_for_authority``,
    ``_build_adapter`` and ``_committed_claim_card`` -- runs for real.
    """
    tmp = world.tmp_path
    engine = _ClaimEngine(world)
    workspace = SimpleNamespace(
        request_id="",
        repo=tmp,
        path=tmp / "wt",
        home=tmp / "home",
        allowed_writes=tuple(SHARED),
        parent_baseline={},
        workspace_baseline={},
    )

    def ticking(result: Any = None) -> Any:
        def fake(*_args: Any, **_kwargs: Any) -> Any:
            world.clock.tick()
            return result

        return fake

    def stop_after_claim(*_args: Any, **_kwargs: Any) -> Any:
        raise process_launcher.LaunchRejected("stop_after_claim")

    def provision(_workspace: Any, *, authority_repo: Any = None, **_kwargs: Any) -> Any:
        world.clock.tick()
        return SimpleNamespace(
            claude_mcp_config_path=None, copilot_mcp_config_path=None, package_import_root=tmp
        )

    def set_pl(name: str, value: Any) -> None:
        monkeypatch.setattr(process_launcher, name, value)

    set_pl("task_engine", engine)
    set_pl("validate_workforce_identity", lambda _r, _a, model, **_k: model)
    set_pl("_memory_launch_admission", lambda: {"admit": True})
    set_pl("_external_readonly_dirs", lambda *_a: [])
    set_pl("_task_authority_repo", lambda *_a: tmp)
    set_pl("_remember_launch_context", lambda *_a: None)
    monkeypatch.setattr(process_launcher.project_context, "collect_project_context", ticking())
    set_pl("_sandbox_backend_for_adapter", lambda _adapter: "landlock")
    monkeypatch.setattr("aiworkhub.linux_read_roots.validate_deny_read", lambda _v: ())
    monkeypatch.setattr("aiworkhub.linux_read_roots.check_read_allowlist", ticking())
    monkeypatch.setattr(
        "aiworkhub.linux_read_roots.prepare_launch_visibility",
        lambda **kwargs: (kwargs["worker_argv"], {}, None),
    )
    monkeypatch.setattr("aiworkhub.launch_preflight.refuse_unwinnable_launch", ticking())
    monkeypatch.setattr("aiworkhub.workspace_prepare.prepare_once", ticking())
    monkeypatch.setattr(
        "aiworkhub.runtime_executable_registry.select_executable_overrides",
        lambda *_a: (None, None),
    )
    set_pl("chmod_path", lambda *_a, **_k: None)
    set_pl("_touch_0600", lambda path: Path(path).write_text("", encoding="utf-8"))
    set_pl("create_workspace", ticking(workspace))
    set_pl("build_residual_contract_manifest", lambda *_a: [])
    set_pl("_materialize_worker_rework_overlay", lambda *_a, **_k: (None, None))
    set_pl("_materialize_crash_retry_packet", lambda *_a, **_k: (None, None))
    set_pl("_worker_mcp_source_graph_targets", lambda _context: [])
    set_pl("_worker_mcp_session_topic", lambda *_a: TOPIC)
    set_pl("_apply_launch_expectation", lambda *_a: None)
    set_pl("provision_worker_mcp_runtime", provision)
    set_pl("_launch_source_graph_request", lambda *_a: None)
    set_pl("build_worker_prompt", ticking("prompt-text"))
    monkeypatch.setattr(process_launcher.runtime_adapters, "resolve_adapter_reasoning", ticking())
    monkeypatch.setattr(process_launcher.runtime_adapters, "resolve_context_capacity", ticking())
    monkeypatch.setattr(process_launcher.runtime_adapters, "plan_stdin_payload", lambda _p: None)
    set_pl("worker_launch_env", lambda *_a, **_k: {"PATH": ""})
    set_pl("sandbox_argv", lambda _ws, _adapter, argv, **_k: list(argv))
    set_pl("_worker_launch_cwd", lambda path: str(path))
    set_pl("_path_manifest", lambda *_a: [])
    # The first step after the claim: stop there, so nothing is spawned.
    set_pl("_project_context_delivery", stop_after_claim)
    set_pl("_release_launch_request_resources", lambda **_k: [])

    mgr = process_launcher.ProcessManager(
        repo=tmp,
        process_log_path=tmp / "proc" / "events.jsonl",
        process_dir=tmp / "proc",
        show_task=world.show_task,
        isolation_enabled=True,
        toolchain_authority=_Toolchain(world.clock),  # type: ignore[arg-type]
        adapter_builder=ticking(
            SimpleNamespace(launchable=True, argv=["worker"], cwd=str(tmp), reason="")
        ),
    )
    monkeypatch.setattr(mgr, "_resolve_provider_env", lambda _adapter, model: ({}, model))
    return mgr, engine


def test_a_launch_through_claim_start_names_every_pre_claim_phase(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr, engine = _isolated_manager_through_claim(world, monkeypatch)

    result = world.launch(mgr)

    assert len(engine.claims) == 1, result
    assert result["state"] == "launch_failed", result
    assert "stop_after_claim" in result["blocked_reason"]
    timings = result[REPLY_KEY]
    assert timings["claim_reached"] is True
    assert list(timings["phases"]) == list(launch_phase_timing.PRE_CLAIM_PHASES)
    missing = [name for name, value in timings["phases"].items() if value is None]
    assert missing == []
    assert all(isinstance(value, (int, float)) for value in timings["phases"].values())
    assert timings["total_seconds"] == pytest.approx(
        sum(timings["phases"].values()) + timings["unattributed_seconds"]
    )
    # Every tick of fake pre-claim work lands in a named phase.
    assert timings["unattributed_seconds"] == 0
    assert timings["dominant_phase"] == "collision_guard"
    # The post-claim failure row persists the frozen claim report.
    assert _persisted_timings(mgr, engine.claims[0], state="launch_failed") == timings


def test_unattributed_time_dominates_when_it_outweighs_every_phase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr(launch_phase_timing, "CLOCK", clock)

    with launch_phase_timing.recording("T1") as recorder:
        clock.tick(1)
        launch_phase_timing.lap("card_read")
        clock.tick(10)
        report = recorder.snapshot()
        launch_phase_timing.lap("collision_guard")
        lapped = recorder.snapshot()

    assert report["phases"]["card_read"] == 1
    assert report["unattributed_seconds"] == 10
    assert report["dominant_phase"] == launch_phase_timing.DOMINANT_UNATTRIBUTED
    # Once the time is attributed, the phase that holds it dominates.
    assert lapped["unattributed_seconds"] == 0
    assert lapped["dominant_phase"] == "collision_guard"

    with launch_phase_timing.recording("T2") as idle:
        assert idle.snapshot()["dominant_phase"] is None
        clock.tick(4)
        assert idle.snapshot()["dominant_phase"] == launch_phase_timing.DOMINANT_UNATTRIBUTED
