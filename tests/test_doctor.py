from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import doctor, server, stale_recovery  # noqa: E402


def _only(report: dict, name: str) -> dict:
    return next(entry for entry in report["probes"] if entry["name"] == name)


def test_ok_probe_is_ok() -> None:
    report = doctor.diagnose({"aiworkhub_task_health": lambda: {"ok": True}})
    assert report["schema_id"] == "aiworkhub.doctor_diagnose.v1"
    entry = _only(report, "aiworkhub_task_health")
    assert entry["state"] == "ok"
    assert entry["next_tool"] == "aiworkhub_task_health"
    assert set(entry) == {"name", "state", "summary", "next_tool", "elapsed_ms"}


def test_ok_false_is_problem_with_bounded_excerpt() -> None:
    report = doctor.diagnose({"p": lambda: {"ok": False, "error": "x" * 500}})
    entry = _only(report, "p")
    assert entry["state"] == "problem"
    assert entry["summary"] == "x" * doctor.SUMMARY_MAX_CHARS


def test_ok_false_falls_back_through_error_fields() -> None:
    assert _only(doctor.diagnose({"p": lambda: {"ok": False, "last_error": "boom"}}), "p")[
        "summary"
    ] == "boom"
    assert _only(doctor.diagnose({"p": lambda: {"ok": False, "reason": "why"}}), "p")[
        "summary"
    ] == "why"


def test_nested_reconciler_ok_false_is_problem() -> None:
    result = {"ok": True, "reconciler": {"ok": False, "last_error": "scan_stalled"}}
    entry = _only(doctor.diagnose({"p": lambda: result}), "p")
    assert entry["state"] == "problem"
    assert "scan_stalled" in entry["summary"]
    assert "reconciler" in entry["summary"]


def test_nested_learning_coverage_ok_false_is_problem() -> None:
    result = {"ok": True, "learning_coverage": {"ok": False, "reason": "uncovered"}}
    entry = _only(doctor.diagnose({"p": lambda: result}), "p")
    assert entry["state"] == "problem"
    assert "learning_coverage" in entry["summary"]


def test_raising_probe_is_unavailable_with_exception_type() -> None:
    def boom() -> dict:
        raise RuntimeError("secret detail")

    entry = _only(doctor.diagnose({"p": boom}), "p")
    assert entry["state"] == "unavailable"
    assert entry["summary"] == "RuntimeError"


def test_non_dict_probe_is_unavailable() -> None:
    entry = _only(doctor.diagnose({"p": lambda: ["not", "a", "dict"]}), "p")  # type: ignore[dict-item,return-value]
    assert entry["state"] == "unavailable"
    assert "list" in entry["summary"]


def test_timeout_probe_is_slow() -> None:
    release = threading.Event()
    finished = threading.Event()

    def slow() -> dict:
        # Held until the test releases it, so diagnose can only return by timing
        # this probe out. No wall-clock bound is involved.
        release.wait(30.0)
        finished.set()
        return {"ok": True}

    try:
        report = doctor.diagnose({"p": slow}, timeout_seconds=0.2)
        # Prompt return, checked without wall time: diagnose came back while the
        # probe was still hung. ``finished`` is only set after release, so this
        # cannot pass by the probe completing first.
        assert not finished.is_set()
    finally:
        release.set()
    entry = _only(report, "p")
    assert entry["state"] == "slow"
    assert entry["summary"] == "timeout"
    assert entry["timeout_seconds"] == 0.2


def test_probe_queued_behind_a_hung_probe_is_not_started(monkeypatch) -> None:
    monkeypatch.setattr(doctor.os, "cpu_count", lambda: 1)

    release = threading.Event()

    def slow() -> dict:
        # Holds the only worker until released, so probe "b" is queued behind it
        # deterministically rather than by how long a fixed sleep happens to last.
        release.wait(30.0)
        return {"ok": True}

    try:
        report = doctor.diagnose({"a": slow, "b": lambda: {"ok": True}}, timeout_seconds=0.2)
    finally:
        release.set()
    assert _only(report, "a")["summary"] == "timeout"
    assert _only(report, "b")["summary"] == "not_started"
    assert report["verdict"] == "unavailable"


def test_verdict_ok_only_when_every_probe_ok() -> None:
    report = doctor.diagnose({"a": lambda: {"ok": True}, "b": lambda: {}})
    assert report["verdict"] == "ok"
    assert report["problems"] == []


def test_verdict_unavailable_when_unavailable_and_no_problem() -> None:
    def boom() -> dict:
        raise ValueError

    report = doctor.diagnose({"a": lambda: {"ok": True}, "b": boom})
    assert report["verdict"] == "unavailable"
    assert [entry["name"] for entry in report["problems"]] == ["b"]


def test_verdict_problem_wins_over_unavailable() -> None:
    def boom() -> dict:
        raise ValueError

    report = doctor.diagnose(
        {"a": lambda: {"ok": True}, "b": boom, "c": lambda: {"ok": False, "error": "e"}}
    )
    assert report["verdict"] == "problem"
    assert [entry["name"] for entry in report["problems"]] == ["b", "c"]


