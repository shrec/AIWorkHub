"""NF-2026-02844: host_job status defaults to a brief projection; detail=full is status()."""

from __future__ import annotations

import hashlib
import inspect
import json
import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

# One fixture owner: the git-free engine fixture of the NF-2026-02500 suite.
from test_host_job_nf02500 import _start, _toy_steps, db, plain_repo  # noqa: E402,F401

from aiworkhub import host_job  # noqa: E402


def _finished(repo: Path, db: Path) -> str:
    reply = _start(repo, db, _toy_steps())
    record = host_job.run_job(reply["record_path"])
    assert record["state"] == host_job.STATE_COMPLETED
    return reply["job_id"]


def _walk_keys(value: object):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def test_brief_reply_has_no_excerpts_and_hashes_each_log(plain_repo: Path, db: Path) -> None:
    job_id = _finished(plain_repo, db)
    brief = host_job.status_reply(plain_repo, job_id)
    assert brief["ok"] is True and brief["job_id"] == job_id
    assert brief["state"] == host_job.STATE_COMPLETED
    assert brief["pinned_commit"] and "steps" not in brief
    keys = set(_walk_keys(brief))
    assert not keys & {"log_head", "log_tail", "log_truncated", "argv"}
    logged = [row for row in brief["rows"] if row.get("log_path")]
    assert logged
    for row in brief["rows"]:
        assert "rc" in row and "wall_seconds" in row
    for row in logged:
        data = Path(row["log_path"]).read_bytes()
        assert row["log"] == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def test_full_detail_equals_status_and_unknown_detail_is_refused(plain_repo: Path, db: Path) -> None:
    job_id = _finished(plain_repo, db)
    assert host_job.status_reply(plain_repo, job_id, detail="full") == host_job.status(plain_repo, job_id)
    refused = host_job.status_reply(plain_repo, job_id, detail="verbose")
    assert refused["ok"] is False and refused["reason_code"] == "host_job_detail_invalid"


def test_brief_is_smaller_than_full_and_tool_defaults_to_brief(plain_repo: Path, db: Path) -> None:
    from aiworkhub import server

    job_id = _finished(plain_repo, db)
    brief = json.dumps(host_job.status_reply(plain_repo, job_id), sort_keys=True)
    full = json.dumps(host_job.status_reply(plain_repo, job_id, detail="full"), sort_keys=True)
    assert len(brief) < len(full)
    default = inspect.signature(server.aiworkhub_manager_host_job_status).parameters["detail"].default
    assert default == "brief"


def test_unreadable_log_reports_null_sha256_and_recorded_bytes() -> None:
    record = {"job_id": "x", "rows": [{"name": "a", "kind": "run", "rc": 0, "wall_seconds": 0.1,
                                       "log_path": "/nonexistent/nf02844.log", "log_bytes": 7,
                                       "log_head": "h", "log_tail": "t"}]}
    row = host_job.brief_record(record)["rows"][0]
    assert row["log"] == {"bytes": 7, "sha256": None} and "log_head" not in row


def test_brief_keeps_tree_discarded_at_and_marks_a_logless_row() -> None:
    record = {"job_id": "x", "tree": "/t", "tree_discarded_at": "2026-12-18T00:00:00Z",
              "rows": [{"name": "d", "kind": "decide", "value": "ok"}]}
    brief = host_job.brief_record(record)
    assert brief["tree_discarded_at"] == "2026-12-18T00:00:00Z"
    assert brief["rows"][0]["log"] is None
