"""NF-2026-02873: the canonical recipe catalogue is seeded without a manager.

Init Repo installs every universal recipe and every project ``tools/`` recipe
without the toolchain probe; ``manager_bootstrap(bootstrap_call=True)`` seeds the
full plan on a worker thread once per catalogue/tools digest; route-gate calls
never seed. ``_project_evidence`` is replaced by a probe that records its thread,
so no test here pays the measured 16.9 s cold toolchain evaluation.
"""

from __future__ import annotations

import threading
import time
import warnings
from pathlib import Path

import pytest

import aiworkhub.core as core
import conftest
from aiworkhub import manager_recipe_tools as mrt
from aiworkhub import task_store
from aiworkhub import tool_recipes_store as store
from aiworkhub import truth_gate

_REAL_TRUTH_GATE_SCHEDULE = truth_gate.schedule


def _unmeasured_evidence() -> dict:
    """The shape ``_project_evidence`` returns for a host it could not measure."""
    return {
        "available": False,
        "declared": (),
        "declares_toolchain": False,
        "modules": frozenset(),
        "resolved": frozenset(),
        "missing_modules": frozenset(),
        "missing_executables": frozenset(),
        "absent_paths": frozenset(),
        "error": "stubbed_by_test",
    }


def _measured_evidence() -> dict:
    """A host the probe measured, with nothing installed."""
    return {**_unmeasured_evidence(), "available": True, "error": ""}


@pytest.fixture
def probe_threads(monkeypatch):
    """Replace the toolchain probe with one that records the calling thread."""
    calls: list[int] = []

    def probe(_root):
        calls.append(threading.get_ident())
        return _measured_evidence()

    monkeypatch.setattr(mrt, "_project_evidence", probe)
    return calls


@pytest.fixture
def workers(monkeypatch):
    """Record (and let tests join) every seed worker the scheduler starts."""
    started: list[threading.Thread] = []
    original = mrt._start_seed_worker

    def start(target, digest):
        worker = original(target, digest)
        started.append(worker)
        return worker

    monkeypatch.setattr(mrt, "_start_seed_worker", start)
    yield started
    for worker in started:
        worker.join(timeout=60)


def _library_tool(root: Path, name: str = "hello") -> Path:
    tools = root / "tools"
    tools.mkdir(exist_ok=True)
    path = tools / f"{name}.py"
    path.write_text(
        f"# aiworkhub-tool id: {name}\n"
        f"# aiworkhub-tool purpose: Say {name}.\n"
        f"# aiworkhub-tool usage: python tools/{name}.py\n"
        "print('hi')\n",
        encoding="utf-8",
    )
    return path


def _stored(root: Path) -> set[tuple[str, str]]:
    return {
        (recipe.id, recipe.version)
        for recipe in store.list_recipes(root, limit=store.MAX_LOAD_LIMIT)
    }


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


# ---------------------------------------------------------------------------
# Init Repo
# ---------------------------------------------------------------------------


