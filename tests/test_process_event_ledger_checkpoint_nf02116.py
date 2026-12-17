"""NF-2026-02116: a cold latest-event read must not re-decode immutable history.

Measured on 0.12.89: an idle stdio server grew 130 MB -> 887 MB because the
storage janitor built a ProcessManager whose construction reconcile and GC
sweep each cold-replayed the full request projection over ~23 rotated archives
(912 MB of JSON) -- that projection exceeds the in-memory cache bound, so it was
never retained and every read decoded the whole, only-growing history.

These tests pin the two fixes: a persisted archive checkpoint (a cold read
decodes the checkpoint plus newer segments only, with answers identical to a
full replay and every invalid checkpoint ignored fail-closed), and the janitor
sweep paying ONE projection read for reconcile + GC.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

_SIBLING = Path(__file__).with_name("test_finalized_workspace_gc_b512_v1.py")
_SPEC = importlib.util.spec_from_file_location("nf02116_b512_fixtures", _SIBLING)
assert _SPEC is not None and _SPEC.loader is not None
_B512 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_B512)

process_launcher = _B512.process_launcher
worker_workspace = _B512.worker_workspace
from aiworkhub import process_event_ledger as pel  # noqa: E402
from aiworkhub import storage_retention  # noqa: E402

NOTICE = "runtime_notice"
LAUNCHER: dict[str, Any] = {
    "key_field": "request_id",
    "skip_event_kinds": (NOTICE,),
    "replace": True,
    "drop_fields": ("packet", "usage"),
}
VARIANTS: dict[str, dict[str, Any]] = {
    "merge": {"key_field": "request_id", "skip_event_kinds": (), "replace": False, "drop_fields": ()},
    "merge_drop": {
        "key_field": "request_id",
        "skip_event_kinds": (NOTICE,),
        "replace": False,
        "drop_fields": ("packet",),
    },
    "replace_skip_drop": LAUNCHER,
    "keep_fields": {
        "key_field": "request_id",
        "skip_event_kinds": (),
        "replace": False,
        "drop_fields": (),
        "keep_fields": ("request_id", "seal"),
    },
}
ARCHIVES = 6


@pytest.fixture(autouse=True)
def _cold_caches():
    pel.reset_latest_event_cache()
    yield
    pel.reset_latest_event_cache()


def _archive_name(index: int) -> str:
    return f"process_events.20260101T0000{index:02d}.000000Z.1.{index:08x}.jsonl"


def _write_rows(target: Path, rows: list[dict[str, Any]]) -> None:
    with target.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _segment_rows(index: int, *, requests: int = 8, padding: int = 64) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for number in range(requests):
        request_id = f"req-{index}-{number}"
        rows.append({
            "request_id": request_id,
            "state": "starting",
            "packet": "p" * padding,
            "seal": {"attempt": number} if number % 3 == 0 else None,
        })
        rows.append({"request_id": request_id, "state": "running", "pid": 1000 + number})
        rows.append({"request_id": request_id, "event_kind": NOTICE, "state": "noise"})
        rows.append({
            "request_id": request_id,
            "state": "validation_failed" if number % 2 else "finished",
            "usage": {"tokens": number},
            "nested": {"list": [number, {"deep": True}]},
        })
    rows.append({"request_id": "req-spans", "state": f"seen-{index}", "packet": "x" * padding})
    if index <= 2:
        rows.append({"request_id": "req-archived", "state": f"archived-{index}", "seal": {"s": index}})
    rows.append({"no_request": True})
    return rows


def _build_ledger(root: Path, *, archives: int = ARCHIVES, **segment: Any) -> Path:
    directory = root / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(archives):
        target = directory / _archive_name(index)
        _write_rows(target, _segment_rows(index, **segment))
        with target.open("a", encoding="utf-8") as handle:
            handle.write("{not json\n")
    path = directory / "process_events.jsonl"
    _write_rows(path, _segment_rows(99, **segment))
    return path


def _rotate(path: Path, index: int, rows: list[dict[str, Any]]) -> None:
    os.replace(path, path.with_name(_archive_name(index)))
    _write_rows(path, rows)


def _full_replay(path: Path, options: dict[str, Any]) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in pel.iter_events(path):
        pel._merge_latest_row(
            latest,
            row,
            options["key_field"],
            skip_event_kinds=options["skip_event_kinds"],
            replace=options["replace"],
            drop_fields=options["drop_fields"],
            keep_fields=options.get("keep_fields", ()),
        )
    return pel.copy_projection(latest)


def _cold_read(path: Path, options: dict[str, Any]) -> dict[str, dict[str, Any]]:
    pel.reset_latest_event_cache()
    return pel.copy_projection(
        pel._latest_view(path, keep_fields=options.get("keep_fields", ()), **{
            key: value for key, value in options.items() if key != "keep_fields"
        })
    )


def _checkpoint_file(path: Path) -> Path:
    files = [item for item in pel.checkpoint_dir(path).iterdir() if item.suffix == ".json"]
    assert len(files) == 1, files
    return files[0]


def _spy_segments(monkeypatch: pytest.MonkeyPatch, path: Path) -> dict[str, int]:
    """Count rows decoded per segment of THIS test's ledger, on this thread.

    ``_iter_ledger_file`` is module-global, so a background thread in the same
    worker (e.g. the retention preview) reading its own ledger would otherwise
    land in the counts. Only segments beside ``path`` read by the measuring
    thread are counted. Since NF-2026-02736 a cold rebuild reads the active
    segment through ``_BoundedActiveRead`` (bounded to the size its signature
    observed), so a cold read from offset 0 there is counted the same way.
    """
    decoded: dict[str, int] = {}
    original = pel._iter_ledger_file
    original_lines = pel._BoundedActiveRead.lines
    own_dir = path.parent.resolve()
    own_thread = threading.get_ident()

    def measured(segment: Path) -> bool:
        return threading.get_ident() == own_thread and Path(segment).parent.resolve() == own_dir

    def counting(segment: Path):
        if not measured(segment):
            yield from original(segment)
            return
        decoded.setdefault(Path(segment).name, 0)
        for row in original(segment):
            decoded[Path(segment).name] += 1
            yield row

    def counting_lines(reader: Any):
        if reader.start != 0 or not measured(reader.path):
            yield from original_lines(reader)
            return
        name = Path(reader.path).name
        decoded.setdefault(name, 0)
        for line in original_lines(reader):
            decoded[name] += sum(1 for _row in pel._parse_jsonl_lines([line]))
            yield line

    monkeypatch.setattr(pel, "_iter_ledger_file", counting)
    monkeypatch.setattr(pel._BoundedActiveRead, "lines", counting_lines)
    return decoded


def _own_checkpoint_outcomes(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Checkpoint outcomes counted on the measuring thread only.

    ``latest_event_checkpoint_stats`` is process-global; another thread loading
    a checkpoint during the measured call must not change this test's count.
    """
    outcomes: dict[str, int] = {}
    original = pel._count_checkpoint
    own_thread = threading.get_ident()

    def counting(outcome: str) -> None:
        if threading.get_ident() == own_thread:
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
        original(outcome)

    monkeypatch.setattr(pel, "_count_checkpoint", counting)
    return outcomes


