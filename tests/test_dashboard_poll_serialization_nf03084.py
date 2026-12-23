"""NF-2026-03084: a dashboard poll serializes each snapshot section once.

* ``_bound_snapshot`` returns exactly what the previous algorithm (re-dump the
  whole snapshot at every trim step) returned, below, at and above the bound,
  and calls ``json.dumps`` once per top-level section (counted, not timed).
* ``snapshot.end`` serializes the finished reply only when tracing is on, and
  the traced ``response_bytes`` is unchanged.
* The delta reply is byte-identical and a section mutated between two polls is
  always reported as changed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from aiworkhub import dashboard_mcp_app as app

_TRACE_ENV = "AIWORKHUB_DEBUG_TRACE_FILE"


def _reference_bound(snapshot: dict[str, Any]) -> dict[str, Any]:
    """The previous algorithm: re-serialize the whole dict at every step."""
    result = dict(snapshot)
    truncated: list[str] = []
    for field in app._SNAPSHOT_TRIM_ORDER:
        if app._byte_len(result) <= app.MAX_SNAPSHOT_RESPONSE_BYTES:
            break
        if result.get(field):
            result[field] = {"transport_truncated": True}
            truncated.append(field)
    if truncated:
        result["transport_truncated_fields"] = truncated
    return result


class _Opaque:
    def __str__(self) -> str:
        return "opaque-é-値"


def _snapshot_of_size(target_bytes: int, *, filler: str = "x") -> dict[str, Any]:
    """A mixed snapshot whose encoded size is close to ``target_bytes``."""
    order = list(app._SNAPSHOT_TRIM_ORDER)
    snapshot: dict[str, Any] = {
        "schema_version": 1,
        "empty_dict": {},
        "empty_list": [],
        "text": "héllo 値 \u2603 \"quoted\" \n",
        "opaque": {"value": _Opaque(), "nested": {"deep": [1, 2, {"k": _Opaque()}]}},
    }
    for field in order:
        snapshot[field] = {"rows": [filler] * 3, "label": "ключ-값"}
    snapshot[order[0]] = {"rows": []}
    snapshot[order[-1]] = {}
    pad = max(target_bytes - app._byte_len(snapshot), 0)
    snapshot["tail"] = {"blob": filler * pad}
    return snapshot


@pytest.mark.parametrize("delta", [-2000, -2, -1, 0, 1, 2, 5000, 400_000])
@pytest.mark.parametrize("filler", ["x", "値"])
def test_bound_snapshot_matches_previous_algorithm(delta: int, filler: str) -> None:
    probe = _snapshot_of_size(0, filler=filler)
    base = app._byte_len(probe)
    snapshot = _snapshot_of_size(app.MAX_SNAPSHOT_RESPONSE_BYTES + delta, filler=filler)
    assert app._byte_len(snapshot) >= base
    before = json.dumps(snapshot, default=str, sort_keys=True)
    assert app._bound_snapshot(snapshot) == _reference_bound(snapshot)
    assert json.dumps(snapshot, default=str, sort_keys=True) == before


def test_bound_snapshot_exact_boundary_is_not_trimmed() -> None:
    snapshot = _snapshot_of_size(app.MAX_SNAPSHOT_RESPONSE_BYTES)
    size = app._byte_len(snapshot)
    # grow/shrink the pad so the encoded size equals the bound exactly
    snapshot["tail"] = {"blob": "x" * (len(snapshot["tail"]["blob"]) + app.MAX_SNAPSHOT_RESPONSE_BYTES - size)}
    assert app._byte_len(snapshot) == app.MAX_SNAPSHOT_RESPONSE_BYTES
    assert app._bound_snapshot(snapshot) == snapshot
    snapshot["tail"] = {"blob": snapshot["tail"]["blob"] + "x"}
    assert app._bound_snapshot(snapshot) == _reference_bound(snapshot)
    assert "transport_truncated_fields" in app._bound_snapshot(snapshot)


def test_bound_snapshot_edge_shapes_match_previous_algorithm() -> None:
    for snapshot in ({}, {"only": {}}, {1: {"a": 1}, True: [2], None: "é", 2.5: 3}):
        assert app._bound_snapshot(snapshot) == _reference_bound(snapshot)
    order = list(app._SNAPSHOT_TRIM_ORDER)
    huge = {name: {"blob": "y" * (app.MAX_SNAPSHOT_RESPONSE_BYTES // 2)} for name in order[:3]}
    huge["transport_truncated_fields"] = ["preexisting"]
    assert app._bound_snapshot(huge) == _reference_bound(huge)


def test_bound_snapshot_serializes_each_section_once(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = _snapshot_of_size(app.MAX_SNAPSHOT_RESPONSE_BYTES * 2)
    calls: list[Any] = []
    real_dumps = json.dumps

    def counting_dumps(obj: Any, *args: Any, **kwargs: Any) -> str:
        calls.append(obj)
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counting_dumps)
    result = app._bound_snapshot(snapshot)
    monkeypatch.undo()
    assert result["transport_truncated_fields"], "the oversized snapshot must be trimmed"
    assert len(calls) <= len(snapshot) + 1
    for section in snapshot.values():
        assert sum(1 for call in calls if call is section) <= 1


def _stub_snapshot_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built = {
        "schema_version": 1,
        "storage": {"ready": True, "reason": "ready"},
        "tasks": {"pending": [{"task_id": "T-NF03084", "title": "é 値"}]},
    }
    monkeypatch.setattr(app, "_memoized_build_snapshot", lambda *_a, **_k: dict(built))
    monkeypatch.setattr(app.core, "manager_bootstrap", lambda: {"ok": True, "role": "manager"})
    monkeypatch.setattr(app.core, "dispatcher_health", lambda: {"ok": True, "healthy": True})
    monkeypatch.setattr(app.core, "repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        app.core, "read_selected_coordinator_target", lambda _root: {"selected_provider": "", "targets": {}}
    )
    monkeypatch.setattr(
        app.shared_router, "list_known_repositories", lambda **_k: {"ok": True, "repositories": []}
    )
    monkeypatch.setattr(app.storage_observability, "snapshot", lambda _root: {})


def test_poll_does_not_serialize_result_when_tracing_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_snapshot_inputs(monkeypatch, tmp_path)
    monkeypatch.delenv(_TRACE_ENV, raising=False)
    calls: list[int] = []
    real = app._byte_len
    monkeypatch.setattr(app, "_byte_len", lambda payload: calls.append(1) or real(payload))
    result = app._snapshot_view_scoped(True, None, None, "")
    assert result["snapshot_mode"] == "full"
    assert calls == []
    assert app._debug_trace_enabled() is False


def test_trace_reports_same_response_bytes_when_tracing_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_snapshot_inputs(monkeypatch, tmp_path)
    trace = tmp_path / "trace" / "events.jsonl"
    monkeypatch.setenv(_TRACE_ENV, str(trace))
    result = app._snapshot_view_scoped(True, None, None, "")
    events = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    ends = [event for event in events if event["event"] == "snapshot.end"]
    assert len(ends) == 1
    expected = len(
        json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )
    assert ends[0]["response_bytes"] == expected
    assert app._debug_trace_enabled() is True


def test_delta_reply_is_byte_identical_and_detects_in_place_mutation() -> None:
    result = {
        "schema_version": 1,
        "tasks": {"pending": [{"task_id": "T-1", "title": "é 値"}]},
        "errors": [],
    }
    digests = {key: app._snapshot_section_digest(value) for key, value in result.items()}

    unchanged = app._snapshot_delta(result, digests)
    assert unchanged == {
        "snapshot_mode": "delta",
        "delta_schema": app.SNAPSHOT_DELTA_SCHEMA,
        app.SNAPSHOT_SECTION_DIGESTS_FIELD: digests,
        "changed_sections": {},
    }

    result["tasks"]["pending"][0]["title"] = "changed"
    changed = app._snapshot_delta(result, digests)
    assert set(changed["changed_sections"]) == {"tasks"}
    assert changed["changed_sections"]["tasks"] is result["tasks"]
    assert changed[app.SNAPSHOT_SECTION_DIGESTS_FIELD]["tasks"] != digests["tasks"]
    assert changed[app.SNAPSHOT_SECTION_DIGESTS_FIELD]["errors"] == digests["errors"]
    wire = json.dumps(changed, sort_keys=True, ensure_ascii=False, default=str)
    assert wire == json.dumps(
        {
            "snapshot_mode": "delta",
            "delta_schema": app.SNAPSHOT_DELTA_SCHEMA,
            app.SNAPSHOT_SECTION_DIGESTS_FIELD: {
                key: app._snapshot_section_digest(value) for key, value in result.items()
            },
            "changed_sections": {"tasks": result["tasks"]},
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
