"""NF-2026-03022: the exclusive ``benchmark`` host-slot class."""

from __future__ import annotations

import contextvars
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiworkhub import host_heavy_slots as hs

SLOTS = 2


@pytest.fixture(autouse=True)
def _fixed_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hs, "slot_count", lambda *_a, **_k: SLOTS)
    monkeypatch.setattr(hs, "elastic_slot_count", lambda *_a, **_k: 0)
    monkeypatch.setattr(hs, "SHORT_BATCH_EXTRA_SLOTS", 0)


def _plain(tmp_path: Path, wait: float = 0.0):
    return hs.wait_acquire(wait, slots_dir=tmp_path, count=SLOTS, poll_seconds=0.01)


def _benchmark(tmp_path: Path, wait: float = 0.0, **kwargs):
    with hs.slot_priority(hs.BENCHMARK):
        return hs.wait_acquire(
            wait, slots_dir=tmp_path, count=SLOTS, poll_seconds=0.01, **kwargs
        )


def test_benchmark_is_a_known_class_and_not_a_service_class() -> None:
    assert hs.BENCHMARK not in hs.PRIORITY_CLASSES
    with hs.slot_priority(hs.BENCHMARK) as effective:
        assert effective == hs.BENCHMARK
    with pytest.raises(ValueError, match="host_slot_priority_unknown"):
        with hs.slot_priority("nonsense"):
            pass


def test_benchmark_takes_every_slot_exclusively(tmp_path: Path) -> None:
    slot, _waited, reason = _benchmark(tmp_path)
    assert slot is not None and reason == "acquired"
    assert hs.try_acquire(tmp_path, SLOTS) is None
    other, _waited, other_reason = _plain(tmp_path)
    assert other is None and other_reason == "wait_timeout"
    slot.release()
    slot.release()  # idempotent
    freed = hs.try_acquire(tmp_path, SLOTS)
    assert freed is not None
    freed.release()


def test_benchmark_waits_for_running_holder_and_blocks_new_runs(tmp_path: Path) -> None:
    holder = hs.try_acquire(tmp_path, SLOTS)
    assert holder is not None
    seen: list[str] = []

    def sleep(_seconds: float) -> None:
        if not seen:
            # Slot 1 is free, yet no other heavy run may start while a benchmark waits.
            # A fresh context: the benchmark's own class must not leak into the rival.
            other, _waited, reason = contextvars.Context().run(_plain, tmp_path)
            assert other is None
            seen.append(reason)
            holder.release()

    slot, _waited, reason = _benchmark(tmp_path, wait=30.0, sleep=sleep)
    assert seen == ["wait_timeout"]
    assert slot is not None and reason == "acquired_after_wait"
    slot.release()


def test_benchmark_timeout_releases_everything(tmp_path: Path) -> None:
    holder = hs.try_acquire(tmp_path, SLOTS)
    assert holder is not None
    slot, _waited, reason = _benchmark(tmp_path)
    assert slot is None and reason == "wait_timeout"
    holder.release()
    free = _plain(tmp_path)[0]
    assert free is not None
    free.release()


def test_live_benchmark_ticket_stops_other_runs_until_closed(tmp_path: Path) -> None:
    ticket = hs._open_ticket(tmp_path, "wait", hs.BENCHMARK, SLOTS)
    assert ticket is not None
    assert hs._benchmark_active(tmp_path)
    other, _waited, reason = _plain(tmp_path)
    assert other is None and reason == "wait_timeout"
    ticket.close()
    assert not hs._benchmark_active(tmp_path)
    other, _waited, _reason = _plain(tmp_path)
    assert other is not None
    other.release()


def test_second_benchmark_serializes_behind_the_first(tmp_path: Path) -> None:
    first = _benchmark(tmp_path)[0]
    assert first is not None
    second, _waited, reason = _benchmark(tmp_path)
    assert second is None and reason == "wait_timeout"
    first.release()
    second, _waited, _reason = _benchmark(tmp_path)
    assert second is not None
    second.release()


def test_cards_without_a_resource_class_share_slots_as_before(tmp_path: Path) -> None:
    assert not hs._benchmark_active(tmp_path)
    first, _waited, reason = _plain(tmp_path)
    second, _waited, _reason = _plain(tmp_path)
    assert first is not None and second is not None and reason == "acquired"
    assert _plain(tmp_path)[0] is None  # full: only the fixed slots, no benchmark effect
    first.release()
    second.release()


_CHILD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from aiworkhub import host_heavy_slots as hs
hs.slot_count = lambda *a, **k: 2
hs.elastic_slot_count = lambda *a, **k: 0
hs.SHORT_BATCH_EXTRA_SLOTS = 0
slots = Path(sys.argv[2])
with hs.slot_priority(hs.BENCHMARK):
    slot, _w, reason = hs.wait_acquire(10, slots_dir=slots, count=2)