def _segment_names(path: Path) -> set[str]:
    return {item.name for item in pel.ledger_paths(path)}


# --- golden equality ---------------------------------------------------------


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_checkpointed_cold_read_equals_full_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    options = VARIANTS[variant]
    path = _build_ledger(tmp_path)
    expected = _full_replay(path, options)
    assert "req-archived" in expected, "a request whose latest row lives in an archive"
    if variant != "keep_fields":
        assert expected["req-archived"]["state"] == "archived-2"
        assert expected["req-spans"]["state"] == "seen-99"

    first = _cold_read(path, options)
    assert first == expected
    assert _checkpoint_file(path).is_file()

    # Count this thread's checkpoint loads only: the process-global stats also
    # move when a foreign thread loads a checkpoint.
    outcomes = _own_checkpoint_outcomes(monkeypatch)
    second = _cold_read(path, options)
    assert second == expected
    assert outcomes.get("loaded", 0) == 1, outcomes
    if "keep_fields" not in options:
        pel.reset_latest_event_cache()
        assert pel.latest_events(path, **options) == expected


def test_checkpoint_survives_further_rotations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _build_ledger(tmp_path)
    _cold_read(path, LAUNCHER)
    decoded = _spy_segments(monkeypatch, path)
    for index in range(ARCHIVES, ARCHIVES + 3):
        _rotate(path, index, _segment_rows(100 + index))
        expected = _full_replay(path, LAUNCHER)
        decoded.clear()
        assert _cold_read(path, LAUNCHER) == expected
        # Only the archive rotated since the checkpoint plus the active file.
        assert set(decoded) == {_archive_name(index), path.name}


