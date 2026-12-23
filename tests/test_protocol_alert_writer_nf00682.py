"""NF-2026-00682: one protocol-alert schema and one bounded atomic writer."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from aiworkhub import app_server_mux, platform_io, stdio_fastmcp

_SRC = Path(__file__).resolve().parents[1] / "src" / "aiworkhub"
_ALERT_FILE_NAME = "mcp_protocol_alerts.json"


def _alert_path(root: Path) -> Path:
    return root.joinpath(*platform_io.PROTOCOL_ALERT_RELATIVE_PARTS)


def _read(root: Path) -> dict:
    return json.loads(_alert_path(root).read_text(encoding="utf-8"))


def test_schema_constants_are_the_published_contract() -> None:
    assert platform_io.PROTOCOL_ALERT_SCHEMA_ID == "aiworkhub.mcp_control_plane.protocol_alert.v1"
    assert platform_io.PROTOCOL_ALERT_RELATIVE_PARTS == (".aiworkhub", "runtime", _ALERT_FILE_NAME)
    assert platform_io.PROTOCOL_ALERT_FIELD_MAX_LEN == 200


@pytest.mark.parametrize("module_name", ["server.py", "stdio_fastmcp.py", "app_server_mux.py"])
def test_callers_do_not_restate_the_alert_file_or_schema(module_name: str) -> None:
    text = (_SRC / module_name).read_text(encoding="utf-8")
    assert _ALERT_FILE_NAME not in text
    assert "protocol_alert.v1" not in text
    assert "def _record_protocol_alert" not in text


def test_writer_format_count_and_update(tmp_path: Path) -> None:
    for index in range(3):
        platform_io.record_protocol_alert(
            tmp_path,
            method="tools/call",
            request_id=index,
            repo_identity="repo-x",
            boundary="unit",
            reason=f"invalid_params:{index}",
        )
    record = _read(tmp_path)
    assert record["schema_id"] == platform_io.PROTOCOL_ALERT_SCHEMA_ID
    assert record["count"] == 3
    latest = record["latest"]
    assert latest["method"] == "tools/call"
    assert latest["request_id"] == 2
    assert latest["repo_identity"] == "repo-x"
    assert latest["boundary"] == "unit"
    assert latest["reason"] == "invalid_params:2"
    assert latest["timestamp"]
    assert sorted(record) == ["count", "latest", "schema_id"]
    assert not list(_alert_path(tmp_path).parent.glob("*.tmp"))


def test_writer_bounds_every_field(tmp_path: Path) -> None:
    platform_io.record_protocol_alert(
        tmp_path,
        method="m" * 1000,
        request_id=["x" * 500],
        repo_identity="r" * 1000,
        boundary="unit",
        reason="z" * 1000,
    )
    latest = _read(tmp_path)["latest"]
    limit = platform_io.PROTOCOL_ALERT_FIELD_MAX_LEN
    assert len(latest["method"]) == limit
    assert len(latest["repo_identity"]) == limit
    assert len(latest["reason"]) == limit
    assert isinstance(latest["request_id"], str)
    assert len(latest["request_id"]) == platform_io.PROTOCOL_ALERT_REQUEST_ID_MAX_LEN


def test_writer_resets_count_on_corrupt_record_and_noops_without_root(tmp_path: Path) -> None:
    platform_io.record_protocol_alert(
        None, method=None, request_id=None, repo_identity="x", boundary="unit", reason="r"
    )
    assert not _alert_path(tmp_path).exists()
    path = _alert_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    platform_io.record_protocol_alert(
        tmp_path, method=None, request_id=None, repo_identity="x", boundary="unit", reason="r"
    )
    record = _read(tmp_path)
    assert record["count"] == 1
    assert record["latest"]["method"] is None


def test_stdio_fastmcp_caller_records_with_its_boundary(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path))
    with pytest.raises(stdio_fastmcp.ProtocolError):
        stdio_fastmcp._validate_rpc_params("tools/call", [], request_id=7)
    record = _read(tmp_path)
    assert record["count"] == 1
    assert record["latest"]["boundary"] == "stdio_fastmcp"
    assert record["latest"]["reason"] == "invalid_params:non_object:list"
    assert record["latest"]["request_id"] == 7
    assert record["latest"]["repo_identity"] == tmp_path.name


def test_stdio_server_caller_records_with_its_boundary(tmp_path: Path, monkeypatch) -> None:
    # The server's validator is a closure inside the serving loop, so pin its
    # exact call into the shared writer and exercise that entry point.
    server_text = (_SRC / "server.py").read_text(encoding="utf-8")
    assert 'platform_io.record_protocol_alert_from_env(\n            "stdio_server"' in server_text
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path))
    platform_io.record_protocol_alert_from_env(
        "stdio_server", method="tools/call", request_id=None, reason="invalid_params:empty_string"
    )
    record = _read(tmp_path)
    assert record["latest"]["boundary"] == "stdio_server"
    assert record["latest"]["repo_identity"] == tmp_path.name


def test_env_writer_is_a_noop_without_a_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AIWORKHUB_REPO_ROOT", raising=False)
    platform_io.record_protocol_alert_from_env("unit", method="m", request_id=1, reason="r")
    monkeypatch.setenv("AIWORKHUB_REPO_ROOT", str(tmp_path / "missing"))
    platform_io.record_protocol_alert_from_env("unit", method="m", request_id=1, reason="r")
    assert not (tmp_path / ".aiworkhub").exists()


def test_mux_sideband_caller_uses_the_shared_writer(tmp_path: Path) -> None:
    assert app_server_mux.record_protocol_alert is platform_io.record_protocol_alert
    app_server_mux.record_protocol_alert(
        tmp_path,
        method="thread/resume",
        request_id=None,
        repo_identity="repo-y",
        boundary=app_server_mux._PROTOCOL_ALERT_BOUNDARY,
        reason="invalid_params:empty_string",
    )
    record = _read(tmp_path)
    assert record["schema_id"] == platform_io.PROTOCOL_ALERT_SCHEMA_ID
    assert record["latest"]["boundary"] == "app_server_mux_sideband"
    assert record["latest"]["repo_identity"] == "repo-y"


def test_concurrent_writers_never_lose_a_count_or_corrupt_the_file(tmp_path: Path) -> None:
    threads_n, per_thread = 8, 10
    barrier = threading.Barrier(threads_n)
    errors: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            barrier.wait()
            for index in range(per_thread):
                platform_io.record_protocol_alert(
                    tmp_path,
                    method="tools/call",
                    request_id=f"{worker}-{index}",
                    repo_identity="repo-z",
                    boundary=f"unit-{worker % 3}",
                    reason="invalid_params:concurrent",
                )
        except BaseException as exc:  # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(threads_n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    record = _read(tmp_path)
    assert record["count"] == threads_n * per_thread
    assert record["schema_id"] == platform_io.PROTOCOL_ALERT_SCHEMA_ID
    assert not list(_alert_path(tmp_path).parent.glob("*.tmp"))