def test_concurrent_results_match_sequential_calls_in_probe_order() -> None:
    probes = {
        f"probe_{index}": (lambda i=index: {"ok": i % 2 == 0, "error": f"e{i}"})
        for index in range(6)
    }
    report = doctor.diagnose(probes)
    expected = [doctor._classify(name, probe()) for name, probe in probes.items()]
    # elapsed_ms is measured per run; every other field must match the sequential call.
    observed = [{k: v for k, v in e.items() if k != "elapsed_ms"} for e in report["probes"]]
    assert observed == expected
    assert all("elapsed_ms" in entry for entry in report["probes"])


def test_reply_stays_under_eight_kib_by_dropping_summaries_first() -> None:
    probes = {
        f"probe_with_a_long_name_{index:02d}": (lambda: {"ok": False, "error": "y" * 400})
        for index in range(20)
    }
    report = doctor.diagnose(probes)
    assert len(json.dumps(report).encode("utf-8")) < 8 * 1024
    assert report["verdict"] == "problem"
    assert all(entry["summary"] == "" for entry in report["probes"])
    assert len(report["problems"]) == 20


def test_empty_probe_set_is_refused() -> None:
    try:
        doctor.diagnose({})
    except ValueError as exc:
        assert "at_least_one_probe" in str(exc)
    else:
        raise AssertionError("empty probe set must not report a verdict")


def test_server_registers_doctor_diagnose_tool() -> None:
    mcp = server.mcp
    if hasattr(mcp, "registered_tools"):
        names = list(mcp.registered_tools)
    else:
        names = [tool.name for tool in asyncio.run(mcp.list_tools())]
    assert "aiworkhub_doctor_diagnose" in names
    assert (server.aiworkhub_doctor_diagnose.__doc__ or "").lstrip().startswith("READ-ONLY:")


_REAL_BUILD_RECOVERY_ACTIONS = stale_recovery.build_recovery_actions


def _stale_recovery(rows: list[dict]) -> dict:
    # The real builder, captured before any test patches it, fed a fixture inbox.
    return _REAL_BUILD_RECOVERY_ACTIONS(inbox={"stale_processing": rows}, launch_log={})


def _patch_healthy_probes(monkeypatch) -> None:
    monkeypatch.setattr(server, "aiworkhub_task_health", lambda: {"ok": True})
    monkeypatch.setattr(server.core, "dispatcher_health", lambda: {"ok": True})
    monkeypatch.setattr(server.core, "source_graph_health", lambda: {"ok": True})
    monkeypatch.setattr(server.manager_lane, "route_health", lambda: {"ok": True})
    # The store-regression section reads this root: a path with no sentinel, so it is
    # no_sample here and never reads the real repository's stores.
    monkeypatch.setattr(server.core, "repo_root", lambda: Path("no-such-repository-root"))


def test_server_tool_composes_the_five_health_probes(monkeypatch) -> None:
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(server.core, "dispatcher_health", lambda: {"ok": False, "error": "stopped"})
    monkeypatch.setattr(
        server.stale_recovery, "build_recovery_actions", lambda: _stale_recovery([])
    )
    report = server.aiworkhub_doctor_diagnose()
    assert report["verdict"] == "problem"
    assert [entry["name"] for entry in report["probes"]] == [
        "aiworkhub_task_health",
        "aiworkhub_dispatcher_health",
        "aiworkhub_source_graph_health",
        "aiworkhub_manager_route_health",
        "aiworkhub_task_stale_recovery_recommend",
    ]
    assert [entry["name"] for entry in report["problems"]] == ["aiworkhub_dispatcher_health"]
    assert report["problems"][0]["repair_tool"] == "aiworkhub_dispatcher_ensure_started"
    assert all(isinstance(entry["elapsed_ms"], int) for entry in report["probes"])


def test_dead_pid_processing_card_is_a_problem_naming_its_repair_tool(monkeypatch) -> None:
    _patch_healthy_probes(monkeypatch)
    rows = [{"task_id": "T-1", "pid": 999999}, {"task_id": "T-2", "pid": 999998}]
    monkeypatch.setattr(
        server.stale_recovery, "build_recovery_actions", lambda: _stale_recovery(rows)
    )
    report = server.aiworkhub_doctor_diagnose()
    assert report["verdict"] == "problem"
    [problem] = report["problems"]
    assert problem["name"] == "aiworkhub_task_stale_recovery_recommend"
    assert problem["state"] == "problem"
    assert problem["summary"] == "stale_processing:2"
    assert problem["repair_tool"] == "aiworkhub_manager_reconcile_dead_processing"
    assert problem["next_tool"] == "aiworkhub_task_stale_recovery_recommend"


def test_no_stale_processing_card_keeps_the_probe_ok(monkeypatch) -> None:
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(
        server.stale_recovery, "build_recovery_actions", lambda: _stale_recovery([])
    )
    report = server.aiworkhub_doctor_diagnose()
    assert report["verdict"] == "ok"
    assert report["problems"] == []
    entry = _only(report, "aiworkhub_task_stale_recovery_recommend")
    assert entry["state"] == "ok"
    assert "repair_tool" not in entry