# --- bounded decode work -------------------------------------------------------


def test_cold_read_decodes_only_checkpoint_and_newer_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _build_ledger(tmp_path)
    expected = _full_replay(path, LAUNCHER)
    decoded = _spy_segments(monkeypatch, path)

    assert _cold_read(path, LAUNCHER) == expected
    assert set(decoded) == _segment_names(path), "first cold read is the full replay"
    active_rows = len(_segment_rows(99))

    decoded.clear()
    assert _cold_read(path, LAUNCHER) == expected
    assert decoded == {path.name: active_rows}


def test_janitor_style_projection_is_not_decoded_twice_after_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exactly the launcher's projection (replace, notice skip, drop fields)."""

    path = _build_ledger(tmp_path)
    options = {
        "key_field": "request_id",
        "skip_event_kinds": (
            process_launcher.RUNTIME_NOTICE_EVENT_KIND,
            *sorted(process_launcher.ORCHESTRATOR_ADVISORY_EVENT_TYPES),
        ),
        "replace": True,
        "drop_fields": process_launcher._LATEST_BY_REQUEST_DROP_FIELDS,
    }
    expected = _full_replay(path, options)
    assert pel.latest_events(path, **options) == expected
    decoded = _spy_segments(monkeypatch, path)
    for _ in range(2):
        pel.reset_latest_event_cache()
        assert pel.latest_events(path, **options) == expected
    assert set(decoded) == {path.name}


# tracemalloc is process-global: in a pytest worker it also counts every other
# thread's allocations (background janitors, retention previews), which once
# inflated a ~470 KB peak to ~4 MB. The peaks are therefore measured in a fresh
# interpreter that runs nothing but the two cold reads.
_MEASURE_SCRIPT = """
import json, sys, tracemalloc
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from aiworkhub import process_event_ledger as pel
path = Path(sys.argv[2])
options = json.loads(sys.argv[3])
options["skip_event_kinds"] = tuple(options["skip_event_kinds"])
options["drop_fields"] = tuple(options["drop_fields"])
peaks = []
for _ in range(2):  # full replay (publishes the checkpoint), then checkpointed
    pel.reset_latest_event_cache()
    tracemalloc.start()
    try:
        pel._latest_view(path, keep_fields=(), **options)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    peaks.append(peak)
print(json.dumps({"full_peak": peaks[0], "checkpoint_peak": peaks[1]}))
"""


