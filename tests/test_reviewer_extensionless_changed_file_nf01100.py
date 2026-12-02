"""A quality reviewer can read an extensionless changed path (NF-2026-01100).

Hosted measurement (2026-12-02): a candidate changed ``tools/atl/revive-android``
(``#!/usr/bin/python3``, no suffix).  Source Graph file mode answers it
``excluded_by_policy`` (``_policy_exclusion``: empty suffix), and three quality
reviewers in a row returned ``could_not_inspect`` on an all-green candidate.

This reproduces that reviewer: a real packet-bound candidate overlay is
prewarmed from a review packet whose changed paths include the extensionless
shebang file, and worker file mode on that exact target must answer its
bounded raw text window (NF-2026-01092) -- never an excluded / could-not-read
reply.  Paths outside the candidate worktree and every read root stay refused.

Fakes only: real temporary repos, no provider CLI and no manager loop.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from aiworkhub import quality_reviewer
from aiworkhub import repository_state
from aiworkhub import source_graph
from aiworkhub import worker_ai_tools_mcp as worker_tools

SHEBANG_PATH = "tools/atl/revive-android"
SHEBANG_BODY = (
    b"#!/usr/bin/python3\n"
    b"# REVIVE_ANDROID_MARKER_NF01100\n"
    b"import sys\n"
    b"\n"
    b"def main() -> int:\n"
    b"    return 0\n"
    b"\n"
    b"if __name__ == '__main__':\n"
    b"    sys.exit(main())\n"
)
CHANGED_PY = "module.py"
CHANGED_PY_BODY = b"def base():\n    return 2\n"
_RAW = worker_tools.UNINDEXED_RAW_WINDOW_REASON


@pytest.fixture(autouse=True)
def _isolated_caches():
    worker_tools._rework_overlay_view_cache_clear()
    worker_tools._source_graph_cache_clear()
    yield
    worker_tools._rework_overlay_view_cache_clear()
    worker_tools._source_graph_cache_clear()


def _ctx(runtime: Path, *, repo: Path, authority_repo: Path, packet_path: Path):
    ledger = runtime / "audit.jsonl"
    fd = os.open(ledger, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    os.close(fd)
    key = runtime / "audit.key"
    key.write_bytes(b"k" * 32)
    return worker_tools.WorkerToolContext(
        task_id="REVIEW_TASK_NF01100",
        runner="claude_sonnet5",
        topic="quality_review",
        request_id="d" * 32,
        repo=repo,
        authority_repo=authority_repo,
        source_graph_targets=(),
        session_topic="quality_review",
        audit_ledger_path=ledger,
        audit_hmac_key_path=key,
        quality_review_packet_path=packet_path,
    )


def _setup(tmp_path: Path):
    canonical = tmp_path / "canonical"
    candidate = tmp_path / "candidate"
    canonical.mkdir()
    candidate.mkdir()
    (canonical / CHANGED_PY).write_bytes(b"def base():\n    return 1\n")
    repository_state.bootstrap_repository(canonical)
    source_graph.build_index(canonical, incremental=False)
    (candidate / CHANGED_PY).write_bytes(CHANGED_PY_BODY)
    (candidate / SHEBANG_PATH).parent.mkdir(parents=True)
    (candidate / SHEBANG_PATH).write_bytes(SHEBANG_BODY)
    hashes = {
        path: hashlib.sha256((candidate / path).read_bytes()).hexdigest()
        for path in (CHANGED_PY, SHEBANG_PATH)
    }
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    packet = quality_reviewer.build_review_packet(
        request_id="target-request-nf01100",
        task_id="TARGET_TASK_NF01100",
        claim_epoch=1,
        worker_provider="claude_cli",
        changed_path_hashes=hashes,
    )
    packet_path = runtime / "quality_review_packet.json"
    packet_path.write_text(json.dumps(packet), encoding="utf-8")
    prewarm = worker_tools.prewarm_quality_review_source_graph(
        packet_path, repo=candidate, authority_repo=canonical,
    )
    assert prewarm["ok"] is True, prewarm
    ctx = _ctx(runtime, repo=candidate, authority_repo=canonical, packet_path=packet_path)
    return ctx, hashes


def _content(reply: dict) -> dict:
    assert reply["ok"] is True, reply
    content = reply["content"]
    return content if isinstance(content, dict) else json.loads(content)


@pytest.mark.parametrize("query", [SHEBANG_PATH, "1-40"])
def test_reviewer_reads_extensionless_changed_path_raw_window(
    tmp_path: Path, query: str,
) -> None:
    ctx, hashes = _setup(tmp_path)

    reply = worker_tools.source_graph_query(
        ctx, mode="file", query=query, target=SHEBANG_PATH, budget=16,
    )

    assert reply["ok"] is True, reply
    assert reply["authority_source"] == "candidate_overlay"
    assert reply["retrieval_reason"] == _RAW, reply
    # The index never served it (excluded_by_policy); the raw window did, and
    # a fallback is never counted as a live Source Graph hit.
    assert reply["hit_count"] == 0
    assert reply["fallback_hit_count"] == 1
    content = _content(reply)
    assert "raw_window_refused" not in content
    matches = content["matches"]
    assert len(matches) == 1, matches
    row = matches[0]
    assert row["file_path"] == SHEBANG_PATH
    assert row["retrieval_reason"] == _RAW
    assert row["preview"].startswith("#!/usr/bin/python3\n")
    assert "REVIVE_ANDROID_MARKER_NF01100" in row["preview"]
    # The window is the exact sealed candidate bytes the packet authorized.
    assert row["sha256"] == hashes[SHEBANG_PATH]
    # Reviewer step 1 (quality_reviewer._OVERLAY_INSPECTION_STEPS) compares
    # freshness.indexed_source_hash to the sealed candidate_sha256 with
    # freshness.state fresh; without that proof the reviewer must file
    # process_limit (could_not_inspect) on a path it could read.
    fresh = reply.get("freshness")
    assert isinstance(fresh, dict), f"envelope freshness not a dict: {fresh!r}"
    assert fresh["state"] == "fresh"
    assert fresh["file_path"] == SHEBANG_PATH
    assert fresh["indexed_source_hash"] == hashes[SHEBANG_PATH]
    assert reply["packet_sha256"]


def test_reviewer_raw_window_of_drifted_changed_path_is_not_fresh(
    tmp_path: Path,
) -> None:
    """Bytes that no longer match the sealed digest never read as fresh."""

    ctx, hashes = _setup(tmp_path)
    worker_tools._source_graph_cache_clear()
    # Mutating a sealed path makes the packet binding refuse outright, which
    # is the stronger fail-closed outcome; either way no fresh proof appears.
    (ctx.repo / SHEBANG_PATH).write_bytes(SHEBANG_BODY + b"# drift\n")

    reply = worker_tools.source_graph_query(
        ctx, mode="file", query=SHEBANG_PATH, target=SHEBANG_PATH, budget=16,
    )
    fresh = reply.get("freshness")
    # Drifted bytes never earn a fresh proof: either the packet binding
    # refuses the whole read, or the served digest is reported as stale.
    assert not (isinstance(fresh, dict) and fresh.get("state") == "fresh"), reply
    if isinstance(fresh, dict):
        assert fresh.get("indexed_source_hash") != hashes[SHEBANG_PATH], reply


def test_sealed_freshness_is_fresh_only_for_the_exact_sealed_digest() -> None:
    sealed = {SHEBANG_PATH: "a" * 64}

    def _payload(path: str, sha: str, *, complete: bool = True) -> dict:
        return {"matches": [{"file_path": path, "sha256": sha, "hash_complete": complete}]}

    match = _payload(SHEBANG_PATH, "a" * 64)
    worker_tools._attach_sealed_raw_window_freshness(match, sealed)
    assert match["matches"][0]["freshness"] == {
        "state": "fresh", "indexed_source_hash": "a" * 64, "disk_source_hash": "a" * 64,
    }

    drifted = _payload(SHEBANG_PATH, "b" * 64)
    worker_tools._attach_sealed_raw_window_freshness(drifted, sealed)
    assert drifted["matches"][0]["freshness"]["state"] == "stale"
    assert drifted["matches"][0]["freshness"]["indexed_source_hash"] == "b" * 64

    for unproven in (
        _payload("tools/other-script", "a" * 64),  # not a sealed changed path
        _payload(SHEBANG_PATH, "a" * 64, complete=False),  # partial hash
        _payload(SHEBANG_PATH, ""),
    ):
        worker_tools._attach_sealed_raw_window_freshness(unproven, sealed)
        assert "freshness" not in unproven["matches"][0]


def test_ordinary_worker_raw_window_carries_no_sealed_freshness(
    tmp_path: Path,
) -> None:
    """Only a packet-sealed reviewer path earns a freshness proof."""

    ctx, _hashes = _setup(tmp_path)
    worker = worker_tools.WorkerToolContext(
        task_id="WORKER_TASK_NF01100",
        runner="claude_sonnet5",
        topic="task_mcp",
        request_id="e" * 32,
        repo=ctx.repo,
        authority_repo=ctx.authority_repo,
        source_graph_targets=(SHEBANG_PATH,),
        session_topic="task_mcp",
        audit_ledger_path=None,
        audit_hmac_key_path=None,
    )
    reply = worker_tools.source_graph_query(
        worker, mode="file", query=SHEBANG_PATH, target=SHEBANG_PATH, budget=16,
    )
    assert reply["retrieval_reason"] == _RAW, reply
    fresh = reply.get("freshness")
    assert not (isinstance(fresh, dict) and fresh.get("state") == "fresh"), reply


def test_reviewer_raw_window_keeps_audit_receipt(tmp_path: Path) -> None:
    ctx, _hashes = _setup(tmp_path)
    before = ctx.audit_ledger_path.read_bytes()

    reply = worker_tools.source_graph_query(
        ctx, mode="file", query=SHEBANG_PATH, target=SHEBANG_PATH, budget=16,
    )

    assert reply["retrieval_reason"] == _RAW, reply
    assert reply.get("receipt_id"), reply
    assert len(ctx.audit_ledger_path.read_bytes()) > len(before), (
        "the raw-window read must append an authenticated audit row"
    )


def test_reviewer_path_outside_candidate_and_read_roots_stays_refused(
    tmp_path: Path,
) -> None:
    ctx, _hashes = _setup(tmp_path)
    outside = tmp_path / "not_a_root" / "leak-script"
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"#!/bin/sh\nOUTSIDE_MARKER_NF01100\n")

    for target in (str(outside), "../not_a_root/leak-script"):
        reply = worker_tools.source_graph_query(
            ctx, mode="file", query=target, target=target, budget=16,
        )
        text = json.dumps(reply)
        assert reply["ok"] is False, reply
        assert "path_outside_repo" in text
        assert "OUTSIDE_MARKER_NF01100" not in text


def test_reviewer_private_repository_path_stays_refused(tmp_path: Path) -> None:
    ctx, _hashes = _setup(tmp_path)
    private = ctx.repo / ".aiworkhub" / "secret-script"
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_bytes(b"#!/bin/sh\nPRIVATE_MARKER_NF01100\n")

    reply = worker_tools.source_graph_query(
        ctx, mode="file", query=".aiworkhub/secret-script",
        target=".aiworkhub/secret-script", budget=16,
    )
    text = json.dumps(reply)
    assert reply["ok"] is False, reply
    assert "PRIVATE_MARKER_NF01100" not in text