def test_init_seeds_universal_and_project_tools_without_the_probe(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    _library_tool(root)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("init must not run the toolchain probe or list the tree")

    monkeypatch.setattr(mrt, "_project_evidence", forbidden)
    monkeypatch.setattr(mrt, "_repository_files", forbidden)

    result = task_store.initialize_repository(root)

    assert result["ok"] is True, result
    seed = result["recipe_seed"]
    assert seed["ok"] is True, seed
    assert seed["failed"] == []
    stored = _stored(root)
    for recipe in mrt.UNIVERSAL_RECIPES:
        assert (recipe.id, recipe.version) in stored
    assert "project.hello" in {recipe_id for recipe_id, _ in stored}
    assert seed["selected_count"] == len(mrt.UNIVERSAL_RECIPES) + 1
    assert len(seed["registered"]) == seed["selected_count"]
    # Conditional entries are withheld with a named reason, never silently dropped.
    assert {entry["recipe_id"] for entry in seed["withheld"]} == {
        requirement.recipe_id for requirement in mrt.CONDITIONAL_REQUIREMENTS
    }
    assert all(
        entry["reasons"] == [mrt.REASON_CONDITIONAL_NOT_EVALUATED] for entry in seed["withheld"]
    )


def test_reinit_reports_every_recipe_already_registered(tmp_path):
    root = _repo(tmp_path)
    first = task_store.initialize_repository(root)["recipe_seed"]

    second = task_store.initialize_repository(root)["recipe_seed"]

    assert second["ok"] is True
    assert second["registered"] == []
    assert len(second["already_registered"]) == first["selected_count"]
    assert len(_stored(root)) == first["selected_count"]


def test_init_stays_ok_when_seeding_raises(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def boom(*_args, **_kwargs):
        raise RuntimeError("seed exploded")

    monkeypatch.setattr(mrt, "seed_repository", boom)

    result = task_store.initialize_repository(root)

    assert result["ok"] is True
    assert result["recipe_seed"]["ok"] is False
    assert result["recipe_seed"]["error"].startswith("RuntimeError: seed exploded")
    assert _stored(root) == set()


@pytest.mark.wall_clock_bound
def test_init_seed_cost_is_small(tmp_path, monkeypatch):
    """Measure the added init cost: init with seeding stubbed vs. the real seed."""
    # Warm the lazy import and the store module once outside the measurement.
    task_store.initialize_repository(_repo(tmp_path, "warm"))
    rounds = 3
    seeded_ms: list[float] = []
    for index in range(rounds):
        root = _repo(tmp_path, f"seeded{index}")
        started = time.perf_counter()
        task_store.initialize_repository(root)
        seeded_ms.append((time.perf_counter() - started) * 1000)
    real_seed = mrt.seed_repository
    monkeypatch.setattr(mrt, "seed_repository", lambda *_a, **_k: {"ok": True})
    bare_ms: list[float] = []
    for index in range(rounds):
        root = _repo(tmp_path, f"bare{index}")
        started = time.perf_counter()
        task_store.initialize_repository(root)
        bare_ms.append((time.perf_counter() - started) * 1000)
    added = min(seeded_ms) - min(bare_ms)
    direct_root = _repo(tmp_path, "direct")
    task_store.initialize_repository(direct_root)
    started = time.perf_counter()
    real_seed(_repo(tmp_path, "direct_seed"), include_conditional=False)
    direct_ms = (time.perf_counter() - started) * 1000
    warnings.warn(
        f"NF-2026-02873 init seed cost: added={added:.1f}ms "
        f"seeded_min={min(seeded_ms):.1f}ms bare_min={min(bare_ms):.1f}ms "
        f"seed_repository_direct={direct_ms:.1f}ms",
        stacklevel=1,
    )
    # Generous idle-serial bound, scaled for host load (NF-2026-02548).
    assert direct_ms < 2000 * conftest.wall_clock_scale()


# ---------------------------------------------------------------------------
# seed_canonical keeps its shape and gate
# ---------------------------------------------------------------------------


@pytest.fixture
def manager(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    route = {
        "role": "manager",
        "provider": "claude",
        "repo": str(root),
        "manager_route": {"thread_id": "sess-seed", "provider": "claude"},
    }
    monkeypatch.setattr(core, "manager_bootstrap", lambda: route)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    return root


def test_seed_canonical_keeps_its_shape_through_seed_repository(manager, probe_threads):
    result = mrt.seed_canonical()

    assert result["ok"] is True
    for key in (
        "registered",
        "already_registered",
        "failed",
        "withheld",
        "selected_count",
        "catalogue_size",
        "toolchain",
    ):
        assert key in result
    assert result["manager"]["session_id"] == "sess-seed"
    assert result["surface"] == "manager_mcp"
    assert probe_threads, "the manager seed measures the conditional entries"
    assert len(result["registered"]) == result["selected_count"]


def test_seed_canonical_still_refuses_without_the_write_gate(manager, monkeypatch, probe_threads):
    monkeypatch.setattr(core, "writes_allowed", lambda: False)

    result = mrt.seed_canonical()

    assert result["ok"] is False
    assert result["error"] == "write_gate_closed"
    assert _stored(manager) == set()
    assert probe_threads == []


# ---------------------------------------------------------------------------
# Bootstrap scheduling
# ---------------------------------------------------------------------------


def test_schedule_seeds_once_per_digest_off_the_calling_thread(
    tmp_path, monkeypatch, probe_threads, workers
):
    root = _repo(tmp_path)
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    caller = threading.get_ident()

    first = mrt.schedule_seed(root)

    assert first["state"] == "scheduled"
    assert len(workers) == 1
    workers[0].join(timeout=60)
    assert not workers[0].is_alive()
    assert probe_threads and caller not in probe_threads
    assert (root / mrt.SEED_MARKER_REL).is_file()

    probes_before = len(probe_threads)
    second = mrt.schedule_seed(root)

    assert second["state"] == "current"
    assert len(workers) == 1
    assert len(probe_threads) == probes_before

    _library_tool(root, "added")
    third = mrt.schedule_seed(root)

    assert third["state"] == "scheduled"
    assert len(workers) == 2
    workers[1].join(timeout=60)
    assert "project.added" in {recipe_id for recipe_id, _ in _stored(root)}
    assert caller not in probe_threads
    assert mrt.schedule_seed(root)["state"] == "current"


def test_an_unmeasured_toolchain_is_not_recorded_as_seeded(tmp_path, monkeypatch, workers):
    """An unknown toolchain verdict is retried by the next bootstrap, never cached."""
    root = _repo(tmp_path)
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(mrt, "_project_evidence", lambda _root: _unmeasured_evidence())

    assert mrt.schedule_seed(root)["state"] == "scheduled"
    workers[0].join(timeout=60)

    assert not (root / mrt.SEED_MARKER_REL).exists()
    assert mrt.schedule_seed(root)["state"] == "scheduled"


def test_schedule_respects_the_write_gate(tmp_path, monkeypatch, probe_threads, workers):
    root = _repo(tmp_path)
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.setattr(core, "writes_allowed", lambda: False)

    assert mrt.schedule_seed(root) == {"state": "skipped_read_only"}
    assert workers == []
    assert not (root / mrt.SEED_MARKER_REL).exists()


@pytest.fixture
def light_bootstrap(tmp_path, monkeypatch):
    """manager_bootstrap against an initialized tmp repo, heavy side effects stubbed."""
    root = _repo(tmp_path)
    assert task_store.initialize_repository(root)["ok"]
    monkeypatch.delenv("AIWORKHUB_ALLOW_WRITES", raising=False)
    monkeypatch.setattr(core, "repo_root", lambda: root)
    monkeypatch.setattr(core, "writes_allowed", lambda: True)
    monkeypatch.setattr(core, "_live_manager_identity", lambda: None)
    monkeypatch.setattr(core, "_active_manager_chat_record", lambda: None)
    monkeypatch.setattr(core, "_claude_manager_identity", lambda: None)  # both platforms: the POSIX probe is stubbed below, the Windows one is not
    monkeypatch.setattr(core, "_bootstrap_task_health", lambda *_a, **_k: {})
    monkeypatch.setattr(core, "_bootstrap_dispatcher", lambda *_a, **_k: {})
    monkeypatch.setattr(core, "_adopt_callbacks_on_bootstrap", lambda *_a, **_k: {})
    monkeypatch.setattr(core.manager_mailbox, "mailbox_block", lambda *_a, **_k: {})
    monkeypatch.setattr(core.repo_git_exclude, "bootstrap_receipt", lambda *_a, **_k: {})

    def no_probe():
        raise RuntimeError("route probe stubbed")

    monkeypatch.setattr(core.manager_route_probe, "probe_claude_route", no_probe)
    # NF-2026-02902: no real gate thread touches the tmp repo unless a test asks for it.
    monkeypatch.setattr(truth_gate, "schedule", lambda _root: {"state": "stubbed"})
    return root


def test_route_gate_calls_never_seed(light_bootstrap, monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(mrt, "schedule_seed", lambda root: calls.append(root) or {})

    reply = core.manager_bootstrap()

    assert "recipe_seed" not in reply
    assert "truth_gate" not in reply
    assert calls == []


def test_bootstrap_schedules_the_full_seed_off_the_request_path(
    light_bootstrap, probe_threads, workers
):
    caller = threading.get_ident()

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["recipe_seed"]["state"] == "scheduled"
    assert caller not in probe_threads
    assert len(workers) == 1
    workers[0].join(timeout=60)
    assert probe_threads and caller not in probe_threads

    again = core.manager_bootstrap(bootstrap_call=True)

    assert again["recipe_seed"]["state"] == "current"
    assert len(workers) == 1


# ---------------------------------------------------------------------------
# NF-2026-02902: the truth gate rides the same bootstrap branch
# ---------------------------------------------------------------------------


def test_bootstrap_never_waits_for_the_truth_gate(light_bootstrap, monkeypatch):
    monkeypatch.setattr(mrt, "schedule_seed", lambda root: {"state": "stubbed"})
    monkeypatch.setattr(truth_gate, "schedule", _REAL_TRUTH_GATE_SCHEDULE)
    entered = threading.Event()
    release = threading.Event()

    def blocking_run(root):
        entered.set()
        assert release.wait(timeout=60)
        return {}

    monkeypatch.setattr(truth_gate, "run", blocking_run)
    try:
        reply = core.manager_bootstrap(bootstrap_call=True)

        assert reply["ok"] is True
        assert reply["truth_gate"]["state"] == "scheduled"
        # Nothing is cached yet: an unknown result is never reported as zero drifts.
        assert reply["truth_gate"]["drifts"] is None
        assert entered.wait(timeout=60)
        again = core.manager_bootstrap(bootstrap_call=True)
        assert again["truth_gate"]["state"] == "running"
    finally:
        release.set()
        worker = truth_gate._GATE_WORKERS.get(str(Path(light_bootstrap).resolve()))
        if worker is not None:
            worker.join(timeout=60)


def test_a_truth_gate_failure_never_fails_bootstrap(light_bootstrap, monkeypatch):
    monkeypatch.setattr(mrt, "schedule_seed", lambda root: {"state": "stubbed"})

    def broken(_root):
        raise RuntimeError("gate exploded")

    monkeypatch.setattr(truth_gate, "schedule", broken)

    reply = core.manager_bootstrap(bootstrap_call=True)

    assert reply["ok"] is True
    assert reply["truth_gate"] == {"state": "skipped", "reason": "schedule_failed:RuntimeError"}