def _measure_isolated(path: Path) -> dict[str, int]:
    """tracemalloc peaks of a full then a checkpointed cold launcher read, taken
    in a child interpreter no other thread of this worker can allocate in."""

    src = Path(pel.__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", _MEASURE_SCRIPT, str(src), str(path), json.dumps(LAUNCHER)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_cold_read_peak_is_bounded_by_checkpoint_not_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scaled-down measurement: the archived history doubles, the projection
    does not, and the checkpointed cold read decodes only the active rows with
    a tracemalloc peak that does not grow with the history."""

    results: dict[int, dict[str, int]] = {}
    for archives in (ARCHIVES, 2 * ARCHIVES):
        root = tmp_path / f"a{archives}"
        path = _build_ledger(root, archives=archives, requests=4, padding=16384)
        # Same request ids in every archive: history grows, projection does not.
        for index in range(archives):
            target = path.with_name(_archive_name(index))
            rows = [
                {
                    **row,
                    "request_id": str(row.get("request_id") or "").replace(
                        f"req-{index}-", "req-x-"
                    ),
                }
                for row in pel._iter_ledger_file(target)
            ]
            target.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        history = sum(path.with_name(_archive_name(i)).stat().st_size for i in range(archives))
        peaks = _measure_isolated(path)  # publishes the checkpoint
        # Decode work is checked in-process, counting this ledger only.
        decoded = _spy_segments(monkeypatch, path)
        pel.reset_latest_event_cache()
        pel._latest_view(path, keep_fields=(), **LAUNCHER)
        monkeypatch.undo()
        results[archives] = {
            "history_bytes": history,
            "active_bytes": path.stat().st_size,
            "checkpoint_bytes": _checkpoint_file(path).stat().st_size,
            # Header + one line per projected key + trailer.
            "checkpoint_rows": len(_checkpoint_file(path).read_bytes().splitlines()) - 2,
            "full_peak": peaks["full_peak"],
            "checkpoint_peak": peaks["checkpoint_peak"],
            "decoded_segments": len(decoded),
        }
        assert decoded == {path.name: len(_segment_rows(99, requests=4))}

    small, large = results[ARCHIVES], results[2 * ARCHIVES]
    assert large["history_bytes"] > 1.8 * small["history_bytes"], results
    assert large["checkpoint_rows"] == small["checkpoint_rows"], results
    # Bounded by checkpoint + active segment, not by history.
    assert large["checkpoint_peak"] <= small["checkpoint_peak"] * 1.25 + 64 * 1024, results
    assert large["checkpoint_peak"] < large["history_bytes"], results


# --- fail-closed checkpoint validation ----------------------------------------


def _rewrite_header(target: Path, **changes: Any) -> None:
    header, rest = target.read_bytes().split(b"\n", 1)
    data = json.loads(header)
    data.update(changes)
    target.write_bytes(json.dumps(data, sort_keys=True).encode("ascii") + b"\n" + rest)


def _corrupt(case: str, path: Path) -> None:
    target = _checkpoint_file(path)
    if case == "missing":
        target.unlink()
    elif case == "truncated":
        data = target.read_bytes()
        target.write_bytes(data[: len(data) // 2])
    elif case == "flipped_payload":
        header, rest = target.read_bytes().split(b"\n", 1)
        assert b'"finished"' in rest
        target.write_bytes(header + b"\n" + rest.replace(b'"finished"', b'"finishex"', 1))
    elif case == "rule_version":
        _rewrite_header(target, rule_version=pel._CHECKPOINT_RULE_VERSION + 1)
    elif case == "schema":
        _rewrite_header(target, schema_id="aiworkhub.process_event_checkpoint.v0")
    elif case == "identity":
        _rewrite_header(target, identity="[\"other\"]")
    elif case == "archive_changed":
        _write_rows(path.with_name(_archive_name(2)), [{"request_id": "req-archived", "state": "late"}])
    elif case == "archive_removed":
        path.with_name(_archive_name(0)).unlink()
    elif case.startswith("deep_nesting_"):
        # json raises RecursionError, not a ValueError, on deep nesting.
        lines = target.read_bytes().splitlines(keepends=True)
        index = {"deep_nesting_header": 0, "deep_nesting_payload": 1, "deep_nesting_trailer": -1}[case]
        lines[index] = b"[" * 200_000 + b"\n"
        target.write_bytes(b"".join(lines))
    else:  # pragma: no cover - parametrization guard
        raise AssertionError(case)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "truncated",
        "flipped_payload",
        "rule_version",
        "schema",
        "identity",
        "archive_changed",
        "archive_removed",
        "deep_nesting_header",
        "deep_nesting_payload",
        "deep_nesting_trailer",
    ],
)
def test_invalid_checkpoint_falls_back_to_full_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    path = _build_ledger(tmp_path)
    _cold_read(path, LAUNCHER)
    _corrupt(case, path)
    expected = _full_replay(path, LAUNCHER)
    if case == "archive_changed":
        assert expected["req-archived"]["state"] == "late"

    decoded = _spy_segments(monkeypatch, path)
    assert _cold_read(path, LAUNCHER) == expected
    assert set(decoded) == _segment_names(path), "fail-closed: full replay"

    # The fallback republished a valid checkpoint for the current archives.
    decoded.clear()
    assert _cold_read(path, LAUNCHER) == expected
    assert set(decoded) == {path.name}


def test_checkpoint_older_than_its_archive_is_stale(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    _cold_read(path, LAUNCHER)
    target = _checkpoint_file(path)
    archives, _active = pel._checkpoint_segments(path, pel._ledger_signatures(path))
    identity = pel._checkpoint_identity(path, pel._projection_key(path, keep_fields=(), **LAUNCHER))
    assert pel._decode_checkpoint(target, identity, archives, target.stat().st_mtime_ns) is not None
    assert pel._decode_checkpoint(target, identity, archives, 0) is None


def test_unstable_read_neither_caches_nor_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _build_ledger(tmp_path)
    expected = _full_replay(path, LAUNCHER)
    original = pel._ledger_signatures
    calls = {"n": 0}

    def rotating(target: Path):
        calls["n"] += 1
        signatures = original(target)
        # current, before: real; after: a concurrent rotation landed.
        if calls["n"] >= 3 and signatures is not None:
            return (*signatures, ("concurrent", 0, 0, 0, 0, 0))
        return signatures

    monkeypatch.setattr(pel, "_ledger_signatures", rotating)
    assert _cold_read(path, LAUNCHER) == expected
    assert not pel.checkpoint_dir(path).exists()
    assert pel.latest_event_cache_stats()["entries"] == 0


def _checkpoint_header(path: Path) -> dict[str, Any]:
    with _checkpoint_file(path).open("rb") as handle:
        return json.loads(handle.readline())


def test_unplaced_spill_keeps_a_spill_free_checkpoint(tmp_path: Path) -> None:
    # Untimestamped archives give the spill no place inside them: it merges
    # after every archive, so the checkpoint covers the archives spill-free.
    path = _build_ledger(tmp_path)
    spill = path.with_name("process_events.spill.20260101T000500.000000Z.1.abc.jsonl")
    _write_rows(spill, [{"request_id": "req-spans", "state": "spilled", "timestamp": "2026"}])
    assert _cold_read(path, LAUNCHER) == _full_replay(path, LAUNCHER)
    assert "spills" not in _checkpoint_header(path)


def test_checkpoint_records_spill_placement_and_refuses_a_stale_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NF-2026-02748: a spill no longer disables the checkpoint. The header
    records where the merge plan placed each spill inside the covered
    archives; a checkpoint whose placements differ from the current plan's is
    refused (and rebuilt), never reused."""

    directory = tmp_path / "logs"
    directory.mkdir(parents=True)
    for index in range(4):
        rows: list[dict[str, Any]] = [
            {
                "request_id": f"req-{index}-{number}",
                "state": "finished",
                "timestamp": f"2026-01-01T00:{index:02d}:{number * 10:02d}Z",
            }
            for number in range(6)
        ]
        rows.append({"request_id": "req-spans", "state": f"seen-{index}", "timestamp": f"2026-01-01T00:{index:02d}:55Z"})
        _write_rows(directory / _archive_name(index), rows)
    path = directory / "process_events.jsonl"
    _write_rows(path, [{"request_id": "req-active", "state": "running", "timestamp": "2026-01-01T00:50:00Z"}])
    first_spill = path.with_name("process_events.spill.20260101T000500.000000Z.1.abc.jsonl")
    _write_rows(first_spill, [{"request_id": "req-spill-1", "state": "spilled", "timestamp": "2026-01-01T00:01:15Z"}])

    expected = _full_replay(path, LAUNCHER)
    assert expected["req-spill-1"]["state"] == "spilled"
    assert _cold_read(path, LAUNCHER) == expected
    placements = _checkpoint_header(path)["spills"]
    assert [(entry[0], entry[2]) for entry in placements] == [(1, first_spill.name)]

    outcomes = _own_checkpoint_outcomes(monkeypatch)
    assert _cold_read(path, LAUNCHER) == expected
    # An unchanged placement reuses the checkpoint.
    assert outcomes.get("loaded") == 1 and "rejected" not in outcomes, outcomes

    # A second spill placed inside a covered archive: the persisted header no
    # longer matches the plan, so the checkpoint is refused and republished.
    second_spill = path.with_name("process_events.spill.20260101T000600.000000Z.1.abd.jsonl")
    _write_rows(second_spill, [{"request_id": "req-spill-2", "state": "spilled", "timestamp": "2026-01-01T00:02:15Z"}])
    expected = _full_replay(path, LAUNCHER)
    assert expected["req-spill-2"]["state"] == "spilled"
    outcomes.clear()
    assert _cold_read(path, LAUNCHER) == expected
    assert outcomes.get("rejected") == 1 and "loaded" not in outcomes, outcomes
    placements = _checkpoint_header(path)["spills"]
    assert [(entry[0], entry[2]) for entry in placements] == [
        (1, first_spill.name),
        (2, second_spill.name),
    ]


def test_checkpoint_directory_is_never_a_ledger_segment(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    _cold_read(path, LAUNCHER)
    assert pel.checkpoint_dir(path).is_dir()
    assert all(item.parent == path.parent and item.suffix == ".jsonl" for item in pel.ledger_paths(path))
    assert pel.checkpoint_dir(path).name not in _segment_names(path)


# --- janitor: ONE projection read per sweep -----------------------------------


def _launcher_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    reads: list[int] = []
    original = pel.latest_events

    def counting(*args: Any, **kwargs: Any):
        if kwargs.get("drop_fields") == process_launcher._LATEST_BY_REQUEST_DROP_FIELDS:
            reads.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(pel, "latest_events", counting)
    return reads


def _janitor_manager_factory(tmp_path: Path, card: dict[str, Any], monkeypatch: pytest.MonkeyPatch):
    real = process_launcher.ProcessManager
    built = _B512._build_manager(tmp_path, card)

    def factory(*, repo: Path) -> Any:  # noqa: ARG001 - storage_retention passes the root
        return real(
            repo=built.repo,
            process_log_path=built.process_log_path,
            process_dir=built.process_dir,
            show_task=built._show_task,
            collision_guard=built._collision_guard,
            adapter_builder=built._adapter_builder,
            isolation_enabled=True,
        )

    monkeypatch.setattr(process_launcher, "ProcessManager", factory)
    return built


def _seed_terminal(manager: Any, count: int) -> None:
    for number in range(count):
        manager._append_event({
            "request_id": f"req-terminal-{number}",
            "task_id": "TASK_B512",
            "state": "finished",
            "workspace_retained": False,
        })


def test_janitor_worktrees_step_reads_the_projection_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _B512._card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    built = _janitor_manager_factory(tmp_path, card, monkeypatch)
    _seed_terminal(built, 5)
    reads = _launcher_reads(monkeypatch)

    result = storage_retention._janitor_worktrees(tmp_path)

    assert reads == [1], "construction reconcile + GC share one projection read"
    assert result == {"gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0}

    # Unscoped (every other caller): unchanged, one read per call.
    reads.clear()
    manager = process_launcher.ProcessManager(repo=tmp_path)
    assert manager._gc_finalized_workspaces() == result
    assert len(reads) == 2


def test_janitor_gc_decision_is_unchanged_under_shared_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(worker_workspace.WORKTREE_ROOT_ENV, str(tmp_path / "wtroot"))
    card = _B512._card()
    card.update({"status": "finished", "worker_status": "done", "claimed_by": ""})
    built = _janitor_manager_factory(tmp_path, card, monkeypatch)
    path, home, _ = _B512._seed_gc_candidate(
        built, tmp_path, card,
        request_id="req-nf02116-dead",
        pid=2_147_483_051, pid_start_ticks=999_999_901,
        state="validation_failed",
    )

    assert storage_retention._janitor_worktrees(tmp_path) == {
        "gc_scanned": 1, "gc_cleaned": 1, "gc_skipped": 0,
    }
    assert not path.exists() and not home.exists()
    # The GC append moved the generation: the next sweep reads afresh and
    # sees the candidate is no longer retained.
    assert storage_retention._janitor_worktrees(tmp_path) == {
        "gc_scanned": 0, "gc_cleaned": 0, "gc_skipped": 0,
    }


def test_shared_projection_is_generation_bound_and_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _B512._card()
    manager = _B512._build_manager(tmp_path, card)
    _seed_terminal(manager, 2)
    reads = _launcher_reads(monkeypatch)
    with process_launcher.shared_request_projection():
        first = manager._latest_by_request()
        first["req-terminal-0"]["state"] = "mutated-by-caller"
        second = manager._latest_by_request()
        assert reads == [1]
        assert second["req-terminal-0"]["state"] == "finished", "callers get private copies"
        manager._append_event({"request_id": "req-terminal-0", "task_id": "TASK_B512", "state": "archived"})
        third = manager._latest_by_request()
        assert third["req-terminal-0"]["state"] == "archived"
        assert reads == [1, 1]
    manager._latest_by_request()
    manager._latest_by_request()
    assert len(reads) == 4, "outside the scope nothing is reused"


def test_orphaned_checkpoint_temporaries_are_swept(tmp_path: Path) -> None:
    path = _build_ledger(tmp_path)
    _cold_read(path, LAUNCHER)
    target = _checkpoint_file(path)
    orphan = target.parent / f".{target.stem}.1.dead.tmp"
    live = target.parent / f".{target.stem}.2.live.tmp"
    orphan.write_bytes(b"x")
    live.write_bytes(b"y")
    os.utime(orphan, (0, 0))
    target.unlink()
    _cold_read(path, LAUNCHER)  # republishes, sweeping orphans first
    assert not orphan.exists()
    assert live.exists(), "a temporary younger than an hour may be a live write"
    _checkpoint_file(path)
