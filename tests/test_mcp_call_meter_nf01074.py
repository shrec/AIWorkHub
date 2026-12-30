"""NF-2026-01074: the per-MCP-tool call meter records, rotates and reports."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from aiworkhub import mcp_call_meter as meter  # noqa: E402

_TOOL = "aiworkhub_task_plan_snapshot"  # a manager-profile tool name; the function is a stub


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _load_script():
    spec = importlib.util.spec_from_file_location("mcp_tool_inventory_nf01074", _ROOT / "scripts" / "mcp_tool_inventory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_record_call_writes_only_name_surface_outcome_and_duration(tmp_path: Path) -> None:
    path = tmp_path / "m" / "calls.jsonl"
    meter.record_call(_TOOL, "manager", True, time.monotonic() - 0.25, path=path)
    meter.record_call(_TOOL, "worker", False, time.monotonic(), path=path)
    first, second = _rows(path)
    assert set(first) == {"ts", "tool", "surface", "ok", "duration_ms"}
    assert (first["tool"], first["surface"], first["ok"]) == (_TOOL, "manager", True)
    assert first["duration_ms"] >= 250
    assert (second["surface"], second["ok"]) == ("worker", False)
    assert (tmp_path / "m" / "calls.jsonl.started").read_text(encoding="utf-8").strip() == first["ts"][:10]


def test_record_call_never_raises_on_unwritable_or_disabled_meter(tmp_path: Path, monkeypatch) -> None:
    blocker = tmp_path / "afile"
    blocker.write_text("x", encoding="utf-8")
    meter.record_call(_TOOL, "manager", True, time.monotonic(), path=blocker / "calls.jsonl")
    meter.record_call(None, "manager", True, time.monotonic(), path=tmp_path / "n.jsonl")
    monkeypatch.setenv(meter.METER_SWITCH_ENV, "0")
    meter.record_call(_TOOL, "manager", True, time.monotonic())
    assert not (tmp_path / "n.jsonl").exists()


def test_meter_is_off_under_pytest_unless_a_path_is_named(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(meter.METER_PATH_ENV, raising=False)
    monkeypatch.delenv(meter.METER_SWITCH_ENV, raising=False)
    assert meter.meter_path() is None
    monkeypatch.setenv(meter.METER_PATH_ENV, str(tmp_path / "x.jsonl"))
    assert meter.meter_path() == tmp_path / "x.jsonl"


def test_storage_is_bounded_by_rotation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(meter, "MAX_FILE_BYTES", 400)
    path = tmp_path / "calls.jsonl"
    for _ in range(80):
        meter.record_call(_TOOL, "manager", True, time.monotonic(), path=path)
    names = {p.name for p in tmp_path.iterdir()}
    # The live file is absent for an instant right after a rotation; nothing past .3 ever exists.
    assert {"calls.jsonl.1", "calls.jsonl.2", "calls.jsonl.3", "calls.jsonl.started"} <= names
    assert names <= {"calls.jsonl", "calls.jsonl.1", "calls.jsonl.2", "calls.jsonl.3", "calls.jsonl.started"}
    assert all(p.stat().st_size <= 400 + 200 for p in tmp_path.iterdir())
    # The first-day marker outlives the rows that rotation dropped.
    for p in tmp_path.iterdir():
        if p.name != "calls.jsonl.started":
            p.unlink()
    counts, status = meter.read_call_counts(path, [_TOOL])
    assert counts == {_TOOL: 0} and status["state"] == "read"


def test_counts_are_null_only_before_the_meter_starts(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    now = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    counts, status = meter.read_call_counts(path, ["a", "b"], now=now)
    assert counts == {"a": None, "b": None} and status["state"] == "not_started"

    path.with_name("calls.jsonl.started").write_text("2026-01-01\n", encoding="utf-8")
    old = '{"ts":"2026-01-10T00:00:00Z","tool":"a","surface":"manager","ok":true,"duration_ms":1}'
    new = '{"ts":"2026-02-20T00:00:00Z","tool":"a","surface":"manager","ok":false,"duration_ms":1}'
    other = '{"ts":"2026-02-21T00:00:00Z","tool":"zzz","surface":"manager","ok":true,"duration_ms":1}'
    path.write_text("\n".join([old, new, "not json", other]) + "\n", encoding="utf-8")
    counts, status = meter.read_call_counts(path, ["a", "b"], now=now)
    assert counts == {"a": 1, "b": 0}
    assert status["state"] == "read" and status["started_day"] == "2026-01-01"
    assert status["coverage_days"] == 30 and status["rows_malformed"] == 1


def test_inventory_script_reports_calls_30d_from_the_meter(tmp_path: Path) -> None:
    script = _load_script()
    now = datetime(2026, 3, 1, tzinfo=timezone.utc)
    counts, status = script.meter_call_counts(None, ["a"], now=now)
    assert counts == {"a": None} and status["state"] == "off"
    path = tmp_path / "calls.jsonl"
    counts, status = script.meter_call_counts(path, ["a"], now=now)
    assert counts == {"a": None} and status["state"] == "not_started"
    meter.record_call("a", "manager", True, time.monotonic(), path=path)
    counts, status = script.meter_call_counts(path, ["a", "b"], now=datetime.now(timezone.utc))
    assert counts == {"a": 1, "b": 0}


def test_sdk_path_call_is_metered_and_result_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    from aiworkhub import server

    path = tmp_path / "calls.jsonl"
    monkeypatch.setenv(meter.METER_PATH_ENV, str(path))
    monkeypatch.setenv("AIWORKHUB_MCP_SURFACE", "worker")
    payload = {"ok": True, "secret": "never-recorded"}
    assert server._heap_managed_sdk_call(_TOOL, lambda value: payload, ("argument-secret",), {}) == payload
    assert server._heap_managed_sdk_call(_TOOL, lambda: {"ok": False, "error": "x"}, (), {}) == {"ok": False, "error": "x"}

    def boom() -> None:
        raise RuntimeError("failure-secret")

    with pytest.raises(RuntimeError):
        server._heap_managed_sdk_call(_TOOL, boom, (), {})
    rows = _rows(path)
    assert [(r["tool"], r["surface"], r["ok"]) for r in rows] == [(_TOOL, "worker", True), (_TOOL, "worker", False), (_TOOL, "worker", False)]
    assert "secret" not in path.read_text(encoding="utf-8")


def test_stdlib_backend_tools_call_is_metered(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    script = (
        "import sys\n"
        "from aiworkhub import server\n"
        "assert not server._MCP_SDK_AVAILABLE\n"
        f"ok = lambda: {{'ok': True, 'payload': 'result-secret'}}\n"
        "def boom():\n"
        "    raise RuntimeError('failure-secret')\n"
        f"tool = {_TOOL!r}\n"
        "first = server._stdio_tools_call({tool: ok}, {'name': tool, 'arguments': {}})\n"
        "assert 'isError' not in first\n"
        "second = server._stdio_tools_call({tool: boom}, {'name': tool, 'arguments': {}})\n"
        "assert second['isError'] is True\n"
    )
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(_SRC), *inherited]),
        AIWORKHUB_MCP_STDIO_BACKEND="stdlib",
        AIWORKHUB_MCP_SURFACE="all",
        AIWORKHUB_ALLOW_WRITES="0",
    )
    env[meter.METER_PATH_ENV] = str(path)
    timeout = 30 * max(1, min(os.cpu_count() or 1, 16))
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, result.stderr
    rows = _rows(path)
    assert [(r["tool"], r["surface"], r["ok"]) for r in rows] == [(_TOOL, "all", True), (_TOOL, "all", False)]
    assert "secret" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"ok": True, "error": "ignored"}, None),
        ("not a mapping", None),
        ({"ok": False, "error": "worker_busy"}, "worker_busy"),
        ({"ok": False, "error": "disk_full: C:\\vault\\secret.txt"}, "disk_full"),
        ({"ok": False, "error": "Something broke badly"}, "unnamed"),
        ({"ok": False, "error": "Disk_full"}, "unnamed"),
        ({"ok": False, "error": "ab"}, "unnamed"),
        ({"ok": False, "error": "a" * 65}, "unnamed"),
        ({"ok": False, "error": "a" * 64}, "a" * 64),
        ({"ok": False, "error": ""}, "unnamed"),
        ({"ok": False, "error": 7, "reason": "no_such_task"}, "no_such_task"),
        ({"ok": False, "reason": "stale_lease detail", "code": "other_code"}, "stale_lease"),
        ({"ok": False, "code": "rate_limited", "status": "stale"}, "rate_limited"),
        ({"ok": False, "status": "stale"}, "stale"),
        ({"ok": False, "blocked_reason": "serialized_behind:card-7", "status": "pending"}, "serialized_behind"),
        ({"ok": False, "blocked_reason": "", "status": "stale"}, "stale"),
        ({"ok": False, "outcome": {"error": "finding_path_open: a.py"}, "status": "failed"}, "finding_path_open"),
        ({"ok": False, "outcome": {"error": None}, "status": "failed"}, "failed"),
        ({"ok": False, "stderr": "template_unclassified:x", "status": "failed"}, "template_unclassified"),
        ({"ok": False, "stderr": "Traceback (most recent call last)", "status": "failed"}, "failed"),
        ({"ok": False, "stderr": "warning: C:\\vault\\secret.txt", "returncode": 1}, "unnamed"),
        ({"ok": False}, "unnamed"),
    ],
)
def test_result_error_is_a_bounded_identifier_or_unnamed(result, expected) -> None:
    assert meter.result_error(result) == expected


def test_a_failed_row_carries_the_error_and_a_successful_row_keeps_todays_keys(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    meter.record_call(_TOOL, "manager", True, time.monotonic(), path=path, error="ignored_on_success")
    meter.record_call(_TOOL, "manager", False, time.monotonic(), path=path, error="worker_busy")
    meter.record_call(_TOOL, "manager", False, time.monotonic(), path=path, error="free text with C:\\a path")
    meter.record_call(_TOOL, "manager", False, time.monotonic(), path=path)
    ok, named, free, bare = _rows(path)
    assert set(ok) == {"ts", "tool", "surface", "ok", "duration_ms"}
    assert named["error"] == "worker_busy" and free["error"] == "unnamed" and "error" not in bare
    assert set(named) == set(ok) | {"error"}


def test_sdk_path_records_the_identifier_and_no_text(tmp_path: Path, monkeypatch) -> None:
    from aiworkhub import server

    path = tmp_path / "calls.jsonl"
    monkeypatch.setenv(meter.METER_PATH_ENV, str(path))
    monkeypatch.setenv("AIWORKHUB_MCP_SURFACE", "all")
    results = [
        {"ok": False, "error": "disk_full: C:\\vault\\secret.txt"},
        {"ok": False, "error": "Free text secret"},
    ]
    for result in results:
        server._heap_managed_sdk_call(_TOOL, lambda value=result: value, (), {})

    def boom() -> None:
        raise RuntimeError("failure-secret")

    with pytest.raises(RuntimeError):
        server._heap_managed_sdk_call(_TOOL, boom, (), {})
    assert [row["error"] for row in _rows(path)] == ["disk_full", "unnamed", "RuntimeError"]
    assert "secret" not in path.read_text(encoding="utf-8")


def test_stdlib_backend_records_missing_arguments_exceptions_and_results(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    script = (
        "from aiworkhub import server\n"
        "assert not server._MCP_SDK_AVAILABLE\n"
        "def needs_value(value):\n"
        "    return {'ok': True}\n"
        "def raises():\n"
        "    raise KeyError('failure-secret')\n"
        "def refuses():\n"
        "    return {'ok': False, 'error': 'gone_missing: C:\\\\secret\\\\path'}\n"
        f"tool = {_TOOL!r}\n"
        "for func in (needs_value, raises, refuses):\n"
        "    reply = server._stdio_tools_call({tool: func}, {'name': tool, 'arguments': {}})\n"
        "    assert reply.get('isError') is True or func is refuses, reply\n"
    )
    inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join([str(_SRC), *inherited]),
        AIWORKHUB_MCP_STDIO_BACKEND="stdlib",
        AIWORKHUB_MCP_SURFACE="all",
        AIWORKHUB_ALLOW_WRITES="0",
    )
    env[meter.METER_PATH_ENV] = str(path)
    timeout = 30 * max(1, min(os.cpu_count() or 1, 16))
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, result.stderr
    assert [row["error"] for row in _rows(path)] == ["missing_required_arguments", "KeyError", "gone_missing"]
    assert "secret" not in path.read_text(encoding="utf-8")


def test_failed_rows_yields_only_failures_inside_the_window(tmp_path: Path) -> None:
    path = tmp_path / "calls.jsonl"
    start = datetime(2026, 3, 1, tzinfo=timezone.utc)
    end = datetime(2026, 3, 2, tzinfo=timezone.utc)
    lines = [
        '{"ts":"2026-02-28T23:59:59Z","tool":"a","surface":"m","ok":false,"duration_ms":5,"error":"too_early"}',
        '{"ts":"2026-03-01T00:00:00Z","tool":"a","surface":"m","ok":false,"duration_ms":7,"error":"worker_busy"}',
        '{"ts":"2026-03-01T05:00:00Z","tool":"a","surface":"m","ok":false,"duration_ms":3}',
        '{"ts":"2026-03-01T06:00:00Z","tool":"a","surface":"m","ok":true,"duration_ms":3}',
        '{"ts":"2026-03-01T07:00:00Z","tool":"a","surface":"m","ok":false,"duration_ms":1,"error":"Free text"}',
        '{"ts":"2026-03-01T08:00:00Z","tool":"a","surface":"m","ok":false,"duration_ms":"x","error":"bad_ms"}',
        "not json but has \"ok\":false in it",
        '{"ts":"2026-03-02T00:00:00Z","tool":"a","surface":"m","ok":false,"duration_ms":9,"error":"at_the_end"}',
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert list(meter.failed_rows(path, start, end)) == [
        ("a", "worker_busy", 7),
        ("a", "unnamed", 1),
        ("a", "bad_ms", 0),
    ]
    assert list(meter.failed_rows(tmp_path / "missing.jsonl", start, end)) == []