def test_stale_processing_result_fails_closed_on_an_unreadable_count() -> None:
    assert doctor.stale_processing_result({}) == {"ok": False, "error": "stale_processing_unreadable"}
    bad = {"counts": {"stale_processing": "3"}}
    assert doctor.stale_processing_result(bad)["ok"] is False


def test_doctor_runs_no_repair_action(monkeypatch) -> None:
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(
        server.stale_recovery,
        "build_recovery_actions",
        lambda: _stale_recovery([{"task_id": "T-1", "pid": 999999}]),
    )

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the doctor must not run a repair")

    monkeypatch.setattr(server.core, "reconcile_dead_processing_task", forbidden)
    monkeypatch.setattr(server, "aiworkhub_dispatcher_ensure_started", forbidden)
    assert server.aiworkhub_doctor_diagnose()["verdict"] == "problem"


def test_repair_surfaces_name_only_existing_tools() -> None:
    assert doctor.REPAIR_SURFACES["aiworkhub_task_stale_recovery_recommend"] == (
        "aiworkhub_manager_reconcile_dead_processing"
    )
    assert doctor.REPAIR_SURFACES["aiworkhub_dispatcher_health"] == (
        "aiworkhub_dispatcher_ensure_started"
    )
    for tool in doctor.REPAIR_SURFACES.values():
        assert callable(getattr(server, tool))
    entry = _only(doctor.diagnose({"p": lambda: {"ok": False, "error": "e"}}), "p")
    assert "repair_tool" not in entry


def test_every_probe_result_carries_elapsed_ms() -> None:
    def boom() -> dict:
        raise ValueError

    report = doctor.diagnose(
        {"a": lambda: {"ok": True}, "b": boom, "c": lambda: {"ok": False, "error": "e"}}
    )
    for entry in report["probes"]:
        assert isinstance(entry["elapsed_ms"], int)
        assert entry["elapsed_ms"] >= 0


# -- shared_store_regression (aiworkhub.shared_store_guard) ----------------------------------


def _doctor_store(root: Path, ids: list[str]) -> None:
    import sqlite3
    from contextlib import closing

    path = root / ".aiworkhub" / "memory" / "memory.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, updated_at TEXT)")
        conn.execute("DELETE FROM memories")
        conn.executemany("INSERT INTO memories VALUES (?, '2026-11-01')", [(i,) for i in ids])
        conn.commit()


def _diagnose_in(monkeypatch, root: Path) -> dict:
    _patch_healthy_probes(monkeypatch)
    monkeypatch.setattr(
        server.stale_recovery, "build_recovery_actions", lambda: _stale_recovery([])
    )
    monkeypatch.setattr(server.core, "repo_root", lambda: root)
    return server.aiworkhub_doctor_diagnose()


def test_doctor_reports_no_sample_without_a_sentinel_never_healthy(monkeypatch, tmp_path) -> None:
    _doctor_store(tmp_path, ["m1", "m2"])

    report = _diagnose_in(monkeypatch, tmp_path)

    section = report["shared_store_regression"]
    assert section["state"] == "no_sample" and section["regressions"] == []
    assert report["verdict"] == "ok"


def test_doctor_reports_healthy_then_regressed_with_the_per_store_rows(
    monkeypatch, tmp_path
) -> None:
    from aiworkhub import shared_store_guard

    _doctor_store(tmp_path, ["m1", "m2", "m3"])
    shared_store_guard.snapshot(tmp_path, git_log=lambda _root: None)

    healthy = _diagnose_in(monkeypatch, tmp_path)
    assert healthy["shared_store_regression"]["state"] == "healthy"
    assert healthy["verdict"] == "ok"

    _doctor_store(tmp_path, ["m1"])
    report = _diagnose_in(monkeypatch, tmp_path)

    section = report["shared_store_regression"]
    assert section["state"] == "regressed"
    (row,) = [r for r in section["stores"] if r["path"] == ".aiworkhub/memory/memory.sqlite"]
    assert (row["before"]["row_count"], row["after"]["row_count"]) == (3, 1)
    assert [item["path"] for item in section["regressions"]] == [row["path"]]
    assert report["verdict"] == "problem"
    assert "shared_store_regression" in [entry["name"] for entry in report["problems"]]
    # The probe list is unchanged: the section is not a sixth probe.
    assert len(report["probes"]) == 5


def test_doctor_names_a_check_that_cannot_run_as_no_sample(monkeypatch, tmp_path) -> None:
    from aiworkhub import shared_store_guard

    def broken(_root):
        raise OSError("disk unreadable")

    monkeypatch.setattr(shared_store_guard, "check", broken)

    section = _diagnose_in(monkeypatch, tmp_path)["shared_store_regression"]

    assert section["state"] == "no_sample" and "disk unreadable" in section["error"]