assert slot is not None, reason
Path(sys.argv[3]).write_text("ready")
time.sleep(600)
"""


def test_crashed_benchmark_holder_frees_the_slots(tmp_path: Path) -> None:
    slots = tmp_path / "slots"
    marker = tmp_path / "ready"
    src_root = str(Path(hs.__file__).resolve().parent.parent)
    child = subprocess.Popen(
        [sys.executable, "-c", _CHILD, src_root, str(slots), str(marker)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert marker.exists(), "benchmark child did not take the slots"
        assert hs.try_acquire(slots, SLOTS) is None
        child.kill()
        child.wait(timeout=30)
        slot, _waited, _reason = hs.wait_acquire(
            30.0, slots_dir=slots, count=SLOTS, poll_seconds=0.05
        )
        assert slot is not None
        slot.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)


# --- NF-2026-03041: the class reachable from a card and held exclusively ---------


def test_benchmark_holder_keeps_other_runs_out_until_release(tmp_path: Path) -> None:
    """The benchmark ticket lives as long as the slots, not just the wait."""

    slot, _waited, reason = _benchmark(tmp_path)
    assert slot is not None and reason == "acquired"
    try:
        assert hs._benchmark_active(tmp_path)
        # One more fixed slot than the benchmark took: only the live ticket stops it.
        other, _waited, other_reason = hs.wait_acquire(
            0.0, slots_dir=tmp_path, count=SLOTS + 1, poll_seconds=0.01
        )
        assert other is None and other_reason == "wait_timeout"
    finally:
        slot.release()
    assert not hs._benchmark_active(tmp_path)
    other, _waited, _reason = hs.wait_acquire(
        0.0, slots_dir=tmp_path, count=SLOTS + 1, poll_seconds=0.01
    )
    assert other is not None
    other.release()


@pytest.mark.parametrize("value", ["Benchmark", "", "gpu", 1, ["benchmark"], True])
def test_resource_class_vocabulary_refuses_any_other_value_by_name(value: object) -> None:
    assert hs.RESOURCE_CLASSES == (hs.BENCHMARK,)
    assert hs.resource_class_fields(None) == {}
    assert hs.resource_class_fields("benchmark") == {"resource_class": "benchmark"}
    with pytest.raises(ValueError, match="resource_class_invalid"):
        hs.resource_class_fields(value)


def _record_snapshot_priority(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from aiworkhub import process_launcher as pl

    seen: list[str] = []

    def fake_run(_workspace, _authority, _route, _candidate, **_kwargs):
        seen.append(hs.current_priority())
        return [], {}

    monkeypatch.setattr(pl._launcher_validation, "run_full_snapshot_validations", fake_run)
    return seen


def _manager_with_card(card: dict[str, object] | None) -> SimpleNamespace:
    def show_task(task_id: str) -> dict[str, object]:
        if card is None:
            return {"returncode": 1, "stderr": "unreadable"}
        return {"returncode": 0, "stdout": json.dumps({"task_id": task_id, **card})}

    return SimpleNamespace(_show_task=show_task)


_METADATA = {"schema_id": "aiworkhub.task_mcp.isolated_request.v1", "task_id": "T-BENCH"}


def test_finalization_snapshot_runs_as_benchmark_for_a_benchmark_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import process_launcher as pl, process_launcher_ext11 as ext11

    seen = _record_snapshot_priority(monkeypatch)
    metadata = dict(_METADATA)
    authority = ext11.with_card_resource_class(
        _manager_with_card({"resource_class": "benchmark"}), metadata
    )
    assert authority["resource_class"] == "benchmark" and "resource_class" not in metadata
    pl._run_full_snapshot_validations(SimpleNamespace(), authority, metadata, ["a.py"])
    assert seen == [hs.BENCHMARK]
    assert hs.current_priority() == hs.FINALIZATION  # restored after the run


def test_accept_snapshot_benchmark_wins_over_the_accept_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import process_launcher as pl

    seen = _record_snapshot_priority(monkeypatch)
    card = {"task_id": "T-BENCH", "resource_class": "benchmark"}
    with hs.slot_priority(hs.ACCEPT):
        pl._run_full_snapshot_validations(SimpleNamespace(), card, {}, ["a.py"])
        assert hs.current_priority() == hs.ACCEPT
    assert seen == [hs.BENCHMARK]


def test_cards_without_resource_class_keep_their_snapshot_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import process_launcher as pl, process_launcher_ext11 as ext11

    seen = _record_snapshot_priority(monkeypatch)
    metadata = dict(_METADATA)
    for manager in (_manager_with_card({}), _manager_with_card(None)):
        assert ext11.with_card_resource_class(manager, metadata) is metadata
    pl._run_full_snapshot_validations(SimpleNamespace(), metadata, metadata, ["a.py"])
    with hs.slot_priority(hs.ACCEPT):
        pl._run_full_snapshot_validations(
            SimpleNamespace(), {"task_id": "T-PLAIN"}, {}, ["a.py"]
        )
    assert seen == [hs.FINALIZATION, hs.ACCEPT]


def test_a_stored_unknown_resource_class_is_refused_not_run_unclassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiworkhub import process_launcher as pl, process_launcher_ext11 as ext11

    seen = _record_snapshot_priority(monkeypatch)
    with pytest.raises(ValueError, match="resource_class_invalid"):
        ext11.with_card_resource_class(_manager_with_card({"resource_class": "gpu"}), _METADATA)
    with pytest.raises(ValueError, match="resource_class_invalid"):
        pl._run_full_snapshot_validations(
            SimpleNamespace(), {"resource_class": "gpu"}, {}, ["a.py"]
        )
    assert seen == []


def test_needfix_task_plan_carries_resource_class_like_task_create(tmp_path: Path) -> None:
    from aiworkhub import needfix_store

    assert needfix_store.validate_task_plan({"resource_class": "benchmark"}) == {
        "resource_class": "benchmark"
    }
    assert "resource_class" not in needfix_store.validate_task_plan({"runner": "codex"})
    for bad in ("Benchmark", "", "gpu", 3):
        with pytest.raises(needfix_store.NeedFixValidationError, match="resource_class"):
            needfix_store.validate_task_plan({"resource_class": bad})
    needfix_store.initialize_repository(tmp_path)
    record = needfix_store.add_needfix(tmp_path, title="t", description="d", status="accepted")
    plan = {
        "runner": "codex",
        "allowed_writes": ["src/a.py"],
        "required_outputs": ["src/a.py"],
        "resource_class": "benchmark",
    }
    card = needfix_store.normalize_task_plan(
        needfix_store.get_needfix(tmp_path, record["id"]), plan
    )
    assert card["resource_class"] == "benchmark"


def _ready_create_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from aiworkhub import core, task_store

    repo = tmp_path / "repo"
    repo.mkdir()
    task_store.initialize_repository(repo)
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(repo.resolve()))
    monkeypatch.setenv("AIWORKHUB_REPO", str(repo.resolve()))
    monkeypatch.setattr(core, "_canonical_write_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_verify_coordinator_capability", lambda *args, **kwargs: (True, "")
    )
    monkeypatch.setattr(
        core,
        "_claude_manager_identity",
        lambda: {
            "provider": "claude",
            "session_id": "01234567-89ab-4def-8123-456789abcdef",
            "route_state": "verified",
        },
    )
    monkeypatch.setattr(core, "_PROCESS_REPO_ROOT_OVERRIDE", repo.resolve())
    return repo


def _create(task_id: str, **extra: object) -> dict[str, object]:
    from aiworkhub import server, task_templates

    expanded = task_templates.expand_template(
        "implementation_with_tests",
        production_paths=["src/mod.py"],
        test_paths=["tests/test_mod.py"],
    )
    return server.aiworkhub_task_create(
        task_id=task_id,
        title="Benchmark resource class",
        runner="codex_worker_nf03041",
        topic="task_mcp",
        objective=expanded["objective"],
        acceptance=["measure without sharing the host"],
        allowed_writes=expanded["allowed_writes"],
        required_outputs=expanded["required_outputs"],
        validation=expanded["validation"],
        validation_roles=expanded["validation_roles"],
        read_first=expanded["read_first"],
        work_kind="generic",
        **extra,  # type: ignore[arg-type]
    )


def test_task_create_stores_benchmark_and_refuses_other_values_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from aiworkhub import task_store

    repo = _ready_create_repo(tmp_path, monkeypatch)
    created = _create("TASK_NF03041_BENCH", resource_class="benchmark")
    assert created["ok"] is True, created.get("stderr")
    stored = task_store.get_task(repo, "TASK_NF03041_BENCH")
    assert stored is not None and stored["resource_class"] == "benchmark"
    # A same-id retry with the same class is the same create, not a conflict.
    assert _create("TASK_NF03041_BENCH", resource_class="benchmark")["ok"] is True

    plain = _create("TASK_NF03041_PLAIN")
    assert plain["ok"] is True, plain
    plain_card = task_store.get_task(repo, "TASK_NF03041_PLAIN")
    assert plain_card is not None and "resource_class" not in plain_card

    refused = _create("TASK_NF03041_BAD", resource_class="gpu")
    assert refused["ok"] is False
    assert "resource_class_invalid" in json.dumps(refused)
    assert task_store.get_task(repo, "TASK_NF03041_BAD") is None
